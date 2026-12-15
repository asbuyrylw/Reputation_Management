"""
Reputation Crowding-Out Engine -- Module 7: Timeline Estimator
==============================================================
Estimates how long it will take to DROWN OUT the negatives -- i.e., for the
accurate/positive narrative to dominate what AI assistants surface for a business.

HONESTY FIRST. This is a PROJECTION, not a promise. AI-visibility movement depends
on factors outside anyone's control (model re-crawl cadence, competitor activity,
platform changes). So the estimator:
  - returns a RANGE (optimistic / expected / conservative), never a single date;
  - attaches an explicit CONFIDENCE that starts LOW at baseline and rises only as
    the business's OWN measured velocity accumulates;
  - is driven by three signals it can actually reason about:
      1. ENTRENCHMENT of the negatives (how hard they'll be to out-produce)
      2. PLAN THROUGHPUT (how much accurate content/corroboration is being shipped)
      3. OBSERVED VELOCITY (the real rate of change for THIS business, once >=2 audits)
  - recalibrates to observed velocity as the dominant input the moment it exists,
    because a business's own trajectory beats any generic assumption.

It NEVER frames results as suppression. "Drown out" = out-produce/out-corroborate
so the good dominates; the negatives are not removed.

Run:
    python -m rep_engine.timeline_estimator estimate --business-id 1
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
from datetime import date
from typing import Optional


try:
    from .challenge import challenge_profile
    from .db import db
    from . import trend_fit as _tf
except ImportError:  # pragma: no cover
    from challenge import challenge_profile  # type: ignore
    from db import db  # type: ignore
    import trend_fit as _tf  # type: ignore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
log = logging.getLogger("timeline_estimator")


# Target: the goal_alignment level at which we consider the accurate narrative to
# "dominate" local/branded queries. Tunable. PH 2.
DOMINANCE_TARGET = float(os.getenv("DOMINANCE_TARGET", "0.6"))
# Baseline literature-based monthly improvement in goal_alignment for a LOCAL brand
# under active crowding-out, before we have this client's own data. Conservative.
BASE_MONTHLY_GAIN = float(os.getenv("BASE_MONTHLY_GAIN", "0.12"))   # PH 3
# Two measurements closer together than this cannot show a real pace (noise x30/days).
TIMELINE_MIN_SPAN_DAYS = int(os.getenv("TIMELINE_MIN_SPAN_DAYS", "14"))
# No projection runs past this many months; longer reads "N+ months" (window["capped"]).
TIMELINE_MONTHS_CAP = float(os.getenv("TIMELINE_MONTHS_CAP", "36"))
# Smallest noise any one audit's goal_alignment is assumed to carry (0.03 ga = 1.5 score points),
# so two audits alone can never produce a falsely precise pace.
TIMELINE_POINT_SD_GA = float(os.getenv("TIMELINE_POINT_SD_GA", "0.03"))
# Content work orders that must be due before shipped-vs-planned pace is trusted.
TIMELINE_MIN_DUE_FOR_PACE = int(os.getenv("TIMELINE_MIN_DUE_FOR_PACE", "3"))
_CONTENT_CAPS = {"content_writing", "schema_markup", "review_generation",
                 "press_outreach", "media_list_building", "link_building"}




# ----------------------------------------------------------------------------
# 1. Entrenchment grade -- how hard are the negatives to out-produce?
# ----------------------------------------------------------------------------
def _entrenchment(conn, business_id: int) -> dict:
    """Grade 0..1 (higher = more entrenched = slower). Built from the latest run:
    contested-mention rate, how many distinct sources carry the contested framing,
    and how authoritative/repeated those citations are."""
    from . import audit_runs
    rid = audit_runs.latest_display_run(conn, business_id)
    if rid is None:
        return {"grade": 0.5, "basis": "no audit yet -- assumed moderate", "contested_rate": None}
    row = conn.execute(
        "SELECT AVG(CASE WHEN mentions_contested THEN 1 ELSE 0 END) contested_rate, "
        "COUNT(*) n FROM answers WHERE run_id=%s AND NOT COALESCE(failed,false)", (rid,),
    ).fetchone()
    contested_rate = float(row["contested_rate"]) if row["contested_rate"] is not None else 0.0

    # distinct cited source domains across answers that mention contested terms
    src_rows = conn.execute(
        "SELECT cited_sources FROM answers WHERE run_id=%s AND mentions_contested "
        "AND NOT COALESCE(failed,false)", (rid,),
    ).fetchall()
    domains = set()
    for r in src_rows:
        srcs = r["cited_sources"]
        items = srcs if isinstance(srcs, list) else (json.loads(srcs) if srcs else [])
        for s in items:
            d = s if isinstance(s, str) else (s.get("url") or s.get("domain") if isinstance(s, dict) else "")
            if d:
                # crude domain extract
                d = d.split("//")[-1].split("/")[0]
                domains.add(d)
    n_sources = len(domains)

    # grade: contested prevalence is the main driver; source breadth amplifies it
    grade = min(1.0, 0.6 * contested_rate + 0.1 * math.log1p(n_sources))
    return {
        "grade": round(grade, 3),
        "contested_rate": round(contested_rate, 3),
        "distinct_contested_sources": n_sources,
        "basis": "contested-mention rate + breadth of sources carrying it",
    }


# ----------------------------------------------------------------------------
# 2. Plan throughput -- how much accurate content/corroboration is being shipped?
# ----------------------------------------------------------------------------
def _throughput(conn, business_id: int, today: date | None = None) -> dict:
    """Shipped vs PLANNED content/corroboration work (Phase 3). The plan dates every work order
    (work_orders.target_date); a piece is shipped when its status is done/verified. Returns:
      multiplier  -- shipped / due-by-today, clamped 0.25..1.5 (1.0 until enough is due). Applied to
                     the baseline pace: a plan that isn't shipping cannot move the score on schedule.
      slip_weeks  -- how far behind the plan's own dates the next owed piece is (0 when on time).
    Counting work orders alone (the old volume factor) rewarded a big plan whether or not it shipped."""
    today = today or date.today()
    rows = conn.execute(
        "SELECT capability, status, target_date FROM work_orders WHERE business_id=%s "
        "AND COALESCE(status,'') <> 'canceled'", (business_id,)
    ).fetchall()
    content = [r for r in rows if r["capability"] in _CONTENT_CAPS]
    if not content:
        return {"multiplier": 1.0, "basis": "no planned content yet -- assumed the plan ships on time",
                "content_wos": 0, "due": 0, "shipped": 0, "slip_weeks": 0}
    shipped = sum(1 for r in content if r["status"] in ("done", "verified"))
    due = sorted(r["target_date"] for r in content
                 if r["target_date"] is not None and r["target_date"] <= today)
    slip_weeks = 0
    if shipped < len(due):
        # the (shipped+1)-th due piece is the oldest one still owed
        slip_weeks = max(0, (today - due[shipped]).days // 7)
    if len(due) >= TIMELINE_MIN_DUE_FOR_PACE:
        mult = max(0.25, min(1.5, shipped / len(due)))
        basis = f"{shipped} of {len(due)} planned pieces due so far are shipped"
    else:
        mult = 1.0
        basis = f"only {len(due)} planned piece(s) due so far -- assumed the plan ships on time"
    return {"multiplier": round(mult, 3), "content_wos": len(content), "due": len(due),
            "shipped": shipped, "slip_weeks": slip_weeks, "basis": basis}


# ----------------------------------------------------------------------------
# 3. Observed velocity -- the real rate of change for THIS business
# ----------------------------------------------------------------------------
def _run_ga(conn, run_id: int) -> tuple[Optional[float], Optional[float]]:
    """(goal_alignment, its standard error) for one audit, from the same per-(prompt, engine) cells
    the dashboard score uses (failed and wrong-entity answers excluded)."""
    try:
        from . import score_stats as _ss
    except ImportError:  # pragma: no cover
        import score_stats as _ss  # type: ignore
    cells = _ss.run_cells(conn, run_id)
    n_ans = sum(n for _, n in cells.values())
    if not n_ans:
        return None, None
    ga = sum(m * n for m, n in cells.values()) / n_ans
    means = [m for m, _ in cells.values()]
    se = _ss._sd(means) / math.sqrt(len(means)) if len(means) >= 2 else None
    return ga, se


def _observed_velocity(conn, business_id: int) -> dict:
    """Monthly goal_alignment pace fitted over EVERY completed full audit of this business
    (weighted by each audit's own noise), not just the first and last. None until there are 2+
    audits at least TIMELINE_MIN_SPAN_DAYS apart."""
    runs = conn.execute(
        "SELECT id, finished_at FROM audit_runs WHERE business_id=%s AND kind='ai_audit' "
        "AND finished_at IS NOT NULL AND status='complete' AND COALESCE(mode,'full')<>'fast' "
        "ORDER BY finished_at ASC", (business_id,),
    ).fetchall()
    from . import audit_runs as _ar
    runs = _ar.same_baseline(conn, runs)     # reworded questions are a new start, not a pace
    pts, t0 = [], None
    first_ga = last_ga = None
    last_at = None
    for r in runs:
        ga, se = _run_ga(conn, r["id"])
        if ga is None:
            continue
        t0 = t0 or r["finished_at"]
        pts.append(((r["finished_at"] - t0).total_seconds() / 86400.0, ga, se))
        first_ga = ga if first_ga is None else first_ga
        last_ga, last_at = ga, r["finished_at"]
    out = {"monthly_gain": None, "se": None, "runs": len(pts), "trend": None,
           "current_alignment": round(last_ga, 3) if last_ga is not None else None,
           "start_alignment": round(first_ga, 3) if first_ga is not None else None,
           "as_of": last_at.date().isoformat() if last_at else None}
    if len(pts) < 2:
        out["basis"] = "need >=2 audits for measured velocity"
        return out
    tr = _tf.fit_trend(pts, min_span_days=TIMELINE_MIN_SPAN_DAYS, point_sd_floor=TIMELINE_POINT_SD_GA)
    span = round(pts[-1][0] - pts[0][0])
    out["span_days"] = span
    if tr is None:
        # audits days apart can't show a real pace (a 1-day gap x30 inflates noise 30-fold)
        out["basis"] = (f"audits only {span} day(s) apart; need >= {TIMELINE_MIN_SPAN_DAYS} days "
                        "for a measured pace")
        return out
    out.update({"monthly_gain": round(tr.slope, 4), "se": round(tr.se, 4), "trend": tr,
                "basis": f"pace fitted over {tr.n} audits across {span} days for this business"})
    return out


# ----------------------------------------------------------------------------
# Combine -> phased range + confidence
# ----------------------------------------------------------------------------
def estimate(business_id: int, quiet: bool = False) -> dict:
    with db() as conn:
        biz = conn.execute("SELECT name FROM businesses WHERE id=%s", (business_id,)).fetchone()
        if not biz:
            raise SystemExit(f"No business id {business_id}")
        ent = _entrenchment(conn, business_id)
        thr = _throughput(conn, business_id)
        vel = _observed_velocity(conn, business_id)

        # current alignment (start point)
        cur = vel.get("current_alignment")
        if cur is None:
            from . import audit_runs
            _rid = audit_runs.latest_display_run(conn, business_id)
            if _rid:
                v = conn.execute("SELECT AVG(goal_alignment) g FROM answers WHERE run_id=%s "
                                 "AND NOT COALESCE(failed,false) AND NOT COALESCE(entity_confusion,false)",
                                 (_rid,)).fetchone()["g"]
                cur = float(v) if v is not None else 0.0
            else:
                cur = 0.0

    # Primary-challenge profile: an awareness gap (a void to fill) closes FASTER than
    # an entrenched negative narrative (citations to out-produce). Opens its own
    # connection, so call it after the read block above closes.
    chal = challenge_profile(business_id, quiet=True)
    void_fill_factor = float(chal.get("void_fill_factor", 1.0))

    remaining = max(0.0, DOMINANCE_TARGET - cur)

    # --- the pace: the baseline model, then the business's own measured pace blended in ---
    # Baseline: literature gain, slowed by entrenchment, scaled by shipped-vs-planned content and the
    # challenge profile's void-fill factor (awareness gaps fill faster than negatives crowd out).
    entrench_drag = 1.0 - 0.6 * ent["grade"]            # 0.4 .. 1.0
    prior = BASE_MONTHLY_GAIN * entrench_drag * thr["multiplier"] * void_fill_factor
    tr = vel.get("trend")
    pace, pace_sd, measured_w = _tf.blend(prior, _tf.PRIOR_SD_FRAC * prior,
                                          tr.slope if tr else None, tr.se if tr else None)
    stalled = _tf.is_stalled(tr)
    confidence = _tf.confidence(pace, pace_sd, measured_w, tr.n if tr else 0)
    if tr is None:
        gain_basis = (f"baseline model (no measured pace yet); challenge={chal.get('profile')} "
                      f"(void-fill x{void_fill_factor}); plan shipping x{thr['multiplier']}")
    else:
        gain_basis = (f"{round(measured_w * 100)}% your measured pace over {tr.n} audits, "
                      f"{round((1 - measured_w) * 100)}% the baseline model")
    if stalled:
        confidence = "low"
        gain_basis += " -- measured pace is flat or falling"

    today = date.today()
    if stalled and remaining > 0:
        projection = {k: _tf._window(None, TIMELINE_MONTHS_CAP)
                      for k in ("optimistic", "expected", "conservative")}
    else:
        projection = _tf.project(remaining, pace, pace_sd, months_cap=TIMELINE_MONTHS_CAP)
    # Phase 3 follow-up: a cap date driven by a near-zero MEASURED pace is not a forecast -> no date
    too_slow = remaining > 0 and not stalled and _tf.beyond_cap(projection, measured_w)
    if too_slow:
        projection = {k: _tf._window(None, TIMELINE_MONTHS_CAP)
                      for k in ("optimistic", "expected", "conservative")}
    expected_gain = pace

    result = {
        "business": biz["name"],
        "generated": today.isoformat(),
        "current_alignment": round(cur, 3),
        "dominance_target": DOMINANCE_TARGET,
        "remaining_gap": round(remaining, 3),
        "monthly_gain_estimate": round(expected_gain, 4),
        "gain_basis": gain_basis,
        "confidence": confidence,
        "challenge": chal,
        "monthly_gain_sd": round(pace_sd, 4),
        "measured_weight": round(measured_w, 2),
        "start_alignment": vel.get("start_alignment"),
        "as_of": vel.get("as_of"),
        "slip_weeks": thr.get("slip_weeks", 0),
        "projection": projection,
        "drivers": {"entrenchment": ent, "plan_throughput": thr,
                    "observed_velocity": {k: v for k, v in vel.items() if k != "trend"},
                    "challenge_profile": chal},
        "disclaimer": (
            "This is a PROJECTION, not a guarantee. It estimates how long until the "
            "accurate narrative DOMINATES what AI assistants surface (drowning out, not "
            "removing, the negatives). Confidence is low at baseline and rises as this "
            "business's own measured velocity accumulates. AI-platform behavior and "
            "competitor activity can shift the timeline."
        ),
    }
    result["on_track"] = not stalled and not too_slow and not thr.get("slip_weeks")
    if remaining <= 0:
        result["status"] = "Target already met -- focus shifts to holding/defending the position."
    elif stalled:
        result["status"] = ("Not on track: your measured score has been flat or falling across "
                            "your audits, so no date can be given until it starts rising again.")
    elif too_slow:
        result["status"] = (f"Not on track: at your measured pace this goal is more than "
                            f"{int(TIMELINE_MONTHS_CAP)} months away, so no date is shown.")
    elif projection["expected"].get("open_ended"):
        result["on_track"] = False
        result["status"] = ("No date yet: your audits so far move in different directions, so the "
                            "pace can't be measured reliably. The next audit should settle it.")
    elif thr.get("slip_weeks"):
        result["status"] = (f"Behind plan: planned content is about {thr['slip_weeks']} week(s) "
                            "behind its scheduled dates, which slows the projected date.")
    if not quiet:
        print(json.dumps(result, indent=2, default=str))
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description="Timeline estimator (range-based projection)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("estimate"); e.add_argument("--business-id", type=int, required=True)
    args = ap.parse_args()
    if args.cmd == "estimate":
        estimate(args.business_id)


if __name__ == "__main__":
    main()
