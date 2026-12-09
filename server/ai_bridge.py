"""
ai_bridge.py
Adapter between the web page and prediction.py.

The web page gets a dictionary with:
    "summary"        : a sentence with the 10-minute predictions (fallback text)
    "predictions"    : the 10-minute numbers, {"2m": {"temperature": 22.9, ...}, "4m": {...}}
    "horizon_minutes": how many minutes ahead those predictions are
    "long"           : the adaptive predictions (method and horizon depend on how
                       much data the current deployment has), or None if they fail:
                       {"2m": {"temperature": {"value", "horizon_text", "method_label",
                                               "history_text", "n_samples"}, ...}, ...}

prediction.py works with a DataFrame and returns numbers per depth/sensor.
This file converts between the two, so prediction.py needs no changes.
Each prediction runs on its own: if one fails, the other is still shown.
"""
import traceback

import pandas as pd

import prediction
from prediction import predict_all, HORIZON_MINUTES

UNITS = {"temperature": "°C", "light": "lux", "turbidity": "NTU"}

# The website calls the light sensor "light", but prediction.py may call it "lux".
# We look at which name prediction.py uses and translate in both directions.
PRED_LIGHT = "lux" if "lux" in prediction.SENSOR_COLUMNS else "light"

METHOD_LABELS = {
    "trend": "Trend (straight line)",
    "daily_pattern": "Daily pattern (same time yesterday)",
}


def _site_name(sensor):
    """Sensor name as the website uses it."""
    return "light" if sensor == PRED_LIGHT else sensor


def _format_horizon(minutes):
    if minutes is None:
        return "-"
    return f"{minutes} min" if minutes < 120 else f"{minutes / 60:.1f} h"


def _prepare(readings):
    df = pd.DataFrame(readings)
    if df.empty:
        return None
    # Translate our column names to the ones prediction.py expects
    df = df.rename(columns={"created_at": "timestamp", "light": PRED_LIGHT})
    df["depth"] = df["depth_m"].map({2: "2m", 4: "4m"})
    return df


def _short_term(df):
    """The original prediction: 10 minutes ahead."""
    raw = predict_all(df)
    return {depth: {_site_name(s): v for s, v in sensors.items()}
            for depth, sensors in raw.items()}


def _long_term(df):
    """The adaptive prediction: method and horizon depend on the amount of data."""
    raw = prediction.predict_all_adaptive(df)
    result = {}
    for depth, sensors in raw.items():
        result[depth] = {}
        for sensor, r in sensors.items():
            result[depth][_site_name(sensor)] = {
                "value": r["value"],
                "horizon_text": _format_horizon(r["horizon_minutes"]),
                "method_label": METHOD_LABELS.get(r["method"], "-"),
                "history_text": f"{r['history_hours']} h",
                "history_hours": r["history_hours"],
                "n_samples": r["n_samples"],
                "is_24h": r["method"] == "daily_pattern" and r["value"] is not None,
            }
    return result


def get_ai_conclusions(readings):
    result = {"summary": "Prediction not available right now.",
              "predictions": None, "horizon_minutes": HORIZON_MINUTES, "long": None}

    try:
        df = _prepare(readings)
    except Exception:
        traceback.print_exc()
        return result
    if df is None:
        result["summary"] = "No data yet, so no prediction is available."
        return result

    try:
        result["predictions"] = _short_term(df)
    except Exception:
        traceback.print_exc()   # shows the real error in the terminal

    try:
        result["long"] = _long_term(df)
    except Exception:
        traceback.print_exc()

    if result["predictions"]:
        parts = []
        for depth, sensors in result["predictions"].items():
            values = []
            for sensor, value in sensors.items():
                if value is None:
                    values.append(f"{sensor}: not enough data yet")
                else:
                    values.append(f"{sensor}: {value} {UNITS.get(sensor, '')}".strip())
            parts.append(f"at {depth} — " + ", ".join(values))
        result["summary"] = (f"Predicted values {HORIZON_MINUTES} minutes from now: "
                             + "; ".join(parts) + ".")
    return result
