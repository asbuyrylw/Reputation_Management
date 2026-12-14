"""Phase 3 (accurate timeline): a fitted pace over every measurement, a range from its uncertainty,
no date on a measured stall, and a projection tied to whether planned content actually ships."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from conftest import requires_db

from rep_engine import trend_fit as tf


# ---------------------------------------------------------------- pure: trend_fit
def test_fit_uses_every_point_not_just_the_ends():
    # ends alone say flat (0.1 -> 0.1); the middle points show a rise then a dip -- a two-point
    # slope would read exactly 0, the fit sees the actual shape
    pts = [(0, 0.10, 0.02), (30, 0.20, 0.02), (60, 0.30, 0.02), (90, 0.10, 0.02)]
    tr = tf.fit_trend(pts, min_span_days=14, point_sd_floor=0.01)
    assert tr is not None and tr.n == 4
    assert tr.slope != 0.0


def test_fit_recovers_a_steady_pace():
    pts = [(d, 0.1 + 0.01 * d / 3, 0.01) for d in (0, 30, 60, 90)]   # +0.1 per 30 days
    tr = tf.fit_trend(pts, min_span_days=14, point_sd_floor=0.005)
    assert tr.slope == pytest.approx(0.1, abs=1e-6)
    assert tr.se < 0.02


def test_fit_refuses_points_too_close_together():
    assert tf.fit_trend([(0, 0.1, None), (2, 0.3, None)], min_span_days=14, point_sd_floor=0.03) is None
    assert tf.fit_trend([(0, 0.1, None)], min_span_days=14, point_sd_floor=0.03) is None


def test_noisy_points_move_the_fit_less():
    clean = [(0, 0.0, 0.01), (30, 0.1, 0.01), (60, 0.2, 0.01)]
    noisy_outlier = clean + [(45, 0.9, 1.0)]          # wildly off but declared very noisy
    a = tf.fit_trend(clean, min_span_days=14, point_sd_floor=0.001)
    b = tf.fit_trend(noisy_outlier, min_span_days=14, point_sd_floor=0.001)
    assert b.slope == pytest.approx(a.slope, abs=0.01)


def test_blend_weights_by_certainty():
    mu, sd, w = tf.blend(0.10, 0.075, None, None)
    assert (mu, w) == (0.10, 0.0)
    mu, sd, w = tf.blend(0.10, 0.075, 0.30, 0.001)    # a very certain measurement takes over
    assert mu == pytest.approx(0.30, abs=0.001) and w > 0.99
    mu, sd, w = tf.blend(0.10, 0.075, 0.30, 1.0)      # a very uncertain one barely moves it
    assert mu == pytest.approx(0.10, abs=0.01) and w < 0.01


def test_range_comes_from_uncertainty_and_can_be_open_ended():
    tight = tf.project(0.2, 0.1, 0.01, months_cap=36)
    assert tight["optimistic"]["months"] < tight["expected"]["months"] < tight["conservative"]["months"]
    wide = tf.project(0.2, 0.1, 0.2, months_cap=36)       # slow end of the range is not moving
    assert wide["conservative"]["open_ended"] is True and wide["conservative"]["target_date"] is None
    assert wide["expected"]["months"] == pytest.approx(2.0)


def test_stall_needs_a_clearly_non_positive_pace():
    flat = tf.Trend(slope=-0.01, se=0.002, n=4, span_days=90, start=0, current=0, last_raw=0)
    unclear = tf.Trend(slope=-0.01, se=0.05, n=2, span_days=30, start=0, current=0, last_raw=0)
    assert tf.is_stalled(flat) is True
    assert tf.is_stalled(unclear) is False
    assert tf.is_stalled(None) is False


def test_confidence_needs_points_weight_and_a_tight_range():
    assert tf.confidence(0.1, 0.02, 0.8, 4) == "high"
    assert tf.confidence(0.1, 0.02, 0.8, 2) == "medium"       # 2 points can't be high
    assert tf.confidence(0.1, 0.02, 0.1, 4) == "low"          # mostly assumption
    assert tf.confidence(0.1, 0.09, 0.8, 4) == "low"          # range too wide


# ---------------------------------------------------------------- DB: AI timeline
def _biz(conn):
    r = conn.execute(
        "INSERT INTO businesses (name, domain, goal, contested_terms, geo) "
        "VALUES ('Acme','a.com','win','','Dayton OH') RETURNING id").fetchone()
    conn.commit()
    return r["id"]


def _run(conn, bid, when, gas):
    rid = conn.execute(
        "INSERT INTO audit_runs (business_id, finished_at, status) VALUES (%s,%s,'complete') RETURNING id",
        (bid, when)).fetchone()["id"]
    for i, ga in enumerate(gas):
        conn.execute(
            "INSERT INTO answers (run_id,business_id,engine,prompt,answer_text,goal_alignment,"
            "mentions_contested,failed) VALUES (%s,%s,'e',%s,'t',%s,false,false)",
            (rid, bid, f"p{i}", ga))
    conn.commit()
    return rid


@requires_db
def test_measured_stall_gives_no_date(fresh_schema):
    from rep_engine import timeline_estimator as te
    bid = _biz(fresh_schema)
    for k, ga in enumerate([0.30, 0.25, 0.20, 0.15]):          # steadily falling over 90 days
        _run(fresh_schema, bid, datetime.now() - timedelta(days=90 - 30 * k), [ga, ga + 0.01, ga - 0.01])
    out = te.estimate(bid, quiet=True)
    assert out["on_track"] is False
    assert "Not on track" in out["status"]
    assert all(w["target_date"] is None for w in out["projection"].values())
    assert out["confidence"] == "low"


@requires_db
def test_steady_history_gives_a_confident_measured_date(fresh_schema):
    from rep_engine import timeline_estimator as te
    bid = _biz(fresh_schema)
    for k, ga in enumerate([0.10, 0.15, 0.20, 0.25]):          # +0.05 per 30 days, 4 audits
        _run(fresh_schema, bid, datetime.now() - timedelta(days=90 - 30 * k), [ga, ga + 0.01, ga - 0.01])
    out = te.estimate(bid, quiet=True)
    assert out["on_track"] is True
    assert out["measured_weight"] > 0.5
    assert out["start_alignment"] == pytest.approx(0.10, abs=0.01)
    assert out["as_of"] == date.today().isoformat()
    p = out["projection"]
    assert p["optimistic"]["months"] < p["expected"]["months"]
    assert p["conservative"]["months"] is None or p["conservative"]["months"] > p["expected"]["months"]


def _wo(conn, bid, cap, status, due):
    conn.execute("INSERT INTO work_orders (business_id, capability, status, target_date) "
                 "VALUES (%s,%s,%s,%s)", (bid, cap, status, due))


@requires_db
def test_throughput_counts_shipped_against_planned_dates(fresh_schema):
    from rep_engine import timeline_estimator as te
    bid = _biz(fresh_schema)
    today = date.today()
    for k in range(6):                                          # 6 content pieces were due
        _wo(fresh_schema, bid, "content_writing", "done" if k < 2 else "todo", today - timedelta(weeks=6 - k))
    _wo(fresh_schema, bid, "content_writing", "todo", today + timedelta(weeks=4))   # not due yet
    _wo(fresh_schema, bid, "content_writing", "canceled", today - timedelta(weeks=8))
    fresh_schema.commit()
    thr = te._throughput(fresh_schema, bid, today=today)
    assert (thr["due"], thr["shipped"]) == (6, 2)
    assert thr["multiplier"] == pytest.approx(2 / 6, abs=0.001)
    assert thr["slip_weeks"] == 4                               # oldest owed piece was due 4 weeks ago


@requires_db
def test_unshipped_plan_slows_the_baseline_date_and_is_flagged(fresh_schema):
    from rep_engine import timeline_estimator as te
    on_time, behind = _biz(fresh_schema), _biz(fresh_schema)
    today = date.today()
    for bid, shipped in ((on_time, 4), (behind, 0)):
        _run(fresh_schema, bid, datetime.now(), [0.1, 0.1])
        for k in range(4):
            _wo(fresh_schema, bid, "content_writing", "done" if k < shipped else "todo",
                today - timedelta(weeks=5 - k))
    fresh_schema.commit()
    a, b = te.estimate(on_time, quiet=True), te.estimate(behind, quiet=True)
    assert b["projection"]["expected"]["months"] > a["projection"]["expected"]["months"]
    assert b["on_track"] is False and "Behind plan" in b["status"]
    assert a["slip_weeks"] == 0


# ---------------------------------------------------------------- DB: local SEO goal
def _local_check(conn, bid, run_id, when, on_page_one: list[bool]):
    for i, hit in enumerate(on_page_one):
        conn.execute("INSERT INTO local_rankings (business_id, run_id, query, is_subject, on_page_one, created_at) "
                     "VALUES (%s,%s,%s,true,%s,%s)", (bid, run_id, f"q{i}", hit, when))
    conn.commit()


@requires_db
def test_local_measured_stall_is_not_hidden_by_the_cold_start_date(fresh_schema, monkeypatch):
    from rep_engine import local_seo as ls
    from rep_engine import local_seo_goals as lsg
    bid = _biz(fresh_schema)
    # page-one share falls 80% -> 50% -> 20% across three checks, 10 queries each (a drop that
    # small samples cannot explain; 50 -> 40 -> 30 on 10 queries is honestly "unclear", not a stall)
    for k, hits in enumerate([8, 5, 2]):
        _local_check(fresh_schema, bid, 9000 + k, datetime.now() - timedelta(days=60 - 30 * k),
                     [i < hits for i in range(10)])
    monkeypatch.setattr(ls, "latest", lambda b: {"summary": {"page_one_rate": 0.2}, "queries": []})
    out = lsg.estimate(bid, quiet=True)
    assert out["on_track"] is False
    assert all(w["target_date"] is None for w in out["projection"].values())
    assert out["checks"] == 3 and out["start_page_one_rate"] == pytest.approx(0.8)


@requires_db
def test_local_conservative_date_respects_the_cap(fresh_schema, monkeypatch):
    from rep_engine import local_seo as ls
    from rep_engine import local_seo_goals as lsg
    bid = _biz(fresh_schema)
    monkeypatch.setattr(ls, "latest", lambda b: {"summary": {"page_one_rate": 0.0}, "queries": []})
    out = lsg.estimate(bid, quiet=True)
    for w in out["projection"].values():
        assert w["months"] is None or w["months"] <= lsg.LOCAL_SEO_MONTHS_CAP


# ---------------------------------------------------------------- advisor on a stalled timeline
@requires_db
def test_advisor_shows_no_weeks_saved_when_the_timeline_has_no_date(fresh_schema):
    from rep_engine import acceleration_advisor as aa
    bid = _biz(fresh_schema)
    for k, ga in enumerate([0.30, 0.25, 0.20, 0.15]):
        _run(fresh_schema, bid, datetime.now() - timedelta(days=90 - 30 * k), [ga, ga + 0.01, ga - 0.01])
    adv = aa.advise(bid, quiet=True)
    assert adv["baseline_expected_window"]["target_date"] is None
    assert all(lv["weeks_saved_range"] is None for lv in adv["levers_ranked_by_impact"])
    w = adv["scenarios"]["aggressive_lift"]["window"]
    assert w["target_date"] is not None and w["months"] <= aa.te.TIMELINE_MONTHS_CAP
    weeks = [lv["window_with_range"]["high_effort"]["weeks"] for lv in adv["levers_ranked_by_impact"]]
    assert weeks == sorted(weeks)                               # fastest finish first


@requires_db
def test_local_flat_at_zero_for_many_checks_gives_no_cap_date(fresh_schema, monkeypatch):
    # the production case (2026-12-14): 0% on page 1 across many checks used to show the 18-month
    # cap as an "on track" date
    from rep_engine import local_seo as ls
    from rep_engine import local_seo_goals as lsg
    bid = _biz(fresh_schema)
    for k in range(12):
        _local_check(fresh_schema, bid, 9100 + k, datetime.now() - timedelta(days=170 - 15 * k),
                     [False] * 10)
    monkeypatch.setattr(ls, "latest", lambda b: {"summary": {"page_one_rate": 0.0}, "queries": []})
    out = lsg.estimate(bid, quiet=True)
    assert out["on_track"] is False
    assert "months away" in out["status"]
    assert all(w["target_date"] is None for w in out["projection"].values())


def test_beyond_cap_only_when_measured():
    capped = {"expected": {"capped": True, "open_ended": False}}
    assert tf.beyond_cap(capped, 0.9) is True
    assert tf.beyond_cap(capped, 0.2) is False          # mostly assumption: keep the 'or later' date
    assert tf.beyond_cap({"expected": {"capped": False}}, 0.9) is False
