"""Behavior tests for rep_engine.ga_data with a fake DB and a fake GA4 provider (no network, no DB)."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from rep_engine import ga_data as ga

TODAY = date(2026, 6, 30)


class Cur:
    def __init__(self, rows=None):
        self.rows = rows or []

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeDB:
    """Routes a statement to a canned result by SQL substring (first match wins); records every call."""

    def __init__(self):
        self.routes = []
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
    """run_report returns queued responses; records kwargs."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def run_report(self, token, prop, **kw):
        self.calls.append((token, prop, kw))
        if self.responses:
            return self.responses.pop(0)
        return {"ok": True, "rows": []}


@pytest.fixture
def fdb(monkeypatch):
    d = FakeDB()
    monkeypatch.setattr(ga, "db", d)
    monkeypatch.setattr(ga, "_today", lambda: TODAY)
    return d


# ---------------------------------------------------------------- helpers
@pytest.mark.parametrize("v,expected", [("5", 5), ("5.9", 5), (None, 0), ("abc", 0), (7, 7), ("", 0)])
def test_i(v, expected):
    assert ga._i(v) == expected


@pytest.mark.parametrize("v,expected", [("1.5", 1.5), (2, 2.0), (None, None), ("x", None)])
def test_f(v, expected):
    assert ga._f(v) == expected


@pytest.mark.parametrize("s,expected", [
    ("20260105", "2026-01-05"),
    ("2026-01-05", "2026-01-05"),
    ("2026010", "2026010"),
    ("2026010x", "2026010x"),
    ("", None),
    (None, None),
])
def test_parse_ga_date(s, expected):
    assert ga._parse_ga_date(s) == expected


def test_real_today_is_a_date():
    assert isinstance(ga._today(), date)


def test_provider_imports_real_module():
    mod = ga._provider()
    assert hasattr(mod, "run_report")


# ---------------------------------------------------------------- _connection
def test_connection_none_without_row(fdb):
    assert ga._connection(1) is None


def test_connection_none_without_creds(fdb, monkeypatch):
    fdb.add("platform_connections", {"id": 5})
    monkeypatch.setattr(ga._vault, "credentials", lambda cid, bid: None)
    assert ga._connection(1) is None


def test_connection_none_without_property(fdb, monkeypatch):
    fdb.add("platform_connections", {"id": 5})
    monkeypatch.setattr(ga._vault, "credentials", lambda cid, bid: {"id": 5, "access_token": "t", "meta": {}})
    assert ga._connection(1) is None


def test_connection_property_from_meta_and_query_shape(fdb, monkeypatch):
    fdb.add("platform_connections", {"id": 5})
    seen = {}

    def creds(cid, bid):
        seen["args"] = (cid, bid)
        return {"id": 5, "access_token": "t", "meta": {"ga_property": "properties/1"}, "account_ref": "x"}

    monkeypatch.setattr(ga._vault, "credentials", creds)
    out = ga._connection(9)
    assert out["property"] == "properties/1"
    assert seen["args"] == (5, 9)
    sql, params = fdb.calls[0]
    assert "kind='google_analytics'" in sql and "status='active'" in sql
    assert params == (9,)


def test_connection_property_falls_back_to_account_ref(fdb, monkeypatch):
    fdb.add("platform_connections", {"id": 5})
    monkeypatch.setattr(ga._vault, "credentials",
                        lambda cid, bid: {"id": 5, "access_token": "t", "meta": None, "account_ref": "properties/2"})
    assert ga._connection(1)["property"] == "properties/2"


# ---------------------------------------------------------------- _our_paths
def test_our_paths_maps_path_to_asset(fdb):
    fdb.add("FROM assets", [
        {"id": 1, "published_url": "https://x.com/blog/post/"},
        {"id": 2, "published_url": "https://x.com"},
        {"id": 3, "published_url": "https://x.com/a?b=1"},
    ])
    assert ga._our_paths(4) == {"/blog/post": 1, "/": 2, "/a": 3}


