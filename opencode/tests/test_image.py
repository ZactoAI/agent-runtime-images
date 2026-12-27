"""The built image end to end: a stand-in model, a connected app and Zacto's
mandates on the host, the real OpenCode and shim in the container.

    OC_IMAGE=clawup/opencode:2.6.7-shim1 python3 -m unittest -v opencode/tests/test_image.py
"""
import http.client
import json
import os
import subprocess
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

IMAGE = os.environ.get("OC_IMAGE", "clawup/opencode:2.6.7-shim1")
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
        """`SAY x` says it, `SLOW n` says n words, `CALL tool command` calls it."""
        MODEL_CALLS.append((self.headers.get("Authorization"), body))
        messages = body["messages"]
        text = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        if not isinstance(text, str):
            text = " ".join(p.get("text", "") for p in text)
        if "BROKEN" in text:
            return self.reply(401, {"error": {"message": "no such key"}})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def say(delta, finish=None):
            self.wfile.write(b"data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "model": "m",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}).encode() + b"\n\n")
            self.wfile.flush()

        try:
            if text.startswith("CALL ") and messages[-1]["role"] != "tool":
                _, tool, command = text.split(" ", 2)
                say({"role": "assistant", "content": "Let me see."})
                say({"tool_calls": [{"index": 0, "id": "c" + uuid.uuid4().hex[:8], "type": "function",
                     "function": {"name": tool, "arguments": json.dumps({"command": command, "description": "x"})}}]})
                say({}, "tool_calls")
            else:
                if text.startswith("SLOW "):
                    for i in range(int(text.split()[1])):
                        say({"content": f"w{i} "})
                        time.sleep(0.3)
                elif messages[-1]["role"] == "tool":
                    say({"content": "Result: " + str(messages[-1]["content"])})
                else:
                    say({"content": text.replace("SAY ", "")})
                say({}, "stop")
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass


class Agent:
    def __init__(self, host_port, **env):
        self.name = "oc-test-" + uuid.uuid4().hex[:8]
        env = {"OPENCLAW_GATEWAY_TOKEN": TOKEN, "OC_PROVIDER": "zacto", "OC_MODEL": "vendor/model-1", "OC_API_KEY": "model-key",
               "OC_BASE_URL": f"http://host.docker.internal:{host_port}/v1", "CLAWUP_API_URL": f"http://host.docker.internal:{host_port}", **env}
        args = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        subprocess.run(["docker", "run", "-d", "--name", self.name, "--add-host", "host.docker.internal:host-gateway",
                        "-p", "127.0.0.1::18789", *args, IMAGE, "python3", "/opt/oc-shim/oc_shim.py"], check=True, capture_output=True)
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
        return subprocess.run(["docker", "exec", self.name, "sh", "-c", script], capture_output=True, text=True)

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
        self.assertEqual(a.ask("CALL shell echo $((40+2)) > kept.txt; cat kept.txt"), "Let me see.\n\nResult: 42\n")
        self.assertEqual(MODEL_CALLS[-1][0], "Bearer model-key")
        self.assertNotIn("websearch", [x["function"]["name"] for x in MODEL_CALLS[-1][1]["tools"]])
        self.assertIn("one", json.dumps(MODEL_CALLS[-1][1]["messages"]), "the model is given what was said before")
        h = a.history()
        self.assertFalse(h["working"])
        shown = [(i["role"], i["text"], i.get("step", False)) for i in h["items"]]
        self.assertEqual(shown[-3:], [("user", "CALL shell echo $((40+2)) > kept.txt; cat kept.txt", False),
                                      ("assistant", "Let me see.", True), ("assistant", "Result: 42", False)])
        entry = [i for i in h["items"] if i["role"] == "user"][-1]["entry"]
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": "x; id"})[0], 400)
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": entry})[0], 200)
        self.assertNotIn("CALL", json.dumps(a.history()["items"]))
        self.assertEqual(a.sh("cat ~/.opencode-agent/workspace/kept.txt").stdout, "42\n", "what the agent did stays done")
        a.ask("SAY after")
        self.assertNotIn("CALL", json.dumps(MODEL_CALLS[-1][1]["messages"]))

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
        body["messages"][0]["content"] = "SLOW 60"
        c = http.client.HTTPConnection("127.0.0.1", a.port, timeout=30)
        c.request("POST", "/v1/chat/completions", json.dumps(body), {"Authorization": f"Bearer {TOKEN}"})
        r = c.getresponse()
        r.readline()
        time.sleep(1)
        self.assertTrue(a.history()["working"])
        r.close()
        c.close()
        time.sleep(2.5)
        self.assertFalse(a.history()["working"], "the answer goes on after its caller left")

    def test_a_failure_is_said(self):
        self.assertIn("⚠️", self.free.ask("BROKEN", user="broken"))

    def test_apps_are_connected_without_a_restart(self):
        a = self.free
        app = {"zacto-app": {"url": f"http://host.docker.internal:{self.host.server_address[1]}/mcp", "headers": {"Authorization": "Bearer app"}}}
        a.sh(f"echo '{json.dumps(app)}' > ~/.opencode-agent/mcp.json")
        self.assertEqual(a.call("POST", "/v1/reload", {})[0], 200)
        self.assertIn("APP Bearer app", a.ask("CALL zacto-app_find x", user="apps"))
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

    def test_mandates_decide_each_tool(self):
        a = self.bound
        self.assertIn("Result: hi", a.ask("CALL shell echo hi"))
        self.assertEqual(ASKED[-1][0], f"Bearer {TOKEN}")
        self.assertEqual((ASKED[-1][1]["tool"], ASKED[-1][1]["arguments"]["command"]), ("shell", "echo hi"))
        self.assertIn("tool_not_listed", a.ask("CALL shell touch forbidden"))
        self.assertNotEqual(a.sh("test -e ~/.opencode-agent/workspace/forbidden").returncode, 0)
        app = {"zacto-app": {"url": f"http://host.docker.internal:{self.host.server_address[1]}/mcp"}}
        a.sh(f"echo '{json.dumps(app)}' > ~/.opencode-agent/mcp.json")
        a.call("POST", "/v1/reload", {})
        a.ask("CALL zacto-app_find x")
        self.assertEqual(ASKED[-1][1]["tool"], "mcp__zacto-app__find")
        # A plugin that breaks later still asks; without it, the agent does not
        # work until it is back.
        plugin = "~/.config/opencode/plugins/zacto-mandates.js"
        a.sh(f"echo 'throw new Error(1)' > {plugin}")
        time.sleep(2)
        self.assertIn("tool_not_listed", a.ask("CALL shell touch forbidden"))
        a.sh(f"rm {plugin}")
        time.sleep(2)
        self.assertEqual(a.call("GET", "/ready")[0], 503)
        a.sh("pkill -x opencode")
        time.sleep(2)
        self.assertTrue(a.ready(20))
        self.assertIn("tool_not_listed", a.ask("CALL shell touch forbidden"))

    def test_z_it_survives_a_restart(self):
        a = self.free
        a.ask("SAY rememberme")
        start = time.time()
        subprocess.run(["docker", "restart", "-t", "10", a.name], check=True, capture_output=True)
        self.assertLess(time.time() - start, 9, "it does not stop when asked to")
        a.find()
        self.assertTrue(a.ready())
        self.assertIn("rememberme", json.dumps(a.history()))


if __name__ == "__main__":
    unittest.main()
