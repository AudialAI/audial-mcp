# Audial in Claude: the connector directory pack

Everything the portal at [claude.ai/directory/manage](https://claude.ai/directory/manage)
asks for, ready to paste. Written 2026-11-27 against
[connectors/building/submission](https://claude.com/docs/connectors/building/submission),
the [review criteria](https://claude.com/docs/connectors/building/review-criteria) and the
[Anthropic Software Directory Policy](https://support.claude.com/en/articles/13145358-anthropic-software-directory-policy)
(updated 2026-10-27). `tests/test_listing.py` checks the limits.

> **Status 2026-11-28:** published in the directory (submitted ~20:05 UTC, approved, published ~20:22 UTC, category Productivity). The listing text below is the final state Zach asked for: attaching a file is the way in, a link is the fallback. One-liner edit ("from an attached audio file") in review. File uploads (section 10): host-approval email sent to mcp-review@anthropic.com asking to turn on file transfers for Audial; gate on for the prod test account only. The portal's Test & launch step now asks for up to three use cases, each with an example prompt (reviewers only), plus prerequisites and read/write.

## 0. Decided: the Claude listing leaves out music and voice generation

The directory policy, section 4, verbatim:

> Unless otherwise expressly permitted by us in writing, we do not allow Software with certain
> capabilities into our Directories. [...] B. Software that uses AI models to generate images,
> video, or audio content. [...] This includes: [...] b. Audio and voice models
> (speech-to-speech/native audio models, text-to-speech, music models)

**Decision (Zach, 2026-11-28):** the Claude listing gets its own endpoint,
`https://mcp.audialmusic.ai/claude/mcp`, on the same server and process. It serves every tool
but those that generate music or a voice: `generate_music` and `text2vox`, and since 0.13.0
`vox2vox` (Vocal to Vocal, a recording sung or spoken again in another voice), and since 0.14.0 `add_vocals` (lyrics sung over the user's own beat). They are neither
listed nor callable there; a call to any of them fails like a call to a tool that
doesn't exist. No permission email goes to Anthropic (the unsent draft is section 9 of this
file at commit ec5786f).

Audial's tools against 4B:

| Group | Tools | Under 4B? | On `/claude/mcp` |
|---|---|---|---|
| Generate audio with a model | `generate_music` (the Audial music model), `text2vox` (sings in a voice), `vox2vox` (a recording in another voice), `add_vocals` (lyrics sung over the user's beat) | Yes, by name ("music models", "text-to-speech", "speech-to-speech") | Left out |
| Return audio a model made from the user's audio | `stem_split`, `generate_samples`, `mashup` (two of the user's songs mixed into one from their stems; added 2026-12-16) | Arguably: "uses AI models to generate ... audio content" | Kept, by Zach's choice (`mashup`: Zach, 2026-12-16, "include it in the mcp and everywhere else") |
| Process audio without an AI model | `master` (Matchering: signal processing that matches a reference, no model) | No | Kept |
| Manage the person's own affiliate membership | `affiliate_terms`, `affiliate_status`, `affiliate_join`, `affiliate_payout_link`, `affiliate_leave` (added 0.15.0; none touches audio) | No | Kept |
| Return data or files that aren't audio | `analyze`, `segment`, `audio_features`, `tag_audio`, `get_lyrics`, `generate_midi`, `sound2vital`, `sound2serum`, `service_status`, `usage`, `pipeline_status`, `check_job`, `account` | No | Kept |

- `https://mcp.audialmusic.ai/mcp` stays as it is, with the same 18 tools, for ChatGPT
  (`docs/LISTING-OPENAI.md`). The five affiliate tools (0.15.0) join it only with
  `AUDIAL_MCP_CHATGPT_AFFILIATES=on`, once OpenAI approves a plugin version that lists them. `mashup` joins it only with `AUDIAL_MCP_CHATGPT_MASHUP=on` and
  `vox2vox` only with `AUDIAL_MCP_CHATGPT_VOX2VOX=on`, `add_vocals` (0.14.0) only with
  `AUDIAL_MCP_CHATGPT_ADD_VOCALS=on`, each once OpenAI approves a plugin version
  that lists it.
- Adding `mashup` to `/claude/mcp` (0.12.0, 2026-12-16) is a material change: Zach reports it to
  Anthropic under policy 3H (draft: audial-admin `docs/mashup-launch/connector-submissions.md`).
- `vox2vox` (0.13.0) and `add_vocals` (0.14.0) are left out of `/claude/mcp`, like
  `generate_music` and `text2vox`.
- Each endpoint's tool list is fixed at submission. Adding any left-out tool to `/claude/mcp`
  later is a material change (section 9) and would need Anthropic's written permission first.
- The two endpoints share everything else:
  - jobs, `check_job`, results and download links (a job started on one can be checked on the
    other);
  - the Audial account. A sign-in made for one endpoint is refused on the other (each checks
    the token's audience), so Claude signs in for `/claude/mcp` itself. A token issued for the
    whole server, which the API issues when a client names no resource, and a user's own API
    key work on both.

## 1. Connection

- **Server URL:** `https://mcp.audialmusic.ai/claude/mcp`.
- **How users connect:** Universal URL (everyone uses the same URL).
- **OAuth discovery:** a call without a token answers 401, naming
  `https://mcp.audialmusic.ai/.well-known/oauth-protected-resource/claude/mcp`. That metadata
  names the resource `https://mcp.audialmusic.ai/claude/mcp`, the authorization server
  `https://api.audialmusic.ai` and the scope `audial`.

## 2. Tools

The portal syncs them from the server: 22 tools, every remote tool but `generate_music`,
`text2vox`, `vox2vox` and `add_vocals`. It groups them as read-only or write. Each tool has a `title`, and
every applicable hint is set, the same as on `/mcp`:
- read-only: `service_status`, `usage`, `affiliate_terms`, `affiliate_status`, `pipeline_status`,
  `check_job`, `account`;
- writes: the tools that start a job, and `affiliate_join` and `affiliate_payout_link`, which
  change only the person's own Audial account (`readOnlyHint: false`, `destructiveHint: false`);
- destructive: `affiliate_leave` (turns the person's code off).

`service_status` reports only on the tools this endpoint serves.

`tests/test_annotations.py` holds the decision for each tool. No tool name is over 64
characters, and no tool takes free-form API requests.

## 3. Listing

```json
{
  "server_url": "https://mcp.audialmusic.ai/claude/mcp",
  "name": "Audial",
  "one_liner": "Split stems, analyse songs, master mixes, turn audio into MIDI and build sample packs and synth presets, from an attached audio file",
  "description": "Audial runs hosted music production tools on your Audial account. Attach a song, a stem or a single sound to the chat and ask in plain words; Audial runs the job on its own servers and returns download links that work for 24 hours.\n\nWhat it does:\n- Split a song into stems (vocals, drums, bass and the rest, or an instrumental), optionally retimed or moved to a new key.\n- Analyse a track: tempo, key and loudness in seconds; sections, bars and a tempo map; energy, danceability and loudness per section; genre, instrument and mood tags with a description; and timed lyrics.\n- Master a finished mix, optionally matching a reference track.\n- Turn audio into MIDI, and build a sample pack of one-shots and loops from a track.\n- Turn one isolated sound into an editable preset for Audial Synth (.vital) or Xfer Serum 2.\n\nJobs take from a few seconds to a few minutes. A job that outlasts a reply returns a job id, and Claude checks back for the result. Files up to 100 MB: WAV, MP3, AIFF, FLAC, M4A, OGG or AAC audio, and MIDI. A direct link to an audio file works too. Only use audio you have the rights to.",
  "categories": ["Media", "Productivity"],
  "documentation_url": "https://audialmusic.ai/integrations/mcp-server",
  "privacy_policy_url": "https://audialmusic.ai/legal/privacy",
  "support_contact": "contact@audialmusic.ai",
  "icon": "bundle/icon.png",
  "slug": "audial",
  "example_prompts": [
    "What's the tempo and key of https://example.com/my-song.mp3?",
    "Split https://example.com/my-song.mp3 into vocals, drums, bass and other stems.",
    "Find the sections of https://example.com/my-song.mp3 and give me its lyrics with timestamps.",
    "Turn https://example.com/piano-melody.wav into a MIDI file.",
    "Master https://example.com/my-mix.wav so it matches the loudness and tone of https://example.com/reference.mp3."
  ]
}
```

**Notes on the fields:**
- **Categories:** pick from the portal's list, which Anthropic doesn't publish; these are
  placeholders. Choose the closest one or two: media or creative, then productivity.
- **Documentation URL:** the existing MCP page. It needs a section on connecting from Claude and
  ChatGPT with no install, which is website work (W8). The policy requires public
  documentation by the publish date (3C): how it works, what it's for, and troubleshooting.
- **Icon:** `bundle/icon.png` (512 × 512 PNG).
- **Slug:** `audial`. It is permanent once published.
- **Example prompts:** Claude can't attach audio to a connector's tools, so each prompt carries
  a link. In the portal, and for a reviewer, replace `https://example.com/...` with links to
  Zach's own sample files: a song with vocals, a short solo melody, and for the last prompt an
  unmastered mix and a reference track.
- The portal writes its own disclaimer on connector cards; it isn't customisable.

## 4. Use cases

- **Primary use cases:**
  - find a track's tempo, key, sections and lyrics;
  - split a song into stems;
  - master a mix;
  - turn a melody into MIDI;
  - build a sample pack;
  - make a synth preset from a sound.
- **What users need first:** an Audial account (sign up at audialmusic.ai). New accounts include
  a few runs; more runs need an Audial subscription. Claude's portal asks for this; it is not
  listing text.
- **Reads or writes:** both. Most tools start a job on the user's Audial account and save
  results there. The status and usage tools only read.

## 5. Company

- **Company name:** Audial
- **Website:** https://audialmusic.ai
- **Primary contact for review updates:** REPLACE_WITH_REVIEW_CONTACT_EMAIL (for example
  review@audialmusic.ai; Zach provides it).

## 6. Authentication

- **Authentication requirement:** Always required. Every tool acts on the user's Audial account.
- **Authentication method:** OAuth sign-in ("Sign in with Audial").
- **OAuth client:** none to enter, as long as the API offers one of these:
  - CIMD, advertising `client_id_metadata_document_supported: true` **and** `"none"` in
    `token_endpoint_auth_methods_supported`;
  - DCR (`registration_endpoint`).

  Claude registers itself either way. Anthropic recommends CIMD over DCR for high-traffic
  servers, since DCR registers a new client on every fresh connection. Use Anthropic-held
  client credentials only if the API supports neither.
- **Redirect URIs the API must accept:**
  - `https://claude.ai/api/mcp/auth_callback` (claude.ai, Desktop, mobile, Cowork);
  - `http://localhost:<any port>/callback` and `http://127.0.0.1:<any port>/callback`
    (Claude Code), matched without the port.

## 7. Data handling

- **The API:** Audial's own (api.audialmusic.ai). The MCP server's domain is Audial's too.
- **Personal health data:** no.
- **Sponsored content:** no.

## 8. Test & launch, then compliance

- **Test & launch:**
  1. Before submitting, Zach adds `https://mcp.audialmusic.ai/claude/mcp` as a custom
     connector in Claude (Settings → Connectors → Add custom connector).
  2. Sign in and call each of the 16 tools once from a conversation, with the sample files.
     Check that the tool list has no `generate_music`, `text2vox` or `vox2vox`.
  3. Tick the confirmation.

  No credentials go into the portal. If the listing is escalated to Verified review, a reviewer
  emails for test access: send the reviewer account from `docs/LISTING-OPENAI.md` section 6.
- **Compliance:** seven acknowledgments, all required. They cover:
  - the directory guidelines;
  - first-party API use (yes: Audial's own API);
  - financial transactions (none);
  - **AI media generation (see section 0):** the endpoint generates no music or voice. Stem
    splitting and sample packs use AI models on the user's own audio: say so if the form asks.
    Mastering uses no AI model;
  - prompt injection (the descriptions say what each tool does and never tell Claude how to
    behave beyond that);
  - conversation data (the server receives only each tool call's arguments and keeps nothing
    else from the conversation);
  - public documentation (section 3).

## 9. After submitting

- **The automatic scan:** it lists the server as a Community connector by default. Status and
  feedback appear in the portal. Escalations go to `mcp-review@anthropic.com`.
- **Material changes** to tools, descriptions, data practices or endpoints must be reported
  to Anthropic (policy 3H) and may be re-reviewed. Changing a tool's name, description or hints
  in audial-mcp changes it on `/claude/mcp` too, unless it is one of the three left out.
- **Not for this listing:** the directory no longer accepts local servers packaged as MCPB
  desktop extensions. A local server (audial-live) can only be listed inside a Claude plugin
  ([plugins/submit](https://claude.com/docs/plugins/submit)).

## 10. File uploads from Claude (built, shipped dark)

Written 2026-11-28 against
[connectors/building/files](https://claude.com/docs/connectors/building/files) and the
[File Uploads extension draft](https://github.com/modelcontextprotocol/experimental-ext-file-uploads/blob/main/specification/draft/file-uploads.md).
Today a user has to paste a link; with this, a file attached in a Claude chat works too.

**What the server does** (`src/audial_mcp/uploads.py`, tests in `tests/test_uploads.py`):

- `/claude/mcp` answers `server/discover` (protocol 2026-07-28) with
  `capabilities.extensions["io.modelcontextprotocol/files"] = {"upload": {}}`. `/mcp` (ChatGPT)
  advertises nothing new, and its `tools/list` is pinned byte for byte.
- One new tool, `upload_file` ("Upload a file"; `readOnlyHint: false`, `destructiveHint: true`,
  `openWorldHint: false`), with one argument, `file`: the doc's file object, copied exactly, with
  `x-mcp-file: {accept: [audio types and audio/midi], maxSize: 104857600}`. No existing tool
  gets a file argument.
- First call: one target, `PUT https://mcp.audialmusic.ai/claude/uploads/<token>`,
  `credentials: "omit"`, `Content-Type: application/octet-stream`, valid 30 minutes; a
  `requestState` that is a random id for an in-process record (call, arguments, user), valid
  60 minutes, used once.
- The PUT: a plain route, no MCP sign-in; the 256-bit token is its authorization. Exactly the
  declared size (Content-Length and body), up to 100 MiB; 200 only once the file is on disk;
  404 for a token that is unknown, expired or used.
- Second call, in the doc's order: the state (else `-32602`), the tool, arguments and user
  (else `-32602`), the bytes (arrived, size, SHA-256 against `digest` when given, magic bytes;
  else `isError` with one sentence), one use, then the file leaves staging. The result is an
  id, `upload:...`, which every tool's file argument takes in place of a link, for the same
  account only, for 24 hours (the results' lifetime).
- A call that doesn't declare `upload` gets `-32021` (HTTP 400 on 2026-07-28). Inline `data`,
  an empty file, over 100 MB or a non-audio type: `isError`.
- Limits, so one account can neither exhaust the server nor push anyone else out: at most 4
  unfinished uploads per account; `upload_file` takes no argument but `file`, whose details are
  capped (16 KiB) and kept only as a digest; every file counts at least 1 MiB toward 300 MiB per
  account and 1 GiB in all. Space short means a plain refusal (saying whether it is the
  account's or the shared space); nothing is deleted then. A confirmed upload frees space only
  from its own account's oldest uploads. Each call's bookkeeping costs the same however many
  records other accounts hold.
- Logs: no upload link, token, requestState or id; uvicorn's loggers carry a filter for the
  upload path besides the access log being off.

**The gate:** `AUDIAL_MCP_CLAUDE_UPLOADS` in `.do/app-mcp.yaml` is `off` (any value but `off`,
`all` or well-formed Audial user ids stops the server at startup): nobody sees the tool,
a call to it fails like a call to an unknown tool, nothing is advertised and the PUT route
isn't served; the endpoint answers byte for byte as before. Audial user ids, comma-separated,
show it to those accounts only (`tools/list` is `cacheScope: "private"`, `ttlMs: 0`); `all`
to everyone. Claude can keep an account's tool list for about six hours, so add a test
account before it connects.

**Before it can work in Claude:**

1. The directory listing (sections 1-9) is published, at `https://mcp.audialmusic.ai/claude/mcp`.
   Claude transfers files only for a connector added from the directory, never one added by URL.
2. Anthropic approves the host. Email `mcp-review@anthropic.com`, subject
   `Connector file hosts: Audial`, with:
   - **Listing:** Audial, server URL `https://mcp.audialmusic.ai/claude/mcp`.
   - **Hosts:** `mcp.audialmusic.ai`, the MCP server itself: Claude PUTs each file to
     `https://mcp.audialmusic.ai/claude/uploads/<token>` (no other host; Claude gets no files
     from Audial, since no tool returns a download target).
   - **Use:** production; one host every Audial user shares (each upload link is single-use
     and tied to one account); served by DigitalOcean App Platform, whose edge is in front of it
     (say whether that counts as a CDN once checked).
   - **Ownership:** the host is on audialmusic.ai, the listing's own domain.
   - **Test organization:** the email of the Claude account Zach tests with (and its
     Organization ID if it is in a Team or Enterprise organization), and a request to turn on
     file transfers for it.
3. Set `AUDIAL_MCP_CLAUDE_UPLOADS` to that account's Audial user id, deploy, and test in Claude
   Code from the directory connector (the doc's "Test in Claude Code"). Then `all`.

Adding `upload_file` to the listing is a material change (section 9): report it to Anthropic
when the gate opens to everyone. With it on, the endpoint lists 17 tools, and `upload_file` is
the one destructive one (it saves the user's file on Audial's server).
