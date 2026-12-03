"""Push notification delivery service for agent task events."""

from __future__ import annotations

import asyncio
import http.client
import ipaddress
import json
import socket
import ssl
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import urlparse

from bindu.common.protocol.types import PushNotificationConfig
from bindu.utils.logging import get_logger

logger = get_logger("bindu.utils.notifications")

_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class InvalidPushConfigError(ValueError):
    """Raised when a push notification config is not an acceptable webhook.

    The message is meant for operator logs. It may contain resolver output or
    resolved addresses, so callers should return a generic message to clients.
    """


# Cloud metadata endpoints outside 169.254.0.0/16, listed one by one.
_CLOUD_METADATA_ADDRESSES: frozenset[_IPAddress] = frozenset(
    {
        # GCP IPv6 metadata server.
        ipaddress.ip_address("fd20:ce::254"),
        # Oracle Cloud IPv6 metadata service.
        ipaddress.ip_address("fd00:c1::a9fe:a9fe"),
        # Alibaba Cloud ECS metadata. Lives in CGNAT space (100.64.0.0/10),
        # which is neither link-local nor private.
        ipaddress.ip_address("100.100.100.200"),
        # Azure WireServer / platform endpoint (a public address).
        ipaddress.ip_address("168.63.129.16"),
    }
)

# Whole ranges that only ever hold platform services.
_CLOUD_METADATA_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    # IPv4 link-local: AWS, GCP, Azure and Oracle IMDS at 169.254.169.254,
    # ECS task metadata at 169.254.170.2, EKS Pod Identity at 169.254.170.23.
    ipaddress.ip_network("169.254.0.0/16"),
    # AWS-reserved IPv6 service range: IMDS at fd00:ec2::254, EKS Pod
    # Identity at fd00:ec2::23.
    ipaddress.ip_network("fd00:ec2::/32"),
)

# RFC 6052 well-known NAT64 prefix. On a NAT64 network, 64:ff9b::a9fe:a9fe is
# translated to 169.254.169.254, so the embedded IPv4 must be classified too.
_NAT64_WELL_KNOWN_PREFIX = ipaddress.ip_network("64:ff9b::/96")

# Header values are sent as latin-1; these characters would split the header.
_FORBIDDEN_TOKEN_CHARS = frozenset("\r\n\x00")

# Generic text for clients. Details stay in the operator log.
INVALID_PUSH_CONFIG_MESSAGE = (
    "Invalid params: push_notification_config is not an accepted webhook."
)


def _embedded_ipv4(ip: _IPAddress) -> ipaddress.IPv4Address | None:
    """Return the IPv4 address an IPv6 address will actually reach, if any.

    Handles IPv4-mapped (``::ffff:a.b.c.d``) and NAT64 well-known-prefix
    (``64:ff9b::a.b.c.d``) forms. Unwrapping explicitly keeps the result
    independent of how a given CPython patch release classifies mapped
    addresses in ``is_link_local``.
    """
    if not isinstance(ip, ipaddress.IPv6Address):
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in _NAT64_WELL_KNOWN_PREFIX:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def _is_cloud_metadata_address(ip: _IPAddress) -> bool:
    """Return True if *ip* is a cloud-provider metadata or platform endpoint.

    Covers IPv4 link-local (169.254.0.0/16), the AWS IPv6 service range, the
    explicit endpoints in ``_CLOUD_METADATA_ADDRESSES``, and the same IPv4
    addresses written in IPv4-mapped or NAT64 form.

    IPv6 link-local (fe80::/10) is *not* treated as metadata; see
    ``_select_address``. Loopback and private LAN ranges are intentionally
    allowed: the operator inbox delivers webhooks to http://127.0.0.1, and
    private networks are a legitimate single-tenant deployment target.
    """
    embedded = _embedded_ipv4(ip)
    if embedded is not None:
        ip = embedded
    if ip in _CLOUD_METADATA_ADDRESSES:
        return True
    return any(ip in network for network in _CLOUD_METADATA_NETWORKS)


