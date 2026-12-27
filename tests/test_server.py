import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import audial
import pytest
from audial.api import device_login
from audial.api.exceptions import AudialError, AudialValidationError
from audial.utils import config as sdk_config
from mcp import Client

import audial_mcp
import audial_mcp.server as server_mod
from audial_mcp.config import ConfigError, Settings

TOOLS = {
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
    "mashup",
    "vox2vox",
    "add_vocals",
    "pipeline_status",
    "service_status",
    "usage",
    "affiliate_terms",
    "affiliate_status",
    "affiliate_join",
    "affiliate_payout_link",
    "affiliate_leave",
    "list_results",
    "account",
    "sign_in",
    "sign_out",
}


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
def wav(tmp_path):
    f = tmp_path / "demo.wav"
    f.write_bytes(b"RIFF")
    return f


@pytest.fixture
async def client(settings):
    async with Client(server_mod.mcp, raise_exceptions=True) as c:
        yield c


def fake_sdk(monkeypatch, name, *, produce=("vocals.wav",), returns=None, calls=None):
    calls = calls if calls is not None else []

    def fn(*args, **kwargs):
        calls.append((args, kwargs))
        folder = Path(kwargs["results_folder"])
        for fname in produce:
            (folder / fname).write_bytes(b"0")
        # The SDK prints progress to stdout. This in-memory client proves nothing about that;
        # protocol safety comes from the stdio transport, which redirects fd 1 to stderr for the
        # duration of the session (see mcp/server/stdio.py). Kept because it is harmless.
        print("SDK progress line")
        return (
            returns
            if returns is not None
            else {"execution": {"exeId": "-P2h", "state": "completed"}}
        )

    monkeypatch.setattr(server_mod.audial, name, fn)
    return calls


# Claude Code cuts tool descriptions and server instructions at 2 KB; past that the model sees
# a truncated text. The longest description today is well under half of it.
CLIENT_DESCRIPTION_LIMIT = 2048


@pytest.mark.anyio
async def test_tool_list(client):
    tools = (await client.list_tools()).tools
    assert {t.name for t in tools} == TOOLS
    assert len(tools) == len(TOOLS) == 28
    for tool in tools:
        assert len(tool.description) < CLIENT_DESCRIPTION_LIMIT, tool.name
    assert len(server_mod.INSTRUCTIONS) < CLIENT_DESCRIPTION_LIMIT


@pytest.mark.anyio
async def test_stem_split_maps_args_and_inventories_output(client, settings, wav, monkeypatch):
    calls = fake_sdk(monkeypatch, "stem_split", produce=("vocals.wav", "drums.wav"))
    result = await client.call_tool(
        "stem_split", {"file_path": str(wav), "stems": ["vocals", "drums"], "target_bpm": 90}
    )
    assert not result.is_error
    data = result.structured_content
    assert data["tool"] == "stem_split" and data["execution_id"] == "-P2h"
    assert Path(data["output_dir"]).parent == settings.results_dir / "stem_split"
    assert [f["name"] for f in data["files"]] == ["drums.wav", "vocals.wav"]
    (args, kwargs) = calls[0]
    assert kwargs["file_path"] == str(wav.resolve()) and kwargs["stems"] == ["vocals", "drums"]
    assert kwargs["target_bpm"] == 90 and kwargs["results_folder"] == data["output_dir"]


PENDING = device_login.DeviceLogin(
    device_code="dc",
    user_code="BCDF-GHJK",
    verification_uri="https://audialmusic.ai/activate",
    verification_uri_complete="https://audialmusic.ai/activate?code=BCDF-GHJK",
    expires_in=600,
    interval=0,
)
SIGNED_IN_KEY = "aud_0123456789abcdef_" + "s" * 32


@pytest.fixture
def signed_out(settings, monkeypatch):
    """A server with no API key in its config, as installed without any setup."""
    s = Settings(None, None, settings.results_dir, None, 5)
    monkeypatch.setattr(server_mod, "_settings", s)
    return s


def fake_sign_in(monkeypatch, *, approve_after):
    """Stand in for the Audial API: the user approves on poll number `approve_after`."""
    seen = {"started": 0, "polls": 0}

    def start(client_name):
        seen["started"] += 1
        seen["client_name"] = client_name
        return PENDING

    def poll(_pending):
        seen["polls"] += 1
        if seen["polls"] < approve_after:
            return None
        return sdk_config.save_credentials(
            api_key=SIGNED_IN_KEY, user_id="user-1", email="a@b.c", key_name="Audial MCP on host"
        )

    monkeypatch.setattr(server_mod.device_login, "start_device_login", start)
    monkeypatch.setattr(server_mod.device_login, "poll_device_login", poll)
    return seen


@pytest.mark.anyio
async def test_first_call_signs_in_through_the_browser_and_then_runs(
    client, signed_out, monkeypatch, wav
):
    opened = []
    monkeypatch.setattr(server_mod.webbrowser, "open", opened.append)
    seen = fake_sign_in(monkeypatch, approve_after=2)
    used = {}

    def analyze(*_args, **kwargs):
        # What the SDK would authenticate with at this point.
        used["key"], used["user"] = sdk_config.get_api_key(), sdk_config.get_user_id()
        (Path(kwargs["results_folder"]) / "analysis.json").write_bytes(b"{}")
        return {"execution": {"exeId": "e1"}, "echo": SIGNED_IN_KEY}

    monkeypatch.setattr(audial, "analyze", analyze)
    result = await client.call_tool("analyze", {"file_path": str(wav)})

    assert not result.is_error
    assert opened == [PENDING.verification_uri_complete]
    assert seen["started"] == 1 and seen["client_name"] == "audial-mcp" and seen["polls"] == 2
    assert used == {"key": SIGNED_IN_KEY, "user": "user-1"}
    # The key the sign-in issued is treated as a secret like a configured one.
    assert SIGNED_IN_KEY not in json.dumps(result.structured_content)


@pytest.mark.anyio
async def test_unapproved_sign_in_returns_the_link_and_is_resumed_by_the_next_call(
    client, signed_out, monkeypatch, wav
):
    monkeypatch.setattr(server_mod, "SIGN_IN_WAIT_S", 0)
    seen = fake_sign_in(monkeypatch, approve_after=2)
    fake_sdk(monkeypatch, "analyze", produce=("analysis.json",))

    first = await client.call_tool("analyze", {"file_path": str(wav)})
    text = first.content[0].text
    assert first.is_error and PENDING.verification_uri_complete in text and "BCDF-GHJK" in text

    second = await client.call_tool("analyze", {"file_path": str(wav)})
    assert not second.is_error
    assert seen["started"] == 1  # the same sign-in, not a new code


