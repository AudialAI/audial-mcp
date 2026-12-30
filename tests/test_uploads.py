"""Claude's file uploads on /claude/mcp (the `io.modelcontextprotocol/files` extension).

Claude's contract (claude.com/docs/connectors/building/files) in tests: the first call of
`upload_file` returns an upload target and a `requestState`; the bytes are PUT to the target on
this server; the second call checks everything and returns an Audial file id, which any tool's
file argument then takes. Every check of the doc's curl checklist is here, sent the way Claude
sends it (protocol 2026-07-28, the `_meta` envelope, the Mcp-Method and Mcp-Name headers),
against the ASGI app in process. Nothing reaches the network.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
import pytest
from mcp.server.auth.provider import AccessToken

import audial_mcp.server as server_mod
from audial_mcp import __version__, uploads
from audial_mcp import remote as remote_mode
from audial_mcp.config import Settings

# The real public origin: the PUT route must answer with App Platform's Host header.
PUBLIC = "https://mcp.audialmusic.ai"
CLAUDE = "/claude/mcp"
KEY_A = "aud_" + "a" * 16 + "_" + "A" * 32
KEY_B = "aud_" + "b" * 16 + "_" + "B" * 32
ACCOUNTS = {KEY_A: "user-a", KEY_B: "user-b"}
FILES = "io.modelcontextprotocol/files"
MODERN = "2026-07-28"
DECLARES_UPLOAD = {"extensions": {FILES: {"upload": {}, "download": {}}}}
FIXTURES = Path(__file__).parent / "fixtures"
# The tools /claude/mcp neither lists nor names (Claude's directory policy 4B).
CLAUDE_LEAVES_OUT = ("generate_music", "text2vox", "vox2vox", "add_vocals")

# A short but real WAV header and a few samples: what the magic-byte check reads.
WAV = (
    b"RIFF\x2c\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x44\xac\x00\x00"
    b"\x88\x58\x01\x00\x02\x00\x10\x00data\x08\x00\x00\x00" + b"\x01\x02" * 4
)
MIDI = b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x01\xe0MTrk\x00\x00\x00\x04\x00\xff\x2f\x00"


class FakeVerifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        if token not in ACCOUNTS:
            return None
        return AccessToken(
            token=token, client_id="audial-api-key", scopes=["audial"], subject=ACCOUNTS[token]
        )


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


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


def settings_for(tmp_path, gate: str | None = "all", **env):
    values = {"AUDIAL_MCP_WORK_DIR": str(tmp_path / "work"), "AUDIAL_MCP_WAIT_S": "5", **env}
    if gate is not None:
        values["AUDIAL_MCP_CLAUDE_UPLOADS"] = gate
    return remote_mode.remote_settings(
        host="0.0.0.0",
        port=8080,
        public_url=PUBLIC,
        authorization_server=env.pop("authorization_server", None),
        env=values,
    )


@asynccontextmanager
async def serving(settings, clock: Clock | None = None):
    app = server_mod.create_http_app(settings, FakeVerifier())
    if clock is not None:
        server_mod._remote.uploads.clock = clock
    try:
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC) as http:
                yield http
    finally:
        server_mod.disable_remote()


def board() -> uploads.UploadBoard:
    return server_mod._remote.uploads


def envelope(capabilities) -> dict:
    return {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": capabilities,
    }


async def rpc(http, method, params, *, key=KEY_A, path=CLAUDE, version=MODERN, rid=1, name=None):
    headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
        "mcp-protocol-version": version,
    }
    if key:
        headers["authorization"] = f"Bearer {key}"
    if version == MODERN:
        headers["mcp-method"] = method
        if name:
            headers["mcp-name"] = name
        params = {**params, "_meta": params.get("_meta") or envelope({})}
    body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
    return await http.post(path, json=body, headers=headers)


def message(answer) -> dict:
    """The JSON-RPC message in an answer: plain JSON, or the last event of a stream."""
    text = answer.text
    datas = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
    return json.loads(datas[-1] if datas else text)


def digest_of(data: bytes) -> dict:
    value = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return {"algorithm": "sha-256", "value": value}


def file_input(content: bytes, *, name="take 1.wav", mime="audio/wav", digest=False, **extra):
    """A FileInput as Claude sends it; `digest=True` adds the right digest, a dict a given one."""
    file = {"id": "file-1", "name": name, "mimeType": mime, "size": len(content)}
    if digest:
        file["digest"] = digest if isinstance(digest, dict) else digest_of(content)
    file.update(extra)
    return file


async def call(http, arguments, *, key=KEY_A, capabilities=DECLARES_UPLOAD, state=None, rid=1,
               version=MODERN, path=CLAUDE):  # fmt: skip
    params: dict = {"name": "upload_file", "arguments": arguments}
    if version == MODERN:
        params["_meta"] = envelope(capabilities)
    if state is not None:
        params["requestState"] = state
    return await rpc(
        http, "tools/call", params, key=key, rid=rid, name="upload_file", version=version, path=path
    )


async def first(http, data: bytes, **kwargs):
    """The first call of an upload: its one target, its requestState and the arguments."""
    arguments = {"file": file_input(data, **kwargs)}
    answer = await call(http, arguments)
    assert answer.status_code == 200, answer.text
    result = message(answer)["result"]
    assert result["resultType"] == "upload_required", result
    [target] = result["uploads"]
    return target, result["requestState"], arguments


async def put(http, target, data: bytes, headers=None):
    return await http.put(
        target["url"].removeprefix(PUBLIC),
        content=data,
        headers={**target["headers"], **(headers or {})},
    )


async def upload(http, data: bytes, *, key=KEY_A, **kwargs) -> str:
    """A whole upload; returns the Audial file id."""
    arguments = {"file": file_input(data, **kwargs)}
    answer = message(await call(http, arguments, key=key))["result"]
    [target] = answer["uploads"]
    assert (await put(http, target, data)).status_code == 200
    done = message(await call(http, arguments, key=key, state=answer["requestState"], rid=2))
    assert done["result"].get("isError") is not True, done
    return done["result"]["structuredContent"]["file_id"]


def refused_as_bad_state(answer) -> bool:
    body = message(answer)
    return answer.status_code == 400 and body.get("error", {}).get("code") == -32602


# --- the first call --------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_first_call_asks_for_the_file_with_one_target_and_a_request_state(
    tmp_path, stdio_settings
):
    async with serving(settings_for(tmp_path)) as http:
        answer = await call(http, {"file": file_input(WAV)})
        assert answer.status_code == 200 and len(answer.content) < 1_000_000
        result = message(answer)["result"]
        assert result["resultType"] == "upload_required"
        assert "isError" not in result and "content" not in result
        [target] = result["uploads"]
        assert target["fileId"] == "file-1"
        assert target["credentials"] == "omit"
        assert target["headers"] == {"Content-Type": "application/octet-stream"}
        assert set(target) <= {"fileId", "url", "headers", "credentials", "expiresAt"}
        assert target["url"].startswith(f"{PUBLIC}/claude/uploads/")
        token = target["url"].rsplit("/", 1)[1]
        # 256 random bits, URL-safe: nothing to percent-encode, no '#'.
        assert len(token) >= 43 and all(c.isalnum() or c in "-_" for c in token)
        state = result["requestState"]
        assert isinstance(state, str) and 32 <= len(state) < 32_000 and state.isascii()
        assert token not in state
        # The access token is nowhere in what goes back.
        assert KEY_A not in answer.text
        # A repeated first call gets a new target and a new requestState.
        again = message(await call(http, {"file": file_input(WAV)}, rid=2))["result"]
        assert again["uploads"][0]["url"] != target["url"] and again["requestState"] != state


@pytest.mark.anyio
async def test_a_put_then_the_second_call_returns_an_id_for_the_stored_bytes(
    tmp_path, stdio_settings
):
    async with serving(settings_for(tmp_path)) as http:
        target, state, arguments = await first(http, WAV, digest=True)
        sent = await put(http, target, WAV)
        assert sent.status_code == 200 and sent.content == b""
        assert "content-encoding" not in sent.headers and "location" not in sent.headers
        answer = await call(http, arguments, state=state, rid=2)
        assert answer.status_code == 200
        result = message(answer)["result"]
        assert result["resultType"] == "complete" and result.get("isError") is not True
        file_id = result["structuredContent"]["file_id"]
        assert file_id.startswith("upload:") and len(file_id) > 30
        text = result["content"][0]["text"]
        assert file_id in text and "any Audial tool" in text and "24 h" in text
        # Neither the upload link nor the requestState is in the result.
        assert target["url"] not in answer.text and state not in answer.text
        stored = board().resolve(file_id, "user-a")
        assert stored is not None and stored.path.read_bytes() == WAV
        assert stored.path.suffix == ".wav"
        # Nothing is left in staging once the file is finalized.
        assert list(board().staging.iterdir()) == []


# --- the checklist: refusals -----------------------------------------------------------------


def _change(state: str, at: int) -> str:
    flipped = "A" if state[at] != "A" else "B"
    return state[:at] + flipped + state[at + 1 :]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tamper",
    ["argument", "file name", "other user", "state middle", "state +10", "state -10", "tool name"],
)
async def test_a_changed_call_or_request_state_is_refused_with_32602(
    tmp_path, stdio_settings, tamper
):
    async with serving(settings_for(tmp_path)) as http:
        target, real_state, real_arguments = await first(http, WAV)
        assert (await put(http, target, WAV)).status_code == 200
        key, state, arguments = KEY_A, real_state, real_arguments
        if tamper == "argument":
            arguments = {"file": {**arguments["file"], "mimeType": "audio/x-wav"}}
        elif tamper == "file name":
            arguments = {"file": {**arguments["file"], "name": "take 2.wav"}}
        elif tamper == "other user":
            key = KEY_B
        elif tamper == "state middle":
            state = _change(state, len(state) // 2)
        elif tamper == "state +10":
            state = _change(state, 10)
        elif tamper == "state -10":
            state = _change(state, len(state) - 11)
        if tamper == "tool name":
            params = {"name": "analyze", "arguments": arguments, "requestState": state,
                      "_meta": envelope(DECLARES_UPLOAD)}  # fmt: skip
            answer = await rpc(http, "tools/call", params, rid=2, name="analyze")
        else:
            answer = await call(http, arguments, key=key, state=state, rid=2)
        assert refused_as_bad_state(answer), answer.text
        assert real_state not in answer.text and target["url"] not in answer.text
        # Nothing was stored, and the refusal used nothing up: the real second call works.
        assert board().stored_count() == 0
        good = message(await call(http, real_arguments, state=real_state, rid=3))["result"]
        assert good.get("isError") is not True and good["structuredContent"]["file_id"]


@pytest.mark.anyio
async def test_member_order_and_number_spelling_do_not_change_the_arguments(
    tmp_path, stdio_settings
):
    async with serving(settings_for(tmp_path)) as http:
        target, state, arguments = await first(http, WAV)
        assert (await put(http, target, WAV)).status_code == 200
        file = arguments["file"]
        # The same JSON value: members reordered, the size spelt as a float.
        reordered = {"file": {"size": float(file["size"]), "mimeType": file["mimeType"],
                              "name": file["name"], "id": file["id"]}}  # fmt: skip
        answer = await call(http, reordered, state=state, rid=2)
        assert message(answer)["result"].get("isError") is not True, answer.text


@pytest.mark.anyio
async def test_true_is_not_one(tmp_path, stdio_settings):
    """JSON `true` and `1` are different values, though Python's `True == 1`."""
    async with serving(settings_for(tmp_path)) as http:
        target, state, arguments = await first(http, WAV, note=1)
        assert (await put(http, target, WAV)).status_code == 200
        changed = {"file": {**arguments["file"], "note": True}}
        assert refused_as_bad_state(await call(http, changed, state=state, rid=2))


