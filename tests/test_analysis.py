"""Analysis and forecast, end to end on synthetic data with known, planted bottlenecks."""

import sys
from pathlib import Path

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


def test_karnataka_holiday_is_excluded_from_workday_analysis(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path))
    rows = []
    for day, duration in (("2026-10-21", 100), ("2026-10-22", 30)):
        for time in pd.date_range(f"{day} 09:00", periods=3, freq="15min", tz=config.TIMEZONE):
            for order, seconds in enumerate((duration, 30), 1):
                rows.append({"timestamp": time.tz_convert("UTC"), "direction": "N", "seg_order": order,
                             "segment": f"Segment {order}", "distance_m": 300, "duration_s": seconds})
    source = tmp_path / "holiday.csv"
    pd.DataFrame(rows).to_csv(source, index=False)

    samples = analyze.mark_heads(analyze.load(source))
    holiday = samples[samples.date.astype(str) == "2026-10-21"]
    assert not holiday.weekday.any()
    assert analyze.ranking(samples).empty
    assert analyze.ranking(holiday).empty
    assert set(analyze.heatmaps(holiday)) == {"daily_N"}
    report = Path(analyze.report(samples, analyze.ranking(samples), {})).read_text(encoding="utf-8")
    assert "Holidays and local closures in the data: 2026-10-21" in report


def test_forecast_uses_the_same_workdays_for_target_features_and_profile(monkeypatch):
    monkeypatch.setitem(config.WORKDAY_OVERRIDES, "2026-10-23", False)
    dates = ["2026-10-21", "2026-10-22", "2026-10-23", "2026-10-24"]
    times = pd.DatetimeIndex([f"{day} {time}" for day in dates for time in ("09:00", "09:15")])
    wide = pd.DataFrame({("N", 1): [10, 11, 40, 41, 20, 21, 30, 31]}, index=times)
    profile = forecast.profile_table(wide)
    rain = pd.DataFrame({"precip_mm": 0.0}, index=times)

    features = forecast.build(wide, profile, 1, rain, provider=None)

    assert features.weekday.tolist() == [0, 1, 0, 0]
    assert features.prof_target.tolist() == [21, 41, 21, 21]


def test_demo_can_start_on_a_karnataka_holiday(tmp_path, monkeypatch):
    output = tmp_path / "holiday-demo.csv"
    workdays = []

    def capture_day(rng, weekday, rain):
        workdays.append(weekday)
        return []

    monkeypatch.setattr(demo_data, "day_events", capture_day)
    monkeypatch.setattr(sys, "argv", [
        "demo_data.py", "--days", "2", "--start-date", "2026-10-21", "--out", str(output),
    ])

    demo_data.main()

    assert workdays == [False, True]
    assert pd.read_csv(output).timestamp.str.slice(0, 10).unique().tolist() == ["2026-10-21", "2026-10-22"]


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


def test_ranking_keeps_an_episode_that_crosses_noon(monkeypatch):
    monkeypatch.setattr(config, "COLLECT_START_HOUR", 11)
    monkeypatch.setattr(config, "COLLECT_END_HOUR", 13)
    monkeypatch.setattr(config, "MIN_EPISODE_SAMPLES", 3)
    times = pd.date_range("2026-11-02 11:00", "2026-11-02 12:45", freq="15min")
    bins = times.strftime("%H:%M")
    frame = pd.DataFrame({"timestamp": times, "date": times.date, "bin": bins, "weekday": True,
                          "direction": "N", "seg_order": 2, "segment": "Example head",
                          "is_head": [None, False, True, True, True, True, False, False],
                          "queue_segments": 1, "delay_s": [0, 0, 30, 40, 60, 50, 0, 0]})

    rank = analyze.ranking(frame)
    assert rank.period.tolist() == ["Morning"]
    assert rank.iloc[0][["typical_onset", "typical_clearance", "peak_at"]].tolist() == ["11:30", "12:15", "12:00"]
    assert rank.iloc[0].head_min_per_day == pytest.approx(4 / 7 * 120)


