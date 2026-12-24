# Agent sign-in: how agents find Ops Signals, register and get tokens

Other agents, such as an on-call bot, a deploy agent or an orchestrator, can add Ops Signals by
themselves. They read the server card, register as an OAuth client, and get 1-hour access tokens for
`/mcp` and the tool routes under `/api/mcp/`. No one has to copy a token by hand for each agent, and
each agent has its own name, scopes and log lines and can be removed on its own.

Once signed in, what an agent sends to `operational_status`, what it gets back, the request ID, the
time limit and every error are in the [agent contract](agent-contract.md). Running it as a package
for another agent, from start to tests, is in [agent package](agent-package.md).

It uses published standards, so an agent that speaks them needs no Ops Signals-specific code:

| Step | Call | Standard |
| --- | --- | --- |
| 1. Find | `GET /mcp/server-card`, `GET /.well-known/oauth-protected-resource/mcp`, `GET /.well-known/oauth-authorization-server` | MCP server card (experimental), RFC 9728, RFC 8414 |
| 2. Register | `POST /oauth/register` | RFC 7591 (and RFC 7592 to read or remove it) |
| 3. Get a token | `POST /oauth/token` | OAuth client credentials, with a signed JWT (RFC 7523) or a client secret |
| 4. Read what it may do | `GET /api/agents/worker` | Ops Signals' own worker description |
| 5. Save it in its own registry | inside the agent | — |

