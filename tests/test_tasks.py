"""Rollups, retention, batching, and target-id allocation."""

from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy import select

from tests.support import DBTestCase
from tracebeam import tasks
from tracebeam.database import allocate_target_ids
from tracebeam.models import HopStat, MonitorTarget, PingRollup, PingSample


class FrozenDatetime(datetime):
    current = datetime(2026, 1, 1, 12, 0, 30)

    @classmethod
    def utcnow(cls):
        return cls.current


class TaskTestCase(DBTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(tasks, "datetime", FrozenDatetime)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.at(12, 0, 30)

    def at(self, *hms):
        FrozenDatetime.current = datetime(2026, 1, 1, *hms)

    def sample(self, ts, rtt, target_id=1):
        self.db.add(PingSample(target_id=target_id, timestamp=ts, rtt_ms=rtt, lost=rtt is None))
        self.db.commit()

    def rollups(self):
        self.db.expire_all()
        return self.db.execute(select(PingRollup).order_by(PingRollup.target_id)).scalars().all()


class Rollup(TaskTestCase):
    def test_aggregates_per_target_and_is_idempotent(self):
        minute = datetime(2026, 1, 1, 11, 58)
        for second, rtt in ((0, 10.0), (20, None), (40, 30.0), (59, 20.0)):
            self.sample(minute + timedelta(seconds=second), rtt)
        self.sample(minute, None, target_id=2)
        tasks._rollup_sync()
        tasks._rollup_sync()
        one, two = self.rollups()
        self.assertEqual((one.bucket, one.sent, one.received, one.loss_pct, one.avg_rtt),
                         (minute, 4, 3, 25.0, 20.0))
        self.assertEqual((two.sent, two.loss_pct, two.avg_rtt), (1, 100.0, None))

    def test_waits_for_late_samples(self):
        self.sample(datetime(2026, 1, 1, 11, 59, 10), 10.0)
        self.at(12, 0, 5)                 # inside the grace period
        tasks._rollup_sync()
        self.assertEqual(self.rollups(), [])
        self.sample(datetime(2026, 1, 1, 11, 59, 59), None)     # commits late
        self.at(12, 0, 15)
        tasks._rollup_sync()
        self.assertEqual([(r.sent, r.loss_pct) for r in self.rollups()], [(2, 50.0)])


class Prune(TaskTestCase):
    def test_removes_only_expired_and_orphaned_rows(self):
        now = FrozenDatetime.current
        self.db.add(MonitorTarget(id=1, name="a", address="a", host="a"))
        for hours in (47, 49):
            self.sample(now - timedelta(hours=hours), 1.0)
        for days in (29, 31):
            self.db.add(PingRollup(target_id=1, bucket=now - timedelta(days=days)))
        self.db.add_all([HopStat(target_id=1, hop_no=1), HopStat(target_id=99, hop_no=1)])
        self.db.commit()
        with mock.patch.object(tasks, "config", {"lan": {}}):     # default retention
            tasks._prune_sync()
        self.db.expire_all()
        self.assertEqual(self.db.execute(select(PingSample.timestamp)).scalars().all(),
                         [now - timedelta(hours=47)])
        self.assertEqual([r.bucket for r in self.rollups()], [now - timedelta(days=29)])
        self.assertEqual(self.db.execute(select(HopStat.target_id)).scalars().all(), [1])


class Batching(TaskTestCase):
    def test_rotation_covers_every_enabled_target(self):
        for i in range(1, 6):
            self.db.add(MonitorTarget(id=i, name="t", address="t", host="t", enabled=i != 3))
        self.db.commit()
        cursor, seen = 0, []
        for _ in range(3):
            rows, cursor = tasks._next_target_batch(self.db, cursor, 2)
            seen.append([r[0] for r in rows])
        self.assertEqual(seen, [[1, 2], [4, 5], [1, 2]])


class TargetIds(TaskTestCase):
    def test_ids_are_never_handed_out_twice(self):
        first = allocate_target_ids(self.db, 3)
        self.assertEqual(len(set(first)), 3)
        self.assertGreater(allocate_target_ids(self.db)[0], max(first))

    def test_skips_ids_with_leftover_history(self):
        leftover = allocate_target_ids(self.db)[0] + 50
        self.sample(FrozenDatetime.current, 1.0, target_id=leftover)
        self.assertGreater(allocate_target_ids(self.db)[0], leftover)
