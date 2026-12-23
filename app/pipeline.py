"""
Job handlers. Each one is idempotent (safe to run twice: queues deliver at least once) and
small enough to finish inside one serverless invocation (< 300 s on Vercel Hobby).

  start_project ─▶ transcribe ×N chunks (parallel) ─▶ moments ─▶ render ×M clips (parallel) ─▶ ready
"""

import math
import shutil
import tempfile
from pathlib import Path

from psycopg.types.json import Jsonb

import cutline_ai as ai

from . import db
from .config import settings
from .jobs import enqueue
from .storage import ffmpeg_source, put_file

STAGES = ["Prepare", "Transcribe", "Find moments", "Rank & check", "Render", "Ready"]


def _project(pid):
    p = db.one("SELECT * FROM projects WHERE id=%s", (pid,))
    if not p:
        raise LookupError(f"project {pid} not found")
    return p


def _set(pid, **kw):
    cols = ", ".join(f"{k}=%s" for k in kw)
    db.run(f"UPDATE projects SET {cols} WHERE id=%s", (*kw.values(), pid))


def _tmp(name):
    d = Path(tempfile.gettempdir()) / "cutline" / name
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------- 0. start (runs inside the API request)
def start_project(pid):
    p = _project(pid)
    src = ffmpeg_source(p["source_url"])
    total = ai.duration(src)
    if total > settings.max_video_minutes * 60:
        _set(pid, status="failed", error=f"Video is {total / 60:.0f} min; the limit is {settings.max_video_minutes} min.")
        return
    n = max(1, math.ceil(total / ai.CHUNK_SECONDS))
    with db.conn() as c, c.transaction():
        c.execute("DELETE FROM chunks WHERE project_id=%s", (pid,))
        for i in range(n):
            c.execute("INSERT INTO chunks(project_id, idx) VALUES (%s,%s)", (pid, i))
        c.execute("UPDATE projects SET duration=%s, chunks_total=%s, status='running', stage=1, model=%s, message=%s, error=NULL WHERE id=%s",
                  (total, n, ai.DEFAULT_MODEL, f"Transcribing {n} chunk(s)", pid))
    db.log(pid, "info", f"Started: {total / 60:.1f} min, {n} chunk(s)")
    for i in range(n):
        enqueue("transcribe", {"project_id": pid, "idx": i}, key=f"transcribe-{pid}-{i}-{p['created_at'].timestamp():.0f}")


# ---------------------------------------------------------------- 1. transcribe one chunk
def transcribe(payload):
    pid, idx = payload["project_id"], payload["idx"]
    chunk = db.one("SELECT status FROM chunks WHERE project_id=%s AND idx=%s", (pid, idx))
    if not chunk:
        return  # project was retried or deleted; stale message
    if chunk["status"] != "done":
        p = _project(pid)
        work = _tmp(f"p{pid}-c{idx}")
        try:
            audio = ai.extract_audio(ffmpeg_source(p["source_url"]), idx * ai.CHUNK_SECONDS, ai.CHUNK_SECONDS, work / "a.mp3")
            from google import genai
            lang, segs = ai.transcribe_chunk(genai.Client(), p["model"] or ai.DEFAULT_MODEL, audio, idx * ai.CHUNK_SECONDS)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        with db.conn() as c, c.transaction():
            c.execute("DELETE FROM segments WHERE project_id=%s AND chunk=%s", (pid, idx))
            for s in segs:
                c.execute("INSERT INTO segments(project_id, chunk, start_s, end_s, speaker, text) VALUES (%s,%s,%s,%s,%s,%s)",
                          (pid, idx, s["start"], s["end"], s["speaker"], s["text"]))
            c.execute("UPDATE chunks SET status='done' WHERE project_id=%s AND idx=%s", (pid, idx))
            c.execute("UPDATE projects SET language=COALESCE(language, %s) WHERE id=%s", (lang, pid))
    _advance_after_transcribe(pid)


def _advance_after_transcribe(pid):
    r = db.one("""SELECT p.chunks_total, p.created_at, count(c.*) FILTER (WHERE c.status='done') AS done
                  FROM projects p LEFT JOIN chunks c ON c.project_id=p.id WHERE p.id=%s GROUP BY p.id""", (pid,))
    if not r:
        return
    _set(pid, message=f"Transcribed {r['done']} of {r['chunks_total']} chunk(s)")
    if r["done"] == r["chunks_total"]:
        _set(pid, stage=2, message="Finding moments")
        enqueue("moments", {"project_id": pid}, key=f"moments-{pid}-{r['created_at'].timestamp():.0f}")


