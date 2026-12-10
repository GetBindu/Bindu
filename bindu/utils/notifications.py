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
from bindu.settings import app_settings
from bindu.utils.logging import get_logger

logger = get_logger("bindu.utils.notifications")

_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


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

# IPv6 forms that carry an IPv4 address in their last 32 bits. On a network
# that translates them, 64:ff9b::a9fe:a9fe reaches 169.254.169.254, so the
# embedded IPv4 must be classified too.
_IPV4_IN_LOW_32_BITS = (
    ipaddress.ip_network("64:ff9b::/96"),  # NAT64 well-known prefix (RFC 6052)
    ipaddress.ip_network("64:ff9b:1::/48"),  # NAT64 local-use prefix, /96 form
    ipaddress.ip_network("::/96"),  # IPv4-compatible (deprecated)
)

# Header values are sent as latin-1; these characters would split the header.
_FORBIDDEN_TOKEN_CHARS = frozenset("\r\n\x00")

# Generic text for clients. Details stay in the operator log.
INVALID_PUSH_CONFIG_MESSAGE = (
    "Invalid params: push_notification_config is not an accepted webhook."
)


def _embedded_ipv4(ip: _IPAddress) -> ipaddress.IPv4Address | None:
    """Return the IPv4 address an IPv6 address will actually reach, if any.

    Handles IPv4-mapped (``::ffff:a.b.c.d``), 6to4 (``2002:AABB:CCDD::``),
    IPv4-compatible (``::a.b.c.d``) and NAT64 forms (``64:ff9b::a.b.c.d``
    and ``64:ff9b:1::a.b.c.d``). Unwrapping explicitly keeps the result
    independent of how a given CPython patch release classifies mapped
    addresses in ``is_link_local``.
    """
    if not isinstance(ip, ipaddress.IPv6Address):
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if any(ip in network for network in _IPV4_IN_LOW_32_BITS):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def _is_cloud_metadata_address(ip: _IPAddress) -> bool:
    """Return True if *ip* is a cloud-provider metadata or platform endpoint.

    Covers IPv4 link-local (169.254.0.0/16), the AWS IPv6 service range, the
    explicit endpoints in ``_CLOUD_METADATA_ADDRESSES``, and the same IPv4
    addresses written in IPv4-mapped or NAT64 form.

    IPv6 link-local (fe80::/10) is *not* treated as metadata; see
    ``_select_address``. Metadata addresses are refused for every webhook,
    the operator's own included. Loopback and private ranges are a separate
    rule (``_is_internal_address``) that applies to client-supplied webhooks.
    """
    embedded = _embedded_ipv4(ip)
    if embedded is not None:
        ip = embedded
    if ip in _CLOUD_METADATA_ADDRESSES:
        return True
    return any(ip in network for network in _CLOUD_METADATA_NETWORKS)


def _is_internal_address(ip: _IPAddress) -> bool:
    """Return True if *ip* is not a public unicast address.

    Loopback, private (RFC 1918, IPv6 ULA), CGNAT, unspecified, reserved,
    documentation and multicast addresses all count, including when written
    in an IPv4-mapped, 6to4 or NAT64 form.
    """
    embedded = _embedded_ipv4(ip)
    if embedded is not None:
        ip = embedded
    return ip.is_multicast or not ip.is_global


def _in_networks(ip: _IPAddress, networks: tuple[_IPNetwork, ...]) -> bool:
    """Return True if *ip*, or the IPv4 address it embeds, is in *networks*."""
    candidates = [ip]
    embedded = _embedded_ipv4(ip)
    if embedded is not None:
        candidates.append(embedded)
    return any(
        candidate.version == network.version and candidate in network
        for candidate in candidates
        for network in networks
    )


def _configured_networks() -> tuple[_IPNetwork, ...]:
    """Networks client-supplied webhooks may reach, from the operator's settings."""
    return tuple(
        ipaddress.ip_network(network)
        for network in app_settings.notifications.allowed_webhook_networks
    )


def _is_ipv6_link_local(ip: _IPAddress) -> bool:
    """Return True for fe80::/10 addresses (not metadata, but not routable)."""
    return isinstance(ip, ipaddress.IPv6Address) and ip.is_link_local


