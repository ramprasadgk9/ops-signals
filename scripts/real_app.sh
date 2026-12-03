#!/usr/bin/env bash
# Try Ops Signals on a real app: the OpenTelemetry Demo, a small online shop with fake shoppers,
# sends its metrics to a Prometheus that Ops Signals analyzes every 5 minutes. Break the shop on
# purpose and watch Ops Signals find it. Guide: docs/try-with-a-real-app.md.
#
#   ./scripts/real_app.sh check             download the shop's files and check the setup; starts nothing
#   ./scripts/real_app.sh up                start the shop and Ops Signals (the published version)
#   ./scripts/real_app.sh up --from-source  the same, with Ops Signals built from this checkout
#   ./scripts/real_app.sh status            what runs, which faults are on, are metrics arriving
#   ./scripts/real_app.sh faults            the faults you can turn on
#   ./scripts/real_app.sh break <fault>     turn a fault on (and tell Ops Signals a change happened)
#   ./scripts/real_app.sh fix               turn every fault off
#   ./scripts/real_app.sh load <shoppers>   change the number of fake shoppers (start: 10)
#   ./scripts/real_app.sh logs [service]    follow the logs
#   ./scripts/real_app.sh down              stop everything; history is kept for the next up
#   ./scripts/real_app.sh down --wipe       stop everything and delete its history
#
# Ports, on this machine only: Ops Signals REAL_APP_UI_PORT (8180), the shop REAL_APP_SHOP_PORT
# (8181), Prometheus REAL_APP_PROMETHEUS_PORT (9190). Runs as its own compose project with its own
# Postgres and Qdrant, so it never touches the development stack's data.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="$ROOT_DIR/examples/real-app"
UPSTREAM_DIR="$APP_DIR/upstream"
STATE_DIR="$APP_DIR/.state"
PROJECT="ops-signals-real-app"

UI_PORT="${REAL_APP_UI_PORT:-8180}"
SHOP_PORT="${REAL_APP_SHOP_PORT:-8181}"
PROMETHEUS_PORT="${REAL_APP_PROMETHEUS_PORT:-9190}"
START_SHOPPERS=10

# The shop's files, from the OpenTelemetry Demo 3.1.0 release commit. To move to a newer release:
# change UPSTREAM_REF and the versions in examples/real-app/real-app.env, then update the checksums.
UPSTREAM_REPO="open-telemetry/opentelemetry-demo"
UPSTREAM_REF="dedc0178918e260823323b8d95005a8cb924b007"
UPSTREAM_FILES="
2d968d4a19e0d2634159c5c6bb4ee5079ae73ea9abb979e9dcd30b56e2a94633 compose.yaml
97afc7af4b60493d7051d6564191dcc14dd0bc2643a2ced8fa6d704dd668ac96 .env
761c5e451e2a66e2a2fda83f1f8d450fa6ab4a63db3c4fc4999a8e308efa1ea7 otel-config.yml
20a4c5d54e4c274f4c569e815294a2188b2ecc46878a5a2cc4b3123bfdeb5061 src/flagd/demo.flagd.json
10ac57f3966abec260682152a7ce7bb47c179ab49d969a05cd331c96e9ceb536 src/postgresql/init.sql
5c6a048e000b1871a8ac28129973136ebc1629f30049452fdc98251d9fcccf78 src/otel-collector/otelcol-config.yml
"

# The faults: name | flag | value when on | service it hits | what happens, in plain words.
FAULTS="
payments|paymentFailure|50%|payment|Half of all payments fail
payments-down|paymentUnreachable|on|payment|Checkout can't reach the payment service
cpu|adHighCpu|on|ad|The ad service burns CPU
memory|emailMemoryLeak|100x|email|The email service leaks memory
cart|cartFailure|50%|cart|Some cart requests fail (about 1 in 12)
products|productCatalogFailure|on|product-catalog|One product always fails to load
db-locks|productCatalogLockContention|on|product-catalog|The product database locks up and gets slow
slow-shipping|intlShippingSlowdown|5sec|shipping|International shipping quotes take 5 seconds longer
"

say() { printf '%s\n' "$*"; }
die() { printf 'real_app: %s\n' "$*" >&2; exit 1; }

