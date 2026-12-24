"""Cutline API (FastAPI). Serves the web app too, so the whole product is one Vercel project."""

import re
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

import cutline_ai as ai

from . import analytics, auth, billing, campaigns, db, pipeline, instagram, schedule, storage, youtube
from .config import settings

ROOT = Path(__file__).resolve().parent.parent
app = FastAPI(title="Cutline API", docs_url="/api/docs", openapi_url="/api/openapi.json")
authed = [Depends(auth.require)]
app.include_router(schedule.router)
app.include_router(billing.router)
app.include_router(billing.public)
app.include_router(campaigns.router)
app.include_router(analytics.router)
app.include_router(youtube.router)
app.include_router(youtube.public)
app.include_router(instagram.router)
app.include_router(instagram.public)


@app.exception_handler(db.NotConfigured)
async def not_configured(_, exc):
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.middleware("http")
async def security_headers(request: Request, call_next):
    try:  # lets the Vercel SDK read this request's OIDC token (Blob and Queues authenticate with it)
        from vercel.headers import set_headers
        set_headers(dict(request.headers))
    except Exception:
        pass
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return resp


# ---------------------------------------------------------------- health & auth
@app.get("/api/health")
def health():
    db_ok = False
    if settings.database_url:
        try:
            db.one("SELECT 1 AS ok")
            db_ok = True
        except Exception:
            db_ok = False
    return {"env": settings.env, "database": db_ok, "storage": storage.mode(), "blob_auth": storage.auth_kind(), "gemini_key": settings.gemini_key,
            "password_set": bool(settings.password), "auth_required": settings.auth_required, "model": ai.DEFAULT_MODEL, "youtube": youtube.account() is not None if db_ok else False,
            "max_minutes": settings.max_video_minutes}


class LoginIn(BaseModel):
    password: str = Field(min_length=1, max_length=200)


@app.post("/api/login")
def login(body: LoginIn, request: Request, response: Response):
    if not settings.password:
        raise HTTPException(503, "CUTLINE_PASSWORD is not set on the server.")
    if not auth.check_password(request, body.password):
        raise HTTPException(401, "Wrong password.")
    response.set_cookie(auth.COOKIE, auth.make_session(), max_age=auth.TTL, httponly=True,
                        secure=settings.on_vercel, samesite="lax", path="/")
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


@app.get("/api/me", dependencies=authed)
def me():
    return {"ok": True}


# ---------------------------------------------------------------- uploads
@app.post("/api/uploads/token", dependencies=authed)
async def upload_token(request: Request):
    """Speaks the @vercel/blob client protocol: the browser asks for a token, then uploads straight to Blob."""
    body = await request.json()
    kind = body.get("type")
    if storage.mode() != "blob":
        raise HTTPException(400, "Blob storage is not configured; use the local upload.")
    pathname = str(body.get("payload", {}).get("pathname", ""))
    if not re.fullmatch(r"uploads/[A-Za-z0-9._-]{1,80}", pathname) or ".." in pathname:
        raise HTTPException(400, "Invalid upload path.")
    if kind == "blob.generate-presigned-url" and storage.auth_kind() == "oidc":
        return {"type": kind, "presignedUrlPayload": storage.presigned_upload(pathname)}
    if kind == "blob.generate-client-token" and storage.auth_kind() == "token":
        return {"type": kind, "clientToken": storage.client_upload_token(pathname)}
    raise HTTPException(400, "Unsupported upload event for this Blob store.")


@app.post("/api/uploads/local", dependencies=authed)
def upload_local(file: UploadFile = File(...)):
    if storage.mode() != "local":
        raise HTTPException(400, "Uploads go straight to Blob in production.")
    url, _ = storage.local_save_upload(file.file, file.filename or "video.mp4")
    return {"url": url}


