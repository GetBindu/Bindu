/**
 * Core Launcher — spawns the Bindu Python core as a child process.
 *
 * When a TypeScript developer calls bindufy(), the SDK needs the Python core
 * running to handle DID, auth, x402, A2A protocol, scheduler, and storage.
 * This module detects if Bindu is installed, spawns it as a child process,
 * and waits for the gRPC server to be ready.
 *
 * The developer sees one command, one terminal — the child process is hidden.
 */

import { spawn, ChildProcess } from "child_process";
import * as net from "net";
import * as os from "os";
import * as grpc from "@grpc/grpc-js";
import { CORE_TOKEN_ENV, resolveCoreToken } from "./auth";
import { sendHeartbeat } from "./client";
import {
  CoreTokenFile,
  removeCoreTokenFile,
  writeCoreTokenFile,
} from "./core-token-file";

/**
 * The address the SDK uses for the core: IPv4 loopback, never the name
 * `localhost`. The core binds 127.0.0.1, while `localhost` can resolve to
 * `::1` first, which may belong to a different process. Dialing and probing
 * 127.0.0.1 always reaches the core this SDK means.
 */
export const LOOPBACK_HOST = "127.0.0.1";

/** Default core address. */
export const DEFAULT_CORE_ADDRESS = `${LOOPBACK_HOST}:3774`;

/** True for localhost names (localhost, localhost6, ip6-localhost, ...), `x.localhost`, a trailing dot, any case. */
const LOCAL_HOST_NAMES = new Set([
  "localhost",
  "localhost6",
  "ip6-localhost",
  "ip6-loopback",
  "localhost.localdomain",
  "localhost6.localdomain6",
]);

function isLocalhostName(host: string): boolean {
  const name = host.toLowerCase().replace(/\.+$/, "");
  return LOCAL_HOST_NAMES.has(name) || name.endsWith(".localhost");
}

/**
 * Return the address to dial for a configured core address.
 *
 * Unset → `127.0.0.1:3774`. A `dns:` / `dns:///` / `dns://<authority>/`
 * scheme is removed; a loopback host (localhost names in any case, a
 * trailing dot, `*.localhost`, any 127.x.x.x, `[::1]`) becomes `127.0.0.1`,
 * the address the local core binds, is probed on and is dialed on, so all
 * three always agree; a missing port becomes 3774. Other
 * hosts are returned as `host:port`, IPv6 literals as `[addr]:port`.
 */
export function normalizeCoreAddress(address?: string): string {
  let rest = (address ?? "").trim();
  if (!rest) return DEFAULT_CORE_ADDRESS;
  if (rest.toLowerCase().startsWith("dns:")) {
    rest = rest.slice(4);
    if (rest.startsWith("//")) {
      const slash = rest.indexOf("/", 2);
      rest = slash >= 0 ? rest.slice(slash + 1) : "";
    }
  }
  const match = rest.match(/^(\[[^\]]+\]|[^:]*)(?::(\d+))?$/);
  if (!match || !match[1]) return address as string;
  const port = match[2] ?? "3774";
  const host = isLoopbackHost(match[1]) ? LOOPBACK_HOST : match[1];
  return `${host}:${port}`;
}

/** True for a localhost name, any 127.x.x.x, or an IPv6 loopback literal. */
function isLoopbackHost(host: string): boolean {
  if (isLocalhostName(host)) return true;
  if (/^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(host)) return true;
  const inner = host.startsWith("[") && host.endsWith("]") ? host.slice(1, -1) : "";
  return /^(0{0,4}:){2,7}0{0,3}1$/i.test(inner) || inner === "::1";
}

/**
 * True when a normalised `host:port` points at this machine's loopback.
 *
 * normalizeCoreAddress maps every loopback spelling to 127.0.0.1, the one
 * address the local core binds and is probed on, so this is that address.
 */
export function isLoopbackAddress(address: string): boolean {
  return address.replace(/:\d+$/, "") === LOOPBACK_HOST;
}

/** How bindufy() reaches its core. */
export interface CoreConnectionPlan {
  /** Address to dial (normalised). */
  address: string;
  /** Bearer token to send. */
  token: string;
  /** Whether to start a local core (only for a loopback address). */
  spawnLocalCore: boolean;
  /** Whether the token came from the user (GRPC__TOKEN), not made up here. */
  userSuppliedToken: boolean;
}

/**
 * Decide address, token and whether to spawn a core for `coreAddress`.
 *
 * A loopback address gets a local core and a per-launch token (or
 * GRPC__TOKEN). Any other address is someone else's core: no local core is
 * started, and only a token you supplied in GRPC__TOKEN is sent there.
 *
 * @throws Error for a non-loopback address without GRPC__TOKEN.
 */
