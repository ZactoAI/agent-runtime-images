"""Tests for the owner's panel (a chat request with a `panel` object; Zacto's
design/agent-panel.md): what it shows and what the mandates let the agent
do, read only: the panel moves no funds. Stdlib only: a stand-in Zacto and a
stand-in Hyperliquid on localhost, so nothing reaches the network."""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SHIM_DIR = Path(__file__).resolve().parent.parent / "shim"
sys.path.insert(0, str(SHIM_DIR))
import hl_trade as t  # noqa: E402

_spec = importlib.util.spec_from_file_location("ta_shim", SHIM_DIR / "ta_shim.py")
shim = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shim)

FAKE_CLI = Path(__file__).resolve().parent / "fake_tradingagents.py"
ADDRESS = "0x" + "ab" * 20
OWNER = "0x" + "Cd" * 20
NOWHERE = "http://127.0.0.1:9"  # nothing listens


def trade_limit(name="hl-trading-test", order=5000, venues=()):
    return {"name": name, "template": "trade-limit", "revoked": False, "summary": "s",
            "params": {"symbols": [], "venues": list(venues), "max_order_cents": order, "daily_limit_cents": 20000},
            "state": {"day": 0, "traded": 0}}


class StandIns:
    """Zacto's runtime wallet routes and Hyperliquid's /info,
    on one localhost server. What the agent sends is recorded; the answers
    are set per test."""

    def __init__(self):
        self.seen = []
        self.wallet = (200, {"address": ADDRESS})
        self.mandates = (200, {"mandates": []})
        self.perps = {"marginSummary": {"accountValue": "12.5"}, "withdrawable": "10.25",
                      "assetPositions": [{"position": {"coin": "BTC", "szi": "0.001"}},
                                         {"position": {"coin": "ETH", "szi": "0.0"}}]}
        self.spot = {"balances": [{"coin": "USDC", "total": "3.5", "hold": "0.5"},
                                  {"coin": "HYPE", "total": "2.0", "hold": "0"},
                                  {"coin": "PURR", "total": "0.0", "hold": "0"}]}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                outer.seen.append(("GET", self.path, self.headers.get("Authorization"), None))
                if self.path == "/api/v1/runtime/wallet":
                    self.answer(*outer.wallet)
                elif self.path == "/api/v1/runtime/mandates":
                    self.answer(*outer.mandates)
                else:
                    self.answer(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.seen.append(("POST", self.path, self.headers.get("Authorization"), body))
                if self.path == "/info":
                    self.answer(200, outer.perps if body["type"] == "clearinghouseState" else outer.spot)
                else:
                    self.answer(404, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def posted(self, path):
        return [body for method, p, _auth, body in self.seen if method == "POST" and p == path]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class PanelCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ta-panel-test-")
        self.stand = StandIns()
        self.old = (t.CLAWUP_API_URL, t.BASE_URL, t.TESTNET_URL, t.ACCOUNT, os.environ.get("OPENCLAW_GATEWAY_TOKEN"),
                    shim.DATA_ROOT)
        t.CLAWUP_API_URL = t.BASE_URL = self.stand.url
        t.TESTNET_URL = NOWHERE  # a test that trades on testnet points it at the stand-in
        t.ACCOUNT = ""
        os.environ["OPENCLAW_GATEWAY_TOKEN"] = "gw-token"
        shim.DATA_ROOT = self.tmp

    def tearDown(self):
        self.stand.close()
        (t.CLAWUP_API_URL, t.BASE_URL, t.TESTNET_URL, t.ACCOUNT, token, shim.DATA_ROOT) = self.old
        if token is None:
            os.environ.pop("OPENCLAW_GATEWAY_TOKEN", None)
        else:
            os.environ["OPENCLAW_GATEWAY_TOKEN"] = token
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def items(panel):
        return [item for section in panel["sections"] for item in section["items"]]

    @staticmethod
    def section(panel, title):
        return next(s["items"] for s in panel["sections"] if s["title"] == title)

    def on_testnet(self):
        """Hyperliquid's testnet is the stand-in; mainnet is nowhere."""
        t.TESTNET_URL, t.BASE_URL = self.stand.url, NOWHERE
        self.stand.mandates = (200, {"mandates": [trade_limit(venues=[t.TESTNET_HOST])]})



class Shows(PanelCase):
    def test_the_wallet_and_its_funds(self):
        panel = shim.panel_view("en")
        self.assertEqual(panel["title"], "Trading")
        self.assertEqual([s["title"] for s in panel["sections"]], ["Wallet on Hyperliquid", "Trading"])
        items = self.items(panel)
        self.assertIn({"type": "copy", "label": "Address", "value": ADDRESS}, items)
        self.assertEqual(next(i for i in items if i.get("label") == "Perps")["value"], "12.5 USDC")
        self.assertEqual(next(i for i in items if i.get("label") == "Withdrawable")["value"], "10.25 USDC")
        self.assertEqual(next(i for i in items if i.get("label") == "Spot")["value"], "3 USDC")  # 0.5 on hold
        self.assertIn(shim._text("The agent can move funds between spot and perps, as its mandates allow.", "muted"), items)
        self.assertEqual(next(i for i in items if i.get("label") == "Positions")["value"], "BTC 0.001")
        self.assertEqual(next(i for i in items if i.get("label") == "Other spot")["value"], "HYPE 2.0")
        self.assertTrue(any("lands in perps" in i.get("text", "") for i in items))
        # Read only: nothing to set and no button.
        self.assertFalse([i for i in items if i["type"] in ("input", "toggle", "button")])
        self.assertEqual([i["type"] for i in self.section(panel, "Trading")], ["text"])  # no trading mandate
        self.assertEqual({i["type"] for i in items} - {"text", "value", "copy", "input", "toggle", "button"}, set())
        # Balances were read for the wallet's own account.
        users = {b["user"] for b in self.stand.posted("/info")}
        self.assertEqual(users, {ADDRESS})

    def test_no_spot_usdc_is_not_shown(self):
        self.stand.spot = {"balances": [{"coin": "USDC", "total": "0.5", "hold": "0.5"}]}
        items = self.items(shim.panel_view("en"))
        self.assertFalse([i for i in items if i.get("label") == "Spot"])
        self.assertFalse([i for i in items if "spot USDC" in i.get("text", "")])

    def test_in_the_owners_language(self):
        panel = shim.panel_view("zh")
        self.assertEqual(panel["title"], "交易")
        self.assertEqual(shim.panel_view("fr")["title"], "Trading")
        values = dict(reason="r", amount="1", to="0x", account="0x", what="w", usd="$1", names="n",
                      coins="BTC", where="on Hyperliquid", ticker="BTC-USD", date="2026-12-15",
                      elapsed="01:00", decision="Buy", done="1")
        for key, texts in shim.PANEL_TEXT.items():
            self.assertEqual(len(texts), 3, key)
            for locale in shim.LOCALES:
                shim.tr(locale, key, **values)
        for text in [x for texts in shim.PANEL_TEXT.values() for x in texts]:
            self.assertNotIn("Fleet", text)

    def test_no_wallet_yet(self):
        self.stand.wallet = (409, {"error": "WALLET_NOT_CREATED", "message": "no wallet yet"})
        panel = shim.panel_view("en")
        texts = [i["text"] for i in self.items(panel) if i["type"] == "text"]
        self.assertIn("The wallet is not ready yet; try again shortly.", texts)
        self.assertEqual([s["title"] for s in panel["sections"]], ["Wallet on Hyperliquid", "Trading"])
        self.assertNotIn("before_delete", panel)
        self.assertEqual(shim.tr("zh", "no_wallet"), "钱包还没准备好，请稍后再试。")

    def test_zacto_unreachable_is_not_a_missing_wallet(self):
        t.CLAWUP_API_URL = NOWHERE
        panel = shim.panel_view("en")
        texts = [i for i in self.items(panel) if i["type"] == "text"]
        self.assertEqual(texts[0]["tone"], "error")
        self.assertIn("unreachable", texts[0]["text"])
        (trading,) = self.section(panel, "Trading")
        self.assertEqual(trading["tone"], "error")
        self.assertIn("cannot be read from Zacto", trading["text"])

    def test_hyperliquid_unreachable_still_answers(self):
        t.BASE_URL = NOWHERE
        panel = shim.panel_view("en")
        self.assertIn("The balance cannot be read", " ".join(i.get("text", "") for i in self.items(panel)))
        self.assertEqual([s["title"] for s in panel["sections"]], ["Wallet on Hyperliquid", "Trading"])

    def test_trading_for_another_account_moves_nothing_from_here(self):
        t.ACCOUNT = OWNER
        panel = shim.panel_view("en")
        self.assertEqual([s["title"] for s in panel["sections"]], ["Wallet on Hyperliquid", "Trading"])
        # The account's funds are shown; the wallet's own are what a delete would lose.
        self.assertEqual({b["user"] for b in self.stand.posted("/info")}, {OWNER, ADDRESS})
        self.assertIn("before_delete", panel)


class BeforeDelete(PanelCase):
    """`before_delete`: what the console says, and stops a delete on, while the
    wallet holds anything."""

    def empty(self):
        self.stand.perps = {"marginSummary": {"accountValue": "0.009"}, "withdrawable": "0.009", "assetPositions": []}
        self.stand.spot = {"balances": [{"coin": "USDC", "total": "0", "hold": "0"},
                                        {"coin": "PURR", "total": "0.0", "hold": "0"}]}

    def test_funds_positions_and_coins(self):
        self.assertEqual(shim.panel_view("en")["before_delete"],
                         "This agent's wallet still holds 15.5 USDC, an open BTC position and 2.0 HYPE on Hyperliquid. "
                         "Have the agent send it out first, in chat (say \"trade send 5 USDC to 0x…\", under a mandate "
                         "that allows the transfer): once the agent is deleted, it can't send it back.")
        self.assertEqual(shim.panel_view("zh")["before_delete"],
                         "这个 Agent 的钱包在 Hyperliquid 上还有 15.5 USDC、BTC 的持仓、2.0 HYPE。"
                         "请先在聊天里让 Agent 转出（例如“交易 把 5 USDC 转到 0x…”，需要有允许这笔转账的授权）："
                         "Agent 删除后，这些资金就无法再转回。")
        self.assertTrue(shim.panel_view("es")["before_delete"].startswith(
            "La billetera de este agente aún tiene 15.5 USDC, una posición abierta en BTC y 2.0 HYPE en Hyperliquid."))

    def test_usdc_alone_or_a_position_alone(self):
        self.empty()
        self.stand.perps["marginSummary"]["accountValue"] = "0.01"
        self.assertIn("holds 0.01 USDC on Hyperliquid.", shim.panel_view("en")["before_delete"])
        self.empty()
        self.stand.perps["assetPositions"] = [{"position": {"coin": "ETH", "szi": "-0.1"}},
                                             {"position": {"coin": "SOL", "szi": "2"}}]
        self.assertIn("holds open ETH and SOL positions on Hyperliquid.", shim.panel_view("en")["before_delete"])

    def test_absent_when_empty(self):
        self.empty()
        self.assertNotIn("before_delete", shim.panel_view("en"))

    def test_unreadable_holdings(self):
        t.BASE_URL = NOWHERE
        self.assertEqual(shim.panel_view("en")["before_delete"],
                         "This agent's wallet could not be checked for funds on Hyperliquid. "
                         "Check it before deleting the agent.")
        self.assertEqual(shim.panel_view("zh")["before_delete"],
                         "无法确认这个 Agent 的钱包在 Hyperliquid 上是否还有资金。删除 Agent 前请先确认。")

    def test_on_the_plans_network(self):
        self.on_testnet()
        self.assertIn("on Hyperliquid testnet.", shim.panel_view("en")["before_delete"])


class Trading(PanelCase):
    """The Trading section: read only, what the mandates make the agent do."""

    def trading(self, locale="en"):
        return self.section(shim.panel_view(locale), shim.tr(locale, "trading"))

    def test_by_a_trading_mandate(self):
        self.stand.mandates = (200, {"mandates": [trade_limit()]})
        items = self.trading()
        self.assertEqual(items[0], shim._text(
            "After each analysis, and when you instruct it in chat (\"trade …\"), the agent's model plans what to "
            "do on Hyperliquid: any order (long, short, resting, take-profit, stop-loss), leverage, margin, spot, "
            "moves between spot and perps. Each step is signed only if every bound mandate allows it."))
        self.assertEqual((items[1]["label"], items[1]["value"]), ("Largest order", "$50 (mandate hl-trading-test)"))
        self.assertEqual(items[2], shim._text(
            "Zacto checks each step against every mandate bound to the agent (limits, daily total, network, symbols) "
            "and refuses what they don't allow; the rest of that plan is then not sent.", "muted"))
        self.assertEqual(len(items), 3)
        self.assertFalse([i for i in items if i["type"] in ("input", "toggle", "button")])
        zh = self.trading("zh")
        self.assertTrue(zh[0]["text"].startswith("每次分析结束后，以及你在聊天里用「交易 …」下指令时"), zh[0]["text"])
        self.assertEqual((zh[1]["label"], zh[1]["value"]), ("单笔上限", "$50（授权 hl-trading-test）"))

    def test_on_testnet(self):
        self.on_testnet()
        panel = shim.panel_view("en")
        self.assertEqual(panel["sections"][0]["title"], "Wallet on Hyperliquid testnet")
        self.assertIn("plans what to do on Hyperliquid testnet:", self.section(panel, "Trading")[0]["text"])
        # Its balances are testnet's.
        perps = next(i for i in self.items(panel) if i.get("label") == "Perps")
        self.assertEqual(perps["value"], "12.5 USDC")
        self.assertTrue(any("on Hyperliquid testnet (Send" in i.get("text", "") for i in self.items(panel)))
        self.assertEqual(shim.panel_view("zh")["sections"][0]["title"], "Hyperliquid 测试网钱包")

    def test_without_a_mandate(self):
        self.assertEqual(self.trading(), [shim._text(
            "No mandate is bound, so the agent does nothing on Hyperliquid. Bind one (Trade listed symbols, for one) "
            "to the agent to let it act.", "warning")])
        self.assertEqual(self.trading("zh")[0]["text"],
                         "没有绑定授权，Agent 不会在 Hyperliquid 上做任何操作。给它绑定授权（比如 Trade listed symbols）后才会操作。")

    def test_mandates_that_cannot_be_read(self):
        self.stand.mandates = (503, {"error": "MANDATE_UNAVAILABLE", "message": "The mandates cannot be read now"})
        (item,) = self.trading()
        self.assertEqual(item, shim._text("The agent's mandates cannot be read from Zacto, so it does nothing: "
                                          "The mandates cannot be read now", "error"))
        self.assertTrue(self.trading("zh")[0]["text"].startswith("读不到这个 Agent 的授权，所以它什么都不做："))


class MovesNoFunds(PanelCase):
    """The panel has no action: money leaves the wallet only through the
    agent, as a mandate allows."""

    def test_no_action_asks_or_sends_anything(self):
        for action, inputs in (("withdraw", {"amount": "1", "to": OWNER}), ("burn", {})):
            status, answer = shim.panel_act(action, inputs, "en")
            self.assertEqual((status, answer["message"]), (400, "There is no such action."))
        self.assertEqual(self.stand.seen, [])

    def test_amounts(self):
        self.assertEqual(t.micro("12.3456789"), 12_345_678)
        self.assertEqual(t.micro("-0.5"), -500_000)
        self.assertEqual(t.micro(None), 0)
        self.assertEqual(t.shown(12_500_000), "12.5")
        self.assertEqual(t.shown(3_000_000), "3")
        self.assertEqual(t.shown(0), "0")


class ChatCase(PanelCase):
    """A shim served over HTTP, with the stand-in CLI."""

    def setUp(self):
        super().setUp()
        os.environ["TA_BIN"] = str(FAKE_CLI)
        os.environ["TA_FAKE_SECONDS"] = "3"
        self.old_shim = (shim.SLOT, shim.GATEWAY_TOKEN)
        shim.SLOT, shim.GATEWAY_TOKEN = shim.RunSlot(), "test-token"
        self.server = shim.ThreadingHTTPServer(("127.0.0.1", 0), shim.Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        run = shim.SLOT.get()
        if run is not None and run.proc is not None and run.proc.poll() is None:
            run.proc.kill()
        self.server.shutdown()
        self.server.server_close()
        shim.SLOT, shim.GATEWAY_TOKEN = self.old_shim
        for key in ("TA_BIN", "TA_FAKE_SECONDS"):
            os.environ.pop(key, None)
        super().tearDown()

    def post(self, body):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_address[1]}/v1/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Authorization": "Bearer test-token", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)



class OverChat(ChatCase):
    """The panel arrives on /v1/chat/completions, and is answered even while
    an analysis runs."""

    def test_answered_during_an_analysis_and_never_a_message(self):
        status, _ = self.post({"messages": [{"role": "user", "content": "Analyze BTC-USD on 2026-11-20"}]})
        self.assertEqual(status, 200)
        self.assertEqual(shim.SLOT.get().status, "running")
        started = time.time()
        status, panel = self.post({"model": "panel", "messages": [], "stream": False, "panel": {"locale": "es"}})
        self.assertLess(time.time() - started, 2)
        self.assertEqual(status, 200)
        self.assertEqual(panel["title"], "Trading")
        self.assertNotIn("choices", panel)
        self.assertEqual(shim.SLOT.get().ticker, "BTC-USD")  # the panel started nothing
        status, answer = self.post({"messages": [], "panel": {"action": "withdraw", "locale": "zh",
                                                              "inputs": {"amount": "1", "to": OWNER}}})
        self.assertEqual((status, answer["message"]), (400, "没有这个操作。"))
        status, answer = self.post({"messages": [], "panel": {"action": "save", "inputs": {"order_usd": "12"}}})
        self.assertEqual((status, answer["message"]), (400, "There is no such action."))

    def test_a_trade_request_starts_an_analysis_that_decides(self):
        status, answer = self.post({"messages": [{"role": "user", "content": "sell my ETH"}], "stream": False})
        self.assertEqual(status, 200)
        self.assertEqual(shim.SLOT.get().ticker, "ETH-USD")
        content = answer["choices"][0]["message"]["content"]
        self.assertTrue(content.endswith("\nWhat it does on Hyperliquid, if anything, follows the analysis, "
                                         "within your mandates."), content)

    def test_a_trade_instruction_is_planned_not_analyzed(self):
        job = shim.TradeJob("instruction")
        job.status, job.note, job.result = "done", "Short BTC.", "1 of 1 steps done"
        with mock.patch.object(shim.TRADES, "start", lambda why, **ask: (job, True)) as _:
            status, answer = self.post({"messages": [{"role": "user", "content": "trade short 0.01 BTC"}],
                                        "stream": False})
        self.assertEqual(status, 200)
        self.assertIsNone(shim.SLOT.get())
        self.assertEqual(answer["choices"][0]["message"]["content"], "Hyperliquid:\nShort BTC.\n1 of 1 steps done")
        shim.TRADES.current = job
        status, answer = self.post({"messages": [{"role": "user", "content": "trade status"}], "stream": False})
        self.assertEqual(answer["choices"][0]["message"]["content"], "Hyperliquid:\nShort BTC.\n1 of 1 steps done")
        shim.TRADES.current = None

    def test_a_panel_cannot_hide_a_chat(self):
        for body in ({"messages": [{"role": "user", "content": "Analyze NVDA"}], "panel": {}},
                     {"messages": [], "stream": True, "panel": {}},
                     {"messages": [], "panel": "view"}):
            status, _ = self.post(body)
            self.assertEqual(status, 400, body)
        self.assertIsNone(shim.SLOT.get())


if __name__ == "__main__":
    unittest.main(verbosity=2)


class History(ChatCase):
    """The conversation is kept in the agent, and the console asks for it."""

    def history(self, after=None):
        ask = {"after": after} if after is not None else {}
        status, answer = self.post({"model": "panel", "messages": [], "stream": False, "panel": {"history": ask}})
        self.assertEqual(status, 200)
        return answer["history"]

    def test_empty_until_something_is_said(self):
        self.assertEqual(self.history(), {"items": [], "latest": None})

    def test_a_turn_is_kept_and_a_panel_request_is_not(self):
        status, _ = self.post({"messages": [{"role": "user", "content": "trade status"}]})
        self.assertEqual(status, 200)
        self.post({"model": "panel", "messages": [], "stream": False, "panel": {"locale": "en"}})
        items = self.history()["items"]
        self.assertEqual([i["role"] for i in items], ["user", "assistant"])
        self.assertEqual(items[0]["text"], "trade status")
        self.assertTrue(items[1]["text"])
        self.assertNotIn("unasked", items[1])

    def test_a_streamed_answer_is_kept(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_address[1]}/v1/chat/completions",
            data=json.dumps({"stream": True, "messages": [{"role": "user", "content": "trade status"}]}).encode(),
            headers={"Authorization": "Bearer test-token", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        items = self.history()["items"]
        self.assertEqual([i["role"] for i in items], ["user", "assistant"])
        self.assertTrue(items[1]["text"])

    def test_what_nobody_received_is_marked_unasked(self):
        shim.history_add("user", "Analyze BTC-USD")
        shim.keep_unasked("first result")
        shim.keep_unasked("second result")
        everything = self.history()
        self.assertEqual([i.get("unasked", False) for i in everything["items"]], [False, True, True])
        self.assertEqual(everything["latest"], everything["items"][-1]["id"])
        first = everything["items"][1]["id"]
        self.assertEqual([i["text"] for i in self.history(first)["items"]], ["second result"])
        self.assertEqual(self.history(everything["latest"])["items"], [])
        # An id it no longer keeps (or never had) gets everything kept.
        self.assertEqual(len(self.history("m999x")["items"]), 3)

    def test_kept_bounded_and_survives_a_restart(self):
        for n in range(shim.HISTORY_KEEP + 5):
            shim.history_add("assistant", f"result {n}" + "x" * (shim.HISTORY_MAX_CHARS + 10))
        kept = shim._history_read()
        self.assertEqual(len(kept), shim.HISTORY_KEEP)
        self.assertTrue(all(len(i["text"]) == shim.HISTORY_MAX_CHARS for i in kept))
        self.assertTrue(os.path.exists(os.path.join(shim.DATA_ROOT, "history.json")))
        answer = self.history()
        self.assertEqual(len(answer["items"]), shim.HISTORY_SENT)
        self.assertEqual(answer["latest"], kept[-1]["id"])
