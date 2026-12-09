# Runs on every boot, before main.py.
# Wi-Fi + WebREPL are started here (not in main.py) so the Brain stays reachable over Wi-Fi
# even if main.py crashes or has an error - the buoy never has to be opened to fix it.
# Exception: waking from a low-battery sleep (main.py left "LOWBATT" in RTC memory). Then Wi-Fi stays
# off to save the battery; main.py checks the battery and starts Wi-Fi itself if it has recovered.
try:
    import machine
    LOW_BATT_WAKE = machine.reset_cause() == machine.DEEPSLEEP_RESET and machine.RTC().memory() == b"LOWBATT"
except Exception:
    LOW_BATT_WAKE = False

try:
    import network
    network.hostname("nemo")   # shows as "nemo" in the phone's hotspot device list, and as nemo.local
except Exception as e:
    print("boot: hostname not set:", e)

if LOW_BATT_WAKE:
    print("boot: woke from low-battery sleep, Wi-Fi stays off")
else:
    try:
        import network, time
        from secrets import WIFI_SSID, WIFI_PASSWORD
        wlan = network.WLAN(network.STA_IF)
        wlan.active(True)
        if not wlan.isconnected():
            wlan.connect(WIFI_SSID, WIFI_PASSWORD)
            t0 = time.ticks_ms()
            while not wlan.isconnected() and time.ticks_diff(time.ticks_ms(), t0) < 15000:
                time.sleep_ms(200)
        print("boot: Wi-Fi", "connected, IP " + wlan.ifconfig()[0] if wlan.isconnected() else "not connected yet")
    except Exception as e:
        print("boot: Wi-Fi error:", e)

    try:
        import webrepl
        webrepl.start()   # needs webrepl_cfg.py (PASS = '...') on the Brain
    except Exception as e:
        print("boot: WebREPL not started:", e)
