# Building SDKs for New Languages

You want to add Bindu support for Rust, Go, Swift, or another language. Here's what's involved.

## What an SDK Does

An SDK is a thin wrapper — typically 200-400 lines — that hides gRPC from the developer. From their perspective, they call `bindufy(config, handler)` and get a microservice. The SDK handles everything in between.

Concretely, an SDK does four things:

1. **Implements `AgentHandler`** — a gRPC server that receives `HandleMessages` calls from the core and invokes the developer's handler
2. **Calls `BinduService.RegisterAgent`** — a gRPC client that registers the agent with the core
3. **Launches the Python core** — spawns `bindu serve --grpc` as a child process
4. **Exposes `bindufy(config, handler)`** — the developer-facing API that orchestrates all of the above

The proto contract at `proto/agent_handler.proto` is the single source of truth. As long as your SDK speaks the same proto, it works with any version of the core.

## Step 1: Generate gRPC Stubs

Every language has a protoc plugin. Generate client and server stubs from the proto:

| Language | Tool | Command |
|----------|------|---------|
| Rust | `tonic-build` | Add `tonic-build` to `build.rs`, it compiles the proto at build time |
| Go | `protoc-gen-go-grpc` | `protoc --go_out=. --go-grpc_out=. proto/agent_handler.proto` |
| Swift | `grpc-swift` | `protoc --swift_out=. --grpc-swift_out=. proto/agent_handler.proto` |
| C# | `Grpc.Tools` | NuGet package auto-generates from `.proto` in the project |

The generated code gives you typed message classes and service interfaces.

## Step 2: Implement AgentHandler (Server)

The core calls three methods on your SDK. You need to implement them:

**HandleMessages** — the critical one. Receives conversation history, calls the developer's handler, returns the response.

```
Input:  HandleRequest { messages: [ChatMessage{role, content}, ...] }
Output: HandleResponse { content: string, state: string, prompt: string, is_final: bool }
```

Rules:
- If the handler returns a plain string, set `content` to the string and leave `state` empty
- If the handler returns a state transition, set `state` to `"input-required"` or `"auth-required"` and `prompt` to the follow-up question
- If the handler throws, return a gRPC `INTERNAL` error with the error message
- Always set `is_final` to `true` (streaming not yet supported)

**GetCapabilities** — return static info about the SDK.

```
Output: GetCapabilitiesResponse { name, description, version, supports_streaming }
```

**HealthCheck** — return `{healthy: true, message: "OK"}`.

## Step 3: Implement BinduService Client

Your SDK needs to call two methods on the core:

**RegisterAgent** — sends config, skills, and the SDK's callback address.

```
Input: RegisterAgentRequest {
  config_json: string,       // Full config as JSON
  skills: [SkillDefinition], // Skills with raw file content
  grpc_callback_address: string  // e.g., "localhost:50052"
}
Output: RegisterAgentResponse { success, agent_id, did, agent_url, error }
```

The `config_json` is a JSON string matching the Python `bindufy()` config format. This is intentional — the config schema lives in one place (Python), and SDKs just serialize to JSON.

Only the agent-level part of that format is accepted over gRPC: `author`, `name`, `id`, `description`, `version`, `kind`, `deployment` (`url`, `expose`, `protocol_version`, `cors_origins`), `capabilities`, `execution_cost`, `extra_metadata`, `debug_mode`, `debug_level`, `telemetry`, `monitoring`, `num_history_sessions`, `enable_system_message`, `enable_context_based_history`, `documentation_url` and `agent_trust`. Send skills in the request's `skills` field, not in the config. `name` is required.

Two kinds of keys are refused with `INVALID_ARGUMENT`, and the error names them:

- **Core-level keys**: `vault`, `auth`, `storage`, `scheduler`, `sentry`, `tunnel`, any `oltp_*`, `global_webhook_url`, `global_webhook_token`, `negotiation`, `private_skills`, `allowed_dids`, `key_password`, `recreate_keys`. They configure the core process itself, which may serve other agents too, so they come from the core's environment (`AUTH__ENABLED`, `VAULT__ENABLED`, `STORAGE_TYPE`, ...). The core refuses rather than ignores them, so an agent never starts without the auth, key encryption or storage its developer asked for. If your SDK forwards the developer's whole config (the Kotlin SDK does), the developer sees this error and moves those settings to the core.
- **`extra_metadata` keys that name a manifest field** (`id`, `run`, `url`, `global_webhook_url`, `negotiation`, ...), start with `_`, or are longer than 64 characters. The core sets each `extra_metadata` key as an attribute on the agent's manifest, so such a key would overwrite something the core set. Ordinary keys (`team`, `owner`, ...) show up in the agent card's `extra_data`.

