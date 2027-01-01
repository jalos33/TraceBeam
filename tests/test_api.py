"""The HTTP API over a real socket, including the Host header check."""

import socket
import time
from datetime import datetime, timedelta
from unittest import mock

from tests.support import DBTestCase, Server
from tracebeam import main, monitor
from tracebeam.models import PingSample

TARGETS = "/api/monitor/targets"


class ApiTestCase(DBTestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = Server().start()
        cls.addClassCleanup(cls.server.stop)

    def call(self, method, path, body=None, host=None, expect=200):
        status, data = self.server.request(method, path, body, host)
        self.assertEqual(status, expect, data)
        return data

    def add(self, address, **fields):
        return self.call("POST", TARGETS, {"address": address, **fields})["target"]["id"]


class Targets(ApiTestCase):
    def test_lifecycle(self):
        tid = self.add("https://example.com/x", name="web")
        target = self.call("GET", TARGETS)["targets"][0]
        self.assertEqual((target["id"], target["name"], target["host"]), (tid, "web", "example.com"))
        self.call("PATCH", f"{TARGETS}/{tid}", {"enabled": False, "name": "new"})
        target = self.call("GET", TARGETS)["targets"][0]
        self.assertEqual((target["name"], target["enabled"]), ("new", False))
        self.call("DELETE", f"{TARGETS}/{tid}")
        self.assertEqual(self.call("GET", TARGETS)["total"], 0)
        self.call("DELETE", f"{TARGETS}/{tid}", expect=404)

    def test_rejects_bad_input(self):
        self.call("POST", TARGETS, {"address": "bad host!"}, expect=400)
        self.call("POST", TARGETS, {"address": "a.com", "protocol": "x"}, expect=400)
        self.call("POST", f"{TARGETS}/bulk", {"text": "# only a comment"}, expect=400)

    def test_bulk_add_and_delete(self):
        self.add("10.0.0.1")
        result = self.call("POST", f"{TARGETS}/bulk",
                           {"text": "10.0.0.1\n10.0.0.2, two\n\n# note\nbad host!\n10.0.0.3"})
        self.assertEqual((result["added"], result["skipped_duplicates"], result["invalid"]), (2, 1, 1))
        ids = self.call("GET", f"{TARGETS}/ids")["ids"]
        self.call("POST", f"{TARGETS}/bulk-action", {"action": "delete", "ids": ids})
        self.assertEqual(self.call("GET", TARGETS)["total"], 0)

    def test_deleted_id_is_not_reused(self):
        old = self.add("10.0.0.1")
        self.call("DELETE", f"{TARGETS}/{old}")
        self.assertGreater(self.add("10.0.0.2"), old)
        ids = self.call("GET", f"{TARGETS}/ids")["ids"]
        self.call("POST", f"{TARGETS}/bulk-action", {"action": "delete", "ids": ids})
        self.call("POST", f"{TARGETS}/bulk", {"text": "10.0.0.3"})
        self.assertGreater(self.call("GET", f"{TARGETS}/ids")["ids"][0], max(ids))


class Readings(ApiTestCase):
    def test_summary_series_and_export_agree(self):
        good, lossy, empty = (self.add(f"10.0.0.{i}") for i in (1, 2, 3))
        now = datetime.utcnow()
        for age, rtt in ((40, 10.0), (30, 20.0), (20, 30.0), (10, 20.0)):
            ts = now - timedelta(seconds=age)
            self.db.add(PingSample(target_id=good, timestamp=ts, rtt_ms=rtt, lost=False))
            lost = age == 30
            self.db.add(PingSample(target_id=lossy, timestamp=ts,
                                   rtt_ms=None if lost else rtt, lost=lost))
        self.db.commit()

        summary = self.call("GET", "/api/monitor/summary?window=5m&sort=loss&order=asc")
        rows = {t["id"]: t for t in summary["targets"]}
        self.assertEqual({i: rows[i]["status"] for i in rows},
                         {good: "good", lossy: "warn", empty: "nodata"})
        self.assertEqual((rows[good]["avg"], rows[good]["loss_pct"]), (20.0, 0.0))
        self.assertEqual((rows[lossy]["err"], rows[lossy]["loss_pct"]), (1, 25.0))
        self.assertEqual(summary["targets"][-1]["id"], empty)       # no data sorts last

        series = self.call("GET", f"{TARGETS}/{lossy}/series?window=5m")
        self.assertEqual([p["rtt"] for p in series["series"]], [10.0, None, 30.0, 20.0])
        csv = self.call("GET", f"{TARGETS}/{lossy}/export?window=5m").splitlines()
        self.assertEqual(len(csv), 5)
        self.assertTrue(csv[2].endswith(",,,,1.0"), csv[2])


class HostHeader(ApiTestCase):
    def test_known_hosts(self):
        name = socket.gethostname()
        for host in ("127.0.0.1:8742", "localhost:8742", "LOCALHOST", "[::1]:8742",
                     "192.168.1.50", name, name.split(".")[0] + ".local"):
            with self.subTest(host):
                self.call("GET", TARGETS, host=host)

    def test_foreign_hosts(self):
        tid = self.add("10.0.0.1")
        for host in ("evil.example", "evil.example:8742", "127.0.0.1.evil.example",
                     "localhost.evil.example", ""):
            with self.subTest(host):
                self.call("GET", TARGETS, host=host, expect=400)
                self.call("DELETE", f"{TARGETS}/{tid}", host=host, expect=400)
        self.assertEqual(self.call("GET", TARGETS)["total"], 1)

    def test_configured_host(self):
        self.call("GET", TARGETS, host="proxy.example.com", expect=400)
        server = {**main.config["server"], "allowed_hosts": ["Proxy.example.com"]}
        with mock.patch.dict(main.config, server=server):
            names = main._allowed_hostnames()
        with mock.patch.object(main, "ALLOWED_HOSTNAMES", names):
            self.call("GET", TARGETS, host="proxy.example.com")


class Startup(DBTestCase):
    def test_app_starts_seeds_and_samples(self):
        """The real startup path: seed from config, schedule, sample, serve."""
        with mock.patch.object(monitor, "ping_once", lambda *a, **k: 5.0), \
             mock.patch.object(monitor, "run_hop_stats", lambda *a, **k: []):
            server = Server(lifespan="on").start()
            try:
                self.assertEqual(server.request("GET", "/")[0], 200)
                self.assertEqual(server.request("GET", "/static/js/dashboard.js")[0], 200)
                deadline = time.monotonic() + 15
                while True:
                    _, summary = server.request("GET", "/api/monitor/summary?window=5m")
                    if summary["targets"] and all(t["count"] for t in summary["targets"]):
                        break
                    self.assertLess(time.monotonic(), deadline, summary)
                    time.sleep(0.2)
            finally:
                server.stop()
        self.assertEqual([t["host"] for t in summary["targets"]],
                         ["8.8.8.8", "1.1.1.1", "google.com"])
        self.assertEqual({t["avg"] for t in summary["targets"]}, {5.0})
