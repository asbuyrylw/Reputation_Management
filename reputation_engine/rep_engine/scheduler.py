"""
Recurring-job scheduler -- the "managed service" spine.
=======================================================
A `schedules` row = "run job_type for business_id every interval_hours". tick() finds every
due schedule (enabled AND next_run_at <= now), atomically advances its next_run_at, and
enqueues the job via the existing api_jobs queue (which dedups + is run by the worker or the
in-process runner). This is what makes continuous monitoring actually continuous instead of
depending on a human clicking Run.

Idempotent + crash-safe: the UPDATE ... RETURNING claims each due schedule in one statement,
so two schedulers can't both fire the same one, and jobs.enqueue refuses a duplicate while a
prior run is still active.

CLI:
    python -m rep_engine.scheduler tick            # run one tick
    python -m rep_engine.scheduler set --business-id 1 --job cycle --hours 720
"""

from __future__ import annotations

import argparse
import logging
import os

try:
    from .db import db
except ImportError:  # pragma: no cover
    from db import db  # type: ignore

log = logging.getLogger("rep_engine.scheduler")

# Sensible default cadences (hours) for a managed account, used when seeding/UX defaults.
DEFAULT_CADENCES = {
    "cycle": 720,          # full monthly cycle ~ every 30 days (the expensive full audit)
    "light_sweep": 168,    # weekly cheap refresh (socials + citations + mentions + alerts; #3d)
    "alert_check": 24,     # daily proactive alerts (score drop, new incidents, answer changes)
    "mentions_scan": 24,   # daily mention sweep
    "incident_scan": 24,   # daily incident triage
    "citation_analyze": 168,  # weekly
    # DATA-FRESHNESS jobs -- were never auto-scheduled, so the "dynamic" ranking/keyword/behaviour
    # data went stale or stayed empty and the JIT content drip never fired. All are dormant-safe
    # (no-op without their provider key/connection), so scheduling them only spends where a provider
    # is configured. This is what makes local trend, keyword volume, GSC/GA, and the plan-a-year drip
    # actually happen on their own.
    "local_rank": 168,             # weekly local-rank tracking (Serper)
    "keyword_research": 720,       # monthly keyword refresh
    "enrich_keyword_volume": 720,  # monthly DataForSEO volume/difficulty (dormant without creds)
    "ingest_gsc": 168,             # weekly Search Console pull (dormant without a GSC connection)
    "ingest_ga": 168,              # weekly Analytics pull (dormant without a GA connection)
    "ingest_pagespeed": 720,       # monthly Core Web Vitals (dormant without PAGESPEED_API_KEY)
    "dataforseo_intel": 720,       # monthly competitor keyword gaps + reviews (dormant without creds)
    "generate_due": 168,           # weekly JIT content drip (budget-capped; makes plan-a-year real)
}


def seed_default_schedules(business_id: int) -> int:
    """Turn on the monitoring/alerting spine for a newly-created business by inserting the
    DEFAULT_CADENCES recurring schedules for it. Idempotent: only inserts job_types that don't
    already have a schedule for this business (ON CONFLICT DO NOTHING on the
    UNIQUE (business_id, job_type) index), so re-running it -- or calling it for a business that
    already has hand-tuned schedules -- never resets an existing row's interval or next_run_at.
    Each job's first run is staggered (spread across its interval window) so a batch of freshly
    onboarded tenants don't all fire the same expensive job at the same instant. Returns the
    number of schedules newly inserted."""
    inserted = 0
    with db() as conn:
        for job_type, hours in DEFAULT_CADENCES.items():
            interval_hours = max(1, int(hours))
            row = conn.execute(
                "INSERT INTO schedules (business_id, job_type, interval_hours, enabled, next_run_at) "
                "VALUES (%s,%s,%s,TRUE, now() + make_interval(hours => %s)) "
                "ON CONFLICT (business_id, job_type) DO NOTHING "
                "RETURNING id",
                (business_id, job_type, interval_hours, interval_hours),
            ).fetchone()
            if row:
                inserted += 1
        conn.commit()
    return inserted


def list_schedules(business_id: int) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT id, job_type, interval_hours, enabled, next_run_at, last_run_at, created_at "
            "FROM schedules WHERE business_id=%s ORDER BY job_type", (business_id,)).fetchall()
    return [dict(r) for r in rows]


def upsert_schedule(business_id: int, job_type: str, interval_hours: int,
                    enabled: bool = True) -> dict:
    from .api import jobs
    if job_type not in jobs.JOB_DISPATCH:
        raise ValueError(f"unknown job_type: {job_type}")
    interval_hours = max(1, int(interval_hours))
    with db() as conn:
        row = conn.execute(
            "INSERT INTO schedules (business_id, job_type, interval_hours, enabled, next_run_at) "
            "VALUES (%s,%s,%s,%s, now() + make_interval(hours => %s)) "
            "ON CONFLICT (business_id, job_type) DO UPDATE SET "
            "interval_hours=EXCLUDED.interval_hours, enabled=EXCLUDED.enabled "
            "RETURNING id, job_type, interval_hours, enabled, next_run_at, last_run_at",
            (business_id, job_type, interval_hours, enabled, interval_hours)).fetchone()
        conn.commit()
    return dict(row)


