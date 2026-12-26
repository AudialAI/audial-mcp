"""audial MCP server: tools that wrap the Audial SDK."""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import copy
import logging
import os
import re
import sys
import time
import webbrowser
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
import audial
from audial.api import device_login
from audial.api.constants import STATUS_FUNCTIONS
from audial.api.exceptions import AudialAPIError, AudialAuthError, AudialError
from audial.functions.segment import VALID_GENRES
from audial.utils import config as sdk_config
from mcp.server import MCPServer
from mcp.server.auth.provider import TokenVerifier
from mcp.server.caching import CacheHint
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.types import ToolAnnotations
from pydantic import BaseModel, BeforeValidator, Field
from starlette.applications import Starlette

from audial_mcp import BOOT_ENV, __version__, content, plain
from audial_mcp import remote as remote_mode
from audial_mcp import uploads as uploads_mode
from audial_mcp.config import (
    SIGN_IN_WAIT_S,
    ConfigError,
    Settings,
    fallback_settings,
    load_settings,
)
from audial_mcp.errors import SignInRequired, to_tool_error
from audial_mcp.jobs import JobTimeout, run_job
from audial_mcp.progress import ProgressRelay
from audial_mcp.results import FileInfo, JobResult, inventory, list_jobs, new_job_dir, slugify
from audial_mcp.validation import (
    AUDIO_EXTENSIONS,
    JSON_EXTENSIONS,
    MIDI_EXTENSIONS,
    ValidationError,
    check_file,
)

log = logging.getLogger("audial_mcp")

INSTRUCTIONS = (
    "Audial runs hosted audio tools. Give tools full local file paths. Results are written to "
    "the user's Audial results folder and returned as file paths; tell the user where they are. "
    "Jobs take seconds (analyze) to minutes (stem_split, generate_music, sound2vital, "
    "sound2serum, text2vox, vox2vox); progress notifications report elapsed time. segment "
    "takes about half a minute and returns an analysis_id; audio_features, "
    "tag_audio, get_lyrics and generate_samples take it to add to that analysis (given a file, "
    "they run segment first). Tags, lyrics and sample packs wait a few minutes after a new "
    "analysis while its stems are made. mashup: song A gives the beat, song B the vocal. "
    "add_vocals needs lyrics. "
    "pipeline_status looks up a pipeline by id. Workers scale to zero, so the first job after "
    "an idle period is slower: a 'Warming up the machine' progress line, worth relaying as the "
    "reason; service_status says which tools are warm. "
    "Affiliate program: show affiliate_terms and get the person's yes before affiliate_join "
    "with accept_terms=true; they open the payout link themselves. "
    "Credits: generate_music 2 a song, text2vox 2, mashup and "
    "add_vocals 4, analyze 0, any other job or add-on 1. On an account's free runs an "
    "analysis and its add-ons count once, a "
    "song is a 30 s preview and text2vox sings up to 30 s. A call refused before it starts "
    "does not count. After its free runs an account needs a subscription: relay the error "
    "text. "
    "No API key is needed: if the user is not signed in, the first tool call opens a sign-in "
    "page in their browser and continues once they approve. If a tool returns a sign-in link "
    "instead, give the user the link and code, and retry once they have approved. "
    "sound2vital and sound2serum model one isolated sound, so check the input first: a file "
    "that is a loop, melody or drum pattern (a tempo or 'loop' in its name is a clue) gives a "
    "poor preset even under 20 s, so say so before running it and suggest trimming it to one "
    "note. After either tool, relay anything in `summary` about the match."
)

RESYNTH_INPUT = (
    "One isolated sound: a single note, chord stab or hit, ideally 1-4 s and dry, 20 s at most. "
    "Not a loop, melody, drum pattern or anything with several notes in sequence: those produce "
    "a poor preset even under 20 s. To use a loop, trim it to one note first."
)
RESYNTH_TOOLS = frozenset({"sound2vital", "sound2serum"})

# How long a song made on an account's free runs may be, when the API's mark does not say.
FREE_PREVIEW_S = 30

mcp = MCPServer("audial", instructions=INSTRUCTIONS, version=__version__)

# Settings are read at import so the tool bodies can use them, but a bad value must not kill
# the import: that surfaces in clients as an opaque "server failed to start" with a raw
# traceback, before `main()` has even configured logging. Instead the server comes up with
# usable defaults, remembers the error, and returns it from every tool call.
_startup_error: ConfigError | None = None
try:
    _settings: Settings = load_settings()
except ConfigError as exc:
    _settings = fallback_settings()
    _startup_error = exc

_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")

# The add-on tools, by the name GET /functions/status reports them under. Their tool names are
# this server's own, so the SDK's table of its function names does not translate them.
_ADDON_FUNCTIONS = {
    "audio_features": "audio-features",
    "tag_audio": "audio-tags",
    "get_lyrics": "lyrics",
}

# GET /functions/status reports each function under the API's own name
# ("sample-pack"); the SDK accepts either spelling and `service_status` takes
# both, so a model that read a status document back can ask about what it saw.
_API_FUNCTIONS = frozenset(STATUS_FUNCTIONS.values()) | frozenset(_ADDON_FUNCTIONS.values())

# The SDK is given a little more patience than `run_job`'s watchdog, so the watchdog fires first
# and the user gets `JobTimeout`'s guidance rather than a bare SDK timeout.
SDK_WAIT_HEADROOM_S = 60

# Every hint is set explicitly: ChatGPT requires readOnlyHint, destructiveHint and openWorldHint
# as booleans, and an unset destructiveHint means "destructive" to MCP clients. OpenAI counts
# "starting stateful jobs" and "uploading files" as writes, and a tool "confined to a bounded
# private account" as closed-world (plugins/plugin-guidelines). tests/test_annotations.py holds
# the decision for each tool.
#
# The job tools start work on Audial and write new results, but never delete or overwrite the
# user's data. They are open-world because in remote mode they fetch whatever link they're given.
JOB = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, open_world_hint=True, idempotent_hint=False
)
# Reads of the user's own Audial account or of Audial's service: nothing starts, nothing is sent.
ACCOUNT_READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
LOCAL_READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, open_world_hint=False
)
# The affiliate tools change the person's own Audial account (never anything outside it).
ACCOUNT_WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, open_world_hint=False, idempotent_hint=False
)
# Leaving the program turns the code off: the one affiliate tool that undoes something.
ACCOUNT_LEAVE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, open_world_hint=False, idempotent_hint=False
)
# sign_in saves a key on this computer once the user approves it in their browser.
SIGN_IN = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, open_world_hint=False, idempotent_hint=False
)
# sign_out revokes this computer's key: the one tool that undoes something.
SIGN_OUT = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, open_world_hint=False, idempotent_hint=False
)

# Set when the server runs with --http (see `create_http_app`); None for the stdio server.
_remote: remote_mode.Remote | None = None

# A plan validates the tool's arguments and returns the job's folder-name slug together with the
# SDK call to run in it. Tools hand one to `_execute`, which runs it inside the try block so a
# bad path becomes a readable ToolError just like a failure from the service does.
Plan = Callable[[], tuple[str, Callable[[Path], Any]]]


def _execution_id(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return None
    for key in ("execution_id", "exe_id", "exeId", "pipelineId", "pipeline_id"):
        if isinstance(raw.get(key), str):
            return raw[key]
    execution = raw.get("execution")
    if isinstance(execution, dict):
        # A pipeline reports a pipelineId instead of a single execution id; it
        # is what `pipeline_status` takes, so it belongs in the same field.
        for key in ("exeId", "exe_id", "execution_id", "pipelineId", "pipeline_id"):
            if isinstance(execution.get(key), str):
                return execution[key]
    # An analysis (segment, and the add-ons on one) is identified by its analysis id.
    if isinstance(raw.get("analysis_id"), str):
        return raw["analysis_id"]
    return None


# Keys the service echoes back that identify or authenticate the user. They are stripped from
# `metadata` at every depth: a tool result is shown to the model and written into transcripts.
SECRET_KEYS = frozenset(
    {"userid", "user_id", "api_key", "apikey", "x-api-key", "apikeyid", "authorization", "token"}
)


REDACTED = "<redacted>"


# The browser sign-in in use, as last read from the credentials file by `_apply_credentials`.
# Remembered so its key and user id are redacted from results like the configured ones.
_signed_in: dict[str, Any] | None = None

# A browser sign-in that has been started and not yet approved. Kept between tool calls so an
# approval that arrives after one call stopped waiting is picked up by the next.
_pending_sign_in: device_login.DeviceLogin | None = None
_pending_sign_in_expires = 0.0


def _secrets() -> tuple[str, ...]:
    """The credential strings in use, longest first so the longer match wins."""
    signed_in = _signed_in or {}
    access = remote_mode.caller() if _remote is not None else None
    candidates = (
        _settings.api_key,
        _settings.user_id,
        signed_in.get("api_key"),
        signed_in.get("user_id"),
        access.token if access else None,
        access.subject if access else None,
    )
    values = {v for v in candidates if v}
    return tuple(sorted(values, key=len, reverse=True))


def _redact(value: Any) -> Any:
    """Strip credentials from anything on its way back to the model.

    Two passes, because the service does not always echo secrets back under a predictable
    key: known credential *keys* are dropped, and any string that *is* one of the configured
    credentials is replaced, wherever it appears.
    """
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items() if str(k).lower() not in SECRET_KEYS}
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _redact_text(text: str) -> str:
    """Replace any configured credential appearing inside `text`.

    In remote mode server paths go too: a result's becomes its download link. So do upload ids
    (`upload:...`): each is its account's handle on a file, and an error's text is also logged.
    """
    for secret in _secrets():
        text = text.replace(secret, REDACTED)
    if _remote is not None:
        text = uploads_mode.redact_ids(text)
    return _remote.scrub(text) if _remote is not None else text


def _tool_error(
    exc: BaseException,
    *,
    tool: str,
    execution_id: str | None = None,
    analysis_id: str | None = None,
) -> ToolError:
    """`to_tool_error`, with credentials scrubbed out of the message it produces.

    Upstream error text can quote the request it failed on, which may carry the user id. In
    remote mode a key the API refused stops being trusted, so the caller's next request gets
    the 401 that makes its client refresh or reconnect.
    """
    if _remote is not None and isinstance(exc, AudialAuthError):
        access = remote_mode.caller()
        _remote.forget(access.token if access else None)
    error = to_tool_error(
        exc,
        tool=tool,
        execution_id=execution_id,
        api_key_from_env=bool(_settings.api_key),
        analysis_id=analysis_id,
        remote=_remote is not None,
        chatgpt=_remote is not None and remote_mode.chatgpt_caller(),
    )
    return ToolError(_redact_text(str(error)))


def _for_caller(value: Any) -> Any:
    """A result as the caller may see it: for ChatGPT, with Audial's messages made plain."""
    if _remote is not None and remote_mode.chatgpt_caller():
        return plain.plain_result(value)
    return value


def _metadata(raw: Any) -> dict[str, Any]:
    if _remote is not None:
        # The caller downloads results from this server's links, never from the file store.
        raw = remote_mode.strip_storage_links(raw)
    if not isinstance(raw, dict):
        return {"result": _redact(raw)}
    return _redact({k: v for k, v in raw.items() if k != "files"})


def _resynth_advice(tool: str, raw: Any) -> str:
    """What a finished resynthesis needs the model to pass on, so a weak preset has a reason."""
    if tool not in RESYNTH_TOOLS or not isinstance(raw, dict):
        return ""
    notes = [w for w in raw.get("warnings") or [] if isinstance(w, str)]
    scores = raw.get("scores")
    if isinstance(scores, dict) and scores.get("at_threshold") is False:
        score, target = scores.get("huang_similarity"), scores.get("threshold")
        if isinstance(score, (int, float)) and isinstance(target, (int, float)):
            notes.append(f"The preset scored {score:.3f} against a {target:.3f} match target.")
        else:
            notes.append("The preset is below the match target.")
        # The API's own warning already gives this advice when it spotted several notes.
        if not notes[:-1]:
            notes.append(
                "The usual cause is an input that is not one isolated sound: a loop, melody or "
                "drum pattern gives a poor preset even under 20 s. If this sounds wrong, trim "
                "the input to a single note and run it again."
            )
    return "".join(f" {note}" for note in notes)


def _music_note(tool: str, raw: Any) -> str:
    """Lyrics Audial wrote for a song and each file's length, said in the summary.

    Newer SDKs return the run's generation metadata as `metadata`; with older ones it is only
    in the execution record.
    """
    if tool != "generate_music" or not isinstance(raw, dict):
        return ""
    meta = raw.get("metadata")
    if not isinstance(meta, dict) or not meta:
        execution = raw.get("execution")
        meta = execution.get("generation_metadata") if isinstance(execution, dict) else None
    if not isinstance(meta, dict):
        return ""
    note = ""
    seconds = [s for s in meta.get("audio_seconds") or [] if isinstance(s, (int, float))]
    if seconds:
        label = "Length" if len(seconds) == 1 else "Lengths"
        note += f" {label}: {', '.join(f'{round(s)} s' for s in seconds)}."
    written = meta.get("written_lyrics")
    if isinstance(written, str) and written.strip():
        note += (
            " No lyrics were given, so Audial wrote these lyrics from the prompt. Show them to "
            "the user, who can edit them and run generate_music again with `lyrics`:\n"
            f"{written.strip()}"
        )
    return note


