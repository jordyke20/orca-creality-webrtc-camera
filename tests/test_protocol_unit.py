"""Unit tests for the Round 1 Creality K2 Pro WebRTC signaling protocol."""

from __future__ import annotations

import base64
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
from pathlib import Path
import re
import socket
import threading
import time
import unittest
from unittest import mock

import tests.test_k2_webrtc as verifier

SAMPLE_ANSWER_SDP = (
    "v=0\r\n"
    "o=- 1495799811084970 1495799811084970 IN IP4 0.0.0.0\r\n"
    "s=-\r\n"
    "t=0 0\r\n"
    "m=video 9 UDP/TLS/RTP/SAVPF 96 98\r\n"
    "a=rtpmap:96 H264/90000\r\n"
    "a=rtpmap:98 H264/90000\r\n"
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
    """Configurable local mock server standing in for the K2 Pro port 8000."""

    behavior: dict[str, object] = {}

    def log_message(self, format: str, *args: object) -> None:
        """Silence stdlib HTTP server stderr noise during unit tests."""

    def do_POST(self) -> None:
        """Capture request details and return the configured test response."""
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.behavior["last_path"] = self.path
        self.behavior["last_content_type"] = self.headers.get("Content-Type")
        self.behavior["last_body"] = body

        delay = float(self.behavior.get("delay", 0.0))  # type: ignore[arg-type]
        if delay > 0:
            time.sleep(delay)

        status = int(self.behavior.get("status", 200))  # type: ignore[arg-type]
        resp_body = self.behavior.get("response_body", b"")
        assert isinstance(resp_body, bytes)

        try:
            self.send_response(status)
            self.send_header("Content-Type", "plain/text")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)
        except OSError:
            # Client may have already timed out and closed the socket.
            pass


