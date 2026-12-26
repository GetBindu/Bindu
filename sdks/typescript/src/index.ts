/**
 * @bindu/sdk — Transform any TypeScript agent into a Bindu microservice.
 *
 * This is the main entry point for the TypeScript SDK. Developers import
 * bindufy() and call it with their config and handler — just like the
 * Python version. The SDK handles all gRPC plumbing internally.
 *
 * Example:
 *   import { bindufy } from '@bindu/sdk';
 *
 *   bindufy({
 *     author: 'dev@example.com',
 *     name: 'my-agent',
 *     deployment: { url: 'http://localhost:3773', expose: true },
 *   }, async (messages) => {
 *     return `Echo: ${messages[messages.length - 1].content}`;
 *   });
 */

import * as fs from "fs";
import * as path from "path";
import * as yaml from "yaml" ;
import {
  CorePortInUseError,
  resolveCallbackHost,
  STOP_SIGNALS,
  addressPort,
  launchCore,
  planCoreConnection,
} from "./core-launcher";
import { registerAgent, unregisterAgent } from "./client";
import { coreTokenPath, waitForCoreTokenFile } from "./core-token-file";
import { heartbeatOnce } from "./heartbeat";
import { startAgentHandlerServer } from "./server";
import type {
  BinduConfig,
  ChatMessage,
  HandlerResponse,
  MessageHandler,
  RegistrationResult,
  SkillConfig,
} from "./types";

// Re-export types for developer use
export type {
  BinduConfig,
  ChatMessage,
  HandlerResponse,
  MessageHandler,
  RegistrationResult,
  SkillConfig,
};

/**
 * Load skills from file paths or inline definitions.
 *
 * For file paths, reads the skill.yaml or SKILL.md content from disk
 * and includes it in the registration request so the Python core
 * doesn't need filesystem access to the SDK's project.
 */
function loadSkills(
  skills: SkillConfig[] | undefined,
  baseDir: string
): any[] {
  if (!skills || skills.length === 0) return [];

  return skills.map((skill) => {
    if (typeof skill === "string") {
      // File path — read content
      const skillDir = path.resolve(baseDir, skill);
      const yamlPath = path.join(skillDir, "skill.yaml");
      const mdPath = path.join(skillDir, "SKILL.md");

      let rawContent = "";
      let format = "yaml";
      let name = path.basename(skill);
      let description = `Skill: ${name}`;

      if (fs.existsSync(yamlPath)) {
        rawContent = fs.readFileSync(yamlPath, "utf-8");
        format = "yaml";
        try {
          const parsed = yaml.parse(rawContent);
          name = parsed.name || name;
          description = parsed.description || description;
        } catch {
          // Use defaults if YAML parsing fails
        }
      } else if (fs.existsSync(mdPath)) {
        rawContent = fs.readFileSync(mdPath, "utf-8");
        format = "markdown";
      }

      return {
        name,
        description,
        tags: [],
        input_modes: ["text/plain"],
        output_modes: ["text/plain"],
        raw_content: rawContent,
        format,
      };
    } else {
      // Inline skill definition
      return {
        name: skill.name,
        description: skill.description,
        tags: skill.tags || [],
        input_modes: skill.input_modes || ["text/plain"],
        output_modes: skill.output_modes || ["text/plain"],
        version: skill.version || "1.0.0",
        author: skill.author || "",
      };
    }
  });
}

/**
 * Transform a TypeScript agent into a Bindu microservice.
 *
 * This function:
 *   1. Launches the Bindu Python core as a child process
 *   2. Starts a gRPC server for receiving HandleMessages calls
 *   3. Registers the agent with the core via RegisterAgent
 *   4. Keeps the process alive, handling tasks via gRPC
 *
 * The developer sees one function call, one terminal — all infrastructure
 * is handled internally.
 *
 * @param config - Agent configuration (author, name, deployment, skills, etc.)
 * @param handler - The handler function that processes messages.
 * @returns Registration result with agent_id, DID, and A2A URL.
 */
