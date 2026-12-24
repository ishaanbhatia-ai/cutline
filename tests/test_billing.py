from datetime import UTC, datetime

from psycopg.types.json import Jsonb

from app import db


def login(client):
    assert client.post("/api/login", json={"password": "correct horse"}).status_code == 200


def setup_campaign(client, name, rate, budget=None):
    ca = client.post("/api/campaigns", json={"client_name": f"Bill Co {name}", "name": name, "rate_per_1k": rate, "budget": budget}).json()
    pid = db.one("INSERT INTO projects(title, source_url, status, options, campaign_id) VALUES ('B','x','ready',%s,%s) RETURNING id", (Jsonb({}), ca["id"]))["id"]
    return ca, pid


def posted(pid, views, key):
    cid = db.one("""INSERT INTO clips(project_id,key,start_s,end_s,duration,hook,score,status,render_status,video_url)
                    VALUES (%s,%s,0,30,30,'H',80,'approved','done','https://x/v.mp4') RETURNING id""", (pid, key))["id"]
    return db.one("INSERT INTO posts(clip_id, platform, scheduled_at, status, posted_at, views) VALUES (%s,'instagram',now(),'posted',now(),%s) RETURNING id",
                  (cid, views))["id"]


def settings(client, **kw):
    body = {"business_name": "Ishaan Clips", "address": "Mumbai", "email": "x@example.com", "payment_details": "UPI: ishaan@upi", "tax_rate": 0, **kw}
    assert client.put("/api/billing/settings", json=body).status_code == 200


def test_invoice_bills_only_new_views_and_respects_budget(client):
    login(client)
    tag = str(datetime.now(UTC).timestamp())
    ca, pid = setup_campaign(client, "Jan " + tag, rate=25, budget=1000)
    p1 = posted(pid, 20000, "a")
    cid = ca["client_id"]
    assert client.post("/api/invoices", json={"client_id": cid}).status_code == 409  # business details missing
    settings(client)

    pv = client.post("/api/invoices/preview", json={"client_id": cid}).json()
    assert pv["total"] == 500.0 and "20,000 new views" in pv["lines"][0]["description"]  # 20k x 25/1k
    inv = client.post("/api/invoices", json={"client_id": cid, "extra": [{"description": "Thumbnail design", "amount": 300}]}).json()
    assert inv["total"] == 800.0 and inv["number"].startswith("CL-") and inv["status"] == "draft"
    # nothing new to bill now
    assert client.post("/api/invoices", json={"client_id": cid}).status_code == 409

    # views grow 20k -> 50k: only the 30k new views are billed, capped at the budget left (1000 - 500 = 500)
    db.run("UPDATE posts SET views=50000 WHERE id=%s", (p1,))
    pv = client.post("/api/invoices/preview", json={"client_id": cid}).json()
    assert pv["total"] == 500.0 and "capped at remaining budget" in pv["lines"][0]["description"]
    inv2 = client.post("/api/invoices", json={"client_id": cid}).json()
    assert int(inv2["number"][-4:]) == int(inv["number"][-4:]) + 1

    # voiding the second returns its views; the budget left opens up again
    client.patch(f"/api/invoices/{inv2['id']}", json={"status": "void"})
    assert db.one("SELECT billed_views FROM posts WHERE id=%s", (p1,))["billed_views"] == 20000
    assert client.post("/api/invoices/preview", json={"client_id": cid}).json()["total"] == 500.0
    assert client.patch(f"/api/invoices/{inv2['id']}", json={"status": "paid"}).status_code == 409  # void is final


def test_tax_status_and_public_page(client):
    login(client)
    tag = str(datetime.now(UTC).timestamp())
    ca, pid = setup_campaign(client, "Tax " + tag, rate=10)
    posted(pid, 12345, "t")
    settings(client, tax_rate=18, tax_label="GST")
    inv = client.post("/api/invoices", json={"client_id": ca["client_id"], "note": "Dec work"}).json()
    assert inv["subtotal"] == 123.45 and inv["tax"] == 22.22 and inv["total"] == 145.67
    tok = inv["share_token"]
    client.cookies.clear()
    assert client.get(f"/i/{tok}").status_code == 404  # drafts aren't shared
    login(client)
    client.patch(f"/api/invoices/{inv['id']}", json={"status": "sent"})
    client.cookies.clear()
    page = client.get(f"/i/{tok}")
    assert page.status_code == 200 and "Ishaan Clips" in page.text and "UPI: ishaan@upi" in page.text and "GST (18%)" in page.text and "145.67" in page.text
    assert page.headers["x-robots-tag"] == "noindex"
    assert client.get("/i/not-a-real-token").status_code == 404
    login(client)
    client.patch(f"/api/invoices/{inv['id']}", json={"status": "paid"})
    lst = client.get("/api/invoices").json()
    assert any(i["id"] == inv["id"] and i["status"] == "paid" and i["paid_on"] for i in lst["invoices"]) and lst["paid_this_month"] >= 145.67
    assert "PAID" in client.get(f"/i/{tok}").text


def test_escaping_and_auth(client):
    login(client)
    tag = str(datetime.now(UTC).timestamp())
    ca, pid = setup_campaign(client, "<script>x</script>" + tag, rate=10)
    posted(pid, 1000, "e")
    settings(client, business_name="<b>Evil</b>")
    inv = client.post("/api/invoices", json={"client_id": ca["client_id"]}).json()
    client.patch(f"/api/invoices/{inv['id']}", json={"status": "sent"})
    text = client.get(f"/i/{inv['share_token']}").text
    assert "<script>x" not in text and "&lt;script&gt;" in text and "&lt;b&gt;Evil" in text
    client.cookies.clear()
    assert client.get("/api/invoices").status_code == 401 and client.get("/api/billing/settings").status_code == 401
