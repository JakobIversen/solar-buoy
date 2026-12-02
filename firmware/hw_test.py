"""Checks the new wiring on the Brain: battery divider, water sensor, GPS and the LED strip + MOSFET.

Over Wi-Fi (stops logging until the reset at the end):
    python tools/brain_webrepl.py put firmware/hw_test.py hw_test.py
    python tools/brain_webrepl.py exec "import hw_test; hw_test.run()"
    python tools/brain_webrepl.py reset
Over USB (Thonny): stop main.py with Ctrl-C, then  import hw_test; hw_test.run()

Single tests: hw_test.battery(), hw_test.water(), hw_test.gps(), hw_test.led()
Over Wi-Fi the text appears only when the test is finished, so watch the strip while hw_test.led() runs:
    2 s dark -> 2 s yellow -> 1 s red -> 1 s purple -> 1 s orange -> dark
Pins and BATT_RATIO must match the settings in BRAIN_modbus.py.
"""
from machine import Pin, ADC, UART, Timer
import neopixel, time

BATT_PIN = 4
BATT_RATIO = 2.060
WATER_SIG_PIN = 5
WATER_PWR_PIN = 7
WATER_ALARM_V = 0.10
LED_PIN = 9
LED_COUNT = 37
LED_POWER_PIN = 6
GPS_TX_PIN = 17
GPS_RX_PIN = 18


def _free(pin_no):
    try:
        Pin(pin_no).init(hold=False)
    except Exception:
        pass


def battery():
    adc = ADC(Pin(BATT_PIN), atten=ADC.ATTN_11DB)
    uv = 0
    for _ in range(32):
        uv += adc.read_uv()
    pin_v = uv / 32 / 1e6
    print("BATTERY: GPIO%d = %.3f V -> battery %.2f V (BATT_RATIO %.3f)" % (BATT_PIN, pin_v, pin_v * BATT_RATIO, BATT_RATIO))
    if pin_v < 0.5:
        print("  PROBLEM: almost 0 V. Check the red wire to BAT IN + and the yellow wire to GPIO%d." % BATT_PIN)
    elif pin_v > 2.3:
        print("  PROBLEM: too high. R2 or the black GND wire is probably missing.")
    else:
        print("  OK. Measure the battery with the multimeter now. If it differs, set")
        print("  BATT_RATIO = <multimeter volts> / %.3f  in BRAIN_modbus.py and hw_test.py" % pin_v)


def water():
    _free(WATER_PWR_PIN)
    pwr = Pin(WATER_PWR_PIN, Pin.OUT, value=1)
    adc = ADC(Pin(WATER_SIG_PIN), atten=ADC.ATTN_11DB)
    time.sleep_ms(20)
    vals = []
    for _ in range(5):
        vals.append(adc.read_uv() / 1e6)
        time.sleep_ms(5)
    pwr.value(0)
    v = sum(vals) / len(vals)
    print("WATER SENSOR: %.2f V  (alarm from %.2f V) -> %s" % (v, WATER_ALARM_V, "WET" if v >= WATER_ALARM_V else "dry"))
    print("  Dry should be near 0 V. Then dip the sensor tip in a glass of water (or touch the traces")
    print("  with a wet finger) and run hw_test.water() again: it should read WET.")


def gps():
    u = UART(2, baudrate=9600, tx=GPS_TX_PIN, rx=GPS_RX_PIN, rxbuf=1024, timeout=0)
    while u.any():
        u.read()
    buf = b""
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < 2500:
        if u.any():
            buf += u.read()
        time.sleep_ms(10)
    lines = [l for l in buf.decode("ascii", "ignore").split("\n") if l.startswith("$")]
    rmc = [l for l in lines if l[3:6] == "RMC"]
    gga = [l for l in lines if l[3:6] == "GGA"]
    if not lines:
        print("GPS: PROBLEM - no data. Check GPS TX -> GPIO%d and power." % GPS_RX_PIN)
        return
    fix = bool(rmc) and len(rmc[-1].split(",")) > 2 and rmc[-1].split(",")[2] == "A"
    sats = hdop = "?"
    if gga:
        f = gga[-1].split(",")
        if len(f) > 8:
            sats, hdop = f[7] or "0", f[8] or "?"
    print("GPS: %d sentences, fix: %s, satellites: %s, HDOP: %s" % (len(lines), "yes" if fix else "NO", sats, hdop))
    if not fix:
        print("  No fix is normal indoors. Outside it should get one within a few minutes.")


def led():
    try:
        Timer(0).deinit()          # stop main.py's status blinking
    except Exception:
        pass
    _free(LED_PIN)
    _free(LED_POWER_PIN)
    pwr = Pin(LED_POWER_PIN, Pin.OUT, value=0)
    np = neopixel.NeoPixel(Pin(LED_PIN, Pin.OUT), LED_COUNT)

    # 1: power OFF, send yellow anyway -> must stay dark, proves the MOSFET cuts the power
    np.fill((60, 40, 0))
    np.write()
    Pin(LED_PIN, Pin.OUT, value=1)
    time.sleep(2)

    # 2: power ON -> yellow, then red, purple, orange
    Pin(LED_PIN, Pin.OUT, value=0)
    pwr.value(1)
    time.sleep_ms(5)
    for rgb, s in (((60, 40, 0), 2), ((80, 0, 0), 1), ((50, 0, 80), 1), ((80, 25, 0), 1)):
        np.fill(rgb)
        np.write()
        time.sleep(s)

    # 3: power OFF again -> dark
    pwr.value(0)
    Pin(LED_PIN, Pin.OUT, value=1)
    print("LED: you should have seen: 2 s DARK, 2 s yellow, 1 s red, 1 s purple, 1 s orange, dark.")
    print("  Lit during the first 2 s -> the MOSFET doesn't switch the power off (check D/S wiring).")
    print("  Never lit -> check GPIO%d -> 330 ohm -> DIN, strip 5V, and GPIO%d -> gate." % (LED_PIN, LED_POWER_PIN))
    print("  Flicker or wrong colours -> 3.3 V data is too weak: add a diode in the strip's 5 V wire.")


def run():
    battery()
    water()
    gps()
    led()
    print("Done. Restart logging with: python tools/brain_webrepl.py reset")
