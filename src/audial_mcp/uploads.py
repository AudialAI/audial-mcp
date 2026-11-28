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
   the state, the call and the bytes (size, SHA-256, magic bytes), moves the file out of staging
   and returns an Audial file id, `upload:<random>`, bound to the caller's Audial account.
4. Every tool argument that takes a link takes that id instead (`remote.fetch` resolves it), for
   the same account only, until the results expire (24 h).

The tool's calls go around `MCPServer`'s result conversion, which would turn the upload request
into an ordinary result (so Claude would send no file), and around its `requestState` boundary,
which would refuse a state it did not seal (`serve_on`).

Everything here lives in this process: targets, requestStates and ids in memory, the bytes in
the work folder. That is enough because the hosted server is one always-on instance
(`.do/app-mcp.yaml`, `instance_count: 1`); a restart forgets them, so it also clears the folder.
A second instance would need the records in shared storage first.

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
import os
import re
import secrets
import shutil
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
# container. Uploads waiting or stored take at most this much, per account and in all; past it
# the oldest stored uploads go first (the account's own, then anyone's).
MAX_USER_BYTES = 300 * 1024 * 1024
MAX_STORE_BYTES = 1024 * 1024 * 1024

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

# ISO base-media brands that are pictures, not M4A.
_IMAGE_BRANDS = frozenset(
    {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs", b"mif1", b"msf1",
     b"avif", b"avis", b"crx "}
)  # fmt: skip

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

# What a person reads when a file is refused: one sentence they can act on.
NOT_A_FILE = "The file argument must be a file attached in Claude (with an id, mimeType and size)."
BAD_DIGEST = "The file's digest must be a SHA-256 value."
DUPLICATE = "Two files in this call have the same id, so neither was taken."
INLINE = "This tool takes files by upload only, not inline, so attach the file to the chat instead."
EMPTY = "The file is empty, so there is nothing for Audial to work on."
TOO_BIG = "The file is over 100 MB, which is more than Audial takes; trim or compress it first."
WRONG_TYPE = f"Audial takes audio files and MIDI files ({KINDS}), and this file is not one."
NO_SPACE = (
    "Audial's upload space for this account is full right now, so the file was not taken; "
    "try again in a few minutes, or give a link to the file instead."
)
NOT_ARRIVED = "The file did not arrive, so nothing was saved; attach it and try again."
WRONG_SIZE = "The file that arrived is not the size of the one attached, so nothing was saved."
DIGEST_MISMATCH = "The file that arrived does not match the one attached, so nothing was saved."
NOT_AUDIO = f"That file is not audio or MIDI that Audial can read ({KINDS}), so it was not saved."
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


def parse_gate(raw: str | None) -> UploadGate:
    """`AUDIAL_MCP_CLAUDE_UPLOADS`: unset or `off`, `all`, or Audial user ids, comma-separated."""
    text = (raw or "").strip()
    if not text or text.lower() == "off":
        return UploadGate()
    if text.lower() == "all":
        return UploadGate(everyone=True)
    return UploadGate(users=frozenset(part.strip() for part in text.split(",") if part.strip()))


def caller_id() -> str | None:
    access = get_access_token()
    return access.subject if access is not None else None


# --- what the bytes are ------------------------------------------------------------------------


def _frame_kind(head: bytes) -> str | None:
    """FLAC, ADTS AAC or MPEG audio, from the bytes where the audio itself starts."""
    if head[:4] == b"fLaC":
        return "flac"
    if len(head) < 3 or head[0] != 0xFF:
        return None
    layer = (head[1] >> 1) & 0x03
    if head[1] & 0xF0 == 0xF0 and layer == 0:
        return "aac"  # ADTS: a 12-bit sync and layer 00
    version, bitrate, rate = (head[1] >> 3) & 0x03, head[2] >> 4, (head[2] >> 2) & 0x03
    if head[1] & 0xE0 == 0xE0 and version != 1 and layer != 0 and bitrate != 0x0F and rate != 3:
        return "mp3"  # an MPEG audio frame header with no reserved values
    return None


