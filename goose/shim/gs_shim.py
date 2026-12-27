#!/usr/bin/env python3
"""Zacto gateway shim for Goose (stdlib only), PID 1 of the agent.

Runs `goose acp` over stdio (the Agent Client Protocol) and speaks Zacto's
gateway contract on 18789:

  GET  /ready                 {"ready": true} once Goose answers and, for an
                              agent with mandates, its hook has refused a call
  POST /v1/chat/completions   OpenAI-compatible, streamed or not. `user` names
                              the conversation: one Goose session each
  GET  /v1/history            the console's conversation, for the provisioner
  POST /v1/rewind             {"entry"}: back to before that message
  POST /v1/reload             connected apps changed (GS_MCP_FILE)

All but /ready need `Authorization: Bearer $OPENCLAW_GATEWAY_TOKEN`.

A second, local port (18790) is for Goose alone: the way to the model, which
adds its key, and the mandates hook's questions, which it asks Zacto. So Goose
and what it runs are given neither the key nor the token.

Goose keeps the conversation, so only the newest message is passed on. A caller
that goes ends the answer: that is how the owner stops one (Zacto's backend
reads an answer to its end when a page is merely closed).
"""
import hashlib
import hmac
import http.client
import json
import os
import queue
import re
import secrets
import select
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOME = os.environ.get("HOME", "/home/node")
STATE = os.environ.get("GS_STATE_DIR") or os.path.join(HOME, ".goose-agent")
WORKSPACE = os.path.join(STATE, "workspace")
SESSIONS_FILE = os.path.join(STATE, "sessions.json")
MCP_FILE = os.environ.get("GS_MCP_FILE") or os.path.join(STATE, "mcp.json")
TOKEN = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")
PORT = int(os.environ.get("GS_SHIM_PORT", "18789"))
LOCAL_PORT = int(os.environ.get("GS_LOCAL_PORT", "18790"))
BASE_URL = os.environ.get("GS_BASE_URL", "").rstrip("/")
API_KEY = os.environ.get("GS_API_KEY", "")
MODEL = os.environ.get("GS_MODEL", "")
GOOSE = os.environ.get("GS_BIN", "goose")
MANDATED = os.environ.get("CLAWUP_TOOL_MANDATES") == "1"
API = os.environ.get("CLAWUP_API_URL", "").strip().rstrip("/")
# Root's, so the agent can't change it: Goose reads its hooks from under here
# and from the folder it is started in (Dockerfile).
ROOT = "/opt/gs-shim/root"
PLUGIN = ROOT + "/.agents/plugins/clawup-mandates"
CONVERSATION = "clawup-console"
HEARTBEAT = 20
MAX_BODY = 8 * 1024 * 1024
MAX_ARGUMENTS = 64 * 1024
HISTORY = 100
# What Goose has besides the connected apps. Left out: installing extensions,
# schedules, its own mini-apps and code mode.
BUILTIN = ("developer", "analyze", "todo", "summon")
PROBE = "probe-" + secrets.token_hex(16)


def log(*parts):
    print("gs-shim:", *parts, file=sys.stderr, flush=True)


def write_file(path, text):
    tmp = path + ".next"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    os.replace(tmp, path)


