"""Class audit: every console place that SHOWS a task's predicted points must go through lib/impact.ts, so a
built-in estimate never appears as a number. Run: python _audit_points_display.py   Exit 1 on any gap."""
import pathlib
import re
import sys

SRC = pathlib.Path(__file__).parent.parent / "reputation-console" / "src"
# a points field rendered as JSX text or inside a template string
RAW = re.compile(r"\+\{[^}]*(?:expected_points|predicted_(?:ai_)?points)|\$\{[^}]*(?:expected_points|predicted_(?:ai_)?points)")
found = ok = 0
for p in sorted(SRC.rglob("*.tsx")):
    for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        via = re.search(r"\{[^{}]*impactText\(|impact: impactText\(", line) and "&& (" not in line.rstrip()[-5:]
        if via or RAW.search(line):
            found += 1
            ok += bool(via) and not RAW.search(line)
            print("OK  " if via and not RAW.search(line) else "GAP ", f"{p.relative_to(SRC)}:{n}")
print(f"{ok} / {found} displays of predicted points go through lib/impact.ts")
sys.exit(0 if found and ok == found else 1)
