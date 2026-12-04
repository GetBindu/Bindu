/**
 * BinduService gRPC Client
 *
 * Connects to the Bindu core's gRPC server (port 3774) and calls
 * RegisterAgent to register the SDK agent. The core then runs the
 * full bindufy logic (DID, auth, x402, manifest, HTTP server).
 *
 * This is an internal module — developers never interact with it directly.
 */

import * as grpc from "@grpc/grpc-js";
import * as protoLoader from "@grpc/proto-loader";
import * as path from "path";
import { authMetadata } from "./auth";
import type { RegistrationResult } from "./types";

// Load proto definition
// Resolve proto path relative to the package root (works from both src/ and dist/)
const PROTO_PATH = path.resolve(__dirname, "..", "proto", "agent_handler.proto");

const packageDefinition = protoLoader.loadSync(PROTO_PATH, {
  keepCase: true,
  longs: String,
  enums: String,
  defaults: true,
  oneofs: true,
});

const protoDescriptor = grpc.loadPackageDefinition(packageDefinition) as any;
const binduGrpc = protoDescriptor.bindu.grpc;

/** Retry policy for RegisterAgent when the core is busy. */
export interface RegisterRetryOptions {
  /** Maximum attempts, including the first (default: no limit, budget only). */
  attempts?: number;
  /** Delay before the first retry in ms; doubles each time (default 500). */
  baseDelayMs?: number;
  /** Longest single delay in ms (default 5000). */
  maxDelayMs?: number;
  /** Stop retrying once this much time has passed, in ms (default 30000). */
  budgetMs?: number;
  /**
   * Deadline for each RegisterAgent call, in ms (default 60000, or
   * BINDU_REGISTER_TIMEOUT_MS). Longer than the core's own 30 s wait for the
   * agent's HTTP server, so a slow but healthy registration still succeeds.
   */
  callTimeoutMs?: number;
}

/** Per-call RegisterAgent deadline: 60 s, or BINDU_REGISTER_TIMEOUT_MS. */
export function registerCallTimeoutMs(env: NodeJS.ProcessEnv = process.env): number {
  const value = Number(env.BINDU_REGISTER_TIMEOUT_MS);
  return Number.isFinite(value) && value >= 100 ? value : 60000;
}

/** Defaults: retry a busy core for about 30 s in total. */
export const DEFAULT_REGISTER_RETRY: Required<Omit<RegisterRetryOptions, "attempts" | "callTimeoutMs">> = {
  baseDelayMs: 500,
  maxDelayMs: 5000,
  budgetMs: 30000,
};

/**
 * Register an agent with the Bindu core via gRPC.
 *
 * A core that is busy with other registrations answers RESOURCE_EXHAUSTED;
 * this retries that (and only that) with exponential backoff (0.5 s
 * doubling, at most 5 s, ±25 % jitter) for up to about 30 s before giving
 * up. Anyone who can call the core can keep it busy, so a short budget
 * would let them stop agents from starting.
 *
 * Each call has its own deadline (`callTimeoutMs`), so a core that accepts
 * the connection but never answers cannot hold this forever: a call that
 * runs out fails with DEADLINE_EXCEEDED and is not retried. Time spent in
 * calls counts toward the budget; the whole function returns within about
 * `budgetMs + callTimeoutMs`.
 *
 * @param coreAddress - Bindu core gRPC address (e.g., "127.0.0.1:3774").
 * @param configJson - Agent config as JSON string.
 * @param skills - Proto-compatible skill definitions.
 * @param callbackAddress - This SDK's AgentHandler address (e.g., "127.0.0.1:50052").
 * @param token - Bearer token sent as `authorization` metadata (see auth.ts).
 * @param retry - Retry policy for RESOURCE_EXHAUSTED.
 * @returns Registration result with agent_id, DID, and URL.
 */
export async function registerAgent(
  coreAddress: string,
  configJson: string,
  skills: any[],
  callbackAddress: string,
  token?: string,
  retry: RegisterRetryOptions = {}
): Promise<RegistrationResult> {
  const attempts = retry.attempts ?? Number.POSITIVE_INFINITY;
  const baseDelayMs = retry.baseDelayMs ?? DEFAULT_REGISTER_RETRY.baseDelayMs;
  const maxDelayMs = retry.maxDelayMs ?? DEFAULT_REGISTER_RETRY.maxDelayMs;
  const budgetMs = retry.budgetMs ?? DEFAULT_REGISTER_RETRY.budgetMs;
  const callTimeoutMs = retry.callTimeoutMs ?? registerCallTimeoutMs();
  const started = Date.now();
  for (let attempt = 1; ; attempt++) {
    try {
      return await registerOnce(
        coreAddress,
        configJson,
        skills,
        callbackAddress,
        token,
        callTimeoutMs
      );
    } catch (err: any) {
      if (err?.code !== grpc.status.RESOURCE_EXHAUSTED) {
        throw err;
      }
      const delay =
        Math.min(maxDelayMs, baseDelayMs * 2 ** (attempt - 1)) *
        (0.75 + Math.random() / 2);
      const elapsed = Date.now() - started;
      if (attempt >= attempts || elapsed + delay > budgetMs) {
        err.message =
          `${err.message} (the core stayed busy registering other agents for ` +
          `${Math.round(elapsed / 1000)} s over ${attempt} attempts; try again later)`;
        throw err;
      }
      console.log(
        `  Bindu core is busy registering other agents; retrying in ${Math.round(delay)} ms...`
      );
      await new Promise((resolve) => setTimeout(resolve, delay));
    }
  }
}

