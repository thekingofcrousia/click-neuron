#!/usr/bin/env python3
"""Proof of Trust, open. Radical openness is the point — no password
anywhere public. Jeremiah's SSH key is his own door; the toy itself
is unguarded, because a guard would contradict the proof.

  /            THE TERMINAL, full screen — the model watches the
               stream and types in pauses (newline-gated)
  /page        the mysterious writing page, unadvertised
  /terminal/*  ttyd on 127.0.0.1:7681, sandboxed `guest` user,
               recorded through pot-shell into the chain
  /v1/*        llama-server on 127.0.0.1:8080, open, CORS,
  /completion  raw llama.cpp completion (no chat template — the
               front page continues the writer's document), same
               open limits,
               rate-limited + token-capped so one visitor cannot
               pin the CPU forever; requests enter the chain
  /chain-head  hash-chain head (text)
  /chain-info  {head, records, applied_commit, last_update,
               watcher} JSON — no-SSH debugging from outside

Guest sessions record through a Unix socket into this daemon, so
guest never reads or writes chain state directly. Auth headers and
request bodies are never written to the chain. No secrets recorded.
"""
import json
import re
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
PAGE_PATH = Path(os.environ.get(
    "POT_PAGE", "/opt/proof-of-trust/mysterious.html"))


def page_bytes():
    try:
        return PAGE_PATH.read_bytes()
    except OSError:
        return "CROUSIA — it remembers how you arrived\n".encode()


# Follow-the-bottom for ttyd's stock xterm page. xterm only follows
# new output while the viewport sits exactly at the bottom
# (ydisp == ybase); one touch-drag on a phone, or a huge scrollback
# replay (cat chain.jsonl wraps to thousands of rows), leaves
# ydisp < ybase and the view silently stops following — worst when
# the MACHINE is typing, because scrollOnUserInput only snaps back
# on human keys (Jeremiah, 2026-12-16: "why doesn't the page auto
# scroll to the bottom anymore?"). ttyd exposes window.term, so
# pot-web injects this into the terminal page: pinned to the bottom
# by default, unpinned only by a deliberate scroll up (wheel,
# touch, scrollbar drag, PageUp), re-pinned by scrolling back down
# or typing. No prompt, no page chrome — same terminal.
FOLLOW_SCRIPT = b"""<script id="pot-follow-bottom">
(function () {
  var pinned = true, gestureAt = 0, dragging = false;
  function atBottom(t) {
    var b = t.buffer.active;
    return b.ydisp >= b.ybase - 1;
  }
  function hook() {
    var t = window.term;
    if (!t || t.__potFollow) return false;
    t.__potFollow = true;
    var el = t.element;
    function deliberate() {
      gestureAt = Date.now();
      requestAnimationFrame(function () { pinned = atBottom(t); });
    }
    el.addEventListener('wheel', deliberate, {passive: true});
    el.addEventListener('touchmove', deliberate, {passive: true});
    el.addEventListener('pointerdown', function () { dragging = true; });
    window.addEventListener('pointerup', function () {
      if (dragging) { dragging = false; deliberate(); }
    });
    el.addEventListener('keydown', function (e) {
      if (e.key === 'PageUp' || e.key === 'PageDown' ||
          e.key === 'Home' || e.key === 'End') deliberate();
      else if (e.key.length === 1 || e.key === 'Enter') pinned = true;
    }, true);
    t.onScroll(function () {
      if (dragging || Date.now() - gestureAt < 400) pinned = atBottom(t);
    });
    t.onWriteParsed(function () { if (pinned) t.scrollToBottom(); });
    t.onResize(function () { if (pinned) t.scrollToBottom(); });
    t.scrollToBottom();
    return true;
  }
  if (!hook()) {
    var iv = setInterval(function () { if (hook()) clearInterval(iv); }, 100);
    setTimeout(function () { clearInterval(iv); }, 30000);
  }
})();
</script>"""


