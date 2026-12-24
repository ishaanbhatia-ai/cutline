# Cutline — AI clipping studio

Upload a long video (podcast, talk, class). Gemini transcribes it, picks the strongest self-contained
moments and writes hooks and captions; Cutline renders 9:16 clips with word-by-word captions. A person
reviews, edits and approves every clip before it is posted.

Runs entirely on Vercel's free tier: FastAPI on Vercel Functions, Vercel Queues for background jobs,
Vercel Blob for video files, Neon Postgres for state.

## Architecture

```
Browser ──(1) token──▶ FastAPI /api/uploads/token ──signs──▶ one-hour, one-file upload token
   │
   └──(2) video, direct──▶ Vercel Blob  (no 4.5 MB function body limit; up to 2 GB)
   │
   └──(3) POST /api/projects ──▶ FastAPI ── probes length with ffmpeg over HTTP, writes Postgres
                                     │
                                     ▼  Vercel Queues (at-least-once, retries, backoff, per-topic concurrency)
             cutline-transcribe ×N chunks ──▶ cutline-moments ──▶ cutline-render ×M clips
             ffmpeg seeks the Blob URL,      Gemini picks          ffmpeg cuts 9:16 + captions,
             Gemini transcribes 10 min       moments; code ranks   uploads the MP4 to Blob
             of audio                        and checks them
                                     │
                                     ▼
                              Postgres (Neon): projects · chunks · segments · clips · events
```

Design choices

| Concern | How it is handled |
| --- | --- |
| Function time limit (300 s on Hobby) | Work is split into small jobs: one per 10-minute audio chunk, one per clip. No job processes the whole video. |
| Large uploads | Browser uploads straight to Blob with a server-signed presigned URL (OIDC stores) or client token (token stores), same protocol as `@vercel/blob`. |
| Duplicate deliveries | Every job is idempotent: chunk status, `UNIQUE(project_id, key)` on clips, `render_version` on re-renders, idempotency keys on every send. |
| Failures | Exponential backoff (20 s → 5 min), 4 attempts, then the chunk / clip / project is marked failed with the reason, visible in the UI. |
| Fan-in | When the last chunk finishes, a single `moments` job is queued (idempotency key per project run). Renders finish the project when none are pending. |
| Hallucinations | Each clip must quote a sentence that is actually in its time range of the transcript, or it is rejected. Clips snap to sentence boundaries, overlaps are dropped. |
| Gemini rate limits | `max_concurrency=2` on Gemini topics, retries with backoff. |
| SSRF | The API only accepts source URLs from this project's own Blob store under `uploads/`. |
| Auth | One workspace password, HMAC-signed HttpOnly session cookie, 10 failed logins per IP per 15 min. |
| ffmpeg on serverless | Static ffmpeg from `imageio-ffmpeg`; captions use a bundled font (serverless has no system fonts). |
| Observability | Structured JSON log lines (Vercel runtime logs) and an `events` table shown in the app. |
| Quality gates | GitHub Actions runs ruff and pytest (unit + full pipeline against Postgres and real ffmpeg) on every push. |

## Configure on Vercel

1. Import this repo (framework preset: FastAPI is detected from `pyproject.toml`).
2. Storage → create a **Blob** store (public access) and connect it. Newer stores set `BLOB_STORE_ID` and authenticate with Vercel OIDC (browser uploads use presigned URLs); older stores set `BLOB_READ_WRITE_TOKEN` (client tokens). Both are supported.
3. Storage → connect a **Neon Postgres** database (sets `DATABASE_URL` / `POSTGRES_URL`).
4. Settings → Environment Variables:
   - `GEMINI_API_KEY` — your Gemini key
   - `CUTLINE_PASSWORD` — the workspace password
   - optional: `SESSION_SECRET` (defaults to the password), `CUTLINE_MODEL`, `CUTLINE_MAX_MINUTES` (45)
5. Redeploy. The sidebar shows green dots when database, Gemini and Blob are connected.

Vercel Queues needs no setup: `[[tool.vercel.subscribers]]` in `pyproject.toml` points at `worker.py`,
and Vercel builds the queue consumers from its `@subscribe` functions.

## Run locally

```bash
pip install -e ".[dev]"
export DATABASE_URL=postgresql://...   GEMINI_API_KEY=...   CUTLINE_PASSWORD=...
uvicorn app.main:app --reload
```
Without `BLOB_READ_WRITE_TOKEN` files are stored in `./data`, and jobs run in a local thread pool with the
same retry policy. Command line only: `python cutline_ai.py podcast.mp4 --clips 5`.

Tests: `pytest` (needs Postgres; Gemini is faked, ffmpeg is real).

## Not built yet

- Auto-posting: Instagram Graph API and YouTube Data API need app review and business accounts
- Face-tracked reframing (framing is a manual left/right slider)
- Multiple users and roles; private Blob storage with signed playback URLs

## Calendar, campaigns, analytics, YouTube

| Feature | How it works |
|---|---|
| Calendar | `posts` table: one row per clip per platform. Auto-fill spreads approved clips (best score first) over chosen local times. Due posts surface in the sidebar. |
| Campaigns | `clients` and `campaigns` (rate per 1k views, optional budget cap). Earnings = views on posted clips / 1000 x rate, capped at budget, computed in SQL. |
| Analytics | Every views update is snapshotted in `post_views`; daily growth = snapshot deltas. Platform and clip-type performance, score-vs-views correlation, 30-day forecast with stated assumptions. |
| YouTube views | Daily Vercel Cron (`/api/cron/daily`, 09:00 IST) calls `videos.list` for posted Shorts. Needs `YOUTUBE_API_KEY` (or a connected channel). |
| YouTube auto-upload | OAuth (`GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, redirect `https://<app>/api/accounts/youtube/callback`), refresh token Fernet-encrypted at rest, resumable upload via the `cutline-publish` queue. YouTube locks uploads from unaudited API projects as private; set `YOUTUBE_AUDITED=1` after Google approves the compliance audit and uploads use `publishAt`. |
| Cron auth | Set `CRON_SECRET` in Vercel; Vercel sends it as a bearer token. |
| Instagram | API with Instagram Login (`INSTAGRAM_APP_ID`, `INSTAGRAM_APP_SECRET`, redirect `https://<app>/api/accounts/instagram/callback`). Needs a professional (creator/business) account; your own account works with Standard Access, clients' accounts need Meta App Review. The API has no publish-at time, so a delayed queue message (hops of <= 20 h) publishes at the scheduled minute: REELS container -> poll `status_code` until FINISHED -> `media_publish`. 60-day tokens refreshed by the daily cron; views from `/<media>/insights?metric=views`, hand-posted reels matched by permalink. |
| Billing | Invoices per client from campaign earnings. `posts.billed_views` and `invoice_posts` make each invoice bill only views gained since the last one, capped by the campaign budget still open; voiding returns the views. Seller details are snapshotted per invoice, numbering is serialised in a transaction, and clients get a read-only `/i/<token>` page (noindex, drafts hidden) to print or save as PDF. Payment is recorded by you; no gateway. |
