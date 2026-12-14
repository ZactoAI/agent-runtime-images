"""Act on Hyperliquid for the agent's owner, as its mandates allow.

What to do is planned by the agent's own model (ta_plan.py), after each
analysis and on the owner's instructions in chat: a plan is a list of calls
to the official SDK's Exchange (hyperliquid-python-sdk), any of its methods
(`action_methods`: orders of every kind, batches, cancels, leverage, margin,
transfers, account settings), `raw` for an exchange action as Hyperliquid's
API takes it, and `wait` between steps (so a TWAP is timed orders with a
price). Nothing here decides which actions are allowed: every step is signed
only if every mandate the owner bound to the agent allows it, and a refused
step stops the plan.

The SDK signs with a local key; this agent holds none. Its wallet is a
server wallet Zacto keeps for it, and the SDK is given a RemoteSigner that
asks Zacto to sign (POST /api/v1/runtime/wallet/sign, with the agent's
gateway token). For an L1 action Hyperliquid has only a hash signed, so the
request carries the action itself; Zacto checks that it hashes to what is
signed. A user-signed action (a transfer, a setting) is typed data with its
fields in it. Zacto asks every bound mandate and signs only if all of them
allow it; then the SDK posts it to /exchange. What the mandates refuse can
still be sent by the owner's approval, one exact request at a time, from the
agent's panel (withdrawals: `usd_send`, `spot_send`, `ask_approval`).

Runs in its own venv with the SDK (/opt/hl); the shim calls
`python hl_trade.py <command> ...` and reads JSON lines from stdout. The
helpers above `RemoteSigner` use the standard library only, so they are
tested without the SDK, and the shim imports them.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request

EXCHANGE_HOST = "api.hyperliquid.xyz"
TESTNET_HOST = "api.hyperliquid-testnet.xyz"
BASE_URL = f"https://{EXCHANGE_HOST}"
TESTNET_URL = f"https://{TESTNET_HOST}"
SLIPPAGE = 0.05
CLAWUP_API_URL = os.environ.get("CLAWUP_API_URL", "https://api.zacto.org").rstrip("/")
# Sent on every call to Zacto. Cloudflare in front of Zacto's API refuses
# Python's default (Python-urllib/3.x) with 403 "error code: 1010".
USER_AGENT = "clawup-tradingagents-shim"
CRYPTO_QUOTES = ("-USD", "-USDT", "-USDC")
# The Hyperliquid account traded for. Empty: the agent's wallet's own account
# (the owner deposits into it). Or the owner's own address, after approving
# the agent's wallet as an API wallet of it in Hyperliquid: it then signs
# orders for that account, and cannot withdraw or transfer from it.
ACCOUNT = os.environ.get("TA_HL_ACCOUNT", "").strip()


class Refused(Exception):
    """Not signed: a mandate refused, or Zacto did not sign. ``code`` is
    Zacto's error code when it answered with one (e.g. WALLET_NOT_CREATED)."""

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


def base_url(testnet: bool = False) -> str:
    """Hyperliquid's API on mainnet or testnet. The SDK signs for mainnet
    (source "a") only when its base URL is its mainnet URL, else for testnet
    (source "b"), so this URL also picks how an order is signed."""
    return TESTNET_URL if testnet else BASE_URL


def coin_of(ticker: str) -> str | None:
    """BTC-USD -> BTC. Only crypto tickers quoted in dollars trade here."""
    t = (ticker or "").strip().upper()
    for quote in CRYPTO_QUOTES:
        if t.endswith(quote) and len(t) > len(quote):
            return t[: -len(quote)]
    return None


def payload(action: dict, nonce: int, vault: str | None = None, expires_after: int | None = None) -> str:
    """What the signature is a hash of: the action as the `/exchange` body
    carries it, without the signature, JSON in base64. Key order matters for
    the hash, and json.dumps keeps it."""
    shown = {"action": action, "nonce": nonce, "vaultAddress": vault}
    if expires_after is not None:
        shown["expiresAfter"] = expires_after
    return base64.b64encode(json.dumps(shown).encode()).decode()


