from __future__ import annotations

import base64
import json
import ssl
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException as HttpClientError
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

import pandas as pd
from fastapi import HTTPException
from fastapi import Request as HttpRequest

from backend.app.autonomous.schemas import DiscoveredMetric, MetricDiscoveryResult
from backend.app.config import PrometheusConnectionConfig, get_prometheus_connections
from backend.app.models.prometheus import PrometheusPreviewOut, PrometheusSeriesOut, PrometheusSeriesSample
from intelligence.normalize.normalizer import CORE_COLUMNS

# Endpoints the Prometheus HTTP API (and Thanos, Mimir, VictoriaMetrics) also accept as a POST form body.
_POST_CAPABLE_PATHS = {"/api/v1/query", "/api/v1/query_range", "/api/v1/series", "/api/v1/labels"}
# Proxies and gateways in front of large backends can reject long request lines with 414.
_MAX_GET_URL_LENGTH = 2048
_MAX_ERROR_MESSAGE_CHARS = 500
# buildinfo is optional on some Prometheus-compatible backends and gateways; these statuses mean
# "endpoint not served", not "connection broken".
_BUILDINFO_UNSUPPORTED_STATUSES = {400, 404, 405, 501}
# Series lists are requested with `limit` so a metric with millions of series can't make the answer
# huge (Mimir refuses answers over 100 MB; the backend needs ~11x the answer size in memory). Each
# request asks for one row more than it keeps, so exactly that many rows means the list was cut off;
# metrics it left out are then listed one at a time. A server that ignores `limit` sends the whole
# list, which is handled as before.
_LIMIT_WARNING = "results truncated due to limit"


@dataclass(frozen=True)
class PrometheusConnectionProfile:
    id: str
    name: str
    base_url: str | None
    configured: bool


def configured_connection(config: PrometheusConnectionConfig) -> PrometheusConnectionProfile:
    return PrometheusConnectionProfile(
        id=config.id,
        name=config.name,
        base_url=display_url(config.base_url) if config.base_url else None,
        configured=bool(config.base_url),
    )


