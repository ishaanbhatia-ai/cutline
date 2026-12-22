from datetime import UTC, datetime, timedelta

from psycopg.types.json import Jsonb

from app import db


def login(client):
    assert client.post("/api/login", json={"password": "correct horse"}).status_code == 200


def test_analytics_growth_groups_and_forecast(client):
    login(client)
    db.run("DELETE FROM posts")
    ca = client.post("/api/campaigns", json={"client_name": "Analytics Co", "name": f"Run {datetime.now(UTC).timestamp()}", "rate_per_1k": 20}).json()
    pid = db.one("INSERT INTO projects(title, source_url, status, options, campaign_id) VALUES ('A','x','ready',%s,%s) RETURNING id",
                 (Jsonb({}), ca["id"]))["id"]
    when = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    posts = []
    for i, (typ, score, platform) in enumerate([("Myth-bust", 90, "instagram"), ("Story", 70, "youtube"), ("Myth-bust", 80, "instagram"),
                                                 ("Tip", 60, "youtube"), ("Story", 50, "instagram"), ("Tip", 40, "youtube")]):
        cid = db.one("""INSERT INTO clips(project_id,key,start_s,end_s,duration,hook,type,score,status,render_status,video_url)
                        VALUES (%s,%s,0,30,30,%s,%s,%s,'approved','done','https://example.com/v.mp4') RETURNING id""",
                     (pid, f"a{i}", f"Hook {i}", typ, score))["id"]
        posts.append(client.post("/api/posts", json={"clip_id": cid, "platform": platform, "scheduled_at": when}).json()["id"])

    empty = client.get("/api/analytics").json()
    assert empty["totals"]["posted"] == 0 and empty["forecast"]["enough_data"] is False and len(empty["daily"]) == 31

    url = {"instagram": "https://www.instagram.com/reel/{}/", "youtube": "https://youtube.com/shorts/{}"}
    views = [50000, 20000, 30000, 8000, 5000, 1000]  # higher score -> more views
    for i, (pid_, v) in enumerate(zip(posts[:5], views, strict=False)):
        platform = "instagram" if i in (0, 2, 4) else "youtube"
        client.patch(f"/api/posts/{pid_}", json={"posted_url": url[platform].format(i), "views": v // 2})
        client.patch(f"/api/posts/{pid_}", json={"views": v})  # second update: growth is the delta, not the total
    # post 6 stays scheduled -> counts towards the forecast pipeline

    a = client.get("/api/analytics", params={"days": 7}).json()
    t = a["totals"]
    assert t["posted"] == 5 and t["views"] == 113000 and t["median_views"] == 20000 and t["missing_views"] == 0
    assert sum(d["views"] for d in a["daily"]) == 113000  # snapshots summed as deltas, no double counting
    assert abs(sum(d["earned"] for d in a["daily"]) - 113000 / 1000 * 20) < 0.01
    assert sum(d["posts"] for d in a["daily"]) == 5
    assert a["by_platform"][0]["name"] == "instagram" and a["by_platform"][0]["avg_views"] == 28333
    assert a["by_type"][0]["name"] == "Myth-bust" and a["by_type"][0]["posts"] == 2
    assert a["top"][0]["views"] == 50000 and a["score_correlation"] > 0.8
    f = a["forecast"]
    assert f["enough_data"] and f["scheduled_posts"] == 1 and f["from_scheduled"] == 400.0  # 20k median x Rs 20/1k
    assert f["earned_30d"] > f["from_scheduled"]

    assert client.get("/api/analytics", params={"days": 3}).status_code == 400


def test_analytics_needs_login(client):
    assert client.get("/api/analytics").status_code == 401
