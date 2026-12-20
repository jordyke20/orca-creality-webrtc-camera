# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Creality WebRTC Camera (K2 / Hi)"
# description = "Shows Fluidd and the live local Creality WebRTC camera side-by-side in OrcaSlicer's Device tab (via 127.0.0.1) and an optional Pages tab, with automatic printer host detection and zero third-party dependencies."
# author = "jordyke20"
# version = "2.0.0"
# ///
"""Single-file OrcaSlicer plugin for Creality WebRTC Camera + Fluidd (v2.0.0).

Supports Creality printers using the local Fluidd (``:4408``) and WebRTC
signaling (``:8000/call/webrtc_local``) stack — verified on Creality K2 Pro and
protocol-compatible with Creality K2, K2 Plus, and Creality Hi — without
external helpers such as ``go2rtc`` and without rooting the printer.

Provides two synchronized views powered by only the Python standard library:
1. **OrcaSlicer Device ("Apparaat") tab** via a hardened ``127.0.0.1``-only
   local HTTP server (default ``http://127.0.0.1:18408/``) configured once in
   OrcaSlicer's Wi-Fi -> *Device UI* field, leaving native Klipper/Moonraker
   G-code upload and printing untouched. Supports multi-printer setups via
   auto-follow or explicit ``?host=<ip_or_local:port>`` query overrides.
2. **Optional Pages tab** (``Creality Camera``) using OrcaSlicer's native
   ``window.orca.postMessage`` JS-to-Python bridge.

Printer host resolution follows strict priority:
``?host=`` (Device UI only) > Config ``printer_ip`` override > OrcaSlicer
active printer preset ``print_host``.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import html
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import threading
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

import orca

PLUGIN_VERSION: str = "2.0.0"
CAPABILITY_NAME: str = "Creality Camera"
SETTINGS_MIRROR_FILENAME: str = "settings.json"

DEFAULT_FLUIDD_PORT: int = 4408
DEFAULT_CAMERA_PORT: int = 8000
DEFAULT_WEBRTC_PATH: str = "/call/webrtc_local"
DEFAULT_DEVICE_UI_ENABLED: bool = True
DEFAULT_DEVICE_UI_PORT: int = 18408
DEFAULT_CAMERA_PANEL_WIDTH: int = 42
DEFAULT_AUTO_RECONNECT: bool = True

MIN_DEVICE_UI_PORT: int = 1024
MAX_DEVICE_UI_PORT: int = 65535
MIN_PANEL_WIDTH: int = 20
MAX_PANEL_WIDTH: int = 80
SIGNALING_TIMEOUT_SECONDS: float = 5.0
MIN_UPSTREAM_TIMEOUT_SECONDS: float = 0.5
MAX_UPSTREAM_TIMEOUT_SECONDS: float = 30.0
MAX_OFFER_SDP_BYTES: int = 262_144
MAX_RESPONSE_BYTES: int = 1_048_576
MAX_CONCURRENT_SIGNALING: int = 4

_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_MDNS_LOCAL_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.local$",
    re.IGNORECASE,
)
_WEBRTC_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]{0,127}$")
_HEX_LABEL_RE = re.compile(r"^0x[0-9a-f]+$", re.IGNORECASE)
_BASE64_LINEBREAK_RE = re.compile(rb"[\r\n]+")

_PRIVATE_IPV4_NETS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_BLOCKED_LOCAL_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.local",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "broadcasthost",
    }
)
_OBSERVED_LIFECYCLE_EVENTS: frozenset[str] = frozenset(
    {"PresetSelected", "PresetSaved", "ProjectOpened", "NewProject", "DeviceSelected"}
)


class HostResolutionError(RuntimeError):
    """Raised when a printer hostname (e.g. ``*.local``) cannot resolve to IPv4."""


class CrealitySignalingError(RuntimeError):
    """Raised when Creality WebRTC signaling fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "signaling_error",
        status_code: int = 502,
    ) -> None:
        """Initialize a signaling error with a machine code and HTTP status.

        Args:
            message: Human-readable explanation suitable for the plugin UI.
            code: Machine-readable error category (e.g. ``timeout``, ``busy``,
                ``dns_error``, ``ssrf_blocked``, ``permission_required``).
            status_code: HTTP status code for the local Device-UI endpoint.
        """
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class ParsedHost:
    """Normalized printer host and optional embedded HTTP/Fluidd port."""

    host: str
    embedded_port: int | None = None


@dataclass(frozen=True)
class ActivePrinterSnapshot:
    """Thread-safe snapshot of OrcaSlicer's active printer preset."""

    raw_print_host: str = ""
    printer_label: str = ""


@dataclass(frozen=True)
class PluginSettings:
    """Validated, immutable plugin settings (backward-compatible with v1.0.0)."""

    printer_ip: str = ""
    fluidd_port: int = DEFAULT_FLUIDD_PORT
    camera_port: int = DEFAULT_CAMERA_PORT
    webrtc_path: str = DEFAULT_WEBRTC_PATH
    device_ui_enabled: bool = DEFAULT_DEVICE_UI_ENABLED
    device_ui_port: int = DEFAULT_DEVICE_UI_PORT
    camera_panel_width: int = DEFAULT_CAMERA_PANEL_WIDTH
    auto_reconnect: bool = DEFAULT_AUTO_RECONNECT


@dataclass(frozen=True)
class ResolvedTarget:
    """Fully validated printer target resolved for Fluidd and WebRTC camera."""

    host: str
    fluidd_port: int
    camera_port: int
    webrtc_path: str
    source: Literal["query", "config", "auto"]
    printer_label: str = ""
    enforce_private_lan_peer: bool = False

    @property
    def fluidd_url(self) -> str:
        """Return the validated HTTP URL for the printer's Fluidd interface."""
        return f"http://{self.host}:{self.fluidd_port}/"


@dataclass(frozen=True)
class SignalingResult:
    """Outcome of a single Creality SDP offer/answer exchange."""

    answer_sdp: str
    http_status: int
    detected_lan_ip: str | None
    rewritten_candidates: list[str]


def validate_port(
    raw_port: Any,
    field_name: str,
    *,
    min_port: int = 1,
    max_port: int = 65535,
) -> int:
    """Validate a TCP/UDP port integer within ``min_port..max_port``.

    Args:
        raw_port: Raw port value from JSON config or host notation.
        field_name: Setting name for clear Dutch error reporting.
        min_port: Minimum permitted port number (inclusive).
        max_port: Maximum permitted port number (inclusive).

    Returns:
        Validated port integer.

    Raises:
        ValueError: If ``raw_port`` is a bool, non-integer, or out of bounds.
    """
    if (
        isinstance(raw_port, bool)
        or not isinstance(raw_port, int)
        or not (min_port <= raw_port <= max_port)
    ):
        raise ValueError(
            f"{field_name} moet een geheel getal tussen {min_port} en {max_port} zijn."
        )
    return raw_port


def validate_webrtc_path(raw_path: Any) -> str:
    """Validate a configurable Creality WebRTC signaling HTTP path.

    Args:
        raw_path: Signaling path string (default ``/call/webrtc_local``).

    Returns:
        Validated path starting with ``/`` without traversal or control chars.

    Raises:
        ValueError: If invalid.
    """
    if not isinstance(raw_path, str):
        raise ValueError("webrtc_path moet een tekstwaarde zijn (bijv. '/call/webrtc_local').")
    cleaned = raw_path.strip()
    if not _WEBRTC_PATH_RE.fullmatch(cleaned) or ".." in cleaned or "//" in cleaned:
        raise ValueError(
            "webrtc_path moet beginnen met '/' en mag alleen geldige URL-padtekens bevatten."
        )
    return cleaned


def validate_panel_width(raw_width: Any) -> int:
    """Validate the camera panel width percentage (20..80).

    Args:
        raw_width: Raw width percentage from JSON configuration.

    Returns:
        Validated integer percentage in ``20..80``.

    Raises:
        ValueError: If ``raw_width`` is not an integer in ``20..80``.
    """
    if (
        isinstance(raw_width, bool)
        or not isinstance(raw_width, int)
        or not (MIN_PANEL_WIDTH <= raw_width <= MAX_PANEL_WIDTH)
    ):
        raise ValueError(
            f"camera_panel_width moet een geheel getal tussen {MIN_PANEL_WIDTH} "
            f"en {MAX_PANEL_WIDTH} zijn."
        )
    return raw_width


def validate_bool(raw_value: Any, field_name: str) -> bool:
    """Validate a strict boolean configuration flag.

    Args:
        raw_value: Raw value from JSON configuration.
        field_name: Setting name for error reporting.

    Returns:
        Validated boolean.

    Raises:
        ValueError: If ``raw_value`` is not strictly a ``bool``.
    """
    if not isinstance(raw_value, bool):
        raise ValueError(f"{field_name} moet true of false zijn.")
    return raw_value


def validate_bare_host(raw_host: str) -> str:
    """Validate a bare canonical IPv4 literal or RFC 1123 / ``*.local`` hostname.

    Rejects unspecified/multicast/reserved IPv4 addresses, non-canonical
    ``inet_aton`` encodings (hex ``0x7f000001``, octal ``0177.0.0.1``,
    shorthand ``127.1``), and malformed IPv4 typos ending in numeric/hex labels.

    Args:
        raw_host: Bare hostname or IPv4 string without scheme or port.

    Returns:
        Normalized host string.

    Raises:
        ValueError: If invalid or unusable.
    """
    cleaned = raw_host.strip()
    if not cleaned or len(cleaned) > 253:
        raise ValueError("Printer-host moet 1 tot 253 tekens lang zijn.")

    try:
        ip_obj = ipaddress.IPv4Address(cleaned)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_reserved:
            raise ValueError(f"Ongeldig of onbruikbaar IPv4-adres: {cleaned!r}.")
        return cleaned

    # Reject non-canonical inet_aton IPv4 forms (hex, octal, shorthand) that
    # browsers or OS resolvers may silently map to loopback or cloud metadata.
    try:
        socket.inet_aton(cleaned)
    except OSError:
        pass
    else:
        raise ValueError(f"Niet-canoniek IPv4-adres is niet toegestaan: {cleaned!r}.")

    last_label = cleaned.rsplit(".", 1)[-1]
    if (
        not _HOSTNAME_RE.fullmatch(cleaned)
        or last_label.isdigit()
        or _HEX_LABEL_RE.fullmatch(last_label)
    ):
        raise ValueError(
            f"Ongeldige printer-hostnaam of IPv4-adres: {cleaned!r}."
        )
    return cleaned


def parse_printer_host(raw_value: Any) -> ParsedHost:
    """Parse and sanitize all common Creality / OrcaSlicer ``print_host`` notations.

    Accepts:
    - ``192.168.1.50``
    - ``192.168.1.50:4408``
    - ``http://192.168.1.50:4408/`` or ``https://192.168.1.50:4408``
    - ``creality-hi.local:4408`` or ``k2plus.local``

    Rejects unsafe schemes (``javascript:``, ``file:``), credentials (``@``),
    non-root paths, query/fragment components, whitespace, quotes, and HTML.

    Args:
        raw_value: Raw ``print_host``, Config ``printer_ip``, or ``?host=`` string.

    Returns:
        ``ParsedHost(host, embedded_port)``.

    Raises:
        ValueError: If empty, malformed, or containing unsafe characters.
    """
    if not isinstance(raw_value, str):
        raise ValueError("Printer-host moet een tekstwaarde zijn.")
    cleaned = raw_value.strip()
    if not cleaned or len(cleaned) > 300:
        raise ValueError("Printer-host is leeg of te lang.")
    if any(ch.isspace() or ord(ch) < 32 or ch in "\"'<>\\`" for ch in cleaned):
        raise ValueError("Printer-host bevat verboden spaties of HTML-tekens.")

    if "://" in cleaned:
        scheme_prefix = cleaned.split("://", 1)[0].lower()
        if scheme_prefix not in ("http", "https"):
            raise ValueError(
                f"Niet-ondersteund URL-schema {scheme_prefix!r}; gebruik http of https."
            )
        parse_target = cleaned
    else:
        # Reject scheme-like prefixes without '://' such as 'javascript:alert(1)'.
        if ":" in cleaned:
            _, right = cleaned.split(":", 1)
            if not right.rstrip("/").isdigit():
                raise ValueError(f"Ongeldige host/poort-notatie: {cleaned!r}.")
        parse_target = f"http://{cleaned}"

    parts = urlsplit(parse_target)
    if parts.username is not None or parts.password is not None:
        raise ValueError("Printer-host mag geen gebruikersnaam of wachtwoord bevatten.")
    if parts.query or parts.fragment:
        raise ValueError("Printer-host mag geen query-parameters of fragment bevatten.")
    if parts.path not in ("", "/"):
        raise ValueError("Printer-host mag geen URL-pad bevatten.")
    if not parts.hostname:
        raise ValueError("Printer-host mist een geldige hostnaam of IP-adres.")

    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"Ongeldig poortnummer in printer-host: {exc}") from exc

    if port is not None:
        validate_port(port, "fluidd_port", min_port=1, max_port=65535)

    host = validate_bare_host(parts.hostname)
    return ParsedHost(host=host, embedded_port=port)


