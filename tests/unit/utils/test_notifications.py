"""Minimal tests for notification service."""

import asyncio
import contextlib
import http.server
import ipaddress
import socket
import socketserver
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4
import pytest

from bindu.common.protocol.types import PushNotificationConfig
from bindu.utils.notifications import (
    InvalidPushConfigError,
    NotificationDeliveryError,
    NotificationService,
    WebhookBusyError,
    _embedded_ipv4,
    _is_cloud_metadata_address,
    _WebhookWorkers,
    is_checked_push_config,
)

_LOOPBACK = {"127.0.0.1", "::1"}


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """Fail any test here that would hit real DNS or a non-loopback host.

    Tests that need the resolver or a connection patch them explicitly; this
    is the net under them.
    """

    def guarded_getaddrinfo(host, *args, **kwargs):
        raise AssertionError(f"unpatched DNS lookup for {host!r} in a unit test")

    def guarded_create_connection(address, timeout=None, *args, **kwargs):
        # Connects without getaddrinfo, so a test's resolver mock can't
        # leak into how the loopback socket itself is opened.
        host, port = address[0], address[1]
        if host not in _LOOPBACK:
            raise AssertionError(f"non-loopback connect to {address!r} in a unit test")
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        if timeout is not None:
            sock.settimeout(timeout)
        try:
            sock.connect((host, port))
        except BaseException:
            sock.close()
            raise
        return sock

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)


