#!/usr/bin/env python3
"""Web + auth recorder: serves the mysterious page on :80 (Cloudflare
in front terminates TLS), /chain-head shows the hash-chain head, and
every request + sshd auth line (via journal) enters the chain.
Minute summaries feed L1; surprise feeds L2. No secrets recorded.

Stage 2 (2026-12-15): authenticated reverse proxy, localhost upstreams
only —
  /terminal/*  -> ttyd on 127.0.0.1:7681 (HTTP Basic auth)
  /v1/*        -> llama-server on 127.0.0.1:8080 (Bearer or Basic auth,
                  CORS for teacher.html)
The password itself is never stored: /etc/proof-of-trust/web-auth.json
holds a PBKDF2-HMAC-SHA256 hash with a per-install salt, written by
install.sh from a password Jeremiah types at install time. Auth
headers and request bodies are never written to the chain."""
import base64
import hashlib
import hmac
import json
import os
import select
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, "/opt/proof-of-trust")
sys.path.insert(0, str(Path(__file__).resolve().parent))
from recorder import ChainLog  # noqa: E402
from layers import FourLayers, MinuteSummary  # noqa: E402

STATE = os.environ.get("POT_STATE", "/var/lib/proof-of-trust")
PAGE = Path(os.environ.get(
    "POT_PAGE", "/opt/proof-of-trust/mysterious.html")).read_bytes()
AUTH_FILE = os.environ.get("POT_AUTH_FILE",
                           "/etc/proof-of-trust/web-auth.json")
TERMINAL_UPSTREAM = ("127.0.0.1", int(os.environ.get("POT_TTYD_PORT", "7681")))
MODEL_UPSTREAM = ("127.0.0.1", int(os.environ.get("POT_LLAMA_PORT", "8080")))
log = ChainLog(f"{STATE}/chain.jsonl")
stack = FourLayers(STATE)
stack.load()
minute = MinuteSummary()
lock = threading.Lock()


