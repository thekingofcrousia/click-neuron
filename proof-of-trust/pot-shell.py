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
import signal
import struct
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
        if self.sock is None:
            return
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
            os.execv("/bin/bash", ["bash", "--noprofile", "--norc"])
        os.execv("/bin/bash", ["bash", "-l"])

    # Match window size.
    try:
        packed = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8)
        fcntl.ioctl(master, termios.TIOCSWINSZ, packed)
    except Exception:
        pass
    signal.signal(signal.SIGWINCH, lambda *_: None)

    old = termios.tcgetattr(0)
    raw = termios.tcgetattr(0)
    raw[3] &= ~(termios.ICANON | termios.ECHO)
    raw[6][termios.VMIN] = 1
    raw[6][termios.VTIME] = 0
    termios.tcsetattr(0, termios.TCSANOW, raw)

    line, intervals, last_t = [], [], None
    secret_keys, secret_intervals, secret_start = 0, [], None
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
            r, _, _ = select.select([0, master], [], [], 1.0)
            if master in r:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                os.write(1, data)
            if 0 in r:
                data = os.read(0, 1024)
                if not data:
                    break
                now = time.monotonic()
                last_input = now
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
                        text = "".join(line)
                        if text.strip():
                            log.append(user, "command", {
                                "text": text,
                                "intervals_ms": [round(i, 2) for i in intervals]})
                            if stack is not None and text and \
                                    len(intervals) == max(len(text) - 1, 0):
                                stack.observe_typing(text, intervals)
                        line, intervals = [], []
                    elif ch in "\x7f\x08":
                        if line:
                            line.pop()  # correction: interval kept, char removed
                    elif ch >= " ":
                        line.append(ch)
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
