"""Settings read once from the environment. Nothing secret is ever hard-coded."""

import os
from dataclasses import dataclass


def _int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    on_vercel: bool = bool(os.environ.get("VERCEL"))
    env: str = os.environ.get("VERCEL_ENV", "development")
    database_url: str | None = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
    blob_token: str | None = os.environ.get("BLOB_READ_WRITE_TOKEN")
    gemini_key: bool = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    password: str | None = os.environ.get("CUTLINE_PASSWORD")
    session_secret: str = os.environ.get("SESSION_SECRET") or os.environ.get("CUTLINE_PASSWORD") or "dev-only-secret"
    max_video_minutes: int = _int("CUTLINE_MAX_MINUTES", 45)
    max_upload_mb: int = _int("CUTLINE_MAX_UPLOAD_MB", 2048)
    max_attempts: int = _int("CUTLINE_MAX_ATTEMPTS", 4)
    local_data: str = os.environ.get("CUTLINE_DATA", "data")

    @property
    def auth_required(self) -> bool:
        # On Vercel the app is closed until a password is set; locally it is open for development.
        return self.on_vercel or bool(self.password)


settings = Settings()
