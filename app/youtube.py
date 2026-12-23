"""YouTube: automatic view counts, channel connection (OAuth) and auto-upload of scheduled Shorts.

Env:
  YOUTUBE_API_KEY       public view counts (videos.list statistics); works for any public video
  GOOGLE_CLIENT_ID      OAuth web client, redirect URI <app>/api/accounts/youtube/callback
  GOOGLE_CLIENT_SECRET
  YOUTUBE_AUDITED=1     set after Google approves the API compliance audit. Until then YouTube locks every
                        API upload as private, so Cutline uploads as private and says so in the UI.
Refresh tokens are encrypted at rest with a key derived from SESSION_SECRET.
"""

import base64
import hashlib
import hmac
import os
import re
import secrets
import tempfile
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlparse, parse_qs

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import auth, db
from .config import settings

API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
TOKEN = "https://oauth2.googleapis.com/token"
AUTHZ = "https://accounts.google.com/o/oauth2/v2/auth"
SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
STATE_COOKIE = "cl_yt_state"

router = APIRouter(prefix="/api", dependencies=[Depends(auth.require)])
public = APIRouter(prefix="/api")  # OAuth callback (checks the session itself) and the daily cron


def api_key():
    return os.environ.get("YOUTUBE_API_KEY")


def oauth_ready():
    return bool(os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET"))


def audited():
    return os.environ.get("YOUTUBE_AUDITED") == "1"


def _fernet():
    key = hashlib.sha256(("cutline-tokens:" + settings.session_secret).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(s: str) -> str:
    return _fernet().encrypt(s.encode()).decode()


def decrypt(s: str) -> str:
    return _fernet().decrypt(s.encode()).decode()


def video_id(url: str | None) -> str | None:
    """youtube.com/shorts/ID, youtube.com/watch?v=ID, youtu.be/ID, m.youtube.com/... -> ID"""
    if not url:
        return None
    u = urlparse(url)
    host = (u.hostname or "").removeprefix("www.").removeprefix("m.")
    vid = None
    if host == "youtu.be":
        vid = u.path.strip("/").split("/")[0]
    elif host == "youtube.com":
        m = re.match(r"^/(shorts|live|embed)/([^/?#]+)", u.path)
        vid = m.group(2) if m else (parse_qs(u.query).get("v") or [None])[0]
    return vid if vid and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) else None


# ---------------------------------------------------------------- tokens
def account():
    return db.one("SELECT * FROM accounts WHERE platform='youtube'")


def access_token() -> str | None:
    acc = account()
    if not acc or not oauth_ready():
        return None
    try:
        refresh = decrypt(acc["refresh_token"])
    except InvalidToken:
        db.run("UPDATE accounts SET error='Stored token unreadable (SESSION_SECRET changed?). Reconnect YouTube.' WHERE platform='youtube'")
        return None
    r = httpx.post(TOKEN, data={"client_id": os.environ["GOOGLE_CLIENT_ID"], "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
                                "refresh_token": refresh, "grant_type": "refresh_token"}, timeout=20)
    if r.status_code != 200:
        db.run("UPDATE accounts SET error=%s WHERE platform='youtube'", (f"Token refresh failed ({r.status_code}). Reconnect YouTube.",))
        return None
    return r.json()["access_token"]


# ---------------------------------------------------------------- view counts
def refresh_views() -> dict:
    """Pull view counts for every YouTube post with a link; snapshot changes so analytics charts growth."""
    finalize_auto_posts()
    rows = db.all_("SELECT id, posted_url, external_id, views FROM posts WHERE platform='youtube' AND status='posted'")
    ids = {}
    for r in rows:
        vid = r["external_id"] or video_id(r["posted_url"])
        if vid:
            ids.setdefault(vid, []).append(r)
    if not ids:
        return {"checked": 0, "updated": 0, "source": None}
    token = access_token()
    key = api_key()
    if not token and not key:
        raise HTTPException(503, "Add YOUTUBE_API_KEY in Vercel (or connect your channel) to pull view counts.")
    updated, found = 0, 0
    vids = list(ids)
    for i in range(0, len(vids), 50):
        params = {"part": "statistics", "id": ",".join(vids[i:i + 50]), "maxResults": 50}
        headers = {}
        if token:
            headers["authorization"] = f"Bearer {token}"
        else:
            params["key"] = key
        r = httpx.get(f"{API}/videos", params=params, headers=headers, timeout=20)
        if r.status_code != 200:
            raise HTTPException(502, f"YouTube said {r.status_code}: {r.text[:200]}")
        for item in r.json().get("items", []):
            views = int(item.get("statistics", {}).get("viewCount", 0))
            found += 1
            for post in ids[item["id"]]:
                if post["views"] != views:
                    with db.conn() as c, c.transaction():
                        c.execute("UPDATE posts SET views=%s, views_at=now(), updated_at=now() WHERE id=%s", (views, post["id"]))
                        c.execute("INSERT INTO post_views(post_id, views) VALUES (%s,%s)", (post["id"], views))
                    updated += 1
    db.log(None, "ok", f"YouTube views refreshed: {found} videos, {updated} changed")
    return {"checked": found, "updated": updated, "source": "channel" if token else "api_key"}


def finalize_auto_posts():
    """Auto-uploaded posts whose publish time has passed become 'posted'."""
    db.run("""UPDATE posts SET status='posted', posted_at=scheduled_at, updated_at=now()
              WHERE status='scheduled' AND external_id IS NOT NULL AND scheduled_at <= now()""")


# ---------------------------------------------------------------- upload (queue job)
def publish(payload: dict) -> None:
    """Upload one scheduled YouTube post. Idempotent: a post that already has a video id is skipped."""
    post = db.one("""SELECT p.*, c.hook, c.caption AS clip_caption, c.hashtags, c.video_url, c.render_status
                     FROM posts p JOIN clips c ON c.id=p.clip_id WHERE p.id=%s""", (payload["post_id"],))
    if not post or post["external_id"] or not post["auto"] or post["status"] != "scheduled" or post["platform"] != "youtube":
        return
    if post["render_status"] != "done" or not post["video_url"]:
        raise RuntimeError("clip video isn't rendered yet")
    token = access_token()
    if not token:
        db.run("UPDATE posts SET publish_error='YouTube is not connected' WHERE id=%s", (post["id"],))
        return  # nothing to retry until the channel is connected
    tags = [t for t in (post["hashtags"] or [])][:15]
    title = (post["hook"] or "New Short").strip()[:90]
    desc = ((post["caption"] or post["clip_caption"] or "").strip() + "\n\n" + " ".join("#" + t for t in tags + ["Shorts"])).strip()[:4900]
    status = {"selfDeclaredMadeForKids": False, "privacyStatus": "private"}
    at = post["scheduled_at"]
    if audited():
        if at > datetime.now(UTC) + timedelta(minutes=15):
            status["publishAt"] = at.astimezone(UTC).isoformat().replace("+00:00", "Z")  # YouTube publishes it on time
        else:
            status["privacyStatus"] = "public"
    meta = {"snippet": {"title": title, "description": desc, "tags": tags, "categoryId": "22"}, "status": status}

    with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
        with httpx.stream("GET", post["video_url"], timeout=120, follow_redirects=True) as r:
            r.raise_for_status()
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
        f.flush()
        size = f.tell()
        f.seek(0)
        init = httpx.post(UPLOAD, params={"uploadType": "resumable", "part": "snippet,status"}, json=meta, timeout=30,
                          headers={"authorization": f"Bearer {token}", "x-upload-content-type": "video/mp4", "x-upload-content-length": str(size)})
        if init.status_code != 200:
            _fail(post["id"], init)
        done = httpx.put(init.headers["location"], content=f.read(), timeout=600,
                         headers={"authorization": f"Bearer {token}", "content-type": "video/mp4"})
    if done.status_code not in (200, 201):
        _fail(post["id"], done)
    vid = done.json()["id"]
    note = None if audited() else "Uploaded as private: YouTube locks API uploads until the API audit is approved."
    db.run("""UPDATE posts SET external_id=%s, posted_url=%s, publish_error=%s, updated_at=now() WHERE id=%s""",
           (vid, f"https://youtube.com/shorts/{vid}", note, post["id"]))
    finalize_auto_posts()
    db.log(None, "ok", f"Uploaded to YouTube: {title} ({vid})")


def _fail(post_id, resp):
    reason = resp.text[:300]
    try:
        reason = resp.json()["error"]["errors"][0]["reason"]
    except Exception:
        pass
    db.run("UPDATE posts SET publish_error=%s WHERE id=%s", (f"YouTube upload failed: {reason}", post_id))
    if resp.status_code in (400, 401, 403) and "quota" not in reason.lower() and "rateLimit" not in reason:
        raise PermanentError(reason)
    raise RuntimeError(f"YouTube {resp.status_code}: {reason}")


class PermanentError(Exception):
    """Not worth retrying (bad request / permission)."""


def schedule_upload(post_id: int) -> None:
    from .jobs import enqueue
    enqueue("publish", {"post_id": post_id}, key=f"publish-{post_id}-{int(time.time() // 60)}")


# ---------------------------------------------------------------- routes
def _state_sig(nonce: str) -> str:
    return hmac.new(settings.session_secret.encode(), ("yt:" + nonce).encode(), hashlib.sha256).hexdigest()[:32]


def _redirect_uri(request: Request) -> str:
    return str(request.base_url).rstrip("/").replace("http://", "https://" if settings.on_vercel else "http://") + "/api/accounts/youtube/callback"


@router.get("/accounts")
def accounts():
    acc = account()
    return {"youtube": {
        "connected": bool(acc), "channel": acc and acc["channel_title"], "channel_id": acc and acc["channel_id"],
        "connected_at": acc and acc["connected_at"], "error": acc and acc["error"],
        "oauth_ready": oauth_ready(), "api_key": bool(api_key()), "audited": audited()},
        "instagram": _ig_status()}


def _ig_status():
    from . import instagram
    acc = instagram.account()
    return {"connected": bool(acc), "username": acc and acc["channel_title"], "connected_at": acc and acc["connected_at"],
            "expires_at": acc and acc["token_expires_at"], "error": acc and acc["error"], "app_ready": instagram.ready()}


@router.get("/accounts/youtube/connect")
def connect(request: Request):
    if not oauth_ready():
        raise HTTPException(503, "Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in Vercel first.")
    nonce = secrets.token_urlsafe(24)
    url = AUTHZ + "?" + urlencode({"client_id": os.environ["GOOGLE_CLIENT_ID"], "redirect_uri": _redirect_uri(request), "response_type": "code",
                                   "scope": SCOPES, "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true",
                                   "state": f"{nonce}.{_state_sig(nonce)}"})
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(STATE_COOKIE, nonce, max_age=600, httponly=True, secure=settings.on_vercel, samesite="lax")
    return resp


@public.get("/accounts/youtube/callback")
def callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None):
    if not auth.valid_session(request.cookies.get(auth.COOKIE)) and settings.auth_required:
        raise HTTPException(401, "Sign in to Cutline first")
    back = RedirectResponse("/#accounts", status_code=302)
    back.delete_cookie(STATE_COOKIE)
    if error:
        return RedirectResponse(f"/?yt_error={error[:60]}#accounts", status_code=302)
    nonce = request.cookies.get(STATE_COOKIE) or ""
    if not code or not state or "." not in state:
        raise HTTPException(400, "Missing code or state")
    got_nonce, sig = state.split(".", 1)
    if not nonce or not hmac.compare_digest(got_nonce, nonce) or not hmac.compare_digest(sig, _state_sig(nonce)):
        raise HTTPException(400, "State check failed. Start the connection again from Cutline.")
    r = httpx.post(TOKEN, data={"code": code, "client_id": os.environ["GOOGLE_CLIENT_ID"], "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
                                "redirect_uri": _redirect_uri(request), "grant_type": "authorization_code"}, timeout=20)
    if r.status_code != 200:
        raise HTTPException(502, f"Google refused the code ({r.status_code})")
    tok = r.json()
    if not tok.get("refresh_token"):
        raise HTTPException(502, "Google didn't return a refresh token. Remove Cutline's access in your Google account and connect again.")
    ch = httpx.get(f"{API}/channels", params={"part": "snippet", "mine": "true"}, headers={"authorization": f"Bearer {tok['access_token']}"}, timeout=20)
    items = ch.json().get("items", []) if ch.status_code == 200 else []
    if not items:
        raise HTTPException(400, "That Google account has no YouTube channel.")
    db.run("""INSERT INTO accounts(platform, channel_id, channel_title, refresh_token, scopes) VALUES ('youtube',%s,%s,%s,%s)
              ON CONFLICT (platform) DO UPDATE SET channel_id=EXCLUDED.channel_id, channel_title=EXCLUDED.channel_title,
                refresh_token=EXCLUDED.refresh_token, scopes=EXCLUDED.scopes, connected_at=now(), error=NULL""",
           (items[0]["id"], items[0]["snippet"]["title"], encrypt(tok["refresh_token"]), tok.get("scope", SCOPES)))
    db.log(None, "ok", f"YouTube channel connected: {items[0]['snippet']['title']}")
    return back


