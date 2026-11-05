# USER_C_MODULES fragment for the VLAN relay hooks.
#
# This is the officially-supported way to add board-agnostic C source
# files to a MicroPython build without editing the port's own Makefile
# (ports/stm32/Makefile) -- keeps this patch isolated and easy to
# re-apply across MicroPython version bumps.
#
# IMPORTANT: vlan_relay.c must go in SRC_USERMOD_C, not
# SRC_USERMOD_LIB_C -- the former is scanned by the build for
# MP_QSTR_/MP_REGISTER_MODULE usage (which this file now has, since it
# defines the Python-callable vlanrelay.set_next_vlan() binding). Using
# SRC_USERMOD_LIB_C here would compile fine but the module would
# silently fail to register with Python -- easy mistake to make, worth
# flagging explicitly.

VLAN_RELAY_MOD_DIR := $(USERMOD_DIR)

SRC_USERMOD_C += $(VLAN_RELAY_MOD_DIR)/vlan_relay.c
CFLAGS_USERMOD += -I$(VLAN_RELAY_MOD_DIR)
