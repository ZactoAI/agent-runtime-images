"""Tests for the owner's panel (a chat request with a `panel` object; Zacto's
design/agent-panel.md): what it shows, what the mandates make the agent
trade, and funds moved only by the owner's approval. Stdlib only: a stand-in Zacto and a stand-in
Hyperliquid on localhost, so nothing reaches the network."""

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
SIGNATURE = "0x" + "11" * 64 + "1b"
APPROVAL = "0123456789abcdef0123456789abcdef"
NOWHERE = "http://127.0.0.1:9"  # nothing listens
USDC_ID = "0x" + "6d" * 16


def trade_limit(name="hl-trading-test", order=5000, venues=()):
    return {"name": name, "template": "trade-limit", "revoked": False, "summary": "s",
            "params": {"symbols": [], "venues": list(venues), "max_order_cents": order, "daily_limit_cents": 20000},
            "state": {"day": 0, "traded": 0}}


class StandIns:
    """Zacto's runtime wallet routes and Hyperliquid's /info and /exchange,
    on one localhost server. What the agent sends is recorded; the answers
    are set per test."""

    def __init__(self):
        self.seen = []
        self.wallet = (200, {"address": ADDRESS})
        self.mandates = (200, {"mandates": []})
        self.decision = {"status": "pending", "expires_at": int(time.time()) + 600}
        self.perps = {"marginSummary": {"accountValue": "12.5"}, "withdrawable": "10.25",
                      "assetPositions": [{"position": {"coin": "BTC", "szi": "0.001"}},
                                         {"position": {"coin": "ETH", "szi": "0.0"}}]}
        self.spot = {"balances": [{"coin": "USDC", "total": "3.5", "hold": "0.5"},
                                  {"coin": "HYPE", "total": "2.0", "hold": "0"},
                                  {"coin": "PURR", "total": "0.0", "hold": "0"}]}
        self.spot_meta = {"tokens": [{"name": "HYPE", "tokenId": "0x" + "ab" * 16},
                                     {"name": "USDC", "tokenId": USDC_ID}], "universe": []}
        self.exchange = {"status": "ok", "response": {"type": "default"}}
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
                elif self.path == f"/api/v1/runtime/wallet/approvals/{APPROVAL}":
                    if outer.decision is None:
                        self.answer(404, {"error": "APPROVAL_NOT_FOUND", "message": "No such approval"})
                    else:
                        self.answer(200, outer.decision)
                else:
                    self.answer(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.seen.append(("POST", self.path, self.headers.get("Authorization"), body))
                if self.path == "/api/v1/runtime/wallet/approvals":
                    self.answer(201, {"id": APPROVAL, "expires_at": int(time.time()) + 600})
                elif self.path == "/info":
                    self.answer(200, {"clearinghouseState": outer.perps, "spotMeta": outer.spot_meta}.get(
                        body["type"], outer.spot))
                elif self.path == "/exchange":
                    self.answer(200, outer.exchange)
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
                    shim.DATA_ROOT, shim.APPROVAL_POLL_SECONDS, shim.TRANSFERS)
        t.CLAWUP_API_URL = t.BASE_URL = self.stand.url
        t.TESTNET_URL = NOWHERE  # a test that trades on testnet points it at the stand-in
        t.ACCOUNT = ""
        os.environ["OPENCLAW_GATEWAY_TOKEN"] = "gw-token"
        shim.DATA_ROOT = self.tmp
        shim.APPROVAL_POLL_SECONDS = 0.05
        shim.TRANSFERS = shim.Transfers()

    def tearDown(self):
        shim.TRANSFERS.stop()
        self.stand.close()
        (t.CLAWUP_API_URL, t.BASE_URL, t.TESTNET_URL, t.ACCOUNT, token, shim.DATA_ROOT,
         shim.APPROVAL_POLL_SECONDS, shim.TRANSFERS) = self.old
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

    def wait_for(self, status, seconds=5.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if shim.TRANSFERS.latest and shim.TRANSFERS.latest["status"] == status:
                return
            time.sleep(0.02)
        self.fail(f"the transfer is {shim.TRANSFERS.latest}, not {status}")


class Shows(PanelCase):
    def test_the_wallet_and_its_funds(self):
        panel = shim.panel_view("en")
        self.assertEqual(panel["title"], "Trading")
        self.assertEqual([s["title"] for s in panel["sections"]], ["Wallet on Hyperliquid", "Trading", "Withdraw"])
        items = self.items(panel)
        self.assertIn({"type": "copy", "label": "Address", "value": ADDRESS}, items)
        self.assertEqual(next(i for i in items if i.get("label") == "Perps")["value"], "12.5 USDC")
        self.assertEqual(next(i for i in items if i.get("label") == "Withdrawable")["value"], "10.25 USDC")
        self.assertEqual(next(i for i in items if i.get("label") == "Spot")["value"], "3 USDC")  # 0.5 on hold
        self.assertIn(shim._text("The agent can move funds between spot and perps, as its mandates allow.", "muted"), items)
        self.assertEqual(next(i for i in items if i.get("label") == "Positions")["value"], "BTC 0.001")
        self.assertEqual(next(i for i in items if i.get("label") == "Other spot")["value"], "HYPE 2.0")
        self.assertTrue(any("lands in perps" in i.get("text", "") for i in items))
        # Nothing to set: the only button is the owner's withdrawal.
        self.assertEqual([i["action"] for i in items if i["type"] == "button"], ["withdraw"])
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
                      coins="BTC", where="on Hyperliquid")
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
        status, answer = shim.panel_act("withdraw", {"amount": "1", "to": OWNER}, "en")
        self.assertEqual(status, 409)
        self.assertEqual(self.stand.posted("/api/v1/runtime/wallet/approvals"), [])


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
                         "Withdraw it here first: once the agent is deleted, it can't send it back.")
        self.assertEqual(shim.panel_view("zh")["before_delete"],
                         "这个 Agent 的钱包在 Hyperliquid 上还有 15.5 USDC、BTC 的持仓、2.0 HYPE。"
                         "请先在这里提取：Agent 删除后，这些资金就无法再转回。")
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


