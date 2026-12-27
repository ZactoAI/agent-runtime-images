"""DeerFlow's guardrail provider for an agent with mandates: asks Zacto, before
each tool call (a helper's and a connected app's included), whether the mandates
its owner bound it to allow it.

Anything but an allow refuses the call: a refusal, an error, no answer. DeerFlow
refuses it too when this raises (`fail_closed`).
"""
import asyncio
import hashlib
import json
import os
import urllib.error
import urllib.request
import uuid

from deerflow.guardrails.provider import GuardrailDecision, GuardrailReason

LIMIT = 64 * 1024


def parameters(value):
    """Arguments too large to send are sent as their hash and size."""
    value = value if isinstance(value, dict) else {"input": value}
    raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str).encode()
    if len(raw) <= LIMIT:
        return json.loads(raw)
    return {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def name_of(request):
    """The tool's name as mandates know it: a connected app's is mcp__APP__TOOL
    (DeerFlow's own APP_TOOL does not say where the app's name ends)."""
    metadata = getattr(request.tool_identity, "metadata", None) or {}
    app = (metadata.get("deerflow_mcp_source") or {}).get("server_name")
    if app and request.tool_name.startswith(app + "_"):
        return f"mcp__{app}__{request.tool_name[len(app) + 1:]}"
    return request.tool_name


class Mandates:
    name = "zacto-mandates"

    def __init__(self, **_):
        self.api = os.environ.get("CLAWUP_API_URL", "").strip().rstrip("/")
        self.token = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "").strip()

    def evaluate(self, request):
        why = self.refusal(name_of(request), request.tool_input)
        return GuardrailDecision(allow=why is None, reasons=[GuardrailReason("mandates", why or "")])

    async def aevaluate(self, request):
        return await asyncio.to_thread(self.evaluate, request)

    def refusal(self, tool, arguments):
        if not self.api or not self.token:
            return "this agent cannot reach Zacto to ask its mandates"
        body = json.dumps({"id": str(uuid.uuid4()), "tool": tool, "arguments": parameters(arguments)}).encode()
        request = urllib.request.Request(self.api + "/api/v1/runtime/mandates/decide", body, {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
            # Named, so Zacto's edge doesn't take it for an unknown bot.
            "User-Agent": "clawup-mandates/1.0 (deerflow)",
        })
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except OSError:
            return "Zacto did not answer, so the tool call is refused"
        try:
            answer = json.loads(raw)
        except ValueError:
            answer = None
        answer = answer if isinstance(answer, dict) else {}
        if status == 200 and answer.get("decision") == "allow":
            return None
        refused = [f"{d.get('mandate')}: {', '.join(d.get('reason_codes') or []) or 'refused'}"
                   for d in answer.get("decisions") or []
                   if isinstance(d, dict) and d.get("applies") is not False and d.get("decision") != "allow"]
        return f"{tool} is not allowed ({'; '.join(refused) or answer.get('message') or answer.get('error') or f'status {status}'})"
