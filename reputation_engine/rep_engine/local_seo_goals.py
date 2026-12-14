"""Local-SEO goal + timeline.

A first-class "get to page 1 of Google" goal that mirrors the AI-reputation timeline
(timeline_estimator) but for LOCAL search rankings. Reads the local_rankings history and
projects when the business will rank on page one for most of its category-local searches
("financial advisor in Cincinnati", "... near me"). Gracefully returns a no-data state until a
local-rank check has run (those need a SERP key).
"""

from __future__ import annotations

import json
import os

try:
    from .db import db
    from . import trend_fit as _tf
except ImportError:  # pragma: no cover
    from db import db  # type: ignore
    import trend_fit as _tf  # type: ignore

# Target: share of category-local searches where the business is on Google's first page.
LOCAL_SEO_TARGET = float(os.getenv("LOCAL_SEO_TARGET", "0.8"))
# Cap the cold-start estimate so the projected date stays believable (never multi-year on the hero).
LOCAL_SEO_MONTHS_CAP = float(os.getenv("LOCAL_SEO_MONTHS_CAP", "18"))
# Two measurements closer together than this cannot show a real pace (noise x30/days).
TIMELINE_MIN_SPAN_DAYS = int(os.getenv("TIMELINE_MIN_SPAN_DAYS", "14"))
# Last-resort monthly gain if EVERY grounded signal is unavailable (kept for backward compat). The
# normal cold-start path now uses the grounded _coldstart_months() model instead of this flat guess.
_BASE_MONTHLY_GAIN = float(os.getenv("LOCAL_SEO_BASE_GAIN", "0.06"))
# Smallest noise one rank check's page-one rate is assumed to carry (a handful of queries is noisy).
LOCAL_SEO_POINT_SD = float(os.getenv("LOCAL_SEO_POINT_SD", "0.05"))

# gain_basis emitted only when EVERY grounded cold-start signal was unavailable (the legacy flat
# guess). A stored goal carrying this basis predates the grounded cold-start model and is stale --
# the read-path uses it to self-heal (recompute + re-persist) on the next read.
LEGACY_GAIN_BASIS = "baseline model (no measured local velocity yet)"

_DISCLAIMER = (
    "This is a PROJECTION, not a guarantee. It estimates when you'll rank on Google's first "
    "page for most of your local category searches. Confidence is low until your own measured "
    "rank movement accumulates across local-rank checks, and Google/competitor activity can "
    "shift the timeline."
)


def _page_one_rate_by_run(conn, business_id: int) -> list[tuple]:
    """(run_id, time, page-one rate, n queries) for the subject per local-rank run, oldest first."""
    rows = conn.execute(
        "SELECT run_id, MIN(created_at) AS ts, COUNT(*) AS n, "
        "AVG(CASE WHEN on_page_one THEN 1.0 ELSE 0.0 END) AS rate "
        "FROM local_rankings WHERE business_id=%s AND is_subject "
        "GROUP BY run_id ORDER BY MIN(created_at)",
        (business_id,),
    ).fetchall()
    return [(r["run_id"], r["ts"], float(r["rate"]), int(r["n"] or 0))
            for r in rows if r["rate"] is not None]


