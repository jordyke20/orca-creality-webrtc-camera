"""Comprehensive 7-part test harness for the standalone k2pro_camera_plugin.py."""

from __future__ import annotations

import ast
import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import ipaddress
import json
from pathlib import Path
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from typing import Any
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PATH = REPO_ROOT / "k2pro_camera_plugin.py"

SAMPLE_ANSWER_SDP = (
    "v=0\r\n"
    "o=- 1495799811084970 1495799811084970 IN IP4 0.0.0.0\r\n"
    "s=-\r\n"
    "t=0 0\r\n"
    "m=video 9 UDP/TLS/RTP/SAVPF 96 120\r\n"
    "a=rtpmap:96 H264/90000\r\n"
    "a=rtpmap:120 H264/90000\r\n"
    "a=sendonly\r\n"
)

_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_LOCAL_USER_PATH_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][A-Za-z0-9._-]+", re.IGNORECASE)
_SAFE_IPV4_NETWORKS = (
    ipaddress.IPv4Network("0.0.0.0/32"),
    ipaddress.IPv4Network("127.0.0.0/32"),
    ipaddress.IPv4Network("127.0.0.1/32"),
    ipaddress.IPv4Network("10.0.0.0/24"),
    ipaddress.IPv4Network("172.16.0.0/24"),
    ipaddress.IPv4Network("192.168.0.0/32"),
    ipaddress.IPv4Network("192.168.1.0/24"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("224.0.0.0/24"),
    ipaddress.IPv4Network("240.0.0.0/24"),
)


class _MockPrinterHandler(BaseHTTPRequestHandler):
    """Local mock HTTP server simulating Creality K2 Pro port 8000 signaling."""

    behavior: dict[str, Any] = {}

    def log_message(self, format: str, *args: object) -> None:
        """Silence stdlib HTTP server stderr noise during tests."""

    def do_POST(self) -> None:
        """Record incoming request and emit configured response."""
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.behavior["last_path"] = self.path
        self.behavior["last_content_type"] = self.headers.get("Content-Type")
        self.behavior["last_body"] = body

        delay = float(self.behavior.get("delay", 0.0))
        if delay > 0:
            time.sleep(delay)

        status = int(self.behavior.get("status", 200))
        resp_body = self.behavior.get("response_body", b"")
        assert isinstance(resp_body, bytes)

        try:
            self.send_response(status)
            self.send_header("Content-Type", "plain/text")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)
        except OSError:
            pass


