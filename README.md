# audial-mcp

[![AllMCPs Verified](https://allmcps.com/api/badge/audial)](https://allmcps.com/mcp/audial?verify=655ada1a-49b7-4930-9ec2-2e5ed7eaa6c6)

Powered by [Audial](https://audialmusic.ai?utm_source=github&utm_medium=readme&utm_campaign=mcp) — run Audial's hosted audio tools from any MCP
client: split stems, analyze audio, find a song's sections, tempo and bars and add audio
features, tags or timed lyrics to that analysis, master tracks, build sample packs, convert
audio to MIDI, generate music, turn a one-shot into an editable Audial Synth or Serum 2
preset, sing lyrics in a reference voice, and change the voice of a recording (Vocal to Vocal). See the [API reference](https://audialmusic.ai/resources/api-reference?utm_source=github&utm_medium=readme&utm_campaign=mcp)
for details on what each tool calls.

mcp-name: io.github.AudialAI/audial-mcp

## Install

You need an Audial account (https://audialmusic.ai?utm_source=github&utm_medium=readme&utm_campaign=mcp) and
[`uv`](https://docs.astral.sh/uv/getting-started/installation/). There is no API key to copy:
the first time a tool runs, a sign-in page opens in your browser. Approve it and the tool
carries on.

**Claude Code**

```bash
claude mcp add audial -e AUDIAL_RESULTS_DIR=~/Audial -- uvx audial-mcp
```

**Claude Desktop, one click**

Download `audial-mcp-<version>.mcpb` from the [latest release](https://github.com/AudialAI/audial-mcp/releases/latest) and double-click it. Claude Desktop fetches what it needs, so there is nothing else to install or configure.

**Claude Desktop / Cursor / any client with a JSON config**

```json
{
  "mcpServers": {
    "audial": {
      "command": "uvx",
      "args": ["audial-mcp"],
      "env": {
        "AUDIAL_RESULTS_DIR": "~/Audial"
      }
    }
  }
}
```

### Signing in

The sign-in is saved on your computer (`~/.audial/credentials.json`, readable only by you) and
shared with the `audial` command line and Python SDK, so `audial login` in a terminal signs
the MCP server in too. If you have not approved within two minutes the tool returns the
sign-in link instead; approve it and ask again. The `account`, `sign_in` and `sign_out` tools
show and change who is signed in, and each connected computer is listed, and can be
disconnected, under Apps & API Keys in your profile at audialmusic.ai.

On a server or in CI, where nobody can sign in, set `AUDIAL_API_KEY` to a key created on that
page. A key set this way takes priority over a saved sign-in.

## Tools

| Tool | What it does |
|---|---|
| `stem_split` | Split a track into vocals, drums, bass, other (optionally retime / rekey) |
| `analyze` | BPM, key and other characteristics |
| `segment` | Song sections, tempo, bars and key from the mix, in about half a minute; returns an `analysis_id` |
| `audio_features` | Energy, danceability and loudness for the song and each section, plus the key, mode and tatum |
| `tag_audio` | Genres, instruments and moods for the mix and each part, plus a written description |
| `get_lyrics` | Lyrics as timed lines, and when the vocal starts (word timings in the saved file) |
| `master` | Mastering, matched to a reference track |
| `generate_samples` | Sample pack from an analysis, or from a file in one call |
| `generate_midi` | Audio to MIDI |
| `generate_music` | Text to music, covers, remixes, lego and understand with the Audial music model (2 credits a song) |
| `sound2vital` | One isolated sound → editable Audial Synth (Vital) preset. Not for loops or melodies |
| `sound2serum` | One isolated sound → editable Xfer Serum 2 (.SerumPreset) preset. Not for loops or melodies |
| `text2vox` | Lyrics + reference voice → sung vocal and MIDI (2 credits) |
| `mashup` | Two songs → one: song A's beat under song B's vocal, beatmatched and in key, optionally with an Ableton Live project |
| `add_vocals` | Your instrumental (30 s to 6 min) + lyrics (+ a style) → the beat with vocals sung over it, and the vocal alone, both exactly the beat's length and starting with it; any notes on the result come in the summary (4 credits, several minutes) |
| `vox2vox` | Your recording + a voice → the same performance in that voice (Vocal to Vocal); asks for the user's consent first |
| `pipeline_status` | Look up a pipeline by id: its state, each step, and the outputs so far |
| `service_status` | Which tools have a worker awake right now, and what a cold start will cost |
| `usage` | This month's API usage: plan, limit, calls used and left, reset time |
| `affiliate_terms` | The affiliate program's current terms: version, plain summary, link |
| `affiliate_status` | Whether the account is an affiliate: code, link, payout setup, earnings |
| `affiliate_join` | Join the affiliate program. The agent must show the terms from `affiliate_terms` and get the person's yes first; it then passes `accept_terms` and the `terms_version` that `affiliate_terms` returned. Nothing is sent without both |
| `affiliate_payout_link` | Stripe's payout setup link, to finish payout setup or to manage payouts. The person opens it themselves. `country` is required the first time (only `US` for now) |
| `affiliate_leave` | Leave the affiliate program. The code turns off at once; what was already earned is paid after its hold |
| `list_results` | Browse previous results in your results folder |

## Analysis and add-ons

`segment` analyses the mix in about half a minute: no stems needed. It returns the analysis in
Audial's analysis format 5 (`metadata.analysis`, the same object the website's JSON button
saves): the BPM, time signature, key and Camelot key, the sections (label, start, end, first bar,
bar count and drum fills), the lead-in before bar 1 and a tempo map, plus an `analysis_id`.
Every time is in seconds. Beats and bars aren't listed one by one: `grid` describes them --
where each constant-tempo piece starts, its BPM, and its bar and beat. Every beat time is
`start + k × 60 / bpm`. Most tracks have one piece.

Pass the `analysis_id` to `audio_features`, `tag_audio`, `get_lyrics` or `generate_samples` to
add that result to the analysis, whenever you like. Nothing is uploaded again. Each of them also
takes a `file_path` instead, and then runs `segment` on it first.

- Audio features need nothing more, so they can run straight after the analysis. They return
  `key`, `camelot`, `features` (energy, danceability, loudness_lufs, mode, mode_confidence,
  tatum) and each section's energy, danceability and loudness.
- `tag_audio` returns `genres`, `instruments`, `moods`, `stems` (each part's instruments and
  moods, or `{"silent": true}`) and `description`; `get_lyrics` returns `vocal_start` and
  timed `lines`. These are the same blocks the analysis holds once each add-on has run.
- Tags, lyrics and the sample pack read the track's stems. Audial makes them automatically
  after each analysis, so right after a new one these tools wait a few minutes for them.
- If a tool analysed a file and the next step failed or timed out, the error gives the new
  `analysis_id`: call the tool again with it, rather than with the file.

A song from `generate_music` uses 2 credits (a batch of 3 uses 6; `understand`, which makes
no audio, uses 1). `text2vox` uses 2 credits a render. A `mashup` or `add_vocals` uses 4.
Every other job uses 1, and the BPM and key check (`analyze`) is free. Each add-on on an
analysis (features, tags, lyrics, a sample pack) uses 1 too. A call refused before the job
starts does not count.

On an account's free runs, an analysis and everything added to it count once, and a song or a
`text2vox` render counts as one run. A song is a 30-second preview: one song, at most 30
seconds long, and a remix section must start in the first 30 seconds (the summary says when a
song is a preview). `text2vox` sings up to 30 seconds of melody; a longer melody is refused
before anything runs, with the API's message saying what to change.

`generate_samples` on a file runs as an Audial *pipeline*: it prepares the track (analysis and
stems together), then builds the pack, as one job. Each step is reported as it starts and
finishes ("prepare completed in 41 s; sample-pack running"). The pipeline id comes back as the
result's `execution_id` -- pass it to `pipeline_status` to check on a job whose call timed out.
`segment` with `features` (kept for older integrations) is a pipeline as well.

## Per-note lyrics

`text2vox` lines lyrics up with a melody. `lyrics_mode="per_note"` is the mode that gives
exact control: the lyrics are pipe-delimited, one token per MIDI note, and a **hold** keeps
the previous syllable going through the next note.

| Token | Meaning |
|---|---|
| `grace` | Sung on this note |
| `-` | Hold: continue the previous syllable through this note (the documented form) |
| `+` | Hold as well |
| *empty* | Hold as well -- what a double pipe produces |

```
amazing|-|-|grace|-|how|sweet|the|sound
```

That sings "amazing" across notes 1-3 and "grace" across notes 4-5, and needs a MIDI file
with exactly nine notes. There is no rest token: a note that should be silent should not be
in the MIDI. The token count must equal the note count, and the first token must be a
syllable -- a lyric string that breaks either rule comes back as a tool error naming the
note it is about ("note 1 has no syllable; the first note needs one (position 1)"), before
anything is uploaded.

text2vox sings one note at a time: the MIDI must be a single melody line, not chords or
harmony. Two notes that start together (a chord), or a note that starts more than 50 ms
before the previous one ends, is refused before anything runs, naming the note number and
its time (`MELODY_INVALID`, or `LYRICS_INVALID` with `per_note`). Overlaps of 50 ms or less
are trimmed automatically. With `per_note`, a note with no length (usually one stacked on
another note of the same pitch) or a note that never ends is refused too. Nothing is
charged for a refused file.

## Vocal to Vocal: a recording in another voice

`vox2vox` takes the user's recording (`source_file`, sung or spoken, 1 s to 5 min) and a
recording of the voice to use (`reference_file`, at least 3 s; of a longer one the clearest
15 s are used) and returns the same performance in that voice: the words, timing, phrasing and
melody stay, only the voice changes.

- **Consent, every run.** The voice must be the user's own, or used with its owner's
  permission. The tool needs `consent: true`, and its description tells the assistant to ask
  the user to confirm "This is my voice, or I have permission from the person whose voice it
  is." first. Without it nothing is uploaded and the tool answers: `Vocal to Vocal needs consent: set
  consent: true to confirm "This is my voice, or I have permission from the person whose voice
  it is."`
- **Music behind the voice.** A dry vocal works best. For a recording with music in it, set
  `separate: true`: Audial separates the vocal first, converts it, and also returns `mix.wav`,
  the converted vocal over the original music.
- **Pitch.** `pitch: "auto"` (the default) moves a sung recording by whole octaves only, so it
  sits in the voice's range and stays in key with its music; a number from -24 to 24 shifts it
  by that many semitones and changes the key. With `mode: "speech"`, `auto` follows the voice's
  own pitch.
- **Results.** `vox.wav` (44.1 kHz, the same length and start as the vocal it came from), plus
  `mix.wav` when separated. The summary says how far the pitch was moved and passes on
  Audial's warnings. `quality` (`fast`, `standard`, `high`) trades speed for detail; `seed`
  repeats a take, and a new seed gives a new one.
- A recording that is too short, too long, silent or unreadable is refused before any
  processing (`AUDIO_INVALID`), as is a MIDI file in either slot. One run per conversion,
  separation included.

## Cold starts

Audial's workers scale to zero, so the first job after an idle period spends extra time
starting one and loading the model -- a few minutes on a GPU tool; every job after it is fast.
The analysis and each add-on (`audio_features`, `tag_audio`, `get_lyrics`) run on workers of
their own, so the first add-on after a quiet spell can start up for a minute or more even when
`segment` was quick. Audial reports that phase on the job it is already polling, and every
tool here relays it as a progress notification and a log line:

```
Warming up the machine — the first request takes a few minutes longer than usual
(about 3 min); every run after this is faster
Working on your job…
```

It is the same sentence the Audial website, CLI and plugins show. `service_status` answers
the same question before you start anything, so a long wait can be explained in advance.

## What leaves your machine

Audio and text you pass to a tool are uploaded to Audial's API (https://api.audialmusic.ai)
over HTTPS and processed on Audial's servers; results are downloaded into
`AUDIAL_RESULTS_DIR` (default `~/Audial`). Nothing else is sent.

A tool given an `analysis_id` uploads nothing: it works on the audio Audial already has for
that analysis. Audial makes and keeps the track's stems with each analysis, like your
other results. To tag a track, `tag_audio` has Audial's servers look up the track's title and
artist in a public music database; that lookup gets the title and artist, never the audio.

Two other files are *read* if they exist, because the Audial SDK looks for them:
`~/.audial/.audial_config.json` and a `.env` in the directory the server was started from.
Credentials from your MCP client's config always win: `audial-mcp` snapshots its environment
before the SDK loads either file, so neither can redirect your credentials or the API host.

Every account gets 2 free runs on any tool. After that a plan is needed: $10 a month or $100 a year for 100 credits a month ([plans](https://www.audialmusic.ai/product/pricing?utm_source=github&utm_medium=readme&utm_campaign=mcp)). Every tool except `list_results` calls the Audial API; once an account's free runs are used and it has no plan, the tool returns the API's message saying so. When the month's credits are used up, the tool says so, with the reset date, and does not retry; `usage` shows what is left.

## Configuration

| Variable | Required | Default |
|---|---|---|
| `AUDIAL_API_KEY` | no | browser sign-in |
| `AUDIAL_USER_ID` | no; only with an older API key that does not start with `aud_` | |
| `AUDIAL_RESULTS_DIR` | no | `~/Audial` |
| `AUDIAL_JOB_TIMEOUT_S` | no | `900` |
| `AUDIAL_API_BASE_URL` | no | production API |

## Remote server (streamable HTTP)

`audial-mcp --http` runs the same tools as a remote MCP server, for clients that connect to
a URL instead of starting a local process. It serves streamable HTTP at `/mcp`, and at
`/claude/mcp` without music and voice generation (see below).

```bash
uvx audial-mcp --http --host 0.0.0.0 --port 8000 --public-url https://mcp.example.com
```

It works differently from the local server:

- **Each request brings its own Audial API key** as `Authorization: Bearer aud_...`, so one
  server can serve many accounts. The server never uses a key from its own environment or a
  sign-in saved on the host. The browser sign-in tools and `list_results` aren't offered.
- **Files go in as links.** Each file argument is an https link to the file, or a file the
  client attached, given as `{"download_url": ..., "file_id": ...}`. The server downloads it,
  up to 100 MB, from public addresses only, and deletes it when the job ends. Local paths
  are refused.
- **Files attached in Claude can be uploaded (off by default).** On `/claude/mcp`, for the
  accounts `AUDIAL_MCP_CLAUDE_UPLOADS` names, an `upload_file` tool takes a file the user
  attached in Claude through Claude's file-upload extension (`io.modelcontextprotocol/files`,
  protocol 2026-07-28): Claude sends the bytes to `PUT <public url>/claude/uploads/<token>`
  (one file, one write, 30 minutes), and the tool returns an id, `upload:...`, that any tool's
  file argument takes in place of a link, for the same account, for 24 hours. Up to 100 MB of
  WAV, MP3, AIFF, FLAC, M4A, OGG, AAC or MIDI, checked by size, SHA-256 and the file's own
  bytes. Claude sends files only to a directory connector whose hosts Anthropic has approved.
- **Results come back as download links.** Each file's `path` is a link under
  `<public url>/files/`, valid for 24 hours.
- **Long jobs don't hold the call open.** A job still running after 40 seconds returns
  `status: running` with a `job_id`. `check_job` takes that id and returns the result once
  the job is done. Only the account that started a job can check it.
- **Sign-in keys from OAuth expire.** A key is trusted for up to 5 minutes, never past its
  expiry. One with under 15 minutes left is refused with a 401, so the client refreshes it
  before a job that runs on it. A key the API refuses mid-call is dropped, so the next request
  gets the 401. Tokens need the `audial` scope; a user's own API key has it.
- **Two endpoints, one server.** `/mcp` serves every remote tool; ChatGPT uses it.
  `/claude/mcp` serves the same tools without `generate_music`, `text2vox` and `vox2vox`, for
  the Claude directory, whose policy (4B) excludes music and voice generation. There, those
  three are neither listed nor callable, and `service_status` doesn't report on them. Jobs, `check_job`
  and download links are shared: a job started on one endpoint can be checked on the other.
  Each endpoint publishes its own OAuth protected-resource metadata, at
  `/.well-known/oauth-protected-resource/mcp` and `.../claude/mcp`. An OAuth token works on
  the endpoint it was issued for, or on both if it was issued for the whole server (the public
  URL). A user's own API key works on both.
- **ChatGPT hears no sales talk.** ChatGPT's plugin rules forbid plans, upgrades and checkout
  links. When a call comes from ChatGPT (recognised by the client its sign-in was issued to,
  the `_meta` ChatGPT adds to every call, or its user agent), a refusal says plainly that the
  account has no runs left. Other clients get the usual wording.

| Variable / option | Default |
|---|---|
| `--host` / `AUDIAL_MCP_HOST` | `127.0.0.1` |
| `--port` / `AUDIAL_MCP_PORT` / `PORT` | `8000` |
| `--public-url` / `AUDIAL_MCP_PUBLIC_URL` (base of the download links) | `http://host:port` |
| `--authorization-server` / `AUDIAL_MCP_AUTHORIZATION_SERVER` (published as OAuth protected-resource metadata) | none |
| `AUDIAL_MCP_WAIT_S` (how long a call waits before returning a `job_id`) | `40` |
| `AUDIAL_MCP_RESULTS_TTL_S` (how long download links last) | `86400` |
| `AUDIAL_MCP_WORK_DIR` (downloaded inputs and results) | system temp folder |
| `AUDIAL_MCP_MAX_RESULTS_MB` (past this, the oldest results go before they expire) | no cap |
| `AUDIAL_MCP_DOMAIN_CHALLENGE` (the domain-verification token ChatGPT's plugin portal gives) | none |
| `AUDIAL_MCP_CLAUDE_UPLOADS` (who gets `upload_file` on `/claude/mcp`: `off`, Audial user ids comma-separated, or `all`; any other value stops the server) | `off` |
| `AUDIAL_MCP_CHATGPT_MASHUP` (`on` lists `mashup` on `/mcp` too, once a ChatGPT plugin version that lists it is approved; `off` or `on`, any other value stops the server; `/claude/mcp` and the local server always have it) | `off` |
| `AUDIAL_MCP_CHATGPT_VOX2VOX` (`on` lists `vox2vox` on `/mcp` too, once a ChatGPT plugin version that lists it is approved; `off` or `on`, any other value stops the server; the local server always has it, `/claude/mcp` never does) | `off` |
| `AUDIAL_MCP_CHATGPT_ADD_VOCALS` (`on` lists `add_vocals` on `/mcp` too, once a ChatGPT plugin version that lists it is approved; `off` or `on`, any other value stops the server; the local server always has it, `/claude/mcp` never does) | `off` |

Jobs, results and uploaded files are kept by the process and its work folder, so run one
instance.
`GET /healthz` reports the version. The hosted server at `https://mcp.audialmusic.ai` is
deployed with `.do/app-mcp.yaml` (DigitalOcean App Platform).

## License

MIT. Source: https://github.com/AudialAI/audial-mcp
