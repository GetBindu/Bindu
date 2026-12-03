// Tests for the SDK <-> core bearer-token handshake (GHSA-cppq-53fg-28gf).
// Run with `npm test` (builds first, then `node --test test/`).
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("path");
const grpc = require("@grpc/grpc-js");
const protoLoader = require("@grpc/proto-loader");

const { resolveCoreToken, authMetadata, CORE_TOKEN_ENV } = require("../dist/auth");
const { buildCoreSpawnSpec } = require("../dist/core-launcher");
const { registerAgent, sendHeartbeat, unregisterAgent } = require("../dist/client");

const PROTO_PATH = path.resolve(__dirname, "..", "proto", "agent_handler.proto");
const binduGrpc = grpc.loadPackageDefinition(
  protoLoader.loadSync(PROTO_PATH, { keepCase: true, defaults: true })
).bindu.grpc;

/** Start a fake core that records the authorization metadata of each call. */
function startFakeCore(requiredToken) {
  const seen = [];
  const check = (call) => {
    const values = call.metadata.get("authorization");
    seen.push({ method: call.getPath(), authorization: values[0] });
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
      resolve({ server, address: `127.0.0.1:${port}`, seen });
    });
  });
}

test("resolveCoreToken generates a fresh 256-bit token per launch", () => {
  const a = resolveCoreToken({});
  const b = resolveCoreToken({});
  assert.notEqual(a, b);
  assert.equal(Buffer.from(a, "base64url").length, 32);
});

test("resolveCoreToken honours an operator-provided GRPC__TOKEN", () => {
  assert.equal(resolveCoreToken({ [CORE_TOKEN_ENV]: "operator-token" }), "operator-token");
});

test("authMetadata sets a Bearer header only when there is a token", () => {
  assert.deepEqual(authMetadata("t0k").get("authorization"), ["Bearer t0k"]);
  assert.deepEqual(authMetadata(undefined).get("authorization"), []);
});

test("B-S12: token goes to the core via env, never argv", () => {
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

test("B-S10: calls without a token still work against a token-less core", async () => {
  const core = await startFakeCore(null);
  try {
    const result = await registerAgent(core.address, "{}", [], "localhost:1");
    assert.equal(result.agentId, "id-1");
    assert.equal(core.seen[0].authorization, undefined);
  } finally {
    core.server.forceShutdown();
  }
});
