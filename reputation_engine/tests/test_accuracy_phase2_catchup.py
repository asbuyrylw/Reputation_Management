"""Phase 2.7: a missed scheduled audit (failed run, downtime, fast-only signup) is caught up."""

from __future__ import annotations

from conftest import requires_db


def _biz_with_cycle(conn):
    bid = conn.execute("INSERT INTO businesses (name, domain) VALUES ('Acme','a.com') RETURNING id").fetchone()["id"]
    conn.execute("INSERT INTO schedules (business_id, job_type, interval_hours, enabled, next_run_at) "
                 "VALUES (%s,'cycle',720,TRUE, now() + interval '20 days')", (bid,))
    conn.commit()
    return bid


def _patch_enqueue(monkeypatch):
    from rep_engine.api import jobs
    calls = []
    monkeypatch.setattr(jobs, "enqueue", lambda bid, jt, **k: (calls.append((bid, jt)) or (len(calls), None)))
    return calls


@requires_db
def test_off_by_default(fresh_schema, monkeypatch):
    from rep_engine import scheduler
    _biz_with_cycle(fresh_schema)
    calls = _patch_enqueue(monkeypatch)
    monkeypatch.delenv("AUDIT_CATCHUP_ENABLED", raising=False)
    assert scheduler.catch_up_missed_audits() == 0 and calls == []


@requires_db
def test_never_audited_business_gets_its_first_full_audit_now(fresh_schema, monkeypatch):
    from rep_engine import scheduler
    conn = fresh_schema
    bid = _biz_with_cycle(conn)
    # a fast first-look audit doesn't count as the full audit
    conn.execute("INSERT INTO audit_runs (business_id, started_at, finished_at, status, mode) "
                 "VALUES (%s, now() - interval '1 day', now() - interval '1 day', 'complete', 'fast')", (bid,))
    conn.commit()
    calls = _patch_enqueue(monkeypatch)
    monkeypatch.setenv("AUDIT_CATCHUP_ENABLED", "1")
    assert scheduler.catch_up_missed_audits() == 1 and calls == [(bid, "cycle")]
    nxt = conn.execute("SELECT next_run_at > now() + interval '29 days' AS ok FROM schedules "
                       "WHERE business_id=%s AND job_type='cycle'", (bid,)).fetchone()
    assert nxt["ok"]   # the catch-up restarts the interval clock


@requires_db
def test_recent_complete_audit_running_job_or_recent_attempt_blocks_catch_up(fresh_schema, monkeypatch):
    from rep_engine import scheduler
    conn = fresh_schema
    monkeypatch.setenv("AUDIT_CATCHUP_ENABLED", "1")
    calls = _patch_enqueue(monkeypatch)

    fresh = _biz_with_cycle(conn)
    conn.execute("INSERT INTO audit_runs (business_id, started_at, finished_at, status) "
                 "VALUES (%s, now() - interval '10 days', now() - interval '10 days', 'complete')", (fresh,))
    queued = _biz_with_cycle(conn)
    conn.execute("INSERT INTO api_jobs (business_id, job_type, status) VALUES (%s,'cycle','queued')", (queued,))
    retrying = _biz_with_cycle(conn)   # its audit failed 2 hours ago -> wait for the retry window
    conn.execute("INSERT INTO audit_runs (business_id, started_at, status) "
                 "VALUES (%s, now() - interval '2 hours', 'failed')", (retrying,))
    overdue = _biz_with_cycle(conn)    # last full audit 40 days ago, last attempt failed 8 hours ago
    conn.execute("INSERT INTO audit_runs (business_id, started_at, finished_at, status) "
                 "VALUES (%s, now() - interval '40 days', now() - interval '40 days', 'complete')", (overdue,))
    conn.execute("INSERT INTO audit_runs (business_id, started_at, status) "
                 "VALUES (%s, now() - interval '8 hours', 'failed')", (overdue,))
    conn.commit()

    assert scheduler.catch_up_missed_audits() == 1 and calls == [(overdue, "cycle")]
