"""Unit tests for rep_engine.keyword_research (no network, no DB, no real keys).

Every HTTP call goes through the module's `_http.request_json`, replaced by a scripted fake. The
database is a small SQL-substring-routed fake. LLM and Serper calls are monkeypatched.
"""
from __future__ import annotations

import base64
import json
import sys
from decimal import Decimal

import pytest

from rep_engine import keyword_research as kr


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
class R:
    """Fake http result."""

    def __init__(self, data=None, ok=True, error=None, status=200):
        self.data = data
        self.ok = ok
        self.error = error
        self.status = status


class Cur:
    def __init__(self, spec):
        self._spec = spec
        self.rowcount = spec.get("rowcount", 0)

    def fetchone(self):
        return self._spec.get("one")

    def fetchall(self):
        return self._spec.get("all", [])


class FakeConn:
    def __init__(self, routes=None):
        self.routes = routes or []
        self.calls = []
        self.commits = 0

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        for sub, spec in self.routes:
            if sub in sql:
                if spec.get("raise"):
                    raise RuntimeError("boom")
                return Cur(spec)
        return Cur({})

    def commit(self):
        self.commits += 1


class FakeDb:
    def __init__(self, routes=None):
        self.conn = FakeConn(routes)

    def __call__(self):
        return self

    def __enter__(self):
        return self.conn

    def __exit__(self, *a):
        return False


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("KEYWORD_VOLUME_PROVIDER", "DATAFORSEO_LOGIN", "DATAFORSEO_PASSWORD",
              "KEYWORDS_EVERYWHERE_API_KEY", "DATAFORSEO_LOCATION", "DATAFORSEO_MIN_BALANCE",
              "SERPER_API_KEY"):
        monkeypatch.delenv(k, raising=False)


def _patch_http(monkeypatch, responder):
    calls = []

    def fake(method, url, **kw):
        calls.append({"method": method, "url": url, **kw})
        return responder(method, url, kw, len(calls))

    monkeypatch.setattr(kr._http, "request_json", fake)
    return calls


# ---------------------------------------------------------------------------
# _ensure
# ---------------------------------------------------------------------------
def test_ensure_creates_table_and_columns(monkeypatch):
    fdb = FakeDb()
    monkeypatch.setattr(kr, "db", fdb)
    kr._ensure()
    sqls = [c[0] for c in fdb.conn.calls]
    assert any("CREATE TABLE IF NOT EXISTS target_keywords" in s for s in sqls)
    assert any("CREATE INDEX IF NOT EXISTS idx_target_keywords_biz" in s for s in sqls)
    assert sum(1 for s in sqls if s.startswith("ALTER TABLE target_keywords")) == 3
    assert fdb.conn.commits == 1


# ---------------------------------------------------------------------------
# volume_configured / _enrich_volume
# ---------------------------------------------------------------------------
def test_volume_configured_variants(monkeypatch):
    assert kr.volume_configured() is False
    monkeypatch.setenv("KEYWORD_VOLUME_PROVIDER", "dataforseo")
    assert kr.volume_configured() is False  # no creds
    monkeypatch.setenv("DATAFORSEO_LOGIN", "fake-login")
    assert kr.volume_configured() is False  # no password
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "fake-pw")
    assert kr.volume_configured() is True
    monkeypatch.setenv("KEYWORD_VOLUME_PROVIDER", "  DataForSEO ")
    assert kr.volume_configured() is True  # trimmed + lower-cased
    monkeypatch.setenv("KEYWORD_VOLUME_PROVIDER", "keywords_everywhere")
    assert kr.volume_configured() is False
    monkeypatch.setenv("KEYWORDS_EVERYWHERE_API_KEY", "fake-ke")
    assert kr.volume_configured() is True
    monkeypatch.setenv("KEYWORD_VOLUME_PROVIDER", "unknown")
    assert kr.volume_configured() is False


def test_enrich_volume_dormant_and_empty(monkeypatch):
    assert kr._enrich_volume(["a"], "x") == {}
    monkeypatch.setenv("KEYWORD_VOLUME_PROVIDER", "keywords_everywhere")
    monkeypatch.setenv("KEYWORDS_EVERYWHERE_API_KEY", "fake-ke")
    assert kr._enrich_volume([], "x") == {}


def test_enrich_volume_dispatch_dataforseo(monkeypatch):
    monkeypatch.setenv("KEYWORD_VOLUME_PROVIDER", "dataforseo")
    monkeypatch.setenv("DATAFORSEO_LOGIN", "fake-login")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "fake-pw")
    seen = {}

    def fake(kws, loc, biz):
        seen["args"] = (kws, loc, biz)
        return {"a": {"search_volume": 5}}

    monkeypatch.setattr(kr, "_dataforseo_volume", fake)
    assert kr._enrich_volume(["a"], "Loc", 7) == {"a": {"search_volume": 5}}
    assert seen["args"] == (["a"], "Loc", 7)


