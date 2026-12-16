#!/usr/bin/env python3
"""ONE persistent machine. This daemon owns the single guest shell,
the single screen, and the single stream the model reads. Every
browser attaches to the same session (via pot-attach.py under ttyd);
disconnecting changes nothing — the machine keeps doing its self.

Screen = KV cache: the persistent transcript is the model's raw
completion context (one llama slot, id_slot 0, cache_prompt), the
transcript is persisted to disk and reloaded on boot, and the llama
slot is saved/restored so KV state survives restarts too. After a
restart the screen comes back and a fresh prompt appears under it;
shell cwd/env/jobs are the only things that reset.

Guest sandbox walls are the unit's job (pot-session.service), same
as the old per-browser terminal. Recording goes through pot-web's
record socket; machine chars are tagged and never trained on.
Password content is never recorded: timing/length only at prompts.
"""
import fcntl
import importlib.util
import json
import hashlib
import os
import re
import pty
import select
import signal
import socket
import struct
import sys
import termios
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("pot_shell", HERE / "pot-shell.py")
ps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ps)

# Socket lives in the guest-owned state dir, NOT /run/proof-of-trust:
# that runtime dir is owned by jeremiah mode 0755 (pot-web's
# RuntimeDirectory), so guest could never create session.sock there
# — bind died EACCES, daemon crash-looped, browsers sat at "the
# machine is waking up" forever (2026-12-15). The state dir is
# guest-owned 0700, already ReadWritePaths in this unit, and the
# terminal unit binds it so pot-attach (also guest) can connect.
SOCK_PATH = os.environ.get(
    "POT_SESSION_SOCKET",
    "/var/lib/proof-of-trust-guest/session.sock")
STATE_FILE = Path(os.environ.get(
    "POT_SESSION_STATE", "/var/lib/proof-of-trust-guest/transcript.bin"))
SCROLLBACK_CAP = 256 * 1024
LLAMA = "http://127.0.0.1:8080"


