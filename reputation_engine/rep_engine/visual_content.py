"""
Reputation Crowding-Out Engine -- visual content generation (LATER: CI-4)
=========================================================================
Generates compliance-safe visuals to accompany owned content: AI images, locally-rendered
quote-cards, and (LLM-scripted) short-video briefs. Everything is HUMAN-GATED -- a visual is
'generated' until a reviewer approves it; nothing auto-publishes.

DORMANT BY DEFAULT. The image/video PROVIDER + MODEL are chosen via env so the operator only has
to drop in an API key (the design promise: "all I need to do is add the API Key"):

    IMAGE_PROVIDER=openai            # openai | stability | replicate
    IMAGE_MODEL=gpt-image-1
    IMAGE_API_KEY=                   # falls back to OPENAI_API_KEY when provider=openai
    VIDEO_PROVIDER=                  # (scaffold) runway | pika | replicate -- video brief only until set
    VIDEO_MODEL=
    VIDEO_API_KEY=

Quote-cards render locally (Pillow) and need NO key. Compliance guard: for a regulated firm
(regulatory_profile.firm_type financial), AI imagery must NOT depict real/identifiable people
(likeness/endorsement risk) -- enforced in the prompt policy + flagged on the row.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import time
from typing import Optional

try:
    from .db import db
    from . import http as _http
except ImportError:  # pragma: no cover
    from db import db  # type: ignore
    import http as _http  # type: ignore

from psycopg.types.json import Json

log = logging.getLogger("visual_content")

_OUTPUT_DIR = os.getenv("REP_OUTPUT_DIR", "output")
_FINANCIAL_FIRMS = {"ria", "broker_dealer", "insurance"}

# Provider API endpoints (host-pinned; all I/O via http.request_json).
_OPENAI_IMAGE_URL = "https://api.openai.com/v1/images/generations"
_STABILITY_URL = "https://api.stability.ai/v2beta/stable-image/generate/core"
_GEMINI_BASE = os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def _image_provider() -> str:
    return (os.getenv("IMAGE_PROVIDER") or "openai").strip().lower()


def _image_model() -> str:
    m = (os.getenv("IMAGE_MODEL") or "").strip()
    if m:
        return m
    # Defaults follow each provider's current (non-retired) model. Google shut down every Imagen model
    # on the Gemini API (imagen-4.0-* 2026-08-17, 404 on ListModels) and names gemini-nano-banana-3 as
    # the replacement (generateContent path below; live-verified 2026-12-13). OpenAI retired
    # gpt-image-1 on 2026-10-23; its listed replacement is gpt-image-2.5-flare. Override via IMAGE_MODEL.
    return "gemini-nano-banana-3" if _image_provider() == "gemini" else "gpt-image-2.5-flare"


def _image_key() -> str:
    prov = _image_provider()
    explicit = os.getenv("IMAGE_API_KEY", "").strip()
    if explicit:
        return explicit
    if prov == "openai":
        return os.getenv("OPENAI_API_KEY", "").strip()
    if prov == "stability":
        return os.getenv("STABILITY_API_KEY", "").strip()
    if prov == "replicate":
        return os.getenv("REPLICATE_API_TOKEN", "").strip()
    if prov == "gemini":
        return os.getenv("GEMINI_API_KEY", "").strip()
    return ""


def image_configured() -> bool:
    return bool(_image_key())


def _video_provider() -> str:
    return (os.getenv("VIDEO_PROVIDER") or "").strip().lower()


def _video_model() -> str:
    # Veo is shut down on the Gemini API (3.1 previews 2026-10-22, 3.0/2.0 2026-06-30); Google's named
    # replacement is gemini-omni-1.2-flash via the Interactions API (live-verified 2026-12-13).
    return (os.getenv("VIDEO_MODEL") or "gemini-omni-1.2-flash").strip()


def _video_key() -> str:
    explicit = os.getenv("VIDEO_API_KEY", "").strip()
    if explicit:
        return explicit
    if _video_provider() in ("veo", "gemini"):
        return os.getenv("GEMINI_API_KEY", "").strip()
    return ""


def video_configured() -> bool:
    return bool(_video_provider() and _video_key())


# ---------------------------------------------------------------------------
# Gap-grounded prompt suggestion (deterministic, no LLM call -- this is a UI prefill, not a draft)
# ---------------------------------------------------------------------------
def suggested_prompt(business_id: int, wo: dict) -> str:
    """Build a suggested image/video prompt FROM the work order's gap lineage, so 'Add a visual'
    starts from what this task is actually supposed to convey instead of a blank text box. Still
    human-reviewed/editable before it's sent -- this only prefills the prompt() dialog."""
    topic = (wo.get("title") or "").strip()
    why = wo.get("why_helps_ai_rep") or wo.get("why_helps_seo") or ""
    source_query = (wo.get("gap_specifics") or {}).get("source_query") or ""
    gap_source = wo.get("gap_source") or ""
    with db() as conn:
        biz = conn.execute("SELECT name, geo, industry FROM businesses WHERE id=%s", (business_id,)).fetchone()
    biz = dict(biz) if biz else {}
    parts = []
    if topic:
        parts.append(topic)
    if biz.get("name"):
        loc = f" in {biz['geo']}" if biz.get("geo") else ""
        parts.append(f"for {biz['name']}{loc}" + (f", a {biz['industry']} business" if biz.get("industry") else ""))
    if why:
        parts.append(f"Convey: {why}")
    elif source_query:
        parts.append(f"Relates to: \"{source_query}\"")
    if gap_source:
        parts.append(f"(closes a gap found via {gap_source})")
    return ". ".join(p.rstrip(".") for p in parts if p) + "."


