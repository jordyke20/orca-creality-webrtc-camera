# Creality WebRTC Camera + Fluidd for OrcaSlicer (`v2.0.1`)
<img width="1209" height="672" alt="image" src="https://github.com/user-attachments/assets/c48e3906-4bf1-45a4-a039-05c286cedb94" />

A self-contained, single-file Python plugin (`creality_webrtc_camera_plugin.py`) for **OrcaSlicer 2.5.4+** that displays **Fluidd** on the left and the **live local Creality WebRTC camera stream** on the right — directly inside OrcaSlicer's standard **Device tab** (while keeping native Klipper/Moonraker G-code upload & printing 100% intact) **and/or** an optional **`Creality Camera` Pages tab**.

> **Disclaimer:** This is an **unofficial community plugin** and is **not affiliated with, endorsed by, or supported by Creality or OrcaSlicer**.

- **Zero external tools** (`go2rtc` not required)
- **No root access on the printer**
- **Zero pip dependencies** (Python standard library only, compatible with OrcaSlicer 2.5.4's bundled CPython `3.12.13`)
- **Automatic printer IP / `.local` hostname detection** from your active OrcaSlicer printer profile

---

## Platform & Printer Compatibility

### Operating System & WebView Scope
- **Verified on real hardware:** **Windows 11 (Microsoft Edge WebView2) + OrcaSlicer `2.5.4` + Creality K2 Pro**
- **macOS & Linux (WebKit):** Not yet physically tested by the author — community test reports via the [Hardware & OS Compatibility issue template](.github/ISSUE_TEMPLATE/hardware_compatibility.yml) are very welcome!

### Creality Printer Models

| Printer Model | Status | Notes |
|---|---|---|
| **Creality K2 Pro** | **Verified on real hardware** | Tested end-to-end on Windows 11 with OrcaSlicer `2.5.4` (Fluidd `:4408` + WebRTC `:8000/call/webrtc_local`). |
| **Creality K2** | *Protocol-compatible — community testing welcome* | Uses the same Fluidd `:4408` + `:8000/call/webrtc_local` stack; not yet physically tested by the author. |
| **Creality K2 Plus (incl. Combo)** | *Protocol-compatible — community testing welcome* | Uses the same Fluidd `:4408` + `:8000/call/webrtc_local` stack; not yet physically tested by the author. |
| **Creality Hi / Hi Combo** | *Protocol-compatible — community testing welcome* | Uses the same Fluidd `:4408` + `:8000/call/webrtc_local` stack (including `.local` mDNS hostnames such as `creality-hi.local:4408`); not yet physically tested by the author. |
| **Creality K1C (2025 revision)** | *Experimental — community verification needed* | Uses `:8000/call/webrtc_local`, though some firmware builds exhibit an RTP payload-type / SDP quirk documented in `go2rtc`. Feedback welcome! |
| **Legacy K1 / K1C (2024) / K1 Max / K1 SE** | **Not supported (out of scope)** | Older K1-series printers serve standard MJPEG streams (`:8080` / `:4409`), which OrcaSlicer & Fluidd already support natively without WebRTC signaling. |

> **Have a K2, K2 Plus, Creality Hi, K1C (2025), or macOS/Linux setup?** Please open a report using our [Hardware & OS Compatibility template](.github/ISSUE_TEMPLATE/hardware_compatibility.yml) with your printer model, firmware version, OS, and outcome so we can expand this compatibility matrix!

---

## Key Features

- **Standard OrcaSlicer Device tab integration:** Runs a hardened, `127.0.0.1`-only local HTTP server (default `http://127.0.0.1:18408/`) that you enter once into OrcaSlicer's Wi-Fi → **Device UI** field. Native Klipper/Moonraker **Hostname/IP** (`print_host`) upload & print stays completely untouched.
- **Automatic printer-host detection + multi-printer support:**
  - Automatically reads `print_host` from OrcaSlicer's active printer preset (`192.168.1.50`, `192.168.1.50:4408`, `http://192.168.1.50:4408/`, `creality-hi.local:4408`, `k2plus.local`) and follows preset switches live.
  - Supports multiple Creality printers simultaneously via explicit `?host=<ip_or_local:port>` query overrides in each printer profile's **Device UI** URL.
  - `printer_ip` in plugin **Config** remains available as an optional manual override.
- **Optional `Creality Camera` Pages tab:** Uses OrcaSlicer's native `window.orca.postMessage` bridge. You can uncheck the `Creality Camera` Pages capability if you only want the standard **Device** tab (see note under [Device Tab Setup](#device-tab-setup)).
- **Hardened loopback security:** Strict `127.0.0.1`-only bind, Windows `SO_REUSEADDR` disabled (`allow_reuse_address = False`), DNS-rebinding `Host` check, same-origin `Origin` + Fetch Metadata + anti-framing headers (`X-Frame-Options: DENY`, `CSP: frame-ancestors 'none'`), per-session CSRF token on `POST /api/offer`, SSRF LAN-only `?host=` & post-connect RFC 1918 peer validation, and zero HTTP header logging (`X-API-Key` safe).
- **Automatic mDNS `.local` candidate rewriting & stream cleanup:** Extracts the kernel-routed local LAN IP from the connected printer socket (even with VPN/Docker/VirtualBox adapters active) and closes `RTCPeerConnection` cleanly on reconnect, panel collapse, tab switch (`visibilitychange`), and unload.

---

## Architecture

```mermaid
sequenceDiagram
    participant DEV as OrcaSlicer Device Tab<br/>(http://127.0.0.1:18408/)
    participant PAG as Optional Pages Tab<br/>(Creality Camera)
    participant PY as creality_webrtc_camera_plugin.py<br/>(UI Thread + 127.0.0.1 Server + Worker)
    participant PRN as Creality Printer (LAN)<br/>Fluidd :4408 & WebRTC :8000

    Note over PY: UI hooks sync active print_host + Config<br/>and mirror validated state to storage/settings.json
    DEV->>PY: GET / & GET /api/state (same-origin, 127.0.0.1)
    PY-->>DEV: Split-screen HTML + active target (Auto / Config / ?host=)
    PAG->>PY: window.orca.postMessage({type: "ready"})
    PY-->>PAG: post_message({type: "config", fluidd_url, ...})

    DEV->>PRN: iframe GET http://<printer_host>:<fluidd_port>/ (Fluidd)
    PAG->>PRN: iframe GET http://<printer_host>:<fluidd_port>/ (Fluidd)

    Note over DEV,PAG: RTCPeerConnection (recvonly video)<br/>Create SDP offer + wait for ICE gathering
    DEV->>PY: POST /api/offer (X-Session-Token + plain headers)
    PAG->>PY: window.orca.postMessage({type: "webrtc_offer", sdp})
    PY->>PRN: TCP connect() to <printer_host>:8000 (1 Audit Hook prompt)
    Note over PY: Verify RFC 1918 peer (for ?host=), read local LAN IP,<br/>rewrite .local in a=candidate: lines -> Base64 JSON offer
    PY->>PRN: POST /call/webrtc_local (Content-Type: plain/text)
    PRN-->>PY: 200 OK (Base64 JSON SDP answer)
    PY-->>DEV: 200 OK ({ok: true, sdp})
    PY-->>PAG: post_message({type: "signaling_answer", sdp})
    PRN-->>DEV: Direct LAN WebRTC H.264 RTP video stream
    PRN-->>PAG: Direct LAN WebRTC H.264 RTP video stream
```

Native G-code upload and printing continue directly from OrcaSlicer to your printer's configured Klipper/Moonraker `print_host` (`:4408`) with zero plugin involvement.

For full wire-format and OrcaSlicer API details, see [docs/PROTOCOL.md](docs/PROTOCOL.md), [docs/SPEC_CONTRACT.md](docs/SPEC_CONTRACT.md), and [docs/V2_ARCHITECTURE_OPTIONS.md](docs/V2_ARCHITECTURE_OPTIONS.md).

---

## Installation (OrcaSlicer 2.5.4+)

1. Download **`creality_webrtc_camera_plugin.py`** from the repository root or the latest GitHub Release assets.
2. In OrcaSlicer, open **File → Plugins**.
3. Click the **dropdown arrow** next to **Browse plugins** and choose **Install local plugin**.
4. Select `creality_webrtc_camera_plugin.py`.
5. Check the **Activate** checkbox next to **Creality WebRTC Camera (K2 / Hi)**.
   - OrcaSlicer's Audit Hook will show **one combined load-time permission prompt** requesting background **threading** and local loopback networking (`http://127.0.0.1`) for the Device-UI server. Click **Yes**.
6. **Expand** the **Creality WebRTC Camera (K2 / Hi)** row and verify that **`Creality Camera`** is enabled.
7. Make sure your Creality printer profile in OrcaSlicer has its **Hostname, IP or URL** configured via the **Wi-Fi icon** next to your printer (e.g. `192.168.1.50:4408` or `creality-hi.local:4408`, Host Type: **Octo/Klipper**).
   - With `printer_ip` left empty (`""`, the default), the plugin picks up your active printer automatically!

---

## Device Tab Setup

To view Fluidd + live WebRTC camera directly inside OrcaSlicer's standard **Device** tab while keeping Klipper/Moonraker upload & print intact:

1. In OrcaSlicer's **Prepare** tab, click the **Wi-Fi icon** next to your printer preset (*Physical Printer / Connection*).
2. Keep **Host Type** set to **Octo/Klipper** and keep **Hostname, IP or URL** set to your printer (e.g. `192.168.1.50:4408` or `creality-hi.local:4408`).
3. In the **Device UI** field (below Hostname/IP), enter:
   - **Single printer (or auto-follow active printer):**
     ```text
     http://127.0.0.1:18408/
     ```
   - **Multiple Creality printers (pin a specific printer per profile):**
     ```text
     http://127.0.0.1:18408/?host=192.168.1.50:4408
     ```
     or using an mDNS `.local` hostname:
     ```text
     http://127.0.0.1:18408/?host=creality-hi.local:4408
     ```
4. Click **OK** and open the standard **Device** tab.
5. On the very first camera connection to a new printer host, OrcaSlicer's Audit Hook displays a one-time network permission prompt for that printer. Click **Yes**, then click **Reconnect** in the toolbar.

> **Hiding the extra `Creality Camera` tab:** If you only want the standard **Device** tab and prefer not to have an extra top-level tab, you can uncheck the **`Creality Camera`** capability under **File → Plugins → Creality WebRTC Camera (K2 / Hi)** (leave the plugin itself **Activated**). The `127.0.0.1:18408` Device-UI server still starts automatically on launch using your saved `settings.json` mirror. Re-enable the capability temporarily if you ever want to edit plugin **Config** or trigger an automatic preset sync.

---

## Host Resolution Priority & Configuration

Printer host resolution follows this strict order:
1. **`?host=` query parameter** in the **Device UI** URL (for multi-printer profiles; validated against private RFC 1918 LAN / `.local` / configured hosts).
2. **`printer_ip` in plugin Config** (optional manual override; supports `192.168.1.50`, `192.168.1.50:4408`, `http://192.168.1.50:4408/`, or `creality-hi.local:4408`).
3. **Automatic `print_host`** from OrcaSlicer's currently selected printer preset.

Configure the **`Creality Camera`** capability under **File → Plugins → Creality WebRTC Camera (K2 / Hi) → Config**:

```json
{
  "printer_ip": "",
  "fluidd_port": 4408,
  "camera_port": 8000,
  "webrtc_path": "/call/webrtc_local",
  "device_ui_enabled": true,
  "device_ui_port": 18408,
  "camera_panel_width": 42,
  "auto_reconnect": true
}
```

| Key | Type | Default | Description |
|---|---|---|---|
| `printer_ip` | `string` | `""` | Optional manual printer host override (IPv4, `IP:port`, `http://IP:port/`, or `printer.local:4408`). Leave empty (`""`) to automatically use OrcaSlicer's active printer preset `print_host`. |
| `fluidd_port` | `integer` | `4408` | Default HTTP port for Fluidd (`1..65535`) when the resolved host does not include an explicit `:port`. |
| `camera_port` | `integer` | `8000` | HTTP port for Creality's local WebRTC signaling endpoint (`1..65535`). |
| `webrtc_path` | `string` | `"/call/webrtc_local"` | HTTP path for Creality's WebRTC signaling endpoint (must start with `/`). |
| `device_ui_enabled` | `boolean` | `true` | Start the local `127.0.0.1` Device-UI HTTP server for OrcaSlicer's standard **Device** tab. |
| `device_ui_port` | `integer` | `18408` | Local TCP port (`1024..65535`) on `127.0.0.1` for the Device-UI server. |
| `camera_panel_width` | `integer` | `42` | Initial right-hand camera pane width percentage (`20..80`). Can also be adjusted live with the toolbar slider. |
| `auto_reconnect` | `boolean` | `true` | Automatically retry once after a transient ICE/connection drop (`true` or `false`). Automatically paused while waiting for an Audit Hook permission dialog. |

---

## Upgrading from `v1.0.0` to `v2.x`

Because `v2.0.0+` broadens support beyond the K2 Pro and renames the standalone plugin file from `k2pro_camera_plugin.py` to `creality_webrtc_camera_plugin.py`:

1. Open **File → Plugins** in OrcaSlicer.
2. Disable and remove/delete the old **Creality K2 Pro Camera** (`k2pro_camera_plugin.py`) plugin so you don't run two plugins side-by-side.
3. Install **`creality_webrtc_camera_plugin.py`** via **Browse plugins (arrow) → Install local plugin**, activate it, and approve the combined load-time prompt (`threading` + `http://127.0.0.1`).
4. *(Optional)* Add `http://127.0.0.1:18408/` to your printer's Wi-Fi → **Device UI** field to use the standard **Device** tab.
5. Existing `v1.0.0` JSON configs (`printer_ip`, `fluidd_port`, `camera_port`, `camera_panel_width`, `auto_reconnect`) remain 100% compatible if you copy them into **Config**.

---

## Troubleshooting

- **Dark / black video image while status says `Live`:**
  Turn on the printer's chamber LED lighting inside Fluidd (or on the touchscreen). Creality's built-in cameras have no infrared night vision.
- **Stream busy / empty response / `HTTP 503`:**
  Creality's local WebRTC daemon only serves a limited number of concurrent streams. Close **Creality Print**, the **Creality Cloud** mobile app, and any other open camera tab (avoid streaming in both the **Device** tab and the **Creality Camera** Pages tab simultaneously), wait 2–3 seconds, and click **Reconnect**.
- **Audit Hook permission dialog on first connect:**
  OrcaSlicer's off-main-thread Audit Hook fails closed on the first ungranted connection while showing a dialog. Auto-reconnect pauses automatically (`Permission required`). Click **Yes** in OrcaSlicer's dialog, then click **Reconnect**.
- **`.local` mDNS hostname cannot resolve:**
  Ensure Bonjour / Windows mDNS is working on your LAN and the printer is powered on. If mDNS is blocked by a router/VLAN, enter the printer's static IPv4 address in OrcaSlicer's Wi-Fi settings or in plugin **Config → `printer_ip`**.
- **Device-UI port conflict (`127.0.0.1:18408` already in use):**
  Set a different `device_ui_port` (e.g. `18409`) in **Config**, click **Save**, open or click **Reconnect** in the **Creality Camera** tab, and update the **Device UI** URL in OrcaSlicer's Wi-Fi dialog to match.
- **Where to find error logs:**
  1. Check the **Diagnostics** tab in **File → Plugins → Creality WebRTC Camera (K2 / Hi)**.
  2. Check Python tracebacks in OrcaSlicer's log directory:
     `data_dir()/log/python_*.log` (on Windows typically `%APPDATA%\OrcaSlicer\log\python_*.log`).

---

## Development & Testing

All automated tests use only the Python standard library (Python `3.12+` / `3.14`):

```powershell
# Run all automated tests (protocol, Device-UI security, and plugin harness)
python -W default -m unittest discover -s tests -v

# Run only the plugin harness (includes standalone isolation test outside the repo)
python -W default -m unittest discover -s tests -p "test_plugin_harness.py" -v
```

### Standalone Live Verifiers (No OrcaSlicer Required)

```powershell
# Raw WebRTC signaling verifier (http://127.0.0.1:8765/)
python tests/test_k2_webrtc.py --ip 192.168.1.50

# Split-screen Device-UI local proxy verifier (http://127.0.0.1:18408/)
python tests/test_v2_device_ui_poc.py --ip 192.168.1.50:4408 --port 18408
```

---

## Repository Structure

```text
orca-creality-webrtc-camera/
├── .github/
│   └── ISSUE_TEMPLATE/
│       ├── bug_report.yml              # Bug report form (OS, OrcaSlicer, logs)
│       └── hardware_compatibility.yml  # Printer & OS compatibility report form
├── creality_webrtc_camera_plugin.py    # Standalone single-file OrcaSlicer plugin
├── tests/
│   ├── __init__.py                     # Test package marker
│   ├── test_k2_webrtc.py               # Standalone raw WebRTC signaling verifier
│   ├── test_protocol_unit.py           # Core protocol unit tests (mDNS, Base64, HTTP)
│   ├── test_v2_device_ui_poc.py        # Hardened 127.0.0.1 Device-UI verifier
│   ├── test_v2_device_ui_unit.py       # Auto-host, .local, SSRF, CSRF & security tests
│   └── test_plugin_harness.py          # Full plugin harness & standalone isolation tests
├── docs/
│   ├── SPEC_CONTRACT.md                # Source-verified OrcaSlicer v2.5.4 & go2rtc contract
│   ├── V2_ARCHITECTURE_OPTIONS.md      # v2 architecture decisions & security design
│   ├── PROTOCOL.md                     # Creality local WebRTC signaling reference
│   └── REVIEW_REPORT.md                # Security & verification audit summary
├── README.md
├── CHANGELOG.md
├── LICENSE
├── .gitattributes
└── .gitignore
```

## License

MIT License — see `LICENSE`.
