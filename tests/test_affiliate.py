"""The affiliate program tools: terms, status, join, payout setup link, leave.

The SDK functions are faked: nothing here reaches the network.
"""

from __future__ import annotations

import pytest
from audial.api import auth as sdk_auth
from audial.api.exceptions import AudialAPIError
from mcp import Client
from test_remote import (
    CLAUDE,
    EVERY_REMOTE_TOOL,
    KEY_A,
    connect,
    error_text,
    serving,
    settings_for,
)

import audial_mcp.server as server_mod
from audial_mcp.config import Settings

AFFILIATE_TOOLS = {
    "affiliate_terms",
    "affiliate_status",
    "affiliate_join",
    "affiliate_payout_link",
    "affiliate_leave",
}
PAYOUT_NOTE = (
    "The link opens Stripe, to finish payout setup or to manage payouts. "
    "The person must open it themselves."
)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    s = Settings(
        user_id="u1",
        api_key="k1",
        results_dir=tmp_path / "Audial",
        api_base_url=None,
        job_timeout_s=5,
    )
    monkeypatch.setattr(server_mod, "_settings", s)
    return s


@pytest.fixture
def stdio_settings(tmp_path, monkeypatch):
    s = Settings(
        user_id=None,
        api_key=None,
        results_dir=tmp_path / "local-results",
        api_base_url=None,
        job_timeout_s=30,
    )
    monkeypatch.setattr(server_mod, "_settings", s)
    return s


@pytest.fixture
async def client(settings):
    async with Client(server_mod.mcp, raise_exceptions=True) as c:
        yield c


def fake_affiliate(monkeypatch, name, result=None, *, raises=None):
    calls = []

    def fn(*args, **kwargs):
        calls.append((args, kwargs))
        if raises is not None:
            raise raises
        return result

    monkeypatch.setattr(server_mod.audial, name, fn)
    return calls


@pytest.mark.anyio
async def test_join_passes_consent_through(client, monkeypatch):
    calls = fake_affiliate(monkeypatch, "affiliate_join", {"joined": True, "code": "ZACH10"})
    result = await client.call_tool(
        "affiliate_join",
        {"code": "zach10", "accept_terms": True, "terms_version": "2026-12-26"},
    )
    assert not result.is_error
    assert result.structured_content["code"] == "ZACH10"
    assert calls == [((), {"code": "zach10", "accept_terms": True, "terms_version": "2026-12-26"})]


@pytest.mark.anyio
async def test_join_without_consent_is_refused(client, monkeypatch):
    calls = fake_affiliate(monkeypatch, "affiliate_join", {"joined": True})
    for arguments in (
        {"terms_version": "2026-12-26"},
        {"terms_version": "2026-12-26", "code": "ZACH10"},
        {"terms_version": "2026-12-26", "accept_terms": False},
    ):
        result = await client.call_tool("affiliate_join", arguments)
        assert result.is_error
        assert "affiliate_terms" in error_text(result)
    assert calls == []


@pytest.mark.anyio
async def test_join_describes_consent_and_never_implies_it(client):
    tool = next(t for t in (await client.list_tools()).tools if t.name == "affiliate_join")
    assert tool.description.splitlines()[0] == (
        "Sign the person up for Audial's affiliate program. Show them the terms from "
        "affiliate_terms and get their yes first; pass accept_terms=true only after they agree."
    )
    assert tool.input_schema["properties"]["accept_terms"]["default"] is False
    assert tool.input_schema["required"] == ["terms_version"]
    assert (
        "affiliate_terms returned"
        in tool.input_schema["properties"]["terms_version"]["description"]
    )


@pytest.mark.anyio
async def test_join_without_terms_version_is_refused(client, monkeypatch):
    calls = fake_affiliate(monkeypatch, "affiliate_join", {"joined": True})
    result = await client.call_tool("affiliate_join", {"accept_terms": True})
    assert result.is_error
    assert calls == []


@pytest.mark.anyio
async def test_payout_link_country_says_required_the_first_time(client):
    tool = next(t for t in (await client.list_tools()).tools if t.name == "affiliate_payout_link")
    description = tool.input_schema["properties"]["country"]["description"]
    assert "Required the first time" in description and "US" in description


@pytest.mark.anyio
async def test_payout_link_tells_the_agent_the_person_opens_it(client, monkeypatch):
    calls = fake_affiliate(
        monkeypatch, "affiliate_payout_link", {"url": "https://connect.stripe.test/x"}
    )
    result = await client.call_tool("affiliate_payout_link", {"country": "US"})
    assert result.structured_content == {
        "url": "https://connect.stripe.test/x",
        "note": PAYOUT_NOTE,
    }
    assert calls == [((), {"country": "US"})]