# ---------------------------------------------------------------------------
# Compliance policy
# ---------------------------------------------------------------------------
def _reg_firm_type(business_id: int) -> str:
    try:
        with db() as conn:
            r = conn.execute("SELECT regulatory_profile FROM businesses WHERE id=%s", (business_id,)).fetchone()
        rp = (r or {}).get("regulatory_profile") or {}
        return (rp.get("firm_type") or "").lower() if isinstance(rp, dict) else ""
    except Exception:  # noqa: BLE001
        return ""


def _brand_grounding(business_id: int, max_tokens: int = 500) -> str:
    """Compact brand-rules + source-facts block for image/video prompts, so Gemini/Imagen/Veo obey
    the same 'always Team Unstoppable, never Primerica' rules and stay on the client's real facts as
    the text + NotebookLM generators do. Dormant-safe: empty string when nothing is configured."""
    try:
        from . import source_material as _sm
    except ImportError:  # pragma: no cover
        import source_material as _sm  # type: ignore
    try:
        return _sm.visual_grounding(business_id, max_tokens=max_tokens)
    except Exception:  # noqa: BLE001
        return ""


def _image_policy(business_id: int) -> tuple[str, Optional[str]]:
    """Return (prompt-policy-suffix, compliance_note). Regulated firms forbid real-people likenesses."""
    if _reg_firm_type(business_id) in _FINANCIAL_FIRMS:
        return (" Do NOT depict real, identifiable, or named individuals or their faces; use abstract, "
                "brand, iconographic, or generic conceptual imagery only. No text claiming guarantees "
                "or performance. No logos of other companies.",
                "Regulated firm: no real-person likenesses (likeness/endorsement compliance).")
    return (" Use original, non-infringing imagery; no real-person likenesses without consent; no "
            "third-party logos.", None)


# ---------------------------------------------------------------------------
# Image generation
# ---------------------------------------------------------------------------
def _save_png(business_id: int, raw: bytes, ext: str = "png") -> str:
    d = os.path.join(_OUTPUT_DIR, "visuals", str(business_id))
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{secrets.token_hex(8)}.{ext}")
    with open(path, "wb") as f:
        f.write(raw)
    return path


_MIME_BY_EXT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
                "mp4": "video/mp4", "webm": "video/webm",
                "mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4", "ogg": "audio/ogg"}


def _store_bytes(business_id: int, raw: bytes, filename: str,
                 mime: str) -> tuple[Optional[str], Optional[str], Optional[str], Optional[bytes]]:
    """Persist generated media durably. Returns (storage_key, public_url, file_path, file_bytes).

    Prefer central object storage (G.3) when configured -- durable across redeploys AND keeps the
    bytes OUT of the Postgres BYTEA column (no DB bloat). When storage isn't configured, keep the
    legacy local-file + DB-blob path (dormant-safe). On a storage error, fall back to the DB blob so
    generation still succeeds durably -- logged loudly, never a silent drop."""
    try:
        from . import storage as _storage
    except ImportError:  # pragma: no cover
        import storage as _storage  # type: ignore
    if _storage.configured():
        try:
            obj = _storage.require_storage().upload_bytes(business_id, raw, filename, mime)
            return obj.key, obj.public_url, None, None
        except Exception as e:  # noqa: BLE001
            log.error("storage upload failed for business %s (%s) -- falling back to DB blob: %s",
                      business_id, filename, e)
    ext = filename.rsplit(".", 1)[-1] if "." in filename else "png"
    path = _save_png(business_id, raw, ext=ext)
    return None, None, path, raw


