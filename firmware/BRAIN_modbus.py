from machine import UART, RTC, Pin, ADC, Timer
from binascii import hexlify
import machine, neopixel, time, json, struct, network, socket, os, select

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
STATE_FILE = "state.json"     # in water / on land and the water alarm, survives a restart
STATS_FILE = "stats.json"     # counters and error list for the phone page, survives a restart
STATS_SAVE_EVERY = 10         # cycles between saves of stats.json (limits flash wear)
ERROR_LOG_SIZE = 10           # errors/events kept for the phone page
SETTLE_MIN = 5                # minutes after "in water" before readings count as water data
WEB_PORT = 80                 # phone page with the IN WATER / OUT OF WATER buttons
GPS_TX_PIN = 17               # Brain TX -> GPS RX
GPS_RX_PIN = 18               # Brain RX <- GPS TX
GPS_FAIL_CYCLES = 10          # cycles in a row without a good fix before the GPS counts as failed (1x red)
GPS_MIN_SATS = 4              # fewer satellites than this = weak signal
GPS_MAX_HDOP = 5.0            # HDOP (position accuracy, lower is better) above this = weak signal

# Sensors that must give a value for the status light to show OK.
# Remove one from a hub's list if that hub doesn't have it fitted.
REQUIRED_SENSORS = {1: ("temp_c", "lux", "turbidity"), 2: ("temp_c", "lux", "turbidity")}

# Status LED strip (WS2812, 5 V from the DFR0535, data on GPIO9 through 330 ohm)
LED_PIN = 9
LED_COUNT = 37
LED_POWER_PIN = 6             # IRLZ44N gate, GPIO high = strip on. None = no MOSFET (strip always powered)
LED_SWITCH = "low"            # "low" = N-MOSFET in the strip's GND wire (IRLZ44N), "high" = P-MOSFET in its 5 V wire
LED_BLINK_EVERY_S = 10        # time between status blinks
LED_BRIGHTNESS = 0.15         # 0..1 for the normal codes (low = less power)
LED_SHORT_MS = 150            # short flash
LED_LONG_MS = 800             # long flash (battery codes)
LED_FLASH_GAP_MS = 350        # dark time between the flashes of one code
LED_CODE_GAP_MS = 1500        # dark time between two codes
LED_STROBE_BRIGHTNESS = 1.0   # water alarm strobe
LED_STROBE_FLASHES = 10
LED_STROBE_MS = 50
LED_STROBE_PAUSE_MS = 1000

# Status light codes. Every LED_BLINK_EVERY_S all active codes play in a row, then it repeats.
#   1x short yellow        everything OK (all hubs, sensors and GPS working, battery fine)
#   red strobe             WATER INSIDE THE BUOY - overrides everything, stays on until
#                          "Reset alarm" is pressed on the phone page
#   1x red                 GPS: no fix or weak signal for GPS_FAIL_CYCLES cycles in a row
#   2x red / 3x red        Hub 1 / Hub 2 not answering
#   1x / 2x / 3x purple    temperature / light / turbidity sensor gives no value (phone page says which hub)
#   1x long orange         battery low (below BATT_LOW_V)
#   2x long orange         battery critical (below BATT_CRITICAL_V) - everything sleeps soon
#   3x long orange         battery can't be measured (check the divider wiring to GPIO4)

# Battery: 1S LiPo pack through a 100k/100k divider into GPIO4
BATT_PIN = 4                  # None = no battery measurement
BATT_RATIO = 2.059            # battery volts / GPIO4 volts as the ADC reads them (the ADC reads ~2-5% high, so not 2.0).
                              # Calibrate: multimeter battery V / ADC GPIO4 V (the ADC value, not the multimeter's pin value).
                              # 2026-12-04: multimeter 4.065 V, pin 1.93 V (multimeter), page showed 3.98 V = ADC 1.974 V -> 4.065 / 1.974
BATT_LOW_V = 3.50
BATT_CRITICAL_V = 3.30        # 3 cycles in a row below this: hubs, GPS, LEDs, Wi-Fi off, Brain in deep sleep
BATT_RESUME_V = 3.60          # after a low-battery sleep, work again only from this voltage
BATT_MIN_VALID_V = 2.5        # lower readings are a wiring fault, not an empty battery (never sleeps on these)
LOW_BATT_SLEEP_MIN = 30       # the Brain wakes this often to check whether the sun has charged the battery
HUB_WAKE_RETRY_S = 180        # after waking, keep trying this long to put the hubs back to sleep
HUB_SLEEP_REG = 100           # hub register: write N = deep sleep N minutes (XIAO_hub*_modbus.py)
LOWBATT_FLAG = b"LOWBATT"     # kept in RTC memory during a low-battery sleep (boot.py reads it too)

