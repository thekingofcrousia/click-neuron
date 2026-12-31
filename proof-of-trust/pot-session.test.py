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
os.environ.update(POT_NO_MODEL="1", POT_RESCUE_STUCK="1.0",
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
pump(0.5)
assert m.alt_screen is True, "rescue yanked editor before true stuck"
pump(3.0)
assert m.alt_screen is False, "rescue failed to leave alt screen"
assert b"FAKE-EDITOR" in bytes(m.scrollback)
# human-opened editor is NOT rescued, even stuck past the limit
m.line = [(c, "human") for c in "nano x"]
m._finish_line(by="human")
os.write(m.master, (fake + "\r").encode())
pump(2.5)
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
mod.ps.LOCAL_MODEL_TYPING = True  # this test exercises local path
mod.ps.ask_model_diag = fake_model
mod.slot_action = lambda action: None
m2 = mod.Machine()
m2.model_enabled = True
m2.transcript = bytearray(b"guest@crousia:~$ ls\nREADME.txt\nguest@crousia:~$ ")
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

# --- end to end, scripted model (Jeremiah, 2026-12-31): the
# watcher polls ONLY at a fresh guest prompt, and a whole
# multi-line thought is typed whole — heredoc newlines never
# interrupt the stream, and there is no mid-heredoc/mid-editor/
# mid-command poll to restart the thought from the top.
os.environ["HOME"] = tmp
drive_calls = []
def drive(machine, thoughts, done, timeout=25):
    time.sleep(0.3)  # let any leftover fetch thread land first
    machine.fetch_result.clear(); machine.fetching.clear()
    machine.watch_cooldown_until = 0; machine.last_watch_hash = None
    machine.machine_queue = []
    seq = list(thoughts)
    drive_calls.clear()
    def scripted(text):
        drive_calls.append(text)
        return seq.pop(0) + ({},) if seq else ("", False, None, {})
    mod.ps.LOCAL_MODEL_TYPING = True
    mod.ps.ask_model_diag = scripted
    machine.model_enabled = True
    machine.pause_needed = 0.2
    machine.rescue_stuck = 30
    machine.last_input = machine.human_input_at = time.monotonic() - 10
    machine.last_output = time.monotonic() - 10
    end = time.time() + timeout
    while time.time() < end and not done():
        r, _, _ = _select.select([machine.master], [], [], 0.016)
        if r:
            try:
                data = os.read(machine.master, 65536)
            except OSError:
                break
            if data:
                machine._on_output(data)
        machine.model_tick(time.monotonic())
    assert done(), (seq, machine.alt_screen, machine.line,
                    machine.watch_cooldown_until - time.monotonic(),
                    machine.hold_until, machine.human_chars,
                    bytes(machine.scrollback)[-2000:])

# heredoc whole thought: ONE poll at the prompt returns the
# entire multi-line command; it is queued and typed whole, so
# the file gets exactly the heredoc body, once, in order.
m3 = mod.Machine()
notes = pathlib.Path(tmp) / "notes.txt"
drive(m3, [("cat > notes.txt << 'EOF'\n"
            "potatoes are awesome\n"
            "second line, typed once\n"
            "EOF\n"
            "cat notes.txt", True, 0.95)],
      lambda: notes.exists()
      and notes.read_text() == "potatoes are awesome\n"
                               "second line, typed once\n"
      and bytes(m3.scrollback).count(b"second line, typed once") >= 2)
assert len(drive_calls) == 1, \
    f"heredoc thought polled {len(drive_calls)} times, want 1"
print("pot-session e2e: heredoc whole thought typed whole, "
      "file exact, one poll OK")

# no poll mid-command: model starts sleep at the prompt, then
# must stay silent (not_at_prompt) until a fresh prompt returns.
# Human Ctrl-C ends the sleep; only then does it poll again.
drive(m3, [("sleep 30", True, 0.95),
           ("echo alive-after-ctrl-c", True, 0.95)],
      lambda: b"sleep 30" in bytes(m3.scrollback), timeout=10)
time.sleep(2.0)
assert len(drive_calls) == 1, \
    f"polled mid-sleep: {len(drive_calls)} calls"
assert m3._blocked_reason(time.monotonic()) == "not_at_prompt", \
    m3._blocked_reason(time.monotonic())
m3.human_input(b"\x03")  # human Ctrl-C; prompt returns
drive(m3, [("echo alive-after-ctrl-c", True, 0.95)],
      lambda: bytes(m3.scrollback).count(b"alive-after-ctrl-c") >= 2)
print("pot-session e2e: no poll mid-command (not_at_prompt), "
      "polls again at fresh prompt OK")

# --- sudo password prompt trap: daemon Ctrl-Cs it, no human
# needed. Rescue is not polling, so it still fires mid-command;
# the next thought is polled only once the prompt is back.
m3.password_rescue = 0.5
drive(m3, [("printf '[sudo] password for guest: '; sleep 30",
            True, 0.95),
           ("echo free-again", True, 0.95)],
      lambda: bytes(m3.scrollback).count(b"free-again") >= 2)
os.kill(m3.pid, 9)
print("pot-session e2e: sudo password prompt rescued by Ctrl-C OK")

# --- prompt-only polling vs terminal chatter (supersedes the
# 2026-12-15 2+2= completion): human typing "2+2=" is not a
# fresh prompt, so the watcher must not fetch at all, however
# much mouse/kitty/OSC chatter rains down. At a fresh prompt,
# the same chatter must not block the poll either.
m4 = mod.Machine()
m4.model_enabled = True
m4.pause_needed = 0.3
calls4 = []
def slow_echo(text):
    calls4.append(text)
    time.sleep(0.8)
    return ("echo four", True, 0.95, {"content_head": "echo four"})
mod.ps.LOCAL_MODEL_TYPING = True
mod.ps.ask_model_diag = slow_echo
def pump4(seconds, chatter=None):
    end = time.time() + seconds; last = 0
    while time.time() < end:
        r, _, _ = _select.select([m4.master], [], [], 0.016)
        if r:
            try: data = os.read(m4.master, 65536)
            except OSError: break
            if data: m4._on_output(data)
        if chatter and time.time() - last > 0.3:
            m4.human_input(chatter); last = time.time()
        m4.model_tick(time.monotonic())
pump4(0.8)
for ch in b"2+2=":
    m4.human_input(bytes([ch])); pump4(0.1, b"\x1b[<35;40;12M")
pump4(3.0, b"\x1b[<35;40;12M\x1b[?0u\x1b]11;rgb:0/0/0\x07\x1b[I")
assert not calls4, f"polled mid-line at 2+2=: {calls4}"
assert m4._blocked_reason(time.monotonic()) == "not_at_prompt"
m4.human_input(b"\x15")  # Ctrl-U clears the line, fresh prompt
pump4(5.0, b"\x1b[<35;40;12M\x1b[?0u\x1b]11;rgb:0/0/0\x07\x1b[I")
assert calls4, "watcher never fetched at fresh prompt under chatter"
assert bytes(m4.scrollback).count(b"four") >= 2, \
    bytes(m4.scrollback)[-500:]
print("pot-session prompt-only poll: silent at 2+2=, fetches at "
      "fresh prompt under mouse chatter OK")
# stale states clear themselves instead of blocking forever
m4.password_prompt_at = time.monotonic() - 60
m4.fetching.set(); m4.fetch_result.clear()
m4.fetch_started_at = time.monotonic() - 200
m4.model_tick(time.monotonic())
assert m4.password_prompt_at == 0.0, "stale password prompt not cleared"
assert not m4.fetching.is_set(), "stuck fetch not reset"
assert m4._blocked_reason(time.monotonic()) not in ("password_prompt", "fetching")
os.kill(m4.pid, 9)
print("pot-session stale-state self-clear OK")

# --- clear regression (2026-12-15): replay respects clear,
# transcript keeps full record.
m5 = mod.Machine()
m5._on_output(b"old-history-line\r\nguest@crousia:~$ clear\r\n")
m5._on_output(b"\x1b[H\x1b[2J\x1b[3Jguest@crousia:~$ ")
assert b"old-history-line" not in bytes(m5.scrollback), bytes(m5.scrollback)
assert b"old-history-line" in bytes(m5.transcript)
m5._on_output(b"echo after\r\nafter\r\n")
assert b"after" in bytes(m5.scrollback)
# Ctrl-L input truncates replay too
m5.human_input(b"\x0c")
assert bytes(m5.scrollback) == b"", bytes(m5.scrollback)
# restore: scrollback after last clear, transcript full
restored = pathlib.Path(tmp) / "clear.bin"
restored.write_bytes(b"pre-clear\r\n\x1b[2Jpost-clear guest@crousia:~$ ")
mod.STATE_FILE = restored
m6 = mod.Machine()
assert b"pre-clear" not in bytes(m6.scrollback), bytes(m6.scrollback)
assert b"post-clear" in bytes(m6.scrollback)
assert b"pre-clear" in bytes(m6.transcript)
os.kill(m5.pid, 9); os.kill(m6.pid, 9)
print("pot-session clear: replay truncates, transcript keeps history OK")

# --- wrap regression (2026-12-30): PTY winsize must match the
# browser xterm. Flooring cols at 160 made readline's space+CR
# wrap land mid-display on a phone; lines overwrote themselves.
m7 = mod.Machine()
m7._set_winsize({"rows": 24, "cols": 40})
import fcntl as _fcntl, struct as _struct, termios as _termios
packed = _fcntl.ioctl(m7.master, _termios.TIOCGWINSZ, b"\0" * 8)
assert _struct.unpack("HHHH", packed)[:2] == (24, 40), packed
# resize marker updates winsize, never enters the stream
m7.human_input(b"\x1b]pot-size;30;50\x07")
packed = _fcntl.ioctl(m7.master, _termios.TIOCGWINSZ, b"\0" * 8)
assert _struct.unpack("HHHH", packed)[:2] == (30, 50), packed
assert b"pot-size" not in bytes(m7.scrollback)
# long line typed char by char at 40 cols: readline wraps with
# space+CR at the edge (xterm autowrap turns that into a new
# row when widths match); bash sees the full line.
m7._set_winsize({"rows": 24, "cols": 40})
def pump7(seconds=0.4):
    end = time.time() + seconds
    while time.time() < end:
        r, _, _ = _select.select([m7.master], [], [], 0.05)
        if r:
            try: data = os.read(m7.master, 65536)
            except OSError: break
            if data: m7._on_output(data)
pump7(0.8)
for ch in b"echo " + b"a" * 60 + b"\r":
    m7.human_input(bytes([ch])); pump7(0.03)
pump7(0.8)
assert b"a" * 60 in bytes(m7.scrollback), bytes(m7.scrollback)[-400:]
# readline horizontal-scroll off via init file
init = pathlib.Path(mod.STATE_FILE).parent / "bash-init"
assert "horizontal-scroll-mode off" in init.read_text()
os.kill(m7.pid, 9)
print("pot-session wrap: winsize matches xterm, resize forwarded, "
      "long line intact OK")
