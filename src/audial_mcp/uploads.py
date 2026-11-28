"""Files a user attaches in Claude, sent to this server (Claude's file-upload extension).

Claude's contract is claude.com/docs/connectors/building/files, on the experimental MCP extension
`io.modelcontextprotocol/files` (protocol revision 2026-07-28). On `/claude/mcp` only, and only
for the accounts `AUDIAL_MCP_CLAUDE_UPLOADS` names, the server offers one tool, `upload_file`,
whose one argument is a file Claude sends:

1. Claude calls it with the file's name, type, size and digest, and no bytes. The server answers
   `upload_required`: one target, `PUT <public url>/claude/uploads/<token>`, and a `requestState`.
2. Anthropic's servers PUT the bytes there (`receive`): one file, one write, the declared size,
   within 30 minutes.
3. Claude calls the tool again with the same arguments and the `requestState`. The server checks
   the state, the call and the bytes (size, SHA-256, the file's own bytes), moves the file out of
   staging and returns an Audial file id, `upload:<random>`, bound to the caller's account.
4. Every tool argument that takes a link takes that id instead (`remote.fetch` resolves it), for
   the same account only, until the results expire (24 h).

The tool's calls go around `MCPServer`'s result conversion, which would turn the upload request
into an ordinary result (so Claude would send no file), and around its `requestState` boundary,
which would refuse a state it did not seal (`serve_on`).

Everything here lives in this process: targets, requestStates and ids in memory, the bytes in
the work folder. That is enough because the hosted server is one always-on instance
(`.do/app-mcp.yaml`, `instance_count: 1`); a restart forgets them, so it also clears the folder.
A second instance would need the records in shared storage first.

Limits, so that one account can neither fill the memory or disk nor push anyone else out: at
most `MAX_OPEN_UPLOADS` unfinished uploads per account; a requestState keeps a digest of the
call's arguments, which are capped, never the arguments themselves; every file counts at least
`MIN_CHARGE` bytes. Space is reserved when a file is asked for and refused when short; nothing
is deleted then. Only a confirmed upload frees space, and only from its own account's oldest
uploads. Every per-call step costs the same however many records other accounts hold.

Secrets: the upload URL (its token is the only authorization a PUT needs), the requestState and
an upload id never go into a log line or an error text. The access log, off anyway, is filtered
too (`RedactUploadLinks`).
"""

from __future__ import annotations

import base64
import contextlib
import copy
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

import anyio
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.request_state import RequestStateBoundary
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolRequestParams, Tool, ToolAnnotations
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

from audial_mcp.validation import ValidationError

log = logging.getLogger("audial_mcp")

FILES = "io.modelcontextprotocol/files"
MODERN_PROTOCOL = "2026-07-28"
UPLOAD_TOOL = "upload_file"
UPLOADS_PATH = "/claude/uploads"
ID_PREFIX = "upload:"

# The API refuses uploads over 100 MB (MiB), as `remote.MAX_INPUT_BYTES` does for links.
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
# Claude's doc: a target stays valid at least 20 minutes (a large file can arrive that late), and
# stops working before its requestState, which expires after about an hour.
TARGET_TTL_S = 30 * 60
STATE_TTL_S = 60 * 60
# Disk: App Platform gives 4 GiB, results take up to 2.5 GB, and a full disk replaces the
# container. Uploads asked for or stored take at most this much, per account and in all.
MAX_USER_BYTES = 300 * 1024 * 1024
MAX_STORE_BYTES = 1024 * 1024 * 1024
# What one file counts toward those caps at least, however small it says it is.
MIN_CHARGE = 1024 * 1024
# Unfinished uploads (asked for, not yet confirmed, still able to finish) per account.
MAX_OPEN_UPLOADS = 4
# The arguments of one call, as canonical JSON: room for a file's details and a long name.
MAX_ARGUMENTS_BYTES = 16 * 1024

MISSING_REQUIRED_CLIENT_CAPABILITY = -32021
INVALID_PARAMS = -32602

# What the file picker is told the tool takes (a hint: the bytes decide on the second call).
ACCEPT = (
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/vnd.wave",
    "audio/mpeg",
    "audio/mp3",
    "audio/aiff",
    "audio/x-aiff",
    "audio/flac",
    "audio/x-flac",
    "audio/mp4",
    "audio/x-m4a",
    "audio/m4a",
    "audio/ogg",
    "audio/aac",
    "audio/x-aac",
    "audio/midi",
    "audio/x-midi",
    "audio/mid",
)
# Also taken on the first call: what Claude sends for a type it can't name, and the non-audio
# names some systems give Ogg and MIDI.
_ALSO_ACCEPTED = frozenset({"application/octet-stream", "application/ogg", "application/x-midi"})

KINDS = "WAV, MP3, AIFF, FLAC, M4A, OGG, AAC or MIDI"
LIMITS = f"Files up to 100 MB: {KINDS.replace(' or ', ', or ')}."

# A file's kind (from its bytes) and the extension the SDK needs to tell it.
EXTENSIONS = {
    "wav": ".wav",
    "aiff": ".aiff",
    "flac": ".flac",
    "ogg": ".ogg",
    "mp3": ".mp3",
    "m4a": ".m4a",
    "aac": ".aac",
    "midi": ".mid",
}