@pytest.mark.anyio
async def test_calls_without_a_valid_token_get_401(tmp_path, stdio_settings):
    async with serving(settings_for(tmp_path)) as http:
        for key in (None, "aud_" + "c" * 16 + "_" + "C" * 32, "made-up"):
            answer = await call(http, {"file": file_input(WAV)}, key=key)
            assert answer.status_code == 401, key
            discover = await rpc(http, "server/discover", {}, key=key)
            assert discover.status_code == 401


@pytest.mark.anyio
async def test_no_upload_or_bytes_of_another_size_is_an_error_result(tmp_path, stdio_settings):
    async with serving(settings_for(tmp_path)) as http:
        # No upload at all.
        target, state, arguments = await first(http, WAV)
        result = message(await call(http, arguments, state=state, rid=2))["result"]
        assert result["isError"] is True and result["content"][0]["type"] == "text"
        assert "did not arrive" in result["content"][0]["text"]
        # Bytes of another size: the PUT is refused, and so is the second call.
        target, state, arguments = await first(http, WAV)
        short = await put(http, target, WAV[:-4])
        assert short.status_code == 400
        result = message(await call(http, arguments, state=state, rid=3))["result"]
        assert result["isError"] is True
        assert board().stored_count() == 0


@pytest.mark.anyio
async def test_a_call_that_does_not_declare_upload_gets_32021(tmp_path, stdio_settings):
    wanted = {"requiredCapabilities": {"extensions": {FILES: {"upload": {}}}}}
    async with serving(settings_for(tmp_path)) as http:
        for capabilities in (
            {},
            {"extensions": {}},
            {"extensions": {FILES: {"download": {}}}},
            {"extensions": {FILES: {"upload": True}}},
            # A revision this server doesn't know declares nothing.
            {"extensions": {FILES: {"upload": {}, "revision": "2099-01-01"}}},
        ):
            answer = await call(http, {"file": file_input(WAV)}, capabilities=capabilities)
            assert answer.status_code == 400, (capabilities, answer.text)
            assert answer.headers["content-type"].startswith("application/json")
            error = message(answer)["error"]
            assert error["code"] == -32021 and error["data"] == wanted, capabilities
        # An older revision declares nothing either: the same error, on its own wire.
        answer = await call(http, {"file": file_input(WAV)}, version="2025-06-18")
        assert message(answer)["error"]["code"] == -32021
        # An empty file needs no upload, so it is refused as useless, not as undeclared.
        empty = await call(http, {"file": file_input(b"")}, capabilities={})
        result = message(empty)["result"]
        assert result["isError"] is True and "empty" in result["content"][0]["text"]
    assert board_files(tmp_path) == []


def board_files(tmp_path) -> list[Path]:
    root = tmp_path / "work" / "uploads"
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