Any other unknown key is dropped and its name logged (at most 20 names, each cut to 64 characters). A `config_json` that is not a JSON object, or nests deeper than 32 levels, is refused with `INVALID_ARGUMENT`.

**Heartbeat** — call every 30 seconds to signal liveness.

```
Input: HeartbeatRequest { agent_id, timestamp }
```

**UnregisterAgent** — call on shutdown (SIGINT/SIGTERM) to remove the agent, with a short deadline (the TypeScript SDK uses 2 seconds) so a dead core cannot block your exit.

```
Input: UnregisterAgentRequest { agent_id }
```

Why it matters: while an entry is live, the core refuses the same name from a different author. If your agent restarts under the same author, the core accepts the new registration right away, even from a new callback port, so unregistering is not needed for that. It frees the name promptly for everything else and stops the core from routing tasks to a handler that is gone.

**Known bug: restarting on a shared core.** When your SDK spawns its own core (the default), the core stops with your process and a restart starts clean. When several agents share one long-running core (`bindu serve --grpc` started by hand), a restarted agent re-registers successfully, but its A2A calls fail: the agent's previous HTTP app still holds the agent's port (`address already in use` in the core log) and still points at the old, dead callback. Neither `UnregisterAgent` nor a re-registration stops that app today. Until it is fixed, restart the shared core after restarting an agent, or give each agent its own core.

### Authenticate every call with a bearer token

Port 3774 can create agents, pick their DID key folder and remove any live agent, so the core checks a shared secret. Whoever holds it administers that core: the token says "you may call this port", not "you own this agent". Your SDK owns that secret:

1. **Generate a token on every launch.** Use at least 32 bytes from a cryptographic RNG; a core bound off loopback refuses tokens shorter than 32 characters (the TypeScript SDK does `crypto.randomBytes(32).toString("base64url")`). If `GRPC__TOKEN` is already set in the environment, use that instead: it means the operator runs the core themselves.
2. **Pass it to the core through the environment, never argv.** Set `GRPC__TOKEN=<token>` in the child process's environment. Any local user can read another process's arguments with `ps`; they cannot read its environment.
3. **Send it on every call** as gRPC metadata:

   ```
   authorization: Bearer <token>
   ```

   A missing or wrong token gets `UNAUTHENTICATED` on all three RPCs.
4. **Pin the spawned core to loopback.** Set `GRPC__HOST=127.0.0.1` in the child's environment unless the user already set it. New cores default to loopback anyway; this also protects users on older cores, whose default was `0.0.0.0`.

Compatibility works in both directions. A core without a token ignores the metadata, so a new SDK still works against an old core. A new core on loopback with no token configured accepts calls without metadata, so an old SDK still works locally. Off loopback, a core refuses to start without a token, so an old SDK cannot talk to a networked core until it is upgraded.

**The Kotlin SDK does not send a token yet.** It spawns its core without `GRPC__TOKEN`, so that core runs token-less on loopback (it logs a warning saying so). Your agent works, but any user or process on the same machine can register, heartbeat and unregister agents on that core. On a single-user laptop that is usually fine. On a shared machine, start the core yourself with `GRPC__TOKEN` set and wait for Kotlin SDK support before pointing a Kotlin agent at it: a token-protected core answers the Kotlin SDK with `UNAUTHENTICATED`.

**Errors to handle in RegisterAgent:**