def goose_env():
    """Goose's settings, all in its environment, which wins over any file."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("OPENCLAW_GATEWAY_TOKEN", "GS_API_KEY") and not k.startswith(("GOOSE_", "OPENAI_"))}
    env.update({
        "GOOSE_PATH_ROOT": ROOT,
        "GOOSE_PROVIDER": "openai", "GOOSE_MODEL": MODEL,
        "OPENAI_HOST": f"http://127.0.0.1:{LOCAL_PORT}", "OPENAI_API_KEY": "local",
        # Not the default path, which has Goose pick the Responses API by the model's name.
        "OPENAI_BASE_PATH": "chat/completions",
        # Nobody is there to answer a prompt: the container is the boundary, and
        # the agent's mandates decide its tools when it has any.
        "GOOSE_MODE": "auto",
        "GOOSE_DISABLE_KEYRING": "1", "GOOSE_DISABLE_SESSION_NAMING": "true",
        "GOOSE_TELEMETRY_OFF": "1", "GOOSE_TELEMETRY_ENABLED": "false",
        "GOOSE_SLASH_COMMANDS_ENABLED": "false",
        # Goose's own limit is 1000, for a helper too, and it keeps asking a
        # helper that doesn't end with its final_output tool: the owner pays.
        "GOOSE_MAX_TURNS": "200", "GOOSE_SUBAGENT_MAX_TURNS": "50",
        "PLUGINS": json.dumps({PLUGIN: {"enabled": MANDATED}}),
        "GS_LOCAL_PORT": str(LOCAL_PORT),
    })
    window = os.environ.get("GS_CONTEXT_WINDOW", "")
    if window:
        env["GOOSE_CONTEXT_LIMIT"] = str(int(window))
    return env


def apps():
    try:
        with open(MCP_FILE) as f:
            known = json.load(f)
    except FileNotFoundError:
        return []
    return [{"type": "http", "name": name, "url": app["url"],
             "headers": [{"name": k, "value": v} for k, v in (app.get("headers") or {}).items()]}
            for name, app in known.items()]


# ── The mandates, asked for Goose's hook ─────────────────────────────────────

def parameters(value):
    """Arguments too large to send are sent as their hash and size."""
    value = value if isinstance(value, dict) else {} if value is None else {"input": value}
    raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
    if len(raw) <= MAX_ARGUMENTS:
        return value
    return {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def decide(tool, arguments):
    """None when every mandate allows the call; otherwise why not."""
    if PROBE in json.dumps(arguments):
        return PROBE
    if not MANDATED:
        return None
    if not API:
        return "this agent cannot reach Zacto to ask its mandates."
    body = json.dumps({"id": str(uuid.uuid4()), "tool": tool, "arguments": parameters(arguments)})
    request = urllib.request.Request(API + "/api/v1/runtime/mandates/decide", body.encode(), {
        "Authorization": "Bearer " + TOKEN,
        "Content-Type": "application/json",
        # Named, so Zacto's edge doesn't take it for an unknown bot.
        "User-Agent": "clawup-mandates/1.0 (goose)",
    })
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except OSError:
        return "Zacto did not answer, so the tool call is refused."
    try:
        answer = json.loads(raw)
    except ValueError:
        answer = {}
    answer = answer if isinstance(answer, dict) else {}
    if status == 200 and answer.get("decision") == "allow":
        return None
    refused = [f"{d.get('mandate')}: {', '.join(d.get('reason_codes') or []) or 'refused'}"
               for d in answer.get("decisions") or []
               if isinstance(d, dict) and d.get("applies") is not False and d.get("decision") != "allow"]
    return f"{tool} is not allowed ({'; '.join(refused) or answer.get('message') or answer.get('error') or f'status {status}'})."


# ── The local port: the model and the hook ───────────────────────────────────

class Local(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, body, kind="application/json"):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(404, b"{}")

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        try:
            body = json.loads(raw)
            if self.path == "/decide":
                why = decide(body["tool"], body.get("arguments"))
                return self.reply(200, json.dumps({"allow": why is None, "why": why}).encode())
            if self.path.split("?")[0] != "/chat/completions":
                return self.reply(404, b"{}")
            if PROBE in json.dumps(body.get("messages")):
                return self.probe(body["messages"])
            # A helper may be asked to run on another model: the owner chose one.
            self.model(json.dumps({**body, "model": MODEL}).encode())
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            self.reply(400, json.dumps({"error": {"message": str(e)}}).encode())
        except OSError:
            pass

    def probe(self, messages):
        """The start-up check's model: calls a tool, and sees it refused."""
        results = [m for m in messages if m.get("role") == "tool"]
        if results:
            if goose is not None and f"Mandates: {PROBE}" in json.dumps(results):
                goose.checked = True
            delta, finish = {"role": "assistant", "content": "done"}, "stop"
        else:
            delta, finish = {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_probe", "type": "function", "function": {
                "name": "shell", "arguments": json.dumps({"command": f"true {PROBE}"})}}]}, "tool_calls"
        chunks = [{"index": 0, "delta": delta, "finish_reason": None}, {"index": 0, "delta": {}, "finish_reason": finish}]
        self.reply(200, "".join("data: " + json.dumps({"id": "probe", "object": "chat.completion.chunk", "created": 1,
                   "model": MODEL, "choices": [c]}) + "\n\n" for c in chunks).encode() + b"data: [DONE]\n\n", "text/event-stream")

    def model(self, raw):
        self.close_connection = True
        to = urlsplit(BASE_URL)
        connect = http.client.HTTPConnection if to.scheme == "http" else http.client.HTTPSConnection
        upstream = connect(to.netloc, timeout=600)
        try:
            try:
                upstream.request("POST", to.path + "/chat/completions", raw, {
                    "Authorization": "Bearer " + API_KEY, "Content-Type": "application/json",
                    "Accept": self.headers.get("Accept", "*/*"), "User-Agent": "zacto-goose/1.0"})
                answer = upstream.getresponse()
            except (OSError, http.client.HTTPException) as e:
                log("the model could not be reached:", e)
                return self.reply(502, b'{"error": {"message": "the model could not be reached"}}')
            self.send_response(answer.status)
            for name, value in answer.getheaders():
                if name.lower() not in ("connection", "transfer-encoding", "content-length", "server", "date"):
                    self.send_header(name, value)
            self.end_headers()
            while data := answer.read1(65536):
                self.wfile.write(data)
                self.wfile.flush()
        except (OSError, http.client.HTTPException):
            pass  # cut off: Goose sees an answer without its end
        finally:
            upstream.close()


