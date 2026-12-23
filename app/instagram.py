"""Instagram (API with Instagram Login): connect a professional account, auto-publish scheduled Reels, sync views.

Env:
  INSTAGRAM_APP_ID, INSTAGRAM_APP_SECRET   from Meta App Dashboard > Instagram > API setup with Instagram Login
  Redirect URI to register:                https://<app>/api/accounts/instagram/callback
Your own account works with Standard Access (no App Review). Other people's accounts need Advanced Access via App Review.

Instagram's API can't schedule a future publish time, so a queue message is delayed until the post is due
(hops of <= 20 h, because queued messages live for 24 h), then: create REELS container -> wait for FINISHED -> media_publish.
Long-lived tokens last 60 days; the daily cron refreshes them.
"""

import os
import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlparse

import httpx
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import auth, db
from .config import settings
from .youtube import _redirect_uri as _yt_redirect, _state_sig, decrypt, encrypt

GRAPH = "https://graph.instagram.com/v26.0"
AUTHZ = "https://www.instagram.com/oauth/authorize"
CODE_TOKEN = "https://api.instagram.com/oauth/access_token"
SCOPES = "instagram_business_basic,instagram_business_content_publish"
STATE_COOKIE = "cl_ig_state"
HOP = 20 * 3600          # max delay per queue message
POLL_EVERY, POLL_FOR = 15, 240

router = APIRouter(prefix="/api", dependencies=[Depends(auth.require)])
public = APIRouter(prefix="/api")


def ready():
    return bool(os.environ.get("INSTAGRAM_APP_ID") and os.environ.get("INSTAGRAM_APP_SECRET"))


def account():
    return db.one("SELECT * FROM accounts WHERE platform='instagram'")


def shortcode(url: str | None) -> str | None:
    """instagram.com/reel/CODE/, /p/CODE/, /reels/CODE/ -> CODE"""
    if not url:
        return None
    u = urlparse(url)
    if (u.hostname or "").removeprefix("www.") != "instagram.com":
        return None
    m = re.match(r"^/(?:[^/]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", u.path)
    return m.group(1) if m else None


def _err(r) -> str:
    try:
        e = r.json()["error"]
        return e.get("error_user_msg") or e.get("message") or str(e)
    except Exception:
        return r.text[:200]


def _save_token(token: str, expires_in: int | None):
    exp = datetime.now(UTC) + timedelta(seconds=expires_in or 60 * 86400)
    db.run("UPDATE accounts SET refresh_token=%s, token_expires_at=%s, error=NULL WHERE platform='instagram'", (encrypt(token), exp))


def token() -> str | None:
    acc = account()
    if not acc:
        return None
    try:
        tok = decrypt(acc["refresh_token"])
    except InvalidToken:
        db.run("UPDATE accounts SET error='Stored token unreadable (SESSION_SECRET changed?). Reconnect Instagram.' WHERE platform='instagram'")
        return None
    exp = acc["token_expires_at"]
    if exp and exp < datetime.now(UTC):
        db.run("UPDATE accounts SET error='Instagram access expired. Reconnect Instagram.' WHERE platform='instagram'")
        return None
    return tok


def refresh_token(force=False) -> bool:
    """Long-lived tokens last 60 days; refresh when under 30 days left (must be >= 24 h old)."""
    acc = account()
    tok = token()
    if not acc or not tok:
        return False
    exp = acc["token_expires_at"]
    if not force and exp and exp - datetime.now(UTC) > timedelta(days=30):
        return False
    r = httpx.get("https://graph.instagram.com/refresh_access_token", params={"grant_type": "ig_refresh_token", "access_token": tok}, timeout=20)
    if r.status_code != 200:
        db.run("UPDATE accounts SET error=%s WHERE platform='instagram'", (f"Token refresh failed: {_err(r)}",))
        return False
    _save_token(r.json()["access_token"], r.json().get("expires_in"))
    return True


# ---------------------------------------------------------------- publishing (queue job)
class PermanentError(Exception):
    pass


def _iso(dt):
    return dt.astimezone(UTC).isoformat()


def schedule_publish(post_id: int, at: datetime) -> None:
    """Queue the publish; the job waits (in hops) until `at`. A reschedule queues a new job and the old one drops itself."""
    from .jobs import enqueue
    wait = (at - datetime.now(UTC)).total_seconds()
    enqueue("publish", {"post_id": post_id, "at": _iso(at), "platform": "instagram"},
            key=f"ig-{post_id}-{int(at.timestamp())}-{int(time.time() // 60)}", delay=max(0, min(wait, HOP)))


