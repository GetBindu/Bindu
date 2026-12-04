# Push Notifications (Webhooks)

Bindu supports **real-time webhook notifications** for long-running tasks, following the [A2A Protocol specification](https://a2a-protocol.org/latest/specification/). Receive push notifications about task state changes and artifact generation without polling.

## Configuration

### Environment Variables

The operator's global webhook receives every task's events unless a task registers its own. It is read from these variables, and only when the agent's `push_notifications` capability is on:

```bash
# Global webhook configuration
WEBHOOK_URL=http://your-server.com/webhooks/task-updates
WEBHOOK_TOKEN=your_secret_token_here
```

You can also set it in the agent config as `global_webhook_url` and `global_webhook_token`; values in the config win over the environment.

### Agent Configuration

```python
config = {
    "name": "my_agent",
    "capabilities": {"push_notifications": True},
    # Webhook URL and token loaded from WEBHOOK_URL / WEBHOOK_TOKEN
}

bindufy(config, handler)
```

### Per-Task Webhook

A client can give a task its own webhook in `message/send`. The task then gets its events there instead of at the global webhook:

```bash
curl -X POST http://localhost:3773/ \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": "9b1d4e2f-3c5a-4b6d-8e7f-1a2b3c4d5e6f",
    "method": "message/send",
    "params": {
      "message": {
        "kind": "message",
        "role": "user",
        "messageId": "7d3e5f2a-1b4c-4d6e-8f9a-0b1c2d3e4f5a",
        "contextId": "2a9b8c7d-6e5f-4a3b-9c1d-0e2f3a4b5c6d",
        "taskId": "5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e8f",
        "parts": [{"kind": "text", "text": "Summarize the release notes."}]
      },
      "configuration": {
        "accepted_output_modes": ["text"],
        "push_notification_config": {
          "id": "0f4c9d1e-6a8b-4c2d-9e3f-1a2b3c4d5e6f",
          "url": "http://custom-endpoint.com/webhook",
          "token": "custom_token"
        },
        "long_running": true
      }
    }
  }'
```

With `"long_running": true` the config is also stored, so it survives a restart. `tasks/pushNotificationConfig/set`, `get`, `list` and `delete` manage it afterwards. Deleting it removes the stored copy too.

## Event Types

### Status Update Event

Sent when task state changes (submitted → working → completed):

```json
{
  "kind": "status-update",
  "task_id": "123e4567-e89b-12d3-a456-426614174000",
  "status": {
    "state": "working",
    "timestamp": "2026-02-11T12:00:00Z"
  },
  "final": false
}
```

**States:**
- `submitted` - Task received and queued
- `working` - Task is being processed
- `completed` - Task finished successfully
- `failed` - Task encountered an error
- `input_required` - Task needs additional input

### Artifact Update Event

Sent when artifacts (outputs) are generated:

```json
{
  "kind": "artifact-update",
  "task_id": "123e4567-e89b-12d3-a456-426614174000",
  "artifact": {
    "artifact_id": "456e7890-e89b-12d3-a456-426614174001",
    "name": "results.json",
    "parts": [
      {
        "kind": "text",
        "text": "Processing complete"
      }
    ]
  }
}
```

## Implementing a Webhook Receiver

### Basic FastAPI Example

```python
from fastapi import FastAPI, Request, Header, HTTPException

app = FastAPI()

@app.post("/webhooks/task-updates")
async def handle_task_update(
    request: Request,
    authorization: str = Header(None)
):
    # Verify token
    if authorization != "Bearer your_secret_token_here":
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Parse event
    event = await request.json()

    # Handle different event types
    if event["kind"] == "status-update":
        task_id = event["task_id"]
        state = event["status"]["state"]
        print(f"Task {task_id} is now {state}")

        if state == "completed":
            # Task finished - fetch results
            pass

    elif event["kind"] == "artifact-update":
        artifact = event["artifact"]
        print(f"Artifact generated: {artifact['name']}")

    return {"status": "received"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
```

### Express.js Example

```javascript
const express = require('express');
const app = express();

app.use(express.json());

app.post('/webhooks/task-updates', (req, res) => {
  // Verify token
  const token = req.headers.authorization;
  if (token !== 'Bearer your_secret_token_here') {
    return res.status(401).json({ error: 'Unauthorized' });
  }

  const event = req.body;

  // Handle events
  if (event.kind === 'status-update') {
    console.log(`Task ${event.task_id}: ${event.status.state}`);
  } else if (event.kind === 'artifact-update') {
    console.log(`Artifact: ${event.artifact.name}`);
  }

  res.json({ status: 'received' });
});

app.listen(8000, () => {
  console.log('Webhook receiver running on port 8000');
});
```

## Security

### Authentication

Always verify the webhook token:

```python
# Check Authorization header
if authorization != f"Bearer {expected_token}":
    raise HTTPException(status_code=401)
```

### Where Webhooks Can Point (Operator Note)

A webhook URL comes from the client, but your agent is the one that sends the request. So whoever can call your agent can choose a host for it to POST to. That host might be something only your agent can reach. This kind of attack is called server-side request forgery (SSRF).

**What Bindu checks when a webhook is registered.** On `message/send` and on `tasks/pushNotificationConfig/set`, Bindu checks the config before storing it:

- The URL must be `http` or `https`, with a hostname and a port from 1 to 65535. Its path and query must be ASCII: percent-encode anything else (`/caf%C3%A9`, not `/café`).
- The token must fit on one header line: no CR, LF or NUL characters, and only latin-1 characters.
- The hostname is resolved off the event loop, with a 5 second limit. Every address the resolver returns is checked. If any one of them is internal (see the next paragraph) or in the metadata table below, the config is rejected.

**Internal addresses are refused for client webhooks.** A webhook from a client may only point at public addresses. Loopback (`127.0.0.0/8`, `::1`), private ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`), CGNAT (`100.64.0.0/10`), `0.0.0.0`, multicast and the other non-global ranges are refused, also when written in IPv4-mapped, 6to4 or NAT64 form. The same check runs again before every delivery, so a name that later resolves to an internal address gets no POST.

If a receiver of yours lives on a private network, allow its network:

```bash
NOTIFICATIONS__ALLOWED_WEBHOOK_NETWORKS=10.20.0.0/16,192.168.1.10/32
```

Client webhooks may then reach those networks, and only those. A JSON list (`'["10.20.0.0/16"]'`) works too, and an entry that isn't a valid network stops the agent at startup.

**The operator's global webhook is trusted.** The global webhook (`WEBHOOK_URL` or `global_webhook_url`) comes from you, not from a client, so it may point at loopback or a private address. The operator inbox at `http://127.0.0.1:3787` keeps working with no extra setting.

**Metadata addresses are refused for every webhook**, the global one included, whatever the allowed networks say:

| Blocked | Why |
|---|---|
| `169.254.0.0/16` | IPv4 link-local. AWS, GCP, Azure and Oracle metadata live at `169.254.169.254`, ECS task metadata at `169.254.170.2`, EKS Pod Identity at `169.254.170.23` |
| `fd00:ec2::/32` | AWS-reserved IPv6 range: IMDS at `fd00:ec2::254`, EKS Pod Identity at `fd00:ec2::23` |
| `fd20:ce::254`, `fd00:c1::a9fe:a9fe` | GCP and Oracle Cloud IPv6 metadata |
| `100.100.100.200` | Alibaba Cloud metadata |
| `168.63.129.16` | Azure WireServer |
| `::ffff:a.b.c.d`, `::a.b.c.d`, `2002:AABB:CCDD::`, `64:ff9b::a.b.c.d`, `64:ff9b:1::a.b.c.d` | Any of the IPv4 addresses above, written in IPv4-mapped, IPv4-compatible, 6to4 or NAT64 form (for the local-use NAT64 prefix, only the /96 form is unwrapped) |

IPv6 link-local addresses (`fe80::/10`) are skipped rather than rejected, because `.local` names on a LAN often return one next to a normal private address. Bindu uses the first address that isn't skipped. A name that returns only `fe80::` addresses is rejected.

A rejected config gets JSON-RPC error `-32602` with a generic message: the resolver's output and the resolved address stay in your logs. On `message/send`, the check runs before the task is stored, so a rejected webhook leaves no task behind.

**How DNS lookups are shared.** Webhook lookups run on their own threads, not on the event loop's default executor, so a slow DNS server can't hold up the rest of the agent. An IP-literal URL (`http://127.0.0.1:3787/...`) skips the lookup entirely. For names, each agent process allows:

- **16 lookups at once in total.** A lookup waits up to 2 seconds for a free slot before it is refused.
- **A 5 second limit per lookup.** The caller gets its error and its slot back at 5 seconds. The OS resolver can't be interrupted, though, so its thread keeps running in the background until the resolver gives up (often 20–30 seconds).
- **At most 2 resolver threads per hostname,** counting threads still stuck from earlier lookups. A hostname whose lookups hang is refused at once after that.
- **At most 64 resolver threads per process.**

Which limits apply depends on the stage:

- **At registration** (`message/send`, `message/stream`, `tasks/pushNotificationConfig/set`), the lookup is charged to the hostname and, with auth on, also to the caller's DID: at most 2 resolver threads per caller as well. A refused lookup gets JSON-RPC error `-32603` with a "retry later" message, and nothing is stored.
- **At delivery**, the background sender has no caller: the lookup counts against the hostname and the totals only. The delivery queues and slots below are per destination and per process, not per caller. A lookup refused here fails that attempt; a final event is retried.

The operator's global webhook resolves on its own small resolver, so none of these limits affect it.

**How events are delivered.** When a task changes state or produces an artifact, the event is serialized, added to that task's queue, and the worker moves on. A background sender delivers each task's events in order, one at a time per task. For each event it resolves the hostname, then waits for one of the 2 slots for the resolved `IP:port`, then for one of 16 shared slots. The operator's global webhook uses 2 reserved slots instead.

**What holds:**

- **The worker never waits for a webhook.** Task execution isn't slowed by slow or dead receivers.
- **Order per task.** A task's events arrive in the order they were produced.
- **The global webhook has its own capacity.** It has 2 reserved delivery slots, its own queue allowance (256 events, 8 MB) and its own resolver. Tenants' queues, slots, lookups and failures don't count against it.
- **One slow `IP:port` doesn't delay others.** It gets at most 2 delivery slots, however many hostnames point at it, and events waiting for it hold no shared slot.
- **A failing webhook only cools itself down.** After 3 attempts in a row to one task's registered webhook get no HTTP response (a timeout, a connection error, a TLS failure), that registration's later events are dropped for 60 seconds, with one warning line. Other tasks' webhooks at the same address, and the global webhook, are not affected. Any HTTP response, even an error status, resets the count.
- **Refused URLs never cause a lookup or a connection.** The checks above run first.
- **Shutdown is bounded.** It takes at most about 3 seconds and sends queued final events first (see below).

**What is only a delay:** many destinations on different `IP:port` pairs that keep answering slowly can together hold the 16 shared slots. Other tenants' events then wait in their queues. They aren't dropped, but they can be late; delays of 36–90 seconds have been measured under such load.

**What is not guaranteed:**

- **The shared queue can fill.** Tenant events are capped at 4,096 queued events and 64 MB. A caller using many destination names (16 or more at 256 events each) can fill that, and then other callers' new events are dropped when they are produced. The global webhook is not affected.
- **Hostname lookups can be blocked for everyone for a while.** 16 or more distinct hostnames whose DNS never answers occupy all 16 lookup slots, so other new hostname lookups wait and are refused for a few seconds. 32 or more can reach the 64-thread cap, and then new hostname lookups are refused until stuck threads return (often 20–30 seconds). IP-literal URLs and the global webhook keep working.
- **Per-caller fairness.** Quotas per caller need a reliable caller identity, so they are left to the authorization rework. Until then, the limits above are per destination and per process, not per caller.

**What is dropped, and when.** Each drop is counted, and the log gets one warning line per destination per 5 seconds, with the destination (`host:port`) and the count in the message text.

- An event over its destination's 256-event cap, over the overall 4,096 events, or over the 64 MB budget is dropped when it is produced. A final event first evicts a queued intermediate event for the same destination, so a burst of `working` updates can't push out the `completed` event.
- An event for a webhook in its 60 second cool-down is dropped when it reaches the front of its task's queue.
- When a task's webhook is deleted or replaced, or its context is cleared, its queued events are dropped, and the log gets one line with the destination and the count. An HTTP attempt already under way finishes; no new attempt starts for the removed webhook, including a retry or an event still waiting for its lookup or a delivery slot.
- At shutdown, delivery stops at once; an intermediate event that is mid-send is abandoned. Then every task's queued final events are sent, all tasks at once and in order within each task, for up to 3 seconds in total, one attempt each. Everything else is dropped, and the log gets one line with the number of final events sent and the number dropped. A final event that was mid-send when shutdown began is sent again, so a receiver can see it twice (with the same `event_id`).

**Retries.** A final event (a terminal status, or a complete artifact) that fails for a temporary reason is retried twice, after 0.5 and 2 seconds. Temporary reasons are no response, a 5xx, a 429, a DNS failure or a full lookup allowance. Intermediate events (`working`, streamed artifact chunks) get one attempt. A `4xx`, a refused address, or a webhook in its cool-down isn't retried.

Delivery and lookup threads are daemon threads, so even one stuck in the OS resolver can't keep the process from exiting.

**Each delivery attempt** works like this:

1. The hostname is resolved again (5 second limit), and every address is checked against the same rules.
2. Bindu connects straight to the address it just checked, for that one POST, so a DNS answer that changes between the check and the connection can't redirect it.
3. Redirects are never followed. A `302` is logged as a failed delivery.
4. Each socket operation times out after 5 seconds, and the HTTP part of the attempt (connect, TLS, request and response) is cut off after 10 seconds of wall-clock time. A receiver that trickles one byte at a time is disconnected at the 10 second mark. With the 5 second lookup in step 1, one attempt takes at most 15 seconds, plus any wait for a delivery slot.
5. If the response isn't a `2xx`, the log gets the destination and the status code. The response body is never read, so a receiver that echoes the request (bearer token included) can't put it in your logs.

**What is still reachable.** Any public `host:port`, and any network you list in `NOTIFICATIONS__ALLOWED_WEBHOOK_NETWORKS`. If you allow a private network, anyone who can call your agent with auth off can make it send `POST` requests to any `host:port` in that network: a database admin port, an internal API, a sidecar. For those destinations the caller controls:

- the scheme, host and port,
- the path and query string,
- the `Host` header, which follows from the URL,
- the value of the `Authorization: Bearer` token.

The body is Bindu's JSON event: task status, plus artifacts that the caller can partly shape through the messages it sends. Every event of every task is one POST, so a caller can trigger as many as it can create tasks. The caller never sees the response. An internal service that acts on an unauthenticated POST will act on these.

With auth off, every caller has the same anonymous identity, so the task-ownership check on `tasks/pushNotificationConfig/set` can't tell callers apart. Task IDs are not a secret in this mode either: `tasks/list` returns them to any caller. So anyone can attach their own webhook to any task and receive its status and artifact events. Treat auth-off mode as dev-only.

If you expose an agent beyond your own machine, do one of these:

1. **Turn auth on.** See [AUTHENTICATION.md](./AUTHENTICATION.md). Then only authenticated callers can register webhooks, and only on tasks they own.
2. **Turn push off if you don't use it.** With `"capabilities": {"push_notifications": False}`, a `message/send` that carries a `push_notification_config` still succeeds. The config is ignored with a warning: it's never resolved and never stored, and the client polls `tasks/get` instead. `tasks/pushNotificationConfig/set` returns error `-32005`.
3. **Keep the allowed networks narrow.** List single receivers (`/32`) rather than whole ranges.
4. **Restrict egress at the network layer.** A security group, firewall rule or Kubernetes `NetworkPolicy` that only lets the agent reach your real webhook receivers is the only control that covers every port and every host.

### Tracebacks Can Contain Tokens

Bindu's logs never print webhook tokens or payment payloads on purpose. One setting can change that: `LOGGING__SHOW_LOCALS=true` makes uncaught-exception tracebacks on the console print every local variable's value, and that can include webhook tokens, payment signatures and key passwords. It is off by default. Turn it on only for local debugging, never on a server whose console output is collected.

### Event Processing

```python
@app.post("/webhooks/task-updates")
async def handle_task_update(request: Request):
    # Return 200 immediately
    event = await request.json()

    # Process asynchronously
    asyncio.create_task(process_event(event))

    return {"status": "received"}

async def process_event(event):
    # Long-running processing here
    pass
```

## Examples

See complete examples:
- `examples/webhook_client_example.py` - Webhook receiver
- `examples/echo_agent_with_webhooks.py` - Agent with webhooks

## Related Documentation

- [A2A Protocol Specification](https://a2a-protocol.org/latest/specification/)
- [Task Management](https://docs.getbindu.com/bindu/tasks/overview)
