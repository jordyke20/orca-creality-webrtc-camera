# Technical Specification Contract (`SPEC_CONTRACT.md`)

This document records the **source-verified technical contract** for the `orca-k2pro-camera` OrcaSlicer Python plugin. Every API symbol, metadata field, bridge call, audit-hook rule, threading constraint, and Creality K2 Pro WebRTC signaling detail listed here has been verified verbatim against the official `OrcaSlicer` (`v2.5.4` tag + official wiki) and `AlexxIT/go2rtc` (`master`) source repositories prior to writing any code.

---

## 1. Verified Primary Sources

| Source | Exact Reference | Verification Method |
|---|---|---|
| OrcaSlicer Wiki — Plugin System | `OrcaSlicer.wiki/developer_reference/plugin_development/plugin_system.md` | Verbatim read from `OrcaSlicer.wiki.git` |
| OrcaSlicer Wiki — Plugin Development | `OrcaSlicer.wiki/developer_reference/plugin_development/plugin_development.md` | Verbatim read from `OrcaSlicer.wiki.git` |
| OrcaSlicer Wiki — Plugin Audit Hook | `OrcaSlicer.wiki/developer_reference/plugin_development/plugin_audit_hook.md` | Verbatim read from `OrcaSlicer.wiki.git` (cross-checked against `v2.5.4` C++ where wiki is stale) |
| OrcaSlicer Wiki — API Reference: Registry | `OrcaSlicer.wiki/developer_reference/plugin_development/api_reference/registry.md` | Verbatim read from `OrcaSlicer.wiki.git` |
| OrcaSlicer Wiki — API Reference: Pages | `OrcaSlicer.wiki/developer_reference/plugin_development/api_reference/pages.md` | Verbatim read from `OrcaSlicer.wiki.git` |
| OrcaSlicer Wiki — Plugin Types & Local Plugins | `OrcaSlicer.wiki/plugins/plugins_types.md`, `plugins_local.md`, `plugins_management.md` | Verbatim read from `OrcaSlicer.wiki.git` |
| OrcaSlicer `v2.5.4` C++ Source | `deps/python3/python3.cmake`, `src/slic3r/plugin/PluginFsUtils.cpp`, `PythonPluginBridge.cpp`, `PyPluginTrampoline.hpp`, `PluginConfig.cpp`, `PluginLoader.cpp`, `PluginAuditManager.cpp`, `host/PluginPages.cpp`, `pluginTypes/pages/PagesPluginCapability.{cpp,hpp}`, `PagesPluginCapabilityTrampoline.hpp`, `GUI/WebPanel.cpp`, `GUI/Widgets/WebHosting.hpp` | Verbatim read from `OrcaSlicer/OrcaSlicer` tag `v2.5.4` |
| `AlexxIT/go2rtc` Creality WebRTC Client | `internal/webrtc/client_creality.go`, `internal/webrtc/client_creality_test.go`, `internal/webrtc/client.go`, `pkg/webrtc/client.go` | Verbatim read from `AlexxIT/go2rtc` `master` |

---

## 2. OrcaSlicer `v2.5.4` Runtime & Packaging Contract

### 2.1 Bundled Embedded CPython Runtime
- **Exact CPython version in OrcaSlicer `v2.5.4`:** **`3.12.13`** (verified in `deps/python3/python3.cmake:5`: `set(_python_version "3.12.13")`).
- **Implication for code & typing:** All syntax, stdlib imports, and type hints in `creality_webrtc_camera_plugin.py` (v2.0.0; formerly `k2pro_camera_plugin.py` in v1.0.0) MUST be compatible with Python `3.12` (and also execute cleanly under Python `3.14` during host test runs). Using `from __future__ import annotations` and Python 3.12 stdlib-only modules guarantees compatibility.
- **Dependencies policy:** Zero third-party packages (`dependencies = []`, which skips `uv` resolution per `PluginLoader.cpp:510-511`); Python standard library only.