def sniff(path: Path) -> str | None:
    """What a file is, from its first bytes: one of `EXTENSIONS`' kinds, or None."""
    try:
        with open(path, "rb") as file:
            head = file.read(64)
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
                return None if head[8:12] in _IMAGE_BRANDS else "m4a"
            if head[:3] == b"ID3" and len(head) >= 10 and all(b < 0x80 for b in head[6:10]):
                # An ID3v2 tag (size in four 7-bit bytes, plus a footer if flagged), then audio.
                size = head[6] << 21 | head[7] << 14 | head[8] << 7 | head[9]
                file.seek(10 + size + (10 if head[5] & 0x10 else 0))
                return _frame_kind(file.read(16)) or "mp3"
            return _frame_kind(head)
    except OSError:
        return None


# --- the records -------------------------------------------------------------------------------


@dataclass
class _Target:
    """Where one file's bytes go: a staging file that takes one write of `size` bytes."""

    slot: Path
    size: int
    expires: float
    state: str = "open"  # open -> writing -> done (a failed write goes back to open)
    sha256: str | None = None  # base64url, no padding, of the bytes received


@dataclass
class _Pending:
    """What a requestState stands for: the call it was issued to, and its file's target."""

    tool: str
    arguments: str  # canonical JSON
    user: str
    target: _Target
    expires: float
    used: bool = False


