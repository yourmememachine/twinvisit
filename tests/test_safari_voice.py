import io, subprocess, sys
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.test_api import _register, _make_clone, _sample_data, _headers

@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    from app import db, mailer, ratelimit
    ratelimit.reset(); mailer.outbox.clear(); db.init_db()
    from app.main import app
    with TestClient(app) as c:
        yield c

def test_safari_mp4_aac_voice_extracted(client):
    # Safari guided recording: H.264+AAC MP4, isom brand.
    proc = subprocess.run(
        ["ffmpeg","-v","error","-f","lavfi","-i","color=c=black:s=320x240:r=10",
         "-f","lavfi","-i","sine=frequency=220:sample_rate=48000",
         "-t","10","-c:v","libx264","-pix_fmt","yuv420p","-c:a","aac",
         "-movflags","frag_keyframe+empty_moov","-f","mp4","pipe:1"],
        capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout[8:12] in (b"isom", b"iso5", b"mp42")
    token = _register(client); clone = _make_clone(client, token)
    res = client.post(f"/api/clones/{clone['id']}/voice-sample",
        files={"file": ("sample.mp4", io.BytesIO(proc.stdout), "video/mp4")},
        data=_sample_data(clone), headers=_headers(token))
    assert res.status_code == 200, res.text
    assert res.json()["has_voice_sample"] is True
    got = client.get(f"/api/clones/{clone['id']}/voice-sample", headers=_headers(token))
    assert got.content[:4] == b"RIFF"  # extracted WAV stored
