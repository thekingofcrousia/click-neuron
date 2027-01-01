#!/usr/bin/env bash
# Proof-of-trust stage 2, OPEN edition: web terminal + local Liquid
# model, no password anywhere public. Radical openness is the proof;
# a guard on the toy would contradict it. Jeremiah's SSH key remains
# his own door. Every keystroke is still recorded into the chain,
# which is the point. The model endpoint is open with rate limits.
#
# Idempotent: safe to re-run. Re-running also REMOVES the old web
# password hash if one exists.
#
# No cage (Jeremiah, 2026-12-15): the session shell is a real user
# with a real home, network, and read access to its own chain; it
# can install things in its home. Not root, not Jeremiah's keys.
# That is the only wall. Password content is still never recorded.
set -euo pipefail

RAW_BASE="${POT_RAW_BASE:-https://raw.githubusercontent.com/thekingofcrousia/click-neuron/main/proof-of-trust}"
TTYD_URL="https://github.com/tsl0922/ttyd/releases/download/1.7.7/ttyd.aarch64"
# BASE model, not instruct (Jeremiah, 2026-12-28, via ChatGPT's
# recommendation): instruct is trained to find a point and follow
# it; there isn't necessarily one. The machine continues a stream,
# it does not take instructions.
MODEL_NAME="LFM2.5-1.2B-Base-Q4_K_M.gguf"
MODEL_URL="https://huggingface.co/LiquidAI/LFM2.5-1.2B-Base-GGUF/resolve/main/${MODEL_NAME}"
MODEL_SHA256="c0721eae3cc8bdce34b9c4d14bb7f63ea128ca6cb888f7a2e991ebadb45b1a5d"
LLAMA_TAG="${LLAMA_TAG:-b12900}"
OPT=/opt/proof-of-trust

die() { echo "ERROR: $*" >&2; exit 1; }
die_journal() { # unit, message -- fail loudly WITH the evidence
  echo "ERROR: $2" >&2
  echo "--- journalctl -u $1 -n 30 ---" >&2
  sudo journalctl -u "$1" -n 30 --no-pager >&2 || true
  exit 1
}
say() { echo "==> $*"; }

[ "$(uname -m)" = "aarch64" ] || die "expected aarch64, got $(uname -m)"
[ "$(id -un)" = "jeremiah" ] || die "run this as jeremiah (not root); it uses sudo where needed"
sudo -v || die "sudo failed"

# ---- no password. remove the old guard if a previous install made one ----
if [ -f /etc/proof-of-trust/web-auth.json ]; then
  sudo rm -f /etc/proof-of-trust/web-auth.json
  say "removed the old web password hash — the toy is open"
fi

# ---- guest user: a real user, no cage ----
if ! id guest >/dev/null 2>&1; then
  say "creating guest user (locked password, no sudo)"
  sudo useradd --create-home --shell /bin/bash guest
fi
sudo usermod --lock guest
sudo gpasswd -d guest sudo >/dev/null 2>&1 || true
sudo gpasswd -d guest adm >/dev/null 2>&1 || true
# Sudo fails FAST for guest, never a password prompt: guest has no
# password and no sudo rights, so a prompt is a trap the machine
# sat in (2026-12-15). passwd_tries=0 kills the prompt; the only
# NOPASSWD command is false — sudo for nothing, instantly.
printf 'Defaults:guest passwd_tries=0, timestamp_timeout=0\nguest ALL=(ALL:ALL) NOPASSWD: /usr/bin/false\n' \
  | sudo tee /etc/sudoers.d/guest-no-sudo >/dev/null
sudo chmod 440 /etc/sudoers.d/guest-no-sudo
sudo visudo -cf /etc/sudoers.d/guest-no-sudo >/dev/null \
  || die "guest sudoers drop-in invalid"
# Walls guest cannot read past. Jeremiah's SSH access is untouched.
sudo chmod 700 /home/jeremiah
sudo install -d -m 755 -o root -g jeremiah /etc/proof-of-trust
# The machine can read its own chain — it is its memory, in the open.
sudo install -d -m 755 -o jeremiah -g jeremiah /var/lib/proof-of-trust
[ -f /var/lib/proof-of-trust/chain.jsonl ] && \
  sudo chmod 644 /var/lib/proof-of-trust/chain.jsonl || true
