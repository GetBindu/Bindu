"""BinduService gRPC implementation — handles agent registration from SDKs.

When a TypeScript/Kotlin/Rust SDK calls RegisterAgent, this service:
1. Deserializes the config JSON
2. Converts proto SkillDefinitions to inline skill dicts
3. Creates a GrpcAgentClient pointing to the SDK's callback address
4. Delegates to _bindufy_core() which handles DID, auth, x402, manifest,
   BinduApplication, and starts uvicorn in a background thread
5. Returns the agent_id, DID, and A2A endpoint URL

The _bindufy_core() function is the same code path as Python bindufy(),
ensuring DRY — there is exactly one place that handles agent setup.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import traceback
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from uuid import UUID

import grpc

from bindu.extensions.did.did_agent_extension import SDK_AGENTS_ROOT, is_within
from bindu.grpc.client import GrpcAgentClient
from bindu.grpc.generated import agent_handler_pb2, agent_handler_pb2_grpc
from bindu.grpc.registry import (
    AgentRegistry,
    LogThrottle,
    RegistrationConflictError,
    name_key,
    safe_repr,
)
from bindu.settings import app_settings
from bindu.utils.logging import get_logger

logger = get_logger("bindu.grpc.service")

#: Refusals and unknown-agent heartbeats can be triggered in a loop; log at
#: most one line per kind every 10 s, with a count of the rest.
_THROTTLED = LogThrottle(logger)

#: Longest agent name accepted over gRPC (characters).
MAX_AGENT_NAME_LENGTH = 128

#: Longest agent name in UTF-8 bytes. One path component may be at most 255
#: bytes on common filesystems (ext4, APFS, NTFS), and 128 emoji are 512.
MAX_AGENT_NAME_BYTES = 255

#: Unicode categories refused in names: control characters (newline, tab,
#: NUL, ...) and the line/paragraph separators U+2028/U+2029.
_FORBIDDEN_NAME_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})

#: Top-level config keys an SDK may send in RegisterAgent. Python bindufy()
#: is not affected by any of the checks below. Skills arrive in the request's
#: own ``skills`` field, not in the config.
SDK_CONFIG_KEYS = frozenset(
    {
        "author",
        "name",
        "id",
        "description",
        "version",
        "kind",
        "deployment",
        "capabilities",
        "execution_cost",
        "extra_metadata",
        "debug_mode",
        "debug_level",
        "telemetry",
        "monitoring",
        "num_history_sessions",
        "enable_system_message",
        "enable_context_based_history",
        "documentation_url",
        "agent_trust",
    }
)

#: Keys that configure the core process itself (where keys are stored and
#: backed up, how callers authenticate, storage, telemetry export, outbound
#: webhooks, ...). On a gRPC registration they come from whoever called the
#: port, and silently ignoring them would leave an agent without the auth,
#: key encryption or storage its developer asked for, so the registration is
#: refused instead. Any ``oltp_*`` key counts as well.
CORE_LEVEL_CONFIG_KEYS = frozenset(
    {
        "vault",
        "auth",
        "storage",
        "scheduler",
        "sentry",
        "tunnel",
        "global_webhook_url",
        "global_webhook_token",
        "negotiation",
        "private_skills",
        "allowed_dids",
        "key_password",
        "recreate_keys",
    }
)

#: Keys allowed inside ``deployment`` (where the agent's own HTTP server
#: listens and which browser origins it allows).
SDK_DEPLOYMENT_KEYS = frozenset({"url", "expose", "protocol_version", "cors_origins"})

#: Where an operator sets each core-level option instead. Keys not listed
#: here (``tunnel``, ``private_skills``, ``allowed_dids``, ``key_password``,
#: ``recreate_keys`` and other ``oltp_*`` options) cannot be set for SDK
#: agents in this release.
CORE_LEVEL_KEY_ENV = {
    "vault": "VAULT__ENABLED, VAULT__URL, VAULT__TOKEN",
    "auth": "AUTH__ENABLED, AUTH__PROVIDER (HYDRA__* for Hydra)",
    "storage": "STORAGE_TYPE, DATABASE_URL",
    "scheduler": "SCHEDULER_TYPE, REDIS_URL",
    "sentry": "SENTRY_ENABLED, SENTRY_DSN",
    "global_webhook_url": "WEBHOOK_URL, applied to every push-enabled agent",
    "global_webhook_token": "WEBHOOK_TOKEN, applied to every push-enabled agent",
    "negotiation": "NEGOTIATION__*, OPENROUTER_API_KEY",
    "oltp_endpoint": "OLTP_ENDPOINT",
    "oltp_service_name": "OLTP_SERVICE_NAME",
    "oltp_headers": "OLTP_HEADERS",
}

#: ``extra_metadata`` stays plain data on the gRPC path (the agent card's
#: ``extra_data``); its keys are never set as manifest attributes. Keys are
#: only bounded in length.
MAX_METADATA_KEY_LENGTH = 64

#: Seconds an admitted registration waits for a free slot before it gets
#: RESOURCE_EXHAUSTED.
REGISTRATION_SLOT_WAIT = 2.0

#: Seconds UnregisterAgent waits for a registration of the same agent to
#: finish before it answers UNAVAILABLE. Bounded so an unregister never ties
#: up the worker kept free for heartbeats for as long as a registration runs.
UNREGISTER_LOCK_WAIT = 2.0

#: Longest ``author`` accepted over gRPC (it becomes part of the DID).
MAX_AUTHOR_LENGTH = 256

#: Deepest JSON nesting accepted in ``config_json``.
MAX_CONFIG_DEPTH = 32

#: At most this many config key names are echoed in logs and errors, each
#: cut to MAX_LOGGED_KEY_LENGTH characters.
MAX_LOGGED_KEYS = 20
MAX_LOGGED_KEY_LENGTH = 64


class InvalidSdkConfigError(ValueError):
    """The registration config cannot be accepted over gRPC."""


def _key_list(keys: list[str]) -> str:
    """Render key names for a log line or error, bounded and escaped."""
    shown = [safe_repr(k, MAX_LOGGED_KEY_LENGTH) for k in keys[:MAX_LOGGED_KEYS]]
    more = len(keys) - len(shown)
    return ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")


def _json_depth(value: Any) -> int:
    """Nesting depth of a parsed JSON value (iterative, no recursion)."""
    depth = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, level = stack.pop()
        if isinstance(item, dict):
            depth = max(depth, level)
            stack.extend((v, level + 1) for v in item.values())
        elif isinstance(item, list):
            depth = max(depth, level)
            stack.extend((v, level + 1) for v in item)
    return depth


def _core_level_message(keys: list[str]) -> str:
    """Explain, per key, where a refused core-level option can be set."""
    via_env = [k for k in keys if k in CORE_LEVEL_KEY_ENV]
    unavailable = [k for k in keys if k not in CORE_LEVEL_KEY_ENV]
    parts = ["RegisterAgent cannot set options of the Bindu core itself."]
    if via_env:
        shown = [f"{k} ({CORE_LEVEL_KEY_ENV[k]})" for k in via_env]
        parts.append(
            "Set these in the core's environment instead: " + "; ".join(shown) + "."
        )
    if unavailable:
        parts.append(
            "Not available for SDK agents in this release: "
            + _key_list(unavailable)
            + "."
        )
    parts.append("Remove these keys from the agent config.")
    return " ".join(parts)


def _is_core_level_key(key: str) -> bool:
    return key in CORE_LEVEL_CONFIG_KEYS or key.startswith("oltp_")


def filter_sdk_config(config: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Validate a registration config and keep only SDK-level keys.

    Args:
        config: The parsed ``config_json`` of a RegisterAgent request.

    Returns:
        A new config with only allowed keys, and the sorted names of unknown
        keys that were dropped (``deployment.<key>`` for nested ones).
        Values are never reported.

    Raises:
        InvalidSdkConfigError: The config sets core-level keys (see
            ``CORE_LEVEL_CONFIG_KEYS``), or ``extra_metadata`` is not an
            object or has a key longer than ``MAX_METADATA_KEY_LENGTH``.
    """
    core_level = sorted(k for k in config if _is_core_level_key(k))
    if core_level:
        raise InvalidSdkConfigError(_core_level_message(core_level))

    kept = {k: v for k, v in config.items() if k in SDK_CONFIG_KEYS}
    dropped = [k for k in config if k not in SDK_CONFIG_KEYS]
    deployment = kept.get("deployment")
    if isinstance(deployment, dict):
        kept["deployment"] = {
            k: v for k, v in deployment.items() if k in SDK_DEPLOYMENT_KEYS
        }
        dropped += [
            f"deployment.{k}" for k in deployment if k not in SDK_DEPLOYMENT_KEYS
        ]

    metadata = kept.get("extra_metadata")
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise InvalidSdkConfigError("extra_metadata must be a JSON object")
        too_long = sorted(k for k in metadata if len(k) > MAX_METADATA_KEY_LENGTH)
        if too_long:
            raise InvalidSdkConfigError(
                f"extra_metadata keys must be at most {MAX_METADATA_KEY_LENGTH} "
                f"characters: {_key_list(too_long)}"
            )
    _check_execution_cost(kept.get("execution_cost"))
    return kept, sorted(str(k) for k in dropped)


