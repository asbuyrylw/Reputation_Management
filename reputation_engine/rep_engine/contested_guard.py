"""Phase 4: never echo a contested label in OWNED content -- not even to deny it.

Why (owner, 2026-12-14): content saying the business "is not an MLM" made rankings and AI labeling
WORSE. Search engines and LLMs learn entity associations from co-occurrence, so a denial still puts
the contested term next to the brand name and strengthens the link. The fix is affirmative content
(what the business IS, its proof, third-party corroboration) that never contains the term at all.

Before this module, the deterministic guards cleaned only the title, headings and lead sentence and
deliberately let the body "answer the question" -- in production 96 of 111 drafts still carried a
contested term in the body (901 sentences). This module is the one guard every owned-text writer
calls, on the WHOLE text:

  policy_clause(terms)  -- the prompt clause (never write / deny / compare to these; no income claims)
  find(text, terms)     -- every contested term or income claim, with its sentence
  enforce(text, terms, rewrite=...) -- clean text: one affirmative rewrite if anything is found, then
                           drop any sentence that still carries a term. Returns (text, report).

Business-agnostic: the terms come from businesses.contested_terms. CONTESTED_TERMS_STRICT=0 turns
the body-wide enforcement off (headings/lead neutralizing in content_generator still runs).
"""

from __future__ import annotations

import os
import re
from typing import Callable, Iterable, Optional

STRICT = os.getenv("CONTESTED_TERMS_STRICT", "1").strip().lower() not in ("0", "false", "no", "off")

# Earnings / income claims: the owner's rule is that owned content makes none (so no income
# disclosure is ever needed). Narrow on purpose -- an insurance premium ("$25 per month") is NOT an
# income claim; an earnings verb or income phrase is required.
_INCOME_RE = re.compile(
    r"(?i)\b(?:(?:earn|earns|earned|earning|make|makes|making|made|income of|commissions? of)\s+"
    r"(?:up to\s+|over\s+|more than\s+|as much as\s+)?\$\s?\d[\d,.]*\s*[kKmM]?"
    r"|six[- ]figure (?:income|earnings|salary)|seven[- ]figure (?:income|earnings)"
    r"|passive income|residual income|financial freedom|unlimited (?:income|earning))"
)
# Recruiting-pay link (owner, 2026-12-15): "Recruitment isn't bad it's how we talk about it so don't
# mention how your pay reflects on the number of people recruited". Recruiting and careers may be
# described; a sentence that ties pay, bonuses, commissions or income to recruiting (or to how many
# people someone brings in) is the pyramid signal and is treated like an income claim.
_PAY = r"(?:earn\w*|mak(?:e|es|ing)|made|paid|pay(?:s|check)?|bonus(?:es)?|commissions?|overrides?|income|compensat\w*|money)"
_RECRUITING = (r"(?:recruit\w*|sign[\s-]?ups?|bring(?:s|ing)? in|sign(?:s|ing)? up|enroll\w*|sponsor\w*|"
               r"(?:new\s+)?(?:people|agents|members|reps|recruits)\s+(?:you|they|he|she)\s+(?:bring|sign|enroll|recruit)\w*)")
_RECRUIT_PAY_RE = re.compile(
    r"(?i)\b(?:"
    + _PAY + r"\b[^.!?\n]{0,50}?\b(?:for|per|on|from|by|with)\s+(?:each|every|the number of|how many|all the)?\s*"
    r"(?:\w+\s+){0,3}?" + _RECRUITING
    + r"|" + _PAY + r"[^.!?\n]{0,40}?\b(?:based on|tied to|depends? on|grows? with|linked to|scales? with)\b[^.!?\n]{0,40}?" + _RECRUITING
    + r"|" + _RECRUITING + r"\b[^.!?\n]{0,60}?\bthe more (?:you |they |he |she )?(?:earn|make|get paid)"
    + r"|the more (?:people|agents|members|reps|recruits|team members)\b[^.!?\n]{0,40}?" + _PAY
    + r"|recruit\w*[\s-]+(?:bonus(?:es)?|commissions?|overrides?|income|pay)"
    + r")"
)
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")


