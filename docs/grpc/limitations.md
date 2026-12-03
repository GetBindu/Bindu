# Limitations

Honest accounting of what doesn't work yet and what trade-offs we made.

## Streaming Responses

**Status: Not implemented**

The proto defines `HandleMessagesStream` — a server-side streaming RPC where the SDK yields response chunks incrementally. But `GrpcAgentClient` doesn't call it. Remote agents can only return complete responses.

**What this means in practice:**

You're building a TypeScript agent with GPT-4o. In a Python agent, you could stream tokens back to the user as they're generated — they see the response forming word by word. With a gRPC agent, the user waits for the entire response, then sees it all at once.

For short answers (< 2 seconds), this doesn't matter. For long responses (analysis, code generation, research), the UX is noticeably worse.

**Workaround:** Return complete responses. Most agents do this anyway — the streaming gap only matters for chat-like interfaces where perceived latency matters.

**What needs to happen:**
1. Add `stream_messages()` method to `GrpcAgentClient`
2. Wire it into `ManifestWorker` for streaming task execution
3. Update SDK `AgentHandler` to support streaming handlers
4. Add E2E tests for streaming round-trips

## No TLS, and whoever can call port 3774 runs the core

gRPC connections use `grpc.insecure_channel`. Traffic between the core and SDK is unencrypted, and port 3774 has no mTLS wired yet.

**Treat the registration port as an admin port.** Anyone who can call it can register an agent under any name (and so pick which DID key folder it uses), heartbeat any agent, and unregister any agent. The core does not know which caller "owns" which agent: author, name and agent ID are all chosen by the caller and visible in the agent card, so they can be copied. Earlier versions of this page said there was no network exposure. That was wrong: the core used to bind `0.0.0.0:3774` with no authentication. Here is what decides who can call the port now:

**What a registrant can still make the core do, by design.** Registering an agent is an administrator action, so these are features, not leaks, but know them before you hand out the token: start an HTTP listener on any host and unprivileged port the core can bind, through `deployment.url` (including `0.0.0.0`); turn on push notifications so the operator's global webhook (`WEBHOOK_URL`, with `WEBHOOK_TOKEN`) receives that agent's task events; turn on negotiation so the operator's `OPENROUTER_API_KEY` pays for that agent's embedding calls (the key only ever goes to OpenRouter); and, with `execution_cost`, make the core call the x402 facilitator (`X402__FACILITATOR_URL`) while it registers the agent. A caller can also **delay other registrations**: a core runs only a few registrations at once (half its gRPC workers, plus a few waiting up to 2 seconds), so a caller that keeps sending registrations makes everyone else's get `RESOURCE_EXHAUSTED`. The TypeScript SDK retries for about 30 seconds, but a caller that keeps the core busy longer than that stops new agents from starting. Heartbeats and unregistrations are not affected.

