# Architecture Options & API Verification (`V2_ARCHITECTURE_OPTIONS.md`)

This document records the **source-verified OrcaSlicer `v2.5.4` API research** and architectural trade-offs for the next iteration of `orca-k2pro-camera`:
1. Automatic printer host (`print_host`) detection (single- and multi-printer),
2. Integration into OrcaSlicer's standard **Device (`Apparaat`)** tab without breaking Klipper/Moonraker G-code upload & print,
3. Broadening support across the Creality `webrtc_local` family (K2, K2 Pro, K2 Plus, Creality Hi, experimental K1C 2025), and
4. File/plugin naming, backward compatibility, and SemVer (`v1.1.0` vs `v2.0.0`).

Every OrcaSlicer claim below is verified verbatim against the `OrcaSlicer/OrcaSlicer` `v2.5.4` C++ source tag and official `OrcaSlicer.wiki`.

---

## 1. Verified Primary Sources (`OrcaSlicer v2.5.4`)

| Area | Verified Source File & Lines (`v2.5.4`) |
|---|---|
| Host preset, `config_value`, & plugin storage | `src/slic3r/plugin/host/PluginHost.cpp:15-29`, `PluginHostApp.cpp:52-77, 131-188`, `PluginHostPresets.cpp:818-888`, `src/slic3r/plugin/PluginBindingUtils.hpp:79-84`, `api_reference/host.md` |
| Lifecycle events (`PresetSelected`, `PresetSaved`, etc.) | `src/libslic3r/LifecycleEvents.hpp:19-83`, `src/slic3r/plugin/PluginHooks.cpp:42-50`, `api_reference/lifecycle_events.md:35, 73-90` |
| Startup order (`preset_bundle` vs `discover_plugins`) | `src/slic3r/GUI/GUI_App.cpp:3604, 3645-3728` |
| Standard Device tab, `print_host_webui`, & `SendAPIKey` | `src/slic3r/GUI/MainFrame.cpp:911-915, 1613-1622, 1668-1788, 2236-2255, 4659-4686`, `src/libslic3r/PresetBundle.cpp:1238-1250`, `src/slic3r/Utils/PrintHost.cpp:98-130`, `src/slic3r/GUI/PrinterWebView.cpp:218-265, 291-327, 361-383`, `src/slic3r/GUI/PrinterWebViewHandler.cpp:32-55` |
| `PhysicalPrinterDialog` fields | `src/slic3r/GUI/PhysicalPrinterDialog.cpp:157-164, 606-615, 722-723, 831-843` |
| `PrinterConnection` / `PrinterAgentBase` | `api_reference/printer_agent.md:23-36, 84-160, 228`, `plugin_development.md:588-595` |
| Docked panels (`host_ui`) | `api_reference/host_ui.md:63-64` |
| Audit Hook `socket.bind`, thread-audit shim, & denied keywords | `src/slic3r/plugin/PluginAuditManager.cpp:107-113, 250-285, 327-363, 1175-1200, 1448-1459, 1764-1782, 1821-1824, 1975-1986, 2247-2254`, `PythonPluginBridge.cpp:194-207, 564-630, 678-763` |
| Plugin key, reinstall behavior, & config identity | `src/slic3r/plugin/PluginFsUtils.cpp:234-243, 845-849`, `PluginConfig.cpp:88-104, 460-556, 618-661`, `PluginLoader.cpp:398-400, 486-489, 739-798`, `PyPluginTrampoline.hpp:51-66, 203-206` |

---

## 2. Auto Printer-Host (`print_host`) & Multi-Printer Detection

### 2.1 Official Read-Only Python API (`orca.host.preset_bundle()`)
OrcaSlicer `2.5.4` natively exposes the active printer preset's network settings with **zero extra Audit Hook permissions** (native C++ read-only binding; opens no files):

```python
bundle = orca.host.preset_bundle()
printer = bundle.current_printer_preset()
raw_print_host = printer.config_value("print_host")        # str or None
raw_webui      = printer.config_value("print_host_webui")  # str or None
printer_label  = printer.label()                           # str, e.g. "Creality K2 Pro 0.4 nozzle"
```