compose() {
  docker compose --project-name "$PROJECT" --project-directory "$UPSTREAM_DIR" \
    --env-file "$UPSTREAM_DIR/.env" --env-file "$APP_DIR/real-app.env" \
    -f "$UPSTREAM_DIR/compose.yaml" -f "$APP_DIR/compose.yaml" "$@"
}

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

# Downloads the shop's files once per pinned version and checks each one against its checksum. The
# fault switch file changes while the shop runs, so it's checked only when downloaded.
fetch_upstream() {
  if [[ -f "$UPSTREAM_DIR/.pinned" && "$(cat "$UPSTREAM_DIR/.pinned")" == "$UPSTREAM_REF" ]]; then
    return
  fi
  command -v curl >/dev/null 2>&1 || die "curl is needed to download the shop's files"
  say "Downloading the shop's files (OpenTelemetry Demo, commit ${UPSTREAM_REF:0:12})..."
  rm -rf "$UPSTREAM_DIR"
  mkdir -p "$UPSTREAM_DIR"
  local sum path target
  while read -r sum path; do
    [[ -z "$path" ]] && continue
    target="$UPSTREAM_DIR/$path"
    mkdir -p "$(dirname "$target")"
    curl -fsSL "https://raw.githubusercontent.com/$UPSTREAM_REPO/$UPSTREAM_REF/$path" -o "$target" \
      || die "could not download $path"
    if [[ "$(sha256 "$target")" != "$sum" ]]; then
      rm -rf "$UPSTREAM_DIR"
      die "$path does not match its checksum; nothing was started"
    fi
  done <<<"$UPSTREAM_FILES"
  printf '%s\n' "$UPSTREAM_REF" >"$UPSTREAM_DIR/.pinned"
}

need_running() {
  [[ -f "$UPSTREAM_DIR/.pinned" ]] || die "not set up yet: run ./scripts/real_app.sh up first"
  compose ps --status running --services 2>/dev/null | grep -qx flagd-ui || die "the shop isn't running: run ./scripts/real_app.sh up first"
}

fault_line() {
  local line
  while IFS= read -r line; do
    [[ "${line%%|*}" == "$1" ]] && { printf '%s\n' "$line"; return 0; }
  done <<<"$FAULTS"
  return 1
}

# Writes one fault switch inside the flagd-ui container, the way the shop's own switch page does, so
# flagd sees the change at once. Prints the switch's value before the change.
set_flag() {
  local flag="$1" value="$2" current updated
  current="$(compose exec -T flagd-ui cat /app/data/demo.flagd.json)"
  updated="$(printf '%s' "$current" | python3 -c '
import json, sys
flag, value = sys.argv[1], sys.argv[2]
data = json.load(sys.stdin)
entry = data["flags"][flag]
if value not in entry["variants"]:
    sys.exit(f"{flag} has no value {value!r}")
entry["defaultVariant"] = value
rule = entry.get("targeting", {}).get("if")
if isinstance(rule, list) and len(rule) == 3 and isinstance(rule[1], str):
    rule[1] = value  # switched by a rule (one product), not by the default
print(json.dumps(data, indent=2))
' "$flag" "$value")"
  printf '%s\n' "$updated" | compose exec -T flagd-ui sh -c 'cat > /app/data/demo.flagd.json'
}

active_flags() {
  compose exec -T flagd-ui cat /app/data/demo.flagd.json | python3 -c '
import json, sys
for name, entry in json.load(sys.stdin)["flags"].items():
    rule = entry.get("targeting", {}).get("if")
    value = rule[1] if isinstance(rule, list) and len(rule) == 3 and isinstance(rule[1], str) and rule[1] != "off" else entry["defaultVariant"]
    if value != "off":
        print(f"{name}={value}")
'
}

# Tells Ops Signals a change happened, as a CI job or flag service would, so its findings can say
# what changed just before. Failing to tell it never stops the fault.
post_event() {
  local service="$1" description="$2" body
  body="$(python3 -c 'import json, sys; print(json.dumps({"service": sys.argv[1], "type": "feature_flag", "source": "real-app script", "description": sys.argv[2]}))' "$service" "$description")"
  if ! curl -fsS -o /dev/null -X POST "http://127.0.0.1:$UI_PORT/api/events" -H 'Content-Type: application/json' -d "$body"; then
    say "  (could not tell Ops Signals about the change; the fault is on anyway)"
  fi
}

