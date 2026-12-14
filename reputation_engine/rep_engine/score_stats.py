"""
Score noise model + like-for-like run comparison (accuracy Phase 2.1 / 2.2)
==========================================================================
An audit asks each (prompt, engine) "cell" a few times and averages goal_alignment
(-1..+1, shown as 0-100). Engines answer differently on a re-ask, so a headline that
moved 3 points may be noise. This module puts a range on every score and decides
whether a change between two audits is real, using ONLY what both audits measured.

- `run_stats(cells)`  -> score (0-100), `ci` (+/- points, 95%), cell/answer counts.
  The range is the standard error of the per-cell means (cells are the independent
  units; samples inside a cell are correlated), times 1.96, on the 0-100 scale.
- `compare(prev, cur)` -> paired difference over the cells BOTH runs answered, with
  its own 95% range and a verdict: 'up' | 'down' | 'noise' | 'insufficient'. Pairing
  removes question-mix and engine-mix effects, so adding an engine or changing the
  prompt battery can't masquerade as a reputation change.
- `fingerprint_changes(a, b)` -> human-readable list of what differs between the two
  runs' setups (engines, models, judge, prompt set), so a chart can mark the break.

Pure functions over plain dicts; the DB helper `run_cells` feeds them.
"""

from __future__ import annotations

import hashlib
import math
from typing import Iterable, Optional

# goal_alignment spans 2 units (-1..+1) = 100 points.
_POINTS_PER_UNIT = 50.0
_Z95 = 1.96
# Below this many shared cells a paired verdict is not meaningful.
MIN_SHARED_CELLS = 5

Cell = tuple[str, str]  # (prompt, engine)


def _sd(xs: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    m = sum(xs) / n
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))


def to_points(ga: Optional[float]) -> Optional[int]:
    """goal_alignment (-1..+1) -> 0-100 score (same formula as the console's repScore)."""
    return round((float(ga) + 1) / 2 * 100) if ga is not None else None


def run_stats(cells: dict[Cell, tuple[float, int]]) -> dict:
    """`cells` maps (prompt, engine) -> (mean goal_alignment, n answers in the cell).

    Returns score (0-100, answer-weighted like the existing headline), ci (+/- points),
    n_cells, n_answers. ci is None when fewer than 2 cells exist (no spread to measure)."""
    if not cells:
        return {"score": None, "ci": None, "n_cells": 0, "n_answers": 0}
    n_ans = sum(n for _, n in cells.values())
    ga = sum(m * n for m, n in cells.values()) / n_ans if n_ans else None
    means = [m for m, _ in cells.values()]
    ci = None
    if len(means) >= 2:
        ci = round(_Z95 * _sd(means) / math.sqrt(len(means)) * _POINTS_PER_UNIT, 1)
    return {"score": to_points(ga), "ci": ci, "n_cells": len(cells), "n_answers": n_ans}


def compare(prev: dict[Cell, tuple[float, int]], cur: dict[Cell, tuple[float, int]]) -> dict:
    """Paired, like-for-like change between two runs over their SHARED cells.

    delta and ci are in points. verdict: 'up'/'down' when |delta| exceeds its 95% range,
    'noise' when it doesn't, 'insufficient' with fewer than MIN_SHARED_CELLS shared."""
    shared = sorted(set(prev) & set(cur))
    out = {"shared_cells": len(shared), "prev_cells": len(prev), "cur_cells": len(cur),
           "delta": None, "ci": None, "verdict": "insufficient"}
    if len(shared) < MIN_SHARED_CELLS:
        return out
    diffs = [cur[c][0] - prev[c][0] for c in shared]
    mean = sum(diffs) / len(diffs)
    half = _Z95 * _sd(diffs) / math.sqrt(len(diffs))
    out["delta"] = round(mean * _POINTS_PER_UNIT, 1)
    out["ci"] = round(half * _POINTS_PER_UNIT, 1)
    if abs(mean) > half and abs(mean) * _POINTS_PER_UNIT >= 0.5:
        out["verdict"] = "up" if mean > 0 else "down"
    else:
        out["verdict"] = "noise"
    return out


def is_branded(prompt: str, name: str) -> bool:
    """A prompt is 'branded' when it names the business (case-insensitive)."""
    n = (name or "").strip().lower()
    return bool(n) and n in (prompt or "").lower()


def branded_split(cells: dict[Cell, tuple[float, int]], name: str) -> dict:
    """Phase 2.5: the score for searches that NAME the business vs searches that don't (category /
    'best X near me' / price / complaints). Blending them hides an invisible-in-category business
    behind good branded answers. Each side gets its own run_stats (score, ci, counts)."""
    b = {c: v for c, v in cells.items() if is_branded(c[0], name)}
    u = {c: v for c, v in cells.items() if not is_branded(c[0], name)}
    return {"branded": run_stats(b), "unbranded": run_stats(u)}


def prompt_set_hash(prompts: Iterable[str]) -> str:
    """Stable short hash of the question set (order-insensitive)."""
    h = hashlib.sha256("\n".join(sorted({(p or "").strip() for p in prompts})).encode())
    return h.hexdigest()[:12]


_FP_LABELS = {"engines": "engines", "models": "answer models", "judge": "grader model",
              "judge_prompt": "grading rules", "prompt_set": "question set",
              "samples": "samples per question"}


def fingerprint_changes(a: Optional[dict], b: Optional[dict]) -> list[str]:
    """What changed from setup `a` (earlier run) to `b` (later run). Keys missing from
    either side (older runs recorded before fingerprints) are not reported as changes."""
    if not a or not b:
        return []
    out: list[str] = []
    for k, label in _FP_LABELS.items():
        va, vb = a.get(k), b.get(k)
        if va is None or vb is None or va == vb:
            continue
        if isinstance(va, dict) and isinstance(vb, dict):
            moved = sorted(e for e in set(va) | set(vb) if va.get(e) != vb.get(e))
            out.append(f"{label} changed ({', '.join(moved)})")
        elif isinstance(va, list) and isinstance(vb, list):
            added, removed = sorted(set(vb) - set(va)), sorted(set(va) - set(vb))
            parts = ([f"+{', +'.join(added)}"] if added else []) + ([f"-{', -'.join(removed)}"] if removed else [])
            out.append(f"{label} changed ({'; '.join(parts)})")
        else:
            out.append(f"{label} changed")
    return out


def run_cells(conn, run_id: int) -> dict[Cell, tuple[float, int]]:
    """Per-(prompt, engine) mean goal_alignment for one run, using the SAME exclusions as the
    headline score: failed rows and wrong-entity answers are left out (answer_flags)."""
    try:
        from .answer_flags import NOT_WRONG_ENTITY_SQL as _NWE
    except ImportError:  # pragma: no cover
        from answer_flags import NOT_WRONG_ENTITY_SQL as _NWE  # type: ignore
    rows = conn.execute(
        "SELECT prompt, engine, AVG(goal_alignment) m, COUNT(*) n FROM answers "  # nosec B608
        f"WHERE run_id=%s AND NOT COALESCE(failed,false) AND goal_alignment IS NOT NULL AND {_NWE} "
        "GROUP BY prompt, engine", (run_id,)).fetchall()
    return {(r["prompt"], r["engine"]): (float(r["m"]), int(r["n"])) for r in rows}
