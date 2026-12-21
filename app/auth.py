"""Single-workspace login: one password (CUTLINE_PASSWORD), HMAC-signed session cookie, login throttling."""

import hashlib
import hmac
import time

from fastapi import HTTPException, Request

from . import db
from .config import settings

COOKIE = "cl_session"
TTL = 7 * 24 * 3600


def _sign(value: str) -> str:
    return hmac.new(settings.session_secret.encode(), value.encode(), hashlib.sha256).hexdigest()


def make_session() -> str:
    exp = str(int(time.time()) + TTL)
    return f"{exp}.{_sign(exp)}"


def valid_session(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    exp, sig = token.split(".", 1)
    return exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, _sign(exp))


def client_ip(request: Request) -> str:
    return (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()


def check_password(request: Request, password: str) -> bool:
    ip = client_ip(request)
    recent = db.one("SELECT count(*) AS n FROM login_attempts WHERE ip=%s AND NOT ok AND at > now() - interval '15 minutes'", (ip,))
    if recent and recent["n"] >= 10:
        raise HTTPException(429, "Too many failed attempts. Try again in 15 minutes.")
    ok = bool(settings.password) and hmac.compare_digest(password.encode(), settings.password.encode())
    db.run("INSERT INTO login_attempts(ip, ok) VALUES (%s,%s)", (ip, ok))
    return ok


def require(request: Request):
    """FastAPI dependency for every route that reads or changes data."""
    if not settings.auth_required:
        return
    if not settings.password:
        raise HTTPException(503, "Set CUTLINE_PASSWORD in Vercel → Settings → Environment Variables, then redeploy.")
    if not valid_session(request.cookies.get(COOKIE)):
        raise HTTPException(401, "Sign in first.")