@pytest.mark.anyio
async def test_a_configured_api_key_is_used_without_any_sign_in(client, settings, monkeypatch, wav):
    sdk_config.save_credentials(api_key=SIGNED_IN_KEY, user_id="user-1")
    used = {}

    def analyze(*_args, **kwargs):
        used["key"], used["user"] = (
            os.environ.get("AUDIAL_API_KEY"),
            os.environ.get("AUDIAL_USER_ID"),
        )
        (Path(kwargs["results_folder"]) / "analysis.json").write_bytes(b"{}")
        return {}

    monkeypatch.setattr(audial, "analyze", analyze)
    result = await client.call_tool("analyze", {"file_path": str(wav)})
    assert not result.is_error and used == {"key": "k1", "user": "u1"}


@pytest.mark.anyio
async def test_account_and_sign_out(client, signed_out, monkeypatch):
    before = await client.call_tool("account", {})
    assert before.structured_content["signed_in"] is False

    sdk_config.save_credentials(api_key=SIGNED_IN_KEY, user_id="user-1", email="a@b.c")
    during = await client.call_tool("account", {})
    assert during.structured_content["signed_in"] is True
    assert during.structured_content["email"] == "a@b.c"
    assert SIGNED_IN_KEY not in json.dumps(during.structured_content)

    revoked = []
    monkeypatch.setattr(
        device_login.requests, "post", lambda url, **kw: revoked.append((url, kw["headers"]))
    )
    after = await client.call_tool("sign_out", {})
    assert after.structured_content["signed_in"] is False
    assert revoked[0][0].endswith("/auth/revoke") and revoked[0][1]["x-api-key"] == SIGNED_IN_KEY
    assert sdk_config.load_credentials() is None


@pytest.mark.anyio
async def test_sign_in_tool_is_refused_when_an_api_key_is_configured(client, settings):
    result = await client.call_tool("sign_in", {})
    assert result.is_error and "AUDIAL_API_KEY" in result.content[0].text


@pytest.mark.anyio
async def test_bad_path_is_a_readable_error(client):
    result = await client.call_tool("analyze", {"file_path": "/nope/missing.wav"})
    assert result.is_error and "does not exist" in result.content[0].text


@pytest.mark.anyio
async def test_generate_music_uses_prompt_slug_and_no_file(client, settings, monkeypatch):
    calls = fake_sdk(
        monkeypatch,
        "generate_music",
        produce=("song.mp3",),
        returns={"execution": {"exeId": "-P2m", "generation_metadata": {"bpm": 96}}},
    )
    result = await client.call_tool(
        "generate_music", {"prompt": "upbeat country shuffle", "audio_duration": 30}
    )
    data = result.structured_content
    assert Path(data["output_dir"]).name.endswith("_upbeat_country_shuffle")
    assert data["metadata"]["execution"]["generation_metadata"]["bpm"] == 96
    assert calls[0][1]["prompt"] == "upbeat country shuffle"
    assert calls[0][1]["max_wait"] == 5 + server_mod.SDK_WAIT_HEADROOM_S


@pytest.mark.anyio
async def test_text2vox_validates_reference_and_midi(client, tmp_path, monkeypatch):
    ref = tmp_path / "voice.wav"
    ref.write_bytes(b"0")
    mid = tmp_path / "melody.mid"
    mid.write_bytes(b"0")
    calls = fake_sdk(monkeypatch, "text2vox", produce=("song.wav", "song.mid"))
    result = await client.call_tool(
        "text2vox", {"reference_file": str(ref), "lyrics": "la la", "midi_file": str(mid)}
    )
    assert not result.is_error and calls[0][1]["midi_file"] == str(mid.resolve())


@pytest.mark.anyio
async def test_list_results_reports_previous_jobs(client, settings, wav, monkeypatch):
    fake_sdk(monkeypatch, "analyze", produce=("analysis.json",))
    await client.call_tool("analyze", {"file_path": str(wav)})
    result = await client.call_tool("list_results", {"tool": "analyze", "limit": 5})
    jobs = result.structured_content["result"]
    assert len(jobs) == 1 and jobs[0]["files"][0]["name"] == "analysis.json"


@pytest.mark.anyio
async def test_master_asks_for_a_reference_track_before_running(client, wav, monkeypatch):
    # The mastering engine matches the mix to a reference track; without one the API failed with
    # a 500 after the upload (2026-12-07). Nothing is sent and the model is told what to ask for.
    calls = fake_sdk(monkeypatch, "master", produce=("mastered.wav",))
    result = await client.call_tool("master", {"file_path": str(wav)})
    assert result.is_error and calls == []
    text = result.content[0].text
    assert "reference" in text and "reference_file" in text


@pytest.mark.anyio
async def test_summary_text_mentions_folder(client, wav, monkeypatch):
    fake_sdk(monkeypatch, "master", produce=("mastered.wav",))
    result = await client.call_tool("master", {"file_path": str(wav), "reference_file": str(wav)})
    text = result.content[0].text
    assert "master" in text and "mastered.wav" in json.dumps(result.structured_content)


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["sound2vital", "sound2serum"])
async def test_a_weak_preset_says_why(client, wav, monkeypatch, tool):
    fake_sdk(
        monkeypatch,
        tool,
        produce=("preset.bin",),
        returns={
            "scores": {"huang_similarity": 0.8512, "at_threshold": False, "threshold": 0.98},
            "warnings": ["This clip sounds like several notes in a row."],
        },
    )
    result = await client.call_tool(tool, {"file_path": str(wav)})
    summary = result.structured_content["summary"]
    assert "several notes in a row" in summary
    assert "scored 0.851 against a 0.980 match target" in summary
    assert "  " not in summary
    # The warning already said what to do; the advice is not repeated.
    assert "usual cause" not in summary


WRITTEN_LYRICS = "[Verse]\nNeon rain on the window\n\n[Chorus]\nWe run tonight"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "returns",
    [
        # SDK 1.7.1 and later: the run's generation metadata under `metadata`.
        {
            "execution": {"exeId": "-P3a"},
            "metadata": {"written_lyrics": WRITTEN_LYRICS, "audio_seconds": [61.4]},
        },
        # Earlier SDKs: only the execution record carries it.
        {
            "execution": {
                "exeId": "-P3a",
                "generation_metadata": {"written_lyrics": WRITTEN_LYRICS, "audio_seconds": [61.4]},
            }
        },
    ],
)
async def test_written_lyrics_reach_the_model(client, settings, monkeypatch, returns):
    fake_sdk(monkeypatch, "generate_music", produce=("song.mp3",), returns=returns)
    result = await client.call_tool("generate_music", {"prompt": "dreamy synth pop"})
    summary = result.structured_content["summary"]
    assert "Audial wrote these lyrics from the prompt" in summary
    assert WRITTEN_LYRICS in summary
    assert "run generate_music again with `lyrics`" in summary
    assert "Length: 61 s." in summary


