# Creality Local WebRTC Signaling Protocol (K2 / Hi) (`PROTOCOL.md`)

Technical reference for the local WebRTC camera signaling protocol exposed by stock Creality firmware (no root access required), verified against `AlexxIT/go2rtc` (`internal/webrtc/client_creality.go`) and validated live on Creality K2 Pro hardware (protocol-compatible with K2, K2 Plus, and Creality Hi).

---

## 1. Transport & Endpoint

- **Method:** `POST`
- **URL:** `http://<printer_ip>:8000/call/webrtc_local` (port `8000` by default)
- **Required Header:** `Content-Type: plain/text`
  - **Note:** Literally `plain/text`, not standard `text/plain` or `application/json`.
- **Timeout:** `5.0` seconds recommended.
- **Signaling Model:** Single-shot HTTP offer/answer exchange (no trickle-ICE HTTP candidate endpoint). The client MUST wait for ICE gathering completion (`iceGatheringState === "complete"`, with a bounded fallback timeout such as 3 seconds) before sending the POST request.

---

## 2. Wire Format (Base64-Wrapped UTF-8 JSON)

### Request Body
1. Construct a JSON object:
   ```json
   {
     "type": "offer",
     "sdp": "v=0\r\n..."
   }
   ```
2. UTF-8 encode the JSON string and encode it with standard Base64 (`RFC 4648`).
3. Send the resulting ASCII Base64 bytes as the raw HTTP `POST` body with `Content-Type: plain/text`.

### Response Body
1. On success (`HTTP 200 OK`), the printer returns standard Base64-encoded UTF-8 JSON (strip surrounding whitespace and any embedded `\r`/`\n` line wraps before decoding):
   ```json
   {
     "type": "answer",
     "sdp": "v=0\r\n..."
   }
   ```
2. Extract `"sdp"` and validate that it is a non-empty string starting with `v=0`.
3. Typical K2 Pro answer SDP characteristics (observed live and matching `AlexxIT/go2rtc`'s `client_creality_test.go`):
   - Video-only H.264 (`m=video 9 UDP/TLS/RTP/SAVPF 96 120` or `96 98`, `a=rtpmap:... H264/90000`)
   - Direction: `a=sendonly` (client offers `recvonly` video transceiver, no audio)
   - Embedded WebRTC library: `a=ssrc:1 cname:pear`, `a=setup:passive`
   - Host candidates: UDP host + TCP active/passive host on `<printer_ip>`
   - Chromium / Edge WebView2 (`libwebrtc`) natively accepts the printer's `a=fmtp:... x-google-max-bitrate=...` attributes without SDP stripping (unlike Go's `pion/webrtc` in `go2rtc`).

---

## 3. LAN IP Detection & mDNS `.local` Candidate Rewriting

### Why Rewriting Is Needed
Modern Chromium/Edge browsers conceal local LAN IPv4 addresses in ICE host candidates using mDNS obfuscation when no microphone/camera permission is granted:

```sdp
a=candidate:1 1 udp 2113937151 abcdef12-3456-7890-abcd-ef1234567890.local 54321 typ host generation 0
```

The K2 Pro's embedded WebRTC agent (`pear`) cannot reliably resolve browser mDNS `.local` hostnames, which can cause ICE connectivity checks to fail.

### Route-Accurate LAN IP Detection
- **In `creality_webrtc_camera_plugin.py`:** Open `http.client.HTTPConnection(printer_host, camera_port, timeout=5.0)` and call `conn.connect()` first. Once connected, `conn.sock.getsockname()[0]` returns the exact local interface IPv4 address selected by the OS routing table for that printer — even with VPN, Docker, or VirtualBox virtual adapters active — without opening a second socket and while keeping OrcaSlicer's Audit Hook to a single host prompt. When the printer itself is configured via an mDNS hostname (e.g. `creality-hi.local`), the fallback resolves the hostname to IPv4 via `socket.getaddrinfo(..., AF_INET, SOCK_DGRAM)` before the packet-less UDP route lookup.
- **In `tests/test_k2_webrtc.py` (and fallback):** Open an IPv4 UDP socket (`AF_INET, SOCK_DGRAM`), call `sock.connect((printer_ip, camera_port))` (which performs only a kernel routing lookup and sends zero packets for IPv4 literals), and read `sock.getsockname()[0]`.
- **Safety Filter:** Never rewrite to `0.0.0.0`, multicast, reserved, loopback (unless targeting loopback), or link-local (unless targeting link-local) addresses.

### Strict RFC 5245 / RFC 8839 Candidate Rewrite Rule
1. Process the offer SDP line-by-line, preserving original line endings (`\r\n`, `\n`, or `\r`).
2. Inspect **only** lines beginning with `a=candidate:`.
3. Split the candidate value on spaces and require `len(fields) >= 8` and `fields[6].lower() == "typ"`:
   ```text
   <foundation> <component> <transport> <priority> <connection-address> <port> typ <cand-type> ...
        0            1           2           3              4             5    6        7
   ```
4. Replace **only** field index `4` (`<connection-address>`) with the detected IPv4 LAN IP if and only if field `4` matches a valid `*.local` mDNS hostname token (case-insensitive).
5. Never alter `c=`, `o=`, `raddr`, or any non-candidate SDP line.

---

## 4. Failure Modes & Stream Slot Contention

- **Busy camera slot:** Creality printers running the local `webrtc_local` daemon support only a limited number of concurrent local WebRTC sessions. If Creality Print, the Creality Cloud app, or a leaked browser `RTCPeerConnection` still holds the slot, `/call/webrtc_local` may return an empty body, non-Base64 text, missing `"sdp"`, or an HTTP 5xx error.
- **Mitigation:** Always close `RTCPeerConnection` and stop media tracks on reconnect, tab hide (`visibilitychange`), and unload (`beforeunload` / `pagehide`), and surface an actionable hint asking the user to close competing Creality clients.

---

## 5. Creality Model Notes (K2 Series, Creality Hi & K1C 2025)

- **Verified on real hardware:** **Creality K2 Pro** (Fluidd on `:4408`, WebRTC signaling on `:8000/call/webrtc_local`).
- **Protocol-compatible (same stack, community testing welcome):** **Creality K2**, **Creality K2 Plus (incl. Combo)**, and **Creality Hi / Hi Combo** expose the same Fluidd `:4408` + `:8000/call/webrtc_local` architecture (and `creality_webrtc_camera_plugin.py` makes `fluidd_port`, `camera_port`, and `webrtc_path` configurable).
- **Experimental — Creality K1C (2025 revision):** Uses the same `:8000/call/webrtc_local` signaling endpoint, though `AlexxIT/go2rtc` documents an RTP payload-type / SDP negotiation quirk on certain K1C (2025) firmware builds (`client_creality.go`). Community test reports are welcome before marking it verified.
- **Out of scope — Legacy K1 / K1C (2024) / K1 Max / K1 SE:** Use standard MJPEG HTTP streams (`:8080` / `:4409`) rather than `webrtc_local`.
