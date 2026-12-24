"""Does what a profile claims match where its proxy actually comes out?

A pinned fingerprint keeps a profile's hardware honest. The parts deliberately
left dynamic — timezone, coordinates, the WebRTC address — follow the proxy only
as long as the profile does not override them. A profile that reports
``Europe/Berlin`` while its proxy exits in Tokyo contradicts itself in a way any
page can measure with two lines of JavaScript, and no amount of fingerprint
pinning hides it.

Languages are not in that list. Camoufox applies ``handle_locales`` after its IP
lookup and overwrites ``locale:*`` unconditionally, so a profile's languages
always win — by design here, since an English-language browser is unremarkable
from any country and warning about one would fire on nearly every profile.

This module resolves where a proxy really comes out and compares that with what
the profile would tell a page.
"""

from __future__ import annotations

import asyncio
import ssl
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import asin, cos, radians, sin, sqrt
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpcore
import httpx
from camoucore.ip import valid_ipv4, valid_ipv6
from loguru import logger

from .models import (
    BrowserExitMeasurement,
    BrowserSettings,
    Level,
    ProxyCheckFinding,
    ProxyCheckRecord,
    ProxyConfig,
    ProxyType,
)
from .proxy_import import normalize_proxy_server
from .socks_relay import SocksRelay, validate_credentials

# Three of the endpoints Camoufox asks for the exit address, so a check sees the
# address the browser will. We make the request ourselves rather than calling
# camoucore.ip.public_ip: that answer is cached for the life of the process, and a
# check button has to see the proxy as it is now, not as it was an hour ago.
#
# The manager also supplies this verified, uncached answer before proxy launches,
# instead of delegating that lookup to the SDK's unverified/cached HTTP path.
IP_ENDPOINTS = (
    "https://api.ipify.org",
    "https://checkip.amazonaws.com",
    "https://icanhazip.com",
)

# MaxMind places an address in a city, not on a street. Below this a difference
# is database noise rather than a contradiction; above the second, no plausible
# reading of the coordinates puts them near the exit.
NEARBY_KM = 100.0
FAR_KM = 500.0

DEFAULT_TIMEOUT = 10.0
MAX_IP_RESPONSE_BYTES = 256

HTTPS_TIMEOUT_ERROR = (
    "The HTTPS proxy did not answer in time. HTTPS requires a TLS connection to the proxy "
    "itself. If your provider supplies a standard HTTP CONNECT proxy, select HTTP; "
    "HTTP proxies can also open HTTPS websites. Otherwise, check the proxy address and port."
)
CERTIFICATE_ERROR = (
    "The TLS certificate of the proxy or destination could not be verified. "
    "Check certificate trust; verification is never skipped."
)

# The launch path is not a person waiting for an answer, so it gets Camoufox's own
# 5 seconds: a tarpitting proxy must not hold a browser open indefinitely.
LAUNCH_TIMEOUT = 5.0


class LocationUnavailable(RuntimeError):
    """The exit address could not be placed on the map."""


@dataclass(frozen=True)
class ProxyLocation:
    """Where a proxy actually comes out, as the browser's own database sees it."""

    ip: str
    country: str | None = None
    timezone: str | None = None
    latitude: float | None = None
    longitude: float | None = None


@dataclass(frozen=True)
class Finding:
    """One thing worth telling the user about this proxy and this profile."""

    level: Level
    field: str
    message: str


@dataclass
class ProxyCheckResult:
    reachable: bool
    error: str | None = None
    latency_ms: int | None = None
    location: ProxyLocation | None = None
    findings: list[Finding] = field(default_factory=list)


def record(result: ProxyCheckResult, checked_at: datetime | None = None) -> ProxyCheckRecord:
    """The part of a check worth keeping on the profile.

    Stored so the list can show a proxy's last answer without asking again, which
    is the whole point of checking on demand rather than on a timer.
    """
    return ProxyCheckRecord(
        checked_at=checked_at or datetime.now(timezone.utc),
        reachable=result.reachable,
        error=result.error,
        latency_ms=result.latency_ms,
        ip=result.location.ip if result.location else None,
        country=result.location.country if result.location else None,
        timezone=result.location.timezone if result.location else None,
        findings=[
            ProxyCheckFinding(level=f.level, field=f.field, message=f.message)
            for f in result.findings
        ],
    )