- **Return type verified (`PluginBindingUtils.hpp:79-84`):** `config_value()` delegates to `config_value_or_none(preset.config, key)` which returns `None` if the key is absent, or `py::cast(config.opt_serialize(key))` (a Python `str`). Callers still defensively handle `None` or non-`str` values.
- **Storage verified (`PrintHost.cpp:116-118`, `MainFrame.cpp:4665-4678`):** OrcaSlicer reads both `print_host` and `print_host_webui` directly from `preset_bundle->printers.get_edited_preset().config` (the exact object returned by `bundle.current_printer_preset()`).
- **Why not `orca.host.selected_printer()` (`PluginHostApp.cpp:131-150, 184-187`):** Explicitly omits IP/address and documents *"Print hosts configured in the printer preset (OctoPrint and the like) are not in the device list."* Therefore `current_printer_preset().config_value("print_host")` is the **only** supported official API for Klipper/OctoPrint print hosts.

### 2.2 Thread-Safety, Startup Order & Config Mirror Strategy
- **Startup race verified (`GUI_App.cpp:3604, 3655, 3728`, `PluginConfig.cpp:88-92, 460-508`):**
  - `preset_bundle` is allocated at `GUI_App.cpp:3604` before `discover_plugins(false, true)` spawns the loader worker thread (`3655`), while `preset_bundle->load_presets(...)` mutates `preset_bundle` concurrently on the main thread (`3728`).
  - Both `orca.host.preset_bundle()` and `self.get_config()` (`PluginConfig.cpp:473-475`) access `PresetBundle` without a mutex.
  - Therefore, **neither `orca.host.preset_bundle()` nor `self.get_config()` may EVER be called from `on_load()` (loader worker thread) or from HTTP/signaling worker threads**.
- **Safe UI-thread read points:**
  1. `Pages` capability: `get_ui()` and `on_message()` (always wxWidgets UI thread).
  2. `on_lifecycle_event(event, ctx)` for `PresetSelected`, `PresetSaved`, `ProjectOpened`, and `NewProject`:
     - Per `LifecycleEvents.hpp:81-83` and `lifecycle_events.md:48, 80-81, 87-90`, do **not** gate on `ctx.msg == "printer"` (not a stable parsing contract) and do **not** blindly assume the UI thread — refresh the snapshot on **any** of those four events only after guarding with a UI-thread check (e.g., `orca.host.app_info()`, which calls `require_main_thread("app_info")` at `PluginHostApp.cpp:113`, wrapped in `try/except RuntimeError`).
     - In Round 1, we will also verify live in OrcaSlicer `2.5.4` whether saving `PhysicalPrinterDialog::OnOK` (`PhysicalPrinterDialog.cpp:843`) emits `PresetSaved`/`PresetSelected`.
- **Thread-safe settings mirror for `on_load()` & local HTTP worker (`orca.host.plugin.storage()`):**
  - `PluginConfig.cpp:618-661` does not notify Python when the user saves the `Config` tab, and OrcaSlicer's own `config.json` cannot be opened directly from Python because `"conf"` is in `default_denied_path_keywords()` (`PluginAuditManager.cpp:2247-2254`).
  - **Verified clean solution (`PluginHost.cpp:19-28`, `host.md:30-35`):** `orca.host.plugin.storage()` returns the plugin's private directory under `data_dir()/orca_plugins/plugin_data/<plugin_key>` — inside `data_dir()` (a globally allowed read+write root, triggering **zero** Audit Hook prompts) and preserved across local plugin upgrades.
  - Using a non-denied filename such as **`settings.json`** (containing zero `"conf"`, `"secret"`, or `"cert"` substrings):
    - On `on_load()` (loader worker thread): reads `<storage>/settings.json` (if present, else safe defaults) to determine `device_ui_enabled`, `device_ui_port`, `printer_ip`, `fluidd_port`, `camera_port`, `webrtc_path`, `camera_panel_width`, and `auto_reconnect` **without ever touching `self.get_config()` or `PresetBundle`**.
    - On every UI-thread `get_ui()` / `on_message()` / guarded UI-thread `on_lifecycle_event()`: reads authoritative `self.get_config()` + `orca.host.preset_bundle()`, updates the `threading.Lock`-protected in-memory snapshot, and atomically writes `<storage>/settings.json` whenever validated settings changed (so `device_ui_enabled` / `device_ui_port` edits take effect cleanly on next reload/restart, or trigger a safe server rebind when changed).

