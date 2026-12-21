import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DATA = Path(tempfile.mkdtemp(prefix="cutline-test-"))

# configure before the app is imported
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@/postgres?host=/tmp/pg&port=5433")
os.environ["CUTLINE_DATA"] = str(DATA)
os.environ["GEMINI_API_KEY"] = "test-key"
os.environ["CUTLINE_PASSWORD"] = "correct horse"
os.environ["SESSION_SECRET"] = "test-secret"
os.environ.pop("VERCEL", None)
os.environ.pop("BLOB_READ_WRITE_TOKEN", None)

import cutline_ai as ai  # noqa: E402

LINES = [
    "So the first thing people do after a salary hike is upgrade the phone.",
    "And honestly that is fine, but here is what nobody tells you.",
    "If your SIP is not growing with your salary, you are going backwards.",
    "Let me show you the maths, it is really simple.",
    "Say you invest ten thousand a month and never increase it.",
    "Now step it up ten percent every year and you double the money.",
]


def fake_transcribe_chunk(client, model, path, offset):
    return "English", [{"start": offset + i * 6.0, "end": offset + i * 6.0 + 5.5, "speaker": "A", "text": t} for i, t in enumerate(LINES)]


def fake_find_moments(client, model, transcript, n, lo, hi, audience, total):
    mk = lambda s, e, h, q, sc: ai.Moment(start=s, end=e, title=h, hook=h, type="Myth-bust", quote=q, caption=h + ".",  # noqa: E731
                                          hashtags=["#money", "sip"], scores=ai.Scores(hook=sc, pacing=80, emotion=70, trend_fit=70, clarity=80),
                                          why="Clear payoff")
    raw = [mk(12, 35.5, "Your SIP is losing money", LINES[2], 90),
           mk(0, 11.5, "The phone trap", LINES[0], 60),
           mk(5, 30, "Fake", "Crypto will make you rich by Friday.", 99)]
    return ai.rank_and_check(raw, transcript, n, lo, hi, total)


@pytest.fixture(scope="session", autouse=True)
def fake_gemini():
    import google.genai as g
    g.Client = lambda *a, **k: object()
    ai.transcribe_chunk = fake_transcribe_chunk
    ai.find_moments = fake_find_moments
    from app import jobs
    jobs._inline = True
    yield
    shutil.rmtree(DATA, ignore_errors=True)


@pytest.fixture(scope="session")
def sample_video():
    out = DATA / "sample.mp4"
    subprocess.run([ai.ffmpeg_bin(), "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25", "-f", "lavfi",
                    "-i", "sine=frequency=330", "-t", "40", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(out)], check=True)
    return out


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    yield c