def proxy_url(proxy: ProxyConfig) -> str:
    """The proxy as a URL, with credentials if it has them.

    Credentials are percent-encoded. Provider-issued passwords routinely contain
    "@" or ":", and interpolating one raw makes the parser split the URL in the
    wrong place — which would silently fail the check *and* the lookup that
    keeps a launch from falling back to this computer's timezone.
    """
    credentials = ""
    if proxy.username:
        credentials = quote(proxy.username, safe="")
        if proxy.password:
            credentials += f":{quote(proxy.password, safe='')}"
        credentials += "@"
    return f"{proxy.type.value}://{credentials}{proxy.server}"


def preflight(proxy: ProxyConfig) -> list[Finding]:
    """What can be said about a proxy without touching the network."""
    findings: list[Finding] = []
    try:
        normalize_proxy_server(proxy.server)
    except ValueError:
        findings.append(
            Finding(
                "error",
                "proxy",
                "Use host:port or [IPv6]:port without a URL or credentials in Server.",
            )
        )
    if proxy.type == ProxyType.SOCKS4 and (proxy.username or proxy.password):
        findings.append(
            Finding(
                "error",
                "proxy",
                "SOCKS4 credentials are not supported, so this profile will fail to launch. "
                "Use SOCKS5, HTTP or HTTPS for username/password authentication.",
            )
        )
    if proxy.type == ProxyType.SOCKS5 and (proxy.username or proxy.password):
        try:
            validate_credentials(proxy.username, proxy.password)
        except ValueError:
            findings.append(
                Finding(
                    "error", "proxy", "SOCKS5 username and password must each be 1–255 UTF-8 bytes."
                )
            )
    return findings


def _utc_offset(zone: str) -> float | None:
    """Hours from UTC in this zone right now, or None if the name is unknown."""
    try:
        offset = datetime.now(timezone.utc).astimezone(ZoneInfo(zone)).utcoffset()
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return None if offset is None else offset.total_seconds() / 3600