#: execution_cost string fields end up in x402 log lines and payment
#: requirements, so they are bounded and must be single-line.
_EXECUTION_COST_FIELDS = ("amount", "token", "network", "pay_to_address")
MAX_EXECUTION_COST_FIELD_LENGTH = 128


def _has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) in _FORBIDDEN_NAME_CATEGORIES for ch in text)


def _check_execution_cost(value: Any) -> None:
    """Refuse execution_cost string fields that are oversized or multi-line."""
    entries = value if isinstance(value, list) else [value]
    for entry in entries:
        if not isinstance(entry, dict):
            continue  # shape errors are reported by _bindufy_core
        for field_name in _EXECUTION_COST_FIELDS:
            field_value = entry.get(field_name)
            if not isinstance(field_value, str):
                continue
            if len(field_value) > MAX_EXECUTION_COST_FIELD_LENGTH or _has_control_chars(
                field_value
            ):
                raise InvalidSdkConfigError(
                    f"execution_cost.{field_name} must be a single line of at most "
                    f"{MAX_EXECUTION_COST_FIELD_LENGTH} characters"
                )


class _LockWaitTimeout(Exception):
    """A keyed lock was not free within the requested time."""


class _KeyedLocks:
    """One lock per key, created on demand and dropped once nobody uses it.

    Registrations for different agents run in parallel; two registrations
    that share a name or agent_id run one after the other.
    """

    class _Slot:
        __slots__ = ("lock", "users")

        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.users = 0

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._slots: dict[str, _KeyedLocks._Slot] = {}

    @contextmanager
    def hold(self, *keys: str, timeout: float | None = None) -> Iterator[None]:
        """Hold the locks for all ``keys`` (taken in sorted order).

        Args:
            keys: Lock names.
            timeout: Longest wait for each lock, in seconds; None waits
                for as long as it takes.

        Raises:
            _LockWaitTimeout: A lock was not free within ``timeout``; no
                lock is held when this is raised.
        """
        held: list[tuple[str, _KeyedLocks._Slot]] = []
        try:
            for key in sorted(set(keys)):
                with self._guard:
                    slot = self._slots.setdefault(key, _KeyedLocks._Slot())
                    slot.users += 1
                acquired = (
                    slot.lock.acquire()
                    if timeout is None
                    else slot.lock.acquire(timeout=timeout)
                )
                if not acquired:
                    self._leave(key, slot)
                    raise _LockWaitTimeout(key)
                held.append((key, slot))
            yield
        finally:
            for key, slot in reversed(held):
                slot.lock.release()
                self._leave(key, slot)

    def _leave(self, key: str, slot: "_KeyedLocks._Slot") -> None:
        with self._guard:
            slot.users -= 1
            if slot.users == 0:
                self._slots.pop(key, None)

    def __len__(self) -> int:
        with self._guard:
            return len(self._slots)