def test_our_paths_empty(fdb):
    assert ga._our_paths(4) == {}


# ---------------------------------------------------------------- ingest
def test_ingest_skips_without_connection(fdb):
    out = ga.ingest(1)
    assert out == {"skipped": True, "reason": "no active Google Analytics connection/property"}


def _patch_conn(monkeypatch, prov):
    monkeypatch.setattr(ga, "_connection",
                        lambda bid: {"id": 11, "access_token": "tok", "property": "properties/9"})
    monkeypatch.setattr(ga, "_provider", lambda: prov)


def test_ingest_backfill_window_and_outputs(fdb, monkeypatch):
    prov = FakeProvider([
        {"ok": True, "rows": [{"dims": ["20260628"], "metrics": ["10", "8", "30", "2", "0.5", "61"]}]},
        {"ok": True, "rows": [{"dims": ["/blog/post/"], "metrics": ["5", "1"]}]},
        {"ok": True, "rows": [{"dims": ["Organic Search"], "metrics": ["9", "2"]}]},
    ])
    _patch_conn(monkeypatch, prov)
    fdb.add("MAX(date) m", {"m": None})
    fdb.add("FROM assets", [{"id": 7, "published_url": "https://x.com/blog/post"}])
    out = ga.ingest(3)
    assert out == {"property": "properties/9", "days_ingested": 1, "backfilled": True,
                   "top_pages": 1, "channels": 1}
    end = TODAY - timedelta(days=1)
    daily = prov.calls[0][2]
    assert daily["dimensions"] == ["date"]
    assert daily["start_date"] == (TODAY - timedelta(days=ga.BACKFILL_DAYS)).isoformat()
    assert daily["end_date"] == end.isoformat()
    assert "sessions" in daily["metrics"] and "engagementRate" in daily["metrics"]
    pages = prov.calls[1][2]
    assert pages["dimensions"] == ["pagePath"] and pages["limit"] == 250
    assert pages["start_date"] == (end - timedelta(days=ga.WINDOW_DAYS - 1)).isoformat()
    assert pages["end_date"] == end.isoformat()
    chan = prov.calls[2][2]
    assert chan["dimensions"] == ["sessionDefaultChannelGroup"] and chan["limit"] == 50
    assert prov.calls[0][0] == "tok" and prov.calls[0][1] == "properties/9"

    d_params = fdb.sqls("INSERT INTO ga_daily")[0][1]
    assert d_params == (3, 11, "properties/9", "2026-06-28", 10, 8, 30, 2.0, 0.5, 61.0)
    p_params = fdb.sqls("INSERT INTO ga_top_pages")[0][1]
    assert p_params[5] == "/blog/post/" and p_params[6] == 5 and p_params[8] is True and p_params[9] == 7
    c_params = fdb.sqls("INSERT INTO ga_channels")[0][1]
    assert c_params[5] == "Organic Search" and c_params[6] == 9 and c_params[7] == 2.0


def test_ingest_incremental_uses_lag(fdb, monkeypatch):
    prov = FakeProvider()
    _patch_conn(monkeypatch, prov)
    mx = date(2026, 6, 20)
    fdb.add("MAX(date) m", {"m": mx})
    out = ga.ingest(3)
    assert out["backfilled"] is False
    assert out["days_ingested"] == 0
    assert prov.calls[0][2]["start_date"] == (mx - timedelta(days=ga.LAG_DAYS)).isoformat()


# ---------------------------------------------------------------- _ingest_daily
def test_ingest_daily_not_ok_returns_zero(fdb):
    prov = FakeProvider([{"ok": False}])
    assert ga._ingest_daily(prov, "t", "p", 1, 2, "2026-01-01", "2026-01-02") == 0
    assert fdb.calls == []


