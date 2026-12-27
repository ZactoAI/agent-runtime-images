# Goose runtime image

[Goose](https://github.com/aaif-goose/goose) (Apache-2.0), pinned by version and
sha256, with git, ripgrep, Node and Python, behind Zacto's gateway shim
(`shim/gs_shim.py`, stdlib only). Its header says what it serves on 18789.

| Variable | |
|---|---|
| `OPENCLAW_GATEWAY_TOKEN` | the token every request but `/ready` needs |
| `GS_MODEL`, `GS_API_KEY`, `GS_BASE_URL` | the model, at a provider with an OpenAI-compatible chat API (the address ends in `/v1`) |
| `GS_CONTEXT_WINDOW` | the model's context window, within which Goose keeps a conversation |
| `GS_STATE_DIR` | the workspace, the conversation and `mcp.json`. Always `/home/node/.goose-agent`: the image's links lead there |
| `CLAWUP_TOOL_MANDATES=1`, `CLAWUP_API_URL` | ask Zacto before each tool call (`shim/mandates.py`) |

**Mandates.** Goose reads plugins, and settings that turn them off, from its own
root folder (`GOOSE_PATH_ROOT`) and from the folder it is started in. Both are
`shim/root`, which is root's and the agent is not; what Goose writes goes on to
the state through three links. Its settings are in its environment, which wins
over its files. One set of hooks, read at start, covers helpers too. At each
start the shim has Goose make a call the hook must refuse, and an agent with
mandates is ready only once that was seen. When you bump Goose, look again at
`HookManager::load`, `plugins/discovery.rs` and what `fire_pre_tool_hooks` skips
(today only a helper's `final_output`).

Tools as mandates name them: `shell`, `write`, `edit`, `tree`, `read_image`,
`analyze`, `load`, `load_skill`, `delegate`, `todo__todo_write`, and an app's as
`APP__TOOL`.

Published as `ghcr.io/zactoai/goose:<GOOSE_VERSION>-<GOOSE_REVISION>`, which must
match Zacto's `backend/bot_runtimes.json`.

Test: `docker build -t gs:test goose && GS_IMAGE=gs:test python3 -m unittest -v goose/tests/test_image.py`
