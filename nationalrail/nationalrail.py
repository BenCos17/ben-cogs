"""National Rail Enquiries live departure boards (Darwin LDBWS via the Rail Data Marketplace).

Ported from the UK Transport Boards dev portal (lib/depboard-ldbws.js):

    GET {base}/api/20220120/GetDepBoardWithDetails/{CRS}?numRows=&timeWindow=&filterCrs=&filterType=to
    base = https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS
    Auth header: x-apikey

One call returns the whole board including calling points, so there are no per-train follow-up calls.
"""

import asyncio
import html
import json
import urllib.parse
import re
import datetime
import time
from typing import Dict, List, Optional, Tuple

try:
  from zoneinfo import ZoneInfo

  LONDON = ZoneInfo("Europe/London")
except Exception:  # Python 3.8 or no tz data: fall back to UTC (only off by an hour in summer)
  LONDON = datetime.timezone.utc

import aiohttp
import discord
from redbot.core import Config, app_commands, commands
from redbot.core.data_manager import bundled_data_path

API_VERSION = "20220120"
DEFAULT_LDBWS_URL = "https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS"
# Arrivals are a separate Rail Data Marketplace product ("Live Arrival and Departure Boards").
# Kieranl29 Productions Data Hub (docs: https://api.kl29.co.uk/docs). Key goes in [p]set api nationalrail hub_key,<key>
DEFAULT_HUB_URL = "https://api.kl29.co.uk/v1"
DEFAULT_ARR_URL ="https://api1.raildata.org.uk/1010-live-arrival-and-departure-boards-arr-and-dep1_1/LDBWS"
TOKEN_SERVICE = "nationalrail"
CACHE_TTL = 60  # seconds per station + filter, same as the portal
ERROR_TTL = 15
MAX_PER_MINUTE = 30
NUM_ROWS = 10
USER_COOLDOWN = 30  # seconds before the same person can look up / refresh the same station again
TIME_WINDOW_MINS = 120
NRE_RED = discord.Color.from_rgb(0xE2, 0x1E, 0x26)
CRS_RE = re.compile(r"^[A-Za-z]{3}$")
CREDIT = "Powered by National Rail Enquiries · Data access by Kieranl29 Productions"


class NationalRailError(Exception):
  pass


def _clock(value) -> str:
  s = str(value or "").strip()
  return s if re.match(r"^\d{2}:\d{2}$", s) else ""


def _places(locations) -> str:
  names = []
  for loc in locations or []:
    name = str((loc or {}).get("locationName") or "").strip()
    if name and name not in names:
      names.append(name)
  return " & ".join(names)


def _strip_html(text: str) -> str:
  text = re.sub(r"<br\s*/?>", "\n", str(text or ""), flags=re.I)
  text = re.sub(r"<[^>]+>", "", text)
  return re.sub(r"[ \t]+", " ", html.unescape(text)).strip()


def _reason(raw: str) -> str:
  return re.sub(
      r"^This (?:train|service) (?:has been|is) (?:cancelled|delayed)\s*(?:because of|due to|by)?\s*",
      "",
      str(raw or ""),
      flags=re.I,
  ).rstrip(". ").strip()


def _fit(text: str, width: int) -> str:
  text = str(text or "")
  return text if len(text) <= width else text[: width - 1] + "…"


def _embed(title: str, description: str = "", color: discord.Color = NRE_RED) -> discord.Embed:
  e = discord.Embed(title=_fit(title, 256), description=_fit(description, 4096), color=color)
  e.set_footer(text=CREDIT)
  return e


def _error(description: str) -> discord.Embed:
  return _embed("❌ Something went wrong", description, discord.Color.dark_red())


def _is_arr(board: dict) -> bool:
  return board.get("_kind") == "arr"


def _sched(svc: dict, arr: bool) -> str:
  return str(svc.get("sta" if arr else "std") or "")


def _est(svc: dict, arr: bool) -> str:
  return "Cancelled" if svc.get("isCancelled") else str(svc.get("eta" if arr else "etd") or "")


def _far_end(svc: dict, arr: bool) -> str:
  """Where an arrival came from, or where a departure is going."""
  if arr:
    return _places(svc.get("currentOrigins") or svc.get("origin")) or "?"
  return _places(svc.get("currentDestinations") or svc.get("destination")) or "?"


def _coach_list(svc: dict) -> List[dict]:
  return list(((svc.get("formation") or {}).get("coaches")) or [])


def _length(svc: dict) -> int:
  try:
    n = int(svc.get("length") or 0)
  except (TypeError, ValueError):
    n = 0
  return n or len(_coach_list(svc))


def _avg_load(svc: dict) -> Optional[int]:
  loads = [c.get("loading") for c in _coach_list(svc) if c.get("loadingSpecified") and isinstance(c.get("loading"), (int, float))]
  return round(sum(loads) / len(loads)) if loads else None


def _load_icon(pct: Optional[int]) -> str:
  if pct is None:
    return ""
  return "🟢" if pct < 40 else "🟡" if pct < 70 else "🔴"


def _load_bar(pct: int, width: int = 10) -> str:
  filled = max(0, min(width, round(pct * width / 100)))
  return "█" * filled + "░" * (width - filled)


def _delay(svc: dict, arr: bool) -> int:
  """Minutes late (negative = early), 0 when there's no estimated time."""
  sched, est = _clock(_sched(svc, arr)), _clock(svc.get("eta" if arr else "etd"))
  if not sched or not est:
    return 0
  mins = lambda t: int(t[:2]) * 60 + int(t[3:])
  d = (mins(est) - mins(sched)) % 1440
  return d - 1440 if d > 720 else d


def _first_class(svc: dict) -> str:
  nums = [str(c.get("number") or "?") for c in _coach_list(svc) if str(c.get("coachClass") or "").lower().startswith("first")]
  return ", ".join(nums)


def _formation_summary(svc: dict) -> str:
  """'8 coaches · 🟡 55% full · 1st: 1, 2' (only the parts National Rail gives)."""
  parts = []
  n = _length(svc)
  if n:
    parts.append(f"{n} coach" + ("" if n == 1 else "es"))
  load = _avg_load(svc)
  if load is not None:
    parts.append(f"{_load_icon(load)} {load}% full")
  first = _first_class(svc)
  if first:
    parts.append(f"1st: {first}")
  return " · ".join(parts)


