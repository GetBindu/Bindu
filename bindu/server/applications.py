# |---------------------------------------------------------|
# |                                                         |
# |                 Give Feedback / Get Help                |
# | https://github.com/getbindu/Bindu/issues/new/choose    |
# |                                                         |
# |---------------------------------------------------------|
#
#  Thank you users! We ❤️ you! - 🌻

"""
Bindu Application Server Module.

This module provides the core BinduApplication class - a Starlette-based ASGI application
that serves AI agents following the A2A (Agent-to-Agent) protocol.

"""

from __future__ import annotations as _annotations

import ipaddress
from contextlib import asynccontextmanager
from functools import partial
from typing import Any, AsyncIterator, Callable, Sequence
from urllib.parse import urlparse
from uuid import UUID, uuid4

from rich.markup import escape
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Lifespan, Receive, Scope, Send

from bindu.common.models import (
    AgentManifest,
    TelemetryConfig,
    StorageConfig,
    SchedulerConfig,
    SentryConfig,
)
from bindu.settings import app_settings
from bindu.utils import get_x402_extension_from_capabilities
from bindu.utils.retry import execute_with_retry

from .scheduler.base import Scheduler
from .storage.base import Storage
from .task_manager import TaskManager
from bindu.utils.logging import get_logger

logger = get_logger("bindu.server.applications")

# Constants
UNKNOWN_AUTH_PROVIDER_ERROR = (
    "Unknown authentication provider: '{provider}'. Supported providers: {supported}"
)
TASKMANAGER_NOT_INITIALIZED_ERROR = "TaskManager was not properly initialized."


_LOG_URL_MAX = 200


def _url_for_log(url: str) -> str:
    """Return ``url`` in a form that cannot forge or flood log lines.

    The URL can come from a gRPC registrant's ``deployment.url``. A plain,
    short URL is logged as is; anything with a newline or other unprintable
    character, or longer than ``_LOG_URL_MAX``, is logged as a truncated
    ``repr`` so it stays on one line. Rich markup tags are escaped because
    the console handler renders markup.
    """
    if url.isprintable() and len(url) <= _LOG_URL_MAX:
        return escape(url)
    suffix = "..." if len(url) > _LOG_URL_MAX else ""
    return escape(repr(url[:_LOG_URL_MAX])) + suffix


def _is_loopback_host(host: str | None) -> bool:
    """Return True when ``host`` only accepts connections from this machine.

    Unknown or empty hosts count as non-loopback, so the caller errs on the
    side of the louder warning.
    """
    if not host:
        return False
    host = host.strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class AuthConfigurationError(ValueError):
    """The auth and mTLS settings cannot serve A2A calls."""


def check_auth_mtls_settings() -> None:
    """Refuse auth/mTLS settings that cannot serve A2A calls.

    bindufy calls this before it creates any key, Hydra client or
    certificate, so a refused start leaves nothing behind; the application
    calls it again when it installs its middleware.
    """
    mtls_only = app_settings.mtls.enabled and app_settings.mtls.mode == "mtls"
    if mtls_only and app_settings.auth.enabled:
        # mtls mode skips Hydra, but AUTH__ENABLED=true makes the A2A
        # endpoint demand request.state.user, which only Hydra sets. With
        # auth off the certificate bootstrap has no Hydra credentials, so
        # that is no way out either: only hybrid mode works.
        raise AuthConfigurationError(
            "MTLS__MODE=mtls cannot be combined with AUTH__ENABLED=true: mtls "
            "mode skips the Hydra middleware, so the A2A endpoint would "
            "reject every call with 401. MTLS__MODE=mtls cannot serve "
            "authenticated A2A calls in this release. Use MTLS__MODE=hybrid "
            "with AUTH__ENABLED=true."
        )


