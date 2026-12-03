"""Scheduled analysis of OpenTelemetry metrics stored in Prometheus (its OTLP receiver, or the
Collector's Prometheus exporter): span metrics, HTTP/gRPC server histograms, and CPU and memory
under OTel names. They name the service label service_name, mark failures with a label instead of
a metric name, and split each histogram into _bucket, _count and _sum, which mean different things.
"""

from __future__ import annotations

import pytest

from backend.app.autonomous.schemas import AnalysisScope, CustomMetricConstraints, DiscoveredMetric, ExecutionPolicy, MonitoringCategory
from backend.app.autonomous.services import MetricClassificationService, MetricDiscoveryService, MetricPlanBuilder, parse_label_matchers
from backend.app.services.prometheus_service import PrometheusQueryService

OTEL_SCOPE = AnalysisScope(service_label="service_name")
ALL_CATEGORIES = [MonitoringCategory.performance, MonitoringCategory.capacity, MonitoringCategory.availability]


class _Provider:
    def __init__(self, metrics: list[DiscoveredMetric]):
        self.metrics = metrics

    def discover_metric_metadata(self, **kwargs):
        return list(self.metrics)

    def label_values(self, label: str, **kwargs):
        return sorted({metric.labels[label] for metric in self.metrics if label in metric.labels})


def otel(name: str, service: str | None = "payment", **labels: str) -> DiscoveredMetric:
    metric_labels = {"__name__": name, **({"service_name": service} if service else {}), **labels}
    return DiscoveredMetric(metric_name=name, labels=metric_labels, service=service, source="prometheus")


def classic(name: str, service: str = "checkout", **labels: str) -> DiscoveredMetric:
    return DiscoveredMetric(metric_name=name, labels={"__name__": name, "service": service, **labels}, service=service, source="prometheus")


def plan(metrics: list[DiscoveredMetric], scope: AnalysisScope = OTEL_SCOPE):
    resolved, discovered = MetricDiscoveryService(_Provider(metrics)).discover(scope)
    return MetricPlanBuilder().build(
        resolved_scope=resolved,
        discovered_metrics=discovered,
        selected_categories=ALL_CATEGORIES,
        execution=ExecutionPolicy(max_metrics_per_run=500),
        custom_constraints=CustomMetricConstraints(),
        classifier=MetricClassificationService(),
    )


def planned(result) -> dict[str, object]:
    return {item.metric_name: item for item in result.items if item.planned}


def test_span_calls_become_the_share_of_answered_requests_that_failed():
    item = planned(plan([otel("traces_span_metrics_calls_total", span_kind="SPAN_KIND_SERVER", status_code="STATUS_CODE_OK")]))["traces_span_metrics_calls_total"]

    assert item.concept.value == "error_rate"
    assert item.transformation == "error_ratio"
    assert item.promql == (
        '(sum by (service_name) (rate(traces_span_metrics_calls_total{service_name="payment",span_kind="SPAN_KIND_SERVER",status_code="STATUS_CODE_ERROR"}[5m]))'
        ' or sum by (service_name) (rate(traces_span_metrics_calls_total{service_name="payment",span_kind="SPAN_KIND_SERVER"}[5m])) * 0)'
        ' / clamp_min(sum by (service_name) (rate(traces_span_metrics_calls_total{service_name="payment",span_kind="SPAN_KIND_SERVER"}[5m])), 1e-12)'
    )


def test_span_duration_buckets_are_latency_and_the_count_is_traffic():
    result = planned(plan([
        otel("traces_span_metrics_duration_milliseconds_bucket", le="100"),
        otel("traces_span_metrics_duration_milliseconds_count"),
        otel("traces_span_metrics_duration_milliseconds_sum"),
    ]))

    latency = result["traces_span_metrics_duration_milliseconds_bucket"]
    traffic = result["traces_span_metrics_duration_milliseconds_count"]
    assert latency.concept.value == "latency"
    assert latency.promql.startswith("histogram_quantile(0.95, sum by (le, service_name) (rate(traces_span_metrics_duration_milliseconds_bucket{")
    assert 'service_name="payment"' in latency.promql and 'span_kind="SPAN_KIND_SERVER"' in latency.promql
    assert traffic.concept.value == "request_rate"
    assert traffic.transformation == "rate"
    # The running total of milliseconds means nothing on its own.
    assert "traces_span_metrics_duration_milliseconds_sum" not in result