@pytest.mark.anyio
async def test_a_repeat_of_a_second_call_that_succeeded_is_refused(tmp_path, stdio_settings):
    async with serving(settings_for(tmp_path)) as http:
        target, state, arguments = await first(http, WAV)
        assert (await put(http, target, WAV)).status_code == 200
        done = message(await call(http, arguments, state=state, rid=2))["result"]
        assert done.get("isError") is not True
        assert refused_as_bad_state(await call(http, arguments, state=state, rid=3))
        assert board().stored_count() == 1


@pytest.mark.anyio
async def test_two_copies_of_a_second_call_sent_at_once_run_once(tmp_path, stdio_settings):
    async with serving(settings_for(tmp_path)) as http:
        target, state, arguments = await first(http, WAV)
        assert (await put(http, target, WAV)).status_code == 200
        answers = await asyncio.gather(
            call(http, arguments, state=state, rid=2), call(http, arguments, state=state, rid=3)
        )
        ok = [a for a in answers if a.status_code == 200 and "result" in message(a)]
        refused = [a for a in answers if refused_as_bad_state(a)]
        assert len(ok) == 1 and len(refused) == 1
        assert board().stored_count() == 1


@pytest.mark.anyio
async def test_an_expired_used_or_made_up_upload_link_answers_404(tmp_path, stdio_settings):
    clock = Clock()
    async with serving(settings_for(tmp_path), clock) as http:
        target, _state, _arguments = await first(http, WAV)
        clock.now += uploads.TARGET_TTL_S + 1
        assert (await put(http, target, WAV)).status_code == 404
        # Used: one write per link.
        target, _state, _arguments = await first(http, WAV)
        assert (await put(http, target, WAV)).status_code == 200
        assert (await put(http, target, WAV)).status_code == 404
        # Made up, or not a token at all; never a redirect.
        for path in ("/claude/uploads/" + "x" * 43, "/claude/uploads/..%2Fresults",
                     "/claude/uploads/", "/claude/uploads/a b"):  # fmt: skip
            answer = await http.put(path, content=WAV)
            assert answer.status_code == 404, path
        # Only PUT is served there.
        assert (await http.get(target["url"].removeprefix(PUBLIC))).status_code == 405


@pytest.mark.anyio
async def test_a_content_length_that_is_not_the_declared_size_is_refused(tmp_path, stdio_settings):
    async with serving(settings_for(tmp_path)) as http:
        target, state, arguments = await first(http, WAV)
        longer = await put(http, target, WAV + b"\0\0")
        assert longer.status_code == 400
        # A body shorter than the Content-Length it announced.

        async def short_body():
            yield WAV[:10]

        headers = {**target["headers"], "content-length": str(len(WAV))}
        cut = await http.put(target["url"].removeprefix(PUBLIC), content=short_body(),
                             headers=headers)  # fmt: skip
        assert cut.status_code == 400
        # Nothing half-written stays behind, and the link still takes the right bytes.
        assert list(board().staging.iterdir()) == []
        assert (await put(http, target, WAV)).status_code == 200
        done = message(await call(http, arguments, state=state, rid=2))["result"]
        assert done.get("isError") is not True


@pytest.mark.anyio
async def test_bytes_that_are_not_audio_or_midi_are_an_error_result(tmp_path, stdio_settings):
    pdf = b"%PDF-1.7\n" + b"0" * 200
    async with serving(settings_for(tmp_path)) as http:
        # Claude sends application/octet-stream for a type it doesn't know: that's accepted
        # on the first call, and the bytes decide on the second.
        target, state, arguments = await first(
            http, pdf, name="notes", mime="application/octet-stream"
        )
        assert (await put(http, target, pdf)).status_code == 200
        result = message(await call(http, arguments, state=state, rid=2))["result"]
        assert result["isError"] is True
        text = result["content"][0]["text"]
        assert "not audio or MIDI" in text and text.count(".") <= 2
        assert board().stored_count() == 0


@pytest.mark.anyio
async def test_the_digest_is_checked_when_given(tmp_path, stdio_settings):
    async with serving(settings_for(tmp_path)) as http:
        # The right digest: stored (see test_a_put_then_the_second_call_...); a wrong one:
        wrong = digest_of(b"something else")
        target, state, arguments = await first(http, WAV, digest=wrong)
        assert (await put(http, target, WAV)).status_code == 200
        result = message(await call(http, arguments, state=state, rid=2))["result"]
        assert result["isError"] is True
        assert "does not match" in result["content"][0]["text"]
        assert board().stored_count() == 0


@pytest.mark.anyio
async def test_inline_data_an_empty_file_a_big_file_and_other_types_are_refused(
    tmp_path, stdio_settings
):
    async with serving(settings_for(tmp_path)) as http:
        cases = {
            "inline": file_input(WAV, data=base64.b64encode(WAV).decode()),
            "empty": file_input(b""),
            "big": {**file_input(WAV), "size": uploads.MAX_UPLOAD_BYTES + 1},
            "pdf": file_input(WAV, name="a.pdf", mime="application/pdf"),
            "video": file_input(WAV, name="a.mov", mime="video/quicktime"),
            "no id": {k: v for k, v in file_input(WAV).items() if k != "id"},
            "negative": {**file_input(WAV), "size": -1},
            "bool size": {**file_input(WAV), "size": True},
            "md5": {**file_input(WAV), "digest": {"algorithm": "md5", "value": "x"}},
        }
        for label, file in cases.items():
            answer = await call(http, {"file": file})
            assert answer.status_code == 200, (label, answer.text)
            result = message(answer)["result"]
            assert result["resultType"] == "complete", label
            assert result["isError"] is True, label
            [content] = result["content"]
            assert content["type"] == "text" and content["text"].endswith("."), label
        # Not a file object at all.
        for arguments in ({}, {"file": "https://example.com/a.wav"}, {"file": None}):
            result = message(await call(http, arguments))["result"]
            assert result["isError"] is True, arguments
        # What Claude sends for audio it can name, or for a type it doesn't know: accepted.
        # Split between two accounts: each may have only four unfinished uploads.
        accepted = ("audio/mpeg", "audio/x-m4a", "audio/midi", "application/octet-stream",
                    "audio/wav; codecs=1", "AUDIO/FLAC")  # fmt: skip
        for n, mime in enumerate(accepted):
            result = message(
                await call(http, {"file": file_input(WAV, mime=mime)}, key=(KEY_A, KEY_B)[n % 2])
            )["result"]
            assert result["resultType"] == "upload_required", mime
    # Nothing is written before bytes arrive.
    assert board_files(tmp_path) == []


@pytest.mark.anyio
async def test_staged_bytes_go_once_the_request_state_expires(tmp_path, stdio_settings):
    clock = Clock()
    async with serving(settings_for(tmp_path), clock) as http:
        target, state, arguments = await first(http, WAV)
        assert (await put(http, target, WAV)).status_code == 200
        assert len(list(board().staging.iterdir())) == 1
        clock.now += uploads.STATE_TTL_S + 1
        assert refused_as_bad_state(await call(http, arguments, state=state, rid=2))
        assert list(board().staging.iterdir()) == []


