#!/usr/bin/env python3
"""
Host-side tests (CPython) for the site settings: relay.load_site() on the
board side, site_check.py (deploy.sh's check and mqtt.json), and relay_log.py
reading the MAC and broadcast address from the same file.

Run:  python3 prototype-micropython/tests/test_site.py
"""

import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import test_relay as T  # noqa: E402,F401  (sets up the simulated modules)
import relay  # noqa: E402
import site_check  # noqa: E402

ROOT = os.path.dirname(HERE)
EXAMPLE = os.path.join(ROOT, "site.example.json")
SITE_NAMES = ("VLANS", "HOSTNAME", "ROUTES", "SSDP_ALLOW", "LOG_VLANS")


def example():
    with open(EXAMPLE) as f:
        return json.load(f)


def write(site):
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(site, f) if not isinstance(site, str) else f.write(site)
    return path


class keep_site:
    """Restores relay's site globals afterwards, so tests don't leak into each other."""
    def __enter__(self):
        self.saved = {n: getattr(relay, n) for n in SITE_NAMES}

    def __exit__(self, *exc):
        for n, v in self.saved.items():
            setattr(relay, n, v)


def test_example_matches_the_built_in_defaults():
    with keep_site():
        before = {n: getattr(relay, n) for n in SITE_NAMES}
        note = relay.load_site(EXAMPLE)
        assert "loaded" in note, note
        after = {n: getattr(relay, n) for n in SITE_NAMES}
    assert before == after, "site.example.json and relay.py's examples have drifted: %r vs %r" % (before, after)
    print("ok  site: site.example.json says the same as relay.py's built-in examples")


def test_load_site_replaces_the_examples():
    site = example()
    site["vlans"] = [[20, "02:00:00:00:00:14"], [30, "06:00:00:00:00:1E"]]
    site["routes"] = {"30": [20]}
    site["ssdp_allow"] = [["198.18.0.5", 8200], ["198.18.0.6", 50001]]
    site["log_vlans"] = [20]
    site["hostname"] = "relay-%d"
    path = write(site)
    try:
        with keep_site():
            note = relay.load_site(path)
            assert "VLANs 20, 30" in note and "2 allowed" in note, note
            assert relay.VLANS == ((20, b"\x02\x00\x00\x00\x00\x14"), (30, b"\x06\x00\x00\x00\x00\x1e"))
            assert relay.ROUTES == {30: [20]}
            assert relay.SSDP_ALLOW == ((b"198.18.0.5", b"8200"), (b"198.18.0.6", b"50001"))
            assert relay.LOG_VLANS == (20,)
            assert relay.HOSTNAME % 20 == "relay-20"
            r = relay.Relay()
            assert sorted(r.vlans) == [20, 30] and r.server_vlans == [20] and r.client_vlans == [30]
    finally:
        os.unlink(path)
    print("ok  site: load_site() puts the file's VLANs, routes, allow-list and log VLANs in place")


def test_missing_or_broken_file_keeps_the_examples_and_says_so():
    with keep_site():
        before = relay.VLANS
        note = relay.load_site("/nonexistent/site.json")
        assert "EXAMPLE" in note and relay.VLANS == before, note
        for bad in ('{"vlans": [[9, "zz:00"]], "routes": {}}', "not json", '{"routes": {"237": [9]}}',
                    json.dumps(dict(example(), hostname="no-placeholder"))):
            path = write(bad)
            try:
                note = relay.load_site(path)
            finally:
                os.unlink(path)
            assert "unusable" in note and "EXAMPLE" in note and relay.VLANS == before, (bad, note)
    print("ok  site: a missing or broken site.json leaves the examples in place, and the log says so")


def test_site_check_accepts_the_example_and_rejects_mistakes():
    site_check.load(EXAMPLE)
    cases = [
        ("vlans", [[9, "01:00:00:00:00:A9"]], "locally administered"),   # multicast bit
        ("vlans", [[9, "00:11:22:33:44:55"]], "locally administered"),   # globally assigned
        ("vlans", [[9, "02:00:00:00:00:A9"], [237, "02:00:00:00:00:A9"]], "MAC appears twice"),
        ("vlans", [[5000, "02:00:00:00:00:A9"]], "1-4094"),
        ("routes", {"237": [10]}, "not in vlans"),
        ("ssdp_allow", [["nas.example", 50001]], "IPv4"),
        ("log_vlans", [10], "not in vlans"),
        ("hostname", "relay", "%d"),
        ("mqtt", {"host": "192.0.2.30", "port": 1883}, "mqtt.user"),
    ]
    for key, value, expect in cases:
        site = dict(example(), **{key: value})
        path = write(site)
        try:
            site_check.load(path)
            raise AssertionError("accepted a bad %s: %r" % (key, value))
        except site_check.SiteError as e:
            assert expect in str(e), (key, str(e))
        finally:
            os.unlink(path)
    print("ok  site_check: accepts the example, rejects %d kinds of mistake with a clear message" % len(cases))


def test_mqtt_json_takes_the_password_from_the_environment():
    out = subprocess.run([sys.executable, os.path.join(ROOT, "site_check.py"), EXAMPLE, "--mqtt-json"],
                         env=dict(os.environ, MQTT_PASSWORD="not-a-real-one"), capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got == {"host": "192.0.2.30", "port": 1883, "user": "discovery-relay", "password": "not-a-real-one"}, got
    print("ok  site_check: mqtt.json gets broker and user from the site file, password from the environment")


def test_deploy_refuses_without_a_site_file():
    env = {k: v for k, v in os.environ.items() if k != "RELAY_SITE"}
    out = subprocess.run(["bash", os.path.join(ROOT, "deploy.sh")], env=env, capture_output=True, text=True)
    assert out.returncode == 2 and "no site file" in out.stderr, (out.returncode, out.stderr)
    print("ok  deploy.sh: refuses to deploy without a site file")


def test_relay_log_finds_the_relay_by_the_site_files_mac():
    import relay_log
    site = dict(example(), vlans=[[9, "02:00:00:00:00:A9"], [237, "02:00:00:00:00:AD"], [20, "02:00:00:00:00:B7"]],
                log_vlans=[20], log_broadcast="198.18.0.255")
    path = write(site)
    seen = {}
    real_find, real_argv = relay_log.find, sys.argv
    try:
        def fake_find(sock, broadcast, mac=relay_log.MAC):
            seen.update(broadcast=broadcast, mac=mac)
            return None
        relay_log.find = fake_find
        sys.argv = ["relay_log.py", "--site", path, "--state"]
        try:
            relay_log.main()
        except SystemExit as e:
            assert "02:00:00:00:00:b7" in str(e), e
    finally:
        relay_log.find, sys.argv = real_find, real_argv
        os.unlink(path)
    assert seen == {"broadcast": "198.18.0.255", "mac": "02:00:00:00:00:b7"}, seen
    print("ok  relay_log: --site gives the log VLAN's MAC and broadcast address")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print("ALL %d SITE TESTS PASS" % len(tests))
