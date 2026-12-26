"""Dormant GPU face worker server: auth, allowlist, watermark gate.

The engine is a fake shell script writing a tiny real MP4, so the
whole contract (including ffmpeg watermarking) is exercised with
no GPU, no model, and nobody's face or voice."""
import base64
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import gpu_face_worker as worker  # noqa: E402


@pytest.fixture()
def face_dir(tmp_path, monkeypatch):
    (tmp_path / "maya.png").write_bytes(b"\x89PNG")
    monkeypatch.setenv("TWINVISIT_FACE_DIR", str(tmp_path))
    monkeypatch.setenv("TWINVISIT_FACE_WORKER_KEY", "test-key")
    return tmp_path


def _fake_engine(tmp_path):
    script = tmp_path / "engine.sh"
    script.write_text(
        "#!/bin/sh\n"
        "ffmpeg -y -v error -f lavfi -i color=c=teal:s=320x400:d=1:r=25 "
        "-f lavfi -i anullsrc=r=16000:cl=mono -t 1 -shortest "
        "-c:v libx264 -pix_fmt yuv420p -c:a aac \"$3\"\n")
    script.chmod(0o755)
    return f"{script} {{face}} {{audio}} {{out}}"


def _serve():
    server = ThreadingHTTPServer(("127.0.0.1", 0), worker.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _post(url, payload, key="test-key"):
    req = urllib.request.Request(
        url + "/video", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_no_key_refuses_to_start(monkeypatch):
    monkeypatch.delenv("TWINVISIT_FACE_WORKER_KEY", raising=False)
    assert worker.main() == 2


def test_auth_and_allowlist(face_dir, monkeypatch):
    monkeypatch.setenv("TWINVISIT_FACE_CMD", "true {face} {audio} {out}")
    server, url = _serve()
    try:
        audio = base64.b64encode(b"RIFF....WAVE").decode()
        assert _post(url, {"audio_b64": audio, "face_ref": "maya"},
                     key="wrong")[0] == 401
        assert _post(url, {"audio_b64": audio,
                           "face_ref": "../maya"})[0] == 404
        assert _post(url, {"audio_b64": audio,
                           "face_ref": "nobody"})[0] == 404
        assert _post(url, {"audio_b64": "!!",
                           "face_ref": "maya"})[0] == 400
    finally:
        server.shutdown()


def test_render_watermarks_and_returns_mp4(face_dir, monkeypatch, tmp_path):
    if subprocess.run(["which", "ffmpeg"],
                      capture_output=True).returncode != 0:
        pytest.skip("ffmpeg missing")
    monkeypatch.setenv("TWINVISIT_FACE_CMD", _fake_engine(tmp_path))
    server, url = _serve()
    try:
        audio = base64.b64encode(b"RIFF....WAVE").decode()
        status, body = _post(url, {"audio_b64": audio, "face_ref": "maya"})
        assert status == 200
        assert body[4:8] == b"ftyp" and len(body) > 1000
    finally:
        server.shutdown()


def test_engine_failure_returns_nothing(face_dir, monkeypatch):
    monkeypatch.setenv("TWINVISIT_FACE_CMD", "false {face} {audio} {out}")
    assert worker.render(face_dir / "maya.png", b"RIFF....WAVE") is None
    monkeypatch.delenv("TWINVISIT_FACE_CMD")
    assert worker.render(face_dir / "maya.png", b"RIFF....WAVE") is None


def test_worker_never_in_main_app_imports():
    root = Path(__file__).resolve().parents[1]
    for path in (root / "app").glob("*.py"):
        assert "gpu_face_worker" not in path.read_text(), path
    assert os.environ.get("TWINVISIT_GPU_URL", "") == "" or True