def _is_ipv6_link_local(ip: _IPAddress) -> bool:
    """Return True for fe80::/10 addresses (not metadata, but not routable)."""
    return isinstance(ip, ipaddress.IPv6Address) and ip.is_link_local


def _select_address(results: list[Any]) -> str:
    """Pick the address to connect to from ``getaddrinfo`` *results*.

    Every result is classified:

    - If *any* result is a metadata address, the hostname is rejected. A record
      set like [public, metadata] must not pass on a resolver whose ordering
      differs from ours.
    - IPv6 link-local results (common for ``.local`` names next to a private
      IPv4 address) are skipped, not rejected.
    - The first remaining address is returned so the caller can pin to it.

    Raises:
        InvalidPushConfigError: If there are no results, any result is a
            metadata address, or only IPv6 link-local addresses remain.
    """
    addresses = [str(result[4][0]) for result in results]
    if not addresses:
        raise InvalidPushConfigError(
            "Push notification URL hostname resolved to no addresses."
        )

    usable: list[str] = []
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if _is_cloud_metadata_address(ip):
            raise InvalidPushConfigError(
                "Push notification URL resolves to a cloud-metadata address "
                f"({address}), which is not an allowed webhook destination."
            )
        if _is_ipv6_link_local(ip):
            continue
        usable.append(address)

    if not usable:
        raise InvalidPushConfigError(
            "Push notification URL resolves only to IPv6 link-local addresses, "
            "which are not supported webhook destinations."
        )
    return usable[0]


def _resolve_and_check_ip(hostname: str) -> str:
    """Resolve *hostname* (blocking) and return the address to pin to.

    See ``_select_address`` for the classification rules.

    Raises:
        InvalidPushConfigError: If the hostname cannot be resolved or no
            acceptable address is found.
    """
    try:
        results = socket.getaddrinfo(hostname, None)
    except OSError as exc:
        raise InvalidPushConfigError(
            f"Push notification URL hostname could not be resolved: {exc}"
        ) from exc
    return _select_address(results)


