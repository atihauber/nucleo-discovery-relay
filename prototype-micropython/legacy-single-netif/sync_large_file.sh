#!/usr/bin/env bash
# Reliable file sync for mpremote when plain `cp` stalls on larger
# files (observed reproducibly on this board/setup for files roughly
# >10KB). Splits into small chunks, copies each with plain `cp`
# (confirmed reliable for small files), reassembles on-device via pure
# flash I/O (no serial transfer needed for that part), then cleans up.
#
# Usage: ./sync_large_file.sh <local_file> [chunk_size_bytes]
#
# Requires: mpremote connected and reachable at /dev/ttyACM0 (edit
# PORT below if different), board not currently running a blocking
# script (interrupt/reset first if needed).

set -euo pipefail

PORT=/dev/ttyACM0
LOCAL_FILE="$1"
CHUNK_SIZE="${2:-3000}"
BASENAME=$(basename "$LOCAL_FILE")
PART_PREFIX="/tmp/${BASENAME}_part_"

echo "Splitting $LOCAL_FILE into ${CHUNK_SIZE}-byte chunks..."
rm -f "${PART_PREFIX}"*
split -b "$CHUNK_SIZE" "$LOCAL_FILE" "$PART_PREFIX"

PARTS=("${PART_PREFIX}"*)
echo "Copying ${#PARTS[@]} part(s) to board..."
for part in "${PARTS[@]}"; do
    part_name=$(basename "$part")
    echo "  cp $part_name"
    mpremote connect "$PORT" cp "$part" ":$part_name"
done

echo "Reassembling on-device..."
PART_NAMES_PY=$(printf '"%s", ' $(for p in "${PARTS[@]}"; do basename "$p"; done))
mpremote connect "$PORT" exec "
with open('/flash/${BASENAME}', 'wb') as out:
    for name in [${PART_NAMES_PY}]:
        with open('/flash/' + name, 'rb') as f:
            out.write(f.read())
print('reassembled ${BASENAME}')
"

echo "Verifying size..."
LOCAL_SIZE=$(wc -c < "$LOCAL_FILE")
mpremote connect "$PORT" exec "
import os
st = os.stat('/flash/${BASENAME}')
print('remote size:', st[6])
assert st[6] == ${LOCAL_SIZE}, 'SIZE MISMATCH -- transfer incomplete or corrupt'
print('OK: sizes match (${LOCAL_SIZE} bytes)')
"

echo "Cleaning up part files on device..."
mpremote connect "$PORT" exec "
import os
for f in os.listdir('/flash'):
    if '_part_' in f:
        os.remove('/flash/' + f)
"

rm -f "${PART_PREFIX}"*
echo "Done: $BASENAME synced and verified."
