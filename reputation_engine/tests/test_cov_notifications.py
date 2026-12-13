"""Coverage tests for rep_engine.notifications -- no network, no DB, no keys.

The module-level ``db`` is replaced with a SQL-substring-routed fake connection. Function-local imports
(audit_runs, email_service, webhooks, competitor) are patched on their source modules by string path.
"""
from __future__ import annotations

import pytest

from rep_engine import notifications as nt


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
class Cur:
    def __init__(self, rows=None):
        self._rows = rows if rows is not None else []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    """routes: ordered list of (substring, rows). First substring found in the SQL wins."""

    def __init__(self, routes=None):
        self.routes = routes or []
        self.executed = []
        self.commits = 0

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        for sub, rows in self.routes:
            if sub in sql:
                return Cur(rows)
        return Cur([])

    def commit(self):
        self.commits += 1


class FakeDb:
    def __init__(self, routes=None):
        self.conn = FakeConn(routes)

    def __call__(self):
        return self

    def __enter__(self):
        return self.conn

    def __exit__(self, *a):
        return False


# ---------------------------------------------------------------------------
# _recipients
# ---------------------------------------------------------------------------
def test_recipients_filters_empty_emails():
    conn = FakeConn([("SELECT DISTINCT email", [{"email": "a@x.test"}, {"email": None}, {"email": ""},
                                                {"email": "b@x.test"}])])
    assert nt._recipients(conn, 5) == ["a@x.test", "b@x.test"]
    assert conn.executed[0][1] == (5, 5)


# ---------------------------------------------------------------------------
# notify
# ---------------------------------------------------------------------------
class NotifyHarness:
    def __init__(self, monkeypatch, routes, enabled=True, send_error=None, hook_error=None):
        self.db = FakeDb(routes)
        self.sent = []
        self.enabled_calls = 0
        self.emitted = []
        monkeypatch.setattr(nt, "db", self.db)

        def fake_enabled():
            self.enabled_calls += 1
            return enabled

        def fake_send(to, subject, body):
            if send_error:
                raise send_error
            self.sent.append((to, subject, body))

        def fake_emit(business_id, event, payload):
            if hook_error:
                raise hook_error
            self.emitted.append((business_id, event, payload))

        monkeypatch.setattr("rep_engine.email_service.enabled", fake_enabled)
        monkeypatch.setattr("rep_engine.email_service.send_email", fake_send)
        monkeypatch.setattr("rep_engine.webhooks.emit", fake_emit)


def test_notify_duplicate_returns_none(monkeypatch):
    h = NotifyHarness(monkeypatch, [("INSERT INTO notifications", [])])
    assert nt.notify(1, "k", "T", dedup_key="d") is None
    assert h.db.conn.commits == 0
    assert h.sent == [] and h.emitted == []


def test_notify_business_wide_emails_all_recipients(monkeypatch):
    h = NotifyHarness(monkeypatch, [
        ("INSERT INTO notifications", [{"id": 11}]),
        ("SELECT DISTINCT email", [{"email": "a@x.test"}, {"email": "b@x.test"}]),
    ])
    out = nt.notify(3, "score_drop", "Title", "", severity="warning", dedup_key="dk")
    assert out == 11
    assert h.sent == [("a@x.test", "[Reputation] Title", "Title"),
                      ("b@x.test", "[Reputation] Title", "Title")]
    assert h.emitted == [(3, "notification", {"kind": "score_drop", "title": "Title", "severity": "warning"})]
    assert h.db.conn.commits == 1
    sql, params = h.db.conn.executed[0]
    assert "ON CONFLICT (business_id, dedup_key) DO NOTHING" in sql
    assert params == (3, "score_drop", "Title", "", "warning", "dk", None)


def test_notify_body_used_when_given(monkeypatch):
    h = NotifyHarness(monkeypatch, [
        ("INSERT INTO notifications", [{"id": 1}]),
        ("SELECT DISTINCT email", [{"email": "a@x.test"}]),
    ])
    nt.notify(1, "k", "T", "the body")
    assert h.sent == [("a@x.test", "[Reputation] T", "the body")]


