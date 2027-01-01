"""LAN monitor API — target CRUD, summary, per-target series, and hop stats.

Scaling note: ``/summary`` used to run one window query per target, so a poll
cost grew linearly with the target count and quadratically with history. It is
now paginated, and the page's series are fetched with a single grouped query.
Status counts and metric sorting for *all* targets come from one aggregate over
a short live window, so those stay cheap no matter how many targets exist.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import re

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from tracebeam import monitor
from tracebeam.config import get_config, get_nested
from tracebeam.database import allocate_target_ids, get_db
from tracebeam.models import MonitorTarget, PingSample, PingRollup, HopStat

router = APIRouter(prefix="/api/monitor", tags=["monitor"])

_config = get_config()


def _int_cfg(key: str, default: int) -> int:
    try:
        return int(get_nested(_config, "lan", key, default))
    except (TypeError, ValueError):
        return default


MAX_TARGETS = _int_cfg("max_targets", 5000)
SUMMARY_SPARK_POINTS = 200   # feeds both the row sparkline and the stacked strips
DETAIL_MAX_POINTS = 800

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 500
MAX_BULK_ITEMS = 10_000

# Targets per IN (...) clause -- see the same constant in tasks.py.
SQL_IN_CHUNK = 400

# Latency thresholds — kept in sync with LAT_GOOD / LAT_WARN in dashboard.js.
LAT_WARN_MS = 150

_STATUS_RANK = {"bad": 0, "warn": 1, "nodata": 2, "good": 3, "paused": 4}
_SORT_KEYS = {"name", "host", "address", "status", "avg", "loss", "id"}


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------

class TargetCreate(BaseModel):
    name: str | None = None
    address: str
    protocol: str = "auto"


class TargetUpdate(BaseModel):
    name: str | None = None
    protocol: str | None = None
    enabled: bool | None = None


class BulkTargetCreate(BaseModel):
    """Add many targets at once.

    Either ``targets`` (structured) or ``text`` (one target per line, as
    ``address`` or ``address, name``) — ``text`` is what the dashboard's
    bulk-add box posts.
    """

    targets: list[TargetCreate] | None = None
    text: str | None = None
    protocol: str = "auto"
    skip_duplicates: bool = True


class BulkAction(BaseModel):
    action: str                      # enable | disable | delete
    ids: list[int]


def _validate_protocol(protocol: str) -> str:
    if protocol not in ("auto", "ipv4", "ipv6"):
        raise HTTPException(status_code=400, detail="protocol must be auto, ipv4, or ipv6")
    return protocol


def _target_dict(t: MonitorTarget) -> dict:
    return {
        "id": t.id, "name": t.name, "address": t.address, "host": t.host,
        "protocol": t.protocol, "enabled": t.enabled,
    }


def _chunked(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _target_count(db: Session) -> int:
    return db.execute(select(func.count()).select_from(MonitorTarget)).scalar() or 0


# ---------------------------------------------------------------------------
# Window / series helpers
# ---------------------------------------------------------------------------

def _downsample(points: list[dict], n: int) -> list[dict]:
    """Reduce points to ~n contiguous buckets, preserving loss and min/max."""
    if len(points) <= n:
        return points
    out: list[dict] = []
    step = len(points) / n
    for i in range(n):
        group = points[int(i * step): int((i + 1) * step)]
        if not group:
            continue
        rtts = [p["rtt"] for p in group if p["rtt"] is not None]
        mins = [p["min"] for p in group if p.get("min") is not None]
        maxs = [p["max"] for p in group if p.get("max") is not None]
        out.append({
            "t": group[0]["t"],
            "rtt": round(sum(rtts) / len(rtts), 2) if rtts else None,
            "min": round(min(mins), 2) if mins else None,
            "max": round(max(maxs), 2) if maxs else None,
            "loss": round(sum(p["loss"] for p in group) / len(group), 3),
        })
    return out


def _empty_window() -> dict:
    return {
        "count": 0, "err": 0, "cur": None, "avg": None, "min": None,
        "max": None, "jitter": None, "loss_pct": 0.0, "mos": None, "series": [],
    }


def _stats_from_raw(rows: list[tuple], max_points: int) -> dict:
    """Build window stats from raw ``(timestamp, rtt_ms)`` rows, oldest first."""
    points = [{
        "t": ts.isoformat() + "Z", "rtt": rtt,
        "min": rtt, "max": rtt, "loss": 0.0 if rtt is not None else 1.0,
    } for ts, rtt in rows]
    rtts_ordered = [r for _, r in rows if r is not None]
    sent = len(rows)
    received = len(rtts_ordered)
    cur = next((r for _, r in reversed(rows) if r is not None), None)
    avg_rtt = round(sum(rtts_ordered) / received, 2) if received else None
    return _finalise(
        points, max_points, sent, received, cur, avg_rtt,
        round(min(rtts_ordered), 2) if rtts_ordered else None,
        round(max(rtts_ordered), 2) if rtts_ordered else None,
        monitor.jitter_of(rtts_ordered),
    )


def _stats_from_rollups(rows: list[tuple], max_points: int) -> dict:
    """Build window stats from ``(bucket, sent, received, loss_pct, min, avg,
    max, jitter)`` rollup rows, oldest first."""
    points = [{
        "t": bucket.isoformat() + "Z", "rtt": avg,
        "min": mn, "max": mx, "loss": (loss or 0.0) / 100.0,
    } for bucket, _s, _r, loss, mn, avg, mx, _j in rows]

    sent = sum(r[1] or 0 for r in rows)
    received = sum(r[2] or 0 for r in rows)
    weighted = [(r[5], r[2] or 0) for r in rows if r[5] is not None and r[2]]
    avg_rtt = (round(sum(a * w for a, w in weighted) / sum(w for _, w in weighted), 2)
               if weighted else None)
    mins = [r[4] for r in rows if r[4] is not None]
    maxs = [r[6] for r in rows if r[6] is not None]
    cur = next((r[5] for r in reversed(rows) if r[5] is not None), None)
    jits = [r[7] for r in rows if r[7] is not None]
    return _finalise(
        points, max_points, sent, received, cur, avg_rtt,
        round(min(mins), 2) if mins else None,
        round(max(maxs), 2) if maxs else None,
        round(sum(jits) / len(jits), 2) if jits else None,
    )


def _finalise(points, max_points, sent, received, cur, avg_rtt, min_rtt, max_rtt, jitter) -> dict:
    loss_pct = round((sent - received) / sent * 100, 2) if sent else 0.0
    return {
        "count": sent,
        "err": sent - received,
        "cur": cur,
        "avg": avg_rtt,
        "min": min_rtt,
        "max": max_rtt,
        "jitter": jitter,
        "loss_pct": loss_pct,
        "mos": monitor.compute_mos(avg_rtt, jitter, loss_pct),
        "series": _downsample(points, max_points),
    }


def _window_data_many(
    db: Session, target_ids: list[int], window: str, max_points: int,
) -> dict[int, dict]:
    """Window stats + series for several targets, in a fixed number of queries.

    Fetching one page's worth of targets together (grouped by target_id) rather
    than issuing a query per target is what keeps ``/summary`` flat as the
    target count grows.
    """
    out = {tid: _empty_window() for tid in target_ids}
    if not target_ids:
        return out

    secs = monitor.WINDOW_SECONDS.get(window, 3600)
    since = datetime.utcnow() - timedelta(seconds=secs)
    grouped: dict[int, list[tuple]] = {tid: [] for tid in target_ids}

    if secs <= monitor.RAW_WINDOW_MAX_SECONDS:
        for chunk in _chunked(target_ids, SQL_IN_CHUNK):
            rows = db.execute(
                select(PingSample.target_id, PingSample.timestamp, PingSample.rtt_ms)
                .where(PingSample.target_id.in_(chunk), PingSample.timestamp >= since)
                .order_by(PingSample.target_id.asc(), PingSample.timestamp.asc())
            ).all()
            for tid, ts, rtt in rows:
                grouped[tid].append((ts, rtt))
        for tid, rows in grouped.items():
            out[tid] = _stats_from_raw(rows, max_points)
    else:
        for chunk in _chunked(target_ids, SQL_IN_CHUNK):
            rows = db.execute(
                select(
                    PingRollup.target_id, PingRollup.bucket, PingRollup.sent,
                    PingRollup.received, PingRollup.loss_pct, PingRollup.min_rtt,
                    PingRollup.avg_rtt, PingRollup.max_rtt, PingRollup.jitter_ms,
                )
                .where(PingRollup.target_id.in_(chunk), PingRollup.bucket >= since)
                .order_by(PingRollup.target_id.asc(), PingRollup.bucket.asc())
            ).all()
            for row in rows:
                grouped[row[0]].append(tuple(row[1:]))
        for tid, rows in grouped.items():
            out[tid] = _stats_from_rollups(rows, max_points)

    return out


def _window_data(db: Session, target_id: int, window: str, max_points: int) -> dict:
    """Single-target wrapper — same implementation, so the two can't drift."""
    return _window_data_many(db, [target_id], window, max_points)[target_id]


