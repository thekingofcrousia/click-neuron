#!/usr/bin/env python3
"""Proof-of-trust self-updater: the box keeps itself current.

Every ~5 minutes (pot-update.timer) this polls the click-neuron repo
for a new commit on main. If proof-of-trust/ files changed, it
applies them and restarts only what changed. Jeremiah never runs
install commands again; a push to the repo goes live on the box
within minutes.

Fail-safe, in order:
  - commit-pinned raw URLs (no raw-cache lag, no moving target)
  - download everything and syntax-check it BEFORE touching /opt
  - back up every replaced file to /opt/proof-of-trust/.bak-<sha7>/
  - health-check after restart; on failure roll back and restart
  - a broken commit is retried 3 times, then left alone (the fix is
    a new push, which is a new commit, which retries) — never a
    5-minute crash loop, never a broken page/model/terminal
  - every applied/failed update is recorded in the chain via
    pot-web's record socket (kind=self_update, root/jeremiah only)

Stop it any time:  sudo systemctl disable --now pot-update.timer
"""
import fcntl
import json
import os
import pwd
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

OPT = Path(os.environ.get("POT_OPT", "/opt/proof-of-trust"))
STATE = Path(os.environ.get("POT_STATE", "/var/lib/proof-of-trust"))
API_URL = os.environ.get(
    "POT_UPDATE_API",
    "https://api.github.com/repos/thekingofcrousia/click-neuron/commits/main")
RAW_TEMPLATE = os.environ.get(
    "POT_UPDATE_RAW",
    "https://raw.githubusercontent.com/thekingofcrousia/click-neuron/"
    "{sha}/proof-of-trust")
RECORD_SOCKET = os.environ.get("POT_RECORD_SOCKET",
                               "/run/proof-of-trust/record.sock")
SYSTEMCTL = os.environ.get("POT_SYSTEMCTL", "systemctl")
INSTALL_USER = os.environ.get("POT_INSTALL_USER", "jeremiah")
FILES = ["install.sh", "pot-web.py", "pot-shell.py",
         "pot-session.py", "pot-attach.py",
         "mysterious.html", "pot-update.py", "layers.py"]
EXECUTABLE = {"pot-shell.py", "pot-session.py",
              "pot-attach.py", "pot-update.py"}
# file -> service to restart when only that file changed.
# pot-attach.py: NO restart — ttyd spawns it per browser, new
# clients get new code, and restarting ttyd kills every open
# websocket ("hit return to reconnect", 2026-12-15).
# mysterious.html: NO restart — pot-web reads it per request.
RESTARTS = {"pot-web.py": "pot-web.service",
            "pot-shell.py": "pot-session.service",
            "pot-session.py": "pot-session.service",
            "layers.py": "pot-session.service"}
MAX_ATTEMPTS = 3


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": "crousia-pot-update",
        "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def chain_log(commit, files, result, detail=""):
    """Tell the chain. Best-effort: a logging failure never blocks
    or undoes an update; fall back to a plain file."""
    ev = {"kind": "self_update", "data": {
        "commit": commit, "files": files, "result": result,
        "detail": detail[:4000]}}
    # Retry: after a rollback pot-web was just restarted and
    # its record socket may not be listening yet — that race
    # silently ate every failure detail since 2026-12-15.
    for attempt in range(10):
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect(RECORD_SOCKET)
            s.sendall((json.dumps(ev) + "\n").encode())
            s.close()
            return
        except OSError:
            time.sleep(2)
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with open(STATE / "self-update.log", "a") as f:
            f.write(json.dumps({**ev["data"], "wall": time.time()}) + "\n")
    except OSError:
        pass


def load_state():
    try:
        return json.loads((STATE / "update-state.json").read_text())
    except Exception:
        return {}


def save_state(state):
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATE / "update-state.json.tmp"
    tmp.write_text(json.dumps(state))
    os.replace(tmp, STATE / "update-state.json")


def syntax_ok(name, data):
    if name.endswith(".py"):
        compile(data.decode("utf-8"), name, "exec")  # raises on error
    elif name.endswith(".sh"):
        with tempfile.NamedTemporaryFile("wb", suffix=".sh",
                                         delete=False) as f:
            f.write(data)
            path = f.name
        try:
            r = subprocess.run(["bash", "-n", path],
                               capture_output=True, timeout=30)
            if r.returncode != 0:
                raise ValueError(r.stderr.decode()[:200])
        finally:
            os.unlink(path)


def systemctl(*args):
    return subprocess.run([SYSTEMCTL, *args], capture_output=True,
                          text=True, timeout=120)


