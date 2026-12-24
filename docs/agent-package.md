# Run Ops Signals as an agent package

This page is for a team that wants to run Ops Signals as an operational agent for another agent or
orchestrator. It covers what to start, how to tell it's ready, the one action to call, where the
data comes from, which tests prove it, and what it doesn't do. Each section links to the full
detail.

## What is the Ops Signals agent package?

The package is the Ops Signals backend, started with Docker Compose from a known source commit,
with agent sign-in turned on. Another agent registers with it, gets a token and calls its
`operational_status` tool over MCP or REST, to ask "how are things over the last 24 hours?". The
answer is counts of active findings, open cases and services affected, plus a severity trend,
always from the latest data.

| Part | What it is |
| --- | --- |
| Source | This repository, at a commit or release tag on `main` |
| Framework | Python 3.12, FastAPI, MCP Streamable HTTP; PostgreSQL and Qdrant for storage |
| Libraries | Exact versions and checksums in [`requirements.lock`](../requirements.lock) |
| Container recipe | [`docker/backend.Dockerfile`](../docker/backend.Dockerfile), started by [`docker-compose.demo.yml`](../docker-compose.demo.yml) |
| Main action | `operational_status`, contract version 1 ([agent contract](agent-contract.md)) |
| Sign-in | OAuth client registration and tokens ([agent sign-in](agent-sign-in.md)) |

## Which version should I run?

Run release 0.7.0 or later: it's the first release with agent sign-in, the request ID, the time
limit and the locked libraries. Start it with `OPS_SIGNALS_VERSION` set, as below, so the demo uses
exactly that release's published images, and record the version with your results.

To run a newer commit on `main` instead, build the images from the source with `--build` in place
of `OPS_SIGNALS_VERSION`, and record the commit:

```bash
git rev-parse HEAD
```