# Water sensor (ELEGOO water level sensor on the floor of the buoy)
WATER_SIG_PIN = 5             # sensor S -> ADC
WATER_PWR_PIN = 7             # sensor + : powered only while reading, so the traces don't corrode
WATER_ALARM_V = 0.8           # reading at or above this = wet (hw_test.py shows the dry and wet values)
WATER_CHECK_S = 10            # seconds between checks; 2 wet readings in a row = alarm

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


def modbus_call(frame, expected, timeout_ms=500):
    """Sends one request frame. Returns (reply, "ok") or (None, error_text)."""
    while uart.any():  # flush stale bytes
        uart.read(uart.any())
    uart.write(frame)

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
    if buf[0] != frame[0]:
        return None, "wrong slave replied: %d" % buf[0]
    if buf[1] & 0x80:
        return None, "modbus exception code %d" % buf[2]
    return buf, "ok"


def read_input_registers(addr, start, qty, timeout_ms=500):
    """Returns (list_of_registers, "ok") or (None, error_text)."""
    buf, err = modbus_call(with_crc(bytes([addr, 0x04, start >> 8, start & 0xFF, qty >> 8, qty & 0xFF])),
                           5 + 2 * qty, timeout_ms)
    if buf is None:
        return None, err
    if buf[1] != 0x04 or buf[2] != 2 * qty:
        return None, "unexpected reply: " + hexlify(buf).decode()
    return list(struct.unpack(">%dH" % qty, buf[3:3 + 2 * qty])), "ok"


def write_register(addr, reg, value, timeout_ms=500):
    """Function 0x06. The hub answers with a copy of the request. Returns (True, "ok") or (False, error_text)."""
    frame = with_crc(bytes([addr, 0x06, reg >> 8, reg & 0xFF, value >> 8, value & 0xFF]))
    buf, err = modbus_call(frame, 8, timeout_ms)
    if buf is None:
        return False, err
    if buf != frame:
        return False, "unexpected reply: " + hexlify(buf).decode()
    return True, "ok"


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
gps_info = {"data": False, "fix": False, "sats": 0, "hdop": None}   # signal quality of the newest read


def read_gps(timeout_ms=2500):
    """Waits for one fresh RMC (position, date, time) and one GGA (satellites, HDOP) sentence.
    Returns a new {"gps_lat", "gps_lon", "gps_date", "gps_time"} dict (UTC), all None without a fix.
    The signal quality goes to gps_info."""
    global gps_info
    while gps_uart.any():                      # drop stale data from the sleep period
        gps_uart.read()
    rmc = gga = None
    seen = False
    buf = b""
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < timeout_ms and not (rmc and gga):
        if not gps_uart.any():
            time.sleep_ms(10)
            continue
        buf += gps_uart.read()
        while b"\n" in buf:
            raw, buf = buf.split(b"\n", 1)
            try:
                line = raw.decode().strip()
            except Exception:
                continue
            if not nmea_ok(line):
                continue
            seen = True
            if line[3:6] == "RMC" and rmc is None:
                rmc = line.split(",")
            elif line[3:6] == "GGA" and gga is None:
                gga = line.split(",")

    sats, hdop = 0, None
    if gga and len(gga) > 8:
        try:
            sats = int(gga[7])
        except ValueError:
            pass
        try:
            hdop = float(gga[8])
        except ValueError:
            pass
    fix = dict(NO_GPS)   # a new dict every time: the main loop fills in the clock time
    # RMC: f[1]=hhmmss.ss UTC, f[2]=A (fix) / V (no fix), f[3],f[4]=lat,N/S, f[5],f[6]=lon,E/W, f[9]=ddmmyy.
    # Time is only trusted with a fix.
    if rmc and len(rmc) > 9 and rmc[2] == "A" and len(rmc[1]) >= 6 and len(rmc[9]) == 6:
        t, d = rmc[1], rmc[9]
        fix = {"gps_lat": to_deg(rmc[3], rmc[4]), "gps_lon": to_deg(rmc[5], rmc[6]),
               "gps_date": "20%s-%s-%s" % (d[4:6], d[2:4], d[0:2]),
               "gps_time": "%s:%s:%s" % (t[0:2], t[2:4], t[4:6])}
    gps_info = {"data": seen, "fix": fix["gps_date"] is not None, "sats": sats, "hdop": hdop}
    return fix


def gps_good():
    gi = gps_info
    return gi["fix"] and gi["sats"] >= GPS_MIN_SATS and (gi["hdop"] is None or gi["hdop"] <= GPS_MAX_HDOP)


def gps_sleep(minutes):
    """UBX-RXM-PMREQ: GPS backup mode (lowest power) for `minutes`, then it wakes by itself."""
    payload = struct.pack("<II", minutes * 60000, 2)   # duration in ms, flags bit 1 = backup mode
    msg = b"\x02\x41" + struct.pack("<H", len(payload)) + payload
    a = b = 0
    for x in msg:
        a = (a + x) & 0xFF
        b = (b + a) & 0xFF
    gps_uart.write(b"\xb5\x62" + msg + bytes([a, b]))
    time.sleep_ms(50)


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