def _distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two points."""
    lat1, lon1, lat2, lon2 = (radians(v) for v in (lat1, lon1, lat2, lon2))
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 2 * asin(sqrt(a)) * 6371.0


def locate(ip: str) -> ProxyLocation:
    """Place an address using the database Camoufox itself uses at launch.

    Raises LocationUnavailable when the database is missing or does not know the
    address, so the caller can still report a working proxy it cannot place.
    """
    try:
        from camoucore.geolocation import get_geolocation
    except ImportError as exc:  # pragma: no cover - the geoip extra is a hard dependency
        raise LocationUnavailable(str(exc)) from exc

    try:
        geo = get_geolocation(ip)
    except Exception as exc:
        raise LocationUnavailable(str(exc)) from exc

    # Only the region is taken from geo.locale. Its language is sampled
    # statistically for that region, so the same address answered "de-BG" and then
    # "bg-BG" — not something to report as a fact about the proxy.
    return ProxyLocation(
        ip=ip,
        country=geo.locale.region,
        timezone=geo.timezone,
        latitude=geo.latitude,
        longitude=geo.longitude,
    )


def compare(settings: BrowserSettings, location: ProxyLocation) -> list[Finding]:
    """Everything a page could notice between this profile and this exit address.

    Pure: no network, no clock beyond the current UTC offsets, so the rules are
    testable on their own.
    """
    findings: list[Finding] = []
    where = location.country or location.ip

    if settings.timezone and location.timezone and settings.timezone != location.timezone:
        profile_offset = _utc_offset(settings.timezone)
        exit_offset = _utc_offset(location.timezone)
        if profile_offset is not None and profile_offset == exit_offset:
            findings.append(
                Finding(
                    "info",
                    "timezone",
                    f"This profile reports {settings.timezone} while the proxy exits in "
                    f"{where} ({location.timezone}). The clock agrees; the zone names "
                    "name different places.",
                )
            )
        else:
            findings.append(
                Finding(
                    "warning",
                    "timezone",
                    f"This profile reports {settings.timezone} but the proxy exits in "
                    f"{where} ({location.timezone}). A page can compare its clock with "
                    "the address it sees and find the contradiction.",
                )
            )
    elif not settings.timezone and location.timezone:
        findings.append(
            Finding(
                "info",
                "timezone",
                f"No timezone is set, so it follows the proxy: {location.timezone}.",
            )
        )

    if settings.geolocation:
        lat, lon = settings.geolocation.get("lat"), settings.geolocation.get("lon")
        placed = location.latitude is not None and location.longitude is not None
        if lat is not None and lon is not None and placed:
            distance = _distance_km(lat, lon, location.latitude, location.longitude)  # type: ignore[arg-type]
            if distance > FAR_KM:
                findings.append(
                    Finding(
                        "warning",
                        "geolocation",
                        f"The coordinates are {distance:,.0f} km from where the proxy "
                        f"exits ({where}). A site granted location permission sees one "
                        "place and the address says another.",
                    )
                )
            elif distance > NEARBY_KM:
                findings.append(
                    Finding(
                        "info",
                        "geolocation",
                        f"The coordinates are {distance:,.0f} km from where the proxy "
                        f"exits ({where}) — the same region, a different city.",
                    )
                )

    return findings


async def _close_owned_streams(streams: list[httpcore.AsyncNetworkStream]) -> None:
    """Drain request-owned TCP handles even when the caller cancels again."""

    async def close() -> None:
        results = await asyncio.gather(
            *(stream.aclose() for stream in streams), return_exceptions=True
        )
        if any(isinstance(result, BaseException) for result in results):
            raise ConnectionError("The proxy connection could not be closed safely.")

    task = asyncio.create_task(close())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
        task.result()
        raise
    finally:
        streams.clear()


async def _read_exit_address(
    client: httpx.AsyncClient,
    endpoint: str,
    trace: Callable[[str, dict[str, Any]], Awaitable[None]],
) -> str:
    async with client.stream(
        "GET", endpoint, headers={"Accept-Encoding": "identity"}, extensions={"trace": trace}
    ) as response:
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity").strip().lower() not in {
            "",
            "identity",
        }:
            raise ValueError("Compressed exit-address response is unsupported")
        body = bytearray()
        async for chunk in response.aiter_raw(chunk_size=MAX_IP_RESPONSE_BYTES + 1):
            if len(body) + len(chunk) > MAX_IP_RESPONSE_BYTES:
                raise ValueError("Exit-address response is too large")
            body.extend(chunk)
        return body.decode("ascii").strip()


async def resolve_exit_ip(
    proxy: ProxyConfig | None, timeout: float = DEFAULT_TIMEOUT
) -> tuple[str, int]:
    """Ask, through the proxy, what address the internet sees. Returns (ip, ms).

    An endpoint that answers with something other than an address is treated as a
    failure and the next one is tried, as Camoufox does. A captive portal or a
    rate-limit page can answer 200 with HTML, and that string must never reach a
    fingerprint key.
    """
    url = proxy_url(proxy) if proxy else None
    last_error: Exception | None = None
    if proxy:
        try:
            normalize_proxy_server(proxy.server)
            proxy.validate_authentication()
        except ValueError:
            raise ConnectionError(
                "Unsupported proxy address or credentials. Check the proxy settings."
            ) from None

    async with AsyncExitStack() as stack:
        if proxy and proxy.type == ProxyType.SOCKS4:
            relay = SocksRelay(f"socks4://{proxy.server}", negotiation_timeout=timeout)
            stack.push_async_callback(relay.close)
            await relay.start()
            url = relay.browser_proxy["server"]
        streams: list[httpcore.AsyncNetworkStream] = []

        async def trace(event: str, info: dict[str, Any]) -> None:
            # Public httpcore trace API, pinned and covered by real socket tests.
            # SOCKS setup can fail before a stream belongs to the pool. Retain
            # only the stream, never trace request/credential/exception metadata.
            if event.endswith(".connect_tcp.complete"):
                streams.append(info["return_value"])

        # Registered BEFORE the client: close the pool first, then any stream it
        # never adopted, and finally the optional session-owned SOCKS4 relay.
        stack.push_async_callback(_close_owned_streams, streams)
        client = await stack.enter_async_context(
            httpx.AsyncClient(proxy=url, timeout=timeout, trust_env=proxy is not None)
        )
        for endpoint in IP_ENDPOINTS:
            started = time.monotonic()
            try:
                # httpcore's SOCKS negotiation has no read timeout in 1.0.9.
                # Bound the whole endpoint exchange, including negotiation and
                # trickling response bodies, without retrying a browser launch.
                answer = await asyncio.wait_for(
                    _read_exit_address(client, endpoint, trace), timeout=timeout
                )
            except Exception as exc:
                last_error = exc
                # Transport errors may contain a credential-bearing proxy URL.
                logger.debug(f"Proxy check via {endpoint} failed: {type(exc).__name__}")
                continue
            if not valid_ipv4(answer) and not valid_ipv6(answer):
                last_error = ValueError(f"{endpoint} answered with something else")
                logger.debug(f"Proxy check via {endpoint} returned a non-IP response")
                continue
            return answer, int((time.monotonic() - started) * 1000)

    raise ConnectionError(_readable(last_error, proxy.type if proxy else None))


def _readable(error: Exception | None, proxy_type: ProxyType | None = None) -> str:
    """Turn an httpx failure into something worth showing a user."""
    if error is None:
        return "The proxy did not answer."
    if isinstance(error, ConnectionError) and str(error) in {
        "The proxy did not answer.",
        "The proxy rejected the credentials.",
        "The proxy refused the connection.",
        "The proxy did not answer in time.",
        "The proxy intercepts TLS, so its certificate could not be verified.",
        "Unsupported proxy address or credentials. Check the proxy settings.",
        "Could not reach the internet through the proxy.",
        HTTPS_TIMEOUT_ERROR,
        CERTIFICATE_ERROR,
    }:
        return str(error)
    if isinstance(error, httpx.HTTPStatusError):
        if error.response.status_code == 407:
            return "The proxy rejected the credentials."
        return f"The proxy answered {error.response.status_code}."
    if isinstance(error, httpx.ProxyError):
        if "SSL" in str(error) or "CERTIFICATE" in str(error):
            return CERTIFICATE_ERROR
        # httpx reports a failed CONNECT as a ProxyError, not as a status, so the
        # common case of wrong credentials arrives here rather than above.
        if "407" in str(error):
            return "The proxy rejected the credentials."
        return "The proxy refused the connection."
    if isinstance(error, (httpx.TimeoutException, asyncio.TimeoutError)):
        if proxy_type == ProxyType.HTTPS:
            return HTTPS_TIMEOUT_ERROR
        return "The proxy did not answer in time."
    if (
        isinstance(error, ssl.SSLError)
        or isinstance(error, httpx.ConnectError)
        and ("SSL" in str(error) or "CERTIFICATE" in str(error))
    ):
        return CERTIFICATE_ERROR
    if isinstance(error, httpx.UnsupportedProtocol):
        return "This proxy protocol is not supported. Use HTTP, HTTPS, SOCKS4 or SOCKS5."
    return "Could not reach the internet through the proxy."


async def measure_browser_exit(proxy: ProxyConfig | None) -> BrowserExitMeasurement:
    ip, _ = await asyncio.wait_for(
        resolve_exit_ip(proxy, timeout=LAUNCH_TIMEOUT), timeout=LAUNCH_TIMEOUT
    )
    return BrowserExitMeasurement(ip=ip, measured_at=datetime.now(timezone.utc))


async def prepare_proxy_geoip(
    proxy: ProxyConfig | None, options: dict[str, Any]
) -> BrowserExitMeasurement | None:
    """Resolve proxy launches with verified TLS and no SDK cache.

    Coordinates intentionally disable SDK geoip; their existing fill path stays
    responsible for timezone and WebRTC. A normal launch needs a fresh exit IP
    before replacing its browser proxy with the session's local relay.
    """
    if proxy is None:
        return None
    proxy.validate_authentication()
    if options.get("geoip") is not True:
        return None
    try:
        measurement = await measure_browser_exit(proxy)
    except (ConnectionError, asyncio.TimeoutError):
        raise ConnectionError(
            "Could not resolve the proxy exit address. Check the proxy before launching."
        ) from None
    options["geoip"] = measurement.ip
    return measurement


async def fill_what_geoip_would_have(
    proxy: ProxyConfig | None, options: dict[str, Any]
) -> BrowserExitMeasurement | None:
    """Supply the IP-derived values Camoufox skips when geoip is off.

    Setting coordinates turns geoip off, because that is the only way Camoufox
    keeps them — with geoip on it overwrites the geolocation keys from the exit
    address. But the same branch is what fills the timezone and the WebRTC
    address, so turning it off leaves both unset and Firefox falls back to *this
    computer's* timezone. Measured: a profile with Tokyo coordinates reported
    Europe/Moscow, the host's own zone. That is worse than any mismatch, because
    it is the real machine showing through.

    This reproduces that branch — the address, the timezone and the IPv6 pref that
    goes with a spoofed v4 candidate — from the same endpoints and the same
    database Camoufox would have used. It deliberately does not touch the
    coordinates, which are the reason geoip is off in the first place. A lookup
    that fails blocks a proxied launch; direct launches retain their previous behavior.
    """
    if options.get("geoip"):
        return None

    config = options.setdefault("config", {})
    needs_timezone = "timezone" not in config
    has_webrtc = "webrtc:ipv4" in config or "webrtc:ipv6" in config
    needs_webrtc = not has_webrtc and not options.get("block_webrtc")
    if not needs_timezone and not needs_webrtc:
        return None

    try:
        measurement = await measure_browser_exit(proxy)
    except (ConnectionError, asyncio.TimeoutError) as exc:
        if proxy is not None:
            raise ConnectionError(
                "Could not resolve the proxy exit address. Check the proxy before launching."
            ) from None
        logger.warning(f"Could not find the exit address, leaving the launch alone: {exc}")
        return None

    ip = measurement.ip
    if needs_webrtc:
        if valid_ipv4(ip):
            config["webrtc:ipv4"] = ip
            # Camoufox pairs the v4 spoof with this pref, so a page cannot reach
            # around the spoofed candidate over IPv6.
            options.setdefault("firefox_user_prefs", {})["network.dns.disableIPv6"] = True
        else:
            config["webrtc:ipv6"] = ip
    if not needs_timezone:
        return measurement

    try:
        location = await asyncio.to_thread(locate, ip)
    except LocationUnavailable as exc:
        if proxy is not None:
            raise ConnectionError(
                "Could not place the proxy exit address. Install browser location resources before launching."
            ) from None
        logger.warning(f"Could not place {ip}, leaving the timezone alone: {exc}")
        return measurement

    if location.timezone:
        config["timezone"] = location.timezone
        logger.info(f"Timezone {location.timezone} taken from the exit address {ip}")
    return measurement


async def check(
    proxy: ProxyConfig | None,
    settings: BrowserSettings,
    timeout: float = DEFAULT_TIMEOUT,
) -> ProxyCheckResult:
    """Reach the internet through the proxy, place it, and compare it with the profile."""
    findings = preflight(proxy) if proxy else []
    if any(finding.level == "error" for finding in findings):
        return ProxyCheckResult(reachable=False, error=findings[0].message, findings=findings)

    try:
        ip, latency = await resolve_exit_ip(proxy, timeout=timeout)
    except ConnectionError as exc:
        return ProxyCheckResult(reachable=False, error=_readable(exc), findings=findings)

    try:
        # get_geolocation reads (and may download) the MaxMind database, so keep it
        # off the event loop.
        location = await asyncio.to_thread(locate, ip)
    except LocationUnavailable as exc:
        logger.warning(f"Could not place {ip}: {exc}")
        findings.append(
            Finding(
                "info",
                "proxy",
                "The proxy works, but its address could not be placed on the map. "
                "Run 'camoufox fetch' to install the location database.",
            )
        )
        return ProxyCheckResult(
            reachable=True, latency_ms=latency, location=ProxyLocation(ip=ip), findings=findings
        )

    findings.extend(compare(settings, location))
    return ProxyCheckResult(
        reachable=True, latency_ms=latency, location=location, findings=findings
    )