class BinduApplication(Starlette):
    """Bindu application class for creating Bindu-compatible servers."""

    def __init__(
        self,
        storage_config: StorageConfig | None = None,
        scheduler_config: SchedulerConfig | None = None,
        manifest: AgentManifest | None = None,
        penguin_id: UUID | None = None,
        url: str = "http://localhost",
        port: int = 3773,
        version: str = "1.0.0",
        description: str | None = None,
        debug: bool = False,
        lifespan: Lifespan | None = None,
        routes: Sequence[Route] | None = None,
        middleware: Sequence[Middleware] | None = None,
        auth_enabled: bool = False,
        telemetry_config: TelemetryConfig | None = None,
        sentry_config: SentryConfig | None = None,
        cors_origins: list[str] | None = None,
        mtls_extension: Any | None = None,
    ):
        """Initialize Bindu application.

        Args:
            storage_config: Storage configuration (will be initialized in lifespan)
            scheduler_config: Scheduler configuration (will be initialized in lifespan)
            manifest: Agent manifest to serve
            penguin_id: Unique server identifier (auto-generated if not provided)
            url: Server URL
            version: Server version
            description: Server description
            debug: Enable debug mode
            lifespan: Optional custom lifespan
            routes: Optional custom routes
            middleware: Optional middleware
            auth_enabled: Enable Hydra OAuth2 authentication middleware
            telemetry_config: Optional telemetry configuration (defaults to disabled)
            sentry_config: Optional Sentry configuration (defaults to disabled)
        """
        # Generate penguin_id if not provided
        if penguin_id is None:
            penguin_id = uuid4()

        # Store configs for lifespan initialization
        self._storage_config = storage_config
        self._scheduler_config = scheduler_config
        self._telemetry_config = telemetry_config or TelemetryConfig()
        self._sentry_config = sentry_config or SentryConfig()
        # Optional mTLS extension; the lifespan starts its renewal loop when
        # set so the cert is re-issued before expiry without the operator
        # having to run a sidecar process.
        self._mtls_extension = mtls_extension
        # Which inbound auth layers are installed. Set by _setup_middleware;
        # read by the startup warning and the agent card's security fields.
        self._hydra_auth_active = False
        self._mtls_auth_active = False
        self._auth_posture_logged = False
        # Decided once at startup from ``self.url`` (see _decide_bind). Until
        # then anonymous list calls are refused.
        self._bind_decided = False
        self._loopback_bind = False
        self._anonymous_list_allowed = False

        # Create default lifespan if none provided
        if lifespan is None:
            lifespan = self._create_default_lifespan(manifest)

        # Setup middleware chain
        x402_ext = get_x402_extension_from_capabilities(manifest)
        payment_requirements_for_middleware = None
        if x402_ext:
            # Type narrowing: if x402_ext exists, manifest must exist
            assert manifest is not None
            payment_requirements_for_middleware = self._create_payment_requirements(
                x402_ext, manifest, resource_suffix="/"
            )

        # Type narrowing: manifest should exist for middleware setup
        assert manifest is not None
        middleware_list = self._setup_middleware(
            middleware,
            x402_ext,
            payment_requirements_for_middleware,
            manifest,
            auth_enabled,
            cors_origins,
        )

        super().__init__(
            debug=debug,
            routes=routes,
            middleware=middleware_list if middleware_list else None,
            lifespan=lifespan,
        )

        # Log the auth posture once at startup, whichever lifespan runs.
        # Wrapping the router's normalized lifespan covers a caller-supplied
        # ``lifespan=`` too, and runs after bindufy may have swapped
        # ``self.url`` for a tunnel URL.
        self._wrap_lifespan_with_auth_posture()

        self.penguin_id = penguin_id
        self.url = url
        self.version = version
        self.description = description
        self.manifest = manifest
        self.default_input_modes = ["application/json"]
        self.task_manager: TaskManager | None = None
        self._storage: Storage | None = None
        self._scheduler: Scheduler | None = None
        self._agent_card_json_schema: bytes | None = None
        self._private_agent_card_json_schema: bytes | None = None
        self._x402_ext = x402_ext
        self._payment_session_manager = None
        self._payment_requirements = None
        self._paywall_config = None

        # Initialize payment session manager and payment config if x402 enabled
        if x402_ext and payment_requirements_for_middleware:
            self._setup_payment_session_manager(
                manifest, payment_requirements_for_middleware
            )

        # In-memory not a good practice, but for development purposes
        # in production, use a database or redis
        self.payment_sessions: dict[str, dict[str, Any]] = {}

        # Register all routes
        self._register_routes()

    def _register_routes(self) -> None:
        """Register all application routes."""
        from .endpoints import (
            agent_card_endpoint,
            agent_run_endpoint,
            did_resolve_endpoint,
            negotiation_endpoint,
            skill_detail_endpoint,
            skill_documentation_endpoint,
            skills_list_endpoint,
            metrics_endpoint,
        )

        # Add health endpoint import
        from .endpoints.health import health_endpoint

        # Protocol endpoints
        self._add_route(
            "/.well-known/agent.json",
            agent_card_endpoint,
            ["HEAD", "GET", "OPTIONS"],
            with_app=True,
        )

        # Private agent card — same shape, includes `private_skills`, gated
        # by Hydra middleware + the manifest's `allowed_dids` allowlist.
        # Only register when the manifest actually declares a private surface
        # so the route doesn't exist on agents that don't use the feature.
        # Path is deliberately NOT under `/.well-known/*` because the auth
        # middleware treats that glob as public.
        # `getattr` with `or []` keeps this resilient to manifest stubs
        # (tests use Mock(spec=...) snapshots that may pre-date the field).
        if self.manifest and (
            getattr(self.manifest, "private_skills", None)
            or getattr(self.manifest, "allowed_dids", None)
        ):
            from .endpoints import private_agent_card_endpoint

            self._add_route(
                "/agent/private.json",
                private_agent_card_endpoint,
                ["HEAD", "GET", "OPTIONS"],
                with_app=True,
            )

        # Root endpoint - redirect GET to agent card, POST for A2A protocol
        from starlette.responses import RedirectResponse

        async def root_redirect(app: BinduApplication, request: Request) -> Response:
            """Redirect root GET requests to agent card."""
            return RedirectResponse(url="/.well-known/agent.json", status_code=302)

        self._add_route("/", root_redirect, ["GET"], with_app=True)
        self._add_route("/", agent_run_endpoint, ["POST"], with_app=True)

        # DID endpoints
        self._add_route(
            "/did/resolve", did_resolve_endpoint, ["GET", "POST"], with_app=True
        )

        # Skills endpoints
        self._add_route(
            "/agent/skills",
            skills_list_endpoint,
            ["GET"],
            with_app=True,
        )
        self._add_route(
            "/agent/skills/{skill_id}",
            skill_detail_endpoint,
            ["GET"],
            with_app=True,
        )
        self._add_route(
            "/agent/skills/{skill_id}/documentation",
            skill_documentation_endpoint,
            ["GET"],
            with_app=True,
        )
        # Register health endpoint (backward-compat, always ready=True)
        self._add_route("/health", health_endpoint, ["GET"], with_app=True)

        # Register metrics endpoint
        self._add_route("/metrics", metrics_endpoint, ["GET"], with_app=True)

        # Negotiation endpoint
        self._add_route(
            "/agent/negotiation",
            negotiation_endpoint,
            ["POST"],
            with_app=True,
        )

        if self._x402_ext:
            self._register_payment_endpoints()

    def _register_payment_endpoints(self) -> None:
        """Register payment session endpoints."""
        from .endpoints import (
            payment_capture_endpoint,
            payment_status_endpoint,
            start_payment_session_endpoint,
        )

        self._add_route(
            "/api/start-payment-session",
            start_payment_session_endpoint,
            ["POST"],
            with_app=True,
        )
        self._add_route(
            "/payment-capture",
            payment_capture_endpoint,
            ["GET"],
            with_app=True,
        )
        self._add_route(
            "/api/payment-status/{session_id}",
            payment_status_endpoint,
            ["GET"],
            with_app=True,
        )

    def _add_route(
        self,
        path: str,
        endpoint: Callable,
        methods: list[str],
        with_app: bool = False,
    ) -> None:
        """Add a route with appropriate wrapper.

        Args:
            path: Route path
            endpoint: Endpoint function
            methods: HTTP methods
            with_app: Pass app instance to endpoint
        """
        if with_app:
            handler = partial(self._wrap_with_app, endpoint)
        else:
            handler = endpoint

        self.router.add_route(path, handler, methods=methods)

    async def _wrap_with_app(self, endpoint: Callable, request: Request) -> Response:
        """Wrap endpoint that requires app instance."""
        return await endpoint(self, request)

    def _create_default_lifespan(
        self,
        manifest: AgentManifest | None,
    ) -> Lifespan:
        """Create default Lifespan that manages storage, scheduler, TaskManager lifecycle and observability."""

        @asynccontextmanager
        async def lifespan(app: BinduApplication) -> AsyncIterator[None]:
            # Initialize storage in the correct event loop
            logger.info("🔧 Initializing storage...")
            from .storage.factory import create_storage

            # Override settings if storage_config is provided
            if self._storage_config:
                if (
                    self._storage_config.type == "postgres"
                    and self._storage_config.database_url
                ):
                    app_settings.storage.backend = "postgres"
                    app_settings.storage.postgres_url = (
                        self._storage_config.database_url
                    )
                    app_settings.storage.run_migrations_on_startup = getattr(
                        self._storage_config, "run_migrations_on_startup", False
                    )
                elif self._storage_config.type == "memory":
                    app_settings.storage.backend = "memory"

            # Retry storage initialization for transient connection failures
            # Type narrowing: manifest should exist at this point
            assert self.manifest is not None
            storage = await execute_with_retry(
                create_storage,
                max_attempts=app_settings.retry.storage_max_attempts,
                min_wait=app_settings.retry.storage_min_wait,
                max_wait=app_settings.retry.storage_max_wait,
                did=self.manifest.did_extension.did,
            )
            app._storage = storage
            logger.info(f"✅ Storage initialized: {type(storage).__name__}")

            # Initialize scheduler
            logger.info("🔧 Initializing scheduler...")
            from .scheduler.factory import create_scheduler

            # Retry scheduler initialization for transient connection failures
            scheduler = await execute_with_retry(
                create_scheduler,
                self._scheduler_config,
                max_attempts=app_settings.retry.scheduler_max_attempts,
                min_wait=app_settings.retry.scheduler_min_wait,
                max_wait=app_settings.retry.scheduler_max_wait,
            )
            app._scheduler = scheduler
            logger.info(f"✅ Scheduler initialized: {type(scheduler).__name__}")

            # Setup observability if enabled
            if self._telemetry_config.enabled:
                self._setup_observability()

            # Initialize Sentry error tracking
            # Override settings if sentry_config is provided
            if self._sentry_config.enabled:
                logger.info("🔧 Initializing Sentry...")
                # Override app_settings with config values
                if self._sentry_config.dsn:
                    self._apply_sentry_config(self._sentry_config)
                self._initialize_sentry()
            else:
                # Try to initialize from environment variables
                self._initialize_sentry(source="environment variables")

            # Start payment session manager cleanup task if x402 enabled
            if app._payment_session_manager:
                await app._payment_session_manager.start_cleanup_task()

            # Start the mTLS renewal loop if configured. Spawned here (vs in
            # bindufy) so it runs inside uvicorn's event loop and gets clean
            # cancellation on app shutdown.
            import asyncio as _asyncio

            renewal_task: _asyncio.Task | None = None
            if self._mtls_extension is not None:
                renewal_task = _asyncio.create_task(
                    self._mtls_extension.run_renewal_loop(),
                    name="mtls-renewal-loop",
                )

            try:
                # Start TaskManager
                if manifest:
                    logger.info("🔧 Starting TaskManager...")
                    task_manager = TaskManager(
                        scheduler=scheduler,
                        storage=storage,
                        manifest=manifest,
                        anonymous_list_allowed=app._anonymous_list_allowed,
                    )
                    async with task_manager:
                        app.task_manager = task_manager
                        logger.info("✅ TaskManager started")
                        yield
                    logger.info("🛑 TaskManager stopped")
                else:
                    yield
            finally:
                if renewal_task is not None:
                    renewal_task.cancel()
                    try:
                        await renewal_task
                    except _asyncio.CancelledError:
                        pass
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("mTLS renewal task exited with: %s", exc)

            # Stop payment session manager cleanup task
            if app._payment_session_manager:
                await app._payment_session_manager.stop_cleanup_task()

            # Cleanup storage
            logger.info("🧹 Cleaning up storage...")
            from .storage.factory import close_storage

            await close_storage(storage)
            logger.info("✅ Storage cleanup complete")

        return lifespan

    def _apply_sentry_config(self, config: SentryConfig) -> None:
        """Apply Sentry configuration to app settings.

        Args:
            config: Sentry configuration to apply

        Note:
            This method should only be called after verifying config.dsn is not None
        """
        app_settings.sentry.enabled = True
        # Type narrowing: dsn is checked before calling this method (line 361)
        assert config.dsn is not None, "Sentry DSN must be provided"
        app_settings.sentry.dsn = config.dsn
        app_settings.sentry.environment = config.environment
        if config.release:
            app_settings.sentry.release = config.release
        app_settings.sentry.traces_sample_rate = config.traces_sample_rate
        app_settings.sentry.profiles_sample_rate = config.profiles_sample_rate
        app_settings.sentry.enable_tracing = config.enable_tracing
        app_settings.sentry.send_default_pii = config.send_default_pii
        app_settings.sentry.debug = config.debug

    def _initialize_sentry(self, source: str = "") -> None:
        """Initialize Sentry error tracking.

        Args:
            source: Optional source description for logging (e.g., 'environment variables')
        """
        from bindu.observability import init_sentry

        sentry_initialized = init_sentry()
        if sentry_initialized:
            source_msg = f" from {source}" if source else " successfully"
            logger.info(f"✅ Sentry initialized{source_msg}")
        else:
            logger.debug("Sentry not initialized (disabled or not configured)")

    def _setup_observability(self) -> None:
        """Set up OpenTelemetry observability."""
        from bindu.observability import setup as setup_observability

        config = self._telemetry_config
        try:
            setup_observability(
                oltp_endpoint=config.endpoint,
                oltp_service_name=config.service_name,
                oltp_headers=config.headers,
                verbose_logging=config.verbose_logging,
                service_version=config.service_version,
                deployment_environment=config.deployment_environment,
                batch_max_queue_size=config.batch_max_queue_size,
                batch_schedule_delay_millis=config.batch_schedule_delay_millis,
                batch_max_export_batch_size=config.batch_max_export_batch_size,
                batch_export_timeout_millis=config.batch_export_timeout_millis,
            )
            if config.verbose_logging:
                logger.info(
                    "OpenInference telemetry initialized in lifespan",
                    endpoint=config.endpoint or "console",
                    service_name=config.service_name or "bindu-agent",
                )
        except Exception as exc:
            logger.warning("OpenInference telemetry setup failed", error=str(exc))

    def _create_payment_requirements(
        self,
        x402_ext: Any,
        manifest: AgentManifest,
        resource_suffix: str = "/",
    ) -> list[Any] | None:
        """Create payment requirements for X402 extension.

        Args:
            x402_ext: X402 extension instance
            manifest: Agent manifest
            resource_suffix: Suffix to append to manifest URL for resource path

        Returns:
            List of PaymentRequirements or None
        """
        if not x402_ext:
            return None

        from x402 import PaymentRequirements
        from x402.mechanisms.evm.exact import ExactEvmServerScheme
        from x402.schemas.base import AssetAmount

        # `resource_suffix` is preserved as a no-op parameter for callers — in
        # x402 v2 the resource URL no longer lives on each PaymentRequirements
        # entry; it moves to the `resource` field on the PaymentRequired wrapper
        # built per response (see endpoints/payment_sessions.py). We accept and
        # ignore the argument to keep the call site stable.
        del resource_suffix  # not used in v2 requirements shape

        # Bindu's user-facing config uses friendly network names like
        # "base-sepolia". x402 v2 internally keys everything off CAIP-2 strings
        # ("eip155:84532") — parse_price raises ValueError on anything else.
        # We translate at this boundary so the user config stays friendly.
        builtin_friendly_to_caip2 = {
            "base-sepolia": "eip155:84532",
            "base": "eip155:8453",
            "base-mainnet": "eip155:8453",
            "ethereum": "eip155:1",
            "ethereum-mainnet": "eip155:1",
            "ethereum-sepolia": "eip155:11155111",
        }
        # Merge operator-supplied networks. The agent config keeps using the
        # friendly key; the CAIP-2 it resolves to is whatever the operator
        # declared. Built-ins win on collision, on purpose — operators
        # shouldn't accidentally re-route base-sepolia to a custom chain.
        extra_networks = app_settings.x402.extra_networks
        friendly_to_caip2 = {
            **{name: cfg.caip2 for name, cfg in extra_networks.items()},
            **builtin_friendly_to_caip2,
        }

        def _normalize_network(name: str) -> str:
            return friendly_to_caip2.get(name, name)

        # When multiple payment options are configured on the extension, create a
        # PaymentRequirements entry for each one. Otherwise, fall back to the
        # single amount/network configuration for backward compatibility.
        payment_requirements: list[PaymentRequirements] = []

        # Shared parser — converts user-friendly Money ("$0.10", 0.10) into
        # atomic-unit AssetAmount with the right asset address + EIP-712 domain.
        # Replaces v1's free function `process_price_to_atomic_amount`.
        scheme = ExactEvmServerScheme()

        # Teach the scheme about every operator-configured EVM network. Without
        # this the SDK's default money parser only knows Base mainnet/sepolia
        # USDC and raises on anything else. The MoneyParser contract from
        # x402.mechanisms.evm.exact.server: ``(float, str) -> AssetAmount | None``.
        # Returning None falls through to the next parser, so each parser only
        # claims requests for its specific CAIP-2.
        caip2_to_extra = {cfg.caip2: cfg for cfg in extra_networks.values()}
        for extra_caip2, extra_cfg in caip2_to_extra.items():

            def _parser(
                decimal_amount: float,
                network_str: str,
                _cfg: Any = extra_cfg,
                _caip2: str = extra_caip2,
            ) -> AssetAmount | None:
                if network_str != _caip2:
                    return None
                # Scale the user-facing decimal price into atomic units of the
                # configured ERC-20. Round to the nearest atomic unit — agents
                # typically charge in cents, so sub-unit rounding loss is
                # bounded by the asset's decimals (6 for USDC = $0.000001).
                atomic = round(decimal_amount * (10**_cfg.asset_decimals))
                return AssetAmount(
                    amount=str(atomic),
                    asset=_cfg.asset,
                    extra={
                        "name": _cfg.asset_name,
                        "version": _cfg.asset_eip712_version,
                    },
                )

            scheme.register_money_parser(_parser)

        options: list[dict[str, Any]]
        if getattr(x402_ext, "payment_options", None):
            options = list(x402_ext.payment_options)
        else:
            options = [
                {
                    "amount": x402_ext.amount,
                    "network": x402_ext.network,
                    "pay_to_address": x402_ext.pay_to_address,
                }
            ]

        for opt in options:
            amount = opt.get("amount")
            raw_network = opt.get("network") or app_settings.x402.default_network
            network = _normalize_network(raw_network)
            pay_to_address = opt.get("pay_to_address") or x402_ext.pay_to_address

            assert amount is not None, "Payment amount is required"
            asset_amount = scheme.parse_price(amount, network)

            payment_requirements.append(
                PaymentRequirements(
                    scheme="exact",
                    network=network,
                    asset=asset_amount.asset,
                    amount=asset_amount.amount,
                    pay_to=pay_to_address,
                    max_timeout_seconds=60,
                    extra=asset_amount.extra or {},
                )
            )

        return payment_requirements

    def _setup_middleware(
        self,
        middleware: Sequence[Middleware] | None,
        x402_ext: Any,
        payment_requirements: list[Any] | None,
        manifest: AgentManifest,
        auth_enabled: bool,
        cors_origins: list[str] | None = None,
    ) -> list[Middleware]:
        """Set up middleware chain with CORS, X402 and Hydra middleware.

        Args:
            middleware: Custom middleware to include
            x402_ext: X402 extension instance
            payment_requirements: Payment requirements for X402
            manifest: Agent manifest
            auth_enabled: Whether authentication is enabled
            cors_origins: List of allowed CORS origins

        Returns:
            List of configured middleware
        """
        middleware_list = list(middleware) if middleware else []

        # Add CORS middleware if origins are specified
        # Add Rate Limiting middleware if enabled
        if getattr(app_settings, "rate_limit_enabled", False):
            from .middleware.rate_limit import RateLimitMiddleware

            logger.info(
                f"Rate limiting enabled: {app_settings.rate_limit_requests_per_minute} req/min"
            )

            rate_limit_middleware = Middleware(
                RateLimitMiddleware,
                requests_per_minute=app_settings.rate_limit_requests_per_minute,
            )

            # Insert after CORS (if exists), otherwise at start
            insert_position = 1 if cors_origins else 0
            middleware_list.insert(insert_position, rate_limit_middleware)
    
        if cors_origins:
            from starlette.middleware.cors import CORSMiddleware

            logger.info(f"CORS middleware enabled for origins: {cors_origins}")
            cors_middleware = Middleware(
                CORSMiddleware,  # type: ignore[arg-type]
                allow_origins=cors_origins,
                allow_credentials=True,
                allow_methods=["*"],
                allow_headers=["*"],
                expose_headers=["*"],
            )
            # CORS must be first in middleware chain
            middleware_list.insert(0, cors_middleware)
            logger.info("CORS middleware added to position 0 in middleware chain")

        # Add X402 middleware if configured
        if x402_ext and payment_requirements:
            from x402.http import FacilitatorConfig, HTTPFacilitatorClient
            from x402.mechanisms.evm.exact import register_exact_evm_server
            from x402.server import x402ResourceServer

            from .middleware import X402Middleware
            from .middleware.x402.nonce_store import make_nonce_store

            logger.info(
                f"X402 payment middleware enabled: "
                f"{x402_ext.amount} {x402_ext.token} on {x402_ext.network})"
            )

            # Build the v2 ResourceServer once at app construction. The server
            # owns the facilitator client and the registered scheme(s); the
            # middleware just calls `verify_payment(...)` on it per request.
            facilitator_client = HTTPFacilitatorClient(
                FacilitatorConfig(url=app_settings.x402.facilitator_url)
            )
            resource_server = x402ResourceServer(facilitator_client)
            # Register exact-EVM for every network we publish requirements
            # for. The SDK helper attaches a fresh `ExactEvmServerScheme`
            # to each network — keeps the scheme map honest about what's
            # actually supported (vs a wildcard `eip155:*`).
            networks = sorted({req.network for req in payment_requirements})
            register_exact_evm_server(resource_server, networks)
            resource_server.initialize()

            # Nonce store backs replay-prevention. Redis when configured;
            # in-memory fallback for single-process / test deployments.
            nonce_store = make_nonce_store(app_settings.scheduler.redis_url)

            x402_middleware = Middleware(
                X402Middleware,  # type: ignore[arg-type]
                manifest=manifest,
                resource_server=resource_server,
                x402_ext=x402_ext,
                payment_requirements=payment_requirements,
                nonce_store=nonce_store,
            )
            middleware_list.append(x402_middleware)

        # Install mTLS first so the peer DID is on scope before Hydra checks
        # the token's client_id against it. In mtls-only mode this is the sole
        # auth layer; in hybrid mode both run; off/disabled is a no-op.
        mtls_runs = app_settings.mtls.enabled and app_settings.mtls.mode != "off"
        self._mtls_auth_active = mtls_runs
        if mtls_runs:
            from .middleware.auth import MTLSMiddleware

            logger.info("mTLS middleware enabled (mode=%s)", app_settings.mtls.mode)
            mtls_middleware = Middleware(MTLSMiddleware, mtls_config=app_settings.mtls)  # type: ignore[arg-type]
            middleware_list.append(mtls_middleware)

        # Add authentication middleware if requested or globally enabled
        # (previous behavior required both flags; we now treat settings as authoritative
        # so that enabling auth via config always installs the middleware).
        # In mtls-only mode we skip Hydra: the cert is the credential.
        hydra_skipped = mtls_runs and app_settings.mtls.mode == "mtls"
        if auth_enabled and not app_settings.auth.enabled:
            # The A2A endpoint reads the caller from request.state.user only
            # when AUTH__ENABLED is true. Installing Hydra without it would
            # check tokens, then file every caller's tasks under one anonymous
            # owner while the agent card advertises OAuth2.
            raise AuthConfigurationError(
                "BinduApplication(auth_enabled=True) requires AUTH__ENABLED=true. "
                "Without it the A2A endpoint ignores the token's client_id, so "
                "authenticated callers would share one anonymous task namespace. "
                "Set AUTH__ENABLED=true, or pass auth_enabled=False."
            )
        check_auth_mtls_settings()
        if (auth_enabled or app_settings.auth.enabled) and not hydra_skipped:
            if app_settings.auth.enabled:
                # ensure config value drives logging
                logger.info("Authentication middleware enabled")
            auth_middleware = self._create_auth_middleware()
            # Add auth middleware after CORS and X402
            middleware_list.append(auth_middleware)
            self._hydra_auth_active = True
        elif hydra_skipped:
            logger.info("mTLS-only mode — skipping Hydra auth middleware")

        # Add metrics middleware (should be last to capture all requests)
        from .middleware import MetricsMiddleware

        metrics_middleware = Middleware(MetricsMiddleware)  # type: ignore[arg-type]
        middleware_list.append(metrics_middleware)
        logger.info("Metrics middleware enabled for Prometheus monitoring")

        return middleware_list

    def _wrap_lifespan_with_auth_posture(self) -> None:
        """Make the router's lifespan log the auth posture before startup."""
        inner = self.router.lifespan_context

        @asynccontextmanager
        async def lifespan_with_auth_posture(app: Any) -> AsyncIterator[Any]:
            # Logging decides the bind first, so the TaskManager the inner
            # lifespan builds sees the final anonymous-list decision.
            self._log_auth_posture()
            async with inner(app) as state:
                yield state

        self.router.lifespan_context = lifespan_with_auth_posture

    @property
    def _caller_identity_active(self) -> bool:
        """True when Hydra gives each caller an owner for tasks and contexts.

        The A2A endpoint derives ``caller_did`` from the Hydra token's
        ``client_id``, and only when ``AUTH__ENABLED`` is true. mTLS does not
        feed it: the peer DID is never read for row ownership.
        """
        return self._hydra_auth_active and app_settings.auth.enabled

    def _decide_bind(self) -> None:
        """Decide once whether this agent is bound to loopback.

        Runs at startup, after bindufy may have swapped ``self.url`` for a
        tunnel URL. The answer comes from the configured URL only, never from
        a request's ``Host`` or forwarded headers, which the caller controls.
        An unknown or malformed host counts as not loopback.
        """
        if self._bind_decided:
            return
        self._bind_decided = True

        url = getattr(self, "url", None) or ""
        try:
            host = urlparse(url).hostname
        except ValueError:
            host = None
        self._loopback_bind = _is_loopback_host(host)
        self._anonymous_list_allowed = (
            self._loopback_bind or app_settings.auth.allow_anonymous_list
        )

    def _log_auth_posture(self) -> None:
        """Log once at startup when callers get no per-caller identity.

        Without Hydra every caller is anonymous and they share one
        task/context namespace. That is a supported posture (local
        development, public pay-per-call x402 agents), so the server still
        starts. The line is informational on a loopback bind and a warning on
        anything else, where anonymous list calls are refused unless
        ``AUTH__ALLOW_ANONYMOUS_LIST`` is set.
        """
        self._decide_bind()
        if self._auth_posture_logged:
            return
        self._auth_posture_logged = True

        if self._caller_identity_active:
            return

        url = _url_for_log(getattr(self, "url", None) or "")

        mtls_note = (
            " mTLS is on: it authenticates the transport but does not separate "
            "callers' tasks."
            if self._mtls_auth_active
            else ""
        )

        # The fix must work when followed: mtls mode skips Hydra, so turning
        # auth on there alone would reject every call (check_auth_mtls_settings
        # refuses it).
        if self._mtls_auth_active and app_settings.mtls.mode == "mtls":
            fix = "Set MTLS__MODE=hybrid together with AUTH__ENABLED=true"
        else:
            fix = "Set AUTH__ENABLED=true"

        if self._loopback_bind:
            logger.info(
                f"No per-caller identity (Hydra auth is off) on loopback {url}. "
                "Every caller is anonymous and shares one task/context "
                f"namespace.{mtls_note} tasks/list and contexts/list work here "
                "because the bind is loopback; on any other bind they are "
                "refused to anonymous callers unless "
                "AUTH__ALLOW_ANONYMOUS_LIST=true. Loopback is not a security "
                "boundary: a web page open in your browser can send requests "
                "to this port, and a tunnel or reverse proxy you run yourself "
                f"(ngrok, cloudflared, ssh -R) is not detected. {fix} before "
                "anyone else can reach this agent. See docs/AUTHENTICATION.md."
            )
            return

        if app_settings.auth.allow_anonymous_list:
            lists = (
                "AUTH__ALLOW_ANONYMOUS_LIST=true is set, so tasks/list and "
                "contexts/list return every caller's rows."
            )
        else:
            lists = (
                "Anonymous tasks/list and contexts/list calls are refused "
                "(AUTH__ALLOW_ANONYMOUS_LIST=true would return every caller's "
                "rows)."
            )
        logger.warning(
            "SECURITY: no per-caller identity (Hydra auth is off) and this "
            f"agent is reachable beyond loopback at {url or '<unknown host>'}."
            f"{mtls_note} Anyone who can reach it can run the agent, and "
            "anyone who knows a task or context id can read, cancel or clear "
            f"it, whoever created it. {lists} x402 payment gates running the "
            f"agent, not reading tasks. {fix} so "
            "each caller gets an owner identity and the task and context point "
            "and list operations are scoped to it. See docs/AUTHENTICATION.md."
        )

    def _create_auth_middleware(self) -> Middleware:
        """Create authentication middleware based on provider.

        Returns:
            Configured auth middleware

        Raises:
            ValueError: If authentication provider is unknown
        """
        from .middleware.auth import HydraMiddleware

        provider = app_settings.auth.provider.lower()

        if provider == "hydra":
            logger.info("Hydra OAuth2 authentication enabled")
            return Middleware(HydraMiddleware, auth_config=app_settings.hydra)  # type: ignore[arg-type]
        else:
            logger.error(f"Unknown authentication provider: {provider}")
            raise ValueError(
                UNKNOWN_AUTH_PROVIDER_ERROR.format(provider=provider, supported="hydra")
            )

    def _setup_payment_session_manager(
        self,
        manifest: AgentManifest,
        payment_requirements_for_middleware: list[Any],
    ) -> None:
        """Initialize payment session manager and related configuration.

        Args:
            manifest: Agent manifest
            payment_requirements_for_middleware: Payment requirements from middleware setup
        """
        from bindu.server.middleware.x402.payment_session_manager import (
            PaymentSessionManager,
        )

        # v2 ships two PaywallConfig shapes: the lean schemas TypedDict and
        # the http.types dataclass that PaywallProvider.generate_html
        # consumes. We need the dataclass — using the TypedDict here works
        # at runtime via duck-typing but fails the type check.
        from x402.http import PaywallConfig

        self._payment_session_manager = PaymentSessionManager()

        # In x402 v2 the resource URL no longer lives on PaymentRequirements
        # (it's set per-response on the PaymentRequired wrapper), so the
        # middleware and the endpoint share the same requirements list.
        self._payment_requirements = list(payment_requirements_for_middleware)

        # The v1 `cdp_client_key` field is gone — Coinbase has rotated their
        # paywall away from that pattern. v2 PaywallConfig keeps app branding
        # plus testnet / current_url for the SDK's runtime template.
        self._paywall_config = PaywallConfig(
            app_name=f"{manifest.name} - x402 Payment",
            app_logo="/assets/light.svg",
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle ASGI requests with TaskManager validation.

        Health, readiness, and metrics endpoints are exempt from the startup
        gate so that Kubernetes (and other orchestrators) can probe the pod
        while storage/scheduler initialisation is still in progress.
        """
        if scope["type"] == "http" and (
            self.task_manager is None or not self.task_manager.is_running
        ):
            path = scope.get("path", "")
            # Allow observability and probe endpoints through before full startup
            if path not in ("/health", "/healthz", "/metrics"):
                raise RuntimeError(TASKMANAGER_NOT_INITIALIZED_ERROR)
        await super().__call__(scope, receive, send)
