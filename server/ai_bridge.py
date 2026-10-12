"""
ai_bridge.py
Adapter between the web page and prediction.py.

The web page uses the agreed contract:
    input : list of dictionaries (one per reading)
    output: {"summary": "text..."}

prediction.py works with a DataFrame and returns numbers per depth/sensor.
This file converts between the two, so prediction.py needs no changes.
"""
import traceback

import pandas as pd

from prediction import predict_all, HORIZON_MINUTES

UNITS = {"temperature": "°C", "light": "lux", "turbidity": "NTU"}


def get_ai_conclusions(readings):
    try:
        df = pd.DataFrame(readings)
        if df.empty:
            return {"summary": "No data yet, so no prediction is available."}

        # Translate our column names to the ones prediction.py expects
        df = df.rename(columns={"created_at": "timestamp"})
        df["depth"] = df["depth_m"].map({2: "2m", 4: "4m"})

        predictions = predict_all(df)
    except Exception:
        traceback.print_exc()   # shows the real error in the terminal
        return {"summary": "Prediction not available right now."}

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
    return {"summary": summary}