def split_signature(sig: str) -> dict:
    """A 65-byte hex signature -> Hyperliquid's {r, s, v}."""
    raw = bytes.fromhex(sig[2:] if sig.startswith("0x") else sig)
    if len(raw) != 65:
        raise ValueError("a signature that is not 65 bytes")
    v = raw[64]
    if v < 27:
        v += 27
    return {"r": "0x" + raw[:32].hex(), "s": "0x" + raw[32:64].hex(), "v": v}


def zacto(method: str, path: str, body: dict | None = None) -> dict:
    """A call to Zacto as this agent, by its gateway token."""
    token = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")
    if not token:
        raise Refused("this agent has no gateway token, so Zacto cannot sign for it")
    req = urllib.request.Request(
        f"{CLAWUP_API_URL}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": USER_AGENT},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            answer = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            answer = json.load(e)
        except ValueError:
            answer = {}
        if not isinstance(answer, dict):
            answer = {}
        code = answer.get("error") if isinstance(answer.get("error"), str) else None
        message = answer.get("message") if isinstance(answer.get("message"), str) else ""
        raise Refused(message or f"Zacto answered {e.code}", code) from None
    except (urllib.error.URLError, OSError) as e:
        raise Refused(f"Zacto is unreachable: {e}") from None
    except ValueError:
        raise Refused("Zacto answered with something that is not JSON") from None
    if not isinstance(answer, dict):
        raise Refused("Zacto answered with something that is not a JSON object")
    return answer


def wallet_address() -> str:
    """The agent's wallet address (Zacto opens the wallet on the first call)."""
    address = zacto("GET", "/api/v1/runtime/wallet").get("address", "")
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", address):
        raise Refused("Zacto answered without a wallet address")
    return address


def trading_account() -> str:
    """The account whose positions are read: TA_HL_ACCOUNT, or the wallet's own."""
    if ACCOUNT:
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", ACCOUNT):
            raise Refused("TA_HL_ACCOUNT is not an address")
        return ACCOUNT
    return wallet_address()


# ---------------------------------------------------------------------------
# The order amount and the network, from the mandates bound to the agent
# ---------------------------------------------------------------------------

TRADING_TEMPLATE = "trade-limit"  # Zacto's mandate-service templates/trade-limit


def trading_plan(answer) -> dict:
    """{mandates, usd, testnet, by, error} from Zacto's GET
    /api/v1/runtime/mandates answer (decoded):
      mandates the ones in force, as the planner is shown them (name,
               summary, state); none: the agent acts on nothing;
      usd      the smallest per-order limit (max_order_cents) of the
               trade-limit mandates and trade-limit parts of combined ones,
               shown to the owner; None with none;
      testnet  some mandates list venues, and every one that does lists
               only Hyperliquid's testnet host;
      by       the mandates the amount comes from;
      error    why the answer cannot be read; then too, nothing is done.
    What is allowed Zacto decides for every action when it signs."""
    mandates = answer.get("mandates") if isinstance(answer, dict) else None
    if not isinstance(mandates, list) or not all(isinstance(m, dict) for m in mandates):
        return {"mandates": [], "usd": None, "testnet": False, "by": [],
                "error": "Zacto's answer about the mandates cannot be read"}
    active = [{"name": str(m.get("name") or ""), "summary": m.get("summary"), "state": m.get("state")}
              for m in mandates if not m.get("revoked")]
    limits = [(str(m.get("name") or ""), p.get("params") if isinstance(p.get("params"), dict) else {})
              for m in mandates if not m.get("revoked") for p in (m["parts"] if isinstance(m.get("parts"), list) else [m])
              if isinstance(p, dict) and p.get("template") == TRADING_TEMPLATE]
    amounts = {}
    for name, params in limits:
        cents = params.get("max_order_cents")
        if isinstance(cents, (int, float)) and not isinstance(cents, bool) and cents > 0:
            amounts[name] = min(cents, amounts.get(name, cents))
    venues = [p["params"]["venues"] for m in mandates if not m.get("revoked")
              for p in (m["parts"] if isinstance(m.get("parts"), list) else [m])
              if isinstance(p, dict) and isinstance(p.get("params"), dict) and p["params"].get("venues")]
    testnet = bool(venues) and all(isinstance(v, list) and {str(h).strip().lower() for h in v} == {TESTNET_HOST}
                                   for v in venues)
    if not amounts:
        return {"mandates": active, "usd": None, "testnet": testnet, "by": [], "error": None}
    low = min(amounts.values())
    return {"mandates": active, "usd": low / 100, "testnet": testnet,
            "by": sorted(n for n, c in amounts.items() if c == low), "error": None}