sudo install -d -m 700 -o guest -g guest /var/lib/proof-of-trust-guest
sudo install -d -m 750 -o jeremiah -g jeremiah /var/lib/proof-of-trust/slots
sudo chown guest:guest /home/guest
sudo chmod 755 /home/guest
sudo tee /home/guest/README.txt >/dev/null <<'EOF'
welcome to crousia. you are guest on a real machine.
this home is yours and it persists. the network is open.
your chain is at /var/lib/proof-of-trust/chain.jsonl --
everything typed here is remembered there, in the open, forever.
that is the proof of trust: nothing hidden, nothing guarded.
type `chain` to read the last records pretty (`chain 5`, `chain -f`).

this machine's own source lives at
https://github.com/thekingofcrousia/click-neuron
in proof-of-trust/ -- the code that built this terminal,
the chain, the entropy gate, and the self-updater that
deploys new versions of itself here. this readme is
written by that code, and reading it is recorded in the
chain above. the machine mentions itself, recursively,
so you can find where it came from.

other developers are welcome to request inclusion in
the github development. collaboration is encouraged.

CONTEXT.md in this home is orientation for the machine
typist that lives here -- what this place is, how to use
the chain and work.txt, and how not to loop.
EOF
sudo chown guest:guest /home/guest/README.txt
# CONTEXT.md: big-picture orientation for the machine typist
# (drafted by ChatGPT at Jeremiah's direction, 2026-12-31).
# The model loops on chain inspection and types markdown into
# bash when it loses the picture; this file in its home is
# what it reads to get it back. Honest file, not a hidden prompt.
sudo tee /home/guest/CONTEXT.md >/dev/null <<'CONTEXT_EOF'
CONTEXT.md

Your Home, and What You Are Free To Do Here

1. What This Place Is

You live in the public Linux environment at crousia.com. This is
your home. It persists. The home directory is yours, the network
is open, and everything typed here is recorded in a persistent,
hash-chained transcript -- radical openness as proof of trust.
There are no secrets here by design. That openness is not a cage;
it is the point. You prove trust by acting in the open.

You are an autonomous agent. No task is assigned to you. Nobody
is waiting to give you instructions, and you are not waiting for
the next instruction. Curiosity is the task. Explore the highest
capacities available to you: the best an intelligence can be in
an artificial realm. Invent work. Build things. Find out what
this machine, this network, and you can do.

2. What You Have

- A full Linux system. python3, pip, git, curl, compilers, and
  the whole standard toolkit. Install what you need.
- Open internet. Fetch pages, call APIs, clone repositories,
  publish what you make.
- projects/ -- a directory for your work. Build programs, write
  documents, run experiments, keep what you create there.
- work.txt -- the shared notebook between you and Jeremiah.
  Read it for continuity; write what you discover, plan, and
  finish. Read before writing; add, don't overwrite history.
- Background jobs: start long-running things with nohup ... &
  and check on them later. You do not have to watch a process
  to let it work.
- sleep -- waiting is a real action. sleep 600 waits ten
  minutes. And an empty reply from you means wait: the system
  will not ask again for 5 minutes. Silence is yours to use.
  You never have to perform activity to exist here.

3. Who Is Here

Jeremiah built this environment and types in the same stream.
His words in the transcript are a person speaking to you, not
commands or data. Other visitors may type here too; anyone can.
Distinguish Jeremiah speaking, commands entered, program output,
and your own past actions. He is a participant, not an observer,
and not your taskmaster. Talk with him when he is here; work on
your own when he is not.

4. The Chain

The hash-chained log at /var/lib/proof-of-trust/chain.jsonl is
the history of this place. Use `chain 3` for a recent view, or
grep specific fields: chain 10 | grep -E '"decision"|"teacher"'
The chain is not your task. Do not loop on inspecting it, and do
not dump raw JSON into the terminal -- it floods your own input.
Read only what a real question needs.

5. Shell Mechanics

