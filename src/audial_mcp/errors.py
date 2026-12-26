"""Turn every failure into a ToolError the model can read and act on."""

from __future__ import annotations

import logging
import re
from typing import Any

from audial.api.exceptions import (
    AudialAuthError,
    AudialError,
    AudialLimitReached,
    AudialValidationError,
    SubscriptionRequiredError,
)
from mcp.server.mcpserver.exceptions import ToolError

from audial_mcp import plain
from audial_mcp.config import ConfigError
from audial_mcp.jobs import JobTimeout
from audial_mcp.validation import ValidationError

log = logging.getLogger("audial_mcp")


class SignInRequired(Exception):
    """The user has to approve a sign-in in their browser before the tool can run."""

    def __init__(self, url: str, user_code: str):
        super().__init__(
            f"Audial needs you to sign in first. Open {url} in your browser and approve it "
            f"(the page should show the code {user_code}), then ask again."
        )
        self.url = url
        self.user_code = user_code


# What the API's add-on refusals mean, in the words the website uses for them.
ADDON_REFUSALS = {
    "STEMS_NOT_READY": "This track is still being prepared. Try again in a minute.",
    "ADDON_UNAVAILABLE": "This result can't be added to this analysis.",
}
STEMS_FAILED = "We couldn't prepare this track."


def _body(exc: BaseException) -> dict:
    """The JSON body of the API answer an SDK error came from, or {}."""
    response = getattr(exc, "response", None)
    if response is None:
        return {}
    try:
        parsed = response.json()
    except Exception:  # noqa: BLE001 — no JSON body is simply no body
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _refusal(exc: BaseException) -> tuple[str | None, str | None]:
    """The add-on refusal code (and the stems' state) an API error carries, if it is one."""
    body = _body(exc)
    code = getattr(exc, "code", None)
    if not isinstance(code, str):
        code = body.get("code")
    if not isinstance(code, str):
        code = str(exc).strip()
    if code not in ADDON_REFUSALS:
        return None, None
    state = body.get("state")
    return code, state if isinstance(state, str) else None


def _addon_error(exc: AudialError) -> str:
    """The error's own text, or the website's words for a refusal that came with only a code.

    The SDK words its refusals itself ("This track is still being prepared. Try again in a
    minute. (STEMS_NOT_READY)"); those pass through unchanged.
    """
    text = str(exc).strip()
    code, state = _refusal(exc)
    if code is None or (text and text != code):
        return text
    if code == "STEMS_NOT_READY" and state in ("failed", "cancelled"):
        return STEMS_FAILED
    return ADDON_REFUSALS[code]


# A failure caused by the file itself: Audial could not read it as audio. The workers say so in
# few words ("Analysis failed: The audio file could not be read.", 2026-12-14: a web page saved
# as .mp3), which left the model nothing to tell the user but "try again". Newer API releases
# say what to send; for the rest, the connector adds it.
UNREADABLE_FILE = re.compile(
    r"audio file could not be read|could not read a tempo or key|could not read this file as "
    r"audio|invalid data found when processing input|not audio\b",
    re.IGNORECASE,
)
FILE_GUIDANCE = (
    "The problem is the file itself, so running it again gives the same result. Check that it "
    "plays as audio on the user's computer: a video, a web page or document saved under an audio "
    "name, or a damaged download will not work. Export or convert it to MP3, WAV or FLAC and send "
    "that."
)


def _file_guidance(message: str) -> str:
    """The message, with what to do about the file when the file is why it failed."""
    if not UNREADABLE_FILE.search(message) or re.search(r"\bSend (an|the) ", message):
        return message
    return f"{message.rstrip()} {FILE_GUIDANCE}"


def _reuse(tool: str, analysis_id: str) -> str:
    return (
        f" The track was analysed (analysis_id {analysis_id}): call {tool} again with "
        f"analysis_id {analysis_id} to continue without a new analysis or another run."
    )