def password_ok(candidate: str) -> bool:
    """Constant-time check against the PBKDF2 hash install.sh wrote."""
    try:
        rec = json.loads(Path(AUTH_FILE).read_text())
        digest = hashlib.pbkdf2_hmac(
            "sha256", candidate.encode(),
            bytes.fromhex(rec["salt_hex"]), int(rec["iterations"]))
        return hmac.compare_digest(digest.hex(), rec["hash_hex"])
    except Exception:
        return False  # no auth file = locked, never open


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # -- auth ---------------------------------------------------------
    def _basic_password(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth[6:]).decode()
                user, _, pw = decoded.partition(":")
                if user == "jeremiah":
                    return pw
            except Exception:
                pass
        return None

    def _bearer_password(self):
        auth = self.headers.get("Authorization", "")
        return auth[7:] if auth.startswith("Bearer ") else None

    def _authorized(self, allow_bearer=False):
        pw = self._basic_password()
        if pw is None and allow_bearer:
            pw = self._bearer_password()
        return pw is not None and password_ok(pw)

    def _reject(self, cors=False):
        self.send_response(401)
        if cors:
            # API route: NO WWW-Authenticate. Safari turns a Basic
            # challenge on a fetch() into an opaque TypeError, hiding
            # the real 401 (e.g. wrong password) behind "network/CORS".
            # A plain JSON 401 + CORS lets the page read the status.
            body = json.dumps({
                "error": "authentication required — the API key does "
                         "not match the web password"}).encode() + b"\n"
            self._cors_headers()
            self.send_header("Content-Type", "application/json")
        else:
            # Terminal route: keep the challenge so browsers show
            # their login prompt.
            body = b"authentication required\n"
            self.send_header("WWW-Authenticate", 'Basic realm="crousia"')
            self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Authorization, Content-Type")

    # -- reverse proxy (HTTP + websocket upgrade) ---------------------
    def _proxy(self, upstream, upstream_path, cors=False):
        """Returns outcome dict {status, bytes, error} for chain
        logging — never body, never password."""
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            sock = socket.create_connection(upstream, timeout=10)
        except OSError as e:
            msg = b"upstream not running\n"
            self.send_response(502)
            if cors:
                self._cors_headers()
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return {"status": 502, "bytes": len(msg),
                    "error": f"upstream connect: {e}"}
        # Generation happens before headers on llama-server; a slow
        # honest model needs minutes of patience, not seconds.
        sock.settimeout(180)
        skip = {"host", "connection", "authorization", "content-length",
                "proxy-connection"}
        lines = [f"{self.command} {upstream_path} HTTP/1.1",
                 f"Host: {upstream[0]}:{upstream[1]}"]
        upgrade = self.headers.get("Upgrade", "").lower() == "websocket"
        for key, value in self.headers.items():
            if key.lower() in skip:
                continue
            lines.append(f"{key}: {value}")
        if upgrade:
            lines.append("Connection: Upgrade")
        else:
            lines.append("Connection: close")
        if length:
            lines.append(f"Content-Length: {length}")
        try:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        except OSError as e:
            sock.close()
            return {"status": None, "bytes": 0,
                    "error": f"upstream send: {e}"}
        self.close_connection = True
        try:
            if upgrade:
                self._relay_websocket(sock)
                return {"status": 101, "bytes": None, "error": None}
            return self._relay_http(sock, cors)
        finally:
            sock.close()

    def _relay_http(self, sock, cors):
        # Read status line + headers, inject CORS, then stream body.
        # Returns {status, bytes, error}: bytes = body bytes relayed;
        # error names truncation (upstream Content-Length not met),
        # upstream silence, or client disconnect. Never the body.
        buf = b""
        try:
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
        except OSError as e:
            return {"status": None, "bytes": 0,
                    "error": f"upstream headers: {e}"}
        head, sep, rest = buf.partition(b"\r\n\r\n")
        if not sep:
            return {"status": None, "bytes": 0,
                    "error": "upstream closed before headers"}
        lines = head.split(b"\r\n")
        status = None
        try:
            status = int(lines[0].split()[1])
        except (IndexError, ValueError):
            pass
        declared = None
        kept = [lines[0]]
        for line in lines[1:]:
            name = line.split(b":", 1)[0].strip().lower()
            if name == b"content-length":
                try:
                    declared = int(line.split(b":", 1)[1].strip())
                except ValueError:
                    declared = None
            # Strip upstream CORS + hop-by-hop: llama-server sends an
            # empty Access-Control-Allow-Origin, and forwarding it
            # alongside ours gives a duplicate ACAO, which Safari
            # rejects. Content-Length is kept verbatim — it prices
            # the exact body bytes we relay below.
            if name.startswith(b"access-control-"):
                continue
            if name in (b"connection", b"keep-alive", b"proxy-connection"):
                continue
            kept.append(line)
        out = b"\r\n".join(kept) + b"\r\n"
        if cors:
            out += (b"Access-Control-Allow-Origin: *\r\n"
                    b"Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
                    b"Access-Control-Allow-Headers: "
                    b"Authorization, Content-Type\r\n")
        out += b"Connection: close\r\n\r\n"
        relayed = 0
        error = None
        try:
            self.wfile.write(out)
            if rest:
                self.wfile.write(rest)
                relayed += len(rest)
            while declared is None or relayed < declared:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                relayed += len(chunk)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError) as e:
            error = f"client disconnect after {relayed} bytes: {e}"
        except OSError as e:
            error = f"relay after {relayed} bytes: {e}"
        if error is None and declared is not None and relayed != declared:
            error = (f"truncated: upstream declared {declared} bytes, "
                     f"relayed {relayed}")
        return {"status": status, "bytes": relayed, "error": error}

    def _relay_websocket(self, sock):
        client = self.connection
        sockets = [client, sock]
        try:
            while True:
                readable, _, _ = select.select(sockets, [], [], 300)
                if not readable:
                    break
                for src in readable:
                    data = src.recv(65536)
                    if not data:
                        return
                    (sock if src is client else client).sendall(data)
        except OSError:
            pass

    # -- routes --------------------------------------------------------
    def _handle(self):
        global minute
        path = self.path.split("?", 1)[0]
        query = ("?" + self.path.split("?", 1)[1]) if "?" in self.path else ""
        with lock:
            minute.web_hits += 1

        if path == "/terminal" or path.startswith("/terminal/"):
            log.append("web", "terminal_request", {
                "src": self.client_address[0],
                "upgrade": self.headers.get("Upgrade", "")[:20]})
            if not self._authorized():
                return self._reject()
            upstream_path = path[len("/terminal"):] or "/"
            return self._proxy(TERMINAL_UPSTREAM, upstream_path + query)

        if path.startswith("/v1/"):
            if self.command == "OPTIONS":
                log.append("web", "model_request", {
                    "src": self.client_address[0], "path": path[:120],
                    "method": "OPTIONS", "authorized": None,
                    "auth": "preflight"})
                self.send_response(204)
                self._cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            auth = self.headers.get("Authorization", "")
            scheme = ("bearer" if auth.startswith("Bearer ")
                      else "basic" if auth.startswith("Basic ")
                      else "none")
            authorized = self._authorized(allow_bearer=True)
            # Auth result in the chain (never the password itself) so
            # a failing teacher is one `tail chain.jsonl` to diagnose.
            log.append("web", "model_request", {
                "src": self.client_address[0], "path": path[:120],
                "method": self.command, "authorized": authorized,
                "auth": scheme})
            if not authorized:
                return self._reject(cors=True)
            started = time.monotonic()
            outcome = self._proxy(MODEL_UPSTREAM, self.path, cors=True)
            # Outcome in the chain (status/bytes/duration/error —
            # never body or password) so a dead teacher request is
            # diagnosable from one tail: did the model answer, how
            # much was relayed, how long did it take, what broke.
            log.append("web", "model_response", {
                "path": path[:120], "status": outcome.get("status"),
                "bytes": outcome.get("bytes"),
                "duration_ms": round((time.monotonic() - started) * 1000),
                "error": outcome.get("error")})
            return

        log.append("web", "http_request", {
            "method": self.command, "path": self.path[:200],
            "src": self.client_address[0],
            "ua": self.headers.get("User-Agent", "")[:120]})
        if path == "/chain-head":
            body = (log.head + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
        else:
            body = PAGE
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _handle
    do_POST = _handle
    do_OPTIONS = _handle

    def log_message(self, *a):  # chain is the log; no stderr noise
        pass


def auth_watcher():
    """Follow sshd journal; record auth success/failure (never secrets)."""
    global minute
    proc = subprocess.Popen(
        ["journalctl", "-u", "ssh", "-f", "-n", "0", "--no-pager", "-o", "cat"],
        stdout=subprocess.PIPE, text=True)
    for line in proc.stdout:
        line = line.strip()
        if "Accepted publickey" in line:
            log.append("sshd", "auth_success", {"line": line[:200]})
        elif "Failed" in line or "Invalid user" in line:
            with lock:
                minute.auth_failures += 1
            log.append("sshd", "auth_failure", {"line": line[:200]})


def minute_ticker():
    global minute
    while True:
        time.sleep(60)
        with lock:
            s, minute = minute, MinuteSummary()
        stack.observe_minute(s)
        stack.l1.replay(rounds=1)  # background retraining
        stack.save()


if __name__ == "__main__":
    log.append("system", "pot_web_start", {})
    if not os.environ.get("POT_NO_JOURNAL"):
        threading.Thread(target=auth_watcher, daemon=True).start()
    threading.Thread(target=minute_ticker, daemon=True).start()
    port = int(os.environ.get("POT_WEB_PORT", "80"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
