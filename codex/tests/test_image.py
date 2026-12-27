"""The built image end to end: a stand-in model, a connected app and Zacto's
mandates on the host, the real Codex and shim in the container.

    CX_IMAGE=clawup/codex:0.180.0-shim3 python3 -m unittest -v codex/tests/test_image.py
"""
import base64
import http.client
import json
import os
import subprocess
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

IMAGE = os.environ.get("CX_IMAGE", "clawup/codex:0.180.0-shim3")
TOKEN = "gateway-token"
ASKED = []       # what the agent asked its mandates
MODEL_CALLS = [] # requests the model got
RENEWALS = []    # sign-ins renewed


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
        if self.path.endswith("/wham/accounts/check"):
            return self.reply(200, {"accounts": [{"id": "acct", "workspace_backend_origin": "https://chatgpt.com", "account_routing_override": "NO_CONSTRAINT"}]})
        self.reply(405, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/oauth/token":
            # OpenAI's: each renewal ends the token it was asked with.
            RENEWALS.append(body["refresh_token"])
            if RENEWALS.count(body["refresh_token"]) > 1:
                return self.reply(401, {"error": {"code": "refresh_token_reused", "message": "used"}})
            return self.reply(200, sign_in(3600, body["refresh_token"] + "+")["tokens"])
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
        if not self.path.endswith("/responses"):
            return self.reply(404, {})
        self.model(body)

    def model(self, body):
        """`SAY x` says it, `SLOW n` says n words, `CALL tool command` calls it."""
        MODEL_CALLS.append((self.headers.get("Authorization"), body))
        items = body["input"]
        last = [i for i in items if i.get("role") != "developer"][-1]
        text = next(i["content"][0]["text"] for i in reversed(items) if i.get("type") == "message" and i["role"] == "user")
        if "BROKEN" in text:
            return self.reply(401, {"error": {"message": "no such key"}})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        n = uuid.uuid4().hex[:8]
        done = []

        def event(kind, **more):
            self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **more})}\n\n".encode())
            self.wfile.flush()

        def say(words):
            item = {"type": "message", "id": f"msg_{n}_{len(done)}", "role": "assistant", "content": []}
            event("response.output_item.added", output_index=len(done), item=item)
            said = ""
            for word in words:
                said += word
                event("response.output_text.delta", item_id=item["id"], output_index=len(done), content_index=0, delta=word)
            item = {**item, "content": [{"type": "output_text", "text": said, "annotations": []}]}
            event("response.output_item.done", output_index=len(done), item=item)
            done.append(item)

        def call(name, arguments):
            space, _, name = name.rpartition("/")
            item = {"type": "function_call", "id": f"fc_{n}_{len(done)}", "call_id": "call_" + n, "name": name, "arguments": json.dumps(arguments),
                    **({"namespace": space} if space else {})}
            event("response.output_item.added", output_index=len(done), item=item)
            event("response.output_item.done", output_index=len(done), item=item)
            done.append(item)

        def slowly(count):
            for i in range(count):
                yield f"w{i} "
                time.sleep(0.3)

        try:
            event("response.created", response={"id": "resp_" + n})
            if text.startswith("CALL ") and last["type"] != "function_call_output":
                _, tool, command = text.split(" ", 2)
                # The call first and then a word, as MiniMax does.
                call(tool, {"cmd": command, "command": command, **({"yield_time_ms": 500} if "301" in command else {})})
                say(["\n\n", "Let me see."])
            elif text.startswith("SPAWN ") and last["type"] != "function_call_output":
                call("multi_agent_v1/spawn_agent", {"message": "CALL exec_command " + text[6:]})
            elif text.startswith("SPAWN "):
                say(slowly(60))
            elif text.startswith("SLOW "):
                say(slowly(int(text.split()[1])))
            elif last["type"] == "function_call_output":
                output = last["output"]
                say(["Result: " + (output if isinstance(output, str) else json.dumps(output))])
            else:
                say([text.replace("SAY ", "")])
            event("response.completed", response={"id": "resp_" + n, "output": done,
                  "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}})
        except OSError:
            pass


def sign_in(expires, refresh):
    """An auth.json as `codex login` makes it."""
    def jwt(**claims):
        part = lambda v: base64.urlsafe_b64encode(json.dumps(v).encode()).decode().rstrip("=")
        return ".".join([part({"alg": "none"}), part({"exp": int(time.time()) + expires, "email": "a@example.com",
                         "https://api.openai.com/auth": {"chatgpt_account_id": "acct", "chatgpt_user_id": "user", "chatgpt_plan_type": "plus"}, **claims}), "sig"])
    return {"OPENAI_API_KEY": "not-this-one", "tokens": {"id_token": jwt(), "access_token": jwt(jti=refresh), "refresh_token": refresh, "account_id": "acct"},
            "last_refresh": "2026-12-01T00:00:00Z"}


class Agent:
    def __init__(self, host_port, volume=None, **env):
        self.name = "cx-test-" + uuid.uuid4().hex[:8]
        env = {"OPENCLAW_GATEWAY_TOKEN": TOKEN, "CX_MODEL": "vendor/model-1", "CX_API_KEY": "model-key",
               "CX_BASE_URL": f"http://host.docker.internal:{host_port}/v1", "CLAWUP_API_URL": f"http://host.docker.internal:{host_port}", **env}
        args = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        if volume:
            args += ["-v", f"{volume}:/home/node/.codex-agent"]
        subprocess.run(["docker", "run", "-d", "--name", self.name, "--add-host", "host.docker.internal:host-gateway", "--add-host", "chatgpt.test:host-gateway",
                        "-p", "127.0.0.1::18789", *args, IMAGE, "python3", "/opt/cx-shim/cx_shim.py"], check=True, capture_output=True)
        self.find()

    def find(self):
        out = subprocess.run(["docker", "port", self.name, "18789"], capture_output=True, text=True).stdout
        self.port = int(out.split()[0].rsplit(":", 1)[1]) if out else None  # none: it ended at once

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
        said = a.ask("CALL exec_command echo $((40+2)) > kept.txt; cat kept.txt")
        self.assertTrue(said.startswith("Let me see.\n\nResult: ") and said.endswith("\n42\n"), said)
        kinds = [i["type"] for i in MODEL_CALLS[-1][1]["input"]]
        self.assertEqual(kinds[-3:], ["message", "function_call", "function_call_output"], "a call comes right before its result")
        self.assertEqual(MODEL_CALLS[-1][0], "Bearer model-key")
        self.assertFalse([x for x in MODEL_CALLS[-1][1]["tools"] if "search" in x["type"]])
        self.assertIn("one", json.dumps(MODEL_CALLS[-1][1]["input"]), "the model is given what was said before")
        h = a.history()
        self.assertFalse(h["working"])
        shown = [(i["role"], i["text"].replace(said[13:].strip(), "Result: 42"), i.get("step", False)) for i in h["items"]]
        self.assertEqual(shown[-3:], [("user", "CALL exec_command echo $((40+2)) > kept.txt; cat kept.txt", False),
                                      ("assistant", "Let me see.", True), ("assistant", "Result: 42", False)])
        entry = [i for i in h["items"] if i["role"] == "user"][-1]["entry"]
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": "x; id"})[0], 400)
        self.assertEqual(a.call("POST", "/v1/rewind", {"entry": entry})[0], 200)
        self.assertNotIn("CALL", json.dumps(a.history()["items"]))
        self.assertEqual(a.sh("cat ~/.codex-agent/workspace/kept.txt").stdout, "42\n", "what the agent did stays done")
        a.ask("SAY after")
        self.assertNotIn("CALL", json.dumps(MODEL_CALLS[-1][1]["input"]))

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

        # Left running on purpose by an answer that ended (its call gives up waiting).
        a.ask("CALL exec_command sleep 301", user="stop")
        self.assertTrue(left(301))
        ask_and_go("CALL exec_command sleep 302", "stop", 2, 302)
        time.sleep(3)
        self.assertFalse(left(302), "a stopped answer's command goes on")
        self.assertTrue(left(301), "an earlier answer's command was ended")
        ask_and_go("SPAWN sleep 303", "spawn", 4, 303)
        time.sleep(3)
        self.assertFalse(left(303), "a stopped answer's helper goes on")
        self.assertLess(int(a.sh("find ~/.codex-agent -type f | wc -l").stdout), 200)

    def test_a_failure_is_said(self):
        self.assertIn("⚠️", self.free.ask("BROKEN", user="broken"))

    def test_apps_are_connected_without_a_restart(self):
        a = self.free
        app = {"zacto-app": {"url": f"http://host.docker.internal:{self.host.server_address[1]}/mcp", "headers": {"Authorization": "Bearer app"}}}
        a.sh(f"echo '{json.dumps(app)}' > ~/.codex-agent/mcp.json")
        self.assertEqual(a.call("POST", "/v1/reload", {})[0], 200)
        self.assertIn("APP Bearer app", a.ask("CALL mcp__zacto_app/find x", user="apps"))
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
        self.assertIn("\nhi\n", a.ask("CALL exec_command echo hi"))
        self.assertEqual(ASKED[-1][0], f"Bearer {TOKEN}")
        self.assertEqual((ASKED[-1][1]["tool"], ASKED[-1][1]["arguments"]["command"]), ("Bash", "echo hi"))
        self.refused(a)
        app = {"zacto-app": {"url": f"http://host.docker.internal:{self.host.server_address[1]}/mcp"}}
        a.sh(f"echo '{json.dumps(app)}' > ~/.codex-agent/mcp.json")
        a.call("POST", "/v1/reload", {})
        self.assertIn("APP", a.ask("CALL mcp__zacto_app/find x", user="apps"))
        self.assertEqual(ASKED[-1][1]["tool"], "mcp__zacto_app__find")

    def refused(self, a, tool="exec_command"):
        self.assertIn("tool_not_listed", a.ask(f"CALL {tool} touch forbidden", user=uuid.uuid4().hex))
        self.assertNotEqual(a.sh("test -e ~/.codex-agent/workspace/forbidden").returncode, 0)

    def test_the_agent_cannot_turn_its_mandates_off(self):
        a = self.bound
        self.assertEqual(a.sh("id -u").stdout.strip(), "1000")
        for path in ("/etc/codex/requirements.toml", "/opt/cx-shim/mandates.py", "/opt/cx-shim/cx_shim.py", "/usr/local/bin/codex"):
            self.assertNotEqual(a.sh(f"echo x >> {path} || rm -f {path}").returncode, 0, path)
        # Its own configuration can't either, a new Codex included.
        off = "[features]\nhooks = false\nunified_exec_tty = true\ncode_mode = true\n[hooks]\n"
        a.sh(f"printf '{off}' > ~/.codex-agent/workspace/x; mkdir -p ~/.codex-agent/workspace/.codex; "
             "cp ~/.codex-agent/workspace/x ~/.codex-agent/workspace/.codex/config.toml; cat ~/.codex-agent/workspace/x >> ~/.codex-agent/codex/config.toml")
        self.refused(a)
        # A command takes no input once it runs: that is not asked about.
        tools = {t.get("name"): t for t in MODEL_CALLS[-1][1]["tools"]}
        self.assertNotIn("tty", tools["exec_command"]["parameters"]["properties"])
        self.assertNotIn("exec", tools)

    def test_openais_newer_models_are_asked_like_the_others(self):
        """Codex would put their tools inside the conversation, which only OpenAI takes."""
        a = Agent(self.host.server_address[1], CX_MODEL="openai/gpt-6.2-astra", CLAWUP_TOOL_MANDATES="1")
        try:
            a.ready()
            self.assertIn("\nhi\n", a.ask("CALL exec_command echo hi"))
            for _, body in MODEL_CALLS[-2:]:
                self.assertEqual(body["model"], "openai/gpt-6.2-astra")
                self.assertIn("exec_command", [t.get("name") for t in body["tools"]])
                self.assertNotIn("additional_tools", [i.get("type") for i in body["input"]])
                self.assertNotIn("effort", body.get("reasoning") or {})
                self.assertNotIn("reasoning.encrypted_content", body.get("include") or [])
                self.assertNotIn("tool_search", [t.get("type") for t in body["tools"]])
            self.refused(a)
        finally:
            a.remove()

    def test_a_chatgpt_sign_in_is_used_renewed_and_kept(self):
        port = self.host.server_address[1]
        state = "cx-test-" + uuid.uuid4().hex[:8]

        def start(auth, **env):
            a = Agent(port, volume=state, CX_MODEL="gpt-6.2-astra", CX_API_KEY="", CX_CHATGPT_AUTH=auth,
                      CX_BASE_URL=f"http://host.docker.internal:{port}/backend-api/codex", CLAWUP_TOOL_MANDATES="1",
                      CX_CHATGPT_ACCOUNT_URL=f"http://chatgpt.test:{port}/backend-api",
                      CODEX_REFRESH_TOKEN_URL_OVERRIDE=f"http://host.docker.internal:{port}/oauth/token", **env)
            self.addCleanup(a.remove)
            self.assertTrue(a.ready(), getattr(a, "last", None))
            return a

        def used():
            token = MODEL_CALLS[-1][0].removeprefix("Bearer ").split(".")[1]
            return json.loads(base64.urlsafe_b64decode(token + "=="))["jti"]

        self.addCleanup(subprocess.run, ["docker", "volume", "rm", "-f", state], capture_output=True)
        given = json.dumps(sign_in(-60, "one"))
        a = start(given)
        self.assertEqual(a.ask("SAY hello"), "hello")
        self.assertEqual((RENEWALS, used()), (["one"], "one+"))
        # Nothing calls a tool past the mandates' check, and no command is handed the sign-in.
        self.assertNotIn("exec", [t.get("name") for t in MODEL_CALLS[-1][1].get("tools") or []])
        self.refused(a)
        self.assertNotIn("refresh_token", a.ask("CALL exec_command env", user="env"))
        self.assertEqual(a.sh("stat -c %a ~/.codex-agent/codex/auth.json").stdout.strip(), "600")
        a.remove()
        # Started again with what the owner gave: the renewed one is used.
        a = start(given)
        self.assertEqual(a.ask("SAY again"), "again")
        self.assertIn("hello", json.dumps(a.history()))
        self.assertEqual((RENEWALS, used()), (["one"], "one+"))
        a.remove()
        # The owner signed in again.
        a = start(json.dumps(sign_in(3600, "two")))
        self.assertEqual(a.ask("SAY anew"), "anew")
        self.assertEqual(used(), "two")
        a.remove()
        # The agent is paid by a key now: no sign-in stays, and it goes on.
        a = Agent(port, volume=state)
        self.addCleanup(a.remove)
        self.assertTrue(a.ready())
        self.assertEqual(a.ask("SAY key"), "key")
        self.assertEqual(MODEL_CALLS[-1][0], "Bearer model-key")
        self.assertIn("hello", json.dumps(a.history()))
        self.assertNotEqual(a.sh("test -e ~/.codex-agent/codex/auth.json").returncode, 0)

    def test_half_a_sign_in_does_not_start(self):
        a = Agent(self.host.server_address[1], CX_CHATGPT_AUTH='{"tokens": {"access_token": "x"}}')
        self.addCleanup(a.remove)
        self.assertFalse(a.ready(6) if a.port else False)
        logs = subprocess.run(["docker", "logs", a.name], capture_output=True, text=True).stderr
        self.assertIn("not a whole auth.json", logs)
        self.assertNotIn('"x"', logs)

    def test_no_answer_from_zacto_refuses(self):
        down = Agent(self.host.server_address[1], CLAWUP_TOOL_MANDATES="1", CLAWUP_API_URL="http://127.0.0.1:9")
        try:
            self.assertTrue(down.ready())
            self.assertIn("did not answer", down.ask("CALL exec_command touch any"))
            self.assertNotEqual(down.sh("test -e ~/.codex-agent/workspace/any").returncode, 0)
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
