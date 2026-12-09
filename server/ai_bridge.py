"""
ai_bridge.py
Adapter between the web page and prediction.py.

The web page gets a dictionary with:
    "summary"        : a sentence with the predictions (fallback text)
    "predictions"    : the numbers, e.g. {"2m": {"temperature": 22.9, ...}, "4m": {...}}
    "horizon_minutes": how many minutes ahead the prediction is

prediction.py works with a DataFrame and returns numbers per depth/sensor.
This file converts between the two, so prediction.py needs no changes.
"""
import traceback

import pandas as pd

import prediction
from prediction import predict_all, HORIZON_MINUTES

UNITS = {"temperature": "°C", "light": "lux", "turbidity": "NTU"}

# The website calls the light sensor "light", but prediction.py may call it "lux".
# We look at which name prediction.py uses and translate in both directions.
PRED_LIGHT = "lux" if "lux" in prediction.SENSOR_COLUMNS else "light"


def get_ai_conclusions(readings):
    try:
        df = pd.DataFrame(readings)
        if df.empty:
            return {"summary": "No data yet, so no prediction is available.",
                    "predictions": None}

        # Translate our column names to the ones prediction.py expects
        df = df.rename(columns={"created_at": "timestamp", "light": PRED_LIGHT})
        df["depth"] = df["depth_m"].map({2: "2m", 4: "4m"})

        raw = predict_all(df)

        # Translate the sensor names back to the ones the website uses
        predictions = {
            depth: {("light" if sensor == PRED_LIGHT else sensor): value
                    for sensor, value in sensors.items()}
            for depth, sensors in raw.items()
        }
    except Exception:
        traceback.print_exc()   # shows the real error in the terminal
        return {"summary": "Prediction not available right now.",
                "predictions": None}

    parts = []
    for depth, sensors in predictions.items():
        values = []
        for sensor, value in sensors.items():
            if value is None:
                values.append(f"{sensor}: not enough data yet")
            else:
                values.append(f"{sensor}: {value} {UNITS.get(sensor, '')}".strip())
        parts.append(f"at {depth} — " + ", ".join(values))

    summary = f"Predicted values {HORIZON_MINUTES} minutes from now: " + "; ".join(parts) + "."

    return {
        "summary": summary,
        "predictions": predictions,
        "horizon_minutes": HORIZON_MINUTES,
    }