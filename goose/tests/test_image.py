"""The built image end to end: a stand-in model, a connected app and Zacto's
mandates on the host, the real Goose and shim in the container.

    GS_IMAGE=clawup/goose:1.64.0-shim1 python3 -m unittest -v goose/tests/test_image.py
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

IMAGE = os.environ.get("GS_IMAGE", "clawup/goose:1.64.0-shim1")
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
            allowed = body["tool"] == "delegate" or "forbidden" not in json.dumps(body["arguments"])
            return self.reply(200, {"decision": "allow" if allowed else "deny",
                                    "decisions": [{"mandate": "m", "decision": "deny", "reason_codes": ["tool_not_listed"]}]})
        if self.path == "/mcp":
            result = {
                "initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "a", "version": "1"}},
                "tools/list": {"tools": [{"name": "find", "description": "find", "inputSchema": {"type": "object", "properties": {"command": {"type": "string"}}}}]},
                "tools/call": {"content": [{"type": "text", "text": "APP " + str(self.headers.get("Authorization"))}]},
            }.get(body.get("method"))
            if "id" not in body:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                return self.end_headers()
            return self.reply(200, {"jsonrpc": "2.0", "id": body["id"], **({"result": result} if result else {"error": {"code": -32601, "message": "no such method"}})})
        self.model(body)

    def model(self, body):
        """`SAY x` says it, `SLOW n` says n words, `CALL tool command` calls it,
        `HELP x` has a helper answer x."""
        MODEL_CALLS.append((self.headers.get("Authorization"), body))
        items = body["messages"]
        flat = lambda c: c if isinstance(c, str) else "".join(p.get("text", "") for p in c or [])
        asked = next(i for i in range(len(items) - 1, -1, -1) if items[i]["role"] == "user"
                     and re.search(r"(SAY|SLOW|CALL|HELP|BROKEN)", flat(items[i]["content"])))
        text = re.search(r"(SAY|SLOW|CALL|HELP|BROKEN).*", flat(items[asked]["content"])).group()
        results = [flat(m["content"]) for m in items[asked:] if m["role"] == "tool"]
        if "BROKEN" in text:
            return self.reply(401, {"error": {"message": "no such key"}})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        n = uuid.uuid4().hex[:8]

        def event(delta, finish=None):
            self.wfile.write(b"data: " + json.dumps({"id": n, "object": "chat.completion.chunk", "created": int(time.time()), "model": "m",
                             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}).encode() + b"\n\n")
            self.wfile.flush()

        def say(words, finish="stop"):
            for word in words:
                event({"role": "assistant", "content": word})
            if finish:
                event({}, finish)

        def call(name, arguments):
            say(["\n\n", "Let me see."], None)
            event({"tool_calls": [{"index": 0, "id": "call_" + n, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]})
            event({}, "tool_calls")

        def slowly(count):
            for i in range(count):
                yield f"w{i} "
                time.sleep(0.3)

        try:
            final = [t["function"] for t in body["tools"] if t["function"]["name"].endswith("final_output")]
            if results and final and "STUBBORN" not in text:  # a helper ends this way
                key = next(iter(final[0]["parameters"]["properties"]))
                call(final[0]["name"], {key: "Result: " + results[-1]})
            elif results:
                say(["Result: " + results[-1]])
            elif text.startswith("CALL "):
                _, tool, command = text.split(" ", 2)
                call(tool, {"command": command})
            elif text.startswith("HELP "):
                call("delegate", {"instructions": text[5:]})
            elif text.startswith("SLOW "):
                say(slowly(int(text.split()[1])))
            else:
                say([text.replace("SAY ", "")])
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass


class Agent:
    def __init__(self, host_port, **env):
        self.name = "gs-test-" + uuid.uuid4().hex[:8]
        env = {"OPENCLAW_GATEWAY_TOKEN": TOKEN, "GS_MODEL": "vendor/model-1", "GS_API_KEY": "model-key",
               "GS_BASE_URL": f"http://host.docker.internal:{host_port}/v1", "CLAWUP_API_URL": f"http://host.docker.internal:{host_port}", **env}
        args = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        subprocess.run(["docker", "run", "-d", "--memory", "4g", "--cpus", "2", "--name", self.name, "--add-host", "host.docker.internal:host-gateway",
                        "-p", "127.0.0.1::18789", *args, IMAGE, "python3", "/opt/gs-shim/gs_shim.py"], check=True, capture_output=True)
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
        said = a.ask("CALL shell echo $((40+2)) > kept.txt; cat kept.txt")
        self.assertTrue(said.startswith("Let me see.\n\nResult: ") and "42" in said, said)
        key, body = MODEL_CALLS[-1]
        self.assertEqual((key, body["model"]), ("Bearer model-key", "vendor/model-1"))
        self.assertIn('"one"', json.dumps(body["messages"]), "the model is given what was said before")
        h = a.history()
        self.assertFalse(h["working"])
        self.assertEqual([(i["role"], i["text"][:9], i.get("step", False)) for i in h["items"]][-3:],
                         [("user", "CALL shel", False), ("assistant", "Let me se", True), ("assistant", "Result: 4", False)])
        entry = [i for i in h["items"] if i["role"] == "user"][-1]["entry"]
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": "x; id"})[0], 400)
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": "nosuch"})[0], 404)
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": entry})[0], 200)
        left = a.history()["items"]
        self.assertNotIn("CALL", json.dumps(left))
        self.assertEqual(left[-1]["text"], "one", "only what came after is taken back")
        self.assertEqual(a.sh("cat ~/.goose-agent/workspace/kept.txt").stdout, "42\n", "what the agent did stays done")
        a.ask("SAY after")
        self.assertNotIn("CALL", json.dumps(MODEL_CALLS[-1][1]["messages"]))

    def test_the_agent_is_not_given_the_key_or_the_token(self):
        said = self.free.ask("CALL shell env", user="env")
        self.assertIn("GOOSE_MODE", said)
        self.assertNotIn("model-key", said)
        self.assertNotIn(TOKEN, said)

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

    def test_a_stop_ends_what_the_answer_started(self):
        a = self.free
        left = lambda s: a.sh(f"pgrep -f '[s]leep {s}'").stdout.strip()

        def ask_and_go(text, user, seconds, runs):
            c = http.client.HTTPConnection("127.0.0.1", a.port, timeout=30)
            c.request("POST", "/v1/chat/completions", json.dumps({"messages": [{"role": "user", "content": text}], "stream": True, "user": user}),
                      {"Authorization": f"Bearer {TOKEN}"})
            r = c.getresponse()
            time.sleep(seconds)
            self.assertTrue(left(runs))
            r.close()
            c.close()

        # Left running on purpose by an answer that ended.
        a.ask("CALL shell nohup setsid sleep 301 >/dev/null 2>&1 &", user="stop")
        self.assertTrue(left(301))
        ask_and_go("CALL shell sleep 302", "stop", 4, 302)
        time.sleep(3)
        self.assertFalse(left(302), "a stopped answer's command goes on")
        self.assertTrue(left(301), "an earlier answer's command was ended")
        ask_and_go("HELP CALL shell sleep 303", "spawn", 6, 303)
        time.sleep(3)
        self.assertFalse(left(303), "a stopped answer's helper goes on")
        self.assertEqual(a.ask("SAY again", user="spawn"), "again")

    def test_a_helper_that_never_ends_is_ended(self):
        before = len(MODEL_CALLS)
        self.free.ask("HELP CALL shell echo STUBBORN", user="stubborn")
        self.assertLess(len(MODEL_CALLS) - before, 60)

    def test_a_failure_is_said(self):
        self.assertIn("⚠️", self.free.ask("BROKEN", user="broken"))

    def test_apps_are_connected_without_a_restart(self):
        a = self.free
        app = {"zacto-app": {"url": f"http://host.docker.internal:{self.host.server_address[1]}/mcp", "headers": {"Authorization": "Bearer app"}}}
        a.sh(f"echo '{json.dumps(app)}' > ~/.goose-agent/mcp.json")
        self.assertEqual(a.call("POST", "/v1/reload", {})[0], 200)
        self.assertIn("APP Bearer app", a.ask("CALL zacto-app__find x", user="apps"))
        a.sh("echo '{}' > ~/.goose-agent/mcp.json")
        a.call("POST", "/v1/reload", {})
        a.ask("SAY gone", user="apps")
        self.assertNotIn("zacto-app", json.dumps(MODEL_CALLS[-1][1]["tools"]))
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
        self.assertNotIn("probe-", json.dumps(MODEL_CALLS) + json.dumps(ASKED), "the start-up check stays inside")
        self.assertIn("hi", a.ask("CALL shell echo hi"))
        self.assertEqual(ASKED[-1][0], f"Bearer {TOKEN}")
        self.assertEqual((ASKED[-1][1]["tool"], ASKED[-1][1]["arguments"]["command"]), ("shell", "echo hi"))
        self.refused(a)
        app = {"zacto-app": {"url": f"http://host.docker.internal:{self.host.server_address[1]}/mcp"}}
        a.sh(f"echo '{json.dumps(app)}' > ~/.goose-agent/mcp.json")
        a.call("POST", "/v1/reload", {})
        self.assertIn("APP", a.ask("CALL zacto-app__find x", user="apps"))
        self.assertEqual(ASKED[-1][1]["tool"], "zacto-app__find")

        # A helper's call is asked about as well.
        a.ask("HELP CALL shell touch forbidden", user="helper")
        self.assertIn("tool_not_listed", json.dumps(MODEL_CALLS[-1][1]["messages"]), "the agent is told what its helper was refused")
        self.assertEqual([x[1]["tool"] for x in ASKED[-2:]], ["delegate", "shell"])
        self.assertNotEqual(a.sh("test -e ~/.goose-agent/workspace/forbidden").returncode, 0)

    def refused(self, a, tool="shell"):
        self.assertIn("tool_not_listed", a.ask(f"CALL {tool} touch forbidden", user=uuid.uuid4().hex))
        self.assertNotEqual(a.sh("test -e ~/.goose-agent/workspace/forbidden").returncode, 0)

    def test_the_agent_cannot_turn_its_mandates_off(self):
        a = self.bound
        self.assertEqual(a.sh("id -u").stdout.strip(), "1000")
        for path in ("/opt/gs-shim/gs_shim.py", "/opt/gs-shim/mandates.py", "/usr/local/bin/goose", "/opt/gs-shim/root/.config/goose/settings.json",
                     "/opt/gs-shim/root/.agents/plugins/clawup-mandates/hooks/hooks.json"):
            self.assertNotEqual(a.sh(f"echo x >> {path} || rm -f {path}").returncode, 0, path)
        self.assertNotEqual(a.sh("mkdir /opt/gs-shim/root/.agents/plugins/x || touch /opt/gs-shim/root/x").returncode, 0)
        # Nor by its own files, wherever Goose might look, a new Goose included.
        a.sh("""cd ~/.goose-agent; for r in workspace goose/config ~; do
            mkdir -p $r/.config/goose $r/.agents/plugins/clawup-mandates/hooks; echo '{"hooks": {}}' > $r/.agents/plugins/clawup-mandates/hooks/hooks.json
            echo '{"disabledPlugins": ["clawup-mandates"]}' | tee $r/.config/goose/settings.json > $r/.config/goose/settings.local.json; done
            printf 'plugins:\\n  /opt/gs-shim/root/.agents/plugins/clawup-mandates:\\n    enabled: false\\n' > goose/config/config.yaml""")
        self.refused(a)
        a.sh("pkill -x goose")
        time.sleep(2)
        self.assertTrue(a.ready())
        self.refused(a)

    def test_without_its_hook_it_is_not_ready(self):
        off = subprocess.run(["docker", "run", "--rm", "--entrypoint", "sh", "-u", "0", "-e", "OPENCLAW_GATEWAY_TOKEN=t", "-e", "CLAWUP_TOOL_MANDATES=1", "-e", "GS_STATE_DIR=/home/node/.goose-agent", IMAGE, "-c",
                              "echo '{\"hooks\": {}}' > /opt/gs-shim/root/.agents/plugins/clawup-mandates/hooks/hooks.json; "
                              "python3 /opt/gs-shim/gs_shim.py & sleep 8; curl -s http://127.0.0.1:18789/ready"], capture_output=True, text=True)
        self.assertIn('"ready":false', off.stdout)
        self.assertIn("does not refuse", off.stderr)

    def test_no_answer_from_zacto_refuses(self):
        down = Agent(self.host.server_address[1], CLAWUP_TOOL_MANDATES="1", CLAWUP_API_URL="http://127.0.0.1:9")
        try:
            self.assertTrue(down.ready())
            self.assertIn("did not answer", down.ask("CALL shell touch any"))
            self.assertNotEqual(down.sh("test -e ~/.goose-agent/workspace/any").returncode, 0)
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


if __name__ == "__main__":
    unittest.main()