@pytest.mark.anyio
async def test_an_uploaded_file_lasts_as_long_as_results(tmp_path, stdio_settings):
    clock = Clock()
    settings = settings_for(tmp_path, AUDIAL_MCP_RESULTS_TTL_S="3600")
    async with serving(settings, clock) as http:
        file_id = await upload(http, WAV)
        stored = board().resolve(file_id, "user-a")
        assert stored is not None
        clock.now += 3601
        assert board().resolve(file_id, "user-a") is None
        assert not stored.path.exists()


@pytest.mark.anyio
async def test_the_upload_space_is_capped(tmp_path, stdio_settings, monkeypatch):
    # Each file counts at least MIN_CHARGE, so this is room for two.
    monkeypatch.setattr(uploads, "MAX_USER_BYTES", 2 * uploads.MIN_CHARGE)
    async with serving(settings_for(tmp_path)) as http:
        oldest = await upload(http, WAV)
        await upload(http, WAV)
        # A third file, once confirmed, makes room by dropping the account's oldest upload.
        newest = await upload(http, WAV)
        assert board().resolve(oldest, "user-a") is None
        assert board().resolve(newest, "user-a") is not None
        # Another account's files are not touched by this one's.
        mine = await upload(http, WAV, key=KEY_B)
        assert board().resolve(mine, "user-b") is not None
        # More than the cap at once, before anything is stored, is refused plainly.
        monkeypatch.setattr(uploads, "MAX_USER_BYTES", uploads.MIN_CHARGE - 1)
        result = message(await call(http, {"file": file_input(WAV)}))["result"]
        assert result["isError"] is True and "space" in result["content"][0]["text"]


@pytest.mark.anyio
async def test_space_held_for_a_file_that_never_came_is_freed_when_its_link_expires(
    tmp_path, stdio_settings, monkeypatch
):
    monkeypatch.setattr(uploads, "MAX_USER_BYTES", uploads.MIN_CHARGE)
    clock = Clock()
    async with serving(settings_for(tmp_path), clock) as http:
        await first(http, WAV)  # holds the account's whole space, and nothing is sent
        held = message(await call(http, {"file": file_input(WAV)}, rid=2))["result"]
        assert held["isError"] is True and "space" in held["content"][0]["text"]
        clock.now += uploads.TARGET_TTL_S + 1
        freed = message(await call(http, {"file": file_input(WAV)}, rid=3))["result"]
        assert freed["resultType"] == "upload_required"


# --- negotiation and the gate ----------------------------------------------------------------


@pytest.mark.anyio
async def test_server_discover_advertises_uploads_on_the_claude_endpoint_only(
    tmp_path, stdio_settings
):
    async with serving(settings_for(tmp_path)) as http:
        for key in (KEY_A, KEY_B):
            started = time.monotonic()
            answer = await rpc(http, "server/discover", {}, key=key)
            assert answer.status_code == 200 and time.monotonic() - started < 2
            result = message(answer)["result"]
            assert MODERN in result["supportedVersions"]
            assert result["capabilities"]["extensions"] == {FILES: {"upload": {}}}
        chatgpt = message(await rpc(http, "server/discover", {}, path="/mcp"))["result"]
        assert "extensions" not in chatgpt["capabilities"]
        assert FILES not in json.dumps(chatgpt)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "gate, a_sees, b_sees",
    [(None, False, False), ("off", False, False), ("user-b", False, True),
     (" user-x , user-b ", False, True), ("all", True, True), ("ALL", True, True)],
)  # fmt: skip
async def test_the_gate_decides_who_sees_and_can_call_upload_file(
    tmp_path, stdio_settings, gate, a_sees, b_sees
):
    async with serving(settings_for(tmp_path, gate)) as http:
        for key, sees in ((KEY_A, a_sees), (KEY_B, b_sees)):
            listing = message(await rpc(http, "tools/list", {}, key=key))["result"]
            names = [t["name"] for t in listing["tools"]]
            assert ("upload_file" in names) is sees, (gate, key)
            # Per-account lists must not be shared between accounts.
            assert listing["cacheScope"] == "private" and isinstance(listing["ttlMs"], int)
            legacy = message(await rpc(http, "tools/list", {}, key=key, version="2025-06-18"))
            assert ("upload_file" in [t["name"] for t in legacy["result"]["tools"]]) is sees
            answer = await call(http, {"file": file_input(WAV)}, key=key)
            if sees:
                assert message(answer)["result"]["resultType"] == "upload_required"
            else:
                unknown = await rpc(
                    http, "tools/call", {"name": "no_such_tool", "arguments": {}}, key=key,
                    name="no_such_tool", rid=1,
                )  # fmt: skip
                refused = json.dumps(message(answer)).replace("upload_file", "no_such_tool")
                assert refused == json.dumps(message(unknown)), (gate, key)
        discover = message(await rpc(http, "server/discover", {}))["result"]
        advertised = FILES in (discover["capabilities"].get("extensions") or {})
        assert advertised is (a_sees or b_sees)


@pytest.mark.anyio
async def test_the_upload_tool_is_described_the_way_claude_reads_it(tmp_path, stdio_settings):
    async with serving(settings_for(tmp_path)) as http:
        listing = message(await rpc(http, "tools/list", {}))["result"]
    [tool] = [t for t in listing["tools"] if t["name"] == "upload_file"]
    assert tool["title"] == "Upload a file"
    assert tool["annotations"] == {
        "title": "Upload a file",
        "readOnlyHint": False,
        "destructiveHint": True,
        "openWorldHint": False,
        "idempotentHint": False,
    }
    schema = tool["inputSchema"]
    # Nothing at the root but these: other root keywords can stop file transfers.
    assert schema == {"type": "object", "properties": {"file": schema["properties"]["file"]},
                      "required": ["file"]}  # fmt: skip
    file = schema["properties"]["file"]
    # The doc's file object, copied exactly.
    assert file["type"] == "object"
    assert file["properties"] == {
        "id": {"type": "string", "minLength": 1, "maxLength": 128},
        "name": {"type": "string"},
        "mimeType": {"type": "string"},
        "size": {"type": "integer", "minimum": 0},
        "digest": {
            "type": "object",
            "properties": {"algorithm": {"const": "sha-256"}, "value": {"type": "string"}},
            "required": ["algorithm", "value"],
        },
    }
    assert file["required"] == ["id", "mimeType", "size"]
    assert file["x-mcp-file"]["maxSize"] == 104857600
    accept = file["x-mcp-file"]["accept"]
    assert "audio/midi" in accept and all(t.startswith("audio/") for t in accept)
    assert {"audio/wav", "audio/mpeg", "audio/flac", "audio/mp4", "audio/ogg"} <= set(accept)
    for text in (tool["description"], file["description"]):
        assert "100 MB" in text
        for kind in ("WAV", "MP3", "AIFF", "FLAC", "M4A", "OGG", "AAC", "MIDI"):
            assert kind in text, kind
    assert "any Audial tool" in tool["description"] and "upload:" in tool["description"]
    assert len(tool["description"]) < 2048
    # The Claude endpoint never names what it leaves out.
    for name in CLAUDE_LEAVES_OUT:
        assert name not in json.dumps(tool).lower(), name


