"""Tests for acting on Hyperliquid (shim/hl_trade.py, shim/ta_plan.py and the
shim's trade jobs): what the mandates tell the agent, how a plan is checked,
rounded and run with every signature by Zacto, and the chat commands. Stdlib
only, but for the SDK tests at the end (they run where the SDK is); nothing
reaches the network."""

import importlib.util
import json
import os
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SHIM_DIR = Path(__file__).resolve().parent.parent / "shim"
sys.path.insert(0, str(SHIM_DIR))
import hl_trade as t  # noqa: E402
import ta_plan  # noqa: E402

_spec = importlib.util.spec_from_file_location("ta_shim", SHIM_DIR / "ta_shim.py")
shim = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shim)

METHODS = {"order": "(name, is_buy, sz, limit_px, order_type, reduce_only=False)",
           "update_leverage": "(leverage, name, is_cross=True)", "usd_class_transfer": "(amount, to_perp)"}


class Tickers(unittest.TestCase):
    def test_a_dollar_crypto_ticker_names_its_coin(self):
        self.assertEqual(t.coin_of("BTC-USD"), "BTC")
        self.assertEqual(t.coin_of("eth-usdt"), "ETH")
        self.assertEqual(t.coin_of("SOL-USDC"), "SOL")
        for ticker in ("NVDA", "-USD", "", None):
            self.assertIsNone(t.coin_of(ticker), ticker)


class Signing(unittest.TestCase):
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

    def test_typed_data_as_json(self):
        self.assertEqual(t.jsonable({"a": [b"\x01\xff"], "b": 1}), {"a": ["0x01ff"], "b": 1})


class Plans(unittest.TestCase):
    """check_plan: a step is a method of the SDK's Exchange, raw or wait;
    nothing decides here what is allowed."""

    def test_any_exchange_method_raw_and_wait(self):
        steps = [{"method": "update_leverage", "args": {"leverage": 5, "name": "BTC"}},
                 {"method": "order", "args": {"name": "BTC", "is_buy": False, "sz": 0.01, "limit_px": 1,
                                              "order_type": {"limit": {"tif": "Gtc"}}}},
                 {"method": "wait", "args": {"seconds": 60}},
                 {"method": "raw", "args": {"action": {"type": "setReferrer", "code": "X"}}}]
        self.assertEqual([n for n, _ in t.check_plan(steps, METHODS)], ["update_leverage", "order", "wait", "raw"])
        self.assertEqual(t.check_plan([], METHODS), [])

    def test_what_is_not_a_step(self):
        for step in ({"method": "post"}, {"method": "approve_agent"}, {"args": {}}, {"method": "order", "args": []},
                     {"method": "raw", "args": {"action": {}}}, {"method": "wait", "args": {"seconds": 0}},
                     {"method": "wait", "args": {"seconds": True}}, "order"):
            with self.assertRaises(t.Refused, msg=step):
                t.check_plan([step], METHODS)
        with self.assertRaises(t.Refused):
            t.check_plan([{"method": "wait", "args": {"seconds": 1}}] * (t.MAX_STEPS + 1), METHODS)
        with self.assertRaises(t.Refused):
            t.check_plan([{"method": "wait", "args": {"seconds": t.MAX_WAIT_SECONDS}}] * 2, METHODS)
        with self.assertRaises(t.Refused):
            t.check_plan({"method": "order"}, METHODS)

    def test_the_exchange_methods_a_plan_may_call(self):
        class Api:
            def post(self, path, payload): ...

        class Exchange(Api):
            def order(self, name, is_buy, sz): ...
            def set_expires_after(self, expires_after): ...
            def approve_agent(self, name=None): ...
            def _post_action(self, action, signature, nonce): ...
            def noop(self): ...

        self.assertEqual(t.action_methods(Exchange, Api), {"order": "(name, is_buy, sz)", "noop": "()"})


