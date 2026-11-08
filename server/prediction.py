"""
predict.py
Statistical (not ML) prediction of temperature and light, at each depth,
10 minutes ahead. One independent model per (sensor, depth) pair — 4 total.

Method: simple linear regression (least squares) fit through every raw
sample logged in the last WINDOW_MINUTES of the current session,
extrapolated forward to HORIZON_MINUTES. No training, no saved model —
just a line fit fresh each time it runs.
"""
#from pathlib import Path #my code is not using this rn

import pandas as pd
import numpy as np

DATA_FILE = "nemo_data.csv"
HUB_TO_DEPTH = {1: "2m", 2: "4m"}   # from Jakub's schema
DEPTHS = ["2m", "4m"]
SENSOR_COLUMNS = ["temperature", "light", "turbidity"]

WINDOW_MINUTES = 20   # how far back to look, within today's session
HORIZON_MINUTES = 10  # how far ahead to predict
SESSION_GAP_MINUTES = 5  # a gap bigger than this means "a previous day", not "this session"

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
    """Run all 4 (sensor, depth) predictions independently."""
    if df is None:
        df = load_data()
    session_df = current_session_only(df)

    predictions = {depth: {} for depth in DEPTHS}
    for depth in DEPTHS:
        for sensor in SENSOR_COLUMNS:
            elapsed, values = get_recent_window(session_df, sensor, depth)
            lower_bound = 0 if sensor in ("light", "turbidity") else None   # light/turbidity can't be negative; temperature can
            predictions[depth][sensor] = fit_and_predict(elapsed, values, lower_bound=lower_bound)
            #predictions[depth][sensor] = fit_and_predict(elapsed, values) 

    return predictions

#this part only to test here
if __name__ == "__main__":
    results = predict_all()
    for depth, sensor_predictions in results.items():
        print(f"--- {depth} ---")
        for sensor, predicted in sensor_predictions.items():
            print(f"  {sensor}: predicted value {HORIZON_MINUTES} min from now = {predicted}")