export function planCoreConnection(
  coreAddress?: string,
  env: NodeJS.ProcessEnv = process.env
): CoreConnectionPlan {
  const address = normalizeCoreAddress(coreAddress);
  const supplied = (env[CORE_TOKEN_ENV] ?? "").trim();
  if (isLoopbackAddress(address)) {
    return {
      address,
      token: resolveCoreToken(env),
      spawnLocalCore: true,
      userSuppliedToken: supplied.length > 0,
    };
  }
  if (!supplied) {
    throw new Error(
      `coreAddress ${address} is not on this machine, so bindufy() will not ` +
        "start a local core or make up a token for it. Set GRPC__TOKEN to the " +
        "token of the Bindu core at that address."
    );
  }
  return { address, token: supplied, spawnLocalCore: false, userSuppliedToken: true };
}

/**
 * The host the core should dial back to reach this SDK's handler server.
 *
 * A local core reaches it on 127.0.0.1 (or `callbackHost`, if set). A
 * remote core reads 127.0.0.1 as its own machine, so registration would
 * succeed while every task failed to arrive: there `callbackHost` must be
 * set to an address of this machine that the core can reach, and a
 * loopback value is refused.
 *
 * @returns The host to advertise; an IPv6 literal comes back in brackets.
 * @throws Error for a remote core without a usable callbackHost.
 */
export function resolveCallbackHost(spawnLocalCore: boolean, callbackHost?: string): string {
  const raw = (callbackHost ?? "").trim();
  if (!raw) {
    if (spawnLocalCore) return LOOPBACK_HOST;
    throw new Error(
      "coreAddress is on another machine, so set callbackHost to an address " +
        "of this machine that the core can reach (for example its private IP). " +
        "The core sends tasks there; it cannot reach this agent on 127.0.0.1."
    );
  }
  if (!/^[A-Za-z0-9._:\[\]-]+$/.test(raw)) {
    throw new Error(`callbackHost must be a host name or IP address, got ${JSON.stringify(raw)}`);
  }
  if (!raw.startsWith("[") && (raw.match(/:/g) ?? []).length === 1) {
    throw new Error(
      `callbackHost is a host only (the port is callbackPort), got ${JSON.stringify(raw)}`
    );
  }
  const host = raw.includes(":") && !raw.startsWith("[") ? `[${raw}]` : raw;
  if (!spawnLocalCore && isLoopbackAddress(normalizeCoreAddress(`${host}:1`))) {
    throw new Error(
      `callbackHost ${raw} is a loopback address, which a core on another ` +
        "machine cannot reach. Use an address of this machine on the core's network."
    );
  }
  return host;
}

/** Port of a `host:port` address (3774 if none can be read). */
export function addressPort(address: string): number {
  const match = address.match(/:(\d+)$/);
  return match ? parseInt(match[1], 10) : 3774;
}

/**
 * Signals that stop the SDK (and so its core). SIGHUP arrives when the
 * terminal closes, SIGQUIT on Ctrl+\. Windows has no SIGQUIT.
 */
export const STOP_SIGNALS: NodeJS.Signals[] =
  process.platform === "win32"
    ? ["SIGINT", "SIGTERM", "SIGHUP"]
    : ["SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT"];

/** Conventional exit code for a process stopped by `signal` (128 + n). */
export function signalExitCode(signal: NodeJS.Signals): number {
  return 128 + (os.constants.signals[signal] ?? 2);
}

/** True unless the core on `port` rejects `token` as UNAUTHENTICATED. */
async function answersToToken(port: number, token: string): Promise<boolean> {
  try {
    await sendHeartbeat(`${LOOPBACK_HOST}:${port}`, "token-check", token);
    return true;
  } catch (err: any) {
    return err?.code !== grpc.status.UNAUTHENTICATED;
  }
}

/** Return true if something already accepts TCP connections on the port. */
export function isPortOpen(
  port: number,
  host: string = LOOPBACK_HOST,
  timeoutMs: number = 1000
): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = new net.Socket();
    const done = (open: boolean) => {
      socket.destroy();
      resolve(open);
    };
    socket.setTimeout(timeoutMs);
    socket.once("connect", () => done(true));
    socket.once("error", () => done(false));
    socket.once("timeout", () => done(false));
    socket.connect(port, host);
  });
}

/**
 * Poll until the port accepts connections.
 *
 * Rejects after `timeoutMs`; stops quietly (resolving) once `stopped()`
 * returns true, so a lost race leaves no timer running.
 */
