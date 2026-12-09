from machine import Pin, I2C, UART, ADC, deepsleep
from binascii import hexlify
import onewire, ds18x20, struct, time

HUB_ADDR = 2

# Input register map (function 0x04, zero-based addresses):
#   0: temperature in 0.01 C, signed 16-bit (two's complement)
#   1: lux x100, high 16 bits
#   2: lux x100, low 16 bits
#   3: status bits: bit0 = temperature invalid, bit1 = lux invalid, bit2 = turbidity invalid
#   4: turbidity in 0.1 NTU, unsigned 16-bit
NUM_REGS = 5

# Holding register (function 0x06): the Brain's low-battery command.
#   SLEEP_REG = N (1..SLEEP_MAX_MIN) -> the hub answers (copy of the request) and deep-sleeps N minutes,
#   then wakes up by itself and runs normally again.
SLEEP_REG = 100
SLEEP_MAX_MIN = 120

# DFRobot SEN0189 turbidity sensor (analog, 0-4.5 V at 5 V supply).
# Its output is above 3.3 V, so it must go through a voltage divider into the ADC pin.
TURB_CONNECTED = True    # set True once the sensor is wired, until then turbidity is reported invalid
TURB_PIN = 2             # A1 / D1 on the XIAO ESP32-S3 (GPIO2)
TURB_DIVIDER = 1.5       # sensor volts / ADC-pin volts: 10k top / 20k bottom divider = 30/20

uart = UART(1, baudrate=9600, tx=43, rx=44, timeout=20)
ds = ds18x20.DS18X20(onewire.OneWire(Pin(4)))
roms = ds.scan()
turb_adc = ADC(Pin(TURB_PIN), atten=ADC.ATTN_11DB)  # 11 dB = about 0-3.1 V range

# VEML7700 light sensor on I2C (SDA = GPIO5 / D4, SCL = GPIO6 / D5)
SDA_PIN = 5
SCL_PIN = 6
VEML_ADDR = 0x10
VEML_RETRY_MS = 5000   # after a failed read, try to bring the sensor back at most this often
i2c = None
veml_ok = False        # False -> set the sensor up again before the next read
veml_last_try = None


def i2c_bus_recover():
    """A power dip in the middle of a read can leave the sensor holding SDA low, and then every
    read fails until the power is cut. Clocking SCL 9 times lets it finish its byte, then a STOP
    frees the bus."""
    sda = Pin(SDA_PIN, Pin.OPEN_DRAIN, value=1)
    scl = Pin(SCL_PIN, Pin.OPEN_DRAIN, value=1)
    for _ in range(9):
        scl.value(0)
        time.sleep_us(10)
        scl.value(1)
        time.sleep_us(10)
    sda.value(0)          # STOP: SDA low -> high while SCL is high
    time.sleep_us(10)
    sda.value(1)
    time.sleep_us(10)


