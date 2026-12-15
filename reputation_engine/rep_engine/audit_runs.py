"""
Canonical audit-run selectors
==============================
ONE place that decides "which run does this reader see", so the fast-tier / kind='ai_audit'
guards can never silently drift across the many inline pickers again (they did -- twice; see the
engine-hardening review). Three reader classes:

- FULL-run readers (deltas, trends, durable scores, attribution, learning, baselines): compare or
  persist ACROSS runs, so a thin 'fast' first-look run would produce a bogus delta. They exclude
  fast:  latest_full_run / recent_full_runs.
- DISPLAY readers (a single latest run for current-state KPIs): SHOW a fast run so a brand-new
  tenant sees their first-look score before the ~30-50 min full audit lands:  latest_display_run.
- SCORED / other readers (re-score or root-cause a specific run): a run_id is normally passed; the
  auto-latest fallback is kind-scoped + finished, fast-agnostic:  latest_scored_run.

Every helper scopes `kind='ai_audit' AND finished_at IS NOT NULL`. A competitor / local_rank run
is not an AI audit and deliberately leaves finished_at NULL, so it can never leak into any of
these. Helpers take an open connection (callers are already inside a `with db() as conn` block).
"""
from __future__ import annotations

import json
import re

# Canonical guard fragments -- kept as named constants so the intent is greppable and single-source.
_AI_FINISHED = "kind='ai_audit' AND finished_at IS NOT NULL AND status='complete'"
_FULL = _AI_FINISHED + " AND COALESCE(mode,'full')<>'fast'"
# `cols` is interpolated into SQL: allow only plain identifiers ("id, finished_at"), never request data.
_COLS_RE = re.compile(r"[a-z_][a-z0-9_]*(\s*,\s*[a-z_][a-z0-9_]*)*")


def battery_version(fingerprint) -> int:
    """The question-set version a run recorded; runs from before it was recorded are version 1."""
    if isinstance(fingerprint, str):
        try:
            fingerprint = json.loads(fingerprint)
        except ValueError:
            fingerprint = None
    try:
        return int((fingerprint or {}).get("battery_version") or 1)
    except (AttributeError, TypeError, ValueError):
        return 1


def same_baseline(conn, runs: list) -> list:
    """Keep only the runs that asked the SAME version of the questions as the newest one in `runs`
    (rows with an 'id'; order preserved). Every reader that compares a score ACROSS runs goes through
    this: when the questions are reworded as a set, the new score is a new starting point, and the
    difference from the old one is the wording, not progress."""
    if len(runs) < 2:
        return list(runs)
    ids = [r["id"] for r in runs]
    ver = {r["id"]: battery_version(r["fingerprint"]) for r in conn.execute(
        "SELECT id, fingerprint FROM audit_runs WHERE id = ANY(%s)", (ids,)).fetchall()}
    newest = ver.get(max(ids), 1)
    # contiguous tail only: an old run never rejoins if the wording is later switched back
    older_other = [i for i in ids if ver.get(i, 1) != newest]
    cut = max(older_other) if older_other else 0
    return [r for r in runs if r["id"] > cut]


def latest_full_run(conn, business_id: int, *, after: int | None = None) -> int | None:
    """Newest full (non-fast) ai_audit run id -- the pick for deltas / durable scores / baselines.
    `after` bounds it to runs strictly newer than a given run id (content_impact re-measure)."""
    sql = "SELECT id FROM audit_runs WHERE business_id=%s AND " + _FULL  # nosec B608
    params: list = [business_id]
    if after is not None:
        sql += " AND id > %s"
        params.append(after)
    sql += " ORDER BY id DESC LIMIT 1"
    r = conn.execute(sql, tuple(params)).fetchone()
    return r["id"] if r else None


def recent_full_runs(conn, business_id: int, *, limit: int | None = 2,
                     order: str = "desc", cols: str = "id") -> list:
    """The most recent full (non-fast) ai_audit runs, for a two-run delta (limit=2) or a full
    time-series (limit=None). `cols` lets a caller also select finished_at / started_at; `order`
    'asc' returns them chronologically. Rows are returned as-is (dict rows)."""
    o = "ASC" if order == "asc" else "DESC"
    if not _COLS_RE.fullmatch(cols or ""):
        raise ValueError(f"recent_full_runs: cols must be plain column names, got {cols!r}")
    sql = f"SELECT {cols} FROM audit_runs WHERE business_id=%s AND {_FULL} ORDER BY id {o}"  # nosec B608
    if limit is not None:
        sql += " LIMIT %s"
        return conn.execute(sql, (business_id, limit)).fetchall()
    return conn.execute(sql, (business_id,)).fetchall()


def latest_display_run(conn, business_id: int, *, require_complete: bool = False,
                       extra_sql: str = "", extra_params: tuple = ()) -> int | None:
    """Newest ai_audit run for a CURRENT-STATE display (per-engine/per-prompt KPIs, lenses,
    challenge, public teaser, COGS, citation SoV). A 'fast' first-look IS eligible so a brand-new
    tenant sees something. `extra_sql` appends a predicate (e.g. \"AND COALESCE(failed_count,0)>0\"
    or a freshness window) with its `extra_params`."""
    sql = "SELECT id FROM audit_runs WHERE business_id=%s AND " + _AI_FINISHED  # nosec B608
    params: list = [business_id]
    if require_complete:
        sql += " AND status='complete'"
    if extra_sql:
        if ";" in extra_sql or "--" in extra_sql:
            raise ValueError("latest_display_run: extra_sql must be a single code-defined predicate")
        sql += " " + extra_sql
        params.extend(extra_params)
    sql += " ORDER BY id DESC LIMIT 1"
    r = conn.execute(sql, tuple(params)).fetchone()
    return r["id"] if r else None


def latest_scored_run(conn, business_id: int) -> int | None:
    """Auto-latest fallback for re-score / root-cause / attach helpers (a run_id is normally
    passed explicitly). kind-scoped + finished, fast-agnostic -- a fast run is still scoreable and
    a valid attach target."""
    r = conn.execute(
        "SELECT id FROM audit_runs WHERE business_id=%s AND " + _AI_FINISHED +  # nosec B608
        " ORDER BY id DESC LIMIT 1", (business_id,)).fetchone()
    return r["id"] if r else None
