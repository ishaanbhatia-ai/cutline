from datetime import UTC, datetime, timedelta

import httpx
import pytest
from psycopg.types.json import Jsonb

from app import db, youtube


def login(client):
    assert client.post("/api/login", json={"password": "correct horse"}).status_code == 200


class Resp:
    def __init__(self, status=200, data=None, headers=None, text=""):
        self.status_code, self._d, self.headers, self.text = status, data or {}, headers or {}, text or str(data)

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=None, response=None)

    def iter_bytes(self, n):
        yield b"\x00" * 2048

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def make_post(platform="youtube", url=None, status="posted", views=None):
    pid = db.one("INSERT INTO projects(title, source_url, status, options) VALUES ('YT','x','ready',%s) RETURNING id", (Jsonb({}),))["id"]
    cid = db.one("""INSERT INTO clips(project_id,key,start_s,end_s,duration,hook,caption,hashtags,score,status,render_status,video_url)
                    VALUES (%s,'k',0,30,30,'Your SIP is losing money','Watch this',%s,80,'approved','done','https://blob.example/v.mp4') RETURNING id""",
                 (pid, Jsonb(["money", "sip"])))["id"]
    if status is None:
        return cid
    return db.one("""INSERT INTO posts(clip_id, platform, scheduled_at, status, posted_url, views, posted_at)
                     VALUES (%s,%s,now(),%s,%s,%s,now()) RETURNING id""", (cid, platform, status, url, views))["id"]


def test_video_id_parsing():
    vid = "dQw4w9WgXcQ"
    for u in [f"https://youtube.com/shorts/{vid}", f"https://www.youtube.com/shorts/{vid}?feature=share", f"https://youtu.be/{vid}",
              f"https://m.youtube.com/watch?v={vid}&t=3", f"https://www.youtube.com/watch?v={vid}"]:
        assert youtube.video_id(u) == vid, u
    for bad in [None, "", "https://evil.com/shorts/" + vid, "https://youtube.com/shorts/short", "https://youtube.com/channel/abc"]:
        assert youtube.video_id(bad) is None


def test_token_encryption_roundtrip():
    enc = youtube.encrypt("1//refresh-token")
    assert enc != "1//refresh-token" and youtube.decrypt(enc) == "1//refresh-token"


def test_refresh_views_with_api_key(client, monkeypatch):
    login(client)
    db.run("DELETE FROM accounts")
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    p1 = make_post(url="https://youtube.com/shorts/AAAAAAAAAAA", views=100)
    p2 = make_post(url="https://youtu.be/BBBBBBBBBBB")
    assert client.post("/api/accounts/youtube/refresh-views").status_code == 503  # no key, no channel

    monkeypatch.setenv("YOUTUBE_API_KEY", "k")
    seen = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.update(params)
        ids = params["id"].split(",")
        return Resp(data={"items": [{"id": i, "statistics": {"viewCount": str(1000 * (n + 1))}} for n, i in enumerate(sorted(ids))]})

    monkeypatch.setattr(httpx, "get", fake_get)
    r = client.post("/api/accounts/youtube/refresh-views").json()
    assert r["source"] == "api_key" and r["updated"] >= 2 and seen["key"] == "k"
    assert db.one("SELECT views FROM posts WHERE id=%s", (p1,))["views"] == 1000
    assert db.one("SELECT views FROM posts WHERE id=%s", (p2,))["views"] == 2000
    assert db.one("SELECT count(*) AS n FROM post_views WHERE post_id=%s", (p1,))["n"] == 1
    client.post("/api/accounts/youtube/refresh-views")  # unchanged -> no new snapshot
    assert db.one("SELECT count(*) AS n FROM post_views WHERE post_id=%s", (p1,))["n"] == 1


def test_auto_upload_needs_channel_and_youtube(client):
    login(client)
    db.run("DELETE FROM accounts")
    cid = make_post(status=None)
    when = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    assert client.post("/api/posts", json={"clip_id": cid, "platform": "instagram", "scheduled_at": when, "auto": True}).status_code == 400
    assert client.post("/api/posts", json={"clip_id": cid, "platform": "youtube", "scheduled_at": when, "auto": True}).status_code == 409


@pytest.mark.parametrize("is_audited", [False, True])
def test_auto_upload_flow(client, monkeypatch, is_audited):
    login(client)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setenv("YOUTUBE_AUDITED", "1" if is_audited else "0")
    db.run("DELETE FROM accounts")
    db.run("INSERT INTO accounts(platform, channel_id, channel_title, refresh_token) VALUES ('youtube','UC1','Ishaan',%s)", (youtube.encrypt("rt"),))
    calls = {}

    def fake_post(url, **kw):
        if url == youtube.TOKEN:
            assert kw["data"]["refresh_token"] == "rt"
            return Resp(data={"access_token": "at"})
        calls["meta"] = kw["json"]
        return Resp(headers={"location": "https://upload.example/session"})

    def fake_put(url, content=None, headers=None, timeout=None):
        calls["bytes"] = len(content)
        return Resp(data={"id": "CCCCCCCCCCC"})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "put", fake_put)
    monkeypatch.setattr(httpx, "stream", lambda *a, **k: Resp())

    cid = make_post(status=None)
    when = datetime.now(UTC) + timedelta(days=2)
    p = client.post("/api/posts", json={"clip_id": cid, "platform": "youtube", "scheduled_at": when.isoformat(), "auto": True}).json()
    p = client.get(f"/api/posts/{p['id']}").json()
    assert p["external_id"] == "CCCCCCCCCCC" and p["posted_url"].endswith("CCCCCCCCCCC") and p["status"] == "scheduled" and not p["due"]
    st = calls["meta"]["status"]
    assert calls["bytes"] == 2048 and "#Shorts" in calls["meta"]["snippet"]["description"] and "#money" in calls["meta"]["snippet"]["description"]
    if is_audited:
        assert st["privacyStatus"] == "private" and st["publishAt"].endswith("Z") and p["publish_error"] is None
    else:
        assert st["privacyStatus"] == "private" and "publishAt" not in st and "private" in p["publish_error"]

    # once uploaded, it can't be rescheduled or deleted from Cutline
    assert client.patch(f"/api/posts/{p['id']}", json={"scheduled_at": when.isoformat()}).status_code == 409
    assert client.delete(f"/api/posts/{p['id']}").status_code == 409
    # when its time passes it becomes posted
    db.run("UPDATE posts SET scheduled_at=now() - interval '1 minute' WHERE id=%s", (p["id"],))
    youtube.finalize_auto_posts()
    assert client.get(f"/api/posts/{p['id']}").json()["status"] == "posted"


def test_oauth_state_and_cron_auth(client, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    assert client.get("/api/accounts/youtube/callback?code=x&state=a.b").status_code == 401  # not signed in
    login(client)
    r = client.get("/api/accounts/youtube/connect", follow_redirects=False)
    assert r.status_code == 302 and "accounts.google.com" in r.headers["location"] and "access_type=offline" in r.headers["location"]
    assert client.get("/api/accounts/youtube/callback?code=x&state=forged.sig").status_code == 400
    assert client.get("/api/accounts").json()["youtube"]["oauth_ready"] is True

    monkeypatch.setenv("CRON_SECRET", "s3cret")
    client.cookies.clear()
    assert client.get("/api/cron/daily").status_code == 401
    assert client.get("/api/cron/daily", headers={"authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/cron/daily", headers={"authorization": "Bearer s3cret"}).status_code == 200