@pytest.mark.anyio
async def test_music_with_the_users_lyrics_gets_only_its_length(client, settings, monkeypatch):
    fake_sdk(
        monkeypatch,
        "generate_music",
        produce=("a.mp3", "b.mp3"),
        returns={"execution": {"exeId": "-P3b"}, "metadata": {"audio_seconds": [30.2, 29.6]}},
    )
    result = await client.call_tool(
        "generate_music", {"prompt": "lofi", "lyrics": "[Verse]\nmine", "batch_size": 2}
    )
    summary = result.structured_content["summary"]
    assert "wrote these lyrics" not in summary
    assert "Lengths: 30 s, 30 s." in summary


@pytest.mark.anyio
async def test_music_tool_says_what_leaving_out_lyrics_does(client):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    props = tools["generate_music"].input_schema["properties"]
    assert "Audial writes lyrics from the prompt" in props["lyrics"]["description"]
    assert "instrumental=true" in props["lyrics"]["description"]
    assert "Omit for instrumental" not in props["lyrics"]["description"]
    assert "360" in props["audio_duration"]["description"]
    assert "600" not in props["audio_duration"]["description"]
    assert "show them to the user" in tools["generate_music"].description


@pytest.mark.anyio
async def test_a_free_run_song_is_called_a_preview(client, settings, monkeypatch):
    """The API marks a song made on the free runs (`freePreview` on its execution record)."""
    fake_sdk(
        monkeypatch,
        "generate_music",
        produce=("song.mp3",),
        returns={
            "execution": {"exeId": "-P3c", "freePreview": {"seconds": 30}},
            "metadata": {"audio_seconds": [30.0]},
        },
    )
    result = await client.call_tool("generate_music", {"prompt": "lofi", "batch_size": 3})
    summary = result.structured_content["summary"]
    assert (
        "This song is a 30-second free preview: full-length songs and batches need an Audial "
        "plan. Length: 30 s." in summary
    )


@pytest.mark.anyio
async def test_a_paid_song_is_not_called_a_preview(client, settings, monkeypatch):
    fake_sdk(
        monkeypatch,
        "generate_music",
        produce=("song.mp3",),
        returns={"execution": {"exeId": "-P3d"}, "metadata": {"audio_seconds": [92.0]}},
    )
    result = await client.call_tool("generate_music", {"prompt": "lofi"})
    assert "preview" not in result.structured_content["summary"]


@pytest.mark.anyio
async def test_song_and_text2vox_descriptions_state_their_credits(client):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    music = " ".join(tools["generate_music"].description.split())
    assert "Each song uses 2 credits (batch_size 3 uses 6); understand uses 1." in music
    assert "one song of up to 30 seconds" in music and "counts as one run" not in music
    props = tools["generate_music"].input_schema["properties"]
    assert "each 2 credits" in props["batch_size"]["description"]
    assert "on free runs, 30" in props["audio_duration"]["description"]
    vox = " ".join(tools["text2vox"].description.split())
    assert "uses 2 credits" in vox and "up to 30 seconds on an account's free runs" in vox
    assert "generate_music 2 a song, text2vox 2, mashup and add_vocals 4" in (
        server_mod.INSTRUCTIONS
    )


@pytest.mark.anyio
async def test_a_weak_preset_with_no_warning_still_gets_the_advice(client, wav, monkeypatch):
    fake_sdk(
        monkeypatch,
        "sound2serum",
        produce=("preset.bin",),
        returns={"scores": {"huang_similarity": 0.9787, "at_threshold": False, "threshold": 0.98}},
    )
    result = await client.call_tool("sound2serum", {"file_path": str(wav)})
    summary = result.structured_content["summary"]
    assert "scored 0.979 against a 0.980 match target" in summary
    assert "trim the input to a single note" in summary


@pytest.mark.anyio
async def test_a_good_preset_stays_quiet(client, wav, monkeypatch):
    fake_sdk(
        monkeypatch,
        "sound2vital",
        produce=("preset.vital",),
        returns={"scores": {"huang_similarity": 0.99, "at_threshold": True, "threshold": 0.98}},
    )
    result = await client.call_tool("sound2vital", {"file_path": str(wav)})
    assert "match target" not in result.structured_content["summary"]


@pytest.mark.anyio
async def test_other_tools_get_no_resynthesis_advice(client, wav, monkeypatch):
    fake_sdk(monkeypatch, "master", produce=("m.wav",), returns={"scores": {"at_threshold": False}})
    result = await client.call_tool("master", {"file_path": str(wav), "reference_file": str(wav)})
    assert "match target" not in result.structured_content["summary"]


@pytest.mark.anyio
async def test_resynthesis_tools_rule_out_loops_for_the_model(client):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    for name in ("sound2vital", "sound2serum"):
        description = tools[name].input_schema["properties"]["file_path"]["description"]
        assert "Not a loop" in description and "trim it to one note" in description
        assert "Not for loops" in tools[name].description


@pytest.mark.anyio
async def test_segment_says_how_a_loop_gets_its_tempo(client):
    """The SDK's wording (audial.segment): assumed from the length, else the measured tempo."""
    tools = {t.name: t for t in (await client.list_tools()).tools}
    description = " ".join(tools["segment"].description.split())
    assert (
        "Its tempo is assumed from the clip's length as a whole number of bars (1, 2, 4, 8 or 16). "
        "If no whole-bar tempo lines up, for example an excerpt not cut on the bar, the measured "
        "tempo is used."
    ) in description
    assert 'structure "loop"' in description and "mode_source" not in description


@pytest.mark.anyio
async def test_generate_samples_offers_drum_loops_from_a_loop(client):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    description = " ".join(tools["generate_samples"].description.split())
    assert "short loop" in description and "drum_loops/" in description


def test_every_release_file_names_the_same_version():
    root = Path(__file__).resolve().parent.parent
    version = re.search(r'^version = "(.+)"', (root / "pyproject.toml").read_text(), re.M)[1]
    bundle = (root / "bundle" / "pyproject.toml").read_text()
    server_json = json.loads((root / "server.json").read_text())
    assert audial_mcp.__version__ == version
    assert server_json["version"] == version
    assert server_json["packages"][0]["version"] == version
    assert json.loads((root / "bundle" / "manifest.json").read_text())["version"] == version
    assert f'version = "{version}"' in bundle
    assert f'dependencies = ["audial-mcp=={version}"]' in bundle


def test_the_sdk_floor_has_every_function_the_tools_call():
    """audial.affiliate_* arrived in audial-sdk 2.4.0: an older SDK would install and then fail at
    the first affiliate call."""
    root = Path(__file__).resolve().parent.parent
    pyproject = (root / "pyproject.toml").read_text()
    floor = re.search(r'"audial-sdk>=(\d+)\.(\d+)\.(\d+)"', pyproject)
    assert floor, "pyproject.toml has no audial-sdk>=X.Y.Z requirement"
    assert tuple(int(part) for part in floor.groups()) >= (2, 4, 0)


