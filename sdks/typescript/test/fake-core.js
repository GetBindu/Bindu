// A minimal BinduService for tests, started through a fake `bindu` on PATH.
// It requires the GRPC__TOKEN it was started with (UNAUTHENTICATED
// otherwise, like the real core) and appends one JSON line per call to
// $FAKE_CORE_LOG. FAKE_CORE_DELAY_MS delays the bind; FAKE_CORE_HEARTBEAT=
// replaced answers every heartbeat with FAILED_PRECONDITION; FAKE_CORE_HEARTBEAT=
// unavailable answers agent heartbeats with UNAVAILABLE (core still running).
"use strict";
const fs = require("fs");
const path = require("path");
const grpc = require("@grpc/grpc-js");
const protoLoader = require("@grpc/proto-loader");

const binduGrpc = grpc.loadPackageDefinition(
  protoLoader.loadSync(path.resolve(__dirname, "..", "proto", "agent_handler.proto"), {
    keepCase: true,
    defaults: true,
  })
).bindu.grpc;
const port = process.argv[process.argv.indexOf("--grpc-port") + 1];
const token = process.env.GRPC__TOKEN;
const log = (entry) => fs.appendFileSync(process.env.FAKE_CORE_LOG, JSON.stringify(entry) + "\n");

const authorized = (call) => call.metadata.get("authorization")[0] === `Bearer ${token}`;
const server = new grpc.Server();
server.addService(binduGrpc.BinduService.service, {
  RegisterAgent: (call, cb) => {
    const ok = authorized(call);
    const name = JSON.parse(call.request.config_json || "{}").name;
    log({ method: "RegisterAgent", ok, name });
    if (!ok) return cb({ code: grpc.status.UNAUTHENTICATED, message: "bad token" });
    cb(null, { success: true, agent_id: `id-${name}`, did: "did:bindu:x", agent_url: "http://x" });
  },
  Heartbeat: (call, cb) => {
    if (!authorized(call)) return cb({ code: grpc.status.UNAUTHENTICATED, message: "bad token" });
    if (process.env.FAKE_CORE_HEARTBEAT === "replaced" && call.request.agent_id !== "token-check") {
      log({ method: "Heartbeat", replaced: true, id: call.request.agent_id });
      return cb({ code: grpc.status.FAILED_PRECONDITION, details: "replaced by a newer registration" });
    }
    if (process.env.FAKE_CORE_HEARTBEAT === "unavailable" && call.request.agent_id !== "token-check") {
      log({ method: "Heartbeat", unavailable: true, id: call.request.agent_id });
      return cb({ code: grpc.status.UNAVAILABLE, details: "transient failure" });
    }
    cb(null, { acknowledged: true });
  },
  UnregisterAgent: (call, cb) => {
    log({ method: "UnregisterAgent", ok: authorized(call), id: call.request.agent_id });
    cb(null, { success: authorized(call) });
  },
});
setTimeout(() => {
  server.bindAsync(`127.0.0.1:${port}`, grpc.ServerCredentials.createInsecure(), (err) => {
    if (err) process.exit(3);
    log({ method: "started", pid: process.pid });
  });
}, Number(process.env.FAKE_CORE_DELAY_MS || 0));
process.on("SIGTERM", () => process.exit(0));