def _preview_note(tool: str, raw: Any) -> str:
    """A song made on an account's free runs is a short preview, and the summary says so.

    The API marks such a run's execution record with `freePreview: {"seconds": 30}`, and the
    SDK returns that record as `execution`. ChatGPT is not told what a plan would add (see
    `audial_mcp.plain`).
    """
    if tool != "generate_music" or not isinstance(raw, dict):
        return ""
    execution = raw.get("execution")
    preview = execution.get("freePreview") if isinstance(execution, dict) else None
    if not isinstance(preview, dict):
        return ""
    seconds = preview.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0:
        seconds = FREE_PREVIEW_S
    if _remote is not None and remote_mode.chatgpt_caller():
        return (
            f" This song is a {seconds:g}-second preview: on an account's free runs, a song is "
            f"at most {seconds:g} seconds."
        )
    return (
        f" This song is a {seconds:g}-second free preview: full-length songs and batches need "
        "an Audial plan."
    )


def _vox_note(tool: str, raw: Any) -> str:
    """What a Vocal to Vocal summary adds: which file is which, the pitch shift, any warnings."""
    if tool != "vox2vox" or not isinstance(raw, dict):
        return ""
    note = " vox.wav is the recording in the new voice"
    note += "; mix.wav is that vocal over the original music." if raw.get("mix") else "."
    shift = raw.get("pitch_shift_applied")
    if isinstance(shift, (int, float)) and not isinstance(shift, bool) and shift:
        note += f" The recording was moved by {shift:+g} semitones to suit the voice."
    warnings = [w for w in raw.get("warnings") or [] if isinstance(w, str) and w.strip()]
    return note + "".join(f" {w.strip()}" for w in warnings)


ADDON_TOOLS = ("audio_features", "tag_audio", "get_lyrics", "generate_samples")


def _analysis_note(tool: str, raw: Any) -> str:
    """The analysis id a result carries, said in the summary so the model reuses it."""
    if not isinstance(raw, dict) or not isinstance(raw.get("analysis_id"), str):
        return ""
    analysis_id = raw["analysis_id"]
    if tool == "segment":
        others = ", ".join(ADDON_TOOLS[:-1]) + f" or {ADDON_TOOLS[-1]}"
        return (
            f" analysis_id: {analysis_id}. Pass it to {others} to add to this analysis "
            "without uploading again. Each add-on counts as one run (on an account's free "
            "runs it comes with the analysis)."
        )
    note = f" analysis_id: {analysis_id} (reuse it for the other add-ons)."
    if tool == "get_lyrics" and raw.get("lines") == [] and raw.get("vocal_start") is None:
        note += " No vocals in this track."
    return note


def _tool_filter(tool: str) -> str:
    """Check a model-supplied tool name before it is joined onto the results directory."""
    if not _TOOL_NAME_RE.fullmatch(tool):
        raise ValidationError(
            f"{tool!r} is not a tool name. Give one of the Audial tool names "
            "(letters, digits, '_' and '-' only), or omit it to list every tool."
        )
    root = _settings.results_dir.resolve()
    if not (root / tool).resolve().is_relative_to(root):
        raise ValidationError(f"{tool!r} does not name a folder inside the results directory.")
    return tool


def _discard_if_empty(folder: Path) -> None:
    """A job that failed before writing anything leaves no empty folder behind.

    The job folder's parent is the per-tool folder; if this job was the only thing in it, that
    goes too, so a tool that has never produced anything does not show up in the results
    directory at all.
    """
    with contextlib.suppress(OSError):
        if not folder.is_dir() or any(folder.iterdir()):
            return
        folder.rmdir()
        parent = folder.parent
        if parent != _settings.results_dir and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()


def _saved_sign_in() -> dict[str, Any] | None:
    """The browser sign-in saved on this machine for the configured API, if any."""
    global _signed_in
    if _settings.api_base_url:
        os.environ["AUDIAL_API_BASE_URL"] = _settings.api_base_url
    else:
        os.environ.pop("AUDIAL_API_BASE_URL", None)
    _signed_in = sdk_config.load_credentials()
    return _signed_in


async def _sign_in(ctx: Context) -> dict[str, Any]:
    """Sign the user in through their browser and wait for them to approve.

    Opens the approval page, reports the link as progress, and polls. If the user has not
    approved within SIGN_IN_WAIT_S the link is raised as `SignInRequired`; the sign-in stays
    pending, so calling again after approving succeeds at once.
    """
    global _pending_sign_in, _pending_sign_in_expires, _signed_in
    pending = _pending_sign_in if time.monotonic() < _pending_sign_in_expires else None
    if pending is None:
        pending = await anyio.to_thread.run_sync(device_login.start_device_login, "audial-mcp")
        _pending_sign_in = pending
        _pending_sign_in_expires = time.monotonic() + pending.expires_in
        # Best effort: over SSH or in a container there is no browser, and the link below
        # is what the user gets.
        with contextlib.suppress(Exception):
            await anyio.to_thread.run_sync(webbrowser.open, pending.verification_uri_complete)

    url, code = pending.verification_uri_complete, pending.user_code
    message = f"Sign in to Audial: open {url} and approve (the page should show code {code})"
    log.info("%s", message)
    deadline = time.monotonic() + SIGN_IN_WAIT_S
    while True:
        with contextlib.suppress(Exception):
            await ctx.report_progress(0, message=message)
        try:
            credentials = await anyio.to_thread.run_sync(device_login.poll_device_login, pending)
        except Exception:
            _pending_sign_in = None  # refused or expired: the next call starts a fresh one
            raise
        if credentials:
            _pending_sign_in = None
            _signed_in = credentials
            log.info("signed in to Audial")
            return credentials
        if time.monotonic() + pending.interval > deadline:
            raise SignInRequired(url, code)
        await anyio.sleep(max(pending.interval, 0.01))


async def _apply_credentials(ctx: Context) -> None:
    """Put the credentials to use where the SDK reads them, signing in first if there are none.

    An API key in the client's config wins. Without one the SDK reads the sign-in saved on this
    machine, which this starts (in the browser) when it does not exist yet. Never logged.

    In remote mode the request's own verified key is the only credential, and the SDK reads it
    from the request (see `remote.install_sdk_credentials`); nothing is set or signed in here.
    """
    if _remote is not None:
        if remote_mode.caller() is None:
            raise AudialAuthError("This request carries no Audial credentials.")
        return
    saved = _saved_sign_in()
    if _settings.api_key:
        os.environ["AUDIAL_API_KEY"] = _settings.api_key
        if _settings.user_id:
            os.environ["AUDIAL_USER_ID"] = _settings.user_id
        else:
            os.environ.pop("AUDIAL_USER_ID", None)
        return
    os.environ.pop("AUDIAL_API_KEY", None)
    os.environ.pop("AUDIAL_USER_ID", None)
    if saved is None:
        await _sign_in(ctx)