def _history_points(history: list[tuple]) -> list[tuple]:
    """(day offset, rate, sd) per check; sd = binomial noise of a rate measured on n queries."""
    if not history:
        return []
    t0 = history[0][1]
    out = []
    for _rid, ts, rate, n in history:
        sd = (rate * (1 - rate) / n) ** 0.5 if n else None
        out.append(((ts - t0).total_seconds() / 86400.0, rate, sd))
    return out


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _coldstart_months(business_id: int, summ: dict, cur: float, target: float) -> tuple[float, str]:
    """Research-grounded time-to-page-1 (in months) for when we have NO measured local velocity yet
    -- so the first estimate is defensible, not a flat guess.

    Anchored to published local-SEO ranking timelines: local-pack visibility ~2-4mo, organic map
    ~4-6mo, new/cold or competitive 6-12+mo (Ahrefs 2025: <2% of new pages reach the top 10 within a
    year). We start from DISTANCE-to-page-1 (current average rank), then adjust for keyword DIFFICULTY
    and Google Business Profile STRENGTH (GBP + reviews are the primary/fastest local levers). Every
    signal is optional and None-safe -- a missing one is neutral, never an error.
    """
    avg_rank = summ.get("avg_organic_rank")
    # 1) distance -> base months (whole-journey anchor from the current position)
    if avg_rank is not None:
        ar = float(avg_rank)
        base = 3.0 if ar <= 12 else 5.0 if ar <= 20 else 8.0 if ar <= 30 else 11.0
    else:
        # nothing ranks yet -> lean on how much of page 1 is already won
        base = 4.0 if cur >= 0.5 else 6.0 if cur >= 0.25 else 8.0 if cur > 0 else 11.0
    # shorten as current progress approaches the target
    base *= _clamp((target - cur) / target, 0.15, 1.0) if target > 0 else 1.0

    # 2) keyword-difficulty multiplier (0-100 competition index -> 0.75x easy .. 1.65x hard)
    kd = None
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT AVG(keyword_difficulty) AS kd FROM target_keywords "
                "WHERE business_id=%s AND keyword_difficulty IS NOT NULL", (business_id,)).fetchone()
        kd = float(row["kd"]) if row and row["kd"] is not None else None
    except Exception:  # noqa: BLE001 -- difficulty is optional
        kd = None
    difficulty_mult = 1.0 if kd is None else _clamp(0.75 + (kd / 100.0) * 0.9, 0.75, 1.65)
    # Be honest when there's no metrics provider: a null difficulty means UNMEASURED, not "easy".
    # We still apply a neutral 1.0x, but say so plainly instead of implying we measured it.
    difficulty_txt = ("keyword difficulty (not available)" if kd is None
                      else f"keyword difficulty (×{difficulty_mult:.2f})")

    # 3) Google Business Profile strength (the primary local ranking factor; complete + reviewed = faster)
    gbp_mult = 1.0
    try:
        try:
            from . import gbp_reviews as _gbp
        except ImportError:  # pragma: no cover
            import gbp_reviews as _gbp  # type: ignore
        curr = (_gbp.latest(business_id) or {}).get("current")
        if not curr:
            gbp_mult = 1.2                      # no GBP found -> slower
        else:
            rc = int(curr.get("review_count") or 0)
            rt = float(curr.get("rating") or 0)
            if rc >= 10 and rt >= 4.0:
                gbp_mult = 0.80                 # credible, active profile -> faster
            elif rc < 5 or rt < 3.5:
                gbp_mult = 1.10                 # thin/weak profile
    except Exception:  # noqa: BLE001 -- GBP is optional
        gbp_mult = 1.0
    gbp_mult = _clamp(gbp_mult, 0.7, 1.3)

    months = _clamp(base * difficulty_mult * gbp_mult, 1.0, LOCAL_SEO_MONTHS_CAP)
    rank_txt = f"~#{round(float(avg_rank))}" if avg_rank is not None else "not yet ranking"
    basis = (f"your current local rank ({rank_txt}), {difficulty_txt} "
             f"and Google Business Profile strength (×{gbp_mult:.2f}), anchored to typical local-SEO "
             f"ranking timelines")
    return months, basis