@pytest.mark.parametrize(
    ("count_metric", "labels", "error_matcher"),
    [
        ("http_server_request_duration_seconds_count", {"http_response_status_code": "200"}, 'http_response_status_code=~"5.."'),
        ("rpc_server_duration_milliseconds_count", {"rpc_system": "grpc", "rpc_grpc_status_code": "0"}, 'rpc_grpc_status_code!="0"'),
    ],
)
def test_sdk_server_request_counts_become_error_ratios(count_metric, labels, error_matcher):
    item = planned(plan([otel(count_metric, **labels)]))[count_metric]

    assert item.transformation == "error_ratio"
    assert error_matcher in item.promql


def test_classic_histogram_bucket_wins_latency_over_its_count_and_sum():
    # The broad ".*request.*duration.*" rule used to read all three as latency and keep the one with
    # the fewest series: usually the running _count, averaged as if it were a time.
    result = plan([
        classic("http_request_duration_seconds_bucket", le="0.5"),
        classic("http_request_duration_seconds_count"),
        classic("http_request_duration_seconds_sum"),
    ], AnalysisScope())
    latency = [item for item in result.items if item.planned and item.concept.value == "latency"]

    assert [item.metric_name for item in latency] == ["http_request_duration_seconds_bucket"]
    assert 'service="checkout"' in latency[0].promql, "the buckets of one service, not of every service added up"


def test_queries_group_by_the_label_the_scope_names_the_service_with():
    item = planned(plan([otel("container_memory_usage_total_bytes")]))["container_memory_usage_total_bytes"]

    assert item.promql == 'avg by (service_name) (container_memory_usage_total_bytes{service_name="payment"})'
    assert item.aggregation == "avg_by_service_name"


def test_classic_service_label_queries_are_unchanged():
    item = planned(plan([classic("container_memory_working_set_bytes")], AnalysisScope()))["container_memory_working_set_bytes"]

    assert item.promql == 'avg by (service) (container_memory_working_set_bytes{service="checkout"})'


def test_otel_cpu_and_memory_names_are_recognised_but_their_parts_are_not():
    result = plan([
        otel("container_cpu_utilization_ratio", "ad"),
        otel("container_cpu_usage_kernelmode_nanoseconds_total", "ad"),
        otel("container_memory_usage_total_bytes", "email"),
        otel("container_memory_usage_limit_bytes", "email"),
    ])
    by_name = {item.metric_name: item for item in result.items}

    assert by_name["container_cpu_utilization_ratio"].planned
    assert by_name["container_cpu_utilization_ratio"].transformation == "raw"
    assert by_name["container_memory_usage_total_bytes"].planned
    assert by_name["container_cpu_usage_kernelmode_nanoseconds_total"].exclusion_reason == "no_matching_rule"
    assert by_name["container_memory_usage_limit_bytes"].exclusion_reason == "no_matching_rule"


def test_a_job_without_a_service_reads_only_series_without_one():
    # process_memory_usage_bytes is reported per service and once for the host. The host's job must
    # not add every service's memory into its own line.
    item = planned(plan([otel("process_memory_usage_bytes", service=None)]))["process_memory_usage_bytes"]

    assert item.promql == 'avg by (service_name) (process_memory_usage_bytes{service_name=""})'


def test_rule_filters_must_be_plain_label_matchers():
    assert parse_label_matchers('a="x", b !~ "y.*"') == ['a="x"', 'b!~"y.*"']
    assert parse_label_matchers(None) == []
    for unsafe in ['a="x"} or vector(1) or {b="y"', "a=x", 'a="x" b="y"', 'sum(a)']:
        with pytest.raises(ValueError):
            parse_label_matchers(unsafe)


def test_discovery_samples_spread_across_services():
    # 30 bucket series for one service sorted first must not fill the samples before the others.
    rows = [{"__name__": "latency_bucket", "service_name": "a-first", "le": str(index)} for index in range(30)]
    rows += [{"__name__": "latency_bucket", "service_name": name, "le": "1"} for name in ("checkout", "payment")]

    sampled = PrometheusQueryService._sample_distinct_series(rows, max_per_metric=3, limit=100, service_label="service_name")

    assert sorted(row["service_name"] for row in sampled) == ["a-first", "checkout", "payment"]


def test_discovery_sampling_stays_deterministic():
    rows = [{"__name__": "m", "service": name, "pod": pod} for name in ("b", "a") for pod in ("2", "1")]

    first = PrometheusQueryService._sample_distinct_series(rows, max_per_metric=3, limit=10)
    second = PrometheusQueryService._sample_distinct_series(list(reversed(rows)), max_per_metric=3, limit=10)

    assert first == second
    assert [(row["service"], row["pod"]) for row in first] == [("a", "1"), ("b", "1"), ("a", "2")]
