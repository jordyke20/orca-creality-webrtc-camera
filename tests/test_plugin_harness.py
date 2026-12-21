"""Comprehensive 7-part test harness for standalone creality_webrtc_camera_plugin.py (v2.0.1)."""

from __future__ import annotations

import ast
import base64
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import ipaddress
import json
from pathlib import Path
import py_compile
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
from typing import Any
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PATH = REPO_ROOT / "creality_webrtc_camera_plugin.py"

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
    """Local mock HTTP server simulating Creality port 8000 WebRTC signaling."""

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
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass


def _build_mock_orca(
    *,
    storage_dir: Path | None = None,
    active_print_host: str = "",
    active_printer_label: str = "Creality K2 Pro",
    on_ui_thread: bool = True,
) -> tuple[types.ModuleType, dict[str, Any]]:
    """Create a faithful in-memory stub of OrcaSlicer 2.5.4's ``orca`` module."""
    state: dict[str, Any] = {
        "plugins": [],
        "capabilities": [],
        "permissions": [],
        "active_print_host": active_print_host,
        "active_printer_label": active_printer_label,
        "on_ui_thread": on_ui_thread,
        "forbid_preset_bundle": False,
        "storage_dir": str(storage_dir) if storage_dir is not None else "",
    }

    orca_mod = types.ModuleType("orca")
    pages_mod = types.ModuleType("orca.pages")
    host_mod = types.ModuleType("orca.host")
    plugin_host_mod = types.ModuleType("orca.host.plugin")

    class _BasePlugin:
        def register_capabilities(self) -> None:
            pass

    class _PagesCapabilityBase:
        def __init__(self) -> None:
            self._config_json: str = "{}"
            self._config_version: str = ""
            self.posted_messages: list[Any] = []
            self.forbid_get_config: bool = False

        def get_config(self) -> str:
            if self.forbid_get_config:
                raise AssertionError("get_config() must NEVER be called off UI thread / in on_load()")
            return self._config_json

        def get_config_version(self) -> str:
            return self._config_version

        def save_config(self, json_str: str) -> None:
            self._config_json = json_str
            self._config_version = "2.0.0"

        def post_message(self, data: Any) -> None:
            self.posted_messages.append(data)

    class _PresetStub:
        def config_value(self, key: str) -> str | None:
            if key == "print_host":
                val = state["active_print_host"]
                return val if val is not None else None
            return None

        def label(self) -> str:
            return str(state["active_printer_label"])

    class _PresetBundleStub:
        def current_printer_preset(self) -> _PresetStub:
            return _PresetStub()

    def _plugin_decorator(cls: type) -> type:
        state["plugins"].append(cls)
        return cls

    def _register_capability(cap_cls: type) -> None:
        state["capabilities"].append(cap_cls)

    def _request_permissions(**kwargs: Any) -> None:
        state["permissions"].append(kwargs)

    def _app_info() -> dict[str, str]:
        if not state["on_ui_thread"]:
            raise RuntimeError("app_info() must be called on the main UI thread")
        return {"version": "2.5.4"}

    def _preset_bundle() -> _PresetBundleStub:
        if state["forbid_preset_bundle"]:
            raise AssertionError("preset_bundle() must NEVER be called in on_load()!")
        return _PresetBundleStub()

    def _storage() -> str:
        return str(state["storage_dir"])

    pages_mod.PagesPluginCapabilityBase = _PagesCapabilityBase  # type: ignore[attr-defined]
    plugin_host_mod.storage = _storage  # type: ignore[attr-defined]
    host_mod.plugin = plugin_host_mod  # type: ignore[attr-defined]
    host_mod.app_info = _app_info  # type: ignore[attr-defined]
    host_mod.preset_bundle = _preset_bundle  # type: ignore[attr-defined]

    orca_mod.base = _BasePlugin  # type: ignore[attr-defined]
    orca_mod.plugin = _plugin_decorator  # type: ignore[attr-defined]
    orca_mod.register_capability = _register_capability  # type: ignore[attr-defined]
    orca_mod.request_permissions = _request_permissions  # type: ignore[attr-defined]
    orca_mod.pages = pages_mod  # type: ignore[attr-defined]
    orca_mod.host = host_mod  # type: ignore[attr-defined]
    return orca_mod, state


