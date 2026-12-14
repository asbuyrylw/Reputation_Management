"""Phase 5: can the AI engines reach the published content? (no real network: _get is faked)."""

from __future__ import annotations

import json

import pytest
from conftest import requires_db

from rep_engine import ai_reach as ar

ROBOTS = """# BEGIN Cloudflare Managed content
User-agent: *
Content-Signal: search=yes,ai-train=no,use=reference
Allow: /

User-agent: GPTBot
Disallow: /

User-agent: ClaudeBot
Disallow: /

User-agent: Google-Extended
Disallow: /
"""


def test_content_signals_parsed():
    assert ar.parse_signals(ROBOTS) == {"search": "yes", "ai-train": "no", "use": "reference"}


def test_robots_access_per_crawler():
    acc = ar.robots_access(ROBOTS, "https://x.com", ["/a/"])
    assert acc["GPTBot"]["allowed"] is False and acc["ClaudeBot"]["allowed"] is False
    assert acc["OAI-SearchBot"]["allowed"] is True and acc["PerplexityBot"]["allowed"] is True
    assert acc["Googlebot"]["blocked_paths"] == []


def _fake_get(table):
    def f(url, ua=ar._BROWSER_UA, **k):
        key = (url, "bot" if ua != ar._BROWSER_UA else "browser")
        for (u, who), v in table.items():
            if url == u and (who == "any" or who == key[1] or (who in ua)):
                return {"status": v[0], "final_url": url, "redirects": 0, "x_robots": v[1] if len(v) > 1 else "",
                        "text": v[2] if len(v) > 2 else ""}
        return {"status": 200, "final_url": url, "redirects": 0, "x_robots": "", "text": ""}
    return f


def test_site_check_finds_firewall_block_and_training_blocks(monkeypatch):
    monkeypatch.setattr(ar, "_get", _fake_get({
        ("https://x.com/robots.txt", "any"): (200, "", ROBOTS),
        ("https://x.com/", "ClaudeBot"): (403,),
        ("https://x.com/", "PerplexityBot"): (403,),
    }))
    s = ar.check_site("x.com")
    assert s["bots"]["ClaudeBot"]["firewall_blocked"] is True
    assert s["bots"]["PerplexityBot"]["reachable"] is False          # search bot blocked by the CDN
    assert s["bots"]["OAI-SearchBot"]["reachable"] is True
    summ = ar.summarize(s, [])
    assert summ["search_bots_blocked"] == ["PerplexityBot"]
    assert set(summ["training_bots_blocked"]) >= {"GPTBot", "ClaudeBot", "Google-Extended"}
    sev = {p["severity"] for p in summ["problems"]}
    assert "high" in sev and "decision" in sev


def test_page_checks_dead_noindex_canonical(monkeypatch):
    monkeypatch.setattr(ar, "_get", _fake_get({
        ("https://x.com/dead/", "any"): (404,),
        ("https://x.com/hidden/", "any"): (200, "", '<meta name="robots" content="noindex,follow">'),
        ("https://x.com/hdr/", "any"): (200, "noindex", ""),
        ("https://x.com/dup/", "any"): (200, "", '<link rel="canonical" href="https://x.com/other/">'),
        ("https://x.com/ok/", "any"): (200, "", '<link rel="canonical" href="https://x.com/ok/">'),
    }))
    dead, hidden, hdr, dup, ok = (ar.check_page(f"https://x.com/{p}/") for p in ("dead", "hidden", "hdr", "dup", "ok"))
    assert dead["live"] is False
    assert hidden["noindex"] and hdr["noindex"] and not hidden["indexable"]
    assert dup["canonical_elsewhere"] and not dup["indexable"]
    assert ok["indexable"] and not ok["canonical_elsewhere"]
    summ = ar.summarize({"bots": {}, "llms_txt_status": 200, "sitemap_status": 200}, [dead, hidden, dup, ok])
    assert summ["pages_live"] == 3 and summ["pages_indexable"] == 1
    assert sum(1 for p in summ["problems"] if p["scope"] == "page") == 3


def test_disabled_check_is_skipped(monkeypatch):
    monkeypatch.setattr(ar, "ENABLED", False)
    assert ar.check(1)["skipped"] is True