@pytest.mark.anyio
async def test_manifest_matches_server(client):
    """The bundle lists every registered tool, each with its description's first line."""
    root = Path(__file__).resolve().parent.parent
    manifest = json.loads((root / "bundle" / "manifest.json").read_text())
    registered = {t.name: t.description for t in (await client.list_tools()).tools}
    assert [t["name"] for t in manifest["tools"]] == list(registered)
    for entry in manifest["tools"]:
        assert entry["description"] == registered[entry["name"]].splitlines()[0], entry["name"]


@pytest.mark.anyio
async def test_tag_audio_description(client):
    tool = next(t for t in (await client.list_tools()).tools if t.name == "tag_audio")
    assert tool.description.splitlines()[0] == (
        "Tag a track: genres, instruments and moods for the mix and each part, "
        "plus a written description."
    )
    assert "---" not in tool.description


def test_the_registry_description_fits():
    root = Path(__file__).resolve().parent.parent
    assert len(json.loads((root / "server.json").read_text())["description"]) <= 100


@pytest.mark.anyio
async def test_every_tool_documents_its_parameters(client):
    for tool in (await client.list_tools()).tools:
        assert tool.description, f"{tool.name} has no description"
        for name, prop in tool.input_schema.get("properties", {}).items():
            assert prop.get("description"), f"{tool.name}.{name} has no description"


@pytest.mark.anyio
@pytest.mark.parametrize("escape", ["..", "../x", "/etc", "stem_split/../..", "sub\\dir"])
async def test_list_results_refuses_to_leave_the_results_directory(
    client, settings, wav, monkeypatch, escape
):
    fake_sdk(monkeypatch, "analyze", produce=("analysis.json",))
    await client.call_tool("analyze", {"file_path": str(wav)})
    # A sibling of the results dir that a traversal would otherwise reach.
    outside = settings.results_dir.parent / "secrets"
    (outside / "job").mkdir(parents=True)
    (outside / "job" / "private.key").write_bytes(b"0")

    result = await client.call_tool("list_results", {"tool": escape})
    assert result.is_error
    text = result.content[0].text
    assert "tool name" in text or "results directory" in text
    assert "private.key" not in text and "secrets" not in text
    assert result.structured_content is None


@pytest.mark.anyio
async def test_metadata_never_carries_credentials(client, settings, wav, monkeypatch):
    fake_sdk(
        monkeypatch,
        "analyze",
        produce=("analysis.json",),
        returns={
            "execution": {
                "exeId": "-P2h",
                "userId": "u1",
                "api_key": "k1",
                "generation_metadata": {"bpm": 96, "userId": "u1"},
                "attempts": [{"userId": "u1", "state": "completed"}],
            }
        },
    )
    result = await client.call_tool("analyze", {"file_path": str(wav)})
    blob = json.dumps(result.structured_content)
    assert "userId" not in blob and "api_key" not in blob and "u1" not in blob and "k1" not in blob
    metadata = result.structured_content["metadata"]
    assert metadata["execution"]["generation_metadata"]["bpm"] == 96
    assert metadata["execution"]["attempts"][0]["state"] == "completed"
    assert result.structured_content["execution_id"] == "-P2h"


@pytest.mark.anyio
async def test_a_failed_job_leaves_no_empty_folder(client, settings, wav, monkeypatch):
    def boom(*args, **kwargs):
        raise AudialError("the service refused the upload")

    monkeypatch.setattr(server_mod.audial, "master", boom)
    result = await client.call_tool("master", {"file_path": str(wav), "reference_file": str(wav)})
    assert result.is_error and "refused the upload" in result.content[0].text
    assert list((settings.results_dir / "master").glob("*")) == []

    listed = await client.call_tool("list_results", {"tool": "master"})
    assert listed.structured_content["result"] == []


@pytest.mark.anyio
async def test_a_failed_job_leaves_no_empty_tool_folder(client, settings, wav, monkeypatch):
    def boom(*args, **kwargs):
        raise AudialError("the service refused the upload")

    monkeypatch.setattr(server_mod.audial, "master", boom)
    settings.results_dir.mkdir(parents=True, exist_ok=True)
    await client.call_tool("master", {"file_path": str(wav), "reference_file": str(wav)})
    # Not just the job folder: the `master/` folder it was created under goes too.
    assert not (settings.results_dir / "master").exists()
    assert settings.results_dir.exists()


@pytest.mark.anyio
async def test_a_failed_job_keeps_a_tool_folder_that_still_has_results(
    client, settings, wav, monkeypatch
):
    fake_sdk(monkeypatch, "master", produce=("mastered.wav",))
    await client.call_tool("master", {"file_path": str(wav), "reference_file": str(wav)})

    def boom(*args, **kwargs):
        raise AudialError("the service refused the upload")

    monkeypatch.setattr(server_mod.audial, "master", boom)
    await client.call_tool("master", {"file_path": str(wav), "reference_file": str(wav)})
    kept = list((settings.results_dir / "master").iterdir())
    assert len(kept) == 1 and (kept[0] / "mastered.wav").is_file()


@pytest.mark.anyio
async def test_credentials_are_redacted_by_value_from_metadata(client, settings, wav, monkeypatch):
    """Redaction cannot rely on key names alone: the service picks its own."""
    fake_sdk(
        monkeypatch,
        "analyze",
        produce=("analysis.json",),
        returns={
            "execution": {
                "exeId": "-P2h",
                "owner": "u1",
                "notes": ["submitted by u1 with key k1"],
                "nested": {"whoever": "k1"},
            }
        },
    )
    result = await client.call_tool("analyze", {"file_path": str(wav)})
    blob = json.dumps(result.structured_content)
    assert "u1" not in blob and "k1" not in blob, blob
    metadata = result.structured_content["metadata"]
    assert metadata["execution"]["owner"] == "<redacted>"
    assert metadata["execution"]["nested"]["whoever"] == "<redacted>"
    assert "<redacted>" in metadata["execution"]["notes"][0]


@pytest.mark.anyio
async def test_credentials_are_redacted_from_tool_error_text(client, settings, wav, monkeypatch):
    def boom(*args, **kwargs):
        raise AudialError("rejected request for user u1 (key k1)")

    monkeypatch.setattr(server_mod.audial, "analyze", boom)
    result = await client.call_tool("analyze", {"file_path": str(wav)})
    text = result.content[0].text
    assert result.is_error
    assert "u1" not in text and "k1" not in text, text
    assert "rejected request for user <redacted>" in text


