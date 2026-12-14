"""
Graph 3 -- Multi-channel Content Remediation agent (LangGraph, human-gated).

Orchestrates ABOVE the verified content_generator single-asset loop -- it does NOT
reimplement drafting or the compliance gate. From a root-cause + gap brief it:

  plan a multi-channel BUNDLE -> draft each channel asset (budget-bounded) through
  the seam, run the VERIFIED content_generator._compliance gate, persist to
  content_drafts (pending_review) -> plan internal links among them -> HUMAN GATE
  (LangGraph interrupt) for holistic batch review -> finalize.

The per-asset compliance gate (deterministic + LLM, fail-closed) stays inside
content_generator; this graph adds the fan-out + internal-link plan + a durable
batch interrupt. Nothing is auto-published -- each draft still goes through the
existing per-asset approve() to become an asset.

CLI:  python -m rep_engine.agent_content --business-id 1
"""

from __future__ import annotations

import argparse
import json
import logging
import os

try:
    from typing import TypedDict
except ImportError:  # pragma: no cover
    from typing_extensions import TypedDict  # type: ignore

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

try:
    from . import agent_tools as tools
    from . import content_generator as _cg
    from . import rich_media_generator as _rmg
    from . import business_profile as _bp
    from . import contested_guard as _cgd
    from .db import db
except ImportError:  # pragma: no cover -- loose-script fallback
    import agent_tools as tools  # type: ignore
    import content_generator as _cg  # type: ignore
    import rich_media_generator as _rmg  # type: ignore
    import business_profile as _bp  # type: ignore
    import contested_guard as _cgd  # type: ignore
    from db import db  # type: ignore

log = logging.getLogger("agent_content")

MAX_ASSETS = int(os.getenv("REMEDIATION_MAX_ASSETS", "6"))
_CHANNELS = {
    # Standard LLM-generated channels
    "article", "social_post", "landing_page", "video_script",
    # NotebookLM API products (multi-source synthesis) + in-house LLM long-form
    "podcast", "slide_deck", "infographic", "explainer_video",
    "research_brief", "deep_article", "blog_series", "newsletter",
}
# Subset routed to rich_media_generator (NotebookLM API or LLM fallback with
# multi-source corpus context) rather than the single-source LLM draft path.
_RICH_MEDIA_CHANNELS = {
    "podcast", "slide_deck", "infographic", "explainer_video",
    "research_brief", "deep_article", "blog_series", "newsletter",
}

PLAN_SYSTEM = (
    "You are a reputation content strategist. Given a root-cause + gap brief, plan a small, high-impact "
    "multi-channel remediation BUNDLE (<=6 assets) that crowds out the contested narrative with accurate, "
    "OWNED content. Respond with ONE minified JSON object and nothing else: "
    '{"assets":[{"channel":"<channel>","platform":"(social only: '
    'reddit|x|facebook|linkedin|instagram, else null)","title":"..","topic":"..","keywords":[".."]}]}\n'
    "Available channels:\n"
    "  Standard (single-source LLM): article, social_post, landing_page, video_script.\n"
    "  NotebookLM API products (synthesise ALL audit/gap/competitor sources into one asset):\n"
    "    podcast         — two-host AI Audio Overview (MP3 + transcript)\n"
    "    slide_deck      — executive 10-12 slide deck brief from study-guide synthesis\n"
    "    infographic     — FAQ-based infographic content brief for a designer\n"
    "    explainer_video — video script skeleton from multi-source study guide\n"
    "    research_brief  — PR/journalist briefing doc from audit + competitor data\n"
    "    deep_article    — long-form 1 500-2 500 word thought-leadership article\n"
    "    blog_series     — three related blog post outlines with keyword targets\n"
    "    newsletter      — monthly client newsletter brief from audit insights\n"
    "Include at least one NotebookLM product (podcast, slide_deck, or research_brief) "
    "whenever the gap shows contested claims or thin corroboration that benefits from "
    "synthesising multiple sources."
)

_DRAFT_SYSTEM_BASE = (
    "You are an expert content writer. Draft the requested asset for the given channel: accurate, on-brand, "
    "and optimized to be CITED by AI answer engines (front-load the direct answer; cover the key entities "
    "and questions). For social_post: short and platform-appropriate. For landing_page: a headline plus a "
    "few sections. For video_script: a short spoken script. Never fabricate and never make unverifiable "
    "'#1'/'best' claims stated as fact."
)