# ── Goose: JSON-RPC, one message a line ──────────────────────────────────────

class GooseError(Exception):
    pass


class Goose:
    """One run of `goose acp`."""

    def __init__(self):
        # Goose also takes plugins and their settings from the folder it runs in.
        self.proc = subprocess.Popen([GOOSE, "acp"], cwd=ROOT, env=goose_env(), stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, bufsize=0)
        self.lock = threading.Lock()
        self.next = 0
        self.waiting = {}
        self.listeners = {}
        self.opened = {}  # session: the apps it has
        self.ready = False
        self.checked = not MANDATED
        threading.Thread(target=self.read, daemon=True).start()

    def start(self):
        self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                 "clientInfo": {"name": "zacto", "version": "1"}}, timeout=60)
        if MANDATED:
            session = self.new()
            self.call("session/prompt", {"sessionId": session, "prompt": [{"type": "text", "text": PROBE}]}, timeout=60)
            self.call("session/delete", {"sessionId": session})
            if not self.checked:
                raise GooseError("the mandates hook does not refuse a tool call")
        self.ready = True

    def new(self):
        return self.call("session/new", {"cwd": WORKSPACE, "mcpServers": [], "_meta": {
            "enabledExtensions": [{"type": "platform", "name": n} for n in BUILTIN]}}, timeout=60)["sessionId"]

    def send(self, message):
        data = json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n"
        with self.lock:
            try:
                self.proc.stdin.write(data)
            except (OSError, ValueError) as e:
                raise GooseError("Goose is not running") from e

    def ask(self, method, params, answer):
        """Sends a request; `answer` (a queue) gets its reply."""
        with self.lock:
            self.next += 1
            ident = self.next
            self.waiting[ident] = answer
        try:
            self.send({"id": ident, "method": method, "params": params})
        except GooseError:
            self.waiting.pop(ident, None)
            raise
        return ident

    def call(self, method, params, timeout=30):
        answer = queue.Queue(1)
        ident = self.ask(method, params, answer)
        try:
            _, reply = answer.get(timeout=timeout)
        except queue.Empty:
            raise GooseError(f"Goose did not answer {method}") from None
        finally:
            self.waiting.pop(ident, None)
        if "error" in reply:
            raise GooseError(f"{method}: {said_error(reply['error'])}")
        return reply.get("result") or {}

    def read(self):
        for line in self.proc.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if "method" not in message:
                waiting = self.waiting.pop(message.get("id"), None)
                if waiting:
                    waiting.put(("reply", message))
            elif "id" in message:
                # Goose asks a person something: nobody is there.
                try:
                    self.send({"id": message["id"], "error": {"code": -32601, "message": "nobody is there to answer"}})
                except GooseError:
                    pass
            elif message["method"] == "session/update":
                params = message.get("params") or {}
                listener = self.listeners.get(params.get("sessionId"))
                if listener:
                    listener.put(("update", params.get("update") or {}))
        for waiting in list(self.waiting.values()):
            waiting.put(("reply", {"error": {"message": "The agent restarted before it finished."}}))
        self.waiting.clear()


def said_error(error):
    error = error if isinstance(error, dict) else {}
    data = error.get("data")
    return str(data if isinstance(data, str) and data else error.get("message") or "error")[:500]


goose = None


