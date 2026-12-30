#!/usr/bin/env python3
"""Thin client ttyd runs per browser: attach to the ONE persistent
session (pot-session.py). Same screen for everyone; closing the
browser disconnects the view, never the machine.

Self-healing: if the daemon is down/restarting (self-update, crash),
wait and retry with backoff instead of dying — ttyd's "Reconnecting"
plus a dead attach once left browsers stuck at "the machine is
waking up" forever (2026-12-15). Keystrokes typed while waiting are
buffered and sent once attached. If the connection drops mid-session,
reattach; the daemon replays scrollback, so the screen comes back.
Only stdin EOF (browser really gone) ends this client."""
import fcntl
import json
import os
import select
import signal
import socket
import struct
import sys
import termios
import time

# Guest-owned state dir; see pot-session.py for why not /run.
SOCK_PATH = os.environ.get(
    "POT_SESSION_SOCKET",
    "/var/lib/proof-of-trust-guest/session.sock")
WAKE = b"\r\nthe machine is waking up. one moment.\r\n"


def connect_waiting(buffered):
    """Connect, retrying with backoff until the daemon answers or
    stdin closes. Returns (sock, buffered) or (None, buffered)."""
    delay, announced = 0.5, False
    while True:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(SOCK_PATH)
            return sock, buffered
        except OSError:
            sock.close()
        if not announced:
            try:
                os.write(1, WAKE)
            except OSError:
                return None, buffered  # stdout gone = browser gone
            announced = True
        # Wait, but watch stdin: EOF means the browser is gone;
        # keystrokes are buffered, not lost.
        r, _, _ = select.select([0], [], [], delay)
        if 0 in r:
            data = os.read(0, 4096)
            if not data:
                return None, buffered
            buffered += data
        delay = min(delay * 1.6, 1.0)  # reattach fast; user waits


def winsize():
    try:
        packed = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8)
        rows, cols = struct.unpack("HHHH", packed)[:2]
        if rows and cols:
            return rows, cols
    except Exception:
        pass
    return 24, 80


def handshake(sock):
    rows, cols = winsize()
    sock.sendall((json.dumps({"rows": rows, "cols": cols}) + "\n").encode())
    return rows, cols


def main():
    # Ctrl-C is a byte for the session shell, never a signal to
    # us: ISIG off on the ttyd PTY, SIGINT/SIGQUIT/SIGTSTP ignored
    # in-process. With ISIG on, the browser's 0x03 generated
    # SIGINT to pot-attach itself and disconnected the website
    # instead of interrupting the foreground process (2026-12-15).
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGQUIT, signal.SIG_IGN)
    signal.signal(signal.SIGTSTP, signal.SIG_IGN)
    old = termios.tcgetattr(0)
    raw = termios.tcgetattr(0)
    raw[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG
                | termios.IEXTEN)
    raw[0] &= ~(termios.IXON | termios.ICRNL)
    raw[6][termios.VMIN] = 1
    raw[6][termios.VTIME] = 0
    termios.tcsetattr(0, termios.TCSANOW, raw)
    buffered = b""
    try:
        while True:  # attach / reattach forever; stdin EOF ends us
            sock, buffered = connect_waiting(buffered)
            if sock is None:
                return 0
            try:
                size = handshake(sock)
                if buffered:
                    sock.sendall(buffered)
                    buffered = b""
                while True:
                    r, _, _ = select.select([0, sock], [], [], 0.5)
                    # Browser resize: ttyd resizes our PTY;
                    # forward so session PTY matches xterm.
                    # Mismatched winsize = lines overwriting
                    # themselves instead of wrapping.
                    now_size = winsize()
                    if now_size != size:
                        size = now_size
                        sock.sendall(
                            f"\x1b]pot-size;{size[0]};{size[1]}\x07"
                            .encode())
                    if sock in r:
                        data = sock.recv(65536)
                        if not data:
                            break  # daemon went away; reattach
                        try:
                            os.write(1, data)
                        except OSError:
                            return 0  # browser gone; only exit path
                    if 0 in r:
                        data = os.read(0, 4096)
                        if not data:
                            return 0
                        sock.sendall(data)
            except OSError:
                pass  # fall through to reattach with backoff
            finally:
                sock.close()
            time.sleep(0.5)
    finally:
        termios.tcsetattr(0, termios.TCSANOW, old)


if __name__ == "__main__":
    raise SystemExit(main())
