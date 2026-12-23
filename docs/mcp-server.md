# MCP Server

Ops Signals has an MCP server, so an MCP client (an AI assistant, an IDE or another agent) can read
findings, cases and analysis runs, and in write mode update cases. It runs two ways:

- **Over stdio**, started by the client on the same machine (below).
- **Over HTTP at `/mcp`** on the backend, for agents on other machines: see
  [Connect a remote agent over HTTP](#connect-a-remote-agent-over-http).

## Running it

The server is part of the existing CLI:

```bash
./.venv/bin/python -m intelligence.cli mcp
./.venv/bin/python -m intelligence.cli mcp-write
```

- **`mcp`** (read-only): `health`, `operational_status`, `services`, `service_metrics`, `findings`, `finding`, `cases`,
  `case`, `analysis_runs`, `analysis_run`, `similar_cases`, `memory_status`,
  `assistant_knowledge_status`.
- **`mcp-write`**: everything above, plus `create_case_from_finding`, `index_case_memory`,
  `update_investigation`, `update_rca`, `update_resolution`, and the chat and recommendation tools
  (`memory_chat`, `assistant_chat`, `analyzer_recommendation`, `question_answer`).

## Operational status over the last 24 hours

`operational_status` answers "what is the operational status over the last 24 hours?". It returns
the same numbers as `GET /api/overview/summary` and the Overview page: problems still active and
how many need attention, open cases, how many services are affected, a severity trend and problems
by category. `window` is `6h`, `24h` (the default) or `7d`; any other value is refused with an
error naming the allowed ones.

Over HTTP, an agent calls it at `/mcp` or over REST at `GET /api/mcp/overview/summary?window=24h`.
Its token needs the `findings:read` scope ([agent sign-in](agent-sign-in.md)). Every field of the
answer, the request ID, the time limit and each error are in the
[agent contract](agent-contract.md), version 1.

The tool list comes from `backend/app/api/mcp.py`; the read-only set is `_READ_ONLY_TOOLS` there.

## Testing it locally

```bash
./scripts/test_mcp.sh
MCP_MODE=mcp-write ./scripts/test_mcp.sh
```

The test script launches the stdio server and verifies `initialize` plus `tools/list`. It needs no
port. To check the HTTP endpoint, see [Check it with curl](#check-it-with-curl).

## Client configuration

```json
{
  "mcpServers": {
    "ops-signals": {
      "command": "python",
      "args": ["-m", "intelligence.cli", "mcp"],
      "cwd": "/path/to/ops-signals"
    }
  }
}
```

Use `mcp-write` instead of `mcp` if the client should be allowed to change cases and index memory.

## Connect a remote agent over HTTP

To let an agent on another machine use Ops Signals, point it at `https://<your backend>/mcp` with a
bearer token. The backend serves MCP over Streamable HTTP at `POST /mcp`, with the same tools as the
stdio server and no extra process to run.

1. Make a token for the agent and set it on the backend:

   ```bash
   export OPS_SIGNALS_MCP_TOKEN="$(openssl rand -hex 32)"
   export OPS_SIGNALS_MCP_WRITE_TOKEN="$(openssl rand -hex 32)"
   ```

2. Give the agent the address and one token. For Claude Code:

   ```bash
   claude mcp add --transport http ops-signals https://ops.example.com/mcp --header "Authorization: Bearer <token>"
   ```

   Other clients take the same two things, for example:

   ```json
   {
     "mcpServers": {
       "ops-signals": {
         "type": "http",
         "url": "https://ops.example.com/mcp",
         "headers": { "Authorization": "Bearer <token>" }
       }
     }
   }
   ```

### Claude Code says "Needs authentication"

Claude Code shows "Needs authentication" when Ops Signals was added without a token. Paste one:
Ops Signals has no browser login, so `claude mcp login` can't finish and reports a missing
`authorization_endpoint`, or a `404` when agent sign-in is off. Remove the server and add it again
with the header:

```bash
claude mcp remove ops-signals
claude mcp add --transport http ops-signals https://ops.example.com/mcp --header "Authorization: Bearer <token>"
```

Which way to connect depends on who uses the agent:

| Who connects | How |
| --- | --- |
| A person, from Claude Code or another client that would open a browser to log in | Paste `OPS_SIGNALS_MCP_TOKEN` in the `Authorization` header, as above. It doesn't expire |
| An agent that runs on its own, such as a bot or an orchestrator | It [registers itself](#let-agents-register-themselves) and gets its own tokens |

An access token from `/oauth/token` works in that header too, but only until it expires (1 hour by
default), and the client can't renew it.

### Let agents register themselves

Instead of handing out these tokens, you can let agents add Ops Signals by themselves: they read
`/mcp/server-card`, register at `/oauth/register` and get 1-hour access tokens at `/oauth/token`,
each with its own scopes. Turn it on with `OPS_SIGNALS_OAUTH_SIGNING_KEY`; see
[agent-sign-in.md](agent-sign-in.md).

### Which address to give the agent

Give the agent the web UI's address, the same one people open: `https://ops.example.com/mcp`. Every
setup passes `/mcp` on to the backend there:

- **Web UI image (Docker Compose, Helm):** its nginx passes `/mcp` and the agent REST routes
  (`/api/mcp/...`, `/api/agents/worker`) on with the agent's own token. It adds no token there,
  unlike the rest of `/api/`, where it adds the API token for the web UI. So a call there without a
  token gets only what an open install allows, and a token gets only its own tools.
- **Kubernetes with the chart's ingress:** the ingress sends `/mcp` straight to the backend.
- **Running from source (`./scripts/run_all.sh`):** the dev server on `:5174` passes `/mcp` on too,
  or use the backend's `:8001` directly.

If a company sign-in page stands in front of the web UI, let `/mcp` through it, or give agents the
backend's own address. **Integrations → Agents → Try it** shows the full address for each tool,
from `OPS_SIGNALS_PUBLIC_URL` when it is set, else the page's own address; you can change it there.

In Kubernetes, put the tokens in a Secret and pass them with `backend.extraEnv` (`secretKeyRef`).

### Which tools a token opens

| Token the agent sends | Tools |
| --- | --- |
| `OPS_SIGNALS_MCP_WRITE_TOKEN` or `OPS_SIGNALS_API_TOKEN` | every tool, as `mcp-write` |
| `OPS_SIGNALS_MCP_TOKEN` | the read-only tools, as `mcp` |
| an access token from `/oauth/token` ([agent sign-in](agent-sign-in.md)) | the tools of the scopes it holds |
| none, while no MCP or API token is set and agent sign-in is off | the read-only tools (a trusted network only) |

- Write tools always need a token. A read-only token can't see them in `tools/list`, and calling
  one is refused with an error that says it needs a write token.
- A missing or wrong token gets `401` with `WWW-Authenticate: Bearer`. With agent sign-in on, the
  header also names `resource_metadata`, where an agent that signs in with client credentials finds
  how to get a token.
- An MCP token opens `/mcp` and the same tools' REST routes under `/api/mcp/` (the read-only token
  their `GET` routes, the write token all of them), not the rest of the API. Give agents MCP tokens
  rather than the API token, so you can change one without signing out the web UI.
- A Grafana or signed-in Viewer gets only the read-only tools, whatever the token.
- A request sent from a web page on another site (an `Origin` header that isn't this site's or in
  `OPS_SIGNALS_CORS_ORIGINS`) is refused with `403`.

### Try it before you connect an agent

To check what an agent will get, open **Integrations → Agents → Try it** in the web UI (Admins). Pick
**MCP over HTTP** or **REST API**, act as a **Read-only agent** or a **Write agent**, pick a tool and
fill its arguments. The full address the agent calls shows under the tool as you choose, before
anything is sent. Press **Send** to see the answer as the agent gets it, with the request that was
sent. **Copy as curl** copies the command for the address shown. The backend makes the call itself with the access you picked, so no token
is needed there, and a refusal is the one an agent with that token gets. **How to connect an agent**,
next to it, has the setup steps. A2A, the agent-to-agent protocol, is listed as coming later.

### Call the tools over REST

Scripts and function-calling agents that don't speak MCP can call each tool's route under
`/api/mcp/` with the same tokens, for example `GET /api/mcp/findings?service=checkout-api` with the
read-only token. A read-only token gets `403` on a route that changes data.

### What the endpoint speaks

- MCP protocol versions `2025-11-25`, `2025-06-18`, `2025-03-26` and `2024-11-05`. A client that
  asks for another one is offered `2025-11-25`. A request whose `MCP-Protocol-Version` header names an
  unknown version gets `400`.
- Every answer is one JSON body on the same `POST`. There are no sessions and no server-sent events:
  `GET /mcp` and `DELETE /mcp` answer `405`. Notifications get `202` with no body.
- Methods: `initialize`, `ping`, `tools/list`, `tools/call`. A tool that fails returns a result with
  `isError: true` and says what was wrong (`Missing argument: service`, `finding not found`). An
  unexpected failure says only that the tool failed; the details are in the backend log.

### Check it with curl

```bash
curl -s https://ops.example.com/mcp \
  -H "Authorization: Bearer $OPS_SIGNALS_MCP_TOKEN" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"findings","arguments":{}}}'
```
