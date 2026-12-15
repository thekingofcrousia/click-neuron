#!/usr/bin/env bash
# Proof-of-trust stage 2: web terminal + local Liquid model.
#
#   /terminal  ttyd (127.0.0.1:7681) behind pot-web Basic auth,
#              session runs through the pot-shell recorder
#   /v1/       llama-server (127.0.0.1:8080) behind pot-web Bearer auth,
#              LFM2.5-1.2B-Instruct Q4_K_M, native logprobs
#
# Idempotent: safe to re-run. The password is prompted here, stored
# only as a PBKDF2 hash, and never leaves this machine.
set -euo pipefail

RAW_BASE="${POT_RAW_BASE:-https://raw.githubusercontent.com/thekingofcrousia/click-neuron/main/proof-of-trust}"
TTYD_URL="https://github.com/tsl0922/ttyd/releases/download/1.7.7/ttyd.aarch64"
MODEL_NAME="LFM2.5-1.2B-Instruct-Q4_K_M.gguf"
MODEL_URL="https://huggingface.co/LiquidAI/LFM2.5-1.2B-Instruct-GGUF/resolve/main/${MODEL_NAME}"
MODEL_SHA256="b1b3de114215d9507409a662a501a631095a479a419584e8a2ded6304b19b4f5"
LLAMA_TAG="${LLAMA_TAG:-b12900}"
OPT=/opt/proof-of-trust
AUTH_FILE=/etc/proof-of-trust/web-auth.json

die() { echo "ERROR: $*" >&2; exit 1; }
say() { echo "==> $*"; }

[ "$(uname -m)" = "aarch64" ] || die "expected aarch64, got $(uname -m)"
[ "$(id -un)" = "jeremiah" ] || die "run this as jeremiah (not root); it uses sudo where needed"
sudo -v || die "sudo failed"

# ---- password (prompted, hashed, never stored in plain text) ----
if [ ! -f "$AUTH_FILE" ] || [ "${1:-}" = "--reset-password" ]; then
  echo "Choose the web password. It guards BOTH the terminal (which has"
  echo "passwordless sudo behind it) and the model endpoint. Make it long."
  read -rsp "Web password: " PW1; echo
  read -rsp "Again:        " PW2; echo
  [ "$PW1" = "$PW2" ] || die "passwords do not match"
  [ "${#PW1}" -ge 12 ] || die "use at least 12 characters"
  sudo install -d -m 750 -o root -g jeremiah /etc/proof-of-trust
  PW="$PW1" python3 - <<'PY' | sudo tee "$AUTH_FILE" >/dev/null
import hashlib, json, os
salt = os.urandom(16)
iterations = 600_000
digest = hashlib.pbkdf2_hmac("sha256", os.environ["PW"].encode(),
                             salt, iterations)
print(json.dumps({"salt_hex": salt.hex(), "iterations": iterations,
                  "hash_hex": digest.hex()}))
PY
  sudo chown root:jeremiah "$AUTH_FILE"
  sudo chmod 640 "$AUTH_FILE"
  unset PW1 PW2
  say "password hash written to $AUTH_FILE"
else
  say "keeping existing password (re-run with --reset-password to change)"
fi

# ---- packages ----
say "installing build tools (apt)"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  curl ca-certificates git cmake build-essential libssl-dev >/dev/null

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

# ---- updated pot-web (proxy + auth), with rollback backup ----
say "installing updated pot-web.py"
curl -fsSL "$RAW_BASE/pot-web.py" -o /tmp/pot-web.py.new
python3 -m py_compile /tmp/pot-web.py.new || die "downloaded pot-web.py does not compile"
if ! cmp -s /tmp/pot-web.py.new "$OPT/pot-web.py"; then
  sudo cp "$OPT/pot-web.py" "$OPT/pot-web.py.bak-$(date +%Y%m%d%H%M%S)"
  sudo install -m 644 -o root -g root /tmp/pot-web.py.new "$OPT/pot-web.py"
fi

# ---- systemd units ----
say "writing systemd units"
sudo tee /etc/systemd/system/pot-terminal.service >/dev/null <<EOF
[Unit]
Description=Proof-of-trust web terminal (ttyd, localhost only)
After=network.target

[Service]
User=jeremiah
ExecStart=/usr/local/bin/ttyd --interface 127.0.0.1 --port 7681 --writable --max-clients 2 /usr/bin/python3 $OPT/pot-shell.py
Restart=on-failure
RestartSec=3
MemoryMax=512M
CPUQuota=50%

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/pot-llama.service >/dev/null <<EOF
[Unit]
Description=Proof-of-trust local model (llama-server, localhost only)
After=network.target

[Service]
User=jeremiah
ExecStart=$OPT/llama.cpp/build/bin/llama-server -m $OPT/models/$MODEL_NAME --alias LFM2.5-1.2B-Instruct-Q4_K_M --host 127.0.0.1 --port 8080 -c 8192 -t 2 --parallel 1
Restart=on-failure
RestartSec=5
MemoryMax=4G
CPUQuota=150%
Nice=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now pot-terminal.service pot-llama.service
sudo systemctl restart pot-web.service

# ---- verify, loudly ----
say "verifying"
for i in $(seq 1 30); do
  curl -fsS http://127.0.0.1:8080/health >/dev/null 2>&1 && break
  [ "$i" = 30 ] && die "llama-server did not come up; check: journalctl -u pot-llama -n 50"
  sleep 2
done
curl -fsS http://127.0.0.1:7681/ >/dev/null \
  || die "ttyd not answering on 127.0.0.1:7681; check: journalctl -u pot-terminal -n 50"
curl -fsS http://127.0.0.1/chain-head >/dev/null \
  || die "pot-web not answering; check: journalctl -u pot-web -n 50"
code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1/terminal)
[ "$code" = 401 ] || die "expected 401 without password on /terminal, got $code"
code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1/v1/models)
[ "$code" = 401 ] || die "expected 401 without key on /v1/models, got $code"

cat <<'DONE'

All up. From any device:

  Terminal   https://crousia.com/terminal
             user: jeremiah   password: the one you just set
             (session runs through the recorder, same as SSH)

  Model      https://crousia.com/v1/chat/completions
             teacher.html -> Custom preset:
               Endpoint: https://crousia.com/v1/chat/completions
               Model:    LFM2.5-1.2B-Instruct-Q4_K_M
               API key:  the same web password
             Logprobs are native here — the confidence gate will be ON.

Footprint: model 731 MB on disk, ~1.5-2 GB RAM, capped at 4 GB /
1.5 cores so the recorder keeps its share. Expect single-digit to
low-teens tokens/sec on this CPU — faster than your typing tempo,
which is what the drip needs.

Change the password later: re-run this script with --reset-password.
DONE
