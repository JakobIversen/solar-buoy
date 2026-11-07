# Runs on every boot, before main.py.
# Wi-Fi + WebREPL are started here (not in main.py) so the Brain stays reachable over Wi-Fi
# even if main.py crashes or has an error - the buoy never has to be opened to fix it.
try:
    import network
    network.hostname("nemo")   # shows as "nemo" in the phone's hotspot device list, and as nemo.local
except Exception as e:
    print("boot: hostname not set:", e)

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
