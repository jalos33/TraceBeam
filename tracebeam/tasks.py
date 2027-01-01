"""Background tasks for the TraceBeam LAN monitor (continuous per-target sampling).

Scaling note: everything in here is written to stay O(1) in *queries* as the
target count grows into the thousands. The two levers are:

* **Round-robin batching** -- each cycle probes at most ``max_targets_per_cycle``
  targets, resuming after the last id it touched. With fewer targets than the
  batch size this is a no-op and every target is probed every cycle, exactly as
  before; above it, the effective per-target sample period stretches instead of
  the job overrunning its interval and getting coalesced away.
* **Set-based SQL** -- the rollup and prune jobs issue a fixed handful of
  statements no matter how many targets exist, rather than a query per target.
"""

import asyncio
import logging
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import func, select

from tracebeam.config import get_config, get_nested
from tracebeam.database import SessionLocal, allocate_target_ids
from tracebeam.models import MonitorTarget, PingSample, PingRollup, HopStat
from tracebeam import monitor

logger = logging.getLogger("tracebeam.tasks")
config = get_config()
scheduler = AsyncIOScheduler()

# Rows deleted per statement when enforcing retention. Bounded so a prune of a
# multi-million-row sample table doesn't hold one long write lock.
PRUNE_CHUNK = 5000

# Targets per IN (...) clause. SQLite's default parameter ceiling is 32766 on
# modern builds but only 999 on older ones -- stay well under either.
SQL_IN_CHUNK = 400

# How long after a minute closes before its rollup is built: covers the gap
# between a sample's timestamp and its commit (see _rollup_sync). The rollup
# looks back 5 minutes every 60s, so this delays a bucket without dropping one.
ROLLUP_GRACE_SECONDS = 10

# "No limit" sentinel for batch sizes, large enough to cover max_targets.
_NO_LIMIT = 1_000_000

# Round-robin cursors: the id the next cycle resumes after. Module-level so the
# position survives across scheduler ticks.
_sample_after_id = 0
_hop_after_id = 0

_ping_pool: ThreadPoolExecutor | None = None
_hop_pool: ThreadPoolExecutor | None = None


def _int_cfg(key: str, default: int) -> int:
    """Read an int from the ``lan`` config section, falling back on junk."""
    try:
        return int(get_nested(config, "lan", key, default))
    except (TypeError, ValueError):
        return default


def _get_ping_pool() -> ThreadPoolExecutor:
    """Dedicated pool for ping probes.

    Not ``asyncio.to_thread``: that uses the loop's default executor, which is
    capped at ``min(32, cpu+4)`` threads *and* is shared with every other
    to_thread caller -- so a batch of slow traceroutes could starve pings, and
    a few hundred targets would serialise behind ~32 slots.
    """
    global _ping_pool
    if _ping_pool is None:
        workers = max(1, _int_cfg("ping_concurrency", 128))
        _ping_pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tb-ping")
    return _ping_pool


def _get_hop_pool() -> ThreadPoolExecutor:
    """Separate, much smaller pool for traceroutes so they can't starve pings."""
    global _hop_pool
    if _hop_pool is None:
        workers = max(1, _int_cfg("hop_concurrency", 8))
        _hop_pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tb-hop")
    return _hop_pool


