#!/bin/bash
# Compiles the relay's Python to .mpy with the fork's mpy-cross and deploys it
# to the board (boot.py, relay.mpy, reply_cache.mpy, heartbeat.mpy, ramlog.mpy) and, if the
# pass store has the relay's MQTT password, its broker settings (mqtt.json),
# then resets.
#
#   ./deploy.sh            deploy and reset
#   ./deploy.sh --no-reset deploy only
#   NO_MQTT=1 ./deploy.sh  leave the broker settings alone (heartbeat stays as it is)
#   MQTT_HOST=ip ./deploy.sh  broker other than the NAS (testing against a local one)
#
# Why .mpy: compiling the 30 KB relay.py on the board fragments the small heap
# (a 2 KB receive buffer could not be allocated although 51 KB were free), and
# writing 9 KB instead of 30 KB to the slow flash filesystem takes 11 s
# instead of 33 s. See build-instructions.md.
set -euo pipefail
cd "$(dirname "$0")"
MPY_CROSS=../firmware/micropython/mpy-cross/build/mpy-cross
PY="${PYTHON:-$HOME/.venvs/nucleo/bin/python}"
[ -x "$MPY_CROSS" ] || { echo "build mpy-cross first: make -C ../firmware/micropython/mpy-cross" >&2; exit 1; }
OUT="$(mktemp -d)"
trap 'shred -u "$OUT"/mqtt.json 2>/dev/null; rm -rf "$OUT"' EXIT
for m in relay reply_cache heartbeat ramlog; do "$MPY_CROSS" -o "$OUT/$m.mpy" "$m.py"; done
# The broker settings hold a password, so they come from the pass store at
# deploy time and never touch the repo. Plaintext on the board's flash is the
# accepted cost: the account can only write one status topic (see
# home-infra mqtt-broker.adoc). Without the entry the heartbeat stays off.
EXTRA=()
if [ "${NO_MQTT:-0}" != 1 ]; then
    if MQTT_PASSWORD="$(pass show mosquitto/relay-password 2>/dev/null | head -1)" && [ -n "$MQTT_PASSWORD" ]; then
        (umask 077; MQTT_PASSWORD="$MQTT_PASSWORD" MQTT_HOST="${MQTT_HOST:-192.0.2.30}" MQTT_PORT="${MQTT_PORT:-1883}" \
            python3 -c 'import json, os; print(json.dumps({"host": os.environ["MQTT_HOST"], "port": int(os.environ["MQTT_PORT"]), "user": "discovery-relay", "password": os.environ["MQTT_PASSWORD"]}))' \
            > "$OUT/mqtt.json")
        EXTRA+=("$OUT/mqtt.json:mqtt.json")
    else
        echo "deploy: no mosquitto/relay-password in the pass store - heartbeat stays off" >&2
    fi
    unset MQTT_PASSWORD
fi
RESET=--reset
[ "${1:-}" = "--no-reset" ] && RESET=
# rm: first: the board prefers a .py over a .mpy of the same name.
"$PY" board_deploy.py $RESET rm:relay.py rm:reply_cache.py rm:heartbeat.py rm:ramlog.py \
    boot_relay.py:boot.py "$OUT/relay.mpy:relay.mpy" "$OUT/reply_cache.mpy:reply_cache.mpy" \
    "$OUT/heartbeat.mpy:heartbeat.mpy" "$OUT/ramlog.mpy:ramlog.mpy" "${EXTRA[@]}"
