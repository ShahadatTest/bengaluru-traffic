"""Turn collected travel times into congestion heatmaps and a bottleneck ranking.

Usage:
    python analyze.py [path/to/travel_times.csv]

Outputs (in output/):
    heatmap_<dir>.png       typical workday speed by segment and time of day
    daily_<dir>.png         the same, one panel per collected day
    bottleneck_report.md    ranked bottleneck heads with onset, clearance and delay

A bottleneck "head" is a congested segment whose downstream neighbour is flowing.
That is where the queue starts; congested segments upstream of it are the queue
spilling back, not separate causes.
"""

import os
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

import config
from traffic_calendar import holiday_summary, is_workday

DIR_LABEL = {"N": "Silk Board -> KR Puram", "S": "KR Puram -> Silk Board"}


def load(path):
    df = pd.read_csv(path)
    if df.empty:
        sys.exit(f"No samples in {path}. Run collector.py or demo_data.py first.")
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    if df.timestamp.dt.tz is not None:
        df["timestamp"] = df.timestamp.dt.tz_convert(config.TIMEZONE)
    df["date"] = df["timestamp"].dt.date
    df["weekday"] = df["date"].map(is_workday)
    df["bin"] = df["timestamp"].dt.floor(f"{config.INTERVAL_MINUTES}min").dt.strftime("%H:%M")
    df["speed_kmph"] = df["distance_m"] / df["duration_s"] * 3.6
    df["congested"] = df["speed_kmph"] < config.CONGESTED_KMPH
    # Free-flow time per segment: 5th percentile of observed times (more robust
    # than the API's staticDuration, which ignores Bengaluru's side friction).
    ff = df.groupby(["direction", "seg_order"])["duration_s"].quantile(0.05).rename("ff_s")
    df = df.join(ff, on=["direction", "seg_order"])
    df["delay_s"] = (df["duration_s"] - df["ff_s"]).clip(lower=0)
    return df


def mark_heads(df):
    """Flag bottleneck heads and the length of the queue behind each one."""
    out = []
    for (direction, _, _), g in df.groupby(["direction", "date", "bin"]):
        g = g.sort_values(["seg_order", "timestamp"]).copy()
        cong = dict(zip(g.seg_order, g.congested))
        last_order = len(config.segments(direction))
        heads, queue = [], []
        for order in g.seg_order:
            downstream = False if order == last_order else cong.get(order + 1)
            if cong[order] and downstream is None:
                heads.append(pd.NA)
                queue.append(0)
                continue
            is_head = cong[order] and not downstream
            q = 0
            if is_head:
                while cong.get(order - q, False):
                    q += 1
            heads.append(is_head)
            queue.append(q)
        g["is_head"], g["queue_segments"] = pd.array(heads, dtype="boolean"), queue
        out.append(g)
    return pd.concat(out)