def load_plugin_module(
    plugin_file: Path,
    *,
    storage_dir: Path | None = None,
    active_print_host: str = "",
    active_printer_label: str = "Creality K2 Pro",
    on_ui_thread: bool = True,
) -> tuple[types.ModuleType, dict[str, Any]]:
    """Dynamically load the standalone plugin against a fresh mock ``orca`` module."""
    orca_mod, state = _build_mock_orca(
        storage_dir=storage_dir,
        active_print_host=active_print_host,
        active_printer_label=active_printer_label,
        on_ui_thread=on_ui_thread,
    )
    prev_orca = sys.modules.get("orca")
    prev_pages = sys.modules.get("orca.pages")
    prev_host = sys.modules.get("orca.host")
    sys.modules["orca"] = orca_mod
    sys.modules["orca.pages"] = orca_mod.pages  # type: ignore[attr-defined]
    sys.modules["orca.host"] = orca_mod.host  # type: ignore[attr-defined]
    try:
        mod_name = f"_loaded_creality_plugin_{time.time_ns()}"
        spec = importlib.util.spec_from_file_location(mod_name, plugin_file)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        for plugin_cls in state["plugins"]:
            plugin_cls().register_capabilities()
        return module, state
    finally:
        if prev_orca is None:
            sys.modules.pop("orca", None)
        else:
            sys.modules["orca"] = prev_orca
        if prev_pages is None:
            sys.modules.pop("orca.pages", None)
        else:
            sys.modules["orca.pages"] = prev_pages
        if prev_host is None:
            sys.modules.pop("orca.host", None)
        else:
            sys.modules["orca.host"] = prev_host