# Finance-only compliance clause, spliced in ONLY for a regulated-finance tenant.
_DRAFT_FINANCE_CLAUSE = " Do NOT make guaranteed-return, performance, or 'risk-free' claims."


def _draft_system(license_policy: str = "", regulated_financial: bool = False) -> str:
    """The remediation draft prompt for ONE tenant. `license_policy` = the profile-driven license/
    sensitive-ID ban ('' for a generic tenant); `regulated_financial` gates the finance compliance
    clause. NO_NEGATIVE_DISAMBIGUATION stays agnostic + always on."""
    fin = _DRAFT_FINANCE_CLAUSE if regulated_financial else ""
    return (_DRAFT_SYSTEM_BASE + fin + " Output ONLY the asset body as plain text."
            + license_policy + tools.NO_NEGATIVE_DISAMBIGUATION_POLICY)


DRAFT_SYSTEM = _draft_system()   # finance-free GENERIC alias; per-tenant built at the draft call site

LINKS_SYSTEM = (
    "Given a set of newly drafted owned assets, propose internal links BETWEEN them (and to obvious owned "
    "hubs) to build topical authority. Respond with ONE minified JSON object and nothing else: "
    '{"links":[{"from_id":<id>,"to_id":<id>,"anchor":".."}]}'
)


class RemState(TypedDict, total=False):
    business_id: int
    business: dict
    brief: dict
    plan: list
    drafts: list
    internal_links: list
    decision: dict


def _brief(business_id: int, biz: dict) -> dict:
    """Build the remediation brief from the latest root_cause (Graph 1) + gap model,
    falling back to the business goal/contested terms if those don't exist yet."""
    brief = {"goal": biz.get("goal"), "contested_terms": biz.get("contested_terms")}
    with db() as conn:
        rc = conn.execute("SELECT model FROM root_cause WHERE business_id=%s ORDER BY id DESC LIMIT 1",
                          (business_id,)).fetchone()
        gm = conn.execute("SELECT model FROM gap_models WHERE business_id=%s ORDER BY id DESC LIMIT 1",
                          (business_id,)).fetchone()
    if rc and rc.get("model"):
        brief["root_cause"] = rc["model"]
    if gm and gm.get("model"):
        brief["gap"] = gm["model"]
    return brief


# ----------------------------------------------------------------------------
# Nodes
# ----------------------------------------------------------------------------
def _node_plan(state: RemState) -> dict:
    try:
        _pterms = _cgd.terms_from((state.get("business") or {}).get("contested_terms"))
        res = tools.llm_json(PLAN_SYSTEM + _cgd.policy_clause(_pterms),
                             json.dumps(state.get("brief", {}), default=str),
                             business_id=state["business_id"], tier="mid", operation="remediation_plan")
    except tools.BudgetExceededError:
        return {"plan": []}
    assets = res.get("assets") if isinstance(res, dict) else None
    plan = [a for a in (assets or []) if isinstance(a, dict) and a.get("channel") in _CHANNELS]
    return {"plan": plan[:MAX_ASSETS]}