def test_enrich_volume_dispatch_keywords_everywhere(monkeypatch):
    monkeypatch.setenv("KEYWORD_VOLUME_PROVIDER", "keywords_everywhere")
    monkeypatch.setenv("KEYWORDS_EVERYWHERE_API_KEY", "fake-ke")
    monkeypatch.setattr(kr, "_keywords_everywhere_volume", lambda kws: {"b": {"search_volume": 1}})
    assert kr._enrich_volume(["b"], "") == {"b": {"search_volume": 1}}


def test_enrich_volume_swallows_exceptions(monkeypatch):
    monkeypatch.setenv("KEYWORD_VOLUME_PROVIDER", "keywords_everywhere")
    monkeypatch.setenv("KEYWORDS_EVERYWHERE_API_KEY", "fake-ke")

    def boom(kws):
        raise RuntimeError("down")

    monkeypatch.setattr(kr, "_keywords_everywhere_volume", boom)
    assert kr._enrich_volume(["b"], "") == {}


# ---------------------------------------------------------------------------
# DataForSEO helpers
# ---------------------------------------------------------------------------
def test_dataforseo_auth_is_base64_of_login_password(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_LOGIN", "fake-login")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "fake-pw")
    tok = kr._dataforseo_auth()
    assert base64.b64decode(tok).decode() == "fake-login:fake-pw"


def test_dataforseo_auth_empty_env():
    assert base64.b64decode(kr._dataforseo_auth()).decode() == ":"


def test_dataforseo_balance_ok(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_LOGIN", "fake-login")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "fake-pw")
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R(
        {"tasks": [{"result": [{"money": {"balance": 12.5}}]}]}))
    assert kr.dataforseo_balance() == 12.5
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == "https://api.dataforseo.com/v3/appendix/user_data"
    assert calls[0]["headers"]["Authorization"].startswith("Basic ")
    assert calls[0]["guard_redirects"] is True


def test_dataforseo_balance_not_ok_returns_none(monkeypatch):
    _patch_http(monkeypatch, lambda m, u, kw, n: R(None, ok=False, error="x", status=500))
    assert kr.dataforseo_balance() is None


def test_dataforseo_balance_missing_balance_returns_none(monkeypatch):
    _patch_http(monkeypatch, lambda m, u, kw, n: R({"tasks": [{"result": [{"money": {}}]}]}))
    assert kr.dataforseo_balance() is None


def test_dataforseo_balance_exception_returns_none(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("net")

    monkeypatch.setattr(kr._http, "request_json", boom)
    assert kr.dataforseo_balance() is None


def test_dfs_location_variants(monkeypatch):
    assert kr._dfs_location("Cincinnati, OH") == "Cincinnati,Ohio,United States"
    assert kr._dfs_location("Springfield, Illinois") == "Springfield,Illinois,United States"
    assert kr._dfs_location("Austin, tx") == "Austin,Texas,United States"
    assert kr._dfs_location("Somewhere, ZZ") == "Somewhere,ZZ,United States"
    assert kr._dfs_location("") == "United States"
    assert kr._dfs_location(None) == "United States"
    assert kr._dfs_location("Cincinnati") == "United States"
    assert kr._dfs_location("A, B, C") == "United States"
    monkeypatch.setenv("DATAFORSEO_LOCATION", "  Canada ")
    assert kr._dfs_location("Cincinnati, OH") == "Canada"


def test_dfs_labs_location(monkeypatch):
    assert kr._dfs_labs_location("Cincinnati, OH") == "United States"
    monkeypatch.setenv("DATAFORSEO_LOCATION", "Canada")
    assert kr._dfs_labs_location("anything") == "Canada"


def test_dfs_clean_kw():
    assert kr._dfs_clean_kw("How long does term life insurance pay out?") == \
        "How long does term life insurance pay out"
    assert kr._dfs_clean_kw("  a!!b   c  ") == "a b c"
    assert kr._dfs_clean_kw("Q&A - tips") == "Q&A - tips"
    assert kr._dfs_clean_kw(None) == ""


# ---------------------------------------------------------------------------
# _dataforseo_volume
# ---------------------------------------------------------------------------
@pytest.fixture
def dfs(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_LOGIN", "fake-login")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "fake-pw")
    monkeypatch.setattr(kr, "dataforseo_balance", lambda: 50.0)
    costs = []
    monkeypatch.setattr("rep_engine.cost.record_cost",
                        lambda *a, **k: costs.append((a, k)))
    return costs


def _overview(items, cost=0.012):
    return {"cost": cost, "status_message": "Ok.",
            "tasks": [{"result": [{"items": items}]}]}


def test_dataforseo_volume_happy_path(monkeypatch, dfs):
    items = [
        {"keyword": "plumber cincinnati",
         "keyword_info": {"search_volume": 320, "cpc": 4.5},
         "keyword_properties": {"keyword_difficulty": 37.0},
         "search_intent_info": {"main_intent": "commercial"}},
        {"keyword": "how long does term life insurance pay out",
         "keyword_info": {"search_volume": 10},
         "keyword_properties": {"keyword_difficulty": "n/a"},
         "search_intent_info": {}},
        {"keyword": ""},
    ]
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R(_overview(items)))
    out = kr._dataforseo_volume(
        ["Plumber Cincinnati", "plumber cincinnati", " ", "How long does term life insurance pay out?"],
        "Cincinnati, OH", business_id=3)
    assert len(calls) == 1  # deduped, one batch
    c = calls[0]
    assert c["method"] == "POST"
    assert c["url"].endswith("/dataforseo_labs/google/keyword_overview/live")
    body = c["json"][0]
    assert body["keywords"] == ["Plumber Cincinnati", "How long does term life insurance pay out"]
    assert body["location_name"] == "United States"
    assert body["language_name"] == "English"
    assert c["headers"]["Authorization"].startswith("Basic ")
    assert c["timeout"] == 90 and c["max_retries"] == 2 and c["guard_redirects"] is True
    assert out["plumber cincinnati"] == {"search_volume": 320, "keyword_difficulty": 37,
                                         "cpc": 4.5, "intent": "commercial"}
    # mapped back to the ORIGINAL (punctuated) keyword, lower-cased
    q = out["how long does term life insurance pay out?"]
    assert q["search_volume"] == 10
    assert q["keyword_difficulty"] is None
    assert q["intent"] is None
    # cost recorded with the exact provider cost
    assert len(dfs) == 1
    args, kw = dfs[0]
    assert args[0] == 3 and args[2] == "keyword_volume" and args[3] == "dataforseo"
    assert kw["cost_usd"] == pytest.approx(0.012)
    assert kw["unit_label"] == "keywords"
    assert kw["detail"]["batch"] == 1


def test_dataforseo_volume_no_keywords(monkeypatch, dfs):
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R({}))
    assert kr._dataforseo_volume([], "") == {}
    assert kr._dataforseo_volume(["", "  ", None], "") == {}
    assert calls == []


def test_dataforseo_volume_balance_below_floor_stops(monkeypatch, dfs):
    monkeypatch.setattr(kr, "dataforseo_balance", lambda: 0.05)
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R(_overview([])))
    assert kr._dataforseo_volume(["a b"], "") == {}
    assert calls == []


