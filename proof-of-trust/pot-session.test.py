import json, os, pathlib, socket, subprocess, sys, tempfile, time

HERE = pathlib.Path(__file__).parent
tmp = tempfile.mkdtemp()
env = dict(os.environ, POT_NO_MODEL="1", HOME=tmp,
           POT_SESSION_SOCKET=f"{tmp}/session.sock",
           POT_SESSION_STATE=f"{tmp}/transcript.bin",
           POT_RECORD_SOCKET=f"{tmp}/nope.sock")

def start():
    p = subprocess.Popen([sys.executable, str(HERE / "pot-session.py")],
                         env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)
    for _ in range(100):
        if os.path.exists(env["POT_SESSION_SOCKET"]):
            return p
        time.sleep(0.05)
    raise RuntimeError("daemon never listened: " + p.stdout.read().decode())

def client():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(env["POT_SESSION_SOCKET"])
    s.sendall((json.dumps({"rows": 24, "cols": 80}) + "\n").encode())
    s.settimeout(3)
    return s

def read_until(s, needle, timeout=5):
    buf, end = b"", time.time() + timeout
    while needle not in buf and time.time() < end:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            break
        if not chunk:
            break
        buf += chunk
    assert needle in buf, f"{needle!r} not in {buf!r}"
    return buf

p = start()
a = client(); read_until(a, b"guest@crousia")
a.sendall(b"echo potato-one\r")
read_until(a, b"potato-one")
# second client: same screen, scrollback replayed
b = client(); read_until(b, b"potato-one")
# b types, a sees it — one stream
b.sendall(b"echo from-b\r")
read_until(a, b"from-b")
# a disconnects; machine persists; reconnect sees everything
a.close(); time.sleep(0.2)
b.sendall(b"echo while-away\r"); read_until(b, b"while-away")
a2 = client(); read_until(a2, b"while-away")
# daemon restart: transcript restored from disk
p.terminate(); p.wait(timeout=5)
os.unlink(env["POT_SESSION_SOCKET"])
p = start()
c = client()
buf = read_until(c, b"while-away")
if b"guest@crousia" not in buf:
    read_until(c, b"guest@crousia")
assert pathlib.Path(env["POT_SESSION_STATE"]).stat().st_size > 0
p.terminate(); p.wait(timeout=5)
print("pot-session tests: two clients same screen, reconnect, restart restore OK")