def _job_result(tool: str, raw: Any, output_dir: Path, elapsed: int) -> tuple[JobResult, str]:
    """The result a finished job returns, and its one-line summary for the log and progress."""
    files = inventory(output_dir)
    shown_dir = str(output_dir)
    note = ""
    if _remote is not None:
        files = [
            FileInfo(
                name=f["name"], path=_remote.results.url_for(f["path"]), size_bytes=f["size_bytes"]
            )
            for f in files
        ]
        shown_dir = _remote.results.url_for(output_dir)
        hours = max(1, _remote.settings.results_ttl_s // 3600)
        note = f" Each file's `path` is its download link, valid for {hours} h."
    summary = f"{tool} finished in {elapsed} s: {len(files)} file(s) in {shown_dir}"
    advice = (
        _resynth_advice(tool, raw)
        + _analysis_note(tool, raw)
        + _preview_note(tool, raw)
        + _music_note(tool, raw)
        + _vox_note(tool, raw)
        + _mashup_note(tool, raw)
        + _add_vocals_note(tool, raw)
    )
    result = JobResult(
        tool=tool,
        execution_id=_execution_id(raw),
        output_dir=shown_dir,
        files=files,
        metadata=_for_caller(_metadata(raw)),
        summary=summary + note + advice,
    )
    return result, summary


async def _execute(
    ctx: Context,
    tool: str,
    plan: Plan,
    relay: ProgressRelay | None = None,
    made: dict[str, str] | None = None,
) -> JobResult:
    """Common path: validate → credentials → job folder → run in thread → inventory → JobResult.

    `relay` is the tool's progress relay: the SDK fills it from the worker
    thread with each warm-up phase (and, for the pipeline tools, each step
    change) and `run_job` drains it to the client.

    `made` is filled by an add-on tool's call with the `analysis_id` of an analysis it made
    from a file on the way. If the add-on then fails or times out, the error names that id,
    so the retry reuses the analysis instead of paying for a new one.
    """
    if _startup_error is not None:
        raise ToolError(str(_startup_error))
    if _remote is not None:
        return await _execute_remote(ctx, tool, plan, relay or ProgressRelay(), made or {})
    execution_id: str | None = None
    output_dir: Path | None = None
    try:
        slug, call = plan()
        await _apply_credentials(ctx)
        output_dir = new_job_dir(_settings.results_dir, tool, slug)
        started = time.monotonic()
        log.info("%s: starting; results -> %s", tool, output_dir)
        await ctx.report_progress(0, message=f"{tool}: starting; results -> {output_dir}")
        raw = await run_job(
            ctx,
            tool,
            lambda: call(output_dir),
            timeout_s=_settings.job_timeout_s,
            relay=relay,
        )
        execution_id = _execution_id(raw)
        elapsed = int(time.monotonic() - started)
        result, summary = _job_result(tool, raw, output_dir, elapsed)
        log.info("%s", summary)
        # The job is done; a failed progress notification must not turn it into an error.
        with contextlib.suppress(Exception):
            await ctx.report_progress(elapsed, total=elapsed, message=summary)
        return result
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        if output_dir is not None:
            _discard_if_empty(output_dir)
        raise _tool_error(
            exc,
            tool=tool,
            execution_id=execution_id,
            analysis_id=(made or {}).get("analysis_id"),
        ) from None


# --- remote mode: jobs that outlive the request ----------------------------------------------
#
# ChatGPT gives a tool call about a minute, and progress notifications do not extend it, while
# most Audial jobs take several. So in remote mode a job runs in the background: the call waits
# up to `wait_s` for it and returns the result if it finished, or else a "running" result with
# a job_id, which `check_job` takes to wait again.


def _pending(job: remote_mode.RemoteJob) -> JobResult:
    """What a call returns for a job that is still running."""
    elapsed = int(time.monotonic() - job.started)
    latest = f" Latest news: {job.relay.lines[-1]}" if job.relay.lines else ""
    return JobResult(
        tool=job.tool,
        execution_id=None,
        output_dir="",
        files=[],
        metadata={"status": "running", "job_id": job.id, "elapsed_s": elapsed},
        summary=(
            f"{job.tool} is still running after {elapsed} s (jobs like this can take a few "
            f"minutes).{latest} Tell the user it is in progress, then call check_job with "
            f"job_id {job.id} to get the result."
        ),
    )


async def _await_job(ctx: Context, job: remote_mode.RemoteJob) -> JobResult:
    """Wait up to the remote wait budget for `job`, then report where it stands."""
    assert _remote is not None
    budget_end = time.monotonic() + _remote.settings.wait_s
    next_beat = time.monotonic() + 5
    while not job.done.is_set():
        now = time.monotonic()
        if now >= budget_end or now >= job.deadline:
            break
        await anyio.sleep(0.25)
        await job.relay.drain(ctx)
        if now >= next_beat:
            next_beat = now + 5
            elapsed = int(now - job.started)
            with contextlib.suppress(Exception):
                await ctx.report_progress(elapsed, message=f"{job.tool}: {elapsed} s elapsed")
    await job.relay.drain(ctx)
    if not job.done.is_set():
        if time.monotonic() < job.deadline:
            return _pending(job)
        # Past its deadline, but the job may still finish: a later check_job then has it.
        error: BaseException = JobTimeout(job.tool, time.monotonic() - job.started)
    elif job.error is not None:
        error = job.error
        _discard_if_empty(job.output_dir)
        if isinstance(error, AudialAuthError):
            _remote.forget(job.token)
    else:
        if job.result is None:
            elapsed = int((job.finished or time.monotonic()) - job.started)
            job.result, _summary = _job_result(job.tool, job.raw, job.output_dir, elapsed)
            # The folder name is the download links' secret: it stays out of the log.
            count = len(job.result["files"])
            log.info(
                "%s: job %s finished in %d s, %d file(s)", job.tool, job.id[:6], elapsed, count
            )
        return job.result
    raise _tool_error(
        error,
        tool=job.tool,
        execution_id=_execution_id(job.raw),
        analysis_id=job.made.get("analysis_id"),
    ) from None


async def _execute_remote(
    ctx: Context, tool: str, plan: Plan, relay: ProgressRelay, made: dict[str, str]
) -> JobResult:
    """`_execute` for remote mode: fetch the inputs, start the job, wait a while for it."""
    remote = _remote
    assert remote is not None
    inputs = remote.open_inputs()
    try:
        try:
            with remote.use_inputs(inputs):
                # Downloads happen here, so off the event loop. The slug is unused: a remote
                # job's folder is named by its id.
                _slug, call = await anyio.to_thread.run_sync(plan)
            await _apply_credentials(ctx)
        except BaseException:
            remote.close_inputs(inputs)
            raise
        owner = remote_mode.caller()
        output_dir = remote.results.new_job_dir()
        job = remote.jobs.start(
            owner=owner.subject if owner else "",
            token=owner.token if owner else "",
            tool=tool,
            output_dir=output_dir,
            fn=lambda: call(output_dir),
            relay=relay,
            made=made,
            timeout_s=_settings.job_timeout_s,
            cleanup=lambda: remote.close_inputs(inputs),
        )
        log.info("%s: started job %s", tool, job.id[:6])
        with contextlib.suppress(Exception):
            await ctx.report_progress(0, message=f"{tool}: starting")
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _tool_error(exc, tool=tool, analysis_id=made.get("analysis_id")) from None
    return await _await_job(ctx, job)


async def check_job(
    ctx: Context,
    job_id: Annotated[
        str,
        Field(description="The job_id a tool returned with status 'running'."),
    ],
) -> JobResult:
    """Remote mode only: the result of a job that was still running when its tool returned.

    Waits up to the server's wait budget (`AUDIAL_MCP_WAIT_S`) for the job. Only the account
    that started a job can check it; for any other, the job does not exist. The description
    the remote server lists is set in `create_http_app`.
    """
    assert _remote is not None
    owner = remote_mode.caller()
    job = _remote.jobs.get(job_id, owner.subject if owner else None)
    if job is None:
        raise ToolError(
            "There is no job with that id for this account. Its results may have expired, or "
            "the server restarted; run the tool again."
        )
    return await _await_job(ctx, job)


AUDIO_FILE = (
    "Full path to a local audio file (.wav, .mp3, .aif, .aiff, .flac, .m4a, .ogg, .aac). "
    "~ is expanded."
)

# Every argument that names a file takes this validator. A local client passes a path, which
# goes through unchanged. ChatGPT passes a file the user attached as an object
# ({download_url, file_id, mime_type, file_name}), which becomes its download link (see
# `remote.file_arg`); the advertised schema stays a plain string for the stdio server.
FileArg = BeforeValidator(remote_mode.file_arg)

# The argument names that hold files, across all tools: remote mode advertises them as file
# objects (`openai/fileParams`).
FILE_PARAMS = frozenset(
    {
        "file_path",
        "reference_file",
        "source_file",
        "midi_file",
        "melody_audio_file",
        "word_timestamps_file",
        "song_a_file",
        "song_b_file",
        "beat",
    }
)


def _file(value: str, kinds: frozenset[str], label: str) -> Path:
    """A file argument as a local path: checked on disk (stdio) or downloaded (remote)."""
    if _remote is None:
        # The user's own file: refused when it is plainly not what it is given as, never renamed.
        return content.check(check_file(value, kinds, label), kinds, label, rename=False)
    return remote_mode.fetch(value, kinds, label)


FilePath = Annotated[str, FileArg, Field(description=AUDIO_FILE)]

AnalysisId = Annotated[
    str | None,
    Field(
        description=(
            "The analysis_id a segment result returned (in its metadata and summary). Reuses "
            "that analysis, so nothing is uploaded or analysed again. Give this or file_path."
        )
    ),
]

AnalysisFilePath = Annotated[
    str | None,
    FileArg,
    Field(
        description=(
            f"{AUDIO_FILE} For a track that has not been analysed yet: segment runs on it "
            "first (one run). Give this or analysis_id."
        )
    ),
]

# Analysis ids are execution ids (Firebase push keys, or a pipeline id for an analysis made by
# a pipeline). The SDK puts them into request paths, so they are checked here first.
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _analysis_source(
    analysis_id: str | None, file_path: str | None
) -> tuple[str | None, Path | None]:
    """Exactly one of an analysis id or a file: `(analysis_id, None)` or `(None, file)`."""
    if analysis_id and file_path:
        raise ValidationError(
            "Give analysis_id or file_path, not both: analysis_id reuses an analysis, "
            "file_path analyses the file first."
        )
    if analysis_id:
        if not _ID_RE.fullmatch(analysis_id):
            # The value is not repeated: the refusal is also logged, and a wrong kind of id
            # (an upload id, say) has no business in a log.
            raise ValidationError(
                "That is not an analysis id (letters, digits, '_' and '-' only). "
                "Use the analysis_id a segment result returned."
            )
        return analysis_id, None
    if file_path:
        return None, _file(file_path, AUDIO_EXTENSIONS, "audio file")
    raise ValidationError(
        "Give the analysis_id a segment result returned, or the file_path of a track to "
        "analyse first."
    )


def _segment(src: Path, out: Path, relay: ProgressRelay, **options: Any) -> Any:
    """One analysis of the mix, saved into the job folder.

    The SDK returns `{analysis_id, analysis, execution, files}`, `analysis` being the analysis
    in format 5. `expand_beats=False` (the SDK's default since 2.0, passed so it stays so):
    the SDK can add per-beat and per-bar lists rebuilt from the tempo map, but a model reads
    the tempo map (`grid`) directly, and the lists would only make the result longer.
    """
    return audial.segment(
        file_path=str(src),
        **options,
        results_folder=str(out),
        on_progress=relay.on_progress,
        expand_beats=False,
        max_wait=_settings.job_timeout_s + SDK_WAIT_HEADROOM_S,
    )


def _analysis_id_of(analysis: Any) -> str:
    analysis_id = analysis.get("analysis_id") if isinstance(analysis, dict) else None
    if not isinstance(analysis_id, str) or not analysis_id:
        raise AudialError("The analysis finished without an analysis id, so nothing was added.")
    return analysis_id


async def _addon(
    ctx: Context,
    tool: str,
    sdk_name: str,
    analysis_id: str | None,
    file_path: str | None,
    shape: Callable[[Any], dict[str, Any]],
) -> JobResult:
    """Run one add-on on an analysis, analysing `file_path` first when no id is given.

    The SDK's add-on functions wait for the run to finish (and, for the add-ons that read
    them, for the stems), save the result into the job folder and return it; `shape` turns it
    into `metadata`. When a file was analysed here, the analysis is saved in the same folder.
    """
    relay = ProgressRelay()
    made: dict[str, str] = {}

    def plan() -> tuple[str, Callable[[Path], Any]]:
        given, src = _analysis_source(analysis_id, file_path)
        slug = slugify(src.stem) if src is not None else slugify(given or "", "analysis")

        def call(out: Path) -> dict[str, Any]:
            aid = given
            if src is not None:
                aid = _analysis_id_of(_segment(src, out, relay))
                made["analysis_id"] = aid
            result = getattr(audial, sdk_name)(
                analysis_id=aid,
                results_folder=str(out),
                on_progress=relay.on_progress,
                max_wait=_settings.job_timeout_s + SDK_WAIT_HEADROOM_S,
            )
            return {**shape(result), "analysis_id": aid}

        return slug, call

    return await _execute(ctx, tool, plan, relay=relay, made=made)


def _as_dict(result: Any) -> dict[str, Any]:
    return dict(result) if isinstance(result, dict) else {"result": result}


def _word(entry: Any) -> str:
    """The text of one timed word: `[word, start, end]` or `{"word"|"text", ...}`."""
    if isinstance(entry, (list, tuple)) and entry and isinstance(entry[0], str):
        return entry[0].strip()
    if isinstance(entry, dict):
        text = entry.get("word", entry.get("text"))
        return text.strip() if isinstance(text, str) else ""
    return ""


def _timed_lines(lines: Any) -> list[dict[str, Any]]:
    """Lyric lines as `{start, end, text}`; the word timings stay in the saved file."""
    timed: list[dict[str, Any]] = []
    for line in lines if isinstance(lines, list) else []:
        if not isinstance(line, dict):
            continue
        text = line.get("text")
        if not isinstance(text, str):
            text = " ".join(w for w in map(_word, line.get("words") or []) if w)
        timed.append({"start": line.get("start"), "end": line.get("end"), "text": text.strip()})
    return timed


def _lyrics_metadata(result: Any) -> dict[str, Any]:
    """The SDK's `{vocal_start, lines, warnings}` with each line as `{start, end, text}`."""
    if not isinstance(result, dict):
        return {"result": result}
    shaped = {k: v for k, v in result.items() if k != "lines"}
    shaped["lines"] = _timed_lines(result.get("lines"))
    return shaped


@mcp.tool(title="Split stems", annotations=JOB)
async def stem_split(
    ctx: Context,
    file_path: FilePath,
    stems: Annotated[
        list[str] | None,
        Field(
            description=(
                "Stems to extract from: vocals, drums, bass, other, full_song_without_vocals. "
                "Default: vocals, drums, bass, other."
            )
        ),
    ] = None,
    target_bpm: Annotated[
        float | None,
        Field(description="Retime the stems to this tempo (beats per minute)."),
    ] = None,
    target_key: Annotated[
        str | None,
        Field(description="Transpose the stems to this key, e.g. 'A minor' or 'F# major'."),
    ] = None,
    algorithm: Annotated[
        str,
        Field(description="Separation algorithm. Default 'primaudio'."),
    ] = "primaudio",
) -> JobResult:
    """Split a track into separate instrument stems, optionally retimed and rekeyed.

    Use for a full song or mix when the user wants vocals, drums, bass or an instrumental on
    their own. For tempo and key alone use analyze; for sections use segment. Takes a few
    minutes and counts as one run. Stems go to a new results folder; the source is unchanged.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        src = _file(file_path, AUDIO_EXTENSIONS, "audio file")
        return slugify(src.stem), lambda out: audial.stem_split(
            file_path=str(src),
            stems=stems,
            target_bpm=target_bpm,
            target_key=target_key,
            algorithm=algorithm,
            results_folder=str(out),
            on_progress=relay.on_progress,
        )

    return await _execute(ctx, "stem_split", plan, relay=relay)


@mcp.tool(title="Analyze audio", annotations=JOB)
async def analyze(ctx: Context, file_path: FilePath) -> JobResult:
    """Analyze a track: BPM, key, loudness and other characteristics.

    Use this first whenever the user asks for tempo, key or loudness. It is the fastest tool
    (seconds) and does not count as a run. It uploads the file to Audial; the source is
    unchanged. The answer is in `metadata` and the same data is saved to the results folder.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        src = _file(file_path, AUDIO_EXTENSIONS, "audio file")
        return slugify(src.stem), lambda out: audial.analyze(
            file_path=str(src), results_folder=str(out), on_progress=relay.on_progress
        )

    return await _execute(ctx, "analyze", plan, relay=relay)


# The genres Audial's analysis and sample packs accept, as the SDK checks them. Listed in the
# schema so the model picks one or leaves it out: given free text, assistants passed "Funk",
# "Hip Hop" and "French hip-hop" and got an error back (9 calls, 2026-11-29 to 2026-12-06).
GenreName = Literal[tuple(VALID_GENRES)]  # type: ignore[valid-type]


@mcp.tool(title="Segment audio", annotations=JOB)
async def segment(
    ctx: Context,
    file_path: FilePath,
    genre: Annotated[
        GenreName | None,
        Field(
            description=(
                "Genre hint for the section names, one of the listed values. Leave it out "
                "when the track's genre is not one of them: the sections are then named from "
                "the audio. Not used for a loop (its one section is LOOP)."
            )
        ),
    ] = None,
    edm: Annotated[
        bool | None,
        Field(
            description=(
                "true: dance section names (INTRO, UP, CHORUS, DOWN, OUTRO); false: song "
                "section names (INTRO, VERSE, UP, CHORUS, OUTRO). Default: from the genre, "
                "else from the audio. Not used for a loop (its one section is LOOP)."
            )
        ),
    ] = None,
    features: Annotated[
        list[str] | None,
        Field(
            description=(
                "Optional, kept for older integrations: also compute these in the same call "
                "(mode, energy, loudness, danceability, tatum, tags, lyrics). The call then "
                "waits for them, minutes for tags and lyrics. Simpler: audio_features, "
                "tag_audio or get_lyrics afterwards with the analysis_id."
            )
        ),
    ] = None,
) -> JobResult:
    """Find the sections, tempo and bars of a song or a loop of 30 s or less (about half a minute).

    Use for song structure, or to find a loop's tempo and length in bars. Send the mix:
    no stems needed, and it counts as one run. A clip of 30 s or less is a loop, by its
    length alone: the result has structure "loop" and one section labelled LOOP. Its tempo
    is assumed from the clip's length as a whole number of bars (1, 2, 4, 8 or 16). If no
    whole-bar tempo lines up, for example an excerpt not cut on the bar, the measured tempo
    is used. A loop's grid also holds the downbeat at the clip end, so its length in bars is
    sections[0].bars. A clip under 1.5 s is refused (AUDIO_INVALID).
    `metadata.analysis` is the analysis (format 5; every time in seconds): `bpm`,
    `time_signature`, `key` and `camelot` (null when no key was found), `structure` ("dance"
    or "song" section names, or "loop"), `bar1` (the first downbeat), `lead_in` (the time
    before bar 1, or null), `sections` (label, start, end, start_bar, bars, fills: drum fill
    times) and a tempo map. Beats and bars are not listed one by one: `grid` describes them --
    where each constant-tempo piece starts, its BPM, and its bar and beat. Every beat time is
    start + k * 60 / bpm, and most tracks have one piece. The `analysis_id` it returns adds
    audio_features, tag_audio, get_lyrics or generate_samples to this analysis without another
    run. For tempo and key alone, analyze is quicker.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        src = _file(file_path, AUDIO_EXTENSIONS, "audio file")
        return slugify(src.stem), lambda out: _segment(
            src, out, relay, genre=genre, edm=edm, features=features
        )

    return await _execute(ctx, "segment", plan, relay=relay)


@mcp.tool(title="Audio features", annotations=JOB)
async def audio_features(
    ctx: Context,
    analysis_id: AnalysisId = None,
    file_path: AnalysisFilePath = None,
) -> JobResult:
    """Measure energy, danceability and loudness for the song and each section, plus the key, mode and tatum.

    Give the analysis_id from segment: nothing is uploaded again. Counts as one run (on an account's
    free runs it comes with the analysis); a file_path runs segment first, one more run. Needs no
    stems, so it can run straight after segment. Energy and danceability run 0-1: energy reflects
    loudness, rhythmic activity and low end; danceability, how strong and regular the beat is. Both
    are measured per section, so a drop reads higher than its breakdown. `loudness_lufs` is
    integrated loudness in LUFS. The values are in `metadata`: `key` and `camelot`, `features`
    (energy, danceability, loudness_lufs, mode, mode_confidence, tatum) and `sections` (label,
    start, end, energy, danceability, loudness_lufs); null means not measured. They are saved to the
    results folder.
    """  # noqa: E501 (the first line is the bundle manifest's text, word for word)
    return await _addon(ctx, "audio_features", "audio_features", analysis_id, file_path, _as_dict)


@mcp.tool(title="Tag audio", annotations=JOB)
async def tag_audio(
    ctx: Context,
    analysis_id: AnalysisId = None,
    file_path: AnalysisFilePath = None,
) -> JobResult:
    """Tag a track: genres, instruments and moods for the mix and each part, plus a written description.

    Give the analysis_id from segment: nothing is uploaded again. Counts as one run (on an account's
    free runs it comes with the analysis); a file_path runs segment first, one more run. Tags read
    the track's stems, which Audial makes automatically after each analysis: right after a new
    analysis this waits for them (a few minutes). The tags are in `metadata`: `genres`,
    `instruments` and `moods` of the mix, `stems` (drums, bass, melody, vocals: each {instruments,
    moods}, or {silent: true} when that part is silent) and `description`. They are saved to the
    results folder.
    """  # noqa: E501 (the first line is the bundle manifest's text, word for word)
    return await _addon(ctx, "tag_audio", "tags", analysis_id, file_path, _as_dict)


@mcp.tool(title="Get lyrics", annotations=JOB)
async def get_lyrics(
    ctx: Context,
    analysis_id: AnalysisId = None,
    file_path: AnalysisFilePath = None,
) -> JobResult:
    """Transcribe a track's lyrics as timed lines.

    Give the analysis_id from segment: nothing is uploaded again. Counts as one run (on an account's
    free runs it comes with the analysis); a file_path runs segment first, one more run. Lyrics read
    the vocal stem, which Audial makes automatically after each analysis: right after a new analysis
    this waits for it (a few minutes). `metadata.lines` has one {start, end, text} per line in
    seconds on the track's timeline, and `vocal_start` when the vocal starts. Word timings ([word,
    start, end]) are in the saved lyrics.json. A track without vocals comes back with no lines and
    `vocal_start` null.
    """
    return await _addon(ctx, "get_lyrics", "lyrics", analysis_id, file_path, _lyrics_metadata)


MASTER_NEEDS_REFERENCE = (
    "Mastering matches the mix to a reference track, so it needs one. Ask the user for a finished,"
    " mastered song in a similar style (attached, or a direct link to the file) and pass it as"
    " reference_file."
)


@mcp.tool(title="Master a track", annotations=JOB)
async def master(
    ctx: Context,
    file_path: FilePath,
    reference_file: Annotated[
        str | None,
        FileArg,
        Field(
            description=(
                "Required: a reference track, a finished and mastered song in a similar style, "
                "whose loudness and tone the master should match."
            )
        ),
    ] = None,
) -> JobResult:
    """Master a mix to match a reference track.

    Use for a finished stereo mix, not for separate stems. Needs reference_file: a finished,
    mastered song in a similar style; if the user has not given one, ask for it before calling.
    Takes a few minutes and counts as one run. The master goes to a new results
    folder; the source is unchanged.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        # Audial's mastering matches the mix to a reference track and cannot run without one: the
        # API answered 500 after the upload (2026-12-07). Say so before anything is sent.
        if not reference_file:
            raise ValidationError(MASTER_NEEDS_REFERENCE)
        src = _file(file_path, AUDIO_EXTENSIONS, "audio file")
        ref = _file(reference_file, AUDIO_EXTENSIONS, "reference audio file")
        return slugify(src.stem), lambda out: audial.master(
            file_path=str(src),
            reference_file=str(ref),
            results_folder=str(out),
            on_progress=relay.on_progress,
        )

    return await _execute(ctx, "master", plan, relay=relay)


