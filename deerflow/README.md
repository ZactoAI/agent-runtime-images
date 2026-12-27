# DeerFlow runtime image

[DeerFlow](https://github.com/bytedance/deer-flow) (MIT), pinned by commit and
sha256 with its locked dependencies, behind Zacto's gateway shim
(`shim/df_shim.py`). The shim runs DeerFlow's agent as a library, in one
process; its header says what it serves on 18789.

| Variable | |
|---|---|
| `OPENCLAW_GATEWAY_TOKEN` | the token every request but `/ready` needs |
| `DF_MODEL`, `DF_API_KEY`, `DF_BASE_URL` | the model, at an OpenAI-compatible provider (`.../v1`) |
| `DF_CONTEXT_WINDOW` | the model's context window (default 128000): the conversation is shortened at 70% of it |
| `DF_STATE_DIR` | the workspace, the conversations and `mcp.json` (default `~/.deerflow-agent`, where the image's `/mnt/user-data` link points) |
| `CLAWUP_TOOL_MANDATES=1`, `CLAWUP_API_URL` | ask Zacto before each tool call (`shim/mandates.py`) |

**What it can do.** Search and read the web without a key (DuckDuckGo, and
Jina's reader, which is sent the address), files, a shell in the container, up
to three helpers at once, connected apps, and the ten of DeerFlow's skills that
need no key or service of their own. Every conversation works in the one
workspace; reports land in `workspace/outputs`.

**What is left out.** DeerFlow's Gateway, website, nginx, Postgres, Redis and
Docker sandbox (the container is the sandbox); chat channels, schedules, memory
across conversations, images as input, browser automation, document conversion,
and the media, slides, podcast and deployment skills. `prune.txt` lists the
packages dropped with them.

**Mandates.** The check is DeerFlow's own guardrail provider, on the agent's and
its helpers' tool calls, and refuses when it can't ask. DeerFlow reads its
settings again when their file changes, so the shim keeps them in memory. A tool
is asked by DeerFlow's name (`bash`, `write_file`, `task`, ...) and a connected
app's as `mcp__APP__TOOL`. The agent's shell runs as the shim's user, so one
that is allowed a shell could still stop the shim's process.

Published as `ghcr.io/zactoai/deerflow:<DEERFLOW_VERSION>-<DEERFLOW_REVISION>`,
which must match Zacto's `backend/bot_runtimes.json`. When you bump DeerFlow,
look again at what the shim takes from inside it: `DeerFlowClient._ensure_agent`,
`_get_runnable_config`, `_extract_text`, `Paths` and `build_sandbox_env`.

Test: `docker build -t df:test deerflow && DF_IMAGE=df:test python3 -m unittest -v deerflow/tests/test_image.py`
