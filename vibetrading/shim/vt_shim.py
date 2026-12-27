#!/usr/bin/env python3
"""Zacto gateway shim for Vibe-Trading (stdlib only), PID 1 of the agent.

Runs Vibe-Trading's API server on loopback, behind a key of its own, and speaks
Zacto's gateway contract on 18789:

  GET  /ready                 {"ready": true} once the server answers and its
                              tool registry asks the mandates
  POST /v1/chat/completions   OpenAI-compatible, streamed or not. `user` names
                              the conversation: one Vibe-Trading session each
  GET  /v1/history            the console's conversation, for the provisioner
  POST /v1/rewind             {"entry"}: back to before that message
  POST /v1/reload             connected apps changed (VT_MCP_FILE)

All but /ready need `Authorization: Bearer $OPENCLAW_GATEWAY_TOKEN`.

The server keeps the conversation, so only the newest message is passed on. A
caller that goes ends the answer: that is how the owner stops one (Zacto's
backend reads an answer to its end when a page is merely closed).
"""
import hmac
import http.client
import json
import os
import re
import secrets
import select
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.environ.get("HOME", "/home/node")
STATE = os.environ.get("VT_STATE_DIR") or os.path.join(HOME, ".vibe-agent")
WORKSPACE = os.path.join(STATE, "workspace")
VENV = "/opt/venv/bin"  # named in full: Zacto starts the agent with a PATH of its own
SERVER_HOME = os.path.join(STATE, "home")  # its ~: all it keeps is in ~/.vibe-trading
DATA = os.path.join(SERVER_HOME, ".vibe-trading")
SESSIONS_FILE = os.path.join(STATE, "sessions.json")
MCP_FILE = os.environ.get("VT_MCP_FILE") or os.path.join(STATE, "mcp.json")
TOKEN = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")
PORT = int(os.environ.get("VT_SHIM_PORT", "18789"))
SERVER_PORT = int(os.environ.get("VT_SERVER_PORT", "18790"))
SERVER_KEY = secrets.token_hex(24)
SOURCE = "/opt/vibe/agent"
CONVERSATION = "clawup-console"
HEARTBEAT = float(os.environ.get("VT_HEARTBEAT_SECONDS", "15"))
MAX_BODY = 8 * 1024 * 1024
HISTORY = 100

INSTRUCTIONS = """This agent researches markets, backtests strategies and trades on paper.
It has no broker connection and cannot place, change or cancel real orders: say so when asked to, and offer a backtest or a paper account instead.
It cannot schedule work for later.
A desk run reports back by itself when it ends: after starting one, say so and end your answer, without checking on it.
Its owner reads it in a chat only: do not give links to desk panels, editors or reports, but the result itself. The files it makes are under the runs folder of its workspace.
"""


def log(*parts):
    print("vt-shim:", *parts, file=sys.stderr, flush=True)


# ── The server's settings, written anew at each start and reload ─────────────

def write_file(path, text):
    tmp = path + ".next"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    os.replace(tmp, path)


def write_config():
    """The connected apps; a session reads them at the start of each turn."""
    try:
        with open(MCP_FILE) as f:
            apps = json.load(f)
    except FileNotFoundError:
        apps = {}
    servers = {name: {"type": "streamableHttp", "url": app["url"], "headers": app.get("headers") or {},
                      "initTimeout": 20, "toolTimeout": 120} for name, app in apps.items()}
    write_file(os.path.join(DATA, "agent.json"), json.dumps({"mcpServers": servers}))


def prepare():
    os.makedirs(DATA, exist_ok=True)
    # What it makes is where the owner looks for it (Files).
    for name in ("runs", "uploads"):
        os.makedirs(os.path.join(WORKSPACE, name), exist_ok=True)
        link = os.path.join(DATA, name)
        if not os.path.lexists(link):
            os.symlink(os.path.relpath(os.path.join(WORKSPACE, name), DATA), link)
    write_file(os.path.join(DATA, "AGENTS.md"), INSTRUCTIONS)
    write_config()


