#!/usr/bin/env python3
"""Zacto gateway shim for DeerFlow, PID 1 of the agent.

Runs DeerFlow's agent (its harness, as a library: no Gateway, website, nginx or
database server) and speaks Zacto's gateway contract on 18789:

  GET  /ready                 {"ready": true} once the agent is built and, for
                              one with mandates, each tool call asks them
  POST /v1/chat/completions   OpenAI-compatible, streamed or not. `user` names
                              the conversation: one DeerFlow thread each
  GET  /v1/history            the console's conversation, for the provisioner
  POST /v1/rewind             {"entry"}: back to before that message
  POST /v1/reload             connected apps changed (mcp.json)

All but /ready need `Authorization: Bearer $OPENCLAW_GATEWAY_TOKEN`.

DeerFlow keeps what the model is given (SQLite) and shortens it as it grows, so
what is shown is kept beside it (chats/). Only the newest message is passed on.
A caller that goes ends the answer, its helpers and its commands: that is how
the owner stops one (Zacto's backend reads an answer to its end when a page is
merely closed).
"""
import os
import sys

# DeerFlow has a Python of its own; the agent's commands get the plain one.
PYTHON = "/opt/deerflow/bin/python3"
if sys.prefix == sys.base_prefix and os.path.exists(PYTHON):
    os.execv(PYTHON, [PYTHON, os.path.abspath(__file__)])

import asyncio
import contextvars
import hashlib
import hmac
import json
import logging
import queue
import re
import secrets
import select
import signal
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.environ.get("HOME", "/home/node")
STATE = os.environ.get("DF_STATE_DIR") or os.path.join(HOME, ".deerflow-agent")
WORKSPACE = os.path.join(STATE, "workspace")
# What DeerFlow's agent knows as /mnt/user-data (the image links it here).
USER_DATA = os.path.join(STATE, "user-data")
DATA = os.path.join(STATE, "deerflow")
CHATS = os.path.join(STATE, "chats")
MCP_FILE = os.path.join(STATE, "mcp.json")
EXTENSIONS_FILE = os.path.join(DATA, "extensions_config.json")
TOKEN = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")
PORT = int(os.environ.get("DF_SHIM_PORT", "18789"))
WINDOW = int(os.environ.get("DF_CONTEXT_WINDOW") or "128000")
MANDATES = os.environ.get("CLAWUP_TOOL_MANDATES") == "1"
CONVERSATION = "clawup-console"
HEARTBEAT = float(os.environ.get("DF_HEARTBEAT_SECONDS", "15"))
MAX_BODY = 8 * 1024 * 1024
HISTORY = 100
HELPERS = 3
# Marks each command with the answer that ran it, so a stop finds it.
MARK = "ZACTO_ANSWER"
answering = contextvars.ContextVar("answering", default="")

os.environ["DEER_FLOW_HOME"] = DATA
os.environ["DEER_FLOW_EXTENSIONS_CONFIG_PATH"] = EXTENSIONS_FILE


def log(*parts):
    print("df-shim:", *parts, file=sys.stderr, flush=True)


# ── DeerFlow's configuration, made anew at each start and held in memory ─────

