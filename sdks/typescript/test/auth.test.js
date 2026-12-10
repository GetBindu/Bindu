// Tests for the SDK <-> core bearer-token handshake and the core lifecycle.
// Run with `npm test` (builds first, then `node --test test/`).
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("fs");
const net = require("net");
const os = require("os");
const path = require("path");
const { spawn } = require("child_process");
const grpc = require("@grpc/grpc-js");
const protoLoader = require("@grpc/proto-loader");

const { resolveCoreToken, authMetadata, CORE_TOKEN_ENV } = require("../dist/auth");
const {
  buildCoreSpawnSpec,
  isPortOpen,
  launchCore,
  CorePortInUseError,
  normalizeCoreAddress,
  addressPort,
  isLoopbackAddress,
  planCoreConnection,
  resolveCallbackHost,
} = require("../dist/core-launcher");
const {
  registerAgent,
  sendHeartbeat,
  unregisterAgent,
  DEFAULT_REGISTER_RETRY,
  CALLBACK_METADATA_KEY,
  registerCallTimeoutMs,
} = require("../dist/client");
const {
  coreTokenPath,
  writeCoreTokenFile,
  readCoreTokenFile,
  removeCoreTokenFile,
  CoreTokenFileError,
} = require("../dist/core-token-file");
const { execFileSync } = require("child_process");

/** The pid of a process that has already exited. */
function deadPid() {
  return Number(execFileSync(process.execPath, ["-e", "process.stdout.write(String(process.pid))"]).toString());
}
const { heartbeatOnce } = require("../dist/heartbeat");

const PROTO_PATH = path.resolve(__dirname, "..", "proto", "agent_handler.proto");
const binduGrpc = grpc.loadPackageDefinition(
  protoLoader.loadSync(PROTO_PATH, { keepCase: true, defaults: true })
).bindu.grpc;

/** Start a fake core that records each call's method and authorization. */
function startFakeCore(requiredToken) {
  const seen = [];
  const check = (call) => {
    const values = call.metadata.get("authorization");
    seen.push({ method: call.getPath(), authorization: values[0], request: call.request });
    if (requiredToken && values[0] !== `Bearer ${requiredToken}`) {
      return { code: grpc.status.UNAUTHENTICATED, message: "bad token" };
    }
    return null;
  };
  const server = new grpc.Server();
  server.addService(binduGrpc.BinduService.service, {
    RegisterAgent: (call, cb) => {
      const err = check(call);
      if (err) return cb(err);
      cb(null, { success: true, agent_id: "id-1", did: "did:bindu:x", agent_url: "http://x" });
    },
    Heartbeat: (call, cb) => {
      const err = check(call);
      if (err) return cb(err);
      cb(null, { acknowledged: true, server_timestamp: Date.now() });
    },
    UnregisterAgent: (call, cb) => {
      const err = check(call);
      if (err) return cb(err);
      cb(null, { success: true });
    },
  });
  return new Promise((resolve, reject) => {
    server.bindAsync("127.0.0.1:0", grpc.ServerCredentials.createInsecure(), (err, port) => {
      if (err) return reject(err);
      resolve({ server, port, address: `127.0.0.1:${port}`, seen });
    });
  });
}

