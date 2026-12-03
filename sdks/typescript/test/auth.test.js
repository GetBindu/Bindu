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
} = require("../dist/core-launcher");
const {
  registerAgent,
  sendHeartbeat,
  unregisterAgent,
  DEFAULT_REGISTER_RETRY,
} = require("../dist/client");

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
    await assert.rejects(launchCore(await freePort(), 3773, "t", { handleSignals: false }), (err) => {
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
  assert.equal(normalizeCoreAddress("[::1]:3774"), "[::1]:3774");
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
  assert.equal(isLoopbackAddress("[::1]:1"), true);
  assert.equal(isLoopbackAddress("10.0.0.5:1"), false);

  assert.throws(() => planCoreConnection("192.0.2.10:3774", {}), /GRPC__TOKEN/);
  assert.throws(() => planCoreConnection("core.example.com:3774", { GRPC__TOKEN: "  " }), /not on this machine/);
  const remote = planCoreConnection("core.example.com:3774", { GRPC__TOKEN: "operator-token" });
  assert.deepEqual(remote, {
    address: "core.example.com:3774",
    token: "operator-token",
    spawnLocalCore: false,
  });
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