def environment():
    # Of the shim's own only what the server needs; what the owner set for data
    # sources (TUSHARE_TOKEN, FRED_API_KEY, …) goes through.
    env = {k: v for k, v in os.environ.items() if not k.startswith("VT_")}
    env.update({
        "HOME": SERVER_HOME,
        "API_AUTH_KEY": SERVER_KEY,
        "LANGCHAIN_PROVIDER": "openai",
        "LANGCHAIN_MODEL_NAME": os.environ.get("VT_MODEL", ""),
        "OPENAI_API_KEY": os.environ.get("VT_API_KEY", ""),
        "OPENAI_BASE_URL": os.environ.get("VT_BASE_URL", "").rstrip("/"),
        "TIMEOUT_SECONDS": "300",
        # An answer waits for its tools: nothing goes on behind it but a desk run.
        "VIBE_TRADING_BACKGROUND_AFTER_SECONDS": "0",
        # Its result would reach nobody here.
        "VIBE_TRADING_DENY_TOOL_PREFIXES": "scheduled_research",
        "VIBE_TRADING_CHANNELS_AUTO_START": "false",
        "VIBE_TRADING_ENABLE_ADVISORY": "false",
        "VIBE_TRADING_PAPER_AUTO_SETTLE": "true",
    })
    window = os.environ.get("VT_CONTEXT_WINDOW", "")
    if window:
        env["VIBE_TRADING_CONTEXT_WINDOW"] = str(int(window))
    return env


# ── The server ───────────────────────────────────────────────────────────────

class ServerError(Exception):
    pass


proc = None


def request(method, path, body=None, timeout=30):
    """An open answer of the server, and its connection."""
    c = http.client.HTTPConnection("127.0.0.1", SERVER_PORT, timeout=timeout)
    try:
        c.request(method, path, None if body is None else json.dumps(body),
                  {"Authorization": f"Bearer {SERVER_KEY}", "Content-Type": "application/json"})
        return c, c.getresponse()
    except (OSError, http.client.HTTPException) as e:
        c.close()
        raise ServerError("Vibe-Trading is not answering") from e


def call(method, path, body=None, timeout=30, missing=False):
    c, r = request(method, path, body, timeout)
    try:
        raw = r.read()
        if missing and r.status == 404:
            return None
        if r.status >= 400:
            raise ServerError(f"{method} {path.split('?')[0]}: {r.status} {raw[:300].decode(errors='replace')}")
        return json.loads(raw)
    except (OSError, http.client.HTTPException) as e:
        raise ServerError("Vibe-Trading is not answering") from e
    finally:
        c.close()


def problem():
    """Why the agent can't work yet; None when it can."""
    try:
        if call("GET", "/zacto/state", timeout=10).get("mandates") is not True:
            return "the mandates check is missing"
    except (ServerError, ValueError) as e:
        return f"Vibe-Trading is not ready: {e}"
    return None


def wait_ready(seconds):
    end = time.monotonic() + seconds
    while True:
        why = problem()
        if why is None or time.monotonic() >= end:
            return why
        time.sleep(0.2)


# ── Conversations ────────────────────────────────────────────────────────────

SESSIONS = threading.RLock()
STARTING = threading.Lock()  # held while a turn starts
busy = {}