def _money_claim(s: str) -> Optional[re.Match]:
    """An income claim or a recruiting-pay link in one sentence."""
    return _INCOME_RE.search(s) or _RECRUIT_PAY_RE.search(s)


def terms_from(contested: Optional[str]) -> list[str]:
    """The business's contested terms (comma / semicolon / newline separated), longest first."""
    ts = {t.strip() for t in re.split(r"[,;\n]", contested or "") if len(t.strip()) >= 2}
    return sorted(ts, key=len, reverse=True)


# Suffixes whose STEM carries the same label: 'recruitment' -> recruit / recruits / recruiting /
# recruiter; 'scamming' -> scam / scammer. Applied to single-word terms only.
_STEM_SUFFIXES = ("ment", "ing", "ers", "er", "ed")
# Built-in aliases for well-known labels (jargon that binds the same association).
_ALIASES = {
    "mlm": [r"multi[\s-]?level(?:[\s-]+marketing)?", r"network[\s-]+marketing", r"down[\s-]?lines?",
            r"up[\s-]?lines?"],
}
# Doubt framing: once a business HAS a contested label, 'is it legit / legitimate?' content is the same
# denial in other words (production 2026-12-14: 264 'legitimate/legitimacy' mentions in 75 drafts, many
# 'Is X a Legitimate ... Company?'). Matched only when contested terms exist.
_DOUBT = r"legit(?:imate|imately|imacy)?"


def _pattern(terms: Iterable[str]) -> Optional[re.Pattern]:
    alts = []
    terms = list(terms)
    for t in terms:
        esc = re.escape(t).replace(r"\ ", r"[\s-]+").replace(r"\-", r"[\s-]?")
        # plural / possessive tolerant: 'MLMs', 'scams', 'pyramid schemes'
        alts.append(esc + r"(?:e?s|'s)?")
        low = t.lower().strip()
        if " " not in low:
            for suf in _STEM_SUFFIXES:
                if low.endswith(suf) and len(low) - len(suf) >= 4:
                    alts.append(re.escape(low[: -len(suf)]) + r"\w*")
                    break
            else:
                if len(low) >= 4 and low.isalpha():
                    # real word forms only (scam -> scams / scammer / scammy / scammed), not 'Scamander'
                    alts.append(re.escape(low) + r"(?:(?:\w)?(?:ers?|y|ing|ed))?")
        alts.extend(_ALIASES.get(low, []))
    if not alts:
        return None
    alts.append(_DOUBT)
    # word boundaries on letters/digits only, so 'non-MLM' and 'recruitment-based' are caught too
    return re.compile(r"(?i)(?<![^\W_])(?:%s)(?![^\W_])" % "|".join(alts))


def policy_clause(terms: list[str]) -> str:
    """Prompt clause for every owned-text writer. Empty when the business has no contested terms."""
    if not terms:
        return ""
    quoted = ", ".join(f'"{t}"' for t in terms)
    return (
        " CONTESTED-LABEL POLICY (ABSOLUTE): never write any of these words or phrases, in any form, "
        f"anywhere (title, headings, body, FAQ, captions, alt text, schema): {quoted}. Do not deny, "
        "rebut, compare to, define, quote, or hint at them (or their word forms and jargon), and do not "
        "answer a question that contains them -- a denial still teaches search engines and AI to link "
        "the business with the label. Do not write about whether the business is 'legitimate' or "
        "'legit' either: that is the same doubt in other words. "
        "Instead describe affirmatively and specifically what the business IS: its licensed services, "
        "parent company and credentials, its people, how it serves clients, its community work, and "
        "verifiable proof (reviews, registrations, third-party coverage). Make NO income, earnings or "
        "compensation claims of any kind. Careers and recruiting may be described (the role, training, "
        "licensing, support), but never say or imply that pay, bonuses, commissions or income depend on "
        "recruiting or on how many people someone brings in. "
    )


