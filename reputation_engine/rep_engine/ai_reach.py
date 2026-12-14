"""Phase 5 (reach the AI engines): can the engines actually GET the content we publish?

A piece marked "published" helps nobody if it 404s, carries noindex, points its canonical elsewhere,
or sits behind a robots.txt / CDN rule that turns AI crawlers away. Before this module nothing
checked: on 2026-12-14 the only "published" asset for the pilot returned 404 while the system
counted it live, and Cloudflare's managed robots.txt blocked the AI *training* crawlers while its
firewall returned 403 to ClaudeBot.

The class of reasons a page can fail to reach an engine (each one is checked here):
  site level  1 robots.txt Disallow per AI / search crawler   2 CDN / firewall block by user-agent
              3 robots.txt Content-Signal (search / ai-input / ai-train)   4 llms.txt present
              5 sitemap reachable
  page level  6 HTTP status (dead / redirect chain)   7 meta robots / X-Robots-Tag noindex
              8 canonical pointing to another URL     9 indexed by Google (Search Console, if connected)

Crawlers are grouped by what they do for AI answers:
  search   -- builds the index an AI answer engine RETRIEVES from (OAI-SearchBot, Claude-SearchBot,
              PerplexityBot, Googlebot, Bingbot): blocking these keeps content out of AI answers NOW.
  user     -- fetches a page live when a user's question needs it (ChatGPT-User, Claude-User,
              Perplexity-User).
  training -- collects for future model training (GPTBot, ClaudeBot, Google-Extended, CCBot,
              Applebot-Extended): blocking these keeps NEW content out of what models "know".

Free (plain HTTP + the existing Search Console results). AI_REACH_CHECK_ENABLED=0 turns it off.
Run:  python -m rep_engine.ai_reach check --business-id 1
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import urllib.robotparser
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urljoin, urlparse

try:
    from .db import db
    from . import netguard as _ng
except ImportError:  # pragma: no cover
    from db import db  # type: ignore
    import netguard as _ng  # type: ignore

log = logging.getLogger("ai_reach")

ENABLED = os.getenv("AI_REACH_CHECK_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
MAX_URLS = int(os.getenv("AI_REACH_MAX_URLS", "50"))
_TIMEOUT = int(os.getenv("AI_REACH_TIMEOUT", "20"))

_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/131.0 Safari/537.36")
# name -> (kind, user-agent string the crawler sends)
BOTS: dict[str, tuple[str, str]] = {
    "OAI-SearchBot": ("search", "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; OAI-SearchBot/1.0; +https://openai.com/searchbot"),
    "Claude-SearchBot": ("search", "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Claude-SearchBot/1.0; +https://www.anthropic.com)"),
    "PerplexityBot": ("search", "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)"),
    "Googlebot": ("search", "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"),
    "Bingbot": ("search", "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"),
    "ChatGPT-User": ("user", "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; ChatGPT-User/1.0; +https://openai.com/bot"),
    "Claude-User": ("user", "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Claude-User/1.0; +https://www.anthropic.com)"),
    "Perplexity-User": ("user", "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Perplexity-User/1.0; +https://perplexity.ai/perplexity-user)"),
    "GPTBot": ("training", "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; GPTBot/1.2; +https://openai.com/gptbot)"),
    "ClaudeBot": ("training", "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; ClaudeBot/1.0; +claudebot@anthropic.com)"),
    "Google-Extended": ("training", ""),       # robots.txt token only: no separate fetcher to probe
    "CCBot": ("training", "CCBot/2.0 (https://commoncrawl.org/faq/)"),
    "Applebot-Extended": ("training", ""),     # robots.txt token only
}

# Crawlers the CDN verifies by the operator's IP ranges (reverse DNS): a request that merely CLAIMS to be
# them from our network is refused as a spoof (production 2026-12-14: Cloudflare 403'd "Googlebot" and
# "Bingbot" from Railway while the real ones crawl fine). A user-agent probe proves nothing for these, so
# they are judged by robots.txt only (Google's real fetch status comes from Search Console).
_IP_VERIFIED = {"Googlebot", "Bingbot"}

_META_NOINDEX = re.compile(r"<meta[^>]+name=[\"']?(?:robots|googlebot)[\"']?[^>]*content=[\"'][^\"']*noindex", re.I)
_CANONICAL = re.compile(r"<link[^>]+rel=[\"']?canonical[\"']?[^>]*href=[\"']([^\"']+)[\"']", re.I)
_CANONICAL_REV = re.compile(r"<link[^>]+href=[\"']([^\"']+)[\"'][^>]*rel=[\"']?canonical", re.I)
_SIGNAL = re.compile(r"(?im)^\s*content-signal\s*:\s*(.+)$")


# ---------------------------------------------------------------------------- fetching
def _get(url: str, ua: str = _BROWSER_UA, *, max_hops: int = 5, body: bool = True) -> dict:
    """GET with the SSRF guard applied to EVERY redirect hop. Never raises."""
    import requests
    hops, cur = 0, url
    try:
        while True:
            _ng.assert_url_allowed(cur)
            r = requests.get(cur, headers={"User-Agent": ua}, timeout=_TIMEOUT, allow_redirects=False,
                             stream=not body)
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location") and hops < max_hops:
                cur, hops = urljoin(cur, r.headers["Location"]), hops + 1
                continue
            text = r.text[:400_000] if body else ""
            return {"status": r.status_code, "final_url": cur, "redirects": hops,
                    "x_robots": r.headers.get("X-Robots-Tag") or "", "text": text}
    except Exception as e:  # noqa: BLE001 -- unreachable is a finding, not a crash
        return {"status": None, "final_url": cur, "redirects": hops, "x_robots": "", "text": "",
                "error": str(e)[:160]}


def _site_root(domain: str) -> Optional[str]:
    d = (domain or "").strip()
    if not d:
        return None
    if not d.startswith("http"):
        d = "https://" + d
    p = urlparse(d)
    return f"{p.scheme}://{p.netloc}" if p.netloc else None


# ---------------------------------------------------------------------------- site level
def parse_signals(robots_txt: str) -> dict:
    """Content-Signal lines (Cloudflare managed robots.txt): {'search': 'yes', 'ai-train': 'no', ...}."""
    out: dict = {}
    for m in _SIGNAL.finditer(robots_txt or ""):
        for part in m.group(1).split(","):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip().lower()] = v.strip().lower()
    return out


def robots_access(robots_txt: str, root: str, paths: list[str]) -> dict:
    """Per crawler: allowed to fetch '/' and each path, by robots.txt."""
    rp = urllib.robotparser.RobotFileParser()
    rp.parse((robots_txt or "").splitlines())
    out = {}
    for bot in BOTS:
        allowed_root = rp.can_fetch(bot, root + "/")
        blocked_paths = [p for p in paths if not rp.can_fetch(bot, urljoin(root, p))]
        out[bot] = {"allowed": allowed_root, "blocked_paths": blocked_paths}
    return out


def check_site(domain: str, page_paths: Optional[list[str]] = None) -> dict:
    root = _site_root(domain)
    if not root:
        return {"skipped": True, "reason": "business has no domain"}
    rob = _get(root + "/robots.txt")
    robots_txt = rob["text"] if rob.get("status") == 200 else ""
    access = robots_access(robots_txt, root, page_paths or [])
    signals = parse_signals(robots_txt)
    # CDN / firewall: fetch the homepage as each crawler and compare with a browser
    browser = _get(root + "/", body=False)
    waf = {}
    for bot, (_kind, ua) in BOTS.items():
        if not ua or bot in _IP_VERIFIED:
            continue
        r = _get(root + "/", ua, body=False)
        waf[bot] = r.get("status")
    llms = _get(root + "/llms.txt", body=False).get("status")
    sitemap = _get(root + "/sitemap.xml", body=False).get("status")   # as a browser: a fake Googlebot is refused
    bots = {}
    for bot, (kind, _ua) in BOTS.items():
        a = access[bot]
        fw = waf.get(bot)
        fw_blocked = bool(fw and browser.get("status") and fw >= 400 and (browser.get("status") or 0) < 400)
        bots[bot] = {"kind": kind, "robots_allowed": a["allowed"], "robots_blocked_paths": a["blocked_paths"],
                     "firewall_status": fw, "firewall_blocked": fw_blocked,
                     "reachable": a["allowed"] and not fw_blocked}
    # Production 2026-12-14: Cloudflare returned 403 to our checker's DATA-CENTER network even as a
    # browser, while real AI crawlers (verified IP ranges) get through. When the site blocks the
    # checker itself, every HTTP-based finding is about US, not the engines: mark it inconclusive.
    # robots.txt results stay valid when robots.txt itself was readable.
    checker_blocked = browser.get("status") in (401, 403, 429, 503) or browser.get("status") is None
    return {"root": root, "robots_status": rob.get("status"), "content_signals": signals,
            "checker_blocked": checker_blocked,
            "homepage_status": browser.get("status"), "llms_txt_status": llms, "sitemap_status": sitemap,
            "bots": bots}


# ---------------------------------------------------------------------------- page level
def check_page(url: str) -> dict:
    r = _get(url)
    html = r.get("text") or ""
    canon = None
    m = _CANONICAL.search(html) or _CANONICAL_REV.search(html)
    if m:
        canon = urljoin(r.get("final_url") or url, m.group(1).strip())

    def _norm(u: Optional[str]) -> str:
        return (u or "").split("#")[0].rstrip("/").lower()
    st = r.get("status")
    noindex = bool(_META_NOINDEX.search(html)) or "noindex" in (r.get("x_robots") or "").lower()
    out = {"url": url, "status": st, "final_url": r.get("final_url"), "redirects": r.get("redirects", 0),
           "noindex": noindex, "canonical": canon,
           "canonical_elsewhere": bool(canon and _norm(canon) != _norm(r.get("final_url") or url)),
           "error": r.get("error")}
    out["live"] = bool(st and 200 <= st < 300)
    out["indexable"] = out["live"] and not noindex and not out["canonical_elsewhere"]
    return out


# ---------------------------------------------------------------------------- run + store
def _ensure_table() -> None:
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS ai_reach_checks (id BIGSERIAL PRIMARY KEY, "
                     "business_id BIGINT REFERENCES businesses(id) ON DELETE CASCADE, "
                     "checked_at TIMESTAMPTZ DEFAULT now(), result JSONB)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_reach_biz ON ai_reach_checks (business_id, id DESC)")
        conn.commit()


def _published_urls(business_id: int) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT id, title, COALESCE(published_url, url) AS url, surface FROM assets "
            "WHERE business_id=%s AND COALESCE(published_url, url) IS NOT NULL "
            "AND COALESCE(published_status,'live')='live' ORDER BY id DESC LIMIT %s",
            (business_id, MAX_URLS)).fetchall()
    return [dict(r) for r in rows if (r.get("url") or "").startswith("http")]


def _google_index(business_id: int) -> dict:
    """url -> is_indexed from the latest Search Console inspection (no new API calls)."""
    try:
        try:
            from . import gsc_inspect as _gi
        except ImportError:  # pragma: no cover
            import gsc_inspect as _gi  # type: ignore
        lat = _gi.latest(business_id)
        return {p["url"].rstrip("/").lower(): p.get("is_indexed") for p in lat.get("pages") or []}
    except Exception:  # noqa: BLE001 -- index data is optional
        return {}


def summarize(site: dict, pages: list[dict]) -> dict:
    bots = (site or {}).get("bots") or {}
    blocked = {k: [b for b, v in bots.items() if v["kind"] == k and not v["reachable"]]
               for k in ("search", "user", "training")}
    problems = []
    inconclusive = bool((site or {}).get("checker_blocked"))
    if inconclusive:
        problems.append({"scope": "site", "severity": "info",
                         "problem": f"your CDN blocked our checker (HTTP {(site or {}).get('homepage_status')}) -- "
                                    "page, llms.txt and sitemap results are inconclusive",
                         "fix": "Nothing to fix for the AI engines (verified crawlers are let through); robots.txt "
                                "results above are still valid. To get page checks, allow our checker in the CDN."})
    for b in blocked["search"] + blocked["user"]:
        v = bots[b]
        how = "robots.txt" if not v["robots_allowed"] else f"the CDN/firewall (HTTP {v['firewall_status']})"
        problems.append({"scope": "site", "severity": "high", "problem": f"{b} is blocked by {how}",
                         "fix": f"Allow {b} in robots.txt and the CDN bot settings -- it feeds AI answers."})
    if blocked["training"]:
        problems.append({"scope": "site", "severity": "decision",
                         "problem": "AI training crawlers are blocked: " + ", ".join(blocked["training"]),
                         "fix": "Owner decision: allowing them lets NEW accurate content enter future AI "
                                "models' built-in knowledge; blocking keeps it out (AI search can still cite)."})
    if not inconclusive and site.get("llms_txt_status") not in (200,):
        problems.append({"scope": "site", "severity": "low", "problem": "no llms.txt",
                         "fix": "Publish the generated llms.txt at /llms.txt."})
    if not inconclusive and site.get("sitemap_status") not in (200,):
        problems.append({"scope": "site", "severity": "medium",
                         "problem": f"sitemap.xml not reachable (HTTP {site.get('sitemap_status')})",
                         "fix": "Make /sitemap.xml reachable to crawlers and submit it in Search Console."})
    for p in pages:
        if inconclusive and p.get("status") in (401, 403, 429, 503, None):
            p["live"], p["indexable"] = None, None    # unknown: we were blocked, the engines may not be
            continue
        if not p["live"]:
            problems.append({"scope": "page", "severity": "high", "url": p["url"],
                             "problem": f"published page is not live (HTTP {p['status'] or p.get('error')})",
                             "fix": "Republish the page or update the published URL."})
        elif p["noindex"]:
            problems.append({"scope": "page", "severity": "high", "url": p["url"],
                             "problem": "published page is set to noindex", "fix": "Remove noindex."})
        elif p["canonical_elsewhere"]:
            problems.append({"scope": "page", "severity": "medium", "url": p["url"],
                             "problem": f"canonical points to {p['canonical']}",
                             "fix": "Point the canonical at the page itself."})
        elif p.get("google_indexed") is False:
            problems.append({"scope": "page", "severity": "medium", "url": p["url"],
                             "problem": "live but not indexed by Google",
                             "fix": "Request indexing in Search Console; link to it internally."})
    return {"search_bots_blocked": blocked["search"], "user_bots_blocked": blocked["user"],
            "training_bots_blocked": blocked["training"],
            "inconclusive": inconclusive,
            "pages_total": len(pages), "pages_live": sum(1 for p in pages if p["live"]),
            "pages_indexable": sum(1 for p in pages if p["indexable"]),
            "pages_google_indexed": sum(1 for p in pages if p.get("google_indexed")),
            "problems": problems}


def check(business_id: int, *, persist: bool = True) -> dict:
    if not ENABLED:
        return {"skipped": True, "reason": "AI_REACH_CHECK_ENABLED=0"}
    with db() as conn:
        b = conn.execute("SELECT domain FROM businesses WHERE id=%s", (business_id,)).fetchone()
    urls = _published_urls(business_id)
    root = _site_root((b or {}).get("domain") or "")
    own_paths = [urlparse(u["url"]).path or "/" for u in urls
                 if root and urlparse(u["url"]).netloc == urlparse(root).netloc]
    site = check_site((b or {}).get("domain") or "", own_paths)
    idx = _google_index(business_id)
    pages = []
    for u in urls:
        p = check_page(u["url"])
        p.update({"asset_id": u["id"], "title": u.get("title"), "surface": u.get("surface"),
                  "google_indexed": idx.get(u["url"].rstrip("/").lower())})
        pages.append(p)
    result = {"checked_at": datetime.now(timezone.utc).isoformat(), "site": site, "pages": pages,
              "summary": summarize(site, pages)}
    if persist:
        try:
            _ensure_table()
            with db() as conn:
                conn.execute("INSERT INTO ai_reach_checks (business_id, result) VALUES (%s,%s)",
                             (business_id, json.dumps(result, default=str)))
                conn.commit()
        except Exception as e:  # noqa: BLE001
            log.warning("ai_reach: could not store the check (%s)", e)
    return result


def latest(business_id: int) -> dict:
    """The most recent stored check, or {} when none exists."""
    try:
        _ensure_table()
        with db() as conn:
            r = conn.execute("SELECT result FROM ai_reach_checks WHERE business_id=%s ORDER BY id DESC LIMIT 1",
                             (business_id,)).fetchone()
        res = (r or {}).get("result")
        return json.loads(res) if isinstance(res, str) else (res or {})
    except Exception:  # noqa: BLE001
        return {}


def dead_urls(business_id: int) -> set:
    """Published URLs the latest check found NOT live (used by content_impact: a dead page can't count)."""
    return {p["url"] for p in (latest(business_id).get("pages") or []) if p.get("live") is False}


def main() -> None:  # pragma: no cover
    ap = argparse.ArgumentParser(description="Can the AI engines reach the published content?")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check"); c.add_argument("--business-id", type=int, required=True)
    a = ap.parse_args()
    print(json.dumps(check(a.business_id)["summary"], indent=2, default=str))


if __name__ == "__main__":
    main()
