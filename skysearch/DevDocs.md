# SkySearch Helper and Utility Reference

This file explains what the main support modules in SkySearch do and how they fit together.

These modules are not user-facing commands by themselves. Instead, they provide shared logic used by the aircraft, airport, alerts, and stats features.

---

## `utils/helpers.py` — `HelperUtils`

This is the largest and most important helper module in the project.

### Main purpose
`HelperUtils` handles the glue work between raw aircraft/airport data and the Discord embed UI. It formats data for display, fetches images, checks JSON safety, and prepares feeder data for use in commands.

### Key responsibilities
- Attach a default airplane image when a lookup has no photo.
- Send embeds with a thumbnail fallback automatically.
- Validate feeder URLs and restrict them to allowed HTTPS domains.
- Fetch and normalize aircraft photos from Planespotters.
- Build aircraft info embeds with details such as:
  - callsign
  - registration
  - ICAO hex
  - altitude
  - heading
  - position
  - squawk code
  - aircraft model
  - speed
  - category
  - flight status
  - intelligence tags (military, police, emergency, etc.)
- Lookup airport information, airport images, runway data, and navaid data.
- Parse JSON input from a URL or raw text for feeder data.
- Create feeder embeds and feeder UI buttons.
- Format common aviation values for nicer display.

### Important methods
- `get_default_airplane_file()`
  - Returns the local default airplane image as a Discord file if it exists.

- `send_embed_with_default_thumbnail()`
  - Sends an embed and automatically attaches the default aircraft image when the embed is using the fallback thumbnail.

- `_ensure_http_client()`
  - Ensures the cog has a reusable `aiohttp.ClientSession`.

- `_get_allowed_feeder_domains()`
  - Returns the list of approved domains that JSON feeder URLs can come from.

- `_is_allowed_feeder_url()`
  - Allows only HTTPS URLs from approved domains.

- `_get_photo_url()`
  - Picks the best usable image URL from a Planespotters photo payload.

- `_get_planespotters_photo()`
  - Requests and normalizes the first usable aircraft photo.

- `_get_http_headers()`
  - Returns request headers with the configured User-Agent, including Planespotters-specific overrides if set.

- `get_photo_by_hex()`
  - Attempts to find a photo using a hex code, then falls back to registration or aircraft data lookup.

- `get_photo_by_aircraft_data()`
  - Convenience version that pulls the photo from a full aircraft record.

- `create_aircraft_embed()`
  - Builds the standard embed used for aircraft lookup results.

- `get_airport_data()`
  - Requests airport metadata from airport-data.com.

- `get_airport_image()`
  - Builds an OpenStreetMap static image URL for an airport.

- `get_runway_data()`
  - Fetches runway records from airportdb.io.

- `get_navaid_data()`
  - Fetches navigational aids for an airport.

- `parse_json_input()`
  - Accepts a raw JSON string or a URL pointing to JSON and validates it.

- `create_feeder_embed()`
  - Formats feeder JSON into a compact Discord embed summary.

- `create_feeder_view()`
  - Creates a view with buttons such as “View on Globe” and raw JSON links.

- `format_altitude()`, `format_speed()`, `format_position()`
  - Standardize values so they display cleanly in Discord.

---

## `utils/api.py` — `APIManager`

This module handles the shared airplanes.live API client and request tracking, plus API methods for FAA, AVWX, and OpenWeatherMap. Other integrations are implemented in `HelperUtils` or in command-specific code and are listed below.

### Main purpose
`APIManager` centralizes request headers and HTTP sessions for its integrations, and records airplanes.live request usage.

### Key responsibilities
- Select primary or fallback airplanes.live URLs.
- Attach the required API key for the main API where appropriate.
- Track request counts, success/failure stats, rate limits, and auth failures.
- Count usage by API mode and endpoint.
- Save statistics back to the bot config.
- Manage AVWX headers for weather services.
- Fetch and parse FAA airport status XML, including optional airport filtering.

### Important methods
- `get_api_url()`
  - Returns the active planes API URL.