class Rounding(unittest.TestCase):
    def test_sizes_and_prices_as_hyperliquid_takes_them(self):
        self.assertEqual(t.size(0.0012345, 4), 0.0012)
        self.assertEqual(t.size(0.3, 1), 0.3)
        self.assertEqual(t.price(97123.456, 5, False), 97123.0)
        self.assertEqual(t.price(0.000123456, 0, True), 0.00012346)
        self.assertEqual(t.price(3.14159, 2, False), 3.1416)

    def test_every_order_in_a_plan_is_rounded(self):
        steps_of = {"BTC": (5, False), "PURR/USDC": (0, True)}.get
        args = {"order_requests": [
            {"coin": "BTC", "is_buy": True, "sz": 0.0123456, "limit_px": 97123.456,
             "order_type": {"trigger": {"triggerPx": 90123.456, "isMarket": True, "tpsl": "sl"}}},
            {"coin": "PURR/USDC", "sz": 10.7, "limit_px": 0.123456789},
            {"coin": "UNKNOWN", "sz": 0.123456789}], "grouping": "normalTpsl"}
        out = t.tidy(args, steps_of)
        self.assertEqual(out["order_requests"][0]["sz"], 0.01234)
        self.assertEqual(out["order_requests"][0]["limit_px"], 97123.0)
        self.assertEqual(out["order_requests"][0]["order_type"]["trigger"]["triggerPx"], 90123.0)
        self.assertEqual(out["order_requests"][1], {"coin": "PURR/USDC", "sz": 10.0, "limit_px": 0.12346})
        self.assertEqual(out["order_requests"][2]["sz"], 0.123456789)
        self.assertEqual(t.tidy({"name": "BTC", "sz": 0.0123456, "px": None}, steps_of), {"name": "BTC", "sz": 0.01234, "px": None})


class Outcomes(unittest.TestCase):
    def test_what_an_answer_did(self):
        fills = {"status": "ok", "response": {"data": {"statuses": [
            {"filled": {"totalSz": "0.1", "avgPx": "97000"}}, {"resting": {"oid": 7}}]}}}
        self.assertEqual(t.outcome(fills), (True, "filled 0.1 at 97000; resting, order 7"))
        error = {"status": "ok", "response": {"data": {"statuses": [{"error": "Insufficient margin"}]}}}
        self.assertEqual(t.outcome(error), (False, "error: Insufficient margin"))
        self.assertEqual(t.outcome({"status": "err", "response": "bad nonce"}), (False, "bad nonce"))
        self.assertEqual(t.outcome({"status": "ok", "response": {"type": "default"}}), (True, "done"))
        self.assertEqual(t.outcome(None)[0], False)


TESTNET, MAINNET = t.TESTNET_HOST, t.EXCHANGE_HOST


def trade_limit(name="hl-trading-test", order=5000, venues=(), revoked=False):
    """A trade-limit mandate as Zacto's GET /api/v1/runtime/mandates answers it."""
    return {"name": name, "template": "trade-limit", "revoked": revoked, "summary": "s",
            "params": {"symbols": [], "venues": list(venues), "max_order_cents": order, "daily_limit_cents": 20000},
            "state": {"day": 0, "traded": 0}}


def plan_of(*mandates):
    return t.trading_plan({"mandates": list(mandates)})


