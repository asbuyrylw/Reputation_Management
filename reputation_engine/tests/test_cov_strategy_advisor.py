"""Coverage tests for rep_engine.strategy_advisor (PDCA advisor).

No network, no database, no .env: the module's ``db`` is replaced by a fake
connection, the clock is fixed, and the optional signal modules / LLM helper
are replaced by fakes installed in ``sys.modules``.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import rep_engine
from rep_engine import strategy_advisor as sa

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# fake DB (same pattern as tests/test_cov_gsc_data.py)
# ---------------------------------------------------------------------------
class Cur:
    def __init__(self, rows=None, rowcount=0):
        self.rows = rows or []
        self.rowcount = rowcount

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeDB:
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
    monkeypatch.setattr(sa, "db", d)
    return d


@pytest.fixture(autouse=True)
def _fixed(monkeypatch):
    monkeypatch.setattr(sa, "_now", lambda: NOW)
    monkeypatch.setattr(sa, "_TARGET_ALIGNMENT", 0.5)
    monkeypatch.setattr(sa, "_STALL_VELOCITY", 0.02)
    monkeypatch.setattr(sa, "_DIMINISH", 0.85)
    monkeypatch.setattr(sa, "_MAX_PIECES", 8)


def install(monkeypatch, name, **attrs):
    """Install a fake ``rep_engine.<name>`` module (sys.modules + package attr)."""
    mod = SimpleNamespace(**attrs)
    monkeypatch.setitem(sys.modules, f"rep_engine.{name}", mod)
    monkeypatch.setattr(rep_engine, name, mod, raising=False)
    return mod


def _raiser(*a, **k):
    raise RuntimeError("source down")


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def test_weeks_since_falsy_is_zero():
    assert sa._weeks_since(None) == 0.0


def test_weeks_since_aware():
    assert sa._weeks_since(NOW - timedelta(days=14)) == pytest.approx(2.0)


def test_weeks_since_naive_treated_as_utc():
    naive = datetime(2026, 5, 25)
    assert sa._weeks_since(naive) == pytest.approx(1.0)


def test_weeks_since_future_clamped_to_zero():
    assert sa._weeks_since(NOW + timedelta(days=30)) == 0


@pytest.mark.parametrize("v,exp", [("1.5", 1.5), (3, 3.0), (None, None), ("x", None), ([], None)])
def test_f(v, exp):
    assert sa._f(v) == exp


# ---------------------------------------------------------------------------
# _target_alignment_for
# ---------------------------------------------------------------------------
def test_target_alignment_uses_profile(monkeypatch):
    from rep_engine import business_profile as bp
    seen = {}

    def derive(biz):
        seen["biz"] = biz
        return {"target_alignment": 0.7}

    monkeypatch.setattr(bp, "derive", derive)
    assert sa._target_alignment_for({"name": "x"}) == pytest.approx(0.7)
    assert seen["biz"] == {"name": "x"}


def test_target_alignment_none_biz_passes_empty_dict(monkeypatch):
    from rep_engine import business_profile as bp
    seen = {}
    monkeypatch.setattr(bp, "derive", lambda b: seen.setdefault("b", b) and {"target_alignment": 0.1} or {"target_alignment": 0.1})
    assert sa._target_alignment_for(None) == pytest.approx(0.1)
    assert seen["b"] == {}


@pytest.mark.parametrize("raw,exp", [(5, 1.0), (-5, -1.0), ("0.25", 0.25)])
def test_target_alignment_clamped(monkeypatch, raw, exp):
    from rep_engine import business_profile as bp
    monkeypatch.setattr(bp, "derive", lambda b: {"target_alignment": raw})
    assert sa._target_alignment_for({}) == pytest.approx(exp)


def test_target_alignment_missing_falls_back(monkeypatch):
    from rep_engine import business_profile as bp
    monkeypatch.setattr(sa, "_TARGET_ALIGNMENT", 0.42)
    monkeypatch.setattr(bp, "derive", lambda b: {})
    assert sa._target_alignment_for({}) == 0.42


def test_target_alignment_exception_falls_back(monkeypatch):
    from rep_engine import business_profile as bp
    monkeypatch.setattr(sa, "_TARGET_ALIGNMENT", 0.33)
    monkeypatch.setattr(bp, "derive", _raiser)
    assert sa._target_alignment_for({}) == 0.33


# ---------------------------------------------------------------------------
# _goal_state
# ---------------------------------------------------------------------------
def _goal_routes(fdb, *, biz=None, gm=None, run=None, avg=None):
    # AVG route first: the answers query must not be swallowed by a looser route
    fdb.add("AVG(goal_alignment)", avg if avg is not None else [])
    fdb.add("FROM businesses WHERE id", biz if biz is not None else [])
    fdb.add("FROM gap_models", gm if gm is not None else [])
    fdb.add("FROM audit_runs", run if run is not None else [])


def test_goal_state_full(fdb, monkeypatch):
    monkeypatch.setattr(sa, "_target_alignment_for", lambda biz: 0.8)
    _goal_routes(
        fdb,
        biz={"name": "Acme", "goal": "rank first", "domain": "a.com"},
        gm={"model": {"summary": "weak on pricing", "x": 1}, "run_id": 4,
            "created_at": NOW - timedelta(days=14)},
        run={"id": 9},
        avg={"a": 0.3},
    )
    out = sa._goal_state(5)
    assert out == {
        "goal": "rank first", "business": "Acme",
        "current_alignment": 0.3, "target_alignment": 0.8,
        "gap_to_goal": 0.5, "summary": "weak on pricing",
        "has_gap_model": True, "gap_model_age_days": 14.0,
    }
    # business id is passed to every query, run id to the AVG query
    assert fdb.sqls("FROM businesses")[0][1] == (5,)
    assert fdb.sqls("AVG(goal_alignment)")[0][1][0] == 9


def test_goal_state_model_json_string(fdb, monkeypatch):
    monkeypatch.setattr(sa, "_target_alignment_for", lambda biz: 0.5)
    _goal_routes(
        fdb,
        biz={"name": "Acme", "goal": None},
        gm={"model": json.dumps({"summary": "S"}), "run_id": 1, "created_at": NOW},
    )
    out = sa._goal_state(1)
    assert out["summary"] == "S"
    assert out["has_gap_model"] is True
    assert out["goal"] == ""
    assert out["gap_model_age_days"] == 0.0


def test_goal_state_model_empty_string_means_no_model(fdb, monkeypatch):
    monkeypatch.setattr(sa, "_target_alignment_for", lambda biz: 0.5)
    _goal_routes(fdb, biz={"name": "A", "goal": "g"},
                 gm={"model": "", "run_id": 1, "created_at": NOW})
    out = sa._goal_state(1)
    assert out["has_gap_model"] is False
    assert out["summary"] == ""
    # a gap_models row exists, so the age is still reported
    assert out["gap_model_age_days"] == 0.0


def test_goal_state_no_gap_model_no_run(fdb, monkeypatch):
    monkeypatch.setattr(sa, "_target_alignment_for", lambda biz: 0.5)
    _goal_routes(fdb, biz={"name": "A", "goal": "g"})
    out = sa._goal_state(1)
    assert out["current_alignment"] is None
    assert out["gap_to_goal"] is None
    assert out["has_gap_model"] is False
    assert out["gap_model_age_days"] is None
    assert out["target_alignment"] == 0.5
    # no run -> the alignment average is never queried
    assert fdb.sqls("AVG(goal_alignment)") == []


def test_goal_state_run_but_no_scored_answers(fdb, monkeypatch):
    monkeypatch.setattr(sa, "_target_alignment_for", lambda biz: 0.5)
    _goal_routes(fdb, biz={"name": "A", "goal": "g"}, run={"id": 2}, avg={"a": None})
    out = sa._goal_state(1)
    assert out["current_alignment"] is None
    assert out["gap_to_goal"] is None


def test_goal_state_alignment_above_target_clamps_gap_to_zero(fdb, monkeypatch):
    monkeypatch.setattr(sa, "_target_alignment_for", lambda biz: 0.5)
    _goal_routes(fdb, biz={"name": "A", "goal": "g"}, run={"id": 2}, avg={"a": 0.8})
    out = sa._goal_state(1)
    assert out["current_alignment"] == 0.8
    assert out["gap_to_goal"] == 0


def test_goal_state_rounds_to_four_places(fdb, monkeypatch):
    monkeypatch.setattr(sa, "_target_alignment_for", lambda biz: 0.5)
    _goal_routes(fdb, biz={"name": "A", "goal": "g"}, run={"id": 2}, avg={"a": 0.123456789})
    out = sa._goal_state(1)
    assert out["current_alignment"] == 0.1235
    assert out["gap_to_goal"] == round(0.5 - 0.123456789, 4)


# ---------------------------------------------------------------------------
# _gap_progress
# ---------------------------------------------------------------------------
def _batch(i, **kw):
    b = {"id": i, "gap_key": f"gk{i}", "gap_source": "gap_model", "label": None,
         "target_topic": None, "content_types": ["article"], "baseline": {},
         "status": "open", "created_at": NOW - timedelta(weeks=4)}
    b.update(kw)
    return b


def _progress_db(fdb, batches, drafts=None, impact=None):
    drafts = drafts or {}
    impact = impact or {}
    fdb.add("FROM content_batches", batches)
    fdb.add("FROM content_drafts", lambda sql, p: drafts.get(p[0], []))
    fdb.add("FROM content_impact", lambda sql, p: impact.get(p[0], []))


def _live(n=1):
    return [{"status": "approved", "live": True} for _ in range(n)]


def _imp(gp=None, adl=None, sov=None, at=None):
    return {"gap_pct_closed": gp, "alignment_delta": adl, "sov_delta": sov,
            "measured_at": at, "notes": None, "run_after": None}


def test_gap_progress_no_batches(fdb):
    _progress_db(fdb, [])
    assert sa._gap_progress(1) == []


def test_gap_progress_not_published(fdb):
    _progress_db(fdb, [_batch(1)],
                 drafts={1: [{"status": "approved", "live": False},
                             {"status": "draft", "live": None}]})
    g = sa._gap_progress(7)[0]
    assert g["status"] == "not_published"
    assert (g["pieces"], g["approved"], g["published"]) == (2, 1, 0)
    assert g["gap_pct_closed"] is None
    assert g["measured_at"] is None
    assert fdb.sqls("FROM content_batches")[0][1] == (7,)


def test_gap_progress_awaiting_measurement(fdb):
    _progress_db(fdb, [_batch(1)], drafts={1: _live(2)})
    g = sa._gap_progress(1)[0]
    assert g["status"] == "awaiting_measurement"
    assert g["published"] == 2
    assert g["velocity_per_week"] is None


def test_gap_progress_regressing(fdb):
    _progress_db(fdb, [_batch(1)], drafts={1: _live()},
                 impact={1: _imp(gp=0.2, adl=-0.05)})
    g = sa._gap_progress(1)[0]
    assert g["status"] == "regressing"
    assert g["alignment_delta"] == pytest.approx(-0.05)


def test_gap_progress_small_negative_delta_is_not_regressing(fdb):
    _progress_db(fdb, [_batch(1)], drafts={1: _live()},
                 impact={1: _imp(gp=0.4, adl=-0.02)})
    assert sa._gap_progress(1)[0]["status"] == "on_track"


def test_gap_progress_gap_closing(fdb):
    _progress_db(fdb, [_batch(1)], drafts={1: _live()},
                 impact={1: _imp(gp=0.8, adl=0.1)})
    assert sa._gap_progress(1)[0]["status"] == "gap_closing"


def test_gap_progress_stalled(fdb):
    _progress_db(fdb, [_batch(1)], drafts={1: _live()},
                 impact={1: _imp(gp=0.02, adl=0.0)})
    g = sa._gap_progress(1)[0]
    assert g["status"] == "stalled"
    assert g["velocity_per_week"] == pytest.approx(0.005)


def test_gap_progress_on_track_and_fields(fdb):
    at = datetime(2026, 5, 30, 12, 0, tzinfo=timezone.utc)
    _progress_db(
        fdb, [_batch(1, target_topic="Topic", status="measured")],
        drafts={1: [{"status": "approved", "live": True}, {"status": "approved", "live": False},
                    {"status": "draft", "live": False}]},
        impact={1: _imp(gp=0.4, adl=0.1, sov=0.03, at=at)})
    g = sa._gap_progress(1)[0]
    assert g["status"] == "on_track"
    assert g["batch_id"] == 1
    assert g["gap_key"] == "gk1"
    assert g["gap_source"] == "gap_model"
    assert g["topic"] == "Topic"
    assert g["batch_status"] == "measured"
    assert (g["pieces"], g["approved"], g["published"]) == (3, 2, 1)
    assert g["weeks_live"] == pytest.approx(4.0)
    assert g["gap_pct_closed"] == pytest.approx(0.4)
    assert g["velocity_per_week"] == pytest.approx(0.1)
    assert g["measured_at"] == at.isoformat()


def test_gap_progress_velocity_none_for_brand_new_batch(fdb):
    _progress_db(fdb, [_batch(1, created_at=NOW - timedelta(days=1))],
                 drafts={1: _live()}, impact={1: _imp(gp=0.4, adl=0.1)})
    g = sa._gap_progress(1)[0]
    assert g["velocity_per_week"] is None
    # no velocity -> cannot be called stalled
    assert g["status"] == "on_track"


def test_gap_progress_alignment_delta_missing_still_classified(fdb):
    _progress_db(fdb, [_batch(1)], drafts={1: _live()}, impact={1: _imp(gp=0.9, adl=None)})
    g = sa._gap_progress(1)[0]
    assert g["alignment_delta"] is None
    assert g["status"] == "gap_closing"


def test_gap_progress_impact_without_gap_pct(fdb):
    _progress_db(fdb, [_batch(1)], drafts={1: _live()}, impact={1: _imp(gp=None, adl=0.0)})
    g = sa._gap_progress(1)[0]
    assert g["gap_pct_closed"] is None
    assert g["velocity_per_week"] is None
    assert g["status"] == "on_track"


def test_gap_progress_topic_fallbacks_and_content_types(fdb):
    batches = [
        _batch(1, target_topic="T", label="L"),
        _batch(2, target_topic=None, label="L2", content_types='["blog", "video"]'),
        _batch(3, target_topic=None, label=None, content_types=None),
    ]
    _progress_db(fdb, batches)
    out = sa._gap_progress(1)
    assert [g["topic"] for g in out] == ["T", "L2", "gk3"]
    assert out[0]["content_types"] == ["article"]
    assert out[1]["content_types"] == ["blog", "video"]
    assert out[2]["content_types"] == []


def test_gap_progress_one_entry_per_batch_in_order(fdb):
    _progress_db(fdb, [_batch(3), _batch(2), _batch(1)],
                 drafts={2: _live()}, impact={2: _imp(gp=0.5, adl=0.0)})
    out = sa._gap_progress(1)
    assert [g["batch_id"] for g in out] == [3, 2, 1]
    assert [g["status"] for g in out] == ["not_published", "on_track", "not_published"]
    assert len(fdb.sqls("FROM content_drafts")) == 3
    assert len(fdb.sqls("FROM content_impact")) == 3


# ---------------------------------------------------------------------------
# _predict_gap
# ---------------------------------------------------------------------------
def _pg(published=0, gp=None, weeks=0.0):
    return {"published": published, "gap_pct_closed": gp, "weeks_live": weeks}


def test_predict_nothing_published():
    p = sa._predict_gap(_pg(0, None, 0))
    assert p["pieces_needed"] is None
    assert p["eta_weeks"] is None
    assert p["confidence"] == "low"
    assert "nothing published yet" in p["basis"]


def test_predict_published_even_with_gp_but_zero_published():
    p = sa._predict_gap(_pg(0, 0.5, 3))
    assert p["pieces_needed"] is None
    assert "nothing published yet" in p["basis"]


def test_predict_published_not_measured():
    p = sa._predict_gap(_pg(2, None, 3))
    assert p["pieces_needed"] is None
    assert p["confidence"] == "low"
    assert "not yet measured" in p["basis"]


def test_predict_gap_effectively_closed():
    p = sa._predict_gap(_pg(3, 0.97, 5))
    assert p["pieces_needed"] == 0
    assert p["eta_weeks"] == 0
    assert p["confidence"] == "high"
    assert "gap effectively closed" in p["basis"]


def test_predict_exactly_at_closed_threshold():
    # remaining <= 0.05 is "effectively closed" (0.96, not 0.95: 1-0.95 is a hair over 0.05 in floats)
    p = sa._predict_gap(_pg(1, 0.96, 1))
    assert p["pieces_needed"] == 0
    assert p["confidence"] == "high"


def test_predict_content_did_not_move_the_gap():
    p = sa._predict_gap(_pg(3, 0.0, 6))
    assert p["pieces_needed"] == 8
    assert p["eta_weeks"] is None
    assert p["confidence"] == "low"
    assert p["basis"].startswith("published content hasn't moved the gap")


def test_predict_negative_progress_counts_as_no_movement():
    p = sa._predict_gap(_pg(2, -0.1, 4))
    assert p["pieces_needed"] == 8
    assert p["eta_weeks"] is None


def test_predict_worked_example():
    p = sa._predict_gap(_pg(2, 0.5, 4))
    assert p["pieces_needed"] == 3
    assert p["eta_weeks"] == 6.0
    assert p["confidence"] == "medium"
    assert p["basis"] == ("2 live piece(s) closed 50% of this gap (~25%/piece); "
                          "~3 more should close it")


def test_predict_single_piece_is_low_confidence():
    p = sa._predict_gap(_pg(1, 0.5, 2))
    # close_per_piece 0.5, remaining 0.5 -> 1 piece
    assert p["pieces_needed"] == 1
    assert p["confidence"] == "low"
    assert p["eta_weeks"] == 2.0


def test_predict_capped_at_max_pieces():
    p = sa._predict_gap(_pg(1, 0.01, 2))
    assert p["pieces_needed"] == 8
    assert p["eta_weeks"] == 16.0


def test_predict_respects_max_pieces_setting(monkeypatch):
    monkeypatch.setattr(sa, "_MAX_PIECES", 2)
    p = sa._predict_gap(_pg(2, 0.5, 4))
    assert p["pieces_needed"] == 2
    assert p["eta_weeks"] == 4.0


def test_predict_diminishing_returns_factor(monkeypatch):
    monkeypatch.setattr(sa, "_DIMINISH", 1.0)
    p = sa._predict_gap(_pg(2, 0.5, 4))
    assert p["pieces_needed"] == 2
    assert p["eta_weeks"] == 4.0


def test_predict_no_eta_without_weeks_live():
    p = sa._predict_gap(_pg(2, 0.5, 0))
    assert p["pieces_needed"] == 3
    assert p["eta_weeks"] is None


def test_predict_short_window_floors_weeks_at_half():
    # published 2 over 0.1 weeks -> pace uses max(0.5, weeks) = 0.5 -> 4 pieces/week
    p = sa._predict_gap(_pg(2, 0.5, 0.1))
    assert p["pieces_needed"] == 3
    assert p["eta_weeks"] == 0.8


# ---------------------------------------------------------------------------
# _signals
# ---------------------------------------------------------------------------
def _install_all_ok(monkeypatch):
    install(monkeypatch, "ga_data", latest=lambda bid, *a, **k: {"ga": bid})
    install(monkeypatch, "gsc_data", latest=lambda bid, *a, **k: {"gsc": bid})
    install(monkeypatch, "pagespeed",
            latest=lambda bid, *a, **k: {"ps": bid},
            technical_gaps=lambda bid, *a, **k: [{"url": "u", "issues": ["slow"]}])
    install(monkeypatch, "gsc_inspect",
            latest=lambda bid, *a, **k: {"gi": bid},
            technical_gaps=lambda bid, *a, **k: [{"url": "v", "issues": ["noindex"]}])


def test_signals_all_sources(fdb, monkeypatch):
    _install_all_ok(monkeypatch)
    fdb.add("FROM target_keywords", [
        {"keyword": "water heater", "search_volume": 900, "keyword_difficulty": 33},
        {"keyword": "boiler", "search_volume": 120, "keyword_difficulty": None},
    ])
    sig = sa._signals(7)
    assert sig["ga"] == {"ga": 7}
    assert sig["gsc"] == {"gsc": 7}
    assert sig["pagespeed"] == {"ps": 7}
    assert sig["technical_issues"] == [{"url": "u", "issues": ["slow"]}]
    assert sig["index_health"] == {"gi": 7}
    assert sig["index_issues"] == [{"url": "v", "issues": ["noindex"]}]
    assert sig["keyword_demand"] == [
        {"keyword": "water heater", "search_volume": 900, "difficulty": 33},
        {"keyword": "boiler", "search_volume": 120, "difficulty": None},
    ]
    assert fdb.sqls("FROM target_keywords")[0][1] == (7,)


def test_signals_each_source_failing_is_isolated(fdb, monkeypatch):
    _install_all_ok(monkeypatch)
    install(monkeypatch, "ga_data", latest=_raiser)
    fdb.add("FROM target_keywords", [])
    sig = sa._signals(1)
    assert "ga" not in sig
    assert sig["gsc"] == {"gsc": 1}
    assert sig["pagespeed"] == {"ps": 1}
    assert sig["index_health"] == {"gi": 1}
    assert sig["keyword_demand"] == []


@pytest.mark.parametrize("mod,key", [("gsc_data", "gsc"), ("pagespeed", "pagespeed"),
                                      ("gsc_inspect", "index_health")])
def test_signals_single_failure_drops_only_that_source(fdb, monkeypatch, mod, key):
    _install_all_ok(monkeypatch)
    install(monkeypatch, mod, latest=_raiser, technical_gaps=_raiser)
    fdb.add("FROM target_keywords", [])
    sig = sa._signals(1)
    assert key not in sig
    assert "keyword_demand" in sig


def test_signals_all_fail_returns_without_those_keys(fdb, monkeypatch):
    install(monkeypatch, "ga_data", latest=_raiser)
    install(monkeypatch, "gsc_data", latest=_raiser)
    install(monkeypatch, "pagespeed", latest=_raiser, technical_gaps=_raiser)
    install(monkeypatch, "gsc_inspect", latest=_raiser, technical_gaps=_raiser)
    fdb.add("FROM target_keywords", RuntimeError("db down"))
    sig = sa._signals(1)
    for k in ("ga", "gsc", "pagespeed", "technical_issues", "index_health",
              "index_issues", "keyword_demand"):
        assert k not in sig


def test_signals_missing_module_is_tolerated(fdb, monkeypatch):
    _install_all_ok(monkeypatch)
    monkeypatch.setitem(sys.modules, "rep_engine.gsc_inspect", None)
    monkeypatch.delattr(rep_engine, "gsc_inspect", raising=False)
    fdb.add("FROM target_keywords", [])
    sig = sa._signals(1)
    assert "index_health" not in sig
    assert "index_issues" not in sig
    assert sig["ga"] == {"ga": 1}


# ---------------------------------------------------------------------------
# _recommendations
# ---------------------------------------------------------------------------
def _g(**kw):
    g = {"status": "on_track", "approved": 0, "topic": "topic", "content_types": ["article"],
         "gap_pct_closed": 0.4, "prediction": {}}
    g.update(kw)
    return g


def test_rec_publish_when_approved_not_live():
    recs = sa._recommendations({}, [_g(status="not_published", approved=2, topic="Pricing")], {})
    assert len(recs) == 1
    r = recs[0]
    assert (r["priority"], r["action"], r["gap"]) == (1, "publish", "Pricing")
    assert "2 approved piece(s) not live" in r["detail"]


def test_rec_no_publish_without_approved_pieces():
    assert sa._recommendations({}, [_g(status="not_published", approved=0)], {}) == []


def test_rec_regressing_is_revise():
    recs = sa._recommendations({}, [_g(status="regressing")], {})
    assert [(r["priority"], r["action"]) for r in recs] == [(1, "revise")]
    assert "WORSE" in recs[0]["detail"]


def test_rec_stalled_changes_approach_with_basis():
    g = _g(status="stalled", prediction={"pieces_needed": 5, "basis": "BASIS"})
    recs = sa._recommendations({}, [g], {})
    assert [(r["priority"], r["action"], r["detail"]) for r in recs] == [
        (2, "change_approach", "BASIS")]


def test_rec_stalled_without_prediction_is_silent():
    assert sa._recommendations({}, [_g(status="stalled", prediction={})], {}) == []
    assert sa._recommendations({}, [_g(status="stalled", prediction=None)], {}) == []


def test_rec_on_track_produce_more_with_eta():
    g = _g(content_types=["article", "video", "faq", "podcast"], gap_pct_closed=0.4,
           prediction={"pieces_needed": 3, "eta_weeks": 6.0})
    r = sa._recommendations({}, [g], {})[0]
    assert (r["priority"], r["action"]) == (3, "produce_more")
    assert "produce ~3 more (article, video, faq)" in r["detail"]
    assert "podcast" not in r["detail"]
    assert r["detail"].endswith("; ~6.0 wks at current pace.")
    assert "40%" in r["expected_impact"]
    assert "100% gap closed" in r["expected_impact"]


def test_rec_on_track_without_eta_and_default_type():
    g = _g(content_types=[], gap_pct_closed=None, prediction={"pieces_needed": 2, "eta_weeks": None})
    r = sa._recommendations({}, [g], {})[0]
    assert "(article)" in r["detail"]
    assert r["detail"].endswith("remaining gap.")
    assert r["expected_impact"].startswith("~0%")


def test_rec_on_track_without_pieces_needed_is_silent():
    assert sa._recommendations({}, [_g(prediction={"pieces_needed": 0})], {}) == []


def test_rec_gap_closing_has_no_recommendation():
    assert sa._recommendations({}, [_g(status="gap_closing", prediction={"pieces_needed": 2})], {}) == []


def test_rec_technical_and_index_issues_capped_at_five():
    sig = {
        "technical_issues": [{"url": f"t{i}", "issues": ["a", "b"]} for i in range(7)],
        "index_issues": [{"url": f"i{i}", "issues": ["noindex"]} for i in range(6)],
    }
    recs = sa._recommendations({}, [], sig)
    tech = [r for r in recs if r["action"] == "technical_fix"]
    idx = [r for r in recs if r["action"] == "index_fix"]
    assert len(tech) == 5 and len(idx) == 5
    assert tech[0]["priority"] == 2 and idx[0]["priority"] == 1
    assert tech[0]["gap"] == "t0"
    assert tech[0]["detail"] == "Fix page technical health: a; b"
    assert idx[0]["detail"] == "Fix indexing/canonical/schema: noindex"


def test_rec_issue_without_issue_list():
    recs = sa._recommendations({}, [], {"technical_issues": [{"url": "u"}],
                                       "index_issues": [{"url": "v", "issues": None}]})
    details = {r["action"]: r["detail"] for r in recs}
    assert details["technical_fix"] == "Fix page technical health: "
    assert details["index_fix"] == "Fix indexing/canonical/schema: "


def test_rec_keyword_demand_filters():
    gaps = [_g(topic="Emergency Plumbing", status="gap_closing")]
    sig = {"keyword_demand": [
        {"keyword": "Emergency Repair", "search_volume": 900},    # first word already covered
        {"keyword": "water heater", "search_volume": 50},          # volume too low
        {"keyword": "", "search_volume": 999},                     # empty keyword
        {"keyword": "boiler", "search_volume": None},              # no volume
        {"keyword": "Water Heater Install", "search_volume": 300},  # kept
    ]}
    recs = sa._recommendations({}, gaps, sig)
    assert len(recs) == 1
    r = recs[0]
    assert (r["priority"], r["action"], r["gap"]) == (3, "new_content", "Water Heater Install")
    assert "300 searches/mo" in r["detail"]
    assert "'Water Heater Install'" in r["detail"]


def test_rec_keyword_demand_boundary_and_cap():
    sig = {"keyword_demand": [{"keyword": f"kw{i} thing", "search_volume": 100} for i in range(8)]}
    recs = sa._recommendations({}, [], sig)
    assert len(recs) == 5
    assert all(r["action"] == "new_content" for r in recs)


def test_rec_topic_none_does_not_crash_keyword_check():
    gaps = [_g(topic=None, status="gap_closing")]
    recs = sa._recommendations({}, gaps, {"keyword_demand": [{"keyword": "abc", "search_volume": 500}]})
    assert [r["action"] for r in recs] == ["new_content"]


def test_rec_sorted_by_priority_stable_and_capped():
    sig = {
        "technical_issues": [{"url": f"t{i}", "issues": ["x"]} for i in range(5)],
        "index_issues": [{"url": f"i{i}", "issues": ["y"]} for i in range(5)],
        "keyword_demand": [{"keyword": f"kw{i} z", "search_volume": 500} for i in range(5)],
    }
    recs = sa._recommendations({}, [], sig)
    assert len(recs) == 12
    assert [r["action"] for r in recs[:5]] == ["index_fix"] * 5
    assert [r["action"] for r in recs[5:10]] == ["technical_fix"] * 5
    assert [r["action"] for r in recs[10:]] == ["new_content"] * 2
    # stable within a priority
    assert [r["gap"] for r in recs[:5]] == [f"i{i}" for i in range(5)]


def test_rec_gap_actions_ordered_before_lower_priority():
    gaps = [
        _g(status="on_track", topic="c", prediction={"pieces_needed": 1}),
        _g(status="stalled", topic="b", prediction={"pieces_needed": 1, "basis": "x"}),
        _g(status="not_published", topic="a", approved=1),
    ]
    recs = sa._recommendations({}, gaps, {})
    assert [r["priority"] for r in recs] == [1, 2, 3]
    assert [r["gap"] for r in recs] == ["a", "b", "c"]


def test_rec_empty_everything():
    assert sa._recommendations({}, [], {}) == []


# ---------------------------------------------------------------------------
# _pdca_status
# ---------------------------------------------------------------------------
def _pg_gap(status, published=1, gp=0.3):
    return {"status": status, "published": published, "gap_pct_closed": gp}


def test_pdca_no_gaps():
    assert sa._pdca_status({}, []) == "insufficient_data"


def test_pdca_nothing_published():
    assert sa._pdca_status({}, [_pg_gap("not_published", published=0, gp=None)]) == "insufficient_data"


def test_pdca_awaiting_measurement():
    assert sa._pdca_status({}, [_pg_gap("awaiting_measurement", gp=None)]) == "awaiting_measurement"


def test_pdca_regressing_needs_action():
    gaps = [_pg_gap("on_track"), _pg_gap("regressing")]
    assert sa._pdca_status({}, gaps) == "needs_action"


def test_pdca_stalled_half_or_more():
    gaps = [_pg_gap("stalled"), _pg_gap("on_track")]
    assert sa._pdca_status({}, gaps) == "stalled"


def test_pdca_stalled_minority_needs_action():
    gaps = [_pg_gap("stalled"), _pg_gap("on_track"), _pg_gap("gap_closing")]
    assert sa._pdca_status({}, gaps) == "needs_action"


def test_pdca_on_track():
    gaps = [_pg_gap("on_track"), _pg_gap("gap_closing", gp=0.9)]
    assert sa._pdca_status({}, gaps) == "on_track"


def test_pdca_unmeasured_gaps_do_not_count_against_on_track():
    gaps = [_pg_gap("on_track"), _pg_gap("not_published", published=0, gp=None)]
    assert sa._pdca_status({}, gaps) == "on_track"


# ---------------------------------------------------------------------------
# _overall
# ---------------------------------------------------------------------------
def test_overall_aggregates():
    gaps = [
        {"gap_pct_closed": 0.4, "velocity_per_week": 0.1, "prediction": {"pieces_needed": 3}, "published": 2},
        {"gap_pct_closed": 0.6, "velocity_per_week": 0.1, "prediction": {"pieces_needed": None}, "published": 1},
        {"gap_pct_closed": None, "velocity_per_week": None, "prediction": {}, "published": 0},
    ]
    o = sa._overall({}, gaps)
    assert o == {
        "gaps_worked": 3, "gaps_measured": 2,
        "avg_gap_closed": 0.5, "avg_velocity_per_week": 0.1,
        "projected_weeks_to_goal": 5.0,
        "total_pieces_recommended": 3, "published_pieces": 3,
    }


def test_overall_no_measured_gaps():
    gaps = [{"gap_pct_closed": None, "velocity_per_week": None, "prediction": None, "published": 0}]
    o = sa._overall({}, gaps)
    assert o["gaps_measured"] == 0
    assert o["avg_gap_closed"] is None
    assert o["avg_velocity_per_week"] is None
    assert o["projected_weeks_to_goal"] is None
    assert o["total_pieces_recommended"] == 0


def test_overall_empty():
    o = sa._overall({}, [])
    assert o["gaps_worked"] == 0
    assert o["published_pieces"] == 0
    assert o["projected_weeks_to_goal"] is None


def test_overall_measured_without_velocity_has_no_eta():
    gaps = [{"gap_pct_closed": 0.3, "velocity_per_week": None, "prediction": {}, "published": 1}]
    o = sa._overall({}, gaps)
    assert o["avg_gap_closed"] == 0.3
    assert o["avg_velocity_per_week"] is None
    assert o["projected_weeks_to_goal"] is None


def test_overall_zero_velocity_has_no_eta():
    gaps = [{"gap_pct_closed": 0.3, "velocity_per_week": 0.0, "prediction": {}, "published": 1}]
    o = sa._overall({}, gaps)
    assert o["avg_velocity_per_week"] == 0.0
    assert o["projected_weeks_to_goal"] is None


# ---------------------------------------------------------------------------
# _fallback_narrative
# ---------------------------------------------------------------------------
def _ov(**kw):
    o = {"gaps_measured": 0, "avg_gap_closed": None, "projected_weeks_to_goal": None,
         "published_pieces": 0}
    o.update(kw)
    return o


def test_fallback_full_sentence():
    t = sa._fallback_narrative({}, _ov(gaps_measured=2, avg_gap_closed=0.4,
                                       projected_weeks_to_goal=5.0, published_pieces=3),
                               [{"detail": "Do the thing."}])
    assert "Across 2 measured gap(s), an average of 40% of the gap is closed." in t
    assert "At the current pace, ~5.0 weeks to the goal." in t
    assert "Top move: Do the thing." in t
    assert "No content is live yet" not in t


def test_fallback_nothing_live():
    t = sa._fallback_narrative({}, _ov(), [])
    assert "No content is live yet" in t


def test_fallback_published_but_unmeasured_is_generic():
    t = sa._fallback_narrative({}, _ov(published_pieces=2), [])
    assert t.startswith("Not enough measured data yet")


def test_fallback_top_move_only():
    t = sa._fallback_narrative({}, _ov(published_pieces=2), [{"detail": "A"}, {"detail": "B"}])
    assert "Top move: A" in t
    assert "B" not in t.replace("Top move: A", "")


def test_fallback_measured_without_eta_skips_pace_sentence():
    t = sa._fallback_narrative({}, _ov(gaps_measured=1, avg_gap_closed=0.5, published_pieces=1), [])
    assert "Across 1 measured gap(s)" in t
    assert "At the current pace" not in t


# ---------------------------------------------------------------------------
# _narrative (LLM layer, faked)
# ---------------------------------------------------------------------------
def _fake_llm(monkeypatch, result=None, raises=None, lic="<LIC>"):
    from rep_engine import business_profile as bp
    seen = {}

    def orchestrator_json(system, payload, **kw):
        seen["system"] = system
        seen["payload"] = payload
        seen["kw"] = kw
        if raises:
            raise raises
        return result

    install(monkeypatch, "ai_state_audit", orchestrator_json=orchestrator_json,
            NO_NEGATIVE_DISAMBIGUATION_POLICY="<POLICY>")
    monkeypatch.setattr(bp, "license_policy_for_business",
                        lambda business_id: seen.setdefault("lic_for", business_id) and lic or lic,
                        raising=False)
    return seen


def _narr_args(n_gaps=2):
    gaps = [{"topic": f"t{i}", "status": "on_track", "gap_pct_closed": 0.4,
             "velocity_per_week": 0.1, "published": 1, "prediction": {"pieces_needed": 2},
             "extra_field": "drop me", "batch_id": i} for i in range(n_gaps)]
    overall = _ov(published_pieces=1)
    return {"goal": {"goal": "g"}, "overall": overall, "gaps": gaps,
            "recs": [{"detail": "D"}], "signals": {}}


def test_narrative_returns_llm_briefing(monkeypatch):
    seen = _fake_llm(monkeypatch, result={"briefing": "  Plain English.  "})
    a = _narr_args()
    out = sa._narrative(42, a["goal"], a["overall"], a["gaps"], a["recs"], a["signals"])
    assert out == "Plain English."
    kw = seen["kw"]
    assert kw["tier"] == "cheap"
    assert kw["max_tokens"] == 700
    assert kw["timeout"] == 90
    assert kw["bill"] == {"business_id": 42, "operation": "advisor"}
    assert "<LIC>" in seen["system"]
    assert "<POLICY>" in seen["system"]


def test_narrative_payload_trims_gap_fields_and_caps_at_twelve(monkeypatch):
    seen = _fake_llm(monkeypatch, result={"briefing": "ok"})
    a = _narr_args(n_gaps=15)
    sa._narrative(1, a["goal"], a["overall"], a["gaps"], a["recs"], a["signals"])
    p = seen["payload"]
    p = p if isinstance(p, (dict, list)) else json.loads(p)
    gaps = p["gaps"]
    assert len(gaps) == 12
    assert set(gaps[0]) == {"topic", "status", "gap_pct_closed", "velocity_per_week",
                            "published", "prediction"}


@pytest.mark.parametrize("result", [None, {}, {"briefing": ""}, {"briefing": None}, "text", ["x"]])
def test_narrative_bad_llm_result_falls_back(monkeypatch, result):
    _fake_llm(monkeypatch, result=result)
    a = _narr_args()
    out = sa._narrative(1, a["goal"], a["overall"], a["gaps"], a["recs"], a["signals"])
    assert out == sa._fallback_narrative(a["goal"], a["overall"], a["recs"])


def test_narrative_llm_exception_falls_back(monkeypatch):
    _fake_llm(monkeypatch, raises=RuntimeError("model down"))
    a = _narr_args()
    out = sa._narrative(1, a["goal"], a["overall"], a["gaps"], a["recs"], a["signals"])
    assert out == sa._fallback_narrative(a["goal"], a["overall"], a["recs"])


def test_narrative_import_failure_falls_back(monkeypatch):
    monkeypatch.setitem(sys.modules, "rep_engine.ai_state_audit", None)
    a = _narr_args()
    out = sa._narrative(1, a["goal"], a["overall"], a["gaps"], a["recs"], a["signals"])
    assert out == sa._fallback_narrative(a["goal"], a["overall"], a["recs"])


# ---------------------------------------------------------------------------
# advise
# ---------------------------------------------------------------------------
def test_advise_orchestration_without_narrative(monkeypatch):
    goal = {"goal": "g", "business": "B"}
    gaps = [{"batch_id": 1, "topic": "t", "status": "on_track", "approved": 0, "published": 2,
             "content_types": ["article"], "gap_pct_closed": 0.5, "velocity_per_week": 0.1,
             "weeks_live": 4.0}]
    calls = {"narr": 0}
    monkeypatch.setattr(sa, "_goal_state", lambda bid: goal)
    monkeypatch.setattr(sa, "_gap_progress", lambda bid: gaps)
    monkeypatch.setattr(sa, "_signals", lambda bid: {"ga": 1})
    monkeypatch.setattr(sa, "_narrative", lambda *a, **k: calls.__setitem__("narr", 1) or "LLM")

    out = sa.advise(9, with_narrative=False)
    assert calls["narr"] == 0
    assert out["business_id"] == 9
    assert out["goal"] is goal
    assert out["signals"] == {"ga": 1}
    assert out["generated_at"] == NOW.isoformat()
    assert out["pdca_status"] == "on_track"
    assert out["gaps"][0]["prediction"]["pieces_needed"] == 3
    assert out["gaps"][0]["prediction"]["eta_weeks"] == 6.0
    assert out["overall"]["gaps_worked"] == 1
    assert [r["action"] for r in out["recommended_actions"]] == ["produce_more"]
    assert out["briefing"] == sa._fallback_narrative(goal, out["overall"], out["recommended_actions"])


def test_advise_with_narrative_uses_llm_text(monkeypatch):
    seen = {}
    monkeypatch.setattr(sa, "_goal_state", lambda bid: {"goal": "g"})
    monkeypatch.setattr(sa, "_gap_progress", lambda bid: [])
    monkeypatch.setattr(sa, "_signals", lambda bid: {})

    def narr(bid, goal, overall, gaps, recs, signals):
        seen["args"] = (bid, goal, overall, gaps, recs, signals)
        return "LLM BRIEFING"

    monkeypatch.setattr(sa, "_narrative", narr)
    out = sa.advise(3)
    assert out["briefing"] == "LLM BRIEFING"
    assert out["pdca_status"] == "insufficient_data"
    assert out["gaps"] == []
    assert seen["args"][0] == 3


def test_advise_end_to_end_with_fake_db(fdb, monkeypatch):
    monkeypatch.setattr(sa, "_target_alignment_for", lambda biz: 0.5)
    monkeypatch.setattr(sa, "_signals", lambda bid: {})
    fdb.add("AVG(goal_alignment)", {"a": 0.2})
    fdb.add("FROM businesses WHERE id", {"name": "Acme", "goal": "grow"})
    fdb.add("FROM gap_models", {"model": {"summary": "S"}, "run_id": 1, "created_at": NOW})
    fdb.add("FROM audit_runs", {"id": 3})
    fdb.add("FROM content_batches", [_batch(1, target_topic="Pricing")])
    fdb.add("FROM content_drafts", [{"status": "approved", "live": True},
                                    {"status": "approved", "live": True}])
    fdb.add("FROM content_impact", _imp(gp=0.5, adl=0.1, at=NOW))
    out = sa.advise(11, with_narrative=False)
    assert out["goal"]["business"] == "Acme"
    assert out["goal"]["gap_to_goal"] == pytest.approx(0.3)
    g = out["gaps"][0]
    assert g["topic"] == "Pricing"
    assert g["published"] == 2
    assert g["prediction"]["pieces_needed"] == 3
    assert out["pdca_status"] == "on_track"
    assert out["overall"]["avg_gap_closed"] == 0.5
    # 50% closed over 4 live weeks -> 0.125/week -> 0.5 remaining / 0.125 = 4.0 weeks
    assert out["overall"]["projected_weeks_to_goal"] == 4.0
    assert out["recommended_actions"][0]["action"] == "produce_more"
    assert "50% of the gap is closed" in out["briefing"]


@pytest.mark.xfail(strict=True, raises=RuntimeError,
                   reason="BUG: strategy_advisor.py advise() docstring says 'Never raises' but "
                          "_goal_state (line ~90) and _gap_progress (line ~128) have no try/except, "
                          "so a DB error propagates out of advise()")
def test_advise_does_not_raise_when_db_fails(fdb, monkeypatch):
    monkeypatch.setattr(sa, "_signals", lambda bid: {})
    fdb.add("", RuntimeError("db down"))
    out = sa.advise(1, with_narrative=False)
    assert out["business_id"] == 1