@pytest.mark.anyio
async def test_nothing_the_claude_endpoint_says_with_uploads_on_names_a_tool_it_leaves_out(
    tmp_path, stdio_settings
):
    """Uploads add text to /claude/mcp (upload_file, its result, the file arguments that take an
    upload id): none of it may point at music or voice generation, vox2vox included."""
    assert server_mod.CLAUDE_OMITTED_TOOLS == set(CLAUDE_LEAVES_OUT)
    async with serving(settings_for(tmp_path)) as http:
        texts = [
            message(await rpc(http, "tools/list", {}))["result"],
            message(await rpc(http, "tools/list", {}, version="2025-06-18"))["result"],
            message(await rpc(http, "server/discover", {}))["result"],
        ]
        arguments = {"file": file_input(WAV)}
        asked = message(await call(http, arguments))["result"]
        [target] = asked["uploads"]
        assert (await put(http, target, WAV)).status_code == 200
        done = message(await call(http, arguments, state=asked["requestState"], rid=2))["result"]
        texts += [asked, done]
    names = [t["name"] for t in texts[0]["tools"]]
    assert "upload_file" in names and "stem_split" in names
    assert done["structuredContent"]["file_id"].startswith("upload:")
    for text in map(json.dumps, texts):
        for name in CLAUDE_LEAVES_OUT:
            assert name not in text.lower(), (name, text[:200])


@pytest.mark.anyio
@pytest.mark.parametrize("gate", [None, "all", "user-a"])
@pytest.mark.parametrize("version", ["2025-06-18", "2025-11-25", "2026-07-28"])
async def test_the_chatgpt_endpoint_lists_its_tools_byte_for_byte_as_before(
    tmp_path, stdio_settings, gate, version
):
    """/mcp (ChatGPT) is unchanged: its tools/list is the one the server sent before uploads
    existed and before mcp 2.3.0 (captured at 8c33945 on mcp 2.2.0), whatever the gate says.
    Changed on purpose 2026-12-29 (Zach): generate_midi takes `stem`, stem_split names Veraudio."""
    settings = remote_mode.remote_settings(
        host="0.0.0.0",
        port=8080,
        public_url=PUBLIC,
        authorization_server="https://api.audialmusic.ai",
        env={"AUDIAL_MCP_WORK_DIR": str(tmp_path / "work"), "AUDIAL_MCP_WAIT_S": "40",
             "AUDIAL_MCP_RESULTS_TTL_S": "86400",
             **({"AUDIAL_MCP_CLAUDE_UPLOADS": gate} if gate else {})},
    )  # fmt: skip
    golden = (FIXTURES / f"chatgpt-tools-list-{version}.json").read_text().rstrip("\n")
    golden = golden.replace("@@VERSION@@", __version__)
    async with serving(settings) as http:
        answer = await rpc(http, "tools/list", {}, path="/mcp", version=version)
    if version == MODERN:
        assert answer.content == golden.encode()
    else:
        assert answer.content == f"event: message\r\ndata: {golden}\r\n\r\n".encode()
    assert "upload_file" not in answer.text and FILES not in answer.text


# --- the id in other tools -------------------------------------------------------------------


def fake_analyze(monkeypatch, seen: list):
    def analyze(**kwargs):
        path = Path(kwargs["file_path"])
        seen.append({"name": path.name, "bytes": path.read_bytes()})
        Path(kwargs["results_folder"], "analysis.json").write_text("{}")
        return {"execution": {"exeId": "exe-1", "state": "completed"}, "bpm": 120}

    monkeypatch.setattr(server_mod.audial, "analyze", analyze)


async def run_tool(http, name, arguments, *, key=KEY_A, path=CLAUDE):
    params = {"name": name, "arguments": arguments}
    answer = await rpc(http, "tools/call", params, key=key, path=path, version="2025-06-18")
    return message(answer)["result"]


@pytest.mark.anyio
async def test_an_upload_id_works_in_any_file_argument_for_its_owner_only(
    tmp_path, stdio_settings, monkeypatch
):
    seen: list = []
    fake_analyze(monkeypatch, seen)
    async with serving(settings_for(tmp_path)) as http:
        file_id = await upload(http, WAV, name="My Take.wav")
        # As ChatGPT-style file objects carry links, and as a bare string.
        values = (
            {"download_url": file_id, "file_id": file_id},
            file_id,
            {"download_url": file_id, "file_id": "x", "file_name": "other.mp3"},
        )
        for value in values:
            result = await run_tool(http, "analyze", {"file_path": value})
            assert result.get("isError") is not True, result
        assert [s["bytes"] for s in seen] == [WAV, WAV, WAV]
        assert all(s["name"].endswith(".wav") for s in seen)
        # The owner can use it on /mcp too: it is the same account's file.
        result = await run_tool(http, "analyze", {"file_path": file_id}, path="/mcp")
        assert result.get("isError") is not True
        # Another account: as if the id did not exist.
        for other in (file_id, "upload:" + "z" * 32):
            refused = await run_tool(http, "analyze", {"file_path": other}, key=KEY_B)
            assert refused["isError"] is True
            text = refused["content"][0]["text"]
            assert "no uploaded file with that id" in text and file_id not in text
        assert len(seen) == 4
        # The job's own copy goes when the job ends; the upload stays for the next tool.
        stored = board().resolve(file_id, "user-a")
        assert stored is not None and stored.path.read_bytes() == WAV


@pytest.mark.anyio
async def test_an_uploaded_midi_file_is_refused_where_audio_is_needed(
    tmp_path, stdio_settings, monkeypatch
):
    seen: list = []
    fake_analyze(monkeypatch, seen)
    async with serving(settings_for(tmp_path)) as http:
        file_id = await upload(http, MIDI, name="melody.mid", mime="audio/midi")
        assert board().resolve(file_id, "user-a").path.suffix == ".mid"
        refused = await run_tool(http, "analyze", {"file_path": file_id})
        assert refused["isError"] is True and "MIDI" in refused["content"][0]["text"]
    assert seen == []


# --- secrets out of logs ---------------------------------------------------------------------


@pytest.mark.anyio
async def test_no_upload_link_token_or_request_state_reaches_the_log(
    tmp_path, stdio_settings, caplog
):
    caplog.set_level(logging.INFO)
    secrets_seen: list[str] = []
    async with serving(settings_for(tmp_path)) as http:
        target, state, arguments = await first(http, WAV)
        secrets_seen += [target["url"], target["url"].rsplit("/", 1)[1], state]
        await put(http, target, WAV[:-1])  # a failed transfer is logged too
        await put(http, target, WAV)
        await call(http, arguments, state=state, rid=2)
        await call(http, arguments, state=state, rid=3)  # refused: the state is used
        await call(http, arguments, state=state[:-1] + "x", rid=4)
    # The server's records: httpx2 is this test's client, standing in for Anthropic's servers.
    server_records = [r for r in caplog.records if not r.name.startswith("httpx")]
    logged = "\n".join(r.getMessage() for r in server_records)
    assert any("upload" in r.getMessage() for r in server_records)  # the path logs what it does
    for secret in secrets_seen:
        assert secret not in logged