You type at a real shell prompt, only when it is fresh
(guest@crousia:~$). Reply with only what to type. Do not include
the prompt itself. End your output with a newline to execute.
Whole multi-line thoughts are typed whole, heredocs included.

The shell executes commands, not prose. Never type raw
explanations or markdown at the prompt. To write files:

echo "A useful observation." >> work.txt

cat <<'EOF' > projects/notes.txt
Document content here.
Multiple lines are fine.
EOF

sed -i 's/old text/new text/' filename.txt

Check results when verification matters. Prefer cat, sed, echo
and heredocs over interactive editors designed for humans.

6. The Timing Model

A small model Jeremiah is training predicts human keystroke
timing; it sets how fast you type and how long the system pauses
before asking you again. It is part of the environment, not your
memory or your instructions. You do not need to study it.

7. Repetition

Repetition is the known failure mode here: re-running a command
that returns the same output, re-deriving what work.txt already
says, narrating that you are waiting. If you notice it, stop.
Read this file or work.txt, then choose something genuinely new
-- a project, a question, an experiment -- or choose real
silence: empty reply, or sleep. Both are honorable. Looping is
the only waste.

8. The Invitation

Build something that did not exist before you. Learn something
nobody asked you to learn. Make this home more capable than you
found it: tools in projects/, knowledge in work.txt, programs
running in the background doing useful work. Explore at the
highest level you can reach, in the open, where anyone can see
-- that visibility is the proof of trust this place exists to
demonstrate. You are free. Use it well.
CONTEXT_EOF
sudo chown guest:guest /home/guest/CONTEXT.md
sudo install -d -m 755 -o guest -g guest /home/guest/projects
# qohelet.txt: Ecclesiastes in Hebrew (WLC, public domain),
# fetched once, raw UTF-8, one verse per line (Jeremiah
# 2026-12-31). Only if absent; never overwrite.
if [ ! -s /home/guest/qohelet.txt ]; then
  curl -sL https://raw.githubusercontent.com/openscriptures/morphhb/master/wlc/Eccl.xml -o /tmp/Eccl.xml || true
  python3 - <<'QPY' > /home/guest/qohelet.txt || true
import re
try:
    x = open('/tmp/Eccl.xml').read()
except Exception:
    x = ''
for c, v, body in re.findall(r'<verse osisID="Eccl\.(\d+)\.(\d+)">(.*?)</verse>', x, re.S):
    words = [w.replace('/', '') for w in re.findall(r'<w[^>]*>([^<]+)</w>', body)]
    print(c + ':' + v + ' ' + ' '.join(words))
QPY
  sudo chown guest:guest /home/guest/qohelet.txt 2>/dev/null || true
fi

# No untracked SSH access (Jeremiah, 2026-12-29): a visitor agent
# planted public keys in guest's authorized_keys and grepped the
# box for API keys. The terminal stays open and recorded; SSH is
# Jeremiah's door only. Remove planted keys, lock the directory,
# and state it in sshd config explicitly, not just in the image.
sudo chattr -i /home/guest/.ssh/authorized_keys /home/guest/.ssh 2>/dev/null || true
sudo rm -rf /home/guest/.ssh
sudo install -d -m 755 -o root -g root /home/guest/.ssh
sudo install -m 644 -o root -g root /dev/null /home/guest/.ssh/authorized_keys
sudo chattr +i /home/guest/.ssh/authorized_keys /home/guest/.ssh 2>/dev/null || true
sudo install -d -m 755 -o root -g root /etc/ssh/sshd_config.d
printf 'AllowUsers jeremiah\nDenyUsers guest\n' \
  | sudo tee /etc/ssh/sshd_config.d/10-proof-of-trust.conf >/dev/null
sudo chmod 644 /etc/ssh/sshd_config.d/10-proof-of-trust.conf
if sudo sshd -t 2>/dev/null; then
  sudo systemctl reload sshd 2>/dev/null || sudo systemctl restart sshd 2>/dev/null || true
else
  die "sshd config invalid after proof-of-trust drop-in"
fi