- `get_primary_api_url()` / `get_fallback_api_url()`
  - Return the configured service URLs directly.

- `get_headers()`
  - Adds user-agent and auth information to requests.

- `get_avwx_headers()`
  - Returns the correct headers for AVWX requests.

- `get_faa_status(airport_code=None)`
  - Fetches FAA National Airspace Status from `https://nasstatus.faa.gov/api/airport-status-information`.
  - Returns ground delays, arrival/departure delays, closures, and the update time; returns `None` if the feed cannot be fetched or parsed.
  - Uses the manager's shared HTTP session and configured user-agent header.

- `clean_faa_closure_reason(raw)`
  - Removes FAA message codes and expands common abbreviations in closure descriptions.

- `_update_request_stats()`
  - Records total requests, success/failure, endpoint usage, and response time.

- `_extract_endpoint()`
  - Converts a URL into a cleaner endpoint label for statistics.

- `_save_stats_to_config()`
  - Persists stats to Red-DiscordBot config storage.

### Why it matters
This is the layer responsible for monitoring API health and making sure the bot can recover from fallback endpoints or throttling.

### FAA status flow
`AirportCommands._faa_fetch_data()` forwards to `cog.api.get_faa_status()`. The airport status command, refresh button, and scheduled FAA alert check all use this path, so FAA fetching and parsing should stay in `APIManager`; command modules should only handle the returned data and presentation.

## External APIs and services

This is the inventory of external HTTP services used by the cog. The `APIManager` request counters cover airplanes.live calls made through `make_request()`; calls made directly by helpers and command-specific integrations are not included in those counters.

### Aircraft and aviation data

| Service | Endpoints and purpose | Authentication/configuration | Code |
| --- | --- | --- | --- |
| airplanes.live | Primary aircraft lookup/search API at `https://rest.api.airplanes.live`; fallback API at `https://api.airplanes.live`. Supports aircraft lookups and filters such as hex, callsign, registration, type, squawk, military, LADD, PIA, radius, and closest aircraft. `get_stats()` separately reads `https://api.airplanes.live/stats`. | `api_mode` selects primary or fallback. The `airplanesliveapi` key is sent to the primary API; the optional general `user_agent` applies to outbound requests. | `utils/api.py` (`make_request`, `get_stats`); aircraft commands in `commands/aircraft.py` and `skysearch.py`. |
| AVWX | `https://avwx.rest/api/summary/{station}`, `/metar/{station}`, and `/taf/{station}` provide station details and aviation weather reports. | Requires the `avwx_token` global setting, sent as `Authorization: Token …`. | `utils/api.py` (`get_avwx_summary`, `get_avwx_report`); `commands/airport.py`. |
| FAA NAS Status | `https://nasstatus.faa.gov/api/airport-status-information` returns XML for airport delays and closures. | No API key; sends the optional general `user_agent`. | `utils/api.py` (`get_faa_status`); `commands/airport.py` and FAA alert checks in `skysearch.py`. |
| Planespotters | `https://api.planespotters.net/pub/photos/{hex|reg}/{value}` searches community aircraft photos by ICAO hex or registration. | Public endpoint; `planespotters_user_agent` can override the general `user_agent`. | `utils/helpers.py` (`_get_planespotters_photo`). |

### Airport and weather data

