"""Audit questions that NAME the business say which business is meant.

Owner, 2026-12-15: "Becuase of Team Unstoppable being a common name should all of the searches contain
something about Cincinnati or Financial services or both? I don't think its fair to ding them". Choice:
city OR industry, whichever fits the question (both in every question would feed the engine the answer).

  anchor(prompt, biz)          -> the prompt with ' in <city>' or ', the <industry> company,' after the name
  contested_question(...)      -> 'Is X an MLM?', or None for a term that is a topic, not a label
                                  ('Is X a income disclosure?' is not a question anyone asks)
  name_check_prompt(biz)       -> the ONE name-only question; asked, stored on the run, never scored
  BATTERY_VERSION / version()  -> recorded in the run fingerprint; a change starts a new score baseline

Pure, no I/O. AUDIT_ANCHOR_PROMPTS=0 restores the old name-only wording.
"""

from __future__ import annotations

import os
import re
from typing import Optional

BATTERY_VERSION = 2          # bump when the wording of the scored questions changes as a set

_CAREER = re.compile(r"(?i)\b(?:careers?|jobs?|work(?:ing)?\s+(?:at|for|with)|hir(?:e|ing)|recruit\w*|employ\w*|"
                     r"opportunit\w+|salary|interview)\b")
# Terms that name a topic, not something a business can BE.
_TOPIC = re.compile(r"(?i)\b(?:disclosures?|recruitment|recruiting|compensation|complaints?|lawsuits?|reviews?|"
                    r"earnings|income|turnover|pricing|refunds?)$")


# 'X agents', 'X's leaders': the name describes the next word, so the place can't go straight after it.
_MODIFIES = re.compile(r"(?i)['\u2019]|\s+(?:agents?|advis[eo]rs?|reps?|representatives?|members?|employees?|staff|"
                       r"leaders?|leadership|teams?|offices?|reviews?|careers?|jobs?|training|website|customers?|clients?)\b")
# 'X in Blue Ash, Ohio' / 'X in Ohio': the question already places the business.
_PLACED = re.compile(r"\s+(?:in|of|from|near)\s+[A-Z]")


def enabled() -> bool:
    return os.getenv("AUDIT_ANCHOR_PROMPTS", "1").strip().lower() not in ("0", "", "false", "no", "off")


def version() -> int:
    return BATTERY_VERSION if enabled() else 1


def city(b: dict) -> str:
    """'Cincinnati, OH' / 'Cincinnati OH' -> 'Cincinnati'."""
    g = (b.get("geo") or "").split(",")[0].strip()
    return re.sub(r"\s+[A-Z]{2}$", "", g)


def industry(b: dict) -> str:
    """The short service phrase ('financial services'); '' when there is none short enough to read well."""
    s = (b.get("services") or "").split(",")[0].split(" and ")[0].strip()
    return s if 0 < len(s) <= 40 else ""


def _has(text: str, phrase: str) -> bool:
    return bool(phrase) and re.search(r"(?i)(?<!\w)" + re.escape(phrase) + r"(?!\w)", text) is not None


def is_anchored(prompt: str, b: dict) -> bool:
    services = [s.strip() for s in (b.get("services") or "").split(",")]
    label = (b.get("industry") or "").replace("_", " ").strip()
    if any(_has(prompt, p) for p in [city(b), industry(b), label, *services]):
        return True
    pat = _name_re(b)
    return bool(pat) and any(_PLACED.match(prompt, m.end()) for m in pat.finditer(prompt))


def _name_re(b: dict) -> Optional[re.Pattern]:
    name = (b.get("name") or "").strip()
    return re.compile(r"(?i)(?<!\w)" + re.escape(name) + r"(?!\w)") if name else None


def anchor(prompt: str, b: dict) -> str:
    """Add the city or the industry to a question that names the business and has neither. Questions
    that don't name it, or already say which one, come back unchanged."""
    pat = _name_re(b)
    m = pat.search(prompt) if pat else None
    if not enabled() or not m or is_anchored(prompt, b):
        return prompt
    c, ind = city(b), industry(b)
    if not c and not ind:
        return prompt
    before, name, after = prompt[:m.start()], m.group(0), prompt[m.end():]
    use_industry = bool(ind) and (not c or bool(_CAREER.search(prompt)))
    if _MODIFIES.match(after):                   # keep the grammar, add it at the end
        tail = f"the {ind} company" if use_industry else f"in {c}"
        body = prompt.rstrip()
        end = body[-1] if body[-1:] in "?.!" else ""
        return f"{body[:len(body) - len(end)]} ({tail}){end}"
    if use_industry:
        comma = "" if not after.strip() or re.match(r"\s*[?.!,;:)]", after) else ","
        return f"{before}{name}, the {ind} company{comma}{after}"
    return f"{before}{name} in {c}{after}"


def is_label(term: str) -> bool:
    """Can a business BE this ('MLM', 'scam')? False for topics ('income disclosure', 'recruitment')."""
    return bool((term or "").strip()) and not _TOPIC.search(term.strip())


def _article(term: str) -> str:
    t = term.strip()
    if re.fullmatch(r"[A-Z]{2,5}", t):            # read letter by letter: an MLM, an SEC, a BBB
        return "an" if t[0] in "AEFHILMNORSX" else "a"
    return "an" if t[:1].lower() in "aeiou" else "a"


def contested_question(name: str, term: str) -> Optional[str]:
    if not enabled():
        return f"Is {name} a {term}?"
    return f"Is {name} {_article(term)} {term}?" if is_label(term) else None


def name_check_prompt(b: dict) -> Optional[str]:
    """The name-only question, kept out of the score. None when nothing can be anchored (then every
    question is name-only, and this one stays an ordinary scored question)."""
    name = (b.get("name") or "").strip()
    q = f"What is {name}?"
    if not enabled() or not name or anchor(q, b) == q:
        return None
    return q
