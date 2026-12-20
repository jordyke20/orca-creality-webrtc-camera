# Independent Review Report (`REVIEW_REPORT.md`)

This document tracks all adversarial four-eyes audits performed by **Rol B (Independent Reviewer)** across every project phase. A phase passes only when `BLOCKER = 0` and `HIGH = 0`.

---

## Stap 0 — Technical Contract Audit (`docs/SPEC_CONTRACT.md`, `.gitignore`)

### Initial Audit — `FAIL` (`BLOCKER: 1`, `HIGH: 1`, `MEDIUM: 3`, `LOW: 2`)
Cross-checked verbatim against OrcaSlicer `v2.5.4` C++ sources, official OrcaSlicer wiki, and `AlexxIT/go2rtc` (`internal/webrtc/client_creality.go`).

- **`[BLOCKER-1]`** `SPEC_CONTRACT.md` initially echoed the outdated wiki claim that spawned threads are unaudited. Verified in `v2.5.4` `PythonPluginBridge.cpp:678-763` (`install_python_thread_audit_shim`) that spawned threads **inherit** `ScopedPluginAuditContext`, and off-main-thread network calls **fail closed** (`PermissionError` + async `CallAfter` dialog, `PluginAuditManager.cpp:1764-1782`). Fixed by specifying `http.client.HTTPConnection.connect()` first (single bare-host audit prompt vs. 3-prompt cascade), extracting `conn.sock.getsockname()[0]`, and catching `PermissionError` cleanly.
- **`[HIGH-1]`** `self.get_config()` / `self.get_config_version()` access unsynchronized `PresetBundle` (`PluginConfig.cpp:469-476`). Fixed by mandating config reads exclusively on the wxWidgets UI thread (`get_ui()` / `on_message()`) and passing an immutable snapshot to the worker thread (never calling `get_config()` from `on_load()` or worker threads).
- **`[MEDIUM-1]`** Added the 5 strict `v2.5.4` `parse_pep723_toml` rules (no UTF-8 BOM, no trailing whitespace on delimiters, no second column-0 `# /// script`, no inline `#` comments on assignments, mandatory non-empty `name`).
- **`[MEDIUM-2]`** Documented Edge WebView2 `SetPage` opaque-origin/cached-reload behavior (`WebPanel.cpp:49-53`) and `on_new_window` top-level tab replacement (`PluginPages.cpp:132-138`).
- **`[MEDIUM-3]`** Clarified IPv4 literal vs. hostname DNS lookup in LAN-IP detection, added invalid/unspecified/loopback/link-local guards, and required `len(fields) >= 8` + `fields[6].lower() == "typ"` before rewriting `a=candidate:` index 4.
- **`[LOW-1]`** Clarified `fixCrealitySDP` strips format `96` + `x-google-*` for `pion/webrtc` `SetAnswer` compatibility (`client_creality.go:126-158`).
- **`[LOW-2]`** Noted `PluginPage::page_html()` calls `detach_capability()` when `get_ui()` raises (`PluginPages.cpp:121-129`).

### Re-Audit — **`PASS`** (`BLOCKER: 0`, `HIGH: 0`, `MEDIUM: 0`, `LOW: 0`)
- All 7 findings verified resolved against `v2.5.4` sources and CPython `http.client` audit event order.
- Privacy check: **PASS** (zero personal IPs, usernames, or local filesystem paths).