def mandate_plan() -> dict:
    """`trading_plan` of the mandates bound now; never raises. Mandates that
    cannot be read are an error, not the same as no trading mandate."""
    try:
        answer = zacto("GET", "/api/v1/runtime/mandates")
    except Refused as e:
        return {"mandates": [], "usd": None, "testnet": False, "by": [], "error": str(e)}
    return trading_plan(answer)


# ---------------------------------------------------------------------------
# The wallet's funds, and moving them by its owner's approval (the panel)
# ---------------------------------------------------------------------------

# The chain a user-signed action is signed under, as the SDK signs it; the
# action names it again in `signatureChainId`.
SIGNATURE_CHAIN_ID = "0x66eee"
USDC_RE = re.compile(r"\d{1,12}(?:\.\d{1,6})?")


def hyperliquid(path: str, body: dict, timeout: float = 15, testnet: bool = False):
    """POST to Hyperliquid's API (`/info` or `/exchange`) on mainnet or
    testnet; the JSON answer."""
    req = urllib.request.Request(
        f"{base_url(testnet)}{path}", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace").strip()
        raise Refused(f"Hyperliquid answered {e.code}: {detail}" if detail else f"Hyperliquid answered {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Refused(f"Hyperliquid is unreachable: {e}") from None


def usdc(amount: str) -> str | None:
    """A USDC amount as Hyperliquid takes it ("12.5", "3"), or None when it is
    not a positive decimal of at most 6 places."""
    amount = (amount or "").strip()
    if not USDC_RE.fullmatch(amount):
        return None
    whole, _, frac = amount.partition(".")
    whole, frac = whole.lstrip("0") or "0", frac.rstrip("0")
    if whole == "0" and not frac:
        return None
    return f"{whole}.{frac}" if frac else whole


def micro(amount) -> int:
    """USDC in millionths, from Hyperliquid's decimal string; 0 if unreadable.
    Digits past the sixth place are dropped."""
    text = str(amount or "0").strip()
    neg = text.startswith("-")
    whole, _, frac = text.lstrip("-").partition(".")
    if not whole.isdigit() or (frac and not frac.isdigit()):
        return 0
    value = int(whole) * 1_000_000 + int((frac + "000000")[:6])
    return -value if neg else value


def shown(micro_usdc: int) -> str:
    """Millionths of USDC as a decimal string: 12500000 -> "12.5"."""
    sign = "-" if micro_usdc < 0 else ""
    whole, frac = divmod(abs(micro_usdc), 1_000_000)
    return f"{sign}{whole}.{frac:06d}".rstrip("0").rstrip(".")


def _nonzero(size) -> bool:
    try:
        return float(size) != 0.0
    except (TypeError, ValueError):
        return False


def holdings(address: str, testnet: bool = False) -> dict:
    """What `address` holds on Hyperliquid (mainnet or testnet). USDC in
    millionths: perps (the account value), withdrawable (of perps: the rest
    is margin), spot_usdc (not on hold); positions [(coin, size)]; spot
    [(coin, total)] for the other coins."""
    perps = hyperliquid("/info", {"type": "clearinghouseState", "user": address}, testnet=testnet)
    spot = hyperliquid("/info", {"type": "spotClearinghouseState", "user": address}, testnet=testnet)
    if not isinstance(perps, dict) or not isinstance(spot, dict):
        raise Refused("Hyperliquid answered without a balance")
    positions = []
    for p in perps.get("assetPositions") or []:
        pos = (p or {}).get("position") or {}
        if pos.get("coin") and _nonzero(pos.get("szi")):
            positions.append((str(pos["coin"]), str(pos["szi"])))
    spot_usdc, other = 0, []
    for b in spot.get("balances") or []:
        b = b or {}
        coin = str(b.get("coin") or "")
        if coin == "USDC":
            spot_usdc = max(0, micro(b.get("total")) - micro(b.get("hold")))
        elif coin and _nonzero(b.get("total")):
            other.append((coin, str(b["total"])))
    return {
        "perps": micro((perps.get("marginSummary") or {}).get("accountValue")),
        "withdrawable": micro(perps.get("withdrawable")),
        "spot_usdc": spot_usdc,
        "positions": positions,
        "spot": other,
    }


def user_signed(primary_type: str, fields: list, action: dict) -> dict:
    """The EIP-712 typed data of a user-signed action, as the SDK builds it
    (hyperliquid.utils.signing.user_signed_payload)."""
    return {
        "domain": {
            "name": "HyperliquidSignTransaction",
            "version": "1",
            "chainId": int(SIGNATURE_CHAIN_ID, 16),
            "verifyingContract": "0x0000000000000000000000000000000000000000",
        },
        "types": {
            primary_type: fields,
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
        },
        "primaryType": primary_type,
        "message": {f["name"]: action[f["name"]] for f in fields},
    }


def usd_send(destination: str, amount: str, time_ms: int, testnet: bool = False) -> tuple[dict, dict]:
    """(action, typed data) sending `amount` USDC from the wallet's perps to
    `destination` on Hyperliquid, mainnet or testnet (the SDK's
    usd_transfer)."""
    action = {
        "type": "usdSend", "signatureChainId": SIGNATURE_CHAIN_ID, "hyperliquidChain": "Testnet" if testnet else "Mainnet",
        "destination": destination.lower(), "amount": amount, "time": time_ms,
    }
    return action, user_signed("HyperliquidTransaction:UsdSend", [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "destination", "type": "string"},
        {"name": "amount", "type": "string"},
        {"name": "time", "type": "uint64"},
    ], action)


def usdc_token(testnet: bool = False) -> str:
    """USDC as spotSend names it ("USDC:<tokenId>"), from the network's spot
    metadata: mainnet and testnet give it different ids."""
    meta = hyperliquid("/info", {"type": "spotMeta"}, testnet=testnet)
    tokens = meta.get("tokens") if isinstance(meta, dict) else None
    for token in tokens or []:
        if isinstance(token, dict) and token.get("name") == "USDC" and token.get("tokenId"):
            return f"USDC:{token['tokenId']}"
    raise Refused("Hyperliquid's spot metadata names no USDC")


def spot_send(destination: str, token: str, amount: str, time_ms: int, testnet: bool = False) -> tuple[dict, dict]:
    """(action, typed data) sending `amount` of spot `token` from the wallet
    to `destination` on Hyperliquid, mainnet or testnet (the SDK's
    spot_transfer)."""
    action = {
        "type": "spotSend", "signatureChainId": SIGNATURE_CHAIN_ID, "hyperliquidChain": "Testnet" if testnet else "Mainnet",
        "destination": destination.lower(), "token": token, "amount": amount, "time": time_ms,
    }
    return action, user_signed("HyperliquidTransaction:SpotSend", [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "destination", "type": "string"},
        {"name": "token", "type": "string"},
        {"name": "amount", "type": "string"},
        {"name": "time", "type": "uint64"},
    ], action)