@mcp.tool(title="Generate a sample pack", annotations=JOB)
async def generate_samples(
    ctx: Context,
    file_path: Annotated[
        str | None, FileArg, Field(description=f"{AUDIO_FILE} Give this or analysis_id.")
    ] = None,
    analysis_id: AnalysisId = None,
    job_type: Annotated[
        str | None,
        Field(
            description=(
                "Sample pack job type accepted by Audial (default engine choice when omitted)."
            )
        ),
    ] = None,
    components: Annotated[
        list[str] | None,
        Field(description="Which components to sample, e.g. ['drums', 'bass']."),
    ] = None,
    genre: Annotated[
        GenreName | None,
        Field(description="Genre hint, one of the listed values; leave it out otherwise."),
    ] = None,
) -> JobResult:
    """Extract a sample pack (one-shots and loops) from a finished track or a short loop.

    Use when the user wants drum hits or loops taken from a finished track, or a loop split into
    its drums, bass and melody. From a loop (30 s or less) the pack also has drum loops under
    `drum_loops/` (drum_loop_Loop_1_{16,8,4,1}beat). With the
    analysis_id from segment, the pack is built from that analysis's sections and the stems
    Audial made for it: nothing is uploaded again, and it counts as one run (on an account's
    free runs it comes with the analysis); right after a new analysis it waits a few minutes
    for the stems. With file_path it runs the
    `sample-pack` pipeline: prepares the track (analysis and stems together), then builds the
    pack; one call, counted as one run, each step reported as it starts and finishes. If that
    call times out the job keeps running: pipeline_status finds it. Samples go to a new
    results folder.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        given, src = _analysis_source(analysis_id, file_path)
        # Only the source that was given is passed, so an SDK without `analysis_id` still
        # takes a file.
        source = {"file_path": str(src)} if src is not None else {"analysis_id": given}
        slug = slugify(src.stem) if src is not None else slugify(given or "", "analysis")
        return slug, lambda out: audial.generate_samples(
            **source,
            job_type=job_type,
            components=components,
            genre=genre,
            results_folder=str(out),
            on_progress=relay.on_progress,
        )

    return await _execute(ctx, "generate_samples", plan, relay=relay)


@mcp.tool(title="Audio to MIDI", annotations=JOB)
async def generate_midi(
    ctx: Context,
    file_path: FilePath,
    bpm: Annotated[
        float | None,
        Field(description="Override the detected tempo for note quantisation."),
    ] = None,
) -> JobResult:
    """Transcribe an audio file to MIDI.

    Use to get notes out of audio. On a full mix, run stem_split first and transcribe the stem
    you want. Counts as one run. MIDI files go to a new results folder; the source is unchanged.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        src = _file(file_path, AUDIO_EXTENSIONS, "audio file")
        return slugify(src.stem), lambda out: audial.generate_midi(
            file_path=str(src),
            bpm=bpm,
            results_folder=str(out),
            max_wait=_settings.job_timeout_s + SDK_WAIT_HEADROOM_S,
            on_progress=relay.on_progress,
        )

    return await _execute(ctx, "generate_midi", plan, relay=relay)


@mcp.tool(title="Generate music", annotations=JOB)
async def generate_music(
    ctx: Context,
    prompt: Annotated[
        str,
        Field(
            description=(
                "Style description: genre, mood, instruments, vocal character. Tempo and key "
                "words in the prompt steer the model more than the numeric bpm/key fields, "
                "which are hints, not constraints."
            )
        ),
    ],
    task_type: Annotated[
        str,
        Field(description=("text2music (default), cover, remix, lego, or understand.")),
    ] = "text2music",
    lyrics: Annotated[
        str | None,
        Field(
            description=(
                "Lyrics with optional section tags like [Verse] and [Chorus]. Omit them and, "
                "for text2music, Audial writes lyrics from the prompt and sings them (they come "
                "back in the result). For no vocals, set instrumental=true."
            )
        ),
    ] = None,
    source_file: Annotated[
        str | None,
        FileArg,
        Field(description=("Local audio file; required for remix, lego, understand.")),
    ] = None,
    reference_file: Annotated[
        str | None,
        FileArg,
        Field(description="Local audio file; required for cover."),
    ] = None,
    bpm: Annotated[int | None, Field(description="Tempo hint in beats per minute.")] = None,
    key_scale: Annotated[str | None, Field(description="Key hint, e.g. 'G major'.")] = None,
    time_signature: Annotated[str | None, Field(description="e.g. '4/4'.")] = None,
    audio_duration: Annotated[
        float | None,
        Field(
            description=(
                "Length in seconds, up to 360 (longer is capped; on free runs, 30). text2music "
                "ends close to it. Omitted: the length follows the lyrics, and a cover follows "
                "its reference."
            )
        ),
    ] = None,
    vocal_language: Annotated[
        str,
        Field(description="Language code for vocals, e.g. 'en'."),
    ] = "en",
    audio_cover_strength: Annotated[
        float | None,
        Field(description="0-1 fidelity to the original for cover/remix."),
    ] = None,
    repainting_start: Annotated[
        float | None,
        Field(description="Remix start time in seconds."),
    ] = None,
    repainting_end: Annotated[
        float | None,
        Field(description="Remix end time in seconds (-1 = end)."),
    ] = None,
    batch_size: Annotated[
        int,
        Field(description="Number of songs, 1-8, each 2 credits (free runs make one)."),
    ] = 1,
    seed: Annotated[int | None, Field(description="Seed for reproducible output.")] = None,
    audio_format: Annotated[
        str,
        Field(description="mp3, wav, flac, opus or aac."),
    ] = "mp3",
    track_name: Annotated[
        str | None,
        Field(
            description=(
                "Track to emphasise for lego: vocals, drums, bass, guitar, piano, "
                "strings, synth, other."
            )
        ),
    ] = None,
    instrumental: Annotated[bool, Field(description="Generate without vocals.")] = False,
    negative_prompt: Annotated[
        str | None,
        Field(description="What to avoid, comma-separated."),
    ] = None,
) -> JobResult:
    """Generate music with the Audial music model.

    Text to music, covers, remixes, lego (re-render with one track emphasised),
    or analysis (understand). Use for new or transformed music, not to edit an existing mix:
    that is master or stem_split. Takes a few minutes, and audio goes to a new results folder.
    Each song uses 2 credits (batch_size 3 uses 6); understand uses 1. On an account's free
    runs it makes one song of up to 30 seconds, a remix section must start in the first 30
    seconds, and the summary says the song is a preview. When Audial wrote the lyrics, the
    summary has them: show them to the user, who can edit them and run again with `lyrics`.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        src = _file(source_file, AUDIO_EXTENSIONS, "source audio file") if source_file else None
        ref = (
            _file(reference_file, AUDIO_EXTENSIONS, "reference audio file")
            if reference_file
            else None
        )
        slug = slugify("_".join(prompt.split()[:3]), fallback="music")
        return slug, lambda out: audial.generate_music(
            prompt=prompt,
            task_type=task_type,
            lyrics=lyrics,
            source_file=str(src) if src else None,
            reference_file=str(ref) if ref else None,
            bpm=bpm,
            key_scale=key_scale,
            time_signature=time_signature,
            audio_duration=audio_duration,
            vocal_language=vocal_language,
            audio_cover_strength=audio_cover_strength,
            repainting_start=repainting_start,
            repainting_end=repainting_end,
            batch_size=batch_size,
            seed=seed,
            audio_format=audio_format,
            track_name=track_name,
            instrumental=instrumental,
            negative_prompt=negative_prompt,
            results_folder=str(out),
            max_wait=_settings.job_timeout_s + SDK_WAIT_HEADROOM_S,
            on_progress=relay.on_progress,
        )

    return await _execute(ctx, "generate_music", plan, relay=relay)


@mcp.tool(title="Resynthesize a one-shot into a synth preset", annotations=JOB)
async def sound2vital(
    ctx: Context,
    file_path: Annotated[
        str,
        FileArg,
        Field(
            description=(
                f"{RESYNTH_INPUT} The result is an editable Audial Synth (.vital) preset that "
                "reproduces its timbre."
            )
        ),
    ],
) -> JobResult:
    """Turn one isolated sound into an editable Audial Synth preset.

    Not for loops or melodies, which give a poor preset. If the result's summary says the match
    is weak, tell the user and suggest trimming the input to one note.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        src = _file(file_path, AUDIO_EXTENSIONS, "audio file")
        return slugify(src.stem), lambda out: audial.sound2vital(
            file_path=str(src),
            results_folder=str(out),
            max_wait=_settings.job_timeout_s + SDK_WAIT_HEADROOM_S,
            on_progress=relay.on_progress,
        )

    return await _execute(ctx, "sound2vital", plan, relay=relay)


