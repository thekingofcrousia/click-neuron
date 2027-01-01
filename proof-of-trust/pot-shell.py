#!/usr/bin/env python3
"""Session wrapper: a PTY proxy that records keystroke timing and
command lines into the hash chain, feeding L0/L3.

Two doors, same recorder:
- Jeremiah via SSH (sshd ForceCommand): writes the chain directly.
- Anyone via the web terminal: runs as sandboxed `guest`, sends
  events over a Unix socket to pot-web, which is the only writer.
  Guest never touches chain state, Jeremiah's home, or /etc.
  Guest sessions time out (POT_SESSION_TIMEOUT / POT_IDLE_TIMEOUT).

Password safety: when the terminal echo is OFF (password prompt), the
characters are NEVER recorded — only count, duration, and intervals.
That is a hard line, enforced here and again in ChainLog.
"""
import fcntl
import json
import socket as _socket
import os
import pty
import select
import math
import re
import signal
import struct
import threading
import urllib.request
import sys
import termios
import time

STATE = "/var/lib/proof-of-trust"
RECORD_SOCKET = os.environ.get("POT_RECORD_SOCKET",
                               "/run/proof-of-trust/record.sock")


class SocketRecorder:
    """Guest mode: tell pot-web; never touch the chain file."""

    def __init__(self):
        self.sock = None
        self._retry_at = 0.0
        self._connect()

    def _connect(self):
        try:
            self.sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            self.sock.settimeout(5)
            self.sock.connect(RECORD_SOCKET)
        except OSError:
            self.sock = None  # toy still works unrecorded; chain notes gap

    def append(self, user, kind, data=None):
        # user is forced to "guest" by pot-web regardless.
        if kind == "ssh_session_start":
            kind = "guest_session_start"
        elif kind == "ssh_session_end":
            kind = "guest_session_end"
            data = {}
        # Reconnect, never give up forever: the record connection
        # once died on a 30s idle timeout and every watcher
        # decision after that vanished from the chain, so silence
        # had no explanation anywhere (2026-12-15). Retry at most
        # every 5s so a down pot-web cannot stall the stream.
        if self.sock is None:
            if time.monotonic() < self._retry_at:
                return
            self._retry_at = time.monotonic() + 5
            self._connect()
            if self.sock is None:
                return
        try:
            self.sock.sendall((json.dumps(
                {"kind": kind, "data": data or {}}) + "\n").encode())
        except OSError:
            self.sock = None
            self._retry_at = time.monotonic() + 1
            self._connect()
            if self.sock is not None:
                try:
                    self.sock.sendall((json.dumps(
                        {"kind": kind, "data": data or {}}) + "\n").encode())
                except OSError:
                    self.sock = None


def secret_mode(fd: int) -> bool:
    """True at a real password prompt: echo OFF and canonical ON
    (sudo, read -s). Bash readline also turns echo off while editing
    but in raw mode (canonical OFF) — that is ordinary typing and
    must be recorded as commands, not mistaken for a secret."""
    try:
        lflag = termios.tcgetattr(fd)[3]
        return not (lflag & termios.ECHO) and bool(lflag & termios.ICANON)
    except Exception:
        return False


# ------------------------------------------------------------------
# The model in the stream. One stream of consciousness: prompt,
# typed commands, output — every symbol on the page is the model's
# context, raw completion, no chat template, no tool calls. In a
# real pause it continues the stream by typing at human tempo.
# Confidence gate is ENTROPY-BASED (Jeremiah, 2026-12-15: "is the
# system entropy based yet?" — now yes). Top-token probability alone
# cannot tell these apart:
#   "the" 40% / "a" 35% / "this" 20%  — knows it's an article,
#       fork between near-equals. That is not ignorance. WRITE.
#   "the" 40% / then 500 tokens at 0.1% — genuinely lost about
#       everything else. PAUSE.
# So each token is scored from its whole top-k distribution:
#   entropy  H = -sum(p_i log2 p_i) over top-k, tail mass as one
#            extra outcome (a lower bound; the tail is really many
#            small outcomes, which only raises H — tail mass is
#            therefore also charged separately below).
#   margin   p1 - p2: a clear winner vs a coin flip.
#   tail     1 - sum(top-k): probability mass the model spread
#            over everything we cannot even see. Heavy tail = lost.
#   score    certainty in [0,1]: concentrated mass, discounted by
#            normalized entropy. Concentrated-but-forked (article
#            case) scores ~0.26 and writes; flat-tail scores <0.15
#            and pauses; a decided token scores >0.5.
# THE NEWLINE GATE: a model newline only executes if the newline's
# distribution is decided (score + margin), not merely if the
# sampled newline token was probable; below the bar the command
# sits typed-but-unexecuted for the human's own Enter, or erasure.
# Temperature is 0 when asking: the typed token IS the top token,
# so the distribution we gate on is the distribution we act on.
# No random distribution. (Jeremiah, 2026-12-13.)
GATE = {"window": 5, "start_avg": 0.20, "floor": 0.10,
        "hard_floor": 0.02, "newline_bar": 0.50,
        "newline_score": 0.30, "tail_max": 0.65}


