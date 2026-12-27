#!/usr/bin/env python3
"""Zacto gateway shim for OpenCode (stdlib only), PID 1 of the agent.

Runs `opencode serve` on loopback and speaks Zacto's gateway contract on 18789:

  GET  /ready                 {"ready": true} once OpenCode answers and, for an
                              agent with mandates, its mandates plugin is active
  POST /v1/chat/completions   OpenAI-compatible, streamed or not. `user` names
                              the conversation: one OpenCode session each
  GET  /v1/history            the console's conversation, for the provisioner
  POST /v1/rewind             {"entry"}: back to before that message
  POST /v1/reload             connected apps changed (OC_MCP_FILE)

All but /ready need `Authorization: Bearer $OPENCLAW_GATEWAY_TOKEN`.

OpenCode keeps the conversation, so only the newest message is passed on. A
caller that goes ends the answer: that is how the owner stops one (Zacto's
backend reads an answer to its end when a page is merely closed).
"""
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

HOME = os.environ.get("HOME", "/home/node")
STATE = os.environ.get("OC_STATE_DIR") or os.path.join(HOME, ".opencode-agent")
WORKSPACE = os.path.join(STATE, "workspace")
CONFIG_DIR = os.path.join(HOME, ".config", "opencode")
MCP_FILE = os.environ.get("OC_MCP_FILE") or os.path.join(STATE, "mcp.json")
TOKEN = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")
PORT = int(os.environ.get("OC_SHIM_PORT", "18789"))
OC_PORT = int(os.environ.get("OC_SERVER_PORT", "4096"))
OPENCODE = os.environ.get("OC_BIN", "opencode")
MANDATES = os.environ.get("CLAWUP_TOOL_MANDATES") == "1"
MANDATES_PLUGIN = "ai.zacto.mandates"
CONVERSATION = "clawup-console"
HEARTBEAT = float(os.environ.get("OC_HEARTBEAT_SECONDS", "15"))
MAX_BODY = 8 * 1024 * 1024
HISTORY = 100
PASSWORD = secrets.token_urlsafe(32)
BASIC = "Basic " + base64.b64encode(f"opencode:{PASSWORD}".encode()).decode()
# OpenCode's config names the key's variable, so the key is not written to disk.
KEY_ENV = "OC_API_KEY"


def log(*parts):
    print("oc-shim:", *parts, file=sys.stderr, flush=True)


# ── OpenCode's configuration, written anew at each start and reload ──────────

def mcp_servers():
    try:
        with open(MCP_FILE) as f:
            apps = json.load(f)
    except FileNotFoundError:
        return {}
    servers = {}
    for name, app in apps.items():
        servers[name] = {
            # Called by their own names, not from code, so mandates name them.
            "type": "remote", "url": app["url"], "oauth": False, "codemode": False,
            "headers": app.get("headers") or {},
        }
    return servers


def config():
    model = os.environ.get("OC_MODEL", "")
    provider = os.environ.get("OC_PROVIDER", "")
    base = os.environ.get("OC_BASE_URL", "")
    # Named even when the catalog has it: one newer than the catalog works too.
    entry = {"env": [KEY_ENV], "models": {model: {}}}
    if base:
        # Not in OpenCode's catalog: it can't know the limits, and a session
        # with none is never compacted.
        entry.update({
            "name": "Zacto", "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": base},
            "models": {model: {"name": model, "limit": {"context": 128000, "output": 16000}}},
        })
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": f"{provider}/{model}",
        "providers": {provider: entry},
        "update": "disable",
        "share": "disabled",
        # Its own search waits on providers an agent has no account with; agents
        # search with the app Zacto connects (Exa).
        "websearch": False,
        # Nobody is there to answer a prompt: the container is the boundary, and
        # the agent's mandates decide its tools when it has any.
        "permissions": [
            {"action": "*", "resource": "*", "effect": "allow"},
            {"action": "question", "resource": "*", "effect": "deny"},
        ],
        "mcp": {"servers": mcp_servers()},
    }


def write_config():
    plugins = os.path.join(CONFIG_DIR, "plugins")
    os.makedirs(plugins, exist_ok=True)
    plugin = os.path.join(plugins, "zacto-mandates.js")
    if MANDATES:
        shutil.copyfile(os.path.join(os.path.dirname(os.path.abspath(__file__)), "mandates.js"), plugin)
    elif os.path.exists(plugin):
        os.remove(plugin)
    path = os.path.join(CONFIG_DIR, "opencode.json")
    tmp = path + ".next"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(config(), f, indent=1)
    os.replace(tmp, path)


