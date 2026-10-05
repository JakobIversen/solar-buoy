import socket, csv, json, os
from datetime import datetime

HOST = "0.0.0.0"      # listen on all network interfaces
PORT = 5005           # must match LAPTOP_PORT in BRAIN_modbus.py
CSV_FILE = "nemo_data.csv"
FIELDS = ["date", "time", "hub", "temp_c", "lux", "gps_lat", "gps_lon"]  # GPS filled in later

new_file = not os.path.exists(CSV_FILE)
csv_out = open(CSV_FILE, "a", newline="")
writer = csv.DictWriter(csv_out, fieldnames=FIELDS)
if new_file:
    writer.writeheader()
    csv_out.flush()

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
                now = datetime.now()  # timestamp = time the laptop received the reading
                row = {
                    "date": now.strftime("%Y-%m-%d"),
                    "time": now.strftime("%H:%M:%S"),
                    "hub": rec.get("hub"),
                    "temp_c": rec.get("temp_c"),
                    "lux": rec.get("lux"),
                    "gps_lat": rec.get("gps_lat", ""),
                    "gps_lon": rec.get("gps_lon", ""),
                }
                writer.writerow(row)
                csv_out.flush()
                print(row)
        except (ConnectionError, OSError) as e:
            print("connection error:", e)
    print("Brain disconnected, waiting for reconnect")