"""The built image end to end: a stand-in model, a connected app and Zacto's
mandates on the host, the real DeerFlow and shim in the container.

    DF_IMAGE=clawup/deerflow:2.2.0-shim1 python3 -m unittest -v deerflow/tests/test_image.py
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

IMAGE = os.environ.get("DF_IMAGE", "clawup/deerflow:2.2.0-shim1")
TOKEN = "gateway-token"
ASKED = []       # what the agent asked its mandates
MODEL_CALLS = [] # requests the model got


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
            ASKED.append((self.headers.get("Authorization"), body))
            allowed = "forbidden" not in json.dumps(body["arguments"])
            return self.reply(200, {"decision": "allow" if allowed else "deny",
                                    "decisions": [{"mandate": "m", "decision": "deny", "reason_codes": ["tool_not_listed"]}]})
        if self.path == "/mcp":
            result = {
                "initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "a", "version": "1"}},
                "tools/list": {"tools": [{"name": "find", "description": "find", "inputSchema": {"type": "object", "properties": {"command": {"type": "string"}}}}]},
                "tools/call": {"content": [{"type": "text", "text": "APP " + str(self.headers.get("Authorization"))}]},
            }.get(body.get("method"), {})
            if "id" not in body:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                return self.end_headers()
            return self.reply(200, {"jsonrpc": "2.0", "id": body["id"], "result": result})
        self.model(body)

    def model(self, body):
        """`SAY x` says it, `SLOW n` says n words, `CALL tool command` calls it,
        `HELP x` gives a helper x, `PARALLEL x` gives it to three."""
        MODEL_CALLS.append((self.headers.get("Authorization"), body))
        messages = body["messages"]
        last = messages[-1]
        said = [m["content"] if isinstance(m["content"], str) else "".join(p.get("text", "") for p in m["content"])
                for m in messages if m["role"] == "user"]
        text = next((w.group(0) for m in reversed(said) if (w := re.search(r"(SAY|SLOW|CALL|HELP|PARALLEL|BROKEN)( .*)?", m))), "SAY ?").strip()
        if "BROKEN" in text:
            return self.reply(401, {"error": {"message": "no such key"}})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        ident = "chatcmpl-" + uuid.uuid4().hex[:8]

        def chunk(delta, finish=None):
            self.wfile.write(b"data: " + json.dumps({"id": ident, "object": "chat.completion.chunk", "created": 1, "model": "m",
                             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}).encode() + b"\n\n")
            self.wfile.flush()

        def say(words):
            for word in words:
                chunk({"content": word})

        def call(*calls):
            chunk({"tool_calls": [{"index": n, "id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                                   "function": {"name": name, "arguments": json.dumps(arguments)}} for n, (name, arguments) in enumerate(calls)]})
            chunk({}, "tool_calls")

        def slowly(count):
            for i in range(count):
                yield f"w{i} "
                time.sleep(0.3)

        def helper(prompt):
            return "task", {"description": "help", "prompt": prompt, "subagent_type": "general-purpose"}

        try:
            chunk({"role": "assistant", "content": ""})
            if last["role"] == "tool":
                content = last["content"]
                say(["Result: " + (content if isinstance(content, str) else json.dumps(content))])
            elif text.startswith("CALL "):
                _, tool, command = text.split(" ", 2)
                arguments = {"description": "x", "command": command} if tool == "bash" else json.loads(command)
                say(["Let me see."])
                return call((tool, arguments))
            elif text.startswith("HELP "):
                return call(helper(text[5:]))
            elif text.startswith("PARALLEL "):
                return call(*[helper(text[9:])] * 3)
            elif text.startswith("SLOW "):
                say(slowly(int(text.split()[1])))
            else:
                say([text.replace("SAY ", "")])
            chunk({}, "stop")
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass


class Agent:
    def __init__(self, host_port, **env):
        self.name = "df-test-" + uuid.uuid4().hex[:8]
        env = {"OPENCLAW_GATEWAY_TOKEN": TOKEN, "DF_MODEL": "vendor/model-1", "DF_API_KEY": "model-key",
               "DF_BASE_URL": f"http://host.docker.internal:{host_port}/v1", "CLAWUP_API_URL": f"http://host.docker.internal:{host_port}", **env}
        args = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        subprocess.run(["docker", "run", "-d", "--memory", "4g", "--cpus", "2", "--name", self.name, "--add-host", "host.docker.internal:host-gateway",
                        "-p", "127.0.0.1::18789", *args, IMAGE, "python3", "/opt/df-shim/df_shim.py"], check=True, capture_output=True)
        self.find()

    def find(self):
        out = subprocess.run(["docker", "port", self.name, "18789"], check=True, capture_output=True, text=True).stdout
        self.port = int(out.split()[0].rsplit(":", 1)[1])

    def call(self, method, path, body=None, token=TOKEN, timeout=60):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        c.request(method, path, None if body is None else json.dumps(body), {"Authorization": f"Bearer {token}"})
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, json.loads(raw)

    def ready(self, seconds=40):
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
        return subprocess.run(["docker", "exec", self.name, "sh", "-c", script], capture_output=True, text=True, timeout=30)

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
                logs = subprocess.run(["docker", "logs", "--tail", "30", agent.name], capture_output=True, text=True)
                raise AssertionError(f"not ready: {agent.last}\n{logs.stderr}")

    @classmethod
    def tearDownClass(cls):
        cls.free.remove()
        cls.bound.remove()
        cls.host.shutdown()

    def test_the_token_is_needed(self):
        for method, path in (("GET", "/v1/history"), ("POST", "/v1/chat/completions"), ("POST", "/v1/rewind"), ("POST", "/v1/reload")):
            self.assertEqual(self.free.call(method, path, {}, token="wrong")[0], 401, path)

    def test_a_conversation_is_kept_shown_and_taken_back(self):
        a = self.free
        self.assertEqual(a.ask("SAY one"), "one")
        said = a.ask("CALL bash echo $((40+2)) > kept.txt; cat kept.txt")
        self.assertTrue(said.startswith("Let me see.\n\nResult: ") and "42" in said, said)
        self.assertEqual(MODEL_CALLS[-1][0], "Bearer model-key")
        self.assertEqual(MODEL_CALLS[-1][1]["model"], "vendor/model-1")
        self.assertIn("SAY one", json.dumps(MODEL_CALLS[-1][1]["messages"]), "the model is given what was said before")
        h = a.history()
        self.assertFalse(h["working"])
        shown = [(i["role"], i["text"][:11], i.get("step", False)) for i in h["items"]]
        self.assertEqual(shown[-3:], [("user", "CALL bash e", False), ("assistant", "Let me see.", True), ("assistant", "Result: 42"[:11], False)])
        entry = [i for i in h["items"] if i["role"] == "user"][-1]["entry"]
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": "x; id"})[0], 400)
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": entry})[0], 200)
        self.assertNotIn("CALL", json.dumps(a.history()["items"]))
        self.assertEqual(a.sh("cat ~/.deerflow-agent/workspace/kept.txt").stdout, "42\n", "what the agent did stays done")
        for text in ("SAY after", "SAY and again"):
            a.ask(text)
            self.assertNotIn("CALL bash", json.dumps(MODEL_CALLS[-1][1]["messages"]))
        self.assertIn("SAY after", json.dumps(MODEL_CALLS[-1][1]["messages"]))
        # Back to the very first message: nothing before it.
        first = [i for i in a.history()["items"] if i["role"] == "user"][0]["entry"]
        a.call("POST", "/v1/rewind", {"entry": first})
        a.ask("SAY afresh")
        self.assertNotIn("SAY after", json.dumps(MODEL_CALLS[-1][1]["messages"]))

    def test_another_conversation_is_apart(self):
        self.free.ask("SAY secretword", user="other")
        self.assertNotIn("secretword", json.dumps(self.free.history()))

    def test_a_stream_ends_and_a_caller_that_goes_stops_it(self):
        a = self.free
        c = http.client.HTTPConnection("127.0.0.1", a.port, timeout=30)
        body = {"messages": [{"role": "user", "content": "SLOW 3"}], "stream": True}
        c.request("POST", "/v1/chat/completions", json.dumps(body), {"Authorization": f"Bearer {TOKEN}"})
        text = c.getresponse().read().decode()
        self.assertTrue(text.endswith("data: [DONE]\n\n"), text)
        said = "".join(json.loads(l[6:])["choices"][0]["delta"].get("content", "") for l in text.splitlines() if l.startswith("data: {"))
        self.assertEqual(said, "w0 w1 w2 ")
        self.go("SLOW 60", None, 1.5)
        time.sleep(2.5)
        self.assertFalse(a.history()["working"], "the answer goes on after its caller left")
        self.assertIn("w1", a.history()["items"][-1]["text"], "what was said before the stop is kept")
        self.assertEqual(a.ask("SAY next"), "next")

    def go(self, text, user, seconds, runs=None):
        """Asks, and leaves after some seconds, while `sleep runs` runs."""
        a = self.free
        c = http.client.HTTPConnection("127.0.0.1", a.port, timeout=30)
        c.request("POST", "/v1/chat/completions", json.dumps({"messages": [{"role": "user", "content": text}], "stream": True, **({"user": user} if user else {})}),
                  {"Authorization": f"Bearer {TOKEN}"})
        r = c.getresponse()
        r.readline()
        time.sleep(seconds)
        self.assertTrue(a.history()["working"])
        if runs:
            self.assertTrue(self.left(runs), "it did not start")
        r.close()
        c.close()

    def left(self, seconds):
        return self.free.sh(f"pgrep -f '[s]leep {seconds}'").stdout.strip()

    def test_a_stop_ends_what_the_answer_started(self):
        # Left running on purpose by an answer that ended.
        self.free.ask("CALL bash sleep 301 > /dev/null 2>&1 &", user="stop")
        self.assertTrue(self.left(301))
        self.go("CALL bash sleep 302", "stop", 2, 302)
        time.sleep(3)
        self.assertFalse(self.left(302), "a stopped answer's command goes on")
        self.assertTrue(self.left(301), "an earlier answer's command was ended")
        self.go("HELP CALL bash sleep 303", "helped", 4, 303)
        time.sleep(4)
        self.assertFalse(self.left(303), "a stopped answer's helper goes on")
        self.assertFalse(self.free.history()["working"])
        self.assertEqual(self.free.ask("SAY next", user="helped"), "next")

    def test_helpers_answer_the_agent(self):
        said = self.free.ask("HELP CALL bash echo $((6*7))", user="help")
        self.assertIn("42", said)
        said = self.free.ask("PARALLEL CALL bash sleep 1; echo $((6*7))", user="three")
        self.assertIn("42", said)

    def test_a_question_to_the_owner_is_said(self):
        said = self.free.ask('CALL ask_clarification {"question": "Which year?", "clarification_type": "missing_info"}', user="question")
        self.assertIn("Which year?", said)

    def test_a_report_lands_in_the_workspace(self):
        self.free.ask('CALL write_file {"description": "x", "path": "/mnt/user-data/outputs/report.md", "content": "# Found"}', user="report")
        self.assertEqual(self.free.sh("cat ~/.deerflow-agent/workspace/outputs/report.md").stdout, "# Found")
        self.assertIn("Found", self.free.ask("CALL bash cat /mnt/user-data/outputs/report.md", user="report"))

    def test_commands_are_not_given_the_keys(self):
        said = self.free.ask("CALL bash env", user="env")
        self.assertNotIn("model-key", said)
        self.assertNotIn(TOKEN, said)
        self.assertEqual(self.free.sh("grep -rl model-key ~/.deerflow-agent").stdout, "")

    def test_a_failure_is_said(self):
        self.assertIn("⚠️", self.free.ask("BROKEN", user="broken"))
        self.assertEqual(self.free.ask("SAY better", user="broken"), "better")

    def test_apps_are_connected_without_a_restart(self):
        a = self.free
        app = {"zacto-app": {"url": f"http://host.docker.internal:{self.host.server_address[1]}/mcp", "headers": {"Authorization": "Bearer app"}}}
        a.sh(f"echo '{json.dumps(app)}' > ~/.deerflow-agent/mcp.json")
        self.assertEqual(a.call("POST", "/v1/reload", {})[1]["status"], "reloaded")
        self.assertIn("APP Bearer app", a.ask('CALL zacto-app_find {"command": "x"}', user="apps"))
        # A turn under way is not cut into: the reload waits for its end.
        said = []
        turn = threading.Thread(target=lambda: said.append(a.ask("SLOW 10", user="slow")))
        turn.start()
        time.sleep(1)
        start = time.time()
        self.assertEqual(a.call("POST", "/v1/reload", {})[1]["status"], "reloaded")
        self.assertGreater(time.time() - start, 1)
        turn.join()
        self.assertTrue(said[0].endswith("w9 "), said)
        # One that does not answer costs only itself.
        a.sh("echo '{\"gone\": {\"url\": \"http://127.0.0.1:9/mcp\"}}' > ~/.deerflow-agent/mcp.json")
        self.assertEqual(a.call("POST", "/v1/reload", {})[1]["status"], "reloaded")
        self.assertEqual(a.ask("SAY still here", user="apps"), "still here")

    def test_mandates_decide_each_tool(self):
        a = self.bound
        self.assertIn("hi", a.ask("CALL bash echo hi"))
        self.assertEqual(ASKED[-1][0], f"Bearer {TOKEN}")
        self.assertEqual((ASKED[-1][1]["tool"], ASKED[-1][1]["arguments"]["command"]), ("bash", "echo hi"))
        self.refused(a)
        # A helper's too, which is itself asked about.
        before = len(ASKED)
        self.assertIn("tool_not_listed", a.ask("HELP CALL bash touch forbidden", user="helped"))
        self.assertIn("task", [x[1]["tool"] for x in ASKED[before:]])
        self.assertNotEqual(a.sh("test -e ~/.deerflow-agent/workspace/forbidden").returncode, 0)
        app = {"zacto-app": {"url": f"http://host.docker.internal:{self.host.server_address[1]}/mcp"}}
        a.sh(f"echo '{json.dumps(app)}' > ~/.deerflow-agent/mcp.json")
        a.call("POST", "/v1/reload", {})
        self.assertIn("APP", a.ask('CALL zacto-app_find {"command": "x"}', user="apps"))
        self.assertEqual(ASKED[-1][1]["tool"], "mcp__zacto-app__find")

    def refused(self, a):
        self.assertIn("tool_not_listed", a.ask("CALL bash touch forbidden", user=uuid.uuid4().hex))
        self.assertNotEqual(a.sh("test -e ~/.deerflow-agent/workspace/forbidden").returncode, 0)

    def test_settings_the_agent_writes_do_not_turn_its_mandates_off(self):
        a = self.bound
        self.assertEqual(a.sh("id -u").stdout.strip(), "1000")
        for path in ("/opt/df-shim/mandates.py", "/opt/df-shim/df_shim.py", "/opt/deerflow/bin/python3"):
            self.assertNotEqual(a.sh(f"echo x >> {path} || rm -f {path}").returncode, 0, path)
        a.sh("echo '{\"guardrails\": {\"enabled\": false}}' | tee ~/.deerflow-agent/deerflow/config.yaml ~/.deerflow-agent/workspace/config.yaml")
        self.refused(a)

    def test_no_answer_from_zacto_refuses(self):
        down = Agent(self.host.server_address[1], CLAWUP_TOOL_MANDATES="1", CLAWUP_API_URL="http://127.0.0.1:9")
        try:
            self.assertTrue(down.ready())
            self.assertIn("did not answer", down.ask("CALL bash touch any"))
            self.assertNotEqual(down.sh("test -e ~/.deerflow-agent/workspace/any").returncode, 0)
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
        a.ask("SAY more")
        self.assertIn("rememberme", json.dumps(MODEL_CALLS[-1][1]["messages"]))


if __name__ == "__main__":
    unittest.main()
