#!/usr/bin/env python3
"""Zacto gateway shim for Codex (stdlib only), PID 1 of the agent.

Runs `codex app-server` over stdio and speaks Zacto's gateway contract on 18789:

  GET  /ready                 {"ready": true} once Codex answers and its
                              mandates hook is in force
  POST /v1/chat/completions   OpenAI-compatible, streamed or not. `user` names
                              the conversation: one Codex thread each
  GET  /v1/history            the console's conversation, for the provisioner
  POST /v1/rewind             {"entry"}: back to before that message
  POST /v1/reload             connected apps changed (CX_MCP_FILE)

All but /ready need `Authorization: Bearer $OPENCLAW_GATEWAY_TOKEN`.

Codex keeps the conversation, so only the newest message is passed on. A caller
that goes ends the answer: that is how the owner stops one (Zacto's backend
reads an answer to its end when a page is merely closed).
"""
import hmac
import hashlib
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOME = os.environ.get("HOME", "/home/node")
STATE = os.environ.get("CX_STATE_DIR") or os.path.join(HOME, ".codex-agent")
WORKSPACE = os.path.join(STATE, "workspace")
CODEX_HOME = os.path.join(STATE, "codex")
THREADS_FILE = os.path.join(STATE, "threads.json")
MCP_FILE = os.environ.get("CX_MCP_FILE") or os.path.join(STATE, "mcp.json")
TOKEN = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")
PORT = int(os.environ.get("CX_SHIM_PORT", "18789"))
MODEL_PORT = int(os.environ.get("CX_MODEL_PORT", "18790"))
BASE_URL = os.environ.get("CX_BASE_URL", "").rstrip("/")
CODEX = os.environ.get("CX_BIN", "codex")
HOOK = "/opt/cx-shim/mandates.py"
CONVERSATION = "clawup-console"
HEARTBEAT = float(os.environ.get("CX_HEARTBEAT_SECONDS", "15"))
MAX_BODY = 8 * 1024 * 1024
HISTORY = 100
# Codex's config names the key's variable, so the key is not written to disk.
KEY_ENV = "CX_API_KEY"
# The owner's ChatGPT sign-in (the auth.json Codex makes), instead of a key.
SIGN_IN_ENV = "CX_CHATGPT_AUTH"
SIGN_IN = os.environ.get(SIGN_IN_ENV, "").strip()
CHATGPT_URL = "https://chatgpt.com/backend-api/codex"
AUTH_FILE = os.path.join(CODEX_HOME, "auth.json")
# Which sign-in AUTH_FILE began as: the hash of what the owner gave.
SIGN_IN_FILE = os.path.join(STATE, "sign-in.sha256")
# The variables only the shim needs, kept from Codex and its commands.
OURS = (SIGN_IN_ENV, "CLAWUP_OAUTH_CODEX_AUTH", "CLAWUP_OAUTH_PROVIDER")


def log(*parts):
    print("cx-shim:", *parts, file=sys.stderr, flush=True)


# ── Codex's configuration, written anew at each start and reload ─────────────
# What an agent must not change is in /etc/codex/requirements.toml instead.

