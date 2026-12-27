#!/usr/bin/env python3
"""What the image changes in Vibe-Trading's source, at build time:

1. No order can leave. The broker tools and the live-trading routes are gone,
   and every function that would place, change or cancel an order at a broker
   raises, so no setting, prompt, plugin or script brings live trading back.
2. The registry asks the agent's mandates before each tool call
   (shim/zacto_mandates.py). Every tool a model asks for, in the conversation,
   by a helper, in a desk run or in a worker process, runs in
   `ToolRegistry.execute`.

3. For the shim: a route that says what is loaded and still at work
   (shim/zacto_api.py), a conversation can be taken back to a message that
   follows a stopped or failed answer, and a desk run hands over its report.

It fails the build when the source is not what it expects: read the changes in
a new version before moving these.
"""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
REFUSED = "Live trading is not part of this agent: it researches, backtests and trades on paper."
#: What changes something at a broker, by the function's name.
ORDER = re.compile(r"^_?(place|cancel|close|edit|modify|replace|submit|amend|copy|create)_|^etoro_copy|^(buy|sell)$")


def replace(path, old, new):
    file = ROOT / path
    text = file.read_text()
    if text.count(old) != 1:
        sys.exit(f"patch: {path} has changed: {old.strip().splitlines()[0]!r}")
    file.write_text(text.replace(old, new))


def disable(path, wanted):
    """Has each function `wanted` names raise as its first act."""
    file = ROOT / path
    lines = file.read_text().splitlines(keepends=True)
    found = []
    for node in ast.walk(ast.parse("".join(lines))):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and wanted(node.name):
            found.append(node)
    for node in sorted(found, key=lambda n: -n.body[0].lineno):
        first = node.body[0]
        if first.lineno == node.lineno:  # def f(): return ...
            sys.exit(f"patch: {path}: {node.name} is on one line")
        lines.insert(first.lineno - 1, " " * first.col_offset + f"raise PermissionError({REFUSED!r})\n")
    text = "".join(lines)
    ast.parse(text)
    file.write_text(text)
    return [n.name for n in found]


# 1. Live trading.
for tool in ("trading_connector_tool", "propose_mandate_tool"):
    (ROOT / f"src/tools/{tool}.py").unlink()
services = disable("src/trading/service.py", lambda n: n in {
    "place_order", "cancel_order", "close_position", "cancel_close_order", "edit_position_stops", "_close_etoro_position",
    "etoro_copy_start", "etoro_copy_close", "_route_sdk_write", "_write_config", "_sdk_module", "_call_remote"})
assert len(services) == 12, services
assert len(disable("src/live/sdk_order_gate.py", lambda n: n in {"execute_live_order", "execute_live_action"})) == 2
assert disable("src/live/order_guard.py", lambda n: n == "execute") == ["execute"]
assert disable("src/live/runtime/runner.py", lambda n: n == "__init__")
off = [n for file in sorted((ROOT / "src/trading/connectors").rglob("*.py"))
       for n in disable(file.relative_to(ROOT), ORDER.match)]
assert off.count("place_order") >= 18 and off.count("cancel_order") >= 18, off
replace("api_server.py", "from src.api.live_routes import register_live_routes  # noqa: E402\nregister_live_routes(app)\n", "")

# 2. Mandates.
replace("src/agent/tools.py", """                return json.dumps({"status": "error", "skipped": True, "error": reason})
            context = durable_context.get()
""", """                return json.dumps({"status": "error", "skipped": True, "error": reason})
            refusal = zacto_mandates.refusal(tool, params)
            if refusal is not None:
                return json.dumps({"status": "error", "skipped": True, "error_code": "mandate_refused", "error": refusal}, ensure_ascii=False)
            context = durable_context.get()
""")
replace("src/agent/tools.py", "from src.product.tool_policy import ToolPolicy\n",
        "from src import zacto_mandates\nfrom src.product.tool_policy import ToolPolicy\n")
# A tool is asked about, and run, in the process its conversation is in: a second
# one that took it over would ask again.
replace("src/agent/tools.py", "            if context and context[0] == name:\n", "            if False and context and context[0] == name:\n")

# 3. For the shim.
replace("api_server.py", "from src.api.auth_routes import register_auth_routes  # noqa: E402\n",
        "from src.zacto_api import register_zacto_routes  # noqa: E402\nregister_zacto_routes(app, require_auth)\n"
        "from src.api.auth_routes import register_auth_routes  # noqa: E402\n")
replace("src/session/service.py", """        if end.get("status") != "completed":
            raise ValueError(f"Turn {turn_id} is not completed")
""", "")
# A desk run that ended hands its report to the conversation, which has no panel to open.
replace("src/tools/desk_runs_tool.py", """        "elapsed_seconds": elapsed, "panel_url": f"/desk/runs/{view.run_id}",
    }
""", """        "elapsed_seconds": elapsed, "report": (view.report_markdown or "")[:7000],
    }
""")
print("patch: off at brokers:", len(off), "functions")