def test_notify_email_false_skips_recipients(monkeypatch):
    h = NotifyHarness(monkeypatch, [("INSERT INTO notifications", [{"id": 2}])])
    assert nt.notify(1, "k", "T", email=False) == 2
    assert h.enabled_calls == 0
    assert h.sent == []
    assert not any("DISTINCT email" in s for s, _ in h.db.conn.executed)
    assert h.emitted  # webhook still fans out


def test_notify_user_targets_single_recipient(monkeypatch):
    h = NotifyHarness(monkeypatch, [
        ("INSERT INTO notifications", [{"id": 5}]),
        ("SELECT email FROM users WHERE id", [{"email": "u@x.test"}]),
        ("SELECT DISTINCT email", [{"email": "other@x.test"}]),
    ])
    assert nt.notify(1, "k", "T", user_id=9) == 5
    assert h.sent == [("u@x.test", "[Reputation] T", "T")]
    assert h.db.conn.executed[0][1][-1] == 9


def test_notify_user_missing_or_without_email(monkeypatch):
    h = NotifyHarness(monkeypatch, [("INSERT INTO notifications", [{"id": 5}]),
                                    ("SELECT email FROM users WHERE id", [])])
    assert nt.notify(1, "k", "T", user_id=9) == 5
    assert h.sent == [] and h.enabled_calls == 0
    h2 = NotifyHarness(monkeypatch, [("INSERT INTO notifications", [{"id": 6}]),
                                     ("SELECT email FROM users WHERE id", [{"email": None}])])
    assert nt.notify(1, "k", "T", user_id=9) == 6
    assert h2.sent == []


def test_notify_email_service_disabled(monkeypatch):
    h = NotifyHarness(monkeypatch, [
        ("INSERT INTO notifications", [{"id": 7}]),
        ("SELECT DISTINCT email", [{"email": "a@x.test"}]),
    ], enabled=False)
    assert nt.notify(1, "k", "T") == 7
    assert h.enabled_calls == 1
    assert h.sent == []


def test_notify_email_and_webhook_errors_never_break(monkeypatch):
    NotifyHarness(monkeypatch, [
        ("INSERT INTO notifications", [{"id": 8}]),
        ("SELECT DISTINCT email", [{"email": "a@x.test"}]),
    ], send_error=RuntimeError("smtp down"), hook_error=RuntimeError("hook down"))
    assert nt.notify(1, "k", "T") == 8


def test_notify_user_wrapper_passes_through(monkeypatch):
    seen = {}

    def fake_notify(*a, **kw):
        seen["a"], seen["kw"] = a, kw
        return 99

    monkeypatch.setattr(nt, "notify", fake_notify)
    out = nt.notify_user(2, 7, "kind", "Title", "Body", severity="warning", dedup_key="dk", email=False)
    assert out == 99
    assert seen["a"] == (2, "kind", "Title", "Body")
    assert seen["kw"] == {"severity": "warning", "dedup_key": "dk", "email": False, "user_id": 7}


# ---------------------------------------------------------------------------
# _avg_alignment / _competitor_surges / _regression_causes
# ---------------------------------------------------------------------------
def test_avg_alignment():
    conn = FakeConn([("AVG(goal_alignment)", [{"g": 0.25}])])
    assert nt._avg_alignment(conn, 4) == pytest.approx(0.25)
    assert conn.executed[0][1] == (4,)
    assert nt._avg_alignment(FakeConn([("AVG(goal_alignment)", [{"g": None}])]), 4) is None


def test_competitor_surges_sorted_and_thresholded(monkeypatch):
    trend = {"points": [
        {"competitors": {"A": 0.1, "B": 0.0, "C": 0.5}},
        {"competitors": {"A": 0.3, "B": 0.4, "C": 0.55, "D": 0.1}},
    ]}
    monkeypatch.setattr("rep_engine.competitor.trend", lambda bid: trend)
    out = nt._competitor_surges(1)
    assert [n for n, _ in out] == ["B", "A"]  # C (+0.05) below threshold, D (+0.10) below threshold
    assert out[0][1] == pytest.approx(0.4)
    assert out[1][1] == pytest.approx(0.2)
    # custom threshold lets D in
    out2 = nt._competitor_surges(1, threshold=0.05)
    assert {n for n, _ in out2} == {"A", "B", "C", "D"}