@mcp.tool(title="Resynthesize a one-shot into a Serum 2 preset", annotations=JOB)
async def sound2serum(
    ctx: Context,
    file_path: Annotated[
        str,
        FileArg,
        Field(
            description=(
                f"{RESYNTH_INPUT} The result is an editable Xfer Serum 2 (.SerumPreset) preset "
                "that reproduces its timbre. No plugin needed -- open it in Serum 2.1+."
            )
        ),
    ],
) -> JobResult:
    """Turn one isolated sound into an editable Xfer Serum 2 preset.

    Not for loops or melodies, which give a poor preset. If the result's summary says the match
    is weak, tell the user and suggest trimming the input to one note.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        src = _file(file_path, AUDIO_EXTENSIONS, "audio file")
        return slugify(src.stem), lambda out: audial.sound2serum(
            file_path=str(src),
            results_folder=str(out),
            max_wait=_settings.job_timeout_s + SDK_WAIT_HEADROOM_S,
            on_progress=relay.on_progress,
        )

    return await _execute(ctx, "sound2serum", plan, relay=relay)


@mcp.tool(title="Sing lyrics in a reference voice", annotations=JOB)
async def text2vox(
    ctx: Context,
    reference_file: Annotated[
        str,
        FileArg,
        Field(
            description=(
                "Short clip of the reference voice (timbre). It must be the user's own voice, or "
                "one whose owner has given consent; the user is responsible for that."
            )
        ),
    ],
    lyrics: Annotated[
        str,
        Field(
            description=(
                "Lyrics to sing. With lyrics_mode 'per_note' this is pipe-delimited, one "
                "token per MIDI note, e.g. 'amazing|-|-|grace|-|how|sweet|the|sound'; "
                "otherwise it is ordinary text."
            )
        ),
    ],
    midi_file: Annotated[
        str | None,
        FileArg,
        Field(
            description=(
                "MIDI melody (.mid). Give this or melody_audio_file. text2vox sings one note "
                "at a time: the MIDI must be a single melody line, not chords or harmony. Two "
                "notes that start together, or a note that starts more than 50 ms before the "
                "previous one ends, is refused before anything runs, naming the note number "
                "and its time (overlaps of 50 ms or less are fine). With lyrics_mode=per_note, "
                "a note with no length or a note that never ends is refused too."
            )
        ),
    ] = None,
    melody_audio_file: Annotated[
        str | None,
        FileArg,
        Field(description="Audio whose melody is transcribed and followed, if no MIDI."),
    ] = None,
    word_timestamps_file: Annotated[
        str | None,
        FileArg,
        Field(description="Optional JSON word timings."),
    ] = None,
    lyrics_mode: Annotated[
        str,
        Field(
            description=(
                "How the lyrics line up with the melody. 'auto' (default): ordinary text, "
                "one word per MIDI note, aligned for you (word_timestamps_file helps). "
                "'1to1': the text is passed to the synthesizer untouched. 'per_note': "
                "exact control -- the lyrics are pipe-delimited with one token per MIDI "
                "note, in order. In per_note mode a token is either a syllable sung on "
                "that note ('grace') or a HOLD, which keeps the previous syllable going "
                "through this note: write a hold as '-' (preferred), '+', or an empty "
                "token (a double pipe). So 'amazing|-|-|grace|-|how|sweet|the|sound' sings "
                "'amazing' across notes 1-3 and 'grace' across notes 4-5, and needs a MIDI "
                "file with exactly 9 notes. There is no rest token: a note that should be "
                "silent must not be in the MIDI. The token count has to equal the note "
                "count and the first token has to be a syllable, never a hold. The MIDI must also "
                "be a single melody line (one note at a time, no chords or harmony)."
            )
        ),
    ] = "auto",
    reference_text: Annotated[
        str | None,
        Field(description="Transcript of the reference clip, if known."),
    ] = None,
    cfg_strength: Annotated[float | None, Field(description="Guidance strength.")] = None,
    nfe_steps: Annotated[
        int | None,
        Field(description="Synthesis steps; more is slower and cleaner."),
    ] = None,
    pitch_shift: Annotated[
        float | None,
        Field(description="Semitones to shift the melody."),
    ] = None,
    strict_pitch: Annotated[
        bool | None,
        Field(description="Force exact pitch to the melody."),
    ] = None,
    bend_smoothing_ms: Annotated[
        float | None,
        Field(description="Pitch-bend smoothing window in ms."),
    ] = None,
    no_pitch_bends: Annotated[bool | None, Field(description="Disable pitch bends.")] = None,
    leading_silence_s: Annotated[
        float | None,
        Field(description="Silence before the first note, seconds."),
    ] = None,
    seed: Annotated[int | None, Field(description="Seed for reproducible output.")] = None,
) -> JobResult:
    """Synthesize a sung vocal (and MIDI) from lyrics, a melody and a reference voice.

    The reference voice must be the user's own, or one whose owner has given consent: the user is
    responsible for that. Do not use it to imitate a real person who has not agreed.

    Needs both a reference clip of the voice and a melody, as MIDI or audio. A MIDI melody must be
    one note at a time: a single melody line, not chords or harmony. lyrics_mode decides
    how the lyrics are lined up with the melody's notes; "per_note" is the one that gives exact
    control. See the lyrics_mode and lyrics descriptions. Takes a few minutes and uses 2 credits.
    The melody can be up to 2 minutes long, and up to 30 seconds on an account's free runs: a
    longer one is refused before anything runs, with a message to pass on. Audio and MIDI go to
    a new results folder.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        ref = _file(reference_file, AUDIO_EXTENSIONS, "reference audio file")
        mid = _file(midi_file, MIDI_EXTENSIONS, "MIDI file") if midi_file else None
        mel = (
            _file(melody_audio_file, AUDIO_EXTENSIONS, "melody audio file")
            if melody_audio_file
            else None
        )
        wts = (
            _file(word_timestamps_file, JSON_EXTENSIONS, "word timestamps JSON file")
            if word_timestamps_file
            else None
        )
        return slugify(ref.stem), lambda out: audial.text2vox(
            reference_file=str(ref),
            lyrics=lyrics,
            midi_file=str(mid) if mid else None,
            melody_audio_file=str(mel) if mel else None,
            word_timestamps_file=str(wts) if wts else None,
            lyrics_mode=lyrics_mode,
            reference_text=reference_text,
            cfg_strength=cfg_strength,
            nfe_steps=nfe_steps,
            pitch_shift=pitch_shift,
            strict_pitch=strict_pitch,
            bend_smoothing_ms=bend_smoothing_ms,
            no_pitch_bends=no_pitch_bends,
            leading_silence_s=leading_silence_s,
            seed=seed,
            results_folder=str(out),
            max_wait=_settings.job_timeout_s + SDK_WAIT_HEADROOM_S,
            on_progress=relay.on_progress,
        )

    return await _execute(ctx, "text2vox", plan, relay=relay)


# Vocal to Vocal's consent sentence: the same text on every Audial surface.
VOX2VOX_CONSENT = "This is my voice, or I have permission from the person whose voice it is."
VOX2VOX_CONSENT_REFUSAL = (
    f'Vocal to Vocal needs consent: set consent: true to confirm "{VOX2VOX_CONSENT}"'
)


@mcp.tool(title="Change the voice of a recording", annotations=JOB)
async def vox2vox(
    ctx: Context,
    source_file: Annotated[
        str,
        FileArg,
        Field(
            description=(
                "The recording to convert: the user's singing or speech, 1 s to 5 min. A dry "
                "vocal works best; if it has music behind it, set separate to true. "
                f"{AUDIO_FILE}"
            )
        ),
    ],
    reference_file: Annotated[
        str,
        FileArg,
        Field(
            description=(
                "A recording of the voice to use, at least 3 s; of a longer one the clearest "
                "15 s are used. It must be the user's own voice, or one whose owner has given "
                f"consent; the user is responsible for that. {AUDIO_FILE}"
            )
        ),
    ],
    consent: Annotated[
        bool,
        Field(
            description=(
                f'true only once the user has confirmed: "{VOX2VOX_CONSENT}" Ask the user '
                "first (once for each voice they use); never assume it. Without it nothing runs."
            )
        ),
    ],
    mode: Annotated[
        Literal["singing", "speech"],
        Field(description="'singing' (default) or 'speech'."),
    ] = "singing",
    pitch: Annotated[
        Literal["auto"] | Annotated[int, Field(ge=-24, le=24)],
        Field(
            description=(
                "'auto' (default) or a whole number of semitones from -24 to 24. In singing, "
                "'auto' moves the recording by whole octaves only, so it sits in the voice's "
                "range and stays in key with its music; a number shifts it by that many "
                "semitones and changes the key. In speech, 'auto' follows the voice's own pitch."
            )
        ),
    ] = "auto",
    quality: Annotated[
        Literal["fast", "standard", "high"],
        Field(description="'fast', 'standard' (default) or 'high'. Higher is slower."),
    ] = "standard",
    seed: Annotated[
        int | None,
        Field(
            ge=0,
            le=2147483647,
            description=(
                "Seed, 0 to 2147483647. The same seed gives the same take; change it for a new "
                "take."
            ),
        ),
    ] = None,
    separate: Annotated[
        bool,
        Field(
            description=(
                "true when the recording has music in it: the vocal is separated first, "
                "converted, and put back over the music as mix.wav. If the vocal can't be "
                "separated, the run fails."
            )
        ),
    ] = False,
) -> JobResult:
    """Change the voice of a recording: the same performance, sung or spoken in another voice.

    The words, timing, phrasing and melody of the recording stay; only the voice changes. Before
    calling, ask the user to confirm: "This is my voice, or I have permission from the person
    whose voice it is." Set consent to true only once they have; the user is responsible for
    owning the voice or having its owner's consent. Do not use it to imitate a real person who
    has not agreed.

    Returns vox.wav, the converted vocal (the same length and start as the recording), and,
    with separate, mix.wav: that vocal over the original music. Takes a few minutes and counts
    as one run, separation included; a call refused before the job starts (without consent, for
    one) does not count. Audio goes to a new results folder.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        # Before anything is fetched or uploaded: without consent, nothing happens at all.
        if consent is not True:
            raise ValidationError(VOX2VOX_CONSENT_REFUSAL)
        src = _file(source_file, AUDIO_EXTENSIONS, "recording (audio file)")
        ref = _file(reference_file, AUDIO_EXTENSIONS, "voice recording (audio file)")
        return slugify(src.stem), lambda out: audial.vox2vox(
            source_file=str(src),
            reference_file=str(ref),
            consent=consent,
            mode=mode,
            pitch=pitch,
            quality=quality,
            seed=seed,
            separate=separate,
            results_folder=str(out),
            max_wait=_settings.job_timeout_s + SDK_WAIT_HEADROOM_S,
            on_progress=relay.on_progress,
        )

    return await _execute(ctx, "vox2vox", plan, relay=relay)


ADD_VOCALS_DESCRIPTION = (
    "Sings the given lyrics over the user's own instrumental and returns the beat with vocals "
    "plus the vocal alone. Both are the beat's exact length and start with it, so they line up "
    "when placed together. The beat is not changed. Costs 4 credits. Takes several minutes. "
    "Needs lyrics."
)

# The languages the lyrics can be sung in; `unknown` lets Audial tell from the lyrics.
VocalLanguage = Literal[
    "en", "zh", "ja", "ko", "es", "fr", "de", "pt", "it", "ru", "ar", "hi", "unknown"
]

MASHUP_SONG = (
    "A whole song, longer than 30 s and at most 10 minutes, that the user has the rights to."
)


def _mashup_result(result: Any) -> dict[str, Any]:
    """What a finished mashup tells the model: its id, tempo, keys, length and notes.

    The SDK also returns the run record, whose plan lists every bar of both songs: too long
    to be worth the model's while, so it stays out.
    """
    if not isinstance(result, dict):
        return {"result": result}
    shaped: dict[str, Any] = {"execution_id": result.get("mashup_id")}
    for key in ("tempo", "key", "duration_s", "warnings", "ableton_project_error"):
        if result.get(key) is not None:
            shaped[key] = result[key]
    return shaped


def _mashup_note(tool: str, raw: Any) -> str:
    """A finished mashup's tempo, keys and notes, said in the summary so they reach the user."""
    if tool != "mashup" or not isinstance(raw, dict):
        return ""
    note = ""
    tempo = raw.get("tempo") if isinstance(raw.get("tempo"), dict) else {}
    if tempo.get("bpm") is not None:
        note += (
            f" It plays at {tempo['bpm']} BPM (song A {tempo.get('song_a_bpm')} BPM, "
            f"song B {tempo.get('song_b_bpm')} BPM)."
        )
    key = raw.get("key") if isinstance(raw.get("key"), dict) else {}
    if key.get("song_a") or key.get("song_b"):
        shift = key.get("song_b_semitones")
        moved = f", song B moved {shift} semitones" if isinstance(shift, int) and shift else ""
        note += f" Keys: song A {key.get('song_a')}, song B {key.get('song_b')}{moved}."
    for warning in raw.get("warnings") or []:
        if isinstance(warning, str):
            note += f" {warning}"
    if raw.get("ableton_project_error"):
        note += f" The Ableton project was not made: {raw['ableton_project_error']}"
    return note


