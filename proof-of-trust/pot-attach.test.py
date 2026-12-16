"""Attach self-healing: daemon down at first (waking message, retry,
buffered keystrokes), daemon appears -> prompt; daemon dies and
returns -> reattach with scrollback. Regression for 2026-12-15
stuck-at-waking-up."""
import os, pathlib, pty, select, subprocess, sys, tempfile, time

HERE = pathlib.Path(__file__).parent
tmp = tempfile.mkdtemp()
env = dict(os.environ, POT_NO_MODEL="1", HOME=tmp,
           POT_SESSION_SOCKET=f"{tmp}/session.sock",
           POT_SESSION_STATE=f"{tmp}/transcript.bin",
           POT_RECORD_SOCKET=f"{tmp}/nope.sock")

def daemon():
    return subprocess.Popen([sys.executable, str(HERE / "pot-session.py")],
                            env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)

master, slave = pty.openpty()
attach = subprocess.Popen([sys.executable, str(HERE / "pot-attach.py")],
                          env=env, stdin=slave, stdout=slave,
                          stderr=slave, close_fds=True)
os.close(slave)

def read_until(needle, timeout=15):
    buf, end = b"", time.time() + timeout
    while needle not in buf and time.time() < end:
        r, _, _ = select.select([master], [], [], 0.2)
        if r:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
    assert needle in buf, f"{needle!r} not in {buf!r}"
    return buf

# Daemon down: waking message, attach stays alive retrying.
read_until(b"waking up")
assert attach.poll() is None, "attach died instead of retrying"
os.write(master, b"echo buffered-potato\r")  # typed while waiting
d = daemon()
read_until(b"guest@crousia")
read_until(b"buffered-potato")  # buffered keystrokes delivered

# Daemon dies mid-session and returns: reattach, screen replayed.
d.terminate(); d.wait(timeout=5)
time.sleep(0.5)
d = daemon()
read_until(b"buffered-potato")  # scrollback replay after reattach
assert attach.poll() is None
d.terminate(); d.wait(timeout=5)
attach.terminate()
print("pot-attach tests: retry-when-down, buffered keys, reattach OK")

# --- Ctrl-C regression (2026-12-15): browser 0x03 must reach the
# session shell as SIGINT to its foreground process; attach must
# not die/disconnect. Real daemon + real attach under a PTY.
import pty as _pty, select as _sel
env2 = dict(os.environ, POT_NO_MODEL="1", HOME=tmp,
            POT_SESSION_SOCKET=f"{tmp}/ctrlc.sock",
            POT_SESSION_STATE=f"{tmp}/ctrlc.bin",
            POT_RECORD_SOCKET=f"{tmp}/nope.sock")
daemon = subprocess.Popen([sys.executable, str(HERE / "pot-session.py")],
                          env=env2, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT)
for _ in range(100):
    if os.path.exists(env2["POT_SESSION_SOCKET"]):
        break
    time.sleep(0.05)
apid, amaster = _pty.fork()
if apid == 0:
    os.environ.update(env2)
    os.execv(sys.executable,
             [sys.executable, str(HERE / "pot-attach.py")])
def aread(needle, timeout=8):
    buf, end = b"", time.time() + timeout
    while needle not in buf and time.time() < end:
        r, _, _ = _sel.select([amaster], [], [], 0.1)
        if r:
            try: chunk = os.read(amaster, 65536)
            except OSError: break
            if not chunk: break
            buf += chunk
    assert needle in buf, f"{needle!r} not in {buf!r}"
    return buf
aread(b"crousia")
os.write(amaster, b"sleep 30\r")
time.sleep(1.0)
os.write(amaster, b"\x03")  # Ctrl-C: interrupt sleep, not attach
aread(b"^C")
time.sleep(0.5)
assert os.waitpid(apid, os.WNOHANG) == (0, 0), "attach died on Ctrl-C"
os.write(amaster, b"echo still-connected\r")
aread(b"still-connected")
os.kill(apid, 9); daemon.terminate(); daemon.wait(timeout=5)
print("pot-attach Ctrl-C: sleep interrupted, attach stayed connected OK")
