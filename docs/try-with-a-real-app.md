# Try Ops Signals on a Real App

Yes: run `./scripts/real_app.sh up` to try Ops Signals on a real running app instead of the
demo's scripted numbers. It starts a small online shop with fake shoppers, sends its metrics to
Prometheus, and has Ops Signals analyze them every 5 minutes. Then you break the shop on purpose
and watch what Ops Signals finds:

```bash
./scripts/real_app.sh up
./scripts/real_app.sh break payments
```

The shop is the [OpenTelemetry Demo](https://opentelemetry.io/docs/demo/), a sample app of about
fifteen small services that the OpenTelemetry community maintains for exactly this kind of
testing. Ops Signals doesn't change it: it only adds a Prometheus for the metrics and turns on the
analysis.

## Why Try It on a Real App

The real app answers the question the scripted demo can't: **does Ops Signals find real problems
in real traffic, and does it stay quiet when nothing is wrong?** The demo's numbers were written
to tell one story, so it always "works". The shop's numbers come from real services handling fake
shoppers, with all the ordinary noise of a running system, and you decide what breaks and when.

What you get from it:

- **Proof on data nobody scripted.** You break the shop, and you see whether a finding appears on
  the right service, how many minutes it takes, and whether it names the switch you turned.
- **A check that it stays quiet.** With nothing broken, no new changes should be reported.
- **The setup many teams run.** The shop sends OpenTelemetry metrics through an OpenTelemetry
  Collector into Prometheus, and Ops Signals reads Prometheus. If your services are instrumented
  with OpenTelemetry and stored in Prometheus, this is your setup in small.
- **A way to test a change before it's released**: run Ops Signals built from a branch against the
  same shop ([below](#test-a-branch-before-it-is-released)).

Everything runs on your own machine, with its own database, and is gone after
`./scripts/real_app.sh down --wipe`.

## Quick Test in Four Steps

The shortest way to see Ops Signals find a real problem takes about an hour and a half, mostly
waiting:

```bash
./scripts/real_app.sh up
./scripts/real_app.sh break payments
./scripts/real_app.sh fix
./scripts/real_app.sh down --wipe
```

1. `up`, then leave it for **about an hour**, so Ops Signals learns what normal looks like.
2. `break payments`, wait **15 minutes**, open **Findings** at http://localhost:8180. Expect, on the
   payment service: "Share of requests that failed rose sharply and stayed higher", with "Turned on
   paymentFailure" shown as the change behind it.
3. `fix`, wait **20 minutes**: no new change should be reported.
4. `down --wipe` stops everything and deletes its data.

[Check It Works](#check-it-works) lists what to look at after each step.

Ops Signals 0.6.6 and earlier read only a few of the shop's metrics and miss most of these breaks:
support for OpenTelemetry metrics in Prometheus comes in the release after 0.6.6. Until then, start
with `./scripts/real_app.sh up --from-source` on `main` instead of `up`
([Test a Branch Before It Is Released](#test-a-branch-before-it-is-released)).

## Real App or Scripted Demo: Which to Use

Use the scripted demo ([`demo.md`](demo.md)) to see every feature in five minutes: it comes with
weeks of history, past cases and an enriched alert, and shows the same thing every time. Use the
real app to see Ops Signals work on traffic nobody scripted, and to break things yourself.

| | Scripted demo | Real app |
|---|---|---|
| Data | Made-up numbers that tell one story | A real shop with fake shoppers |
| Ready after | A few minutes, with weeks of history | Findings after about an hour of normal traffic |
| Same result each time | Yes | No: real traffic varies |
| Break it yourself | No | Yes, 8 faults and a traffic switch |
| Past cases and recurring problems | Yes, seeded | Only the ones you create |

## What You Need to Run It

You need Docker with Compose v2, Python 3 and curl. The whole stack uses about 2.5 GB of memory,
so give Docker at least 4 GB. The first start downloads a few GB of images. Everything listens on this machine only, on its own
ports, with its own database, so it runs next to the development stack without touching its data:

| What | Address |
|---|---|
| Ops Signals | http://localhost:8180 |
| The shop | http://localhost:8181 |
| Fake shoppers (how many, how fast) | http://localhost:8181/loadgen/ |
| The shop's own fault switch page | http://localhost:8181/feature/ |
| Prometheus | http://localhost:9190 |

Ports taken already? Set `REAL_APP_UI_PORT`, `REAL_APP_SHOP_PORT` or `REAL_APP_PROMETHEUS_PORT`
before `up`. Want to check the setup without starting anything? Run `./scripts/real_app.sh check`.

## Start the Shop and Ops Signals

`./scripts/real_app.sh up` starts both and prints the addresses when they answer. The first start
takes a few minutes. Behind the scenes it:

1. Downloads six of the shop's own files (its compose file and settings) from the OpenTelemetry
   Demo repository, at one pinned release, and checks each against a checksum. They go in
   `examples/real-app/upstream/`, which git ignores.
2. Starts the shop with 10 fake shoppers, and adds a Prometheus that the shop's OpenTelemetry
   Collector sends every metric to.
3. Starts Ops Signals and turns on a scheduled analysis named "Sample shop, every 5 minutes".

`./scripts/real_app.sh status` says what is running, which faults are on, and how many of the
shop's services are sending metrics.

## Test a Branch Before It Is Released

To test Ops Signals from the code you have checked out (a branch, or `main` before a release), run
`./scripts/real_app.sh up --from-source`. A plain `up` downloads the **published** Ops Signals, so
it never runs a change that isn't released yet, even on a branch that has it.

```bash
git pull
./scripts/real_app.sh up --from-source
```

It builds the Ops Signals backend from this repository (5 to 10 minutes the first time, faster
after) and starts it with the shop. The web UI stays the published one. After a `git pull`, run
`up --from-source` again to rebuild with the new code.

`up` and `status` say which Ops Signals runs: "built from this checkout, commit 3f4d1ff" or
"image latest". A plain `up` after a source build switches back to the published version and says
so, so keep using `up --from-source` while you test.

## Give It an Hour of Normal Traffic First

Leave the shop running for about an hour before you break something. Ops Signals finds a problem
by comparing the latest numbers with what is usual for that service, and a freshly started shop
has no "usual" yet.

Expect findings in that first hour even though nothing is broken. While the shop warms up, the
CPU and memory of most of its services climb, and Ops Signals reports those changes: "Container
CPU (share of the machine) has been climbing steadily". They are real but tiny, such as 0.07% to
0.2% of the machine. A break shows up as something different and much bigger: a share of failed
requests that jumps from 0% to half, or one service's CPU that goes from 0.1% to 30%.

## Break the Shop on Purpose

To break the shop on purpose, run `./scripts/real_app.sh break <fault>`, for example
`./scripts/real_app.sh break payments`. It turns on one of the shop's built-in faults;
`./scripts/real_app.sh faults` lists them:

| Fault | What happens in the shop | Service |
|---|---|---|
| `payments` | Half of all payments fail | payment |
| `payments-down` | Checkout can't reach the payment service | payment |
| `cpu` | The ad service burns CPU | ad |
| `memory` | The email service leaks memory | email |
| `cart` | Some cart requests fail (about 1 in 12: the switch fails one kind of cart call) | cart |
| `products` | One product always fails to load | product-catalog |
| `db-locks` | The product database locks up and gets slow | product-catalog |
| `slow-shipping` | International shipping quotes take 5 seconds longer | shipping |

Turn on one fault at a time, so each finding is easy to tie to its cause. Then open **Findings** in
Ops Signals after 5 to 15 minutes: the analysis runs every 5 minutes, and a change has to last a
few readings before it counts. `./scripts/real_app.sh fix` turns every fault off again, including
ones turned on in the shop's own switch page.

The script writes what it did and when to `examples/real-app/.state/actions.jsonl`, so you can
compare it with what Ops Signals found.

## Check It Works

Check it works in this order: the shop sends metrics, Ops Signals analyzes them, then it finds what
you break. Each step depends on the one before.

| Check | How | Good result |
|---|---|---|
| Everything started | `./scripts/real_app.sh status` | About 25 containers running, Ops Signals "up", and the version you meant to run |
| Metrics arrive | the same `status` | "Services sending metrics to Prometheus": 20 or more |
| The analysis runs | Ops Signals → **Autonomous Analysis Configure**, or `curl -s 'http://localhost:8180/api/autonomous/policy-runs?limit=3'` | "Sample shop, every 5 minutes" is listed, and a new run every 5 minutes says `completed` |
| It finds a break | `break payments`, wait 15 minutes, open **Findings** | A finding on **payment**: "Share of requests that failed rose sharply and stayed higher", showing "Turned on paymentFailure" |
| It names the cause | the same finding | The switch you turned is shown as the change behind it |
| It stays quiet | `fix`, wait 20 minutes | No finding about a change that started after the fix |

For each fault you try, note whether a finding appeared on the service in the
[faults table](#break-the-shop-on-purpose), how many minutes it took, and whether the wording was
clear. Compare with [what we saw](#what-ops-signals-found-when-we-tried-it).

What's normal and not a failure:

- **Findings in the first hour**, while the shop warms up (see above).
- **Many findings in total.** Each run saves every change it sees in its 6-hour window again, so
  "Findings In Window" grows by the dozen every 5 minutes. **Active Findings** counts each problem
  once, and **Group repeats** on the Findings page shows each problem as one card.
- **Old findings after `up`.** `up` keeps the history of earlier runs; only `down --wipe` clears it.

## When Something Goes Wrong

- **`up` says "dependency failed to start"**: a shop service failed its health check. Run
  `./scripts/real_app.sh status`, then `./scripts/real_app.sh logs <service>` for the one that isn't
  healthy, and run `up` again. Docker needs at least 4 GB of memory.
- **No findings at all after an hour**: check the [first three rows](#check-it-works). If "Services
  sending metrics" is 0, see `./scripts/real_app.sh logs otel-collector`.
- **A break is never found**: check you run the version you meant (`status`). Breaking from the
  shop's own switch page works too, but the finding then doesn't name the switch.
- **Ports already taken**: set `REAL_APP_UI_PORT`, `REAL_APP_SHOP_PORT` or
  `REAL_APP_PROMETHEUS_PORT` before `up`.

## What Ops Signals Found When We Tried It

We ran the shop on a laptop on 1 December 2026, broke it one fault at a time, and noted what the
scheduled analysis reported. Real traffic varies, so your times and wording can differ a little.

| What we did | What Ops Signals reported | After | Linked to the switch? |
|---|---|---|---|
| `break payments` | payment and checkout: "Share of requests that failed rose sharply and stayed higher" (about 60% of payments failed) | 7 minutes | Yes, on payment. Checkout had no change of its own, so it shows none. |
| `break cpu` | ad: "Container CPU (share of the machine) rose sharply and stayed higher" (0.1% to 30%) | 3 minutes | Yes |
| `load 80` (from 10 shoppers) | Nearly every service: "Requests answered rose sharply and stayed higher" | 4 minutes | No: nobody announced it, as in real life |
| `break cart` | cart: "Share of requests that failed rose sharply and stayed higher" (about 8% failed); frontend's failures showed first, after 1 minute | 12 minutes | Yes, on cart |
| `break products` | frontend: "Share of requests that failed rose sharply"; product-catalog: its share of failed requests rose | 4 minutes | Yes, on product-catalog |

After `fix`, with nothing broken for 20 minutes, Ops Signals reported no new change at all.

Not tried yet: `payments-down`, `memory`, `db-locks` and `slow-shipping`.

What it doesn't do well yet:

- **Saying a problem is over.** After `fix`, the finding keeps saying the value "rose and stayed
  higher" for a while, until enough normal readings have come in, and earlier breaks keep being
  reported on every run for up to 6 hours (the analysis looks back that far). Look at the chart on
  the finding to see the value come back down.
- **Quiet services.** With 10 shoppers, checkout and payment have a few minutes now and then with no
  orders at all. Their slow-request time has no value then, which can show as "We lost slow-request
  time data for 5 minutes". More shoppers (`load 30`) make this rarer.
- **Small changes in CPU and memory** are reported like big ones, as in the first hour above.

## How Ops Signals Knows What Changed

Every `break` and `fix` also tells Ops Signals that a change happened on that service, the way a CI
job or a feature flag service would (`POST /api/events`, type `feature_flag`). When Ops Signals
finds a change on that service around the same time, the finding shows the switch that was turned,
just as it would show a deploy. Remove the event (or break the shop from its own switch page at
`/feature/`) to see what a finding looks like when nobody announced the change.

## Change the Traffic

`./scripts/real_app.sh load 80` changes the number of fake shoppers (10 at start, up to 500). Use
big steps: a small change is lost in the shop's normal ups and downs. A traffic change is not a
deploy, so the script doesn't tell Ops Signals about it, just as nobody would in real life.

## Stop It and Start Again

`./scripts/real_app.sh down` stops everything and keeps its history, so the next `up` continues
with Ops Signals already knowing what is usual. `./scripts/real_app.sh down --wipe` also deletes
the history: Prometheus, the Ops Signals database and the script's log.

## How It Is Put Together

The shop runs from its own compose file, unchanged, with `examples/real-app/compose.yaml` on top.
That file adds Prometheus and Ops Signals, and publishes only the shop's front door instead of
every service. The shop's collector loads `examples/real-app/otelcol-config-extras.yml`, the place
the OpenTelemetry Demo sets aside for your own exporters, which sends every metric to Prometheus
over OTLP. Prometheus turns each metric's service into a `service_name` label, which the scheduled
analysis groups by. To move to a newer release of the shop, change the commit, checksums and
version in `scripts/real_app.sh` and `examples/real-app/real-app.env`.
