# Agent contract: operational status

This is the contract for an agent that asks Ops Signals for the operational status: what it sends,
what it gets back, and every error it can get. It covers one tool, `operational_status`, as
**contract version 1**. Within version 1, an agent built against this page keeps working: changes
that would break it get a new version.

How an agent registers and gets a token is in [agent sign-in](agent-sign-in.md); the other tools are
in [MCP server](mcp-server.md). How to run the whole package, check it's ready and test it is in
[agent package](agent-package.md).

## What is the operational status tool?

`operational_status` answers "what is the operational status over the last 24 hours?". It returns
the same numbers as the Overview page: problems still active and how many need attention, open
cases, how many services are affected, a severity trend and problems by category.

| | |
| --- | --- |
| Tool | `operational_status` |
| Contract version | 1 |
| Scope it needs | `findings:read` |
| Over MCP | `POST /mcp`, JSON-RPC `tools/call` with `"name": "operational_status"` |
| Over REST | `GET /api/mcp/overview/summary?window=24h` |
| Changes anything? | No. It only reads. |

## What to send

One input, `window`: how far back to look.

| `window` | Means |
| --- | --- |
| `6h` | The last 6 hours |
| `24h` | The last 24 hours. The default when `window` is left out. |
| `7d` | The last 7 days |

Over MCP:

```bash
curl -s http://localhost:8080/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -H "X-Request-ID: dispatch-42" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
"params":{"name":"operational_status","arguments":{"window":"24h"}}}'
```

The answer is in `result.content[0].text`, as JSON text. `result.isError` is `false`.

Over REST:

```bash
curl -s "http://localhost:8080/api/mcp/overview/summary?window=24h" \
  -H "Authorization: Bearer $TOKEN" \
  -H "X-Request-ID: dispatch-42"
```

The answer is the response body.

## What comes back

The same fields over MCP and REST. An example:

```json
{
  "generated_at": "2026-12-22T09:30:00.120000Z",
  "window": "24h",
  "active_findings": 4,
  "attention_findings": 1,
  "context_findings": 3,
  "open_cases": 2,
  "behavior_changes": 3,
  "impacted_services": 2,
  "memory_items": 5,
  "severity_trend": [
    {"timestamp": "2026-12-22T08:00:00Z", "critical": 0, "high": 1, "medium": 2, "low": 0}
  ],
  "category_breakdown": [
    {"category": "latency", "count": 2},
    {"category": "errors", "count": 1}
  ]
}
```

| Field | Type | Means |
| --- | --- | --- |
| `generated_at` | time, ISO 8601, UTC | When Ops Signals counted |
| `window` | `6h`, `24h` or `7d` | The window counted |
| `active_findings` | whole number | Problems found in the window that are still active. A problem every run sees again counts once. |
| `attention_findings` | whole number | Of those, how many need attention |
| `context_findings` | whole number | The rest: worth knowing, not urgent. `attention_findings + context_findings = active_findings`. |
| `open_cases` | whole number | Cases not closed, **whatever the window** |
| `behavior_changes` | whole number | Changes in how a metric behaves, found in the window |
| `impacted_services` | whole number | Services with an active problem |
| `memory_items` | whole number | Past cases in operational memory, **whatever the window** |
| `severity_trend` | list | Per hour (per day for `7d`): problems at their worst severity, as `critical`, `high`, `medium`, `low` counts. Hours with none are left out. |
| `category_breakdown` | list | Problems per category, most first |

The numbers change as Ops Signals keeps analyzing, so two calls a minute apart can differ. To check
them, compare with the Overview page's matching window at the same moment.

## Which request ID to send

Send `X-Request-ID` with a call, and the answer carries the same value back in `X-Request-ID`. Ops
Signals writes it into the log line for that call, so your record of the call and the Ops Signals
log can be matched.

- It's kept when it's 1 to 128 characters of letters, digits, `.`, `_` and `-`.
- Missing, or anything else: Ops Signals makes a new one (a UUID) and sends that back.
- Every answer carries one, errors and refusals included.
- The log line names the agent, the tool and the request ID, for example
  `2026-12-22 09:30:00,120 INFO backend.app.api.mcp_http: Agent agt_3f… ('agent1') called operational_status over MCP (request dispatch-42)`.
- These lines are at INFO, the default `OPS_SIGNALS_LOG_LEVEL`. Set to `WARNING` or `ERROR`, only
  refusals and failures are written.

## How long a call can take

A call answers within about **30 seconds**. When the database is slow, Ops Signals stops the query
at the limit and answers with an error that says so: it doesn't leave the agent waiting.

The Admin sets the limit with `OPS_SIGNALS_TOOL_TIME_LIMIT_SECONDS` (`0` turns it off). It applies
to every read tool. Write tools and the tools that ask the AI aren't cut off: the database still
stops their queries at the limit, and a stopped write is undone, so an agent is never told a write
failed when it then happened.

## Which errors it can get

| What happened | Over MCP | Over REST |
| --- | --- | --- |
| No token, or a wrong or expired one | HTTP `401`, with `WWW-Authenticate` pointing to where to get a token | `401`, once the Admin has set `OPS_SIGNALS_API_TOKEN` (without it the REST routes are open, like the rest of the API; [agent sign-in](agent-sign-in.md#good-to-know)) |
| The token lacks `findings:read` | JSON-RPC error `-32602`: "operational_status needs the findings:read scope…" | `403`, the same message |
| `window` isn't `6h`, `24h` or `7d` | `isError: true`: "window must be one of 6h, 24h, 7d, got '48h'" | `422` |
| Past the time limit | `isError: true`: "The operational_status tool took longer than 30 seconds, so Ops Signals stopped it. Try again in a moment." | `504`, the same message |
| The database stopped a slow query | `isError: true`: "The database took too long to answer. Details are in the server log (error 1a2b3c4d)." | `504`, the same message |
| The database can't be reached | `isError: true`: "The database is unavailable right now. Details are in the server log (error 1a2b3c4d)." | `503`, the same message |
| Anything else failed | `isError: true`: "The operational_status tool failed on the server. Details are in the server log (error 1a2b3c4d)." | `500` |

Over REST, the message is in the body's `detail`. Error messages never include internal details:
the server log has those, under the error id and the request ID.

Safe to retry: the time limit, the slow database and the database being down. Fix the call first
for a missing scope, a bad window or a bad token (get a new token when it expired).

## Which limits apply

| Limit | Value | Set by |
| --- | --- | --- |
| Access token lifetime | 60 minutes; get a new one when it runs out | `OPS_SIGNALS_AGENT_TOKEN_MINUTES` |
| New agent registrations | 20 an hour, for the whole install; more get `429` | `OPS_SIGNALS_AGENT_REGISTRATIONS_PER_HOUR` |
| Registration and token request size | 64 KB | Fixed |
| Time per tool call | 30 seconds | `OPS_SIGNALS_TOOL_TIME_LIMIT_SECONDS` |

## What counts as a breaking change

Version 1 stays as it is. These would need version 2:

- Removing or renaming a field, or changing its type or meaning.
- Removing or renaming the tool, a `window` value, or the REST address.
- Changing which scope the tool needs.

These don't break version 1, so an agent should accept them: a new field in the answer, a new
`window` value, a new error message wording, a new category in `category_breakdown`.

A test pins the version 1 fields and inputs (`tests/api_backend/test_tool_contract.py`), so a change
that breaks the contract fails before it ships.