def distribution_metrics(t):
    """One completion_probabilities entry -> entropy/margin/tail/
    score. Falls back to plain probability when the server sent no
    top_logprobs (old shape / tests): score = p, entropy unknown."""
    lp = t.get("logprob")
    p_sampled = math.exp(lp) if isinstance(lp, (int, float)) else None
    tops = []
    for e in t.get("top_logprobs") or []:
        elp = e.get("logprob") if isinstance(e, dict) else None
        if isinstance(elp, (int, float)):
            tops.append(math.exp(elp))
    tops.sort(reverse=True)
    if not tops:
        return {"p1": p_sampled, "p2": None, "margin": None,
                "entropy": None, "tail": None,
                "score": p_sampled}
    mass = min(sum(tops), 1.0)
    tail = max(0.0, 1.0 - mass)
    # Entropy in nats. The unseen tail is NOT one outcome: it is
    # spread over the rest of the vocabulary, and that spread is
    # exactly the lostness. Charge it as tail mass spread over
    # ~32k unseen tokens: -tail * ln(tail / 32768). A 5% tail adds
    # ~0.67 nats; a 57% tail adds ~6.2. Article fork (40/35/20)
    # lands H~1.75; flat tail (40% + dust) H~6.8; decided H~0.6.
    h_nat = -sum(p * math.log(p) for p in tops if p > 0)
    if tail > 1e-9:
        h_nat += -tail * math.log(tail / 32768)
    entropy = h_nat / math.log(2)  # bits, for the chain log
    # The sampled token must itself be believable: at temperature 0
    # it is p1; if a server ever samples past the gate, a token the
    # model itself ranks near-zero never types, however decided the
    # distribution was about something else.
    believable = 1.0
    if p_sampled is not None and tops[0] > 0:
        believable = min(1.0, p_sampled / tops[0] * 2)
    # exp(-H/2): article fork ~0.40 (writes), flat tail ~0.01
    # (pauses), decided token ~0.7. Effective options = exp(H).
    score = mass * math.exp(-h_nat / 2) * believable
    # Heavy unseen tail is lostness the entropy lower bound hides.
    if tail > GATE["tail_max"]:
        score = min(score, 0.05)
    return {"p1": tops[0], "p2": tops[1] if len(tops) > 1 else 0.0,
            "margin": tops[0] - (tops[1] if len(tops) > 1 else 0.0),
            "entropy": round(entropy, 3), "tail": round(tail, 3),
            "score": score}

# Control keys are their own tokens, distinct from literal text:
# the model outputs <CTRL-C> to mean the key, and ^ stays a caret.
# Token-level distinction is the known solution — no guessing from
# punctuation. Same confidence gate applies to key tokens.
KEY_TOKEN = re.compile(
    r"<CTRL-[A-Z]>|<ALT-.>|<ESC>|<TAB>|<ENTER>|<BACKSPACE>"
    r"|<UP>|<DOWN>|<LEFT>|<RIGHT>")
KEY_LEGEND = ("[keys you can type: <CTRL-C> <CTRL-D> <CTRL-X> "
              "<CTRL-Z> <CTRL-U> <ESC> <TAB> <ENTER> <BACKSPACE> "
              "<UP> <DOWN> <LEFT> <RIGHT>]\n")

def key_bytes(unit: str):
    """PTY bytes for a key token, or None if unit is plain text."""
    if unit == "<ESC>":
        return b"\x1b"
    if unit == "<TAB>":
        return b"\t"
    if unit == "<ENTER>":
        return b"\r"
    if unit == "<BACKSPACE>":
        return b"\x7f"
    if unit in ("<UP>", "<DOWN>", "<LEFT>", "<RIGHT>"):
        return {"<UP>": b"\x1b[A", "<DOWN>": b"\x1b[B",
                "<LEFT>": b"\x1b[D", "<RIGHT>": b"\x1b[C"}[unit]
    m = re.fullmatch(r"<CTRL-([A-Z])>", unit)
    if m:
        return bytes([ord(m.group(1)) - 64])
    m = re.fullmatch(r"<ALT-(.)>", unit)
    if m:
        return b"\x1b" + m.group(1).encode()
    return None

def split_units(text: str):
    """Split gated text into typing units: key tokens whole,
    everything else one character at a time."""
    units, pos = [], 0
    for m in KEY_TOKEN.finditer(text):
        units.extend(text[pos:m.start()])
        units.append(m.group(0))
        pos = m.end()
    units.extend(text[pos:])
    return units

def first_line_only(text: str):
    """One thought, one line (Jeremiah, 2026-12-30). A response
    queued whole types blind past its first Enter: line one
    executes, the rest of the same thought keeps typing without
    seeing the output. Keep up to and including the first
    newline, drop the remainder; the next thought requires a
    fresh watcher call after output settles. Returns
    (kept_text, dropped_chars)."""
    for i, ch in enumerate(text):
        if ch in "\n\r":
            return text[:i + 1], len(text) - (i + 1)
    return text, 0
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]")

def clean_transcript(raw: bytes) -> str:
    """The stream, as-is. VM output is model input at the same
    level model output is VM input: one symbol stream both
    directions, ANSI and all. No translation layer."""
    return raw.decode("utf-8", "replace")

# Interactive / full-screen / hanging commands EXECUTE through the
# same newline confidence gate as everything else (Jeremiah,
# 2026-12-15: "if it is capable of doing this stuff then let it do
# it"). The machine may open nano, edit, and save with <CTRL-X>.
# interactive_reason() now only names what kind of room it entered,
# for rescue attribution if it truly gets stuck — it is not a brake.
INTERACTIVE = {
    "nano", "pico", "vim", "vi", "nvim", "view", "emacs", "emacsclient",
    "less", "more", "most", "top", "htop", "btop", "atop", "man", "info",
    "mutt", "neomutt", "irssi", "weechat", "tmux", "screen", "ssh",
    "telnet", "ftp", "sftp", "mysql", "psql", "sqlite3", "redis-cli",
    "mongo", "mongosh", "ranger", "mc", "lynx", "w3m", "links",
    "alsamixer", "nmtui", "raspi-config", "visudo", "crontab", "watch",
    "yes", "dmesg", "tcpdump", "journalctl", "tail", "ping", "sleep",
    "cat", "read", "nc", "netcat", "socat", "openssl", "gdb", "lldb",
}
# Bare interpreters are REPLs; with a script argument they run and exit.
REPL_BARE = {"python", "python3", "ipython", "node", "irb", "ruby",
             "lua", "php", "perl", "R", "julia", "ghci", "erl", "iex"}

