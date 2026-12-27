#!/usr/bin/env python3
"""Goose's PreToolUse hook: has the shim ask Zacto, before each tool call (a
connected app's and a helper's included), whether the mandates this agent's
owner bound it to allow it. The shim holds the token; Goose doesn't.

Exit 0 lets the call go on and exit 2 refuses it, with the reason on stderr for
the model. Goose refuses it too when this can't run or takes too long
(hooks.json, on_failure).
"""
import json
import os
import sys
import urllib.request


def main():
    call = json.load(sys.stdin)
    body = json.dumps({"tool": call["tool_name"], "arguments": call.get("tool_input")}).encode()
    port = int(os.environ.get("GS_LOCAL_PORT", "18790"))
    request = urllib.request.Request(f"http://127.0.0.1:{port}/decide", body, {"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=16) as response:
        answer = json.load(response)
    if answer["allow"] is not True:
        raise PermissionError(answer.get("why") or "refused")


if __name__ == "__main__":
    try:
        main()
    except PermissionError as e:
        print(f"Mandates: {e}", file=sys.stderr)
        sys.exit(2)
    except Exception as e:  # anything unexpected refuses the call
        print(f"Mandates: they could not be asked ({type(e).__name__}).", file=sys.stderr)
        sys.exit(2)
