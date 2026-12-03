"""Talk to the Brain over Wi-Fi (WebREPL) - no USB cable, no opening the buoy.

    python tools/brain_webrepl.py [--target brain|hub1|hub2] [--host IP] [--password PW] put <local> [<remote>]
    python tools/brain_webrepl.py [--host IP] [--password PW] exec "<python code>"
    python tools/brain_webrepl.py [--host IP] [--password PW] reset
    python tools/brain_webrepl.py [--host IP] [--password PW] monitor [seconds]

put   : uploads a file while the Brain keeps logging (takes effect after reset).
exec  : stops main.py (Ctrl-C), runs the code, prints the output. Logging stays stopped until reset.
reset : machine.reset() - Brain reboots and runs main.py again.
monitor [seconds] : shows what the Brain prints, without stopping it (default 75 s).

--target picks the device (default brain): brain = nemo.local, hub1 = nemo-hub1.local, hub2 = nemo-hub2.local.
  Hubs need firmware/hub_boot.py uploaded as boot.py (plus secrets.py and webrepl_cfg.py).
  Example: python tools/brain_webrepl.py --target hub1 put firmware/XIAO_hub1_modbus.py main.py
Without --host the device is found by name, so a new hotspot / new IP needs no change.
If the name lookup fails, the last IP that worked is tried (saved in tools/.<target>_last_ip).
"""
import argparse, base64, os, socket, struct, sys, time

HOSTNAMES = {"brain": "nemo.local", "hub1": "nemo-hub1.local", "hub2": "nemo-hub2.local"}  # set in boot.py
TARGET = "brain"
DEFAULT_HOST = HOSTNAMES[TARGET]
LAST_IP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            ".brain_last_ip" if TARGET == "brain" else ".%s_last_ip" % TARGET)


def candidate_hosts(host):
    """--host given: only that. Otherwise nemo.local first, then the last IP that worked."""
    if host:
        return [host]
    hosts = [DEFAULT_HOST]
    try:
        last = open(LAST_IP_FILE).read().strip()
        if last:
            hosts.append(last)
    except OSError:
        pass
    return hosts


def default_password():
    """Reads PASS from firmware/webrepl_cfg.py (gitignored, same file as on the Brain)."""
    cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "firmware", "webrepl_cfg.py")
    try:
        ns = {}
        exec(open(cfg).read(), ns)
        return ns["PASS"]
    except (OSError, KeyError):
        return None


class WebSocket:
    def __init__(self, host, port=8266, timeout=10):
        self.s = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: Upgrade\r\n"
                        f"Upgrade: websocket\r\nSec-WebSocket-Key: {key}\r\n"
                        "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.s.recv(1)
            if not chunk:
                raise ConnectionError("handshake failed")
            buf += chunk
        if b" 101 " not in buf.split(b"\r\n")[0]:
            raise ConnectionError("handshake refused: " + buf.decode(errors="replace"))

    def send(self, data, binary=False):
        if isinstance(data, str):
            data = data.encode()
        head = bytes([0x82 if binary else 0x81])
        n = len(data)
        head += bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n)
        mask = os.urandom(4)
        self.s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.s.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("connection closed")
            buf += chunk
        return buf

    def recv(self):
        b0, b1 = self._exact(2)
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._exact(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._exact(8))[0]
        mask = self._exact(4) if b1 & 0x80 else None
        data = self._exact(n)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return data

    def read_until(self, marker, timeout=10):
        self.s.settimeout(timeout)
        buf = b""
        end = time.time() + timeout
        while marker not in buf and time.time() < end:
            buf += self.recv()
        return buf.decode(errors="replace")


def connect(host):
    """Tries each candidate address; remembers the IP that worked for next time."""
    errors = []
    for h in candidate_hosts(host):
        try:
            ip = socket.gethostbyname(h)
            ws = WebSocket(ip)
        except OSError as e:
            errors.append(f"{h}: {e}")
            continue
        try:
            with open(LAST_IP_FILE, "w") as f:
                f.write(ip)
        except OSError:
            pass
        print(f"{TARGET} at {ip}", file=sys.stderr)
        return ws
    sys.exit(f"{TARGET} not reachable:\n  " + "\n  ".join(errors) +
             "\nIs the hotspot on and the laptop on it? The phone's hotspot list shows 'nemo' and its IP;"
             "\nthen use --host <IP>.")


def login(host, password):
    ws = connect(host)
    ws.read_until(b"Password:")
    ws.send(password + "\r\n")
    out = ws.read_until(b"\n")
    if "denied" in out.lower():
        sys.exit("WebREPL password rejected")
    return ws


def wait_ack(ws):
    """Returns the next 'WB' + status reply. The device may print console text meanwhile (a hub prints
    every few seconds); that text arrives on the same connection and is skipped here."""
    ws.s.settimeout(10)
    while True:
        data = ws.recv()
        if data[:2] == b"WB":
            return data[:4]


def put(ws, local, remote):
    data = open(local, "rb").read()
    name = remote.encode()
    ws.send(struct.pack("<2sBBQLH64s", b"WA", 1, 0, 0, len(data), len(name), name), binary=True)
    if wait_ack(ws) != b"WB\x00\x00":
        sys.exit(f"{TARGET} refused upload")
    for i in range(0, len(data), 1024):
        ws.send(data[i:i + 1024], binary=True)
    if wait_ack(ws) != b"WB\x00\x00":
        sys.exit("upload failed")
    print(f"uploaded {local} -> {remote} ({len(data)} bytes)")


def run(ws, code):
    ws.send("\x03\x03")                 # stop main.py
    ws.read_until(b">>> ", timeout=5)
    ws.send("\x05")                     # paste mode, so multi-line code works
    ws.read_until(b"===", timeout=5)
    ws.send(code.replace("\n", "\r\n") + "\r\n\x04")
    out = ws.read_until(b">>> ", timeout=20)
    lines = [l for l in out.splitlines() if not l.startswith("===")]
    print("\n".join(lines).replace(">>> ", "").strip())


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", choices=list(HOSTNAMES), default="brain", help="default: brain")
    ap.add_argument("--host", default=None, help="default: the target's .local name, then the last IP that worked")
    ap.add_argument("--password", default=default_password(),
                    help="default: PASS from firmware/webrepl_cfg.py")
    ap.add_argument("cmd", choices=["put", "exec", "reset", "monitor"])
    ap.add_argument("args", nargs="*")
    a = ap.parse_args()
    TARGET = a.target
    DEFAULT_HOST = HOSTNAMES[TARGET]
    LAST_IP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".brain_last_ip" if TARGET == "brain" else ".%s_last_ip" % TARGET)
    if not a.password:
        sys.exit("No password: create firmware/webrepl_cfg.py with PASS = '...' or use --password")
    ws = login(a.host, a.password)
    if a.cmd == "put":
        put(ws, a.args[0], a.args[1] if len(a.args) > 1 else os.path.basename(a.args[0]))
    elif a.cmd == "exec":
        run(ws, a.args[0])
    elif a.cmd == "monitor":
        # Shows what the Brain prints (main.py keeps running). Optional arg: seconds, default 75.
        end = time.time() + (float(a.args[0]) if a.args else 75)
        ws.s.settimeout(1)
        while time.time() < end:
            try:
                print(ws.recv().decode(errors="replace"), end="", flush=True)
            except socket.timeout:
                pass
    else:
        ws.send("\x03\x03")
        time.sleep(0.3)
        ws.send("import machine; machine.reset()\r\n")
        time.sleep(0.5)
        print("Brain reset")
