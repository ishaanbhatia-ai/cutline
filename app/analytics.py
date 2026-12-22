"""Analytics: growth over time, what performs, and an honest 30-day forecast.

Views come from post_views snapshots (entered by hand now, pulled from platform APIs later).
Daily growth = each snapshot minus the previous snapshot of the same post.
"""

from datetime import UTC, datetime, timedelta
from statistics import median

from fastapi import APIRouter, Depends, HTTPException

from . import auth, db

router = APIRouter(prefix="/api/analytics", dependencies=[Depends(auth.require)])

POSTED = """SELECT po.id, po.platform, po.views, po.posted_at, po.posted_url, c.hook, c.type, c.score, c.video_url,
                   COALESCE(ca.rate_per_1k, 0)::float AS rate, ca.name AS campaign
            FROM posts po JOIN clips c ON c.id=po.clip_id JOIN projects pr ON pr.id=c.project_id
            LEFT JOIN campaigns ca ON ca.id=pr.campaign_id WHERE po.status='posted'"""


def _group(rows, key):
    out = {}
    for r in rows:
        g = out.setdefault(r[key] or "Other", {"name": r[key] or "Other", "posts": 0, "views": 0, "with_views": 0, "score": 0})
        g["posts"] += 1
        g["score"] += r["score"] or 0
        if r["views"] is not None:
            g["views"] += r["views"]
            g["with_views"] += 1
    for g in out.values():
        g["avg_views"] = round(g["views"] / g["with_views"]) if g["with_views"] else None
        g["avg_score"] = round(g["score"] / g["posts"])
        del g["score"]
    return sorted(out.values(), key=lambda g: (g["avg_views"] or -1, g["posts"]), reverse=True)


@router.get("")
def analytics(days: int = 30, tz_offset_minutes: int = 330):
    if not 7 <= days <= 120:
        raise HTTPException(400, "days must be between 7 and 120")
    if not -720 <= tz_offset_minutes <= 840:
        raise HTTPException(400, "bad timezone offset")
    tz = timedelta(minutes=tz_offset_minutes)
    now = datetime.now(UTC)
    since = now - timedelta(days=days)

    posted = db.all_(POSTED + " ORDER BY po.posted_at")
    with_views = [p for p in posted if p["views"] is not None]

    # daily growth from snapshots (deltas), bucketed by the viewer's local day
    snaps = db.all_("""SELECT pv.at, pv.views - COALESCE(lag(pv.views) OVER (PARTITION BY pv.post_id ORDER BY pv.at), 0) AS gained,
                              COALESCE(ca.rate_per_1k, 0)::float AS rate
                       FROM post_views pv JOIN posts po ON po.id=pv.post_id JOIN clips c ON c.id=po.clip_id
                       JOIN projects pr ON pr.id=c.project_id LEFT JOIN campaigns ca ON ca.id=pr.campaign_id
                       WHERE po.status='posted'""")
    day0 = (since + tz).date()
    daily = {day0 + timedelta(days=i): {"views": 0, "earned": 0.0, "posts": 0} for i in range(days + 1)}
    for s in snaps:
        d = (s["at"].astimezone(UTC) + tz).date()
        if d in daily:
            daily[d]["views"] += s["gained"]
            daily[d]["earned"] += s["gained"] / 1000 * s["rate"]
    for p in posted:
        if p["posted_at"]:
            d = (p["posted_at"].astimezone(UTC) + tz).date()
            if d in daily:
                daily[d]["posts"] += 1
    series = [{"day": d.isoformat(), "views": v["views"], "earned": round(v["earned"], 2), "posts": v["posts"]} for d, v in sorted(daily.items())]

    # totals (earnings here are uncapped per-post; the Campaigns page applies budget caps)
    camp = db.one("SELECT COALESCE(sum(earned),0)::float AS earned FROM (" + _campaign_stats() + ") x")
    total_views = sum(p["views"] for p in with_views)
    med = median([p["views"] for p in with_views]) if with_views else 0

    # forecast: recent daily pace + what's already scheduled
    last14 = series[-14:]
    pace_views = sum(d["views"] for d in last14) / max(len(last14), 1)
    pace_earned = sum(d["earned"] for d in last14) / max(len(last14), 1)
    upcoming = db.all_("""SELECT COALESCE(ca.rate_per_1k,0)::float AS rate FROM posts po JOIN clips c ON c.id=po.clip_id
                          JOIN projects pr ON pr.id=c.project_id LEFT JOIN campaigns ca ON ca.id=pr.campaign_id
                          WHERE po.status='scheduled' AND po.scheduled_at < now() + interval '30 days'""")
    pipeline_views = len(upcoming) * med
    pipeline_earned = sum(med / 1000 * u["rate"] for u in upcoming)
    enough = len(with_views) >= 3
    forecast = {
        "enough_data": enough,
        "views_30d": round(pace_views * 30 + pipeline_views) if enough else None,
        "earned_30d": round(pace_earned * 30 + pipeline_earned, 2) if enough else None,
        "from_pace": round(pace_earned * 30, 2), "from_scheduled": round(pipeline_earned, 2),
        "scheduled_posts": len(upcoming), "median_views": round(med),
        "assumptions": "Last 14 days' daily pace continued for 30 days, plus each scheduled post getting your median views "
                       "at its campaign's rate. Budget caps aren't applied. Needs at least 3 posts with views.",
    }

    # does the AI score predict views?
    pts = [(p["score"], p["views"]) for p in with_views if p["score"] is not None]
    corr = None
    if len(pts) >= 5:
        xs, ys = zip(*pts, strict=True)
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        vx = sum((x - mx) ** 2 for x in xs)
        vy = sum((y - my) ** 2 for y in ys)
        if vx and vy:
            corr = round(sum((x - mx) * (y - my) for x, y in pts) / (vx * vy) ** 0.5, 2)

    return {
        "days": days,
        "totals": {"posted": len(posted), "with_views": len(with_views), "views": total_views, "median_views": round(med),
                   "avg_views": round(total_views / len(with_views)) if with_views else 0, "earned": camp["earned"],
                   "missing_views": len(posted) - len(with_views)},
        "daily": series,
        "by_platform": _group(posted, "platform"),
        "by_type": _group(posted, "type"),
        "score_vs_views": [{"score": s, "views": v} for s, v in pts],
        "score_correlation": corr,
        "top": sorted(with_views, key=lambda p: p["views"], reverse=True)[:8],
        "needs_views": [p for p in posted if p["views"] is None][:20],
        "forecast": forecast,
    }


def _campaign_stats():
    from .campaigns import STATS
    return STATS