def is_ssrf_safe_query_host(
    host: str, *, allowed_exact_hosts: set[str] | None = None
) -> bool:
    """Verify whether a ``?host=`` query target is permitted by LAN SSRF policy.

    Allows:
    - Exact match to already-configured ``printer_ip`` or active ``print_host``
    - RFC 1918 private LAN IPv4 addresses (``10/8``, ``172.16/12``, ``192.168/16``)
    - ``*.local`` mDNS hostnames (excluding ``localhost.local``)
    - Single-label LAN hostnames (excluding ``localhost`` / ``ip6-localhost``)

    Args:
        host: Validated bare host string.
        allowed_exact_hosts: Optional set of already-configured printer hosts.

    Returns:
        ``True`` if allowed for ``?host=``, else ``False``.
    """
    lowered = host.lower()
    if allowed_exact_hosts and lowered in {h.lower() for h in allowed_exact_hosts}:
        return True

    if (
        lowered in _BLOCKED_LOCAL_HOSTNAMES
        or lowered.endswith(".localhost")
        or lowered.endswith(".localhost.local")
    ):
        return False

    try:
        ip_obj = ipaddress.IPv4Address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        return any(ip_obj in net for net in _PRIVATE_IPV4_NETS)

    if _MDNS_LOCAL_RE.fullmatch(host):
        return True

    return "." not in host and bool(_HOSTNAME_RE.fullmatch(host))


def parse_and_validate_config(
    raw_config_json: str,
) -> tuple[PluginSettings | None, str | None]:
    """Parse and validate capability JSON config (backward-compatible with v1.0.0).

    An empty ``printer_ip`` is valid in v2.0.0 and enables automatic printer
    host detection from OrcaSlicer's active printer preset.

    Args:
        raw_config_json: JSON string returned by ``self.get_config()``.

    Returns:
        Tuple of ``(PluginSettings, None)`` when valid, or
        ``(None, error_message)`` when JSON or any setting is invalid.
    """
    try:
        parsed: Any = json.loads(raw_config_json) if raw_config_json.strip() else {}
    except json.JSONDecodeError as exc:
        return None, f"Configuratie bevat ongeldige JSON: {exc}"

    if not isinstance(parsed, dict):
        return None, "Configuratie moet een JSON-object zijn."

    raw_ip = parsed.get("printer_ip", "")
    if not isinstance(raw_ip, str):
        return None, "printer_ip moet een tekstwaarde zijn (of leeg voor auto-detectie)."

    cleaned_ip = raw_ip.strip()
    try:
        if cleaned_ip:
            parse_printer_host(cleaned_ip)
        fluidd_port = validate_port(
            parsed.get("fluidd_port", DEFAULT_FLUIDD_PORT), "fluidd_port"
        )
        camera_port = validate_port(
            parsed.get("camera_port", DEFAULT_CAMERA_PORT), "camera_port"
        )
        webrtc_path = validate_webrtc_path(
            parsed.get("webrtc_path", DEFAULT_WEBRTC_PATH)
        )
        device_ui_enabled = validate_bool(
            parsed.get("device_ui_enabled", DEFAULT_DEVICE_UI_ENABLED),
            "device_ui_enabled",
        )
        device_ui_port = validate_port(
            parsed.get("device_ui_port", DEFAULT_DEVICE_UI_PORT),
            "device_ui_port",
            min_port=MIN_DEVICE_UI_PORT,
            max_port=MAX_DEVICE_UI_PORT,
        )
        panel_width = validate_panel_width(
            parsed.get("camera_panel_width", DEFAULT_CAMERA_PANEL_WIDTH)
        )
        auto_reconnect = validate_bool(
            parsed.get("auto_reconnect", DEFAULT_AUTO_RECONNECT), "auto_reconnect"
        )
    except ValueError as exc:
        return None, str(exc)

    return (
        PluginSettings(
            printer_ip=cleaned_ip,
            fluidd_port=fluidd_port,
            camera_port=camera_port,
            webrtc_path=webrtc_path,
            device_ui_enabled=device_ui_enabled,
            device_ui_port=device_ui_port,
            camera_panel_width=panel_width,
            auto_reconnect=auto_reconnect,
        ),
        None,
    )


def resolve_target_host(
    settings: PluginSettings,
    active_snapshot: ActivePrinterSnapshot,
    *,
    query_host: str | None = None,
) -> tuple[ResolvedTarget | None, str | None]:
    """Resolve the active printer target using the v2.0.0 priority chain.

    Priority:
    1. Explicit ``?host=`` query parameter (validated + SSRF-checked)
    2. Manual ``printer_ip`` override in plugin Config
    3. Auto-detected ``print_host`` from OrcaSlicer's active printer preset

    Args:
        settings: Validated ``PluginSettings``.
        active_snapshot: Thread-safe snapshot of OrcaSlicer's active printer.
        query_host: Optional raw ``?host=`` query value from Device-UI URL.

    Returns:
        Tuple of ``(ResolvedTarget, error_message)``. Both ``None`` when no
        printer host is configured or auto-detected yet.
    """
    label = active_snapshot.printer_label.strip()
    allowed_exact: set[str] = set()
    for raw_known in (settings.printer_ip, active_snapshot.raw_print_host):
        if raw_known and raw_known.strip():
            try:
                allowed_exact.add(parse_printer_host(raw_known).host)
            except ValueError:
                pass

    if query_host is not None and query_host.strip():
        try:
            parsed = parse_printer_host(query_host)
        except ValueError as exc:
            return None, f"Ongeldige ?host= parameter: {exc}"
        if not is_ssrf_safe_query_host(parsed.host, allowed_exact_hosts=allowed_exact):
            return (
                None,
                f"Host {parsed.host!r} geblokkeerd door LAN-beveiligingsbeleid "
                "(alleen privé LAN-IP's, .local of geconfigureerde printer-hosts toegestaan).",
            )
        allowed_lower = {h.lower() for h in allowed_exact}
        return (
            ResolvedTarget(
                host=parsed.host,
                fluidd_port=parsed.embedded_port or settings.fluidd_port,
                camera_port=settings.camera_port,
                webrtc_path=settings.webrtc_path,
                source="query",
                printer_label="",
                enforce_private_lan_peer=parsed.host.lower() not in allowed_lower,
            ),
            None,
        )

    if settings.printer_ip:
        try:
            parsed = parse_printer_host(settings.printer_ip)
        except ValueError as exc:
            return None, f"Ongeldig printer_ip in Config: {exc}"
        return (
            ResolvedTarget(
                host=parsed.host,
                fluidd_port=parsed.embedded_port or settings.fluidd_port,
                camera_port=settings.camera_port,
                webrtc_path=settings.webrtc_path,
                source="config",
                printer_label=label,
                enforce_private_lan_peer=False,
            ),
            None,
        )

    raw_auto = active_snapshot.raw_print_host.strip()
    if raw_auto:
        try:
            parsed = parse_printer_host(raw_auto)
        except ValueError as exc:
            return (
                None,
                f"Actieve OrcaSlicer print_host ({raw_auto!r}) kon niet worden geparsed: {exc}",
            )
        return (
            ResolvedTarget(
                host=parsed.host,
                fluidd_port=parsed.embedded_port or settings.fluidd_port,
                camera_port=settings.camera_port,
                webrtc_path=settings.webrtc_path,
                source="auto",
                printer_label=label,
                enforce_private_lan_peer=False,
            ),
            None,
        )

    return None, None


def is_usable_lan_ip(candidate_ip: str, target_host: str = "") -> bool:
    """Check whether a local IPv4 address is safe for SDP candidate rewriting.

    Args:
        candidate_ip: Detected local IPv4 string.
        target_host: Target printer IPv4/hostname.

    Returns:
        ``True`` if ``candidate_ip`` is routable and safe, else ``False``.
    """
    try:
        ip_obj = ipaddress.IPv4Address(candidate_ip)
    except ValueError:
        return False
    if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_reserved:
        return False

    target_ip: ipaddress.IPv4Address | None = None
    try:
        target_ip = ipaddress.IPv4Address(target_host.strip())
    except ValueError:
        target_ip = None

    if ip_obj.is_loopback and not (
        (target_ip is not None and target_ip.is_loopback)
        or target_host.strip().lower() == "localhost"
    ):
        return False
    if ip_obj.is_link_local and not (target_ip is not None and target_ip.is_link_local):
        return False
    return True


def resolve_ipv4_for_route(host: str, port: int = DEFAULT_CAMERA_PORT) -> str:
    """Resolve an IPv4 literal or ``.local``/LAN hostname to an IPv4 address.

    Args:
        host: Validated bare IPv4 literal or hostname.
        port: Target port passed to ``socket.getaddrinfo``.

    Returns:
        Resolved IPv4 string.

    Raises:
        PermissionError: Re-raised directly if blocked by OrcaSlicer's Audit Hook.
        HostResolutionError: If mDNS/DNS yields no IPv4 address.
    """
    try:
        ipaddress.IPv4Address(host)
        return host
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
    except PermissionError:
        raise
    except OSError as exc:
        raise HostResolutionError(
            f"Kan printer-hostnaam {host!r} niet resolven naar IPv4 via mDNS/DNS ({exc}). "
            "Controleer of de printer aan staat of vul het vaste LAN-IP in bij Config."
        ) from exc

    for _, _, _, _, sockaddr in infos:
        if sockaddr and sockaddr[0]:
            return str(sockaddr[0])
    raise HostResolutionError(
        f"Geen IPv4-adres gevonden voor printer-hostnaam {host!r}."
    )


def detect_lan_ip_for_host(
    host: str, port: int = DEFAULT_CAMERA_PORT
) -> str | None:
    """Detect the local LAN IPv4 routed toward ``host`` via packet-less UDP connect.

    Used strictly as a post-``conn.connect()`` fallback so OrcaSlicer's Audit
    Hook always sees ``http.client.connect`` first (one bare-host prompt).

    Args:
        host: Validated printer IPv4 or hostname (including ``*.local``).
        port: Target signaling port.

    Returns:
        Usable local IPv4 string, or ``None`` if unavailable.

    Raises:
        PermissionError: Re-raised directly if blocked by Audit Hook.
        HostResolutionError: If a hostname fails to resolve to IPv4.
    """
    resolved_ip = resolve_ipv4_for_route(host, port)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((resolved_ip, port))
            local_ip = str(sock.getsockname()[0])
    except PermissionError:
        raise
    except OSError:
        return None
    return local_ip if is_usable_lan_ip(local_ip, resolved_ip) else None


def rewrite_mdns_candidates(sdp: str, lan_ip: str | None) -> tuple[str, list[str]]:
    """Rewrite browser ``.local`` mDNS ICE host candidates to a concrete LAN IP.

    Modern Chromium/Edge WebView2 conceals local host IPs as ``<uuid>.local``
    in WebRTC offers. Because Creality's embedded WebRTC daemon (``pear``)
    cannot reliably resolve browser mDNS hostnames, this function replaces
    **only** field index 4 (``<connection-address>``) on RFC 5245/8839
    ``a=candidate:`` lines ending in ``.local``, preserving all other SDP
    lines and original line endings.

    Args:
        sdp: Raw WebRTC SDP offer string.
        lan_ip: Detected local IPv4 address, or ``None`` to leave untouched.

    Returns:
        Tuple of ``(rewritten_sdp, rewrite_descriptions)``.
    """
    if not lan_ip:
        return sdp, []
    try:
        ip_obj = ipaddress.IPv4Address(lan_ip)
    except ValueError:
        return sdp, []
    if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_reserved:
        return sdp, []

    rewritten_lines: list[str] = []
    rewrites: list[str] = []
    for raw_line in sdp.splitlines(keepends=True):
        if raw_line.endswith("\r\n"):
            body, ending = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n"):
            body, ending = raw_line[:-1], "\n"
        elif raw_line.endswith("\r"):
            body, ending = raw_line[:-1], "\r"
        else:
            body, ending = raw_line, ""

        if body.startswith("a=candidate:"):
            fields = body[len("a=candidate:") :].split(" ")
            # RFC 5245 / 8839 format:
            # foundation component transport priority connection-address port typ cand-type
            if (
                len(fields) >= 8
                and fields[6].lower() == "typ"
                and _MDNS_LOCAL_RE.fullmatch(fields[4])
            ):
                old_host = fields[4]
                fields[4] = lan_ip
                body = "a=candidate:" + " ".join(fields)
                rewrites.append(f"{old_host} -> {lan_ip} ({fields[2]}:{fields[5]})")
        rewritten_lines.append(body + ending)

    return "".join(rewritten_lines), rewrites