def estimate(business_id: int, quiet: bool = False, persist: bool = False) -> dict:
    """Project the time to reach the page-one target. persist=True stores a local_seo_goals row
    (use from a job, never from a GET request)."""
    try:
        from . import local_seo as _ls
    except ImportError:  # pragma: no cover
        import local_seo as _ls  # type: ignore
    latest = _ls.latest(business_id) or {}
    summ = latest.get("summary") or {}
    cur = summ.get("page_one_rate")
    target = LOCAL_SEO_TARGET
    target_searches = [q.get("query") for q in (latest.get("queries") or []) if q.get("query")][:8]

    if cur is None:
        result = {
            "business": latest.get("business"),
            "current_page_one_rate": None,
            "target_page_one_rate": target,
            "no_data": True,
            "target_searches": target_searches,
            "note": "Run a local-rank check (needs a SERP key) to start this projection.",
            "disclaimer": _DISCLAIMER,
        }
        if not quiet:
            print(json.dumps(result, indent=2, default=str))
        return result

    with db() as conn:
        history = _page_one_rate_by_run(conn, business_id)

    remaining = max(0.0, target - cur)

    # 1) the starting assumption: research-grounded cold-start months -> a monthly pace
    try:
        cs_months, cs_basis = _coldstart_months(business_id, summ, cur, target)
        prior = max(remaining / cs_months, 1e-4) if remaining > 0 else _BASE_MONTHLY_GAIN
    except Exception:  # noqa: BLE001 -- never let optional-signal reads break the projection
        prior, cs_basis = _BASE_MONTHLY_GAIN, LEGACY_GAIN_BASIS
    # 2) the measured pace over EVERY local-rank check, each weighted by its own noise
    tr = _tf.fit_trend(_history_points(history), min_span_days=TIMELINE_MIN_SPAN_DAYS,
                       point_sd_floor=LOCAL_SEO_POINT_SD)
    monthly_gain, pace_sd, measured_w = _tf.blend(prior, _tf.PRIOR_SD_FRAC * prior,
                                                  tr.slope if tr else None, tr.se if tr else None)
    stalled = _tf.is_stalled(tr)
    confidence = "low" if stalled else _tf.confidence(monthly_gain, pace_sd, measured_w,
                                                      tr.n if tr else 0)
    if tr is None:
        basis = cs_basis
    else:
        basis = (f"{round(measured_w * 100)}% your measured local-rank movement over {tr.n} checks, "
                 f"{round((1 - measured_w) * 100)}% {cs_basis}")
    if stalled:
        basis += " -- measured rankings are flat or falling"

    if stalled and remaining > 0:
        projection = {k: _tf._window(None, LOCAL_SEO_MONTHS_CAP)
                      for k in ("optimistic", "expected", "conservative")}
    else:
        projection = _tf.project(remaining, monthly_gain, pace_sd, months_cap=LOCAL_SEO_MONTHS_CAP)
    # Phase 3 follow-up: a cap date driven by a near-zero MEASURED pace is not a forecast -> no date
    too_slow = remaining > 0 and not stalled and _tf.beyond_cap(projection, measured_w)
    if too_slow:
        projection = {k: _tf._window(None, LOCAL_SEO_MONTHS_CAP)
                      for k in ("optimistic", "expected", "conservative")}

    result = {
        "business": latest.get("business"),
        "current_page_one_rate": round(cur, 3),
        "target_page_one_rate": target,
        "remaining_gap": round(remaining, 3),
        "avg_organic_rank": summ.get("avg_organic_rank"),
        "monthly_gain_estimate": round(monthly_gain, 4),
        "monthly_gain_sd": round(pace_sd, 4),
        "measured_weight": round(measured_w, 2),
        "start_page_one_rate": round(history[0][2], 3) if history else round(cur, 3),
        "checks": len(history),
        "gain_basis": basis,
        "confidence": confidence,
        "target_searches": target_searches,
        "projection": projection,
        "disclaimer": _DISCLAIMER,
    }
    result["on_track"] = not stalled and not too_slow
    if remaining <= 0:
        result["status"] = "Already on page 1 for most local searches -- focus on holding the position."
    elif stalled:
        result["status"] = ("Not on track: your local rankings have been flat or falling across your "
                            "checks, so no date can be given until they start rising again.")
    elif too_slow:
        result["status"] = (f"Not on track: at your measured local-rank pace, page 1 is more than "
                            f"{int(LOCAL_SEO_MONTHS_CAP)} months away, so no date is shown.")
    elif projection["expected"].get("open_ended"):
        result["on_track"] = False
        result["status"] = ("No date yet: your rank checks so far move in different directions, so "
                            "the pace can't be measured reliably. The next check should settle it.")

    if persist:
        try:
            with db() as conn:
                conn.execute(
                    "INSERT INTO local_seo_goals (business_id, run_id, goal) VALUES (%s,%s,%s)",
                    (business_id, latest.get("run_id"), json.dumps(result, default=str)),
                )
                conn.commit()
        except Exception:  # noqa: BLE001 -- persistence is best-effort
            pass

    if not quiet:
        print(json.dumps(result, indent=2, default=str))
    return result
