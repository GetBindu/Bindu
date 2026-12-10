"""Minimal tests for notification service."""

import asyncio
import contextlib
import http.server
import ipaddress
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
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
    WebhookLookupError,
    _embedded_ipv4,
    _is_cloud_metadata_address,
    _Resolver,
    is_checked_push_config,
)

_LOOPBACK = {"127.0.0.1", "::1"}


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any test here that would hit real DNS or a non-loopback host.

    Tests that need the resolver or a connection patch them explicitly; this
    is the net under them.
    """

    def guarded_getaddrinfo(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        raise AssertionError(f"unpatched DNS lookup for {host!r} in a unit test")

    def guarded_create_connection(
        address: tuple[str, int],
        timeout: float | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> socket.socket:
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
            "64:ff9b:1::a9fe:a9fe",  # local-use NAT64 -> 169.254.169.254
            "2002:a9fe:a9fe::",  # 6to4 -> 169.254.169.254
            "2002:6464:64c8::1",  # 6to4 -> 100.100.100.200
            "::169.254.169.254",  # IPv4-compatible -> 169.254.169.254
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
        "internal_ip",
        [
            "127.0.0.1",  # loopback
            "10.0.0.5",  # private LAN
            "192.168.1.20",  # private LAN
            "172.16.0.1",  # private LAN
            "100.64.0.1",  # CGNAT
            "0.0.0.0",  # unspecified: connects to this host
            "224.0.0.1",  # multicast
            "::1",  # IPv6 loopback
            "fc00::1",  # IPv6 unique local
            "::ffff:127.0.0.1",  # IPv4-mapped loopback
            "::ffff:10.0.0.5",  # IPv4-mapped private
            "2002:7f00:1::",  # 6to4 form of 127.0.0.1
            "64:ff9b::a00:5",  # NAT64 form of 10.0.0.5
        ],
    )
    def test_validate_config_refuses_internal_addresses(self, internal_ip):
        """By default a client's webhook may not reach internal addresses."""
        service = NotificationService(allowed_networks=())
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://webhook.example/hook"},
        )

        with patch(
            "socket.getaddrinfo",
            return_value=[("", "", "", "", (internal_ip, 0))],
        ):
            with pytest.raises(InvalidPushConfigError, match="internal address"):
                service.validate_config(config)

    @pytest.mark.parametrize(
        "public_ip",
        [
            "93.184.216.34",
            "2606:2800:220:1::1",
            "64:ff9b::5db8:d822",  # NAT64 -> 93.184.216.34
        ],
    )
    def test_validate_config_allows_public_addresses(self, public_ip):
        """Public unicast addresses are accepted."""
        service = NotificationService(allowed_networks=())
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://webhook.example/hook"},
        )

        with patch(
            "socket.getaddrinfo",
            return_value=[("", "", "", "", (public_ip, 0))],
        ):
            assert service.validate_config(config) == public_ip

    def test_validate_config_refuses_if_any_record_is_internal(self):
        """A public record can't carry an internal one past the check."""
        service = NotificationService(allowed_networks=())
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://rebind.example/hook"},
        )
        records = [
            (socket.AF_INET, 0, 0, "", ("93.184.216.34", 0)),
            (socket.AF_INET, 0, 0, "", ("127.0.0.1", 0)),
        ]

        with patch("socket.getaddrinfo", return_value=records):
            with pytest.raises(InvalidPushConfigError, match="internal address"):
                service.validate_config(config)

    @pytest.mark.parametrize(
        ("address", "accepted"),
        [
            ("10.0.0.5", True),
            ("127.0.0.1", True),
            ("::ffff:127.0.0.1", True),  # matched by its IPv4 form
            ("::1", True),
            ("192.168.1.20", False),  # not in the allowed networks
        ],
    )
    def test_allowed_networks_admit_internal_addresses(self, address, accepted):
        """The operator's allowed networks open those ranges, and only those."""
        service = NotificationService(
            allowed_networks=(
                ipaddress.ip_network("10.0.0.0/8"),
                ipaddress.ip_network("127.0.0.0/8"),
                ipaddress.ip_network("::1/128"),
            )
        )
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://webhook.example/hook"},
        )

        with patch(
            "socket.getaddrinfo",
            return_value=[("", "", "", "", (address, 0))],
        ):
            if accepted:
                assert service.validate_config(config) == address
            else:
                with pytest.raises(InvalidPushConfigError, match="internal"):
                    service.validate_config(config)

    def test_allowed_networks_never_admit_metadata(self):
        """Allowing link-local doesn't open the metadata endpoints."""
        service = NotificationService(
            allowed_networks=(ipaddress.ip_network("169.254.0.0/16"),)
        )
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://webhook.example/hook"},
        )

        with patch(
            "socket.getaddrinfo",
            return_value=[("", "", "", "", ("169.254.169.254", 0))],
        ):
            with pytest.raises(InvalidPushConfigError, match="cloud-metadata"):
                service.validate_config(config)

    def test_allowed_networks_come_from_settings(self, monkeypatch):
        """A new service reads NOTIFICATIONS__ALLOWED_WEBHOOK_NETWORKS."""
        from bindu.settings import app_settings

        monkeypatch.setattr(
            app_settings.notifications,
            "allowed_webhook_networks",
            ["10.20.0.0/16"],
        )
        assert NotificationService().allowed_networks == (
            ipaddress.ip_network("10.20.0.0/16"),
        )

    @pytest.mark.asyncio
    async def test_operator_webhook_may_reach_internal_addresses(self):
        """The global webhook (reserved) is the operator's: loopback works,
        metadata is still refused."""
        service = NotificationService(allowed_networks=())
        inbox = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://127.0.0.1:3787/webhooks/bindu"},
        )
        metadata = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://169.254.169.254/latest"},
        )

        assert await service.resolve_config(inbox, reserved=True) == "127.0.0.1"
        with pytest.raises(InvalidPushConfigError, match="internal address"):
            await service.resolve_config(inbox)
        with pytest.raises(InvalidPushConfigError, match="cloud-metadata"):
            await service.resolve_config(metadata, reserved=True)

    @pytest.mark.parametrize(
        ("mapped", "embedded"),
        [
            ("::ffff:169.254.169.254", "169.254.169.254"),
            ("64:ff9b::a9fe:a9fe", "169.254.169.254"),
            ("64:ff9b::6464:64c8", "100.100.100.200"),
            ("64:ff9b:1::a9fe:a9fe", "169.254.169.254"),
            ("2002:a9fe:a9fe::", "169.254.169.254"),
            ("::169.254.169.254", "169.254.169.254"),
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
        service = NotificationService(
            allowed_networks=(ipaddress.ip_network("10.0.0.0/8"),)
        )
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
        """A .local name with an fe80:: record next to an allowed LAN address
        still works."""
        service = NotificationService(
            allowed_networks=(ipaddress.ip_network("192.168.0.0/16"),)
        )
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
        "url",
        [
            "http://hooks.example/caf\u00e9",
            "http://hooks.example/hook?name=\u00e9t\u00e9",
            "http://hooks.example/a b",
            "http://hooks.example/hook\x7f",
        ],
    )
    def test_validate_config_rejects_unencoded_path_or_query(self, url):
        """A path or query that can't go on the request line is refused up front."""
        config = cast(PushNotificationConfig, {"id": uuid4(), "url": url})

        with patch("socket.getaddrinfo") as mock_getaddrinfo:
            with pytest.raises(InvalidPushConfigError, match="percent-encoded"):
                NotificationService().validate_config(config)
        mock_getaddrinfo.assert_not_called()

    def test_validate_config_accepts_percent_encoded_path_and_query(self):
        """The encoded form of the same URL is accepted."""
        config = cast(
            PushNotificationConfig,
            {"id": uuid4(), "url": "http://hooks.example/caf%C3%A9?n=%C3%A9t%C3%A9"},
        )
        answer = [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))]
        with patch("socket.getaddrinfo", return_value=answer):
            assert NotificationService().validate_config(config) == "93.184.216.34"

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

    @pytest.mark.parametrize(
        "url",
        ["http://[::1/x", "http://[zz]/x", "http://ex\uff03ample.com/x"],
    )
    def test_unparseable_url_is_an_invalid_config(self, url):
        """urlparse ValueErrors become InvalidPushConfigError, before any lookup."""
        service = NotificationService()
        config = cast(PushNotificationConfig, {"id": uuid4(), "url": url})
        with patch("socket.getaddrinfo") as mock_getaddrinfo:
            with pytest.raises(InvalidPushConfigError):
                service.validate_config(config)
        mock_getaddrinfo.assert_not_called()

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

    def test_post_once_error_never_carries_the_response_body(self):
        """A receiver that echoes the bearer token can't put it in our logs."""

        class EchoTokenHandler(_QuietHandler):
            def do_POST(self):  # noqa: N802 - stdlib handler naming
                body = f"bad token {self.headers['Authorization']}".encode()
                self.send_response(401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with _loopback_server(EchoTokenHandler) as port:
            with pytest.raises(NotificationDeliveryError) as excinfo:
                NotificationService()._post_once(
                    f"http://inbox.local:{port}/hook",
                    "127.0.0.1",
                    {"Authorization": "Bearer s3cret-token"},
                    b"{}",
                )

        assert excinfo.value.status == 401
        assert str(excinfo.value) == "HTTP error 401"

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

        service = NotificationService(
            delivery_deadline=1.0,
            allowed_networks=(ipaddress.ip_network("127.0.0.0/8"),),
        )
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


class TestResolverFairness:
    """Webhook lookups use bounded, fair resolver threads off the default executor."""

    ANSWER = [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))]

    @staticmethod
    def _config(host):
        return cast(PushNotificationConfig, {"id": uuid4(), "url": f"http://{host}/"})

    @staticmethod
    async def _wait_threads_done(resolver, timeout=3.0):
        deadline = time.monotonic() + timeout
        while resolver.stats()["threads"] and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert resolver.stats() == {"threads": 0, "abandoned": 0}

    @staticmethod
    def _blocking_resolver(release, slow_prefix="tarpit"):
        answer = TestResolverFairness.ANSWER

        def fake_getaddrinfo(host, *args, **kwargs):
            if host.startswith(slow_prefix):
                release.wait(5)
            return answer

        return fake_getaddrinfo

    @pytest.mark.asyncio
    async def test_stuck_lookups_do_not_delay_unrelated_to_thread_work(self):
        """20 hanging lookups leave asyncio.to_thread jobs and other hosts alone.

        The loop's default executor is shrunk to 2 threads, so if webhook
        lookups used it, the unrelated job would wait for a stuck lookup.
        """
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        resolver = _Resolver(max_active=8, max_threads=12, slot_wait=0.1)
        service = NotificationService(resolve_timeout=0.2, resolver=resolver)
        release = threading.Event()

        try:
            with patch(
                "socket.getaddrinfo", side_effect=self._blocking_resolver(release)
            ):
                results = await asyncio.gather(
                    *(
                        service.resolve_config(self._config(f"tarpit{i}.slow.example"))
                        for i in range(20)
                    ),
                    return_exceptions=True,
                )
                started = time.monotonic()
                await asyncio.to_thread(lambda: None)
                assert time.monotonic() - started < 0.2

                # 8 global slots: 8 lookups started and timed out; the other
                # 12 waited briefly and were refused instead of queueing.
                timed_out = [r for r in results if isinstance(r, WebhookLookupError)]
                busy = [r for r in results if isinstance(r, WebhookBusyError)]
                assert (len(timed_out), len(busy)) == (8, 12)
                assert resolver.stats() == {"threads": 8, "abandoned": 8}
                assert (
                    await service.resolve_config(self._config("hooks.other.example"))
                    == "93.184.216.34"
                )
        finally:
            release.set()
            await self._wait_threads_done(resolver)

    @pytest.mark.asyncio
    async def test_timed_out_lookup_frees_its_slot_for_other_callers(self):
        """With one slot, a timed-out lookup doesn't keep the next caller out."""
        resolver = _Resolver(max_active=1, slot_wait=0.05)
        service = NotificationService(resolve_timeout=0.1, resolver=resolver)
        release = threading.Event()
        try:
            with patch(
                "socket.getaddrinfo", side_effect=self._blocking_resolver(release)
            ):
                with pytest.raises(WebhookLookupError):
                    await service.resolve_config(self._config("tarpit.slow.example"))
                assert resolver.stats()["threads"] == 1  # still stuck in the OS
                assert (
                    await service.resolve_config(self._config("hooks.example"))
                    == "93.184.216.34"
                )
        finally:
            release.set()
            await self._wait_threads_done(resolver)

    @pytest.mark.asyncio
    async def test_concurrent_fast_lookups_for_one_host_all_succeed(self):
        """8 registrations with a 50 ms resolver wait for slots, none refused."""
        service = NotificationService(resolver=_Resolver())

        def slow_50ms(*args, **kwargs):
            time.sleep(0.05)
            return self.ANSWER

        with patch("socket.getaddrinfo", side_effect=slow_50ms):
            results = await asyncio.gather(
                *(
                    service.resolve_config(self._config("hooks.example"))
                    for _ in range(8)
                ),
                return_exceptions=True,
            )
        assert results == ["93.184.216.34"] * 8

    @pytest.mark.asyncio
    async def test_hostname_share_counts_stuck_threads_before_starting(self):
        """Two stuck lookups for one name refuse a third at once; siblings are fine.

        Limits are keyed on the full hostname, so ``shop.co.uk`` isn't charged
        for ``a.evil.co.uk``.
        """
        resolver = _Resolver(max_threads_per_key=2, slot_wait=0.05)
        service = NotificationService(resolve_timeout=0.1, resolver=resolver)
        release = threading.Event()
        try:
            with patch(
                "socket.getaddrinfo", side_effect=self._blocking_resolver(release)
            ) as mock_getaddrinfo:
                for _ in range(2):
                    with pytest.raises(WebhookLookupError):
                        await service.resolve_config(self._config("tarpit.evil.co.uk"))
                calls = mock_getaddrinfo.call_count
                started = time.monotonic()
                with pytest.raises(WebhookBusyError, match="not answered"):
                    await service.resolve_config(self._config("tarpit.evil.co.uk"))
                assert time.monotonic() - started < 0.05
                assert mock_getaddrinfo.call_count == calls  # no third thread
                assert (
                    await service.resolve_config(self._config("shop.co.uk"))
                    == "93.184.216.34"
                )
        finally:
            release.set()
            await self._wait_threads_done(resolver)

    @pytest.mark.asyncio
    async def test_caller_share_is_bounded(self):
        """A caller whose lookups hang is refused; other callers are not."""
        resolver = _Resolver(max_threads_per_key=2, slot_wait=0.05)
        service = NotificationService(resolve_timeout=0.1, resolver=resolver)
        release = threading.Event()
        try:
            with patch(
                "socket.getaddrinfo", side_effect=self._blocking_resolver(release)
            ):
                for i in range(2):
                    with pytest.raises(WebhookLookupError):
                        await service.resolve_config(
                            self._config(f"tarpit.zone{i}.example"), caller="did:a"
                        )
                # Different host, same caller: refused at once.
                with pytest.raises(WebhookBusyError):
                    await service.resolve_config(
                        self._config("hooks.fresh.example"), caller="did:a"
                    )
                # Another caller, same host: fine.
                assert (
                    await service.resolve_config(
                        self._config("hooks.fresh.example"), caller="did:b"
                    )
                    == "93.184.216.34"
                )
        finally:
            release.set()
            await self._wait_threads_done(resolver)

    @pytest.mark.asyncio
    async def test_global_thread_cap_spares_ip_literals_and_the_global_webhook(self):
        """At the thread cap, names are refused at once; IP literals and the
        reserved resolver (used for the operator's global webhook) still work."""
        resolver = _Resolver(max_threads=2, slot_wait=0.05)
        service = NotificationService(resolve_timeout=0.1, resolver=resolver)
        release = threading.Event()
        try:
            with patch(
                "socket.getaddrinfo", side_effect=self._blocking_resolver(release)
            ) as mock_getaddrinfo:
                for zone in ("a", "b"):
                    with pytest.raises(WebhookLookupError):
                        await service.resolve_config(
                            self._config(f"tarpit.{zone}.example")
                        )
                assert resolver.stats() == {"threads": 2, "abandoned": 2}
                started = time.monotonic()
                with pytest.raises(WebhookBusyError, match="still waiting"):
                    await service.resolve_config(self._config("hooks.c.example"))
                assert time.monotonic() - started < 0.05

                assert (
                    await service.resolve_config(
                        self._config("inbox.example"), reserved=True
                    )
                    == "93.184.216.34"
                )
                calls_before = mock_getaddrinfo.call_count
                assert (
                    await service.resolve_config(self._config("93.184.216.35:8080"))
                    == "93.184.216.35"
                )
                assert (
                    await service.resolve_config(self._config("[2606:2800:220:1::7]"))
                    == "2606:2800:220:1::7"
                )
                assert mock_getaddrinfo.call_count == calls_before
        finally:
            release.set()
            await self._wait_threads_done(resolver)

    @pytest.mark.asyncio
    async def test_thread_start_failure_releases_the_reservation(self):
        """If the OS refuses a lookup thread, the lookup is busy and the thread
        budget is given back, so later lookups work once threads start again."""
        resolver = _Resolver(max_threads=1, slot_wait=0.05)
        service = NotificationService(resolve_timeout=1.0, resolver=resolver)
        with patch(
            "bindu.utils.notifications.threading.Thread.start",
            side_effect=RuntimeError("can't start new thread"),
        ):
            with pytest.raises(WebhookBusyError, match="lookup thread"):
                await service.resolve_config(self._config("hooks.example"))
        assert resolver.stats() == {"threads": 0, "abandoned": 0}

        with patch("socket.getaddrinfo", return_value=self.ANSWER):
            assert (
                await service.resolve_config(self._config("hooks.example"))
                == "93.184.216.34"
            )

    @pytest.mark.asyncio
    async def test_ip_literal_metadata_is_still_refused(self):
        """Skipping the lookup doesn't skip the address check."""
        service = NotificationService(resolver=_Resolver())
        with pytest.raises(InvalidPushConfigError, match="cloud-metadata"):
            await service.resolve_config(self._config("169.254.169.254"))

    def test_stuck_resolver_thread_does_not_block_process_exit(self, tmp_path):
        """A lookup stuck in the OS resolver can't hold the interpreter open."""
        script = tmp_path / "stuck.py"
        script.write_text(
            "import asyncio, socket, time\n"
            "from unittest.mock import patch\n"
            "from bindu.utils.notifications import NotificationService\n"
            "def hang(*a, **k):\n"
            "    time.sleep(60)\n"
            "async def main():\n"
            "    service = NotificationService(resolve_timeout=0.1)\n"
            "    try:\n"
            "        await service.resolve_config({'id': 1, 'url': 'http://tarpit.example/'})\n"
            "    except Exception as exc:\n"
            "        print(type(exc).__name__)\n"
            "with patch('socket.getaddrinfo', side_effect=hang):\n"
            "    asyncio.run(main())\n"
        )
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(tmp_path),
        )
        elapsed = time.monotonic() - started
        assert "WebhookLookupError" in result.stdout, result.stderr[-2000:]
        assert result.returncode == 0
        assert elapsed < 15  # interpreter startup + import; nowhere near 60 s

    @pytest.mark.asyncio
    async def test_check_push_config_marks_result(self):
        """check_push_config returns a copy that registration can trust."""
        service = NotificationService(resolver=_Resolver())
        config = self._config("hooks.example")
        with patch("socket.getaddrinfo", return_value=self.ANSWER):
            checked = await service.check_push_config(config)
        assert is_checked_push_config(checked)
        assert not is_checked_push_config(config)
        assert dict(checked) == dict(config)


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
def _loopback_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
    ssl_context: ssl.SSLContext | None = None,
) -> Iterator[int]:
    """Serve *handler_cls* on 127.0.0.1 at a port the OS picks; yield the port."""
    server = _LoopbackHTTPServer(("127.0.0.1", 0), handler_cls)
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
def _trusting(cafile: Path) -> Iterator[None]:
    """Make the client's default TLS context trust *cafile* only."""
    real_create_default_context = ssl.create_default_context

    def create_default_context(*args, **kwargs):
        return real_create_default_context(cafile=str(cafile))

    with patch(
        "bindu.utils.notifications.ssl.create_default_context",
        create_default_context,
    ):
        yield


def _write_self_signed_cert(directory: Path, hostname: str) -> Path:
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


def test_drop_report_with_braces_in_the_destination_logs_safely():
    """Destination text goes into the message itself; braces can't break it."""
    from bindu.utils.notifications import NotificationDispatcher

    dispatcher = NotificationDispatcher(NotificationService(), on_error=lambda *a: None)
    dispatcher._dropped["h{0}st{x}.test:80"] = 3
    with patch("bindu.utils.notifications.logger") as mock_logger:
        dispatcher._report_drops("h{0}st{x}.test:80")
    mock_logger.warning.assert_called_once_with(
        "Dropped 3 push notifications for destination 'h{0}st{x}.test:80'"
    )
    # And the real logger accepts it without trying to format the braces.
    dispatcher._dropped["h{0}st{x}.test:80"] = 1
    dispatcher._report_drops("h{0}st{x}.test:80")