def utc_stamp():
    """'YYYY-MM-DDTHH:MM:SSZ' from the Brain clock, or None if the clock is not set."""
    d, t = clock_now()
    return "%sT%sZ" % (d, t) if d else None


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
# Set with the buttons on the phone page. The status decides what happens to a reading:
#   "land"     - not marked as in the water -> shown on the phone page only, NOT saved
#   "settling" - marked in the water less than SETTLE_MIN minutes ago (sensors still adjusting)
#                -> shown on the phone page only, NOT saved
#   "water"    - in the water and settled -> saved (Brain backlog / laptop nemo_data.csv)
# The status is saved on flash, so a restart at sea keeps it "in water".


def save_json(path, data):
    with open(path + ".tmp", "w") as f:
        json.dump(data, f)
    os.rename(path + ".tmp", path)   # atomic on LittleFS: a power cut can't leave half a file


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
        return {"in_water": bool(s.get("in_water")), "since": s.get("since"), "water_alarm": s.get("water_alarm")}
    except Exception:
        return {"in_water": False, "since": None, "water_alarm": None}


state = load_state()
mark_ticks = None          # when "in water" was pressed since this boot (for the settle time)
last_gps = dict(NO_GPS)    # newest GPS reading (for the phone page)
last_readings = {}         # hub -> newest record (phone page)
last_confirm = None        # ticks of the last laptop confirmation (phone page)


def save_state():
    save_json(STATE_FILE, state)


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
    """Button press on the phone page. Saves the status on the Brain (the press itself is not logged).
    IN WATER also starts new counters for the phone page."""
    global mark_ticks, stats
    if state["in_water"] == flag:
        return
    state["in_water"] = flag
    state["since"] = utc_stamp()
    save_state()
    mark_ticks = time.ticks_ms() if flag else None
    if flag:
        stats = new_stats()
        save_stats()
    print("Status:", "IN WATER" if flag else "OUT OF WATER", state["since"])


# ---------------- health counters (phone page) ----------------
def new_stats():
    return {"since": utc_stamp(), "cycles": 0, "logged": 0, "hub_err": {}, "sensor_fail": {},
            "gps_bad": 0, "batt_min": None, "errors": []}


def load_stats():
    s = new_stats()
    try:
        with open(STATS_FILE) as f:
            s.update(json.load(f))
    except Exception:
        pass
    return s


def save_stats():
    try:
        save_json(STATS_FILE, stats)
    except Exception as e:
        print("stats not saved:", e)


def count(group, key):
    stats[group][key] = stats[group].get(key, 0) + 1


def log_error(text):
    """Adds an error/event to the phone page list. A repeat moves to the top with a counter."""
    print("LOG:", text)
    when = utc_stamp()
    errs = stats["errors"]
    for e in errs:
        if e[1] == text:
            errs.remove(e)
            e[0] = when
            e[2] += 1
            errs.append(e)
            return
    errs.append([when, text, 1])
    while len(errs) > ERROR_LOG_SIZE:
        errs.pop(0)


def reset_reason():
    c = machine.reset_cause()
    for name, text in (("PWRON_RESET", "power on"), ("HARD_RESET", "hard reset (power dip or reset button)"),
                       ("WDT_RESET", "watchdog"), ("DEEPSLEEP_RESET", "woke from deep sleep"),
                       ("SOFT_RESET", "software reset")):
        if c == getattr(machine, name, -1):
            return text
    return "code %d" % c


stats = load_stats()
BOOT_REASON = reset_reason()
cycle_done = False         # True after the first measurement cycle (the status light waits for it)
gps_bad_streak = 0         # cycles in a row without a good GPS fix
batt_low_streak = 0        # cycles in a row below BATT_CRITICAL_V
_up_ms = 0
_up_last = time.ticks_ms()


def uptime_s():
    global _up_ms, _up_last
    now = time.ticks_ms()
    _up_ms += time.ticks_diff(now, _up_last)
    _up_last = now
    return _up_ms // 1000


def release_hold(pin_no):
    """After a deep sleep the pins are still held at their sleep level; release them."""
    try:
        Pin(pin_no).init(hold=False)
    except Exception:
        pass


# ---------------- battery ----------------
batt_adc = ADC(Pin(BATT_PIN), atten=ADC.ATTN_11DB) if BATT_PIN is not None else None
batt_v = None              # newest battery voltage (None = no measurement fitted)
BATT_TABLE = ((3.30, 0), (3.50, 4), (3.60, 8), (3.70, 18), (3.75, 30), (3.80, 45),
              (3.90, 63), (4.00, 78), (4.10, 90), (4.20, 100))   # resting voltage -> % (1S LiPo)