def _segment_reason(seg):
    toks = seg.strip().split()
    # Skip env assignments and harmless prefixes.
    while toks and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0])
                    or toks[0] in ("sudo", "command", "builtin", "exec",
                                   "time", "nice", "nohup", "stdbuf")):
        toks.pop(0)
        if toks and toks[0].startswith("-"):
            toks.pop(0)
    if not toks:
        return None
    cmd = toks[0].rsplit("/", 1)[-1]
    args = toks[1:]
    if cmd in REPL_BARE:
        if not args or "-i" in args or "--interactive" in args:
            return f"{cmd} REPL"
        if "-m" in args and "pdb" in args:
            return f"{cmd} debugger"
        return None
    if cmd == "git" and args and args[0] in ("log", "diff", "show",
                                             "add"):
        return "git pager/interactive" if args[0] != "add" or "-p" in args \
            or "--patch" in args else None
    if cmd not in INTERACTIVE:
        return None
    # Some of these only hang in specific forms; let the safe forms run.
    if cmd == "sleep":
        try:
            secs = float(re.sub(r"[smhd]$", "", args[0])) if args else 0
            mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(
                args[0][-1:], 1) if args else 1
        except (ValueError, IndexError):
            return "sleep"
        return "long sleep" if secs * mult > 5 else None
    if cmd == "tail":
        return "tail --follow" if any(
            a in ("-f", "-F", "--follow") or a.startswith("--follow=")
            for a in args) else None
    if cmd == "ping":
        return None if "-c" in args else "ping without count"
    if cmd == "journalctl":
        return "journalctl --follow" if "-f" in args or "--follow" in args \
            else None
    if cmd == "dmesg":
        return "dmesg --follow" if "-w" in args or "--follow" in args \
            else None
    if cmd == "cat":
        return "cat reading stdin" if not args else None
    if cmd == "crontab":
        return "crontab -e" if "-e" in args else None
    if cmd in ("nc", "netcat", "socat"):
        return f"{cmd} listener/session" if any(
            a.startswith("-") and "l" in a for a in args) or not args \
            else None
    if cmd == "openssl":
        return "openssl interactive" if not args or args[0] in (
            "s_client", "s_server") else None
    return cmd

def interactive_reason(command: str):
    """What kind of interactive room this command opens, or None.
    Naming only — execution is the newline gate's business.
    Checks every segment of a compound command — `echo hi; nano x`
    is still nano."""
    if not command or not command.strip():
        return None
    if re.search(r"\bwhile\s+(true|:)\b|\bfor\s*\(\s*;\s*;", command):
        return "infinite loop"
    for seg in re.split(r";|&&|\|\||\||\n", command):
        reason = _segment_reason(seg)
        if reason:
            return reason
    return None

# Alternate-screen enter/exit (DECSET/DECRST 47/1047/1049): the
# signature of a full-screen app taking the terminal.
ALT_ENTER = re.compile(rb"\x1b\[\?(?:47|1047|1049)h")
ALT_EXIT = re.compile(rb"\x1b\[\?(?:47|1047|1049)l")
ALT_ANY = re.compile(rb"\x1b\[\?(?:47|1047|1049)[hl]")

def alt_screen_after(data: bytes, current: bool) -> bool:
    """Fold output bytes into alternate-screen state, in order."""
    for m in ALT_ANY.finditer(data):
        current = m.group(0).endswith(b"h")
    return current

# Clear screen (clear command, Ctrl-L redraw): ESC[2J / ESC[3J,
# or RIS full reset. Replay must respect it — reconnecting after
# `clear` once replayed all pre-clear history (2026-12-15). The
# transcript and chain keep the full record; only the screen
# replay starts after the last clear.
CLEAR_SEQ = re.compile(rb"\x1b\[[23]J|\x1bc")

def after_last_clear(data: bytes) -> bytes:
    """Screen replay bytes: everything after the last clear."""
    last = None
    for m in CLEAR_SEQ.finditer(data):
        last = m
    return data[last.end():] if last else data

def sanitize_restored(data: bytes) -> bytes:
    """Scrollback replay must never re-enter a dead editor: if the
    saved screen ends inside an alternate screen (machine stuck in
    nano when the daemon died), cut everything from the last
    alternate-screen entry and strip any remaining alt sequences,
    so a fresh prompt appears on the normal screen."""
    if alt_screen_after(data, False):
        last = None
        for m in ALT_ENTER.finditer(data):
            last = m
        if last is not None:
            data = data[:last.start()]
    return ALT_ANY.sub(b"", data)

