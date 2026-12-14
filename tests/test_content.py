"""`audial_mcp.content`: real audio always passes; what is plainly not audio is refused."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from audial_mcp import content
from audial_mcp.validation import AUDIO_EXTENSIONS, ValidationError

FFMPEG = shutil.which("ffmpeg")
TONE = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "1"]
PICTURE = ["-f", "lavfi", "-i", "testsrc=size=64x64:rate=10", "-t", "1"]


def _make(path, *args):
    try:
        subprocess.run([FFMPEG, "-v", "error", "-y", *args, str(path)], check=True)
    except subprocess.CalledProcessError:
        pytest.skip(f"this ffmpeg can't make {path.name}")
    return path


@pytest.mark.skipif(FFMPEG is None, reason="needs ffmpeg")
@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("a.wav", []),
        ("a.mp3", ["-c:a", "libmp3lame"]),
        ("bare.mp3", ["-c:a", "libmp3lame", "-id3v2_version", "0", "-write_xing", "0"]),
        ("a.flac", []),
        ("a.aiff", []),
        ("a.aif", ["-f", "aiff"]),
        ("a.m4a", ["-c:a", "aac"]),
        ("a.aac", ["-c:a", "aac", "-f", "adts"]),
        ("a.ogg", ["-c:a", "libopus"]),
    ],
)
def test_real_audio_passes_unchanged(tmp_path, name, args):
    path = _make(tmp_path / name, *TONE, *args)
    assert content.what_else(path) is None
    assert content.check(path, AUDIO_EXTENSIONS, "audio file") == path


@pytest.mark.skipif(FFMPEG is None, reason="needs ffmpeg")
def test_a_video_is_passed_on_as_m4a_for_audial_to_take_its_sound(tmp_path):
    video = _make(
        tmp_path / "clip.mp3", *PICTURE, *TONE, "-c:v", "mpeg4", "-c:a", "aac", "-f", "mp4"
    )
    renamed = content.check(video, AUDIO_EXTENSIONS, "audio file")
    assert renamed.name == "clip.m4a"
    # On the user's own computer nothing is renamed: Audial reads the bytes.
    local = _make(
        tmp_path / "local.mp3", *PICTURE, *TONE, "-c:v", "mpeg4", "-c:a", "aac", "-f", "mp4"
    )
    assert content.check(local, AUDIO_EXTENSIONS, "audio file", rename=False) == local


def test_a_local_web_page_is_refused_and_left_where_it_is(tmp_path):
    page = tmp_path / "take.wav"
    page.write_bytes(b"<!DOCTYPE html>\n<html><head><title>Sign in</title></head></html>")
    with pytest.raises(ValidationError) as caught:
        content.check(page, AUDIO_EXTENSIONS, "audio file", rename=False)
    assert str(caught.value) == (
        "The audio file (take.wav) is a web page (HTML), not audio, even though its name says "
        "otherwise: a share, preview or sign-in page was saved instead of the file. Download the "
        "file itself and send that. Sending the same file or link again will not help."
    )
    assert page.exists()


def test_text_that_is_not_a_page_is_named_for_what_it_is(tmp_path):
    for body, what in (
        (b"<?xml version='1.0'?><Error><Code>AccessDenied</Code></Error>", "an XML document"),
        (b'  {"message": "Forbidden"}  ', "JSON data"),
        ("Zugriff verweigert – bitte anmelden.".encode(), "a text file"),
    ):
        path = tmp_path / "x.mp3"
        path.write_bytes(body)
        assert content.what_else(path) == what