def _validate_js_delimiters(js_code: str) -> None:
    """Verify balanced JS delimiters ignoring comments, strings, and templates."""
    stack: list[str] = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing = {")", "]", "}"}
    i = 0
    n = len(js_code)
    while i < n:
        ch = js_code[i]
        nxt = js_code[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and js_code[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (js_code[i] == "*" and js_code[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if js_code[i] == "\\":
                    i += 2
                    continue
                if js_code[i] == quote:
                    i += 1
                    break
                i += 1
            else:
                raise AssertionError(f"Unterminated JS string starting with {quote}")
            continue
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in closing:
            if not stack or stack[-1] != ch:
                raise AssertionError(f"Unmatched JS delimiter {ch!r} at offset {i}")
            stack.pop()
        i += 1
    if stack:
        raise AssertionError(f"Unclosed JS delimiters remaining: {stack}")


class TestPluginHarness(unittest.TestCase):
    """7-part automated verification harness for creality_webrtc_camera_plugin.py."""

    mock_server: HTTPServer
    mock_thread: threading.Thread
    mock_port: int

    @classmethod
    def setUpClass(cls) -> None:
        """Start local mock Creality signaling server on an ephemeral port."""
        cls.mock_server = HTTPServer(("127.0.0.1", 0), _MockPrinterHandler)
        cls.mock_port = int(cls.mock_server.server_address[1])
        cls.mock_thread = threading.Thread(
            target=cls.mock_server.serve_forever, daemon=True
        )
        cls.mock_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        """Stop the local mock signaling server cleanly."""
        cls.mock_server.shutdown()
        cls.mock_server.server_close()

    def setUp(self) -> None:
        """Reset mock printer behavior before each test."""
        _MockPrinterHandler.behavior = {}

    def test_1_syntax_ast_py_compile_and_stdlib_only_imports(self) -> None:
        """Verify syntax, bytecode compilation, and zero third-party imports."""
        source = PLUGIN_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(PLUGIN_PATH))

        with tempfile.TemporaryDirectory() as tmp:
            compiled = Path(tmp) / "creality_webrtc_camera_plugin.pyc"
            py_compile.compile(str(PLUGIN_PATH), cfile=str(compiled), doraise=True)
            self.assertTrue(compiled.exists())

        allowed = set(sys.stdlib_module_names) | {"__future__", "orca"}
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".", 1)[0])

        third_party = sorted(imported - allowed)
        self.assertEqual(third_party, [], msg=f"Forbidden non-stdlib imports: {third_party}")

    def test_2_standalone_isolation_outside_repo(self) -> None:
        """Copy only creality_webrtc_camera_plugin.py to an empty temp dir and verify load."""
        with tempfile.TemporaryDirectory() as tmp:
            isolated_dir = Path(tmp) / "isolated_plugin_root"
            storage_dir = Path(tmp) / "plugin_storage"
            isolated_dir.mkdir()
            isolated_file = isolated_dir / PLUGIN_PATH.name
            shutil.copy2(PLUGIN_PATH, isolated_file)

            # Confirm the copied file is completely alone in isolated_dir.
            self.assertEqual([p.name for p in isolated_dir.iterdir()], [PLUGIN_PATH.name])

            module, state = load_plugin_module(
                isolated_file,
                storage_dir=storage_dir,
                active_print_host="creality-hi.local:4408",
                active_printer_label="Creality Hi",
            )
            self.assertEqual(len(state["plugins"]), 1)
            self.assertEqual(len(state["capabilities"]), 1)
            self.assertEqual(
                state["permissions"],
                [{"threading": True, "network": ["http://127.0.0.1"]}],
            )

            cap = state["capabilities"][0]()
            self.assertEqual(cap.get_name(), "Creality Camera")
            self.assertNotIn(";", cap.get_name())

            defaults = cap.get_default_config()
            self.assertIsInstance(defaults, dict)
            self.assertEqual(
                defaults,
                {
                    "printer_ip": "",
                    "fluidd_port": 4408,
                    "camera_port": 8000,
                    "webrtc_path": "/call/webrtc_local",
                    "device_ui_enabled": True,
                    "device_ui_port": 18408,
                    "camera_panel_width": 42,
                    "auto_reconnect": True,
                },
            )

            # Use device_ui_enabled=False in mirror so we don't collide with fixed port 18408.
            storage_dir.mkdir(parents=True, exist_ok=True)
            (storage_dir / "settings.json").write_text(
                json.dumps({"settings": {"device_ui_enabled": False}}),
                encoding="utf-8",
            )
            cap.forbid_get_config = True
            state["forbid_preset_bundle"] = True
            cap.on_load()  # Must NOT touch get_config() or preset_bundle()!

            cap.forbid_get_config = False
            state["forbid_preset_bundle"] = False
            cap._config_json = json.dumps({"device_ui_enabled": False})
            html_out = cap.get_ui()
            self.assertIn("<!DOCTYPE html>", html_out)
            self.assertEqual(module.PLUGIN_VERSION, "2.0.1")
            cap.on_unload()

    def test_3_pep723_metadata_matches_v254_parser_and_contract(self) -> None:
        """Verify PEP 723 header passes strict OrcaSlicer v2.5.4 parsing rules."""
        raw_bytes = PLUGIN_PATH.read_bytes()
        self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM breaks OrcaSlicer parser")
        self.assertNotIn(b"\r\n", raw_bytes, "Plugin file must use pure LF line endings")

        lines = raw_bytes.decode("utf-8").split("\n")
        start_indices = [i for i, line in enumerate(lines) if line == "# /// script"]
        self.assertEqual(start_indices, [0], "Must have exactly one '# /// script' at line 0")

        end_idx = lines.index("# ///", 1)
        block_lines = lines[1:end_idx]
        toml_lines: list[str] = []
        for line in block_lines:
            self.assertTrue(line == "#" or line.startswith("# "), f"Invalid PEP 723 line: {line!r}")
            stripped = "" if line == "#" else line[2:]
            if "=" in stripped:
                self.assertNotIn("#", stripped, f"No inline comments allowed by v2.5.4 parser: {stripped!r}")
            toml_lines.append(stripped)

        import tomllib

        meta = tomllib.loads("\n".join(toml_lines))
        self.assertEqual(meta.get("requires-python"), ">=3.12")
        self.assertEqual(meta.get("dependencies"), [])
        plugin_meta = meta["tool"]["orcaslicer"]["plugin"]
        self.assertEqual(plugin_meta["name"], "Creality WebRTC Camera (K2 / Hi)")
        self.assertEqual(plugin_meta["version"], "2.0.1")
        self.assertTrue(plugin_meta["description"].strip())
        self.assertTrue(plugin_meta["author"].strip())

    def test_4_config_auto_host_v1_compat_and_malicious_inputs(self) -> None:
        """Test v1.0.0 config compat, Creality host notations, priority, and malicious inputs."""
        module, _ = load_plugin_module(PLUGIN_PATH)

        # 1. Backward compatibility with a v1.0.0 config JSON (only the 5 old keys).
        v1_config = json.dumps(
            {
                "printer_ip": "192.168.1.50",
                "fluidd_port": 4408,
                "camera_port": 8000,
                "camera_panel_width": 45,
                "auto_reconnect": False,
            }
        )
        v1_settings, v1_err = module.parse_and_validate_config(v1_config)
        self.assertIsNone(v1_err)
        assert v1_settings is not None
        self.assertEqual(v1_settings.printer_ip, "192.168.1.50")
        self.assertEqual(v1_settings.webrtc_path, "/call/webrtc_local")
        self.assertTrue(v1_settings.device_ui_enabled)
        self.assertEqual(v1_settings.device_ui_port, 18408)
        self.assertEqual(v1_settings.camera_panel_width, 45)
        self.assertFalse(v1_settings.auto_reconnect)

        # 2. Empty printer_ip is valid and enables auto-detection.
        empty_settings, empty_err = module.parse_and_validate_config("{}")
        self.assertIsNone(empty_err)
        assert empty_settings is not None
        self.assertEqual(empty_settings.printer_ip, "")

        # 3. All valid Creality print_host notations + priority chain (?host= > config > auto).
        notations = [
            ("192.168.1.50", "192.168.1.50", 4408),
            ("192.168.1.50:4409", "192.168.1.50", 4409),
            ("http://192.168.1.50:4408/", "192.168.1.50", 4408),
            ("https://192.168.1.50:4408", "192.168.1.50", 4408),
            ("creality-hi.local:4408", "creality-hi.local", 4408),
            ("k2plus.local", "k2plus.local", 4408),
        ]
        for raw_host, exp_host, exp_port in notations:
            with self.subTest(raw_host=raw_host):
                snap = module.ActivePrinterSnapshot(raw_print_host=raw_host, printer_label="Creality")
                target, err = module.resolve_target_host(empty_settings, snap)
                self.assertIsNone(err)
                assert target is not None
                self.assertEqual(target.host, exp_host)
                self.assertEqual(target.fluidd_port, exp_port)
                self.assertEqual(target.source, "auto")

        # Priority: config overrides auto; ?host= overrides config.
        snap = module.ActivePrinterSnapshot(raw_print_host="creality-hi.local:4408", printer_label="Hi")
        t_cfg, _ = module.resolve_target_host(v1_settings, snap)
        assert t_cfg is not None
        self.assertEqual((t_cfg.host, t_cfg.source), ("192.168.1.50", "config"))

        t_q, _ = module.resolve_target_host(v1_settings, snap, query_host="192.168.1.60:4409")
        assert t_q is not None
        self.assertEqual((t_q.host, t_q.fluidd_port, t_q.source), ("192.168.1.60", 4409, "query"))
        self.assertTrue(t_q.enforce_private_lan_peer)

        # 4. Malicious / broken config values rejected.
        bad_configs = [
            "{not json",
            "[]",
            json.dumps({"printer_ip": '192.168.1.1" onload="alert(1)'}),
            json.dumps({"printer_ip": "javascript:alert(1)"}),
            json.dumps({"printer_ip": "file:///etc/passwd"}),
            json.dumps({"printer_ip": "http://user:pass@192.168.1.50:4408"}),
            json.dumps({"printer_ip": "http://192.168.1.50:4408/admin"}),
            json.dumps({"printer_ip": "0x7f000001"}),
            json.dumps({"printer_ip": "127.1"}),
            json.dumps({"printer_ip": "192.168.1.999"}),
            json.dumps({"fluidd_port": 99999}),
            json.dumps({"camera_port": "8000"}),
            json.dumps({"camera_port": True}),
            json.dumps({"device_ui_port": 80}),
            json.dumps({"device_ui_enabled": "yes"}),
            json.dumps({"webrtc_path": "../secret"}),
            json.dumps({"webrtc_path": "call/webrtc_local"}),
            json.dumps({"camera_panel_width": 95}),
            json.dumps({"auto_reconnect": 1}),
        ]
        for raw_cfg in bad_configs:
            with self.subTest(raw_cfg=raw_cfg):
                parsed, err = module.parse_and_validate_config(raw_cfg)
                self.assertIsNone(parsed)
                self.assertIsNotNone(err)

        # 5. Malicious print_host from OrcaSlicer preset rejected cleanly without raising.
        bad_snap = module.ActivePrinterSnapshot(raw_print_host='192.168.1.50" onclick="alert(1)')
        t_bad, err_bad = module.resolve_target_host(empty_settings, bad_snap)
        self.assertIsNone(t_bad)
        self.assertIsNotNone(err_bad)

        # 6. SSRF ?host= policy blocks localhost, *.localhost, public, metadata, and loopback.
        for blocked in ("localhost", "localhost.local", "sub.localhost", "127.0.0.1", "169.254.169.254", "198.51.100.42", "example.com"):
            with self.subTest(blocked=blocked):
                t_ssrf, err_ssrf = module.resolve_target_host(empty_settings, snap, query_host=blocked)
                self.assertIsNone(t_ssrf)
                self.assertIsNotNone(err_ssrf)

    def test_5_pages_bridge_lifecycle_mirror_and_thread_safety(self) -> None:
        """Verify storage/settings.json mirror, lifecycle thread guard, and Pages signaling."""
        with tempfile.TemporaryDirectory() as tmp:
            storage_dir = Path(tmp) / "plugin_data"
            module, state = load_plugin_module(
                PLUGIN_PATH,
                storage_dir=storage_dir,
                active_print_host="127.0.0.1:4408",
                active_printer_label="Creality K2 Pro",
                on_ui_thread=True,
            )
            cap = state["capabilities"][0]()
            cap._config_json = json.dumps(
                {
                    "printer_ip": "",
                    "fluidd_port": 4408,
                    "camera_port": self.mock_port,
                    "device_ui_enabled": False,
                }
            )

            # Storage mirror path must never contain OrcaSlicer audit-denied substrings.
            mirror_path = module._get_settings_mirror_path()
            assert mirror_path is not None
            rel_name = mirror_path.name.lower()
            for forbidden in ("conf", "secret", "cert"):
                self.assertNotIn(forbidden, rel_name)

            # Ready triggers UI sync -> writes settings.json mirror & posts auto-detected config.
            cap.on_message({"type": "ready"})
            self.assertEqual(len(cap.posted_messages), 1)
            cfg_msg = cap.posted_messages[-1]
            self.assertEqual(cfg_msg["type"], "config")
            self.assertTrue(cfg_msg["configured"])
            self.assertEqual(cfg_msg["printer_ip"], "127.0.0.1")
            self.assertEqual(cfg_msg["source"], "auto")
            self.assertTrue(mirror_path.is_file())

            # Lifecycle event off UI thread must NOT touch preset_bundle / get_config.
            state["on_ui_thread"] = False
            state["active_print_host"] = "192.168.1.99:4408"
            state["forbid_preset_bundle"] = True
            cap.forbid_get_config = True
            cap.on_lifecycle_event(types.SimpleNamespace(name="PresetSelected"), None)
            self.assertEqual(cap._active_snapshot.raw_print_host, "127.0.0.1:4408")

            # Lifecycle event ON UI thread updates active snapshot immediately.
            state["on_ui_thread"] = True
            state["forbid_preset_bundle"] = False
            cap.forbid_get_config = False
            cap.on_lifecycle_event(types.SimpleNamespace(name="PresetSelected"), None)
            self.assertEqual(cap._active_snapshot.raw_print_host, "192.168.1.99:4408")

            # Switch back to mock printer for live Pages bridge WebRTC signaling roundtrip.
            state["active_print_host"] = "127.0.0.1:4408"
            raw_json = json.dumps({"type": "answer", "sdp": SAMPLE_ANSWER_SDP}).encode("utf-8")
            _MockPrinterHandler.behavior = {
                "status": 200,
                "response_body": base64.b64encode(raw_json),
            }

            # Verify empirical Audit Hook event ordering: http.client.connect before UDP socket.
            audit_events: list[str] = []
            recording = True

            def _audit_hook(name: str, _args: tuple[object, ...]) -> None:
                if recording and name in ("http.client.connect", "socket.getaddrinfo", "socket.connect"):
                    audit_events.append(name)

            sys.addaudithook(_audit_hook)
            try:
                cap.on_message(
                    {
                        "type": "webrtc_offer",
                        "request_id": 10,
                        "sdp": "v=0\r\na=candidate:1 1 udp 1 abc.local 50000 typ host\r\n",
                    }
                )
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not any(
                    m.get("type") == "signaling_answer" for m in cap.posted_messages
                ):
                    time.sleep(0.02)
            finally:
                recording = False

            self.assertIn("http.client.connect", audit_events)
            self.assertEqual(audit_events[0], "http.client.connect")
            ans = [m for m in cap.posted_messages if m.get("type") == "signaling_answer"][-1]
            self.assertEqual(ans["request_id"], 10)
            self.assertEqual(ans["sdp"], SAMPLE_ANSWER_SDP)
            self.assertEqual(_MockPrinterHandler.behavior["last_content_type"], "plain/text")
            self.assertEqual(_MockPrinterHandler.behavior["last_path"], "/call/webrtc_local")

            # PermissionError -> code == permission_required.
            with mock.patch.object(module, "exchange_creality_sdp", side_effect=PermissionError("denied")):
                cap.on_message({"type": "webrtc_offer", "request_id": 11, "sdp": "v=0\r\n"})
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not any(
                    m.get("request_id") == 11 for m in cap.posted_messages
                ):
                    time.sleep(0.02)
            perm_msg = [m for m in cap.posted_messages if m.get("request_id") == 11][-1]
            self.assertEqual(perm_msg["code"], "permission_required")

            # Oversized SDP rejected synchronously on UI thread without spawning a worker.
            cap.on_message(
                {
                    "type": "webrtc_offer",
                    "request_id": 12,
                    "sdp": "v=0\r\n" + ("x" * (module.MAX_OFFER_SDP_BYTES + 10)),
                }
            )
            self.assertEqual(cap.posted_messages[-1]["code"], "invalid_offer")

            # Non-dict and unknown message types handled safely.
            cap.on_message("not-a-dict")
            self.assertEqual(cap.posted_messages[-1]["code"], "invalid_message")
            cap.on_message({"type": "bogus"})
            self.assertEqual(cap.posted_messages[-1]["code"], "unknown_message_type")

            cap.on_unload()

    def test_6_device_ui_http_server_security_and_clean_shutdown(self) -> None:
        """Verify embedded 127.0.0.1 Device-UI server security, state polling, and shutdown."""
        with tempfile.TemporaryDirectory() as tmp:
            storage_dir = Path(tmp) / "plugin_data"
            module, state = load_plugin_module(
                PLUGIN_PATH,
                storage_dir=storage_dir,
                active_print_host="127.0.0.1:4408",
                active_printer_label="Creality K2 Pro",
                on_ui_thread=True,
            )

            # Enforce 127.0.0.1-only bind and Windows allow_reuse_address = False.
            with self.assertRaises(ValueError):
                module.DeviceUIHTTPServer(
                    0,
                    settings=module.PluginSettings(),
                    active_snapshot=module.ActivePrinterSnapshot(),
                    bind_host="0.0.0.0",
                )
            if sys.platform == "win32":
                self.assertFalse(module.DeviceUIHTTPServer.allow_reuse_address)

            # Verify server_bind() skips socket.gethostbyaddr.
            sock_events: list[str] = []
            rec = True

            def _sock_hook(name: str, _args: tuple[object, ...]) -> None:
                if rec and name.startswith("socket."):
                    sock_events.append(name)

            sys.addaudithook(_sock_hook)
            try:
                probe_srv = module.DeviceUIHTTPServer(
                    0,
                    settings=module.PluginSettings(),
                    active_snapshot=module.ActivePrinterSnapshot(),
                )
                probe_port = probe_srv.server_port
                probe_srv.server_close()
            finally:
                rec = False
            self.assertNotIn("socket.gethostbyaddr", sock_events)
            self.assertIn("socket.bind", sock_events)

            # Start Device-UI server via capability lifecycle on an available high port.
            cap = state["capabilities"][0]()
            cap._config_json = json.dumps(
                {
                    "printer_ip": "",
                    "fluidd_port": 4408,
                    "camera_port": self.mock_port,
                    "device_ui_enabled": True,
                    "device_ui_port": probe_port,
                }
            )
            cap.on_message({"type": "ready"})
            self.assertIsNotNone(cap._device_server)
            assert cap._device_server is not None
            dev_port = cap._device_server.server_port
            token = cap._device_server.session_token

            def _http(
                method: str,
                path: str,
                *,
                headers: dict[str, str] | None = None,
                body: bytes | None = None,
            ) -> tuple[int, dict[str, str], bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", dev_port, timeout=3.0)
                try:
                    conn.request(method, path, body=body, headers=headers or {})
                    resp = conn.getresponse()
                    hdrs = {k.lower(): v for k, v in resp.getheaders()}
                    return resp.status, hdrs, resp.read()
                finally:
                    conn.close()

            try:
                # 1. Anti-framing headers on GET / and Fetch Metadata rejections.
                st, hdrs, html_bytes = _http("GET", "/")
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("x-frame-options"), "DENY")
                self.assertIn("frame-ancestors 'none'", hdrs.get("content-security-policy", ""))
                self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
                self.assertIn(b"Creality Camera", html_bytes)

                self.assertEqual(_http("GET", "/", headers={"Host": f"evil.example:{dev_port}"})[0], 403)
                self.assertEqual(_http("GET", "/", headers={"Sec-Fetch-Dest": "iframe"})[0], 403)
                self.assertEqual(_http("GET", "/api/state", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
                self.assertEqual(
                    _http("GET", "/api/state", headers={"Host": f"127.0.0.1:{dev_port}", "Origin": "https://evil.example"})[0],
                    403,
                )
                self.assertEqual(_http("GET", "/?host=198.51.100.42")[0], 400)
                self.assertEqual(_http("GET", "/?host=localhost")[0], 400)

                # 2. POST /api/offer enforces Origin, CSRF token, and SSRF policy.
                self.assertEqual(
                    _http(
                        "POST",
                        "/api/offer",
                        headers={
                            "Host": f"127.0.0.1:{dev_port}",
                            "Origin": "null",
                            "Content-Type": "application/json",
                            "X-Session-Token": token,
                        },
                        body=b'{"sdp":"v=0"}',
                    )[0],
                    403,
                )
                st_csrf, _, body_csrf = _http(
                    "POST",
                    "/api/offer",
                    headers={
                        "Host": f"127.0.0.1:{dev_port}",
                        "Origin": f"http://127.0.0.1:{dev_port}",
                        "Content-Type": "application/json",
                        "X-Session-Token": "wrong",
                    },
                    body=b'{"sdp":"v=0"}',
                )
                self.assertEqual(st_csrf, 403)
                self.assertEqual(
                    json.loads(body_csrf.decode("utf-8"))["code"],
                    "invalid_session_token",
                )

                # PermissionError on POST /api/offer -> 403 with code == permission_required.
                with mock.patch.object(
                    module, "exchange_creality_sdp", side_effect=PermissionError("denied")
                ):
                    st_perm, _, body_perm = _http(
                        "POST",
                        "/api/offer",
                        headers={
                            "Host": f"127.0.0.1:{dev_port}",
                            "Origin": f"http://127.0.0.1:{dev_port}",
                            "Content-Type": "application/json",
                            "X-Session-Token": token,
                        },
                        body=b'{"sdp":"v=0\\r\\n"}',
                    )
                self.assertEqual(st_perm, 403)
                self.assertEqual(
                    json.loads(body_perm.decode("utf-8"))["code"],
                    "permission_required",
                )

                # Post-connect SSRF guard on query-supplied hostname resolving to non-RFC1918 IP.
                real_http_conn = http.client.HTTPConnection

                class _FakeSneakyConn:
                    def __init__(self, host: str, port: int, timeout: float = 5.0) -> None:
                        self.sock = mock.MagicMock()
                        self.sock.getsockname.return_value = ("192.168.1.20", 50000)
                        self.sock.getpeername.return_value = ("127.0.0.1", port)

                    def connect(self) -> None:
                        pass

                    def request(self, *args: object, **kwargs: object) -> None:
                        raise AssertionError("request() must not be called for non-RFC1918 peer")

                    def close(self) -> None:
                        pass

                def _conn_factory(host: str, port: int, timeout: float = 5.0) -> Any:
                    if host == "sneaky":
                        return _FakeSneakyConn(host, port, timeout)
                    return real_http_conn(host, port, timeout=timeout)

                with mock.patch.object(module.http.client, "HTTPConnection", _conn_factory):
                    st_ssrf_peer, _, body_ssrf_peer = _http(
                        "POST",
                        "/api/offer?host=sneaky",
                        headers={
                            "Host": f"127.0.0.1:{dev_port}",
                            "Origin": f"http://127.0.0.1:{dev_port}",
                            "Content-Type": "application/json",
                            "X-Session-Token": token,
                        },
                        body=b'{"sdp":"v=0\\r\\n"}',
                    )
                self.assertEqual(st_ssrf_peer, 403)
                self.assertEqual(
                    json.loads(body_ssrf_peer.decode("utf-8"))["code"],
                    "ssrf_blocked",
                )

                # 3. Valid POST /api/offer succeeds even with PrinterWebView's X-API-Key header.
                raw_json = json.dumps({"type": "answer", "sdp": SAMPLE_ANSWER_SDP}).encode("utf-8")
                _MockPrinterHandler.behavior = {
                    "status": 200,
                    "response_body": base64.b64encode(raw_json),
                }
                st_ok, _, body_ok = _http(
                    "POST",
                    "/api/offer",
                    headers={
                        "Host": f"localhost:{dev_port}",
                        "Origin": f"http://localhost:{dev_port}",
                        "Content-Type": "application/json",
                        "X-Session-Token": token,
                        "X-API-Key": "secret-moonraker-key",
                    },
                    body=b'{"sdp":"v=0\\r\\n"}',
                )
                self.assertEqual(st_ok, 200)
                self.assertEqual(json.loads(body_ok.decode("utf-8"))["sdp"], SAMPLE_ANSWER_SDP)

                # 4. Port conflict returns clean diagnostic error without raising.
                dup_srv, dup_err = module.start_device_ui_server(
                    dev_port,
                    settings=module.PluginSettings(),
                    active_snapshot=module.ActivePrinterSnapshot(),
                )
                self.assertIsNone(dup_srv)
                self.assertIsNotNone(dup_err)

                # 5. Live preset switch reflects in /api/state immediately.
                state["active_print_host"] = "creality-hi.local:4408"
                state["active_printer_label"] = "Creality Hi"
                cap.on_lifecycle_event(types.SimpleNamespace(name="PresetSelected"), None)
                st_state, _, body_state = _http("GET", "/api/state")
                self.assertEqual(st_state, 200)
                parsed_state = json.loads(body_state.decode("utf-8"))
                self.assertEqual(parsed_state["printer_ip"], "creality-hi.local")
                self.assertEqual(parsed_state["printer_label"], "Creality Hi")
                self.assertEqual(parsed_state["source"], "auto")
            finally:
                cap.on_unload()

            # 6. After on_unload(), the server thread exited and port is free again.
            self.assertIsNone(cap._device_server)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check_sock:
                check_sock.bind(("127.0.0.1", dev_port))

    def test_7_html_js_syntax_dom_parity_docs_typing_and_privacy(self) -> None:
        """Validate HTML/JS safety, docstrings/type-hints, docs key parity, and privacy."""
        module, state = load_plugin_module(PLUGIN_PATH)

        # 1. Validate both UI modes (Pages & Device-UI).
        for ui_mode in ("pages", "device_ui"):
            with self.subTest(ui_mode=ui_mode):
                html_doc = module.build_split_ui_html(
                    mode=ui_mode,
                    session_token="</script><img src=x>" if ui_mode == "device_ui" else "",
                    initial_state={"ok": False, "configured": False} if ui_mode == "device_ui" else None,
                )
                self.assertIn('<html lang="en">', html_doc)
                self.assertIn(">Reconnect<", html_doc)
                self.assertIn(">Reload Fluidd<", html_doc)
                self.assertIn(">Hide camera<", html_doc)
                self.assertIn("Show camera", html_doc)
                self.assertIn("Permission required", html_doc)
                self.assertNotIn('lang="nl"', html_doc)
                self.assertNotIn('target="_blank"', html_doc)
                self.assertNotIn(".innerHTML", html_doc)
                self.assertNotIn("</script><img", html_doc)

                scripts = re.findall(r"<script>(.*?)</script>", html_doc, flags=re.DOTALL)
                self.assertEqual(len(scripts), 1)
                js = scripts[0]
                _validate_js_delimiters(js)

                html_ids = set(re.findall(r'\bid="([^"]+)"', html_doc))
                js_ids = set(re.findall(r'getElementById\("([^"]+)"\)', js))
                self.assertTrue(
                    js_ids.issubset(html_ids),
                    msg=f"JS references missing DOM IDs: {sorted(js_ids - html_ids)}",
                )
                self.assertNotIn("(!activePc && !permissionPaused)", js)
                for required_snippet in (
                    "MAX_AUTO_RECONNECT_ATTEMPTS",
                    "permissionPaused",
                    "beforeunload",
                    "pagehide",
                    "visibilitychange",
                    "X-Session-Token",
                    "window.orca.postMessage",
                ):
                    self.assertIn(required_snippet, js)

        # 2. Verify every public function/class/method has docstrings and type hints.
        source = PLUGIN_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        self.assertIsNotNone(ast.get_docstring(tree))
        missing_docs: list[str] = []
        missing_hints: list[str] = []

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not node.name.startswith("_"):
                    if not ast.get_docstring(node):
                        missing_docs.append(node.name)
                    if node.returns is None:
                        missing_hints.append(f"{node.name}:return")
                    for arg in node.args.args + node.args.kwonlyargs:
                        if arg.annotation is None:
                            missing_hints.append(f"{node.name}:{arg.arg}")
            elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                if not ast.get_docstring(node):
                    missing_docs.append(node.name)
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if item.name.startswith("_") and item.name != "__init__":
                            continue
                        if not ast.get_docstring(item):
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

        # 3. Verify README.md documents every key from get_default_config().
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        defaults = state["capabilities"][0]().get_default_config()
        for key in defaults:
            self.assertIn(key, readme_text, msg=f"Config key {key!r} missing from README.md")

        # 4. Privacy scan across the entire repository working tree.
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
