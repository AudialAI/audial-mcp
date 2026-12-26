"""What ChatGPT may be told when an account is out of runs: plainly that, and nothing else.

OpenAI's plugin rules: a plugin "must not display subscription plans, initiate new
subscriptions, or promote upgrades", and must not link to checkout. The server is the same for
every client, so it decides per request whether the caller is ChatGPT (`remote.is_chatgpt`)
and, if so, words refusals with `audial_mcp.plain`.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest
from audial.api.exceptions import AudialError, AudialLimitReached, SubscriptionRequiredError
from mcp.server.auth.provider import AccessToken

from audial_mcp import plain
from audial_mcp import remote as remote_mode
from audial_mcp.errors import REMOTE_SUBSCRIPTION_REQUIRED, to_tool_error

# Words and links no ChatGPT-bound refusal may carry.
SALES = re.compile(
    r"subscri|upgrad|pricing|price|checkout|top[- ]?up|trial|purchas|\bbuy\b|\bplans?\b|https?://",
    re.IGNORECASE,
)

RESETS = datetime(2026, 12, 1, tzinfo=timezone.utc)
PIPELINE_REFUSED = AudialError(
    "Pipeline sample-pack failed at step stems: This feature needs an active Audial "
    "subscription. Subscribe at audialmusic.ai and try again. (SUBSCRIPTION_REQUIRED)"
)


def limit(upgrade_url="https://audialmusic.ai/product/pricing"):
    return AudialLimitReached(limit=100, used=100, resets_at=RESETS, upgrade_url=upgrade_url)


# --- ChatGPT's wording ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [SubscriptionRequiredError(), SubscriptionRequiredError("Subscribe now!"), PIPELINE_REFUSED],
)
def test_out_of_runs_says_so_plainly_for_chatgpt(exc):
    text = str(to_tool_error(exc, tool="stem_split", remote=True, chatgpt=True))
    assert text == plain.NO_RUNS_LEFT
    assert "no runs left" in text and not SALES.search(text)


def test_the_monthly_limit_says_when_runs_come_back_without_a_link_for_chatgpt():
    text = str(to_tool_error(limit(), tool="master", remote=True, chatgpt=True))
    assert "100 of 100" in text and "2026-12-01" in text and "will not help" in text
    assert not SALES.search(text), text
    bare = str(to_tool_error(AudialLimitReached(), tool="master", remote=True, chatgpt=True))
    assert "this month's runs" in bare and not SALES.search(bare)


def test_any_other_chatgpt_error_loses_sales_sentences_and_purchase_links():
    exc = AudialError(
        "The file could not be decoded. Upgrade to Studio for longer files. "
        "More calls: https://audialmusic.ai/product/pricing"
    )
    text = str(to_tool_error(exc, tool="analyze", remote=True, chatgpt=True))
    assert text.startswith("The file could not be decoded.")
    assert not SALES.search(text), text


def test_plain_text_keeps_ordinary_errors_whole():
    message = "The audio file is over 100 MB. Trim it and try again."
    assert plain.plain_text(message) == message
    assert plain.plain_text("Subscribe at audialmusic.ai.") == plain.NO_RUNS_LEFT
    assert plain.plain_text("Buy more calls.") == plain.NOTHING_TO_SAY


def test_plain_result_scrubs_messages_and_drops_purchase_links_but_not_content():
    status = {
        "state": "failed",
        "error": {"message": PIPELINE_REFUSED.args[0], "code": "SUBSCRIPTION_REQUIRED"},
        "steps": [{"name": "stems", "error": "Subscribe at audialmusic.ai and try again."}],
        "upgradeUrl": "https://audialmusic.ai/product/pricing",
        # What a track says is the user's content, not Audial's words: never touched.
        "lines": [{"start": 1.0, "end": 2.0, "text": "I can't buy your love, subscribe to me"}],
        "description": "An upbeat pop track.",
    }
    clean = plain.plain_result(status)
    assert "upgradeUrl" not in clean
    assert clean["error"]["message"] == plain.NO_RUNS_LEFT
    assert clean["steps"][0]["error"] == plain.NO_RUNS_LEFT
    assert clean["lines"] == status["lines"] and clean["description"] == status["description"]
    assert clean["error"]["code"] == "SUBSCRIPTION_REQUIRED"  # a code is not wording


def test_chatgpt_usage_folds_extra_runs_in_and_names_no_plan():
    block = {
        "plan": "creator",
        "monthlyLimit": 100,
        "used": 100,
        "remaining": 0,
        "topupRemaining": 20,
        "resetsAt": 1798000000000,
    }
    shown = plain.plain_usage(block)
    assert shown == {"monthlyLimit": 100, "used": 100, "remaining": 20, "resetsAt": 1798000000000}
    assert plain.plain_usage({"used": 1}) == {"used": 1}


# --- everyone else keeps their wording -----------------------------------------------------------


def test_claude_and_other_remote_callers_keep_the_remote_wording():
    assert str(to_tool_error(SubscriptionRequiredError(), tool="x", remote=True)) == (
        REMOTE_SUBSCRIPTION_REQUIRED
    )
    # A pipeline refused at the gate now reads the same as any other refusal.
    assert str(to_tool_error(PIPELINE_REFUSED, tool="x", remote=True)) == (
        REMOTE_SUBSCRIPTION_REQUIRED
    )
    text = str(to_tool_error(limit(), tool="x", remote=True))
    assert text.startswith("Monthly API limit reached (100/100).") and "http" not in text


def test_local_users_keep_the_sdk_wording_with_its_links():
    assert "Subscribe at audialmusic.ai" in str(
        to_tool_error(SubscriptionRequiredError(), tool="x")
    )
    assert "https://audialmusic.ai/product/pricing" in str(to_tool_error(limit(), tool="x"))
    assert "Subscribe at audialmusic.ai" in str(to_tool_error(PIPELINE_REFUSED, tool="x"))


# --- a free run asking for more than its 30-second preview ----------------------------------------

UPGRADE = "https://www.audialmusic.ai/product/pricing"
MELODY_TOO_LONG = (
    "Free runs of Text to Vocal sing up to 30 seconds of melody, and this melody is 74 seconds "
    f"long. Trim it to 30 seconds, or subscribe to sing up to 2 minutes: {UPGRADE}"
)
REMIX_TOO_LATE = (
    "On the free runs, a remix changes only the first 30 seconds of a song, and this section "
    "starts at 45 seconds. Pick a section that starts in the first 30 seconds, or subscribe to "
    f"remix any part: {UPGRADE}"
)


class Answer:
    """The API's 402 answer, as the SDK keeps it on the error it raises."""

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


