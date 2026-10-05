from pathlib import Path

import numpy as np
import pandas as pd

FIELDS = ["date", "time", "hub", "temp_c", "lux", "gps_lat", "gps_lon"]  # GPS filled in later
CSV_PATH = Path(__file__).parent / "nemo_data.csv"
DEPTH_M = {1: 2, 2: 4}  # hub number -> depth in metres


def load(path=CSV_PATH):
    df = pd.read_csv(path, header=None, names=FIELDS)
    df["timestamp"] = pd.to_datetime(df["date"] + " " + df["time"])
    return df


def clean(v):
    """NaN -> None (valid JSON), numbers -> rounded float."""
    return None if pd.isna(v) else round(float(v), 2)


def forecast_10min(df, col, method="linear", window_min=20, ahead_min=10):
    """Forecast per hub, ahead_min minutes forward, from the last window_min minutes."""
    end = df["timestamp"].max()
    win = df[df["timestamp"] > end - pd.Timedelta(minutes=window_min)]
    out = {}
    for hub, g in win.groupby("hub"):
        g = g.dropna(subset=[col])
        if method == "mean":
            if g.empty:
                continue
            pred = g[col].mean()
        else:
            if len(g) < 2:  # can't fit a line to one point
                continue
            t = (g["timestamp"] - end).dt.total_seconds() / 60
            slope, intercept = np.polyfit(t, g[col], 1)
            pred = intercept + slope * ahead_min
        out[int(hub)] = clean(pred)
    return out


def dashboard(df, window_min=20):
    """Everything the DORI page needs in one response."""
    end = df["timestamp"].max()

    # Raw data: latest sample per hub for each of the last 3 days (newest first)
    days = sorted(df["date"].unique())[-3:]
    latest = (df[df["date"].isin(days)].sort_values("timestamp")
              .groupby(["date", "hub"]).tail(1)
              .sort_values(["date", "hub"], ascending=[False, True]))
    raw = [{"date": r.date, "time": r.time, "hub": int(r.hub),
            "temp_c": clean(r.temp_c), "lux": clean(r.lux)} for r in latest.itertuples()]

    # Comparison: all samples in the last window_min minutes, plus change over that window
    win = df[df["timestamp"] > end - pd.Timedelta(minutes=window_min)].sort_values("timestamp")
    series, change = {}, {"temp_c": {}, "lux": {}}
    for hub, g in win.groupby("hub"):
        h = int(hub)
        series[h] = [{"min": round((ts - end).total_seconds() / 60, 2),
                      "temp_c": clean(t), "lux": clean(l)}
                     for ts, t, l in zip(g["timestamp"], g["temp_c"], g["lux"])]
        for col in change:
            vals = g[col].dropna()
            change[col][h] = clean(vals.iloc[-1] - vals.iloc[0]) if len(vals) else None

    return {
        "updated": end.strftime("%Y-%m-%d %H:%M:%S"),
        "depth_m": DEPTH_M,
        "window_min": window_min,
        "raw": raw,
        "series": series,
        "change": change,
        "prediction": {
            "temp_c": forecast_10min(df, "temp_c", "linear", window_min),
            "lux": forecast_10min(df, "lux", "mean", window_min),
        },
    }


def backtest(df, col, method, window_min=20, ahead_min=10):
    """Mean absolute error of a method, predicting ahead_min minutes forward at every sample."""
    errors = []
    for hub, g in df.groupby("hub"):
        g = g.set_index("timestamp").sort_index()
        for now in g.index:
            past = g[(g.index > now - pd.Timedelta(minutes=window_min)) & (g.index <= now)]
            future = g[g.index >= now + pd.Timedelta(minutes=ahead_min)]
            if len(past) < 2 or future.empty:
                continue
            actual = future[col].iloc[0]
            if method == "linear":
                t = (past.index - now).total_seconds() / 60
                s, i = np.polyfit(t, past[col], 1)
                pred = i + s * ahead_min
            elif method == "mean":
                pred = past[col].mean()
            else:  # persistence
                pred = past[col].iloc[-1]
            errors.append(abs(pred - actual))
    return round(float(np.mean(errors)), 3) if errors else None


if __name__ == "__main__":
    df = load()
    print("Temp in 10 min:", forecast_10min(df, "temp_c", "linear"))
    print("Lux in 10 min: ", forecast_10min(df, "lux", "mean"))
    for col in ["temp_c", "lux"]:
        for m in ["linear", "mean", "persistence"]:
            print(col, m, backtest(df, col, m))