"""Tests for trading on Hyperliquid after an analysis (shim/hl_trade.py): what
the mandates make the agent trade, its orders, the network, and the wallet
chat commands. Stdlib only: the SDK and the Privy CLI are not needed, and
nothing reaches the network."""

import importlib.util
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import sys
import tempfile
import unittest
from pathlib import Path

SHIM_DIR = Path(__file__).resolve().parent.parent / "shim"
sys.path.insert(0, str(SHIM_DIR))
import hl_trade as t  # noqa: E402

_spec = importlib.util.spec_from_file_location("ta_shim", SHIM_DIR / "ta_shim.py")
shim = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shim)


class Ratings(unittest.TestCase):
    def test_only_dollar_crypto_trades(self):
        self.assertEqual(t.coin_of("BTC-USD"), "BTC")
        self.assertEqual(t.coin_of("eth-usdt"), "ETH")
        self.assertEqual(t.coin_of("SOL-USDC"), "SOL")
        for ticker in ("NVDA", "ETH-BTC", "600519.SS", "-USD", ""):
            self.assertIsNone(t.coin_of(ticker), ticker)

    def test_the_rating_sets_the_side(self):
        self.assertEqual(t.side_of("Buy"), "buy")
        self.assertEqual(t.side_of("**Overweight** (conviction: high)"), "buy")
        self.assertEqual(t.side_of("SELL"), "sell")
        self.assertEqual(t.side_of("Underweight"), "sell")
        for rating in ("Hold", None, "", "Not a buy"):
            self.assertIsNone(t.side_of(rating), rating)


class Orders(unittest.TestCase):
    def test_size_rounds_down_to_the_step(self):
        self.assertEqual(t.order_size(100, 97000.5, 5), 0.00103)
        self.assertEqual(t.order_size(5, 97000.5, 3), 0.0)

    def test_the_payload_keeps_the_key_order(self):
        import base64
        action = {"type": "order", "orders": [{"a": 0, "b": True, "p": "1", "s": "1", "r": False,
                                               "t": {"limit": {"tif": "Ioc"}}}], "grouping": "na"}
        shown = json.loads(base64.b64decode(t.payload(action, 7)))
        self.assertEqual(shown, {"action": action, "nonce": 7, "vaultAddress": None})
        timed = json.loads(base64.b64decode(t.payload(action, 7, None, 99)))
        self.assertEqual(timed["expiresAfter"], 99)
        self.assertEqual(list(shown["action"]), ["type", "orders", "grouping"])
        self.assertEqual(list(shown["action"]["orders"][0]), ["a", "b", "p", "s", "r", "t"])

    def test_signature(self):
        sig = "0x" + "11" * 32 + "22" * 32 + "1b"
        self.assertEqual(t.split_signature(sig), {"r": "0x" + "11" * 32, "s": "0x" + "22" * 32, "v": 27})
        self.assertEqual(t.split_signature("11" * 64 + "01")["v"], 28)
        with self.assertRaises(ValueError):
            t.split_signature("0x1234")

    def test_the_mandates_that_allowed_it(self):
        self.assertEqual(t.allowed_by({"decisions": [{"mandate": "a"}, {"mandate": "b"}]}), "allowed by a, b")
        self.assertEqual(t.allowed_by({}), "allowed")


class Positions(unittest.TestCase):
    def test_what_a_rating_does_with_the_position(self):
        self.assertEqual(t.plan("buy", 0), "open_long")
        self.assertEqual(t.plan("buy", 0.5), "open_long")
        self.assertEqual(t.plan("buy", -0.5), "close_short")
        self.assertEqual(t.plan("sell", 0.5), "close_long")

    def test_a_sell_never_opens_a_short(self):
        for held in (0, 0.0, -0.5, -10):
            self.assertIsNone(t.plan("sell", held), held)

    def test_what_an_answer_filled(self):
        ok = {"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": "0.1", "avgPx": "97000"}}]}}}
        self.assertEqual(t.filled(ok), (0.1, 97000.0))
        error = {"status": "ok", "response": {"data": {"statuses": [{"error": "Insufficient margin"}]}}}
        self.assertEqual(t.filled(error), "Insufficient margin")
        self.assertEqual(t.filled({"status": "err", "response": "bad nonce"}), "bad nonce")
        self.assertEqual(t.filled(None), "None")


