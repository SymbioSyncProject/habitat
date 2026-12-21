import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from habitat.capability import capability_matches, load_or_create_capability
from habitat.control_boundary import (
    authorize_http,
    authorize_websocket,
    host_is_allowed,
    origin_matches_host,
)

CAPABILITY = "test-capability-that-is-long-enough-to-be-real"


class HostBoundaryTests(unittest.TestCase):
    def test_loopback_bind_accepts_loopback_spellings(self):
        self.assertTrue(host_is_allowed("127.0.0.1:8080", "127.0.0.1"))
        self.assertTrue(host_is_allowed("localhost:8080", "127.0.0.1"))
        self.assertTrue(host_is_allowed("[::1]:8080", "127.0.0.1"))

    def test_loopback_bind_rejects_nonlocal_host(self):
        self.assertFalse(host_is_allowed("example.test:8080", "127.0.0.1"))
        self.assertFalse(host_is_allowed("", "127.0.0.1"))

    def test_specific_lan_bind_accepts_only_itself_and_loopback(self):
        self.assertTrue(host_is_allowed("192.168.1.50:8080", "192.168.1.50"))
        self.assertTrue(host_is_allowed("localhost:8080", "192.168.1.50"))
        self.assertFalse(host_is_allowed("192.168.1.51:8080", "192.168.1.50"))


class OriginBoundaryTests(unittest.TestCase):
    def test_same_origin_includes_effective_port(self):
        self.assertTrue(
            origin_matches_host(
                "http://127.0.0.1:8080", "127.0.0.1:8080", "http"
            )
        )
        self.assertTrue(origin_matches_host("http://localhost", "localhost", "ws"))
        self.assertFalse(
            origin_matches_host(
                "http://127.0.0.1:9999", "127.0.0.1:8080", "http"
            )
        )

    def test_cross_origin_and_null_origin_are_rejected(self):
        self.assertFalse(
            origin_matches_host(
                "https://example.test", "127.0.0.1:8080", "http"
            )
        )
        self.assertFalse(origin_matches_host("null", "127.0.0.1:8080", "http"))

    def test_mutating_http_rejects_cross_origin(self):
        allowed, reason = authorize_http(
            method="POST",
            bind_host="127.0.0.1",
            host_header="127.0.0.1:8080",
            origin="https://example.test",
            request_scheme="http",
            expected_capability=CAPABILITY,
            authorization=f"Bearer {CAPABILITY}",
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "origin_not_allowed")

    def test_mutating_http_accepts_same_origin_cookie(self):
        allowed, reason = authorize_http(
            method="DELETE",
            bind_host="127.0.0.1",
            host_header="localhost:8080",
            origin="http://localhost:8080",
            request_scheme="http",
            expected_capability=CAPABILITY,
            cookie_capability=CAPABILITY,
        )
        self.assertTrue(allowed)
        self.assertEqual(reason, "allowed")

    def test_programmatic_http_without_origin_requires_capability(self):
        allowed, reason = authorize_http(
            method="POST",
            bind_host="127.0.0.1",
            host_header="127.0.0.1:8080",
            origin=None,
            request_scheme="http",
            expected_capability=CAPABILITY,
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "capability_required")

    def test_programmatic_http_accepts_bearer_capability(self):
        allowed, reason = authorize_http(
            method="POST",
            bind_host="127.0.0.1",
            host_header="127.0.0.1:8080",
            origin=None,
            request_scheme="http",
            expected_capability=CAPABILITY,
            authorization=f"Bearer {CAPABILITY}",
        )
        self.assertTrue(allowed)
        self.assertEqual(reason, "allowed")

    def test_read_only_http_remains_available_without_capability(self):
        allowed, reason = authorize_http(
            method="GET",
            bind_host="127.0.0.1",
            host_header="127.0.0.1:8080",
            origin=None,
            request_scheme="http",
            expected_capability=CAPABILITY,
        )
        self.assertTrue(allowed)
        self.assertEqual(reason, "allowed")

    def test_websocket_rejects_cross_origin_before_acceptance(self):
        allowed, reason = authorize_websocket(
            bind_host="127.0.0.1",
            host_header="127.0.0.1:8080",
            origin="https://example.test",
            request_scheme="ws",
            expected_capability=CAPABILITY,
            authorization=f"Bearer {CAPABILITY}",
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "origin_not_allowed")

    def test_websocket_requires_capability(self):
        allowed, reason = authorize_websocket(
            bind_host="127.0.0.1",
            host_header="127.0.0.1:8080",
            origin="http://127.0.0.1:8080",
            request_scheme="ws",
            expected_capability=CAPABILITY,
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "capability_required")

    def test_websocket_accepts_browser_cookie(self):
        allowed, reason = authorize_websocket(
            bind_host="127.0.0.1",
            host_header="127.0.0.1:8080",
            origin="http://127.0.0.1:8080",
            request_scheme="ws",
            expected_capability=CAPABILITY,
            cookie_capability=CAPABILITY,
        )
        self.assertTrue(allowed)
        self.assertEqual(reason, "allowed")


class CapabilityTests(unittest.TestCase):
    def test_bearer_precedes_cookie_and_uses_exact_match(self):
        self.assertTrue(
            capability_matches(
                CAPABILITY,
                authorization=f"Bearer {CAPABILITY}",
                cookie_capability="wrong",
            )
        )
        self.assertFalse(
            capability_matches(
                CAPABILITY,
                authorization="Bearer wrong",
                cookie_capability=CAPABILITY,
            )
        )

    def test_capability_is_persistent_and_not_replaced(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "data" / "control-capability.token"
            first = load_or_create_capability(path)
            second = load_or_create_capability(path)
            self.assertEqual(first, second)
            self.assertGreaterEqual(len(first), 32)
            self.assertEqual(path.read_text(encoding="utf-8").strip(), first)


if __name__ == "__main__":
    unittest.main()
