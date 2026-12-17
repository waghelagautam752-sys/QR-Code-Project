#!/usr/bin/env bash
# Exercise only the synthetic GTK app on a separate X server and session bus.
set -euo pipefail

if [[ ${1:-} != --private-bus ]]; then
    exec dbus-run-session -- bash "$0" --private-bus
fi
cd "$(dirname "$0")/../.."
: "${FREEFALL:?Set FREEFALL to an absolute path to the Linux Freefall AppImage or its AppRun}"
: "${FREEFALL_PYTHON:?Set FREEFALL_PYTHON to a Python with Freefall installed}"
: "${GTK_PYTHON:=/usr/bin/python3}"
: "${ATSPI_LAUNCHER:=/usr/libexec/at-spi-bus-launcher}"
target="$PWD/rust/otp-core/target"
fixture="$target/debug/envision-otp-core"
cargo build --quiet --locked --manifest-path rust/otp-core/Cargo.toml --target-dir "$target"
scratch=$(mktemp -d)
pids=()
cleanup() {
    local status=$?
    trap - EXIT
    for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null || true; done
    for pid in "${pids[@]}"; do wait "$pid" 2>/dev/null || true; done
    if ((status == 0)); then rm -rf -- "$scratch"; else echo "Rehearsal logs: $scratch" >&2; fi
    exit "$status"
}
trap cleanup EXIT
wait_file() {
    for _ in {1..100}; do
        if [[ -s $1 ]]; then return 0; fi
        sleep 0.05
    done
    echo "Did not start: $1" >&2
    return 1
}

Xvfb -displayfd 3 -screen 0 1024x768x24 -nolisten tcp 3>"$scratch/display" >"$scratch/xvfb.log" 2>&1 &
pids+=("$!")
wait_file "$scratch/display"
read -r display <"$scratch/display"
[[ $display =~ ^[0-9]+$ ]]
unset WAYLAND_DISPLAY
export DISPLAY=":$display" XDG_SESSION_TYPE=x11 NO_AT_BRIDGE=0 GTK_A11Y=atspi
"$ATSPI_LAUNCHER" --launch-immediately >"$scratch/atspi.log" 2>&1 &
pids+=("$!")
xfwm4 --compositor=off >"$scratch/wm.log" 2>&1 &
pids+=("$!")

"$GTK_PYTHON" tools/otp-rehearsal/mock_whatsapp.py "$scratch/result.json" "$fixture" >"$scratch/mock.log" 2>&1 &
mock_pid=$!
pids+=("$mock_pid")
wait_file "$scratch/result.json"
code=$("$fixture" derive 00000000000000000000000000000006)
[[ $code =~ ^[0-9]{6}$ ]]
export FREEFALL_FAKE_SCRIPT_FILE="$scratch/plan.txt"
export FREEFALL_FAKE_CHUNK_MS=50
printf '%s\n' 'press #1' 'type #2 "+12025550123"' 'press #3' "type #4 \"$code\"" \
    'press #5' 'done "Rehearsal complete"' >"$FREEFALL_FAKE_SCRIPT_FILE"
mkdir -p "$scratch/home" "$scratch/brain"
# Strip inherited service keys; only the local scripted planner is available.
env -i PATH="$PATH" HOME="$scratch/home" FREEFALL_FAKE_SCRIPT_FILE="$FREEFALL_FAKE_SCRIPT_FILE" \
    FREEFALL_FAKE_CHUNK_MS="$FREEFALL_FAKE_CHUNK_MS" "$FREEFALL_PYTHON" \
    tools/otp-rehearsal/brain.py "$scratch/brain" >"$scratch/port" 2>"$scratch/brain.log" &
pids+=("$!")
wait_file "$scratch/port"
read -r port <"$scratch/port"
[[ $port =~ ^[0-9]+$ ]]
HOME="$scratch/home" "$FREEFALL" client --brain "ws://127.0.0.1:$port/v1/session" \
    --private "pid:$mock_pid" --mode background --yes --seconds 20 \
    --text 'Rehearse the local contact and OTP flow' | tee "$scratch/client.log"
"$GTK_PYTHON" - "$scratch/result.json" <<'PY'
import json
from pathlib import Path
import sys

state = json.loads(Path(sys.argv[1]).read_text())
expected = {"chat_open": True, "contact_saved": True, "simulated_deliveries": 1}
if state != expected:
    raise SystemExit(f"Rehearsal failed: {state!r}")
print("PASS: Freefall opened a mock chat, saved the fixture contact, and simulated one OTP delivery.")
PY
