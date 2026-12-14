"""Coverage tests for rep_engine.heygen_video (no network, no DB, fake env values only)."""
import hashlib
import hmac

import pytest

from rep_engine import heygen_video as hv


class R:
    """Fake rep_engine.http result."""

    def __init__(self, data=None, error=None, ok=True):
        self.data = data
        self.error = error
        self.ok = ok
        self.status = 200 if ok else 500

    @property
    def failed(self):
        return not self.ok


class Harness:
    def __init__(self):
        self.queue = []
        self.calls = []
        self.costs = []
        self.persisted = []
        self.stored = []
        self.exceed = False
        self.downloads = {}

    def request_json(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if self.queue:
            return self.queue.pop(0)
        return R(None, error="queue empty", ok=False)


@pytest.fixture
def h(monkeypatch):
    hs = Harness()
    monkeypatch.setenv("HEYGEN_API_KEY", "fake-key")
    for name in ("HEYGEN_AVATAR_ID", "HEYGEN_VOICE_ID", "HEYGEN_AVATAR_TIER", "HEYGEN_BG_COLOR",
                 "HEYGEN_ENGINE", "HEYGEN_STYLE_ID", "HEYGEN_CALLBACK_BASE",
                 "RAILWAY_PUBLIC_DOMAIN", "HEYGEN_WEBHOOK_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(hv._cq, "_spoken_only", lambda s: s)
    monkeypatch.setattr(hv.time, "sleep", lambda s: None)
    monkeypatch.setattr(hv, "_POLL_SECONDS", 0)
    monkeypatch.setattr(hv, "_MAX_POLLS", 4)
    monkeypatch.setattr(hv, "_AGENT_POLL_SECONDS", 0)
    monkeypatch.setattr(hv, "_AGENT_MAX_POLLS", 3)
    monkeypatch.setattr(hv, "_CHARS_PER_SEC", 14.0)
    monkeypatch.setattr(hv, "_MAX_CHARS", 1500)
    monkeypatch.setattr(hv._http, "request_json", hs.request_json)

    def fake_would_exceed(business_id, projected):
        hs.projected = projected
        return hs.exceed

    def fake_record_cost(*a, **kw):
        hs.costs.append((a, kw))

    monkeypatch.setattr("rep_engine.cost.would_exceed", fake_would_exceed)
    monkeypatch.setattr("rep_engine.cost.record_cost", fake_record_cost)

    def fake_store(business_id, raw, filename, mime):
        hs.stored.append((business_id, raw, filename, mime))
        return ("skey", "https://pub/x.mp4", "/tmp/x.mp4", len(raw))

    def fake_persist(business_id, **kw):
        hs.persisted.append((business_id, kw))
        return 77

    monkeypatch.setattr("rep_engine.visual_content._store_bytes", fake_store)
    monkeypatch.setattr("rep_engine.visual_content._persist", fake_persist)

    def fake_download(uri, *, timeout=180):
        return hs.downloads.get(uri)

    monkeypatch.setattr(hv, "_download_binary", fake_download)
    return hs


# ---------------------------------------------------------------- basics
def test_configured_and_key(monkeypatch):
    monkeypatch.delenv("HEYGEN_API_KEY", raising=False)
    assert hv.configured() is False
    assert hv._key() == ""
    monkeypatch.setenv("HEYGEN_API_KEY", "fake-key")
    assert hv.configured() is True
    assert hv._key() == "fake-key"


def test_speak_numbers_percent_and_money():
    pytest.importorskip("num2words")
    assert "seventy-two percent" in hv._speak_numbers("We grew 72% last year")
    assert "72 percent" not in hv._speak_numbers("grew 72 percent")
    out = hv._speak_numbers("It cost $1.2 million to build")
    assert "one point two million dollars" in out
    out2 = hv._speak_numbers("a $500,000 policy")
    assert "dollars" in out2 and "$" not in out2
    out3 = hv._speak_numbers("over 102 million people")
    assert "hundred" in out3 and "million" in out3 and "102" not in out3


def test_speak_numbers_leaves_plain_text():
    assert hv._speak_numbers("Call us today") == "Call us today"


def test_narration_from_script_strips_timestamps_and_bullets(h):
    script = "[0:15] Hello there.\n- helps you save\n## Heading text\n* another point"
    out = hv.narration_from_script(script)
    assert "0:15" not in out
    assert "helps you save" in out
    assert "Heading text" in out
    assert "-" not in out and "#" not in out and "*" not in out
    assert "\n" not in out


def test_narration_from_script_empty(h):
    assert hv.narration_from_script("") == ""
    assert hv.narration_from_script(None) == ""


# ---------------------------------------------------------------- download
def test_download_binary_blocked_by_guard(monkeypatch):
    def boom(uri):
        raise RuntimeError("blocked")

    monkeypatch.setattr("rep_engine.netguard.assert_url_allowed", boom)
    assert hv._download_binary("http://169.254.169.254/x") is None


class _Resp:
    def __init__(self, status_code, content=b""):
        self.status_code = status_code
        self.content = content


def test_download_binary_ok_and_not_200(monkeypatch):
    import requests

    seen = {}

    def fake_get(uri, timeout=None, allow_redirects=None):
        seen["uri"] = uri
        seen["timeout"] = timeout
        seen["redirects"] = allow_redirects
        return _Resp(200, b"MP4DATA")

    monkeypatch.setattr("rep_engine.netguard.assert_url_allowed", lambda u: None)
    monkeypatch.setattr(requests, "get", fake_get)
    assert hv._download_binary("https://cdn/x.mp4", timeout=12) == b"MP4DATA"
    assert seen == {"uri": "https://cdn/x.mp4", "timeout": 12, "redirects": False}

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(302, b"stub"))
    assert hv._download_binary("https://cdn/x.mp4") is None


def test_download_binary_request_exception(monkeypatch):
    import requests

    def boom(*a, **k):
        raise requests.RequestException("down")

    monkeypatch.setattr("rep_engine.netguard.assert_url_allowed", lambda u: None)
    monkeypatch.setattr(requests, "get", boom)
    assert hv._download_binary("https://cdn/x.mp4") is None


# ---------------------------------------------------------------- cost model
def test_envf(monkeypatch):
    monkeypatch.setenv("HEYGEN_TEST_RATE", "0.5")
    assert hv._envf("HEYGEN_TEST_RATE", 1.0) == 0.5
    monkeypatch.setenv("HEYGEN_TEST_RATE", "not-a-number")
    assert hv._envf("HEYGEN_TEST_RATE", 1.0) == 1.0
    monkeypatch.delenv("HEYGEN_TEST_RATE", raising=False)
    assert hv._envf("HEYGEN_TEST_RATE", 2.5) == 2.5


def test_rate_for_variants(monkeypatch):
    monkeypatch.delenv("HEYGEN_AVATAR_TIER", raising=False)
    assert hv._rate_for("v3_video_agent") == (hv._RATE_VIDEO_AGENT, "video_agent_v3")
    assert hv._rate_for("v2_avatar", "Some_Avatar") == (hv._RATE_AVATAR_STUDIO, "avatar_iv_studio")
    assert hv._rate_for("v2_avatar", "my_PHOTO_avatar") == (hv._RATE_AVATAR_PHOTO, "avatar_iv_photo")
    monkeypatch.setenv("HEYGEN_AVATAR_TIER", "Photo")
    assert hv._rate_for("v2_avatar", "plain") == (hv._RATE_AVATAR_PHOTO, "avatar_iv_photo")
    monkeypatch.setenv("HEYGEN_AVATAR_TIER", "studio")
    assert hv._rate_for("v2_avatar", "my_photo") == (hv._RATE_AVATAR_STUDIO, "avatar_iv_studio")


def test_estimate_seconds_and_cost(h, monkeypatch):
    script = "a" * 140
    assert hv.estimate_seconds(script) == 10.0
    assert hv.estimate_seconds("") == 1.0
    assert hv.estimate_cost(script) == round(hv._RATE_AVATAR_STUDIO * 10.0, 6)
    assert hv.estimate_cost(script, endpoint="v3_video_agent") == round(hv._RATE_VIDEO_AGENT * 10.0, 6)
    monkeypatch.setattr(hv, "_MAX_CHARS", 28)
    assert hv.estimate_seconds(script) == 2.0


def test_render_cost_records_itemized(h):
    hv._render_cost(5, seconds=10, endpoint="v2_avatar", avatar="x" * 120, model="avatar", estimated=True)
    assert len(h.costs) == 1
    args, kw = h.costs[0]
    assert args[:5] == (5, None, "video", "heygen", "render_explainer")
    assert kw["cost_usd"] == round(hv._RATE_AVATAR_STUDIO * 10, 6)
    assert kw["units"] == 10.0
    assert kw["unit_label"] == "seconds"
    assert kw["detail"]["duration_estimated"] is True
    assert kw["detail"]["tier"] == "avatar_iv_studio"
    assert len(kw["detail"]["avatar"]) == 80


def test_render_cost_agent_op_and_negative_seconds(h):
    hv._render_cost(5, seconds=-3, endpoint="v3_video_agent", model="video_agent_v3")
    args, kw = h.costs[0]
    assert args[4] == "render_agent"
    assert kw["cost_usd"] == 0.0
    assert kw["detail"]["tier"] == "video_agent_v3"


def test_render_cost_swallows_errors(h, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr("rep_engine.cost.record_cost", boom)
    hv._render_cost(1, seconds=5, endpoint="v2_avatar")  # must not raise


# ---------------------------------------------------------------- render (v2)
def test_render_not_configured(monkeypatch):
    monkeypatch.delenv("HEYGEN_API_KEY", raising=False)
    out = hv.render(1, "hello")
    assert out["skipped"] is True
    assert "HEYGEN_API_KEY" in out["reason"]


def test_render_no_narration(h):
    assert hv.render(1, "   ") == {"ok": False, "error": "no narration text found in the script"}


def test_render_budget_cap(h):
    h.exceed = True
    out = hv.render(1, "Hello there friends.")
    assert out["skipped"] is True
    assert "budget cap" in out["reason"]
    assert h.calls == []


def test_render_generate_failure(h):
    h.queue.append(R(None, error="boom", ok=False))
    assert hv.render(1, "Hello there.") == {"ok": False, "error": "boom"}
    h.queue.append(R(None, ok=False))
    assert hv.render(1, "Hello there.")["error"] == "HeyGen generate call failed"
    h.queue.append(R(["not", "a", "dict"]))
    assert hv.render(1, "Hello there.")["error"] == "HeyGen generate call failed"


def test_render_no_video_id(h):
    h.queue.append(R({"data": {"nothing": 1}}))
    out = hv.render(1, "Hello there.")
    assert out["ok"] is False
    assert out["error"].startswith("HeyGen returned no video_id")


def test_render_happy_path(h, monkeypatch):
    monkeypatch.setenv("HEYGEN_ENGINE", "iv")
    h.queue = [
        R({"data": {"video_id": "v1"}}),
        R({"data": {"status": "processing"}}),
        R(None, ok=False),                       # failed poll is skipped
        R({"data": {"status": "completed", "video_url": "https://cdn/v.mp4",
                    "subtitle_url": "https://cdn/s.srt", "duration": 12.5}}),
    ]
    h.downloads = {"https://cdn/v.mp4": b"VIDEO", "https://cdn/s.srt": "caption é".encode("utf-8")}
    out = hv.render(9, "Hello there. We help families.", title="T" * 150, work_order_id=3, draft_id=4)
    assert out["ok"] is True
    assert out["visual_id"] == 77
    assert out["video_url"] == "https://cdn/v.mp4"
    assert out["srt"] == "caption é"
    assert out["duration"] == 12.5
    assert out["file_path"] == "/tmp/x.mp4"

    method, url, kw = h.calls[0]
    assert method == "POST" and url == hv._GEN_URL
    assert kw["headers"]["X-Api-Key"] == "fake-key"
    assert kw["guard_redirects"] is True
    body = kw["json"]
    assert body["caption"] is True
    assert len(body["title"]) == 100
    assert body["dimension"] == {"width": 1280, "height": 720}
    vi = body["video_inputs"][0]
    assert vi["character"]["avatar_id"] == hv._DEFAULT_AVATAR
    assert vi["voice"]["voice_id"] == hv._DEFAULT_VOICE
    assert vi["voice"]["input_text"] == "Hello there. We help families."
    assert vi["background"] == {"type": "color", "value": "#0b1020"}
    polls = [c for c in h.calls if c[0] == "GET"]
    assert len(polls) == 3
    assert polls[0][1] == f"{hv._STATUS_URL}?video_id=v1"

    assert h.stored[0][2:] == ("heygen-video.mp4", "video/mp4")
    _bid, pkw = h.persisted[0]
    assert pkw["kind"] == "video" and pkw["provider"] == "heygen" and pkw["model"] == "iv"
    assert pkw["work_order_id"] == 3 and pkw["draft_id"] == 4
    assert pkw["meta"]["duration"] == 12.5

    args, ckw = h.costs[0]
    assert args[4] == "render_explainer"
    assert ckw["units"] == 12.5
    assert ckw["detail"]["duration_estimated"] is False


def test_render_no_duration_estimates_cost_and_no_srt(h):
    h.queue = [
        R({"video_id": "v1"}),                   # flat shape
        R({"data": {"status": "success", "video_url_caption": "https://cdn/v.mp4"}}),
    ]
    h.downloads = {"https://cdn/v.mp4": b"VIDEO"}
    text = "a" * 140
    out = hv.render(1, text)
    assert out["ok"] is True and out["srt"] == "" and out["duration"] is None
    _args, ckw = h.costs[0]
    assert ckw["detail"]["duration_estimated"] is True
    assert ckw["units"] == pytest.approx(10.0)


def test_render_srt_download_failure_gives_empty_srt(h):
    h.queue = [
        R({"data": {"video_id": "v1"}}),
        R({"data": {"status": "done", "video_url": "https://cdn/v.mp4",
                    "caption_url": "https://cdn/c.srt", "duration": 5}}),
    ]
    h.downloads = {"https://cdn/v.mp4": b"VIDEO"}
    out = hv.render(1, "Hello there.")
    assert out["ok"] is True and out["srt"] == ""


def test_render_failed_status(h):
    h.queue = [R({"data": {"video_id": "v1"}}), R({"data": {"status": "failed", "error": "bad avatar"}})]
    out = hv.render(1, "Hello there.")
    assert out == {"ok": False, "error": "HeyGen render failed: bad avatar"}


def test_render_times_out(h):
    h.queue = [R({"data": {"video_id": "v1"}})] + [R({"data": {"status": "processing"}})] * 4
    out = hv.render(1, "Hello there.")
    assert out["ok"] is False
    assert "timed out" in out["error"]


def test_render_download_failure(h):
    h.queue = [R({"data": {"video_id": "v1"}}),
               R({"data": {"status": "completed", "video_url": "https://cdn/v.mp4"}})]
    out = hv.render(1, "Hello there.")
    assert out == {"ok": False, "error": "could not download the rendered HeyGen video"}


def test_render_options_aspect_background_overrides(h, monkeypatch):
    monkeypatch.setenv("HEYGEN_AVATAR_ID", "env_avatar")
    monkeypatch.setenv("HEYGEN_VOICE_ID", "env_voice")
    h.queue.append(R(None, error="stop", ok=False))
    hv.render(1, "Hello there.", aspect="9:16", background="HTTPS://img/bg.png")
    body = h.calls[0][2]["json"]
    assert body["dimension"] == {"width": 720, "height": 1280}
    vi = body["video_inputs"][0]
    assert vi["background"] == {"type": "image", "url": "HTTPS://img/bg.png"}
    assert vi["character"]["avatar_id"] == "env_avatar"
    assert vi["voice"]["voice_id"] == "env_voice"

    h.queue.append(R(None, error="stop", ok=False))
    hv.render(1, "Hello there.", avatar_id="arg_a", voice_id="arg_v", background="#ffffff")
    vi = h.calls[1][2]["json"]["video_inputs"][0]
    assert vi["character"]["avatar_id"] == "arg_a"
    assert vi["voice"]["voice_id"] == "arg_v"
    assert vi["background"] == {"type": "color", "value": "#ffffff"}


def test_render_truncates_on_sentence_boundary(h, monkeypatch):
    monkeypatch.setattr(hv, "_MAX_CHARS", 100)
    h.queue.append(R(None, error="stop", ok=False))
    hv.render(1, "Sentence one is here. " * 10)
    text = h.calls[0][2]["json"]["video_inputs"][0]["voice"]["input_text"]
    assert len(text) <= 100
    assert text.endswith(".")


def test_render_truncates_on_word_when_no_late_sentence(h, monkeypatch):
    monkeypatch.setattr(hv, "_MAX_CHARS", 50)
    h.queue.append(R(None, error="stop", ok=False))
    hv.render(1, "word " * 40)
    text = h.calls[0][2]["json"]["video_inputs"][0]["voice"]["input_text"]
    assert len(text) <= 50
    assert text.endswith("word")


# ---------------------------------------------------------------- prompt builder
def test_critical_onscreen_text_dedupes_and_caps():
    out = hv._critical_onscreen_text("We saved $1.2M and 72% and 72% again", "Acme", "Cincinnati, OH")
    assert out[0] == "Acme — Cincinnati"
    assert "$1.2M" in out and "72%" in out
    assert out.count("72%") == 1
    many = " ".join(f"${i}00,000" for i in range(1, 21))
    assert len(hv._critical_onscreen_text(many, "Acme", "")) == 8
    assert hv._critical_onscreen_text("no stats", "", "") == []
    assert hv._critical_onscreen_text("", "Acme", "")[0] == "Acme"


def test_build_video_agent_prompt_with_city():
    p = hv.build_video_agent_prompt("We grew 72% this year.", business_name="Acme", geo="Cincinnati, OH")
    assert p.startswith("FORMAT: A ~90-second professional explainer video for Acme, a financial-services team in Cincinnati.")
    assert "MESSAGE TO CONVEY:\nWe grew 72% this year." in p
    assert "CRITICAL ON-SCREEN TEXT" in p
    assert "- 72%" in p
    assert "FAITHFULNESS" in p
    assert "'Acme'" in p and "'Cincinnati'" in p
    assert p.rstrip().endswith(hv._STYLE_CATCHALL)


def test_build_video_agent_prompt_without_city_or_stats():
    p = hv.build_video_agent_prompt("Plain words.", business_name="", geo="", seconds=60)
    assert "~60-second" in p
    assert "financial-services team in" not in p
    assert "'the city'" in p
    assert "CRITICAL ON-SCREEN TEXT" not in p


# ---------------------------------------------------------------- callbacks
def test_callback_base(monkeypatch):
    monkeypatch.delenv("HEYGEN_CALLBACK_BASE", raising=False)
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)
    assert hv.callback_base() == ""
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", " api.example.app ")
    assert hv.callback_base() == "https://api.example.app"
    monkeypatch.setenv("HEYGEN_CALLBACK_BASE", " https://cb.example.com/ ")
    assert hv.callback_base() == "https://cb.example.com"


def test_signed_callback_id(monkeypatch):
    monkeypatch.delenv("HEYGEN_WEBHOOK_SECRET", raising=False)
    assert hv.signed_callback_id(1, 2) == "1:2"
    monkeypatch.setenv("HEYGEN_WEBHOOK_SECRET", "fake-secret")
    sig = hmac.new(b"fake-secret", b"1:2", hashlib.sha256).hexdigest()[:32]
    assert hv.signed_callback_id(1, 2) == f"1:2:{sig}"


# ---------------------------------------------------------------- start_agent_session
def test_start_agent_not_configured(monkeypatch):
    monkeypatch.delenv("HEYGEN_API_KEY", raising=False)
    assert hv.start_agent_session(1, "hi")["skipped"] is True


def test_start_agent_no_narration(h):
    assert hv.start_agent_session(1, "  ") == {"ok": False, "error": "no narration text found in the script"}


def test_start_agent_budget_cap(h):
    h.exceed = True
    out = hv.start_agent_session(1, "Hello there.")
    assert out["skipped"] is True and "budget cap" in out["reason"]
    assert h.calls == []


def test_start_agent_success_with_callback_and_style(h, monkeypatch):
    monkeypatch.setenv("HEYGEN_STYLE_ID", "style-9")
    h.queue.append(R({"data": {"session_id": "s1", "video_id": "v1"}}))
    out = hv.start_agent_session(1, "We grew 72% this year.", title="My Title", geo="Cincinnati, OH",
                                 callback_url="https://cb/hook", callback_id="1:2:sig")
    assert out["ok"] is True
    assert out["session_id"] == "s1" and out["video_id"] == "v1"
    assert "My Title" in out["prompt"]
    method, url, kw = h.calls[0]
    assert method == "POST" and url == hv._AGENT_CREATE
    body = kw["json"]
    assert body["mode"] == "generate"
    assert body["orientation"] == "landscape"
    assert body["avatar_id"] == hv._DEFAULT_AVATAR
    assert body["voice_id"] == hv._DEFAULT_VOICE
    assert body["style_id"] == "style-9"
    assert body["callback_url"] == "https://cb/hook"
    assert body["callback_id"] == "1:2:sig"


def test_start_agent_callback_id_ignored_without_url(h):
    h.queue.append(R({"session_id": "s1"}))
    out = hv.start_agent_session(1, "Hello there.", business_name="Acme", callback_id="x",
                                 avatar_id="av", voice_id="vo", orientation="portrait")
    assert out["ok"] is True and out["video_id"] is None
    body = h.calls[0][2]["json"]
    assert "callback_url" not in body and "callback_id" not in body
    assert "style_id" not in body
    assert body["avatar_id"] == "av" and body["voice_id"] == "vo" and body["orientation"] == "portrait"


def test_start_agent_failures(h):
    h.queue.append(R(None, error="nope", ok=False))
    assert hv.start_agent_session(1, "Hello there.") == {"ok": False, "error": "nope"}
    h.queue.append(R(None, ok=False))
    assert hv.start_agent_session(1, "Hello there.")["error"] == "Video Agent create failed"
    h.queue.append(R({"data": {"other": 1}}))
    out = hv.start_agent_session(1, "Hello there.")
    assert out["ok"] is False and out["error"].startswith("no session_id from Video Agent")


# ---------------------------------------------------------------- fetch_agent_video
def test_fetch_agent_not_configured(monkeypatch):
    monkeypatch.delenv("HEYGEN_API_KEY", raising=False)
    assert hv.fetch_agent_video(1, "s1") == {"skipped": True, "reason": "HeyGen not configured"}


def test_fetch_agent_unknown_and_pending(h):
    h.queue.append(R(None, ok=False))
    assert hv.fetch_agent_video(1, "s1") == {"pending": True, "status": "unknown"}
    assert h.calls[0][1] == f"{hv._AGENT_CREATE}/s1"
    h.queue.append(R({"data": {"status": "generating", "progress": 40}}))
    assert hv.fetch_agent_video(1, "s1") == {"pending": True, "status": "generating", "progress": 40}
    h.queue.append(R({"data": {}}))
    out = hv.fetch_agent_video(1, "s1")
    assert out["pending"] is True and out["status"] == "generating"
    h.queue.append(R({"data": {"status": "completed"}}))      # completed but no video_id anywhere
    assert hv.fetch_agent_video(1, "s1")["pending"] is True


def test_fetch_agent_failed(h):
    h.queue.append(R({"data": {"status": "failed", "failure_message": "no credits"}}))
    out = hv.fetch_agent_video(1, "s1")
    assert out == {"ok": False, "failed": True, "error": "Video Agent failed: no credits"}


def test_fetch_agent_completed_without_url(h):
    h.queue = [R({"data": {"status": "completed", "video_id": "v1"}}), R({"data": {}})]
    assert hv.fetch_agent_video(1, "s1") == {"pending": True, "status": "completed_no_url"}
    assert h.calls[1][1] == f"{hv._VIDEO_GET}/v1"


def test_fetch_agent_download_failure(h):
    h.queue = [R({"data": {"status": "done"}}),
               R({"data": {"captioned_video_url": "https://cdn/a.mp4"}})]
    out = hv.fetch_agent_video(1, "s1", video_id="v2")
    assert out == {"ok": False, "error": "could not download the Video Agent MP4"}


def test_fetch_agent_success_with_duration(h):
    h.queue = [R({"data": {"status": "completed", "video_id": "v9"}}),
               R({"data": {"video_url": "https://cdn/a.mp4", "subtitle_url": "https://cdn/a.srt",
                           "duration": 20}})]
    h.downloads = {"https://cdn/a.mp4": b"MP4", "https://cdn/a.srt": b"1\n00:00:00 --> 00:00:02\nhi"}
    out = hv.fetch_agent_video(3, "s1", prompt="P" * 600, work_order_id=1, draft_id=2)
    assert out["ok"] is True and out["session_id"] == "s1" and out["visual_id"] == 77
    assert "hi" in out["srt"]
    assert h.stored[0][2] == "heygen-agent-video.mp4"
    _b, pkw = h.persisted[0]
    assert pkw["provider"] == "heygen_agent" and pkw["model"] == "video_agent_v3"
    assert len(pkw["prompt"]) == 500
    assert pkw["meta"]["session_id"] == "s1"
    args, ckw = h.costs[0]
    assert args[4] == "render_agent"
    assert ckw["units"] == 20.0
    assert ckw["cost_usd"] == round(hv._RATE_VIDEO_AGENT * 20, 6)
    assert ckw["detail"]["duration_estimated"] is False


def test_fetch_agent_success_without_duration_uses_nominal(h):
    h.queue = [R({"data": {"status": "success", "video_id": "v9"}}),
               R({"data": {"video_url": "https://cdn/a.mp4"}})]
    h.downloads = {"https://cdn/a.mp4": b"MP4"}
    out = hv.fetch_agent_video(3, "s1")
    assert out["ok"] is True and out["srt"] == ""
    _a, ckw = h.costs[0]
    assert ckw["units"] == 90.0
    assert ckw["detail"]["duration_estimated"] is True


# ---------------------------------------------------------------- render_agent
def test_render_agent_returns_start_failure(h, monkeypatch):
    monkeypatch.setattr(hv, "start_agent_session", lambda *a, **k: {"ok": False, "error": "x"})
    assert hv.render_agent(1, "hi") == {"ok": False, "error": "x"}


def test_render_agent_polls_until_done(h, monkeypatch):
    monkeypatch.setattr(hv, "start_agent_session",
                        lambda *a, **k: {"ok": True, "session_id": "s1", "video_id": "v1", "prompt": "P"})
    results = [{"pending": True}, {"pending": True}, {"ok": True, "visual_id": 5}]
    seen = []

    def fake_fetch(bid, sid, **kw):
        seen.append((bid, sid, kw))
        return results.pop(0)

    monkeypatch.setattr(hv, "fetch_agent_video", fake_fetch)
    out = hv.render_agent(1, "hi", work_order_id=8, draft_id=9)
    assert out == {"ok": True, "visual_id": 5}
    assert len(seen) == 3
    assert seen[0][2]["video_id"] == "v1" and seen[0][2]["prompt"] == "P"
    assert seen[0][2]["work_order_id"] == 8 and seen[0][2]["draft_id"] == 9


def test_render_agent_times_out(h, monkeypatch):
    monkeypatch.setattr(hv, "start_agent_session",
                        lambda *a, **k: {"ok": True, "session_id": "s1"})
    monkeypatch.setattr(hv, "fetch_agent_video", lambda *a, **k: {"pending": True})
    assert hv.render_agent(1, "hi") == {"ok": False, "error": "Video Agent timed out"}
