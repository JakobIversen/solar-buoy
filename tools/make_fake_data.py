"""
make_fake_data.py
Extends the real 2026-12-01 session (12:00:58 - 12:13:59) up to 13:00 with
predicted samples, and writes data/nemo_fake_data.csv (same format as
nemo_data.csv, no header).

How: step forward one sample at a time (same ~71 s interval as the real log).
At each step, prediction.py's own functions (get_recent_window +
fit_and_predict) fit a line through the last 20 minutes of data - real plus
already-predicted - and extrapolate to the next timestamp. A bit of noise,
sized from how much the real samples scatter around their line, is added so
the fake data does not look like a perfectly straight ruler line.

Run from the repo root:  python tools/make_fake_data.py
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
import prediction as p  # noqa: E402

SOURCE = ROOT / "data" / "nemo_data.csv"
OUTPUT = ROOT / "data" / "nemo_fake_data.csv"

SESSION_DATE = "2026-12-01"
END_TIME = pd.Timestamp("2026-12-01 13:00:00")
SEED = 42                      # fixed, so the file is the same every run
TURBIDITY_MAX = 3000.0         # the turbidity sensor saturates at 3000
GPS_JITTER = 0.000005          # small GPS wobble, like in the real log

DEPTH_TO_HUB = {d: h for h, d in p.HUB_TO_DEPTH.items()}


def residual_std(df, depth, sensor):
    """How much the real samples scatter around a straight line."""
    d = df[df["depth"] == depth]
    t = (d["timestamp"] - d["timestamp"].min()).dt.total_seconds().to_numpy() / 60.0
    v = d[sensor].to_numpy()
    slope, intercept = np.polyfit(t, v, 1)
    return float(np.std(v - (slope * t + intercept)))


def clean(sensor, value):
    if sensor == "temperature":
        # DS18B20 resolution is 1/16 degree -> values like 6.62, 6.69
        return round(round(value * 16) / 16, 2)
    if sensor == "lux":
        return round(max(value, 0.0), 2)
    return round(min(max(value, 0.0), TURBIDITY_MAX), 1)  # turbidity


def main():
    rng = np.random.default_rng(SEED)

    df = p.load_data(SOURCE)
    real = df[df["timestamp"].dt.strftime("%Y-%m-%d") == SESSION_DATE].copy()
    real = real.sort_values(["timestamp", "depth"]).reset_index(drop=True)

    times = real["timestamp"].drop_duplicates().sort_values()
    interval = times.diff().dt.total_seconds().median()           # ~71 s
    horizon_min = interval / 60.0

    noise = {(d, s): residual_std(real, d, s) for d in p.DEPTHS for s in p.SENSOR_COLUMNS}
    gps_lat, gps_lon = real["gps_lat"].mean(), real["gps_lon"].mean()

    data = real.copy()
    t = times.max()
    while True:
        t = t + pd.Timedelta(seconds=interval)
        if t > END_TIME:
            break
        lat = round(gps_lat + rng.normal(0, GPS_JITTER), 6)
        lon = round(gps_lon + rng.normal(0, GPS_JITTER), 7)
        new_rows = []
        for depth in p.DEPTHS:
            row = {"timestamp": t.floor("s"), "depth": depth, "gps_lat": lat, "gps_lon": lon}
            for sensor in p.SENSOR_COLUMNS:
                elapsed, values = p.get_recent_window(data, sensor, depth)
                pred = p.fit_and_predict(elapsed, values, horizon_minutes=horizon_min)
                row[sensor] = clean(sensor, pred + rng.normal(0, noise[(depth, sensor)]))
            new_rows.append(row)
        data = pd.concat([data, pd.DataFrame(new_rows)], ignore_index=True)

    out = data.sort_values(["timestamp", "depth"])
    out = pd.DataFrame({
        "date": out["timestamp"].dt.strftime("%Y-%m-%d"),
        "time": out["timestamp"].dt.strftime("%H:%M:%S"),
        "hub": out["depth"].map(DEPTH_TO_HUB),
        "temperature": out["temperature"],
        "lux": out["lux"],
        "turbidity": out["turbidity"],
        "gps_lat": out["gps_lat"],
        "gps_lon": out["gps_lon"],
    })
    out.to_csv(OUTPUT, header=False, index=False, lineterminator="\n")
    print(f"Wrote {len(out)} rows ({len(real)} real + {len(out) - len(real)} predicted) to {OUTPUT}")


if __name__ == "__main__":
    main()