### 2.3 Host Normalization & `.local` mDNS Resolution
Every `print_host` string (or manual `printer_ip` override, or `?host=` query param) is normalized through one strict parser:
- Accepted notations:
  - `192.168.1.50` → `(host="192.168.1.50", embedded_port=None)`
  - `192.168.1.50:4408` → `(host="192.168.1.50", embedded_port=4408)`
  - `http://192.168.1.50:4408/` → `(host="192.168.1.50", embedded_port=4408)`
  - `creality-hi.local:4408` → `(host="creality-hi.local", embedded_port=4408)`
  - `k2plus.local` → `(host="k2plus.local", embedded_port=None)`
- Rejected inputs: non-`http`/`https` schemes (`javascript:`, `file:`, `ftp:`), embedded credentials (`user:pass@`), non-root paths (`/admin`), query/fragment strings, whitespace, quotes/HTML characters, `0.0.0.0`, multicast/reserved IPs, malformed IPv4 typos (`192.168.1.999`), and invalid ports outside `1..65535`.
- **Priority order:**
  1. Explicit `?host=...` query parameter (Option B Device-UI URL only — ideal for multi-printer profiles),
  2. Manual `printer_ip` override in plugin `Config` (if non-empty; 100% `v1.0.0` backward compatible),
  3. Auto-detected `print_host` from active OrcaSlicer printer preset.
- **Fluidd port rule:** Use `embedded_port` from `print_host` / `?host=` when present (e.g. `:4408`), otherwise use configured `fluidd_port` (default `4408`). Camera signaling always uses configured `camera_port` (default `8000`) and `webrtc_path` (default `/call/webrtc_local`).
- **mDNS `.local` printer hostnames + SDP rewrite & audit ordering:**
  - Inside `exchange_creality_sdp()`, `http.client.HTTPConnection(host, camera_port).connect()` fires `http.client.connect` **FIRST** (preserving the single bare-host Audit Hook prompt for e.g. `creality-hi.local`), resolves the `.local` hostname via OS mDNS (`socket.getaddrinfo`), and — once connected — `conn.sock.getsockname()[0]` yields the exact local IPv4 LAN address routed to that printer for SDP `.local` candidate rewriting.
  - If `socket.gaierror` occurs (unresolvable `.local` hostname), return a clear actionable error explaining that mDNS/DNS resolution failed and suggesting using the printer's static LAN IPv4 address.
  - **Audit ordering invariant (`PluginAuditManager.cpp:110, 1181`):** `socket.getaddrinfo` is an audited `Socket` event with target `args[0]` (`host`). Therefore `detect_lan_ip()` (which resolves hostnames to IPv4 via `socket.getaddrinfo` before UDP `connect()`) MUST remain strictly a **post-`conn.connect()` fallback** inside the plugin and NEVER be invoked before `conn.connect()`.

---

## 3. Standard "Apparaat" (`Device`) Tab Integration — Comparison of Options

### Option A: `PrinterConnection` (`orca.printer_agent.PrinterAgentBase`)
- **How it works (`printer_agent.md:23-36`, `MainFrame.cpp:911, 1671-1677, 2236-2253`):**
  - Registers a custom `PrinterAgentBase` capability with ~26 required core methods + optional command/camera methods.
  - **Only active** when the user enables **Preferences → Developer → Experimental Features → Use printer agents instead of print hosts** (`use_printer_agents`, OFF by default) AND selects the agent in **Printer settings → Basic information → Advanced → Printer Agent**.
- **Fatal drawbacks for this project:**
  1. **Replaces native Klipper/Moonraker print host:** Enabling `use_printer_agents` bypasses OrcaSlicer's proven Klipper/Moonraker `PrintHost` (`EVT_GLTOOLBAR_SEND_GCODE`) and routes all G-code uploads, print starts, and status pushes through the Python agent — requiring a full Moonraker client re-implementation in Python (high maintenance and print-reliability risk).
  2. **No native WebRTC camera support:** `orca.printer_agent.CameraStreamMode` (`printer_agent.md:228`) supports only `None_`, `HTTP`, `HTTPS`, `HTTP_SNAPSHOT`, and `RTSP` — **not WebRTC**.
  3. **Extra Developer-mode friction:** Requires enabling an experimental Developer setting that affects **all** non-Bambu printers globally in OrcaSlicer.

