import socket, csv, json, os, threading
from pathlib import Path
from datetime import datetime, timezone

HOST = "0.0.0.0"      # listen on all network interfaces
PORT = 5005           # must match LAPTOP_PORT in BRAIN_modbus.py
CSV_FILE = Path(__file__).resolve().parent.parent / "data" / "nemo_data.csv"  # solar-buoy/data/nemo_data.csv
# No header row: prediction.py and web_server.py read the file with header=None.
# date/time = GPS time (converted to laptop local time). Left empty when the Brain has no GPS fix.
FIELDS = ["date", "time", "hub", "temp_c", "lux", "turbidity", "gps_lat", "gps_lon"]

DISCOVER_MSG = b"NEMO_DISCOVER"   # must match BRAIN_modbus.py
DISCOVER_REPLY = b"NEMO_LAPTOP"


def discovery_responder():
    """Answers the Brain's UDP broadcast so it can find this laptop without a hard-coded IP."""
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    udp.bind((HOST, PORT))
    while True:
        data, addr = udp.recvfrom(64)
        if data.strip() == DISCOVER_MSG:
            udp.sendto(DISCOVER_REPLY, addr)
            print("Discovery request from", addr[0], "- replied")


threading.Thread(target=discovery_responder, daemon=True).start()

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
    conn.settimeout(300)  # no data for 5 min (Brain lost power/Wi-Fi) -> drop it so the Brain can reconnect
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
                stamp = gps_timestamp(rec)
                if stamp is None:
                    print("WARNING: no GPS fix, date/time left empty")
                row = {
                    "date": stamp.strftime("%Y-%m-%d") if stamp else None,
                    "time": stamp.strftime("%H:%M:%S") if stamp else None,
                    "hub": rec.get("hub"),
                    "temp_c": rec.get("temp_c"),
                    "lux": rec.get("lux"),
                    "turbidity": rec.get("turbidity"),
                    "gps_lat": rec.get("gps_lat"),
                    "gps_lon": rec.get("gps_lon"),
                }
                writer.writerow(row)
                csv_out.flush()
                print(row)
        except (ConnectionError, OSError) as e:
            print("connection error:", e)
    print("Brain disconnected, waiting for reconnect")