def test_the_access_log_never_shows_an_upload_link():
    """uvicorn's access log is off, and if it were on it would not show the upload token."""
    import logging.config

    from uvicorn.logging import AccessFormatter

    config = uploads.uvicorn_log_config()
    assert "redact_upload_links" in config["loggers"]["uvicorn.access"]["filters"]
    spec = config["filters"]["redact_upload_links"]
    factory = logging.config.BaseConfigurator({}).resolve(spec["()"])
    redact = factory()
    token = "Zk3" * 15
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:5000", "PUT", f"/claude/uploads/{token}?x=1", "1.1", 200), None,
    )  # fmt: skip
    assert redact.filter(record) is True
    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s').format(record)
    assert token not in line and "/claude/uploads/<redacted>" in line
    # Other paths pass unchanged.
    other = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, "%s", ("/healthz",), None
    )
    assert redact.filter(other) and other.getMessage() == "/healthz"
    # And a plain message that quotes a link is redacted too.
    quoted = logging.LogRecord(
        "x", logging.INFO, __file__, 1, f"{PUBLIC}/claude/uploads/{token} failed", None, None
    )
    assert redact.filter(quoted) and token not in quoted.getMessage()


def test_the_server_runs_uvicorn_with_the_redacting_log_config(monkeypatch, tmp_path):
    import uvicorn

    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: seen.update(kwargs))
    monkeypatch.setattr(server_mod, "create_http_app", lambda settings: object())
    monkeypatch.setattr(server_mod, "BOOT_ENV", {"AUDIAL_MCP_WORK_DIR": str(tmp_path)})
    server_mod._serve_http(server_mod._parse_args(["--http", "--port", "9011"]))
    assert seen["access_log"] is False
    assert "redact_upload_links" in seen["log_config"]["loggers"]["uvicorn.access"]["filters"]


# --- settings and the bytes check ------------------------------------------------------------


def test_the_gate_comes_from_the_environment():
    def gate(raw):
        env = {} if raw is None else {"AUDIAL_MCP_CLAUDE_UPLOADS": raw}
        return remote_mode.remote_settings(
            host=None, port=None, public_url=None, authorization_server=None, env=env
        ).claude_uploads

    assert not gate(None).on and not gate("off").on and not gate("").on and not gate(" OFF ").on
    assert gate("all").allows("anyone") and gate("All").on
    # Firebase user ids (28 characters) and the shorter ids tests and smoke accounts use.
    listed = gate("Xq3fT9aLpZ0bYc2dWe4rGh5iJk6l, user-b,,")
    assert listed.allows("Xq3fT9aLpZ0bYc2dWe4rGh5iJk6l") and listed.allows("user-b")
    assert not listed.allows("user-c") and not listed.allows(None) and not listed.allows("")
    assert not gate("off").allows("user-b")