def _allowed_source(url: str) -> bool:
    """Only accept videos from our own Blob store (or local dev files): prevents the server fetching arbitrary URLs."""
    if url.startswith("/files/uploads/") and storage.mode() == "local":
        return ".." not in url
    u = urlparse(url)
    host = storage.public_host()
    return u.scheme == "https" and bool(host) and u.hostname == host and u.path.startswith("/uploads/")


# ---------------------------------------------------------------- projects
class ProjectIn(BaseModel):
    source_url: str = Field(max_length=1000)
    title: str = Field(default="", max_length=200)
    client: str = Field(default="Own channel", max_length=120)
    campaign_id: int | None = None
    clips: int = Field(default=5, ge=1, le=12)
    min: int = Field(default=20, ge=10, le=120)
    max: int = Field(default=60, ge=15, le=180)
    audience: str = Field(default="Indian viewers watching on their phones", max_length=300)
    style: str = "bold"
    permission: bool = False


@app.post("/api/projects", dependencies=authed)
def create_project(body: ProjectIn):
    if not body.permission:
        raise HTTPException(400, "Confirm you own this video or have the creator's permission to clip it.")
    if body.style not in ai.STYLES:
        raise HTTPException(400, f"Unknown style '{body.style}'.")
    if body.min >= body.max:
        raise HTTPException(400, "Minimum length must be below maximum length.")
    if not _allowed_source(body.source_url):
        raise HTTPException(400, "The video must be uploaded through Cutline first.")
    if not settings.gemini_key:
        raise HTTPException(503, "GEMINI_API_KEY is not set on the server.")
    opts = {"clips": body.clips, "min": body.min, "max": body.max, "audience": body.audience, "style": body.style}
    client = body.client.strip() or "Own channel"
    if body.campaign_id is not None:
        ca = db.one("SELECT cl.name FROM campaigns ca JOIN clients cl ON cl.id=ca.client_id WHERE ca.id=%s", (body.campaign_id,))
        if not ca:
            raise HTTPException(404, "Campaign not found")
        client = ca["name"]
    title = body.title.strip() or re.sub(r"[-_]+", " ", Path(urlparse(body.source_url).path).stem)[:80]
    p = db.one("INSERT INTO projects(title, client, campaign_id, source_url, options, message) VALUES (%s,%s,%s,%s,%s,'Queued') RETURNING id",
               (title, client, body.campaign_id, body.source_url, Jsonb(opts)))
    try:
        pipeline.start_project(p["id"])
    except Exception as e:
        db.run("UPDATE projects SET status='failed', error=%s WHERE id=%s", (f"Could not read the video: {str(e)[:300]}", p["id"]))
    return get_project(p["id"])


@app.get("/api/projects", dependencies=authed)
def list_projects():
    return db.all_("""SELECT p.id, p.title, p.client, p.campaign_id, p.status, p.stage, p.message, p.error, p.duration, p.created_at,
                             p.chunks_total, count(c.id) AS n_clips,
                             count(c.id) FILTER (WHERE c.status='review') AS n_review,
                             count(c.id) FILTER (WHERE c.status='approved') AS n_approved
                      FROM projects p LEFT JOIN clips c ON c.project_id=p.id GROUP BY p.id ORDER BY p.id DESC LIMIT 200""")


@app.get("/api/projects/{pid}", dependencies=authed)
def get_project(pid: int):
    p = db.one("SELECT * FROM projects WHERE id=%s", (pid,))
    if not p:
        raise HTTPException(404, "Project not found")
    p["clips"] = db.all_("SELECT * FROM clips WHERE project_id=%s ORDER BY start_s", (pid,))
    return p


@app.post("/api/projects/{pid}/retry", dependencies=authed)
def retry_project(pid: int):
    get_project(pid)
    pipeline.reset_project(pid)
    return get_project(pid)


@app.get("/api/projects/{pid}/transcript", dependencies=authed)
def transcript(pid: int):
    return {"segments": db.all_("SELECT start_s AS start, end_s AS end, speaker, text FROM segments WHERE project_id=%s ORDER BY start_s", (pid,))}


