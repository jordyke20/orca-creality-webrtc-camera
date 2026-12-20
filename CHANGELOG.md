# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-20

### Added
- Single-file standalone OrcaSlicer `2.5.4+` Pages plugin (`k2pro_camera_plugin.py`) with PEP 723 metadata (`dependencies = []`, Python standard library only).
- Responsive split-screen UI tab combining Fluidd (left pane) and live Creality K2 Pro WebRTC H.264 video (right pane), themed with OrcaSlicer's `--orca-*` CSS variables.
- Non-blocking background signaling worker thread using `http.client.HTTPConnection` with single-prompt OrcaSlicer Audit Hook compatibility (`orca.request_permissions(threading=True)` and bare-host `http.client.connect` ordering).
- Automatic route-accurate LAN IP detection and strict RFC 5245/8839 mDNS `.local` candidate rewriting on `a=candidate:` lines.
- Strict configuration validation (`printer_ip`, `fluidd_port`, `camera_port`, `camera_panel_width`, `auto_reconnect`) and XSS-safe rendering.
- Automatic `RTCPeerConnection` cleanup on reconnect, panel collapse, tab visibility changes, and page unload.
- Standalone Round 1 WebRTC verifier (`tests/test_k2_webrtc.py`), protocol unit tests (`tests/test_protocol_unit.py`), and 7-part plugin harness including standalone isolation testing (`tests/test_plugin_harness.py`).
- Full documentation (`README.md`, `docs/SPEC_CONTRACT.md`, `docs/PROTOCOL.md`, `docs/REVIEW_REPORT.md`).
