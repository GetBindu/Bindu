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
  /** Total attempts, including the first (default 4). */
  attempts?: number;
  /** Delay before the first retry in ms; doubles each time (default 500). */
  baseDelayMs?: number;
}

/**
 * Register an agent with the Bindu core via gRPC.
 *
 * A core that is busy with other registrations answers RESOURCE_EXHAUSTED;
 * this retries that (and only that) with exponential backoff and jitter
 * (by default 4 attempts over about 3.5 s) before giving up.
 *
 * @param coreAddress - Bindu core gRPC address (e.g., "localhost:3774").
 * @param configJson - Agent config as JSON string.
 * @param skills - Proto-compatible skill definitions.
 * @param callbackAddress - This SDK's AgentHandler address (e.g., "localhost:50052").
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
  const attempts = Math.max(1, retry.attempts ?? 4);
  const baseDelayMs = retry.baseDelayMs ?? 500;
  for (let attempt = 1; ; attempt++) {
    try {
      return await registerOnce(coreAddress, configJson, skills, callbackAddress, token);
    } catch (err: any) {
      if (err?.code !== grpc.status.RESOURCE_EXHAUSTED || attempt >= attempts) {
        throw err;
      }
      const delay = baseDelayMs * 2 ** (attempt - 1) * (0.75 + Math.random() / 2);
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
  token?: string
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
      (err: grpc.ServiceError | null, response: any) => {
        client.close();
        if (err) {
          const hint =
            err.code === grpc.status.UNAUTHENTICATED
              ? " (the core requires a token: set GRPC__TOKEN to the core's token)"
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
 * @param coreAddress - Bindu core gRPC address.
 * @param agentId - Registered agent ID.
 * @param token - Bearer token sent as `authorization` metadata.
 */
export function sendHeartbeat(
  coreAddress: string,
  agentId: string,
  token?: string
): Promise<void> {
  return new Promise((resolve, reject) => {
    const client = new binduGrpc.BinduService(
      coreAddress,
      grpc.credentials.createInsecure()
    );

    client.Heartbeat(
      { agent_id: agentId, timestamp: Date.now() },
      authMetadata(token),
      (err: grpc.ServiceError | null) => {
        if (err) reject(err);
        else resolve();
      }
    );
  });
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
 * @returns True if the core knew the agent and removed it.
 */
export function unregisterAgent(
  coreAddress: string,
  agentId: string,
  token?: string,
  timeoutMs: number = 2000
): Promise<boolean> {
  return new Promise((resolve, reject) => {
    const client = new binduGrpc.BinduService(
      coreAddress,
      grpc.credentials.createInsecure()
    );

    client.UnregisterAgent(
      { agent_id: agentId },
      authMetadata(token),
      { deadline: Date.now() + timeoutMs },
      (err: grpc.ServiceError | null, response: any) => {
        client.close();
        if (err) reject(err);
        else resolve(Boolean(response?.success));
      }
    );
  });
}