# ---------------------------------------------------------------- 2+3. find, rank and check moments
def moments(payload):
    pid = payload["project_id"]
    p = _project(pid)
    existing = db.all_("SELECT id, render_version FROM clips WHERE project_id=%s AND render_status='pending'", (pid,))
    if db.one("SELECT 1 FROM clips WHERE project_id=%s LIMIT 1", (pid,)):
        for c in existing:  # a redelivery after clips were saved: just make sure renders are queued
            enqueue("render", {"clip_id": c["id"], "version": c["render_version"]}, key=f"render-{c['id']}-v{c['render_version']}")
        return
    segs = db.all_("SELECT start_s AS start, end_s AS end, speaker, text FROM segments WHERE project_id=%s ORDER BY start_s", (pid,))
    if not segs:
        _set(pid, status="failed", error="No speech found in this video.")
        return
    o = p["options"]
    transcript = {"language": p["language"] or "", "segments": segs}
    from google import genai
    kept, rejected = ai.find_moments(genai.Client(), p["model"] or ai.DEFAULT_MODEL, transcript, o["clips"], o["min"], o["max"],
                                     o["audience"], p["duration"])
    _set(pid, stage=3, message=f"Kept {len(kept)} clips, rejected {len(rejected)}", rejected=Jsonb(rejected))
    if not kept:
        _set(pid, status="failed", error="No moments passed the checks (length, overlap, quote grounding).")
        return
    with db.conn() as c, c.transaction():
        for k in kept:
            c.execute("""INSERT INTO clips(project_id, key, start_s, end_s, duration, title, hook, type, quote, caption, why,
                         hashtags, scores, score, style) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                         ON CONFLICT (project_id, key) DO NOTHING""",
                      (pid, k["id"], k["start"], k["end"], k["duration"], k["title"], k["hook"], k["type"], k["quote"],
                       k["caption"], k["why"], Jsonb(k["hashtags"]), Jsonb(k["scores"]), k["score"], o["style"]))
    _set(pid, stage=4, message=f"Rendering {len(kept)} clips")
    db.log(pid, "info", f"Found {len(kept)} clips ({len(rejected)} rejected by checks)")
    for c in db.all_("SELECT id, render_version FROM clips WHERE project_id=%s", (pid,)):
        enqueue("render", {"clip_id": c["id"], "version": c["render_version"]}, key=f"render-{c['id']}-v{c['render_version']}")


# ---------------------------------------------------------------- 4. render one clip
def render(payload):
    cid, version = payload["clip_id"], payload["version"]
    cl = db.one("SELECT * FROM clips WHERE id=%s", (cid,))
    if not cl or cl["render_version"] != version or cl["render_status"] == "done":
        return  # deleted, superseded by a newer re-render, or already done
    p = _project(cl["project_id"])
    segs = db.all_("""SELECT start_s AS start, end_s AS end, speaker, text FROM segments
                      WHERE project_id=%s AND end_s > %s AND start_s < %s ORDER BY start_s""",
                   (p["id"], cl["start_s"], cl["end_s"]))
    work = _tmp(f"r{cid}-v{version}")
    try:
        clip = {"id": cl["key"], "start": cl["start_s"], "end": cl["end_s"], "duration": cl["duration"], "hook": cl["hook"]}
        out = ai.render(ffmpeg_source(p["source_url"]), clip, segs, work, cl["style"], cl["crop_x"])
        url = put_file(out, f"projects/{p['id']}/{cl['key']}-v{version}.mp4", "video/mp4")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    db.run("UPDATE clips SET video_url=%s, render_status='done', updated_at=now() WHERE id=%s AND render_version=%s", (url, cid, version))
    _finish_if_done(p["id"])


def _finish_if_done(pid):
    r = db.one("""SELECT count(*) FILTER (WHERE render_status='pending') AS pending,
                         count(*) FILTER (WHERE render_status='done') AS done, count(*) AS n FROM clips WHERE project_id=%s""", (pid,))
    if r and r["n"] and not r["pending"]:
        db.run("UPDATE projects SET status='ready', stage=5, message=%s, finished_at=COALESCE(finished_at, now()) WHERE id=%s",
               (f"{r['done']} of {r['n']} clips ready", pid))
        db.log(pid, "ok", f"{r['done']} clips ready for review")


# ---------------------------------------------------------------- failure policy
HANDLERS = {"transcribe": transcribe, "moments": moments, "render": render}


def execute(kind, payload, attempt):
    """Run a job. Raise to retry; after the last attempt, record the failure and stop retrying."""
    if kind == "publish":
        from . import instagram, youtube
        mod = instagram if payload.get("platform") == "instagram" else youtube
        try:
            mod.publish(payload)
        except (youtube.PermanentError, instagram.PermanentError):
            return  # error already stored on the post; retrying won't help
        except Exception as e:
            if attempt < settings.max_attempts:
                raise
            db.run("UPDATE posts SET publish_error=%s WHERE id=%s", (f"Upload failed after {attempt} tries: {str(e)[:200]}", payload.get("post_id")))
        return
    try:
        HANDLERS[kind](payload)
    except Exception as e:
        db.log(payload.get("project_id"), "warn", f"{kind} attempt {attempt} failed: {type(e).__name__}: {str(e)[:200]}")
        if attempt < settings.max_attempts:
            raise
        _record_failure(kind, payload, e)


def _record_failure(kind, payload, e):
    msg = f"{kind} failed after {settings.max_attempts} attempts: {str(e)[:300]}"
    if kind == "render":
        cl = db.one("SELECT project_id FROM clips WHERE id=%s", (payload["clip_id"],))
        db.run("UPDATE clips SET render_status='failed' WHERE id=%s AND render_version=%s", (payload["clip_id"], payload["version"]))
        if cl:
            db.log(cl["project_id"], "error", msg)
            _finish_if_done(cl["project_id"])
        return
    pid = payload["project_id"]
    if kind == "transcribe":
        db.run("UPDATE chunks SET status='failed' WHERE project_id=%s AND idx=%s", (pid, payload["idx"]))
    _set(pid, status="failed", error=msg)
    db.log(pid, "error", msg)


def reset_project(pid):
    with db.conn() as c, c.transaction():
        c.execute("DELETE FROM clips WHERE project_id=%s", (pid,))
        c.execute("DELETE FROM segments WHERE project_id=%s", (pid,))
        c.execute("DELETE FROM chunks WHERE project_id=%s", (pid,))
        c.execute("UPDATE projects SET status='queued', stage=0, message='Queued', error=NULL, language=NULL, rejected=NULL, created_at=now() WHERE id=%s", (pid,))
    start_project(pid)