Every build of the same commit installs the same libraries: the images install only from
`requirements.lock`, with `pip install --require-hashes`, so a library can't change between two
builds. To change a library, refresh the lock with `scripts/lock_dependencies.sh` and run the tests
([Contributing](../CONTRIBUTING.md#common-kinds-of-contribution)).

## What do I need to run it?

- Docker with Compose v2.20 or later.
- About 4 GB of memory for Docker, and about 5 GB of disk for the images.
- Free ports on the host: `8080` (Ops Signals web UI, API and `/mcp`), `9091` (Prometheus),
  `9094` (Alertmanager) and `8090` (the Slack-style alert channel). Change them with
  `DEMO_WEB_PORT`, `DEMO_PROMETHEUS_PORT`, `DEMO_ALERTMANAGER_PORT` and `DEMO_SLACK_PORT`.
- `openssl` to make the signing key, and `curl` and `jq` to try the calls.

No AI model and no production system is needed. Postgres and Qdrant run inside the stack and have
no host ports.

## How do I start it?

From the repository folder, at the release's tag (`git checkout v0.7.1`), make a signing key once,
then start the stack with it:

```bash
openssl ecparam -name prime256v1 -genkey -noout \
  | openssl pkcs8 -topk8 -nocrypt > ops-signals-oauth.pem
```

```bash
OPS_SIGNALS_VERSION=0.7.1 \
  OPS_SIGNALS_OAUTH_SIGNING_KEY="$(cat ops-signals-oauth.pem)" \
  docker compose -f docker-compose.demo.yml up
```

Without `OPS_SIGNALS_VERSION`, the demo uses whatever `latest` image Docker already has, which can
be an older release.

The key turns agent sign-in on and signs the tokens. Keep it out of version control
(`.gitignore` already covers `*.pem`). To limit every agent to reading, add
`OPS_SIGNALS_AGENT_MAX_SCOPES=findings:read,cases:read` to the start command. All the settings are
in [Turn agent sign-in on](agent-sign-in.md#turn-agent-sign-in-on).

Stop it with `docker compose -f docker-compose.demo.yml down`. Add `-v` to delete its data too.

## How do I know it's ready?

Three checks, none of which needs a token:

| Check | Ready when |
| --- | --- |
| `curl -s http://localhost:8080/api/health/live` | `{"status": "ok"}`: the backend process is up |
| `curl -s http://localhost:8080/api/health` | `{"status": "ok", "database": "ok"}`. It answers `503` while the database can't be reached |
| `curl -s -X POST http://localhost:8080/oauth/register -H "Content-Type: application/json" -d '{}'` | `400` with `client_name is required`: agent sign-in is on. `404` means the backend started without the key |

`/api/health` is about the Ops Signals backend itself, not the services it watches. For their
state, call `operational_status`.

To discover what an agent can call, read the server card at `/mcp/server-card`, or list the tools
with `GET /api/mcp/tools`.

## How does an agent call it?

1. Register once and keep the client id and secret
   ([Step 2](agent-sign-in.md#step-2-register-as-a-client)).
2. Get a token, which lasts an hour ([Step 3](agent-sign-in.md#step-3-get-an-access-token)).
3. Call `operational_status` over MCP (`POST /mcp`) or REST
   (`GET /api/mcp/overview/summary?window=24h`), with the token and, ideally, an `X-Request-ID`
   ([What to send](agent-contract.md#what-to-send)).

The tool needs only the `findings:read` scope. It reads and never changes anything.

## Where does the data come from?

The demo stack makes its own data: a made-up online shop with four services, a deploy that slows
checkout, a database pool that runs out and a failing orders flow
([The story](demo.md#the-story)). No real system or customer data is involved.

- **Loading the data is separate from reading it.** A one-shot `demo-seeder` container records the
  history and the past cases through the API, then exits. Live metrics keep arriving from the demo's
  Prometheus and OTLP sender. `operational_status` only reads.
- **The answer is always the latest data**, so counts change as the demo runs: new findings appear
  and old ones age out of the window. Two calls at the same moment over MCP and REST return the
  same numbers, and they match the Overview page's "Last 24 hours".

To run against your own metrics instead, use
[`docker-compose.packaged.yml`](../docker-compose.packaged.yml), which takes the same agent
settings, and point it at your Prometheus or OpenTelemetry Collector.

## Which tests prove it?

Run the focused tests from the repository folder:

```bash
pytest -q tests/api_backend/test_tool_contract.py \
  tests/api_backend/test_agent_oauth.py \
  tests/api_backend/test_mcp_http.py \
  tests/api_backend/test_health_checks_database.py \
  tests/test_mcp_operational_status.py \
  tests/test_dependency_lock.py \
  tests/test_demo_compose_agents.py
```

They take under a minute and need no Docker. They cover:

| Area | What's checked |
| --- | --- |
| Status | `operational_status` over MCP and REST returns the version 1 fields, with the same numbers |
| Readiness | `/api/health` answers `503` when the database is down; `/api/health/live` stays `200` |
| Invalid input | A window other than `6h`, `24h` or `7d` is refused, over MCP and REST |
| Refused calls | No token or a wrong token gets `401`; a token without the scope is refused before the tool runs |
| Failed database or timeout | A database that's down gives `503`, a slow query `504`, a tool past its time limit an error. None of these returns a success |
| Request ID | Sent back on every answer, errors included, and written in the log lines |
| Package | The lock covers every library with a checksum, and the images and CI install only from it |

The whole backend suite runs with `pytest -q --ignore=tests/scenarios`.

## What doesn't it do?

- It doesn't fix anything or change the systems it watches. The tool reads only.
- It doesn't need or touch production systems. The demo stack runs on its own data.
- It doesn't use an AI model for `operational_status`. The counts come straight from the database.
- Tokens are not limited to one task or one service: a token can do everything its scopes allow,
  until it expires.
- It doesn't send events to agents. Agents ask when they need an answer.
- Releases before 0.7.0 don't include agent sign-in.