def read_battery():
    """Battery volts (16 readings averaged), or None if BATT_PIN is None."""
    if batt_adc is None:
        return None
    uv = 0
    for _ in range(16):
        uv += batt_adc.read_uv()
    return round(uv / 16 / 1e6 * BATT_RATIO, 3)


def batt_ok():
    return batt_v is not None and batt_v >= BATT_MIN_VALID_V


def batt_percent(v):
    if v <= BATT_TABLE[0][0]:
        return 0
    for (v0, p0), (v1, p1) in zip(BATT_TABLE, BATT_TABLE[1:]):
        if v <= v1:
            return int(p0 + (p1 - p0) * (v - v0) / (v1 - v0))
    return 100


# ---------------- water sensor ----------------
release_hold(WATER_PWR_PIN)
water_pwr = Pin(WATER_PWR_PIN, Pin.OUT, value=0)
water_adc = ADC(Pin(WATER_SIG_PIN), atten=ADC.ATTN_11DB)
water_v = None             # newest sensor voltage
water_streak = 0           # wet readings in a row
next_water = time.ticks_ms()


def read_water():
    water_pwr.value(1)
    time.sleep_ms(20)
    uv = 0
    for _ in range(8):
        uv += water_adc.read_uv()
    water_pwr.value(0)
    return uv / 8 / 1e6


def check_water():
    """Two wet readings in a row -> water alarm. It stays on (also after a restart) until reset."""
    global water_v, water_streak
    water_v = read_water()
    water_streak = water_streak + 1 if water_v >= WATER_ALARM_V else 0
    if water_streak >= 2 and not state["water_alarm"]:
        state["water_alarm"] = utc_stamp() or "unknown time"
        save_state()
        log_error("WATER INSIDE THE BUOY (sensor %.2f V)" % water_v)
        save_stats()
        led.kick()   # start the strobe now, not at the next blink


def reset_errors():
    """Button on the phone page: clears the error list and the error counters (hub errors, sensor
    failures, GPS bad cycles). Cycles, saved readings and the lowest battery are kept. The status
    light is not affected: it shows what is wrong right now, so a problem that is still there
    comes back in the list at the next cycle."""
    stats["hub_err"] = {}
    stats["sensor_fail"] = {}
    stats["gps_bad"] = 0
    stats["errors"] = []
    save_stats()
    print("Errors reset on the phone page")


def reset_alarm():
    global water_streak
    if state["water_alarm"]:
        state["water_alarm"] = None
        water_streak = 0
        save_state()
        log_error("Water alarm reset on the phone page")
        save_stats()
        led.kick()


# ---------------- status LED strip ----------------
COLORS = {"yellow": (255, 170, 0), "red": (255, 0, 0), "purple": (170, 0, 255), "orange": (255, 80, 0)}
SENSOR_NAMES = (("temp_c", "temperature"), ("lux", "light"), ("turbidity", "turbidity"))


def _scale(rgb, level):
    return (int(rgb[0] * level), int(rgb[1] * level), int(rgb[2] * level))


def led_codes():
    """Active problems as (color, flashes, long, text), most important first. Empty = all OK."""
    codes = []
    if gps_bad_streak >= GPS_FAIL_CYCLES:
        codes.append(("red", 1, False, "GPS: no data from the GPS" if not gps_info["data"]
                      else "GPS: no fix or weak signal"))
    for hub in HUBS:
        if hub not in last_readings:
            codes.append(("red", 1 + hub, False, "Hub %d not answering" % hub))
    for n, (key, name) in enumerate(SENSOR_NAMES, 1):
        bad = [str(h) for h in HUBS if h in last_readings and key in REQUIRED_SENSORS.get(h, ())
               and last_readings[h][key] is None]
        if bad:
            codes.append(("purple", n, False, "%s sensor gives no value (hub %s)" % (name, ", ".join(bad))))
    if batt_v is not None:
        if not batt_ok():
            codes.append(("orange", 3, True, "Battery can't be measured (check the wiring to GPIO%d)" % BATT_PIN))
        elif batt_v < BATT_CRITICAL_V:
            codes.append(("orange", 2, True, "Battery critical"))
        elif batt_v < BATT_LOW_V:
            codes.append(("orange", 1, True, "Battery low"))
    return codes