### Option B (Recommended): Local Device-UI Server on `127.0.0.1` + Native Klipper `Device UI` (`print_host_webui`) + Single `Pages` Capability
- **How it works (`MainFrame.cpp:1668-1788, 4659-4686`, `PresetBundle.cpp:1238-1250`, `PrintHost.cpp:98-130`, `PrinterWebView.cpp:225-265, 377-383`, `PhysicalPrinterDialog.cpp:606-615`):**
  - For every non-Bambu Klipper/OctoPrint printer (`use_bbl_device_tab() == false`, `use_printer_agents == false`), OrcaSlicer's built-in **Device (`Apparaat`)** tab IS `PrinterWebView`, which loads `PrintHost::get_print_host_webui(&cfg)`:
    - If **Device UI** (`print_host_webui` in the Wi-Fi icon dialog) is set, the Device tab loads that URL.
    - **G-code upload & Print (`PrintHost`) continue using `print_host` (`192.168.1.50:4408` or `creality-hi.local:4408`) completely untouched!**
  - The plugin runs a lightweight stdlib `ThreadingHTTPServer` bound **strictly to `127.0.0.1`** on a fixed configurable unprivileged local port (`1024..65535`, default `18408`), serving the Fluidd + WebRTC camera split-screen UI and proxying `POST /api/offer` to the printer's `:8000/call/webrtc_local`.
  - User enters **`http://127.0.0.1:18408/?host=192.168.1.50:4408`** (recommended for multi-printer profiles and instant startup before any lifecycle event) or bare **`http://127.0.0.1:18408/`** (single printer / auto-follow active preset) once in the Wi-Fi icon's **Device UI** field.
- **Single-capability design (zero split Config tab!):**
  - Verified in `PythonPluginBridge.cpp:476-479` and `PluginConfig.cpp:97-104, 538-556`: every registered capability appears as its own entry in the `Config` tab with an isolated `config.json` record. Adding a companion `Script` capability would confuse users with two separate Config tabs.
  - Keeping a **single** `Pages` capability (`K2 Pro Camera`) keeps ONE authoritative `Config` tab entry and 100% `v1.0.0` `config.json` parity:
    - Because `PluginLoader.cpp:486-489` calls `on_load()` on every capability regardless of its enable toggle, users who want **ONLY** the built-in **Device (`Apparaat`)** tab can simply **uncheck** the `K2 Pro Camera` (`Pages`) capability checkbox to hide the extra tab — the `127.0.0.1:18408` Device-UI server still runs cleanly (reading `<storage>/settings.json` + `?host=...`)!
    - Users who want automatic live preset-switch tracking for bare `http://127.0.0.1:18408/` (without `?host=...`) OR who also like the standalone `Pages` tab simply leave the capability checked (so `on_lifecycle_event` remains active).
