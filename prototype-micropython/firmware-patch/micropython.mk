# USER_C_MODULES fragment for the VLAN relay hooks.
#
# This is the officially-supported way to add board-agnostic C source
# files to a MicroPython build without editing the port's own Makefile
# (ports/stm32/Makefile) -- keeps this patch isolated and easy to
# re-apply across MicroPython version bumps.

VLAN_RELAY_MOD_DIR := $(USERMOD_DIR)

SRC_USERMOD_LIB_C += $(VLAN_RELAY_MOD_DIR)/vlan_relay.c
CFLAGS_USERMOD += -I$(VLAN_RELAY_MOD_DIR)