class InvalidAgentNameError(ValueError):
    """The agent name cannot be used as a single key-folder component."""


def resolve_agent_key_dir(agent_name: Any) -> Path:
    r"""Map an agent name to its key folder, refusing anything that escapes.

    The name becomes exactly one directory under ``.bindu/agents``. Spaces,
    punctuation and Unicode are fine (``"My Research Agent"`` keeps the same
    folder, and so the same DID, as before). Path syntax is not.

    Args:
        agent_name: The ``name`` from the registration config.

    Returns:
        ``.bindu/agents/<name>`` as a relative path (same form as before).

    Raises:
        InvalidAgentNameError: Missing or not a string, empty, longer than
            128 characters or 255 UTF-8 bytes, contains control characters
            (including newlines), ``.``/``..``, contains ``/``, ``\`` or
            NUL, or resolves outside ``.bindu/agents`` (for example via a
            symlink).
    """
    if agent_name is None:
        raise InvalidAgentNameError("Agent config must include a 'name'")
    if not isinstance(agent_name, str):
        raise InvalidAgentNameError("Agent name must be a string")
    if not agent_name or not agent_name.strip():
        raise InvalidAgentNameError("Agent name must not be empty")
    if len(agent_name) > MAX_AGENT_NAME_LENGTH:
        raise InvalidAgentNameError(
            f"Agent name must be at most {MAX_AGENT_NAME_LENGTH} characters"
        )
    try:
        name_bytes = len(agent_name.encode("utf-8"))
    except UnicodeEncodeError as e:  # lone surrogates
        raise InvalidAgentNameError("Agent name must be valid Unicode") from e
    if name_bytes > MAX_AGENT_NAME_BYTES:
        raise InvalidAgentNameError(
            f"Agent name must be at most {MAX_AGENT_NAME_BYTES} bytes in UTF-8"
        )
    if any(unicodedata.category(ch) in _FORBIDDEN_NAME_CATEGORIES for ch in agent_name):
        raise InvalidAgentNameError(
            "Agent name must not contain control characters or line breaks"
        )
    if agent_name in (".", ".."):
        raise InvalidAgentNameError("Agent name must not be '.' or '..'")
    if any(ch in agent_name for ch in ("/", "\\", "\x00")):
        raise InvalidAgentNameError(
            "Agent name must not contain '/', '\\' or NUL characters"
        )

    key_dir = SDK_AGENTS_ROOT / agent_name
    # Catches what string checks cannot: a symlink inside .bindu/agents that
    # points elsewhere, or a drive-qualified name on Windows ("C:name").
    if key_dir.parent != SDK_AGENTS_ROOT or not is_within(key_dir, SDK_AGENTS_ROOT):
        raise InvalidAgentNameError("Agent name resolves outside the agents folder")
    return key_dir


