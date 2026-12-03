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
import threading
import time
from pathlib import Path
from typing import Any
from uuid import UUID

import grpc

from bindu.extensions.did.did_agent_extension import SDK_AGENTS_ROOT, is_within
from bindu.grpc.client import GrpcAgentClient
from bindu.grpc.generated import agent_handler_pb2, agent_handler_pb2_grpc
from bindu.grpc.registry import AgentRegistry, RegistrationConflictError
from bindu.settings import app_settings
from bindu.utils.logging import get_logger

logger = get_logger("bindu.grpc.service")

#: Longest agent name accepted over gRPC (characters).
MAX_AGENT_NAME_LENGTH = 128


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
        InvalidAgentNameError: Not a string, empty, longer than 128
            characters, ``.``/``..``, contains ``/``, ``\`` or NUL, or
            resolves outside ``.bindu/agents`` (for example via a symlink).
    """
    if not isinstance(agent_name, str):
        raise InvalidAgentNameError("Agent name must be a string")
    if not agent_name or not agent_name.strip():
        raise InvalidAgentNameError("Agent name must not be empty")
    if len(agent_name) > MAX_AGENT_NAME_LENGTH:
        raise InvalidAgentNameError(
            f"Agent name must be at most {MAX_AGENT_NAME_LENGTH} characters"
        )
    if agent_name in (".", ".."):
        raise InvalidAgentNameError("Agent name must not be '.' or '..'")
    if any(ch in agent_name for ch in ("/", "\\", "\x00")):
        raise InvalidAgentNameError(
            "Agent name must not contain '/', '\\' or NUL characters"
        )

    key_dir = SDK_AGENTS_ROOT / agent_name
    # Catches what string checks cannot: a symlink inside .bindu/agents that
    # points elsewhere, or a drive-qualified name on Windows ("C:evil").
    if key_dir.parent != SDK_AGENTS_ROOT or not is_within(key_dir, SDK_AGENTS_ROOT):
        raise InvalidAgentNameError("Agent name resolves outside the agents folder")
    return key_dir


def _expected_agent_id(config: dict) -> str:
    """Predict the agent_id _bindufy_core will assign, before running it.

    Uses the same rule as ``_bindufy_core`` (explicit ``id``, else sha256 of
    ``author:name``) so ownership is checked before any key is touched.
    """
    from bindu.penguin.bindufy import _generate_agent_id

    if "id" in config:
        return str(UUID(str(config["id"])))
    return str(_generate_agent_id(config))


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

    Attributes:
        registry: Thread-safe agent registry for tracking registered agents.
    """

    def __init__(self, registry: AgentRegistry) -> None:  # noqa: D107
        self.registry = registry
        self._register_lock = threading.Lock()

    def RegisterAgent(
        self,
        request: agent_handler_pb2.RegisterAgentRequest,
        context: grpc.ServicerContext,
    ) -> agent_handler_pb2.RegisterAgentResponse:
        """Register a remote agent and start its A2A HTTP server.

        This method:
        1. Parses the config JSON from the SDK
        2. Validates the agent name as one folder under ``.bindu/agents``
           (INVALID_ARGUMENT otherwise, before any directory is created)
        3. Refuses a name or agent_id held by a live agent with a different
           author or callback (ALREADY_EXISTS)
        4. Creates a GrpcAgentClient for the SDK's callback address
        5. Calls _bindufy_core() to run the full setup (DID, auth, x402, etc.)
           and starts uvicorn in a background thread
        6. Returns agent identity and URL

        Args:
            request: RegisterAgentRequest with config_json, skills, and callback.
            context: gRPC servicer context.

        Returns:
            RegisterAgentResponse with agent_id, DID, and A2A URL.
        """
        # 1. Parse config from JSON
        try:
            config = json.loads(request.config_json)
        except json.JSONDecodeError as e:
            error_msg = f"Invalid config_json: {e}"
            logger.error(error_msg)
            return agent_handler_pb2.RegisterAgentResponse(
                success=False, error=error_msg
            )
        if not isinstance(config, dict):
            return self._reject(
                context,
                grpc.StatusCode.INVALID_ARGUMENT,
                "Invalid config_json: expected a JSON object",
            )

        agent_name = config.get("name", "unknown")
        author = config.get("author")
        callback = request.grpc_callback_address
        logger.info(
            f"RegisterAgent received for {agent_name!r} with callback at {callback!r}"
        )

        # 2. Validate the name as ONE folder under .bindu/agents, and predict
        #    the agent_id, before anything touches the filesystem.
        try:
            key_dir = resolve_agent_key_dir(agent_name)
            agent_id = _expected_agent_id(config)
        except ValueError as e:
            return self._reject(
                context, grpc.StatusCode.INVALID_ARGUMENT, f"Invalid agent config: {e}"
            )

        # Registrations are serialized so the ownership check and the key
        # write cannot interleave with a competing registration.
        with self._register_lock:
            # 3. Refuse to hand a live agent's id or key folder to someone else.
            try:
                self.registry.check_available(
                    agent_id, callback, name=agent_name, author=author
                )
            except RegistrationConflictError as e:
                return self._reject(context, grpc.StatusCode.ALREADY_EXISTS, str(e))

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
                    run_server_in_background=True,  # Don't block the gRPC call
                )

                # 8. Register in our registry
                self.registry.register(
                    agent_id=str(manifest.id),
                    grpc_callback_address=callback,
                    manifest=manifest,
                    name=agent_name,
                    author=author,
                )

                logger.info(
                    f"Agent {agent_name!r} registered successfully: "
                    f"id={manifest.id}, did={manifest.did_extension.did}, "
                    f"url={manifest.url}"
                )

                return agent_handler_pb2.RegisterAgentResponse(
                    success=True,
                    agent_id=str(manifest.id),
                    did=str(manifest.did_extension.did),
                    agent_url=manifest.url,
                )

            except RegistrationConflictError as e:
                return self._reject(context, grpc.StatusCode.ALREADY_EXISTS, str(e))
            except Exception as e:
                error_msg = f"Registration failed: {e}"
                # opt(exception=True), not exc_info=True: loguru would run
                # str.format on a message that may echo caller-supplied braces.
                logger.opt(exception=True).error("Registration failed: {}", e)
                return agent_handler_pb2.RegisterAgentResponse(
                    success=False, error=error_msg
                )

    @staticmethod
    def _reject(
        context: grpc.ServicerContext,
        code: grpc.StatusCode,
        message: str,
    ) -> agent_handler_pb2.RegisterAgentResponse:
        """Fail RegisterAgent with a gRPC status (callers see an RpcError)."""
        logger.warning(f"RegisterAgent refused ({code.name}): {message}")
        context.set_code(code)
        context.set_details(message)
        return agent_handler_pb2.RegisterAgentResponse(success=False, error=message)

    def Heartbeat(
        self,
        request: agent_handler_pb2.HeartbeatRequest,
        context: grpc.ServicerContext,
    ) -> agent_handler_pb2.HeartbeatResponse:
        """Process a heartbeat from a registered SDK agent.

        Args:
            request: HeartbeatRequest with agent_id and timestamp.
            context: gRPC servicer context.

        Returns:
            HeartbeatResponse with acknowledgment.
        """
        updated = self.registry.update_heartbeat(request.agent_id)
        if not updated:
            logger.warning(f"Heartbeat from unknown agent: {request.agent_id}")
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

        Args:
            request: UnregisterAgentRequest with agent_id.
            context: gRPC servicer context.

        Returns:
            UnregisterAgentResponse with success status.
        """
        # Close the GrpcAgentClient connection if it exists
        entry = self.registry.get(request.agent_id)
        if entry and hasattr(entry.manifest.run, "close"):
            close_fn = getattr(entry.manifest.run, "close")
            close_fn()

        removed = self.registry.unregister(request.agent_id)
        if removed:
            logger.info(f"Agent {request.agent_id} unregistered successfully")
        return agent_handler_pb2.UnregisterAgentResponse(
            success=removed,
            error="" if removed else f"Agent {request.agent_id} not found",
        )