def preview_refusal(text: str) -> SubscriptionRequiredError:
    body = {"code": "FREE_PREVIEW_LIMIT", "limitSeconds": 30, "seconds": 74,
            "upgradeUrl": UPGRADE, "error": text}  # fmt: skip
    # What the SDK raises for any 402 that is not API_LIMIT_REACHED: the API's text, its answer.
    return SubscriptionRequiredError(text, response=Answer(body))


def test_a_free_preview_refusal_keeps_the_apis_words_locally():
    exc = preview_refusal(MELODY_TOO_LONG)
    assert str(to_tool_error(exc, tool="text2vox")) == MELODY_TOO_LONG


def test_a_free_preview_refusal_is_not_out_of_runs_remotely():
    text = str(to_tool_error(preview_refusal(MELODY_TOO_LONG), tool="text2vox", remote=True))
    assert text != REMOTE_SUBSCRIPTION_REQUIRED
    assert text == MELODY_TOO_LONG.replace(f": {UPGRADE}", ".")
    assert "http" not in text


@pytest.mark.parametrize(
    "api, shown",
    [
        (
            MELODY_TOO_LONG,
            "Free runs of Text to Vocal sing up to 30 seconds of melody, and this melody is 74 "
            "seconds long. Trim it to 30 seconds.",
        ),
        (
            REMIX_TOO_LATE,
            "On the free runs, a remix changes only the first 30 seconds of a song, and this "
            "section starts at 45 seconds. Pick a section that starts in the first 30 seconds.",
        ),
    ],
)
def test_chatgpt_hears_what_to_change_without_the_offer(api, shown):
    text = str(to_tool_error(preview_refusal(api), tool="text2vox", remote=True, chatgpt=True))
    assert text == shown and text != plain.NO_RUNS_LEFT
    assert not SALES.search(text), text