| Status | Meaning |
|---|---|
| `UNAUTHENTICATED` | Wrong or missing token. Tell the user to set `GRPC__TOKEN` to the core's token. |
| `INVALID_ARGUMENT` | The name is missing or not a single folder name: it contains `/`, `\`, control characters or line breaks, is `.`/`..`, is empty, or is longer than 128 characters or 255 UTF-8 bytes. Spaces, punctuation and emoji are fine. |
| `ALREADY_EXISTS` | A live agent (heartbeat in the last 90 seconds) with a *different author* already holds this name or agent ID. The same author re-registers without error. |

## Step 4: Implement Core Launcher

The SDK needs to start the Python core as a child process. The logic:

1. Check if `bindu` CLI is available (pip-installed)
2. If not, check if `uv` is available
3. If not, fall back to `python3 -m bindu.cli`
4. Spawn: `<command> serve --grpc --grpc-port 3774`, with `GRPC__TOKEN` and `GRPC__HOST=127.0.0.1` in the child's environment (see Step 3)
5. If `:3774` already accepts connections before you spawn, do not spawn a second core: register with the one that is running (it needs its own token in `GRPC__TOKEN`). The core turns `SO_REUSEPORT` off, so a second core that binds the *same* address (for example `127.0.0.1:3774` twice) exits instead of sharing it. This is not a full guarantee: on macOS a second core can still bind `0.0.0.0:3774` or `localhost:3774` while another holds `127.0.0.1:3774`, and connections then go to whichever socket matches best. The port check before spawning is what actually prevents the second core.
6. Install SIGINT/SIGTERM handlers before (or right after) you spawn, and kill the child on exit. A signal during startup must not leave a core running: it would hold the port with a token nobody knows, and the next launch would get `UNAUTHENTICATED`.
7. Wait for `:3774` to accept TCP connections (poll every 500ms, timeout 30s). If the child exits first, fail at once with its exit code; do not wait for the timeout.
8. On SIGINT/SIGTERM after registration: call `UnregisterAgent`, then exit

## Step 5: Implement `bindufy()`

Wire everything together in a single function:

```
function bindufy(config, handler):
    skills = read_skill_files(config.skills)
    callback_port = start_agent_handler_server(handler)
    token = env("GRPC__TOKEN") or random_token(32 bytes)
    launch_python_core(grpc_port=3774, env={GRPC__TOKEN: token, GRPC__HOST: "127.0.0.1"})
    wait_for_port(3774)
    result = register_agent(config, skills, callback_address="localhost:{callback_port}",
                            metadata={"authorization": "Bearer " + token})
    start_heartbeat_loop(result.agent_id, token)
    on_signal(SIGINT, SIGTERM): unregister_agent(result.agent_id, token, timeout=2s); exit()
    print("Agent registered! A2A URL: {result.agent_url}")
```

That's the entire SDK. Everything else is type definitions and error handling.

## Skill Loading

Skills are files in the developer's project. The SDK reads them and sends the content in the `RegisterAgent` call:

1. For each skill path in `config.skills`, look for `skill.yaml` or `SKILL.md`
2. Read the file content
3. Parse the name and description (from YAML frontmatter or YAML fields)
4. Send as `SkillDefinition { name, description, tags, raw_content, format }`

The core processes the skill content without needing filesystem access to the SDK's project.

## Testing Your SDK

**Unit test:** Mock the gRPC channel and verify `HandleMessages` correctly invokes the handler and serializes the response.

**Integration test:** Start a real Bindu core with `bindu serve --grpc`, register an agent from your SDK, send an A2A message, and verify the response. The Python E2E tests in `tests/integration/grpc/test_grpc_e2e.py` show exactly this pattern.

**Smoke test:** Run one of the examples end-to-end and `curl` the agent.

## Reference: TypeScript SDK

The TypeScript SDK at `sdks/typescript/` is the reference implementation. Study these files:

| File | What it does | Lines |
|------|-------------|-------|
| `src/index.ts` | `bindufy()` function + skill loader | ~220 |
| `src/server.ts` | AgentHandler gRPC server | ~130 |
| `src/client.ts` | BinduService gRPC client | ~150 |
| `src/auth.ts` | Per-launch token + `authorization` metadata | ~45 |
| `src/core-launcher.ts` | Spawns Python core | ~170 |
| `src/types.ts` | TypeScript interfaces | ~120 |

Total: ~745 lines. That's the entire SDK. Most of that is type definitions and error handling. The core logic is under 300 lines.

## Publishing

Publish to your language's package registry:

| Language | Registry | Package name convention |
|----------|----------|----------------------|
| Rust | crates.io | `bindu-sdk` |
| Go | Go modules | `github.com/getbindu/bindu-sdk-go` |
| Swift | Swift Package Manager | `bindu-sdk` |
| C# | NuGet | `Bindu.Sdk` |

Include the proto file in the package so users don't need to download it separately.
