#!/usr/bin/env python3
"""Standalone Creality K2 Pro local WebRTC signaling verifier (Round 1).

Serves a minimal local web page on ``127.0.0.1`` and proxies WebRTC SDP
offer/answer signaling to a Creality K2 Pro printer over HTTP on port 8000
(``POST /call/webrtc_local``) using only the Python standard library.

The printer IP is never hardcoded; supply it via ``--ip`` or the
``K2_PRINTER_IP`` environment variable.

Example:
    python tests/test_k2_webrtc.py --ip 192.168.1.50
"""

from __future__ import annotations

import argparse
import base64
import binascii
from dataclasses import dataclass
import html
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import os
import re
import socket
import sys
from typing import Any

LOGGER = logging.getLogger("k2pro_webrtc_verifier")

DEFAULT_CAMERA_PORT: int = 8000
DEFAULT_LISTEN_HOST: str = "127.0.0.1"
DEFAULT_LISTEN_PORT: int = 8765
DEFAULT_TIMEOUT_SECONDS: float = 5.0
SIGNALING_PATH: str = "/call/webrtc_local"
MAX_REQUEST_BYTES: int = 262_144
MAX_RESPONSE_BYTES: int = 1_048_576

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

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        """Initialize the signaling error with an HTTP status hint.

        Args:
            message: Human-readable diagnostic message.
            status_code: Suggested HTTP status code for local proxy responses.
        """
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class SignalingResult:
    """Structured outcome of a Creality K2 Pro SDP offer/answer exchange."""

    answer_sdp: str
    http_status: int
    detected_lan_ip: str | None
    rewritten_candidates: list[str]


def validate_host(host: str) -> str:
    """Validate and normalize a printer IPv4 address or RFC 1123 hostname.

    Rejects unspecified IPv4 (``0.0.0.0``), multicast/reserved IPv4 addresses,
    and hostnames whose final label is all-numeric (preventing malformed IPv4
    typos such as ``192.168.1.999`` from passing as hostnames per RFC 3696 §2).

    Args:
        host: Raw printer IP address or hostname string.

    Returns:
        Trimmed, validated host string.

    Raises:
        ValueError: If the host is empty, too long, or invalid.
    """
    if not isinstance(host, str):
        raise ValueError("Printer IP/hostname must be a string.")
    cleaned = host.strip()
    if not cleaned or len(cleaned) > 253:
        raise ValueError("Printer IP/hostname must be 1..253 characters.")
    try:
        ip_obj = ipaddress.IPv4Address(cleaned)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_reserved:
            raise ValueError(f"Unusable printer IPv4 address: {cleaned!r}.")
        return cleaned

    if not _HOSTNAME_RE.fullmatch(cleaned) or cleaned.rsplit(".", 1)[-1].isdigit():
        raise ValueError(
            f"Invalid printer IP/hostname: {cleaned!r}. "
            "Expected an IPv4 address (e.g. 192.168.1.50) or RFC 1123 hostname."
        )
    return cleaned


def validate_port(port: int) -> int:
    """Validate a TCP/UDP port number.

    Args:
        port: Port integer in the range 1..65535.

    Returns:
        The validated port integer.

    Raises:
        ValueError: If the port is not an int or falls outside 1..65535.
    """
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"Invalid port: {port!r}. Expected integer in 1..65535.")
    return port


def is_usable_lan_ip(candidate_ip: str, target_host: str = "") -> bool:
    """Check whether a detected IPv4 address is safe for SDP candidate rewriting.

    Rejects unspecified (``0.0.0.0``), multicast, reserved, loopback (unless
    ``target_host`` itself is loopback), and link-local (unless ``target_host``
    itself is link-local) addresses so mDNS candidates are never rewritten to
    an unroutable address.

    Args:
        candidate_ip: Detected local IPv4 string.
        target_host: Target printer IPv4/hostname used for loopback/link-local
            exception checks.

    Returns:
        ``True`` if ``candidate_ip`` is a usable IPv4 address, else ``False``.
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
    """Detect the local LAN IPv4 address routed toward the target printer.

    Uses a UDP socket ``connect()`` to query the OS kernel routing table. For
    IPv4 literals this sends zero network packets and reliably picks the right
    subnet NIC even when VPN, Docker, or VirtualBox virtual adapters exist.

    Args:
        target_host: Validated printer IPv4 address or hostname.
        target_port: Target printer signaling port (default 8000).

    Returns:
        The routed local IPv4 address string, or ``None`` if unavailable or
        unusable.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((target_host, target_port))
            local_ip = str(sock.getsockname()[0])
    except OSError as exc:
        LOGGER.warning("LAN IP detection failed for %s:%d: %s", target_host, target_port, exc)
        return None

    if not is_usable_lan_ip(local_ip, target_host):
        LOGGER.warning(
            "Ignoring unusable detected local IP %s for target %s",
            local_ip,
            target_host,
        )
        return None
    return local_ip