# ---------------------------------------------------------------------------
# All-targets metrics (one aggregate query, whatever the target count)
# ---------------------------------------------------------------------------

def _window_metrics(db: Session, window: str) -> dict[int, tuple[int, float | None, float]]:
    """``{target_id: (sent, avg_rtt, loss_pct)}`` for *every* target.

    One GROUP BY over the same window the table displays, so status dots,
    header totals and metric sorting all agree with the per-row numbers -- and
    all three stay affordable, because the expensive part (materialising the
    series) is still only done for the page on screen.

    The arithmetic here deliberately mirrors ``_stats_from_raw`` /
    ``_stats_from_rollups`` exactly, rounding included, so a row can never sort
    inconsistently with the value printed next to it.
    """
    secs = monitor.WINDOW_SECONDS.get(window, 3600)
    since = datetime.utcnow() - timedelta(seconds=secs)

    if secs <= monitor.RAW_WINDOW_MAX_SECONDS:
        sent = func.count()
        received = func.count(PingSample.rtt_ms)     # COUNT(col) skips NULLs
        rows = db.execute(
            select(
                PingSample.target_id,
                sent,
                received,
                func.round(func.avg(PingSample.rtt_ms), 2),
            )
            .where(PingSample.timestamp >= since)
            .group_by(PingSample.target_id)
        ).all()
    else:
        # Weighted by each bucket's received count, matching the Python path.
        # SUM() skips NULLs, so buckets with no avg_rtt drop out of the
        # numerator; the CASE keeps them out of the denominator too.
        weight = func.sum(PingRollup.avg_rtt * PingRollup.received)
        denom = func.sum(
            case((PingRollup.avg_rtt.isnot(None), PingRollup.received), else_=0)
        )
        rows = db.execute(
            select(
                PingRollup.target_id,
                func.coalesce(func.sum(PingRollup.sent), 0),
                func.coalesce(func.sum(PingRollup.received), 0),
                func.round(weight / func.nullif(denom, 0), 2),
            )
            .where(PingRollup.bucket >= since)
            .group_by(PingRollup.target_id)
        ).all()

    out: dict[int, tuple[int, float | None, float]] = {}
    for tid, n_sent, n_recv, avg in rows:
        n_sent = n_sent or 0
        n_recv = n_recv or 0
        loss = round((n_sent - n_recv) / n_sent * 100, 2) if n_sent else 0.0
        out[tid] = (n_sent, avg, loss)
    return out


