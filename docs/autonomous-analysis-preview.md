# Autonomous Analysis Metric Planning

Autonomous analysis now previews concrete Prometheus metric jobs from three inputs:

- monitoring intent: selected categories such as performance, capacity, availability, and custom
- analysis scope: environment, service, namespace, and the Prometheus label names that identify them
- execution policy: interval, analysis window, max metrics per run, and max parallel jobs

This page covers previewing a metric plan and how the plan is built. Running a policy once or on a
schedule is summarized below; how runs execute is in
[`autonomous-pipeline-architecture.md`](autonomous-pipeline-architecture.md).

## In Short

Metrics are discovered from Prometheus and classified by the rules in
`config/prometheus_metric_knowledge.yaml` and `config/autonomous_metric_taxonomy.yaml`, with
sampling that keeps one noisy service from crowding out the rest.

A policy runs once or on a recurring schedule, and a failing schedule is surfaced rather than going
quiet. Each run takes at most `max_metrics_per_run` metrics (default 500); the rest are excluded for
that run, not carried over, and shown as budget-limited. Jobs run one after another. Results,
coverage and history are on the **Overview** tab and in the Grafana plugin.

Each run stores the points it analyzed, once per series, for the chart on a finding. Points older
than 30 days are deleted (`OPS_SIGNALS_POINT_RETENTION_DAYS`; 0 keeps them all), except those behind
a finding that has a case. Findings themselves are kept.

## Intent Expansion

The UI category selection is expanded through `config/autonomous_metric_taxonomy.yaml`.

For example, selecting `performance` expands into concepts such as `latency`, `throughput`, `request_rate`, and `processing_duration`. The taxonomy describes operational intent; it does not select analyzers directly.

## Prometheus Knowledge

Metric classification uses `config/prometheus_metric_knowledge.yaml`.

The knowledge file provides:

- excluded metadata metrics such as `_info` and `_created`
- exact known metric mappings such as `cpu_usage`, `memory_usage`, `up`, and `request_latency_p95`
- regex pattern mappings such as latency, request counters, error rates, retries, Kafka lag, and Kubernetes metrics
- metric type hints and query strategies

Classification is layered:

1. custom explicit metrics
2. custom include patterns when the `custom` category is selected
3. exact known metric mappings
4. configured name patterns
5. exclusions, required labels, and selected-category filtering

### OpenTelemetry Metrics in Prometheus

Yes, the scheduled analysis understands OpenTelemetry metrics stored in Prometheus, through its
OTLP receiver or the Collector's Prometheus exporter. Set the analysis's **Service label** to
`service_name`, the label Prometheus gives an OTLP metric's `service.name`. Each service then gets
the same five signals a classic setup gets:

| Signal | Read from | How |
|---|---|---|
| Share of requests that failed | `traces_span_metrics_calls_total` (spanmetrics connector), else `http_server_request_duration_seconds_count` or `rpc_server_duration_milliseconds_count` | Failed requests ÷ all requests, failures picked by `status_code="STATUS_CODE_ERROR"`, a 5xx `http_response_status_code`, or a non-zero `rpc_grpc_status_code` |
| Slow-request time (p95) | `traces_span_metrics_duration_*_bucket`, `http_server_request_duration_seconds_bucket`, `rpc_server_duration_milliseconds_bucket` | 95th percentile of the buckets |
| Requests answered | `traces_span_metrics_duration_*_count`, or any request duration histogram's `_count` | Rate per second |
| CPU | `container_cpu_utilization_ratio` (docker_stats), `*_cpu_utilization_ratio`, `*cpu*_seconds_total` | As reported, or rate per second |
| Memory | `container_memory_usage_total_bytes`, `*memory*_usage*_bytes`, `*memory*_used*_bytes` | As reported |

Span metrics are read for server spans only (`span_kind="SPAN_KIND_SERVER"`): a service is
measured by the requests it answers, not the calls it makes. A service that only makes calls, such
as a load generator or a batch job, has no server spans, so those three jobs find no data for it
and are skipped with the reason "no data".

A duration histogram's three parts are read as three different things. `_bucket` is how long
requests take, `_count` is how many there are, and `_sum` is a running total that means nothing
alone, so it isn't analyzed. CPU counters split by mode (kernel, user, system) are parts of the
total and aren't analyzed either; nor are memory limits.

## Scope Resolution

`POST /api/autonomous/preview` discovers Prometheus metadata and resolves the selected scope into safe Prometheus label matchers.

Example scope:

```json
{
  "environment": "production",
  "services": ["payments"],
  "namespaces": ["commerce"],
  "service_label": "service",
  "namespace_label": "namespace",
  "environment_label": "env"
}
```

Resolved selector:

```promql
{env="production",service="payments",namespace="commerce"}
```