class StatusLed:
    """Plays the status codes on the strip from a hardware timer, so the rhythm keeps going
    while the main loop reads hubs, GPS or uploads. Between blinks the strip's power is cut."""

    def __init__(self):
        for p in (LED_PIN, LED_POWER_PIN):
            if p is not None:
                release_hold(p)
        self.pwr = Pin(LED_POWER_PIN, Pin.OUT, value=0) if LED_POWER_PIN is not None else None
        self.np = neopixel.NeoPixel(Pin(LED_PIN, Pin.OUT), LED_COUNT)
        self.timer = Timer(0)
        self.cb = self._next
        self.steps = []
        self.i = 0
        self.running = False
        self.powered = False
        self.lit = True        # unknown after boot: make sure it is dark
        self._dark(True)
        self._idle_data()

    def _idle_data(self):
        """Data level while the strip is unpowered: HIGH when the GND wire is switched, so no current
        leaks through the data line into the strip."""
        if self.pwr is not None:
            Pin(LED_PIN, Pin.OUT, value=1 if LED_SWITCH == "low" else 0)

    def _show(self, rgb):
        if self.pwr is not None and not self.powered:
            Pin(LED_PIN, Pin.OUT, value=0)   # data low = WS2812 reset
            self.pwr.value(1)
            time.sleep_ms(2)                 # strip wakes up
            self.powered = True
        self.np.fill(rgb)
        self.np.write()
        self.lit = True

    def _dark(self, cut):
        """cut=True also switches the strip's power off (for longer pauses)."""
        if self.lit and (self.pwr is None or not cut):
            self.np.fill((0, 0, 0))
            self.np.write()
        self.lit = False
        if cut and self.pwr is not None and self.powered:
            self.pwr.value(0)
            self.powered = False
            self._idle_data()

    def _sequence(self):
        """List of (rgb or None, ms) for one round of the status light."""
        if state["water_alarm"]:
            red = _scale(COLORS["red"], LED_STROBE_BRIGHTNESS)
            s = []
            for _ in range(LED_STROBE_FLASHES):
                s += [(red, LED_STROBE_MS), (None, LED_STROBE_MS)]
            s.append((None, LED_STROBE_PAUSE_MS))
            return s
        if not cycle_done:
            return [(None, 1000)]            # nothing known yet: stay dark
        codes = led_codes() or [("yellow", 1, False, "OK")]
        s = []
        for color, n, long_, _ in codes:
            rgb = _scale(COLORS[color], LED_BRIGHTNESS)
            for k in range(n):
                s.append((rgb, LED_LONG_MS if long_ else LED_SHORT_MS))
                s.append((None, LED_FLASH_GAP_MS if k < n - 1 else LED_CODE_GAP_MS))
        played = sum(ms for _, ms in s[:-1])
        s[-1] = (None, max(LED_BLINK_EVERY_S * 1000 - played, LED_CODE_GAP_MS))
        return s

    def _next(self, _t=None):
        if not self.running:
            return
        if self.i >= len(self.steps):
            try:
                self.steps = self._sequence()
            except Exception as e:
                print("LED error:", e)
                self.steps = [(None, 5000)]
            self.i = 0
        rgb, ms = self.steps[self.i]
        self.i += 1
        try:
            if rgb:
                self._show(rgb)
            else:
                self._dark(ms >= 500)
        except Exception as e:
            print("LED error:", e)
        self.timer.init(mode=Timer.ONE_SHOT, period=ms, callback=self.cb)

    def start(self):
        self.running = True
        self.steps = []
        self._next()

    def kick(self):
        """Start a new round now (e.g. the water alarm just went on)."""
        if self.running:
            self.timer.deinit()
            self.steps = []
            self._next()

    def stop(self):
        self.running = False
        self.timer.deinit()
        self._dark(True)


# ---------------- low battery: everything to sleep ----------------
def hold_pins_for_sleep():
    """Keeps the strip off and the water sensor unpowered during deep sleep."""
    try:
        if LED_POWER_PIN is not None:
            Pin(LED_POWER_PIN, Pin.OUT, value=0, hold=True)
            Pin(LED_PIN, Pin.OUT, value=1 if LED_SWITCH == "low" else 0, hold=True)
        Pin(WATER_PWR_PIN, Pin.OUT, value=0, hold=True)
    except Exception as e:
        print("pin hold failed:", e)
    try:
        import esp32
        esp32.gpio_deep_sleep_hold(True)
    except Exception:
        pass


def go_to_sleep(hub_retry_s):
    """Battery critical: hubs and GPS sleep, LEDs and Wi-Fi off, Brain in deep sleep.
    Everything wakes by itself after LOW_BATT_SLEEP_MIN; the Brain then checks the battery again.
    Never returns."""
    print("LOW BATTERY: sleeping for %d min" % LOW_BATT_SLEEP_MIN)
    led.stop()
    save_stats()
    hub_min = max(1, min(LOW_BATT_SLEEP_MIN - 1, 120))   # hubs wake a minute early, ready for the Brain
    pending = list(HUBS)
    end = time.ticks_add(time.ticks_ms(), hub_retry_s * 1000)
    while pending:
        for hub in list(pending):
            ok, err = write_register(hub, HUB_SLEEP_REG, hub_min)
            if ok:
                pending.remove(hub)
                print("Hub %d sleeps for %d min" % (hub, hub_min))
        if not pending or time.ticks_diff(end, time.ticks_ms()) <= 0:
            break
        time.sleep_ms(500)
    if pending:
        print("Hubs not put to sleep:", pending)
    gps_sleep(LOW_BATT_SLEEP_MIN)
    close_link()
    try:
        wlan.active(False)
    except Exception:
        pass
    hold_pins_for_sleep()
    rtc.memory(LOWBATT_FLAG)
    machine.deepsleep(LOW_BATT_SLEEP_MIN * 60000)


