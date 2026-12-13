"""Class audit: every query that picks AI-audit runs must exclude failed/aborted runs.

A failed audit still gets ``finished_at`` set (ai_state_audit marks it ``status='failed'``), so a
query that only checks ``finished_at IS NOT NULL`` counts failed runs in scores, trends, deltas and
attribution. This script finds every SQL statement in rep_engine/ that selects from audit_runs with
``finished_at IS NOT NULL`` and reports which ones also require ``status='complete'`` (directly or via
the shared audit_runs guard).

Run:  python scripts/_audit_run_status.py      (prints "N of M run queries unguarded"; exit 1 if N>0)
"""
from __future__ import annotations

import io
import pathlib
import sys
import tokenize

ROOT = pathlib.Path(__file__).resolve().parents[1] / "rep_engine"

# Statements that intentionally look at non-complete runs (alerts about failures, crash recovery).
ALLOW = {
    ("notifications.py", "failed_count"),   # alerts on runs that HAD failures
    ("notifications.py", "48 hours"),       # "audit finished" notification feed
    ("ai_state_audit.py", "in_progress"),   # startup recovery UPDATE
}


def statements(text: str):
    """Yield (line_no, sql) for each run of adjacent string literals (one implicitly-concatenated SQL
    string) that contains ``finished_at IS NOT NULL``. Comments and docstrings are skipped."""
    toks = list(tokenize.generate_tokens(io.StringIO(text).readline))
    group, first_line = [], 0
    def flush():
        sql = " ".join(group)
        if "finished_at IS NOT NULL" in sql:
            return first_line, sql
        return None
    skip = {tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT}
    prev_sig = None
    for t in toks:
        if t.type == tokenize.STRING:
            lit = t.string
            is_doc = lit.lstrip("rbfuRBFU").startswith(('"""', "\'\'\'"))
            if is_doc and prev_sig in (None, ":", "NEWLINE"):
                continue
            if not group:
                first_line = t.start[0]
            group.append(lit)
        elif t.type in skip:
            if t.type == tokenize.NEWLINE:
                prev_sig = "NEWLINE"
            continue
        else:
            if group:
                r = flush()
                if r:
                    yield r
                group = []
            prev_sig = t.string
    if group:
        r = flush()
        if r:
            yield r


def main() -> int:
    total = unguarded = 0
    rows = []
    for path in sorted(ROOT.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for line_no, chunk in statements(text):
            if path.name == "audit_runs.py" or "audit_runs" not in chunk and "_FULL" not in chunk:
                continue
            if any(path.name == f and key in chunk for f, key in ALLOW):
                continue
            total += 1
            ok = "complete" in chunk
            if not ok:
                unguarded += 1
            rows.append((ok, f"{path.relative_to(ROOT.parent)}:{line_no}"))
    # the shared guard constants in audit_runs.py
    ar = (ROOT / "audit_runs.py").read_text(encoding="utf-8")
    for name in ("_AI_FINISHED", "_FULL"):
        line = next(l for l in ar.splitlines() if l.startswith(name + " ="))
        total += 1
        ok = "complete" in line or (name == "_FULL" and "_AI_FINISHED" in line and "complete" in
                                     next(l for l in ar.splitlines() if l.startswith("_AI_FINISHED =")))
        unguarded += 0 if ok else 1
        rows.append((ok, f"rep_engine/audit_runs.py:{name}"))
    for ok, where in rows:
        print(("ok        " if ok else "UNGUARDED ") + where)
    print(f"{unguarded} of {total} run queries unguarded (count failed runs)")
    return 1 if unguarded else 0


if __name__ == "__main__":
    sys.exit(main())
