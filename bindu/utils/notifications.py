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
from dataclasses import dataclass, field
from collections import Counter, deque
from collections.abc import Callable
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


class WebhookLookupError(InvalidPushConfigError):
    """A webhook hostname lookup failed or timed out (may be temporary)."""


def _getaddrinfo(hostname: str) -> list[Any]:
    """Resolve *hostname*; a module-level call so tests can patch the resolver."""
    return socket.getaddrinfo(hostname, None)


def _run_in_daemon_thread(
    fn: Callable[..., Any],
    *args: Any,
    on_finish: Callable[[], None] | None = None,
) -> asyncio.Future[Any]:
    """Run blocking *fn* on a new daemon thread; return an awaitable result.

    Webhook work doesn't use the event loop's default executor, so it can't
    delay other ``asyncio.to_thread`` callers. The threads are daemons, so one
    stuck in the OS resolver can't hold up interpreter exit. *on_finish* runs
    in the thread when *fn* returns, even if the caller stopped waiting.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()

    def settle(result: Any, error: BaseException | None) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def runner() -> None:
        result: Any = None
        error: BaseException | None = None
        try:
            result = fn(*args)
        except BaseException as exc:  # noqa: BLE001 - handed to the awaiting caller
            error = exc
        finally:
            if on_finish is not None:
                on_finish()
        try:
            loop.call_soon_threadsafe(settle, result, error)
        except RuntimeError:
            pass  # the loop is already closed; nobody is waiting

    threading.Thread(target=runner, name="bindu-webhook", daemon=True).start()
    return future


def _literal_results(hostname: str) -> list[Any] | None:
    """Return getaddrinfo-shaped results for an IP literal, else None."""
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        return None
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (hostname, 0))]


def _domain_key(hostname: str) -> str:
    """Group a hostname with its siblings: the last two labels.

    ``a.slow.example`` and ``b.slow.example`` share ``slow.example``, so random
    subdomains of one slow zone count against one share.
    """
    labels = hostname.lower().rstrip(".").split(".")
    return "domain:" + ".".join(labels[-2:])


class _LookupState:
    __slots__ = ("keys", "finished", "abandoned")

    def __init__(self, keys: list[str]):
        self.keys = keys
        self.finished = False
        self.abandoned = False


class _Resolver:
    """Hostname lookups with bounded, fair use of resolver threads.

    - IP literals never use a thread.
    - At most ``max_active`` lookups run at once, and at most
      ``max_active_per_key`` per key (a key is the destination domain, plus
      the caller when known). A lookup waits up to ``slot_wait`` seconds for
      a slot, then fails with ``WebhookBusyError``.
    - A caller whose lookup times out gets its slot back immediately. The
      OS resolver can't be interrupted, so its thread keeps running; that
      thread is "abandoned". A key with ``max_abandoned_per_key`` abandoned
      threads fails new lookups at once, so one slow domain or caller can't
      collect more. At most ``max_threads`` resolver threads exist in total;
      when that cap is reached, new lookups fail at once until a stuck
      thread returns.
    """

    def __init__(
        self,
        *,
        max_active: int = 16,
        max_active_per_key: int = 4,
        max_abandoned_per_key: int = 2,
        max_threads: int = 48,
        slot_wait: float = 2.0,
    ):
        """Create a resolver with the given limits."""
        self._max_active_per_key = max_active_per_key
        self._max_abandoned_per_key = max_abandoned_per_key
        self._max_threads = max_threads
        self._slot_wait = slot_wait
        self._active = asyncio.Semaphore(max_active)
        self._key_sems: dict[str, asyncio.Semaphore] = {}
        self._key_users: Counter[str] = Counter()
        self._lock = threading.Lock()
        self._threads = 0
        self._abandoned: Counter[str] = Counter()

    def stats(self) -> dict[str, int]:
        """Return the running and abandoned resolver thread counts."""
        with self._lock:
            return {
                "threads": self._threads,
                "abandoned": sum(self._abandoned.values()),
            }

    def _refuse_if_saturated(self, keys: list[str]) -> None:
        # Caller holds self._lock.
        for key in keys:
            if self._abandoned[key] >= self._max_abandoned_per_key:
                raise WebhookBusyError(
                    "Earlier lookups for this destination have not answered."
                )

    async def _acquire(self, sem: asyncio.Semaphore) -> None:
        try:
            await asyncio.wait_for(sem.acquire(), self._slot_wait)
        except TimeoutError as exc:
            raise WebhookBusyError("No webhook lookup slot became free.") from exc

    def _finish(self, state: _LookupState) -> None:
        with self._lock:
            self._threads -= 1
            state.finished = True
            if state.abandoned:
                for key in state.keys:
                    self._abandoned[key] -= 1
                    if self._abandoned[key] <= 0:
                        del self._abandoned[key]

    async def resolve(
        self, hostname: str, keys: list[str], timeout: float
    ) -> list[Any]:
        """Resolve *hostname*, charging the lookup to *keys*.

        Raises:
            TimeoutError: If the lookup takes longer than *timeout*.
            OSError: If the resolver fails.
            WebhookBusyError: If no slot is available.
        """
        literal = _literal_results(hostname)
        if literal is not None:
            return literal

        with self._lock:
            self._refuse_if_saturated(keys)

        acquired: list[asyncio.Semaphore] = []
        users: list[str] = []
        try:
            for key in keys:
                self._key_users[key] += 1
                users.append(key)
                sem = self._key_sems.get(key)
                if sem is None:
                    sem = self._key_sems[key] = asyncio.Semaphore(
                        self._max_active_per_key
                    )
                await self._acquire(sem)
                acquired.append(sem)
            await self._acquire(self._active)
            acquired.append(self._active)

            state = _LookupState(keys)
            with self._lock:
                self._refuse_if_saturated(keys)
                if self._threads >= self._max_threads:
                    raise WebhookBusyError(
                        "Too many webhook lookups are still waiting on the resolver."
                    )
                self._threads += 1
            future = _run_in_daemon_thread(
                _getaddrinfo, hostname, on_finish=lambda: self._finish(state)
            )
            try:
                return await asyncio.wait_for(future, timeout)
            except TimeoutError:
                with self._lock:
                    if not state.finished:
                        state.abandoned = True
                        for key in keys:
                            self._abandoned[key] += 1
                raise
        finally:
            for sem in acquired:
                sem.release()
            for key in users:
                self._key_users[key] -= 1
                if self._key_users[key] <= 0:
                    del self._key_users[key]
                    self._key_sems.pop(key, None)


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

    ``send_event`` makes one delivery attempt; queueing, fairness and retries
    live in ``NotificationDispatcher``. Limits per attempt:

    - ``resolve_timeout``: seconds allowed for the DNS lookup (see
      ``_Resolver`` for how lookup threads are shared).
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
    resolver: _Resolver = field(default_factory=_Resolver, repr=False)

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

    async def resolve_config(
        self, config: PushNotificationConfig, caller: str | None = None
    ) -> str:
        """Validate *config* and resolve its hostname off the event loop.

        Applies the same rules as ``validate_config``. The lookup runs on the
        resolver's own threads, is bounded by ``resolve_timeout``, and is
        charged to the destination domain and, when given, to *caller*.

        Returns:
            The resolved IP address to connect to.

        Raises:
            InvalidPushConfigError: If the config is not an accepted webhook.
            WebhookLookupError: If the lookup fails or times out.
            WebhookBusyError: If no lookup slot is available.
        """
        hostname = _check_config(config)
        keys = [_domain_key(hostname)]
        if caller:
            keys.append(f"caller:{caller}")
        try:
            results = await self.resolver.resolve(hostname, keys, self.resolve_timeout)
        except TimeoutError as exc:
            raise WebhookLookupError(
                f"Push notification URL hostname lookup exceeded "
                f"{self.resolve_timeout}s."
            ) from exc
        except OSError as exc:
            raise WebhookLookupError(
                f"Push notification URL hostname could not be resolved: {exc}"
            ) from exc
        return _select_address(results)

    async def check_push_config(
        self, config: PushNotificationConfig, caller: str | None = None
    ) -> PushNotificationConfig:
        """Resolve and check *config*; return it marked as already checked.

        Registration accepts the returned object without a second lookup. The
        resolved address isn't kept: every send resolves and checks again.

        Raises:
            InvalidPushConfigError: If the config is not an accepted webhook.
            WebhookBusyError: If no lookup slot is available.
        """
        await self.resolve_config(config, caller)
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
        """Make one delivery attempt on its own daemon thread."""
        # --- Metrics: count total attempts to send ---
        self.total_sent += 1

        try:
            status = await _run_in_daemon_thread(
                self._post_once, url, resolved_ip, headers, payload, deadline
            )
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


@dataclass
class _QueuedEvent:
    config: PushNotificationConfig
    event: dict[str, Any]
    final: bool
    reserved: bool
    host: str
    context: dict[str, Any]


def _is_retryable(exc: BaseException) -> bool:
    """Return True for failures worth one more try (not 4xx, not a refused URL)."""
    if isinstance(exc, (WebhookBusyError, WebhookLookupError)):
        return True
    if isinstance(exc, NotificationDeliveryError):
        return exc.status is None or exc.status >= 500 or exc.status == 429
    return False


class NotificationDispatcher:
    """Deliver push events in the background, in order per task.

    ``enqueue`` never waits on the network: it adds the event to its task's
    queue and returns. One consumer per task delivers that task's events in
    order. Limits:

    - Delivery slots: ``shared_slots`` for task webhooks, at most
      ``per_host_slots`` of them per destination host, and ``reserved_slots``
      kept for the operator's global webhook. An event waits in its queue for
      a slot; it isn't dropped for lack of one.
    - Queues: at most ``max_pending_per_host`` queued intermediate events per
      host and ``max_pending_total`` events overall. An intermediate event
      over either cap is dropped; drops are reported as one warning line per
      host. A final event (terminal status, complete artifact) is only
      refused at the overall cap.
    - Retries: a final event that fails for a temporary reason is retried up
      to ``final_retries`` times after ``retry_delays``; intermediate events
      get one attempt.
    - ``aclose`` waits for queued events up to a timeout, then cancels the
      rest. Delivery threads are daemons, so nothing blocks exit.
    """

    def __init__(
        self,
        service: NotificationService,
        on_error: Callable[[dict[str, Any], BaseException], None],
        *,
        shared_slots: int = 16,
        per_host_slots: int = 2,
        reserved_slots: int = 2,
        max_pending_per_host: int = 256,
        max_pending_total: int = 4096,
        final_retries: int = 2,
        retry_delays: tuple[float, ...] = (0.5, 2.0),
        drop_report_delay: float = 5.0,
    ):
        """Create a dispatcher that sends through *service*."""
        self._service = service
        self._on_error = on_error
        self._shared = asyncio.Semaphore(shared_slots)
        self._reserved = asyncio.Semaphore(reserved_slots)
        self._per_host_slots = per_host_slots
        self._max_pending_per_host = max_pending_per_host
        self._max_pending_total = max_pending_total
        self._final_retries = final_retries
        self._retry_delays = retry_delays or (0.0,)
        self._drop_report_delay = drop_report_delay
        self._queues: dict[Any, deque[_QueuedEvent]] = {}
        self._consumers: dict[Any, asyncio.Task[None]] = {}
        self._host_sems: dict[str, asyncio.Semaphore] = {}
        self._host_users: Counter[str] = Counter()
        self._pending_by_host: Counter[str] = Counter()
        self._pending_total = 0
        self._dropped: Counter[str] = Counter()
        self._drop_timers: dict[str, asyncio.TimerHandle] = {}
        self._closed = False

    def pending(self) -> int:
        """Return how many events are queued or being delivered."""
        return self._pending_total

    def enqueue(
        self,
        key: Any,
        config: PushNotificationConfig,
        event: dict[str, Any],
        *,
        final: bool,
        reserved: bool = False,
        context: dict[str, Any] | None = None,
    ) -> bool:
        """Queue *event* for delivery after earlier events with the same *key*.

        Returns:
            True if queued, False if dropped.
        """
        host = (urlparse(config["url"]).hostname or "").lower()
        if self._closed:
            self._record_drop(host)
            return False
        if not final and self._pending_by_host[host] >= self._max_pending_per_host:
            self._record_drop(host)
            return False
        if self._pending_total >= self._max_pending_total:
            if final:
                logger.error(
                    "Push notification queue is full; final event not queued",
                    host=host,
                )
            else:
                self._record_drop(host)
            return False

        item = _QueuedEvent(config, event, final, reserved, host, context or {})
        self._queues.setdefault(key, deque()).append(item)
        self._pending_by_host[host] += 1
        self._pending_total += 1
        consumer = self._consumers.get(key)
        if consumer is None or consumer.done():
            self._consumers[key] = asyncio.get_running_loop().create_task(
                self._consume(key), name=f"push-dispatch-{key}"
            )
        return True

    async def aclose(self, timeout: float = 5.0) -> int:
        """Stop accepting events, deliver what is queued within *timeout*.

        Returns:
            The number of events that were not delivered.
        """
        self._closed = True
        consumers = [task for task in self._consumers.values() if not task.done()]
        if consumers:
            _, still_running = await asyncio.wait(consumers, timeout=timeout)
            for task in still_running:
                task.cancel()
            await asyncio.gather(*still_running, return_exceptions=True)
        undelivered = sum(len(queue) for queue in self._queues.values())
        self._queues.clear()
        self._consumers.clear()
        self._pending_by_host.clear()
        self._pending_total = 0
        for host in list(self._drop_timers):
            self._drop_timers.pop(host).cancel()
            self._report_drops(host)
        if undelivered:
            logger.warning(
                "Push notifications not delivered before shutdown",
                count=undelivered,
            )
        return undelivered

    def _record_drop(self, host: str) -> None:
        self._dropped[host] += 1
        if host in self._drop_timers:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._report_drops(host)
            return
        self._drop_timers[host] = loop.call_later(
            self._drop_report_delay, self._report_drops, host
        )

    def _report_drops(self, host: str) -> None:
        self._drop_timers.pop(host, None)
        count = self._dropped.pop(host, 0)
        if count:
            logger.warning(
                "Dropped push notifications because the destination queue is full",
                host=host,
                count=count,
            )

    async def _consume(self, key: Any) -> None:
        queue = self._queues[key]
        try:
            while queue:
                item = queue[0]
                try:
                    await self._deliver_with_retries(item)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - reported, then next event
                    self._on_error(item.context, exc)
                queue.popleft()
                self._pending_by_host[item.host] -= 1
                if self._pending_by_host[item.host] <= 0:
                    del self._pending_by_host[item.host]
                self._pending_total -= 1
        finally:
            if self._queues.get(key) is queue and not queue:
                del self._queues[key]
            if self._consumers.get(key) is asyncio.current_task():
                del self._consumers[key]

    async def _deliver_with_retries(self, item: _QueuedEvent) -> None:
        attempts = 1 + (self._final_retries if item.final else 0)
        for attempt in range(attempts):
            try:
                await self._deliver_once(item)
                return
            except Exception as exc:
                if attempt + 1 >= attempts or not _is_retryable(exc):
                    raise
                delay = self._retry_delays[min(attempt, len(self._retry_delays) - 1)]
                await asyncio.sleep(delay)

    async def _deliver_once(self, item: _QueuedEvent) -> None:
        if item.reserved:
            async with self._reserved:
                await self._service.send_event(item.config, item.event)
            return

        sem = self._host_sems.get(item.host)
        if sem is None:
            sem = self._host_sems[item.host] = asyncio.Semaphore(self._per_host_slots)
        self._host_users[item.host] += 1
        try:
            # Wait for the host's slot first, so events for a slow host queue
            # without holding any of the shared slots.
            async with sem:
                async with self._shared:
                    await self._service.send_event(item.config, item.event)
        finally:
            self._host_users[item.host] -= 1
            if self._host_users[item.host] <= 0:
                del self._host_users[item.host]
                self._host_sems.pop(item.host, None)