def inject_follow_script(body: bytes) -> bytes:
    """Insert FOLLOW_SCRIPT into ttyd's HTML page, once."""
    if b"pot-follow-bottom" in body:
        return body
    if b"</body>" in body:
        return body.replace(b"</body>", FOLLOW_SCRIPT + b"</body>", 1)
    return body + FOLLOW_SCRIPT
TERMINAL_UPSTREAM = ("127.0.0.1", int(os.environ.get("POT_TTYD_PORT", "7681")))
MODEL_UPSTREAM = ("127.0.0.1", int(os.environ.get("POT_LLAMA_PORT", "8080")))
class FastChainLog(ChainLog):
    """ChainLog._resume re-reads and re-parses the WHOLE chain on
    every append. At ~5,800 records that made every append (and
    pot-web startup, and the updater's chain-head health check)
    crawl under model CPU load — new pot-web versions briefly
    served, failed the old updater's 10-try health window, and
    rolled back (2026-12-16 rollback loop). Resume only needs
    the last record: read the tail, fall back to full parse if
    the last line does not fit / parse."""
    def _resume(self):
        try:
            size = self.path.stat().st_size
            if size == 0:
                return super()._resume()
            with open(self.path, "rb") as fh:
                fh.seek(max(0, size - 262144))
                tail = fh.read()
            for line in reversed(tail.splitlines()):
                if line.strip():
                    rec = json.loads(line)
                    return rec["seq"] + 1, rec["hash"]
        except Exception:
            pass
        return super()._resume()


log = FastChainLog(f"{STATE}/chain.jsonl")
stack = FourLayers(STATE)
stack.load()
minute = MinuteSummary()
lock = threading.Lock()

# Open model, sane limits: a toy anyone may play with, not a CPU
# anyone may pin. Per-visitor token bucket + a global concurrency
# cap + server-side max_tokens ceiling (client asks are clamped).
MODEL_MAX_TOKENS = int(os.environ.get("POT_MODEL_MAX_TOKENS", "160"))
MODEL_MAX_BODY = int(os.environ.get("POT_MODEL_MAX_BODY", "32768"))
MODEL_RATE_PER_MIN = float(os.environ.get("POT_MODEL_RATE_PER_MIN", "12"))
MODEL_MAX_CONCURRENT = int(os.environ.get("POT_MODEL_MAX_CONCURRENT", "2"))
RECORD_SOCKET = os.environ.get("POT_RECORD_SOCKET",
                               "/run/proof-of-trust/record.sock")
_buckets = {}          # visitor -> [tokens, last_refill_monotonic]
_model_sem = threading.BoundedSemaphore(MODEL_MAX_CONCURRENT)


def visitor_id(handler):
    """Real visitor behind Cloudflare, else the socket peer."""
    return (handler.headers.get("CF-Connecting-IP")
            or handler.client_address[0])


def rate_ok(visitor):
    now = time.monotonic()
    with lock:
        tokens, last = _buckets.get(visitor, (MODEL_RATE_PER_MIN, now))
        tokens = min(MODEL_RATE_PER_MIN,
                     tokens + (now - last) * MODEL_RATE_PER_MIN / 60.0)
        if tokens < 1.0:
            _buckets[visitor] = (tokens, now)
            return False
        _buckets[visitor] = (tokens - 1.0, now)
        if len(_buckets) > 4096:  # bound memory; oldest refill wins
            for k in sorted(_buckets, key=lambda k: _buckets[k][1])[:1024]:
                del _buckets[k]
        return True