def slot_action(action):
    """Persist/restore the one KV slot. Best-effort: cache_prompt
    already reuses KV while llama-server stays up."""
    try:
        req = urllib.request.Request(
            f"{LLAMA}/slots/0?action={action}",
            data=json.dumps({"filename": "crousia.bin"}).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        pass


class Machine:
    def __init__(self):
        self.log = ps.SocketRecorder()
        self.scrollback = bytearray()
        self.transcript = bytearray()
        self.clients = {}          # sock -> bytearray pending first line
        self.line = []             # [(char, origin)]
        self.intervals = []
        self.last_t = None
        self.human_chars = 0
        self.hold_until = 0
        self.hold_until_at = 0.0
        self.watch_cooldown_until = 0.0
        self.last_watch_hash = None
        self.need_human = False  # one thought per human pause
        self.machine_queue = []
        self.machine_execute = False
        self.machine_newline_prob = None
        self.next_machine_at = 0.0
        self.last_input = time.monotonic()
        self.human_input_at = self.last_input
        self.last_output = time.monotonic()
        self.fetching = threading.Event()
        self.fetch_result = {}
        self.fetch_invited_at = 0.0
        self.model_enabled = not os.environ.get("POT_NO_MODEL")
        self.pause_needed = float(os.environ.get("POT_MODEL_PAUSE", "2.5"))
        self.secret_keys, self.secret_intervals, self.secret_start = 0, [], None
        self.running = True
        self._load_transcript()
        self.pid, self.master = self._spawn_shell()
        if self.model_enabled:
            slot_action("restore")

    # -- persistence -------------------------------------------------
    def _load_transcript(self):
        try:
            data = STATE_FILE.read_bytes()[-SCROLLBACK_CAP:]
        except OSError:
            data = b""
        if data:
            self.scrollback.extend(data)
            self.transcript.extend(data)

    def _persist(self, data: bytes):
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(STATE_FILE, "ab") as f:
                f.write(data)
            if STATE_FILE.stat().st_size > 2 * SCROLLBACK_CAP:
                STATE_FILE.write_bytes(bytes(self.scrollback))
        except OSError:
            pass  # screen still lives in memory; chain notes the gap

    # -- shell --------------------------------------------------------
    def _spawn_shell(self):
        pid, master = pty.fork()
        if pid == 0:
            os.environ["SHELL"] = "/bin/bash"
            os.environ["PS1"] = r"guest@crousia:\w\$ "
            os.environ.setdefault("HOME", "/home/guest")
            try:
                os.chdir(os.environ["HOME"])
            except OSError:
                pass
            os.execv("/bin/bash", ["bash", "--noprofile", "--norc"])
        return pid, master

    def _broadcast(self, data: bytes):
        dead = []
        for c in list(self.clients):
            if self.clients[c] is not None:
                continue  # still handshaking; gets scrollback after
            try:
                c.sendall(data)
            except OSError:
                dead.append(c)
        for c in dead:
            self._drop(c)

    def _drop(self, c):
        self.clients.pop(c, None)
        try:
            c.close()
        except OSError:
            pass

    # Terminal chatter is not a human: xterm focus in/out, device
    # attribute and cursor-position replies arrive on their own and
    # once reset the pause timer forever (and rang bells into the
    # transcript), so the model never saw a pause. Strip them before
    # the PTY and never count them as input.
    CHATTER = re.compile(
        rb"\x1b\[[IO]|\x1b\[\?[0-9;]*c|\x1b\[[0-9;]*R|\x1b\[>[0-9;]*c")

    # -- human input --------------------------------------------------
    def human_input(self, data: bytes):
        data = self.CHATTER.sub(b"", data)
        if not data:
            return
        now = time.monotonic()
        self.last_input = now
        self.human_input_at = now
        self.need_human = False
        if self.machine_queue:
            first = data[:1].decode("utf-8", "ignore")
            if self.machine_queue and self.machine_queue[0] == first:
                self.machine_queue.pop(0)  # merge, never doubled
            else:
                self.machine_queue = []
                self.machine_execute = False
        os.write(self.master, data)
        for byte in data:
            ch = chr(byte)
            if ps.secret_mode(self.master):
                if self.secret_start is None:
                    self.secret_start, self.secret_keys = now, 0
                    self.secret_intervals = []
                if self.last_t is not None:
                    self.secret_intervals.append(
                        round((now - self.last_t) * 1000, 2))
                self.secret_keys += 1
                self.last_t = now
                continue
            if self.secret_start is not None:
                self.log.append("guest", "password_prompt", {
                    "keys": self.secret_keys,
                    "duration_ms": round((now - self.secret_start) * 1000, 2),
                    "intervals_ms": self.secret_intervals})
                self.secret_start = None
            if self.last_t is not None:
                self.intervals.append((now - self.last_t) * 1000.0)
            self.last_t = now
            if ch in "\r\n":
                self._finish_line()
            elif ch in "\x7f\x08":
                if self.line:
                    _, org = self.line.pop()
                    if org == "machine":
                        self.machine_queue = []
                        self.machine_execute = False
                        self.hold_until = self.human_chars + 40
                        self.hold_until_at = now + 90
            elif ch in "\x03\x15":
                self.line, self.intervals = [], []
                self.machine_queue = []
                self.machine_execute = False
            elif ch >= " ":
                self.line.append((ch, "human"))
                self.human_chars += 1

    def _finish_line(self):
        text = "".join(c for c, _ in self.line)
        origins = {o for _, o in self.line}
        origin = ("machine" if origins == {"machine"}
                  else "mixed" if "machine" in origins else "human")
        if text.strip():
            self.log.append("guest", "command", {
                "text": text, "origin": origin,
                "intervals_ms": [round(i, 2) for i in self.intervals]})
        self.line, self.intervals = [], []

    # -- the model, in the pause --------------------------------------
    def _fetch_worker(self, text):
        try:
            self.fetch_result["value"] = ps.ask_model_diag(text)
            slot_action("save")
        except Exception as e:
            self.fetch_result["value"] = ("", False, None,
                                          {"error": repr(e)[:200]})
        finally:
            self.fetching.set()

    def model_tick(self, now):
        if self.fetch_result.get("value") is not None and self.fetching.is_set():
            text, execute, nprob, diag = self.fetch_result.pop("value")
            self.fetching.clear()
            if self.human_input_at > self.fetch_invited_at:
                self.log.append("guest", "machine_watch", {
                    "decision": "discarded_human_typed", **diag})
            elif text:
                self.machine_queue = list(text)
                self.machine_execute = execute
                self.machine_newline_prob = nprob
                self.next_machine_at = now
                self.log.append("guest", "machine_typed", {
                    "text": text[:200], "execute": execute,
                    "newline_prob": nprob})
                self.log.append("guest", "machine_watch", {
                    "decision": "typed", **diag})
            else:
                # Silence must explain itself in the chain, and must
                # not refetch the same transcript in a hot loop.
                self.watch_cooldown_until = now + 20
                self.log.append("guest", "machine_watch", {
                    "decision": "error" if "error" in diag else "gate_empty",
                    **diag})
        if self.machine_queue and now >= self.next_machine_at:
            if now - self.last_input < 0.4:
                self.machine_queue = []
                self.machine_execute = False
            else:
                ch = self.machine_queue.pop(0)
                os.write(self.master, ch.encode())
                if ch >= " ":
                    self.line.append((ch, "machine"))
                self.next_machine_at = now + 0.09
                if not self.machine_queue:
                    # One thought per human pause: no chain-reaction
                    # typing until a human speaks again.
                    self.need_human = True
                    if self.machine_execute:
                        os.write(self.master, b"\r")
                        self._finish_line()
                        self.machine_execute = False
                    self.last_input = now
        elif (self.model_enabled and not self.machine_queue
              and not self.fetching.is_set()
              and not self.need_human
              and now >= self.watch_cooldown_until
              and (self.human_chars >= self.hold_until
                   or now >= self.hold_until_at)
              and now - self.last_input >= self.pause_needed
              and (now - self.last_output >= 0.8
                   or now - self.last_input >= self.pause_needed + 4)
              and len(self.transcript) > 20):
            text = ps.clean_transcript(bytes(self.transcript))
            digest = hashlib.sha256(text[-2000:].encode()).hexdigest()
            if digest == self.last_watch_hash:
                self.watch_cooldown_until = now + 20
                return
            self.last_watch_hash = digest
            self.fetching.set()
            self.fetch_result.clear()
            threading.Thread(
                target=self._fetch_worker, args=(text,),
                daemon=True).start()
            self.fetch_invited_at = self.last_input
            self.log.append("guest", "machine_watch", {
                "decision": "called", "transcript_chars": len(text)})

    # -- main loop ------------------------------------------------------
    def serve(self):
        Path(SOCK_PATH).parent.mkdir(parents=True, exist_ok=True)
        try:
            os.unlink(SOCK_PATH)
        except OSError:
            pass
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(SOCK_PATH)
        except OSError as e:
            # Loud in the journal, never a silent crash loop.
            print(f"pot-session: cannot bind {SOCK_PATH}: {e!r} "
                  f"(uid={os.getuid()})", file=sys.stderr, flush=True)
            raise
        os.chmod(SOCK_PATH, 0o666)
        listener.listen(16)
        listener.setblocking(False)
        self.log.append("guest", "guest_session_start", {"persistent": True})
        while self.running:
            rlist = [listener, self.master] + list(self.clients)
            try:
                r, _, _ = select.select(rlist, [], [], 0.05)
            except (OSError, ValueError):
                r = []
            for src in r:
                if src is listener:
                    try:
                        c, _ = listener.accept()
                        c.setblocking(False)
                        self.clients[c] = bytearray()  # handshake pending
                    except OSError:
                        pass
                elif src == self.master:
                    try:
                        data = os.read(self.master, 65536)
                    except OSError:
                        data = b""
                    if not data:
                        # Shell exited; the machine persists, new shell
                        # under the same screen.
                        try:
                            os.waitpid(self.pid, 0)
                        except OSError:
                            pass
                        self.pid, self.master = self._spawn_shell()
                        continue
                    self.scrollback.extend(data)
                    del self.scrollback[:-SCROLLBACK_CAP]
                    self.transcript.extend(data)
                    del self.transcript[:-16384]
                    self._persist(data)
                    self.last_output = time.monotonic()
                    self._broadcast(data)
                else:
                    try:
                        data = src.recv(65536)
                    except OSError:
                        data = b""
                    if not data:
                        self._drop(src)
                        continue
                    pending = self.clients.get(src)
                    if pending is not None:
                        pending.extend(data)
                        if b"\n" not in pending:
                            continue
                        head, _, rest = bytes(pending).partition(b"\n")
                        self.clients[src] = None
                        try:
                            size = json.loads(head or b"{}")
                            packed = struct.pack(
                                "HHHH", int(size.get("rows", 24)),
                                int(size.get("cols", 80)), 0, 0)
                            fcntl.ioctl(self.master, termios.TIOCSWINSZ, packed)
                        except Exception:
                            pass
                        try:
                            src.sendall(bytes(self.scrollback))
                        except OSError:
                            self._drop(src)
                            continue
                        data = rest
                        if not data:
                            continue
                    self.human_input(data)
            self.model_tick(time.monotonic())
        listener.close()


def main():
    m = Machine()
    signal.signal(signal.SIGTERM, lambda *_: setattr(m, "running", False))
    signal.signal(signal.SIGINT, lambda *_: setattr(m, "running", False))
    m.serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