| Service | Endpoints and purpose | Authentication/configuration | Code |
| --- | --- | --- | --- |
| airport-data.com | `https://airport-data.com/api/ap_info.json` returns airport metadata and coordinates. Lookups use ICAO; forecast commands also query by IATA when appropriate. | No API key; sends the optional general `user_agent`. | `utils/helpers.py` (`get_airport_data`); `commands/airport.py` (`forecast`). |
| airportdb.io | `https://airportdb.io/api/v1/airport/{code}` supplies runway and navaid fields from an airport record. | Reads the Red shared API token named `airportdbio` from its `api_token` (or supported alias) field and passes it as `apiToken`. Runway lookup attempts the endpoint without a token if none is configured; navaid lookup reports a missing token. | `utils/helpers.py` (`get_runway_data`, `get_navaid_data`, `_get_airportdb_token`). |
| api.weather.gov (NWS) | The forecast command calls `https://api.weather.gov/points/{latitude},{longitude}`, then requests the forecast URL returned in that response. Used for U.S. airports. | No API key in this integration; sends the optional general `user_agent`. | `commands/airport.py` (`forecast`). |
| OpenWeatherMap | `https://api.openweathermap.org/data/2.5/forecast` supplies the metric forecast for non-U.S. airports. Forecast icons are loaded from `https://openweathermap.org/img/wn/{icon}@2x.png`. | Requires the `openweathermap_api` global setting, sent as the `appid` query parameter. | `utils/api.py` (`get_openweathermap_forecast`); `commands/airport.py` (`forecast`). |
| OpenStreetMap static maps | `https://staticmap.openstreetmap.de/staticmap.php` creates the airport map image embedded in airport information. The image is requested by the client displaying the embed. | No API key configured. | `utils/helpers.py` (`get_airport_image`). |

### Rendering and user-provided data

| Service | Endpoint and purpose | Authentication/configuration | Code |
| --- | --- | --- | --- |
| QuickChart | `https://quickchart.io/chart` renders chart configurations as PNG images for statistics embeds. | No API key configured; chart settings are URL-encoded in the request. | `utils/stats.py` (`_quickchart_url`, `build_stats_embed`). |
| JSON feeder URLs | `HelperUtils.parse_json_input()` can fetch user-provided JSON over HTTPS. This is not a fixed provider API: the default host allowlist is `airplanes.live` and its subdomains, with an optional runtime extension through `cog.feeder_allowed_domains`. | HTTPS and host allowlisting are enforced; redirects are disabled and response size/time are bounded. Sends the general `user_agent`. | `utils/helpers.py` (`parse_json_input`, `_is_allowed_feeder_url`). |

### External links (not data API calls)

The cog also creates links to the airplanes.live globe, Google Maps/Search, X share intents, and WhatsApp share intents. These are opened by the user or Discord client; they are not used to retrieve the cog's aircraft, airport, or weather data. Airport map images use OpenStreetMap static maps, not a Google Maps API request.

---

## `utils/export.py` — `ExportManager`

This module handles downloadable aircraft exports.

### Main purpose
`ExportManager` converts search results into shareable files the user can open outside Discord.

### Supported formats
- CSV
- PDF
- TXT
- HTML

### Important methods
- `export_aircraft_data()`
  - Builds the file name, chooses the format, and triggers the correct export writer.

- `_export_csv()`
  - Writes aircraft data as comma-separated rows.

- `_export_pdf()`
  - Creates a PDF with a compact summary table using reportlab.

- `_export_txt()`
  - Creates a plain-text export of all the fields.

- `_export_html()`
  - Generates a simple HTML table for browser viewing.

### Typical use
Aircraft lookup commands can return a file attachment so a user can save or inspect a large result set outside Discord.

---

## `utils/stats.py`

This module turns raw API stats into the embeds and charts shown in the bot’s statistics commands.

### Main functions
- `_quickchart_url()`
  - Encodes a chart config into a QuickChart URL.

- `_normalize_history()`
  - Converts stored time keys into a consistent integer-based lookup dictionary.

- `build_stats_embed()`
  - Produces the main “API statistics” embed.

- `build_stats_charts()`
  - Produces pie, doughnut, bar, and line chart embeds for different metrics.

### What it shows
- total requests
- success/failure counts
- rate limit info
- API mode usage (primary vs fallback)
- top endpoints
- hourly request trends
- selected performance metrics

---

## `utils/xml_parser.py` — `XMLParser`

This is a lightweight XML parsing utility used for XML-based API responses.

### Main purpose
When upstream data is returned as XML instead of JSON, this helper safely turns it into structured Python objects and makes it easy to query values.

### Important methods
- `parse_xml_string()`
  - Converts XML text to an `ElementTree` element.