def _persist(business_id: int, *, kind: str, provider: Optional[str], model: Optional[str],
             prompt: str, file_path: Optional[str], url: Optional[str], compliance_note: Optional[str],
             work_order_id=None, draft_id=None, width=None, height=None, meta=None,
             file_bytes: Optional[bytes] = None, mime: Optional[str] = None,
             storage_key: Optional[str] = None, public_url: Optional[str] = None,
             batch_id: Optional[int] = None, gap_key: Optional[str] = None) -> int:
    # Durable delivery: object storage (storage_key) when configured, else the DB blob (file_bytes,
    # shared across API/worker) so the file serves even when the generating worker's local disk isn't
    # the one the API reads from. Derive mime from the path ext when not given.
    if mime is None and file_path:
        mime = _MIME_BY_EXT.get(os.path.splitext(file_path)[1].lstrip(".").lower())
    with db() as conn:
        # Measurement linkage (dormant-safe): a gap-tied video joins content_impact/gap_completion like
        # rich media, so 'produce a gap-closing video' is measured no matter which path produced it.
        try:
            conn.execute("ALTER TABLE visual_assets ADD COLUMN IF NOT EXISTS batch_id BIGINT")
            conn.execute("ALTER TABLE visual_assets ADD COLUMN IF NOT EXISTS gap_key TEXT")
        except Exception:  # noqa: BLE001
            pass
        row = conn.execute(
            "INSERT INTO visual_assets (business_id, work_order_id, draft_id, kind, provider, model, "
            "prompt, file_path, url, width, height, compliance_note, meta, file_bytes, mime, "
            "storage_key, public_url, batch_id, gap_key) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (business_id, work_order_id, draft_id, kind, provider, model, prompt, file_path, url,
             width, height, compliance_note, Json(meta or {}), file_bytes, mime,
             storage_key, public_url, batch_id, gap_key)).fetchone()
        conn.commit()
    return int(row["id"])


def _img_slug(s: str) -> str:
    """A descriptive, SEO-friendly image filename stem from the alt text / prompt (Google image
    guides: descriptive filenames, not image.png)."""
    base = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:60]
    return base or "image"


def _gap_link_for_wo(business_id: int, work_order_id, draft_id, fallback_title: str = ""):
    """(batch_id, gap_key) for a STANDALONE gap-tied visual so image/quote_card/video ALL join
    content_impact + earn gap-completion credit uniformly (was video-only). A RE-RENDER (draft_id set)
    inherits the parent draft's credit -> (None, None) so it isn't double-counted. Best-effort/dormant."""
    if not work_order_id or draft_id:
        return None, None
    try:
        from . import content_batch as _cb_v
        with db() as _c:
            _wr = _c.execute("SELECT title, gap_specifics FROM work_orders WHERE id=%s",
                             (work_order_id,)).fetchone()
        _gs = (_wr.get("gap_specifics") if _wr and isinstance(_wr.get("gap_specifics"), dict) else {}) or {}
        gk = _gs.get("gap_key")
        if not gk:
            return None, None
        bid = _cb_v.ensure_impact_batch(business_id, {
            "title": (_wr.get("title") if _wr else None) or (fallback_title or "")[:80],
            "target_query": _gs.get("source_query"), "gap_specifics": _gs})
        return bid, gk
    except Exception:  # noqa: BLE001 -- linkage is best-effort; the asset still persists
        return None, None


def generate_image(business_id: int, prompt: str, *, kind: str = "image", size: str = "1024x1024",
                   work_order_id: Optional[int] = None, draft_id: Optional[int] = None,
                   alt: Optional[str] = None, filename: Optional[str] = None) -> dict:
    """Generate one AI image via the configured provider, apply the compliance policy, and persist a
    human-gated visual_assets row. Keyless-safe: returns {skipped} if no provider key is set.
    `alt`/`filename` add image-SEO metadata (descriptive filename + alt text) and are returned so the
    caller can inline `![alt](url)` and emit ImageObject schema."""
    if not image_configured():
        return {"skipped": True, "reason": "no image provider key set (IMAGE_API_KEY / OPENAI_API_KEY)"}
    # PRE-SPEND budget guard: refuse a paid image generation BEFORE calling the provider if it would
    # breach the monthly cap. (quote_card renders locally and never reaches here.)
    try:
        from . import cost as _cost
        _proj, _ = _cost.ext_estimate("image", 1)
        if _cost.would_exceed(business_id, _proj):
            return {"skipped": True, "reason": "monthly budget cap reached — image generation skipped"}
    except ImportError:  # pragma: no cover
        pass
    policy, note = _image_policy(business_id)
    # Small grounding budget for images: Imagen has a ~480-token prompt cap, and the user prompt +
    # compliance policy already consume some of it — an over-long brand block made the image request
    # 400 exactly when brand material was configured. Video (below) can afford the larger default.
    ground = _brand_grounding(business_id, max_tokens=180)
    full_prompt = ((ground + "\n\n") if ground else "") + (prompt or "").strip() + policy
    provider, model = _image_provider(), _image_model()
    try:
        if provider == "openai":
            raw = _openai_image(full_prompt, model, size)
        elif provider == "stability":
            raw = _stability_image(full_prompt)
        elif provider == "gemini":
            raw = _gemini_image(full_prompt, model, size)
        else:
            return {"skipped": True, "reason": f"unsupported IMAGE_PROVIDER '{provider}'"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}
    if not raw:
        return {"ok": False, "error": "provider returned no image"}
    ext, mime = _sniff_image(raw)  # gemini-*-image models return JPEG; never label JPEG bytes as PNG
    fname = (filename or _img_slug(alt or prompt)) + "." + ext
    skey, purl, path, fbytes = _store_bytes(business_id, raw, fname, mime)
    # Only a STANDALONE gap-tied image earns independent gap credit. An INLINE article image
    # (kind='content_image') rides inside an article body whose draft already counts for the gap, so it
    # must NOT gap-link -- else each decorative image double-counts pieces_drafted (up to +3/article).
    _i_batch, _i_gapkey = ((None, None) if kind == "content_image"
                           else _gap_link_for_wo(business_id, work_order_id, draft_id, alt or prompt))
    vid = _persist(business_id, kind=kind, provider=provider, model=model, prompt=full_prompt,
                   file_path=path, url=None, compliance_note=note, meta=({"alt": alt} if alt else None),
                   work_order_id=work_order_id, draft_id=draft_id, file_bytes=fbytes, mime=mime,
                   storage_key=skey, public_url=purl, batch_id=_i_batch, gap_key=_i_gapkey)
    try:  # itemized cost: one generated image (best-effort)
        from . import cost as _cost
        _cost.record_cost(business_id, None, "image", provider or "image", "generate_image",
                          units=1, unit_label="images", model=model,
                          detail={"content_type": kind, "api": provider})
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "visual_id": vid, "file_path": path, "url": purl, "alt": alt or "",
            "provider": provider, "model": model, "compliance_note": note}


