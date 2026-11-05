# Phase 1 — vlanrelay Python Module Validation (MILESTONE)

> **Historical (paths moved 2026-10-15).** The user C module is now `firmware/user-modules/vlan_relay/` (in this repo, no `mp-user-modules` copy or symlink), and the single-netif relay Python (`combined_relay.py`, `arp_keepalive.py`, `sync_large_file.sh`, ...) is in `prototype-micropython/legacy-single-netif/`. See `prototype-micropython/build-instructions.md` for the current build and deploy steps.

**Date:** 2026-07-15

## Result

The Python-C bridge described in `docs/python-c-bridge-design.md` is
fully working:

```python
>>> import vlanrelay
>>> vlanrelay.set_next_vlan(9)
>>> vlanrelay.set_next_vlan(237)
>>> vlanrelay.set_next_vlan(50)
Traceback (most recent call last):
  File "<stdin>", line 1, in <module>
ValueError: vlan_id must be a whitelisted VLAN (see vlan_relay.c)
```

Confirms: the module imports, `mp_obj_get_int` argument marshaling
works, the whitelist validation logic works, and the mailbox variable
write path is reachable from Python. Binary size changed between
builds (517744→517944 bytes) confirming genuinely new code was linked,
not a stale cached artifact.

## The debugging saga (worth documenting -- not wasted time)

Getting here took several rebuild cycles, all caused by **stale copies
of source files in the separate `~/Git-projects/mp-user-modules/`
build directory** not being kept in sync with the actual edited files
in this repo's `firmware-patch/` directory. In order:

1. First rebuild after adding the vlanrelay module: compiled and
   linked with **zero errors**, but `import vlanrelay` failed with
   `ImportError: no module named 'vlanrelay'` at runtime.
2. Traced this to `SRC_USERMOD_C` being empty during the qstr-scanning
   pass, despite the file clearly being compiled (visible `CC` line in
   the build log). Investigated `py.mk`'s `SRC_USERMOD_PATHFIX_C`
   patsubst logic, added temporary `$(info ...)` debug lines to
   `py.mk` itself to see actual variable values -- **the debug lines
   themselves initially reported empty**, which turned out to be
   because...
3. ...the `micropython.mk` copy in `mp-user-modules/vlan_relay/` was
   still the *old* version using `SRC_USERMOD_LIB_C` (the variable
   that skips qstr scanning), not the corrected `SRC_USERMOD_C` -- an
   earlier fix had been made to the repo copy but never actually
   propagated to the separate build-tooling directory.
4. After fixing that, the qstr search *still* came up empty for the
   new Python-facing symbols (`vlanrelay`, `set_next_vlan`) -- turned
   out `vlan_relay.c` itself in `mp-user-modules/` was *also* still
   the old version (just the two lwIP hooks, no mailbox/module code),
   for the same reason: never re-copied after being rewritten.

## Lesson for future firmware iterations

**`~/Git-projects/mp-user-modules/` is a build-time copy, not a live
symlink or the source of truth.** Every time any file under
`firmware-patch/` changes, it must be explicitly re-copied into
`mp-user-modules/vlan_relay/` before rebuilding, or the build will
silently use stale content -- and worse, it may partially succeed
(compile fine, fail only at a later stage like qstr scanning or
runtime import), which is a much more confusing failure mode than a
clean build error would be.

**Recommended going forward:** before every rebuild, explicitly
re-sync all three patch files as a matter of habit:
```bash
cp ~/Git-projects/nucleo-discovery-relay/prototype-micropython/firmware-patch/{vlan_relay.c,vlan_relay.h,micropython.mk} \
   ~/Git-projects/mp-user-modules/vlan_relay/
```
Consider replacing the manual copy with a symlink instead, to
eliminate this entire class of bug permanently:
```bash
rm -rf ~/Git-projects/mp-user-modules/vlan_relay
ln -s ~/Git-projects/nucleo-discovery-relay/prototype-micropython/firmware-patch \
      ~/Git-projects/mp-user-modules/vlan_relay
```
