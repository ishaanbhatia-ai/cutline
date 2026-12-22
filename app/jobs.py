"""
Job dispatch. On Vercel: Vercel Queues (at-least-once, retries, per-topic concurrency).
Locally and in tests: an in-process thread pool with the same retry policy, so behaviour matches.
"""

import time
from concurrent.futures import ThreadPoolExecutor

from .config import settings

TOPICS = {"transcribe": "cutline-transcribe", "moments": "cutline-moments", "render": "cutline-render", "publish": "cutline-publish"}

_local = ThreadPoolExecutor(max_workers=3, thread_name_prefix="cutline-job")
_inline = False  # tests flip this to run jobs synchronously


def enqueue(kind: str, payload: dict, key: str) -> None:
    if settings.on_vercel:
        from vercel.queue.sync import send
        send(TOPICS[kind], payload, idempotency_key=key)
        return
    if _inline:
        _run_local(kind, payload)
    else:
        _local.submit(_run_local, kind, payload)


def _run_local(kind, payload):
    from .pipeline import execute
    for attempt in range(1, settings.max_attempts + 1):
        try:
            execute(kind, payload, attempt)
            return
        except Exception:
            time.sleep(min(30, 2 ** attempt) if not _inline else 0)
