# Cutline — AI clipping studio

Upload a long video (podcast, talk, class). Gemini transcribes it, picks the strongest
self-contained moments, writes hooks and captions, and Cutline renders 9:16 clips with
word-by-word captions. A person reviews, edits and approves before anything is posted.

## Pipeline

| Step | What happens | Tool |
| --- | --- | --- |
| Prepare | Mono 16 kHz audio, split into 10-minute chunks | ffmpeg |
| Transcribe | Timestamped segments per chunk, structured JSON | Gemini (Files API + response schema) |
| Find moments | 2× the clips you asked for, each with hook, caption, hashtags, 5 scores | Gemini |
| Rank & check | Snap to sentence boundaries, length limits, drop overlaps, reject quotes not in the transcript | Python |
| Render | Crop to 9:16, burn hook + karaoke captions (ASS) | ffmpeg + libass |
| Review | Edit, re-render with another style or framing, approve or discard | Web app |

Weighted score = hook 30% + emotion 20% + clarity 20% + pacing 15% + trend fit 15%.

## Run on your laptop (Windows)

```powershell
winget install Gyan.FFmpeg          # once, then reopen PowerShell
cd cutline
python -m pip install -r requirements.txt
$env:GEMINI_API_KEY="your-key"
python -m uvicorn server:app --port 8000
```
Open http://localhost:8000 and upload a video.

Command line only (no web app):
```powershell
python cutline_ai.py podcast.mp4 --clips 5 --min 20 --max 55 --style bold
```

## Files

- `cutline_ai.py` — the AI pipeline (usable on its own or imported)
- `server.py` — FastAPI API, SQLite, background worker
- `static/index.html` — the web app
- `Dockerfile` — for hosting on Render, Railway or Fly.io (needs ffmpeg and a persistent disk)

## Not built yet

- Auto-posting: Instagram Graph API and YouTube Data API need app review and business accounts
- Face-tracked reframing (framing is a manual left/right slider for now)
- Accounts, multiple users, cloud storage