function freePort() {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

test("resolveCoreToken generates a fresh 256-bit token per launch", () => {
  const a = resolveCoreToken({});
  const b = resolveCoreToken({});
  assert.notEqual(a, b);
  assert.equal(Buffer.from(a, "base64url").length, 32);
  assert.ok(a.length >= 32, "long enough for a non-loopback core");
});

test("resolveCoreToken honours an operator-provided GRPC__TOKEN", () => {
  assert.equal(resolveCoreToken({ [CORE_TOKEN_ENV]: "operator-token" }), "operator-token");
});

test("authMetadata sets a Bearer header only when there is a token", () => {
  assert.deepEqual(authMetadata("t0k").get("authorization"), ["Bearer t0k"]);
  assert.deepEqual(authMetadata(undefined).get("authorization"), []);
});

test("the token goes to the core via env, never argv", () => {
  const token = "super-secret-token-value";
  for (const [binduPath, uv] of [["/usr/local/bin/bindu", false], [null, true], [null, false]]) {
    const spec = buildCoreSpawnSpec(3824, token, { PATH: "/bin" }, binduPath, uv);
    assert.ok(!spec.args.join(" ").includes(token), `token leaked into argv: ${spec.args}`);
    assert.ok(spec.args.includes("--grpc"));
    assert.equal(spec.env[CORE_TOKEN_ENV], token);
    assert.equal(spec.env.PATH, "/bin");
  }
});

test("spawned core is pinned to loopback unless GRPC__HOST is set", () => {
  const pinned = buildCoreSpawnSpec(3824, "t", {}, "/bin/bindu", false);
  assert.equal(pinned.env.GRPC__HOST, "127.0.0.1");
  const custom = buildCoreSpawnSpec(3824, "t", { GRPC__HOST: "10.0.0.5" }, "/bin/bindu", false);
  assert.equal(custom.env.GRPC__HOST, "10.0.0.5");
});

test("every client call carries authorization: Bearer <token>", async () => {
  const token = resolveCoreToken({});
  const core = await startFakeCore(token);
  try {
    const result = await registerAgent(core.address, "{}", [], "localhost:1", token);
    assert.equal(result.agentId, "id-1");
    await sendHeartbeat(core.address, "id-1", token);
    assert.equal(await unregisterAgent(core.address, "id-1", token), true);
    assert.deepEqual(
      core.seen.map((s) => s.authorization),
      [`Bearer ${token}`, `Bearer ${token}`, `Bearer ${token}`]
    );
  } finally {
    core.server.forceShutdown();
  }
});

test("a token-protected core rejects a wrong token with a helpful error", async () => {
  const core = await startFakeCore("right-token");
  try {
    await assert.rejects(
      registerAgent(core.address, "{}", [], "localhost:1", "wrong-token"),
      /GRPC__TOKEN/
    );
    await assert.rejects(sendHeartbeat(core.address, "id-1", "wrong-token"), (err) => {
      return err.code === grpc.status.UNAUTHENTICATED;
    });
  } finally {
    core.server.forceShutdown();
  }
});

test("calls without a token still work against a token-less core", async () => {
  const core = await startFakeCore(null);
  try {
    const result = await registerAgent(core.address, "{}", [], "localhost:1");
    assert.equal(result.agentId, "id-1");
    assert.equal(core.seen[0].authorization, undefined);
  } finally {
    core.server.forceShutdown();
  }
});

test("unregisterAgent gives up after its deadline", async () => {
  // A listener that accepts TCP but never speaks HTTP/2.
  const sockets = [];
  const silent = net.createServer((sock) => sockets.push(sock));
  await new Promise((r) => silent.listen(0, "127.0.0.1", r));
  const started = Date.now();
  try {
    await assert.rejects(
      unregisterAgent(`127.0.0.1:${silent.address().port}`, "id-1", "t", 300)
    );
    assert.ok(Date.now() - started < 5000);
  } finally {
    sockets.forEach((sock) => sock.destroy());
    silent.close();
  }
});

test("isPortOpen tells a listening port from a free one", async () => {
  const core = await startFakeCore(null);
  try {
    assert.equal(await isPortOpen(core.port, "127.0.0.1"), true);
  } finally {
    core.server.forceShutdown();
  }
  assert.equal(await isPortOpen(await freePort(), "127.0.0.1"), false);
});

test("launchCore does not start a second core on a port that is taken", async () => {
  const core = await startFakeCore(null);
  try {
    await assert.rejects(launchCore(core.port, 3773, "t"), (err) => {
      assert.ok(err instanceof CorePortInUseError);
      assert.match(err.message, /already in use/);
      assert.match(err.message, /GRPC__TOKEN/);
      return true;
    });
  } finally {
    core.server.forceShutdown();
  }
});

test("launchCore fails clearly when the core exits before its port is ready", async () => {
  // A fake `bindu` executable that dies at once, like a core that cannot bind.
  const binDir = fs.mkdtempSync(path.join(os.tmpdir(), "bindu-fake-"));
  const fake = path.join(binDir, "bindu");
  fs.writeFileSync(fake, "#!/bin/sh\necho 'cannot bind' >&2\nexit 3\n", { mode: 0o755 });
  const savedPath = process.env.PATH;
  process.env.PATH = `${binDir}${path.delimiter}${savedPath}`;
  const started = Date.now();
  try {
    await assert.rejects(launchCore(await freePort(), 3773, "t", { handleSignals: false, tokenFileHome: binDir }), (err) => {
      assert.match(err.message, /exited \(code 3\) before its gRPC port \d+ was ready/);
      return true;
    });
    assert.ok(Date.now() - started < 10000, "did not wait for the 30s timeout");
  } finally {
    process.env.PATH = savedPath;
    fs.rmSync(binDir, { recursive: true, force: true });
  }
});

test("bindufy() registers with the token and unregisters on SIGTERM", async () => {
  const token = resolveCoreToken({});
  const core = await startFakeCore(token);
  const script = `
    const { bindufy } = require(${JSON.stringify(path.resolve(__dirname, "..", "dist"))});
    bindufy({
      author: "dev@example.com",
      name: "lifecycle-agent",
      deployment: { url: "http://127.0.0.1:3826", expose: true },
      coreAddress: "127.0.0.1:${core.port}",
    }, async () => "ok").then(() => console.log("READY"));
  `;
  const child = spawn(process.execPath, ["-e", script], {
    env: { ...process.env, [CORE_TOKEN_ENV]: token },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let output = "";
  child.stdout.on("data", (d) => (output += d));
  child.stderr.on("data", (d) => (output += d));
  try {
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`no READY:\n${output}`)), 15000);
      child.stdout.on("data", () => {
        if (output.includes("READY")) {
          clearTimeout(timer);
          resolve();
        }
      });
      child.once("exit", (code) => reject(new Error(`exited ${code}:\n${output}`)));
    });
    assert.match(output, /already in use/, "used the running core, did not spawn one");

    const exitCode = await new Promise((resolve) => {
      child.once("exit", (code) => resolve(code));
      child.kill("SIGTERM");
    });
    assert.equal(exitCode, 0, output);

    const methods = core.seen.map((s) => s.method.split("/").pop());
    assert.deepEqual(methods, ["RegisterAgent", "UnregisterAgent"]);
    assert.ok(core.seen.every((s) => s.authorization === `Bearer ${token}`));
    assert.equal(core.seen[1].request.agent_id, "id-1");
    const sent = JSON.parse(core.seen[0].request.config_json);
    assert.equal(sent.name, "lifecycle-agent");
  } finally {
    if (child.exitCode === null) child.kill("SIGKILL");
    core.server.forceShutdown();
  }
});

/** A fake `bindu` that records its PID and then never opens the port. */
function fakeSlowCore() {
  const binDir = fs.mkdtempSync(path.join(os.tmpdir(), "bindu-slow-"));
  const pidFile = path.join(binDir, "core.pid");
  fs.writeFileSync(
    path.join(binDir, "bindu"),
    '#!/bin/sh\necho $$ > "$FAKE_CORE_PIDFILE"\nexec sleep 30\n',
    { mode: 0o755 }
  );
  return { binDir, pidFile };
}

function isAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