def toml(value):
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {toml(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(toml, value)) + "]"
    # A JSON string is a TOML one, but for DEL, which JSON leaves as it is.
    return json.dumps(value).replace("\x7f", "\\u007f")


def mcp_servers():
    try:
        with open(MCP_FILE) as f:
            apps = json.load(f)
    except FileNotFoundError:
        return {}
    return {name: {"url": app["url"], "http_headers": app.get("headers") or {}, "startup_timeout_sec": 20}
            for name, app in apps.items()}


def write_sign_in():
    """Gives Codex the owner's ChatGPT sign-in. Codex renews it, and a renewal
    ends the one before, so what the owner gave is used once: later starts keep
    what Codex made of it, until the owner gives another."""
    if not SIGN_IN:
        for path in (AUTH_FILE, SIGN_IN_FILE):
            if os.path.exists(path):
                os.remove(path)
        return
    given = hashlib.sha256(SIGN_IN.encode()).hexdigest()
    try:
        with open(SIGN_IN_FILE) as f:
            if f.read().strip() == given and os.path.exists(AUTH_FILE):
                return
    except FileNotFoundError:
        pass
    try:
        auth = json.loads(SIGN_IN)
        tokens = auth["tokens"]
        if not all(isinstance(tokens[k], str) and tokens[k] for k in ("id_token", "access_token", "refresh_token")):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        sys.exit("cx-shim: the ChatGPT sign-in is not a whole auth.json of Codex")
    # Only the ChatGPT sign-in: an API key beside it would be used instead.
    kept = {"OPENAI_API_KEY": None, "tokens": tokens}
    if auth.get("last_refresh"):
        kept["last_refresh"] = auth["last_refresh"]
    write_file(AUTH_FILE, json.dumps(kept))
    write_file(SIGN_IN_FILE, given)


def provider():
    """Always "zacto", which conversations are kept under, however it is paid."""
    if SIGN_IN:
        return {"name": "OpenAI", "base_url": BASE_URL or CHATGPT_URL, "requires_openai_auth": True,
                "wire_api": "responses", "supports_websockets": False}
    return {"name": "Zacto", "base_url": f"http://127.0.0.1:{MODEL_PORT}", "env_key": KEY_ENV,
            "wire_api": "responses", "supports_websockets": False}


def config():
    settings = {
        "model": os.environ.get("CX_MODEL", ""),
        "model_provider": "zacto",
        # See the Dockerfile. OpenAI itself takes its models' own form.
        "model_catalog_json": "/opt/cx-shim/models-openai.json" if SIGN_IN else "/opt/cx-shim/models.json",
        "model_providers": {"zacto": provider()},
        "cli_auth_credentials_store": "file",
        # Nobody is there to answer a prompt: the container is the boundary, and
        # the agent's mandates decide its tools when it has any.
        "approval_policy": "never",
        "sandbox_mode": "danger-full-access",
        "web_search": "disabled",
        "check_for_update_on_startup": False,
        "analytics": {"enabled": False},
        "feedback": {"enabled": False},
        "shell_environment_policy": {"exclude": [KEY_ENV, "OPENCLAW_GATEWAY_TOKEN", *OURS]},
        "projects": {WORKSPACE: {"trust_level": "trusted"}},
        "mcp_servers": mcp_servers(),
    }
    if SIGN_IN:
        settings["features"] = {"enable_request_compression": False}
    if SIGN_IN and os.environ.get("CX_CHATGPT_ACCOUNT_URL"):  # tests: who answers for the account
        settings["chatgpt_base_url"] = os.environ["CX_CHATGPT_ACCOUNT_URL"]
    window = os.environ.get("CX_CONTEXT_WINDOW", "")
    if window:
        settings["model_context_window"] = int(window)
    return "".join(f"{key} = {toml(value)}\n" for key, value in settings.items())


def write_file(path, text):
    tmp = path + ".next"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    os.replace(tmp, path)


def write_config():
    os.makedirs(CODEX_HOME, exist_ok=True)
    write_sign_in()
    write_file(os.path.join(CODEX_HOME, "config.toml"), config())


# ── The way to the model ─────────────────────────────────────────────────────

def in_order(items):
    """The conversation with each tool call directly before its results. A model
    may speak after its call (MiniMax does), and Codex sends that back between
    the two, which some providers refuse; what it said goes before the call."""
    out, calls, said = [], [], []
    for item in items:
        kind = item.get("type") if isinstance(item, dict) else None
        if kind in ("function_call", "custom_tool_call"):
            calls.append(item)
        elif calls and kind == "message" and item.get("role") == "assistant":
            said.append(item)
        else:
            out += said + calls
            calls, said = [], []
            out.append(item)
    return out + said + calls


def for_provider(body):
    """A request as a provider other than OpenAI takes it. RouterBase serves one
    model over several routes: some refuse `reasoning.effort`, and none can read
    the reasoning another one encrypted."""
    if isinstance(body.get("input"), list):
        body["input"] = in_order(body["input"])
    if urlsplit(BASE_URL).hostname == "api.openai.com":
        return body
    if isinstance(body.get("reasoning"), dict):
        body["reasoning"].pop("effort", None)
        if not body["reasoning"]:
            del body["reasoning"]
    if isinstance(body.get("include"), list):
        body["include"] = [what for what in body["include"] if what != "reasoning.encrypted_content"]
    if isinstance(body.get("input"), list):
        body["input"] = [i for i in body["input"] if not (isinstance(i, dict) and i.get("type") == "reasoning" and i.get("encrypted_content"))]
    return body


class Model(BaseHTTPRequestHandler):
    """Codex's requests, passed on to the model's provider as it takes them."""

    def log_message(self, *_):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        try:
            body = json.loads(raw)
            raw = json.dumps(for_provider(body)).encode()
        except (ValueError, AttributeError):
            pass
        self.close_connection = True
        to = urlsplit(BASE_URL)
        connect = http.client.HTTPConnection if to.scheme == "http" else http.client.HTTPSConnection
        upstream = connect(to.netloc, timeout=600)
        try:
            try:
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in ("host", "content-length", "connection", "accept-encoding", "transfer-encoding")}
                upstream.request("POST", to.path + self.path, raw, headers)
                answer = upstream.getresponse()
            except (OSError, http.client.HTTPException) as e:
                log("the model could not be reached:", e)
                return self.send_error(502, "the model could not be reached")
            self.send_response(answer.status)
            for name, value in answer.getheaders():
                if name.lower() not in ("connection", "transfer-encoding", "content-length", "server", "date"):
                    self.send_header(name, value)
            self.end_headers()
            while data := answer.read1(65536):
                self.wfile.write(data)
                self.wfile.flush()
        except (OSError, http.client.HTTPException):
            pass  # cut off: Codex sees an answer without its end
        finally:
            upstream.close()


