#!/usr/bin/env python3
"""Zacto gateway shim for TradingAgents.

Adapts Zacto's runtime gateway contract to the TradingAgents CLI:

  * listens on :18789 (the port the provisioner hardcodes for every runtime)
  * GET  /ready                  -> {"ready": true}
  * POST /v1/chat/completions    -> OpenAI-compatible, Bearer-authenticated
  * GET  /v1/ta/status           -> machine-readable run status (same auth)
  * a chat request with a `panel` object and no messages is the owner's
    panel in the Zacto console (Zacto's design/agent-panel.md): the wallet
    on Hyperliquid and what the agent does there under its mandates, read
    only. It is answered with panel JSON, also while an analysis runs.

Design rules:

1. **Single-flight, decoupled from connections.** One analysis per bot at a
   time. The runner is a daemon thread + subprocess; if the SSE client (or
   the backend's 120s idle timeout) drops the connection, the analysis keeps
   running and the next chat turn picks up progress or the result.
2. **Drive the documented non-interactive CLI**, not the Python API:
   `tradingagents --ticker T --date D --save --no-show --no-html`.  Config is
   passed through the documented TRADINGAGENTS_* environment variables only,
   so the shim survives upstream Python-API churn.
3. **Stdlib only.**  The image already carries TradingAgents' heavy
   dependency tree; the shim adds nothing to it.  Trading runs in
   hl_trade.py, in its own venv with the Hyperliquid SDK, signed by the
   agent's Zacto wallet, and is planned by ta_plan.py, in TradingAgents'
   venv with the analysis's model; the mandates bound to the agent decide
   every step.

Configuration arrives as TA_* env vars exported by the provisioner's
bootstrap script (see runtime-provisioner/scripts.go, buildTradingAgentsBootstrap).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------------------
# Config from the environment (injected by the provisioner bootstrap)
# ---------------------------------------------------------------------------

GATEWAY_PORT = int(os.environ.get("GATEWAY_PORT", "18789"))
GATEWAY_TOKEN = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")

# Data root (memory log, checkpoints, reports).  The provisioner points
# TA_STATE_DIR at the bot's state dir (same path the OSS backup/restore
# scripts tar), falling back to $HOME/.tradingagents for standalone runs.
DATA_ROOT = os.environ.get("TA_STATE_DIR") or os.path.join(
    os.environ.get("HOME", "/root"), ".tradingagents"
)

HEARTBEAT_SECONDS = float(os.environ.get("TA_SHIM_HEARTBEAT_SECONDS", "30"))
REPORT_MAX_CHARS = int(os.environ.get("TA_SHIM_REPORT_MAX_CHARS", "4000"))
REPORT_TAIL_CHARS = int(os.environ.get("TA_SHIM_REPORT_TAIL_CHARS", "3000"))
LOG_TAIL_LINES = 200
MODEL_LABEL = "tradingagents-shim"

# Acting on Hyperliquid (hl_trade.py, planned by ta_plan.py), under the
# agent's mandates (hl_trade.trading_plan).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hl_trade  # noqa: E402  (stdlib at import; the SDK runs in HL_PYTHON)

HL_PYTHON = os.environ.get("TA_HL_PYTHON", "/opt/hl/bin/python")
# TradingAgents' own Python, which plans with the analysis's model (ta_plan.py).
TA_PYTHON = os.environ.get("TA_PYTHON", "/opt/venv/bin/python")
SHIM_DIR = os.path.dirname(os.path.abspath(__file__))
TRADE_TIMEOUT_SECONDS = 120
PLAN_TIMEOUT_SECONDS = 300
TRADE_WAIT_SECONDS = 600  # a streamed reply waits this long for a plan's steps
TRADE_REPLY_SECONDS = 90  # a reply that is not streamed: under the backend's 120 s

# The conversation is kept in the agent ($TA_STATE_DIR/history.json, the last
# HISTORY_KEEP messages): what was asked, in the console or a chat app, what
# was answered, and a result nobody was there to read (the console closed, a
# reply that returned before the plan was done), marked `unasked`. The console
# asks for it with a panel request `{"history": {"after": id}}` and shows it
# as the agent's chat; Zacto keeps none of it and the agent posts nothing.
HISTORY_KEEP = 200
HISTORY_SENT = 100
HISTORY_MAX_CHARS = 20000
# How long a finished result waits for a reply still sending it, before it is
# kept as an unasked message instead. A waiting reply sends it within a second of the end.
NOTICE_GRACE_SECONDS = float(os.environ.get("TA_SHIM_NOTICE_GRACE_SECONDS", "15"))

# Chat channels (Telegram, Feishu, ...): channel-gateway, embedded in the image
# at /opt/channels (github.com/AttestX/channel-gateway). The shim starts it
# beside itself; it stays idle until the platform writes a chat app's
# credentials into $CHANNEL_GATEWAY_HOME/.env, then forwards each allowed
# user's message to this shim's /v1/chat/completions. Its directory sits in the
# state dir, so paired users and chat history are backed up with the agent.
CHANNEL_GATEWAY_BIN = os.environ.get("TA_CHANNEL_GATEWAY_BIN", "/opt/channels/bin/channel-gateway")
CHANNEL_GATEWAY_HOME = os.environ.get("CHANNEL_GATEWAY_HOME") or os.path.join(DATA_ROOT, "channels")
CHANNEL_GATEWAY_STOP_SECONDS = 25
# The gateway names the chat on every request; the console never sends it.
CHANNEL_SESSION_HEADER = "X-Hermes-Session-Id"


def ta_config() -> dict:
    """Read the TA_* bootstrap vars.

    Deliberately read at call time (not import time): the provisioner's
    bootstrap exports them before exec'ing the shim, but reading lazily
    keeps the module importable in unit tests and resilient to env being
    settled a moment late.
    """
    return {
        "mode": os.environ.get("TA_MODE", "native"),  # native | compatible
        "llm_provider": os.environ.get("TA_LLM_PROVIDER", ""),
        "quick_model": os.environ.get("TA_QUICK_MODEL", ""),
        "deep_model": os.environ.get("TA_DEEP_MODEL", ""),
        "backend_url": os.environ.get("TA_BACKEND_URL", ""),
        "api_key": os.environ.get("TA_API_KEY_RAW", ""),
        "output_language": os.environ.get("TA_OUTPUT_LANGUAGE", ""),
        "max_debate_rounds": os.environ.get("TA_MAX_DEBATE_ROUNDS", ""),
        "max_risk_rounds": os.environ.get("TA_MAX_RISK_ROUNDS", ""),
        "analysts": os.environ.get("TA_ANALYSTS", ""),
        "bin": _resolve_ta_bin(),
    }


def _resolve_ta_bin() -> str:
    """Locate the TradingAgents CLI.

    Prefer the absolute venv path: the container is started via a login
    shell (`sh -lc`), and /etc/profile resets PATH before our bootstrap's
    re-export runs in some environments — a bare-name execve would then
    ENOENT (and the CLI's shebang points at /opt/venv/bin/python, so the
    absolute path also pins the interpreter).  TA_BIN env overrides for
    tests.
    """
    override = os.environ.get("TA_BIN", "").strip()
    if override:
        return override
    preferred = "/opt/venv/bin/tradingagents"
    if os.path.isfile(preferred) and os.access(preferred, os.X_OK):
        return preferred
    return "tradingagents"

log_lock = threading.Lock()


def _log(msg: str) -> None:
    with log_lock:
        print(f"[ta-shim] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Request parsing (ticker + date)
# ---------------------------------------------------------------------------

STOPWORDS = {
    "ANALYZE", "ANALYSIS", "STOCK", "MARKET", "TRADING", "TRADE", "REPORT",
    "PLEASE", "WANT", "NEED", "GIVE", "SHOW", "WHAT", "WHICH", "WHEN", "HOW",
    "RUN", "START", "THE", "A", "AN", "USD", "CNY", "HOLD", "BUY", "SELL",
    "TODAY", "YESTERDAY", "DATE", "TIME", "CHECK", "HELP", "STATUS", "ME",
    "OK", "AND", "FOR", "WITH", "THIS", "THAT", "IT", "IS", "BE", "GO", "I", "MY",
}

# Token edges are ASCII letters and digits only, never \b: in Python's
# Unicode regexes a CJK character is a word character, so "交易BTC吗" has no
# \b around BTC and a Chinese question would name no ticker.
_L = r"(?<![A-Za-z0-9])"
_R = r"(?![A-Za-z0-9])"
EXPLICIT_TICKER_RE = re.compile(
    r"(?:ticker|symbol|代码|股票代码|股票)\s*[:：=]?\s*([A-Za-z][A-Za-z0-9.\-]{0,15})" + _R,
    re.I,
)
EXPLICIT_DATE_RE = re.compile(
    r"(?:date|日期|交易日)\s*[:：=]?\s*(\d{4})-(\d{1,2})-(\d{1,2})", re.I
)
BARE_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")
# Exchange-suffixed tickers are unambiguous, so the base may be long
# (India name-based NSE/BSE tickers: RELIANCE.NS, TATAMOTORS.NS).
SUFFIXED_TICKER_RE = re.compile(
    _L + r"(?:[A-Z0-9]{1,12}\.(?:HK|SS|SZ|NS|BO|TO|AX|L|T)|(?i:[A-Z]{2,5}-USD))" + _R
)
# Bare all-caps tokens: classic 1-5 char US/EU/JP style (AAPL, SPY, AZN).
# Longer bare tokens are NOT guessed — use the explicit form instead.
BARE_TICKER_RE = re.compile(_L + r"[A-Z]{1,5}" + _R)
# Coins named on their own (BTC, btc, 比特币) mean the coin in dollars, the
# ticker Yahoo Finance quotes it under (BTC-USD): bare BTC is not a stock, and
# only a -USD ticker can be traded on Hyperliquid.
CRYPTO_COINS = ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "ADA", "AVAX", "LINK", "LTC", "DOT", "TRX")
CRYPTO_NAMES = {
    "比特币": "BTC", "以太坊": "ETH", "以太币": "ETH", "狗狗币": "DOGE",
    "瑞波币": "XRP", "莱特币": "LTC", "币安币": "BNB",
    "bitcoin": "BTC", "ethereum": "ETH", "solana": "SOL", "dogecoin": "DOGE",
}
COIN_RE = re.compile(
    _L + "(" + "|".join(CRYPTO_COINS) + ")" + _R + "|" + "|".join(CRYPTO_NAMES), re.I
)


def _in_dollars(ticker: str) -> str:
    """A bare coin (BTC) as the ticker it is analysed and traded under (BTC-USD)."""
    return f"{ticker}-USD" if ticker.upper() in CRYPTO_COINS else ticker
DECISION_MARKER_RE = re.compile(r"^\s*[-*]?\s*(?:Final\s+Decision|Decision|Rating):\s*(.+?)\s*$", re.M | re.I)


def parse_request(text: str) -> dict | None:
    """Extract {ticker, date} from a chat message, or None when undecipherable."""
    text = text or ""
    ticker: str | None = None
    date: str | None = None

    m = EXPLICIT_TICKER_RE.search(text)
    if m:
        ticker = _in_dollars(m.group(1).upper().strip("."))
    else:
        # Exchange-suffixed first (unambiguous, any base length), then
        # conservative bare 1-5 char tokens with a stopword filter, then a
        # coin named in any case or by name (btc, 比特币).
        m = SUFFIXED_TICKER_RE.search(text)
        if m:
            ticker = m.group(0).upper()
        else:
            for cand in BARE_TICKER_RE.findall(text):
                if cand in STOPWORDS:
                    continue
                ticker = _in_dollars(cand)
                break
            if ticker is None:
                m = COIN_RE.search(text)
                if m:
                    coin = m.group(1) or CRYPTO_NAMES[m.group(0).lower()]
                    ticker = f"{coin.upper()}-USD"

    m = EXPLICIT_DATE_RE.search(text) or BARE_DATE_RE.search(text)
    if m:
        date = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    else:
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    if not ticker or len(ticker) > 16:
        return None
    return {"ticker": ticker, "date": date}


# "re-run it" style intent — overrides the cached-result shortcut below.
REANALYZE_RE = re.compile(
    r"\b(re-?run|re-?analyze|reanalysis|refresh|again)\b|重新|再来|再(跑|分析|来)", re.I
)


def _explicit_date_in(text: str) -> str | None:
    m = EXPLICIT_DATE_RE.search(text) or BARE_DATE_RE.search(text)
    if not m:
        return None
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def resolve_turn(text: str, parsed: dict | None, current: "Run | None") -> tuple:
    """Decide what a chat turn does (pure function; testable without HTTP).

    Returns (action, target).  action is one of:
      "help"   — nothing to do: no ticker and no run to report on
      "status" — a run is in flight; report its progress
      "result" — show the finished run's result (or its error)
      "start"  — start a new run
    target is the {ticker, date} to start (only for "start"): the parsed one,
    or the previous run's when a bare re-run command ("re-run", "again",
    "重新分析") names no ticker.  None otherwise.

    Follow-up policy (review finding: "show the report for NVDA" must NOT
    burn another run): after a finished run, a message naming the same
    ticker without an explicit *different* date returns the cached result;
    an explicit different date or a re-run intent starts a fresh analysis.
    """
    if current is None:
        return ("help", None) if parsed is None else ("start", parsed)
    if current.status == "running":
        return "status", None
    reanalyze = bool(REANALYZE_RE.search(text))
    if parsed is None:
        if reanalyze:
            # Bare "re-run" / "again" / "重新分析" — re-run the last
            # ticker/date instead of replaying the stale result.
            return "start", {"ticker": current.ticker, "date": current.date}
        return "result", None
    if parsed["ticker"].lower() != current.ticker.lower():
        return "start", parsed
    if reanalyze:
        return "start", parsed
    explicit = _explicit_date_in(text)
    if explicit is not None and explicit != current.date:
        return "start", parsed
    return "result", None


def last_user_text(messages) -> str:
    for msg in reversed(messages or []):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                p.get("text", "")
                for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            ]
            if parts:
                return "\n".join(parts)
    return ""


HELP_TEXT = (
    "Please tell me which ticker and date to analyze, e.g.:\n"
    "  • Analyze NVDA on 2026-11-20\n"
    "  • ticker: 600519.SS  date: 2026-11-19\n"
    "  • How is BTC-USD doing today?\n"
    "Any market Yahoo Finance covers works (US, HK .HK, A-shares .SS/.SZ, crypto -USD, …); "
    "a coin on its own (BTC, 比特币) means it in dollars (BTC-USD).\n"
    "An analysis runs the full multi-agent pipeline (analyst team → bull/bear debate → "
    "trader → risk team → portfolio manager) and typically takes 10-40 minutes. "
    "You can ask me for progress at any time.\n"
    "After a run finishes, asking about the same ticker returns its saved result — "
    "to run it again, name an explicit date or say 're-run'.\n"
    "With mandates bound, the agent acts on Hyperliquid after an analysis, as its model plans and "
    "the mandates allow; or tell it what to do: 'trade short 0.01 BTC at 3x with a stop at 100000' "
    "or 'trade send 5 USDC to 0x…' to take money out ('trade status' shows how it went). "
    "'wallet' shows this agent's wallet and its mandates."
)


# ---------------------------------------------------------------------------
# Run lifecycle (single-flight)
# ---------------------------------------------------------------------------


class Run:
    __slots__ = (
        "ticker", "date", "started_at", "finished_at", "status",
        "proc", "log", "error", "decision", "report_path", "report_head",
        "report_tail", "workspace_path", "trade", "listeners", "delivered",
    )

    def __init__(self, ticker: str, date: str) -> None:
        self.ticker = ticker
        self.date = date
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.status = "running"  # running | done | error
        self.proc: subprocess.Popen | None = None
        self.log: deque = deque(maxlen=LOG_TAIL_LINES)
        self.error: str | None = None
        self.decision: str | None = None
        self.report_path: str | None = None
        self.report_head: str | None = None
        self.report_tail: str | None = None
        self.workspace_path: str | None = None
        self.trade: "TradeJob | str | None" = None
        self.listeners = 0  # replies waiting to send its result (_attach)
        self.delivered = False  # its result reached the owner

    def elapsed(self) -> str:
        end = self.finished_at or time.time()
        s = int(end - self.started_at)
        return f"{s // 60:02d}:{s % 60:02d}"

    def status_text(self) -> str:
        stage = run_stage(self)
        now = f" Now: {stage}." if stage else ""
        return f"{self.ticker} {self.date} analysis in progress, running for {self.elapsed()}.{now}"


# The pipeline's agents, as TradingAgents names them in its output, in the
# order they run. The last one its log names is where a run is now.
STAGES = (
    "Market Analyst", "Social Media Analyst", "Social Analyst", "News Analyst",
    "Fundamentals Analyst", "Bull Researcher", "Bear Researcher", "Research Manager",
    "Trader", "Aggressive Analyst", "Risky Analyst", "Conservative Analyst",
    "Safe Analyst", "Neutral Analyst", "Risk Judge", "Portfolio Manager",
)
_STAGE_RE = re.compile("|".join(re.escape(s) for s in sorted(STAGES, key=len, reverse=True)), re.I)


def run_stage(run: "Run") -> str | None:
    """The pipeline agent a running analysis is at, from its log; None when
    the log names none yet (or the run is over)."""
    if run.status != "running":
        return None
    with log_lock:
        lines = list(run.log)[-LOG_TAIL_LINES:]
    for line in reversed(lines):
        found = _STAGE_RE.findall(line)
        if found:
            name = found[-1].lower()
            return next(s for s in STAGES if s.lower() == name)
    return None


class RunSlot:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.run: Run | None = None

    def with_lock(self):
        return self._lock

    def get(self) -> Run | None:
        with self._lock:
            return self.run

    def claim(self, ticker: str, date: str) -> tuple[Run, bool]:
        """Return (run, started_now). Refuses while a run is in flight."""
        with self._lock:
            if self.run is not None and self.run.status == "running":
                return self.run, False
            run = Run(ticker, date)
            self.run = run
            return run, True


SLOT = RunSlot()


def build_cli_env() -> dict:
    """Translate TA_* bootstrap vars into the documented TRADINGAGENTS_* env.

    The CLI refuses to start without a terminal unless EVERY setup question
    is answered (cli/selections.py unattended_gaps): language, both round
    counts, provider, and at least one model.  Defaults are applied here so
    the shim is self-sufficient; TA_* bootstrap vars override them.
    """
    cfg = ta_config()
    env = dict(os.environ)
    env["TRADINGAGENTS_IN_DOCKER"] = "1"
    env["TRADINGAGENTS_NO_UPDATE_CHECK"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("SEC_EDGAR_USER_AGENT", "Zacto platform (managed TradingAgents runtime)")

    if cfg["mode"] == "compatible":
        env["TRADINGAGENTS_LLM_PROVIDER"] = "openai_compatible"
        if cfg["backend_url"]:
            env["TRADINGAGENTS_LLM_BACKEND_URL"] = cfg["backend_url"]
        if cfg["api_key"]:
            env["OPENAI_COMPATIBLE_API_KEY"] = cfg["api_key"]
        else:
            env.pop("OPENAI_COMPATIBLE_API_KEY", None)
    else:
        # Native provider: TradingAgents reads the provider's own standard
        # key env (ANTHROPIC_API_KEY, OPENAI_API_KEY, …), which the backend
        # already injects into the container env.
        env["TRADINGAGENTS_LLM_PROVIDER"] = cfg["llm_provider"]
        # Zacto names the Google key GEMINI_API_KEY, but TradingAgents'
        # native "google" provider reads GOOGLE_API_KEY — alias it.
        if (
            cfg["llm_provider"] == "google"
            and not env.get("GOOGLE_API_KEY")
            and env.get("GEMINI_API_KEY")
        ):
            env["GOOGLE_API_KEY"] = env["GEMINI_API_KEY"]

    if cfg["quick_model"]:
        env["TRADINGAGENTS_QUICK_THINK_LLM"] = cfg["quick_model"]
    if cfg["deep_model"]:
        env["TRADINGAGENTS_DEEP_THINK_LLM"] = cfg["deep_model"]
    env["TRADINGAGENTS_OUTPUT_LANGUAGE"] = cfg["output_language"] or "English"
    env["TRADINGAGENTS_MAX_DEBATE_ROUNDS"] = cfg["max_debate_rounds"] or "1"
    env["TRADINGAGENTS_MAX_RISK_ROUNDS"] = cfg["max_risk_rounds"] or "1"
    # Point the CLI's data root (hardwired to $HOME/.tradingagents upstream)
    # at the shim's state dir, whatever its layout — see _cli_home.
    env["HOME"] = _cli_home()
    return env


# Crypto asset types have no fundamentals (no filings); the CLI rejects the
# rest-of-the-set default for them.  Suffixes per upstream cli/prompts.py.
CRYPTO_SUFFIXES = ("-USD", "-USDT", "-USDC", "-BTC", "-ETH")


def _cli_home() -> str:
    """A HOME whose ~/.tradingagents IS the shim's DATA_ROOT.

    Upstream computes its whole data root from Path.home() at import time —
    results_dir, data_cache_dir and memory_log_path all under
    $HOME/.tradingagents — and exposes no single env override for the root.
    When DATA_ROOT already sits at $HOME/.tradingagents nothing is needed;
    otherwise build a tiny bridge home containing a symlink so results,
    checkpoints and the memory log land inside the backed-up state dir for
    ANY deploy account (default, root, custom) instead of silently escaping
    it.
    """
    home = os.environ.get("HOME", "")
    d = os.path.realpath(DATA_ROOT)
    if home and os.path.realpath(os.path.join(home, ".tradingagents")) == d:
        return home
    bridge = os.path.join(DATA_ROOT, ".clawup-home")
    link = os.path.join(bridge, ".tradingagents")
    os.makedirs(bridge, exist_ok=True)
    if not os.path.islink(link):
        try:
            os.symlink(d, link)
        except FileExistsError:
            pass  # someone already put a real dir there; leave it be
    return bridge


def default_analysts(ticker: str) -> str:
    """The 'all the asset type allows' --analysts default, per ticker."""
    if ticker.upper().endswith(CRYPTO_SUFFIXES):
        return "market,sentiment,news"
    return "market,sentiment,news,fundamentals"


def _pump(run: Run, proc: subprocess.Popen) -> None:
    assert proc.stdout is not None
    for line in proc.stdout:
        with log_lock:
            run.log.append(line.rstrip("\n"))
    rc = proc.wait()
    tail = "\n".join(list(run.log)[-40:])
    if rc == 0:
        # Collect the results BEFORE publishing "done": other handler
        # threads read run.status concurrently, and a momentary
        # done-without-report state is exactly what makes the SSE reply
        # say "analysis complete" with no result attached.
        _collect_report(run)
        _mirror_reports_to_workspace(run)
        _extract_decision(run)
        job, started = TRADES.start(f"analysis {run.ticker} {run.date}", run=run)
        run.trade = job if started else "not traded: another plan is still running (send 'trade status')"
        run.status = "done"
        _log(f"run {run.ticker} {run.date} finished ok (report={run.report_path})")
    else:
        run.error = (
            f"TradingAgents CLI exited with code {rc}.\n"
            f"--- last {min(40, len(list(run.log)))} lines ---\n{tail}"
        )
        run.status = "error"
        _log(f"run {run.ticker} {run.date} failed rc={rc}")
    run.finished_at = time.time()
    # The result, with what it did on Hyperliquid, once its plan is done.
    _deliver_unread(run, lambda: _result_text(run), ready=lambda: _run_ready(run))


def _run_ready(run: Run) -> bool:
    """Its result is whole: the run is over, and so is the plan it made."""
    return run.status != "running" and (not isinstance(run.trade, TradeJob) or run.trade.status == "done")


# ---------------------------------------------------------------------------
# Results nobody was there to read: posted to the agent's chat in the console
# ---------------------------------------------------------------------------

_deliver_lock = threading.Lock()


def _attach(obj) -> None:
    """A reply is waiting to send `obj`'s result (a Run or a TradeJob)."""
    with _deliver_lock:
        obj.listeners += 1


