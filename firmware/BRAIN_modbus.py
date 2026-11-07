from machine import UART
from binascii import hexlify
import time, json, struct, network, socket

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


# ---------------- Wi-Fi / laptop link ----------------
wlan = network.WLAN(network.STA_IF)
sock = None
laptop_ip = LAPTOP_IP   # updated by discover_laptop()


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


def start_webrepl():
    """WebREPL lets Thonny upload files over Wi-Fi (needs webrepl_cfg.py with PASS on the Brain)."""
    try:
        import webrepl
        webrepl.start()
    except Exception as e:
        print("WebREPL not started:", e)


def broadcast_addr():
    """Directed broadcast address of the current Wi-Fi subnet, e.g. 10.225.158.255."""
    ip, mask = wlan.ifconfig()[:2]
    return ".".join(str(int(i) | (~int(m) & 0xFF)) for i, m in zip(ip.split("."), mask.split(".")))


def discover_laptop(tries=3, timeout_s=1):
    """Broadcasts DISCOVER_MSG; laptop_server.py replies. Returns the laptop's IP or None."""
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
            if data.strip() == DISCOVER_REPLY:
                return addr[0]
    except Exception as e:
        print("discovery failed:", e)
    finally:
        s.close()
    return None


def send_to_laptop(record):
    global sock, laptop_ip
    try:
        if sock is None:
            found = discover_laptop()
            if found:
                laptop_ip = found
                print("Laptop found at", laptop_ip)
            s = socket.socket()
            s.settimeout(3)
            s.connect((laptop_ip, LAPTOP_PORT))
            sock = s
        sock.send((json.dumps(record) + "\n").encode())
        return True
    except Exception as e:
        print("send failed:", e)
        try:
            sock.close()
        except Exception:
            pass
        sock = None
        return False


# ---------------- main loop ----------------
wifi_connect()      # always on, so WebREPL is reachable even with SEND_TO_LAPTOP = False
start_webrepl()

while True:
    gps = read_gps()                 
    print("GPS:", gps)
    for hub in HUBS:
        regs, status = read_input_registers(hub, 0, 5)
        if regs is None:
            print("HUB%d ERROR: %s" % (hub, status))
            continue
        temp, lux, turb = decode(regs)
        print("HUB%d temp_C: %s lux: %s turbidity_NTU: %s" % (hub, temp, lux, turb))
        if SEND_TO_LAPTOP:
            if not wlan.isconnected():
                wifi_connect(5)
            record = {"hub": hub, "temp_c": temp, "lux": lux, "turbidity": turb}
            record.update(gps)
            send_to_laptop(record)
    time.sleep(POLL_INTERVAL_S)