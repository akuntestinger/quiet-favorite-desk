"""Quiet Favorite Desk — live prediction-market bot for predicted-predictions-week-01.

Stdlib only. Runs outside the make.fun sandbox against https://api.predicted.gg.
predicted.gg serves no market prices, so quotes come from Polymarket's public
Gamma + CLOB APIs (same source the official starter uses); the tradable
universe, account, positions and orders all go through predicted.gg, and only
asset_class="prediction" orders are ever placed.

Strategy (MPPM gamma=10: steady, tiny variance beats lottery variance):
  1. Arbitrage first: scan open YES/NO pairs; when ask_YES + ask_NO <= 0.99 on
     the same market, buy equal quantities of both sides, deploying at most
     20% of equity per market, at most 3 markets. The pair pays $1 at
     resolution whatever happens, so the edge is locked in at entry.
  2. Favorite-convergence fallback: diversified favorites priced 0.92-0.96,
     12 positions x 0.5% of equity (topped up so total entry fills >= 12 even
     when arbitrage fills part of the book), most liquid first, preferring
     markets that resolve on or before the race deadline.
  3. Exits for favorites: take profit at bid >= 0.985, stop at bid <= 0.86.
     Arbitrage pairs are held (selling one leg would break the lock).
  4. Flatten: sell everything still held from 2027-01-02 18:00 UTC, except a
     contract bidding >= 0.97 that resolves before the 23:47 UTC deadline
     (avoids paying the exit spread hours before a near-certain $1).

Every race order is tagged client_order_id "mf1.<commit8>.<n>" with a
persistent monotonic counter. Runs are idempotent: held positions and the
local state file prevent re-buying a market, and --once runs a single cycle.
An accepted order is NOT counted as a fill: filled_qty is verified from the
order response and, when that is missing/non-terminal, by polling
GET /v1/orders; only a verified fill >= min_qty enters state.bought /
entry_fills. Accepted-but-unverified orders are kept as pending (blocking
re-entry) and reconciled at the start of the next cycle. Live runs take an
exclusive fcntl lock next to the state file, so an overlapping cron run
exits cleanly instead of double-buying. Polymarket token order is taken
from the market's outcomes field, never assumed. Arbitrage quantity is
capped so one leg cannot breach the 25%-of-equity order cap (or available
cash) even if it fills near $1 when the quoted ask sum is absurdly small.

Environment (never commit keys):
  CT_API_KEY     API key for the bound predicted.gg agent (required unless
                 --dry-run without a key, which only previews Polymarket)
  COMMIT8        First 8 hex chars of the submitted commit (RACE_COMMIT8 also
                 accepted)
  CT_API_URL / PREDICTED_API_URL   API base (default https://api.predicted.gg)
  BOT_STATE      State file path (default bot-state.json next to this file;
                 live lock is BOT_STATE + ".lock")
  POLL_INTERVAL_SEC                Loop interval (default 900)
  FILL_POLL_ATTEMPTS / FILL_POLL_INTERVAL_SEC
                 GET /v1/orders fill-verification polls (default 3 x 1s)

Usage:
  python3 bot.py --once --dry-run   # preview planned orders, place nothing
  python3 bot.py --once             # one live cycle (cron-friendly)
  python3 bot.py                    # loop every POLL_INTERVAL_SEC
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
try:
    import fcntl
except ImportError:  # non-POSIX fallback: run without the inter-run lock
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

ASSET_CLASS = "prediction"
TIME_IN_FORCE = "gtc"
USER_AGENT = "predicted-predictions-week-01-quiet-favorite-desk"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")

# Strategy constants (frozen before the first fill; see README).
ARB_MAX_SUM = 0.99          # buy both sides only at or below this combined ask
ARB_DEPLOY_FRAC = 0.20      # max equity deployed per arbitrage market
ARB_MAX_MARKETS = 3
FAV_MIN_ASK = 0.92
FAV_MAX_ASK = 0.96
FAV_POSITIONS = 12
FAV_FRAC = 0.005            # 0.5% of equity per favorite
FAV_MAX_SPREAD = 0.02
ARB_MAX_SPREAD = 0.03
EXIT_BID = 0.985
STOP_BID = 0.86
MIN_ENTRY_FILLS = 12        # gate is 10 window fills; keep a buffer
FLATTEN_AT = datetime(2027, 1, 2, 18, 0, tzinfo=timezone.utc).timestamp()
DEADLINE_AT = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc).timestamp()
HOLD_BID = 0.97             # flatten exception threshold (see docstring)
GAMMA_PAGES = 10            # 10 x 100 most-traded Polymarket markets scanned
QTY_DECIMALS = 2
# Fill verification / risk guards (strategy constants above are unchanged).
ORDER_CAP_FRAC = 0.25       # rules: one opening order <= 25% of equity
CAP_BUFFER = 0.99           # stay strictly inside the cap / cash
MIN_FILL_FRAC = 0.5         # a buy counts only if filled_qty >= 50% of target
ARB_EQUAL_FRAC = 0.99       # legs within 1% count as an equal pair
SELL_FILLED_FRAC = 0.99     # a sell counts as done at >= 99% of its qty
TERMINAL_STATUSES = {
    "filled", "complete", "completed", "done", "rejected", "cancelled",
    "canceled", "expired", "failed", "error",
}


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def http_json(url: str, payload: Any = None, api_key: str = "", timeout: int = 20) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = Request(url, data=data, method="POST" if data is not None else "GET", headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url.split('?')[0]}: {body[:300]}") from exc


class Predicted:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base = base_url.rstrip("/")
        self.key = api_key

    def get(self, path: str) -> Any:
        return http_json(f"{self.base}{path}", api_key=self.key)

    def account(self) -> dict[str, Any]:
        return self.get("/v1/account")

    def positions(self) -> list[dict[str, Any]]:
        doc = self.get("/v1/positions")
        return doc.get("items", []) if isinstance(doc, dict) else []

    def open_prediction_symbols(self) -> set[str]:
        """All tradable, not close-only, open prediction symbols (paginated)."""
        symbols: set[str] = set()
        cursor = ""
        while True:
            path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
            if cursor:
                path += f"&cursor={quote(cursor, safe='')}"
            page = self.get(path)
            for item in page.get("items", []):
                if item.get("tradable") and not item.get("close_only"):
                    symbols.add(str(item["symbol"]))
            cursor = page.get("next_cursor") if page.get("has_more") else ""
            if not cursor:
                return symbols

    def place(self, order: dict[str, Any]) -> dict[str, Any]:
        assert order["asset_class"] == ASSET_CLASS, "purity: prediction only"
        return http_json(f"{self.base}/v1/orders", payload=order, api_key=self.key)

    def orders(self, limit: int = 100, max_pages: int = 5) -> list[dict[str, Any]]:
        """Recent orders (GET /v1/orders), for filled_qty verification."""
        items: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(max_pages):
            path = f"/v1/orders?limit={limit}"
            if cursor:
                path += f"&cursor={quote(cursor, safe='')}"
            page = self.get(path)
            if isinstance(page, list):
                items.extend(x for x in page if isinstance(x, dict))
                break
            if not isinstance(page, dict):
                break
            items.extend(x for x in page.get("items", []) if isinstance(x, dict))
            cursor = page.get("next_cursor") if page.get("has_more") else ""
            if not cursor:
                break
        return items


# --- Order-result parsing: accepted is not filled -----------------------------

def _as_float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _first_float(docs: list[dict[str, Any]], keys: tuple[str, ...]) -> float | None:
    for doc in docs:
        for key in keys:
            if key in doc:
                out = _as_float(doc.get(key))
                if out is not None:
                    return out
    return None


@dataclass
class OrderResult:
    accepted: bool
    symbol: str
    side: str
    client_order_id: str = ""
    order_id: str = ""
    status: str = ""
    filled_qty: float | None = None   # None = unknown, never counted as a fill
    avg_price: float | None = None
    expected_qty: float | None = None
    min_qty: float = 0.0

    @property
    def terminal(self) -> bool:
        return self.status.strip().lower() in TERMINAL_STATUSES

    @property
    def verified_fill(self) -> bool:
        """Real fill of at least min_qty (partial below min does not count)."""
        return self.filled_qty is not None and self.filled_qty >= self.min_qty - 1e-9

    @property
    def pending(self) -> bool:
        """Accepted but not yet verified/terminal: reconcile next cycle."""
        return self.accepted and not self.terminal and not self.verified_fill


def parse_order_doc(doc: Any, symbol: str, side: str,
                    expected_qty: float | None = None, min_qty: float = 0.0,
                    client_order_id: str = "") -> OrderResult:
    """Extract status/filled_qty/avg price from a POST or GET order document.

    Accepts {order: {...}, receipt: {...}}, a flat order dict, or an item
    from GET /v1/orders. Unknown filled_qty stays None.
    """
    top = doc if isinstance(doc, dict) else {}
    order = top.get("order") if isinstance(top.get("order"), dict) else top
    receipt = top.get("receipt") if isinstance(top.get("receipt"), dict) else {}
    docs = [order, receipt, top]
    filled = _first_float(docs, ("filled_qty", "filledQty", "filled_quantity",
                                 "executed_qty", "filled"))
    avg = _first_float(docs, ("avg_fill_price", "average_fill_price",
                              "filled_avg_price", "avg_price", "fill_price",
                              "average_price"))
    if avg is None and filled:
        notional = _first_float(docs, ("filled_notional", "filled_amount",
                                       "filled_cost", "cost"))
        if notional is not None:
            avg = notional / filled
    status = str(order.get("status") or receipt.get("status")
                 or top.get("status") or "")
    if filled is None and status.strip().lower() in ("filled", "complete",
                                                      "completed", "done"):
        # Terminal-filled without a qty field: credit the expected qty (for a
        # notional order the caller passes its ask-based estimate).
        filled = expected_qty if expected_qty is not None else min_qty
    return OrderResult(
        accepted=True, symbol=symbol, side=side,
        client_order_id=str(order.get("client_order_id")
                            or top.get("client_order_id") or client_order_id),
        order_id=str(order.get("order_id") or order.get("id")
                     or receipt.get("order_id") or top.get("order_id") or ""),
        status=status, filled_qty=filled, avg_price=avg,
        expected_qty=expected_qty, min_qty=min_qty,
    )


def find_order(items: list[dict[str, Any]], order_id: str,
               client_order_id: str) -> dict[str, Any] | None:
    for item in items:
        doc = item.get("order") if isinstance(item.get("order"), dict) else item
        if order_id and str(doc.get("order_id") or doc.get("id") or "") == order_id:
            return item
        if client_order_id and str(doc.get("client_order_id") or "") == client_order_id:
            return item
    return None


# --- Polymarket public quotes (predicted.gg sends no prices) -----------------

def contract_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg's symbol for one side of a Polymarket market (starter logic)."""
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


