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
| `::ffff:a.b.c.d`, `64:ff9b::a.b.c.d` | Any of the IPv4 addresses above, written in IPv4-mapped or NAT64 form |

IPv6 link-local addresses (`fe80::/10`) are skipped rather than rejected, because `.local` names on a LAN often return one next to a normal private address. Bindu uses the first address that isn't skipped. A name that returns only `fe80::` addresses is rejected.

A rejected config gets JSON-RPC error `-32602` with a generic message: the resolver's output and the resolved address stay in your logs. On `message/send`, the check runs before the task is stored, so a rejected webhook leaves no task behind.

**How DNS lookups are shared.** Webhook lookups run on their own threads, not on the event loop's default executor, so a slow DNS server can't hold up the rest of the agent. An IP-literal URL (`http://127.0.0.1:3787/...`) skips the lookup entirely. For names, each agent process allows:

- **16 lookups at once in total, and 4 at once per destination domain** (the last two labels of the hostname, so `a.slow.example` and `b.slow.example` share one allowance) **and per authenticated caller.** A lookup waits up to 2 seconds for a free slot before it is refused.
- **A 5 second limit per lookup.** The caller gets its error and its slot back at 5 seconds. The OS resolver can't be interrupted, though, so its thread keeps running in the background until the resolver gives up (often 20–30 seconds).
- **At most 2 of those background threads per domain or caller.** Past that, new lookups for that domain or caller are refused at once, so one slow domain or caller can't take the slots everyone else needs.
- **At most 48 resolver threads per process.** If that limit is ever reached, new lookups for names are refused at once until a stuck thread returns. IP-literal URLs keep working.

A refused lookup at registration gets JSON-RPC error `-32603` with a "retry later" message. Nothing is stored.

**How events are delivered.** Your agent's task execution never waits for a webhook. When a task changes state or produces an artifact, the event goes into that task's queue and the worker moves on. A background sender then delivers each task's events **in the order they were produced**, one at a time per task:

- **Slots are shared fairly.** At most 16 deliveries run at once across all task webhooks, and at most **2 of them per destination host**. An event waits in its queue until its host has a free slot, so a slow or stalled receiver only delays its own events.
- **The operator's global webhook has 2 reserved slots** that task webhooks can't use.
- **Final events are retried.** If a terminal status (`completed`, `failed`, …) or a complete artifact can't be delivered for a temporary reason (no answer, a 5xx, a 429, a DNS failure, or a full lookup allowance), it is retried twice, after 0.5 and 2 seconds. A `4xx` or a refused address isn't retried.
- **Intermediate events may be dropped.** Intermediate events (`working`, streamed artifact chunks) get one attempt. A destination host can have at most 256 events queued. Past that, new intermediate events for that host are dropped, and the log gets one warning line naming the host and how many were dropped. Final events are still queued, up to a limit of 4,096 queued events per process.
- **Shutdown doesn't hang.** When the server stops, events still queued are cancelled with the event loop. If you embed Bindu, call `PushNotificationManager.aclose()` first: it lets queued events go out for up to 5 seconds, then cancels the rest and logs how many weren't delivered. Delivery and lookup threads are daemon threads, so even one stuck in the OS resolver can't keep the process from exiting.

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
