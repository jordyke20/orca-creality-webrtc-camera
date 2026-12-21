# Security & Verification Audit Summary (`REVIEW_REPORT.md`)

This document summarizes the architecture verification, security hardening, automated test coverage, and live hardware validation performed for each release of `creality_webrtc_camera_plugin.py`.

---

## 1. OrcaSlicer `v2.5.4` API & Protocol Verification

Cross-checked directly against the OrcaSlicer `v2.5.4` C++ source tree, official OrcaSlicer wiki, and `AlexxIT/go2rtc` (`internal/webrtc/client_creality.go`):

- **Thread Audit Context & Single-Prompt Network Ordering:** Verified in `PythonPluginBridge.cpp:678-763` (`install_python_thread_audit_shim`) that spawned worker threads inherit `ScopedPluginAuditContext`, and off-main-thread network calls fail closed (`PermissionError` + async `CallAfter` dialog, `PluginAuditManager.cpp:1764-1782`). Calling `http.client.HTTPConnection.connect()` first triggers a single bare-host prompt covering HTTP, DNS, and socket events and exposes `conn.sock.getsockname()[0]` for route-accurate LAN-IP detection without opening an extra socket.
- **PresetBundle Thread Safety:** Verified that both `self.get_config()` (`PluginConfig.cpp:469-476`) and `orca.host.preset_bundle()` (`GUI_App.cpp:3604, 3655, 3728`) touch unsynchronized `PresetBundle` state. All `get_config()` and `preset_bundle()` reads run strictly on the wxWidgets UI thread (`get_ui()`, `on_message()`, and `orca.host.app_info()`-guarded `on_lifecycle_event()`), mirroring validated settings to `<orca.host.plugin.storage()>/settings.json` (avoiding denied path keywords `conf`, `secret`, `cert`) for safe startup loading in `on_load()`.
- **PEP 723 Parser Strictness (`PluginFsUtils.cpp:548-643, 1192-1200`):** Verified UTF-8 without BOM, pure LF line endings (enforced via `.gitattributes`), exact `# /// script` / `# ///` delimiters without trailing spaces, no second column-0 `# /// script`, no inline comments on assignments, `dependencies = []`, and non-empty `name`.
- **Creality Signaling Wire Format:** Verified `POST /call/webrtc_local` with literal `Content-Type: plain/text`, Base64-encoded UTF-8 JSON offer/answer, video-only `recvonly` transceiver, and RFC 5245/8839 field-4-only mDNS `.local` candidate rewriting.

---

## 2. Security & Lifecycle Hardening Checklist (`v2.0.x`)

- **Loopback Server Isolation (`DeviceUIHTTPServer`):**
  - Strictly bound to `127.0.0.1` (rejects `0.0.0.0` or external bind addresses) on configurable unprivileged port `1024..65535` (default `18408`).
  - `allow_reuse_address = sys.platform != "win32"` to prevent Windows local port hijacking.
  - `server_bind()` calls `super(HTTPServer, self).server_bind()` to skip reverse DNS (`socket.getfqdn()` / `socket.gethostbyaddr`).
  - `handle_error()` silently absorbs `BrokenPipeError`/`ConnectionResetError`/`ConnectionAbortedError` caused by WebView reloads; HTTP request headers (including `X-API-Key` injected by `PrinterWebView::SendAPIKey()`) are never logged.
- **Browser & Cross-Origin Protection:**
  - Single `Host` header validation (`127.0.0.1:<port>` or `localhost:<port>`, rejecting duplicates via `get_all`) to prevent DNS rebinding.
  - Same-origin `Origin` validation (rejecting `Origin: null`, duplicates, and cross-origin requests) on both `GET` and `POST`.
  - Anti-framing headers (`X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`) plus Fetch Metadata (`Sec-Fetch-Dest` / `Sec-Fetch-Site`) rejection of framed or cross-site requests.
  - Per-session random `X-Session-Token` validated via `secrets.compare_digest` on `POST /api/offer`, returning explicit `"code": "invalid_session_token"` on mismatch.
  - `</script>`-safe JS JSON serialization (`_safe_js_json()`), strict `textContent` DOM updates (zero `.innerHTML`), and zero `target="_blank"` anchors.
