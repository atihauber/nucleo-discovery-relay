# Runs ON THE BOARD (via board_run.py). Puts the relay into test mode: queries
# from the Trusted network (VLAN 9), such as the ones pc_checks.py sends, are
# relayed back onto the Trusted network, so the whole path (receive, relay,
# reply socket, duplicate dropping, forwarding) can be exercised from one PC
# without a Kids_Media device. TEST ONLY: never leave this running; reset the
# board afterwards for the normal boot.
import gc
import relay

gc.collect()
print("TEST MODE: Trusted->Trusted loopback routes (reset the board to leave it)")
relay.run(routes={237: [9], 9: [9]})