def _node_draft(state: RemState) -> dict:
    biz = state["business"]
    # Business-agnostic seam: load the tenant's StrategyProfile ONCE (not per asset). The license ban is
    # spliced into the draft prompt; regulated_financial gates the finance compliance rules in the
    # verified _cg._compliance gate. Fail-safe -> generic ('' license, universal-only compliance).
    try:
        _profile = _bp.for_business(state["business_id"])
    except Exception:  # noqa: BLE001
        _profile = None
    _lic = _bp.license_policy_for(_profile)
    _reg_fin = bool(_profile and _profile.get("regulated_financial"))
    # Per-tenant compliance SCREENER prompt (finance screener + firm-type rules for a finance tenant,
    # universal for a generic one) -- so a regulated-finance tenant's agent-authored drafts get the
    # finance LLM screen, not just the deterministic rules. reg = the tenant's regulatory_profile.
    _reg = (biz.get("regulatory_profile") if isinstance(biz, dict) else None) or {}
    _comp_system = _cg._compliance_system(_reg, _profile)
    # Gap-link remediation output so it joins content_impact/gap_completion (was inserted with no
    # batch_id/gap_key -> orphaned from measurement despite being built from the gap model). Use the top
    # open content gap's impact batch. No gap -> unlinked (still drafts).
    _rem_batch_id = _rem_gap_key = None
    try:
        from . import content_batch as _cb_rem
        _gaps = _cb_rem.gaps_for_business(state["business_id"]) or []
        if _gaps:
            _g0 = _gaps[0]
            _rem_gap_key = _g0.get("gap_key")
            _rem_batch_id = _cb_rem.ensure_impact_batch(state["business_id"], {
                "title": _g0.get("topic"), "target_query": _g0.get("topic"),
                "gap_source": _g0.get("gap_source"),
                "gap_specifics": {"gap_key": _rem_gap_key, "source_query": _g0.get("topic")}})
    except Exception:  # noqa: BLE001 -- linkage is best-effort; drafts still generate
        _rem_batch_id = _rem_gap_key = None
    drafts = []
    for a in state.get("plan", [])[:MAX_ASSETS]:
        if tools.over_budget(state["business_id"]):
            break
        channel = a.get("channel", "")

        # NotebookLM product channels: route to rich_media_generator, which assembles
        # multi-source corpus context (audit answers, gap model, competitor data) before
        # calling the NotebookLM API or its in-house LLM fallback. Drafts land in
        # rich_media_drafts as pending_review (same human-gate requirement as below).
        if channel in _RICH_MEDIA_CHANNELS:
            try:
                ids = _rmg.generate(state["business_id"], [channel],
                                    batch_id=_rem_batch_id, gap_key=_rem_gap_key)
            except Exception as exc:
                log.warning("agent_content: rich_media %s failed: %s", channel, exc)
                ids = []
            for rid in ids:
                drafts.append({
                    "id": rid, "channel": channel,
                    "title": a.get("title", channel.replace("_", " ").title()),
                    "compliance_pass": None, "status": "pending_review",
                })
            continue

        # Standard channels: single-source LLM draft → deterministic+LLM compliance gate
        # → content_drafts as pending_review.
        try:
            body = tools.llm_text(
                _draft_system(_lic, _reg_fin) + _cgd.policy_clause(_cgd.terms_from(biz.get("contested_terms"))),
                json.dumps({"business": biz.get("name"), "goal": biz.get("goal"),
                            "channel": channel, "platform": a.get("platform"),
                            "title": a.get("title"), "topic": a.get("topic"),
                            "keywords": a.get("keywords")}),
                business_id=state["business_id"], tier="mid", max_tokens=1500,
                operation="remediation_draft")
        except tools.BudgetExceededError:
            break
        # Phase 4: never store the contested label (or an income claim) in an owned asset
        _dterms = _cgd.terms_from(biz.get("contested_terms"))
        if body and _cgd.STRICT:
            body = _cgd.strip(body, _dterms)[0]
            if _cgd.find(a.get("title") or "", _dterms, income=False):
                a = {**a, "title": _cgd.strip(a.get("title") or "", _dterms, income=False)[0] or biz.get("name")}
        if not body:
            continue
        comp = _cg._compliance(body, system=_comp_system, regulated_financial=_reg_fin)   # VERIFIED gate
        status = "needs_fix" if comp.get("pass") is False else "pending_review"
        with db() as conn:
            row = conn.execute(
                "INSERT INTO content_drafts (business_id, asset_type, title, body, compliance_pass, "
                "compliance_flags, status, batch_id, content_type) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (state["business_id"], channel, a.get("title"), body, comp.get("pass"),
                 json.dumps(comp.get("flags", [])), status, _rem_batch_id, channel)).fetchone()
            conn.commit()
        drafts.append({"id": row["id"], "channel": channel, "title": a.get("title"),
                       "compliance_pass": comp.get("pass"), "status": status})
    return {"drafts": drafts}


def _node_internal_links(state: RemState) -> dict:
    drafts = state.get("drafts", [])
    if len(drafts) < 2:
        return {"internal_links": []}
    try:
        res = tools.llm_json(
            LINKS_SYSTEM,
            json.dumps({"assets": [{"id": d["id"], "title": d["title"], "channel": d["channel"]}
                                   for d in drafts]}),
            business_id=state["business_id"], tier="mid", operation="remediation_links")
    except tools.BudgetExceededError:
        return {"internal_links": []}
    return {"internal_links": res.get("links", []) if isinstance(res, dict) else []}