def _status_of(enabled: bool, metrics: tuple[int, float | None, float] | None) -> str:
    """Classify a target. Mirrors statusOf() in dashboard.js exactly.

    (The JS also treats ``cur == null`` as bad; that's implied here -- no
    received sample in the window means 100% loss, which the loss test already
    catches.)
    """
    if not enabled:
        return "paused"
    if not metrics or not metrics[0]:
        return "nodata"
    _sent, avg, loss_pct = metrics
    if loss_pct >= 50 or avg is None:
        return "bad"
    if loss_pct > 0 or avg >= LAT_WARN_MS:
        return "warn"
    return "good"


# ---------------------------------------------------------------------------
# Targets CRUD
# ---------------------------------------------------------------------------

def _search_clause(q: str | None):
    if not q:
        return None
    like = f"%{q.strip()}%"
    return or_(
        MonitorTarget.name.ilike(like),
        MonitorTarget.host.ilike(like),
        MonitorTarget.address.ilike(like),
    )


@router.get("/targets")
def list_targets(
    q: str | None = Query(None, description="Filter by name / host / address"),
    page: int = Query(1, ge=1),
    page_size: int = Query(0, ge=0, le=MAX_PAGE_SIZE,
                           description="0 returns every match (unpaginated)"),
    db: Session = Depends(get_db),
):
    stmt = select(MonitorTarget)
    clause = _search_clause(q)
    if clause is not None:
        stmt = stmt.where(clause)

    count_stmt = select(func.count()).select_from(MonitorTarget)
    if clause is not None:
        count_stmt = count_stmt.where(clause)
    total = db.execute(count_stmt).scalar() or 0

    stmt = stmt.order_by(MonitorTarget.id.asc())
    if page_size:
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)

    targets = db.execute(stmt).scalars().all()
    return {
        "targets": [_target_dict(t) for t in targets],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/targets/ids")
def list_target_ids(
    q: str | None = Query(None),
    status: str | None = Query(None, description="good | warn | bad | nodata | paused"),
    window: str = Query("1h", description="Window the status filter is evaluated over"),
    db: Session = Depends(get_db),
):
    """Just the ids matching a filter — backs the UI's "select all N matching"."""
    ids, _ = _filtered_targets(
        db, window, q, status, sort="id", order="asc", ids_only=True)
    return {"ids": ids, "total": len(ids)}


@router.post("/targets")
def create_target(body: TargetCreate, db: Session = Depends(get_db)):
    if _target_count(db) >= MAX_TARGETS:
        raise HTTPException(status_code=400, detail=f"Maximum {MAX_TARGETS} targets reached")
    _validate_protocol(body.protocol)
    try:
        host = monitor.parse_host(body.address)
    except monitor.TargetError as e:
        raise HTTPException(status_code=400, detail=str(e))

    target = MonitorTarget(
        id=allocate_target_ids(db)[0],
        name=(body.name or body.address).strip(),
        address=body.address.strip(),
        host=host,
        protocol=body.protocol,
        enabled=True,
        created_at=datetime.utcnow(),
    )
    db.add(target)
    try:
        db.commit()
        db.refresh(target)
    except Exception:
        db.rollback()
        raise
    return {"success": True, "target": _target_dict(target)}


def _parse_bulk_text(text: str, protocol: str) -> list[TargetCreate]:
    """Parse the bulk-add textarea: one target per line, ``address[, name]``.

    Blank lines and ``#`` comments are ignored so a pasted inventory file
    mostly just works.
    """
    items: list[TargetCreate] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        address, _, name = line.partition(",")
        address = address.strip()
        name = name.strip()
        if not address:
            continue
        items.append(TargetCreate(name=name or None, address=address, protocol=protocol))
    return items


@router.post("/targets/bulk")
def create_targets_bulk(body: BulkTargetCreate, db: Session = Depends(get_db)):
    """Add many targets in one request.

    Validation is per-item: bad entries are reported and skipped rather than
    failing the whole batch, because a pasted list of a few thousand hosts
    almost always has a couple of typos in it.
    """
    _validate_protocol(body.protocol)

    items = list(body.targets or [])
    if body.text:
        items.extend(_parse_bulk_text(body.text, body.protocol))
    if not items:
        raise HTTPException(status_code=400, detail="No targets supplied")
    if len(items) > MAX_BULK_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=f"Too many targets in one request (max {MAX_BULK_ITEMS})",
        )

    existing_count = _target_count(db)
    remaining = MAX_TARGETS - existing_count
    if remaining <= 0:
        raise HTTPException(status_code=400, detail=f"Maximum {MAX_TARGETS} targets reached")

    known: set[str] = set()
    if body.skip_duplicates:
        known = {
            a for (a,) in db.execute(select(MonitorTarget.address)).all() if a
        }

    now = datetime.utcnow()
    rows: list[dict] = []
    errors: list[dict] = []
    skipped = 0
    invalid = 0
    truncated = False

    for item in items:
        address = (item.address or "").strip()
        if not address:
            continue
        if body.skip_duplicates and address in known:
            skipped += 1
            continue
        protocol = item.protocol if item.protocol in ("auto", "ipv4", "ipv6") else body.protocol
        try:
            host = monitor.parse_host(address)
        except monitor.TargetError as e:
            invalid += 1
            if len(errors) < 100:      # cap the payload; the count stays exact
                errors.append({"address": address, "error": str(e)})
            continue
        if len(rows) >= remaining:
            truncated = True
            break
        known.add(address)
        rows.append({
            "name": (item.name or address).strip(),
            "address": address,
            "host": host,
            "protocol": protocol,
            "enabled": True,
            "created_at": now,
        })

    if rows:
        for row, target_id in zip(rows, allocate_target_ids(db, len(rows))):
            row["id"] = target_id
        try:
            for chunk in _chunked(rows, 1000):
                db.execute(MonitorTarget.__table__.insert(), chunk)
            db.commit()
        except Exception:
            db.rollback()
            raise

    return {
        "success": True,
        "added": len(rows),
        "skipped_duplicates": skipped,
        "invalid": invalid,
        "errors": errors,
        "truncated": truncated,
        "total": existing_count + len(rows),
        "max_targets": MAX_TARGETS,
    }