# ── OpenCode's server ────────────────────────────────────────────────────────

class OpenCodeError(Exception):
    def __init__(self, status, text):
        super().__init__(f"OpenCode answered {status}: {text[:300]}")
        self.status = status


def request(method, path, body=None, timeout=30, stream=False):
    conn = http.client.HTTPConnection("127.0.0.1", OC_PORT, timeout=timeout)
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": BASIC}
    if data is not None:
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, data, headers)
        res = conn.getresponse()
        if stream and res.status == 200:
            return conn, res
        raw = res.read()
    except BaseException:
        conn.close()
        raise
    conn.close()
    if res.status >= 300:
        raise OpenCodeError(res.status, raw.decode("utf-8", "replace"))
    return json.loads(raw) if raw else None


AT = "?location%5Bdirectory%5D=" + quote(WORKSPACE, safe="")


def problem():
    """Why the agent can't work yet; None when it can."""
    try:
        request("GET", "/api/info", timeout=5)
        if MANDATES:
            plugins = request("GET", "/api/plugin" + AT, timeout=10)["data"]
            state = next((p.get("state", {}).get("status") for p in plugins if p.get("id") == MANDATES_PLUGIN), "missing")
            # OpenCode runs every tool unchecked when a plugin fails to load.
            if state != "active":
                return f"the mandates plugin is {state}"
    except (OSError, OpenCodeError, http.client.HTTPException, ValueError, KeyError) as e:
        return f"OpenCode is not ready: {e}"
    return None


def wait_ready(seconds):
    """problem(), given a while to go away: plugins load again after a reload,
    or when OpenCode has let an idle workspace go."""
    end = time.monotonic() + seconds
    while True:
        why = problem()
        if why is None or time.monotonic() >= end:
            return why
        time.sleep(0.2)


# Held while a turn starts and while OpenCode reloads: a reload never happens
# under a turn, whose next tool call could come before the mandates plugin is
# back and so go unasked.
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
                    request("POST", "/api/location/reload", timeout=60)
                    why = wait_ready(30)
                    log("connected apps reloaded" + (f", but {why}" if why else ""))
                    continue
            except (OSError, OpenCodeError, http.client.HTTPException, ValueError, KeyError) as e:
                RELOAD.set()
                log("reload failed, trying again:", e)
        time.sleep(1)


def session_id(conversation):
    name = re.sub(r"[^A-Za-z0-9]", "", conversation)[:48]
    if name != conversation.replace("-", ""):
        name = hashlib.sha256(conversation.encode()).hexdigest()[:32]
    return "ses_" + name


def ensure_session(sid):
    try:
        request("GET", f"/api/session/{sid}")
    except OpenCodeError as e:
        if e.status != 404:
            raise
        # With a title of its own, no model call is spent on naming it.
        request("POST", "/api/session", {"id": sid, "title": "Zacto", "location": {"directory": WORKSPACE}})


def working():
    """Whether anything runs: the conversation, or a sub-agent it started and
    whose report it will go on with."""
    return bool(request("GET", "/api/session/active").get("data"))


ENDS = {"session.execution.succeeded", "session.execution.failed", "session.execution.interrupted"}


class Turn:
    """One message and what the agent says until it is done."""

    def __init__(self, sid, text):
        self.sid = sid
        self.finished = False
        # Listening before asking, so nothing said is missed.
        self.conn, self.events = request("GET", "/api/event", timeout=None, stream=True)
        try:
            self.events.readline()
            request("POST", f"/api/session/{sid}/prompt", {"text": text})
        except BaseException:
            self.conn.close()
            raise

    def __iter__(self):
        """("text", delta) and at last ("end", error or None)."""
        said = None
        while True:
            line = self.events.readline()
            if not line:
                yield "end", "The agent restarted before it finished."
                return
            if not line.startswith(b"data: "):
                continue
            event = json.loads(line[6:])
            data = event.get("data") or {}
            if data.get("sessionID") != self.sid:
                continue
            kind = event.get("type")
            if kind == "session.text.delta":
                part = (data.get("assistantMessageID"), data.get("ordinal"))
                if said is not None and said != part:
                    yield "text", "\n\n"
                said = part
                yield "text", data.get("delta") or ""
            elif kind in ENDS:
                self.finished = True
                error = None
                if kind == "session.execution.failed":
                    error = (data.get("error") or {}).get("message") or "The agent could not answer."
                yield "end", error
                return

    def close(self):
        # From another thread, a close alone leaves the reader waiting.
        try:
            self.conn.sock and self.conn.sock.shutdown(2)
        except OSError:
            pass
        self.conn.close()
        if not self.finished:
            try:
                request("POST", f"/api/session/{self.sid}/interrupt")
            except (OSError, OpenCodeError, http.client.HTTPException) as e:
                log("could not stop the answer:", e)