/** One RegisterAgent call; rejects with an Error carrying the gRPC code. */
function registerOnce(
  coreAddress: string,
  configJson: string,
  skills: any[],
  callbackAddress: string,
  token: string | undefined,
  timeoutMs: number
): Promise<RegistrationResult> {
  return new Promise((resolve, reject) => {
    const client = new binduGrpc.BinduService(
      coreAddress,
      grpc.credentials.createInsecure()
    );

    const request = {
      config_json: configJson,
      skills: skills,
      grpc_callback_address: callbackAddress,
    };

    client.RegisterAgent(
      request,
      authMetadata(token),
      { deadline: Date.now() + timeoutMs },
      (err: grpc.ServiceError | null, response: any) => {
        client.close();
        if (err) {
          const hint =
            err.code === grpc.status.UNAUTHENTICATED
              ? " (the core requires a token: set GRPC__TOKEN to the core's token)"
              : err.code === grpc.status.DEADLINE_EXCEEDED
                ? ` (the core did not answer within ${Math.round(timeoutMs / 1000)} s; ` +
                  "set BINDU_REGISTER_TIMEOUT_MS to wait longer)"
                : "";
          const error: Error & { code?: number } = new Error(
            `Registration failed: ${err.message}${hint}`
          );
          error.code = err.code;
          reject(error);
          return;
        }

        if (!response.success) {
          const detail = String(response.error || "unknown error");
          reject(
            new Error(
              detail.startsWith("Registration failed")
                ? detail
                : `Registration failed: ${detail}`
            )
          );
          return;
        }

        resolve({
          agentId: response.agent_id,
          did: response.did,
          agentUrl: response.agent_url,
        });
      }
    );
  });
}

/**
 * Send a heartbeat to the Bindu core.
 *
 * Resolves with the core's `acknowledged` flag (false: the core does not
 * know this agent). Rejects with FAILED_PRECONDITION when the agent is now
 * registered from another callback, i.e. this process was replaced.
 *
 * @param coreAddress - Bindu core gRPC address.
 * @param agentId - Registered agent ID.
 * @param token - Bearer token sent as `authorization` metadata.
 * @param callbackAddress - The callback address this SDK registered with.
 */
export function sendHeartbeat(
  coreAddress: string,
  agentId: string,
  token?: string,
  callbackAddress?: string
): Promise<boolean> {
  return new Promise((resolve, reject) => {
    const client = new binduGrpc.BinduService(
      coreAddress,
      grpc.credentials.createInsecure()
    );

    client.Heartbeat(
      { agent_id: agentId, timestamp: Date.now() },
      callMetadata(token, callbackAddress),
      { deadline: Date.now() + 10000 },
      (err: grpc.ServiceError | null, response: any) => {
        client.close();
        if (err) reject(err);
        else resolve(Boolean(response?.acknowledged));
      }
    );
  });
}

/**
 * Metadata key carrying the callback address this SDK registered with.
 * The core uses it to tell this process apart from a newer registration
 * of the same agent (which has another callback).
 */
export const CALLBACK_METADATA_KEY = "bindu-callback-address";

/** Bearer token plus, when known, the callback address we registered with. */
function callMetadata(token?: string, callbackAddress?: string): grpc.Metadata {
  const metadata = authMetadata(token);
  if (callbackAddress) {
    metadata.set(CALLBACK_METADATA_KEY, callbackAddress);
  }
  return metadata;
}

/**
 * Unregister an agent from the Bindu core.
 *
 * bindufy() calls this on SIGINT/SIGTERM so a restarted agent finds its
 * name free at once instead of waiting for the old entry to go stale.
 *
 * @param coreAddress - Bindu core gRPC address.
 * @param agentId - Registered agent ID.
 * @param token - Bearer token sent as `authorization` metadata.
 * @param timeoutMs - Give up after this long (default 2000 ms).
 * @param callbackAddress - The callback address this SDK registered with;
 *   the core refuses the unregister if the agent was since registered
 *   from another callback (a newer process of the same agent).
 * @returns True if the core knew the agent and removed it.
 */
export function unregisterAgent(
  coreAddress: string,
  agentId: string,
  token?: string,
  timeoutMs: number = 2000,
  callbackAddress?: string
): Promise<boolean> {
  return new Promise((resolve, reject) => {
    const client = new binduGrpc.BinduService(
      coreAddress,
      grpc.credentials.createInsecure()
    );

    client.UnregisterAgent(
      { agent_id: agentId },
      callMetadata(token, callbackAddress),
      { deadline: Date.now() + timeoutMs },
      (err: grpc.ServiceError | null, response: any) => {
        client.close();
        if (err) reject(err);
        else resolve(Boolean(response?.success));
      }
    );
  });
}