- `find_elements()`
  - Finds matching child nodes under a given root.

- `get_text()`
  - Pulls text from a named child tag and falls back to a default value when missing.

- `fetch_and_parse_xml()`
  - Async-fetches XML from a URL and parses it immediately.

### Why it exists
It gives the bot a safe, simple parser for XML APIs without forcing the rest of the code to handle low-level XML parsing details.

---

## `utils/add_to_watchlist_view.py`

This file adds quick-action buttons to aircraft embeds.

### Main purpose
It gives users easy UI actions without needing separate commands for every action.

### Included actions
- “View on airplanes.live”
- “Post on X”
- “Send on WhatsApp”
- “Add to Watchlist”
- “Remove from Watchlist”

### Important classes
- `AddToWatchlistView`
  - Creates the whole interactive view.

- `AddToWatchlistButton`
  - Adds the aircraft to the user’s watchlist.

- `RemoveFromWatchlistButton`
  - Removes the aircraft from the user’s watchlist.

This is a convenience layer that improves the UX of lookup results and watchlist management.

---

## `utils/__init__.py`

This file is a short summary of the utility modules and acts as a simple package index for the utilities package.

---

## How the utilities work together

The best way to understand this package is to think of it as a pipeline:

1. A command or cog feature starts a request.
2. `APIManager` fetches raw data from the upstream service.
3. `HelperUtils` cleans and enriches that data for display.
4. The output is wrapped in a Discord embed, a button view, or an export file.
5. Stats and monitoring are recorded so the bot can spot failures or slow endpoints.

### End-to-end aircraft lookup flow

A normal aircraft lookup usually works like this:

```text
User runs command
    -> Skysearch cog decides which lookup to do
    -> APIManager calls airplanes.live
    -> raw aircraft dict comes back
    -> HelperUtils normalizes fields and builds an embed
    -> get_photo_by_hex() may fetch a Planespotters image
    -> create_aircraft_embed() adds details like altitude, heading, callsign, position, squawk, and status
    -> AddToWatchlistView adds action buttons
    -> final embed is sent to Discord
```

This is why `HelperUtils` is the busiest module: it takes raw API data and turns it into something the user can read quickly.

### Airport and weather flow

Airport data uses a slightly different path:

```text
User requests airport info
    -> HelperUtils.get_airport_data()
    -> airport-data.com or other metadata source is queried
    -> HelperUtils.get_airport_image() builds a static map URL
    -> runway/navaid functions fetch additional airport-specific data
    -> embed is assembled with airport details and links
```

The airport side is more about enrichment than raw flight tracking, but the same pattern still applies: fetch data, normalize it, render the response.

### Feeder JSON flow


```text
User provides JSON URL or raw JSON text
    -> HelperUtils.parse_json_input()
    -> checks HTTPS + allowed domain list
    -> reads content with a bounded size limit
    -> JSON is decoded and validated
    -> create_feeder_embed() builds a concise summary
    -> create_feeder_view() adds button links for map and raw data
```


### Watchlist interaction flow


```text
Aircraft result is displayed
    -> AddToWatchlistView creates action buttons
    -> user clicks Add to Watchlist
    -> AddToWatchlistButton validates ICAO
    -> helper watchlist functions update the saved user config
    -> user receives confirmation and later notifications via the watchlist task
```


### Stats and monitoring flow

The stats layer sits alongside the rest of the utilities:

```text
API request is executed
    -> APIManager._update_request_stats() records it
    -> endpoint, timer, mode, success/failure are captured
    -> stats.py builds summarizing embeds and chart URLs
    -> apistats commands show the results to the bot owner
```

This gives administrators visibility into which endpoints are being used and whether the bot is healthy.

### The bigger picture

The package is organized like this:

- `APIManager` = network layer
- `HelperUtils` = formatting and enrichment layer
- `ExportManager` = output/file layer
- `stats.py` = reporting/visualization layer
- `XMLParser` = XML parsing fallback
- `AddToWatchlistView` = interactive Discord UX layer

