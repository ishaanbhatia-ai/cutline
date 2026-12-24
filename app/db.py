"""Postgres access. One short-lived connection per unit of work (serverless-friendly, works with Neon's pooler)."""

import json
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  id           BIGSERIAL PRIMARY KEY,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at  TIMESTAMPTZ,
  title        TEXT NOT NULL,
  client       TEXT NOT NULL DEFAULT 'Own channel',
  source_url   TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'queued',      -- queued | running | ready | failed
  stage        INT  NOT NULL DEFAULT 0,             -- 0 prepare · 1 transcribe · 2 moments · 3 check · 4 render · 5 ready
  message      TEXT,
  error        TEXT,
  duration     DOUBLE PRECISION,
  language     TEXT,
  model        TEXT,
  options      JSONB NOT NULL,
  chunks_total INT NOT NULL DEFAULT 0,
  rejected     JSONB
);
CREATE TABLE IF NOT EXISTS chunks (
  project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  idx        INT NOT NULL,
  status     TEXT NOT NULL DEFAULT 'pending',       -- pending | done | failed
  attempts   INT NOT NULL DEFAULT 0,
  PRIMARY KEY (project_id, idx)
);
CREATE TABLE IF NOT EXISTS segments (
  project_id BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  chunk      INT NOT NULL,
  start_s    DOUBLE PRECISION NOT NULL,
  end_s      DOUBLE PRECISION NOT NULL,
  speaker    TEXT,
  text       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS segments_project ON segments(project_id, start_s);
CREATE TABLE IF NOT EXISTS clips (
  id             BIGSERIAL PRIMARY KEY,
  project_id     BIGINT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  key            TEXT NOT NULL,
  start_s        DOUBLE PRECISION NOT NULL,
  end_s          DOUBLE PRECISION NOT NULL,
  duration       DOUBLE PRECISION NOT NULL,
  title TEXT, hook TEXT, type TEXT, quote TEXT, caption TEXT, why TEXT,
  hashtags       JSONB NOT NULL DEFAULT '[]',
  scores         JSONB NOT NULL DEFAULT '{}',
  score          INT NOT NULL DEFAULT 0,
  status         TEXT NOT NULL DEFAULT 'review',   -- review | approved | discarded
  style          TEXT NOT NULL DEFAULT 'bold',
  crop_x         DOUBLE PRECISION NOT NULL DEFAULT 0.5,
  render_status  TEXT NOT NULL DEFAULT 'pending',  -- pending | done | failed
  render_version INT NOT NULL DEFAULT 1,
  video_url      TEXT,
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (project_id, key)
);
CREATE TABLE IF NOT EXISTS events (
  id         BIGSERIAL PRIMARY KEY,
  at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  project_id BIGINT,
  level      TEXT NOT NULL,
  message    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
  id           BIGSERIAL PRIMARY KEY,
  clip_id      BIGINT NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
  platform     TEXT NOT NULL,                       -- instagram | youtube | tiktok | x | other
  scheduled_at TIMESTAMPTZ NOT NULL,
  status       TEXT NOT NULL DEFAULT 'scheduled',   -- scheduled | posted | cancelled
  caption      TEXT,                                -- per-post override; falls back to the clip's caption
  posted_url   TEXT,
  posted_at    TIMESTAMPTZ,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (clip_id, platform)
);
CREATE INDEX IF NOT EXISTS posts_when ON posts(scheduled_at);
CREATE TABLE IF NOT EXISTS clients (
  id         BIGSERIAL PRIMARY KEY,
  name       TEXT NOT NULL UNIQUE,
  contact    TEXT,
  notes      TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS campaigns (
  id          BIGSERIAL PRIMARY KEY,
  client_id   BIGINT NOT NULL REFERENCES clients(id) ON DELETE RESTRICT,
  name        TEXT NOT NULL,
  rate_per_1k NUMERIC(10,2) NOT NULL DEFAULT 0,      -- INR per 1,000 views
  budget      NUMERIC(12,2),                         -- INR cap; NULL = no cap
  platforms   JSONB NOT NULL DEFAULT '[]',
  brief       TEXT,
  starts_on   DATE,
  ends_on     DATE,
  status      TEXT NOT NULL DEFAULT 'active',        -- active | paused | done
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (client_id, name)
);
ALTER TABLE projects ADD COLUMN IF NOT EXISTS campaign_id BIGINT REFERENCES campaigns(id) ON DELETE SET NULL;
ALTER TABLE posts ADD COLUMN IF NOT EXISTS views BIGINT;
ALTER TABLE posts ADD COLUMN IF NOT EXISTS views_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS post_views (               -- one row per views update, so growth can be charted over time
  post_id BIGINT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  views   BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS post_views_post ON post_views(post_id, at);
CREATE TABLE IF NOT EXISTS accounts (                 -- connected platform accounts (one per platform)
  platform      TEXT PRIMARY KEY,
  channel_id    TEXT NOT NULL,
  channel_title TEXT,
  refresh_token TEXT NOT NULL,                        -- Fernet-encrypted
  scopes        TEXT,
  error         TEXT,
  connected_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE posts ADD COLUMN IF NOT EXISTS auto BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE posts ADD COLUMN IF NOT EXISTS external_id TEXT;
ALTER TABLE posts ADD COLUMN IF NOT EXISTS publish_error TEXT;
ALTER TABLE posts ADD COLUMN IF NOT EXISTS container_id TEXT;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS token_expires_at TIMESTAMPTZ;
ALTER TABLE posts ADD COLUMN IF NOT EXISTS billed_views BIGINT NOT NULL DEFAULT 0;   -- views already invoiced
CREATE TABLE IF NOT EXISTS billing_settings (          -- your business details, printed on invoices (single row)
  id             INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  business_name  TEXT NOT NULL DEFAULT '',
  address        TEXT NOT NULL DEFAULT '',
  email          TEXT NOT NULL DEFAULT '',
  tax_id         TEXT NOT NULL DEFAULT '',             -- GSTIN / PAN, optional
  payment_details TEXT NOT NULL DEFAULT '',            -- UPI ID / bank details, as you want them printed
  tax_label      TEXT NOT NULL DEFAULT 'GST',
  tax_rate       NUMERIC(5,2) NOT NULL DEFAULT 0,      -- percent; 0 if not registered
  prefix         TEXT NOT NULL DEFAULT 'CL',
  next_number    INT NOT NULL DEFAULT 1,
  due_days       INT NOT NULL DEFAULT 7,
  notes          TEXT NOT NULL DEFAULT 'Thank you for working with us.'
);
INSERT INTO billing_settings(id) VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS invoices (
  id           BIGSERIAL PRIMARY KEY,
  number       TEXT NOT NULL UNIQUE,
  client_id    BIGINT NOT NULL REFERENCES clients(id) ON DELETE RESTRICT,
  issued_on    DATE NOT NULL DEFAULT CURRENT_DATE,
  due_on       DATE NOT NULL,
  lines        JSONB NOT NULL,                       -- [{description, quantity, unit, rate, amount, campaign_id}]
  subtotal     NUMERIC(12,2) NOT NULL,
  tax          NUMERIC(12,2) NOT NULL DEFAULT 0,
  total        NUMERIC(12,2) NOT NULL,
  seller       JSONB NOT NULL,                       -- snapshot of your details at issue time
  status       TEXT NOT NULL DEFAULT 'draft',        -- draft | sent | paid | void
  paid_on      DATE,
  note         TEXT,
  share_token  TEXT NOT NULL UNIQUE,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS invoice_posts (             -- which views each invoice billed, so nothing is billed twice
  invoice_id BIGINT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  post_id    BIGINT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  views      BIGINT NOT NULL,
  PRIMARY KEY (invoice_id, post_id)
);
CREATE TABLE IF NOT EXISTS login_attempts (
  ip TEXT NOT NULL, at TIMESTAMPTZ NOT NULL DEFAULT now(), ok BOOLEAN NOT NULL
);
"""

_ready = False


class NotConfigured(RuntimeError):
    pass


@contextmanager
def conn():
    """Yields an autocommit connection; use `with c.transaction():` for multi-statement atomicity."""
    global _ready
    if not settings.database_url:
        raise NotConfigured("No database. In Vercel → Storage, create a Neon Postgres database and connect it.")
    c = psycopg.connect(settings.database_url, row_factory=dict_row, autocommit=True, connect_timeout=10)
    try:
        if not _ready:
            c.execute(SCHEMA)
            _ready = True
        yield c
    finally:
        c.close()


def one(sql, args=()):
    with conn() as c:
        return c.execute(sql, args).fetchone()


def all_(sql, args=()):
    with conn() as c:
        return c.execute(sql, args).fetchall()


def run(sql, args=()):
    with conn() as c:
        c.execute(sql, args)


def log(project_id, level, message):
    """Activity feed + structured log line (shows in Vercel's runtime logs)."""
    print(json.dumps({"level": level, "project_id": project_id, "msg": message}), flush=True)
    try:
        run("INSERT INTO events(project_id, level, message) VALUES (%s,%s,%s)", (project_id, level, message[:500]))
    except Exception:
        pass