def _detach(obj) -> None:
    with _deliver_lock:
        obj.listeners -= 1


_history_lock = threading.Lock()


def _history_file() -> str:
    return os.path.join(DATA_ROOT, "history.json")


def _history_read() -> list:
    try:
        with open(_history_file(), encoding="utf-8") as f:
            items = json.load(f)
        return [i for i in items if isinstance(i, dict) and isinstance(i.get("id"), str)]
    except (OSError, ValueError):
        return []


def history_add(role: str, text: str, unasked: bool = False, channel: bool = False) -> None:
    """Keeps one message of the conversation. `unasked`: a result nobody was
    there to read. `channel`: said in a chat app, not the console."""
    text = (text or "").strip()
    if not text:
        return
    with _history_lock:
        items = _history_read()
        last = items[-1]["id"] if items else "m0"
        try:
            seq = int(last.lstrip("m")) + 1
        except ValueError:
            seq = len(items) + 1
        item = {"id": f"m{seq}", "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "role": role, "text": text[:HISTORY_MAX_CHARS]}
        if unasked:
            item["unasked"] = True
        if channel:
            item["via"] = "channel"
        items = (items + [item])[-HISTORY_KEEP:]
        os.makedirs(DATA_ROOT, exist_ok=True)
        tmp = _history_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
        os.replace(tmp, _history_file())


def _keep(role: str, text: str, **marks) -> None:
    """history_add that never fails the reply it records."""
    try:
        history_add(role, text, **marks)
    except OSError as exc:
        _log(f"could not keep a message in the history: {exc}")


def history_view(after) -> dict:
    """The panel's `history` answer: what came after `after` (all kept, when
    it is not one of them), oldest first, at most HISTORY_SENT."""
    with _history_lock:
        items = _history_read()
    ids = [i["id"] for i in items]
    if isinstance(after, str) and after in ids:
        items = items[ids.index(after) + 1:]
    return {"history": {"items": items[-HISTORY_SENT:], "latest": ids[-1] if ids else None}}


def keep_unasked(text: str) -> None:
    """Keeps a result nobody was there to read, for the console to show."""
    _keep("assistant", text, unasked=True)


def _deliver_unread(obj, text_of, ready=lambda: True) -> None:
    """Once `ready()`, keeps `text_of()` as an unasked message unless a reply
    sends it to the owner first (it sets `obj.delivered`). In the background."""
    def watch() -> None:
        while not ready():
            time.sleep(1)
        deadline = time.time() + NOTICE_GRACE_SECONDS
        time.sleep(1)  # a waiting reply sends it within a second
        while not obj.delivered and obj.listeners > 0 and time.time() < deadline:
            time.sleep(0.5)
        if obj.delivered:
            return
        obj.delivered = True
        keep_unasked(text_of())
        _log("kept a result nobody was there to read")
    threading.Thread(target=watch, daemon=True).start()


def _collect_report(run: Run) -> None:
    """Find the newest report markdown written by this run under DATA_ROOT.

    v0.7.1 layout (verified in e2e):
      $DATA/logs/reports/<TICKER>_<timestamp>/complete_report.md   (one-page full report)
      $DATA/logs/reports/<TICKER>_<timestamp>/{1_analysts,2_research,
          3_trading,4_risk,5_portfolio}/*.md
      $DATA/logs/<TICKER>/<date>/reports/*.md                      (per-role)
      $DATA/memory/trading_memory.md                               (memory log)
    complete_report.md is preferred; the heuristic below is the fallback.
    """
    candidates = []
    for dirpath, _dirnames, filenames in os.walk(DATA_ROOT):
        for name in filenames:
            if not name.lower().endswith(".md"):
                continue
            path = os.path.join(dirpath, name)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime >= run.started_at - 10:
                candidates.append((mtime, path))
    if not candidates:
        return
    # Scope candidates to THIS run with EXACT path-component matches.
    # Substring checks are unsound: a one-letter ticker matches inside any
    # path containing that letter ("v" in "nvda_..."), and a shared date
    # matches another ticker's per-role tree (logs/NVDA/<same date>/).
    # Accepted shapes:
    #   logs/<TICKER>/<DATE>/...                (per-role; ticker AND date exact)
    #   logs/reports/<TICKER>_<YYYYMMDD_HHMMSS>/...  (consolidated; the ts is
    #   run-start time, so same-ticker runs are separated by the mtime window)
    ticker_lc = run.ticker.lower()
    date_lc = run.date.lower()

    def scope(path: str) -> int:
        parts = [p.lower() for p in os.path.relpath(path, DATA_ROOT).split(os.sep)]
        for i, part in enumerate(parts[:-1]):  # directories only
            if part == ticker_lc:
                if date_lc in parts[i + 1:]:
                    return 0
                return 3  # same ticker, different date -> earlier run
            if part.startswith(ticker_lc + "_"):
                return 0
        return 3

    scoped = [c for c in candidates if scope(c[1]) == 0]
    if not scoped:
        _log(f"no report file belongs to run {run.ticker} {run.date}; not adopting a foreign report")
        return
    scoped.sort()

    def rank(path: str) -> int:
        p = path.lower()
        if "complete_report" in p:
            return 0  # one-page full report
        if "final" in p:
            return 1  # final_trade_decision.md etc.
        if "report" in p:
            return 2  # per-role reports
        return 3

    # Best rank wins; within a rank, newest mtime.
    best_rank = min(rank(p) for _m, p in scoped)
    _mtime, run.report_path = max(c for c in scoped if rank(c[1]) == best_rank)
    try:
        with open(run.report_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        # Head = the chat excerpt (report top, where the header Rating lives);
        # tail = where the PM's final-decision section sits.  Both are bounded
        # so a huge report never bloats a chat message or the decision scan.
        run.report_head = text[:REPORT_MAX_CHARS]
        run.report_tail = text[-REPORT_TAIL_CHARS:]
    except OSError as exc:
        _log(f"failed to read report {run.report_path}: {exc}")


def _mirror_reports_to_workspace(run: Run) -> None:
    """Copy the run's report tree into the Files-API-visible workspace.

    The Files API scopes to $STATE_DIR/workspace, while TradingAgents
    writes reports under $STATE_DIR/logs — without this mirror the full
    reports (per-analyst sections, risk debate, PM decision) are invisible
    to the user, who only sees the chat excerpt.
    """
    if not run.report_path:
        return
    src_dir = os.path.dirname(run.report_path)
    if src_dir == DATA_ROOT:
        return
    dest = os.path.join(DATA_ROOT, "workspace", "reports", os.path.basename(src_dir))
    try:
        shutil.copytree(src_dir, dest, dirs_exist_ok=True)
        run.workspace_path = dest
    except OSError as exc:
        _log(f"report mirror to workspace failed (non-fatal): {exc}")


def _extract_decision(run: Run) -> None:
    """Extract the FINAL decision from authoritative lines only.

    The report body is full of per-agent rating words (the bull researcher
    says Buy, the bear says Sell, …), so "last rating word in the text"
    reverses the verdict whenever the excerpt is truncated mid-report.
    Trusted sources, in order:
      1. the report header's "Rating: <X>" line (written from the
         portfolio manager's verdict at the top of complete_report.md);
      2. an explicit "Final Decision:" / "Decision:" line — report tail
         first (the PM section is last), then the CLI log.
    If neither yields a value, decision stays None and the result omits
    the line — an absent answer beats a reversed one.
    """
    m = DECISION_MARKER_RE.search(run.report_head or "")
    if m and m.group(1).strip():
        run.decision = m.group(1).strip()
        return
    for text in (run.report_tail, "\n".join(list(run.log)[-100:])):
        matches = DECISION_MARKER_RE.findall(text or "")
        if matches:
            run.decision = matches[-1].strip()
            return


def _trade_note(run: Run) -> str:
    """The line a run's start adds: the agent may act on the analysis."""
    return "\nWhat it does on Hyperliquid, if anything, follows the analysis, within your mandates."


# ---------------------------------------------------------------------------
# Acting on Hyperliquid: the agent's model plans (ta_plan.py), every step is
# signed only if the mandates allow it (hl_trade.py run)
# ---------------------------------------------------------------------------

class TradeJob:
    """One plan: made after an analysis or for the owner's instruction, then
    run step by step in the background. Its lines are what each step did."""

    def __init__(self, why: str) -> None:
        self.why = why
        self.started_at = time.time()
        self.status = "planning"  # planning | running | done
        self.note = ""
        self.lines: list[str] = []
        self.result = ""
        self.listeners = 0  # replies waiting to send its result (_attach)
        self.delivered = False  # its result reached the owner

    def pieces(self) -> list[str]:
        """What it has to say so far: the plan's note, then each step done."""
        return ([self.note] if self.note else []) + list(self.lines)

    def text(self) -> str:
        parts = [self.note] if self.note else []
        parts += self.lines
        if self.status == "planning":
            parts.append("planning…")
        elif self.status == "running":
            parts.append("running…")
        elif self.result:
            parts.append(self.result)
        return "\n".join(p for p in parts if p)


class TradeSlot:
    """One plan at a time: a second waits for nothing, it is refused."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.current: TradeJob | None = None

    def start(self, why: str, **ask) -> tuple[TradeJob, bool]:
        with self._lock:
            if self.current is not None and self.current.status != "done":
                return self.current, False
            job = self.current = TradeJob(why)
        threading.Thread(target=_plan_and_run, args=(job,), kwargs=ask, daemon=True).start()
        return job, True


TRADES = TradeSlot()
_METHODS: dict = {}


def _json_lines(cmd: list[str], stdin: dict, timeout: float, each=None) -> dict:
    """Runs `cmd` with `stdin` as JSON; `each` is given every JSON line but
    the last, which is returned. Never raises."""
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=build_cli_env())
    except OSError as e:
        return {"ok": False, "message": f"it did not start ({type(e).__name__})"}
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    errors: deque = deque(maxlen=20)  # stderr drained, so a chatty child never blocks on it
    drain = threading.Thread(target=lambda: errors.extend(proc.stderr), daemon=True)
    drain.start()
    last: dict = {}
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(stdin))
        proc.stdin.close()
        for line in proc.stdout:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if last and each is not None:
                each(last)
            last = obj if isinstance(obj, dict) else {}
        proc.wait()
        drain.join(5)
    finally:
        timer.cancel()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    if not last.get("ok") and errors:
        _log(f"{os.path.basename(cmd[1]) if len(cmd) > 1 else cmd[0]}: " + "".join(errors)[-1500:].strip())
    return last or {"ok": False, "message": "it returned nothing"}


def _methods() -> dict:
    """The SDK methods a plan may call (hl_trade.py methods), asked once."""
    if not _METHODS:
        answer = _json_lines([HL_PYTHON, os.path.join(SHIM_DIR, "hl_trade.py"), "methods"], {}, TRADE_TIMEOUT_SECONDS)
        if answer.get("ok") and isinstance(answer.get("methods"), dict):
            _METHODS.update(answer["methods"])
    return dict(_METHODS)


def _coins_in(text: str) -> list[str]:
    return sorted(set(re.findall(r"\b[A-Z][A-Z0-9]{1,9}\b", text or "")))


def _plan_and_run(job: TradeJob, instruction: str | None = None, run: "Run | None" = None) -> None:
    def finish(result: str) -> None:
        job.result, job.status = result, "done"
        _log(f"trade ({job.why}): {job.text()}")
        if run is None:  # an analysis's plan is told with its result
            _deliver_unread(job, lambda: _trade_reply(job))

    plan = hl_trade.mandate_plan()
    if plan["error"]:
        return finish("not traded: " + tr("en", "plan_error", reason=plan["error"]))
    if not plan["mandates"]:
        return finish("not traded: " + tr("en", "no_mandate"))
    testnet = plan["testnet"]
    try:
        account = hl_trade.trading_account()
        coins = _coins_in(instruction or "") + ([hl_trade.coin_of(run.ticker) or run.ticker.split("-")[0].upper()]
                                                if run else [])
        context = hl_trade.account_context(account, testnet=testnet, coins=coins)
    except hl_trade.Refused as e:
        return finish(f"not traded: {e}")
    methods = _methods()
    if not methods:
        return finish("not traded: the Hyperliquid SDK did not list its methods")
    ask = {"context": context, "mandates": plan["mandates"], "methods": methods}
    if instruction:
        ask["instruction"] = instruction
    else:
        report = ""
        if run is not None and run.report_path:
            try:
                with open(run.report_path, encoding="utf-8", errors="replace") as f:
                    report = f.read()
            except OSError:
                report = run.report_tail or ""
        ask["analysis"] = {"ticker": run.ticker, "date": run.date, "rating": run.decision, "report": report}
    planned = _json_lines([TA_PYTHON, os.path.join(SHIM_DIR, "ta_plan.py")], ask, PLAN_TIMEOUT_SECONDS)
    if not planned.get("ok"):
        return finish(f"not traded: no plan ({planned.get('message') or 'the planner failed'})")
    job.note = str(planned.get("note") or "")
    steps = planned.get("steps") or []
    if not steps:
        return finish("no action")
    job.status = "running"
    waits = sum(s.get("args", {}).get("seconds", 0) for s in steps
                if isinstance(s, dict) and s.get("method") == "wait" and isinstance(s.get("args"), dict)
                and isinstance(s["args"].get("seconds"), (int, float)))
    cmd = [HL_PYTHON, os.path.join(SHIM_DIR, "hl_trade.py"), "run"] + (["--testnet"] if testnet else [])

    def step(line: dict) -> None:
        job.lines.append(f"{'✓' if line.get('ok') else '✗'} {line.get('step')}: {line.get('message')}")

    result = _json_lines(cmd, {"steps": steps}, TRADE_TIMEOUT_SECONDS * (1 + len(steps)) + min(waits, 6 * 3600), step)
    where = " on testnet" if testnet else ""
    finish(f"{result.get('message') or 'the plan returned nothing'}{where}")


def trade_text(trade) -> str:
    return trade.text() if isinstance(trade, TradeJob) else str(trade)


TRADE_RE = re.compile(r"^\s*/?(?:trade|交易|operar)(?![\w-])\s*[:：]?\s*(.*)$", re.I | re.S)
TRADE_STATUS = {"", "status", "状态", "estado", "?", "？"}


def trade_command(text: str) -> tuple[str, str] | None:
    """'trade <instruction>' -> ("plan", instruction); 'trade status' (or
    'trade' alone) -> ("status", ""); None for anything else."""
    m = TRADE_RE.match(text or "")
    if not m:
        return None
    rest = m.group(1).strip()
    return ("status", "") if rest.lower().rstrip(".!。！") in TRADE_STATUS else ("plan", rest)


# ---------------------------------------------------------------------------
# The agent's wallet (chat command)
# ---------------------------------------------------------------------------

WALLET_PHRASES = ("wallet", "wallet status", "my wallet", "钱包", "钱包状态", "我的钱包")


def wallet_command(text: str) -> str | None:
    """'wallet' -> "status"; None for anything else."""
    t = re.sub(r"[\s.!?。！？]+", " ", (text or "").strip().lower()).strip()
    return "status" if t in WALLET_PHRASES else None


def wallet_reply(command: str) -> str:
    """The agent's wallet, kept by Zacto, and what the agent will do with it."""
    try:
        address = hl_trade.wallet_address()
    except hl_trade.Refused as e:
        if e.code == "WALLET_NOT_CREATED":
            return "The wallet is not ready yet; try again shortly."
        # Anything else (Zacto unreachable, the token refused) is not a
        # missing wallet: say what it is, or the owner looks in the wrong place.
        return f"Could not get this agent's wallet from Zacto: {e}"
    plan = hl_trade.mandate_plan()
    trading = " ".join(i["text"] if i["type"] == "text" else f"{i['label']}: {i['value']}."
                       for i in plan_items(plan, "en"))
    account = hl_trade.ACCOUNT
    if account and account.lower() != address.lower():
        trades_for = (
            f" It trades for the Hyperliquid account {account}, which must have approved "
            f"{address} as an API wallet."
        )
    else:
        where = "Hyperliquid testnet" if plan["testnet"] else "Hyperliquid"
        trades_for = f" It trades for its own account on {where}: send USDC to it there."
    return f"Wallet: {address} (kept by Zacto).{trades_for} {trading}"


# ---------------------------------------------------------------------------
# The owner's panel (a chat request with a `panel` object; Zacto's
# design/agent-panel.md)
# ---------------------------------------------------------------------------

LOCALES = ("zh", "en", "es")
PANEL_TEXT = {
    "title": ("交易", "Trading", "Trading"),
    "wallet": ("Hyperliquid 钱包", "Wallet on Hyperliquid", "Billetera en Hyperliquid"),
    "wallet_testnet": ("Hyperliquid 测试网钱包", "Wallet on Hyperliquid testnet", "Billetera en la testnet de Hyperliquid"),
    "address": ("地址", "Address", "Dirección"),
    "no_wallet": (
        "钱包还没准备好，请稍后再试。",
        "The wallet is not ready yet; try again shortly.",
        "La billetera aún no está lista; inténtalo de nuevo en un momento.",
    ),
    "wallet_error": (
        "暂时无法从 Zacto 取得钱包：{reason}",
        "Could not get the wallet from Zacto: {reason}",
        "No se pudo obtener la billetera de Zacto: {reason}",
    ),
    "balance_error": (
        "暂时读不到余额：{reason}",
        "The balance cannot be read right now: {reason}",
        "No se puede leer el saldo ahora: {reason}",
    ),
    "api_wallet": (
        "它替账户 {account} 交易（这个钱包是该账户的 API 钱包），下面是该账户的资金。该账户的资金请在 Hyperliquid 上转移。",
        "It trades for the account {account}, as its API wallet, and the funds below are that account's. Move them in Hyperliquid.",
        "Opera para la cuenta {account}, como su billetera API, y los fondos de abajo son de esa cuenta. Muévelos en Hyperliquid.",
    ),
    "perps": ("合约账户", "Perps", "Perpetuos"),
    "withdrawable": ("可提取", "Withdrawable", "Retirable"),
    "withdrawable_help": (
        "合约账户里其余的是持仓保证金。",
        "The rest of perps is margin for open positions.",
        "El resto de perpetuos es margen de posiciones abiertas.",
    ),
    "on_mainnet": ("在 Hyperliquid 上", "on Hyperliquid", "en Hyperliquid"),
    "on_testnet": ("在 Hyperliquid 测试网上", "on Hyperliquid testnet", "en la testnet de Hyperliquid"),
    "held_position": ("{coins} 的持仓", "an open {coins} position", "una posición abierta en {coins}"),
    "held_positions": ("{coins} 的持仓", "open {coins} positions", "posiciones abiertas en {coins}"),
    "before_delete": (
        "这个 Agent 的钱包{where}还有 {what}。请先在聊天里让 Agent 转出（例如“交易 把 5 USDC 转到 0x…”，需要有允许这笔转账的授权）：Agent 删除后，这些资金就无法再转回。",
        "This agent's wallet still holds {what} {where}. Have the agent send it out first, in chat (say \"trade send 5 USDC to 0x…\", under a mandate that allows the transfer): once the agent is deleted, it can't send it back.",
        "La billetera de este agente aún tiene {what} {where}. Pide primero al agente en el chat que lo envíe (di \"operar envía 5 USDC a 0x…\", con un mandato que permita la transferencia): una vez eliminado el agente, no podrá devolverlo.",
    ),
    "before_delete_unknown": (
        "无法确认这个 Agent 的钱包{where}是否还有资金。删除 Agent 前请先确认。",
        "This agent's wallet could not be checked for funds {where}. Check it before deleting the agent.",
        "No se pudo comprobar si la billetera de este agente tiene fondos {where}. Compruébalo antes de eliminar el agente.",
    ),
    "spot": ("现货账户", "Spot", "Spot"),
    "spot_note": (
        "Agent 可以按授权在现货和合约账户之间划转。",
        "The agent can move funds between spot and perps, as its mandates allow.",
        "El agente puede mover fondos entre spot y perpetuos, según lo permitan sus mandatos.",
    ),
    "positions": ("持仓", "Positions", "Posiciones"),
    "other_spot": ("其他现货", "Other spot", "Otros spot"),
    "fund": (
        "充值：在 Hyperliquid 上，从你自己的账户用「发送」把 USDC 转到这个地址。资金会进入合约账户，Agent 就用它交易。",
        "To fund it, send USDC to this address on Hyperliquid (Send, from your own account). It lands in perps, where the agent trades.",
        "Para depositar, envía USDC a esta dirección en Hyperliquid (Enviar, desde tu propia cuenta). Llega a perpetuos, desde donde opera el agente.",
    ),
    "fund_testnet": (
        "充值：在 Hyperliquid 测试网上，从你自己的账户用「发送」把 USDC 转到这个地址。资金会进入合约账户，Agent 就用它交易。",
        "To fund it, send USDC to this address on Hyperliquid testnet (Send, from your own account). It lands in perps, where the agent trades.",
        "Para depositar, envía USDC a esta dirección en la testnet de Hyperliquid (Enviar, desde tu propia cuenta). Llega a perpetuos, desde donde opera el agente.",
    ),
    "trading": ("自动交易", "Trading", "Operaciones"),
    "plan_mainnet": (
        "每次分析结束后，以及你在聊天里用「交易 …」下指令时，Agent 用自己的模型规划在 Hyperliquid 上的操作：任何订单（做多、做空、限价挂单、止盈止损）、杠杆、保证金、现货、现货和合约之间划转。每一步都只有在所有绑定的授权都允许时才会签名。",
        "After each analysis, and when you instruct it in chat (\"trade …\"), the agent's model plans what to do on Hyperliquid: any order (long, short, resting, take-profit, stop-loss), leverage, margin, spot, moves between spot and perps. Each step is signed only if every bound mandate allows it.",
        "Tras cada análisis, y cuando se lo indicas en el chat (\"operar …\"), el modelo del agente planifica qué hacer en Hyperliquid: cualquier orden (largo, corto, en espera, take-profit, stop-loss), apalancamiento, margen, spot, movimientos entre spot y perpetuos. Cada paso se firma solo si todos los mandatos vinculados lo permiten.",
    ),
    "plan_testnet": (
        "每次分析结束后，以及你在聊天里用「交易 …」下指令时，Agent 用自己的模型规划在 Hyperliquid 测试网上的操作：任何订单（做多、做空、限价挂单、止盈止损）、杠杆、保证金、现货、现货和合约之间划转。每一步都只有在所有绑定的授权都允许时才会签名。",
        "After each analysis, and when you instruct it in chat (\"trade …\"), the agent's model plans what to do on Hyperliquid testnet: any order (long, short, resting, take-profit, stop-loss), leverage, margin, spot, moves between spot and perps. Each step is signed only if every bound mandate allows it.",
        "Tras cada análisis, y cuando se lo indicas en el chat (\"operar …\"), el modelo del agente planifica qué hacer en la testnet de Hyperliquid: cualquier orden (largo, corto, en espera, take-profit, stop-loss), apalancamiento, margen, spot, movimientos entre spot y perpetuos. Cada paso se firma solo si todos los mandatos vinculados lo permiten.",
    ),
    "no_mandate": (
        "没有绑定授权，Agent 不会在 Hyperliquid 上做任何操作。给它绑定授权（比如 Trade listed symbols）后才会操作。",
        "No mandate is bound, so the agent does nothing on Hyperliquid. Bind one (Trade listed symbols, for one) to the agent to let it act.",
        "No hay ningún mandato vinculado, así que el agente no hace nada en Hyperliquid. Vincula uno (Trade listed symbols, por ejemplo) al agente para que actúe.",
    ),
    "order_amount": (
        "单笔上限",
        "Largest order",
        "Orden máxima",
    ),
    "order_by": ("{usd}（授权 {names}）", "{usd} (mandate {names})", "{usd} (mandato {names})"),
    "order_help": (
        "交易授权允许的单笔最大金额。",
        "The largest order its trading mandate allows.",
        "La orden más grande que permite su mandato de trading.",
    ),
    "checks": (
        "Zacto 会按绑定到这个 Agent 的所有授权逐步核查（限额、每日总额、网络、标的），不允许的一律拒绝，这个计划的其余步骤也不再发送。",
        "Zacto checks each step against every mandate bound to the agent (limits, daily total, network, symbols) and refuses what they don't allow; the rest of that plan is then not sent.",
        "Zacto revisa cada paso contra todos los mandatos vinculados al agente (límites, total diario, red, símbolos) y rechaza lo que no permiten; el resto de ese plan ya no se envía.",
    ),
    "plan_error": (
        "读不到这个 Agent 的授权，所以它什么都不做：{reason}",
        "The agent's mandates cannot be read from Zacto, so it does nothing: {reason}",
        "No se pueden leer los mandatos del agente en Zacto, así que no hace nada: {reason}",
    ),
    "activity": ("进行中", "Activity", "Actividad"),
    "analysis": ("分析", "Analysis", "Análisis"),
    "analysis_running": ("{ticker} {date}，已运行 {elapsed}", "{ticker} {date}, running for {elapsed}",
                         "{ticker} {date}, en curso desde hace {elapsed}"),
    "stage": ("当前步骤", "Now", "Ahora"),
    "analysis_note": (
        "分析通常需要 10 到 40 分钟。完成后结果会发到这个 Agent 的对话里。",
        "An analysis usually takes 10 to 40 minutes. Its result is posted in this agent's chat when it is done.",
        "Un análisis suele tardar de 10 a 40 minutos. Su resultado se publica en el chat de este agente al terminar.",
    ),
    "last_analysis": ("上次分析", "Last analysis", "Último análisis"),
    "analysis_done": ("{ticker} {date}：{decision}（用时 {elapsed}）", "{ticker} {date}: {decision} (took {elapsed})",
                      "{ticker} {date}: {decision} (tardó {elapsed})"),
    "analysis_failed": ("{ticker} {date}：失败", "{ticker} {date}: failed", "{ticker} {date}: falló"),
    "no_decision": ("已完成", "done", "terminado"),
    "plan": ("交易计划", "Trading plan", "Plan de trading"),
    "plan_planning": ("规划中，已 {elapsed}", "planning, for {elapsed}", "planificando, desde hace {elapsed}"),
    "plan_running": ("执行中，已完成 {done} 步", "running, {done} steps done", "en curso, {done} pasos hechos"),
    "last_plan": ("上次交易计划", "Last trading plan", "Último plan de trading"),
    "unknown": ("没有这个操作。", "There is no such action.", "No existe esa acción."),
    "failed": ("没有完成：{reason}", "That did not go through: {reason}", "No se completó: {reason}"),
}


def tr(locale: str, key: str, **values) -> str:
    text = PANEL_TEXT[key][LOCALES.index(locale) if locale in LOCALES else 1]
    return text.format(**values) if values else text


def plan_items(plan: dict, locale: str) -> list[dict]:
    """What the agent does on Hyperliquid, from its mandates, as panel
    items: the panel's Trading section and the chat's wallet reply."""
    t = lambda key, **v: tr(locale, key, **v)  # noqa: E731
    if plan["error"]:
        return [_text(t("plan_error", reason=str(plan["error"])[:300]), "error")]
    if not plan["mandates"]:
        return [_text(t("no_mandate"), "warning")]
    items = [_text(t("plan_testnet" if plan["testnet"] else "plan_mainnet"))]
    if plan["usd"] is not None:
        usd = f"${plan['usd']:g}"
        names = ("、" if locale == "zh" else ", ").join(plan["by"])
        items.append({"type": "value", "label": t("order_amount"), "value": t("order_by", usd=usd, names=names),
                      "help": t("order_help")})
    items.append(_text(t("checks"), "muted"))
    return items


def _text(text: str, tone: str = "normal") -> dict:
    return {"type": "text", "text": text, "tone": tone}


def _listed(parts: list[str], locale: str) -> str:
    """'a', 'a and b', 'a, b and c' in the owner's language."""
    if locale == "zh":
        return "、".join(parts)
    last = " y " if locale == "es" else " and "
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + last + parts[-1]


def before_delete(held: dict | None, testnet: bool, locale: str) -> str | None:
    """What the console must say before it deletes the agent: what its wallet
    still holds (USDC from a cent, an open position, any other spot coin),
    or that it could not be checked (held None); None when it is empty."""
    t = lambda key, **v: tr(locale, key, **v)  # noqa: E731
    where = t("on_testnet" if testnet else "on_mainnet")
    if held is None:
        return t("before_delete_unknown", where=where)
    parts = []
    usdc = max(0, held["perps"]) + held["spot_usdc"]
    if usdc >= 10_000:  # a cent, in millionths
        parts.append(f"{hl_trade.shown(usdc)} USDC")
    if held["positions"]:
        coins = _listed([c for c, _ in held["positions"]], locale)
        parts.append(t("held_positions" if len(held["positions"]) > 1 else "held_position", coins=coins))
    parts += [f"{total} {coin}" for coin, total in held["spot"]]
    return t("before_delete", what=_listed(parts, locale), where=where) if parts else None


def panel_view(locale: str) -> dict:
    """The panel, read only: the wallet's funds on Hyperliquid (on the
    network its mandates trade on) and what the mandates let the agent do.
    Funds leave the wallet only through the agent, as a mandate allows."""
    t = lambda key, **v: tr(locale, key, **v)  # noqa: E731
    plan = hl_trade.mandate_plan()
    testnet = plan["testnet"]
    wallet: list = []
    address, own, held, wallet_held = None, True, None, None
    try:
        address = hl_trade.wallet_address()
    except hl_trade.Refused as exc:
        if exc.code == "WALLET_NOT_CREATED":
            wallet.append(_text(t("no_wallet"), "warning"))
        else:
            wallet.append(_text(t("wallet_error", reason=str(exc)[:300]), "error"))
    if address:
        wallet.append({"type": "copy", "label": t("address"), "value": address})
        try:
            account = hl_trade.trading_account()
            own = account.lower() == address.lower()
            if not own:
                wallet.append(_text(t("api_wallet", account=account), "muted"))
            held = hl_trade.holdings(account, testnet=testnet)
        except hl_trade.Refused as exc:
            wallet.append(_text(t("balance_error", reason=str(exc)[:300]), "error"))
        # What a delete would lose is the wallet's own, not an account it trades for.
        wallet_held = held if own else None
        if not own:
            try:
                wallet_held = hl_trade.holdings(address, testnet=testnet)
            except hl_trade.Refused:
                pass
    if held is not None:
        wallet.append({"type": "value", "label": t("perps"), "value": f"{hl_trade.shown(held['perps'])} USDC"})
        if held["withdrawable"] != held["perps"]:
            wallet.append({"type": "value", "label": t("withdrawable"),
                           "value": f"{hl_trade.shown(held['withdrawable'])} USDC", "help": t("withdrawable_help")})
        if held["spot_usdc"]:
            wallet.append({"type": "value", "label": t("spot"), "value": f"{hl_trade.shown(held['spot_usdc'])} USDC"})
            wallet.append(_text(t("spot_note"), "muted"))
        if held["positions"]:
            wallet.append({"type": "value", "label": t("positions"),
                           "value": " · ".join(f"{c} {s}" for c, s in held["positions"])[:200]})
        if held["spot"]:
            wallet.append({"type": "value", "label": t("other_spot"),
                           "value": " · ".join(f"{c} {s}" for c, s in held["spot"])[:200]})
    if address and own:
        wallet.append(_text(t("fund_testnet" if testnet else "fund"), "muted"))

    sections = [
        {"title": t("wallet_testnet" if testnet else "wallet"), "items": wallet},
        {"title": t("trading"), "items": plan_items(plan, locale)},
    ]
    activity, busy = activity_items(locale)
    if activity:
        sections.insert(0, {"title": t("activity"), "items": activity})
    panel = {"title": t("title"), "sections": sections}
    if busy:
        # The console asks again after this long while something runs.
        panel["refresh_seconds"] = PANEL_REFRESH_SECONDS
    if address:
        warning = before_delete(wallet_held, testnet, locale)
        if warning:
            panel["before_delete"] = warning
    return panel


PANEL_REFRESH_SECONDS = 15


def _mmss(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 60:02d}:{s % 60:02d}"


def activity_items(locale: str) -> tuple[list[dict], bool]:
    """What runs now, or ran last: the analysis (where it is, or its
    verdict) and the trading plan (planning, its steps, or its result). And
    whether anything is still running."""
    t = lambda key, **v: tr(locale, key, **v)  # noqa: E731
    items, busy = [], False
    run = SLOT.get()
    if run is not None:
        if run.status == "running":
            busy = True
            items.append({"type": "value", "label": t("analysis"),
                          "value": t("analysis_running", ticker=run.ticker, date=run.date, elapsed=run.elapsed())})
            stage = run_stage(run)
            if stage:
                items.append({"type": "value", "label": t("stage"), "value": stage})
            items.append(_text(t("analysis_note"), "muted"))
        elif run.status == "error":
            items.append({"type": "value", "label": t("last_analysis"),
                          "value": t("analysis_failed", ticker=run.ticker, date=run.date)})
        else:
            items.append({"type": "value", "label": t("last_analysis"),
                          "value": t("analysis_done", ticker=run.ticker, date=run.date,
                                     decision=run.decision or t("no_decision"), elapsed=run.elapsed())})
    job = TRADES.current
    if job is not None:
        if job.status == "planning":
            busy = True
            items.append({"type": "value", "label": t("plan"),
                          "value": t("plan_planning", elapsed=_mmss(time.time() - job.started_at))})
        elif job.status == "running":
            busy = True
            items.append({"type": "value", "label": t("plan"), "value": t("plan_running", done=len(job.lines))})
        elif job.result:
            items.append({"type": "value", "label": t("last_plan"), "value": job.result[:200]})
        for line in job.lines[-5:] if job.status != "planning" else []:
            items.append(_text(line[:300], "muted"))
    return items, busy


def panel_act(action: str, inputs: dict, locale: str) -> tuple[int, dict]:
    """One panel button: (HTTP status, answer). The panel has none: the
    owner tells the agent in chat what to do, and its mandates decide."""
    return 400, {"message": tr(locale, "unknown")}


def _handle_panel(handler: BaseHTTPRequestHandler, panel: dict) -> None:
    locale = panel.get("locale") if panel.get("locale") in LOCALES else "en"
    action = panel.get("action")
    try:
        if "history" in panel:
            ask = panel["history"] if isinstance(panel["history"], dict) else {}
            _send_json(handler, 200, history_view(ask.get("after")))
            return
        if action is None:
            _send_json(handler, 200, panel_view(locale))
            return
        inputs = panel.get("inputs") if isinstance(panel.get("inputs"), dict) else {}
        status, answer = panel_act(str(action), inputs, locale)
    except Exception as exc:  # the panel answers, whatever happens
        _log(f"panel failed: {type(exc).__name__}: {exc}")
        status, answer = 500, {"message": tr(locale, "failed", reason=type(exc).__name__)}
    _send_json(handler, status, answer)


def _start_proc(run: Run) -> None:
    cfg = ta_config()
    analysts = cfg["analysts"] or default_analysts(run.ticker)
    cmd = [cfg["bin"], "--ticker", run.ticker, "--date", run.date,
           "--save", "--no-show", "--no-html", "--analysts", analysts]
    _log(f"starting: {' '.join(cmd)}")
    os.makedirs(DATA_ROOT, exist_ok=True)
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=build_cli_env(),
            text=True,
            bufsize=1,
            cwd=DATA_ROOT,
        )
    except OSError as exc:
        run.status = "error"
        run.error = f"failed to start TradingAgents CLI: {exc}"
        run.finished_at = time.time()
        return
    run.proc = proc
    threading.Thread(target=_pump, args=(run, proc), daemon=True).start()


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------


def _completion_id() -> str:
    return f"chatcmpl-shim-{uuid.uuid4().hex[:12]}"


def _sse_chunk(handler: BaseHTTPRequestHandler, delta: dict, finish: str | None, keep: bool = True) -> bool:
    """`keep`: the content is part of the answer (kept in the history), not a
    heartbeat."""
    if keep and delta.get("content"):
        _said(handler, delta["content"])
    chunk = {
        "id": _completion_id(),
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": MODEL_LABEL,
        "choices": [{"index": 0, "delta": delta}],
    }
    if finish is not None:
        chunk["choices"][0]["finish_reason"] = finish
    payload = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
    try:
        handler.wfile.write(payload.encode("utf-8"))
        handler.wfile.flush()
        return True
    except (BrokenPipeError, ConnectionResetError, OSError):
        return False


def _sse_done(handler: BaseHTTPRequestHandler) -> None:
    try:
        handler.wfile.write(b"data: [DONE]\n\n")
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass


def _send_json(handler: BaseHTTPRequestHandler, status: int, obj: dict) -> None:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass


def _said(handler: BaseHTTPRequestHandler, content: str) -> None:
    said = getattr(handler, "said", None)
    if said is not None:
        said.append(content)


def _send_chat_completion(handler: BaseHTTPRequestHandler, content: str) -> None:
    _said(handler, content)
    _send_json(handler, 200, {
        "id": _completion_id(),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": MODEL_LABEL,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })


def _send_sse_start(handler: BaseHTTPRequestHandler) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-cache")
    # SSE has no Content-Length, so the stream end can only be signalled by
    # closing the connection — a keep-alive response would leave the client
    # (and the backend's reqwest reader) blocking forever for EOF.
    handler.send_header("Connection", "close")
    handler.close_connection = True
    handler.end_headers()


def _result_text(run: Run) -> str:
    if run.status == "error":
        return f"Analysis failed.\n{run.error or 'unknown error'}"
    lines = [f"{run.ticker} {run.date} analysis complete (took {run.elapsed()})."]
    if run.decision:
        lines.append(f"Final decision: {run.decision}")
    if run.trade:
        lines.append(f"Hyperliquid: {trade_text(run.trade)}")
    if run.workspace_path or run.report_path:
        # Prefer the workspace path: that is what the Files API exposes.
        lines.append(f"Report saved to: {run.workspace_path or run.report_path}")
    if run.report_head:
        lines.append("\n--- Report excerpt ---\n" + run.report_head)
    return "\n".join(lines)


def _sse_comment(handler: BaseHTTPRequestHandler, text: str) -> bool:
    """An SSE comment: keeps the connection alive, and no client shows it."""
    try:
        handler.wfile.write(f": {text}\n\n".encode("utf-8"))
        handler.wfile.flush()
        return True
    except (BrokenPipeError, ConnectionResetError, OSError):
        return False


def _reply(handler: BaseHTTPRequestHandler, stream: bool, content: str) -> None:
    """One whole answer, streamed or not."""
    if stream:
        _send_sse_start(handler)
        _sse_chunk(handler, {"role": "assistant", "content": content}, None)
        _sse_chunk(handler, {}, "stop")
        _sse_done(handler)
    else:
        _send_chat_completion(handler, content)


IN_BACKGROUND = "It goes on in the background: its result will be posted in this chat when it is done (or send 'trade status')."


def _trade_reply(job: TradeJob) -> str:
    text = f"Hyperliquid:\n{job.text()}"
    if job.status != "done":
        text += "\n" + IN_BACKGROUND
    return text


def _trade_tail(job: TradeJob, shown: int, done: bool) -> str:
    """The rest of a streamed plan's reply, after the `shown` pieces sent;
    `done`: the job was done before its pieces were read."""
    rest = job.pieces()[shown:]
    if done:
        rest += [job.result] if job.result else []
    else:
        rest += ["running…" if job.status == "running" else "planning…", IN_BACKGROUND]
    return "\n".join(p for p in rest if p)


def _await_trade(handler: BaseHTTPRequestHandler, job: TradeJob, from_channel: bool, limit: float,
                 progress: bool = False) -> int | None:
    """Waits while `job` plans and runs. A chat app waits until it is done:
    channel-gateway sets no overall limit as long as a heartbeat (an SSE
    comment) comes every few minutes, and shows nothing before the end
    (CONTRACT.md). The console waits up to `limit` seconds and, with
    `progress`, is sent each piece (the plan's note, each step) as it comes.
    Returns how many pieces were sent; None when the client is gone (the job
    goes on, and its result is posted to the console if nobody reads it)."""
    deadline = None if from_channel else time.time() + limit
    last_beat, shown = time.time(), 0
    while job.status != "done" and (deadline is None or time.time() < deadline):
        time.sleep(0.5)
        if progress and not from_channel:
            new = job.pieces()[shown:]
            if new:
                if not _sse_chunk(handler, {"role": "assistant", "content": "\n".join(new) + "\n"}, None):
                    return None
                shown += len(new)
                last_beat = time.time()
                continue
        if time.time() - last_beat >= HEARTBEAT_SECONDS:
            alive = (_sse_comment(handler, "trading") if from_channel else
                     _sse_chunk(handler, {"role": "assistant", "content": "…\n"}, None, keep=False))
            if not alive:
                return None
            last_beat = time.time()
    return shown


def _handle_chat(handler: BaseHTTPRequestHandler, body: bytes, from_channel: bool = False) -> None:
    """One chat turn. ``from_channel``: the request comes from a chat app (through
    channel-gateway), which shows every content chunk to the user and holds the
    chat's next message until this answer ends. So heartbeats there are SSE
    comments, and the user is not invited to ask for progress meanwhile."""
    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except (ValueError, UnicodeDecodeError):
        _send_json(handler, 400, {"error": {"message": "invalid JSON body", "type": "invalid_request"}})
        return

    stream = bool(payload.get("stream"))
    if isinstance(payload, dict) and "panel" in payload:
        # The owner's panel, not a conversation: never a message, no analysis.
        if not isinstance(payload["panel"], dict) or payload.get("messages") or stream:
            _send_json(handler, 400, {"error": {"message": "a panel request has a panel object, no messages, and is not streamed", "type": "invalid_request"}})
            return
        _handle_panel(handler, payload["panel"])
        return
    text = last_user_text(payload.get("messages"))
    # The turn is kept in the agent: the question now, the answer (what was
    # sent of it, if the client leaves) when it ends.
    _keep("user", text, channel=from_channel)
    handler.said = []
    try:
        _chat_turn(handler, text, stream, from_channel)
    finally:
        _keep("assistant", "".join(handler.said), channel=from_channel)
        handler.said = None


def _chat_turn(handler: BaseHTTPRequestHandler, text: str, stream: bool, from_channel: bool) -> None:

    if not text.strip():
        content = HELP_TEXT
        if stream:
            _send_sse_start(handler)
            _sse_chunk(handler, {"role": "assistant", "content": content}, None)
            _sse_chunk(handler, {}, "stop")
            _sse_done(handler)
        else:
            _send_chat_completion(handler, content)
        return

    command = wallet_command(text)
    if command is not None:
        content = wallet_reply(command)
        if stream:
            _send_sse_start(handler)
            _sse_chunk(handler, {"role": "assistant", "content": content}, None)
            _sse_chunk(handler, {}, "stop")
            _sse_done(handler)
        else:
            _send_chat_completion(handler, content)
        return

    trade = trade_command(text)
    if trade is not None:
        kind, instruction = trade
        if kind == "status":
            job = TRADES.current
            done = job is not None and job.status == "done"
            _reply(handler, stream, f"Hyperliquid:\n{job.text()}" if job else
                   "No plan has run yet. Send 'trade' and what to do, e.g. 'trade short 0.01 BTC at 3x'.")
            if done:
                job.delivered = True
            return
        job, started = TRADES.start("instruction", instruction=instruction)
        if not started:
            _reply(handler, stream, "Another plan is still running:\n" + job.text())
            return
        if stream:
            _send_sse_start(handler)
            if not _sse_chunk(handler, {"role": "assistant", "content": "Planning on Hyperliquid…\n"}, None):
                return
            _attach(job)
            try:
                shown = _await_trade(handler, job, from_channel, TRADE_WAIT_SECONDS, progress=True)
                if shown is None:
                    return
                done = job.status == "done"
                if _sse_chunk(handler, {"role": "assistant", "content": _trade_tail(job, shown, done) + "\n"}, None) and done:
                    job.delivered = True
            finally:
                _detach(job)
            _sse_chunk(handler, {}, "stop")
            _sse_done(handler)
        else:
            _attach(job)
            try:
                deadline = time.time() + TRADE_REPLY_SECONDS
                while job.status != "done" and time.time() < deadline:
                    time.sleep(0.5)
                done = job.status == "done"
                _send_chat_completion(handler, _trade_reply(job))
                if done:
                    job.delivered = True
            finally:
                _detach(job)
        return

    parsed = parse_request(text)
    current = SLOT.get()
    action, target = resolve_turn(text, parsed, current)

    if action == "help":
        content = "I couldn't tell which ticker to analyze.\n" + HELP_TEXT
        if stream:
            _send_sse_start(handler)
            _sse_chunk(handler, {"role": "assistant", "content": content}, None)
            _sse_chunk(handler, {}, "stop")
            _sse_done(handler)
        else:
            _send_chat_completion(handler, content)
        return

    if action in ("status", "result"):
        run, started_now = current, False
    else:  # start
        run, started_now = SLOT.claim(target["ticker"], target["date"])
        if started_now:
            _start_proc(run)

    # From here `run` is the live/finished run this turn is bound to.
    if run is None:  # pragma: no cover
        _send_chat_completion(handler, HELP_TEXT)
        return

    if not stream:
        # Non-streaming must never block on a long run (backend hard-caps at
        # 120s).  Report status; the user polls with a follow-up message.
        if run.status == "running":
            if started_now:
                content = (
                    f"Started {run.ticker} {run.date} analysis. "
                    "This usually takes 10-40 minutes — send any message (e.g. 'progress') "
                    "later to check on it." + _trade_note(run)
                )
            else:
                content = run.status_text()
        else:
            ready = _run_ready(run)
            content = _result_text(run)
            if ready:
                run.delivered = True
        _send_chat_completion(handler, content)
        return

    # ---- streaming path ----
    _send_sse_start(handler)
    if started_now:
        intro = (
            f"Starting analysis of {run.ticker} (date {run.date}). "
            "Pipeline: analyst team → bull/bear researcher debate → trader → "
            "risk team → portfolio manager. This usually takes 10-40 minutes; "
            + ("I'll send the result here when it is done."
               if from_channel else
               "I'll report progress as it runs, and you can ask 'progress' anytime.")
            + _trade_note(run)
        )
        if not _sse_chunk(handler, {"role": "assistant", "content": intro + "\n"}, None):
            return  # client gone; run continues in background
    else:
        if run.status == "running":
            if not _sse_chunk(handler, {"role": "assistant", "content": run.status_text() + "\n"}, None):
                return
            _sse_chunk(handler, {}, "stop")
            _sse_done(handler)
            return
        ready = _run_ready(run)
        if not _sse_chunk(handler, {"role": "assistant", "content": _result_text(run) + "\n"}, None):
            return
        if ready:
            run.delivered = True
        _sse_chunk(handler, {}, "stop")
        _sse_done(handler)
        return

    # We own this run: heartbeat until it finishes (or the client drops).
    # Sleep in chunks no larger than the heartbeat interval so a heartbeat
    # actually fires at ~HEARTBEAT_SECONDS, not only at multiples of 5.
    _attach(run)
    try:
        _follow_run(handler, run, from_channel)
    finally:
        _detach(run)


def _follow_run(handler: BaseHTTPRequestHandler, run: Run, from_channel: bool) -> None:
    """Streams the run this reply started, to its end (or the client drops)."""
    chunk = min(5.0, max(0.5, HEARTBEAT_SECONDS))
    last_beat = time.time()
    while run.status == "running":
        time.sleep(chunk)
        if run.status != "running":
            break
        if time.time() - last_beat >= HEARTBEAT_SECONDS:
            if from_channel:
                alive = _sse_comment(handler, f"running for {run.elapsed()}")
            else:
                stage = run_stage(run)
                now = f" · {stage}" if stage else ""
                alive = _sse_chunk(handler, {"role": "assistant", "content": f"\nrunning for {run.elapsed()}{now}\n"}, None, keep=False)
            if not alive:
                return  # client gone; run continues in background
            last_beat = time.time()

    if isinstance(run.trade, TradeJob) and _await_trade(handler, run.trade, from_channel, TRADE_WAIT_SECONDS) is None:
        return
    ready = _run_ready(run)
    final = _result_text(run)
    if not _sse_chunk(handler, {"role": "assistant", "content": "\n" + final + "\n"}, None):
        return
    if ready:
        run.delivered = True
    _sse_chunk(handler, {}, "stop")
    _sse_done(handler)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ta-shim/1.0"

    def log_message(self, fmt: str, *args) -> None:  # route stdlib access logs to _log
        try:
            _log(fmt % args)
        except (TypeError, ValueError):
            _log(fmt)

    def _authorized(self) -> bool:
        if not GATEWAY_TOKEN:
            return True  # local dev without a gateway token
        return self.headers.get("Authorization", "") == f"Bearer {GATEWAY_TOKEN}"

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/ready", "/healthz"):
            # Compact JSON on purpose: the provisioner's wget/grep readiness
            # fallbacks look for the literal `"ready":true` (no space).
            body = b'{"ready":true,"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if path == "/v1/ta/status":
            if not self._authorized():
                _send_json(self, 401, {"error": {"message": "unauthorized"}})
                return
            run = SLOT.get()
            obj: dict = {"status": "idle"}
            if run is not None:
                obj = {
                    "status": run.status,
                    "ticker": run.ticker,
                    "date": run.date,
                    "started_at": run.started_at,
                    "finished_at": run.finished_at,
                    "elapsed": run.elapsed(),
                    "decision": run.decision,
                    "report_path": run.report_path,
                    "error": run.error,
                    "trade": trade_text(run.trade) if run.trade else None,
                }
            _send_json(self, 200, obj)
            return
        _send_json(self, 404, {"error": {"message": f"no such endpoint: {path}"}})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path != "/v1/chat/completions":
            _send_json(self, 404, {"error": {"message": f"no such endpoint: {path}"}})
            return
        if not self._authorized():
            _send_json(self, 401, {"error": {"message": "invalid or missing gateway token", "type": "unauthorized"}})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else b""
        _handle_chat(self, body, from_channel=bool(self.headers.get(CHANNEL_SESSION_HEADER)))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


class ChannelGateway:
    """Keeps channel-gateway running beside the shim, if the image has it."""

    def __init__(self, binary: str, home: str, port: int) -> None:
        self.binary, self.home, self.port = binary, home, port
        self.proc: subprocess.Popen | None = None
        self.stopping = threading.Event()

    def env(self) -> dict:
        # The gateway hands none of this to the chat apps' code: it keeps only
        # the agent key (OPENCLAW_GATEWAY_TOKEN) and locale, proxy and TLS settings.
        env = dict(os.environ)
        env["CHANNEL_GATEWAY_HOME"] = self.home
        env["CHANNEL_GATEWAY_AGENT_URL"] = f"http://127.0.0.1:{self.port}"
        return env

    def start(self) -> bool:
        if not (os.path.isfile(self.binary) and os.access(self.binary, os.X_OK)):
            return False
        threading.Thread(target=self._keep, daemon=True).start()
        return True

    def _keep(self) -> None:
        backoff = 1.0
        while not self.stopping.is_set():
            started = time.time()
            try:
                self.proc = subprocess.Popen([self.binary], env=self.env(), start_new_session=True)
            except OSError as exc:
                _log(f"channel gateway did not start: {exc}")
                return
            code = self.proc.wait()
            if self.stopping.is_set():
                return
            if time.time() - started > 60:
                backoff = 1.0
            _log(f"channel gateway exited with {code}; restarting in {backoff:.0f}s")
            self.stopping.wait(backoff)
            backoff = min(backoff * 2, 60.0)

    def stop(self) -> None:
        self.stopping.set()
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def wait(self, seconds: float) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            proc.wait(seconds)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # with the Hermes gateway it supervises
            except OSError:
                pass


CHANNELS = ChannelGateway(CHANNEL_GATEWAY_BIN, CHANNEL_GATEWAY_HOME, GATEWAY_PORT)


def _sigterm_handler(signum, frame) -> None:
    _log(f"received signal {signum}; shutting down")
    CHANNELS.stop()
    run = SLOT.get()
    if run is not None and run.proc is not None and run.status == "running":
        try:
            run.proc.terminate()
        except OSError:
            pass
    # shutdown() must run on a DIFFERENT thread: this handler fires on the
    # main thread that owns serve_forever, and calling shutdown() there
    # deadlocks (it waits on the loop it is blocking).
    threading.Thread(target=server.shutdown, daemon=True).start()


def main() -> None:
    global server
    os.makedirs(DATA_ROOT, exist_ok=True)
    server = ThreadingHTTPServer(("0.0.0.0", GATEWAY_PORT), Handler)
    server.daemon_threads = True
    signal.signal(signal.SIGTERM, _sigterm_handler)
    signal.signal(signal.SIGINT, _sigterm_handler)
    _log(
        f"listening on :{GATEWAY_PORT} "
        f"(mode={ta_config()['mode']} provider={ta_config()['llm_provider'] or '-'} "
        f"quick={ta_config()['quick_model'] or '-'} deep={ta_config()['deep_model'] or '-'} "
        f"data_root={DATA_ROOT})"
    )
    if CHANNELS.start():
        _log(f"channel gateway started (its directory: {CHANNEL_GATEWAY_HOME})")
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        CHANNELS.stop()
        CHANNELS.wait(CHANNEL_GATEWAY_STOP_SECONDS)


if __name__ == "__main__":
    main()
