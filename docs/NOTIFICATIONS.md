# Push Notifications (Webhooks)

Bindu supports **real-time webhook notifications** for long-running tasks, following the [A2A Protocol specification](https://a2a-protocol.org/latest/specification/). Receive push notifications about task state changes and artifact generation without polling.

## Configuration

### Environment Variables

```bash
# Global webhook configuration
GLOBAL_WEBHOOK_URL=http://your-server.com/webhooks/task-updates
GLOBAL_WEBHOOK_TOKEN=your_secret_token_here
```

### Agent Configuration

```python
config = {
    "name": "my_agent",
    "capabilities": {"push_notifications": True},
    # Webhook URL and token loaded from environment variables
}

bindufy(config, handler)
```

### Per-Task Webhook Override

Clients can override the global webhook for specific tasks:

```bash
curl -X POST http://localhost:3773/ \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "method": "message/send",
    "params": {
      "message": {...},
      "configuration": {
        "webhook_url": "http://custom-endpoint.com/webhook",
        "webhook_token": "custom_token"
      }
    }
  }'
```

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

- The URL must be `http` or `https`, with a hostname and a port from 1 to 65535.
- The token must fit on one header line: no CR, LF or NUL characters, and only latin-1 characters.
- The hostname is resolved off the event loop, with a 5 second limit. Every address the resolver returns is checked, and if any one of them is in the table below, the config is rejected.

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
- **At most 2 resolver threads per hostname, and per authenticated caller.** Threads still stuck from earlier timed-out lookups count, and the check runs before a new lookup starts. So a hostname (or caller) whose lookups hang is refused at once, while other hostnames are unaffected, including siblings like `shop.co.uk` next to `a.evil.co.uk`.
- **At most 64 resolver threads per process.** That limit is shared. Someone with 32 or more distinct hostnames that never answer can reach it, and from then on every new name lookup is refused at once until a stuck thread returns (often 20–30 seconds). IP-literal URLs keep working, and so does the operator's global webhook, which resolves on its own small resolver.

A refused lookup at registration gets JSON-RPC error `-32603` with a "retry later" message. Nothing is stored.

**How events are delivered.** Your agent's task execution never waits for a webhook. When a task changes state or produces an artifact, the event is serialized, added to that task's queue, and the worker moves on. A background sender delivers each task's events **in the order they were produced**, one at a time per task. For each event it resolves the hostname, then waits for a slot for the **resolved address and port**, then for a shared slot.

What is isolated:

- **Per resolved address.** At most 16 deliveries run at once across all task webhooks, and at most **2 per resolved `IP:port`**. Many hostnames that point at one address share those 2 slots. An event waiting for a busy address holds no shared slot.
- **Dead addresses are cooled down.** After 3 attempts in a row to one `IP:port` get no HTTP response (a timeout or a connection error), its events are dropped without an attempt for 60 seconds, and the log gets one warning line. Any HTTP response, even an error status, resets the count.
- **The operator's global webhook is kept apart.** It has 2 reserved delivery slots, its own queue allowance (256 events, 8 MB), and its own resolver. Tenants' queues, slots and lookups don't count against it.

What is not isolated:

- **The shared slots.** Every address can use 2 of the 16 shared slots, so 8 or more distinct addresses that never answer can occupy all of them. Each attempt holds a slot for at most 10 seconds, plus retries for final events, until the cool-down starts. Other events wait in their queues meanwhile; they aren't dropped for lack of a slot.
- **The shared queue.** Admission is capped per destination `hostname:port` at 256 queued events, final events included. Overall, tenant events are capped at 4,096 events and 64 MB of serialized bodies. A caller using 16 or more destination names can fill the overall cap, and after that new tenant events, final ones included, are dropped until the queue drains. The global webhook's allowance is not affected.

**What is dropped, and when.** Each drop is counted. The log gets one warning line per destination per 5 seconds, with the destination (`host:port`) and the count in the message text.

- An event over its destination's 256-event cap, over the overall 4,096 events, or over the 64 MB budget is dropped when it is produced.
- An event for an address in its 60 second cool-down is dropped when it reaches the front of its task's queue.
- When a task's webhook is deleted or replaced, its queued events are dropped. An event already being sent finishes its attempt.
- At shutdown, delivery stops at once; an intermediate event that is mid-send is abandoned. Then every task's queued final events are sent, all tasks at once and in order within each task, for up to 3 seconds in total, one attempt each. Everything else is dropped, and the log gets one line with the number of final events sent and the number dropped. A final event that was mid-send when shutdown began is sent again, so a receiver can see it twice (with the same `event_id`).

**Retries.** A final event (a terminal status, or a complete artifact) that fails for a temporary reason is retried twice, after 0.5 and 2 seconds. Temporary reasons are no response, a 5xx, a 429, a DNS failure or a full lookup allowance. Intermediate events (`working`, streamed artifact chunks) get one attempt. A `4xx`, a refused address, or a cooled-down address isn't retried.

Delivery and lookup threads are daemon threads, so even one stuck in the OS resolver can't keep the process from exiting.

**Each delivery attempt** works like this:

1. The hostname is resolved again (5 second limit), and every address is checked against the same rules.
2. Bindu connects straight to the address it just checked, for that one POST, so a DNS answer that changes between the check and the connection can't redirect it.
3. Redirects are never followed. A `302` is logged as a failed delivery.
4. Each socket operation times out after 5 seconds, and the whole attempt (lookup, connect, TLS, request and response) is cut off after 10 seconds of wall-clock time. A receiver that trickles one byte at a time is disconnected at the 10 second mark.
5. If the response isn't a `2xx`, Bindu reads at most 4 KB of its body for the log.

**What Bindu allows on purpose.** Loopback (`127.0.0.0/8`, `::1`) and private ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) are allowed. The operator inbox receives webhooks at `http://127.0.0.1:3787`, and many single-tenant deployments run their receiver on a private network. The A2A v1.0 spec suggests rejecting these ranges. Bindu doesn't, because doing so would break the inbox.

**What this means if your agent is reachable with auth off.** Anyone who can reach port 3773 can make your agent send `POST` requests to any loopback or private `host:port` on its network: a database admin port, an internal API, a sidecar. The caller controls:

- the scheme, host and port,
- the path and query string,
- the `Host` header, which follows from the URL,
- the value of the `Authorization: Bearer` token.

The body is Bindu's JSON event: task status, plus artifacts that the caller can partly shape through the messages it sends. Every event of every task is one POST, so a caller can trigger as many as it can create tasks. The caller never sees the response. An internal service that acts on an unauthenticated POST will act on these.

With auth off, every caller has the same anonymous identity, so the task-ownership check on `tasks/pushNotificationConfig/set` can't tell callers apart. Task IDs are not a secret in this mode either: `tasks/list` returns them to any caller. So anyone can attach their own webhook to any task and receive its status and artifact events. Treat auth-off mode as dev-only.

If you expose an agent beyond your own machine, do one of these:

1. **Turn auth on.** See [AUTHENTICATION.md](./AUTHENTICATION.md). Then only authenticated callers can register webhooks, and only on tasks they own.
2. **Turn push off if you don't use it.** With `"capabilities": {"push_notifications": False}`, a `message/send` that carries a `push_notification_config` still succeeds. The config is ignored with a warning: it's never resolved and never stored, and the client polls `tasks/get` instead. `tasks/pushNotificationConfig/set` returns error `-32005`.
3. **Restrict egress at the network layer.** A security group, firewall rule or Kubernetes `NetworkPolicy` that only lets the agent reach your real webhook receivers is the only control that covers every port and every internal host.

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
