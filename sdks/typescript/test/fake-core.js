// A minimal BinduService for tests, started through a fake `bindu` on PATH.
// It requires the GRPC__TOKEN it was started with and appends one JSON line
// per call to $FAKE_CORE_LOG.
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
  Heartbeat: (call, cb) => cb(null, { acknowledged: authorized(call) }),
  UnregisterAgent: (call, cb) => {
    log({ method: "UnregisterAgent", ok: authorized(call), id: call.request.agent_id });
    cb(null, { success: authorized(call) });
  },
});
server.bindAsync(`127.0.0.1:${port}`, grpc.ServerCredentials.createInsecure(), (err) => {
  if (err) process.exit(3);
});
process.on("SIGTERM", () => process.exit(0));
