"""
API utilities for SkySearch cog
"""

import aiohttp
import discord
from yarl import URL
from discord.ext import commands
import time
import asyncio
from collections import defaultdict
import re
from typing import Dict, Any, Optional
from .xml_parser import XMLParser


class APIManager:
    """Manages API requests and HTTP client for SkySearch."""
    
    def __init__(self, cog):
        self.cog = cog
        self.primary_api_url = "https://rest.api.airplanes.live"
        self.fallback_api_url = "https://api.airplanes.live"
        self.avwx_api_url = "https://avwx.rest/api"
        self.faa_api_url = "https://nasstatus.faa.gov/api/airport-status-information"
        self._http_timeout = aiohttp.ClientTimeout(total=20, connect=5, sock_read=15)
        self._http_client = None
        
        # Request tracking statistics - will be loaded from config
        self._request_stats = None
        
        # Hybrid saving configuration
        self._save_counter = 0
        self._save_batch_size = 10  # Save every 10 requests
        self._last_save_time = time.time()
        self._save_interval = 30  # Save every 30 seconds
        
        # Initialize stats asynchronously
        asyncio.create_task(self._initialize_stats())
    
    async def _initialize_stats(self):
        """Initialize statistics from config or use defaults."""
        try:
            # Try to load existing stats from config
            saved_stats = await self.cog.config.api_stats()
            if saved_stats:
                # Start with default stats to ensure all fields exist
                self._request_stats = self._get_default_stats()
                
                # Safely merge saved stats, validating each field
                for key, value in saved_stats.items():
                    if key in self._request_stats:
                        if key in ['endpoint_usage', 'hourly_requests', 'daily_requests']:
                            # Ensure these are defaultdicts with valid data
                            if isinstance(value, dict) and value:
                                self._request_stats[key] = defaultdict(int, value)
                            else:
                                # Keep default defaultdict if data is invalid
                                pass
                        elif key == 'api_mode_usage':
                            # Ensure api_mode_usage has both primary and fallback
                            if isinstance(value, dict):
                                self._request_stats[key] = {
                                    'primary': int(value.get('primary', 0)),
                                    'fallback': int(value.get('fallback', 0))
                                }
                        else:
                            # For numeric fields, ensure they're valid numbers
                            try:
                                if isinstance(value, (int, float)):
                                    self._request_stats[key] = value
                            except (ValueError, TypeError):
                                pass
            else:
                # Use default stats if none saved
                self._request_stats = self._get_default_stats()
        except Exception as e:
            print(f"Error loading API stats from config: {e}")
            # Fallback to default stats
            self._request_stats = self._get_default_stats()
    
    def _get_default_stats(self):
        """Get default statistics structure."""
        return {
            'total_requests': 0,
            'successful_requests': 0,
            'failed_requests': 0,
            'rate_limited_requests': 0,
            'auth_failed_requests': 0,
            'permission_denied_requests': 0,
            'api_mode_usage': {
                'primary': 0,
                'fallback': 0
            },
            'endpoint_usage': defaultdict(int),
            'hourly_requests': defaultdict(int),
            'daily_requests': defaultdict(int),
            'last_request_time': None,
            'total_response_time': 0.0,
            'avg_response_time': 0.0
        }
    
    async def get_api_url(self):
        api_mode = await self.cog.config.api_mode()
        return self.primary_api_url if api_mode == "primary" else self.fallback_api_url

    def get_primary_api_url(self):
        """Get the primary API URL."""
        return self.primary_api_url

    def get_fallback_api_url(self):
        """Get the fallback API URL."""
        return self.fallback_api_url

    def get_avwx_api_url(self):
        """Get the AVWX API URL."""
        return self.avwx_api_url

    async def get_headers(self, url=None, api_mode=None):
        """Return headers with API key for requests, if available. Only send API key for primary API."""
        headers = {}
        # Optional custom User-Agent for all outbound HTTP requests (useful for APIs that require it)
        user_agent = await self.cog.config.user_agent()
        if user_agent:
            headers["User-Agent"] = user_agent
        api_key = await self.cog.config.airplanesliveapi()
        if api_mode == "primary" and api_key:
            headers['auth'] = api_key
        return headers

    async def get_avwx_headers(self):
        """Return headers for AVWX requests."""
        headers = {}
        user_agent = await self.cog.config.user_agent()
        if user_agent:
            headers["User-Agent"] = user_agent

        token = await self.cog.config.avwx_token()
        if token:
            headers["Authorization"] = f"Token {token}"
        return headers

    def _update_request_stats(self, api_mode: str, endpoint: str, success: bool, 
                            status_code: int = None, response_time: float = 0.0):
        """Update request statistics."""
        # Ensure stats are initialized
        if self._request_stats is None:
            self._request_stats = self._get_default_stats()
        
        current_time = time.time()
        current_hour = int(current_time // 3600)
        current_day = int(current_time // 86400)
        
        # Basic counters
        self._request_stats['total_requests'] += 1
        if success:
            self._request_stats['successful_requests'] += 1
        else:
            self._request_stats['failed_requests'] += 1
            
            # Specific error counters
            if status_code == 401:
                self._request_stats['auth_failed_requests'] += 1
            elif status_code == 403:
                self._request_stats['permission_denied_requests'] += 1
            elif status_code == 429:
                self._request_stats['rate_limited_requests'] += 1
        
        # API mode usage
        self._request_stats['api_mode_usage'][api_mode] += 1
        
        # Endpoint usage
        self._request_stats['endpoint_usage'][endpoint] += 1
        
        # Time-based tracking
        self._request_stats['hourly_requests'][current_hour] += 1
        self._request_stats['daily_requests'][current_day] += 1
        
        # Response time tracking
        if response_time > 0:
            self._request_stats['total_response_time'] += response_time
            self._request_stats['avg_response_time'] = (
                self._request_stats['total_response_time'] / 
                self._request_stats['total_requests']
            )
        
        self._request_stats['last_request_time'] = current_time
        
        # Hybrid saving: Save on count OR time, whichever comes first
        self._save_counter += 1
        current_time = time.time()
        
        should_save = (
            self._save_counter >= self._save_batch_size or  # Save every N requests
            current_time - self._last_save_time >= self._save_interval  # Save every X seconds
        )
        
        if should_save:
            asyncio.create_task(self._save_stats_to_config())
            self._save_counter = 0
            self._last_save_time = current_time

    def _extract_endpoint(self, url: str) -> str:
        """Extract endpoint name from URL for tracking purposes."""
        try:
            parsed_url = URL(url)
        except ValueError:
            return 'unknown'

        query_endpoints = (
            ('find_hex', 'hex_lookup'),
            ('find_callsign', 'callsign_lookup'),
            ('find_reg', 'registration_lookup'),
            ('find_type', 'type_lookup'),
            ('filter_squawk', 'squawk_filter'),
            ('filter_mil', 'military_filter'),
            ('filter_ladd', 'ladd_filter'),
            ('filter_pia', 'pia_filter'),
        )

        for parameter, endpoint_name in query_endpoints:
            if parameter in parsed_url.query:
                return endpoint_name

        path = parsed_url.path.lstrip('/')
        if path == 'stats':
            return 'stats'
        if path.startswith('v2/'):
            return 'v2_endpoint'

        return path.split('/', 1)[0] or 'unknown'

    def _get_url_parameter(self, url: str, parameter: str):
        """Get a parameter from either the query string or a path segment."""
        try:
            parsed_url = URL(url)
        except ValueError:
            return None

        value = parsed_url.query.get(parameter)
        if value is not None:
            return value

        prefix = f"{parameter}="
        for segment in parsed_url.path.split('/'):
            if segment.startswith(prefix):
                return segment[len(prefix):]

        return None

    async def _save_stats_to_config(self):
        """Save statistics to Red-DiscordBot config."""
        try:
            if self._request_stats is not None:
                # Convert defaultdict to regular dict for serialization
                stats_to_save = self._request_stats.copy()
                stats_to_save['endpoint_usage'] = dict(stats_to_save['endpoint_usage'])
                stats_to_save['hourly_requests'] = dict(stats_to_save['hourly_requests'])
                stats_to_save['daily_requests'] = dict(stats_to_save['daily_requests'])
                
                await self.cog.config.api_stats.set(stats_to_save)
        except Exception as e:
            print(f"Error saving API stats to config: {e}")

    async def make_request(self, url, ctx=None):
        """Make an HTTP request to the selected API (primary or fallback)."""
        if not self._http_client:
            self._http_client = aiohttp.ClientSession(timeout=self._http_timeout)

        # Determine which API to use
        api_mode = await self.cog.config.api_mode()
        base_url = self.primary_api_url if api_mode == "primary" else self.fallback_api_url
        
        # Extract endpoint for tracking
        original_url = url
        endpoint = self._extract_endpoint(url)

        if api_mode == "fallback":
            # Rewrite to /v2/ endpoints for all supported aircraft lookups
            hex_code = self._get_url_parameter(url, "find_hex")
            if hex_code:
                url = f"{self.fallback_api_url}/v2/hex/{hex_code}"
            else:
                callsign = self._get_url_parameter(url, "find_callsign")
                if callsign:
                    url = f"{self.fallback_api_url}/v2/callsign/{callsign}"
                else:
                    reg = self._get_url_parameter(url, "find_reg")
                    if reg:
                        url = f"{self.fallback_api_url}/v2/reg/{reg}"
                    else:
                        typecode = self._get_url_parameter(url, "find_type")
                        if typecode:
                            url = f"{self.fallback_api_url}/v2/type/{typecode}"
                        else:
                            squawk = self._get_url_parameter(url, "filter_squawk")
                            if squawk:
                                url = f"{self.fallback_api_url}/v2/squawk/{squawk}"
                            else:
                                filter_endpoints = (
                                    ("filter_mil", "mil"),
                                    ("filter_ladd", "ladd"),
                                    ("filter_pia", "pia"),
                                )
                                parsed_url = URL(url)
                                for parameter, endpoint_name in filter_endpoints:
                                    if parameter in parsed_url.query:
                                        url = f"{self.fallback_api_url}/v2/{endpoint_name}"
                                        break
                                else:
                                    # Otherwise, just replace the base URL
                                    url = url.replace(self.primary_api_url, self.fallback_api_url)
        else:
            # If the URL is not absolute, prepend the primary API base URL
            if not url.startswith("https"):
                url = self.primary_api_url + url
            else:
                url = url.replace(self.fallback_api_url, self.primary_api_url)

        start_time = time.time()
        success = False
        status_code = None
        
        try:
            headers = await self.get_headers(url, api_mode)
            async with self._http_client.get(url, headers=headers) as response:
                status_code = response.status
                
                if response.status == 401:
                    error_msg = "API key authentication failed. Please check your API key."
                    if ctx:
                        await ctx.send(f"❌ **Error:** {error_msg}")
                    else:
                        print(error_msg)
                    self._update_request_stats(api_mode, endpoint, False, status_code, time.time() - start_time)
                    return None
                elif response.status == 403:
                    error_msg = "API key does not have permission for this endpoint."
                    if ctx:
                        await ctx.send(f"❌ **Error:** {error_msg}")
                    else:
                        print(error_msg)
                    self._update_request_stats(api_mode, endpoint, False, status_code, time.time() - start_time)
                    return None
                elif response.status == 429:
                    error_msg = "Rate limit exceeded. Please wait before making more requests."
                    if ctx:
                        await ctx.send(f"❌ **Error:** {error_msg}")
                    else:
                        print(error_msg)
                    self._update_request_stats(api_mode, endpoint, False, status_code, time.time() - start_time)
                    return None
                
                response.raise_for_status()
                data = await response.json()
                success = True
                self._update_request_stats(api_mode, endpoint, True, status_code, time.time() - start_time)
                return data
                
        except asyncio.TimeoutError:
            error_msg = "Error making request: request timed out"
            if ctx:
                await ctx.send(f"❌ **Error:** {error_msg}")
            else:
                print(error_msg)
            self._update_request_stats(api_mode, endpoint, False, status_code, time.time() - start_time)
            return None
        except aiohttp.ClientError as e:
            error_msg = f"Error making request: {e}"
            if ctx:
                await ctx.send(f"❌ **Error:** {error_msg}")
            else:
                print(error_msg)
            self._update_request_stats(api_mode, endpoint, False, status_code, time.time() - start_time)
            return None
    
    def get_request_stats(self) -> Dict[str, Any]:
        """Get comprehensive request statistics."""
        # Ensure stats are initialized
        if self._request_stats is None:
            self._request_stats = self._get_default_stats()
        
        stats = self._request_stats.copy()
        
        # Convert defaultdict to regular dict for serialization
        stats['endpoint_usage'] = dict(stats['endpoint_usage'])
        stats['hourly_requests'] = dict(stats['hourly_requests'])
        stats['daily_requests'] = dict(stats['daily_requests'])
        
        # Calculate success rate
        if stats['total_requests'] > 0:
            stats['success_rate'] = (stats['successful_requests'] / stats['total_requests']) * 100
        else:
            stats['success_rate'] = 0.0
        
        # Calculate requests per hour (last 24 hours)
        current_hour = int(time.time() // 3600)
        recent_hours = [current_hour - i for i in range(24)]
        stats['requests_last_24h'] = 0  # Default value
        if stats['hourly_requests']:
            recent_requests = sum(stats['hourly_requests'].get(hour, 0) for hour in recent_hours)
            stats['requests_last_24h'] = recent_requests
        
        # Format last request time
        if stats['last_request_time']:
            stats['last_request_time_formatted'] = time.strftime(
                '%Y-%m-%d %H:%M:%S', 
                time.localtime(stats['last_request_time'])
            )
        
        return stats

    async def wait_for_stats_initialization(self):
        """Wait for statistics to be initialized from config."""
        max_wait = 10  # Maximum seconds to wait
        wait_time = 0
        while self._request_stats is None and wait_time < max_wait:
            await asyncio.sleep(0.1)
            wait_time += 0.1
        
        if self._request_stats is None:
            # If still not initialized, use defaults
            self._request_stats = self._get_default_stats()

    def get_save_config(self):
        """Get current saving configuration."""
        return {
            'batch_size': self._save_batch_size,
            'time_interval': self._save_interval,
            'requests_since_last_save': self._save_counter,
            'seconds_since_last_save': time.time() - self._last_save_time
        }

    def reset_request_stats(self):
        """Reset all request statistics."""
        self._request_stats = self._get_default_stats()
        # Save reset stats to config asynchronously
        asyncio.create_task(self._save_stats_to_config())

    async def close(self):
        """Close the HTTP client."""
        if self._http_client:
            await self._http_client.close()
            self._http_client = None 

    async def get_stats(self):
        """Fetch stats from the airplanes.live API and return the JSON response or None on error."""
        url = "https://api.airplanes.live/stats"
        if not self._http_client:
            self._http_client = aiohttp.ClientSession(timeout=self._http_timeout)
        try:
            async with self._http_client.get(url, headers=await self.get_headers(url, api_mode="primary")) as response:
                if response.status == 200:
                    return await response.json()
                else:
                    return None
        except aiohttp.ClientError as e:
            print(f"Error fetching stats: {e}")
            return None 

    async def get_openweathermap_forecast(self, lat, lon):
        """Fetch 5-day/3-hour forecast from OpenWeatherMap for given lat/lon."""
        api_key = await self.cog.config.openweathermap_api()
        if not api_key:
            return None
        url = f"https://api.openweathermap.org/data/2.5/forecast?lat={lat}&lon={lon}&appid={api_key}&units=metric"
        if not self._http_client:
            self._http_client = aiohttp.ClientSession(timeout=self._http_timeout)
        try:
            async with self._http_client.get(url, headers=await self.get_headers(url, api_mode="primary")) as resp:
                if resp.status == 200:
                    return await resp.json()
                else:
                    return None
        except aiohttp.ClientError as e:
            print(f"Error fetching OpenWeatherMap forecast: {e}")
            return None 

    @staticmethod
    def clean_faa_closure_reason(raw: str) -> str:
        """Clean and humanize closure reason text from FAA XML."""
        clean_msg = re.sub(r'^![A-Z0-9]{3,4}\s\d+/\d+\s[A-Z0-9]{3,4}\s', '', raw)
        clean_msg = re.sub(r'\s\d{10}-\d{10}$', '', clean_msg)
        return (clean_msg.replace("AD AP CLSD TO NON SKED TRANSIENT GA ACFT EXC", "Closed to non-scheduled/private flights except")
                .replace("PPR", "Prior Permission Required")
                .replace("EXC", "except")
                .strip())

    async def get_faa_status(self, airport_code: Optional[str] = None):
        """Return FAA status lists and update time, or None if the feed is unavailable.

        The result contains ``ground_stops``, ``ground_delays``,
        ``arrival_departure_delays``, ``closures``, and ``update_time``.
        """
        if not self._http_client:
            self._http_client = aiohttp.ClientSession(timeout=self._http_timeout)

        root = await XMLParser.fetch_and_parse_xml(
            self._http_client,
            self.faa_api_url,
            await self.get_headers(self.faa_api_url),
        )
        if root is None:
            return None

        airport_filter = airport_code.upper() if airport_code else None
        update_time = XMLParser.get_text(root, "Update_Time", "Unknown")
        ground_stops = []
        ground_delays = []
        arrival_departure_delays = []
        closures = []

        delay_types = root.findall(".//Delay_type") or [root]
        for delay_type in delay_types:
            category = XMLParser.get_text(delay_type, "Name")

            for program in delay_type.findall(".//Ground_Stop_List/Program"):
                arpt = XMLParser.get_text(program, "ARPT")
                if airport_filter is None or arpt == airport_filter:
                    ground_stops.append({
                        'arpt': arpt,
                        'reason': XMLParser.get_text(program, "Reason"),
                        'end_time': XMLParser.get_text(program, "End_Time"),
                        'category': category or "Ground Stop Programs"
                    })

            for delay in delay_type.findall(".//Ground_Delay_List/Ground_Delay"):
                arpt = XMLParser.get_text(delay, "ARPT")
                if airport_filter is None or arpt == airport_filter:
                    ground_delays.append({
                        'arpt': arpt,
                        'reason': XMLParser.get_text(delay, "Reason"),
                        'avg': XMLParser.get_text(delay, "Avg"),
                        'max': XMLParser.get_text(delay, "Max"),
                        'category': category or "Ground Delays"
                    })

            for delay in delay_type.findall(".//Arrival_Departure_Delay_List/Delay"):
                arpt = XMLParser.get_text(delay, "ARPT")
                if airport_filter is None or arpt == airport_filter:
                    arr_dep = delay.find("Arrival_Departure")
                    if arr_dep is not None:
                        arrival_departure_delays.append({
                            'arpt': arpt,
                            'reason': XMLParser.get_text(delay, "Reason"),
                            'type': arr_dep.get("Type", "Unknown"),
                            'min': XMLParser.get_text(arr_dep, "Min"),
                            'max': XMLParser.get_text(arr_dep, "Max"),
                            'trend': XMLParser.get_text(arr_dep, "Trend"),
                            'category': category or "Arrival/Departure Delays"
                        })

            for airport in delay_type.findall(".//Airport_Closure_List/Airport"):
                arpt = XMLParser.get_text(airport, "ARPT")
                if airport_filter is None or arpt == airport_filter:
                    closures.append({
                        'arpt': arpt,
                        'reason': self.clean_faa_closure_reason(XMLParser.get_text(airport, "Reason")),
                        'start': XMLParser.get_text(airport, "Start"),
                        'reopen': XMLParser.get_text(airport, "Reopen"),
                        'category': category or "Airport Closures"
                    })

        return {
            "ground_stops": ground_stops,
            "ground_delays": ground_delays,
            "arrival_departure_delays": arrival_departure_delays,
            "closures": closures,
            "update_time": update_time,
        }

    async def get_avwx_report(self, report_type: str, station: str):
        """Fetch an AVWX report for a station.

        Returns a tuple of (data, error_message).
        """
        token = await self.cog.config.avwx_token()
        if not token:
            return None, "AVWX token not configured."

        if not self._http_client:
            self._http_client = aiohttp.ClientSession(timeout=self._http_timeout)

        report_type = report_type.lower().strip()
        station = station.upper().strip()
        url = f"{self.avwx_api_url}/{report_type}/{station}?options=info,summary,translate&onfail=cache"

        try:
            async with self._http_client.get(url, headers=await self.get_avwx_headers()) as resp:
                if resp.status == 200:
                    return await resp.json(), None
                if resp.status == 401:
                    return None, "AVWX authentication failed. Check the configured token."
                if resp.status == 403:
                    return None, "AVWX token does not have access to this endpoint."
                if resp.status == 404:
                    return None, f"No {report_type.upper()} report found for {station}."
                if resp.status == 429:
                    return None, "AVWX rate limit exceeded. Try again shortly."
                return None, f"AVWX returned HTTP {resp.status}."
        except aiohttp.ClientError as e:
            return None, f"AVWX request failed: {e}"

    async def get_avwx_summary(self, station: str):
        """Fetch AVWX summary data for a station.

        Returns a tuple of (data, error_message).
        """
        token = await self.cog.config.avwx_token()
        if not token:
            return None, "AVWX token not configured."

        if not self._http_client:
            self._http_client = aiohttp.ClientSession(timeout=self._http_timeout)

        station = station.upper().strip()
        url = f"{self.avwx_api_url}/summary/{station}?options=info&onfail=cache"

        try:
            async with self._http_client.get(url, headers=await self.get_avwx_headers()) as resp:
                if resp.status == 200:
                    return await resp.json(), None
                if resp.status == 401:
                    return None, "AVWX authentication failed. Check the configured token."
                if resp.status == 403:
                    return None, "AVWX token does not have access to this endpoint."
                if resp.status == 404:
                    return None, f"No AVWX summary found for {station}."
                if resp.status == 429:
                    return None, "AVWX rate limit exceeded. Try again shortly."
                return None, f"AVWX returned HTTP {resp.status}."
        except aiohttp.ClientError as e:
            return None, f"AVWX request failed: {e}"