def post_signed(action: dict, nonce: int, signature: str) -> None:
    """Posts a signed user action to `/exchange` of the network it names
    (`hyperliquidChain`); Refused with Hyperliquid's reason unless it
    answers ok."""
    answer = hyperliquid("/exchange", {
        "action": action, "nonce": nonce, "signature": split_signature(signature), "vaultAddress": None,
    }, testnet=action.get("hyperliquidChain") == "Testnet")
    if not isinstance(answer, dict) or answer.get("status") != "ok":
        reason = answer.get("response") if isinstance(answer, dict) else answer
        raise Refused(f"Hyperliquid refused it: {reason}"[:300])


def ask_approval(typed_data: dict, summary: str) -> str:
    """Asks the agent's owner, through Zacto, to approve signing
    `typed_data`; the approval's id. The console shows the owner Zacto's
    record of it, not this agent's words alone."""
    answer = zacto("POST", "/api/v1/runtime/wallet/approvals", {"typed_data": typed_data, "summary": summary})
    approval_id = answer.get("id")
    if not isinstance(approval_id, str) or not re.fullmatch(r"[0-9a-f]{32}", approval_id):
        raise Refused("Zacto answered without an approval")
    return approval_id


def approval(approval_id: str) -> dict:
    """{status: pending | approved | declined, signature?, expires_at}, or
    {status: expired} once Zacto no longer has it."""
    try:
        return zacto("GET", f"/api/v1/runtime/wallet/approvals/{approval_id}")
    except Refused as e:
        if e.code == "APPROVAL_NOT_FOUND":
            return {"status": "expired"}
        raise