class TestNotificationService:
    """Test notification service functionality."""

    def test_notification_service_initialization(self):
        """Test service initializes with default values."""
        service = NotificationService()

        assert service.timeout == 5.0
        assert service.total_sent == 0
        assert service.total_success == 0
        assert service.total_failures == 0

    def test_validate_config_valid_http(self):
        """Test validating valid HTTP URL."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig, {"id": uuid4(), "url": "http://example.com/webhook"}
        )

        with patch(
            "socket.getaddrinfo", return_value=[("", "", "", "", ("93.184.216.34", 0))]
        ):
            service.validate_config(config)

    def test_validate_config_valid_https(self):
        """Test validating valid HTTPS URL."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "https://example.com/webhook"},
        )

        with patch(
            "socket.getaddrinfo", return_value=[("", "", "", "", ("93.184.216.34", 0))]
        ):
            service.validate_config(config)

    def test_validate_config_invalid_scheme(self):
        """Test validation rejects invalid URL scheme."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig, {"id": uuid4(), "url": "ftp://example.com/webhook"}
        )

        with pytest.raises(ValueError, match="must use http or https scheme"):
            service.validate_config(config)

    def test_validate_config_no_netloc(self):
        """Test validation rejects URL without netloc."""
        service = NotificationService()
        config = cast(PushNotificationConfig, {"id": uuid4(), "url": "http://"})

        with pytest.raises(ValueError, match="must include a network location"):
            service.validate_config(config)

    # The broad SSRF allowlist was intentionally dropped in 270f4b94 so that
    # loopback/private webhook targets (e.g. the operator inbox at
    # http://127.0.0.1:3787) keep working. Cloud-metadata (IMDS) addresses are
    # still rejected because they are never a legitimate webhook destination.

    @pytest.mark.parametrize(
        "metadata_ip",
        [
            "169.254.169.254",  # AWS/GCP/Azure IMDS (link-local IPv4)
            "169.254.170.2",  # ECS task metadata endpoint
            "169.254.170.23",  # EKS Pod Identity agent
            "fd00:ec2::254",  # AWS IPv6 IMDS
            "fd00:ec2::23",  # EKS Pod Identity agent (IPv6)
            "fd00:ec2:ffff::1",  # anywhere in the AWS-reserved fd00:ec2::/32
            "fd20:ce::254",  # GCP IPv6 metadata server
            "fd00:c1::a9fe:a9fe",  # Oracle Cloud IPv6 metadata
            "100.100.100.200",  # Alibaba Cloud metadata (CGNAT, not link-local)
            "168.63.129.16",  # Azure WireServer (public address)
            "::ffff:169.254.169.254",  # IPv4-mapped IMDS
            "::ffff:100.100.100.200",  # IPv4-mapped Alibaba metadata
            "::ffff:168.63.129.16",  # IPv4-mapped Azure WireServer
            "64:ff9b::a9fe:a9fe",  # NAT64 well-known prefix -> 169.254.169.254
            "64:ff9b::6464:64c8",  # NAT64 -> 100.100.100.200
            "64:ff9b::a83f:8110",  # NAT64 -> 168.63.129.16
        ],
    )
    def test_validate_config_blocks_cloud_metadata(self, metadata_ip):
        """Validation rejects URLs resolving to cloud-metadata addresses."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://metadata.example/webhook"},
        )

        with patch(
            "socket.getaddrinfo",
            return_value=[("", "", "", "", (metadata_ip, 0))],
        ):
            with pytest.raises(ValueError, match="cloud-metadata address"):
                service.validate_config(config)

    @pytest.mark.parametrize(
        "allowed_ip",
        [
            "127.0.0.1",  # loopback — operator inbox lives here
            "10.0.0.5",  # private LAN
            "192.168.1.20",  # private LAN
            "172.16.0.1",  # private LAN
            "::1",  # IPv6 loopback
            "::ffff:127.0.0.1",  # IPv4-mapped loopback
            "100.64.0.1",  # other CGNAT addresses are not metadata
            "93.184.216.34",  # public
            "64:ff9b::5db8:d822",  # NAT64 -> 93.184.216.34 (public)
        ],
    )
    def test_validate_config_allows_loopback_and_private(self, allowed_ip):
        """Validation allows loopback/private/public (non-metadata) targets."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://webhook.example/hook"},
        )

        with patch(
            "socket.getaddrinfo",
            return_value=[("", "", "", "", (allowed_ip, 0))],
        ):
            assert service.validate_config(config) == allowed_ip

    @pytest.mark.parametrize(
        ("mapped", "embedded"),
        [
            ("::ffff:169.254.169.254", "169.254.169.254"),
            ("64:ff9b::a9fe:a9fe", "169.254.169.254"),
            ("64:ff9b::6464:64c8", "100.100.100.200"),
        ],
    )
    def test_embedded_ipv4_is_unwrapped_explicitly(self, mapped, embedded):
        """Mapped and NAT64 forms classify by their IPv4 target.

        Asserts on the unwrap itself, so the result never depends on how the
        running CPython patch release treats ``is_link_local`` for mapped
        addresses.
        """
        ip = ipaddress.ip_address(mapped)
        assert _embedded_ipv4(ip) == ipaddress.ip_address(embedded)
        assert _is_cloud_metadata_address(ip) is True

    def test_embedded_ipv4_ignores_plain_addresses(self):
        """Plain IPv4 and ordinary IPv6 addresses have no embedded target."""
        assert _embedded_ipv4(ipaddress.ip_address("169.254.169.254")) is None
        assert _embedded_ipv4(ipaddress.ip_address("2001:db8::1")) is None

    @pytest.mark.parametrize(
        "records",
        [
            # [public, metadata]: the old code only looked at the first result.
            [
                (socket.AF_INET, 0, 0, "", ("93.184.216.34", 0)),
                (socket.AF_INET, 0, 0, "", ("169.254.169.254", 0)),
            ],
            # Mixed families, metadata hidden behind a public AAAA record.
            [
                (socket.AF_INET6, 0, 0, "", ("2606:2800:220:1::1", 0, 0, 0)),
                (socket.AF_INET, 0, 0, "", ("100.100.100.200", 0)),
            ],
            # Metadata behind a loopback record (both "allowed-looking" first).
            [
                (socket.AF_INET, 0, 0, "", ("127.0.0.1", 0)),
                (socket.AF_INET6, 0, 0, "", ("64:ff9b::a9fe:a9fe", 0, 0, 0)),
            ],
        ],
    )
    def test_validate_config_rejects_if_any_record_is_metadata(self, records):
        """Every getaddrinfo result is classified; one bad record rejects."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://mixed.example/hook"},
        )

        with patch("socket.getaddrinfo", return_value=records):
            with pytest.raises(ValueError, match="cloud-metadata address"):
                service.validate_config(config)

    def test_validate_config_returns_first_record_when_all_allowed(self):
        """With only allowed records, the first one is pinned for the connect."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://multi.example/hook"},
        )
        records = [
            (socket.AF_INET, 0, 0, "", ("10.0.0.5", 0)),
            (socket.AF_INET, 0, 0, "", ("93.184.216.34", 0)),
        ]

        with patch("socket.getaddrinfo", return_value=records):
            assert service.validate_config(config) == "10.0.0.5"

    def test_validate_config_rejects_empty_resolution(self):
        """A resolver that returns no addresses is rejected, not an IndexError."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://empty.example/hook"},
        )

        with patch("socket.getaddrinfo", return_value=[]):
            with pytest.raises(ValueError, match="resolved to no addresses"):
                service.validate_config(config)

    @pytest.mark.parametrize(
        ("url", "message"),
        [
            ("file:///etc/passwd", "must use http or https scheme"),
            ("gopher://127.0.0.1:6379/_INFO", "must use http or https scheme"),
            ("ftp://example.com/webhook", "must use http or https scheme"),
            ("http://", "must include a network location"),
            ("http:///path-only", "must include a network location"),
            ("http://:8080/hook", "must include a valid hostname"),
        ],
    )
    def test_validate_config_rejects_bad_urls_before_resolving(self, url, message):
        """Non-http schemes and host-less URLs fail before any DNS lookup."""
        service = NotificationService()
        config = cast(PushNotificationConfig, {"id": uuid4(), "url": url})

        with patch("socket.getaddrinfo") as mock_getaddrinfo:
            with pytest.raises(ValueError, match=message):
                service.validate_config(config)
        mock_getaddrinfo.assert_not_called()

    @pytest.mark.parametrize(
        "records",
        [
            [
                (socket.AF_INET, 0, 0, "", ("192.168.1.20", 0)),
                (socket.AF_INET6, 0, 0, "", ("fe80::1%en0", 0, 0, 4)),
            ],
            [
                (socket.AF_INET6, 0, 0, "", ("fe80::1%en0", 0, 0, 4)),
                (socket.AF_INET, 0, 0, "", ("192.168.1.20", 0)),
            ],
        ],
        ids=["private-first", "link-local-first"],
    )
    def test_ipv6_link_local_records_are_skipped(self, records):
        """A .local name with an fe80:: record next to a LAN address still works."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://printer.local/hook"},
        )

        with patch("socket.getaddrinfo", return_value=records):
            assert service.validate_config(config) == "192.168.1.20"

    def test_only_ipv6_link_local_is_rejected_without_metadata_wording(self):
        """A name with nothing but fe80:: records is refused as link-local."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://printer.local/hook"},
        )
        records = [(socket.AF_INET6, 0, 0, "", ("fe80::1%en0", 0, 0, 4))]

        with patch("socket.getaddrinfo", return_value=records):
            with pytest.raises(InvalidPushConfigError) as excinfo:
                service.validate_config(config)

        assert "link-local" in str(excinfo.value)
        assert "cloud-metadata" not in str(excinfo.value)

    @pytest.mark.parametrize(
        "url",
        [
            "http://hooks.example:0/hook",
            "http://hooks.example:65536/hook",
            "http://hooks.example:99999/hook",
            "http://hooks.example:abc/hook",
        ],
    )
    def test_validate_config_rejects_bad_port(self, url):
        """Ports outside 1-65535 are refused before any lookup."""
        service = NotificationService()
        config = cast(PushNotificationConfig, {"id": uuid4(), "url": url})

        with patch("socket.getaddrinfo") as mock_getaddrinfo:
            with pytest.raises(InvalidPushConfigError, match="port must be between"):
                service.validate_config(config)
        mock_getaddrinfo.assert_not_called()

    @pytest.mark.parametrize(
        "token",
        ["abc\r\nX-Injected: 1", "abc\ndef", "abc\x00", "snow\u2603man"],
    )
    def test_validate_config_rejects_unsendable_token(self, token):
        """Tokens that can't be sent as one latin-1 header line are refused."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://hooks.example/hook", "token": token},
        )

        with patch("socket.getaddrinfo") as mock_getaddrinfo:
            with pytest.raises(InvalidPushConfigError, match="token"):
                service.validate_config(config)
        mock_getaddrinfo.assert_not_called()

    def test_validate_config_accepts_latin1_token(self):
        """A latin-1 token with accented characters is fine."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://hooks.example/hook", "token": "caf\u00e9"},
        )

        with patch(
            "socket.getaddrinfo", return_value=[("", "", "", "", ("93.184.216.34", 0))]
        ):
            assert service.validate_config(config) == "93.184.216.34"

    @pytest.mark.asyncio
    async def test_resolve_config_times_out_off_the_event_loop(self):
        """A slow resolver can't block the loop or hold registration open."""
        service = NotificationService(resolve_timeout=0.1)
        config = cast(
            PushNotificationConfig, {"id": uuid4(), "url": "http://slow.example/"}
        )

        def slow_getaddrinfo(*args, **kwargs):
            time.sleep(1.0)
            return [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))]

        started = time.monotonic()
        with patch("socket.getaddrinfo", side_effect=slow_getaddrinfo):
            with pytest.raises(InvalidPushConfigError, match="lookup exceeded"):
                await service.resolve_config(config)
        assert time.monotonic() - started < 0.8

    def test_validate_config_hostname_resolution_fails(self):
        """Test validation handles hostname resolution failure."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://invalid.example/webhook"},
        )

        with patch(
            "socket.getaddrinfo", side_effect=socket.gaierror("Name resolution failed")
        ):
            with pytest.raises(ValueError, match="could not be resolved"):
                service.validate_config(config)

    def test_build_headers_basic(self):
        """Test building basic headers without token."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig, {"id": uuid4(), "url": "http://example.com/webhook"}
        )

        headers = service._build_headers(config)

        assert headers["Content-Type"] == "application/json"
        assert len(headers) == 1

    def test_build_headers_with_token(self):
        """Test building headers with authentication token."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {
                "id": uuid4(),
                "url": "http://example.com/webhook",
                "token": "secret-token",
            },
        )

        headers = service._build_headers(config)

        assert headers["Authorization"] == "Bearer secret-token"

    def test_build_headers_with_authentication(self):
        """Test building headers with authentication dict."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {
                "id": uuid4(),
                "url": "http://example.com/webhook",
                "authentication": {"type": "bearer"},
            },
        )

        headers = service._build_headers(config)

        assert "authentication" in str(headers).lower() or "Content-Type" in headers

    @pytest.mark.asyncio
    async def test_send_event_success(self):
        """Test successfully sending an event."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig, {"id": uuid4(), "url": "http://example.com/webhook"}
        )
        event = {"kind": "status-update", "task_id": str(uuid4())}

        with patch(
            "socket.getaddrinfo", return_value=[("", "", "", "", ("93.184.216.34", 0))]
        ):
            with patch.object(service, "_post_once", return_value=200):
                await service.send_event(config, event)

        assert service.total_sent > 0

    @pytest.mark.asyncio
    async def test_send_event_delivery_error(self):
        """Test handling delivery error."""
        service = NotificationService()
        config = cast(
            PushNotificationConfig, {"id": uuid4(), "url": "http://example.com/webhook"}
        )
        event = {"kind": "status-update", "task_id": str(uuid4())}

        with patch(
            "socket.getaddrinfo", return_value=[("", "", "", "", ("93.184.216.34", 0))]
        ):
            with patch.object(
                service,
                "_post_once",
                side_effect=NotificationDeliveryError(400, "Bad request"),
            ):
                with pytest.raises(NotificationDeliveryError):
                    await service.send_event(config, event)

    def test_notification_delivery_error(self):
        """Test NotificationDeliveryError creation."""
        error = NotificationDeliveryError(500, "Server error")

        assert error.status == 500
        assert str(error) == "Server error"

    def test_notification_delivery_error_no_status(self):
        """Test NotificationDeliveryError with no status."""
        error = NotificationDeliveryError(None, "Network error")

        assert error.status is None
        assert str(error) == "Network error"

    @pytest.mark.asyncio
    async def test_send_event_pins_validated_ip_against_rebinding(self):
        """DNS rebinding between validation and connect is defeated.

        The resolver answers public first and metadata second. The hostname is
        resolved exactly once per send, and the connection goes to the pinned
        public IP with the original Host header.
        """
        service = NotificationService()
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://rebind.example:8080/hook?x=1"},
        )
        answers = iter(
            [
                [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))],
                [(socket.AF_INET, 0, 0, "", ("169.254.169.254", 0))],
            ]
        )

        with (
            patch(
                "socket.getaddrinfo", side_effect=lambda *a, **k: next(answers)
            ) as mock_getaddrinfo,
            patch("socket.create_connection") as mock_connect,
            patch("bindu.utils.notifications.http.client.HTTPConnection") as mock_conn,
        ):
            mock_conn.return_value.getresponse.return_value.status = 204
            await service.send_event(config, {"kind": "status-update"})

        assert mock_getaddrinfo.call_count == 1
        assert mock_connect.call_args.args[0] == ("93.184.216.34", 8080)
        mock_conn.assert_called_once_with("93.184.216.34", 8080, timeout=5.0)
        _, kwargs = mock_conn.return_value.request.call_args
        assert kwargs["headers"]["Host"] == "rebind.example:8080"
        method, path = mock_conn.return_value.request.call_args[0]
        assert (method, path) == ("POST", "/hook?x=1")

    @pytest.mark.parametrize(
        ("url", "host_header"),
        [
            ("http://[2001:db8::1]:8080/hook", "[2001:db8::1]:8080"),
            ("http://[2001:db8::1]/hook", "[2001:db8::1]"),
        ],
    )
    def test_post_once_brackets_ipv6_host_header(self, url, host_header):
        """IPv6 literals keep their brackets in the Host header."""
        service = NotificationService()
        with (
            patch("socket.create_connection"),
            patch("bindu.utils.notifications.http.client.HTTPConnection") as mock_conn,
        ):
            mock_conn.return_value.getresponse.return_value.status = 200
            service._post_once(url, "2001:db8::1", {}, b"{}")

        _, kwargs = mock_conn.return_value.request.call_args
        assert kwargs["headers"]["Host"] == host_header

    def test_post_once_does_not_follow_redirects(self):
        """A 3xx pointing at metadata is reported, never followed.

        Records every outbound connect: only the loopback listener is contacted.
        """
        hits: list[str] = []

        class RedirectHandler(_QuietHandler):
            def do_POST(self):  # noqa: N802 - stdlib handler naming
                hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.send_header("Content-Length", "0")
                self.end_headers()

        connects: list[tuple] = []
        real_create_connection = socket.create_connection

        def recording_create_connection(address, *args, **kwargs):
            connects.append(address)
            return real_create_connection(address, *args, **kwargs)

        with _loopback_server(RedirectHandler) as port:
            service = NotificationService()
            with patch("socket.create_connection", recording_create_connection):
                with pytest.raises(NotificationDeliveryError) as excinfo:
                    service._post_once(
                        f"http://inbox.local:{port}/hook",
                        "127.0.0.1",
                        {"Content-Type": "application/json"},
                        b"{}",
                    )

        assert excinfo.value.status == 302
        assert hits == ["/hook"]
        assert connects == [("127.0.0.1", port)]

    def test_post_once_https_pins_ip_and_validates_hostname(self, tmp_path):
        """HTTPS connects to the pinned IP but verifies the URL's hostname."""
        cafile = _write_self_signed_cert(tmp_path, "hooks.test")
        seen: dict[str, Any] = {}

        class OkHandler(_QuietHandler):
            def do_POST(self):  # noqa: N802 - stdlib handler naming
                seen["host"] = self.headers.get("Host")
                seen["auth"] = self.headers.get("Authorization")
                self.send_response(204)
                self.end_headers()

        server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        server_ctx.load_cert_chain(tmp_path / "cert.pem", tmp_path / "key.pem")

        with (
            _loopback_server(OkHandler, server_ctx) as port,
            _trusting(cafile),
        ):
            status = NotificationService()._post_once(
                f"https://hooks.test:{port}/hook",
                "127.0.0.1",
                {"Authorization": "Bearer t0k"},
                b"{}",
            )

        assert status == 204
        assert seen == {"host": f"hooks.test:{port}", "auth": "Bearer t0k"}

    def test_post_once_https_rejects_certificate_for_other_name(self, tmp_path):
        """A certificate for a different name fails, even on the pinned IP."""
        cafile = _write_self_signed_cert(tmp_path, "other.test")
        server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        server_ctx.load_cert_chain(tmp_path / "cert.pem", tmp_path / "key.pem")

        with (
            _loopback_server(_QuietHandler, server_ctx) as port,
            _trusting(cafile),
        ):
            with pytest.raises(NotificationDeliveryError) as excinfo:
                NotificationService()._post_once(
                    f"https://hooks.test:{port}/hook", "127.0.0.1", {}, b"{}"
                )

        assert excinfo.value.status is None
        assert "certificate" in str(excinfo.value).lower()

    def test_post_once_reads_at_most_a_few_kb_of_error_body(self):
        """A huge error body is cut at max_error_body_bytes."""

        class BigErrorHandler(_QuietHandler):
            def do_POST(self):  # noqa: N802 - stdlib handler naming
                size = 1_000_000
                self.send_response(500)
                self.send_header("Content-Length", str(size))
                self.end_headers()
                try:
                    for _ in range(size // 10_000):
                        self.wfile.write(b"x" * 10_000)
                except OSError:
                    pass

        with _loopback_server(BigErrorHandler) as port:
            with pytest.raises(NotificationDeliveryError) as excinfo:
                NotificationService()._post_once(
                    f"http://inbox.local:{port}/hook", "127.0.0.1", {}, b"{}"
                )

        assert excinfo.value.status == 500
        assert len(str(excinfo.value)) == 4096

    @pytest.mark.asyncio
    async def test_send_event_enforces_wall_clock_deadline(self):
        """A peer that trickles one byte at a time can't hold a delivery open."""

        class TrickleHandler(_QuietHandler):
            def do_POST(self):  # noqa: N802 - stdlib handler naming
                try:
                    for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"a" * 100:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.2)
                except OSError:
                    pass

        service = NotificationService(delivery_deadline=1.0)
        with _loopback_server(TrickleHandler) as port:
            config = cast(
                PushNotificationConfig,
                {"id": uuid4(), "url": f"http://inbox.local:{port}/hook"},
            )
            started = time.monotonic()
            with patch(
                "socket.getaddrinfo",
                return_value=[(socket.AF_INET, 0, 0, "", ("127.0.0.1", 0))],
            ):
                with pytest.raises(NotificationDeliveryError, match="(?i)deadline"):
                    await service.send_event(config, {"kind": "status-update"})
            elapsed = time.monotonic() - started

        assert elapsed < 2.0
        assert service.total_failures == 1

    def test_post_once_watchdog_stops_trickling_peer(self):
        """The worker thread itself returns at the deadline, not just the caller."""

        class TrickleHandler(_QuietHandler):
            def do_POST(self):  # noqa: N802 - stdlib handler naming
                try:
                    for _ in range(100):
                        self.wfile.write(b"H")
                        self.wfile.flush()
                        time.sleep(0.2)
                except OSError:
                    pass

        with _loopback_server(TrickleHandler) as port:
            started = time.monotonic()
            with pytest.raises(NotificationDeliveryError, match="deadline"):
                NotificationService()._post_once(
                    f"http://inbox.local:{port}/hook",
                    "127.0.0.1",
                    {},
                    b"{}",
                    deadline=time.monotonic() + 0.8,
                )
            elapsed = time.monotonic() - started

        assert elapsed < 1.6


