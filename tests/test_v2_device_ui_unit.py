"""Unit tests for Round 1 v2.0.0 auto-host parsing, .local resolution, and Device-UI server."""

from __future__ import annotations

import base64
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import socket
import sys
import threading
import unittest
from unittest import mock

import tests.test_v2_device_ui_poc as poc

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


class _MockCrealityHandler(BaseHTTPRequestHandler):
    """Local mock Creality WebRTC signaling endpoint."""

    behavior: dict[str, object] = {}

    def log_message(self, format: str, *args: object) -> None:
        """Silence stdlib HTTP server stderr noise."""

    def do_POST(self) -> None:
        """Capture request and emit configured response."""
        length = int(self.headers.get("Content-Length", "0"))
        self.behavior["last_path"] = self.path
        self.behavior["last_content_type"] = self.headers.get("Content-Type")
        self.behavior["last_body"] = self.rfile.read(length)
        status = int(self.behavior.get("status", 200))  # type: ignore[arg-type]
        body = self.behavior.get("response_body", b"")
        assert isinstance(body, bytes)
        self.send_response(status)
        self.send_header("Content-Type", "plain/text")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestAutoHostParsingAndPriority(unittest.TestCase):
    """Tests for print_host parsing, SSRF policy, and host priority resolution."""

    def test_parse_all_creality_print_host_notations(self) -> None:
        """Parse IP, IP:port, http://IP:port/, creality-hi.local:4408, and k2plus.local."""
        cases = [
            ("192.168.1.50", "192.168.1.50", None),
            ("192.168.1.50:4408", "192.168.1.50", 4408),
            ("http://192.168.1.50:4408/", "192.168.1.50", 4408),
            ("https://192.168.1.50:4408", "192.168.1.50", 4408),
            ("creality-hi.local:4408", "creality-hi.local", 4408),
            ("k2plus.local", "k2plus.local", None),
            ("  http://k2pro.local:4408/  ", "k2pro.local", 4408),
        ]
        for raw, exp_host, exp_port in cases:
            with self.subTest(raw=raw):
                parsed = poc.parse_printer_host(raw)
                self.assertEqual(parsed.host, exp_host)
                self.assertEqual(parsed.embedded_port, exp_port)

    def test_parse_printer_host_rejects_malicious_inputs(self) -> None:
        """Reject XSS, non-http schemes, credentials, paths, queries, and bad IPs."""
        bad_inputs = [
            "",
            "   ",
            "0.0.0.0",
            "192.168.1.999",
            "224.0.0.1",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "ftp://192.168.1.50",
            "http://user:pass@192.168.1.50:4408",
            "http://192.168.1.50:4408/admin",
            "http://192.168.1.50:4408/?x=1",
            "http://192.168.1.50:4408/#frag",
            '192.168.1.50" onload="alert(1)',
            "192.168.1.50:99999",
            "192.168.1.50:0",
            "192.168.1.50:abc",
            "0x7f000001",
            "0xa9fea9fe",
            "127.1",
            "127.0.0.0x1",
            "0177.0.0.1",
            "[::1]",
        ]
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    poc.parse_printer_host(bad)

    def test_priority_order_query_over_config_over_auto(self) -> None:
        """Verify priority: ?host= > Config printer_ip override > auto print_host."""
        snap = poc.ActivePrinterSnapshot(
            raw_print_host="creality-hi.local:4408",
            printer_label="Creality Hi",
        )
        # Auto only.
        t_auto, err_auto = poc.resolve_target_host(active_snapshot=snap)
        self.assertIsNone(err_auto)
        assert t_auto is not None
        self.assertEqual(t_auto.host, "creality-hi.local")
        self.assertEqual(t_auto.fluidd_port, 4408)
        self.assertEqual(t_auto.source, "auto")

        # Manual Config override wins over auto.
        t_cfg, err_cfg = poc.resolve_target_host(
            config_printer_ip="192.168.1.50",
            active_snapshot=snap,
            default_fluidd_port=4409,
        )
        self.assertIsNone(err_cfg)
        assert t_cfg is not None
        self.assertEqual(t_cfg.host, "192.168.1.50")
        self.assertEqual(t_cfg.fluidd_port, 4409)
        self.assertEqual(t_cfg.source, "config")

        # Explicit ?host= wins over Config override (for multi-printer Device UI).
        t_q, err_q = poc.resolve_target_host(
            query_host="192.168.1.60:4408",
            config_printer_ip="192.168.1.50",
            active_snapshot=snap,
        )
        self.assertIsNone(err_q)
        assert t_q is not None
        self.assertEqual(t_q.host, "192.168.1.60")
        self.assertEqual(t_q.source, "query")

        # Unconfigured everywhere -> (None, None).
        t_none, err_none = poc.resolve_target_host()
        self.assertIsNone(t_none)
        self.assertIsNone(err_none)

    def test_ssrf_policy_blocks_public_loopback_and_link_local_query_hosts(self) -> None:
        """Allow private LAN / .local / exact configured hosts; block SSRF targets."""
        self.assertTrue(poc.is_ssrf_safe_query_host("192.168.1.50"))
        self.assertTrue(poc.is_ssrf_safe_query_host("10.0.0.12"))
        self.assertTrue(poc.is_ssrf_safe_query_host("172.16.0.12"))
        self.assertTrue(poc.is_ssrf_safe_query_host("creality-hi.local"))
        self.assertTrue(poc.is_ssrf_safe_query_host("k2pro"))

        for blocked in (
            "198.51.100.42",
            "198.51.100.53",
            "127.0.0.1",
            "169.254.169.254",
            "example.com",
            "localhost",
            "localhost.local",
            "sub.localhost",
            "ip6-localhost",
        ):
            with self.subTest(blocked=blocked):
                self.assertFalse(poc.is_ssrf_safe_query_host(blocked))

        # Exact match to configured host is explicitly allowed (e.g. 127.0.0.1 in local tests).
        self.assertTrue(
            poc.is_ssrf_safe_query_host("127.0.0.1", allowed_exact_hosts={"127.0.0.1"})
        )


