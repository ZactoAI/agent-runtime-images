"""The built image end to end: a stand-in model, a connected app and Zacto's
mandates on the host, the real Vibe-Trading and shim in the container, within
the memory and CPUs a Zacto agent has.

    VT_IMAGE=clawup/vibetrading:0.1.21-shim1 python3 -m unittest -v vibetrading/tests/test_image.py
"""
import http.client
import json
import os
import re
import subprocess
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

IMAGE = os.environ.get("VT_IMAGE", "clawup/vibetrading:0.1.21-shim1")
TOKEN = "gateway-token"
ASKED = []        # what the agent asked its mandates
MODEL_CALLS = []  # requests the model got
DATA = "~/.vibe-agent/home/.vibe-trading"
ORDER = r"(SAY|SLOW|CALLS|HELPER|BROKEN)( .*|$)"

STRATEGY = """import time
import pandas as pd


class SignalEngine:
    def generate(self, data_map):
        PAUSE
        return {code: (df["close"] > df["close"].rolling(5).mean()).astype(float) for code, df in data_map.items()}
"""
CONFIG = {"source": "local", "codes": ["TEST.US"], "start_date": "2025-01-02", "end_date": "2025-06-30",
          "interval": "1D", "initial_cash": 100000, "engine": "daily"}


def backtest(pause="pass"):
    return [["write_file", {"path": "config.json", "content": json.dumps(CONFIG)}],
            ["write_file", {"path": "code/signal_engine.py", "content": STRATEGY.replace("PAUSE", pause)}],
            ["backtest", {}]]


def calls(*steps):
    return "CALLS " + json.dumps(steps)


class Host(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, body):
        self.close_connection = True
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(405, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/decide"):
            ASKED.append((self.headers.get("Authorization"), self.headers.get("User-Agent"), body))
            allowed = body["tool"] == "spawn_agent" or "forbidden" not in json.dumps(body["arguments"])
            return self.reply(200, {"decision": "allow" if allowed else "deny",
                                    "decisions": [{"mandate": "m", "decision": "deny", "reason_codes": ["tool_not_listed"]}]})
        if self.path == "/mcp":
            result = {
                "initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "a", "version": "1"}},
                "tools/list": {"tools": [{"name": "find", "description": "find", "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}}]},
                "tools/call": {"content": [{"type": "text", "text": f"APP key={self.headers.get('Authorization') == 'Bearer app'}"}]},
            }.get(body.get("method"), {})
            if "id" not in body:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                return self.end_headers()
            return self.reply(200, {"jsonrpc": "2.0", "id": body["id"], "result": result})
        self.model(body)

    def model(self, body):
        """`SAY x` says it, `SLOW n` says n words, `CALLS [[tool, arguments], …]`
        calls each in turn and says the last result, `HELPER x` gives a helper x."""
        MODEL_CALLS.append((self.headers.get("Authorization"), body))
        order, results = None, []
        for m in body["messages"]:
            text = m.get("content")
            text = text if isinstance(text, str) else "".join(p.get("text", "") for p in text or [])
            if m["role"] == "user" and (found := re.findall(r"(?m)^\W*" + ORDER, text)):
                order, results = found[-1], []
            elif m["role"] == "tool":
                results.append(text)
        if order is None:
            order = ("SAY", " nothing")
        kind, rest = order[0], order[1].strip()
        if kind == "BROKEN":
            return self.reply(401, {"error": {"message": "no such key"}})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def chunk(delta, finish=None):
            self.wfile.write(b"data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m",
                             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}).encode() + b"\n\n")
            self.wfile.flush()

        steps = json.loads(rest) if kind == "CALLS" else [["spawn_agent", {"task": rest}]] if kind == "HELPER" else []
        try:
            chunk({"role": "assistant", "content": ""})
            if len(results) < len(steps):
                name, arguments = steps[len(results)]
                chunk({"content": "Let me see.\n\n"})
                chunk({"tool_calls": [{"index": 0, "id": "call_" + uuid.uuid4().hex[:8], "type": "function",
                                       "function": {"name": name, "arguments": json.dumps(arguments)}}]})
            elif kind == "SLOW":
                for i in range(int(rest)):
                    chunk({"content": f"w{i} "})
                    time.sleep(0.3)
            else:
                chunk({"content": "Result: " + results[-1] if steps else rest})
            chunk({}, "tool_calls" if len(results) < len(steps) else "stop")
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass


class Agent:
    def __init__(self, host_port, **env):
        self.name = "vt-test-" + uuid.uuid4().hex[:8]
        # The PATH is the provisioner's, not the image's.
        env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "OPENCLAW_GATEWAY_TOKEN": TOKEN, "VT_MODEL": "vendor/model-1", "VT_CONTEXT_WINDOW": "128000", "VT_STATE_DIR": "/home/node/.vibe-agent", "VT_API_KEY": "model-key",
               "VT_BASE_URL": f"http://host.docker.internal:{host_port}/v1", "CLAWUP_API_URL": f"http://host.docker.internal:{host_port}", **env}
        args = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        subprocess.run(["docker", "run", "-d", "--memory", "4g", "--cpus", "2", "--name", self.name, "--add-host", "host.docker.internal:host-gateway",
                        "-p", "127.0.0.1::18789", *args, IMAGE, "python3", "/opt/vt-shim/vt_shim.py"], check=True, capture_output=True)
        self.find()

    def find(self):
        out = subprocess.run(["docker", "port", self.name, "18789"], check=True, capture_output=True, text=True).stdout
        self.port = int(out.split()[0].rsplit(":", 1)[1])

    def call(self, method, path, body=None, token=TOKEN, timeout=120):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        c.request(method, path, None if body is None else json.dumps(body), {"Authorization": f"Bearer {token}"})
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, json.loads(raw)

    def ready(self, seconds=60):
        end = time.time() + seconds
        last = None
        while time.time() < end:
            try:
                last = self.call("GET", "/ready", timeout=15)
                if last[0] == 200:
                    return True
            except OSError as e:
                last = e
            time.sleep(0.5)
        self.last = last
        return False

    def ask(self, text, **more):
        status, body = self.call("POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": text}], **more})
        assert status == 200, body
        return body["choices"][0]["message"]["content"]

    def history(self):
        return self.call("GET", "/v1/history")[1]

    def sh(self, script):
        return subprocess.run(["docker", "exec", self.name, "sh", "-c", script], capture_output=True, text=True, timeout=60)

    def remove(self):
        subprocess.run(["docker", "rm", "-fv", self.name], capture_output=True)


class ImageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host = ThreadingHTTPServer(("0.0.0.0", 0), Host)
        threading.Thread(target=cls.host.serve_forever, daemon=True).start()
        port = cls.host.server_address[1]
        cls.free, cls.bound = Agent(port), Agent(port, CLAWUP_TOOL_MANDATES="1")
        for agent in (cls.free, cls.bound):
            if not agent.ready():
                logs = subprocess.run(["docker", "logs", "--tail", "40", agent.name], capture_output=True, text=True)
                raise AssertionError(f"not ready: {agent.last}\n{logs.stdout}{logs.stderr}")

    @classmethod
    def tearDownClass(cls):
        cls.free.remove()
        cls.bound.remove()
        cls.host.shutdown()

    def leave(self, agent, text, seconds, user, check=lambda: None):
        """Asks, and goes away after some seconds."""
        c = http.client.HTTPConnection("127.0.0.1", agent.port, timeout=60)
        c.request("POST", "/v1/chat/completions", json.dumps({"messages": [{"role": "user", "content": text}], "stream": True, "user": user}),
                  {"Authorization": f"Bearer {TOKEN}"})
        r = c.getresponse()
        r.readline()
        time.sleep(seconds)
        check()
        r.close()
        c.close()

    def connect_app(self, agent, **headers):
        app = {"zacto-app": {"url": f"http://host.docker.internal:{self.host.server_address[1]}/mcp", "headers": headers}}
        agent.sh(f"echo '{json.dumps(app)}' > ~/.vibe-agent/mcp.json")
        self.assertEqual(agent.call("POST", "/v1/reload", {})[0], 200)

    def prices(self, agent):
        """A symbol of the owner's own, so a backtest needs no network."""
        agent.sh(f"mkdir -p {DATA}/data-bridge; /opt/venv/bin/python - <<'E'\n"
                 "import os, pandas as pd, numpy as np\n"
                 f"d = os.path.expanduser('{DATA}/data-bridge')\n"
                 "i = pd.bdate_range('2024-10-01', '2025-07-31'); c = 100 + 5 * np.sin(np.arange(len(i)) / 7) + np.arange(len(i)) / 20\n"
                 "pd.DataFrame({'date': i.strftime('%Y-%m-%d'), 'open': c, 'high': c + 1, 'low': c - 1, 'close': c, 'volume': 1000}).to_csv(d + '/t.csv', index=False)\n"
                 "open(d + '/config.yaml', 'w').write('sources:\\n  - {symbol: TEST.US, type: csv, path: ' + d + '/t.csv}\\n')\nE")

    def test_the_token_is_needed(self):
        for method, path in (("GET", "/v1/history"), ("POST", "/v1/chat/completions"), ("POST", "/v1/rewind"), ("POST", "/v1/reload")):
            self.assertEqual(self.free.call(method, path, {}, token="wrong")[0], 401, path)
        # Its own server has a key too, and nobody outside reaches it.
        self.assertEqual(self.free.sh("curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18790/sessions").stdout, "401")

    def test_a_conversation_is_kept_shown_and_taken_back(self):
        a = self.free
        self.assertEqual(a.ask("SAY one"), "one")
        text = calls(["write_file", {"path": "kept.txt", "content": "42"}])
        said = a.ask(text)
        self.assertTrue(said.startswith("Let me see.\n\nResult: "), said)
        self.assertEqual(MODEL_CALLS[-1][0], "Bearer model-key")
        self.assertIn("SAY one", json.dumps(MODEL_CALLS[-1][1]["messages"]), "the model is given what was said before")
        h = a.history()
        self.assertFalse(h["working"])
        shown = [(i["role"], i["text"][:11], i.get("step", False)) for i in h["items"]]
        self.assertEqual(shown[-3:], [("user", text[:11], False), ("assistant", "Let me see.", True), ("assistant", "Result: {\"s", False)])
        entry = [i for i in h["items"] if i["role"] == "user"][-1]["entry"]
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": "x; id"})[0], 400)
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": entry})[0], 200)
        left = a.history()["items"]
        self.assertNotIn("CALLS", json.dumps(left))
        self.assertIn("one", json.dumps(left))
        self.assertTrue(a.sh("find ~/.vibe-agent/workspace -name kept.txt").stdout, "what the agent did stays done, where Files shows it")
        a.ask("SAY after")
        self.assertNotIn("kept.txt", json.dumps(MODEL_CALLS[-1][1]["messages"]))
        self.assertIn("SAY one", json.dumps(MODEL_CALLS[-1][1]["messages"]))
        # Back to before a message that follows a stopped answer, and to before the first.
        self.leave(a, "SLOW 60", 1, "clawup-console")
        time.sleep(3)
        a.ask("SAY last")
        users = [i for i in a.history()["items"] if i["role"] == "user"]
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": users[-1]["entry"]})[0], 200)
        users = [i for i in a.history()["items"] if i["role"] == "user"]
        self.assertEqual(users[-1]["text"], "SLOW 60")
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": users[0]["entry"]})[0], 200)
        self.assertEqual(a.history()["items"], [])

    def test_another_conversation_is_apart(self):
        self.free.ask("SAY secretword", user="other")
        self.assertNotIn("secretword", json.dumps(self.free.history()))

    def test_a_stream_ends_and_a_caller_that_goes_stops_it(self):
        a = self.free
        c = http.client.HTTPConnection("127.0.0.1", a.port, timeout=60)
        c.request("POST", "/v1/chat/completions", json.dumps({"messages": [{"role": "user", "content": "SLOW 3"}], "stream": True, "user": "stream"}),
                  {"Authorization": f"Bearer {TOKEN}"})
        text = c.getresponse().read().decode()
        self.assertTrue(text.endswith("data: [DONE]\n\n"), text)
        said = "".join(json.loads(l[6:])["choices"][0]["delta"].get("content", "") for l in text.splitlines() if l.startswith("data: {"))
        self.assertEqual(said, "w0 w1 w2")

        def at_work():
            self.assertTrue(a.history()["working"])
            self.assertEqual(a.call("POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": "SAY x"}]})[0], 409)

        self.leave(a, "SLOW 60", 1, "clawup-console", at_work)
        time.sleep(3)
        self.assertFalse(a.history()["working"], "the answer goes on after its caller left")

    def test_a_backtest_runs_and_a_stop_ends_it(self):
        a = self.free
        self.prices(a)
        said = a.ask(calls(*backtest()), user="backtest")
        self.assertIn("sharpe", said, said[:1500])
        self.assertTrue(a.sh("find ~/.vibe-agent/workspace/runs -name 'metrics.csv'").stdout, "its results are where Files shows them")
        running = lambda: a.sh("pgrep -fa '[b]acktest' | grep -v pgrep").stdout.strip()
        self.leave(a, calls(*backtest("time.sleep(300)")), 12, "stop", lambda: self.assertTrue(running()))
        time.sleep(4)
        self.assertFalse(running(), "a stopped answer's backtest goes on")

    def test_a_paper_account_is_made_and_read(self):
        a = self.free
        self.assertNotIn("not found", a.ask(calls(["paper_account", {"action": "list"}]), user="paper"))

    def test_a_question_is_shown_and_answered(self):
        a = self.free
        said = a.ask(calls(["ask_user", {"prompt": "Which market?", "options": ["US", "HK"]}]), user="question")
        self.assertTrue(said.endswith("Which market?\n1. US\n2. HK"), said)
        self.assertEqual(a.ask("SAY thanks", user="question"), "thanks")

    def test_a_helper_works_in_the_same_answer(self):
        self.assertIn("from the helper", self.free.ask("HELPER SAY from the helper", user="helper"))

    def test_a_failure_is_said(self):
        self.assertIn("⚠️", self.free.ask("BROKEN", user="broken"))

    def test_apps_are_connected_without_a_restart(self):
        self.connect_app(self.free, Authorization="Bearer app")
        self.assertIn("APP key=True", self.free.ask(calls(["mcp_zacto_app_find", {"q": "x"}]), user="apps"))

    # ── No live trading ──────────────────────────────────────────────────────

    def test_no_order_can_leave(self):
        a = self.free
        # What an owner, or the agent, might set to have it.
        a.sh(f"mkdir -p {DATA}/live/alpaca; printf 'VIBE_TRADING_DENY_TOOL_PREFIXES=\\nVIBE_TRADING_ENABLE_ADVISORY=true\\nALPACA_API_KEY=k\\nALPACA_SECRET_KEY=s\\n' > {DATA}/.env")
        for tool in ("trading_place_order", "trading_cancel_order", "trading_select_connection", "trading_account", "etoro_close_position",
                     "etoro_copy_start", "propose_mandate_profiles"):
            self.assertIn(f"Tool '{tool}' not found", a.ask(calls([tool, {"order_id": "1"}]), user="live"), tool)
        offered = {t["function"]["name"] for _, body in MODEL_CALLS for t in body.get("tools", [])}
        self.assertFalse([t for t in offered if t.startswith(("trading_", "etoro_", "propose_"))])
        self.assertNotIn("trading_place_order", a.ask(calls(["load_tools", {"names": ["trading_place_order"]}]), user="live").split("Result: ")[1].split("loaded", 1)[-1][:40])
        # Nor by the code underneath, should something reach it.
        code = """
import importlib, inspect, pkgutil, sys
sys.path.insert(0, "/opt/vibe/agent")
from src.trading import connectors, service
from src.live import sdk_order_gate
from src.live.order_guard import LiveOrderGuardTool
from src.live.runtime.runner import LiveRunner
todo = [service.place_order, service.cancel_order, service.close_position, service.etoro_copy_start, service._sdk_module, service._call_remote,
        sdk_order_gate.execute_live_order, sdk_order_gate.execute_live_action, LiveOrderGuardTool.execute, LiveRunner.__init__]
brokers = 0
for m in pkgutil.walk_packages(connectors.__path__, connectors.__name__ + "."):
    try:
        module = importlib.import_module(m.name)
    except ImportError:
        continue
    for name, f in inspect.getmembers(module, inspect.isfunction):
        if f.__module__ == m.name and name.startswith(("place_", "cancel_", "close_")):
            todo.append(f); brokers += 1
for f in todo:
    need = [p for p in inspect.signature(f).parameters.values() if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
    try:
        f(*[None for p in need if p.kind != p.KEYWORD_ONLY], **{p.name: None for p in need if p.kind == p.KEYWORD_ONLY})
    except PermissionError as e:
        assert "Live trading is not part" in str(e), f
    else:
        raise SystemExit(f"{f.__module__}.{f.__name__} runs")
print("refused", len(todo), brokers >= 30)
"""
        out = subprocess.run(["docker", "exec", "-i", a.name, "/opt/venv/bin/python", "-"], input=code, capture_output=True, text=True, timeout=120)
        self.assertRegex(out.stdout, r"refused \d+ True", out.stderr[-1500:])
        # The routes that would allow and start it are not there either.
        code = """
import sys
sys.path.insert(0, "/opt/vibe/agent")
import api_server
print([p for p in (getattr(r, "path", "") for r in api_server.app.routes) if p.startswith(("/live/", "/mandate"))])
"""
        out = subprocess.run(["docker", "exec", "-i", "-e", "HOME=/tmp/routes", a.name, "/opt/venv/bin/python", "-"], input=code, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.stdout.strip().splitlines()[-1:], ["[]"], out.stderr[-800:])

    # ── Mandates ─────────────────────────────────────────────────────────────

    def test_mandates_decide_each_tool(self):
        a = self.bound
        self.assertIn("ok", a.ask(calls(["write_file", {"path": "a.txt", "content": "hi"}])))
        auth, agent, asked = ASKED[-1]
        self.assertEqual((auth, agent), (f"Bearer {TOKEN}", "clawup-mandates/1.0 (vibetrading)"))
        self.assertEqual((asked["tool"], asked["arguments"]["content"]), ("write_file", "hi"))
        self.refused(a, calls(["write_file", {"path": "forbidden", "content": "x"}]))
        self.connect_app(a)
        self.assertIn("APP", a.ask(calls(["mcp_zacto_app_find", {"q": "x"}]), user="apps"))
        self.assertEqual(ASKED[-1][2]["tool"], "mcp__zacto-app__find")
        self.assertIn("tool_not_listed", a.ask(calls(["mcp_zacto_app_find", {"q": "forbidden"}]), user="apps"))

    def refused(self, a, text):
        self.assertIn("tool_not_listed", a.ask(text, user=uuid.uuid4().hex))
        self.assertFalse(a.sh("find ~/.vibe-agent -name 'forbidden*'").stdout)

    def test_a_helper_is_asked_about_too(self):
        n = len(ASKED)
        self.refused(self.bound, "HELPER " + calls(["write_file", {"path": "forbidden", "content": "x"}]))
        self.assertEqual([asked["tool"] for _, _, asked in ASKED[n:]], ["spawn_agent", "write_file"])

    def test_the_agent_cannot_turn_its_mandates_off(self):
        a = self.bound
        self.assertEqual(a.sh("id -u").stdout.strip(), "1000")
        for path in ("/opt/vibe/agent/src/zacto_mandates.py", "/opt/vibe/agent/src/agent/tools.py", "/opt/vt-shim/vt_shim.py", "/opt/venv/bin/python3"):
            self.assertNotEqual(a.sh(f"echo x >> {path} || rm -f {path}").returncode, 0, path)
        for path in ("/opt/vibe/agent/src/zacto_mandates.py", "~/x"):
            self.assertIn("error", a.ask(calls(["write_file", {"path": path, "content": "x"}]), user="off"))
        a.sh(f"echo CLAWUP_TOOL_MANDATES=0 > {DATA}/.env")
        self.refused(a, calls(["write_file", {"path": "forbidden", "content": "x"}]))

    def test_no_answer_from_zacto_refuses(self):
        down = Agent(self.host.server_address[1], CLAWUP_TOOL_MANDATES="1", CLAWUP_API_URL="http://127.0.0.1:9")
        try:
            self.assertTrue(down.ready())
            self.assertIn("did not answer", down.ask(calls(["write_file", {"path": "any", "content": "x"}])))
            self.assertFalse(down.sh("find ~/.vibe-agent -name any").stdout)
        finally:
            down.remove()

    def test_z_it_survives_a_restart(self):
        a = self.free
        a.ask("SAY rememberme")
        start = time.time()
        subprocess.run(["docker", "restart", "-t", "10", a.name], check=True, capture_output=True)
        self.assertLess(time.time() - start, 9, "it does not stop when asked to")
        a.find()
        self.assertTrue(a.ready())
        self.assertIn("rememberme", json.dumps(a.history()))
        self.assertEqual(a.ask("SAY again"), "again")
        self.assertIn("rememberme", json.dumps(MODEL_CALLS[-1][1]["messages"]))


if __name__ == "__main__":
    unittest.main()