def _sniff_image(raw: bytes) -> tuple[str, str]:
    """(extension, mime) from the image's magic bytes; PNG when unknown."""
    if raw[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp", "image/webp"
    return "png", "image/png"


def _openai_image(prompt: str, model: str, size: str) -> Optional[bytes]:
    res = _http.request_json(
        "POST", _OPENAI_IMAGE_URL,
        headers={"Authorization": f"Bearer {_image_key()}", "Content-Type": "application/json"},
        json={"model": model, "prompt": prompt, "size": size, "n": 1},
        timeout=120, max_retries=2, guard_redirects=True)
    if res.failed or not isinstance(res.data, dict):
        raise RuntimeError(res.error or "openai image failed")
    data = (res.data.get("data") or [{}])[0]
    if data.get("b64_json"):
        return base64.b64decode(data["b64_json"])
    if data.get("url"):
        # Some models (e.g. DALL·E) return a URL instead of b64. Fetch the BINARY safely --
        # request_json only yields decoded text, which would corrupt a PNG, so use a guarded
        # raw download.
        return _download_bytes(data["url"])
    return None


def _download_bytes(url: str, *, timeout: int = 60) -> Optional[bytes]:
    """SSRF-guarded binary download (for image URLs). netguard validates the host before the
    fetch; binary bytes can't go through http.request_json (which decodes to text)."""
    try:
        from . import netguard as _ng
    except ImportError:  # pragma: no cover
        import netguard as _ng  # type: ignore
    try:
        _ng.assert_url_allowed(url)
    except Exception as e:  # noqa: BLE001 -- UnsafeURLError
        log.warning("image url blocked by SSRF guard: %s", e)
        return None
    import requests
    try:
        r = requests.get(url, timeout=timeout, allow_redirects=False)
        # Gate on 200, NOT r.ok: requests' r.ok is True for 3xx too, so a redirect (allow_redirects
        # is off for SSRF safety) would otherwise return the redirect STUB body as if it were the
        # image -> a corrupt file persisted as a false success. A real redirect => treat as failure.
        return r.content if r.status_code == 200 else None
    except Exception as e:  # noqa: BLE001
        log.warning("image download failed: %s", e)
        return None


def _stability_image(prompt: str) -> Optional[bytes]:
    res = _http.request_json(
        "POST", _STABILITY_URL,
        headers={"Authorization": f"Bearer {_image_key()}", "Accept": "application/json"},
        data={"prompt": prompt, "output_format": "png"},
        timeout=120, max_retries=2, guard_redirects=True)
    if res.failed or not isinstance(res.data, dict):
        raise RuntimeError(res.error or "stability image failed")
    b64 = res.data.get("image")
    return base64.b64decode(b64) if b64 else None


def _aspect_from_size(size: str) -> str:
    """Nearest Imagen aspect ratio for a WxH size (Imagen supports 1:1, 3:4, 4:3, 9:16, 16:9)."""
    try:
        w, h = (int(x) for x in (size or "1024x1024").lower().split("x"))
        r = w / h
    except Exception:  # noqa: BLE001
        return "1:1"
    if r >= 1.5:
        return "16:9"
    if r >= 1.15:
        return "4:3"
    if r <= 0.6:
        return "9:16"
    if r <= 0.85:
        return "3:4"
    return "1:1"


def _gemini_image(prompt: str, model: str, size: str) -> Optional[bytes]:
    """Google image generation via the GEMINI API key. Handles both Imagen models
    (…:predict -> predictions[].bytesBase64Encoded) and gemini-*-image models
    (…:generateContent -> candidates[].content.parts[].inlineData)."""
    key = _image_key()
    if not key:
        raise RuntimeError("no Gemini API key")
    hdr = {"Content-Type": "application/json", "x-goog-api-key": key}
    if model.startswith("imagen"):
        res = _http.request_json(
            "POST", f"{_GEMINI_BASE}/models/{model}:predict", headers=hdr,
            json={"instances": [{"prompt": prompt}],
                  "parameters": {"sampleCount": 1, "aspectRatio": _aspect_from_size(size)}},
            timeout=180, max_retries=2, guard_redirects=True)
        if res.failed or not isinstance(res.data, dict):
            raise RuntimeError(res.error or "imagen image failed")
        preds = res.data.get("predictions") or []
        b64 = (preds[0] or {}).get("bytesBase64Encoded") if preds else None
        return base64.b64decode(b64) if b64 else None
    # gemini-*-image via generateContent (inline image bytes)
    res = _http.request_json(
        "POST", f"{_GEMINI_BASE}/models/{model}:generateContent", headers=hdr,
        json={"contents": [{"parts": [{"text": f"{prompt} Target size ~{size}."}]}]},
        timeout=180, max_retries=2, guard_redirects=True)
    if res.failed or not isinstance(res.data, dict):
        raise RuntimeError(res.error or "gemini image failed")
    parts = (((res.data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
    for p in parts:
        inl = p.get("inlineData") or p.get("inline_data")
        if inl and inl.get("data"):
            return base64.b64decode(inl["data"])
    return None


# ---------------------------------------------------------------------------
# Quote-card (local render -- no API key)
# ---------------------------------------------------------------------------
def generate_quote_card(business_id: int, text: str, *, attribution: Optional[str] = None,
                        work_order_id: Optional[int] = None) -> dict:
    """Render a branded quote-card locally with Pillow (no API key). Always available."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:  # noqa: BLE001 -- Pillow missing
        return {"skipped": True, "reason": "Pillow not installed (pip install pillow)"}
    W, H = 1080, 1080
    img = Image.new("RGB", (W, H), (15, 23, 42))  # slate-900
    draw = ImageDraw.Draw(img)
    # subtle vertical brand gradient
    for y in range(H):
        t = y / H
        draw.line([(0, y), (W, y)], fill=(int(15 + 24 * t), int(23 + 14 * t), int(42 + 40 * t)))
    def _font(sz: int):
        for name in ("arial.ttf", "DejaVuSans.ttf", "Helvetica.ttf"):
            try:
                return ImageFont.truetype(name, sz)
            except Exception:  # noqa: BLE001
                continue
        return ImageFont.load_default()
    font, small, big = _font(54), _font(32), _font(120)
    # word-wrap
    words, lines, cur = (text or "").split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if draw.textlength(trial, font=font) > W - 160:
            lines.append(cur); cur = w
        else:
            cur = trial
    if cur:
        lines.append(cur)
    y = H // 2 - (len(lines) * 64) // 2
    draw.text((80, y - 80), "“", font=big, fill=(99, 102, 241))
    for ln in lines:
        draw.text((80, y), ln, font=font, fill=(241, 245, 249)); y += 70
    if attribution:
        draw.text((80, y + 30), f"— {attribution}", font=small, fill=(148, 163, 184))
    import io as _io
    _buf = _io.BytesIO()
    img.save(_buf, "PNG")
    skey, purl, raw_path, fbytes = _store_bytes(business_id, _buf.getvalue(), "quote-card.png", "image/png")
    _q_batch, _q_gapkey = _gap_link_for_wo(business_id, work_order_id, None, text)
    vid = _persist(business_id, kind="quote_card", provider="local", model="pillow",
                   prompt=text, file_path=raw_path, url=None, compliance_note=None,
                   work_order_id=work_order_id, width=W, height=H,
                   file_bytes=fbytes, mime="image/png", storage_key=skey, public_url=purl,
                   batch_id=_q_batch, gap_key=_q_gapkey)
    return {"ok": True, "visual_id": vid, "file_path": raw_path}


def _save_png_image(business_id: int, img) -> str:
    d = os.path.join(_OUTPUT_DIR, "visuals", str(business_id))
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{secrets.token_hex(8)}.png")
    img.save(path, "PNG")
    return path


# ---------------------------------------------------------------------------
# Video brief (LLM script; generative video deferred behind VIDEO_* env)
# ---------------------------------------------------------------------------
_VIDEO_BRIEF_SYSTEM = (
    "You write a SHORT-FORM video brief for a business's owned social channels. Output STRICT JSON: "
    "{\"hook\": str, \"script\": [str], \"shotlist\": [str], \"caption\": str, \"hashtags\": [str], "
    "\"cta\": str}. 20-40 seconds, on-brand, factual, no guarantees/performance claims for financial "
    "firms, no real-person likeness requirements."
)


def generate_video_brief(business_id: int, topic: str, *, work_order_id: Optional[int] = None) -> dict:
    """Produce a human-shootable short-video brief (script + shotlist). Generative video itself is
    deferred until VIDEO_PROVIDER/VIDEO_API_KEY are set; the brief is always produced."""
    try:
        from . import content_generator as cg
    except ImportError:  # pragma: no cover
        import content_generator as cg  # type: ignore
    # Ground the on-screen script in the brand rules + source facts, like generate_image/video do —
    # otherwise the caption/script can drift off-brand (e.g. surface 'Primerica') or invent facts.
    ground = _brand_grounding(business_id, max_tokens=800)
    brief = cg.llm.orchestrator_json(
        _VIDEO_BRIEF_SYSTEM,
        json.dumps({"topic": topic, "business_id": business_id, "brand_grounding": ground}),
        tier="mid", bill={"business_id": business_id, "operation": "video_brief"})
    if not brief:
        return {"skipped": True, "reason": "LLM unavailable for video brief"}
    vid = _persist(business_id, kind="video_brief", provider="llm", model="orchestrator",
                   prompt=topic, file_path=None, url=None,
                   compliance_note=("generative video deferred (set VIDEO_PROVIDER/VIDEO_API_KEY to enable)"
                                    if not video_configured() else None),
                   work_order_id=work_order_id, meta={"brief": brief})
    return {"ok": True, "visual_id": vid, "brief": brief, "generative_video": video_configured()}


# ---------------------------------------------------------------------------
# Generative video (Veo, via the Gemini API) -- an actual rendered clip, not just a shootable brief.
# Async: the API returns a long-running operation that's polled until the video is ready.
# ---------------------------------------------------------------------------
_VEO_POLL_SECONDS = 15
_VEO_MAX_POLLS = 24  # ~6 minutes -- Veo 3.1 clips typically render in 1-3 minutes


def _download_video_bytes(uri: str, *, timeout: int = 120) -> Optional[bytes]:
    """SSRF-guarded, authenticated binary download for a Veo-returned file URI."""
    try:
        from . import netguard as _ng
    except ImportError:  # pragma: no cover
        import netguard as _ng  # type: ignore
    try:
        _ng.assert_url_allowed(uri)
    except Exception as e:  # noqa: BLE001 -- UnsafeURLError
        log.warning("video uri blocked by SSRF guard: %s", e)
        return None
    import requests
    try:
        r = requests.get(uri, headers={"x-goog-api-key": _video_key()}, timeout=timeout, allow_redirects=False)
        # Gate on 200, NOT r.ok (True for 3xx): with allow_redirects off, a redirect would otherwise
        # return the redirect stub body as if it were the mp4 -> a corrupt video persisted + billed
        # as a false success. A real redirect => treat as a failed download.
        return r.content if r.status_code == 200 else None
    except Exception as e:  # noqa: BLE001
        log.warning("video download failed: %s", e)
        return None


def generate_video(business_id: int, prompt: str, *, work_order_id: Optional[int] = None,
                   draft_id: Optional[int] = None, aspect_ratio: str = "16:9") -> dict:
    """Generate a short rendered video clip via Veo. Keyless-safe: {skipped} without
    VIDEO_PROVIDER=veo + a key (VIDEO_API_KEY or GEMINI_API_KEY). Same compliance gate as images
    (regulated firms: no real-person likeness) -- human approve/reject still gates publish."""
    if not video_configured():
        return {"skipped": True,
                "reason": "no video provider configured (set VIDEO_PROVIDER=veo and VIDEO_API_KEY or GEMINI_API_KEY)"}
    provider, model = _video_provider(), _video_model()
    if provider not in ("veo", "gemini"):
        return {"skipped": True, "reason": f"unsupported VIDEO_PROVIDER '{provider}' (use 'veo')"}
    # PRE-SPEND budget guard: project the Veo clip cost (seconds × per-sec rate) and refuse BEFORE the
    # paid render if it would breach the monthly cap.
    try:
        from . import cost as _cost
        _secs = float(os.getenv("VIDEO_SECONDS", "8") or 8)
        _proj, _ = _cost.ext_estimate("video", _secs)
        if _cost.would_exceed(business_id, _proj):
            return {"skipped": True, "reason": "monthly budget cap reached — video generation skipped"}
    except ImportError:  # pragma: no cover
        pass
    policy, note = _image_policy(business_id)
    ground = _brand_grounding(business_id)
    full_prompt = ((ground + "\n\n") if ground else "") + (prompt or "").strip() + policy
    key = _video_key()
    hdr = {"Content-Type": "application/json", "x-goog-api-key": key}
    try:
        if not model.startswith("veo"):
            raw = _omni_video(full_prompt, model, aspect_ratio, hdr)
            if not raw:
                return {"ok": False, "error": "video generation returned no video"}
        else:
            raw = _veo_video(full_prompt, model, aspect_ratio, hdr)
            if raw is None or isinstance(raw, dict):
                return raw or {"ok": False, "error": "video generation timed out or returned no video"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}
    return _finish_video(business_id, raw, provider, model, full_prompt, note,
                         work_order_id, draft_id, prompt)


def _video_seconds() -> int:
    """Clip length in whole seconds from VIDEO_SECONDS (default 8), clamped to Omni's 3-15 s range."""
    try:
        secs = int(float(os.getenv("VIDEO_SECONDS", "8") or 8))
    except ValueError:
        secs = 8
    return max(3, min(15, secs))


def _omni_video(full_prompt: str, model: str, aspect_ratio: str, hdr: dict) -> Optional[bytes]:
    """Gemini Omni text-to-video via the Interactions API (synchronous; video returned inline as
    steps[type=model_output].content[type=video].data, base64 MP4)."""
    ar = aspect_ratio if aspect_ratio in ("16:9", "9:16") else "16:9"
    res = _http.request_json(
        "POST", f"{_GEMINI_BASE}/interactions", headers=hdr,
        json={"model": model, "input": full_prompt,
              "response_format": {"type": "video", "aspect_ratio": ar,
                                  "resolution": (os.getenv("VIDEO_RESOLUTION") or "720p").strip(),
                                  "duration": f"{_video_seconds()}s"}},
        timeout=900, max_retries=1, guard_redirects=True)
    if res.failed or not isinstance(res.data, dict):
        raise RuntimeError(res.error or "omni video failed")
    for step in res.data.get("steps") or []:
        if (step or {}).get("type") != "model_output":
            continue
        for c in step.get("content") or []:
            if (c or {}).get("type") == "video":
                if c.get("data"):
                    return base64.b64decode(c["data"])
                if c.get("uri"):
                    return _download_video_bytes(c["uri"])
    return None


def _veo_video(full_prompt: str, model: str, aspect_ratio: str, hdr: dict):
    """Legacy Veo long-running path (kept for a VIDEO_MODEL=veo-* override on a platform that still
    serves Veo). Returns bytes, None on timeout, or an {ok: False} dict on a provider error."""
    start = _http.request_json(
        "POST", f"{_GEMINI_BASE}/models/{model}:predictLongRunning", headers=hdr,
        json={"instances": [{"prompt": full_prompt}], "parameters": {"aspectRatio": aspect_ratio}},
        timeout=60, max_retries=2, guard_redirects=True)
    if start.failed or not isinstance(start.data, dict) or not start.data.get("name"):
        return {"ok": False, "error": (start.error if start.failed else "Veo did not return an operation")}
    op_name = start.data["name"]
    raw: Optional[bytes] = None
    for _ in range(_VEO_MAX_POLLS):
        time.sleep(_VEO_POLL_SECONDS)
        poll = _http.request_json("GET", f"{_GEMINI_BASE}/{op_name}", headers=hdr,
                                  timeout=30, max_retries=2, guard_redirects=True)
        if poll.failed or not isinstance(poll.data, dict):
            continue
        if poll.data.get("error"):
            return {"ok": False, "error": str(poll.data["error"])}
        if not poll.data.get("done"):
            continue
        resp = poll.data.get("response") or {}
        samples = ((resp.get("generateVideoResponse") or {}).get("generatedSamples")
                  or resp.get("generatedSamples") or [])
        sample = (samples[0] if samples else {}) or {}
        vid_obj = sample.get("video") or {}
        if vid_obj.get("bytesBase64Encoded"):
            raw = base64.b64decode(vid_obj["bytesBase64Encoded"])
        elif vid_obj.get("uri"):
            raw = _download_video_bytes(vid_obj["uri"])
        break
    return raw


def _finish_video(business_id: int, raw: bytes, provider: str, model: str, full_prompt: str,
                  note, work_order_id, draft_id, prompt: str) -> dict:
    skey, purl, path, fbytes = _store_bytes(business_id, raw, "video.mp4", "video/mp4")
    # Gap-link a gap-tied video (Veo) into the impact loop like rich media, so it earns gap-completion
    # credit + joins content_impact instead of orphaning in visual_assets (shared helper; re-renders
    # skip so they aren't double-counted).
    _v_batch, _v_gapkey = _gap_link_for_wo(business_id, work_order_id, draft_id, prompt)
    vid = _persist(business_id, kind="video", provider=provider, model=model, prompt=full_prompt,
                   file_path=path, url=None, compliance_note=note,
                   work_order_id=work_order_id, draft_id=draft_id, file_bytes=fbytes, mime="video/mp4",
                   storage_key=skey, public_url=purl, batch_id=_v_batch, gap_key=_v_gapkey)
    try:  # itemized cost: video billed per second (Veo). Default 8s clip unless VIDEO_SECONDS set.
        from . import cost as _cost
        secs = float(_video_seconds() if not model.startswith("veo") else (os.getenv("VIDEO_SECONDS", "8") or 8))
        _cost.record_cost(business_id, None, "video", provider or "veo", "generate_video",
                          units=secs, unit_label="seconds", model=model,
                          detail={"content_type": "video", "api": provider})
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "visual_id": vid, "file_path": path, "provider": provider, "model": model,
            "compliance_note": note}


# ---------------------------------------------------------------------------
# Queue management
# ---------------------------------------------------------------------------
def list_visuals(business_id: int, status: Optional[str] = None,
                 draft_id: Optional[int] = None) -> list[dict]:
    where = "business_id=%s"
    params: list = [business_id]
    if status:
        where += " AND status=%s"
        params.append(status)
    if draft_id is not None:
        where += " AND draft_id=%s"
        params.append(draft_id)
    with db() as conn:
        rows = conn.execute(
            # Coalesce url<-public_url: generated images store their durable link in public_url (the
            # object-store URL) and leave url NULL, so returning bare `url` surfaced null and the image
            # never rendered. Prefer url, fall back to public_url; expose public_url explicitly too.
            "SELECT id, work_order_id, draft_id, kind, provider, model, prompt, file_path, "  # nosec B608
            "COALESCE(url, public_url) AS url, public_url, "
            "width, height, status, compliance_note, reviewer, reviewed_at, meta, created_at "
            f"FROM visual_assets WHERE {where} ORDER BY id DESC", tuple(params)).fetchall()
    return [dict(r) for r in rows]


def visual_file_path(visual_id: int, business_id: int) -> Optional[str]:
    """The stored file path for a visual, scoped to the owning business (tenancy). None if the
    visual doesn't exist, isn't this business's, or has no local file (URL-only)."""
    with db() as conn:
        r = conn.execute("SELECT file_path FROM visual_assets WHERE id=%s AND business_id=%s",
                         (visual_id, business_id)).fetchone()
    return (r or {}).get("file_path") if r else None


def visual_file_blob(visual_id: int, business_id: int) -> Optional[tuple[bytes, str]]:
    """The visual's bytes + mime (tenancy-scoped). The durable, cross-service source every consumer
    (serving route, YouTube publish, ...) reads through. Prefers object storage (storage_key) when
    present, then the DB blob (legacy / storage-not-configured), so a split API/worker deploy serves
    everywhere. Returns None if absent. Raises on a real storage read error (never a silent empty)."""
    with db() as conn:
        r = conn.execute("SELECT file_bytes, mime, storage_key FROM visual_assets "
                         "WHERE id=%s AND business_id=%s", (visual_id, business_id)).fetchone()
    if not r:
        return None
    mime = r.get("mime") or "application/octet-stream"
    if r.get("file_bytes"):
        return bytes(r["file_bytes"]), mime
    skey = r.get("storage_key")
    if skey:
        try:
            from . import storage as _storage
        except ImportError:  # pragma: no cover
            import storage as _storage  # type: ignore
        if _storage.configured():
            return _storage.get_storage().fetch(skey), mime   # raises StorageError on a real failure
    return None


def set_visual_status(visual_id: int, status: str, reviewer: str, business_id: int) -> bool:
    with db() as conn:
        row = conn.execute(
            "UPDATE visual_assets SET status=%s, reviewer=%s, reviewed_at=now() "
            "WHERE id=%s AND business_id=%s RETURNING id", (status, reviewer, visual_id, business_id)).fetchone()
        conn.commit()
    return bool(row)


def delete_visual(visual_id: int, business_id: int) -> bool:
    """Permanently delete a visual asset (explicit owner action). Best-effort unlinks the on-disk
    file so a single-machine deploy doesn't orphan it -- the DB blob / storage_key drop with the row.
    Tenancy-scoped. Returns True if a row was removed, False if it didn't exist / isn't this business's."""
    with db() as conn:
        row = conn.execute(
            "DELETE FROM visual_assets WHERE id=%s AND business_id=%s RETURNING file_path",
            (visual_id, business_id)).fetchone()
        conn.commit()
    if not row:
        return False
    fp = row.get("file_path")
    if fp:
        try:
            base = os.path.realpath(_OUTPUT_DIR)
            path = os.path.realpath(fp if os.path.isabs(fp) else os.path.join(os.getcwd(), fp))
            if (path == base or path.startswith(base + os.sep)) and os.path.isfile(path):
                os.unlink(path)
        except OSError as e:  # noqa: BLE001 - a stale file is cosmetic; the row is already gone
            log.warning("delete_visual: could not unlink %s: %s", fp, e)
    return True
