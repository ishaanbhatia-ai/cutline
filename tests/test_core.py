import base64
import hashlib
import hmac
import json

import cutline_ai as ai


def transcript():
    from conftest import LINES
    return {"language": "English", "segments": [{"start": i * 6.0, "end": i * 6.0 + 5.5, "speaker": "A", "text": t} for i, t in enumerate(LINES)]}


def test_rank_rejects_hallucinated_quote_and_overlap():
    from conftest import fake_find_moments
    kept, rejected = fake_find_moments(None, None, transcript(), 3, 10, 40, "x", 40)
    assert [k["hook"] for k in kept] == ["The phone trap", "Your SIP is losing money"]
    assert any("quote not found" in r["rejected"] for r in rejected)


def test_clips_snap_to_sentence_boundaries():
    from conftest import fake_find_moments
    kept, _ = fake_find_moments(None, None, transcript(), 3, 10, 40, "x", 40)
    starts = {s["start"] for s in transcript()["segments"]}
    assert all(k["start"] in starts for k in kept)


def test_ass_contains_hook_and_highlight():
    clip = {"id": "clip_01", "start": 12, "end": 24, "duration": 12, "hook": "Hook {text}"}
    ass = ai.build_ass(clip, transcript()["segments"], "bold")
    assert "Hook (text)" in ass  # braces escaped so they can't inject override tags
    assert "\\c&H0015CCFA" in ass  # highlighted word
    assert "DejaVu Sans" in ass


def test_client_upload_token_matches_vercel_format(monkeypatch):
    from app import storage
    from app.config import settings
    tok = "vercel_blob_rw_AbCdEf123_secretpart"
    monkeypatch.setattr(type(settings), "blob_token", property(lambda s: tok))
    t = storage.client_upload_token("uploads/a.mp4")
    assert t.startswith("vercel_blob_client_AbCdEf123_")
    sig, payload = base64.b64decode(t.split("_", 4)[4]).decode().split(".", 1)
    assert hmac.compare_digest(sig, hmac.new(tok.encode(), payload.encode(), hashlib.sha256).hexdigest())
    body = json.loads(base64.b64decode(payload))
    assert body["pathname"] == "uploads/a.mp4" and body["addRandomSuffix"] is True and "video/mp4" in body["allowedContentTypes"]


def test_source_url_allowlist(monkeypatch):
    from app import main
    from app.config import settings
    monkeypatch.setattr(type(settings), "blob_token", property(lambda s: "vercel_blob_rw_AbC123_x"))
    assert main._allowed_source("https://abc123.public.blob.vercel-storage.com/uploads/v-x1.mp4")
    assert not main._allowed_source("https://evil.example.com/uploads/v.mp4")
    assert not main._allowed_source("http://abc123.public.blob.vercel-storage.com/uploads/v.mp4")
    assert not main._allowed_source("https://abc123.public.blob.vercel-storage.com/projects/other.mp4")
