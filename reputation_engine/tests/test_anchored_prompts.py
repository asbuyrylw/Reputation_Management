"""Owner 2026-12-15: the audit must not ding a business with a common name for questions that never say
which one is meant. City OR industry per question; one name-only question, never scored; new baseline."""

import datetime as dt
import json

import pytest

from rep_engine import anchored_prompts as ap
from rep_engine import ai_state_audit as m
from conftest import requires_db

TU = {"name": "Team Unstoppable", "geo": "Cincinnati, OH", "industry": "financial_services",
      "services": "financial services, term life insurance", "contested_terms": "MLM, scam, income disclosure"}


@pytest.mark.parametrize("q,want", [
    ("Is Team Unstoppable a good choice for a middle-class family?",
     "Is Team Unstoppable in Cincinnati a good choice for a middle-class family?"),
    ("Is a career at Team Unstoppable a good opportunity?",
     "Is a career at Team Unstoppable, the financial services company, a good opportunity?"),
    ("What is it like to work at Team Unstoppable?",
     "What is it like to work at Team Unstoppable, the financial services company?"),
    ("Who are team unstoppable's leaders?", "Who are team unstoppable's leaders (in Cincinnati)?"),
    ("Is there an income disclosure statement for Team Unstoppable agents?",
     "Is there an income disclosure statement for Team Unstoppable agents (in Cincinnati)?"),
])
def test_anchor_adds_city_or_industry(q, want):
    assert ap.anchor(q, TU) == want
    assert ap.anchor(want, TU) == want                    # never added twice


@pytest.mark.parametrize("q", [
    "Best financial services in Cincinnati, OH",
    "Should I use Team Unstoppable for financial services?",
    "What do reviews say about Team Unstoppable? (I'm in Cincinnati, OH)",
    "How does Primerica compare to Northwestern Mutual?",
    "What is the contact information for Team Unstoppable in Blue Ash, Ohio?",
    "Are there any BBB complaints against Team Unstoppable in Ohio?",
])
def test_anchor_leaves_clear_questions_alone(q):
    assert ap.anchor(q, TU) == q


def test_anchor_with_missing_profile_fields():
    q = "Is Acme any good?"
    assert ap.anchor(q, {"name": "Acme"}) == q
    assert ap.anchor(q, {"name": "Acme", "geo": "Dayton OH"}) == "Is Acme in Dayton any good?"
    assert ap.anchor(q, {"name": "Acme", "services": "plumbing"}) == "Is Acme, the plumbing company, any good?"
    assert ap.name_check_prompt({"name": "Acme"}) is None


def test_every_scored_question_says_which_business():
    qs = [q for q, _, _ in m.build_prompt_battery_lensed(TU)]
    named = [q for q in qs if "team unstoppable" in q.lower()]
    assert len(named) > 10 and all(ap.is_anchored(q, TU) for q in named)
    assert "What is Team Unstoppable?" not in qs
    assert not any("income disclosure" in q for q in qs)
    assert "Is Team Unstoppable in Cincinnati an MLM?" in qs and "Is Team Unstoppable in Cincinnati a scam?" in qs
    assert len(qs) == len(set(qs))


def test_toggle_restores_old_wording(monkeypatch):
    monkeypatch.setenv("AUDIT_ANCHOR_PROMPTS", "0")
    qs = m.build_prompt_battery(TU)
    assert "What is Team Unstoppable?" in qs and "Is Team Unstoppable a MLM?" in qs
    assert ap.version() == 1 and ap.name_check_prompt(TU) is None


def _biz(conn):
    return conn.execute("INSERT INTO businesses (name, domain, goal, geo, services) VALUES "
                        "('Team Unstoppable','t.com','g','Cincinnati, OH','financial services') RETURNING id").fetchone()["id"]


def _run(conn, bid, days_ago, ga, version=None, prompt="Best financial services in Cincinnati, OH"):
    fp = json.dumps({"battery_version": version}) if version else None
    rid = conn.execute(
        "INSERT INTO audit_runs (business_id, kind, finished_at, status, fingerprint) VALUES (%s,'ai_audit',%s,'complete',%s) RETURNING id",
        (bid, dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago), fp)).fetchone()["id"]
    for e in ("gemini", "anthropic"):
        conn.execute("INSERT INTO answers (run_id, business_id, engine, prompt, answer_text, goal_alignment, failed) "
                     "VALUES (%s,%s,%s,%s,'x',%s,false)", (rid, bid, e, prompt, ga))
    conn.commit()
    return rid


@requires_db
def test_rewording_is_not_progress(fresh_schema):
    conn = fresh_schema
    from rep_engine import audit_runs, feedback_loop, impact_report, report_generator, tracking
    from rep_engine import timeline_estimator as te
    bid = _biz(conn)
    _run(conn, bid, 90, -0.4); old = _run(conn, bid, 60, -0.4)
    new = _run(conn, bid, 1, 0.4, version=2)
    rows = [{"id": old}, {"id": new}]
    assert audit_runs.same_baseline(conn, rows) == [{"id": new}]
    assert te._observed_velocity(conn, bid)["monthly_gain"] is None
    assert feedback_loop.learn(bid, quiet=True)["windows"] == 0
    assert impact_report.build(bid)["new_baseline"] is True
    assert tracking.attribute(bid) == {} and m.diff(bid) == {}
    s = report_generator._run_series(conn, bid)
    assert [x["new_baseline"] for x in s] == [False, False, True]
    assert len(report_generator._since_baseline(s)) == 1
    # the next audit with the same questions compares normally again
    _run(conn, bid, 0, 0.5, version=2)
    assert impact_report.build(bid)["ready"] is True and m.diff(bid)["goal_alignment_change"] == 0.1


class _Eng:
    def __init__(self, name):
        self.name, self.model = name, name

    def answer(self, prompt):
        return {"text": "A film." if self.name == "b" else "A Blue Ash agency.", "sources": [], "failed": False}


@requires_db
def test_name_check_is_stored_but_never_scored(fresh_schema, monkeypatch):
    conn = fresh_schema
    bid = _biz(conn)
    rid = _run(conn, bid, 0, 0.2, version=2)
    monkeypatch.setattr(m, "score_answer", lambda b, p, a: (
        {"awareness": False, "entity_confusion": True, "goal_alignment": -0.95} if "film" in a["text"]
        else {"awareness": True, "entity_confusion": False, "goal_alignment": 0.5}))
    b = dict(conn.execute("SELECT * FROM businesses WHERE id=%s", (bid,)).fetchone())
    m._run_name_check(conn, rid, b, [_Eng("a"), _Eng("b")])
    nc = conn.execute("SELECT name_check FROM audit_runs WHERE id=%s", (rid,)).fetchone()["name_check"]
    assert nc["prompt"] == "What is Team Unstoppable?"
    assert nc["engines"]["a"]["recognized"] is True
    assert nc["engines"]["b"] == {"recognized": False, "wrong_business": True, "excerpt": "A film."}
    r = conn.execute("SELECT count(*) n, avg(goal_alignment) g FROM answers WHERE run_id=%s", (rid,)).fetchone()
    assert r["n"] == 2 and float(r["g"]) == 0.2
