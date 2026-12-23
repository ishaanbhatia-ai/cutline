from datetime import UTC, datetime, timedelta

import httpx
from psycopg.types.json import Jsonb

from app import db, instagram, jobs, youtube


class Resp:
    def __init__(self, status=200, data=None):
        self.status_code, self._d, self.text = status, data or {}, str(data)

    def json(self):
        return self._d


def login(client):
    assert client.post("/api/login", json={"password": "correct horse"}).status_code == 200


def connect_fake():
    db.run("DELETE FROM accounts WHERE platform='instagram'")
    db.run("""INSERT INTO accounts(platform, channel_id, channel_title, refresh_token, token_expires_at)
              VALUES ('instagram','1784000','ishaan.clips',%s, now() + interval '50 days')""", (youtube.encrypt("IGLL"),))


def clip():
    pid = db.one("INSERT INTO projects(title, source_url, status, options) VALUES ('IG','x','ready',%s) RETURNING id", (Jsonb({}),))["id"]
    return db.one("""INSERT INTO clips(project_id,key,start_s,end_s,duration,hook,caption,hashtags,score,status,render_status,video_url)
                     VALUES (%s,'k',0,30,30,'Stop doing this','Save this',%s,80,'approved','done','https://blob.example/v.mp4') RETURNING id""",
                  (pid, Jsonb(["finance"])))["id"]


def test_shortcode():
    assert instagram.shortcode("https://www.instagram.com/reel/DAbc_12-x/?igsh=1") == "DAbc_12-x"
    assert instagram.shortcode("https://instagram.com/someone/reel/XYZ/") == "XYZ"
    assert instagram.shortcode("https://instagram.com/p/POST1/") == "POST1"
    assert instagram.shortcode("https://evil.com/reel/XYZ/") is None and instagram.shortcode(None) is None


def test_scheduled_reel_waits_then_publishes(client, monkeypatch):
    login(client)
    connect_fake()
    jobs.deferred.clear()
    calls = []
    statuses = iter(["IN_PROGRESS", "FINISHED"])

    def fake_post(url, data=None, timeout=None):
        calls.append((url, data))
        if url.endswith("/media"):
            assert data["media_type"] == "REELS" and data["video_url"].startswith("https://") and "#finance" in data["caption"]
            return Resp(data={"id": "CONT1"})
        if url.endswith("/media_publish"):
            assert data["creation_id"] == "CONT1"
            return Resp(data={"id": "MEDIA1"})
        raise AssertionError(url)

    def fake_get(url, params=None, timeout=None):
        if url.endswith("/CONT1"):
            return Resp(data={"status_code": next(statuses)})
        if url.endswith("/MEDIA1"):
            return Resp(data={"permalink": "https://www.instagram.com/reel/ABC123/"})
        raise AssertionError(url)

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(instagram, "POLL_EVERY", 0)

    # Instagram API can't schedule: a post 2 days out is queued with a delay (one 20 h hop), nothing is sent yet
    when = datetime.now(UTC) + timedelta(days=2)
    p = client.post("/api/posts", json={"clip_id": clip(), "platform": "instagram", "scheduled_at": when.isoformat(), "auto": True}).json()
    assert p["auto"] and not p["due"] and calls == []
    kind, payload, delay = jobs.deferred[-1]
    assert kind == "publish" and payload["platform"] == "instagram" and delay == instagram.HOP

    # an early hop re-queues itself instead of publishing
    jobs.deferred.clear()
    instagram.publish(payload)
    assert calls == [] and jobs.deferred and jobs.deferred[-1][2] == instagram.HOP

    # reschedule: the old message is now stale and drops itself
    soon = datetime.now(UTC) + timedelta(seconds=30)
    client.patch(f"/api/posts/{p['id']}", json={"scheduled_at": soon.isoformat()})
    instagram.publish(payload)
    assert calls == []

    # the due message publishes: container -> wait for FINISHED -> media_publish
    db.run("UPDATE posts SET scheduled_at=now() - interval '1 second' WHERE id=%s", (p["id"],))
    at = db.one("SELECT scheduled_at FROM posts WHERE id=%s", (p["id"],))["scheduled_at"]
    instagram.publish({"post_id": p["id"], "at": instagram._iso(at), "platform": "instagram"})
    got = client.get(f"/api/posts/{p['id']}").json()
    assert got["status"] == "posted" and got["external_id"] == "MEDIA1" and got["posted_url"] == "https://www.instagram.com/reel/ABC123/"
    assert [c[0].rsplit("/", 1)[1] for c in calls] == ["media", "media_publish"]

    instagram.publish({"post_id": p["id"], "at": instagram._iso(at), "platform": "instagram"})  # duplicate delivery: no-op
    assert len(calls) == 2