def publish(payload: dict) -> None:
    post = db.one("""SELECT p.*, c.caption AS clip_caption, c.hashtags, c.video_url, c.render_status, c.hook
                     FROM posts p JOIN clips c ON c.id=p.clip_id WHERE p.id=%s""", (payload["post_id"],))
    if not post or post["external_id"] or not post["auto"] or post["status"] != "scheduled" or post["platform"] != "instagram":
        return
    if payload.get("at") and payload["at"] != _iso(post["scheduled_at"]):
        return  # rescheduled since this message was queued; the newer message handles it
    wait = (post["scheduled_at"] - datetime.now(UTC)).total_seconds()
    if wait > 90:
        schedule_publish(post["id"], post["scheduled_at"])  # not due yet: hop forward
        return
    if post["render_status"] != "done" or not post["video_url"]:
        raise RuntimeError("clip video isn't rendered yet")
    acc, tok = account(), token()
    if not acc or not tok:
        db.run("UPDATE posts SET publish_error='Instagram is not connected' WHERE id=%s", (post["id"],))
        return
    ig = acc["channel_id"]
    container = post["container_id"]
    if not container:
        tags = " ".join("#" + t for t in (post["hashtags"] or [])[:20])
        caption = ((post["caption"] or post["clip_caption"] or post["hook"] or "").strip() + ("\n\n" + tags if tags else ""))[:2200]
        r = httpx.post(f"{GRAPH}/{ig}/media", data={"media_type": "REELS", "video_url": post["video_url"], "caption": caption,
                                                    "share_to_feed": "true", "access_token": tok}, timeout=60)
        if r.status_code != 200:
            _fail(post["id"], r)
        container = r.json()["id"]
        db.run("UPDATE posts SET container_id=%s WHERE id=%s", (container, post["id"]))

    deadline = time.monotonic() + POLL_FOR
    while True:
        s = httpx.get(f"{GRAPH}/{container}", params={"fields": "status_code,status", "access_token": tok}, timeout=20)
        code = s.json().get("status_code") if s.status_code == 200 else None
        if code in ("FINISHED", "PUBLISHED"):
            break
        if code in ("ERROR", "EXPIRED"):
            db.run("UPDATE posts SET container_id=NULL, publish_error=%s WHERE id=%s",
                   (f"Instagram couldn't process the video ({code}): {s.json().get('status', '')}"[:300], post["id"]))
            raise PermanentError(code)
        if time.monotonic() > deadline:
            from .jobs import enqueue  # still processing: check again in a minute without holding the function
            enqueue("publish", {**payload, "at": _iso(post["scheduled_at"])}, key=f"ig-poll-{post['id']}-{int(time.time())}", delay=60)
            return
        time.sleep(POLL_EVERY)

    pub = httpx.post(f"{GRAPH}/{ig}/media_publish", data={"creation_id": container, "access_token": tok}, timeout=60)
    if pub.status_code != 200:
        _fail(post["id"], pub)
    media = pub.json()["id"]
    link = None
    m = httpx.get(f"{GRAPH}/{media}", params={"fields": "permalink", "access_token": tok}, timeout=20)
    if m.status_code == 200:
        link = m.json().get("permalink")
    db.run("""UPDATE posts SET external_id=%s, posted_url=%s, status='posted', posted_at=now(), publish_error=NULL, updated_at=now()
              WHERE id=%s""", (media, link or f"https://www.instagram.com/{acc['channel_title']}/", post["id"]))
    db.log(None, "ok", f"Published to Instagram: {post['hook']} ({media})")


def _fail(post_id, r):
    msg = _err(r)
    db.run("UPDATE posts SET publish_error=%s WHERE id=%s", (f"Instagram: {msg}"[:300], post_id))
    if r.status_code in (400, 403) and "limit" not in msg.lower():
        raise PermanentError(msg)
    raise RuntimeError(f"Instagram {r.status_code}: {msg}")


# ---------------------------------------------------------------- views
def refresh_views() -> dict:
    acc, tok = account(), token()
    if not acc or not tok:
        return {"checked": 0, "updated": 0, "skipped": "not connected"}
    rows = db.all_("SELECT id, posted_url, external_id, views FROM posts WHERE platform='instagram' AND status='posted'")
    # hand-posted reels have a link, not a media id: match them against the account's recent media
    need = {shortcode(r["posted_url"]): r for r in rows if not r["external_id"] and shortcode(r["posted_url"])}
    if need:
        url, params, pages = f"{GRAPH}/{acc['channel_id']}/media", {"fields": "id,permalink", "limit": 50, "access_token": tok}, 0
        while url and need and pages < 6:
            r = httpx.get(url, params=params, timeout=20)
            if r.status_code != 200:
                break
            body = r.json()
            for m in body.get("data", []):
                code = shortcode(m.get("permalink"))
                if code in need:
                    db.run("UPDATE posts SET external_id=%s WHERE id=%s", (m["id"], need.pop(code)["id"]))
            url, params, pages = body.get("paging", {}).get("next"), None, pages + 1
        rows = db.all_("SELECT id, external_id, views FROM posts WHERE platform='instagram' AND status='posted'")
    checked = updated = 0
    for row in rows:
        if not row["external_id"]:
            continue
        r = httpx.get(f"{GRAPH}/{row['external_id']}/insights", params={"metric": "views", "access_token": tok}, timeout=20)
        if r.status_code != 200:
            continue
        try:
            views = int(r.json()["data"][0]["values"][0]["value"])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        checked += 1
        if views != row["views"]:
            with db.conn() as c, c.transaction():
                c.execute("UPDATE posts SET views=%s, views_at=now(), updated_at=now() WHERE id=%s", (views, row["id"]))
                c.execute("INSERT INTO post_views(post_id, views) VALUES (%s,%s)", (row["id"], views))
            updated += 1
    db.log(None, "ok", f"Instagram views refreshed: {checked} reels, {updated} changed")
    return {"checked": checked, "updated": updated}


