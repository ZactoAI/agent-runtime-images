# Codex runtime image

[Codex](https://github.com/openai/codex) (Apache-2.0), pinned by version and
sha256, with git, ripgrep, Node and Python, behind Zacto's gateway shim
(`shim/cx_shim.py`, stdlib only). Its header says what it serves on 18789.

| Variable | |
|---|---|
| `OPENCLAW_GATEWAY_TOKEN` | the token every request but `/ready` needs |
| `CX_MODEL`, `CX_API_KEY`, `CX_BASE_URL` | the model, at a provider that serves OpenAI's Responses API |
| `CX_CONTEXT_WINDOW` | the model's context window, for a model Codex does not know |
| `CX_STATE_DIR` | the workspace, the conversation and `mcp.json` (default `~/.codex-agent`) |
| `CLAWUP_TOOL_MANDATES=1`, `CLAWUP_API_URL` | ask Zacto before each tool call (`shim/mandates.py`) |

**Mandates.** `shim/requirements.toml` is installed as `/etc/codex/requirements.toml`,
which Codex puts above every other configuration. It holds the hook that asks,
refuses a call when the hook fails, and turns off what Codex does not tell the
hook: input typed into a running command, hosted web search, and code mode. All
of it is root's and the agent is not. When you bump Codex, look again for tools
whose `pre_tool_use_payload` is `None`.

**ChatGPT sign-in.** With `CX_CHATGPT_AUTH` (the owner's `auth.json`) instead of a
key, Codex asks OpenAI on the owner's plan. Codex renews the sign-in and each
renewal ends the last, so the shim writes what the owner gave once and later
starts keep Codex's own; a new `auth.json` replaces it. One sign-in serves one
agent: two would end each other's. The agent's commands run as its user, so a
shell can read it, as it can on the owner's own computer.

Published as `ghcr.io/zactoai/codex:<CX_VERSION>-<CODEX_REVISION>`, which must
match Zacto's `backend/bot_runtimes.json`.

Test: `docker build -t cx:test codex && CX_IMAGE=cx:test python3 -m unittest -v codex/tests/test_image.py`