# ── Codex's server: JSON-RPC, one message a line ─────────────────────────────

class CodexError(Exception):
    pass


class Codex:
    """One run of `codex app-server`."""

    def __init__(self, env):
        self.proc = subprocess.Popen([CODEX, "app-server"], cwd=WORKSPACE, env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, bufsize=0)
        self.lock = threading.Lock()
        self.next = 0
        self.waiting = {}
        self.listeners = {}
        self.active = set()  # threads at work, a sub-agent's included
        self.turns = {}  # each thread's latest turn, and the turn that led to it
        self.loaded = set()
        self.ready = False
        threading.Thread(target=self.read, daemon=True).start()

    def start(self):
        self.call("initialize", {"clientInfo": {"name": "zacto", "title": "Zacto", "version": "1"},
                                 "capabilities": {"experimentalApi": True}})
        self.send({"method": "initialized"})
        self.ready = True

    def send(self, message):
        data = json.dumps(message).encode() + b"\n"
        with self.lock:
            try:
                self.proc.stdin.write(data)
            except (OSError, ValueError) as e:
                raise CodexError("Codex is not running") from e

    def call(self, method, params=None, timeout=30):
        answer = queue.Queue(1)
        with self.lock:
            self.next += 1
            ident = self.next
            self.waiting[ident] = answer
        try:
            self.send({"id": ident, "method": method, "params": params or {}})
            reply = answer.get(timeout=timeout)
        except queue.Empty:
            raise CodexError(f"Codex did not answer {method}") from None
        finally:
            self.waiting.pop(ident, None)
        if "error" in reply:
            raise CodexError(f"{method}: {(reply['error'] or {}).get('message', '')[:300]}")
        return reply.get("result")

    def read(self):
        for line in self.proc.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if "method" not in message:
                waiting = self.waiting.get(message.get("id"))
                if waiting:
                    waiting.put(message)
            elif "id" in message:
                # Codex asks a person something: nobody is there.
                self.refuse(message)
            else:
                self.notified(message["method"], message.get("params") or {})
        for waiting in list(self.waiting.values()):
            waiting.put({"error": {"message": "Codex stopped"}})
        for listener in list(self.listeners.values()):
            listener.put(("gone", {}))

    def refuse(self, message):
        try:
            self.send({"id": message["id"], "error": {"code": -32601, "message": "nobody is there to answer"}})
        except CodexError:
            pass

    def notified(self, method, params):
        thread = params.get("threadId")
        if method == "thread/status/changed":
            if (params.get("status") or {}).get("type") == "active":
                self.active.add(thread)
            else:
                self.active.discard(thread)
        elif method == "turn/started":
            turn = params.get("turn") or {}
            self.turns[thread] = (turn.get("id"), turn.get("rootTurnId"))
        listener = self.listeners.get(thread)
        if listener:
            listener.put((method, params))


codex = None


def server():
    if codex is None or not codex.ready:
        raise CodexError("Codex is starting")
    return codex


def problem():
    """Why the agent can't work yet; None when it can."""
    try:
        entries = server().call("hooks/list", {"cwds": [WORKSPACE]}, timeout=10)["data"]
        hooks = [h for e in entries for h in e.get("hooks", [])]
        if not any(HOOK in (h.get("command") or "") and h.get("isManaged") and h.get("enabled")
                   and h.get("eventName") == "preToolUse" for h in hooks):
            return "the mandates hook is missing"
    except (CodexError, KeyError, TypeError) as e:
        return f"Codex is not ready: {e}"
    return None