SESSION_SOCK = os.environ.get(
    "POT_SESSION_SOCKET",
    "/var/lib/proof-of-trust-guest/session.sock")


def session_healthy():
    """Actually attach to the one session and read the screen.
    ttyd answering HTTP once masked a dead session daemon behind
    'the machine is waking up' (2026-12-15). Any replay bytes
    count: the prompt string itself may be cleared/scrolled away,
    and demanding it rolled back good updates."""
    for _ in range(20):
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(3)
            s.connect(SESSION_SOCK)
            s.sendall(b'{"rows": 24, "cols": 80}\n')
            buf, end = b"", time.time() + 4
            while not buf and time.time() < end:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            s.close()
            if buf:
                return True
        except OSError:
            pass
        time.sleep(1)
    return False


def healthy(services):
    """Page + terminal answer after a restart, and the session
    daemon really attaches. Model is never restarted by a
    file-only update, so it is not checked here."""
    checks = []
    if "pot-web.service" in services:
        checks.append("http://127.0.0.1/chain-head")
    if "pot-terminal.service" in services:
        checks.append("http://127.0.0.1:7681/")
    for url in checks:
        # 45 tries, not 10: pot-web startup (chain scan, layers
        # load) raced the old window on 2026-12-16 — new code
        # served /chain-info externally, then rolled back.
        for _ in range(45):
            try:
                fetch(url, timeout=3)
                break
            except Exception:
                time.sleep(1)
        else:
            return False
    if set(services) & {"pot-session.service", "pot-terminal.service"}:
        return session_healthy()
    return True


def install_file(name, data):
    dest = OPT / name
    fd, tmp = tempfile.mkstemp(dir=str(OPT), prefix=f".{name}.")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o755 if name in EXECUTABLE else 0o644)
    os.replace(tmp, dest)


def rollback(backup_dir, changed):
    for name in changed:
        saved = backup_dir / name
        if saved.exists():
            install_file(name, saved.read_bytes())


def apply(sha, downloads, changed):
    """Returns (result, detail). Raises nothing."""
    backup_dir = OPT / f".bak-{sha[:7]}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    for name in changed:
        cur = OPT / name
        if cur.exists():
            (backup_dir / name).write_bytes(cur.read_bytes())

    if "install.sh" in changed:
        was_healthy = session_healthy()
        # install.sh itself changed: let the new installer do the
        # whole job (units, timers, conditional restarts, verify),
        # pinned to this exact commit, as jeremiah like a manual run.
        # Back up the units too: rolling back files alone once left
        # new units + new attach pointing at a dead session daemon
        # (2026-12-15) — half-applied is worse than not applied.
        unit_dir = Path("/etc/systemd/system")
        unit_backup = {}
        for unit in unit_dir.glob("pot-*.service"):
            unit_backup[unit.name] = unit.read_bytes()
        for unit in unit_dir.glob("pot-*.timer"):
            unit_backup[unit.name] = unit.read_bytes()
        install_file("install.sh", downloads["install.sh"])
        env = dict(os.environ,
                   POT_RAW_BASE=RAW_TEMPLATE.format(sha=sha),
                   POT_COMMIT=sha, POT_SELF_UPDATE="1")
        try:
            uid = pwd.getpwnam(INSTALL_USER).pw_uid
            cmd = ["runuser", "-u", INSTALL_USER, "--", "env",
                   f"POT_RAW_BASE={env['POT_RAW_BASE']}",
                   f"POT_COMMIT={sha}", "POT_SELF_UPDATE=1",
                   "bash", str(OPT / "install.sh")]
            if os.getuid() == uid:
                cmd = ["bash", str(OPT / "install.sh")]
        except KeyError:
            cmd = ["bash", str(OPT / "install.sh")]
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=1800, env=env)
        if r.returncode == 0:
            return "applied", "via install.sh"
        if not was_healthy:
            # Session was down before the update; installer verify
            # failing on that same down session must not roll back
            # the fix. Keep new files/units, restart, let the
            # supervisor/watchdog heal it.
            systemctl("daemon-reload")
            for svc in ("pot-web.service", "pot-session.service",
                        "pot-terminal.service"):
                systemctl("reset-failed", svc)
            systemctl("restart", "pot-web.service",
                      "pot-session.service", "pot-terminal.service")
            out = r.stdout + r.stderr
            print("pot-update: installer failed but session was "
                  "unhealthy before; keeping new code. Tail:\n"
                  + out[-4000:], file=sys.stderr)
            return "applied", "installer verify failed; session was unhealthy before, kept new code"
        rollback(backup_dir, changed)
        for name, data in unit_backup.items():
            (unit_dir / name).write_bytes(data)
        systemctl("daemon-reload")
        for svc in ("pot-web.service", "pot-session.service",
                    "pot-terminal.service"):
            systemctl("reset-failed", svc)
        systemctl("restart", "pot-web.service", "pot-session.service",
                  "pot-terminal.service")
        # Never truncate the reason: full tail to the journal,
        # ERROR lines + tail to the chain. A 300-char tail once
        # hid exactly which verify step failed (2026-12-15).
        out = r.stdout + r.stderr
        print("pot-update: installer output tail:\n" + out[-8000:],
              file=sys.stderr)
        errors = "\n".join(l for l in out.splitlines()
                           if "ERROR" in l or "error" in l.lower())
        return "failed", (errors + "\n---\n" + out[-2000:]).strip()

    was_healthy = session_healthy() if any(
        RESTARTS.get(n) == "pot-session.service" for n in changed) else True
    for name in changed:
        install_file(name, downloads[name])
    services = sorted({RESTARTS[n] for n in changed if n in RESTARTS})
    for svc in services:
        systemctl("reset-failed", svc)  # clear start-limit-hit
        systemctl("restart", svc)
    if services and not healthy(services):
        if not was_healthy:
            # Broken before, still broken after: keep the new
            # code (supervisor/watchdog in it are the heal) and
            # restart once more instead of rolling back to the
            # version that was already down.
            for svc in services:
                systemctl("reset-failed", svc)
                systemctl("restart", svc)
            return "applied", "session was unhealthy before update; kept new code"
        rollback(backup_dir, changed)
        for svc in services:
            systemctl("reset-failed", svc)
            systemctl("restart", svc)
        if not healthy(services):
            # Rolled back and STILL unhealthy: keep trying rather
            # than leaving a dead daemon behind a failed update.
            for svc in services:
                systemctl("reset-failed", svc)
                systemctl("restart", svc)
            watchdog()
        return "failed", "health check failed; rolled back"
    return "applied", ("restarted " + ",".join(services)) if services \
        else "no restart needed"


