#!/usr/bin/env python3
"""
Checks a relay site file (format: site.example.json) on the host, before
deploy.sh copies it to the board, and reads it for relay_log.py. Plain
CPython, no dependencies.

    ./site_check.py FILE              check it, print a one-line summary
    ./site_check.py FILE --mqtt-json  print the board's mqtt.json, with the
                                      password taken from $MQTT_PASSWORD

The board's own loader (relay.load_site) is deliberately forgiving: a broken
file there leaves the example settings in place so the relay keeps running.
This check is strict, so a broken file never gets that far.
"""

import ipaddress
import json
import os
import re
import sys

MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")


class SiteError(ValueError):
    pass


def _vlan_id(v, what):
    if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 4094:
        raise SiteError("%s: VLAN id must be an integer 1-4094, got %r" % (what, v))
    return v


def _ipv4(text, what):
    try:
        return str(ipaddress.IPv4Address(text))
    except (ipaddress.AddressValueError, ValueError, TypeError):
        raise SiteError("%s: not an IPv4 address: %r" % (what, text))


def load(path):
    """Returns the site dict, checked. Raises SiteError on anything wrong."""
    try:
        with open(path) as f:
            site = json.load(f)
    except OSError as e:
        raise SiteError("cannot read %s: %s" % (path, e.strerror))
    except json.JSONDecodeError as e:
        raise SiteError("%s is not valid JSON: %s" % (path, e))

    vlans = site.get("vlans")
    if not isinstance(vlans, list) or not vlans:
        raise SiteError("vlans: need a list of [vlan id, MAC] pairs")
    ids, macs = [], []
    for pair in vlans:
        if not isinstance(pair, list) or len(pair) != 2:
            raise SiteError("vlans: each entry is [vlan id, MAC], got %r" % (pair,))
        vid = _vlan_id(pair[0], "vlans")
        mac = pair[1]
        if not isinstance(mac, str) or not MAC_RE.match(mac):
            raise SiteError("vlans: MAC for VLAN %d must look like 02:00:00:00:00:A9, got %r" % (vid, mac))
        first = int(mac[:2], 16)
        if first & 1 or not first & 2:
            raise SiteError("vlans: MAC for VLAN %d must be a locally administered unicast address (first byte x2, x6, xA or xE)" % vid)
        ids.append(vid)
        macs.append(mac.lower())
    if len(set(ids)) != len(ids):
        raise SiteError("vlans: a VLAN id appears twice")
    if len(set(macs)) != len(macs):
        raise SiteError("vlans: a MAC appears twice (the switch rejects one MAC on two VLANs)")

    routes = site.get("routes")
    if not isinstance(routes, dict) or not routes:
        raise SiteError("routes: need an object {\"client vlan\": [server vlans]}")
    for src, targets in routes.items():
        try:
            s = _vlan_id(int(src), "routes")
        except ValueError:
            raise SiteError("routes: key must be a VLAN id, got %r" % src)
        if s not in ids:
            raise SiteError("routes: VLAN %d is not in vlans" % s)
        if not isinstance(targets, list) or not targets:
            raise SiteError("routes: VLAN %d needs a list of target VLANs" % s)
        for t in targets:
            if _vlan_id(t, "routes") not in ids:
                raise SiteError("routes: target VLAN %d is not in vlans" % t)

    for entry in site.get("ssdp_allow", []):
        if not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[1], int):
            raise SiteError("ssdp_allow: each entry is [\"host\", port], got %r" % (entry,))
        _ipv4(entry[0], "ssdp_allow")

    for v in site.get("log_vlans", []):
        if _vlan_id(v, "log_vlans") not in ids:
            raise SiteError("log_vlans: VLAN %d is not in vlans" % v)

    hostname = site.get("hostname", "mpy-relay-v%d")
    if not isinstance(hostname, str) or hostname.count("%d") != 1 or hostname.count("%") != 1:
        raise SiteError("hostname: must contain %%d exactly once (the VLAN id), got %r" % (hostname,))

    if "log_broadcast" in site:
        _ipv4(site["log_broadcast"], "log_broadcast")

    mqtt = site.get("mqtt")
    if mqtt is not None:
        if not isinstance(mqtt, dict):
            raise SiteError("mqtt: need an object")
        _ipv4(mqtt.get("host"), "mqtt.host")
        if not isinstance(mqtt.get("port", 1883), int):
            raise SiteError("mqtt.port: need an integer")
        if not mqtt.get("user"):
            raise SiteError("mqtt.user: missing")
    return site


def log_mac(site):
    """MAC of the first VLAN the log is served on, lower case (as ip neigh shows it)."""
    vlans = dict((v, m) for v, m in site["vlans"])
    for v in site.get("log_vlans", []):
        return vlans[v].lower()
    return None


def summary(site):
    return "VLANs %s, routes %s, %d allowed device(s), log on VLAN %s, MQTT %s" % (
        ", ".join(str(v) for v, _ in site["vlans"]),
        ", ".join("%s->%s" % (k, "+".join(str(t) for t in ts)) for k, ts in site["routes"].items()),
        len(site.get("ssdp_allow", [])),
        ", ".join(str(v) for v in site.get("log_vlans", [])) or "off",
        "%s:%d" % (site["mqtt"]["host"], site["mqtt"].get("port", 1883)) if site.get("mqtt") else "off")


def mqtt_json(site, password):
    m = site["mqtt"]
    return json.dumps({"host": m["host"], "port": m.get("port", 1883),
                       "user": m["user"], "password": password})


def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print(__doc__.strip())
        return 2
    try:
        site = load(argv[1])
    except SiteError as e:
        print("site: %s" % e, file=sys.stderr)
        return 1
    if "--mqtt-json" in argv[2:]:
        if not site.get("mqtt"):
            print("site: no mqtt section", file=sys.stderr)
            return 1
        print(mqtt_json(site, os.environ["MQTT_PASSWORD"]))
        return 0
    print("site: " + summary(site))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
