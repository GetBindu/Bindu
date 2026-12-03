# Authentication

## Why this page exists

When an agent receives an HTTP request, it has to decide one thing before doing anything else:

> _Should I actually answer this?_

This sounds trivial, but it hides a deep question. A stranger knocks on your door holding an envelope. Before you let them in, you want two things:

1. **Who are they?** — the name on the envelope might be real or might be fake.
2. **Are they allowed in?** — even if the name is real, do they have permission to enter this particular room?

Most "authentication" tutorials mash these together. In Bindu we keep them separate because they need separate tools:

| Question | What answers it | Where it lives |
|---|---|---|
| _Are you allowed to make this request?_ | **Authentication (this page)** — an access token issued by a trusted service | OAuth 2.0 / Ory Hydra |
| _Is this request really from who it claims to be?_ | **DID signing** — a cryptographic signature you can only make with a secret key | See [DID.md](./DID.md) |

You almost always need both. This page is about the first one. Read this, then the DID page. Together they explain the full lifecycle of a real Bindu request.

---

## The idea behind bearer tokens

Imagine a movie theatre. When you buy a ticket, the person at the door doesn't care what your name is — they just want proof that you paid. You hand over a paper ticket, they tear off a stub, and you walk in. The ticket is the _proof_. Anyone holding a valid ticket can get in — that's why it's called a **bearer** token. Whoever bears it (holds it) gets access.

A **bearer token** in HTTP works the same way. It's a random-looking string of characters. Your client attaches it to every request. The server looks at the string and decides "yes, this is a valid ticket — proceed." It doesn't interrogate you further.

A real bearer token in Bindu looks like this:

```
ory_at_hV2cm_iq55iipi8M53mwvQbpNwQNfTTxvJnDlOWFRYw.I8V_GL5s2afZTh_ZMpshauGpnItx7iItBc6pgVRAOVg
```

It's sent as an HTTP header on every request:

```
Authorization: Bearer ory_at_hV2cm_iq55iipi...
```

That's the whole "authentication" part of Bindu: the client attaches a bearer token, the server validates it, and if it's good, the request goes through.

Two things follow from "whoever holds it, gets in":

1. **Treat tokens like passwords.** A leaked token is an open door. Don't paste them into chat apps, don't commit them to git, don't log them.
2. **Give them an expiration.** Bindu tokens last about one hour. If a token leaks, the damage window is bounded.

---

## Who issues the tokens? Meet Hydra

Now the obvious question: where does the bearer token come from? The agent certainly doesn't hand them out — that would be like asking the movie theatre door-checker to also run the ticket booth.

