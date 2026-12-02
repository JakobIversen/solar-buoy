"""
predict.py
Statistical prediction of temperature, light (lux) and turbidity, at each
depth, 10 minutes ahead. One independent model per (sensor, depth) pair — 6 total.

Method: simple linear regression (least squares) fit through every raw
sample logged in the last WINDOW_MINUTES of the current session,
extrapolated forward to HORIZON_MINUTES. No training, no saved model —
just a line fit fresh each time it runs.

ADDED for longer deployments (several hours up to several days in the water):
predict_all_adaptive() looks at ALL samples since the current deployment
started and picks its method from how much data there is:
  - less than ~1 day of data -> "trend": same straight-line idea as above,
    but the window grows with the data and the horizon is capped.
  - 1 day or more            -> "daily_pattern": value at the same time of day
    one day before the target time, plus how much today is running above or
    below yesterday. A straight line cannot know about day and night.
predict_all() (the original 20-minute / 10-minute version) is unchanged.
"""


import pandas as pd
import numpy as np

DATA_FILE = "nemo_data.csv"
HUB_TO_DEPTH = {1: "2m", 2: "4m"}   
DEPTHS = ["2m", "4m"]
SENSOR_COLUMNS = ["temperature", "lux", "turbidity"]

WINDOW_MINUTES = 20   # how far back to look, within today's session
HORIZON_MINUTES = 10  # how far ahead to predict
SESSION_GAP_MINUTES = 5  # a gap bigger than this means "a previous day", not "this session"

# ---------------------------------------------------------------------
# SETTINGS for predict_all_adaptive() (longer deployments)
# ---------------------------------------------------------------------
LOWER_BOUNDS = {"lux": 0, "turbidity": 0}   # physically impossible to go below this

# A gap in the timestamps bigger than this means "the buoy was out of the
# water in between", so everything before the gap is an OLDER deployment.
DEPLOYMENT_GAP_MINUTES = 120

# How far ahead we WANT to predict. The script may shorten this when there is
# not enough data to justify it (the real value used is reported in the result).
LONG_HORIZON_MINUTES = 24 * 60

# Method "trend" (less than a day of data)
MIN_TREND_WINDOW_MINUTES = 20      # never fit on less than this
TREND_WINDOW_FRACTION = 0.25       # window = this share of the history so far...
MAX_TREND_WINDOW_MINUTES = 6 * 60  # ...but never more than this
MAX_HORIZON_FRACTION = 0.5         # predict at most this fraction of the window ahead
                                   # (window 20 min -> 10 min ahead, like predict_all)

# Method "daily_pattern" (a day or more of data)
DAILY_PATTERN_MIN_HOURS = 24       # history needed before this method is used
SEASON_MINUTES = 24 * 60           # length of the repeating cycle (one day)
BUCKET_MINUTES = 10                # raw samples are averaged into buckets this long
RECENT_COMPARE_MINUTES = 180       # "how is today running vs yesterday" looks this far back
MIN_COMPARE_PAIRS = 3              # need at least this many today-vs-yesterday bucket pairs
OFFSET_WEIGHT = 0.5                # how much of today-vs-yesterday difference carries forward
                                   # (0 = ignore it, 1 = assume it fully persists)


# JAKOB UPDATE

def load_data(data_file=DATA_FILE):
    df = pd.read_csv(data_file, header=None,
                      names=["date", "time", "hub", "temperature", "lux", "turbidity", "gps_lat", "gps_lon"])
    # Rows without a GPS fix have no date/time; they become NaT and are dropped
    df["timestamp"] = pd.to_datetime(df["date"].astype(str) + " " + df["time"].astype(str), errors="coerce")
    df = df.dropna(subset=["timestamp"])
    df["depth"] = df["hub"].map(HUB_TO_DEPTH)
    return df.drop(columns=["date", "time", "hub"])


def current_session_only(df):
    
    #Keep only rows from today's session: find the last big gap in timestamps
    #and return everything after it. Stops yesterday's data leaking into
    #today's window, since sessions are ~23 hours apart.
    
    df = df.sort_values("timestamp")
    gaps = df["timestamp"].diff().dt.total_seconds() / 60.0
    session_start_idx = gaps[gaps > SESSION_GAP_MINUTES].index.max()
    if pd.isna(session_start_idx):
        return df  # no big gap found — it's all one session
    return df.loc[session_start_idx:]


