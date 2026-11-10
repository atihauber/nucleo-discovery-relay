#!/bin/bash
# Compiles the relay's Python to .mpy with the fork's mpy-cross and deploys it
# to the board (boot.py, relay.mpy, reply_cache.mpy), then resets.
#
#   ./deploy.sh            deploy and reset
#   ./deploy.sh --no-reset deploy only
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
trap 'rm -rf "$OUT"' EXIT
for m in relay reply_cache; do "$MPY_CROSS" -o "$OUT/$m.mpy" "$m.py"; done
RESET=--reset
[ "${1:-}" = "--no-reset" ] && RESET=
# rm: first: the board prefers a .py over a .mpy of the same name.
"$PY" board_deploy.py $RESET rm:relay.py rm:reply_cache.py \
    boot_relay.py:boot.py "$OUT/relay.mpy:relay.mpy" "$OUT/reply_cache.mpy:reply_cache.mpy"