@pytest.mark.anyio
async def test_a_startup_config_error_is_returned_by_every_tool(client, settings, wav, monkeypatch):
    monkeypatch.setattr(
        server_mod, "_startup_error", ConfigError("AUDIAL_JOB_TIMEOUT_S must be a positive integer")
    )
    for name, args in (("analyze", {"file_path": str(wav)}), ("list_results", {})):
        result = await client.call_tool(name, args)
        assert result.is_error, name
        assert "AUDIAL_JOB_TIMEOUT_S" in result.content[0].text, name


def test_a_bad_timeout_does_not_crash_the_import(tmp_path):
    """Importing the server with a malformed setting must not raise a traceback at import.

    `_settings` is read at module scope, before `main()` has configured logging, so a raised
    ConfigError would reach the client as an opaque "server failed to start".
    """
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import audial_mcp.server as s;"
            "print(s._startup_error);"
            "print(s._settings.job_timeout_s, s._settings.user_id)",
        ],
        env={**os.environ, "AUDIAL_JOB_TIMEOUT_S": "soon", "AUDIAL_USER_ID": "u1"},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "AUDIAL_JOB_TIMEOUT_S" in proc.stdout
    assert "900 u1" in proc.stdout


SDK_TOOL_ARGS = {
    "stem_split": {"file_path": "{wav}", "stems": ["vocals"], "target_bpm": 90},
    "analyze": {"file_path": "{wav}"},
    "master": {"file_path": "{wav}", "reference_file": "{wav}"},
    "generate_samples": {"file_path": "{wav}", "components": ["drums"]},
    "generate_midi": {"file_path": "{wav}", "bpm": 120},
    "generate_music": {"prompt": "upbeat country shuffle", "audio_duration": 30, "seed": 7},
    "sound2vital": {"file_path": "{wav}"},
    "sound2serum": {"file_path": "{wav}"},
    "text2vox": {"reference_file": "{wav}", "lyrics": "la la", "midi_file": "{mid}", "seed": 3},
    "mashup": {"song_a_file": "{wav}", "song_b_file": "{wav}", "ableton_project": True},
    "add_vocals": {
        "beat": "{wav}",
        "lyrics": "la la",
        "style": "warm soul",
        "vocal_language": "es",
        "audio_format": "wav",
    },
    "vox2vox": {
        "source_file": "{wav}",
        "reference_file": "{wav}",
        "consent": True,
        "mode": "speech",
        "pitch": -12,
        "quality": "high",
        "seed": 7,
        "separate": True,
    },
}


@pytest.mark.anyio
async def test_tool_kwargs_bind_to_the_real_sdk_signatures(client, tmp_path, wav, monkeypatch):
    """Every kwarg a tool passes must be accepted by the SDK function it calls.

    The tools are exercised against a fake SDK, so a renamed or dropped SDK parameter would
    otherwise go unnoticed until a real call failed. Here the recorded kwargs are bound
    against the *real* function's signature (bound, never called).
    """
    mid = tmp_path / "melody.mid"
    mid.write_bytes(b"0")
    substitutions = {"{wav}": str(wav), "{mid}": str(mid)}

    for name, template in SDK_TOOL_ARGS.items():
        real = getattr(audial, name)
        assert callable(real), f"audial.{name} is missing"
        calls = fake_sdk(monkeypatch, name, produce=("out.wav",))
        args = {
            k: substitutions.get(v, v) if isinstance(v, str) else v for k, v in template.items()
        }
        result = await client.call_tool(name, args)
        assert not result.is_error, f"{name}: {result.content[0].text}"
        _, kwargs = calls[0]
        inspect.signature(real).bind(**kwargs)


def _sdk_version() -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", audial.__version__)[:3])


# The calls that need audial-sdk 1.6: the analysis and the add-ons on it. Each entry is the tool,
# its arguments and the SDK functions it calls, in order.
SDK_16_TOOL_CALLS = [
    ("segment", {"file_path": "{wav}", "genre": "House", "edm": True}, ["segment"]),
    ("segment", {"file_path": "{wav}", "features": ["energy", "tags"]}, ["segment"]),
    ("generate_samples", {"analysis_id": "-Pa1", "components": ["drums"]}, ["generate_samples"]),
    ("audio_features", {"analysis_id": "-Pa1"}, ["audio_features"]),
    ("tag_audio", {"analysis_id": "-Pa1"}, ["tags"]),
    ("get_lyrics", {"file_path": "{wav}"}, ["segment", "lyrics"]),
]


@pytest.mark.anyio
@pytest.mark.skipif(_sdk_version() < (1, 6), reason="needs audial-sdk 1.6.0 installed")
@pytest.mark.parametrize("tool,template,sdk_names", SDK_16_TOOL_CALLS)
async def test_analysis_kwargs_bind_to_the_real_sdk_signatures(
    client, wav, monkeypatch, tool, template, sdk_names
):
    """As above, for the tools built on SDK 1.6's analysis functions."""
    real = {name: getattr(audial, name) for name in sdk_names}
    calls: dict[str, dict] = {}

    def recorder(name):
        def fn(**kwargs):
            calls[name] = kwargs
            if "results_folder" in kwargs:
                (Path(kwargs["results_folder"]) / f"{name}.json").write_bytes(b"{}")
            return {"analysis_id": "-Pa1", "lines": []}

        return fn

    for name in sdk_names:
        monkeypatch.setattr(server_mod.audial, name, recorder(name), raising=False)
    args = {k: str(wav) if v == "{wav}" else v for k, v in template.items()}
    result = await client.call_tool(tool, args)
    assert not result.is_error, result.content[0].text
    assert list(calls) == sdk_names
    for name, kwargs in calls.items():
        assert callable(real[name]), f"audial.{name} is not a function"
        inspect.signature(real[name]).bind(**kwargs)


# ---------------------------------------------------------------------------
# text2vox: per-note lyrics
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_text2vox_describes_the_per_note_hold_grammar(client):
    """The model has to be able to write a per-note string without guessing."""
    described = {t.name: t for t in (await client.list_tools()).tools}
    schema = described["text2vox"].input_schema["properties"]

    mode = schema["lyrics_mode"]["description"]
    assert "per_note" in mode and "one token per MIDI" in mode
    # Every accepted spelling of a hold, and what a hold means.
    assert "hold" in mode.lower()
    assert "'-'" in mode and "'+'" in mode and "empty token" in mode
    assert "amazing|-|-|grace" in mode
    # The two rules, and the absence of a rest token.
    assert "no rest token" in mode
    assert "count" in mode and "first token" in mode
    assert "amazing|-|-|grace" in schema["lyrics"]["description"]