def test_dataforseo_volume_floor_zero_skips_balance_check(monkeypatch, dfs):
    monkeypatch.setenv("DATAFORSEO_MIN_BALANCE", "0")

    def no_call():
        raise AssertionError("balance must not be checked")

    monkeypatch.setattr(kr, "dataforseo_balance", no_call)
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R(_overview([])))
    assert kr._dataforseo_volume(["a b"], "") == {}
    assert len(calls) == 1


def test_dataforseo_volume_bad_floor_env_defaults(monkeypatch, dfs):
    monkeypatch.setenv("DATAFORSEO_MIN_BALANCE", "abc")
    monkeypatch.setattr(kr, "dataforseo_balance", lambda: 0.1)  # below default 0.20
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R(_overview([])))
    assert kr._dataforseo_volume(["a b"], "") == {}
    assert calls == []


def test_dataforseo_volume_balance_unknown_proceeds(monkeypatch, dfs):
    monkeypatch.setattr(kr, "dataforseo_balance", lambda: None)
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R(_overview([])))
    kr._dataforseo_volume(["a b"], "")
    assert len(calls) == 1


def test_dataforseo_volume_failed_call_continues(monkeypatch, dfs):
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R(None, ok=False, error="bad", status=500))
    assert kr._dataforseo_volume(["a b"], "") == {}
    assert len(calls) == 1
    assert dfs == []  # nothing recorded for a failed call


def test_dataforseo_volume_non_dict_data_is_failure(monkeypatch, dfs):
    _patch_http(monkeypatch, lambda m, u, kw, n: R(["x"], ok=True))
    assert kr._dataforseo_volume(["a b"], "") == {}


def test_dataforseo_volume_skips_overlong_and_empty_after_clean(monkeypatch, dfs):
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R(_overview([])))
    long_kw = " ".join(f"w{i}" for i in range(11))  # 11 words -> skipped
    assert kr._dataforseo_volume([long_kw, "???"], "") == {}
    assert calls == []  # everything filtered -> no paid call


def test_dataforseo_volume_cost_logging_failure_is_swallowed(monkeypatch, dfs):
    def boom(*a, **k):
        raise RuntimeError("ledger down")

    monkeypatch.setattr("rep_engine.cost.record_cost", boom)
    items = [{"keyword": "a b", "keyword_info": {"search_volume": 1}}]
    _patch_http(monkeypatch, lambda m, u, kw, n: R(_overview(items, cost=None)))
    out = kr._dataforseo_volume(["a b"], "")
    assert out["a b"]["search_volume"] == 1


def test_dataforseo_volume_records_zero_when_no_cost(monkeypatch, dfs):
    _patch_http(monkeypatch, lambda m, u, kw, n: R(_overview([], cost=None)))
    kr._dataforseo_volume(["a b"], "")
    assert dfs[0][1]["cost_usd"] == 0.0


