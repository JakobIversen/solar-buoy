import socket, csv, json, os, sys, threading
from pathlib import Path
from datetime import datetime, timezone

HOST = "0.0.0.0"      # listen on all network interfaces
PORT = 5005           # must match LAPTOP_PORT in BRAIN_modbus.py
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
CSV_FILE = DATA_DIR / "nemo_data.csv"       # readings in the water (after settling) - used by the analysis
LAND_FILE = DATA_DIR / "nemo_land.csv"      # readings on land / still settling - kept, not used by the analysis
MARKS_FILE = DATA_DIR / "deployments.csv"   # IN WATER / OUT OF WATER button presses (date, time, event, lat, lon)
# No header rows: prediction.py and web_server.py read nemo_data.csv with header=None.
# Columns: date, time, hub, temp_c, lux, turbidity, gps_lat, gps_lon.
# date/time = GPS time (or the Brain clock) converted to laptop local time; empty if the Brain had no time at all.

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
            print(f"Brain found at {addr[0]} - phone page: http://{addr[0]}/")


threading.Thread(target=discovery_responder, daemon=True).start()


class CsvLog:
    """A csv file the logger appends to.
    If another program rewrites the file while the logger runs (e.g. an editor saving an old copy),
    the rows this logger wrote that went missing are written again."""

    def __init__(self, path, key_cols):
        self.path = path
        self.key_cols = key_cols      # columns that identify a row, e.g. (date, time, hub)
        self.written = []             # rows written by this run (for repairs)
        self.keys = self._keys_on_disk()
        self._open()

    def _keys_on_disk(self):
        keys = set()
        if self.path.exists():
            with open(self.path, newline="") as f:
                for row in csv.reader(f):
                    if len(row) > max(self.key_cols) and row[0]:
                        keys.add(self.key(row))
        return keys

    def _open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "a", newline="")
        self.w = csv.writer(self.f)
        self.size = self.path.stat().st_size

    def key(self, row):
        return tuple(row[i] for i in self.key_cols)

    def write(self, row):
        self.w.writerow(row)
        self.written.append(row)
        if row[0]:
            self.keys.add(self.key(row))

    def flush(self):
        self.f.flush()
        os.fsync(self.f.fileno())
        self.size = self.path.stat().st_size

    def check(self):
        """Call before writing: repairs the file if another program changed it since our last flush."""
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            size = -1
        if size == self.size:
            return
        self.f.close()
        self.keys = self._keys_on_disk()
        self._open()
        missing = [r for r in self.written if r[0] and self.key(r) not in self.keys]
        for r in missing:
            self.w.writerow(r)
            self.keys.add(self.key(r))
        self.flush()
        print(f"WARNING: {self.path.name} was changed by another program while the logger was running. "
              f"{len(missing)} missing rows written again. Keep it closed in VS Code/Excel while logging, "
              "and edit it only when the logger is stopped.")


water = CsvLog(CSV_FILE, (0, 1, 2))
land = CsvLog(LAND_FILE, (0, 1, 2))
marks = CsvLog(MARKS_FILE, (0, 1, 2))
logs = (water, land, marks)
csv_lock = threading.Lock()   # one connection at a time writes to the files


def local_time(rec):
    """UTC date/time from the Brain (GPS, or its clock) -> ("YYYY-MM-DD", "HH:MM:SS") laptop local time, or ("", "")."""
    try:
        utc = datetime.strptime(rec["gps_date"] + " " + rec["gps_time"], "%Y-%m-%d %H:%M:%S")
    except (KeyError, TypeError, ValueError):
        return "", ""
    local = utc.replace(tzinfo=timezone.utc).astimezone()
    return local.strftime("%Y-%m-%d"), local.strftime("%H:%M:%S")


def text(v):
    return "" if v is None else str(v)


def save(rec):
    """Stores one message from the Brain. Returns (file, row) if written, (file, None) if already there."""
    date, tm = local_time(rec)
    if "mark" in rec:
        row = [date, tm, rec["mark"], text(rec.get("gps_lat")), text(rec.get("gps_lon"))]
        log = marks
    else:
        row = [date, tm, text(rec.get("hub")), text(rec.get("temp_c")), text(rec.get("lux")),
               text(rec.get("turbidity")), text(rec.get("gps_lat")), text(rec.get("gps_lon"))]
        # older firmware sends no status: treat as water data, like before
        log = water if rec.get("status", "water") == "water" else land
        if date and (land.key(row) in water.keys or land.key(row) in land.keys):
            return log, None   # the Brain re-sent a reading the laptop already has
    if date and log.key(row) in log.keys:
        return log, None
    log.write(row)             # rows without a time can't be compared, so they are always written
    return log, row


def handle(conn, addr):
    """One Brain connection. Runs in its own thread, so a dead/half-open connection can't block a new one."""
    print("Brain connected from", addr[0])
    conn.settimeout(300)  # no data for 5 min (Brain lost power/Wi-Fi) -> drop it
    new = dup = 0
    shown = []
    checked = False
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
                        for log in logs:
                            log.flush()
                    conn.sendall(b"ACK %d\n" % rec["ack"])
                    if new + dup > 2:  # more than one live cycle (one reading per hub) = backlog upload
                        print(f"Backlog from Brain: {new} new rows saved, {dup} were already saved")
                    else:
                        for msg in shown:
                            print(msg)
                    new = dup = 0
                    shown = []
                    checked = False
                    continue
                with csv_lock:
                    if not checked:
                        for log in logs:
                            log.check()
                        checked = True
                    log, row = save(rec)
                if row is None:
                    dup += 1
                    continue
                if log is marks:
                    print(f"*** {row[2].replace('_', ' ').upper()} at {row[0]} {row[1]} ({row[3]}, {row[4]}) ***")
                else:
                    new += 1
                    shown.append(f"{row[0]} {row[1]}  hub {row[2]}  {row[3]} C  {row[4]} lux  {row[5]} NTU  -> {log.path.name}")
                    if not row[0]:
                        print("WARNING: reading without time (no GPS fix and Brain clock not set)")
        except (ConnectionError, OSError) as e:
            print("connection error:", e)
    print("Brain connection from", addr[0], "closed")


server.listen(5)
print(f"Listening on port {PORT}. Water data -> {CSV_FILE}")
print(f"  {len(water.keys)} water readings, {len(land.keys)} land readings, {len(marks.keys)} marks saved so far")

while True:
    conn, addr = server.accept()
    threading.Thread(target=handle, args=(conn, addr), daemon=True).start()