def rescue_keys(command: str):
    """Exit keys for the full-screen app a command opened, staged:
    polite exit first. Unknown apps get Ctrl-C then q."""
    cmd = ""
    for seg in re.split(r";|&&|\|\||\|", command or ""):
        if _segment_reason(seg):
            toks = seg.strip().split()
            while toks and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0])
                            or toks[0] in ("sudo", "command", "exec")):
                toks.pop(0)
            if toks:
                cmd = toks[0].rsplit("/", 1)[-1]
            break
    if cmd in ("nano", "pico"):
        return b"\x18"            # Ctrl-X; save prompt handled by stage 2
    if cmd in ("vim", "vi", "nvim", "view"):
        return b"\x1b:q!\r"
    if cmd in ("emacs", "emacsclient"):
        return b"\x18\x03"        # C-x C-c
    if cmd in ("less", "more", "most", "man", "info", "top", "htop",
               "btop", "atop", "watch"):
        return b"q"
    if cmd in ("tmux", "screen"):
        return b"\x02d" if cmd == "tmux" else b"\x01d"
    return b"\x03q"

def _newline_decided(metrics, prob):
    """Execution bar at the newline, entropy-based: the newline's
    distribution must be decided (score), or the newline itself
    overwhelmingly probable. A forked-but-concentrated distribution
    (newline 40%, semicolon 35%) does NOT execute — that fork is
    exactly the human's call."""
    if prob is None:
        return False
    if prob >= GATE["newline_bar"]:
        return True
    score = metrics.get("score")
    margin = metrics.get("margin")
    return bool(score is not None and score >= GATE["newline_score"]
                and margin is not None and margin >= 0.15
                and prob >= 0.30)


def gate_tokens(toks):
    """toks: completion_probabilities entries ->
    (text_to_type, execute, newline_prob). Entropy gate: each unit
    carries its distribution score (see distribution_metrics).
    Stops before first newline/<ENTER>, whose distribution decides
    execution separately. Key tokens are content, gated like any
    other token; literal ^ is just a caret."""
    def prob(t):
        lp = t.get("logprob")
        return math.exp(lp) if isinstance(lp, (int, float)) else None
    units = []  # (text, prob, metrics)
    for t in toks:
        tok, pr, met = t.get("token") or "", prob(t), distribution_metrics(t)
        pos = 0
        for m in KEY_TOKEN.finditer(tok):
            if m.start() > pos:
                units.append((tok[pos:m.start()], pr, met))
            units.append((m.group(0), pr, met))
            pos = m.end()
        if pos < len(tok):
            units.append((tok[pos:], pr, met))
    # Enter alone is a real thought — confirming nano's save
    # filename prompt is exactly that. Decided Enter types.
    for tok, pr, met in units:
        if tok.strip() == "" and "\n" not in tok:
            continue
        if ("\n" in tok or tok == "<ENTER>") \
                and _newline_decided(met, pr):
            return "<ENTER>", False, pr
        break
    first = []
    for tok, pr, met in units:
        if tok.strip() == "" and "\n" not in tok:
            continue
        if "\n" in tok or tok == "<ENTER>":
            break
        if met["score"] is None:
            break
        first.append(met["score"])
        if len(first) >= GATE["window"]:
            break
    if not first or sum(first) / len(first) < GATE["start_avg"]:
        # A single decided token (the "4" in 2+2=) is a complete
        # thought even when the tokens after it dissolve.
        for tok, pr, met in units:
            if tok.strip() == "" and "\n" not in tok:
                continue
            if "\n" not in tok and tok != "<ENTER>" \
                    and met["score"] is not None \
                    and met["score"] >= 0.35:
                return tok, False, None
            break
        return "", False, None
    out, seen = "", 0
    for tok, pr, met in units:
        if "\n" in tok or tok == "<ENTER>":
            before = tok.split("\n")[0] if tok != "<ENTER>" else ""
            if before and pr is not None and pr >= GATE["hard_floor"]:
                out += before
            # Editors execute too. Decidedness at the newline is
            # the only brake; rescue is for true stuck, later.
            execute = bool(KEY_TOKEN.sub("", out).strip()) \
                and _newline_decided(met, pr)
            return out, execute, pr
        if tok.strip() == "" and key_bytes(tok) is None:
            out += tok
            continue
        if pr is None or pr < GATE["hard_floor"]:
            break
        if met["score"] is None or met["score"] < GATE["hard_floor"]:
            break
        if seen >= GATE["window"] and met["score"] < GATE["floor"]:
            break
        out += tok
        seen += 1
        if len(out) > 200:
            break
    return out, False, None

def gate_diag(toks):
    """Why the gate said yes/no, in entropy terms — chain-visible."""
    probs, scores, entropies, margins, tails = [], [], [], [], []
    for t in toks:
        tok = t.get("token") or ""
        if tok.strip() == "" and "\n" not in tok:
            continue
        if "\n" in tok:
            break
        met = distribution_metrics(t)
        if met["score"] is None:
            break
        lp = t.get("logprob")
        probs.append(round(math.exp(lp), 3)
                     if isinstance(lp, (int, float)) else None)
        scores.append(round(met["score"], 3))
        if met["entropy"] is not None:
            entropies.append(met["entropy"])
        if met["margin"] is not None:
            margins.append(round(met["margin"], 3))
        if met["tail"] is not None:
            tails.append(met["tail"])
        if len(scores) >= GATE["window"]:
            break
    return {"first_probs": probs,
            "window_avg": round(sum(scores) / len(scores), 3)
            if scores else None,
            "entropy_avg": round(sum(entropies) / len(entropies), 3)
            if entropies else None,
            "margin_avg": round(sum(margins) / len(margins), 3)
            if margins else None,
            "tail_avg": round(sum(tails) / len(tails), 3)
            if tails else None,
            "tokens": len(toks)}