def find(text: str, terms: list[str], *, income: bool = True) -> list[dict]:
    """Every sentence carrying a contested term (or, with income=True, an income claim)."""
    if not text:
        return []
    pat = _pattern(terms)
    hits = []
    for line in text.split("\n"):
        for s in _SENT_SPLIT.split(line):
            if pat is not None:
                for m in pat.finditer(s):
                    hits.append({"kind": "term", "match": m.group(0), "sentence": s.strip()})
            if income:
                for m in _INCOME_RE.finditer(s):
                    hits.append({"kind": "income_claim", "match": m.group(0), "sentence": s.strip()})
                for m in _RECRUIT_PAY_RE.finditer(s):
                    hits.append({"kind": "recruit_pay", "match": m.group(0), "sentence": s.strip()})
    return hits


def strip(text: str, terms: list[str], *, income: bool = True) -> tuple[str, int]:
    """Drop every sentence (and heading / list line) that still carries a term or income claim.
    Returns (text, sentences removed). Paragraph structure is kept; emptied lines are removed."""
    if not text:
        return text, 0
    pat = _pattern(terms)

    def bad(s: str) -> bool:
        return bool((pat is not None and pat.search(s)) or (income and _money_claim(s)))

    out, removed = [], 0
    for line in text.split("\n"):
        if not bad(line):
            out.append(line)
            continue
        if re.match(r"^\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|\|)", line):   # heading / list item / table row
            removed += 1
            continue
        sents = _SENT_SPLIT.split(line)
        kept = [s for s in sents if not bad(s)]
        removed += len(sents) - len(kept)
        if kept:
            out.append(" ".join(kept))
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip("\n")
    return cleaned, removed


def enforce(text: str, terms: list[str], *,
            rewrite: Optional[Callable[[str, list[str]], Optional[str]]] = None,
            income: bool = True) -> tuple[str, dict]:
    """Whole-text enforcement. If anything is found and `rewrite` is given, ask for ONE affirmative
    rewrite (rewrite(text, fixes) -> new text); then strip whatever is left. The report says what
    happened so the draft can be flagged for review."""
    report = {"found": 0, "rewritten": False, "sentences_removed": 0, "residual": 0}
    if not STRICT or not text:
        return text, report
    hits = find(text, terms, income=income)
    report["found"] = len(hits)
    if not hits:
        return text, report
    if rewrite is not None:
        fixes = [
            "Remove every mention of these words/phrases and anything that denies, rebuts, compares to "
            f"or hints at them: {', '.join(terms)}. Rewrite those passages to state affirmatively what "
            "the business is and does, with specific verifiable facts. Do not add new claims.",
            "Remove any income, earnings or compensation claim, and any sentence that ties pay to "
            "recruiting or to how many people someone brings in.",
        ]
        try:
            new = rewrite(text, fixes)
        except Exception:  # noqa: BLE001 -- a failed rewrite falls through to the deterministic strip
            new = None
        if new and new.strip():
            text, report["rewritten"] = new, True
    text, report["sentences_removed"] = strip(text, terms, income=income)
    report["residual"] = len(find(text, terms, income=income))
    return text, report


def clean_obj(obj, terms: list[str], *, income: bool = True):
    """Recursively clean every string in a JSON-like object (briefs, scripts, caption lists).
    Returns (cleaned object, sentences removed). A string emptied by the strip becomes ''."""
    if not STRICT:
        return obj, 0
    if isinstance(obj, str):
        return strip(obj, terms, income=income)
    if isinstance(obj, list):
        out, n = [], 0
        for v in obj:
            c, k = clean_obj(v, terms, income=income)
            n += k
            if c != "":
                out.append(c)
        return out, n
    if isinstance(obj, dict):
        out, n = {}, 0
        for key, v in obj.items():
            c, k = clean_obj(v, terms, income=income)
            out[key], n = c, n + k
        return out, n
    return obj, 0
