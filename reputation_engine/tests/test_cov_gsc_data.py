"""Behavior tests for rep_engine.gsc_data with a fake DB and a fake GSC provider (no network, no DB)."""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from rep_engine import gsc_data as g

TODAY = date(2026, 6, 30)


class Cur:
    def __init__(self, rows=None, rowcount=0):
        self.rows = rows or []
        self.rowcount = rowcount

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeDB:
    """Routes a statement to a canned result by SQL substring; records every call."""

    def __init__(self, routes=None):
        self.routes = list(routes or [])
        self.calls = []

    def add(self, sub, result):
        self.routes.append((sub, result))

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def commit(self):
        pass

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        for sub, res in self.routes:
            if sub in sql:
                if isinstance(res, Exception):
                    raise res
                if callable(res):
                    res = res(sql, params)
                if isinstance(res, Cur):
                    return res
                if isinstance(res, dict):
                    return Cur([res])
                return Cur(list(res))
        return Cur([])

    def sqls(self, sub):
        return [c for c in self.calls if sub in c[0]]


class FakeProvider:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def query_search_analytics(self, token, prop, **kw):
        self.calls.append((token, prop, kw))
        if self.responses:
            return self.responses.pop(0)
        return {"ok": True, "rows": []}


@pytest.fixture
def fdb(monkeypatch):
    d = FakeDB()
    monkeypatch.setattr(g, "db", d)
    monkeypatch.setattr(g, "_today", lambda: TODAY)
    return d


# ---------------------------------------------------------------- helpers
@pytest.mark.parametrize("raw,expected", [
    ("", ""),
    (None, ""),
    ("https://www.Example.com/Blog/post/", "example.com/Blog/post"),
    ("example.com/a?x=1#frag", "example.com/a"),
    ("  http://WWW.Foo.org  ", "foo.org"),
    ("www.foo.org/", "foo.org"),
])
def test_norm_url(raw, expected):
    assert g._norm_url(raw) == expected


def test_row_vals_defaults_and_coercion():
    assert g._row_vals({}) == (0, 0, None, None)
    assert g._row_vals({"clicks": "7", "impressions": 12.0, "ctr": 0.5, "position": 3.2}) == (7, 12, 0.5, 3.2)
    assert g._row_vals({"clicks": None, "impressions": None}) == (0, 0, None, None)


def test_real_today_returns_utc_date():
    # no fixture requested here, so g._today is the real function
    assert isinstance(g._today(), date)


# ---------------------------------------------------------------- _connection
def test_connection_none_without_row(fdb):
    assert g._connection(1) is None


def test_connection_none_without_creds(fdb, monkeypatch):
    fdb.add("platform_connections", {"id": 5})
    monkeypatch.setattr(g._vault, "credentials", lambda cid, bid: None)
    assert g._connection(1) is None


def test_connection_none_without_property(fdb, monkeypatch):
    fdb.add("platform_connections", {"id": 5})
    monkeypatch.setattr(g._vault, "credentials", lambda cid, bid: {"id": 5, "access_token": "t", "meta": {}})
    assert g._connection(1) is None


def test_connection_property_from_meta(fdb, monkeypatch):
    fdb.add("platform_connections", {"id": 5})
    seen = {}

    def creds(cid, bid):
        seen["args"] = (cid, bid)
        return {"id": 5, "access_token": "t", "meta": {"gsc_property": "sc-domain:x.com"}, "account_ref": "other"}

    monkeypatch.setattr(g._vault, "credentials", creds)
    out = g._connection(9)
    assert out["property"] == "sc-domain:x.com"
    assert seen["args"] == (5, 9)


def test_connection_property_falls_back_to_account_ref(fdb, monkeypatch):
    fdb.add("platform_connections", {"id": 5})
    monkeypatch.setattr(g._vault, "credentials",
                        lambda cid, bid: {"id": 5, "access_token": "t", "meta": None, "account_ref": "https://x.com/"})
    assert g._connection(1)["property"] == "https://x.com/"


def test_provider_imports_module():
    mod = g._provider()
    assert hasattr(mod, "query_search_analytics")


# ---------------------------------------------------------------- _our_urls
def test_our_urls_combines_assets_and_publish_targets(fdb):
    fdb.add("FROM assets", [{"id": 1, "published_url": "https://www.x.com/a/"},
                            {"id": 2, "published_url": ""}])
    fdb.add("FROM publish_targets", [{"asset_id": 3, "external_url": "https://x.com/b"},
                                     {"asset_id": 9, "external_url": "https://x.com/a"},  # already mapped -> kept as asset 1
                                     {"asset_id": 4, "external_url": None}])
    out = g._our_urls(1)
    assert out == {"x.com/a": 1, "x.com/b": 3}