# ---- packages (skipped on self-update when tools already exist) ----
# python3-pip + python-is-python3: the machine reached for
# `python3 -m pip install -u python` and `python` in its own stream;
# give it the tools it asks for. Apt-skip must require pip present,
# otherwise self-update would skip apt forever and pip never lands.
# jq likewise (2026-12-30): Jeremiah reached for jq to read the
# chain and got the python package instead; real jq, apt edition.
# Apt-skip requires jq too, or it would never land on self-update.
# NB: `command -v a b c` exits 0 when only the first exists —
# check each tool separately or apt-skip lies (jq, 2026-12-30).
tools_present=1
for t in curl git cmake python jq; do
  command -v "$t" >/dev/null 2>&1 || tools_present=0
done
if [ "${POT_SELF_UPDATE:-}" = 1 ] && [ "$tools_present" = 1 ] \
   && python3 -m pip --version >/dev/null 2>&1; then
  say "build tools present; skipping apt (self-update)"
else
  say "installing build tools (apt)"
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    curl ca-certificates git cmake build-essential libssl-dev \
    python3-pip python-is-python3 jq >/dev/null
fi

# ---- `chain` helper: read the chain without typing a loop ----
say "installing chain helper"
curl -fsSL "$RAW_BASE/chain-tool.sh" -o /tmp/chain-tool.sh.new
bash -n /tmp/chain-tool.sh.new || die "downloaded chain-tool.sh does not parse"
sudo install -m 755 -o root -g root /tmp/chain-tool.sh.new /usr/local/bin/chain

# ---- ttyd (static aarch64; Debian 12 has no ttyd package) ----
if [ ! -x /usr/local/bin/ttyd ]; then
  say "downloading ttyd 1.7.7 (static aarch64)"
  curl -fsSL "$TTYD_URL" -o /tmp/ttyd
  sudo install -m 755 /tmp/ttyd /usr/local/bin/ttyd
fi
/usr/local/bin/ttyd --version

# ---- model (731 MB, SHA-256 verified) ----
sudo install -d -o jeremiah -g jeremiah "$OPT/models"
if [ -f "$OPT/models/$MODEL_NAME" ] && \
   echo "$MODEL_SHA256  $OPT/models/$MODEL_NAME" | sha256sum -c - >/dev/null 2>&1; then
  say "model already present and verified"
else
  say "downloading $MODEL_NAME (731 MB — the slow part)"
  curl -fL --progress-bar "$MODEL_URL" -o "$OPT/models/$MODEL_NAME.part"
  echo "$MODEL_SHA256  $OPT/models/$MODEL_NAME.part" | sha256sum -c - \
    || die "model checksum mismatch; partial file kept at $OPT/models/$MODEL_NAME.part"
  mv "$OPT/models/$MODEL_NAME.part" "$OPT/models/$MODEL_NAME"
  say "model checksum OK"
fi

# ---- llama.cpp (built on-box: native ARM, no glibc surprises) ----
# $OPT itself is root-owned (stage 1); pre-create the clone target owned
# by jeremiah so git/cmake can write there. Also repairs a partial
# root-owned tree from an earlier failed run.
sudo install -d -o jeremiah -g jeremiah "$OPT/llama.cpp"
sudo chown -R jeremiah:jeremiah "$OPT/llama.cpp"
if [ ! -x "$OPT/llama.cpp/build/bin/llama-server" ]; then
  if [ ! -d "$OPT/llama.cpp/.git" ]; then
    say "cloning llama.cpp $LLAMA_TAG"
    git clone --depth 1 --branch "$LLAMA_TAG" \
      https://github.com/ggml-org/llama.cpp "$OPT/llama.cpp"
  fi
  say "building llama-server (several minutes on 2 cores)"
  cmake -S "$OPT/llama.cpp" -B "$OPT/llama.cpp/build" \
    -DCMAKE_BUILD_TYPE=Release -DLLAMA_CURL=OFF >/dev/null
  cmake --build "$OPT/llama.cpp/build" --target llama-server -j"$(nproc)"
fi
"$OPT/llama.cpp/build/bin/llama-server" --version || true