/** Run `script` in a child node, signal it once the fake core started. */
async function signalDuringStartup(script, signal = "SIGTERM") {
  const { binDir, pidFile } = fakeSlowCore();
  const child = spawn(process.execPath, ["-e", script], {
    env: {
      ...process.env,
      HOME: binDir,
      PATH: `${binDir}${path.delimiter}${process.env.PATH}`,
      FAKE_CORE_PIDFILE: pidFile,
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let output = "";
  child.stdout.on("data", (d) => (output += d));
  child.stderr.on("data", (d) => (output += d));
  try {
    const started = Date.now();
    while (!fs.existsSync(pidFile) || fs.readFileSync(pidFile, "utf8").trim() === "") {
      if (Date.now() - started > 10000) throw new Error(`core never started:\n${output}`);
      await new Promise((r) => setTimeout(r, 50));
    }
    const corePid = Number(fs.readFileSync(pidFile, "utf8").trim());
    assert.ok(isAlive(corePid));
    const exitCode = await new Promise((resolve) => {
      child.once("exit", (code) => resolve(code));
      child.kill(signal);
    });
    const deadline = Date.now() + 3000;
    while (isAlive(corePid) && Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 50));
    }
    return { exitCode, coreAlive: isAlive(corePid), corePid, output };
  } finally {
    if (child.exitCode === null) child.kill("SIGKILL");
    fs.rmSync(binDir, { recursive: true, force: true });
  }
}

const DIST = JSON.stringify(path.resolve(__dirname, "..", "dist"));

const STOP = process.platform === "win32"
  ? ["SIGINT", "SIGTERM", "SIGHUP"]
  : ["SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT"];

test("STOP_SIGNALS covers SIGHUP and SIGQUIT", () => {
  assert.deepEqual(require("../dist/core-launcher").STOP_SIGNALS, STOP);
});

for (const signal of STOP) {
  test(`${signal} while launchCore() waits for the core stops the core`, async () => {
    const port = await freePort();
    const result = await signalDuringStartup(
      `require(${DIST} + "/core-launcher").launchCore(${port}, 3773, "t");`,
      signal
    );
    if (result.coreAlive) process.kill(result.corePid, "SIGKILL");
    assert.equal(result.coreAlive, false, `core left running:\n${result.output}`);
    assert.equal(result.exitCode, 128 + os.constants.signals[signal], result.output);
  });

  test(`${signal} while bindufy() starts the core stops the core`, async () => {
    const port = await freePort();
    const result = await signalDuringStartup(
      `require(${DIST}).bindufy({
        author: "dev@example.com",
        name: "startup-agent",
        deployment: { url: "http://127.0.0.1:3826", expose: true },
        coreAddress: "127.0.0.1:${port}",
      }, async () => "ok");`,
      signal
    );
    if (result.coreAlive) process.kill(result.corePid, "SIGKILL");
    assert.equal(result.coreAlive, false, `core left running:\n${result.output}`);
    assert.equal(result.exitCode, 0, result.output);
  });
}

/** A fake core whose RegisterAgent answers RESOURCE_EXHAUSTED `busy` times. */
function startBusyCore(busy) {
  let calls = 0;
  const server = new grpc.Server();
  server.addService(binduGrpc.BinduService.service, {
    RegisterAgent: (call, cb) => {
      calls += 1;
      if (calls <= busy) {
        return cb({ code: grpc.status.RESOURCE_EXHAUSTED, message: "busy" });
      }
      cb(null, { success: true, agent_id: "id-1", did: "did:bindu:x", agent_url: "http://x" });
    },
    Heartbeat: (call, cb) => cb(null, { acknowledged: true }),
    UnregisterAgent: (call, cb) => cb(null, { success: true }),
  });
  return new Promise((resolve, reject) => {
    server.bindAsync("127.0.0.1:0", grpc.ServerCredentials.createInsecure(), (err, port) => {
      if (err) return reject(err);
      resolve({ server, address: `127.0.0.1:${port}`, calls: () => calls });
    });
  });
}

test("registerAgent retries RESOURCE_EXHAUSTED with backoff", async () => {
  const core = await startBusyCore(2);
  try {
    const result = await registerAgent(core.address, "{}", [], "localhost:1", "t", {
      attempts: 4,
      baseDelayMs: 20,
    });
    assert.equal(result.agentId, "id-1");
    assert.equal(core.calls(), 3);
  } finally {
    core.server.forceShutdown();
  }
});

test("by default registerAgent keeps retrying a busy core for about 30 s", () => {
  assert.equal(DEFAULT_REGISTER_RETRY.budgetMs, 30000);
  assert.ok(DEFAULT_REGISTER_RETRY.maxDelayMs <= 5000);
  // 0.5, 1, 2, 4, 5, 5, ... s: about 9 attempts fit in the budget.
});

test("registerAgent stops when its time budget is spent", async () => {
  const core = await startBusyCore(1000);
  const started = Date.now();
  try {
    await assert.rejects(
      registerAgent(core.address, "{}", [], "localhost:1", "t", {
        baseDelayMs: 20,
        maxDelayMs: 40,
        budgetMs: 400,
      }),
      (err) =>
        err.code === grpc.status.RESOURCE_EXHAUSTED && /stayed busy/.test(err.message)
    );
    const elapsed = Date.now() - started;
    assert.ok(elapsed >= 300 && elapsed < 2000, `elapsed ${elapsed} ms`);
    assert.ok(core.calls() > 5, `only ${core.calls()} attempts`);
  } finally {
    core.server.forceShutdown();
  }
});

test("registerAgent gives up after its attempts", async () => {
  const core = await startBusyCore(100);
  try {
    await assert.rejects(
      registerAgent(core.address, "{}", [], "localhost:1", "t", { attempts: 3, baseDelayMs: 10 }),
      (err) => err.code === grpc.status.RESOURCE_EXHAUSTED && /busy/.test(err.message)
    );
    assert.equal(core.calls(), 3);
  } finally {
    core.server.forceShutdown();
  }
});

test("a RegisterAgent call that never answers fails at its deadline", async () => {
  // A core that accepts the connection but never answers RegisterAgent.
  let calls = 0;
  const server = new grpc.Server();
  server.addService(binduGrpc.BinduService.service, {
    RegisterAgent: () => {
      calls++; // never answers
    },
    Heartbeat: (_call, cb) => cb(null, { acknowledged: true }),
    UnregisterAgent: (_call, cb) => cb(null, { success: true }),
  });
  const port = await new Promise((resolve, reject) =>
    server.bindAsync("127.0.0.1:0", grpc.ServerCredentials.createInsecure(), (e, p) =>
      e ? reject(e) : resolve(p)
    )
  );
  const started = Date.now();
  try {
    await assert.rejects(
      registerAgent(`127.0.0.1:${port}`, "{}", [], "127.0.0.1:1", "t", {
        callTimeoutMs: 300,
        budgetMs: 400,
      }),
      (err) => err.code === grpc.status.DEADLINE_EXCEEDED && /BINDU_REGISTER_TIMEOUT_MS/.test(err.message)
    );
    const elapsed = Date.now() - started;
    assert.ok(elapsed >= 250 && elapsed < 2000, `elapsed ${elapsed} ms`);
    assert.equal(calls, 1, "a timed-out registration was retried");
  } finally {
    server.forceShutdown();
  }
});

test("the RegisterAgent deadline outlasts the core's 30 s startup wait", () => {
  assert.equal(registerCallTimeoutMs({}), 60000);
  assert.equal(registerCallTimeoutMs({ BINDU_REGISTER_TIMEOUT_MS: "90000" }), 90000);
  assert.equal(registerCallTimeoutMs({ BINDU_REGISTER_TIMEOUT_MS: "nope" }), 60000);
});

test("registerAgent does not retry other errors", async () => {
  const core = await startFakeCore("right-token");
  try {
    await assert.rejects(registerAgent(core.address, "{}", [], "localhost:1", "wrong"));
    assert.equal(core.seen.length, 1);
  } finally {
    core.server.forceShutdown();
  }
});

test("the core address defaults to 127.0.0.1 and never dials 'localhost'", () => {
  assert.equal(normalizeCoreAddress(undefined), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress(""), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("localhost:3774"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("LocalHost:4000"), "127.0.0.1:4000");
  assert.equal(normalizeCoreAddress("127.0.0.1:3774"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("10.0.0.5:3774"), "10.0.0.5:3774");
  assert.equal(normalizeCoreAddress("[::1]:3774"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("[0:0:0:0:0:0:0:1]:3774"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("127.0.0.2:3774"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("[::2]:3774"), "[::2]:3774");
  assert.equal(normalizeCoreAddress("localhost"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("localhost.:3774"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("LOCALHOST.:5"), "127.0.0.1:5");
  assert.equal(normalizeCoreAddress("dns:///localhost:3774"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("dns:localhost:3774"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("DNS://8.8.8.8/localhost:6"), "127.0.0.1:6");
  assert.equal(normalizeCoreAddress("agent.localhost:7"), "127.0.0.1:7");
  assert.equal(normalizeCoreAddress("dns:///core.example.com:443"), "core.example.com:443");
  assert.equal(normalizeCoreAddress("notlocalhost:1"), "notlocalhost:1");
  assert.equal(addressPort("[::1]:3999"), 3999);
  assert.equal(addressPort("127.0.0.1:4000"), 4000);
});

/** A raw TCP listener on [::1]:port that counts connections, or null. */
async function ipv6Trap(port) {
  const trap = { connections: 0, sockets: [] };
  const server = net.createServer((sock) => {
    trap.connections += 1;
    trap.sockets.push(sock);
  });
  try {
    await new Promise((resolve, reject) => {
      server.once("error", reject);
      server.listen({ host: "::1", port, ipv6Only: true }, resolve);
    });
  } catch {
    return null;
  }
  trap.close = () => {
    trap.sockets.forEach((sock) => sock.destroy());
    return new Promise((r) => server.close(r));
  };
  return trap;
}

test("planCoreConnection: local core for loopback, user token only for remote", () => {
  const local = planCoreConnection("localhost.:4000", {});
  assert.equal(local.address, "127.0.0.1:4000");
  assert.equal(local.spawnLocalCore, true);
  assert.equal(Buffer.from(local.token, "base64url").length, 32);
  assert.equal(planCoreConnection(undefined, { GRPC__TOKEN: " t " }).token, "t");
  assert.equal(isLoopbackAddress("127.0.0.1:1"), true);
  assert.equal(isLoopbackAddress(normalizeCoreAddress("[::1]:1")), true);
  // Launch, readiness probe and RPCs all use the same address for [::1].
  assert.equal(planCoreConnection("[::1]:4000", {}).address, "127.0.0.1:4000");
  assert.equal(isLoopbackAddress("10.0.0.5:1"), false);

  assert.throws(() => planCoreConnection("192.0.2.10:3774", {}), /GRPC__TOKEN/);
  assert.throws(() => planCoreConnection("core.example.com:3774", { GRPC__TOKEN: "  " }), /not on this machine/);
  const remote = planCoreConnection("core.example.com:3774", { GRPC__TOKEN: "operator-token" });
  assert.deepEqual(remote, {
    address: "core.example.com:3774",
    token: "operator-token",
    spawnLocalCore: false,
    userSuppliedToken: true,
  });
  assert.equal(planCoreConnection("127.0.0.1:1", {}).userSuppliedToken, false);
  assert.equal(planCoreConnection("127.0.0.1:1", { GRPC__TOKEN: "x" }).userSuppliedToken, true);
});

test("callback host: 127.0.0.1 for a local core; a reachable one required for a remote core", () => {
  assert.equal(resolveCallbackHost(true), "127.0.0.1");
  assert.equal(resolveCallbackHost(true, "  "), "127.0.0.1");
  assert.equal(resolveCallbackHost(false, "10.0.0.7"), "10.0.0.7");
  assert.equal(resolveCallbackHost(false, "agent-1.internal"), "agent-1.internal");
  assert.equal(resolveCallbackHost(false, "fd00::7"), "[fd00::7]");
  assert.equal(resolveCallbackHost(false, "[fd00::7]"), "[fd00::7]");
  assert.throws(() => resolveCallbackHost(false), /set callbackHost/);
  for (const loopback of ["127.0.0.1", "localhost", "127.0.0.2", "::1", "[::1]"]) {
    assert.throws(() => resolveCallbackHost(false, loopback), /loopback/, loopback);
  }
  assert.throws(() => resolveCallbackHost(false, "10.0.0.7:5000/x"), /host name or IP/);
  assert.throws(() => resolveCallbackHost(false, "10.0.0.7:5000"), /port is callbackPort/);
});

test("bindufy() with a remote core and no callbackHost fails before starting anything", async () => {
  const { binDir, pidFile } = fakeSlowCore();
  const env = { ...process.env, PATH: `${binDir}${path.delimiter}${process.env.PATH}`, FAKE_CORE_PIDFILE: pidFile, GRPC__TOKEN: "operator-token" };
  const script = `
    require(${DIST}).bindufy({
      author: "dev@example.com",
      name: "remote-agent",
      deployment: { url: "http://127.0.0.1:3826", expose: true },
      coreAddress: "192.0.2.10:3774",
    }, async () => "ok").catch((e) => { console.error("FAILED " + e.message); process.exit(4); });
  `;
  try {
    const result = await new Promise((resolve) => {
      const child = spawn(process.execPath, ["-e", script], { env, stdio: ["ignore", "pipe", "pipe"] });
      let output = "";
      child.stdout.on("data", (d) => (output += d));
      child.stderr.on("data", (d) => (output += d));
      child.on("exit", (code) => resolve({ code, output }));
    });
    assert.equal(result.code, 4, result.output);
    assert.match(result.output, /set callbackHost/);
    assert.doesNotMatch(result.output, /AgentHandler gRPC server|Registering/);
    assert.equal(fs.existsSync(pidFile), false, "a core was started");
  } finally {
    fs.rmSync(binDir, { recursive: true, force: true });
  }
});

test("bindufy() with a remote coreAddress and no GRPC__TOKEN starts nothing", async () => {
  const { binDir, pidFile } = fakeSlowCore();
  const env = { ...process.env, PATH: `${binDir}${path.delimiter}${process.env.PATH}`, FAKE_CORE_PIDFILE: pidFile };
  delete env.GRPC__TOKEN;
  const script = `
    require(${DIST}).bindufy({
      author: "dev@example.com",
      name: "remote-agent",
      deployment: { url: "http://127.0.0.1:3826", expose: true },
      coreAddress: "192.0.2.10:3774",
    }, async () => "ok").catch((e) => { console.error("FAILED " + e.message); process.exit(4); });
  `;
  try {
    const result = await new Promise((resolve) => {
      const child = spawn(process.execPath, ["-e", script], { env, stdio: ["ignore", "pipe", "pipe"] });
      let output = "";
      child.stdout.on("data", (d) => (output += d));
      child.stderr.on("data", (d) => (output += d));
      child.once("exit", (code) => resolve({ code, output }));
    });
    assert.equal(result.code, 4, result.output);
    assert.match(result.output, /not on this machine.*GRPC__TOKEN/s);
    assert.equal(fs.existsSync(pidFile), false, "a local core was started");
  } finally {
    fs.rmSync(binDir, { recursive: true, force: true });
  }
});

test("isPortOpen probes 127.0.0.1, not whatever listens on [::1]", async (t) => {
  const port = await freePort();
  const trap = await ipv6Trap(port);
  if (!trap) return t.skip("no IPv6 loopback");
  try {
    assert.equal(await isPortOpen(port), false);
    assert.equal(trap.connections, 0);
  } finally {
    await trap.close();
  }
});

for (const spelling of [
  "localhost:PORT",
  "localhost.:PORT",
  "LOCALHOST.:PORT",
  "dns:///localhost:PORT",
  "dns:localhost:PORT",
]) {
test(`bindufy('${spelling}') dials 127.0.0.1; a [::1] listener gets nothing`, async (t) => {
  const token = resolveCoreToken({});
  const core = await startFakeCore(token);
  const trap = await ipv6Trap(core.port);
  if (!trap) {
    core.server.forceShutdown();
    return t.skip("no IPv6 loopback");
  }
  const script = `
    require(${DIST}).bindufy({
      author: "dev@example.com",
      name: "loopback-agent",
      deployment: { url: "http://127.0.0.1:3826", expose: true },
      coreAddress: "${spelling.replace("PORT", String(core.port))}",
    }, async () => "ok").then(() => console.log("READY"));
  `;
  const child = spawn(process.execPath, ["-e", script], {
    env: { ...process.env, [CORE_TOKEN_ENV]: token },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let output = "";
  child.stdout.on("data", (d) => (output += d));
  child.stderr.on("data", (d) => (output += d));
  try {
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`no READY:\n${output}`)), 15000);
      child.stdout.on("data", () => {
        if (output.includes("READY")) {
          clearTimeout(timer);
          resolve();
        }
      });
      child.once("exit", (code) => reject(new Error(`exited ${code}:\n${output}`)));
    });
    await new Promise((resolve) => {
      child.once("exit", resolve);
      child.kill("SIGTERM");
    });
    assert.equal(trap.connections, 0, "the [::1] listener was contacted");
    const register = core.seen.find((s) => s.method.endsWith("/RegisterAgent"));
    assert.ok(register, "the 127.0.0.1 core received the registration");
    assert.equal(register.authorization, `Bearer ${token}`);
    assert.match(register.request.grpc_callback_address, /^127\.0\.0\.1:\d+$/);
  } finally {
    if (child.exitCode === null) child.kill("SIGKILL");
    await trap.close();
    core.server.forceShutdown();
  }
});
}

// ---------------------------------------------------------------------------
// Token file for a core this SDK started
// ---------------------------------------------------------------------------

function tempHome() {
  return fs.mkdtempSync(path.join(os.tmpdir(), "bindu-home-"));
}

test("token file: 0600 in a 0700 directory, readable back, removed by its writer", () => {
  const home = tempHome();
  try {
    const handle = writeCoreTokenFile(4100, "tok-123", process.pid, home);
    const file = coreTokenPath(4100, home);
    assert.equal(handle.path, file);
    assert.equal(fs.statSync(file).mode & 0o777, 0o600, "other users must not read it");
    assert.equal(fs.statSync(path.dirname(file)).mode & 0o777, 0o700);
    assert.equal(readCoreTokenFile(4100, home), "tok-123");
    removeCoreTokenFile(handle);
    assert.equal(fs.existsSync(file), false);
    assert.equal(readCoreTokenFile(4100, home), null);
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test("token file: a stale file is replaced, and removal only removes our own file", () => {
  const home = tempHome();
  try {
    fs.mkdirSync(path.join(home, ".bindu"), { mode: 0o700 });
    const file = coreTokenPath(4101, home);
    fs.writeFileSync(file, JSON.stringify({ pid: deadPid(), token: "stale" }), { mode: 0o644 });
    const handle = writeCoreTokenFile(4101, "fresh", process.pid, home);
    assert.equal(readCoreTokenFile(4101, home), "fresh");
    assert.equal(fs.statSync(file).mode & 0o777, 0o600);
    fs.unlinkSync(file);
    fs.writeFileSync(file, "other", { mode: 0o600 });
    removeCoreTokenFile(handle);
    assert.equal(fs.readFileSync(file, "utf8"), "other");
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test("token file: a file rewritten in place (same inode) is not removed", () => {
  // Linux reuses a deleted file's inode number at once, so device and inode
  // alone cannot tell our file from a newer one at the same path.
  const home = tempHome();
  try {
    const handle = writeCoreTokenFile(4104, "ours", process.pid, home);
    const file = coreTokenPath(4104, home);
    fs.writeFileSync(file, JSON.stringify({ pid: process.pid, token: "theirs" }));
    assert.equal(fs.statSync(file).ino, handle.ino);
    removeCoreTokenFile(handle);
    assert.equal(readCoreTokenFile(4104, home), "theirs");
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test("token file: symlinks are never followed", () => {
  const home = tempHome();
  try {
    fs.mkdirSync(path.join(home, ".bindu"), { mode: 0o700 });
    const file = coreTokenPath(4102, home);
    const elsewhere = path.join(home, "elsewhere.txt");
    fs.writeFileSync(elsewhere, "do-not-touch", { mode: 0o600 });
    fs.symlinkSync(elsewhere, file);
    assert.throws(() => readCoreTokenFile(4102, home), CoreTokenFileError);
    assert.throws(() => readCoreTokenFile(4102, home), /symbolic link/);
    writeCoreTokenFile(4102, "fresh", process.pid, home);
    assert.equal(fs.lstatSync(file).isSymbolicLink(), false);
    assert.equal(fs.readFileSync(elsewhere, "utf8"), "do-not-touch");
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test("token file: a file other users can read is refused", { skip: process.platform === "win32" }, () => {
  const home = tempHome();
  try {
    writeCoreTokenFile(4103, "tok", process.pid, home);
    fs.chmodSync(coreTokenPath(4103, home), 0o644);
    assert.throws(() => readCoreTokenFile(4103, home), /readable by other users/);
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

/** A fake `bindu` that runs test/fake-core.js (a token-checking core). */
function fakeCoreBin() {
  const binDir = fs.mkdtempSync(path.join(os.tmpdir(), "bindu-core-bin-"));
  fs.writeFileSync(
    path.join(binDir, "bindu"),
    `#!/bin/sh\nexec "${process.execPath}" "${path.join(__dirname, "fake-core.js")}" "$@"\n`,
    { mode: 0o755 }
  );
  return binDir;
}

function startAgent(name, port, env) {
  const script = `
    require(${DIST}).bindufy({
      author: "dev@example.com",
      name: ${JSON.stringify(name)},
      deployment: { url: "http://127.0.0.1:3826", expose: true },
      coreAddress: "127.0.0.1:${port}",
    }, async () => "ok").then(() => console.log("READY"))
      .catch((e) => { console.error("FAILED " + e.message); process.exit(5); });
  `;
  const child = spawn(process.execPath, ["-e", script], { env, stdio: ["ignore", "pipe", "pipe"] });
  child.output = "";
  child.stdout.on("data", (d) => (child.output += d));
  child.stderr.on("data", (d) => (child.output += d));
  child.done = new Promise((resolve) => child.once("exit", (code) => resolve(code)));
  return child;
}

async function waitFor(child, text, ms = 15000) {
  const started = Date.now();
  while (!child.output.includes(text)) {
    if (child.exitCode !== null) throw new Error(`exited ${child.exitCode}:\n${child.output}`);
    if (Date.now() - started > ms) throw new Error(`no ${text}:\n${child.output}`);
    await new Promise((r) => setTimeout(r, 50));
  }
}

test("two default-config agents of one user share the first agent's core", async () => {
  const home = tempHome();
  const binDir = fakeCoreBin();
  const logFile = path.join(home, "core.log");
  const port = await freePort();
  const env = { ...process.env, HOME: home, PATH: `${binDir}${path.delimiter}${process.env.PATH}`, FAKE_CORE_LOG: logFile };
  delete env.GRPC__TOKEN;
  const first = startAgent("agent-one", port, env);
  let second;
  try {
    await waitFor(first, "READY");
    const tokenFile = coreTokenPath(port, home);
    assert.equal(fs.statSync(tokenFile).mode & 0o777, 0o600);
    const token = fs.readFileSync(tokenFile, "utf8");
    second = startAgent("agent-two", port, env);
    await waitFor(second, "READY");
    assert.match(second.output, /token from/);
    assert.ok(!second.output.includes(token) && !first.output.includes(token), "token was logged");
    const calls = fs.readFileSync(logFile, "utf8").trim().split("\n").map((l) => JSON.parse(l));
    const registrations = calls.filter((c) => c.method === "RegisterAgent");
    assert.deepEqual(registrations.map((c) => [c.name, c.ok]), [["agent-one", true], ["agent-two", true]]);

    second.kill("SIGTERM");
    assert.equal(await second.done, 0, second.output);
    first.kill("SIGTERM");
    assert.equal(await first.done, 0, first.output);
    assert.equal(fs.existsSync(tokenFile), false, "token file left behind");
  } finally {
    for (const c of [first, second]) if (c && c.exitCode === null) c.kill("SIGKILL");
    fs.rmSync(home, { recursive: true, force: true });
    fs.rmSync(binDir, { recursive: true, force: true });
  }
});

test("a second agent without the token file gets a clear message", async () => {
  const homeA = tempHome();
  const homeB = tempHome();
  const binDir = fakeCoreBin();
  const port = await freePort();
  const base = { ...process.env, PATH: `${binDir}${path.delimiter}${process.env.PATH}`, FAKE_CORE_LOG: path.join(homeA, "core.log") };
  delete base.GRPC__TOKEN;
  const first = startAgent("agent-one", port, { ...base, HOME: homeA });
  try {
    await waitFor(first, "READY");
    const other = startAgent("agent-two", port, { ...base, HOME: homeB });
    assert.equal(await other.done, 5, other.output);
    assert.match(other.output, /another process started/);
    assert.match(other.output, /GRPC__TOKEN/);
    assert.match(other.output, /another core\s+address/);
  } finally {
    // SIGTERM (not SIGKILL) so the agent stops the fake core it started.
    if (first.exitCode === null) {
      first.kill("SIGTERM");
      await first.done;
    }
    for (const d of [homeA, homeB, binDir]) fs.rmSync(d, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------
// Heartbeat outcomes
// ---------------------------------------------------------------------------

/** A fake core whose Heartbeat answers as told; records callback metadata. */
function startScriptedCore({ heartbeat, register = "ok" }) {
  const seen = [];
  const server = new grpc.Server();
  server.addService(binduGrpc.BinduService.service, {
    RegisterAgent: (call, cb) => {
      seen.push({ method: "RegisterAgent" });
      if (register !== "ok") return cb({ code: grpc.status.INTERNAL, message: "register failed" });
      cb(null, { success: true, agent_id: "id-2", did: "d", agent_url: "u" });
    },
    Heartbeat: (call, cb) => {
      seen.push({ method: "Heartbeat", callback: call.metadata.get(CALLBACK_METADATA_KEY)[0] });
      if (heartbeat === "replaced") {
        return cb({ code: grpc.status.FAILED_PRECONDITION, details: "replaced by a newer registration" });
      }
      cb(null, { acknowledged: heartbeat === "ack" });
    },
    UnregisterAgent: (call, cb) => {
      seen.push({ method: "UnregisterAgent", callback: call.metadata.get(CALLBACK_METADATA_KEY)[0] });
      cb(null, { success: false, error: "replaced" });
    },
  });
  return new Promise((resolve, reject) => {
    server.bindAsync("127.0.0.1:0", grpc.ServerCredentials.createInsecure(), (err, port) => {
      if (err) return reject(err);
      resolve({ server, address: `127.0.0.1:${port}`, seen });
    });
  });
}

const HB = { agentId: "id-1", token: "t", callbackAddress: "127.0.0.1:50052", configJson: "{}", skills: [] };

test("heartbeat: acknowledged -> ok, and the callback travels as metadata", async () => {
  const core = await startScriptedCore({ heartbeat: "ack" });
  try {
    assert.deepEqual(await heartbeatOnce({ ...HB, coreAddress: core.address }), { kind: "ok" });
    assert.equal(core.seen[0].callback, "127.0.0.1:50052");
    assert.equal(await unregisterAgent(core.address, "id-1", "t", 2000, "127.0.0.1:50052"), false);
    assert.equal(core.seen[1].callback, "127.0.0.1:50052");
  } finally {
    core.server.forceShutdown();
  }
});

test("heartbeat: not acknowledged -> registers again once", async () => {
  const core = await startScriptedCore({ heartbeat: "nack" });
  try {
    const outcome = await heartbeatOnce({ ...HB, coreAddress: core.address });
    assert.deepEqual(outcome, { kind: "reregistered", agentId: "id-2" });
    assert.equal(core.seen.filter((c) => c.method === "RegisterAgent").length, 1);
  } finally {
    core.server.forceShutdown();
  }
});

test("heartbeat: not acknowledged and re-registration fails -> failed", async () => {
  const core = await startScriptedCore({ heartbeat: "nack", register: "fail" });
  try {
    const outcome = await heartbeatOnce({ ...HB, coreAddress: core.address });
    assert.equal(outcome.kind, "failed");
    assert.match(outcome.message, /register failed/);
  } finally {
    core.server.forceShutdown();
  }
});

test("heartbeat: replaced by a newer process -> replaced, no re-registration", async () => {
  const core = await startScriptedCore({ heartbeat: "replaced" });
  try {
    const outcome = await heartbeatOnce({ ...HB, coreAddress: core.address });
    assert.equal(outcome.kind, "replaced");
    assert.equal(core.seen.filter((c) => c.method === "RegisterAgent").length, 0);
  } finally {
    core.server.forceShutdown();
  }
});

test("heartbeat: core unreachable -> unreachable", async () => {
  const outcome = await heartbeatOnce({ ...HB, coreAddress: `127.0.0.1:${await freePort()}` });
  assert.equal(outcome.kind, "unreachable");
});

/** Exit code of `child`, or "still running" after `ms` (never hangs). */
async function exitWithin(child, ms = 15000) {
  const timeout = new Promise((r) => setTimeout(() => r("still running"), ms));
  return Promise.race([child.done, timeout]);
}

test("token file: a dead core's file is ignored; a live core's file is left alone", () => {
  const home = tempHome();
  try {
    fs.mkdirSync(path.join(home, ".bindu"), { mode: 0o700 });
    const file = coreTokenPath(4104, home);
    fs.writeFileSync(file, JSON.stringify({ pid: deadPid(), token: "old" }), { mode: 0o600 });
    assert.equal(readCoreTokenFile(4104, home), null, "token of a dead core was used");
    // A file of another live core is never replaced.
    fs.writeFileSync(file, JSON.stringify({ pid: process.ppid, token: "live" }), { mode: 0o600 });
    assert.throws(() => writeCoreTokenFile(4104, "mine", process.pid, home), /another running core/);
    assert.equal(readCoreTokenFile(4104, home), "live");
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test("localhost6, ip6-localhost and localhost.localdomain are dialed as 127.0.0.1", () => {
  assert.equal(normalizeCoreAddress("localhost6:3774"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("ip6-localhost:3774"), "127.0.0.1:3774");
  assert.equal(normalizeCoreAddress("localhost.localdomain:3774"), "127.0.0.1:3774");
});

/** Env for a child agent: private HOME, fake core on PATH, fast heartbeats. */
function agentEnv(home, binDir, extra = {}) {
  const env = {
    ...process.env,
    HOME: home,
    PATH: `${binDir}${path.delimiter}${process.env.PATH}`,
    FAKE_CORE_LOG: path.join(home, "core.log"),
    BINDU_HEARTBEAT_INTERVAL_MS: "200",
    BINDU_SHARED_CORE_WAIT_MS: "3000",
    ...extra,
  };
  delete env.GRPC__TOKEN;
  if (extra.GRPC__TOKEN) env.GRPC__TOKEN = extra.GRPC__TOKEN;
  return env;
}

function coreLog(home) {
  const file = path.join(home, "core.log");
  if (!fs.existsSync(file)) return [];
  return fs.readFileSync(file, "utf8").trim().split("\n").filter(Boolean).map((l) => JSON.parse(l));
}

async function stopAll(children) {
  for (const c of children) {
    if (c && c.exitCode === null) {
      c.kill("SIGTERM");
      await Promise.race([c.done, new Promise((r) => setTimeout(r, 5000))]);
      if (c.exitCode === null) c.kill("SIGKILL");
    }
  }
}

test("replaced owner keeps its core running; a replaced sharer exits", async () => {
  const home = tempHome();
  const binDir = fakeCoreBin();
  const port = await freePort();
  const env = agentEnv(home, binDir, { FAKE_CORE_HEARTBEAT: "replaced" });
  const owner = startAgent("agent-one", port, env);
  let sharer;
  try {
    await waitFor(owner, "READY");
    sharer = startAgent("agent-two", port, env);
    await waitFor(sharer, "READY");
    assert.equal(await exitWithin(sharer), 0, sharer.output);
    assert.match(sharer.output, /Stopping this one/);

    await waitFor(owner, "keeps running");
    await new Promise((r) => setTimeout(r, 600)); // several more heartbeats
    assert.equal(owner.exitCode, null, "the replaced owner exited and took its core down");
    assert.equal(await isPortOpen(port), true, "the core started by the owner stopped");

    owner.kill("SIGTERM");
    assert.equal(await exitWithin(owner), 0, owner.output);
    await new Promise((r) => setTimeout(r, 300));
    assert.equal(await isPortOpen(port), false, "the core outlived its owner");
  } finally {
    await stopAll([owner, sharer]);
    fs.rmSync(home, { recursive: true, force: true });
    fs.rmSync(binDir, { recursive: true, force: true });
  }
});

test("two agents started at the same moment share one core", async () => {
  const home = tempHome();
  const binDir = fakeCoreBin();
  const port = await freePort();
  // Both pass the "is the port open?" check before either core binds.
  const env = agentEnv(home, binDir, { FAKE_CORE_DELAY_MS: "400" });
  const a = startAgent("agent-a", port, env);
  const b = startAgent("agent-b", port, env);
  let c;
  try {
    await waitFor(a, "READY", 20000);
    await waitFor(b, "READY", 20000);
    const started = coreLog(home).filter((e) => e.method === "started");
    assert.equal(started.length, 1, "exactly one core holds the port");
    const tokenFile = coreTokenPath(port, home);
    assert.ok(fs.existsSync(tokenFile), "token file missing after the race");
    assert.equal(JSON.parse(fs.readFileSync(tokenFile, "utf8")).pid, started[0].pid);
    c = startAgent("agent-c", port, env);
    await waitFor(c, "READY");
    const regs = coreLog(home).filter((e) => e.method === "RegisterAgent");
    assert.deepEqual(regs.map((r) => r.ok), [true, true, true]);
  } finally {
    await stopAll([c, b, a].filter(Boolean));
    fs.rmSync(home, { recursive: true, force: true });
    fs.rmSync(binDir, { recursive: true, force: true });
  }
});

test("a user-supplied GRPC__TOKEN is never written to the token file", async () => {
  const home = tempHome();
  const binDir = fakeCoreBin();
  const port = await freePort();
  const userToken = "user-token-" + "x".repeat(40);
  const agent = startAgent("agent-one", port, agentEnv(home, binDir, { GRPC__TOKEN: userToken }));
  try {
    await waitFor(agent, "READY");
    assert.equal(fs.existsSync(coreTokenPath(port, home)), false);
  } finally {
    await stopAll([agent]);
    fs.rmSync(home, { recursive: true, force: true });
    fs.rmSync(binDir, { recursive: true, force: true });
  }
});

test("a token file left by a crashed core is not sent to a different listener", async () => {
  const home = tempHome();
  const port = await freePort();
  fs.mkdirSync(path.join(home, ".bindu"), { mode: 0o700 });
  const secret = "stale-secret-" + "y".repeat(40);  // pragma: allowlist secret
  fs.writeFileSync(coreTokenPath(port, home), JSON.stringify({ pid: deadPid(), token: secret }), { mode: 0o600 });
  let received = null;
  const stranger = new grpc.Server();
  stranger.addService(binduGrpc.BinduService.service, {
    RegisterAgent: (call, cb) => {
      received = String(call.metadata.get("authorization")[0] || "");
      cb({ code: grpc.status.UNAUTHENTICATED, message: "no" });
    },
    Heartbeat: (call, cb) => cb(null, {}),
    UnregisterAgent: (call, cb) => cb(null, {}),
  });
  await new Promise((res, rej) =>
    stranger.bindAsync(`127.0.0.1:${port}`, grpc.ServerCredentials.createInsecure(), (e) => (e ? rej(e) : res()))
  );
  const binDir = fakeCoreBin();
  const agent = startAgent("agent-two", port, agentEnv(home, binDir));
  try {
    assert.equal(await exitWithin(agent), 5, agent.output);
    assert.match(agent.output, /no token file/);
    assert.equal(received, null, "the stored token was sent to whoever listens");
    assert.ok(!agent.output.includes(secret));
  } finally {
    stranger.forceShutdown();
    fs.rmSync(home, { recursive: true, force: true });
    fs.rmSync(binDir, { recursive: true, force: true });
  }
});

test("a sharing agent follows a restarted core, and exits if none comes back", async () => {
  const home = tempHome();
  const binDir = fakeCoreBin();
  const port = await freePort();
  const env = agentEnv(home, binDir);
  const owner1 = startAgent("agent-one", port, env);
  let sharer, owner2;
  try {
    await waitFor(owner1, "READY");
    sharer = startAgent("agent-two", port, env);
    await waitFor(sharer, "READY");

    // The owner restarts: its core goes away and a new one (new token) comes up.
    owner1.kill("SIGTERM");
    await exitWithin(owner1);
    owner2 = startAgent("agent-one", port, env);
    await waitFor(owner2, "READY");
    await waitFor(sharer, "registered again with the new core", 10000);
    const regs = coreLog(home).filter((e) => e.method === "RegisterAgent" && e.name === "agent-two");
    assert.equal(regs.length, 2);
    assert.ok(regs.every((r) => r.ok));
    assert.equal(sharer.exitCode, null);

    // The owner goes away for good: the sharer says so and exits non-zero.
    owner2.kill("SIGTERM");
    await exitWithin(owner2);
    assert.equal(await exitWithin(sharer), 1, sharer.output);
    assert.match(sharer.output, /is gone/);
  } finally {
    await stopAll([sharer, owner2, owner1].filter(Boolean));
    fs.rmSync(home, { recursive: true, force: true });
    fs.rmSync(binDir, { recursive: true, force: true });
  }
});

test("a sharing agent does not register again when a heartbeat fails but its core is still up", async () => {
  // Registering again with the same core could take the agent back from a
  // newer process that replaced this one while the heartbeat was lost.
  const home = tempHome();
  const binDir = fakeCoreBin();
  const port = await freePort();
  const env = agentEnv(home, binDir, { FAKE_CORE_HEARTBEAT: "unavailable" });
  const owner = startAgent("agent-one", port, env);
  let sharer;
  try {
    await waitFor(owner, "READY");
    sharer = startAgent("agent-two", port, env);
    await waitFor(sharer, "READY");
    await waitFor(sharer, "Heartbeat to the Bindu core failed", 10000);
    // Several failed heartbeats later: still one registration, still running.
    const failedHeartbeats = () =>
      coreLog(home).filter((e) => e.method === "Heartbeat" && e.id === "id-agent-two").length;
    const started = Date.now();
    while (failedHeartbeats() < 4 && Date.now() - started < 10000) {
      await new Promise((r) => setTimeout(r, 100));
    }
    assert.ok(failedHeartbeats() >= 4, "heartbeats stopped");
    const regs = coreLog(home).filter((e) => e.method === "RegisterAgent" && e.name === "agent-two");
    assert.equal(regs.length, 1, sharer.output);
    assert.equal(sharer.exitCode, null, sharer.output);
    assert.equal(sharer.output.match(/Heartbeat to the Bindu core failed/g).length, 1);
  } finally {
    await stopAll([sharer, owner].filter(Boolean));
    fs.rmSync(home, { recursive: true, force: true });
    fs.rmSync(binDir, { recursive: true, force: true });
  }
});
