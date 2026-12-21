"""File storage. Vercel Blob in production; a local folder for development and tests."""

import base64
import hashlib
import hmac
import json
import re
import time
import uuid
from pathlib import Path

from .config import settings

ALLOWED_VIDEO = ["video/mp4", "video/quicktime", "video/x-matroska", "video/webm"]


def mode() -> str:
    return "blob" if settings.blob_token else "local"


def safe_name(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")[:80]
    return stem or "video.mp4"


def client_upload_token(pathname: str) -> str:
    """Same token format as @vercel/blob's generateClientTokenFromReadWriteToken, so the browser can
    upload straight to Blob (no 4.5 MB function body limit). Valid for one hour, one pathname."""
    token = settings.blob_token or ""
    parts = token.split("_")
    if len(parts) < 4 or not parts[3]:
        raise RuntimeError("BLOB_READ_WRITE_TOKEN is missing or malformed.")
    store_id = parts[3]
    payload = {
        "pathname": pathname,
        "allowedContentTypes": ALLOWED_VIDEO,
        "maximumSizeInBytes": settings.max_upload_mb * 1024 * 1024,
        "addRandomSuffix": True,
        "validUntil": int((time.time() + 3600) * 1000),
    }
    encoded = base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
    sig = hmac.new(token.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    return f"vercel_blob_client_{store_id}_" + base64.b64encode(f"{sig}.{encoded}".encode()).decode()


def put_file(local_path: Path, pathname: str, content_type: str) -> str:
    """Store a rendered file; returns a URL the browser can play."""
    if mode() == "blob":
        from vercel.blob.sync import put_blob
        with open(local_path, "rb") as f:
            res = put_blob(pathname, f.read(), access="public", content_type=content_type,
                           add_random_suffix=True)
        return res.url
    dest = Path(settings.local_data) / "files" / pathname
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(Path(local_path).read_bytes())
    return f"/files/{pathname}"


def local_save_upload(fileobj, filename: str) -> tuple[str, str]:
    """Development only: save a multipart upload and return (url_for_browser, path_for_ffmpeg)."""
    pathname = f"uploads/{uuid.uuid4().hex[:10]}-{safe_name(filename)}"
    dest = Path(settings.local_data) / "files" / pathname
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "wb") as out:
        while chunk := fileobj.read(1024 * 1024):
            out.write(chunk)
    return f"/files/{pathname}", str(dest.resolve())


def ffmpeg_source(url: str) -> str:
    """What ffmpeg should open: the Blob URL directly (ffmpeg seeks over HTTP), or the local file."""
    if url.startswith("/files/"):
        return str((Path(settings.local_data) / "files" / url[len("/files/"):]).resolve())
    return url
