# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.0.1] - 2026-12-21

### Changed
- **Complete English UI & messaging:** Translated all remaining UI buttons, status badges, tooltips, placeholder cards, and validation/error messages in `creality_webrtc_camera_plugin.py` and test scripts to natural English (`Reconnect`, `Reload Fluidd`, `Hide camera` / `Show camera`, `Permission required`, etc.).
- **Public documentation polish:** Added explicit OS/WebView verification scope (`Windows 11 + Edge WebView2 + OrcaSlicer 2.5.4 + Creality K2 Pro`; macOS/Linux WebKit feedback welcome) and unofficial community plugin disclaimer to `README.md`, and normalized all engineering docs to concise, neutral English.

### Added
- Structured GitHub Issue forms under `.github/ISSUE_TEMPLATE/` (`bug_report.yml` and `hardware_compatibility.yml`).

## [2.0.0] - 2026-12-20

### Added
- **Standard OrcaSlicer Device tab support:** Embedded hardened `127.0.0.1`-only local Device-UI HTTP server (`device_ui_enabled`, `device_ui_port = 18408`) loaded via OrcaSlicer's Wi-Fi → *Device UI* field, preserving native Klipper/Moonraker G-code upload and printing untouched.
- **Automatic printer-host detection:** Reads `print_host` and preset label automatically from OrcaSlicer's active printer preset (`orca.host.preset_bundle()`), following preset switches via `on_lifecycle_event` (`PresetSelected`, `PresetSaved`, `ProjectOpened`, `NewProject`, `DeviceSelected`) and live `/api/state` polling.
- **Full Creality host-notation & `.local` mDNS support:** Safely parses `IP`, `IP:port`, `http://IP:port/`, `https://IP:port`, `creality-hi.local:4408`, and `k2plus.local`, resolving `.local` printer hostnames cleanly to IPv4 for route-accurate LAN-IP detection.
- **Multi-printer support:** Explicit `?host=<ip_or_local:port>` override on the Device-UI URL (`?host=` > Config `printer_ip` > active `print_host`).
- **Configurable `webrtc_path`** (default `"/call/webrtc_local"`) alongside `fluidd_port` (`4408`) and `camera_port` (`8000`) for broad Creality WebRTC compatibility (verified on K2 Pro; protocol-compatible with K2, K2 Plus, and Creality Hi).
- **Thread-safe settings mirror** (`<orca.host.plugin.storage()>/settings.json`) so `on_load()` starts the Device-UI server safely on startup without touching unsynchronized `PresetBundle` state.
- Expanded automated tests (`tests/test_v2_device_ui_poc.py`, `tests/test_v2_device_ui_unit.py`, updated `tests/test_plugin_harness.py`) and architecture documentation (`docs/V2_ARCHITECTURE_OPTIONS.md`).

### Changed
- **Rebranded standalone plugin file & UI to be model-neutral:** Renamed `k2pro_camera_plugin.py` → `creality_webrtc_camera_plugin.py`, PEP 723 name → `"Creality WebRTC Camera (K2 / Hi)"`, and Pages capability name → `"Creality Camera"`.
- `printer_ip` in plugin Config is now an optional manual override (empty `""` triggers automatic `print_host` detection); existing `v1.0.0` config dicts remain backward-compatible.
- Combined load-time permission request `orca.request_permissions(threading=True, network=["http://127.0.0.1"])` and paused `auto_reconnect` automatically when OrcaSlicer's Audit Hook returns `permission_required`.

### Security
- Enforced strict `127.0.0.1`-only binding with `allow_reuse_address = False` on Windows, `server_bind()` bypassing `socket.gethostbyaddr`, DNS-rebinding `Host` checks (rejecting duplicates), same-origin `Origin` + Fetch Metadata (`Sec-Fetch-Dest`/`Sec-Fetch-Site`) + anti-framing headers (`X-Frame-Options: DENY`, `CSP: frame-ancestors 'none'`, `Referrer-Policy: no-referrer`), per-session CSRF `X-Session-Token`, strict LAN SSRF policy (blocking `localhost`, `*.localhost`, non-canonical `inet_aton` hex/octal IPv4, public/metadata IPs, plus post-connect RFC 1918 peer IP verification), `</script>`-safe JS JSON serialization, and zero HTTP header logging for `PrinterWebView::SendAPIKey()` compatibility.

### Breaking Changes / Migration from `1.0.0`
- The standalone plugin filename changed from `k2pro_camera_plugin.py` to `creality_webrtc_camera_plugin.py` and the Pages capability name changed from `"K2 Pro Camera"` to `"Creality Camera"`. Delete the old `v1.0.0` plugin in OrcaSlicer before installing `creality_webrtc_camera_plugin.py`.

## [1.0.0] - 2026-12-20

### Added
- Single-file standalone OrcaSlicer `2.5.4+` Pages plugin (`k2pro_camera_plugin.py`) with PEP 723 metadata (`dependencies = []`, Python standard library only).
- Responsive split-screen UI tab combining Fluidd (left pane) and live Creality K2 Pro WebRTC H.264 video (right pane), themed with OrcaSlicer's `--orca-*` CSS variables.
- Non-blocking background signaling worker thread using `http.client.HTTPConnection` with single-prompt OrcaSlicer Audit Hook compatibility (`orca.request_permissions(threading=True)` and bare-host `http.client.connect` ordering).
- Automatic route-accurate LAN IP detection and strict RFC 5245/8839 mDNS `.local` candidate rewriting on `a=candidate:` lines.
- Strict configuration validation (`printer_ip`, `fluidd_port`, `camera_port`, `camera_panel_width`, `auto_reconnect`) and XSS-safe rendering.
- Automatic `RTCPeerConnection` cleanup on reconnect, panel collapse, tab visibility changes, and page unload.
- Standalone WebRTC protocol verifier (`tests/test_k2_webrtc.py`), protocol unit tests (`tests/test_protocol_unit.py`), and 7-part plugin harness including standalone isolation testing (`tests/test_plugin_harness.py`).
- Full documentation (`README.md`, `docs/SPEC_CONTRACT.md`, `docs/PROTOCOL.md`, `docs/REVIEW_REPORT.md`).