def rewrite_mdns_candidates(
    sdp: str, lan_ip: str | None
) -> tuple[str, list[str]]:
    """Rewrite browser ``.local`` mDNS ICE host candidates to a concrete LAN IP.

    Modern browsers obfuscate local host IPs as ``<uuid>.local`` in SDP offers.
    The K2 Pro's embedded WebRTC stack (``pear``) cannot reliably resolve mDNS
    hostnames, so only field index 4 (``<connection-address>``) of RFC 5245/8839
    ``a=candidate:`` lines is replaced when it matches a ``.local`` hostname.
    All other SDP lines (``c=``, ``o=``, ``raddr``, etc.) and original line
    endings are preserved untouched.

    Args:
        sdp: Raw WebRTC SDP offer string.
        lan_ip: Detected IPv4 LAN address, or ``None`` to leave SDP untouched.

    Returns:
        Tuple of ``(rewritten_sdp, rewritten_entries)`` where
        ``rewritten_entries`` lists human-readable descriptions of each rewrite.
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
            # RFC 5245 / 8839 candidate format:
            # foundation component transport priority connection-address port typ cand-type
            if (
                len(fields) >= 8
                and fields[6].lower() == "typ"
                and _MDNS_LOCAL_RE.fullmatch(fields[4])
            ):
                old_host = fields[4]
                fields[4] = lan_ip
                body = "a=candidate:" + " ".join(fields)
                rewrites.append(
                    f"{old_host} -> {lan_ip} ({fields[2]} port {fields[5]} typ {fields[7]})"
                )

        rewritten_lines.append(body + ending)

    return "".join(rewritten_lines), rewrites


def encode_creality_offer(offer_sdp: str) -> bytes:
    """Encode an SDP offer into Creality's Base64-wrapped JSON wire format.

    Creality K2 Pro firmware expects the HTTP POST body to be standard Base64
    encoding of UTF-8 JSON ``{"type":"offer","sdp":"..."}`` (verified against
    ``AlexxIT/go2rtc`` ``internal/webrtc/client_creality.go``).

    Args:
        offer_sdp: Complete SDP offer string including ICE candidates.

    Returns:
        Base64-encoded ASCII bytes ready for HTTP POST.

    Raises:
        ValueError: If ``offer_sdp`` is empty or not a string.
    """
    if not isinstance(offer_sdp, str) or not offer_sdp.strip():
        raise ValueError("Offer SDP must be a non-empty string.")
    payload = json.dumps(
        {"type": "offer", "sdp": offer_sdp},
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return base64.b64encode(payload)


def decode_creality_answer(raw_body: bytes) -> str:
    """Decode Creality's Base64-wrapped JSON signaling response into an SDP answer.

    Strips embedded ``\\r``/``\\n`` line breaks before strict Base64 decoding so
    line-wrapped firmware output is accepted (matching Go's
    ``base64.StdEncoding.DecodeString``) while still rejecting invalid bytes.

    Args:
        raw_body: Raw HTTP response body bytes from ``/call/webrtc_local``.

    Returns:
        Decoded SDP answer string starting with ``v=0``.

    Raises:
        CrealitySignalingError: If the response is empty, invalid Base64,
            invalid JSON, or missing a valid ``sdp`` field.
    """
    stripped = raw_body.strip()
    if not stripped:
        raise CrealitySignalingError(
            "Printer returned an empty signaling response. The K2 Pro camera "
            "stream slot may already be in use by Creality Print or Creality Cloud.",
            status_code=502,
        )

    compact = _BASE64_LINEBREAK_RE.sub(b"", stripped)
    try:
        decoded_bytes = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        preview = stripped[:120].decode("utf-8", errors="replace")
        raise CrealitySignalingError(
            f"Printer returned invalid Base64 signaling data ({exc}): {preview!r}. "
            "Check if another client (Creality Print / Creality Cloud) is holding the stream.",
            status_code=502,
        ) from exc

    try:
        decoded_text = decoded_bytes.decode("utf-8")
        payload: Any = json.loads(decoded_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CrealitySignalingError(
            f"Printer signaling response is not valid UTF-8 JSON: {exc}",
            status_code=502,
        ) from exc

    if not isinstance(payload, dict):
        raise CrealitySignalingError(
            f"Expected JSON object from printer signaling endpoint, got {type(payload).__name__}.",
            status_code=502,
        )

    sdp = payload.get("sdp")
    if not isinstance(sdp, str) or not sdp.strip().startswith("v=0"):
        raise CrealitySignalingError(
            "Printer signaling JSON does not contain a valid SDP answer. "
            "The camera stream may be busy (close Creality Print / Creality Cloud) or unavailable.",
            status_code=502,
        )
    return sdp


def exchange_creality_sdp(
    printer_ip: str,
    offer_sdp: str,
    *,
    camera_port: int = DEFAULT_CAMERA_PORT,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    lan_ip_override: str | None = None,
) -> SignalingResult:
    """Perform a full WebRTC SDP offer/answer exchange with a Creality K2 Pro.

    Args:
        printer_ip: Printer IPv4 address or hostname.
        offer_sdp: Complete browser SDP offer string.
        camera_port: Printer signaling port (default 8000).
        timeout: Socket/HTTP timeout in seconds (default 5.0).
        lan_ip_override: Optional explicit LAN IP (primarily for tests).

    Returns:
        ``SignalingResult`` containing the decoded SDP answer and diagnostics.

    Raises:
        ValueError: If host, port, timeout, or SDP inputs are invalid.
        CrealitySignalingError: On timeout, network failure, non-2xx HTTP
            status, or malformed Base64/JSON signaling response.
    """
    host = validate_host(printer_ip)
    port = validate_port(camera_port)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not (0.1 <= timeout <= 30.0):
        raise ValueError(f"Timeout must be between 0.1 and 30.0 seconds, got {timeout!r}.")

    lan_ip = lan_ip_override if lan_ip_override is not None else detect_lan_ip(host, port)
    rewritten_sdp, rewritten_candidates = rewrite_mdns_candidates(offer_sdp, lan_ip)
    encoded_offer = encode_creality_offer(rewritten_sdp)

    LOGGER.info(
        "POST http://%s:%d%s (lan_ip=%s, rewritten_candidates=%d, offer_b64_bytes=%d)",
        host,
        port,
        SIGNALING_PATH,
        lan_ip or "none",
        len(rewritten_candidates),
        len(encoded_offer),
    )
    for item in rewritten_candidates:
        LOGGER.info("  rewrote mDNS candidate: %s", item)

    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        # Creality firmware specifically expects the non-standard literal
        # "plain/text" Content-Type header (verified in AlexxIT/go2rtc).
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
    except TimeoutError as exc:
        raise CrealitySignalingError(
            f"Timed out after {timeout:.1f}s waiting for printer {host}:{port}. "
            "Verify the printer is powered on and reachable on this subnet.",
            status_code=504,
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise CrealitySignalingError(
            f"Could not reach printer signaling endpoint {host}:{port}: {exc}",
            status_code=502,
        ) from exc
    finally:
        conn.close()

    LOGGER.info("Printer HTTP response: %d %s (%d bytes)", status, reason, len(raw_body))

    if len(raw_body) > MAX_RESPONSE_BYTES:
        raise CrealitySignalingError(
            f"Printer signaling response exceeded {MAX_RESPONSE_BYTES} byte limit.",
            status_code=502,
        )

    if status < 200 or status >= 300:
        preview = raw_body[:200].decode("utf-8", errors="replace").strip()
        raise CrealitySignalingError(
            f"Printer signaling endpoint returned HTTP {status} {reason}"
            + (f": {preview}" if preview else ""),
            status_code=502,
        )

    answer_sdp = decode_creality_answer(raw_body)
    LOGGER.info("Decoded answer SDP (%d chars):\n%s", len(answer_sdp), answer_sdp.strip())

    return SignalingResult(
        answer_sdp=answer_sdp,
        http_status=status,
        detected_lan_ip=lan_ip,
        rewritten_candidates=rewritten_candidates,
    )


def build_test_page_html(printer_ip: str, camera_port: int) -> str:
    """Render the minimal browser WebRTC verification page.

    Args:
        printer_ip: Validated printer host shown in the header.
        camera_port: Validated printer camera port shown in the header.

    Returns:
        Complete self-contained HTML document.
    """
    safe_target = html.escape(f"{printer_ip}:{camera_port}", quote=True)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>K2 Pro WebRTC Protocol Verifier (Round 1)</title>
  <style>
    :root {{
      color-scheme: dark;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    }}
    body {{
      margin: 0;
      padding: 16px;
      background: #14161a;
      color: #e6e9ef;
    }}
    header {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 12px;
      margin-bottom: 12px;
    }}
    h1 {{
      font-size: 18px;
      margin: 0;
    }}
    .badge {{
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      background: #2b303b;
      color: #d0d6e2;
    }}
    .badge.ok {{ background: #1e4620; color: #9be7a0; }}
    .badge.warn {{ background: #4a3a14; color: #f6d365; }}
    .badge.err {{ background: #5a1e1e; color: #ff9c9c; }}
    button {{
      padding: 6px 12px;
      border-radius: 6px;
      border: 1px solid #3a4150;
      background: #222733;
      color: #eef1f7;
      cursor: pointer;
    }}
    button:hover {{ background: #2d3444; }}
    .layout {{
      display: grid;
      grid-template-columns: minmax(320px, 2fr) minmax(280px, 1fr);
      gap: 16px;
      align-items: start;
    }}
    @media (max-width: 900px) {{
      .layout {{ grid-template-columns: 1fr; }}
    }}
    video {{
      width: 100%;
      max-height: 70vh;
      background: #000;
      border: 1px solid #2e3440;
      border-radius: 8px;
    }}
    .stats {{
      margin-top: 8px;
      font-size: 13px;
      color: #aeb6c7;
    }}
    pre {{
      margin: 0;
      padding: 12px;
      background: #0d0f13;
      border: 1px solid #2a2f3a;
      border-radius: 8px;
      font-size: 12px;
      line-height: 1.45;
      max-height: 72vh;
      overflow: auto;
      white-space: pre-wrap;
      word-break: break-word;
    }}
  </style>
</head>
<body>
  <header>
    <h1>K2 Pro WebRTC Verifier ({safe_target})</h1>
    <span id="status" class="badge">Idle</span>
    <button id="btn-connect" type="button">Reconnect</button>
    <button id="btn-disconnect" type="button">Disconnect</button>
  </header>

  <div class="layout">
    <div>
      <video id="video" autoplay playsinline muted controls></video>
      <div id="stats" class="stats">Frames: 0 | Resolution: -</div>
    </div>
    <pre id="log"></pre>
  </div>

  <script>
    const videoEl = document.getElementById("video");
    const statusEl = document.getElementById("status");
    const statsEl = document.getElementById("stats");
    const logEl = document.getElementById("log");
    const btnConnect = document.getElementById("btn-connect");
    const btnDisconnect = document.getElementById("btn-disconnect");

    let activePc = null;
    let activeAbortController = null;
    let connectSeq = 0;
    let frameCount = 0;
    let frameCallbackId = null;

    function log(msg) {{
      const ts = new Date().toISOString().split("T")[1].replace("Z", "");
      logEl.textContent += `[${{ts}}] ${{msg}}\\n`;
      logEl.scrollTop = logEl.scrollHeight;
    }}

    function setStatus(text, level) {{
      statusEl.textContent = text;
      statusEl.className = "badge" + (level ? " " + level : "");
    }}

    function resetFrameCounter() {{
      frameCount = 0;
      if (frameCallbackId !== null && typeof videoEl.cancelVideoFrameCallback === "function") {{
        try {{ videoEl.cancelVideoFrameCallback(frameCallbackId); }} catch (_) {{}}
        frameCallbackId = null;
      }}
      statsEl.textContent = "Frames: 0 | Resolution: -";
    }}

    function startFrameCounter() {{
      resetFrameCounter();
      if (typeof videoEl.requestVideoFrameCallback === "function") {{
        const onFrame = () => {{
          frameCount += 1;
          statsEl.textContent = `Frames: ${{frameCount}} | Resolution: ${{videoEl.videoWidth}}x${{videoEl.videoHeight}}`;
          frameCallbackId = videoEl.requestVideoFrameCallback(onFrame);
        }};
        frameCallbackId = videoEl.requestVideoFrameCallback(onFrame);
      }} else {{
        videoEl.addEventListener("loadedmetadata", () => {{
          statsEl.textContent = `Resolution: ${{videoEl.videoWidth}}x${{videoEl.videoHeight}}`;
        }}, {{ once: true }});
      }}
    }}

    /**
     * Abort in-flight signaling/timers and close the active RTCPeerConnection
     * cleanly so the K2 Pro frees its stream slot immediately.
     */
    function cleanupPeerConnection(reason) {{
      resetFrameCounter();
      if (activeAbortController) {{
        try {{ activeAbortController.abort(); }} catch (_) {{}}
        activeAbortController = null;
      }}
      if (activePc) {{
        log(`Closing RTCPeerConnection (${{reason}})`);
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
        for (const track of videoEl.srcObject.getTracks()) {{
          try {{ track.stop(); }} catch (_) {{}}
        }}
        videoEl.srcObject = null;
      }}
    }}

    /**
     * Wait for complete ICE gathering (bounded to 3 seconds and cancellable
     * via AbortSignal) because Creality's /call/webrtc_local endpoint expects
     * a single complete SDP offer.
     */
    function waitForIceGathering(pc, timeoutMs, signal) {{
      if (pc.iceGatheringState === "complete" || (signal && signal.aborted)) {{
        return Promise.resolve();
      }}
      return new Promise((resolve) => {{
        let done = false;
        const finish = (why) => {{
          if (done) return;
          done = true;
          clearTimeout(timer);
          pc.removeEventListener("icegatheringstatechange", onState);
          if (signal) {{
            signal.removeEventListener("abort", onAbort);
          }}
          if (why !== "aborted") {{
            log(`ICE gathering finished: ${{why}} (state=${{pc.iceGatheringState}})`);
          }}
          resolve();
        }};
        const onState = () => {{
          log(`iceGatheringState -> ${{pc.iceGatheringState}}`);
          if (pc.iceGatheringState === "complete") {{
            finish("complete");
          }}
        }};
        const onAbort = () => finish("aborted");
        const timer = setTimeout(() => finish("timeout"), timeoutMs);
        pc.addEventListener("icegatheringstatechange", onState);
        if (signal) {{
          signal.addEventListener("abort", onAbort, {{ once: true }});
        }}
      }});
    }}

    /**
     * Establish a fresh recvonly video WebRTC session through the local proxy.
     */
    async function connect() {{
      const seq = ++connectSeq;
      cleanupPeerConnection("reconnect");
      const abortController = new AbortController();
      activeAbortController = abortController;
      setStatus("Gathering ICE...", "warn");
      log("=== Starting new WebRTC session ===");

      const pc = new RTCPeerConnection({{ iceServers: [] }});
      activePc = pc;

      pc.oniceconnectionstatechange = () => {{
        if (seq !== connectSeq) return;
        log(`iceConnectionState -> ${{pc.iceConnectionState}}`);
        if (pc.iceConnectionState === "connected" || pc.iceConnectionState === "completed") {{
          setStatus("Connected", "ok");
        }} else if (pc.iceConnectionState === "failed") {{
          setStatus("ICE failed", "err");
          cleanupPeerConnection("ice failed");
        }} else if (pc.iceConnectionState === "disconnected") {{
          setStatus("ICE disconnected", "err");
        }}
      }};

      pc.onconnectionstatechange = () => {{
        if (seq !== connectSeq) return;
        log(`connectionState -> ${{pc.connectionState}}`);
        if (pc.connectionState === "connected") {{
          setStatus("Live", "ok");
        }} else if (pc.connectionState === "failed") {{
          setStatus("Connection Failed", "err");
          cleanupPeerConnection("connection failed");
        }}
      }};

      pc.ontrack = (event) => {{
        if (seq !== connectSeq) return;
        log(`Received remote track: kind=${{event.track.kind}} id=${{event.track.id}}`);
        const stream = event.streams && event.streams[0] ? event.streams[0] : new MediaStream([event.track]);
        videoEl.srcObject = stream;
        startFrameCounter();
        videoEl.play().catch((err) => log(`video.play() warning: ${{err}}`));
      }};

      try {{
        pc.addTransceiver("video", {{ direction: "recvonly" }});
        const offer = await pc.createOffer();
        if (seq !== connectSeq) return;
        await pc.setLocalDescription(offer);
        await waitForIceGathering(pc, 3000, abortController.signal);

        if (seq !== connectSeq || abortController.signal.aborted) return;
        const localSdp = pc.localDescription ? pc.localDescription.sdp : "";
        log(`Local offer SDP ready (${{localSdp.length}} chars). Sending to local proxy...`);
        setStatus("Signaling...", "warn");

        const resp = await fetch("/api/offer", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ sdp: localSdp }}),
          signal: abortController.signal
        }});
        const data = await resp.json();
        if (seq !== connectSeq) return;

        if (!resp.ok || !data.ok) {{
          throw new Error(data.error || `Proxy HTTP ${{resp.status}}`);
        }}

        log(`Proxy HTTP 200 | Printer HTTP ${{data.http_status}} | LAN IP: ${{data.detected_lan_ip || "none"}}`);
        if (Array.isArray(data.rewritten_candidates) && data.rewritten_candidates.length > 0) {{
          for (const line of data.rewritten_candidates) {{
            log(`  Rewrote ICE candidate: ${{line}}`);
          }}
        }} else {{
          log("  No .local mDNS candidates needed rewriting.");
        }}
        log(`Answer SDP received (${{data.sdp.length}} chars). Applying setRemoteDescription...`);

        await pc.setRemoteDescription({{ type: "answer", sdp: data.sdp }});
        if (seq !== connectSeq) return;
        log("setRemoteDescription succeeded. Waiting for ICE + video frames...");
        setStatus("Connecting...", "warn");
      }} catch (err) {{
        if (seq !== connectSeq || (err && err.name === "AbortError")) return;
        log(`ERROR: ${{err && err.message ? err.message : String(err)}}`);
        setStatus("Error", "err");
        cleanupPeerConnection("error");
      }}
    }}

    btnConnect.addEventListener("click", () => {{ connect(); }});
    btnDisconnect.addEventListener("click", () => {{
      connectSeq += 1;
      cleanupPeerConnection("user disconnect");
      setStatus("Disconnected", "");
    }});
    window.addEventListener("beforeunload", () => {{
      connectSeq += 1;
      cleanupPeerConnection("beforeunload");
    }});
    window.addEventListener("pagehide", () => {{
      connectSeq += 1;
      cleanupPeerConnection("pagehide");
    }});

    connect();
  </script>
</body>
</html>
"""