# What the script did and when, for comparing with what Ops Signals found.
note() {
  mkdir -p "$STATE_DIR"
  python3 -c 'import json, sys, datetime; print(json.dumps({"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "action": sys.argv[1], "detail": sys.argv[2]}))' "$1" "$2" >>"$STATE_DIR/actions.jsonl"
}

wait_for() {
  local url="$1" label="$2" seconds="$3" waited=0
  until curl -fsS -o /dev/null "$url" 2>/dev/null; do
    if (( waited >= seconds )); then die "$label did not answer at $url after ${seconds}s (./scripts/real_app.sh logs)"; fi
    sleep 5
    waited=$((waited + 5))
  done
}

# Which Ops Signals backend the stack runs, in words: the commit it was built from, or the
# published version.
running_version() {
  local image
  image="$(compose ps --format '{{.Image}}' signals-backend 2>/dev/null | head -1)"
  case "$image" in
    "") say "not running" ;;
    *:source) say "built from this checkout, commit $(cat "$STATE_DIR/source-revision" 2>/dev/null || echo unknown)" ;;
    *) say "image ${image##*:}" ;;
  esac
}

cmd_up() {
  local from_source=""
  case "${1:-}" in
    "") ;;
    --from-source) from_source=1 ;;
    *) die "up takes no option but --from-source, got '$1'" ;;
  esac
  command -v docker >/dev/null 2>&1 || die "Docker is needed"
  command -v python3 >/dev/null 2>&1 || die "python3 is needed"
  fetch_upstream
  if [[ -n "$from_source" ]]; then
    # A local tag no registry has, so nothing is pulled over it; the web UI stays published.
    export OPS_SIGNALS_VERSION=source
    export OPS_SIGNALS_WEB_VERSION="${OPS_SIGNALS_WEB_VERSION:-latest}"
    local revision
    revision="$(git -C "$ROOT_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    if [[ -n "$(git -C "$ROOT_DIR" status --porcelain -- backend intelligence config config.yaml sql requirements.txt 2>/dev/null)" ]]; then
      revision="$revision with local changes"
    fi
    say "Building Ops Signals from this checkout ($revision). The first build takes 5-10 minutes;"
    say "later ones only redo what changed."
    compose build signals-backend || die "building Ops Signals failed (see the output above)"
    mkdir -p "$STATE_DIR"
    printf '%s\n' "$revision" >"$STATE_DIR/source-revision"
  elif [[ "$(compose ps --format '{{.Image}}' signals-backend 2>/dev/null | head -1)" == *:source && -z "${OPS_SIGNALS_VERSION:-}" ]]; then
    say "Note: Ops Signals was built from this checkout before; this up switches to the published"
    say "version. Use ./scripts/real_app.sh up --from-source to keep your build."
  fi
  say "Starting the shop and Ops Signals (the first start downloads a few GB of images)..."
  compose up -d --quiet-pull
  say "Waiting for Ops Signals (the first start takes a few minutes)..."
  wait_for "http://127.0.0.1:$UI_PORT/api/health" "Ops Signals" 900
  wait_for "http://127.0.0.1:$SHOP_PORT/" "The shop" 300
  note up "shoppers=$START_SHOPPERS"
  cat <<EOF

Ready.
  Ops Signals   http://localhost:$UI_PORT ($(running_version))
  The shop      http://localhost:$SHOP_PORT
  Shoppers      http://localhost:$SHOP_PORT/loadgen/
  Prometheus    http://localhost:$PROMETHEUS_PORT

Ops Signals analyzes the shop every 5 minutes. Give it about an hour of normal traffic to learn
what "usual" looks like, then break something:
  ./scripts/real_app.sh faults
  ./scripts/real_app.sh break payments
EOF
}

cmd_faults() {
  say "Faults (./scripts/real_app.sh break <name>):"
  local name flag value service text
  while IFS='|' read -r name flag value service text; do
    [[ -z "$name" ]] && continue
    printf '  %-14s %s (%s)\n' "$name" "$text" "$service"
  done <<<"$FAULTS"
  say ""
  say "More shoppers instead of a fault: ./scripts/real_app.sh load 80"
}

