"""Plan Hyperliquid actions with the agent's own model.

Runs under TradingAgents' Python (/opt/venv), so it reaches the model the
analysis uses, by the same TRADINGAGENTS_* settings (its deep-think tier,
through TradingAgents' own client factory). The shim gives it, as JSON on
stdin: the owner's instruction or the finished analysis, the account's
state, the mandates in force and the SDK methods a plan may call. It prints
one JSON object: {"ok", "steps", "note"} or {"ok": false, "message"}.

The plan is only a proposal. hl_trade.py runs it step by step, and Zacto
signs a step only if every mandate bound to the agent allows it; nothing
here decides what is allowed. `prompt` and `read_plan` use the standard
library only, so they are tested without TradingAgents.
"""
from __future__ import annotations

import json
import re
import sys

MAX_REPORT_CHARS = 12000

SYSTEM = """You operate a Hyperliquid account for its owner, through the official \
Hyperliquid Python SDK's Exchange object. You answer with one JSON object and nothing else:
{"steps": [{"method": "<an Exchange method>", "args": {<its keyword arguments>}, "why": "<a few words>"}],
 "note": "<one or two sentences for the owner: what you do and why, or why nothing>"}

How a plan runs:
- Steps run in order. Each is signed only if every one of the owner's mandates allows it; a refused or \
failed step stops the plan, so put what the rest depends on first (leverage before the order, the entry \
before its take-profit and stop-loss).
- The mandates are listed with the sentence each enforces. Stay within them: an order's value is its \
limit price times its size, in the quote currency.
- Plan only what the instruction or the analysis calls for. An empty list of steps is a valid plan.

The methods and their arguments:
- Any method listed under "methods", with keyword arguments as its signature names them. Sizes (sz) are in \
coin units, prices in the quote currency, as numbers; they are rounded to what Hyperliquid takes.
- order_type is {"limit": {"tif": "Gtc"}} (resting), {"limit": {"tif": "Alo"}} (post-only), \
{"limit": {"tif": "Ioc"}} (immediate), or {"trigger": {"triggerPx": <price>, "isMarket": true, \
"tpsl": "tp" or "sl"}} for a take-profit or stop-loss.
- An order request in bulk_orders is {"coin", "is_buy", "sz", "limit_px", "order_type", "reduce_only"}; \
grouping "normalTpsl" sends an entry with its take-profit and stop-loss.
- market_open and market_close send an immediate order 5% (slippage) through the mid price.
- Money is sent from where it is: usd_transfer(amount, destination) sends USDC from perps (up to \
perps.withdrawable); spot_transfer(amount, destination, token) sends a spot balance, token as that \
balance's "token" names it ("USDC:0x…"); usd_class_transfer(amount, to_perp) moves USDC between spot \
and perps. Amounts are numbers in the token's units.
- A coin is named as Hyperliquid names it: perpetuals by name (BTC), spot pairs as "BASE/QUOTE" or "@<index>".
- {"method": "raw", "args": {"action": {...}}} sends an exchange action as Hyperliquid's API takes it, \
for anything no method sends; {"method": "wait", "args": {"seconds": N}} waits between steps (a TWAP is \
several priced orders with waits between them).
"""


def prompt(ask: dict) -> list[tuple[str, str]]:
    """The model's messages for one plan: the system rules, then the ask."""
    shown = {
        "account": ask.get("context"),
        "mandates": ask.get("mandates"),
        "methods": ask.get("methods"),
    }
    if ask.get("instruction"):
        task = f"The owner asks: {ask['instruction']}"
    else:
        analysis = ask.get("analysis") or {}
        report = str(analysis.get("report") or "")[-MAX_REPORT_CHARS:]
        task = (
            f"An analysis of {analysis.get('ticker')} for {analysis.get('date')} has finished with the rating "
            f"{analysis.get('rating') or 'unknown'}. Act on it in this account if it calls for it, sized within "
            f"the mandates; otherwise plan nothing. The end of its report:\n{report}"
        )
    return [("system", SYSTEM), ("human", json.dumps(shown, ensure_ascii=False) + "\n\n" + task)]


def text_of(answer) -> str:
    """The text of a chat model's answer (a string, or a list of content blocks)."""
    content = getattr(answer, "content", answer)
    if isinstance(content, list):
        return "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
    return str(content or "")


def read_plan(text: str) -> dict:
    """{"ok", "steps", "note"} from the model's answer: its one JSON object,
    in a code fence or not. Steps are checked again when they run."""
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    candidate = fenced.group(1) if fenced else text[text.find("{"): text.rfind("}") + 1]
    try:
        plan = json.loads(candidate)
    except ValueError:
        return {"ok": False, "message": "the model's plan is not JSON"}
    if not isinstance(plan, dict) or not isinstance(plan.get("steps", []), list):
        return {"ok": False, "message": "the model's plan has no list of steps"}
    steps = [s for s in plan.get("steps", []) if isinstance(s, dict)]
    return {"ok": True, "steps": steps, "note": str(plan.get("note") or "")[:600]}


def main() -> int:
    try:
        ask = json.loads(sys.stdin.read() or "{}")
        from tradingagents.default_config import build_default_config
        from tradingagents.llm_clients.factory import create_tier_client

        llm = create_tier_client(build_default_config(), "deep").get_llm()
        result = read_plan(text_of(llm.invoke(prompt(ask))))
    except Exception as e:  # one JSON line, whatever happens
        result = {"ok": False, "message": f"{type(e).__name__}: {e}"[:500]}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