def _select_address(
    results: list[Any],
    *,
    trusted: bool = False,
    allowed_networks: tuple[_IPNetwork, ...] = (),
) -> str:
    """Pick the address to connect to from ``getaddrinfo`` *results*.

    Every result is classified:

    - If *any* result is a metadata address, the hostname is rejected. A record
      set like [public, metadata] must not pass on a resolver whose ordering
      differs from ours.
    - IPv6 link-local results (common for ``.local`` names next to a private
      IPv4 address) are skipped, not rejected.
    - Unless *trusted* (the operator's own global webhook), if *any* result is
      an internal address (loopback, private, CGNAT and other non-global
      ranges) outside *allowed_networks*, the hostname is rejected.
    - The first remaining address is returned so the caller can pin to it.

    Raises:
        InvalidPushConfigError: If there are no results, any result is a
            metadata address or a refused internal address, or only IPv6
            link-local addresses remain.
    """
    addresses = [str(result[4][0]) for result in results]
    if not addresses:
        raise InvalidPushConfigError(
            "Push notification URL hostname resolved to no addresses."
        )

    parsed = [(address, ipaddress.ip_address(address)) for address in addresses]
    # Metadata first, over every record, so its refusal never depends on
    # record order.
    for address, ip in parsed:
        if _is_cloud_metadata_address(ip):
            raise InvalidPushConfigError(
                "Push notification URL resolves to a cloud-metadata address "
                f"({address}), which is not an allowed webhook destination."
            )

    usable: list[str] = []
    for address, ip in parsed:
        if _is_ipv6_link_local(ip):
            continue
        if (
            not trusted
            and _is_internal_address(ip)
            and not _in_networks(ip, allowed_networks)
        ):
            raise InvalidPushConfigError(
                f"Push notification URL resolves to an internal address "
                f"({address}). Client-supplied webhooks may only reach public "
                "addresses unless the operator allows the network in "
                "NOTIFICATIONS__ALLOWED_WEBHOOK_NETWORKS."
            )
        usable.append(address)

    if not usable:
        raise InvalidPushConfigError(
            "Push notification URL resolves only to IPv6 link-local addresses, "
            "which are not supported webhook destinations."
        )
    return usable[0]


