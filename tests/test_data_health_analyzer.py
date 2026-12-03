from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from backend.app.analyzers.custom.data_health import DataHealthAnalyzer
from backend.app.services.timeseries_routing_service import TimeSeriesRoutingService, build_csv_routing_config
from intelligence.config import load_config
from intelligence.finding_aggregator import FindingAggregator
from intelligence.importance_score import score_signals
from intelligence.normalize.normalizer import normalize_timeseries
from intelligence.pipeline import SignalPipeline
from intelligence.signals.schema import OperationalSignal

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TIMESTAMPS = pd.date_range("2026-09-01", periods=288, freq="5min", tz="UTC")
INDEX = np.arange(len(TIMESTAMPS))


class NullStore:
    engine = None


def _noisy_cpu(seed: int = 7) -> np.ndarray:
    return 50 + np.random.default_rng(seed).normal(0, 3, len(TIMESTAMPS))


def _normalized(values: np.ndarray, *, drop: range | list[int] = (), metric: str = "cpu_usage", **columns) -> pd.DataFrame:
    frame = pd.DataFrame({"timestamp": TIMESTAMPS, "metric_name": metric, "value": values, "service": "svc", "env": "prod", **columns})
    frame = frame.drop(index=list(drop))
    config = build_csv_routing_config(provider="generic", service="svc", metric_name=metric, interval="5m", analyzer_id="all", preview=True)
    return normalize_timeseries(frame, config.input)


def _signals(normalized: pd.DataFrame) -> list[OperationalSignal]:
    return DataHealthAnalyzer().analyze(normalized)


def test_gap_in_a_normally_dense_series_is_reported() -> None:
    [signal] = _signals(_normalized(_noisy_cpu(), drop=range(150, 157)))

    assert signal.signal_type == "data_gap"
    assert signal.evidence["missing_points"] == 7
    assert signal.evidence["gap_minutes"] == 35.0
    assert signal.start_time == TIMESTAMPS[149].to_pydatetime()
    assert signal.end_time == TIMESTAMPS[157].to_pydatetime()
    assert "stopped reporting for 35 minutes" in signal.summary


def test_short_gap_is_not_reported() -> None:
    assert _signals(_normalized(_noisy_cpu(), drop=range(150, 152))) == []


def test_series_that_is_sparse_by_design_is_not_reported_for_gaps() -> None:
    # Reports every other interval throughout - its "gaps" are its normal cadence.
    assert _signals(_normalized(_noisy_cpu(), drop=range(1, 288, 2))) == []


def test_flatline_in_a_normally_changing_series_is_reported() -> None:
    values = np.where((INDEX >= 100) & (INDEX < 120), 61.5, _noisy_cpu())

    [signal] = _signals(_normalized(values))

    assert signal.signal_type == "flatline"
    assert signal.severity == "medium"
    assert signal.evidence["stuck_value"] == 61.5
    assert signal.evidence["identical_points"] == 20
    assert signal.evidence["still_flat_at_end"] is False


def test_flatline_still_stuck_at_the_end_is_high_severity() -> None:
    values = np.where(INDEX >= 250, 61.5, _noisy_cpu())

    [signal] = _signals(_normalized(values))

    assert signal.severity == "high"
    assert signal.evidence["still_flat_at_end"] is True
    assert "still stuck at the end of the window" in signal.summary


def test_short_flat_stretch_is_not_reported() -> None:
    values = np.where((INDEX >= 100) & (INDEX < 104), 61.5, _noisy_cpu())

    assert _signals(_normalized(values)) == []


def test_metrics_that_are_constant_or_mostly_constant_by_design_are_not_reported() -> None:
    rng = np.random.default_rng(3)
    replica_count = np.full(len(TIMESTAMPS), 3.0)
    error_counter = np.where(rng.random(len(TIMESTAMPS)) < 0.05, rng.integers(1, 4, len(TIMESTAMPS)), 0).astype(float)

    assert _signals(_normalized(replica_count, metric="replicas")) == []
    assert _signals(_normalized(error_counter, metric="errors")) == []


def test_healthy_noisy_series_is_not_reported() -> None:
    assert _signals(_normalized(_noisy_cpu())) == []