cmd_break() {
  local wanted="${1:-}" line name flag value service text
  [[ -n "$wanted" ]] || { cmd_faults; exit 1; }
  line="$(fault_line "$wanted")" || { say "No fault called '$wanted'."; cmd_faults; exit 1; }
  IFS='|' read -r name flag value service text <<<"$line"
  need_running
  set_flag "$flag" "$value"
  note break "$name $flag=$value service=$service"
  post_event "$service" "Turned on $flag=$value: $text"
  say "On: $text."
  say "Ops Signals analyzes every 5 minutes; look at Findings in 5-15 minutes. Turn it off with: ./scripts/real_app.sh fix"
}

cmd_fix() {
  need_running
  local active entry flag name fault_flag value service text
  active="$(active_flags)"
  if [[ -z "$active" ]]; then
    say "No fault is on."
    return
  fi
  for entry in $active; do
    flag="${entry%%=*}"
    set_flag "$flag" off
    # Flags turned on in the shop's own switch page may not be in FAULTS; they're turned off all
    # the same, only without telling Ops Signals.
    while IFS='|' read -r name fault_flag value service text; do
      if [[ "$fault_flag" == "$flag" ]]; then post_event "$service" "Turned off $flag"; fi
    done <<<"$FAULTS"
    note fix "$flag=off"
    say "Off: $flag"
  done
}

cmd_load() {
  local users="${1:-}" rate
  [[ "$users" =~ ^[0-9]+$ ]] && (( users >= 1 && users <= 500 )) || die "give a number of shoppers from 1 to 500, e.g. load 80"
  need_running
  rate=$(( users / 10 > 0 ? users / 10 : 1 ))
  curl -fsS -o /dev/null -X POST "http://127.0.0.1:$SHOP_PORT/loadgen/swarm" \
    --data-urlencode "user_count=$users" --data-urlencode "spawn_rate=$rate" \
    || die "the shopper control page did not answer (http://localhost:$SHOP_PORT/loadgen/)"
  note load "shoppers=$users"
  say "Shoppers: $users (was $START_SHOPPERS at start). A traffic change is not a deploy, so Ops Signals is not told about it."
}

cmd_status() {
  [[ -f "$UPSTREAM_DIR/.pinned" ]] || { say "Not set up yet: ./scripts/real_app.sh up"; return; }
  local running total series
  running="$(compose ps --status running --services 2>/dev/null | wc -l | tr -d ' ')"
  total="$(compose config --services 2>/dev/null | wc -l | tr -d ' ')"
  say "Containers running: $running (setup jobs exit when done; about $((total - 1)) expected)"
  if compose ps --status running --services 2>/dev/null | grep -qx flagd-ui; then
    local active
    active="$(active_flags)"
    say "Faults on: ${active:-none}"
  fi
  series="$(curl -fsS "http://127.0.0.1:$PROMETHEUS_PORT/api/v1/query" --data-urlencode 'query=count(count by (service_name) ({service_name!=""}))' 2>/dev/null \
    | python3 -c 'import json, sys; r = json.load(sys.stdin)["data"]["result"]; print(r[0]["value"][1] if r else 0)' 2>/dev/null || echo "?")"
  say "Services sending metrics to Prometheus: $series"
  if curl -fsS -o /dev/null "http://127.0.0.1:$UI_PORT/api/health" 2>/dev/null; then
    say "Ops Signals: up at http://localhost:$UI_PORT, $(running_version)"
  else
    say "Ops Signals: not answering"
  fi
}

cmd_down() {
  [[ -f "$UPSTREAM_DIR/.pinned" ]] || { say "Nothing to stop."; return; }
  if [[ "${1:-}" == "--wipe" ]]; then
    compose down -v --remove-orphans
    rm -rf "$STATE_DIR"
    say "Stopped, and its history deleted."
  else
    compose down --remove-orphans
    say "Stopped. History is kept; ./scripts/real_app.sh up continues where it left off."
  fi
}

case "${1:-}" in
  check) fetch_upstream; compose config --quiet && say "Setup is valid. Start it with ./scripts/real_app.sh up" ;;
  up) shift; cmd_up "${1:-}" ;;
  status) cmd_status ;;
  faults) cmd_faults ;;
  break) shift; cmd_break "${1:-}" ;;
  fix) cmd_fix ;;
  load) shift; cmd_load "${1:-}" ;;
  logs) shift; fetch_upstream; compose logs -f --tail 100 "$@" ;;
  down) shift; cmd_down "${1:-}" ;;
  *) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