Instead, Bindu uses a separate service whose whole job is issuing and validating tokens. That service is [**Ory Hydra**](https://www.ory.sh/hydra/) — an open-source OAuth 2.0 server, battle-tested, used by lots of companies. We don't roll our own, because token issuance is easy to get subtly wrong and hard to review.

Hydra exposes itself as two different URLs:

| URL | Purpose | Who calls it |
|---|---|---|
| `https://hydra.getbindu.com` | **Public** — issues tokens to clients. Endpoints like `/oauth2/token`. | Clients (your code, Postman, the gateway) |
| `https://hydra-admin.getbindu.com` | **Admin** — registers clients, looks up what a token means. Endpoints like `/admin/*`. | Agents, registration scripts |

These are two listeners on the same Hydra process, backed by one shared database. Registering a client on admin is immediately visible to the token endpoint on public. That's why our flow works across two hostnames without any sync step.

> **Why two URLs?** The admin endpoints must never be exposed to the open internet. Anyone who can reach `/admin/clients` can register new clients or read secrets. In production, admin lives on a private network; only the public URL is reachable from outside.

---

## The flow, walked through

Here's what happens end to end when a client wants to talk to an agent.

```
┌─────────┐                  ┌──────────────┐              ┌──────────────┐              ┌───────┐
│ Client  │                  │ Hydra admin  │              │ Hydra public │              │ Agent │
└────┬────┘                  └──────┬───────┘              └──────┬───────┘              └───┬───┘
     │                              │                             │                          │
     │ 1. Register as OAuth client  │                             │                          │
     ├─────────────────────────────▶│                             │                          │
     │                              │                             │                          │
     │  201 Created                 │                             │                          │
     │◀─────────────────────────────┤                             │                          │
     │                              │                             │                          │
     │                              │                             │                          │
     │ 2. Exchange secret for a token                             │                          │
     ├────────────────────────────────────────────────────────────▶                          │
     │                              │                             │                          │
     │  access_token (valid ~1h)    │                             │                          │
     │◀────────────────────────────────────────────────────────────                          │
     │                              │                             │                          │
     │                              │                             │                          │
     │ 3. Call agent with Authorization: Bearer <token>           │                          │
     ├────────────────────────────────────────────────────────────────────────────────────▶ │
     │                              │                             │                          │
     │                              │ 4. Agent asks Hydra: "is this token valid?"           │
     │                              │◀─────────────────────────────────────────────────────┤
     │                              │                             │                          │
     │                              │   active=true, expires in X │                          │
     │                              ├─────────────────────────────────────────────────────▶│
     │                              │                             │                          │
     │  5. Response                 │                             │                          │
     │◀────────────────────────────────────────────────────────────────────────────────────┤
     │                              │                             │                          │
```

Three real-world steps, each with its own shape:

- **Step 1 (once per client)** — you introduce yourself to Hydra. Hydra records who you are and gives you a client secret. This happens rarely — usually once when a new client is provisioned.
- **Step 2 (once per hour)** — you trade your secret for a short-lived bearer token. The secret is long-lived; the token isn't.
- **Step 3–5 (every request)** — you attach the token to each request. The agent doesn't trust the token blindly; it asks Hydra to confirm it's still valid.

Step 4 is called **token introspection**. It's what makes Hydra's opaque tokens safe: the agent never reads the token itself, only asks Hydra what it means.

---

## What a token actually contains (and doesn't)

A Bindu bearer token looks random on purpose. It's **opaque** — a handle, not a document. Reading the string reveals nothing about who the user is. All the meaning lives in Hydra's database.

When the agent introspects a token, Hydra returns something like:

```json
{
  "active":     true,
  "client_id":  "did:bindu:dutta_raahul_at_gmail_com:postman:ee67868d-d4b6-...",
  "sub":        "did:bindu:dutta_raahul_at_gmail_com:postman:ee67868d-d4b6-...",
  "scope":      "openid offline agent:read agent:write",
  "exp":        1776622403,
  "iat":        1776618803,
  "token_type": "Bearer"
}
```

Read line by line:

- `active: true` — Hydra still considers this token valid. If the token has expired, been revoked, or was never issued, this flips to `false` and the request is rejected.
- `client_id` / `sub` — the identifier of the client this token was issued for. **This is usually a DID.** The DID page explains why.
- `scope` — the list of permissions this token carries. Think of scope as "which rooms of the house does this ticket let you into." `agent:read` gives read access; `agent:write` gives write access.
- `exp` — Unix timestamp when the token expires. After this, `active` becomes `false`.
- `iat` — when the token was issued.

The agent's middleware reads this object, decides whether to let the request through, and attaches the `client_id` to the incoming request's context so handlers know who's calling.

---

## Turning authentication on in Bindu

> **⚠️ Warning: authentication is off by default.** Out of the box `AUTH__ENABLED=false`, so every caller is anonymous. Anonymous callers share one task and context namespace: anyone who can reach the agent can run it, and anyone who knows a task or context ID can read the task with `tasks/get`, cancel it with `tasks/cancel`, or wipe the conversation with `contexts/clear`. On a loopback bind they can also list every task and context the agent holds with `tasks/list` and `contexts/list`. On any other bind those two calls are refused to anonymous callers, unless you set `AUTH__ALLOW_ANONYMOUS_LIST=true`.
>
> The default bind is `localhost`, which keeps other machines out but is not a security boundary on its own. A web page open in your browser can send requests to `localhost:3773`, and a tunnel or reverse proxy you run yourself (ngrok, cloudflared, `ssh -R`) makes the agent public without Bindu noticing. So turn authentication on before you bind to `0.0.0.0`, open a tunnel, or deploy, and keep anything sensitive out of an agent that runs without it.
>
> The agent tells you at startup which case it can see: an `INFO` line on a loopback bind, a `SECURITY` warning on anything else. It still starts either way, because a public pay-per-call x402 agent may run without auth on purpose. If that is you, remember that x402 gates running the agent, not reading tasks. mTLS does not change this: it authenticates the connection, but only a Hydra token gives a caller an owner identity. See [What anonymous callers can see](#what-anonymous-callers-can-see) below.

To turn it on, set environment variables that tell Bindu which Hydra to talk to.

```bash
# Flip the master switch
AUTH__ENABLED=true

# We only support Hydra today
AUTH__PROVIDER=hydra

# Where your Hydra instances live
HYDRA__ADMIN_URL=https://hydra-admin.getbindu.com
HYDRA__PUBLIC_URL=https://hydra.getbindu.com
```

The double-underscore (`__`) is how Bindu flattens nested config into environment variables. `AUTH__ENABLED` maps to `settings.auth.enabled`, `HYDRA__ADMIN_URL` maps to `settings.hydra.admin_url`. You don't need to care about the mapping — just set them.

When your agent starts with these set, the middleware automatically:

1. Configures itself to talk to Hydra admin for introspection.
2. Rejects any incoming request without a valid `Authorization: Bearer ...` header, and any token whose introspection carries no `client_id` (that would make the caller anonymous; see below).
3. Attaches the introspection result to the request so downstream code knows who's calling.

The agent card at `/.well-known/agent.json` also starts telling clients how to authenticate. It lists exactly what a client must present for a call to `POST /` to succeed:

- With auth on, an OAuth2 `securitySchemes` entry that points at your Hydra token URL (`$HYDRA__PUBLIC_URL/oauth2/token`, client-credentials flow), plus a `security` requirement that names it.
- A `mutualTLS` scheme only when the agent itself serves TLS with a required client certificate (`MTLS__ENABLED=true`, `MTLS__REQUIRE_CLIENT_CERT=true`). An optional certificate, or mTLS settings on a plain-HTTP bind, add nothing, because a client can succeed without a cert. When both schemes apply they share one requirement, because a caller needs both.
- With auth off and no required certificate, nothing. The card never promises protection the agent doesn't have.

One limit: the agent can't see who terminates TLS. It lists `mutualTLS` whenever bindufy bootstrapped an mTLS certificate and requires client certs, on the assumption that its own server serves TLS with it. If you start it with `run_server=False` and serve it yourself, or put a TLS-terminating proxy in front, the card can list `mutualTLS` even though this process never checks a client certificate. In that setup, make the proxy enforce the client certificate, or set `MTLS__REQUIRE_CLIENT_CERT=false` so the card stops listing it.

Because the card publishes `HYDRA__PUBLIC_URL`, set it to the issuer URL your callers can reach, not an address that only works inside your cluster (such as `http://hydra:4444`). Otherwise clients that read the card will try to fetch tokens from a host they can't resolve.

### What anonymous callers can see

Every task and context row records an owner: the `client_id` of the token that created it. When there is no token, the owner is empty (`NULL`). Here is what that means for the two kinds of operations.

**Point operations** (`tasks/get`, `tasks/cancel`, `tasks/feedback`, `contexts/clear`, the push-notification config methods) compare the row's owner with the caller. Two anonymous callers match each other, because empty equals empty. So with auth off, if Alice and Bob both call your agent without tokens and Bob learns Alice's task ID, he can read it, cancel it, or clear its context. Through these methods, an anonymous caller cannot reach a row that an authenticated caller owns: that comes back as "not found."

**List operations** (`tasks/list`, `contexts/list`) filter by owner only when the caller has one. With auth off, sending a bearer token doesn't change that: the agent doesn't read it, so the caller is still anonymous. An anonymous caller would get no filter at all: the list would hold **every** row in the store, including rows owned by authenticated callers. On a paid agent, that means anyone could read other customers' paid answers without paying. So the agent decides once at startup, from the URL it was configured with, whether it is bound to loopback:

- On a loopback bind (`localhost`, `127.0.0.1`, `::1`), anonymous listing works, so local development is unchanged.
- On any other bind, including `0.0.0.0` and a tunnel URL, an anonymous `tasks/list` or `contexts/list` gets a JSON-RPC error with code `-32009` (authentication required). The message names the two ways out. A host the agent can't parse counts as "not loopback." The agent logs the refusal as a warning, at most once a minute so a scanner can't flood your log; repeats within that minute go to debug.
- If every caller of your public agent may see every other caller's tasks, opt back in with `AUTH__ALLOW_ANONYMOUS_LIST=true`.

The decision never reads request headers such as `Host` or `X-Forwarded-For`, because the caller controls those. mTLS without Hydra counts as anonymous here: the certificate authenticates the connection, but it gives the caller no owner identity.

With auth on none of this applies through the A2A endpoint: a request without a token gets a 401, and so does a token without a `client_id`, so every list is scoped to its caller. Rows created while auth was off keep their empty owner after you turn it on, so no authenticated caller can reach them through the point operations above any more. To hand them to someone, run `uv run python scripts/backfill_owner_did.py --owner-did <did>`.

The fix is the same in every case: turn authentication on. Every caller then gets an owner identity, and the point and list operations above are scoped to it. If you run mTLS, use `MTLS__MODE=hybrid` together with `AUTH__ENABLED=true`. `mtls` mode on its own cannot serve authenticated A2A calls in this release: it skips Hydra, so the agent refuses to start in that mode with `AUTH__ENABLED=true` (one error line, exit status 1, before any key, Hydra client or certificate is created), and with auth off its certificate bootstrap has no Hydra credentials to request a certificate with.

---

## Getting your first bearer token

### Step 1 — register your client with Hydra

Think of this like opening an account at a bank. You tell Hydra who you are, Hydra files the paperwork.

```bash
curl -X POST 'https://hydra-admin.getbindu.com/admin/clients' \
  -H 'Content-Type: application/json' \
  -d '{
    "client_id":     "did:bindu:your_email_at_example_com:your_agent:<uuid>",
    "client_secret": "<pick a strong random value>",
    "grant_types":   ["client_credentials"],
    "response_types": ["token"],
    "scope":         "openid offline agent:read agent:write",
    "token_endpoint_auth_method": "client_secret_post"
  }'
```

A few words on each field:

- `client_id` — your agent's name in Hydra. In Bindu, this is always a **DID string** (see the DID page for why). Hydra treats it as any opaque identifier; the DID machinery adds meaning on top.
- `client_secret` — your password to get tokens. Generate 32 bytes of randomness:
  ```bash
  openssl rand -base64 32 | tr -d '=' | tr '+/' '-_'
  ```
  Store it like you'd store a database password. You need it again in step 2.
- `grant_types` — how you'll be getting tokens. `client_credentials` means "I'm a server, not a human in a browser" — no login forms, no redirects, just swap a secret for a token.
- `scope` — the permissions you want your tokens to carry. Don't request scopes you don't need.
- `token_endpoint_auth_method: client_secret_post` — says you'll send the secret in the request body (HTTP POST form), as opposed to in a header. Both are valid; we use `post` for compatibility with our code.

### Step 2 — exchange the secret for a token

Whenever your access token is about to expire (or the first time you need one), call:

```bash
curl -X POST 'https://hydra.getbindu.com/oauth2/token' \
  -H 'Content-Type: application/x-www-form-urlencoded' \
  -d 'grant_type=client_credentials' \
  -d 'client_id=did:bindu:your_email_at_example_com:your_agent:<uuid>' \
  -d 'client_secret=<the secret from step 1>' \
  -d 'scope=openid offline agent:read agent:write'
```

Response:

```json
{
  "access_token": "ory_at_...long opaque string...",
  "expires_in":   3599,
  "scope":        "openid offline agent:read agent:write",
  "token_type":   "bearer"
}
```

The `access_token` is your bearer token. Copy it. Don't log it. Store it in memory for the next ~hour; refresh when it gets close to expiring.

### Step 3 — use the token

```bash
curl --location 'http://localhost:3773/' \
  --header 'Content-Type: application/json' \
  --header 'Authorization: Bearer ory_at_...' \
  --data '{
      "jsonrpc": "2.0",
      "method":  "message/send",
      "params":  { "message": { "role": "user", "content": "Hello!" } },
      "id":      1
  }'
```

If the agent responds with real data, your authentication works. If it rejects with a 401 or 403, the next section explains why.

---

## What can go wrong (and what each error means)

Errors are where newcomers lose the most time. Here's a map — if you see one of these, find it in the "cause" column and fix _that_, not something else.

| You see | Most likely cause | Fix |
|---|---|---|
| `401 Unauthorized`, no `Authorization` header | You forgot to attach the token | Add `Authorization: Bearer <token>` |
| `401 Unauthorized`, introspection says `active:false` | Token expired | Re-run step 2 to get a fresh token |
| `401 Unauthorized`, introspection says `active:true` but has no `client_id` | The token isn't tied to an OAuth client, so the agent can't give the caller an owner | Get the token through the client-credentials flow in step 2 |
| `401 Unauthorized`, introspection says token doesn't exist | Token belongs to a different Hydra than the agent uses | Check `HYDRA__ADMIN_URL` — agent and client must point at the same Hydra |
| `invalid_client` at the token endpoint | Wrong `client_secret`, or wrong `client_id`, or the client doesn't exist on this Hydra | Register the client first, or double-check the secret |
| `invalid_scope` at the token endpoint | Requesting a scope the client wasn't registered with | Either register the client with more scopes, or request less |
| Token works for one endpoint, fails for another | The agent requires a specific scope you didn't request | Request the scope (e.g. `agent:write`) and get a new token |

A more subtle one, worth calling out:

> **Symptom:** introspection against one Hydra URL returns `active:true`, but the agent says the token is invalid.
>
> **Cause:** the agent is configured to talk to a _different_ Hydra instance than the one that issued the token. This happens when a dev machine's `HYDRA__ADMIN_URL` points at a local Hydra while the token came from production.
>
> **Fix:** make sure the `HYDRA__ADMIN_URL` the agent uses points at the same Hydra where you registered and got the token. Check the agent's startup log — it prints the admin URL it's using.

---

## Finding your credentials when you've lost them

Two things worth remembering:

- **Your agent's DID** is published in its agent card:
  ```bash
  curl http://localhost:3773/.well-known/agent.json
  ```
  The field `agent.did` (or similar) holds the DID — that's also the `client_id` for Hydra.

- **Your client secret** from `bindufy` is saved locally in `.bindu/oauth_credentials.json`. Treat that file like `.ssh/id_rsa` — read-only, user-only, never committed.

If you've lost the client secret entirely, register a fresh one via the admin API (`PUT /admin/clients/<client_id>` to replace it). The `PUT` rotation is documented alongside the DID setup.

---

## Where to go next

Authentication answers _"are you allowed in?"_ But in a world where one agent might ask another agent to do work on behalf of yet a third agent, you need a stronger question answered: _"are you really who you claim to be?"_ That's what DID signing handles.

Read on: [DID.md](./DID.md).

---

## Appendix: common commands

Register a client:

```bash
curl -X POST 'https://hydra-admin.getbindu.com/admin/clients' \
  -H 'Content-Type: application/json' \
  -d '{ ...see step 1 above... }'
```

Look up a client (does it exist? what metadata is set?):

```bash
curl 'https://hydra-admin.getbindu.com/admin/clients/<client_id>'
```

Update a client (rotate secret, update metadata):

```bash
curl -X PUT 'https://hydra-admin.getbindu.com/admin/clients/<client_id>' \
  -H 'Content-Type: application/json' \
  -d '{ ...full client record with changes... }'
```

Delete a client (be careful — breaks existing tokens):

```bash
curl -X DELETE 'https://hydra-admin.getbindu.com/admin/clients/<client_id>'
```

Introspect a token (debug "is this token valid?"):

```bash
curl -X POST 'https://hydra-admin.getbindu.com/admin/oauth2/introspect' \
  -H 'Content-Type: application/x-www-form-urlencoded' \
  -d 'token=<your access token>'
```

Generate a strong secret:

```bash
openssl rand -base64 32 | tr -d '=' | tr '+/' '-_'
```