def test_each_host_is_checked_as_its_own_series() -> None:
    healthy = pd.DataFrame({"timestamp": TIMESTAMPS, "value": _noisy_cpu(1), "host": "host-a"})
    stuck = pd.DataFrame({"timestamp": TIMESTAMPS, "value": np.where(INDEX >= 200, 70.0, _noisy_cpu(2)), "host": "host-b"})
    frame = pd.concat([healthy, stuck], ignore_index=True).assign(metric_name="cpu_usage", service="svc", env="prod")
    config = build_csv_routing_config(provider="generic", service="svc", metric_name="cpu_usage", interval="5m", analyzer_id="all", preview=True)

    [signal] = DataHealthAnalyzer().analyze(normalize_timeseries(frame, config.input))

    assert signal.evidence["host"] == "host-b"
    assert "cpu_usage on host-b" in signal.summary


def test_data_health_signals_become_their_own_data_quality_finding() -> None:
    normalized = _normalized(np.where(INDEX >= 250, 61.5, _noisy_cpu()))
    flatline = score_signals(_signals(normalized), normalized["timestamp"].max().to_pydatetime())
    trend = OperationalSignal(
        signal_type="trend",
        analyzer_id="trend",
        metric_name="cpu_usage",
        service="svc",
        env="prod",
        severity="medium",
        confidence=0.8,
        start_time=TIMESTAMPS[0].to_pydatetime(),
        end_time=TIMESTAMPS[-1].to_pydatetime(),
        summary="cpu_usage increased steadily.",
        evidence={"slope_percent": 20.0},
    )

    findings = FindingAggregator().aggregate([*flatline, trend], normalized).findings

    by_category = {finding.category: finding for finding in findings}
    assert set(by_category) == {"data_quality", "behavior_change"}
    data_quality = by_category["data_quality"]
    assert data_quality.title == "cpu_usage got stuck at a constant value during the selected time window."
    assert data_quality.signal_ids == [flatline[0].signal_id]
    assert data_quality.health_status == "significant"
    assert by_category["behavior_change"].signal_ids == [trend.signal_id]


def test_registered_data_health_is_eligible_on_a_flat_series_and_always_runs() -> None:
    config = load_config(PROJECT_ROOT / "config.yaml")
    config.analysis.selection_mode = "recommended_threshold"
    normalized = _normalized(np.full(len(TIMESTAMPS), 3.0), metric="replicas")

    routing = TimeSeriesRoutingService().route_normalized(normalized).analyzer_routing
    decisions = {decision["analyzer_id"]: decision for decision in routing}
    pipeline = SignalPipeline(config=config, store=NullStore())

    assert decisions["data_health"]["eligible"] is True
    assert decisions["ruptures"]["recommendation"] == "REJECTED"
    assert "data_health" in {analyzer.analyzer_id for analyzer in pipeline._build_analyzers(routing)}


# --- Silence at the end of the analysis window -------------------------------------------------


def _with_window_end(normalized: pd.DataFrame, window_end: pd.Timestamp) -> list[OperationalSignal]:
    analyzer = DataHealthAnalyzer()
    analyzer.set_analysis_window_end(window_end)
    return analyzer.analyze(normalized)


def test_silence_before_the_window_end_is_an_ongoing_gap() -> None:
    normalized = _normalized(_noisy_cpu(), drop=range(270, 288))
    window_end = TIMESTAMPS[-1] + pd.Timedelta(minutes=5)

    [signal] = _with_window_end(normalized, window_end)

    assert signal.signal_type == "data_gap"
    assert signal.severity == "high"
    assert signal.evidence["ongoing"] is True
    assert signal.evidence["last_seen"] == TIMESTAMPS[269].isoformat()
    assert signal.end_time == window_end.to_pydatetime()
    assert "has not reported since 2026-09-01 22:25 UTC" in signal.summary


def test_trailing_silence_is_not_checked_without_a_window_end() -> None:
    assert _signals(_normalized(_noisy_cpu(), drop=range(270, 288))) == []


def test_normal_lag_before_the_window_end_is_not_reported() -> None:
    normalized = _normalized(_noisy_cpu())

    assert _with_window_end(normalized, TIMESTAMPS[-1] + pd.Timedelta(minutes=10)) == []


def test_trailing_silence_on_a_sparse_by_design_series_is_not_reported() -> None:
    normalized = _normalized(_noisy_cpu(), drop=[*range(1, 250, 2), *range(250, 288)])

    assert _with_window_end(normalized, TIMESTAMPS[-1]) == []


class _WindowSpy:
    analyzer_id = "window_spy"

    def __init__(self) -> None:
        self.window_end = None

    def set_analysis_window_end(self, window_end) -> None:
        self.window_end = window_end

    def analyze(self, dataframe):
        return []


