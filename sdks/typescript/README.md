# @bindu/sdk — TypeScript SDK for Bindu

Transform any TypeScript agent into a full A2A-compliant microservice with one function call.

Write your agent in any TypeScript framework — OpenAI SDK, LangChain, Vercel AI, or plain `fetch` — then call `bindufy()`. Bindu handles DID identity, authentication, x402 payments, task scheduling, storage, and the A2A protocol. You just write the handler.

## Installation

```bash
npm install @bindu/sdk
```

**Prerequisite:** The Bindu Python core must be installed on the machine:

```bash
pip install bindu
# or with uv:
uv pip install bindu
```

The SDK automatically launches the Python core as a background process — you don't need to start it manually.

## Quick Start

```typescript
import { bindufy } from "@bindu/sdk";
import OpenAI from "openai";

const openai = new OpenAI();

bindufy(
  {
    author: "dev@example.com",
    name: "my-agent",
    deployment: { url: "http://localhost:3773", expose: true },
    skills: ["skills/question-answering"],
  },
  async (messages) => {
    const response = await openai.chat.completions.create({
      model: "gpt-4o",
      messages: messages.map((m) => ({
        role: m.role as "user" | "assistant" | "system",
        content: m.content,
      })),
    });
    return response.choices[0].message.content || "";
  }
);
```

Run it:

```bash
npx tsx index.ts
```

That's it. Your agent is now a microservice at `http://localhost:3773` with DID, auth, and A2A protocol support.

## What `bindufy()` Does

When you call `bindufy(config, handler)`, the SDK:

1. **Launches the Bindu Python core** as a child process (gRPC on `127.0.0.1:3774`), handing it a fresh random token
2. **Starts a gRPC server** for your handler (dynamic port)
3. **Reads skill files** from your project directory
4. **Registers your agent** with the core via `RegisterAgent` gRPC call, sending the token
5. **Core runs full bindufy logic**: DID key generation, auth setup, x402 payments, manifest creation
6. **Core starts HTTP/A2A server** on the configured port (`:3773`)
7. **Returns** your agent ID, DID, and A2A URL
8. **On Ctrl+C / SIGTERM**, unregisters the agent and stops the core

## The core token

The core's registration port (`:3774`) can register, re-register and remove agents, so it only answers callers that know its token. You don't have to do anything about this: on every launch the SDK generates a 256-bit random token, gives it to the core it spawns through the `GRPC__TOKEN` environment variable (never on the command line, where `ps` would show it), and sends it as `authorization: Bearer <token>` on every call.

The SDK always talks to a local core on `127.0.0.1`: if you set `coreAddress: "localhost:3774"` (or `localhost.`, `dns:///localhost:3774`, ...), it dials `127.0.0.1:3774`, because `localhost` can resolve to `::1`, which may belong to a different process. Any loopback address (`[::1]`, `127.0.0.2`, ...) is dialed as `127.0.0.1` too, the address the SDK starts and probes the core on. If `coreAddress` points at another machine, the SDK starts no local core and needs `GRPC__TOKEN` set to that core's token, and `callbackHost` set to an address of this machine that the core can reach (for example its private IP; not a loopback address), because the core sends tasks there. Without either, `bindufy()` fails before starting anything, with a message saying which is missing.

**Two agents on one machine.** When `bindufy()` starts a core and that core is up, it writes the core's token and process id to `~/.bindu/core-<port>.token`. The file is mode 0600 (only you can read it), and the `~/.bindu` folder is created with mode 0700 if it does not exist yet. The SDK never follows a symlink there and never logs the token, and the file is removed when that agent or its core exits. A second agent of yours with the default settings finds the core already on the port, reads the token from that file and registers with the same core, as on earlier releases. This also works when both agents start at the same moment: one core wins the port, and the other agent uses it. The file is ignored if the core it names is no longer running (a crash), and it is never written when you set `GRPC__TOKEN` yourself. If there is no usable file (another user started the core, or it was started by hand), `bindufy()` stops with a message giving the two options: set the same `GRPC__TOKEN` for both agents (and the core), or give this agent another `coreAddress`.