@router.post("/targets/bulk-action")
def bulk_action(body: BulkAction, db: Session = Depends(get_db)):
    """Enable / disable / delete many targets by id."""
    if body.action not in ("enable", "disable", "delete"):
        raise HTTPException(status_code=400, detail="action must be enable, disable, or delete")
    ids = [int(i) for i in (body.ids or [])]
    if not ids:
        raise HTTPException(status_code=400, detail="No target ids supplied")
    if len(ids) > MAX_BULK_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=f"Too many ids in one request (max {MAX_BULK_ITEMS})",
        )

    affected = 0
    try:
        for chunk in _chunked(ids, SQL_IN_CHUNK):
            if body.action == "delete":
                # Same cascade as the single-target delete, chunked so the
                # IN (...) list can't exceed SQLite's parameter limit.
                db.execute(PingSample.__table__.delete().where(PingSample.target_id.in_(chunk)))
                db.execute(PingRollup.__table__.delete().where(PingRollup.target_id.in_(chunk)))
                db.execute(HopStat.__table__.delete().where(HopStat.target_id.in_(chunk)))
                result = db.execute(
                    MonitorTarget.__table__.delete().where(MonitorTarget.id.in_(chunk)))
            else:
                result = db.execute(
                    MonitorTarget.__table__.update()
                    .where(MonitorTarget.id.in_(chunk))
                    .values(enabled=(body.action == "enable"))
                )
            affected += result.rowcount or 0
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"success": True, "action": body.action, "affected": affected}