@router.delete("/accounts/youtube")
def disconnect():
    acc = account()
    if not acc:
        raise HTTPException(404, "YouTube isn't connected")
    try:
        httpx.post("https://oauth2.googleapis.com/revoke", data={"token": decrypt(acc["refresh_token"])}, timeout=10)
    except Exception:
        pass
    db.run("DELETE FROM accounts WHERE platform='youtube'")
    db.run("UPDATE posts SET auto=false WHERE platform='youtube' AND status='scheduled' AND external_id IS NULL")
    return {"disconnected": True}


@router.post("/accounts/youtube/refresh-views")
def refresh_now():
    return refresh_views()


@router.post("/posts/{pid}/retry-upload")
def retry_upload(pid: int):
    p = db.one("SELECT id, platform, scheduled_at FROM posts WHERE id=%s AND auto AND external_id IS NULL AND status='scheduled'", (pid,))
    if not p:
        raise HTTPException(409, "Nothing to retry for this post")
    db.run("UPDATE posts SET publish_error=NULL WHERE id=%s", (pid,))
    if p["platform"] == "instagram":
        from .instagram import schedule_publish
        schedule_publish(pid, p["scheduled_at"])
    else:
        schedule_upload(pid)
    return {"queued": True}


@public.get("/cron/daily")
def cron(request: Request):
    """Vercel Cron (Hobby: once a day). Vercel sends Authorization: Bearer $CRON_SECRET when that env var is set."""
    secret = os.environ.get("CRON_SECRET")
    ok = (secret and hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {secret}")) or \
        (not secret and auth.valid_session(request.cookies.get(auth.COOKIE)))
    if not ok:
        raise HTTPException(401, "Not allowed")
    finalize_auto_posts()
    out = {"finalized": True}
    if api_key() or account():
        try:
            out["views"] = refresh_views()
        except HTTPException as e:
            out["views_error"] = e.detail
    from . import instagram
    if instagram.account():
        out["instagram_token_refreshed"] = instagram.refresh_token()
        out["instagram_views"] = instagram.refresh_views()
        # safety net: Instagram posts due in the next day whose queued message may have been lost
        for p in db.all_("""SELECT id, scheduled_at FROM posts WHERE platform='instagram' AND auto AND status='scheduled'
                            AND external_id IS NULL AND publish_error IS NULL AND scheduled_at < now() + interval '1 day'"""):
            instagram.schedule_publish(p["id"], p["scheduled_at"])
    # uploads that never ran (e.g. channel connected after scheduling)
    for p in db.all_("""SELECT id FROM posts WHERE platform='youtube' AND auto AND status='scheduled' AND external_id IS NULL
                        AND publish_error IS NULL AND scheduled_at < now() + interval '2 days'"""):
        schedule_upload(p["id"])
    return out