def wake_check():
    """Runs at boot. After a low-battery sleep: back to sleep unless the battery has recovered."""
    try:
        low_batt_wake = machine.reset_cause() == machine.DEEPSLEEP_RESET and rtc.memory() == LOWBATT_FLAG
    except Exception:
        low_batt_wake = False
    if not low_batt_wake:
        return
    v = read_battery()
    print("Woke from low-battery sleep, battery", v, "V")
    if v is not None and BATT_MIN_VALID_V <= v < BATT_RESUME_V:
        go_to_sleep(HUB_WAKE_RETRY_S)
    rtc.memory(b"")
    log_error("Battery recovered (%s V), back to work" % v)
    try:
        import webrepl
        webrepl.start()   # boot.py skipped it during the low-battery sleep
    except Exception as e:
        print("WebREPL not started:", e)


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


def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _utc(d, t):
    """UTC date/time -> element the phone shows in its own local time."""
    if not d:
        return "<i>unknown</i>"
    return '<span class=t data-utc="%sT%sZ">%s %s UTC</span>' % (d, t, d, t)


def _stamp(s):
    """'YYYY-MM-DDTHH:MM:SSZ' -> element the phone shows in its own local time."""
    if not s or not s.endswith("Z"):
        return "<i>%s</i>" % (s or "unknown time")
    return '<span class=t data-utc="%s">%s</span>' % (s, s)