def test_competitor_surges_few_points_none_and_errors(monkeypatch):
    monkeypatch.setattr("rep_engine.competitor.trend", lambda bid: {"points": [{"competitors": {}}]})
    assert nt._competitor_surges(1) == []
    monkeypatch.setattr("rep_engine.competitor.trend", lambda bid: None)
    assert nt._competitor_surges(1) == []

    def boom(bid):
        raise RuntimeError("no data")

    monkeypatch.setattr("rep_engine.competitor.trend", boom)
    assert nt._competitor_surges(1) == []


def test_competitor_surges_handles_missing_competitors_keys(monkeypatch):
    trend = {"points": [{"competitors": None}, {"competitors": {"A": 0.5}}]}
    monkeypatch.setattr("rep_engine.competitor.trend", lambda bid: trend)
    out = nt._competitor_surges(1)
    assert out == [("A", 0.5)]


def test_regression_causes_all_sources(monkeypatch):
    monkeypatch.setattr(nt, "db", FakeDb([
        ("FROM mentions", [{"c": 2}]),
        ("FROM work_orders", [{"c": 3}]),
    ]))
    monkeypatch.setattr(nt, "_competitor_surges", lambda bid: [("Rival", 0.2)])
    causes = nt._regression_causes(1)
    assert causes == ["2 new negative mention(s)", "3 overdue task(s) not yet shipped",
                      "Rival gained visibility (+20pp)"]


def test_regression_causes_none(monkeypatch):
    monkeypatch.setattr(nt, "db", FakeDb([
        ("FROM mentions", [{"c": 0}]),
        ("FROM work_orders", [{"c": 0}]),
    ]))
    monkeypatch.setattr(nt, "_competitor_surges", lambda bid: [])
    assert nt._regression_causes(1) == []


# ---------------------------------------------------------------------------
# check_and_notify
# ---------------------------------------------------------------------------
def _setup_check(monkeypatch, *, runs=(), degraded=None, incidents=(), neg=(), drafts=0, last_draft=None,
                 overdue=0, stalled=0, last_audit=None, align=None, surges=(), causes=(), notify_result=True):
    routes = [
        ("SELECT id, failed_count, failed_engines", [degraded] if degraded else []),
        ("FROM incidents", list(incidents)),
        ("status='new' AND sentiment='negative'", list(neg)),
        ("SELECT COUNT(*) c FROM content_drafts", [{"c": drafts}]),
        ("SELECT MAX(id) m FROM content_drafts", [{"m": last_draft}]),
        ("target_date < CURRENT_DATE", [{"c": overdue}]),
        ("interval '14 days'", [{"c": stalled}]),
        ("SELECT id FROM audit_runs", [last_audit] if last_audit else []),
    ]
    monkeypatch.setattr(nt, "db", FakeDb(routes))
    monkeypatch.setattr("rep_engine.audit_runs.recent_full_runs",
                        lambda conn, bid, limit=2: list(runs))
    align = align or {}
    monkeypatch.setattr(nt, "_avg_alignment", lambda conn, run_id: align.get(run_id))
    monkeypatch.setattr(nt, "_competitor_surges", lambda bid, threshold=0.15: list(surges))
    monkeypatch.setattr(nt, "_regression_causes", lambda bid: list(causes))
    calls = []

    def fake_notify(business_id, kind, title, body="", **kw):
        calls.append({"bid": business_id, "kind": kind, "title": title, "body": body, **kw})
        return notify_result

    monkeypatch.setattr(nt, "notify", fake_notify)
    return calls


def _kinds(calls):
    return [c["kind"] for c in calls]


def test_check_quiet_state_creates_nothing(monkeypatch):
    calls = _setup_check(monkeypatch)
    out = nt.check_and_notify(1)
    assert calls == []
    assert out == {"score_drop": 0, "new_incident": 0, "negative_mention": 0, "drafts_waiting": 0,
                   "degraded_audit": 0, "task_overdue": 0, "cadence_stalled": 0, "audit_ready": 0,
                   "competitor_surge": 0}


def test_check_score_drop_with_causes(monkeypatch):
    calls = _setup_check(monkeypatch, runs=[{"id": 10}, {"id": 9}], align={10: 0.0, 9: 0.8},
                         causes=["c1", "c2"])
    out = nt.check_and_notify(4, quiet=False)
    assert out["score_drop"] == 1
    c = calls[0]
    assert c["kind"] == "score_drop"
    assert c["title"] == "Your AI reputation score dropped to 50/100"
    assert "Down 40 points from 90" in c["body"]
    assert "Likely contributors: c1; c2." in c["body"]
    assert c["severity"] == "warning"
    assert c["dedup_key"] == "score_drop_run_10"


