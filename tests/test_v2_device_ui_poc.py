#!/usr/bin/env python3
"""Round 1 Proof-of-Concept for v2.0.0 auto-host parsing and 127.0.0.1 Device-UI.

Verifies in isolation (before touching the main plugin):
1. Strict normalization/sanitization of OrcaSlicer ``print_host`` notations
   (``192.168.1.50``, ``192.168.1.50:4408``, ``http://192.168.1.50:4408/``,
   ``creality-hi.local:4408``, ``k2plus.local``) and priority over manual
   Config overrides and ``?host=`` multi-printer query parameters.
2. Safe IPv4 resolution + route-based LAN-IP detection for ``.local`` printer
   hostnames used in WebRTC SDP mDNS candidate rewriting.
3. Hardened ``127.0.0.1``-only Device-UI HTTP server (DNS-rebinding ``Host``
   check, same-origin ``Origin`` + per-session CSRF token check, SSRF guard on
   ``?host=``, Windows ``SO_REUSEADDR`` disabled, ``server_bind`` skipping
   ``socket.getfqdn``, and zero HTTP header logging for ``SendAPIKey`` safety).

Example:
    python tests/test_v2_device_ui_poc.py --ip 192.168.1.50 --port 18408
"""

from __future__ import annotations

import argparse
import base64
import binascii
from dataclasses import dataclass
import html
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import socket
import sys
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

LOGGER = logging.getLogger("creality_v2_poc")

DEFAULT_FLUIDD_PORT: int = 4408
DEFAULT_CAMERA_PORT: int = 8000
DEFAULT_WEBRTC_PATH: str = "/call/webrtc_local"
DEFAULT_DEVICE_UI_PORT: int = 18408
DEFAULT_TIMEOUT_SECONDS: float = 5.0

MIN_DEVICE_UI_PORT: int = 1024
MAX_DEVICE_UI_PORT: int = 65535
MAX_REQUEST_BYTES: int = 262_144
MAX_RESPONSE_BYTES: int = 1_048_576
MAX_CONCURRENT_OFFERS: int = 4
MIN_UPSTREAM_TIMEOUT_SECONDS: float = 0.5
MAX_UPSTREAM_TIMEOUT_SECONDS: float = 30.0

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
_HEX_LABEL_RE = re.compile(r"^0x[0-9a-f]+$", re.IGNORECASE)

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
_BASE64_LINEBREAK_RE = re.compile(rb"[\r\n]+")
_PRIVATE_IPV4_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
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
        """Initialize signaling error with machine code and HTTP status."""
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
class ResolvedTarget:
    """Fully validated printer target resolved for Fluidd and WebRTC camera."""

    host: str
    fluidd_port: int
    camera_port: int
    webrtc_path: str
    source: str
    printer_label: str = ""
    enforce_private_lan_peer: bool = False

    @property
    def fluidd_url(self) -> str:
        """Return the validated Fluidd HTTP URL."""
        return f"http://{self.host}:{self.fluidd_port}/"


def validate_port(raw_port: Any, *, min_port: int = 1, max_port: int = 65535) -> int:
    """Validate an integer TCP/UDP port within ``min_port..max_port``.

    Args:
        raw_port: Candidate port value.
        min_port: Minimum permitted port number.
        max_port: Maximum permitted port number.

    Returns:
        Validated port integer.

    Raises:
        ValueError: If ``raw_port`` is bool, non-int, or out of range.
    """
    if (
        isinstance(raw_port, bool)
        or not isinstance(raw_port, int)
        or not (min_port <= raw_port <= max_port)
    ):
        raise ValueError(f"Port must be an integer in {min_port}..{max_port}.")
    return raw_port


def validate_webrtc_path(raw_path: Any) -> str:
    """Validate a configurable WebRTC signaling HTTP path.

    Args:
        raw_path: Path string (default ``/call/webrtc_local``).

    Returns:
        Validated path starting with ``/`` and containing no traversal/control chars.

    Raises:
        ValueError: If invalid.
    """
    if not isinstance(raw_path, str):
        raise ValueError("webrtc_path must be a string.")
    cleaned = raw_path.strip()
    if not _WEBRTC_PATH_RE.fullmatch(cleaned) or ".." in cleaned or "//" in cleaned:
        raise ValueError(
            "webrtc_path must start with '/' and contain only safe URL path characters."
        )
    return cleaned


