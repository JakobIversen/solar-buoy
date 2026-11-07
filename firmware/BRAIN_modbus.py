from machine import UART, RTC
from binascii import hexlify
import time, json, struct, network, socket, os, select

# ---------------- settings ----------------
HUBS = [1, 2]                # Modbus slave addresses to poll. [1, 2] is both hubs
POLL_INTERVAL_S = 60       # Testing value; set to 60 for the real once-a-minute logging
SEND_TO_LAPTOP = True     # False = (Modbus only, USB terminal). True = Active

# secrets.py  (on the Brain only, NOT in git)
from secrets import WIFI_SSID, WIFI_PASSWORD
LAPTOP_IP = "10.225.158.195"   # fallback only: the laptop is normally found automatically (UDP broadcast)
LAPTOP_PORT = 5005             # TCP data port; the discovery broadcast uses the same number over UDP
DISCOVER_MSG = b"NEMO_DISCOVER"
DISCOVER_REPLY = b"NEMO_LAPTOP"
BACKLOG_DIR = "backlog"       # readings the laptop has not confirmed yet are kept here
BACKLOG_FILE_MAX = 64 * 1024  # bytes per backlog file before a new one is started
FLASH_RESERVE = 1024 * 1024   # always leave 1 MB free; when reached, new readings are dropped
DRAIN_MAX_MS = 30000          # max time per cycle spent uploading the backlog (keeps the 60 s rhythm)
STATE_FILE = "state.json"     # in water / on land, survives a restart
SETTLE_MIN = 5                # minutes after "in water" before readings count as water data
WEB_PORT = 80                 # phone page with the IN WATER / OUT OF WATER buttons
GPS_TX_PIN = 17   # Brain TX -> GPS RX
GPS_RX_PIN = 18   # Brain RX <- GPS TX

# ------------------------------------------

uart = UART(1, baudrate=9600, tx=43, rx=44, timeout=20)
gps_uart = UART(2, baudrate=9600, tx=GPS_TX_PIN, rx=GPS_RX_PIN, rxbuf=1024, timeout=0)