### 2.2 PEP 723 Inline Script Metadata (`PluginFsUtils.cpp::parse_pep723_toml` & `read_python_plugin_metadata`)
Verified verbatim against `src/slic3r/plugin/PluginFsUtils.cpp` (lines 548–643, 1161–1244) and `PluginLoader.cpp` (lines 726–727) at tag `v2.5.4`:
- Delimited by `# /// script` and `# ///`, with each body line prefixed by `# ` (or bare `#` for blank lines).
- `parse_pep723_toml` is a **lightweight line-oriented parser**, NOT full TOML:
  - Only single-line `key = "value"` string assignments and single/multi-line `dependencies = [...]` arrays are supported.
  - Recognized sections:
    - Root (`TomlSection::Root`): parses **only** `requires-python` (read, not enforced) and `dependencies` (list of strings).
    - `[tool.orcaslicer.plugin]` (`TomlSection::OrcaPlugin`): parses **only** `name`, `description`, `author`, `version`.
    - `[tool.orcaslicer.plugin.settings]` is explicitly legacy and ignored.
  - Any other keys (such as `type` or `id`) are ignored and MUST NOT be emitted.
- **Strict `v2.5.4` parser constraints (MUST be obeyed and tested):**
  1. **UTF-8 without BOM:** `PluginFsUtils.cpp:1192` compares `line == "# /// script"` literally; a UTF-8 BOM (`\xEF\xBB\xBF`) silently breaks header detection.
  2. **No trailing whitespace** on `# /// script` or `# ///` (`PluginFsUtils.cpp:1192, 1197` use exact equality).
  3. **No second column-0 `# /// script` anywhere in the file:** `PluginFsUtils.cpp:1197-1200` uses `continue` rather than `break` after `# ///`, so a later `# /// script` line (e.g., in a docstring or comment) re-opens metadata parsing and corrupts fields.
  4. **No inline `#` comments on `key = "value"` lines:** `parse_pep723_toml` (`lines 612-634`) does not strip trailing comments before `unquote_toml_string(val)`.
  5. **Non-empty `name` is mandatory for side-loaded `.py` plugins:** `PluginLoader.cpp:726-727` rejects installation with an error if `name` is empty.
- **Contract metadata template:**
  ```python
  # /// script
  # requires-python = ">=3.12"
  # dependencies = []
  #
  # [tool.orcaslicer.plugin]
  # name = "Creality WebRTC Camera (K2 / Hi)"
  # description = "..."
  # author = "..."
  # version = "2.0.0"
  # ///
  ```

### 2.3 Package & Capability Registration (`PythonPluginBridge.cpp`)
Verified verbatim against `src/slic3r/plugin/PythonPluginBridge.cpp` (lines 175–176, 275–280, 541–562, 652–674, tag `v2.5.4`):
- Embedded module name: `import orca`.
- Exactly **one** package class per file, decorated with `@orca.plugin` and subclassing `orca.base`, callable with zero arguments (`Cls()`).
- Package class overrides `register_capabilities(self) -> None` and calls:
  - `orca.request_permissions(...)` (optional, collected before capability instantiation)
  - `orca.register_capability(CapabilityClass)` (passes the **class**, not an instance).
- Capability class subclasses `orca.pages.PagesPluginCapabilityBase`:
  - `get_type()` is already implemented in C++ to return `orca.PluginType.Pages` (do not need to override).
  - `get_name(self) -> str` is **required** (pure virtual in C++), must be unique per `(type, name)` within the plugin, and **MUST NOT contain `;`** (preset manifest separator; loader rejects it).

### 2.4 `Pages` Capability API & JS Bridge (`PagesPluginCapability.cpp`, `PagesPluginCapabilityTrampoline.hpp`, `PluginPages.cpp`, `WebPanel.cpp`)
Verified verbatim against `v2.5.4`:

| Python Symbol | Kind | Exact Behavior |
|---|---|---|
| `orca.pages.PagesPluginCapabilityBase` | base class | Inherits `orca.PythonPluginBase`. Adds a main-window tab when plugin + capability are enabled. |
| `get_name(self) -> str` | required override | Tab label. Must not contain `;`. |
| `get_ui(self) -> str` | required override | Returns self-contained HTML string. Called **lazily** on the UI thread the first time the tab is shown. If it raises, the error is logged, the tab stays empty, **and `PluginPage::page_html()` calls `detach_capability()` (`PluginPages.cpp:121-129`), permanently disconnecting messaging on that tab until disabled/re-enabled.** Therefore `get_ui()` MUST never raise. |
| `get_icon(self) -> str` | optional override | Path to `.svg` / `.png` tab icon; default `""` (none). |
| `on_message(self, data: Any) -> None` | optional override | Called synchronously on the **wxWidgets UI thread** when the page calls `window.orca.postMessage(obj)`. `PagesPluginCapabilityTrampoline` parses JSON in C++ and passes the decoded Python object (`dict`, `list`, `str`, `None`, etc. via `json_to_py`). If parsing fails, passes the raw string. |
| `post_message(self, data: Any) -> None` | provided method | Converts Python `data` via `py_to_json(data).dump()`, acquires `m_message_mutex`, and marshals delivery onto the wxWidgets UI thread via `GUI::wxGetApp().CallAfter(...)` guarded by an atomic `m_lifetime` pointer (`PagesPluginCapability.cpp:36-54`, `PluginPages.cpp:87-96`). **Safe to call from background worker threads.** Messages sent before the page is built are dropped. |
| `on_load(self) -> None` | optional override | Called once during plugin load on the **loader worker thread** (after `set_audit_plugin_key` and `set_resolved_identity`). Exceptions abort plugin load. |
| `on_unload(self) -> None` | optional override | Called during plugin unload / app shutdown. |

**Injected JS Bridge (`PLUGIN_PAGE_BRIDGE_JS` in `PluginPages.cpp:43-76`):**
- Injected ONLY in the top-level document (`if (window.top !== window.self) return;`) — **never** inside child `<iframe>`s (so the Fluidd iframe has no access to `window.orca`).
- Exposes **only**:
  - `window.orca.postMessage(data)` — serializes `{channel: 'orca', kind: 'message', data}` and posts to `window.wx.postMessage` (with automatic retry up to 100 × 25 ms while the native handler initializes).
  - `window.orca.onMessage(callback)` — registers `callback(data)` invoked by `window.__orcaDispatch(payload)` whenever Python calls `self.post_message(obj)`.
- **Does NOT expose** `orca.submit()`, `orca.close()`, `orca.getConfig()`, or `orca.saveConfig()` (those belong to modal dialogs and Config UI frames, not `Pages` tabs).
- **Theming:** Host injects CSS variables `--orca-bg`, `--orca-fg`, `--orca-muted`, `--orca-accent`, `--orca-accent-fg`, `--orca-border`, `--orca-font` automatically for light/dark mode.
- **State loading & reload behavior (`WebPanel.cpp:49-53, 75-81`):**
  - On Windows Edge WebView2, `SetPage` ignores the `file://` `content_base_url()` (giving an opaque/`about:blank` origin, so **no relative URLs** may be used — all CSS/JS must be inline) and Edge restores cached `SetPage` HTML directly on reload without re-calling `get_ui()`.
  - Because `post_message()` is dropped before page build and cached reloads re-run inline JS against the existing page, the page JS MUST send `window.orca.postMessage({type: "ready"})` on load (and on Reload/Reconnect) to fetch the latest validated config from Python rather than relying on config baked into `get_ui()`.
- **No `target="_blank"` / `window.open()` (`PluginPages.cpp:85, 132-138`):**
  - `PluginPage::on_new_window` intercepts any new-window navigation (`wxEVT_WEBVIEW_NEWWINDOW`) and loads that URL directly in the top-level WebView (`browser()->LoadURL(url)`), replacing the entire plugin tab.
  - The plugin UI MUST NOT contain `target="_blank"` links or `window.open()` calls. (Note: links inside the Fluidd `<iframe>` that open a new window can also trigger `wxEVT_WEBVIEW_NEWWINDOW`; document this caveat in troubleshooting.)

