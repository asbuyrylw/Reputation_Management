"""Unit coverage for rep_engine.pagespeed (no network, no database).

HTTP is faked at ``pagespeed._http.request_json``; the DB is faked at ``pagespeed.db``.
Module constants read from the environment at import (_MAX_URLS, _STRATEGY) are patched with
monkeypatch.setattr, never setenv.
"""
from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

import pytest

from rep_engine import pagespeed as ps


# ---------------------------------------------------------------------------
# fake DB (same pattern as test_cov_gsc_data.py)
# ---------------------------------------------------------------------------
class Cur:
    def __init__(self, rows=None, rowcount=0):
        self.rows = rows or []
        self.rowcount = rowcount

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeDB:
    def __init__(self, routes=None):
        self.routes = list(routes or [])
        self.calls = []
        self.commits = 0

    def add(self, sub, result):
        self.routes.append((sub, result))

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def commit(self):
        self.commits += 1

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


@pytest.fixture
def fdb(monkeypatch):
    d = FakeDB()
    monkeypatch.setattr(ps, "db", d)
    return d


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("PAGESPEED_ENABLED", raising=False)
    monkeypatch.delenv("PAGESPEED_API_KEY", raising=False)
    monkeypatch.setattr(ps, "_MAX_URLS", 20)
    monkeypatch.setattr(ps, "_STRATEGY", "mobile")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _payload(perf=0.91, seo=0.95, acc=0.8, bp=1.0, lcp=2100.4, cls=0.0512, tbt=150.6,
             field=True, category="FAST", field_cls_pct=8):
    d = {
        "lighthouseResult": {
            "categories": {
                "performance": {"score": perf},
                "seo": {"score": seo},
                "accessibility": {"score": acc},
                "best-practices": {"score": bp},
            },
            "audits": {
                "largest-contentful-paint": {"numericValue": lcp},
                "cumulative-layout-shift": {"numericValue": cls},
                "total-blocking-time": {"numericValue": tbt},
            },
        },
    }
    if field:
        d["loadingExperience"] = {
            "overall_category": category,
            "metrics": {
                "LARGEST_CONTENTFUL_PAINT_MS": {"percentile": 2300},
                "INTERACTION_TO_NEXT_PAINT": {"percentile": 180},
                "CUMULATIVE_LAYOUT_SHIFT_SCORE": {"percentile": field_cls_pct},
            },
        }
    return d


def _res(ok=True, status=200, data=None, text="", error=""):
    return SimpleNamespace(ok=ok, status=status, data=data, text=text, error=error, attempts=1)