def crc16(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def with_crc(frame):
    c = crc16(frame)
    return frame + bytes([c & 0xFF, c >> 8])


def read_input_registers(addr, start, qty, timeout_ms=500):
    """Returns (list_of_registers, "ok") or (None, error_text)."""
    while uart.any():  # flush stale bytes
        uart.read(uart.any())
    uart.write(with_crc(bytes([addr, 0x04, start >> 8, start & 0xFF, qty >> 8, qty & 0xFF])))

    expected = 5 + 2 * qty
    buf = b""
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < timeout_ms:
        n = uart.any()
        if n:
            buf += uart.read(n)
            if len(buf) >= 5 and (buf[1] & 0x80):
                expected = 5  # exception frames are 5 bytes
            if len(buf) >= expected:
                break
        time.sleep_ms(2)

    if not buf:
        return None, "timeout"
    if len(buf) < expected:
        return None, "short frame: " + hexlify(buf).decode()
    buf = buf[:expected]
    if crc16(buf[:-2]) != (buf[-2] | (buf[-1] << 8)):
        return None, "CRC fail: " + hexlify(buf).decode()
    if buf[0] != addr:
        return None, "wrong slave replied: %d" % buf[0]
    if buf[1] & 0x80:
        return None, "modbus exception code %d" % buf[2]
    if buf[1] != 0x04 or buf[2] != 2 * qty:
        return None, "unexpected reply: " + hexlify(buf).decode()
    return list(struct.unpack(">%dH" % qty, buf[3:3 + 2 * qty])), "ok"


def decode(regs):
    temp_raw, lux_hi, lux_lo, status, turb_raw = regs
    if temp_raw >= 0x8000:
        temp_raw -= 0x10000
    temp = None if status & 1 else temp_raw / 100
    lux = None if status & 2 else ((lux_hi << 16) | lux_lo) / 100
    turb = None if status & 4 else turb_raw / 10
    return temp, lux, turb


# ---------------- GPS (NEO-7M, NMEA on UART2) ----------------
def nmea_ok(line):
    """Check the NMEA XOR checksum (also rejects the partial line after a flush)."""
    if not line.startswith("$") or "*" not in line:
        return False
    body, cs = line[1:].split("*", 1)
    x = 0
    for c in body:
        x ^= ord(c)
    try:
        return x == int(cs[:2], 16)
    except ValueError:
        return False


def to_deg(value, hemi):
    """NMEA ddmm.mmmm / dddmm.mmmm -> signed decimal degrees."""
    if not value:
        return None
    dot = value.index(".")
    deg = float(value[:dot - 2]) + float(value[dot - 2:]) / 60
    return -deg if hemi in ("S", "W") else deg


NO_GPS = {"gps_lat": None, "gps_lon": None, "gps_date": None, "gps_time": None}


def read_gps(timeout_ms=2000):
    """Waits for one fresh RMC sentence. Returns {"gps_lat", "gps_lon", "gps_date", "gps_time"}
    (date "YYYY-MM-DD" and time "HH:MM:SS" in UTC); all None without a fix."""
    while gps_uart.any():                      # drop stale data from the sleep period
        gps_uart.read()
    buf = b""
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < timeout_ms:
        if gps_uart.any():
            buf += gps_uart.read()
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                try:
                    line = raw.decode().strip()
                except Exception:
                    continue
                if line[3:6] != "RMC" or not nmea_ok(line):
                    continue
                f = line.split(",")
                # f[1]=hhmmss.ss UTC, f[2]=A (fix) / V (no fix), f[3],f[4]=lat,N/S,
                # f[5],f[6]=lon,E/W, f[9]=ddmmyy. Time is only trusted with a fix.
                if len(f) > 9 and f[2] == "A" and len(f[1]) >= 6 and len(f[9]) == 6:
                    t, d = f[1], f[9]
                    return {"gps_lat": to_deg(f[3], f[4]), "gps_lon": to_deg(f[5], f[6]),
                            "gps_date": "20%s-%s-%s" % (d[4:6], d[2:4], d[0:2]),
                            "gps_time": "%s:%s:%s" % (t[0:2], t[2:4], t[4:6])}
                return NO_GPS
        time.sleep_ms(10)
    return NO_GPS


# ---------------- clock ----------------
rtc = RTC()


def set_clock(date, tm):
    """date 'YYYY-MM-DD', time 'HH:MM:SS' (UTC) -> Brain RTC."""
    y, mo, d = [int(x) for x in date.split("-")]
    h, mi, sec = [int(x) for x in tm.split(":")]
    rtc.datetime((y, mo, d, 0, h, mi, sec, 0))


def clock_now():
    """(date, time) in UTC from the RTC, or (None, None) if it was never set since power-up."""
    y, mo, d, _, h, mi, sec, _ = rtc.datetime()
    if y < 2025:
        return None, None
    return "%04d-%02d-%02d" % (y, mo, d), "%02d:%02d:%02d" % (h, mi, sec)


# ---------------- backlog on flash ----------------
def _mkdir(path):
    try:
        os.mkdir(path)
    except OSError:
        pass  # exists


def backlog_files():
    _mkdir(BACKLOG_DIR)
    return sorted(BACKLOG_DIR + "/" + f for f in os.listdir(BACKLOG_DIR))


def flash_free():
    st = os.statvfs("/")
    return st[0] * st[3]


def backlog_append(record):
    """Store a reading on flash until the laptop confirms it. Returns False when flash is full."""
    if flash_free() < FLASH_RESERVE:
        print("BACKLOG FULL - reading dropped")
        return False
    files = backlog_files()
    if files and os.stat(files[-1])[6] < BACKLOG_FILE_MAX:
        path = files[-1]
    else:
        n = int(files[-1][-11:-6]) + 1 if files else 1   # backlog/b00001.jsonl -> 1
        path = "%s/b%05d.jsonl" % (BACKLOG_DIR, n)
    with open(path, "a") as f:
        f.write(json.dumps(record) + "\n")
    return True


def backlog_count():
    n = 0
    for path in backlog_files():
        with open(path) as f:
            for _ in f:
                n += 1
    return n


# ---------------- Wi-Fi / laptop link ----------------
wlan = network.WLAN(network.STA_IF)
sock = None
laptop_ip = LAPTOP_IP   # updated by discover_laptop()
ack_id = 0


def wifi_connect(timeout_s=15):
    wlan.active(True)
    if not wlan.isconnected():
        wlan.connect(WIFI_SSID, WIFI_PASSWORD)
        t0 = time.ticks_ms()
        while not wlan.isconnected() and time.ticks_diff(time.ticks_ms(), t0) < timeout_s * 1000:
            time.sleep_ms(200)
    if wlan.isconnected():
        print("Wi-Fi connected, Brain IP:", wlan.ifconfig()[0])
    else:
        print("Wi-Fi connection failed")
    return wlan.isconnected()


def broadcast_addr():
    """Directed broadcast address of the current Wi-Fi subnet, e.g. 10.225.158.255."""
    ip, mask = wlan.ifconfig()[:2]
    return ".".join(str(int(i) | (~int(m) & 0xFF)) for i, m in zip(ip.split("."), mask.split(".")))


def discover_laptop(tries=3, timeout_s=1):
    """Broadcasts DISCOVER_MSG; laptop_server.py replies 'NEMO_LAPTOP <UTC date> <UTC time>'.
    Returns the laptop's IP or None. Sets the Brain clock from the laptop if GPS hasn't yet."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_BROADCAST", 0x20), 1)
        s.settimeout(timeout_s)
        target = (broadcast_addr(), LAPTOP_PORT)
        for _ in range(tries):
            s.sendto(DISCOVER_MSG, target)
            try:
                data, addr = s.recvfrom(64)
            except OSError:
                continue  # timeout, try again
            parts = data.decode().split()
            if parts and parts[0].encode() == DISCOVER_REPLY:
                if len(parts) == 3 and clock_now()[0] is None:
                    set_clock(parts[1], parts[2])
                    print("Clock set from laptop:", parts[1], parts[2], "UTC")
                return addr[0]
    except Exception as e:
        print("discovery failed:", e)
    finally:
        s.close()
    return None


def close_link():
    global sock
    try:
        sock.close()
    except Exception:
        pass
    sock = None


def connect_laptop():
    """Returns True when a TCP link to laptop_server.py is open."""
    global sock, laptop_ip
    if sock is not None:
        return True
    if not wlan.isconnected() and not wifi_connect(5):
        return False
    try:
        found = discover_laptop()
        if found:
            laptop_ip = found
            print("Laptop found at", laptop_ip)
        s = socket.socket()
        s.settimeout(5)
        s.connect((laptop_ip, LAPTOP_PORT))
        sock = s
        return True
    except Exception as e:
        print("laptop not reachable:", e)
        close_link()
        return False


def _sendall(data):
    if hasattr(sock, "sendall"):
        sock.sendall(data)
    else:
        sock.write(data)


def confirm():
    """Asks the laptop to confirm that everything sent so far is saved in nemo_data.csv."""
    global ack_id
    ack_id += 1
    _sendall(('{"ack": %d}\n' % ack_id).encode())
    reply = b""
    while not reply.endswith(b"\n"):
        chunk = sock.recv(64)
        if not chunk:
            raise OSError("laptop closed the connection")
        reply += chunk
    if reply.strip() != b"ACK %d" % ack_id:
        raise OSError("bad confirmation: %s" % reply)
    global last_confirm
    last_confirm = time.ticks_ms()


def send_records(records):
    """Sends readings and waits for the laptop's confirmation. True = saved on the laptop."""
    if not connect_laptop():
        return False
    try:
        _sendall("".join(json.dumps(r) + "\n" for r in records).encode())
        confirm()
        return True
    except Exception as e:
        print("send failed:", e)
        close_link()
        return False


def drain_backlog():
    """Uploads stored readings, oldest file first. A file is deleted only after the laptop confirms it.
    The laptop skips readings it already has, so re-sending a file after a broken link is harmless."""
    files = backlog_files()
    if not files or not connect_laptop():
        return
    t0 = time.ticks_ms()
    sent = 0
    for path in files:
        if time.ticks_diff(time.ticks_ms(), t0) > DRAIN_MAX_MS:
            break
        try:
            last = b"\n"
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(2048)
                    if not chunk:
                        break
                    _sendall(chunk)
                    last = chunk[-1:]
            if last != b"\n":
                _sendall(b"\n")   # half-written last line (power loss): end it so it can't merge with the next
            confirm()
        except Exception as e:
            print("backlog upload interrupted:", e)
            close_link()
            return
        os.remove(path)
        sent += 1
    print("Backlog: uploaded %d file(s), %d left" % (sent, len(backlog_files())))


# ---------------- deployment status (in water / on land) ----------------
# Set with the buttons on the phone page. Every reading is tagged with a status:
#   "land"     - not marked as in the water
#   "settling" - marked in the water less than SETTLE_MIN minutes ago (sensors still adjusting)
#   "water"    - in the water and settled -> the laptop puts these in nemo_data.csv
# The status is saved on flash, so a restart at sea keeps it "in water".


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
        return {"in_water": bool(s.get("in_water")), "since": s.get("since")}
    except Exception:
        return {"in_water": False, "since": None}


state = load_state()
mark_ticks = None          # when "in water" was pressed since this boot (for the settle time)
last_gps = dict(NO_GPS)    # newest GPS reading (for the marks and the phone page)
last_readings = {}         # hub -> newest record (phone page)
last_confirm = None        # ticks of the last laptop confirmation (phone page)


def save_state():
    with open(STATE_FILE + ".tmp", "w") as f:
        json.dump(state, f)
    os.rename(STATE_FILE + ".tmp", STATE_FILE)   # atomic on LittleFS: a power cut can't leave half a file


def deploy_status():
    global mark_ticks
    if not state["in_water"]:
        return "land"
    if mark_ticks is not None:
        if time.ticks_diff(time.ticks_ms(), mark_ticks) < SETTLE_MIN * 60000:
            return "settling"
        mark_ticks = None   # settled; stop timing (ticks wrap after ~6 days)
    return "water"          # also after a restart at sea: it has been in the water for a while


def set_in_water(flag):
    """Button press on the phone page. Saves the status and logs a mark for deployments.csv."""
    global mark_ticks
    if state["in_water"] == flag:
        return
    d, t = clock_now()
    state["in_water"] = flag
    state["since"] = "%sT%sZ" % (d, t) if d else None
    save_state()
    mark_ticks = time.ticks_ms() if flag else None
    mark = {"mark": "in_water" if flag else "out_of_water", "gps_date": d, "gps_time": t,
            "gps_lat": last_gps.get("gps_lat"), "gps_lon": last_gps.get("gps_lon")}
    backlog_append(mark)   # goes to the laptop with the next upload, like the readings
    print("MARK:", mark)


# ---------------- phone page (http://<Brain IP>/ or http://nemo.local/) ----------------
web = None
poller = select.poll()


def web_start():
    global web, web443
    try:
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", WEB_PORT))
        s.listen(2)
        poller.register(s, select.POLLIN)
        web = s
        print("Phone page: http://%s/  (or http://nemo.local/)" % wlan.ifconfig()[0])
    except Exception as e:
        print("phone page not started:", e)
    try:   # diagnostics: log browsers that try https (port 443), which the Brain can't serve
        t = socket.socket()
        t.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        t.bind(("0.0.0.0", 443))
        t.listen(2)
        poller.register(t, select.POLLIN)
        web443 = t
    except Exception as e:
        print("https logger not started:", e)


web443 = None


def _fmt(v, unit):
    return "-" if v is None else "%s %s" % (v, unit)


def _utc(d, t):
    """UTC date/time -> element the phone shows in its own local time."""
    if not d:
        return "<i>unknown</i>"
    return '<span class=t data-utc="%sT%sZ">%s %s UTC</span>' % (d, t, d, t)


def page():
    st = deploy_status()
    if st == "land":
        box = ("#7a5a12", "ON LAND", "Readings are kept, but not used as water data.")
        btn = ('<form method=post action=/in onsubmit="return confirm(\'Buoy is in the water now?\')">'
               '<button class=w>IN WATER</button></form>')
    else:
        if st == "settling":
            left = SETTLE_MIN - time.ticks_diff(time.ticks_ms(), mark_ticks) // 60000
            box = ("#c77800", "SETTLING", "Sensors adjusting, about %d min left." % max(left, 1))
        else:
            box = ("#0a6ebd", "IN WATER", "Readings go to nemo_data.csv.")
        btn = ('<form method=post action=/out onsubmit="return confirm(\'Taking the buoy out of the water?\')">'
               '<button class=l>OUT OF WATER</button></form>')
    since = state["since"]
    since_html = ' since <span class=t data-utc="%s">%s</span>' % (since, since) if since else ""

    rows = ""
    for hub in HUBS:
        r = last_readings.get(hub)
        if r:
            rows += "<tr><td>Hub %d</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                hub, _fmt(r["temp_c"], "&deg;C"), _fmt(r["lux"], "lux"), _fmt(r["turbidity"], "NTU"))
        else:
            rows += "<tr><td>Hub %d</td><td colspan=3><b>no answer</b></td></tr>" % hub

    gps_ok = last_gps.get("gps_lat") is not None
    stored = sum(os.stat(p)[6] for p in backlog_files())
    if last_confirm is None:
        link = "not connected"
    else:
        link = "last upload %d min ago" % (time.ticks_diff(time.ticks_ms(), last_confirm) // 60000)

    return "".join((
        "<!doctype html><html><head><meta charset=utf-8>",
        "<meta name=viewport content='width=device-width,initial-scale=1'>",
        "<meta http-equiv=refresh content=30><title>NEMO buoy</title><style>",
        "body{font-family:sans-serif;margin:16px;background:#f4f6f8;color:#111}",
        ".s{padding:14px;border-radius:10px;color:#fff;background:", box[0], "}",
        ".s b{font-size:1.8em;display:block}",
        "button{width:100%;font-size:1.4em;padding:20px;margin:14px 0;border:0;border-radius:10px;color:#fff}",
        ".w{background:#0a6ebd}.l{background:#7a5a12}",
        "table{border-collapse:collapse;width:100%;background:#fff;border-radius:8px}",
        "td{padding:8px;border-bottom:1px solid #e3e6ea}small{color:#555}",
        "</style></head><body>",
        "<div class=s><b>", box[1], "</b>", box[2], since_html, "</div>",
        btn,
        "<table>", rows,
        "<tr><td>GPS</td><td colspan=3>", "fix" if gps_ok else "<b>no fix</b>", " &middot; ",
        _utc(last_gps.get("gps_date"), last_gps.get("gps_time")), "</td></tr>",
        "<tr><td>Laptop</td><td colspan=3>", link, "</td></tr>",
        "<tr><td>On Brain</td><td colspan=3>%d kB waiting &middot; %d MB free</td></tr>" % (
            stored // 1024, flash_free() // 1048576),
        "</table><p><small>Page refreshes every 30 s.</small></p>",
        "<script>document.querySelectorAll('.t').forEach(function(e){",
        "var d=new Date(e.dataset.utc);if(!isNaN(d))e.textContent=d.toLocaleString();});</script>",
        "</body></html>"))


def _send_to(conn, data):
    if hasattr(conn, "sendall"):
        conn.sendall(data)
    else:
        conn.write(data)


def web_serve(listener):
    conn, addr = listener.accept()
    if listener is web443:
        print("phone page: https attempt from", addr[0], "- use http://")
        conn.close()
        return
    print("phone page: connection from", addr[0])
    try:
        conn.settimeout(3)
        req = b""
        while b"\r\n\r\n" not in req and len(req) < 4096:
            chunk = conn.recv(512)
            if not chunk:
                break
            req += chunk
        first = req.split(b"\r\n", 1)[0].split()
        method, path = (first[0], first[1]) if len(first) >= 2 else (b"GET", b"/")
        print("phone page:", addr[0], method.decode(), path.decode())
        if method == b"POST" and path in (b"/in", b"/out"):
            set_in_water(path == b"/in")
            _send_to(conn, b"HTTP/1.0 303 See Other\r\nLocation: /\r\nContent-Length: 0\r\n\r\n")
        elif path == b"/":
            body = page().encode()
            _send_to(conn, b"HTTP/1.0 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                           b"Cache-Control: no-store\r\nContent-Length: %d\r\n\r\n" % len(body))
            _send_to(conn, body)
        else:
            _send_to(conn, b"HTTP/1.0 404 Not Found\r\nContent-Length: 0\r\n\r\n")
    finally:
        conn.close()


def wait(ms):
    """Waits until the next measurement while answering the phone page."""
    end = time.ticks_add(time.ticks_ms(), ms)
    while True:
        left = time.ticks_diff(end, time.ticks_ms())
        if left <= 0:
            return
        if web is None:
            time.sleep_ms(min(left, 1000))
            continue
        for ev in poller.poll(min(left, 1000)):
            try:
                web_serve(ev[0])
            except Exception as e:
                print("phone page error:", e)


# ---------------- main loop ----------------
wifi_connect()   # boot.py normally did this already (and started WebREPL)
_mkdir(BACKLOG_DIR)
web_start()
print("Backlog on flash: %d readings, %d kB flash free" % (backlog_count(), flash_free() // 1024))
print("Status:", deploy_status(), state)

while True:
    try:
        gps = read_gps()
        if gps["gps_date"]:
            set_clock(gps["gps_date"], gps["gps_time"])   # keep the clock right while GPS works
        else:
            if clock_now()[0] is None and SEND_TO_LAPTOP and wlan.isconnected():
                discover_laptop()                         # no GPS, no clock: get the time from the laptop
            gps["gps_date"], gps["gps_time"] = clock_now()  # no fix: use the Brain clock (or None)
        print("GPS:", gps)
        last_gps = gps
        status_now = deploy_status()

        records = []
        for hub in HUBS:
            for attempt in range(3):                      # a hub busy reading its sensors can miss a request
                regs, err = read_input_registers(hub, 0, 5)
                if regs is not None:
                    break
                time.sleep_ms(150)
            if regs is None:
                print("HUB%d ERROR: %s" % (hub, err))
                last_readings.pop(hub, None)
                continue
            temp, lux, turb = decode(regs)
            print("HUB%d temp_C: %s lux: %s turbidity_NTU: %s [%s]" % (hub, temp, lux, turb, status_now))
            record = {"hub": hub, "temp_c": temp, "lux": lux, "turbidity": turb, "status": status_now}
            record.update(gps)
            records.append(record)
            last_readings[hub] = record

        if SEND_TO_LAPTOP:
            drain_backlog()                             # old readings (and marks) first, keeps the order
            if records and (backlog_files() or not send_records(records)):
                for r in records:                       # laptop not reachable: keep them on flash
                    backlog_append(r)
                print("Stored on Brain - backlog files:", len(backlog_files()))
    except Exception as e:
        print("cycle error:", e)   # one bad cycle must never stop the logger
    wait(POLL_INTERVAL_S * 1000)