def build_mock_orca_module() -> tuple[types.ModuleType, dict[str, Any]]:
    """Create a faithful OrcaSlicer v2.5.4 mock ``orca`` module for testing.

    Enforces the exact contract verified in ``docs/SPEC_CONTRACT.md``:
    - ``@orca.plugin`` requires a single ``orca.base`` subclass
    - ``orca.register_capability`` requires a ``PythonPluginBase`` subclass
    - ``orca.request_permissions`` validates the v2.5.4 7-parameter signature
    - ``orca.pages.PagesPluginCapabilityBase`` exposes config & message APIs

    Returns:
        Tuple of ``(mock_orca_module, capture_state)``.
    """
    state: dict[str, Any] = {
        "package_classes": [],
        "capabilities": [],
        "permissions": [],
        "in_discovery": False,
    }

    orca_mod = types.ModuleType("orca")
    pages_mod = types.ModuleType("orca.pages")

    class PluginType:
        """Mock enum matching orca.PluginType."""

        Pages = "Pages"

    class PythonPluginBase:
        """Mock root capability base matching orca.PythonPluginBase."""

        def __init__(self) -> None:
            self._stored_config: str = "{}"
            self._stored_version: str = ""
            self._config_calls: list[tuple[str, int]] = []

        def get_name(self) -> str:
            raise NotImplementedError

        def get_type(self) -> str:
            return PluginType.Pages

        def get_default_config(self) -> dict[str, Any]:
            return {}

        def get_config(self) -> str:
            self._config_calls.append(("get_config", threading.get_ident()))
            return self._stored_config

        def get_config_version(self) -> str:
            self._config_calls.append(("get_config_version", threading.get_ident()))
            return self._stored_version

        def save_config(self, config: str) -> bool:
            parsed = json.loads(config)
            if not isinstance(parsed, dict):
                return False
            self._stored_config = json.dumps(parsed)
            self._stored_version = "1.0.0"
            return True

        def on_load(self) -> None:
            pass

        def on_unload(self) -> None:
            pass

    class PagesPluginCapabilityBase(PythonPluginBase):
        """Mock Pages capability base matching orca.pages.PagesPluginCapabilityBase."""

        def __init__(self) -> None:
            super().__init__()
            self.posted_messages: list[dict[str, Any]] = []
            self._message_event = threading.Event()

        def get_ui(self) -> str:
            raise NotImplementedError

        def get_icon(self) -> str:
            return ""

        def on_message(self, data: Any) -> None:
            pass

        def post_message(self, data: Any) -> None:
            # Round-trip through JSON to verify py_to_json serializability.
            serialized = json.loads(json.dumps(data))
            self.posted_messages.append(serialized)
            self._message_event.set()

    class OrcaBase:
        """Mock package base matching orca.base."""

        def register_capabilities(self) -> None:
            pass

    def plugin_decorator(cls: type[Any]) -> type[Any]:
        if not issubclass(cls, OrcaBase):
            raise TypeError("@orca.plugin class must subclass orca.base")
        state["package_classes"].append(cls)
        return cls

    def register_capability(cls: type[Any]) -> None:
        if not state["in_discovery"]:
            raise ValueError("register_capability() called outside discovery")
        if not isinstance(cls, type) or not issubclass(cls, PythonPluginBase):
            raise ValueError("Registered class must subclass PythonPluginBase")
        state["capabilities"].append(cls)

    def request_permissions(
        fs_read: list[str] | None = None,
        fs_readwrite: list[str] | None = None,
        network_http: list[str] | None = None,
        network_socket: list[str] | None = None,
        process: list[str] | None = None,
        threading: bool = False,
        network: list[str] | None = None,
    ) -> None:
        if not state["in_discovery"]:
            raise ValueError("request_permissions() called outside discovery")
        for bucket_name, items in (
            ("fs_read", fs_read or []),
            ("fs_readwrite", fs_readwrite or []),
            ("network_http", network_http or []),
            ("network_socket", network_socket or []),
            ("process", process or []),
            ("network", network or []),
        ):
            for entry in items:
                if not entry:
                    raise ValueError(f"Empty target in {bucket_name}")
        state["permissions"].append(
            {
                "fs_read": list(fs_read or []),
                "fs_readwrite": list(fs_readwrite or []),
                "network_http": list(network_http or []),
                "network_socket": list(network_socket or []),
                "process": list(process or []),
                "threading": bool(threading),
                "network": list(network or []),
            }
        )

    pages_mod.PagesPluginCapabilityBase = PagesPluginCapabilityBase  # type: ignore[attr-defined]
    orca_mod.PluginType = PluginType  # type: ignore[attr-defined]
    orca_mod.PythonPluginBase = PythonPluginBase  # type: ignore[attr-defined]
    orca_mod.base = OrcaBase  # type: ignore[attr-defined]
    orca_mod.plugin = plugin_decorator  # type: ignore[attr-defined]
    orca_mod.register_capability = register_capability  # type: ignore[attr-defined]
    orca_mod.request_permissions = request_permissions  # type: ignore[attr-defined]
    orca_mod.pages = pages_mod  # type: ignore[attr-defined]

    return orca_mod, state


def load_plugin_module(
    plugin_file: Path, module_name: str = "k2pro_camera_plugin_test"
) -> tuple[types.ModuleType, dict[str, Any]]:
    """Import ``plugin_file`` with a fresh mock ``orca`` module and run registration."""
    orca_mod, state = build_mock_orca_module()
    previous_orca = sys.modules.get("orca")
    previous_pages = sys.modules.get("orca.pages")
    sys.modules["orca"] = orca_mod
    sys.modules["orca.pages"] = orca_mod.pages  # type: ignore[attr-defined]
    try:
        spec = importlib.util.spec_from_file_location(module_name, plugin_file)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)

        if len(state["package_classes"]) != 1:
            raise AssertionError(
                f"Expected exactly 1 @orca.plugin class, found {len(state['package_classes'])}"
            )
        pkg_instance = state["package_classes"][0]()
        state["in_discovery"] = True
        try:
            pkg_instance.register_capabilities()
        finally:
            state["in_discovery"] = False
        return module, state
    finally:
        sys.modules.pop(module_name, None)
        if previous_orca is not None:
            sys.modules["orca"] = previous_orca
        else:
            sys.modules.pop("orca", None)
        if previous_pages is not None:
            sys.modules["orca.pages"] = previous_pages
        else:
            sys.modules.pop("orca.pages", None)