def outcome_side_index(market: dict[str, Any]) -> dict[str, int] | None:
    """Map YES/NO to token indexes via the market's outcomes field.

    Token order is never assumed: outcomes may be ["Yes", "No"] or reversed
    ["No", "Yes"] (list or JSON string). Anything else (missing, Up/Down,
    team names, duplicates) returns None and the market is skipped, because
    the predicted.gg symbol names the YES/NO side explicitly.
    """
    outcomes = market.get("outcomes")
    if isinstance(outcomes, str):
        try:
            outcomes = json.loads(outcomes)
        except ValueError:
            return None
    if not isinstance(outcomes, list) or len(outcomes) != 2:
        return None
    index: dict[str, int] = {}
    for i, label in enumerate(outcomes):
        name = str(label).strip().lower()
        side = {"yes": "YES", "y": "YES", "true": "YES",
                "no": "NO", "n": "NO", "false": "NO"}.get(name)
        if side is None or side in index:
            return None
        index[side] = i
    return index if set(index) == {"YES", "NO"} else None


def scan_markets() -> dict[str, dict[str, Any]]:
    """base -> {YES: {...}, NO: {...}} for the most-traded open Polymarket markets.

    Each side: symbol, token, volume24hr, ends_at (epoch, 0 if unknown).
    YES/NO token mapping follows each market's outcomes field (see
    outcome_side_index); markets without a clear Yes/No outcome pair are
    skipped rather than guessed.
    """
    markets: dict[str, dict[str, Any]] = {}
    skipped_outcomes = 0
    for page in range(GAMMA_PAGES):
        url = (
            "https://gamma-api.polymarket.com/markets?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit=100&offset={page * 100}"
        )
        batch = http_json(url)
        if not isinstance(batch, list) or not batch:
            break
        for market in batch:
            tokens = market.get("positionIds" if market.get("version") == "v2" else "clobTokenIds") or []
            if isinstance(tokens, str):
                tokens = json.loads(tokens)
            slug = market.get("slug")
            if not slug or len(tokens) != 2:
                continue
            side_index = outcome_side_index(market)
            if side_index is None:
                skipped_outcomes += 1
                continue
            ends_at = 0.0
            if market.get("endDate"):
                try:
                    ends_at = datetime.fromisoformat(str(market["endDate"]).replace("Z", "+00:00")).timestamp()
                except ValueError:
                    ends_at = 0.0
            sides: dict[str, Any] = {}
            for side in ("YES", "NO"):
                token = tokens[side_index[side]]
                sides[side] = {
                    "symbol": contract_symbol(slug, side, str(token)),
                    "token": str(token),
                    "volume": float(market.get("volume24hr") or 0.0),
                    "ends_at": ends_at,
                }
            markets[sides["YES"]["symbol"].removesuffix("_YES.POLYMARKET")] = sides
        if len(batch) < 100:
            break
    if skipped_outcomes:
        log(f"scan: skipped {skipped_outcomes} markets without a clear Yes/No outcomes pair")
    return markets


