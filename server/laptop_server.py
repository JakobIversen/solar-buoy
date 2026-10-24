import socket, csv, json, os
from datetime import datetime, timezone

HOST = "0.0.0.0"      # listen on all network interfaces
PORT = 5005           # must match LAPTOP_PORT in BRAIN_modbus.py
CSV_FILE = "nemo_data.csv"
# No header row: prediction.py and web_server.py read the file with header=None.
# date/time = GPS time (converted to laptop local time) when the Brain has a fix, else laptop time.
# laptop_time = when the laptop received the reading, kept as a check. time_source = "gps" or "laptop".
FIELDS = ["date", "time", "hub", "temp_c", "lux", "turbidity", "gps_lat", "gps_lon", "laptop_time", "time_source"]
CLOCK_WARN_S = 120    # warn if GPS and laptop clocks disagree by more than this

csv_out = open(CSV_FILE, "a", newline="")
writer = csv.DictWriter(csv_out, fieldnames=FIELDS)


def gps_timestamp(rec):
    """GPS UTC date/time from the Brain -> naive local datetime, or None if missing/invalid."""
    try:
        utc = datetime.strptime(rec["gps_date"] + " " + rec["gps_time"], "%Y-%m-%d %H:%M:%S")
    except (KeyError, TypeError, ValueError):
        return None
    return utc.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)


server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind((HOST, PORT))
server.listen(1)
print(f"Listening on port {PORT}, saving to {os.path.abspath(CSV_FILE)}")

while True:
    conn, addr = server.accept()
    print("Brain connected from", addr[0])
    with conn, conn.makefile("r") as lines:
        try:
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    print("bad line skipped:", line)
                    continue
                laptop_now = datetime.now()  # time the laptop received the reading
                gps_now = gps_timestamp(rec)
                if gps_now is not None:
                    stamp, source = gps_now, "gps"
                    drift = abs((laptop_now - gps_now).total_seconds())
                    if drift > CLOCK_WARN_S:
                        print(f"WARNING: GPS and laptop clocks differ by {drift:.0f} s")
                else:
                    stamp, source = laptop_now, "laptop"
                row = {
                    "date": stamp.strftime("%Y-%m-%d"),
                    "time": stamp.strftime("%H:%M:%S"),
                    "hub": rec.get("hub"),
                    "temp_c": rec.get("temp_c"),
                    "lux": rec.get("lux"),
                    "turbidity": rec.get("turbidity"),
                    "gps_lat": rec.get("gps_lat"),
                    "gps_lon": rec.get("gps_lon"),
                    "laptop_time": laptop_now.strftime("%Y-%m-%d %H:%M:%S"),
                    "time_source": source,
                }
                writer.writerow(row)
                csv_out.flush()
                print(row)
        except (ConnectionError, OSError) as e:
            print("connection error:", e)
    print("Brain disconnected, waiting for reconnect")
