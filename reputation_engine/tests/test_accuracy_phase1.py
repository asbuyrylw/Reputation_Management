"""Regression tests for the 2026-12 accuracy review, phase 1 (quick fixes).

Each test pins one confirmed defect so it can't come back:
  - ROI horizon used /100 instead of the 50-points-per-goal_alignment factor (2x optimistic)
  - the "write a review" link put a numeric CID into Google's placeid parameter (broken page)
  - approved-but-unpublished rich media counted as published in content impact
  - ETAs: no cap on the AI timeline, conservative local date past its cap, a stall still got a date,
    and two audits days apart produced a 30x-inflated "measured" pace
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta

import pytest
from conftest import requires_db


# ---------------------------------------------------------------------------- fakes for db()
class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Conn:
    def __init__(self, answers):
        self._answers = list(answers)

    def execute(self, *_a, **_k):
        return _Rows(self._answers.pop(0) if self._answers else [])


def _fake_db(answers):
    @contextlib.contextmanager
    def _db():
        yield _Conn(answers)
    return _db


# ---------------------------------------------------------------------------- ROI horizon
def test_roi_horizon_converts_points_with_50_not_100(monkeypatch):
    from rep_engine import roi_predictor as roi
    monkeypatch.setattr(roi, "learned_lever_weights", lambda _b: {})
    monkeypatch.setattr(roi, "cross_client_priors", lambda: {})
    monkeypatch.setattr(roi, "learned_baseline", lambda _b: (0.02, "medium"))
    # tasks query, then the current-score query (no run yet)
    monkeypatch.setattr(roi, "db", _fake_db([[{"capability": "content_writing", "n": 5}], []]))
    out = roi.predict_plan(1)
    pts = out["predicted_points"]
    assert pts > 0
    expected = max(2, round((pts / 50.0) / 0.02 * 4.3))
    assert out["horizon_weeks"] == expected
    # the old /100 maths would have promised roughly half the time
    assert out["horizon_weeks"] > round((pts / 100.0) / 0.02 * 4.3)


# ---------------------------------------------------------------------------- review link
def _review_link(monkeypatch, ident):
    from rep_engine import review_requests as rr
    monkeypatch.setattr(rr, "db", _fake_db([[{"name": "Acme Plumbing", "geo": "Dayton OH"}]]))
    monkeypatch.setattr(rr, "_latest_place", lambda _b: {"cid": ident, "place_name": "Acme"})
    return rr.review_link(1)


def test_review_link_uses_writereview_only_for_a_place_id(monkeypatch):
    out = _review_link(monkeypatch, "ChIJabc123")
    assert out["write_review_url"].startswith("https://search.google.com/local/writereview?placeid=ChIJabc123")
    assert out["source"] == "google_place_id"


def test_review_link_never_puts_a_cid_into_placeid(monkeypatch):
    out = _review_link(monkeypatch, "12345678901234567")
    assert "placeid" not in out["write_review_url"]
    assert out["write_review_url"] == "https://www.google.com/maps?cid=12345678901234567"
    assert out["source"] == "google_place_cid"


def test_review_link_falls_back_to_search_without_an_id(monkeypatch):
    out = _review_link(monkeypatch, None)
    assert out["source"] == "search_fallback"
    assert out["write_review_url"].startswith("https://www.google.com/search?q=")


def test_review_request_sms_asks_everyone_for_an_honest_review(monkeypatch):
    from rep_engine import review_requests as rr
    monkeypatch.setattr(rr, "db", _fake_db([[{"name": "Acme"}], [{"name": "Acme", "geo": ""}]]))
    monkeypatch.setattr(rr, "_latest_place", lambda _b: {})
    sms = rr.templates(1)["sms"].lower()
    assert "honest" in sms
    assert "if we earned it" not in sms


# ---------------------------------------------------------------------------- published media
def test_media_counts_as_published_only_when_verifiably_public():
    from rep_engine.content_impact import _media_is_live
    assert _media_is_live({"status": "published"})
    assert not _media_is_live({"status": "approved"})
    assert not _media_is_live({"status": "approved", "meta": None})
    assert _media_is_live({"status": "approved",
                           "meta": {"youtube": {"url": "https://youtu.be/x", "privacy": "public"}}})
    assert not _media_is_live({"status": "approved",
                               "meta": {"youtube": {"url": "https://youtu.be/x", "privacy": "unlisted"}}})
    assert _media_is_live({"status": "approved",
                           "meta": '{"youtube": {"url": "https://youtu.be/x", "privacy": "public"}}'})


# ---------------------------------------------------------------------------- timelines (DB)
def _biz(conn):
    r = conn.execute(
        "INSERT INTO businesses (name, domain, goal, contested_terms, geo) "
        "VALUES ('Acme','a.com','win','','Dayton OH') RETURNING id").fetchone()
    conn.commit()
    return r["id"]


def _run(conn, bid, when, ga, status="complete"):
    rid = conn.execute(
        "INSERT INTO audit_runs (business_id, finished_at, status) VALUES (%s,%s,%s) RETURNING id",
        (bid, when, status)).fetchone()["id"]
    conn.execute(
        "INSERT INTO answers (run_id,business_id,engine,prompt,answer_text,goal_alignment,"
        "mentions_contested,failed) VALUES (%s,%s,'e','p','t',%s,false,false)", (rid, bid, ga))
    conn.commit()
    return rid


@requires_db
def test_timeline_flags_a_measured_stall_as_not_on_track(fresh_schema):
    from rep_engine import timeline_estimator as te
    bid = _biz(fresh_schema)
    _run(fresh_schema, bid, datetime.now() - timedelta(days=40), 0.20)
    _run(fresh_schema, bid, datetime.now(), 0.10)
    out = te.estimate(bid, quiet=True)
    assert out["on_track"] is False
    assert out["status"].startswith("Not on track")


@requires_db
def test_timeline_months_are_capped(fresh_schema, monkeypatch):
    from rep_engine import timeline_estimator as te
    monkeypatch.setattr(te, "TIMELINE_MONTHS_CAP", 6.0)   # a far-off goal must clamp to the cap
    bid = _biz(fresh_schema)
    _run(fresh_schema, bid, datetime.now() - timedelta(days=40), -0.900)
    _run(fresh_schema, bid, datetime.now(), -0.899)
    out = te.estimate(bid, quiet=True)
    for w in out["projection"].values():
        # Phase 3: a window may be open-ended (no date at all) instead of a capped date
        assert w["months"] is None or w["months"] <= te.TIMELINE_MONTHS_CAP
    assert out["projection"]["conservative"]["capped"] is True


@requires_db
def test_audits_days_apart_do_not_count_as_a_measured_pace(fresh_schema):
    from rep_engine import timeline_estimator as te
    bid = _biz(fresh_schema)
    _run(fresh_schema, bid, datetime.now() - timedelta(days=2), 0.10)
    _run(fresh_schema, bid, datetime.now(), 0.30)
    vel = te._observed_velocity(fresh_schema, bid)
    assert vel["monthly_gain"] is None
    assert "days" in vel["basis"]


@requires_db
def test_failed_audit_is_ignored_by_the_trend(fresh_schema):
    from rep_engine import timeline_estimator as te
    bid = _biz(fresh_schema)
    _run(fresh_schema, bid, datetime.now() - timedelta(days=40), 0.10)
    _run(fresh_schema, bid, datetime.now() - timedelta(days=20), -0.90, status="failed")
    _run(fresh_schema, bid, datetime.now(), 0.40)
    vel = te._observed_velocity(fresh_schema, bid)
    assert vel["runs"] == 2                      # the failed run is not part of the series
    assert vel["monthly_gain"] == pytest.approx(0.30 / 40 * 30, abs=0.02)