def account_context(account: str, testnet: bool = False, coins: list[str] | None = None) -> dict:
    """What the planner is shown of the account and the market (stdlib): the
    account's perps (value, withdrawable, positions with leverage), its spot
    balances, its open orders, and for each coin it holds, has orders in or
    is asked about, the mid price, size step and maximum leverage."""
    perps = hyperliquid("/info", {"type": "clearinghouseState", "user": account}, testnet=testnet)
    spot = hyperliquid("/info", {"type": "spotClearinghouseState", "user": account}, testnet=testnet)
    orders = hyperliquid("/info", {"type": "frontendOpenOrders", "user": account}, testnet=testnet)
    meta = hyperliquid("/info", {"type": "meta"}, testnet=testnet)
    mids = hyperliquid("/info", {"type": "allMids"}, testnet=testnet)
    if not all(isinstance(x, dict) for x in (perps, spot, meta, mids)) or not isinstance(orders, list):
        raise Refused("Hyperliquid answered without the account's state")
    positions = []
    for p in perps.get("assetPositions") or []:
        pos = (p or {}).get("position") or {}
        if pos.get("coin") and _nonzero(pos.get("szi")):
            positions.append({k: pos.get(k) for k in ("coin", "szi", "entryPx", "positionValue", "unrealizedPnl",
                                                       "liquidationPx", "marginUsed", "leverage")})
    open_orders = [{k: o.get(k) for k in ("coin", "side", "sz", "limitPx", "oid", "orderType", "triggerPx",
                                          "isTrigger", "reduceOnly", "tif")}
                   for o in orders[:50] if isinstance(o, dict)]
    wanted = {c.upper() for c in coins or []} | {p["coin"].upper() for p in positions} \
        | {str(o["coin"]).upper() for o in open_orders if o.get("coin")}
    markets = {}
    for asset in meta.get("universe") or []:
        name = str((asset or {}).get("name") or "")
        if name.upper() in wanted and not asset.get("isDelisted"):
            markets[name] = {"mid": mids.get(name), "szDecimals": asset.get("szDecimals"),
                             "maxLeverage": asset.get("maxLeverage"), "onlyIsolated": bool(asset.get("onlyIsolated"))}
    return {
        "network": "testnet" if testnet else "mainnet",
        "account": account,
        "perps": {"accountValue": (perps.get("marginSummary") or {}).get("accountValue"),
                  "withdrawable": perps.get("withdrawable"), "positions": positions},
        "spot": [{k: b.get(k) for k in ("coin", "total", "hold")} for b in spot.get("balances") or [] if isinstance(b, dict)],
        "open_orders": open_orders,
        "markets": markets,
    }


# ---------------------------------------------------------------------------
# Running a plan: the SDK's Exchange methods, every signature by Zacto
# ---------------------------------------------------------------------------

# Exchange methods that are not an action a plan sends: set_expires_after
# only sets a field, and approve_agent makes a new key here, in the agent,
# which it could not keep (a plan approves a key by `raw`, naming it).
NOT_ACTIONS = {"set_expires_after", "approve_agent"}
MAX_STEPS = 20
MAX_WAIT_SECONDS = 6 * 3600  # all of one plan's waits together