def test_our_urls_survives_missing_publish_targets(fdb):
    fdb.add("FROM assets", [{"id": 1, "published_url": "https://x.com/a"}])
    fdb.add("FROM publish_targets", RuntimeError("no such table"))
    assert g._our_urls(1) == {"x.com/a": 1}


# ---------------------------------------------------------------- ingest
def test_ingest_skips_without_connection(fdb):
    out = g.ingest(1)
    assert out == {"skipped": True, "reason": "no active Google Search Console connection/property"}


def _setup_conn(fdb, monkeypatch, prov, mx=None):
    fdb.add("kind='google_search_console'", {"id": 7})
    monkeypatch.setattr(g._vault, "credentials",
                        lambda cid, bid: {"id": 7, "access_token": "tok", "meta": {"gsc_property": "sc-domain:x.com"}})
    fdb.add("MAX(date) m", {"m": mx})
    monkeypatch.setattr(g, "_provider", lambda: prov)


def test_ingest_first_run_backfills_final_state(fdb, monkeypatch):
    prov = FakeProvider([
        {"ok": True, "rows": [{"keys": ["2026-06-01"], "clicks": 3, "impressions": 40, "ctr": 0.075, "position": 4.2},
                              {"keys": ["2026-06-02"], "clicks": 1, "impressions": 10, "ctr": 0.1, "position": 6}]},
        {"ok": True, "rows": [{"keys": ["plumber"], "clicks": 2, "impressions": 20, "ctr": 0.1, "position": 5}]},
        {"ok": True, "rows": [{"keys": ["https://x.com/a"], "clicks": 2, "impressions": 20, "ctr": 0.1, "position": 5},
                              {"keys": ["https://other.com/z"], "clicks": 0, "impressions": 2}]},
    ])
    _setup_conn(fdb, monkeypatch, prov, mx=None)
    fdb.add("FROM assets", [{"id": 11, "published_url": "https://www.x.com/a/"}])
    out = g.ingest(1)
    assert out == {"property": "sc-domain:x.com", "days_ingested": 2, "backfilled": True,
                   "top_queries": 1, "top_pages": 2, "our_pages": 1}
    daily = prov.calls[0][2]
    assert daily["dimensions"] == ["date"]
    assert daily["data_state"] == "final"
    assert daily["start_date"] == (TODAY - timedelta(days=g.BACKFILL_DAYS)).isoformat()
    assert daily["end_date"] == (TODAY - timedelta(days=1)).isoformat()
    assert prov.calls[0][0] == "tok"
    # windowed pulls end at today-3 and span 28 days
    qcall = prov.calls[1][2]
    assert qcall["dimensions"] == ["query"] and qcall["row_limit"] == g.TOPN
    assert qcall["end_date"] == (TODAY - timedelta(days=3)).isoformat()
    assert qcall["start_date"] == (TODAY - timedelta(days=3 + 27)).isoformat()
    # our page matched asset 11, foreign page unmatched
    page_inserts = fdb.sqls("INSERT INTO gsc_page_stats")
    assert page_inserts[0][1][-2:] == (True, 11)
    assert page_inserts[1][1][-2:] == (False, None)


def test_ingest_incremental_uses_fresh_state_and_lag(fdb, monkeypatch):
    prov = FakeProvider([{"ok": True, "rows": []}, {"ok": False}, {"ok": False}])
    mx = date(2026, 6, 20)
    _setup_conn(fdb, monkeypatch, prov, mx=mx)
    out = g.ingest(1)
    assert out["backfilled"] is False
    assert out["days_ingested"] == 0 and out["top_queries"] == 0 and out["top_pages"] == 0
    daily = prov.calls[0][2]
    assert daily["data_state"] == "fresh"
    assert daily["start_date"] == (mx - timedelta(days=g.LAG_DAYS)).isoformat()


# ---------------------------------------------------------------- _ingest_daily
def test_ingest_daily_stops_on_error(fdb):
    prov = FakeProvider([{"ok": False}])
    assert g._ingest_daily(prov, "t", "p", 1, 2, "a", "b", "final") == 0
    assert fdb.sqls("INSERT") == []


def test_ingest_daily_stops_on_empty_rows(fdb):
    prov = FakeProvider([{"ok": True, "rows": []}])
    assert g._ingest_daily(prov, "t", "p", 1, 2, "a", "b", "final") == 0


def test_ingest_daily_paginates_until_short_page(fdb, monkeypatch):
    monkeypatch.setattr(g, "ROW_LIMIT", 2)
    mk = lambda d: {"keys": [d], "clicks": 1, "impressions": 2, "ctr": 0.5, "position": 3}
    prov = FakeProvider([
        {"ok": True, "rows": [mk("2026-01-01"), mk("2026-01-02")]},
        {"ok": True, "rows": [mk("2026-01-03")]},
    ])
    assert g._ingest_daily(prov, "t", "p", 1, 2, "a", "b", "final") == 3
    assert [c[2]["start_row"] for c in prov.calls] == [0, 2]