@mcp.tool(title="Mash up two songs", annotations=JOB)
async def mashup(
    ctx: Context,
    song_a_file: Annotated[
        str,
        FileArg,
        Field(
            description=(
                f"Song A, which gives the beat (its instrumental). {AUDIO_FILE} {MASHUP_SONG}"
            )
        ),
    ],
    song_b_file: Annotated[
        str,
        FileArg,
        Field(description=f"Song B, which gives the vocal. {AUDIO_FILE} {MASHUP_SONG}"),
    ],
    format: Annotated[
        Literal["mp3", "wav"],
        Field(description="Format of the mashup. Default mp3."),
    ] = "mp3",
    ableton_project: Annotated[
        bool,
        Field(
            description=(
                "Also make an Ableton Live project (Live 11 or later): song A and song B on "
                "their own tracks, warped to song A's bars, with song A's sections as "
                "locators. It counts as nothing extra. Default false."
            )
        ),
    ] = False,
) -> JobResult:
    """Mix two songs into one: song A's beat under song B's vocal, beatmatched and in key.

    Use when the user wants a mashup, or one song's vocal over another song's beat. If it is
    not clear which song gives the beat and which the vocal, ask. Use only songs the user has
    the rights to. Takes a few minutes (both songs are analysed and split first) and counts
    as 4 runs (on an account's free runs it uses all of them); a mashup that fails counts as
    none. Returns the mashup and song B's vocal as placed in it, and the Live project when
    asked for. Relay the summary's notes (tempo, keys, a large tempo change) to the user.
    """
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        a = _file(song_a_file, AUDIO_EXTENSIONS, "audio file for song A")
        b = _file(song_b_file, AUDIO_EXTENSIONS, "audio file for song B")

        def call(out: Path) -> dict[str, Any]:
            return _mashup_result(
                audial.mashup(
                    song_a=str(a),
                    song_b=str(b),
                    format=format,
                    ableton_project=ableton_project,
                    results_folder=str(out),
                    on_progress=relay.on_progress,
                    max_wait=_settings.job_timeout_s + SDK_WAIT_HEADROOM_S,
                )
            )

        return slugify(f"{a.stem} x {b.stem}"), call

    return await _execute(ctx, "mashup", plan, relay=relay)


def _add_vocals_result(result: Any) -> dict[str, Any]:
    """What a finished add_vocals tells the model: its id, the two file names, tempo and key.

    The SDK's local paths stay out; the files come back in the result's file list.
    """
    if not isinstance(result, dict):
        return {"result": result}
    shaped: dict[str, Any] = {"execution_id": result.get("exe_id")}
    for key in ("mix", "vocal"):
        if isinstance(result.get(key), str):
            shaped[key] = Path(result[key]).name
    for key in ("bpm", "key"):
        if result.get(key) is not None:
            shaped[key] = result[key]
    warnings = result.get("warnings")
    if isinstance(warnings, list):
        shaped["warnings"] = [w for w in warnings if isinstance(w, str) and w]
    return shaped


def _add_vocals_note(tool: str, raw: Any) -> str:
    """Which file is which for Add Vocals, where the vocal goes in a project, and the notes.

    A note (the vocal not stretched to the beat's tempo, say) is said as it is, and then the
    summary does not promise that the vocal lines up.
    """
    if tool != "add_vocals" or not isinstance(raw, dict):
        return ""
    mix, vocal = raw.get("mix"), raw.get("vocal")
    warnings = [w for w in raw.get("warnings") or [] if isinstance(w, str) and w]
    note = ""
    if mix and vocal:
        note = (
            f" {mix} is the beat with the vocals on it; {vocal} is the vocal alone. Both are"
            " exactly the beat's length and start with it, so the vocal can go on its own track"
            " at the beat's position" + ("." if warnings else " and line up.")
        )
    tempo = f"{raw['bpm']} BPM" if raw.get("bpm") is not None else ""
    key = str(raw["key"]) if raw.get("key") else ""
    if tempo or key:
        note += f" The beat is at {' in '.join(x for x in (tempo, key) if x)}."
    if warnings:
        note += " Notes on the result, to tell the user: " + " ".join(warnings)
    return note


@mcp.tool(
    title="Add vocals to a beat",
    description=ADD_VOCALS_DESCRIPTION,
    annotations=JOB,
)
async def add_vocals(
    ctx: Context,
    beat: Annotated[
        str,
        FileArg,
        Field(
            description=(
                "The user's own instrumental (the beat), 30 s to 6 minutes long, that the user "
                f"has the rights to. {AUDIO_FILE}"
            )
        ),
    ],
    lyrics: Annotated[
        str,
        Field(
            description=(
                "The words to sing. Required: ask the user for them if they have not given "
                "any. Write lyrics only when the user asks you to, and show them to the user "
                "before running."
            )
        ),
    ],
    style: Annotated[
        str | None,
        Field(
            description=(
                "The style of the singing, in a few words, e.g. 'warm soul, female'. Optional."
            )
        ),
    ] = None,
    vocal_language: Annotated[
        VocalLanguage,
        Field(
            description=(
                "Language code of the lyrics; 'unknown' lets it be told from them. Default 'en'."
            )
        ),
    ] = "en",
    audio_format: Annotated[
        Literal["mp3", "wav"],
        Field(description="Format of both files. Default mp3."),
    ] = "mp3",
) -> JobResult:
    relay = ProgressRelay()

    def plan() -> tuple[str, Callable[[Path], Any]]:
        # Before anything is fetched or uploaded: no lyrics, nothing to sing.
        if not lyrics.strip():
            raise ValidationError("lyrics: give the words to sing")
        src = _file(beat, AUDIO_EXTENSIONS, "beat (audio file)")
        return slugify(src.stem), lambda out: _add_vocals_result(
            audial.add_vocals(
                beat=str(src),
                lyrics=lyrics,
                prompt=(style or "").strip() or None,
                vocal_language=vocal_language,
                audio_format=audio_format,
                results_folder=str(out),
                on_progress=relay.on_progress,
                max_wait=_settings.job_timeout_s + SDK_WAIT_HEADROOM_S,
            )
        )

    return await _execute(ctx, "add_vocals", plan, relay=relay)


# The tools `service_status` reports on, as its `tool` argument lists them.
STATUS_TOOLS = (
    "stem_split",
    "analyze",
    "segment",
    "audio_features",
    "tag_audio",
    "get_lyrics",
    "master",
    "generate_samples",
    "generate_midi",
    "generate_music",
    "sound2vital",
    "sound2serum",
    "text2vox",
    "vox2vox",
)


def _status_tool_description(tools: Sequence[str]) -> str:
    listed = f"{', '.join(tools[:-1])} or {tools[-1]}"
    return f"Audial tool to report on: {listed}. Omit for all of them."


# The tools the endpoint serving the current call leaves out (see `CLAUDE_OMITTED_TOOLS`).
_omitted_tools: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "audial_mcp_omitted_tools", default=frozenset()
)


@mcp.tool(title="Service status", annotations=ACCOUNT_READ)
async def service_status(
    ctx: Context,
    tool: Annotated[
        str | None,
        Field(description=_status_tool_description(STATUS_TOOLS)),
    ] = None,
) -> dict[str, Any]:
    """Which Audial tools have a worker awake right now, and what a cold one will cost.

    Audial's GPU workers scale to zero. A tool reported `warm: false` will spend
    `expectedColdStartMs` starting a worker before it does any work -- a few minutes, once --
    on top of the job's own `expectedRunMs`. Worth checking before starting a long job, and
    worth telling the user about with the `notice` text when something is cold: otherwise the
    wait looks like a hang. Nothing here starts a job or costs anything.
    """
    if _startup_error is not None:
        raise ToolError(str(_startup_error))
    try:
        # An endpoint that leaves tools out doesn't report on them, by either name.
        omitted = _omitted_tools.get()
        hidden = omitted | {STATUS_FUNCTIONS[t] for t in omitted if t in STATUS_FUNCTIONS}
        if tool is not None and (
            tool in hidden
            or (
                tool not in STATUS_FUNCTIONS
                and tool not in _ADDON_FUNCTIONS
                and tool not in _API_FUNCTIONS
            )
        ):
            known = ", ".join(sorted({*STATUS_FUNCTIONS, *_ADDON_FUNCTIONS} - omitted))
            # A tool name is repeated back; anything else (an id, say) is not.
            shown = repr(tool) if _TOOL_NAME_RE.fullmatch(tool) else "That"
            raise ValidationError(
                f"{shown} is not an Audial tool. Give one of: {known}, or omit it for all."
            )
        await _apply_credentials(ctx)
        function = _ADDON_FUNCTIONS.get(tool, tool) if tool is not None else None
        doc = await anyio.to_thread.run_sync(lambda: audial.status(function))
        if not isinstance(doc, dict):
            return _for_caller({"result": _redact(doc)})
        if hidden and isinstance(doc.get("items"), list):
            doc = {
                **doc,
                "items": [
                    item
                    for item in doc["items"]
                    if not (isinstance(item, dict) and item.get("function") in hidden)
                ],
            }

        result: dict[str, Any] = _redact(doc)
        cold = [
            item.get("function")
            for item in (doc.get("items") or [])
            if isinstance(item, dict) and item.get("warm") is False
        ]
        if cold:
            # The same sentence the SDK's CLI, the website and both plugins show, so the
            # user hears one explanation for the wait wherever they are.
            coldest = max(
                (
                    item.get("expectedColdStartMs") or 0
                    for item in doc.get("items") or []
                    if isinstance(item, dict) and item.get("warm") is False
                ),
                default=0,
            )
            result["cold"] = cold
            result["notice"] = audial.warmup.cold_start_message(coldest)
        return _for_caller(result)
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _tool_error(exc, tool="service_status") from None


@mcp.tool(title="API usage", annotations=ACCOUNT_READ)
async def usage(ctx: Context) -> dict[str, Any]:
    """This month's Audial API usage: plan, monthly limit, calls used and left, and the reset time.

    `resetsAt` is milliseconds since the epoch (null before the first call this period). When
    `remaining` is 0 and `topupRemaining` is 0, further calls are refused until the reset.
    Reading this does not count as a call.
    """
    if _startup_error is not None:
        raise ToolError(str(_startup_error))
    try:
        await _apply_credentials(ctx)
        block = await anyio.to_thread.run_sync(audial.usage)
        if not isinstance(block, dict):
            return {"usage": None, "notice": "Audial reported no API usage for this account."}
        if _remote is not None and remote_mode.chatgpt_caller():
            return plain.plain_usage(_redact(block))
        return _redact(block)
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _tool_error(exc, tool="usage") from None


# --- the affiliate program ---------------------------------------------------------------------

PAYOUT_LINK_NOTE = (
    "The link opens Stripe, to finish payout setup or to manage payouts. "
    "The person must open it themselves."
)


def _affiliate_error(exc: BaseException, *, tool: str) -> ToolError:
    """A tool error that keeps the API's error code (CODE_TAKEN, RECONNECT_REQUIRED ...), so the
    model can tell the person what to change."""
    error = _tool_error(exc, tool=tool)
    code = getattr(exc, "code", None)
    if isinstance(exc, AudialAPIError) and isinstance(code, str) and code not in str(error):
        return ToolError(f"{error} ({code})")
    return error