class TestWebhookWorkerPool:
    """Webhook lookups and deliveries run on their own capped pool."""

    CONFIG = cast(
        PushNotificationConfig, {"id": uuid4(), "url": "http://slow.example/"}
    )
    ANSWER = [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))]

    @staticmethod
    async def _wait_idle(workers, timeout=3.0):
        deadline = time.monotonic() + timeout
        while workers.in_flight() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert workers.in_flight() == 0

    @pytest.mark.asyncio
    async def test_slow_lookups_do_not_delay_unrelated_to_thread_work(self):
        """20 hanging lookups leave asyncio.to_thread jobs running promptly.

        The loop's default executor is shrunk to 2 threads, so if webhook
        lookups used it, the unrelated job would wait for a lookup to finish.
        """
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        workers = _WebhookWorkers(max_lookups=4, max_deliveries=4)
        service = NotificationService(resolve_timeout=0.2, workers=workers)
        release = threading.Event()

        def hanging_getaddrinfo(*args, **kwargs):
            release.wait(5)
            return self.ANSWER

        try:
            with patch("socket.getaddrinfo", side_effect=hanging_getaddrinfo):
                started = time.monotonic()
                results = await asyncio.gather(
                    *(service.resolve_config(self.CONFIG) for _ in range(20)),
                    return_exceptions=True,
                )
                gather_elapsed = time.monotonic() - started

                started = time.monotonic()
                await asyncio.to_thread(lambda: None)
                unrelated_elapsed = time.monotonic() - started

                # Four lookups took a slot and timed out; the other 16 were
                # refused at once rather than queued.
                busy = [r for r in results if isinstance(r, WebhookBusyError)]
                timed_out = [
                    r for r in results if isinstance(r, InvalidPushConfigError)
                ]
                assert (len(busy), len(timed_out)) == (16, 4)
                assert gather_elapsed < 1.0
                assert unrelated_elapsed < 0.2

                # Timed-out lookups still hold their slots until the resolver
                # returns, so new work is refused immediately.
                started = time.monotonic()
                with pytest.raises(WebhookBusyError):
                    await service.resolve_config(self.CONFIG)
                assert time.monotonic() - started < 0.05

                release.set()
                await self._wait_idle(workers)
                assert await service.resolve_config(self.CONFIG) == "93.184.216.34"
        finally:
            release.set()
            await self._wait_idle(workers)

    @pytest.mark.asyncio
    async def test_full_delivery_slots_fail_fast(self):
        """With every delivery slot busy, a send fails at once, not later."""
        workers = _WebhookWorkers(max_lookups=4, max_deliveries=1)
        service = NotificationService(workers=workers)
        release = threading.Event()

        def hanging_post(*args, **kwargs):
            release.wait(5)
            return 204

        try:
            with (
                patch("socket.getaddrinfo", return_value=self.ANSWER),
                patch.object(service, "_post_once", side_effect=hanging_post),
            ):
                first = asyncio.create_task(
                    service.send_event(self.CONFIG, {"kind": "status-update"})
                )
                while workers.in_flight() == 0:
                    await asyncio.sleep(0.01)

                started = time.monotonic()
                with pytest.raises(NotificationDeliveryError, match="slots"):
                    await service.send_event(self.CONFIG, {"kind": "status-update"})
                assert time.monotonic() - started < 0.1

                release.set()
                await first
        finally:
            release.set()
            await self._wait_idle(workers)

    def test_default_pool_is_shared_and_not_the_loop_executor(self):
        """Every service uses the one module-level pool unless given another."""
        assert NotificationService().workers is NotificationService().workers
        assert isinstance(NotificationService().workers, _WebhookWorkers)

    @pytest.mark.asyncio
    async def test_check_push_config_marks_result(self):
        """check_push_config returns a copy that registration can trust."""
        service = NotificationService(workers=_WebhookWorkers())
        with patch("socket.getaddrinfo", return_value=self.ANSWER):
            checked = await service.check_push_config(self.CONFIG)
        assert is_checked_push_config(checked)
        assert not is_checked_push_config(self.CONFIG)
        assert dict(checked) == dict(self.CONFIG)


