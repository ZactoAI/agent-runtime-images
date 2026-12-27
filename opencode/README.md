# OpenCode runtime image

[OpenCode](https://github.com/anomalyco/opencode) (MIT), pinned by version and
sha256, with git, ripgrep, Node and Python, behind Zacto's gateway shim
(`shim/oc_shim.py`, stdlib only). Its header says what it serves on 18789.

| Variable | |
|---|---|
| `OPENCLAW_GATEWAY_TOKEN` | the token every request but `/ready` needs |
| `OC_PROVIDER`, `OC_MODEL`, `OC_API_KEY` | the model |
| `OC_BASE_URL` | set for an OpenAI-compatible provider OpenCode does not know |
| `OC_STATE_DIR` | the workspace, the conversation and `mcp.json` (default `~/.opencode-agent`) |
| `CLAWUP_TOOL_MANDATES=1`, `CLAWUP_API_URL` | ask Zacto before each tool call (`shim/mandates.js`) |

Published as `ghcr.io/zactoai/opencode:<OC_VERSION>-<OPENCODE_REVISION>`, which
must match Zacto's `backend/bot_runtimes.json`. To change the version, take both
checksums from the release's `SHA256SUMS`.

Test: `docker build -t oc:test opencode && OC_IMAGE=oc:test python3 -m unittest -v opencode/tests/test_image.py`