def test_dataforseo_volume_chunks_700(monkeypatch, dfs):
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R({"cost": 0.01, "tasks": []}))
    kws = [f"kw{i}" for i in range(701)]
    kr._dataforseo_volume(kws, "")
    assert len(calls) == 2
    assert len(calls[0]["json"][0]["keywords"]) == 700
    assert len(calls[1]["json"][0]["keywords"]) == 1
    assert [d[1]["detail"]["batch"] for d in dfs] == [1, 2]


def test_dataforseo_volume_unmapped_keyword_uses_echoed_term(monkeypatch, dfs):
    items = [{"keyword": "Unexpected Term", "keyword_info": {"search_volume": 9}}]
    _patch_http(monkeypatch, lambda m, u, kw, n: R(_overview(items)))
    out = kr._dataforseo_volume(["a b"], "")
    assert out["unexpected term"]["search_volume"] == 9


# ---------------------------------------------------------------------------
# _keywords_everywhere_volume
# ---------------------------------------------------------------------------
def test_keywords_everywhere_volume_ok(monkeypatch):
    monkeypatch.setenv("KEYWORDS_EVERYWHERE_API_KEY", "fake-ke")
    data = {"data": [{"keyword": "Plumber", "vol": 100, "competition": 0.4, "cpc": {"value": "2.1"}},
                     {"keyword": "", "vol": 5},
                     {"keyword": "roofer", "vol": 7, "competition": 0.1, "cpc": None}]}
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R(data))
    kws = ["k" + str(i) for i in range(150)] + ["x" * 200]
    out = kr._keywords_everywhere_volume(kws)
    assert out["plumber"] == {"search_volume": 100, "keyword_difficulty": 0.4, "cpc": "2.1"}
    assert out["roofer"]["cpc"] is None
    assert "" not in out
    c = calls[0]
    assert c["url"] == "https://api.keywordseverywhere.com/v1/get_keyword_data"
    assert c["headers"] == {"Authorization": "Bearer fake-ke"}
    assert len(c["data"]["kw[]"]) == 100  # capped
    assert c["data"]["dataSource"] == "gkp"


def test_keywords_everywhere_volume_truncates_long_keyword(monkeypatch):
    monkeypatch.setenv("KEYWORDS_EVERYWHERE_API_KEY", "fake-ke")
    calls = _patch_http(monkeypatch, lambda m, u, kw, n: R({"data": []}))
    kr._keywords_everywhere_volume(["x" * 200])
    assert calls[0]["data"]["kw[]"] == ["x" * 80]


def test_keywords_everywhere_volume_failure(monkeypatch):
    _patch_http(monkeypatch, lambda m, u, kw, n: R(None, ok=False))
    assert kr._keywords_everywhere_volume(["a"]) == {}


# ---------------------------------------------------------------------------
# enrich_target_keywords
# ---------------------------------------------------------------------------
def test_enrich_target_keywords_skipped_without_provider():
    out = kr.enrich_target_keywords(1)
    assert out["skipped"] is True
    assert "KEYWORD_VOLUME_PROVIDER" in out["reason"]


def _configure_provider(monkeypatch):
    monkeypatch.setenv("KEYWORD_VOLUME_PROVIDER", "dataforseo")
    monkeypatch.setenv("DATAFORSEO_LOGIN", "fake-login")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "fake-pw")


def test_enrich_target_keywords_no_keywords(monkeypatch):
    _configure_provider(monkeypatch)
    fdb = FakeDb([("SELECT DISTINCT keyword", {"all": [{"keyword": "  "}]}),
                  ("SELECT geo", {"one": {"geo": "X"}})])
    monkeypatch.setattr(kr, "db", fdb)
    out = kr.enrich_target_keywords(1)
    assert out["skipped"] is True
    assert "no target keywords" in out["reason"]


def test_enrich_target_keywords_updates_rows(monkeypatch):
    _configure_provider(monkeypatch)
    fdb = FakeDb([
        ("SELECT DISTINCT keyword", {"all": [{"keyword": "Plumber"}, {"keyword": "plumber"},
                                             {"keyword": "Roofer"}, {"keyword": None}]}),
        ("SELECT geo", {"one": {"geo": "Cincinnati, OH"}}),
        ("UPDATE target_keywords", {"rowcount": 1}),
    ])
    monkeypatch.setattr(kr, "db", fdb)
    seen = {}

    def fake_enrich(kws, loc, biz):
        seen["args"] = (kws, loc, biz)
        return {"plumber": {"search_volume": 10, "keyword_difficulty": 5, "cpc": 1.0, "intent": "commercial"},
                "roofer": {"search_volume": 3}}

    monkeypatch.setattr(kr, "_enrich_volume", fake_enrich)
    out = kr.enrich_target_keywords(9)
    assert seen["args"][1] == "Cincinnati, OH" and seen["args"][2] == 9
    assert out == {"keywords": 3, "enriched": 2, "updated": 2, "provider_calls": 1,
                   "provider": "dataforseo"}
    updates = [c for c in fdb.conn.calls if c[0].startswith("UPDATE target_keywords")]
    assert len(updates) == 2
    assert updates[0][1] == (10, 5, 1.0, "commercial", 9, "plumber")
    assert fdb.conn.commits == 1