def config():
    sandbox = "deerflow.sandbox.tools:"
    settings = {
        "log_level": "warning",
        "models": [{
            "name": "model", "display_name": os.environ.get("DF_MODEL", ""),
            "use": "deerflow.models.patched_openai:PatchedChatOpenAI",
            "model": os.environ.get("DF_MODEL", ""), "base_url": os.environ.get("DF_BASE_URL", "").rstrip("/"),
            "api_key": os.environ.get("DF_API_KEY") or "none",
            "request_timeout": 600, "max_retries": 2, "stream_usage": True,
        }],
        "tool_groups": [{"name": n} for n in ("web", "file:read", "file:write", "bash")],
        "tools": [
            # Both without a key. A connected search app is offered beside them.
            {"name": "web_search", "group": "web", "use": "deerflow.community.ddg_search.tools:web_search_tool", "max_results": 5},
            {"name": "web_fetch", "group": "web", "use": "deerflow.community.jina_ai.tools:web_fetch_tool", "timeout": 20},
            {"name": "ls", "group": "file:read", "use": sandbox + "ls_tool"},
            {"name": "read_file", "group": "file:read", "use": sandbox + "read_file_tool"},
            {"name": "glob", "group": "file:read", "use": sandbox + "glob_tool", "max_results": 200},
            {"name": "grep", "group": "file:read", "use": sandbox + "grep_tool", "max_results": 100},
            {"name": "write_file", "group": "file:write", "use": sandbox + "write_file_tool"},
            {"name": "str_replace", "group": "file:write", "use": sandbox + "str_replace_tool"},
            {"name": "bash", "group": "bash", "use": sandbox + "bash_tool"},
        ],
        # The container is the sandbox, so a shell runs in it as it is.
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider", "allow_host_bash": True, "bash_command_timeout": 600},
        "skills": {"path": "/opt/df-skills", "container_path": "/mnt/skills"},
        "database": {"backend": "sqlite", "sqlite_dir": os.path.join(DATA, "data")},
        "subagent_runtime": {"max_running": HELPERS},
        "summarization": {"enabled": True, "trigger": [{"type": "tokens", "value": WINDOW * 7 // 10}],
                          "keep": {"type": "messages", "value": 20}, "trim_tokens_to_summarize": WINDOW // 2},
        # Would call the model beside the conversation, or fetch from the network.
        "memory": {"enabled": False},
        "title": {"enabled": False},
        # Marks like [r1] in what it says, which only DeerFlow's own website explains.
        "verification": {"receipts_enabled": False},
    }
    if MANDATES:
        settings["guardrails"] = {"enabled": True, "fail_closed": True, "provider": {"use": "mandates:Mandates"}}
    return settings


def write_file(path, text):
    tmp = path + ".next"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_apps():
    apps = read_json(MCP_FILE, {})
    write_file(EXTENSIONS_FILE, json.dumps({"mcpServers": {
        name: {"enabled": True, "type": "http", "url": app["url"], "headers": app.get("headers") or {},
               "tool_name_prefix": True, "session_init_timeout": 20}
        for name, app in apps.items()}, "skills": {}}))


# ── The agent ────────────────────────────────────────────────────────────────

class AgentError(Exception):
    pass


class Agent:
    """DeerFlow's lead agent, on an event loop of its own."""

    def __init__(self):
        self.why = "DeerFlow is starting"
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def run(self, coro, timeout=60):
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise AgentError("DeerFlow did not answer in time") from None

    def start(self):
        import deerflow.sandbox.local.local_sandbox as local
        import deerflow.tools.builtins.task_tool as task_tool
        from deerflow.client import DeerFlowClient
        from deerflow.config import paths
        from deerflow.config.app_config import AppConfig, set_app_config

        # Every conversation works in the one workspace the owner sees.
        paths.Paths.sandbox_user_data_dir = lambda self, thread, *, user_id=None: paths.Path(USER_DATA)
        paths.Paths.sandbox_work_dir = lambda self, thread, *, user_id=None: paths.Path(WORKSPACE)
        paths.Paths.sandbox_outputs_dir = lambda self, thread, *, user_id=None: paths.Path(WORKSPACE, "outputs")
        paths.Paths.sandbox_uploads_dir = lambda self, thread, *, user_id=None: paths.Path(WORKSPACE, "uploads")
        environment = local.build_sandbox_env
        local.build_sandbox_env = lambda injected=None: {**environment(injected), MARK: answering.get()}
        # A stopped answer waits for its helpers' end; it looks this often.
        task_tool._SUBAGENT_POLL_INTERVAL_SECONDS = 0.5

        write_apps()
        # Held in memory: a file the agent can write would be read again.
        settings = config()
        # DeerFlow's own loader sets the parts it reads from globals.
        path = os.path.join(DATA, "config.yaml")
        write_file(path, json.dumps({**settings, "models": [{**settings["models"][0], "api_key": "$DF_API_KEY"}]}))
        os.environ.setdefault("DF_API_KEY", "none")
        self.config = AppConfig.from_file(path)
        set_app_config(self.config)
        os.unlink(path)
        self.saver = self.run(self.open_saver())
        self.client = DeerFlowClient(checkpointer=self.saver, subagent_enabled=True, thinking_enabled=False)
        self.build()

    async def open_saver(self):
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        os.makedirs(os.path.join(DATA, "data"), exist_ok=True)
        saver = AsyncSqliteSaver(await aiosqlite.connect(os.path.join(DATA, "data", "conversations.db")))
        await saver.setup()
        return saver

    def setup(self, thread, run="build"):
        """The configuration and context of one run, as DeerFlow's client gives them."""
        from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY
        from deerflow.runtime.checkpoint_mode import inject_checkpoint_mode
        settings = self.client._get_runnable_config(thread, recursion_limit=1000)
        inject_checkpoint_mode(settings, self.client._checkpoint_channel_mode)
        context = {"thread_id": thread, "run_id": run, THREAD_INCARNATION_CONTEXT_KEY: thread, "user_id": "default"}
        return settings, context

    def build(self):
        """Reads the connected apps and makes the agent with their tools."""
        from deerflow.mcp.cache import reset_mcp_tools_cache
        self.why = self.why or "DeerFlow is taking up its apps"
        write_apps()
        reset_mcp_tools_cache()
        self.client.reset_agent()
        settings, context = self.setup("build")
        self.client._ensure_agent(settings, context=context)
        self.why = self.unchecked()

    def unchecked(self):
        """Why tool calls would go unasked, for an agent with mandates."""
        if not MANDATES:
            return None
        from deerflow.agents.middlewares.tool_error_handling_middleware import build_lead_runtime_middlewares, build_subagent_runtime_middlewares
        from deerflow.config.app_config import get_app_config
        from deerflow.guardrails.middleware import GuardrailMiddleware
        for build in (build_lead_runtime_middlewares, build_subagent_runtime_middlewares):
            if not any(isinstance(m, GuardrailMiddleware) and m.fail_closed and getattr(m.provider, "name", "") == "zacto-mandates"
                       for m in build(app_config=get_app_config())):
                return "the mandates check is missing"
        return None

    async def latest(self, thread):
        found = await self.saver.aget_tuple({"configurable": {"thread_id": thread, "checkpoint_ns": ""}})
        return found and found.config["configurable"]["checkpoint_id"]


agent = Agent()


# ── Conversations ────────────────────────────────────────────────────────────

CHATS_LOCK = threading.RLock()


class Chat:
    """What is shown of a conversation, and the DeerFlow thread behind it."""

    def __init__(self, name):
        self.path = os.path.join(CHATS, hashlib.sha256(name.encode()).hexdigest()[:32] + ".json")
        self.kept = read_json(self.path, None) or {"thread": str(uuid.uuid4()), "from": None, "turns": []}

    def save(self):
        with CHATS_LOCK:
            self.kept["turns"] = self.kept["turns"][-HISTORY:]
            write_file(self.path, json.dumps(self.kept))

    def rewind(self, entry):
        turns = self.kept["turns"]
        at = next((i for i, t in enumerate(turns) if t["id"] == entry), None)
        if at is None:
            return False
        # The next message goes on from what the model knew before this one. The
        # files stay as they are: what the agent did meanwhile is not undone.
        self.kept["from"] = turns[at]["before"]
        if not turns[at]["before"]:
            self.kept["thread"] = str(uuid.uuid4())
        self.kept["turns"] = turns[:at]
        self.save()
        return True


chats = {}
busy = {}


def open_chat(name):
    with CHATS_LOCK:
        if name not in chats:
            chats[name] = Chat(name)
        return chats[name]


def stamp(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds or 0))


def failure(message):
    return f"⚠️ {message}"


def history():
    items = []
    with CHATS_LOCK:
        for turn in open_chat(CONVERSATION).kept["turns"]:
            said = [{"id": turn["id"], "role": "user", "text": turn["text"], "at": stamp(turn["at"]), "entry": turn["id"]}]
            texts = [t for t in turn["said"] if t.strip()]
            for n, text in enumerate(texts):
                item = {"id": f"{turn['id']}-{n}", "role": "assistant", "text": text.strip()[:20000], "at": stamp(turn.get("end") or turn["at"])}
                # What it says between tool calls, before its answer.
                if n < len(texts) - 1:
                    item["step"] = True
                said.append(item)
            items += said
    return {"items": items[-HISTORY:], "working": any(not t.stopping for t in list(busy.values()))}


def kill_commands(run):
    """Ends the commands an answer or its helpers started."""
    mark = f"{MARK}={run}".encode()
    found = False
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                if mark in f.read().split(b"\0"):
                    os.kill(int(pid), signal.SIGKILL)
                    found = True
        except OSError:
            pass
    return found


class Turn:
    """One message and what the agent says until it is done."""

    def __init__(self, name, text):
        self.name = name
        self.chat = open_chat(name)
        self.events = queue.Queue()
        self.id = str(uuid.uuid4())
        self.ended = threading.Event()
        self.settled = threading.Event()
        self.stopping = False
        kept = self.chat.kept
        self.before = kept["from"] or agent.run(agent.latest(kept["thread"]))
        self.kept = {"id": self.id, "text": text, "at": time.time(), "before": self.before, "said": []}
        kept["turns"].append(self.kept)
        self.chat.save()
        self.future = asyncio.run_coroutine_threadsafe(self.work(text), agent.loop)

    def say(self, message, text):
        """More of one message; a new message starts after an empty line."""
        if message != self.saying:
            text = text.lstrip()
            if not text:
                return
            if self.kept["said"]:
                self.events.put(("text", "\n\n"))
            self.saying = message
            self.kept["said"].append("")
        self.kept["said"][-1] += text
        self.events.put(("text", text))

    async def work(self, text):
        error = None
        try:
            await self.stream(text)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log("the agent failed:", type(e).__name__, str(e)[:500])
            error = re.sub(r"\s+", " ", str(e))[:300] or type(e).__name__
        if error:
            self.kept["said"].append(failure(error))
        self.kept["end"] = time.time()
        # Once the thread has moved on, the next message follows it.
        try:
            if self.chat.kept["from"] and await agent.latest(self.chat.kept["thread"]) != self.latest:
                self.chat.kept["from"] = None
        except Exception as e:
            log("could not read the thread:", e)
        self.chat.save()
        self.events.put(("end", error))
        self.ended.set()

    async def stream(self, text):
        from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
        from deerflow.trace_context import DEERFLOW_TRACE_METADATA_KEY
        self.saying = None
        answering.set(self.id)
        kept = self.chat.kept
        self.latest = await agent.latest(kept["thread"])
        settings, context = agent.setup(kept["thread"], self.id)
        context[DEERFLOW_TRACE_METADATA_KEY] = self.id
        if kept["from"]:
            settings["configurable"]["checkpoint_id"] = kept["from"]
        sent, seen = {}, None
        extract = agent.client._extract_text
        stream = agent.client._agent.astream(
            {"messages": [HumanMessage(content=text, additional_kwargs={"run_id": self.id})]},
            config=settings, context=context, stream_mode=["values", "messages"])
        try:
            async for mode, chunk in stream:
                if mode == "messages":
                    message = chunk[0]
                    if isinstance(message, AIMessageChunk) and message.id:
                        delta = extract(message.content)
                        if delta:
                            sent[message.id] = sent.get(message.id, "") + delta
                            self.say(message.id, delta)
                    continue
                messages = chunk.get("messages") or []
                if seen is None:
                    seen = {m.id for m in messages}
                for message in messages:
                    if message.id in seen:
                        continue
                    if isinstance(message, AIMessage):
                        # Not streamed (an error DeerFlow words), or added to since.
                        whole, had = extract(message.content), sent.get(message.id, "")
                        if message.additional_kwargs.get("deerflow_error_fallback") and not had:
                            whole = failure(whole)
                        if len(whole) > len(had) and whole.startswith(had):
                            sent[message.id] = whole
                            self.say(message.id, whole[len(had):])
                    elif isinstance(message, ToolMessage) and message.name == "ask_clarification" and message.id not in sent:
                        # Its question to the owner ends the turn as a tool's result.
                        sent[message.id] = extract(message.content)
                        self.say(message.id, sent[message.id])
        finally:
            await stream.aclose()
            from deerflow.sandbox.lease import release_sandbox_execution_lease
            release_sandbox_execution_lease(context)

    def stop(self):
        """Ends the answer, its helpers, and the commands they started. The
        commands end at once; DeerFlow takes some 5 s to settle a helper."""
        self.stopping = True
        self.future.cancel()
        end = time.monotonic() + 30
        while time.monotonic() < end:
            kill_commands(self.id)
            if self.ended.wait(0.3):
                break
        else:
            log("a stopped answer has not ended")
        kill_commands(self.id)


def newest_message(messages):
    for m in reversed(messages if isinstance(messages, list) else []):
        if isinstance(m, dict) and m.get("role") == "user":
            content = m.get("content")
            if isinstance(content, list):
                content = "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
            return content.strip() if isinstance(content, str) else ""
    return ""


# Held while a turn starts and while the apps are reloaded.
STARTING = threading.Lock()
RELOAD = threading.Event()


def reload_when_idle():
    while True:
        RELOAD.wait()
        with STARTING:
            if not busy and agent.why is None:
                # Asked again meanwhile: once more.
                RELOAD.clear()
                try:
                    agent.build()
                    log("connected apps reloaded")
                    continue
                except Exception as e:
                    RELOAD.set()
                    agent.why = None
                    log("reload failed, trying again:", e)
        time.sleep(1)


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
            why = agent.why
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
        except (OSError, AgentError, ValueError, KeyError) as e:
            log(self.path, "failed:", e)
            self.refuse(502, "deerflow_unavailable", str(e)[:300])

    def rewind(self, body):
        entry = body.get("entry")
        if not isinstance(entry, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", entry):
            return self.refuse(400, "invalid_request", "entry required")
        with STARTING:
            if CONVERSATION in busy:
                return self.refuse(409, "busy", "The agent is still working on your last message.")
            if not open_chat(CONVERSATION).rewind(entry):
                return self.refuse(404, "not_found", "no such message")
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
        stopped = busy.get(conversation)
        if stopped and stopped.stopping:
            stopped.settled.wait(20)
        with STARTING:
            if agent.why:
                return self.refuse(503, "not_ready", agent.why)
            if conversation in busy:
                return self.refuse(409, "busy", "The agent is still working on your last message.")
            busy[conversation] = turn = Turn(conversation, text)
        base = {"id": "chatcmpl-" + secrets.token_hex(12), "created": int(time.time()), "model": os.environ.get("DF_MODEL", "deerflow")}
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
                    turn.events.put(("gone", None))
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
            while not lost.is_set():
                kind, value = turn.events.get()
                if kind == "end":
                    value = value and ("\n\n" if said else "") + failure(value)
                if value:
                    said.append(value)
                    if stream:
                        chunk({"content": value})
                if kind == "end":
                    break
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
            if not turn.ended.is_set():
                turn.stop()
            busy.pop(conversation, None)
            turn.settled.set()


def main():
    if not TOKEN:
        sys.exit("df-shim: OPENCLAW_GATEWAY_TOKEN is not set")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for path in (WORKSPACE, os.path.join(WORKSPACE, "outputs"), os.path.join(WORKSPACE, "uploads"), USER_DATA, DATA, CHATS):
        os.makedirs(path, exist_ok=True)
    for name, to in (("workspace", "../workspace"), ("outputs", "../workspace/outputs"), ("uploads", "../workspace/uploads")):
        if not os.path.islink(os.path.join(USER_DATA, name)):
            os.symlink(to, os.path.join(USER_DATA, name))
    os.chdir(WORKSPACE)
    stopping = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stopping.set())
    # Commands whose parent ends are PID 1's to collect.
    gateway = ThreadingHTTPServer(("0.0.0.0", PORT), Gateway)
    gateway.daemon_threads = True
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    began = time.monotonic()
    try:
        agent.start()
    except Exception:
        logging.exception("DeerFlow did not start")
        sys.stderr.flush()
        os._exit(1)
    log(f"DeerFlow is ready after {time.monotonic() - began:.1f} s" if agent.why is None else agent.why)
    threading.Thread(target=reload_when_idle, daemon=True).start()
    stopping.wait()
    for turn in list(busy.values()):
        turn.future.cancel()
        kill_commands(turn.id)
        turn.ended.wait(2)
    os._exit(0)


if __name__ == "__main__":
    main()