DIAGRAM_KEY = "-# ◀ front of train · 🟩 quiet · 🟨 busy · 🟥 very busy · 🟦 first class · ⬜ standard / no busy data"
RTT_BASE = "https://www.realtimetrains.co.uk/search/detailed/gb-nr:"


def _diagram(svc: dict) -> str:
  """One block per coach, front first: coloured by how busy it is when the operator shares that."""
  coaches = _coach_list(svc)
  blocks = []
  for c in coaches[:16]:
    if c.get("loadingSpecified") and isinstance(c.get("loading"), (int, float)):
      pct = c["loading"]
      blocks.append("🟩" if pct < 40 else "🟨" if pct < 70 else "🟥")
    elif str(c.get("coachClass") or "").lower().startswith("first"):
      blocks.append("🟦")
    else:
      blocks.append("⬜")
  if not blocks:
    blocks = ["⬜"] * min(_length(svc), 16)
  return ("◀ " + "".join(blocks)) if blocks else ""


def _rtt_url(board: dict, svc: dict) -> str:
  """Realtime Trains search that lists this train first (LDBWS has no RTT service UID)."""
  arr = _is_arr(board)
  crs = str(board.get("crs") or "").upper()
  sched = _clock(_sched(svc, arr)) or "00:00"
  now = datetime.datetime.now(LONDON)
  day = now.date()
  hhmm = int(sched[:2]) * 60 + int(sched[3:])
  now_m = now.hour * 60 + now.minute
  if hhmm < now_m - 12 * 60:
    day += datetime.timedelta(days=1)  # just after midnight on the board
  elif hhmm > now_m + 12 * 60:
    day -= datetime.timedelta(days=1)
  stamp = f"{day.isoformat()}/{sched.replace(':', '')}"
  if arr:
    return f"{RTT_BASE}{crs}/{stamp}/arrivals"
  dests = svc.get("destination") or []
  to = str((dests[0] or {}).get("crs") or "").upper() if dests else ""
  if to and to != crs:
    return f"{RTT_BASE}{crs}/to/gb-nr:{to}/{stamp}"
  return f"{RTT_BASE}{crs}/{stamp}"


def _rtt_view(board: dict, svc: dict) -> discord.ui.View:
  view = discord.ui.View()
  view.add_item(discord.ui.Button(label="View on Realtime Trains", emoji="🔗", url=_rtt_url(board, svc)))
  return view


def _services(board: dict) -> List[dict]:
  out = []
  for key in ("trainServices", "busServices", "ferryServices"):
    out.extend(board.get(key) or [])
  # Keep the order the board gives, but make sure everything has a scheduled time.
  arr = _is_arr(board)
  return [s for s in out if _clock(_sched(s, arr))]


class ServiceSelect(discord.ui.Select):
  def __init__(self, board_view: "BoardView"):
    self.board_view = board_view
    options = []
    arr = _is_arr(board_view.board)
    for i, svc in enumerate(board_view.services[:25]):
      dest = _far_end(svc, arr)
      etd = _est(svc, arr)
      label = _fit(f"{_sched(svc, arr)} {'from ' if arr else ''}{dest}", 100)
      bits = [etd, f"Plat {svc.get('platform') or '-'}", _formation_summary(svc), str(svc.get("operator") or "")]
      desc = _fit(" · ".join(b for b in bits if b), 100)
      options.append(discord.SelectOption(label=label, value=str(i), description=desc))
    super().__init__(placeholder="Show calling points & coaches for a train…", options=options, min_values=1, max_values=1)

  async def callback(self, interaction: discord.Interaction):
    bv = self.board_view
    pager = TrainPager(bv.cog, bv.board, bv.services, start=int(self.values[0]) + 1)
    await interaction.response.send_message(embed=pager.page(), view=pager, ephemeral=True)


class TrainPager(discord.ui.View):
  """Page 1 is the formations overview, then one detailed page per train."""

  def __init__(self, cog: "NationalRail", board: dict, services: List[dict], start: int = 0):
    super().__init__(timeout=600)
    self.cog = cog
    self.board = board
    self.services = services
    self.total = len(services) + 1
    self.index = max(0, min(start, self.total - 1))
    self.link: Optional[discord.ui.Button] = None
    self._sync()

  def page(self) -> discord.Embed:
    if self.index == 0:
      e = self.cog.formations_embed(self.board, self.services)
    else:
      e = self.cog.service_embed(self.board, self.services[self.index - 1])
    e.set_footer(text=f"Page {self.index + 1} of {self.total} · {CREDIT}")
    return e

  def _sync(self):
    self.first.disabled = self.index == 0
    self.prev.disabled = self.index == 0
    self.next.disabled = self.index >= self.total - 1
    self.counter.label = f"{self.index + 1} / {self.total}"
    if self.link is not None:
      self.remove_item(self.link)
      self.link = None
    if self.index > 0:
      self.link = discord.ui.Button(label="Realtime Trains", emoji="🔗", url=_rtt_url(self.board, self.services[self.index - 1]), row=1)
      self.add_item(self.link)

  async def _go(self, interaction: discord.Interaction, index: int):
    self.index = max(0, min(index, self.total - 1))
    self._sync()
    await interaction.response.edit_message(embed=self.page(), view=self)

  @discord.ui.button(label="Overview", emoji="🚃", style=discord.ButtonStyle.primary, row=0)
  async def first(self, interaction: discord.Interaction, button: discord.ui.Button):
    await self._go(interaction, 0)

  @discord.ui.button(emoji="⬅️", style=discord.ButtonStyle.secondary, row=0)
  async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
    await self._go(interaction, self.index - 1)

  @discord.ui.button(label="1 / 1", style=discord.ButtonStyle.secondary, disabled=True, row=0)
  async def counter(self, interaction: discord.Interaction, button: discord.ui.Button):
    pass

  @discord.ui.button(emoji="➡️", style=discord.ButtonStyle.secondary, row=0)
  async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
    await self._go(interaction, self.index + 1)


