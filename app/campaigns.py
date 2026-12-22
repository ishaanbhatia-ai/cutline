"""Clients and campaigns: who you clip for, what they pay per 1,000 views, and what each campaign has earned.

Earnings = views on posted clips / 1000 x the campaign's rate, capped at the campaign budget.
Views are entered on each post for now; platform analytics will fill them automatically later.
"""

from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from . import auth, db
from .schedule import PLATFORMS

router = APIRouter(prefix="/api", dependencies=[Depends(auth.require)])

# per-campaign totals; earned is capped at budget
STATS = """
WITH s AS (
  SELECT pr.campaign_id,
         count(DISTINCT pr.id) AS projects,
         count(DISTINCT c.id) AS clips,
         count(DISTINCT c.id) FILTER (WHERE c.status='approved') AS approved,
         count(DISTINCT po.id) FILTER (WHERE po.status='scheduled') AS scheduled,
         count(DISTINCT po.id) FILTER (WHERE po.status='posted') AS posted,
         COALESCE(sum(po.views) FILTER (WHERE po.status='posted'), 0) AS views
  FROM projects pr LEFT JOIN clips c ON c.project_id=pr.id LEFT JOIN posts po ON po.clip_id=c.id
  WHERE pr.campaign_id IS NOT NULL GROUP BY pr.campaign_id)
SELECT ca.*, cl.name AS client,
       COALESCE(s.projects,0) AS projects, COALESCE(s.clips,0) AS clips, COALESCE(s.approved,0) AS approved,
       COALESCE(s.scheduled,0) AS scheduled, COALESCE(s.posted,0) AS posted, COALESCE(s.views,0) AS views,
       round(LEAST(COALESCE(s.views,0) / 1000.0 * ca.rate_per_1k, COALESCE(ca.budget, 'Infinity'::numeric)), 2) AS earned
FROM campaigns ca JOIN clients cl ON cl.id=ca.client_id LEFT JOIN s ON s.campaign_id=ca.id
"""


def _num(row):
    """JSON-friendly numbers (NUMERIC comes back as Decimal)."""
    if row:
        for k in ("rate_per_1k", "budget", "earned"):
            if row.get(k) is not None:
                row[k] = float(row[k])
    return row


# ---------------------------------------------------------------- clients
class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    contact: str | None = Field(default=None, max_length=200)
    notes: str | None = Field(default=None, max_length=2000)


@router.get("/clients")
def clients():
    rows = db.all_("""SELECT cl.*, count(ca.id) AS campaigns,
                        count(ca.id) FILTER (WHERE ca.status='active') AS active
                      FROM clients cl LEFT JOIN campaigns ca ON ca.client_id=cl.id GROUP BY cl.id ORDER BY cl.name""")
    earned = {r["client_id"]: float(r["e"]) for r in db.all_(f"SELECT client_id, sum(earned) AS e FROM ({STATS}) x GROUP BY client_id")}
    for r in rows:
        r["earned"] = earned.get(r["id"], 0.0)
    return rows


@router.post("/clients")
def create_client(body: ClientIn):
    row = db.one("INSERT INTO clients(name, contact, notes) VALUES (%s,%s,%s) ON CONFLICT (name) DO NOTHING RETURNING *",
                 (body.name.strip(), body.contact, body.notes))
    if not row:
        raise HTTPException(409, "A client with that name already exists")
    return row


@router.patch("/clients/{cid}")
def patch_client(cid: int, body: ClientIn):
    try:
        row = db.one("UPDATE clients SET name=%s, contact=%s, notes=%s WHERE id=%s RETURNING *", (body.name.strip(), body.contact, body.notes, cid))
    except Exception as e:
        raise HTTPException(409, "A client with that name already exists") from e
    if not row:
        raise HTTPException(404, "Client not found")
    return row


@router.delete("/clients/{cid}")
def delete_client(cid: int):
    if db.one("SELECT 1 FROM campaigns WHERE client_id=%s LIMIT 1", (cid,)):
        raise HTTPException(409, "This client has campaigns. Delete or move those first.")
    if not db.one("DELETE FROM clients WHERE id=%s RETURNING id", (cid,)):
        raise HTTPException(404, "Client not found")
    return {"deleted": cid}


# ---------------------------------------------------------------- campaigns
class CampaignIn(BaseModel):
    client_id: int | None = None
    client_name: str | None = Field(default=None, max_length=120)  # creates the client if it doesn't exist
    name: str = Field(min_length=1, max_length=120)
    rate_per_1k: float = Field(default=0, ge=0, le=100000)
    budget: float | None = Field(default=None, ge=0, le=1e9)
    platforms: list[str] = Field(default=[], max_length=5)
    brief: str | None = Field(default=None, max_length=4000)
    starts_on: date | None = None
    ends_on: date | None = None
    status: str = "active"