def clamp_model_body(raw):
    """Clamp max_tokens/top_logprobs server-side. Returns bytes.
    Unparseable bodies pass through — llama-server will say so."""
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return raw
        mt = obj.get("max_tokens")
        if "n_predict" not in obj and (
                not isinstance(mt, int) or mt <= 0
                or mt > MODEL_MAX_TOKENS):
            obj["max_tokens"] = MODEL_MAX_TOKENS
        if isinstance(obj.get("top_logprobs"), int):
            obj["top_logprobs"] = max(0, min(5, obj["top_logprobs"]))
        # Raw /completion shape: n_predict / n_probs, same ceilings.
        npred = obj.get("n_predict")
        if isinstance(npred, int) and (npred <= 0 or npred > MODEL_MAX_TOKENS):
            obj["n_predict"] = MODEL_MAX_TOKENS
        if isinstance(obj.get("n_probs"), int):
            # 10, not 5: entropy needs the distribution visible.
            obj["n_probs"] = max(0, min(10, obj["n_probs"]))
        return json.dumps(obj).encode()
    except Exception:
        return raw


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Authorization, Content-Type")

    # -- reverse proxy (HTTP + websocket upgrade) ---------------------
    def _proxy(self, upstream, upstream_path, cors=False, body_override=None,
               transform=None):
        """Returns outcome dict {status, bytes, error} for chain
        logging — never body."""
        if body_override is not None:
            body = body_override
            length = len(body)
        else:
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
        if transform is not None:
            # ttyd gzips its page when offered; injecting into a
            # gzip stream silently does nothing. Ask for identity.
            skip.add("accept-encoding")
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
            return self._relay_http(sock, cors, transform)
        finally:
            sock.close()

    def _relay_http(self, sock, cors, transform=None):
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
        # Transform (terminal page follow-script injection) needs
        # the whole body before headers go out, and a fresh
        # Content-Length. Only ever set for ttyd's HTML page.
        body = None
        if transform is not None and status == 200:
            body = bytearray(rest)
            while declared is None or len(body) < declared:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                body.extend(chunk)
            if declared is not None and len(body) != declared:
                # Truncated upstream: relay the partial body as-is
                # (declared stays, so the truncation is reported).
                rest, body = bytes(body), None
            else:
                raw = bytes(body)
                if any(l.lower().startswith(b"content-encoding:")
                       and b"gzip" in l.lower() for l in kept):
                    import gzip as _gzip
                    try:
                        raw = _gzip.decompress(raw)
                    except Exception:
                        pass
                    kept = [l for l in kept if not l.lower()
                            .startswith(b"content-encoding:")]
                body = transform(raw)
                kept = [l for l in kept
                        if not l.lower().startswith(b"content-length:")]
                kept.append(b"Content-Length: "
                            + str(len(body)).encode())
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
            if body is not None:
                self.wfile.write(body)
                relayed = len(body)
                declared = len(body)
            else:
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
        # The browser's one window into the machine. Never kill it
        # for idleness: the old 300s select timeout closed quiet
        # terminals, and ttyd answered "hit return to reconnect"
        # (2026-12-15). TCP keepalive + ttyd's own ping frames keep
        # Cloudflare's idle timers fed; we relay until a side truly
        # closes, and log why in the chain.
        client = self.connection
        for s_ in (client, sock):
            try:
                s_.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                s_.settimeout(None)
            except OSError:
                pass
        sockets = [client, sock]
        reason = "unknown"
        try:
            while True:
                readable, _, _ = select.select(sockets, [], [], 60)
                if not readable:
                    continue  # idle is not dead; keep waiting
                for src in readable:
                    data = src.recv(65536)
                    if not data:
                        reason = ("ttyd_closed" if src is sock
                                  else "browser_closed")
                        return
                    (sock if src is client else client).sendall(data)
        except OSError as e:
            reason = f"relay_error: {e}"[:120]
        finally:
            try:
                log.append("web", "terminal_close",
                           {"reason": reason})
            except Exception:
                pass

    # -- routes --------------------------------------------------------
    def _json(self, code, obj, cors=False):
        body = (json.dumps(obj) + "\n").encode()
        self.send_response(code)
        if cors:
            self._cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        global minute
        path = self.path.split("?", 1)[0]
        query = ("?" + self.path.split("?", 1)[1]) if "?" in self.path else ""
        with lock:
            minute.web_hits += 1

        if path in ("/", "/token", "/ws") or path == "/terminal" \
                or path.startswith("/terminal/"):
            # Front door is the terminal itself. ttyd serves its
            # page at /, token at /token, websocket at /ws; the
            # same under /terminal for the old address.
            # Open. The sandbox is the guest user + systemd limits,
            # not a password. Session recorded via pot-shell.
            log.append("web", "terminal_request", {
                "src": visitor_id(self),
                "upgrade": self.headers.get("Upgrade", "")[:20]})
            upstream_path = (path[len("/terminal"):] or "/") \
                if path.startswith("/terminal") else path
            # ttyd's HTML page gets the follow-the-bottom script;
            # token/websocket/assets pass through untouched.
            transform = (inject_follow_script
                         if self.command == "GET"
                         and upstream_path in ("/", "/index.html")
                         else None)
            return self._proxy(TERMINAL_UPSTREAM, upstream_path + query,
                               transform=transform)

        if path.startswith("/v1/") or path == "/completion":
            if self.command == "OPTIONS":
                self.send_response(204)
                self._cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            visitor = visitor_id(self)
            log.append("web", "model_request", {
                "src": visitor, "path": path[:120],
                "method": self.command})
            if not rate_ok(visitor):
                log.append("web", "model_response", {
                    "path": path[:120], "status": 429, "bytes": 0,
                    "duration_ms": 0, "error": "rate limited"})
                return self._json(429, {"error":
                    "slow down — the little model thinks at typing "
                    "speed; try again in a few seconds"}, cors=True)
            if not _model_sem.acquire(blocking=False):
                log.append("web", "model_response", {
                    "path": path[:120], "status": 429, "bytes": 0,
                    "duration_ms": 0, "error": "model busy"})
                return self._json(429, {"error":
                    "the model is already thinking for someone; "
                    "try again in a few seconds"}, cors=True)
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > MODEL_MAX_BODY:
                    return self._json(413, {"error":
                        "request too large for the little model"},
                        cors=True)
                raw = self.rfile.read(length) if length else b""
                started = time.monotonic()
                outcome = self._proxy(MODEL_UPSTREAM, self.path,
                                      cors=True,
                                      body_override=clamp_model_body(raw))
                log.append("web", "model_response", {
                    "path": path[:120], "status": outcome.get("status"),
                    "bytes": outcome.get("bytes"),
                    "duration_ms": round((time.monotonic() - started) * 1000),
                    "error": outcome.get("error")})
                return
            finally:
                _model_sem.release()


        # Guest dashboards (Jeremiah 2027-01-01): the machine
        # builds web visualizers on localhost ports; expose
        # 8081-8099 under /dash/<port>/ so they are reachable
        # at crousia.com without Oracle security-list changes.
        # Open like everything else here: proof of trust.
        m = re.match(r"^/dash/(80[8-9][0-9]|809[0-9])(/.*)?$", path)
        if m and self.command in ("GET", "POST"):
            port = int(m.group(1))
            sub = m.group(2) or "/"
            if "?" in self.path:
                sub += "?" + self.path.split("?", 1)[1]
            try:
                import http.client
                conn = http.client.HTTPConnection(
                    "127.0.0.1", port, timeout=10)
                length = int(self.headers.get(
                    "Content-Length") or 0)
                body_in = self.rfile.read(length) if length else None
                conn.request(self.command, sub, body=body_in,
                             headers={"Content-Type": self.headers.get(
                                 "Content-Type", "text/plain")})
                resp = conn.getresponse()
                body = resp.read()
                self.send_response(resp.status)
                self.send_header("Content-Type",
                                 resp.getheader("Content-Type")
                                 or "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                body = ("nothing serving on port %d yet (%s)\n"
                        % (port, e)).encode()
                self.send_response(502)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            return

        # Health probes answer without a chain append: the
        # updater's chain-head check must not queue behind the
        # chain lock it is trying to prove alive.
        if path not in ("/chain-head", "/chain-info"):
            log.append("web", "http_request", {
                "method": self.command, "path": self.path[:200],
                "src": visitor_id(self),
                "ua": self.headers.get("User-Agent", "")[:120]})
        if path == "/chain-head":
            body = (log.head + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
        elif path == "/chain-info":
            # Applied commit + live watcher state: no-SSH debugging
            # must be able to tell "fix not deployed" from "watcher
            # blocked" from outside (2026-12-15, 2+2= silence).
            applied = None
            try:
                applied = json.loads(
                    (Path(STATE) / "update-state.json").read_text()
                ).get("commit")
            except Exception:
                pass
            watcher = dict(_watcher_state)
            if watcher.get("at"):
                watcher["age_s"] = round(time.time() - watcher.pop("at"), 1)
            # Updater fallback log: when chain_log cannot reach
            # the record socket (e.g. right after a rollback
            # restart), the failure detail lands only in this
            # file. Expose its last entry so a rolled-back
            # update explains itself from outside — the chain
            # is open anyway (2026-12-16 rollback loop).
            update_log = None
            try:
                lines = (Path(STATE) / "self-update.log") \
                    .read_bytes()[-65536:].splitlines()
                if lines:
                    update_log = json.loads(lines[-1])
                    if isinstance(update_log.get("detail"), str):
                        d = update_log["detail"]
                        # Head carries the ERROR line; tail carries
                        # the journal. Both, or neither explains.
                        update_log["detail"] = (
                            d if len(d) <= 4000
                            else d[:2000] + "\n...[snip]...\n" + d[-2000:])
            except Exception:
                pass
            return self._json(200, {"head": log.head,
                                    "records": log.seq,
                                    "applied_commit": applied,
                                    "last_update": _last_update or None,
                                    "update_log": update_log,
                                    "watcher": watcher or None})
        elif path == "/page":
            body = page_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        else:
            body = b"\n"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _handle
    do_POST = _handle
    do_OPTIONS = _handle

    def log_message(self, *a):  # chain is the log; no stderr noise
        pass


RECORD_KINDS = {"guest_session_start", "guest_session_end",
                "command", "password_prompt", "self_update",
                "machine_typed", "machine_watch", "watcher_state"}
# Latest watcher heartbeat from pot-session (not chained; exposed
# via /chain-info). One dict, replaced whole.
_watcher_state = {}
# Last self_update seen (startup scan + record socket), exposed in
# /chain-info so a rolled-back update explains itself externally.
_last_update = {}
def _scan_last_update():
    # 8MB tail, not 256KB: self_update records are rare and a
    # rolled-back update must still explain itself externally
    # on the next start (2026-12-16: last_update read null
    # during the brief new-code window, hiding the reason).
    # Background: binding :80 must not wait on this scan, or the
    # updater health window expires and rolls the fix back.
    try:
        for _line in Path(f"{STATE}/chain.jsonl") \
                .read_bytes()[-8388608:].splitlines():
            try:
                _ev = json.loads(_line)
            except Exception:
                continue
            if _ev.get("kind") == "self_update":
                _last_update.clear()
                _last_update.update(_ev.get("data") or {})
    except Exception:
        pass


threading.Thread(target=_scan_last_update, daemon=True).start()


def record_socket_server():
    """Guest pot-shell sends one JSON event per line; this daemon is
    the only writer guest sessions ever touch. Whitelisted kinds,
    capped sizes, user forced to "guest" — guest cannot forge
    Jeremiah, read state, or write the chain file directly."""
    import socket as _s
    path = Path(RECORD_SOCKET)
    # Non-fatal but LOUD, and self-healing: if the runtime dir is
    # missing/unwritable (unit without RuntimeDirectory=), say so on
    # stderr and keep retrying — the page/model stay up, and the
    # socket comes alive by itself once the unit is fixed, no
    # restart of anything else needed. Recording must never die
    # silently in a thread again.
    delay = 1
    while True:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            srv = _s.socket(_s.AF_UNIX, _s.SOCK_STREAM)
            srv.bind(str(path))
            # Any local user may *tell* the chain; what they may say
            # is whitelisted and peer-checked in _record_conn
            # (SO_PEERCRED: self_update is root/jeremiah only, guest
            # kinds are forced to user="guest").
            os.chmod(path, 0o666)
            srv.listen(16)
            print(f"pot-web: record socket listening at {path}",
                  file=sys.stderr, flush=True)
            delay = 1
            while True:
                conn, _ = srv.accept()
                threading.Thread(target=_record_conn, args=(conn,),
                                 daemon=True).start()
        except Exception as e:
            print(f"pot-web: RECORD SOCKET DOWN ({e!r}); guest "
                  f"recording paused, retrying in {delay}s — check "
                  f"RuntimeDirectory=proof-of-trust in pot-web.service",
                  file=sys.stderr, flush=True)
            try:
                srv.close()
            except Exception:
                pass
            time.sleep(delay)
            delay = min(delay * 2, 60)


def _peer_uid(conn):
    """SO_PEERCRED: who is really on the other end of the socket."""
    try:
        import struct
        cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                               struct.calcsize("iII"))
        _pid, uid, _gid = struct.unpack("iII", cred)
        return uid
    except Exception:
        return None


