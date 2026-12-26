/**
 * Shared-secret authentication between this SDK and the Bindu core.
 *
 * The core's registration port (3774) can create agents and remove live
 * ones, so the SDK and the core agree on a bearer token:
 *
 *   1. On every launch the SDK generates a fresh 256-bit random token (or
 *      uses GRPC__TOKEN if you already set one, e.g. for a core you run
 *      yourself).
 *   2. It hands the token to the spawned core through the GRPC__TOKEN
 *      environment variable — never argv, which any local user can read
 *      with `ps`.
 *   3. It sends `authorization: Bearer <token>` metadata on every call.
 *
 * Cores that predate the check ignore the metadata, so this stays
 * compatible in both directions. Users configure nothing.
 *
 * This is an internal module — developers never interact with it directly.
 */

import * as grpc from "@grpc/grpc-js";
import { randomBytes } from "crypto";

/** Env var the Python core reads its token from (GrpcSettings.token). */
export const CORE_TOKEN_ENV = "GRPC__TOKEN";

/** Return the token to use with the core: GRPC__TOKEN, else a fresh one. */
export function resolveCoreToken(
  env: NodeJS.ProcessEnv = process.env
): string {
  // Trimmed like the core does, so both sides compare the same value.
  const configured = (env[CORE_TOKEN_ENV] ?? "").trim();
  if (configured.length > 0) {
    return configured;
  }
  return randomBytes(32).toString("base64url");
}

/** Build call metadata carrying the bearer token (empty if no token). */
export function authMetadata(token?: string): grpc.Metadata {
  const metadata = new grpc.Metadata();
  if (token) {
    metadata.set("authorization", `Bearer ${token}`);
  }
  return metadata;
}