class _NoHook:
    analyzer_id = "no_hook"

    def analyze(self, dataframe):
        return []


def test_window_end_is_parsed_capped_at_now_and_only_given_to_analyzers_that_opt_in() -> None:
    spy, other = _WindowSpy(), _NoHook()

    SignalPipeline._apply_analysis_window([spy, other], {"to": "2026-09-01T12:00:00+02:00"})
    assert spy.window_end == pd.Timestamp("2026-09-01T10:00:00Z")
    assert not hasattr(other, "window_end")

    SignalPipeline._apply_analysis_window([spy], {"to": "2999-01-01T00:00:00Z"})
    assert spy.window_end <= pd.Timestamp.now(tz="UTC")

    untouched = _WindowSpy()
    for metadata in (None, {}, {"to": None}, {"to": "not a date"}):
        SignalPipeline._apply_analysis_window([untouched], metadata)
    assert untouched.window_end is None


class _RecordingStore:
    engine = None

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def test_both_run_paths_pass_the_query_end_to_analyzers(monkeypatch) -> None:
    from backend.app.autonomous.metric_executor import MetricAnalysisExecutor

    normalized = _normalized(_noisy_cpu())
    run_metadata = {"to": "2026-09-01T23:59:00Z"}
    config = load_config(PROJECT_ROOT / "config.yaml")
    config.output.save_question_answers = False
    config.capabilities.auto_register = False
    config.questions.auto_generate_from_capabilities = False

    for runner, run in (
        (SignalPipeline(config=config, store=_RecordingStore()), lambda r: r.run_normalized(normalized, run_metadata=run_metadata)),
        (MetricAnalysisExecutor(config, store=_RecordingStore()), lambda r: r.execute_normalized(normalized, run_metadata=run_metadata, db=object())),
    ):
        spy = _WindowSpy()
        monkeypatch.setattr(runner, "_route_analyzers", lambda frame: ([], {}, "test"))
        monkeypatch.setattr(runner, "_build_analyzers", lambda routing, spy=spy: [spy])
        monkeypatch.setattr(runner, "_evaluate_behavior_intelligence", lambda *args, **kwargs: None)
        if hasattr(runner, "_counts"):
            monkeypatch.setattr(runner, "_counts", lambda *args, **kwargs: (0, 0, 0))

        run(runner)

        assert spy.window_end == pd.Timestamp("2026-09-01T23:59:00Z"), type(runner).__name__


# --- Floors, ceilings and jitter (false positives seen on live mock-metrics data) ----------------


def test_error_rate_parked_at_its_floor_while_load_is_low_is_not_a_flatline() -> None:
    # The mock target's formula: error_rate is exactly 0.006 whenever cpu <= 72%. Like the live
    # trend-lab series that fired: one long quiet stretch on the floor, busy the rest of the day
    # with a few brief dips back down to it.
    rng = np.random.default_rng(9)
    cpu = 0.80 + rng.normal(0, 0.03, len(INDEX))
    cpu[60:180] = 0.60
    cpu[[20, 21, 220, 221, 260]] = 0.65
    error_rate = np.round(np.clip(0.006 + np.maximum(cpu - 0.72, 0.0) * 0.22, 0.0, 0.35), 5)

    assert _signals(_normalized(error_rate, metric="error_rate")) == []


def test_busy_count_that_drops_to_zero_for_hours_is_a_flatline_despite_stray_zeros() -> None:
    # Like NAB's tweet-volume series during a collector outage: normally dozens per interval, a
    # few isolated zeros, then two hours of exact zeros. The stray zeros don't make 0 its floor.
    counts = np.random.default_rng(12).poisson(50, len(INDEX)).astype(float)
    counts[[30, 200, 250]] = 0.0
    counts[120:146] = 0.0

    [signal] = _signals(_normalized(counts, metric="tweets"))

    assert signal.signal_type == "flatline"
    assert signal.evidence["stuck_value"] == 0.0
    assert signal.evidence["identical_points"] == 26
    assert "The source may have stopped sending, or activity really stopped." in signal.summary


