def login(client):
    r = client.post("/api/login", json={"password": "correct horse"})
    assert r.status_code == 200


def test_health_is_public(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["database"] is True


def test_routes_need_login(client):
    assert client.get("/api/projects").status_code == 401
    assert client.post("/api/login", json={"password": "wrong"}).status_code == 401


def test_full_pipeline(client, sample_video):
    login(client)
    with open(sample_video, "rb") as f:
        url = client.post("/api/uploads/local", files={"file": ("ep47.mp4", f, "video/mp4")}).json()["url"]

    assert client.post("/api/projects", json={"source_url": url, "permission": False}).status_code == 400
    assert client.post("/api/projects", json={"source_url": "https://evil.example.com/x.mp4", "permission": True}).status_code == 400

    p = client.post("/api/projects", json={"source_url": url, "title": "Ep 47", "clips": 3, "min": 10, "max": 40, "permission": True}).json()
    p = client.get(f"/api/projects/{p['id']}").json()
    assert p["status"] == "ready", p
    assert len(p["clips"]) == 2 and all(c["render_status"] == "done" for c in p["clips"])
    assert any("quote not found" in r["rejected"] for r in p["rejected"])

    clip = p["clips"][0]
    r = client.get(clip["video_url"])
    assert r.status_code == 200 and len(r.content) > 10_000

    r = client.patch(f"/api/clips/{clip['id']}", json={"hook": "New hook", "hashtags": ["#a", "b c"], "status": "approved"})
    assert r.json()["status"] == "approved" and r.json()["hashtags"] == ["a", "bc"]

    r = client.post(f"/api/clips/{clip['id']}/render", json={"style": "neon", "crop_x": 0.2}).json()
    assert r["version"] == 2
    again = [c for c in client.get(f"/api/projects/{p['id']}").json()["clips"] if c["id"] == clip["id"]][0]
    assert again["render_status"] == "done" and "-v2" in again["video_url"]

    s = client.get("/api/stats").json()
    assert s["clips"]["approved"] >= 1 and s["projects"]["n"] >= 1

    assert client.get(f"/api/projects/{p['id']}/transcript").json()["segments"]


def test_retry_is_idempotent(client, sample_video):
    login(client)
    with open(sample_video, "rb") as f:
        url = client.post("/api/uploads/local", files={"file": ("ep48.mp4", f, "video/mp4")}).json()["url"]
    p = client.post("/api/projects", json={"source_url": url, "clips": 2, "min": 10, "max": 40, "permission": True}).json()
    client.post(f"/api/projects/{p['id']}/retry")
    p2 = client.get(f"/api/projects/{p['id']}").json()
    assert p2["status"] == "ready" and len(p2["clips"]) == 2