def sessions():
    try:
        with open(SESSIONS_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def remember(conversation, session):
    with SESSIONS:
        write_file(SESSIONS_FILE, json.dumps({**sessions(), conversation: session}))


def open_session(conversation, create=True):
    """The conversation's session; None when it has none."""
    with SESSIONS:
        session = sessions().get(conversation)
        if session and call("GET", f"/sessions/{session}", missing=True):
            return session
        if not create:
            return None
        session = call("POST", "/sessions", {"title": conversation})["session_id"]
        remember(conversation, session)
        return session


def state(session):
    return call("GET", f"/zacto/state?session={session}")


def items_of(session):
    """The newest of the conversation, oldest first."""
    return call("GET", f"/sessions/{session}/thread?limit=500&before=1000000000", timeout=60)["items"]


def unsaid(error, said):
    """Why an answer failed, unless its last words were that."""
    error = error or "The agent could not answer."
    return None if error.split(": ", 1)[-1].strip()[:200] in said else error


class Turn:
    """One message and what the agent says until it is done."""

    def __init__(self, session, text):
        self.session = session
        self.finished = self.closed = False
        # Listening before asking, so nothing said is missed.
        self.connection, self.stream = request("GET", f"/sessions/{session}/events", timeout=150)
        try:
            if self.stream.status != 200:
                raise ServerError(f"the conversation can't be followed ({self.stream.status})")
            sent = call("POST", f"/sessions/{session}/messages", {"content": text}, timeout=60)
            if sent.get("status") == "queued":
                call("DELETE", f"/sessions/{session}/pending-inputs/{sent['input_id']}", missing=True)
                raise Busy()
            self.id = sent["attempt_id"]
        except BaseException:
            self.connection.close()
            raise

    def events(self):
        data = []
        while line := self.stream.readline():
            line = line.rstrip(b"\r\n")
            if line.startswith(b"data:"):
                data.append(line[5:].strip())
            elif not line and data:
                try:
                    yield json.loads(b"\n".join(data))
                except ValueError:
                    pass
                data = []

    def __iter__(self):
        """("text", delta) and at last ("end", error or None)."""
        said, heard, held, full = None, set(), "", ""
        try:
            for event in self.events():
                if event.get("turn_id") != self.id:
                    continue
                item, live = event.get("item") or {}, event.get("live_id")
                if event.get("kind") == "text.delta":
                    text = event.get("delta") or ""
                elif event.get("kind") == "item.completed" and item.get("type") == "assistant" and live not in heard:
                    text = item.get("content") or ""  # said at once
                elif event.get("kind") == "item.completed" and item.get("type") == "turn_end":
                    self.finished = True
                    error = None
                    if item.get("status") in ("failed", "interrupted"):
                        error = unsaid(item.get("error"), full)
                    yield "end", error
                    return
                else:
                    continue
                if live != said:
                    # Some models open with empty lines, or say nothing else.
                    text, held = text.lstrip(), ""
                    if text and said is not None:
                        text = "\n\n" + text
                    if text:
                        said = live
                if text:
                    heard.add(live)
                    # Empty lines at an end are held back until more follows.
                    text = held + text
                    held = text[len(text.rstrip()):]
                    full += text
                    if text := text.rstrip():
                        yield "text", text
        except (OSError, http.client.HTTPException, ValueError):
            pass
        if not self.closed:
            self.finished = True
            yield "end", "The agent restarted before it finished."

    def stop(self):
        """Ends the turn, its helpers and desk runs, and the scripts they run."""
        try:
            call("POST", f"/sessions/{self.session}/cancel")
            end = time.monotonic() + 10
            while time.monotonic() < end and state(self.session)["turn"]:
                time.sleep(0.2)
            runs = {i.get("run_dir") for i in items_of(self.session) if i["turn_id"] == self.id and i["type"] == "turn_end"}
        except (ServerError, KeyError) as e:
            return log("could not stop the answer:", e)
        # The server lets a script it started run to its end.
        for run in filter(None, runs):
            kill_scripts(run)

    def close(self):
        self.closed = True
        if not self.finished:
            self.stop()
        try:
            self.connection.sock and self.connection.sock.shutdown(2)
        except OSError:
            pass


def kill_scripts(run_dir):
    names = {run_dir.encode(), os.path.realpath(run_dir).encode()}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                line = f.read()
            if int(pid) not in (os.getpid(), proc.pid) and any(n in line for n in names):
                os.kill(int(pid), signal.SIGKILL)
        except (OSError, ValueError):
            pass


class Busy(Exception):
    pass


def stamp(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds or 0))