def delete_schedule(business_id: int, schedule_id: int) -> bool:
    with db() as conn:
        r = conn.execute("DELETE FROM schedules WHERE id=%s AND business_id=%s RETURNING id",
                         (schedule_id, business_id)).fetchone()
        conn.commit()
    return bool(r)


def tick(quiet: bool = True) -> int:
    """Enqueue every due schedule, advancing its next_run_at. Returns the count enqueued.
    Atomic claim + enqueue-dedup make this safe to call from multiple processes."""
    from .api import jobs
    with db() as conn:
        due = conn.execute(
            "UPDATE schedules SET last_run_at=now(), "
            "next_run_at = now() + make_interval(hours => interval_hours) "
            "WHERE enabled AND next_run_at <= now() "
            "RETURNING business_id, job_type"
        ).fetchall()
        conn.commit()
    enq = 0
    for d in due:
        try:
            jid, _active = jobs.enqueue(d["business_id"], d["job_type"])
            if jid:
                enq += 1
        except Exception as e:  # noqa: BLE001 -- one bad schedule must not stop the rest
            log.warning("schedule enqueue failed (%s/%s): %s", d["business_id"], d["job_type"], e)
    enq += catch_up_missed_audits(quiet=quiet)
    if enq and not quiet:
        log.info("scheduler tick enqueued %d job(s)", enq)
    return enq


def _truthy(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() not in ("0", "", "false", "no", "off")


def catch_up_missed_audits(quiet: bool = True) -> int:
    """Phase 2.7: queue a full audit (the 'cycle' job) for every business whose scheduled audit was
    MISSED -- a failed run, downtime, or a fast-only signup that has never had a full audit (whose
    first cycle would otherwise wait a whole interval). A business qualifies when it has an enabled
    cycle schedule, no completed full audit within that interval (+10%), no audit/cycle job queued
    or running, and no full audit STARTED in the last AUDIT_CATCHUP_RETRY_HOURS (so a failing audit
    is retried at that pace, not in a loop). Costs a full audit each -> off unless
    AUDIT_CATCHUP_ENABLED=1."""
    if not _truthy("AUDIT_CATCHUP_ENABLED"):
        return 0
    try:
        retry_h = max(1, int(os.getenv("AUDIT_CATCHUP_RETRY_HOURS", "6")))
    except ValueError:
        retry_h = 6
    from .api import jobs
    with db() as conn:
        due = conn.execute(
            "SELECT s.business_id, s.interval_hours FROM schedules s "
            "WHERE s.enabled AND s.job_type='cycle' "
            "AND NOT EXISTS (SELECT 1 FROM audit_runs r WHERE r.business_id=s.business_id "
            "  AND r.kind='ai_audit' AND COALESCE(r.mode,'full')<>'fast' AND r.status='complete' "
            "  AND r.finished_at > now() - make_interval(hours => (s.interval_hours * 1.1)::int)) "
            "AND NOT EXISTS (SELECT 1 FROM audit_runs r WHERE r.business_id=s.business_id "
            "  AND COALESCE(r.mode,'full')<>'fast' AND r.started_at > now() - make_interval(hours => %s)) "
            "AND NOT EXISTS (SELECT 1 FROM api_jobs j WHERE j.business_id=s.business_id "
            "  AND j.job_type IN ('cycle','audit') AND j.status IN ('queued','running'))",
            (retry_h,)).fetchall()
    n = 0
    for d in due:
        try:
            jid, _active = jobs.enqueue(d["business_id"], "cycle")
        except Exception as e:  # noqa: BLE001 -- one business must not stop the rest
            log.warning("missed-audit catch-up failed for business %s: %s", d["business_id"], e)
            continue
        if jid:
            n += 1
            with db() as conn:   # the catch-up IS this interval's audit: restart the clock from now
                conn.execute("UPDATE schedules SET last_run_at=now(), "
                             "next_run_at = now() + make_interval(hours => interval_hours) "
                             "WHERE business_id=%s AND job_type='cycle'", (d["business_id"],))
                conn.commit()
            if not quiet:
                log.info("catch-up: queued the missed full audit for business %s", d["business_id"])
    return n


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    ap = argparse.ArgumentParser(description="Recurring-job scheduler")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick")
    s = sub.add_parser("set")
    s.add_argument("--business-id", type=int, required=True)
    s.add_argument("--job", required=True)
    s.add_argument("--hours", type=int, required=True)
    s.add_argument("--disabled", action="store_true")
    args = ap.parse_args()
    if args.cmd == "tick":
        print(f"enqueued {tick(quiet=False)} job(s)")
    elif args.cmd == "set":
        print(upsert_schedule(args.business_id, args.job, args.hours, enabled=not args.disabled))


if __name__ == "__main__":  # pragma: no cover
    main()