def _dur(s):
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    return "%d d %d h" % (d, h) if d else "%d h %d min" % (h, s // 60)


def health_rows():
    rows = []
    if state["water_alarm"]:
        light = "<b>red strobe</b> &ndash; water inside"
    elif not cycle_done:
        light = "starting, first measurement not done yet"
    else:
        codes = led_codes()
        light = "<br>".join("%d&times; %s%s &ndash; %s" % (n, "long " if lg else "", col, txt)
                            for col, n, lg, txt in codes) or "OK &ndash; yellow blink every %d s" % LED_BLINK_EVERY_S
    rows.append(("Status light", light))

    if batt_v is None:
        b = "not measured (BATT_PIN = None)"
    elif not batt_ok():
        b = "<b>no reading</b> (%.2f V) &ndash; check the wiring to GPIO%d" % (batt_v, BATT_PIN)
    else:
        b = "%.2f V &middot; about %d %%" % (batt_v, batt_percent(batt_v))
        if batt_v < BATT_CRITICAL_V:
            b += " &middot; <b>CRITICAL</b>"
        elif batt_v < BATT_LOW_V:
            b += " &middot; <b>low</b>"
        if stats["batt_min"] is not None:
            b += " &middot; lowest %.2f V" % stats["batt_min"]
    rows.append(("Battery", b))

    if water_v is None:
        w = "not checked yet"
    elif water_v >= WATER_ALARM_V:
        w = "<b>WET</b> (%.2f V)" % water_v
    else:
        w = "dry (%.2f V)" % water_v
    rows.append(("Water sensor", w))

    gi = gps_info
    g = "fix" if gi["fix"] else ("<b>no fix</b>" if gi["data"] else "<b>no data from the GPS</b>")
    g += " &middot; %d satellites" % gi["sats"]
    if gi["hdop"] is not None:
        g += " &middot; HDOP %.1f" % gi["hdop"]
    if gps_bad_streak:
        g += " &middot; %d bad cycle(s) in a row" % gps_bad_streak
    g += " &middot; " + _utc(last_gps.get("gps_date"), last_gps.get("gps_time"))
    rows.append(("GPS", g))

    rows.append(("Measurements", "%d cycles &middot; %d readings saved &middot; since %s" % (
        stats["cycles"], stats["logged"], _stamp(stats["since"]))))
    rows.append(("Hub errors", " &middot; ".join(
        "Hub %d: %d" % (h, stats["hub_err"].get("h%d" % h, 0)) for h in HUBS)))
    sf = stats["sensor_fail"]
    rows.append(("Sensor failures", " &middot; ".join("%s: %d" % (k, sf[k]) for k in sorted(sf)) or "none"))
    rows.append(("GPS bad cycles", str(stats["gps_bad"])))
    rows.append(("Running", "%s &middot; last restart: %s" % (_dur(uptime_s()), BOOT_REASON)))
    return rows


def page():
    alarm = ""
    if state["water_alarm"]:
        alarm = ("<div class=a><b>WATER INSIDE THE BUOY</b>Take the buoy out of the water now. "
                 "Detected " + _stamp(state["water_alarm"]) + ".<form method=post action=/alarm_reset "
                 "onsubmit=\"return confirm('Water removed and the buoy is dry inside?')\">"
                 "<button class=r>Reset alarm</button></form></div>")

    st = deploy_status()
    if st == "land":
        box = ("#7a5a12", "ON LAND", "Readings are only shown here, not saved.")
        btn = ('<form method=post action=/in onsubmit="return confirm(\'Buoy is in the water now?\')">'
               '<button class=w>IN WATER</button></form>')
    else:
        if st == "settling":
            left = SETTLE_MIN - time.ticks_diff(time.ticks_ms(), mark_ticks) // 60000
            box = ("#c77800", "SETTLING", "Sensors adjusting, not saved yet, about %d min left." % max(left, 1))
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

    stored = sum(os.stat(p)[6] for p in backlog_files())
    if last_confirm is None:
        link = "not connected"
    else:
        link = "last upload %d min ago" % (time.ticks_diff(time.ticks_ms(), last_confirm) // 60000)

    health = "".join("<tr><td>%s</td><td>%s</td></tr>" % r for r in health_rows())
    errs = "".join("<li>%s &ndash; %s%s</li>" % (_stamp(w), _esc(txt), " (&times;%d)" % n if n > 1 else "")
                   for w, txt, n in reversed(stats["errors"])) or "<li>none</li>"

    return "".join((
        "<!doctype html><html><head><meta charset=utf-8>",
        "<meta name=viewport content='width=device-width,initial-scale=1'>",
        "<meta http-equiv=refresh content=30><title>NEMO buoy</title><style>",
        "body{font-family:sans-serif;margin:16px;background:#f4f6f8;color:#111}",
        ".s{padding:14px;border-radius:10px;color:#fff;background:", box[0], "}",
        ".s b,.a b{font-size:1.8em;display:block}",
        ".a{padding:14px;border-radius:10px;color:#fff;background:#c62828;margin-bottom:14px}",
        "button{width:100%;font-size:1.4em;padding:20px;margin:14px 0;border:0;border-radius:10px;color:#fff}",
        ".w{background:#0a6ebd}.l{background:#7a5a12}.r{background:#fff;color:#c62828}.e{background:#5b6770}",
        "table,ul{border-collapse:collapse;width:100%;background:#fff;border-radius:8px}",
        "td{padding:8px;border-bottom:1px solid #e3e6ea;vertical-align:top}small{color:#555}",
        "h3{margin:20px 0 6px}ul{box-sizing:border-box;padding:8px 8px 8px 28px;margin:0}li{margin:4px 0}",
        "</style></head><body>",
        alarm,
        "<div class=s><b>", box[1], "</b>", box[2], since_html, "</div>",
        btn,
        "<table>", rows,
        "<tr><td>Laptop</td><td colspan=3>", link, "</td></tr>",
        "<tr><td>On Brain</td><td colspan=3>%d kB waiting &middot; %d MB free</td></tr>" % (
            stored // 1024, flash_free() // 1048576),
        "</table><h3>Health</h3><table>", health,
        "</table><h3>Recent errors &amp; events</h3><ul>", errs, "</ul>",
        "<form method=post action=/errors_reset onsubmit=\"return confirm('Clear the error list and error counters?')\">",
        "<button class=e>Reset errors</button></form>",
        "<p><small>Page refreshes every 30 s.</small></p>",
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
        if method == b"POST" and path in (b"/in", b"/out", b"/alarm_reset", b"/errors_reset"):
            if path == b"/alarm_reset":
                reset_alarm()
            elif path == b"/errors_reset":
                reset_errors()
            else:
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
    """Waits until the next measurement while answering the phone page and checking for water."""
    global next_water
    end = time.ticks_add(time.ticks_ms(), ms)
    while True:
        now = time.ticks_ms()
        if time.ticks_diff(now, next_water) >= 0:
            next_water = time.ticks_add(now, WATER_CHECK_S * 1000)
            try:
                check_water()
            except Exception as e:
                print("water check error:", e)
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


# ---------------- one measurement cycle ----------------
def run_cycle():
    global last_gps, batt_v, batt_low_streak, gps_bad_streak, cycle_done

    batt_v = read_battery()
    if batt_ok():
        if stats["batt_min"] is None or batt_v < stats["batt_min"]:
            stats["batt_min"] = batt_v
        batt_low_streak = batt_low_streak + 1 if batt_v < BATT_CRITICAL_V else 0
        if batt_low_streak >= 3:
            log_error("Battery critical (%.2f V): everything goes to sleep" % batt_v)
            go_to_sleep(5)
    elif batt_v is not None:
        log_error("Battery can't be measured - check the wiring to GPIO%d" % BATT_PIN)
    print("Battery:", batt_v, "V")

    gps = read_gps()
    if gps["gps_date"]:
        set_clock(gps["gps_date"], gps["gps_time"])   # keep the clock right while GPS works
    else:
        if clock_now()[0] is None and SEND_TO_LAPTOP and wlan.isconnected():
            discover_laptop()                         # no GPS, no clock: get the time from the laptop
        gps["gps_date"], gps["gps_time"] = clock_now()  # no fix: use the Brain clock (or None)
    print("GPS:", gps, gps_info)
    last_gps = gps
    if gps_good():
        gps_bad_streak = 0
    else:
        gps_bad_streak += 1
        stats["gps_bad"] += 1
        if gps_bad_streak == GPS_FAIL_CYCLES:
            log_error("GPS: no data from the GPS" if not gps_info["data"] else "GPS: no fix or weak signal")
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
            count("hub_err", "h%d" % hub)
            log_error("Hub %d: %s" % (hub, err))
            last_readings.pop(hub, None)
            continue
        temp, lux, turb = decode(regs)
        print("HUB%d temp_C: %s lux: %s turbidity_NTU: %s [%s%s]" % (
            hub, temp, lux, turb, status_now, "" if status_now == "water" else ", not saved"))
        record = {"hub": hub, "temp_c": temp, "lux": lux, "turbidity": turb, "status": status_now}
        for key, name in SENSOR_NAMES:
            if record[key] is None and key in REQUIRED_SENSORS.get(hub, ()):
                count("sensor_fail", "hub %d %s" % (hub, name))
                log_error("Hub %d: %s sensor gives no value" % (hub, name))
        record.update(gps)
        records.append(record)
        last_readings[hub] = record
    cycle_done = True
    stats["cycles"] += 1

    if status_now != "water":
        records = []                                # on land / settling: shown on the phone page only, never saved
    stats["logged"] += len(records)
    if SEND_TO_LAPTOP:
        drain_backlog()                             # old readings first, keeps the order
        if records and (backlog_files() or not send_records(records)):
            for r in records:                       # laptop not reachable: keep them on flash
                backlog_append(r)
            print("Stored on Brain - backlog files:", len(backlog_files()))
    if stats["cycles"] % STATS_SAVE_EVERY == 0:
        save_stats()


# ---------------- main ----------------
CRASH_FILE = "crash.txt"      # traceback of the last crash (read it with WebREPL: open('crash.txt').read())
CRASH_RESTART_S = 10          # after a crash the Brain restarts by itself after this many seconds


def record_crash(e):
    """Saves the traceback so the cause can be found later, then logs it for the phone page."""
    import io, sys
    buf = io.StringIO()
    sys.print_exception(e, buf)
    text = buf.getvalue()
    print(text)
    try:
        with open(CRASH_FILE, "w") as f:
            f.write("%s\n%s" % (utc_stamp() or "unknown time", text))
    except Exception:
        pass
    try:
        log_error("CRASH: %s - restarting" % e)
        save_stats()
    except Exception:
        pass


led = StatusLed()   # strip dark right away


def keep_wifi():
    """Reconnects Wi-Fi if it dropped (hotspot off or out of range), so WebREPL and the phone page
    come back by themselves. WebREPL (started in boot.py) listens on every address, so it works again
    as soon as Wi-Fi is back - even with a new IP."""
    try:
        if not wlan.isconnected():
            wifi_connect(5)
    except Exception as e:
        print("Wi-Fi reconnect failed:", e)


try:
    wake_check()        # after a low-battery sleep: maybe straight back to sleep
    wifi_connect()      # boot.py normally did this already (and started WebREPL)
    _mkdir(BACKLOG_DIR)
    web_start()
    print("Backlog on flash: %d readings, %d kB flash free" % (backlog_count(), flash_free() // 1024))
    print("Status:", deploy_status(), state)
    log_error("Brain started (%s)" % BOOT_REASON)
    led.start()
    while True:
        keep_wifi()
        try:
            run_cycle()
        except Exception as e:
            log_error("cycle error: %s" % e)   # one bad cycle must never stop the logger
        try:
            wait(POLL_INTERVAL_S * 1000)
        except Exception as e:
            log_error("wait error: %s" % e)    # phone page / water check: must not stop the logger either
            time.sleep(1)
except KeyboardInterrupt:
    print("main.py stopped (Ctrl-C / WebREPL)")   # maintenance: stay at the prompt, no restart
except Exception as e:
    record_crash(e)     # anything else: save the cause, then start again by itself
    led.stop()
    time.sleep(CRASH_RESTART_S)
    machine.reset()
finally:
    led.stop()   # program stopped or crashed: the light must not keep saying "OK"