def validate_bare_host(raw_host: str) -> str:
    """Validate a bare IPv4 literal or RFC 1123 hostname (including ``*.local``).

    Rejects ``0.0.0.0``, multicast/reserved IPv4, and malformed IPv4 typos
    whose final label is all-numeric (RFC 3696 §2).

    Args:
        raw_host: Bare hostname or IPv4 string without scheme or port.

    Returns:
        Normalized host string.

    Raises:
        ValueError: If invalid or unusable.
    """
    cleaned = raw_host.strip()
    if not cleaned or len(cleaned) > 253:
        raise ValueError("Printer host must be 1..253 characters.")

    try:
        ip_obj = ipaddress.IPv4Address(cleaned)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_reserved:
            raise ValueError(f"Unusable IPv4 address: {cleaned!r}.")
        return cleaned

    # Reject non-canonical inet_aton IPv4 forms (e.g. 0x7f000001, 127.1, 0177.0.0.1)
    # that browsers or OS resolvers may silently interpret as loopback/metadata IPs.
    try:
        socket.inet_aton(cleaned)
    except OSError:
        pass
    else:
        raise ValueError(f"Non-canonical IPv4 address is not allowed: {cleaned!r}.")

    last_label = cleaned.rsplit(".", 1)[-1]
    if (
        not _HOSTNAME_RE.fullmatch(cleaned)
        or last_label.isdigit()
        or _HEX_LABEL_RE.fullmatch(last_label)
    ):
        raise ValueError(f"Invalid printer host or IPv4 address: {cleaned!r}.")
    return cleaned


def parse_printer_host(raw_value: Any) -> ParsedHost:
    """Parse and sanitize any common OrcaSlicer ``print_host`` notation.

    Accepts:
    - ``192.168.1.50``
    - ``192.168.1.50:4408``
    - ``http://192.168.1.50:4408/`` or ``https://192.168.1.50:4408``
    - ``creality-hi.local:4408`` or ``k2plus.local``

    Rejects unsafe schemes (``javascript:``, ``file:``), credentials (``@``),
    non-root paths, query/fragment components, whitespace, quotes, and HTML.

    Args:
        raw_value: Raw ``print_host``, Config override, or ``?host=`` value.

    Returns:
        ``ParsedHost(host, embedded_port)``.

    Raises:
        ValueError: If empty, malformed, or containing unsafe characters.
    """
    if not isinstance(raw_value, str):
        raise ValueError("Printer host must be a string.")
    cleaned = raw_value.strip()
    if not cleaned or len(cleaned) > 300:
        raise ValueError("Printer host is empty or too long.")
    if any(ch.isspace() or ord(ch) < 32 or ch in "\"'<>\\`" for ch in cleaned):
        raise ValueError("Printer host contains forbidden whitespace or HTML characters.")

    if "://" in cleaned:
        scheme_prefix = cleaned.split("://", 1)[0].lower()
        if scheme_prefix not in ("http", "https"):
            raise ValueError(f"Unsupported URL scheme {scheme_prefix!r}; expected http or https.")
        parse_target = cleaned
    else:
        # Reject scheme-like prefixes without '://' such as 'javascript:alert(1)'.
        if ":" in cleaned:
            left, right = cleaned.split(":", 1)
            if not right.rstrip("/").isdigit():
                raise ValueError(f"Invalid host/port format: {cleaned!r}.")
        parse_target = f"http://{cleaned}"

    parts = urlsplit(parse_target)
    if parts.username is not None or parts.password is not None:
        raise ValueError("Printer host must not contain embedded credentials.")
    if parts.query or parts.fragment:
        raise ValueError("Printer host must not contain query strings or fragments.")
    if parts.path not in ("", "/"):
        raise ValueError("Printer host must not contain a URL path.")
    if not parts.hostname:
        raise ValueError("Printer host is missing a valid hostname or IP.")

    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in printer host: {exc}") from exc

    if port is not None:
        validate_port(port, min_port=1, max_port=65535)

    host = validate_bare_host(parts.hostname)
    return ParsedHost(host=host, embedded_port=port)