# ISO base-media brands of M4A audio (major or compatible brand); any other brand is a video,
# a picture or something else again.
_M4A_BRANDS = frozenset({b"M4A ", b"M4B ", b"M4P ", b"F4A ", b"F4B "})

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

# What a person reads when a file is refused: one sentence they can act on.
NOT_A_FILE = "The file argument must be a file attached in Claude (with an id, mimeType and size)."
ONLY_FILE = "This tool takes only one argument, file: the file attached in Claude."
TOO_LONG = "The file's details are too long to be a file attached in Claude, so it was not taken."
BAD_DIGEST = "The file's digest must be a SHA-256 value."
DUPLICATE = "Two files in this call have the same id, so neither was taken."
INLINE = "This tool takes files by upload only, not inline, so attach the file to the chat instead."
EMPTY = "The file is empty, so there is nothing for Audial to work on."
TOO_BIG = "The file is over 100 MB, which is more than Audial takes; trim or compress it first."
WRONG_TYPE = f"Audial takes audio files and MIDI files ({KINDS}), and this file is not one."
TOO_MANY_OPEN = (
    f"This account already has {MAX_OPEN_UPLOADS} unfinished uploads, so this one was not "
    "started; let those finish, or try again in half an hour."
)
NO_ACCOUNT_SPACE = (
    "This account's upload space is taken by files still being uploaded, so this one was not "
    "started; let those finish, or give a link to the file instead."
)
NO_SHARED_SPACE = (
    "Audial's upload space, shared by everyone, is full right now, so the file was not taken; "
    "try again in a few minutes, or give a link to the file instead."
)
NOT_ARRIVED = "The file did not arrive, so nothing was saved; attach it and try again."
WRONG_SIZE = "The file that arrived is not the size of the one attached, so nothing was saved."
DIGEST_MISMATCH = "The file that arrived does not match the one attached, so nothing was saved."
NOT_AUDIO = f"That file is not audio or MIDI that Audial can read ({KINDS}), so it was not saved."
NOT_M4A = (
    "That file is an MP4 that is not M4A audio (a video, perhaps), so it was not saved; export "
    "the audio as M4A, WAV or MP3 and attach that."
)
NOT_SAVED = "The file arrived but could not be saved; attach it and try again."
FAILED = "The upload failed on Audial's side, so nothing was saved; attach the file and try again."
NO_SUCH_UPLOAD = (
    "There is no uploaded file with that id for this account: it may have expired. Upload the "
    "file again."
)
NOT_SIGNED_IN = "This call carries no Audial account, so nothing was taken."


# --- who sees the tool -------------------------------------------------------------------------


@dataclass(frozen=True)
class UploadGate:
    """Who `upload_file` is offered to: nobody (the default), these Audial user ids, or all."""

    everyone: bool = False
    users: frozenset[str] = frozenset()

    @property
    def on(self) -> bool:
        return self.everyone or bool(self.users)

    def allows(self, user_id: str | None) -> bool:
        return self.everyone or (bool(user_id) and user_id in self.users)

    def describe(self) -> str:
        if self.everyone:
            return "all"
        return f"{len(self.users)} account(s)" if self.users else "off"


# An Audial user id: a Firebase uid (28 characters), or a shorter custom one; never a word a
# person types for yes or no.
_USER_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{5,127}")
_NOT_USER_IDS = frozenset(
    {"enabled", "disabled", "enable", "disable", "everyone", "nobody", "default", "unset",
     "nothing", "allusers", "all-users"}
)  # fmt: skip


def parse_gate(raw: str | None) -> UploadGate:
    """`AUDIAL_MCP_CLAUDE_UPLOADS`: unset (or empty) or `off`, `all`, or Audial user ids,
    comma-separated. Anything else is a mistake that must stop the server, never turn uploads
    on: `ValueError`."""
    text = (raw or "").strip()
    if not text or text.lower() == "off":
        return UploadGate()
    if text.lower() == "all":
        return UploadGate(everyone=True)
    ids = [part.strip() for part in text.split(",") if part.strip()]
    if not ids or any(
        not _USER_ID_RE.fullmatch(i) or i.isdigit() or i.lower() in _NOT_USER_IDS for i in ids
    ):
        raise ValueError(
            "AUDIAL_MCP_CLAUDE_UPLOADS must be off, all, or Audial user ids separated by commas; "
            f"{raw!r} is none of these"
        )
    return UploadGate(users=frozenset(ids))


def caller_id() -> str | None:
    access = get_access_token()
    return access.subject if access is not None else None


# --- what the bytes are ------------------------------------------------------------------------

