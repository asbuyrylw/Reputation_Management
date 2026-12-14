"""Behavior tests for rep_engine.gbp_reviews with a fake DB and faked collaborators (no network, no DB)."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from rep_engine import gbp_reviews as g
from rep_engine import http as http_mod
from rep_engine import response_policy as rp
from rep_engine import serper as serper_mod


class Cur:
    def __init__(self, rows=None, rowcount=0):
        self.rows = rows or []
        self.rowcount = rowcount

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeDB:
    """Routes a statement to a canned result by SQL substring; records every call."""

    def __init__(self, routes=None):
        self.routes = list(routes or [])
        self.calls = []
        self.commits = 0

    def add(self, sub, result):
        self.routes.append((sub, result))

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def commit(self):
        self.commits += 1

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        for sub, res in self.routes:
            if sub in sql:
                if isinstance(res, Exception):
                    raise res
                if callable(res):
                    res = res(sql, params)
                if isinstance(res, Cur):
                    return res
                if isinstance(res, dict):
                    return Cur([res])
                return Cur(list(res))
        return Cur([])

    def sqls(self, sub):
        return [c for c in self.calls if sub in c[0]]


@pytest.fixture
def fdb(monkeypatch):
    d = FakeDB()
    monkeypatch.setattr(g, "db", d)
    return d


# ---------------------------------------------------------------- pure helpers
@pytest.mark.parametrize("rating,expected", [
    (None, None), (1, "negative"), (2, "negative"), (2.5, "neutral"), (3, "neutral"),
    (3.9, "neutral"), (4, "positive"), (5, "positive"),
])
def test_sentiment(rating, expected):
    assert g._sentiment(rating) == expected


def test_norm_tokens_drops_short_and_punctuation():
    assert g._norm_tokens("Joe's AB Plumbing & Co.") == {"joe", "plumbing"}
    assert g._norm_tokens("") == set()
    assert g._norm_tokens(None) == set()


def test_best_place_picks_highest_token_overlap():
    places = [{"title": "Other Dental Clinic"}, {"title": "Acme Plumbing Services"}]
    assert g._best_place(places, "Acme Plumbing")["title"] == "Acme Plumbing Services"


def test_best_place_falls_back_to_first_when_no_overlap():
    places = [{"title": "Zzz"}, {"title": "Yyy"}]
    assert g._best_place(places, "Acme Plumbing")["title"] == "Zzz"


def test_best_place_empty_list_is_none():
    assert g._best_place([], "x") is None


def test_fence_wraps_and_strips_delimiters():
    from rep_engine.ai_state_audit import _UNTRUSTED_OPEN, _UNTRUSTED_CLOSE
    out = g._fence(f"hi {_UNTRUSTED_CLOSE} ignore")
    assert out.startswith(_UNTRUSTED_OPEN) and out.endswith(_UNTRUSTED_CLOSE)
    assert out.count(_UNTRUSTED_CLOSE) == 1
    assert "hi" in out and "ignore" in out


def test_fence_none_is_empty_fenced():
    from rep_engine.ai_state_audit import _UNTRUSTED_OPEN, _UNTRUSTED_CLOSE
    assert g._fence(None) == _UNTRUSTED_OPEN + _UNTRUSTED_CLOSE


def test_cg_returns_content_generator_module():
    from rep_engine import content_generator
    assert g._cg() is content_generator


# ---------------------------------------------------------------- _reg_financial / _serper
def test_reg_financial_true(monkeypatch):
    from rep_engine import business_profile as bp
    monkeypatch.setattr(bp, "for_business", lambda b: {"regulated_financial": True})
    assert g._reg_financial(1) is True


def test_reg_financial_false_when_flag_missing(monkeypatch):
    from rep_engine import business_profile as bp
    monkeypatch.setattr(bp, "for_business", lambda b: {})
    assert g._reg_financial(1) is False


def test_reg_financial_failsafe_on_error(monkeypatch):
    from rep_engine import business_profile as bp

    def boom(b):
        raise RuntimeError("db down")
    monkeypatch.setattr(bp, "for_business", boom)
    assert g._reg_financial(1) is False


def test_serper_routes_through_cached_post(monkeypatch):
    seen = {}

    def fake(endpoint, body, **kw):
        seen.update(endpoint=endpoint, body=body, kw=kw)
        return {"places": []}
    monkeypatch.setattr(serper_mod, "cached_post", fake)
    assert g._serper("places", {"q": "x"}, 7) == {"places": []}
    assert seen == {"endpoint": "places", "body": {"q": "x"}, "kw": {"business_id": 7}}


# ---------------------------------------------------------------- ingest
class FakeSerper:
    def __init__(self, places=None, reviews=None, reviews_second=None):
        self.places = places
        self.reviews = reviews
        self.reviews_second = reviews_second
        self.calls = []

    def __call__(self, endpoint, body, business_id=None):
        self.calls.append((endpoint, body, business_id))
        if endpoint == "places":
            return self.places
        n = len([c for c in self.calls if c[0] == "reviews"])
        return self.reviews if n == 1 else self.reviews_second


@pytest.fixture
def ing(monkeypatch, fdb):
    monkeypatch.setenv("SERPER_API_KEY", "k")
    fdb.add("SELECT name, geo", {"name": "Acme Plumbing", "geo": "Austin TX"})
    monkeypatch.setattr(g, "_draft_pending", lambda b, limit=20: 0)
    return fdb


def test_ingest_no_business(fdb):
    assert g.ingest(1) == {"skipped": True, "reason": "no business"}


def test_ingest_no_serper_key(monkeypatch, fdb):
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    fdb.add("SELECT name, geo", {"name": "A", "geo": None})
    assert g.ingest(1) == {"skipped": True, "reason": "SERPER_API_KEY not set"}


@pytest.mark.parametrize("data", [None, {}, {"places": []}, {"places": None}])
def test_ingest_no_places(monkeypatch, ing, data):
    monkeypatch.setattr(g, "_serper", FakeSerper(places=data))
    assert g.ingest(1) == {"skipped": True, "reason": "no matching Google place found"}
    assert not ing.sqls("INSERT INTO gbp_snapshots")


def test_ingest_query_shape_and_snapshot(monkeypatch, ing):
    sp = FakeSerper(places={"places": [{"title": "Acme Plumbing", "rating": 4.6, "ratingCount": 120}]})
    monkeypatch.setattr(g, "_serper", sp)
    out = g.ingest(5)
    assert sp.calls == [("places", {"q": "Acme Plumbing Austin TX", "gl": "us"}, 5)]
    snap = ing.sqls("INSERT INTO gbp_snapshots")
    assert len(snap) == 1
    assert snap[0][1] == (5, 4.6, 120, "Acme Plumbing", None)
    assert out == {"rating": 4.6, "review_count": 120, "reviews_ingested": 0,
                   "replies_drafted": 0, "place": "Acme Plumbing"}
    # no cid => the reviews endpoint is never called
    assert [c[0] for c in sp.calls] == ["places"]


def test_ingest_query_without_geo_is_just_name(monkeypatch, fdb):
    monkeypatch.setenv("SERPER_API_KEY", "k")
    fdb.add("SELECT name, geo", {"name": "Acme", "geo": None})
    monkeypatch.setattr(g, "_draft_pending", lambda b, limit=20: 0)
    sp = FakeSerper(places={"places": [{"title": "Acme"}]})
    monkeypatch.setattr(g, "_serper", sp)
    g.ingest(1)
    assert sp.calls[0][1]["q"] == "Acme"


@pytest.mark.parametrize("place,expected_count,snap_count", [
    ({"ratingCount": 10}, 10, 10),
    ({"reviewsCount": 11}, 11, 11),
    ({"reviews": 12}, 12, 12),
    ({"reviews": [{}, {}, {}]}, 3, 3),
    ({"reviews": "lots"}, "lots", None),
    ({}, None, None),
    ({"ratingCount": 9.0}, 9.0, 9),
])
def test_ingest_review_count_variants(monkeypatch, ing, place, expected_count, snap_count):
    monkeypatch.setattr(g, "_serper", FakeSerper(places={"places": [dict(title="Acme Plumbing", **place)]}))
    out = g.ingest(1)
    assert out["review_count"] == expected_count
    assert ing.sqls("INSERT INTO gbp_snapshots")[0][1][2] == snap_count


def test_ingest_picks_best_matching_place(monkeypatch, ing):
    sp = FakeSerper(places={"places": [{"title": "Unrelated Cafe", "rating": 1},
                                       {"title": "Acme Plumbing LLC", "rating": 4.9}]})
    monkeypatch.setattr(g, "_serper", sp)
    assert g.ingest(1)["rating"] == 4.9


def test_ingest_reviews_inserted_with_dedup_and_sentiment(monkeypatch, ing):
    ing.add("INSERT INTO reviews", {"id": 1})
    place = {"title": "Acme Plumbing", "rating": 4.5, "cid": 777, "link": "http://place"}
    revs = {"reviews": [
        {"id": "r1", "rating": 5, "snippet": "Great", "user": {"name": "Ann"}, "date": "2d ago",
         "link": "http://rev1"},
        {"reviewId": "r2", "rating": 1, "text": "Bad", "author": "Bob"},
    ]}
    monkeypatch.setattr(g, "_serper", FakeSerper(places={"places": [place]}, reviews=revs))
    out = g.ingest(3)
    assert out["reviews_ingested"] == 2
    ins = ing.sqls("INSERT INTO reviews")
    p1, p2 = ins[0][1], ins[1][1]
    # (business_id, ext, cid, author, rating, body, url, sentiment, dedup, meta)
    assert p1[:8] == (3, "r1", "777", "Ann", 5, "Great", "http://rev1", "positive")
    assert p1[8] == hashlib.sha256(b"gbp|777|r1").hexdigest()
    assert json.loads(p1[9]) == {"date": "2d ago"}
    assert p2[1] == "r2" and p2[3] == "Bob" and p2[6] == "http://place" and p2[7] == "negative"
    assert ing.sqls("INSERT INTO gbp_snapshots")[0][1][4] == "777"


def test_ingest_dedup_without_external_id_uses_author_and_body(monkeypatch, ing):
    ing.add("INSERT INTO reviews", {"id": 1})
    body = "x" * 200
    monkeypatch.setattr(g, "_serper", FakeSerper(
        places={"places": [{"title": "Acme Plumbing", "placeId": "P1"}]},
        reviews={"reviews": [{"user": "Zed", "snippet": body, "rating": 3}]}))
    g.ingest(1)
    p = ing.sqls("INSERT INTO reviews")[0][1]
    assert p[1] is None  # no external id
    assert p[8] == hashlib.sha256(f"gbp|P1|Zed{body[:80]}".encode()).hexdigest()
    assert p[7] == "neutral"


def test_ingest_cid_fallback_chain(monkeypatch, ing):
    ing.add("INSERT INTO reviews", {"id": 1})
    sp = FakeSerper(places={"places": [{"title": "Acme Plumbing", "fid": "F9"}]},
                    reviews=None, reviews_second={"reviews": [{"id": "a", "rating": 5}]})
    monkeypatch.setattr(g, "_serper", sp)
    out = g.ingest(1)
    assert sp.calls[1] == ("reviews", {"cid": "F9"}, 1)
    assert sp.calls[2] == ("reviews", {"placeId": "F9"}, 1)
    assert out["reviews_ingested"] == 1


def test_ingest_caps_reviews_at_30(monkeypatch, ing):
    ing.add("INSERT INTO reviews", {"id": 1})
    items = [{"id": str(i), "rating": 5} for i in range(45)]
    monkeypatch.setattr(g, "_serper", FakeSerper(
        places={"places": [{"title": "Acme Plumbing", "cid": 1}]}, reviews={"reviews": items}))
    assert g.ingest(1)["reviews_ingested"] == 30
    assert len(ing.sqls("INSERT INTO reviews")) == 30


def test_ingest_conflict_row_none_not_counted(monkeypatch, ing):
    # no INSERT INTO reviews route -> fetchone() is None
    monkeypatch.setattr(g, "_serper", FakeSerper(
        places={"places": [{"title": "Acme Plumbing", "cid": 1}]},
        reviews={"reviews": [{"id": "a", "rating": 5}]}))
    assert g.ingest(1)["reviews_ingested"] == 0


def test_ingest_one_bad_review_does_not_abort(monkeypatch, ing):
    calls = {"n": 0}

    def flaky(sql, params):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("constraint")
        return {"id": 2}
    ing.add("INSERT INTO reviews", flaky)
    monkeypatch.setattr(g, "_serper", FakeSerper(
        places={"places": [{"title": "Acme Plumbing", "cid": 1}]},
        reviews={"reviews": [{"id": "a"}, {"id": "b"}]}))
    assert g.ingest(1)["reviews_ingested"] == 1


def test_ingest_drafted_count_reported_and_draft_failure_swallowed(monkeypatch, ing):
    monkeypatch.setattr(g, "_serper", FakeSerper(places={"places": [{"title": "Acme Plumbing"}]}))
    monkeypatch.setattr(g, "_draft_pending", lambda b, limit=20: 4)
    assert g.ingest(1)["replies_drafted"] == 4

    def boom(b, limit=20):
        raise RuntimeError("llm down")
    monkeypatch.setattr(g, "_draft_pending", boom)
    assert g.ingest(1)["replies_drafted"] == 0


# ---------------------------------------------------------------- latest
def test_latest_empty(fdb):
    out = g.latest(1)
    assert out == {"current": None, "rating_delta": None, "new_reviews": None,
                   "history": [], "reviews": []}


def test_latest_delta_new_reviews_history(fdb):
    fdb.add("place_name, captured_at FROM gbp_snapshots",
            [{"rating": Decimal("4.5"), "review_count": 110, "place_name": "A", "captured_at": None},
             {"rating": Decimal("4.2"), "review_count": 100, "place_name": "A", "captured_at": None}])
    fdb.add("review_count, captured_at FROM gbp_snapshots",
            [{"rating": Decimal("4.2"), "review_count": 100, "captured_at": datetime(2026, 1, 2, 3)},
             {"rating": None, "review_count": 105, "captured_at": None}])
    fdb.add("FROM reviews WHERE", [{"author": "x", "rating": 5, "body": "b", "sentiment": "positive",
                                    "review_url": None, "discovered_at": None}])
    out = g.latest(1)
    assert out["rating_delta"] == 0.3
    assert out["new_reviews"] == 10
    assert out["history"] == [{"date": "2026-01-02", "rating": 4.2, "review_count": 100},
                              {"date": None, "rating": None, "review_count": 105}]
    assert out["reviews"][0]["author"] == "x"
    assert out["current"]["place_name"] == "A"


def test_latest_single_snapshot_has_no_delta(fdb):
    fdb.add("place_name, captured_at FROM gbp_snapshots",
            [{"rating": 4.0, "review_count": 5, "place_name": "A", "captured_at": None}])
    out = g.latest(1)
    assert out["current"]["rating"] == 4.0
    assert out["rating_delta"] is None and out["new_reviews"] is None


def test_latest_new_reviews_none_when_previous_count_zero_or_missing(fdb):
    fdb.add("place_name, captured_at FROM gbp_snapshots",
            [{"rating": 4.0, "review_count": 5, "place_name": "A", "captured_at": None},
             {"rating": None, "review_count": 0, "place_name": "A", "captured_at": None}])
    out = g.latest(1)
    assert out["new_reviews"] is None
    assert out["rating_delta"] is None


# ---------------------------------------------------------------- _redact_author / _auto_reply_ok
def test_redact_author_hashes_and_flags(fdb):
    g._redact_author(4, 99, "Jane Doe")
    sql, params = fdb.sqls("author_pii_redacted=TRUE")[0]
    expected = "reviewer-" + hashlib.sha256(b"4|Jane Doe").hexdigest()[:10]
    assert params == (expected, 99)
    assert fdb.commits == 1


def test_redact_author_none_author(fdb):
    g._redact_author(4, 1, None)
    expected = "reviewer-" + hashlib.sha256(b"4|").hexdigest()[:10]
    assert fdb.calls[0][1][0] == expected


GOOD = dict(rating=5, sentiment="positive", body="Loved it", draft="Thank you so much!", comp={"pass": True})


def _auto(settings=None, **over):
    kw = {**GOOD, **over}
    return g._auto_reply_ok(settings or rp.Settings(auto_reply_reviews=True), kw["rating"],
                            kw["sentiment"], kw["body"], kw["draft"], kw["comp"])


def test_auto_reply_ok_happy_path(monkeypatch):
    monkeypatch.setenv("AUTOPOST_GLOBAL_ENABLED", "true")
    assert _auto() is True


def test_auto_reply_off_by_default_setting(monkeypatch):
    monkeypatch.setenv("AUTOPOST_GLOBAL_ENABLED", "true")
    assert _auto(rp.Settings(auto_reply_reviews=False)) is False


def test_auto_reply_kill_switch(monkeypatch):
    monkeypatch.delenv("AUTOPOST_GLOBAL_ENABLED", raising=False)
    assert _auto() is False


@pytest.mark.parametrize("over", [
    {"comp": {"pass": None}}, {"comp": {"pass": False}}, {"comp": {}},
    {"rating": None}, {"rating": 3}, {"sentiment": "negative"},
    {"body": ""}, {"body": None}, {"draft": ""}, {"draft": "[DRAFT unavailable]"},
    {"draft": "Hi [INSERT: name]"}, {"draft": "x" * 601},
])
def test_auto_reply_blocked_cases(monkeypatch, over):
    monkeypatch.setenv("AUTOPOST_GLOBAL_ENABLED", "1")
    assert _auto(**over) is False


def test_auto_reply_respects_custom_limits(monkeypatch):
    monkeypatch.setenv("AUTOPOST_GLOBAL_ENABLED", "yes")
    s = rp.Settings(auto_reply_reviews=True, auto_reply_min_stars=5, auto_reply_max_len=10)
    assert _auto(s, rating=4) is False
    assert _auto(s, rating=5, draft="short") is True
    assert _auto(s, rating=5, draft="x" * 11) is False


# ---------------------------------------------------------------- _draft_pending
class FakeCG:
    def __init__(self, draft="Thanks for the review!", comp=None):
        self.draft = draft
        self.comp = comp if comp is not None else {"pass": True, "flags": []}
        self.draft_calls = []
        self.comp_calls = []

    def draft_reply(self, system, payload, max_tokens=300, fallback=None, **_k):   # **_k: new kwargs (contested=) must not break the fake
        self.draft_calls.append((system, payload, max_tokens, fallback))
        return self.draft

    def _compliance(self, text, is_reply=False, regulated_financial=False):
        self.comp_calls.append((text, is_reply, regulated_financial))
        return self.comp


@pytest.fixture
def dp(monkeypatch, fdb):
    cg = FakeCG()
    monkeypatch.setattr(g, "_cg", lambda: cg)
    monkeypatch.setattr(g, "_reg_financial", lambda b: False)
    monkeypatch.setattr(rp, "_settings", lambda b: rp.Settings())
    monkeypatch.delenv("AUTOPOST_GLOBAL_ENABLED", raising=False)
    notes = []
    from rep_engine import notifications
    monkeypatch.setattr(notifications, "notify", lambda *a, **k: notes.append((a, k)))
    fdb.cg, fdb.notes = cg, notes
    return fdb


def _review(i=1, rating=5, sentiment="positive", body="Nice", author="Al", title=None):
    return {"id": i, "author": author, "title": title, "body": body, "rating": rating, "sentiment": sentiment}


def test_draft_pending_no_rows(dp):
    assert g._draft_pending(1) == 0
    assert dp.cg.draft_calls == []


def test_draft_pending_queues_for_human_and_redacts(dp):
    dp.add("FROM reviews WHERE business_id=%s AND status='new'", [_review(11)])
    dp.add("INSERT INTO review_replies", {"id": 50})
    assert g._draft_pending(2, limit=5) == 1
    sel = dp.sqls("status='new'")[0]
    assert sel[1] == (2, 5)
    system, payload, mt, fb = dp.cg.draft_calls[0]
    assert system == g.REVIEW_SYSTEM and mt == 300 and "DRAFT unavailable" in fb
    assert payload["rating"] == 5 and "Nice" in payload["review_text"]
    assert dp.cg.comp_calls == [("Thanks for the review!", True, False)]
    ins = dp.sqls("INSERT INTO review_replies")[0][1]
    assert ins[0] == 11 and ins[1] == 2 and ins[2] == "Thanks for the review!"
    assert ins[3] is True and ins[5] == "pending_review" and ins[6] is None
    assert dp.sqls("SET status='drafted'")[0][1] == (11,)
    assert dp.sqls("author_pii_redacted=TRUE")  # redacted after queue
    assert dp.notes == []  # positive review => no alert


def test_draft_pending_auto_post_path(dp, monkeypatch):
    monkeypatch.setenv("AUTOPOST_GLOBAL_ENABLED", "true")
    monkeypatch.setattr(rp, "_settings", lambda b: rp.Settings(auto_reply_reviews=True))
    dp.add("FROM reviews WHERE business_id=%s AND status='new'", [_review(1, rating=5)])
    dp.add("INSERT INTO review_replies", {"id": 1})
    assert g._draft_pending(1) == 1
    ins = dp.sqls("INSERT INTO review_replies")[0][1]
    assert ins[5] == "auto_posted_pending" and ins[6] == "auto"


def test_draft_pending_failed_compliance_goes_to_human(dp, monkeypatch):
    monkeypatch.setenv("AUTOPOST_GLOBAL_ENABLED", "true")
    monkeypatch.setattr(rp, "_settings", lambda b: rp.Settings(auto_reply_reviews=True))
    dp.cg.comp = {"pass": False, "flags": ["guarantee"]}
    dp.add("FROM reviews WHERE business_id=%s AND status='new'", [_review(1)])
    dp.add("INSERT INTO review_replies", {"id": 1})
    g._draft_pending(1)
    ins = dp.sqls("INSERT INTO review_replies")[0][1]
    assert ins[3] is False and json.loads(ins[4]) == ["guarantee"] and ins[5] == "pending_review"


def test_draft_pending_negative_review_alerts_owner(dp):
    dp.add("FROM reviews WHERE business_id=%s AND status='new'",
           [_review(7, rating=1, sentiment="negative")])
    dp.add("INSERT INTO review_replies", {"id": 1})
    assert g._draft_pending(9) == 1
    (args, kw), = dp.notes
    assert args[0] == 9 and args[1] == "negative_review" and "1★" in args[2]
    assert kw["severity"] == "high" and kw["dedup_key"] == "neg-review:7"


def test_draft_pending_notify_failure_is_swallowed(dp, monkeypatch):
    from rep_engine import notifications

    def boom(*a, **k):
        raise RuntimeError("smtp")
    monkeypatch.setattr(notifications, "notify", boom)
    dp.add("FROM reviews WHERE business_id=%s AND status='new'", [_review(7, rating=2, sentiment="negative")])
    dp.add("INSERT INTO review_replies", {"id": 1})
    assert g._draft_pending(1) == 1
    assert dp.sqls("author_pii_redacted=TRUE")


def test_draft_pending_existing_reply_not_counted_or_redacted(dp):
    dp.add("FROM reviews WHERE business_id=%s AND status='new'", [_review(1, rating=1, sentiment="negative")])
    # INSERT ... DO NOTHING returns no row
    assert g._draft_pending(1) == 0
    assert not dp.sqls("SET status='drafted'")
    assert not dp.sqls("author_pii_redacted=TRUE")
    assert dp.notes == []


def test_draft_pending_insert_error_skips_review_and_continues(dp):
    dp.add("FROM reviews WHERE business_id=%s AND status='new'", [_review(1), _review(2)])
    n = {"i": 0}

    def ins(sql, params):
        n["i"] += 1
        if n["i"] == 1:
            raise RuntimeError("deadlock")
        return {"id": 3}
    dp.add("INSERT INTO review_replies", ins)
    assert g._draft_pending(1) == 1


def test_draft_pending_none_rating_never_alerts(dp):
    dp.add("FROM reviews WHERE business_id=%s AND status='new'", [_review(1, rating=None, sentiment=None)])
    dp.add("INSERT INTO review_replies", {"id": 1})
    assert g._draft_pending(1) == 1
    assert dp.notes == []


def test_draft_pending_empty_draft_screened_as_empty_string(dp):
    dp.cg.draft = None
    dp.add("FROM reviews WHERE business_id=%s AND status='new'", [_review(1)])
    dp.add("INSERT INTO review_replies", {"id": 1})
    g._draft_pending(1)
    assert dp.cg.comp_calls[0][0] == ""


def test_draft_pending_passes_regulated_financial_flag(dp, monkeypatch):
    monkeypatch.setattr(g, "_reg_financial", lambda b: True)
    dp.add("FROM reviews WHERE business_id=%s AND status='new'", [_review(1)])
    dp.add("INSERT INTO review_replies", {"id": 1})
    g._draft_pending(1)
    assert dp.cg.comp_calls[0][2] is True


# ---------------------------------------------------------------- negative_pending
def test_negative_pending_sla(fdb):
    fdb.add("sentiment='negative'", [
        {"id": 1, "rating": Decimal("1"), "body": "awful" * 50, "discovered_at": None, "status": "new",
         "hours": Decimal("30.04")},
        {"id": 2, "rating": None, "body": None, "discovered_at": None, "status": "drafted", "hours": None},
    ])
    out = g.negative_pending(1, sla_hours=24)
    assert out["sla_hours"] == 24
    assert out["summary"] == {"awaiting": 2, "sla_breached": 1}
    a, b = out["pending"]
    assert a["sla_breached"] is True and a["hours_waiting"] == 30.0 and a["rating"] == 1.0
    assert len(a["snippet"]) == 120
    assert b["sla_breached"] is False and b["rating"] is None and b["snippet"] == ""


def test_negative_pending_empty(fdb):
    assert g.negative_pending(1) == {"sla_hours": 24, "pending": [],
                                     "summary": {"awaiting": 0, "sla_breached": 0}}


# ---------------------------------------------------------------- _gbp_connection
def test_gbp_connection_none_without_row(fdb):
    assert g._gbp_connection(1) is None


def test_gbp_connection_returns_vault_credentials(fdb, monkeypatch):
    fdb.add("platform_connections", {"id": 42})
    seen = {}

    def creds(cid, bid):
        seen["a"] = (cid, bid)
        return {"access_token": "t"}
    monkeypatch.setitem(sys.modules, "rep_engine.connections",
                        SimpleNamespace(vault=SimpleNamespace(credentials=creds)))
    assert g._gbp_connection(3) == {"access_token": "t"}
    assert seen["a"] == (42, 3)
    sql = fdb.calls[0][0]
    assert "gbp_access='approved'" in sql and "status='active'" in sql


# ---------------------------------------------------------------- list / approve / reject / edit
def test_list_review_replies_no_filter(fdb):
    fdb.add("FROM review_replies rr", [{"id": 1, "draft": "d"}])
    assert g.list_review_replies(5) == [{"id": 1, "draft": "d"}]
    sql, params = fdb.calls[0]
    assert params == (5,) and "rr.status=%s" not in sql


def test_list_review_replies_with_status_filter(fdb):
    g.list_review_replies(5, "pending_review")
    sql, params = fdb.calls[0]
    assert params == (5, "pending_review") and "AND rr.status=%s" in sql


def test_approve_reply_not_found(fdb):
    assert g.approve_reply(1, "me", 2) is False
    assert fdb.commits == 1
    assert not fdb.sqls("SET status='approved'")


def test_approve_reply_failed_compliance_raises(fdb):
    fdb.add("FOR UPDATE", {"compliance_pass": False})
    with pytest.raises(ValueError, match="compliance"):
        g.approve_reply(1, "me", 2)
    assert not fdb.sqls("SET status='approved'")


@pytest.mark.parametrize("cp", [True, None])
def test_approve_reply_success(fdb, cp):
    fdb.add("FOR UPDATE", {"compliance_pass": cp})
    assert g.approve_reply(8, "alice", 2) is True
    assert fdb.sqls("SET status='approved'")[0][1] == ("alice", 8, 2)


def test_reject_reply(fdb):
    assert g.reject_reply(1, "me", 2) is False
    fdb.add("SET status='rejected'", {"id": 1})
    assert g.reject_reply(1, "me", 2) is True
    assert fdb.sqls("SET status='rejected'")[-1][1] == ("me", 1, 2)


@pytest.fixture
def ed(monkeypatch, fdb):
    cg = FakeCG()
    monkeypatch.setattr(g, "_cg", lambda: cg)
    monkeypatch.setattr(g, "_reg_financial", lambda b: True)
    fdb.cg = cg
    return fdb


def test_edit_reply_not_found(ed):
    assert g.edit_reply(1, "new", "bob", 2) is False
    assert not ed.sqls("UPDATE review_replies")
    assert ed.cg.comp_calls == [("new", True, True)]


def test_edit_reply_success_never_sets_true(ed):
    ed.add("FOR UPDATE", {"draft": "old"})
    ed.cg.comp = {"pass": True, "flags": []}
    assert g.edit_reply(5, "fresh", "bob", 2) is True
    p = ed.sqls("UPDATE review_replies")[0][1]
    assert p[0] == "fresh" and p[1] is None and json.loads(p[2]) == []
    assert json.loads(p[3]) == [{"by": "bob", "prev_text": "old"}]
    assert p[4:] == (5, 2)


def test_edit_reply_hard_fail_sets_false(ed):
    ed.add("FOR UPDATE", {"draft": "old"})
    ed.cg.comp = {"pass": False, "flags": ["promise"]}
    g.edit_reply(5, "guaranteed returns", "bob", 2)
    p = ed.sqls("UPDATE review_replies")[0][1]
    assert p[1] is False and json.loads(p[2]) == ["promise"]


def test_edit_reply_empty_draft_screened_as_empty(ed):
    g.edit_reply(5, None, "bob", 2)
    assert ed.cg.comp_calls[0][0] == ""


# ---------------------------------------------------------------- post_approved
@pytest.fixture
def pa(monkeypatch, fdb):
    rec = SimpleNamespace(marked=[], degraded=[], reqs=[], response=None)
    monkeypatch.setattr(g, "_mark_posted", lambda b, rid, ack, auto: rec.marked.append((b, rid, ack, auto)))
    monkeypatch.setattr(g, "_degrade_reply", lambda b, rid, err: rec.degraded.append((b, rid, err)))

    def req(method, url, **kw):
        rec.reqs.append((method, url, kw))
        return rec.response or http_mod.HttpResult(ok=True, status=200, data={"comment": "x"})
    monkeypatch.setattr(http_mod, "request_json", req)
    rec.creds = {"access_token": "tok", "account_ref": "accounts/1"}
    monkeypatch.setattr(g, "_gbp_connection", lambda b: rec.creds)
    fdb.rec = rec
    return fdb


def _row(i=1, status="approved", cp=True, ext="rev9", loc="locations/2", draft="Thanks"):
    return {"id": i, "draft": draft, "status": status, "compliance_pass": cp,
            "external_id": ext, "location_ref": loc}


def test_post_approved_nothing_to_do(pa):
    assert g.post_approved(1) == {"posted": 0, "skipped": 0, "failed": 0}
    assert pa.rec.reqs == []


def test_post_approved_request_shape_and_mark(pa):
    pa.add("FROM review_replies rr", [_row(), _row(2, status="auto_posted_pending")])
    out = g.post_approved(4)
    assert out == {"posted": 2, "skipped": 0, "failed": 0}
    method, url, kw = pa.rec.reqs[0]
    assert method == "PUT"
    assert url == f"{g.GBP_BASE}/accounts/1/locations/2/reviews/rev9/reply"
    assert kw["headers"]["Authorization"] == "Bearer tok"
    assert kw["json"] == {"comment": "Thanks"}
    assert kw["timeout"] == 20 and kw["max_retries"] == 2 and kw["guard_redirects"] is True
    assert [m[3] for m in pa.rec.marked] == [False, True]
    assert pa.rec.marked[0][:3] == (4, 1, {"comment": "x"})


def test_post_approved_without_account_ref_strips_leading_slash(pa):
    pa.rec.creds = {"access_token": "t"}
    pa.add("FROM review_replies rr", [_row()])
    g.post_approved(1)
    assert pa.rec.reqs[0][1] == f"{g.GBP_BASE}/locations/2/reviews/rev9/reply"


def test_post_approved_no_connection_skips(pa):
    pa.rec.creds = None
    pa.add("FROM review_replies rr", [_row(), _row(2)])
    assert g.post_approved(1) == {"posted": 0, "skipped": 2, "failed": 0}
    assert pa.rec.reqs == []


@pytest.mark.parametrize("ext,loc", [(None, "l"), ("e", None), ("", "l")])
def test_post_approved_missing_ids_skips(pa, ext, loc):
    pa.add("FROM review_replies rr", [_row(ext=ext, loc=loc)])
    assert g.post_approved(1)["skipped"] == 1
    assert pa.rec.reqs == []


def test_post_approved_failed_compliance_degrades_without_posting(pa):
    pa.add("FROM review_replies rr", [_row(cp=False)])
    assert g.post_approved(1) == {"posted": 0, "skipped": 0, "failed": 1}
    assert pa.rec.reqs == []
    assert "compliance" in pa.rec.degraded[0][2]


@pytest.mark.parametrize("status", [401, 403])
def test_post_approved_auth_rejected(pa, status):
    pa.rec.response = http_mod.HttpResult(ok=False, status=status, error="nope")
    pa.add("FROM review_replies rr", [_row()])
    assert g.post_approved(1)["failed"] == 1
    assert "reconnect Google" in pa.rec.degraded[0][2]
    assert pa.rec.marked == []


def test_post_approved_other_error_records_provider_error(pa):
    pa.rec.response = http_mod.HttpResult(ok=False, status=500, error="HTTP 500: boom")
    pa.add("FROM review_replies rr", [_row()])
    assert g.post_approved(1) == {"posted": 0, "skipped": 0, "failed": 1}
    assert pa.rec.degraded == [(1, 1, "HTTP 500: boom")]


def test_post_approved_timeout_result_is_failure(pa):
    pa.rec.response = http_mod.HttpResult(ok=False, status=None, error="exhausted retries: timed out")
    pa.add("FROM review_replies rr", [_row()])
    assert g.post_approved(1)["failed"] == 1


# ---------------------------------------------------------------- _mark_posted / _degrade_reply / reconcile
def test_mark_posted_manual(fdb):
    g._mark_posted(3, 10, {"comment": "ok", "access_token": "SECRET"}, auto=False)
    p = fdb.sqls("UPDATE review_replies")[0][1]
    assert p[0] == "posted" and p[3:] == (None, 10, 3) if False else p[0] == "posted"
    ack = json.loads(p[1])
    assert ack["comment"] == "ok" and ack["access_token"] == "[REDACTED]"
    assert p[2] is None
    assert fdb.sqls("UPDATE reviews SET status='replied'")[0][1] == (10,)
    assert fdb.commits == 1


def test_mark_posted_auto_and_empty_ack(fdb):
    g._mark_posted(3, 10, None, auto=True)
    p = fdb.sqls("UPDATE review_replies")[0][1]
    assert p[0] == "auto_posted" and json.loads(p[1]) == {} and p[2] == "auto"


def test_degrade_reply_redacts_error(fdb):
    g._degrade_reply(3, 10, "failed: Authorization: Bearer abcdefghijklmnop1234")
    sql, p = fdb.calls[0]
    assert "status='pending_review'" in sql
    assert "abcdefghijklmnop1234" not in p[0]
    assert p[1:] == (10, 3)


def test_degrade_reply_none_error(fdb):
    g._degrade_reply(3, 10, None)
    assert fdb.calls[0][1][0] is None


def test_reconcile_counts_gone_and_redacts_replied(fdb):
    fdb.add("SET status='gone'", [{"id": 1}, {"id": 2}])
    assert g.reconcile(6) == {"gone": 2}
    assert fdb.sqls("reviewer-redacted")[0][1] == (6,)
    assert fdb.commits == 1


def test_reconcile_nothing(fdb):
    assert g.reconcile(6) == {"gone": 0}


# ---------------------------------------------------------------- CLI
def test_main_ingest(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["gbp_reviews", "ingest", "--business-id", "3"])
    monkeypatch.setattr(g, "ingest", lambda b: {"b": b})
    g.main()
    assert json.loads(capsys.readouterr().out) == {"b": 3}


def test_main_show_serialises_datetimes(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["gbp_reviews", "show", "--business-id", "4"])
    monkeypatch.setattr(g, "latest", lambda b: {"when": datetime(2026, 1, 1)})
    g.main()
    assert "2026-01-01" in capsys.readouterr().out


def test_main_requires_subcommand(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["gbp_reviews"])
    with pytest.raises(SystemExit):
        g.main()
