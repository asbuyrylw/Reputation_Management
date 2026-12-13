"""Class audit: every AI model ID named in the engine source vs. the providers' retirement lists.

Run:  python scripts/_audit_model_ids.py        (exit 1 if any retired/retiring ID is still named)

Scans rep_engine/**/*.py and .env.example for string literals that look like a provider model ID,
prints every distinct ID with where it appears, and flags the ones on RETIRED below. The list is
copied from the providers' own deprecation pages (dates are the providers' shutdown dates); refresh
it when a provider announces new shutdowns:
  - Anthropic:  platform.claude.com model deprecations
  - OpenAI:     developers.openai.com/api/docs/deprecations
  - Google:     aistudio.google.com/docs/deprecations
  - xAI:        docs.grok.com/docs/models (grok-2 no longer listed)
A comment line mentioning an old ID (history) does not count: only string literals and
.env.example assignments are checked.
"""
from __future__ import annotations

import ast
import io
import pathlib
import re
import sys
import tokenize

ROOT = pathlib.Path(__file__).resolve().parents[1]

# id-or-prefix -> (shutdown date, replacement). A key ending in '*' matches by prefix.
RETIRED = {
    "gpt-4o": ("2027-01-14", "gpt-6-luna"),
    "gpt-4o-mini": ("2027-01-14", "gpt-6-luna"),
    "gpt-4.1*": ("2027-01-14", "gpt-6-luna"),
    "gpt-image-1": ("2026-10-23", "gpt-image-2.5-flare"),
    "o1": ("2026-10-23", "gpt-5.6-sol"),
    "o3": ("2026-12-11", "gpt-6.2-sol"),
    "imagen-*": ("2026-08-17", "gemini-nano-banana-3"),
    "veo-*": ("2026-10-22", "gemini-omni-1.2-flash"),
    "gemini-2.5-flash": ("2026-12-01", "gemini-3.5-flash-lite"),
    "gemini-2.5-computer-use-preview-10-2025": ("2026-07-28", "gemini-3.8-flash"),
    "gemini-omni-1.1-flash": ("2026-12-10", "gemini-omni-1.2-flash"),
    "gemini-omni-flash-preview": ("2026-10-22", "gemini-omni-1.2-flash"),
    "grok-2*": ("retired", "grok-4.7"),
    "claude-opus-4-5*": ("2027-01-22", "claude-opus-4-8 or later"),
    "claude-sonnet-4-5*": ("retired", "claude-sonnet-4-6 or later"),
    "claude-3*": ("retired", "a current Claude model"),
    "claude-opus-4-1*": ("retired", "a current Claude model"),
    "claude-opus-4-2*": ("retired", "a current Claude model"),
    "claude-sonnet-4-2*": ("retired", "a current Claude model"),
}

# (file, id) pairs that name an old ID on purpose and never select it as a model to call:
# price-lookup keys (old cost rows still need a rate) and prefix tokens that classify a model.
ALLOW = {
    ("rep_engine/cost.py", "gpt-4o"), ("rep_engine/cost.py", "gpt-4o-mini"),
    ("rep_engine/ai_state_audit.py", "o1"), ("rep_engine/ai_state_audit.py", "o3"),
}

MODEL_RE = re.compile(
    r"^(claude-[a-z0-9.-]+|gpt-[a-z0-9.-]+|o[134](-[a-z0-9-]+)?|gemini-[a-z0-9.-]+|"
    r"imagen-[a-z0-9.-]+|veo-[a-z0-9.-]+|grok-[a-z0-9.-]+|sonar[a-z-]*|gpt-image-[a-z0-9.-]+)$")


def _retired(mid: str):
    for key, val in RETIRED.items():
        if key.endswith("*") and mid.startswith(key[:-1]):
            return val
        if mid == key:
            return val
    return None


def _literals(path: pathlib.Path):
    src = path.read_text(encoding="utf-8", errors="replace")
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.STRING:
                try:
                    val = ast.literal_eval(tok.string)
                except Exception:  # noqa: BLE001 -- f-strings etc.
                    continue
                if isinstance(val, str) and MODEL_RE.match(val.strip()):
                    yield val.strip(), tok.start[0]
    except tokenize.TokenError:
        return


def main() -> int:
    hits: dict[str, list[str]] = {}
    for p in sorted((ROOT / "rep_engine").rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        for mid, line in _literals(p):
            if (rel, mid) in ALLOW:
                continue
            hits.setdefault(mid, []).append(f"{p.relative_to(ROOT)}:{line}")
    env = ROOT / ".env.example"
    if env.exists():
        for n, line in enumerate(env.read_text(encoding="utf-8").splitlines(), 1):
            m = re.match(r"^\s*#?\s*[A-Z0-9_]*MODEL[A-Z0-9_]*=([^\s#]+)", line)
            if m and MODEL_RE.match(m.group(1)):
                hits.setdefault(m.group(1), []).append(f".env.example:{n}")
    bad = 0
    for mid in sorted(hits):
        r = _retired(mid)
        flag = f"RETIRED {r[0]} -> {r[1]}" if r else "ok"
        bad += bool(r)
        print(f"{flag:45s} {mid:42s} {', '.join(hits[mid][:4])}")
    print(f"\n{bad} of {len(hits)} model IDs named in the code are retired or retiring")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
