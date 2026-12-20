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

---

## Validatieronde 1 — Standalone Protocol Verifier (`tests/test_k2_webrtc.py`, `tests/test_protocol_unit.py`)

### Initial Audit — `FAIL` (`BLOCKER: 1`, `HIGH: 2`, `MEDIUM: 2`, `LOW: 5`)
- **`[BLOCKER-1]`** Privacy test embedded real personal LAN IPs via string concatenation. Replaced with an IPv4 placeholder allowlist (`_SAFE_IPV4_NETWORKS`) and generic user-path regex (`_LOCAL_USER_PATH_RE`).
- **`[HIGH-1]`** `VerifierRequestHandler` lacked a per-connection socket timeout, truncated-body check (`len(raw_body) != content_length`), and `BrokenPipeError`/`TimeoutError` handling. Fixed in `setup()`, `do_POST()`, and `_send_bytes()`.
- **`[HIGH-2]`** Browser JS lacked `AbortController` cancellation for ICE gathering timers and in-flight `/api/offer` requests, terminal `failed` peer cleanup, post-`setRemoteDescription` sequence guard, and `beforeunload`/`pagehide` sequence bump. All fixed.
- **`[MEDIUM-1]`** `decode_creality_answer` now strips embedded `\r`/`\n` line wraps before strict Base64 decoding (matching Go's `base64.StdEncoding`).
- **`[MEDIUM-2]`** Added `TestVerifierHttpServer` covering `GET /`, 404, HTML escaping, `/api/offer` happy path, upstream 502/504, 415 non-JSON, 400 malformed/oversized, and raw TCP premature-EOF truncation.
- **`[LOW-1..5]`** Handled bare `\r` EOLs in `rewrite_mdns_candidates`, rejected multicast/reserved LAN IPs, rejected `0.0.0.0` and numeric-TLD typos in `validate_host`, enforced `Content-Type: application/json` on `/api/offer`, and added docstrings to all `test_*` methods.

### Re-Audit & Live Verification — **`PASS`** (`BLOCKER: 0`, `HIGH: 0`, `MEDIUM: 0`, `LOW: 0`)
- Automated unit tests: **19/19 OK** (`python -m unittest discover -s tests -v`).
- Live K2 Pro verification: Confirmed live moving H.264 WebRTC video stream in browser via local stdlib proxy (`POST /call/webrtc_local` -> `200 OK`, SDP answer `a=ssrc:1 cname:pear`).
- Checklist:
  - `[PASS]` LAN-IP detection with VPN/Docker/VirtualBox adapters active (UDP route lookup + safety filters)
  - `[PASS]` mDNS `.local` candidate rewriter strictly scoped to field index 4 of `a=candidate:`
  - `[PASS]` Timeout (5s), busy-stream errors, and thread/JS lifecycle cleanup
  - `[PASS]` Zero real personal IPs, usernames, or local paths in repo sources
  - `[PASS]` User confirmed live moving video stream from K2 Pro in browser

---

## Validatieronde 2 — Plugin Implementation, Harness & Docs (`k2pro_camera_plugin.py`, `tests/test_plugin_harness.py`, `README.md`, `docs/PROTOCOL.md`, `CHANGELOG.md`)

### Initial Audit — `FAIL` (`BLOCKER: 0`, `HIGH: 2`, `MEDIUM: 3`, `LOW: 5`)
- **`[HIGH-1]`** `reconnectTimer` was not cleared when ICE recovered from `disconnected` -> `connected`/`completed`, and `hideCameraBanner()` was not called on ICE recovery. Fixed across `oniceconnectionstatechange`, `onconnectionstatechange`, `onFrame`, and `loadedmetadata`.
- **`[HIGH-2]`** `scheduleAutoReconnect()` had no attempt cap and could retry infinitely on repeated ICE failure instead of retrying once as documented in `README.md`. Fixed with `MAX_AUTO_RECONNECT_ATTEMPTS = 1` resetting only on live frames or user-initiated reconnect/tab return.
- **`[MEDIUM-1]`** Post-`await setRemoteDescription` status/banner write could overwrite `"Live"` on a fast LAN. Guarded with `frameCount === 0 && activePc.connectionState !== "connected"`.
- **`[MEDIUM-2]`** Teardown paths bumped `connectSeq` without bumping `activeRequestId`, allowing late `signaling_error` messages to overwrite collapsed/unconfigured UI states. Fixed with `cancelActiveSession()`.
- **`[MEDIUM-3]`** Added direct harness tests in `tests/test_plugin_harness.py` for empirical `sys.addaudithook` ordering (`http.client.connect` first), plugin error branches, oversized offer UI-thread rejection, semaphore exhaustion, stale `request_id`/`on_unload` suppression, and string/comment-aware JS delimiter stack + DOM ID parity.
- **`[LOW-1, LOW-2, LOW-3, LOW-5]`** Bound `loadedmetadata` fallback to `AbortSignal`, preserved `"Live"` on ICE `completed`, prevented `Vernieuw Fluidd` from tearing down a live camera on the same target, rejected oversized offers before spawning a worker thread, and checked `_is_request_current` before posting worker errors.
- **`[LOW-4]`** Deferred creation of `LICENSE` file until Round 3 pre-push confirmation of license holder/year.

### Re-Audit — **`PASS`** (`BLOCKER: 0`, `HIGH: 0`, `MEDIUM: 0`, `LOW: 1` deferred pre-push `LICENSE`)
- Automated suite (`python -W default -m unittest discover -s tests -v`): **26/26 OK**, zero warnings, zero unused imports.
- Checklist:
  - `[PASS]` API-compliance 1-to-1 against `docs/SPEC_CONTRACT.md`
  - `[PASS]` Security & Audit Hook (minimal `threading=True`, empirical 1-prompt `http.client.connect` ordering, strict validation & zero `innerHTML`/XSS)
  - `[PASS]` UI responsiveness & resource cleanup (non-blocking worker, bounded reconnect, guaranteed socket/timer/peer cleanup)
  - `[PASS]` Code & docs consistency (all config keys, defaults, UI labels, and protocol details verified; `LICENSE` tracked for Round 3 pre-push)
  - `[PASS]` Static checks & 7-part harness including standalone isolation outside repo

---

## Validatieronde 3 — End-to-End Acceptance (OrcaSlicer `2.5.4`) & Pre-Push GitHub-Readiness Audit

### End-to-End Acceptance Test Matrix (OrcaSlicer `2.5.4` on Windows)
All 5 live tests executed by the user in OrcaSlicer `2.5.4` passed:
- `[PASS]` **1. Install & Permissions:** Local plugin install (`Install local plugin`), plugin + `K2 Pro Camera` capability activation, Audit Hook prompts, zero errors in `Diagnostics` and `python_*.log`.
- `[PASS]` **2. Cold Start:** `printer_ip` configured in `Config`, tab opened -> Fluidd (left) and live K2 Pro WebRTC H.264 video (right) rendered directly.
- `[PASS]` **3. Recovery:** `Herverbind` and tab switch to *Prepare* and back recovered cleanly without duplicate connections or a locked stream slot.
- `[PASS]` **4. Error Handling:** Unreachable IP produced clear UI error within timeout without freezing OrcaSlicer and without uncaught exceptions.
- `[PASS]` **5. Concurrent Client Check:** Competing Creality Print / Creality Cloud session surfaced clear actionable UI hint and recovered cleanly on `Herverbind`.

### Pre-Push GitHub-Readiness Audit — **`PASS`** (`BLOCKER: 0`, `HIGH: 0`, `MEDIUM: 0`, `LOW: 0` after `LOW-1` fix)
- **Privacy & Secret Scan (working tree + full `git log -p --all` + commit metadata):**
  - `[PASS]` Zero occurrences of personal LAN IPs, local usernames, machine hostnames, private email addresses, local filesystem paths, or tokens/keys across all tracked files and all commits.
  - `[PASS]` Every commit uses exclusively `jordyke20 <261668893+jordyke20@users.noreply.github.com>`.
- **Git Hygiene:**
  - `[PASS]` Clean `git status` on `main`, `git fsck --full` clean, valid `.gitignore`, all commits strictly follow Conventional Commits, all files UTF-8 without BOM.
- **Release Readiness:**
  - `[PASS]` `CHANGELOG.md` (`[1.0.0]`) matches `k2pro_camera_plugin.py` (`version = "1.0.0"`), MIT `LICENSE` present, `README.md` matches the tested OrcaSlicer `2.5.4` installation flow and repository tree (`LOW-1` resolved by listing `tests/__init__.py`).
  - `[PASS]` Standalone isolation test and full test suite re-verified: **26/26 OK**, zero warnings.