# Hyperliquid's user-signed actions, by type: the EIP-712 primary type, the
# SDK's field list (a name in hyperliquid.utils.signing, or the fields), and
# the field that is the action's nonce.
USER_SIGNED = {
    "usdSend": ("UsdSend", "USD_SEND_SIGN_TYPES", "time"),
    "spotSend": ("SpotSend", "SPOT_TRANSFER_SIGN_TYPES", "time"),
    "withdraw3": ("Withdraw", "WITHDRAW_SIGN_TYPES", "time"),
    "usdClassTransfer": ("UsdClassTransfer", "USD_CLASS_TRANSFER_SIGN_TYPES", "nonce"),
    "sendAsset": ("SendAsset", "SEND_ASSET_SIGN_TYPES", "nonce"),
    "userDexAbstraction": ("UserDexAbstraction", "USER_DEX_ABSTRACTION_SIGN_TYPES", "nonce"),
    "userSetAbstraction": ("UserSetAbstraction", "USER_SET_ABSTRACTION_SIGN_TYPES", "nonce"),
    "tokenDelegate": ("TokenDelegate", "TOKEN_DELEGATE_TYPES", "nonce"),
    "convertToMultiSigUser": ("ConvertToMultiSigUser", "CONVERT_TO_MULTI_SIG_USER_SIGN_TYPES", "nonce"),
    "approveAgent": ("ApproveAgent", [
        {"name": "hyperliquidChain", "type": "string"}, {"name": "agentAddress", "type": "address"},
        {"name": "agentName", "type": "string"}, {"name": "nonce", "type": "uint64"}], "nonce"),
    "approveBuilderFee": ("ApproveBuilderFee", [
        {"name": "hyperliquidChain", "type": "string"}, {"name": "maxFeeRate", "type": "string"},
        {"name": "builder", "type": "address"}, {"name": "nonce", "type": "uint64"}], "nonce"),
}


def check_step(step, methods: dict) -> tuple[str, dict]:
    """(method, args) of one plan step, or Refused: a method the SDK's
    Exchange sends (`methods`), `raw` ({"action": ...}) or `wait`
    ({"seconds": ...}), with its arguments as an object."""
    if not isinstance(step, dict) or not isinstance(step.get("method"), str):
        raise Refused("a step without a method")
    name, args = step["method"], step.get("args", {})
    if not isinstance(args, dict):
        raise Refused(f"{name}: its arguments are not an object")
    if name == "raw":
        if not isinstance(args.get("action"), dict) or not isinstance(args["action"].get("type"), str):
            raise Refused("raw: an action with a type is needed")
    elif name == "wait":
        seconds = args.get("seconds")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= MAX_WAIT_SECONDS:
            raise Refused(f"wait: seconds from 1 to {MAX_WAIT_SECONDS}")
    elif name not in methods:
        raise Refused(f"{name} is not something Hyperliquid's SDK sends")
    return name, args


def check_plan(steps, methods: dict) -> list[tuple[str, dict]]:
    """Every step checked before any is sent; the waits at most MAX_WAIT_SECONDS together."""
    if not isinstance(steps, list) or len(steps) > MAX_STEPS:
        raise Refused(f"a plan is a list of at most {MAX_STEPS} steps")
    checked = [check_step(s, methods) for s in steps]
    if sum(a["seconds"] for n, a in checked if n == "wait") > MAX_WAIT_SECONDS:
        raise Refused(f"a plan waits at most {MAX_WAIT_SECONDS} seconds in all")
    return checked


def price(px: float, sz_decimals: int, spot: bool) -> float:
    """A price Hyperliquid takes: 5 significant figures, and at most 6 (perps)
    or 8 (spot) decimals less the size decimals (as the SDK's market orders
    round theirs)."""
    return round(float(f"{px:.5g}"), (8 if spot else 6) - sz_decimals)


def size(sz: float, sz_decimals: int) -> float:
    """A size Hyperliquid takes: rounded down to the coin's step."""
    step = 10**sz_decimals
    return math.floor(sz * step + 1e-9) / step


def tidy(args, steps_of) -> object:
    """`args` with every size and price of an order rounded as Hyperliquid
    takes them. `steps_of(coin)` is (sz_decimals, spot) or None for a coin
    it does not know, whose numbers are left as they are."""
    if isinstance(args, list):
        return [tidy(a, steps_of) for a in args]
    if not isinstance(args, dict):
        return args
    out = {k: tidy(v, steps_of) for k, v in args.items()}
    coin = out.get("coin") if isinstance(out.get("coin"), str) else out.get("name")
    known = steps_of(coin) if isinstance(coin, str) else None
    if known:
        decimals, spot = known
        for key in ("sz",):
            if isinstance(out.get(key), (int, float)) and not isinstance(out[key], bool):
                out[key] = size(out[key], decimals)
        for key in ("limit_px", "px"):
            if isinstance(out.get(key), (int, float)) and not isinstance(out[key], bool):
                out[key] = price(out[key], decimals, spot)
        trigger = (out.get("order_type") or {}).get("trigger") if isinstance(out.get("order_type"), dict) else None
        if isinstance(trigger, dict) and isinstance(trigger.get("triggerPx"), (int, float)):
            trigger["triggerPx"] = price(trigger["triggerPx"], decimals, spot)
    return out