def test_count_whose_zero_runs_are_normal_is_not_reported_known_blind_spot() -> None:
    # A low-volume count that often sits at 0 for a while: an outage here looks like a quiet
    # period, so it goes unreported. Accepted - see DataHealthAnalyzer's known blind spots.
    counts = np.random.default_rng(13).poisson(40, len(INDEX)).astype(float)
    counts[20:50] = 0.0
    counts[90:118] = 0.0
    counts[200:226] = 0.0

    assert _signals(_normalized(counts, metric="orders")) == []


def test_busy_error_rate_that_drops_to_exactly_zero_for_hours_is_reported_known_blind_spot() -> None:
    # The same quiet stretch as the error rate parked at its floor above, but with a floor of
    # exactly 0: the data can't tell "errors stopped" from "source stopped", so it is reported.
    # Accepted - see DataHealthAnalyzer's known blind spots.
    rng = np.random.default_rng(9)
    cpu = 0.80 + rng.normal(0, 0.03, len(INDEX))
    cpu[60:180] = 0.60
    cpu[[20, 21, 220, 221, 260]] = 0.65
    error_rate = np.round(np.clip(np.maximum(cpu - 0.72, 0.0) * 0.22, 0.0, 0.35), 5)

    [signal] = _signals(_normalized(error_rate, metric="error_rate"))

    assert signal.signal_type == "flatline"
    assert signal.evidence["stuck_value"] == 0.0


def test_clean_error_rate_that_starts_failing_is_not_stuck_at_zero() -> None:
    # Seen on a real shop: payments failed half the time once a fault was switched on. The share
    # that failed sat at exactly 0 until then; calling that "stuck at 0% for 51 minutes" would put
    # a false alarm next to the real one. The rise is the level-change analyzers' to report.
    error_share = np.where(INDEX < 200, 0.0, np.clip(0.5 + np.random.default_rng(14).normal(0, 0.05, len(INDEX)), 0, 1))

    assert _signals(_normalized(error_share, metric="error_rate")) == []


def test_source_sending_zeros_from_the_start_then_recovering_is_not_reported_known_blind_spot() -> None:
    # The same data as above can also be a source that was broken from the start of the window and
    # then recovered. The data alone can't tell them apart. Accepted - see DataHealthAnalyzer's
    # known blind spots; the recovery itself still shows as a level change.
    counts = np.where(INDEX < 100, 0.0, np.random.default_rng(15).poisson(50, len(INDEX)).astype(float))

    assert _signals(_normalized(counts, metric="tweets")) == []


def test_zeros_after_earlier_movement_are_still_a_flatline() -> None:
    # The exception covers zeros from the first reading only: a busy count that drops to 0 later
    # in the window is still a stall.
    counts = np.random.default_rng(16).poisson(50, len(INDEX)).astype(float)
    counts[150:200] = 0.0

    [signal] = _signals(_normalized(counts, metric="tweets"))

    assert signal.signal_type == "flatline"
    assert signal.evidence["stuck_value"] == 0.0


def test_rate_that_only_jitters_around_a_constant_is_not_a_flatline() -> None:
    # rate() of a counter that ticks once per scrape: constant apart from float jitter, with
    # occasional stretches where the jitter happens to pause.
    rng = np.random.default_rng(10)
    rate = 1 / 15 + rng.normal(0, 2.4e-7, len(INDEX))
    rate[100:130] = 1 / 15

    assert _signals(_normalized(rate, metric="requests_rate")) == []


def test_counter_total_that_stops_increasing_is_still_a_flatline() -> None:
    total = np.cumsum(np.random.default_rng(11).integers(5, 15, len(INDEX))).astype(float)
    total[240:] = total[239]

    [signal] = _signals(_normalized(total, metric="requests_total"))

    assert signal.signal_type == "flatline"
    assert signal.evidence["still_flat_at_end"] is True


def test_gauge_that_freezes_at_its_latest_high_is_still_a_flatline() -> None:
    memory = 40 + INDEX * 0.1 + np.random.default_rng(12).normal(0, 0.5, len(INDEX))
    memory[250:] = memory[249]

    [signal] = _signals(_normalized(memory, metric="memory_usage"))

    assert signal.signal_type == "flatline"


def test_series_stuck_for_most_of_the_window_then_recovering_is_still_a_flatline() -> None:
    # The stuck stretch dominates the series; it must not make the series look constant by design.
    values = np.where(INDEX < 276, 42.0, 42 + np.random.default_rng(13).normal(0, 6, len(INDEX)))

    [signal] = _signals(_normalized(values, metric="queue_depth"))

    assert signal.signal_type == "flatline"
    assert signal.evidence["identical_points"] == 276