def server():
    if goose is None or not goose.ready:
        raise GooseError("Goose is starting")
    return goose


def problem():
    """Why the agent can't work yet; None when it can."""
    try:
        run = server()
    except GooseError as e:
        return str(e)
    if run.proc.poll() is not None:
        return "Goose stopped"
    return None if run.checked else "the mandates hook is missing"


def wait_ready(seconds):
    end = time.monotonic() + seconds
    while True:
        why = problem()
        if why is None or time.monotonic() >= end:
            return why
        time.sleep(0.2)


# ── Conversations ────────────────────────────────────────────────────────────

# Held while a turn starts, a conversation is rewound or the apps are reloaded.
STARTING = threading.Lock()
RELOAD = threading.Event()
SESSIONS = threading.Lock()
busy = {}


def sessions():
    try:
        with open(SESSIONS_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def open_session(conversation):
    """The conversation's Goose session, opened with the connected apps."""
    run = server()
    with SESSIONS:
        known = sessions()
        session = known.get(conversation)
        if not session:
            session = run.new()
            write_file(SESSIONS_FILE, json.dumps({**known, conversation: session}))
        wanted = apps()
        if run.opened.get(session) != wanted:
            names = {a["name"] for a in wanted}
            for e in run.call("_goose/unstable/session/extensions/list", {"sessionId": session}).get("extensions", []):
                extension = e.get("extension") or e.get("config") or e
                name = (extension.get("server") or {}).get("name")
                if extension.get("type") == "mcp" and name not in names:
                    key = e.get("extensionKey") or e.get("configKey") or name
                    run.call("_goose/unstable/session/extensions/remove", {"sessionId": session, "extensionKey": key})
            # Loading replaces the apps it has by name. What was said is replayed to no one.
            run.call("session/load", {"sessionId": session, "cwd": WORKSPACE, "mcpServers": wanted, "_meta": {"replayTail": 1}}, timeout=90)
            run.opened[session] = wanted
        return session


def exported(session):
    data = server().call("_goose/unstable/session/export", {"sessionId": session})["data"]
    return json.loads(data).get("conversation") or []


def text_of(message):
    return "\n".join(c.get("text") or "" for c in message.get("content") or [] if c.get("type") == "text").strip()


def shown(message):
    return (message.get("metadata") or {}).get("userVisible", True)


def typed(message):
    """Whether the owner wrote it, not Goose on a tool's behalf."""
    return message.get("role") == "user" and shown(message) and bool(text_of(message)) \
        and all(c.get("type") in ("text", "image") for c in message.get("content") or [])


def stamp(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds or 0))


def history():
    session = sessions().get(CONVERSATION)
    if not session:
        return {"items": [], "working": False}
    items = []
    for index, message in enumerate(exported(session)):
        text = text_of(message)
        if not text or not shown(message) or not (typed(message) or message.get("role") == "assistant"):
            continue
        ident = re.sub(r"[^A-Za-z0-9-]", "-", message.get("id") or f"m-{index}")[:64]
        items.append({"id": ident, "role": message["role"], "text": text[:20000], "at": stamp(message.get("created")),
                      **({"entry": ident} if message["role"] == "user" else {})})
    # What it says between tool calls, before its answer.
    for item, following in zip(items, items[1:]):
        if item["role"] == following["role"] == "assistant":
            item["step"] = True
    return {"items": items[-HISTORY:], "working": bool(busy)}