### 2.5 Configuration API & Thread-Safety Constraint (`PythonPluginBridge.cpp`, `PyPluginTrampoline.hpp`, `PluginConfig.cpp`)
Verified verbatim against `v2.5.4`:

| Method on `orca.PythonPluginBase` | Signature / Behavior |
|---|---|
| `get_default_config(self) -> dict[str, Any]` | **Python override MUST return a `dict`** (C++ trampoline `PyPluginTrampoline.hpp:180-201` calls `py_to_json(override())` and checks `config.is_object()`; returning a string logs a warning and falls back to `{}`). Used when the user clicks **Restore defaults** in the Config tab. |
| `get_config(self) -> str` | Returns effective stored config as a **JSON string**. Returns `"{}"` when nothing has been saved yet (does **not** auto-merge `get_default_config()`). |
| `get_config_version(self) -> str` | Returns plugin version string that last saved config, or `""` if never saved. |
| `save_config(self, config: str) -> bool` | Persists a JSON string (`json.dumps(cfg)`) for this capability. Returns `False` on invalid JSON or write failure. Executed in C++ (`PluginConfig`, mutex-guarded at `PluginConfig.cpp:254, 294`), so it triggers no Python filesystem audit events. |
| `has_config_ui(self) -> bool` | Default `False` (uses OrcaSlicer's built-in JSON Config editor). |
| `get_config_ui(self) -> str` | Optional custom HTML editor (uses `window.orca.getConfig()` / `saveConfig()`). |

**CRITICAL Thread-Safety Invariant (`PluginConfig.cpp:78-92, 460-515`):**
- `self.get_config()` and `self.get_config_version()` call `active_capability_config()`, which unconditionally accesses `active_preset_bundle()` (`prints/printers/filaments.get_edited_preset()`) **without a mutex**.
- **Mandatory rule:** `self.get_config()` and `self.get_config_version()` MUST ONLY be called on the **wxWidgets UI thread** (inside `get_ui()` or `on_message()`).
  - **NEVER** call `self.get_config()` or `self.get_config_version()` inside `on_load()` (which runs on `PluginLoader`'s worker thread) or inside the background signaling worker thread.
  - Instead, read and validate the config on the UI thread inside `on_message()`, then pass an **immutable config snapshot** (`dataclass(frozen=True)`) to the background signaling worker thread.
  - Default-config seeding (if stored config is `{}` and `get_config_version() == ""`) may only occur on the UI thread (e.g., on first `get_ui()` call, guarded by try/except so `get_ui()` never raises), and the user can also click **Restore defaults** in the Config tab at any time.

### 2.6 Audit Hook, Thread-Audit Shim & Permissions (`PluginAuditManager.cpp`, `PythonPluginBridge.cpp`)
Verified verbatim against `v2.5.4` (superseding outdated statements in `plugin_audit_hook.md`):

- **Exact `request_permissions` signature (`PythonPluginBridge.cpp:564-630`):**
  ```python
  orca.request_permissions(
      fs_read=[],
      fs_readwrite=[],
      network_http=[],
      network_socket=[],
      process=[],
      threading=False,
      network=[],
  )
  ```
  - `request_permissions(...)` may ONLY be called inside `register_capabilities()` (before any capability instance exists or user config is read).
  - Because `printer_ip` is user-configured at runtime (never hardcoded), no printer IP can be declared in `network` / `network_http` at registration time.
  - In v2.0.0, the plugin declares `orca.request_permissions(threading=True, network=["http://127.0.0.1"])` in `register_capabilities()`, producing one combined upfront load-time modal Yes/No prompt (`PluginAuditManager.cpp:1982-2023`) for spawning background threads and binding the local `127.0.0.1` Device-UI server (while LAN printer IPs remain approved dynamically on first connect).
- **Verified `v2.5.4` Thread Audit Shim (`PythonPluginBridge.cpp:678-763`):**
  - Contrary to the outdated `plugin_audit_hook.md` wiki text, `v2.5.4` installs `install_python_thread_audit_shim` wrapping `_thread.start_new_thread`, `threading._start_new_thread`, and `threading.start_new_thread`.
  - Every thread spawned from an audited plugin context **inherits the plugin's `ScopedPluginAuditContext(plugin_key, capability)`** — therefore **all socket and HTTP calls made by our background signaling worker ARE audited**.
- **Off-Main-Thread Fail-Closed Semantics (`PluginAuditManager.cpp:1764-1782`):**
  - Because our signaling worker thread runs off the main UI thread (`wxIsMainThread() == false`), the **first** ungranted network audit event **always fails closed**: CPython raises `PermissionError` immediately in the worker thread while OrcaSlicer posts an asynchronous Yes/No approval dialog to the UI thread via `CallAfter`.
  - Once the user clicks **Yes**, OrcaSlicer persists the grant in `.install_state.json`, and subsequent attempts succeed without prompting.
- **Single-Prompt Network Design (`http.client.HTTPConnection`):**
  - Naive ordering (`socket.socket()` -> `sock.connect()` -> `urllib.request.urlopen()`) triggers **three** separate fail-closed `PermissionError` prompts (`socket.__new__`, `network_socket` tuple, and `urllib.Request` full URL, because a `network_socket` grant does not satisfy a `target_is_url` check at `PluginAuditManager.cpp:338-344`).
  - Instead, using **`http.client.HTTPConnection(host, port, timeout=timeout)`** and calling `conn.connect()` **first** fires `http.client.connect` (an `operation_root_events` entry at `PluginAuditManager.cpp:152` whose target at `line 1176` is the bare host `"<host>"`) BEFORE `socket.getaddrinfo`, `socket.__new__`, and `socket.connect` (verified empirically via `sys.addaudithook`).
  - Approving that **single** prompt persists bare `"<host>"` in `permissions.network_http`, which automatically satisfies `http.client.connect`, `http.client.send`, `socket.getaddrinfo`, `socket.__new__`, and `socket.connect` for that host (`PluginAuditManager.cpp:332-360, 1456-1459, 1821-1824`).
  - Moreover, once `conn.connect()` succeeds, `conn.sock.getsockname()[0]` yields the exact kernel-routed local LAN IPv4 address for mDNS `.local` rewriting **without opening a separate UDP socket** (reusing the already-open TCP connection for `conn.request("POST", "/call/webrtc_local", ...)`).
  - The signaling worker MUST explicitly catch `PermissionError` and return a clear, actionable UI status/message instructing the user to click **Yes** in the OrcaSlicer permission dialog and then click **Reconnect**.

### 2.7 Windows WebView2 Hosting & Unverified Runtime Assumption
- Verified in `WebPanel.cpp` / `WebHosting.hpp`: OrcaSlicer loads `Pages` HTML via `m_browser->SetPage(html, web_hosting::content_base_url())`. On Windows, `wxWebView` uses Microsoft Edge WebView2 (opaque origin on `SetPage`).
- **Explicit risk to verify in Round 3 (no silent fallback allowed):**
  - Whether Edge WebView2 inside OrcaSlicer `2.5.4` permits `new RTCPeerConnection()`, ICE gathering, and H.264 video playback inside a `SetPage` document, and whether `<iframe src="http://<printer_ip>:<fluidd_port>">` renders Fluidd cleanly without mixed-content or frame-policy blocks.
  - If Windows WebView2 blocks direct WebRTC or iframe rendering, we MUST stop, report exact evidence (console/diagnostics/log), and ask the user for approval before implementing any fallback architecture.

---

## 3. Creality K2 Pro WebRTC Signaling Protocol (`AlexxIT/go2rtc`)

Verified verbatim against `AlexxIT/go2rtc` `internal/webrtc/client_creality.go` and `internal/webrtc/client_creality_test.go`:

### 3.1 HTTP Endpoint & Headers
- **Method & URL:** `POST http://<PRINTER_IP>:<CAMERA_PORT>/call/webrtc_local` (default `CAMERA_PORT = 8000`).
- **Required Header:** `Content-Type: plain/text`
  - **Critical verbatim detail (`client_creality.go:56`):** Literally `plain/text`, NOT standard `text/plain` or `application/json`.
- **Timeout:** `5` seconds (`client_creality.go:59`).

### 3.2 Request & Response Schema
- **Request body:** Standard Base64 encoding of UTF-8 JSON bytes:
  ```json
  {
    "type": "offer",
    "sdp": "v=0\r\n..."
  }
  ```
  Wait for **complete ICE gathering** (`iceGatheringState === "complete"`, or a bounded gathering timeout fallback if gathering stalls) BEFORE sending the POST, because `/call/webrtc_local` is a single-shot HTTP exchange with no trickle-ICE candidate POST endpoint.
- **Response body:** Standard Base64 encoding of UTF-8 JSON bytes:
  ```json
  {
    "type": "answer",
    "sdp": "v=0\r\n..."
  }
  ```
  - Strip surrounding whitespace before Base64 decoding.
  - Validate HTTP 2xx status, valid Base64, valid JSON object, and non-empty string `"sdp"` starting with `v=0` (surfacing HTTP errors, empty/busy responses, invalid Base64, or malformed JSON as structured errors).

### 3.3 Media / Transceiver / Codec Requirements
- **Media:** Video only, `recvonly` (`client_creality.go:35-37`: `KindVideo`, `DirectionRecvonly`; **no audio**).
  - Browser JS: `pc.addTransceiver("video", { direction: "recvonly" })`.
- **Codec:** Printer answers with H.264 (`a=rtpmap:96 H264/90000` and `a=rtpmap:98 H264/90000`, `a=sendonly`, `a=setup:passive`, `a=ssrc:1 cname:pear`).
- **`fixCrealitySDP` note (`client_creality.go:126-158`):**
  - `go2rtc` strips the first video format (`96`) from `m=video` along with its `a=fmtp:96`/`a=rtpmap:96` lines AND strips `a=fmtp:98 x-google-*` lines because Go's `pion/webrtc` `SetAnswer` layer rejects duplicate `a=fmtp:<pt>` lines for the same payload type (note: `pion/sdp`'s `UnmarshalString` itself succeeds).
  - Chromium / Edge WebView2 (`libwebrtc`) natively accepts `x-google-*` fmtp attributes and multi-format H.264 answers. We will log the raw decoded answer SDP in Round 1 against the real K2 Pro to verify browser `setRemoteDescription()` compatibility directly; we do NOT strip codecs unless Round 1 proves Chromium rejects them.

### 3.4 LAN IP Detection & mDNS `.local` Rewriting
- Modern browsers conceal the host LAN IP in SDP host candidates using mDNS hostnames (e.g., `a=candidate:... 12345678-abcd-ef01-2345-6789abcdef01.local 54321 typ host`).
- The K2 Pro's embedded WebRTC agent (`pear`) cannot reliably resolve browser mDNS `.local` hostnames.
- **LAN IP Detection (route-accurate across VPN / Docker / VirtualBox):**
  - **Standalone verifier (`tests/test_k2_webrtc.py`) & helper:** Open an IPv4 UDP socket (`socket.AF_INET, socket.SOCK_DGRAM`), call `sock.connect((target_host, camera_port))`, and read `sock.getsockname()[0]` (always closing in a `with` context manager). For IPv4 literals, UDP `connect` performs only a kernel routing-table lookup and sends zero packets; for hostnames, OS DNS resolution (`socket.getaddrinfo`) occurs first.
  - **OrcaSlicer plugin (`creality_webrtc_camera_plugin.py`):** Open `http.client.HTTPConnection(host, port, timeout=5)` and call `conn.connect()` first (single audit prompt), then extract `conn.sock.getsockname()[0]` from the connected socket directly (falling back to `.local`-aware UDP detection only if `conn.sock` is absent).
  - **Failure guard:** Validate that the detected IP is a valid IPv4 address and **NOT** unspecified (`0.0.0.0`), loopback (`127.x.x.x`), or link-local (`169.254.x.x`) unless the printer target itself is loopback. If detection fails or returns an invalid/unspecified IP, do **NOT** rewrite `.local` to `0.0.0.0` — leave the candidate untouched and log a clear warning.
- **Targeted SDP Rewrite Rule:**
  - Process SDP line-by-line (preserving `\r\n` / original line endings).
  - Inspect **only** lines starting with `a=candidate:`.
  - Split the value after `a=candidate:` on single spaces. Require `len(fields) >= 8` and `fields[6].lower() == "typ"` (RFC 5245 / RFC 8839: `<foundation> <component> <transport> <priority> <connection-address> <port> typ <cand-type> ...`).
  - Replace **field index 4** (`<connection-address>`) with the validated IPv4 LAN IP **if and only if** field index 4 ends with `.local` (case-insensitive) and matches a valid mDNS hostname token (never touching `c=`, `o=`, `raddr`, or any non-candidate SDP line).
  - Note on dual-stack Windows hosts: Chromium may emit both IPv4- and IPv6-backed `.local` host candidates; rewriting `.local` to the detected IPv4 LAN IP ensures the K2 Pro receives a reachable IPv4 host candidate (and we will verify ICE pairing behavior live in Round 1 and Round 3).

---

## 4. Discrepancies & Clarifications Found During Verification

1. **Bundled Python version (`3.12.13`) vs. user system Python (`3.14.10`):** OrcaSlicer `2.5.4` bundles CPython `3.12.13`, not the host's `3.14.10`. Code must avoid Python 3.13/3.14-only stdlib features.
2. **Wiki `plugin_audit_hook.md` vs. `v2.5.4` C++ thread-audit shim:** The wiki states spawned threads are unaudited, but `v2.5.4` (`PythonPluginBridge.cpp:678-763`) DOES propagate the audit context to spawned threads, and off-main-thread calls fail closed with `PermissionError` + async `CallAfter` dialog (`PluginAuditManager.cpp:1764-1782`). Using `http.client.HTTPConnection.connect()` first avoids a 3-prompt cascade and reduces authorization to 1 prompt per printer host.
3. **`get_config()` / `get_config_version()` thread safety:** Both touch unsynchronized `PresetBundle` (`PluginConfig.cpp:469-476`); must ONLY be called on the wxWidgets UI thread, never in `on_load()` or worker threads.
4. **`get_default_config()` return type:** Wiki table header says `-> str`, while `v2.5.4` C++ trampoline (`PyPluginTrampoline.hpp:189-195`) requires the Python override to return a **`dict`**.
5. **`get_config()` on fresh install:** Returns `"{}"` until saved or restored.
6. **`orca.request_permissions` in `v2.5.4`:** Supports a 7th parameter `network=[]` beyond the 6 documented in `registry.md`. While it cannot declare dynamically configured LAN printer IPs upfront (since `request_permissions()` runs during `register_capabilities()`), v2.0.0 uses `orca.request_permissions(threading=True, network=["http://127.0.0.1"])` to authorize the local `127.0.0.1` Device-UI server in one combined load-time prompt.
7. **PEP 723 parser strictness (`PluginFsUtils.cpp:548-643, 1192-1200`):** No UTF-8 BOM, no trailing spaces on delimiters, no inline `#` comments on assignments, no second `# /// script` anywhere in the file, and non-empty `name` required for local `.py` install.
8. **Creality `Content-Type` & transceiver direction:** Literally `plain/text` (`client_creality.go:56`) and video-only `recvonly` (`client_creality.go:35-37`).

---

## 5. Non-Negotiable Security, Privacy & Repository Invariants

- **Zero personal data in Git:** No real printer IP, usernames, hostnames, or local filesystem paths anywhere in code, tests, docs, or commit messages. Use placeholders such as `192.168.1.50` in docs/examples and `--ip` / `K2_PRINTER_IP` in CLI test scripts.
- **Zero external dependencies in `creality_webrtc_camera_plugin.py` (v2.0.0; formerly `k2pro_camera_plugin.py` in v1.0.0):** Python 3.12+ standard library only; single-file standalone plugin.
- **Strict input validation & escaping:** Validate `printer_ip` / `print_host` / `?host=` (IPv4, `IP:port`, `http(s)://IP:port/`, or RFC 1123 / `*.local` hostname without credentials/paths/whitespace/HTML/non-canonical `inet_aton` forms), `webrtc_path`, and ports (`1..65535` or `1024..65535` for `device_ui_port`) before rendering HTML (`html.escape` + `</script>`-safe JSON) or making network calls.
- **No cross-origin calls from WebView to port `8000`:** All WebRTC signaling goes exclusively `Pages WebView -> window.orca.postMessage -> Python worker` OR `Device Tab (127.0.0.1) -> same-origin CSRF-protected POST /api/offer -> Python -> printer :8000`.
- **Resource cleanup:** Always close sockets, stop the local `DeviceUIHTTPServer` cleanly on `on_unload()`, cancel timers, and close `RTCPeerConnection` on reconnect, page unload, and visibility transitions so the printer's WebRTC stream slot is never leaked.

---

## 6. v2.0.0 Addendum — Additional Source-Verified OrcaSlicer `v2.5.4` APIs

Verified verbatim in OrcaSlicer `v2.5.4` C++ sources (full citations in [V2_ARCHITECTURE_OPTIONS.md](V2_ARCHITECTURE_OPTIONS.md)):

- **Active printer preset host & label (UI thread only):**
  - `orca.host.preset_bundle().current_printer_preset().config_value("print_host")` (`PluginHostPresets.cpp:819-821, 875-877`, `PluginBindingUtils.hpp:79-84` returns `str` or `None`, zero Audit Hook prompts).
  - `preset.label()` returns the active printer preset display name.
- **Main-thread guard:** `orca.host.app_info()` enforces `require_main_thread` (`PluginHostApp.cpp:113`), raising `RuntimeError` off the wxWidgets UI thread.
- **Lifecycle events:** `PluginCapabilityInterface.on_lifecycle_event(event, ctx)` (`PyPluginTrampoline.hpp:218-221`, `PythonPluginBridge.cpp:394-475`) receives `orca.LifecycleEvent` enum values (`PresetSelected`, `PresetSaved`, `ProjectOpened`, `NewProject`, `DeviceSelected`).
- **Thread-safe plugin storage mirror:** `orca.host.plugin.storage()` (`PluginHost.cpp:19-28`) works from any audited callback (including `on_load()`) under `data_dir()/orca_plugins/plugin_data/<plugin_key>`. Mirror filename **`settings.json`** intentionally avoids OrcaSlicer's denied substrings (`conf`, `secret`, `cert`, `PluginAuditManager.cpp:2247-2254`).
- **Combined local Device-UI permissions:** `orca.request_permissions(threading=True, network=["http://127.0.0.1"])` authorizes threading, `socket.__new__`, and `socket.bind(("127.0.0.1", port))` in one load-time prompt. `DeviceUIHTTPServer.server_bind()` calls `super(HTTPServer, self).server_bind()` to skip `socket.getfqdn()` / `socket.gethostbyaddr()`.
- **`PrinterWebView::SendAPIKey()` compatibility (`PrinterWebView.cpp:291-327, 361-370`):** All `fetch()` calls in `device_ui` mode pass plain JS object `headers`, the local server never logs HTTP request headers, and `handle_error()` silently ignores reload-abort socket disconnects.
