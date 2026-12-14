"""Audit: every way published content can fail to reach an AI engine must be CHECKED (ai_reach.py), and
the result must reach the places that act on it (gap model, plan, content credit, console).
Prints found / total.   Run: python _audit_ai_reach.py"""
import pathlib
import re

R = pathlib.Path(__file__).parent / "rep_engine"
src = lambda f: (R / f).read_text(encoding="utf-8") if (R / f).exists() else ""  # noqa: E731
reach = src("ai_reach.py")

# (failure mode, regex that must appear in ai_reach.py)
CHECKS = [
    ("robots.txt blocks an AI / search crawler", r"robots_access\(|can_fetch\("),
    ("CDN / firewall blocks a crawler's user-agent", r"firewall_blocked"),
    ("robots.txt Content-Signal (search / ai-input / ai-train)", r"parse_signals\("),
    ("llms.txt missing", r"/llms\.txt"),
    ("sitemap not reachable", r"/sitemap\.xml"),
    ("published page dead (HTTP status / redirect chain)", r"\"live\"\] = bool\(st and 200 <= st < 300\)"),
    ("noindex (meta robots or X-Robots-Tag)", r"_META_NOINDEX|X-Robots-Tag"),
    ("canonical points to another URL", r"canonical_elsewhere"),
    ("not in Google's index (Search Console)", r"_google_index\(|google_indexed"),
]
# (consumer, file, regex)
CONSUMERS = [
    ("gap model input", "ai_state_audit.py", r"\"ai_reach\": _latest_ai_reach\("),
    ("gap coverage dimension", "ai_state_audit.py", r"\"ai_crawler_access\""),
    ("plan tasks (deterministic)", "strategy_generator.py", r"gap_source=\"ai reach check\""),
    ("content credit (dead page earns none)", "content_impact.py", r"dead_urls\("),
    ("console endpoint", "api/routers/insights.py", r"@router\.get\(\"/ai-reach\"\)"),
    ("job", "api/jobs.py", r"\"ai_reach\": _run_ai_reach"),
]
ok = 0
for what, pat in CHECKS:
    hit = bool(re.search(pat, reach))
    ok += hit
    print(f"{'OK  ' if hit else 'FAIL'} check     {what}")
print(f"{ok} / {len(CHECKS)} reach failure modes checked")
ok2 = 0
for what, f, pat in CONSUMERS:
    hit = bool(re.search(pat, src(f)))
    ok2 += hit
    print(f"{'OK  ' if hit else 'FAIL'} consumer  {what} ({f})")
print(f"{ok2} / {len(CONSUMERS)} consumers wired")