@pytest.mark.parametrize(
    "head, kind",
    [
        (WAV, "wav"),
        (b"FORM\x00\x00\x00\x10AIFFCOMM", "aiff"),
        (b"FORM\x00\x00\x00\x10AIFCFVER", "aiff"),
        (b"fLaC\x00\x00\x00\x22" + b"\0" * 8, "flac"),
        (b"OggS\x00\x02" + b"\0" * 10, "ogg"),
        (b"\x00\x00\x00\x20ftypM4A \x00\x00\x02\x00M4A mp42isom", "m4a"),
        (MIDI, "midi"),
        # A FLAC file behind an ID3 tag is still FLAC.
        (b"ID3\x03\x00\x00\x00\x00\x00\x04abcd" + b"fLaC\x00\x00\x00\x22" + b"\0" * 8, "flac"),
        (b"%PDF-1.7\n" + b"0" * 20, None),
        (b"\x89PNG\r\n\x1a\n" + b"0" * 20, None),
        (b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic", None),  # a photo, not M4A
        (b"RIFF\x00\x00\x00\x00AVI LIST", None),
        (b"\xff\xff\xff\xff" + b"\0" * 12, None),
        (b"MThd", None),  # too short to be anything
        (b"", None),
    ],
)
def test_the_bytes_say_what_a_file_is(tmp_path, head, kind):
    path = tmp_path / "f"
    path.write_bytes(head)
    assert uploads.sniff(path) == kind


def test_the_uploads_setting_is_off_in_the_deployed_spec():
    import yaml

    spec = yaml.safe_load((Path(__file__).parent.parent / ".do" / "app-mcp.yaml").read_text())
    [service] = spec["services"]
    env = {e["key"]: e.get("value") for e in service["envs"]}
    assert env["AUDIAL_MCP_CLAUDE_UPLOADS"] == "off"


# --- review of PR #24 --------------------------------------------------------------------------
#
# Each finding of the independent review, reproduced first. IMPORTANT 1: one account could fill
# the server's memory with first calls that never send bytes. IMPORTANT 2: a first call alone
# deleted other accounts' (and the caller's own) stored uploads. MINOR 3-7: the second call's
# check order, an upload id in the INFO log, a lax gate, a weak type sniff, a copy under the lock.


@pytest.mark.anyio
async def test_upload_file_takes_only_its_file_argument(tmp_path, stdio_settings):
    """IMPORTANT 1: an extra argument (here 2 MB of padding) is refused, and nothing is kept."""
    async with serving(settings_for(tmp_path)) as http:
        for extra in ({"pad": "x" * 2_000_000}, {"folder": "a"}, {"note": None}):
            result = message(await call(http, {"file": file_input(WAV), **extra}))["result"]
            assert result["isError"] is True, extra
            assert "only" in result["content"][0]["text"]
        assert board().pending_count() == 0


@pytest.mark.anyio
async def test_a_file_argument_too_large_to_be_a_file_s_details_is_refused(
    tmp_path, stdio_settings
):
    """IMPORTANT 1: the arguments a requestState binds are capped, and kept as a digest."""
    async with serving(settings_for(tmp_path)) as http:
        huge = file_input(WAV, name="x" * (uploads.MAX_ARGUMENTS_BYTES + 1) + ".wav")
        result = message(await call(http, {"file": huge}))["result"]
        assert result["isError"] is True and board().pending_count() == 0
        long_but_fine = file_input(WAV, name="x" * 1000 + ".wav")
        result = message(await call(http, {"file": long_but_fine}))["result"]
        assert result["resultType"] == "upload_required"
        [record] = board()._pending.values()
        # A fixed-size digest, whatever the arguments weighed.
        assert len(record.arguments) == 64


@pytest.mark.anyio
async def test_an_account_has_at_most_four_unfinished_uploads(tmp_path, stdio_settings):
    """IMPORTANT 1: first calls that never send bytes can't pile up for an hour."""
    clock = Clock()
    async with serving(settings_for(tmp_path), clock) as http:
        started = [await first(http, WAV) for _ in range(uploads.MAX_OPEN_UPLOADS)]
        fifth = message(await call(http, {"file": file_input(WAV)}, rid=9))["result"]
        assert fifth["isError"] is True and "unfinished" in fifth["content"][0]["text"]
        assert board().pending_count() == uploads.MAX_OPEN_UPLOADS
        # Another account is not held up by this one.
        other = message(await call(http, {"file": file_input(WAV)}, key=KEY_B))["result"]
        assert other["resultType"] == "upload_required"
        # Finishing one frees a place.
        target, state, arguments = started[0]
        assert (await put(http, target, WAV)).status_code == 200
        done = message(await call(http, arguments, state=state, rid=10))["result"]
        assert done.get("isError") is not True
        again = message(await call(http, {"file": file_input(WAV)}, rid=11))["result"]
        assert again["resultType"] == "upload_required"
        # A link that expired with nothing sent frees its place too.
        clock.now += uploads.TARGET_TTL_S + 1
        for rid in range(12, 12 + uploads.MAX_OPEN_UPLOADS):
            later = message(await call(http, {"file": file_input(WAV)}, rid=rid))["result"]
            assert later["resultType"] == "upload_required", rid


@pytest.mark.anyio
async def test_every_reservation_counts_at_least_a_minimum_size(
    tmp_path, stdio_settings, monkeypatch
):
    """IMPORTANT 1: tiny declared sizes can't stand for unbounded numbers of records."""
    monkeypatch.setattr(uploads, "MAX_USER_BYTES", 2 * uploads.MIN_CHARGE)
    async with serving(settings_for(tmp_path)) as http:
        tiny = file_input(WAV[:13])
        for rid in (1, 2):
            result = message(await call(http, {"file": tiny}, rid=rid))["result"]
            assert result["resultType"] == "upload_required"
        third = message(await call(http, {"file": tiny}, rid=3))["result"]
        assert third["isError"] is True and "this account" in third["content"][0]["text"].lower()


def test_bookkeeping_does_not_grow_with_other_accounts_records(tmp_path, monkeypatch):
    """IMPORTANT 1: a first call and a PUT lookup cost the same with 20,000 records held."""
    monkeypatch.setattr(uploads, "MAX_STORE_BYTES", 10**15)

    def cost(board, users, calls=200) -> float:
        started = time.perf_counter()
        for i in range(calls):
            f = {"id": "f", "mimeType": "audio/wav", "size": 1}
            board._first_call(users(i), "upload_file", {"file": f}, f)
            board._claim("A" * 43)
        return (time.perf_counter() - started) / calls

    board_ = uploads.UploadBoard(tmp_path / "u", PUBLIC, 86400, uploads.parse_gate("all"))
    empty = cost(board_, lambda i: f"warm-{i:05d}")
    for n in range(5000):
        for _ in range(uploads.MAX_OPEN_UPLOADS):
            f = {"id": "f", "mimeType": "audio/wav", "size": 1}
            board_._first_call(f"acct-{n:05d}", "upload_file", {"file": f}, f)
    assert board_.pending_count() >= 20_000
    full = cost(board_, lambda i: f"late-{i:05d}")
    assert full < 5 * empty + 0.0005, (empty, full)


@pytest.mark.anyio
async def test_a_first_call_never_deletes_another_account_s_upload(
    tmp_path, stdio_settings, monkeypatch
):
    """IMPORTANT 2: space short means a refusal, never someone else's file gone."""
    monkeypatch.setattr(uploads, "MAX_STORE_BYTES", 2 * uploads.MIN_CHARGE)
    async with serving(settings_for(tmp_path)) as http:
        b1 = await upload(http, WAV, key=KEY_B)
        b2 = await upload(http, WAV, key=KEY_B)
        result = message(await call(http, {"file": file_input(WAV)}, key=KEY_A))["result"]
        assert result["isError"] is True
        text = result["content"][0]["text"]
        # The server's space, shared by everyone: not this account's.
        assert "this account" not in text.lower() and "everyone" in text
        assert board().resolve(b1, "user-b") is not None
        assert board().resolve(b2, "user-b") is not None


@pytest.mark.anyio
async def test_repeated_first_calls_never_delete_the_account_s_own_uploads(
    tmp_path, stdio_settings, monkeypatch
):
    """IMPORTANT 2: Claude may repeat a first call; that alone deletes nothing."""
    monkeypatch.setattr(uploads, "MAX_USER_BYTES", 2 * uploads.MIN_CHARGE)
    async with serving(settings_for(tmp_path)) as http:
        a1 = await upload(http, WAV)
        a2 = await upload(http, WAV)
        for rid in (7, 8):
            await call(http, {"file": file_input(WAV)}, rid=rid)
        assert board().resolve(a1, "user-a") is not None
        assert board().resolve(a2, "user-a") is not None


@pytest.mark.anyio
async def test_one_account_s_reservations_refuse_others_with_the_true_reason(
    tmp_path, stdio_settings, monkeypatch
):
    """IMPORTANT 2: when the shared space is held, the refusal doesn't blame the account."""
    monkeypatch.setattr(uploads, "MAX_STORE_BYTES", 2 * uploads.MIN_CHARGE)
    async with serving(settings_for(tmp_path)) as http:
        for rid in (1, 2):
            await call(http, {"file": file_input(WAV)}, key=KEY_A, rid=rid)
        result = message(await call(http, {"file": file_input(WAV)}, key=KEY_B, rid=3))["result"]
        assert result["isError"] is True
        assert "this account" not in result["content"][0]["text"].lower()


@pytest.mark.anyio
async def test_space_is_freed_only_on_a_confirmed_upload_and_only_from_its_own_account(
    tmp_path, stdio_settings, monkeypatch
):
    """IMPORTANT 2: the account's own oldest upload goes when its new one is confirmed."""
    monkeypatch.setattr(uploads, "MAX_USER_BYTES", 2 * uploads.MIN_CHARGE)
    async with serving(settings_for(tmp_path)) as http:
        theirs = await upload(http, WAV, key=KEY_B)
        a1 = await upload(http, WAV)
        a2 = await upload(http, WAV)
        target, state, arguments = await first(http, WAV)
        # Asked for, sent, not yet confirmed: nothing has gone.
        assert (await put(http, target, WAV)).status_code == 200
        assert board().resolve(a1, "user-a") is not None
        done = message(await call(http, arguments, state=state, rid=2))["result"]
        assert done.get("isError") is not True
        assert board().resolve(a1, "user-a") is None  # the account's oldest
        assert board().resolve(a2, "user-a") is not None
        assert board().resolve(theirs, "user-b") is not None


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["size 0", "data added", "malformed file"])
@pytest.mark.parametrize("state_kind", ["made up", "real"])
async def test_a_second_call_s_state_and_bindings_are_checked_before_its_file(
    tmp_path, stdio_settings, change, state_kind
):
    """MINOR 3: with a requestState, a changed or malformed file is a changed call (-32602)."""
    async with serving(settings_for(tmp_path)) as http:
        target, state, arguments = await first(http, WAV)
        assert (await put(http, target, WAV)).status_code == 200
        if change == "size 0":
            changed = {"file": {**arguments["file"], "size": 0}}
        elif change == "data added":
            changed = {"file": {**arguments["file"], "data": "AAAA"}}
        else:
            changed = {"file": {"id": 1}}
        sent_state = "nope" if state_kind == "made up" else state
        answer = await call(http, changed, state=sent_state, rid=2)
        assert refused_as_bad_state(answer), answer.text
        # Undeclared, too: the state is checked first.
        answer = await call(http, changed, state=sent_state, rid=3, capabilities={})
        assert refused_as_bad_state(answer), answer.text


@pytest.mark.anyio
async def test_an_upload_id_given_as_another_kind_of_id_never_reaches_the_log(
    tmp_path, stdio_settings, caplog
):
    """MINOR 4: refusals don't repeat the value, so the SDK's failure log can't print it."""
    caplog.set_level(logging.INFO)
    async with serving(settings_for(tmp_path)) as http:
        file_id = await upload(http, WAV)
        attempts = [
            (tool, {"analysis_id": file_id})
            for tool in ("audio_features", "tag_audio", "get_lyrics", "generate_samples")
        ]
        attempts += [
            ("pipeline_status", {"pipeline_id": file_id}),
            ("service_status", {"tool": file_id}),
            ("check_job", {"job_id": file_id}),
        ]
        for tool, arguments in attempts:
            result = await run_tool(http, tool, arguments)
            assert result["isError"] is True, tool
            assert file_id not in json.dumps(result), tool
    server_records = [r for r in caplog.records if not r.name.startswith("httpx")]
    assert server_records
    for record in server_records:
        assert file_id not in record.getMessage(), record.getMessage()