- **Verified `v2.5.4` runtime details & mandatory mitigations:**
  1. **Better WebView2 behavior than `Pages`:** `PrinterWebView::OnNewWindow` (`PrinterWebView.cpp:377-383`) opens external `target="_blank"` links from Fluidd in the system browser (`wxLaunchDefaultBrowser`) instead of replacing the tab, and `http://127.0.0.1:<port>/` provides a true secure-context origin in Edge WebView2.
  2. **`PrinterWebView::SendAPIKey()` interaction (`PrinterWebView.cpp:291-327, 361-370`, `MainFrame.cpp:4679-4685`):**
     - If a user has a non-empty `printhost_apikey` configured on their printer preset (`host_type != htSimplyPrint`), `PrinterWebView` injects a `window.fetch` wrapper that sets `init.headers['X-API-Key'] = '<apikey>'` and immediately triggers `m_browser->Reload()`.
     - **Mandatory mitigations:** (a) frontend `fetch()` calls MUST always pass a plain JS object for `init.headers` (never a `Headers` instance or `init = null`), (b) the local HTTP server MUST handle aborted connections (`ConnectionResetError`/`BrokenPipeError`/`ConnectionAbortedError`) silently and **NEVER log HTTP request headers** (preventing `X-API-Key` leakage into `python_*.log`), and (c) frontend aborts in-flight WebRTC sessions on `beforeunload`/`pagehide`.
  3. **Audit Hook & off-main-thread fail-closed semantics (`PythonPluginBridge.cpp:593-623, 706-725`, `PluginAuditManager.cpp:250-264, 346-355, 1448-1459, 1764-1782, 1821-1824`):**
     - Declaring `orca.request_permissions(threading=True, network=["http://127.0.0.1"])` in `register_capabilities()` covers `threading`, `socket.__new__`, and `socket.bind(("127.0.0.1", port))` in **one combined load-time prompt** (and overriding `HTTPServer.server_bind()` skips `socket.getfqdn()` / `socket.gethostbyaddr`).
     - Because `v2.5.4`'s thread-audit shim (`PythonPluginBridge.cpp:706-725`) propagates `ScopedPluginAuditContext` into every `ThreadingHTTPServer` worker thread, the **first** `POST /api/offer` to a newly configured LAN printer fails closed off the main thread (`PermissionError` + async `CallAfter` dialog, `PluginAuditManager.cpp:1764-1782`).
     - **Mandatory mitigation:** `/api/offer` MUST catch `PermissionError`, return HTTP 403 / JSON `{ok: false, code: "permission_required", error: "..."}`, and the frontend MUST **pause `auto_reconnect`** on `permission_required` (preventing stacked permission dialogs!) and prompt the user to click **Yes** in OrcaSlicer's dialog and then click **Herverbind** (matching `v1.0.0`).
  4. **Local HTTP server security hardening:**
     - Bind strictly to `127.0.0.1` (never `0.0.0.0`), with `allow_reuse_address = False` on Windows (preventing Windows `SO_REUSEADDR` port-hijacking by another local process).
     - Restrict `device_ui_port` to unprivileged ports `1024..65535` (default `18408`).
     - Validate HTTP `Host` header strictly (`127.0.0.1:<port>` or `localhost:<port>`) to block DNS rebinding.
     - On `POST /api/offer`, require `Content-Type: application/json`, require `Origin` (if present) to match `f"http://{validated_host}"` (supporting both `127.0.0.1` and `localhost` consistently), and require a per-session random `X-Session-Token` (`secrets.token_urlsafe(24)`) injected into the served HTML.
     - **SSRF protection on `?host=`:** Allow `?host=` ONLY if it parses as a private RFC 1918 IPv4 address (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), a `.local` mDNS hostname, a single-label LAN hostname, or an exact match to the active `print_host` / configured `printer_ip` — rejecting public/internet IPs, loopback (`127.0.0.0/8`), and link-local (`169.254.0.0/16`) unless explicitly matching `printer_ip` / `print_host`.
     - Handle port-in-use (`OSError` / `EADDRINUSE`) gracefully without failing `on_load()` or crashing OrcaSlicer, surfacing a clear diagnostic status in the `Pages` tab.

### Option C: Any Better Native Device-Tab Hook in OrcaSlicer `v2.5.4`?
- **Verified absent in `v2.5.4`:**
  - `orca.pages` strictly appends new tabs after built-in tabs (`MainFrame.cpp:1649-1651`).
  - `orca.host.ui.create_dock_panel()` is explicitly scoped to **Prepare** and **Preview** tabs and hidden on **Device** (`host_ui.md:63-64`).
  - `PrinterWebViewHandler.cpp` is C++-only (hardcoded for `htElegooLink` / built-in hosts) with zero Python plugin hooks.
- Therefore, **no native Python API exists in OrcaSlicer `2.5.4` to inject a custom UI directly into the built-in `Device` tab** without Option B.

### Summary Comparison Table

| Criterion | Option A (`PrinterConnection`) | Option B (`127.0.0.1` Device-UI + `print_host_webui`) | Option C (Native Device-Tab API) |
|---|---|---|---|
| **Feasible in OrcaSlicer `2.5.4`?** | Partial (no WebRTC mode) | **Yes — 100% verified** | No (API does not exist in `2.5.4`) |
| **Native Klipper/Moonraker Upload & Print** | Replaced (must re-implement Moonraker) | **100% untouched & preserved** | N/A |
| **Requires Developer/Experimental flag?** | Yes (`use_printer_agents`, global) | **No** (standard Wi-Fi `Device UI` field) | N/A |
| **Multi-Printer UX** | Complex agent device list | **Excellent** (`?host=...` per profile + auto-follow) | N/A |
| **Extra `Pages` tab avoidable?** | Yes | **Yes** (uncheck `Pages` capability; single `Config` tab entry) | N/A |
| **Audit Hook Permissions** | `threading` + printer network | `threading=True` + `network=["http://127.0.0.1"]` (1 load prompt) + 1 prompt per printer host | N/A |
| **Links inside Fluidd (`target="_blank"`)** | N/A | **Opens cleanly in external browser** (`PrinterWebView`) | N/A |