def watchdog():
    """Self-heal between updates: a dead session/web/terminal is
    reset-failed + restarted on every timer tick, new commit or
    not. Start-limit-hit once stranded browsers at "the machine
    is waking up" with nobody to run systemctl (2026-12-15)."""
    for svc in ("pot-session.service", "pot-web.service",
                "pot-terminal.service"):
        try:
            r = systemctl("is-active", svc)
            state = (r.stdout or "").strip()
            if state in ("active", "activating", "reloading"):
                continue
            systemctl("reset-failed", svc)
            systemctl("restart", svc)
            chain_log("watchdog", [svc], "watchdog_restart",
                      f"was {state or 'unknown'}")
            print(f"pot-update: watchdog restarted {svc} (was {state})")
        except Exception as e:
            print(f"pot-update: watchdog {svc}: {e}", file=sys.stderr)


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(STATE / "update.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # another update already running
    watchdog()

    try:
        sha = json.loads(fetch(API_URL))["sha"]
    except Exception as e:
        print(f"pot-update: cannot reach GitHub: {e}", file=sys.stderr)
        return 0  # offline is not an error worth logging to the chain

    state = load_state()
    if state.get("commit") == sha:
        return 0
    attempts = state.get("attempts", 0) if state.get("pending") == sha else 0

    try:
        base = RAW_TEMPLATE.format(sha=sha)
        downloads = {name: fetch(f"{base}/{name}") for name in FILES}
        for name, data in downloads.items():
            syntax_ok(name, data)
    except Exception as e:
        attempts += 1
        if attempts >= MAX_ATTEMPTS:
            save_state({"commit": sha})
            chain_log(sha, [], "failed",
                      f"download/syntax check failed {attempts}x: {e}")
        else:
            save_state({"commit": state.get("commit"),
                        "pending": sha, "attempts": attempts})
            chain_log(sha, [], "failed",
                      f"download/syntax check: {e} (attempt {attempts})")
        return 0

    changed = [name for name in FILES
               if not (OPT / name).exists()
               or (OPT / name).read_bytes() != downloads[name]]
    if not changed:
        save_state({"commit": sha})
        return 0  # commit touched other things; nothing to do

    result, detail = apply(sha, downloads, changed)
    if result == "applied":
        save_state({"commit": sha})
    else:
        attempts += 1
        if attempts >= MAX_ATTEMPTS:
            save_state({"commit": sha})
            detail += f" (gave up after {attempts} attempts)"
        else:
            save_state({"commit": state.get("commit"),
                        "pending": sha, "attempts": attempts})
    chain_log(sha, changed, result, detail)
    print(f"pot-update: {sha[:7]} {result}: {changed} {detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
