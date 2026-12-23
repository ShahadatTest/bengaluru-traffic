"""Analysis and forecast, end to end on synthetic data with known, planted bottlenecks."""

import sys
from pathlib import Path

import pandas as pd
import pytest

import analyze
import config
import demo_data
import forecast


def make_demo(tmp_path, monkeypatch, days):
    path = tmp_path / f"demo_{days}.csv"
    monkeypatch.setattr(sys, "argv", ["demo_data.py", "--days", str(days), "--out", str(path)])
    demo_data.main()
    return path


def test_mark_heads_finds_where_the_queue_starts():
    # Travel order 1 -> 4: segments 2 and 3 congested, 4 flowing, so 3 is the head of a
    # 2-segment queue; segment 2 is spillback, not a separate cause.
    ts = pd.Timestamp("2026-11-02 09:00+05:30")
    df = pd.DataFrame({"direction": "N", "date": ts.date(), "bin": "09:00", "timestamp": ts,
                       "seg_order": [1, 2, 3, 4], "congested": [False, True, True, False]})
    out = analyze.mark_heads(df).set_index("seg_order")
    assert out.is_head.tolist() == [False, False, True, False]
    assert out.loc[3, "queue_segments"] == 2


def test_gaps_near_a_queue_do_not_create_heads_or_shorten_estimates(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "COLLECT_START_HOUR", 8)
    monkeypatch.setattr(config, "COLLECT_END_HOUR", 9)
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path))
    rows = []
    for i, seconds in enumerate(([100, 100, 100, 30], [100, None, 100, 30],
                                 [100, 100, None, 30], [100, 100, 100, 30])):
        time = pd.Timestamp("2026-11-02 08:00+05:30") + pd.Timedelta(minutes=i * 15)
        for order, duration in enumerate(seconds, 1):
            if duration is not None:
                rows.append({"timestamp": time, "direction": "N", "seg_order": order,
                             "segment": f"Segment {order}", "distance_m": 300, "duration_s": duration})
    src = tmp_path / "gaps.csv"
    pd.DataFrame(rows).to_csv(src, index=False)
    marked = analyze.mark_heads(analyze.load(src))
    by_slot = marked.set_index(["bin", "seg_order"])
    assert pd.isna(by_slot.loc[("08:15", 1), "is_head"])
    assert pd.isna(by_slot.loc[("08:30", 2), "is_head"])
    assert by_slot.loc[("08:15", 3), "queue_segments"] == 1
    assert by_slot.loc[("08:00", 3), "queue_segments"] == 3

    rank = analyze.ranking(marked)
    assert list(rank.segment) == ["3. Segment 3"]
    assert rank.iloc[0].head_min_per_day == 60  # Every classifiable bin placed the head on segment 3.
    report = Path(analyze.report(marked, rank, {})).read_text(encoding="utf-8")
    assert "| N | 3. Segment 3 | 3 | 4 | 75.0% |" in report


def test_analyze_ranks_the_planted_evening_bottleneck_first(tmp_path, monkeypatch):
    src = make_demo(tmp_path, monkeypatch, days=7)
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(sys, "argv", ["analyze.py", str(src)])
    analyze.main()
    report = (tmp_path / "out" / "bottleneck_report.md").read_text()
    first = next(line for line in report.splitlines() if line.startswith("| 1 |"))
    assert "4. Kadubeesanahalli -> Marathahalli Bridge" in first
    assert (tmp_path / "out" / "heatmap_N.png").exists()


def test_forecast_horizons_follow_the_sample_interval(monkeypatch):
    assert forecast.horizons() == [15, 30, 60]
    monkeypatch.setattr(config, "INTERVAL_MINUTES", 30)
    assert forecast.horizons() == [30, 60]


@pytest.mark.slow
@pytest.mark.parametrize("interval", [15, 30])
def test_forecast_model_beats_live_traffic_baseline(tmp_path, monkeypatch, interval):
    # 30 min is the README's cost-saving setting; it used to break the 15-minute horizon.
    monkeypatch.setattr(config, "INTERVAL_MINUTES", interval)
    monkeypatch.setattr(forecast, "STEP", pd.Timedelta(minutes=interval))
    src = make_demo(tmp_path, monkeypatch, days=35)
    monkeypatch.setattr(forecast, "OUT", str(tmp_path / "forecast"))
    monkeypatch.setattr(sys, "argv", ["forecast.py", str(src), "--test-days", "7"])
    forecast.main()
    m = pd.read_csv(tmp_path / "forecast" / "metrics.csv").set_index(["horizon_min", "method"])
    expected = [15, 30, 60] if interval == 15 else [30, 60]
    assert sorted(set(m.index.get_level_values("horizon_min"))) == expected
    # "now" can only be exact if the target were the present: a horizon of zero steps.
    assert (m.xs("now", level="method").mape > 0).all()
    for h in (30, 60):
        assert m.loc[(h, "model"), "mape_peak"] < m.loc[(h, "now"), "mape_peak"]
    assert (tmp_path / "forecast" / "example.png").exists()
