#!/usr/bin/env python3
"""Codex's PreToolUse hook: asks Zacto, before each tool call (a connected app's
included), whether the mandates this agent's owner bound it to allow it.

Exit 0 lets the call go on and exit 2 refuses it, with the reason on stderr for
the model. Codex refuses it too when this can't run or takes too long
(requirements.toml, onFailure). An agent with no mandates asks nothing.
"""
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
import uuid

LIMIT = 64 * 1024


def refuse(why):
    print("Mandates: " + why, file=sys.stderr)
    sys.exit(2)


def parameters(value):
    """Arguments too large to send are sent as their hash and size."""
    value = value if isinstance(value, dict) else {"input": value}
    raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
    if len(raw) <= LIMIT:
        return value
    return {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def main():
    if os.environ.get("CLAWUP_TOOL_MANDATES") != "1":
        return
    call = json.load(sys.stdin)
    tool = call["tool_name"]
    api = os.environ.get("CLAWUP_API_URL", "").strip().rstrip("/")
    token = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "").strip()
    if not api or not token:
        refuse("this agent cannot reach Zacto to ask its mandates.")
    body = json.dumps({"id": str(uuid.uuid4()), "tool": tool, "arguments": parameters(call.get("tool_input"))})
    request = urllib.request.Request(api + "/api/v1/runtime/mandates/decide", body.encode(), {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        # Named, so Zacto's edge doesn't take it for an unknown bot.
        "User-Agent": "clawup-mandates/1.0 (codex)",
    })
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except OSError:
        refuse("Zacto did not answer, so the tool call is refused.")
    try:
        answer = json.loads(raw)
    except ValueError:
        answer = {}
    answer = answer if isinstance(answer, dict) else {}
    if status == 200 and answer.get("decision") == "allow":
        return
    refused = [f"{d.get('mandate')}: {', '.join(d.get('reason_codes') or []) or 'refused'}"
               for d in answer.get("decisions") or []
               if isinstance(d, dict) and d.get("applies") is not False and d.get("decision") != "allow"]
    refuse(f"{tool} is not allowed ({'; '.join(refused) or answer.get('message') or answer.get('error') or f'status {status}'}).")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # anything unexpected refuses the call
        refuse(f"the mandates could not be asked ({type(e).__name__}).")
