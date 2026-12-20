# Creality K2 Pro Camera + Fluidd for OrcaSlicer

A self-contained, single-file Python plugin (`k2pro_camera_plugin.py`) for **OrcaSlicer 2.5.4+** that adds a native main-window tab (`Pages` capability) combining **Fluidd** on the left and the **live Creality K2 Pro WebRTC camera stream** on the right — with **zero external tools** (`go2rtc` not required), **no root access on the printer**, and **zero pip dependencies** (Python standard library only).

## Features

- **Single-file standalone plugin** (`k2pro_camera_plugin.py`) with PEP 723 inline script metadata (`dependencies = []`, compatible with OrcaSlicer 2.5.4's bundled CPython `3.12.13`).
- **Responsive split-screen tab** with Fluidd (`http://<printer_ip>:4408/`) on the left and native WebRTC H.264 video on the right.
- **Zero cross-origin browser requests to port `8000`:** All WebRTC SDP signaling runs through OrcaSlicer's `window.orca` JS-to-Python bridge on a non-blocking background worker thread.
- **Automatic mDNS `.local` candidate rewriting:** Extracts the kernel-routed local LAN IP from the connected printer socket and rewrites browser `.local` host candidates on `a=candidate:` lines so the K2 Pro's embedded WebRTC agent (`pear`) connects reliably even with VPN, Docker, or VirtualBox adapters active.
- **Theme-aware UI & stream cleanup:** Follows OrcaSlicer's light/dark theme (`--orca-*` CSS variables), supports resizing or collapsing the camera pane, and cleanly closes `RTCPeerConnection` on reconnect, tab switch (`visibilitychange`), and unload so the K2 Pro's camera slot stays free.

## Architecture

```mermaid
sequenceDiagram
    participant WV as OrcaSlicer WebView (Pages Tab)
    participant PY as Python Plugin (UI Thread + Worker)
    participant K2 as Creality K2 Pro (LAN)

    WV->>PY: window.orca.postMessage({type: "ready"})
    PY-->>WV: post_message({type: "config", fluidd_url, camera_port, ...})
    WV->>K2: iframe GET http://<printer_ip>:4408/ (Fluidd)

    Note over WV: RTCPeerConnection (recvonly video)<br/>Create SDP offer + wait for ICE gathering
    WV->>PY: window.orca.postMessage({type: "webrtc_offer", request_id, sdp})
    Note over PY: UI thread validates config -> spawns daemon worker thread
    PY->>K2: TCP connect() to <printer_ip>:8000 (1 Audit Hook prompt)
    Note over PY: Read local LAN IP from conn.sock.getsockname()[0]<br/>Rewrite .local in a=candidate: lines -> Base64 JSON offer
    PY->>K2: POST /call/webrtc_local (Content-Type: plain/text)
    K2-->>PY: 200 OK (Base64 JSON SDP answer)
    PY-->>WV: post_message({type: "signaling_answer", request_id, sdp})
    Note over WV: pc.setRemoteDescription(answer)
    K2-->>WV: Direct LAN WebRTC H.264 RTP video stream
```

For full wire-format details, see [docs/PROTOCOL.md](docs/PROTOCOL.md) and [docs/SPEC_CONTRACT.md](docs/SPEC_CONTRACT.md).

## Installation (OrcaSlicer 2.5.4+)

1. Download **`k2pro_camera_plugin.py`** (from the repository root or the GitHub Release asset).
2. In OrcaSlicer, open **File → Plugins**.
3. Click the **dropdown arrow** next to **Browse plugins** and choose **Install local plugin**.
4. Select `k2pro_camera_plugin.py`.
5. Check the **Activate** checkbox next to **Creality K2 Pro Camera**.
   - OrcaSlicer's Audit Hook will show a one-time permission prompt asking to allow background **threading** (so camera signaling never freezes the UI). Click **Yes**.
6. **Expand** the **Creality K2 Pro Camera** row and ensure the **`K2 Pro Camera`** (`Pages`) capability checkbox is enabled.
7. Select the plugin, open the **Config** tab, select the **`K2 Pro Camera`** capability, and set your printer's IP address (see [Configuration](#configuration) below), then click **Save**.
   - If the JSON editor initially shows `{}`, click **Restore defaults** (or open the **K2 Pro Camera** tab once) to populate all keys.
8. Open the new **K2 Pro Camera** tab in OrcaSlicer's top tab bar.
   - On the very first camera connection, OrcaSlicer's Audit Hook will display a one-time network permission prompt for your printer's IP address. Click **Yes**, then click **Herverbind** in the tab toolbar.

## Configuration

Configure the **`K2 Pro Camera`** capability under **File → Plugins → Creality K2 Pro Camera → Config**:

```json
{
  "printer_ip": "192.168.1.50",
  "fluidd_port": 4408,
  "camera_port": 8000,
  "camera_panel_width": 42,
  "auto_reconnect": true
}
```

| Key | Type | Default | Description |
|---|---|---|---|
| `printer_ip` | `string` | `""` | IPv4 address (e.g. `192.168.1.50`) or RFC 1123 hostname of your Creality K2 Pro (no `http://`, port, or path). |
| `fluidd_port` | `integer` | `4408` | HTTP port where Fluidd is served on the printer (`1..65535`). |
| `camera_port` | `integer` | `8000` | HTTP port for Creality's local WebRTC signaling endpoint (`1..65535`). |
| `camera_panel_width` | `integer` | `42` | Initial right-hand camera pane width percentage (`20..80`). Can also be adjusted live via the toolbar slider. |
| `auto_reconnect` | `boolean` | `true` | Automatically retry once after a transient ICE/connection drop (`true` or `false`). |

## Troubleshooting

- **Dark / black video image while status says `Live`:**
  Turn on the K2 Pro's chamber LED lighting inside Fluidd (or on the printer touchscreen). The K2 Pro camera has no infrared night vision.
- **Stream busy / empty response / `HTTP 503`:**
  The K2 Pro has a limited local WebRTC stream slot. Close **Creality Print** and the **Creality Cloud** mobile app (or any other open camera viewer), wait 2–3 seconds, and click **Herverbind**.
- **Audit Hook permission dialog on first connect:**
  OrcaSlicer's CPython Audit Hook runs off-main-thread network prompts asynchronously (failing closed on the first ungranted attempt). Click **Yes** in OrcaSlicer's permission dialog, then click **Herverbind**. Your approval is remembered per plugin until you reinstall or update it.
- **Links opening outside Fluidd:**
  Avoid clicking external links inside Fluidd that open in a new window (`target="_blank"`), as OrcaSlicer's `PluginPage` loads new-window URLs into the top-level tab. If that happens, disable and re-enable the capability or reload OrcaSlicer.
- **Where to find error logs:**
  1. Check the **Diagnostics** tab in **File → Plugins → Creality K2 Pro Camera**.
  2. Check Python tracebacks in OrcaSlicer's data directory:
     `data_dir()/log/python_*.log` (on Windows typically `%APPDATA%\OrcaSlicer\log\python_*.log`).

## Development & Testing

All tests use only the Python standard library (Python `3.12+` / `3.14`):

```powershell
# Run Round 1 protocol unit tests
python -m unittest discover -s tests -p "test_protocol_unit.py" -v

# Run Round 2 full 7-part plugin harness (includes standalone isolation test)
python -m unittest discover -s tests -p "test_plugin_harness.py" -v

# Run all automated tests
python -m unittest discover -s tests -v
```

### Standalone Live Protocol Verifier (No OrcaSlicer Required)

To verify your K2 Pro's WebRTC stream directly in a regular browser before installing the plugin:

```powershell
python tests/test_k2_webrtc.py --ip 192.168.1.50
# Or via environment variable:
$env:K2_PRINTER_IP = "192.168.1.50"
python tests/test_k2_webrtc.py
```

Then open `http://127.0.0.1:8765/` in your browser.

## Repository Structure

```text
orca-k2pro-camera/
├── k2pro_camera_plugin.py        # Standalone single-file OrcaSlicer plugin
├── tests/
│   ├── __init__.py               # Test package marker
│   ├── test_k2_webrtc.py         # Standalone Round 1 live protocol verifier
│   ├── test_protocol_unit.py     # Protocol unit tests (mDNS, Base64, HTTP, proxy)
│   └── test_plugin_harness.py    # 7-part OrcaSlicer plugin harness & isolation tests
├── docs/
│   ├── SPEC_CONTRACT.md          # Source-verified OrcaSlicer v2.5.4 & go2rtc contract
│   ├── PROTOCOL.md               # Creality K2 Pro WebRTC signaling reference
│   └── REVIEW_REPORT.md          # Independent four-eyes audit log
├── README.md
├── CHANGELOG.md
├── LICENSE
└── .gitignore
```

## License

MIT License — see `LICENSE`.