def _resolve_and_check_ip(
    hostname: str, allowed_networks: tuple[_IPNetwork, ...] = ()
) -> str:
    """Resolve *hostname* (blocking) and return the address to pin to.

    Applies the rules for a client-supplied webhook; see ``_select_address``.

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
    return _select_address(results, allowed_networks=allowed_networks)


def _check_config(config: PushNotificationConfig) -> str:
    """Check the URL and token of *config* without touching the network.

    Returns:
        The URL's hostname.

    Raises:
        InvalidPushConfigError: On a non-http(s) scheme, a missing host, an
            out-of-range port, a path or query that isn't percent-encoded
            ASCII, or a token that cannot be sent as a header.
    """
    url = config.get("url")
    if not isinstance(url, str):
        raise InvalidPushConfigError("Push notification URL must be a string.")
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
    except ValueError as exc:
        # e.g. "http://[::1/x" or a host that fails NFKC normalisation
        raise InvalidPushConfigError(
            "Push notification URL could not be parsed."
        ) from exc
    if parsed.scheme not in {"http", "https"}:
        raise InvalidPushConfigError(
            "Push notification URL must use http or https scheme."
        )
    if not parsed.netloc:
        raise InvalidPushConfigError(
            "Push notification URL must include a network location."
        )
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
    # The request line is sent as ASCII: raw non-ASCII, spaces or control
    # characters would fail at every send. Percent-encode them instead.
    if any(not 0x20 < ord(ch) < 0x7F for ch in parsed.path + parsed.query):
        raise InvalidPushConfigError(
            "Push notification URL path and query must be percent-encoded ASCII."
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


def _host_key(hostname: str) -> str:
    """Key lookups by the full hostname (case-insensitive, no trailing dot)."""
    return "host:" + hostname.lower().rstrip(".")


class _LookupState:
    __slots__ = ("keys", "finished", "abandoned")

    def __init__(self, keys: list[str]):
        self.keys = keys
        self.finished = False
        self.abandoned = False


class _Resolver:
    """Hostname lookups with bounded use of resolver threads.

    - IP literals never use a thread.
    - Each lookup is charged to its keys: the full hostname, plus the caller
      when known. A key may hold at most ``max_threads_per_key`` resolver
      threads, counting threads whose caller already timed out (the OS
      resolver can't be interrupted, so they keep running). A lookup waits
      up to ``slot_wait`` seconds for its key and for one of the
      ``max_active`` global slots; a key whose threads are all stuck is
      refused at once with ``WebhookBusyError``.
    - A caller whose lookup times out gets its slots back immediately.
    - At most ``max_threads`` resolver threads exist in total. When that cap
      is reached, every new name lookup on this resolver is refused at once
      until a stuck thread returns. IP literals are unaffected.
    """

    def __init__(
        self,
        *,
        max_active: int = 16,
        max_threads_per_key: int = 2,
        max_threads: int = 64,
        slot_wait: float = 2.0,
    ):
        """Create a resolver with the given limits."""
        self._max_threads_per_key = max_threads_per_key
        self._max_threads = max_threads
        self._slot_wait = slot_wait
        self._active = asyncio.Semaphore(max_active)
        self._key_sems: dict[str, asyncio.Semaphore] = {}
        self._key_users: Counter[str] = Counter()
        self._lock = threading.Lock()
        self._threads = 0
        self._threads_by_key: Counter[str] = Counter()
        self._abandoned_by_key: Counter[str] = Counter()

    def stats(self) -> dict[str, int]:
        """Return the running and abandoned resolver thread counts."""
        with self._lock:
            return {
                "threads": self._threads,
                "abandoned": sum(self._abandoned_by_key.values()),
            }

    async def _acquire(self, sem: asyncio.Semaphore) -> None:
        try:
            await asyncio.wait_for(sem.acquire(), self._slot_wait)
        except TimeoutError as exc:
            raise WebhookBusyError("No webhook lookup slot became free.") from exc

    def _finish(self, state: _LookupState) -> None:
        with self._lock:
            self._threads -= 1
            state.finished = True
            for key in state.keys:
                self._threads_by_key[key] -= 1
                if self._threads_by_key[key] <= 0:
                    del self._threads_by_key[key]
                if state.abandoned:
                    self._abandoned_by_key[key] -= 1
                    if self._abandoned_by_key[key] <= 0:
                        del self._abandoned_by_key[key]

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
            if any(
                self._abandoned_by_key[k] >= self._max_threads_per_key for k in keys
            ):
                raise WebhookBusyError(
                    "Earlier lookups for this destination have not answered."
                )

        acquired: list[asyncio.Semaphore] = []
        users: list[str] = []
        try:
            for key in keys:
                self._key_users[key] += 1
                users.append(key)
                sem = self._key_sems.get(key)
                if sem is None:
                    sem = self._key_sems[key] = asyncio.Semaphore(
                        self._max_threads_per_key
                    )
                await self._acquire(sem)
                acquired.append(sem)
            await self._acquire(self._active)
            acquired.append(self._active)

            state = _LookupState(keys)
            with self._lock:
                # Checked before starting: stuck threads still count.
                if any(
                    self._threads_by_key[k] >= self._max_threads_per_key for k in keys
                ):
                    raise WebhookBusyError(
                        "Earlier lookups for this destination have not answered."
                    )
                if self._threads >= self._max_threads:
                    raise WebhookBusyError(
                        "Too many webhook lookups are still waiting on the resolver."
                    )
                self._threads += 1
                for key in keys:
                    self._threads_by_key[key] += 1
            try:
                future = _run_in_daemon_thread(
                    _getaddrinfo, hostname, on_finish=lambda: self._finish(state)
                )
            except RuntimeError as exc:
                # The OS refused a new thread: nothing will call _finish.
                self._finish(state)
                raise WebhookBusyError(
                    "Could not start a webhook lookup thread."
                ) from exc
            try:
                return await asyncio.wait_for(future, timeout)
            except TimeoutError:
                with self._lock:
                    if not state.finished:
                        state.abandoned = True
                        for key in keys:
                            self._abandoned_by_key[key] += 1
                raise
        finally:
            for sem in acquired:
                sem.release()
            for key in users:
                self._key_users[key] -= 1
                if self._key_users[key] <= 0:
                    del self._key_users[key]
                    self._key_sems.pop(key, None)


def encode_event(event: dict[str, Any]) -> bytes:
    """Serialize a push event body.

    default=str so values that aren't natively JSON-serializable (most
    commonly uuid.UUID on artifact.artifact_id, also datetime, Path, etc.)
    coerce to their string form instead of raising TypeError.
    """
    return json.dumps(event, separators=(",", ":"), default=str).encode("utf-8")


def _destination_label(config: PushNotificationConfig) -> str:
    """Return ``host:port`` for a checked config (no network)."""
    hostname = _check_config(config)
    parsed = urlparse(config["url"])
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{hostname.lower().rstrip('.')}:{port}"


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
    - ``delivery_deadline``: wall-clock seconds for one ``send_event`` call:
      connect, TLS, request and response, plus the lookup when the caller
      didn't pass a resolved IP. The dispatcher resolves first (bounded by
      ``resolve_timeout``), then sends, so a queued attempt can take up to
      ``resolve_timeout + delivery_deadline`` plus its wait for a delivery
      slot. A watchdog shuts the socket down at the deadline, so a peer that
      trickles bytes can't hold it open.

    Includes lightweight in-memory delivery metrics for observability.
    """

    timeout: float = 5.0
    resolve_timeout: float = 5.0
    delivery_deadline: float = 10.0
    resolver: _Resolver = field(default_factory=_Resolver, repr=False)
    # The operator's global webhook resolves on its own small resolver, so
    # tenants' slow lookups can't use up its threads.
    reserved_resolver: _Resolver = field(
        default_factory=lambda: _Resolver(max_active=2, max_threads=4), repr=False
    )
    # Internal networks client-supplied webhooks may reach
    # (NOTIFICATIONS__ALLOWED_WEBHOOK_NETWORKS). Empty: public addresses only.
    allowed_networks: tuple[_IPNetwork, ...] = field(
        default_factory=_configured_networks
    )

    # --- Metrics ---
    total_sent: int = 0
    total_success: int = 0
    total_failures: int = 0

    async def send_event(
        self,
        config: PushNotificationConfig,
        event: dict[str, Any],
        *,
        resolved_ip: str | None = None,
        payload: bytes | None = None,
    ) -> None:
        """Send an event to the configured HTTP webhook.

        Unless the caller passes the *resolved_ip* it just checked, the
        hostname is resolved and checked here. Either way the connection is
        pinned to that IP, so a second lookup can't change the target. The
        whole call is bounded by ``delivery_deadline``.
        """
        deadline = time.monotonic() + self.delivery_deadline
        try:
            async with asyncio.timeout(self.delivery_deadline):
                if resolved_ip is None:
                    resolved_ip = await self.resolve_config(config)
                if payload is None:
                    payload = encode_event(event)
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
        return _resolve_and_check_ip(hostname, self.allowed_networks)

    async def resolve_config(
        self,
        config: PushNotificationConfig,
        caller: str | None = None,
        *,
        reserved: bool = False,
    ) -> str:
        """Validate *config* and resolve its hostname off the event loop.

        *reserved* marks the operator's own global webhook: it resolves on
        the reserved resolver and may reach internal addresses. Every other
        config is client-supplied and gets the same rules as
        ``validate_config``. The lookup is bounded by ``resolve_timeout`` and
        charged to the hostname and, when given, to *caller*.

        Returns:
            The resolved IP address to connect to.

        Raises:
            InvalidPushConfigError: If the config is not an accepted webhook.
            WebhookLookupError: If the lookup fails or times out.
            WebhookBusyError: If no lookup slot is available.
        """
        hostname = _check_config(config)
        keys = [_host_key(hostname)]
        if caller:
            keys.append(f"caller:{caller}")
        resolver = self.reserved_resolver if reserved else self.resolver
        try:
            results = await resolver.resolve(hostname, keys, self.resolve_timeout)
        except TimeoutError as exc:
            raise WebhookLookupError(
                f"Push notification URL hostname lookup exceeded "
                f"{self.resolve_timeout}s."
            ) from exc
        except OSError as exc:
            raise WebhookLookupError(
                f"Push notification URL hostname could not be resolved: {exc}"
            ) from exc
        return _select_address(
            results, trusted=reserved, allowed_networks=self.allowed_networks
        )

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
                f"Delivered push notification to {describe_destination(url)} "
                f"(status {status})"
            )
            self.total_success += 1
        except NotificationDeliveryError as exc:
            # The caller logs the failure as a warning; keep this one quiet.
            logger.debug(
                f"Push notification to {describe_destination(url)} failed: "
                f"{exc.status or 'no response'}"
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
            # The response body is never read: a receiver may echo the
            # request (bearer token included), and this message gets logged.
            raise NotificationDeliveryError(status, f"HTTP error {status}")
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


def describe_destination(config_or_url: PushNotificationConfig | str) -> str:
    """Return ``'host:port'`` of a webhook for log text, never the full URL.

    The path and query can carry secrets, so they are left out.
    """
    url = config_or_url if isinstance(config_or_url, str) else config_or_url.get("url")
    try:
        parsed = urlparse(str(url))
        host = parsed.hostname or "?"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return "'<invalid URL>'"
    return _shown(f"{host}:{port}")


def shown_for_log(text: str, limit: int = 200) -> str:
    """Return a short ``repr`` of *text* (an error message) for a log line."""
    return _shown(text, limit)


def _shown(text: str, limit: int = 80) -> str:
    """Return a short ``repr`` of *text* for a log line.

    Log lines here pass no format arguments, so braces in *text* are safe.
    """
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return repr(text)


@dataclass
class _QueuedEvent:
    config: PushNotificationConfig
    event: dict[str, Any]
    payload: bytes
    final: bool
    reserved: bool
    label: str
    context: dict[str, Any]
    # Failure counting and cool-down are per registration: this task's
    # webhook as registered (or the global webhook), never shared by address.
    registration: str
    # Set by ``purge`` on an event it couldn't drop because its consumer had
    # already taken it. No new HTTP attempt starts for it after that.
    removed: bool = False


class _DestinationCoolingDown(Exception):
    """The destination stopped answering recently; its events are dropped."""


class _RegistrationRemoved(Exception):
    """The event's webhook was deleted or replaced before this attempt."""


def _is_retryable(exc: BaseException) -> bool:
    """Return True for failures worth one more try (not 4xx, not a refused URL)."""
    if isinstance(exc, (WebhookBusyError, WebhookLookupError)):
        return True
    if isinstance(exc, NotificationDeliveryError):
        return exc.status is None or exc.status >= 500 or exc.status == 429
    return False


class NotificationDispatcher:
    """Deliver push events in the background, in order per task.

    ``enqueue`` serializes the event, adds it to its task's queue and returns;
    it never waits on the network. One consumer per task delivers that task's
    events in order. Each delivery first resolves the hostname, then waits for
    a slot for the resolved ``IP:port``, then for a shared slot.

    Limits:

    - Slots: ``shared_slots`` for task webhooks, at most
      ``per_destination_slots`` per resolved ``IP:port`` (so several names for
      one address share one allowance), and ``reserved_slots`` kept for the
      operator's global webhook.
    - Queue admission, per destination ``hostname:port``: at most
      ``max_pending_per_destination`` events, final or not. Overall: at most
      ``max_pending_total`` events and ``max_pending_bytes`` of serialized
      bodies. The global webhook has its own ``reserved_max_pending`` and
      ``reserved_max_bytes`` and doesn't count against the others. Events
      over a limit are dropped and reported as one warning line per
      destination.
    - Retries: a final event that fails for a temporary reason is retried up
      to ``final_retries`` times; intermediate events get one attempt.
    - Dead destinations: after ``cooldown_after`` consecutive attempts to one
      ``IP:port`` get no HTTP response (timeout or connection error), its
      events are dropped without an attempt for ``cooldown_seconds``, with one
      warning line.
    - ``purge`` drops a task's queued events; ``aclose`` drops queued
      intermediate events, gives final events up to a timeout, then cancels
      the rest and logs one line with the count dropped.
    """

    def __init__(
        self,
        service: NotificationService,
        on_error: Callable[[dict[str, Any], BaseException], None],
        *,
        shared_slots: int = 16,
        per_destination_slots: int = 2,
        reserved_slots: int = 2,
        max_pending_per_destination: int = 256,
        max_pending_total: int = 4096,
        max_pending_bytes: int = 64 * 1024 * 1024,
        reserved_max_pending: int = 256,
        reserved_max_bytes: int = 8 * 1024 * 1024,
        final_retries: int = 2,
        retry_delays: tuple[float, ...] = (0.5, 2.0),
        cooldown_after: int = 3,
        cooldown_seconds: float = 60.0,
        drop_report_delay: float = 5.0,
        shutdown_slots: int = 16,
    ):
        """Create a dispatcher that sends through *service*."""
        self._service = service
        self._on_error = on_error
        self._shared = asyncio.Semaphore(shared_slots)
        self._reserved = asyncio.Semaphore(reserved_slots)
        self._per_destination_slots = per_destination_slots
        self._max_pending_per_destination = max_pending_per_destination
        self._max_pending_total = max_pending_total
        self._max_pending_bytes = max_pending_bytes
        self._reserved_max_pending = reserved_max_pending
        self._reserved_max_bytes = reserved_max_bytes
        self._final_retries = final_retries
        self._retry_delays = retry_delays or (0.0,)
        self._cooldown_after = cooldown_after
        self._cooldown_seconds = cooldown_seconds
        self._drop_report_delay = drop_report_delay
        self._shutdown_slots = shutdown_slots
        self._queues: dict[Any, deque[_QueuedEvent]] = {}
        self._consumers: dict[Any, asyncio.Task[None]] = {}
        self._dest_sems: dict[str, asyncio.Semaphore] = {}
        self._dest_users: Counter[str] = Counter()
        self._failures: Counter[str] = Counter()
        self._cooling_until: dict[str, float] = {}
        self._pending_by_label: Counter[str] = Counter()
        self._pending_total = 0
        self._pending_bytes = 0
        self._reserved_pending = 0
        self._reserved_bytes = 0
        self._dropped: Counter[str] = Counter()
        self._drop_timers: dict[str, asyncio.TimerHandle] = {}
        self._closed = False

    def pending(self) -> int:
        """Return how many events are queued or being delivered."""
        return self._pending_total + self._reserved_pending

    @property
    def closed(self) -> bool:
        """Return True once ``aclose`` has run."""
        return self._closed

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

        Raises:
            InvalidPushConfigError: If *config* is not an accepted webhook.
        """
        label = _destination_label(config)
        payload = encode_event(event)
        size = len(payload)
        byte_budget = self._reserved_max_bytes if reserved else self._max_pending_bytes
        if self._closed or size > byte_budget:
            self._record_drop(label)
            return False
        # A final event at a full queue makes room by evicting a queued
        # intermediate event for the same destination.
        while (
            final
            and self._over_cap(label, size, reserved)
            and self._evict_intermediate(label, reserved)
        ):
            pass
        if self._over_cap(label, size, reserved):
            self._record_drop(label)
            return False

        registration = ("global" if reserved else f"task:{key}") + "|" + config["url"]
        item = _QueuedEvent(
            config,
            event,
            payload,
            final,
            reserved,
            label,
            context or {},
            registration,
        )
        self._queues.setdefault(key, deque()).append(item)
        self._count(item, +1)
        consumer = self._consumers.get(key)
        if consumer is None or consumer.done():
            self._consumers[key] = asyncio.get_running_loop().create_task(
                self._consume(key), name=f"push-dispatch-{key}"
            )
        return True

    def purge(self, key: Any) -> int:
        """Drop *key*'s queued events and stop any further attempt for them.

        The event at the head of a running consumer's queue stays in the
        queue for the consumer to remove, but it is marked removed: an HTTP
        attempt already under way finishes, and no new attempt starts for it,
        whether it was waiting for a lookup, a delivery slot or a retry.

        Returns:
            The number of queued events dropped.
        """
        prefix = f"task:{key}|"
        for registration in [r for r in self._failures if r.startswith(prefix)]:
            del self._failures[registration]
        for registration in [r for r in self._cooling_until if r.startswith(prefix)]:
            del self._cooling_until[registration]
        queue = self._queues.get(key)
        if not queue:
            return 0
        consumer = self._consumers.get(key)
        sending = consumer is not None and not consumer.done()
        keep = [queue[0]] if sending else []
        for item in keep:
            item.removed = True
        dropped = [item for item in queue if not any(item is k for k in keep)]
        by_label: Counter[str] = Counter()
        for item in dropped:
            self._count(item, -1)
            by_label[item.label] += 1
        queue.clear()
        queue.extend(keep)
        for label, count in by_label.items():
            logger.warning(
                f"Dropped {count} queued push notifications for destination "
                f"{_shown(label)}: the task's webhook was removed or replaced"
            )
        return len(dropped)

    def _over_cap(self, label: str, size: int, reserved: bool) -> bool:
        if reserved:
            return (
                self._reserved_pending >= self._reserved_max_pending
                or self._reserved_bytes + size > self._reserved_max_bytes
            )
        return (
            self._pending_by_label[label] >= self._max_pending_per_destination
            or self._pending_total >= self._max_pending_total
            or self._pending_bytes + size > self._max_pending_bytes
        )

    def _evict_intermediate(self, label: str, reserved: bool) -> bool:
        """Drop one queued intermediate event for *label*; False if none."""
        for key, queue in self._queues.items():
            consumer = self._consumers.get(key)
            start = 1 if consumer is not None and not consumer.done() else 0
            for index in range(start, len(queue)):
                item = queue[index]
                if item.label == label and item.reserved == reserved and not item.final:
                    del queue[index]
                    self._count(item, -1)
                    self._record_drop(label)
                    return True
        return False

    async def aclose(self, timeout: float = 3.0) -> int:
        """Stop accepting events and send queued final events first.

        Every consumer is stopped at once, abandoning any intermediate event
        being sent. Then each task's queued final events (terminal status,
        complete artifacts) are sent, in order per task and all tasks at
        once (at most ``shutdown_slots`` in flight, without the per-address
        limit), for up to *timeout* seconds in total, one attempt each.
        Everything else is dropped, and one log line reports how many.

        A final event that was mid-send when its consumer stopped is sent
        again, so a receiver may see it twice (same ``event_id``).

        Returns:
            The number of events that were not delivered.
        """
        self._closed = True
        consumers = [task for task in self._consumers.values() if not task.done()]
        for task in consumers:
            task.cancel()
        await asyncio.gather(*consumers, return_exceptions=True)

        total = sum(len(queue) for queue in self._queues.values())
        finals = {
            key: [item for item in queue if item.final]
            for key, queue in self._queues.items()
        }
        finals = {key: items for key, items in finals.items() if items}
        delivered = 0
        # At shutdown the per-address fairness limit no longer matters; what
        # matters is getting final events out within the bound. Cap only the
        # total number in flight.
        in_flight = asyncio.Semaphore(self._shutdown_slots)

        async def send_in_order(items: list[_QueuedEvent]) -> None:
            nonlocal delivered
            for item in items:
                try:
                    async with in_flight:
                        resolved_ip, dest = await self._resolve_destination(item)
                        await self._send(item, resolved_ip, dest)
                    delivered += 1
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - counted as dropped below
                    pass

        senders = [
            asyncio.get_running_loop().create_task(send_in_order(items))
            for items in finals.values()
        ]
        if senders:
            _, still_running = await asyncio.wait(senders, timeout=timeout)
            for task in still_running:
                task.cancel()
            await asyncio.gather(*senders, return_exceptions=True)

        dropped = total - delivered
        self._queues.clear()
        self._consumers.clear()
        self._pending_by_label.clear()
        self._pending_total = self._pending_bytes = 0
        self._reserved_pending = self._reserved_bytes = 0
        for label in list(self._drop_timers):
            self._drop_timers.pop(label).cancel()
            self._report_drops(label)
        if total:
            logger.warning(
                f"Push notifications at shutdown: {delivered} final events "
                f"sent, {dropped} dropped"
            )
        return dropped

    def _count(self, item: _QueuedEvent, sign: int) -> None:
        size = len(item.payload) * sign
        if item.reserved:
            self._reserved_pending += sign
            self._reserved_bytes += size
            return
        self._pending_total += sign
        self._pending_bytes += size
        self._pending_by_label[item.label] += sign
        if self._pending_by_label[item.label] <= 0:
            del self._pending_by_label[item.label]

    def _record_drop(self, label: str) -> None:
        self._dropped[label] += 1
        if label in self._drop_timers:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._report_drops(label)
            return
        self._drop_timers[label] = loop.call_later(
            self._drop_report_delay, self._report_drops, label
        )

    def _report_drops(self, label: str) -> None:
        self._drop_timers.pop(label, None)
        count = self._dropped.pop(label, 0)
        if count:
            logger.warning(
                f"Dropped {count} push notifications for destination {_shown(label)}"
            )

    async def _consume(self, key: Any) -> None:
        queue = self._queues[key]
        try:
            while queue:
                # The event stays at the head of the queue while it is being
                # sent, so a shutdown that cancels this consumer still sees it.
                item = queue[0]
                try:
                    await self._deliver_with_retries(item)
                except asyncio.CancelledError:
                    raise
                except _DestinationCoolingDown:
                    self._record_drop(item.label)
                except _RegistrationRemoved:
                    # purge() already logged the removal.
                    pass
                except Exception as exc:  # noqa: BLE001 - reported, then next event
                    self._on_error(
                        {**item.context, "destination": _shown(item.label)}, exc
                    )
                # purge() may have emptied the queue (and uncounted this event)
                # while it was being sent.
                if queue and queue[0] is item:
                    queue.popleft()
                    self._count(item, -1)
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

    def _check_cooldown(self, registration: str) -> None:
        until = self._cooling_until.get(registration)
        if until is None:
            return
        if time.monotonic() < until:
            raise _DestinationCoolingDown(registration)
        del self._cooling_until[registration]

    def _note_result(self, item: _QueuedEvent, exc: BaseException) -> None:
        if not isinstance(exc, NotificationDeliveryError):
            return
        registration = item.registration
        if exc.status is not None:
            # Any HTTP response means the destination is answering.
            self._failures.pop(registration, None)
            return
        self._failures[registration] += 1
        if self._failures[registration] >= self._cooldown_after:
            self._failures.pop(registration, None)
            now = time.monotonic()
            if len(self._cooling_until) > 1024:
                for expired in [r for r, t in self._cooling_until.items() if t <= now]:
                    del self._cooling_until[expired]
            self._cooling_until[registration] = now + self._cooldown_seconds
            whose = "the global webhook" if item.reserved else "this task's webhook"
            logger.warning(
                f"Webhook destination {_shown(item.label)} is not responding for "
                f"{whose}; dropping that webhook's events for "
                f"{self._cooldown_seconds:g}s"
            )

    async def _resolve_destination(self, item: _QueuedEvent) -> tuple[str, str]:
        """Resolve *item*'s host; return the pinned IP and ``IP:port``."""
        resolved_ip = await self._service.resolve_config(
            item.config, reserved=item.reserved
        )
        port = item.label.rsplit(":", 1)[1]
        # One key per address, however the URL spelled it (e.g. ::1 and
        # 0:0:0:0:0:0:0:1). The connection still uses resolved_ip.
        canonical = str(ipaddress.ip_address(resolved_ip))
        dest = f"[{canonical}]:{port}" if ":" in canonical else f"{canonical}:{port}"
        self._check_cooldown(item.registration)
        return resolved_ip, dest

    async def _deliver_once(self, item: _QueuedEvent) -> None:
        resolved_ip, dest = await self._resolve_destination(item)

        if item.reserved:
            async with self._reserved:
                await self._send(item, resolved_ip, dest)
            return

        sem = self._dest_sems.get(dest)
        if sem is None:
            sem = self._dest_sems[dest] = asyncio.Semaphore(self._per_destination_slots)
        self._dest_users[dest] += 1
        try:
            # Wait for the destination's slot first, so events for a slow
            # address queue without holding any of the shared slots.
            async with sem:
                self._check_cooldown(item.registration)
                async with self._shared:
                    await self._send(item, resolved_ip, dest)
        finally:
            self._dest_users[dest] -= 1
            if self._dest_users[dest] <= 0:
                del self._dest_users[dest]
                self._dest_sems.pop(dest, None)

    async def _send(self, item: _QueuedEvent, resolved_ip: str, dest: str) -> None:
        # Checked after every wait (lookup, slots, retry delay) and right
        # before the attempt: a webhook removed meanwhile gets no new POST.
        if item.removed:
            raise _RegistrationRemoved(item.registration)
        try:
            await self._service.send_event(
                item.config, item.event, resolved_ip=resolved_ip, payload=item.payload
            )
        except Exception as exc:
            # A replacement at the same URL shares the registration key; the
            # old webhook's result mustn't count toward its cool-down.
            if not item.removed:
                self._note_result(item, exc)
            raise
        if not item.removed:
            self._failures.pop(item.registration, None)