def history():
    session = open_session(CONVERSATION, create=False)
    if not session:
        return {"items": [], "working": False}
    behind = {}  # turns nobody asked for: a desk run's result
    items = []
    for item in items_of(session):
        kind, turn, at = item["type"], item["turn_id"], stamp(item.get("ts"))
        ident = f"{turn}-{item['seq']}"
        if kind == "turn_start":
            behind[turn] = item.get("origin") == "background"
        elif kind == "user" and not behind.get(turn):
            text = item.get("content")
            items.append({"id": ident, "role": "user", "text": text if isinstance(text, str) else "", "at": at, "entry": turn})
        elif kind == "assistant":
            items.append({"id": ident, "role": "assistant", "text": item.get("content") or "", "at": at})
        elif kind == "turn_end" and item.get("status") in ("failed", "interrupted"):
            error = unsaid(item.get("error"), items[-1]["text"] if items and items[-1]["role"] == "assistant" else "")
            if error:
                items.append({"id": ident, "role": "assistant", "text": failure(error), "at": at})
    items = [{**i, "text": i["text"].strip()[:20000]} for i in items if i["text"].strip()]
    # What it says between tool calls, before its answer.
    for item, following in zip(items, items[1:]):
        if item["role"] == following["role"] == "assistant" and item["id"].split("-")[0] == following["id"].split("-")[0]:
            item["step"] = True
    doing = state(session)
    return {"items": items[-HISTORY:], "working": bool(doing["turn"] or doing["background"])}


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
        except (OSError, ServerError, ValueError, KeyError) as e:
            log(self.path, "failed:", e)
            self.refuse(502, "agent_unavailable", str(e)[:300])

    def rewind(self, body):
        entry = body.get("entry")
        if not isinstance(entry, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", entry):
            return self.refuse(400, "invalid_request", "entry required")
        with STARTING:
            session = open_session(CONVERSATION, create=False)
            if not session:
                return self.refuse(404, "not_found", "no conversation yet")
            doing = state(session)
            if doing["turn"] or doing["background"]:
                return self.refuse(409, "busy", "The agent is still working on your last message.")
            turns = list(dict.fromkeys(i["turn_id"] for i in items_of(session)))
            if entry not in turns:
                return self.refuse(404, "not_found", "no such message")
            # Files and paper trades stay as they are: what was done is not undone.
            at = turns.index(entry)
            if at:
                kept = call("POST", f"/sessions/{session}/fork", {"turn_id": turns[at - 1], "title": CONVERSATION}, timeout=60)["session_id"]
            else:
                kept = call("POST", "/sessions", {"title": CONVERSATION})["session_id"]
            remember(CONVERSATION, kept)
            call("DELETE", f"/sessions/{session}", missing=True)
        self.answer(200, {"status": "rewound"})

    def reload(self, _body):
        # A turn under way keeps the apps it began with.
        write_config()
        self.answer(200, {"status": "reloaded"})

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
            session = open_session(conversation)
            try:
                # The server would take it as more input for the turn under way.
                if session in busy or state(session)["turn"]:
                    raise Busy
                busy[session] = turn = Turn(session, text)
            except Busy:
                return self.refuse(409, "busy", "The agent is still working on your last message.")
        base = {"id": "chatcmpl-" + secrets.token_hex(12), "created": int(time.time()), "model": os.environ.get("VT_MODEL", "vibetrading")}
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
            busy.pop(session, None)


def main():
    global proc
    if not TOKEN:
        sys.exit("vt-shim: OPENCLAW_GATEWAY_TOKEN is not set")
    gateway = ThreadingHTTPServer(("0.0.0.0", PORT), Gateway)
    gateway.daemon_threads = True
    stopping = threading.Event()

    def stop(*_):
        stopping.set()
        if proc and proc.poll() is None:
            proc.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    wait = 1
    while not stopping.is_set():
        prepare()
        started = time.monotonic()
        proc = subprocess.Popen([VENV + "/python", "-m", "uvicorn", "api_server:app", "--host", "127.0.0.1", "--port", str(SERVER_PORT),
                                 "--no-access-log", "--timeout-graceful-shutdown", "3"], cwd=SOURCE,
                                env={**environment(), "PATH": VENV + ":" + os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")})
        try:
            code = proc.wait()
        finally:
            reap()
        if stopping.is_set():
            break
        wait = 1 if time.monotonic() - started > 60 else min(wait * 2, 30)
        log(f"Vibe-Trading exited ({code}); starting it again in {wait} s")
        stopping.wait(wait)
    gateway.shutdown()


def reap():
    """What the server left behind is a child of this process, PID 1."""
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass


if __name__ == "__main__":
    main()