def test_enrich_target_keywords_missing_business_row(monkeypatch):
    _configure_provider(monkeypatch)
    fdb = FakeDb([("SELECT DISTINCT keyword", {"all": [{"keyword": "a b"}]}),
                  ("SELECT geo", {"one": None})])
    monkeypatch.setattr(kr, "db", fdb)
    seen = {}
    monkeypatch.setattr(kr, "_enrich_volume", lambda k, loc, b: seen.setdefault("loc", loc) and {} or {})
    out = kr.enrich_target_keywords(1)
    assert seen["loc"] == ""
    assert out["enriched"] == 0 and out["updated"] == 0


# ---------------------------------------------------------------------------
# normalisation + off-topic filter
# ---------------------------------------------------------------------------
def test_norm():
    assert kr._norm("  Hello   WORLD ") == "hello world"
    assert kr._norm(None) == ""


def test_name_tokens():
    assert kr._name_tokens("Team Unstoppable Co") == {"team", "unstoppable"}
    assert kr._name_tokens(None) == set()


def test_blocked_phrases_string_and_list():
    ctx = {"competitors": ["Acme Plumbing", "Bob"],
           "contested_terms": "Primerica, Foo;Barbaz\nx"}
    assert kr._blocked_phrases(ctx) == ["acme plumbing", "primerica", "barbaz"]
    ctx2 = {"competitors": None, "contested_terms": ["Longname Inc", "no"]}
    assert kr._blocked_phrases(ctx2) == ["longname inc"]
    assert kr._blocked_phrases({}) == []


def test_is_offtopic_cases():
    blocked = ["rival roofing", "primerica"]
    client = {"acme", "plumbing"}
    assert kr._is_offtopic("", blocked, client) is True
    assert kr._is_offtopic("rival roofing reviews", blocked, client) is True
    # names the client as well -> kept even with a contested token
    assert kr._is_offtopic("is acme plumbing primerica legit", blocked, client) is False
    assert kr._is_offtopic("is some corp a good place to work", blocked, client) is True
    assert kr._is_offtopic("acme plumbing glassdoor", blocked, client) is False
    assert kr._is_offtopic("plumber cincinnati", blocked, client) is False
    assert kr._is_offtopic("careers in plumbing", blocked, set()) is False  # careers is NOT filtered


# ---------------------------------------------------------------------------
# LLM relevance filter + seeds
# ---------------------------------------------------------------------------
def test_drop_offbrand_llm_empty():
    assert kr._drop_offbrand_llm([], {}) == set()


def test_drop_offbrand_llm_parses_and_bills(monkeypatch):
    seen = {}

    def fake(system, user, tier="full", bill=None, **kw):
        seen.update(system=system, user=user, tier=tier, bill=bill)
        return {"drop": ["Foo  Bar", "", 5, "  "]}

    monkeypatch.setattr(kr._llm, "orchestrator_json", fake)
    ctx = {"business_id": 4, "name": "Acme", "industry": "x", "services": "y", "geo": "z",
           "competitors": ["Rival"]}
    out = kr._drop_offbrand_llm([{"keyword": "a b"}, {"keyword": "c d"}], ctx)
    assert out == {"foo bar"}
    assert seen["tier"] == "mid"
    assert seen["bill"] == {"business_id": 4, "operation": "keyword_relevance"}
    payload = json.loads(seen["user"])
    assert payload["candidates"] == ["a b", "c d"]
    assert payload["business"]["name"] == "Acme"


