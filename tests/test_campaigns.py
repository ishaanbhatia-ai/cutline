from datetime import UTC, datetime, timedelta

from psycopg.types.json import Jsonb

from app import db


def login(client):
    assert client.post("/api/login", json={"password": "correct horse"}).status_code == 200


def clip_in(project_id, key):
    return db.one("""INSERT INTO clips(project_id,key,start_s,end_s,duration,hook,score,status,render_status,video_url)
                     VALUES (%s,%s,0,30,30,'Hook',80,'approved','done','https://example.com/v.mp4') RETURNING id""", (project_id, key))["id"]


def test_campaign_earnings_and_budget_cap(client):
    login(client)
    r = client.post("/api/campaigns", json={"client_name": "Zerodha Varsity", "name": "Jan money shorts", "rate_per_1k": 25,
                                            "budget": 1000, "platforms": ["instagram", "youtube"]})
    assert r.status_code == 200, r.text
    ca = r.json()
    assert ca["client"] == "Zerodha Varsity" and ca["earned"] == 0 and ca["rate_per_1k"] == 25
    # same name for the same client is rejected; typing the client name again reuses the client
    assert client.post("/api/campaigns", json={"client_name": "Zerodha Varsity", "name": "Jan money shorts"}).status_code == 409
    ca2 = client.post("/api/campaigns", json={"client_name": "Zerodha Varsity", "name": "Feb"}).json()
    assert ca2["client_id"] == ca["client_id"]
    assert client.post("/api/campaigns", json={"client_name": "X", "name": "Bad", "platforms": ["orkut"]}).status_code == 400
    assert client.post("/api/campaigns", json={"client_name": "X", "name": "Bad", "starts_on": "2027-02-01", "ends_on": "2027-01-01"}).status_code == 400

    pid = db.one("INSERT INTO projects(title, source_url, status, options) VALUES ('Ep 9','x','ready',%s) RETURNING id", (Jsonb({}),))["id"]
    assert client.post(f"/api/projects/{pid}/campaign", json={"campaign_id": ca["id"]}).status_code == 200
    assert client.get(f"/api/projects/{pid}").json()["client"] == "Zerodha Varsity"

    a, b = clip_in(pid, "a"), clip_in(pid, "b")
    when = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    pa = client.post("/api/posts", json={"clip_id": a, "platform": "instagram", "scheduled_at": when}).json()
    pb = client.post("/api/posts", json={"clip_id": b, "platform": "youtube", "scheduled_at": when}).json()
    assert pa["campaign"] == "Jan money shorts"

    # views on a not-yet-posted post don't count
    client.patch(f"/api/posts/{pb['id']}", json={"views": 999999})
    assert client.get(f"/api/campaigns/{ca['id']}").json()["earned"] == 0

    client.patch(f"/api/posts/{pa['id']}", json={"posted_url": "https://www.instagram.com/reel/x/", "views": 12000})
    got = client.get(f"/api/campaigns/{ca['id']}").json()
    assert got["views"] == 12000 and got["earned"] == 300.0 and got["posted"] == 1 and len(got["posts"]) == 2  # 12k views x Rs 25/1k

    client.patch(f"/api/posts/{pb['id']}", json={"posted_url": "https://youtube.com/shorts/y"})
    got = client.get(f"/api/campaigns/{ca['id']}").json()
    assert got["earned"] == 1000.0  # 1.01M views would be Rs 25k, capped at the Rs 1,000 budget

    cl = [c for c in client.get("/api/clients").json() if c["name"] == "Zerodha Varsity"][0]
    assert cl["campaigns"] == 2 and cl["earned"] == 1000.0
    assert client.get("/api/earnings").json()["earned"] >= 1000
    assert client.delete(f"/api/clients/{cl['id']}").status_code == 409  # has campaigns

    # deleting a campaign keeps the project and its clips
    assert client.delete(f"/api/campaigns/{ca2['id']}").status_code == 200
    assert client.delete(f"/api/campaigns/{ca['id']}").status_code == 200
    assert client.get(f"/api/projects/{pid}").json()["campaign_id"] is None
    assert client.delete(f"/api/clients/{cl['id']}").status_code == 200


def test_negative_views_rejected(client):
    login(client)
    assert client.patch("/api/posts/1", json={"views": -5}).status_code == 422


def test_campaigns_need_login(client):
    assert client.get("/api/campaigns").status_code == 401 and client.get("/api/clients").status_code == 401
