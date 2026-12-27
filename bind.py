"""One-time bind-by-receipt for predicted-perps-week-01.

Computes the deterministic bind nonce

    mf1: + first 40 chars of lowercase unpadded RFC 4648
           base32(sha256("makefun predicted bind v1\\n" + slug + "\\n"
                         + makefun_account_id + "\\n" + agent_id))

places exactly one far-below-touch resting limit buy on BTC-USD
(asset_class="crypto", qty="0.0001", limit_price="1",
time_in_force="gtc") carrying that nonce as client_order_id, and
writes PREDICTED.json as {"handle", "order", "receipt"} at the repo
root.  At a $1 limit the order never fills, so it opens no position
and adds no fill; it is also the only spot order this entry ever
sends — the race bot trades perpetuals only.

Environment (never commit the key):
  CT_API_KEY              agent API key, or CT_API_KEY_FILE naming a
                          JSON file outside the repo with an api_key
  MAKEFUN_ACCOUNT_ID      make.fun account id
  PREDICTED_AGENT_ID      fresh predicted.gg agent id (agt_...)
  PREDICTED_AGENT_HANDLE  agent handle (api.predicted.gg resolves by it)
  COMPETITION_SLUG        default predicted-perps-week-01
  PREDICTED_API_URL       default https://api.predicted.gg
                          (CT_API_URL also accepted)
  PREDICTED_OUT           default PREDICTED.json beside this file

--dry-run prints the nonce and order body without sending anything.
An existing PREDICTED.json is never overwritten without --force, so a
real receipt cannot be clobbered by a stray re-run.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

USER_AGENT = "tidewater-perp-sleeve-bind/1.0"
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    preimage = (
        f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}"
    ).encode("utf-8")
    encoded = base64.b32encode(hashlib.sha256(preimage).digest())
    return "mf1:" + encoded.decode("ascii").rstrip("=").lower()[:40]


def bind_order_body(nonce: str) -> dict[str, Any]:
    if not NONCE_RE.match(nonce):
        raise ValueError(f"malformed bind nonce {nonce!r}")
    return {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }


def _required(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"missing required environment variable {name}")
    return val


def _api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    key_file = os.environ.get("CT_API_KEY_FILE", "").strip()
    if key_file:
        doc = json.loads(Path(key_file).read_text(encoding="utf-8"))
        for field in ("api_key", "key", "CT_API_KEY"):
            if isinstance(doc, dict) and doc.get(field):
                return str(doc[field])
    raise RuntimeError("set CT_API_KEY or CT_API_KEY_FILE (outside the repo)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="bind predicted.gg agent by receipt")
    parser.add_argument("--dry-run", action="store_true",
                        help="print nonce + order body, send nothing")
    parser.add_argument("--force", action="store_true",
                        help="overwrite an existing PREDICTED.json")
    args = parser.parse_args(argv)
    try:
        slug = os.environ.get("COMPETITION_SLUG", "").strip() or "predicted-perps-week-01"
        account_id = _required("MAKEFUN_ACCOUNT_ID")
        agent_id = _required("PREDICTED_AGENT_ID")
        handle = _required("PREDICTED_AGENT_HANDLE")
        nonce = compute_bind_nonce(slug, account_id, agent_id)
        body = bind_order_body(nonce)
        if args.dry_run:
            print(json.dumps({"handle": handle, "nonce": nonce, "order": body}, indent=2))
            return 0
        out = Path(os.environ.get("PREDICTED_OUT", "").strip()
                   or Path(__file__).resolve().parent / "PREDICTED.json")
        if out.exists() and not args.force:
            print(f"{out} already exists; refusing to overwrite (use --force)",
                  file=sys.stderr)
            return 2
        base = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or "https://api.predicted.gg")
        req = Request(
            base.rstrip("/") + "/v1/orders",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
                "Authorization": f"Bearer {_api_key()}",
            },
        )
        try:
            with urlopen(req, timeout=30) as resp:
                accepted = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            print(f"bind order refused: HTTP {exc.code} {detail}", file=sys.stderr)
            return 1
        order = accepted.get("order") if isinstance(accepted, dict) else None
        receipt = accepted.get("receipt") if isinstance(accepted, dict) else None
        if not isinstance(order, dict) or not isinstance(receipt, dict):
            print("unexpected response: expected {order, receipt}", file=sys.stderr)
            return 1
        if order.get("client_order_id") != nonce or receipt.get("client_order_id") != nonce:
            print("receipt client_order_id does not match the bind nonce", file=sys.stderr)
            return 1
        if not receipt.get("signature"):
            print("receipt has no signature; not writing PREDICTED.json", file=sys.stderr)
            return 1
        if receipt.get("agent_id") and receipt["agent_id"] != agent_id:
            print("receipt agent_id does not match PREDICTED_AGENT_ID", file=sys.stderr)
            return 1
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps({"handle": handle, "order": order, "receipt": receipt},
                       indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"bound @{handle} nonce={nonce} order={receipt.get('order_id')} -> {out}")
        return 0
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