def wait_ready(seconds):
    end = time.monotonic() + seconds
    while True:
        why = problem()
        if why is None or time.monotonic() >= end:
            return why
        time.sleep(0.2)


# Held while a turn starts and while the apps are reloaded.
STARTING = threading.Lock()
RELOAD = threading.Event()
turns = 0


def reload_when_idle():
    while True:
        RELOAD.wait()
        with STARTING:
            try:
                if turns == 0 and not working():
                    # Asked again meanwhile: once more.
                    RELOAD.clear()
                    write_config()
                    server().call("config/mcpServer/reload", timeout=60)
                    log("connected apps reloaded")
                    continue
            except (OSError, CodexError, ValueError, KeyError) as e:
                RELOAD.set()
                log("reload failed, trying again:", e)
        time.sleep(1)


# ── Conversations ────────────────────────────────────────────────────────────

THREADS = threading.Lock()
busy = {}


def threads():
    try:
        with open(THREADS_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def open_thread(conversation, create=True):
    """The conversation's Codex thread, loaded; None when it has none."""
    run = server()
    with THREADS:
        known = threads()
        thread = known.get(conversation)
        if thread in run.loaded:
            return thread
        if thread:
            run.call("thread/resume", {"threadId": thread, "excludeTurns": True, "model": os.environ.get("CX_MODEL", ""),
                                       "modelProvider": "zacto", "cwd": WORKSPACE}, timeout=60)
        elif create:
            thread = run.call("thread/start", {"cwd": WORKSPACE, "historyMode": "paginated"}, timeout=60)["thread"]["id"]
            write_file(THREADS_FILE, json.dumps({**known, conversation: thread}))
        else:
            return None
        run.loaded.add(thread)
        return thread


def working():
    """Whether anything runs: a conversation, or a sub-agent one started."""
    return bool(server().active)


class Turn:
    """One message and what the agent says until it is done."""

    def __init__(self, thread, text):
        self.run = server()
        self.thread = thread
        self.finished = False
        # Listening before asking, so nothing said is missed.
        self.events = self.run.listeners[thread] = queue.Queue()
        try:
            self.before = self.commands(thread)
            self.id = self.run.call("turn/start", {
                "threadId": thread, "input": [{"type": "text", "text": text, "text_elements": []}]})["turn"]["id"]
        except BaseException:
            self.run.listeners.pop(thread, None)
            raise

    def __iter__(self):
        """("text", delta) and at last ("end", error or None)."""
        said = None
        while True:
            method, params = self.events.get()
            if method == "closed":
                return
            if method == "gone":
                self.finished = True
                yield "end", "The agent restarted before it finished."
                return
            if method == "item/agentMessage/delta" and params.get("turnId") == self.id:
                item, delta = params.get("itemId"), params.get("delta") or ""
                if item != said:
                    # Some models open with empty lines, or say nothing else.
                    delta = delta.lstrip()
                    if not delta:
                        continue
                    if said is not None:
                        delta = "\n\n" + delta
                    said = item
                yield "text", delta
            elif method == "turn/completed" and (params.get("turn") or {}).get("id") == self.id:
                self.finished = True
                turn = params["turn"]
                error = None
                if turn.get("status") == "failed":
                    error = (turn.get("error") or {}).get("message") or "The agent could not answer."
                yield "end", error
                return

    def commands(self, thread):
        """What runs in the background: an interrupted turn leaves its command
        running, and a finished one what it left on purpose (a dev server)."""
        return {t["processId"] for t in self.run.call("thread/backgroundTerminals/list", {"threadId": thread})["data"]}

    def stop(self):
        """Ends the turn, its sub-agents, and the commands they started."""
        family = {self.thread: self.id}
        family.update({thread: turn for thread, (turn, root) in list(self.run.turns.items()) if root == self.id})
        for thread, turn in family.items():
            try:
                if thread == self.thread or thread in self.run.active:
                    self.run.call("turn/interrupt", {"threadId": thread, "turnId": turn})
                for process in self.commands(thread) - (self.before if thread == self.thread else set()):
                    self.run.call("thread/backgroundTerminals/terminate", {"threadId": thread, "processId": process})
            except CodexError as e:
                log("could not stop", thread, e)

    def close(self):
        self.events.put(("closed", {}))
        if self.run.listeners.get(self.thread) is self.events:
            self.run.listeners.pop(self.thread, None)
        if not self.finished:
            self.stop()


def stamp(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds or 0))