LOOPBACK_HOST = "127.0.0.1"


def _failed_in_x402_setup(exc: BaseException) -> bool:
    """Return True if the exception was raised inside x402 payment code."""
    marker = f"{os.sep}x402{os.sep}"
    return any(
        marker in frame.f_code.co_filename
        for frame, _ in traceback.walk_tb(exc.__traceback__)
    )


def _is_connection_failure(exc: BaseException) -> bool:
    """Return True if ``exc`` (or what caused it) is a network/HTTP failure."""
    import httpx

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (httpx.HTTPError, ConnectionError, TimeoutError)):
            return True
        current = current.__cause__ or current.__context__
    return False


def describe_registration_failure(exc: BaseException) -> str:
    """Short, actionable text for a registration that raised ``exc``.

    Inside x402 payment setup, a connection or HTTP failure is reported as
    a facilitator problem (with the facilitator URL the core uses); any
    other error there is a mistake in ``execution_cost`` and is reported as
    such. Anything else is the exception text.
    """
    detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    if _failed_in_x402_setup(exc):
        if _is_connection_failure(exc):
            return (
                "x402 payment setup failed while contacting the payment "
                f"facilitator at {app_settings.x402.facilitator_url} ({detail}). "
                "Check X402__FACILITATOR_URL on the core and that the core can "
                "reach it, or register without execution_cost."
            )
        return f"execution_cost is invalid: {exc}"
    return str(exc)


#: Host names that mean "this machine" (some resolve to ::1 by definition).
_LOCAL_HOST_NAMES = frozenset(
    {
        "localhost",
        "localhost6",
        "ip6-localhost",
        "ip6-loopback",
        "localhost.localdomain",
        "localhost6.localdomain6",
    }
)


def _is_localhost_name(host: str) -> bool:
    """Return True for localhost names, ``x.localhost``, a trailing dot, any case."""
    name = host.lower().rstrip(".")
    return name in _LOCAL_HOST_NAMES or name.endswith(".localhost")


#: Metadata key under which new SDKs send the callback address they
#: registered with, on Heartbeat and UnregisterAgent.
CALLBACK_METADATA_KEY = "bindu-callback-address"

_CALLBACK_RE = re.compile(r"^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+):([0-9]{1,5})$")


class InvalidCallbackAddressError(ValueError):
    """The callback address is not a plain ``host:port``."""


def parse_callback_address(address: str) -> str:
    """Validate an SDK callback address and return the address to dial.

    Accepted: ``host:port`` (an IPv6 host in brackets) after trimming
    surrounding white space, optionally behind a ``dns:``, ``dns:///`` or
    ``dns://<authority>/`` scheme, which is removed. Refused: anything with
    ``%``, inner white space or control characters, other schemes, or no
    numeric port in 1-65535. A host that names localhost (any case,
    trailing dot, ``*.localhost``) becomes ``127.0.0.1``: SDK handler servers
    listen on IPv4, while ``localhost`` can resolve to ``::1`` first, which
    may belong to a different process.

    Raises:
        InvalidCallbackAddressError: The address does not have that form.
    """
    rest = address.strip() if isinstance(address, str) else ""
    if not rest or "%" in rest or any(ch.isspace() for ch in rest):
        raise InvalidCallbackAddressError(
            "Callback address must be host:port (no '%' or white space)"
        )
    if _has_control_chars(rest):
        raise InvalidCallbackAddressError(
            "Callback address must not contain control characters"
        )
    if rest.lower().startswith("dns:"):
        rest = rest[len("dns:") :]
        if rest.startswith("//"):  # dns://[authority]/host:port
            rest = rest[2:]
            rest = rest.split("/", 1)[1] if "/" in rest else ""
    match = _CALLBACK_RE.match(rest)
    if match is None or not 0 < int(match.group(2)) < 65536:
        raise InvalidCallbackAddressError(
            f"Callback address must be host:port, got {safe_repr(address, 80)}"
        )
    host, port = match.group(1), match.group(2)
    if _is_localhost_name(host):
        host = LOOPBACK_HOST
    return f"{host}:{port}"


def normalize_callback_address(address: str) -> str:
    """Like parse_callback_address, but return ``address`` unchanged if invalid.

    Used to compare a callback sent as metadata with the registered one.
    """
    try:
        return parse_callback_address(address)
    except InvalidCallbackAddressError:
        return address


def _metadata_callback(context: grpc.ServicerContext) -> str | None:
    """Return the callback address an SDK sent as metadata, if any."""
    try:
        metadata = context.invocation_metadata() or ()
    except Exception:  # pragma: no cover - defensive
        return None
    for item in metadata:
        key, value = getattr(item, "key", None), getattr(item, "value", None)
        if key is None and isinstance(item, tuple) and len(item) == 2:
            key, value = item
        if isinstance(key, str) and key.lower() == CALLBACK_METADATA_KEY:
            return normalize_callback_address(str(value))
    return None