The MCP tokens from the environment (`OPS_SIGNALS_MCP_TOKEN`, `OPS_SIGNALS_MCP_WRITE_TOKEN`, see
[mcp-server.md](mcp-server.md#connect-a-remote-agent-over-http)) keep working alongside it.

Agent sign-in is for agents that run on their own (the OAuth client credentials grant). There is no
browser login: a person using Claude Code or a similar client
[pastes an MCP token](mcp-server.md#claude-code-says-needs-authentication) instead.

The official MCP Python SDK does steps 1 and 3 itself once the agent has registered. Pass
`issuer` as your `OPS_SIGNALS_PUBLIC_URL`:

```python
from mcp.client.oauth import ClientCredentialsAuth

auth = ClientCredentialsAuth(
    "https://ops.example.com/mcp",
    issuer="https://ops.example.com",
    client_id="agt_...",
    client_secret="sec_...",
    scopes=["findings:read", "cases:read"],
)
```

## Turn agent sign-in on

Agent sign-in is on once the backend has a key to sign access tokens with. Make an EC P-256 private
key and set it as `OPS_SIGNALS_OAUTH_SIGNING_KEY`:

```bash
openssl ecparam -name prime256v1 -genkey -noout | openssl pkcs8 -topk8 -nocrypt > ops-signals-oauth.pem
export OPS_SIGNALS_OAUTH_SIGNING_KEY="$(cat ops-signals-oauth.pem)"
```

In Kubernetes, put the PEM in a Secret and pass it with `backend.extraEnv` (`secretKeyRef`). Every
backend pod must have the same key. A value with `\n` in place of line breaks works too, which is how
to write it in the `.env` file of the packaged Docker Compose deployment.

Also set `OPS_SIGNALS_PUBLIC_URL` to the address agents use, such as `https://ops.example.com`.
Tokens name that address, and a token is accepted only at the address it was issued for.

| Setting | Default | What it does |
| --- | --- | --- |
| `OPS_SIGNALS_OAUTH_SIGNING_KEY` | unset (sign-in off) | The PEM private key access tokens are signed with |
| `OPS_SIGNALS_AGENT_REGISTRATION` | `auto` | `auto`: the read scopes at once, the rest waits for an Admin. `pending`: everything waits for an Admin. `off`: no new registrations |
| `OPS_SIGNALS_AGENT_MAX_SCOPES` | every scope | Comma-separated cap on what any agent can hold, for example `findings:read,cases:read`. Lowering it also limits agents already registered; raising it gives back what they were granted |
| `OPS_SIGNALS_AGENT_TOKEN_MINUTES` | `60` | How long an access token lasts (5 to 1440) |
| `OPS_SIGNALS_AGENT_REGISTRATIONS_PER_HOUR` | `20` | How many new agents can register in an hour, for the whole install. More get `429`; agents already registered are not affected |
| `OPS_SIGNALS_TOOL_TIME_LIMIT_SECONDS` | `30` | How long a read tool call can take before the agent gets a timeout error; `0` turns it off ([agent contract](agent-contract.md#how-long-a-call-can-take)) |
| `OPS_SIGNALS_LOG_LEVEL` | `INFO` | How much the backend logs: `DEBUG`, `INFO`, `WARNING` or `ERROR`. Each agent call is an INFO line with its request ID |
| `OPS_SIGNALS_AGENT_ALLOW_PRIVATE_JWKS_URI` | `false` | Lets a `jwks_uri` be `http` or on a private address; for local testing only |

With the key set, `/mcp` always needs a valid token, also when no MCP or API token is set: an agent
whose token expired gets a `401` and signs in again.

Without the key, the server card is still served, and the OAuth addresses answer `404`.

### Try agent sign-in on the demo

To try agent sign-in on the demo, make a key and start the demo with it. The backend reads the key
only when it starts, so the key comes first:

```bash
openssl ecparam -name prime256v1 -genkey -noout \
  | openssl pkcs8 -topk8 -nocrypt > ops-signals-oauth.pem
OPS_SIGNALS_OAUTH_SIGNING_KEY="$(cat ops-signals-oauth.pem)" \
  docker compose -f docker-compose.demo.yml up
```

The agent addresses are on the web UI's address, `http://localhost:8080`. To check that sign-in is
on, register with an empty body:

```bash
curl -s -X POST http://localhost:8080/oauth/register -H "Content-Type: application/json" -d '{}'
```

The answer is `400` with "client_name is required"; `404` means the backend has no key. Then follow
the steps below with `http://localhost:8080` in place of `https://ops.example.com`. Started without
the key, the demo works as before, with sign-in off.

## Which scopes an agent can ask for

| Scope | Tools it opens |
| --- | --- |
| `findings:read` | `health`, `operational_status`, `services`, `service_metrics`, `findings`, `finding`, `analysis_runs`, `analysis_run` |
| `cases:read` | `cases`, `case`, `similar_cases`, `memory_status`, `assistant_knowledge_status` |
| `ask` | `question_answer`, `assistant_chat`, `memory_chat`, `analyzer_recommendation` (may use the configured AI) |
| `cases:write` | `create_case_from_finding`, `update_investigation`, `update_rca`, `update_resolution`, `index_case_memory` |

`findings:read` and `cases:read` together open the same tools as `OPS_SIGNALS_MCP_TOKEN`.

## Step 1: find Ops Signals

An agent given only `https://ops.example.com/mcp` can find the rest:

- `GET /mcp/server-card` names the server, its MCP address and that it needs an `Authorization` header.
- A call to `/mcp` without a token gets `401` with
  `WWW-Authenticate: Bearer realm="ops-signals", resource_metadata="https://ops.example.com/.well-known/oauth-protected-resource/mcp"`.
- That file names the authorization server, and `GET /.well-known/oauth-authorization-server` lists
  the register and token addresses, the scopes and the ways to prove who you are.
- `GET /.well-known/jwks.json` has the public key that access tokens are signed with.

## Step 2: register as a client

```http
POST /oauth/register
Content-Type: application/json

{
  "client_name": "agent1",
  "owner": "sales-platform",
  "contacts": ["agent1-oncall@example.com"],
  "software_id": "agent1-orchestrator",
  "software_version": "3.2.0",
  "grant_types": ["client_credentials"],
  "scope": "findings:read cases:read cases:write",
  "token_endpoint_auth_method": "private_key_jwt",
  "jwks_uri": "https://agent1.example.com/.well-known/jwks.json"
}
```

`client_name`, `owner`, `contacts` and `scope` are required. To prove who it is later, the agent
sends one of:

- `jwks_uri`: the https address of its public keys (`private_key_jwt`). It must be on a public address.
- `jwks`: the public keys themselves (`private_key_jwt`), so Ops Signals never calls out. Use this
  where the backend can't reach the agent.
- nothing, with `token_endpoint_auth_method` `client_secret_basic` or `client_secret_post`: Ops
  Signals makes a client secret and returns it once.

The answer is `201 Created`:

```json
{
  "client_id": "agt_3f9a1c2b7d4e6f80",
  "status": "active",
  "scope": "findings:read cases:read",
  "pending_scope": "cases:write",
  "registration_access_token": "reg_...",
  "registration_client_uri": "https://ops.example.com/oauth/register/agt_3f9a1c2b7d4e6f80"
}
```

Under the `auto` policy the read scopes are granted at once and the others wait for an Admin. With
nothing granted yet, `status` is `pending` and the token endpoint answers `unauthorized_client`.
Keep `registration_access_token`: with it, `GET` on `registration_client_uri` reads the registration
and `DELETE` removes it, and every token of that client stops working at once.

A missing or wrong field gets `400` with `invalid_client_metadata` and says which field.

## Step 3: get an access token

With `private_key_jwt`, the agent signs a short JWT with its private key (`ES256` or `RS256`) and
sends it:

```http
POST /oauth/token
Content-Type: application/x-www-form-urlencoded

grant_type=client_credentials
&client_id=agt_3f9a1c2b7d4e6f80
&client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer
&client_assertion=<signed JWT>
&scope=findings:read cases:read
```

The signed JWT has `iss` and `sub` set to the client ID, `aud` set to the token address
(`https://ops.example.com/oauth/token`), a new `jti` each time, and an `exp` at most 5 minutes away.
A `jti` that was already used is refused. With a client secret, send it with HTTP Basic or as
`client_id` and `client_secret` in the body instead.

`scope` is optional: without it the token gets every scope the client holds. The answer:

```json
{"access_token": "eyJ...", "token_type": "Bearer", "expires_in": 3600, "scope": "findings:read cases:read"}
```

The agent sends `Authorization: Bearer <access_token>` to `/mcp`, to the tool routes under
`/api/mcp/` and to `/api/agents/worker`. It opens nothing else in the API. Get a new token when it
expires.

On every call Ops Signals checks the token's signature, that it is meant for this address (`aud`
`https://ops.example.com/mcp`), that it hasn't expired, that the client is still registered, and the
scope the tool needs. A tool outside the token's scopes is left out of `tools/list`, and calling it
is refused with a message naming the scope it needs (`403` on the REST routes).

## Step 4: read the worker description

```http
GET /api/agents/worker
Authorization: Bearer <access_token>
```

```json
{
  "name": "Ops Signals",
  "worker_type": "AI_AGENT",
  "version": "0.6.6",
  "capabilities": ["findings:read", "cases:read"],
  "capability_details": [{"scope": "findings:read", "description": "...", "tools": ["health", "services", "..."]}],
  "endpoints": {"mcp": "https://ops.example.com/mcp", "rest": "https://ops.example.com/api/mcp", "token": "https://ops.example.com/oauth/token"},
  "card": "https://ops.example.com/mcp/server-card",
  "client_id": "agt_3f9a1c2b7d4e6f80"
}
```

It lists only what the calling token holds. An MCP token from the environment works here too.

## Step 5: the agent adds Ops Signals to its own registry

This happens inside the agent. It maps the worker description into its own format, for example its
name, capabilities and `endpoints.mcp`. Ops Signals is not called.

## Approve or remove an agent

Admins see the agents that registered, approve what they wait for and remove them over the API (a
page for it comes later):

| Call | What it does |
| --- | --- |
| `GET /api/agents/clients` | The registered agents: name, owner, contacts, scopes held and waiting, last token |
| `POST /api/agents/clients/{client_id}/approve` | Grants the scopes it waits for |
| `DELETE /api/agents/clients/{client_id}` | Removes it; its tokens stop working at once (on other backend pods within 10 seconds) |

The backend log has a warning line, with the client ID and name, for each registration, approval
and removal, and each call refused for a missing scope. Calls that are allowed are logged at INFO
level.

## What it needs

Nothing outside Ops Signals: registered clients and used `jti` values are kept in Postgres (tables
`agent_clients` and `agent_assertion_uses`, created at startup), and tokens are signed with the key
you set. The only outbound call is fetching an agent's `jwks_uri`, cached for 5 minutes; agents that
send `jwks` inline need none. That address must answer within 5 seconds. After a failure, Ops Signals
waits a minute before it asks again.

## Good to know

- With no API token set, the API is open, and so is approving agents. Set `OPS_SIGNALS_API_TOKEN`
  before you let agents register.
- `/oauth/register` is open to anyone who can reach it. The policy decides what a new registration
  gets: under `auto`, only reading. Use `pending` or `off` where that's too much. On the public
  internet, set `off` once your agents are registered: someone else could use up the hour's new
  registrations.
- Through the web UI's address, the agent routes (`/mcp`, `/oauth/`, `/.well-known/`, `/api/mcp/`
  and `/api/agents/worker`) pass the agent's own token through, so each agent gets only its scopes.
  The web UI's nginx adds its API token only to the other `/api/` routes, which the web UI uses.
- Not built yet: a browser login where a person approves an agent, exchanging a company identity
  provider's token for an Ops Signals token, per-task tokens limited to some services, event
  webhooks, and the A2A protocol.