def _validate(body):
    if body.status not in ("active", "paused", "done"):
        raise HTTPException(400, "status must be active, paused or done")
    bad = [p for p in body.platforms if p not in PLATFORMS]
    if bad:
        raise HTTPException(400, f"Unknown platform: {bad[0]}")
    if body.starts_on and body.ends_on and body.ends_on < body.starts_on:
        raise HTTPException(400, "End date is before the start date")


def _client_id(body) -> int:
    if body.client_id:
        if not db.one("SELECT 1 FROM clients WHERE id=%s", (body.client_id,)):
            raise HTTPException(404, "Client not found")
        return body.client_id
    name = (body.client_name or "").strip()
    if not name:
        raise HTTPException(400, "Choose a client or type a new client name")
    return db.one("""INSERT INTO clients(name) VALUES (%s) ON CONFLICT (name) DO UPDATE SET name=EXCLUDED.name RETURNING id""", (name,))["id"]


@router.get("/campaigns")
def campaigns(status: str | None = None):
    q, args = STATS, ()
    if status:
        q, args = STATS + " WHERE ca.status=%s", (status,)
    return [_num(r) for r in db.all_(q + " ORDER BY ca.status='active' DESC, ca.created_at DESC", args)]


@router.get("/campaigns/{cid}")
def campaign(cid: int):
    row = _num(db.one(STATS + " WHERE ca.id=%s", (cid,)))
    if not row:
        raise HTTPException(404, "Campaign not found")
    row["projects_list"] = db.all_("SELECT id, title, status, duration, created_at FROM projects WHERE campaign_id=%s ORDER BY id DESC", (cid,))
    row["posts"] = db.all_("""SELECT po.id, po.platform, po.status, po.scheduled_at, po.posted_url, po.views, c.hook, c.video_url
                              FROM posts po JOIN clips c ON c.id=po.clip_id JOIN projects pr ON pr.id=c.project_id
                              WHERE pr.campaign_id=%s ORDER BY po.scheduled_at DESC""", (cid,))
    return row


@router.post("/campaigns")
def create_campaign(body: CampaignIn):
    _validate(body)
    client_id = _client_id(body)
    row = db.one("""INSERT INTO campaigns(client_id, name, rate_per_1k, budget, platforms, brief, starts_on, ends_on, status)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (client_id, name) DO NOTHING RETURNING id""",
                 (client_id, body.name.strip(), body.rate_per_1k, body.budget, Jsonb(body.platforms), body.brief,
                  body.starts_on, body.ends_on, body.status))
    if not row:
        raise HTTPException(409, "This client already has a campaign with that name")
    return campaign(row["id"])


@router.patch("/campaigns/{cid}")
def patch_campaign(cid: int, body: CampaignIn):
    _validate(body)
    client_id = _client_id(body)
    try:
        row = db.one("""UPDATE campaigns SET client_id=%s, name=%s, rate_per_1k=%s, budget=%s, platforms=%s, brief=%s,
                          starts_on=%s, ends_on=%s, status=%s WHERE id=%s RETURNING id""",
                     (client_id, body.name.strip(), body.rate_per_1k, body.budget, Jsonb(body.platforms), body.brief,
                      body.starts_on, body.ends_on, body.status, cid))
    except Exception as e:
        raise HTTPException(409, "This client already has a campaign with that name") from e
    if not row:
        raise HTTPException(404, "Campaign not found")
    db.run("UPDATE projects SET client=(SELECT name FROM clients WHERE id=%s) WHERE campaign_id=%s", (client_id, cid))
    return campaign(cid)


@router.delete("/campaigns/{cid}")
def delete_campaign(cid: int):
    if not db.one("DELETE FROM campaigns WHERE id=%s RETURNING id", (cid,)):
        raise HTTPException(404, "Campaign not found")
    return {"deleted": cid}  # projects keep their clips; campaign_id becomes NULL


class AssignIn(BaseModel):
    campaign_id: int | None = None


@router.post("/projects/{pid}/campaign")
def assign(pid: int, body: AssignIn):
    if body.campaign_id is None:
        row = db.one("UPDATE projects SET campaign_id=NULL WHERE id=%s RETURNING id", (pid,))
    else:
        ca = db.one("SELECT ca.id, cl.name FROM campaigns ca JOIN clients cl ON cl.id=ca.client_id WHERE ca.id=%s", (body.campaign_id,))
        if not ca:
            raise HTTPException(404, "Campaign not found")
        row = db.one("UPDATE projects SET campaign_id=%s, client=%s WHERE id=%s RETURNING id", (ca["id"], ca["name"], pid))
    if not row:
        raise HTTPException(404, "Project not found")
    return {"project_id": pid, "campaign_id": body.campaign_id}


@router.get("/earnings")
def earnings():
    tot = db.one(f"""SELECT COALESCE(sum(earned),0) AS earned, COALESCE(sum(views),0) AS views, COALESCE(sum(posted),0) AS posted,
                            count(*) FILTER (WHERE status='active') AS active FROM ({STATS}) x""")
    return {k: float(v) for k, v in tot.items()}