def outcome(sent) -> tuple[bool, str]:
    """(ok, what happened) from one SDK answer: each order's fill, resting
    order or error, else Hyperliquid's answer."""
    sent = sent if isinstance(sent, dict) else {"response": sent}
    response = sent.get("response")
    data = response.get("data") if isinstance(response, dict) else None
    statuses = data.get("statuses") if isinstance(data, dict) else None
    if sent.get("status") != "ok":
        return False, str(response)[:300]
    if not isinstance(statuses, list) or not statuses:
        return True, "done"
    said, ok = [], True
    for status in statuses:
        if isinstance(status, dict) and "error" in status:
            ok = False
            said.append(f"error: {status['error']}")
        elif isinstance(status, dict) and "filled" in status:
            fill = status["filled"] or {}
            said.append(f"filled {fill.get('totalSz')} at {fill.get('avgPx')}")
        elif isinstance(status, dict) and "resting" in status:
            said.append(f"resting, order {(status['resting'] or {}).get('oid')}")
        else:
            said.append(str(status))
    return ok, "; ".join(said)[:300]


def allowed_by(answer: dict) -> str:
    names = [d.get("mandate") for d in answer.get("decisions") or [] if d.get("mandate")]
    return "allowed by " + ", ".join(names) if names else "allowed"


def jsonable(value):
    """Typed data as JSON: bytes as 0x-hex."""
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


class RemoteSigner:
    """The wallet the SDK's Exchange is given. The key is held in Privy, never
    here: the SDK reads only `.address`. Every L1 action comes to
    `sign_l1_action` (in place of hyperliquid.exchange.sign_l1_action) and
    every user-signed one to `sign_inner` (in place of
    hyperliquid.utils.signing.sign_inner); each is sent to Zacto, which signs
    only what every mandate bound to the agent allows. Anything else the SDK
    would sign comes to `sign_message`, and is refused."""

    def __init__(self, address: str):
        self.address = address
        self.why = ""

    def sign_message(self, *_args, **_kwargs):
        raise Refused("this agent signs only through Zacto")

    def _sign(self, body: dict) -> dict:
        answer = zacto("POST", "/api/v1/runtime/wallet/sign", body)
        sig = answer.get("signature")
        if not sig:
            raise Refused("Zacto returned no signature")
        self.why = allowed_by(answer)
        return split_signature(sig)

    def sign_l1_action(self, wallet, action, active_pool, nonce, expires_after, is_mainnet):
        from hyperliquid.utils.signing import action_hash, construct_phantom_agent, l1_payload

        if wallet is not self:
            raise Refused("another wallet's action")
        typed = l1_payload(construct_phantom_agent(action_hash(action, active_pool, nonce, expires_after), is_mainnet))
        return self._sign({"typed_data": jsonable(typed), "payload": payload(action, nonce, active_pool, expires_after)})

    def sign_inner(self, wallet, data):
        if wallet is not self:
            raise Refused("another wallet's action")
        return self._sign({"typed_data": jsonable(data)})


def action_methods(exchange_class, api_class) -> dict:
    """The SDK Exchange's methods a plan may call: name -> signature."""
    import inspect

    return {
        name: str(inspect.signature(fn)).replace("(self, ", "(").replace("(self)", "()")
        for name, fn in inspect.getmembers(exchange_class, inspect.isfunction)
        if not name.startswith("_") and not hasattr(api_class, name) and name not in NOT_ACTIONS
    }