function waitForPort(
  port: number,
  host: string = LOOPBACK_HOST,
  timeoutMs: number = 30000,
  stopped: () => boolean = () => false
): Promise<void> {
  const startTime = Date.now();
  return new Promise((resolve, reject) => {
    const tick = async () => {
      if (stopped()) return resolve();
      if (await isPortOpen(port, host)) return resolve();
      if (Date.now() - startTime > timeoutMs) {
        return reject(
          new Error(
            `Bindu core did not start within ${timeoutMs / 1000}s on port ${port}`
          )
        );
      }
      setTimeout(tick, 500);
    };
    tick();
  });
}

/**
 * The gRPC port already has a listener, so no core was started. bindufy()
 * then registers with whatever core is listening there.
 */
export class CorePortInUseError extends Error {
  constructor(public readonly port: number) {
    super(
      `Port ${port} is already in use, so no new Bindu core was started. ` +
        "The SDK will register with the core already listening there; if " +
        "that core requires a token, set GRPC__TOKEN to its token."
    );
    this.name = "CorePortInUseError";
  }
}

/** Find the bindu executable (checks pip-installed bindu CLI). */
function findBinduExecutable(): string | null {
  const { execSync } = require("child_process");
  try {
    const result = execSync("which bindu 2>/dev/null || where bindu 2>nul", {
      encoding: "utf-8",
    }).trim();
    return result || null;
  } catch {
    return null;
  }
}

/** Check if uv is available for running Python. */
function hasUv(): boolean {
  const { execSync } = require("child_process");
  try {
    execSync("which uv 2>/dev/null || where uv 2>nul", { encoding: "utf-8" });
    return true;
  } catch {
    return false;
  }
}

/** How to spawn the core: command, argv and environment. */
export interface CoreSpawnSpec {
  command: string;
  args: string[];
  env: NodeJS.ProcessEnv;
}

/**
 * Build the command line and environment for the core child process.
 *
 * The token travels in the child's environment (GRPC__TOKEN), never in
 * argv: argv is world-readable through `ps` on most systems, the
 * environment of another user's process is not.
 *
 * GRPC__HOST defaults to 127.0.0.1 here as well, so a new SDK that spawns
 * an older core (whose own default was 0.0.0.0) still keeps port 3774 off
 * the network. An explicit GRPC__HOST from your environment wins.
 *
 * @param grpcPort - Port for the core's gRPC server.
 * @param token - Bearer token the core will require on every call.
 * @param baseEnv - Environment to inherit (default: process.env).
 * @param binduPath - Path of a `bindu` executable, if one is installed.
 * @param uvAvailable - Whether `uv` is on PATH.
 */
export function buildCoreSpawnSpec(
  grpcPort: number,
  token: string | undefined,
  baseEnv: NodeJS.ProcessEnv = process.env,
  binduPath: string | null = findBinduExecutable(),
  uvAvailable: boolean = binduPath ? false : hasUv()
): CoreSpawnSpec {
  let command: string;
  let args: string[];

  if (binduPath) {
    command = binduPath;
    args = ["serve", "--grpc", "--grpc-port", String(grpcPort)];
  } else if (uvAvailable) {
    command = "uv";
    args = ["run", "bindu", "serve", "--grpc", "--grpc-port", String(grpcPort)];
  } else {
    command = "python3";
    args = ["-m", "bindu.cli", "serve", "--grpc", "--grpc-port", String(grpcPort)];
  }

  const env: NodeJS.ProcessEnv = { ...baseEnv };
  if (!env.GRPC__HOST) {
    env.GRPC__HOST = "127.0.0.1";
  }
  if (token) {
    env[CORE_TOKEN_ENV] = token;
  }

  return { command, args, env };
}

/**
 * Launch the Bindu Python core as a child process.
 *
 * Tries in order:
 *   1. `bindu serve --grpc` (pip-installed CLI)
 *   2. `uv run bindu serve --grpc` (uv-managed)
 *   3. `python -m bindu.cli serve --grpc` (fallback)
 *
 * The child is killed when this process exits. Unless `handleSignals` is
 * false, handlers for every STOP_SIGNALS entry that stop the child and exit
 * are installed
 * right after the spawn, so a signal during startup never leaves a core
 * running with a token nobody knows. bindufy() passes false because it
 * installs its own handlers (which unregister the agent first) before
 * calling this.
 *
 * @param grpcPort - Port for the gRPC server (default: 3774).
 * @param httpPort - Port for the HTTP A2A server (default: 3773).
 * @param token - Bearer token the core should require (passed via env).
 * @param options.handleSignals - Install stop-and-exit signal handlers
 *   (default true).
 * @param options.writeTokenFile - Write ~/.bindu/core-<port>.token once
 *   the core is ready (default true; bindufy() passes false when the token
 *   came from the user's GRPC__TOKEN).
 * @param options.tokenFileHome - Home folder for the token file (tests).
 * @returns The child process and the actual ports.
 * @throws CorePortInUseError if the port is taken before we start, or
 *   another core took it while ours was starting (two agents started at
 *   the same moment): the caller then uses that core.
 * @throws Error if the core exits, or is not ready within 30s.
 */
