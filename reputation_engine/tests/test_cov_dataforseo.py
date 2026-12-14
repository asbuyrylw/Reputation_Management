"""Coverage tests for rep_engine.dataforseo -- no network, no DB, no keys.

HTTP goes through ``rep_engine.http.request_json`` (patched), the DB through the module-level ``db``
(patched with a SQL-substring-routed fake), cost helpers are patched on ``rep_engine.cost``.
"""
from __future__ import annotations

import datetime as dt

import pytest

from rep_engine import dataforseo as df


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
class R:
    def __init__(self, data=None, ok=True, error=None, status=200):
        self.data = data
        self.ok = ok
        self.failed = not ok
        self.error = error
        self.status = status


class Cur:
    def __init__(self, rows=None, rowcount=0):
        self._rows = rows if rows is not None else []
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    """routes: list of (substring, rows | Exception | callable(params) -> Cur)."""

    def __init__(self, routes=None):
        self.routes = routes or []
        self.executed = []
        self.commits = 0

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        for sub, val in self.routes:
            if sub in sql:
                if isinstance(val, Exception):
                    raise val
                if callable(val):
                    return val(params)
                if isinstance(val, Cur):
                    return val
                return Cur(val)
        return Cur([])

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


class BoomDb:
    def __call__(self):
        raise RuntimeError("db down")


class Clock:
    def __init__(self, step=50.0):
        self.t = 0.0
        self.step = step

    def __call__(self):
        v = self.t
        self.t += self.step
        return v


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_LOGIN", "fake-login")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "fake-pw")
    monkeypatch.delenv("DATAFORSEO_MIN_BALANCE", raising=False)
    monkeypatch.delenv("DATAFORSEO_TRUSTPILOT", raising=False)
    monkeypatch.setattr(df, "_dataforseo_auth", lambda: "AUTH")
    monkeypatch.setattr(df.time, "sleep", lambda s: None)


# ---------------------------------------------------------------------------
# configured / guard
# ---------------------------------------------------------------------------
def test_configured_true_and_false(monkeypatch):
    assert df.configured() is True
    monkeypatch.delenv("DATAFORSEO_PASSWORD")
    assert df.configured() is False
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "x")
    monkeypatch.delenv("DATAFORSEO_LOGIN")
    assert df.configured() is False


