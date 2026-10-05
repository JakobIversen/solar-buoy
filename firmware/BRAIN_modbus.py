from machine import UART
from binascii import hexlify
import time, json, struct, network, socket

# ---------------- settings ----------------
HUBS = [1, 2]                 # Modbus slave addresses to poll; use [1, 2] once HUB2 is wired
POLL_INTERVAL_S = 60        # testing value; set to 60 for the real once-a-minute logging
SEND_TO_LAPTOP = True     # step 1: False (Modbus only, USB terminal). Step 2: True

WIFI_SSID = "Z Fold7"
WIFI_PASSWORD = "Passwords"
LAPTOP_IP = "10.179.137.195"   # laptop's IPv4 address on the same network (ipconfig)
LAPTOP_PORT = 5005
# ------------------------------------------

uart = UART(1, baudrate=9600, tx=43, rx=44, timeout=20)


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
    temp_raw, lux_hi, lux_lo, status = regs
    if temp_raw >= 0x8000:
        temp_raw -= 0x10000
    temp = None if status & 1 else temp_raw / 100
    lux = None if status & 2 else ((lux_hi << 16) | lux_lo) / 100
    return temp, lux


# ---------------- Wi-Fi / laptop link ----------------
wlan = network.WLAN(network.STA_IF)
sock = None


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


def send_to_laptop(record):
    global sock
    try:
        if sock is None:
            s = socket.socket()
            s.settimeout(3)
            s.connect((LAPTOP_IP, LAPTOP_PORT))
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
if SEND_TO_LAPTOP:
    wifi_connect()

while True:
    for hub in HUBS:
        regs, status = read_input_registers(hub, 0, 4)
        if regs is None:
            print("HUB%d ERROR: %s" % (hub, status))
            continue
        temp, lux = decode(regs)
        print("HUB%d temp_C: %s lux: %s" % (hub, temp, lux))
        if SEND_TO_LAPTOP:
            if not wlan.isconnected():
                wifi_connect(5)
            send_to_laptop({"hub": hub, "temp_c": temp, "lux": lux})
    time.sleep(POLL_INTERVAL_S)