export async function bindufy(
  config: BinduConfig,
  handler: MessageHandler
): Promise<RegistrationResult> {
  // 127.0.0.1, not "localhost": the core binds IPv4 loopback, and
  // "localhost" may resolve to ::1, which can belong to another process.
  // A non-loopback core is someone else's: no local core, and only a token
  // the user supplied (GRPC__TOKEN) is sent there.
  const plan = planCoreConnection(config.coreAddress);
  const coreAddress = plan.address;
  let coreToken = plan.token;
  const callbackPort = config.callbackPort || 0; // 0 = auto-assign
  // Checked before anything starts: a remote core needs a callback host it
  // can reach (throws otherwise).
  const callbackHost = resolveCallbackHost(plan.spawnLocalCore, config.callbackHost);

  // Determine the caller's directory for skill resolution
  const callerDir = process.cwd();

  console.log(`\n  Bindufy: ${config.name || "agent"}`);
  console.log(`  Author: ${config.author}`);
  console.log("");

  // Step 1: Launch Bindu Python core (if not already running)
  const grpcPort = addressPort(coreAddress);
  const httpPort = config.deployment?.url
    ? parseInt(new URL(config.deployment.url).port || "3773")
    : 3773;

  // coreToken (from the plan above) is the shared secret for the core's
  // registration port: for a local core, fresh per launch and handed to the
  // core via env (never argv); it is sent on every call.

  // On SIGINT (Ctrl+C), SIGTERM, SIGHUP (terminal closed) or SIGQUIT:
  // unregister (so a restart finds the name free at once), stop the handler
  // server, then exit. Exiting also stops the core child process (see
  // launchCore). Installed before the core is spawned, so a signal at any
  // point of startup still stops the child.
  let agentId: string | undefined;
  let callbackAddress: string | undefined;
  let agentServer: { forceShutdown(): void } | undefined;
  let heartbeatInterval: NodeJS.Timeout | undefined;
  let shuttingDown = false;
  const shutdown = async (code = 0, unregister = true) => {
    if (shuttingDown) return;
    shuttingDown = true;
    if (heartbeatInterval) clearInterval(heartbeatInterval);
    if (agentId && unregister) {
      try {
        // With our callback address, so the core ignores this if a newer
        // process of the same agent has replaced us.
        await unregisterAgent(coreAddress, agentId, coreToken, 2000, callbackAddress);
      } catch {
        // The core may already be gone (it shares our Ctrl+C); exit anyway.
      }
    }
    agentServer?.forceShutdown();
    process.exit(code);
  };
  for (const signal of STOP_SIGNALS) {
    process.on(signal, () => void shutdown(0));
  }

  // ownsCore: this process started the core (it stops when we exit).
  // tokenFromFile: we share another agent's core using its token file.
  let ownsCore = false;
  let tokenFromFile = false;
  if (plan.spawnLocalCore) {
    try {
      await launchCore(grpcPort, httpPort, coreToken, {
        handleSignals: false,
        writeTokenFile: !plan.userSuppliedToken,
      });
      ownsCore = true;
    } catch (err: any) {
      if (!(err instanceof CorePortInUseError)) {
        throw err;
      }
      // A core is already listening on that port: register with it. Without
      // GRPC__TOKEN, use the token a bindufy() of this user wrote for it.
      if (!plan.userSuppliedToken) {
        // The other agent may still be writing it (both started together).
        const fromFile = await waitForCoreTokenFile(grpcPort, 5000); // throws if unsafe
        if (!fromFile) {
          throw new Error(
            `Port ${grpcPort} on 127.0.0.1 is already used by a Bindu core that ` +
              `another process started, and there is no token file for it ` +
              `(${coreTokenPath(grpcPort)}). Either set the same GRPC__TOKEN for ` +
              "both agents (and for that core), or give this agent another core " +
              'address, for example coreAddress: "127.0.0.1:3775".'
          );
        }
        coreToken = fromFile;
        tokenFromFile = true;
        console.log(
          `  Using the Bindu core already on port ${grpcPort} (token from ${coreTokenPath(grpcPort)})`
        );
      } else {
        console.log(`  ${err.message}`);
      }
    }
  } else {
    console.log(`  Using the Bindu core at ${coreAddress} (no local core started)`);
  }

  // Step 2: Start AgentHandler gRPC server (receives HandleMessages from core)
  const handlerServer = await startAgentHandlerServer(handler, callbackPort);
  agentServer = handlerServer.server;
  const boundPort = handlerServer.port;
  console.log(`  AgentHandler gRPC server on :${boundPort}`);

  // Step 3: Load skills from filesystem
  const skills = loadSkills(config.skills, callerDir);

  // Step 4: Build config JSON (matches Python bindufy config format)
  const configForCore: Record<string, any> = {
    author: config.author,
    name: config.name,
    description: config.description || `Agent: ${config.name}`,
    version: config.version || "1.0.0",
    deployment: config.deployment,
    kind: config.kind || "agent",
    debug_mode: config.debug_mode || false,
    telemetry: config.telemetry !== undefined ? config.telemetry : true,
    num_history_sessions: config.num_history_sessions || 10,
  };

  if (config.capabilities) {
    configForCore.capabilities = config.capabilities;
  }
  if (config.execution_cost) {
    configForCore.execution_cost = config.execution_cost;
  }
  if (config.extra_metadata) {
    configForCore.extra_metadata = config.extra_metadata;
  }

  // Step 5: Register with Bindu core
  // The handler server binds 0.0.0.0 (IPv4). A local core gets the IPv4
  // loopback address, which always reaches it; a remote core gets
  // callbackHost.
  callbackAddress = `${callbackHost}:${boundPort}`;
  const configJson = JSON.stringify(configForCore);
  console.log(`  Registering with Bindu core at ${coreAddress}...`);

  const result = await registerAgent(
    coreAddress,
    configJson,
    skills,
    callbackAddress,
    coreToken
  );

  console.log("");
  console.log(`  Agent registered successfully!`);
  console.log(`  Agent ID: ${result.agentId}`);
  console.log(`  DID:      ${result.did}`);
  console.log(`  A2A URL:  ${result.agentUrl}`);
  console.log("");
  console.log("  Waiting for messages...\n");

  // Step 6: Start heartbeat loop. Never silent:
  // - a core that forgot the agent gets one re-registration (exit 1 if
  //   that fails);
  // - replaced by a newer process of the same agent: stop serving; exit 0
  //   (no unregister), unless this process started the core that others
  //   use, in which case it keeps running only to keep that core up;
  // - an agent sharing another agent's core whose core went away re-reads
  //   the token file and registers once with the new core (a new token),
  //   else exits 1; the same token means the same core, so it only waits;
  // - otherwise an unreachable core is reported once per outage.
  agentId = result.agentId;
  const registeredCallback = callbackAddress;
  let heartbeatBusy = false;
  let unreachableReported = false;
  const stopServing = () => {
    if (heartbeatInterval) clearInterval(heartbeatInterval);
    agentServer?.forceShutdown();
    agentId = undefined; // nothing left to unregister on Ctrl+C
  };
  heartbeatInterval = setInterval(async () => {
    if (heartbeatBusy || shuttingDown || !agentId) return;
    heartbeatBusy = true;
    try {
      const outcome = await heartbeatOnce({
        coreAddress,
        agentId,
        token: coreToken,
        callbackAddress: registeredCallback,
        configJson,
        skills,
      });
      if (outcome.kind === "ok") {
        unreachableReported = false;
      } else if (outcome.kind === "reregistered") {
        console.error(
          `  The Bindu core no longer knew agent ${agentId} (did it restart?); ` +
            `registered again as ${outcome.agentId}.`
        );
        agentId = outcome.agentId;
      } else if (outcome.kind === "failed") {
        console.error(
          `  The Bindu core no longer knows agent ${agentId}, and registering ` +
            `again failed: ${outcome.message}. Exiting.`
        );
        await shutdown(1, false);
      } else if (outcome.kind === "replaced") {
        if (ownsCore) {
          stopServing();
          console.error(
            "  This process was replaced by a newer registration of the same " +
              `agent (another process): ${outcome.message}. It no longer serves ` +
              `the agent, but keeps running because the Bindu core on port ` +
              `${grpcPort} that it started may be used by other agents. Stop it ` +
              "with Ctrl+C when they no longer need that core."
          );
        } else {
          console.error(
            "  This process was replaced by a newer registration of the same " +
              `agent (another process): ${outcome.message}. Stopping this one.`
          );
          await shutdown(0, false);
        }
      } else if (tokenFromFile) {
        // The core we shared went away or restarted with a new token.
        const fresh = await waitForCoreTokenFile(grpcPort, sharedCoreWaitMs());
        if (fresh && fresh === coreToken) {
          // Same token: the same core is still running, and this heartbeat
          // only failed in transit. Registering again here could take the
          // agent back from a newer process that replaced this one (the
          // missed heartbeat may have been the one saying so); wait for the
          // next heartbeat instead.
          if (!unreachableReported) {
            unreachableReported = true;
            console.error(`  Heartbeat to the Bindu core failed: ${outcome.message}`);
          }
          return;
        }
        try {
          if (!fresh) throw new Error("no running core with a token file");
          const again = await registerAgent(
            coreAddress,
            configJson,
            skills,
            registeredCallback,
            fresh
          );
          coreToken = fresh;
          agentId = again.agentId;
          console.error(
            `  The Bindu core on port ${grpcPort} changed; registered again with ` +
              "the new core."
          );
        } catch (err: any) {
          console.error(
            `  The Bindu core on port ${grpcPort} that this agent shared (started ` +
              `by another agent) is gone (${err?.message ?? err}), and no new core ` +
              "took its place. Exiting; start this agent again to give it its own core."
          );
          await shutdown(1, false);
        }
      } else if (!unreachableReported) {
        unreachableReported = true;
        console.error(`  Heartbeat to the Bindu core failed: ${outcome.message}`);
      }
    } finally {
      heartbeatBusy = false;
    }
  }, heartbeatIntervalMs());

  return result;
}

/** Heartbeat period: 30 s (BINDU_HEARTBEAT_INTERVAL_MS overrides, for tests). */
function heartbeatIntervalMs(): number {
  const value = Number(process.env.BINDU_HEARTBEAT_INTERVAL_MS);
  return Number.isFinite(value) && value >= 100 ? value : 30000;
}

/** How long a sharing agent waits for a restarted core's token file. */
function sharedCoreWaitMs(): number {
  const value = Number(process.env.BINDU_SHARED_CORE_WAIT_MS);
  return Number.isFinite(value) && value >= 0 ? value : 10000;
}
