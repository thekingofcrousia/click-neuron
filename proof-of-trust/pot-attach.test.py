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
