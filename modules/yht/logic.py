from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from curl_cffi.requests import AsyncSession
from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from modules.yht.config import yht_settings
from modules.yht.utils import normalize_text


logger = logging.getLogger(__name__)

# Seconds to let the TCDD single-page app finish bootstrapping after the Vue
# store and Turnstile are available, before the first request is issued.
_PAGE_SETTLE_SECONDS = 2.0

# The page is usable once its Vue store exists. The Turnstile script is waited
# for only briefly: on some hosts it never loads, and that must not make the
# whole transport unusable (the actual API calls then show whether TCDD
# accepts them).
_VUE_READY_JS = (
    "() => Array.from(document.querySelectorAll('*'))"
    ".some(el => el.__vue__ && el.__vue__.$store)"
)
_TURNSTILE_READY_JS = "() => !!window.turnstile"
_TURNSTILE_GRACE_MS = 10_000

# Evaluated inside the TCDD page. The Vue root instance is looked up once and
# cached on ``window`` so we don't walk the whole DOM on every call. It never
# throws for "expected" conditions; it reports them as plain data so Python can
# tell "request definitely not sent" (notReady) from "outcome unknown"
# (networkError).
_POST_JS = """async ({ path, payload }) => {
    const findVm = () => {
        if (window.__tcddVm && window.__tcddVm.$store) return window.__tcddVm;
        const el = Array.from(document.querySelectorAll('*')).find(
            e => e.__vue__ && e.__vue__.$store
        );
        window.__tcddVm = el ? el.__vue__ : null;
        return window.__tcddVm;
    };
    const vm = findVm();
    const http = vm && (vm.axios || vm.$http);
    const baseUrl = vm && vm.$store.getters.getTmsServiceUrl;
    if (!http || !baseUrl) {
        return { notReady: true };
    }
    try {
        const r = await http.post(baseUrl + path, payload);
        return { status: r.status || 200, data: r.data, headers: r.headers || {} };
    } catch (err) {
        if (err && err.response) {
            return {
                status: err.response.status || 500,
                data: err.response.data,
                headers: err.response.headers || {},
            };
        }
        return { networkError: String((err && err.message) || err) };
    }
}"""

_CHROMIUM_CHANNELS = ("chrome", "msedge")

# Upper bound for each browser/driver shutdown step. A wedged Chromium must not
# be able to hold the transport lock (and with it every task) forever.
_CLEANUP_STEP_TIMEOUT_SECONDS = 5.0

# Error codes TCDD returns together with HTTP 400 on train-availability when
# there is simply nothing to list for the query. They are treated as an empty
# result instead of an error. Observed values; their exact meaning is not
# documented by TCDD, so extend this set only from real responses.
_EMPTY_AVAILABILITY_CODES = frozenset({604, 12511})

# TCDD answers HTTP 400 with this code ("Koltuk bilgisi için önce sefer araması
# yapılmalıdır") when a seat map is requested without a preceding train search
# in the same session.
_SEARCH_REQUIRED_CODE = 600


class YHTError(Exception):
    pass


class YHTAmbiguousRequestError(YHTError):
    """A non-idempotent request may or may not have been applied by TCDD.

    Raised when the transport failed after the request could have been sent
    (timeout, browser crash, network error) so the outcome is unknown. Callers
    must not blindly repeat the operation: for a seat selection the seat may
    already be held.
    """


class YHTTransportClosedError(YHTError):
    """The shared browser transport was shut down; no new requests are served."""


