"""Audit: every place that WRITES owned text must (a) put the contested-label policy in its prompt and
(b) run the whole-text guard on what it stores; and no prompt may still ask for rebuttal / legitimacy /
income-disclosure content. Owner, 2026-12-14: denial content ("not an MLM") made rankings worse.
Prints found / total.   Run: python _audit_contested_writers.py"""
import pathlib
import re

R = pathlib.Path(__file__).parent / "rep_engine"

# (file, writer, function whose body must contain BOTH the prompt clause and an output guard)
WRITERS = [
    ("content_generator.py", "main draft writer (prompt)", "_gen_prompt", r"policy_clause", None),
    ("content_generator.py", "main draft writer (output)", "generate_for_wo", None, r"_cgd\.(enforce|strip)\("),
    ("content_generator.py", "social atoms", "atomize_draft", r"policy_clause", r"_cgd\.strip\("),
    ("content_generator.py", "review / mention reply drafter", "draft_reply", r"policy_clause", r"_cgd\.strip\("),
    ("mention_monitor.py", "mention replies", "_draft_one", r"policy_clause", r"_cgd\.strip\("),
    ("agent_content.py", "remediation bundle drafts", "_node_draft", r"policy_clause", r"_cgd\.strip\("),
    ("content_assist.py", "AI Humanize", "humanize", r"policy_clause", r"_scrub_policy\(out, profile, terms\)"),
    ("content_assist.py", "AI Edit", "ai_edit", r"policy_clause", r"_scrub_policy\(out, profile, terms\)"),
    ("production_brief.py", "video + social briefs", "plan", r"policy_clause", r"clean_obj\("),
    ("rich_media_generator.py", "rich media (prompt)", "_fallback_llm", r"policy_clause", None),
    ("rich_media_generator.py", "rich media (save)", "_persist", None, r"_cgd\.strip\("),
    ("rich_media_generator.py", "rich media (edit)", "update_draft", None, r"_cgd\.strip\("),
    ("ai_state_audit.py", "gap model (prompt)", "_gap_system", r"CONTESTED LABELS \(ABSOLUTE\)", None),
    ("content_strategist.py", "strategist (output)", "_postprocess", None, r"_cgd\.find\("),
    ("strategy_generator.py", "work orders (title/instruction)", "build_work_orders", None, r"_cgd_w\.strip\("),
]
# Prompt phrases that ask for exactly what the owner found harmful
BANNED = [
    (r"head-on", "asks to address the contested narrative head-on"),
    (r"LEGITIMACY / TRANSPARENCY|legitimacy / transparency", "asks for a legitimacy / transparency page"),
    (r"income/compensation disclosure", "asks for income-disclosure content"),
    (r"counter, don't repeat", "asks to counter the narrative"),
]


def _func_body(src: str, name: str) -> str:
    m = re.search(r"^def %s\(.*?(?=^def |\Z)" % re.escape(name), src, re.S | re.M)
    return m.group(0) if m else ""


ok = 0
for f, what, fn, prompt_re, out_re in WRITERS:
    src = (R / f).read_text(encoding="utf-8")
    body = _func_body(src, fn)
    probs = []
    if not body:
        probs.append(f"function {fn} not found")
    else:
        # the gap prompt lives in a module constant, so check the module for the policy text itself
        hay = src if fn == "_gap_system" else body
        if prompt_re and not re.search(prompt_re, hay):
            probs.append("no contested policy in its prompt")
        if out_re and not re.search(out_re, body):
            probs.append("output not guarded")
    ok += not probs
    print(f"{'OK  ' if not probs else 'FAIL'} {f:26} {what:34} {', '.join(probs)}")
print(f"{ok} / {len(WRITERS)} owned-text writers guarded")

bad = 0
for p in sorted(R.glob("*.py")):
    src = p.read_text(encoding="utf-8")
    for pat, why in BANNED:
        for m in re.finditer(pat, src):
            line = src.count("\n", 0, m.start()) + 1
            bad += 1
            print(f"BANNED {p.name}:{line} {why}")
print(f"{bad} banned prompt phrase(s) left")
