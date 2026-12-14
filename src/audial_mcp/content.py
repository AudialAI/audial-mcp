"""What a file argument really is, from its own bytes, and what to tell the user when it is wrong.

Until 0.11.5 a file was whatever its name said. A link ending in `.mp3` that served a web page
was saved as `….mp3` and sent to Audial, which could not read it: segment failed with "The audio
file could not be read." and the stem split with "We couldn't prepare this track. Try again",
neither of which told the user what to change (2026-12-14: a claude.ai link, which serves its
sign-in page to anyone not signed in, given in place of the attached file).

Now every file is checked before it is sent (`check`): a file that is recognisably something
else is refused with a message that says what it is, why that happens, what to send instead, and
that sending the same thing again will not help; audio whose name gives the wrong kind (an M4A
named .mp3) is renamed, in the job's own folder only, so Audial converts it. A file nothing here
recognises goes on as before: Audial reads it, so a format this module does not know is never
refused.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from audial_mcp.uploads import EXTENSIONS, sniff
from audial_mcp.validation import (
    AUDIO_EXTENSIONS,
    JSON_EXTENSIONS,
    MIDI_EXTENSIONS,
    ValidationError,
)

AUDIO_KINDS = "WAV, MP3, AIFF, FLAC, M4A, OGG or AAC"
SAME_AGAIN = "Sending the same file or link again will not help."

# What a file that is not audio is, from its first bytes. Order matters: the most specific first.
_SIGNATURES: tuple[tuple[bytes, int, str], ...] = (
    (b"%PDF", 0, "a PDF document"),
    (b"\x89PNG\r\n\x1a\n", 0, "a PNG image"),
    (b"\xff\xd8\xff", 0, "a JPEG image"),
    (b"GIF8", 0, "a GIF image"),
    (b"PK\x03\x04", 0, "a ZIP archive (or a Word, Excel or Pages document)"),
    (b"Rar!", 0, "a RAR archive"),
    (b"7z\xbc\xaf\x27\x1c", 0, "a 7-Zip archive"),
)
_PAGE = re.compile(rb"<!doctype html|<html|<head|<body|<meta|<script|<title|<link ")
_IMAGE_BRANDS = frozenset({b"heic", b"heix", b"mif1", b"msf1", b"avif", b"avis"})

WEB_PAGE = "a web page (HTML)"
VIDEO = "a video (MP4 or MOV)"


def _head(path: Path, size: int = 4096) -> bytes:
    try:
        with open(path, "rb") as file:
            return file.read(size)
    except OSError:
        return b""


def _text(head: bytes) -> str | None:
    """The head as text when it is text (UTF-8, no NUL bytes), else None."""
    if not head or b"\0" in head:
        return None
    try:
        text = head.decode("utf-8")
    except UnicodeDecodeError as error:
        # A multi-byte character cut off at the end of the head is still text.
        if error.start < len(head) - 3:
            return None
        text = head[: error.start].decode("utf-8")
    printable = sum(ch.isprintable() or ch in "\t\r\n" for ch in text)
    return text if text and printable / len(text) > 0.97 else None


def what_else(path: Path) -> str | None:
    """What a file that is not audio is ("a web page (HTML)", "a PDF document", …), or None.

    None means audio, MIDI, or nothing recognised: only `sniff` says which.
    """
    head = _head(path)
    if len(head) < 12:  # too little to tell (as for `sniff`): Audial decides
        return None
    for signature, offset, what in _SIGNATURES:
        if head[offset : offset + len(signature)] == signature:
            return what
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "a WebP image"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "an AVI video"
    if head[4:8] == b"ftyp":
        brands = {head[8:12]} | {head[i : i + 4] for i in range(16, min(len(head), 64) - 3, 4)}
        if brands & _IMAGE_BRANDS:
            return "a photo (HEIC or AVIF)"
        return None  # M4A, or an MP4/MOV video whose sound Audial can still use
    text = _text(head)
    if text is None:
        return None
    start = text.lstrip("﻿ \t\r\n").lower()
    if start.startswith("<"):
        if _PAGE.search(start[:2048].encode()):
            return WEB_PAGE
        if start.startswith(("<?xml", "<svg")):
            return "an XML document"
    if start.startswith(("{", "[")):
        return "JSON data"
    return "a text file"


# --- what to say ---------------------------------------------------------------------------------


def _host(url: str | None) -> str:
    return (urlsplit(url).hostname or "").lower() if url else ""


def _on(host: str, *domains: str) -> bool:
    return any(host == d or host.endswith(f".{d}") for d in domains)


def _drive_download(url: str) -> str | None:
    """The direct download link for a Google Drive share link, if the link names its file."""
    parts = urlsplit(url)
    match = re.search(r"/file/d/([A-Za-z0-9_-]{10,})", parts.path)
    file_id = match.group(1) if match else (parse_qs(parts.query).get("id") or [None])[0]
    if not file_id or not re.fullmatch(r"[A-Za-z0-9_-]{10,}", file_id):
        return None
    return f"https://drive.google.com/uc?export=download&id={file_id}"


def _dropbox_download(url: str) -> str:
    """The same Dropbox link with dl=1, which downloads the file instead of previewing it."""
    parts = urlsplit(url)
    query = {k: v[-1] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
    query.pop("raw", None)
    query["dl"] = "1"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


_STREAMING = (
    "youtube.com",
    "youtu.be",
    "soundcloud.com",
    "spotify.com",
    "music.apple.com",
    "tiktok.com",
    "instagram.com",
    "bandcamp.com",
    "vimeo.com",
)


def join_sentences(*sentences: str) -> str:
    return " ".join(s.strip() for s in sentences if s and s.strip())


def link_advice(url: str, *, attach: str) -> str:
    """What to do instead of a link that gave a web page (or refused), by the site it is on.

    `attach` is the sentence on sending the file another way, which depends on the client.
    """
    host = _host(url)
    if _on(host, "claude.ai", "claude.com", "anthropic.com"):
        return (
            "Links to claude.ai (a chat, an artifact or a file in it) only open for someone signed "
            "in to Claude, so Audial can't download the file from one. " + attach
        )
    if _on(host, "chatgpt.com", "openai.com"):
        return (
            "Links to chatgpt.com only open for someone signed in to ChatGPT, so Audial can't "
            "download the file from one. " + attach
        )
    if _on(host, "drive.google.com", "docs.google.com"):
        direct = _drive_download(url)
        use = (
            f" ({direct})"
            if direct
            else " (https://drive.google.com/uc?export=download&id=FILE_ID)"
        )
        return (
            "A Google Drive share link opens Drive's preview page, not the file. Share the file "
            "as 'Anyone with the link', then use its direct download link" + use + ". " + attach
        )
    if _on(host, "dropbox.com", "dropboxusercontent.com"):
        return (
            "A Dropbox link with dl=0 opens Dropbox's preview page. Use the same link with dl=1 "
            f"({_dropbox_download(url)}). " + attach
        )
    if _on(host, "1drv.ms", "onedrive.live.com", "sharepoint.com"):
        return (
            "A OneDrive or SharePoint share link opens a preview page. Use the file's download "
            "link instead (add download=1 to a SharePoint link). " + attach
        )
    if _on(host, "wetransfer.com", "we.tl", "icloud.com", "box.com", "mega.nz"):
        return (
            f"Links to {host} open a download page, not the file. Download the file and share it "
            "another way. " + attach
        )
    if _on(host, *_STREAMING):
        return (
            f"{host} is a streaming site: its links are pages, and Audial can't take audio from "
            "them. Use an audio file the user has the rights to. " + attach
        )
    return join_sentences(
        "That usually means a share, preview or sign-in page. Use a link that downloads the file "
        "itself: opened in a private browser window, it starts a download instead of showing a "
        "page.",
        attach,
    )


def _kinds_wanted(kinds: frozenset[str]) -> str:
    if kinds <= MIDI_EXTENSIONS:
        return "a MIDI file (.mid)"
    if kinds <= JSON_EXTENSIONS:
        return "a JSON file"
    return f"an audio file ({AUDIO_KINDS})"


def _fix_for(what: str, kinds: frozenset[str]) -> str:
    """What to send instead of a file that is `what` (the kinds wanted are already named)."""
    if what.startswith("a ZIP") or what.endswith("archive"):
        return "If it holds the file, unzip it and send the file on its own."
    if what in (VIDEO, "an AVI video"):
        return (
            "Export the sound from the video as M4A, WAV or MP3 (most video and voice-memo apps "
            "can share or export audio only) and send that."
        )
    if what == "a MIDI file" and kinds & AUDIO_EXTENSIONS:
        return "Render or export the MIDI to audio first, and send that."
    if kinds <= MIDI_EXTENSIONS:
        return "Send the MIDI file itself."
    if kinds <= JSON_EXTENSIONS:
        return "Send the JSON file itself."
    return "Send the audio itself."


def refusal(
    what: str,
    *,
    label: str,
    kinds: frozenset[str],
    name: str | None = None,
    url: str | None = None,
    attach: str = "",
) -> str:
    """The whole message for a file that is `what`, not the `label` it was given as."""
    named = f" ({name})" if name else ""
    if what == WEB_PAGE and url:
        return join_sentences(
            f"The {label} link{named} gave {WEB_PAGE}, not the file.",
            link_advice(url, attach=attach),
            SAME_AGAIN,
        )
    if what == WEB_PAGE:
        return join_sentences(
            f"The {label}{named} is {WEB_PAGE}, not audio, even though its name says otherwise: a "
            "share, preview or sign-in page was saved instead of the file.",
            "Download the file itself and send that.",
            SAME_AGAIN,
        )
    return join_sentences(
        f"The {label}{named} is {what}, not {_kinds_wanted(kinds)}.",
        _fix_for(what, kinds),
        SAME_AGAIN,
    )


# --- the check ------------------------------------------------------------------------------------


def check(
    path: Path,
    kinds: frozenset[str],
    label: str,
    *,
    url: str | None = None,
    attach: str = "",
    rename: bool = True,
) -> Path:
    """`path` if its bytes fit `kinds`; renamed when they are audio of another kind; else refused.

    `url`: the link the file came from, for advice on that site. `rename`: whether the file may
    be renamed (a download in a job's folder may; a file on the user's own computer may not, and
    Audial converts it by its bytes anyway).
    """
    name = path.name
    # Audio and MIDI first, by the same check Claude's uploads use: a file it recognises is never
    # mistaken for anything else.
    kind = sniff(path)
    if kind is None:
        other = what_else(path)
        if other is not None and not (other == "JSON data" and kinds & JSON_EXTENSIONS):
            raise ValidationError(
                refusal(other, label=label, kinds=kinds, name=name, url=url, attach=attach)
            )
    elif kind == "midi":
        if not kinds & MIDI_EXTENSIONS:
            raise ValidationError(refusal("a MIDI file", label=label, kinds=kinds, name=name))
        return path
    elif not kinds & AUDIO_EXTENSIONS:
        raise ValidationError(refusal(f"{kind.upper()} audio", label=label, kinds=kinds, name=name))
    if not rename:
        return path
    suffix = path.suffix.lower()
    if kind is not None:
        right = EXTENSIONS[kind]
        if suffix == right or (kind == "aiff" and suffix == ".aif") or right not in kinds:
            return path
        return _renamed(path, right)
    # An MP4 or MOV that isn't branded M4A (a phone's recording, a video): Audial takes the
    # sound from it when it is named as M4A, and says so plainly when there is none.
    if _head(path, 12)[4:8] == b"ftyp" and suffix != ".m4a" and ".m4a" in kinds:
        return _renamed(path, ".m4a")
    return path


def _renamed(path: Path, suffix: str) -> Path:
    target = path.with_suffix(suffix)
    n = 1
    while target.exists():
        target = path.with_name(f"{path.stem}-{n}{suffix}")
        n += 1
    return path.rename(target)
