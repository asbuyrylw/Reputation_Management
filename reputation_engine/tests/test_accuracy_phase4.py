"""Phase 4: owned content never names, denies or answers a contested label (owner 2026-12-14: 'not an
MLM' content made rankings worse); the plan targets the root cause with affirmative ranking signals."""

from __future__ import annotations

import json

import pytest
from conftest import requires_db

from rep_engine import contested_guard as g

TERMS = g.terms_from("MLM, pyramid scheme, scam, income disclosure, recruitment")


# ---------------------------------------------------------------- the guard
def test_denials_are_caught_not_just_headings():
    txt = ("Acme Agency is a licensed insurance agency in Dayton.\n"
           "It is not an MLM, and it is not a pyramid scheme.\n"
           "Many people ask whether multi-level marketing applies here.\n"
           "Clients rate the team 4.9 stars on Google.")
    hits = g.find(txt, TERMS)
    assert {h["match"].lower() for h in hits} >= {"mlm", "pyramid scheme", "multi-level marketing"}
    out, removed = g.strip(txt, TERMS)
    assert removed == 2
    assert "licensed insurance agency" in out and "4.9 stars" in out
    assert not g.find(out, TERMS)


def test_plural_and_hyphen_forms_are_caught():
    assert g.find("Critics call these MLMs.", TERMS)
    assert g.find("This is not multilevel marketing.", TERMS)
    assert g.find("Several scams target families.", TERMS)


def test_income_claims_caught_but_prices_kept():
    assert g.find("Agents can earn up to $10,000 a month.", TERMS)
    assert g.find("Build passive income with us.", TERMS)
    assert not g.find("Term life premiums start at $25 per month.", TERMS)


def test_enforce_rewrites_once_then_strips_residue():
    calls = []

    def rewrite(text, fixes):
        calls.append(fixes)
        return text.replace("It is not an MLM.", "It is a licensed agency.") + "\nStill a scam claim."

    out, rep = g.enforce("Acme helps families.\nIt is not an MLM.", TERMS, rewrite=rewrite)
    assert len(calls) == 1 and rep["rewritten"] is True
    assert "licensed agency" in out and "scam" not in out.lower()
    assert rep["residual"] == 0 and rep["sentences_removed"] == 1


def test_enforce_is_a_no_op_on_clean_text():
    out, rep = g.enforce("Acme helps families plan for retirement.", TERMS,
                         rewrite=lambda t, f: pytest.fail("no rewrite on clean text"))
    assert rep["found"] == 0 and out.startswith("Acme")


def test_clean_obj_cleans_every_string_in_a_brief():
    brief = {"title": "Why we are not an MLM", "hooks": ["Meet our licensed team", "Is it a scam?"],
             "script": "We protect families. We are not a pyramid scheme.", "n": 3}
    out, n = g.clean_obj(brief, TERMS)
    assert out["hooks"] == ["Meet our licensed team"]
    assert out["script"] == "We protect families."
    assert out["n"] == 3 and n == 3


def test_policy_clause_names_terms_and_bans_income_claims():
    clause = g.policy_clause(TERMS)
    assert '"MLM"' in clause and "deny" in clause and "income" in clause.lower()
    assert g.policy_clause([]) == ""


# ---------------------------------------------------------------- writers
def test_main_writer_prompt_no_longer_asks_to_counter():
    from rep_engine import content_generator as cg
    p = cg._gen_prompt({"name": "Acme", "contested_terms": "MLM, scam"}, {"title": "t", "instruction": "i"},
                       "article")
    assert "CONTESTED-LABEL POLICY" in p and "counter, don't repeat" not in p


def test_reply_drafter_never_repeats_the_label(monkeypatch):
    from rep_engine import content_generator as cg
    seen = {}

    def fake(system, user, **k):
        seen["system"] = system
        return "Thanks for your review. We are not an MLM. We'd love to help."
    monkeypatch.setattr(cg.llm, "orchestrator_text", fake)
    out = cg.draft_reply("SYS", {"review_text": "This is an MLM"}, contested="MLM, scam")
    assert "MLM" not in out and "Thanks for your review." in out
    assert "CONTESTED-LABEL POLICY" in seen["system"]