def test_ingest_daily_short_metrics_use_defaults(fdb):
    prov = FakeProvider([{"ok": True, "rows": [{"dims": ["20260101"], "metrics": ["4"]}]}])
    n = ga._ingest_daily(prov, "t", "p", 1, 2, "s", "e")
    assert n == 1
    params = fdb.sqls("INSERT INTO ga_daily")[0][1]
    assert params == (1, 2, "p", "2026-01-01", 4, 0, 0, 0.0, None, None)


def test_ingest_daily_swallows_bad_row(fdb):
    prov = FakeProvider([{"ok": True, "rows": [
        {"metrics": ["1"]},  # no dims key -> KeyError, swallowed
        {"dims": [], "metrics": ["3", "2", "1", "0"]},  # no date -> d None, still inserted
    ]}])
    n = ga._ingest_daily(prov, "t", "p", 1, 2, "s", "e")
    assert n == 1
    assert fdb.sqls("INSERT INTO ga_daily")[0][1][3] is None


def test_ingest_daily_none_rows(fdb):
    prov = FakeProvider([{"ok": True, "rows": None}])
    assert ga._ingest_daily(prov, "t", "p", 1, 2, "s", "e") == 0


# ---------------------------------------------------------------- _ingest_pages
def test_ingest_pages_not_ok(fdb):
    assert ga._ingest_pages(FakeProvider([{"ok": False}]), "t", "p", 1, 2, "s", "e", {}) == 0


def test_ingest_pages_attribution_and_blank_page(fdb):
    prov = FakeProvider([{"ok": True, "rows": [
        {"dims": ["https://x.com/ours/"], "metrics": ["5", "1"]},
        {"dims": ["/other"], "metrics": ["3"]},
        {"dims": ["/"], "metrics": []},
        {"dims": [], "metrics": ["1", "0"]},
    ]}])
    n = ga._ingest_pages(prov, "t", "p", 1, 2, "s", "e", {"/ours": 42, "/": 5})
    assert n == 4
    ins = [c[1] for c in fdb.sqls("INSERT INTO ga_top_pages")]
    assert ins[0][8:] == (True, 42)
    assert ins[1][6] == 3 and ins[1][7] == 0.0 and ins[1][8:] == (False, None)
    assert ins[2][8:] == (True, 5) and ins[2][6] == 0
    assert ins[3][5] == "" and ins[3][8:] == (True, 5)  # blank page -> path "/" -> our "/" asset


def test_ingest_pages_swallows_bad_row(fdb):
    prov = FakeProvider([{"ok": True, "rows": [{"nodims": 1}, {"dims": ["/a"], "metrics": ["1", "1"]}]}])
    assert ga._ingest_pages(prov, "t", "p", 1, 2, "s", "e", {}) == 1


# ---------------------------------------------------------------- _ingest_channels
def test_ingest_channels_not_ok(fdb):
    assert ga._ingest_channels(FakeProvider([{"ok": False}]), "t", "p", 1, 2, "s", "e") == 0


def test_ingest_channels_blank_becomes_other_and_bad_row_swallowed(fdb):
    prov = FakeProvider([{"ok": True, "rows": [
        {"dims": [""], "metrics": ["2", "1"]},
        {"dims": ["Direct"], "metrics": []},
        {"bad": True},
    ]}])
    assert ga._ingest_channels(prov, "t", "p", 1, 2, "s", "e") == 2
    ins = [c[1] for c in fdb.sqls("INSERT INTO ga_channels")]
    assert ins[0][5] == "(other)" and ins[0][6] == 2 and ins[0][7] == 1.0
    assert ins[1][5] == "Direct" and ins[1][6] == 0 and ins[1][7] == 0.0


# ---------------------------------------------------------------- reads
def test_has_connection(fdb):
    assert ga._has_connection(1) is False
    fdb.add("SELECT 1 FROM platform_connections", {"x": 1})
    assert ga._has_connection(1) is True


