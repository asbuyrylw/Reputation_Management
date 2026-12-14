"""Phase 3 (accurate timeline): one shared way to turn a measured history into a pace and a range.

Used by timeline_estimator (AI-visibility goal, goal_alignment per month) and local_seo_goals
(page-one rate per month). Replaces the old two-point slope and the fixed x0.65 / x1.75 range:

  fit_trend   -- a weighted least-squares slope over EVERY measurement, with its standard error.
                 Each point is weighted by its own measurement noise (an audit's +/- range, a
                 rank check's sample size), so a noisy point moves the line less.
  blend       -- combines that measured slope with the starting assumption (the baseline model),
                 each weighted by how certain it is. One noisy early audit barely moves the
                 estimate; a long, steady history takes over completely.
  project     -- months to the goal for the expected pace and for an 80% range around it. If the
                 slow end of the range is not moving forward, there is no conservative date
                 ("open-ended"); if the measured pace is clearly flat or falling, no date at all.

Pure functions, no DB. Every knob is env-tunable with a safe default.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Optional, Sequence

# z for the 80% range shown to the owner (10% chance faster than "optimistic", 10% slower than
# "conservative"). 80% rather than 95%: a 95% range on a reputation timeline is too wide to act on.
_Z_RANGE = float(os.getenv("TIMELINE_RANGE_Z", "1.2816"))
# How uncertain the baseline (no-data) pace is, as a share of itself. 0.75 = the true pace could
# easily be anywhere from a quarter to 1.75x the assumption -- the old fixed range, now explicit.
PRIOR_SD_FRAC = float(os.getenv("TIMELINE_PRIOR_SD_FRAC", "0.75"))
# Confidence labels from the relative uncertainty of the blended pace (sd / pace).
_HIGH_REL_SD = float(os.getenv("TIMELINE_HIGH_REL_SD", "0.35"))
_MEDIUM_REL_SD = float(os.getenv("TIMELINE_MEDIUM_REL_SD", "0.70"))


@dataclass
class Trend:
    slope: float          # units per 30 days
    se: float             # standard error of the slope, same units
    n: int                # points used
    span_days: float      # first -> last point
    start: float          # fitted value at the first point
    current: float        # fitted value at the last point (less noisy than the raw last point)
    last_raw: float       # the raw last measurement


def fit_trend(points: Sequence[tuple[float, float, Optional[float]]],
              *, min_span_days: float, point_sd_floor: float) -> Optional[Trend]:
    """`points` = (day offset, value, sd of that value or None), any order.

    Returns None when there are fewer than 2 points or they span less than `min_span_days`
    (two measurements days apart cannot show a pace). `point_sd_floor` is the smallest noise any
    single measurement is assumed to carry -- it keeps a 2-point fit (no residuals) honest."""
    pts = sorted((float(d), float(v), s) for d, v, s in points if v is not None)
    if len(pts) < 2:
        return None
    span = pts[-1][0] - pts[0][0]
    if span < min_span_days:
        return None
    floor = max(float(point_sd_floor), 1e-9)
    w = [1.0 / max(s or 0.0, floor) ** 2 for _, _, s in pts]
    sw = sum(w)
    xbar = sum(wi * d for wi, (d, _, _) in zip(w, pts)) / sw
    ybar = sum(wi * v for wi, (_, v, _) in zip(w, pts)) / sw
    sxx = sum(wi * (d - xbar) ** 2 for wi, (d, _, _) in zip(w, pts))
    if sxx <= 0:
        return None
    slope_day = sum(wi * (d - xbar) * (v - ybar) for wi, (d, v, _) in zip(w, pts)) / sxx
    # Standard error: the larger of (a) what the stated per-point noise implies and (b) what the
    # scatter around the line shows (only measurable with 3+ points). Never trust a perfect fit.
    se_day = math.sqrt(1.0 / sxx)
    n = len(pts)
    if n >= 3:
        resid = [v - (ybar + slope_day * (d - xbar)) for d, v, _ in pts]
        chi2 = sum(wi * r * r for wi, r in zip(w, resid)) / (n - 2)
        se_day *= math.sqrt(max(1.0, chi2))
    start = ybar + slope_day * (pts[0][0] - xbar)
    current = ybar + slope_day * (pts[-1][0] - xbar)
    return Trend(slope=slope_day * 30.0, se=se_day * 30.0, n=n, span_days=span,
                 start=start, current=current, last_raw=pts[-1][1])


def blend(prior_mu: float, prior_sd: float, obs_mu: Optional[float],
          obs_se: Optional[float]) -> tuple[float, float, float]:
    """Precision-weighted mean of the baseline pace and the measured pace.
    Returns (pace, sd, weight given to the measurement 0..1)."""
    prior_sd = max(prior_sd, 1e-9)
    if obs_mu is None or obs_se is None:
        return prior_mu, prior_sd, 0.0
    obs_se = max(obs_se, 1e-9)
    wp, wo = 1.0 / prior_sd ** 2, 1.0 / obs_se ** 2
    mu = (prior_mu * wp + obs_mu * wo) / (wp + wo)
    return mu, math.sqrt(1.0 / (wp + wo)), wo / (wp + wo)


def is_stalled(trend: Optional[Trend]) -> bool:
    """The measured pace is clearly not positive: even the hopeful end of its 80% range is at or
    below zero. A noisy, merely-unclear history is NOT a stall -- it just widens the range."""
    return trend is not None and trend.slope + _Z_RANGE * trend.se <= 0


def confidence(pace: float, sd: float, measured_weight: float, n_points: int) -> str:
    """'high' only with 3+ measurements that carry most of the estimate AND a tight range;
    'medium' when the measurement contributes and the range is moderate; else 'low'."""
    if pace <= 0:
        return "low"
    rel = sd / pace
    if n_points >= 3 and measured_weight >= 0.5 and rel <= _HIGH_REL_SD:
        return "high"
    if n_points >= 2 and measured_weight >= 0.25 and rel <= _MEDIUM_REL_SD:
        return "medium"
    return "low"


def beyond_cap(projection: dict, measured_weight: float) -> bool:
    """True when the expected date exists only because of the months cap AND the business's own
    measurements drive the estimate. Then the cap date is not a forecast: at the measured pace the
    goal is further away than we will date. (With mostly-assumed pace, the capped date stays and is
    labelled 'or later'.)"""
    exp = projection.get("expected") or {}
    return bool(exp.get("capped")) and not exp.get("open_ended") and measured_weight >= 0.5


def project(remaining: float, pace: float, sd: float, *, months_cap: float) -> dict:
    """Months to close `remaining` at the expected pace and at the ends of the 80% range.
    A window whose pace is <= 0 has no date (months None, open_ended True)."""
    def months(rate: float) -> Optional[float]:
        if remaining <= 0:
            return 0.0
        if rate <= 0:
            return None
        return remaining / rate
    return {
        "optimistic": _window(months(pace + _Z_RANGE * sd), months_cap),
        "expected": _window(months(pace), months_cap),
        "conservative": _window(months(pace - _Z_RANGE * sd), months_cap),
    }


def _window(m: Optional[float], cap: float) -> dict:
    from datetime import date, timedelta
    if m is None:
        return {"months": None, "weeks": None, "target_date": None, "capped": True, "open_ended": True}
    capped = m > cap
    m = min(m, cap)
    weeks = round(m * 4.345)
    return {"months": round(m, 1), "weeks": weeks,
            "target_date": (date.today() + timedelta(weeks=weeks)).isoformat(),
            "capped": capped, "open_ended": False}