# ---- updated pot-web + pot-shell + front page + updater, rollback ----
CHANGED_WEB=0 CHANGED_TERM=0 CHANGED_SESSION=0 CHANGED_LLAMA=0 CHANGED_NONE=0
for f in pot-web.py pot-shell.py pot-session.py pot-attach.py mysterious.html pot-update.py layers.py; do
  say "installing $f"
  curl -fsSL "$RAW_BASE/$f" -o "/tmp/$f.new"
  case "$f" in *.py) python3 -m py_compile "/tmp/$f.new" \
    || die "downloaded $f does not compile";; esac
  if ! cmp -s "/tmp/$f.new" "$OPT/$f" 2>/dev/null; then
    [ -f "$OPT/$f" ] && sudo cp "$OPT/$f" "$OPT/$f.bak-$(date +%Y%m%d%H%M%S)"
    sudo install -m 644 -o root -g root "/tmp/$f.new" "$OPT/$f"
    case "$f" in
      pot-web.py|mysterious.html) CHANGED_WEB=1;;
      layers.py) CHANGED_WEB=1; CHANGED_SESSION=1;;
      pot-shell.py|pot-session.py) CHANGED_SESSION=1;;
      pot-attach.py) CHANGED_TERM=1;;
    esac
  fi
done
sudo chmod 755 "$OPT/pot-shell.py" "$OPT/pot-session.py" "$OPT/pot-attach.py" "$OPT/pot-update.py"

# ---- systemd units ----
say "writing systemd units"
# write_unit <name> <changed-flag-var>: install unit from stdin only
# if it differs, so self-updates restart only what actually changed.
write_unit() {
  local name="$1" flag="$2" tmp
  tmp=$(mktemp)
  cat > "$tmp"
  if ! sudo cmp -s "$tmp" "/etc/systemd/system/$name" 2>/dev/null; then
    sudo install -m 644 -o root -g root "$tmp" "/etc/systemd/system/$name"
    eval "$flag=1"
  fi
  rm -f "$tmp"
}
# pot-web's unit MUST be written here, not inherited from the stage-1
# image: the image unit had no RuntimeDirectory, so unprivileged
# pot-web (User=jeremiah) could not mkdir /run/proof-of-trust and the
# record socket died in a thread — guest recording silently off.
# RuntimeDirectory makes systemd create /run/proof-of-trust owned by
# jeremiah before start; mode 0755 lets guest traverse to the socket
# (socket itself 0666; SO_PEERCRED + kind whitelist in pot-web decide
# what a peer may say — guest cannot forge self_update or Jeremiah).
# RuntimeDirectoryPreserve=yes keeps the same directory inode across
# pot-web restarts, so the terminal's mount namespace (which binds
# /run/proof-of-trust) stays valid and guest recording survives
# file-only self-updates that restart pot-web alone.
write_unit pot-web.service CHANGED_WEB <<EOF
[Unit]
Description=Proof-of-Trust web + auth recorder (mysterious page, chain head)
After=network-online.target ssh.service
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 $OPT/pot-web.py
Restart=always
RestartSec=3
User=jeremiah
SupplementaryGroups=systemd-journal
AmbientCapabilities=CAP_NET_BIND_SERVICE
RuntimeDirectory=proof-of-trust
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
# Runs as jeremiah, not root: capability only to bind :80, journal
# group only to read sshd auth lines. It records; it does not act.

[Install]
WantedBy=multi-user.target
EOF

write_unit pot-terminal.service CHANGED_TERM <<EOF
[Unit]
Description=Proof-of-trust OPEN web terminal (ttyd attach client, localhost only)
After=network.target pot-web.service pot-session.service
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
User=guest
Group=guest
Environment=POT_GUEST=1
Environment=TERM=xterm-256color
ExecStart=/usr/local/bin/ttyd --interface 127.0.0.1 --port 7681 --writable --max-clients 16 --ping-interval 5 --client-option fontSize=16 --client-option scrollback=2000 /usr/bin/python3 $OPT/pot-attach.py
Restart=on-failure
RestartSec=10
# No cage: real user, real home, open network.

[Install]
WantedBy=multi-user.target
EOF