def test_latest_no_data_reports_collecting(fdb):
    fdb.add("MAX(date) m", {"m": None})
    assert ga.latest(1) == {"has_data": False, "collecting": False}
    fdb.add("SELECT 1 FROM platform_connections", {"x": 1})
    # earlier route still first for MAX; rebuild to include the connection route
    d = FakeDB()
    d.add("MAX(date) m", {"m": None})
    d.add("SELECT 1 FROM platform_connections", {"x": 1})
    ga.db = d
    try:
        assert ga.latest(1) == {"has_data": False, "collecting": True}
    finally:
        pass


def test_latest_computes_deltas(fdb):
    mx = date(2026, 6, 28)
    fdb.add("MAX(date) m", {"m": mx})
    fdb.add("date <= %s", {"s": 80, "c": 4})  # prev window (contains both date > and date <=)
    fdb.add("date > %s", {"s": 100, "u": 70, "p": 250, "c": 6, "e": 0.42})
    out = ga.latest(1)
    assert out == {"has_data": True, "collecting": False, "as_of": "2026-06-28", "sessions": 100,
                   "users": 70, "pageviews": 250, "conversions": 6.0, "engagement_rate": 0.42,
                   "sessions_delta": 20, "conversions_delta": 2.0}
    cur_params = fdb.sqls("AVG(engagement_rate)")[0][1]
    assert cur_params == (1, mx - timedelta(days=ga.WINDOW_DAYS))
    prev_params = fdb.sqls("date <= %s")[0][1]
    assert prev_params == (1, mx - timedelta(days=2 * ga.WINDOW_DAYS), mx - timedelta(days=ga.WINDOW_DAYS))


def test_latest_engagement_none(fdb):
    fdb.add("MAX(date) m", {"m": date(2026, 6, 28)})
    fdb.add("date <= %s", {"s": 0, "c": 0})
    fdb.add("date > %s", {"s": 5, "u": 4, "p": 6, "c": 0, "e": None})
    out = ga.latest(1)
    assert out["engagement_rate"] is None and out["sessions_delta"] == 5


def test_trend_all_and_sliced(fdb):
    fdb.add("FROM ga_daily", [
        {"date": date(2026, 6, i), "sessions": i, "users": i, "pageviews": i, "conversions": None if i == 1 else i}
        for i in range(1, 5)
    ])
    out = ga.trend(1)
    assert [r["date"] for r in out] == ["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04"]
    assert out[0]["conversions"] == 0.0
    assert [r["sessions"] for r in ga.trend(1, days=2)] == [3, 4]


def test_top_pages_empty_without_window(fdb):
    fdb.add("MAX(period_end) m", {"m": None})
    assert ga.top_pages(1) == []


@pytest.mark.parametrize("ours_only", [False, True])
def test_top_pages_rows(fdb, ours_only):
    win = date(2026, 6, 29)
    fdb.add("MAX(period_end) m", {"m": win})
    fdb.add("FROM ga_top_pages", [{"page": "/a", "sessions": 9, "conversions": None,
                                   "is_our_content": True, "asset_id": 3}])
    out = ga.top_pages(1, limit=5, ours_only=ours_only)
    assert out == [{"page": "/a", "sessions": 9, "conversions": 0.0, "is_our_content": True, "asset_id": 3}]
    sql, params = fdb.calls[-1]
    assert ("AND is_our_content" in sql) is ours_only
    assert params == [1, win, 5]


def test_channels_empty_and_rows(fdb):
    fdb.add("MAX(period_end) m", {"m": None})
    assert ga.channels(1) == []
    d = FakeDB()
    d.add("MAX(period_end) m", {"m": date(2026, 6, 29)})
    d.add("FROM ga_channels", [{"channel": "Direct", "sessions": 3, "conversions": 1}])
    ga.db = d
    assert ga.channels(1) == [{"channel": "Direct", "sessions": 3, "conversions": 1.0}]