def is_ssrf_safe_query_host(
    host: str, *, allowed_exact_hosts: set[str] | None = None
) -> bool:
    """Check whether a ``?host=`` query parameter targets a safe LAN printer.

    Prevents a malicious local/web link from using ``127.0.0.1:<port>/?host=...``
    to probe public internet endpoints, cloud metadata IPs (``169.254.169.254``),
    or unrelated localhost services. Allows:
    - Exact match to already-configured ``printer_ip`` or active ``print_host``
    - RFC 1918 private LAN IPv4 addresses (``10/8``, ``172.16/12``, ``192.168/16``)
    - ``*.local`` mDNS hostnames (e.g. ``creality-hi.local``)
    - Single-label LAN hostnames (no dots, e.g. ``k2pro``)

    Args:
        host: Validated bare host string.
        allowed_exact_hosts: Optional lowercased set of configured/active hosts.

    Returns:
        ``True`` if safe for ``?host=``, else ``False``.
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

    # Single-label local hostname (e.g. "k2pro"), never multi-label public DNS.
    return "." not in host and bool(_HOSTNAME_RE.fullmatch(host))


def resolve_target_host(
    *,
    query_host: str | None = None,
    config_printer_ip: str = "",
    active_snapshot: ActivePrinterSnapshot | None = None,
    default_fluidd_port: int = DEFAULT_FLUIDD_PORT,
    camera_port: int = DEFAULT_CAMERA_PORT,
    webrtc_path: str = DEFAULT_WEBRTC_PATH,
) -> tuple[ResolvedTarget | None, str | None]:
    """Resolve the active printer target using the v2.0.0 priority chain.

    Priority:
    1. Explicit ``?host=`` query parameter (validated + SSRF-checked)
    2. Manual ``printer_ip`` override in plugin Config
    3. Auto-detected ``print_host`` from OrcaSlicer's active printer preset

    Args:
        query_host: Optional raw ``?host=`` parameter from Device-UI URL.
        config_printer_ip: Optional manual override from plugin Config.
        active_snapshot: Thread-safe snapshot of OrcaSlicer's active printer.
        default_fluidd_port: Fallback Fluidd port when host omits ``:port``.
        camera_port: WebRTC signaling port (default 8000).
        webrtc_path: WebRTC signaling HTTP path.

    Returns:
        Tuple of ``(ResolvedTarget, error_message)``. Both ``None`` when no
        printer host is configured or detected yet.
    """
    fluidd_default = validate_port(default_fluidd_port)
    cam_port = validate_port(camera_port)
    sig_path = validate_webrtc_path(webrtc_path)
    label = active_snapshot.printer_label if active_snapshot else ""

    allowed_exact: set[str] = set()
    for raw_known in (
        config_printer_ip,
        active_snapshot.raw_print_host if active_snapshot else "",
    ):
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
        allowed_exact_lower = {h.lower() for h in allowed_exact}
        return (
            ResolvedTarget(
                host=parsed.host,
                fluidd_port=parsed.embedded_port or fluidd_default,
                camera_port=cam_port,
                webrtc_path=sig_path,
                source="query",
                printer_label=label,
                enforce_private_lan_peer=parsed.host.lower() not in allowed_exact_lower,
            ),
            None,
        )

    if config_printer_ip and config_printer_ip.strip():
        try:
            parsed = parse_printer_host(config_printer_ip)
        except ValueError as exc:
            return None, f"Ongeldig printer_ip in Config: {exc}"
        return (
            ResolvedTarget(
                host=parsed.host,
                fluidd_port=parsed.embedded_port or fluidd_default,
                camera_port=cam_port,
                webrtc_path=sig_path,
                source="config",
                printer_label=label,
            ),
            None,
        )

    raw_auto = active_snapshot.raw_print_host if active_snapshot else ""
    if raw_auto and raw_auto.strip():
        try:
            parsed = parse_printer_host(raw_auto)
        except ValueError as exc:
            return None, f"Actieve OrcaSlicer print_host is ongeldig: {exc}"
        return (
            ResolvedTarget(
                host=parsed.host,
                fluidd_port=parsed.embedded_port or fluidd_default,
                camera_port=cam_port,
                webrtc_path=sig_path,
                source="auto",
                printer_label=label,
            ),
            None,
        )

    return None, None


def is_usable_lan_ip(candidate_ip: str, target_ipv4: str = "") -> bool:
    """Check whether a local IPv4 address is safe for SDP candidate rewriting."""
    try:
        ip_obj = ipaddress.IPv4Address(candidate_ip)
    except ValueError:
        return False
    if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_reserved:
        return False

    target_ip: ipaddress.IPv4Address | None = None
    try:
        target_ip = ipaddress.IPv4Address(target_ipv4.strip())
    except ValueError:
        target_ip = None

    if ip_obj.is_loopback and not (target_ip is not None and target_ip.is_loopback):
        return False
    if ip_obj.is_link_local and not (target_ip is not None and target_ip.is_link_local):
        return False
    return True


def resolve_ipv4_for_route(host: str, port: int = DEFAULT_CAMERA_PORT) -> str:
    """Resolve a printer IPv4 literal or ``.local``/LAN hostname to IPv4.

    Args:
        host: Validated bare IPv4 or hostname.
        port: Target port for ``getaddrinfo``.

    Returns:
        Resolved IPv4 string.

    Raises:
        HostResolutionError: If mDNS/DNS resolution returns no IPv4 address.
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
            "Controleer of de printer aan staat of gebruik het vaste LAN-IPv4-adres."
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
    """Detect the local LAN IPv4 routed to ``host`` (supporting ``.local`` hosts).

    Resolves hostnames to IPv4 first, then runs a packet-less UDP ``connect()``
    to query the OS routing table. Note: inside the OrcaSlicer plugin this is
    strictly a post-``conn.connect()`` fallback so ``http.client.connect``
    always fires first for the Audit Hook.

    Args:
        host: Validated printer IPv4 or hostname.
        port: Target signaling port.

    Returns:
        Usable local IPv4 address, or ``None`` if unavailable.

    Raises:
        HostResolutionError: Propagated when a hostname cannot resolve at all.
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
    """Rewrite ``.local`` mDNS hostnames ONLY in RFC 5245/8839 ``a=candidate:`` index 4."""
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
            if (
                len(fields) >= 8
                and fields[6].lower() == "typ"
                and _MDNS_LOCAL_RE.fullmatch(fields[4])
            ):
                old_host = fields[4]
                fields[4] = lan_ip
                body = "a=candidate:" + " ".join(fields)
                rewrites.append(f"{old_host} -> {lan_ip}")
        rewritten_lines.append(body + ending)
    return "".join(rewritten_lines), rewrites


def exchange_creality_sdp(
    target: ResolvedTarget,
    offer_sdp: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Perform Creality WebRTC signaling (``POST <webrtc_path>``, ``plain/text``)."""
    if not isinstance(offer_sdp, str) or not offer_sdp.strip():
        raise ValueError("Offer SDP must be a non-empty string.")
    if len(offer_sdp.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise ValueError("Offer SDP exceeds maximum allowed size.")

    conn = http.client.HTTPConnection(target.host, target.camera_port, timeout=timeout)
    try:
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

        # Post-connect SSRF guard for query-supplied hostnames: ensure the resolved
        # peer IP is an RFC 1918 private IPv4 address before sending any HTTP data.
        if target.enforce_private_lan_peer:
            is_private_peer = False
            if peer_ip:
                try:
                    peer_obj = ipaddress.ip_address(peer_ip)
                    is_private_peer = isinstance(peer_obj, ipaddress.IPv4Address) and any(
                        peer_obj in net for net in _PRIVATE_IPV4_NETS
                    )
                except ValueError:
                    is_private_peer = False
            if not is_private_peer:
                raise CrealitySignalingError(
                    f"Target {target.host!r} resolved buiten het RFC 1918 LAN ({peer_ip!r}).",
                    code="ssrf_blocked",
                    status_code=403,
                )

        if local_ip is None:
            try:
                local_ip = detect_lan_ip_for_host(target.host, target.camera_port)
            except HostResolutionError:
                local_ip = None

        rewritten_sdp, rewrites = rewrite_mdns_candidates(offer_sdp, local_ip)
        encoded = base64.b64encode(
            json.dumps(
                {"type": "offer", "sdp": rewritten_sdp},
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        )
        conn.request(
            "POST",
            target.webrtc_path,
            body=encoded,
            headers={
                "Content-Type": "plain/text",
                "Content-Length": str(len(encoded)),
            },
        )
        resp = conn.getresponse()
        status = resp.status
        reason = resp.reason
        raw_body = resp.read(MAX_RESPONSE_BYTES + 1)
    except PermissionError:
        raise
    except socket.gaierror as exc:
        raise CrealitySignalingError(
            f"Kan printer-hostnaam {target.host!r} niet resolven via mDNS/DNS ({exc}).",
            code="dns_error",
            status_code=502,
        ) from exc
    except TimeoutError as exc:
        raise CrealitySignalingError(
            f"Time-out na {timeout:.1f}s bij verbinden met {target.host}:{target.camera_port}.",
            code="timeout",
            status_code=504,
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise CrealitySignalingError(
            f"Kan printer niet bereiken op {target.host}:{target.camera_port}: {exc}",
            code="unreachable",
            status_code=502,
        ) from exc
    finally:
        conn.close()

    if len(raw_body) > MAX_RESPONSE_BYTES:
        raise CrealitySignalingError("Signaling response exceeded size cap.", code="invalid_response")
    if status < 200 or status >= 300:
        raise CrealitySignalingError(
            f"Printer returned HTTP {status} {reason}.",
            code="http_error",
            status_code=502,
        )

    stripped = raw_body.strip()
    if not stripped:
        raise CrealitySignalingError(
            "Leeg antwoord van printer; mogelijk is de camerastream bezet.",
            code="busy",
            status_code=502,
        )
    try:
        decoded = base64.b64decode(_BASE64_LINEBREAK_RE.sub(b"", stripped), validate=True)
        payload: Any = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CrealitySignalingError(
            f"Ongeldig Base64/JSON camera-antwoord: {exc}",
            code="invalid_response",
            status_code=502,
        ) from exc

    sdp = payload.get("sdp") if isinstance(payload, dict) else None
    if not isinstance(sdp, str) or not sdp.strip().startswith("v=0"):
        raise CrealitySignalingError(
            "Geen geldige SDP ontvangen; camera mogelijk bezet door Creality Print/Cloud.",
            code="busy",
            status_code=502,
        )

    return {
        "sdp": sdp,
        "http_status": status,
        "detected_lan_ip": local_ip,
        "rewritten_candidates": rewrites,
    }


def _safe_js_json(value: Any) -> str:
    """Serialize ``value`` safely for embedding inside an HTML ``<script>`` tag."""
    return (
        json.dumps(value, ensure_ascii=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def build_device_ui_poc_html(
    session_token: str,
    target: ResolvedTarget | None,
    error_message: str | None,
) -> str:
    """Render a minimal Device-UI PoC page embedding Fluidd + WebRTC camera."""
    safe_token = _safe_js_json(session_token)
    safe_has_target = _safe_js_json(target is not None)
    safe_fluidd = html.escape(target.fluidd_url if target else "about:blank", quote=True)
    safe_title = html.escape(
        f"{target.host}:{target.fluidd_port}" if target else (error_message or "Unconfigured"),
        quote=True,
    )
    return f"""<!DOCTYPE html>
<html lang="nl">
<head>
  <meta charset="utf-8" />
  <title>Creality Device UI PoC ({safe_title})</title>
  <style>
    html, body {{ margin: 0; height: 100%; background: #14161a; color: #e6e9ef; font-family: system-ui, sans-serif; }}
    .wrap {{ display: flex; height: 100%; }}
    iframe {{ flex: 1; border: 0; height: 100%; }}
    .cam {{ width: 42%; display: flex; flex-direction: column; background: #000; border-left: 1px solid #2b303b; }}
    .bar {{ padding: 6px 10px; background: #1b1e24; font-size: 12px; display: flex; gap: 8px; align-items: center; }}
    video {{ flex: 1; width: 100%; object-fit: contain; background: #000; }}
  </style>
</head>
<body>
  <div class="wrap">
    <iframe id="fluidd" src="{safe_fluidd}" title="Fluidd"></iframe>
    <div class="cam">
      <div class="bar">
        <span id="status">{safe_title}</span>
        <button id="btn-reconnect" type="button">Herverbind</button>
      </div>
      <video id="video" autoplay playsinline muted controls></video>
    </div>
  </div>
  <script>
    const SESSION_TOKEN = {safe_token};
    const HAS_TARGET = {safe_has_target};
    const statusEl = document.getElementById("status");
    const videoEl = document.getElementById("video");
    let activePc = null;
    let connectGen = 0;
    let iceTimerId = null;
    let activeAbort = null;
    let permissionPaused = false;

    function cleanup() {{
      connectGen += 1;
      if (iceTimerId !== null) {{ clearTimeout(iceTimerId); iceTimerId = null; }}
      if (activeAbort) {{ try {{ activeAbort.abort(); }} catch (_) {{}} activeAbort = null; }}
      if (activePc) {{ try {{ activePc.close(); }} catch (_) {{}} activePc = null; }}
      if (videoEl.srcObject) {{
        for (const t of videoEl.srcObject.getTracks()) {{ try {{ t.stop(); }} catch (_) {{}} }}
        videoEl.srcObject = null;
      }}
    }}

    async function connect() {{
      if (!HAS_TARGET) return;
      permissionPaused = false;
      cleanup();
      const gen = connectGen;
      const pc = new RTCPeerConnection({{ iceServers: [] }});
      activePc = pc;
      pc.ontrack = (ev) => {{
        if (gen !== connectGen || activePc !== pc) return;
        videoEl.srcObject = ev.streams && ev.streams[0] ? ev.streams[0] : new MediaStream([ev.track]);
        videoEl.play().catch(() => {{}});
        statusEl.textContent = "Live";
      }};
      try {{
        pc.addTransceiver("video", {{ direction: "recvonly" }});
        await pc.setLocalDescription(await pc.createOffer());
        if (gen !== connectGen || activePc !== pc) return;
        await new Promise((resolve) => {{
          if (pc.iceGatheringState === "complete") return resolve();
          const finish = () => {{
            if (iceTimerId !== null) {{ clearTimeout(iceTimerId); iceTimerId = null; }}
            resolve();
          }};
          iceTimerId = setTimeout(finish, 3000);
          pc.addEventListener("icegatheringstatechange", () => {{
            if (pc.iceGatheringState === "complete") finish();
          }});
        }});
        if (gen !== connectGen || activePc !== pc) return;
        const ctrl = new AbortController();
        activeAbort = ctrl;
        // Plain object headers required for OrcaSlicer PrinterWebView::SendAPIKey() compatibility.
        const resp = await fetch("/api/offer" + window.location.search, {{
          method: "POST",
          headers: {{
            "Content-Type": "application/json",
            "X-Session-Token": SESSION_TOKEN
          }},
          body: JSON.stringify({{ sdp: pc.localDescription.sdp }}),
          signal: ctrl.signal
        }});
        if (gen !== connectGen || activePc !== pc) return;
        const data = await resp.json().catch(() => ({{}}));
        if (gen !== connectGen || activePc !== pc) return;
        if (resp.status === 403 && data.code === "permission_required") {{
          permissionPaused = true;
          statusEl.textContent = data.error || "Klik op Ja in OrcaSlicer en daarna op Herverbind.";
          cleanup();
          return;
        }}
        if (!resp.ok || !data.ok) throw new Error(data.error || ("HTTP " + resp.status));
        await pc.setRemoteDescription({{ type: "answer", sdp: data.sdp }});
      }} catch (err) {{
        if (gen !== connectGen || activePc !== pc) return;
        statusEl.textContent = "Fout: " + (err && err.message ? err.message : String(err));
        cleanup();
      }}
    }}

    document.getElementById("btn-reconnect").addEventListener("click", connect);
    document.addEventListener("visibilitychange", () => {{
      if (document.hidden) {{
        cleanup();
      }} else if (HAS_TARGET && !permissionPaused) {{
        connect();
      }}
    }});
    window.addEventListener("beforeunload", cleanup);
    window.addEventListener("pagehide", cleanup);
    if (HAS_TARGET) connect();
  </script>
</body>
</html>
"""


class DeviceUIHTTPServer(ThreadingHTTPServer):
    """Hardened ``127.0.0.1``-only local HTTP server for OrcaSlicer's Device tab."""

    daemon_threads = True
    # On Windows, SO_REUSEADDR permits another local process to hijack the same
    # (127.0.0.1, port) tuple; disable it on win32 so bind conflicts fail fast.
    allow_reuse_address = sys.platform != "win32"

    def __init__(
        self,
        port: int,
        *,
        config_printer_ip: str = "",
        active_snapshot: ActivePrinterSnapshot | None = None,
        fluidd_port: int = DEFAULT_FLUIDD_PORT,
        camera_port: int = DEFAULT_CAMERA_PORT,
        webrtc_path: str = DEFAULT_WEBRTC_PATH,
        upstream_timeout: float = DEFAULT_TIMEOUT_SECONDS,
        bind_host: str = "127.0.0.1",
    ) -> None:
        """Initialize the local Device-UI server bound strictly to ``127.0.0.1``.

        Args:
            port: Local TCP port (``0`` for ephemeral in tests, or ``1024..65535``).
            config_printer_ip: Optional manual override host.
            active_snapshot: Initial thread-safe active printer snapshot.
            fluidd_port: Default Fluidd port.
            camera_port: Default Creality WebRTC port.
            webrtc_path: WebRTC signaling path.
            upstream_timeout: Printer HTTP timeout in seconds.
            bind_host: Must be literally ``"127.0.0.1"`` (any other value raises).

        Raises:
            ValueError: If ``bind_host != "127.0.0.1"`` or ports/path are invalid.
        """
        if bind_host != "127.0.0.1":
            raise ValueError(
                f"DeviceUIHTTPServer must bind strictly to '127.0.0.1', got {bind_host!r}."
            )
        if port != 0:
            validate_port(port, min_port=MIN_DEVICE_UI_PORT, max_port=MAX_DEVICE_UI_PORT)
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
            raise ValueError(
                f"upstream_timeout must be finite in "
                f"{MIN_UPSTREAM_TIMEOUT_SECONDS}..{MAX_UPSTREAM_TIMEOUT_SECONDS}."
            )
        self._state_lock = threading.Lock()
        self._offer_semaphore = threading.BoundedSemaphore(value=MAX_CONCURRENT_OFFERS)
        self._thread: threading.Thread | None = None
        self.config_printer_ip = config_printer_ip
        self.active_snapshot = active_snapshot or ActivePrinterSnapshot()
        self.default_fluidd_port = validate_port(fluidd_port)
        self.camera_port = validate_port(camera_port)
        self.webrtc_path = validate_webrtc_path(webrtc_path)
        self.upstream_timeout = float(upstream_timeout)
        self.session_token = secrets.token_urlsafe(24)
        super().__init__(("127.0.0.1", port), DeviceUIRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Silently ignore expected browser reload/abort disconnects."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)

    def stop(self, timeout: float = 3.0) -> None:
        """Shut down the HTTP server, close the socket, and join its thread."""
        self.shutdown()
        self.server_close()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def server_bind(self) -> None:
        """Bind socket without calling ``socket.getfqdn()``.

        Skipping stdlib ``HTTPServer.server_bind()``'s reverse DNS lookup avoids
        triggering CPython's audited ``socket.gethostbyaddr`` event and removes
        unnecessary startup latency on Windows.
        """
        # Bypass HTTPServer.server_bind (which calls socket.getfqdn), calling
        # TCPServer.server_bind directly.
        super(HTTPServer, self).server_bind()
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def update_active_snapshot(self, snapshot: ActivePrinterSnapshot) -> None:
        """Thread-safely replace the active OrcaSlicer printer snapshot."""
        with self._state_lock:
            self.active_snapshot = snapshot

    def resolve_for_query(
        self, query_host: str | None
    ) -> tuple[ResolvedTarget | None, str | None]:
        """Thread-safely resolve the target printer for an incoming HTTP request."""
        with self._state_lock:
            cfg_ip = self.config_printer_ip
            snap = self.active_snapshot
            f_port = self.default_fluidd_port
            c_port = self.camera_port
            w_path = self.webrtc_path
        return resolve_target_host(
            query_host=query_host,
            config_printer_ip=cfg_ip,
            active_snapshot=snap,
            default_fluidd_port=f_port,
            camera_port=c_port,
            webrtc_path=w_path,
        )


class DeviceUIRequestHandler(BaseHTTPRequestHandler):
    """Hardened HTTP request handler for ``127.0.0.1`` Device-UI requests."""

    server: DeviceUIHTTPServer

    def setup(self) -> None:
        """Apply a bounded socket timeout to prevent idle/slowloris thread pinning."""
        self.timeout = max(10.0, self.server.upstream_timeout + 5.0)
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress verbose default logging and never log request headers."""
        # Never log headers (e.g. X-API-Key injected by PrinterWebView::SendAPIKey).
        LOGGER.debug("DeviceUI %s - %s", self.address_string(), format % args)

    def _validate_host_header(self) -> str | None:
        """Validate a single ``Host`` header to prevent DNS rebinding attacks.

        Returns:
            Normalized lowercase ``host:port`` if valid, else ``None``.
        """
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
        """Write an HTTP response quietly ignoring browser reload/abort disconnects."""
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
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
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
        """Serve the Device-UI HTML page on ``/`` or target state on ``/api/state``."""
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
            target, err = self.server.resolve_for_query(query_host)
            if query_host and err:
                self._send_json(400, {"ok": False, "error": err})
                return
            page = build_device_ui_poc_html(self.server.session_token, target, err)
            self._send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return

        if route == "/api/state":
            target, err = self.server.resolve_for_query(query_host)
            if target is None:
                self._send_json(
                    400 if (query_host and err) else 200,
                    {"ok": False, "configured": False, "error": err or ""},
                )
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "configured": True,
                    "host": target.host,
                    "fluidd_port": target.fluidd_port,
                    "camera_port": target.camera_port,
                    "fluidd_url": target.fluidd_url,
                    "source": target.source,
                    "printer_label": target.printer_label,
                },
            )
            return

        self._send_json(404, {"ok": False, "error": "Not found."})

    def do_POST(self) -> None:
        """Handle same-origin CSRF-protected ``POST /api/offer`` signaling."""
        validated_host = self._validate_host_header()
        if validated_host is None:
            self._send_json(403, {"ok": False, "error": "Forbidden Host header."})
            return

        route = urlsplit(self.path).path
        if route != "/api/offer":
            self._send_json(404, {"ok": False, "error": "Not found."})
            return

        # Enforce same-origin Origin (supporting both 127.0.0.1 and localhost).
        if not self._validate_origin_header(validated_host):
            self._send_json(403, {"ok": False, "error": "Forbidden Origin header."})
            return
        if not self._validate_fetch_metadata():
            self._send_json(403, {"ok": False, "error": "Cross-site or framed request blocked."})
            return

        token = (self.headers.get("X-Session-Token") or "").strip()
        if not token or not secrets.compare_digest(token, self.server.session_token):
            self._send_json(403, {"ok": False, "error": "Invalid or missing session token."})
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
        if content_length <= 0 or content_length > MAX_REQUEST_BYTES:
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
        target, err = self.server.resolve_for_query(query_host)
        if target is None:
            self._send_json(
                400,
                {"ok": False, "code": "config_error", "error": err or "Printer host not configured."},
            )
            return

        if not self.server._offer_semaphore.acquire(blocking=False):
            self._send_json(
                429,
                {
                    "ok": False,
                    "code": "busy_local",
                    "error": "Te veel gelijktijdige cameraverbindingen; probeer opnieuw.",
                },
            )
            return
        try:
            res = exchange_creality_sdp(
                target, body_json["sdp"], timeout=self.server.upstream_timeout
            )
        except PermissionError:
            self._send_json(
                403,
                {
                    "ok": False,
                    "code": "permission_required",
                    "error": (
                        "OrcaSlicer vraagt toestemming voor verbinding met de printer. "
                        "Klik op 'Ja' in OrcaSlicer en daarna op 'Herverbind'."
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

        self._send_json(200, {"ok": True, **res})


def start_device_ui_server(
    port: int,
    **kwargs: Any,
) -> tuple[DeviceUIHTTPServer | None, str | None]:
    """Start ``DeviceUIHTTPServer`` on a daemon thread, handling port conflicts cleanly.

    Args:
        port: Local TCP port on ``127.0.0.1``.
        **kwargs: Forwarded to ``DeviceUIHTTPServer``.

    Returns:
        Tuple of ``(server, error_message)``.
    """
    try:
        server = DeviceUIHTTPServer(port, **kwargs)
    except OSError as exc:
        return (
            None,
            f"Kon lokale Device-UI server op 127.0.0.1:{port} niet starten ({exc}). "
            "Mogelijk is deze poort al in gebruik; kies een andere device_ui_port in Config.",
        )
    except ValueError as exc:
        return None, str(exc)

    thread = threading.Thread(
        target=server.serve_forever,
        name="creality-device-ui-server",
        daemon=True,
    )
    server._thread = thread
    thread.start()
    return server, None


def main(argv: list[str] | None = None) -> int:
    """Run the Round 1 Device-UI PoC server locally on ``127.0.0.1``."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = argparse.ArgumentParser(description="Round 1 Creality Device-UI PoC server.")
    parser.add_argument(
        "--ip",
        default=os.environ.get("K2_PRINTER_IP", ""),
        help="Optional default printer host (e.g. 192.168.1.50 or creality-hi.local:4408).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_DEVICE_UI_PORT,
        help=f"Local 127.0.0.1 port (default: {DEFAULT_DEVICE_UI_PORT}).",
    )
    args = parser.parse_args(argv)

    server, err = start_device_ui_server(
        args.port,
        active_snapshot=ActivePrinterSnapshot(raw_print_host=args.ip, printer_label="PoC Printer"),
    )
    if server is None:
        LOGGER.error("%s", err)
        return 2
    LOGGER.info("Device-UI PoC listening on http://127.0.0.1:%d/", server.server_port)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