@router.patch("/targets/{target_id}")
def update_target(target_id: int, body: TargetUpdate, db: Session = Depends(get_db)):
    target = db.get(MonitorTarget, target_id)
    if not target:
        raise HTTPException(status_code=404, detail="Target not found")
    if body.name is not None:
        target.name = body.name.strip()
    if body.protocol is not None:
        target.protocol = _validate_protocol(body.protocol)
    if body.enabled is not None:
        target.enabled = body.enabled
    try:
        db.commit()
        db.refresh(target)
    except Exception:
        db.rollback()
        raise
    return {"success": True, "target": _target_dict(target)}


@router.delete("/targets/{target_id}")
def delete_target(target_id: int, db: Session = Depends(get_db)):
    target = db.get(MonitorTarget, target_id)
    if not target:
        raise HTTPException(status_code=404, detail="Target not found")
    db.execute(PingSample.__table__.delete().where(PingSample.target_id == target_id))
    db.execute(PingRollup.__table__.delete().where(PingRollup.target_id == target_id))
    db.execute(HopStat.__table__.delete().where(HopStat.target_id == target_id))
    db.delete(target)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"success": True}


# ---------------------------------------------------------------------------
# Summary / series / hops
# ---------------------------------------------------------------------------

def _filtered_targets(
    db: Session, window: str, q: str | None, status: str | None,
    sort: str, order: str, ids_only: bool = False,
):
    """Resolve the full filtered + sorted target list, before pagination.

    Returns ``(records, metrics)``. Loading a lightweight record for every
    match — a few thousand of those is single-digit milliseconds — is what
    lets search, status filtering and sorting apply across *all* targets
    rather than only the page the user happens to be looking at.
    """
    stmt = select(
        MonitorTarget.id, MonitorTarget.name, MonitorTarget.address,
        MonitorTarget.host, MonitorTarget.protocol, MonitorTarget.enabled,
    )
    clause = _search_clause(q)
    if clause is not None:
        stmt = stmt.where(clause)
    rows = db.execute(stmt.order_by(MonitorTarget.id.asc())).all()

    metrics = _window_metrics(db, window)
    records = [{
        "id": r.id, "name": r.name or "", "address": r.address or "",
        "host": r.host or "", "protocol": r.protocol,
        "enabled": bool(r.enabled),
        "status": _status_of(bool(r.enabled), metrics.get(r.id)),
    } for r in rows]

    if status and status != "all":
        wanted = {s for s in status.split(",") if s}
        records = [r for r in records if r["status"] in wanted]

    reverse = (order or "asc").lower() == "desc"
    if sort == "status":
        records.sort(key=lambda r: (_STATUS_RANK.get(r["status"], 9), r["id"]), reverse=reverse)
    elif sort in ("avg", "loss"):
        idx = 1 if sort == "avg" else 2

        def metric_key(r):
            m = metrics.get(r["id"])
            v = m[idx] if m and m[0] else None
            # Targets with no data in the window sort last in either direction,
            # rather than pretending to be the fastest.
            return (1, 0.0, r["id"]) if v is None else (0, v, r["id"])

        records.sort(key=metric_key, reverse=reverse)
    elif sort in ("name", "host", "address"):
        records.sort(key=lambda r: (r[sort].lower(), r["id"]), reverse=reverse)
    else:
        records.sort(key=lambda r: r["id"], reverse=reverse)

    if ids_only:
        return [r["id"] for r in records], metrics
    return records, metrics


