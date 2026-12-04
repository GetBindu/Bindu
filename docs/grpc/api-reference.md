# API Reference

The complete gRPC contract between SDKs and the Bindu core. Defined in `proto/agent_handler.proto`.

## Services

### BinduService (port 3774)

Lives in the Bindu core. SDKs call this to register and manage agents.

**Authentication.** When the core has `GRPC__TOKEN` set, every BinduService call must carry the metadata `authorization: Bearer <token>`; otherwise it fails with `UNAUTHENTICATED`. The TypeScript SDK generates the token and passes it to the core it spawns, so you only set it yourself when you run the core separately. See [SDK development](sdk-development.md#authenticate-every-call-with-a-bearer-token).

Every caller that gets past this check administers the core: it can register any name, heartbeat any agent and unregister any agent. There is no per-agent ownership. With no token on a loopback core, that means every local user.

#### `RegisterAgent`

The main entry point. SDK sends config + skills, core runs the full bindufy pipeline and returns the agent's identity.

**Request:**
```protobuf
message RegisterAgentRequest {
  string config_json = 1;             // Full config as JSON string
  repeated SkillDefinition skills = 2; // Skills with file content
  string grpc_callback_address = 3;   // SDK's AgentHandler address
}
```

`config_json` matches the Python `bindufy()` config format:
```json
{
  "author": "dev@example.com",
  "name": "my-agent",
  "description": "What it does",
  "deployment": {"url": "http://localhost:3773", "expose": true},
  "execution_cost": {"amount": "1000000", "token": "USDC"}
}
```

Only agent-level keys are accepted (`author`, `name`, `id`, `description`, `version`, `kind`, `deployment`, `capabilities`, `execution_cost`, `extra_metadata`, `debug_mode`, `debug_level`, `telemetry`, `monitoring`, `num_history_sessions`, `enable_system_message`, `enable_context_based_history`, `documentation_url`, `agent_trust`; inside `deployment`: `url`, `expose`, `protocol_version`, `cors_origins`). Core-level keys such as `vault`, `auth`, `storage` or `oltp_endpoint` make the registration fail (the error names the core environment setting to use instead); `extra_metadata` only appears in the agent card; other unknown keys are dropped and logged. The call returns once the agent's HTTP server is serving, or fails if it cannot start. `name` is required. Details: [SDK development](sdk-development.md#step-3-implement-binduservice-client).

**Errors:** `INVALID_ARGUMENT` (unusable name or author, core-level keys, oversized metadata keys or execution_cost fields, config not a JSON object or nested deeper than 32 levels), `ALREADY_EXISTS` (a live agent of a *different author* holds the name or agent ID; the same author re-registers fine), `RESOURCE_EXHAUSTED` (too many registrations in progress after a 2-second wait; retry with backoff), `UNAUTHENTICATED` (token).

**Response:**
```protobuf
message RegisterAgentResponse {
  bool success = 1;
  string agent_id = 2;   // Generated UUID
  string did = 3;         // "did:bindu:author:name:id"
  string agent_url = 4;   // "http://localhost:3773"
  string error = 5;       // Error message if success=false
}
```

**What the core does:** validates config, generates agent ID (SHA256 of author+name), creates Ed25519 DID keys, sets up x402 payments, creates manifest with `GrpcAgentClient` as handler, starts HTTP/A2A server on the configured URL.

#### `Heartbeat`

Keep-alive signal. SDKs send this every 30 seconds.

**Request:**
```protobuf
message HeartbeatRequest {
  string agent_id = 1;
  int64 timestamp = 2;   // Unix timestamp in milliseconds
}
```

**Response:**
```protobuf
message HeartbeatResponse {
  bool acknowledged = 1;      // true if agent_id is registered
  int64 server_timestamp = 2;
}
```

Send the callback address you registered with as metadata `bindu-callback-address`. If the agent is now registered from another callback (a newer process of the same agent replaced yours; remembered for 10 minutes), the heartbeat is not counted and the call fails with `FAILED_PRECONDITION`: stop serving. `acknowledged=false` with an OK status means the core does not know the agent (for example it restarted): register again. Without the metadata, behaviour is as before.

#### `UnregisterAgent`

Clean shutdown. SDK calls this before exiting.

**Request/Response:**
```protobuf
message UnregisterAgentRequest { string agent_id = 1; }
message UnregisterAgentResponse { bool success = 1; string error = 2; }
```

---

With the `bindu-callback-address` metadata, an unregister from a process that a newer registration of the same agent replaced is refused (`success=false` with the reason), so it cannot stop the newer process. Without the metadata, behaviour is as before.

If a registration of the same agent is in progress, the core waits at most 2 seconds for it to finish, then fails the call with `UNAVAILABLE` (nothing is removed; retry). This keeps an unregister from holding the worker that heartbeats rely on.


### AgentHandler (dynamic port)

Lives in the SDK. The core calls this when work arrives.

#### `HandleMessages`

The core sends conversation history, the SDK runs the developer's handler and returns the response.

**Request:**
```protobuf
message HandleRequest {
  repeated ChatMessage messages = 1;  // Conversation history
  string task_id = 2;
  string context_id = 3;
}

message ChatMessage {
  string role = 1;     // "user", "assistant", or "system"
  string content = 2;
}
```

**Response:**
```protobuf
message HandleResponse {
  string content = 1;                  // The response text
  string state = 2;                    // "" = completed, "input-required", "auth-required"
  string prompt = 3;                   // Follow-up prompt (when state is set)
  bool is_final = 4;                   // Always true (streaming not implemented)
  map<string, string> metadata = 5;
}
```

**Response rules:**
- **Normal response:** `{content: "answer", state: ""}` -> task completes
- **Need more info:** `{state: "input-required", prompt: "Can you clarify?"}` -> task stays open
- **Need auth:** `{state: "auth-required"}` -> task stays open
- **Error:** Return gRPC `INTERNAL` status -> task fails

#### `HandleMessagesStream`

Server-side streaming variant. **Defined in proto but not implemented** in `GrpcAgentClient`. See [limitations](./limitations.md).

#### `GetCapabilities`

Core queries what the SDK agent supports.

**Response:**
```protobuf
message GetCapabilitiesResponse {
  string name = 1;
  string description = 2;
  string version = 3;
  bool supports_streaming = 4;
  repeated SkillDefinition skills = 5;
}
```

#### `HealthCheck`

Core verifies the SDK is responsive.

**Response:**
```protobuf
message HealthCheckResponse {
  bool healthy = 1;
  string message = 2;   // "OK" or diagnostic info
}
```

---

## Shared Message Types

#### `SkillDefinition`

Sent during registration. Carries the skill file content so the core doesn't need filesystem access.

```protobuf
message SkillDefinition {
  string name = 1;
  string description = 2;
  repeated string tags = 3;
  repeated string input_modes = 4;
  repeated string output_modes = 5;
  string version = 6;
  string author = 7;
  string raw_content = 8;   // Full skill.yaml or SKILL.md content
  string format = 9;        // "yaml" or "markdown"
}
```

---

## Configuration

Environment variables for the gRPC server:

| Variable | Default | Description |
|----------|---------|-------------|
| `GRPC__ENABLED` | `false` | Enable gRPC server |
| `GRPC__HOST` | `127.0.0.1` | Bind address. Loopback by default; anything else needs `GRPC__TOKEN` |
| `GRPC__TOKEN` | unset | Shared bearer token. When set, every call must send `authorization: Bearer <token>`. Whitespace is trimmed; at least 32 characters off loopback |
| `GRPC__ALLOW_INSECURE` | `false` | Start on a non-loopback host without a token (logs a loud warning) |
| `GRPC__PORT` | `3774` | Server port |
| `GRPC__MAX_WORKERS` | `10` | Thread pool size |
| `GRPC__MAX_MESSAGE_LENGTH` | `4194304` | Max message size (4MB) |
| `GRPC__HANDLER_TIMEOUT` | `30.0` | HandleMessages timeout (seconds) |
| `GRPC__AGENT_SERVER_STARTUP_TIMEOUT` | `30.0` | How long RegisterAgent waits for the agent's HTTP server to start (seconds) |
| `GRPC__AGENT_SERVER_STOP_TIMEOUT` | `10.0` | How long an agent's HTTP server may take to exit before it is forced (seconds) |
| `GRPC__HEALTH_CHECK_INTERVAL` | `30` | Health check interval (seconds) |

---

## Testing with grpcurl

If the core has a token, add `-H "authorization: Bearer $GRPC__TOKEN"` to each call below.

```bash
# List services
grpcurl -plaintext -import-path proto -proto agent_handler.proto 127.0.0.1:3774 list

# Heartbeat
grpcurl -plaintext -emit-defaults \
  -proto proto/agent_handler.proto -import-path proto \
  -d '{"agent_id": "test", "timestamp": 1711234567890}' \
  127.0.0.1:3774 bindu.grpc.BinduService.Heartbeat

# RegisterAgent
grpcurl -plaintext -emit-defaults \
  -proto proto/agent_handler.proto -import-path proto \
  -d '{"config_json": "{\"author\":\"test@example.com\",\"name\":\"test\",\"deployment\":{\"url\":\"http://localhost:3773\",\"expose\":true}}", "skills": [], "grpc_callback_address": "127.0.0.1:50052"}' \
  127.0.0.1:3774 bindu.grpc.BinduService.RegisterAgent
```