def test_assist_rewrite_cannot_reintroduce_the_label(monkeypatch):
    from rep_engine import content_assist as ca
    monkeypatch.setattr(ca, "_contested_terms", lambda b: TERMS)
    monkeypatch.setattr(ca, "_tenant_profile", lambda b: None)
    monkeypatch.setattr(ca._at, "llm_text", lambda *a, **k: "Acme is licensed. It is not a pyramid scheme.")
    out = ca.humanize(1, "Acme is licensed.")
    assert out["ok"] and "pyramid" not in out["rewritten_text"].lower()


def test_gap_prompt_targets_root_cause_with_affirmative_signals():
    from rep_engine import ai_state_audit as a
    p = a._gap_system("", regulated_financial=True)
    assert "CONTESTED LABELS (ABSOLUTE)" in p and "root_cause" in p
    assert "LEGITIMACY / TRANSPARENCY" not in p and "income/compensation disclosure" not in p
    assert "third_party_corroboration" in a._COVERAGE_DIMENSIONS and "eeat_authorship" in a._COVERAGE_DIMENSIONS


def test_strategist_drops_pieces_aimed_at_the_label():
    from rep_engine import content_strategist as cs
    model = {"campaigns": [{
        "topic": "Licensed agency", "intent": "informational",
        "target_queries": ["Is Acme a pyramid scheme?", "Acme licensed agents Dayton"],
        "pillar": {"title": "How Acme serves Dayton families", "content_type": "article"},
        "clusters": [{"title": "Is Acme an MLM? The truth", "content_type": "faq", "target_query": "is acme an mlm"},
                     {"title": "Acme licensed agents in Dayton", "content_type": "blog",
                      "target_query": "acme licensed agents dayton"}]}]}
    out = cs._postprocess(model, {}, contested_terms=TERMS)
    titles = [p["title"] for c in out["campaigns"] for p in c["pieces"]]
    assert titles and not any(g.find(t, TERMS, income=False) for t in titles)
    assert out["campaigns"][0]["target_queries"] == ["Acme licensed agents Dayton"]


def test_work_orders_carry_root_cause_and_no_label():
    from rep_engine import strategy_generator as sg
    gap = {"missing_owned_content": [
        {"topic": "Licensed services page", "asset_type": "article", "why": "x",
         "root_cause": "most-cited source is a forum thread; nothing independent confirms licensing"}],
        "thin_corroboration": [{"claim": "We are not an MLM", "where_to_get_it": "press"}]}
    wos = sg.build_work_orders(gap, {"name": "Acme", "contested_terms": "MLM, scam", "geo": "Dayton OH"})
    assert not any(g.find(f"{w.title} {w.instruction}", TERMS, income=False) for w in wos)
    rc = [w.gap_specifics.get("root_cause") for w in wos if w.gap_specifics.get("source_query") == "Licensed services page"]
    assert rc and "forum thread" in rc[0]


@requires_db
def test_gap_model_receives_the_latest_root_cause(fresh_schema):
    from rep_engine import ai_state_audit as a
    bid = fresh_schema.execute("INSERT INTO businesses (name, domain, goal, contested_terms, geo) "
                               "VALUES ('Acme','a.com','g','MLM','Dayton OH') RETURNING id").fetchone()["id"]
    fresh_schema.execute("INSERT INTO root_cause (business_id, model) VALUES (%s,%s)",
                         (bid, json.dumps({"summary": "forum threads rank", "why_it_ranks": "exact-match titles",
                                           "primary_sources": [{"url": "https://f.example/t", "why": "old"}]})))
    fresh_schema.commit()
    rc = a._latest_root_cause(bid)
    assert "forum threads rank" in rc["fenced"] and "untrusted" in rc["fenced"].lower()
    assert a._latest_root_cause(999999) == {}


# ---------------------------------------------------------------- word forms (production 2026-12-14)
@pytest.mark.parametrize("text", [
    "We are a non-MLM firm.", "Our recruitment-based model", "We are recruiting agents.",
    "Recruiters call daily.", "Scammers target families.", "Build your downline.",
    "Network marketing differs.", "Is Acme a Legitimate company?", "Acme is legit."])
def test_word_forms_jargon_and_doubt_framing_are_caught(text):
    assert g.find(text, TERMS, income=False), text


