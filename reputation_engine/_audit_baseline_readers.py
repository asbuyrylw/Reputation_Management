"""Class audit: every module that compares a score ACROSS audits must go through
audit_runs.same_baseline, so reworded questions never read as progress or decline.
Also prints, for a sample business, which scored questions name it without saying which one it is.
Run: python _audit_baseline_readers.py   (no DB, no network). Exit 1 on any gap."""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).parent / "rep_engine"
sys.path.insert(0, str(ROOT.parent))
# Picks two or more AI audits and compares them.
COMPARES = re.compile(r"recent_full_runs\(conn, business_id, limit=2|len\(runs\) < 2|zip\(runs, runs\[1:\]\)|"
                      r"series\[-1\]\[\"score\"\]|pts, t0 = \[\], None|_run_series\(|run_before")
# Compare the SAME question in both audits (or aren't AI-audit scores), so wording can't move them.
EXEMPT = {
    "answer_changes.py": "pairs identical questions",
    "audit_runs.py": "defines the helper",
    "external_signals.py": "not AI audits", "gbp_reviews.py": "not AI audits",
}
found = ok = 0
for p in sorted(ROOT.rglob("*.py")):
    src = p.read_text(encoding="utf-8")
    if p.name in EXEMPT or "audit_runs" not in src or not COMPARES.search(src):
        continue
    found += 1
    good = bool(re.search(r"same_baseline|new_baseline", src))
    ok += good
    print("OK  " if good else "GAP ", p.relative_to(ROOT))
print(f"{ok} / {found} cross-audit readers respect the question baseline ({len(EXEMPT)} exempt)")

from rep_engine import ai_state_audit as m  # noqa: E402
from rep_engine import anchored_prompts as ap  # noqa: E402

B = {"name": "Team Unstoppable", "geo": "Cincinnati, OH", "industry": "financial_services",
     "services": "financial services, term life insurance", "contested_terms": "MLM, scam, income disclosure"}
named = [q for q, _, _ in m.build_prompt_battery_lensed(B) if B["name"].lower() in q.lower()]
bare = [q for q in named if not ap.is_anchored(q, B)]
for q in named:
    print("    ", q)
print(f"{len(named) - len(bare)} / {len(named)} scored questions that name the business say which one")
sys.exit(0 if ok == found and not bare else 1)