def test_ingest_daily_swallows_bad_row(fdb):
    class Boom(FakeDB):
        def execute(self, sql, params=None):
            if params and params[3] == "bad":
                raise RuntimeError("db hiccup")
            return super().execute(sql, params)

    boom = Boom()
    import rep_engine.gsc_data as mod
    orig = mod.db
    mod.db = boom
    try:
        prov = FakeProvider([{"ok": True, "rows": [
            {"keys": ["bad"], "clicks": 1}, {"keys": ["2026-01-02"], "clicks": 1}]}])
        assert g._ingest_daily(prov, "t", "p", 1, 2, "a", "b", "fresh") == 1
    finally:
        mod.db = orig


# ---------------------------------------------------------------- _ingest_window
def test_ingest_window_not_ok_returns_zero(fdb):
    prov = FakeProvider([{"ok": False}])
    assert g._ingest_window(prov, "t", "p", 1, 2, "a", "b", "query") == 0


def test_ingest_window_query_rows(fdb):
    prov = FakeProvider([{"ok": True, "rows": [
        {"keys": ["q1"], "clicks": 5, "impressions": 50, "ctr": 0.1, "position": 4},
        {"keys": ["q2"], "clicks": 1, "impressions": 5, "ctr": 0.2, "position": 9}]}])
    assert g._ingest_window(prov, "t", "p", 1, 2, "2026-01-01", "2026-01-28", "query") == 2
    ins = fdb.sqls("INSERT INTO gsc_query_stats")
    assert ins[0][1] == (1, 2, "p", "2026-01-01", "2026-01-28", "q1", 5, 50, 0.1, 4)


def test_ingest_window_page_without_our_urls(fdb):
    prov = FakeProvider([{"ok": True, "rows": [{"keys": ["https://x.com/a"], "clicks": 1}]}])
    assert g._ingest_window(prov, "t", "p", 1, 2, "a", "b", "page") == 1
    assert fdb.sqls("INSERT INTO gsc_page_stats")[0][1][-2:] == (False, None)


def test_ingest_window_page_with_none_key(fdb):
    prov = FakeProvider([{"ok": True, "rows": [{"keys": [], "clicks": 1}]}])
    assert g._ingest_window(prov, "t", "p", 1, 2, "a", "b", "page", our_urls={"": 5}) == 1


def test_ingest_window_swallows_row_error(monkeypatch):
    class Boom(FakeDB):
        def execute(self, sql, params=None):
            raise RuntimeError("x")

    monkeypatch.setattr(g, "db", Boom())
    prov = FakeProvider([{"ok": True, "rows": [{"keys": ["q"], "clicks": 1}]}])
    assert g._ingest_window(prov, "t", "p", 1, 2, "a", "b", "query") == 0


# ---------------------------------------------------------------- reads
def test_has_connection(fdb):
    assert g._has_connection(1) is False
    fdb.add("SELECT 1 FROM platform_connections", {"x": 1})
    assert g._has_connection(1) is True


def test_latest_no_data_reports_collecting(fdb):
    fdb.add("MAX(date) m", {"m": None})
    fdb.add("SELECT 1 FROM platform_connections", {"x": 1})
    assert g.latest(1) == {"has_data": False, "collecting": True}


def test_latest_computes_deltas_and_ctr(fdb):
    fdb.add("MAX(date) m", {"m": date(2026, 6, 27)})

    def agg(sql, params):
        if "date <=" in sql:
            return {"clicks": 40, "impressions": 800, "position": 7.5}
        return {"clicks": 50, "impressions": 1000, "position": "6.25"}

    fdb.add("COALESCE(SUM(clicks),0) clicks", agg)
    out = g.latest(1)
    assert out["has_data"] is True and out["collecting"] is False
    assert out["as_of"] == "2026-06-27"
    assert out["clicks"] == 50 and out["impressions"] == 1000
    assert out["ctr"] == 0.05
    assert out["position"] == 6.25
    assert out["clicks_delta"] == 10 and out["impressions_delta"] == 200 and out["clicks_prev"] == 40


def test_latest_zero_impressions_and_null_position(fdb):
    fdb.add("MAX(date) m", {"m": date(2026, 6, 27)})
    fdb.add("COALESCE(SUM(clicks),0) clicks", {"clicks": 0, "impressions": 0, "position": None})
    out = g.latest(1)
    assert out["ctr"] is None and out["position"] is None


def _daily_rows():
    return [{"date": date(2026, 1, d), "clicks": d, "impressions": d * 10,
             "ctr": 0.1 if d % 2 else None, "position": 3.5 if d % 2 else None} for d in (1, 2, 3)]