# ---------------------------------------------------------------- clips
@app.get("/api/clips", dependencies=authed)
def list_clips(status: str | None = None, limit: int = 200):
    q = "SELECT c.*, p.title AS project, p.client FROM clips c JOIN projects p ON p.id=c.project_id"
    args: tuple = ()
    if status:
        q += " WHERE c.status=%s"
        args = (status,)
    return db.all_(q + " ORDER BY c.score DESC, c.id DESC LIMIT %s", (*args, min(max(limit, 1), 500)))


class ClipPatch(BaseModel):
    hook: str | None = Field(default=None, max_length=120)
    caption: str | None = Field(default=None, max_length=2200)
    hashtags: list[str] | None = Field(default=None, max_length=10)
    status: str | None = None


@app.patch("/api/clips/{cid}", dependencies=authed)
def patch_clip(cid: int, body: ClipPatch):
    data = body.model_dump(exclude_none=True)
    if "status" in data and data["status"] not in ("review", "approved", "discarded"):
        raise HTTPException(400, "status must be review, approved or discarded")
    if "hashtags" in data:
        data["hashtags"] = Jsonb([re.sub(r"[^\w]", "", h.lstrip("#"))[:40] for h in data["hashtags"] if h.strip()])
    if not data:
        raise HTTPException(400, "Nothing to change")
    cols = ", ".join(f"{k}=%s" for k in data)
    row = db.one(f"UPDATE clips SET {cols}, updated_at=now() WHERE id=%s RETURNING *", (*data.values(), cid))
    if not row:
        raise HTTPException(404, "Clip not found")
    return row


class RenderIn(BaseModel):
    style: str = "bold"
    crop_x: float = Field(default=0.5, ge=0, le=1)


@app.post("/api/clips/{cid}/render", dependencies=authed)
def rerender(cid: int, body: RenderIn):
    if body.style not in ai.STYLES:
        raise HTTPException(400, "Unknown style")
    row = db.one("""UPDATE clips SET style=%s, crop_x=%s, render_status='pending', render_version=render_version+1, updated_at=now()
                    WHERE id=%s RETURNING id, render_version, project_id""", (body.style, body.crop_x, cid))
    if not row:
        raise HTTPException(404, "Clip not found")
    from .jobs import enqueue
    enqueue("render", {"clip_id": cid, "version": row["render_version"]}, key=f"render-{cid}-v{row['render_version']}")
    return {"queued": True, "version": row["render_version"]}


# ---------------------------------------------------------------- overview
@app.get("/api/stats", dependencies=authed)
def stats():
    p = db.one("""SELECT count(*) AS n, count(*) FILTER (WHERE status IN ('queued','running')) AS busy,
                         count(*) FILTER (WHERE status='failed') AS failed, COALESCE(sum(duration),0) AS seconds FROM projects""")
    c = db.one("""SELECT count(*) AS n, count(*) FILTER (WHERE status='review') AS review,
                         count(*) FILTER (WHERE status='approved') AS approved, count(*) FILTER (WHERE status='discarded') AS discarded,
                         COALESCE(avg(score),0) AS avg_score FROM clips""")
    types = db.all_("SELECT type, count(*) AS n, avg(score) AS s FROM clips GROUP BY type ORDER BY n DESC")
    events = db.all_("SELECT at, level, message, project_id FROM events ORDER BY id DESC LIMIT 12")
    return {"projects": p, "clips": c, "types": types, "events": events}


# ---------------------------------------------------------------- local files (development only) and the web app
@app.get("/files/{path:path}")
def local_file(path: str):
    if storage.mode() != "local" or ".." in path:
        raise HTTPException(404)
    f = Path(settings.local_data) / "files" / path
    if not f.is_file():
        raise HTTPException(404)
    return FileResponse(f)


app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="web")