@mcp.tool(title="Affiliate program terms", annotations=ACCOUNT_READ)
async def affiliate_terms() -> dict[str, Any]:
    """Read the current terms of Audial's affiliate program: version, plain summary and link.

    Show these to the person before they join. Needs no sign-in.
    """
    if _startup_error is not None:
        raise ToolError(str(_startup_error))
    try:
        return _redact(await anyio.to_thread.run_sync(audial.affiliate_terms))
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _affiliate_error(exc, tool="affiliate_terms") from None


@mcp.tool(title="Affiliate status", annotations=ACCOUNT_READ)
async def affiliate_status(ctx: Context) -> dict[str, Any]:
    """Whether the account is in Audial's affiliate program, and if so its code, link and earnings.

    Also says whether payout setup is complete.
    `codeActive` turns true once Stripe payout setup is complete. `newerTerms` appears when the
    terms have changed since the person agreed. Reading this changes nothing.
    """
    if _startup_error is not None:
        raise ToolError(str(_startup_error))
    try:
        await _apply_credentials(ctx)
        return _redact(await anyio.to_thread.run_sync(audial.affiliate_status))
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _affiliate_error(exc, tool="affiliate_status") from None


AFFILIATE_JOIN_DESCRIPTION = (
    "Sign the person up for Audial's affiliate program. Show them the terms from "
    "affiliate_terms and get their yes first; pass accept_terms=true only after they agree.\n\n"
    "The code is reserved at once and turns on once the person finishes payout setup (call "
    "affiliate_payout_link). Nothing is sent without accept_terms."
)


@mcp.tool(
    title="Join the affiliate program",
    description=AFFILIATE_JOIN_DESCRIPTION,
    annotations=ACCOUNT_WRITE,
)
async def affiliate_join(
    ctx: Context,
    terms_version: Annotated[
        str,
        Field(
            description=(
                "The version that affiliate_terms returned and the person was shown. "
                "Required: the person agrees to exactly that version."
            )
        ),
    ],
    code: Annotated[
        str | None,
        Field(
            description=(
                "The code to reserve: 4 to 20 letters and digits. Audial picks one when omitted."
            )
        ),
    ] = None,
    accept_terms: Annotated[
        bool,
        Field(
            description=(
                "True only after the person has read the terms from affiliate_terms and said "
                "yes. Never pass true on their behalf."
            )
        ),
    ] = False,
) -> dict[str, Any]:
    if _startup_error is not None:
        raise ToolError(str(_startup_error))
    try:
        if accept_terms is not True:
            raise ValidationError(
                "Show the person the terms from affiliate_terms and get their yes first. "
                "Call affiliate_join again with accept_terms=true only after they agree."
            )
        await _apply_credentials(ctx)
        result = await anyio.to_thread.run_sync(
            lambda: audial.affiliate_join(code=code, accept_terms=True, terms_version=terms_version)
        )
        return _redact(result)
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _affiliate_error(exc, tool="affiliate_join") from None


@mcp.tool(title="Affiliate payout setup link", annotations=ACCOUNT_WRITE)
async def affiliate_payout_link(
    ctx: Context,
    country: Annotated[
        str | None,
        Field(
            description=(
                "Two-letter country code of the person's bank account. Required the first "
                "time payouts are set up; only US is supported now."
            )
        ),
    ] = None,
) -> dict[str, Any]:
    """Get the Stripe link where the person sets up affiliate payouts.

    Give the link to the person: they open it and fill in Stripe's identity and bank form
    themselves. The affiliate code turns on once that is complete.
    """
    if _startup_error is not None:
        raise ToolError(str(_startup_error))
    try:
        await _apply_credentials(ctx)
        raw = await anyio.to_thread.run_sync(lambda: audial.affiliate_payout_link(country=country))
        url = raw.get("url") if isinstance(raw, dict) else None
        if not isinstance(url, str) or not url:
            raise AudialError("Audial did not return a payout setup link. Try again.")
        return {"url": url, "note": PAYOUT_LINK_NOTE}
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _affiliate_error(exc, tool="affiliate_payout_link") from None


@mcp.tool(title="Leave the affiliate program", annotations=ACCOUNT_LEAVE)
async def affiliate_leave(
    ctx: Context,
    confirm: Annotated[
        bool,
        Field(description="True only after the person has said they want to leave."),
    ] = False,
) -> dict[str, Any]:
    """Take the person out of Audial's affiliate program, only when they ask to leave.

    The code turns off at once and earning stops that day; what was already earned is paid
    after its hold. Nothing is sent without confirm=true.
    """
    if _startup_error is not None:
        raise ToolError(str(_startup_error))
    try:
        if confirm is not True:
            raise ValidationError(
                "Ask the person to confirm they want to leave the affiliate program, then call "
                "affiliate_leave again with confirm=true."
            )
        await _apply_credentials(ctx)
        return _redact(await anyio.to_thread.run_sync(lambda: audial.affiliate_leave(confirm=True)))
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _affiliate_error(exc, tool="affiliate_leave") from None


# Pipeline ids are Firebase push keys; the id is interpolated into the request path, so it is
# checked before it leaves here rather than trusted because the model supplied it.
_PIPELINE_ID_RE = _ID_RE


@mcp.tool(title="Pipeline status", annotations=ACCOUNT_READ)
async def pipeline_status(
    ctx: Context,
    pipeline_id: Annotated[
        str,
        Field(
            description=(
                "Id of a pipeline, as returned in `execution_id` by generate_samples on a file "
                "or by segment with `features`."
            )
        ),
    ],
) -> dict[str, Any]:
    """Look up an Audial pipeline by id: its state, each step, and the outputs so far.

    Useful when a generate_samples call on a file, or a segment call with `features`, timed
    out: the pipeline keeps running on Audial's side and this says how far it got.
    """
    if _startup_error is not None:
        raise ToolError(str(_startup_error))
    try:
        if not _PIPELINE_ID_RE.fullmatch(pipeline_id):
            raise ValidationError(
                "That is not a pipeline id (letters, digits, '_' and '-' only). "
                "Use the execution_id a segment or generate_samples result returned."
            )
        await _apply_credentials(ctx)
        status = await anyio.to_thread.run_sync(lambda: audial.pipelines.get(pipeline_id))
        return _for_caller(
            _redact(status) if isinstance(status, dict) else {"result": _redact(status)}
        )
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _tool_error(exc, tool="pipeline_status") from None


@mcp.tool(title="List previous results", annotations=LOCAL_READ_ONLY)
async def list_results(
    tool: Annotated[
        str | None,
        Field(description="Filter by tool name, e.g. 'stem_split'. Omit for all tools."),
    ] = None,
    limit: Annotated[
        int,
        Field(description="Maximum number of jobs to return, newest first.", ge=1, le=100),
    ] = 10,
) -> list[JobResult]:
    """List previous Audial results in the results folder, newest first.

    Use when the user asks where an earlier output went. Reads the local folder only: no account
    needed and nothing is sent anywhere.
    """
    if _startup_error is not None:
        raise ToolError(str(_startup_error))
    try:
        return list_jobs(_settings.results_dir, _tool_filter(tool) if tool else None, limit)
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _tool_error(exc, tool="list_results") from None


class Account(BaseModel):
    """Which Audial account this server is using."""

    signed_in: bool
    email: str | None = None
    source: str | None = Field(
        default=None, description="Where the credentials come from: 'sign-in' or 'api-key'."
    )
    summary: str


API_KEY_CONFIGURED = (
    "This server is configured with an API key (AUDIAL_API_KEY in its env), which takes "
    "priority. Remove it from the MCP client's config and restart to use browser sign-in."
)


def _account() -> Account:
    if _remote is not None:
        access = remote_mode.caller()
        email = (access.claims or {}).get("email") if access else None
        return Account(
            signed_in=access is not None,
            email=email,
            source="api-key",
            summary=f"Connected to Audial as {email or 'an Audial account'}.",
        )
    saved = _saved_sign_in()
    if _settings.api_key:
        return Account(
            signed_in=True,
            source="api-key",
            summary="Using the API key from the server's configuration.",
        )
    if saved:
        who = saved.get("email") or "your Audial account"
        return Account(
            signed_in=True,
            email=saved.get("email"),
            source="sign-in",
            summary=f"Signed in as {who}.",
        )
    return Account(
        signed_in=False,
        summary="Not signed in. Call sign_in, or any Audial tool, to sign in through the browser.",
    )


@mcp.tool(title="Show the Audial account in use", annotations=LOCAL_READ_ONLY)
async def account() -> Account:
    """Show whether this computer is signed in to Audial, and as whom.

    Use when a tool reports a credentials problem or the user asks which account is in use.
    Reads local settings only.
    """
    try:
        return _account()
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _tool_error(exc, tool="account") from None


@mcp.tool(title="Sign in to Audial", annotations=SIGN_IN)
async def sign_in(
    ctx: Context,
    switch_account: Annotated[
        bool,
        Field(description="Sign out first and sign in again, to change or repair the account."),
    ] = False,
) -> Account:
    """Sign in to Audial through the user's browser. Opens an approval page and waits for it.

    Not needed before other tools: they start the same sign-in when nobody is signed in.
    """
    try:
        if _settings.api_key:
            raise ConfigError(API_KEY_CONFIGURED)
        if switch_account:
            _saved_sign_in()
            await anyio.to_thread.run_sync(device_login.logout)
        if _saved_sign_in() is None:
            await _sign_in(ctx)
        return _account()
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _tool_error(exc, tool="sign_in") from None


@mcp.tool(title="Sign out of Audial", annotations=SIGN_OUT)
async def sign_out() -> Account:
    """Sign out of Audial on this computer and disconnect it from the account.

    Only when the user asks to sign out or switch accounts. The next job asks them to sign in
    again. Results already downloaded stay where they are.
    """
    global _pending_sign_in
    try:
        if _settings.api_key:
            raise ConfigError(API_KEY_CONFIGURED)
        _saved_sign_in()
        _pending_sign_in = None
        await anyio.to_thread.run_sync(device_login.logout)
        return _account()
    except Exception as exc:  # noqa: BLE001 — every failure becomes a ToolError
        raise _tool_error(exc, tool="sign_out") from None


# --- remote mode: the server ChatGPT and other remote clients connect to --------------------

# Tools that only make sense on the user's own computer: the local results folder, and the
# browser sign-in that saves a key on this machine.
LOCAL_ONLY_TOOLS = frozenset({"list_results", "sign_in", "sign_out"})

# Tools the Claude endpoint (/claude/mcp) neither lists nor runs. Claude's Software Directory
# Policy 4B excludes software that uses AI models to generate audio, naming music models and
# text-to-speech, unless Anthropic permits it in writing. Zach, 2026-11-28: the Claude listing
# leaves out the tools that generate music or a voice and asks no permission; everything else
# stays (stem_split, master and generate_samples included). vox2vox, which speaks or sings in
# another voice, is left out for the same reason. /mcp keeps every tool.
CLAUDE_OMITTED_TOOLS = frozenset({"generate_music", "text2vox", "vox2vox", "add_vocals"})

# The tools that use a reference voice, which must be the user's own or used with consent.
VOICE_TOOLS = ("text2vox", "vox2vox")

# Tools /mcp (ChatGPT) leaves out until OpenAI approves a plugin version that lists them: the
# approval fixes the tool list (tests/fixtures/chatgpt-tools-list-*.json), and OpenAI scans the
# server daily. `AUDIAL_MCP_CHATGPT_MASHUP=on` adds mashup, and `AUDIAL_MCP_CHATGPT_VOX2VOX=on`
# vox2vox, and `AUDIAL_MCP_CHATGPT_ADD_VOCALS=on` add_vocals, once a version listing it is
# approved.
AFFILIATE_TOOLS = frozenset(
    {
        "affiliate_terms",
        "affiliate_status",
        "affiliate_join",
        "affiliate_payout_link",
        "affiliate_leave",
    }
)
CHATGPT_HELD_TOOLS = frozenset({"mashup", "vox2vox", "add_vocals"}) | AFFILIATE_TOOLS


def _chatgpt_omit(settings: remote_mode.RemoteSettings) -> frozenset[str]:
    """The held tools /mcp leaves out: each until its own switch is on."""
    switched_on = {
        "mashup": settings.chatgpt_mashup,
        "vox2vox": settings.chatgpt_vox2vox,
        "add_vocals": settings.chatgpt_add_vocals,
        **dict.fromkeys(AFFILIATE_TOOLS, settings.chatgpt_affiliates),
    }
    return frozenset(name for name in CHATGPT_HELD_TOOLS if not switched_on[name])


REMOTE_FILE_NOTE = (
    'A file the user attached to the chat, or {"download_url": "https://...", "file_id": '
    '"any id"} for a file at a public https link (the link to the file itself).'
)


# Tools whose local description would be wrong for a remote caller.
REMOTE_DESCRIPTIONS = {
    "usage": (
        "How many Audial runs the connected account has used this month, how many are left, and "
        "when the count resets (`resetsAt`, milliseconds since the epoch; null before the first "
        "run this period). Use when the user asks how many runs they have left. Reading this "
        "does not count as a run."
    ),
    "account": (
        "Show which Audial account this connection uses, by its email. Use when a tool reports "
        "a credentials problem or the user asks which account is in use."
    ),
}