# MPEG audio bitrates (kbps) by (MPEG-1 or not, layer bits: 3 = I, 2 = II, 1 = III).
_MPEG1_I = (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448)
_MPEG1_II = (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384)
_MPEG1_III = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_MPEG2_I = (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256)
_MPEG2_II_III = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
_BITRATES = {
    (True, 3): _MPEG1_I,
    (True, 2): _MPEG1_II,
    (True, 1): _MPEG1_III,
    (False, 3): _MPEG2_I,
    (False, 2): _MPEG2_II_III,
    (False, 1): _MPEG2_II_III,
}
# Sample rates by version bits: 3 = MPEG-1, 2 = MPEG-2, 0 = MPEG-2.5.
_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def _mpeg_length(h: bytes) -> int | None:
    """The length of the MPEG audio frame whose header `h` starts with, or None."""
    if len(h) < 4 or h[0] != 0xFF or h[1] & 0xE0 != 0xE0:
        return None
    version, layer = (h[1] >> 3) & 0x03, (h[1] >> 1) & 0x03
    bitrate_index, rate_index, padding = h[2] >> 4, (h[2] >> 2) & 0x03, (h[2] >> 1) & 0x01
    # Reserved values, and the free-format bitrate (0), which can't be checked.
    if version == 1 or layer == 0 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    bitrate = _BITRATES[(version == 3, layer)][bitrate_index] * 1000
    rate = _RATES[version][rate_index]
    if layer == 3:
        return (12 * bitrate // rate + padding) * 4
    if layer == 1 and version != 3:
        return 72 * bitrate // rate + padding
    return 144 * bitrate // rate + padding


def _adts_length(h: bytes) -> int | None:
    """The length of the ADTS AAC frame whose header `h` starts with, or None."""
    if len(h) < 7 or h[0] != 0xFF or h[1] & 0xF6 != 0xF0 or (h[2] >> 2) & 0x0F > 12:
        return None
    length = (h[3] & 0x03) << 11 | h[4] << 3 | h[5] >> 5
    return length if length >= 7 else None


def _frames_at(file: BinaryIO, offset: int) -> str | None:
    """FLAC, or ADTS AAC or MPEG audio as two frames in a row, starting at `offset`."""
    file.seek(offset)
    head = file.read(10)
    if head[:4] == b"fLaC":
        return "flac"
    for kind, length_of in (("aac", _adts_length), ("mp3", _mpeg_length)):
        length = length_of(head)
        if length is None:
            continue
        file.seek(offset + length)
        following = file.read(10)
        # The next frame must start where this one ends, with the same version and layer
        # (or ADTS sync) and the same sample rate: random bytes almost never manage that.
        if length_of(following) is not None and (
            kind == "aac"
            or (following[1] & 0x1E, following[2] & 0x0C) == (head[1] & 0x1E, head[2] & 0x0C)
        ):
            return kind
        return None
    return None


def _ftyp_brands(head: bytes) -> list[bytes]:
    """The major and compatible brands of an ISO base-media `ftyp` box."""
    size = int.from_bytes(head[:4], "big")
    end = min(size if size >= 16 else 16, len(head))
    return [head[8:12]] + [head[i : i + 4] for i in range(16, end - 3, 4)]


def sniff(path: Path) -> str | None:
    """What a file is, from its own bytes: one of `EXTENSIONS`' kinds, or None."""
    try:
        with open(path, "rb") as file:
            head = file.read(4096)
            if len(head) < 12:
                return None
            if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
                return "wav"
            if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
                return "aiff"
            if head[:4] == b"fLaC":
                return "flac"
            if head[:4] == b"OggS":
                return "ogg"
            if head[:8] == b"MThd\x00\x00\x00\x06" and len(head) >= 14:
                return "midi"
            if head[4:8] == b"ftyp":
                return "m4a" if _M4A_BRANDS & set(_ftyp_brands(head)) else None
            if head[:3] == b"ID3":
                # An ID3v2 tag (size in four 7-bit bytes, plus a footer if flagged); then, after
                # any zero padding, the audio's own frames: nothing else makes it an MP3.
                if len(head) < 10 or any(b >= 0x80 for b in head[6:10]):
                    return None
                size = head[6] << 21 | head[7] << 14 | head[8] << 7 | head[9]
                offset = 10 + size + (10 if head[5] & 0x10 else 0)
                file.seek(offset)
                padding = file.read(4096)
                skipped = len(padding) - len(padding.lstrip(b"\0"))
                if skipped == len(padding):
                    return None
                return _frames_at(file, offset + skipped)
            return _frames_at(file, 0)
    except OSError:
        return None


def _is_iso_media(path: Path) -> bool:
    try:
        with open(path, "rb") as file:
            return file.read(12)[4:8] == b"ftyp"
    except OSError:
        return False


# --- the records -------------------------------------------------------------------------------


@dataclass(eq=False)
class _Pending:
    """One upload asked for: its requestState, its target and the call it was issued to."""

    state: str
    token: str
    user: str
    tool: str
    arguments: str  # SHA-256 (hex) of the call's arguments as canonical JSON
    slot: Path  # where the bytes go: a staging file that takes one write of `size` bytes
    size: int
    charge: int  # what it counts toward the caps: at least MIN_CHARGE
    target_expires: float
    expires: float
    status: str = "open"  # open -> writing -> done (a failed write goes back to open)
    sha256: str | None = None  # base64url, no padding, of the bytes received
    holding: bool = True  # its charge is reserved
    gone: bool = False  # finished, refused or expired: its record is forgotten


@dataclass(frozen=True)
class StoredUpload:
    """A file that passed every check, kept for its owner until it expires."""

    id: str
    user: str
    path: Path
    name: str  # a safe file name with the kind's extension, for a job's copy
    kind: str
    size: int
    charge: int
    expires: float


@dataclass(eq=False)
class _Account:
    """One account's records and what they count toward its cap."""

    pending: dict[str, _Pending] = field(default_factory=dict)  # by requestState
    stored: dict[str, StoredUpload] = field(default_factory=dict)  # by id, oldest first
    held: int = 0  # reserved by uploads asked for
    kept: int = 0  # taken by stored uploads


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normal(value: Any) -> Any:
    """A JSON value with numbers in one spelling: `52.0` is `52`, but `true` stays `true`."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {str(k): _normal(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normal(v) for v in value]
    return value


def _canonical(value: Any) -> str:
    """Canonical JSON: JSON instance equality (member order and number spelling don't matter)
    becomes string equality, so a digest of it binds the arguments as Claude's doc asks."""
    return json.dumps(_normal(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _digest(canonical: str) -> str:
    return hashlib.sha256(canonical.encode()).hexdigest()


def _equal(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode(), b.encode())


def _refusal(text: str) -> dict[str, Any]:
    # A valid `content` list: without one the SDK can drop isError (Claude's doc, Python notes).
    return {"resultType": "complete", "content": [{"type": "text", "text": text}], "isError": True}


def _bad_state() -> MCPError:
    # The same words whatever failed; never the value itself.
    return MCPError(
        INVALID_PARAMS, "Invalid or expired requestState", {"reason": "invalid_request_state"}
    )


def _file_input(value: Any) -> tuple[dict[str, Any] | None, str | None]:
    """The file argument checked against the doc's file object, or the refusal to send."""
    if not isinstance(value, dict):
        return None, NOT_A_FILE
    file_id, mime, size = value.get("id"), value.get("mimeType"), value.get("size")
    if not isinstance(file_id, str) or not 1 <= len(file_id) <= 128 or not isinstance(mime, str):
        return None, NOT_A_FILE
    if isinstance(size, bool) or not isinstance(size, (int, float)) or size < 0:
        return None, NOT_A_FILE
    if isinstance(size, float) and not size.is_integer():
        return None, NOT_A_FILE
    if value.get("name") is not None and not isinstance(value["name"], str):
        return None, NOT_A_FILE
    digest = value.get("digest")
    if digest is not None and not (
        isinstance(digest, dict)
        and digest.get("algorithm") == "sha-256"
        and isinstance(digest.get("value"), str)
    ):
        return None, BAD_DIGEST
    return {**value, "size": int(size)}, None


def _acceptable(mime: str) -> bool:
    base = mime.split(";", 1)[0].strip().lower()
    return base.startswith("audio/") or base in _ALSO_ACCEPTED


def _safe_name(name: str | None, kind: str) -> str:
    stem = _NAME_RE.sub("_", Path(name or "").stem).strip("._") or "upload"
    return f"{stem[:60]}{EXTENSIONS[kind]}"


def _declared(ctx: Any) -> Mapping[str, Any]:
    """What this call declares of the extension, read the way Claude's doc reads it: a call of
    an older revision declares nothing, and so does a `revision` this server doesn't know."""
    version = getattr(ctx, "protocol_version", None) or ""
    meta = getattr(ctx, "meta", None) if version >= MODERN_PROTOCOL else None
    caps = (
        meta.get("io.modelcontextprotocol/clientCapabilities")
        if isinstance(meta, Mapping)
        else None
    )
    extensions = caps.get("extensions") if isinstance(caps, Mapping) else None
    settings = extensions.get(FILES) if isinstance(extensions, Mapping) else None
    if not isinstance(settings, Mapping) or "revision" in settings:
        return {}
    return settings


def _undeclared_upload() -> MCPError:
    return MCPError(
        MISSING_REQUIRED_CLIENT_CAPABILITY,
        "This app can't send files to this connector, so the tool didn't run.",
        {"requiredCapabilities": {"extensions": {FILES: {"upload": {}}}}},
    )


# --- the board ---------------------------------------------------------------------------------


class UploadBoard:
    """Targets, requestStates and uploaded files, by their secrets, in this process.

    `clock` is wall time (tests replace it). Every record of a kind lives the same time, so
    each table is in expiry order and a sweep pops only what has expired; everything else a
    call does touches its own records or its own account's.
    """

    def __init__(
        self,
        root: Path,
        public_url: str,
        ttl_s: int,
        gate: UploadGate,
        *,
        clock: Callable[[], float] = time.time,
    ):
        # The records live in memory, so whatever an earlier process left here can never be
        # finished or used again.
        shutil.rmtree(root, ignore_errors=True)
        self.staging = root / "staging"
        self.store = root / "store"
        for folder in (root, self.staging, self.store):
            folder.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                os.chmod(folder, 0o700)
        self.public_url = public_url
        self.ttl_s = ttl_s
        self.gate = gate
        self.clock = clock
        self._lock = threading.Lock()
        # Each in the order it was made, which is the order it expires in.
        self._targets: dict[str, _Pending] = {}  # by token, while the link can take bytes
        self._pending: dict[str, _Pending] = {}  # by requestState
        self._stored: dict[str, StoredUpload] = {}  # by id
        self._accounts: dict[str, _Account] = {}
        self._held = 0  # reserved by every account
        self._kept = 0  # taken by every stored upload

    def visible_to(self, user_id: str | None) -> bool:
        return self.gate.allows(user_id)

    def stored_count(self) -> int:
        with self._lock:
            return len(self._stored)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    # The tool ------------------------------------------------------------------------------

    def tool(self, meta: dict[str, Any] | None = None) -> Tool:
        """`upload_file` as `tools/list` shows it: the doc's file object, copied exactly."""
        file_schema = {
            "type": "object",
            "description": f"The audio or MIDI file the user attached. {LIMITS}",
            "x-mcp-file": {"accept": list(ACCEPT), "maxSize": MAX_UPLOAD_BYTES},
            "properties": {
                "id": {"type": "string", "minLength": 1, "maxLength": 128},
                "name": {"type": "string"},
                "mimeType": {"type": "string"},
                "size": {"type": "integer", "minimum": 0},
                "digest": {
                    "type": "object",
                    "properties": {
                        "algorithm": {"const": "sha-256"},
                        "value": {"type": "string"},
                    },
                    "required": ["algorithm", "value"],
                },
            },
            "required": ["id", "mimeType", "size"],
        }
        hours = max(1, self.ttl_s // 3600)
        description = (
            "Upload an audio or MIDI file the user attached in Claude, so Audial's tools can "
            f"use it. {LIMITS} Returns an Audial file id (upload:...), valid for {hours} h: give "
            "it to any Audial tool in place of a link to the file, in its file argument's "
            "download_url and file_id. Uploading starts no job and costs no run."
        )
        return Tool(
            name=UPLOAD_TOOL,
            title="Upload a file",
            description=description,
            input_schema={
                "type": "object",
                "properties": {"file": file_schema},
                "required": ["file"],
            },
            annotations=ToolAnnotations(
                title="Upload a file",
                read_only_hint=False,
                destructive_hint=True,
                open_world_hint=False,
                idempotent_hint=False,
            ),
            _meta=meta,
        )

    def serve_on(self, low: Any) -> None:
        """Serve `upload_file` on a low-level `Server` (the Claude endpoint's).

        Advertises the extension in `server/discover`; answers the tool's `tools/call` itself,
        so the upload request reaches Claude unchanged (`MCPServer` would turn it into an
        ordinary result); and lets its `requestState` past `MCPServer`'s boundary, which
        refuses any state it did not seal. Every other tool and call goes on as before.
        """
        low.extensions[FILES] = {"upload": {}}
        entry = low.get_request_handler("tools/call")
        assert entry is not None

        async def tools_call(ctx: Any, params: CallToolRequestParams) -> Any:
            if params.name == UPLOAD_TOOL and self.visible_to(caller_id()):
                return await self.handle(ctx, params)
            return await entry.handler(ctx, params)

        low.add_request_handler("tools/call", CallToolRequestParams, tools_call)
        low.middleware[:] = [
            _PassUploads(m) if isinstance(m, RequestStateBoundary) else m for m in low.middleware
        ]

    async def handle(self, ctx: Any, params: CallToolRequestParams) -> dict[str, Any]:
        """One `tools/call` of `upload_file`: the first call, or the second (`requestState`)."""
        try:
            user = caller_id()
            if not user:
                return _refusal(NOT_SIGNED_IN)
            arguments = params.arguments if isinstance(params.arguments, dict) else {}
            can_upload = isinstance(_declared(ctx).get("upload"), dict)
            if params.request_state is not None:
                # The state and what it binds come first: a second call that differs from its
                # first, in any way, is a changed call (-32602), whatever its file looks like.
                return self._second_call(
                    user, params.name, arguments, params.request_state, can_upload
                )
            return self._first_call(user, params.name, arguments, can_upload=can_upload)
        except MCPError:
            raise
        except Exception as exc:  # noqa: BLE001 — its text could quote a link: the type only
            log.warning("upload_file failed (%s)", type(exc).__name__)
            return _refusal(FAILED)

    def _first_call(
        self,
        user: str,
        tool: str,
        arguments: dict[str, Any],
        _file: Any = None,
        *,
        can_upload: bool = True,
    ) -> dict[str, Any]:
        """Take the file's details and answer with one target and a requestState."""
        if set(arguments) != {"file"}:
            log.info("upload_file: refused a call with arguments other than file")
            return _refusal(ONLY_FILE if "file" in arguments else NOT_A_FILE)
        file, problem = _file_input(arguments["file"])
        if problem is not None or file is None:
            log.info("upload_file: refused a call whose file argument is malformed")
            return _refusal(problem or NOT_A_FILE)
        canonical = _canonical(arguments)
        if len(canonical) > MAX_ARGUMENTS_BYTES:
            log.info("upload_file: refused a call whose arguments are too long")
            return _refusal(TOO_LONG)
        inputs = [file]
        # No file to send and nothing declared to send it with: the call can't go ahead.
        if not can_upload and any(f["size"] > 0 and "data" not in f for f in inputs):
            raise _undeclared_upload()
        if len({f["id"] for f in inputs}) != len(inputs):
            return _refusal(DUPLICATE)
        if "data" in file:
            return _refusal(INLINE)
        size = file["size"]
        if size == 0:
            return _refusal(EMPTY)
        if size > MAX_UPLOAD_BYTES:
            return _refusal(TOO_BIG)
        if not _acceptable(file["mimeType"]):
            log.info("upload_file: refused a file that is not audio or MIDI by its type")
            return _refusal(WRONG_TYPE)
        charge = max(size, MIN_CHARGE)
        with self._lock:
            self._sweep()
            account = self._accounts.get(user)
            if account is not None:
                unfinished = sum(1 for p in account.pending.values() if p.holding)
                if unfinished >= MAX_OPEN_UPLOADS:
                    log.info("upload_file: refused a file: too many unfinished uploads")
                    return _refusal(TOO_MANY_OPEN)
            # Stored uploads don't count against the account here: a confirmed upload makes
            # room among them. Nothing is deleted to make room now.
            if (account.held if account is not None else 0) + charge > MAX_USER_BYTES:
                log.info("upload_file: refused a file: the account's upload space is held")
                return _refusal(NO_ACCOUNT_SPACE)
            if self._held + self._kept + charge > MAX_STORE_BYTES:
                log.warning("upload_file: refused a file: the shared upload space is full")
                return _refusal(NO_SHARED_SPACE)
            now = self.clock()
            pending = _Pending(
                state=secrets.token_urlsafe(32),
                token=secrets.token_urlsafe(32),
                user=user,
                tool=tool,
                arguments=_digest(canonical),
                slot=self.staging / secrets.token_urlsafe(16),
                size=size,
                charge=charge,
                target_expires=now + TARGET_TTL_S,
                expires=now + STATE_TTL_S,
            )
            account = account or self._accounts.setdefault(user, _Account())
            self._targets[pending.token] = pending
            self._pending[pending.state] = pending
            account.pending[pending.state] = pending
            account.held += charge
            self._held += charge
        log.info("upload_file: asked for a file of %d bytes", size)
        upload = {
            "fileId": file["id"],
            "url": f"{self.public_url}{UPLOADS_PATH}/{pending.token}",
            # The body is the file: this tells any JSON parser on the way to leave it alone.
            "headers": {"Content-Type": "application/octet-stream"},
            "credentials": "omit",
            "expiresAt": _iso(pending.target_expires),
        }
        return {"resultType": "upload_required", "uploads": [upload], "requestState": pending.state}

    def _second_call(
        self, user: str, tool: str, arguments: dict[str, Any], state: Any, can_upload: bool
    ) -> dict[str, Any]:
        """Claude's doc, in order: the state, the call, the file, one use, then the result."""
        try:
            digest = _digest(_canonical(arguments))
        except (TypeError, ValueError):
            raise _bad_state() from None
        with self._lock:
            self._sweep()
            pending = self._pending.get(state) if isinstance(state, str) else None
            if pending is None:
                log.info("upload_file: refused an unknown, expired or used requestState")
                raise _bad_state()
            if (
                pending.tool != tool
                or not _equal(pending.user, user)
                or not _equal(pending.arguments, digest)
            ):
                log.info("upload_file: refused a second call that differs from the first")
                raise _bad_state()
            # The same arguments as the first call, which passed every check of them; only the
            # declaration is this request's own.
            if not can_upload:
                raise _undeclared_upload()
            # One use: from here this requestState names nothing, whatever the bytes say.
            self._forget(pending, keep_charge=True)
        file = arguments["file"]
        problem, kind = self._check(pending, file)
        if problem is not None:
            log.info("upload_file: refused the bytes that arrived")
            with self._lock:
                self._release(pending)
            with contextlib.suppress(OSError):
                pending.slot.unlink(missing_ok=True)
            return _refusal(problem)
        assert kind is not None
        with self._lock:
            try:
                path = self.store / f"{secrets.token_urlsafe(16)}{EXTENSIONS[kind]}"
                os.replace(pending.slot, path)
            except OSError as exc:
                log.warning("upload_file: could not finalize a file (%s)", type(exc).__name__)
                self._release(pending)
                return _refusal(NOT_SAVED)
            stored = self._keep(pending, path, _safe_name(file.get("name"), kind), kind)
        log.info("upload_file: stored a %s file of %d bytes", kind, stored.size)
        return self._stored_result(stored)

    def _check(self, pending: _Pending, file: dict[str, Any]) -> tuple[str | None, str | None]:
        """Did the bytes arrive, whole, matching the digest, as audio or MIDI? The staged file
        takes no more writes once in, so it is read without the lock."""
        if pending.status != "done" or pending.sha256 is None:
            return NOT_ARRIVED, None
        try:
            size = pending.slot.stat().st_size
        except OSError:
            return NOT_ARRIVED, None
        if size != pending.size:
            return WRONG_SIZE, None
        digest = file.get("digest")
        if isinstance(digest, dict) and isinstance(digest.get("value"), str):
            if not _equal(digest["value"].rstrip("="), pending.sha256):
                return DIGEST_MISMATCH, None
        kind = sniff(pending.slot)
        if kind is None:
            return (NOT_M4A if _is_iso_media(pending.slot) else NOT_AUDIO), None
        return None, kind

    def _keep(self, pending: _Pending, path: Path, name: str, kind: str) -> StoredUpload:
        """A confirmed upload: its reservation becomes its place in the store, and only now,
        only if the account is over its cap, the account's own oldest uploads go."""
        # Released first: giving the reservation back can tidy away an account left empty.
        self._release(pending)
        account = self._accounts.setdefault(pending.user, _Account())
        stored = StoredUpload(
            id=ID_PREFIX + secrets.token_urlsafe(24),
            user=pending.user,
            path=path,
            name=name,
            kind=kind,
            size=pending.size,
            charge=pending.charge,
            expires=self.clock() + self.ttl_s,
        )
        self._stored[stored.id] = stored
        account.stored[stored.id] = stored
        account.kept += stored.charge
        self._kept += stored.charge
        while account.kept + account.held > MAX_USER_BYTES:
            oldest = next(iter(account.stored.values()))
            if oldest is stored:
                break
            self._drop(oldest)
        return stored

    def _stored_result(self, stored: StoredUpload) -> dict[str, Any]:
        hours = max(1, self.ttl_s // 3600)
        handle = json.dumps({"download_url": stored.id, "file_id": stored.id})
        size = (
            f"{stored.size / (1024 * 1024):.1f} MB"
            if stored.size >= 1024 * 1024
            else f"{stored.size:,} bytes"
        )
        text = (
            f"Uploaded {stored.name} ({size}). Its Audial file id is {stored.id}, valid for "
            f"{hours} h. Give it to any Audial tool in place of a link to the file, as the file "
            f"argument: {handle}."
        )
        return {
            "resultType": "complete",
            "content": [{"type": "text", "text": text}],
            "structuredContent": {
                "file_id": stored.id,
                "name": stored.name,
                "kind": stored.kind,
                "size_bytes": stored.size,
                "expires_at": _iso(stored.expires),
            },
            "isError": False,
        }

    # The bytes ------------------------------------------------------------------------------

    async def receive(self, request: Request) -> Response:
        """PUT <public url>/claude/uploads/<token>: one file's bytes, once.

        No MCP sign-in: the token is the authorization. Unknown, expired or used: 404. The
        Content-Length must be the declared size; fewer or more bytes than that is a 400 and
        nothing stays behind, and the target can take another try until it expires. The 200
        comes only once the whole file is on disk. Never a redirect, and an empty body.
        """
        pending = self._claim(request.path_params.get("token", ""))
        if pending is None:
            return PlainTextResponse("This upload link has expired or was already used.", 404)
        done = False
        try:
            length = request.headers.get("content-length", "")
            encoding = request.headers.get("content-encoding", "").strip().lower()
            if (
                not length.isdigit()
                or int(length) != pending.size
                or pending.size > MAX_UPLOAD_BYTES
                or encoding not in ("", "identity")
            ):
                log.info("upload: refused a transfer whose length is not the declared size")
                return PlainTextResponse("The body must be the declared file, exactly.", 400)
            received = 0
            digest = hashlib.sha256()
            # Claude allows the longer of 80 s, or 30 s plus 1 s per 4 MiB; past that (and a
            # margin) the transfer has failed anyway, so the connection is not held.
            deadline = max(80.0, 30.0 + pending.size / (4 * 1024 * 1024)) + 10.0
            with anyio.fail_after(deadline), open(pending.slot, "xb") as out:
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > pending.size:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                if received == pending.size:
                    out.flush()
                    await anyio.to_thread.run_sync(os.fsync, out.fileno())
            if received != pending.size:
                log.info("upload: refused a transfer of another size than declared")
                return PlainTextResponse("The body must be the declared file, exactly.", 400)
            done = self._written(pending, _b64url(digest.digest()))
            if not done:
                return PlainTextResponse("This upload link has expired.", 404)
            log.info("upload: received %d bytes", received)
            return Response(status_code=200)
        except Exception as exc:  # noqa: BLE001 — its text could quote the link: the type only
            log.warning("upload: transfer failed (%s)", type(exc).__name__)
            return PlainTextResponse("The upload failed.", 400)
        finally:
            if not done:
                self._unwritten(pending)

    def _claim(self, token: str) -> _Pending | None:
        """The upload `token` names, if its link can take a write now; it is then being
        written."""
        if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
            return None
        with self._lock:
            self._sweep()
            pending = self._targets.get(token)
            if pending is None or pending.status != "open" or pending.gone:
                return None
            pending.status = "writing"
            return pending

    def _written(self, pending: _Pending, sha256: str) -> bool:
        with self._lock:
            if pending.status != "writing" or pending.gone:
                return False
            pending.status, pending.sha256 = "done", sha256
            # One write per link: once the file is in, the token names nothing.
            self._targets.pop(pending.token, None)
            return True

    def _unwritten(self, pending: _Pending) -> None:
        """A failed write: nothing half-written stays, and the link can be tried again."""
        with contextlib.suppress(OSError):
            pending.slot.unlink(missing_ok=True)
        with self._lock:
            if pending.status == "writing":
                pending.status = "open"
                # Its link expired during the write: no bytes can come now.
                if pending.token not in self._targets:
                    self._release(pending)

    # Using an upload ------------------------------------------------------------------------

    def resolve(self, upload_id: Any, user_id: str | None) -> StoredUpload | None:
        """The upload `upload_id` names, for its owner; for anyone else it does not exist."""
        with self._lock:
            self._sweep()
            return self._lookup(upload_id, user_id)

    def materialize(
        self, upload_id: str, user_id: str | None, folder: Path, kinds: frozenset[str], label: str
    ) -> Path:
        """The upload as a file in a job's input folder (`remote.fetch`, in a worker thread).

        A hard link, so the job keeps its bytes even if the upload expires meanwhile, and the
        job's folder going takes nothing from the upload. Where a link can't be made, a copy,
        made from a file opened under the lock and copied outside it.
        """
        with self._lock:
            self._sweep()
            stored = self._lookup(upload_id, user_id)
            if stored is None:
                raise ValidationError(NO_SUCH_UPLOAD)
            if stored.path.suffix not in kinds:
                what = "a MIDI file" if stored.kind == "midi" else f"{stored.kind.upper()} audio"
                allowed = ", ".join(sorted(kinds))
                raise ValidationError(
                    f"The uploaded file is {what}, but this needs a {label} ({allowed})."
                )
            target = folder / stored.name
            n = 1
            while target.exists():
                target = target.with_name(f"{Path(stored.name).stem}-{n}{target.suffix}")
                n += 1
            try:
                os.link(stored.path, target)
                return target
            except OSError:
                pass
            # An open file keeps its bytes even if the upload is dropped before the copy.
            try:
                source = open(stored.path, "rb")
            except OSError:
                raise ValidationError(NO_SUCH_UPLOAD) from None
        with source, open(target, "xb") as out:
            shutil.copyfileobj(source, out)
        return target

    def _lookup(self, upload_id: Any, user_id: str | None) -> StoredUpload | None:
        stored = self._stored.get(upload_id) if isinstance(upload_id, str) else None
        if stored is None or not user_id or not _equal(stored.user, user_id):
            return None
        return stored

    # Housekeeping (with the lock held) --------------------------------------------------------

    def _sweep(self) -> None:
        """Expire what is due: each table is in expiry order, so only expired records are
        touched."""
        now = self.clock()
        while self._targets:
            pending = next(iter(self._targets.values()))
            if pending.target_expires > now:
                break
            del self._targets[pending.token]
            # Nothing written and no write under way: no bytes can come any more.
            if pending.status == "open":
                self._release(pending)
        while self._pending:
            pending = next(iter(self._pending.values()))
            if pending.expires > now:
                break
            self._forget(pending)
            # Staged bytes no second call finalized.
            with contextlib.suppress(OSError):
                pending.slot.unlink(missing_ok=True)
        while self._stored:
            stored = next(iter(self._stored.values()))
            if stored.expires > now:
                break
            self._drop(stored)

    def _release(self, pending: _Pending) -> None:
        """Give back what `pending` reserved, once."""
        if not pending.holding:
            return
        pending.holding = False
        account = self._accounts.get(pending.user)
        if account is not None:
            account.held -= pending.charge
            self._tidy(pending.user, account)
        self._held -= pending.charge

    def _forget(self, pending: _Pending, *, keep_charge: bool = False) -> None:
        """Take `pending` out of every table (its bytes stay where they are)."""
        pending.gone = True
        self._pending.pop(pending.state, None)
        self._targets.pop(pending.token, None)
        account = self._accounts.get(pending.user)
        if account is not None:
            account.pending.pop(pending.state, None)
        if not keep_charge:
            self._release(pending)

    def _drop(self, stored: StoredUpload) -> None:
        self._stored.pop(stored.id, None)
        account = self._accounts.get(stored.user)
        if account is not None and account.stored.pop(stored.id, None) is not None:
            account.kept -= stored.charge
            self._kept -= stored.charge
            self._tidy(stored.user, account)
        with contextlib.suppress(OSError):
            stored.path.unlink(missing_ok=True)

    def _tidy(self, user: str, account: _Account) -> None:
        if not account.pending and not account.stored and account.held <= 0:
            self._accounts.pop(user, None)


class _PassUploads:
    """`MCPServer`'s requestState boundary, except for `upload_file`, whose requestState is this
    server's own record id (Claude's doc: the boundary refuses the second call)."""

    def __init__(self, boundary: RequestStateBoundary):
        self.boundary = boundary

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        params = ctx.params if isinstance(ctx.params, Mapping) else {}
        if ctx.method == "tools/call" and params.get("name") == UPLOAD_TOOL:
            return await call_next(ctx)
        return await self.boundary(ctx, call_next)


# --- logs --------------------------------------------------------------------------------------

_LINK_RE = re.compile(re.escape(UPLOADS_PATH + "/") + r"[^\s\"'?#/]+")
_ID_RE = re.compile(re.escape(ID_PREFIX) + r"[A-Za-z0-9_-]{8,}")


def redact(text: str) -> str:
    """Upload links' tokens out of a line of text."""
    return _LINK_RE.sub(f"{UPLOADS_PATH}/<redacted>", text)


def redact_ids(text: str) -> str:
    """Upload ids out of a line of text."""
    return _ID_RE.sub(f"{ID_PREFIX}<redacted>", text)


class RedactUploadLinks(logging.Filter):
    """Keeps upload tokens out of a log, uvicorn's access log above all.

    The access log is off (`server._serve_http`), but would print each request's path, and an
    upload link's path is its only authorization.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and UPLOADS_PATH in record.msg:
            record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact(arg) if isinstance(arg, str) and UPLOADS_PATH in arg else arg
                for arg in record.args
            )
        elif isinstance(record.args, Mapping):
            record.args = {
                key: redact(arg) if isinstance(arg, str) and UPLOADS_PATH in arg else arg
                for key, arg in record.args.items()
            }
        return True


def uvicorn_log_config() -> dict[str, Any]:
    """uvicorn's own logging config, with `RedactUploadLinks` on its loggers and handlers."""
    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["redact_upload_links"] = {
        "()": f"{__name__}.RedactUploadLinks"
    }
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = config.setdefault("loggers", {}).setdefault(name, {})
        logger["filters"] = [*logger.get("filters", []), "redact_upload_links"]
    for handler in config.get("handlers", {}).values():
        handler["filters"] = [*handler.get("filters", []), "redact_upload_links"]
    return config


__all__ = [
    "FILES",
    "ID_PREFIX",
    "MAX_UPLOAD_BYTES",
    "UPLOADS_PATH",
    "UPLOAD_TOOL",
    "RedactUploadLinks",
    "StoredUpload",
    "UploadBoard",
    "UploadGate",
    "parse_gate",
    "redact",
    "redact_ids",
    "sniff",
    "uvicorn_log_config",
]
