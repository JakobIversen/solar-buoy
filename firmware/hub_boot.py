# Hub boot.py (upload it to the hub AS boot.py): Wi-Fi + WebREPL, so main.py can be updated without a cable.
# Same idea as the Brain's boot.py. Started here (not in main.py) so the hub stays reachable over Wi-Fi
# even if main.py crashes. The hostname is nemo-hub<HUB_ADDR>, read from main.py, so the same file works on both hubs.
# Needs secrets.py and webrepl_cfg.py on the hub (same files as on the Brain, not in git).
# After a deep-sleep wake (the Brain's low-battery command) Wi-Fi stays off to save the battery.
import machine

name = "nemo-hub"
try:
    for line in open("main.py"):
        if line.startswith("HUB_ADDR"):
            name = "nemo-hub" + line.split("=")[1].split("#")[0].strip()
            break
except Exception:
    pass

if machine.reset_cause() == machine.DEEPSLEEP_RESET:
    print("boot: woke from deep sleep, Wi-Fi stays off")
else:
    try:
        import network, time
        from secrets import WIFI_SSID, WIFI_PASSWORD
        network.hostname(name)   # reachable as <name>.local
        wlan = network.WLAN(network.STA_IF)
        wlan.active(True)
        if not wlan.isconnected():
            wlan.connect(WIFI_SSID, WIFI_PASSWORD)
            t0 = time.ticks_ms()
            while not wlan.isconnected() and time.ticks_diff(time.ticks_ms(), t0) < 15000:
                time.sleep_ms(200)
        print("boot:", name, "Wi-Fi", "connected, IP " + wlan.ifconfig()[0] if wlan.isconnected() else "not connected yet")
    except Exception as e:
        print("boot: Wi-Fi error:", e)

    try:
        import webrepl
        webrepl.start()   # needs webrepl_cfg.py (PASS = '...')
    except Exception as e:
        print("boot: WebREPL not started:", e)