@pytest.mark.parametrize(
    "raw",
    ["false", "False", "none", "0", "1", "true", "yes", "no", "on", "disabled", "al", "alll",
     "offf", "of", "all,user-abc123", "user with spaces", "user/abc123", "*", "''", '"off"',
     "upload:abc123"],
)  # fmt: skip
def test_a_gate_value_that_is_not_off_all_or_user_ids_stops_the_server(raw):
    """MINOR 5: a mistyped AUDIAL_MCP_CLAUDE_UPLOADS fails startup; it never turns uploads on."""
    with pytest.raises(ValueError, match="AUDIAL_MCP_CLAUDE_UPLOADS"):
        remote_mode.remote_settings(
            host=None,
            port=None,
            public_url=None,
            authorization_server=None,
            env={"AUDIAL_MCP_CLAUDE_UPLOADS": raw},
        )


def test_the_server_does_not_start_with_a_mistyped_gate(monkeypatch, tmp_path):
    """MINOR 5: `audial-mcp --http` exits with the error instead of serving."""
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: pytest.fail("it started"))
    env = {"AUDIAL_MCP_WORK_DIR": str(tmp_path), "AUDIAL_MCP_CLAUDE_UPLOADS": "false"}
    monkeypatch.setattr(server_mod, "BOOT_ENV", env)
    with pytest.raises(SystemExit) as stopped:
        server_mod._serve_http(server_mod._parse_args(["--http"]))
    assert stopped.value.code == 2


def _mpeg_frames(header: bytes, length: int, count: int = 3) -> bytes:
    return (header + b"\0" * (length - len(header))) * count


# MPEG-1 Layer III, 128 kbps, 44.1 kHz, no padding: 144 * 128000 / 44100 = 417 bytes a frame.
MP3_FRAMES = _mpeg_frames(b"\xff\xfb\x90\x64", 417)
# ADTS AAC: a 7-byte header whose 13-bit length field says 16 bytes a frame.
AAC_FRAMES = _mpeg_frames(b"\xff\xf1\x50\x80\x02\x1f\xfc", 16)


@pytest.mark.parametrize(
    "head, kind",
    [
        (MP3_FRAMES, "mp3"),
        (b"ID3\x04\x00\x00\x00\x00\x00\x00" + MP3_FRAMES, "mp3"),
        # Zero padding between the tag and the first frame is skipped.
        (b"ID3\x03\x00\x00\x00\x00\x00\x02\0\0" + b"\0" * 20 + MP3_FRAMES, "mp3"),
        (AAC_FRAMES, "aac"),
        # An ID3 tag followed by anything but audio is not an MP3.
        (b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"%PDF-1.7\n" + b"0" * 400, None),
        (b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\0" * 600, None),
        # One frame header and then noise: random bytes that happen to look like a frame.
        (b"\xff\xfb\x90\x64" + b"\x11" * 413 + b"\x22" * 417, None),
        (b"\xff\xf1\x50\x80\x02\x1f\xfc" + b"\x11" * 40, None),
        # ISO media: the M4A family only, by major or compatible brand.
        (b"\x00\x00\x00\x20ftypM4A \x00\x00\x02\x00M4A mp42isom", "m4a"),
        (b"\x00\x00\x00\x1cftypmp42\x00\x00\x00\x00mp42isomM4A ", "m4a"),
        (b"\x00\x00\x00\x18ftypM4B \x00\x00\x00\x00M4B isom", "m4a"),
        (b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom", None),  # MP4 video
        (b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  ", None),  # QuickTime
        (b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2", None),
    ],
    ids=["mp3", "id3 mp3", "id3 padding mp3", "aac", "id3 pdf", "id3 zeros", "one mp3 header",
         "one adts header", "m4a", "mp42 m4a", "m4b", "mp42 video", "quicktime", "isom"],
)  # fmt: skip
def test_the_bytes_must_really_be_audio(tmp_path, head, kind):
    """MINOR 6: no `mp3` for any ID3-tagged bytes, MPEG frames checked, M4A brands only."""
    path = tmp_path / "f"
    path.write_bytes(head)
    assert uploads.sniff(path) == kind


@pytest.mark.anyio
async def test_an_mp4_that_is_not_m4a_is_refused_with_its_own_reason(tmp_path, stdio_settings):
    video = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\0" * 64
    async with serving(settings_for(tmp_path)) as http:
        target, state, arguments = await first(http, video, name="clip.m4a", mime="audio/mp4")
        assert (await put(http, target, video)).status_code == 200
        result = message(await call(http, arguments, state=state, rid=2))["result"]
        assert result["isError"] is True
        assert "M4A" in result["content"][0]["text"] and board().stored_count() == 0


@pytest.mark.anyio
async def test_a_copied_upload_is_copied_outside_the_lock(tmp_path, stdio_settings, monkeypatch):
    """MINOR 7: when a hard link fails, the copy doesn't hold up every other upload call."""
    seen: list = []
    fake_analyze(monkeypatch, seen)
    held: list[bool] = []
    copy = uploads.shutil.copyfileobj

    def link(*_args, **_kwargs):
        raise OSError("cross-device link")

    def copyfileobj(src, dst, *args, **kwargs):
        free = board()._lock.acquire(blocking=False)
        if free:
            board()._lock.release()
        held.append(not free)
        return copy(src, dst, *args, **kwargs)

    async with serving(settings_for(tmp_path)) as http:
        file_id = await upload(http, WAV)
        monkeypatch.setattr(uploads.os, "link", link)
        monkeypatch.setattr(uploads.shutil, "copyfileobj", copyfileobj)
        result = await run_tool(http, "analyze", {"file_path": file_id})
        assert result.get("isError") is not True, result
    assert held == [False]
    assert seen and seen[0]["bytes"] == WAV


@pytest.mark.anyio
async def test_a_second_call_before_the_bytes_are_in_uses_up_its_request_state(
    tmp_path, stdio_settings
):
    """One use: a second call that matches its first ends the upload whatever the bytes say, and
    a write still under way then is refused and leaves nothing behind."""
    async with serving(settings_for(tmp_path)) as http:
        target, state, arguments = await first(http, WAV)
        release = asyncio.Event()

        async def slow():
            yield WAV[:10]
            await release.wait()
            yield WAV[10:]

        headers = {**target["headers"], "content-length": str(len(WAV))}
        url = target["url"].removeprefix(PUBLIC)
        writing = asyncio.create_task(http.put(url, content=slow(), headers=headers))
        await asyncio.sleep(0.05)
        assert (await put(http, target, WAV)).status_code == 404  # one write at a time
        early = message(await call(http, arguments, state=state, rid=2))["result"]
        assert early["isError"] is True and "did not arrive" in early["content"][0]["text"]
        release.set()
        assert (await writing).status_code == 404
        assert refused_as_bad_state(await call(http, arguments, state=state, rid=3))
        assert list(board().staging.iterdir()) == [] and board().stored_count() == 0
        # Its place is free again.
        assert board().pending_count() == 0