def test_ai_reach_job_and_audit_chain():
    from rep_engine.api import jobs, job_deps
    assert "ai_reach" in jobs.JOB_DISPATCH
    assert "ai_reach" in job_deps.TRIGGER_DOWNSTREAM["audit"]
    assert job_deps.SETUP_PIPELINE.index("ai_reach") < job_deps.SETUP_PIPELINE.index("gap_model")


def test_gap_model_reads_reach_and_has_the_dimension():
    from rep_engine import ai_state_audit as a
    assert "ai_crawler_access" in a._COVERAGE_DIMENSIONS
    assert "AI REACH" in a._gap_system("")


# ---------------------------------------------------------------- DB
def _biz(conn):
    r = conn.execute("INSERT INTO businesses (name, domain, goal, contested_terms, geo) "
                     "VALUES ('Acme','x.com','g','','Dayton OH') RETURNING id").fetchone()
    conn.commit()
    return r["id"]


@requires_db
def test_check_persists_and_feeds_plan_and_credit(fresh_schema, monkeypatch):
    conn = fresh_schema
    bid = _biz(conn)
    conn.execute("INSERT INTO assets (business_id, asset_type, title, surface, published_url, published_status) "
                 "VALUES (%s,'article','Dead piece','own_site','https://x.com/dead/','live')", (bid,))
    conn.commit()
    monkeypatch.setattr(ar, "_get", _fake_get({
        ("https://x.com/robots.txt", "any"): (200, "", ROBOTS),
        ("https://x.com/dead/", "any"): (404,),
    }))
    res = ar.check(bid)
    assert res["summary"]["pages_total"] == 1 and res["summary"]["pages_live"] == 0
    assert ar.latest(bid)["summary"]["pages_live"] == 0
    assert ar.dead_urls(bid) == {"https://x.com/dead/"}
    from rep_engine import strategy_generator as sg
    wos = sg.build_work_orders({}, {"id": bid, "name": "Acme", "geo": "Dayton OH", "contested_terms": ""})
    reach = [w for w in wos if (w.rationale or {}).get("gap_source") == "ai reach check"]
    assert reach and any("not live" in w.title for w in reach)
    assert not any("training" in w.title.lower() for w in reach)      # owner's decision, not a task
    from rep_engine import ai_state_audit as a
    assert a._latest_ai_reach(bid)["pages_total"] == 1
    assert json.dumps(a._latest_ai_reach(999999)) == "{}"


def test_checker_blocked_by_cdn_is_inconclusive_not_a_dead_page(monkeypatch):
    # production 2026-12-14: Cloudflare 403'd our data-center checker even as a browser
    monkeypatch.setattr(ar, "_get", _fake_get({
        ("https://x.com/robots.txt", "any"): (200, "", ROBOTS),
        ("https://x.com/", "any"): (403,),
        ("https://x.com/llms.txt", "any"): (403,),
        ("https://x.com/sitemap.xml", "any"): (403,),
        ("https://x.com/a/", "any"): (403,),
    }))
    site = ar.check_site("x.com")
    page = ar.check_page("https://x.com/a/")
    summ = ar.summarize(site, [page])
    assert site["checker_blocked"] and summ["inconclusive"]
    assert page["live"] is None
    assert not any(p["severity"] in ("high", "medium", "low") for p in summ["problems"])
    assert set(summ["training_bots_blocked"]) >= {"GPTBot", "ClaudeBot"}          # robots.txt still valid
    assert summ["search_bots_blocked"] == []                                      # no false firewall blocks


def test_ip_verified_crawlers_are_not_judged_by_a_spoofed_user_agent(monkeypatch):
    # production 2026-12-14: Cloudflare refuses a fake "Googlebot"/"Bingbot" from our network
    monkeypatch.setattr(ar, "_get", _fake_get({
        ("https://x.com/robots.txt", "any"): (200, "", ROBOTS),
        ("https://x.com/", "Googlebot"): (403,),
        ("https://x.com/", "bingbot"): (403,),
    }))
    s = ar.check_site("x.com")
    assert s["bots"]["Googlebot"]["firewall_status"] is None and s["bots"]["Googlebot"]["reachable"]
    assert s["bots"]["Bingbot"]["reachable"]
    assert ar.summarize(s, [])["search_bots_blocked"] == []