export async function launchCore(
  grpcPort: number = 3774,
  httpPort: number = 3773,
  token?: string,
  options: { handleSignals?: boolean; writeTokenFile?: boolean; tokenFileHome?: string } = {}
): Promise<{ process: ChildProcess; grpcPort: number; httpPort: number }> {
  if (await isPortOpen(grpcPort)) {
    throw new CorePortInUseError(grpcPort);
  }

  // Written only once our core is up and answers to our token (below).
  let tokenFile: CoreTokenFile | undefined;

  const { command, args, env } = buildCoreSpawnSpec(grpcPort, token);

  console.log(`Starting Bindu core: ${command} ${args.join(" ")}`);

  const child = spawn(command, args, {
    stdio: ["ignore", "pipe", "pipe"],
    detached: false,
    env,
  });

  // Stop the child when this process exits, however it exits. Installed
  // before anything can await, so no window leaves the child behind.
  const stopChild = () => {
    removeCoreTokenFile(tokenFile);
    if (child.exitCode === null && child.signalCode === null) {
      child.kill("SIGTERM");
    }
  };
  process.on("exit", stopChild);
  if (options.handleSignals !== false) {
    for (const signal of STOP_SIGNALS) {
      process.once(signal, () => {
        stopChild();
        process.exit(signalExitCode(signal));
      });
    }
  }

  // Pipe core output to console with prefix
  child.stdout?.on("data", (data: Buffer) => {
    const lines = data.toString().trim().split("\n");
    lines.forEach((line: string) => console.log(`[bindu-core] ${line}`));
  });

  child.stderr?.on("data", (data: Buffer) => {
    const lines = data.toString().trim().split("\n");
    lines.forEach((line: string) => console.error(`[bindu-core] ${line}`));
  });

  child.on("error", (err: Error) => {
    console.error(
      `Failed to start Bindu core: ${err.message}\n` +
        "Make sure Bindu is installed: pip install bindu[grpc]"
    );
    process.exit(1);
  });

  let exited = false;
  child.once("exit", () => removeCoreTokenFile(tokenFile));
  const exitedEarly = new Promise<never>((_, reject) => {
    child.once("exit", (code: number | null, signal: string | null) => {
      exited = true;
      reject(
        new Error(
          `Bindu core exited (${code !== null ? `code ${code}` : signal}) ` +
            `before its gRPC port ${grpcPort} was ready. ` +
            "See the [bindu-core] lines above for the reason."
        )
      );
    });
  });
  exitedEarly.catch(() => undefined); // handled by the race below

  child.on("exit", (code: number | null) => {
    if (code !== null && code !== 0) {
      console.error(`Bindu core exited with code ${code}`);
    }
  });

  // Wait for the gRPC server to be ready, or for the child to die first.
  console.log(`Waiting for Bindu core gRPC on port ${grpcPort}...`);
  try {
    await Promise.race([
      waitForPort(grpcPort, LOOPBACK_HOST, 30000, () => exited),
      exitedEarly,
    ]);
    if (exited) {
      await exitedEarly;
    }
  } catch (err) {
    // Exited, but the port is open: another agent's core started at the
    // same moment and won the port. Use that one.
    if (exited && (await isPortOpen(grpcPort))) {
      throw new CorePortInUseError(grpcPort);
    }
    throw err;
  }

  // The port is open; make sure it is OUR core (it answers to our token)
  // and not one another agent started at the same moment.
  if (token && !(await answersToToken(grpcPort, token))) {
    stopChild();
    throw new CorePortInUseError(grpcPort);
  }
  console.log("Bindu core is ready.");

  // Let other agents of this user find the token of the core we started
  // (~/.bindu/core-<port>.token, mode 0600, with the core's pid). Removed
  // when we or the core exit. Never written for a user-supplied token.
  if (token && options.writeTokenFile !== false && child.pid !== undefined) {
    try {
      tokenFile = writeCoreTokenFile(grpcPort, token, child.pid, options.tokenFileHome);
    } catch (err: any) {
      console.error(
        `  Could not write the core token file (${err?.message ?? err}); ` +
          "other agents on this machine will need GRPC__TOKEN to share this core."
      );
    }
  }

  return { process: child, grpcPort, httpPort };
}