def parse_orca_pep723_block(raw_bytes: bytes) -> dict[str, Any]:
    """Mirror OrcaSlicer v2.5.4 ``PluginFsUtils.cpp::parse_pep723_toml`` strictly.

    Enforces the exact v2.5.4 parser invariants documented in
    ``docs/SPEC_CONTRACT.md`` §2.2:
    - No UTF-8 BOM
    - Exact ``# /// script`` and ``# ///`` delimiters without trailing spaces
    - No second column-0 ``# /// script`` anywhere in the file
    - No inline ``#`` comments on key/value lines
    - Only recognized keys in root and ``[tool.orcaslicer.plugin]``
    """
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raise AssertionError("Plugin file must not start with a UTF-8 BOM.")
    text = raw_bytes.decode("utf-8")
    lines = text.splitlines()

    script_open_count = sum(1 for line in lines if line == "# /// script")
    if script_open_count != 1:
        raise AssertionError(
            f"Expected exactly 1 column-0 '# /// script' line, found {script_open_count}."
        )

    in_block = False
    toml_lines: list[str] = []
    for line in lines:
        if not in_block:
            if line == "# /// script":
                in_block = True
            elif line.rstrip() == "# /// script":
                raise AssertionError("Delimiter '# /// script' has trailing whitespace.")
            continue
        if line == "# ///":
            in_block = False
            break
        if line.rstrip() == "# ///":
            raise AssertionError("Delimiter '# ///' has trailing whitespace.")
        if line == "#":
            toml_lines.append("")
        elif line.startswith("# "):
            toml_lines.append(line[2:])
        else:
            raise AssertionError(f"Malformed PEP 723 comment line: {line!r}")

    if in_block:
        raise AssertionError("Unclosed PEP 723 metadata block.")

    section = "root"
    parsed: dict[str, Any] = {"root": {}, "plugin": {}}
    allowed_root = {"requires-python", "dependencies"}
    allowed_plugin = {"name", "description", "author", "version"}

    for line in toml_lines:
        trimmed = line.strip()
        if not trimmed or trimmed.startswith("#"):
            continue
        if trimmed.startswith("["):
            if trimmed == "[tool.orcaslicer.plugin]":
                section = "plugin"
            else:
                raise AssertionError(f"Unexpected PEP 723 table header: {trimmed!r}")
            continue
        if "=" not in trimmed:
            raise AssertionError(f"Expected key = value line, got {trimmed!r}")
        key, raw_val = [part.strip() for part in trimmed.split("=", 1)]
        if section == "root":
            if key not in allowed_root:
                raise AssertionError(f"Unsupported root PEP 723 key: {key!r}")
            if key == "dependencies":
                if raw_val != "[]":
                    raise AssertionError(f"Plugin must have dependencies = [], got {raw_val!r}")
                parsed["root"][key] = []
            else:
                if not (raw_val.startswith('"') and raw_val.endswith('"')):
                    raise AssertionError(f"Expected double-quoted value for {key}: {raw_val!r}")
                parsed["root"][key] = raw_val[1:-1]
        else:
            if key not in allowed_plugin:
                raise AssertionError(f"Unsupported [tool.orcaslicer.plugin] key: {key!r}")
            if not (raw_val.startswith('"') and raw_val.endswith('"')):
                raise AssertionError(f"Expected double-quoted value for {key}: {raw_val!r}")
            parsed["plugin"][key] = raw_val[1:-1]

    return parsed