def _validate_author(author: Any) -> None:
    """Check the author the way the name is checked: it becomes part of the DID.

    Raises:
        InvalidAgentNameError: Missing, not a string, blank, longer than
            MAX_AUTHOR_LENGTH, or containing control characters / line breaks.
    """
    if not isinstance(author, str) or not author.strip():
        raise InvalidAgentNameError("Agent config must include a non-empty 'author'")
    if len(author) > MAX_AUTHOR_LENGTH:
        raise InvalidAgentNameError(
            f"Author must be at most {MAX_AUTHOR_LENGTH} characters"
        )
    if _has_control_chars(author):
        raise InvalidAgentNameError(
            "Author must not contain control characters or line breaks"
        )


def _expected_agent_id(config: dict) -> str:
    """Predict the agent_id _bindufy_core will assign, before running it.

    Uses the same rule as ``_bindufy_core`` (explicit ``id``, else sha256 of
    ``author:name``) so ownership is checked before any key is touched.
    """
    from bindu.penguin.bindufy import _deterministic_agent_id

    if "id" in config:
        return str(UUID(str(config["id"])))
    return str(_deterministic_agent_id(config))


def _proto_skills_to_dicts(
    skills: list[agent_handler_pb2.SkillDefinition],
) -> list[dict]:
    """Convert proto SkillDefinition messages to inline skill dicts.

    The inline dict format is already supported by load_skills() in the core.
    Each skill dict contains the parsed content so the core doesn't need
    filesystem access to the SDK's project directory.

    Args:
        skills: List of proto SkillDefinition messages from the SDK.

    Returns:
        List of skill dicts compatible with create_manifest().
    """
    result = []
    for skill in skills:
        skill_dict = {
            "name": skill.name,
            "description": skill.description,
            "tags": list(skill.tags),
            "input_modes": list(skill.input_modes),
            "output_modes": list(skill.output_modes),
        }
        if skill.version:
            skill_dict["version"] = skill.version
        if skill.author:
            skill_dict["author"] = skill.author
        if skill.raw_content:
            skill_dict["raw_content"] = skill.raw_content
            skill_dict["format"] = skill.format or "yaml"
        result.append(skill_dict)
    return result


