#!/usr/bin/env python3
"""Thin client ttyd runs per browser: attach to the ONE persistent
session (pot-session.py). Same screen for everyone; closing the
browser disconnects the view, never the machine."""
import fcntl
import json
import os
import select
import socket
import struct
import sys
import termios

SOCK_PATH = os.environ.get("POT_SESSION_SOCKET",
                           "/run/proof-of-trust/session.sock")


def main():
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(SOCK_PATH)
    except OSError:
        os.write(1, b"\r\nthe machine is waking up. refresh in a moment.\r\n")
        return 1
    rows, cols = 24, 80
    try:
        packed = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8)
        rows, cols = struct.unpack("HHHH", packed)[:2]
    except Exception:
        pass
    sock.sendall((json.dumps({"rows": rows, "cols": cols}) + "\n").encode())
    old = termios.tcgetattr(0)
    raw = termios.tcgetattr(0)
    raw[3] &= ~(termios.ICANON | termios.ECHO)
    raw[6][termios.VMIN] = 1
    raw[6][termios.VTIME] = 0
    termios.tcsetattr(0, termios.TCSANOW, raw)
    try:
        while True:
            r, _, _ = select.select([0, sock], [], [])
            if sock in r:
                data = sock.recv(65536)
                if not data:
                    break
                os.write(1, data)
            if 0 in r:
                data = os.read(0, 4096)
                if not data:
                    break
                sock.sendall(data)
    except OSError:
        pass
    finally:
        termios.tcsetattr(0, termios.TCSANOW, old)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