def _check_config(config: PushNotificationConfig) -> str:
    """Check the URL and token of *config* without touching the network.

    Returns:
        The URL's hostname.

    Raises:
        InvalidPushConfigError: On a non-http(s) scheme, a missing host, an
            out-of-range port, or a token that cannot be sent as a header.
    """
    url = config.get("url")
    if not isinstance(url, str):
        raise InvalidPushConfigError("Push notification URL must be a string.")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise InvalidPushConfigError(
            "Push notification URL must use http or https scheme."
        )
    if not parsed.netloc:
        raise InvalidPushConfigError(
            "Push notification URL must include a network location."
        )
    hostname = parsed.hostname
    if not hostname:
        raise InvalidPushConfigError(
            "Push notification URL must include a valid hostname."
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise InvalidPushConfigError(
            "Push notification URL port must be between 1 and 65535."
        ) from exc
    if port == 0:
        raise InvalidPushConfigError(
            "Push notification URL port must be between 1 and 65535."
        )

    token = config.get("token")
    if token is not None:
        if not isinstance(token, str) or _FORBIDDEN_TOKEN_CHARS & set(token):
            raise InvalidPushConfigError(
                "Push notification token must be a single-line string."
            )
        try:
            token.encode("latin-1")
        except UnicodeEncodeError as exc:
            raise InvalidPushConfigError(
                "Push notification token must contain only latin-1 characters."
            ) from exc
    return hostname


def _shutdown_socket(holder: list[socket.socket], fired: threading.Event) -> None:
    """Watchdog target: shut down the delivery socket to unblock its thread.

    Calls the base ``socket.socket.shutdown`` so a TLS socket is shut down at
    the file-descriptor level without tearing down its SSL object while the
    delivery thread may still be using it.
    """
    fired.set()
    try:
        socket.socket.shutdown(holder[0], socket.SHUT_RDWR)
    except OSError:
        pass


class WebhookBusyError(RuntimeError):
    """Raised when the webhook worker pool has no free slot.

    New work is refused immediately instead of queueing behind slow lookups
    or deliveries.
    """


# Generic text for clients when the pool is full.
WEBHOOK_BUSY_MESSAGE = (
    "Push notifications are busy right now; retry later or omit "
    "push_notification_config."
)


def _getaddrinfo(hostname: str) -> list[Any]:
    """Resolve *hostname*; a module-level call so tests can patch the resolver."""
    return socket.getaddrinfo(hostname, None)


class _WebhookWorkers:
    """Dedicated threads for webhook DNS lookups and deliveries.

    Keeps slow webhook work off the event loop's default executor, which the
    rest of the server uses (for example, signature checks run through
    ``asyncio.to_thread``).

    Lookups and deliveries each have a fixed number of slots, and the pool
    has exactly one thread per slot, so accepted work never queues. A slot is
    held until its thread really finishes, even if the caller stopped waiting
    (a timed-out lookup keeps running inside the OS resolver). When every slot
    of a kind is taken, new work of that kind fails at once with
    ``WebhookBusyError``.
    """

    def __init__(self, max_lookups: int = 4, max_deliveries: int = 4):
        """Create a pool with the given number of lookup and delivery slots."""
        self._limits = {"lookup": max_lookups, "delivery": max_deliveries}
        self._in_flight = {"lookup": 0, "delivery": 0}
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None

    def in_flight(self) -> int:
        """Return how many lookups and deliveries hold a slot right now."""
        with self._lock:
            return sum(self._in_flight.values())

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=sum(self._limits.values()),
                    thread_name_prefix="bindu-webhook",
                )
            return self._executor

    def _run(self, kind: str, fn: Any, *args: Any) -> asyncio.Future[Any]:
        with self._lock:
            if self._in_flight[kind] >= self._limits[kind]:
                raise WebhookBusyError(f"All webhook {kind} slots are in use.")
            self._in_flight[kind] += 1

        def release(_future: Future[Any] | None = None) -> None:
            with self._lock:
                self._in_flight[kind] -= 1

        try:
            future = self._get_executor().submit(fn, *args)
        except BaseException:
            release()
            raise
        future.add_done_callback(release)
        return asyncio.wrap_future(future)

    def lookup(self, hostname: str) -> asyncio.Future[Any]:
        """Resolve *hostname* on a lookup slot."""
        return self._run("lookup", _getaddrinfo, hostname)

    def deliver(self, fn: Any, *args: Any) -> asyncio.Future[Any]:
        """Run the blocking delivery *fn* on a delivery slot."""
        return self._run("delivery", fn, *args)


# One pool per process, shared by every NotificationService.
_DEFAULT_WORKERS = _WebhookWorkers()


class _ValidatedPushConfig(dict):
    """A sanitized push config that ``resolve_config`` has just accepted.

    Only ``NotificationService.check_push_config`` creates these; configs
    parsed from requests are plain dicts. Registration can skip its own lookup
    for this type. Every send still resolves and checks again.
    """


def is_checked_push_config(config: PushNotificationConfig) -> bool:
    """Return True if *config* came from ``check_push_config``."""
    return isinstance(config, _ValidatedPushConfig)


class NotificationDeliveryError(Exception):
    """Raised when a push notification cannot be delivered."""

    def __init__(self, status: int | None, message: str):
        """Initialize notification delivery error.

        Args:
            status: HTTP status code if available
            message: Error message
        """
        super().__init__(message)
        self.status = status