**When the agent that started the core exits**, the core stops with it. An agent that was sharing it waits up to 10 seconds for a new core of yours on that port (for example the first agent restarting), reads its token from the file and registers again; if none comes, it exits with code 1 and says so. A heartbeat that fails while the same core is still running (same token in the file) is only reported; the agent does not register again until the core forgets it or a new core takes its place. Start it again then, and it starts its own core.

**Starting the same agent twice.** A new process of the same agent (same author and name) takes over from the old one. The old process notices at its next heartbeat (within 30 seconds) and stops serving; if you stop it before that, its unregister is refused, so it never takes the new one down. The core remembers for 10 minutes that it was replaced, so it does not take the agent back even if the new process has stopped in the meantime. An old process that started the core other agents use keeps running (it says so) so that core stays up; stop it with Ctrl+C when they no longer need it. If the core forgets the agent (for example, it restarted), the SDK registers again once, and exits with code 1 if that fails.

You only set `GRPC__TOKEN` yourself in two cases:

- **You run the core yourself** (`bindu serve --grpc`), for example to share one core between agents. Start the core with `GRPC__TOKEN=<secret>` and run your agent with the same `GRPC__TOKEN`. The SDK sees the port is taken, starts no second core, and registers with yours. Without the right token you get `Registration failed: ... UNAUTHENTICATED`.
- **The core is on another machine.** The core requires a token of at least 32 characters there (for example `openssl rand -base64 32`). The token travels unencrypted, so keep that link on a private network.

Anyone who has the token can register and remove every agent on that core, so treat it like an admin password. If you start a core by hand on loopback without a token, any user on the machine can do that; the core prints a warning saying so.

Only agent-level config reaches the core: `author`, `name`, `description`, `version`, `deployment`, `kind`, `capabilities`, `execution_cost`, `extra_metadata`, `debug_mode`, `telemetry`, `num_history_sessions`. Core settings such as storage, vault or auth come from the core's own environment. `extra_metadata` is shown in the agent card's `extra_data` and nothing else. If the core is busy registering other agents, the SDK keeps retrying for about 30 seconds before `bindufy()` fails; each registration call gives up after 60 seconds (`BINDU_REGISTER_TIMEOUT_MS`) if the core never answers; on Ctrl+C, SIGTERM, SIGHUP or SIGQUIT it unregisters the agent and stops the core it started.

When a message arrives via A2A HTTP, the core's worker calls your handler over gRPC. Your handler runs, returns a response, and the core sends it back to the client. You never touch gRPC, HTTP, or A2A — it's all handled internally.

```
Client ──HTTP──► Bindu Core ──gRPC──► Your Handler ──► LLM API
                 (:3773)              (:dynamic)
                 DID, Auth, x402
                 Scheduler, Storage
```

## API Reference

### `bindufy(config, handler)`

Transforms your agent into a Bindu microservice.

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `config` | `BinduConfig` | Agent configuration (see below) |
| `handler` | `MessageHandler` | Your handler function |

**Returns:** `Promise<RegistrationResult>` with `agentId`, `did`, and `agentUrl`.

### `BinduConfig`

```typescript
interface BinduConfig {
  // Required
  author: string;                    // Your email (used for DID generation)
  name: string;                      // Agent name
  deployment: DeploymentConfig;      // Where to serve the agent

  // Optional
  description?: string;              // Agent description
  version?: string;                  // Default: "1.0.0"
  skills?: SkillConfig[];            // Skill file paths or inline definitions
  capabilities?: Capabilities;       // Streaming, push notifications, etc.
  kind?: "agent" | "team" | "workflow"; // Default: "agent"
  execution_cost?: ExecutionCost;    // x402 payment configuration
  coreAddress?: string;              // Core gRPC address (default: "127.0.0.1:3774")
  callbackPort?: number;             // Handler port (default: auto-assigned)
  callbackHost?: string;             // Host the core dials back (default: "127.0.0.1"; required for a remote core)
  extra_metadata?: Record<string, string>;
  debug_mode?: boolean;
  telemetry?: boolean;               // Default: true
  num_history_sessions?: number;     // Default: 10
}
```

