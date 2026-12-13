"""The processed video keeps its audio, and the application starts and reports progress"""

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import cv2
import imageio_ffmpeg
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as application
from security import rate_limiter
from test_comprehensive import TestWatermarkSurvives as _Pictures
from watermark import video_processor
from watermark.dct_watermark import DCTWatermark
from watermark.video_processor import VideoProcessor, has_audio

ROOT = Path(__file__).resolve().parent.parent
TEXT = "Copyright 2026"

# One clip for each extension that the application accepts
ENCODERS = {
    "mp4": ["-c:v", "mpeg4", "-c:a", "aac"],
    "avi": ["-c:v", "mpeg4", "-c:a", "libmp3lame"],
    "mov": ["-c:v", "mpeg4", "-c:a", "pcm_s16le"],
    "mkv": ["-c:v", "mpeg4", "-c:a", "flac"],
    "wmv": ["-c:v", "wmv2", "-c:a", "wmav2"],
    "flv": ["-c:v", "flv1", "-ar", "44100", "-c:a", "libmp3lame"],
    "webm": ["-c:v", "libvpx", "-b:v", "2M", "-c:a", "libopus"],
}


@pytest.fixture(autouse=True)
def fresh_rate_limit():
    """The limit is shared by all the requests of a client: leave none to other tests"""
    rate_limiter.clients.clear()
    yield
    rate_limiter.clients.clear()


def ffmpeg(*args):
    result = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-nostdin", "-y", *map(str, args)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout


def make_clip(path, tones=(440,)):
    """Two seconds of a moving picture, with one audio track for each tone"""
    picture = path.with_suffix(".picture.mp4")
    _Pictures.textured_video(str(picture), frames=50)
    inputs = ["-i", picture]
    maps = ["-map", "0:v"]
    for i, tone in enumerate(tones, start=1):
        inputs += ["-f", "lavfi", "-i", f"sine=frequency={tone}"]
        maps += ["-map", f"{i}:a"]
    ffmpeg(*inputs, *maps, "-t", "2", "-q:v", "3", *ENCODERS[path.suffix[1:]], path)
    picture.unlink()
    return path


def audio_digest(path, track=0):
    """Digest of the audio as it is stored, so the same only when it is copied"""
    return ffmpeg("-i", path, "-map", f"0:a:{track}", "-c:a", "copy", "-f", "md5", "-")


def embed(source, output):
    return VideoProcessor().embed_watermark_in_video(str(source), str(output), TEXT, 0.15, DCTWatermark())


def extract(path):
    return VideoProcessor().extract_watermark_from_video(str(path), len(TEXT), DCTWatermark())


def test_every_audio_track_is_kept(tmp_path):
    source, output = make_clip(tmp_path / "in.mkv", tones=(440, 880)), tmp_path / "out.mkv"
    assert embed(source, output)
    assert [audio_digest(output, t) for t in (0, 1)] == [audio_digest(source, t) for t in (0, 1)]
    assert audio_digest(output, 0) != audio_digest(output, 1)
    assert extract(output) == TEXT
    assert sorted(p.name for p in tmp_path.iterdir()) == ["in.mkv", "out.mkv"]


def test_video_without_audio(tmp_path):
    source, output = make_clip(tmp_path / "in.mp4", tones=()), tmp_path / "out.mp4"
    assert embed(source, output)
    assert not has_audio(str(output))
    assert extract(output) == TEXT
    assert sorted(p.name for p in tmp_path.iterdir()) == ["in.mp4", "out.mp4"]


def test_audio_that_the_container_refuses_is_encoded(tmp_path):
    # An MP4 has no place for Windows Media audio
    source, output = make_clip(tmp_path / "in.wmv"), tmp_path / "out.mp4"
    assert embed(source, output)
    assert has_audio(str(output))
    assert extract(output) == TEXT


def test_adding_the_audio_does_not_touch_the_video(tmp_path):
    silent, source = make_clip(tmp_path / "silent.mp4", tones=()), make_clip(tmp_path / "in.mp4")
    output = tmp_path / "out.mp4"
    video_processor.add_audio(str(silent), str(source), str(output))

    def stored_video(path):
        return ffmpeg("-i", path, "-map", "0:v", "-c:v", "copy", "-f", "md5", "-")

    assert stored_video(output) == stored_video(silent)


def test_variable_frame_rate_stays_in_step_with_the_audio(tmp_path):
    # 25 frames a second for one second, then 5: 30 frames in 2 seconds
    constant, source, output = make_clip(tmp_path / "c.mp4"), tmp_path / "in.mp4", tmp_path / "out.mp4"
    ffmpeg("-i", constant, "-vf", "select='lt(n,25)+not(mod(n,5))'", "-fps_mode", "vfr",
           "-c:v", "mpeg4", "-q:v", "3", "-c:a", "copy", source)
    info = VideoProcessor().get_video_info
    assert info(str(source))["frame_count"] == 30
    assert embed(source, output)
    result = info(str(output))
    # The last picture is held until 1.8 s
    assert result["frame_count"] / result["fps"] == pytest.approx(1.84, abs=0.1)
    assert extract(output) == TEXT