@pytest.mark.anyio
async def test_unsingable_per_note_lyrics_come_back_with_the_position(
    client, settings, tmp_path, monkeypatch
):
    """The SDK refuses these before uploading; the tool must relay message and position."""
    ref = tmp_path / "voice.wav"
    ref.write_bytes(b"0")
    mid = tmp_path / "melody.mid"
    mid.write_bytes(b"0")

    def boom(*args, **kwargs):
        raise AudialValidationError("note 1 has no syllable; the first note needs one", position=1)

    monkeypatch.setattr(server_mod.audial, "text2vox", boom)

    result = await client.call_tool(
        "text2vox",
        {
            "reference_file": str(ref),
            "lyrics": "-|grace",
            "midi_file": str(mid),
            "lyrics_mode": "per_note",
        },
    )
    assert result.is_error
    text = result.content[0].text
    assert "note 1 has no syllable; the first note needs one" in text
    assert "position 1" in text


@pytest.mark.anyio
async def test_the_apis_lyrics_invalid_response_reaches_the_model(
    client, settings, tmp_path, monkeypatch
):
    """The token-count rule needs the MIDI, so it is the API's; it looks the same here."""
    ref = tmp_path / "voice.wav"
    ref.write_bytes(b"0")
    mid = tmp_path / "melody.mid"
    mid.write_bytes(b"0")

    def boom(*args, **kwargs):
        raise AudialValidationError(
            "9 tokens for 10 notes; the first unmatched note starts at 2.4 s", position=10
        )

    monkeypatch.setattr(server_mod.audial, "text2vox", boom)

    result = await client.call_tool(
        "text2vox",
        {
            "reference_file": str(ref),
            "lyrics": "a|ma|zing|grace|-|how|sweet|the|sound",
            "midi_file": str(mid),
            "lyrics_mode": "per_note",
        },
    )
    assert result.is_error
    assert "9 tokens for 10 notes" in result.content[0].text
    assert "position 10" in result.content[0].text


@pytest.mark.anyio
async def test_per_note_lyrics_are_passed_through_unchanged(
    client, settings, tmp_path, monkeypatch
):
    ref = tmp_path / "voice.wav"
    ref.write_bytes(b"0")
    mid = tmp_path / "melody.mid"
    mid.write_bytes(b"0")
    calls = fake_sdk(monkeypatch, "text2vox", produce=("song.wav",))

    result = await client.call_tool(
        "text2vox",
        {
            "reference_file": str(ref),
            "lyrics": "amazing|-|-|grace|-|how|sweet|the|sound",
            "midi_file": str(mid),
            "lyrics_mode": "per_note",
        },
    )
    assert not result.is_error, result.content[0].text
    assert calls[0][1]["lyrics"] == "amazing|-|-|grace|-|how|sweet|the|sound"
    assert calls[0][1]["lyrics_mode"] == "per_note"


# ---------------------------------------------------------------------------
# vox2vox: a recording in another voice
# ---------------------------------------------------------------------------

CONSENT_SENTENCE = "This is my voice, or I have permission from the person whose voice it is."
MCP_CONSENT_REFUSAL = (
    f'Vocal to Vocal needs consent: set consent: true to confirm "{CONSENT_SENTENCE}"'
)


@pytest.fixture
def take(tmp_path):
    f = tmp_path / "My Take.wav"
    f.write_bytes(b"RIFF")
    return f


@pytest.fixture
def voice(tmp_path):
    f = tmp_path / "voice.wav"
    f.write_bytes(b"RIFF")
    return f


@pytest.mark.anyio
async def test_vox2vox_passes_every_option_to_the_sdk(client, settings, take, voice, monkeypatch):
    calls = fake_sdk(monkeypatch, "vox2vox", produce=("vox.wav", "mix.wav"))
    result = await client.call_tool(
        "vox2vox",
        {
            "source_file": str(take),
            "reference_file": str(voice),
            "consent": True,
            "mode": "speech",
            "pitch": -12,
            "quality": "high",
            "seed": 7,
            "separate": True,
        },
    )
    assert not result.is_error, result.content[0].text
    data = result.structured_content
    assert data["tool"] == "vox2vox"
    # The job folder is named after the recording, not the voice.
    assert Path(data["output_dir"]).parent == settings.results_dir / "vox2vox"
    assert Path(data["output_dir"]).name.endswith("_My_Take")
    assert sorted(f["name"] for f in data["files"]) == ["mix.wav", "vox.wav"]
    (_, kwargs) = calls[0]
    assert kwargs["source_file"] == str(take.resolve())
    assert kwargs["reference_file"] == str(voice.resolve())
    assert kwargs["consent"] is True
    assert (kwargs["mode"], kwargs["pitch"], kwargs["quality"]) == ("speech", -12, "high")
    assert (kwargs["seed"], kwargs["separate"]) == (7, True)
    assert kwargs["results_folder"] == data["output_dir"]
    assert kwargs["max_wait"] == 5 + server_mod.SDK_WAIT_HEADROOM_S
    assert callable(kwargs["on_progress"])


@pytest.mark.anyio
async def test_vox2vox_defaults_are_the_contract_s(client, take, voice, monkeypatch):
    calls = fake_sdk(monkeypatch, "vox2vox", produce=("vox.wav",))
    result = await client.call_tool(
        "vox2vox", {"source_file": str(take), "reference_file": str(voice), "consent": True}
    )
    assert not result.is_error, result.content[0].text
    (_, kwargs) = calls[0]
    assert (kwargs["mode"], kwargs["pitch"], kwargs["quality"]) == ("singing", "auto", "standard")
    assert kwargs["seed"] is None and kwargs["separate"] is False


@pytest.mark.anyio
async def test_vox2vox_without_consent_runs_nothing_and_says_the_sentence(
    client, settings, take, voice, monkeypatch
):
    calls = fake_sdk(monkeypatch, "vox2vox", produce=("vox.wav",))
    result = await client.call_tool(
        "vox2vox", {"source_file": str(take), "reference_file": str(voice), "consent": False}
    )
    assert result.is_error
    assert result.content[0].text.endswith(MCP_CONSENT_REFUSAL)
    assert calls == []
    assert not (settings.results_dir / "vox2vox").exists()


@pytest.mark.anyio
async def test_vox2vox_requires_consent_in_its_schema(client):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    schema = tools["vox2vox"].input_schema
    assert set(schema["required"]) == {"source_file", "reference_file", "consent"}
    assert schema["properties"]["consent"]["type"] == "boolean"


def test_the_consent_sentence_is_the_sdk_s():
    from audial.api.constants import VOX2VOX_CONSENT_SENTENCE

    assert server_mod.VOX2VOX_CONSENT == VOX2VOX_CONSENT_SENTENCE == CONSENT_SENTENCE