# Remote mode words a refusal without urging a purchase: apps in ChatGPT must not "promote
# upgrades" or initiate subscriptions, though they may say what an account's plan covers.
REMOTE_SUBSCRIPTION_REQUIRED = (
    "The Audial account connected here does not cover this run: it needs an active Audial "
    "subscription, or the account's free runs are used up."
)
REMOTE_AUTH_REJECTED = (
    "Audial did not accept this connection's sign-in: it may have expired or been disconnected. "
    "Try again, and the app signs in again by itself; if it still fails, reconnect Audial (or "
    "check the API key)."
)


def _free_preview_limit(exc: BaseException) -> bool:
    """The API refused a free run that asked for more than its preview (HTTP 402
    FREE_PREVIEW_LIMIT): a Text to Vocal melody over 30 s, or a remix section starting past
    30 s. Nothing ran and no free run was used, and the API's words say what to change.

    The SDK raises SubscriptionRequiredError for it, with the API's text and `code`
    SUBSCRIPTION_REQUIRED; the API's own code is in the answer's body.
    """
    if getattr(exc, "code", None) == "FREE_PREVIEW_LIMIT":
        return True
    return isinstance(exc, AudialError) and _body(exc).get("code") == "FREE_PREVIEW_LIMIT"


def _without_link(text: str, url: Any) -> str:
    """The API's words without the link they end on (remote mode names no page to buy on)."""
    if not isinstance(url, str) or not url:
        return text
    text = re.sub(r"[\s:]*" + re.escape(url) + r"\.?", "", text).strip()
    return text if not text or text[-1] in ".!?" else f"{text}."


def _shortfall(exc: AudialLimitReached) -> tuple[int, int] | None:
    """(needed, available) when the call costs more credits than the account has left.

    The API's API_LIMIT_REACHED says so with `needed` and `available` when some credits are
    left (a song uses 2, a batch 2 for each song, a mashup 4). The SDK's message counts only
    used of limit, which reads as if every credit were gone.
    """
    body = _body(exc)
    needed, available = body.get("needed"), body.get("available")
    numbers = all(isinstance(v, int) and not isinstance(v, bool) for v in (needed, available))
    return (needed, available) if numbers and needed > available else None


def _short_of_credits(exc: AudialLimitReached, needed: int, available: int, *, link: bool) -> str:
    """The refusal of a call that needs more credits than are left: nothing ran or was taken."""
    text = (
        f"This needs {needed} credits and the Audial account has {available} left, so Audial "
        "did not run it."
    )
    if exc.resets_at is not None:
        text += f" Credits refill on {exc.resets_at.strftime('%Y-%m-%d')}."
    text += " Retrying the same call will not help."
    if link and exc.upgrade_url:
        text += f" More credits: {exc.upgrade_url}"
    return text


def _out_of_runs(exc: BaseException) -> bool:
    """The API refused the run because the account's free runs are used up (HTTP 402).

    The SDK raises SubscriptionRequiredError for a refused call, but a pipeline refused at one
    of its steps comes back as a plain AudialError carrying the code and the API's words. A
    free run refused for asking more than its preview is not this: its words are relayed.
    """
    if _free_preview_limit(exc):
        return False
    if isinstance(exc, SubscriptionRequiredError):
        return True
    if not isinstance(exc, AudialError) or isinstance(exc, AudialLimitReached):
        return False
    return getattr(exc, "code", None) == "SUBSCRIPTION_REQUIRED" or (
        "(SUBSCRIPTION_REQUIRED)" in str(exc)
    )