If all services or all namespaces are selected, that label matcher is omitted.

### Push-Down Scoping and Anti-Starvation Discovery

To prevent cluster-wide cardinality explosion and alphabetical metric starvation:

- **Push-Down Scoped Discovery**: When a policy is scoped to a specific service or namespace, the discovery engine pushes the selector directly down into Prometheus (`GET /api/v1/series?match[]={...}&limit=<metadata_limit + 1>`) in a single query. Discovery volume scales with the policy's own scope rather than cluster cardinality. If the scope has more series than `metadata_limit`, discovery uses the per-metric path below instead.
- **Bounded Series Lists**: Every series list is requested with `limit`, one row more than it keeps, so a metric with millions of series (a label with a value per user or request) can't make the answer huge. Without it, Mimir refuses answers over 100 MB and the backend needs about 11x the answer size in memory. When a list comes back cut off, the metrics it never reached are asked for one at a time (`limit=<quota>`), so every metric is still found, and the run's warnings name the metric that filled the list. A server that ignores `limit` sends the whole list, which is handled as before.
- **Fair Allocation & Dynamic Quota**: When running unscoped (cluster-wide), series discovery allocates budget across all discovered metric names using dynamic quota (`max(1, limit // len(metric_names))`) and round-robin allocation. Early-alphabet or high-cardinality metrics (e.g. `apiserver_*`) cannot monopolize the series cap and starve later metrics (e.g. `zebra_*`).
- **Per-Metric Budgeting**: Both scoped and unscoped discovery cap individual metrics up to `max_series_per_metric` and round-robin allocate series to preserve multi-dimensional representation without pod hash monopolization.
- **Deterministic Sampling**: Results are deterministically sorted by metric identity and labels prior to sampling to guarantee reproducible plan generation across identical cluster states.

#### Discovery Order, Step By Step

Given an unscoped policy and `metadata_limit` (the discovery cap, default 5,000), the raw series scan proceeds in this order:

1. **List metric names**: `GET /api/v1/label/__name__/values` returns every metric name, alphabetically sorted.
2. **Size a fair quota up front, before fetching anything**: `quota = min(max_series_per_metric, metadata_limit // <number of metric names>)`. Sizing the quota first is what stops one high-cardinality, alphabetically-early metric (e.g. `apiserver_request_duration_seconds`) from consuming the whole cap before a `z`-prefixed metric is ever queried.
3. **Fetch in chunks of 80 metric names** via `/api/v1/series?match[]=...&limit=<metadata_limit + 1>`, one request per chunk, chunks still walked in alphabetical order. If a chunk's list is cut off, each metric name the list didn't reach is fetched on its own with `limit=<quota>`.
4. **Cap each metric name to its quota, spread across services** as rows come back: one series of each service (by the policy's service label) before a second of any, in a deterministic order. A histogram has many series per service (one per bucket and endpoint), so taking the first rows in sort order would fill a quota of a few series with the first service and leave the others unanalyzed.
5. **Interleave round-robin, not metric-by-metric, for the final row order**: `metric1[0], metric2[0], metric3[0], ..., metric1[1], metric2[1], ...`. If the cap is ever reached mid-scan, it cuts the *last round* evenly across all metrics rather than dropping an entire alphabetical tail.

Because the quota is sized as `metadata_limit // <metric name count>` before any fetching starts, `quota x <metric name count>` rarely exceeds `metadata_limit`, so in practice every chunk gets processed and `starved_metrics` (metric names with **zero** rows) comes back empty. A metric can still be *partially* sampled - capped at its own quota - without appearing in `starved_metrics`; that list only tracks total exclusion, not per-metric truncation.

When a list was cut off, the total number of series isn't known, so `series_available` is `null`.

**Caveat:** `truncated` is computed as `starved_metrics non-empty OR series_discovered >= metadata_limit`. If Prometheus genuinely has exactly `metadata_limit` series and all of them fit with room to spare under each metric's quota, `truncated` still reports `true` even though nothing was actually dropped - the `>=` check can't distinguish "landed exactly on the ceiling" from "there was more we didn't see."

## Query Planning

Each selected metric is converted into a planned single-metric analysis job. The planner returns the PromQL, transformation, aggregation, category, concept, confidence, and the future `AnalysisRequest` payload.

Examples:

- Gauge CPU: `avg by (service) (cpu_usage{service="payments"})`
- Counter request rate: `sum by (service) (rate(http_requests_total{service="payments"}[5m]))`
- Histogram latency: `histogram_quantile(0.95, sum by (le, service) (rate(http_request_duration_seconds_bucket{service="payments"}[5m])))`
- Share of requests that failed, from a status label: `(sum by (service_name) (rate(traces_span_metrics_calls_total{service_name="payment",span_kind="SPAN_KIND_SERVER",status_code="STATUS_CODE_ERROR"}[5m])) or sum by (service_name) (rate(traces_span_metrics_calls_total{service_name="payment",span_kind="SPAN_KIND_SERVER"}[5m])) * 0) / clamp_min(sum by (service_name) (rate(traces_span_metrics_calls_total{service_name="payment",span_kind="SPAN_KIND_SERVER"}[5m])), 1e-12)`. With no failures the failed side has no series at all; `or ... * 0` makes that a 0 instead of no data. A quiet spell with no requests also reads as 0, not as lost data: a drop in traffic is the "Requests answered" job's to report.

A rule's `group_by: [service]` means the policy's service label (`service_name` for OpenTelemetry
data), and `namespace` its namespace label. A job found on a series with no service label reads only
series without one (`{service=""}`), not every service's series added together. A rule can also add
label matchers to every series it reads (`filter`) and pick out failed requests (`error_filter`,
with `transformation: error_ratio`); both must be plain label matchers like `name="value"`.

The planner deduplicates lower-ranked metrics that represent the same service, category, and primary concept, then applies the max-metrics budget. Custom metrics (an explicit list or an include pattern) all share the concept `custom`, so they are told apart by metric name: every custom metric gets its own job per service.

## Preview Response

The response contains:

- `scope_summary`: resolved services, namespaces, environment, label mapping, selector, `series_discovered`, `series_available`, `truncated`, `starved_metrics_count`, `starved_metrics`, `budget_limited_jobs`, `budget_excluded_metrics_count`, and `budget_excluded_metrics`
- `monitoring_summary`: selected categories and expanded concepts
- `metrics_discovered`, `metrics_classified`, `metrics_selected`, `planned_jobs`, and `budget_limited_jobs`
- discovery coverage & truncation metrics:
  - `series_discovered`: total series retained after fair sampling
  - `series_available`: total series available in Prometheus matching the scope
  - `truncated`: `true` if any metric was starved or the discovery cap was reached
  - `starved_metrics_count`: count of metric names that yielded 0 series due to cap truncation
  - `starved_metrics`: list of metric names that received 0 series
- execution budget coverage metrics:
  - `budget_limited_jobs`: count of selected jobs excluded by `max_metrics_per_run`
  - `budget_excluded_metrics_count`: count of distinct metric names excluded by execution budget
  - `budget_excluded_metrics`: list of distinct metric names excluded by execution budget
- per-metric rows with status, reason, PromQL, aggregation, confidence, and planned request details

Excluded rows remain visible so users can validate why a metric was skipped.

## Run Once

`POST /api/autonomous/run-once` rebuilds the preview plan, executes planned rows up to the selected budget, queries Prometheus for the requested analysis window, and sends each one-series result through the autonomous `MetricAnalysisExecutor`.

Run-once behavior:

- executes only rows marked `planned`
- requires each planned PromQL query to return exactly one logical series
- persists normal analysis runs, signals, findings, and behavior findings through shared storage
- stores each point of a series once: a run analyzes its whole window, but saves only the points
  newer than the series' last stored point. A series is one query on one connection, so a
  schedule that looks at the last 24h every 30 minutes adds about 30 minutes of points per run
  instead of another 24h copy. A finding's chart reads the series between the run's start and
  end time, so it still shows the whole window.
- deletes stored points older than `OPS_SIGNALS_POINT_RETENTION_DAYS` (default 30; 0 keeps them
  all), about once an hour. Findings stay, with their numbers and wording; the chart of an older
  finding then says its data was deleted. Points behind a finding that has a case are kept at any age. Keep the
  setting longer than your longest analysis window, or a run's earliest points go before its chart
  is read. The service list comes from stored points, so a service with no data in that time
  drops out of it.
- surfaces execution budget coverage (`budget_limited_jobs`, `budget_excluded_metrics_count`, `budget_excluded_metrics`) in the response root and `summary` object
- returns per-job status, sample count, signal count, finding count, behavior finding count, warnings, and errors
- counts the jobs that ran but had too little data to look for changes (`not_checked_jobs`, `summary.jobs_not_checked`, and `not_checked` on each job); see [Not checked](#why-does-a-run-say-not-checked)
- does not create a persistent autonomous policy or background schedule

### Execution Budget & Independent Run Model

Execution respects `max_metrics_per_run` (default 500, max 5,000). When classification selects more metrics than the configured budget:
- Top-ranked metrics up to `max_metrics_per_run` are executed.
- Excluded metrics are recorded with `exclusion_reason="budget_limit"` and surfaced in `budget_excluded_metrics`.
- **Every run is independent**: budget-excluded metrics are not deferred, queued, or carried over to future runs. To achieve broader coverage, operators must increase `max_metrics_per_run` or narrow scope using service and namespace filters.

#### The Discovery Cap and the Execution Budget Are Two Different Limits

`metadata_limit` (discovery, see [above](#discovery-order-step-by-step)) and `max_metrics_per_run` (execution budget) sound similar, and operators sometimes set them to the same number, but they cap two different, sequential populations:

| Stage | Cap | Population it limits |
| --- | --- | --- |
| Discovery | `metadata_limit` | Raw Prometheus **series** pulled off the wire |
| Classification | none (a filter, not a cap) | Discovered series narrowed to ones matching a known exact/pattern rule *and* an enabled monitoring category |
| Planning | `max_metrics_per_run` | Classified, deduplicated, ranked metrics that actually get queried and executed |

**Worked example**: Prometheus has 5,000 series and `metadata_limit = 5,000`. Discovery pulls up to all 5,000 rows, fairly distributed by the round-robin/quota process described above. Those rows then go through `MetricClassificationService`: only rows matching a rule in `config/prometheus_metric_knowledge.yaml` *and* belonging to an enabled monitoring category are `selected` - typically a small fraction of the 5,000, since most raw series (custom app metrics, `_bucket`/`_sum`/`_count` variants, unrecognized names) don't match a known pattern. The selected set is then deduplicated by `(environment, namespace, service, category, concept)` - with the metric name in place of the concept for custom metrics - keeping the highest-ranked row per group, and ranked by:

1. classification confidence (descending)
2. demo-lab priority (internal, for local preview data only)
3. referenced by a recording rule
4. referenced by an alert rule
5. referenced by a dashboard
6. lower series cardinality (tie-breaker)

Setting `max_metrics_per_run = 5,000` almost never actually binds in this scenario, because the selected-and-deduped set is usually far smaller than 5,000 - every selected metric gets planned, and `budget_limited_jobs` comes back `0`. The budget only becomes the real constraint when classification is broad enough (e.g. wide custom include patterns) that the selected set itself approaches the discovery cap - at that point the ranking order above, not discovery's round-robin order, decides which metrics get executed.

### Execution Concurrency (`max_parallel_jobs`)

`max_parallel_jobs` is an execution policy setting (default 20, max 200). Execution currently runs sequentially in a single transaction loop to preserve database transactional safety and deterministic order across SQLite and PostgreSQL storage. The `max_parallel_jobs` field is preserved in run configuration and reserved for future worker concurrency.

For local mock Prometheus data, prefer `All environments`, service `ruptures-lab`, category `Capacity`, and a `6h` analysis window. A `24h` window can include sparse sample gaps and may be rejected by the existing time-series validator.

## Scheduling

A policy can run once on demand or be saved as a recurring schedule (a `Run once` / `Scheduled`
toggle, plus a `Run every` interval) backed by an in-process scheduler. Each policy tracks
`schedule_minutes`, `next_run_at`, `last_run_status`, and `consecutive_failures`, so a failing
schedule surfaces instead of silently going quiet. A saved schedule is what makes analysis
continuous rather than one-off.

## Results Dashboard

The web UI's Autonomous Analysis Configure page renders results inline, in place, right after a
run completes - it doesn't just show a status banner and leave you to go find the results
elsewhere. The same `AutonomousRunResponse` returned by `run-once` drives a dashboard showing
discovery/selection counts, execution summary, top findings by importance, behavior distribution,
execution history, and recent cases, reusing the query keys the Overview page already invalidates
so both stay in sync.

### Why does a run say "Not checked"?

"Not checked" counts metrics that ran but had too little data to look for spikes or shifts: more
than 30% of their readings were missing, or fewer than 30 readings arrived in the window. These are
the same limits every change-detecting analyzer uses, so no findings for those metrics doesn't mean
they looked fine. The count is on the Execution Summary (the **Not checked** tile, inside
**Executed**) and on each run in Execution history ("33 not checked: too little data").

When every metric in a run is not checked, Prometheus itself usually wasn't collecting for part of
the window: it was down or restarting, or the machine it runs on was asleep. Check Prometheus's own
`up` metric for gaps at the same times. When only a few metrics are not checked, look at those
targets: they may be timing out, or the window may be too short for their collection interval.
Runs saved before this count existed don't show it.

A job whose query returns nothing at all in the window is **skipped** with the reason "no data",
not counted as failed: a service with no traffic of that kind, such as a load generator that
answers no requests of its own, has nothing to analyze. A reading with no value (a latency
percentile over minutes with no requests) counts as a missing reading, not as an error.

## Non-Goals

This implementation intentionally does not:

- change interactive analysis behavior
- change analyzer routing or analyzer execution
- create scheduler state
- generate raw labelset jobs for every time series
- expose arbitrary PromQL editing in the UI

Scheduler execution can consume the returned `planned_request` objects later without changing the metric planning contract.