TESTNET, MAINNET = t.TESTNET_HOST, t.EXCHANGE_HOST


def trade_limit(name="hl-trading-test", order=5000, venues=()):
    """A trade-limit mandate as Zacto's GET /api/v1/runtime/mandates answers it."""
    return {"name": name, "template": "trade-limit", "revoked": False, "summary": "s",
            "params": {"symbols": [], "venues": list(venues), "max_order_cents": order, "daily_limit_cents": 20000},
            "state": {"day": 0, "traded": 0}}


def plan_of(*mandates):
    return t.trading_plan({"mandates": list(mandates)})


class Plans(unittest.TestCase):
    """trading_plan: the order amount and the network, from the mandates."""

    def test_no_trading_mandate_no_order(self):
        self.assertEqual(plan_of(), {"usd": None, "testnet": False, "by": [], "error": None})
        tools = {"name": "tools", "template": "tool-allowlist", "params": {"tools": []}}
        self.assertIsNone(plan_of(tools)["usd"])

    def test_one_trade_limit_sets_the_amount(self):
        self.assertEqual(plan_of(trade_limit()), {"usd": 50, "testnet": False, "by": ["hl-trading-test"], "error": None})

    def test_the_smallest_order_limit_wins(self):
        plan = plan_of(trade_limit("big", order=10000), trade_limit("small", order=2550))
        self.assertEqual((plan["usd"], plan["by"]), (25.5, ["small"]))

    def test_a_combined_mandate_with_a_trade_limit_part(self):
        combined = {"name": "combo", "parts": [
            {"template": "rate-limit", "params": {"max": 3}},
            {"template": "trade-limit", "params": {"venues": [TESTNET], "max_order_cents": 1500}}]}
        self.assertEqual(plan_of(combined), {"usd": 15, "testnet": True, "by": ["combo"], "error": None})

    def test_testnet_when_the_venues_list_only_testnet(self):
        self.assertTrue(plan_of(trade_limit(venues=[TESTNET]))["testnet"])
        self.assertTrue(plan_of(trade_limit(venues=["API.Hyperliquid-Testnet.xyz"]))["testnet"])
        self.assertTrue(plan_of(trade_limit("a", venues=[TESTNET]), trade_limit("b"))["testnet"])

    def test_mainnet_otherwise(self):
        self.assertFalse(plan_of(trade_limit())["testnet"])  # no venues: any host
        self.assertFalse(plan_of(trade_limit(venues=[MAINNET]))["testnet"])
        self.assertFalse(plan_of(trade_limit(venues=[MAINNET, TESTNET]))["testnet"])
        # Conflicting venues: mainnet, and Zacto refuses what a mandate does not allow.
        self.assertFalse(plan_of(trade_limit("a", venues=[TESTNET]), trade_limit("b", venues=[MAINNET]))["testnet"])

    def test_an_answer_that_cannot_be_read_places_nothing(self):
        for answer in (None, [], {}, {"mandates": None}, {"mandates": "x"}, {"mandates": [1]}):
            plan = t.trading_plan(answer)
            self.assertTrue(plan["error"], answer)
            self.assertIsNone(plan["usd"], answer)