def test_guard_ok_floor_zero_skips_balance(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_MIN_BALANCE", "0")
    monkeypatch.setattr(df, "dataforseo_balance", lambda: pytest.fail("balance must not be called"))
    assert df._guard_ok() is True


def test_guard_ok_below_floor(monkeypatch):
    monkeypatch.setattr(df, "dataforseo_balance", lambda: 0.05)
    assert df._guard_ok() is False


def test_guard_ok_above_floor_and_unknown_balance(monkeypatch):
    monkeypatch.setattr(df, "dataforseo_balance", lambda: 5.0)
    assert df._guard_ok() is True
    monkeypatch.setattr(df, "dataforseo_balance", lambda: None)
    assert df._guard_ok() is True


def test_guard_ok_bad_env_falls_back_to_default_floor(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_MIN_BALANCE", "not-a-number")
    monkeypatch.setattr(df, "dataforseo_balance", lambda: 0.10)
    assert df._guard_ok() is False
    monkeypatch.setattr(df, "dataforseo_balance", lambda: 0.50)
    assert df._guard_ok() is True


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------
def test_ensure_tables_runs_ddl_and_commits(monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr(df, "db", fake)
    df._ensure_tables()
    sqls = [s for s, _ in fake.conn.executed]
    assert sum("CREATE TABLE" in s for s in sqls) == 2
    assert sum("CREATE INDEX" in s for s in sqls) == 2
    assert fake.conn.commits == 1


def test_ensure_tables_swallows_errors(monkeypatch):
    monkeypatch.setattr(df, "db", BoomDb())
    df._ensure_tables()  # must not raise


@pytest.mark.parametrize("res", [None, {}, {"skipped": True}, {"keyword": "x", "total_count": None}])
def test_store_mentions_noop(monkeypatch, res):
    monkeypatch.setattr(df, "db", BoomDb())
    monkeypatch.setattr(df, "_ensure_tables", lambda: pytest.fail("must not touch tables"))
    df._store_mentions(1, res)


def test_store_mentions_inserts(monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr(df, "db", fake)
    monkeypatch.setattr(df, "_ensure_tables", lambda: None)
    df._store_mentions(7, {"keyword": "acme", "total_count": 12, "sentiment": {"positive": 3},
                           "sample": [{"url": "u"}]})
    sql, params = fake.conn.executed[-1]
    assert "INSERT INTO dataforseo_mentions" in sql
    assert params[0] == 7 and params[1] == "acme" and params[2] == 12
    assert params[3].obj == {"positive": 3}
    assert params[4].obj == [{"url": "u"}]
    assert fake.conn.commits == 1


def test_store_mentions_empty_sentiment_defaults(monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr(df, "db", fake)
    monkeypatch.setattr(df, "_ensure_tables", lambda: None)
    df._store_mentions(7, {"keyword": "acme", "total_count": 0})
    params = fake.conn.executed[-1][1]
    assert params[3].obj == {} and params[4].obj == []


def test_store_mentions_swallows_db_error(monkeypatch):
    monkeypatch.setattr(df, "db", BoomDb())
    monkeypatch.setattr(df, "_ensure_tables", lambda: None)
    df._store_mentions(7, {"keyword": "acme", "total_count": 1})


@pytest.mark.parametrize("res", [None, {}, {"skipped": True}, {"pending": True}])
def test_store_reviews_noop(monkeypatch, res):
    monkeypatch.setattr(df, "db", BoomDb())
    monkeypatch.setattr(df, "_ensure_tables", lambda: pytest.fail("must not touch tables"))
    df._store_reviews(1, "google", res)


def test_store_reviews_inserts(monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr(df, "db", fake)
    monkeypatch.setattr(df, "_ensure_tables", lambda: None)
    df._store_reviews(3, "google", {"rating": {"value": 4.5}, "reviews_count": 9,
                                    "reviews": [{"text": "great"}]})
    sql, params = fake.conn.executed[-1]
    assert "INSERT INTO dataforseo_reviews" in sql
    assert params[0] == 3 and params[1] == "google"
    assert params[2].obj == {"value": 4.5}
    assert params[3] == 9
    assert params[4].obj == [{"text": "great"}]
    assert fake.conn.commits == 1


def test_store_reviews_swallows_db_error(monkeypatch):
    monkeypatch.setattr(df, "db", BoomDb())
    monkeypatch.setattr(df, "_ensure_tables", lambda: None)
    df._store_reviews(3, "google", {"reviews_count": 0})


def test_latest_mentions_found(monkeypatch):
    when = dt.datetime(2026, 1, 2, 3, 4, 5)
    row = {"keyword": "acme", "total_count": 5, "sentiment": {"a": 1}, "sample": [], "created_at": when}
    monkeypatch.setattr(df, "db", FakeDb([("FROM dataforseo_mentions", [row])]))
    out = df.latest_mentions(1)
    assert out["keyword"] == "acme"
    assert out["total_count"] == 5
    assert out["created_at"] == when.isoformat()


def test_latest_mentions_no_created_at(monkeypatch):
    row = {"keyword": "acme", "total_count": 5, "sentiment": None, "sample": None, "created_at": None}
    monkeypatch.setattr(df, "db", FakeDb([("FROM dataforseo_mentions", [row])]))
    assert df.latest_mentions(1)["created_at"] is None


def test_latest_mentions_none_and_error(monkeypatch):
    monkeypatch.setattr(df, "db", FakeDb([("FROM dataforseo_mentions", [])]))
    assert df.latest_mentions(1) is None
    monkeypatch.setattr(df, "db", BoomDb())
    assert df.latest_mentions(1) is None


def test_latest_reviews_rows_and_truncation(monkeypatch):
    when = dt.datetime(2026, 5, 6)
    rows = [
        {"platform": "google", "rating": {"value": 4}, "reviews_count": 30,
         "reviews": [{"i": i} for i in range(30)], "created_at": when},
        {"platform": "trustpilot", "rating": None, "reviews_count": 0, "reviews": None, "created_at": None},
    ]
    monkeypatch.setattr(df, "db", FakeDb([("FROM dataforseo_reviews", rows)]))
    out = df.latest_reviews(1)
    assert len(out) == 2
    assert len(out[0]["reviews"]) == 20
    assert out[0]["created_at"] == when.isoformat()
    assert out[1]["reviews"] == []
    assert out[1]["created_at"] is None


def test_latest_reviews_error(monkeypatch):
    monkeypatch.setattr(df, "db", BoomDb())
    assert df.latest_reviews(1) == []


# ---------------------------------------------------------------------------
# _post
# ---------------------------------------------------------------------------
class PostHarness:
    def __init__(self, monkeypatch, response=None, exceed=False):
        self.calls = []
        self.costs = []
        self.estimates = []
        self.exceed_checks = []
        self.response = response if response is not None else R({"cost": 0.012, "status_message": "Ok."})
        monkeypatch.setattr(df, "dataforseo_balance", lambda: None)

        def fake_request(method, url, **kw):
            self.calls.append((method, url, kw))
            return self.response

        def fake_estimate(category, units):
            self.estimates.append((category, units))
            return 0.01, "label"

        def fake_exceed(biz, projected):
            self.exceed_checks.append((biz, projected))
            return exceed

        def fake_record(*a, **kw):
            self.costs.append((a, kw))

        monkeypatch.setattr(df._http, "request_json", fake_request)
        monkeypatch.setattr(df._cost, "ext_estimate", fake_estimate)
        monkeypatch.setattr(df._cost, "would_exceed", fake_exceed)
        monkeypatch.setattr(df._cost, "record_cost", fake_record)


def test_post_not_configured(monkeypatch):
    h = PostHarness(monkeypatch)
    monkeypatch.delenv("DATAFORSEO_LOGIN")
    assert df._post("ep", [], 1, "cat", "op") is None
    assert h.calls == []


def test_post_guard_blocks(monkeypatch):
    h = PostHarness(monkeypatch)
    monkeypatch.setattr(df, "dataforseo_balance", lambda: 0.01)
    assert df._post("ep", [], 1, "cat", "op") is None
    assert h.calls == []


def test_post_budget_exceeded(monkeypatch):
    h = PostHarness(monkeypatch, exceed=True)
    assert df._post("ep", [], 1, "cat", "op", units=3) is None
    assert h.estimates == [("cat", 3)]
    assert h.exceed_checks == [(1, 0.01)]
    assert h.calls == []


def test_post_success_shape_and_cost(monkeypatch):
    h = PostHarness(monkeypatch)
    body = [{"a": 1}]
    out = df._post("some/endpoint", body, 5, "mentions", "the-op", units=2, unit_label="calls", timeout=33)
    assert out == {"cost": 0.012, "status_message": "Ok."}
    method, url, kw = h.calls[0]
    assert method == "POST"
    assert url == "https://api.dataforseo.com/v3/some/endpoint"
    assert kw["headers"]["Authorization"] == "Basic AUTH"
    assert kw["headers"]["Content-Type"] == "application/json"
    assert kw["json"] == body
    assert kw["timeout"] == 33
    assert kw["max_retries"] == 2
    assert kw["guard_redirects"] is True
    (args, ckw) = h.costs[0]
    assert args == (5, None, "mentions", "dataforseo", "the-op")
    assert ckw["cost_usd"] == pytest.approx(0.012)
    assert ckw["units"] == 2 and ckw["unit_label"] == "calls"
    assert ckw["detail"]["endpoint"] == "some/endpoint"
    assert ckw["detail"]["exact_cost"] == 0.012
    assert ckw["detail"]["status"] == "Ok."


def test_post_without_business_id_skips_budget_check(monkeypatch):
    h = PostHarness(monkeypatch)
    out = df._post("ep", [], None, "cat", "op")
    assert out is not None
    assert h.estimates == [] and h.exceed_checks == []
    assert h.costs[0][0][0] is None


def test_post_missing_cost_records_zero(monkeypatch):
    h = PostHarness(monkeypatch, response=R({"status_message": "Ok."}))
    df._post("ep", [], 1, "cat", "op")
    assert h.costs[0][1]["cost_usd"] == 0.0


def test_post_http_failure(monkeypatch):
    h = PostHarness(monkeypatch, response=R(None, ok=False, error="boom", status=500))
    assert df._post("ep", [], 1, "cat", "op") is None
    assert h.costs == []


def test_post_non_dict_data(monkeypatch):
    h = PostHarness(monkeypatch, response=R([1, 2, 3]))
    assert df._post("ep", [], 1, "cat", "op") is None
    assert h.costs == []


def test_post_record_cost_error_swallowed(monkeypatch):
    PostHarness(monkeypatch)

    def bad_record(*a, **kw):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(df._cost, "record_cost", bad_record)
    assert df._post("ep", [], 1, "cat", "op") == {"cost": 0.012, "status_message": "Ok."}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def test_biz_found_and_missing(monkeypatch):
    monkeypatch.setattr(df, "db", FakeDb([("FROM businesses", [{"name": "Acme", "domain": "acme.com"}])]))
    assert df._biz(1) == {"name": "Acme", "domain": "acme.com"}
    monkeypatch.setattr(df, "db", FakeDb([("FROM businesses", [])]))
    assert df._biz(1) == {}


def test_rel_tokens():
    assert df._rel_tokens(None) == set()
    toks = df._rel_tokens("Best retirement planning services in Cincinnati, Ohio and the web")
    assert "retirement" in toks and "planning" in toks
    assert "best" not in toks and "services" not in toks and "cincinnati" not in toks
    assert "and" not in toks
    assert "web" not in toks  # shorter than 4 letters


def test_clean_domain():
    assert df._clean_domain(None) == ""
    assert df._clean_domain("  HTTPS://www.Example.com/path/x ") == "example.com"
    assert df._clean_domain("http://example.org") == "example.org"
    assert df._clean_domain("www.example.net/a") == "example.net"
    assert df._clean_domain("plain.com") == "plain.com"


# ---------------------------------------------------------------------------
# ranked_keywords
# ---------------------------------------------------------------------------
def test_ranked_keywords_empty_domain(monkeypatch):
    monkeypatch.setattr(df, "_post", lambda *a, **k: pytest.fail("must not post"))
    assert df.ranked_keywords("") == []
    assert df.ranked_keywords(None) == []


def test_ranked_keywords_request_and_parse(monkeypatch):
    seen = {}

    def fake_post(endpoint, body, business_id, category, op, **kw):
        seen.update(endpoint=endpoint, body=body, business_id=business_id, category=category, op=op)
        return {"tasks": [{"result": [{"items": [
            {"keyword_data": {"keyword": "retirement plan",
                              "keyword_info": {"search_volume": 900, "cpc": 2.5}},
             "ranked_serp_element": {"serp_item": {"rank_absolute": 3}}},
            {"keyword_data": None, "ranked_serp_element": None},
        ]}]}, {"result": None}]}

    monkeypatch.setattr(df, "_post", fake_post)
    monkeypatch.setattr(df, "_dfs_labs_location", lambda geo: "LOC:" + geo)
    out = df.ranked_keywords("https://www.Rival.com/x", business_id=4, geo="Austin, TX", limit=5000)
    assert seen["endpoint"] == "dataforseo_labs/google/ranked_keywords/live"
    assert seen["category"] == "competitor_intel"
    assert seen["op"] == "labs/ranked_keywords"
    assert seen["business_id"] == 4
    b = seen["body"][0]
    assert b["target"] == "rival.com"
    assert b["location_name"] == "LOC:Austin, TX"
    assert b["language_name"] == "English"
    assert b["limit"] == 1000
    assert b["order_by"] == ["keyword_data.keyword_info.search_volume,desc"]
    assert out[0] == {"keyword": "retirement plan", "search_volume": 900, "cpc": 2.5, "rank": 3}
    assert out[1] == {"keyword": None, "search_volume": None, "cpc": None, "rank": None}
    assert len(out) == 2


def test_ranked_keywords_limit_floor_and_no_data(monkeypatch):
    seen = {}

    def fake_post(endpoint, body, *a, **k):
        seen["limit"] = body[0]["limit"]
        return None

    monkeypatch.setattr(df, "_post", fake_post)
    monkeypatch.setattr(df, "_dfs_labs_location", lambda geo: "x")
    assert df.ranked_keywords("a.com", limit=0) == []
    assert seen["limit"] == 1


def test_ranked_keywords_no_tasks(monkeypatch):
    monkeypatch.setattr(df, "_post", lambda *a, **k: {"tasks": None})
    monkeypatch.setattr(df, "_dfs_labs_location", lambda geo: "x")
    assert df.ranked_keywords("a.com") == []


# ---------------------------------------------------------------------------
# keyword_gaps
# ---------------------------------------------------------------------------
def _gap_db(comps, have_rows, rowcount=1, biz=None, insert_error=None):
    biz_rows = [biz] if biz is not None else []
    routes = [
        ("INSERT INTO target_keywords", (lambda p: Cur([], rowcount)) if insert_error is None else insert_error),
        ("FROM competitors", comps),
        ("SELECT keyword FROM target_keywords", have_rows),
        ("FROM businesses", biz_rows),
    ]
    return FakeDb(routes)


def test_keyword_gaps_not_configured(monkeypatch):
    monkeypatch.delenv("DATAFORSEO_LOGIN")
    out = df.keyword_gaps(1)
    assert out == {"skipped": True, "reason": "DataForSEO not configured"}


def test_keyword_gaps_no_competitors(monkeypatch):
    monkeypatch.setattr(df, "db", _gap_db([], [], biz={"geo": "", "services": "", "industry": ""}))
    out = df.keyword_gaps(1)
    assert out == {"skipped": True, "reason": "no competitors with a domain set"}


def test_keyword_gaps_filters_and_stores(monkeypatch):
    fake = _gap_db(
        comps=[{"name": "Rival Wealth", "domain": "https://www.rivalwealth.com"}],
        have_rows=[{"keyword": "Existing Retirement Plan"}, {"keyword": None}],
        biz={"geo": "Ohio", "services": "retirement planning", "industry": "financial advisory"},
    )
    monkeypatch.setattr(df, "db", fake)
    calls = []

    def fake_ranked(domain, business_id, geo, limit):
        calls.append((domain, business_id, geo, limit))
        return [
            {"keyword": "retirement income strategy", "search_volume": 500, "cpc": 3.0},
            {"keyword": "retirement income strategy", "search_volume": 800, "cpc": 4.0},  # higher vol wins
            {"keyword": "existing retirement plan", "search_volume": 999, "cpc": 1.0},    # already have
            {"keyword": "rivalwealth login", "search_volume": 900, "cpc": 1.0},           # brand word
            {"keyword": "tiny retirement term", "search_volume": 5, "cpc": 1.0},          # below floor
            {"keyword": "pizza recipes", "search_volume": 5000, "cpc": 0.1},              # irrelevant
            {"keyword": "", "search_volume": 5000, "cpc": 0.1},                           # empty
            {"keyword": None, "search_volume": None, "cpc": None},
            {"keyword": "financial advisory fees", "search_volume": None, "cpc": None},  # no volume
        ]

    monkeypatch.setattr(df, "ranked_keywords", fake_ranked)
    out = df.keyword_gaps(9, per_competitor=25)
    assert calls == [("https://www.rivalwealth.com", 9, "Ohio", 25)]
    assert out["competitors"] == 1
    assert out["gaps_found"] == 1
    assert out["stored"] == 1
    assert out["top_gaps"] == [{"keyword": "retirement income strategy", "search_volume": 800,
                                "cpc": 4.0, "competitor": "Rival Wealth"}]
    inserts = [(s, p) for s, p in fake.conn.executed if "INSERT INTO target_keywords" in s]
    assert len(inserts) == 1
    p = inserts[0][1]
    assert p[0] == 9 and p[1] == "retirement income strategy"
    assert "Rival Wealth" in p[2]
    assert p[3] == 800 and p[4] == 4.0
    assert fake.conn.commits == 1


def test_keyword_gaps_insert_error_swallowed(monkeypatch):
    fake = _gap_db(
        comps=[{"name": "Rival", "domain": "rival.com"}],
        have_rows=[],
        biz={"geo": "", "services": "retirement planning", "industry": ""},
        insert_error=RuntimeError("dup"),
    )
    monkeypatch.setattr(df, "db", fake)
    monkeypatch.setattr(df, "ranked_keywords", lambda *a, **k: [
        {"keyword": "retirement planning tips", "search_volume": 100, "cpc": 1.0}])
    out = df.keyword_gaps(1)
    assert out["gaps_found"] == 1
    assert out["stored"] == 0
    assert fake.conn.commits == 1


def test_keyword_gaps_caps_top_ten_and_forty(monkeypatch):
    fake = _gap_db(
        comps=[{"name": "Rival", "domain": "rival.com"}],
        have_rows=[],
        biz={"geo": "", "services": "retirement", "industry": ""},
    )
    monkeypatch.setattr(df, "db", fake)
    monkeypatch.setattr(df, "ranked_keywords", lambda *a, **k: [
        {"keyword": f"retirement topic {i}", "search_volume": 100 + i, "cpc": 1.0} for i in range(60)])
    out = df.keyword_gaps(1)
    assert out["gaps_found"] == 60
    assert out["stored"] == 40
    assert len(out["top_gaps"]) == 10
    assert out["top_gaps"][0]["search_volume"] == 159


def test_keyword_gaps_relevance_from_existing_keywords(monkeypatch):
    fake = _gap_db(
        comps=[{"name": "Rival", "domain": "rival.com"}],
        have_rows=[{"keyword": "annuity quotes"}],
        biz={"geo": "", "services": "", "industry": ""},
    )
    monkeypatch.setattr(df, "db", fake)
    monkeypatch.setattr(df, "ranked_keywords", lambda *a, **k: [
        {"keyword": "annuity rates today", "search_volume": 50, "cpc": 1.0}])
    out = df.keyword_gaps(1)
    assert out["gaps_found"] == 1


# ---------------------------------------------------------------------------
# mentions
# ---------------------------------------------------------------------------
def test_mentions_not_configured(monkeypatch):
    monkeypatch.delenv("DATAFORSEO_PASSWORD")
    assert df.mentions(1) == {"skipped": True, "reason": "DataForSEO not configured"}


def test_mentions_no_keyword(monkeypatch):
    monkeypatch.setattr(df, "_biz", lambda b: {"name": None})
    assert df.mentions(1) == {"skipped": True, "reason": "no brand keyword"}
    assert df.mentions(1, keyword="   ") == {"skipped": True, "reason": "no brand keyword"}


def test_mentions_no_data(monkeypatch):
    monkeypatch.setattr(df, "_post", lambda *a, **k: None)
    out = df.mentions(1, keyword="Acme")
    assert out["skipped"] is True
    assert "Content Analysis" in out["reason"]


def test_mentions_parse_and_request(monkeypatch):
    seen = {}
    items = [{"url": f"https://x/{i}", "main_title": f"t{i}",
              "sentiment_connotations": {"positive": i}} for i in range(12)]
    items[0] = {"url": None, "main_title": "no url", "sentiment_connotations": None}

    def fake_post(endpoint, body, business_id, category, op, **kw):
        seen.update(endpoint=endpoint, body=body, business_id=business_id, category=category, op=op)
        return {"tasks": [{"result": [{"total_count": 321, "sentiment_connotations": {"positive": 10},
                                       "items": items}]}]}

    monkeypatch.setattr(df, "_post", fake_post)
    monkeypatch.setattr(df, "_biz", lambda b: {"name": "Acme Co"})
    out = df.mentions(2)
    assert seen["endpoint"] == "content_analysis/search/live"
    assert seen["category"] == "mentions" and seen["op"] == "content_analysis/search"
    b = seen["body"][0]
    assert b["keyword"] == "Acme Co"
    assert b["internal_list_limit"] == 20
    assert b["positive_connotation_threshold"] == 0.4
    assert "news" in b["page_type"] and "blogs" in b["page_type"]
    assert out["keyword"] == "Acme Co"
    assert out["total_count"] == 321
    assert out["sentiment"] == {"positive": 10}
    assert len(out["sample"]) == 10
    assert out["sample"][0] == {"url": "", "title": "no url", "sentiment": {}}


def test_mentions_sentiment_falls_back_to_rating_then_empty(monkeypatch):
    monkeypatch.setattr(df, "_post", lambda *a, **k: {"tasks": [{"result": [{"total_count": 1, "rating": {"v": 4}}]}]})
    assert df.mentions(1, keyword="x")["sentiment"] == {"v": 4}
    monkeypatch.setattr(df, "_post", lambda *a, **k: {"tasks": [{"result": [{"total_count": 1}]}]})
    assert df.mentions(1, keyword="x")["sentiment"] == {}
    assert df.mentions(1, keyword="x")["sample"] == []


def test_mentions_empty_tasks(monkeypatch):
    monkeypatch.setattr(df, "_post", lambda *a, **k: {"tasks": []})
    out = df.mentions(1, keyword="x")
    assert out["total_count"] is None
    assert out["sample"] == []


# ---------------------------------------------------------------------------
# get_reviews
# ---------------------------------------------------------------------------
def test_get_reviews_not_configured(monkeypatch):
    monkeypatch.delenv("DATAFORSEO_LOGIN")
    assert df.get_reviews(1)["reason"] == "DataForSEO not configured"


def test_get_reviews_unsupported_platform():
    out = df.get_reviews(1, platform="yelp")
    assert out == {"skipped": True, "reason": "unsupported platform 'yelp'"}


def test_get_reviews_no_term(monkeypatch):
    monkeypatch.setattr(df, "_biz", lambda b: {})
    assert df.get_reviews(1)["reason"] == "no business name/term to look up"


def test_get_reviews_task_post_failed(monkeypatch):
    monkeypatch.setattr(df, "_biz", lambda b: {"name": "Acme"})
    monkeypatch.setattr(df, "_post", lambda *a, **k: None)
    assert df.get_reviews(1) == {"skipped": True, "reason": "task_post failed"}


def test_get_reviews_no_task_id(monkeypatch):
    monkeypatch.setattr(df, "_biz", lambda b: {"name": "Acme"})
    monkeypatch.setattr(df, "_post", lambda *a, **k: {"tasks": [{"status_message": "Bad"}]})
    out = df.get_reviews(1)
    assert out == {"skipped": True, "reason": "no task id", "status": "Bad"}


def _review_task(monkeypatch, ready_data, got_data, got_ok=True, ready_ok=True):
    posted = {}
    monkeypatch.setattr(df, "_biz", lambda b: {"name": "Acme Co"})

    def fake_post(endpoint, body, business_id, category, op, **kw):
        posted.update(endpoint=endpoint, body=body, category=category, op=op, business_id=business_id)
        return {"tasks": [{"id": "T1"}]}

    monkeypatch.setattr(df, "_post", fake_post)
    gets = []

    def fake_request(method, url, **kw):
        gets.append((method, url, kw))
        if "tasks_ready" in url:
            return R(ready_data, ok=ready_ok)
        return R(got_data, ok=got_ok)

    monkeypatch.setattr(df._http, "request_json", fake_request)
    monkeypatch.setattr(df.time, "monotonic", Clock())
    return posted, gets


def test_get_reviews_success(monkeypatch):
    ready = {"tasks": [{"result": [{"id": "OTHER"}, {"id": "T1"}, {}]}]}
    got = {"tasks": [{"result": [{"rating": {"value": 4.7}, "reviews_count": 123, "items": [
        {"rating": {"value": 5}, "review_text": "great", "profile_name": "Ann", "timestamp": "2026-01-01"},
        {"rating": None, "review_text": "meh", "profile_name": "Bob", "timestamp": None},
        {"rating": {"value": 1}, "review_text": "", "profile_name": "Skip", "timestamp": "t"},
    ]}]}]}
    posted, gets = _review_task(monkeypatch, ready, got)
    out = df.get_reviews(3, platform="google", depth=5)
    assert posted["endpoint"] == "business_data/google/reviews/task_post"
    assert posted["category"] == "reviews" and posted["op"] == "google/reviews.post"
    pb = posted["body"][0]
    assert pb["keyword"] == "Acme Co"
    assert pb["depth"] == 10  # floor
    assert pb["location_name"] == "United States" and pb["language_name"] == "English"
    # one tasks_ready poll then one task_get
    assert [("tasks_ready" in u, "task_get/T1" in u) for _, u, _ in gets] == [(True, False), (False, True)]
    for method, _, kw in gets:
        assert method == "GET"
        assert kw["headers"] == {"Authorization": "Basic AUTH"}
        assert kw["guard_redirects"] is True
    assert out["platform"] == "google"
    assert out["business"] == "Acme Co"
    assert out["rating"] == {"value": 4.7}
    assert out["reviews_count"] == 123
    assert out["reviews"] == [
        {"rating": 5, "text": "great", "author": "Ann", "date": "2026-01-01"},
        {"rating": None, "text": "meh", "author": "Bob", "date": None},
    ]


def test_get_reviews_depth_cap_and_trustpilot_endpoint(monkeypatch):
    got = {"tasks": [{"result": [{"items": [
        {"review_text": f"r{i}", "profile_name": "x"} for i in range(30)]}]}]}
    posted, _ = _review_task(monkeypatch, {"tasks": [{"result": [{"id": "T1"}]}]}, got)
    out = df.get_reviews(3, platform="trustpilot", term="Custom Term", depth=9999)
    assert posted["endpoint"] == "business_data/trustpilot/reviews/task_post"
    assert posted["body"][0]["depth"] == 700
    assert posted["body"][0]["keyword"] == "Custom Term"
    assert len(out["reviews"]) == 30


def test_get_reviews_never_ready_times_out_then_pending(monkeypatch):
    posted, gets = _review_task(monkeypatch, {"tasks": [{"result": [{"id": "NOT-MINE"}]}]}, None, got_ok=False)
    out = df.get_reviews(3, poll_secs=90)
    assert out["pending"] is True
    assert out["task_id"] == "T1"
    assert "retrieve later" in out["reason"]
    assert any("tasks_ready" in u for _, u, _ in gets)
    assert "task_get/T1" in gets[-1][1]


def test_get_reviews_ready_call_failure_still_fetches(monkeypatch):
    got = {"tasks": [{"result": [{"rating": None, "reviews_count": 0, "items": []}]}]}
    _review_task(monkeypatch, None, got, ready_ok=False)
    out = df.get_reviews(3, poll_secs=10)
    assert out["reviews"] == []
    assert out["reviews_count"] == 0


def test_get_reviews_get_returns_non_dict(monkeypatch):
    _review_task(monkeypatch, {"tasks": [{"result": [{"id": "T1"}]}]}, ["not", "dict"])
    out = df.get_reviews(3)
    assert out["pending"] is True


# ---------------------------------------------------------------------------
# job entry points
# ---------------------------------------------------------------------------
def test_run_intel(monkeypatch):
    stored = []
    monkeypatch.setattr(df, "keyword_gaps", lambda b: {"g": b})
    monkeypatch.setattr(df, "mentions", lambda b: {"m": b, "total_count": 1})
    monkeypatch.setattr(df, "_store_mentions", lambda b, r: stored.append((b, r)))
    out = df.run_intel(4)
    assert out == {"keyword_gaps": {"g": 4}, "mentions": {"m": 4, "total_count": 1}}
    assert stored == [(4, {"m": 4, "total_count": 1})]


def test_run_reviews_google_only(monkeypatch):
    stored = []
    monkeypatch.setattr(df, "get_reviews", lambda b, p, *a, **k: {"platform": p})
    monkeypatch.setattr(df, "_store_reviews", lambda b, p, r: stored.append((b, p, r)))
    out = df.run_reviews(6)
    assert out == {"google": {"platform": "google"}}
    assert stored == [(6, "google", {"platform": "google"})]


@pytest.mark.parametrize("flag", ["1", "true", "YES", " on "])
def test_run_reviews_with_trustpilot(monkeypatch, flag):
    stored = []
    monkeypatch.setenv("DATAFORSEO_TRUSTPILOT", flag)
    monkeypatch.setattr(df, "get_reviews", lambda b, p, *a, **k: {"platform": p})
    monkeypatch.setattr(df, "_store_reviews", lambda b, p, r: stored.append(p))
    out = df.run_reviews(6)
    assert set(out) == {"google", "trustpilot"}
    assert stored == ["google", "trustpilot"]


def test_run_reviews_trustpilot_off_values(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_TRUSTPILOT", "0")
    monkeypatch.setattr(df, "get_reviews", lambda b, p, *a, **k: {"platform": p})
    monkeypatch.setattr(df, "_store_reviews", lambda *a: None)
    assert set(df.run_reviews(6)) == {"google"}