# ---------------------------------------------------------------- routes
def _redirect_uri(request: Request) -> str:
    return _yt_redirect(request).replace("/youtube/", "/instagram/")


@router.get("/accounts/instagram/connect")
def connect(request: Request):
    if not ready():
        raise HTTPException(503, "Add INSTAGRAM_APP_ID and INSTAGRAM_APP_SECRET in Vercel first.")
    nonce = secrets.token_urlsafe(24)
    url = AUTHZ + "?" + urlencode({"client_id": os.environ["INSTAGRAM_APP_ID"], "redirect_uri": _redirect_uri(request),
                                   "response_type": "code", "scope": SCOPES, "state": f"{nonce}.{_state_sig(nonce)}"})
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(STATE_COOKIE, nonce, max_age=600, httponly=True, secure=settings.on_vercel, samesite="lax")
    return resp


@public.get("/accounts/instagram/callback")
def callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None, error_reason: str | None = None):
    import hmac
    if not auth.valid_session(request.cookies.get(auth.COOKIE)) and settings.auth_required:
        raise HTTPException(401, "Sign in to Cutline first")
    if error:
        return RedirectResponse(f"/?ig_error={(error_reason or error)[:60]}#accounts", status_code=302)
    nonce = request.cookies.get(STATE_COOKIE) or ""
    if not code or not state or "." not in state:
        raise HTTPException(400, "Missing code or state")
    got, sig = state.split(".", 1)
    if not nonce or not hmac.compare_digest(got, nonce) or not hmac.compare_digest(sig, _state_sig(nonce)):
        raise HTTPException(400, "State check failed. Start the connection again from Cutline.")
    code = code.removesuffix("#_")
    r = httpx.post(CODE_TOKEN, data={"client_id": os.environ["INSTAGRAM_APP_ID"], "client_secret": os.environ["INSTAGRAM_APP_SECRET"],
                                     "grant_type": "authorization_code", "redirect_uri": _redirect_uri(request), "code": code}, timeout=20)
    if r.status_code != 200:
        raise HTTPException(502, f"Instagram refused the code: {_err(r)}")
    short = r.json()
    short = short["data"][0] if "data" in short else short
    ll = httpx.get("https://graph.instagram.com/access_token",
                   params={"grant_type": "ig_exchange_token", "client_secret": os.environ["INSTAGRAM_APP_SECRET"], "access_token": short["access_token"]}, timeout=20)
    if ll.status_code != 200:
        raise HTTPException(502, f"Couldn't get a long-lived token: {_err(ll)}")
    long_tok = ll.json()
    me = httpx.get(f"{GRAPH}/me", params={"fields": "user_id,username", "access_token": long_tok["access_token"]}, timeout=20)
    if me.status_code != 200:
        raise HTTPException(502, f"Couldn't read the Instagram profile: {_err(me)}")
    prof = me.json()
    exp = datetime.now(UTC) + timedelta(seconds=long_tok.get("expires_in") or 60 * 86400)
    db.run("""INSERT INTO accounts(platform, channel_id, channel_title, refresh_token, scopes, token_expires_at) VALUES ('instagram',%s,%s,%s,%s,%s)
              ON CONFLICT (platform) DO UPDATE SET channel_id=EXCLUDED.channel_id, channel_title=EXCLUDED.channel_title,
                refresh_token=EXCLUDED.refresh_token, scopes=EXCLUDED.scopes, token_expires_at=EXCLUDED.token_expires_at, connected_at=now(), error=NULL""",
           (str(prof.get("user_id") or prof.get("id")), prof.get("username"), encrypt(long_tok["access_token"]), SCOPES, exp))
    db.log(None, "ok", f"Instagram connected: @{prof.get('username')}")
    resp = RedirectResponse("/#accounts", status_code=302)
    resp.delete_cookie(STATE_COOKIE)
    return resp


@router.delete("/accounts/instagram")
def disconnect():
    if not db.one("DELETE FROM accounts WHERE platform='instagram' RETURNING platform"):
        raise HTTPException(404, "Instagram isn't connected")
    db.run("UPDATE posts SET auto=false WHERE platform='instagram' AND status='scheduled' AND external_id IS NULL")
    return {"disconnected": True}


@router.post("/accounts/instagram/refresh-views")
def refresh_now():
    if not account():
        raise HTTPException(409, "Connect Instagram first")
    return refresh_views()
