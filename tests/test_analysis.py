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


def test_ranking_filters_flickers_and_keeps_morning_and_evening_separate(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(config, "MIN_EPISODE_SAMPLES", 3, raising=False)
    times = pd.date_range("2026-11-02 06:00", "2026-11-02 22:45", freq="15min")
    bins = times.strftime("%H:%M")
    sustained_heads = {"09:00", "09:15", "09:45", "18:00", "18:15", "18:30", "18:45"}
    frame = pd.DataFrame({"timestamp": times, "date": times.date, "bin": bins, "weekday": True,
                          "direction": "N", "seg_order": 2, "segment": "Example head",
                          "is_head": bins.isin(sustained_heads | {"07:00", "17:00"}),
                          "queue_segments": 1, "delay_s": 30})
    ranked = analyze.ranking(frame)
    periods = ranked.set_index("period")
    assert periods.loc["Morning", ["typical_onset", "typical_clearance"]].tolist() == ["09:00", "09:45"]
    assert periods.loc["Afternoon/evening", ["typical_onset", "typical_clearance"]].tolist() == ["18:00", "18:45"]
    assert periods.head_min_per_day.to_dict() == {"Morning": 45.0, "Afternoon/evening": 60.0}
    report = Path(analyze.report(frame, ranked, {})).read_text(encoding="utf-8")
    assert "3 head samples" in report


def test_ranking_prioritizes_planted_heads_in_demo_data(tmp_path, monkeypatch):
    src = make_demo(tmp_path, monkeypatch, days=56)
    ranked = analyze.ranking(analyze.mark_heads(analyze.load(src)))
    expected = {("N", "4. Kadubeesanahalli -> Marathahalli Bridge"), ("N", "7. Mahadevapura -> KR Puram"),
                ("S", "7. Agara Jn (HSR) -> Silk Board Jn")}
    assert set(zip(ranked.direction.head(3), ranked.segment.head(3))) == expected
    n3 = ranked[(ranked.direction == "N") & ranked.segment.str.startswith("3.")]
    assert all(int(active.split("/")[0]) < 5 for active in n3.days_active)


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