def test_drop_offbrand_llm_failsafe(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("llm down")

    monkeypatch.setattr(kr._llm, "orchestrator_json", boom)
    assert kr._drop_offbrand_llm([{"keyword": "a"}], {}) == set()
    monkeypatch.setattr(kr._llm, "orchestrator_json", lambda *a, **k: ["not", "a", "dict"])
    assert kr._drop_offbrand_llm([{"keyword": "a"}], {}) == set()
    monkeypatch.setattr(kr._llm, "orchestrator_json", lambda *a, **k: {"drop": None})
    assert kr._drop_offbrand_llm([{"keyword": "a"}], {}) == set()


def test_seed_llm_normalizes_items(monkeypatch):
    seen = {}

    def fake(system, user, tier="full", bill=None, **kw):
        seen.update(user=user, tier=tier, bill=bill)
        return {"keywords": [
            {"keyword": " plumber cincinnati ", "kind": "PRIMARY", "intent": "local", "rationale": "r" * 500},
            {"keyword": "weird", "kind": "nonsense"},
            {"keyword": "no kind"},
            {"keyword": "   "},
            "not a dict",
            {"kind": "primary"},
        ]}

    monkeypatch.setattr(kr._llm, "orchestrator_json", fake)
    out = kr._seed_llm({"business_id": 2, "name": "Acme"})
    assert [o["keyword"] for o in out] == ["plumber cincinnati", "weird", "no kind"]
    assert out[0]["kind"] == "primary" and out[0]["intent"] == "local"
    assert len(out[0]["rationale"]) == 240
    assert out[1]["kind"] == "secondary" and out[2]["kind"] == "secondary"
    assert out[1]["intent"] == "commercial"
    assert all(o["source"] == "llm_seed" for o in out)
    assert seen["bill"] == {"business_id": 2, "operation": "keyword_seed"}
    assert seen["tier"] == "mid"


def test_seed_llm_bad_response(monkeypatch):
    monkeypatch.setattr(kr._llm, "orchestrator_json", lambda *a, **k: None)
    assert kr._seed_llm({}) == []
    monkeypatch.setattr(kr._llm, "orchestrator_json", lambda *a, **k: {"keywords": None})
    assert kr._seed_llm({}) == []


# ---------------------------------------------------------------------------
# Serper
# ---------------------------------------------------------------------------
def test_serper_delegates_to_cached_post(monkeypatch):
    seen = {}

    def fake(endpoint, body, business_id=None, **kw):
        seen.update(endpoint=endpoint, body=body, business_id=business_id)
        return {"ok": 1}

    monkeypatch.setattr("rep_engine.serper.cached_post", fake)
    assert kr._serper("search", {"q": "x"}, 5) == {"ok": 1}
    assert seen == {"endpoint": "search", "body": {"q": "x"}, "business_id": 5}


def test_expand_with_serper_classifies(monkeypatch):
    calls = []

    def fake(endpoint, body, business_id=None):
        calls.append((endpoint, body, business_id))
        if endpoint == "search":
            return {"relatedSearches": [{"query": "rel one"}, "rel two", {"query": ""}],
                    "peopleAlsoAsk": [{"question": "why q?"}, "plain q", {}]}
        return {"suggestions": [{"value": "auto one"}, "auto two", {"value": ""}]}

    monkeypatch.setattr(kr, "_serper", fake)
    out = kr._expand_with_serper("plumber", "Cincinnati, OH", 8)
    by_src = {}
    for o in out:
        by_src.setdefault(o["source"], []).append(o)
    assert [o["keyword"] for o in by_src["serper_related"]] == ["rel one", "rel two"]
    assert all(o["kind"] == "long_tail" and o["intent"] == "commercial" for o in by_src["serper_related"])
    assert [o["keyword"] for o in by_src["serper_paa"]] == ["why q?", "plain q"]
    assert all(o["kind"] == "question" and o["intent"] == "informational" for o in by_src["serper_paa"])
    assert [o["keyword"] for o in by_src["serper_autocomplete"]] == ["auto one", "auto two"]
    assert calls[0][1] == {"q": "plumber", "gl": "us", "location": "Cincinnati, OH"}
    assert calls[1][0] == "autocomplete" and calls[1][1] == {"q": "plumber", "gl": "us"}
    assert calls[0][2] == 8


def test_expand_with_serper_no_data_no_location(monkeypatch):
    calls = []
    monkeypatch.setattr(kr, "_serper", lambda e, b, bid=None: calls.append((e, b)) or None)
    assert kr._expand_with_serper("x", "") == []
    assert calls[0][1] == {"q": "x", "gl": "us"}  # no location key


# ---------------------------------------------------------------------------
# _weak_queries / _load_context
# ---------------------------------------------------------------------------
def test_weak_queries_json_string_dedup_and_cap():
    prompts = [{"prompt": f"p{i}"} for i in range(20)] + [{"prompt": "P1"}, "str prompt", {"prompt": "  "}, {}]
    model = json.dumps({"weak_queries": prompts})
    conn = FakeConn([("FROM gap_models", {"one": {"model": model}})])
    out = kr._weak_queries(conn, 1)
    assert out[0] == "p0" and len(out) == 12
    assert out.count("p1") == 1  # "P1" deduped case-insensitively


def test_weak_queries_dict_model_with_strings():
    conn = FakeConn([("FROM gap_models", {"one": {"model": {"weak_queries": ["a", "b", "A"]}}})])
    assert kr._weak_queries(conn, 1) == ["a", "b"]


def test_weak_queries_edge_cases():
    assert kr._weak_queries(FakeConn([("FROM gap_models", {"raise": True})]), 1) == []
    assert kr._weak_queries(FakeConn([("FROM gap_models", {"one": None})]), 1) == []
    assert kr._weak_queries(FakeConn([("FROM gap_models", {"one": {"model": "{not json"}})]), 1) == []
    assert kr._weak_queries(FakeConn([("FROM gap_models", {"one": {"model": [1, 2]}})]), 1) == []
    assert kr._weak_queries(FakeConn([("FROM gap_models", {"one": {"model": {}}})]), 1) == []


def test_load_context_builds_dict(monkeypatch):
    summary = {"pages": [
        {"semantic": {"entity_coverage": {"missing": ["zeta", "alpha"]}}},
        {"semantic": {"entity_coverage": {"missing": ["alpha"]}}},
        {"semantic": None},
    ]}
    fdb = FakeDb([
        ("FROM businesses", {"one": {"name": "Acme", "industry": "plumbing", "services": "s",
                                      "geo": "Cincinnati, OH", "goal": "g", "contested_terms": "t"}}),
        ("FROM site_audits", {"one": {"summary": summary}}),
        ("FROM competitors", {"all": [{"name": "Rival"}, {"name": "Other"}]}),
        ("FROM gap_models", {"one": {"model": {"weak_queries": ["is acme legit"]}}}),
    ])
    monkeypatch.setattr(kr, "db", fdb)
    ctx = kr._load_context(5)
    assert ctx["business_id"] == 5 and ctx["name"] == "Acme"
    assert ctx["site_missing_topics"] == ["alpha", "zeta"]
    assert ctx["competitors"] == ["Rival", "Other"]
    assert ctx["weak_ai_queries"] == ["is acme legit"]
    assert ctx["contested_terms"] == "t"


def test_load_context_no_business(monkeypatch):
    monkeypatch.setattr(kr, "db", FakeDb([("FROM businesses", {"one": None})]))
    assert kr._load_context(1) == {}


def test_load_context_non_dict_summary_and_no_audit(monkeypatch):
    fdb = FakeDb([
        ("FROM businesses", {"one": {"name": "Acme"}}),
        ("FROM site_audits", {"one": {"summary": "stringy"}}),
    ])
    monkeypatch.setattr(kr, "db", fdb)
    ctx = kr._load_context(1)
    assert ctx["site_missing_topics"] == []
    assert ctx["competitors"] == []
    fdb2 = FakeDb([("FROM businesses", {"one": {"name": "Acme"}}),
                   ("FROM site_audits", {"one": None})])
    monkeypatch.setattr(kr, "db", fdb2)
    assert kr._load_context(1)["site_missing_topics"] == []


# ---------------------------------------------------------------------------
# research
# ---------------------------------------------------------------------------
def _setup_research(monkeypatch, seeds, expand=None, llm_drop=None, vol=None, ctx=None):
    fdb = FakeDb()
    monkeypatch.setattr(kr, "db", fdb)
    monkeypatch.setattr(kr, "_ensure", lambda: None)
    monkeypatch.setattr(kr, "_load_context", lambda bid: ctx if ctx is not None else {
        "business_id": bid, "name": "Acme Plumbing Co", "geo": "Cincinnati, OH",
        "competitors": ["Zenith Roofing"], "contested_terms": None, "weak_ai_queries": ["q1", "q2"]})
    monkeypatch.setattr(kr, "_seed_llm", lambda c: seeds)
    monkeypatch.setattr(kr, "_expand_with_serper",
                        (expand or (lambda seed, loc, bid=None: [])))
    monkeypatch.setattr(kr, "_drop_offbrand_llm", lambda cands, c: llm_drop or set())
    monkeypatch.setattr(kr, "_enrich_volume", lambda kws, loc, bid=None: vol or {})
    return fdb


def _seed(kw, kind, intent="commercial"):
    return {"keyword": kw, "kind": kind, "source": "llm_seed", "intent": intent, "rationale": "why"}


def test_research_no_business(monkeypatch):
    monkeypatch.setattr(kr, "_ensure", lambda: None)
    monkeypatch.setattr(kr, "_load_context", lambda bid: {})
    assert kr.research(1) == {"skipped": True, "reason": "no business"}


def test_research_full_flow(monkeypatch):
    monkeypatch.setenv("SERPER_API_KEY", "fake-serper")
    seeds = [
        _seed("plumber cincinnati", "primary"),
        _seed("plumber near me", "local"),
        _seed("is acme plumbing legit", "reputation_defense"),
        _seed("how to fix a leak", "question", "informational"),
        _seed("pipe repair tips", "secondary"),
        _seed("ab", "primary"),  # too short -> ignored
    ]
    expanded_calls = []

    def expand(seed, loc, bid=None):
        expanded_calls.append((seed, loc, bid))
        if seed != "plumber cincinnati":
            return []
        items = [{"keyword": f"long tail {i}", "kind": "long_tail", "source": "serper_related",
                  "intent": "commercial"} for i in range(12)]
        items.append({"keyword": "zenith roofing reviews", "kind": "long_tail",
                      "source": "serper_related", "intent": "commercial"})
        items.append({"keyword": "Plumber Cincinnati", "kind": "long_tail",
                      "source": "serper_related", "intent": "commercial"})  # lower priority duplicate
        return items

    fdb = _setup_research(monkeypatch, seeds, expand=expand,
                          vol={"plumber cincinnati": {"search_volume": 100, "keyword_difficulty": 20, "cpc": 1.5}})
    out = kr.research(7)
    # "ab" (primary) has len<3 and is skipped by _add but is still a seed + would still be expanded
    assert [c[0] for c in expanded_calls] == ["plumber cincinnati", "plumber near me", "ab"]
    assert out["seeds"] == 6
    assert out["serper_candidates"] == 14
    assert out["dropped_offbrand"] == 1
    assert out["dropped_llm"] == 0
    assert out["long_tail"] == 10                      # capped
    assert out["stored"] == 15                         # 5 real seeds + 10 long tail
    assert out["reputation_defense"] == 1
    assert out["weak_queries_grounded"] == 2
    assert out["serper_used"] is True
    assert out["volume_enriched"] == 1
    inserts = [c for c in fdb.conn.calls if c[0].startswith("INSERT INTO target_keywords")]
    deletes = [c for c in fdb.conn.calls if c[0].startswith("DELETE FROM target_keywords")]
    assert len(inserts) == 15 and len(deletes) == 1
    assert fdb.conn.commits == 1
    # reputation_defense is stored first, with priority 110
    assert inserts[0][1][1] == "is acme plumbing legit" and inserts[0][1][5] == 110
    # the primary duplicate kept its higher-priority kind and its volume
    pc = [c for c in inserts if c[1][1] == "plumber cincinnati"][0]
    assert pc[1][2] == "primary" and pc[1][7] == 100 and pc[1][8] == 20 and pc[1][9] == 1.5
    assert all("zenith" not in c[1][1] for c in inserts)


def test_research_llm_drop_applied(monkeypatch):
    seeds = [_seed("plumber cincinnati", "primary"), _seed("how to fix a leak", "question")]
    fdb = _setup_research(monkeypatch, seeds, llm_drop={"how to fix a leak"})
    out = kr.research(1)
    assert out["stored"] == 1 and out["dropped_llm"] == 1
    inserts = [c for c in fdb.conn.calls if c[0].startswith("INSERT")]
    assert [c[1][1] for c in inserts] == ["plumber cincinnati"]
    assert out["serper_used"] is False


def test_research_llm_drop_never_empties_set(monkeypatch):
    seeds = [_seed("plumber cincinnati", "primary")]
    fdb = _setup_research(monkeypatch, seeds, llm_drop={"plumber cincinnati"})
    out = kr.research(1)
    assert out["stored"] == 1  # fail-safe: dropping everything is ignored
    assert out["dropped_llm"] == 1


def test_research_caps_stored_at_45(monkeypatch):
    seeds = [_seed(f"secondary keyword {i}", "secondary") for i in range(60)]
    fdb = _setup_research(monkeypatch, seeds)
    out = kr.research(1)
    assert out["stored"] == 45
    assert len([c for c in fdb.conn.calls if c[0].startswith("INSERT")]) == 45


def test_research_expands_at_most_six_seeds(monkeypatch):
    seeds = [_seed(f"primary term {i}", "primary") for i in range(9)]
    calls = []

    def expand(seed, loc, bid=None):
        calls.append(seed)
        return []

    _setup_research(monkeypatch, seeds, expand=expand)
    kr.research(1)
    assert len(calls) == 6


def test_research_truncates_keyword_to_200(monkeypatch):
    seeds = [_seed("x" * 300, "primary")]
    fdb = _setup_research(monkeypatch, seeds)
    kr.research(1)
    ins = [c for c in fdb.conn.calls if c[0].startswith("INSERT")][0]
    assert len(ins[1][1]) == 200


# ---------------------------------------------------------------------------
# latest / main
# ---------------------------------------------------------------------------
def test_latest_converts_cpc(monkeypatch):
    rows = [{"keyword": "a", "kind": "primary", "cpc": Decimal("1.25")},
            {"keyword": "b", "kind": "local", "cpc": None}]
    fdb = FakeDb([("FROM target_keywords", {"all": rows})])
    monkeypatch.setattr(kr, "db", fdb)
    out = kr.latest(3)
    assert out[0]["cpc"] == 1.25 and isinstance(out[0]["cpc"], float)
    assert out[1]["cpc"] is None
    assert fdb.conn.calls[0][1] == (3,)


def test_main_research_and_show(monkeypatch, capsys):
    monkeypatch.setattr(kr, "research", lambda bid: {"stored": bid})
    monkeypatch.setattr(kr, "latest", lambda bid: [{"keyword": "k", "cpc": Decimal("1.5")}])
    monkeypatch.setattr(sys, "argv", ["keyword_research", "research", "--business-id", "4"])
    kr.main()
    assert json.loads(capsys.readouterr().out) == {"stored": 4}
    monkeypatch.setattr(sys, "argv", ["keyword_research", "show", "--business-id", "4"])
    kr.main()
    shown = json.loads(capsys.readouterr().out)
    assert shown[0]["keyword"] == "k"


def test_main_requires_business_id(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["keyword_research", "show"])
    with pytest.raises(SystemExit):
        kr.main()