def count_frames(path):
    video, frames = cv2.VideoCapture(str(path)), 0
    while video.grab():
        frames += 1
    return frames


def test_constant_frame_rate_keeps_every_frame(tmp_path):
    for ext in ENCODERS:
        source, output = make_clip(tmp_path / f"in.{ext}"), tmp_path / f"out_{ext}.mkv"
        assert embed(source, output)
        assert count_frames(output) == count_frames(source), ext


def test_losing_the_audio_is_a_failure(tmp_path, monkeypatch):
    source, output = make_clip(tmp_path / "in.mp4"), tmp_path / "out.mp4"
    run = video_processor._run_ffmpeg

    def broken(*args):
        result = run(*args)
        if "-map" in args:
            result.returncode = 1
        return result

    monkeypatch.setattr(video_processor, "_run_ffmpeg", broken)
    assert not embed(source, output)
    assert [p.name for p in tmp_path.iterdir()] == ["in.mp4"]


def test_validation_reports_the_audio(tmp_path):
    with_audio = make_clip(tmp_path / "a.mp4")
    without = make_clip(tmp_path / "b.mp4", tones=())
    report = VideoProcessor().validate_video_comprehensive
    assert report(str(with_audio))["has_audio_stream"] is True
    assert report(str(without))["has_audio_stream"] is False


def test_every_accepted_format_goes_through_the_application(tmp_path, monkeypatch):
    for setting in ("UPLOAD_FOLDER", "PROCESSED_FOLDER"):
        (tmp_path / setting).mkdir()
        monkeypatch.setitem(application.app.config, setting, str(tmp_path / setting))
    monkeypatch.setattr(application, "save_file_registry", lambda: None)
    assert set(ENCODERS) == application.ALLOWED_EXTENSIONS

    clips = {ext: make_clip(tmp_path / f"clip.{ext}") for ext in ENCODERS}
    client = application.app.test_client()
    handles = [(open(clip, "rb"), clip.name) for clip in clips.values()]
    reply = client.post("/upload", data={"files": handles, "watermark_text": TEXT, "strength": "0.15"},
                        content_type="multipart/form-data").get_json()
    for handle, _ in handles:
        handle.close()
    assert not reply.get("errors")

    for task in reply["files"]:
        deadline = time.time() + 120
        while time.time() < deadline:
            status = application.processing_status.get(task["task_id"], {}).get("status")
            if status in ("completed", "error"):
                break
            time.sleep(0.1)
        assert status == "completed", task["filename"]

        source = clips[task["filename"].rsplit(".", 1)[1]]
        name = "clip.mp4" if source.suffix in (".flv", ".webm") else source.name
        download = client.get(f"/download/{task['task_id']}")
        assert f"watermarked_{name}" in download.headers["Content-Disposition"]
        result = tmp_path / f"result_{source.suffix[1:]}_{name}"
        result.write_bytes(download.data)
        assert audio_digest(result) == audio_digest(source), source.name
        assert extract(result) == TEXT, source.name


def test_progress_reaches_the_browser():
    task_id = "progress-test"
    application.processing_status[task_id] = {"task_id": task_id, "status": "processing", "progress": 40}
    try:
        browser = application.socketio.test_client(application.app)
        browser.emit("join_task", {"task_id": task_id})
        events = {e["name"]: e["args"] for e in browser.get_received()}
        assert events["processing_update"][0]["progress"] == 40
        browser.disconnect()
    finally:
        del application.processing_status[task_id]


def test_starts_without_a_terminal(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "HOST": "127.0.0.1", "PORT": str(port), "DEBUG": "False", "PYTHONPATH": str(ROOT),
           "LOG_FILE": str(tmp_path / "app.log"), "UPLOAD_FOLDER": str(tmp_path / "up"),
           "PROCESSED_FOLDER": str(tmp_path / "done")}
    with open(tmp_path / "out.txt", "wb") as out:
        process = subprocess.Popen([sys.executable, str(ROOT / "app.py")], cwd=tmp_path, env=env,
                                   stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    try:
        status = None
        for _ in range(120):
            if process.poll() is not None:
                break
            try:
                status = urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2).status
                break
            except OSError:
                time.sleep(0.25)
        assert status == 200, (tmp_path / "out.txt").read_text()[-800:]
    finally:
        process.terminate()
        process.wait(10)