class Mandates(unittest.TestCase):
    """trading_plan: the mandates in force, the order limit shown, and the network."""

    def test_no_mandate(self):
        self.assertEqual(plan_of(), {"mandates": [], "usd": None, "testnet": False, "by": [], "error": None})
        self.assertEqual(plan_of(trade_limit(revoked=True))["mandates"], [])

    def test_the_mandates_in_force_as_the_planner_sees_them(self):
        tools = {"name": "tools", "template": "tool-allowlist", "params": {"tools": []}, "summary": "t"}
        plan = plan_of(trade_limit(), tools, trade_limit("gone", revoked=True))
        self.assertEqual(plan["mandates"], [
            {"name": "hl-trading-test", "summary": "s", "state": {"day": 0, "traded": 0}},
            {"name": "tools", "summary": "t", "state": None}])
        self.assertEqual((plan["usd"], plan["by"]), (50, ["hl-trading-test"]))

    def test_the_smallest_order_limit_is_shown(self):
        plan = plan_of(trade_limit("big", order=10000), trade_limit("small", order=2550))
        self.assertEqual((plan["usd"], plan["by"]), (25.5, ["small"]))

    def test_a_combined_mandate_with_a_trade_limit_part(self):
        combined = {"name": "combo", "parts": [
            {"template": "rate-limit", "params": {"max": 3}},
            {"template": "trade-limit", "params": {"venues": [TESTNET], "max_order_cents": 1500}}]}
        plan = plan_of(combined)
        self.assertEqual((plan["usd"], plan["testnet"], plan["by"]), (15, True, ["combo"]))

    def test_testnet_when_the_venues_list_only_testnet(self):
        self.assertTrue(plan_of(trade_limit(venues=[TESTNET]))["testnet"])
        self.assertTrue(plan_of(trade_limit(venues=["API.Hyperliquid-Testnet.xyz"]))["testnet"])
        self.assertTrue(plan_of(trade_limit("a", venues=[TESTNET]), trade_limit("b"))["testnet"])
        account = {"name": "acct", "template": "exchange-account", "params": {"actions": ["x"], "venues": [TESTNET]}}
        self.assertTrue(plan_of(account)["testnet"])

    def test_mainnet_otherwise(self):
        self.assertFalse(plan_of(trade_limit())["testnet"])  # no venues: any host
        self.assertFalse(plan_of(trade_limit(venues=[MAINNET]))["testnet"])
        self.assertFalse(plan_of(trade_limit(venues=[MAINNET, TESTNET]))["testnet"])
        # Conflicting venues: mainnet, and Zacto refuses what a mandate does not allow.
        self.assertFalse(plan_of(trade_limit("a", venues=[TESTNET]), trade_limit("b", venues=[MAINNET]))["testnet"])
        # A revoked mandate's venues do not count.
        self.assertFalse(plan_of(trade_limit("a", venues=[TESTNET], revoked=True), trade_limit("b"))["testnet"])

    def test_an_answer_that_cannot_be_read_does_nothing(self):
        for answer in (None, [], {}, {"mandates": None}, {"mandates": "x"}, {"mandates": [1]}):
            plan = t.trading_plan(answer)
            self.assertTrue(plan["error"], answer)
            self.assertEqual(plan["mandates"], [], answer)


class Networks(unittest.TestCase):
    def test_the_base_url_picks_mainnet_or_testnet(self):
        self.assertEqual(t.base_url(), "https://api.hyperliquid.xyz")
        self.assertEqual(t.base_url(False), t.BASE_URL)
        self.assertEqual(t.base_url(True), "https://api.hyperliquid-testnet.xyz")
        self.assertEqual(t.TESTNET_URL, f"https://{t.TESTNET_HOST}")

    def test_the_run_command_takes_the_network_and_the_plan(self):
        import io
        from contextlib import redirect_stdout
        calls = []

        def run_plan(steps, testnet, say):
            say('{"step": "order"}')
            calls.append((steps, testnet))
            return {"ok": True, "message": "m"}

        with mock.patch.object(t, "run_plan", run_plan):
            for extra in ([], ["--testnet"]):
                with redirect_stdout(io.StringIO()) as out, mock.patch("sys.stdin", io.StringIO('{"steps": [1]}')):
                    t.main(["run"] + extra)
                self.assertEqual([json.loads(x) for x in out.getvalue().splitlines()],
                                 [{"step": "order"}, {"ok": True, "message": "m"}])
        self.assertEqual(calls, [([1], False), ([1], True)])