def test_check_score_drop_without_causes(monkeypatch):
    calls = _setup_check(monkeypatch, runs=[{"id": 10}, {"id": 9}], align={10: -1.0, 9: 1.0})
    nt.check_and_notify(1)
    assert "Likely contributors" not in calls[0]["body"]
    assert "Down 100 points from 100" in calls[0]["body"]


def test_check_score_drop_below_threshold_or_missing(monkeypatch):
    calls = _setup_check(monkeypatch, runs=[{"id": 10}, {"id": 9}], align={10: -0.08, 9: 0.0})
    assert nt.check_and_notify(1)["score_drop"] == 0
    assert calls == []
    calls = _setup_check(monkeypatch, runs=[{"id": 10}, {"id": 9}], align={10: 0.5})  # prev None
    assert nt.check_and_notify(1)["score_drop"] == 0
    # only one run -> no comparison at all
    calls = _setup_check(monkeypatch, runs=[{"id": 10}], align={10: 0.0})
    assert nt.check_and_notify(1)["score_drop"] == 0


def test_check_duplicate_notify_does_not_count(monkeypatch):
    _setup_check(monkeypatch, runs=[{"id": 10}, {"id": 9}], align={10: 0.0, 9: 0.8},
                 incidents=[{"id": 1, "severity": "high"}], notify_result=None)
    out = nt.check_and_notify(1)
    assert out["score_drop"] == 0 and out["new_incident"] == 0


def test_check_degraded_audit_lists_engines(monkeypatch):
    calls = _setup_check(monkeypatch, degraded={"id": 5, "failed_count": 3,
                                                "failed_engines": ["openai", "gemini"]})
    out = nt.check_and_notify(1)
    assert out["degraded_audit"] == 1
    c = calls[0]
    assert c["kind"] == "degraded_audit"
    assert "3 answer(s) failed (openai, gemini was unavailable)" in c["body"]
    assert c["email"] is False
    assert c["dedup_key"] == "degraded_run_5"


def test_check_degraded_audit_without_engine_list(monkeypatch):
    calls = _setup_check(monkeypatch, degraded={"id": 6, "failed_count": 1, "failed_engines": None})
    nt.check_and_notify(1)
    assert "one or more AI engines was unavailable" in calls[0]["body"]


def test_check_incidents(monkeypatch):
    calls = _setup_check(monkeypatch, incidents=[{"id": 1, "severity": "high"}, {"id": 2, "severity": "low"}])
    out = nt.check_and_notify(1)
    assert out["new_incident"] == 2
    assert _kinds(calls) == ["new_incident", "new_incident"]
    assert calls[0]["severity"] == "critical"
    assert calls[0]["dedup_key"] == "incident_1"
    assert "Incident #1 (severity high)" in calls[0]["body"]


def test_check_negative_mentions_truncate_and_default_body(monkeypatch):
    calls = _setup_check(monkeypatch, neg=[{"id": 7, "title": "x" * 300}, {"id": 8, "title": None}])
    out = nt.check_and_notify(1)
    assert out["negative_mention"] == 2
    assert len(calls[0]["body"]) == 180
    assert calls[0]["dedup_key"] == "mention_7"
    assert calls[1]["body"] == "A new negative mention was captured."
    assert calls[0]["email"] is False


def test_check_drafts_waiting(monkeypatch):
    calls = _setup_check(monkeypatch, drafts=3, last_draft=42)
    out = nt.check_and_notify(1)
    assert out["drafts_waiting"] == 1
    assert calls[0]["title"] == "3 content draft(s) waiting for review"
    assert calls[0]["dedup_key"] == "drafts_waiting_42"


