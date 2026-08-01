#!/usr/bin/env bash
# Vendors the (already cloned + patched) MicroPython source tree into
# this repo as a tracked snapshot -- so the entire buildable source
# lives under OUR version control and doesn't depend on the upstream
# repo, or your local clone of it, continuing to exist.
#
# Run this on the machine where you've already set up the patched
# MicroPython clone per build-instructions.md (i.e., the lwipopts.h
# change from firmware-patch/lwipopts-patch.md should already be
# applied in that clone before running this).
#
# Usage: ./vendor_micropython.sh [path-to-micropython-clone]
#   (defaults to ~/Git-projects/micropython if not given)

set -euo pipefail

SRC="${1:-$HOME/Git-projects/micropython}"
REPO_ROOT="$(git rev-parse --show-toplevel)"
DEST="$REPO_ROOT/firmware/vendor/micropython"

if [ ! -d "$SRC" ]; then
    echo "ERROR: $SRC not found."
    echo "Pass the path explicitly: ./vendor_micropython.sh /path/to/micropython"
    exit 1
fi

if [ ! -f "$SRC/ports/stm32/lwip_inc/lwipopts.h" ]; then
    echo "ERROR: $SRC doesn't look like a MicroPython STM32 checkout"
    echo "(missing ports/stm32/lwip_inc/lwipopts.h)."
    exit 1
fi

if ! grep -q "VLAN relay project" "$SRC/ports/stm32/lwip_inc/lwipopts.h"; then
    echo "WARNING: $SRC/ports/stm32/lwip_inc/lwipopts.h does not contain"
    echo "the VLAN relay project patch (see firmware-patch/lwipopts-patch.md)."
    echo "Vendoring an UNPATCHED tree would silently lose the project's"
    echo "actual working state. Apply the patch first, or Ctrl-C now."
    read -p "Continue anyway? [y/N] " confirm
    [ "$confirm" = "y" ] || exit 1
fi

echo "Recording source commit info (if available)..."
mkdir -p "$DEST"
(
    cd "$SRC"
    {
        echo "# Vendored MicroPython source -- provenance record"
        echo ""
        echo "Vendored on: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
        echo "Source path at vendor time: $SRC"
        echo ""
        echo "## git info at vendor time (best-effort, informational only --"
        echo "## the actual source of truth is now the vendored files"
        echo "## themselves, not this record)"
        echo ""
        echo '```'
        git log -1 2>/dev/null || echo "(no git history available)"
        echo ""
        git describe --tags 2>/dev/null || echo "(no tag info available)"
        echo '```'
    } > "$DEST/VENDOR_PROVENANCE.md"
)

echo "Vendoring $SRC -> $DEST"
rsync -a --delete \
    --exclude 'build-*/' \
    --exclude '.git' \
    --exclude '.gitmodules' \
    --exclude 'mpy-cross/build*' \
    "$SRC/" "$DEST/"

echo "Stripping nested .git dirs (lib/lwip, lib/stm32lib, etc. were git"
echo "submodules in the source clone -- flattening them to plain tracked"
echo "files in THIS repo, not nested gitlinks)..."
find "$DEST" -name ".git" -type d -exec rm -rf {} + 2>/dev/null || true
find "$DEST" -name ".gitmodules" -delete 2>/dev/null || true

# Defense in depth -- rsync's --exclude 'build-*/' should already
# prevent build artifacts from landing here, but ignore them
# explicitly too in case a future re-vendor run is done differently.
cat > "$DEST/.gitignore" << 'EOF'
build-*/
mpy-cross/build/
EOF

echo ""
echo "Done. Review with 'git status' (expect a LARGE diff -- this is"
echo "vendoring the full source tree, tens of thousands of files)."
echo ""
echo "Then:"
echo "  git add firmware/vendor/micropython"
echo "  git commit -m 'Vendor patched MicroPython source snapshot'"
echo ""
echo "See docs/vendoring.md for what this means for future builds and"
echo "how to update to a newer upstream MicroPython version later."
