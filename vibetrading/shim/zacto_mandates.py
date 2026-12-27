"""Asks Zacto, before each tool call (a connected app's included), whether the
mandates this agent's owner bound it to allow it.

`ToolRegistry.execute` calls `refusal` (put there by patch.py) after its own
policy, in whichever process runs the tool. Anything but an allow refuses the
call: a refusal, an error, no answer. An agent with no mandates asks nothing.
"""
import hashlib
import json
import os
import urllib.error
import urllib.request
import uuid

LIMIT = 64 * 1024
# They only change which tools and how much of the conversation the model sees.
# The tool that is found is asked about by its own name.
NOT_ASKED = frozenset({"load_tools", "compact"})


def tool_name(tool):
    """A connected app's tool as `mcp__APP__TOOL`; any other by its own name.
    A helper's tools are wrapped, and pass the app's spec through."""
    spec = getattr(tool, "_spec", None)
    server, remote = getattr(spec, "server_name", None), getattr(spec, "remote_name", None)
    return f"mcp__{server}__{remote}" if server and remote else str(tool.name)


def parameters(value):
    """Arguments too large to send are sent as their hash and size."""
    raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str).encode()
    if len(raw) <= LIMIT:
        return json.loads(raw)
    return {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def refusal(tool, params):
    """Why the call is refused, or None when it may run."""
    if os.environ.get("CLAWUP_TOOL_MANDATES") != "1":
        return None
    try:
        name = tool_name(tool)
        return None if name in NOT_ASKED else ask(name, params)
    except Exception as e:  # anything unexpected refuses the call
        return f"Mandates: the mandates could not be asked ({type(e).__name__})."


def ask(name, params):
    api = os.environ.get("CLAWUP_API_URL", "").strip().rstrip("/")
    token = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "").strip()
    if not api or not token:
        return "Mandates: this agent cannot reach Zacto to ask its mandates."
    body = json.dumps({"id": str(uuid.uuid4()), "tool": name, "arguments": parameters(params or {})})
    request = urllib.request.Request(api + "/api/v1/runtime/mandates/decide", body.encode(), {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        # Named, so Zacto's edge doesn't take it for an unknown bot.
        "User-Agent": "clawup-mandates/1.0 (vibetrading)",
    })
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except OSError:
        return "Mandates: Zacto did not answer, so the tool call is refused."
    try:
        answer = json.loads(raw)
    except ValueError:
        answer = {}
    answer = answer if isinstance(answer, dict) else {}
    if status == 200 and answer.get("decision") == "allow":
        return None
    refused = [f"{d.get('mandate')}: {', '.join(d.get('reason_codes') or []) or 'refused'}"
               for d in answer.get("decisions") or []
               if isinstance(d, dict) and d.get("applies") is not False and d.get("decision") != "allow"]
    return f"Mandates: {name} is not allowed ({'; '.join(refused) or answer.get('message') or answer.get('error') or f'status {status}'})."
