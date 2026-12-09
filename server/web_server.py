import pandas as pd
from datetime import timedelta

from flask import Flask, render_template
from ai_bridge import get_ai_conclusions

app = Flask(__name__)
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent        # carpeta server/
DATA_FILE = BASE_DIR.parent / "data" / "nemo_fake_data.csv"   # water readings written by laptop_server.py
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)

TEMP_RANGE = (-5, 40)   # temperaturas aceptadas en °C (ajustar con Jakob)


def load_readings():
    """
    Reads the data file, cleans it, and returns it as a DataFrame,
    ready to be used by the table, the graphs and the map.
    """
    columns = ["created_at", "depth_m", "temperature", "light", "turbidity", "gps_lat", "gps_lon"]

    try:
        df = pd.read_csv(DATA_FILE, header=None,
                         names=["date", "time", "hub", "temp", "light", "turbidity", "gps_lat", "gps_lon"],
                         on_bad_lines="skip")
    except (pd.errors.EmptyDataError, FileNotFoundError):
        return pd.DataFrame(columns=columns)   # empty or missing file: no data yet

    # 1. Number columns to numbers (garbage text becomes NaN)
    for col in ["hub", "temp", "light", "turbidity", "gps_lat", "gps_lon"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    # 2. Combine "date" and "time" into a real datetime (invalid becomes NaT)
    df["created_at"] = pd.to_datetime(df["date"].astype(str) + " " + df["time"].astype(str),
                                      errors="coerce")

    # 3. Drop incomplete rows (GPS is allowed to be empty)
    df = df.dropna(subset=["created_at", "hub", "temp", "light", "turbidity"])

    # 4. Drop impossible values
    df = df[df["temp"].between(*TEMP_RANGE) & (df["light"] >= 0) & (df["turbidity"] >= 0)]

    # Convert hub number into depth in meters: hub 1 = 2m, hub 2 = 4m
    df["depth_m"] = df["hub"].map({1: 2, 2: 4})
    df = df.dropna(subset=["depth_m"])

    # Keep only the columns we care about, with their final names
    df = df[["created_at", "depth_m", "temp", "light", "turbidity", "gps_lat", "gps_lon"]]
    df = df.rename(columns={"temp": "temperature"})

    # Sort by date, oldest to newest
    df = df.sort_values("created_at").reset_index(drop=True)

    return df


MAX_GAP = timedelta(hours=2)   # max difference accepted for "24h ago" and "48h ago"


def get_table_readings(df, depth_m):
    """
    For a given depth, returns 3 readings (or None for any that don't exist yet):
    - the most recent one
    - the one closest to 24 hours before it
    - the one closest to 48 hours before it
    """
    depth_df = df[df["depth_m"] == depth_m].sort_values("created_at")

    if depth_df.empty:
        return {"current": None, "24h_ago": None, "48h_ago": None}

    latest = depth_df.iloc[-1]
    latest_time = latest["created_at"]

    def closest_to(target_time):
        time_diffs = (depth_df["created_at"] - target_time).abs()
        closest_index = time_diffs.idxmin()
        if time_diffs[closest_index] > MAX_GAP:
            return None
        return depth_df.loc[closest_index]

    return {
        "current": latest,
        "24h_ago": closest_to(latest_time - timedelta(hours=24)),
        "48h_ago": closest_to(latest_time - timedelta(hours=48)),
    }


def get_last_20_minutes(df, depth_m):
    """
    Returns only the readings from the last 20 minutes of data,
    for a given depth, based on that depth's most recent reading.
    """
    depth_df = df[df["depth_m"] == depth_m].sort_values("created_at")

    if depth_df.empty:
        return depth_df

    latest_time = depth_df["created_at"].max()
    cutoff_time = latest_time - timedelta(minutes=20)

    return depth_df[depth_df["created_at"] >= cutoff_time]


def calculate_change(last_20_min_df, column):
    """
    Returns the change in a column (e.g. "temperature", "light" or "turbidity")
    between the oldest and the newest reading in the given data.
    """
    if last_20_min_df.empty or len(last_20_min_df) < 2:
        return None

    first_value = last_20_min_df.iloc[0][column]
    last_value = last_20_min_df.iloc[-1][column]

    return round(last_value - first_value, 2)


def get_last_position(df):
    """
    Returns the most recent valid GPS position as {"lat", "lon", "time"},
    or None if there is no valid GPS data yet.
    """
    gps_df = df.dropna(subset=["gps_lat", "gps_lon"])
    gps_df = gps_df[gps_df["gps_lat"].between(-90, 90) & gps_df["gps_lon"].between(-180, 180)]
    gps_df = gps_df[~((gps_df["gps_lat"] == 0) & (gps_df["gps_lon"] == 0))]   # (0, 0) = no GPS fix

    if gps_df.empty:
        return None

    last = gps_df.sort_values("created_at").iloc[-1]
    return {
        "lat": float(last["gps_lat"]),
        "lon": float(last["gps_lon"]),
        "time": str(last["created_at"]),
    }


import matplotlib
matplotlib.use("Agg")  # Needed so matplotlib works without a screen (just saves images)
import matplotlib.pyplot as plt
import matplotlib.dates as mdates


def generate_graph(df, column, filename, y_label):
    """
    Creates a line graph comparing the last 20 minutes of data
    at 2m and 4m for a given column (e.g. "temperature", "light" or "turbidity"),
    and saves it as an image inside the static folder.
    """
    last_20_2m = get_last_20_minutes(df, 2)
    last_20_4m = get_last_20_minutes(df, 4)

    fig, ax = plt.subplots(figsize=(8, 4.5))

    if not last_20_2m.empty:
        ax.plot(last_20_2m["created_at"], last_20_2m[column],
                marker="o", markersize=4, linewidth=1.5, label="2 meters")

    if not last_20_4m.empty:
        ax.plot(last_20_4m["created_at"], last_20_4m[column],
                marker="o", markersize=4, linewidth=1.5, label="4 meters")

    ax.set_xlabel("Time")
    ax.set_ylabel(y_label)
    ax.grid(True, alpha=0.3)
    ax.legend()
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.tick_params(axis="x", rotation=45)
    fig.tight_layout()

    fig.savefig(STATIC_DIR / filename, dpi=150)
    plt.close(fig)


@app.route("/")
def dashboard():
    data = load_readings()
    table_2m = get_table_readings(data, 2)
    table_4m = get_table_readings(data, 4)

    # Generate the three graphs
    generate_graph(data, "temperature", "temp_graph.png", "Temperature (°C)")
    generate_graph(data, "light", "light_graph.png", "Light (lux)")
    generate_graph(data, "turbidity", "turbidity_graph.png", "Turbidity (NTU)")

    # Calculate the change sentences
    last_20_2m = get_last_20_minutes(data, 2)
    last_20_4m = get_last_20_minutes(data, 4)

    changes = {
        "temp_2m": calculate_change(last_20_2m, "temperature"),
        "temp_4m": calculate_change(last_20_4m, "temperature"),
        "light_2m": calculate_change(last_20_2m, "light"),
        "light_4m": calculate_change(last_20_4m, "light"),
        "turb_2m": calculate_change(last_20_2m, "turbidity"),
        "turb_4m": calculate_change(last_20_4m, "turbidity"),
    }

    # Function 3: AI predictions
    ai = get_ai_conclusions(data.to_dict("records"))

    # Last known GPS position, for the map
    position = get_last_position(data)

    return render_template(
        "index.html",
        table_2m=table_2m,
        table_4m=table_4m,
        changes=changes,
        ai=ai,
        position=position,
    )


if __name__ == "__main__":
    app.run(debug=True)