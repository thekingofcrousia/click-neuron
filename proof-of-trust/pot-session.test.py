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

# --- rescue: machine stuck in a full-screen editor (nano, 2026-12-15)
import importlib.util, select as _select
stuck = pathlib.Path(tmp) / "stuck.bin"
stuck.write_bytes(b"guest@crousia:~$ nano x\r\n\x1b[?1049h GNU nano\r\n")
os.environ.update(POT_NO_MODEL="1", POT_RESCUE_GRACE="0.2",
                  POT_SESSION_STATE=str(stuck),
                  POT_SESSION_SOCKET=f"{tmp}/s2.sock",
                  POT_RECORD_SOCKET=f"{tmp}/nope.sock")
spec = importlib.util.spec_from_file_location(
    "pot_session", HERE / "pot-session.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
m = mod.Machine()
# restored screen must not replay the dead editor
assert b"1049" not in bytes(m.scrollback), bytes(m.scrollback)
assert b"GNU nano" not in bytes(m.scrollback)

def pump(seconds=2.0):
    end = time.time() + seconds
    while time.time() < end:
        r, _, _ = _select.select([m.master], [], [], 0.05)
        if r:
            try:
                data = os.read(m.master, 65536)
            except OSError:
                break
            if data:
                m._on_output(data)
        m.rescue_tick(time.monotonic())

pump(1.0)  # fresh prompt
# machine executes a fake editor: enters alt screen, exits on Ctrl-X
fake = ("python3 -c \"import sys,tty;tty.setraw(0);"
        "sys.stdout.write(chr(27)+'[?1049h"
        "FAKE-EDITOR');sys.stdout.flush();"
        "sys.stdin.buffer.read(1);"
        "sys.stdout.write(chr(27)+'[?1049l');sys.stdout.flush()\"")
m.line = [(c, "machine") for c in "nano x"]
m._finish_line(by="machine")
os.write(m.master, (fake + "\r").encode())
pump(4.0)
assert m.alt_screen is False, "rescue failed to leave alt screen"
assert b"FAKE-EDITOR" in bytes(m.scrollback)
# human-opened editor is NOT rescued
m.line = [(c, "human") for c in "nano x"]
m._finish_line(by="human")
os.write(m.master, (fake + "\r").encode())
pump(1.5)
assert m.alt_screen is True, "human editor should be left alone"
os.write(m.master, b"\x18")  # human exits themselves
pump(1.5)
assert m.alt_screen is False
os.kill(m.pid, 9)
print("pot-session rescue tests: sanitized restore, machine editor "
      "rescued, human editor untouched OK")

# --- continuous cycle: alone, it keeps going at its own frequency.
# No heartbeat, no schedule, no human needed. Confidence decides.
calls = []
def fake_model(text):
    calls.append(text)
    return ("echo cycle", True, 0.9, {})
mod.ps.ask_model_diag = fake_model
mod.slot_action = lambda action: None
m2 = mod.Machine()
m2.model_enabled = True
m2.transcript = bytearray(b"guest@crousia:~$ ")
m2.last_input = m2.human_input_at = time.monotonic() - 10
m2.last_output = time.monotonic() - 10
end = time.time() + 6
while time.time() < end:
    r, _, _ = _select.select([m2.master], [], [], 0.016)
    if r:
        try:
            data = os.read(m2.master, 65536)
        except OSError:
            break
        if data:
            m2._on_output(data)
    m2.model_tick(time.monotonic())
assert len(calls) >= 2, f"machine did not keep cycling alone: {calls}"
assert bytes(m2.scrollback).count(b"cycle") >= 2, bytes(m2.scrollback)
os.kill(m2.pid, 9)
print(f"pot-session continuous-cycle test OK ({len(calls)} thoughts, no human)")