| Layer | What it does |
|---|---|
| Loopback bind | `GRPC__HOST` defaults to `127.0.0.1`. Other machines cannot connect at all. |
| Bearer token | With `GRPC__TOKEN` set, every call (`RegisterAgent`, `Heartbeat`, `UnregisterAgent`) must send `authorization: Bearer <token>`, or it gets `UNAUTHENTICATED`. The TypeScript SDK generates a fresh 43-character token on every launch and passes it to the core it spawns, so you configure nothing. Everyone who holds the token is an administrator of that core. |
| No token on loopback | If you start the core yourself on loopback without `GRPC__TOKEN`, any user or process on the machine can call it. The core logs a warning at startup that says so. On a shared machine, set a token. |
| Fail-closed startup | Off loopback, the core refuses to start without a token of at least 32 characters (surrounding whitespace is ignored; a blank token counts as none). `GRPC__ALLOW_INSECURE=1` lets it start with no token at all and logs a loud warning; use it only on a network you fully control. |
| Config allowlist | `RegisterAgent` accepts only the config keys an SDK needs (name, author, description, version, deployment URL, capabilities, execution cost, and similar). A registration that sets core-level keys (`vault`, `auth`, `storage`, `scheduler`, `sentry`, `oltp_*`, `global_webhook_*`, `negotiation`, `private_skills`, ...) is refused with `INVALID_ARGUMENT`, and the error names the core environment setting for each, or says it is not available for SDK agents. `extra_metadata` stays plain data in the agent card. Other unknown keys are dropped and logged. <!-- pragma: allowlist secret --> |
| Name validation | The agent name must be a single folder name under `.bindu/agents/`: no `/`, `\`, `..`, control characters or line breaks, at most 128 characters and 255 bytes. Anything else gets `INVALID_ARGUMENT` before a directory is created. |
| Name collisions | While an agent is live (a heartbeat in the last 90 seconds), a registration with the same name or agent ID and a *different* author gets `ALREADY_EXISTS`. The same author can re-register at once, also from a new callback port, which is what a restarted SDK does. This stops two different agents from sharing a key folder by accident. It does not stop a caller who copies the author, or who unregisters the agent first. |

**Why it's okay for now:** the SDK spawns the core as a child process on the same machine, bound to loopback, with a per-launch token that only it knows. Nothing leaves the host, and no other local user can call the core.

**When it matters:**

- You run one core for several agents (`bindu serve --grpc` by hand). Every SDK that connects needs the token, and every one of them can unregister the others. Run one core per trust boundary.
- You run the core and SDK on different machines. Set the same `GRPC__TOKEN` on both sides and bind `GRPC__HOST` to a private interface. The token still crosses the wire in plaintext, so keep that link on a private network or a VPN until TLS/mTLS lands.
- You stop an agent and someone else registers its name. Once the old entry is gone (unregistered, or no heartbeat for 90 seconds), the name is free, and the new registration uses the same key folder, so it gets the same DID. Per-agent ownership needs a protocol change and is not implemented yet.

**Measured, and staying as they are for now:**

- When an agent is replaced (registered again) or unregistered, tasks still running on its previous HTTP server are lost, and a stream that is still open can delay the replacement by about 10 seconds while that server shuts down.
- An agent that has sent no heartbeat for 90 seconds can be replaced by a different author, even if it is still answering requests.
- Under a flood of valid re-registrations of one name by a token holder, other registrations can fail even with the TypeScript SDK's 30-second retry.

Refused registrations (including name collisions), heartbeats for unknown or replaced agents, ignored config keys and unauthenticated calls are logged at most once per kind every 10 seconds, with a count of the ones in between. Successful registrations and replacements still log a few lines each, so a flood of valid re-registrations from a token holder still grows the log.

## No Automatic Reconnection

If the SDK process crashes mid-execution, the `GrpcAgentClient` doesn't retry. The task fails, and the agent must be re-registered.

**What happens:** ManifestWorker catches the gRPC `UNAVAILABLE` error and marks the task as failed. The user gets an error response. On restart, the SDK calls `RegisterAgent` again. If the SDK spawned its own core (the default), that core died with it, so the restart starts a fresh core and the agent is back.

**On a shared core** (several agents on one long-running `bindu serve --grpc`), the restarted agent registers again under the same author and name: the core first stops the agent's previous HTTP server (bounded wait, so the port is free), then starts the new one pointing at the new callback. `UnregisterAgent` stops the agent's HTTP server too. If the new server cannot start, the agent stays unregistered and its existing keys are kept.

**What would be better:** Automatic reconnection with exponential backoff, so transient failures (SDK restart, brief network blip) recover without re-registration.

## No Connection Pooling

Each `GrpcAgentClient` creates a single gRPC channel. Under high concurrency (many simultaneous tasks), all calls share one channel.

For most agents this is fine — gRPC channels handle multiplexing well. But for agents processing hundreds of concurrent requests, a connection pool would reduce contention.

## No gRPC-Specific Metrics

The `/metrics` endpoint (Prometheus) reports HTTP request metrics but not gRPC call metrics. You can't see HandleMessages latency, error rates, or call counts in the dashboard.

**Workaround:** Check the core's log output, which includes timing information for each handler call.

## No Load Balancing

If you run two instances of the same TypeScript agent, each one registers separately with a different callback address. There's no built-in routing to spread load across instances.

**Workaround:** Use a reverse proxy (like Envoy) in front of the SDK instances, and register the proxy address as the callback.

## Feature Comparison

| Feature | Python Agents | gRPC Agents |
|---------|--------------|-------------|
| Unary responses | works | works |
| Streaming responses | works | **not implemented** |
| DID identity | works | works |
| x402 payments | works | works |
| Skills | works | works |
| State transitions (input-required) | works | works |
| Health checks | works | works |
| Multi-language | Python only | any language |
| File/binary parts | works (raw A2A parts) | **flattened to text** |
| Latency overhead | 0ms | 1-5ms |
| TLS | N/A (in-process) | **not implemented** (loopback + bearer token instead; token holders administer the core) |
| Auto-reconnection | N/A (in-process) | **not implemented** |

The bottom line: gRPC agents have **near-full feature parity** with Python agents for the core functionality (DID, auth, payments, skills). The message contract differs in one important way: Python handlers receive raw A2A messages with `parts` intact (including file bytes), while the gRPC proto `ChatMessage` only carries `{role, content}` strings — so file parts are text-extracted (PDF/txt/docx) or replaced with an `[Unsupported file type: ...]` placeholder at the wire boundary, and messages with no extractable text (e.g. data-part-only) are dropped from the gRPC request. Vision/file agents that need raw bytes must be Python handlers until the proto grows a parts field. The remaining gaps are streaming, security, and resilience — all planned for future releases.
