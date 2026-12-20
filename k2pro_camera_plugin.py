# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Creality K2 Pro Camera"
# description = "Adds a split-screen OrcaSlicer tab with Fluidd on the left and the live Creality K2 Pro WebRTC camera on the right, using only the Python standard library."
# author = "jordyke20"
# version = "1.0.0"
# ///
"""Single-file OrcaSlicer Pages plugin for Creality K2 Pro Camera + Fluidd.

Provides a native main-window tab in OrcaSlicer (``orca.pages``) combining
Fluidd (left pane) and the Creality K2 Pro's built-in local WebRTC camera
stream (right pane) without external helpers such as ``go2rtc`` and without
rooting the printer.

All WebRTC signaling runs exclusively through the OrcaSlicer JS-to-Python
bridge (``window.orca.postMessage`` -> background Python worker thread ->
``POST http://<printer_ip>:<camera_port>/call/webrtc_local``), avoiding
cross-origin browser requests to port 8000 and keeping the wxWidgets UI thread
responsive even when the printer is offline.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import http.client
import ipaddress
import json
import re
import socket
import sys
import threading
from typing import Any

import orca

PLUGIN_VERSION: str = "1.0.0"
CAPABILITY_NAME: str = "K2 Pro Camera"

DEFAULT_FLUIDD_PORT: int = 4408
DEFAULT_CAMERA_PORT: int = 8000
DEFAULT_CAMERA_PANEL_WIDTH: int = 42
DEFAULT_AUTO_RECONNECT: bool = True

MIN_PANEL_WIDTH: int = 20
MAX_PANEL_WIDTH: int = 80
SIGNALING_PATH: str = "/call/webrtc_local"
SIGNALING_TIMEOUT_SECONDS: float = 5.0
MAX_OFFER_SDP_BYTES: int = 262_144
MAX_RESPONSE_BYTES: int = 1_048_576
MAX_CONCURRENT_SIGNALING: int = 2

_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_MDNS_LOCAL_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.local$",
    re.IGNORECASE,
)
_BASE64_LINEBREAK_RE = re.compile(rb"[\r\n]+")


class CrealitySignalingError(RuntimeError):
    """Raised when Creality K2 Pro WebRTC signaling fails."""

    def __init__(self, message: str, *, code: str = "signaling_error") -> None:
        """Initialize a signaling error with a machine-readable error code.

        Args:
            message: Human-readable explanation suitable for the plugin UI.
            code: Machine-readable category (e.g. ``timeout``, ``busy``,
                ``permission_required``, ``unreachable``, ``http_error``).
        """
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PluginSettings:
    """Validated, immutable configuration snapshot safe to pass across threads."""

    printer_ip: str
    fluidd_port: int
    camera_port: int
    camera_panel_width: int
    auto_reconnect: bool

    @property
    def fluidd_url(self) -> str:
        """Return the validated HTTP URL for the Fluidd web interface."""
        return f"http://{self.printer_ip}:{self.fluidd_port}/"


@dataclass(frozen=True)
class SignalingResult:
    """Outcome of a single Creality K2 Pro SDP offer/answer exchange."""

    answer_sdp: str
    http_status: int
    detected_lan_ip: str | None
    rewritten_candidates: list[str]


def validate_host(raw_host: Any) -> str:
    """Validate a printer IPv4 address or RFC 1123 hostname.

    Strictly rejects schemes, paths, whitespace, HTML/quote characters,
    unspecified/multicast/reserved IPv4 addresses, and malformed IPv4 typos
    ending in an all-numeric label (per RFC 3696 §2) so the value is safe for
    both outbound HTTP connections and the Fluidd iframe URL.

    Args:
        raw_host: User-supplied printer IP or hostname value from config.

    Returns:
        Trimmed, validated host string.

    Raises:
        ValueError: If the host is missing or invalid.
    """
    if not isinstance(raw_host, str):
        raise ValueError("printer_ip moet een tekstwaarde zijn (bijv. '192.168.1.50').")
    cleaned = raw_host.strip()
    if not cleaned or len(cleaned) > 253:
        raise ValueError("printer_ip mag niet leeg zijn (max. 253 tekens).")

    try:
        ip_obj = ipaddress.IPv4Address(cleaned)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_reserved:
            raise ValueError(f"Ongeldig of onbruikbaar printer-IP: {cleaned!r}.")
        return cleaned

    if not _HOSTNAME_RE.fullmatch(cleaned) or cleaned.rsplit(".", 1)[-1].isdigit():
        raise ValueError(
            "Ongeldig printer_ip. Gebruik een geldig IPv4-adres (bijv. 192.168.1.50) "
            "of een geldige hostnaam zonder http://, spaties of poortnummer."
        )
    return cleaned


def validate_port(raw_port: Any, field_name: str) -> int:
    """Validate a TCP/UDP port integer in the range 1..65535.

    Args:
        raw_port: Raw port value from JSON configuration.
        field_name: Configuration key name for clear error reporting.

    Returns:
        Validated port integer.

    Raises:
        ValueError: If ``raw_port`` is a bool, non-integer, or out of bounds.
    """
    if isinstance(raw_port, bool) or not isinstance(raw_port, int) or not (1 <= raw_port <= 65535):
        raise ValueError(
            f"{field_name} moet een geheel getal tussen 1 en 65535 zijn."
        )
    return raw_port


def validate_panel_width(raw_width: Any) -> int:
    """Validate the camera panel width percentage (20..80).

    Args:
        raw_width: Raw width percentage value from JSON configuration.

    Returns:
        Validated width integer in ``20..80``.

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


def validate_auto_reconnect(raw_value: Any) -> bool:
    """Validate the ``auto_reconnect`` boolean configuration flag.

    Args:
        raw_value: Raw value from JSON configuration.

    Returns:
        Validated boolean flag.

    Raises:
        ValueError: If ``raw_value`` is not strictly a ``bool``.
    """
    if not isinstance(raw_value, bool):
        raise ValueError("auto_reconnect moet true of false zijn.")
    return raw_value


