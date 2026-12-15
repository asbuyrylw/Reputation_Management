"""Owner, 2026-12-15: "Recruitment isn't bad it's how we talk about it so don't mention how your pay
reflects on the number of people recruited". Recruiting may be described; pay tied to recruiting may not."""

import pytest

from rep_engine import contested_guard as g

TERMS = g.terms_from("MLM, pyramid scheme, scam, income disclosure")

PAY_PER_RECRUIT = [
    "You earn a bonus for every agent you recruit.",
    "Your income grows with the number of people you bring in.",
    "Recruit more agents and the more you earn.",
    "The more people you recruit, the more money you make.",
    "Agents get paid on each new recruit.",
    "Ask about our recruiting bonuses.",
    "Overrides come from the agents you sponsor.",
    "Your commission is based on how many people you sign up.",
]

FINE = [
    "We are recruiting licensed agents in Dayton.",
    "Recruitment includes paid licensing classes and mentoring.",
    "Our recruiting team answers questions about careers.",
    "Agents are paid commissions on the policies they sell to clients.",
    "New recruits complete training before meeting clients.",
    "Join our team: we support your licensing and career growth.",
    "Life insurance costs about $25 per month.",
]


@pytest.mark.parametrize("s", PAY_PER_RECRUIT)
def test_pay_tied_to_recruiting_is_caught(s):
    hits = g.find(s, TERMS)
    assert hits and all(h["kind"] == "recruit_pay" for h in hits)
    assert g.strip(s, TERMS) == ("", 1)


@pytest.mark.parametrize("s", FINE)
def test_recruiting_itself_is_allowed(s):
    assert g.find(s, TERMS) == []
    assert g.strip(s, TERMS) == (s, 0)


def test_policy_clause_allows_recruiting_but_not_pay_per_recruit():
    c = g.policy_clause(TERMS)
    assert "recruiting may be described" in c
    assert "how many people someone brings in" in c
    assert '"recruitment"' not in c


def test_mixed_paragraph_keeps_the_recruiting_sentence():
    text = ("We are hiring licensed agents across Ohio. Recruitment includes mentoring. "
            "The more people you recruit, the more you make.")
    out, n = g.strip(text, TERMS)
    assert n == 1
    assert "hiring licensed agents" in out and "Recruitment includes mentoring." in out
    assert "the more you make" not in out