@dataclass(frozen=True)
class StoredUpload:
    """A file that passed every check, kept for its owner until it expires."""

    id: str
    user: str
    path: Path
    name: str  # a safe file name with the kind's extension, for a job's copy
    kind: str
    size: int
    expires: float


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _same(a: Any, b: Any) -> bool:
    """JSON instance equality: member order and number spelling don't matter, but `true` is not
    `1` (as Python's `True == 1` would have it)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    return type(a) is type(b) and a == b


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


# --- the board ---------------------------------------------------------------------------------


class UploadBoard:
    """Targets, requestStates and uploaded files, by their secrets, in this process.

    `clock` is wall time (tests replace it). Every lookup sweeps first, so what has expired is
    gone, bytes included, by the next call or PUT.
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
        self._targets: dict[str, _Target] = {}  # by token
        self._pending: dict[str, _Pending] = {}  # by requestState
        self._stored: dict[str, StoredUpload] = {}  # by id, oldest first

    def visible_to(self, user_id: str | None) -> bool:
        return self.gate.allows(user_id)

    def stored_count(self) -> int:
        with self._lock:
            return len(self._stored)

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
            files = [arguments.get("file")]
            checked = [_file_input(value) for value in files]
            problems = [problem for _file, problem in checked if problem]
            if problems:
                log.info("upload_file: refused a call whose file argument is malformed")
                return _refusal(problems[0])
            inputs = [file for file, _problem in checked if file is not None]
            # No file to send and nothing declared to send it with: the call can't go ahead.
            can_upload = isinstance(_declared(ctx).get("upload"), dict)
            if not can_upload and any(f["size"] > 0 and "data" not in f for f in inputs):
                raise MCPError(
                    MISSING_REQUIRED_CLIENT_CAPABILITY,
                    "This app can't send files to this connector, so the tool didn't run.",
                    {"requiredCapabilities": {"extensions": {FILES: {"upload": {}}}}},
                )
            if len({f["id"] for f in inputs}) != len(inputs):
                return _refusal(DUPLICATE)
            [file] = inputs
            if "data" in file:
                return _refusal(INLINE)
            if file["size"] == 0:
                return _refusal(EMPTY)
            if params.request_state is not None:
                return self._second_call(user, params.name, arguments, file, params.request_state)
            return self._first_call(user, params.name, arguments, file)
        except MCPError:
            raise
        except Exception as exc:  # noqa: BLE001 — its text could quote a link: the type only
            log.warning("upload_file failed (%s)", type(exc).__name__)
            return _refusal(FAILED)

    def _first_call(
        self, user: str, tool: str, arguments: dict[str, Any], file: dict[str, Any]
    ) -> dict[str, Any]:
        """Take the file's details and answer with one target and a requestState."""
        size = file["size"]
        if size > MAX_UPLOAD_BYTES:
            return _refusal(TOO_BIG)
        if not _acceptable(file["mimeType"]):
            log.info("upload_file: refused a file that is not audio or MIDI by its type")
            return _refusal(WRONG_TYPE)
        canonical = _canonical(arguments)
        with self._lock:
            self._sweep()
            if not self._make_room(user, size):
                log.warning("upload_file: refused a file for want of upload space")
                return _refusal(NO_SPACE)
            now = self.clock()
            token, state = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            target = _Target(
                slot=self.staging / secrets.token_urlsafe(16), size=size, expires=now + TARGET_TTL_S
            )
            self._targets[token] = target
            self._pending[state] = _Pending(
                tool=tool,
                arguments=canonical,
                user=user,
                target=target,
                expires=now + STATE_TTL_S,
            )
        log.info("upload_file: asked for a file of %d bytes", size)
        upload = {
            "fileId": file["id"],
            "url": f"{self.public_url}{UPLOADS_PATH}/{token}",
            # The body is the file: this tells any JSON parser on the way to leave it alone.
            "headers": {"Content-Type": "application/octet-stream"},
            "credentials": "omit",
            "expiresAt": _iso(target.expires),
        }
        return {"resultType": "upload_required", "uploads": [upload], "requestState": state}

    def _second_call(
        self, user: str, tool: str, arguments: dict[str, Any], file: dict[str, Any], state: Any
    ) -> dict[str, Any]:
        """Claude's doc, in order: the state, the call, the file, one use, then the result."""
        with self._lock:
            self._sweep()
            call = self._pending.get(state) if isinstance(state, str) else None
            if call is None or call.used:
                log.info("upload_file: refused an unknown, expired or used requestState")
                raise _bad_state()
            if (
                call.tool != tool
                or not _equal(call.user, user)
                or not _same(json.loads(call.arguments), arguments)
            ):
                log.info("upload_file: refused a second call that differs from the first")
                raise _bad_state()
            target = call.target
            problem, kind = self._check(target, file)
            if problem is not None:
                log.info("upload_file: refused the bytes that arrived")
                return _refusal(problem)
            call.used = True
            assert kind is not None
            try:
                path = self.store / f"{secrets.token_urlsafe(16)}{EXTENSIONS[kind]}"
                os.replace(target.slot, path)
            except OSError as exc:
                # The staged bytes stay until the requestState expires, as the doc asks.
                log.warning("upload_file: could not finalize a file (%s)", type(exc).__name__)
                return _refusal(NOT_SAVED)
            stored = StoredUpload(
                id=ID_PREFIX + secrets.token_urlsafe(24),
                user=user,
                path=path,
                name=_safe_name(file.get("name"), kind),
                kind=kind,
                size=target.size,
                expires=self.clock() + self.ttl_s,
            )
            self._stored[stored.id] = stored
        log.info("upload_file: stored a %s file of %d bytes", kind, stored.size)
        return self._stored_result(stored)

    def _check(self, target: _Target, file: dict[str, Any]) -> tuple[str | None, str | None]:
        """Did the bytes arrive, whole, matching the digest, as audio or MIDI?"""
        if target.state != "done" or target.sha256 is None:
            return NOT_ARRIVED, None
        try:
            size = target.slot.stat().st_size
        except OSError:
            return NOT_ARRIVED, None
        if size != target.size or size != file["size"]:
            return WRONG_SIZE, None
        digest = file.get("digest")
        if digest is not None and not _equal(digest["value"].rstrip("="), target.sha256):
            return DIGEST_MISMATCH, None
        kind = sniff(target.slot)
        return (NOT_AUDIO, None) if kind is None else (None, kind)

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
        target = self._claim(request.path_params.get("token", ""))
        if target is None:
            return PlainTextResponse("This upload link has expired or was already used.", 404)
        done = False
        try:
            length = request.headers.get("content-length", "")
            encoding = request.headers.get("content-encoding", "").strip().lower()
            if (
                not length.isdigit()
                or int(length) != target.size
                or target.size > MAX_UPLOAD_BYTES
                or encoding not in ("", "identity")
            ):
                log.info("upload: refused a transfer whose length is not the declared size")
                return PlainTextResponse("The body must be the declared file, exactly.", 400)
            received = 0
            digest = hashlib.sha256()
            # Claude allows the longer of 80 s, or 30 s plus 1 s per 4 MiB; past that (and a
            # margin) the transfer has failed anyway, so the connection is not held.
            deadline = max(80.0, 30.0 + target.size / (4 * 1024 * 1024)) + 10.0
            with anyio.fail_after(deadline), open(target.slot, "xb") as out:
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > target.size:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                if received == target.size:
                    out.flush()
                    await anyio.to_thread.run_sync(os.fsync, out.fileno())
            if received != target.size:
                log.info("upload: refused a transfer of another size than declared")
                return PlainTextResponse("The body must be the declared file, exactly.", 400)
            done = self._written(target, _b64url(digest.digest()))
            if not done:
                return PlainTextResponse("This upload link has expired.", 404)
            log.info("upload: received %d bytes", received)
            return Response(status_code=200)
        except Exception as exc:  # noqa: BLE001 — its text could quote the link: the type only
            log.warning("upload: transfer failed (%s)", type(exc).__name__)
            return PlainTextResponse("The upload failed.", 400)
        finally:
            if not done:
                self._release(target)

    def _claim(self, token: str) -> _Target | None:
        """The target `token` names, if it can take a write now; it is then being written."""
        if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
            return None
        with self._lock:
            self._sweep()
            target = self._targets.get(token)
            if target is None or target.state != "open" or self.clock() >= target.expires:
                return None
            target.state = "writing"
            return target

    def _written(self, target: _Target, sha256: str) -> bool:
        with self._lock:
            if target.state != "writing":
                return False
            target.state, target.sha256 = "done", sha256
            # One write per link: once the file is in, the token names nothing.
            for token, other in list(self._targets.items()):
                if other is target:
                    del self._targets[token]
            return True

    def _release(self, target: _Target) -> None:
        """A failed write: nothing half-written stays, and the link can be tried again."""
        with contextlib.suppress(OSError):
            target.slot.unlink(missing_ok=True)
        with self._lock:
            if target.state == "writing":
                target.state = "open"

    # Using an upload ------------------------------------------------------------------------

    def resolve(self, upload_id: Any, user_id: str | None) -> StoredUpload | None:
        """The upload `upload_id` names, for its owner; for anyone else it does not exist."""
        with self._lock:
            self._sweep()
            return self._lookup(upload_id, user_id)

    def materialize(
        self, upload_id: str, user_id: str | None, folder: Path, kinds: frozenset[str], label: str
    ) -> Path:
        """The upload as a file in a job's input folder (`remote.fetch`).

        A hard link, so the job keeps its bytes even if the upload expires meanwhile, and the
        job's folder going takes nothing from the upload.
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
            except OSError:
                shutil.copyfile(stored.path, target)
            return target

    def _lookup(self, upload_id: Any, user_id: str | None) -> StoredUpload | None:
        stored = self._stored.get(upload_id) if isinstance(upload_id, str) else None
        if stored is None or not user_id or not _equal(stored.user, user_id):
            return None
        return stored

    # Housekeeping (with the lock held) --------------------------------------------------------

    def _sweep(self) -> None:
        now = self.clock()
        for token, target in list(self._targets.items()):
            if now >= target.expires and target.state != "writing":
                del self._targets[token]
        for state, call in list(self._pending.items()):
            if now >= call.expires:
                del self._pending[state]
                # Staged bytes no second call finalized (a finalized file has moved).
                with contextlib.suppress(OSError):
                    call.target.slot.unlink(missing_ok=True)
        for stored in list(self._stored.values()):
            if now >= stored.expires:
                self._drop(stored)

    def _reserved(self, user: str | None) -> int:
        """Bytes stored, staged, or still able to arrive, for `user` (None: everyone)."""
        now = self.clock()
        waiting = sum(
            p.target.size
            for p in self._pending.values()
            if not p.used
            and (user is None or p.user == user)
            # A link that expired with nothing written can no longer bring bytes.
            and (p.target.state != "open" or now < p.target.expires)
        )
        kept = sum(s.size for s in self._stored.values() if user is None or s.user == user)
        return waiting + kept

    def _make_room(self, user: str, size: int) -> bool:
        """Room for `size` more bytes, dropping the oldest stored uploads if need be."""
        for limit, owner in ((MAX_USER_BYTES, user), (MAX_STORE_BYTES, None)):
            if size > limit:
                return False
            while self._reserved(owner) + size > limit:
                oldest = next(
                    (s for s in self._stored.values() if owner is None or s.user == owner), None
                )
                if oldest is None:
                    return False
                self._drop(oldest)
        return True

    def _drop(self, stored: StoredUpload) -> None:
        self._stored.pop(stored.id, None)
        with contextlib.suppress(OSError):
            stored.path.unlink(missing_ok=True)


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


def redact(text: str) -> str:
    """Upload links' tokens out of a line of text."""
    return _LINK_RE.sub(f"{UPLOADS_PATH}/<redacted>", text)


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
    "sniff",
    "uvicorn_log_config",
]