def get_recent_window(session_df, sensor_column, depth, window_minutes=WINDOW_MINUTES):
    """Elapsed-minutes-before-now and sensor values for one depth, last `window_minutes`."""
    depth_df = session_df[session_df["depth"] == depth]
    now = depth_df["timestamp"].max()
    cutoff = now - pd.Timedelta(minutes=window_minutes)
    recent = depth_df[depth_df["timestamp"] >= cutoff]

    elapsed_minutes = (recent["timestamp"] - now).dt.total_seconds() / 60.0
    values = recent[sensor_column].to_numpy()
    return elapsed_minutes.to_numpy(), values

def fit_and_predict(elapsed_minutes, values, horizon_minutes=HORIZON_MINUTES, lower_bound=None):
    """Fit a straight line (least squares) through recent samples and extrapolate forward."""
    if len(elapsed_minutes) < 2:
        return None  # not enough data yet to fit a line

    slope, intercept = np.polyfit(elapsed_minutes, values, deg=1)
    predicted_value = slope * horizon_minutes + intercept

    if lower_bound is not None:
        predicted_value = max(predicted_value, lower_bound)

    return round(float(predicted_value), 2)

"""
def fit_and_predict(elapsed_minutes, values, horizon_minutes=HORIZON_MINUTES):
    #Fit a straight line (least squares) through recent samples and extrapolate forward.
    if len(elapsed_minutes) < 2:
        return None  # not enough data yet to fit a line

    slope, intercept = np.polyfit(elapsed_minutes, values, deg=1)
    predicted_value = slope * horizon_minutes + intercept
    return round(float(predicted_value), 2)
"""

def predict_all(df=None):
    """Run all 6 (sensor, depth) predictions independently."""
    if df is None:
        df = load_data()
    session_df = current_session_only(df)

    predictions = {depth: {} for depth in DEPTHS}
    for depth in DEPTHS:
        for sensor in SENSOR_COLUMNS:
            elapsed, values = get_recent_window(session_df, sensor, depth)
            lower_bound = 0 if sensor in ("lux", "turbidity") else None   # lux/turbidity can't be negative; temperature can
            predictions[depth][sensor] = fit_and_predict(elapsed, values, lower_bound=lower_bound)
            #predictions[depth][sensor] = fit_and_predict(elapsed, values) 

    return predictions

# =====================================================================
# ADDED: adaptive prediction for longer deployments
# =====================================================================

def current_deployment_only(df):
    """
    Keep only the current deployment: find the last big gap in the timestamps
    (DEPLOYMENT_GAP_MINUTES) and return everything after it. Same idea as
    current_session_only, with a much bigger gap.
    """
    df = df.sort_values("timestamp").reset_index(drop=True)
    gaps = df["timestamp"].diff().dt.total_seconds() / 60.0
    big_gaps = gaps[gaps > DEPLOYMENT_GAP_MINUTES]
    if big_gaps.empty:
        return df  # no big gap: it is all one deployment
    return df.loc[big_gaps.index.max():]


def get_depth_data(deployment_df, sensor, depth):
    """Rows of one depth with a valid value for this sensor, oldest first."""
    depth_df = deployment_df[deployment_df["depth"] == depth]
    depth_df = depth_df.dropna(subset=[sensor]).sort_values("timestamp")
    return depth_df[["timestamp", sensor]]


def predict_trend(depth_df, sensor, history_minutes, horizon_minutes):
    """
    Method "trend": straight line through the recent window, extrapolated
    forward. The window is a share of the history (grows with the data) and the
    horizon is capped to a fraction of the window.
    Returns (value, effective_horizon_minutes, n_samples) or None.
    """
    now = depth_df["timestamp"].max()

    window = history_minutes * TREND_WINDOW_FRACTION
    window = min(max(window, MIN_TREND_WINDOW_MINUTES), MAX_TREND_WINDOW_MINUTES)

    cutoff = now - pd.Timedelta(minutes=window)
    recent = depth_df[depth_df["timestamp"] >= cutoff]

    elapsed = ((recent["timestamp"] - now).dt.total_seconds() / 60.0).to_numpy()
    values = recent[sensor].to_numpy()

    if len(elapsed) < 2 or np.ptp(elapsed) == 0:
        return None  # not enough data to fit a line

    # Never predict further ahead than a fraction of the data we fitted on
    span_used = min(window, history_minutes)
    effective_horizon = min(horizon_minutes, MAX_HORIZON_FRACTION * span_used)

    slope, intercept = np.polyfit(elapsed, values, deg=1)
    value = slope * effective_horizon + intercept
    return float(value), float(effective_horizon), len(elapsed)