def _record_conn(conn):
    peer_uid = _peer_uid(conn)
    try:
        # No idle timeout: the session daemon holds ONE connection
        # for its whole life and may say nothing for minutes. A
        # 30s timeout here silently killed watcher logging for
        # good (recorder never reconnected) — silence with no
        # explanation in the chain (2026-12-15).
        conn.settimeout(None)
        buf = b""
        sent = 0
        while sent < 1000000:  # per-session chained-event ceiling
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 262144:
                break
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                sent += 1
                try:
                    ev = json.loads(line)
                    kind = ev.get("kind")
                    data = ev.get("data") or {}
                    if kind not in RECORD_KINDS or not isinstance(data, dict):
                        continue
                    if kind == "command":
                        text = str(data.get("text", ""))[:500]
                        iv = data.get("intervals_ms") or []
                        iv = [float(x) for x in iv[:500]
                              if isinstance(x, (int, float))]
                        origin = str(data.get("origin", "human"))[:10]
                        if origin not in ("human", "machine", "mixed"):
                            origin = "human"
                        log.append("guest", "command",
                                   {"text": text, "origin": origin,
                                    "intervals_ms": iv})
                        # Machine chars never trained on.
                        if origin == "human" and text and \
                                len(iv) == max(len(text) - 1, 0):
                            with lock:
                                stack.observe_typing(text, iv)
                    elif kind == "machine_typed":
                        log.append("guest", "machine_typed", {
                            "text": str(data.get("text", ""))[:200],
                            "execute": bool(data.get("execute")),
                            "newline_prob": data.get("newline_prob")
                            if isinstance(data.get("newline_prob"),
                                          (int, float)) else None,
                            "origin": str(data.get("origin",
                                                   "machine"))[:10]})
                    elif kind == "watcher_state":
                        # Live state only, never chained: /chain-info
                        # shows why the watcher is or is not fetching.
                        _watcher_state.clear()
                        _watcher_state.update({
                            "blocked": str(data.get("blocked", ""))[:40],
                            "last_decision": str(
                                data.get("last_decision", ""))[:40],
                            "decision_age_s": data.get("decision_age_s")
                            if isinstance(data.get("decision_age_s"),
                                          (int, float)) else None,
                            "input_age_s": data.get("input_age_s")
                            if isinstance(data.get("input_age_s"),
                                          (int, float)) else None,
                            "output_age_s": data.get("output_age_s")
                            if isinstance(data.get("output_age_s"),
                                          (int, float)) else None,
                            "alt_screen": bool(data.get("alt_screen")),
                            "queue": int(data.get("queue", 0))
                            if isinstance(data.get("queue"),
                                          (int, float)) else 0,
                            "fetching": bool(data.get("fetching")),
                            "at": time.time()})
                    elif kind == "machine_watch":
                        # Watcher decisions, so silence is debuggable
                        # from the chain with no SSH. Capped fields.
                        log.append("guest", "machine_watch", {
                            "decision": str(data.get("decision", ""))[:30],
                            "window_avg": data.get("window_avg")
                            if isinstance(data.get("window_avg"),
                                          (int, float)) else None,
                            "first_probs": [float(x) for x in
                                            (data.get("first_probs") or [])[:5]
                                            if isinstance(x, (int, float))],
                            "entropy_avg": data.get("entropy_avg")
                            if isinstance(data.get("entropy_avg"),
                                          (int, float)) else None,
                            "margin_avg": data.get("margin_avg")
                            if isinstance(data.get("margin_avg"),
                                          (int, float)) else None,
                            "tail_avg": data.get("tail_avg")
                            if isinstance(data.get("tail_avg"),
                                          (int, float)) else None,
                            "tokens": int(data.get("tokens", 0))
                            if isinstance(data.get("tokens"), (int, float))
                            else 0,
                            "error": str(data.get("error", ""))[:200],
                            "blocked": str(data.get("blocked", ""))[:60],
                            "content_head": str(
                                data.get("content_head", ""))[:80],
                            "transcript_chars": int(
                                data.get("transcript_chars", 0))
                            if isinstance(data.get("transcript_chars"),
                                          (int, float)) else 0,
                            **{k: (round(float(data[k]), 4)
                                   if isinstance(data.get(k),
                                                 (int, float))
                                   else str(data.get(k))[:40]
                                   if isinstance(data.get(k), str)
                                   else None)
                               for k in ("teacher", "teacher_p",
                                         "teacher_entropy",
                                         "teacher_margin", "teacher_tail",
                                         "local_model", "timing",
                                         "timing_predicted_ms",
                                         "timing_confidence",
                                         "timing_evidence",
                                         "timing_verdict",
                                         "timing_tempo_ms",
                                         "timing_pause_s",
                                         "queue_dropped_chars")
                               if k in data}})
                    elif kind == "password_prompt":
                        # timing only, never content — hard line
                        log.append("guest", "password_prompt", {
                            "keys": int(data.get("keys", 0)),
                            "duration_ms": float(data.get("duration_ms", 0)),
                            "intervals_ms": [float(x) for x in
                                             (data.get("intervals_ms") or [])[:500]
                                             if isinstance(x, (int, float))]})
                    elif kind == "self_update":
                        # Only root (pot-update.service) or jeremiah
                        # may record an update; guest cannot forge one.
                        try:
                            import pwd
                            owner_uid = pwd.getpwnam("jeremiah").pw_uid
                        except Exception:
                            owner_uid = None
                        if peer_uid not in (0, owner_uid):
                            continue
                        commit = str(data.get("commit", ""))[:40]
                        files = [str(x)[:60] for x in
                                 (data.get("files") or [])[:10]
                                 if isinstance(x, str)]
                        _last_update.clear()
                        _last_update.update({
                            "commit": commit, "files": files,
                            "result": str(data.get("result", ""))[:20],
                            "detail": str(data.get("detail", ""))[:2000]})
                        log.append("system", "self_update",
                                   dict(_last_update))
                    else:
                        log.append("guest", kind, {})
                except Exception:
                    continue
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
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
    if not os.environ.get("POT_NO_RECORD_SOCKET"):
        threading.Thread(target=record_socket_server, daemon=True).start()
    port = int(os.environ.get("POT_WEB_PORT", "80"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
