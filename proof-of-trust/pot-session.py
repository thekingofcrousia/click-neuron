#!/usr/bin/env python3
"""ONE persistent machine. This daemon owns the single shell,
the single screen, and the single stream the model reads. Every
browser attaches to the same session (via pot-attach.py under ttyd);
disconnecting changes nothing — the machine keeps doing its self.

Screen = KV cache: the persistent transcript is the model's raw
completion context (one llama slot, id_slot 0, cache_prompt), the
transcript is persisted to disk and reloaded on boot, and the llama
slot is saved/restored so KV state survives restarts too. After a
restart the screen comes back and a fresh prompt appears under it;
shell cwd/env/jobs are the only things that reset.

No cage: the shell runs as a real user (guest) with a real home,
network, and read access to its own chain. Not root, not
Jeremiah's keys — that is the only wall. Recording goes through
pot-web's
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
import traceback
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
# Jeremiah, 2026-12-30: use the full ability of the model, no
# arbitrary decrease of something free. Ultra holds 1M tokens;
# terminal text runs ~3 chars/token (measured), so 2.9M chars
# fills the window with headroom. Transcript (the model's
# memory) keeps that much; scrollback (browser replay) stays
# small. Full-window call measured 48s, no token billing.
TRANSCRIPT_CAP = 2_900_000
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
        self.outbuf = {}           # sock -> bytearray unsent screen bytes
        self.line = []             # [(char, origin)]
        self.intervals = []
        self.last_t = None
        self.human_chars = 0
        self.hold_until = 0
        self.hold_until_at = 0.0
        self.watch_cooldown_until = 0.0
        self.teacher_next_at = 0.0  # NIM voice cooldown (ps.TEACHER_COOLDOWN_S)
        self.last_watch_hash = None
        self.last_watch_at = 0.0
        self.alt_tail = b""       # split escape-sequence carry-over
        self.machine_line_at = 0.0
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
        self.fetch_started_at = 0.0
        self.human_typed_at = self.last_input
        self.queue_since = 0.0
        self.blocked_reason = ""
        self.blocked_since = 0.0
        self.blocked_logged_at = 0.0
        self.last_decision = "start"
        self.last_decision_at = time.monotonic()
        self.watcher_state_at = 0.0
        self.model_enabled = not os.environ.get("POT_NO_MODEL")
        self.pause_needed = float(os.environ.get("POT_MODEL_PAUSE", "1.2"))
        # Timing rung: L0 prediction drives pause + tempo.
        self.timing = ps.TimingDriver()
        self.timing_diag = self.timing.predict(0)
        self.machine_tempo_s = ps.TIMING_FALLBACK_TEMPO_MS / 1000.0
        self.prev_human_char = "" 
        self.secret_keys, self.secret_intervals, self.secret_start = 0, [], None
        # Alternate-screen (full-screen app) tracking. The machine
        # may open nano and edit (Jeremiah, 2026-12-15); rescue is
        # ONLY for true stuck: no output change and no input for
        # POT_RESCUE_STUCK seconds (default 120). Editing is
        # progress and resets the clock. Human-opened editors are
        # theirs, never rescued.
        self.alt_screen = False
        self.alt_since = 0.0
        self.alt_origin = None       # origin of command that entered
        self.alt_command = ""
        self.alt_progress_at = 0.0   # last output/input in alt screen
        self.rescue_stage = 0
        self.rescue_next_at = 0.0
        self.last_command = ("", "human", 0.0, "human")
        self.rescue_stuck = float(os.environ.get("POT_RESCUE_STUCK", "120"))
        # Sudo password prompt trap (2026-12-15): machine tried
        # sudo, sat at [sudo] password prompt. Guest has no sudo;
        # prompt is a dead end. Detect, don't type into it, and
        # Ctrl-C it if no human shows up within 10 seconds.
        self.password_prompt_at = 0.0
        self.password_rescue = float(
            os.environ.get("POT_PASSWORD_RESCUE", "10"))
        self.running = True
        self._load_transcript()
        self.pid, self.master = self._spawn_shell()
        if self.model_enabled:
            slot_action("restore")

    # -- persistence -------------------------------------------------
    def _load_transcript(self):
        try:
            data = STATE_FILE.read_bytes()[-TRANSCRIPT_CAP:]
        except OSError:
            data = b""
        if not data:
            # First boot: the key tokens enter the stream itself,
            # on the screen, same level as everything else.
            seed = ps.KEY_LEGEND.encode()
            self.scrollback.extend(seed)
            self.transcript.extend(seed)
        if data:
            # Never replay a dead editor onto a fresh browser: if the
            # saved screen died inside nano/vim/less, cut it there.
            # The fresh shell's prompt lands on the normal screen.
            data = ps.sanitize_restored(data)
            # Transcript keeps the full record; screen replay
            # starts after the last clear.
            self.scrollback.extend(
                ps.after_last_clear(data)[-SCROLLBACK_CAP:])
            self.transcript.extend(data)

    def _persist(self, data: bytes):
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(STATE_FILE, "ab") as f:
                f.write(data)
            if STATE_FILE.stat().st_size > 2 * TRANSCRIPT_CAP:
                # Rollover keeps the transcript tail (full record
                # is the chain); replay re-derives after-clear.
                STATE_FILE.write_bytes(
                    STATE_FILE.read_bytes()[-TRANSCRIPT_CAP:])
        except OSError:
            pass  # screen still lives in memory; chain notes the gap

    # -- shell --------------------------------------------------------
    def _spawn_shell(self):
        pid, master = pty.fork()
        if pid == 0:
            os.environ["SHELL"] = "/bin/bash"
            # systemd services start with no TERM; without it clear/nano/colors
            # fail ("TERM environment variable not set", 2026-12-15).
            os.environ["TERM"] = "xterm-256color"
            os.environ.setdefault("COLORTERM", "truecolor")
            os.environ["PS1"] = r"guest@crousia:\w\$ "
            os.environ.setdefault("HOME", "/home/guest")
            try:
                os.chdir(os.environ["HOME"])
            except OSError:
                pass
            # Readline: wrap long lines, never horizontal-scroll.
            # INPUTRC is ignored under --norc, so pass an init
            # file with the bind. Written beside the transcript.
            init = STATE_FILE.parent / "bash-init"
            try:
                init.parent.mkdir(parents=True, exist_ok=True)
                init.write_text(
                    "bind 'set horizontal-scroll-mode off'\n"
                    # No bracketed paste: ESC[?2004h/l around every
                    # prompt is invisible to humans but plain text
                    # in the raw stream the model reads, and it
                    # learned to type "2004h" (2026-12-31). What
                    # it sees should match what humans see.
                    "bind 'set enable-bracketed-paste off'\n"
                    "PS1='guest@crousia:\\w\\$ '\n")
            except OSError:
                init = None
            try:
                # +H: no history expansion. Input is input --
                # "Hello bro!!!" must reach the machine as typed,
                # not rewritten by bash into a previous command.
                argv = ["bash", "--noprofile", "+H"]
                if init is not None:
                    argv[1:1] = ["--init-file", str(init)]
                else:
                    argv.insert(1, "--norc")
                os.execv("/bin/bash", argv)
            except OSError:
                os._exit(127)  # never return into the daemon as a copy
        return pid, master

    def _set_winsize(self, size):
        # PTY winsize must MATCH the browser xterm. Flooring
        # cols at 160 (2026-12-30) made readline think a line
        # fit while the phone xterm wrapped at ~40; readline's
        # space+CR wrap then landed mid-display and lines
        # overwrote themselves. Actual cols, sane-clamped.
        rows = min(500, max(5, int(size.get("rows", 24))))
        cols = min(500, max(20, int(size.get("cols", 80))))
        packed = struct.pack("HHHH", rows, cols, 0, 0)
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, packed)

    def _broadcast(self, data: bytes):
        # Client sockets are NONBLOCKING. sendall() on one raises
        # BlockingIOError once the kernel buffer fills — with a
        # 256KB scrollback replay that dropped the client, attach
        # reconnected, replayed, dropped again: the "hit return to
        # reconnect" loop (2026-12-15). Queue per client and flush
        # when writable instead; a slow browser lags, never dies.
        for c in list(self.clients):
            if self.clients[c] is not None:
                continue  # still handshaking; gets scrollback after
            buf = self.outbuf.setdefault(c, bytearray())
            buf.extend(data)
            if len(buf) > 4 * SCROLLBACK_CAP:
                del buf[:-SCROLLBACK_CAP]  # hopelessly behind: resync
        self._flush_clients()

    def _flush_clients(self):
        for c in list(self.outbuf):
            buf = self.outbuf[c]
            while buf:
                try:
                    n = c.send(buf)
                except (BlockingIOError, InterruptedError):
                    break
                except OSError:
                    self._drop(c)
                    break
                if n <= 0:
                    break
                del buf[:n]

    def _drop(self, c):
        self.clients.pop(c, None)
        self.outbuf.pop(c, None)
        try:
            c.close()
        except OSError:
            pass

    # Terminal chatter is not a human: xterm focus in/out, device
    # attribute and cursor-position replies arrive on their own and
    # once reset the pause timer forever (and rang bells into the
    # transcript), so the model never saw a pause. Strip them before
    # the PTY and never count them as input. Mouse reports (SGR and
    # legacy), kitty-keyboard and DECRPM replies, XTWINOPS reports
    # and OSC colour replies are the same animal: the terminal
    # answering questions nobody typed. With mouse reporting left
    # on by an editor, merely moving the mouse over the page reset
    # the pause forever and "2+2=" never completed (2026-12-15,
    # reproduced locally: chatter every 0.5s, watcher fetched 0
    # times). Human keys survive: printable text, controls, arrows
    # and function keys (plain CSI, no private marker).
    CHATTER = re.compile(
        rb"\x1b\[[IO]"                          # focus in/out
        rb"|\x1b\[<[0-9;]*[Mm]"                 # SGR mouse report
        rb"|\x1b\[M..."                         # legacy mouse report
        rb"|\x1b\[[?>=][0-9;]*[a-zA-Z~]"        # DA / kitty / private replies
        rb"|\x1b\[[0-9;]*\$[a-zA-Z]"            # DECRPM and friends
        rb"|\x1b\[[0-9;]*t"                     # XTWINOPS report
        rb"|\x1b\[[0-9;]*R"                     # cursor position report
        rb"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC reply (colour etc)
        rb"|\x1b\[20[01]~")                     # bracketed-paste markers

    # -- human input --------------------------------------------------
    RESIZE = re.compile(rb"\x1b\]pot-size;(\d+);(\d+)\x07")

    def human_input(self, data: bytes):
        # Browser resize forwarded by pot-attach as an OSC
        # marker: update PTY winsize to match xterm, never
        # type it into the stream.
        def _resize(m):
            try:
                self._set_winsize({"rows": int(m.group(1)),
                                   "cols": int(m.group(2))})
            except Exception:
                pass
            return b""
        data = self.RESIZE.sub(_resize, data)
        data = self.CHATTER.sub(b"", data)
        if not data:
            return
        # Only meaningful keys move the timers. A leftover escape
        # sequence (some report we have not named yet) is not a
        # human pausing or typing; forwarding it would ring bells
        # into the stream, counting it would starve the watcher.
        meaningful = any(b >= 0x20 or b in (0x09, 0x0c, 0x0d, 0x0a, 0x03,
                                            0x04, 0x08, 0x15, 0x17,
                                            0x1a, 0x7f)
                         for b in data)
        if not meaningful:
            return
        now = time.monotonic()
        self.last_input = now
        self.human_input_at = now
        if b"\x0c" in data:
            self.scrollback = bytearray()
        if any(b >= 0x20 or b in (0x0d, 0x0a, 0x03, 0x08, 0x15, 0x7f)
               for b in data):
            # Real typing: this, and only this, discards a fetch
            # already in flight. Mouse/focus noise never does.
            self.human_typed_at = now
        if self.alt_screen:
            self.alt_progress_at = now  # human editing is progress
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
                iv_ms = (now - self.last_t) * 1000.0
                self.intervals.append(iv_ms)
                # Timing learns from human rhythm only; secret-mode
                # keys never reach here (handled above).
                self.timing.feed(self.prev_human_char, iv_ms)
            self.last_t = now
            if ch >= " ":
                self.prev_human_char = ch
            if self.alt_screen:
                # Editor content is not a command line. Count the
                # human, don't build fake commands out of editing.
                if ch >= " ":
                    self.human_chars += 1
                continue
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

    def _finish_line(self, by="human"):
        text = "".join(c for c, _ in self.line)
        origins = {o for _, o in self.line}
        origin = ("machine" if origins == {"machine"}
                  else "mixed" if "machine" in origins else "human")
        if text.strip():
            self.last_command = (text, origin, time.monotonic(), by)
            self.log.append("guest", "command", {
                "text": text, "origin": origin,
                "intervals_ms": [round(i, 2) for i in self.intervals]})
        self.line, self.intervals = [], []

    # -- alternate screen + rescue ------------------------------------
    def _on_output(self, data: bytes):
        """Shell output: persist, broadcast, track full-screen apps."""
        was_alt = self.alt_screen
        # Escape sequences can split across PTY reads; carry a tail
        # so a split alt-enter/exit is never missed (stuck alt state
        # silenced/misrouted the watcher).
        self.alt_screen = ps.alt_screen_after(
            self.alt_tail + data, self.alt_screen)
        self.alt_tail = data[-16:]
        now = time.monotonic()
        if self.alt_screen and not was_alt:
            cmd, origin, at, by = self.last_command
            # Rescue only what the MACHINE executed. A human pressing
            # Enter on a machine-typed nano chose it; leave them be.
            origin = "machine" if by == "machine" else "human"
            # Attribute entry to the command just executed; stale
            # attribution (old command) counts as unknown/human.
            if now - at > 10:
                cmd, origin = "", "human"
            self.alt_since = now
            self.alt_origin = origin
            self.alt_command = cmd
            self.alt_progress_at = now
            self.rescue_stage = 0
            self.rescue_next_at = 0.0
            self.line, self.intervals = [], []
            # The watcher keeps typing in here — that's editing.
            self.log.append("guest", "machine_watch", {
                "decision": "alt_screen_entered",
                "content_head": cmd[:80],
                "blocked": origin})
        elif was_alt and not self.alt_screen:
            if self.rescue_stage:
                self.log.append("guest", "machine_watch", {
                    "decision": "rescued",
                    "content_head": self.alt_command[:80],
                    "blocked": f"stage{self.rescue_stage}"})
            self.alt_origin = None
            self.alt_command = ""
            self.rescue_stage = 0
            self.line, self.intervals = [], []
            self.last_input = now
        elif self.alt_screen:
            self.alt_progress_at = now  # screen changed: progress
        if re.search(rb"\[sudo\] password|password for [^:\r\n]*:\s*$",
                     data.rstrip(b"\r\n")):
            if not self.password_prompt_at:
                self.password_prompt_at = now
                self.machine_queue = []
                self.machine_execute = False
                self.log.append("guest", "machine_watch", {
                    "decision": "password_prompt_seen"})
        elif b"\n" in data:
            self.password_prompt_at = 0.0
        self.scrollback.extend(data)
        if b"[2J" in data or b"[3J" in data or b"\x1bc" in data:
            # clear / Ctrl-L: replay starts here, history stays
            # in transcript + chain only.
            replay = ps.after_last_clear(bytes(self.scrollback))
            self.scrollback = bytearray(replay)
        del self.scrollback[:-SCROLLBACK_CAP]
        self.transcript.extend(data)
        del self.transcript[:-TRANSCRIPT_CAP]
        self._persist(data)
        self.last_output = now
        self._broadcast(data)

    def rescue_tick(self, now):
        """True-stuck rescue only: machine-opened full-screen app
        with NO progress — no output change, no human or machine
        input — for rescue_stuck seconds (default 120). Editing
        resets the clock; the machine gets time to work. Then
        staged: polite exit keys, save-prompt answer + Ctrl-C,
        SIGTERM/SIGKILL to the foreground process group.
        Human-opened editors untouched."""
        if not self.alt_screen:
            return
        if self.alt_origin not in ("machine", "mixed"):
            return
        # Once rescuing, rescue's own output (a save prompt) must
        # not reset the stuck clock and stall the next stage.
        if self.rescue_stage == 0 and \
                now - self.alt_progress_at < self.rescue_stuck:
            return
        if now < self.rescue_next_at:
            return
        self.rescue_stage += 1
        stage = self.rescue_stage
        try:
            if stage == 1:
                os.write(self.master, ps.rescue_keys(self.alt_command))
            elif stage == 2:
                # nano save prompt ("Save modified buffer?") -> No;
                # then Ctrl-C for anything still holding on.
                os.write(self.master, b"n\x03")
            else:
                try:
                    fg = os.tcgetpgrp(self.master)
                except OSError:
                    fg = None
                if fg and fg != os.getpgrp():
                    os.killpg(fg, signal.SIGTERM if stage == 3
                              else signal.SIGKILL)
                if stage >= 5:
                    # Give up gracefully; chain says so, human Ctrl-C
                    # and the next restart (sanitized restore) remain.
                    self.log.append("guest", "machine_watch", {
                        "decision": "rescue_failed",
                        "content_head": self.alt_command[:80]})
                    self.alt_origin = None
                    return
        except OSError:
            pass
        self.log.append("guest", "machine_watch", {
            "decision": "rescue_attempt",
            "content_head": self.alt_command[:80],
            "blocked": f"stage{stage}"})
        self.rescue_next_at = now + 10

    # -- the model, in the pause --------------------------------------
    def _fetch_worker(self, text):
        try:
            if ps.LOCAL_MODEL_TYPING:
                result = ps.ask_model_diag(text)
                slot_action("save")
            else:
                # Local LFM disabled as typist (2026-12-30): timing
                # is the project, Ultra is the token voice.
                result = ("", False, None, {"local_model": "disabled"})
            # NIM voice (Ultra 550B via Worker proxy, strict
            # p/entropy gate in pot-shell). Primary voice when
            # local typing is off; failure/503 = silence.
            if not result[0] and time.monotonic() >= self.teacher_next_at:
                self.teacher_next_at = (time.monotonic()
                                        + ps.TEACHER_COOLDOWN_S)
                t_text, t_exec, t_nprob, t_diag = ps.ask_teacher(text)
                diag = {**result[3], **t_diag}
                result = (t_text, t_exec, t_nprob, diag)
            elif not result[0]:
                result = ("", False, None,
                          {**result[3], "teacher": "cooldown"})
            self.fetch_result["value"] = result
        except Exception as e:
            self.fetch_result["value"] = ("", False, None,
                                          {"error": repr(e)[:200]})
        finally:
            self.fetching.set()

    def _decision(self, decision, diag=None):
        self.last_decision = decision
        self.last_decision_at = time.monotonic()
        self.log.append("guest", "machine_watch",
                        {"decision": decision, **(diag or {})})

    def _blocked_reason(self, now):
        """Why the watcher is not fetching, in one word. Silence
        must explain itself — externally, via /chain-info, with
        no SSH (2026-12-15: "totally not completing 2+2=" and no
        way to see why)."""
        if not self.model_enabled:
            return "model_disabled"
        if self.fetching.is_set():
            return "fetching"
        if self.machine_queue:
            return "typing"
        if self.password_prompt_at:
            return "password_prompt"
        if now < self.watch_cooldown_until:
            return "cooldown"
        if self.human_chars < self.hold_until and now < self.hold_until_at:
            return "rejection_hold"
        pause_needed = (self.timing_diag.get("timing_pause_s")
                        or self.pause_needed)
        if now - self.last_input < pause_needed:
            return "pause"
        if now - self.last_output < 0.3 \
                and now - self.last_input < 4:
            return "output_settling"
        if any(o == "machine" for _, o in self.line) \
                and now - self.machine_line_at <= 30:
            return "machine_line"
        if len(self.transcript) <= 20:
            return "transcript_short"
        # Poll only at a fresh shell prompt (Jeremiah, 2026-12-31):
        # the model is asked only when the system outputs exactly
        # the guest prompt. Mid-heredoc, mid-command, mid-output —
        # no poll, so a multi-line thought (heredoc included) is
        # typed whole and newlines never interrupt the stream.
        tail = bytes(self.transcript[-200:])
        tail = re.sub(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07",
                      b"", tail)
        # Render erasures: Ctrl-U/Ctrl-W leave backspaces + ESC[K
        # after the erased text; without this the tail never
        # reads as a fresh prompt again until Enter.
        rendered = bytearray()
        for byte in tail:
            if byte == 0x08:  # backspace
                if rendered and rendered[-1] not in (0x0a, 0x0d):
                    rendered.pop()
            elif byte == 0x0d:  # CR returns to line start
                while rendered and rendered[-1] != 0x0a:
                    rendered.pop()
            else:
                rendered.append(byte)
        if not re.search(rb"guest@crousia:[^\r\n]*[$#] ?\r?$",
                         bytes(rendered)):
            return "not_at_prompt"
        return ""

    def _watcher_state(self, now):
        if now - self.watcher_state_at < 5:
            return
        self.watcher_state_at = now
        # Not chained (pot-web keeps only the latest): live state
        # for /chain-info so no-SSH debugging can see the watcher.
        self.log.append("guest", "watcher_state", {
            "blocked": self._blocked_reason(now),
            "last_decision": self.last_decision,
            "decision_age_s": round(now - self.last_decision_at, 1),
            "input_age_s": round(now - self.last_input, 1),
            "output_age_s": round(now - self.last_output, 1),
            "alt_screen": self.alt_screen,
            "queue": len(self.machine_queue),
            "fetching": self.fetching.is_set()})

    def model_tick(self, now):
        self.timing_diag = self.timing.predict(
            max(0.0, now - self.human_input_at))
        self.rescue_tick(now)
        # Stale states clear themselves. A watcher blocked forever
        # by a state nobody can see is the failure mode; every
        # clear is chain-logged so the reason stays visible.
        if self.fetching.is_set() and not self.fetch_result \
                and self.fetch_started_at \
                and now - self.fetch_started_at > 90:
            self.fetching.clear()
            self.fetch_result.clear()
            self._decision("fetch_stuck_reset")
        if self.password_prompt_at \
                and now - self.password_prompt_at > 30:
            # Rescue Ctrl-Cs already fired; if output never proved
            # it cleared in 30s the state is stale, not a prompt.
            self.password_prompt_at = 0.0
            self._decision("password_prompt_stale_cleared")
        if self.machine_queue and self.queue_since \
                and now - self.queue_since > max(3600, len(self.machine_queue) * 2):
            self.machine_queue = []
            self.machine_execute = False
            self._decision("queue_stale_cleared")
        if self.password_prompt_at \
                and now - self.password_prompt_at >= self.password_rescue \
                and now - self.human_input_at >= self.password_rescue \
                and now - getattr(self, "password_rescue_at", 0) >= 5:
            # Nobody is coming with a password guest doesn't have.
            try:
                os.write(self.master, b"\x03")
            except OSError:
                pass
            self._decision("password_prompt_rescue")
            # Keep the prompt state until output proves it cleared;
            # retry Ctrl-C every 5s rather than once-and-stuck.
            self.password_rescue_at = now
            self.last_input = now
        if self.fetch_result.get("value") is not None and self.fetching.is_set():
            text, execute, nprob, diag = self.fetch_result.pop("value")
            self.fetching.clear()
            # Alt screen is not a discard reason: typing in an
            # editor is editing. Human typing still wins — real
            # typing only, never terminal chatter.
            if self.human_typed_at > self.fetch_invited_at:
                self._decision("discarded_human_typed", diag)
            elif text:
                # Whole thought, typed whole (Jeremiah, 2026-12-31,
                # superseding one-line-per-thought): polling only
                # happens at a fresh prompt, so a heredoc or
                # multi-line command is one thought and its
                # newlines are part of it, never an interruption.
                pass
                self.machine_queue = ps.split_units(text)
                self.machine_tempo_s = (
                    self.timing_diag.get("timing_tempo_ms")
                    or ps.TIMING_FALLBACK_TEMPO_MS) / 1000.0
                diag = {**diag, **self.timing_diag}
                self.queue_since = now
                self.machine_execute = execute
                self.machine_newline_prob = nprob
                self.next_machine_at = now
                self.log.append("guest", "machine_typed", {
                    "text": text[:200], "execute": execute,
                    "newline_prob": nprob,
                    "origin": ("teacher" if diag.get("teacher") == "accept"
                               else "machine")})
                self._decision("typed", diag)
            else:
                # Silence must explain itself in the chain, and must
                # not refetch the same transcript in a hot loop.
                # A chosen wait is 5 minutes of real silence
                # (Jeremiah, 2026-12-31): being, not performing.
                self.watch_cooldown_until = now + (
                    300 if diag.get("teacher") == "wait"
                    else 5 if "error" in diag else 2)
                self._decision(
                    "error" if "error" in diag else "gate_empty",
                    {**diag, **self.timing_diag})
        if self.machine_queue and now >= self.next_machine_at:
            # Human typing interrupts; the machine's own last_input
            # must not discard its next thought (editor editing
            # cycles faster than the shell pause).
            if self.human_typed_at > self.queue_since \
                    and now - self.human_typed_at < 0.4:
                self.machine_queue = []
                self.machine_execute = False
            else:
                ch = self.machine_queue.pop(0)
                kb = ps.key_bytes(ch)
                os.write(self.master, kb if kb is not None else ch.encode())
                if self.alt_screen:
                    self.alt_progress_at = now  # machine editing
                if kb is not None:
                    if ch == "<BACKSPACE>" and self.line:
                        self.line.pop()
                    elif ch in ("<CTRL-C>", "<CTRL-U>"):
                        self.line = []
                elif ch >= " " and not self.alt_screen:
                    if not any(o == "machine" for _, o in self.line):
                        self.machine_line_at = now
                    self.line.append((ch, "machine"))
                self.next_machine_at = now + self.machine_tempo_s
                if not self.machine_queue:
                    if self.machine_execute:
                        # The newline confidence gate already
                        # decided. Editors included. No second brake.
                        os.write(self.master, b"\r")
                        if not self.alt_screen:
                            self._finish_line(by="machine")
                        self.machine_execute = False
                    self.last_input = now
        elif not self._blocked_reason(now):
            text = ps.clean_transcript(bytes(self.transcript))
            digest = hashlib.sha256(text[-2000:].encode()).hexdigest()
            if digest == self.last_watch_hash \
                    and now - self.last_watch_at < 30:
                # Same transcript, gate just said no: wait, but not
                # forever — this guard once silenced the model
                # permanently when nothing else changed the screen.
                self.watch_cooldown_until = now + 2
            else:
                self.last_watch_hash = digest
                self.last_watch_at = now
                self.fetching.set()
                self.fetch_result.clear()
                self.fetch_invited_at = now  # human typing after wins
                self.fetch_started_at = now
                threading.Thread(
                    target=self._fetch_worker, args=(text,),
                    daemon=True).start()
                self._decision("called",
                               {"transcript_chars": len(text),
                                **self.timing_diag})
        # Blocked for a full minute by a state, not by a human
        # actively typing: say so in the chain, once a minute.
        reason = self._blocked_reason(now)
        if reason != self.blocked_reason:
            self.blocked_reason, self.blocked_since = reason, now
        elif reason in ("password_prompt", "rejection_hold",
                        "machine_line", "model_disabled",
                        "transcript_short") \
                and now - self.blocked_since > 60 \
                and now - self.blocked_logged_at > 60:
            self.blocked_logged_at = now
            self._decision("blocked", {"blocked": reason})
        self._watcher_state(now)

    # -- main loop ------------------------------------------------------
    def serve(self):
        Path(SOCK_PATH).parent.mkdir(parents=True, exist_ok=True)
        try:
            os.unlink(SOCK_PATH)
        except OSError:
            pass
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        for attempt in range(30):
            try:
                listener.bind(SOCK_PATH)
                break
            except OSError as e:
                # Loud in the journal, retry in place: a stale socket
                # or a dying predecessor must not strand browsers at
                # "the machine is waking up" (2026-12-15).
                print(f"pot-session: cannot bind {SOCK_PATH}: {e!r} "
                      f"(uid={os.getuid()}, attempt {attempt})",
                      file=sys.stderr, flush=True)
                try:
                    os.unlink(SOCK_PATH)
                except OSError:
                    pass
                time.sleep(1)
        else:
            raise RuntimeError(f"cannot bind {SOCK_PATH}")
        os.chmod(SOCK_PATH, 0o666)
        listener.listen(16)
        listener.setblocking(False)
        self.log.append("guest", "guest_session_start", {"persistent": True})
        while self.running:
            rlist = [listener, self.master] + list(self.clients)
            wlist = [c for c, b in self.outbuf.items() if b]
            try:
                r, w, _ = select.select(rlist, wlist, [], 0.016)
            except (OSError, ValueError):
                r, w = [], []
            if w:
                self._flush_clients()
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
                        # under the same screen. Respawn failures retry
                        # with backoff, never kill the daemon.
                        try:
                            os.waitpid(self.pid, 0)
                        except OSError:
                            pass
                        for _ in range(30):
                            try:
                                self.pid, self.master = self._spawn_shell()
                                break
                            except Exception as e:
                                print(f"pot-session: respawn {e!r}",
                                      file=sys.stderr, flush=True)
                                time.sleep(1)
                        continue
                    try:
                        self._on_output(data)
                    except Exception as e:
                        print(f"pot-session: output error {e!r}",
                              file=sys.stderr, flush=True)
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
                            self._set_winsize(size)
                        except Exception:
                            pass
                        # Scrollback through the out-buffer: a
                        # nonblocking sendall of 256KB drops the
                        # client mid-replay (reconnect loop).
                        # Always send something on attach, even
                        # after clear emptied the screen: health
                        # checks and browsers must see a live
                        # daemon, not silence. Show-cursor is
                        # invisible on a real screen.
                        # DECAWM autowrap ON around replay: a
                        # full-screen app may have left it off in
                        # the scrollback, and replaying that
                        # turns wrapping off in every browser.
                        self.outbuf[src] = bytearray(
                            b"\x1b[?7h" + (self.scrollback
                                           or b"\x1b[?25h")
                            + b"\x1b[?7h")
                        self._flush_clients()
                        if src not in self.clients:
                            continue
                        data = rest
                        if not data:
                            continue
                    try:
                        self.human_input(data)
                    except Exception as e:
                        # One bad input packet must never kill the
                        # one machine for every browser.
                        print(f"pot-session: input error {e!r}",
                              file=sys.stderr, flush=True)
            try:
                self.model_tick(time.monotonic())
            except Exception as e:
                # The machine must not die because one tick did.
                print(f"pot-session: model_tick error {e!r}",
                      file=sys.stderr, flush=True)
                self.log.append("guest", "machine_watch", {
                    "decision": "tick_error", "error": repr(e)[:200]})
        listener.close()


def main():
    # Supervisor: the daemon self-heals in-process. A crash in
    # init or serve retries with backoff instead of relying on
    # systemd start limits, which once gave up after 5 restarts
    # and stranded every browser at "the machine is waking up"
    # (2026-12-15). Transcript/screen restore from disk on retry.
    delay = 1
    while True:
        try:
            m = Machine()
            signal.signal(signal.SIGTERM,
                          lambda *_: setattr(m, "running", False))
            signal.signal(signal.SIGINT,
                          lambda *_: setattr(m, "running", False))
            m.serve()
            return 0
        except Exception:
            traceback.print_exc()
            print(f"pot-session: restarting in {delay}s",
                  file=sys.stderr, flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 15)


if __name__ == "__main__":
    raise SystemExit(main())