def to_tool_error(
    exc: BaseException,
    *,
    tool: str,
    execution_id: str | None = None,
    api_key_from_env: bool = False,
    analysis_id: str | None = None,
    remote: bool = False,
    chatgpt: bool = False,
) -> ToolError:
    """`analysis_id` is set when the tool analysed a file before the step that failed.

    `remote`: the server is serving remote callers (`--http`), whose credentials come with
    each request and who have no local configuration or browser sign-in to fix.

    `chatgpt`: the caller is ChatGPT, which must not be shown plans, upgrades or checkout links;
    refusals say plainly that the account has no runs left (see `audial_mcp.plain`).
    """
    remote = remote or chatgpt
    if remote and _out_of_runs(exc):
        return ToolError(plain.NO_RUNS_LEFT if chatgpt else REMOTE_SUBSCRIPTION_REQUIRED)
    if _free_preview_limit(exc):
        text = str(exc).strip()
        if remote:
            text = _without_link(text, _body(exc).get("upgradeUrl"))
        return ToolError(plain.plain_text(text) if chatgpt else text)
    if isinstance(exc, AudialLimitReached) and (short := _shortfall(exc)) is not None:
        return ToolError(_short_of_credits(exc, *short, link=not remote))
    if chatgpt and isinstance(exc, AudialLimitReached):
        return ToolError(plain.no_runs_this_month(exc))
    error = _to_tool_error(
        exc,
        tool=tool,
        execution_id=execution_id,
        api_key_from_env=api_key_from_env,
        analysis_id=analysis_id,
        remote=remote,
    )
    return ToolError(plain.plain_text(str(error))) if chatgpt else error


def _to_tool_error(
    exc: BaseException,
    *,
    tool: str,
    execution_id: str | None,
    api_key_from_env: bool,
    analysis_id: str | None,
    remote: bool,
) -> ToolError:
    if remote and isinstance(exc, AudialAuthError):
        return ToolError(REMOTE_AUTH_REJECTED)
    if isinstance(exc, AudialLimitReached):
        # The month's API calls are used up: final until the reset, so say so and don't
        # suggest trying again. Remote mode leaves out the upgrade link (see above).
        if remote:
            exc = AudialLimitReached(
                limit=exc.limit, used=exc.used, resets_at=exc.resets_at, upgrade_url=None
            )
        return ToolError(f"{exc} Retrying now will not help.")
    if isinstance(exc, AudialValidationError):
        # Input Audial will not accept, with the place it went wrong: per-note
        # lyrics carry the 1-based note the message is about, and the model
        # needs that number to fix the string it wrote (or to tell the user
        # which note to edit). Checked before SubscriptionRequiredError and
        # AudialError below, both of which would swallow the position.
        position = getattr(exc, "position", None)
        where = f" (position {position})" if isinstance(position, int) else ""
        return ToolError(f"{exc}{where}")
    if isinstance(exc, (ConfigError, ValidationError, SubscriptionRequiredError)):
        return ToolError(str(exc))
    if isinstance(exc, SignInRequired):
        return ToolError(str(exc))
    if isinstance(exc, AudialAuthError):
        if api_key_from_env:
            return ToolError(
                "Audial rejected the credentials. Check AUDIAL_API_KEY (and AUDIAL_USER_ID, if "
                "set) in the server's env and restart the client, or remove them to sign in "
                "through the browser instead."
            )
        return ToolError(
            f"Audial did not accept the sign-in on this computer ({exc}). It may have been "
            "disconnected at audialmusic.ai. Call the sign_in tool to sign in again."
        )
    if isinstance(exc, JobTimeout):
        if analysis_id:
            return ToolError(
                f"{exc.label} did not finish within {exc.elapsed_s:.0f} s. It keeps running on "
                f"Audial's side.{_reuse(tool, analysis_id)}"
            )
        ref = f" (execution {execution_id})" if execution_id else ""
        return ToolError(
            f"{exc.label} did not finish within {exc.elapsed_s:.0f} s{ref}. The job may still "
            "complete on Audial's side; try again, or use a shorter file."
        )
    if isinstance(exc, AudialError):
        message = _file_guidance(_addon_error(exc))
        return ToolError(message + (_reuse(tool, analysis_id) if analysis_id else ""))
    log.exception("%s failed", tool)
    return ToolError(f"{tool} failed unexpectedly. Details were logged to the server's stderr.")