def _remote_instructions(
    settings: remote_mode.RemoteSettings, omit: frozenset[str] = frozenset()
) -> str:
    hours = max(1, settings.results_ttl_s // 3600)
    voices = [name for name in VOICE_TOOLS if name not in omit]
    rights = "Only use audio the user has the rights to"
    if voices:
        rights += (
            f", and for {' and '.join(voices)} a reference voice that is the user's own or one "
            "whose owner has given consent"
        )
    rights += ". "
    if "vox2vox" in voices:
        rights += (
            f'Before vox2vox, ask the user to confirm "{VOX2VOX_CONSENT}" and set consent to '
            "true only once they have. "
        )
    mashup = (
        ""
        if "mashup" in omit
        else "mashup mixes two songs: song A gives the beat, song B the vocal; ask which is "
        "which when it is not clear. "
    )
    add_vocals = (
        ""
        if "add_vocals" in omit
        else "add_vocals sings the user's lyrics over their own beat: it needs the lyrics, so ask "
        "for them. "
    )
    affiliates = (
        ""
        if AFFILIATE_TOOLS & omit
        else "Affiliate program: show the person affiliate_terms and get their yes before "
        "affiliate_join with accept_terms=true; they open the affiliate_payout_link themselves "
        "to finish Stripe's form; affiliate_leave only when they ask. "
    )
    return (
        "Audial runs hosted audio tools on the user's Audial account. Give each tool its audio "
        "as a file the user attached to the chat, or as an https link to the file itself. "
        f"Results come back as download links (each file's `path`), valid for {hours} h: give "
        "them to the user. A job still running after "
        f"{settings.wait_s} s returns status 'running' with a job_id: tell the user it is in "
        "progress, then call check_job with that job_id for the result. "
        "segment takes about half a minute and returns an analysis_id; audio_features, "
        "tag_audio, get_lyrics and generate_samples take it to add to that analysis without "
        "uploading again (given a file, they run segment first). Tags, lyrics and sample packs "
        "wait a few minutes after a new analysis while its stems are made. Audial's workers "
        "scale to zero, so the first job after an idle period spends extra time starting one: "
        "that shows up as a 'Warming up the machine' line, worth relaying as the reason for "
        "the wait; service_status says in advance which tools are warm. If a tool says the "
        "account has no runs left, pass that on as it is. "
        f"{mashup}"
        f"{add_vocals}"
        f"{affiliates}"
        f"{rights}"
        "sound2vital and sound2serum model one isolated sound: a loop, melody or drum pattern "
        "gives a poor preset, so say so before running one and suggest trimming it to one "
        "note. After either tool, relay anything in `summary` about the match."
    )


def _remote_file_schema(description: str) -> dict[str, Any]:
    """A file argument as ChatGPT attaches it (`openai/fileParams`)."""
    return {
        "type": "object",
        "description": description,
        "properties": {
            "download_url": {"type": "string", "description": "https link to the file."},
            "file_id": {"type": "string", "description": "Id of the attached file."},
            "mime_type": {"type": "string", "description": "The file's type, if known."},
            "file_name": {"type": "string", "description": "The file's name, if known."},
        },
        "required": ["download_url", "file_id"],
    }


def _remote_description(description: str) -> str:
    """A file argument's description with the local-path wording replaced."""
    text = description.replace(AUDIO_FILE, "An audio file (.wav, .mp3, .aif, .flac, .m4a, ...).")
    text = text.replace("Local audio file", "Audio file")
    return f"{text} {REMOTE_FILE_NOTE}"


def _remote_tool(
    tool: Tool, settings: remote_mode.RemoteSettings, omit: frozenset[str] = frozenset()
) -> Tool:
    """A copy of one tool for the remote server: file arguments as file objects, plus `_meta`.

    `omit` names the tools the endpoint leaves out, which no description may offer.
    """
    params = copy.deepcopy(tool.parameters)
    properties = params.get("properties", {})
    if tool.name == "service_status" and omit:
        properties["tool"]["description"] = _status_tool_description(
            [name for name in STATUS_TOOLS if name not in omit]
        )
    files = sorted(name for name in properties if name in FILE_PARAMS)
    for name in files:
        properties[name] = _remote_file_schema(
            _remote_description(properties[name].get("description", ""))
        )
    meta = dict(tool.meta or {})
    if files:
        meta["openai/fileParams"] = files
    if settings.authorization_server:
        # Every tool needs the user's account (OpenAI reads the `_meta` mirror of this field).
        meta["securitySchemes"] = [{"type": "oauth2", "scopes": [remote_mode.OAUTH_SCOPE]}]
    description = REMOTE_DESCRIPTIONS.get(tool.name, tool.description)
    return tool.model_copy(
        update={"parameters": params, "meta": meta or None, "description": description}
    )


def create_http_app(
    settings: remote_mode.RemoteSettings,
    verifier: TokenVerifier | None = None,
) -> Starlette:
    """Switch this process to remote mode and return the ASGI app to serve.

    The remote server is a separate `MCPServer` holding copies of the tools, so the stdio
    server's own tool list is never changed. The tool functions are shared; they read
    `_remote` to fetch their inputs, publish their results and run their jobs in the
    background. The SDK's credential lookups are pointed at the request being served, and a
    key in this process's environment is ignored: each caller brings their own.
    """
    global _remote, _settings
    if _settings.api_key:
        log.warning("AUDIAL_API_KEY is ignored with --http: each request brings its own key")
    for name in ("AUDIAL_API_KEY", "AUDIAL_USER_ID"):
        os.environ.pop(name, None)
    if _settings.api_base_url:
        os.environ["AUDIAL_API_BASE_URL"] = _settings.api_base_url
    remote = remote_mode.Remote.create(settings)
    remote.restore_sdk = remote_mode.install_sdk_credentials()
    remote.saved_settings = _settings
    _settings = replace(_settings, api_key=None, user_id=None, results_dir=remote.results.root)
    _remote = remote
    # One verifier for both endpoints: a key is looked up once, and forgotten everywhere.
    verifier = verifier or remote_mode.AudialKeyVerifier()
    remote.verifier = verifier
    endpoints = [
        remote_mode.Endpoint(
            remote_mode.MCP_PATH,
            _remote_server(settings, omit=_chatgpt_omit(settings)),
        ),
        remote_mode.Endpoint(
            remote_mode.CLAUDE_MCP_PATH,
            _remote_server(settings, omit=CLAUDE_OMITTED_TOOLS, uploads=remote.uploads),
        ),
    ]
    return remote_mode.build_app(remote, endpoints, verifier)


class _RemoteServer(MCPServer):
    """The remote `MCPServer`: each tool call knows whether ChatGPT is the caller, and which
    tools the endpoint leaves out (a tool it leaves out is unknown to it, like any other).

    With `uploads` (the Claude endpoint), it also serves Claude's file uploads to the accounts
    the board's gate names: `upload_file` is listed to them, its calls are answered by the
    board, and `server/discover` advertises the extension (`UploadBoard.serve_on`). To anyone
    else, and to everyone while the gate is off, `upload_file` is unknown like any other tool.
    """

    def __init__(
        self,
        *args: Any,
        omit: frozenset[str] = frozenset(),
        uploads: uploads_mode.UploadBoard | None = None,
        upload_meta: dict[str, Any] | None = None,
        **kwargs: Any,
    ):
        if uploads is not None:
            # The tool list differs by account (the upload gate), so on 2026-07-28 it says so:
            # private to the token that asked for it, and stale at once.
            kwargs["cache_hints"] = {"tools/list": CacheHint(ttl_ms=0, scope="private")}
        super().__init__(*args, **kwargs)
        self.omit = omit
        self.uploads = uploads if uploads is not None and uploads.gate.on else None
        if self.uploads is not None:
            self._upload_tool = self.uploads.tool(meta=upload_meta)
            self.uploads.serve_on(self._lowlevel_server)

    async def list_tools(self) -> list[Any]:
        tools = await super().list_tools()
        if self.uploads is not None and self.uploads.visible_to(uploads_mode.caller_id()):
            tools.append(self._upload_tool)
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        token = _omitted_tools.set(self.omit)
        try:
            with remote_mode.serving_call(context):
                return await super().call_tool(name, arguments, context)
        finally:
            _omitted_tools.reset(token)


def _remote_server(
    settings: remote_mode.RemoteSettings,
    *,
    omit: frozenset[str] = frozenset(),
    uploads: uploads_mode.UploadBoard | None = None,
) -> MCPServer:
    """A remote endpoint's own `MCPServer`: copies of the shared tools, plus `check_job`.

    `omit` names tools it neither lists nor runs (`CLAUDE_OMITTED_TOOLS` for /claude/mcp).
    `uploads` (the Claude endpoint only) adds `upload_file` for the accounts its gate names.
    Building it changes nothing in this process; `create_http_app` is what switches to remote
    mode.
    """
    tools = [
        _remote_tool(tool, settings, omit)
        for tool in mcp._tool_manager.list_tools()  # noqa: SLF001 (the Tool objects, not wire copies)
        if tool.name not in LOCAL_ONLY_TOOLS and tool.name not in omit
    ]
    security = (
        {"securitySchemes": [{"type": "oauth2", "scopes": [remote_mode.OAUTH_SCOPE]}]}
        if settings.authorization_server
        else None
    )
    server = _RemoteServer(
        "audial",
        instructions=_remote_instructions(settings, omit),
        version=__version__,
        tools=tools,
        omit=omit,
        uploads=uploads,
        upload_meta=security,
    )
    server.add_tool(
        check_job,
        title="Check on a running job",
        description=(
            "Get the result of a job that was still running when its tool returned. Waits up "
            f"to {settings.wait_s} s for it to finish; if it is still running, the result says "
            "so again with the same job_id: tell the user it is in progress and check again. "
            "Starts nothing and costs nothing."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True, destructive_hint=False, open_world_hint=False, idempotent_hint=True
        ),
        meta=security,
    )
    return server


def disable_remote() -> None:
    """Undo `create_http_app` (for tests): the stdio server's state comes back."""
    global _remote, _settings
    if _remote is None:
        return
    if _remote.restore_sdk is not None:
        _remote.restore_sdk()
    if _remote.saved_settings is not None:
        _settings = _remote.saved_settings
    _remote = None


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="audial-mcp",
        description=(
            "Audial's audio tools as an MCP server. Without options it speaks MCP over stdio "
            "to the client that started it."
        ),
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help=(
            "serve streamable HTTP at /mcp (and /claude/mcp, without music and voice "
            "generation) for remote clients instead; each request authenticates with its own "
            "Audial API key (Authorization: Bearer aud_...)"
        ),
    )
    parser.add_argument("--host", help="address to listen on (default 127.0.0.1)")
    parser.add_argument("--port", type=int, help="port to listen on (default $PORT or 8000)")
    parser.add_argument(
        "--public-url",
        help="the URL clients reach this server at, for download links (default http://host:port)",
    )
    parser.add_argument(
        "--authorization-server",
        help="OAuth authorization server that issues Audial keys, published as RFC 9728 metadata",
    )
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        # Arguments used to be ignored entirely; a client config that passes some keeps working.
        log.warning("ignoring unknown arguments: %s", " ".join(unknown))
    return args


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s"
    )
    args = _parse_args(argv)
    global _settings, _startup_error
    try:
        _settings = load_settings()
        _startup_error = None
    except ConfigError as exc:
        _settings = fallback_settings()
        _startup_error = exc
    if args.http:
        _serve_http(args)
        return
    log.info(
        "audial-mcp %s; results dir %s; credentials %s",
        __version__,
        _settings.results_dir,
        "API key from env" if _settings.api_key else "browser sign-in",
    )
    if _startup_error is not None:
        # Serve anyway: the client sees a working server whose tools all explain this.
        log.error("configuration error; every tool call will return it: %s", _startup_error)
    mcp.run()  # stdio


def _serve_http(args: argparse.Namespace) -> None:
    import uvicorn

    try:
        settings = remote_mode.remote_settings(
            host=args.host,
            port=args.port,
            public_url=args.public_url,
            authorization_server=args.authorization_server,
            env=BOOT_ENV,
        )
    except ValueError as exc:
        log.error("%s", exc)
        raise SystemExit(2) from None
    if _startup_error is not None:
        log.error("configuration error; every tool call will return it: %s", _startup_error)
    app = create_http_app(settings)
    log.info("audial-mcp %s over streamable HTTP: %s", __version__, remote_mode.describe(settings))
    # No access log: it would write each download link (whose folder name is its secret), each
    # upload link (whose token is its only authorization) and each caller's address to the
    # host's logs. The server logs what it does itself, and uvicorn's loggers are filtered so an
    # upload token never shows even if the access log is turned on.
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level="info",
        access_log=False,
        log_config=uploads_mode.uvicorn_log_config(),
    )


if __name__ == "__main__":
    main()
