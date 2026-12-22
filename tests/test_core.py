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


def test_presigned_upload_signature(monkeypatch):
    import base64 as b64
    import hashlib as hl
    import hmac as hm

    import httpx

    from app import storage

    monkeypatch.setenv("BLOB_STORE_ID", "store_AbC123")
    seen = {}

    class R:
        status_code = 200

        def json(self):
            return {"delegationToken": "deleg.tok", "clientSigningToken": "signing-key"}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(url=url, body=json, headers=headers)
        return R()

    monkeypatch.setattr(httpx, "post", fake_post)
    import vercel.oidc as o
    monkeypatch.setattr(o, "get_vercel_oidc_token_sync", lambda: "oidc-token")
    assert storage.auth_kind() == "oidc" and storage.public_host() == "abc123.public.blob.vercel-storage.com"

    out = storage.presigned_upload("uploads/ep.mp4")
    assert seen["url"].endswith("/signed-token") and seen["headers"]["x-vercel-blob-store-id"] == "AbC123"
    assert seen["body"]["pathname"] == "uploads/ep.mp4" and seen["body"]["operations"] == ["put"]
    lines = sorted(["operation=put", "pathname=uploads/ep.mp4", *[f"{k}={v}" for k, v in out["params"].items()]])
    expect = b64.urlsafe_b64encode(hm.new(b"signing-key", "\n".join(lines).encode(), hl.sha256).digest()).decode().rstrip("=")
    assert out["signature"] == expect and out["delegationToken"] == "deleg.tok"


def test_upload_token_rejects_bad_paths(client):
    client.post("/api/login", json={"password": "correct horse"})
    r = client.post("/api/uploads/token", json={"type": "blob.generate-presigned-url", "payload": {"pathname": "../etc/passwd"}})
    assert r.status_code == 400
