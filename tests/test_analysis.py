"""Analysis and forecast, end to end on synthetic data with known, planted bottlenecks."""

import sys

import pandas as pd
import pytest

import analyze
import config
import demo_data
import forecast
from providers import CSV_FIELDS


def make_demo(tmp_path, monkeypatch, days):
    path = tmp_path / f"demo_{days}.csv"
    monkeypatch.setattr(sys, "argv", ["demo_data.py", "--days", str(days), "--out", str(path)])
    demo_data.main()
    return path


def test_analyze_rejects_header_without_samples_before_creating_output(tmp_path, monkeypatch):
    path = tmp_path / "empty.csv"
    path.write_text(",".join(CSV_FIELDS) + "\n")

    output = tmp_path / "out"
    monkeypatch.setattr(config, "OUTPUT_DIR", str(output))
    monkeypatch.setattr(sys, "argv", ["analyze.py", str(path)])

    with pytest.raises(SystemExit) as exc:
        analyze.main()
    assert str(exc.value) == f"No samples in {path}. Run collector.py or demo_data.py first."
    assert not output.exists()


def test_mark_heads_finds_where_the_queue_starts():
    # Travel order 1 -> 4: segments 2 and 3 congested, 4 flowing, so 3 is the head of a
    # 2-segment queue; segment 2 is spillback, not a separate cause.
    ts = pd.Timestamp("2026-11-02 09:00+05:30")
    df = pd.DataFrame({"direction": "N", "date": ts.date(), "bin": "09:00", "timestamp": ts,
                       "seg_order": [1, 2, 3, 4], "congested": [False, True, True, False]})
    out = analyze.mark_heads(df).set_index("seg_order")
    assert out.is_head.tolist() == [False, False, True, False]
    assert out.loc[3, "queue_segments"] == 2


def test_analyze_ranks_the_planted_evening_bottleneck_first(tmp_path, monkeypatch):
    src = make_demo(tmp_path, monkeypatch, days=7)
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(sys, "argv", ["analyze.py", str(src)])
    analyze.main()
    report = (tmp_path / "out" / "bottleneck_report.md").read_text()
    first = next(line for line in report.splitlines() if line.startswith("| 1 |"))
    assert "4. Kadubeesanahalli -> Marathahalli Bridge" in first
    assert (tmp_path / "out" / "heatmap_N.png").exists()


def test_load_rain_fills_weather_gaps_without_replacing_logged_values(tmp_path, monkeypatch):
    times = pd.date_range("2026-11-02 09:00", periods=4, freq="15min", tz="Asia/Kolkata")
    samples = pd.DataFrame({
        "timestamp": [*times, times[0]],
        "precip_mm": [0.0, None, None, 4.0, 0.0],
        "precip_fc_30_mm": [0.5, 1.0, 2.0, None, 0.5],
    })
    weather = tmp_path / "weather.csv"
    extra = times[0] - pd.Timedelta(minutes=15)
    pd.DataFrame({
        "timestamp": [times[0], times[1], times[1], times[2], extra],
        "precip_mm": [9.0, 1.0, 2.0, None, 3.0],
    }).to_csv(weather, index=False)

    rain, source = forecast.load_rain(samples, weather)

    assert rain.loc[times[0], "precip_mm"] == 0.0
    assert rain.loc[times[1], "precip_mm"] == 1.5
    assert pd.isna(rain.loc[times[2], "precip_mm"])
    assert rain.loc[times[3], "precip_mm"] == 4.0
    assert rain.loc[extra, "precip_mm"] == 3.0
    assert rain.loc[times[1], "precip_fc_30_mm"] == 1.0

    monkeypatch.setattr(forecast, "OUT", str(tmp_path))
    forecast.write_report(pd.DataFrame(columns=["method"]), 4, 1, "synthetic.csv", source, {30: 0.5})
    report = (tmp_path / "report.md").read_text()
    assert "2/4 timestamps logged" in report
    assert "1/4 backfilled" in report
    assert "1/4 missing" in report
    assert "observed rain stands in for the forecast" in report


def test_load_rain_preserves_logged_forecasts_without_observations(tmp_path):
    times = pd.date_range("2026-11-02 09:00", periods=2, freq="15min", tz="Asia/Kolkata")
    samples = pd.DataFrame({"timestamp": times, "precip_fc_30_mm": [0.0, 1.0]})
    weather = tmp_path / "weather.csv"
    pd.DataFrame({"timestamp": times, "precip_mm": [0.0, 2.0]}).to_csv(weather, index=False)

    rain, source = forecast.load_rain(samples, weather)
    assert rain["precip_mm"].tolist() == [0.0, 2.0]
    assert rain["precip_fc_30_mm"].tolist() == [0.0, 1.0]
    assert "2/2 backfilled" in source

    rain, source = forecast.load_rain(samples, None)
    assert rain["precip_mm"].isna().all()
    assert rain["precip_fc_30_mm"].tolist() == [0.0, 1.0]
    assert "2/2 missing" in source


@pytest.mark.parametrize(("traffic_tz", "weather_tz"), [(None, "UTC"), ("Asia/Kolkata", None)])
def test_load_rain_aligns_legacy_local_timestamps(tmp_path, traffic_tz, weather_tz):
    local = pd.date_range("2026-11-02 09:00", periods=2, freq="15min")
    traffic_times = local.tz_localize(traffic_tz) if traffic_tz else local
    weather_times = local.tz_localize(config.TIMEZONE).tz_convert(weather_tz) if weather_tz else local
    samples = pd.DataFrame({"timestamp": traffic_times, "precip_mm": [0.0, None]})
    weather = tmp_path / "weather.csv"
    pd.DataFrame({"timestamp": weather_times, "precip_mm": [9.0, 2.0]}).to_csv(weather, index=False)

    rain, source = forecast.load_rain(samples, weather)

    assert rain["precip_mm"].tolist() == [0.0, 2.0]
    pd.testing.assert_index_equal(rain.index, pd.DatetimeIndex(traffic_times, name="timestamp"), check_freq=False)
    assert "1/2 backfilled" in source


def test_load_rain_does_not_read_weather_for_complete_observations(tmp_path):
    times = pd.date_range("2026-11-02 09:00", periods=2, freq="15min")
    samples = pd.DataFrame({"timestamp": times, "precip_mm": [0.0, 1.0]})

    rain, source = forecast.load_rain(samples, tmp_path / "unused.csv")
    assert rain["precip_mm"].tolist() == [0.0, 1.0]
    assert "2/2 timestamps logged" in source
    assert "0/2 backfilled" in source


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