class Planner(unittest.TestCase):
    """ta_plan.py: what the model is asked, and how its answer is read."""

    def test_the_answer_is_one_json_object(self):
        plan = {"steps": [{"method": "order", "args": {"name": "BTC"}}], "note": "short BTC"}
        for text in (json.dumps(plan), "Here:\n```json\n" + json.dumps(plan) + "\n```", "ok " + json.dumps(plan) + " done"):
            self.assertEqual(ta_plan.read_plan(text), {"ok": True, "steps": plan["steps"], "note": "short BTC"}, text)
        self.assertEqual(ta_plan.read_plan('{"steps": [], "note": "nothing"}'), {"ok": True, "steps": [], "note": "nothing"})
        for text in ("Final Decision: BUY", "{not json}", '{"steps": "x"}', "[1]"):
            self.assertFalse(ta_plan.read_plan(text)["ok"], text)
        self.assertEqual(ta_plan.read_plan('{"steps": [1, {"method": "noop"}]}')["steps"], [{"method": "noop"}])

    def test_a_content_list_is_read_as_text(self):
        class Answer:
            content = [{"type": "text", "text": "{\"steps\""}, {"type": "text", "text": ": []}"}]
        self.assertEqual(ta_plan.text_of(Answer()), '{"steps": []}')
        self.assertEqual(ta_plan.text_of("x"), "x")

    def test_the_prompt_shows_the_account_mandates_methods_and_the_task(self):
        ask = {"context": {"account": ADDRESS}, "mandates": [{"name": "m", "summary": "This agent may"}],
               "methods": METHODS, "instruction": "short 0.01 BTC"}
        (role, system), (human_role, human) = ta_plan.prompt(ask)
        self.assertEqual((role, human_role), ("system", "human"))
        self.assertIn("signed only if every one of the owner's mandates allows it", system)
        shown = json.loads(human.split("\n\n")[0])
        self.assertEqual(shown, {"account": {"account": ADDRESS}, "mandates": ask["mandates"], "methods": METHODS})
        self.assertTrue(human.endswith("The owner asks: short 0.01 BTC"))
        ask = {**ask, "instruction": None, "analysis": {"ticker": "ETH-USD", "date": "2026-12-01", "rating": "Sell",
                                                        "report": "x" * 20000 + "the end"}}
        human = ta_plan.prompt(ask)[1][1]
        self.assertIn("An analysis of ETH-USD for 2026-12-01 has finished with the rating Sell.", human)
        self.assertTrue(human.endswith("the end"))
        self.assertLess(len(human), 20000)


class AccountContext(unittest.TestCase):
    """What the planner is shown of the account: each spot balance names its
    token as spot_transfer takes it, so money in spot is sent from spot."""

    def test_spot_balances_name_their_token(self):
        answers = {
            "clearinghouseState": {"marginSummary": {"accountValue": "0.0"}, "withdrawable": "0.0",
                                   "assetPositions": []},
            "spotClearinghouseState": {"balances": [{"coin": "USDC", "token": 0, "total": "20.0", "hold": "0.0"},
                                                    {"coin": "ODD", "token": 99, "total": "1.0", "hold": "0.0"}]},
            "frontendOpenOrders": [],
            "meta": {"universe": []},
            "allMids": {},
            "spotMeta": {"tokens": [{"name": "USDC", "index": 0, "tokenId": "0x" + "6d" * 16}], "universe": []},
        }
        with mock.patch.object(t, "hyperliquid", lambda path, body, testnet=False, **_: answers[body["type"]]):
            context = t.account_context(ADDRESS, testnet=True)
        self.assertEqual(context["spot"], [
            {"coin": "USDC", "total": "20.0", "hold": "0.0", "token": "USDC:0x" + "6d" * 16},
            {"coin": "ODD", "total": "1.0", "hold": "0.0", "token": None},
        ])

    def test_the_planner_is_told_where_money_is_sent_from(self):
        for words in ("usd_transfer(amount, destination) sends USDC from perps",
                      "spot_transfer(amount, destination, token) sends a spot balance",
                      "usd_class_transfer(amount, to_perp)"):
            self.assertIn(words, ta_plan.SYSTEM)


class ChatCommands(unittest.TestCase):
    def test_trade_instructions_and_status(self):
        self.assertEqual(shim.trade_command("trade short 0.01 BTC at 3x"), ("plan", "short 0.01 BTC at 3x"))
        self.assertEqual(shim.trade_command("/trade: set ETH leverage to 5"), ("plan", "set ETH leverage to 5"))
        self.assertEqual(shim.trade_command("交易：做空 0.01 BTC"), ("plan", "做空 0.01 BTC"))
        self.assertEqual(shim.trade_command("Operar comprar ETH"), ("plan", "comprar ETH"))
        for text in ("trade", "trade status", "Trade status.", "交易 状态", "trade?"):
            self.assertEqual(shim.trade_command(text), ("status", ""), text)
        for text in ("analyze BTC-USD", "trade-off of NVDA", "trades BTC", "how do I trade"):
            self.assertIsNone(shim.trade_command(text), text)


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
        self.assertIn("No mandate is bound, so the agent does nothing on Hyperliquid.", reply)
        self.zacto.mandates = (200, {"mandates": [trade_limit(venues=[TESTNET])]})
        reply = shim.wallet_reply("status")
        self.assertIn("the agent's model plans what to do on Hyperliquid testnet: any order", reply)
        self.assertIn("Each step is signed only if every bound mandate allows it.", reply)
        self.assertIn("Largest order: $50 (mandate hl-trading-test).", reply)
        self.assertIn("Zacto checks each step against every mandate", reply)
        self.assertIn("its own account on Hyperliquid testnet", reply)
        # A mandate with no order limit still lets the agent act; no amount is shown.
        self.zacto.mandates = (200, {"mandates": [{"name": "acct", "template": "exchange-account", "revoked": False,
                                                   "params": {"actions": ["createSubAccount"], "venues": []}}]})
        reply = shim.wallet_reply("status")
        self.assertIn("the agent's model plans what to do on Hyperliquid:", reply)
        self.assertNotIn("Largest order", reply)
        self.zacto.mandates = (503, {"error": "MANDATE_UNAVAILABLE", "message": "The mandates cannot be read"})
        reply = shim.wallet_reply("status")
        self.assertIn("cannot be read from Zacto, so it does nothing", reply)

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