@pytest.mark.anyio
@pytest.mark.parametrize("slot", ["source_file", "reference_file"])
async def test_vox2vox_refuses_midi_in_either_slot(
    client, take, voice, tmp_path, monkeypatch, slot
):
    mid = tmp_path / "melody.mid"
    mid.write_bytes(b"MThd")
    calls = fake_sdk(monkeypatch, "vox2vox", produce=("vox.wav",))
    args = {"source_file": str(take), "reference_file": str(voice), "consent": True, slot: str(mid)}
    result = await client.call_tool("vox2vox", args)
    assert result.is_error and calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "option",
    [
        {"pitch": 25},
        {"pitch": -25},
        {"pitch": "up"},
        {"pitch": 1.5},
        {"mode": "rap"},
        {"quality": "max"},
        {"seed": -1},
        {"seed": 2147483648},
    ],
)
async def test_vox2vox_refuses_options_outside_the_contract(
    client, take, voice, monkeypatch, option
):
    calls = fake_sdk(monkeypatch, "vox2vox", produce=("vox.wav",))
    args = {"source_file": str(take), "reference_file": str(voice), "consent": True, **option}
    result = await client.call_tool("vox2vox", args)
    assert result.is_error and calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("pitch", ["auto", 0, 12, -24, 24])
async def test_vox2vox_takes_auto_or_whole_semitones(client, take, voice, monkeypatch, pitch):
    calls = fake_sdk(monkeypatch, "vox2vox", produce=("vox.wav",))
    args = {"source_file": str(take), "reference_file": str(voice), "consent": True, "pitch": pitch}
    result = await client.call_tool("vox2vox", args)
    assert not result.is_error, result.content[0].text
    assert calls[0][1]["pitch"] == pitch


@pytest.mark.anyio
async def test_vox2vox_summary_names_the_files_and_relays_the_warnings(
    client, take, voice, monkeypatch
):
    warning = "The voice recording is longer than 15 s, so its clearest 15 s were used."
    fake_sdk(
        monkeypatch,
        "vox2vox",
        produce=("vox.wav", "mix.wav"),
        returns={
            "execution": {"exeId": "-PvX", "state": "completed"},
            "vocal": "/r/vox.wav",
            "mix": "/r/mix.wav",
            "metadata": {"pitch_shift_applied": -12, "warnings": [warning]},
            "pitch_shift_applied": -12,
            "warnings": [warning],
        },
    )
    result = await client.call_tool(
        "vox2vox",
        {"source_file": str(take), "reference_file": str(voice), "consent": True, "separate": True},
    )
    data = result.structured_content
    assert data["execution_id"] == "-PvX"
    summary = data["summary"]
    assert "vox.wav" in summary and "mix.wav" in summary
    assert "-12 semitones" in summary
    assert warning in summary
    assert data["metadata"]["warnings"] == [warning]


@pytest.mark.anyio
async def test_vox2vox_summary_without_separation_or_shift(client, take, voice, monkeypatch):
    fake_sdk(
        monkeypatch,
        "vox2vox",
        produce=("vox.wav",),
        returns={
            "execution": {"exeId": "-PvY", "state": "completed"},
            "vocal": "/r/vox.wav",
            "mix": None,
            "metadata": {"pitch_shift_applied": 0, "warnings": []},
            "pitch_shift_applied": 0,
            "warnings": [],
        },
    )
    result = await client.call_tool(
        "vox2vox", {"source_file": str(take), "reference_file": str(voice), "consent": True}
    )
    summary = result.structured_content["summary"]
    assert "vox.wav" in summary and "mix.wav" not in summary
    assert "semitone" not in summary


@pytest.mark.anyio
async def test_the_sdk_s_audio_refusal_reaches_the_model(client, take, voice, monkeypatch):
    def boom(*args, **kwargs):
        raise AudialError("The recording is too short: it needs at least 1 s. (AUDIO_INVALID)")

    monkeypatch.setattr(server_mod.audial, "vox2vox", boom)
    result = await client.call_tool(
        "vox2vox", {"source_file": str(take), "reference_file": str(voice), "consent": True}
    )
    assert result.is_error
    assert "too short" in result.content[0].text and "AUDIO_INVALID" in result.content[0].text


@pytest.mark.anyio
async def test_mashup_sends_both_songs_and_reports_tempo_keys_and_notes(
    client, tmp_path, wav, monkeypatch
):
    beat, vocal = tmp_path / "beat.wav", tmp_path / "vocal.wav"
    beat.write_bytes(wav.read_bytes())
    vocal.write_bytes(wav.read_bytes())
    returns = {
        "mashup_id": "-Pmx1",
        "execution": {"exeId": "-Pmx1", "mashupRun": {"plan": {"bars": {"A": list(range(500))}}}},
        "mashup": "x/mashup.mp3",
        "tempo": {"bpm": 101.87, "song_a_bpm": 101.87, "song_b_bpm": 130},
        "key": {"song_a": "Dmaj", "song_b": "Emaj", "match": "close", "song_b_semitones": -2},
        "duration_s": 59.999,
        "warnings": ["Song B's tempo is changed by 22%, so it may sound processed."],
        "ableton_project_error": "The Ableton project was refused: (ALS_NOT_AVAILABLE)",
    }
    calls = fake_sdk(
        monkeypatch, "mashup", produce=("mashup.mp3", "mashup_vocal.mp3"), returns=returns
    )

    result = await client.call_tool(
        "mashup", {"song_a_file": str(beat), "song_b_file": str(vocal), "ableton_project": True}
    )

    assert not result.is_error, result.content[0].text
    _, kwargs = calls[0]
    assert kwargs["song_a"] == str(beat.resolve()) and kwargs["song_b"] == str(vocal.resolve())
    assert kwargs["ableton_project"] is True and kwargs["format"] == "mp3"
    data = result.structured_content
    assert data["execution_id"] == "-Pmx1"
    # The run record (every bar of both songs) stays out of what the model reads.
    assert data["metadata"] == {
        "execution_id": "-Pmx1",
        "tempo": returns["tempo"],
        "key": returns["key"],
        "duration_s": 59.999,
        "warnings": returns["warnings"],
        "ableton_project_error": returns["ableton_project_error"],
    }
    summary = data["summary"]
    assert "It plays at 101.87 BPM (song A 101.87 BPM, song B 130 BPM)." in summary
    assert "Keys: song A Dmaj, song B Emaj, song B moved -2 semitones." in summary
    assert "may sound processed" in summary and "ALS_NOT_AVAILABLE" in summary
    assert sorted(f["name"] for f in data["files"]) == ["mashup.mp3", "mashup_vocal.mp3"]


@pytest.mark.anyio
async def test_mashup_refuses_a_song_that_is_not_there(client, tmp_path, wav, monkeypatch):
    calls = fake_sdk(monkeypatch, "mashup")
    result = await client.call_tool(
        "mashup", {"song_a_file": str(tmp_path / "missing.wav"), "song_b_file": str(wav)}
    )
    assert result.is_error and "audio file for song A" in result.content[0].text
    assert calls == []


# --- add_vocals: sing the user's lyrics over their own beat --------------------------------