def send_raw(exchange, action: dict, is_mainnet: bool):
    """An exchange action as Hyperliquid's API takes it, signed by Zacto and
    posted: user-signed by its type (USER_SIGNED), else as an L1 action."""
    import hyperliquid.exchange as sdk_exchange
    import hyperliquid.utils.signing as sdk_signing

    action, nonce = dict(action), sdk_signing.get_timestamp_ms()
    if action["type"] in USER_SIGNED:
        primary, fields, nonce_key = USER_SIGNED[action["type"]]
        fields = getattr(sdk_signing, fields) if isinstance(fields, str) else fields
        action.setdefault(nonce_key, nonce)
        nonce = action[nonce_key]
        signature = sdk_signing.sign_user_signed_action(
            exchange.wallet, action, fields, f"HyperliquidTransaction:{primary}", is_mainnet)
    else:
        signature = sdk_exchange.sign_l1_action(
            exchange.wallet, action, exchange.vault_address, nonce, exchange.expires_after, is_mainnet)
    return exchange._post_action(action, signature, nonce)


def run_plan(steps, testnet: bool = False, say=print) -> dict:
    """Runs a plan's steps in order, each signed by Zacto, stopping at the
    first that is refused or fails; `say` is given one JSON object per step
    as it ends. {"ok", "message"}."""
    import time

    import hyperliquid.exchange as sdk_exchange
    import hyperliquid.utils.signing as sdk_signing
    from hyperliquid.api import API
    from hyperliquid.exchange import Exchange
    from hyperliquid.utils.types import Cloid

    try:
        checked = check_plan(steps, action_methods(Exchange, API))
        signer = RemoteSigner(wallet_address())
    except Refused as e:
        return {"ok": False, "message": str(e)}
    if not checked:
        return {"ok": True, "message": "nothing to do"}
    exchange = Exchange(signer, base_url(testnet), account_address=ACCOUNT or None)
    info = exchange.info

    def steps_of(coin):
        try:
            asset = info.name_to_asset(coin)
        except (KeyError, TypeError):
            return None
        return info.asset_to_sz_decimals.get(asset, 0), 10000 <= asset < 100000

    def cloids(value):
        if isinstance(value, dict):
            return {k: Cloid.from_str(v) if k == "cloid" and isinstance(v, str) else cloids(v) for k, v in value.items()}
        if isinstance(value, list):
            return [cloids(v) for v in value]
        return value

    saved = (sdk_exchange.sign_l1_action, sdk_signing.sign_inner)
    sdk_exchange.sign_l1_action, sdk_signing.sign_inner = signer.sign_l1_action, signer.sign_inner
    done = 0
    try:
        for name, args in checked:
            if name == "wait":
                time.sleep(args["seconds"])
                ok, text = True, f"waited {args['seconds']:g} s"
            else:
                signer.why = ""
                try:
                    if name == "raw":
                        sent = send_raw(exchange, args["action"], not testnet)
                    else:
                        sent = getattr(exchange, name)(**cloids(tidy(args, steps_of)))
                    ok, text = outcome(sent)
                except Refused as e:
                    ok, text = False, f"not signed: {e}"
                except Exception as e:  # the SDK's own errors: a bad argument, an unknown coin
                    ok, text = False, f"{type(e).__name__}: {e}"[:300]
                if ok and signer.why:
                    text += f" ({signer.why})"
            say(json.dumps({"step": name, "ok": ok, "message": text}))
            if not ok:
                break
            done += 1
    finally:
        sdk_exchange.sign_l1_action, sdk_signing.sign_inner = saved
    if done == len(checked):
        return {"ok": True, "message": f"{done} of {len(checked)} steps done"}
    return {"ok": False, "message": f"{done} of {len(checked)} steps done; the rest were not sent"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("wallet")
    sub.add_parser("methods", help="the SDK Exchange's methods a plan may call")
    run = sub.add_parser("run", help="run the plan on stdin: {\"steps\": [...]}")
    run.add_argument("--testnet", action="store_true", help="on Hyperliquid's testnet")
    args = parser.parse_args(argv)
    try:
        if args.command == "wallet":
            result = {"ok": True, "address": wallet_address(), "account": trading_account()}
        elif args.command == "methods":
            from hyperliquid.api import API
            from hyperliquid.exchange import Exchange

            result = {"ok": True, "methods": action_methods(Exchange, API)}
        else:
            plan = json.loads(sys.stdin.read() or "{}")
            result = run_plan(plan.get("steps") if isinstance(plan, dict) else None, args.testnet,
                              say=lambda line: print(line, flush=True))
    except Exception as e:  # one JSON line, whatever happens
        result = {"ok": False, "message": f"{type(e).__name__}: {e}"[:500]}
    print(json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