class TestPluginHarness(unittest.TestCase):
    """7-part verification harness for k2pro_camera_plugin.py."""

    printer_server: HTTPServer
    printer_thread: threading.Thread
    printer_port: int

    @classmethod
    def setUpClass(cls) -> None:
        """Start local mock K2 Pro signaling HTTP server for round-trip tests."""
        cls.printer_server = HTTPServer(("127.0.0.1", 0), _MockPrinterHandler)
        cls.printer_port = int(cls.printer_server.server_address[1])
        cls.printer_thread = threading.Thread(
            target=cls.printer_server.serve_forever, daemon=True
        )
        cls.printer_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        """Shut down local mock K2 Pro signaling HTTP server."""
        cls.printer_server.shutdown()
        cls.printer_server.server_close()

    def setUp(self) -> None:
        """Reset mock printer behavior before each test."""
        _MockPrinterHandler.behavior = {}

    def test_1_syntax_ast_py_compile_and_stdlib_only_imports(self) -> None:
        """Verify syntax, bytecode compilation, and zero third-party imports."""
        source = PLUGIN_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(PLUGIN_PATH))

        with tempfile.TemporaryDirectory() as tmpdir:
            compiled = Path(tmpdir) / "k2pro_camera_plugin.pyc"
            py_compile.compile(str(PLUGIN_PATH), cfile=str(compiled), doraise=True)
            self.assertTrue(compiled.exists())

        allowed_top_level = set(sys.stdlib_module_names) | {"orca"}
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".", 1)[0])

        non_stdlib = sorted(imported - allowed_top_level)
        self.assertEqual(non_stdlib, [], msg=f"Forbidden external imports: {non_stdlib}")
        self.assertIn("orca", imported)

    def test_2_standalone_isolation_outside_repo(self) -> None:
        """Copy only k2pro_camera_plugin.py to an empty temp dir and verify standalone load."""
        with tempfile.TemporaryDirectory() as tmpdir:
            isolated_file = Path(tmpdir) / "k2pro_camera_plugin.py"
            shutil.copy2(PLUGIN_PATH, isolated_file)

            # Temporarily scrub repo root from sys.path to prove zero repo coupling.
            saved_path = list(sys.path)
            sys.path = [p for p in sys.path if Path(p or ".").resolve() != REPO_ROOT]
            try:
                module, state = load_plugin_module(isolated_file, "isolated_k2pro_plugin")
            finally:
                sys.path = saved_path

            self.assertEqual(len(state["package_classes"]), 1)
            self.assertEqual(len(state["capabilities"]), 1)
            self.assertEqual(len(state["permissions"]), 1)
            perm = state["permissions"][0]
            self.assertTrue(perm["threading"])
            self.assertEqual(perm["fs_read"], [])
            self.assertEqual(perm["fs_readwrite"], [])
            self.assertEqual(perm["network_http"], [])
            self.assertEqual(perm["network_socket"], [])
            self.assertEqual(perm["process"], [])
            self.assertEqual(perm["network"], [])

            cap_cls = state["capabilities"][0]
            cap = cap_cls()
            name = cap.get_name()
            self.assertTrue(isinstance(name, str) and len(name) > 0)
            self.assertNotIn(";", name)

            defaults = cap.get_default_config()
            self.assertIsInstance(defaults, dict)
            self.assertEqual(defaults["printer_ip"], "")
            self.assertEqual(defaults["fluidd_port"], 4408)
            self.assertEqual(defaults["camera_port"], 8000)
            self.assertTrue(callable(getattr(module, "exchange_creality_sdp", None)))

            html_doc = cap.get_ui()
            self.assertIn("<!DOCTYPE html>", html_doc)

    def test_3_pep723_metadata_matches_v254_parser_and_contract(self) -> None:
        """Verify PEP 723 header passes strict OrcaSlicer v2.5.4 parsing rules."""
        meta = parse_orca_pep723_block(PLUGIN_PATH.read_bytes())
        self.assertEqual(meta["root"]["requires-python"], ">=3.12")
        self.assertEqual(meta["root"]["dependencies"], [])
        self.assertTrue(meta["plugin"]["name"])
        self.assertTrue(meta["plugin"]["description"])
        self.assertTrue(meta["plugin"]["author"])
        self.assertEqual(meta["plugin"]["version"], "1.0.0")

    def test_4_config_validation_rejects_malicious_and_broken_values(self) -> None:
        """Verify config parser rejects XSS, bad IPs, invalid ports, and bad types."""
        module, _ = load_plugin_module(PLUGIN_PATH)

        # Empty printer_ip is unconfigured (not an error).
        settings, err = module.parse_and_validate_config("{}")
        self.assertIsNone(settings)
        self.assertIsNone(err)

        settings_ws, err_ws = module.parse_and_validate_config('{"printer_ip": "   "}')
        self.assertIsNone(settings_ws)
        self.assertIsNone(err_ws)

        bad_configs = [
            "{not-json",
            "[]",
            json.dumps({"printer_ip": '192.168.1.1" onload="alert(1)'}),
            json.dumps({"printer_ip": "192.168.1.50<script>alert(1)</script>"}),
            json.dumps({"printer_ip": "http://192.168.1.50"}),
            json.dumps({"printer_ip": "192.168.1.50 4408"}),
            json.dumps({"printer_ip": "192.168.1.999"}),
            json.dumps({"printer_ip": "0.0.0.0"}),
            json.dumps({"printer_ip": 12345}),
            json.dumps({"printer_ip": "192.168.1.50", "fluidd_port": 99999}),
            json.dumps({"printer_ip": "192.168.1.50", "fluidd_port": 0}),
            json.dumps({"printer_ip": "192.168.1.50", "fluidd_port": "4408"}),
            json.dumps({"printer_ip": "192.168.1.50", "camera_port": True}),
            json.dumps({"printer_ip": "192.168.1.50", "camera_port": -1}),
            json.dumps({"printer_ip": "192.168.1.50", "camera_panel_width": 5}),
            json.dumps({"printer_ip": "192.168.1.50", "camera_panel_width": 95}),
            json.dumps({"printer_ip": "192.168.1.50", "auto_reconnect": "yes"}),
        ]
        for raw in bad_configs:
            with self.subTest(raw=raw):
                s, e = module.parse_and_validate_config(raw)
                self.assertIsNone(s)
                self.assertTrue(isinstance(e, str) and len(e) > 0)

        valid_json = json.dumps(
            {
                "printer_ip": " 192.168.1.50 ",
                "fluidd_port": 4408,
                "camera_port": 8000,
                "camera_panel_width": 50,
                "auto_reconnect": False,
            }
        )
        valid_settings, valid_err = module.parse_and_validate_config(valid_json)
        self.assertIsNone(valid_err)
        self.assertIsNotNone(valid_settings)
        self.assertEqual(valid_settings.printer_ip, "192.168.1.50")
        self.assertEqual(valid_settings.fluidd_url, "http://192.168.1.50:4408/")
        self.assertEqual(valid_settings.camera_panel_width, 50)
        self.assertFalse(valid_settings.auto_reconnect)

    def test_5_on_message_roundtrips_and_thread_safety(self) -> None:
        """Test ready, SDP handshake, timeout, PermissionError, bad JSON, and unknown types."""
        module, state = load_plugin_module(PLUGIN_PATH)
        cap = state["capabilities"][0]()

        # Thread-safety invariant (HIGH-1): on_load() MUST NOT call get_config().
        cap.on_load()
        self.assertEqual(cap._config_calls, [])

        # UI-thread ready message seeds defaults and returns unconfigured state.
        cap.on_message({"type": "ready"})
        self.assertEqual(len(cap.posted_messages), 1)
        self.assertEqual(cap.posted_messages[-1]["type"], "config")
        self.assertFalse(cap.posted_messages[-1]["configured"])
        self.assertIn("printer_ip", json.loads(cap.get_config()))

        # Configure mock printer endpoint on 127.0.0.1.
        cap.save_config(
            json.dumps(
                {
                    "printer_ip": "127.0.0.1",
                    "fluidd_port": 4408,
                    "camera_port": self.printer_port,
                    "camera_panel_width": 42,
                    "auto_reconnect": True,
                }
            )
        )

        # (a) Successful SDP handshake off the UI thread.
        raw_json = json.dumps({"type": "answer", "sdp": SAMPLE_ANSWER_SDP}).encode("utf-8")
        _MockPrinterHandler.behavior = {
            "status": 200,
            "response_body": base64.b64encode(raw_json),
        }
        cap.posted_messages.clear()
        cap._message_event.clear()
        offer_sdp = (
            "v=0\r\n"
            "a=candidate:1 1 udp 2113937151 browser-host.local 54321 typ host\r\n"
        )
        t0 = time.monotonic()
        cap.on_message({"type": "webrtc_offer", "request_id": 1, "sdp": offer_sdp})
        ui_elapsed = time.monotonic() - t0
        self.assertLess(ui_elapsed, 0.25, "on_message must not block UI thread")
        self.assertTrue(cap._message_event.wait(timeout=3.0))

        reply = cap.posted_messages[-1]
        self.assertEqual(reply["type"], "signaling_answer")
        self.assertEqual(reply["request_id"], 1)
        self.assertEqual(reply["sdp"], SAMPLE_ANSWER_SDP)
        self.assertEqual(_MockPrinterHandler.behavior["last_path"], "/call/webrtc_local")
        self.assertEqual(_MockPrinterHandler.behavior["last_content_type"], "plain/text")
        sent_obj = json.loads(
            base64.b64decode(_MockPrinterHandler.behavior["last_body"]).decode("utf-8")
        )
        self.assertIn("127.0.0.1 54321 typ host", sent_obj["sdp"])
        self.assertNotIn("browser-host.local", sent_obj["sdp"])

        # Verify every get_config() call happened exclusively on the main UI thread.
        ui_tid = threading.get_ident()
        for call_name, tid in cap._config_calls:
            self.assertEqual(
                tid, ui_tid, msg=f"{call_name} called off UI thread ({tid} != {ui_tid})"
            )

        # (b) Timeout / unreachable printer produces non-blocking signaling_error.
        _MockPrinterHandler.behavior = {"status": 200, "delay": 0.4, "response_body": b""}
        cap.posted_messages.clear()
        cap._message_event.clear()
        with mock.patch.object(module, "SIGNALING_TIMEOUT_SECONDS", 0.15):
            # Patch default parameter via exchange_creality_sdp wrapper.
            orig_exchange = module.exchange_creality_sdp

            def fast_timeout_exchange(settings: Any, sdp: str) -> Any:
                return orig_exchange(settings, sdp, timeout=0.15)

            with mock.patch.object(module, "exchange_creality_sdp", side_effect=fast_timeout_exchange):
                t0 = time.monotonic()
                cap.on_message({"type": "webrtc_offer", "request_id": 2, "sdp": "v=0\r\n"})
                self.assertLess(time.monotonic() - t0, 0.1)
                self.assertTrue(cap._message_event.wait(timeout=3.0))

        timeout_reply = cap.posted_messages[-1]
        self.assertEqual(timeout_reply["type"], "signaling_error")
        self.assertEqual(timeout_reply["request_id"], 2)
        self.assertEqual(timeout_reply["code"], "timeout")

        # (c) Off-main-thread Audit Hook PermissionError produces actionable prompt hint.
        cap.posted_messages.clear()
        cap._message_event.clear()
        with mock.patch.object(
            module, "exchange_creality_sdp", side_effect=PermissionError("audit denied")
        ):
            cap.on_message({"type": "webrtc_offer", "request_id": 3, "sdp": "v=0\r\n"})
            self.assertTrue(cap._message_event.wait(timeout=3.0))

        perm_reply = cap.posted_messages[-1]
        self.assertEqual(perm_reply["type"], "signaling_error")
        self.assertEqual(perm_reply["code"], "permission_required")
        self.assertIn("Herverbind", perm_reply["message"])

        # (d) Non-dict / malformed frontend payload (e.g. raw string when JSON fails).
        cap.posted_messages.clear()
        cap.on_message("not-a-json-object")
        self.assertEqual(cap.posted_messages[-1]["type"], "error")
        self.assertEqual(cap.posted_messages[-1]["code"], "invalid_message")

        cap.posted_messages.clear()
        cap.on_message({"type": "webrtc_offer", "request_id": 4, "sdp": ""})
        self.assertEqual(cap.posted_messages[-1]["type"], "signaling_error")
        self.assertEqual(cap.posted_messages[-1]["code"], "invalid_offer")

        # (e) Unknown message type handled cleanly without exception.
        cap.posted_messages.clear()
        cap.on_message({"type": "does_not_exist"})
        self.assertEqual(cap.posted_messages[-1]["type"], "error")
        self.assertEqual(cap.posted_messages[-1]["code"], "unknown_message_type")

        # (f) Oversized offer rejected synchronously on UI thread without spawning thread.
        cap.posted_messages.clear()
        with mock.patch("threading.Thread") as mock_thread:
            cap.on_message(
                {
                    "type": "webrtc_offer",
                    "request_id": 5,
                    "sdp": "v=0\r\n" + ("a" * (module.MAX_OFFER_SDP_BYTES + 16)),
                }
            )
            mock_thread.assert_not_called()
        self.assertEqual(cap.posted_messages[-1]["type"], "signaling_error")
        self.assertEqual(cap.posted_messages[-1]["code"], "invalid_offer")

        # (g) Plugin's own error branches: empty/busy, HTTP 503, invalid Base64.
        settings = module.PluginSettings(
            printer_ip="127.0.0.1",
            fluidd_port=4408,
            camera_port=self.printer_port,
            camera_panel_width=42,
            auto_reconnect=True,
        )
        for status_code, body, expected_code in (
            (200, b"", "busy"),
            (200, b"***bad-b64***", "busy"),
            (503, b"busy", "http_error"),
        ):
            with self.subTest(status_code=status_code, body=body):
                _MockPrinterHandler.behavior = {"status": status_code, "response_body": body}
                with self.assertRaises(module.CrealitySignalingError) as ctx:
                    module.exchange_creality_sdp(settings, "v=0\r\n", timeout=2.0)
                self.assertEqual(ctx.exception.code, expected_code)

        # (h) Empirical audit-event ordering: http.client.connect MUST fire first.
        _MockPrinterHandler.behavior = {
            "status": 200,
            "response_body": base64.b64encode(raw_json),
        }
        observed_events: list[tuple[str, tuple[Any, ...]]] = []
        recording_active = True

        def _audit_hook(event: str, args: tuple[Any, ...]) -> None:
            if recording_active and event.startswith(("http.", "socket.")):
                observed_events.append((event, args))

        sys.addaudithook(_audit_hook)
        try:
            module.exchange_creality_sdp(settings, "v=0\r\n", timeout=2.0)
        finally:
            recording_active = False

        self.assertTrue(observed_events, "Expected network audit events to fire")
        self.assertEqual(
            observed_events[0][0],
            "http.client.connect",
            msg=f"First network audit event must be http.client.connect, got {observed_events}",
        )

        # (i) Stale request_id and on_unload() suppress late worker posts.
        cap.posted_messages.clear()
        with cap._lock:
            cap._latest_request_id = 99
        cap._run_signaling_worker(settings, "v=0\r\n", request_id=98)
        self.assertEqual(cap.posted_messages, [])

        # (j) Semaphore exhaustion returns structured 'busy' error cleanly.
        cap.posted_messages.clear()
        with cap._lock:
            cap._latest_request_id = 100
        for _ in range(module.MAX_CONCURRENT_SIGNALING):
            cap._signaling_semaphore.acquire()
        try:
            cap._run_signaling_worker(settings, "v=0\r\n", request_id=100)
        finally:
            for _ in range(module.MAX_CONCURRENT_SIGNALING):
                cap._signaling_semaphore.release()
        self.assertEqual(cap.posted_messages[-1]["code"], "busy")

        cap.on_unload()
        cap.posted_messages.clear()
        with cap._lock:
            cap._latest_request_id = 101
        cap._run_signaling_worker(settings, "v=0\r\n", request_id=101)
        self.assertEqual(cap.posted_messages, [])

    def test_6_html_and_inline_js_verification(self) -> None:
        """Validate get_ui() HTML safety, bridge usage, cleanup hooks, and JS syntax."""
        _, state = load_plugin_module(PLUGIN_PATH)
        cap = state["capabilities"][0]()
        html_doc = cap.get_ui()

        self.assertIn("<!DOCTYPE html>", html_doc)
        self.assertIn("window.orca.postMessage", html_doc)
        self.assertIn("window.orca.onMessage", html_doc)
        self.assertIn("RTCPeerConnection", html_doc)
        self.assertIn('direction: "recvonly"', html_doc)
        self.assertIn("beforeunload", html_doc)
        self.assertIn("pagehide", html_doc)
        self.assertIn("visibilitychange", html_doc)
        self.assertIn("MAX_AUTO_RECONNECT_ATTEMPTS", html_doc)
        self.assertIn("clearReconnectTimer", html_doc)
        self.assertIn("cancelActiveSession", html_doc)

        # Forbidden patterns per SPEC_CONTRACT.md & security rules.
        self.assertNotIn("innerHTML", html_doc)
        self.assertNotIn('target="_blank"', html_doc)
        self.assertNotIn("window.open", html_doc)
        self.assertNotIn("/call/webrtc_local", html_doc)
        self.assertNotIn("fetch(", html_doc)

        scripts = re.findall(r"<script>([\s\S]*?)</script>", html_doc)
        self.assertEqual(len(scripts), 1, "Expected exactly one inline <script> block")
        js_code = scripts[0]

        # String- and comment-aware delimiter stack verification.
        stack: list[str] = []
        pairs = {"{": "}", "(": ")", "[": "]"}
        closers = set(pairs.values())
        i = 0
        n = len(js_code)
        while i < n:
            ch = js_code[i]
            nxt = js_code[i + 1] if i + 1 < n else ""
            if ch == "/" and nxt == "/":
                end = js_code.find("\n", i + 2)
                i = n if end == -1 else end + 1
                continue
            if ch == "/" and nxt == "*":
                end = js_code.find("*/", i + 2)
                self.assertNotEqual(end, -1, "Unterminated JS block comment")
                i = end + 2
                continue
            if ch in ('"', "'", "`"):
                quote = ch
                i += 1
                closed = False
                while i < n:
                    if js_code[i] == "\\":
                        i += 2
                        continue
                    if js_code[i] == quote:
                        closed = True
                        i += 1
                        break
                    i += 1
                self.assertTrue(closed, f"Unterminated JS string literal ({quote})")
                continue
            if ch in pairs:
                stack.append(pairs[ch])
            elif ch in closers:
                self.assertTrue(stack, f"Unmatched JS closing delimiter {ch!r} at offset {i}")
                expected = stack.pop()
                self.assertEqual(
                    ch, expected, f"Mismatched JS delimiter: expected {expected!r}, got {ch!r}"
                )
            i += 1
        self.assertEqual(stack, [], f"Unclosed JS delimiters remaining: {stack}")

        # Verify every getElementById(...) target exists in the HTML document.
        html_ids = set(re.findall(r'\bid="([^"]+)"', html_doc))
        for dom_id in re.findall(r'getElementById\("([^"]+)"\)', js_code):
            self.assertIn(dom_id, html_ids, msg=f"Missing HTML element id={dom_id!r}")

        # Full parser syntax check with Node.js if installed on the system.
        node_bin = shutil.which("node")
        if node_bin:
            with tempfile.TemporaryDirectory() as tmpdir:
                js_path = Path(tmpdir) / "page.js"
                js_path.write_text(js_code, encoding="utf-8")
                proc = subprocess.run(
                    [node_bin, "--check", str(js_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    msg=f"Inline JS syntax error:\n{proc.stderr}",
                )

    def test_7_documentation_typing_consistency_and_privacy(self) -> None:
        """Verify docstrings, type hints, docs key parity, and zero personal data."""
        source = PLUGIN_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(PLUGIN_PATH))

        self.assertIsNotNone(ast.get_docstring(tree), "Module docstring missing")

        missing_docs: list[str] = []
        missing_hints: list[str] = []

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if not node.name.startswith("_") and not ast.get_docstring(node):
                    missing_docs.append(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.returns is None:
                    missing_hints.append(f"{node.name}:return")
                for arg in node.args.args + node.args.kwonlyargs:
                    if arg.annotation is None:
                        missing_hints.append(f"{node.name}:{arg.arg}")
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if not item.name.startswith("_") and not ast.get_docstring(item):
                            missing_docs.append(f"{node.name}.{item.name}")
                        if item.returns is None:
                            missing_hints.append(f"{node.name}.{item.name}:return")
                        for arg in item.args.args + item.args.kwonlyargs:
                            if arg.arg in ("self", "cls"):
                                continue
                            if arg.annotation is None:
                                missing_hints.append(f"{node.name}.{item.name}:{arg.arg}")

        self.assertEqual(missing_docs, [], msg=f"Missing docstrings: {missing_docs}")
        self.assertEqual(missing_hints, [], msg=f"Missing type hints: {missing_hints}")

        # Verify README.md documents every key from get_default_config().
        readme_path = REPO_ROOT / "README.md"
        if readme_path.exists():
            readme_text = readme_path.read_text(encoding="utf-8")
            _, state = load_plugin_module(PLUGIN_PATH)
            defaults = state["capabilities"][0]().get_default_config()
            for key in defaults:
                self.assertIn(
                    key,
                    readme_text,
                    msg=f"Config key {key!r} missing from README.md",
                )

        # Privacy scan across the entire repository working tree.
        for path in REPO_ROOT.rglob("*"):
            if ".git" in path.parts or "__pycache__" in path.parts or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            rel = path.relative_to(REPO_ROOT)

            path_match = _LOCAL_USER_PATH_RE.search(text)
            self.assertIsNone(
                path_match,
                msg=f"Local user path {path_match.group(0)!r} found in {rel}"
                if path_match
                else "",
            )

            for match in _IPV4_RE.findall(text):
                try:
                    ip_obj = ipaddress.IPv4Address(match)
                except ValueError:
                    continue
                is_safe = any(ip_obj in net for net in _SAFE_IPV4_NETWORKS)
                self.assertTrue(
                    is_safe,
                    msg=f"Non-allowlisted IPv4 literal {match!r} found in {rel}",
                )


if __name__ == "__main__":
    unittest.main()