class BinduServiceImpl(agent_handler_pb2_grpc.BinduServiceServicer):
    """gRPC servicer for BinduService — handles SDK registration and lifecycle.

    This runs on the Bindu core's gRPC server (port 3774). SDKs connect to
    this service to register their agents, send heartbeats, and unregister.

    Anyone who can call this service administers the core: a holder of
    ``GRPC__TOKEN``, or, when no token is set, any user or process on the
    machine that can reach the loopback port. The service does not tell one
    agent's owner from another (author, name and agent_id are caller-chosen
    and copyable). It only keeps two different authors from running agents
    with the same name or id at the same time.

    Attributes:
        registry: Thread-safe agent registry for tracking registered agents.
    """

    def __init__(
        self,
        registry: AgentRegistry,
        max_concurrent_registrations: int = 2,
        max_waiting_registrations: int = 1,
    ) -> None:
        """Serve ``registry`` with bounded registration concurrency.

        Args:
            registry: Agent registry shared with the server.
            max_concurrent_registrations: Registrations that run at once.
            max_waiting_registrations: Further registrations that may wait
                (up to REGISTRATION_SLOT_WAIT) for a running one to finish.
                Anything beyond gets RESOURCE_EXHAUSTED at once.
        """
        self.registry = registry
        concurrent = max(1, max_concurrent_registrations)
        self._registration_slots = threading.BoundedSemaphore(concurrent)
        self._registration_admission = threading.BoundedSemaphore(
            concurrent + max(0, max_waiting_registrations)
        )
        # Per name / agent_id: registrations of different agents never wait
        # for each other, and slow ones cannot tie up every worker thread.
        self._register_locks = _KeyedLocks()

    def RegisterAgent(
        self,
        request: agent_handler_pb2.RegisterAgentRequest,
        context: grpc.ServicerContext,
    ) -> agent_handler_pb2.RegisterAgentResponse:
        """Register a remote agent and start its A2A HTTP server.

        This method:
        0. Fails fast with RESOURCE_EXHAUSTED when too many registrations
           are already in progress
        1. Parses the config JSON from the SDK (INVALID_ARGUMENT if it is
           not an object or nests deeper than ``MAX_CONFIG_DEPTH``), refuses
           core-level keys and manifest-shadowing ``extra_metadata`` keys
           (INVALID_ARGUMENT), and drops other unknown keys with a warning
        2. Validates the agent name as one folder under ``.bindu/agents``
           (INVALID_ARGUMENT otherwise, before any directory is created)
        3. Refuses a name or agent_id held by a live agent with a different
           author (ALREADY_EXISTS); the same author may re-register, also
           from a new callback address
        4. Creates a GrpcAgentClient for the SDK's callback address
        5. Calls _bindufy_core() to run the full setup (DID, auth, x402, etc.)
           and starts uvicorn in a background thread
        6. Returns agent identity and URL

        A key folder created by a registration that then fails is removed.

        Args:
            request: RegisterAgentRequest with config_json, skills, and callback.
            context: gRPC servicer context.

        Returns:
            RegisterAgentResponse with agent_id, DID, and A2A URL.
        """
        # Registrations get a bounded share of the worker pool, so heartbeats
        # and unregistrations always find a free thread. Admission (running
        # + waiting) is checked without blocking; a registration that is
        # admitted then waits up to REGISTRATION_SLOT_WAIT for a slot.
        busy = (
            grpc.StatusCode.RESOURCE_EXHAUSTED,
            "Too many registrations in progress on this core; retry shortly",
        )
        if not self._registration_admission.acquire(blocking=False):
            return self._reject(context, *busy)
        try:
            if not self._registration_slots.acquire(timeout=REGISTRATION_SLOT_WAIT):
                return self._reject(context, *busy)
            try:
                return self._register(request, context)
            finally:
                self._registration_slots.release()
        finally:
            self._registration_admission.release()

    def _register(
        self,
        request: agent_handler_pb2.RegisterAgentRequest,
        context: grpc.ServicerContext,
    ) -> agent_handler_pb2.RegisterAgentResponse:
        # 1. Parse config from JSON
        try:
            raw_config = json.loads(request.config_json)
        except (ValueError, RecursionError) as e:
            # RecursionError: nesting deep enough to exhaust the parser.
            return self._reject(
                context,
                grpc.StatusCode.INVALID_ARGUMENT,
                f"Invalid config_json: {str(e)[:200]}",
            )
        if not isinstance(raw_config, dict):
            return self._reject(
                context,
                grpc.StatusCode.INVALID_ARGUMENT,
                "Invalid config_json: expected a JSON object",
            )
        if _json_depth(raw_config) > MAX_CONFIG_DEPTH:
            return self._reject(
                context,
                grpc.StatusCode.INVALID_ARGUMENT,
                f"Invalid config_json: nested deeper than {MAX_CONFIG_DEPTH} levels",
            )

        try:
            config, dropped = filter_sdk_config(raw_config)
        except InvalidSdkConfigError as e:
            return self._reject(context, grpc.StatusCode.INVALID_ARGUMENT, str(e))
        if dropped:
            _THROTTLED.warning(
                "unknown-config-keys",
                "RegisterAgent ignored unknown config keys: " + _key_list(dropped),
            )

        try:
            callback = parse_callback_address(request.grpc_callback_address)
        except InvalidCallbackAddressError as e:
            return self._reject(context, grpc.StatusCode.INVALID_ARGUMENT, str(e))
        agent_name = config.get("name")
        author = config.get("author")
        logger.debug(
            f"RegisterAgent received for {safe_repr(agent_name)} with callback at "
            f"{safe_repr(callback)}"
        )

        # 2. Validate the name as ONE folder under .bindu/agents, and predict
        #    the agent_id, before anything touches the filesystem.
        try:
            key_dir = resolve_agent_key_dir(agent_name)
            _validate_author(author)
            agent_id = _expected_agent_id(config)
        except ValueError as e:
            return self._reject(
                context, grpc.StatusCode.INVALID_ARGUMENT, f"Invalid agent config: {e}"
            )

        # Serialize registrations that share a name (key folder) or agent_id,
        # so the collision check and the key write cannot interleave.
        with self._register_locks.hold(
            f"name:{name_key(str(agent_name))}", f"id:{agent_id}"
        ):
            # 3. Refuse a name or id a live agent of another author holds.
            try:
                self.registry.check_available(
                    agent_id, callback, name=agent_name, author=author
                )
            except RegistrationConflictError as e:
                return self._reject(context, grpc.StatusCode.ALREADY_EXISTS, str(e))

            # 3b. Same agent again (same author, or a stale entry). The
            #     previous entries stay registered until registry.register()
            #     swaps them out, so their process never sees "unknown
            #     agent" in between. Their HTTP servers are stopped only
            #     after the new config has passed every check (validation,
            #     keys, manifest, app): right before the new server starts
            #     if it needs the same port, otherwise after it is serving.
            previous = self.registry.matching(agent_id, agent_name)
            stopped_early = False

            def before_server_start(host: str, port: int) -> None:
                nonlocal stopped_early
                if any(
                    old.server is not None and old.server.port == port
                    for old in previous
                ):
                    stopped_early = True
                    self._release_all(previous, callback)

            created_key_dir = not key_dir.exists()
            servers: list[Any] = []
            try:
                # 4. Convert proto skills to inline dicts
                skills = _proto_skills_to_dicts(list(request.skills))

                # 5. Create GrpcAgentClient as the handler callable
                grpc_client = GrpcAgentClient(
                    callback_address=callback,
                    timeout=app_settings.grpc.handler_timeout,
                )

                # 6. Create the (validated) key directory for this agent
                key_dir.mkdir(parents=True, exist_ok=True)

                # 7. Run the full bindufy logic via _bindufy_core
                #    This is the SAME code path as Python bindufy() — DRY
                from bindu.penguin.bindufy import _bindufy_core

                manifest = _bindufy_core(
                    config=config,
                    handler_callable=grpc_client,
                    run_server=True,
                    key_dir=key_dir,
                    launch=False,
                    caller_dir=key_dir,
                    skills_override=skills,
                    skip_handler_validation=True,
                    run_server_in_background=True,  # returns once HTTP is up
                    # Registrant metadata stays data (agent card extra_data);
                    # it is never set as attributes on the manifest.
                    extra_metadata_as_attributes=False,
                    on_server_started=servers.append,
                    before_server_start=before_server_start,
                )

                # 8. Register in our registry
                self.registry.register(
                    agent_id=str(manifest.id),
                    grpc_callback_address=callback,
                    manifest=manifest,
                    name=agent_name,
                    author=author,
                    server=servers[0] if servers else None,
                )
                if not stopped_early:
                    self._release_all(previous, callback)

                logger.info(
                    f"Agent {safe_repr(agent_name)} registered successfully: "
                    f"id={manifest.id}, did={safe_repr(manifest.did_extension.did)}, "
                    f"url={safe_repr(manifest.url)}"
                )

                return agent_handler_pb2.RegisterAgentResponse(
                    success=True,
                    agent_id=str(manifest.id),
                    did=str(manifest.did_extension.did),
                    agent_url=manifest.url,
                )

            except RegistrationConflictError as e:
                self._stop_servers(servers)
                self._drop_stopped(previous, stopped_early)
                self._remove_new_key_dir(key_dir, created_key_dir)
                return self._reject(context, grpc.StatusCode.ALREADY_EXISTS, str(e))
            except Exception as e:
                self._stop_servers(servers)
                self._drop_stopped(previous, stopped_early)
                self._remove_new_key_dir(key_dir, created_key_dir)
                error_msg = f"Registration failed: {describe_registration_failure(e)}"
                # The message may echo caller-supplied text (braces, line
                # breaks): log it as a bounded repr through a "{}" argument,
                # never as the format string; the traceback goes to debug.
                logger.error("RegisterAgent failed: {}", safe_repr(error_msg, 400))
                logger.opt(exception=True).debug("Registration failure traceback")
                return agent_handler_pb2.RegisterAgentResponse(
                    success=False, error=error_msg
                )

    def _release_all(self, entries: list[Any], new_callback: str) -> None:
        """Stop the HTTP servers and gRPC clients of replaced entries."""
        for old in entries:
            logger.info(
                f"Replacing agent {safe_repr(old.agent_id)} (callback "
                f"{safe_repr(old.grpc_callback_address)} -> "
                f"{safe_repr(new_callback)}): stopping its previous registration"
            )
            self._retire(old)

    def _drop_stopped(self, entries: list[Any], stopped: bool) -> None:
        """After a failed replacement: unregister entries whose server we stopped.

        If the old servers were stopped to free the port, the agent is left
        unregistered rather than half-registered. If they were never touched
        (the new server needed another port), they keep serving.
        """
        if not stopped:
            return
        for old in entries:
            self.registry.unregister(old.agent_id)

    @staticmethod
    def _stop_servers(servers: list[Any]) -> None:
        """Stop HTTP servers a failed registration had already started."""
        for server in servers:
            server.stop()

    @staticmethod
    def _retire(entry: Any) -> None:
        """Release what a registry entry holds: its gRPC client and HTTP server.

        Stopping the server is bounded (see BackgroundServer.stop) and frees
        the agent's port.
        """
        run = getattr(entry.manifest, "run", None)
        close_fn = getattr(run, "close", None)
        if callable(close_fn):
            close_fn()
        if entry.server is not None:
            entry.server.stop()

    @staticmethod
    def _remove_new_key_dir(key_dir: Path, created: bool) -> None:
        """Remove a key folder this failed registration created.

        Only a folder that did not exist before the call is removed, so an
        existing agent's keys are never touched. The caller holds the lock
        for this name, so no other registration is writing into it.
        """
        if not created or not key_dir.exists():
            return
        if key_dir.is_symlink() or not is_within(key_dir, SDK_AGENTS_ROOT):
            return
        shutil.rmtree(key_dir, ignore_errors=True)

    @staticmethod
    def _reject(
        context: grpc.ServicerContext,
        code: grpc.StatusCode,
        message: str,
    ) -> agent_handler_pb2.RegisterAgentResponse:
        """Fail RegisterAgent with a gRPC status (callers see an RpcError)."""
        _THROTTLED.warning(
            f"refused:{code.name}",
            f"RegisterAgent refused ({code.name}): {safe_repr(message, 400)}",
        )
        context.set_code(code)
        context.set_details(message)
        return agent_handler_pb2.RegisterAgentResponse(success=False, error=message)

    def Heartbeat(
        self,
        request: agent_handler_pb2.HeartbeatRequest,
        context: grpc.ServicerContext,
    ) -> agent_handler_pb2.HeartbeatResponse:
        """Process a heartbeat from a registered SDK agent.

        If the SDK sends the callback address it registered with (metadata
        ``bindu-callback-address``) and the agent is now registered from a
        different callback, the heartbeat is not counted and the call fails
        with FAILED_PRECONDITION. Without that metadata (older SDKs) nothing
        changes.

        Args:
            request: HeartbeatRequest with agent_id and timestamp.
            context: gRPC servicer context.

        Returns:
            HeartbeatResponse with acknowledgment.
        """
        claimed = _metadata_callback(context)
        entry = self.registry.get(request.agent_id)
        if claimed is not None and (
            (entry is not None and claimed != entry.grpc_callback_address)
            or (entry is None and self.registry.was_replaced(request.agent_id, claimed))
        ):
            # A process this agent was replaced by a newer registration of.
            # Do not count it, and tell it so it can stop (new SDKs exit).
            message = (
                f"Agent {request.agent_id} is now registered from another "
                "callback: this process was replaced by a newer registration"
            )
            _THROTTLED.warning(
                "heartbeat-replaced", f"Heartbeat refused: {safe_repr(message, 300)}"
            )
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details(message)
            return agent_handler_pb2.HeartbeatResponse(
                acknowledged=False, server_timestamp=int(time.time() * 1000)
            )
        updated = self.registry.update_heartbeat(request.agent_id)
        if not updated:
            _THROTTLED.warning(
                "heartbeat-unknown",
                f"Heartbeat from unknown agent: {safe_repr(request.agent_id)}",
            )
        return agent_handler_pb2.HeartbeatResponse(
            acknowledged=updated,
            server_timestamp=int(time.time() * 1000),
        )

    def UnregisterAgent(
        self,
        request: agent_handler_pb2.UnregisterAgentRequest,
        context: grpc.ServicerContext,
    ) -> agent_handler_pb2.UnregisterAgentResponse:
        """Unregister an agent and clean up resources.

        There is no per-agent ownership check: like every RPC on this port,
        unregistering is an administrator action (see the class docstring).
        The agent's HTTP server is stopped too, so the same agent can be
        registered again on its port. SDKs call this on shutdown. If the SDK
        sends the callback address it registered with (metadata
        ``bindu-callback-address``) and the agent is now registered from a
        different callback, nothing is unregistered: success=false with the
        reason. Requests without that metadata behave as before. If a
        registration of the same agent is still running after
        ``UNREGISTER_LOCK_WAIT`` seconds, the call fails with UNAVAILABLE
        (retryable) instead of waiting for it.

        Args:
            request: UnregisterAgentRequest with agent_id.
            context: gRPC servicer context.

        Returns:
            UnregisterAgentResponse with success status.
        """
        # Same per-id lock as RegisterAgent: an unregister never interleaves
        # with a registration of the same agent. The wait is bounded: a
        # registration can hold the lock for its whole startup, and this
        # thread is the one kept free for heartbeats.
        try:
            with self._register_locks.hold(
                f"id:{request.agent_id}", timeout=UNREGISTER_LOCK_WAIT
            ):
                return self._unregister_locked(request, context)
        except _LockWaitTimeout:
            message = (
                f"Agent {request.agent_id} is being registered right now; "
                "retry the unregister shortly"
            )
            _THROTTLED.warning(
                "unregister-busy", f"UnregisterAgent: {safe_repr(message, 300)}"
            )
            context.set_code(grpc.StatusCode.UNAVAILABLE)
            context.set_details(message)
            return agent_handler_pb2.UnregisterAgentResponse(
                success=False, error=message
            )

    def _unregister_locked(
        self,
        request: agent_handler_pb2.UnregisterAgentRequest,
        context: grpc.ServicerContext,
    ) -> agent_handler_pb2.UnregisterAgentResponse:
        """Run the body of UnregisterAgent; the caller holds the per-id lock."""
        entry = self.registry.get(request.agent_id)
        claimed = _metadata_callback(context)
        if claimed is not None and (
            (entry is not None and claimed != entry.grpc_callback_address)
            or (entry is None and self.registry.was_replaced(request.agent_id, claimed))
        ):
            # An SDK that was replaced by a newer registration of the same
            # agent is shutting down: it must not take the new one down.
            message = (
                f"Not unregistered: agent {request.agent_id} is registered from "
                "another callback (this process was replaced by a newer "
                "registration)"
            )
            logger.info(safe_repr(message, 300))
            return agent_handler_pb2.UnregisterAgentResponse(
                success=False, error=message
            )

        # Remove the entry, then close its gRPC client and stop its HTTP
        # server (bounded), so the agent's port is free for a new start.
        removed = self.registry.unregister(request.agent_id)
        if entry is not None:
            self._retire(entry)
        if removed:
            logger.info(
                f"Agent {safe_repr(request.agent_id)} unregistered successfully"
            )
        return agent_handler_pb2.UnregisterAgentResponse(
            success=removed,
            error="" if removed else f"Agent {request.agent_id} not found",
        )