class FakeHttp:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def __call__(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.result


def _patch_http(monkeypatch, result):
    h = FakeHttp(result)
    monkeypatch.setattr(ps._http, "request_json", h)
    return h


def _ok_result(url, strategy="mobile", **over):
    r = {"ok": True, "url": url, "strategy": strategy, "performance": 90, "seo": 95,
         "accessibility": 80, "best_practices": 100, "lcp_ms": 2000, "cls": 0.05, "tbt_ms": 100,
         "field_lcp_ms": 2200, "field_inp_ms": 150, "field_cls": 0.04, "cwv_pass": True,
         "field_available": True}
    r.update(over)
    return r


def _page_row(url, **over):
    row = {"url": url, "strategy": "mobile", "performance": 90, "seo": 95, "accessibility": 80,
           "best_practices": 100, "lcp_ms": 2000, "cls": 0.05, "tbt_ms": 100,
           "field_lcp_ms": 2200, "field_inp_ms": 150, "field_cls": 0.04, "cwv_pass": True,
           "is_our_content": True, "asset_id": None,
           "fetched_at": dt.datetime(2026, 1, 2, 3, 4, 5)}
    row.update(over)
    return row


# ---------------------------------------------------------------------------
# flags / small helpers
# ---------------------------------------------------------------------------
def test_enabled_default_on():
    assert ps.enabled() is True


@pytest.mark.parametrize("val", ["0", "false", "no", "off", "", " OFF ", "False", "NO"])
def test_enabled_off_values(monkeypatch, val):
    monkeypatch.setenv("PAGESPEED_ENABLED", val)
    assert ps.enabled() is False


@pytest.mark.parametrize("val", ["1", "true", "yes", "on", "anything"])
def test_enabled_on_values(monkeypatch, val):
    monkeypatch.setenv("PAGESPEED_ENABLED", val)
    assert ps.enabled() is True


def test_api_key_unset_and_stripped(monkeypatch):
    assert ps._api_key() == ""
    monkeypatch.setenv("PAGESPEED_API_KEY", "  abc123  ")
    assert ps._api_key() == "abc123"


def test_configured_requires_enabled_and_key(monkeypatch):
    assert ps.configured() is False  # no key
    monkeypatch.setenv("PAGESPEED_API_KEY", "k")
    assert ps.configured() is True
    monkeypatch.setenv("PAGESPEED_ENABLED", "0")
    assert ps.configured() is False  # key but disabled


@pytest.mark.parametrize("v,exp", [(1, 1.0), ("2.5", 2.5), (None, None), ("abc", None), ([], None)])
def test_num(v, exp):
    assert ps._num(v) == exp


@pytest.mark.parametrize("v,exp", [(0.91, 91), (1, 100), (0, 0), ("0.5", 50), (None, None), ("x", None)])
def test_pct(v, exp):
    assert ps._pct(v) == exp


def test_ensure_table_creates_and_commits(fdb):
    ps._ensure_table()
    assert fdb.sqls("CREATE TABLE IF NOT EXISTS pagespeed_scores")
    assert fdb.sqls("CREATE INDEX IF NOT EXISTS idx_pagespeed_biz_url")
    assert fdb.commits == 1


# ---------------------------------------------------------------------------
# analyze_url
# ---------------------------------------------------------------------------
def test_analyze_url_success_parses_everything(monkeypatch):
    h = _patch_http(monkeypatch, _res(data=_payload()))
    out = ps.analyze_url("https://a.example/page")
    assert out["ok"] is True
    assert out["url"] == "https://a.example/page"
    assert out["strategy"] == "mobile"
    assert out["performance"] == 91
    assert out["seo"] == 95
    assert out["accessibility"] == 80
    assert out["best_practices"] == 100
    assert out["lcp_ms"] == 2100
    assert out["cls"] == pytest.approx(0.0512)
    assert out["tbt_ms"] == 151
    assert out["field_lcp_ms"] == 2300
    assert out["field_inp_ms"] == 180
    assert out["field_cls"] == pytest.approx(0.08)
    assert out["cwv_pass"] is True
    assert out["field_available"] is True
    assert len(h.calls) == 1


def test_analyze_url_request_shape_without_key(monkeypatch):
    h = _patch_http(monkeypatch, _res(data=_payload()))
    ps.analyze_url("https://a.example/")
    method, url, kw = h.calls[0]
    assert method == "GET"
    assert url == ps._API
    assert url.startswith("https://www.googleapis.com/pagespeedonline/v5/")
    assert kw["timeout"] == 60
    assert kw["max_retries"] == 2
    assert kw["guard_redirects"] is True
    params = kw["params"]
    assert params["url"] == "https://a.example/"
    assert params["strategy"] == "mobile"
    assert params["category"] == ["performance", "seo", "accessibility", "best-practices"]
    assert "key" not in params


def test_analyze_url_sends_key_when_set(monkeypatch):
    monkeypatch.setenv("PAGESPEED_API_KEY", "  secret-key ")
    h = _patch_http(monkeypatch, _res(data=_payload()))
    ps.analyze_url("https://a.example/")
    assert h.calls[0][2]["params"]["key"] == "secret-key"


def test_analyze_url_strategy_override_is_lowercased(monkeypatch):
    h = _patch_http(monkeypatch, _res(data=_payload()))
    out = ps.analyze_url("https://a.example/", "DESKTOP")
    assert out["strategy"] == "desktop"
    assert h.calls[0][2]["params"]["strategy"] == "desktop"


def test_analyze_url_uses_module_default_strategy(monkeypatch):
    monkeypatch.setattr(ps, "_STRATEGY", "Desktop")
    h = _patch_http(monkeypatch, _res(data=_payload()))
    out = ps.analyze_url("https://a.example/")
    assert out["strategy"] == "desktop"
    assert h.calls[0][2]["params"]["strategy"] == "desktop"


def test_analyze_url_falls_back_to_mobile_when_default_blank(monkeypatch):
    monkeypatch.setattr(ps, "_STRATEGY", "")
    _patch_http(monkeypatch, _res(data=_payload()))
    assert ps.analyze_url("https://a.example/")["strategy"] == "mobile"


def test_analyze_url_http_failure_uses_error(monkeypatch):
    _patch_http(monkeypatch, _res(ok=False, status=500, data=None, error="boom", text="ignored"))
    out = ps.analyze_url("https://a.example/")
    assert out == {"ok": False, "url": "https://a.example/", "strategy": "mobile", "error": "boom"}


def test_analyze_url_http_failure_falls_back_to_text(monkeypatch):
    _patch_http(monkeypatch, _res(ok=False, status=429, error="", text="quota exceeded"))
    assert ps.analyze_url("https://a.example/")["error"] == "quota exceeded"


def test_analyze_url_http_failure_falls_back_to_status(monkeypatch):
    _patch_http(monkeypatch, _res(ok=False, status=503, error="", text=""))
    assert ps.analyze_url("https://a.example/")["error"] == "http 503"


def test_analyze_url_error_truncated_to_200(monkeypatch):
    _patch_http(monkeypatch, _res(ok=False, status=500, error="x" * 500))
    out = ps.analyze_url("https://a.example/")
    assert out["ok"] is False
    assert len(out["error"]) == 200


def test_analyze_url_non_dict_body_is_failure(monkeypatch):
    _patch_http(monkeypatch, _res(ok=True, status=200, data=["not", "a", "dict"], error="bad shape"))
    out = ps.analyze_url("https://a.example/")
    assert out["ok"] is False
    assert out["error"] == "bad shape"


def test_analyze_url_empty_dict_body_yields_all_none(monkeypatch):
    _patch_http(monkeypatch, _res(data={}))
    out = ps.analyze_url("https://a.example/")
    assert out["ok"] is True
    for k in ("performance", "seo", "accessibility", "best_practices", "lcp_ms", "cls", "tbt_ms",
              "field_lcp_ms", "field_inp_ms", "field_cls", "cwv_pass"):
        assert out[k] is None, k
    assert out["field_available"] is False


def test_analyze_url_null_sections_tolerated(monkeypatch):
    _patch_http(monkeypatch, _res(data={"lighthouseResult": None, "loadingExperience": None}))
    out = ps.analyze_url("https://a.example/")
    assert out["ok"] is True
    assert out["performance"] is None
    assert out["cwv_pass"] is None


def test_analyze_url_no_field_data(monkeypatch):
    _patch_http(monkeypatch, _res(data=_payload(field=False)))
    out = ps.analyze_url("https://a.example/")
    assert out["performance"] == 91
    assert out["field_available"] is False
    assert out["cwv_pass"] is None
    assert out["field_lcp_ms"] is None
    assert out["field_cls"] is None


@pytest.mark.parametrize("category,exp", [("FAST", True), ("SLOW", False), ("AVERAGE", False)])
def test_analyze_url_cwv_pass_from_overall_category(monkeypatch, category, exp):
    _patch_http(monkeypatch, _res(data=_payload(category=category)))
    assert ps.analyze_url("https://a.example/")["cwv_pass"] is exp


def test_analyze_url_missing_overall_category_gives_none(monkeypatch):
    d = _payload(category=None)
    _patch_http(monkeypatch, _res(data=d))
    out = ps.analyze_url("https://a.example/")
    assert out["cwv_pass"] is None
    assert out["field_available"] is True  # metrics still present


def test_analyze_url_field_cls_percentile_scaled(monkeypatch):
    _patch_http(monkeypatch, _res(data=_payload(field_cls_pct=12)))
    assert ps.analyze_url("https://a.example/")["field_cls"] == pytest.approx(0.12)


def test_analyze_url_field_cls_non_numeric_is_none(monkeypatch):
    _patch_http(monkeypatch, _res(data=_payload(field_cls_pct="n/a")))
    assert ps.analyze_url("https://a.example/")["field_cls"] is None


def test_analyze_url_non_numeric_lab_values_become_none(monkeypatch):
    _patch_http(monkeypatch, _res(data=_payload(perf="bad", lcp="bad", cls="bad", tbt=None)))
    out = ps.analyze_url("https://a.example/")
    assert out["performance"] is None
    assert out["lcp_ms"] is None
    assert out["cls"] is None
    assert out["tbt_ms"] is None


# ---------------------------------------------------------------------------
# _our_urls / _competitor_urls
# ---------------------------------------------------------------------------
def test_our_urls_maps_and_skips_blank(fdb):
    fdb.add("FROM assets WHERE business_id", [
        {"id": 1, "published_url": "  https://o.com/a  "},
        {"id": 2, "published_url": "   "},
        {"id": 3, "published_url": None},
        {"id": 4, "published_url": "https://o.com/b"},
    ])
    out = ps._our_urls(7, fdb)
    assert out == {"https://o.com/a": 1, "https://o.com/b": 4}
    assert fdb.calls[0][1] == (7,)


def test_competitor_urls_filters_empty_and_passes_limit(fdb):
    fdb.add("FROM citations", [{"url": "https://c.com/1"}, {"url": None}, {"url": ""},
                               {"url": "https://c.com/2"}])
    out = ps._competitor_urls(7, fdb, 5)
    assert out == ["https://c.com/1", "https://c.com/2"]
    assert fdb.calls[0][1] == (7, 5)
    assert "is_ours = FALSE" in fdb.calls[0][0]


def test_competitor_urls_swallows_errors(fdb):
    fdb.add("FROM citations", RuntimeError("relation does not exist"))
    assert ps._competitor_urls(7, fdb, 5) == []


# ---------------------------------------------------------------------------
# _owned_site_urls
# ---------------------------------------------------------------------------
def test_owned_site_urls_domain_normalised(fdb):
    fdb.add("FROM businesses WHERE id", {"domain": "Example.com/", "owned_domains": None})
    assert ps._owned_site_urls(1, fdb, 10) == ["https://Example.com"]


def test_owned_site_urls_keeps_existing_scheme(fdb):
    fdb.add("FROM businesses WHERE id", {"domain": "http://plain.example/", "owned_domains": None})
    assert ps._owned_site_urls(1, fdb, 10) == ["http://plain.example"]


def test_owned_site_urls_owned_domains_string_split(fdb):
    fdb.add("FROM businesses WHERE id",
            {"domain": "a.com", "owned_domains": "b.com, c.com  d.com"})
    assert ps._owned_site_urls(1, fdb, 10) == [
        "https://a.com", "https://b.com", "https://c.com", "https://d.com"]


def test_owned_site_urls_owned_domains_list(fdb):
    fdb.add("FROM businesses WHERE id", {"domain": "a.com", "owned_domains": ["b.com", "https://c.com/"]})
    assert ps._owned_site_urls(1, fdb, 10) == ["https://a.com", "https://b.com", "https://c.com"]


def test_owned_site_urls_owned_domains_other_type_ignored(fdb):
    fdb.add("FROM businesses WHERE id", {"domain": "a.com", "owned_domains": 5})
    assert ps._owned_site_urls(1, fdb, 10) == ["https://a.com"]


def test_owned_site_urls_no_domain_but_extra(fdb):
    fdb.add("FROM businesses WHERE id", {"domain": None, "owned_domains": ["b.com"]})
    assert ps._owned_site_urls(1, fdb, 10) == ["https://b.com"]


def test_owned_site_urls_no_business_row(fdb):
    assert ps._owned_site_urls(1, fdb, 10) == []


def test_owned_site_urls_crawl_pages_dict_summary(fdb):
    fdb.add("FROM businesses WHERE id", {"domain": "a.com", "owned_domains": None})
    fdb.add("FROM site_audits", {"summary": {"pages": [
        {"url": "https://a.com/services/"},
        {"url": "https://a.com/feed/"},
        {"url": "https://a.com/wp-json/wp/v2/posts"},
        {"url": "https://a.com/logo.PNG"},
        {"url": "https://a.com/doc.pdf?x=1"},
        {"url": "https://a.com/wp-content/uploads/x"},
        {"url": ""},
        {"url": None},
        {"url": "https://a.com/about"},
    ]}})
    out = ps._owned_site_urls(1, fdb, 10)
    assert out == ["https://a.com", "https://a.com/services", "https://a.com/about"]


def test_owned_site_urls_crawl_pages_json_string_summary(fdb):
    fdb.add("FROM site_audits",
            {"summary": json.dumps({"pages": [{"url": "https://a.com/x/"}]})})
    assert ps._owned_site_urls(1, fdb, 10) == ["https://a.com/x"]


def test_owned_site_urls_summary_without_pages(fdb):
    fdb.add("FROM site_audits", {"summary": {"other": 1}})
    assert ps._owned_site_urls(1, fdb, 10) == []


def test_owned_site_urls_empty_summary_skipped(fdb):
    fdb.add("FROM site_audits", {"summary": None})
    assert ps._owned_site_urls(1, fdb, 10) == []


def test_owned_site_urls_bad_summary_json_swallowed(fdb):
    fdb.add("FROM businesses WHERE id", {"domain": "a.com", "owned_domains": None})
    fdb.add("FROM site_audits", {"summary": "{not json"})
    assert ps._owned_site_urls(1, fdb, 10) == ["https://a.com"]


def test_owned_site_urls_site_audits_error_swallowed(fdb):
    fdb.add("FROM businesses WHERE id", {"domain": "a.com", "owned_domains": None})
    fdb.add("FROM site_audits", RuntimeError("no table"))
    assert ps._owned_site_urls(1, fdb, 10) == ["https://a.com"]


def test_owned_site_urls_dedupes_in_order_and_limits(fdb):
    fdb.add("FROM businesses WHERE id", {"domain": "a.com", "owned_domains": ["a.com", "b.com"]})
    fdb.add("FROM site_audits", {"summary": {"pages": [
        {"url": "https://a.com/"}, {"url": "https://a.com/p1"}, {"url": "https://a.com/p2"}]}})
    out = ps._owned_site_urls(1, fdb, 10)
    assert out == ["https://a.com", "https://b.com", "https://a.com/p1", "https://a.com/p2"]
    assert ps._owned_site_urls(1, fdb, 2) == ["https://a.com", "https://b.com"]


@pytest.mark.parametrize("url,blocked", [
    ("https://a.com/feed", True), ("https://a.com/feed/", True), ("https://a.com/xmlrpc.php", True),
    ("https://a.com/wp-admin/x", True), ("https://a.com/wp-includes/y", True),
    ("https://a.com/sitemap.xml", True), ("https://a.com/a.JPEG", True),
    ("https://a.com/font.woff2", True), ("https://a.com/s.js?v=3", True),
    ("https://a.com/about", False), ("https://a.com/feeds-guide", False),
    ("https://a.com/jsx-tips", False),
])
def test_artifact_regex(url, blocked):
    assert bool(ps._ARTIFACT_RE.search(url)) is blocked


# ---------------------------------------------------------------------------
# ingest
# ---------------------------------------------------------------------------
def test_ingest_disabled(monkeypatch, fdb):
    monkeypatch.setenv("PAGESPEED_ENABLED", "off")
    out = ps.ingest(1)
    assert out == {"skipped": True, "reason": "PAGESPEED_ENABLED is off"}
    assert fdb.calls == []  # not even the table creation


def test_ingest_no_urls_to_grade(fdb, monkeypatch):
    called = []
    monkeypatch.setattr(ps, "analyze_url", lambda *a, **k: called.append(a) or {})
    out = ps.ingest(1)
    assert out["skipped"] is True
    assert "no URLs to grade" in out["reason"]
    assert called == []


def test_ingest_explicit_urls_not_marked_owned(fdb, monkeypatch):
    calls = []

    def fake_analyze(u, strat):
        calls.append((u, strat))
        return _ok_result(u, strat)

    monkeypatch.setattr(ps, "analyze_url", fake_analyze)
    out = ps.ingest(9, urls=["https://comp.com/a", "https://comp.com/b"], strategy="desktop")
    assert out == {"graded": 2, "failed": [], "total": 2, "strategy": "desktop"}
    assert calls == [("https://comp.com/a", "desktop"), ("https://comp.com/b", "desktop")]
    ins = fdb.sqls("INSERT INTO pagespeed_scores")
    assert len(ins) == 2
    p = ins[0][1]
    assert len(p) == 16
    assert p[0] == 9 and p[1] == "https://comp.com/a" and p[2] == "desktop"
    assert p[14] is False and p[15] is None
    # explicit URLs skip the owned-site / competitor top-up queries
    assert not fdb.sqls("FROM businesses")
    assert not fdb.sqls("FROM citations")
    assert fdb.commits >= 3  # table + two inserts


def test_ingest_explicit_url_matching_published_asset_is_owned(fdb, monkeypatch):
    fdb.add("FROM assets WHERE business_id", [{"id": 42, "published_url": "https://o.com/p"}])
    monkeypatch.setattr(ps, "analyze_url", lambda u, s: _ok_result(u, s))
    out = ps.ingest(1, urls=["https://o.com/p"])
    assert out["graded"] == 1
    p = fdb.sqls("INSERT INTO pagespeed_scores")[0][1]
    assert p[14] is True and p[15] == 42


def test_ingest_default_path_owned_then_competitors_under_cap(fdb, monkeypatch):
    monkeypatch.setattr(ps, "_MAX_URLS", 5)
    fdb.add("FROM assets WHERE business_id", [{"id": 5, "published_url": "https://o.com/p"}])
    fdb.add("FROM businesses WHERE id", {"domain": "o.com", "owned_domains": ["b.com"]})
    fdb.add("FROM citations", [{"url": "https://c1.com"}, {"url": "https://o.com/p"},
                               {"url": "https://c2.com"}, {"url": "https://c3.com"}])
    seen = []

    def fake_analyze(u, strat):
        seen.append(u)
        return _ok_result(u, strat)

    monkeypatch.setattr(ps, "analyze_url", fake_analyze)
    out = ps.ingest(3)
    assert seen == ["https://o.com/p", "https://o.com", "https://b.com", "https://c1.com", "https://c2.com"]
    assert out == {"graded": 5, "failed": [], "total": 5, "strategy": "mobile"}
    # competitor query asked only for the remaining room (5 - 3 = 2)
    assert fdb.sqls("FROM citations")[0][1] == (3, 2)
    inserts = {c[1][1]: c[1] for c in fdb.sqls("INSERT INTO pagespeed_scores")}
    assert inserts["https://o.com/p"][14] is True and inserts["https://o.com/p"][15] == 5
    assert inserts["https://o.com"][14] is True and inserts["https://o.com"][15] is None
    assert inserts["https://b.com"][14] is True
    assert inserts["https://c1.com"][14] is False and inserts["https://c1.com"][15] is None
    assert inserts["https://c2.com"][14] is False


def test_ingest_cap_reached_by_published_assets_skips_extra_queries(fdb, monkeypatch):
    monkeypatch.setattr(ps, "_MAX_URLS", 2)
    fdb.add("FROM assets WHERE business_id", [
        {"id": 1, "published_url": "https://o.com/1"},
        {"id": 2, "published_url": "https://o.com/2"},
        {"id": 3, "published_url": "https://o.com/3"},
    ])
    monkeypatch.setattr(ps, "analyze_url", lambda u, s: _ok_result(u, s))
    out = ps.ingest(1)
    assert out["total"] == 2  # truncated to _MAX_URLS
    assert out["graded"] == 2
    assert not fdb.sqls("FROM businesses")
    assert not fdb.sqls("FROM citations")


def test_ingest_failed_analysis_is_reported_and_not_stored(fdb, monkeypatch):
    def fake_analyze(u, strat):
        if u.endswith("/bad"):
            return {"ok": False, "url": u, "strategy": strat, "error": "http 500"}
        return _ok_result(u, strat)

    monkeypatch.setattr(ps, "analyze_url", fake_analyze)
    out = ps.ingest(1, urls=["https://x.com/good", "https://x.com/bad"])
    assert out["graded"] == 1
    assert out["total"] == 2
    assert out["failed"] == [{"url": "https://x.com/bad", "error": "http 500"}]
    assert len(fdb.sqls("INSERT INTO pagespeed_scores")) == 1


def test_ingest_all_failed(fdb, monkeypatch):
    monkeypatch.setattr(ps, "analyze_url",
                        lambda u, s: {"ok": False, "url": u, "strategy": s, "error": "nope"})
    out = ps.ingest(1, urls=["https://x.com/a"])
    assert out["graded"] == 0 and len(out["failed"]) == 1
    assert not fdb.sqls("INSERT INTO pagespeed_scores")


def test_ingest_explicit_urls_truncated_to_cap(fdb, monkeypatch):
    monkeypatch.setattr(ps, "_MAX_URLS", 2)
    monkeypatch.setattr(ps, "analyze_url", lambda u, s: _ok_result(u, s))
    out = ps.ingest(1, urls=["https://x.com/1", "https://x.com/2", "https://x.com/3"])
    assert out["total"] == 2


def test_ingest_default_strategy_lowercased(fdb, monkeypatch):
    monkeypatch.setattr(ps, "_STRATEGY", "DESKTOP")
    monkeypatch.setattr(ps, "analyze_url", lambda u, s: _ok_result(u, s))
    out = ps.ingest(1, urls=["https://x.com/1"])
    assert out["strategy"] == "desktop"


def test_ingest_stores_scores_in_expected_columns(fdb, monkeypatch):
    monkeypatch.setattr(ps, "analyze_url", lambda u, s: _ok_result(
        u, s, performance=11, seo=22, accessibility=33, best_practices=44, lcp_ms=5555,
        cls=0.3, tbt_ms=666, field_lcp_ms=7, field_inp_ms=8, field_cls=0.09, cwv_pass=False))
    ps.ingest(4, urls=["https://x.com/1"])
    p = fdb.sqls("INSERT INTO pagespeed_scores")[0][1]
    assert p == (4, "https://x.com/1", "mobile", 11, 22, 33, 44, 5555, 0.3, 666, 7, 8, 0.09,
                 False, False, None)


# ---------------------------------------------------------------------------
# latest
# ---------------------------------------------------------------------------
def test_latest_disabled(monkeypatch, fdb):
    monkeypatch.setenv("PAGESPEED_ENABLED", "0")
    assert ps.latest(1) == {"has_data": False, "enabled": False}
    assert fdb.calls == []


def test_latest_no_rows(fdb):
    assert ps.latest(1) == {"has_data": False, "enabled": True}


def test_latest_query_params(fdb):
    ps.latest(7, limit=3)
    q = fdb.sqls("FROM pagespeed_scores")[0]
    assert q[1] == (7, 3)
    assert "DISTINCT ON (url, strategy)" in q[0]


def test_latest_rollup(fdb):
    fdb.add("FROM pagespeed_scores", [
        _page_row("https://o.com/a", performance=90, seo=100, cwv_pass=True),
        _page_row("https://o.com/b", performance=40, seo=80, cwv_pass=False, asset_id=9),
        _page_row("https://o.com/c", performance=None, seo=None, cwv_pass=None, fetched_at=None),
        _page_row("https://c.com/x", performance=10, seo=10, cwv_pass=False, is_our_content=False),
    ])
    out = ps.latest(1)
    assert out["has_data"] is True and out["enabled"] is True
    assert len(out["pages"]) == 4
    assert out["owned_count"] == 3
    assert out["avg_performance"] == 65          # mean(90, 40)
    assert out["avg_seo"] == 90                  # mean(100, 80)
    assert out["cwv_failing"] == ["https://o.com/b"]
    # a None performance counts as 100 (unknown) so only /b is slow; competitor page excluded
    assert out["slow_pages"] == ["https://o.com/b"]
    first = out["pages"][0]
    assert first["fetched_at"] == "2026-01-02T03:04:05"
    assert out["pages"][1]["asset_id"] == 9
    assert out["pages"][2]["fetched_at"] is None


def test_latest_only_competitor_pages(fdb):
    fdb.add("FROM pagespeed_scores", [_page_row("https://c.com/x", is_our_content=False)])
    out = ps.latest(1)
    assert out["owned_count"] == 0
    assert out["avg_performance"] is None
    assert out["avg_seo"] is None
    assert out["cwv_failing"] == []
    assert out["slow_pages"] == []


# ---------------------------------------------------------------------------
# technical_gaps
# ---------------------------------------------------------------------------
def test_technical_gaps_disabled(monkeypatch, fdb):
    monkeypatch.setenv("PAGESPEED_ENABLED", "0")
    assert ps.technical_gaps(1) == []


def test_technical_gaps_no_data(fdb):
    assert ps.technical_gaps(1) == []


def test_technical_gaps_all_reasons(fdb):
    fdb.add("FROM pagespeed_scores", [
        _page_row("https://o.com/bad", performance=30, seo=70, cwv_pass=False, lcp_ms=4200, asset_id=5),
    ])
    gaps = ps.technical_gaps(1)
    assert len(gaps) == 1
    g = gaps[0]
    assert g["url"] == "https://o.com/bad"
    assert g["asset_id"] == 5
    assert g["strategy"] == "mobile"
    assert g["performance"] == 30 and g["seo"] == 70
    assert g["issues"] == [
        "performance 30/100 (slow)",
        "fails Core Web Vitals (field data)",
        "Lighthouse SEO 70/100",
        "LCP 4.2s (>2.5s)",
    ]


def test_technical_gaps_healthy_page_not_listed(fdb):
    fdb.add("FROM pagespeed_scores", [_page_row("https://o.com/ok", lcp_ms=2500)])
    assert ps.technical_gaps(1) == []  # lcp exactly 2500 is not > 2500


def test_technical_gaps_ignores_competitor_pages(fdb):
    fdb.add("FROM pagespeed_scores", [
        _page_row("https://c.com/slow", performance=5, is_our_content=False)])
    assert ps.technical_gaps(1) == []


def test_technical_gaps_boundaries(fdb):
    fdb.add("FROM pagespeed_scores", [
        _page_row("https://o.com/p49", performance=49),
        _page_row("https://o.com/p50", performance=50),
        _page_row("https://o.com/s89", seo=89),
        _page_row("https://o.com/s90", seo=90),
    ])
    urls = [g["url"] for g in ps.technical_gaps(1)]
    assert urls == ["https://o.com/p49", "https://o.com/s89"]


def test_technical_gaps_none_scores_are_not_flagged(fdb):
    fdb.add("FROM pagespeed_scores", [
        _page_row("https://o.com/none", performance=None, seo=None, lcp_ms=None, cwv_pass=None)])
    assert ps.technical_gaps(1) == []


# regression: `(x or 100)` used to treat a Lighthouse score of 0 as missing (fixed in pagespeed.py)
def test_zero_performance_score_is_flagged_slow(fdb):
    fdb.add("FROM pagespeed_scores", [_page_row("https://o.com/zero", performance=0)])
    out = ps.latest(1)
    assert "https://o.com/zero" in out["slow_pages"]
    assert [g["url"] for g in ps.technical_gaps(1)] == ["https://o.com/zero"]
