#!/bin/bash
# Compiles the relay's Python to .mpy with the fork's mpy-cross and deploys it
# to the board (boot.py, relay.mpy, reply_cache.mpy, heartbeat.mpy, ramlog.mpy),
# with the site settings (site.json) and, if the pass store has the broker
# password named in them, the broker settings (mqtt.json), then resets.
#
#   ./deploy.sh --site FILE            deploy and reset
#   ./deploy.sh --site FILE --no-reset deploy only
#   RELAY_SITE=FILE ./deploy.sh        the same, site file from the environment
#   NO_MQTT=1 ./deploy.sh --site FILE  leave the broker settings on the board alone
#
# The site file describes one network: VLANs and MACs, routes, which devices
# may be seen, the broker (format: site.example.json). It lives outside the
# repo. There is no default on purpose: the examples in the code would make
# the board run, but on addresses that don't exist.
#
# Why .mpy: compiling the 30 KB relay.py on the board fragments the small heap
# (a 2 KB receive buffer could not be allocated although 51 KB were free), and
# writing 9 KB instead of 30 KB to the slow flash filesystem takes 11 s
# instead of 33 s. See build-instructions.md.
set -euo pipefail
SITE="${RELAY_SITE:-}"
RESET=--reset
while [ $# -gt 0 ]; do
    case "$1" in
        --site) SITE="${2:?--site needs a file}"; shift 2 ;;
        --no-reset) RESET=; shift ;;
        *) echo "usage: $0 --site FILE [--no-reset]" >&2; exit 2 ;;
    esac
done
[ -n "$SITE" ] || { echo "deploy: no site file - use --site FILE or RELAY_SITE (format: site.example.json)" >&2; exit 2; }
SITE="$(realpath "$SITE")"
cd "$(dirname "$0")"
python3 site_check.py "$SITE"
MPY_CROSS=../firmware/micropython/mpy-cross/build/mpy-cross
PY="${PYTHON:-$HOME/.venvs/nucleo/bin/python}"
[ -x "$MPY_CROSS" ] || { echo "build mpy-cross first: make -C ../firmware/micropython/mpy-cross" >&2; exit 1; }
OUT="$(mktemp -d)"
trap 'shred -u "$OUT"/mqtt.json 2>/dev/null; rm -rf "$OUT"' EXIT
for m in relay reply_cache heartbeat ramlog; do "$MPY_CROSS" -o "$OUT/$m.mpy" "$m.py"; done
# The broker password comes from the pass store at deploy time and never
# touches the repo or the site file (which names only the pass entry).
# Plaintext on the board's flash is the accepted cost: the account can only
# write one status topic. Without the entry the heartbeat stays off.
EXTRA=("$SITE:site.json")
if [ "${NO_MQTT:-0}" != 1 ]; then
    ENTRY="$(python3 -c 'import json, sys; m = json.load(open(sys.argv[1])).get("mqtt") or {}; print(m.get("password_pass_entry", ""))' "$SITE")"
    if [ -z "$ENTRY" ]; then
        echo "deploy: the site file has no mqtt section or pass entry - heartbeat stays as it is on the board" >&2
    elif MQTT_PASSWORD="$(pass show "$ENTRY" 2>/dev/null | head -1)" && [ -n "$MQTT_PASSWORD" ]; then
        (umask 077; MQTT_PASSWORD="$MQTT_PASSWORD" python3 site_check.py "$SITE" --mqtt-json > "$OUT/mqtt.json")
        EXTRA+=("$OUT/mqtt.json:mqtt.json")
    else
        echo "deploy: no $ENTRY in the pass store - heartbeat stays as it is on the board" >&2
    fi
    unset MQTT_PASSWORD
fi
# rm: first: the board prefers a .py over a .mpy of the same name.
"$PY" board_deploy.py $RESET rm:relay.py rm:reply_cache.py rm:heartbeat.py rm:ramlog.py \
    boot_relay.py:boot.py "$OUT/relay.mpy:relay.mpy" "$OUT/reply_cache.mpy:reply_cache.mpy" \
    "$OUT/heartbeat.mpy:heartbeat.mpy" "$OUT/ramlog.mpy:ramlog.mpy" "${EXTRA[@]}"