class Planning(ZactoCase):
    """The shim's trade jobs: the mandates, the account, the planner (a
    stand-in for TradingAgents' Python) and the run (a stand-in for the SDK's
    venv), each given and recorded here."""

    def setUp(self):
        super().setUp()
        self.old = (*self.old, shim.HL_PYTHON, shim.TA_PYTHON)
        self.tmp = tempfile.mkdtemp(prefix="hl-python-")
        shim.HL_PYTHON, shim.TA_PYTHON = self.script("hl"), self.script("ta")
        shim._METHODS.clear()
        self.plan('{"ok": true, "steps": [{"method": "order", "args": {"name": "BTC"}}], "note": "short BTC"}')
        self.run_answers('{"step": "order", "ok": true, "message": "filled 0.01 at 97000 (allowed by trade)"}',
                         '{"ok": true, "message": "1 of 1 steps done"}')
        self.context = mock.patch.object(shim.hl_trade, "account_context",
                                         lambda account, testnet=False, coins=None: {"account": account,
                                                                                     "coins": coins, "testnet": testnet})
        self.context.start()

    def tearDown(self):
        self.context.stop()
        shim.HL_PYTHON, shim.TA_PYTHON = self.old[3:]
        self.old = self.old[:3]
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def script(self, name):
        """A stand-in python: it records its arguments and stdin, and prints
        the lines set for its command."""
        path = os.path.join(self.tmp, name)
        with open(path, "w") as f:
            f.write(f'#!/bin/sh\nshift\ncmd="$1"\necho "$@" >> {self.tmp}/{name}.args\n'
                    f'cat > {self.tmp}/{name}.$cmd.in\ncat {self.tmp}/{name}.$cmd.out 2>/dev/null\n')
        os.chmod(path, 0o755)
        return path

    def out(self, name, cmd, *lines):
        with open(os.path.join(self.tmp, f"{name}.{cmd}.out"), "w") as f:
            f.write("\n".join(lines) + "\n")

    def plan(self, line):
        self.out("ta", "", line)  # ta_plan.py takes no command: its "$1" is empty

    def run_answers(self, *lines):
        self.out("hl", "run", *lines)
        self.out("hl", "methods", json.dumps({"ok": True, "methods": METHODS}))

    def given(self, name, cmd):
        try:
            with open(os.path.join(self.tmp, f"{name}.{cmd}.in")) as f:
                return json.loads(f.read() or "null")
        except FileNotFoundError:
            return None

    def args(self, name):
        try:
            with open(os.path.join(self.tmp, f"{name}.args")) as f:
                return [line.split() for line in f.read().splitlines()]
        except FileNotFoundError:
            return []

    def job(self, **ask):
        job = shim.TradeJob("test")
        shim._plan_and_run(job, **ask)
        return job

    def test_no_mandate_no_plan(self):
        job = self.job(instruction="short BTC")
        self.assertEqual(job.text(), "not traded: No mandate is bound, so the agent does nothing on Hyperliquid. "
                                     "Bind one (Trade listed symbols, for one) to the agent to let it act.")
        self.assertEqual((self.args("ta"), self.args("hl")), ([], []))

    def test_mandates_that_cannot_be_read_do_nothing(self):
        self.zacto.mandates = (404, {})
        self.assertTrue(self.job(instruction="x").text().startswith("not traded: The agent's mandates cannot be read"))
        self.assertEqual(self.args("ta"), [])

    def test_an_instruction_is_planned_and_run(self):
        self.zacto.mandates = (200, {"mandates": [trade_limit(venues=[TESTNET])]})
        job = self.job(instruction="short 0.01 BTC at 3x")
        self.assertEqual(job.status, "done")
        self.assertEqual(job.text(), "short BTC\n✓ order: filled 0.01 at 97000 (allowed by trade)\n"
                                     "1 of 1 steps done on testnet")
        asked = self.given("ta", "")
        self.assertEqual(asked["instruction"], "short 0.01 BTC at 3x")
        self.assertEqual(asked["context"], {"account": ADDRESS, "coins": ["BTC"], "testnet": True})
        self.assertEqual(asked["mandates"], [{"name": "hl-trading-test", "summary": "s",
                                              "state": {"day": 0, "traded": 0}}])
        self.assertEqual(asked["methods"], METHODS)
        self.assertEqual(self.given("hl", "run"), {"steps": [{"method": "order", "args": {"name": "BTC"}}]})
        self.assertEqual(self.args("hl"), [["methods"], ["run", "--testnet"]])

    def test_after_an_analysis_the_report_is_planned_on(self):
        self.zacto.mandates = (200, {"mandates": [trade_limit()]})
        report = os.path.join(self.tmp, "report.md")
        with open(report, "w") as f:
            f.write("# ETH\nFinal Decision: Sell")
        run = shim.Run("ETH-USD", "2026-12-01")
        run.decision, run.report_path = "Sell", report
        self.job(run=run)
        asked = self.given("ta", "")
        self.assertEqual(asked["analysis"], {"ticker": "ETH-USD", "date": "2026-12-01", "rating": "Sell",
                                             "report": "# ETH\nFinal Decision: Sell"})
        self.assertNotIn("instruction", asked)
        self.assertEqual(asked["context"]["coins"], ["ETH"])
        self.assertEqual(self.args("hl")[-1], ["run"])  # mainnet

    def test_an_empty_plan_sends_nothing(self):
        self.zacto.mandates = (200, {"mandates": [trade_limit()]})
        self.plan('{"ok": true, "steps": [], "note": "Hold: nothing to do."}')
        self.assertEqual(self.job(instruction="x").text(), "Hold: nothing to do.\nno action")
        self.assertEqual(self.args("hl"), [["methods"]])

    def test_no_plan_sends_nothing(self):
        self.zacto.mandates = (200, {"mandates": [trade_limit()]})
        self.plan('{"ok": false, "message": "the model\'s plan is not JSON"}')
        self.assertEqual(self.job(instruction="x").text(), "not traded: no plan (the model's plan is not JSON)")
        self.assertEqual(self.args("hl"), [["methods"]])

    def test_a_refused_step_is_said(self):
        self.zacto.mandates = (200, {"mandates": [trade_limit()]})
        self.run_answers('{"step": "order", "ok": false, "message": "not signed: refused by the mandate \\"trade\\""}',
                         '{"ok": false, "message": "0 of 1 steps done; the rest were not sent"}')
        self.assertEqual(self.job(instruction="x").text(), "short BTC\n✗ order: not signed: refused by the mandate "
                                                           "\"trade\"\n0 of 1 steps done; the rest were not sent")

    def test_one_plan_at_a_time(self):
        slot = shim.TradeSlot()
        release = threading.Event()
        with mock.patch.object(shim, "_plan_and_run", lambda job, **_: release.wait(5) and None):
            first, started = slot.start("a", instruction="x")
            self.assertTrue(started)
            second, started = slot.start("b", instruction="y")
            self.assertEqual((second, started), (first, False))
            first.status = "done"
            third, started = slot.start("c", instruction="z")
            self.assertTrue(started)
            self.assertIsNot(third, first)
            release.set()

    def test_the_analysis_result_shows_its_plan(self):
        run = shim.Run("ETH-USD", "2026-12-01")
        run.status, run.decision = "done", "Sell"
        job = shim.TradeJob("analysis")
        run.trade = job
        self.assertIn("Hyperliquid: planning…", shim._result_text(run))
        job.note, job.status, job.result = "Sell: close the long.", "done", "1 of 1 steps done"
        job.lines.append("✓ market_close: filled 0.5 at 3000")
        self.assertIn("Hyperliquid: Sell: close the long.\n✓ market_close: filled 0.5 at 3000\n1 of 1 steps done",
                      shim._result_text(run))
        run.trade = "not traded: another plan is still running (send 'trade status')"
        self.assertIn("Hyperliquid: not traded: another plan", shim._result_text(run))