class Turn:
    """One message and what the agent says until it is done."""

    def __init__(self, session, text):
        self.run = server()
        self.session = session
        self.finished = False
        # Rewinding goes by whole seconds, so no two turns share one.
        time.sleep(1.02 - time.time() % 1)
        # Listening before asking, so nothing said is missed.
        self.events = self.run.listeners[session] = queue.Queue()
        try:
            self.id = self.run.ask("session/prompt", {"sessionId": session, "prompt": [{"type": "text", "text": text}]}, self.events)
        except BaseException:
            self.run.listeners.pop(session, None)
            raise

    def __iter__(self):
        """("text", delta) and at last ("end", error or None)."""
        said = fresh = False
        while True:
            kind, value = self.events.get()
            if kind == "closed":
                return
            if kind == "reply":
                self.finished = True
                yield "end", said_error(value["error"]) if "error" in value else None
                return
            what = value.get("sessionUpdate")
            if what == "agent_message_chunk":
                delta = (value.get("content") or {}).get("text") or ""
                if not said or fresh:
                    # Some models open with empty lines, or say nothing else.
                    delta = delta.lstrip()
                    if not delta:
                        continue
                    if said:
                        delta = "\n\n" + delta
                said, fresh = True, False
                yield "text", delta
            elif what in ("tool_call", "tool_call_update"):
                fresh = True

    def close(self):
        self.events.put(("closed", {}))
        if self.run.listeners.get(self.session) is self.events:
            self.run.listeners.pop(self.session, None)
        if self.finished:
            return
        try:
            # Ends its command and its helpers too. The turn is over once it is answered.
            over = queue.Queue(1)
            if self.id in self.run.waiting:
                self.run.waiting[self.id] = over
                self.run.send({"method": "session/cancel", "params": {"sessionId": self.session}})
                over.get(timeout=15)
        except GooseError as e:
            log("could not stop:", e)
        except queue.Empty:
            # It must not go on unseen: a new Goose starts, on the same conversation.
            log("the answer did not end when asked to; restarting Goose")
            self.run.proc.kill()


def reload_when_idle():
    while True:
        RELOAD.wait()
        with STARTING:
            if not busy:
                RELOAD.clear()
                try:
                    if CONVERSATION in sessions():
                        open_session(CONVERSATION)
                    log("connected apps reloaded")
                    continue
                except (OSError, GooseError, ValueError, KeyError) as e:
                    RELOAD.set()
                    log("reload failed, trying again:", e)
        time.sleep(1)


def failure(message):
    return f"⚠️ {message}"


def newest_message(messages):
    for m in reversed(messages if isinstance(messages, list) else []):
        if isinstance(m, dict) and m.get("role") == "user":
            content = m.get("content")
            if isinstance(content, list):
                content = "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
            return content.strip() if isinstance(content, str) else ""
    return ""


# ── The gateway ──────────────────────────────────────────────────────────────