### `DeploymentConfig`

```typescript
interface DeploymentConfig {
  url: string;                       // A2A server URL (e.g., "http://localhost:3773")
  expose?: boolean;                  // Expose to CORS origins (default: false)
  protocol_version?: string;         // A2A protocol version
  cors_origins?: string[];           // Allowed CORS origins
}
```

### `MessageHandler`

```typescript
type MessageHandler = (messages: ChatMessage[]) => Promise<string | HandlerResponse>;
```

Your handler receives the conversation history and returns either:

- **A string** — normal response, task completes
- **A `HandlerResponse` object** — for state transitions (multi-turn conversations)

### `ChatMessage`

```typescript
interface ChatMessage {
  role: string;     // "user", "assistant", or "system"
  content: string;  // Message text
}
```

### `HandlerResponse`

```typescript
interface HandlerResponse {
  content?: string;
  state?: "input-required" | "auth-required";
  prompt?: string;
  metadata?: Record<string, string>;
}
```

Return a `HandlerResponse` with `state` to keep the task open for follow-up:

```typescript
// Multi-turn: ask for clarification
return { state: "input-required", prompt: "Could you be more specific?" };

// Normal completion: just return a string
return "The capital of France is Paris.";
```

### `ExecutionCost`

```typescript
interface ExecutionCost {
  amount: string;           // Amount in atomic units
  token?: string;           // Token type (default: "USDC")
  network?: string;         // Network (default: "base-sepolia")
  pay_to_address?: string;  // Payment recipient address
}
```

### `RegistrationResult`

```typescript
interface RegistrationResult {
  agentId: string;  // Generated agent UUID
  did: string;      // DID identity (e.g., "did:bindu:...")
  agentUrl: string; // A2A HTTP URL (e.g., "http://localhost:3773")
}
```

## Skills

Skills define what your agent can do. The SDK supports two formats:

### File-based skills (recommended)

Create a `skills/` directory with YAML or Markdown skill definitions:

```
my-agent/
  index.ts
  skills/
    question-answering/
      skill.yaml       # YAML format
      SKILL.md         # Markdown format (alternative)
```

Reference them by path in your config:

```typescript
bindufy({
  skills: ["skills/question-answering"],
  // ...
}, handler);
```

The SDK reads the skill files from disk and sends the content to the core during registration.

### Inline skills

Define skills directly in code:

```typescript
bindufy({
  skills: [
    {
      name: "question-answering",
      description: "General Q&A capability",
      tags: ["qa", "assistant"],
      input_modes: ["text/plain"],
      output_modes: ["text/plain"],
    },
  ],
  // ...
}, handler);
```

## Examples

### OpenAI SDK

```typescript
import { bindufy } from "@bindu/sdk";
import OpenAI from "openai";

const openai = new OpenAI();

bindufy({
  author: "dev@example.com",
  name: "openai-agent",
  deployment: { url: "http://localhost:3773", expose: true },
}, async (messages) => {
  const res = await openai.chat.completions.create({
    model: "gpt-4o",
    messages: messages.map((m) => ({
      role: m.role as "user" | "assistant" | "system",
      content: m.content,
    })),
  });
  return res.choices[0].message.content || "";
});
```

### LangChain

```typescript
import { bindufy } from "@bindu/sdk";
import { ChatOpenAI } from "@langchain/openai";

const llm = new ChatOpenAI({ model: "gpt-4o" });

bindufy({
  author: "dev@example.com",
  name: "langchain-agent",
  deployment: { url: "http://localhost:3773", expose: true },
}, async (messages) => {
  const res = await llm.invoke(
    messages.map((m) => ({
      role: m.role,
      content: m.content,
    }))
  );
  return typeof res.content === "string" ? res.content : JSON.stringify(res.content);
});
```

### Echo agent (no LLM)

```typescript
import { bindufy } from "@bindu/sdk";

bindufy({
  author: "dev@example.com",
  name: "echo-agent",
  deployment: { url: "http://localhost:3773", expose: true },
}, async (messages) => {
  return `Echo: ${messages[messages.length - 1].content}`;
});
```