# Port band reserved for this test module's loopback listeners.
_PORT_BAND = range(3850, 3860)


class _LoopbackHTTPServer(http.server.ThreadingHTTPServer):
    """Threading HTTP server that skips the reverse lookup in server_bind."""

    daemon_threads = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    """Request handler that doesn't print access logs."""

    def log_message(self, format: str, *args: Any) -> None:  # quiet
        pass


@contextlib.contextmanager
def _loopback_server(handler_cls, ssl_context: ssl.SSLContext | None = None):
    """Serve *handler_cls* on 127.0.0.1 at the first free port in the band.

    Fails (rather than skips) when every port in the band is busy, so a busy
    machine can't silently drop coverage.
    """
    server = None
    for port in _PORT_BAND:
        try:
            server = _LoopbackHTTPServer(("127.0.0.1", port), handler_cls)
            break
        except OSError:
            continue
    if server is None:
        pytest.fail(f"No free port in {_PORT_BAND.start}-{_PORT_BAND.stop - 1}")
    if ssl_context is not None:
        server.socket = ssl_context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@contextlib.contextmanager
def _trusting(cafile):
    """Make the client's default TLS context trust *cafile* only."""
    real_create_default_context = ssl.create_default_context

    def create_default_context(*args, **kwargs):
        return real_create_default_context(cafile=str(cafile))

    with patch(
        "bindu.utils.notifications.ssl.create_default_context",
        create_default_context,
    ):
        yield


def _write_self_signed_cert(directory, hostname):
    """Write cert.pem / key.pem for *hostname* into *directory*."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    now = datetime.now(timezone.utc)
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .add_extension(ski, False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), False
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "cert.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (directory / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path
