"""Address parsing, loss/jitter/MOS maths, and the per-hop trace loop."""

import unittest
from types import SimpleNamespace
from unittest import mock

import icmplib

from tracebeam import monitor


class ParseHost(unittest.TestCase):
    def test_accepts(self):
        for address, host in {
            "8.8.8.8": "8.8.8.8",
            " 8.8.8.8:53 ": "8.8.8.8",
            "2001:4860:4860::8888": "2001:4860:4860::8888",
            "[::1]:8080": "::1",
            "example.com:8443": "example.com",
            "https://example.com/path?q=1": "example.com",
        }.items():
            with self.subTest(address):
                self.assertEqual(monitor.parse_host(address), host)

    def test_rejects(self):
        for address in ("", "  ", "bad host!", "-rf", "a..b", "https://", "a;b", "<b>"):
            with self.subTest(address), self.assertRaises(monitor.TargetError):
                monitor.parse_host(address)


class Metrics(unittest.TestCase):
    def test_bucket_stats_counts_lost_probes(self):
        stats = monitor.bucket_stats([10.0, None, 20.0, 30.0])
        self.assertEqual((stats["sent"], stats["received"]), (4, 3))
        self.assertEqual(stats["loss_pct"], 25.0)
        self.assertEqual((stats["min_rtt"], stats["avg_rtt"], stats["max_rtt"]), (10, 20, 30))
        self.assertEqual(stats["jitter_ms"], 10.0)

    def test_bucket_stats_total_loss(self):
        stats = monitor.bucket_stats([None, None])
        self.assertEqual(stats["loss_pct"], 100.0)
        for key in ("min_rtt", "avg_rtt", "max_rtt", "jitter_ms", "mos"):
            self.assertIsNone(stats[key])

    def test_jitter(self):
        self.assertIsNone(monitor.jitter_of([]))
        self.assertEqual(monitor.jitter_of([5.0]), 0.0)
        self.assertEqual(monitor.jitter_of([10.0, 20.0, 15.0]), 7.5)

    def test_mos(self):
        self.assertIsNone(monitor.compute_mos(None, None, 100.0))
        self.assertEqual(monitor.compute_mos(20.0, 0.0, 0.0), 4.39)
        self.assertEqual(monitor.compute_mos(20.0, 0.0, 100.0), 1.0)
        clean = monitor.compute_mos(20.0, 0.0, 0.0)
        self.assertLess(monitor.compute_mos(20.0, 0.0, 5.0), clean)
        self.assertLess(monitor.compute_mos(20.0, 40.0, 0.0), clean)
        self.assertLess(monitor.compute_mos(300.0, 0.0, 0.0), clean)


def fake_socket(path):
    """An ICMP socket whose network is ``path``: one entry per hop, holding the
    reply source and, per probe, whether it is answered."""
    probes = {}

    class FakeSocket:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def send(self, request):
            request._time = 100.0

        def receive(self, request, timeout):
            n = probes[request.ttl] = probes.get(request.ttl, 0) + 1
            source, answers = path[request.ttl - 1] if request.ttl <= len(path) else (None, [])
            if not (answers and answers[n - 1]):
                raise icmplib.TimeoutExceeded(timeout)

            def raise_for_status():
                if source != request.destination:
                    raise icmplib.TimeExceeded(SimpleNamespace(code=0))

            return SimpleNamespace(time=100.010, source=source, raise_for_status=raise_for_status)

    return FakeSocket


class HopStats(unittest.TestCase):
    def trace(self, path):
        with mock.patch.object(icmplib, "ICMPv4Socket", fake_socket(path)), \
             mock.patch.object(monitor, "TRACEROUTE_PROBE_INTERVAL", 0), \
             mock.patch.object(monitor, "_rdns", lambda ip: ip):
            return monitor.run_hop_stats("192.0.2.9", cycles=5)

    def test_every_hop_gets_every_probe(self):
        hops = self.trace([
            ("192.0.2.1", [0, 1, 1, 0, 1]),     # first probe lost: still probed
            ("192.0.2.2", [0, 0, 0, 0, 0]),     # silent hop mid-path is kept
            ("192.0.2.9", [1, 1, 1, 1, 1]),
        ])
        self.assertEqual([(h["host"], h["sent"], h["loss_pct"]) for h in hops],
                         [("192.0.2.1", 5, 40.0), ("???", 5, 100.0), ("192.0.2.9", 5, 0.0)])
        self.assertAlmostEqual(hops[0]["avg_ms"], 10.0, places=1)

    def test_trailing_silent_hops_are_dropped(self):
        hops = self.trace([("192.0.2.1", [1] * 5)])
        self.assertEqual([h["host"] for h in hops], ["192.0.2.1"])