def test_ranking_prioritizes_planted_heads_in_demo_data(tmp_path, monkeypatch):
    src = make_demo(tmp_path, monkeypatch, days=56)
    ranked = analyze.ranking(analyze.mark_heads(analyze.load(src)))
    expected = {("N", "4. Kadubeesanahalli -> Marathahalli Bridge"), ("N", "7. Mahadevapura -> KR Puram"),
                ("S", "7. Agara Jn (HSR) -> Silk Board Jn")}
    assert set(zip(ranked.direction.head(3), ranked.segment.head(3))) == expected
    n3 = ranked[(ranked.direction == "N") & ranked.segment.str.startswith("3.")]
    assert all(int(active.split("/")[0]) < 5 for active in n3.days_active)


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
    forecast.write_report(pd.DataFrame(columns=["method"]), 4, 1, "synthetic.csv", source, {30: 0.5}, (4, 8))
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


def test_analyze_reports_no_bottleneck_when_no_segment_is_congested(tmp_path, monkeypatch):
    src = make_demo(tmp_path, monkeypatch, days=1)
    quiet = pd.read_csv(src)
    # Make each observed speed safely above the configured congestion threshold.
    quiet["duration_s"] = quiet["distance_m"] * 3.6 / (2 * config.CONGESTED_KMPH)
    quiet.to_csv(src, index=False)
    monkeypatch.setattr(config, "OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(sys, "argv", ["analyze.py", str(src)])

    analyze.main()

    report = (tmp_path / "out" / "bottleneck_report.md").read_text()
    assert "No bottleneck episodes met the minimum sample count" in report
    assert (tmp_path / "out" / "heatmap_N.png").exists()


def test_forecast_horizons_follow_the_sample_interval(monkeypatch):
    assert forecast.horizons() == [15, 30, 60]
    monkeypatch.setattr(config, "INTERVAL_MINUTES", 30)
    assert forecast.horizons() == [30, 60]


def test_forecast_keeps_late_samples_on_the_collection_grid(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "COLLECT_START_HOUR", 8)
    monkeypatch.setattr(config, "COLLECT_END_HOUR", 10)
    times = pd.date_range("2026-11-02 08:00", periods=7, freq="15min", tz=config.TIMEZONE)
    raw = pd.DataFrame({"timestamp": times, "direction": "N", "seg_order": 1, "segment": "Example",
                        "duration_s": range(100, 107), "precip_mm": range(7), "provider_eta_15_s": range(200, 207)})
    clean, late, weather = (tmp_path / f"{name}.csv" for name in ("clean", "late", "weather"))
    raw.to_csv(clean, index=False)
    raw.loc[[1, 3, 5], "timestamp"] += pd.Timedelta(minutes=1)
    raw.to_csv(late, index=False)
    raw[["timestamp", "precip_mm"]].to_csv(weather, index=False)

    wide, _, clean_samples = forecast.load_wide(clean)
    late_wide, _, late_samples = forecast.load_wide(late)
    pd.testing.assert_frame_equal(late_wide, wide)
    assert late_samples.timestamp.iloc[1].minute == 16

    clean_rain, _ = forecast.load_rain(clean_samples, None)
    late_rain, _ = forecast.load_rain(late_samples, None)
    backfill, _ = forecast.load_rain(late_samples.drop(columns="precip_mm"), weather)
    pd.testing.assert_frame_equal(late_rain, clean_rain)
    pd.testing.assert_frame_equal(backfill, clean_rain)
    clean_provider = forecast.load_provider(clean_samples, 15)
    late_provider = forecast.load_provider(late_samples, 15)
    pd.testing.assert_frame_equal(late_provider, clean_provider)
    profile = forecast.profile_table(wide)
    clean_features = forecast.build(wide, profile, 1, clean_rain, clean_provider)
    late_features = forecast.build(late_wide, profile, 1, late_rain, late_provider)
    pd.testing.assert_frame_equal(late_features, clean_features)
    assert len(late_features) == 6
    assert forecast.sample_coverage(wide) == (7, 8)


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