def predict_daily_pattern(depth_df, sensor, horizon_minutes):
    """
    Method "daily_pattern":
        prediction = value one day before the target time
                     + OFFSET_WEIGHT * (how much recent values differ from the
                                        same times one day earlier)
    Returns (value, effective_horizon_minutes, n_samples) or None.
    """
    series = depth_df.set_index("timestamp")[sensor]

    # Average raw samples into regular buckets, lightly smoothed to tame noise
    buckets = series.resample(f"{BUCKET_MINUTES}min").mean()
    buckets = buckets.rolling(3, center=True, min_periods=1).mean()

    valid = buckets.dropna()
    if valid.empty:
        return None
    bucket = pd.Timedelta(minutes=BUCKET_MINUTES)
    season = pd.Timedelta(minutes=SEASON_MINUTES)
    now_b = valid.index[-1]

    # One-day cycle: cannot look further ahead than one cycle
    horizon = min(horizon_minutes, SEASON_MINUTES)
    steps = int(round(horizon / BUCKET_MINUTES))
    target = now_b + steps * bucket
    source = target - season          # same time of day, one day earlier

    baseline = buckets.get(source, np.nan)
    if pd.isna(baseline):
        return None

    # How is "now" running compared with the same times yesterday?
    diffs = []
    for k in range(int(RECENT_COMPARE_MINUTES // BUCKET_MINUTES) + 1):
        t = now_b - k * bucket
        today, yesterday = buckets.get(t, np.nan), buckets.get(t - season, np.nan)
        if not (pd.isna(today) or pd.isna(yesterday)):
            diffs.append(today - yesterday)
    if len(diffs) < MIN_COMPARE_PAIRS:
        return None

    offset = float(np.mean(diffs))
    value = baseline + OFFSET_WEIGHT * offset
    return float(value), float(steps * BUCKET_MINUTES), len(series)


def predict_one(depth_df, sensor):
    """Choose the method for this (sensor, depth) and return a result dict."""
    empty = {"value": None, "method": None, "horizon_minutes": None,
             "history_hours": 0.0, "n_samples": len(depth_df)}
    if len(depth_df) < 2:
        return empty

    history_minutes = (depth_df["timestamp"].max() - depth_df["timestamp"].min()
                       ).total_seconds() / 60.0
    history_hours = round(history_minutes / 60.0, 2)

    result, method = None, None
    if history_minutes >= DAILY_PATTERN_MIN_HOURS * 60:
        result = predict_daily_pattern(depth_df, sensor, LONG_HORIZON_MINUTES)
        method = "daily_pattern"
    if result is None:  # short history, or not enough day-over-day overlap
        result = predict_trend(depth_df, sensor, history_minutes, LONG_HORIZON_MINUTES)
        method = "trend"
    if result is None:
        return {**empty, "history_hours": history_hours}

    value, horizon, n_samples = result
    lower = LOWER_BOUNDS.get(sensor)
    if lower is not None:
        value = max(value, lower)

    return {"value": round(value, 2), "method": method,
            "horizon_minutes": round(horizon), "history_hours": history_hours,
            "n_samples": n_samples}


def predict_all_adaptive(df=None):
    """
    Like predict_all, but for deployments of any length (1 hour to several days).
    Returns {depth: {sensor: {"value", "method", "horizon_minutes",
                              "history_hours", "n_samples"}}}
    """
    if df is None:
        df = load_data()
    deployment = current_deployment_only(df)

    predictions = {depth: {} for depth in DEPTHS}
    for depth in DEPTHS:
        for sensor in SENSOR_COLUMNS:
            depth_df = get_depth_data(deployment, sensor, depth)
            predictions[depth][sensor] = predict_one(depth_df, sensor)
    return predictions


def format_horizon(minutes):
    if minutes is None:
        return "-"
    return f"{minutes} min" if minutes < 120 else f"{minutes / 60:.1f} h"


#this part only to test here
if __name__ == "__main__":
    results = predict_all()
    for depth, sensor_predictions in results.items():
        print(f"--- {depth} ---")
        for sensor, predicted in sensor_predictions.items():
            print(f"  {sensor}: predicted value {HORIZON_MINUTES} min from now = {predicted}")

    print()
    print("=== adaptive (predict_all_adaptive) ===")
    adaptive = predict_all_adaptive()
    for depth, sensor_results in adaptive.items():
        print(f"--- {depth} ---")
        for sensor, r in sensor_results.items():
            if r["value"] is None:
                print(f"  {sensor}: no prediction yet (not enough data, "
                      f"{r['n_samples']} samples)")
            else:
                print(f"  {sensor}: {r['value']} in {format_horizon(r['horizon_minutes'])} "
                      f"[{r['method']}, {r['history_hours']} h of data]")
