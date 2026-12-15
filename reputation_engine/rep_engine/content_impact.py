"""
Content impact measurement (content-program Phase 4 — the wedge)
================================================================
Closes the loop no standalone writing tool closes: for each gap-driven content batch, measure how
far it moved the gap it was built to fix. We snapshot the gap's Share-of-Voice + goal-alignment at
batch creation (the baseline), then after a LATER audit re-measure the same prompt cluster and
report the delta and the % of the gap closed toward the goal — collectively, with the per-type
published state so the reader sees what was actually live. That measured lift both proves ROI and
feeds the "keep producing / adjust" decision.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Optional

try:
    from .db import db
    from . import content_batch as _cb
except ImportError:  # pragma: no cover
    from db import db  # type: ignore
    import content_batch as _cb  # type: ignore

log = logging.getLogger("content_impact")

# Below this fraction of the gap closed, a published batch that didn't move the number gets an
# "adjust: produce more / different content" recommendation (the closed-loop signal).
_LOW_MOVEMENT = 0.15
# A share-of-voice lift (owned-content surfacing rate, 0..1) at/above this counts as a real SoV win.
_SOV_MOVE = 0.05
# The goal_alignment level that counts as "goal reached" for % gap closed. Set high enough that a
# still-negative/neutral business isn't reported as already-closed. Configurable; NOT the businesses
# table (which has no such column) nor the SoV-unit dominance_target (a different metric).
_TARGET_ALIGNMENT = max(-1.0, min(1.0, float(os.getenv("CONTENT_IMPACT_TARGET_ALIGNMENT", "0.5"))))


def _target_alignment(biz: dict) -> float:
    """The goal_alignment level that counts as 'goal reached', profile-aware (e.g. a nonprofit's
    success bar is 0.6, not the generic 0.5). Derived from the business's StrategyProfile; falls back to
    the env/module default. Fail-safe -> module default. (strategy_advisor derives the SAME value from
    the same profile so the advisor % and the per-batch % stay in agreement.)"""
    try:
        from . import business_profile as _bp
        v = _bp.derive(biz or {}).get("target_alignment")
        if v is not None:
            return max(-1.0, min(1.0, float(v)))
    except Exception:  # noqa: BLE001
        pass
    return _TARGET_ALIGNMENT


def _clamp01(x) -> Optional[float]:
    if x is None:
        return None
    return round(max(0.0, min(1.0, float(x))), 4)


def _clamp_signed(x) -> Optional[float]:
    """% of gap closed, KEEPING a regression (down to -1 = lost a whole gap's worth). Flooring a
    drop at 0 taught the loop that everything it shipped worked (Phase 2.6)."""
    if x is None:
        return None
    return round(max(-1.0, min(1.0, float(x))), 4)


# Phase 2.6: AI engines need time to find new content. A piece only counts as live for a
# measurement when it went live at least this many days before the measuring audit finished.
def _pickup_lag_days() -> int:
    try:
        return max(0, int(os.getenv("IMPACT_PICKUP_LAG_DAYS", "7")))
    except ValueError:
        return 7


def _ensure_rank_cols(conn) -> None:
    """Dormant-safe: add the SERP/GSC rank columns to content_impact so a batch's measurement records
    keyword-RANKING movement alongside AI share-of-voice (the north star's 'actually move rankings'
    half). No-op once they exist."""
    for col in ("baseline_rank NUMERIC", "measured_rank NUMERIC", "rank_delta NUMERIC",
                "control_delta NUMERIC"):
        try:
            conn.execute(f"ALTER TABLE content_impact ADD COLUMN IF NOT EXISTS {col}")
        except Exception:  # noqa: BLE001
            pass
    try:
        conn.execute(
            "DELETE FROM content_impact a USING content_impact b "
            "WHERE a.id > b.id AND a.business_id=b.business_id "
            "AND a.batch_id IS NOT DISTINCT FROM b.batch_id "
            "AND a.run_after IS NOT DISTINCT FROM b.run_after "
            "AND a.batch_id IS NOT NULL AND a.run_after IS NOT NULL"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_content_impact_batch_run "
            "ON content_impact(business_id, batch_id, run_after) "
            "WHERE batch_id IS NOT NULL AND run_after IS NOT NULL"
        )
    except Exception:  # noqa: BLE001 -- old schemas stay best-effort
        pass


def _rank_signal(conn, business_id: int, prompts: list, topic: str):
    """Average organic RANK (1 = best) for this batch's target queries, from gsc_query_stats -- the
    real keyword-position outcome. PROVIDER-AGNOSTIC: reads whatever source (GSC / DataForSEO / Serper)
    has populated gsc_query_stats. Returns None when there is no rank data yet (DORMANT until the owner
    connects Search Console / a SERP source), so this never fabricates a number."""
    terms = [p for p in (prompts or []) if p][:12] or ([topic] if topic else [])
    if not terms:
        return None
    try:
        win = conn.execute(
            "SELECT MAX(period_end) m FROM gsc_query_stats WHERE business_id=%s",
            (business_id,)).fetchone()
        period_end = win["m"] if win else None
        if not period_end:
            return None
        rows = conn.execute(
            "SELECT query, position FROM gsc_query_stats "
            "WHERE business_id=%s AND period_end=%s AND position IS NOT NULL",
            (business_id, period_end)).fetchall()
    except Exception:  # noqa: BLE001 -- table dormant / no GSC data -> no rank signal
        return None
    if not rows:
        return None
    import re as _re

    def _toks(s):
        return {t for t in _re.findall(r"[a-z0-9]+", (s or "").lower()) if len(t) > 2}

    tgt: set = set()
    for t in terms:
        tgt |= _toks(t)
    if not tgt:
        return None
    target_sets = [_toks(t) for t in terms if _toks(t)]

    def _strong_match(query: str) -> bool:
        qt = _toks(query)
        if not qt:
            return False
        for tt in target_sets:
            if not tt:
                continue
            if qt == tt:
                return True
            if (tt <= qt or qt <= tt) and min(len(qt), len(tt)) >= 2:
                return True
            j = len(qt & tt) / len(qt | tt)
            if j >= 0.6 and len(qt & tt) >= 2:
                return True
        return False

    positions = [float(r["position"]) for r in rows
                 if r["position"] is not None and _strong_match(r["query"])]
    return round(sum(positions) / len(positions), 1) if positions else None


def _media_is_live(r) -> bool:
    """True only when a rich-media / visual piece is verifiably public (see measure_batch())."""
    r = dict(r)
    if (r.get("status") or "") == "published":
        return True
    meta = r.get("meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta or "{}")
        except ValueError:
            meta = {}
    yt = (meta or {}).get("youtube") if isinstance(meta, dict) else None
    yt = yt or {}
    return bool(yt.get("url")) and (yt.get("privacy") or "").lower() == "public"


def measure_batch(business_id: int, batch_id: int) -> dict:
    """Measure one batch against the latest full audit newer than its baseline. Returns the impact
    record, or {pending: reason} when there's nothing new to measure against yet. Records BOTH the
    AI-visibility lift (SoV/alignment) AND, when a rank source is connected, the keyword-RANK movement."""
    with db() as conn:
        b = conn.execute("SELECT * FROM content_batches WHERE id=%s AND business_id=%s",
                         (batch_id, business_id)).fetchone()
        if not b:
            return {"pending": True, "reason": "batch not found"}
        baseline = b["baseline"] if isinstance(b["baseline"], dict) else json.loads(b["baseline"] or "{}")
        prompts = b["target_prompts"] if isinstance(b["target_prompts"], list) else json.loads(b["target_prompts"] or "[]")
        base_run = baseline.get("run_id")
        if not prompts or baseline.get("unresolved_prompts"):
            return {"pending": True, "batch_id": batch_id,
                    "reason": "gap prompt cluster unresolved; refusing to measure whole audit",
                    "baseline_run": base_run}
        # the newest COMPLETE full audit strictly after the baseline run
        run = conn.execute(
            "SELECT id, finished_at FROM audit_runs WHERE business_id=%s AND kind='ai_audit' AND finished_at IS NOT NULL "
            "AND status='complete' AND COALESCE(mode,'full')<>'fast' AND id > %s ORDER BY id DESC LIMIT 1",
            (business_id, base_run or 0)).fetchone()
        if not run:
            return {"pending": True, "reason": "no audit newer than the batch baseline yet",
                    "baseline_run": base_run}
        # idempotent: don't re-insert a measurement for a run we've already measured this batch against
        _ensure_rank_cols(conn)
        dup = conn.execute("SELECT id FROM content_impact WHERE batch_id=%s AND run_after=%s LIMIT 1",
                           (batch_id, run["id"])).fetchone()
        if dup:
            return {"already_measured": True, "batch_id": batch_id, "run_after": run["id"], "impact_id": dup["id"]}
        # Reworded questions: the baseline averaged questions this audit no longer asks, so the two
        # averages would cover different questions. Only compare when every one was asked again.
        from . import audit_runs as _ar
        if base_run and len(_ar.same_baseline(conn, [{"id": base_run}, {"id": run["id"]}])) < 2:
            asked = {r["prompt"] for r in conn.execute(
                "SELECT DISTINCT prompt FROM answers WHERE run_id=%s", (run["id"],)).fetchall()}
            if not set(prompts) <= asked:
                return {"pending": True, "batch_id": batch_id, "run_after": run["id"], "new_baseline": True,
                        "reason": "the audit questions were reworded since this batch's baseline"}
        measured = _cb._cluster_metrics(conn, business_id, run["id"], prompts)
        # CONTROL (Phase 2.6): the same metric on the questions this batch did NOT target, over the
        # same two audits. A model-wide shift moves both; only the targeted excess is the batch's doing.
        control_delta = None
        if base_run:
            ctrl = [r["prompt"] for r in conn.execute(
                "SELECT DISTINCT prompt FROM answers WHERE run_id=%s AND NOT (prompt = ANY(%s))",
                (base_run, prompts)).fetchall()]
            if ctrl:
                c0 = _cb._cluster_metrics(conn, business_id, base_run, ctrl).get("alignment")
                c1 = _cb._cluster_metrics(conn, business_id, run["id"], ctrl).get("alignment")
                if c0 is not None and c1 is not None:
                    control_delta = c1 - c0
        # Keyword-RANK movement (dormant until a GSC/SERP source is connected) alongside AI SoV.
        meas_rank = _rank_signal(conn, business_id, prompts, b["target_topic"])
        biz = dict(conn.execute("SELECT * FROM businesses WHERE id=%s", (business_id,)).fetchone())
        # per-type published state (was the piece actually live to have any effect?)
        rows = conn.execute(
            "SELECT d.content_type, d.status, a.published_status, a.published_at, "
            "COALESCE(a.published_url, a.url) AS published_url "
            "FROM content_drafts d LEFT JOIN assets a ON a.id = d.published_asset_id "
            "WHERE d.batch_id=%s", (batch_id,)).fetchall()
        # live long enough before the measuring audit for engines to have found it
        from datetime import timedelta as _td
        _cutoff = (run["finished_at"] - _td(days=_pickup_lag_days())) if run.get("finished_at") else None
        # RICH-MEDIA pieces count toward published_total too, else a rich-media-ONLY batch (podcast/
        # slide/explainer/deep_content) is stuck at published_total=0 -> gap_pct nulled -> 'not
        # measurable yet' forever even after the media is live (the exact non-text blind spot). Dormant-
        # safe: rich_media_drafts may be absent. A piece counts as PUBLISHED only with evidence it is live
        # where engines can read it: a rich-media draft with status 'published', or a visual uploaded
        # to YouTube as PUBLIC (an unlisted video is not indexed, so AI engines can't find it). Merely
        # 'approved' counts as approved, never as published.
        rm_rows = []
        try:
            rm_rows = conn.execute(
                "SELECT asset_type AS content_type, status FROM rich_media_drafts WHERE batch_id=%s",
                (batch_id,)).fetchall()
        except Exception:  # noqa: BLE001 -- rich_media_drafts dormant/absent
            rm_rows = []
        try:   # ANY gap-linked visual (video/image/quote_card) counts as a live piece -- gate on
               # batch_id, not kind, so all gap-tied custom visuals fold in uniformly (dormant-safe).
            rm_rows = list(rm_rows) + list(conn.execute(
                "SELECT kind AS content_type, status, meta FROM visual_assets WHERE batch_id=%s",
                (batch_id,)).fetchall())
        except Exception:  # noqa: BLE001 -- visual_assets.batch_id dormant/absent
            pass

    # Guard against an UNMATCHED cluster: if the baseline OR measured run matched 0 answers for this
    # gap's prompts, there's nothing comparable — return pending WITHOUT writing an all-null impact
    # row or flipping the batch to 'measured', so a later good run can still measure it.
    if baseline.get("n", 0) == 0 or measured.get("n", 0) == 0:
        return {"pending": True, "batch_id": batch_id, "run_after": run["id"],
                "reason": "gap prompt cluster matched no answers to compare (baseline "
                          f"n={baseline.get('n', 0)}, measured n={measured.get('n', 0)})"}

    # Phase 5: 'published' is a status the publisher sets; the AI reach check fetches the page. A piece
    # whose URL the latest check found dead (404 etc.) reached no engine and earns no credit.
    try:
        try:
            from . import ai_reach as _ar
        except ImportError:  # pragma: no cover
            import ai_reach as _ar  # type: ignore
        _dead = _ar.dead_urls(business_id)
    except Exception:  # noqa: BLE001 -- reach data is optional
        _dead = set()
    per_type: dict = {}
    for r in rows:
        ct = r["content_type"] or "unknown"
        t = per_type.setdefault(ct, {"pieces": 0, "approved": 0, "published": 0})
        t["pieces"] += 1
        if r["status"] == "approved":
            t["approved"] += 1
        if (r["published_status"] or "") == "live" and r.get("published_url") in _dead:
            t["not_reachable"] = t.get("not_reachable", 0) + 1   # marked live, but the page doesn't load
        elif (r["published_status"] or "") == "live":
            _pa = r.get("published_at")
            if _cutoff is not None and _pa is not None and _pa > _cutoff:
                t["too_recent"] = t.get("too_recent", 0) + 1   # live, but too new to have been picked up
            else:
                t["published"] += 1
    # Fold rich-media pieces in: published only when verifiably public (_media_is_live).
    for r in rm_rows:
        ct = r["content_type"] or "rich_media"
        t = per_type.setdefault(ct, {"pieces": 0, "approved": 0, "published": 0})
        t["pieces"] += 1
        if r["status"] in ("approved", "published"):
            t["approved"] += 1
        if _media_is_live(r):
            t["published"] += 1
    published_total = sum(t["published"] for t in per_type.values())

    base_sov, meas_sov = baseline.get("sov"), measured.get("sov")
    base_al, meas_al = baseline.get("alignment"), measured.get("alignment")
    sov_delta = (meas_sov - base_sov) if (base_sov is not None and meas_sov is not None) else None
    al_delta = (meas_al - base_al) if (base_al is not None and meas_al is not None) else None
    # % of the gap closed, measured on goal-alignment toward the target (the score the client cares about)
    tgt = _target_alignment(biz)
    gap_pct = None
    if base_al is not None and meas_al is not None:
        # credit only the move BEYOND the control questions' move (model-wide drift isn't ours),
        # and keep a regression negative instead of flooring it at 0
        net = (meas_al - base_al) - (control_delta or 0.0)
        denom = tgt - base_al
        gap_pct = _clamp_signed(net / denom) if denom > 0.02 else (1.0 if meas_al >= tgt else 0.0)
    # Don't ATTRIBUTE movement to a batch that never went live -- organic audit drift isn't its doing.
    # (Raw sov_delta/alignment_delta stay as run-to-run context; the attributed % is nulled.)
    if published_total == 0:
        gap_pct = None

    # Keyword-RANK delta: baseline rank (captured at batch creation, if a source was connected then) vs
    # now. Positive rank_delta = moved UP toward #1 (rank is 1=best, so base - measured). None-safe/dormant.
    base_rank = baseline.get("rank")
    rank_delta = (base_rank - meas_rank) if (isinstance(base_rank, (int, float)) and isinstance(meas_rank, (int, float))) else None

    # the adjust signal (closed-loop: keep producing / adjust / hold). When a rank source IS connected,
    # rank movement is a first-class outcome: a rank regression is an 'adjust' signal even if AI alignment
    # held flat, and a strong rank gain corroborates 'keep going' -- so the loop reacts to rankings, not
    # just AI-answer alignment (the north-star 'move rankings' half).
    # A material share-of-voice lift (owned content surfacing more often) is a real win even if alignment
    # held flat -- so it corroborates 'keep going' and vetoes the 'barely moved' branch, like rank does.
    _sov_up = sov_delta is not None and sov_delta >= _SOV_MOVE
    _rank_up = rank_delta is not None and rank_delta >= 1.0
    too_recent = sum(t.get("too_recent", 0) for t in per_type.values())
    if published_total == 0 and too_recent:
        rec = (f"Live, but too new to measure — {too_recent} piece(s) went live less than "
               f"{_pickup_lag_days()} days before this audit; AI engines need time to find them. "
               "The next audit will measure them.")
    elif published_total == 0:
        rec = "Not measurable yet — approve & publish the batch, then the next audit will show its lift."
    elif al_delta is not None and al_delta < -0.02:
        rec = "Regressed since publishing — the AI answers for this gap got WORSE. Revisit the content/claims, add authoritative citations + clearer entity disambiguation."
    elif rank_delta is not None and rank_delta <= -1.0:
        rec = ("Keyword rank got WORSE since publishing (dropped "
               f"~{abs(rank_delta):.0f} positions) — strengthen on-page optimization + authority/links for this gap.")
    elif gap_pct is not None and gap_pct < _LOW_MOVEMENT and not (_rank_up or _sov_up):
        rec = "Published but the gap barely moved — produce more/different content for this gap or strengthen citations/entity clarity."
    elif gap_pct is not None and gap_pct >= 0.75:
        rec = "Gap largely closed — hold and monitor; redeploy effort to the next gap."
    elif _rank_up:
        rec = (f"Keyword rank IMPROVED (~+{rank_delta:.0f} positions) — the program is working; keep "
               "producing for this gap and re-measure next audit.")
    elif _sov_up:
        rec = ("Share of voice IMPROVED — your owned content is surfacing more for this gap; keep "
               "producing and re-measure next audit.")
    else:
        rec = "Moving in the right direction — keep producing for this gap and re-measure next audit."

    with db() as conn:
        _ensure_rank_cols(conn)
        rowid = conn.execute(
            "INSERT INTO content_impact (business_id, batch_id, run_before, run_after, baseline_sov, "
            "measured_sov, sov_delta, baseline_alignment, measured_alignment, alignment_delta, "
            "gap_pct_closed, per_type, notes, baseline_rank, measured_rank, rank_delta, control_delta) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (business_id, batch_id, run_after) WHERE batch_id IS NOT NULL "
            "AND run_after IS NOT NULL DO UPDATE SET measured_at=content_impact.measured_at "
            "RETURNING id",
            (business_id, batch_id, base_run, run["id"], base_sov, meas_sov, sov_delta,
             base_al, meas_al, al_delta, gap_pct, json.dumps(per_type), rec,
             base_rank, meas_rank, rank_delta, control_delta)).fetchone()
        conn.execute("UPDATE content_batches SET status='measured', updated_at=now() WHERE id=%s",
                     (batch_id,))
        conn.commit()
    log.info("batch %d impact: SoV %s->%s (Δ%s), align Δ%s, %% gap closed %s (%d live pieces)",
             batch_id, base_sov, meas_sov, sov_delta, al_delta, gap_pct, published_total)
    return {"impact_id": rowid["id"], "batch_id": batch_id, "run_before": base_run, "run_after": run["id"],
            "baseline_sov": base_sov, "measured_sov": meas_sov, "sov_delta": sov_delta,
            "baseline_alignment": base_al, "measured_alignment": meas_al, "alignment_delta": al_delta,
            "gap_pct_closed": gap_pct, "per_type": per_type, "published_pieces": published_total,
            "baseline_rank": base_rank, "measured_rank": meas_rank, "rank_delta": rank_delta,
            "control_delta": control_delta, "recommendation": rec}


def measure_all(business_id: int) -> dict:
    """Re-measure every batch that has an audit newer than its baseline. Called after an audit
    completes so impact refreshes automatically. Best-effort per batch."""
    with db() as conn:
        # Include 'generating': ensure_impact_batch (the MAINLINE generate_drafts / agent / in-cycle
        # rich-media paths) opens its baseline batch as 'generating' and nothing promotes it, so those
        # batches were captured then NEVER measured -- impact stuck None forever, silently defeating the
        # close-the-loop-for-ALL-content feature. A truly empty 'generating' batch just measures as
        # pending (published_total=0), harmless, and this also rescues already-stranded batches.
        batches = conn.execute(
            "SELECT id FROM content_batches WHERE business_id=%s AND status IN "
            "('generating','drafted','measured') ORDER BY id", (business_id,)).fetchall()
    measured, pending, errors = [], [], []
    for b in batches:
        try:
            res = measure_batch(business_id, b["id"])
            (pending if res.get("pending") else measured).append(b["id"])
        except Exception as e:  # noqa: BLE001 -- one batch must not abort the sweep
            log.warning("impact measure failed for batch %d: %s", b["id"], e)
            errors.append({"batch_id": b["id"], "error": str(e)[:200]})
    return {"measured": measured, "pending": pending, "errors": errors, "batches": len(batches)}


def recent_signals(business_id: int, limit: int = 10) -> list[dict]:
    """Compact measured-lift signals for the RE-PLANNER (closes the loop): per recent batch, the gap
    it targeted, the % of that gap closed, the alignment delta, and the keep/adjust/pivot
    recommendation. Lets the strategist double-down on what moved the score and pivot away from what
    regressed/stalled -- instead of re-planning blind to results. Fail-safe -> []."""
    try:
        with db() as conn:
            _ensure_rank_cols(conn)   # idempotent -> rank_delta column exists so the re-planner can read it
            rows = conn.execute(
                "SELECT ci.gap_pct_closed, ci.alignment_delta, ci.sov_delta, ci.rank_delta, "
                "ci.notes AS recommendation, cb.gap_source "
                "FROM content_impact ci JOIN content_batches cb ON cb.id = ci.batch_id "
                "WHERE ci.business_id=%s ORDER BY ci.id DESC LIMIT %s", (business_id, limit)).fetchall()
    except Exception:  # noqa: BLE001 -- table not migrated yet / no data -> no feedback signal
        return []
    out = []
    for r in rows:
        out.append({
            "gap": r.get("gap_source"),
            "gap_pct_closed": float(r["gap_pct_closed"]) if r.get("gap_pct_closed") is not None else None,
            "alignment_delta": float(r["alignment_delta"]) if r.get("alignment_delta") is not None else None,
            # SoV lift (owned-content surfacing rate) -- a real win the re-planner should double down on
            # even when alignment held flat (was computed + stored but never fed back).
            "sov_delta": float(r["sov_delta"]) if r.get("sov_delta") is not None else None,
            # rank movement (positive = moved up toward #1) so the re-planner reacts to ranking outcomes,
            # not just AI-answer alignment. None until a GSC/SERP source is connected.
            "rank_delta": float(r["rank_delta"]) if r.get("rank_delta") is not None else None,
            "recommendation": r.get("recommendation"),
        })
    return out