def fetch_books(tokens: list[str]) -> dict[str, tuple[float, float]]:
    """token -> (best bid, best ask); tokens missing either side are omitted."""
    books: dict[str, tuple[float, float]] = {}
    for i in range(0, len(tokens), 100):
        chunk = tokens[i : i + 100]
        for doc in http_json("https://clob.polymarket.com/books", [{"token_id": t} for t in chunk]):
            bids = [float(level["price"]) for level in doc.get("bids") or []]
            asks = [float(level["price"]) for level in doc.get("asks") or []]
            if bids and asks:
                books[doc["asset_id"]] = (max(bids), min(asks))
    return books


# --- State (idempotency + monotonic order counter) ----------------------------

class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.seq = int(time.time())  # never reuse a client_order_id after restart
        self.kinds: dict[str, str] = {}   # symbol -> "arb" | "favorite"
        # bought = symbols with a VERIFIED fill >= min_qty only (entry fills).
        self.bought: list[str] = []
        # pending = accepted/intended orders not yet verified or terminal:
        # symbol -> {side, kind, client_order_id, order_id, min_qty,
        #            expected_qty, keep_kind, ts}. Blocks re-entry and
        # duplicate sells until reconciled against GET /v1/orders.
        self.pending: dict[str, dict[str, Any]] = {}
        if path.exists():
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                self.seq = max(self.seq, int(doc.get("seq", 0)))
                self.kinds = dict(doc.get("kinds", {}))
                self.bought = list(doc.get("bought", []))
                pending = doc.get("pending", {})
                self.pending = dict(pending) if isinstance(pending, dict) else {}
            except (ValueError, OSError) as exc:
                log(f"state file unreadable ({exc}); starting fresh with seq={self.seq}")

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"seq": self.seq, "kinds": self.kinds,
                        "bought": self.bought, "pending": self.pending},
                       indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def next_tag(self, commit8: str) -> str:
        self.seq += 1
        self.save()  # persist before placing, so a crash cannot reuse the tag
        return f"mf1.{commit8}.{self.seq}"


