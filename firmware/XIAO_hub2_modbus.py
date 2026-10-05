from machine import Pin, I2C, UART
from binascii import hexlify
import onewire, ds18x20, struct, time

HUB_ADDR = 2

# Input register map (function 0x04, zero-based addresses):
#   0: temperature in 0.01 C, signed 16-bit (two's complement)
#   1: lux x100, high 16 bits
#   2: lux x100, low 16 bits
#   3: status bits: bit0 = temperature invalid, bit1 = lux invalid
NUM_REGS = 4

uart = UART(1, baudrate=9600, tx=43, rx=44, timeout=20)
i2c = I2C(0, sda=Pin(5), scl=Pin(6), freq=100000)
ds = ds18x20.DS18X20(onewire.OneWire(Pin(4)))
roms = ds.scan()

# VEML7700: gain x1, 100 ms integration, powered on
# i2c.writeto_mem(0x10, 0x00, b'\x00\x00')
# time.sleep_ms(200)

# VEML7700: gain x1, 100 ms integration, powered on
try:
    i2c.writeto_mem(0x10, 0x00, b'\x00\x00')
    time.sleep_ms(200)
except OSError:
    print("VEML7700 not found, lux will be reported invalid")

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


regs = [0, 0, 0, 0b11]  # both invalid until the first successful read


def update_regs(temp_c100, lux_c100):
    status = 0
    if temp_c100 is None:
        status |= 1
        temp_c100 = 0
    if lux_c100 is None:
        status |= 2
        lux_c100 = 0
    regs[0] = temp_c100 & 0xFFFF
    regs[1] = (lux_c100 >> 16) & 0xFFFF
    regs[2] = lux_c100 & 0xFFFF
    regs[3] = status


def read_lux():
    try:
        raw = int.from_bytes(i2c.readfrom_mem(0x10, 0x04, 2), 'little')
        return int(raw * 5.76)  # raw * 0.0576 lux/count * 100
    except Exception:
        return None


def reply_exception(func, code):
    uart.write(with_crc(bytes([HUB_ADDR, func | 0x80, code])))


def handle_frame(buf):
    if len(buf) < 4:
        return
    if crc16(buf[:-2]) != (buf[-2] | (buf[-1] << 8)):
        return  # corrupted, stay silent (master will time out and retry)
    if buf[0] != HUB_ADDR:
        return  # meant for another slave
    func = buf[1]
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
                update_regs(None, read_lux())
    elif time.ticks_diff(now, conv_start) >= 800:
        conv_start = None
        last_cycle = now
        try:
            t = int(round(ds.read_temp(roms[0]) * 100))
        except Exception:
            t = None
        update_regs(t, read_lux())

    time.sleep_ms(1)