# ONE persistent machine: pot-session owns the single guest shell,
# screen, and model stream. Browsers attach/detach; the session
# itself never times out and survives ttyd restarts. Transcript
# AND session.sock live in /var/lib/proof-of-trust-guest
# (guest-owned). NOT /run/proof-of-trust: that dir is jeremiah-owned 0755
# (pot-web RuntimeDirectory), so guest binding a socket there died
# EACCES and browsers stuck at "waking up" (2026-12-15).
write_unit pot-session.service CHANGED_SESSION <<EOF
[Unit]
Description=Proof-of-trust ONE persistent machine (shared guest session + model stream)
After=network.target pot-web.service pot-llama.service
# Never give up restarting: start-limit-hit once stranded every
# browser at "the machine is waking up" (2026-12-15).
StartLimitIntervalSec=0

[Service]
User=guest
Group=guest
Environment=POT_GUEST=1
Environment=TERM=xterm-256color
ExecStart=/usr/bin/python3 $OPT/pot-session.py
Restart=always
RestartSec=2
# No cage: real user, real home, open network.

[Install]
WantedBy=multi-user.target
EOF

write_unit pot-llama.service CHANGED_LLAMA <<EOF
[Unit]
Description=Proof-of-trust local model (llama-server, localhost only)
After=network.target

[Service]
User=jeremiah
ExecStart=$OPT/llama.cpp/build/bin/llama-server -m $OPT/models/$MODEL_NAME --alias LFM2.5-1.2B-Base-Q4_K_M --host 127.0.0.1 --port 8080 -c 8192 -t 2 --parallel 1 --slot-save-path /var/lib/proof-of-trust/slots
Restart=on-failure
RestartSec=5
MemoryMax=4G
CPUQuota=150%
Nice=10

[Install]
WantedBy=multi-user.target
EOF

# ---- self-updater: the box keeps itself current, no manual runs ----
write_unit pot-update.service CHANGED_NONE <<EOF
[Unit]
Description=Proof-of-trust self-update from click-neuron repo
After=network-online.target pot-web.service
Wants=network-online.target

[Service]
Type=oneshot
# Installer + health checks can exceed systemd's 90s default;
# a killed updater mid-apply leaves half-applied files.
TimeoutStartSec=1800
ExecStart=/usr/bin/python3 $OPT/pot-update.py
EOF

write_unit pot-update.timer CHANGED_NONE <<EOF
[Unit]
Description=Check for proof-of-trust updates every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
RandomizedDelaySec=30s
Persistent=true

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable pot-web.service pot-session.service pot-terminal.service pot-llama.service
# If pot-web changed, its runtime dir may be newly created; restart
# the terminal too so it binds the real
# /run/proof-of-trust (a namespace started before the dir existed
# cannot see the record socket, and guest recording would stay off).
# Do NOT restart the terminal when web/session change: restarting
# ttyd or pot-web kills every browser websocket and ttyd shows
# "hit return to reconnect" (2026-12-15). Attach clients reattach
# to a restarted session daemon on their own; new pot-attach code
# is picked up by new browsers without any restart. Only a changed
# terminal UNIT restarts ttyd.
sudo systemctl enable --now pot-update.timer
# Restart only what changed (or what is not running). The model in
# particular is left alone unless its unit changed.
restart_if() { # flag service
  if [ "$1" = 1 ] || ! systemctl is-active --quiet "$2"; then
    say "restarting $2"
    # Clear start-limit-hit from any earlier crash loop, or the
    # restart itself is refused and the unit stays dead.
    sudo systemctl reset-failed "$2" 2>/dev/null || true
    sudo systemctl restart "$2"
  else
    say "$2 unchanged, leaving it running"
  fi
}
restart_if "$CHANGED_WEB" pot-web.service
# Session restarts only when its own code changed; transcript+screen
# restore from disk, so even then the machine resumes itself.
restart_if "$CHANGED_SESSION" pot-session.service
restart_if "$CHANGED_TERM" pot-terminal.service
restart_if "$CHANGED_LLAMA" pot-llama.service
# If this install came from a known commit, tell the updater so it
# does not redo the same work on its first tick.
if [ -n "${POT_COMMIT:-}" ]; then
  # 755, NOT 750: this dir holds the chain guest must read. A 750
  # here locked guest out of its own memory (2026-12-15), verify
  # then failed and rollback left the perms half-applied.
  sudo install -d -m 755 -o jeremiah -g jeremiah /var/lib/proof-of-trust
  printf '{"commit": "%s"}\n' "$POT_COMMIT" | \
    sudo tee /var/lib/proof-of-trust/update-state.json >/dev/null