@pytest.mark.anyio
async def test_terms_and_status_return_what_the_sdk_returns(client, monkeypatch):
    terms = fake_affiliate(monkeypatch, "affiliate_terms", {"version": "2026-12-26"})
    status = fake_affiliate(monkeypatch, "affiliate_status", {"joined": False})
    assert (await client.call_tool("affiliate_terms", {})).structured_content == {
        "version": "2026-12-26"
    }
    assert (await client.call_tool("affiliate_status", {})).structured_content == {"joined": False}
    assert len(terms) == len(status) == 1


@pytest.mark.anyio
async def test_leave_needs_confirmation(client, monkeypatch):
    calls = fake_affiliate(monkeypatch, "affiliate_leave", {"joined": False})
    refused = await client.call_tool("affiliate_leave", {})
    assert refused.is_error and "confirm" in error_text(refused)
    assert calls == []
    done = await client.call_tool("affiliate_leave", {"confirm": True})
    assert not done.is_error and calls == [((), {"confirm": True})]


@pytest.mark.anyio
async def test_an_api_error_reaches_the_agent_with_its_code(client, monkeypatch):
    fake_affiliate(
        monkeypatch,
        "affiliate_join",
        raises=AudialAPIError("That code is taken.", status_code=409, code="CODE_TAKEN"),
    )
    result = await client.call_tool(
        "affiliate_join",
        {"code": "ZACH10", "accept_terms": True, "terms_version": "2026-12-26"},
    )
    assert result.is_error
    assert "That code is taken." in error_text(result) and "CODE_TAKEN" in error_text(result)


@pytest.mark.anyio
async def test_claude_endpoint_lists_affiliate_tools(tmp_path, stdio_settings):
    async with serving(settings_for(tmp_path)) as app:
        async with connect(app, KEY_A, path=CLAUDE) as (client, _):
            listed = {t.name for t in (await client.list_tools()).tools}
    assert AFFILIATE_TOOLS <= listed


@pytest.mark.anyio
async def test_chatgpt_endpoint_holds_affiliate_tools_until_switched_on(tmp_path, stdio_settings):
    async with serving(settings_for(tmp_path)) as app:
        async with connect(app, KEY_A) as (client, _):
            held = {t.name for t in (await client.list_tools()).tools}
            instructions = client.instructions
            refused = await client.call_tool("affiliate_status", {})
    assert not (AFFILIATE_TOOLS & held)
    assert "affiliate" not in instructions.lower()
    assert refused.is_error and "affiliate_status" in error_text(refused)

    on = settings_for(tmp_path / "on", AUDIAL_MCP_CHATGPT_AFFILIATES="on")
    assert on.chatgpt_affiliates is True and on.chatgpt_add_vocals is False
    async with serving(on) as app, connect(app, KEY_A) as (client, _):
        listed = {t.name for t in (await client.list_tools()).tools}
    assert AFFILIATE_TOOLS <= listed
    assert listed == EVERY_REMOTE_TOOL - {"mashup", "vox2vox", "add_vocals"}


def test_the_chatgpt_affiliates_switch_takes_on_or_off_only(tmp_path):
    assert settings_for(tmp_path).chatgpt_affiliates is False
    with pytest.raises(ValueError):
        settings_for(tmp_path, AUDIAL_MCP_CHATGPT_AFFILIATES="maybe")


@pytest.mark.anyio
async def test_remote_calls_identify_the_connector(tmp_path, stdio_settings, monkeypatch):
    seen = []

    def status(**_kwargs):
        seen.append(sdk_auth.get_auth_headers()["x-audial-client"])
        return {"joined": False}

    monkeypatch.setattr(server_mod.audial, "affiliate_status", status)
    async with serving(settings_for(tmp_path)) as app:
        async with connect(app, KEY_A, path=CLAUDE) as (client, _):
            assert not (await client.call_tool("affiliate_status", {})).is_error
        assert seen and seen[0].startswith("audial-mcp-claude/")
        # Outside a served call the SDK's own identifier is left alone.
        assert not sdk_auth.get_client_identifier().startswith("audial-mcp-chatgpt/")


@pytest.mark.anyio
async def test_chatgpt_calls_identify_the_chatgpt_connector(tmp_path, stdio_settings, monkeypatch):
    seen = []

    def status(**_kwargs):
        seen.append(sdk_auth.get_auth_headers()["x-audial-client"])
        return {"joined": False}

    monkeypatch.setattr(server_mod.audial, "affiliate_status", status)
    on = settings_for(tmp_path, AUDIAL_MCP_CHATGPT_AFFILIATES="on")
    async with (
        serving(on) as app,
        connect(app, KEY_A, extra_headers={"user-agent": "openai-mcp"}) as (
            client,
            _,
        ),
    ):
        assert not (await client.call_tool("affiliate_status", {})).is_error
    assert seen and seen[0].startswith("audial-mcp-chatgpt/")