class BoardView(discord.ui.View):
  def __init__(self, cog: "NationalRail", author_id: int, crs: str, filter_crs: Optional[str], board: dict, rows: int = NUM_ROWS):
    super().__init__(timeout=300)
    self.rows = rows
    self.cog = cog
    self.author_id = author_id
    self.crs = crs
    self.filter_crs = filter_crs
    self.message: Optional[discord.Message] = None
    self._load(board)

  def _load(self, board: dict):
    self.board = board
    self.services = _services(board)[: self.rows]
    for item in list(self.children):
      if isinstance(item, ServiceSelect):
        self.remove_item(item)
    if self.services:
      self.add_item(ServiceSelect(self))

  @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary)
  async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
    if interaction.user.id != self.author_id:
      await interaction.response.send_message(embed=_error("Only the person who asked for this board can refresh it."), ephemeral=True)
      return
    wait = self.cog.station_wait(interaction.user.id, self.crs)
    if wait:
      await interaction.response.send_message(embed=_error(f"Please wait **{wait}s** before refreshing this station again."), ephemeral=True)
      return
    await interaction.response.defer()
    try:
      board = await self.cog.fetch_board(self.crs, self.filter_crs, _is_arr(self.board))
    except NationalRailError as e:
      await interaction.followup.send(embed=_error(str(e)), ephemeral=True)
      return
    self._load(board)
    await interaction.edit_original_response(embeds=self.cog.board_embeds(board, self.filter_crs, self.rows), view=self)

  @discord.ui.button(label="Trains & formations", emoji="🚃", style=discord.ButtonStyle.primary)
  async def formations(self, interaction: discord.Interaction, button: discord.ui.Button):
    pager = TrainPager(self.cog, self.board, self.services)
    await interaction.response.send_message(embed=pager.page(), view=pager, ephemeral=True)

  async def on_timeout(self):
    for item in self.children:
      item.disabled = True
    if self.message:
      try:
        await self.message.edit(view=self)
      except discord.HTTPException:
        pass


class StationPicker(discord.ui.View):
  """Dropdown shown when a station name matches more than one station."""

  def __init__(self, author_id: int, matches: List[dict]):
    super().__init__(timeout=60)
    self.author_id = author_id
    self.choice: Optional[str] = None
    self.message: Optional[discord.Message] = None
    select = discord.ui.Select(
        placeholder="Choose the station…",
        options=[discord.SelectOption(label=_fit(m["name"], 100), value=m["crs"], description=m["crs"]) for m in matches[:25]],
    )
    select.callback = self._picked
    self.select = select
    self.add_item(select)

  async def _picked(self, interaction: discord.Interaction):
    if interaction.user.id != self.author_id:
      await interaction.response.send_message(embed=_error("This menu isn't for you."), ephemeral=True)
      return
    self.choice = self.select.values[0]
    await interaction.response.edit_message(embed=_embed("✅ Station selected", f"Loading **{self.choice}**…"), view=None)
    self.stop()

  async def on_timeout(self):
    if self.message:
      try:
        await self.message.edit(embed=_embed("⌛ Timed out", "No station was picked.", discord.Color.greyple()), view=None)
      except discord.HTTPException:
        pass