def _chunked(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def seed_targets_from_config():
    """Populate monitor_targets from config on first run (empty table only)."""
    db = SessionLocal()
    try:
        if db.execute(select(MonitorTarget.id).limit(1)).first():
            return
        entries = get_nested(config, "lan", "ping_targets", []) or []
        added = 0
        for entry in entries:
            if isinstance(entry, dict):
                name = entry.get("name") or entry.get("ipv4") or entry.get("ipv6")
                address = entry.get("ipv4") or entry.get("ipv6")
            else:
                name = address = str(entry)
            if not address:
                continue
            try:
                host = monitor.parse_host(address)
            except monitor.TargetError:
                continue
            db.add(MonitorTarget(
                id=allocate_target_ids(db)[0],
                name=name, address=address, host=host,
                protocol="auto", enabled=True, created_at=datetime.utcnow(),
            ))
            added += 1
        if added:
            db.commit()
            logger.info("Seeded %d monitor targets from config", added)
    except Exception:
        db.rollback()
        logger.exception("Failed to seed monitor targets")
    finally:
        db.close()


def _next_target_batch(db, after_id: int, batch: int) -> tuple[list[tuple], int]:
    """Fetch up to ``batch`` enabled targets with id > ``after_id``, wrapping.

    Returns ``(rows, next_after_id)`` where each row is
    ``(id, host, protocol)``. Cursoring on *id* rather than on a list offset
    means targets added or deleted mid-rotation can't cause the batching to
    skip or double-probe the rest of the list.
    """
    def page(from_id: int, limit: int) -> list[tuple]:
        if limit <= 0:
            return []
        return list(db.execute(
            select(MonitorTarget.id, MonitorTarget.host, MonitorTarget.protocol)
            .where(MonitorTarget.enabled.is_(True), MonitorTarget.id > from_id)
            .order_by(MonitorTarget.id.asc())
            .limit(limit)
        ).all())

    rows = page(after_id, batch)
    if len(rows) < batch and after_id > 0:
        # Wrapped past the end of the list -- top up from the beginning,
        # stopping if we start seeing ids this cycle already covered.
        seen = {r[0] for r in rows}
        for row in page(0, batch - len(rows)):
            if row[0] in seen:
                break
            rows.append(row)
    next_after = rows[-1][0] if rows else 0
    return rows, next_after


async def periodic_lan_sample():
    """Ping a batch of enabled targets concurrently. Runs on a short interval."""
    global _sample_after_id
    try:
        batch = _int_cfg("max_targets_per_cycle", 250)
        batch = _NO_LIMIT if batch <= 0 else batch

        db = SessionLocal()
        try:
            targets, _sample_after_id = _next_target_batch(db, _sample_after_id, batch)
        finally:
            db.close()
        if not targets:
            _sample_after_id = 0
            return

        loop = asyncio.get_running_loop()
        pool = _get_ping_pool()
        rtts = await asyncio.gather(
            *(loop.run_in_executor(pool, monitor.ping_once, host, protocol)
              for _, host, protocol in targets),
            return_exceptions=True,
        )
        now = datetime.utcnow()

        rows = []
        for (tid, _, _), rtt in zip(targets, rtts):
            if isinstance(rtt, BaseException):
                # One target's probe blowing up must not lose the whole batch.
                logger.debug("Ping failed for target %s: %r", tid, rtt)
                rtt = None
            rows.append({
                "target_id": tid, "timestamp": now,
                "rtt_ms": rtt, "lost": rtt is None,
            })

        db = SessionLocal()
        try:
            # One multi-row INSERT instead of a session.add() per target: at a
            # few hundred targets per cycle the ORM unit-of-work overhead
            # dominates the actual write.
            db.execute(PingSample.__table__.insert(), rows)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    except Exception as e:
        logger.exception("Error in periodic_lan_sample: %s", e)


def _rollup_sync():
    """Aggregate raw samples into per-minute rollups (idempotent).

    Two queries total, regardless of target count -- the previous
    target x bucket nested loop issued 2 queries per pair, which is 30k
    queries a minute at 3000 targets.
    """
    db = SessionLocal()
    try:
        # Process the last few fully-complete minutes. A bucket isn't eligible
        # until a grace period after it closes: a sample is stamped before it
        # is committed, so one stamped at 12:00:59.9 can land after a rollup
        # that ran at 12:01:00.0 -- and since an existing bucket is never
        # rolled up again, that sample (lost or not) would be missing from the
        # rollup, and from every >6h window's PL%, for good.
        now = datetime.utcnow() - timedelta(seconds=ROLLUP_GRACE_SECONDS)
        current_min = now.replace(second=0, microsecond=0)
        buckets = [current_min - timedelta(minutes=i) for i in range(1, 6)]
        lo, hi = min(buckets), max(buckets) + timedelta(minutes=1)

        existing = set(db.execute(
            select(PingRollup.target_id, PingRollup.bucket)
            .where(PingRollup.bucket >= lo, PingRollup.bucket <= max(buckets))
        ).all())

        grouped: dict[tuple[int, datetime], list] = defaultdict(list)
        rows = db.execute(
            select(PingSample.target_id, PingSample.timestamp, PingSample.rtt_ms)
            .where(PingSample.timestamp >= lo, PingSample.timestamp < hi)
            .order_by(PingSample.target_id.asc(), PingSample.timestamp.asc())
        ).all()
        for tid, ts, rtt in rows:
            bucket = ts.replace(second=0, microsecond=0)
            if (tid, bucket) in existing:
                continue
            grouped[(tid, bucket)].append(rtt)

        if not grouped:
            return
        payload = []
        for (tid, bucket), rtts in grouped.items():
            stats = monitor.bucket_stats(rtts)
            payload.append({
                "target_id": tid, "bucket": bucket,
                "sent": stats["sent"], "received": stats["received"],
                "loss_pct": stats["loss_pct"], "min_rtt": stats["min_rtt"],
                "avg_rtt": stats["avg_rtt"], "max_rtt": stats["max_rtt"],
                "jitter_ms": stats["jitter_ms"], "mos": stats["mos"],
            })
        for chunk in _chunked(payload, 1000):
            db.execute(PingRollup.__table__.insert(), chunk)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


async def periodic_lan_rollup():
    try:
        # Off the event loop: at thousands of targets this touches enough rows
        # that doing it inline would stall the sampler and the API.
        await asyncio.to_thread(_rollup_sync)
    except Exception as e:
        logger.exception("Error in periodic_lan_rollup: %s", e)


def _store_hops(tid: int, hops: list[dict]) -> None:
    run_ts = datetime.utcnow()
    db = SessionLocal()
    try:
        db.execute(HopStat.__table__.delete().where(HopStat.target_id == tid))
        db.execute(HopStat.__table__.insert(), [{
            "target_id": tid, "run_ts": run_ts,
            "hop_no": h["hop_no"], "host": h["host"], "name": h["name"],
            "loss_pct": h["loss_pct"], "sent": h["sent"],
            "last_ms": h["last_ms"], "avg_ms": h["avg_ms"],
            "best_ms": h["best_ms"], "worst_ms": h["worst_ms"],
            "stddev_ms": h["stddev_ms"],
        } for h in hops])
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


async def periodic_hop_stats():
    """Trace a batch of enabled targets and replace their stored hop stats.

    Traceroutes are the most expensive thing here (seconds each, and they hold
    a raw socket), so this batch is much smaller than the ping batch and the
    rotation is correspondingly slower. Every target still gets traced, just
    on a longer cycle.
    """
    global _hop_after_id
    try:
        cycles = _int_cfg("mtr_cycles", 5)
        batch = _int_cfg("hop_targets_per_cycle", 16)
        batch = _NO_LIMIT if batch <= 0 else batch

        db = SessionLocal()
        try:
            targets, _hop_after_id = _next_target_batch(db, _hop_after_id, batch)
        finally:
            db.close()
        if not targets:
            _hop_after_id = 0
            return

        loop = asyncio.get_running_loop()
        pool = _get_hop_pool()   # pool size *is* the concurrency limit
        results = await asyncio.gather(
            *(loop.run_in_executor(pool, monitor.run_hop_stats, host, protocol, cycles)
              for _, host, protocol in targets),
            return_exceptions=True,
        )

        denied_logged = False
        for (tid, _, _), hops in zip(targets, results):
            if isinstance(hops, BaseException):
                logger.debug("Hop stats failed for target %s: %r", tid, hops)
                continue
            if not hops:
                if monitor.hop_stats_permission_denied and not denied_logged:
                    denied_logged = True   # once per cycle, not once per target
                    logger.warning(
                        "Hop stats unavailable: raw ICMP sockets require elevated "
                        "privileges. See README.md 'Permissions'."
                    )
                continue
            try:
                _store_hops(tid, hops)
            except Exception:
                logger.exception("Could not store hop stats for target %s", tid)
    except Exception as e:
        logger.exception("Error in periodic_hop_stats: %s", e)


def _delete_in_chunks(db, table, where) -> int:
    """Delete matching rows ``PRUNE_CHUNK`` at a time, committing as it goes.

    SQLite doesn't support ``DELETE ... LIMIT`` in default builds, hence the
    id-subquery form. One unbounded DELETE over millions of expired samples
    would hold the write lock long enough to stall the sampler.
    """
    total = 0
    while True:
        ids = db.execute(
            select(table.c.id).where(where).limit(PRUNE_CHUNK)
        ).scalars().all()
        if not ids:
            break
        db.execute(table.delete().where(table.c.id.in_(ids)))
        db.commit()
        total += len(ids)
        if len(ids) < PRUNE_CHUNK:
            break
    return total


def _prune_sync():
    raw_hours = _int_cfg("raw_retention_hours", 48)
    retention_days = _int_cfg("retention_days", 30)
    now = datetime.utcnow()
    raw_cutoff = now - timedelta(hours=raw_hours)
    rollup_cutoff = now - timedelta(days=retention_days)

    db = SessionLocal()
    try:
        samples = _delete_in_chunks(
            db, PingSample.__table__, PingSample.timestamp < raw_cutoff)
        rollups = _delete_in_chunks(
            db, PingRollup.__table__, PingRollup.bucket < rollup_cutoff)
        # Drop hop stats for targets that no longer exist. A correlated
        # subquery, not notin_(list_of_ids) -- that bound one parameter per
        # live target and blows past SQLite's parameter limit in the thousands.
        orphans = _delete_in_chunks(
            db, HopStat.__table__,
            HopStat.target_id.notin_(select(MonitorTarget.id)))
        db.commit()
        if samples or rollups or orphans:
            logger.info(
                "Pruned %d samples, %d rollups, %d orphaned hop rows",
                samples, rollups, orphans,
            )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


async def prune_lan_data():
    """Enforce retention: raw samples ~48h, rollups N days, orphan hop stats."""
    try:
        await asyncio.to_thread(_prune_sync)
    except Exception as e:
        logger.exception("Error in prune_lan_data: %s", e)


def _log_capacity():
    """Tell the user the effective per-target sample period at startup."""
    db = SessionLocal()
    try:
        enabled = db.execute(
            select(func.count()).select_from(MonitorTarget)
            .where(MonitorTarget.enabled.is_(True))
        ).scalar() or 0
    except Exception:
        return
    finally:
        db.close()

    sample_interval = _int_cfg("sample_interval_seconds", 2)
    batch = _int_cfg("max_targets_per_cycle", 250)
    concurrency = max(1, _int_cfg("ping_concurrency", 256))
    per_cycle = enabled if batch <= 0 else min(batch, enabled)

    # A cycle can't be quicker than the number of thread-waves it needs times
    # the ping timeout, since an unreachable target holds its thread that long.
    waves = -(-per_cycle // concurrency)
    cycle_secs = max(sample_interval, waves * monitor.PING_TIMEOUT)
    cycles = -(-enabled // per_cycle) if per_cycle else 1
    period = cycles * cycle_secs

    if cycles > 1 or cycle_secs > sample_interval:
        logger.info(
            "%d enabled targets, %d per cycle: worst-case per-target sample "
            "period ~%.0fs. Raise max_targets_per_cycle (and ping_concurrency "
            "with it) in config.yaml to shorten it.",
            enabled, per_cycle, period,
        )
    else:
        logger.info("%d enabled targets, sampled every %ds", enabled, sample_interval)

    if waves > 1:
        logger.warning(
            "ping_concurrency=%d is below max_targets_per_cycle=%d, so each "
            "cycle needs %d thread-waves and may overrun sample_interval_seconds="
            "%d (runs get coalesced). Raise ping_concurrency to at least %d.",
            concurrency, per_cycle, waves, sample_interval, per_cycle,
        )


def start_scheduler():
    logger.info("Starting APScheduler with background tasks")

    seed_targets_from_config()
    _log_capacity()

    sample_interval = _int_cfg("sample_interval_seconds", 2)
    mtr_interval = _int_cfg("mtr_interval_seconds", 45)

    # APScheduler 3.x: prevent overlap (max_instances) and merge missed runs
    # (coalesce). 'misfire_behavior' is a 4.x-only arg — do not add it.
    job_opts = dict(max_instances=1, coalesce=True, misfire_grace_time=30)

    scheduler.add_job(periodic_lan_sample, 'interval', seconds=sample_interval, id='lan_sample', **job_opts)
    scheduler.add_job(periodic_lan_rollup, 'interval', seconds=60, id='lan_rollup', **job_opts)
    scheduler.add_job(periodic_hop_stats, 'interval', seconds=mtr_interval, id='lan_hop_stats', **job_opts)
    scheduler.add_job(prune_lan_data, 'interval', minutes=30, id='lan_prune', **job_opts)

    scheduler.start()
    logger.info("Scheduler started successfully")


def shutdown_pools():
    """Release the probe thread pools (called on app shutdown)."""
    global _ping_pool, _hop_pool
    for pool in (_ping_pool, _hop_pool):
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
    _ping_pool = _hop_pool = None


async def main_async():
    start_scheduler()
    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        scheduler.shutdown()
        shutdown_pools()
        logger.info("TraceBeam scheduler shutting down")