class Networks(unittest.TestCase):
    def test_the_base_url_picks_mainnet_or_testnet(self):
        self.assertEqual(t.base_url(), "https://api.hyperliquid.xyz")
        self.assertEqual(t.base_url(False), t.BASE_URL)
        self.assertEqual(t.base_url(True), "https://api.hyperliquid-testnet.xyz")
        self.assertEqual(t.TESTNET_URL, f"https://{t.TESTNET_HOST}")

    def test_a_withdrawal_names_its_network(self):
        action, typed = t.usd_send(ADDRESS, "5", 1)
        self.assertEqual((action["hyperliquidChain"], typed["message"]["hyperliquidChain"]), ("Mainnet", "Mainnet"))
        action, typed = t.usd_send(ADDRESS, "5", 1, testnet=True)
        self.assertEqual((action["hyperliquidChain"], typed["message"]["hyperliquidChain"]), ("Testnet", "Testnet"))
        self.assertEqual(action["signatureChainId"], t.SIGNATURE_CHAIN_ID)

    def test_the_order_command_takes_the_network(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        calls = []
        with mock.patch.object(t, "place", lambda *a: calls.append(a) or {"ok": True, "message": "m"}):
            for extra in ([], ["--testnet"]):
                with redirect_stdout(io.StringIO()) as out:
                    t.main(["order", "--ticker", "ETH-USD", "--rating", "Buy", "--usd", "50"] + extra)
                self.assertEqual(json.loads(out.getvalue()), {"ok": True, "message": "m"})
        self.assertEqual(calls, [("ETH-USD", "Buy", 50.0, False), ("ETH-USD", "Buy", 50.0, True)])
        from contextlib import redirect_stderr
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            t.main(["order", "--ticker", "ETH-USD", "--rating", "Sell", "--usd", "50", "--shorts"])


def answer(size, px=100.0):
    return {"status": "ok", "response": {"data": {"statuses": [{"filled": {"totalSz": str(size), "avgPx": str(px)}}]}}}


class StandInSdk:
    """hyperliquid.info.Info and hyperliquid.exchange.Exchange, as `place` uses them."""

    def __init__(self, held=0.0, mid=100.0, answers=None):
        self.held, self.mid, self.answers, self.sent, self.urls = held, mid, list(answers or []), [], []
        sdk = self

        class Info:
            def __init__(self, base_url, *_a, **_k):
                sdk.urls.append(("info", base_url))

            def meta(self):
                return {"universe": [{"name": "ETH", "szDecimals": 2}]}

            def user_state(self, _address):
                return {"assetPositions": [{"position": {"coin": "ETH", "szi": str(sdk.held)}}] if sdk.held else []}

            def all_mids(self):
                return {"ETH": str(sdk.mid)}

        class Exchange:
            def __init__(self, wallet, base_url, *_a, **_k):
                self.wallet = wallet
                sdk.urls.append(("exchange", base_url))

            def _send(self, *call):
                sdk.sent.append(call)
                result = sdk.answers.pop(0)
                if isinstance(result, Exception):
                    raise result
                self.wallet.why = "allowed by trade"
                return result

            def market_open(self, coin, is_buy, sz, px, slippage):
                return self._send("open", coin, is_buy, sz)

            def market_close(self, coin, sz, px, slippage):
                return self._send("close", coin, sz)

        exchange = type(sys)("hyperliquid.exchange")
        exchange.Exchange, exchange.sign_l1_action = Exchange, None
        info = type(sys)("hyperliquid.info")
        info.Info = Info
        self.modules = {"hyperliquid": type(sys)("hyperliquid"), "hyperliquid.exchange": exchange,
                        "hyperliquid.info": info}

    def place(self, rating, usd, testnet=False):
        from unittest import mock
        with mock.patch.dict(sys.modules, self.modules), \
                mock.patch.object(t, "wallet_address", lambda: ADDRESS), \
                mock.patch.object(t, "trading_account", lambda: ADDRESS):
            return t.place("ETH-USD", rating, usd, testnet)


class Places(unittest.TestCase):
    def test_a_buy_opens_a_long_in_one_order(self):
        sdk = StandInSdk(answers=[answer(0.25)])
        self.assertEqual(sdk.place("Buy", 25), {"ok": True, "message": "bought 0.25 ETH at 100 (allowed by trade)"})
        self.assertEqual(sdk.sent, [("open", "ETH", True, 0.25)])

    def test_a_sell_closes_the_long_in_one_order_of_at_most_the_amount(self):
        sdk = StandInSdk(held=0.6, answers=[answer(0.25)])
        self.assertEqual(sdk.place("Sell", 25), {"ok": True, "message": "closed the long: 0.25 ETH at 100 "
                                                 "(allowed by trade); 0.35 ETH is still open, for the next analyses"})
        self.assertEqual(sdk.sent, [("close", "ETH", 0.25)])
        small = StandInSdk(held=0.1, answers=[answer(0.1)])
        self.assertEqual(small.place("Sell", 25)["message"], "closed the long: 0.1 ETH at 100 (allowed by trade)")
        self.assertEqual(small.sent, [("close", "ETH", 0.1)])

    def test_zactos_refusal_is_said(self):
        sdk = StandInSdk(held=0.6, answers=[t.Refused("refused by the mandate \"trade\": daily limit")])
        self.assertEqual(sdk.place("Sell", 25), {"ok": False, "message": "refused by the mandate \"trade\": daily limit"})

    def test_a_sell_with_no_long_places_nothing(self):
        for held in (0.0, -0.3):
            sdk = StandInSdk(held=held)
            result = sdk.place("Sell", 25)
            self.assertEqual(result["ok"], True)
            self.assertIn("no ETH long to close (this agent does not open shorts)", result["message"])
            self.assertEqual(sdk.sent, [])

    def test_on_the_network_it_is_given(self):
        sdk = StandInSdk(answers=[answer(0.25)])
        self.assertEqual(sdk.place("Buy", 25)["message"], "bought 0.25 ETH at 100 (allowed by trade)")
        self.assertEqual(sdk.urls, [("info", t.BASE_URL), ("exchange", t.BASE_URL)])
        sdk = StandInSdk(answers=[answer(0.25)])
        self.assertEqual(sdk.place("Buy", 25, testnet=True)["message"],
                         "bought 0.25 ETH at 100 on testnet (allowed by trade)")
        self.assertEqual(sdk.urls, [("info", t.TESTNET_URL), ("exchange", t.TESTNET_URL)])

    def test_a_buy_closes_a_short(self):
        sdk = StandInSdk(held=-0.3, answers=[answer(0.25)])
        self.assertEqual(sdk.place("Buy", 25)["message"], "closed the short: 0.25 ETH at 100 (allowed by trade); "
                                                          "0.05 ETH is still open, for the next analyses")
        self.assertEqual(sdk.sent, [("close", "ETH", 0.25)])

    def test_an_order_the_exchange_did_not_fill(self):
        bad = {"status": "ok", "response": {"data": {"statuses": [{"error": "Insufficient margin"}]}}}
        sdk = StandInSdk(answers=[bad])
        self.assertEqual(sdk.place("Buy", 25), {"ok": False, "message": "Hyperliquid did not fill the order: Insufficient margin"})


ADDRESS = "0x" + "ab" * 20
SIGNATURE = "0x" + "11" * 64 + "1b"


class StandInZacto:
    """Zacto's runtime wallet routes, on localhost: what the agent sends is
    recorded, and the answers are set per test."""

    def __init__(self):
        self.seen = []
        self.agents = []
        self.wallet = (200, {"address": ADDRESS, "provider": "mock"})
        self.mandates = (200, {"mandates": []})
        self.sign = (200, {"signature": SIGNATURE, "decisions": [{"mandate": "trade"}]})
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
                outer.agents.append(self.headers.get("User-Agent"))
                outer.seen.append(("GET", self.path, self.headers.get("Authorization"), None))
                if self.path == "/api/v1/runtime/mandates":
                    status, body = outer.mandates
                    if isinstance(body, bytes):  # not JSON
                        self.send_response(status)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    self.answer(status, body)
                else:
                    self.answer(*outer.wallet)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.agents.append(self.headers.get("User-Agent"))
                outer.seen.append(("POST", self.path, self.headers.get("Authorization"), body))
                self.answer(*outer.sign)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ZactoCase(unittest.TestCase):
    """A stand-in Zacto, and this agent's gateway token."""

    def setUp(self):
        self.zacto = StandInZacto()
        self.old = (t.CLAWUP_API_URL, os.environ.get("OPENCLAW_GATEWAY_TOKEN"), t.ACCOUNT)
        t.CLAWUP_API_URL = self.zacto.url
        os.environ["OPENCLAW_GATEWAY_TOKEN"] = "gw-token"

    def tearDown(self):
        self.zacto.close()
        t.CLAWUP_API_URL, token, t.ACCOUNT = self.old
        if token is None:
            os.environ.pop("OPENCLAW_GATEWAY_TOKEN", None)
        else:
            os.environ["OPENCLAW_GATEWAY_TOKEN"] = token



class TalksToZacto(ZactoCase):
    def test_every_call_names_the_shim_not_python(self):
        # Cloudflare refuses Python's default user agent (error 1010).
        t.wallet_address()
        t.zacto("POST", "/api/v1/runtime/wallet/sign", {})
        self.assertEqual(self.zacto.agents, [t.USER_AGENT, t.USER_AGENT])
        self.assertNotIn("python", t.USER_AGENT.lower())

    def test_the_wallet_is_asked_for_with_the_gateway_token(self):
        self.assertEqual(t.wallet_address(), ADDRESS)
        self.assertEqual(self.zacto.seen[0][:3], ("GET", "/api/v1/runtime/wallet", "Bearer gw-token"))

    def test_no_wallet_yet_says_why(self):
        self.zacto.wallet = (409, {"error": "WALLET_NOT_CREATED", "message": "This agent has no wallet yet"})
        with self.assertRaisesRegex(t.Refused, "no wallet yet"):
            t.wallet_address()
        self.assertEqual(shim.wallet_reply("status"), "The wallet is not ready yet; try again shortly.")

    def test_a_failure_is_not_called_a_missing_wallet(self):
        self.zacto.wallet = (401, {"error": "AUTH_401", "message": "Send the agent's gateway token"})
        with self.assertRaises(t.Refused) as caught:
            t.wallet_address()
        self.assertEqual(caught.exception.code, "AUTH_401")
        reply = shim.wallet_reply("status")
        self.assertNotIn("not ready", reply)
        self.assertIn("gateway token", reply)
        t.CLAWUP_API_URL = "http://127.0.0.1:9"  # nothing listens
        reply = shim.wallet_reply("status")
        self.assertNotIn("not ready", reply)
        self.assertIn("unreachable", reply)

    def test_without_a_gateway_token_nothing_is_asked(self):
        del os.environ["OPENCLAW_GATEWAY_TOKEN"]
        with self.assertRaisesRegex(t.Refused, "gateway token"):
            t.wallet_address()
        self.assertEqual(self.zacto.seen, [])

    def test_the_account_traded_for(self):
        self.assertEqual(t.trading_account(), ADDRESS)
        t.ACCOUNT = "0x00000000000000000000000000000000000000Aa"
        self.assertEqual(t.trading_account(), "0x00000000000000000000000000000000000000Aa")
        t.ACCOUNT = "not-an-address"
        with self.assertRaises(t.Refused):
            t.trading_account()

    def test_the_wallet_reply(self):
        reply = shim.wallet_reply("status")
        self.assertIn(ADDRESS, reply)
        self.assertIn("No trading mandate is bound, so the agent does not trade.", reply)
        self.zacto.mandates = (200, {"mandates": [trade_limit(venues=[TESTNET])]})
        reply = shim.wallet_reply("status")
        self.assertIn("at most one order of up to $50: a Buy buys (or closes a short), a Sell closes the long. "
                      "It does not open shorts. On Hyperliquid testnet.", reply)
        self.assertIn("Order amount: $50 (mandate hl-trading-test).", reply)
        self.assertIn("Zacto checks each order against every mandate", reply)
        self.assertIn("its own account on Hyperliquid testnet", reply)
        self.zacto.mandates = (503, {"error": "MANDATE_UNAVAILABLE", "message": "The mandates cannot be read"})
        reply = shim.wallet_reply("status")
        self.assertIn("cannot be read from Zacto, so it places no order", reply)

    def test_the_mandates_are_asked_for_with_the_gateway_token(self):
        self.zacto.mandates = (200, {"mandates": [trade_limit()]})
        plan = t.mandate_plan()
        self.assertEqual((plan["usd"], plan["error"]), (50, None))
        self.assertEqual(self.zacto.seen[-1][:3], ("GET", "/api/v1/runtime/mandates", "Bearer gw-token"))

    def test_mandates_that_cannot_be_read_are_never_the_default(self):
        for answer in ((404, {}), (503, {"error": "MANDATE_UNAVAILABLE", "message": "unavailable"}),
                       (200, b"<html>"), (200, {"mandates": "?"}), (500, b"oops")):
            self.zacto.mandates = answer
            plan = t.mandate_plan()
            self.assertTrue(plan["error"], answer)
            self.assertIsNone(plan["usd"], answer)
        t.CLAWUP_API_URL = "http://127.0.0.1:9"  # nothing listens
        self.assertIn("unreachable", t.mandate_plan()["error"])

    def test_wallet_commands(self):
        self.assertEqual(shim.wallet_command("wallet"), "status")
        self.assertEqual(shim.wallet_command("钱包？"), "status")
        self.assertEqual(shim.wallet_command("  My wallet! "), "status")
        for text in ("analyze BTC-USD", "what is a wallet", "wallet BTC", "connect wallet"):
            self.assertIsNone(shim.wallet_command(text), text)


class AfterAnalysis(ZactoCase):
    """The shim's trade after an analysis: by the mandates, through hl_trade.py
    in the SDK's venv (a stand-in here, which prints what it was given)."""

    def setUp(self):
        super().setUp()
        self.old_python = shim.HL_PYTHON
        self.tmp = tempfile.mkdtemp(prefix="hl-python-")
        self.fake = os.path.join(self.tmp, "python")
        self.calls = os.path.join(self.tmp, "calls")
        self.answer('{"ok": true, "message": "bought"}')
        shim.HL_PYTHON = self.fake

    def tearDown(self):
        shim.HL_PYTHON = self.old_python
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def answer(self, line):
        with open(self.fake, "w") as f:
            f.write(f'#!/bin/sh\necho "$@" >> {self.calls}\ncat <<\'EOF\'\n{line}\nEOF\n')
        os.chmod(self.fake, 0o755)

    def args(self):
        try:
            with open(self.calls) as f:
                return [line.split()[1:] for line in f.read().splitlines()]
        except FileNotFoundError:
            return []

    def run_of(self, ticker, decision):
        run = shim.Run(ticker, "2026-11-25")
        run.decision = decision
        return run

    def test_only_crypto_and_only_under_a_trading_mandate(self):
        self.assertIsNone(shim._trade(self.run_of("NVDA", "Buy")))
        self.assertIn("rating is Hold", shim._trade(self.run_of("BTC-USD", "Hold")))
        self.assertEqual(shim._trade(self.run_of("BTC-USD", "Buy")),
                         "not traded: No trading mandate is bound, so the agent does not trade. "
                         "Bind one (Trade listed symbols) to the agent to let it trade.")
        self.assertEqual(self.args(), [])
        self.zacto.mandates = (200, {"mandates": [trade_limit()]})
        self.assertEqual(shim._trade(self.run_of("BTC-USD", "Buy")), "bought")
        self.assertEqual(self.args(), [["order", "--ticker", "BTC-USD", "--rating", "Buy", "--usd", "50"]])

    def test_the_mandate_sets_the_amount_and_the_network(self):
        self.zacto.mandates = (200, {"mandates": [trade_limit(order=5025, venues=[TESTNET])]})
        shim._trade(self.run_of("ETH-USD", "Sell"))
        self.assertEqual(self.args(), [["order", "--ticker", "ETH-USD", "--rating", "Sell", "--usd", "50.25",
                                        "--testnet"]])

    def test_nothing_runs_when_the_mandates_cannot_be_read(self):
        self.zacto.mandates = (404, {})
        result = shim._trade(self.run_of("ETH-USD", "Buy"))
        self.assertTrue(result.startswith("not traded: The agent's mandates cannot be read from Zacto"), result)
        self.assertEqual(self.args(), [])

    def test_a_refusal_is_said(self):
        self.zacto.mandates = (200, {"mandates": [trade_limit()]})
        self.answer('{"ok": false, "message": "refused by the mandate \\"trade\\""}')
        run = self.run_of("ETH-USD", "Sell")
        run.trade = shim._trade(run)
        self.assertEqual(run.trade, "not traded: refused by the mandate \"trade\"")
        run.status = "done"
        self.assertIn("Hyperliquid: not traded", shim._result_text(run))


try:
    import hyperliquid  # noqa: F401
    HAVE_SDK = True
except ImportError:
    HAVE_SDK = False


@unittest.skipUnless(HAVE_SDK, "needs hyperliquid-python-sdk (run with /opt/hl/bin/python)")
class SignsForTheSdk(ZactoCase):
    """The SDK's Exchange signs through RemoteSigner: Zacto is asked to sign,
    with the action it hashes; nothing else is signed."""

    # A buy of 0.0125 BTC at 97000.5, and its connectionId (SDK 0.24.1).
    ACTION = {"type": "order", "orders": [{"a": 0, "b": True, "p": "97000.5", "s": "0.0125", "r": False,
                                           "t": {"limit": {"tif": "Gtc"}}}], "grouping": "na"}
    NONCE = 1732000000000
    HASH = "0xb2c52a2c3da723ee415cf4b41740dae1eefa8587e2051c1e6997d4c7304b3a13"

    def setUp(self):
        super().setUp()
        self.signer = t.RemoteSigner(ADDRESS)

    def test_an_order_is_signed_by_zacto_with_its_action(self):
        import base64
        sig = self.signer.sign_l1_action(self.signer, self.ACTION, None, self.NONCE, None, True)
        self.assertEqual(sig["v"], 27)
        self.assertEqual(self.signer.why, "allowed by trade")
        (method, path, auth, body), = self.zacto.seen
        self.assertEqual((method, path, auth), ("POST", "/api/v1/runtime/wallet/sign", "Bearer gw-token"))
        self.assertEqual(body["typed_data"]["message"], {"source": "a", "connectionId": self.HASH})
        self.assertEqual(body["typed_data"]["domain"]["name"], "Exchange")
        self.assertEqual(json.loads(base64.b64decode(body["payload"])),
                         {"action": self.ACTION, "nonce": self.NONCE, "vaultAddress": None})

    def test_testnet_is_signed_for_testnet(self):
        # The SDK signs source "b" when its base URL is not its mainnet URL.
        import hyperliquid.exchange as sdk
        from hyperliquid.utils import constants
        self.assertEqual((constants.MAINNET_API_URL, constants.TESTNET_API_URL), (t.BASE_URL, t.TESTNET_URL))
        meta = {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]}
        spot = {"universe": [], "tokens": []}
        for url, source in ((t.base_url(False), "a"), (t.base_url(True), "b")):
            ex = sdk.Exchange(self.signer, url, meta=meta, spot_meta=spot, perp_dexs=[""])
            ex._post_action = lambda action, signature, nonce: {"status": "ok"}
            saved, sdk.sign_l1_action = sdk.sign_l1_action, self.signer.sign_l1_action
            try:
                ex.order("BTC", True, 0.0125, 97000.5, {"limit": {"tif": "Gtc"}})
            finally:
                sdk.sign_l1_action = saved
            self.assertEqual(self.zacto.seen[-1][3]["typed_data"]["message"]["source"], source, url)

    def test_refused_by_a_mandate_says_why(self):
        self.zacto.sign = (403, {"error": "MANDATE_DENIED", "message": "refused by the mandate \"trade\""})
        with self.assertRaisesRegex(t.Refused, "refused by the mandate"):
            self.signer.sign_l1_action(self.signer, self.ACTION, None, self.NONCE, None, True)

    def test_only_one_order_is_signed(self):
        for action in ({"type": "cancel", "cancels": []},
                       {**self.ACTION, "orders": self.ACTION["orders"] * 2}):
            with self.assertRaises(t.Refused):
                self.signer.sign_l1_action(self.signer, action, None, self.NONCE, None, True)
        # A withdrawal or transfer comes to sign_message.
        with self.assertRaises(t.Refused):
            self.signer.sign_message(object())
        self.assertEqual(self.zacto.seen, [])

    def test_the_sdk_signs_through_the_signer(self):
        # The SDK's own order path, without Hyperliquid: _post_action is
        # stubbed, so what it would post is what is checked.
        import hyperliquid.exchange as sdk
        meta = {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]}
        spot = {"universe": [], "tokens": []}
        ex = sdk.Exchange(self.signer, "https://api.hyperliquid.xyz", meta=meta, spot_meta=spot, perp_dexs=[""])
        posted = []
        ex._post_action = lambda action, signature, nonce: posted.append((action, signature)) or {"status": "ok"}
        saved, sdk.sign_l1_action = sdk.sign_l1_action, self.signer.sign_l1_action
        try:
            ex.order("BTC", True, 0.0125, 97000.5, {"limit": {"tif": "Gtc"}})
        finally:
            sdk.sign_l1_action = saved
        (action, signature), = posted
        self.assertEqual(action["orders"][0]["p"], "97000.5")
        self.assertEqual(signature["v"], 27)
        self.assertEqual(len(self.zacto.seen), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