def _node_gate(state: RemState) -> dict:
    drafts = state.get("drafts") or []
    decision = interrupt({
        "drafts": drafts,
        "internal_links": state.get("internal_links"),
        # drafts where the LLM screen was unavailable (deterministic rules still ran);
        # flag them so the batch reviewer knows they were not machine-screened.
        "not_machine_screened": [d["id"] for d in drafts if d.get("compliance_pass") is None],
        "instructions": "Review the bundle. Reply with {'approved': true|false}. Compliant drafts then "
                        "publish individually via content_generator.approve; nothing auto-publishes.",
    })
    return {"decision": decision if isinstance(decision, dict) else {"approved": False}}


def _node_finalize(state: RemState) -> dict:
    # The per-asset publish gate is unchanged -- drafts stay pending_review for the
    # existing approve() path. Record only the holistic batch decision in state.
    return {}


def _edge_after_plan(state: RemState) -> str:
    # empty plan (e.g. over budget) -> finish without an empty human-gate pause.
    return "draft" if state.get("plan") else "finalize"


def _edge_after_draft(state: RemState) -> str:
    return "internal_links" if state.get("drafts") else "gate"


def build_graph(checkpointer=None):
    g = StateGraph(RemState)
    g.add_node("plan", _node_plan)
    g.add_node("draft", _node_draft)
    g.add_node("internal_links", _node_internal_links)
    g.add_node("gate", _node_gate)
    g.add_node("finalize", _node_finalize)
    g.add_edge(START, "plan")
    g.add_conditional_edges("plan", _edge_after_plan, {"draft": "draft", "finalize": "finalize"})
    g.add_conditional_edges("draft", _edge_after_draft,
                            {"internal_links": "internal_links", "gate": "gate"})
    g.add_edge("internal_links", "gate")
    g.add_edge("gate", "finalize")
    g.add_edge("finalize", END)
    return g.compile(checkpointer=checkpointer)


def _checkpointer():
    """Shared checkpointer (durable PostgresSaver when AGENT_CHECKPOINT_PG is set,
    else in-memory). See agent_tools.make_checkpointer."""
    return tools.make_checkpointer()


def remediate(business_id: int, *, checkpointer=None) -> dict:
    """Plan + draft a multi-channel remediation bundle and pause at the human gate."""
    _cg._ensure_table()
    with db() as conn:
        b = conn.execute("SELECT * FROM businesses WHERE id=%s", (business_id,)).fetchone()
        if not b:
            raise SystemExit(f"No business id {business_id}")
    biz = {k: b[k] for k in ("name", "domain", "goal", "contested_terms", "services", "geo")}
    app = build_graph(checkpointer or _checkpointer())
    cfg = {"configurable": {"thread_id": f"remediation-{business_id}"}}
    # idempotency: never clobber a bundle already paused at the human gate (would
    # duplicate content_drafts and silently lose the in-flight review). Same guard
    # class as agent_incident. (Cross-process needs a PostgresSaver; see _checkpointer.)
    snap = app.get_state(cfg)
    if getattr(snap, "next", None):
        vals = getattr(snap, "values", None) or {}
        return {"drafts": vals.get("drafts", []), "internal_links": vals.get("internal_links", []),
                "status": "pending_human_review", "duplicate": True,
                "thread_id": cfg["configurable"]["thread_id"]}
    out = app.invoke({"business_id": business_id, "business": biz,
                      "brief": _brief(business_id, biz), "plan": [], "drafts": [],
                      "internal_links": []}, config=cfg)
    return {"drafts": out.get("drafts", []), "internal_links": out.get("internal_links", []),
            "status": "pending_human_review" if "__interrupt__" in out else "done",
            "thread_id": cfg["configurable"]["thread_id"]}


def resume(business_id: int, decision: dict, *, checkpointer=None) -> dict:
    """Resume a paused remediation bundle with the human decision."""
    app = build_graph(checkpointer or _checkpointer())
    cfg = {"configurable": {"thread_id": f"remediation-{business_id}"}}
    snap = app.get_state(cfg)
    if not getattr(snap, "next", None):
        raise SystemExit("No paused remediation bundle to resume for this business.")
    app.invoke(Command(resume=decision), config=cfg)
    return {"business_id": business_id, "decision": decision}


def main() -> None:
    ap = argparse.ArgumentParser(description="Multi-channel Content Remediation agent (Graph 3)")
    ap.add_argument("--business-id", type=int, required=True)
    args = ap.parse_args()
    print(json.dumps(remediate(args.business_id), indent=2, default=str))


if __name__ == "__main__":
    main()