class VerifierHTTPServer(ThreadingHTTPServer):
    """Multi-threaded local HTTP server with clean daemon thread shutdown."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        printer_ip: str,
        camera_port: int,
        timeout: float,
    ) -> None:
        """Initialize the verifier HTTP server.

        Args:
            server_address: Local ``(host, port)`` bind tuple.
            printer_ip: Validated Creality K2 Pro IP/hostname.
            camera_port: Validated Creality signaling port.
            timeout: Upstream signaling timeout in seconds.
        """
        self.printer_ip = validate_host(printer_ip)
        self.camera_port = validate_port(camera_port)
        self.upstream_timeout = timeout
        super().__init__(server_address, VerifierRequestHandler)


class VerifierRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler serving the test UI and proxying ``/api/offer``."""

    server: VerifierHTTPServer

    def setup(self) -> None:
        """Apply a bounded per-connection socket timeout before reading headers.

        Prevents idle browser pre-connect sockets or slow/partial POST bodies
        from pinning handler threads indefinitely.
        """
        self.timeout = max(10.0, float(self.server.upstream_timeout) + 5.0)
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:
        """Route stdlib HTTP request logs through the module logger."""
        LOGGER.info("HTTP %s - %s", self.address_string(), format % args)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
    ) -> None:
        """Send an HTTP response with explicit length and no-store cache headers."""
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError) as exc:
            # Browser may abort an in-flight fetch on reconnect or tab close.
            LOGGER.debug("Client disconnected while writing response: %s", exc)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        """Serialize a dict as UTF-8 JSON and send it."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def do_GET(self) -> None:
        """Serve the self-contained WebRTC test page on ``/``."""
        if self.path not in ("/", "/index.html"):
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        page = build_test_page_html(self.server.printer_ip, self.server.camera_port)
        self._send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def do_POST(self) -> None:
        """Proxy a browser SDP offer to the K2 Pro printer on ``/api/offer``."""
        if self.path != "/api/offer":
            self._send_json(404, {"ok": False, "error": "Not found"})
            return

        # Requiring application/json ensures cross-origin browser requests must
        # pass CORS preflight rather than firing as simple text/plain POSTs.
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._send_json(
                415,
                {"ok": False, "error": "Content-Type must be application/json."},
            )
            return

        content_length_raw = self.headers.get("Content-Length", "0")
        try:
            content_length = int(content_length_raw)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length header."})
            return

        if content_length <= 0 or content_length > MAX_REQUEST_BYTES:
            self._send_json(
                400,
                {
                    "ok": False,
                    "error": f"Request body size must be 1..{MAX_REQUEST_BYTES} bytes.",
                },
            )
            return

        try:
            raw_body = self.rfile.read(content_length)
        except TimeoutError:
            self._send_json(408, {"ok": False, "error": "Timed out reading request body."})
            return
        except OSError as exc:
            LOGGER.debug("Client read error on /api/offer: %s", exc)
            return

        if len(raw_body) != content_length:
            self._send_json(400, {"ok": False, "error": "Truncated request body."})
            return

        try:
            body_json: Any = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"ok": False, "error": f"Malformed JSON body: {exc}"})
            return

        if not isinstance(body_json, dict) or not isinstance(body_json.get("sdp"), str):
            self._send_json(
                400,
                {"ok": False, "error": "Request JSON must be an object with string field 'sdp'."},
            )
            return

        try:
            result = exchange_creality_sdp(
                self.server.printer_ip,
                body_json["sdp"],
                camera_port=self.server.camera_port,
                timeout=self.server.upstream_timeout,
            )
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except CrealitySignalingError as exc:
            LOGGER.error("Signaling error: %s", exc)
            self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
            return

        self._send_json(
            200,
            {
                "ok": True,
                "sdp": result.answer_sdp,
                "http_status": result.http_status,
                "detected_lan_ip": result.detected_lan_ip,
                "rewritten_candidates": result.rewritten_candidates,
            },
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the standalone verifier.

    Args:
        argv: Optional explicit argument list (defaults to ``sys.argv[1:]``).

    Returns:
        Parsed ``argparse.Namespace``.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Standalone Creality K2 Pro WebRTC signaling verifier. "
            "Set printer IP via --ip or K2_PRINTER_IP (e.g. 192.168.1.50)."
        )
    )
    parser.add_argument(
        "--ip",
        default=os.environ.get("K2_PRINTER_IP", ""),
        help="Printer IPv4 address or hostname (or set K2_PRINTER_IP).",
    )
    parser.add_argument(
        "--camera-port",
        type=int,
        default=DEFAULT_CAMERA_PORT,
        help=f"Printer WebRTC signaling port (default: {DEFAULT_CAMERA_PORT}).",
    )
    parser.add_argument(
        "--listen-port",
        type=int,
        default=DEFAULT_LISTEN_PORT,
        help=f"Local 127.0.0.1 web server port (default: {DEFAULT_LISTEN_PORT}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Upstream HTTP timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the local WebRTC verification server until interrupted.

    Args:
        argv: Optional CLI argument list.

    Returns:
        Process exit code (0 on clean shutdown, 2 on invalid arguments).
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    args = parse_args(argv)
    try:
        printer_ip = validate_host(args.ip)
        camera_port = validate_port(args.camera_port)
        listen_port = validate_port(args.listen_port)
        if not (0.1 <= args.timeout <= 30.0):
            raise ValueError("Timeout must be between 0.1 and 30.0 seconds.")
    except ValueError as exc:
        LOGGER.error(
            "%s\nUsage example: python tests/test_k2_webrtc.py --ip 192.168.1.50",
            exc,
        )
        return 2

    lan_ip = detect_lan_ip(printer_ip, camera_port)
    LOGGER.info(
        "Target printer: http://%s:%d%s (detected local LAN IP: %s)",
        printer_ip,
        camera_port,
        SIGNALING_PATH,
        lan_ip or "none",
    )

    server = VerifierHTTPServer(
        (DEFAULT_LISTEN_HOST, listen_port),
        printer_ip=printer_ip,
        camera_port=camera_port,
        timeout=args.timeout,
    )
    url = f"http://{DEFAULT_LISTEN_HOST}:{listen_port}/"
    LOGGER.info("Local verifier listening on %s (Ctrl+C to stop)", url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("Shutting down verifier server...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