def test_failed_processing_is_recorded(client, monkeypatch):
    login(client)
    connect_fake()
    monkeypatch.setattr(httpx, "post", lambda url, data=None, timeout=None: Resp(data={"id": "CONT2"}))
    monkeypatch.setattr(httpx, "get", lambda url, params=None, timeout=None: Resp(data={"status_code": "ERROR", "status": "Error: video too long"}))
    monkeypatch.setattr(instagram, "POLL_EVERY", 0)
    pid = db.one("INSERT INTO posts(clip_id, platform, scheduled_at, auto) VALUES (%s,'instagram', now(), true) RETURNING id, scheduled_at", (clip(),))
    try:
        instagram.publish({"post_id": pid["id"], "at": instagram._iso(pid["scheduled_at"]), "platform": "instagram"})
        raise AssertionError("expected PermanentError")
    except instagram.PermanentError:
        pass
    row = db.one("SELECT status, container_id, publish_error FROM posts WHERE id=%s", (pid["id"],))
    assert row["status"] == "scheduled" and row["container_id"] is None and "too long" in row["publish_error"]


def test_views_sync_matches_hand_posted_reels(client, monkeypatch):
    login(client)
    connect_fake()
    db.run("DELETE FROM posts")
    manual = db.one("""INSERT INTO posts(clip_id, platform, scheduled_at, status, posted_url, posted_at)
                       VALUES (%s,'instagram',now(),'posted','https://www.instagram.com/reel/HAND1/',now()) RETURNING id""", (clip(),))["id"]

    def fake_get(url, params=None, timeout=None):
        if url.endswith("/1784000/media"):
            return Resp(data={"data": [{"id": "M9", "permalink": "https://www.instagram.com/reel/HAND1/"}], "paging": {}})
        if url.endswith("/M9/insights"):
            assert params["metric"] == "views"
            return Resp(data={"data": [{"name": "views", "values": [{"value": 48200}]}]})
        raise AssertionError(url)

    monkeypatch.setattr(httpx, "get", fake_get)
    r = client.post("/api/accounts/instagram/refresh-views").json()
    assert r == {"checked": 1, "updated": 1}
    row = db.one("SELECT external_id, views FROM posts WHERE id=%s", (manual,))
    assert row["external_id"] == "M9" and row["views"] == 48200


def test_token_refresh_and_expiry(monkeypatch):
    connect_fake()
    assert instagram.refresh_token() is False  # 50 days left: no refresh needed
    db.run("UPDATE accounts SET token_expires_at=now() + interval '10 days' WHERE platform='instagram'")
    monkeypatch.setattr(httpx, "get", lambda url, params=None, timeout=None: Resp(data={"access_token": "NEW", "expires_in": 5184000}))
    assert instagram.refresh_token() is True
    assert instagram.token() == "NEW"
    db.run("UPDATE accounts SET token_expires_at=now() - interval '1 day' WHERE platform='instagram'")
    assert instagram.token() is None and "expired" in instagram.account()["error"]


def test_connect_flow_guards(client, monkeypatch):
    login(client)
    db.run("DELETE FROM accounts WHERE platform='instagram'")
    assert client.get("/api/accounts/instagram/connect", follow_redirects=False).status_code == 503
    monkeypatch.setenv("INSTAGRAM_APP_ID", "123")
    monkeypatch.setenv("INSTAGRAM_APP_SECRET", "s")
    r = client.get("/api/accounts/instagram/connect", follow_redirects=False)
    loc = r.headers["location"]
    assert r.status_code == 302 and loc.startswith("https://www.instagram.com/oauth/authorize") and "instagram_business_content_publish" in loc
    assert client.get("/api/accounts/instagram/callback?code=x&state=forged.sig").status_code == 400
    assert client.get("/api/accounts").json()["instagram"]["app_ready"] is True
    cid = clip()
    when = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    assert client.post("/api/posts", json={"clip_id": cid, "platform": "instagram", "scheduled_at": when, "auto": True}).status_code == 409