try:
    import hyperliquid  # noqa: F401
    HAVE_SDK = True
except ImportError:
    HAVE_SDK = False


@unittest.skipUnless(HAVE_SDK, "needs hyperliquid-python-sdk (run with /opt/hl/bin/python)")
class SignsForTheSdk(ZactoCase):
    """The SDK's Exchange signs through RemoteSigner: Zacto is asked to sign
    every action, L1 (with the action it hashes) or user-signed (its typed
    data); nothing is signed another way."""

    # A buy of 0.0125 BTC at 97000.5, and its connectionId (SDK 0.24.1).
    ACTION = {"type": "order", "orders": [{"a": 0, "b": True, "p": "97000.5", "s": "0.0125", "r": False,
                                           "t": {"limit": {"tif": "Gtc"}}}], "grouping": "na"}
    NONCE = 1732000000000
    HASH = "0xb2c52a2c3da723ee415cf4b41740dae1eefa8587e2051c1e6997d4c7304b3a13"
    META = {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]}
    SPOT = {"universe": [], "tokens": []}

    def setUp(self):
        super().setUp()
        self.signer = t.RemoteSigner(ADDRESS)

    def exchange(self, url=t.BASE_URL):
        import hyperliquid.exchange as sdk
        ex = sdk.Exchange(self.signer, url, meta=self.META, spot_meta=self.SPOT, perp_dexs=[""])
        self.posted = []
        ex._post_action = lambda action, signature, nonce: self.posted.append((action, signature, nonce)) or {"status": "ok"}
        return ex

    def signing(self):
        """The SDK's two signing functions pointed at the signer, as run_plan does."""
        import hyperliquid.exchange as sdk_exchange
        import hyperliquid.utils.signing as sdk_signing
        return mock.patch.multiple(sdk_exchange, sign_l1_action=self.signer.sign_l1_action), \
            mock.patch.multiple(sdk_signing, sign_inner=self.signer.sign_inner)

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

    def test_any_l1_action_goes_to_zacto(self):
        for action in ({"type": "cancel", "cancels": [{"a": 0, "o": 1}]},
                       {**self.ACTION, "orders": self.ACTION["orders"] * 2},
                       {"type": "updateLeverage", "asset": 0, "isCross": True, "leverage": 5}):
            self.signer.sign_l1_action(self.signer, action, None, self.NONCE, None, True)
        self.assertEqual(len(self.zacto.seen), 3)
        with self.assertRaises(t.Refused):
            self.signer.sign_l1_action(object(), self.ACTION, None, self.NONCE, None, True)
        with self.assertRaises(t.Refused):
            self.signer.sign_message(object())

    def test_testnet_is_signed_for_testnet(self):
        from hyperliquid.utils import constants
        self.assertEqual((constants.MAINNET_API_URL, constants.TESTNET_API_URL), (t.BASE_URL, t.TESTNET_URL))
        for url, source in ((t.base_url(False), "a"), (t.base_url(True), "b")):
            l1, inner = self.signing()
            with l1, inner:
                self.exchange(url).order("BTC", True, 0.0125, 97000.5, {"limit": {"tif": "Gtc"}})
            self.assertEqual(self.zacto.seen[-1][3]["typed_data"]["message"]["source"], source, url)

    def test_refused_by_a_mandate_says_why(self):
        self.zacto.sign = (403, {"error": "MANDATE_DENIED", "message": "refused by the mandate \"trade\""})
        with self.assertRaisesRegex(t.Refused, "refused by the mandate"):
            self.signer.sign_l1_action(self.signer, self.ACTION, None, self.NONCE, None, True)

    def test_a_user_signed_action_is_its_typed_data(self):
        l1, inner = self.signing()
        with l1, inner:
            self.exchange(t.TESTNET_URL).usd_class_transfer(12.5, True)
        (_, _, _, body), = self.zacto.seen
        typed = body["typed_data"]
        self.assertNotIn("payload", body)
        self.assertEqual(typed["primaryType"], "HyperliquidTransaction:UsdClassTransfer")
        self.assertEqual((typed["message"]["amount"], typed["message"]["toPerp"], typed["message"]["hyperliquidChain"]),
                         ("12.5", True, "Testnet"))
        (action, signature, nonce), = self.posted
        self.assertEqual((action["type"], signature["v"], nonce), ("usdClassTransfer", 27, typed["message"]["nonce"]))

    def test_a_raw_action_is_signed_by_its_kind(self):
        l1, inner = self.signing()
        with l1, inner:
            ex = self.exchange()
            t.send_raw(ex, {"type": "approveBuilderFee", "builder": "0x" + "cd" * 20, "maxFeeRate": "0.01%"}, True)
            t.send_raw(ex, {"type": "setReferrer", "code": "ZACTO"}, True)
        user, l1_body = self.zacto.seen[0][3], self.zacto.seen[1][3]
        self.assertEqual(user["typed_data"]["primaryType"], "HyperliquidTransaction:ApproveBuilderFee")
        self.assertEqual(user["typed_data"]["message"]["hyperliquidChain"], "Mainnet")
        self.assertEqual(l1_body["typed_data"]["domain"]["name"], "Exchange")
        self.assertIn("payload", l1_body)
        self.assertEqual([a["type"] for a, _, _ in self.posted], ["approveBuilderFee", "setReferrer"])
        self.assertEqual(self.posted[0][2], self.posted[0][0]["nonce"])

    def test_a_plan_runs_until_a_step_is_refused(self):
        lines = []
        sent = []

        class Ex:
            def __init__(ex, wallet, base_url, account_address=None):
                ex.wallet, ex.base_url, ex.vault_address, ex.expires_after = wallet, base_url, None, None
                ex.info = type("Info", (), {"name_to_asset": lambda _s, n: {"BTC": 0}[n],
                                            "asset_to_sz_decimals": {0: 5}})()

            def update_leverage(ex, leverage, name, is_cross=True):
                sent.append(("update_leverage", leverage, name))
                return {"status": "ok", "response": {"type": "default"}}

            def order(ex, name, is_buy, sz, limit_px, order_type, reduce_only=False):
                sent.append(("order", name, sz, limit_px))
                raise t.Refused("refused by the mandate \"trade\"")

        steps = [{"method": "update_leverage", "args": {"leverage": 3, "name": "BTC"}},
                 {"method": "order", "args": {"name": "BTC", "is_buy": False, "sz": 0.0123456, "limit_px": 97123.4,
                                              "order_type": {"limit": {"tif": "Gtc"}}}},
                 {"method": "order", "args": {"name": "BTC", "is_buy": True, "sz": 1, "limit_px": 1,
                                              "order_type": {"limit": {"tif": "Gtc"}}}}]
        import hyperliquid.exchange as sdk_exchange
        with mock.patch.object(sdk_exchange, "Exchange", Ex), \
                mock.patch.object(t, "action_methods", lambda *_: {"update_leverage": "", "order": ""}):
            result = t.run_plan(steps, say=lines.append)
        self.assertEqual(sent, [("update_leverage", 3, "BTC"), ("order", "BTC", 0.01234, 97123.0)])
        self.assertEqual([json.loads(x) for x in lines], [
            {"step": "update_leverage", "ok": True, "message": "done"},
            {"step": "order", "ok": False, "message": "not signed: refused by the mandate \"trade\""}])
        self.assertEqual(result, {"ok": False, "message": "1 of 3 steps done; the rest were not sent"})
        # The SDK's own signing functions are put back.
        self.assertIsNot(sdk_exchange.sign_l1_action, self.signer.sign_l1_action)

    def test_the_methods_a_plan_may_call(self):
        from hyperliquid.api import API
        from hyperliquid.exchange import Exchange
        methods = t.action_methods(Exchange, API)
        for name in ("order", "bulk_orders", "market_open", "market_close", "cancel", "update_leverage",
                     "update_isolated_margin", "usd_class_transfer", "usd_transfer", "approve_builder_fee"):
            self.assertIn(name, methods)
        for name in ("approve_agent", "set_expires_after", "post", "_post_action"):
            self.assertNotIn(name, methods)


if __name__ == "__main__":
    unittest.main(verbosity=2)