def parse_and_validate_config(
    raw_config_json: str,
) -> tuple[PluginSettings | None, str | None]:
    """Parse and validate the capability JSON configuration string.

    Distinguishes between an unconfigured state (empty ``printer_ip``, returns
    ``(None, None)``) and an invalid configuration (returns ``(None, error)``).

    Args:
        raw_config_json: JSON string returned by ``self.get_config()``.

    Returns:
        Tuple of ``(settings, error_message)``. When configured and valid,
        returns ``(PluginSettings, None)``. When ``printer_ip`` is empty,
        returns ``(None, None)``. When any field is invalid, returns
        ``(None, error_message)``.
    """
    try:
        parsed: Any = json.loads(raw_config_json) if raw_config_json.strip() else {}
    except json.JSONDecodeError as exc:
        return None, f"Configuratie bevat ongeldige JSON: {exc}"

    if not isinstance(parsed, dict):
        return None, "Configuratie moet een JSON-object zijn."

    raw_ip = parsed.get("printer_ip", "")
    if isinstance(raw_ip, str) and not raw_ip.strip():
        return None, None

    try:
        printer_ip = validate_host(raw_ip)
        fluidd_port = validate_port(
            parsed.get("fluidd_port", DEFAULT_FLUIDD_PORT), "fluidd_port"
        )
        camera_port = validate_port(
            parsed.get("camera_port", DEFAULT_CAMERA_PORT), "camera_port"
        )
        panel_width = validate_panel_width(
            parsed.get("camera_panel_width", DEFAULT_CAMERA_PANEL_WIDTH)
        )
        auto_reconnect = validate_auto_reconnect(
            parsed.get("auto_reconnect", DEFAULT_AUTO_RECONNECT)
        )
    except ValueError as exc:
        return None, str(exc)

    return (
        PluginSettings(
            printer_ip=printer_ip,
            fluidd_port=fluidd_port,
            camera_port=camera_port,
            camera_panel_width=panel_width,
            auto_reconnect=auto_reconnect,
        ),
        None,
    )


def is_usable_lan_ip(candidate_ip: str, target_host: str = "") -> bool:
    """Check whether a detected IPv4 address is safe for SDP candidate rewriting.

    Rejects unspecified (``0.0.0.0``), multicast, reserved, loopback (unless
    targeting loopback), and link-local (unless targeting link-local) addresses
    so browser ``.local`` candidates are never rewritten to an unroutable IP.

    Args:
        candidate_ip: Detected local IPv4 string.
        target_host: Target printer IPv4/hostname.

    Returns:
        ``True`` if ``candidate_ip`` is usable, else ``False``.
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

    if ip_obj.is_link_local and not (
        target_ip is not None and target_ip.is_link_local
    ):
        return False

    return True


def detect_lan_ip(
    target_host: str, target_port: int = DEFAULT_CAMERA_PORT
) -> str | None:
    """Detect the local LAN IPv4 address routed toward ``target_host`` via UDP.

    Used only as a fallback when an already-connected HTTP socket is not
    available. For IPv4 literals, UDP ``connect()`` queries the kernel routing
    table without transmitting any packets, selecting the right NIC even when
    VPN, Docker, or VirtualBox adapters are active.

    Args:
        target_host: Validated printer IPv4 address or hostname.
        target_port: Target signaling port.

    Returns:
        Usable local IPv4 address string, or ``None`` if unavailable.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((target_host, target_port))
            local_ip = str(sock.getsockname()[0])
    except OSError:
        return None
    return local_ip if is_usable_lan_ip(local_ip, target_host) else None


def _extract_connected_lan_ip(
    sock: Any, target_host: str
) -> str | None:
    """Extract the local IPv4 address from an already-connected TCP socket.

    Reading ``getsockname()[0]`` on the connected ``HTTPConnection`` socket
    determines the exact interface routed to the printer without opening a
    second socket and without emitting additional CPython audit events.

    Args:
        sock: Connected socket object from ``http.client.HTTPConnection.sock``.
        target_host: Validated printer IPv4/hostname.

    Returns:
        Usable local IPv4 address string, or ``None`` if unavailable.
    """
    if sock is None:
        return None
    try:
        peer_local = sock.getsockname()
        if not peer_local:
            return None
        local_ip = str(peer_local[0])
    except OSError:
        return None
    return local_ip if is_usable_lan_ip(local_ip, target_host) else None