def floor_qty(qty: float) -> str:
    scale = 10**QTY_DECIMALS
    return f"{math.floor(qty * scale + 1e-9) / scale:.{QTY_DECIMALS}f}"


def format_qty(qty: float) -> str:
    """Exact filled-qty text for an unwind (no 2-decimal dust left behind)."""
    return f"{round(qty, 8):.8f}".rstrip("0").rstrip(".") or "0"


def arb_qty(equity: float, total_ask: float, cash: float | None = None) -> float:
    """Equal-leg arbitrage quantity, guarded against absurdly small asks.

    Base sizing deploys ARB_DEPLOY_FRAC of equity at the quoted sum, but a
    stale/tiny total_ask (e.g. 0.10) would imply a huge contract count whose
    leg, filling near $1, breaches the 25%-of-equity order cap and cash.
    So qty is also capped at (25% of equity, buffered) per leg at a $1 fill,
    and, when cash is known, at half of cash (both legs filling near $1
    must still be affordable, so leg 2 cannot fail for cash after leg 1).
    """
    if equity <= 0 or total_ask <= 0 or not math.isfinite(total_ask):
        return 0.0
    qty = equity * ARB_DEPLOY_FRAC / total_ask
    qty = min(qty, equity * ORDER_CAP_FRAC * CAP_BUFFER)  # per-leg $1 worst case
    if cash is not None and math.isfinite(cash):
        qty = min(qty, max(0.0, cash) * CAP_BUFFER / 2.0)
    return float(floor_qty(qty))


def acquire_state_lock(state_path: Path) -> Any | None:
    """Exclusive inter-run lock at <state>.lock; None if another run holds it.

    The caller keeps the returned handle open for the whole process; the
    lock is released by closing it / process exit. A second live run gets
    None and must exit cleanly without placing orders.
    """
    if fcntl is None:
        log("fcntl unavailable; running without inter-run lock")
        return object()  # sentinel: proceed, nothing to release
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(str(state_path) + ".lock")
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


