# Vibe-Trading runtime image

[Vibe-Trading](https://github.com/HKUDS/Vibe-Trading) (MIT), pinned by commit and
sha256 with its hash-locked dependencies, for **research, backtests and paper
trading only**, behind Zacto's gateway shim (`shim/vt_shim.py`, stdlib only). Its
header says what it serves on 18789.

| Variable | |
|---|---|
| `OPENCLAW_GATEWAY_TOKEN` | the token every request but `/ready` needs |
| `VT_MODEL`, `VT_API_KEY`, `VT_BASE_URL` | the model, at a provider with OpenAI's chat completions API (`…/v1`) |
| `VT_CONTEXT_WINDOW` | the model's context window |
| `VT_STATE_DIR` | everything it keeps (default `~/.vibe-agent`): `workspace/` (its runs and uploads, what Files shows), `home/` (Vibe-Trading's own `~/.vibe-trading`), `sessions.json`, `mcp.json` |
| `CLAWUP_TOOL_MANDATES=1`, `CLAWUP_API_URL` | ask Zacto before each tool call (`shim/zacto_mandates.py`) |

A data source's key (`TUSHARE_TOKEN`, `FRED_API_KEY`, …) goes through as it is. Many sources need none.

**What is off.** `patch.py` changes the source at build time, and fails the build
when the source is not what it expects.

- **Live trading.** The broker tools (`trading_*`, `etoro_*`, `propose_mandate_profiles`)
  and the `/live` and `/mandate` routes are removed, and every function that would
  place, change or cancel an order at a broker raises. Nothing the owner says and
  no setting brings them back. Reading a broker's positions is off with them.
- **Scheduled research** (`scheduled_research`): its results would reach nobody. Paper accounts still settle by themselves.
- **Shell tools**, as upstream has them on a server: `bash`, `background_run`,
  `cancel_background`. A backtest runs the strategy the agent
  wrote, in a process without the agent's keys.
- Its web console, chat channels and advisory.

What this does not stop: a tool of an app the owner connects (a broker's MCP
server, say) does what that app allows. Vibe-Trading hides the live brokers it
knows; for others, the app's own permissions and the agent's mandates decide.

**Mandates.** Every tool a model asks for, in the conversation, by a helper
(`spawn_agent`) or in a desk run (`run_desk`), runs in `ToolRegistry.execute`,
which asks first. A connected app's tool is asked about as `mcp__APP__TOOL` (the
model calls it `mcp_app_tool`), any other by its own name. `load_tools` and
`compact` are not asked about: they change what the model sees. A read that is
answered from an earlier call's result is not asked about again. The source is
root's and the agent is not. When you bump Vibe-Trading, look again for tools run
in any other way.

**The conversation.** A desk run goes on after the answer that started it; the
history says `working` until it ends (one to several minutes), and its report is
added then. Taking a
message back keeps files and paper trades. The agent has one memory (profile,
notes, a journal of questions) across all its conversations.

Published as `ghcr.io/zactoai/vibetrading:<VIBE_VERSION>-<VIBE_REVISION>`, which
must match Zacto's `backend/bot_runtimes.json`.

Test: `docker build -t vt:test vibetrading && VT_IMAGE=vt:test python3 -m unittest -v vibetrading/tests/test_image.py`