### Multi-turn conversation

```typescript
import { bindufy } from "@bindu/sdk";

bindufy({
  author: "dev@example.com",
  name: "survey-agent",
  deployment: { url: "http://localhost:3773", expose: true },
}, async (messages) => {
  const lastMessage = messages[messages.length - 1].content;

  if (messages.length === 1) {
    // First message — ask for more info
    return { state: "input-required", prompt: "What topic would you like to explore?" };
  }

  // Follow-up — provide answer
  return `Great question about "${lastMessage}". Here's what I found...`;
});
```

### x402 Payments

```typescript
import { bindufy } from "@bindu/sdk";

bindufy({
  author: "dev@example.com",
  name: "premium-agent",
  deployment: { url: "http://localhost:3773", expose: true },
  execution_cost: {
    amount: "1000000",
    token: "USDC",
    network: "base-sepolia",
    pay_to_address: "0xYourAddress",
  },
}, async (messages) => {
  // This handler only runs after payment is verified
  return "Premium response!";
});
```

## How It Works Internally

```
bindufy(config, handler)
  |
  |  1. Detect Bindu CLI (bindu / uv run bindu / python -m bindu.cli)
  |  2. Spawn: bindu serve --grpc --grpc-port 3774
  |  3. Wait for :3774 to be ready
  |
  |  4. Start AgentHandler gRPC server on dynamic port
  |     (receives HandleMessages calls from core)
  |
  |  5. Read skill files from disk
  |  6. Call BinduService.RegisterAgent on :3774
  |     (sends config JSON + skills + callback address)
  |
  |  Core runs full bindufy logic:
  |     - Config validation
  |     - Agent ID generation (SHA256 of author+name)
  |     - DID setup (Ed25519 key generation)
  |     - x402 payment extension (if execution_cost set)
  |     - Manifest creation (manifest.run = GrpcAgentClient)
  |     - BinduApplication (Starlette + middleware)
  |     - Start uvicorn on :3773
  |
  |  7. Return {agentId, did, agentUrl}
  |  8. Start heartbeat loop (every 30s)
  |  9. Wait for HandleMessages calls
```

## Ports

| Port | Protocol | Who | Purpose |
|------|----------|-----|---------|
| 3773 | HTTP | Bindu Core | A2A protocol server (clients connect here) |
| 3774 | gRPC | Bindu Core | Registration server (SDK connects here) |
| dynamic | gRPC | SDK | Handler server (core calls SDK here) |

## Troubleshooting

### "Bindu core did not start within 30s"

The Python core failed to launch. Check:

```bash
# Is Bindu installed?
pip show bindu

# Can it run?
bindu serve --grpc --help

# Or with uv:
uv run bindu serve --grpc --help
```

### "Registration failed"

The core started but rejected the config. Check the `[bindu-core]` log lines in your terminal for error details. Common causes:
- Missing `author` or `name` in config
- Port already in use

### "Handler error" in responses

Your handler function threw an exception. The error is logged in the terminal. Common causes:
- Missing API key in `.env`
- Network error calling LLM API
- Invalid response format

### Port conflicts

```bash
lsof -ti:3773 -ti:3774 | xargs kill 2>/dev/null
```

## Project Structure

```
sdks/typescript/
  package.json                # @bindu/sdk package definition
  tsconfig.json               # TypeScript configuration
  proto/
    agent_handler.proto       # gRPC contract (copy from repo root)
  src/
    index.ts                  # Main entry — bindufy() function, skill loader
    server.ts                 # AgentHandler gRPC server (receives HandleMessages)
    client.ts                 # BinduService gRPC client (calls RegisterAgent)
    core-launcher.ts          # Spawns Python core as child process
    types.ts                  # TypeScript interfaces (ChatMessage, BinduConfig, etc.)
  dist/                       # Compiled JavaScript output
```

## Development

```bash
# Build the SDK
npm run build

# Watch mode for development
npm run dev

# Regenerate proto stubs (after changing agent_handler.proto)
npm run generate-proto
```

## License

Apache-2.0 — see [LICENSE](../../LICENSE) for details.
