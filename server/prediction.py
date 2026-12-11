"""
Code for prediction (temperature, light (lux) and turbidity, at each
depth, 6 diferent predictions in total)

It doesn't save predictions, new one every refresh of webpage. 

Short prediction (predict_all):
    What values are gonna be in 10 minutes. 
    Statistical prediction, simple linear regression (least squares) 
    Fits a straight line through the raw data of last 20min, and extrapolates it to 10min ahead. 
     

Long prediction (predict_all_adaptive) 
    What values are gonna be in 24h. 
    Takes ALL samples in that session. (gap of more than 2 hours = out of water = new session)
    Looks at how the values were at the same time of day, one day before
    the time we predict, and checks if the last 3 hours are higher or lower
    than the same 3 hours yesterday. Prediction = yesterday's value
    + half of that difference.


More than 24h of data --> short and long prediction
Less than 24h of data --> only short prediction + message of not enough data for longer pred. 
"""

#libraries:
import pandas as pd #reads csv file
import numpy as np #does maths, in this case we use it to fit the line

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


# Method "daily_pattern" (a day or more of data)
DAILY_PATTERN_MIN_HOURS = 24       # history needed before this method is used
SEASON_MINUTES = 24 * 60           # length of the repeating cycle (one day)
BUCKET_MINUTES = 10                # raw samples are averaged into buckets this long
RECENT_COMPARE_MINUTES = 180       # "how is today running vs yesterday" looks this far back
MIN_COMPARE_PAIRS = 3              # need at least this many today-vs-yesterday bucket pairs
OFFSET_WEIGHT = 0.5                # how much of today-vs-yesterday difference carries forward
                                   # (0 = ignore it, 1 = assume it fully persists)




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
    """Daily-pattern prediction for one (sensor, depth). Called only when the
    deployment has enough data (see predict_all_adaptive)."""
    empty = {"value": None, "method": None, "horizon_minutes": None,
             "history_hours": 0.0, "n_samples": len(depth_df)}
    if len(depth_df) < 2:
        return empty

    history_minutes = (depth_df["timestamp"].max() - depth_df["timestamp"].min()
                       ).total_seconds() / 60.0
    history_hours = round(history_minutes / 60.0, 2)

    result = predict_daily_pattern(depth_df, sensor, LONG_HORIZON_MINUTES)
    if result is None:  # not enough day-over-day overlap
        return {**empty, "history_hours": history_hours}

    value, horizon, n_samples = result
    lower = LOWER_BOUNDS.get(sensor)
    if lower is not None:
        value = max(value, lower)

    return {"value": round(value, 2), "method": "daily_pattern",
            "horizon_minutes": round(horizon), "history_hours": history_hours,
            "n_samples": n_samples}


def predict_all_adaptive(df=None):
    """
    Long prediction (24 h ahead). First checks how much data the current
    deployment has: with less than DAILY_PATTERN_MIN_HOURS it does not predict
    (all values None); otherwise it runs the daily pattern for the 6 combinations.
    Returns {depth: {sensor: {"value", "method", "horizon_minutes",
                              "history_hours", "n_samples"}}}
    """
    if df is None:
        df = load_data()
    deployment = current_deployment_only(df)

    history_minutes = (deployment["timestamp"].max() - deployment["timestamp"].min()
                       ).total_seconds() / 60.0
    history_hours = round(history_minutes / 60.0, 2)
    enough_data = history_minutes >= DAILY_PATTERN_MIN_HOURS * 60

    predictions = {depth: {} for depth in DEPTHS}
    for depth in DEPTHS:
        for sensor in SENSOR_COLUMNS:
            depth_df = get_depth_data(deployment, sensor, depth)
            if enough_data:
                predictions[depth][sensor] = predict_one(depth_df, sensor)
            else:
                predictions[depth][sensor] = {"value": None, "method": None,
                    "horizon_minutes": None, "history_hours": history_hours,
                    "n_samples": len(depth_df)}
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
