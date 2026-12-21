"""
Cutline backend: FastAPI + SQLite + a background worker that runs the Gemini clipping pipeline.

Run locally
  pip install -r requirements.txt
  $env:GEMINI_API_KEY="your-key"        (PowerShell)
  uvicorn server:app --port 8000
  open http://localhost:8000

API
  GET   /api/health                 Gemini key, ffmpeg, model
  POST  /api/projects               upload a video (multipart) → queued for the pipeline
  GET   /api/projects               all projects with clip counts
  GET   /api/projects/{id}          one project, its stage and its clips
  GET   /api/clips?status=review    clips across projects
  PATCH /api/clips/{id}             edit hook, caption, hashtags; approve or discard
  POST  /api/clips/{id}/render      re-render with another caption style / crop
  GET   /api/stats                  numbers for the overview
  GET   /media/{project}/{clip}.mp4 rendered clips
"""

import json
import os
import queue
import shutil
import sqlite3
import threading
import time
import traceback
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import cutline_ai as ai

ROOT = Path(__file__).parent
DATA = Path(os.environ.get("CUTLINE_DATA", ROOT / "data"))
DB = DATA / "cutline.db"
PROJ = DATA / "projects"
PROJ.mkdir(parents=True, exist_ok=True)

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, client TEXT, filename TEXT,
  status TEXT DEFAULT 'queued', stage INTEGER DEFAULT -1, message TEXT, error TEXT,
  duration REAL, options TEXT, model TEXT, created REAL, finished REAL);
CREATE TABLE IF NOT EXISTS clips(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER, key TEXT, start REAL, "end" REAL, duration REAL,
  title TEXT, hook TEXT, type TEXT, quote TEXT, caption TEXT, hashtags TEXT, scores TEXT, score INTEGER, why TEXT,
  status TEXT DEFAULT 'review', style TEXT, crop_x REAL DEFAULT 0.5, rendered INTEGER DEFAULT 0, updated REAL);
"""


def db():
    c = sqlite3.connect(DB, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


with db() as c:
    c.executescript(SCHEMA)
    # a server restart mid-job leaves projects 'running': mark them so the UI can retry
    c.execute("UPDATE projects SET status='failed', error='Server restarted during processing' WHERE status IN ('running','queued')")


def row(r):
    if r is None:
        return None
    d = dict(r)
    for k in ("hashtags", "scores", "options"):
        if k in d and d[k]:
            d[k] = json.loads(d[k])
    return d


# ---------------------------------------------------------------- worker
jobs: "queue.Queue[tuple]" = queue.Queue()


def set_project(pid, **kw):
    with db() as c:
        c.execute(f"UPDATE projects SET {', '.join(f'{k}=?' for k in kw)} WHERE id=?", (*kw.values(), pid))


def run_pipeline(pid):
    with db() as c:
        p = row(c.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone())
    o = p["options"]
    folder = PROJ / str(pid)
    set_project(pid, status="running", stage=0, message="Starting")
    try:
        res = ai.process(folder / p["filename"], folder, clips=o["clips"], lo=o["min"], hi=o["max"],
                         audience=o["audience"], style=o["style"],
                         progress=lambda s, m: set_project(pid, stage=s, message=m))
        now = time.time()
        with db() as c:
            for cl in res["clips"]:
                c.execute("""INSERT INTO clips(project_id,key,start,"end",duration,title,hook,type,quote,caption,hashtags,
                             scores,score,why,style,rendered,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                          (pid, cl["id"], cl["start"], cl["end"], cl["duration"], cl["title"], cl["hook"], cl["type"],
                           cl["quote"], cl["caption"], json.dumps(cl["hashtags"]), json.dumps(cl["scores"]), cl["score"],
                           cl["why"], o["style"], now))
        set_project(pid, status="ready", stage=5, message=f"{len(res['clips'])} clips ready", duration=res["duration"],
                    model=res["model"], finished=now)
    except Exception as e:
        traceback.print_exc()
        set_project(pid, status="failed", error=str(e)[:500])


def rerender(clip_id):
    with db() as c:
        cl = row(c.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone())
        p = row(c.execute("SELECT * FROM projects WHERE id=?", (cl["project_id"],)).fetchone())
    folder = PROJ / str(p["id"])
    data = json.loads((folder / "clips.json").read_text(encoding="utf-8"))
    clip = {"id": cl["key"], "start": cl["start"], "end": cl["end"], "duration": cl["duration"], "hook": cl["hook"]}
    try:
        ai.render(folder / p["filename"], clip, data["transcript"], folder, cl["style"], cl["crop_x"])
        with db() as c:
            c.execute("UPDATE clips SET rendered=1, updated=? WHERE id=?", (time.time(), clip_id))
    except Exception as e:
        traceback.print_exc()
        with db() as c:
            c.execute("UPDATE clips SET rendered=-1 WHERE id=?", (clip_id,))


def worker():
    while True:
        kind, ident = jobs.get()
        try:
            run_pipeline(ident) if kind == "project" else rerender(ident)
        finally:
            jobs.task_done()


threading.Thread(target=worker, daemon=True).start()

# ---------------------------------------------------------------- API
app = FastAPI(title="Cutline API")


@app.get("/api/health")
def health():
    return {"gemini_key": bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")),
            "ffmpeg": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
            "model": ai.DEFAULT_MODEL, "queue": jobs.qsize()}