class YHTRateLimitError(YHTError):
    """TCDD throttled the request (HTTP 429/503).

    Carries the server-provided cooldown (``Retry-After``) when available so the
    caller can wait the requested amount instead of hammering the endpoint.
    """

    def __init__(self, message: str, *, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class _BrowserResponse:
    def __init__(
        self, status_code: int, data: Any, headers: Optional[Dict[str, Any]] = None
    ) -> None:
        self.status_code = status_code
        self._data = data
        # Browser (axios) header names are lowercase; normalise so lookups such
        # as ``Retry-After`` are case-insensitive.
        self.headers = {str(k).lower(): v for k, v in (headers or {}).items()}

    def json(self) -> Any:
        return self._data


class _BrowserTransport:
    """Sends TCDD API calls through the site's own page context.

    A single shared page is used, so calls are serialised by a lock. Every step
    that can hang is bounded by ``request_timeout_seconds`` so one stuck request
    cannot freeze every monitoring task.
    """

    def __init__(self) -> None:
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._lock: Optional[asyncio.Lock] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._closed = False
        self._flow_lock: Optional[asyncio.Lock] = None
        self._flow_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_flow_lock(self) -> asyncio.Lock:
        current_loop = asyncio.get_running_loop()
        if self._flow_lock is None or self._flow_loop is not current_loop:
            self._flow_lock = asyncio.Lock()
            self._flow_loop = current_loop
        return self._flow_lock

    @asynccontextmanager
    async def flow(self):
        """Serialise a multi-request sequence against other callers.

        TCDD keeps the last train search as server-side state of the browser
        session, and seat maps only work right after a search. Without this,
        another task's search (or any request in between) could invalidate that
        state mid-sequence. Take this lock *outside* ``post_tms``.
        """
        async with self._get_flow_lock():
            yield

    def _get_lock(self) -> asyncio.Lock:
        current_loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not current_loop:
            self._lock = asyncio.Lock()
            self._loop = current_loop
        return self._lock

    async def _launch_browser(self) -> Browser:
        assert self._playwright is not None
        launch_args = ["--disable-blink-features=AutomationControlled"]
        headless = yht_settings.browser_headless
        for channel in _CHROMIUM_CHANNELS:
            try:
                browser = await self._playwright.chromium.launch(
                    channel=channel, headless=headless, args=launch_args
                )
            except Exception as exc:
                logger.info("Browser channel %r unavailable: %s", channel, exc)
                continue
            logger.info("Launched browser channel %r (headless=%s)", channel, headless)
            return browser
        logger.info("Falling back to bundled chromium (headless=%s)", headless)
        return await self._playwright.chromium.launch(
            headless=headless, args=launch_args
        )

    async def _ensure_page(self) -> Page:
        if self._page is not None and not self._page.is_closed():
            return self._page

        await self._cleanup()
        timeout_ms = yht_settings.request_timeout_seconds * 1000
        self._playwright = await async_playwright().start()
        self._browser = await self._launch_browser()
        self._context = await self._browser.new_context()
        await self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        self._page = await self._context.new_page()
        try:
            await self._page.goto(
                yht_settings.web_referer,
                wait_until="domcontentloaded",
                timeout=timeout_ms,
            )
            await self._page.wait_for_function(_VUE_READY_JS, timeout=timeout_ms)
        except Exception as exc:
            diagnostics = await self._page_diagnostics(self._page)
            logger.error("TCDD page did not become ready: %r | %s", exc, diagnostics)
            raise YHTError(f"TCDD sayfası hazır olmadı ({diagnostics})") from exc
        try:
            await self._page.wait_for_function(
                _TURNSTILE_READY_JS,
                timeout=min(timeout_ms, _TURNSTILE_GRACE_MS),
            )
        except Exception:
            logger.warning(
                "Turnstile did not load within %ss; continuing without it",
                _TURNSTILE_GRACE_MS // 1000,
            )
        await asyncio.sleep(_PAGE_SETTLE_SECONDS)
        return self._page

    @staticmethod
    async def _page_diagnostics(page: Page) -> str:
        """Describe why the page is not usable and save a screenshot.

        Tells apart a blocked/challenge page (odd title or body text, no
        turnstile), a changed frontend (turnstile present but no Vue 2 store)
        and a plain slow load, so a failure can be diagnosed from the log.
        """
        try:
            info = await asyncio.wait_for(
                page.evaluate(
                    """() => {
                        const els = Array.from(document.querySelectorAll('*'));
                        return {
                            url: location.href,
                            title: document.title,
                            ready: document.readyState,
                            turnstile: typeof window.turnstile !== 'undefined',
                            vue2Store: els.some(e => e.__vue__ && e.__vue__.$store),
                            vue3App: els.some(e => e.__vue_app__),
                            body: ((document.body && document.body.innerText) || '')
                                .replace(/\\s+/g, ' ').slice(0, 120),
                        };
                    }"""
                ),
                timeout=_CLEANUP_STEP_TIMEOUT_SECONDS,
            )
            summary = ", ".join(f"{k}={v!r}" for k, v in info.items())
        except Exception as exc:
            summary = f"page state unavailable: {exc!r}"
        try:
            path = Path(yht_settings.station_cache_path).parent / "tcdd_debug.png"
            await asyncio.wait_for(
                page.screenshot(path=str(path)),
                timeout=_CLEANUP_STEP_TIMEOUT_SECONDS,
            )
            logger.info("Saved TCDD debug screenshot to %s", path)
        except Exception as exc:
            logger.info("Could not save TCDD debug screenshot: %r", exc)
        return summary

    async def post_tms(
        self, path: str, payload: Dict[str, Any], *, idempotent: bool = False
    ) -> _BrowserResponse:
        """POST ``payload`` to a TMS endpoint through the browser.

        On failure the browser is recycled. The request is re-sent only when it
        is known not to have reached the server (page not ready / browser could
        not start) or when ``idempotent`` is true. Non-idempotent calls such as
        seat selection are never replayed after an ambiguous failure, since that
        could take a seat twice.
        """
        timeout = float(yht_settings.request_timeout_seconds)
        # goto + wait_for_function each take up to ``timeout``; leave headroom
        # for process start-up so the whole set-up is bounded, too.
        setup_timeout = timeout * 3 + _PAGE_SETTLE_SECONDS
        error = "TCDD tarayıcı isteği başarısız oldu."
        ambiguous = False
        async with self._get_lock():
            for _ in range(2):
                if self._closed:
                    raise YHTTransportClosedError("TCDD tarayıcısı kapatıldı.")
                try:
                    page = await asyncio.wait_for(
                        self._ensure_page(), timeout=setup_timeout
                    )
                except Exception as exc:
                    error = f"TCDD tarayıcısı hazırlanamadı: {exc!r}"
                    await self._cleanup()
                    continue

                try:
                    result = await asyncio.wait_for(
                        page.evaluate(_POST_JS, {"path": path, "payload": payload}),
                        timeout=timeout,
                    )
                except Exception as exc:
                    error = f"TCDD tarayıcı isteği başarısız oldu: {exc!r}"
                    ambiguous = True
                    await self._cleanup()
                    if idempotent:
                        continue
                    break

                if result.get("notReady"):
                    error = "TCDD sayfası henüz hazır değil."
                    await self._cleanup()
                    continue
                if result.get("networkError") is not None:
                    error = f"TCDD ağ hatası: {result['networkError']}"
                    ambiguous = True
                    await self._cleanup()
                    if idempotent:
                        continue
                    break

                return _BrowserResponse(
                    status_code=int(result.get("status", 500)),
                    data=result.get("data"),
                    headers=result.get("headers") or {},
                )
        if ambiguous and not idempotent:
            raise YHTAmbiguousRequestError(error)
        raise YHTError(error)

    async def aclose(self) -> None:
        """Permanently shut the transport down.

        New requests fail with ``YHTTransportClosedError`` instead of silently
        relaunching a browser that nobody would close again.
        """
        self._closed = True
        async with self._get_lock():
            await self._cleanup()

    @staticmethod
    async def _close_quietly(obj: Any, method: str) -> None:
        try:
            await asyncio.wait_for(
                getattr(obj, method)(), timeout=_CLEANUP_STEP_TIMEOUT_SECONDS
            )
        except Exception as exc:
            logger.warning(
                "Browser cleanup step %s.%s failed or timed out: %r",
                type(obj).__name__,
                method,
                exc,
            )

    async def _cleanup(self) -> None:
        for obj, method in (
            (self._page, "close"),
            (self._context, "close"),
            (self._browser, "close"),
            (self._playwright, "stop"),
        ):
            if obj is not None:
                await self._close_quietly(obj, method)
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None


_browser_transport = _BrowserTransport()


async def close_browser_transport() -> None:
    """Shut down the shared browser. Call once on worker/bot shutdown."""
    await _browser_transport.aclose()


@dataclass
class TrainAvailability:
    train_id: int
    departure_time: datetime
    economy_available: int
    business_available: int
    # Issued by TCDD per train in a search result. The seat map endpoint needs it
    # as proof that a search happened (without it: error code 600).
    search_token: Optional[str] = None

    @property
    def has_availability(self) -> bool:
        return self.economy_available > 0 or self.business_available > 0


class TCDDClient:
    def __init__(self) -> None:
        self._timezone = ZoneInfo(yht_settings.default_timezone)
        self._station_cache_path = Path(yht_settings.station_cache_path)
        self._station_cache_path.parent.mkdir(parents=True, exist_ok=True)
        # curl_cffi reproduces the TLS/JA3 + HTTP2 fingerprint AND the matching
        # identity headers (User-Agent, sec-ch-ua, sec-ch-ua-platform,
        # Accept-Encoding, header ordering) for the chosen browser profile. We let
        # it own all of those so they stay mutually consistent — hand-writing a
        # User-Agent that disagrees with the TLS fingerprint is exactly what gives
        # an automated client away.
        self._session = AsyncSession(
            impersonate=yht_settings.impersonate,
            timeout=yht_settings.request_timeout_seconds,
        )

    @property
    def _base_headers(self) -> dict[str, str]:
        # Only the headers a real ``fetch()``/XHR from the TCDD web app adds on top
        # of the browser's own defaults. Identity + transport headers
        # (User-Agent, sec-ch-ua*, Accept-Encoding) are intentionally omitted so
        # curl_cffi supplies ones that match the impersonated browser.
        return {
            "Authorization": yht_settings.authorization,
            "unit-id": yht_settings.unit_id,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "tr",
            "Origin": yht_settings.web_origin,
            "Referer": yht_settings.web_referer,
            # XHR fetch-metadata (a browser navigation would send different values,
            # so these must be set explicitly rather than left to the default).
            "Sec-Fetch-Site": "same-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }

    async def close(self) -> None:
        await self._session.close()

    async def refresh_station_cache(self) -> dict[str, int]:
        response = await self._session.get(yht_settings.station_base_url, headers=self._base_headers)
        self._raise_for_tcdd(response, "station-list")
        payload = response.json()
        station_map = {}
        city_map = {}
        for item in payload:
            if not item.get("stationTrainTypes") or "YHT" not in item["stationTrainTypes"]:
                continue
            station_name = item["name"]
            station_map[station_name] = item["id"]
            district = item.get("district") or {}
            city = (district.get("city") or {}).get("name")
            if city:
                normalized_city = normalize_text(city)
                if normalized_city not in city_map:
                    city_map[normalized_city] = []
                city_map[normalized_city].append(station_name)
        self._station_cache_path.write_text(
            json.dumps(
                {
                    "stations": station_map,
                    "cities": {key: sorted(value) for key, value in city_map.items()},
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return station_map

    async def get_station_map(self) -> dict[str, int]:
        station_map, _ = await self._load_station_cache()
        return station_map

    async def ensure_station_cache(self) -> None:
        if not self._station_cache_path.exists():
            await self.refresh_station_cache()
            return
        ttl_hours = yht_settings.station_cache_ttl_hours
        if ttl_hours is None:
            return
        modified_at = datetime.fromtimestamp(self._station_cache_path.stat().st_mtime)
        if datetime.now() - modified_at >= timedelta(hours=ttl_hours):
            await self.refresh_station_cache()

    async def _load_station_cache(self) -> Tuple[dict[str, int], dict[str, List[str]]]:
        if not self._station_cache_path.exists():
            station_map = await self.refresh_station_cache()
            return station_map, {}
        raw_cache = json.loads(self._station_cache_path.read_text(encoding="utf-8"))
        if isinstance(raw_cache, dict) and "stations" in raw_cache:
            return raw_cache.get("stations", {}), raw_cache.get("cities", {})
        return raw_cache, {}

    async def search_station_names(self, query: str) -> list[str]:
        station_map, city_map = await self._load_station_cache()
        normalized_query = normalize_text(query)
        station_matches = [
            station_name
            for station_name in station_map
            if normalized_query in normalize_text(station_name)
        ]
        city_matches = []
        for city_name, station_names in city_map.items():
            if normalized_query in city_name:
                city_matches.extend(station_names)
        return sorted(set(station_matches + city_matches))

    async def get_matching_stations(self, query: str) -> List[str]:
        return await self.search_station_names(query)

    async def get_station_id(self, station_name: str) -> int:
        station_map = await self.get_station_map()
        try:
            return station_map[station_name]
        except KeyError as exc:
            matches = await self.search_station_names(station_name)
            if matches:
                raise YHTError(f"Station not exact. Possible matches: {', '.join(matches[:10])}") from exc
            raise YHTError(f"Unknown station: {station_name}") from exc

    async def list_train_hours(self, from_station: str, to_station: str, travel_date: date) -> list[str]:
        availabilities = await self.fetch_availability(
            from_station=from_station,
            to_station=to_station,
            travel_date=travel_date,
        )
        return [self._api_to_local_time(item.departure_time).strftime("%H:%M") for item in availabilities]

    async def fetch_availability(
        self,
        *,
        from_station: str,
        to_station: str,
        travel_date: date,
    ) -> list[TrainAvailability]:
        async with _browser_transport.flow():
            return await self._search_availability(
                from_station=from_station,
                to_station=to_station,
                travel_date=travel_date,
            )

    async def _search_availability(
        self,
        *,
        from_station: str,
        to_station: str,
        travel_date: date,
    ) -> list[TrainAvailability]:
        """The train search itself. Callers must hold ``_browser_transport.flow()``."""
        departure_station_id = await self.get_station_id(from_station)
        arrival_station_id = await self.get_station_id(to_station)
        payload = {
            "searchRoutes": [
                {
                    "departureStationId": departure_station_id,
                    "departureStationName": from_station,
                    "arrivalStationId": arrival_station_id,
                    "arrivalStationName": to_station,
                    "departureDate": f"{travel_date.strftime('%d-%m-%Y')} 00:00:00",
                }
            ],
            "passengerTypeCounts": [{"id": 0, "count": 1}],
            "searchReservation": False,
            "searchType": "DOMESTIC",
            "blTrainTypes": ["TURISTIK_TREN"],
        }
        response = await _browser_transport.post_tms(
            "/train/train-availability", payload, idempotent=True
        )
        data = response.json()
        if (
            response.status_code == 400
            and isinstance(data, dict)
            and data.get("code") in _EMPTY_AVAILABILITY_CODES
        ):
            return []
        self._raise_for_tcdd(response, "train-availability")
        if not isinstance(data, dict):
            return []
        # The token lives at the top level of the search response; the TCDD web
        # app copies it onto every train before using it for the seat map.
        search_token = data.get("searchToken")
        availabilities: list[TrainAvailability] = []
        for item in data.get("trainLegs", [{}])[0].get("trainAvailabilities", []):
            trains = item.get("trains") or []
            if not trains or trains[0].get("type") != "YHT":
                continue
            train = trains[0]
            departure_time = self._extract_departure_time(train, departure_station_id)
            economy_available = next(
                (
                    availability["availabilityCount"]
                    for availability in train.get("cabinClassAvailabilities", [])
                    if availability["cabinClass"]["code"] == "Y1"
                ),
                0,
            )
            business_available = next(
                (
                    availability["availabilityCount"]
                    for availability in train.get("cabinClassAvailabilities", [])
                    if availability["cabinClass"]["code"] == "C"
                ),
                0,
            )
            availabilities.append(
                TrainAvailability(
                    train_id=train["id"],
                    departure_time=departure_time,
                    economy_available=economy_available,
                    business_available=business_available,
                    search_token=train.get("searchToken") or search_token,
                ),
            )
        return availabilities

    async def hold_seat(
        self,
        *,
        train_id: int,
        from_station: str,
        to_station: str,
        travel_date: Optional[date] = None,
        search_token: Optional[str] = None,
    ) -> Dict[str, object]:
        # TCDD only serves a seat map for a train together with the searchToken
        # from a search result (error code 600 otherwise). So the whole hold runs
        # as one serialised flow that starts with a fresh search, whose token is
        # used for the seat map. ``search_token`` is only a fallback when no
        # ``travel_date`` is given to search again.
        async with _browser_transport.flow():
            return await self._hold_seat_in_flow(
                train_id=train_id,
                from_station=from_station,
                to_station=to_station,
                travel_date=travel_date,
                search_token=search_token,
            )

    async def _hold_seat_in_flow(
        self,
        *,
        train_id: int,
        from_station: str,
        to_station: str,
        travel_date: Optional[date],
        search_token: Optional[str],
    ) -> Dict[str, object]:
        departure_station_id = await self.get_station_id(from_station)
        arrival_station_id = await self.get_station_id(to_station)
        payload = {
            "fromStationId": departure_station_id,
            "toStationId": arrival_station_id,
            "trainId": train_id,
            "legIndex": 0,
        }

        async def search_token_from_fresh_search() -> Optional[str]:
            availabilities = await self._search_availability(
                from_station=from_station,
                to_station=to_station,
                travel_date=travel_date,
            )
            match = next((a for a in availabilities if a.train_id == train_id), None)
            if match is None:
                raise YHTError("Seçili sefer güncel aramada bulunamadı.")
            return match.search_token

        async def load_seat_map(token: Optional[str]):
            body = dict(payload)
            if token:
                body["searchToken"] = token
            else:
                logger.warning(
                    "No searchToken for train %s; TCDD will likely refuse the seat map",
                    train_id,
                )
            return await _browser_transport.post_tms(
                "/seat-maps/load-by-train-id", body, idempotent=True
            )

        token = search_token
        if travel_date is not None:
            token = await search_token_from_fresh_search() or token
        response = await load_seat_map(token)
        if (
            travel_date is not None
            and response.status_code == 400
            and self._error_code(response) == _SEARCH_REQUIRED_CODE
        ):
            # Token rejected (expired / session recycled): search once more and
            # retry with the new token.
            token = await search_token_from_fresh_search() or token
            response = await load_seat_map(token)
        self._raise_for_tcdd(response, "seat-maps/load-by-train-id")
        wagon = self._select_wagon_with_empty_seat(response.json().get("seatMaps", []))
        if wagon is None:
            raise YHTError("Seat availability changed before hold operation completed.")

        reserve_payload = {
            "trainCarId": wagon["train_car_id"],
            "fromStationId": departure_station_id,
            "toStationId": arrival_station_id,
            "gender": "M",
            "seatNumber": wagon["seat_number"],
            "passengerTypeId": 0,
            "totalPassengerCount": 1,
            "fareFamilyId": 0,
        }
        response = await _browser_transport.post_tms("/inventory/select-seat", reserve_payload)
        self._raise_for_tcdd(response, "inventory/select-seat")
        reserve_data = response.json()
        return {
            "train_id": train_id,
            "train_car_id": wagon["train_car_id"],
            "wagon_number": wagon["wagon_number"],
            "seat_number": wagon["seat_number"],
            "allocation_id": reserve_data["allocationId"],
        }

    async def release_seat(
        self,
        *,
        train_car_id: int,
        allocation_id: str,
        seat_number: str,
    ) -> None:
        payload = {
            "trainCarId": train_car_id,
            "allocationId": allocation_id,
            "seatNumber": seat_number,
        }
        response = await _browser_transport.post_tms("/inventory/release-seat", payload)
        self._raise_for_tcdd(response, "inventory/release-seat")

    async def check_specific_departure(
        self,
        *,
        from_station: str,
        to_station: str,
        travel_date: date,
        travel_hour: str,
    ) -> Optional[TrainAvailability]:
        target_local = datetime.combine(
            travel_date,
            time.fromisoformat(travel_hour),
            tzinfo=self._timezone,
        )
        target_api = self._local_to_api_time(target_local)
        for availability in await self.fetch_availability(
            from_station=from_station,
            to_station=to_station,
            travel_date=travel_date,
        ):
            if availability.departure_time.replace(tzinfo=None) == target_api:
                return availability
        return None

    def _extract_departure_time(self, train: dict, departure_station_id: int) -> datetime:
        segment = next(
            (
                segment
                for segment in train.get("trainSegments", [])
                if segment.get("departureStationId") == departure_station_id
            ),
            None,
        )
        if segment is None:
            raise YHTError("Departure segment not found for requested station.")
        return datetime.strptime(segment["departureTime"], "%Y-%m-%dT%H:%M:%S")

    def _api_to_local_time(self, value: datetime) -> datetime:
        return value + timedelta(hours=3)

    def _local_to_api_time(self, value: datetime) -> datetime:
        return (value - timedelta(hours=3)).replace(tzinfo=None)

    def _select_wagon_with_empty_seat(
        self, wagons: List[dict]
    ) -> Optional[Dict[str, object]]:
        seat_pattern = re.compile(r"^\d{1,2}[ABCD]$")
        for wagon_index in range(len(wagons) - 1, -1, -1):
            wagon = wagons[wagon_index]
            if wagon.get("availableSeatCount", 0) == 0:
                continue
            all_seats = [
                item["seatNumber"]
                for item in wagon.get("seatMapTemplate", {}).get("seatMaps", [])
                if seat_pattern.match(item.get("seatNumber", ""))
            ]
            allocated = [
                item["seatNumber"]
                for item in wagon.get("allocationSeats", [])
                if item.get("seatNumber")
            ]
            empty = sorted(list(set(all_seats) - set(allocated)))
            if empty:
                return {
                    "train_car_id": wagon["trainCarId"],
                    "wagon_number": wagon_index + 1,
                    "seat_number": empty[0],
                }
        return None

    @staticmethod
    def _error_code(response) -> Optional[int]:
        try:
            body = response.json()
        except Exception:
            return None
        code = body.get("code") if isinstance(body, dict) else None
        return code if isinstance(code, int) else None

    @staticmethod
    def _error_detail(response) -> str:
        """Short, single-line summary of TCDD's error body (code/message)."""
        try:
            body = response.json()
        except Exception:
            body = getattr(response, "text", None)
        if body is None:
            return ""
        if isinstance(body, dict):
            parts = [
                f"{key}={body[key]!r}"
                for key in ("code", "message", "errorMessage", "error", "detail")
                if body.get(key) not in (None, "")
            ]
            text = ", ".join(parts) if parts else json.dumps(body, ensure_ascii=False)
        else:
            text = str(body)
        return " ".join(text.split())[:300]

    def _raise_for_tcdd(self, response, endpoint: str = "") -> None:
        status = response.status_code
        if status < 400:
            return
        where = f" [{endpoint}]" if endpoint else ""
        detail = self._error_detail(response)
        suffix = f" Yanıt: {detail}" if detail else ""
        if status not in (429, 503):
            logger.warning("TCDD%s returned HTTP %s: %s", where, status, detail or "-")
        # Treat throttling / temporary unavailability separately so the caller can
        # back off politely instead of burning its error budget and quitting.
        if status in (429, 503):
            raise YHTRateLimitError(
                f"TCDD isteği sınırlandırıldı{where}. HTTP durum kodu: {status}",
                retry_after=self._parse_retry_after(response),
            )
        raise YHTError(
            f"TCDD isteği başarısız oldu{where}. HTTP durum kodu: {status}.{suffix}"
        )

    @staticmethod
    def _parse_retry_after(response) -> Optional[float]:
        """Read a ``Retry-After`` header, as either a seconds value or HTTP date."""
        try:
            raw = response.headers.get("retry-after")
        except Exception:
            return None
        if not raw:
            return None
        raw = str(raw).strip()
        if raw.isdigit():
            return float(raw)
        try:
            retry_at = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if retry_at is None:
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        delta = (retry_at - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
