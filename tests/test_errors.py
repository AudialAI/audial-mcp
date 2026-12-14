from audial.api.exceptions import (
    AudialAPIError,
    AudialAuthError,
    AudialValidationError,
    SubscriptionRequiredError,
)
from mcp.server.mcpserver.exceptions import ToolError

from audial_mcp.config import ConfigError
from audial_mcp.errors import FILE_GUIDANCE, SignInRequired, to_tool_error
from audial_mcp.jobs import JobTimeout
from audial_mcp.validation import ValidationError


def test_subscription_error_keeps_api_text():
    err = to_tool_error(
        SubscriptionRequiredError("This feature needs an active Audial subscription."),
        tool="sound2vital",
    )
    assert isinstance(err, ToolError) and "subscription" in str(err)


def test_subscription_error_keeps_api_text_for_sound2serum():
    err = to_tool_error(
        SubscriptionRequiredError("This feature needs an active Audial subscription."),
        tool="sound2serum",
    )
    assert isinstance(err, ToolError) and "subscription" in str(err)


def test_auth_error_with_a_configured_key_points_at_the_variables():
    err = to_tool_error(AudialAuthError("401"), tool="analyze", api_key_from_env=True)
    assert "AUDIAL_USER_ID" in str(err) and "AUDIAL_API_KEY" in str(err)


def test_auth_error_with_a_browser_sign_in_says_to_sign_in_again():
    err = to_tool_error(AudialAuthError("401"), tool="analyze")
    assert "sign_in" in str(err) and "AUDIAL_API_KEY" not in str(err)


def test_sign_in_required_carries_the_link_and_code():
    err = to_tool_error(SignInRequired("https://x/activate?code=BCDF-GHJK", "BCDF-GHJK"), tool="x")
    assert "https://x/activate?code=BCDF-GHJK" in str(err) and "BCDF-GHJK" in str(err)


def test_config_and_validation_pass_through():
    assert "hint" in str(to_tool_error(ConfigError("hint"), tool="x"))
    assert "bad path" in str(to_tool_error(ValidationError("bad path"), tool="x"))


def test_timeout_mentions_execution_id():
    err = to_tool_error(JobTimeout("master", 900), tool="master", execution_id="-P2h")
    assert "900" in str(err) and "-P2h" in str(err) and "still" in str(err)


def test_generic_api_error_verbatim_and_unknown_is_generic():
    assert "quota" in str(to_tool_error(AudialAPIError("quota exceeded"), tool="x"))
    msg = str(to_tool_error(RuntimeError("secret internals sk-123"), tool="x"))
    assert "sk-123" not in msg and "x failed unexpectedly" in msg


def test_a_validation_error_keeps_its_position():
    """Per-note lyrics name the note that is wrong; the model needs that number."""
    err = to_tool_error(
        AudialValidationError("note 1 has no syllable; the first note needs one", position=1),
        tool="text2vox",
    )
    assert str(err) == "note 1 has no syllable; the first note needs one (position 1)"


def test_a_validation_error_without_a_position_reads_as_itself():
    err = to_tool_error(AudialValidationError("the lyrics are empty"), tool="text2vox")
    assert str(err) == "the lyrics are empty"


def test_the_apis_lyrics_invalid_message_survives():
    """The count rule is the API's (it needs the MIDI); the SDK re-raises it the same way."""
    err = to_tool_error(
        AudialValidationError(
            "9 tokens for 10 notes; the first unmatched note starts at 2.4 s", position=10
        ),
        tool="text2vox",
    )
    assert "9 tokens for 10 notes" in str(err) and "position 10" in str(err)


def test_limit_reached_says_when_it_resets_and_not_to_retry():
    from audial.api.exceptions import AudialLimitReached

    exc = AudialLimitReached.from_body(
        {
            "limit": 100,
            "used": 100,
            "resetsAt": 1798000000000,
            "upgradeUrl": "https://audialmusic.ai/product/pricing",
        }
    )
    text = str(to_tool_error(exc, tool="stem_split"))
    assert "Monthly API limit reached (100/100)" in text
    assert "https://audialmusic.ai/product/pricing" in text
    assert "will not help" in text


def test_limit_reached_in_remote_mode_has_no_upgrade_link():
    from audial.api.exceptions import AudialLimitReached

    exc = AudialLimitReached.from_body(
        {"limit": 100, "used": 100, "upgradeUrl": "https://audialmusic.ai/product/pricing"}
    )
    text = str(to_tool_error(exc, tool="stem_split", remote=True))
    assert "limit reached" in text and "audialmusic.ai" not in text


def test_a_failure_caused_by_the_file_says_what_to_change_not_to_retry():
    for raw in (
        "Analysis failed: The audio file could not be read.",
        "Pipeline analysis failed at step stems: BPM/key auto-analysis failed: Audial could not "
        "read a tempo or key from this file.",
    ):
        text = str(to_tool_error(AudialAPIError(raw), tool="segment"))
        assert text == f"{raw} {FILE_GUIDANCE}"
        assert "Export or convert it to MP3, WAV or FLAC" in text
    # The API's newer sentences already say what to send: nothing is added to them.
    said = (
        'API error: "take.mp3" is a web page (HTML), not audio. Send the audio file itself (MP3, '
        "WAV or FLAC work best), or a link that downloads it directly."
    )
    assert str(to_tool_error(AudialAPIError(said), tool="segment")) == said
    # Anything else is as it was.
    other = "We couldn't prepare this track. Try again, and tell us if it repeats."
    assert str(to_tool_error(AudialAPIError(other), tool="stem_split")) == other


def test_the_file_guidance_reaches_chatgpt_whole():
    raw = "Analysis failed: The audio file could not be read."
    text = str(to_tool_error(AudialAPIError(raw), tool="segment", remote=True, chatgpt=True))
    assert text == f"{raw} {FILE_GUIDANCE}"