def test_trend_full_and_sliced(fdb):
    fdb.add("FROM gsc_daily", _daily_rows())
    full = g.trend(1)
    assert len(full) == 3
    assert full[0] == {"date": "2026-01-01", "clicks": 1, "impressions": 10, "ctr": 0.1, "position": 3.5}
    assert full[1]["ctr"] is None and full[1]["position"] is None
    last2 = g.trend(1, days=2)
    assert [r["date"] for r in last2] == ["2026-01-02", "2026-01-03"]


def test_top_queries_empty_without_window(fdb):
    fdb.add("MAX(period_end) m", {"m": None})
    assert g.top_queries(1) == []


def test_top_queries_rows(fdb):
    fdb.add("MAX(period_end) m", {"m": date(2026, 6, 27)})
    fdb.add("FROM gsc_query_stats WHERE business_id=%s AND period_end=%s ORDER BY",
            [{"query": "a", "clicks": 3, "impressions": 30, "ctr": "0.1", "position": "4.0"},
             {"query": "b", "clicks": 0, "impressions": 3, "ctr": None, "position": None}])
    out = g.top_queries(1, limit=2)
    assert out[0] == {"query": "a", "clicks": 3, "impressions": 30, "ctr": 0.1, "position": 4.0}
    assert out[1]["ctr"] is None and out[1]["position"] is None
    assert fdb.sqls("ORDER BY clicks DESC")[0][1][-1] == 2


def test_top_pages_empty_without_window(fdb):
    fdb.add("MAX(period_end) m", {"m": None})
    assert g.top_pages(1) == []


@pytest.mark.parametrize("ours", [False, True])
def test_top_pages_ours_only_filters_sql(fdb, ours):
    fdb.add("MAX(period_end) m", {"m": date(2026, 6, 27)})
    fdb.add("FROM gsc_page_stats", [{"page": "p", "clicks": 1, "impressions": 2, "ctr": None,
                                     "position": 2, "is_our_content": True, "asset_id": 4}])
    out = g.top_pages(1, ours_only=ours)
    assert out == [{"page": "p", "clicks": 1, "impressions": 2, "ctr": None, "position": 2.0,
                    "is_our_content": True, "asset_id": 4}]
    last_sql = [c for c in fdb.calls if "SELECT page" in c[0]][0][0]
    assert (" AND is_our_content" in last_sql) is ours


def test_opportunities_empty_and_rounding(fdb):
    fdb.add("MAX(period_end) m", {"m": None})
    assert g.opportunities(1) == []
    fdb.routes.clear()
    fdb.add("MAX(period_end) m", {"m": date(2026, 6, 27)})
    fdb.add("impressions >= 30", [{"query": "q", "impressions": 99, "clicks": 1, "position": 7.26, "ctr": 0.01},
                                   {"query": "r", "impressions": 40, "clicks": 0, "position": None, "ctr": None}])
    out = g.opportunities(1)
    assert out[0]["position"] == 7.3 and out[0]["ctr"] == 0.01
    assert out[1]["position"] is None and out[1]["ctr"] is None


def test_roi_summary_no_data(fdb):
    fdb.add("MIN(date) a", {"a": None, "b": None})
    fdb.add("SELECT 1 FROM platform_connections", {"x": 1})
    assert g.roi_summary(1) == {"has_data": False, "collecting": True}


def test_roi_summary_values(fdb):
    fdb.add("MIN(date) a", {"a": date(2025, 1, 1), "b": date(2026, 6, 27)})
    fdb.add("date <= %s", {"c": 100})
    fdb.add("date > %s", {"c": 300})
    fdb.add("is_our_content", {"c": 40, "n": 3})
    fdb.add("target_keywords", {"v": 12.3456})
    out = g.roi_summary(1)
    assert out == {"has_data": True, "collecting": False, "baseline_clicks": 100, "latest_clicks": 300,
                   "our_content_clicks": 40, "our_content_pages": 3, "equivalent_ads_value": 12.35,
                   "window_days": 28}


def test_roi_summary_zero_equivalent_value(fdb):
    fdb.add("MIN(date) a", {"a": date(2025, 1, 1), "b": date(2026, 6, 27)})
    fdb.add("date <= %s", {"c": 0})
    fdb.add("date > %s", {"c": 0})
    fdb.add("is_our_content", {"c": 0, "n": 0})
    fdb.add("target_keywords", {"v": 0})
    assert g.roi_summary(1)["equivalent_ads_value"] == 0.0


def test_reconcile_counts_deleted_rows(fdb):
    calls = iter([Cur(rowcount=4), Cur(rowcount=None)])
    fdb.add("DELETE", lambda s, p: next(calls))
    assert g.reconcile(1) == {"pruned_queries": 4, "pruned_pages": 0}
    cutoff = (TODAY - timedelta(days=730)).isoformat()
    assert fdb.calls[0][1] == (1, cutoff)