def plot_heatmap(ax, pivot, names, title):
    im = ax.imshow(pivot.values, aspect="auto", origin="lower", cmap="RdYlGn",
                   vmin=0, vmax=45, interpolation="nearest")
    ax.set_yticks(range(len(names)))
    ax.set_yticklabels(names, fontsize=7)
    step = max(1, len(pivot.columns) // 12)
    ax.set_xticks(range(0, len(pivot.columns), step))
    ax.set_xticklabels(pivot.columns[::step], rotation=45, fontsize=7)
    ax.set_title(title, fontsize=9)
    return im


def segment_names(df, direction):
    s = df[df.direction == direction].drop_duplicates("seg_order").sort_values("seg_order")
    return [f"{o}. {n}" for o, n in zip(s.seg_order, s.segment)]


def heatmaps(df):
    paths = {}
    for d in sorted(df.direction.unique()):
        dd = df[df.direction == d]
        names = segment_names(df, d)
        workdays = dd[dd.weekday]
        if not workdays.empty:
            typical = workdays.pivot_table(index="seg_order", columns="bin",
                                          values="speed_kmph", aggfunc="median")
            fig, ax = plt.subplots(figsize=(12, 4))
            im = plot_heatmap(ax, typical, segment_names(workdays, d),
                              f"Typical workday speed (median), {DIR_LABEL.get(d, d)}  "
                              "(travel direction: bottom -> top)")
            fig.colorbar(im, ax=ax, label="km/h")
            fig.tight_layout()
            paths[f"heatmap_{d}"] = os.path.join(config.OUTPUT_DIR, f"heatmap_{d}.png")
            fig.savefig(paths[f"heatmap_{d}"], dpi=130)
            plt.close(fig)

        dates = sorted(dd.date.unique())
        fig, axes = plt.subplots(len(dates), 1, figsize=(12, 2.2 * len(dates)), squeeze=False)
        for ax, day in zip(axes[:, 0], dates):
            p = dd[dd.date == day].pivot_table(index="seg_order", columns="bin",
                                               values="speed_kmph", aggfunc="median")
            plot_heatmap(ax, p, names, f"{day:%a %d %b}")
        fig.tight_layout()
        paths[f"daily_{d}"] = os.path.join(config.OUTPUT_DIR, f"daily_{d}.png")
        fig.savefig(paths[f"daily_{d}"], dpi=110)
        plt.close(fig)
    return paths


def scheduled_samples(df):
    start, end = f"{config.COLLECT_START_HOUR:02d}:00", f"{config.COLLECT_END_HOUR:02d}:00"
    return df[df.bin.ge(start) & df.bin.lt(end)].sort_values("timestamp").drop_duplicates(
        ["direction", "seg_order", "date", "bin"], keep="last")


def slots_per_day():
    return len(range(config.COLLECT_START_HOUR * 60, config.COLLECT_END_HOUR * 60, config.INTERVAL_MINUTES))


def ranking(df):
    rows = []
    weekdays = df[df.weekday]
    n_days = max(1, weekdays.date.nunique())
    step = pd.Timedelta(minutes=config.INTERVAL_MINUTES)
    scheduled_minutes = slots_per_day() * config.INTERVAL_MINUTES
    weekdays = scheduled_samples(weekdays)
    for (d, order, name), g in weekdays.groupby(["direction", "seg_order", "segment"]):
        head_samples = g[g.is_head.fillna(False)]
        episodes_by_period = {"Morning": [], "Afternoon/evening": []}
        for _, day in head_samples.groupby("date"):
            slots = day.timestamp.dt.floor(step)
            # A single absent or uncongested interval can sit inside a sustained episode.
            groups = slots.diff().gt(2 * step).cumsum()
            for _, episode in day.groupby(groups):
                if len(episode) >= config.MIN_EPISODE_SAMPLES:
                    period = "Morning" if episode.bin.iloc[0] < "12:00" else "Afternoon/evening"
                    episodes_by_period[period].append(episode)
        for period, episodes in episodes_by_period.items():
            if not episodes:
                continue
            heads = pd.concat(episodes)
            onsets = sorted(episode.bin.iloc[0] for episode in episodes)
            ends = sorted(episode.bin.iloc[-1] for episode in episodes)
            typical_delay = g[g.bin.isin(heads.bin)].groupby("bin").delay_s.median()
            rows.append({
                "direction": d,
                "segment": f"{order}. {name}",
                "period": period,
                "head_min_per_day": len(heads) / g.is_head.count() * scheduled_minutes,
                "days_active": f"{heads.date.nunique()}/{n_days}",
                "typical_onset": onsets[len(onsets) // 2],
                "typical_clearance": ends[len(ends) // 2],
                "max_queue_segments": int(heads.queue_segments.max()),
                "peak_delay_min": typical_delay.max() / 60,
                "peak_at": typical_delay.idxmax(),
                "at_corridor_end": order == len(config.segments(d)),
            })
    return pd.DataFrame(rows).sort_values("head_min_per_day", ascending=False) if rows else pd.DataFrame()


def report(df, rank, paths):
    days = sorted(df.date.unique())
    lines = [
        "# ORR bottleneck report (Silk Board - KR Puram)",
        "",
        f"Data: {len(days)} days ({days[0]} to {days[-1]}), "
        f"{df.weekday.groupby(df.date).first().sum()} workdays, "
        f"{config.INTERVAL_MINUTES}-minute samples. Congested = below {config.CONGESTED_KMPH:.0f} km/h.",
        "",
        holiday_summary(days),
        "",
        "## Ranked bottleneck heads (workdays)",
        "",
        "A head is where the queue starts: the segment is congested but the next one downstream is not.",
        f"An episode needs at least {config.MIN_EPISODE_SAMPLES} head samples. Gaps of up to one "
        "sample are joined. Episodes are ranked by their start time, before noon or from noon onward.",
        "",
        "| Rank | Direction | Segment | Period | Estimated head time (min/day) | Days | Onset | Clearance "
        "| Longest queue (segments) | Peak delay per traveller | Peak at |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for i, r in enumerate(rank.itertuples(), 1):
        seg = r.segment + (" *" if r.at_corridor_end else "")
        lines.append(
            f"| {i} | {DIR_LABEL.get(r.direction, r.direction)} | {seg} | {r.period} | {r.head_min_per_day:.0f} "
            f"| {r.days_active} | {r.typical_onset} | {r.typical_clearance} "
            f"| {r.max_queue_segments} | {r.peak_delay_min:.1f} min | {r.peak_at} |"
        )
    if rank.empty:
        lines.append("| - | - | No bottleneck episodes met the minimum sample count | | | | | | | | |")
    samples = scheduled_samples(df)
    expected = ((days[-1] - days[0]).days + 1) * slots_per_day()
    coverage = samples.groupby(["direction", "seg_order"]).size()
    names = df.drop_duplicates(["direction", "seg_order"]).set_index(["direction", "seg_order"])["segment"]
    covered = []
    for direction in config.DIRECTIONS:
        for order, configured_name, _, _ in config.segments(direction):
            name = names.get((direction, order), configured_name)
            received = coverage.get((direction, order), 0)
            share = f"{received / expected:.1%}" if expected else "—"
            covered.append(f"| {direction} | {order}. {name} | {received} | {expected} | {share} |")
    lines += [
        "",
        "\\* Last segment of the corridor. The real cause may be just beyond the study area "
        "(e.g. the junction itself); extend the corridor or add the cross streets to confirm.",
        "",
        "## Sample coverage",
        "",
        "Expected samples follow the configured collection window on every date spanned by the file. "
        "For congested segments with no downstream sample, head status is unknown. Estimated head time scales the "
        "share of classified samples in each period's episodes to one scheduled day.",
        "",
        "| Direction | Segment | Received | Expected | Coverage |",
        "|---|---|---|---|---|",
        *covered,
        "",
        "## How to read this",
        "",
        "- **Long head time + long queue**: a recurring capacity bottleneck. Look at what changes "
        "at that location: lane drop, merge, U-turn, bus stop, signal.",
        "- **Head on only some days**: check the daily heatmaps for incidents, rain, events or roadwork.",
        "- **Queue reaching an upstream junction**: spillback. Fixing the head clears the whole queue.",
        "",
        "## Charts",
        "",
    ]
    lines += [f"![{k}]({os.path.basename(v)})" for k, v in sorted(paths.items())]
    path = os.path.join(config.OUTPUT_DIR, "bottleneck_report.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else config.DATA_FILE
    if not os.path.exists(src):
        sys.exit(f"No data at {src}. Run collector.py or demo_data.py first.")
    df = mark_heads(load(src))
    os.makedirs(config.OUTPUT_DIR, exist_ok=True)
    paths = heatmaps(df)
    rank = ranking(df)
    path = report(df, rank, paths)
    print(rank.to_string(index=False) if not rank.empty else "No bottleneck heads found.")
    print(f"\nReport: {path}")


if __name__ == "__main__":
    main()
