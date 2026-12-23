"""Content calendar: schedule approved clips per platform, see what's due, mark posts as published.

Posting itself is manual until a platform is connected (YouTube Data API / Instagram Graph API);
the calendar is the source of truth either way, and an auto-poster will read the same table.
"""

from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from . import auth, db

router = APIRouter(prefix="/api/posts", dependencies=[Depends(auth.require)])
PLATFORMS = ("instagram", "youtube", "tiktok", "x", "other")
POST_HOSTS = {"instagram": ("instagram.com",), "youtube": ("youtube.com", "youtu.be"), "tiktok": ("tiktok.com",), "x": ("x.com", "twitter.com")}

SELECT = """SELECT p.*, c.hook, c.title AS clip_title, c.caption AS clip_caption, c.hashtags, c.video_url, c.score, c.duration,
                   pr.title AS project, pr.client, pr.campaign_id, ca.name AS campaign, ca.rate_per_1k::float AS rate_per_1k,
                   CASE WHEN p.status='scheduled' AND p.scheduled_at <= now() AND p.external_id IS NULL AND NOT p.auto THEN true ELSE false END AS due
            FROM posts p JOIN clips c ON c.id=p.clip_id JOIN projects pr ON pr.id=c.project_id
            LEFT JOIN campaigns ca ON ca.id=pr.campaign_id"""


def _platform(v: str) -> str:
    if v not in PLATFORMS:
        raise HTTPException(400, f"platform must be one of {', '.join(PLATFORMS)}")
    return v


def _check_url(platform: str, url: str) -> str:
    u = urlparse(url)
    hosts = POST_HOSTS.get(platform)
    if u.scheme != "https" or not u.hostname:
        raise HTTPException(400, "Post link must be an https URL")
    if hosts and not any(u.hostname == h or u.hostname.endswith("." + h) for h in hosts):
        raise HTTPException(400, f"That doesn't look like a {platform} link")
    return url[:500]


class PostIn(BaseModel):
    clip_id: int
    platform: str
    scheduled_at: datetime
    caption: str | None = Field(default=None, max_length=2200)
    auto: bool = False  # YouTube only: upload automatically through the connected channel


@router.post("")
def create(body: PostIn):
    _platform(body.platform)
    if body.scheduled_at.tzinfo is None:
        raise HTTPException(400, "scheduled_at needs a timezone (ISO 8601 with offset)")
    clip = db.one("SELECT id, status, render_status FROM clips WHERE id=%s", (body.clip_id,))
    if not clip:
        raise HTTPException(404, "Clip not found")
    if clip["status"] != "approved":
        raise HTTPException(409, "Approve the clip before scheduling it")
    auto = _check_auto(body.platform, body.auto)
    row = db.one("""INSERT INTO posts(clip_id, platform, scheduled_at, caption, auto) VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT (clip_id, platform) DO UPDATE SET scheduled_at=EXCLUDED.scheduled_at,
                      caption=COALESCE(EXCLUDED.caption, posts.caption), auto=EXCLUDED.auto, status='scheduled', updated_at=now()
                    WHERE posts.status <> 'posted' AND posts.external_id IS NULL RETURNING id""",
                 (body.clip_id, body.platform, body.scheduled_at, body.caption, auto))
    if not row:
        raise HTTPException(409, f"Already posted on {body.platform}")
    if auto:
        _queue_auto(row["id"], body.platform, body.scheduled_at)
    return get(row["id"])


def _check_auto(platform: str, auto: bool) -> bool:
    if not auto:
        return False
    if platform not in ("youtube", "instagram"):
        raise HTTPException(400, "Auto-posting is available for YouTube and Instagram")
    if not db.one("SELECT 1 FROM accounts WHERE platform=%s", (platform,)):
        raise HTTPException(409, f"Connect your {'YouTube channel' if platform == 'youtube' else 'Instagram account'} first (Accounts page)")
    return True


def _queue_auto(pid: int, platform: str, at) -> None:
    if platform == "youtube":
        from .youtube import schedule_upload
        schedule_upload(pid)
    else:
        from .instagram import schedule_publish
        schedule_publish(pid, at)


@router.get("")
def list_(start: datetime | None = None, end: datetime | None = None, status: str | None = None):
    now = datetime.now(UTC)
    start = start or now - timedelta(days=35)
    end = end or now + timedelta(days=70)
    if end - start > timedelta(days=120):
        raise HTTPException(400, "Range too large (max 120 days)")
    q, args = SELECT + " WHERE p.scheduled_at >= %s AND p.scheduled_at < %s", [start, end]
    if status:
        q += " AND p.status=%s"
        args.append(status)
    return db.all_(q + " ORDER BY p.scheduled_at", tuple(args))


@router.get("/summary")
def summary():
    return db.one("""SELECT count(*) FILTER (WHERE status='scheduled' AND scheduled_at <= now() AND NOT auto) AS due,
                            count(*) FILTER (WHERE status='scheduled' AND scheduled_at > now()) AS upcoming,
                            count(*) FILTER (WHERE status='posted') AS posted,
                            (SELECT count(*) FROM clips c WHERE c.status='approved'
                               AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.clip_id=c.id AND p.status<>'cancelled')) AS unscheduled
                     FROM posts""")


@router.get("/{pid}")
def get(pid: int):
    row = db.one(SELECT + " WHERE p.id=%s", (pid,))
    if not row:
        raise HTTPException(404, "Post not found")
    return row