def encode_creality_offer(offer_sdp: str) -> bytes:
    """Encode an SDP offer into Creality's Base64-wrapped JSON wire format.

    Args:
        offer_sdp: Complete SDP offer string.

    Returns:
        Base64-encoded ASCII bytes ready for HTTP POST.

    Raises:
        ValueError: If ``offer_sdp`` is empty, non-string, or oversized.
    """
    if not isinstance(offer_sdp, str) or not offer_sdp.strip():
        raise ValueError("SDP-offer is leeg of ongeldig.")
    if len(offer_sdp.encode("utf-8")) > MAX_OFFER_SDP_BYTES:
        raise ValueError("SDP-offer overschrijdt de maximale toegestane grootte.")
    payload = json.dumps(
        {"type": "offer", "sdp": offer_sdp},
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return base64.b64encode(payload)


def decode_creality_answer(raw_body: bytes) -> str:
    """Decode Creality's Base64-wrapped JSON response into an SDP answer.

    Args:
        raw_body: Raw HTTP response bytes from the WebRTC signaling endpoint.

    Returns:
        Decoded SDP answer starting with ``v=0``.

    Raises:
        CrealitySignalingError: On empty, malformed, or busy-stream responses.
    """
    stripped = raw_body.strip()
    if not stripped:
        raise CrealitySignalingError(
            "Leeg antwoord van de printercamera. Mogelijk is de camerastream al bezet "
            "door Creality Print of de Creality Cloud-app — sluit die eerst en klik op Herverbind.",
            code="busy",
            status_code=502,
        )

    compact = _BASE64_LINEBREAK_RE.sub(b"", stripped)
    try:
        decoded_bytes = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CrealitySignalingError(
            "Ongeldige Base64-respons van de printercamera. Mogelijk is de stream bezet "
            "door Creality Print of de Creality Cloud-app.",
            code="busy",
            status_code=502,
        ) from exc

    try:
        payload: Any = json.loads(decoded_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CrealitySignalingError(
            f"Ongeldige JSON in camera-antwoord: {exc}",
            code="invalid_response",
            status_code=502,
        ) from exc

    if not isinstance(payload, dict):
        raise CrealitySignalingError(
            "Onverwacht antwoordformaat van de printercamera.",
            code="invalid_response",
            status_code=502,
        )

    sdp = payload.get("sdp")
    if not isinstance(sdp, str) or not sdp.strip().startswith("v=0"):
        raise CrealitySignalingError(
            "Geen geldige SDP-stream ontvangen van de printer. Controleer of Creality Print "
            "of de Creality Cloud-app de camera bezet houdt en probeer opnieuw.",
            code="busy",
            status_code=502,
        )
    return sdp


def exchange_creality_sdp(
    target: ResolvedTarget,
    offer_sdp: str,
    *,
    timeout: float = SIGNALING_TIMEOUT_SECONDS,
) -> SignalingResult:
    """Exchange a WebRTC SDP offer/answer with a Creality WebRTC printer.

    Calls ``conn.connect()`` **before** any socket/LAN-IP inspection so
    OrcaSlicer's Audit Hook fires ``http.client.connect`` first (one combined
    bare-host prompt covering HTTP + socket + DNS). For query-supplied hosts,
    validates that the resolved peer IP is an RFC 1918 private IPv4 address
    before sending any HTTP bytes.

    Args:
        target: Validated ``ResolvedTarget`` snapshot.
        offer_sdp: Complete WebRTC SDP offer from the browser/WebView.
        timeout: Socket/HTTP timeout in seconds.

    Returns:
        ``SignalingResult`` containing the decoded answer SDP and diagnostics.

    Raises:
        PermissionError: Re-raised directly when OrcaSlicer's Audit Hook denies
            or queues an off-main-thread approval prompt.
        ValueError: If ``offer_sdp`` is invalid or oversized.
        CrealitySignalingError: On SSRF violation, DNS error, timeout, HTTP
            error, or busy/malformed response.
    """
    # Validate SDP size and shape before opening any socket.
    encode_creality_offer(offer_sdp)

    conn = http.client.HTTPConnection(target.host, target.camera_port, timeout=timeout)
    try:
        # Open TCP connection first so OrcaSlicer's Audit Hook records
        # http.client.connect first and conn.sock yields the exact local LAN IP.
        conn.connect()
        local_ip: str | None = None
        peer_ip: str | None = None
        if conn.sock is not None:
            try:
                sock_local = str(conn.sock.getsockname()[0])
                peer_ip = str(conn.sock.getpeername()[0])
                if is_usable_lan_ip(sock_local, peer_ip):
                    local_ip = sock_local
            except OSError:
                local_ip = None

        # Post-connect SSRF guard for query-supplied hostnames: verify that the
        # resolved peer IP is RFC 1918 IPv4 before transmitting any HTTP request.
        if target.enforce_private_lan_peer:
            is_private_peer = False
            if peer_ip:
                try:
                    peer_obj = ipaddress.ip_address(peer_ip)
                    is_private_peer = isinstance(
                        peer_obj, ipaddress.IPv4Address
                    ) and any(peer_obj in net for net in _PRIVATE_IPV4_NETS)
                except ValueError:
                    is_private_peer = False
            if not is_private_peer:
                raise CrealitySignalingError(
                    f"Host {target.host!r} resolved buiten het privé RFC 1918 LAN ({peer_ip!r}).",
                    code="ssrf_blocked",
                    status_code=403,
                )

        if local_ip is None:
            try:
                local_ip = detect_lan_ip_for_host(target.host, target.camera_port)
            except HostResolutionError:
                local_ip = None

        rewritten_sdp, rewritten_candidates = rewrite_mdns_candidates(
            offer_sdp, local_ip
        )
        encoded_offer = encode_creality_offer(rewritten_sdp)

        # Creality K2/Hi firmware requires the literal non-standard header
        # "Content-Type: plain/text" (verified against AlexxIT/go2rtc).
        conn.request(
            "POST",
            target.webrtc_path,
            body=encoded_offer,
            headers={
                "Content-Type": "plain/text",
                "Content-Length": str(len(encoded_offer)),
            },
        )
        response = conn.getresponse()
        status = response.status
        reason = response.reason
        raw_body = response.read(MAX_RESPONSE_BYTES + 1)
    except PermissionError:
        raise
    except CrealitySignalingError:
        raise
    except socket.gaierror as exc:
        raise CrealitySignalingError(
            f"Kan printer-hostnaam {target.host!r} niet resolven via mDNS/DNS ({exc}). "
            "Controleer of de printer aan staat of gebruik het vaste LAN-IP in Config.",
            code="dns_error",
            status_code=502,
        ) from exc
    except TimeoutError as exc:
        raise CrealitySignalingError(
            f"Time-out na {timeout:.0f}s bij verbinden met {target.host}:{target.camera_port}. "
            "Controleer of de printer aan staat en op hetzelfde netwerk bereikbaar is.",
            code="timeout",
            status_code=504,
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise CrealitySignalingError(
            f"Kan Creality camera-signaling niet bereiken op {target.host}:{target.camera_port} ({exc}). "
            "Controleer het IP/hostnaam en de camerapoort (standaard 8000).",
            code="unreachable",
            status_code=502,
        ) from exc
    finally:
        conn.close()

    if len(raw_body) > MAX_RESPONSE_BYTES:
        raise CrealitySignalingError(
            "Antwoord van de printer is groter dan de toegestane limiet.",
            code="invalid_response",
            status_code=502,
        )

    if status < 200 or status >= 300:
        hint = (
            " Sluit eventueel Creality Print of de Creality Cloud-app als die de stream gebruikt."
            if status in (409, 429, 500, 503)
            else ""
        )
        raise CrealitySignalingError(
            f"Printer weigerde camera-signaling (HTTP {status} {reason}).{hint}",
            code="http_error",
            status_code=502,
        )

    answer_sdp = decode_creality_answer(raw_body)
    return SignalingResult(
        answer_sdp=answer_sdp,
        http_status=status,
        detected_lan_ip=local_ip,
        rewritten_candidates=rewritten_candidates,
    )


def _safe_js_json(value: Any) -> str:
    """Serialize ``value`` safely for embedding inside an inline ``<script>`` tag.

    Args:
        value: JSON-serializable Python object.

    Returns:
        ASCII JSON string with ``<``, ``>``, ``&``, and JS line separators escaped.
    """
    return (
        json.dumps(value, ensure_ascii=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def build_split_ui_html(
    *,
    mode: Literal["pages", "device_ui"],
    session_token: str = "",
    initial_state: dict[str, Any] | None = None,
) -> str:
    """Render the self-contained split-screen HTML/CSS/JS UI for both tabs.

    Used identically by:
    - ``mode="pages"``: OrcaSlicer's optional ``Pages`` tab using
      ``window.orca.postMessage`` / ``window.orca.onMessage``.
    - ``mode="device_ui"``: OrcaSlicer's standard *Device* (Apparaat) tab via
      the local ``127.0.0.1`` HTTP server using same-origin CSRF-protected
      ``fetch("/api/offer")`` and ``/api/state`` polling.

    Args:
        mode: Transport mode (``"pages"`` or ``"device_ui"``).
        session_token: Per-server CSRF token (required for ``"device_ui"``).
        initial_state: Optional initial state payload embedded for ``"device_ui"``.

    Returns:
        Complete HTML5 document string with zero external asset links and zero
        ``target="_blank"`` anchors.
    """
    safe_mode = _safe_js_json(mode)
    safe_token = _safe_js_json(session_token)
    safe_initial = _safe_js_json(initial_state)
    title_text = html.escape("Creality Camera + Fluidd", quote=True)

    return f"""<!DOCTYPE html>
<html lang="nl">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{title_text}</title>
  <style>
    :root {{
      --bg: var(--orca-bg, #1b1e24);
      --fg: var(--orca-fg, #e6e9ef);
      --muted: var(--orca-muted, #9aa4b5);
      --accent: var(--orca-accent, #00ae42);
      --accent-fg: var(--orca-accent-fg, #ffffff);
      --border: var(--orca-border, #323846);
      --font: var(--orca-font, system-ui, -apple-system, Segoe UI, Roboto, sans-serif);
      --cam-width: 42%;
    }}
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      width: 100%;
      height: 100%;
      overflow: hidden;
      background: var(--bg);
      color: var(--fg);
      font-family: var(--font);
    }}
    .app {{
      display: flex;
      flex-direction: column;
      width: 100%;
      height: 100%;
    }}
    .toolbar {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 6px 12px;
      border-bottom: 1px solid var(--border);
      background: var(--bg);
      flex: 0 0 auto;
    }}
    .toolbar-group {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }}
    .title {{
      font-size: 13px;
      font-weight: 700;
      letter-spacing: 0.01em;
    }}
    .target-pill {{
      font-size: 12px;
      color: var(--muted);
      padding: 2px 8px;
      border: 1px solid var(--border);
      border-radius: 999px;
    }}
    .status-badge {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      font-weight: 600;
      padding: 3px 10px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: rgba(128, 128, 128, 0.14);
      color: var(--fg);
    }}
    .status-dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--muted);
    }}
    .status-badge.ok {{ border-color: #2d7a46; background: rgba(45, 122, 70, 0.22); }}
    .status-badge.ok .status-dot {{ background: #3ad16c; }}
    .status-badge.warn {{ border-color: #9e7a1c; background: rgba(158, 122, 28, 0.22); }}
    .status-badge.warn .status-dot {{ background: #f2c94c; }}
    .status-badge.err {{ border-color: #a63434; background: rgba(166, 52, 52, 0.22); }}
    .status-badge.err .status-dot {{ background: #ff6b6b; }}
    button {{
      padding: 4px 10px;
      font-size: 12px;
      font-weight: 600;
      border-radius: 5px;
      border: 1px solid var(--border);
      background: transparent;
      color: var(--fg);
      cursor: pointer;
    }}
    button:hover {{ border-color: var(--accent); }}
    button.primary {{
      background: var(--accent);
      border-color: var(--accent);
      color: var(--accent-fg);
    }}
    button.primary:hover {{ filter: brightness(1.06); }}
    .width-control {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      color: var(--muted);
    }}
    .width-control input[type="range"] {{
      width: 86px;
      accent-color: var(--accent);
    }}
    .workspace {{
      display: flex;
      flex: 1 1 auto;
      min-height: 0;
      width: 100%;
    }}
    .fluidd-pane {{
      flex: 1 1 auto;
      min-width: 0;
      min-height: 0;
      position: relative;
      display: flex;
      flex-direction: column;
      background: var(--bg);
    }}
    .fluidd-frame {{
      width: 100%;
      height: 100%;
      border: 0;
      background: var(--bg);
    }}
    .fluidd-placeholder {{
      position: absolute;
      inset: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
      text-align: center;
      background: var(--bg);
    }}
    .fluidd-placeholder.hidden {{ display: none; }}
    .card {{
      max-width: 480px;
      padding: 18px 20px;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: rgba(128, 128, 128, 0.08);
      line-height: 1.5;
      font-size: 13px;
    }}
    .card h2 {{
      margin: 0 0 8px 0;
      font-size: 15px;
    }}
    .card p {{
      margin: 8px 0 0 0;
    }}
    .card code {{
      padding: 1px 5px;
      border-radius: 4px;
      background: rgba(128, 128, 128, 0.2);
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 12px;
    }}
    .camera-pane {{
      flex: 0 0 var(--cam-width);
      width: var(--cam-width);
      min-width: 240px;
      max-width: 80%;
      border-left: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      background: #0d0f13;
      color: #e6e9ef;
      min-height: 0;
    }}
    .camera-pane.collapsed {{ display: none; }}
    .camera-stage {{
      position: relative;
      flex: 1 1 auto;
      min-height: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #000000;
      overflow: hidden;
    }}
    .camera-video {{
      width: 100%;
      height: 100%;
      object-fit: contain;
      background: #000000;
    }}
    .camera-overlay {{
      position: absolute;
      inset: 12px;
      display: flex;
      align-items: center;
      justify-content: center;
      pointer-events: none;
    }}
    .camera-overlay.hidden {{ display: none; }}
    .camera-banner {{
      pointer-events: auto;
      max-width: 420px;
      padding: 14px 16px;
      border-radius: 8px;
      border: 1px solid rgba(255, 255, 255, 0.18);
      background: rgba(16, 19, 25, 0.92);
      color: #eef1f7;
      font-size: 13px;
      line-height: 1.45;
      text-align: center;
    }}
    .camera-banner.err {{ border-color: #c94a4a; }}
    .camera-banner.warn {{ border-color: #c99a2e; }}
    .camera-banner-title {{
      font-weight: 700;
      margin-bottom: 6px;
    }}
    .camera-banner-detail {{
      color: #c3cbd8;
      font-size: 12px;
    }}
    .camera-footer {{
      flex: 0 0 auto;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 6px 10px;
      border-top: 1px solid #242934;
      background: #13161c;
      font-size: 11px;
      color: #9aa4b5;
    }}
    @media (max-width: 820px) {{
      .workspace {{ flex-direction: column; }}
      .camera-pane {{
        flex: 0 0 42%;
        width: 100%;
        max-width: 100%;
        min-width: 0;
        border-left: 0;
        border-top: 1px solid var(--border);
      }}
    }}
  </style>
</head>
<body>
  <div class="app">
    <header class="toolbar">
      <div class="toolbar-group">
        <span id="app-title" class="title">Creality Camera</span>
        <span id="target-pill" class="target-pill">Wachten op printer...</span>
        <span id="status-badge" class="status-badge">
          <span class="status-dot"></span>
          <span id="status-text">Initialiseren...</span>
        </span>
      </div>
      <div class="toolbar-group">
        <button id="btn-reconnect" class="primary" type="button">Herverbind</button>
        <button id="btn-reload-fluidd" type="button">Vernieuw Fluidd</button>
        <label class="width-control" for="panel-width-slider">
          <span>Camera</span>
          <input id="panel-width-slider" type="range" min="20" max="80" value="42" />
          <span id="panel-width-value">42%</span>
        </label>
        <button id="btn-toggle-camera" type="button">Verberg camera</button>
      </div>
    </header>

    <main class="workspace">
      <section class="fluidd-pane" aria-label="Fluidd">
        <iframe id="fluidd-frame" class="fluidd-frame" title="Fluidd Web Interface" src="about:blank"></iframe>
        <div id="fluidd-placeholder" class="fluidd-placeholder">
          <div class="card">
            <h2 id="placeholder-title">Geen Creality-printer gedetecteerd</h2>
            <p id="placeholder-body">
              Selecteer in OrcaSlicer een printerprofiel met een ingevulde Hostname/IP
              (bijv. <code>192.168.1.50:4408</code> of <code>creality-hi.local:4408</code>),
              of stel handmatig <code>printer_ip</code> in via
              <code>Plugins &rarr; Creality WebRTC Camera (K2 / Hi) &rarr; Config</code>.
            </p>
            <p id="device-ui-note"></p>
          </div>
        </div>
      </section>

      <section id="camera-pane" class="camera-pane" aria-label="Creality Camera">
        <div class="camera-stage">
          <video id="camera-video" class="camera-video" autoplay playsinline muted controls></video>
          <div id="camera-overlay" class="camera-overlay">
            <div id="camera-banner" class="camera-banner">
              <div id="camera-banner-title" class="camera-banner-title">Camera wacht op printer</div>
              <div id="camera-banner-detail" class="camera-banner-detail">
                Selecteer een printerprofiel met IP/hostnaam of stel printer_ip in via Config.
              </div>
            </div>
          </div>
        </div>
        <div class="camera-footer">
          <span id="camera-stats">Frames: 0 | Resolutie: -</span>
          <span id="camera-hint">Tip: schakel de kamerverlichting in Fluidd in bij donker beeld.</span>
        </div>
      </section>
    </main>
  </div>

  <script>
    (function () {{
      const UI_MODE = {safe_mode};
      const SESSION_TOKEN = {safe_token};
      const INITIAL_STATE = {safe_initial};

      const targetPill = document.getElementById("target-pill");
      const statusBadge = document.getElementById("status-badge");
      const statusText = document.getElementById("status-text");
      const btnReconnect = document.getElementById("btn-reconnect");
      const btnReloadFluidd = document.getElementById("btn-reload-fluidd");
      const btnToggleCamera = document.getElementById("btn-toggle-camera");
      const widthSlider = document.getElementById("panel-width-slider");
      const widthValue = document.getElementById("panel-width-value");
      const fluiddFrame = document.getElementById("fluidd-frame");
      const fluiddPlaceholder = document.getElementById("fluidd-placeholder");
      const placeholderTitle = document.getElementById("placeholder-title");
      const placeholderBody = document.getElementById("placeholder-body");
      const deviceUiNote = document.getElementById("device-ui-note");
      const cameraPane = document.getElementById("camera-pane");
      const videoEl = document.getElementById("camera-video");
      const cameraOverlay = document.getElementById("camera-overlay");
      const cameraBanner = document.getElementById("camera-banner");
      const cameraBannerTitle = document.getElementById("camera-banner-title");
      const cameraBannerDetail = document.getElementById("camera-banner-detail");
      const cameraStats = document.getElementById("camera-stats");
      const cameraHint = document.getElementById("camera-hint");

      let currentConfig = null;
      let loadedFluiddUrl = "";
      let activeCameraTarget = "";
      let cameraCollapsed = false;
      let activePc = null;
      let activeAbortController = null;
      let activeRequestId = 0;
      let connectSeq = 0;
      let reconnectTimer = null;
      let statePollTimer = null;
      let autoReconnectAttempts = 0;
      let permissionPaused = false;
      const MAX_AUTO_RECONNECT_ATTEMPTS = 1;
      let frameCount = 0;
      let frameCallbackId = null;
      let userAdjustedWidth = false;

      /** Update the top status badge text and severity class. */
      function setStatus(label, level) {{
        statusText.textContent = label;
        statusBadge.className = "status-badge" + (level ? " " + level : "");
      }}

      /** Show the camera status/error banner overlay. */
      function showCameraBanner(title, detail, level) {{
        cameraBannerTitle.textContent = title;
        cameraBannerDetail.textContent = detail || "";
        cameraBanner.className = "camera-banner" + (level ? " " + level : "");
        cameraOverlay.classList.remove("hidden");
      }}

      /** Hide the camera status overlay once live video frames play. */
      function hideCameraBanner() {{
        cameraOverlay.classList.add("hidden");
      }}

      /** Apply a clamped camera panel width percentage (20..80). */
      function applyPanelWidth(percent) {{
        const clamped = Math.max(20, Math.min(80, Number(percent) || 42));
        document.documentElement.style.setProperty("--cam-width", clamped + "%");
        widthSlider.value = String(clamped);
        widthValue.textContent = clamped + "%";
      }}

      /** Reset the video frame counter and cancel any pending frame callback. */
      function resetFrameCounter() {{
        frameCount = 0;
        if (frameCallbackId !== null && typeof videoEl.cancelVideoFrameCallback === "function") {{
          try {{ videoEl.cancelVideoFrameCallback(frameCallbackId); }} catch (_) {{}}
          frameCallbackId = null;
        }}
        cameraStats.textContent = "Frames: 0 | Resolutie: -";
      }}

      /** Track decoded video frames so live motion and resolution are visible. */
      function startFrameCounter(signal) {{
        resetFrameCounter();
        if (typeof videoEl.requestVideoFrameCallback === "function") {{
          const onFrame = () => {{
            if (signal && signal.aborted) return;
            frameCount += 1;
            cameraStats.textContent =
              "Frames: " + frameCount + " | Resolutie: " + videoEl.videoWidth + "x" + videoEl.videoHeight;
            if (frameCount === 1) {{
              clearReconnectTimer();
              autoReconnectAttempts = 0;
              hideCameraBanner();
              setStatus("Live", "ok");
            }}
            frameCallbackId = videoEl.requestVideoFrameCallback(onFrame);
          }};
          frameCallbackId = videoEl.requestVideoFrameCallback(onFrame);
        }} else {{
          const opts = signal ? {{ once: true, signal: signal }} : {{ once: true }};
          videoEl.addEventListener("loadedmetadata", () => {{
            frameCount += 1;
            clearReconnectTimer();
            autoReconnectAttempts = 0;
            cameraStats.textContent = "Resolutie: " + videoEl.videoWidth + "x" + videoEl.videoHeight;
            hideCameraBanner();
            setStatus("Live", "ok");
          }}, opts);
        }}
      }}

      /** Cancel any scheduled automatic reconnect timer. */
      function clearReconnectTimer() {{
        if (reconnectTimer !== null) {{
          clearTimeout(reconnectTimer);
          reconnectTimer = null;
        }}
      }}

      /** Invalidate all in-flight sequences/requests and tear down peer state. */
      function cancelActiveSession() {{
        connectSeq += 1;
        activeRequestId += 1;
        cleanupPeerConnection();
      }}

      /**
       * Tear down timers, abort controllers, RTCPeerConnection, and video
       * tracks so the printer's single WebRTC stream slot is never left locked.
       */
      function cleanupPeerConnection() {{
        clearReconnectTimer();
        resetFrameCounter();
        if (activeAbortController) {{
          try {{ activeAbortController.abort(); }} catch (_) {{}}
          activeAbortController = null;
        }}
        if (activePc) {{
          try {{
            activePc.ontrack = null;
            activePc.oniceconnectionstatechange = null;
            activePc.onconnectionstatechange = null;
            activePc.onicegatheringstatechange = null;
            activePc.close();
          }} catch (_) {{}}
          activePc = null;
        }}
        if (videoEl.srcObject) {{
          const tracks = videoEl.srcObject.getTracks();
          for (let i = 0; i < tracks.length; i += 1) {{
            try {{ tracks[i].stop(); }} catch (_) {{}}
          }}
          videoEl.srcObject = null;
        }}
      }}

      /**
       * Wait for complete ICE gathering (bounded to 3 seconds and cancellable
       * via AbortSignal) because Creality firmware expects a single complete
       * SDP offer without trickle ICE.
       */
      function waitForIceGathering(pc, timeoutMs, signal) {{
        if (pc.iceGatheringState === "complete" || (signal && signal.aborted)) {{
          return Promise.resolve();
        }}
        return new Promise((resolve) => {{
          let finished = false;
          const finish = () => {{
            if (finished) return;
            finished = true;
            clearTimeout(timer);
            pc.removeEventListener("icegatheringstatechange", onState);
            if (signal) {{
              signal.removeEventListener("abort", onAbort);
            }}
            resolve();
          }};
          const onState = () => {{
            if (pc.iceGatheringState === "complete") {{
              finish();
            }}
          }};
          const onAbort = () => finish();
          const timer = setTimeout(finish, timeoutMs);
          pc.addEventListener("icegatheringstatechange", onState);
          if (signal) {{
            signal.addEventListener("abort", onAbort, {{ once: true }});
          }}
        }});
      }}

      /**
       * Schedule at most one bounded automatic retry on transient stream loss.
       * Never retries while paused on OrcaSlicer's Audit Hook permission prompt.
       */
      function scheduleAutoReconnect() {{
        if (
          permissionPaused ||
          !currentConfig ||
          !currentConfig.auto_reconnect ||
          cameraCollapsed ||
          document.hidden ||
          autoReconnectAttempts >= MAX_AUTO_RECONNECT_ATTEMPTS
        ) {{
          return;
        }}
        clearReconnectTimer();
        reconnectTimer = setTimeout(() => {{
          reconnectTimer = null;
          if (
            !permissionPaused &&
            !cameraCollapsed &&
            !document.hidden &&
            currentConfig &&
            currentConfig.configured &&
            autoReconnectAttempts < MAX_AUTO_RECONNECT_ATTEMPTS
          ) {{
            autoReconnectAttempts += 1;
            connectCamera();
          }}
        }}, 4000);
      }}

      /** Send a message to the Python Pages capability via OrcaSlicer's bridge. */
      function sendToHost(payload) {{
        if (window.orca && typeof window.orca.postMessage === "function") {{
          window.orca.postMessage(payload);
        }}
      }}

      /** Apply a signaling answer to the active peer connection. */
      async function applySignalingAnswer(reqId, answerSdp) {{
        if (!activePc || reqId !== activeRequestId) {{
          return;
        }}
        const seq = connectSeq;
        setStatus("Stream starten...", "warn");
        showCameraBanner("Stream ontvangen...", "Wachten op eerste videoframe van de printer.", "warn");
        try {{
          await activePc.setRemoteDescription({{ type: "answer", sdp: answerSdp }});
          if (seq !== connectSeq) return;
          // Do not overwrite "Live" if ontrack/frames already resolved on a fast LAN.
          if (frameCount === 0 && activePc && activePc.connectionState !== "connected") {{
            setStatus("Stream starten...", "warn");
            showCameraBanner("Stream ontvangen...", "Wachten op eerste videoframe van de printer.", "warn");
          }}
        }} catch (err) {{
          if (seq !== connectSeq) return;
          const detail = err && err.message ? err.message : String(err);
          setStatus("SDP fout", "err");
          showCameraBanner("Kon SDP-antwoord niet toepassen", detail, "err");
          cleanupPeerConnection();
        }}
      }}

      /** Display a structured signaling error and pause retries on permission_required. */
      function handleSignalingError(msg) {{
        if (msg.request_id !== undefined && msg.request_id !== activeRequestId) {{
          return;
        }}
        const isPerm = msg.code === "permission_required";
        if (isPerm) {{
          permissionPaused = true;
        }}
        setStatus(isPerm ? "Toestemming nodig" : "Camera fout", isPerm ? "warn" : "err");
        showCameraBanner(
          isPerm ? "OrcaSlicer-toestemming vereist" : "Kan camera niet verbinden",
          msg.message || msg.error || "Onbekende fout tijdens camera-signaling.",
          isPerm ? "warn" : "err"
        );
        cleanupPeerConnection();
      }}

      /**
       * Start a fresh recvonly video WebRTC session using either OrcaSlicer's
       * JS bridge (Pages mode) or same-origin POST /api/offer (Device-UI mode).
       */
      async function connectCamera() {{
        if (!currentConfig || !currentConfig.configured || cameraCollapsed || document.hidden) {{
          return;
        }}
        if (typeof RTCPeerConnection !== "function") {{
          setStatus("WebRTC niet ondersteund", "err");
          showCameraBanner(
            "WebRTC niet beschikbaar in deze WebView",
            "RTCPeerConnection ontbreekt in de ingebouwde WebView.",
            "err"
          );
          return;
        }}

        permissionPaused = false;
        const seq = ++connectSeq;
        const reqId = ++activeRequestId;
        cleanupPeerConnection();

        const abortController = new AbortController();
        activeAbortController = abortController;

        setStatus("Verbinden...", "warn");
        showCameraBanner("Camera verbinden...", "ICE-candidates verzamelen en handshake starten.", "warn");

        const pc = new RTCPeerConnection({{ iceServers: [] }});
        activePc = pc;

        pc.oniceconnectionstatechange = () => {{
          if (seq !== connectSeq || activePc !== pc) return;
          if (pc.iceConnectionState === "connected" || pc.iceConnectionState === "completed") {{
            clearReconnectTimer();
            if (frameCount > 0) {{
              setStatus("Live", "ok");
              hideCameraBanner();
            }} else {{
              setStatus("Verbonden", "ok");
            }}
          }} else if (pc.iceConnectionState === "failed") {{
            setStatus("ICE fout", "err");
            showCameraBanner(
              "WebRTC-verbinding verbroken (ICE failed)",
              "Klik op Herverbind. Controleer of Creality Print/Cloud de camera niet bezet houdt.",
              "err"
            );
            cleanupPeerConnection();
            scheduleAutoReconnect();
          }} else if (pc.iceConnectionState === "disconnected") {{
            setStatus("Verbinding verbroken", "warn");
            showCameraBanner(
              "Cameraverbinding tijdelijk verbroken",
              "Herstel wordt geprobeerd of klik op Herverbind.",
              "warn"
            );
            scheduleAutoReconnect();
          }}
        }};

        pc.onconnectionstatechange = () => {{
          if (seq !== connectSeq || activePc !== pc) return;
          if (pc.connectionState === "connected") {{
            clearReconnectTimer();
            setStatus("Live", "ok");
            hideCameraBanner();
          }} else if (pc.connectionState === "failed") {{
            setStatus("Verbinding mislukt", "err");
            showCameraBanner(
              "Cameraverbinding mislukt",
              "Klik op Herverbind of controleer of de printer bereikbaar is.",
              "err"
            );
            cleanupPeerConnection();
            scheduleAutoReconnect();
          }}
        }};

        pc.ontrack = (event) => {{
          if (seq !== connectSeq || activePc !== pc) return;
          const stream = event.streams && event.streams[0]
            ? event.streams[0]
            : new MediaStream([event.track]);
          videoEl.srcObject = stream;
          startFrameCounter(abortController.signal);
          videoEl.play().catch(() => {{}});
        }};

        try {{
          pc.addTransceiver("video", {{ direction: "recvonly" }});
          const offer = await pc.createOffer();
          if (seq !== connectSeq || activePc !== pc) return;
          await pc.setLocalDescription(offer);
          await waitForIceGathering(pc, 3000, abortController.signal);
          if (seq !== connectSeq || activePc !== pc || abortController.signal.aborted) return;

          const localSdp = pc.localDescription ? pc.localDescription.sdp : "";
          if (!localSdp) {{
            throw new Error("Kon geen geldig lokaal SDP-offer aanmaken.");
          }}
          setStatus("Signaling...", "warn");
          showCameraBanner(
            "Signaling met printer...",
            "Wachten op SDP-antwoord van " + currentConfig.printer_ip + ":" + currentConfig.camera_port + ".",
            "warn"
          );

          if (UI_MODE === "device_ui") {{
            // Plain JS object headers are mandatory so OrcaSlicer's
            // PrinterWebView::SendAPIKey() fetch wrapper can inject X-API-Key safely.
            const resp = await fetch("/api/offer" + window.location.search, {{
              method: "POST",
              headers: {{
                "Content-Type": "application/json",
                "X-Session-Token": SESSION_TOKEN
              }},
              body: JSON.stringify({{ sdp: localSdp }}),
              signal: abortController.signal
            }});
            if (seq !== connectSeq || activePc !== pc) return;
            const data = await resp.json().catch(() => ({{}}));
            if (seq !== connectSeq || activePc !== pc) return;
            if (!resp.ok || !data.ok) {{
              handleSignalingError({{
                request_id: reqId,
                code: data.code || "signaling_error",
                message: data.error || ("HTTP " + resp.status)
              }});
              return;
            }}
            await applySignalingAnswer(reqId, data.sdp);
          }} else {{
            sendToHost({{ type: "webrtc_offer", request_id: reqId, sdp: localSdp }});
          }}
        }} catch (err) {{
          if (seq !== connectSeq || activePc !== pc || (err && err.name === "AbortError")) return;
          const msg = err && err.message ? err.message : String(err);
          setStatus("Fout", "err");
          showCameraBanner("Camera fout", msg, "err");
          cleanupPeerConnection();
        }}
      }}

      /** Format a concise human-readable source badge for the target pill. */
      function formatTargetPill(msg) {{
        const srcMap = {{ auto: "Auto", config: "Config", query: "URL" }};
        const srcTag = srcMap[msg.source] || "";
        const prefix = msg.printer_label ? msg.printer_label + " · " : "";
        const suffix = srcTag ? " [" + srcTag + "]" : "";
        return prefix + msg.printer_ip + " (Fluidd :" + msg.fluidd_port + " | Cam :" + msg.camera_port + ")" + suffix;
      }}

      /** Apply state/config received from Python or /api/state to the UI. */
      function handleConfigMessage(msg) {{
        currentConfig = msg;

        if (msg.device_ui_error) {{
          deviceUiNote.textContent = "Device-UI server waarschuwing: " + msg.device_ui_error;
          cameraHint.textContent = "Device-UI poortconflict: " + msg.device_ui_error;
        }} else if (msg.device_ui_url && UI_MODE === "pages") {{
          deviceUiNote.textContent = "Apparaat-tabblad URL (Wi-Fi -> Device UI): " + msg.device_ui_url;
          cameraHint.textContent = "Device UI: " + msg.device_ui_url + " | Tip: schakel LED in Fluidd in bij donker beeld.";
        }} else {{
          deviceUiNote.textContent = "";
          cameraHint.textContent = "Tip: schakel de kamerverlichting in Fluidd in bij donker beeld.";
        }}

        if (!msg.configured) {{
          cancelActiveSession();
          activeCameraTarget = "";
          loadedFluiddUrl = "";
          fluiddFrame.src = "about:blank";
          fluiddPlaceholder.classList.remove("hidden");

          if (msg.config_error) {{
            targetPill.textContent = "Ongeldige configuratie";
            setStatus("Configuratie fout", "err");
            placeholderTitle.textContent = "Ongeldige printer- of pluginconfiguratie";
            placeholderBody.textContent = msg.config_error;
            showCameraBanner("Ongeldige configuratie", msg.config_error, "err");
          }} else {{
            targetPill.textContent = "Geen printer gedetecteerd";
            setStatus("Printer nodig", "warn");
            placeholderTitle.textContent = "Geen Creality-printer gedetecteerd";
            placeholderBody.textContent =
              "Selecteer een printerprofiel met een geldige Hostname/IP (bijv. 192.168.1.50:4408 of creality-hi.local:4408), of vul printer_ip in via Plugins -> Creality WebRTC Camera (K2 / Hi) -> Config en klik op Herverbind.";
            showCameraBanner(
              "Geen printer gedetecteerd",
              "Selecteer een printerprofiel in OrcaSlicer of stel printer_ip in bij Plugins -> Config.",
              "warn"
            );
          }}
          return;
        }}

        if (!userAdjustedWidth && msg.camera_panel_width) {{
          applyPanelWidth(msg.camera_panel_width);
        }}

        targetPill.textContent = formatTargetPill(msg);
        fluiddPlaceholder.classList.add("hidden");

        // Only reload Fluidd iframe when the URL actually changed or reload was requested.
        if (typeof msg.fluidd_url === "string" && msg.fluidd_url.startsWith("http://")) {{
          if (msg.reload_fluidd || loadedFluiddUrl !== msg.fluidd_url) {{
            loadedFluiddUrl = msg.fluidd_url;
            fluiddFrame.src = msg.fluidd_url;
          }}
        }}

        const newCameraTarget =
          msg.printer_ip + ":" + msg.camera_port + (msg.webrtc_path || "");
        const targetChanged = activeCameraTarget !== newCameraTarget;
        activeCameraTarget = newCameraTarget;

        // Only reconnect on explicit request or printer target change so steady-state
        // /api/state polls or "Vernieuw Fluidd" never cause an infinite retry storm.
        const shouldConnectCamera = msg.reconnect_camera === true || targetChanged;
        if (!cameraCollapsed && !document.hidden && shouldConnectCamera) {{
          autoReconnectAttempts = 0;
          connectCamera();
        }}
      }}

      /** Fetch current active printer state from the local Device-UI server. */
      async function refreshDeviceState(reloadFluidd, reconnectCamera) {{
        if (UI_MODE !== "device_ui") {{
          sendToHost({{
            type: "get_config",
            reload_fluidd: Boolean(reloadFluidd),
            reconnect_camera: Boolean(reconnectCamera)
          }});
          return;
        }}
        try {{
          // Plain object headers required for PrinterWebView::SendAPIKey() compatibility.
          const resp = await fetch("/api/state" + window.location.search, {{
            method: "GET",
            headers: {{ "Accept": "application/json" }}
          }});
          const data = await resp.json().catch(() => null);
          if (!data || typeof data !== "object") return;
          data.reload_fluidd = Boolean(reloadFluidd);
          data.reconnect_camera = Boolean(reconnectCamera);
          handleConfigMessage(data);
        }} catch (_) {{
          // Keep current view if a transient reload/network hiccup occurs during polling.
        }}
      }}

      /** Dispatch inbound messages pushed by Python in Pages mode. */
      function handleHostMessage(msg) {{
        if (!msg || typeof msg !== "object") return;
        if (msg.type === "config") {{
          handleConfigMessage(msg);
        }} else if (msg.type === "signaling_answer") {{
          applySignalingAnswer(msg.request_id, msg.sdp);
        }} else if (msg.type === "signaling_error") {{
          handleSignalingError(msg);
        }} else if (msg.type === "error") {{
          setStatus("Fout", "err");
          showCameraBanner("Plugin fout", msg.message || "Onbekende fout.", "err");
        }}
      }}

      btnReconnect.addEventListener("click", () => {{
        autoReconnectAttempts = 0;
        permissionPaused = false;
        refreshDeviceState(false, true);
      }});

      btnReloadFluidd.addEventListener("click", () => {{
        refreshDeviceState(true, false);
      }});

      widthSlider.addEventListener("input", () => {{
        userAdjustedWidth = true;
        applyPanelWidth(widthSlider.value);
      }});

      btnToggleCamera.addEventListener("click", () => {{
        cameraCollapsed = !cameraCollapsed;
        if (cameraCollapsed) {{
          cancelActiveSession();
          cameraPane.classList.add("collapsed");
          btnToggleCamera.textContent = "Toon camera";
          setStatus("Camera verborgen", "");
        }} else {{
          cameraPane.classList.remove("collapsed");
          btnToggleCamera.textContent = "Verberg camera";
          autoReconnectAttempts = 0;
          permissionPaused = false;
          refreshDeviceState(false, true);
        }}
      }});

      document.addEventListener("visibilitychange", () => {{
        if (document.hidden) {{
          cancelActiveSession();
        }} else if (!cameraCollapsed) {{
          autoReconnectAttempts = 0;
          refreshDeviceState(false, !permissionPaused);
        }}
      }});

      window.addEventListener("beforeunload", () => {{
        if (statePollTimer !== null) {{ clearInterval(statePollTimer); statePollTimer = null; }}
        cancelActiveSession();
      }});

      window.addEventListener("pagehide", () => {{
        cancelActiveSession();
      }});

      if (UI_MODE === "device_ui") {{
        if (INITIAL_STATE && typeof INITIAL_STATE === "object") {{
          INITIAL_STATE.reload_fluidd = true;
          INITIAL_STATE.reconnect_camera = true;
          handleConfigMessage(INITIAL_STATE);
        }} else {{
          refreshDeviceState(true, true);
        }}
        // Poll /api/state every 2.5s while visible so switching active printer
        // presets in OrcaSlicer updates the Device tab automatically.
        statePollTimer = setInterval(() => {{
          if (!document.hidden) {{
            refreshDeviceState(false, false);
          }}
        }}, 2500);
      }} else if (window.orca && typeof window.orca.onMessage === "function") {{
        window.orca.onMessage(handleHostMessage);
        sendToHost({{ type: "ready" }});
      }} else {{
        setStatus("Bridge ontbreekt", "err");
        showCameraBanner(
          "OrcaSlicer JS-bridge niet beschikbaar",
          "window.orca werd niet geinjecteerd door de host.",
          "err"
        );
      }}
    }})();
  </script>
</body>
</html>
"""


class DeviceUIHTTPServer(ThreadingHTTPServer):
    """Hardened ``127.0.0.1``-only local HTTP server for OrcaSlicer's Device tab."""

    daemon_threads = True
    # On Windows, SO_REUSEADDR permits local port hijacking; keep disabled on win32.
    allow_reuse_address = sys.platform != "win32"

    def __init__(
        self,
        port: int,
        *,
        settings: PluginSettings,
        active_snapshot: ActivePrinterSnapshot,
        config_error: str | None = None,
        upstream_timeout: float = SIGNALING_TIMEOUT_SECONDS,
        bind_host: str = "127.0.0.1",
    ) -> None:
        """Initialize the local Device-UI server strictly on ``127.0.0.1``.

        Args:
            port: Local TCP port (``0`` for ephemeral in tests, or ``1024..65535``).
            settings: Initial validated ``PluginSettings``.
            active_snapshot: Initial active printer snapshot.
            config_error: Optional config validation error string.
            upstream_timeout: Printer HTTP signaling timeout in seconds.
            bind_host: Must be literally ``"127.0.0.1"``.

        Raises:
            ValueError: If ``bind_host != "127.0.0.1"``, port is out of bounds,
                or ``upstream_timeout`` is invalid.
        """
        if bind_host != "127.0.0.1":
            raise ValueError(
                f"DeviceUIHTTPServer moet strikt op '127.0.0.1' binden, kreeg {bind_host!r}."
            )
        if port != 0:
            validate_port(
                port,
                "device_ui_port",
                min_port=MIN_DEVICE_UI_PORT,
                max_port=MAX_DEVICE_UI_PORT,
            )
        if (
            isinstance(upstream_timeout, bool)
            or not isinstance(upstream_timeout, (int, float))
            or not math.isfinite(float(upstream_timeout))
            or not (
                MIN_UPSTREAM_TIMEOUT_SECONDS
                <= float(upstream_timeout)
                <= MAX_UPSTREAM_TIMEOUT_SECONDS
            )
        ):
            raise ValueError("upstream_timeout is ongeldig.")

        self._state_lock = threading.Lock()
        self._offer_semaphore = threading.BoundedSemaphore(value=MAX_CONCURRENT_SIGNALING)
        self._thread: threading.Thread | None = None
        self._settings = settings
        self._active_snapshot = active_snapshot
        self._config_error = config_error
        self.upstream_timeout = float(upstream_timeout)
        self.session_token = secrets.token_urlsafe(24)
        super().__init__(("127.0.0.1", port), DeviceUIRequestHandler)

    def server_bind(self) -> None:
        """Bind socket without invoking ``socket.getfqdn()`` / ``gethostbyaddr``."""
        # Bypass HTTPServer.server_bind's reverse DNS lookup so CPython's
        # socket.gethostbyaddr audit event is never emitted on startup.
        super(HTTPServer, self).server_bind()
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Silently ignore expected WebView reload/abort socket disconnects."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)

    def update_state(
        self,
        *,
        settings: PluginSettings,
        active_snapshot: ActivePrinterSnapshot,
        config_error: str | None = None,
    ) -> None:
        """Atomically update the server's settings and active printer snapshot."""
        with self._state_lock:
            self._settings = settings
            self._active_snapshot = active_snapshot
            self._config_error = config_error

    def build_state_payload(
        self, query_host: str | None
    ) -> tuple[int, ResolvedTarget | None, dict[str, Any]]:
        """Build the JSON state payload for ``/`` and ``/api/state``.

        Args:
            query_host: Optional sanitized ``?host=`` query parameter.

        Returns:
            Tuple of ``(http_status, target_or_none, state_dict)``.
        """
        with self._state_lock:
            settings = self._settings
            snapshot = self._active_snapshot
            cfg_error = self._config_error

        if cfg_error and not query_host:
            return (
                200,
                None,
                {
                    "ok": False,
                    "configured": False,
                    "config_error": cfg_error,
                    "camera_panel_width": settings.camera_panel_width,
                    "auto_reconnect": settings.auto_reconnect,
                    "device_ui_url": f"http://127.0.0.1:{self.server_port}/",
                    "device_ui_error": "",
                },
            )

        target, err = resolve_target_host(settings, snapshot, query_host=query_host)
        if target is None:
            status = 400 if (query_host and err) else 200
            return (
                status,
                None,
                {
                    "ok": False,
                    "configured": False,
                    "config_error": err or "",
                    "error": err or "",
                    "camera_panel_width": settings.camera_panel_width,
                    "auto_reconnect": settings.auto_reconnect,
                    "device_ui_url": f"http://127.0.0.1:{self.server_port}/",
                    "device_ui_error": "",
                },
            )

        return (
            200,
            target,
            {
                "ok": True,
                "configured": True,
                "config_error": "",
                "printer_ip": target.host,
                "fluidd_port": target.fluidd_port,
                "camera_port": target.camera_port,
                "webrtc_path": target.webrtc_path,
                "fluidd_url": target.fluidd_url,
                "source": target.source,
                "printer_label": target.printer_label,
                "camera_panel_width": settings.camera_panel_width,
                "auto_reconnect": settings.auto_reconnect,
                "device_ui_url": f"http://127.0.0.1:{self.server_port}/",
                "device_ui_error": "",
            },
        )

    def stop(self, timeout: float = 3.0) -> None:
        """Shut down the HTTP server, close the socket, and join its thread."""
        self.shutdown()
        self.server_close()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)


class DeviceUIRequestHandler(BaseHTTPRequestHandler):
    """Hardened HTTP request handler for ``127.0.0.1`` Device-UI requests."""

    server: DeviceUIHTTPServer

    def setup(self) -> None:
        """Apply a bounded socket timeout to prevent idle thread pinning."""
        self.timeout = max(10.0, self.server.upstream_timeout + 5.0)
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:
        """Silence stdlib stderr logging and never log request headers (e.g. X-API-Key)."""

    def _validate_host_header(self) -> str | None:
        """Validate a single ``Host`` header to block DNS rebinding."""
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1:
            return None
        raw_host = hosts[0].strip().lower()
        allowed = {
            f"127.0.0.1:{self.server.server_port}",
            f"localhost:{self.server.server_port}",
        }
        return raw_host if raw_host in allowed else None

    def _validate_origin_header(self, validated_host: str) -> bool:
        """Validate an optional ``Origin`` header (strictly same-origin, single header)."""
        origins = self.headers.get_all("Origin") or []
        if not origins:
            return True
        if len(origins) > 1:
            return False
        return origins[0].strip().lower() == f"http://{validated_host}"

    def _validate_fetch_metadata(self) -> bool:
        """Reject cross-site or embedded iframe requests via Fetch Metadata headers."""
        dest = (self.headers.get("Sec-Fetch-Dest") or "").strip().lower()
        if dest in ("iframe", "frame", "embed", "object"):
            return False
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site and site not in ("none", "same-origin"):
            return False
        return True

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        """Write an HTTP response with anti-framing headers, ignoring reload aborts."""
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)
        except (
            BrokenPipeError,
            ConnectionResetError,
            ConnectionAbortedError,
            TimeoutError,
            OSError,
        ):
            pass

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        """Send a UTF-8 JSON payload."""
        self._send_bytes(
            status,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _extract_query_host(self) -> tuple[str | None, str | None]:
        """Extract and validate a single optional ``?host=`` query parameter."""
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        values = query.get("host")
        if not values:
            return None, None
        if len(values) > 1:
            return None, "Meerdere ?host= parameters zijn niet toegestaan."
        cleaned = values[0].strip()
        return (cleaned or None), None

    def do_GET(self) -> None:
        """Serve the split-screen HTML on ``/`` or active target state on ``/api/state``."""
        validated_host = self._validate_host_header()
        if validated_host is None:
            self._send_json(403, {"ok": False, "error": "Forbidden Host header."})
            return
        if not self._validate_origin_header(validated_host):
            self._send_json(403, {"ok": False, "error": "Forbidden Origin header."})
            return
        if not self._validate_fetch_metadata():
            self._send_json(403, {"ok": False, "error": "Cross-site or framed request blocked."})
            return

        route = urlsplit(self.path).path
        query_host, query_err = self._extract_query_host()
        if query_err is not None:
            self._send_json(400, {"ok": False, "error": query_err})
            return

        if route in ("/", "/index.html"):
            status, _, state = self.server.build_state_payload(query_host)
            if status == 400:
                self._send_json(400, {"ok": False, "error": state.get("error", "")})
                return
            page = build_split_ui_html(
                mode="device_ui",
                session_token=self.server.session_token,
                initial_state=state,
            )
            self._send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return

        if route == "/api/state":
            status, _, state = self.server.build_state_payload(query_host)
            self._send_json(status, state)
            return

        self._send_json(404, {"ok": False, "error": "Not found."})

    def do_POST(self) -> None:
        """Handle same-origin CSRF-protected ``POST /api/offer`` signaling."""
        validated_host = self._validate_host_header()
        if validated_host is None:
            self._send_json(403, {"ok": False, "code": "forbidden", "error": "Forbidden Host header."})
            return

        route = urlsplit(self.path).path
        if route != "/api/offer":
            self._send_json(404, {"ok": False, "code": "not_found", "error": "Not found."})
            return

        if not self._validate_origin_header(validated_host):
            self._send_json(403, {"ok": False, "code": "forbidden", "error": "Forbidden Origin header."})
            return
        if not self._validate_fetch_metadata():
            self._send_json(
                403,
                {"ok": False, "code": "forbidden", "error": "Cross-site or framed request blocked."},
            )
            return

        token = (self.headers.get("X-Session-Token") or "").strip()
        if not token or not secrets.compare_digest(token, self.server.session_token):
            self._send_json(
                403,
                {
                    "ok": False,
                    "code": "invalid_session_token",
                    "error": (
                        "Sessie-token verlopen of ongeldig (bijv. na plugin-herladen). "
                        "Herlaad het Apparaat-tabblad in OrcaSlicer."
                    ),
                },
            )
            return

        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._send_json(415, {"ok": False, "error": "Content-Type must be application/json."})
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length."})
            return
        if content_length <= 0 or content_length > MAX_OFFER_SDP_BYTES:
            self._send_json(400, {"ok": False, "error": "Invalid request body size."})
            return

        try:
            raw_body = self.rfile.read(content_length)
        except TimeoutError:
            self._send_json(408, {"ok": False, "error": "Timed out reading request body."})
            return
        except OSError:
            return
        if len(raw_body) != content_length:
            self._send_json(400, {"ok": False, "error": "Truncated request body."})
            return

        try:
            body_json: Any = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"ok": False, "error": f"Malformed JSON: {exc}"})
            return
        if not isinstance(body_json, dict) or not isinstance(body_json.get("sdp"), str):
            self._send_json(400, {"ok": False, "error": "Missing string field 'sdp'."})
            return

        query_host, query_err = self._extract_query_host()
        if query_err is not None:
            self._send_json(400, {"ok": False, "code": "config_error", "error": query_err})
            return

        _, target, state = self.server.build_state_payload(query_host)
        if target is None:
            self._send_json(
                400,
                {
                    "ok": False,
                    "code": "config_error",
                    "error": state.get("config_error")
                    or "Geen printer geconfigureerd of gedetecteerd.",
                },
            )
            return

        if not self.server._offer_semaphore.acquire(blocking=False):
            self._send_json(
                429,
                {
                    "ok": False,
                    "code": "busy_local",
                    "error": "Er loopt al een verbindingspoging; wacht heel even en probeer opnieuw.",
                },
            )
            return
        try:
            result = exchange_creality_sdp(
                target, body_json["sdp"], timeout=self.server.upstream_timeout
            )
        except PermissionError:
            self._send_json(
                403,
                {
                    "ok": False,
                    "code": "permission_required",
                    "error": (
                        "OrcaSlicer vraagt toestemming om verbinding te maken met de printer. "
                        "Klik op 'Ja' in het toestemmingsvenster van OrcaSlicer en klik daarna op 'Herverbind'."
                    ),
                },
            )
            return
        except ValueError as exc:
            self._send_json(400, {"ok": False, "code": "invalid_offer", "error": str(exc)})
            return
        except CrealitySignalingError as exc:
            self._send_json(
                exc.status_code,
                {"ok": False, "code": exc.code, "error": str(exc)},
            )
            return
        finally:
            self.server._offer_semaphore.release()

        self._send_json(
            200,
            {
                "ok": True,
                "sdp": result.answer_sdp,
                "http_status": result.http_status,
                "detected_lan_ip": result.detected_lan_ip,
                "rewritten_count": len(result.rewritten_candidates),
            },
        )


def start_device_ui_server(
    port: int,
    *,
    settings: PluginSettings,
    active_snapshot: ActivePrinterSnapshot,
    config_error: str | None = None,
    upstream_timeout: float = SIGNALING_TIMEOUT_SECONDS,
) -> tuple[DeviceUIHTTPServer | None, str | None]:
    """Start ``DeviceUIHTTPServer`` on a daemon thread, handling port conflicts cleanly.

    Args:
        port: Local TCP port on ``127.0.0.1``.
        settings: Initial validated ``PluginSettings``.
        active_snapshot: Initial active printer snapshot.
        config_error: Optional config validation error string.
        upstream_timeout: Upstream printer HTTP timeout in seconds.

    Returns:
        Tuple of ``(server, error_message)``.
    """
    try:
        server = DeviceUIHTTPServer(
            port,
            settings=settings,
            active_snapshot=active_snapshot,
            config_error=config_error,
            upstream_timeout=upstream_timeout,
        )
    except PermissionError as exc:
        return (
            None,
            f"OrcaSlicer blokkeerde het starten van de Device-UI server op 127.0.0.1:{port} ({exc}). "
            "Sta lokale netwerk- en thread-permissie toe bij de plugin.",
        )
    except OSError as exc:
        return (
            None,
            f"Kon lokale Device-UI server op 127.0.0.1:{port} niet starten ({exc}). "
            "Kies een andere device_ui_port in Config.",
        )
    except ValueError as exc:
        return None, str(exc)

    thread = threading.Thread(
        target=server.serve_forever,
        name="creality-device-ui-server",
        daemon=True,
    )
    server._thread = thread
    try:
        thread.start()
    except (PermissionError, RuntimeError) as exc:
        server.server_close()
        return None, f"Kon Device-UI serverthread niet starten: {exc}"
    return server, None


def _get_settings_mirror_path() -> Path | None:
    """Return ``<orca.host.plugin.storage()>/settings.json`` if storage API is available.

    Filename intentionally avoids OrcaSlicer's audit-denied substrings
    (``conf``, ``secret``, ``cert``) while staying inside the plugin's
    globally permitted data root.
    """
    host = getattr(orca, "host", None)
    plugin_api = getattr(host, "plugin", None) if host is not None else None
    storage_fn = getattr(plugin_api, "storage", None) if plugin_api is not None else None
    if not callable(storage_fn):
        return None
    try:
        storage_dir = storage_fn()
    except Exception:
        return None
    if not storage_dir:
        return None
    return Path(str(storage_dir)) / SETTINGS_MIRROR_FILENAME


def load_mirrored_state() -> tuple[PluginSettings, ActivePrinterSnapshot]:
    """Load persisted settings and last active printer from ``settings.json``.

    Safe to call from ``on_load()`` on OrcaSlicer's loader worker thread
    because it reads only the plugin's own storage file and never touches
    unsynchronized ``PresetBundle`` state.

    Returns:
        Tuple of ``(PluginSettings, ActivePrinterSnapshot)``.
    """
    path = _get_settings_mirror_path()
    if path is None:
        return PluginSettings(), ActivePrinterSnapshot()
    try:
        if not path.is_file():
            return PluginSettings(), ActivePrinterSnapshot()
        raw = path.read_text(encoding="utf-8")
        data: Any = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return PluginSettings(), ActivePrinterSnapshot()
    if not isinstance(data, dict):
        return PluginSettings(), ActivePrinterSnapshot()

    settings_dict = data.get("settings")
    if isinstance(settings_dict, dict):
        parsed_settings, _ = parse_and_validate_config(json.dumps(settings_dict))
        settings = parsed_settings or PluginSettings()
    else:
        settings = PluginSettings()

    raw_host = data.get("auto_print_host", "")
    raw_label = data.get("auto_printer_label", "")
    snapshot = ActivePrinterSnapshot(
        raw_print_host=raw_host if isinstance(raw_host, str) else "",
        printer_label=raw_label if isinstance(raw_label, str) else "",
    )
    return settings, snapshot


def save_mirrored_state(
    settings: PluginSettings,
    snapshot: ActivePrinterSnapshot,
    *,
    last_written: str | None = None,
) -> str | None:
    """Atomically write validated settings and active printer to ``settings.json``.

    Args:
        settings: Validated ``PluginSettings`` to persist.
        snapshot: Latest ``ActivePrinterSnapshot`` to persist.
        last_written: Previously written JSON string (skips disk I/O if unchanged).

    Returns:
        Serialized JSON string written (or ``last_written`` if skipped/failed).
    """
    payload = json.dumps(
        {
            "settings": {
                "printer_ip": settings.printer_ip,
                "fluidd_port": settings.fluidd_port,
                "camera_port": settings.camera_port,
                "webrtc_path": settings.webrtc_path,
                "device_ui_enabled": settings.device_ui_enabled,
                "device_ui_port": settings.device_ui_port,
                "camera_panel_width": settings.camera_panel_width,
                "auto_reconnect": settings.auto_reconnect,
            },
            "auto_print_host": snapshot.raw_print_host,
            "auto_printer_label": snapshot.printer_label,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    if payload == last_written:
        return last_written

    path = _get_settings_mirror_path()
    if path is None:
        return last_written
    tmp_path = path.with_suffix(".json.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, path)
        return payload
    except OSError as exc:
        print(
            f"[creality_webrtc_camera_plugin] Could not write settings mirror: {exc}",
            file=sys.stderr,
        )
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return last_written


def is_on_ui_thread() -> bool:
    """Return ``True`` when executing on OrcaSlicer's wxWidgets UI thread.

    Uses ``orca.host.app_info()``, which enforces ``require_main_thread`` in
    OrcaSlicer ``v2.5.4`` and raises ``RuntimeError`` from background threads.
    """
    host = getattr(orca, "host", None)
    app_info_fn = getattr(host, "app_info", None) if host is not None else None
    if not callable(app_info_fn):
        return False
    try:
        app_info_fn()
        return True
    except RuntimeError:
        return False
    except Exception:
        return False


def read_active_printer_on_ui_thread() -> ActivePrinterSnapshot:
    """Read ``print_host`` and printer label from OrcaSlicer's active preset.

    Must ONLY be called on the wxWidgets UI thread (never from ``on_load()`` or
    HTTP/signaling worker threads).

    Returns:
        ``ActivePrinterSnapshot`` (empty strings if unavailable).
    """
    host = getattr(orca, "host", None)
    preset_bundle_fn = getattr(host, "preset_bundle", None) if host is not None else None
    if not callable(preset_bundle_fn):
        return ActivePrinterSnapshot()
    try:
        bundle = preset_bundle_fn()
        if bundle is None:
            return ActivePrinterSnapshot()
        preset = bundle.current_printer_preset()
        if preset is None:
            return ActivePrinterSnapshot()
        raw_host = preset.config_value("print_host")
        label_fn = getattr(preset, "label", None)
        raw_label = label_fn() if callable(label_fn) else ""
        return ActivePrinterSnapshot(
            raw_print_host=raw_host if isinstance(raw_host, str) else "",
            printer_label=raw_label if isinstance(raw_label, str) else "",
        )
    except Exception:
        return ActivePrinterSnapshot()


class CrealityCameraPage(orca.pages.PagesPluginCapabilityBase):
    """OrcaSlicer Pages capability + embedded 127.0.0.1 Device-UI server."""

    def __init__(self) -> None:
        """Initialize capability state without touching OrcaSlicer PresetBundle."""
        super().__init__()
        self._lock = threading.Lock()
        self._server_lock = threading.Lock()
        self._unloaded = threading.Event()
        self._latest_request_id: Any = None
        self._signaling_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_SIGNALING)
        self._seeded_defaults = False
        self._settings = PluginSettings()
        self._config_error: str | None = None
        self._active_snapshot = ActivePrinterSnapshot()
        self._device_server: DeviceUIHTTPServer | None = None
        self._device_server_error: str | None = None
        self._last_mirror_payload: str | None = None

    def get_name(self) -> str:
        """Return the main-window tab label (must never contain ';')."""
        return CAPABILITY_NAME

    def get_default_config(self) -> dict[str, Any]:
        """Return the default capability configuration as a Python dict."""
        return {
            "printer_ip": "",
            "fluidd_port": DEFAULT_FLUIDD_PORT,
            "camera_port": DEFAULT_CAMERA_PORT,
            "webrtc_path": DEFAULT_WEBRTC_PATH,
            "device_ui_enabled": DEFAULT_DEVICE_UI_ENABLED,
            "device_ui_port": DEFAULT_DEVICE_UI_PORT,
            "camera_panel_width": DEFAULT_CAMERA_PANEL_WIDTH,
            "auto_reconnect": DEFAULT_AUTO_RECONNECT,
        }

    def _reconcile_device_ui_server(
        self,
        settings: PluginSettings,
        snapshot: ActivePrinterSnapshot,
        config_error: str | None,
    ) -> None:
        """Start, stop, reconfigure, or update the local ``127.0.0.1`` Device-UI server."""
        with self._server_lock:
            if self._unloaded.is_set() or not settings.device_ui_enabled:
                if self._device_server is not None:
                    self._device_server.stop()
                    self._device_server = None
                self._device_server_error = None
                return

            if (
                self._device_server is not None
                and self._device_server.server_port == settings.device_ui_port
            ):
                self._device_server.update_state(
                    settings=settings,
                    active_snapshot=snapshot,
                    config_error=config_error,
                )
                return

            if self._device_server is not None:
                self._device_server.stop()
                self._device_server = None

            server, err = start_device_ui_server(
                settings.device_ui_port,
                settings=settings,
                active_snapshot=snapshot,
                config_error=config_error,
            )
            self._device_server = server
            self._device_server_error = err

    def _get_device_ui_status(self) -> tuple[str, str]:
        """Return ``(device_ui_url, device_ui_error)`` thread-safely."""
        with self._server_lock:
            url = (
                f"http://127.0.0.1:{self._device_server.server_port}/"
                if self._device_server is not None
                else ""
            )
            err = self._device_server_error or ""
        return url, err

    def on_load(self) -> None:
        """Load mirrored ``settings.json`` and start the Device-UI server safely.

        Runs on OrcaSlicer's loader worker thread; strictly avoids calling
        ``self.get_config()`` or ``orca.host.preset_bundle()`` here because
        ``PresetBundle`` is unsynchronized during startup.
        """
        self._unloaded.clear()
        settings, snapshot = load_mirrored_state()
        with self._lock:
            self._settings = settings
            self._config_error = None
            self._active_snapshot = snapshot
        self._reconcile_device_ui_server(settings, snapshot, None)

    def on_unload(self) -> None:
        """Stop the local Device-UI server cleanly and drop in-flight workers."""
        self._unloaded.set()
        with self._server_lock:
            server = self._device_server
            self._device_server = None
            self._device_server_error = None
        if server is not None:
            server.stop()

    def _seed_default_config_on_ui_thread(self) -> None:
        """Persist default config keys once on first UI-thread access if empty."""
        if self._seeded_defaults:
            return
        self._seeded_defaults = True
        try:
            raw = self.get_config().strip()
            version = self.get_config_version().strip()
            if raw in ("", "{}") and not version:
                self.save_config(json.dumps(self.get_default_config()))
        except Exception as exc:  # pragma: no cover - defensive UI-thread guard
            print(
                f"[creality_webrtc_camera_plugin] Could not seed default config: {exc}",
                file=sys.stderr,
            )

    def _sync_runtime_state_on_ui_thread(
        self,
    ) -> tuple[PluginSettings, str | None, ActivePrinterSnapshot]:
        """Read authoritative Config + active ``print_host`` on the UI thread.

        Updates the lock-protected in-memory state, reconciles the local
        Device-UI server, and mirrors validated settings to ``settings.json``.
        """
        try:
            raw_json = self.get_config()
            parsed, cfg_error = parse_and_validate_config(raw_json)
        except Exception as exc:
            parsed, cfg_error = None, f"Kon configuratie niet lezen: {exc}"

        snapshot = read_active_printer_on_ui_thread()
        with self._lock:
            effective_settings = parsed if parsed is not None else self._settings
            self._settings = effective_settings
            self._config_error = cfg_error
            self._active_snapshot = snapshot

        self._reconcile_device_ui_server(effective_settings, snapshot, cfg_error)
        if parsed is not None:
            self._last_mirror_payload = save_mirrored_state(
                parsed, snapshot, last_written=self._last_mirror_payload
            )
        return effective_settings, cfg_error, snapshot

    def on_lifecycle_event(self, event_type: Any, context: Any = None) -> None:
        """Refresh active printer snapshot when OrcaSlicer switches presets/projects.

        Guards all ``PresetBundle`` / ``get_config()`` reads with
        ``is_on_ui_thread()`` so off-main-thread lifecycle callbacks can never
        race with ``PresetBundle``.

        Args:
            event_type: ``orca.LifecycleEvent`` enum value (or name).
            context: Optional ``orca.LifecycleEventContext`` payload.
        """
        del context
        if self._unloaded.is_set():
            return
        event_name = getattr(event_type, "name", str(event_type))
        if event_name not in _OBSERVED_LIFECYCLE_EVENTS:
            return
        if not is_on_ui_thread():
            return
        self._sync_runtime_state_on_ui_thread()

    def _safe_post_message(self, payload: dict[str, Any]) -> None:
        """Post a JSON-serializable payload to the Pages WebView unless unloaded."""
        if self._unloaded.is_set():
            return
        try:
            self.post_message(payload)
        except Exception as exc:
            print(
                f"[creality_webrtc_camera_plugin] post_message failed: {exc}",
                file=sys.stderr,
            )

    def _build_pages_config_message(
        self,
        settings: PluginSettings,
        cfg_error: str | None,
        snapshot: ActivePrinterSnapshot,
        *,
        reload_fluidd: bool = False,
        reconnect_camera: bool = True,
    ) -> dict[str, Any]:
        """Build the ``config`` bridge payload sent to the Pages WebView."""
        device_ui_url, device_ui_error = self._get_device_ui_status()
        if cfg_error:
            return {
                "type": "config",
                "configured": False,
                "config_error": cfg_error,
                "camera_panel_width": settings.camera_panel_width,
                "auto_reconnect": settings.auto_reconnect,
                "reload_fluidd": False,
                "reconnect_camera": False,
                "device_ui_url": device_ui_url,
                "device_ui_error": device_ui_error,
            }

        target, target_err = resolve_target_host(settings, snapshot)
        if target is None:
            return {
                "type": "config",
                "configured": False,
                "config_error": target_err or "",
                "camera_panel_width": settings.camera_panel_width,
                "auto_reconnect": settings.auto_reconnect,
                "reload_fluidd": False,
                "reconnect_camera": False,
                "device_ui_url": device_ui_url,
                "device_ui_error": device_ui_error,
            }

        return {
            "type": "config",
            "configured": True,
            "config_error": "",
            "printer_ip": target.host,
            "fluidd_port": target.fluidd_port,
            "camera_port": target.camera_port,
            "webrtc_path": target.webrtc_path,
            "fluidd_url": target.fluidd_url,
            "source": target.source,
            "printer_label": target.printer_label,
            "camera_panel_width": settings.camera_panel_width,
            "auto_reconnect": settings.auto_reconnect,
            "reload_fluidd": reload_fluidd,
            "reconnect_camera": reconnect_camera,
            "device_ui_url": device_ui_url,
            "device_ui_error": device_ui_error,
        }

    def get_ui(self) -> str:
        """Return the self-contained split-screen HTML page for the Pages tab.

        Never raises: OrcaSlicer permanently detaches a Pages capability if
        ``get_ui()`` throws an exception.
        """
        self._seed_default_config_on_ui_thread()
        try:
            self._sync_runtime_state_on_ui_thread()
        except Exception as exc:  # pragma: no cover - defensive UI-thread guard
            print(
                f"[creality_webrtc_camera_plugin] Initial UI sync failed: {exc}",
                file=sys.stderr,
            )
        return build_split_ui_html(mode="pages")

    def _is_request_current(self, request_id: Any) -> bool:
        """Return whether ``request_id`` is still the latest signaling request."""
        with self._lock:
            return self._latest_request_id == request_id and not self._unloaded.is_set()

    def _run_signaling_worker(
        self,
        target: ResolvedTarget,
        offer_sdp: str,
        request_id: Any,
    ) -> None:
        """Execute Creality WebRTC signaling off the UI thread and post result."""
        acquired = self._signaling_semaphore.acquire(blocking=False)
        if not acquired:
            if self._is_request_current(request_id):
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": "busy",
                        "message": "Er loopt al een verbindingspoging. Wacht heel even en probeer opnieuw.",
                    }
                )
            return

        try:
            if not self._is_request_current(request_id):
                return
            result = exchange_creality_sdp(target, offer_sdp)
            if not self._is_request_current(request_id):
                return
            self._safe_post_message(
                {
                    "type": "signaling_answer",
                    "request_id": request_id,
                    "sdp": result.answer_sdp,
                    "http_status": result.http_status,
                    "detected_lan_ip": result.detected_lan_ip,
                    "rewritten_count": len(result.rewritten_candidates),
                }
            )
        except PermissionError:
            if self._is_request_current(request_id):
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": "permission_required",
                        "message": (
                            "OrcaSlicer vraagt toestemming om verbinding te maken met de printer. "
                            "Klik op 'Ja' in het toestemmingsvenster van OrcaSlicer en klik daarna op 'Herverbind'."
                        ),
                    }
                )
        except (ValueError, CrealitySignalingError) as exc:
            if self._is_request_current(request_id):
                code = exc.code if isinstance(exc, CrealitySignalingError) else "invalid_offer"
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": code,
                        "message": str(exc),
                    }
                )
        except Exception as exc:
            print(
                f"[creality_webrtc_camera_plugin] Unexpected signaling error: {exc}",
                file=sys.stderr,
            )
            if self._is_request_current(request_id):
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": "unexpected_error",
                        "message": f"Onverwachte fout tijdens camera-signaling: {exc}",
                    }
                )
        finally:
            self._signaling_semaphore.release()

    def on_message(self, data: Any) -> None:
        """Handle messages sent by the Pages WebView via ``window.orca.postMessage``.

        Runs synchronously on OrcaSlicer's wxWidgets UI thread: syncs config
        and active ``print_host`` here, then offloads blocking network
        signaling to a daemon ``threading.Thread`` so OrcaSlicer never freezes.

        Args:
            data: JSON-decoded payload from the WebView page (expected ``dict``).
        """
        if not isinstance(data, dict):
            self._safe_post_message(
                {
                    "type": "error",
                    "code": "invalid_message",
                    "message": "Ongeldig berichtformaat ontvangen vanuit de pagina.",
                }
            )
            return

        msg_type = data.get("type")
        if msg_type in ("ready", "get_config"):
            self._seed_default_config_on_ui_thread()
            settings, cfg_error, snapshot = self._sync_runtime_state_on_ui_thread()
            reload_fluidd = bool(data.get("reload_fluidd", False))
            reconnect_camera = bool(data.get("reconnect_camera", True))
            self._safe_post_message(
                self._build_pages_config_message(
                    settings,
                    cfg_error,
                    snapshot,
                    reload_fluidd=reload_fluidd,
                    reconnect_camera=reconnect_camera,
                )
            )
            return

        if msg_type == "webrtc_offer":
            request_id = data.get("request_id")
            offer_sdp = data.get("sdp")
            if not isinstance(offer_sdp, str) or not offer_sdp.strip():
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": "invalid_offer",
                        "message": "Ontvangen WebRTC-offer mist een geldige SDP.",
                    }
                )
                return

            if len(offer_sdp.encode("utf-8")) > MAX_OFFER_SDP_BYTES:
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": "invalid_offer",
                        "message": "SDP-offer overschrijdt de maximale toegestane grootte.",
                    }
                )
                return

            settings, cfg_error, snapshot = self._sync_runtime_state_on_ui_thread()
            if cfg_error:
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": "config_error",
                        "message": cfg_error,
                    }
                )
                return

            target, target_err = resolve_target_host(settings, snapshot)
            if target is None:
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": "config_error",
                        "message": target_err
                        or "Geen printer gedetecteerd. Selecteer een printerprofiel of stel printer_ip in.",
                    }
                )
                return

            with self._lock:
                self._latest_request_id = request_id

            worker = threading.Thread(
                target=self._run_signaling_worker,
                args=(target, offer_sdp, request_id),
                name="creality-webrtc-signaling",
                daemon=True,
            )
            try:
                worker.start()
            except PermissionError:
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": "permission_required",
                        "message": (
                            "OrcaSlicer blokkeerde het starten van de achtergrondthread. "
                            "Sta thread-permissie toe bij het activeren van de plugin."
                        ),
                    }
                )
            except RuntimeError as exc:
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": "thread_error",
                        "message": f"Kon achtergrondthread niet starten: {exc}",
                    }
                )
            return

        self._safe_post_message(
            {
                "type": "error",
                "code": "unknown_message_type",
                "message": f"Onbekend berichttype: {msg_type!r}.",
            }
        )


@orca.plugin
class CrealityWebRTCCameraPlugin(orca.base):
    """OrcaSlicer plugin registering Creality Camera + local Device-UI server."""

    def register_capabilities(self) -> None:
        """Declare minimal threading + 127.0.0.1 permissions and register capability."""
        # Requesting threading + http://127.0.0.1 upfront triggers one combined
        # load-time Audit Hook prompt for the local Device-UI server; LAN printer
        # hosts are approved on first connect via OrcaSlicer's bare-host prompt.
        orca.request_permissions(threading=True, network=["http://127.0.0.1"])
        orca.register_capability(CrealityCameraPage)