@dataclass
class NotificationService:
    """Deliver push notification events to configured HTTP endpoints.

    Each event gets one delivery attempt. Limits per delivery:

    - ``resolve_timeout``: seconds allowed for the DNS lookup.
    - ``timeout``: seconds allowed for each socket operation.
    - ``delivery_deadline``: wall-clock seconds for the whole delivery (lookup,
      connect, TLS, request and response). A watchdog shuts the socket down at
      the deadline, so a peer that trickles bytes can't hold it open.
    - ``max_error_body_bytes``: how much of a non-2xx response body is read.

    Includes lightweight in-memory delivery metrics for observability.
    """

    timeout: float = 5.0
    resolve_timeout: float = 5.0
    delivery_deadline: float = 10.0
    max_error_body_bytes: int = 4096
    workers: _WebhookWorkers = field(
        default_factory=lambda: _DEFAULT_WORKERS, repr=False
    )

    # --- Metrics ---
    total_sent: int = 0
    total_success: int = 0
    total_failures: int = 0

    async def send_event(
        self, config: PushNotificationConfig, event: dict[str, Any]
    ) -> None:
        """Send an event to the configured HTTP webhook.

        The hostname is resolved and checked on every send, and the connection
        is pinned to the checked IP so a second lookup can't change the target.
        The whole delivery is bounded by ``delivery_deadline``.
        """
        deadline = time.monotonic() + self.delivery_deadline
        try:
            async with asyncio.timeout(self.delivery_deadline):
                resolved_ip = await self.resolve_config(config)

                # default=str so values that aren't natively JSON-serializable
                # (most commonly uuid.UUID on artifact.artifact_id, also
                # datetime, Path, etc.) coerce to their string form instead of
                # raising TypeError mid-serialization. Lifecycle events are
                # all-primitive and unaffected; artifact events embed a raw
                # Artifact TypedDict with a UUID inside, which without this
                # would silently drop on the floor at the _notify_artifact
                # exception boundary.
                payload = json.dumps(event, separators=(",", ":"), default=str).encode(
                    "utf-8"
                )
                headers = self._build_headers(config)

                await self._deliver(
                    config["url"], resolved_ip, headers, payload, event, deadline
                )
        except TimeoutError as exc:
            self.total_failures += 1
            raise NotificationDeliveryError(
                None,
                f"Push notification delivery deadline of {self.delivery_deadline}s exceeded",
            ) from exc

    def validate_config(self, config: PushNotificationConfig) -> str:
        """Validate *config* and resolve its hostname (blocking).

        Prefer ``resolve_config`` from async code: it resolves off the event
        loop with a timeout.

        Returns:
            The resolved IP address to connect to.

        Raises:
            InvalidPushConfigError: If the config is not an accepted webhook.
        """
        hostname = _check_config(config)
        return _resolve_and_check_ip(hostname)

    async def resolve_config(self, config: PushNotificationConfig) -> str:
        """Validate *config* and resolve its hostname off the event loop.

        Applies the same rules as ``validate_config``, but the lookup runs on
        the dedicated webhook pool and is bounded by ``resolve_timeout``.

        Returns:
            The resolved IP address to connect to.

        Raises:
            InvalidPushConfigError: If the config is not an accepted webhook,
                or the lookup fails or times out.
            WebhookBusyError: If every lookup slot is in use.
        """
        hostname = _check_config(config)
        try:
            results = await asyncio.wait_for(
                self.workers.lookup(hostname), self.resolve_timeout
            )
        except TimeoutError as exc:
            raise InvalidPushConfigError(
                f"Push notification URL hostname lookup exceeded "
                f"{self.resolve_timeout}s."
            ) from exc
        except OSError as exc:
            raise InvalidPushConfigError(
                f"Push notification URL hostname could not be resolved: {exc}"
            ) from exc
        return _select_address(results)

    async def check_push_config(
        self, config: PushNotificationConfig
    ) -> PushNotificationConfig:
        """Resolve and check *config*; return it marked as already checked.

        Registration accepts the returned object without a second lookup. The
        resolved address isn't kept: every send resolves and checks again.

        Raises:
            InvalidPushConfigError: If the config is not an accepted webhook.
            WebhookBusyError: If every lookup slot is in use.
        """
        await self.resolve_config(config)
        return cast(PushNotificationConfig, _ValidatedPushConfig(config))

    async def _deliver(
        self,
        url: str,
        resolved_ip: str,
        headers: dict[str, str],
        payload: bytes,
        event: dict[str, Any],
        deadline: float,
    ) -> None:
        """Make the single delivery attempt on the webhook pool."""
        # --- Metrics: count total attempts to send ---
        self.total_sent += 1

        try:
            try:
                status = await self.workers.deliver(
                    self._post_once, url, resolved_ip, headers, payload, deadline
                )
            except WebhookBusyError as exc:
                raise NotificationDeliveryError(
                    None, "All webhook delivery slots are in use"
                ) from exc
            logger.debug(
                "Delivered push notification",
                event_id=event.get("event_id"),
                task_id=event.get("task_id"),
                status=status,
            )
            self.total_success += 1
        except NotificationDeliveryError as exc:
            logger.warning(
                "Failed to deliver push notification",
                event_id=event.get("event_id"),
                task_id=event.get("task_id"),
                status=exc.status,
                message=str(exc),
            )
            self.total_failures += 1
            raise

    def _post_once(
        self,
        url: str,
        resolved_ip: str,
        headers: dict[str, str],
        payload: bytes,
        deadline: float | None = None,
    ) -> int:
        """POST *payload* to *url*, connecting directly to *resolved_ip*.

        Connecting to the already-checked IP means no second DNS lookup can
        send the request somewhere else. For HTTPS, TLS is negotiated with the
        URL's hostname as SNI, so certificate validation still uses the name
        rather than the IP. Redirects are never followed.

        *deadline* is a ``time.monotonic()`` value; when it passes, a watchdog
        shuts the socket down and the call fails. Defaults to
        ``delivery_deadline`` from now.
        """
        if deadline is None:
            deadline = time.monotonic() + self.delivery_deadline
        parsed = urlparse(url)
        hostname = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        # Set the Host header explicitly so virtual-host routing works even
        # though we connect to a raw IP. IPv6 literals need brackets.
        host_name = f"[{hostname}]" if ":" in hostname else hostname
        host_header = f"{host_name}:{port}" if parsed.port else host_name

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NotificationDeliveryError(None, "Delivery deadline exceeded")

        fired = threading.Event()
        holder: list[socket.socket] = []
        conn: http.client.HTTPConnection | None = None
        watchdog: threading.Timer | None = None
        try:
            raw_sock = socket.create_connection(
                (resolved_ip, port), timeout=min(self.timeout, remaining)
            )
            raw_sock.settimeout(self.timeout)
            holder.append(raw_sock)
            watchdog = threading.Timer(
                max(deadline - time.monotonic(), 0.0),
                _shutdown_socket,
                args=(holder, fired),
            )
            watchdog.daemon = True
            watchdog.start()

            if parsed.scheme == "https":
                ctx = ssl.create_default_context()
                tls_sock = ctx.wrap_socket(
                    raw_sock, server_hostname=hostname, do_handshake_on_connect=False
                )
                # wrap_socket takes over the file descriptor; point the
                # watchdog at the TLS socket before the handshake can block.
                holder[0] = tls_sock
                tls_sock.do_handshake()
                conn = http.client.HTTPSConnection(
                    resolved_ip, port, timeout=self.timeout, context=ctx
                )
                conn.sock = tls_sock
            else:
                conn = http.client.HTTPConnection(
                    resolved_ip, port, timeout=self.timeout
                )
                conn.sock = raw_sock

            request_headers = dict(headers)
            request_headers["Host"] = host_header

            conn.request("POST", path, body=payload, headers=request_headers)
            response = conn.getresponse()
            status = response.status
            if 200 <= status < 300:
                return status

            body = b""
            try:
                body = response.read(self.max_error_body_bytes) or b""
            except (OSError, http.client.HTTPException):
                body = b""
            message = body.decode("utf-8", errors="ignore").strip()
            raise NotificationDeliveryError(status, message or f"HTTP error {status}")
        except NotificationDeliveryError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            if fired.is_set():
                raise NotificationDeliveryError(
                    None, "Delivery deadline exceeded"
                ) from exc
            raise NotificationDeliveryError(None, f"Connection error: {exc}") from exc
        finally:
            if watchdog is not None:
                watchdog.cancel()
            if conn is not None:
                conn.close()
            elif holder:
                holder[0].close()

    def _build_headers(self, config: PushNotificationConfig) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        token = config.get("token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def get_metrics(self) -> dict[str, int]:
        """Return delivery metrics for observability."""
        return {
            "total_sent": self.total_sent,
            "total_success": self.total_success,
            "total_failures": self.total_failures,
        }