@router.get("/summary")
def summary(
    window: str = Query("1h"),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    q: str | None = Query(None, description="Filter by name / host / address"),
    status: str | None = Query(None, description="good | warn | bad | nodata | paused | all"),
    sort: str = Query("id", description="id | name | host | address | status | avg | loss"),
    order: str = Query("asc", description="asc | desc"),
    db: Session = Depends(get_db),
):
    """One page of targets with aggregate stats + a sparkline series.

    ``totals`` covers every target (not just this page), so the header roll-up
    stays honest while the expensive per-target series work is confined to the
    rows actually on screen.
    """
    if sort not in _SORT_KEYS:
        sort = "id"

    records, _metrics = _filtered_targets(db, window, q, status, sort, order)

    total = len(records)
    pages = max(1, -(-total // page_size))
    page = min(page, pages)
    start = (page - 1) * page_size
    page_records = records[start:start + page_size]
    page_ids = [r["id"] for r in page_records]

    data = _window_data_many(db, page_ids, window, SUMMARY_SPARK_POINTS)
    rows = [{**r, **data.get(r["id"], _empty_window())} for r in page_records]

    # Totals are over every target matching the filter, computed from the
    # already-materialised status of each record — no extra queries.
    totals = {"total": total, "good": 0, "warn": 0, "bad": 0, "nodata": 0, "paused": 0}
    for r in records:
        totals[r["status"]] = totals.get(r["status"], 0) + 1

    return {
        "window": window,
        "targets": rows,
        "totals": totals,
        "pagination": {
            "page": page, "page_size": page_size, "pages": pages,
            "total": total, "start": start + 1 if total else 0,
            "end": start + len(page_records),
        },
        "max_targets": MAX_TARGETS,
    }


@router.get("/targets/{target_id}/series")
def target_series(
    target_id: int,
    window: str = Query("1h"),
    db: Session = Depends(get_db),
):
    target = db.get(MonitorTarget, target_id)
    if not target:
        raise HTTPException(status_code=404, detail="Target not found")
    data = _window_data(db, target_id, window, DETAIL_MAX_POINTS)
    return {"window": window, "target": _target_dict(target), **data}


@router.get("/targets/{target_id}/export")
def export_series(
    target_id: int,
    window: str = Query("24h"),
    db: Session = Depends(get_db),
):
    """Download a target's series for the window as CSV (undownsampled)."""
    target = db.get(MonitorTarget, target_id)
    if not target:
        raise HTTPException(status_code=404, detail="Target not found")
    # Huge max_points -> _downsample() passes every row through untouched.
    data = _window_data(db, target_id, window, 10_000_000)

    lines = ["timestamp,rtt_ms,min_ms,max_ms,loss_fraction"]
    for p in data["series"]:
        lines.append(
            f"{p['t']},"
            f"{'' if p['rtt'] is None else p['rtt']},"
            f"{'' if p.get('min') is None else p['min']},"
            f"{'' if p.get('max') is None else p['max']},"
            f"{p['loss']}"
        )

    safe_host = re.sub(r"[^A-Za-z0-9._-]", "_", target.host or "target")
    filename = f"tracebeam_{safe_host}_{window}.csv"
    return PlainTextResponse(
        "\n".join(lines) + "\n",
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/targets/{target_id}/hops")
def target_hops(target_id: int, db: Session = Depends(get_db)):
    target = db.get(MonitorTarget, target_id)
    if not target:
        raise HTTPException(status_code=404, detail="Target not found")
    hops = db.execute(
        select(HopStat).where(HopStat.target_id == target_id).order_by(HopStat.hop_no.asc())
    ).scalars().all()
    run_ts = hops[0].run_ts.isoformat() + "Z" if hops else None
    return {
        "target": _target_dict(target),
        "run_ts": run_ts,
        "permission_denied": monitor.hop_stats_permission_denied,
        "hops": [{
            "hop_no": h.hop_no, "host": h.host, "name": h.name,
            "loss_pct": h.loss_pct, "sent": h.sent, "last_ms": h.last_ms,
            "avg_ms": h.avg_ms, "best_ms": h.best_ms, "worst_ms": h.worst_ms,
            "stddev_ms": h.stddev_ms,
        } for h in hops],
    }