@pytest.mark.anyio
async def test_add_vocals_calls_sdk_with_beat_lyrics_style(
    client, settings, tmp_path, wav, monkeypatch
):
    beat = tmp_path / "my beat.wav"
    beat.write_bytes(wav.read_bytes())
    returns = {
        "exe_id": "-Pav1",
        "mix": "x/my beat_with_vocals.wav",
        "vocal": "x/my beat_vocals.wav",
        "bpm": 92.5,
        "key": "Amin",
        "files_folder": "x",
    }
    calls = fake_sdk(
        monkeypatch,
        "add_vocals",
        produce=("my beat_with_vocals.wav", "my beat_vocals.wav"),
        returns=returns,
    )

    result = await client.call_tool(
        "add_vocals",
        {
            "beat": str(beat),
            "lyrics": "la la la",
            "style": "warm soul, female",
            "vocal_language": "es",
            "audio_format": "wav",
        },
    )

    assert not result.is_error, result.content[0].text
    args, kwargs = calls[0]
    assert args == ()
    assert kwargs["beat"] == str(beat.resolve()) and kwargs["lyrics"] == "la la la"
    assert kwargs["prompt"] == "warm soul, female" and "style" not in kwargs
    assert kwargs["vocal_language"] == "es" and kwargs["audio_format"] == "wav"
    assert kwargs["results_folder"] == result.structured_content["output_dir"]
    data = result.structured_content
    assert data["tool"] == "add_vocals" and data["execution_id"] == "-Pav1"
    assert Path(data["output_dir"]).parent == settings.results_dir / "add_vocals"
    assert sorted(f["name"] for f in data["files"]) == [
        "my beat_vocals.wav",
        "my beat_with_vocals.wav",
    ]
    summary = data["summary"]
    assert "my beat_with_vocals.wav" in summary and "my beat_vocals.wav" in summary
    assert "own track" in summary and "beat's position" in summary
    assert "92.5 BPM" in summary and "Amin" in summary
    # The local paths the SDK returns stay out of what the model reads.
    assert "x/my beat" not in json.dumps(data["metadata"])


@pytest.mark.anyio
async def test_add_vocals_defaults_and_empty_lyrics(client, tmp_path, wav, monkeypatch):
    calls = fake_sdk(monkeypatch, "add_vocals", produce=("b_with_vocals.mp3",))
    result = await client.call_tool("add_vocals", {"beat": str(wav), "lyrics": "oh"})
    assert not result.is_error
    kwargs = calls[0][1]
    assert kwargs["prompt"] is None and kwargs["vocal_language"] == "en"
    assert kwargs["audio_format"] == "mp3"
    refused = await client.call_tool("add_vocals", {"beat": str(wav), "lyrics": "   "})
    assert refused.is_error and "lyrics" in refused.content[0].text.lower()
    assert len(calls) == 1
    gone = await client.call_tool(
        "add_vocals", {"beat": str(tmp_path / "missing.wav"), "lyrics": "oh"}
    )
    assert gone.is_error and "beat" in gone.content[0].text
    assert len(calls) == 1


@pytest.mark.anyio
async def test_add_vocals_is_a_file_param_tool(client):
    assert "beat" in server_mod.FILE_PARAMS
    tools = {t.name: t for t in (await client.list_tools()).tools}
    tool = tools["add_vocals"]
    assert tool.title == "Add vocals to a beat"
    assert tool.description.splitlines()[0] == (
        "Sings the given lyrics over the user's own instrumental and returns the beat with "
        "vocals plus the vocal alone. Both are the beat's exact length and start with it, so "
        "they line up when placed together. The beat is not changed. Costs 4 credits. "
        "Takes several minutes. Needs lyrics."
    )
    props = tool.input_schema["properties"]
    assert set(props) == {"beat", "lyrics", "style", "vocal_language", "audio_format"}
    assert set(tool.input_schema["required"]) == {"beat", "lyrics"}
    assert props["audio_format"]["enum"] == ["mp3", "wav"]


@pytest.mark.anyio
async def test_add_vocals_beat_states_its_bounds_and_lyrics_are_never_written_unasked(client):
    tool = next(t for t in (await client.list_tools()).tools if t.name == "add_vocals")
    props = tool.input_schema["properties"]
    assert "30 s to 6 minutes" in props["beat"]["description"]
    assert "a few minutes" not in props["beat"]["description"]
    lyrics = props["lyrics"]["description"]
    assert "never invent" not in lyrics
    assert "only when the user asks" in lyrics and "show them" in lyrics


@pytest.mark.anyio
async def test_add_vocals_vocal_language_is_one_of_the_codes_the_api_takes(
    client, wav, monkeypatch
):
    tool = next(t for t in (await client.list_tools()).tools if t.name == "add_vocals")
    language = tool.input_schema["properties"]["vocal_language"]
    assert language["enum"] == [
        "en", "zh", "ja", "ko", "es", "fr", "de", "pt", "it", "ru", "ar", "hi", "unknown",
    ]  # fmt: skip
    assert language["default"] == "en"
    calls = fake_sdk(monkeypatch, "add_vocals", produce=("b_with_vocals.mp3",))
    refused = await client.call_tool(
        "add_vocals", {"beat": str(wav), "lyrics": "oh", "vocal_language": "xx"}
    )
    assert refused.is_error and calls == []


@pytest.mark.anyio
async def test_add_vocals_relays_the_sdks_warnings_in_the_summary(client, wav, monkeypatch):
    note = (
        "Audial read the beat at 120 BPM and the vocal at 99 BPM, so the vocal was not stretched."
    )
    returns = {
        "exe_id": "-Pav2",
        "mix": "x/b_with_vocals.mp3",
        "vocal": "x/b_vocals.mp3",
        "bpm": 120.0,
        "key": None,
        "warnings": [note],
        "files_folder": "x",
    }
    fake_sdk(
        monkeypatch, "add_vocals", produce=("b_with_vocals.mp3", "b_vocals.mp3"), returns=returns
    )

    result = await client.call_tool("add_vocals", {"beat": str(wav), "lyrics": "oh"})

    assert not result.is_error, result.content[0].text
    data = result.structured_content
    assert note in data["summary"]
    assert "line up" not in data["summary"]
    assert data["metadata"]["warnings"] == [note]


@pytest.mark.anyio
async def test_add_vocals_without_warnings_says_the_vocal_lines_up(client, wav, monkeypatch):
    returns = {
        "exe_id": "-Pav3",
        "mix": "x/b_with_vocals.mp3",
        "vocal": "x/b_vocals.mp3",
        "warnings": [],
    }
    fake_sdk(
        monkeypatch, "add_vocals", produce=("b_with_vocals.mp3", "b_vocals.mp3"), returns=returns
    )

    result = await client.call_tool("add_vocals", {"beat": str(wav), "lyrics": "oh"})

    summary = result.structured_content["summary"]
    assert "line up" in summary and "Notes" not in summary
