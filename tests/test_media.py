"""Tests HTTP du convertisseur média (/media/convert, /media/batch).

Couvre le chemin image (Pillow, pas de FFmpeg requis), la garde sur le
paramètre `quality` et le rejet par magic bytes.
"""

from __future__ import annotations

import io
import subprocess
import zipfile

import pytest
from PIL import Image

from app.services.media_converter import routes


def _png(color=(200, 30, 30), size=(8, 8)) -> io.BytesIO:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    buf.seek(0)
    return buf


def test_convert_png_to_jpeg(client):
    data = {"file": (_png(), "in.png"), "format": "jpeg", "quality": "80"}
    resp = client.post("/media/convert", data=data, content_type="multipart/form-data")
    assert resp.status_code == 200
    assert resp.mimetype == "image/jpeg"
    assert resp.data[:3] == b"\xff\xd8\xff"  # magic JPEG


def test_convert_missing_file_returns_400_json(client):
    resp = client.post("/media/convert")
    assert resp.status_code == 400
    assert resp.is_json


def test_convert_invalid_quality_returns_400(client):
    data = {"file": (_png(), "in.png"), "format": "png", "quality": "pas-un-entier"}
    resp = client.post("/media/convert", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert resp.is_json


def test_convert_rejects_wrong_magic_bytes(client):
    fake = io.BytesIO(b"ceci n'est pas une image")
    data = {"file": (fake, "in.png"), "format": "jpeg"}
    resp = client.post("/media/convert", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400


def test_convert_rejects_disallowed_output_format(client):
    data = {"file": (_png(), "in.png"), "format": "exe"}
    resp = client.post("/media/convert", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400


def test_batch_images_returns_zip(client):
    data = {
        "files[]": [(_png((0, 200, 0)), "a.png"), (_png((0, 0, 200)), "b.png")],
        "output_format": "JPEG",
        "quality": "70",
    }
    resp = client.post("/media/batch", data=data, content_type="multipart/form-data")
    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"
    archive = zipfile.ZipFile(io.BytesIO(resp.data))
    assert archive.namelist() == ["converted_a.jpg", "converted_b.jpg"]
    assert all(archive.read(name).startswith(b"\xff\xd8\xff") for name in archive.namelist())


def test_batch_invalid_quality_returns_400(client):
    data = {
        "files[]": [(_png(), "a.png")],
        "output_format": "JPEG",
        "quality": "abc",
    }
    resp = client.post("/media/batch", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert resp.is_json


def test_batch_rejects_disallowed_output_format(client):
    data = {
        "files[]": [(_png(), "a.png")],
        "output_format": "TIFF",
    }
    resp = client.post("/media/batch", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert resp.is_json


def _large_png(width: int, height: int) -> io.BytesIO:
    buf = io.BytesIO()
    Image.new("L", (width, height)).save(buf, format="PNG")
    buf.seek(0)
    return buf


def test_convert_rejects_image_above_50_megapixels(client):
    data = {"file": (_large_png(7200, 7200), "in.png"), "format": "jpeg"}
    resp = client.post("/media/convert", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "dimensions" in resp.get_json()["error"]


@pytest.mark.filterwarnings("ignore::PIL.Image.DecompressionBombWarning")
def test_50_megapixel_phone_photo_is_accepted(app):
    with Image.open(_large_png(8160, 6120)) as image:
        assert image.size == (8160, 6120)


@pytest.fixture()
def ffmpeg_commands(app, monkeypatch, tmp_path):
    """Remplace FFmpeg : enregistre les commandes et crée le fichier de sortie."""
    binary = tmp_path / "ffmpeg"
    binary.touch()
    monkeypatch.setitem(app.config, "FFMPEG_PATH", str(binary))
    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        with open(command[-1], "wb") as output:
            output.write(b"video")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(routes.subprocess, "run", fake_run)
    return commands


@pytest.mark.parametrize("output_format", ["mp4", "webm"])
def test_video_conversion_caps_decoder_and_encoder_threads(
    app, ffmpeg_commands, tmp_path, output_format
):
    """Sans plafond, FFmpeg ouvre un thread par coeur de l'hôte et sature la mémoire."""
    with app.app_context():
        routes.process_video("in.mov", str(tmp_path / f"out.{output_format}"))

    command = ffmpeg_commands[0]
    source = command.index("-i")
    assert "-threads" in command[:source]
    assert "-threads" in command[source:]


def test_ffmpeg_killed_for_memory_does_not_blame_the_file(app, monkeypatch):
    def killed(command, **_kwargs):
        raise subprocess.CalledProcessError(-9, command, stderr="")

    monkeypatch.setattr(routes.subprocess, "run", killed)
    with app.app_context(), pytest.raises(routes.ConversionError) as error:
        routes._run_ffmpeg(["ffmpeg"], 10, "test")

    assert "trop lourd" in str(error.value)
    assert "corrompu" not in str(error.value)