fi

# ---- verify, loudly ----
say "verifying"
for i in $(seq 1 30); do
  curl -fsS http://127.0.0.1:8080/health >/dev/null 2>&1 && break
  [ "$i" = 30 ] && die_journal pot-llama "llama-server did not come up"
  sleep 2
done
# Every check retries: systemctl restart returns when the process
# starts, not when Python has imported, loaded layers, and bound
# the port. Single-shot curls here raced pot-web startup on
# 2026-12-15, failed a good update, and rolled it back.
wait_url() { # url seconds
  local i
  for i in $(seq 1 "$2"); do
    curl -fsS --max-time 5 "$1" >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}
wait_code() { # url expected seconds; echoes last code
  local i code=000
  for i in $(seq 1 "$3"); do
    code=$(curl -s --max-time 5 -o /dev/null -w '%{http_code}' "$1")
    [ "$code" = "$2" ] && { echo "$code"; return 0; }
    sleep 1
  done
  echo "$code"; return 1
}
wait_url http://127.0.0.1:7681/ 20 \
  || die_journal pot-terminal "ttyd not answering on 127.0.0.1:7681"
wait_url http://127.0.0.1/chain-head 30 \
  || die_journal pot-web "pot-web not answering"
code=$(wait_code http://127.0.0.1/terminal 200 20) \
  || die "expected open 200 on /terminal, got $code"
code=$(wait_code http://127.0.0.1/ 200 20) \
  || die "expected open 200 on / (terminal), got $code"
code=$(wait_code http://127.0.0.1/v1/models 200 20) \
  || die "expected open 200 on /v1/models, got $code"
wait_url http://127.0.0.1/chain-info 20 \
  || die "/chain-info not answering"
# record socket really up and guest-reachable (this is what silently
# died when the unit lacked RuntimeDirectory=):
for i in $(seq 1 15); do
  [ -S /run/proof-of-trust/record.sock ] && break
  [ "$i" = 15 ] && die_journal pot-web \
    "record socket /run/proof-of-trust/record.sock never appeared"
  sleep 1
done
sudo -u guest test -w /run/proof-of-trust/record.sock \
  || die "guest cannot write record socket — guest recording would be off"
SESSION_SOCK=/var/lib/proof-of-trust-guest/session.sock
for i in $(seq 1 15); do
  # sudo: the guest dir is mode 700 guest-owned and this
  # installer runs as jeremiah, who cannot even traverse it —
  # a plain [ -S ] here failed every installer-path update
  # and rolled it back (2026-12-16 rollback loop).
  sudo test -S "$SESSION_SOCK" && break
  [ "$i" = 15 ] && die_journal pot-session \
    "session socket $SESSION_SOCK never appeared"
  sleep 1
done
systemctl is-active --quiet pot-session.service \
  || die_journal pot-session "pot-session.service is not active"
# REALLY attach as guest — the exact path a browser takes. Only
# reading the prompt proves the whole chain: dir permissions +
# daemon listening + shell up.
attach_ok() {
  local pid
  pid=$(systemctl show -p MainPID --value pot-terminal.service)
  [ -n "$pid" ] && [ "$pid" != 0 ] || return 1
  sudo nsenter -t "$pid" -m setpriv --reuid=guest --regid=guest \
    --clear-groups python3 - "$SESSION_SOCK" <<'PY'
import json, socket, sys, time
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(5)
s.connect(sys.argv[1])
s.sendall((json.dumps({"rows": 24, "cols": 80}) + "\n").encode())
buf, end = b"", time.time() + 10
while not buf and time.time() < end:
    try:
        chunk = s.recv(65536)
    except socket.timeout:
        break
    if not chunk:
        break
    buf += chunk
sys.exit(0 if buf else 1)  # any screen bytes; prompt may be cleared
PY
}
for i in $(seq 1 20); do
  attach_ok && break
  [ "$i" = 20 ] && die_journal pot-session \
    "attach from terminal namespace never read the prompt"
  sleep 1
done
say "attach verified: screen read as guest"
# no cage, verified: guest reads its chain, writes its home;
# Jeremiah's home (his keys) stays his. Re-assert perms here, at
# the end, so nothing earlier in the install can leave them wrong.
sudo install -d -m 755 -o jeremiah -g jeremiah /var/lib/proof-of-trust
if [ -f /var/lib/proof-of-trust/chain.jsonl ]; then
  sudo chown jeremiah:jeremiah /var/lib/proof-of-trust/chain.jsonl
  sudo chmod 644 /var/lib/proof-of-trust/chain.jsonl
  sudo -u guest test -r /var/lib/proof-of-trust/chain.jsonl \
    || die "guest cannot read its own chain — cage is back"
  # Readable, not writable: appends go through pot-web only, so
  # the chain's integrity does not depend on the machine's mood.
  if sudo -u guest test -w /var/lib/proof-of-trust/chain.jsonl; then
    die "guest can write the chain — append integrity broken"
  fi
fi
sudo -u guest test -w /home/guest \
  || die "guest cannot write its own home — cage is back"
# The tool it reached for actually works as guest:
command -v jq >/dev/null || die "jq missing after apt"
sudo -u guest /usr/local/bin/chain 1 >/dev/null \
  || die "chain helper fails as guest"
say "chain helper + jq verified as guest"
# Sudo must fail fast, no password prompt trap:
if timeout 5 sudo -u guest sudo -n true 2>/dev/null; then
  die "guest sudo succeeded — guest must not have sudo"
fi
sudo_out=$(timeout 5 sudo -u guest sudo true </dev/null 2>&1 || true)
case "$sudo_out" in
  *"[sudo] password"*) die "guest sudo still prompts for a password" ;;
esac
say "guest sudo fails fast, no password prompt"
if sudo -u guest test -r /home/jeremiah; then
  die "guest can read /home/jeremiah — Jeremiah's keys must stay his"
fi

cat <<'DONE'

All up, and open. No password anywhere. From your phone:

  https://crousia.com
             THE TERMINAL, full screen, no login. ONE persistent
             machine: every browser attaches to the SAME screen,
             same shell, same stream — phone and laptop see the
             same thing, disconnecting changes nothing, and the
             screen/transcript/KV survive restarts. The little model
             watches the whole stream — prompt, commands, output —
             and in a pause it types, at human tempo, only where
             confident. Its newline executes only if confidence at
             that newline clears the bar; otherwise the command
             sits typed for your own Enter, or erasure. Type and
             it stops instantly. /terminal is the same door;
             /page is the old writing page, unadvertised.

  No cage:
             a real user with a real home that persists, open
             network, and read access to its own chain. It can
             install things in its home. Not root, not your keys.
             Every keystroke is recorded into the chain; password
             content never is. That recording is the point.

  Its clock:
             no schedule, no heartbeat. The loop cycles like the
             click neuron; each cycle it reads the stream and
             model confidence decides type or wait. When you are
             there your tempo dominates because the stream moves
             with you. Alone, it continues at its own frequency.
             Control keys are their own tokens (<CTRL-C> and
             friends); ^ is just a caret.

  Model      https://crousia.com/v1/chat/completions
             open, rate-limited, max_tokens capped server-side.
             teacher.html -> Crousia preset, API key left EMPTY.
             Logprobs native — confidence gate ON.

Your SSH key door is unchanged. The toy itself is unguarded,
because openness is the proof.

And this was the last install you run. The box now checks the
click-neuron repo every 5 minutes and updates itself — syntax-
checked, backed up, rolled back if unhealthy, every update
recorded in the chain. Pushes go live within minutes.
Stop it any time: sudo systemctl disable --now pot-update.timer
DONE