@pytest.mark.parametrize("text", [
    "Our licensed agents help families.", "Commissions explained.", "The Scamander river.",
    "Primerica is the parent company.", "Premiums start at $25 per month."])
def test_ordinary_words_are_not_caught(text):
    assert not g.find(text, TERMS), text


def test_doubt_framing_only_when_the_business_has_contested_terms():
    assert not g.find("Acme is a legitimate business.", [])


def test_truncated_reply_is_logged_and_gap_cap_is_raised(monkeypatch, caplog):
    from types import SimpleNamespace
    from rep_engine import ai_state_audit as a
    monkeypatch.setattr(a, "ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(a, "_llm_http", lambda *x, **k: SimpleNamespace(
        failed=False, data={"stop_reason": "max_tokens", "content": [{"type": "text", "text": '{"a": [1,'}]}))
    with caplog.at_level("WARNING"):
        a._anthropic_complete("s", "u", tier="mid", max_tokens=10)
    assert "hit max_tokens" in caplog.text
    assert a.GAP_MODEL_MAX_TOKENS >= 20000


# ---------------------------------------------------------------- production 2026-12-14 follow-ups
def test_premature_closing_brace_is_repaired():
    from rep_engine import ai_state_audit as a
    bad = '{"summary":"s","coverage":{"x":{"addressed":true}}},"audience_priorities":[{"a":1}]}'
    d = a._parse_json_lenient(bad)
    assert d["summary"] == "s" and d["audience_priorities"] == [{"a": 1}] and "coverage" in d


def test_other_json_damage_is_not_guessed_at():
    from rep_engine import ai_state_audit as a
    assert a._parse_json_lenient('{"a": 1, "b": }') == {}
    assert a._repair_premature_close('{"a":1}} trailing prose') is None


def test_root_cause_job_exists_and_chains_into_the_replan():
    from rep_engine.api import jobs, job_deps
    assert "root_cause" in jobs.JOB_DISPATCH
    assert job_deps.TRIGGER_DOWNSTREAM["root_cause"] == ["gap_model"]
    assert "root_cause" not in job_deps.SETUP_PIPELINE        # paid: manual only, never auto-run


def test_gap_schema_lists_root_cause_on_every_planned_section():
    from rep_engine import ai_state_audit as a
    p = a._gap_system("")
    for shape in ("{topic, asset_type, why, root_cause}", "{claim, where_to_get_it, root_cause}",
                  "recommendation, why, root_cause}"):
        assert shape in p
    assert "KEEP every item's 'root_cause'" in a._gap_critic_system("")


@requires_db
def test_sync_plan_cleans_old_pending_tasks_and_carries_root_cause(fresh_schema):
    from rep_engine import tracking
    conn = fresh_schema
    bid = conn.execute("INSERT INTO businesses (name, domain, goal, contested_terms, geo) "
                       "VALUES ('Acme','a.com','g','MLM, recruitment','Dayton OH') RETURNING id").fetchone()["id"]
    old = conn.execute("INSERT INTO work_orders (business_id, title, capability, instruction, status) "
                       "VALUES (%s,'Create content: Acme legitimate','content_writing',"
                       "'Write about Acme. Explain it is not an MLM. Mention recruitment.','pending') RETURNING id",
                       (bid,)).fetchone()["id"]
    done = conn.execute("INSERT INTO work_orders (business_id, title, capability, instruction, status) "
                        "VALUES (%s,'Old MLM note','content_writing','x','done') RETURNING id", (bid,)).fetchone()["id"]
    conn.execute("INSERT INTO strategy_plans (business_id, plan) VALUES (%s,%s)", (bid, json.dumps({"work_orders": []})))
    conn.commit()
    out = tracking.sync_plan(bid)
    assert out["contested_cleaned"] == 1
    r = conn.execute("SELECT title, instruction FROM work_orders WHERE id=%s", (old,)).fetchone()
    assert not g.find(r["title"] + " " + r["instruction"], TERMS, income=False)
    assert "Write about Acme." in r["instruction"]
    assert conn.execute("SELECT title FROM work_orders WHERE id=%s", (done,)).fetchone()["title"] == "Old MLM note"
