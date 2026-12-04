/**
 * One heartbeat step for bindufy(): send, then decide what to do.
 *
 * This is an internal module, separate from index.ts so it can be tested
 * without waiting for the 30-second interval.
 */

import * as grpc from "@grpc/grpc-js";
import { registerAgent, sendHeartbeat } from "./client";

/** What the caller should do after one heartbeat. */
export type HeartbeatOutcome =
  | { kind: "ok" }
  | { kind: "reregistered"; agentId: string }
  | { kind: "replaced"; message: string }
  | { kind: "failed"; message: string }
  | { kind: "unreachable"; message: string };

/** Everything a heartbeat (and a re-registration) needs. */
export interface HeartbeatContext {
  coreAddress: string;
  agentId: string;
  token: string;
  callbackAddress: string;
  configJson: string;
  skills: any[];
}

/**
 * Send one heartbeat.
 *
 * - acknowledged: ok.
 * - not acknowledged (the core does not know the agent, e.g. it restarted):
 *   register again once; "reregistered" with the new id, or "failed".
 * - FAILED_PRECONDITION: a newer registration of the same agent (another
 *   process) replaced this one; "replaced". Re-registering would take the
 *   newer one down, so the caller should stop.
 * - any other error (core unreachable): "unreachable"; try again next time.
 */
export async function heartbeatOnce(ctx: HeartbeatContext): Promise<HeartbeatOutcome> {
  let acknowledged: boolean;
  try {
    acknowledged = await sendHeartbeat(
      ctx.coreAddress,
      ctx.agentId,
      ctx.token,
      ctx.callbackAddress
    );
  } catch (err: any) {
    if (err?.code === grpc.status.FAILED_PRECONDITION) {
      return { kind: "replaced", message: String(err.details || err.message) };
    }
    return { kind: "unreachable", message: String(err?.message ?? err) };
  }
  if (acknowledged) return { kind: "ok" };
  try {
    const again = await registerAgent(
      ctx.coreAddress,
      ctx.configJson,
      ctx.skills,
      ctx.callbackAddress,
      ctx.token
    );
    return { kind: "reregistered", agentId: again.agentId };
  } catch (err: any) {
    return { kind: "failed", message: String(err?.message ?? err) };
  }
}
