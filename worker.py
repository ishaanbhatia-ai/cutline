"""
Vercel Queues subscribers (push mode). Vercel compiles this module into private queue-triggered
functions (see [[tool.vercel.subscribers]] in pyproject.toml). Each delivery runs one small job.
"""

import asyncio
from typing import Any

from vercel.queue import Message, RetryAfter, subscribe

from app.config import settings
from app.jobs import TOPICS
from app.pipeline import execute


async def _run(kind: str, message: Message[dict[str, Any]]) -> None:
    attempt = message.metadata.delivery_count
    try:
        await asyncio.to_thread(execute, kind, message.payload, attempt)
    except Exception as exc:
        # exponential backoff: 20 s, 40 s, 80 s … capped at 5 minutes
        raise RetryAfter(min(300, 10 * 2 ** attempt)) from exc


# Transcription calls Gemini with audio; keep concurrency low to stay inside free-tier rate limits.
@subscribe(topic=TOPICS["transcribe"], max_attempts=settings.max_attempts, max_concurrency=2)
async def on_transcribe(message: Message[dict[str, Any]]) -> None:
    await _run("transcribe", message)


@subscribe(topic=TOPICS["moments"], max_attempts=settings.max_attempts, max_concurrency=2)
async def on_moments(message: Message[dict[str, Any]]) -> None:
    await _run("moments", message)


# Rendering is CPU-bound ffmpeg work; a few clips in parallel finishes a project quickly.
@subscribe(topic=TOPICS["render"], max_attempts=settings.max_attempts, max_concurrency=4)
async def on_render(message: Message[dict[str, Any]]) -> None:
    await _run("render", message)


# YouTube uploads: one at a time keeps quota use predictable.
@subscribe(topic=TOPICS["publish"], max_attempts=settings.max_attempts, max_concurrency=1)
async def on_publish(message: Message[dict[str, Any]]) -> None:
    await _run("publish", message)