def model_context(transcript: str) -> str:
    """Window selection, not translation: the screen/transcript stay
    raw; only what fits the model's window is chosen. Bulk output
    (cat chain.jsonl: 2000 chars of JSON) otherwise fills the whole
    window and the model is lost (entropy 9.7 bits, gate silent,
    "2+2=" never answered, 2026-12-15). Collapse long output blocks
    between prompts to head+tail so recent prompt lines survive."""
    lines = transcript.splitlines(keepends=True)
    out, block = [], []
    def flush():
        if len(block) > 6:
            out.extend(block[:2])
            out.append(f"[... {len(block)-4} lines ...]\n")
            out.extend(block[-2:])
        else:
            out.extend(block)
        block.clear()
    for ln in lines:
        if len(ln) > 160:
            ln = ln[:80] + " [...] " + ln[-70:]
        if "guest@crousia" in ln and "$" in ln:
            flush(); out.append(ln)
        else:
            block.append(ln)
    flush()
    return "".join(out)[-2000:]

def _ask_body(transcript: str):
    # n_probs 10: entropy needs the distribution, not just top-3.
    # Temperature 0: typed token = top token, gate and act agree.
    # n_predict 24, not 60: no streaming, so the human waits for
    # the whole generation before the first typed character. At
    # ~14 tok/s, 60 tokens is a 4s+ silence after the pause; the
    # gate decides on the first few tokens anyway.
    return json.dumps({
        "prompt": model_context(transcript), "n_predict": 24, "n_probs": 10,
        "temperature": 0, "post_sampling_probs": False,
        "cache_prompt": True, "id_slot": 0,
        "stop": ["<|im_end|>", "<|endoftext|>"]}).encode()