class TestValidationAndLanIp(unittest.TestCase):
    """Tests for host/port validation and route-based LAN IP detection."""

    def test_validate_host_accepts_ipv4_and_rfc1123(self) -> None:
        """Accept standard IPv4 addresses and RFC 1123 hostnames."""
        self.assertEqual(verifier.validate_host("192.168.1.50"), "192.168.1.50")
        self.assertEqual(verifier.validate_host("  k2pro.lan  "), "k2pro.lan")

    def test_validate_host_rejects_malicious_and_malformed_inputs(self) -> None:
        """Reject empty, injected, unspecified, and malformed IPv4 inputs."""
        for bad in (
            "",
            "   ",
            "0.0.0.0",
            "224.0.0.1",
            "240.0.0.1",
            "192.168.1.999",
            "http://192.168.1.50",
            "192.168.1.50/call",
            '192.168.1.50" onload="alert(1)',
            "192.168.1.50 8000",
            "-badhost",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    verifier.validate_host(bad)

    def test_validate_port_bounds(self) -> None:
        """Accept 1..65535 integers and reject out-of-range or non-int ports."""
        self.assertEqual(verifier.validate_port(8000), 8000)
        for bad in (0, -1, 65536, 99999, True, "8000"):  # type: ignore[list-item]
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    verifier.validate_port(bad)  # type: ignore[arg-type]

    def test_is_usable_lan_ip_filters_unsafe_addresses(self) -> None:
        """Filter out unspecified, loopback (for LAN), link-local, and non-IPs."""
        self.assertTrue(verifier.is_usable_lan_ip("192.168.1.20", "192.168.1.50"))
        self.assertFalse(verifier.is_usable_lan_ip("0.0.0.0", "192.168.1.50"))
        self.assertFalse(verifier.is_usable_lan_ip("127.0.0.1", "192.168.1.50"))
        self.assertTrue(verifier.is_usable_lan_ip("127.0.0.1", "127.0.0.1"))
        self.assertFalse(verifier.is_usable_lan_ip("169.254.10.5", "192.168.1.50"))
        self.assertFalse(verifier.is_usable_lan_ip("not-an-ip", "192.168.1.50"))

    def test_detect_lan_ip_returns_routed_ip_and_closes_socket(self) -> None:
        """Verify UDP connect returns routed local IP and closes socket cleanly."""
        fake_sock = mock.MagicMock()
        fake_sock.__enter__.return_value = fake_sock
        fake_sock.getsockname.return_value = ("192.168.1.42", 51234)
        with mock.patch("socket.socket", return_value=fake_sock):
            result = verifier.detect_lan_ip("192.168.1.50", 8000)
        self.assertEqual(result, "192.168.1.42")
        fake_sock.connect.assert_called_once_with(("192.168.1.50", 8000))
        fake_sock.__exit__.assert_called_once()

    def test_detect_lan_ip_handles_oserror_and_zero_ip(self) -> None:
        """Return None without raising when socket connect fails or yields 0.0.0.0."""
        fake_sock = mock.MagicMock()
        fake_sock.__enter__.return_value = fake_sock
        fake_sock.connect.side_effect = OSError("network unreachable")
        with mock.patch("socket.socket", return_value=fake_sock):
            self.assertIsNone(verifier.detect_lan_ip("192.168.1.50", 8000))

        fake_sock2 = mock.MagicMock()
        fake_sock2.__enter__.return_value = fake_sock2
        fake_sock2.getsockname.return_value = ("0.0.0.0", 0)
        with mock.patch("socket.socket", return_value=fake_sock2):
            self.assertIsNone(verifier.detect_lan_ip("192.168.1.50", 8000))


class TestMdnsCandidateRewriter(unittest.TestCase):
    """Tests ensuring only .local hosts in a=candidate: lines are rewritten."""

    def test_rewrites_only_candidate_field_4_preserving_line_endings(self) -> None:
        """Rewrite .local in candidate field 4 while preserving other lines and EOLs."""
        sdp = (
            "v=0\r\n"
            "o=- 123 2 IN IP4 myhost.local\r\n"
            "c=IN IP4 myhost.local\r\n"
            "a=candidate:1 1 udp 2113937151 abcdef12-3456-7890-abcd-ef1234567890.local "
            "54321 typ host generation 0\r\n"
            "a=candidate:2 1 tcp 1518280447 UPPER-HOST.LOCAL 9 typ host tcptype active\r\n"
            "a=candidate:3 1 udp 2113937151 192.168.1.99 54322 typ host\r\n"
            "a=candidate:4 1 udp 1677729535 198.51.100.5 60000 typ srflx raddr fake.local rport 54321\r\n"
            "a=candidate:short 1 udp 123\r\n"
            "a=candidate:5 1 udp 2113937151 bare-cr.local 54323 typ host\r"
        )
        rewritten, log = verifier.rewrite_mdns_candidates(sdp, "192.168.1.25")
        self.assertEqual(len(log), 3)
        lines = rewritten.splitlines(keepends=True)
        # Non-candidate lines MUST remain untouched even if containing .local.
        self.assertEqual(lines[1], "o=- 123 2 IN IP4 myhost.local\r\n")
        self.assertEqual(lines[2], "c=IN IP4 myhost.local\r\n")
        # Both CRLF .local candidates rewritten, preserving \r\n.
        self.assertIn(" 192.168.1.25 54321 typ host generation 0\r\n", lines[3])
        self.assertIn(" 192.168.1.25 9 typ host tcptype active\r\n", lines[4])
        # Existing IPv4 candidate untouched.
        self.assertEqual(lines[5], "a=candidate:3 1 udp 2113937151 192.168.1.99 54322 typ host\r\n")
        # raddr .local token MUST NOT be touched.
        self.assertEqual(
            lines[6],
            "a=candidate:4 1 udp 1677729535 198.51.100.5 60000 typ srflx raddr fake.local rport 54321\r\n",
        )
        # Malformed short candidate untouched.
        self.assertEqual(lines[7], "a=candidate:short 1 udp 123\r\n")
        # Bare CR candidate rewritten and \r preserved cleanly without polluting log.
        self.assertEqual(lines[8], "a=candidate:5 1 udp 2113937151 192.168.1.25 54323 typ host\r")
        self.assertNotIn("\r", log[2])

    def test_no_rewrite_when_lan_ip_missing_or_unusable(self) -> None:
        """Skip rewriting when LAN IP is None, unspecified, multicast, or invalid."""
        sdp = "a=candidate:1 1 udp 2113937151 abc.local 50000 typ host\r\n"
        for bad_ip in (None, "", "0.0.0.0", "224.0.0.1", "240.0.0.1", "invalid"):
            out, log = verifier.rewrite_mdns_candidates(sdp, bad_ip)
            self.assertEqual(out, sdp)
            self.assertEqual(log, [])


class TestBase64Codec(unittest.TestCase):
    """Tests for Creality Base64-wrapped JSON offer/answer encoding."""

    def test_encode_offer_roundtrip(self) -> None:
        """Verify offer encoding produces standard Base64 UTF-8 JSON."""
        encoded = verifier.encode_creality_offer("v=0\r\ns=-\r\n")
        decoded = json.loads(base64.b64decode(encoded).decode("utf-8"))
        self.assertEqual(decoded, {"type": "offer", "sdp": "v=0\r\ns=-\r\n"})

    def test_decode_answer_valid_with_whitespace_and_line_wraps(self) -> None:
        """Accept valid Base64 answers including embedded 76-char line wraps."""
        raw_json = json.dumps({"type": "answer", "sdp": SAMPLE_ANSWER_SDP}).encode("utf-8")
        encoded = base64.b64encode(raw_json)
        wrapped = b"\n  " + b"\r\n".join(encoded[i : i + 32] for i in range(0, len(encoded), 32)) + b"\r\n"
        self.assertEqual(verifier.decode_creality_answer(wrapped), SAMPLE_ANSWER_SDP)

    def test_decode_answer_errors(self) -> None:
        """Raise CrealitySignalingError on empty, bad Base64, bad JSON, or missing SDP."""
        cases = [
            b"",
            b"   \r\n",
            b"not-valid-base64!!!",
            base64.b64encode(b"{invalid json"),
            base64.b64encode(b"[]"),
            base64.b64encode(json.dumps({"type": "answer"}).encode("utf-8")),
            base64.b64encode(json.dumps({"type": "answer", "sdp": ""}).encode("utf-8")),
            base64.b64encode(json.dumps({"type": "answer", "sdp": "busy"}).encode("utf-8")),
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(verifier.CrealitySignalingError):
                    verifier.decode_creality_answer(payload)


class TestExchangeCrealitySdp(unittest.TestCase):
    """End-to-end HTTP tests against a local mock Creality signaling endpoint."""

    server: HTTPServer
    thread: threading.Thread
    port: int

    @classmethod
    def setUpClass(cls) -> None:
        """Start the local mock K2 Pro signaling HTTP server."""
        cls.server = HTTPServer(("127.0.0.1", 0), _MockPrinterHandler)
        cls.port = int(cls.server.server_address[1])
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        """Shut down the local mock K2 Pro signaling server."""
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        """Reset mock printer behavior before each test."""
        _MockPrinterHandler.behavior = {}

    def test_happy_path_sends_plain_text_and_rewrites_mdns(self) -> None:
        """Verify POST path, literal plain/text Content-Type, and rewritten offer SDP."""
        raw_json = json.dumps({"type": "answer", "sdp": SAMPLE_ANSWER_SDP}).encode("utf-8")
        _MockPrinterHandler.behavior = {
            "status": 200,
            "response_body": base64.b64encode(raw_json),
        }
        offer = (
            "v=0\r\n"
            "a=candidate:1 1 udp 2113937151 test-uuid.local 54321 typ host\r\n"
        )
        res = verifier.exchange_creality_sdp(
            "127.0.0.1",
            offer,
            camera_port=self.port,
            timeout=2.0,
            lan_ip_override="192.168.1.77",
        )
        self.assertEqual(res.http_status, 200)
        self.assertEqual(res.answer_sdp, SAMPLE_ANSWER_SDP)
        self.assertEqual(len(res.rewritten_candidates), 1)
        self.assertEqual(_MockPrinterHandler.behavior["last_path"], "/call/webrtc_local")
        self.assertEqual(_MockPrinterHandler.behavior["last_content_type"], "plain/text")

        sent_b64 = _MockPrinterHandler.behavior["last_body"]
        assert isinstance(sent_b64, bytes)
        sent_obj = json.loads(base64.b64decode(sent_b64).decode("utf-8"))
        self.assertEqual(sent_obj["type"], "offer")
        self.assertIn("192.168.1.77 54321 typ host", sent_obj["sdp"])
        self.assertNotIn("test-uuid.local", sent_obj["sdp"])

    def test_http_4xx_and_5xx_raise_signaling_error(self) -> None:
        """Convert upstream 4xx/5xx HTTP statuses into CrealitySignalingError."""
        for code in (400, 404, 500, 503):
            with self.subTest(code=code):
                _MockPrinterHandler.behavior = {
                    "status": code,
                    "response_body": b"printer busy",
                }
                with self.assertRaises(verifier.CrealitySignalingError) as ctx:
                    verifier.exchange_creality_sdp(
                        "127.0.0.1", "v=0\r\n", camera_port=self.port, timeout=2.0
                    )
                self.assertIn(str(code), str(ctx.exception))

    def test_timeout_raises_504_signaling_error(self) -> None:
        """Raise 504 CrealitySignalingError when upstream printer exceeds timeout."""
        _MockPrinterHandler.behavior = {
            "status": 200,
            "delay": 0.4,
            "response_body": b"",
        }
        with self.assertRaises(verifier.CrealitySignalingError) as ctx:
            verifier.exchange_creality_sdp(
                "127.0.0.1", "v=0\r\n", camera_port=self.port, timeout=0.15
            )
        self.assertEqual(ctx.exception.status_code, 504)
        self.assertIn("Timed out", str(ctx.exception))

    def test_invalid_base64_and_json_responses_raise(self) -> None:
        """Raise CrealitySignalingError on corrupted Base64 or JSON responses."""
        for body in (b"***not-base64***", base64.b64encode(b"not-json")):
            with self.subTest(body=body):
                _MockPrinterHandler.behavior = {"status": 200, "response_body": body}
                with self.assertRaises(verifier.CrealitySignalingError):
                    verifier.exchange_creality_sdp(
                        "127.0.0.1", "v=0\r\n", camera_port=self.port, timeout=2.0
                    )


class TestVerifierHttpServer(unittest.TestCase):
    """Tests for the local 127.0.0.1 VerifierHTTPServer and request handler."""

    printer_server: HTTPServer
    printer_thread: threading.Thread
    printer_port: int
    proxy_server: verifier.VerifierHTTPServer
    proxy_thread: threading.Thread
    proxy_port: int

    @classmethod
    def setUpClass(cls) -> None:
        """Start both mock printer server and local VerifierHTTPServer."""
        cls.printer_server = HTTPServer(("127.0.0.1", 0), _MockPrinterHandler)
        cls.printer_port = int(cls.printer_server.server_address[1])
        cls.printer_thread = threading.Thread(
            target=cls.printer_server.serve_forever, daemon=True
        )
        cls.printer_thread.start()

        cls.proxy_server = verifier.VerifierHTTPServer(
            ("127.0.0.1", 0),
            printer_ip="127.0.0.1",
            camera_port=cls.printer_port,
            timeout=0.3,
        )
        cls.proxy_port = int(cls.proxy_server.server_address[1])
        cls.proxy_thread = threading.Thread(
            target=cls.proxy_server.serve_forever, daemon=True
        )
        cls.proxy_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        """Shut down both mock printer and proxy servers cleanly."""
        cls.proxy_server.shutdown()
        cls.proxy_server.server_close()
        cls.printer_server.shutdown()
        cls.printer_server.server_close()

    def setUp(self) -> None:
        """Reset mock printer behavior before each proxy test."""
        _MockPrinterHandler.behavior = {}

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        """Issue an HTTP request to the local VerifierHTTPServer."""
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy_port, timeout=3.0)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_get_root_and_404_and_html_escaping(self) -> None:
        """Serve the HTML verifier on / and return 404 on unknown paths."""
        status, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("K2 Pro WebRTC Verifier", text)
        self.assertIn("AbortController", text)

        status_404, _ = self._request("GET", "/does-not-exist")
        self.assertEqual(status_404, 404)

        escaped_html = verifier.build_test_page_html('192.168.1.50"<b>', 8000)
        self.assertNotIn('192.168.1.50"<b>', escaped_html)
        self.assertIn("192.168.1.50&quot;&lt;b&gt;:8000", escaped_html)

    def test_post_offer_happy_path_and_upstream_errors(self) -> None:
        """Proxy /api/offer end-to-end and surface upstream 502/504 errors."""
        raw_json = json.dumps({"type": "answer", "sdp": SAMPLE_ANSWER_SDP}).encode("utf-8")
        _MockPrinterHandler.behavior = {
            "status": 200,
            "response_body": base64.b64encode(raw_json),
        }
        payload = json.dumps({"sdp": "v=0\r\n"}).encode("utf-8")
        status, body = self._request(
            "POST",
            "/api/offer",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        parsed = json.loads(body.decode("utf-8"))
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["sdp"], SAMPLE_ANSWER_SDP)

        _MockPrinterHandler.behavior = {"status": 503, "response_body": b"busy"}
        status_502, body_502 = self._request(
            "POST",
            "/api/offer",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status_502, 502)
        self.assertFalse(json.loads(body_502.decode("utf-8"))["ok"])

        _MockPrinterHandler.behavior = {"status": 200, "delay": 0.5, "response_body": b""}
        status_504, body_504 = self._request(
            "POST",
            "/api/offer",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status_504, 504)
        self.assertFalse(json.loads(body_504.decode("utf-8"))["ok"])

    def test_post_offer_rejects_bad_content_type_body_and_truncation(self) -> None:
        """Reject non-JSON Content-Type, bad JSON, missing sdp, oversized, and truncated bodies."""
        status_ct, _ = self._request(
            "POST",
            "/api/offer",
            body=b'{"sdp":"v=0"}',
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(status_ct, 415)

        status_json, _ = self._request(
            "POST",
            "/api/offer",
            body=b"{not json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status_json, 400)

        status_missing, _ = self._request(
            "POST",
            "/api/offer",
            body=b'{"foo":"bar"}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status_missing, 400)

        status_big, _ = self._request(
            "POST",
            "/api/offer",
            body=b"x",
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(verifier.MAX_REQUEST_BYTES + 10),
            },
        )
        self.assertEqual(status_big, 400)

        # Simulate premature EOF with Content-Length larger than transmitted bytes.
        with socket.create_connection(("127.0.0.1", self.proxy_port), timeout=3.0) as raw:
            raw.sendall(
                b"POST /api/offer HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 50\r\n"
                b"Connection: close\r\n\r\n"
                b'{"sdp":"v=0"}'
            )
            raw.shutdown(socket.SHUT_WR)
            response_head = raw.recv(1024).decode("utf-8", errors="replace")
        self.assertIn("400", response_head)


class TestPrivacyHygiene(unittest.TestCase):
    """Ensure only allowlisted placeholder IPs and zero local user paths exist in repo."""

    def test_only_allowlisted_ipv4_and_no_local_user_paths(self) -> None:
        """Scan all repository files for non-placeholder IPs or Windows user paths."""
        repo_root = Path(__file__).resolve().parent.parent
        for path in repo_root.rglob("*"):
            if ".git" in path.parts or "__pycache__" in path.parts or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            rel = path.relative_to(repo_root)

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
                    # Non-IPv4 dotted numeric strings (e.g. "192.168.1.999" test fixture).
                    continue
                is_safe = any(ip_obj in net for net in _SAFE_IPV4_NETWORKS)
                self.assertTrue(
                    is_safe,
                    msg=f"Non-allowlisted IPv4 literal {match!r} found in {rel}",
                )


if __name__ == "__main__":
    unittest.main()
