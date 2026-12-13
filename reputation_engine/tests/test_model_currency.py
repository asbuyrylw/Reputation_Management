"""Model-currency changes (2026-12-13): defaults off retired models, Omni video path, JPEG
labelling, Gemini 3 thought-signature echo, OpenAI reasoning params. No network."""
import base64
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from rep_engine import ai_state_audit as asa
from rep_engine import citation_builder as cb
from rep_engine import visual_content as vc


def test_defaults_are_current(monkeypatch):
    for k in ("IMAGE_MODEL", "VIDEO_MODEL", "COMPUTER_USE_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("IMAGE_PROVIDER", "gemini")
    assert vc._image_model() == "gemini-nano-banana-3"
    monkeypatch.setenv("IMAGE_PROVIDER", "openai")
    assert vc._image_model() == "gpt-image-2.5-flare"
    assert vc._video_model() == "gemini-omni-1.2-flash"
    assert cb._cu_model() == "gemini-3.8-flash"


def test_audit_script_finds_no_retired_ids():
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run([sys.executable, str(root / "scripts" / "_audit_model_ids.py")],
                       capture_output=True, text=True, cwd=root)
    assert r.returncode == 0, r.stdout
    assert "0 of " in r.stdout


def test_sniff_image():
    assert vc._sniff_image(b"\xff\xd8\xff\xe0rest") == ("jpg", "image/jpeg")
    assert vc._sniff_image(b"RIFF\x00\x00\x00\x00WEBPxx") == ("webp", "image/webp")
    assert vc._sniff_image(b"\x89PNG\r\n") == ("png", "image/png")


def test_video_seconds_clamped(monkeypatch):
    monkeypatch.setenv("VIDEO_SECONDS", "40")
    assert vc._video_seconds() == 15
    monkeypatch.setenv("VIDEO_SECONDS", "1")
    assert vc._video_seconds() == 3
    monkeypatch.setenv("VIDEO_SECONDS", "junk")
    assert vc._video_seconds() == 8


def test_omni_video_parses_inline_mp4(monkeypatch):
    sent = {}
    mp4 = b"\x00\x00\x00\x18ftypmp42"

    def fake(method, url, **kw):
        sent.update(url=url, body=kw["json"])
        return SimpleNamespace(failed=False, error=None, data={"steps": [
            {"type": "thought", "signature": "x"},
            {"type": "model_output", "content": [
                {"type": "video", "mime_type": "video/mp4", "data": base64.b64encode(mp4).decode()}]}]})

    monkeypatch.setattr(vc._http, "request_json", fake)
    monkeypatch.setenv("VIDEO_SECONDS", "6")
    out = vc._omni_video("a prompt", "gemini-omni-1.2-flash", "4:3", {})
    assert out == mp4
    assert sent["url"].endswith("/interactions")
    rf = sent["body"]["response_format"]
    assert rf["type"] == "video" and rf["duration"] == "6s" and rf["aspect_ratio"] == "16:9"


def test_computer_use_keeps_thought_signature(monkeypatch):
    def fake(method, url, **kw):
        return SimpleNamespace(failed=False, error=None, data={"candidates": [{"content": {"parts": [
            {"functionCall": {"name": "navigate", "args": {"url": "https://example.com"}},
             "thoughtSignature": "SIG"}]}}]})

    monkeypatch.setattr(cb._http, "request_json", fake)
    action, fc = cb._call_model([{"role": "user", "parts": [{"text": "go"}]}])
    assert action["type"] == "navigate" and action["url"] == "https://example.com"
    assert fc["_thoughtSignature"] == "SIG"
    assert "_thoughtSignature" not in action


def test_openai_reasoning_and_temperature():
    assert asa._openai_is_reasoning("gpt-6-luna")
    assert asa._openai_is_reasoning("o3-mini")
    assert not asa._openai_is_reasoning("gpt-4o")
    assert not asa._supports_temperature("gpt-6-luna")
    assert asa._supports_temperature("gpt-4o-mini")


def test_openai_answer_sends_reasoning_effort(monkeypatch):
    sent = {}

    def fake(method, url, **kw):
        sent.update(kw["json"])
        return SimpleNamespace(failed=False, error=None, data={"output_text": "hi", "output": []})

    monkeypatch.setattr(asa, "_llm_http", fake)
    monkeypatch.setattr(asa, "OPENAI_API_KEY", "sk-test")
    eng = asa.OpenAISearchEngine() if hasattr(asa, "OpenAISearchEngine") else None
    if eng is None:
        cls = next(c for c in vars(asa).values()
                   if isinstance(c, type) and getattr(c, "name", "") == "openai_search")
        eng = cls()
    eng.model = "gpt-6-luna"
    eng.answer("q")
    assert sent["reasoning"] == {"effort": asa.OPENAI_REASONING_EFFORT}