class NationalRail(commands.Cog):
  """National Rail Enquiries live departure boards for Great Britain."""

  def __init__(self, bot):
    self.bot = bot
    self.config = Config.get_conf(self, identifier=492089091320446977, force_registration=True)
    self.config.register_global(user_agent="Red-DiscordBot (NationalRail Cog)")
    self.session: Optional[aiohttp.ClientSession] = None
    self._cache: Dict[Tuple[str, str, str], Tuple[float, object]] = {}
    self._inflight: Dict[Tuple[str, str, str], asyncio.Task] = {}
    self._recent_calls: List[float] = []
    self._station_calls: Dict[Tuple[int, str], float] = {}
    # API stats since the cog loaded: plain counters plus 24 hourly buckets, so memory stays tiny.
    self._api = {
        "total": 0, "ok": 0, "failed": 0, "rate_limited": 0, "auth_failed": 0, "cache_hits": 0,
        "total_time": 0.0, "last": None, "endpoints": {}, "hours": {}, "since": time.time(),
    }
    self.stations: List[dict] = []
    self._by_crs: Dict[str, dict] = {}

  async def cog_load(self):
    self.session = aiohttp.ClientSession()
    path = bundled_data_path(self) / "uk-stations.json"
    with open(path, encoding="utf-8") as f:
      self.stations = sorted(json.load(f), key=lambda s: s["name"])
    self._by_crs = {s["crs"].upper(): s for s in self.stations}

  async def cog_unload(self):
    for task in self._inflight.values():
      task.cancel()
    if self.session:
      await self.session.close()

  async def red_delete_data_for_user(self, **kwargs):
    return  # nothing stored per user

  async def cog_check(self, ctx: commands.Context) -> bool:
    """Every reply is an embed, so prefix commands need Embed Links (and Send Messages) in the channel.

    Slash commands reply through the interaction, which doesn't need channel permissions.
    Raising BotMissingPermissions makes Red tell the user what's missing instead of a 403 traceback.
    """
    if ctx.interaction is None and ctx.guild is not None:
      perms = ctx.channel.permissions_for(ctx.me)
      missing = [name for name, ok in (("send_messages", perms.send_messages), ("embed_links", perms.embed_links)) if not ok]
      if missing:
        raise commands.BotMissingPermissions(missing)
    return True

  # ---- API

  async def _api_settings(self, arr: bool = False) -> Tuple[str, str, bool]:
    """(key, base URL, via_hub). Everything goes through the Kieranl29 Productions Data Hub when a hub key is set."""
    tokens = await self.bot.get_shared_api_tokens(TOKEN_SERVICE)
    hub_key = (tokens.get("hub_key") or "").strip()
    if hub_key:
      return hub_key, (tokens.get("hub_url") or DEFAULT_HUB_URL).strip().rstrip("/"), True
    if arr:
      # Arrivals use their own product; fall back to the departures key if no separate one is set.
      key = (tokens.get("arr_key") or tokens.get("ldbws_key") or "").strip()
      base = (tokens.get("arr_url") or DEFAULT_ARR_URL).strip()
    else:
      key = (tokens.get("ldbws_key") or "").strip()
      base = (tokens.get("ldbws_url") or DEFAULT_LDBWS_URL).strip()
    # Accept the product root (…/LDBWS) or a full operation URL pasted from the docs.
    base = re.sub(r"/api/.*$", "", base, flags=re.I).rstrip("/")
    return key, base, False

  def _under_cap(self) -> bool:
    cutoff = time.monotonic() - 60
    self._recent_calls = [t for t in self._recent_calls if t >= cutoff]
    return len(self._recent_calls) < MAX_PER_MINUTE

  async def _fetch_uncached(self, crs: str, filter_crs: Optional[str], arr: bool = False) -> dict:
    key, base, via_hub = await self._api_settings(arr)
    if not key or not base.lower().startswith("https://"):
      raise NationalRailError(
          "National Rail isn't set up yet. The bot owner needs to run "
          f"`[p]set api {TOKEN_SERVICE} hub_key,<Kieranl29 hub key>` (see `[p]nrset`)."
      )
    if not self._under_cap():
      raise NationalRailError(f"National Rail: {MAX_PER_MINUTE} calls a minute reached, try again shortly.")
    self._recent_calls.append(time.monotonic())
    t0 = time.monotonic()

    params = {"numRows": str(NUM_ROWS), "timeWindow": str(TIME_WINDOW_MINS)}
    if filter_crs:
      params["filterCrs"] = filter_crs
      params["filterType"] = "from" if arr else "to"
    op = "GetArrBoardWithDetails" if arr else "GetDepBoardWithDetails"
    headers = {"Accept": "application/json", "User-Agent": await self.config.user_agent()}
    if via_hub:
      # Kieranl29 Productions Data Hub, a proxy to National Rail LDBWS (same JSON):
      #   departures: GET {hub}/ldbws/departures/{CRS}?…   (cached on the hub)
      #   arrivals:   GET {hub}/ldbws/raw/api/20220120/GetArrBoardWithDetails/{CRS}?…   (raw passthrough)
      if arr:
        url = f"{base}/ldbws/raw/api/{API_VERSION}/{op}/{crs}"
      else:
        url = f"{base}/ldbws/departures/{crs}"
      headers["Authorization"] = f"Bearer {key}"
    else:
      url = f"{base}/api/{API_VERSION}/{op}/{crs}"
      headers["x-apikey"] = key
    try:
      async with self.session.get(url, params=params, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
        text = await resp.text()
        status = resp.status
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
      self._note_api(op, 0, time.monotonic() - t0)
      raise NationalRailError(f"National Rail is unreachable right now ({type(e).__name__}).")
    self._note_api(op, status, time.monotonic() - t0)
    if status == 429:
      raise NationalRailError("National Rail rate limit reached, try again in a minute.")
    if status in (401, 403) and via_hub:
      raise NationalRailError(
          f"The Kieranl29 Productions Data Hub refused the API key (HTTP {status}). "
          f"Check it with `[p]set api {TOKEN_SERVICE} hub_key,<key>`."
      )
    if status in (401, 403):
      if arr:
        raise NationalRailError(
            f"National Rail refused the arrivals key (HTTP {status}). Arrivals need the **Live Arrival and "
            f"Departure Boards** product: `[p]set api {TOKEN_SERVICE} arr_key,<key>` (see `[p]nrset`)."
        )
      raise NationalRailError(f"National Rail refused the API key (HTTP {status}). Check the LDBWS key.")
    if status in (400, 404, 500) and "invalid crs" in text.lower():
      raise NationalRailError(f"National Rail doesn't know the station **{crs}**.")
    if arr and "routefailed" in text.lower():
      # National Rail's gateway answers this when the key's product has no GetArrBoardWithDetails.
      raise NationalRailError(
          "Arrivals aren't switched on yet: the National Rail product behind "
          + ("the Kieranl29 Productions Data Hub" if via_hub else "this key")
          + " is departures-only. It needs the **Live Arrival and Departure Boards** product on raildata.org.uk."
      )
    if status >= 400:
      raise NationalRailError(f"National Rail returned HTTP {status}.")
    try:
      board = json.loads(text)
      board["_kind"] = "arr" if arr else "dep"
      return board
    except (ValueError, TypeError):
      raise NationalRailError("National Rail sent a reply that isn't JSON.")

  def station_wait(self, user_id: int, crs: str) -> int:
    """Seconds this person must wait before looking up / refreshing this station again (0 = go ahead, and starts a new 30s)."""
    now = time.monotonic()
    key = (user_id, crs.upper())
    last = self._station_calls.get(key, 0.0)
    if now - last < USER_COOLDOWN:
      return int(USER_COOLDOWN - (now - last)) + 1
    self._station_calls[key] = now
    if len(self._station_calls) > 1000:
      self._station_calls = {k: t for k, t in self._station_calls.items() if now - t < USER_COOLDOWN}
    return 0

  def _note_api(self, op: str, status: int, secs: float):
    a = self._api
    a["total"] += 1
    a["total_time"] += secs
    a["last"] = time.time()
    if 200 <= status < 400:
      a["ok"] += 1
    else:
      a["failed"] += 1
    if status == 429:
      a["rate_limited"] += 1
    elif status in (401, 403):
      a["auth_failed"] += 1
    a["endpoints"][op] = a["endpoints"].get(op, 0) + 1
    hour = int(time.time() // 3600)
    a["hours"][hour] = a["hours"].get(hour, 0) + 1
    for h in [h for h in a["hours"] if h < hour - 23]:
      del a["hours"][h]

  def get_api_stats(self) -> dict:
    """National Rail API stats since the cog loaded (used by `nationalrail apistats`; other cogs can call it too)."""
    a = self._api
    hour = int(time.time() // 3600)
    return {
        "total_requests": a["total"],
        "successful_requests": a["ok"],
        "failed_requests": a["failed"],
        "rate_limited_requests": a["rate_limited"],
        "auth_failed_requests": a["auth_failed"],
        "cache_hits": a["cache_hits"],
        "success_rate": (a["ok"] * 100 / a["total"]) if a["total"] else 0.0,
        "avg_response_time": (a["total_time"] / a["total"]) if a["total"] else 0.0,
        "requests_last_24h": sum(c for h, c in a["hours"].items() if h > hour - 24),
        "requests_last_minute": len([t for t in self._recent_calls if t >= time.monotonic() - 60]),
        "max_per_minute": MAX_PER_MINUTE,
        "endpoint_usage": dict(a["endpoints"]),
        "last_request": a["last"],
        "since": a["since"],
    }

  def api_stats_embed(self) -> discord.Embed:
    s = self.get_api_stats()
    served = s["total_requests"] + s["cache_hits"]
    hit_rate = f"{s['cache_hits'] * 100 / served:.1f}%" if served else "-"
    e = discord.Embed(
        title="🚆 National Rail API Statistics",
        description=f"Darwin LDBWS via the Kieranl29 Productions Data Hub · since <t:{int(s['since'])}:R>",
        color=NRE_RED,
    )
    last = f"<t:{int(s['last_request'])}:R>" if s["last_request"] else "Never"
    e.add_field(
        name="📈 Overall Stats",
        value=f"**Total Requests:** {s['total_requests']:,}\n**Success Rate:** {s['success_rate']:.1f}%\n**Last Request:** {last}",
        inline=True,
    )
    e.add_field(
        name="✅ Success/Failure",
        value=f"**Successful:** {s['successful_requests']:,}\n**Failed:** {s['failed_requests']:,}\n**Rate Limited:** {s['rate_limited_requests']:,}",
        inline=True,
    )
    e.add_field(
        name="🗄️ Cache",
        value=f"**Cache Hits:** {s['cache_hits']:,}\n**Hit Rate:** {hit_rate}",
        inline=True,
    )
    e.add_field(
        name="⚡ Performance",
        value=(
            f"**Avg Response:** {s['avg_response_time']:.3f}s\n**Last 24h:** {s['requests_last_24h']:,} requests\n"
            f"**Last minute:** {s['requests_last_minute']}/{s['max_per_minute']}"
        ),
        inline=True,
    )
    if s["endpoint_usage"]:
      e.add_field(
          name="🔗 Endpoints",
          value="\n".join(f"**{k}:** {v:,}" for k, v in sorted(s["endpoint_usage"].items(), key=lambda kv: -kv[1])),
          inline=True,
      )
    if s["auth_failed_requests"]:
      e.add_field(name="⚠️ Error Details", value=f"**Auth Failed:** {s['auth_failed_requests']:,}", inline=True)
    e.set_footer(text=CREDIT + " · counts reset when the cog reloads")
    return e

  def api_stats_charts(self) -> List[discord.Embed]:
    """QuickChart graphs for the API stats, in the same style as SkySearch's apistats."""
    s = self.get_api_stats()
    charts: List[Tuple[str, dict, int]] = []
    ok, failed = s["successful_requests"], s["failed_requests"]
    if ok + failed:
      charts.append(("Success vs Failure", {
          "type": "pie",
          "data": {"labels": ["Successful", "Failed"], "datasets": [{"data": [ok, failed], "backgroundColor": ["#2ecc71", "#e74c3c"]}]},
          "options": {"plugins": {"legend": {"position": "bottom"}}},
      }, 600))
    calls, hits = s["total_requests"], s["cache_hits"]
    if calls + hits:
      charts.append(("API calls vs Cache hits", {
          "type": "doughnut",
          "data": {"labels": ["Sent to National Rail", "Served from cache"], "datasets": [{"data": [calls, hits], "backgroundColor": ["#e21e26", "#3498db"]}]},
          "options": {"plugins": {"legend": {"position": "bottom"}}},
      }, 600))
    if s["endpoint_usage"]:
      items = sorted(s["endpoint_usage"].items(), key=lambda kv: -kv[1])
      charts.append(("Requests by endpoint", {
          "type": "bar",
          "data": {"labels": [k for k, _ in items], "datasets": [{"label": "Requests", "data": [v for _, v in items], "backgroundColor": "#f1c40f"}]},
          "options": {"indexAxis": "y", "plugins": {"legend": {"display": False}}, "scales": {"x": {"beginAtZero": True}}},
      }, 800))
    hours = self._api["hours"]
    if hours:
      now_h = int(time.time() // 3600)
      span = range(now_h - 23, now_h + 1)
      labels = [datetime.datetime.fromtimestamp(h * 3600, LONDON).strftime("%H:00") for h in span]
      charts.append(("Requests per hour (last 24h, UK time)", {
          "type": "bar",
          "data": {"labels": labels, "datasets": [{"label": "Requests", "data": [hours.get(h, 0) for h in span], "backgroundColor": "#e21e26"}]},
          "options": {"plugins": {"legend": {"display": False}}, "scales": {"y": {"beginAtZero": True, "ticks": {"precision": 0}}}},
      }, 900))
    embeds = []
    for title, cfg, width in charts:
      url = (
          "https://quickchart.io/chart?width=" + str(width) + "&height=300&format=png&backgroundColor=transparent&devicePixelRatio=2&c="
          + urllib.parse.quote(json.dumps(cfg, separators=(",", ":")))
      )
      e = discord.Embed(title=title, color=NRE_RED)
      e.set_image(url=url)
      embeds.append(e)
    return embeds

  async def fetch_board(self, crs: str, filter_crs: Optional[str] = None, arr: bool = False) -> dict:
    """One board, cached for a minute per board type + station + filter."""
    cache_key = ("arr" if arr else "dep", crs, filter_crs or "")
    hit = self._cache.get(cache_key)
    if hit and hit[0] > time.monotonic():
      self._api["cache_hits"] += 1
      if isinstance(hit[1], NationalRailError):
        raise hit[1]
      return hit[1]
    task = self._inflight.get(cache_key)
    if task is None:
      task = asyncio.ensure_future(self._fetch_uncached(crs, filter_crs, arr))
      self._inflight[cache_key] = task
      try:
        result = await asyncio.shield(task)
        self._cache[cache_key] = (time.monotonic() + CACHE_TTL, result)
      except NationalRailError as e:
        self._cache[cache_key] = (time.monotonic() + ERROR_TTL, e)
        raise
      finally:
        self._inflight.pop(cache_key, None)
      if len(self._cache) > 300:
        now = time.monotonic()
        self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
      return result
    return await asyncio.shield(task)

  # ---- stations

  def search_stations(self, query: str) -> List[dict]:
    q = query.strip().lower()
    if not q:
      return []
    exact = [s for s in self.stations if s["name"].lower() == q or s["crs"].lower() == q]
    if exact:
      return exact
    starts = [s for s in self.stations if s["name"].lower().startswith(q)]
    contains = [s for s in self.stations if q in s["name"].lower() and s not in starts]
    return starts + contains

  async def resolve_station(self, ctx: commands.Context, query: str) -> Optional[str]:
    query = query.strip()
    if CRS_RE.match(query) and query.upper() in self._by_crs:
      return query.upper()
    matches = self.search_stations(query)
    if not matches:
      if CRS_RE.match(query):
        return query.upper()  # unknown to our list; let National Rail decide
      await ctx.send(embed=_error(f"No station found matching **{query}**.\nTry `/nationalrail search` to look it up."))
      return None
    if len(matches) == 1:
      return matches[0]["crs"]
    embed = _embed(f"🔎 Several stations match '{_fit(query, 60)}'", "Pick the one you meant from the menu below.", discord.Color.orange())
    view = StationPicker(ctx.author.id, matches)
    view.message = await ctx.send(embed=embed, view=view)
    await view.wait()
    return view.choice

  def station_name(self, crs: str) -> str:
    s = self._by_crs.get(crs.upper())
    return s["name"] if s else crs.upper()

  # ---- embeds

  def board_embed(self, board: dict, filter_crs: Optional[str], rows: int = NUM_ROWS) -> discord.Embed:
    name = board.get("locationName") or board.get("crs") or "?"
    crs = board.get("crs") or ""
    arr = _is_arr(board)
    word = "Arrivals" if arr else "Departures"
    title = f"{'🛬' if arr else '🚉'} {name} ({crs}) — {word}"
    if filter_crs:
      via = board.get('filterLocationName') or self.station_name(filter_crs)
      title += f" from {via}" if arr else f" calling at {via}"
    services = _services(board)[:rows]

    if services:
      lines = [f"{'Time':<5} {'From' if arr else 'Destination':<19} {'Plat':<4} {'Car':<3} Expected"]
      for svc in services:
        dest = _far_end(svc, arr)
        kind = str(svc.get("serviceType") or "train").lower()
        if kind == "bus":
          dest = "🚌" + dest
        elif kind == "ferry":
          dest = "⛴" + dest
        plat = str(svc.get("platform") or ("BUS" if kind == "bus" else "-"))
        cars = str(_length(svc) or "-")
        est = _est(svc, arr)
        late = _delay(svc, arr)
        if late > 0 and not svc.get("isCancelled"):
          est += f" +{late}"
        lines.append(f"{_sched(svc, arr):<5} {_fit(dest, 19):<19} {_fit(plat, 4):<4} {cars:<3} {est}")
      desc = "```\n" + "\n".join(lines) + "\n```"
      desc += "\nCar = coaches. Use 🚃 **Trains & formations** or pick a train below for coach details, calling points and Realtime Trains links."
    else:
      desc = f"No {word.lower()} in the next two hours."
      if board.get("areServicesAvailable") is False:
        desc = f"Live {word.lower()} aren't available for this station right now."

    embed = discord.Embed(title=_fit(title, 256), description=desc, color=NRE_RED, timestamp=discord.utils.utcnow())
    embed.set_author(name=f"Live {word.lower()} · National Rail")
    generated = str(board.get("generatedAt") or "")
    stamp = generated[11:16] if len(generated) >= 16 else ""
    embed.set_footer(text=CREDIT + (f" · updated {stamp}" if stamp else ""))
    return embed

  def board_embeds(self, board: dict, filter_crs: Optional[str], rows: int = NUM_ROWS) -> List[discord.Embed]:
    """The board, then (only when there is something to say) delays & cancellations and station messages."""
    arr = _is_arr(board)
    services = _services(board)[:rows]
    embeds = [self.board_embed(board, filter_crs, rows)]

    cancelled, delayed = [], []
    for svc in services:
      label = f"**{_sched(svc, arr)} {'from' if arr else 'to'} {_far_end(svc, arr)}**"
      if svc.get("isCancelled"):
        why = _reason(svc.get("cancelReason") or "")
        cancelled.append(f"❌ {label}" + (f"\n-# {why}" if why else ""))
      elif svc.get("delayReason") or _delay(svc, arr) > 0 or str(svc.get("eta" if arr else "etd") or "").lower() == "delayed":
        late = _delay(svc, arr)
        when = f" · expected {_clock(svc.get('eta' if arr else 'etd'))} (+{late} min)" if late > 0 else " · delayed"
        why = _reason(svc.get("delayReason") or "")
        delayed.append(f"⏱️ {label}{when}" + (f"\n-# {why}" if why else ""))
    if cancelled or delayed:
      e = discord.Embed(title="⚠️ Delays & cancellations", color=discord.Color.orange())
      if cancelled:
        e.add_field(name=f"Cancelled ({len(cancelled)})", value=_fit("\n".join(cancelled), 1024), inline=False)
      if delayed:
        e.add_field(name=f"Delayed ({len(delayed)})", value=_fit("\n".join(delayed), 1024), inline=False)
      on_time = len(services) - len(cancelled) - len(delayed)
      e.set_footer(text=f"{on_time} of {len(services)} trains on time")
      embeds.append(e)

    messages = [_strip_html(m.get("Value") or m.get("value") or "") for m in board.get("nrccMessages") or []]
    messages = [m for m in messages if len(m) >= 3]
    if messages:
      e = discord.Embed(title=f"📢 Station messages — {board.get('locationName', '')}", color=discord.Color.gold())
      e.description = _fit("\n\n".join(f"• {m}" for m in messages[:5]), 4096)
      e.set_footer(text=CREDIT)
      embeds.append(e)
    return embeds

  def service_embed(self, board: dict, svc: dict) -> discord.Embed:
    arr = _is_arr(board)
    dest = _far_end(svc, False)
    origin = _far_end(svc, True)
    cancelled = bool(svc.get("isCancelled"))
    etd = _est(svc, arr)
    here = board.get("locationName", "")
    title = f"{_sched(svc, arr)} {origin} → {here}" if arr else f"{_sched(svc, arr)} {here} → {dest}"
    embed = discord.Embed(
        title=_fit(title, 256),
        url=_rtt_url(board, svc),
        color=discord.Color.dark_grey() if cancelled else NRE_RED,
    )
    late = _delay(svc, arr)
    if late > 0 and not cancelled:
      etd += f" ({late} min late)"
    elif late < 0:
      etd += f" ({-late} min early)"
    embed.add_field(name="Expected", value=etd or "-", inline=True)
    embed.add_field(name="Platform", value=str(svc.get("platform") or "-"), inline=True)
    embed.add_field(name="Operator", value=str(svc.get("operator") or "-"), inline=True)
    coaches = _length(svc)
    if coaches:
      notes = []
      if svc.get("detachFront"):
        notes.append("front coaches detach")
      if svc.get("isReverseFormation"):
        notes.append("reverse formation")
      embed.add_field(name="Coaches", value=str(coaches) + (f" ({', '.join(notes)})" if notes else ""), inline=True)
    embed.add_field(name="Going to" if arr else "From", value=dest if arr else origin, inline=True)
    diagram = _diagram(svc)
    if diagram:
      embed.add_field(name="Formation", value=diagram + "\n" + DIAGRAM_KEY, inline=False)
    coach_lines = []
    for c in _coach_list(svc):
      cls = "1st" if str(c.get("coachClass") or "").lower().startswith("first") else "Std"
      line = f"{str(c.get('number') or '?'):>2} {cls:<3}"
      if c.get("loadingSpecified") and isinstance(c.get("loading"), (int, float)):
        pct = int(c["loading"])
        line += f" {_load_bar(pct)} {pct:>3}%"
      toilet = c.get("toilet")
      if isinstance(toilet, dict) and toilet.get("Value") and toilet.get("Value") != "None":
        line += " 🚻"
      coach_lines.append(line)
    if coach_lines:
      avg = _avg_load(svc)
      head = f"Coaches & loading — {_load_icon(avg)} {avg}% full on average" if avg is not None else "Coaches"
      embed.add_field(name=head, value=_fit("```\n" + "\n".join(coach_lines) + "\n```", 1024), inline=False)
    flags = []
    if svc.get("futureCancellation"):
      flags.append("⚠️ Cancelled further along its route")
    if svc.get("futureDelay"):
      flags.append("⏱️ Expected to be delayed further along its route")
    if svc.get("isCircularRoute"):
      flags.append("🔁 Circular route")
    if flags:
      embed.add_field(name="Notes", value="\n".join(flags), inline=False)
    reason = svc.get("cancelReason") if cancelled else svc.get("delayReason")
    if reason:
      embed.add_field(name="Reason", value=_fit(_reason(reason), 1024), inline=False)

    lists = svc.get("previousCallingPoints" if arr else "subsequentCallingPoints") or []
    points = (lists[0].get("callingPoint") if lists else None) or []
    lines = []
    for cp in points:
      name = cp.get("locationName") or "?"
      st = _clock(cp.get("st")) or "--:--"
      et = str(cp.get("at") or cp.get("et") or "")
      if cp.get("isCancelled"):
        et = "Cancelled"
      lines.append(f"{st}  {_fit(name, 26):<26} {et}")
    if lines:
      text = "```\n" + "\n".join(lines) + "\n```"
      if len(text) > 1024:
        keep = []
        for line in lines:
          if len("\n".join(keep + [line])) > 990:
            keep.append("…")
            break
          keep.append(line)
        text = "```\n" + "\n".join(keep) + "\n```"
      embed.add_field(name="Called at" if arr else "Calling at", value=text, inline=False)
    embed.set_footer(text=CREDIT)
    return embed

  def formations_embed(self, board: dict, services: List[dict]) -> discord.Embed:
    arr = _is_arr(board)
    lines = []
    for svc in services:
      summary = _formation_summary(svc) or "no coach info"
      est = _est(svc, arr)
      late = _delay(svc, arr)
      if late > 0 and not svc.get("isCancelled"):
        est += f" (+{late})"
      extra = [f"Plat {svc.get('platform') or '-'}", est, str(svc.get("operator") or "")]
      lines.append(
          f"**[{_sched(svc, arr)} {'from ' if arr else ''}{_far_end(svc, arr)}]({_rtt_url(board, svc)})** — {summary}\n"
          + (f"{_diagram(svc)}\n" if _diagram(svc) else "")
          + f"-# {' · '.join(x for x in extra if x)}"
      )
    e = discord.Embed(
        title=_fit(f"🚃 Train formations — {board.get('locationName', '')}", 256),
        description=_fit("\n".join(lines) or "No trains on this board.", 4096),
        color=NRE_RED,
    )
    if any(_avg_load(svc) is not None for svc in services):
      e.add_field(name="Key", value=DIAGRAM_KEY, inline=False)
    elif services:
      e.add_field(
          name="How busy?",
          value="The train companies at this station only share coach counts, not how full each coach is.\n" + DIAGRAM_KEY,
          inline=False,
      )
    e.set_footer(text=CREDIT)
    return e

  # ---- autocomplete

  async def _station_autocomplete(self, interaction: discord.Interaction, current: str):
    matches = self.search_stations(current) if current else self.stations
    return [app_commands.Choice(name=_fit(f"{s['name']} ({s['crs']})", 100), value=s["crs"]) for s in matches[:25]]

  # ---- commands

  @commands.hybrid_group(name="nationalrail", aliases=["nr", "ukrail"])
  async def nationalrail(self, ctx: commands.Context):
    """National Rail (Great Britain) live departure boards."""
    if ctx.invoked_subcommand is None:
      await ctx.send_help()

  async def _send_board(self, ctx: commands.Context, station: str, calling_at: Optional[str], arr: bool = False, rows: Optional[int] = None):
    rows = rows or NUM_ROWS
    crs = await self.resolve_station(ctx, station)
    if not crs:
      return
    wait = self.station_wait(ctx.author.id, crs)
    if wait:
      await ctx.send(embed=_error(f"You looked up **{self.station_name(crs)}** a moment ago. Try again in **{wait}s**."), ephemeral=True)
      return
    filter_crs = None
    if calling_at:
      filter_crs = await self.resolve_station(ctx, calling_at)
      if not filter_crs:
        return
    async with ctx.typing():
      try:
        board = await self.fetch_board(crs, filter_crs, arr)
      except NationalRailError as e:
        await ctx.send(embed=_error(str(e).replace("[p]", ctx.clean_prefix)))
        return
    view = BoardView(self, ctx.author.id, crs, filter_crs, board, rows)
    view.message = await ctx.send(embeds=self.board_embeds(board, filter_crs, rows), view=view)

  @nationalrail.command(name="departures", aliases=["board", "dep", "deps"])
  @app_commands.describe(
      station="Station name or 3-letter code, e.g. Cardiff Central or CDF",
      rows="How many trains to show, 1-10 (default 10)",
      calling_at="Only show trains calling at this station (optional)",
  )
  @app_commands.autocomplete(station=_station_autocomplete, calling_at=_station_autocomplete)
  async def nr_departures(
      self, ctx: commands.Context, station: str, rows: Optional[commands.Range[int, 1, 10]] = None, *, calling_at: Optional[str] = None
  ):
    """Show the live departure board for a station.

    Use quotes or the 3-letter code for station names with spaces in prefix commands.

    Examples:
    - `[p]nr departures PAD`
    - `[p]nr departures "Cardiff Central" Bristol Temple Meads`
    - `[p]nr departures PAD 5` (only the next 5 trains)
    """
    await self._send_board(ctx, station, calling_at, rows=rows)

  @nationalrail.command(name="arrivals", aliases=["arr", "arrs"])
  @app_commands.describe(
      station="Station name or 3-letter code, e.g. Cardiff Central or CDF",
      rows="How many trains to show, 1-10 (default 10)",
      coming_from="Only show trains that called at this station first (optional)",
  )
  @app_commands.autocomplete(station=_station_autocomplete, coming_from=_station_autocomplete)
  async def nr_arrivals(
      self, ctx: commands.Context, station: str, rows: Optional[commands.Range[int, 1, 10]] = None, *, coming_from: Optional[str] = None
  ):
    """Show the live arrivals board for a station.

    Needs the Live Arrival and Departure Boards product key (see `[p]nrset`).

    Examples:
    - `[p]nr arrivals PAD`
    - `[p]nr arrivals "Cardiff Central" Swansea`
    """
    await self._send_board(ctx, station, coming_from, arr=True, rows=rows)

  @nationalrail.command(name="service", aliases=["train"])
  @app_commands.describe(station="Station the train departs from", time="Scheduled departure time, e.g. 14:05")
  @app_commands.autocomplete(station=_station_autocomplete)
  async def nr_service(self, ctx: commands.Context, station: str, time: str):
    """Full details for one train: calling points, coaches and how busy each coach is.

    Example: `[p]nr service PAD 14:05`
    """
    want = time.strip().replace(".", ":")
    if re.match(r"^\d{3,4}$", want):
      want = want.zfill(4)[:2] + ":" + want.zfill(4)[2:]
    crs = await self.resolve_station(ctx, station)
    if not crs:
      return
    wait = self.station_wait(ctx.author.id, crs)
    if wait:
      await ctx.send(embed=_error(f"You looked up **{self.station_name(crs)}** a moment ago. Try again in **{wait}s**."), ephemeral=True)
      return
    async with ctx.typing():
      try:
        board = await self.fetch_board(crs)
      except NationalRailError as e:
        await ctx.send(embed=_error(str(e).replace("[p]", ctx.clean_prefix)))
        return
    services = _services(board)
    for i, svc in enumerate(services):
      if _sched(svc, False) == want:
        pager = TrainPager(self, board, services, start=i + 1)
        await ctx.send(embed=pager.page(), view=pager)
        return
    await ctx.send(embed=_error(f"No train scheduled at **{want}** from {self.station_name(crs)} in the next two hours."))

  @nationalrail.command(name="apistats")
  async def nr_apistats(self, ctx: commands.Context):
    """National Rail API request stats: requests, success rate, cache hits and response times."""
    await ctx.send(embeds=[self.api_stats_embed()] + self.api_stats_charts()[:9])

  @nationalrail.command(name="search", aliases=["lookup", "crs"])
  @app_commands.describe(query="Part of a station name or a 3-letter code")
  async def nr_search(self, ctx: commands.Context, *, query: str):
    """Find a station's 3-letter code (CRS)."""
    matches = self.search_stations(query)
    if not matches:
      await ctx.send(embed=_error(f"No stations found matching **{query}**."))
      return
    lines = [f"`{s['crs']}` {s['name']}" for s in matches[:20]]
    if len(matches) > 20:
      lines.append(f"…and {len(matches) - 20} more")
    embed = _embed(f"🔍 Stations matching '{query}'", "\n".join(lines))
    embed.set_footer(text=f"{len(matches)} match(es) · use the code with /nationalrail departures")
    await ctx.send(embed=embed)

  # ---- owner settings

  @commands.hybrid_group(name="nrset", invoke_without_command=True, fallback="status")
  @commands.is_owner()
  async def nrset(self, ctx: commands.Context):
    """Set up the National Rail cog and show its status."""
    key, base, via_hub = await self._api_settings()
    p = ctx.clean_prefix
    embed = _embed(
        "⚙️ National Rail setup",
        "Live departures and arrivals come from National Rail (Darwin LDBWS) through the "
        "[Kieranl29 Productions Data Hub](https://api.kl29.co.uk/docs).",
    )
    embed.add_field(
        name="Steps",
        value=(
            f"1. Add your hub key: `{p}set api {TOKEN_SERVICE} hub_key,<key>`\n"
            f"2. Optional: `{p}set api {TOKEN_SERVICE} hub_url,<url>` if your hub isn't `{DEFAULT_HUB_URL}`\n"
            f"-# Without a hub key, the cog talks to the Rail Data Marketplace directly with `ldbws_key` (and `arr_key` for arrivals)."
        ),
        inline=False,
    )
    tokens = await self.bot.get_shared_api_tokens(TOKEN_SERVICE)
    source = "✅ Kieranl29 hub" if via_hub else ("✅ Direct (ldbws_key)" if key else "❌ Not set")
    embed.add_field(name="Source", value=source, inline=True)
    embed.add_field(name="Cached boards", value=str(len(self._cache)), inline=True)
    embed.add_field(name="URL", value=f"`{base}`", inline=False)
    await ctx.send(embed=embed, ephemeral=True)

  @nrset.command(name="useragent")
  @app_commands.describe(user_agent="New User-Agent (leave empty to see the current one)")
  async def nrset_useragent(self, ctx: commands.Context, *, user_agent: Optional[str] = None):
    """View or set the User-Agent sent to National Rail."""
    if not user_agent:
      await ctx.send(embed=_embed("🔍 User-Agent", f"`{await self.config.user_agent()}`"), ephemeral=True)
      return
    await self.config.user_agent.set(user_agent)
    await ctx.send(embed=_embed("✅ User-Agent updated", f"`{user_agent}`", discord.Color.green()), ephemeral=True)

  @nrset.command(name="clearcache")
  async def nrset_clearcache(self, ctx: commands.Context):
    """Clear cached departure boards."""
    n = len(self._cache)
    self._cache.clear()
    await ctx.send(embed=_embed("🧹 Cache cleared", f"Removed {n} cached board(s).", discord.Color.green()), ephemeral=True)