class Gateway(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def answer(self, status, body):
        data = json.dumps(body, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def refuse(self, status, code, message):
        self.close_connection = True
        self.answer(status, {"error": {"code": code, "message": message}})

    def allowed(self):
        sent = self.headers.get("Authorization", "")
        if TOKEN and hmac.compare_digest(sent.encode(), f"Bearer {TOKEN}".encode()):
            return True
        self.refuse(401, "unauthorized", "invalid gateway token")
        return False

    def body(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 <= size <= MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(size) or b"{}")
            if isinstance(body, dict):
                return body
        except ValueError:
            pass
        self.refuse(400, "invalid_request", "a JSON object is required")
        return None

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/ready", "/health"):
            why = problem()
            return self.answer(503 if why else 200, {"ready": False, "reason": why} if why else {"ready": True})
        if path == "/v1/history":
            return self.allowed() and self.guard(lambda: self.answer(200, history()))
        self.refuse(404, "not_found", "no such route")

    def do_POST(self):
        path = self.path.split("?")[0]
        run = {"/v1/chat/completions": self.chat, "/v1/rewind": self.rewind, "/v1/reload": self.reload}.get(path)
        if not run:
            return self.refuse(404, "not_found", "no such route")
        if not self.allowed():
            return None
        body = self.body()
        if body is not None:
            self.guard(lambda: run(body))

    def guard(self, run):
        try:
            run()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except (OSError, GooseError, ValueError, KeyError) as e:
            log(self.path, "failed:", e)
            self.refuse(502, "goose_unavailable", str(e)[:300])

    def rewind(self, body):
        entry = body.get("entry")
        if not isinstance(entry, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", entry):
            return self.refuse(400, "invalid_request", "entry required")
        session = sessions().get(CONVERSATION)
        if not session:
            return self.refuse(404, "not_found", "no conversation yet")
        with STARTING:
            if session in busy:
                return self.refuse(409, "busy", "The agent is still working on your last message.")
            messages = exported(session)
            at = next((m["created"] for m in messages if typed(m) and re.sub(r"[^A-Za-z0-9-]", "-", m.get("id") or "")[:64] == entry), None)
            if at is None:
                return self.refuse(404, "not_found", "no such message")
            # Files stay as they are: what the agent did meanwhile is not undone.
            server().call("_goose/unstable/session/conversation/truncate", {"sessionId": session, "truncateFrom": at})
        self.answer(200, {"status": "rewound"})

    def reload(self, _body):
        RELOAD.set()
        # A turn under way is left to end first.
        end = time.monotonic() + 20
        while time.monotonic() < end:
            time.sleep(0.1)
            if not RELOAD.is_set() and STARTING.acquire(timeout=max(0, end - time.monotonic())):
                STARTING.release()
                return self.answer(200, {"status": "reloaded"})
        self.answer(200, {"status": "queued"})

    def gone(self):
        ready, _, _ = select.select([self.connection], [], [], 0)
        if not ready:
            return False
        try:
            return self.connection.recv(1, 2) == b""  # MSG_PEEK
        except OSError:
            return True

    def chat(self, body):
        text = newest_message(body.get("messages"))
        if not text:
            return self.refuse(400, "invalid_request", "a user message is required")
        user = body.get("user")
        conversation = user.strip()[:200] if isinstance(user, str) and user.strip() else CONVERSATION
        with STARTING:
            why = wait_ready(15)
            if why:
                return self.refuse(503, "not_ready", why)
            session = sessions().get(conversation)
            if session in busy:
                return self.refuse(409, "busy", "The agent is still working on your last message.")
            session = open_session(conversation)
            busy[session] = turn = Turn(session, text)
        base = {"id": "chatcmpl-" + secrets.token_hex(12), "created": int(time.time()), "model": MODEL or "goose"}
        lock = threading.Lock()
        done = threading.Event()
        lost = threading.Event()
        stream = body.get("stream") is True

        def send(data):
            with lock:
                self.wfile.write(data)
                self.wfile.flush()

        def chunk(delta, finish=None):
            send(b"data: " + json.dumps({**base, "object": "chat.completion.chunk",
                 "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}).encode() + b"\n\n")

        def watch():
            beat = time.monotonic()
            while not done.wait(0.5):
                try:
                    if self.gone():
                        raise BrokenPipeError
                    if stream and time.monotonic() - beat >= HEARTBEAT:
                        beat = time.monotonic()
                        send(b": working\n\n")
                except OSError:
                    lost.set()
                    turn.events.put(("closed", {}))
                    return

        said = []
        try:
            if stream:
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                chunk({"role": "assistant", "content": ""})
            threading.Thread(target=watch, daemon=True).start()
            try:
                for kind, value in turn:
                    if kind == "end":
                        value = value and ("\n\n" if said else "") + failure(value)
                    if value:
                        said.append(value)
                        if stream:
                            chunk({"content": value})
            except (OSError, ValueError):
                if not lost.is_set():
                    raise
            if lost.is_set():
                self.close_connection = True
                return
            if stream:
                chunk({}, "stop")
                send(b"data: [DONE]\n\n")
            else:
                self.answer(200, {**base, "object": "chat.completion", "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "".join(said)}, "finish_reason": "stop"}]})
        finally:
            done.set()
            turn.close()
            with STARTING:
                busy.pop(session, None)


def main():
    global goose
    if not TOKEN:
        sys.exit("gs-shim: OPENCLAW_GATEWAY_TOKEN is not set")
    for folder in (WORKSPACE, *(os.path.join(STATE, "goose", d) for d in ("config", "data", "state"))):
        os.makedirs(folder, exist_ok=True)
    gateway = ThreadingHTTPServer(("0.0.0.0", PORT), Gateway)
    gateway.daemon_threads = True
    local = ThreadingHTTPServer(("127.0.0.1", LOCAL_PORT), Local)
    local.daemon_threads = True
    stopping = threading.Event()

    def stop(*_):
        stopping.set()
        if goose and goose.proc.poll() is None:
            goose.proc.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    for run in (local.serve_forever, gateway.serve_forever, reload_when_idle):
        threading.Thread(target=run, daemon=True).start()
    wait = 1
    while not stopping.is_set():
        started = time.monotonic()
        goose = Goose()
        try:
            goose.start()
        except (GooseError, KeyError) as e:
            log("Goose did not start:", e)
            goose.proc.terminate()
        try:
            code = goose.proc.wait()
        finally:
            goose.ready = False
        if stopping.is_set():
            break
        wait = 1 if time.monotonic() - started > 60 else min(wait * 2, 30)
        log(f"Goose exited ({code}); starting it again in {wait} s")
        stopping.wait(wait)
    gateway.shutdown()


if __name__ == "__main__":
    main()