def history():
    thread = open_thread(CONVERSATION, create=False)
    if not thread:
        return {"items": [], "working": False}
    # Newest first.
    rows = server().call("thread/turns/list", {"threadId": thread, "limit": HISTORY, "itemsView": "full"})["data"]
    items = []
    for turn in reversed(rows):
        said = []
        for item in turn.get("items", []):
            if item.get("type") == "userMessage":
                text = "\n".join(c.get("text", "") for c in item.get("content", []) if c.get("type") == "text")
                said.append({"id": item["id"], "role": "user", "text": text, "at": turn.get("startedAt"), "entry": turn["id"]})
            elif item.get("type") == "agentMessage":
                said.append({"id": item["id"], "role": "assistant", "text": item.get("text") or "",
                             "at": turn.get("completedAt") or turn.get("startedAt")})
        if turn.get("status") == "failed":
            said.append({"id": turn["id"] + "-error", "role": "assistant", "at": turn.get("completedAt"),
                         "text": failure((turn.get("error") or {}).get("message") or "The agent could not answer.")})
        said = [{**i, "text": i["text"].strip()[:20000], "at": stamp(i["at"])} for i in said if i["text"].strip()]
        # What it says between tool calls, before its answer.
        for item, following in zip(said, said[1:]):
            if item["role"] == following["role"] == "assistant":
                item["step"] = True
        items += said
    return {"items": items[-HISTORY:], "working": working()}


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
        except (OSError, CodexError, ValueError, KeyError) as e:
            log(self.path, "failed:", e)
            self.refuse(502, "codex_unavailable", str(e)[:300])

    def rewind(self, body):
        entry = body.get("entry")
        if not isinstance(entry, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", entry):
            return self.refuse(400, "invalid_request", "entry required")
        thread = open_thread(CONVERSATION, create=False)
        if not thread:
            return self.refuse(404, "not_found", "no conversation yet")
        # Files stay as they are: what the agent did meanwhile is not undone.
        server().call("thread/revert", {"threadId": thread, "beforeTurnId": entry}, timeout=60)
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
        global turns
        with STARTING:
            why = wait_ready(15)
            if why:
                return self.refuse(503, "not_ready", why)
            thread = open_thread(conversation)
            # Codex would take it as more input for the turn under way.
            if thread in server().active or thread in busy:
                return self.refuse(409, "busy", "The agent is still working on your last message.")
            busy[thread] = turn = Turn(thread, text)
            turns += 1
        base = {"id": "chatcmpl-" + secrets.token_hex(12), "created": int(time.time()), "model": os.environ.get("CX_MODEL", "codex")}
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
                    turn.close()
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
            if not lost.is_set():
                turn.close()
            with STARTING:
                turns -= 1
                busy.pop(thread, None)


def main():
    global codex
    if not TOKEN:
        sys.exit("cx-shim: OPENCLAW_GATEWAY_TOKEN is not set")
    os.makedirs(WORKSPACE, exist_ok=True)
    env = {**{k: v for k, v in os.environ.items() if k not in OURS}, "CODEX_HOME": CODEX_HOME}
    gateway = ThreadingHTTPServer(("0.0.0.0", PORT), Gateway)
    gateway.daemon_threads = True
    stopping = threading.Event()

    def stop(*_):
        stopping.set()
        if codex and codex.proc.poll() is None:
            codex.proc.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    model = ThreadingHTTPServer(("127.0.0.1", MODEL_PORT), Model)
    model.daemon_threads = True
    threading.Thread(target=model.serve_forever, daemon=True).start()
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    threading.Thread(target=reload_when_idle, daemon=True).start()
    wait = 1
    while not stopping.is_set():
        write_config()
        started = time.monotonic()
        codex = Codex(env)
        try:
            codex.start()
        except CodexError as e:
            log("Codex did not start:", e)
            codex.proc.terminate()
        code = codex.proc.wait()
        codex.ready = False
        if stopping.is_set():
            break
        wait = 1 if time.monotonic() - started > 60 else min(wait * 2, 30)
        log(f"Codex exited ({code}); starting it again in {wait} s")
        stopping.wait(wait)
    gateway.shutdown()


if __name__ == "__main__":
    main()