def test_check_sla_and_audit_ready(monkeypatch):
    calls = _setup_check(monkeypatch, overdue=2, stalled=4, last_audit={"id": 77})
    out = nt.check_and_notify(9)
    assert out["task_overdue"] == 1 and out["cadence_stalled"] == 1 and out["audit_ready"] == 1
    by = {c["kind"]: c for c in calls}
    assert by["task_overdue"]["title"] == "2 task(s) are past due"
    assert by["task_overdue"]["dedup_key"].startswith("task_overdue_9_")
    assert by["task_overdue"]["email"] is False
    assert by["cadence_stalled"]["title"] == "4 task(s) have stalled"
    assert by["cadence_stalled"]["dedup_key"].startswith("cadence_stalled_9_")
    assert by["audit_ready"]["dedup_key"] == "audit_ready_77"


def test_check_competitor_surge_names_top_three(monkeypatch):
    calls = _setup_check(monkeypatch, surges=[("A", 0.2), ("B", 0.3), ("C", 0.16), ("D", 0.5)])
    out = nt.check_and_notify(2)
    assert out["competitor_surge"] == 1
    body = calls[0]["body"]
    assert "A (+20pp), B (+30pp), C (+16pp)" in body
    assert "D (" not in body
    assert calls[0]["dedup_key"].startswith("competitor_surge_2_")


# ---------------------------------------------------------------------------
# list / unread / mark
# ---------------------------------------------------------------------------
def test_list_notifications_default(monkeypatch):
    fake = FakeDb([("FROM notifications", [{"id": 2, "kind": "k"}, {"id": 1, "kind": "j"}])])
    monkeypatch.setattr(nt, "db", fake)
    out = nt.list_notifications(1)
    assert out == [{"id": 2, "kind": "k"}, {"id": 1, "kind": "j"}]
    sql, params = fake.conn.executed[0]
    assert "WHERE business_id=%s ORDER BY id DESC LIMIT %s" in sql
    assert params == (1, 50)


def test_list_notifications_user_and_unread(monkeypatch):
    fake = FakeDb([("FROM notifications", [])])
    monkeypatch.setattr(nt, "db", fake)
    assert nt.list_notifications(1, unread_only=True, limit=5, for_user_id=8) == []
    sql, params = fake.conn.executed[0]
    assert "(user_id IS NULL OR user_id=%s)" in sql
    assert "AND NOT read" in sql
    assert params == (1, 8, 5)


def test_unread_count(monkeypatch):
    fake = FakeDb([("SELECT COUNT(*) c FROM notifications", [{"c": 4}])])
    monkeypatch.setattr(nt, "db", fake)
    assert nt.unread_count(1) == 4
    assert fake.conn.executed[0][1] == (1,)
    assert nt.unread_count(1, for_user_id=3) == 4
    sql, params = fake.conn.executed[1]
    assert "user_id IS NULL OR user_id=%s" in sql
    assert params == (1, 3)


def test_mark_read(monkeypatch):
    fake = FakeDb([("UPDATE notifications SET read=TRUE WHERE id", [{"id": 3}])])
    monkeypatch.setattr(nt, "db", fake)
    assert nt.mark_read(1, 3) is True
    assert fake.conn.executed[0][1] == (3, 1)
    assert fake.conn.commits == 1
    monkeypatch.setattr(nt, "db", FakeDb([("UPDATE notifications SET read=TRUE WHERE id", [])]))
    assert nt.mark_read(1, 99) is False


def test_mark_all_read(monkeypatch):
    fake = FakeDb([("UPDATE notifications SET read=TRUE WHERE business_id", [{"id": 1}, {"id": 2}])])
    monkeypatch.setattr(nt, "db", fake)
    assert nt.mark_all_read(1) == 2
    assert fake.conn.commits == 1
    monkeypatch.setattr(nt, "db", FakeDb([]))
    assert nt.mark_all_read(1) == 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def test_main_check_prints_counts(monkeypatch, capsys):
    seen = {}

    def fake_check(bid, quiet=True):
        seen["bid"], seen["quiet"] = bid, quiet
        return {"score_drop": 1}

    monkeypatch.setattr(nt, "check_and_notify", fake_check)
    monkeypatch.setattr("sys.argv", ["notifications", "check", "--business-id", "3"])
    nt.main()
    assert seen == {"bid": 3, "quiet": False}
    assert "{'score_drop': 1}" in capsys.readouterr().out


def test_main_requires_command(monkeypatch):
    monkeypatch.setattr("sys.argv", ["notifications"])
    with pytest.raises(SystemExit):
        nt.main()