def rewrite_mdns_candidates(
    sdp: str, lan_ip: str | None
) -> tuple[str, list[str]]:
    """Rewrite browser ``.local`` mDNS ICE host candidates to a concrete LAN IP.

    Modern Chromium/Edge WebView2 conceals local host IPs as ``<uuid>.local``
    in WebRTC offers. Because the K2 Pro's embedded WebRTC agent (``pear``)
    cannot reliably resolve browser mDNS hostnames, this function replaces
    **only** field index 4 (``<connection-address>``) on RFC 5245/8839
    ``a=candidate:`` lines when that token ends in ``.local``, preserving all
    other SDP lines (``c=``, ``o=``, ``raddr``, etc.) and original line endings.

    Args:
        sdp: Raw WebRTC SDP offer string.
        lan_ip: Detected local IPv4 address, or ``None`` to leave SDP untouched.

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
            payload = body[len("a=candidate:") :]
            fields = payload.split(" ")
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

    Creality K2 Pro firmware expects standard Base64 encoding of UTF-8 JSON
    ``{"type":"offer","sdp":"..."}`` (verified in ``AlexxIT/go2rtc``).

    Args:
        offer_sdp: Complete SDP offer string.

    Returns:
        Base64-encoded ASCII bytes ready for HTTP POST.

    Raises:
        ValueError: If ``offer_sdp`` is empty, not a string, or oversized.
    """
    if not isinstance(offer_sdp, str) or not offer_sdp.strip():
        raise ValueError("SDP-offer is leeg of ongeldig.")
    raw_bytes = offer_sdp.encode("utf-8")
    if len(raw_bytes) > MAX_OFFER_SDP_BYTES:
        raise ValueError("SDP-offer overschrijdt de maximale toegestane grootte.")
    payload = json.dumps(
        {"type": "offer", "sdp": offer_sdp},
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return base64.b64encode(payload)


def decode_creality_answer(raw_body: bytes) -> str:
    """Decode Creality's Base64-wrapped JSON signaling response into an SDP answer.

    Strips embedded ``\\r``/``\\n`` line breaks before strict Base64 validation
    so line-wrapped firmware output is accepted (matching Go's
    ``base64.StdEncoding.DecodeString``).

    Args:
        raw_body: Raw HTTP response bytes from ``/call/webrtc_local``.

    Returns:
        Decoded SDP answer string starting with ``v=0``.

    Raises:
        CrealitySignalingError: If the response is empty, invalid Base64,
            malformed JSON, or missing a valid ``sdp`` field.
    """
    stripped = raw_body.strip()
    if not stripped:
        raise CrealitySignalingError(
            "Leeg antwoord van de K2 Pro camera. Mogelijk is de camerastream al bezet "
            "door Creality Print of de Creality Cloud-app — sluit die eerst en klik op Herverbind.",
            code="busy",
        )

    compact = _BASE64_LINEBREAK_RE.sub(b"", stripped)
    try:
        decoded_bytes = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CrealitySignalingError(
            "Ongeldige Base64-respons van de K2 Pro camera. Mogelijk is de stream bezet "
            "door Creality Print of de Creality Cloud-app.",
            code="busy",
        ) from exc

    try:
        payload: Any = json.loads(decoded_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CrealitySignalingError(
            f"Ongeldige JSON in camera-antwoord: {exc}",
            code="invalid_response",
        ) from exc

    if not isinstance(payload, dict):
        raise CrealitySignalingError(
            "Onverwacht antwoordformaat van de K2 Pro camera.",
            code="invalid_response",
        )

    sdp = payload.get("sdp")
    if not isinstance(sdp, str) or not sdp.strip().startswith("v=0"):
        raise CrealitySignalingError(
            "Geen geldige SDP-stream ontvangen van de K2 Pro. Controleer of Creality Print "
            "of de Creality Cloud-app de camera bezet houdt en probeer opnieuw.",
            code="busy",
        )
    return sdp


def exchange_creality_sdp(
    settings: PluginSettings,
    offer_sdp: str,
    *,
    timeout: float = SIGNALING_TIMEOUT_SECONDS,
) -> SignalingResult:
    """Exchange a WebRTC SDP offer/answer with the configured Creality K2 Pro.

    Calls ``conn.connect()`` **before** any socket/LAN-IP inspection so
    OrcaSlicer's Audit Hook fires ``http.client.connect`` first (a single
    bare-host prompt covering HTTP + socket events rather than three separate
    prompts). Once connected, extracts the exact kernel-routed local LAN IP
    from ``conn.sock.getsockname()[0]``, rewrites ``.local`` mDNS candidates,
    and sends the POST over the same open TCP connection.

    Args:
        settings: Validated, immutable ``PluginSettings`` snapshot.
        offer_sdp: Complete WebRTC SDP offer from the page.
        timeout: Socket/HTTP timeout in seconds (default 5.0).

    Returns:
        ``SignalingResult`` with the decoded answer SDP and diagnostics.

    Raises:
        PermissionError: Re-raised directly when OrcaSlicer's off-main-thread
            audit hook fails closed while presenting the async approval dialog.
        ValueError: If ``offer_sdp`` is empty or oversized.
        CrealitySignalingError: On timeout, network error, non-2xx HTTP status,
            or malformed/busy printer response.
    """
    # Validate SDP size/content before opening any network socket.
    encode_creality_offer(offer_sdp)

    conn = http.client.HTTPConnection(
        settings.printer_ip, settings.camera_port, timeout=timeout
    )
    try:
        # Open TCP connection first so OrcaSlicer's Audit Hook sees
        # http.client.connect (1 bare-host prompt) and so conn.sock yields the
        # exact local LAN IP routed to the printer without an extra UDP socket.
        conn.connect()
        local_ip = _extract_connected_lan_ip(conn.sock, settings.printer_ip)
        if local_ip is None:
            local_ip = detect_lan_ip(settings.printer_ip, settings.camera_port)

        rewritten_sdp, rewritten_candidates = rewrite_mdns_candidates(
            offer_sdp, local_ip
        )
        encoded_offer = encode_creality_offer(rewritten_sdp)

        # Creality K2 Pro firmware requires the literal non-standard header
        # "Content-Type: plain/text" (verified against AlexxIT/go2rtc).
        conn.request(
            "POST",
            SIGNALING_PATH,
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
    except TimeoutError as exc:
        raise CrealitySignalingError(
            f"Time-out na {timeout:.0f}s bij verbinden met {settings.printer_ip}:{settings.camera_port}. "
            "Controleer of de K2 Pro aan staat en op hetzelfde netwerk bereikbaar is.",
            code="timeout",
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise CrealitySignalingError(
            f"Kan K2 Pro camera-signaling niet bereiken op {settings.printer_ip}:{settings.camera_port} ({exc}). "
            "Controleer het IP-adres en de camerapoort (standaard 8000).",
            code="unreachable",
        ) from exc
    finally:
        conn.close()

    if len(raw_body) > MAX_RESPONSE_BYTES:
        raise CrealitySignalingError(
            "Antwoord van de printer is groter dan de toegestane limiet.",
            code="invalid_response",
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
        )

    answer_sdp = decode_creality_answer(raw_body)
    return SignalingResult(
        answer_sdp=answer_sdp,
        http_status=status,
        detected_lan_ip=local_ip,
        rewritten_candidates=rewritten_candidates,
    )


def build_page_html() -> str:
    """Return the self-contained HTML/CSS/JS document for the OrcaSlicer tab.

    Uses only inline CSS/JS (Edge WebView2 ``SetPage`` has an opaque origin),
    adapts to OrcaSlicer's light/dark theme via injected ``--orca-*`` CSS
    variables, contains zero ``target="_blank"`` links (avoiding
    ``PluginPage::on_new_window`` tab replacement), and routes all camera
    signaling strictly through ``window.orca.postMessage``.

    Returns:
        Complete HTML5 document string.
    """
    return """<!DOCTYPE html>
<html lang="nl">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Creality K2 Pro Camera + Fluidd</title>
  <style>
    :root {
      --bg: var(--orca-bg, #1b1e24);
      --fg: var(--orca-fg, #e6e9ef);
      --muted: var(--orca-muted, #9aa4b5);
      --accent: var(--orca-accent, #00ae42);
      --accent-fg: var(--orca-accent-fg, #ffffff);
      --border: var(--orca-border, #323846);
      --font: var(--orca-font, system-ui, -apple-system, Segoe UI, Roboto, sans-serif);
      --cam-width: 42%;
    }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      width: 100%;
      height: 100%;
      overflow: hidden;
      background: var(--bg);
      color: var(--fg);
      font-family: var(--font);
    }
    .app {
      display: flex;
      flex-direction: column;
      width: 100%;
      height: 100%;
    }
    .toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 6px 12px;
      border-bottom: 1px solid var(--border);
      background: var(--bg);
      flex: 0 0 auto;
    }
    .toolbar-group {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    .title {
      font-size: 13px;
      font-weight: 700;
      letter-spacing: 0.01em;
    }
    .target-pill {
      font-size: 12px;
      color: var(--muted);
      padding: 2px 8px;
      border: 1px solid var(--border);
      border-radius: 999px;
    }
    .status-badge {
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
    }
    .status-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--muted);
    }
    .status-badge.ok { border-color: #2d7a46; background: rgba(45, 122, 70, 0.22); }
    .status-badge.ok .status-dot { background: #3ad16c; }
    .status-badge.warn { border-color: #9e7a1c; background: rgba(158, 122, 28, 0.22); }
    .status-badge.warn .status-dot { background: #f2c94c; }
    .status-badge.err { border-color: #a63434; background: rgba(166, 52, 52, 0.22); }
    .status-badge.err .status-dot { background: #ff6b6b; }
    button {
      padding: 4px 10px;
      font-size: 12px;
      font-weight: 600;
      border-radius: 5px;
      border: 1px solid var(--border);
      background: transparent;
      color: var(--fg);
      cursor: pointer;
    }
    button:hover {
      border-color: var(--accent);
    }
    button.primary {
      background: var(--accent);
      border-color: var(--accent);
      color: var(--accent-fg);
    }
    button.primary:hover {
      filter: brightness(1.06);
    }
    .width-control {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      color: var(--muted);
    }
    .width-control input[type="range"] {
      width: 86px;
      accent-color: var(--accent);
    }
    .workspace {
      display: flex;
      flex: 1 1 auto;
      min-height: 0;
      width: 100%;
    }
    .fluidd-pane {
      flex: 1 1 auto;
      min-width: 0;
      min-height: 0;
      position: relative;
      display: flex;
      flex-direction: column;
      background: var(--bg);
    }
    .fluidd-frame {
      width: 100%;
      height: 100%;
      border: 0;
      background: var(--bg);
    }
    .fluidd-placeholder {
      position: absolute;
      inset: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
      text-align: center;
      background: var(--bg);
    }
    .fluidd-placeholder.hidden { display: none; }
    .card {
      max-width: 460px;
      padding: 18px 20px;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: rgba(128, 128, 128, 0.08);
      line-height: 1.5;
      font-size: 13px;
    }
    .card h2 {
      margin: 0 0 8px 0;
      font-size: 15px;
    }
    .card code {
      padding: 1px 5px;
      border-radius: 4px;
      background: rgba(128, 128, 128, 0.2);
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 12px;
    }
    .camera-pane {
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
    }
    .camera-pane.collapsed {
      display: none;
    }
    .camera-stage {
      position: relative;
      flex: 1 1 auto;
      min-height: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #000000;
      overflow: hidden;
    }
    .camera-video {
      width: 100%;
      height: 100%;
      object-fit: contain;
      background: #000000;
    }
    .camera-overlay {
      position: absolute;
      inset: 12px;
      display: flex;
      align-items: center;
      justify-content: center;
      pointer-events: none;
    }
    .camera-overlay.hidden { display: none; }
    .camera-banner {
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
    }
    .camera-banner.err { border-color: #c94a4a; }
    .camera-banner.warn { border-color: #c99a2e; }
    .camera-banner-title {
      font-weight: 700;
      margin-bottom: 6px;
    }
    .camera-banner-detail {
      color: #c3cbd8;
      font-size: 12px;
    }
    .camera-footer {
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
    }
    @media (max-width: 820px) {
      .workspace { flex-direction: column; }
      .camera-pane {
        flex: 0 0 42%;
        width: 100%;
        max-width: 100%;
        min-width: 0;
        border-left: 0;
        border-top: 1px solid var(--border);
      }
    }
  </style>
</head>
<body>
  <div class="app">
    <header class="toolbar">
      <div class="toolbar-group">
        <span class="title">Creality K2 Pro</span>
        <span id="target-pill" class="target-pill">Niet geconfigureerd</span>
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
            <h2 id="placeholder-title">Printer-IP nog niet ingesteld</h2>
            <p id="placeholder-body">
              Ga in OrcaSlicer naar <code>File &rarr; Plugins &rarr; Creality K2 Pro Camera &rarr; Config</code>,
              vul <code>printer_ip</code> in (bijv. <code>192.168.1.50</code>), klik op <code>Save</code>
              en druk hierboven op <code>Herverbind</code>.
            </p>
          </div>
        </div>
      </section>

      <section id="camera-pane" class="camera-pane" aria-label="K2 Pro Camera">
        <div class="camera-stage">
          <video id="camera-video" class="camera-video" autoplay playsinline muted controls></video>
          <div id="camera-overlay" class="camera-overlay">
            <div id="camera-banner" class="camera-banner">
              <div id="camera-banner-title" class="camera-banner-title">Camera wacht op configuratie</div>
              <div id="camera-banner-detail" class="camera-banner-detail">
                Stel printer_ip in via Plugins &rarr; Config en klik op Herverbind.
              </div>
            </div>
          </div>
        </div>
        <div class="camera-footer">
          <span id="camera-stats">Frames: 0 | Resolutie: -</span>
          <span id="camera-hint">Tip: schakel de kamer-LED in Fluidd in bij donker beeld.</span>
        </div>
      </section>
    </main>
  </div>

  <script>
    (function () {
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
      const cameraPane = document.getElementById("camera-pane");
      const videoEl = document.getElementById("camera-video");
      const cameraOverlay = document.getElementById("camera-overlay");
      const cameraBanner = document.getElementById("camera-banner");
      const cameraBannerTitle = document.getElementById("camera-banner-title");
      const cameraBannerDetail = document.getElementById("camera-banner-detail");
      const cameraStats = document.getElementById("camera-stats");

      let currentConfig = null;
      let loadedFluiddUrl = "";
      let activeCameraTarget = "";
      let cameraCollapsed = false;
      let activePc = null;
      let activeAbortController = null;
      let activeRequestId = 0;
      let connectSeq = 0;
      let reconnectTimer = null;
      let autoReconnectAttempts = 0;
      const MAX_AUTO_RECONNECT_ATTEMPTS = 1;
      let frameCount = 0;
      let frameCallbackId = null;
      let userAdjustedWidth = false;

      /** Update the top status badge text and severity class. */
      function setStatus(label, level) {
        statusText.textContent = label;
        statusBadge.className = "status-badge" + (level ? " " + level : "");
      }

      /** Show or hide the camera status/error banner overlay. */
      function showCameraBanner(title, detail, level) {
        cameraBannerTitle.textContent = title;
        cameraBannerDetail.textContent = detail || "";
        cameraBanner.className = "camera-banner" + (level ? " " + level : "");
        cameraOverlay.classList.remove("hidden");
      }

      /** Hide the camera status overlay once live frames are playing. */
      function hideCameraBanner() {
        cameraOverlay.classList.add("hidden");
      }

      /** Apply a clamped camera panel width percentage (20..80). */
      function applyPanelWidth(percent) {
        const clamped = Math.max(20, Math.min(80, Number(percent) || 42));
        document.documentElement.style.setProperty("--cam-width", clamped + "%");
        widthSlider.value = String(clamped);
        widthValue.textContent = clamped + "%";
      }

      /** Reset the video frame counter and cancel any pending frame callback. */
      function resetFrameCounter() {
        frameCount = 0;
        if (frameCallbackId !== null && typeof videoEl.cancelVideoFrameCallback === "function") {
          try { videoEl.cancelVideoFrameCallback(frameCallbackId); } catch (_) {}
          frameCallbackId = null;
        }
        cameraStats.textContent = "Frames: 0 | Resolutie: -";
      }

      /** Track decoded video frames so live motion and resolution are visible. */
      function startFrameCounter(signal) {
        resetFrameCounter();
        if (typeof videoEl.requestVideoFrameCallback === "function") {
          const onFrame = () => {
            frameCount += 1;
            cameraStats.textContent =
              "Frames: " + frameCount + " | Resolutie: " + videoEl.videoWidth + "x" + videoEl.videoHeight;
            if (frameCount === 1) {
              clearReconnectTimer();
              autoReconnectAttempts = 0;
              hideCameraBanner();
              setStatus("Live", "ok");
            }
            frameCallbackId = videoEl.requestVideoFrameCallback(onFrame);
          };
          frameCallbackId = videoEl.requestVideoFrameCallback(onFrame);
        } else {
          const opts = signal ? { once: true, signal: signal } : { once: true };
          videoEl.addEventListener("loadedmetadata", () => {
            frameCount += 1;
            clearReconnectTimer();
            autoReconnectAttempts = 0;
            cameraStats.textContent = "Resolutie: " + videoEl.videoWidth + "x" + videoEl.videoHeight;
            hideCameraBanner();
            setStatus("Live", "ok");
          }, opts);
        }
      }

      /** Cancel any scheduled automatic reconnect timer. */
      function clearReconnectTimer() {
        if (reconnectTimer !== null) {
          clearTimeout(reconnectTimer);
          reconnectTimer = null;
        }
      }

      /** Invalidate all in-flight sequences/requests and tear down peer state. */
      function cancelActiveSession() {
        connectSeq += 1;
        activeRequestId += 1;
        cleanupPeerConnection();
      }

      /**
       * Tear down timers, abort controllers, RTCPeerConnection, and video
       * tracks so the K2 Pro camera stream slot is never left locked.
       */
      function cleanupPeerConnection() {
        clearReconnectTimer();
        resetFrameCounter();
        if (activeAbortController) {
          try { activeAbortController.abort(); } catch (_) {}
          activeAbortController = null;
        }
        if (activePc) {
          try {
            activePc.ontrack = null;
            activePc.oniceconnectionstatechange = null;
            activePc.onconnectionstatechange = null;
            activePc.onicegatheringstatechange = null;
            activePc.close();
          } catch (_) {}
          activePc = null;
        }
        if (videoEl.srcObject) {
          const tracks = videoEl.srcObject.getTracks();
          for (let i = 0; i < tracks.length; i += 1) {
            try { tracks[i].stop(); } catch (_) {}
          }
          videoEl.srcObject = null;
        }
      }

      /**
       * Wait for complete ICE gathering (bounded to 3 seconds and cancellable
       * via AbortSignal) because Creality's signaling endpoint expects a single
       * complete SDP offer without trickle ICE.
       */
      function waitForIceGathering(pc, timeoutMs, signal) {
        if (pc.iceGatheringState === "complete" || (signal && signal.aborted)) {
          return Promise.resolve();
        }
        return new Promise((resolve) => {
          let finished = false;
          const finish = () => {
            if (finished) return;
            finished = true;
            clearTimeout(timer);
            pc.removeEventListener("icegatheringstatechange", onState);
            if (signal) {
              signal.removeEventListener("abort", onAbort);
            }
            resolve();
          };
          const onState = () => {
            if (pc.iceGatheringState === "complete") {
              finish();
            }
          };
          const onAbort = () => finish();
          const timer = setTimeout(finish, timeoutMs);
          pc.addEventListener("icegatheringstatechange", onState);
          if (signal) {
            signal.addEventListener("abort", onAbort, { once: true });
          }
        });
      }

      /**
       * Schedule at most one bounded automatic retry on transient stream loss.
       * The retry counter resets only once live video frames arrive or when
       * the user initiates a manual reconnect / tab return.
       */
      function scheduleAutoReconnect() {
        if (
          !currentConfig ||
          !currentConfig.auto_reconnect ||
          cameraCollapsed ||
          document.hidden ||
          autoReconnectAttempts >= MAX_AUTO_RECONNECT_ATTEMPTS
        ) {
          return;
        }
        clearReconnectTimer();
        reconnectTimer = setTimeout(() => {
          reconnectTimer = null;
          if (
            !cameraCollapsed &&
            !document.hidden &&
            currentConfig &&
            currentConfig.configured &&
            autoReconnectAttempts < MAX_AUTO_RECONNECT_ATTEMPTS
          ) {
            autoReconnectAttempts += 1;
            connectCamera();
          }
        }, 4000);
      }

      /** Send a message to the Python plugin capability via OrcaSlicer's bridge. */
      function sendToHost(payload) {
        if (window.orca && typeof window.orca.postMessage === "function") {
          window.orca.postMessage(payload);
        }
      }

      /**
       * Start a fresh recvonly video WebRTC session, sending the completed SDP
       * offer to Python over window.orca.postMessage for K2 Pro signaling.
       */
      async function connectCamera() {
        if (!currentConfig || !currentConfig.configured || cameraCollapsed || document.hidden) {
          return;
        }
        if (typeof RTCPeerConnection !== "function") {
          setStatus("WebRTC niet ondersteund", "err");
          showCameraBanner(
            "WebRTC niet beschikbaar in deze WebView",
            "RTCPeerConnection ontbreekt in de ingebouwde WebView.",
            "err"
          );
          return;
        }

        const seq = ++connectSeq;
        const reqId = ++activeRequestId;
        cleanupPeerConnection();

        const abortController = new AbortController();
        activeAbortController = abortController;

        setStatus("Verbinden...", "warn");
        showCameraBanner("Camera verbinden...", "ICE-candidates verzamelen en handshake starten.", "warn");

        const pc = new RTCPeerConnection({ iceServers: [] });
        activePc = pc;

        pc.oniceconnectionstatechange = () => {
          if (seq !== connectSeq) return;
          if (pc.iceConnectionState === "connected" || pc.iceConnectionState === "completed") {
            clearReconnectTimer();
            if (frameCount > 0) {
              setStatus("Live", "ok");
              hideCameraBanner();
            } else {
              setStatus("Verbonden", "ok");
            }
          } else if (pc.iceConnectionState === "failed") {
            setStatus("ICE fout", "err");
            showCameraBanner(
              "WebRTC-verbinding verbroken (ICE failed)",
              "Klik op Herverbind. Controleer of Creality Print/Cloud de camera niet bezet houdt.",
              "err"
            );
            cleanupPeerConnection();
            scheduleAutoReconnect();
          } else if (pc.iceConnectionState === "disconnected") {
            setStatus("Verbinding verbroken", "warn");
            showCameraBanner(
              "Cameraverbinding tijdelijk verbroken",
              "Herstel wordt geprobeerd of klik op Herverbind.",
              "warn"
            );
            scheduleAutoReconnect();
          }
        };

        pc.onconnectionstatechange = () => {
          if (seq !== connectSeq) return;
          if (pc.connectionState === "connected") {
            clearReconnectTimer();
            setStatus("Live", "ok");
            hideCameraBanner();
          } else if (pc.connectionState === "failed") {
            setStatus("Verbinding mislukt", "err");
            showCameraBanner(
              "Cameraverbinding mislukt",
              "Klik op Herverbind of controleer of de K2 Pro bereikbaar is.",
              "err"
            );
            cleanupPeerConnection();
            scheduleAutoReconnect();
          }
        };

        pc.ontrack = (event) => {
          if (seq !== connectSeq) return;
          const stream = event.streams && event.streams[0]
            ? event.streams[0]
            : new MediaStream([event.track]);
          videoEl.srcObject = stream;
          startFrameCounter(abortController.signal);
          videoEl.play().catch(() => {});
        };

        try {
          pc.addTransceiver("video", { direction: "recvonly" });
          const offer = await pc.createOffer();
          if (seq !== connectSeq) return;
          await pc.setLocalDescription(offer);
          await waitForIceGathering(pc, 3000, abortController.signal);
          if (seq !== connectSeq || abortController.signal.aborted) return;

          const localSdp = pc.localDescription ? pc.localDescription.sdp : "";
          if (!localSdp) {
            throw new Error("Kon geen geldig lokaal SDP-offer aanmaken.");
          }
          setStatus("Signaling...", "warn");
          showCameraBanner("Signaling met K2 Pro...", "Wachten op SDP-antwoord van poort " + currentConfig.camera_port + ".", "warn");
          sendToHost({ type: "webrtc_offer", request_id: reqId, sdp: localSdp });
        } catch (err) {
          if (seq !== connectSeq || (err && err.name === "AbortError")) return;
          const msg = err && err.message ? err.message : String(err);
          setStatus("Fout", "err");
          showCameraBanner("Camera fout", msg, "err");
          cleanupPeerConnection();
        }
      }

      /** Apply a signaling answer received from Python to the active peer connection. */
      async function handleSignalingAnswer(msg) {
        if (!activePc || msg.request_id !== activeRequestId) {
          return;
        }
        const seq = connectSeq;
        setStatus("Stream starten...", "warn");
        showCameraBanner("Stream ontvangen...", "Wachten op eerste videoframe van de K2 Pro.", "warn");
        try {
          await activePc.setRemoteDescription({ type: "answer", sdp: msg.sdp });
          if (seq !== connectSeq) return;
          // Do not overwrite "Live" if ontrack/frames already resolved on a fast LAN.
          if (frameCount === 0 && activePc && activePc.connectionState !== "connected") {
            setStatus("Stream starten...", "warn");
            showCameraBanner("Stream ontvangen...", "Wachten op eerste videoframe van de K2 Pro.", "warn");
          }
        } catch (err) {
          if (seq !== connectSeq) return;
          const detail = err && err.message ? err.message : String(err);
          setStatus("SDP fout", "err");
          showCameraBanner("Kon SDP-antwoord niet toepassen", detail, "err");
          cleanupPeerConnection();
        }
      }

      /** Display a structured signaling error returned by Python and clean up. */
      function handleSignalingError(msg) {
        if (msg.request_id !== undefined && msg.request_id !== activeRequestId) {
          return;
        }
        const isPerm = msg.code === "permission_required";
        setStatus(isPerm ? "Toestemming nodig" : "Camera fout", isPerm ? "warn" : "err");
        showCameraBanner(
          isPerm ? "OrcaSlicer-toestemming vereist" : "Kan camera niet verbinden",
          msg.message || "Onbekende fout tijdens camera-signaling.",
          isPerm ? "warn" : "err"
        );
        cleanupPeerConnection();
      }

      /** Apply configuration received from Python to Fluidd and the camera pane. */
      function handleConfigMessage(msg) {
        currentConfig = msg;

        if (!msg.configured) {
          cancelActiveSession();
          activeCameraTarget = "";
          loadedFluiddUrl = "";
          fluiddFrame.src = "about:blank";
          fluiddPlaceholder.classList.remove("hidden");

          if (msg.config_error) {
            targetPill.textContent = "Ongeldige configuratie";
            setStatus("Configuratie fout", "err");
            placeholderTitle.textContent = "Ongeldige plugin-configuratie";
            placeholderBody.textContent = msg.config_error + " Pas de instellingen aan in File -> Plugins -> Creality K2 Pro Camera -> Config en klik op Herverbind.";
            showCameraBanner("Ongeldige configuratie", msg.config_error, "err");
          } else {
            targetPill.textContent = "Niet geconfigureerd";
            setStatus("Config nodig", "warn");
            placeholderTitle.textContent = "Printer-IP nog niet ingesteld";
            placeholderBody.textContent = "Open File -> Plugins -> Creality K2 Pro Camera -> Config, vul printer_ip in (bijv. 192.168.1.50), klik op Save en druk op Herverbind.";
            showCameraBanner(
              "Printer-IP nog niet ingesteld",
              "Vul printer_ip in bij Plugins -> Config en klik op Herverbind.",
              "warn"
            );
          }
          return;
        }

        if (!userAdjustedWidth && msg.camera_panel_width) {
          applyPanelWidth(msg.camera_panel_width);
        }

        targetPill.textContent = msg.printer_ip + " (Fluidd :" + msg.fluidd_port + " | Cam :" + msg.camera_port + ")";
        fluiddPlaceholder.classList.add("hidden");

        // Only update the Fluidd iframe when the URL actually changed or reload was requested.
        if (typeof msg.fluidd_url === "string" && msg.fluidd_url.startsWith("http://")) {
          if (msg.reload_fluidd || loadedFluiddUrl !== msg.fluidd_url) {
            loadedFluiddUrl = msg.fluidd_url;
            fluiddFrame.src = msg.fluidd_url;
          }
        }

        const newCameraTarget = msg.printer_ip + ":" + msg.camera_port;
        const targetChanged = activeCameraTarget !== newCameraTarget;
        activeCameraTarget = newCameraTarget;

        // Avoid tearing down an already-live camera when the user only clicked "Vernieuw Fluidd".
        const shouldConnectCamera =
          msg.reconnect_camera !== false || targetChanged || !activePc;
        if (!cameraCollapsed && !document.hidden && shouldConnectCamera) {
          autoReconnectAttempts = 0;
          connectCamera();
        }
      }

      /** Dispatch inbound messages pushed by Python's self.post_message(). */
      function handleHostMessage(msg) {
        if (!msg || typeof msg !== "object") {
          return;
        }
        if (msg.type === "config") {
          handleConfigMessage(msg);
        } else if (msg.type === "signaling_answer") {
          handleSignalingAnswer(msg);
        } else if (msg.type === "signaling_error") {
          handleSignalingError(msg);
        } else if (msg.type === "error") {
          setStatus("Fout", "err");
          showCameraBanner("Plugin fout", msg.message || "Onbekende fout.", "err");
        }
      }

      btnReconnect.addEventListener("click", () => {
        // Re-fetch config from Python so edits made in OrcaSlicer's Config tab apply immediately.
        autoReconnectAttempts = 0;
        sendToHost({ type: "get_config", reload_fluidd: false, reconnect_camera: true });
      });

      btnReloadFluidd.addEventListener("click", () => {
        sendToHost({ type: "get_config", reload_fluidd: true, reconnect_camera: false });
      });

      widthSlider.addEventListener("input", () => {
        userAdjustedWidth = true;
        applyPanelWidth(widthSlider.value);
      });

      btnToggleCamera.addEventListener("click", () => {
        cameraCollapsed = !cameraCollapsed;
        if (cameraCollapsed) {
          cancelActiveSession();
          cameraPane.classList.add("collapsed");
          btnToggleCamera.textContent = "Toon camera";
          setStatus("Camera verborgen", "");
        } else {
          cameraPane.classList.remove("collapsed");
          btnToggleCamera.textContent = "Verberg camera";
          autoReconnectAttempts = 0;
          sendToHost({ type: "get_config", reload_fluidd: false, reconnect_camera: true });
        }
      });

      document.addEventListener("visibilitychange", () => {
        if (document.hidden) {
          cancelActiveSession();
        } else if (!cameraCollapsed) {
          autoReconnectAttempts = 0;
          sendToHost({ type: "get_config", reload_fluidd: false, reconnect_camera: true });
        }
      });

      window.addEventListener("beforeunload", () => {
        cancelActiveSession();
      });

      window.addEventListener("pagehide", () => {
        cancelActiveSession();
      });

      if (window.orca && typeof window.orca.onMessage === "function") {
        window.orca.onMessage(handleHostMessage);
        sendToHost({ type: "ready" });
      } else {
        setStatus("Bridge ontbreekt", "err");
        showCameraBanner(
          "OrcaSlicer JS-bridge niet beschikbaar",
          "window.orca werd niet geinjecteerd door de host.",
          "err"
        );
      }
    })();
  </script>
</body>
</html>
"""


class K2ProCameraPage(orca.pages.PagesPluginCapabilityBase):
    """OrcaSlicer Pages capability rendering Fluidd + Creality K2 Pro camera."""

    def __init__(self) -> None:
        """Initialize capability state without touching OrcaSlicer config yet."""
        super().__init__()
        self._lock = threading.Lock()
        self._unloaded = threading.Event()
        self._latest_request_id: Any = None
        self._signaling_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_SIGNALING)
        self._seeded_defaults = False

    def get_name(self) -> str:
        """Return the main-window tab label (must never contain ';')."""
        return CAPABILITY_NAME

    def get_default_config(self) -> dict[str, Any]:
        """Return the default capability configuration as a Python dict.

        OrcaSlicer's C++ trampoline converts this dict via ``py_to_json`` when
        the user clicks *Restore defaults* in the Config tab.
        """
        return {
            "printer_ip": "",
            "fluidd_port": DEFAULT_FLUIDD_PORT,
            "camera_port": DEFAULT_CAMERA_PORT,
            "camera_panel_width": DEFAULT_CAMERA_PANEL_WIDTH,
            "auto_reconnect": DEFAULT_AUTO_RECONNECT,
        }

    def on_load(self) -> None:
        """Reset unload state when the capability is loaded.

        Does NOT call ``get_config()`` because ``on_load()`` executes on
        OrcaSlicer's loader worker thread, whereas ``get_config()`` accesses
        unsynchronized ``PresetBundle`` state and must run on the UI thread.
        """
        self._unloaded.clear()

    def on_unload(self) -> None:
        """Mark the capability unloaded so in-flight workers drop late messages."""
        self._unloaded.set()

    def _seed_default_config_on_ui_thread(self) -> None:
        """Persist default config keys once on first UI-thread access if empty.

        Must only be called on the wxWidgets UI thread (from ``get_ui`` or
        ``on_message``). Swallows exceptions so ``get_ui()`` can never fail
        and detach the capability.
        """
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
                f"[k2pro_camera_plugin] Could not seed default config: {exc}",
                file=sys.stderr,
            )

    def _safe_post_message(self, payload: dict[str, Any]) -> None:
        """Post a JSON-serializable payload to the page unless unloaded."""
        if self._unloaded.is_set():
            return
        try:
            self.post_message(payload)
        except Exception as exc:
            print(
                f"[k2pro_camera_plugin] post_message failed: {exc}",
                file=sys.stderr,
            )

    def _read_config_on_ui_thread(self) -> tuple[PluginSettings | None, str | None]:
        """Read and validate the capability config on the wxWidgets UI thread."""
        try:
            raw_json = self.get_config()
        except Exception as exc:
            return None, f"Kon configuratie niet lezen: {exc}"
        return parse_and_validate_config(raw_json)

    def _build_config_message(
        self,
        settings: PluginSettings | None,
        error: str | None,
        *,
        reload_fluidd: bool = False,
        reconnect_camera: bool = True,
    ) -> dict[str, Any]:
        """Build the ``config`` message payload sent to the WebView page."""
        if settings is None:
            return {
                "type": "config",
                "configured": False,
                "config_error": error or "",
                "camera_panel_width": DEFAULT_CAMERA_PANEL_WIDTH,
                "auto_reconnect": DEFAULT_AUTO_RECONNECT,
                "reload_fluidd": False,
                "reconnect_camera": False,
            }
        return {
            "type": "config",
            "configured": True,
            "config_error": "",
            "printer_ip": settings.printer_ip,
            "fluidd_port": settings.fluidd_port,
            "camera_port": settings.camera_port,
            "fluidd_url": settings.fluidd_url,
            "camera_panel_width": settings.camera_panel_width,
            "auto_reconnect": settings.auto_reconnect,
            "reload_fluidd": reload_fluidd,
            "reconnect_camera": reconnect_camera,
        }

    def get_ui(self) -> str:
        """Return the self-contained split-screen HTML page for the tab.

        Never raises: OrcaSlicer permanently detaches a Pages capability if
        ``get_ui()`` throws an exception.
        """
        self._seed_default_config_on_ui_thread()
        return build_page_html()

    def _is_request_current(self, request_id: Any) -> bool:
        """Return whether ``request_id`` is still the latest active signaling request."""
        with self._lock:
            return self._latest_request_id == request_id and not self._unloaded.is_set()

    def _run_signaling_worker(
        self,
        settings: PluginSettings,
        offer_sdp: str,
        request_id: Any,
    ) -> None:
        """Execute Creality K2 Pro signaling off the UI thread and post result."""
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
            result = exchange_creality_sdp(settings, offer_sdp)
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
                f"[k2pro_camera_plugin] Unexpected signaling error: {exc}",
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
        """Handle messages sent by the page via ``window.orca.postMessage``.

        Runs synchronously on OrcaSlicer's wxWidgets UI thread: reads and
        validates config here, then offloads blocking network signaling to a
        daemon ``threading.Thread`` so OrcaSlicer never freezes.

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
            settings, error = self._read_config_on_ui_thread()
            reload_fluidd = bool(data.get("reload_fluidd", False))
            reconnect_camera = bool(data.get("reconnect_camera", True))
            self._safe_post_message(
                self._build_config_message(
                    settings,
                    error,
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

            settings, error = self._read_config_on_ui_thread()
            if settings is None:
                self._safe_post_message(
                    {
                        "type": "signaling_error",
                        "request_id": request_id,
                        "code": "config_error",
                        "message": error or "Stel eerst printer_ip in bij Plugins -> Config.",
                    }
                )
                return

            with self._lock:
                self._latest_request_id = request_id

            worker = threading.Thread(
                target=self._run_signaling_worker,
                args=(settings, offer_sdp, request_id),
                name="k2pro-webrtc-signaling",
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
class K2ProCameraPlugin(orca.base):
    """OrcaSlicer plugin package registering the K2 Pro Camera Pages capability."""

    def register_capabilities(self) -> None:
        """Declare minimal threading permission and register the Pages tab."""
        # Printer IP is configured by the user at runtime, so only background
        # threading (to keep the UI non-blocking) is declared upfront.
        orca.request_permissions(threading=True)
        orca.register_capability(K2ProCameraPage)
