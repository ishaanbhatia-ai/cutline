from datetime import UTC, datetime, timedelta

from psycopg.types.json import Jsonb

from app import db


def login(client):
    assert client.post("/api/login", json={"password": "correct horse"}).status_code == 200


def make_clips(n, status="approved"):
    pid = db.one("INSERT INTO projects(title, source_url, status, options) VALUES ('Sched test','x','ready',%s) RETURNING id", (Jsonb({}),))["id"]
    ids = []
    for i in range(n):
        ids.append(db.one("""INSERT INTO clips(project_id,key,start_s,end_s,duration,hook,caption,score,status,render_status,video_url)
                             VALUES (%s,%s,0,30,30,%s,'cap',%s,%s,'done','https://example.com/v.mp4') RETURNING id""",
                          (pid, f"k{i}", f"Hook {i}", 90 - i, status))["id"])
    return ids


def iso(dt):
    return dt.isoformat()


def test_schedule_lifecycle(client):
    login(client)
    approved, = make_clips(1)
    review, = make_clips(1, status="review")
    when = datetime.now(UTC) + timedelta(days=1)

    assert client.post("/api/posts", json={"clip_id": review, "platform": "instagram", "scheduled_at": iso(when)}).status_code == 409
    assert client.post("/api/posts", json={"clip_id": approved, "platform": "myspace", "scheduled_at": iso(when)}).status_code == 400
    assert client.post("/api/posts", json={"clip_id": approved, "platform": "instagram", "scheduled_at": "2030-01-01T10:00:00"}).status_code == 400

    p = client.post("/api/posts", json={"clip_id": approved, "platform": "instagram", "scheduled_at": iso(when)}).json()
    assert p["status"] == "scheduled" and p["due"] is False and p["hook"] == "Hook 0"
    # same clip + platform again just reschedules (no duplicate)
    p2 = client.post("/api/posts", json={"clip_id": approved, "platform": "instagram", "scheduled_at": iso(when + timedelta(hours=2))}).json()
    assert p2["id"] == p["id"]

    # move it into the past: it becomes due
    r = client.patch(f"/api/posts/{p['id']}", json={"scheduled_at": iso(datetime.now(UTC) - timedelta(minutes=5))}).json()
    assert r["due"] is True
    assert client.get("/api/posts/summary").json()["due"] >= 1

    # wrong-platform link is rejected, right one marks it posted
    assert client.patch(f"/api/posts/{p['id']}", json={"posted_url": "https://youtube.com/shorts/abc"}).status_code == 400
    assert client.patch(f"/api/posts/{p['id']}", json={"posted_url": "javascript:alert(1)"}).status_code == 400
    r = client.patch(f"/api/posts/{p['id']}", json={"posted_url": "https://www.instagram.com/reel/abc/"}).json()
    assert r["status"] == "posted" and r["posted_at"] and r["due"] is False

    # posted posts can't be deleted or re-scheduled over
    assert client.delete(f"/api/posts/{p['id']}").status_code == 409
    assert client.post("/api/posts", json={"clip_id": approved, "platform": "instagram", "scheduled_at": iso(when)}).status_code == 409

    in_range = client.get("/api/posts", params={"start": iso(datetime.now(UTC) - timedelta(days=1)), "end": iso(datetime.now(UTC) + timedelta(days=2))}).json()
    assert any(x["id"] == p["id"] for x in in_range)
    assert client.get("/api/posts", params={"start": "2020-01-01T00:00:00Z", "end": "2021-01-01T00:00:00Z"}).status_code == 400


def test_autofill_spreads_best_clips_first(client):
    login(client)
    db.run("DELETE FROM posts")
    db.run("UPDATE clips SET status='discarded'")
    ids = make_clips(3)
    body = {"platforms": ["youtube"], "days": 7, "per_day": 1, "times": ["19:00"], "tz_offset_minutes": 330}

    dry = client.post("/api/posts/autofill", json={**body, "dry_run": True}).json()
    assert dry["planned"] == 3 and client.get("/api/posts/summary").json()["upcoming"] == 0
    assert [p["clip_id"] for p in dry["plan"]] == ids  # highest score first
    times = [datetime.fromisoformat(p["scheduled_at"]) for p in dry["plan"]]
    assert times == sorted(times) and len(set(t.date() for t in times)) == 3
    assert all((t + timedelta(minutes=330)).strftime("%H:%M") == "19:00" for t in times)  # 7 pm IST

    assert client.post("/api/posts/autofill", json=body).json()["planned"] == 3
    assert client.post("/api/posts/autofill", json=body).json()["planned"] == 0  # idempotent: nothing left
    assert client.post("/api/posts/autofill", json={**body, "times": ["25:99"]}).status_code == 400


def test_posts_need_login(client):
    assert client.get("/api/posts").status_code == 401