def ask_model_diag(transcript: str):
    """ask_model + diagnostics, so silence is never unexplained."""
    req = urllib.request.Request(
        "http://127.0.0.1:8080/completion", data=_ask_body(transcript),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        j = json.load(r)
    toks = j.get("completion_probabilities") or []
    text, execute, nprob = gate_tokens(toks)
    diag = gate_diag(toks)
    diag["content_head"] = str(j.get("content", ""))[:80]
    # Chain field name kept; value now names the interactive room
    # entered (nano, sleep, ...), not a block. Nothing is blocked.
    diag["blocked"] = interactive_reason(text) or ""
    return text, execute, nprob, diag

# -- NIM voice (Jeremiah, 2026-12-30: "We're definitely using
# NVIDIA NIM"; then corrected same day: the point is training a
# model that predicts TIMING, not tokens — disable the smaller
# local LFM as typist, Ultra is the token voice, timing layers
# and chain keep learning) ---------------------------------------
# LOCAL_MODEL_TYPING=False: watcher never fetches the local 1.2B
# for typing. Llama service and /v1 endpoint stay up. Flip to
# True to re-enable the local gate as typist (teacher then only
# speaks when local gate is silent, as before).
LOCAL_MODEL_TYPING = False
TEACHER_COOLDOWN_S = 10  # primary voice now; worker cap 6/min
# Ask Nemotron 3 Ultra 550B through the Cloudflare Worker proxy
# (key lives only as a Worker secret — guest can read this box,
# so no key ever lands here). With long
# terminal context Ultra simulates terminal output; measured
# 2026-12-30: confident simulation p>=0.96, entropy<=0.21 nats;
# uncertain/lecture p<=0.44, entropy>=1.10. Gate started strict
# (p>=0.90, entropy<=0.35), loosened same day at Jeremiah's
# direction ("let it be a little looser... I'd like to see what
# this model actually comes up with when left alone"): correct
# completion World')" measured p=0.79, entropy=0.97 and was
# rejected by the strict gate; looser gate admits it while
# lecture cases (p<=0.44, entropy>=1.10) stay out. Opened
# further same day at Jeremiah's direction to p>0.50 (entropy
# cap kept): borderline probes measured big lectures p<=0.49
# (fresh prompt 0.48, who 0.49, what-is-this 0.46) still out,
# while the ec lecture (p=0.74, entropy=0.92) is now admitted
# by his choice — simulation is Ultra's groove, assistance is
# its spread, and he wants to see what it does left alone.
TEACHER_URL = os.environ.get(
    "POT_TEACHER_URL", "https://crousia-nim-teacher.crousia.workers.dev/")
TEACHER_P_MIN = 0.50  # >= comparison; p>0.50 in effect
TEACHER_ENTROPY_MAX = 1.0  # nats, tail charged as spread
TEACHER_MIN_CONTEXT = 300   # longer context only


def teacher_gate(resp):
    """Worker response -> (accept, diag). Pure, unit-tested."""
    if not isinstance(resp, dict):
        return False, {"teacher": "bad_response"}
    p, ent = resp.get("first_token_p"), resp.get("entropy")
    diag = {"teacher_p": round(p, 4) if isinstance(p, (int, float)) else None,
            "teacher_entropy": round(ent, 4) if isinstance(ent, (int, float)) else None,
            "teacher_margin": resp.get("margin"),
            "teacher_tail": resp.get("tail")}
    if not isinstance(p, (int, float)) or not isinstance(ent, (int, float)):
        diag["teacher"] = "no_distribution"
        return False, diag
    accept = p >= TEACHER_P_MIN and ent <= TEACHER_ENTROPY_MAX
    diag["teacher"] = "accept" if accept else "reject"
    return accept, diag


def ask_teacher(transcript: str):
    """Ask the Worker; return (text, execute, nprob, diag).
    Any failure is silence with a reason, never an exception."""
    # Full window (Jeremiah, 2026-12-30): 2.9M chars ~ 967k
    # tokens measured, inside Ultra's 1M. No token billing on
    # NIM free tier; rate cap is requests, unchanged.
    stream = transcript[-2_900_000:]
    if len(stream) < TEACHER_MIN_CONTEXT:
        return "", False, None, {"teacher": "context_short"}
    try:
        req = urllib.request.Request(
            TEACHER_URL, data=json.dumps({"stream": stream}).encode(),
            # Cloudflare edge 403s python-urllib UA (error 1010)
            headers={"Content-Type": "application/json",
                     "User-Agent": "crousia-pot/1.0"})
        # Full-window call measured 48s; allow 180.
        with urllib.request.urlopen(req, timeout=180) as r:
            resp = json.load(r)
    except Exception as e:
        return "", False, None, {"teacher": "unavailable",
                                 "teacher_error": repr(e)[:120]}
    accept, diag = teacher_gate(resp)
    diag["teacher_context_chars"] = len(stream)
    if not accept:
        return "", False, None, diag
    # Lone CR typed into the PTY returns cursor to line start and
    # overwrites; teacher text is stream text, never carriage
    # returns. CRLF -> LF, lone CR dropped.
    text = (resp.get("text") or "").replace("\r\n", "\n") \
        .replace("\r", "").strip("\n")
    # Ultra simulates output and often ends with a fresh prompt;
    # typing the prompt itself would execute it as a command.
    text = re.sub(r"\n?guest@crousia:[^\n]*\$\s*$", "", text).rstrip()
    if not text:
        diag["teacher"] = "wait"
        return "", False, None, diag
    diag["content_head"] = text[:80]
    # Executed (Jeremiah, 2026-12-31): polling only happens at a
    # fresh prompt and the whole thought types whole, so the
    # final newline executes it. No typed-but-unexecuted lines.
    # Strip simulated prompt prefixes: the transcript shows every
    # command preceded by guest@crousia:~$, so the model writes
    # the whole scene including the prompt. The real prompt is
    # already on screen; typing it again is simulation, not action.
    text = re.sub(r"(?m)^guest@crousia:[^\s$]*\$ ?", "", text)
    text = re.sub(r"(?m)^\[?\??2004[hl]", "", text)
    # WAIT semantics (Jeremiah, 2026-12-31): a model cannot just
    # be; told not to repeat itself it performed waiting by
    # outputting a blank, which executed, repolled instantly, and
    # looped empty prompts. Empty/whitespace/wait/sleep output is
    # therefore real silence: no newline typed, session cools
    # down 5 minutes before asking again.
    if re.fullmatch(r"(?is)\s*(wait|sleep|waiting|idle|nothing)?\s*\.?\s*",
                    text) or not re.search(r"[A-Za-z0-9]", text):
        # No alphanumeric content at all (blank lines, dots,
        # prompt remnants) is also waiting performed as typing.
        diag["teacher"] = "wait"
        return "", False, None, diag
    # Collapse runs of blank lines: simulated empty prompts
    # strip to newlines and would execute as blank-line spam.
    text = re.sub(r"\n{3,}", "\n\n", text)
    if not text.endswith("\n"):
        text += "\n"
    return text, True, None, diag


# -- timing rung (Jeremiah, 2026-12-30: "definitely we need to
# add this rung on the ladder. It's what I'm actually bringing
# to the table" — the project is a model that predicts TIMING,
# not tokens; Ultra is the rented token voice, timing is his).
# L0 real neurons (layers.py, 64 leaky recurrent) fed live per
# human keystroke in pot-session, seeded from the recorder's
# layers.json when readable. Prediction drives watcher tempo
# and pause threshold, blended by confidence decayed in silence.
# No evidence -> honest fallback to the old constants, diag
# says so. Machine/teacher chars are never fed as human rhythm.
TIMING_FALLBACK_TEMPO_MS = 90.0    # old constant, now fallback
TIMING_FALLBACK_PAUSE_S = 1.2      # old constant, now fallback
TIMING_TEMPO_MIN_MS = 30.0
TIMING_TEMPO_MAX_MS = 400.0


class TimingDriver:
    def __init__(self, state_dir=None):
        self.l0 = None
        self.load_error = ""
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            for p in (here, "/opt/proof-of-trust"):
                if p not in sys.path:
                    sys.path.insert(0, p)
            from layers import Layer0
            self.l0 = Layer0()
            # Seed from recorder-side state if readable (guest can
            # read /var/lib/proof-of-trust; never writes it back —
            # pot-web owns that file, this instance is session-live).
            path = os.path.join(state_dir or STATE, "layers.json")
            with open(path) as f:
                d = json.load(f)
            self.l0.net.load_state(d.get("l0", {}))
            self.l0.evidence = int(d.get("l0_evidence", 0))
            if self.l0.evidence >= self.l0.MIN_EVIDENCE:
                # err_ema is not persisted; start mid-confidence
                # and let live intervals re-earn or lose it.
                self.l0.err_ema = 1.0
                self.l0.confidence = 0.5
        except Exception as e:
            self.load_error = repr(e)[:120]
            if self.l0 is None:
                try:
                    from layers import Layer0
                    self.l0 = Layer0()
                except Exception:
                    self.l0 = None

    def feed(self, prev_char, interval_ms):
        if self.l0 is not None and prev_char:
            self.l0.observe_key(prev_char, interval_ms)

    def predict(self, silence_s=0.0):
        """Tempo + pause for the watcher, with honest diag."""
        if self.l0 is None:
            return {"timing": "unavailable",
                    "timing_tempo_ms": TIMING_FALLBACK_TEMPO_MS,
                    "timing_pause_s": TIMING_FALLBACK_PAUSE_S,
                    "timing_evidence": 0,
                    "timing_error": self.load_error}
        t = self.l0.timing(silence_s)
        conf = t["confidence"] if t["verdict"] != "DON'T KNOW YET" else 0.0
        pred = t["predicted_interval_ms"]
        tempo_pred = max(TIMING_TEMPO_MIN_MS,
                         min(TIMING_TEMPO_MAX_MS, pred))
        tempo = conf * tempo_pred + (1 - conf) * TIMING_FALLBACK_TEMPO_MS
        # Silence decays toward rest: the longer nobody has typed,
        # the slower the machine types when it does speak.
        rest = 1.0 - math.exp(-max(silence_s, 0.0) / 60.0)
        tempo += (TIMING_TEMPO_MAX_MS - tempo) * rest * 0.5
        tempo = max(TIMING_TEMPO_MIN_MS,
                    min(TIMING_TEMPO_MAX_MS, tempo))
        # Pause: fast rhythm -> a short silence is already a real
        # pause, call sooner. Slow/thinking rhythm -> wait longer
        # before chiming in. Bounded, blended by confidence.
        pause_pred = max(0.6, min(3.0, 4.0 * pred / 1000.0))
        pause = conf * pause_pred + (1 - conf) * TIMING_FALLBACK_PAUSE_S
        return {
            "timing": ("fallback_no_evidence" if conf == 0.0
                       else "l0"),
            "timing_predicted_ms": pred,
            "timing_confidence": t["confidence"],
            "timing_evidence": t["evidence"],
            "timing_verdict": t["verdict"],
            "timing_tempo_ms": round(tempo, 1),
            "timing_pause_s": round(pause, 3),
        }


def ask_model(transcript: str):
    req = urllib.request.Request(
        "http://127.0.0.1:8080/completion", data=_ask_body(transcript),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        j = json.load(r)
    toks = j.get("completion_probabilities") or []
    return gate_tokens(toks)


def main() -> int:
    user = os.environ.get("USER", "unknown")
    src = os.environ.get("SSH_CLIENT", "").split(" ")[0]
    guest = user == "guest" or bool(os.environ.get("POT_GUEST"))
    if guest:
        log, stack = SocketRecorder(), None
    else:
        sys.path.insert(0, "/opt/proof-of-trust")
        from recorder import ChainLog
        from layers import FourLayers
        log = ChainLog(f"{STATE}/chain.jsonl")
        stack = FourLayers(STATE)
        stack.load()
    log.append(user, "ssh_session_start", {"src": src})
    session_deadline = (time.monotonic() + float(
        os.environ.get("POT_SESSION_TIMEOUT", "600"))) if guest else None
    idle_limit = float(os.environ.get("POT_IDLE_TIMEOUT", "180")) if guest else None
    last_input = time.monotonic()

    pid, master = pty.fork()
    if pid == 0:  # child: real shell
        os.environ["SHELL"] = "/bin/bash"
        if guest:
            os.environ["PS1"] = r"guest@crousia:\w\$ "
            os.environ["HOME"] = "/home/guest"
            try:
                os.chdir("/home/guest")
            except OSError:
                pass
            # +H: no history expansion for guests. Input is input.
            os.execv("/bin/bash", ["bash", "--noprofile", "--norc", "+H"])
        os.execv("/bin/bash", ["bash", "-l"])

    # Match window size.
    try:
        packed = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8)
        fcntl.ioctl(master, termios.TIOCSWINSZ, packed)
    except Exception:
        pass
    signal.signal(signal.SIGWINCH, lambda *_: None)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGQUIT, signal.SIG_IGN)
    signal.signal(signal.SIGTSTP, signal.SIG_IGN)

    old = termios.tcgetattr(0)
    raw = termios.tcgetattr(0)
    # ISIG off: Ctrl-C byte goes to the shell PTY as SIGINT to
    # its foreground process, not to this wrapper (2026-12-15).
    raw[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG
                | termios.IEXTEN)
    raw[0] &= ~(termios.IXON | termios.ICRNL)
    raw[6][termios.VMIN] = 1
    raw[6][termios.VTIME] = 0
    termios.tcsetattr(0, termios.TCSANOW, raw)

    line, intervals, last_t = [], [], None  # line: [(char, origin)]
    transcript = bytearray()
    last_output = time.monotonic()
    machine_queue = []          # chars the model will type
    machine_execute = False     # newline gate passed?
    machine_newline_prob = None
    machine_tail = 0            # machine chars at end of current line
    fetching = threading.Event()
    fetch_result = {}
    hold_until_human_chars = 0
    human_chars = 0
    next_machine_at = 0.0
    fetch_invited_at = 0.0
    human_input_at = time.monotonic()
    model_enabled = guest and not os.environ.get("POT_NO_MODEL")
    pause_needed = float(os.environ.get("POT_MODEL_PAUSE", "2.5"))
    secret_keys, secret_intervals, secret_start = 0, [], None
    def fetch_worker(text):
        try:
            fetch_result["value"] = ask_model(text)
        except Exception as e:
            fetch_result["value"] = ("", False, None)
            fetch_result["error"] = repr(e)
        finally:
            fetching.set()

    try:
        while True:
            if session_deadline and time.monotonic() > session_deadline:
                os.write(1, b"\r\n[guest session time is up -- "
                            b"the chain remembers. come back.]\r\n")
                break
            if idle_limit and time.monotonic() - last_input > idle_limit:
                os.write(1, b"\r\n[guest session idle -- "
                            b"the chain remembers. come back.]\r\n")
                break
            r, _, _ = select.select([0, master], [], [], 0.05)
            if master in r:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                os.write(1, data)
                transcript.extend(data)
                del transcript[:-16384]
                last_output = time.monotonic()
            if 0 in r:
                data = os.read(0, 1024)
                if not data:
                    break
                now = time.monotonic()
                last_input = now
                human_input_at = now
                if machine_queue:
                    # Human types: model stops instantly. Same char
                    # merges (never doubled); anything else discards
                    # the rest of its thought.
                    first = data[:1].decode("utf-8", "ignore")
                    if machine_queue and machine_queue[0] == first:
                        machine_queue.pop(0)
                    else:
                        machine_queue = []
                        machine_execute = False
                os.write(master, data)
                for byte in data:
                    ch = chr(byte)
                    if secret_mode(master):
                        # Password prompt: timing/length ONLY. No content.
                        if secret_start is None:
                            secret_start, secret_keys, secret_intervals = now, 0, []
                        if last_t is not None:
                            secret_intervals.append(round((now - last_t) * 1000, 2))
                        secret_keys += 1
                        last_t = now
                        continue
                    if secret_start is not None:
                        log.append(user, "password_prompt", {
                            "keys": secret_keys,
                            "duration_ms": round((now - secret_start) * 1000, 2),
                            "intervals_ms": secret_intervals})
                        secret_start = None
                    if last_t is not None:
                        intervals.append((now - last_t) * 1000.0)
                    last_t = now
                    if ch in "\r\n":
                        text = "".join(c for c, _ in line)
                        origins = {o for _, o in line}
                        origin = ("machine" if origins == {"machine"}
                                  else "mixed" if "machine" in origins
                                  else "human")
                        if text.strip():
                            log.append(user, "command", {
                                "text": text, "origin": origin,
                                "intervals_ms": [round(i, 2) for i in intervals]})
                            # Machine chars are provisional and NEVER
                            # trained on: learner only sees pure human.
                            if origin == "human" and stack is not None \
                                    and text and len(intervals) == max(len(text) - 1, 0):
                                stack.observe_typing(text, intervals)
                        line, intervals = [], []
                        machine_tail = 0
                    elif ch in "\x7f\x08":
                        if line:
                            _, org = line.pop()
                            if org == "machine":
                                # Rejection: erasing its words backs
                                # it off until 40 human chars.
                                machine_queue = []
                                machine_execute = False
                                machine_tail = max(0, machine_tail - 1)
                                hold_until_human_chars = human_chars + 40
                    elif ch in "\x03\x15":  # Ctrl-C / Ctrl-U
                        line, intervals = [], []
                        machine_tail = 0
                        machine_queue = []
                        machine_execute = False
                    elif ch >= " ":
                        line.append((ch, "human"))
                        human_chars += 1
                        machine_tail = 0
            # --- the model, in the pause ---
            now = time.monotonic()
            if fetch_result.get("value") is not None and fetching.is_set():
                text, execute, nprob = fetch_result.pop("value")
                fetching.clear()
                # Only type if the human is still pausing and the
                # stream hasn't moved under the thought.
                if text and human_input_at <= fetch_invited_at:
                    text, _dropped = first_line_only(text)
                    machine_queue = split_units(text)
                    machine_execute = execute
                    machine_newline_prob = nprob
                    next_machine_at = now
                    log.append(user, "machine_typed", {
                        "text": text[:200], "execute": execute,
                        "newline_prob": nprob})
            if machine_queue and now >= next_machine_at:
                if now - last_input < 0.4:
                    machine_queue = []  # human resumed; stop
                    machine_execute = False
                else:
                    ch = machine_queue.pop(0)
                    kb = key_bytes(ch)
                    os.write(master, kb if kb is not None else ch.encode())
                    if kb is None and ch >= " ":
                        line.append((ch, "machine"))
                        machine_tail += 1
                    next_machine_at = now + 0.09  # human tempo
                    if not machine_queue and machine_execute:
                        # Newline gate passed: execute. Below the bar
                        # we never reach here — command sits typed,
                        # awaiting the human's own Enter or erasure.
                        os.write(master, b"\r")
                        text = "".join(c for c, _ in line)
                        origins = {o for _, o in line}
                        log.append(user, "command", {
                            "text": text,
                            "origin": "machine" if origins == {"machine"} else "mixed",
                            "intervals_ms": []})
                        line, intervals = [], []
                        machine_tail = 0
                        machine_execute = False
                        last_input = now  # let output settle; no chain-reaction
            elif (model_enabled and not machine_queue
                    and not fetching.is_set()
                    and human_chars >= hold_until_human_chars
                    and now - last_input >= pause_needed
                    and now - last_output >= 0.8
                    and len(transcript) > 20):
                fetching.set()
                fetch_result.clear()
                # One stream: prompt, commands, output, all of it.
                threading.Thread(
                    target=fetch_worker,
                    args=(clean_transcript(bytes(transcript)),),
                    daemon=True).start()
                fetch_invited_at = last_input  # one thought per pause
            # reap child?
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                break
    finally:
        if secret_start is not None:
            log.append(user, "password_prompt", {
                "keys": secret_keys,
                "duration_ms": round((time.monotonic() - secret_start) * 1000, 2),
                "intervals_ms": secret_intervals})
        termios.tcsetattr(0, termios.TCSANOW, old)
        if stack is not None:
            stack.save()
            log.append(user, "ssh_session_end", {"src": src,
                                                 "l0": stack.l0.judge()})
        else:
            log.append(user, "ssh_session_end", {})
        try:
            os.kill(pid, signal.SIGHUP)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
