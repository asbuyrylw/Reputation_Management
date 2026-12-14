"""Audit: every place that turns data into a DATE or a time-to-goal must (a) fit the pace over all
measurements via trend_fit or take its pace from one that does, (b) cap its months, and (c) carry no
fixed x0.65 / x1.75 range or two-point slope. Prints found / total.  Run: python _audit_timeline_estimators.py"""
import pathlib
import re

R = pathlib.Path(__file__).parent / "rep_engine"
# (file, what it produces, a regex that must match for 'uses fitted pace', a regex that must match for 'capped')
MEMBERS = [
    ("timeline_estimator.py", "AI-visibility time to goal", r"_tf\.fit_trend|_tf\.blend", r"months_cap=TIMELINE_MONTHS_CAP"),
    ("local_seo_goals.py", "local page-1 time to goal", r"_tf\.fit_trend", r"months_cap=LOCAL_SEO_MONTHS_CAP"),
    ("acceleration_advisor.py", "lever / scenario windows", r'te\.estimate|est\["monthly_gain_estimate"\]', r"TIMELINE_MONTHS_CAP"),
    ("roi_predictor.py", "ROI horizon_weeks", r"learned_baseline|bl_gain", r"min\(horizon_weeks, round\(_HORIZON_MONTHS_CAP"),
    ("strategy_generator.py", "plan expected_timeline copy", r"see Time to Goal", r"see Time to Goal"),
]
BAD = [(r"\*\s*0\.65\b", "fixed x0.65 range"), (r"\*\s*1\.75\b", "fixed x1.75 range"),
       (r"runs\[0\].*runs\[-1\]|history\[0\][^\n]*\n[^\n]*history\[-1\]", "two-point slope")]
ok = 0
for f, what, fitted, capped in MEMBERS:
    src = (R / f).read_text(encoding="utf-8")
    probs = [lbl for pat, lbl in BAD if re.search(pat, src)]
    if not re.search(fitted, src):
        probs.append("pace not from a fitted estimate")
    if not re.search(capped, src):
        probs.append("no months cap")
    ok += not probs
    print(f"{'OK  ' if not probs else 'FAIL'} {f:26} {what:32} {', '.join(probs)}")
print(f"{ok} / {len(MEMBERS)} date producers clean")