class MovesFundsByApproval(PanelCase):
    def withdraw(self, amount="5.50", to=OWNER):
        return shim.panel_act("withdraw", {"amount": amount, "to": to}, "en")

    def test_asks_the_owner_then_sends_what_was_approved(self):
        status, answer = self.withdraw()
        self.assertEqual((status, answer["approval"]), (200, APPROVAL))
        (asked,) = self.stand.posted("/api/v1/runtime/wallet/approvals")
        typed = asked["typed_data"]
        self.assertEqual(typed["primaryType"], "HyperliquidTransaction:UsdSend")
        self.assertEqual(typed["message"]["destination"], OWNER.lower())
        self.assertEqual(typed["message"]["amount"], "5.5")
        self.assertEqual(typed["message"]["hyperliquidChain"], "Mainnet")
        self.assertIn("5.5 USDC", asked["summary"])
        self.assertIn(OWNER.lower(), asked["summary"])
        # Nothing is sent while it waits.
        time.sleep(0.2)
        self.assertEqual(self.stand.posted("/exchange"), [])
        texts = [i["text"] for i in self.items(shim.panel_view("en")) if i["type"] == "text"]
        self.assertTrue(any(x.startswith("Waiting for your approval") for x in texts), texts)

        self.stand.decision = {"status": "approved", "signature": SIGNATURE, "expires_at": 0}
        self.wait_for("sent")
        (sent,) = self.stand.posted("/exchange")
        self.assertEqual(sent["action"]["type"], "usdSend")
        self.assertEqual({k: sent["action"][k] for k in typed["message"]}, typed["message"])
        self.assertEqual(sent["nonce"], typed["message"]["time"])
        self.assertEqual(sent["signature"], t.split_signature(SIGNATURE))
        texts = [i["text"] for i in self.items(shim.panel_view("en")) if i["type"] == "text"]
        self.assertTrue(any(x.startswith("Done: Send 5.5 USDC") for x in texts), texts)

    def test_declined_or_expired_sends_nothing(self):
        self.withdraw()
        self.stand.decision = {"status": "declined", "expires_at": 0}
        self.wait_for("declined")
        self.withdraw()
        self.stand.decision = None  # Zacto has forgotten it
        self.wait_for("expired")
        self.assertEqual(self.stand.posted("/exchange"), [])

    def test_hyperliquids_refusal_is_shown(self):
        self.stand.exchange = {"status": "err", "response": "Insufficient balance"}
        self.withdraw()
        self.stand.decision = {"status": "approved", "signature": SIGNATURE, "expires_at": 0}
        self.wait_for("failed")
        self.assertIn("Insufficient balance", shim.TRANSFERS.latest["reason"])

    def test_refused_before_asking(self):
        for amount, to in (("10.26", OWNER), ("0", OWNER), ("1.1234567", OWNER), ("-1", OWNER),
                           ("abc", OWNER), ("1", "0x12"), ("1", ""), ("1", ADDRESS.upper().replace("0X", "0x"))):
            status, answer = self.withdraw(amount, to)
            self.assertEqual(status, 400, (amount, to))
            self.assertTrue(answer["message"])
        self.assertIn("10.25", self.withdraw("11")[1]["message"])
        self.assertEqual(self.stand.posted("/api/v1/runtime/wallet/approvals"), [])
        self.assertEqual(shim.panel_act("burn", {}, "en")[0], 400)

    def test_from_spot_when_perps_do_not_cover_it(self):
        # All of it in spot, as a wallet funded by a spot transfer holds it.
        self.stand.perps = {"marginSummary": {"accountValue": "0.0"}, "withdrawable": "0.0", "assetPositions": []}
        self.stand.spot = {"balances": [{"coin": "USDC", "total": "20.0", "hold": "0.0"}]}
        placeholders = [i.get("placeholder") for i in self.items(shim.panel_view("en")) if i.get("id") == "amount"]
        self.assertEqual(placeholders, ["Up to 20"])
        status, answer = self.withdraw("20")
        self.assertEqual((status, answer["approval"]), (200, APPROVAL))
        (asked,) = self.stand.posted("/api/v1/runtime/wallet/approvals")
        typed = asked["typed_data"]
        self.assertEqual(typed["primaryType"], "HyperliquidTransaction:SpotSend")
        self.assertEqual(typed["message"]["token"], f"USDC:{USDC_ID}")
        self.assertEqual(typed["message"]["amount"], "20")
        self.assertIn("spot balance", asked["summary"])
        self.stand.decision = {"status": "approved", "signature": SIGNATURE, "expires_at": 0}
        self.wait_for("sent")
        (sent,) = self.stand.posted("/exchange")
        self.assertEqual(sent["action"]["type"], "spotSend")
        self.assertEqual({k: sent["action"][k] for k in typed["message"]}, typed["message"])
        # Over both balances: the larger is what can be sent.
        self.assertIn("20", self.withdraw("20.5")[1]["message"])

    def test_spot_without_usdc_in_the_metadata_asks_nothing(self):
        self.stand.perps = {"marginSummary": {"accountValue": "0.0"}, "withdrawable": "0.0", "assetPositions": []}
        self.stand.spot = {"balances": [{"coin": "USDC", "total": "20.0", "hold": "0.0"}]}
        self.stand.spot_meta = {"tokens": [], "universe": []}
        status, answer = self.withdraw("5")
        self.assertEqual(status, 502)
        self.assertIn("names no USDC", answer["message"])
        self.assertEqual(self.stand.posted("/api/v1/runtime/wallet/approvals"), [])

    def test_on_testnet(self):
        self.on_testnet()
        status, answer = self.withdraw()
        self.assertEqual(status, 200)
        (asked,) = self.stand.posted("/api/v1/runtime/wallet/approvals")
        self.assertEqual(asked["typed_data"]["message"]["hyperliquidChain"], "Testnet")
        self.assertIn("on Hyperliquid testnet", asked["summary"])
        self.stand.decision = {"status": "approved", "signature": SIGNATURE, "expires_at": 0}
        self.wait_for("sent")
        (sent,) = self.stand.posted("/exchange")  # on testnet: mainnet is nowhere
        self.assertEqual(sent["action"]["hyperliquidChain"], "Testnet")

    def test_amounts(self):
        self.assertEqual(t.usdc("005.500"), "5.5")
        self.assertEqual(t.usdc("7"), "7")
        self.assertEqual(t.usdc("0.000001"), "0.000001")
        for bad in ("0", "0.0", "", " ", "1.", ".5", "1e3", "1,5", "-2", "1.0000001"):
            self.assertIsNone(t.usdc(bad), bad)
        self.assertEqual(t.micro("12.3456789"), 12_345_678)
        self.assertEqual(t.micro("-0.5"), -500_000)
        self.assertEqual(t.micro(None), 0)
        self.assertEqual(t.shown(12_500_000), "12.5")
        self.assertEqual(t.shown(3_000_000), "3")
        self.assertEqual(t.shown(0), "0")