class PostPatch(BaseModel):
    scheduled_at: datetime | None = None
    caption: str | None = Field(default=None, max_length=2200)
    status: str | None = None
    posted_url: str | None = Field(default=None, max_length=500)
    views: int | None = Field(default=None, ge=0, le=10**11)


@router.patch("/{pid}")
def patch(pid: int, body: PostPatch):
    cur = db.one("SELECT * FROM posts WHERE id=%s", (pid,))
    if not cur:
        raise HTTPException(404, "Post not found")
    data = body.model_dump(exclude_none=True)
    if cur["external_id"] and ("scheduled_at" in data or data.get("status") == "cancelled"):
        raise HTTPException(409, "Already uploaded to YouTube. Change or remove it in YouTube Studio.")
    if "status" in data and data["status"] not in ("scheduled", "posted", "cancelled"):
        raise HTTPException(400, "status must be scheduled, posted or cancelled")
    if "scheduled_at" in data and data["scheduled_at"].tzinfo is None:
        raise HTTPException(400, "scheduled_at needs a timezone")
    if "posted_url" in data:
        data["posted_url"] = _check_url(cur["platform"], data["posted_url"])
    if "views" in data:
        data["views_at"] = datetime.now(UTC)
    if data.get("status") == "posted" or ("posted_url" in data and cur["status"] != "posted"):
        data["status"] = "posted"
        data["posted_at"] = datetime.now(UTC)
    elif data.get("status") in ("scheduled", "cancelled"):
        data["posted_at"] = None
    if not data:
        raise HTTPException(400, "Nothing to change")
    cols = ", ".join(f"{k}=%s" for k in data)
    with db.conn() as c, c.transaction():
        c.execute(f"UPDATE posts SET {cols}, updated_at=now() WHERE id=%s", (*data.values(), pid))
        if "views" in data:
            c.execute("INSERT INTO post_views(post_id, views) VALUES (%s,%s)", (pid, data["views"]))
    if cur["auto"] and cur["platform"] == "instagram" and "scheduled_at" in data and not cur["external_id"]:
        _queue_auto(pid, "instagram", data["scheduled_at"])  # the old queued message sees the new time and drops itself
    return get(pid)


@router.delete("/{pid}")
def delete(pid: int):
    row = db.one("DELETE FROM posts WHERE id=%s AND status<>'posted' AND external_id IS NULL RETURNING id", (pid,))
    if not row:
        raise HTTPException(409, "Not found, or already posted (mark it cancelled instead)")
    return {"deleted": pid}


class AutoFillIn(BaseModel):
    platforms: list[str] = Field(default=["instagram", "youtube"], min_length=1, max_length=5)
    per_day: int = Field(default=1, ge=1, le=6)
    days: int = Field(default=7, ge=1, le=30)
    times: list[str] = Field(default=["19:00"], min_length=1, max_length=6)  # local HH:MM, best-first
    tz_offset_minutes: int = Field(default=330, ge=-720, le=840)  # browser's offset from UTC (IST = +330)
    dry_run: bool = False


@router.post("/autofill")
def autofill(body: AutoFillIn):
    """Spread approved, unscheduled clips (best score first) over the next N days at the given local times,
    skipping slots that already have a post on that platform."""
    for p in body.platforms:
        _platform(p)
    try:
        times = sorted({(int(t[:2]), int(t[3:5])) for t in body.times if len(t) == 5 and t[2] == ":"})
        assert times and all(0 <= h < 24 and 0 <= m < 60 for h, m in times)
    except (ValueError, AssertionError):
        raise HTTPException(400, "times must look like 19:00") from None
    tz = timedelta(minutes=body.tz_offset_minutes)
    now = datetime.now(UTC)
    local_today = (now + tz).date()
    slots = []
    for d in range(body.days + 1):
        day = local_today + timedelta(days=d)
        for h, m in times[: body.per_day]:
            at = datetime(day.year, day.month, day.day, h, m, tzinfo=UTC) - tz
            if at > now + timedelta(minutes=30):
                slots.append(at)
    slots = slots[: body.days * body.per_day]
    plan = []
    for platform in body.platforms:
        clips = db.all_("""SELECT c.id, c.hook, c.score FROM clips c WHERE c.status='approved' AND c.render_status='done'
                           AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.clip_id=c.id AND p.platform=%s AND p.status<>'cancelled')
                           ORDER BY c.score DESC, c.id""", (platform,))
        taken = {r["scheduled_at"] for r in db.all_(
            "SELECT scheduled_at FROM posts WHERE platform=%s AND status<>'cancelled' AND scheduled_at >= %s", (platform, now))}
        free = [s for s in slots if s not in taken]
        for clip, at in zip(clips, free, strict=False):
            plan.append({"clip_id": clip["id"], "hook": clip["hook"], "platform": platform, "scheduled_at": at})
    if not body.dry_run:
        with db.conn() as c, c.transaction():
            for p in plan:
                c.execute("""INSERT INTO posts(clip_id, platform, scheduled_at) VALUES (%s,%s,%s)
                             ON CONFLICT (clip_id, platform) DO UPDATE SET scheduled_at=EXCLUDED.scheduled_at, status='scheduled', updated_at=now()
                             WHERE posts.status='cancelled'""", (p["clip_id"], p["platform"], p["scheduled_at"]))
    return {"planned": len(plan), "plan": plan, "dry_run": body.dry_run}