def test_a_sentence_that_only_sells_still_goes_whole():
    assert plain.plain_text("Subscribe to sing longer, or buy more credits.") == (
        plain.NOTHING_TO_SAY
    )
    assert plain.plain_text("Trim it, or wait. Upgrade for more.") == "Trim it, or wait."


# --- a call that needs more credits than are left -------------------------------------------------


def short_of_credits() -> AudialLimitReached:
    """What the SDK raises for a batch of 3 songs (6 credits) with 4 left."""
    body = {"code": "API_LIMIT_REACHED", "limit": 100, "used": 96, "needed": 6, "available": 4,
            "resetsAt": int(RESETS.timestamp() * 1000), "upgradeUrl": UPGRADE,
            "error": "This needs 6 credits and you have 4 left. They refill on 1 December. "
                     f"More credits: {UPGRADE}"}  # fmt: skip
    return AudialLimitReached.from_body(body, response=Answer(body))


def test_a_call_short_of_credits_says_how_many_it_needs_and_how_many_are_left():
    local = str(to_tool_error(short_of_credits(), tool="generate_music"))
    assert local == (
        "This needs 6 credits and the Audial account has 4 left, so Audial did not run it. "
        "Credits refill on 2026-12-01. Retrying the same call will not help. "
        f"More credits: {UPGRADE}"
    )
    remote = str(to_tool_error(short_of_credits(), tool="generate_music", remote=True))
    assert remote == local.removesuffix(f" More credits: {UPGRADE}")
    chatgpt = str(
        to_tool_error(short_of_credits(), tool="generate_music", remote=True, chatgpt=True)
    )
    assert chatgpt == remote and "used all" not in chatgpt
    assert not SALES.search(chatgpt), chatgpt


def test_a_month_with_no_credits_left_reads_as_before():
    body = {"code": "API_LIMIT_REACHED", "limit": 100, "used": 100, "upgradeUrl": UPGRADE}
    exc = AudialLimitReached.from_body(body, response=Answer(body))
    text = str(to_tool_error(exc, tool="stem_split", remote=True, chatgpt=True))
    assert "used all of this month's runs (100 of 100)" in text


# --- telling ChatGPT apart -----------------------------------------------------------------------


def token(client_id="audial-api-key", **claims):
    return AccessToken(token="t", client_id=client_id, scopes=[], subject="u", claims=claims)


@pytest.mark.parametrize(
    "meta, headers, access",
    [
        ({"openai/subject": "v1/abc"}, {}, None),
        ({"openai/locale": "en-US"}, None, None),
        ({"webplus/i18n": "en-US"}, None, None),  # what older ChatGPT clients send
        (None, {"user-agent": "openai-mcp/1.0.0"}, None),
        (None, {}, token("https://chatgpt.com/oauth/client.json")),
        (None, {}, token("dcr-123", client_name="ChatGPT")),
    ],
)
def test_chatgpt_is_recognised_by_any_of_its_signals(meta, headers, access):
    assert remote_mode.is_chatgpt(meta=meta, headers=headers, access=access)


@pytest.mark.parametrize(
    "meta, headers, access",
    [
        (None, None, None),
        ({"progressToken": 1}, {"user-agent": "Claude-User"}, token()),
        (
            {},
            {},
            token("https://claude.ai/oauth/claude-code-client-metadata", client_name="Claude"),
        ),
        ({"io.modelcontextprotocol/related-task": {}}, {"user-agent": "python-httpx/0.28"}, None),
    ],
)
def test_other_clients_are_not_taken_for_chatgpt(meta, headers, access):
    assert not remote_mode.is_chatgpt(meta=meta, headers=headers, access=access)