---

## 4. Multi-Model Creality WebRTC Support, Naming & SemVer

### 4.1 Model Compatibility & Configuration Flexibility
- **Verified on real hardware:** Creality **K2 Pro**
- **Protocol-compatible (same `:4408` Fluidd + `:8000/call/webrtc_local` stack — community testing welcome):** Creality **K2**, Creality **K2 Plus** (incl. Combo), Creality **Hi / Hi Combo**
- **Experimental / community verification needed:** Creality **K1C (2025 revision)** — uses `:8000/call/webrtc_local`, with a reported RTP payload-type / SDP quirk in `go2rtc` (Pion strict payload-type matching); Chromium/Edge WebView2's `libwebrtc` handles dynamic payload types more flexibly, but this has NOT been tested on physical K1C 2025 hardware and must be labeled *Experimental*.
- **Explicitly out of scope (clearly documented in README):** Legacy **K1 / K1C (2024) / K1 Max / K1 SE** using standard MJPEG (`:8080` / `:4409`).
- **Config additions (all optional with backward-compatible defaults):**
  - `printer_ip`: `""` (now optional manual override; auto-detects `print_host` from OrcaSlicer when empty)
  - `fluidd_port`: `4408` (used when `print_host` does not embed a port)
  - `camera_port`: `8000`
  - `webrtc_path`: `"/call/webrtc_local"` (validated path starting with `/`, allows firmware variants without editing code)
  - `device_ui_enabled`: `true` (starts local `127.0.0.1` server for the standard `Device` tab)
  - `device_ui_port`: `18408` (configurable local unprivileged port `1024..65535` on `127.0.0.1`)
  - `camera_panel_width`: `42`
  - `auto_reconnect`: `true`

### 4.2 File & Plugin Naming Advice (Upgrade Path from `v1.0.0`)
Verified in `PluginFsUtils.cpp:234-243`, `PluginConfig.cpp:97-104`, and `PluginLoader.cpp:739-798`:
- Local `.py` plugins derive `plugin_key` strictly from the **filename stem** (`k2pro_camera_plugin.py` → `local:k2pro_camera_plugin`).
- Stored capability config in `config.json` is keyed by `(plugin_key, capability_type, capability_name)`.
- **Important OrcaSlicer reinstall detail (`PluginLoader.cpp:739-798`):** Reinstalling via *Install local plugin* overwrites the plugin folder in-place (keeping `config.json` and `plugin_data/` intact with zero duplicate plugin rows), while writing a fresh `.install_state.json` — so Audit Hook permissions (by security design) and any user-unchecked capability toggle are reset and confirmed once on upgrade.

| Strategy | Effect on `v1.0.0` Users | Recommendation |
|---|---|---|
| **Keep filename `k2pro_camera_plugin.py` & `Pages` capability name (`"K2 Pro Camera"`)**; broaden PEP 723 `name` (`"Creality WebRTC Camera (K2 / Hi)"`), UI labels, README, and GitHub topics | **Seamless in-place upgrade** via *Install local plugin*: overwrites `v1.0.0`, preserves saved `config.json`, zero duplicate plugin rows, existing download links stay valid. (Users on the `Device` tab who hide the `Pages` capability never even see the `Pages` tab label.) | **Recommended (`v1.1.0`)** |
| **Rename file** (e.g. `creality_webrtc_camera_plugin.py`) and/or change `Pages` capability name | OrcaSlicer treats it as a **brand-new plugin** alongside `v1.0.0`; users must manually delete `v1.0.0` and re-enter settings (and both plugins could contend for port `18408`). | Only if doing a breaking `v2.0.0` |

### 4.3 SemVer Recommendation: **`v1.1.0`** vs `v2.0.0`
- **Recommended: `v1.1.0`** — assuming we choose **Option B** and keep `k2pro_camera_plugin.py` + backward-compatible `config.json` schema + single optional `Pages` capability. Every feature (auto `print_host`, Device-tab `127.0.0.1` server, `.local` hostname support, `webrtc_path`, broader K2/Hi branding) is strictly additive and non-breaking for `v1.0.0` users.
- **Choose `v2.0.0` instead** only if you explicitly prefer renaming the `.py` file / capability ID as a clean breaking rebrand (requiring `v1.0.0` users to uninstall the old plugin).
