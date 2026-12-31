#!/usr/bin/env python3.13
"""Sandbox entrypoint for the Quiet Favorite Desk entry.

The make.fun grader runs this file twice in a network-isolated
container and expects /output/PREDICTED.json to come out byte-identical
both times. So the whole job here is deliberately small: take the bind
file that ships with the repository, sanity-check that it really looks
like a predicted.gg bind receipt, and place an untouched copy of its
bytes into the output directory. Nothing is re-serialized, because
re-encoding JSON could reorder keys or change spacing and the copy
must stay exactly the file that was committed.

The two directories can be overridden through the environment, which
is how the copy is exercised locally against a scratch folder:

    MAKEFUN_BOT_DIR     where PREDICTED.json is read from (default /bot)
    MAKEFUN_OUTPUT_DIR  where the copy is written       (default /output)

Only the standard library is used and no network access is attempted.
Any problem -- a missing file, bytes that are not UTF-8 JSON, an empty
handle, a bind nonce that does not carry the mf1: prefix, or a receipt
without an order id -- is reported on stderr and exits nonzero, so a
broken bind file fails loudly instead of producing a silent bad copy.
"""

import json
import os
import sys
from pathlib import Path

BIND_FILENAME = "PREDICTED.json"
NONCE_PREFIX = "mf1:"


class BindFileProblem(Exception):
    """Raised when PREDICTED.json cannot be trusted as a bind receipt."""


def _required_text(container, key, where):
    """Return container[key] when it is a non-blank string, else complain."""
    if not isinstance(container, dict):
        raise BindFileProblem(f"{where} must be a JSON object")
    value = container.get(key)
    if not isinstance(value, str) or not value.strip():
        raise BindFileProblem(f"{where}.{key} must be a non-empty string")
    return value


def _check_nonce(value, where):
    """A bind nonce is the mf1: prefix followed by the nonce body itself."""
    if not value.startswith(NONCE_PREFIX) or len(value) <= len(NONCE_PREFIX):
        raise BindFileProblem(
            f"{where} must start with {NONCE_PREFIX!r} followed by the nonce"
        )


def validate_bind_payload(raw_bytes):
    """Parse raw_bytes as JSON and check the fields the bind relies on."""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BindFileProblem(f"{BIND_FILENAME} is not valid UTF-8: {exc}") from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BindFileProblem(f"{BIND_FILENAME} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise BindFileProblem(f"{BIND_FILENAME} must contain a JSON object")

    _required_text(payload, "handle", BIND_FILENAME)

    order = payload.get("order")
    order_nonce = _required_text(order, "client_order_id", "order")
    _check_nonce(order_nonce, "order.client_order_id")

    receipt = payload.get("receipt")
    _required_text(receipt, "order_id", "receipt")
    receipt_nonce = receipt.get("client_order_id") if isinstance(receipt, dict) else None
    if receipt_nonce is not None:
        if not isinstance(receipt_nonce, str):
            raise BindFileProblem("receipt.client_order_id must be a string")
        _check_nonce(receipt_nonce, "receipt.client_order_id")
        if receipt_nonce != order_nonce:
            raise BindFileProblem(
                "receipt.client_order_id does not match order.client_order_id"
            )
    return payload


def copy_bind_file(bot_dir, output_dir):
    """Validate bot_dir/PREDICTED.json and copy its exact bytes across."""
    source = Path(bot_dir) / BIND_FILENAME
    try:
        raw_bytes = source.read_bytes()
    except OSError as exc:
        raise BindFileProblem(f"cannot read {source}: {exc.strerror or exc}") from exc
    if not raw_bytes.strip():
        raise BindFileProblem(f"{source} is empty")
    validate_bind_payload(raw_bytes)

    destination_dir = Path(output_dir)
    try:
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / BIND_FILENAME
        destination.write_bytes(raw_bytes)
    except OSError as exc:
        raise BindFileProblem(
            f"cannot write into {destination_dir}: {exc.strerror or exc}"
        ) from exc
    return destination, len(raw_bytes)


def main():
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR") or "/bot"
    output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"
    try:
        destination, byte_count = copy_bind_file(bot_dir, output_dir)
    except BindFileProblem as problem:
        print(f"quiet-favorite-desk entrypoint: {problem}", file=sys.stderr)
        return 1
    print(f"copied {BIND_FILENAME} to {destination} ({byte_count} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
