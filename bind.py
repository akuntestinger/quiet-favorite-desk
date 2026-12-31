"""Bind-by-receipt helper for predicted-predictions-week-01 (stdlib only).

Computes the deterministic nonce
  mf1:<base32(sha256("makefun predicted bind v1\\n<slug>\\n<account>\\n<agent_id>"))[:40]>
places one far-below-touch resting BTC-USD limit buy (qty 0.0001 @ limit 1,
gtc — taken around the clock, never fills, adds no fill to the record), and
writes PREDICTED.json {handle, order, receipt} at the repository root.

Inputs (secrets are read, never printed or committed):
  agent-private.json   Registration response saved next to the repo folder
                       (override with AGENT_PRIVATE_FILE), or env CT_API_KEY +
                       PREDICTED_AGENT_ID + PREDICTED_AGENT_HANDLE.
  make.fun account id  ~/workspace/makefun/predicted-account.private.txt
                       (override with MAKEFUN_ACCOUNT_ID or
                       PREDICTED_ACCOUNT_FILE).
Optional: COMPETITION_SLUG (default predicted-predictions-week-01),
PREDICTED_API_URL / CT_API_URL, PREDICTED_OUT (default ./PREDICTED.json).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

USER_AGENT = "predicted-predictions-week-01-quiet-favorite-desk"
SLUG = "predicted-predictions-week-01"


def compute_bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    return "mf1:" + base64.b32encode(digest).decode("ascii").rstrip("=").lower()[:40]


def find_field(doc: Any, names: tuple[str, ...]) -> str:
    """First non-empty string value for any of names, searching nested dicts."""
    if isinstance(doc, dict):
        for name in names:
            val = doc.get(name)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for val in doc.values():
            found = find_field(val, names)
            if found:
                return found
    elif isinstance(doc, list):
        for val in doc:
            found = find_field(val, names)
            if found:
                return found
    return ""


def load_agent() -> tuple[str, str, str]:
    """(api_key, agent_id, handle) from env or agent-private.json."""
    api_key = os.environ.get("CT_API_KEY", "").strip()
    agent_id = os.environ.get("PREDICTED_AGENT_ID", "").strip()
    handle = os.environ.get("PREDICTED_AGENT_HANDLE", "").strip()
    if api_key and agent_id and handle:
        return api_key, agent_id, handle
    candidates = [
        os.environ.get("AGENT_PRIVATE_FILE", "").strip(),
        str(Path(__file__).resolve().parent.parent / "agent-private.json"),
        str(Path(__file__).resolve().parent / "agent-private.json"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            doc = json.loads(Path(candidate).read_text(encoding="utf-8"))
            api_key = api_key or find_field(doc, ("api_key", "apiKey", "key", "secret"))
            agent_id = agent_id or find_field(doc, ("agent_id", "agentId", "id"))
            handle = handle or find_field(doc, ("handle", "username"))
            break
    if not (api_key and agent_id and handle):
        raise RuntimeError(
            "missing agent credentials: need agent-private.json beside the repo "
            "or CT_API_KEY + PREDICTED_AGENT_ID + PREDICTED_AGENT_HANDLE"
        )
    return api_key, agent_id, handle


def load_account_id() -> str:
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip()
    if account_id:
        return account_id
    path = Path(os.environ.get(
        "PREDICTED_ACCOUNT_FILE",
        str(Path.home() / "workspace/makefun/predicted-account.private.txt"),
    ))
    if path.exists():
        # Bare id, or KEY=value / KEY: value lines; take the last token.
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line.replace("=", " ").replace(":", " ").split()[-1]
    raise RuntimeError(f"make.fun account id not found (looked in {path})")


def main() -> int:
    base_url = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
                or "https://api.predicted.gg").strip().rstrip("/")
    slug = os.environ.get("COMPETITION_SLUG", SLUG).strip() or SLUG
    api_key, agent_id, handle = load_agent()
    nonce = compute_bind_nonce(slug, load_account_id(), agent_id)
    order_request = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    req = Request(
        f"{base_url}/v1/orders",
        data=json.dumps(order_request).encode("utf-8"),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            accepted = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"HTTP {exc.code} /v1/orders: {body[:300]}", file=sys.stderr)
        return 1
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        print("unexpected POST /v1/orders response: expected {order, receipt}", file=sys.stderr)
        return 1
    out_path = Path(os.environ.get("PREDICTED_OUT", Path(__file__).with_name("PREDICTED.json")))
    out_path.write_text(
        json.dumps({"handle": handle, "order": order, "receipt": receipt}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"wrote PREDICTED.json for @{handle} (nonce {nonce}, order {receipt.get('order_id')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