class TestDotLocalLanIpDetection(unittest.TestCase):
    """Tests for resolving .local printer hostnames before UDP route lookup."""

    def test_resolve_dot_local_hostname_and_detect_lan_ip(self) -> None:
        """Resolve .local hostname via getaddrinfo before UDP route connect."""
        fake_addrinfo = [(socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.168.1.55", 8000))]
        fake_sock = mock.MagicMock()
        fake_sock.__enter__.return_value = fake_sock
        fake_sock.getsockname.return_value = ("192.168.1.20", 51234)
        with (
            mock.patch("socket.getaddrinfo", return_value=fake_addrinfo) as mock_gai,
            mock.patch("socket.socket", return_value=fake_sock),
        ):
            lan_ip = poc.detect_lan_ip_for_host("creality-hi.local", 8000)

        self.assertEqual(lan_ip, "192.168.1.20")
        mock_gai.assert_called_once_with(
            "creality-hi.local", 8000, socket.AF_INET, socket.SOCK_DGRAM
        )
        fake_sock.connect.assert_called_once_with(("192.168.1.55", 8000))

    def test_unresolvable_dot_local_raises_clear_error(self) -> None:
        """Surface an actionable HostResolutionError when mDNS/DNS lookup fails."""
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("not found")):
            with self.assertRaises(poc.HostResolutionError) as ctx:
                poc.detect_lan_ip_for_host("missing-printer.local", 8000)
        self.assertIn("missing-printer.local", str(ctx.exception))

    def test_permission_error_propagates_from_route_helpers(self) -> None:
        """Do not mask Audit Hook PermissionError as a DNS error or None."""
        with mock.patch("socket.getaddrinfo", side_effect=PermissionError("audit denied")):
            with self.assertRaises(PermissionError):
                poc.resolve_ipv4_for_route("creality-hi.local", 8000)

        fake_sock = mock.MagicMock()
        fake_sock.__enter__.return_value = fake_sock
        fake_sock.connect.side_effect = PermissionError("audit denied")
        with mock.patch("socket.socket", return_value=fake_sock):
            with self.assertRaises(PermissionError):
                poc.detect_lan_ip_for_host("192.168.1.50", 8000)

    def test_exchange_calls_http_connect_before_lan_detect_and_blocks_non_private_peer(
        self,
    ) -> None:
        """Verify HTTPConnection.connect precedes LAN detect and post-connect SSRF guard fires."""
        call_order: list[str] = []

        class _FakeConn:
            def __init__(self, host: str, port: int, timeout: float = 5.0) -> None:
                self.host = host
                self.port = port
                self.sock = mock.MagicMock()
                self.sock.getsockname.return_value = ("192.168.1.20", 50000)
                self.sock.getpeername.return_value = ("127.0.0.1", 8000)

            def connect(self) -> None:
                call_order.append("connect")

            def request(self, *args: object, **kwargs: object) -> None:
                call_order.append("request")

            def close(self) -> None:
                call_order.append("close")

        query_target = poc.ResolvedTarget(
            host="sneaky",
            fluidd_port=4408,
            camera_port=8000,
            webrtc_path="/call/webrtc_local",
            source="query",
            enforce_private_lan_peer=True,
        )
        with (
            mock.patch.object(poc.http.client, "HTTPConnection", _FakeConn),
            mock.patch.object(
                poc, "detect_lan_ip_for_host", side_effect=lambda *a: call_order.append("detect")
            ),
        ):
            with self.assertRaises(poc.CrealitySignalingError) as ctx:
                poc.exchange_creality_sdp(query_target, "v=0\r\n")

        self.assertEqual(ctx.exception.code, "ssrf_blocked")
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(call_order, ["connect", "close"])

        # When connect succeeds over non-IPv4/unusable local IP, detect runs strictly AFTER connect.
        call_order.clear()

        class _FakeOkConn(_FakeConn):
            def __init__(self, host: str, port: int, timeout: float = 5.0) -> None:
                super().__init__(host, port, timeout)
                self.sock.getsockname.return_value = ("0.0.0.0", 50000)
                self.sock.getpeername.return_value = ("192.168.1.50", 8000)

            def getresponse(self) -> mock.MagicMock:
                resp = mock.MagicMock()
                resp.status = 200
                resp.reason = "OK"
                payload = json.dumps({"type": "answer", "sdp": SAMPLE_ANSWER_SDP}).encode("utf-8")
                resp.read.return_value = base64.b64encode(payload)
                return resp

        auto_target = poc.ResolvedTarget(
            host="creality-hi.local",
            fluidd_port=4408,
            camera_port=8000,
            webrtc_path="/call/webrtc_local",
            source="auto",
        )
        with (
            mock.patch.object(poc.http.client, "HTTPConnection", _FakeOkConn),
            mock.patch.object(
                poc,
                "detect_lan_ip_for_host",
                side_effect=lambda *a: (call_order.append("detect"), "192.168.1.20")[1],
            ),
        ):
            res = poc.exchange_creality_sdp(auto_target, "v=0\r\n")
        self.assertEqual(res["sdp"], SAMPLE_ANSWER_SDP)
        self.assertEqual(call_order, ["connect", "detect", "request", "close"])


class TestDeviceUiServerSecurityAndLifecycle(unittest.TestCase):
    """Tests for 127.0.0.1 binding, DNS-rebinding/CSRF/SSRF guards, and port conflicts."""

    printer_server: HTTPServer
    printer_thread: threading.Thread
    printer_port: int
    device_server: poc.DeviceUIHTTPServer
    device_port: int

    @classmethod
    def setUpClass(cls) -> None:
        """Start mock Creality printer and hardened 127.0.0.1 Device-UI server."""
        cls.printer_server = HTTPServer(("127.0.0.1", 0), _MockCrealityHandler)
        cls.printer_port = int(cls.printer_server.server_address[1])
        cls.printer_thread = threading.Thread(
            target=cls.printer_server.serve_forever, daemon=True
        )
        cls.printer_thread.start()

        server, err = poc.start_device_ui_server(
            0,
            active_snapshot=poc.ActivePrinterSnapshot(
                raw_print_host="127.0.0.1:4408", printer_label="Test Creality"
            ),
            camera_port=cls.printer_port,
        )
        assert server is not None and err is None
        cls.device_server = server
        cls.device_port = server.server_port

    @classmethod
    def tearDownClass(cls) -> None:
        """Shut down both test servers cleanly."""
        cls.device_server.stop()
        cls.printer_server.shutdown()
        cls.printer_server.server_close()

    def setUp(self) -> None:
        """Reset mock printer behavior."""
        _MockCrealityHandler.behavior = {}

    def _raw_http_full(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """Issue an HTTP request and return ``(status, lowercased_headers, body)``."""
        conn = http.client.HTTPConnection("127.0.0.1", self.device_port, timeout=3.0)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, resp.read()
        finally:
            conn.close()

    def _raw_http(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, bytes]:
        """Issue an HTTP request to DeviceUIHTTPServer with explicit headers."""
        status, _, body_bytes = self._raw_http_full(
            method, path, headers=headers, body=body
        )
        return status, body_bytes

    def test_strict_127_binding_windows_reuse_and_no_gethostbyaddr_audit(self) -> None:
        """Enforce 127.0.0.1-only bind, win32 allow_reuse_address=False, and no gethostbyaddr."""
        with self.assertRaises(ValueError):
            poc.DeviceUIHTTPServer(0, bind_host="0.0.0.0")

        if sys.platform == "win32":
            self.assertFalse(poc.DeviceUIHTTPServer.allow_reuse_address)

        events: list[str] = []
        active = True

        def hook(name: str, _args: tuple[object, ...]) -> None:
            if active and name.startswith("socket."):
                events.append(name)

        sys.addaudithook(hook)
        try:
            srv = poc.DeviceUIHTTPServer(0)
            srv.server_close()
        finally:
            active = False

        self.assertNotIn("socket.gethostbyaddr", events)
        self.assertIn("socket.bind", events)

    def test_port_conflict_handled_gracefully(self) -> None:
        """Return a clean diagnostic error instead of raising when port is already bound."""
        srv, err = poc.start_device_ui_server(self.device_port)
        self.assertIsNone(srv)
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn(str(self.device_port), err)

    def test_dns_rebinding_origin_csrf_and_ssrf_blocked(self) -> None:
        """Block bad Host headers, cross-origin Origins, bad CSRF tokens, and SSRF ?host=."""
        # DNS rebinding Host header -> 403 on /, /api/state, and /api/offer.
        st_host, _ = self._raw_http("GET", "/", headers={"Host": f"evil.com:{self.device_port}"})
        self.assertEqual(st_host, 403)
        st_state_host, _ = self._raw_http(
            "GET", "/api/state", headers={"Host": f"evil.com:{self.device_port}"}
        )
        self.assertEqual(st_state_host, 403)

        # Anti-framing headers on GET / and Fetch Metadata iframe/cross-site rejection.
        st_ok, hdrs, _ = self._raw_http_full("GET", "/")
        self.assertEqual(st_ok, 200)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertIn("frame-ancestors 'none'", hdrs.get("content-security-policy", ""))
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")

        st_iframe, _ = self._raw_http("GET", "/", headers={"Sec-Fetch-Dest": "iframe"})
        self.assertEqual(st_iframe, 403)
        st_xsite, _ = self._raw_http("GET", "/api/state", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st_xsite, 403)

        # Cross-origin Origin on GET /api/state and Origin: null on POST /api/offer -> 403.
        st_state_orig, _ = self._raw_http(
            "GET",
            "/api/state",
            headers={"Host": f"127.0.0.1:{self.device_port}", "Origin": "https://evil.example"},
        )
        self.assertEqual(st_state_orig, 403)

        # SSRF ?host=198.51.100.42 -> 400 on GET / and POST /api/offer.
        st_ssrf, _ = self._raw_http("GET", "/?host=198.51.100.42")
        self.assertEqual(st_ssrf, 400)
        st_post_ssrf, _ = self._raw_http(
            "POST",
            "/api/offer?host=198.51.100.42",
            headers={
                "Host": f"127.0.0.1:{self.device_port}",
                "Origin": f"http://127.0.0.1:{self.device_port}",
                "Content-Type": "application/json",
                "X-Session-Token": self.device_server.session_token,
            },
            body=b'{"sdp":"v=0"}',
        )
        self.assertEqual(st_post_ssrf, 400)

        # Duplicate ?host= rejected with 400; whitespace ?host=%20 treated as unset.
        st_dup_q, _ = self._raw_http("GET", "/?host=192.168.1.50&host=192.168.1.51")
        self.assertEqual(st_dup_q, 400)
        st_ws_q, _ = self._raw_http("GET", "/?host=%20")
        self.assertEqual(st_ws_q, 200)

        # Cross-origin Origin and Origin: null on POST /api/offer -> 403.
        for bad_origin in ("https://evil.example", "null"):
            with self.subTest(bad_origin=bad_origin):
                st_origin, _ = self._raw_http(
                    "POST",
                    "/api/offer",
                    headers={
                        "Host": f"127.0.0.1:{self.device_port}",
                        "Origin": bad_origin,
                        "Content-Type": "application/json",
                        "X-Session-Token": self.device_server.session_token,
                    },
                    body=b'{"sdp":"v=0"}',
                )
                self.assertEqual(st_origin, 403)

        # Duplicate Host header rejected with 403 over raw TCP socket.
        with socket.create_connection(("127.0.0.1", self.device_port), timeout=3.0) as raw:
            raw.sendall(
                f"GET /api/state HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.device_port}\r\n"
                f"Host: evil.example:{self.device_port}\r\n"
                f"Connection: close\r\n\r\n".encode("ascii")
            )
            raw_resp = raw.recv(1024).decode("utf-8", errors="replace")
        self.assertIn("403", raw_resp)

        # Verify </script> escaping in HTML/JS output and upstream_timeout validation.
        escaped_html = poc.build_device_ui_poc_html("</script><img src=x>", None, None)
        self.assertNotIn("</script><img", escaped_html)
        self.assertIn("\\u003c/script\\u003e", escaped_html)
        for bad_timeout in (0, -1.0, float("nan"), float("inf"), True):
            with self.subTest(bad_timeout=bad_timeout):
                with self.assertRaises(ValueError):
                    poc.DeviceUIHTTPServer(0, upstream_timeout=bad_timeout)

        # Missing/wrong CSRF token -> 403.
        st_csrf, _ = self._raw_http(
            "POST",
            "/api/offer",
            headers={
                "Host": f"127.0.0.1:{self.device_port}",
                "Origin": f"http://127.0.0.1:{self.device_port}",
                "Content-Type": "application/json",
                "X-Session-Token": "wrong-token",
            },
            body=b'{"sdp":"v=0"}',
        )
        self.assertEqual(st_csrf, 403)

    def test_valid_offer_localhost_origin_permission_error_and_apikey_non_logging(self) -> None:
        """Accept valid 127.0.0.1/localhost requests, map PermissionError, and never log X-API-Key."""
        raw_json = json.dumps({"type": "answer", "sdp": SAMPLE_ANSWER_SDP}).encode("utf-8")
        _MockCrealityHandler.behavior = {
            "status": 200,
            "response_body": base64.b64encode(raw_json),
        }

        with self.assertLogs(poc.LOGGER, level=logging.DEBUG) as logs:
            st, body = self._raw_http(
                "POST",
                "/api/offer",
                headers={
                    "Host": f"localhost:{self.device_port}",
                    "Origin": f"http://localhost:{self.device_port}",
                    "Content-Type": "application/json",
                    "X-Session-Token": self.device_server.session_token,
                    "X-API-Key": "super-secret-moonraker-key",
                },
                body=b'{"sdp":"v=0\\r\\n"}',
            )
        self.assertEqual(st, 200)
        parsed = json.loads(body.decode("utf-8"))
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["sdp"], SAMPLE_ANSWER_SDP)
        self.assertNotIn("super-secret-moonraker-key", "\n".join(logs.output))

        # Off-main-thread Audit Hook PermissionError -> HTTP 403 + code == permission_required.
        with mock.patch.object(poc, "exchange_creality_sdp", side_effect=PermissionError("denied")):
            st_perm, body_perm = self._raw_http(
                "POST",
                "/api/offer",
                headers={
                    "Host": f"127.0.0.1:{self.device_port}",
                    "Origin": f"http://127.0.0.1:{self.device_port}",
                    "Content-Type": "application/json",
                    "X-Session-Token": self.device_server.session_token,
                },
                body=b'{"sdp":"v=0\\r\\n"}',
            )
        self.assertEqual(st_perm, 403)
        self.assertEqual(json.loads(body_perm.decode("utf-8"))["code"], "permission_required")

    def test_multi_printer_state_and_query_override(self) -> None:
        """Serve /api/state reflecting active printer switches and ?host= overrides."""
        st_auto, body_auto = self._raw_http("GET", "/api/state")
        self.assertEqual(st_auto, 200)
        data_auto = json.loads(body_auto.decode("utf-8"))
        self.assertEqual(data_auto["host"], "127.0.0.1")
        self.assertEqual(data_auto["source"], "auto")

        st_q, body_q = self._raw_http("GET", "/api/state?host=creality-hi.local:4408")
        self.assertEqual(st_q, 200)
        data_q = json.loads(body_q.decode("utf-8"))
        self.assertEqual(data_q["host"], "creality-hi.local")
        self.assertEqual(data_q["fluidd_port"], 4408)
        self.assertEqual(data_q["source"], "query")


if __name__ == "__main__":
    unittest.main()