@app.post("/api/projects")
async def create_project(file: UploadFile = File(...), title: str = Form(""), client: str = Form("Own channel"),
                         clips: int = Form(5), min: int = Form(20), max: int = Form(60),
                         audience: str = Form("Indian viewers watching on their phones"), style: str = Form("bold"),
                         permission: bool = Form(False)):
    if not permission:
        raise HTTPException(400, "Confirm you own this video or have the creator's permission to clip it.")
    if style not in ai.STYLES:
        raise HTTPException(400, f"Unknown style '{style}'.")
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        raise HTTPException(503, "GEMINI_API_KEY is not set on the server.")
    ext = Path(file.filename or "video.mp4").suffix.lower() or ".mp4"
    # note: `min` and `max` are form fields here, so clamp without the builtins
    n_clips = 1 if clips < 1 else 12 if clips > 12 else clips
    lo, hi = (min, max) if min < max else (max, min)
    opts = {"clips": n_clips, "min": lo, "max": hi, "audience": audience, "style": style}
    with db() as c:
        cur = c.execute("INSERT INTO projects(title,client,filename,options,created,message) VALUES(?,?,?,?,?,?)",
                        (title or Path(file.filename or "video").stem, client, f"source{ext}", json.dumps(opts), time.time(), "Queued"))
        pid = cur.lastrowid
    folder = PROJ / str(pid)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"source{ext}", "wb") as f:
        while chunk := await file.read(1024 * 1024):
            f.write(chunk)
    jobs.put(("project", pid))
    return get_project(pid)


@app.get("/api/projects")
def list_projects():
    with db() as c:
        rs = c.execute("""SELECT p.*, COUNT(cl.id) AS n_clips,
                          SUM(cl.status='approved') AS n_approved, SUM(cl.status='review') AS n_review
                          FROM projects p LEFT JOIN clips cl ON cl.project_id=p.id GROUP BY p.id ORDER BY p.id DESC""").fetchall()
    return [row(r) for r in rs]


@app.get("/api/projects/{pid}")
def get_project(pid: int):
    with db() as c:
        p = row(c.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone())
        if not p:
            raise HTTPException(404, "Project not found")
        p["clips"] = [row(r) for r in c.execute("SELECT * FROM clips WHERE project_id=? ORDER BY start", (pid,))]
    return p


@app.post("/api/projects/{pid}/retry")
def retry(pid: int):
    with db() as c:
        c.execute("DELETE FROM clips WHERE project_id=?", (pid,))
    set_project(pid, status="queued", stage=-1, message="Queued", error=None)
    jobs.put(("project", pid))
    return get_project(pid)


@app.get("/api/clips")
def list_clips(status: str | None = None):
    q = "SELECT cl.*, p.title AS project, p.client FROM clips cl JOIN projects p ON p.id=cl.project_id"
    args = ()
    if status:
        q += " WHERE cl.status=?"
        args = (status,)
    with db() as c:
        return [row(r) for r in c.execute(q + " ORDER BY cl.score DESC", args)]


class ClipPatch(BaseModel):
    hook: str | None = None
    caption: str | None = None
    hashtags: list[str] | None = None
    status: str | None = None


@app.patch("/api/clips/{cid}")
def patch_clip(cid: int, body: ClipPatch):
    if body.status and body.status not in ("review", "approved", "discarded"):
        raise HTTPException(400, "status must be review, approved or discarded")
    sets, vals = [], []
    for k, v in body.model_dump(exclude_none=True).items():
        sets.append(f"{k}=?")
        vals.append(json.dumps(v) if k == "hashtags" else v)
    if not sets:
        raise HTTPException(400, "Nothing to change")
    with db() as c:
        c.execute(f"UPDATE clips SET {', '.join(sets)}, updated=? WHERE id=?", (*vals, time.time(), cid))
        r = row(c.execute("SELECT * FROM clips WHERE id=?", (cid,)).fetchone())
    if not r:
        raise HTTPException(404, "Clip not found")
    return r


class RenderIn(BaseModel):
    style: str = "bold"
    crop_x: float = 0.5


@app.post("/api/clips/{cid}/render")
def render_clip(cid: int, body: RenderIn):
    if body.style not in ai.STYLES:
        raise HTTPException(400, "Unknown style")
    with db() as c:
        c.execute("UPDATE clips SET style=?, crop_x=?, rendered=0 WHERE id=?", (body.style, max(0, min(1, body.crop_x)), cid))
    jobs.put(("render", cid))
    return {"queued": True}


@app.get("/api/stats")
def stats():
    with db() as c:
        p = c.execute("""SELECT COUNT(*) n, SUM(status='running' OR status='queued') busy, SUM(status='failed') failed,
                         COALESCE(SUM(duration),0) minutes FROM projects""").fetchone()
        k = c.execute("""SELECT COUNT(*) n, SUM(status='review') review, SUM(status='approved') approved,
                         SUM(status='discarded') discarded, COALESCE(AVG(score),0) avg_score FROM clips""").fetchone()
        types = c.execute("SELECT type, COUNT(*) n, AVG(score) s FROM clips GROUP BY type ORDER BY n DESC").fetchall()
    return {"projects": dict(p), "clips": dict(k), "types": [dict(t) for t in types]}


@app.get("/api/projects/{pid}/transcript")
def transcript(pid: int):
    f = PROJ / str(pid) / "clips.json"
    if not f.is_file():
        raise HTTPException(404, "No transcript yet")
    return {"transcript": json.loads(f.read_text(encoding="utf-8"))["transcript"]}


@app.get("/media/{pid}/{name}")
def media(pid: int, name: str):
    if "/" in name or "\\" in name or not name.endswith(".mp4"):
        raise HTTPException(404)
    f = PROJ / str(pid) / name
    if not f.is_file():
        raise HTTPException(404)
    return FileResponse(f, media_type="video/mp4")


app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")