def display_url(url: str) -> str:
    """The URL without any user:password@ part, safe to show."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=parts.hostname + (f":{parts.port}" if parts.port else ""))) if parts.hostname else url


def resolve_prometheus_connection(connection_id: str | None) -> PrometheusConnectionConfig:
    connection = get_prometheus_connections().get(connection_id)
    if connection is None:
        raise HTTPException(status_code=404, detail=f"Prometheus connection {connection_id!r} not found")
    return connection


async def get_prometheus_connection(request: HttpRequest) -> PrometheusConnectionConfig:
    """FastAPI dependency: the connection a request names with `connection_id` - in the query
    string, or in the JSON body of a POST. No id means the default connection; an unknown id is a 404."""
    connection_id = request.query_params.get("connection_id")
    if connection_id is None and request.method in {"POST", "PUT", "PATCH"}:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("connection_id"), str):
            connection_id = body["connection_id"]
    return resolve_prometheus_connection(connection_id)


def parse_step_seconds(value: str, config: PrometheusConnectionConfig) -> int:
    raw = value.strip().lower()
    if not raw:
        raise HTTPException(status_code=400, detail="step is required")
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if raw[-1] in units:
        number = raw[:-1]
        multiplier = units[raw[-1]]
    else:
        number = raw
        multiplier = 1
    try:
        seconds = int(float(number) * multiplier)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="step must be a duration like 30s, 5m, 1h, or seconds") from exc
    if seconds < config.min_step_seconds:
        raise HTTPException(status_code=400, detail=f"step must be at least {config.min_step_seconds} seconds")
    if seconds > config.max_step_seconds:
        raise HTTPException(status_code=400, detail=f"step must be at most {config.max_step_seconds} seconds")
    return seconds


def validate_range(start: datetime, end: datetime, step_seconds: int, config: PrometheusConnectionConfig) -> None:
    start_utc = _to_utc(start)
    end_utc = _to_utc(end)
    if start_utc >= end_utc:
        raise HTTPException(status_code=400, detail="start must be before end")
    window_seconds = (end_utc - start_utc).total_seconds()
    if window_seconds > config.max_window_days * 86400:
        raise HTTPException(status_code=400, detail=f"time window exceeds {config.max_window_days} days")
    expected_points = int(window_seconds / step_seconds) + 1
    if expected_points > config.max_samples_per_series:
        raise HTTPException(status_code=400, detail="requested range and step exceed max samples per series")


@dataclass(frozen=True)
class ConnectionProbe:
    """One connection test: what was asked (path) and how it ended. status_code is the HTTP status of
    a failed request (503 when the host can't be reached, 504 on a timeout), None otherwise."""

    available: bool
    version: str | None
    latency_ms: int | None
    message: str
    path: str | None = None
    status_code: int | None = None


class PrometheusQueryService:
    def __init__(self, config: PrometheusConnectionConfig):
        self.config = config

    def test_connection(self) -> tuple[bool, str | None, int | None, str]:
        probe = self.probe()
        return probe.available, probe.version, probe.latency_ms, probe.message

    def probe(self) -> ConnectionProbe:
        if not self.config.base_url:
            return ConnectionProbe(False, None, None, "Prometheus is not configured")
        started = time.perf_counter()

        def elapsed() -> int:
            return int((time.perf_counter() - started) * 1000)

        path = "/api/v1/status/buildinfo"
        try:
            payload = self._get_json(path, {})
            version = str(payload.get("data", {}).get("version")) if isinstance(payload.get("data"), dict) else None
            return ConnectionProbe(True, version, elapsed(), "Connection successful", path)
        except HTTPException as exc:
            if exc.status_code not in _BUILDINFO_UNSUPPORTED_STATUSES:
                return ConnectionProbe(False, None, elapsed(), str(exc.detail), path, exc.status_code)
        path = "/api/v1/query?query=vector(1)"
        try:
            payload = self._get_json("/api/v1/query", {"query": "vector(1)"})
        except HTTPException as exc:
            return ConnectionProbe(False, None, elapsed(), str(exc.detail), path, exc.status_code)
        if payload.get("status") != "success":
            return ConnectionProbe(False, None, elapsed(), str(payload.get("error") or "Prometheus query API check failed"), path)
        return ConnectionProbe(True, None, elapsed(), "Connection successful (server version unavailable)", path)

    def label_values(
        self,
        label: str,
        matchers: list[str] | None = None,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        warnings: list[str] | None = None,
    ) -> list[str]:
        if not self.config.base_url:
            raise HTTPException(status_code=400, detail="Prometheus is not configured. Add OPS_SIGNALS_PROMETHEUS_URL and restart the backend.")
        normalized = label.strip()
        if not normalized:
            raise HTTPException(status_code=400, detail="label is required")
        params: list[tuple[str, object]] = [("match[]", m) for m in matchers or [] if m and m != "{}"]
        params.extend(_time_range_params(start, end))
        payload = self._get_json(f"/api/v1/label/{quote(normalized, safe='')}/values", params)
        if payload.get("status") != "success":
            raise HTTPException(status_code=502, detail=str(payload.get("error") or "Prometheus label lookup failed"))
        if warnings is not None:
            warnings.extend(_response_warnings(payload))
        values = payload.get("data")
        if not isinstance(values, list):
            raise HTTPException(status_code=502, detail="Prometheus label response is malformed")
        return sorted(str(value) for value in values if value is not None)

    @staticmethod
    def _series_sort_key(r: dict[str, str]) -> tuple:
        return (
            str(r.get("__name__", "")),
            str(r.get("service", "")),
            str(r.get("namespace", "")),
            str(r.get("env") or r.get("environment") or ""),
            sorted(r.items()),
        )

    @staticmethod
    def _round_robin_interleave(
        series_by_metric: dict[str, list[dict[str, str]]],
        limit: int,
    ) -> list[dict[str, str]]:
        rows: list[dict[str, str]] = []
        names = sorted(series_by_metric.keys())
        idx = 0
        while len(rows) < limit:
            progress = False
            for name in names:
                metric_series = series_by_metric[name]
                if idx < len(metric_series):
                    rows.append(metric_series[idx])
                    progress = True
                    if len(rows) >= limit:
                        break
            if not progress:
                break
            idx += 1
        return rows

    @staticmethod
    def _build_metric_matchers(metric_names: list[str], scope_selector: str = "") -> list[str]:
        if not scope_selector or scope_selector == "{}":
            return [f'{{__name__="{name}"}}' for name in metric_names]
        selector = scope_selector.strip()
        inner = selector[1:-1].strip() if selector.startswith("{") and selector.endswith("}") else selector
        if inner:
            return [f'{{{inner},__name__="{name}"}}' for name in metric_names]
        return [f'{{__name__="{name}"}}' for name in metric_names]

    def direct_scoped_series(
        self,
        scope_selector: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        warnings: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, str]]:
        if not scope_selector or scope_selector == "{}":
            return []
        params = [("match[]", scope_selector), *_time_range_params(start, end), *_limit_param(limit)]
        payload = self._get_json("/api/v1/series", params)
        if warnings is not None:
            warnings.extend(_response_warnings(payload))
        data = payload.get("data")
        rows: list[dict[str, str]] = []
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    rows.append({str(key): str(value) for key, value in item.items()})
        rows.sort(key=self._series_sort_key)
        return rows

    def discover_metric_metadata(
        self,
        *,
        service_label: str = "service",
        namespace_label: str = "namespace",
        environment_label: str = "env",
        limit: int = 5000,
        scope_selector: str = "",
        max_series_per_metric: int = 10,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> MetricDiscoveryResult:
        if not self.config.base_url:
            raise HTTPException(status_code=400, detail="Prometheus is not configured. Add OPS_SIGNALS_PROMETHEUS_URL and restart the backend.")

        effective_limit = max(1, min(limit, 50000))
        warnings: list[str] = []

        # 1. Fast Path for Scoped Policies (Single-Call Pushdown). A scope with more series than
        # effective_limit is listed by the per-metric path below instead, so every metric is found.
        if scope_selector and scope_selector != "{}":
            try:
                direct_rows = self.direct_scoped_series(scope_selector, start=start, end=end, warnings=warnings, limit=effective_limit + 1)
            except HTTPException as exc:
                warnings.append(f"Listing this scope's series in one request failed ({exc.detail}); Ops Signals listed them metric by metric instead.")
                direct_rows = None
            if direct_rows is not None and _cut_off(direct_rows, effective_limit + 1):
                direct_rows = None

            if direct_rows is not None:
                if not direct_rows:
                    return MetricDiscoveryResult(
                        metrics=[],
                        series_available=0,
                        series_discovered=0,
                        truncated=False,
                        starved_metrics=[],
                        warnings=_unique(warnings),
                    )
                metric_names = sorted({row.get("__name__") for row in direct_rows if row.get("__name__")})
                metadata_by_name = self.metric_metadata(metric_names)
                filtered_rows = self._sample_distinct_series(direct_rows, max_per_metric=max_series_per_metric, limit=effective_limit, service_label=service_label)
                discovered = self._rows_to_discovered_metrics(
                    filtered_rows,
                    metadata_by_name=metadata_by_name,
                    service_label=service_label,
                    namespace_label=namespace_label,
                    environment_label=environment_label,
                )
                sampled_names = {row.get("__name__") for row in filtered_rows if row.get("__name__")}
                starved_metrics = [name for name in metric_names if name not in sampled_names]
                series_available = len(direct_rows)
                truncated = series_available > len(filtered_rows) or len(starved_metrics) > 0
                return MetricDiscoveryResult(
                    metrics=discovered,
                    series_available=series_available,
                    series_discovered=len(filtered_rows),
                    truncated=truncated,
                    starved_metrics=starved_metrics,
                    warnings=_unique(warnings),
                )

        # 2. Breadth-First Dynamic Quota for Unscoped Policies (Cluster-Wide)
        matchers = [scope_selector] if scope_selector and scope_selector != "{}" else None
        metric_names = self.label_values("__name__", matchers=matchers, start=start, end=end, warnings=warnings)
        if not metric_names:
            return MetricDiscoveryResult(
                metrics=[],
                series_available=0,
                series_discovered=0,
                truncated=False,
                starved_metrics=[],
                warnings=_unique(warnings),
            )

        metadata_by_name = self.metric_metadata(metric_names)
        series_rows, starved_metrics, total_available = self.series_metadata(
            metric_names,
            limit=effective_limit,
            scope_selector=scope_selector,
            max_series_per_metric=max_series_per_metric,
            start=start,
            end=end,
            warnings=warnings,
            service_label=service_label,
        )

        if not series_rows:
            fallback_metrics = [
                DiscoveredMetric(
                    metric_name=name,
                    labels={"__name__": name},
                    metric_type=metadata_by_name.get(name),
                    source="prometheus",
                    cardinality_estimate=1,
                )
                for name in metric_names
            ]
            return MetricDiscoveryResult(
                metrics=fallback_metrics,
                series_available=0,
                series_discovered=len(fallback_metrics),
                truncated=False,
                starved_metrics=[],
                warnings=_unique(warnings),
            )

        discovered = self._rows_to_discovered_metrics(
            series_rows,
            metadata_by_name=metadata_by_name,
            service_label=service_label,
            namespace_label=namespace_label,
            environment_label=environment_label,
        )
        truncated = len(starved_metrics) > 0 or len(series_rows) >= effective_limit
        return MetricDiscoveryResult(
            metrics=discovered,
            series_available=total_available,
            series_discovered=len(series_rows),
            truncated=truncated,
            starved_metrics=starved_metrics,
            warnings=_unique(warnings),
        )

    @classmethod
    def _spread_by_service(cls, rows: list[dict[str, str]], quota: int, service_label: str) -> list[dict[str, str]]:
        """Up to `quota` of one metric's series, one per service before a second of any. A metric
        with many series per service (a histogram's buckets) would otherwise fill its few samples
        with the first service in sort order, and the other services would never be analyzed."""
        groups: dict[str, list[dict[str, str]]] = defaultdict(list)
        for row in sorted(rows, key=cls._series_sort_key):
            groups[str(row.get(service_label, ""))].append(row)
        ordered = [groups[key] for key in sorted(groups)]
        picked: list[dict[str, str]] = []
        depth = 0
        while len(picked) < quota:
            took = False
            for group in ordered:
                if depth < len(group):
                    picked.append(group[depth])
                    took = True
                    if len(picked) >= quota:
                        break
            if not took:
                break
            depth += 1
        return picked

    @classmethod
    def _sample_distinct_series(
        cls,
        rows: list[dict[str, str]],
        max_per_metric: int = 10,
        limit: int = 5000,
        service_label: str = "service",
    ) -> list[dict[str, str]]:
        by_name: dict[str, list[dict[str, str]]] = defaultdict(list)
        for row in rows:
            if row.get("__name__"):
                by_name[str(row["__name__"])].append(row)
        by_metric = {name: cls._spread_by_service(items, max_per_metric, service_label) for name, items in by_name.items()}
        return cls._round_robin_interleave(by_metric, limit=limit)

    @staticmethod
    def _rows_to_discovered_metrics(
        rows: list[dict[str, str]],
        *,
        metadata_by_name: dict[str, str | None],
        service_label: str,
        namespace_label: str,
        environment_label: str,
    ) -> list[DiscoveredMetric]:
        discovered: list[DiscoveredMetric] = []
        for labels in rows:
            metric_name = labels.get("__name__")
            if not metric_name:
                continue
            service = labels.get(service_label)
            namespace = labels.get(namespace_label)
            environment = labels.get(environment_label) or labels.get("environment")
            discovered.append(
                DiscoveredMetric(
                    metric_name=metric_name,
                    labels=labels,
                    service=service,
                    namespace=namespace,
                    environment=environment,
                    services=[service] if service else [],
                    namespaces=[namespace] if namespace else [],
                    environments=[environment] if environment else [],
                    metric_type=metadata_by_name.get(metric_name),
                    source="prometheus",
                    estimated_series_count=1,
                    cardinality_estimate=1,
                )
            )
        return discovered

    def metric_metadata(self, metric_names: list[str]) -> dict[str, str | None]:
        metadata: dict[str, str | None] = {}
        try:
            payload = self._get_json("/api/v1/metadata", {})
        except HTTPException:
            return metadata
        data = payload.get("data")
        if not isinstance(data, dict):
            return metadata
        wanted = set(metric_names)
        for metric_name, entries in data.items():
            if metric_name not in wanted or not isinstance(entries, list) or not entries:
                continue
            first = entries[0]
            metadata[str(metric_name)] = str(first.get("type")) if isinstance(first, dict) and first.get("type") else None
        return metadata

    def series_metadata(
        self,
        metric_names: list[str],
        limit: int = 5000,
        scope_selector: str = "",
        max_series_per_metric: int = 10,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        warnings: list[str] | None = None,
        service_label: str = "service",
    ) -> tuple[list[dict[str, str]], list[str], int | None]:
        """Up to `quota` series per metric, spread across services. The third value is how many
        series exist, or None when a list was cut off by `limit` and the total isn't known."""
        if not metric_names:
            return [], [], 0
        chunk_size = 80
        quota = max(1, min(max_series_per_metric, max(1, limit // max(1, len(metric_names)))))
        series_by_metric: dict[str, list[dict[str, str]]] = defaultdict(list)
        total_available: int | None = 0
        crowded: dict[str, int] = {}

        def keep(items: list[object]) -> None:
            by_name: dict[str, list[dict[str, str]]] = defaultdict(list)
            for item in items:
                if isinstance(item, dict) and item.get("__name__"):
                    by_name[str(item["__name__"])].append({str(key): str(value) for key, value in item.items()})
            for name, rows in by_name.items():
                room = quota - len(series_by_metric[name])
                if room > 0:
                    series_by_metric[name].extend(self._spread_by_service(rows, room, service_label))

        for offset in range(0, len(metric_names), chunk_size):
            chunk = metric_names[offset : offset + chunk_size]
            data = self._series_list(self._build_metric_matchers(chunk, scope_selector=scope_selector), start, end, limit + 1, warnings)
            if _cut_off(data, limit + 1):
                # Cut off: one or a few metrics filled the list. Name them, and list the metrics the
                # list never reached one at a time.
                total_available = None
                counts: dict[str, int] = defaultdict(int)
                for item in data:
                    if isinstance(item, dict) and item.get("__name__"):
                        counts[str(item["__name__"])] += 1
                for name, count in counts.items():
                    if count * 2 > limit:
                        crowded[name] = max(crowded.get(name, 0), count)
                keep(data)
                for name in chunk:
                    if name not in counts:
                        keep(self._series_list(self._build_metric_matchers([name], scope_selector=scope_selector), start, end, quota, warnings))
            else:
                if total_available is not None:
                    total_available += len(data)
                keep(data)

            current_total = sum(len(items) for items in series_by_metric.values())
            if current_total >= limit:
                break

        if crowded and warnings is not None:
            listed = ", ".join(f"{name} (at least {count:,} series)" for name, count in sorted(crowded.items()))
            warnings.append(
                f"Very many series: {listed}. This is usually a label with a value per user, request or pod. "
                "Every metric was still found, but dropping that label (relabeling) makes these metrics cheaper to store and query."
            )
        rows = self._round_robin_interleave(series_by_metric, limit=limit)
        discovered_names = {row.get("__name__") for row in rows if row.get("__name__")}
        starved_metrics = [name for name in metric_names if name not in discovered_names]
        return rows, starved_metrics, total_available

    def _series_list(
        self, matchers: list[str], start: datetime | None, end: datetime | None, limit: int, warnings: list[str] | None
    ) -> list[object]:
        params = [*(("match[]", matcher) for matcher in matchers), *_time_range_params(start, end), *_limit_param(limit)]
        payload = self._get_json("/api/v1/series", params)
        if warnings is not None:
            warnings.extend(_response_warnings(payload))
        data = payload.get("data")
        return data if isinstance(data, list) else []

    def preview(self, query: str, start: datetime, end: datetime, step: str) -> PrometheusPreviewOut:
        if not self.config.base_url:
            raise HTTPException(status_code=400, detail="Prometheus is not configured. Add OPS_SIGNALS_PROMETHEUS_URL and restart the backend.")
        step_seconds = parse_step_seconds(step, self.config)
        validate_range(start, end, step_seconds, self.config)

        payload = self._get_json(
            "/api/v1/query_range",
            {
                "query": query.strip(),
                "start": _to_utc(start).timestamp(),
                "end": _to_utc(end).timestamp(),
                "step": step_seconds,
            },
        )
        if payload.get("status") != "success":
            raise HTTPException(status_code=502, detail=str(payload.get("error") or "Prometheus query failed"))
        data = payload.get("data")
        if not isinstance(data, dict) or data.get("resultType") != "matrix":
            raise HTTPException(status_code=400, detail="Prometheus response must be a matrix range-vector result")
        result = data.get("result")
        if not isinstance(result, list):
            raise HTTPException(status_code=502, detail="Prometheus response is malformed")
        parsed = self._parse_matrix(query, start, end, step, step_seconds, result)
        parsed.warnings = [*_response_warnings(payload), *parsed.warnings]
        return parsed

    def _parse_matrix(
        self,
        query: str,
        start: datetime,
        end: datetime,
        step: str,
        step_seconds: int,
        result: list[object],
    ) -> PrometheusPreviewOut:
        warnings: list[str] = []
        result, dropped_replicas = _dedupe_replicas(result, self.config.replica_labels)
        if dropped_replicas:
            warnings.append(
                f"Kept one copy of each HA replica pair: {dropped_replicas} duplicate series that differed only by "
                f"{', '.join(self.config.replica_labels)} were dropped."
            )
        if len(result) > self.config.max_series:
            raise HTTPException(status_code=400, detail=f"query returned {len(result)} series, which exceeds max_series {self.config.max_series}")

        series_items: list[PrometheusSeriesOut] = []
        total_samples = 0
        for item in result:
            if not isinstance(item, dict):
                raise HTTPException(status_code=502, detail="Prometheus response is malformed")
            metric = item.get("metric") or {}
            values = item.get("values") or []
            if not isinstance(metric, dict) or not isinstance(values, list):
                raise HTTPException(status_code=502, detail="Prometheus response is malformed")
            if len(values) > self.config.max_samples_per_series:
                raise HTTPException(status_code=400, detail="series exceeds max samples per series")
            samples: list[PrometheusSeriesSample] = []
            for value in values:
                if not isinstance(value, list) or len(value) != 2:
                    raise HTTPException(status_code=502, detail="Prometheus sample is malformed")
                try:
                    timestamp = datetime.fromtimestamp(float(value[0]), tz=timezone.utc)
                    sample_value = float(value[1])
                except (TypeError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail="Prometheus returned a non-numeric sample value") from exc
                samples.append(PrometheusSeriesSample(timestamp=timestamp, value=sample_value))
            total_samples += len(samples)
            if total_samples > self.config.max_total_samples:
                raise HTTPException(status_code=400, detail=f"query exceeds max total samples {self.config.max_total_samples}")
            labels = {str(key): str(label_value) for key, label_value in metric.items()}
            series_items.append(PrometheusSeriesOut(labels=labels, samples=samples))

        if not series_items or total_samples == 0:
            warnings.append("The query succeeded, but Prometheus returned no samples for the selected time range.")

        return PrometheusPreviewOut(
            query=query,
            start=_to_utc(start),
            end=_to_utc(end),
            step=step,
            step_seconds=step_seconds,
            series_count=len(series_items),
            sample_count=total_samples,
            series=series_items,
            warnings=warnings,
        )

    def series_counts_by_job(self) -> dict[str, dict[str, int]]:
        """Active series per metric name and scrape job (the ones with a sample in the last few
        minutes) - the number metrics storage is usually sized and billed by. Series without a job
        label count under ""."""
        if not self.config.base_url:
            raise HTTPException(status_code=400, detail="Prometheus is not configured. Add OPS_SIGNALS_PROMETHEUS_URL and restart the backend.")
        payload = self._get_json("/api/v1/query", {"query": 'count by (__name__, job) ({__name__=~".+"})'})
        if payload.get("status") != "success":
            raise HTTPException(status_code=502, detail=str(payload.get("error") or "Prometheus series count failed"))
        counts: dict[str, dict[str, int]] = {}
        for row in (payload.get("data") or {}).get("result") or []:
            labels = row.get("metric") or {}
            name = labels.get("__name__")
            if name:
                jobs = counts.setdefault(name, {})
                jobs[labels.get("job", "")] = jobs.get(labels.get("job", ""), 0) + int(float(row["value"][1]))
        return counts

    def metric_types(self) -> dict[str, str]:
        """The type each metric declares ("counter", "gauge", "histogram", "summary"...), from
        /api/v1/metadata. Histograms and summaries are listed under their base name, without
        _bucket, _sum or _count."""
        if not self.config.base_url:
            raise HTTPException(status_code=400, detail="Prometheus is not configured. Add OPS_SIGNALS_PROMETHEUS_URL and restart the backend.")
        payload = self._get_json("/api/v1/metadata", {})
        if payload.get("status") != "success":
            raise HTTPException(status_code=502, detail=str(payload.get("error") or "Prometheus metadata request failed"))
        types: dict[str, str] = {}
        for name, entries in (payload.get("data") or {}).items():
            kinds = {entry.get("type") for entry in entries or [] if entry.get("type")}
            if len(kinds) == 1:
                types[name] = kinds.pop()
        return types

    def query_result(self, query: str, *, at: datetime | None = None, start: datetime | None = None, end: datetime | None = None,
                     step_seconds: int | None = None, max_series: int) -> list[dict]:
        """The raw `result` list of an instant query (`at`, default now) or, with start/end/step, a
        range query. For background jobs that read a few aggregated series, not for user previews:
        the only limit is `max_series`."""
        if not self.config.base_url:
            raise HTTPException(status_code=400, detail="Prometheus is not configured. Add OPS_SIGNALS_PROMETHEUS_URL and restart the backend.")
        if start is not None and end is not None and step_seconds:
            path = "/api/v1/query_range"
            params: dict[str, object] = {"query": query, "start": _to_utc(start).timestamp(), "end": _to_utc(end).timestamp(), "step": step_seconds}
        else:
            path = "/api/v1/query"
            params = {"query": query, **({"time": _to_utc(at).timestamp()} if at else {})}
        payload = self._get_json(path, params)
        if payload.get("status") != "success":
            raise HTTPException(status_code=502, detail=str(payload.get("error") or "Prometheus query failed"))
        result = (payload.get("data") or {}).get("result")
        if not isinstance(result, list):
            raise HTTPException(status_code=502, detail="Prometheus response is malformed")
        if len(result) > max_series:
            raise HTTPException(status_code=400, detail=f"query returned {len(result)} series, which exceeds max_series {max_series}")
        return result

    def rules(self, rule_type: str | None = None) -> dict:
        """Alerting and recording rules (Prometheus, or the Mimir ruler behind the same base URL).
        `rule_type` "record" or "alert" asks for one kind only; servers that ignore it return both."""
        if not self.config.base_url:
            raise HTTPException(status_code=400, detail="Prometheus is not configured. Add OPS_SIGNALS_PROMETHEUS_URL and restart the backend.")
        return self._get_json("/api/v1/rules", {"type": rule_type} if rule_type else {})

    def _get_json(self, path: str, params: dict[str, object] | list[tuple[str, object]]) -> dict:
        assert self.config.base_url is not None
        url = f"{self.config.base_url}{path}"
        query = urlencode(params, doseq=True) if params else ""
        headers = self._headers()
        data = None
        if query and path in _POST_CAPABLE_PATHS and len(url) + 1 + len(query) > _MAX_GET_URL_LENGTH:
            data = query.encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif query:
            url = f"{url}?{query}"
        request = Request(url, data=data, headers=headers, method="GET" if data is None else "POST")
        context = None if self.config.verify_tls else ssl._create_unverified_context()
        try:
            with urlopen(request, timeout=self.config.timeout_seconds, context=context) as response:
                body = response.read().decode("utf-8")
        except HTTPError as exc:
            raise HTTPException(status_code=exc.code, detail=_http_error_detail(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail="Prometheus request timed out") from exc
        except URLError as exc:
            raise HTTPException(status_code=503, detail="Prometheus connection failed") from exc
        except (OSError, HttpClientError) as exc:
            # The server closed the connection mid-request (e.g. it ran out of memory) or sent a cut-off body.
            raise HTTPException(status_code=503, detail="Prometheus connection failed") from exc
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=502, detail="Prometheus returned malformed JSON") from exc
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=502, detail="Prometheus returned malformed JSON")
        return parsed

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", **self.config.headers}
        if self.config.bearer_token:
            headers["Authorization"] = f"Bearer {self.config.bearer_token}"
        elif self.config.username is not None and self.config.password is not None:
            raw = f"{self.config.username}:{self.config.password}".encode("utf-8")
            headers["Authorization"] = f"Basic {base64.b64encode(raw).decode('ascii')}"
        return headers


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _dedupe_replicas(result: list[object], replica_labels: list[str]) -> tuple[list[object], int]:
    """Collapse HA copies - series identical apart from a replica label - into the copy with the
    most samples, with the replica label removed. Returns the kept series and how many were dropped."""
    replicas = set(replica_labels)
    # Malformed items are left for _parse_matrix to reject.
    if not replicas or not all(isinstance(item, dict) and isinstance(item.get("metric"), dict) for item in result):
        return result, 0
    if not any(replicas & item["metric"].keys() for item in result):
        return result, 0
    kept: dict[tuple, dict] = {}
    for item in result:
        labels = {key: value for key, value in item["metric"].items() if key not in replicas}
        identity = tuple(sorted((str(key), str(value)) for key, value in labels.items()))
        candidate = {**item, "metric": labels}
        current = kept.get(identity)
        if current is None or len(candidate.get("values") or []) > len(current.get("values") or []):
            kept[identity] = candidate
    return list(kept.values()), len(result) - len(kept)


def _http_error_detail(exc: HTTPError) -> str:
    """Keep the backend's own explanation (e.g. a Mimir or Thanos series limit) instead of only the status code."""
    detail = f"Prometheus HTTP error: {exc.code}"
    try:
        body = exc.read().decode("utf-8", errors="replace").strip() if exc.fp else ""
    except OSError:
        return detail
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and parsed.get("error"):
        message = str(parsed["error"])
    elif body and not body.startswith("<"):
        message = body
    else:
        return detail
    if "larger than max" in message or "larger than the max" in message:
        # Mimir and Thanos refuse answers over their gRPC message size (100 MB by default).
        message = f"the answer was larger than the server sends in one response; narrow the scope or the query ({message})"
    return f"{detail}: {message[:_MAX_ERROR_MESSAGE_CHARS]}"


def _response_warnings(payload: dict) -> list[str]:
    """Warnings a successful response carries, e.g. partial data when a Thanos store is unreachable."""
    warnings = payload.get("warnings")
    if not isinstance(warnings, list):
        return []
    # Ops Signals sends `limit` itself and handles a cut-off list, so that warning isn't news to the user.
    return [
        f"Prometheus warning: {warning}"
        for warning in warnings
        if isinstance(warning, str) and warning and not warning.startswith(_LIMIT_WARNING)
    ]


def _time_range_params(start: datetime | None, end: datetime | None) -> list[tuple[str, object]]:
    params: list[tuple[str, object]] = []
    if start is not None:
        params.append(("start", _to_utc(start).timestamp()))
    if end is not None:
        params.append(("end", _to_utc(end).timestamp()))
    return params


def _limit_param(limit: int | None) -> list[tuple[str, object]]:
    return [("limit", limit)] if limit else []


def _cut_off(rows: list, requested: int) -> bool:
    """A list asked for with `limit=requested` was cut off when exactly `requested` rows came back.
    More rows means the server ignored `limit` and sent the complete list."""
    return len(rows) == requested


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _format_interval(seconds: int) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        return f"{max(int(seconds / 60), 1)}m"
    return f"{max(seconds, 1)}s"


def _observed_interval(samples: list[object], fallback_seconds: int) -> str:
    timestamps = sorted(
        sample.timestamp
        for sample in samples
        if isinstance(getattr(sample, "timestamp", None), datetime)
    )
    if len(timestamps) < 2:
        return _format_interval(fallback_seconds)

    diffs = sorted(
        int((timestamps[index] - timestamps[index - 1]).total_seconds())
        for index in range(1, len(timestamps))
        if (timestamps[index] - timestamps[index - 1]).total_seconds() > 0
    )
    if not diffs:
        return _format_interval(fallback_seconds)

    return _format_interval(diffs[len(diffs) // 2])


def _prometheus_series_to_normalized(
    *,
    samples: list[object],
    labels: dict[str, str],
    service: str,
    metric: str,
    cluster_label: str | None = "cluster",
) -> pd.DataFrame:
    rows = []
    metric_name = labels.get("__name__") or metric
    service_name = labels.get("service") or labels.get("service_name") or labels.get("job") or labels.get("app") or service
    for sample in samples:
        rows.append(
            {
                "metric_name": metric_name,
                "timestamp": sample.timestamp,
                "value": sample.value,
                "service": service_name,
                "env": labels.get("env") or labels.get("environment"),
                "host": labels.get("instance"),
                "namespace": labels.get("namespace"),
                "pod": labels.get("pod"),
                "cluster": labels.get(cluster_label) if cluster_label else None,
                "source": "prometheus",
                "unit": None,
                "metric_type": None,
                "tags_json": {key: value for key, value in labels.items() if key != "__name__"},
            }
        )
    normalized = pd.DataFrame.from_records(rows)
    for column in CORE_COLUMNS:
        if column not in normalized.columns:
            normalized[column] = None
    if "tags_json" not in normalized.columns:
        normalized["tags_json"] = [{} for _ in range(len(normalized))]
    return normalized[[*CORE_COLUMNS, "tags_json"]].sort_values("timestamp").reset_index(drop=True)