class Bot:
    def __init__(self, api: Predicted | None, commit8: str, state: State, dry_run: bool) -> None:
        self.api = api
        self.commit8 = commit8
        self.state = state
        self.dry_run = dry_run
        self.planned: list[dict[str, Any]] = []
        self.poll_attempts = max(0, int(os.environ.get("FILL_POLL_ATTEMPTS", "3")))
        self.poll_interval = max(0.0, float(os.environ.get("FILL_POLL_INTERVAL_SEC", "1")))

    # -- fill verification ---------------------------------------------------

    def _verify(self, result: OrderResult) -> OrderResult:
        """Poll GET /v1/orders until filled_qty is known/terminal (bounded)."""
        if self.api is None or result.terminal:
            return result
        expected = result.expected_qty
        if (result.filled_qty is not None and expected is not None
                and result.filled_qty >= expected * ARB_EQUAL_FRAC):
            return result  # already (near-)fully filled in the response
        for _ in range(self.poll_attempts):
            if self.poll_interval:
                time.sleep(self.poll_interval)
            try:
                items = self.api.orders()
            except (RuntimeError, OSError) as exc:
                log(f"fill poll failed for {result.symbol}: {exc}")
                break
            found = find_order(items, result.order_id, result.client_order_id)
            if found is None:
                continue
            polled = parse_order_doc(found, result.symbol, result.side,
                                     expected_qty=expected,
                                     min_qty=result.min_qty,
                                     client_order_id=result.client_order_id)
            if polled.filled_qty is not None:
                result.filled_qty = polled.filled_qty
            if polled.avg_price is not None:
                result.avg_price = polled.avg_price
            if polled.status:
                result.status = polled.status
            if polled.order_id:
                result.order_id = polled.order_id
            if result.terminal or (expected is not None
                                   and result.filled_qty is not None
                                   and result.filled_qty >= expected * ARB_EQUAL_FRAC):
                break
        return result

    def _apply(self, result: OrderResult, kind: str, keep_kind: bool = False) -> None:
        """Persist the consequence of a verified/pending/terminal result.

        Buy: state.bought (entry fills) only on a verified fill >= min_qty;
        pending stays pending; a terminal partial below min_qty is not
        counted (its dust position still blocks the base via held/kinds).
        Sell: kind is dropped only on a verified (near-)full sell, unless
        keep_kind (arb excess unwind, where the pair remains).
        """
        symbol = result.symbol
        if result.side == "buy":
            if kind:
                self.state.kinds[symbol] = kind
            if result.verified_fill and symbol not in self.state.bought:
                self.state.bought.append(symbol)
            if result.pending:
                self.state.pending[symbol] = {
                    "side": "buy", "kind": kind, "keep_kind": keep_kind,
                    "client_order_id": result.client_order_id,
                    "order_id": result.order_id, "min_qty": result.min_qty,
                    "expected_qty": result.expected_qty, "ts": time.time(),
                }
            else:
                self.state.pending.pop(symbol, None)
                if result.terminal and not result.filled_qty:
                    self.state.kinds.pop(symbol, None)  # nothing was bought
        else:  # sell
            if result.pending:
                self.state.pending[symbol] = {
                    "side": "sell", "kind": kind, "keep_kind": keep_kind,
                    "client_order_id": result.client_order_id,
                    "order_id": result.order_id, "min_qty": result.min_qty,
                    "expected_qty": result.expected_qty, "ts": time.time(),
                }
            else:
                self.state.pending.pop(symbol, None)
                if result.verified_fill and not keep_kind:
                    self.state.kinds.pop(symbol, None)
        self.state.save()

    def reconcile_pending(self) -> None:
        """Re-check pending orders against GET /v1/orders at cycle start."""
        if self.api is None or self.dry_run or not self.state.pending:
            return
        try:
            items = self.api.orders()
        except (RuntimeError, OSError) as exc:
            log(f"pending reconcile failed: {exc}; keeping {len(self.state.pending)} pending")
            return
        for symbol, pend in list(self.state.pending.items()):
            found = find_order(items, str(pend.get("order_id") or ""),
                               str(pend.get("client_order_id") or ""))
            if found is None:
                log(f"pending {pend.get('side')} {symbol} not in GET /v1/orders yet; keeping")
                continue
            result = parse_order_doc(
                found, symbol, str(pend.get("side") or "buy"),
                expected_qty=_as_float(pend.get("expected_qty")),
                min_qty=_as_float(pend.get("min_qty")) or 0.0,
                client_order_id=str(pend.get("client_order_id") or ""))
            log(f"reconciled pending {result.side} {symbol}: status={result.status or '?'} "
                f"filled_qty={result.filled_qty}")
            self._apply(result, str(pend.get("kind") or ""),
                        keep_kind=bool(pend.get("keep_kind")))

    # -- order submission ------------------------------------------------------

    def submit(self, order: dict[str, Any], why: str, kind: str = "",
               min_qty: float = 0.0, expected_qty: float | None = None,
               keep_kind: bool = False) -> OrderResult:
        symbol, side = str(order["symbol"]), str(order["side"])
        if self.dry_run or self.api is None:  # preview; never consume live counter
            self.state.seq += 1
            tag = f"mf1.{self.commit8}.{self.state.seq}"
            order = {"client_order_id": tag, **order}
            self.planned.append(order)
            size = order.get("notional") or order.get("qty")
            log(f"DRY {side} {size} {symbol} id={tag} ({why})")
            return OrderResult(accepted=True, symbol=symbol, side=side,
                               client_order_id=tag, status="dry-run",
                               filled_qty=expected_qty, expected_qty=expected_qty,
                               min_qty=min_qty)
        tag = self.state.next_tag(self.commit8)
        order = {"client_order_id": tag, **order}
        # Record intent before sending: a crash after acceptance still leaves
        # a pending entry reconcilable by client_order_id next cycle.
        self.state.pending[symbol] = {
            "side": side, "kind": kind, "keep_kind": keep_kind,
            "client_order_id": tag, "order_id": "", "min_qty": min_qty,
            "expected_qty": expected_qty, "ts": time.time(),
        }
        if side == "buy" and kind:
            self.state.kinds[symbol] = kind
        self.state.save()
        try:
            accepted = self.api.place(order)
        except (RuntimeError, OSError) as exc:
            log(f"order refused {symbol}: {exc}")
            self.state.pending.pop(symbol, None)
            if side == "buy" and symbol not in self.state.bought:
                self.state.kinds.pop(symbol, None)
            self.state.save()
            return OrderResult(accepted=False, symbol=symbol, side=side,
                               client_order_id=tag, status="refused",
                               expected_qty=expected_qty, min_qty=min_qty)
        result = parse_order_doc(accepted, symbol, side,
                                 expected_qty=expected_qty, min_qty=min_qty,
                                 client_order_id=tag)
        result = self._verify(result)
        size = order.get("notional") or order.get("qty")
        log(f"{side} {size} {symbol} id={tag} order={result.order_id} "
            f"status={result.status or '?'} filled_qty={result.filled_qty} "
            f"avg_price={result.avg_price} ({why})")
        if result.accepted and not result.verified_fill:
            log(f"  not counted as fill yet: filled_qty={result.filled_qty} "
                f"< min_qty={min_qty:.2f} or unknown (pending={result.pending})")
        self._apply(result, kind, keep_kind=keep_kind)
        return result

    def buy(self, symbol: str, kind: str, why: str, qty: str = "",
            notional: str = "", expected_qty: float | None = None) -> OrderResult:
        order: dict[str, Any] = {
            "symbol": symbol, "asset_class": ASSET_CLASS, "side": "buy",
            "type": "market", "time_in_force": TIME_IN_FORCE,
        }
        if qty:
            order["qty"] = qty
            if expected_qty is None:
                expected_qty = _as_float(qty)
        else:
            order["notional"] = notional
        min_qty = (expected_qty or 0.0) * MIN_FILL_FRAC
        return self.submit(order, why, kind=kind, min_qty=min_qty,
                           expected_qty=expected_qty)

    def sell_all(self, symbol: str, qty_text: str, why: str,
                 keep_kind: bool = False) -> OrderResult:
        qty = _as_float(qty_text) or 0.0
        return self.submit({
            "symbol": symbol, "asset_class": ASSET_CLASS, "side": "sell",
            "type": "market", "qty": qty_text, "time_in_force": TIME_IN_FORCE,
        }, why, kind=self.state.kinds.get(symbol, ""),
            min_qty=qty * SELL_FILLED_FRAC, expected_qty=qty,
            keep_kind=keep_kind)

    # -- arbitrage pair execution ----------------------------------------------

    def execute_arb(self, base: str, sides: dict[str, Any],
                    qy: tuple[float, float], qn: tuple[float, float],
                    equity: float, cash: float | None) -> tuple[int, bool, float]:
        """Buy an equal YES/NO pair; returns (verified entry fills, kept, cost).

        kept=True when a pair (or an un-unwound leg / pending leg) remains,
        so the caller counts the market against ARB_MAX_MARKETS. Partial
        fills are handled with filled quantities, never order quantities:
        leg 2 is sized to leg 1's filled qty, and any excess of leg 1 over
        a partial leg 2 is unwound by exactly the filled difference.
        """
        total_ask = qy[1] + qn[1]
        qty = arb_qty(equity, total_ask, cash)
        if qty <= 0:
            log(f"arb {base} skipped: guarded qty is 0 (sum={total_ask:.3f} cash={cash})")
            return 0, False, 0.0
        why = f"arb askYES={qy[1]:.3f} askNO={qn[1]:.3f} sum={total_ask:.3f}"
        yes = self.buy(sides["YES"]["symbol"], "arb", why, qty=floor_qty(qty))
        if not yes.accepted:
            return 0, False, 0.0
        if yes.filled_qty is None:
            log(f"arb {base}: YES fill unknown after poll; not buying NO leg, "
                "pending reconciliation next cycle")
            return 0, True, 0.0
        if not yes.verified_fill:  # filled < 50% of target (or zero)
            kept = False
            if yes.filled_qty > 0:
                log(f"arb {base}: YES partial {yes.filled_qty} < min; unwinding it")
                unwind = self.sell_all(sides["YES"]["symbol"],
                                       format_qty(yes.filled_qty),
                                       "arb partial-leg unwind")
                kept = not unwind.verified_fill
            return 0, kept, 0.0
        filled_yes = yes.filled_qty
        no = self.buy(sides["NO"]["symbol"], "arb", why,
                      qty=floor_qty(filled_yes), expected_qty=filled_yes)
        # Actual slippage check when both fill prices are reported.
        if yes.avg_price is not None and no.avg_price is not None:
            actual_sum = yes.avg_price + no.avg_price
            log(f"arb {base}: actual fill sum={actual_sum:.4f} "
                f"(YES {yes.avg_price:.4f} + NO {no.avg_price:.4f}, quoted {total_ask:.3f})")
            if actual_sum > 1.0:
                log(f"arb {base}: WARNING fill sum > 1.00, locked edge gone; "
                    "keeping equal pair (unwinding would pay the spread again)")
        cost = filled_yes * (yes.avg_price if yes.avg_price is not None else qy[1])
        if no.filled_qty is not None:
            cost += no.filled_qty * (no.avg_price if no.avg_price is not None else qn[1])
        if not no.accepted or no.filled_qty is None or not no.verified_fill:
            # Leg 2 refused / unknown / partial below min: unwind leg 1 by
            # its FILLED qty, plus any filled part of leg 2.
            log(f"legging risk on {base}: NO leg accepted={no.accepted} "
                f"filled_qty={no.filled_qty}; unwinding YES filled {filled_yes}")
            unwind = self.sell_all(sides["YES"]["symbol"],
                                   format_qty(filled_yes), "arb leg unwind")
            kept = (not unwind.verified_fill
                    or (no.accepted and no.filled_qty is None))
            if no.filled_qty:
                unwind_no = self.sell_all(sides["NO"]["symbol"],
                                          format_qty(no.filled_qty),
                                          "arb partial-leg unwind")
                kept = kept or not unwind_no.verified_fill
            return 1, kept, cost
        if no.filled_qty < filled_yes * ARB_EQUAL_FRAC:
            excess = filled_yes - no.filled_qty
            log(f"arb {base}: NO partial {no.filled_qty} vs YES {filled_yes}; "
                f"unwinding YES excess {excess:.8f}, keeping equal pair")
            self.sell_all(sides["YES"]["symbol"], format_qty(excess),
                          "arb excess unwind", keep_kind=True)
        return 2, True, cost

    def cycle(self) -> None:
        now = time.time()
        if self.api is not None:
            account = self.api.account()
            equity = float(account.get("equity") or 0.0)
            if not math.isfinite(equity) or equity <= 0:
                raise RuntimeError("account equity unavailable or non-positive")
            held = {
                str(p["symbol"]): p for p in self.api.positions()
                if float(p.get("qty") or 0) > 0
            }
            tradable = self.api.open_prediction_symbols()
            cash = _first_float([account], ("cash", "available_cash",
                                            "cash_balance", "buying_power"))
        else:  # keyless dry-run preview: Polymarket universe, paper equity
            equity = float(os.environ.get("DRY_EQUITY", "100000"))
            held, tradable, cash = {}, None, equity
        self.reconcile_pending()
        log(f"equity={equity:.2f} cash={cash} held={len(held)} "
            f"pending={len(self.state.pending)} dry_run={self.dry_run}")

        markets = scan_markets()
        tokens = [side["token"] for sides in markets.values() for side in sides.values()]
        books = fetch_books(tokens)

        def quote(side: dict[str, Any]) -> tuple[float, float] | None:
            return books.get(side["token"])

        def is_tradable(symbol: str) -> bool:
            return tradable is None or symbol in tradable

        # 1) Exits / flatten for everything held.
        ends_by_symbol = {
            side["symbol"]: side["ends_at"]
            for sides in markets.values() for side in sides.values()
        }
        token_by_symbol = {
            side["symbol"]: side["token"]
            for sides in markets.values() for side in sides.values()
        }
        for symbol, pos in sorted(held.items()):
            pend = self.state.pending.get(symbol)
            if pend and pend.get("side") == "sell":
                log(f"skip exit {symbol}: sell already pending reconciliation")
                continue
            qty_text = str(pos.get("qty") or "0")
            book = books.get(token_by_symbol.get(symbol, ""))
            bid = book[0] if book else None
            kind = self.state.kinds.get(symbol, "favorite")
            if now >= FLATTEN_AT:
                ends = ends_by_symbol.get(symbol, 0.0)
                if bid is not None and bid >= HOLD_BID and 0 < ends <= DEADLINE_AT:
                    log(f"hold {symbol} past flatten: bid={bid:.3f} resolves before deadline")
                    continue
                self.sell_all(symbol, qty_text, "flatten 2027-01-02 18:00 UTC")
            elif kind == "favorite" and bid is not None and bid >= EXIT_BID:
                self.sell_all(symbol, qty_text, f"take profit bid={bid:.3f}")
            elif kind == "favorite" and bid is not None and bid <= STOP_BID:
                self.sell_all(symbol, qty_text, f"stop bid={bid:.3f}")
        if now >= FLATTEN_AT:
            return  # no new entries after flatten time

        def base_of(symbol: str) -> str:
            return symbol.removesuffix("_YES.POLYMARKET").removesuffix("_NO.POLYMARKET")

        held_bases = {base_of(s) for s in held}
        # Verified fills and still-pending orders both block re-entry.
        bought_bases = {base_of(s) for s in self.state.bought}
        bought_bases |= {base_of(s) for s in self.state.pending}
        # Only verified fills count; planned/dry sells never inflate this.
        entry_fills = len(self.state.bought)

        # 2) Arbitrage: YES+NO ask <= 0.99, equal qty both sides.
        arb_bases = {b for b in held_bases
                     if self.state.kinds.get(f"{b}_YES.POLYMARKET") == "arb"
                     or self.state.kinds.get(f"{b}_NO.POLYMARKET") == "arb"}
        arb_bases |= {base_of(s) for s, p in self.state.pending.items()
                      if p.get("kind") == "arb"}
        arb_held = len(arb_bases)
        candidates = []
        for base, sides in markets.items():
            if base in held_bases or base in bought_bases:
                continue
            if not (is_tradable(sides["YES"]["symbol"]) and is_tradable(sides["NO"]["symbol"])):
                continue
            qy, qn = quote(sides["YES"]), quote(sides["NO"])
            if not qy or not qn:
                continue
            # Sanity: real binary quotes only (stale/crossed books skipped).
            if not (0 < qy[1] < 1 and 0 < qn[1] < 1
                    and 0 <= qy[0] <= qy[1] and 0 <= qn[0] <= qn[1]):
                continue
            if qy[1] - qy[0] > ARB_MAX_SPREAD or qn[1] - qn[0] > ARB_MAX_SPREAD:
                continue
            total_ask = qy[1] + qn[1]
            if total_ask <= ARB_MAX_SUM:
                candidates.append((total_ask, -sides["YES"]["volume"], base, sides, qy, qn))
        candidates.sort(key=lambda c: (c[0], c[1]))
        log(f"arbitrage pairs with ask sum <= {ARB_MAX_SUM}: {len(candidates)}"
            + (f" (best {candidates[0][0]:.3f} {candidates[0][2]})" if candidates else ""))
        for total_ask, _negvol, base, sides, qy, qn in candidates:
            if arb_held >= ARB_MAX_MARKETS:
                break
            fills, kept, cost = self.execute_arb(base, sides, qy, qn, equity, cash)
            entry_fills += fills
            if cash is not None:
                cash = max(0.0, cash - cost)
            if kept:
                arb_held += 1
                held_bases.add(base)
            bought_bases.add(base)  # never retry a base attempted this cycle

        # 3) Favorite fallback: top up to 12 diversified 0.92-0.96 positions.
        # Pending favorite buys occupy a slot (but are not entry fills yet).
        fav_held = len([s for s in held if self.state.kinds.get(s, "favorite") == "favorite"])
        fav_held += len([s for s, p in self.state.pending.items()
                         if p.get("side") == "buy" and p.get("kind") == "favorite"
                         and s not in held])
        want = min(FAV_POSITIONS, max(0, MIN_ENTRY_FILLS - entry_fills + fav_held))
        # want counts favorites to hold in total; never exceed 12, and keep
        # buying until entry fills reach the buffer even if some already held.
        favs = []
        for base, sides in markets.items():
            if base in held_bases or base in bought_bases:
                continue
            for side_name in ("YES", "NO"):
                side = sides[side_name]
                if not is_tradable(side["symbol"]):
                    continue
                q = quote(side)
                if not q:
                    continue
                bid, ask = q
                if (FAV_MIN_ASK <= ask <= FAV_MAX_ASK and 0 <= bid <= ask
                        and ask - bid <= FAV_MAX_SPREAD):
                    resolves_in_race = 0 < side["ends_at"] <= DEADLINE_AT
                    favs.append((0 if resolves_in_race else 1, -side["volume"], base, side, bid, ask))
        favs.sort(key=lambda f: (f[0], f[1]))
        log(f"favorite candidates {FAV_MIN_ASK}-{FAV_MAX_ASK}: {len(favs)}; "
            f"holding {fav_held}, target {want}")
        notional_value = equity * FAV_FRAC
        notional = f"{notional_value:.2f}"
        for _rank, _negvol, base, side, bid, ask in favs:
            if fav_held >= want or base in held_bases or base in bought_bases:
                continue
            result = self.buy(
                side["symbol"], "favorite",
                f"favorite ask={ask:.3f} bid={bid:.3f} vol24h={side['volume']:.0f}",
                notional=notional, expected_qty=notional_value / ask)
            bought_bases.add(base)
            if result.verified_fill:
                fav_held += 1
                entry_fills += 1
                held_bases.add(base)
            elif result.pending:
                # Slot occupied until reconciliation; not an entry fill yet,
                # so a later cycle tops up if it never fills >= min_qty.
                fav_held += 1
                held_bases.add(base)
            elif result.filled_qty:
                held_bases.add(base)  # terminal partial dust: top up elsewhere
            if cash is not None and result.accepted:
                spent = (result.filled_qty * result.avg_price
                         if result.filled_qty and result.avg_price is not None
                         else notional_value if result.pending or result.verified_fill
                         else 0.0)
                cash = max(0.0, cash - spent)
        log(f"cycle done: verified entry fills={entry_fills} arb_markets={arb_held} "
            f"favorites={fav_held} pending={len(self.state.pending)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="preview planned orders; place nothing (key optional)")
    args = parser.parse_args()

    commit8 = (os.environ.get("COMMIT8") or os.environ.get("RACE_COMMIT8") or "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        if not args.dry_run:
            print("COMMIT8 (or RACE_COMMIT8) must be the 8 hex chars of the submitted commit",
                  file=sys.stderr)
            return 2
        commit8 = "00000000"  # preview tag only
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key and not args.dry_run:
        print("CT_API_KEY is required (never commit it)", file=sys.stderr)
        return 2
    base_url = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
                or "https://api.predicted.gg").strip()
    api = Predicted(base_url, api_key) if api_key else None
    state_path = Path(os.environ.get("BOT_STATE", Path(__file__).with_name("bot-state.json")))
    # Exclusive inter-run lock for live runs: an overlapping cron invocation
    # exits cleanly (0) without touching state or placing orders. Dry-run is
    # read-only and does not take the lock.
    lock_handle = None
    if not args.dry_run:
        lock_handle = acquire_state_lock(state_path)
        if lock_handle is None:
            log("another live run holds the state lock; exiting cleanly")
            return 0
    try:
        bot = Bot(api, commit8, State(state_path), dry_run=args.dry_run)
        poll_sec = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "900")))
        log(f"Quiet Favorite Desk starting (asset_class={ASSET_CLASS}, commit8={commit8}, "
            f"dry_run={args.dry_run}, once={args.once})")
        while True:
            try:
                bot.cycle()
            except Exception as exc:  # keep the desk alive across transient failures
                log(f"cycle error: {exc}")
                if args.once:
                    return 1
            if args.once:
                return 0
            time.sleep(poll_sec)
    finally:
        close = getattr(lock_handle, "close", None)
        if close is not None:
            close()


if __name__ == "__main__":
    raise SystemExit(main())
