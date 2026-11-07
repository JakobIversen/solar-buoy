import socket, csv, json, os, sys, threading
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


def bind_exclusive(kind):
    """Binds PORT so a second copy of this server can't also grab it (on Windows SO_REUSEADDR would allow that)."""
    s = socket.socket(socket.AF_INET, kind)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind((HOST, PORT))
    except OSError:
        sys.exit(f"Port {PORT} is already in use - is the Nemo buoy logger already running in another window?")
    return s


server = bind_exclusive(socket.SOCK_STREAM)
udp = bind_exclusive(socket.SOCK_DGRAM)


def discovery_responder():
    """Answers the Brain's UDP broadcast so it can find this laptop without a hard-coded IP.
    The reply also carries the laptop's UTC time, so the Brain has a clock even without a GPS fix."""
    while True:
        data, addr = udp.recvfrom(64)
        if data.strip() == DISCOVER_MSG:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            udp.sendto(DISCOVER_REPLY + b" " + now.encode(), addr)
            print("Discovery request from", addr[0], "- replied")


threading.Thread(target=discovery_responder, daemon=True).start()


def load_saved_keys():
    """(date, time, hub) of every row already in nemo_data.csv - used to skip readings the Brain re-sends."""
    keys = set()
    if CSV_FILE.exists():
        with open(CSV_FILE, newline="") as f:
            for row in csv.reader(f):
                if len(row) >= 3 and row[0]:
                    keys.add((row[0], row[1], row[2]))
    return keys


saved = load_saved_keys()
csv_out = open(CSV_FILE, "a", newline="")
writer = csv.DictWriter(csv_out, fieldnames=FIELDS)


def gps_timestamp(rec):
    """UTC date/time from the Brain (GPS, or its clock) -> naive local datetime, or None if missing/invalid."""
    try:
        utc = datetime.strptime(rec["gps_date"] + " " + rec["gps_time"], "%Y-%m-%d %H:%M:%S")
    except (KeyError, TypeError, ValueError):
        return None
    return utc.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)


def save(rec):
    """Appends one reading to nemo_data.csv unless that hub's reading at that time is already there.
    Returns the row if it was written, None if it was a duplicate."""
    stamp = gps_timestamp(rec)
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
    if stamp:  # without a timestamp there is nothing to compare, so it is always written
        key = (row["date"], row["time"], str(row["hub"]))
        if key in saved:
            return None
        saved.add(key)
    writer.writerow(row)
    return row


csv_lock = threading.Lock()   # one connection at a time writes to the csv


def handle(conn, addr):
    """One Brain connection. Runs in its own thread, so a dead/half-open connection can't block a new one."""
    print("Brain connected from", addr[0])
    conn.settimeout(300)  # no data for 5 min (Brain lost power/Wi-Fi) -> drop it
    new = dup = 0
    last = None
    with conn, conn.makefile("r", encoding="utf-8", errors="replace") as lines:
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
                if "ack" in rec:
                    # Brain asks: is everything so far saved? Flush to disk, then confirm so it can delete its copy.
                    with csv_lock:
                        csv_out.flush()
                        os.fsync(csv_out.fileno())
                    conn.sendall(b"ACK %d\n" % rec["ack"])
                    if new + dup > 2:  # more than one live cycle (one reading per hub) = backlog upload
                        print(f"Backlog from Brain: {new} new readings saved, {dup} were already in the csv")
                    elif last:
                        print(last)
                    new = dup = 0
                    last = None
                    continue
                with csv_lock:
                    row = save(rec)
                if row is None:
                    dup += 1
                else:
                    new += 1
                    last = row
                    if not row["date"]:
                        print("WARNING: reading without time (no GPS fix and Brain clock not set)")
        except (ConnectionError, OSError) as e:
            print("connection error:", e)
    with csv_lock:
        csv_out.flush()
    print("Brain connection from", addr[0], "closed")


server.listen(5)
print(f"Listening on port {PORT}, saving to {CSV_FILE}  ({len(saved)} readings already saved)")

while True:
    conn, addr = server.accept()
    threading.Thread(target=handle, args=(conn, addr), daemon=True).start()
