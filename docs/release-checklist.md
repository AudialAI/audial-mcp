# Release checklist
1. Bump the version in all seven places (`test_every_release_file_names_the_same_version` checks
   they agree): `version` in `pyproject.toml`, `__version__` in `src/audial_mcp/__init__.py`,
   `version` and `packages[0].version` in `server.json`, `version` in `bundle/manifest.json`,
   and `version` and the `audial-mcp==X.Y.Z` pin in `bundle/pyproject.toml`. Then run `uv lock`:
   `uv.lock` records the project's own version, and the hosted image builds with
   `uv sync --locked`. If the `audial-sdk` requirement moved, run
   `uv lock --refresh-package audial-sdk` once that SDK version is on PyPI: until then `uv sync`
   (and CI, and the hosted image) cannot resolve it.
   The Claude plugin (AudialAI/audial-claude-plugin) has no pin to bump: since plugin 0.6.0 its
   `.mcp.json` points at the hosted `https://mcp.audialmusic.ai/claude/mcp`, so it follows the
   hosted server (step 8), not PyPI. Bump its `plugin.json` version only when its own files
   (skill, README) change.
2. `uv run pytest -q`, ruff clean, manual checklist "Prod" section on the previous version.
3. `git tag -a vX.Y.Z -m "audial-mcp X.Y.Z" && git push origin main vX.Y.Z` → publish workflow.
4. Verify `pip index versions audial-mcp` / PyPI page; `uvx audial-mcp==X.Y.Z </dev/null`
   exits 0 after printing its startup line to stderr (there is no `--help`; with stdin open
   the server blocks waiting for MCP traffic).
5. `mcp-publisher login github --token "$(gh auth token)"` (an org owner token with read:org; the device flow only grants the personal namespace) then `mcp-publisher publish`, with `server.json` version bumped and its description ≤ 100 characters.
6. Push the plugin repo; the Claude directory picks up the tracked branch automatically.
7. Update the website MCP tab if tools or config changed.
8. Redeploy the hosted server (`.do/app-mcp.yaml`, app `audial-mcp-prod`) from `main`: build and
   push `zfarrell13/audial-mcp-remote:<full sha>` as the spec's header says, then pin the app's
   `image.tag` to that sha. Then check that `https://mcp.audialmusic.ai/healthz` reports the new
   version, and that `/mcp` and `/claude/mcp` each answer 401 and serve their metadata at
   `/.well-known/oauth-protected-resource/mcp` and `/.well-known/oauth-protected-resource/claude/mcp`.
   - A deploy restarts the server: running jobs are forgotten, and every download link it
     served expires. Deploy at a quiet hour.
   - A change to a tool's name, description or hints is a material change for both
     directories: OpenAI's daily scan sees it, and Anthropic must be told (policy 3H).