class OverChat(PanelCase):
    """The panel arrives on /v1/chat/completions, and is answered even while
    an analysis runs."""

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
                                                              "inputs": {"amount": "1", "to": "0x12"}}})
        self.assertEqual((status, answer["message"]), (400, "请输入一个 0x 开头的地址。"))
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


try:
    import hyperliquid  # noqa: F401
    HAVE_SDK = True
except ImportError:
    HAVE_SDK = False


@unittest.skipUnless(HAVE_SDK, "needs hyperliquid-python-sdk (run with /opt/hl/bin/python)")
class AsTheSdkSigns(unittest.TestCase):
    """The typed data asked for approval signs what the SDK's would. The SDK
    puts the whole action in `message`; EIP-712 signs only the fields its
    types name, and those are all this shows the owner."""

    def same(self, typed, sdk):
        from eth_account.messages import encode_typed_data
        self.assertEqual(typed["domain"], sdk["domain"])
        self.assertEqual(typed["types"], sdk["types"])
        self.assertEqual(typed["message"], {k: sdk["message"][k] for k in typed["message"]})
        self.assertEqual(encode_typed_data(full_message=typed), encode_typed_data(full_message=sdk))

    def test_usd_send(self):
        from hyperliquid.utils.signing import USD_SEND_SIGN_TYPES, user_signed_payload
        action, typed = t.usd_send(OWNER, "5.5", 1732000000000)
        self.same(typed, user_signed_payload("HyperliquidTransaction:UsdSend", USD_SEND_SIGN_TYPES, dict(action)))

    def test_usd_send_on_testnet(self):
        # As the SDK's usd_transfer builds it on testnet (is_mainnet False).
        from hyperliquid.utils.signing import USD_SEND_SIGN_TYPES, user_signed_payload
        action, typed = t.usd_send(OWNER, "5.5", 1732000000000, testnet=True)
        self.assertEqual(action, {"type": "usdSend", "signatureChainId": "0x66eee", "hyperliquidChain": "Testnet",
                                  "destination": OWNER.lower(), "amount": "5.5", "time": 1732000000000})
        self.same(typed, user_signed_payload("HyperliquidTransaction:UsdSend", USD_SEND_SIGN_TYPES, dict(action)))


    def test_spot_send(self):
        # As the SDK's spot_transfer builds it on testnet (is_mainnet False).
        from hyperliquid.utils.signing import SPOT_TRANSFER_SIGN_TYPES, user_signed_payload
        action, typed = t.spot_send(OWNER, f"USDC:{USDC_ID}", "20", 1732000000000, testnet=True)
        self.assertEqual(action, {"type": "spotSend", "signatureChainId": "0x66eee", "hyperliquidChain": "Testnet",
                                  "destination": OWNER.lower(), "token": f"USDC:{USDC_ID}", "amount": "20",
                                  "time": 1732000000000})
        self.same(typed, user_signed_payload("HyperliquidTransaction:SpotSend", SPOT_TRANSFER_SIGN_TYPES,
                                             dict(action)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