def history(sid):
    try:
        rows = request("GET", f"/api/session/{sid}/message?order=desc&limit=200")["data"]
    except OpenCodeError as e:
        if e.status == 404:
            return {"items": [], "working": False}
        raise
    items = []
    for m in reversed(rows):
        kind = m.get("type")
        if kind == "user":
            text = m.get("text") or ""
        elif kind == "assistant":
            text = "\n\n".join(c.get("text", "") for c in m.get("content", []) if c.get("type") == "text")
            error = m.get("error") or {}
            if error and error.get("type") != "aborted" and not text.strip():
                text = failure(error.get("message") or "The agent could not answer.")
        else:
            continue
        text = text.strip()
        if not text:
            continue
        item = {"id": m["id"], "role": kind, "text": text[:20000],
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(m["time"]["created"] / 1000))}
        if kind == "user":
            item["entry"] = m["id"]
        elif m.get("finish") == "tool-calls":
            item["step"] = True
        items.append(item)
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
            return self.allowed() and self.guard(lambda: self.answer(200, history(session_id(CONVERSATION))))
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
        except (OSError, OpenCodeError, http.client.HTTPException, ValueError, KeyError) as e:
            log(self.path, "failed:", e)
            self.refuse(502, "opencode_unavailable", str(e)[:300])

    def rewind(self, body):
        entry = body.get("entry")
        if not isinstance(entry, str) or not re.fullmatch(r"msg_[A-Za-z0-9]{1,64}", entry):
            return self.refuse(400, "invalid_request", "entry required")
        sid = session_id(CONVERSATION)
        # Files stay as they are: what the agent did meanwhile is not undone.
        request("POST", f"/api/session/{sid}/revert/stage", {"messageID": entry, "files": False})
        request("POST", f"/api/session/{sid}/revert/commit")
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
        sid = session_id(user if isinstance(user, str) and user.strip() else CONVERSATION)
        global turns
        with STARTING:
            why = wait_ready(15)
            if why:
                return self.refuse(503, "not_ready", why)
            ensure_session(sid)
            turn = Turn(sid, text)
            turns += 1
        base = {"id": "chatcmpl-" + secrets.token_hex(12), "created": int(time.time()), "model": os.environ.get("OC_MODEL", "opencode")}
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
            except (OSError, ValueError, AttributeError, http.client.HTTPException):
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


def main():
    if not TOKEN:
        sys.exit("oc-shim: OPENCLAW_GATEWAY_TOKEN is not set")
    os.makedirs(WORKSPACE, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k != "OPENCLAW_GATEWAY_TOKEN" or MANDATES}
    env.update({
        "OPENCODE_SERVER_PASSWORD": PASSWORD,
        # In the state dir, so the conversation is backed up with the agent.
        "XDG_DATA_HOME": os.path.join(STATE, "data"),
        "XDG_STATE_HOME": os.path.join(STATE, "state"),
    })
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Gateway)
    server.daemon_threads = True
    child = None
    stopping = threading.Event()

    def stop(*_):
        stopping.set()
        if child and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=reload_when_idle, daemon=True).start()
    wait = 1
    while not stopping.is_set():
        write_config()
        started = time.monotonic()
        child = subprocess.Popen([OPENCODE, "serve", "--hostname", "127.0.0.1", "--port", str(OC_PORT)], cwd=WORKSPACE, env=env)
        code = child.wait()
        if stopping.is_set():
            break
        wait = 1 if time.monotonic() - started > 60 else min(wait * 2, 30)
        log(f"OpenCode exited ({code}); starting it again in {wait} s")
        stopping.wait(wait)
    server.shutdown()


if __name__ == "__main__":
    main()
