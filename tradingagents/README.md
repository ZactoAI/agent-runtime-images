# TradingAgents runtime image

Zacto runtime image for
[TradingAgents](https://github.com/TauricResearch/TradingAgents)
(Tauric Research, Apache-2.0): the pinned upstream package pip-installed into a
venv, plus the Zacto **gateway shim** that adapts the runtime to Zacto's
gateway contract (port 18789, `/ready`, OpenAI-compatible
`/v1/chat/completions`, Bearer auth).

Upstream publishes no registry image, so it is built here:

```sh
# local / box build (Zacto's `make build-runtime-tradingagents` does this
# from a clone of this repo):
docker build \
  --build-arg TA_VERSION=v0.7.1 \
  -t clawup/tradingagents:0.7.1-shim17 \
  -f Dockerfile .

# GHCR publish: merge to main or dispatch publish-runtime-image (see repo workflow)
```

**Publish the image before updating the catalog entry in Zacto's
`backend/bot_runtimes.json` — bump them together.** (Tag =
`<upstream-version>-shim<N>`: `N` is Zacto's shim revision, independent of
the upstream pin.)

Layout:

```
/opt/venv/                  TradingAgents + deps (entry point: `tradingagents`)
/opt/ta-shim/ta_shim.py     gateway shim (stdlib-only)
/opt/channels/              channel-gateway: chat apps (Telegram, Feishu, ...), own Python
/home/appuser/.tradingagents/  data root (memory log, checkpoints, reports)
                             = the bot's state dir → Zacto OSS backup/restore
```

The Zacto provisioner's bootstrap
(`runtime-provisioner/scripts/tradingagents_bootstrap.sh` in the Zacto repo,
parameterised by `buildTradingAgentsBootstrap` in `scripts.go`) takes over
PID 1 and `exec`s the shim; there is deliberately no ENTRYPOINT in the image.
`appuser` is uid/gid 1000, matching the provisioner's deploy-account
resolution for the `tradingagents` runtime type. Full design:
Zacto's `design/tradingagents-runtime.md`.

## Long runs: progress, and results nobody waited for

An analysis takes 10-40 minutes and a trading plan up to a few minutes, so the
owner rarely waits for one:

- **The console** is sent each step of a plan as it is done, and an analysis's
  stage (the pipeline agent it is at) with its heartbeat. The agent's panel has
  an Activity section (what runs, where it is, the last result) and asks the
  console to refresh it (`refresh_seconds`) while something runs.
- **A chat app** (channel-gateway) waits for a plan to its end, with SSE-comment
  heartbeats: the gateway sets no overall limit and shows only the final answer.
- **The conversation is kept in the agent** (`$TA_STATE_DIR/history.json`, the
  last 200 messages): what was asked, in the console or a chat app (`via:
  "channel"`), what was answered (without heartbeats), and a result no reply
  sent (the console was closed, or a reply ended before the plan did), marked
  `unasked`. The console asks for it with a panel request
  `{"history": {"after": "<id>"}}` (catalog capability `history`), shows it as
  the agent's chat, and marks the agent while it has unasked messages its
  owner has not seen. Zacto keeps none of it, and the agent posts nothing to
  Zacto.

## Chat channels

Owners can talk to the agent from Telegram, Feishu/Lark, Slack, Discord, DingTalk, WeCom or
Mattermost. The image embeds [channel-gateway](https://github.com/AttestX/channel-gateway)
(Hermes's messaging gateway in proxy mode, pinned by digest in the `Dockerfile`) in
`/opt/channels`, and the shim starts it beside itself and restarts it if it exits.

- It stays idle until the platform writes a chat app's credentials into
  `$TA_STATE_DIR/channels/.env` (`CHANNEL_GATEWAY_HOME` overrides the directory; see
  channel-gateway's `CONTRACT.md` for the file and the variable names). It then forwards each
  allowed user's message to the shim's own `http://127.0.0.1:$GATEWAY_PORT`, with the gateway
  token. The agent's other secrets (model keys) never reach it.
- The directory is in the state dir, so paired users and chat history are backed up with the
  agent.
- A request from the gateway carries `X-Hermes-Session-Id`. For those, the shim sends its
  heartbeats as SSE comments (a chat app would show text heartbeats as messages) and does not
  invite the user to ask for progress: the gateway holds a chat's next message until the
  current answer ends, so the result arrives as one message. The console's requests are
  unchanged.
- New users are let in by an allowlist in `.env`, or paired: the owner approves the code the
  bot sent them by running, in the container,
  `CHANNEL_GATEWAY_HOME=$TA_STATE_DIR/channels /opt/channels/bin/channel-gateway pair <app> <code>`.

It adds about 700 MB to the image (uncompressed) and about 300 MiB of memory while a chat app
is connected.

## Acting on Hyperliquid

The agent acts on Hyperliquid only under the mandates its owner bound to it; with none, it
analyses and does nothing there. What it does is planned by its own model, the one the
analysis uses, and nothing in the agent decides what is allowed: Zacto signs each step only if
every bound mandate allows it.

- **After each analysis** (of any ticker), the model is given the end of the report, the
  rating, the account and the mandates, and plans what to do, if anything. "sell my ETH"
  starts an analysis, and what follows comes from it.
- **On the owner's instruction**: `trade <what to do>` (also `交易 …`, `operar …`) in chat,
  for example `trade short 0.01 BTC at 3x with a stop at 100000`. `trade status` (or `trade`
  alone) shows how the latest plan went. One plan runs at a time.

A plan (`shim/ta_plan.py`, run with TradingAgents' own Python so it uses the same provider and
model through TradingAgents' client factory) is a list of steps, each a call to the official
SDK's `Exchange` (`hyperliquid-python-sdk`): any of its methods (`action_methods` in
`shim/hl_trade.py`: orders of every type and side, batches with take-profit and stop-loss,
modifies, cancels, leverage, isolated margin, spot, moves between spot and perps, transfers,
sub-accounts, vaults, staking, account settings), `raw` for an exchange action as Hyperliquid's
API takes it (approving an agent key by its address, among others), and `wait` between steps,
so a TWAP is timed orders with a price (Hyperliquid's own TWAP states no price, so its value
can't be read, and Zacto refuses it). Not offered: the SDK's `approve_agent`, which would make a
key inside the agent, and `set_expires_after`, which is not an action. The model is shown the
account (perps, positions with leverage, spot balances, open orders, and the mid price, size
step and maximum leverage of every coin it holds, has orders in or is asked about), the mandates
in force with the sentence each enforces, and the methods' signatures.

`hl_trade.py run [--testnet]` (in the SDK's venv, `/opt/hl`) checks the whole plan first (at
most 20 steps, waits at most 6 hours in all), then runs it step by step: sizes and prices are
rounded as Hyperliquid takes them, and the first step that is refused or fails stops the rest.
Each step's outcome is a line of the reply. The run goes on in the background: a streamed reply
waits up to 10 minutes for it, one that is not streamed 90 seconds, and `trade status` shows
the rest.

Before each plan the agent reads its mandates from Zacto (`GET /api/v1/runtime/mandates`, with
its gateway token), worked out by `trading_plan` in `shim/hl_trade.py`:

- **The mandates in force** (not revoked), shown to the model with their summaries and state.
- **Network**: Hyperliquid testnet (`api.hyperliquid-testnet.xyz`) when the mandates that list
  venues list only the testnet host; mainnet (`api.hyperliquid.xyz`) otherwise. The SDK signs
  for the network its base URL names, so the plan and the balances are on that network.
- **Largest order**, shown on the panel: the smallest per-order limit (`max_order_cents`) of
  the `trade-limit` mandates.
- When the mandates cannot be read (Zacto unreachable, an error answer, an answer that is not
  the list), nothing is done and the reply says so.

A coin named on its own in chat (`BTC`, `btc`, `比特币`, `Bitcoin`) is analysed as the coin in
dollars (`BTC-USD`); a ticker may sit right against Chinese text (`如何交易BTC吗`).

| Env | Meaning |
|---|---|
| `CLAWUP_API_URL` | Where the agent reads its mandates and asks Zacto to sign. Default `https://api.zacto.org` |
| `TA_HL_ACCOUNT` | The Hyperliquid account acted for, e.g. your MetaMask address. Approve the agent's wallet as an API wallet of it first (Hyperliquid app → More → API); it then signs that account's L1 actions (orders, leverage, …) and cannot withdraw. Default: the agent's wallet's own account |
| `TA_PYTHON` | TradingAgents' Python, which runs the planner. Default `/opt/venv/bin/python` |

No key is in the image. Zacto keeps a server wallet for each agent (opened by Zacto on the
agent's first `GET /api/v1/runtime/wallet`), and signs for it only what every mandate bound to
it allows. Zacto holds no logic of any app's: the agent's panel is the one place for its
balances and funding (the owner sends USDC to the address on Hyperliquid; it lands in perps).
Money leaves the wallet only through the agent, as a mandate allows: the owner asks in chat
(`trade send 5 USDC to 0x…`), the model plans the transfer, and Zacto signs it only if every
bound mandate allows it (a `token-transfer` mandate naming the recipient, say).

The SDK signs with a local key, so it is given a remote signer (`RemoteSigner` in
`shim/hl_trade.py`), and the SDK's two signing functions are pointed at it while a plan runs:
`sign_l1_action` for an L1 action (orders, cancels, leverage, …) and `sign_inner` for a
user-signed one (transfers, moves between spot and perps, settings). Each signature is:

1. **sent to Zacto to sign** (`POST /api/v1/runtime/wallet/sign`, with the agent's gateway
   token). For an L1 action Hyperliquid has only a hash signed, so the request carries the
   action itself, and Zacto checks with trusted-rail that it hashes to what is signed; a
   user-signed action is typed data with its fields in it. Zacto types it as the action it is,
   asks every mandate bound to the agent, and signs only if all of them allow it. The agent
   asks no mandate itself, so an action counts once;
2. **posted** to `/exchange` of the network's API by the SDK.

What the mandates refuse is not signed, and the reply says so. `wallet` (or `钱包`) in chat shows the agent's wallet and its
mandates.

## The owner's panel

The agent's own panel in the Zacto console (Zacto's `design/agent-panel.md`). The console
sends it as a chat request with a `panel` object and no messages, not streamed, and the shim
answers it with panel JSON instead of a chat completion: never a message, no model call, no
analysis, and answered while an analysis runs, even when Zacto or Hyperliquid cannot be read.
A `panel` with messages, or streamed, is refused (400). Chat apps cannot send one. It uses only
the console's item types (`text`, `value`, `copy`, `input`, `toggle`, `button`).

- **Reading** (`"panel": {"locale": "zh" | "en" | "es"}`), in two sections, both read only:
  - **Wallet** (named "Hyperliquid testnet" when the mandates trade there): the address to
    fund (copy); its USDC in perps, and what is withdrawable when that differs; spot USDC only
    when there is some, noting that the agent can move funds between spot and perps; its
    positions and other spot coins; and how to fund it.
  - **Trading**: that the agent's model plans what to do after each analysis and on
    the owner's instructions (and on which network), the largest order and the mandate it
    comes from when a `trade-limit` mandate is bound, and that Zacto checks each step against
    every bound mandate; or that no mandate is bound, so it does nothing; or that the mandates
    cannot be read.
- **`before_delete`**: a top-level string in the reading answer, set while the agent's own
  wallet still holds anything on the network the panel shows: USDC worth at least $0.01 (perps
  account value or spot USDC), an open position, or any other spot balance. It says what is
  there and to have the agent send it out first, in chat under a mandate that allows the
  transfer, since a deleted agent can't send it back. When the holdings
  can't be read, it says the wallet could not be checked. It is left out when the wallet is
  empty, or its address can't be read. The console reads it before deleting the agent and
  stops the delete while it is set.
- **Acting** (`"panel": {"action", "inputs", "locale"}`): the panel has no action, so every
  one is refused (400). It moves no funds. When the agent trades for another account
  (`TA_HL_ACCOUNT`), the panel shows that account's funds.

## Tests

```sh
python3 -m unittest discover -s tradingagents/tests -v      # the shim; image test skipped
docker build -t ta:test -f tradingagents/Dockerfile tradingagents
TA_IMAGE=ta:test python3 -m unittest -v tradingagents/tests/test_image.py
# the tests that need the Hyperliquid SDK, with the image's:
docker run --rm -v "$PWD/tradingagents:/w:ro" -w /w --entrypoint /opt/hl/bin/python ta:test \
  -m unittest -v tests.test_hl_trade.SignsForTheSdk
```

The image test runs the real shim and gateway against a stand-in Telegram Bot API and a
stand-in TradingAgents CLI: an allowed user's request is analysed and answered in one message
with no heartbeat text, and a stranger's is ignored.

## Local e2e (no real LLM key needed)

`mock_llm.py` is a minimal OpenAI-compatible server (stdlib only) used to
validate the full pipeline offline — it answers every chat completion with a
deterministic stub and accepts both streaming and non-streaming requests:

```sh
python3 mock_llm.py &                     # host :9999
docker run -d --name ta-e2e \
  --add-host=host.docker.internal:host-gateway \
  -e HOME=/home/appuser -e TA_STATE_DIR=/home/appuser/.tradingagents \
  -e OPENCLAW_STATE_DIR=/home/appuser/.tradingagents \
  -e OPENCLAW_GATEWAY_TOKEN=e2e-token -e MOCK_KEY=mock-key \
  -p 127.0.0.1:18788:18789 \
  clawup/tradingagents:0.7.1-shim17 \
  sh -lc "TA_MODE='compatible' TA_LLM_PROVIDER='' TA_QUICK_MODEL='mock-model' \
TA_DEEP_MODEL='mock-model' TA_BACKEND_URL='http://host.docker.internal:9999/v1' \
TA_API_KEY_ENV='MOCK_KEY' TA_API_KEY_RAW=\"\${MOCK_KEY:-}\" \
export TA_MODE TA_LLM_PROVIDER TA_QUICK_MODEL TA_DEEP_MODEL \
  TA_BACKEND_URL TA_API_KEY_ENV TA_API_KEY_RAW; \
export PATH=/opt/venv/bin:\$PATH; exec python3 /opt/ta-shim/ta_shim.py"
curl -s http://127.0.0.1:18788/ready
curl -s -X POST http://127.0.0.1:18788/v1/chat/completions \
  -H "Authorization: Bearer e2e-token" -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"Analyze NVDA on 2026-11-19"}],"stream":false}'
# then poll: curl -s http://127.0.0.1:18788/v1/ta/status -H "Authorization: Bearer e2e-token"
```

(In production the TA_* header lines come from the provisioner's bootstrap —
the inline form above reproduces them so the e2e needs no provisioner.)