def veml_setup():
    """Frees the bus and sets the VEML7700 up: gain x1, 100 ms integration, powered on.
    The first value is ready 100 ms later; the next sensor round (about 1.8 s) reads it."""
    global i2c, veml_ok, veml_last_try
    veml_last_try = time.ticks_ms()
    i2c_bus_recover()
    i2c = I2C(0, sda=Pin(SDA_PIN), scl=Pin(SCL_PIN), freq=100000)
    try:
        i2c.writeto_mem(VEML_ADDR, 0x00, b'\x00\x00')
        veml_ok = True
        print("VEML7700 ready")
    except OSError:
        veml_ok = False
        print("VEML7700 not answering, retrying every", VEML_RETRY_MS // 1000, "s")


veml_setup()
time.sleep_ms(200)

FRAME_GAP_MS = 5  # > 3.5 character times at 9600 baud (about 4 ms)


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
    return frame + bytes([c & 0xFF, c >> 8])  # CRC is sent low byte first


regs = [0, 0, 0, 0b111, 0]  # all invalid until the first successful read


def update_regs(temp_c100, lux_c100, turb_c10):
    status = 0
    if temp_c100 is None:
        status |= 1
        temp_c100 = 0
    if lux_c100 is None:
        status |= 2
        lux_c100 = 0
    if turb_c10 is None:
        status |= 4
        turb_c10 = 0
    regs[0] = temp_c100 & 0xFFFF
    regs[1] = (lux_c100 >> 16) & 0xFFFF
    regs[2] = lux_c100 & 0xFFFF
    regs[3] = status
    regs[4] = min(turb_c10, 0xFFFF)


def read_lux():
    """Lux x100, or None. A sensor that stopped answering, or was reset by a power dip (it then
    starts up switched off and would read 0), is set up again - at most every VEML_RETRY_MS."""
    global veml_ok
    if not veml_ok:
        if time.ticks_diff(time.ticks_ms(), veml_last_try) >= VEML_RETRY_MS:
            veml_setup()
        return None
    try:
        conf = int.from_bytes(i2c.readfrom_mem(VEML_ADDR, 0x00, 2), 'little')
        if conf & 1:                  # ALS_SD bit: sensor is switched off -> it was reset
            print("VEML7700 was reset, setting it up again")
            veml_ok = False
            veml_setup()
            return None
        raw = int.from_bytes(i2c.readfrom_mem(VEML_ADDR, 0x04, 2), 'little')
        return int(raw * 5.76)  # raw * 0.0576 lux/count * 100
    except Exception:
        print("VEML7700 read failed")
        veml_ok = False
        return None


def read_turbidity():
    """Turbidity in 0.1 NTU, or None if the sensor is not connected."""
    if not TURB_CONNECTED:
        return None
    try:
        uv = sum(turb_adc.read_uv() for _ in range(10)) / 10   # average out ADC noise
    except Exception:
        return None
    v = uv / 1e6 * TURB_DIVIDER   # back to the sensor's own output voltage
    # DFRobot calibration curve, valid between 2.5 V (about 3000 NTU) and 4.2 V (clear water)
    if v >= 4.2:
        ntu = 0
    elif v <= 2.5:
        ntu = 3000
    else:
        ntu = -1120.4 * v * v + 5742.3 * v - 4352.9
    return int(round(max(ntu, 0) * 10))


def reply_exception(func, code):
    uart.write(with_crc(bytes([HUB_ADDR, func | 0x80, code])))


def handle_sleep(buf):
    """Function 0x06 on SLEEP_REG: battery critical, the Brain asks this hub to sleep."""
    if len(buf) != 8:
        return
    reg = (buf[2] << 8) | buf[3]
    minutes = (buf[4] << 8) | buf[5]
    if reg != SLEEP_REG:
        reply_exception(0x06, 0x02)  # illegal data address
        return
    if not 1 <= minutes <= SLEEP_MAX_MIN:
        reply_exception(0x06, 0x03)  # illegal data value
        return
    uart.write(buf)        # Modbus reply to 0x06 = copy of the request
    time.sleep_ms(30)      # let the reply leave the UART before sleeping
    print("Low battery: deep sleep for", minutes, "min")
    deepsleep(minutes * 60000)


def handle_frame(buf):
    if len(buf) < 4:
        return
    if crc16(buf[:-2]) != (buf[-2] | (buf[-1] << 8)):
        return  # corrupted, stay silent (master will time out and retry)
    if buf[0] != HUB_ADDR:
        return  # meant for another slave
    func = buf[1]
    if func == 0x06:
        handle_sleep(buf)
        return
    if func != 0x04:
        reply_exception(func, 0x01)  # illegal function
        return
    if len(buf) != 8:
        return
    start = (buf[2] << 8) | buf[3]
    qty = (buf[4] << 8) | buf[5]
    if qty < 1 or start + qty > NUM_REGS:
        reply_exception(func, 0x02)  # illegal data address
        return
    data = b"".join(struct.pack(">H", r) for r in regs[start:start + qty])
    uart.write(with_crc(bytes([HUB_ADDR, 0x04, len(data)]) + data))
    print("served regs", start, "-", start + qty - 1, ":", regs[start:start + qty])


print("HUB", HUB_ADDR, "Modbus slave ready. DS18B20 found:", len(roms))

rxbuf = b""
last_rx = time.ticks_ms()
conv_start = None
last_cycle = time.ticks_ms()

while True:
    now = time.ticks_ms()

    # --- Modbus receive: a frame ends after a short silent gap ---
    n = uart.any()
    if n:
        rxbuf += uart.read(n)
        last_rx = now
        if len(rxbuf) > 32:
            rxbuf = b""  # garbage guard
    elif rxbuf and time.ticks_diff(now, last_rx) >= FRAME_GAP_MS:
        handle_frame(rxbuf)
        rxbuf = b""

    # --- Sensors: non-blocking, refresh about once per second ---
    if conv_start is None:
        if time.ticks_diff(now, last_cycle) >= 1000:
            try:
                ds.convert_temp()  # starts the conversion, returns immediately
                conv_start = now
            except Exception:
                conv_start = None
                last_cycle = now
                update_regs(None, read_lux(), read_turbidity())
    elif time.ticks_diff(now, conv_start) >= 800:
        conv_start = None
        last_cycle = now
        try:
            t = int(round(ds.read_temp(roms[0]) * 100))
        except Exception:
            t = None
        update_regs(t, read_lux(), read_turbidity())

    time.sleep_ms(1)