- **LAN SSRF Protection (`?host=`):**
  - Rejects non-canonical `inet_aton` IPv4 forms (`0x7f000001`, `0xa9fea9fe`, `127.1`, `0177.0.0.1`), `localhost`, `*.localhost`, `localhost.local`, `ip6-localhost`, public IPs, loopback, and cloud metadata IPs (`169.254.169.254`).
  - Post-`conn.connect()` / pre-`conn.request()` check verifies that query-supplied hostnames resolve to an RFC 1918 private IPv4 peer before any HTTP request bytes are sent.
- **Resource & WebRTC Lifecycle Cleanup:**
  - Monotonic `connectSeq` + `activeRequestId` + `AbortController` + bounded ICE gathering timeout (`3s`) prevent stale offer races.
  - Steady-state `/api/state` polling only reconnects on explicit request or printer target change (preventing infinite retry loops on error).
  - Bounded `MAX_AUTO_RECONNECT_ATTEMPTS = 1` automatically pauses on `permission_required`.
  - Guaranteed `RTCPeerConnection` and media track teardown on reconnect, panel collapse, `visibilitychange`, `beforeunload`, and `pagehide`; `on_unload()` cleanly stops and joins the `DeviceUIHTTPServer` thread.

---

## 3. Automated Test Verification

Executed via `python -W default -m unittest discover -s tests -v`:

- **`tests/test_protocol_unit.py`:** Base64 SDP codec, RFC 5245/8839 mDNS candidate rewriter, LAN-IP detection & safety filters, HTTP error/timeout handling, and repository privacy scan.
- **`tests/test_v2_device_ui_unit.py`:** All Creality `print_host` notations (`IP`, `IP:4408`, `http://...`, `*.local`), priority order (`?host=` > Config > Auto), `.local` IPv4 resolution, `PermissionError` propagation, audit-event ordering, DNS-rebinding/Origin/Fetch-Metadata/CSRF/SSRF/post-connect peer checks, and port-conflict handling.
- **`tests/test_plugin_harness.py`:** Syntax/AST/`py_compile` & stdlib-only check, standalone single-file isolation outside the repository, strict PEP 723 parser check, `v1.0.0` config backward compatibility, `<storage>/settings.json` mirror & UI-thread lifecycle guard, `DeviceUIHTTPServer` security & clean `on_unload()` shutdown, JS delimiter & DOM ID parity, docstring/type-hint completeness, `README.md` key parity, and repository privacy hygiene.

---

## 4. Hardware Acceptance Matrix (Windows 11 + OrcaSlicer `2.5.4` + Creality K2 Pro)

Verified end-to-end on physical **Creality K2 Pro** hardware running stock firmware on **Windows 11 (Edge WebView2) + OrcaSlicer `2.5.4`**:

- `[PASS]` **Install & Permissions:** Clean local install of `creality_webrtc_camera_plugin.py`, single combined load-time prompt (`threading` + `http://127.0.0.1`), zero errors in `Diagnostics` and `python_*.log`.
- `[PASS]` **Auto Printer-IP & Override:** Empty `printer_ip` automatically detects the active printer preset (`[Auto]`), and manual `printer_ip` override in Config takes precedence cleanly.
- `[PASS]` **Standard Device Tab:** `http://127.0.0.1:18408/` in Wi-Fi → *Device UI* renders Fluidd (left) and live K2 Pro WebRTC H.264 video (right) directly inside OrcaSlicer's standard Device tab.
- `[PASS]` **Native Klipper Upload & Print:** Native Moonraker/Klipper connection test and G-code upload remain unaffected.
- `[PASS]` **Recovery & Tab Switching:** Reconnect and switching between *Prepare* and *Device* recover cleanly without leaking connections or locking the printer's camera stream slot.
- `[PASS]` **Error Handling & Concurrent Client:** Unreachable IP / unresolvable `.local` host and concurrent Creality Print / Creality Cloud usage display clear, non-looping UI errors without freezing OrcaSlicer.
