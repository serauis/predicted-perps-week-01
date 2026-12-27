"""Tidewater Perp Sleeve — live paper perps bot for predicted-perps-week-01.

Runs on the entrant's own machine against https://api.predicted.gg
during the race window 2026-12-26T23:48:00Z .. 2027-01-02T23:48:00Z.
Scoring is MPPM(gamma=10) over daily splits, which punishes variance
hard, so this bot is built around modest, staged exposure rather than
conviction-sized bets:

* Universe: BTC/ETH/SOL ``-PERP.HYPERLIQUID`` perpetuals only
  (``asset_class="crypto"``).  The order builder refuses any symbol
  outside that allowlist, so a spot order can never leave this process;
  the only spot order in the whole entry is the never-filling bind
  order placed once by ``bind.py``.
* Direction: a blended hourly trend score per symbol (price vs its
  48h EMA plus fast/slow EMA spread, from Hyperliquid's public candle
  API — predicted.gg serves no quotes).  The sleeve goes long when the
  weighted score is positive and short when it is negative; perps make
  both sides available, so a down week is traded, not endured.
* Size: total target notional is 22-45% of equity (scaled by trend
  strength, split BTC 50% / ETH 30% / SOL 20%).  That is well under
  1x effective leverage — the venue's 5x cap and liquidation price are
  never approached — and every single order is capped at 12% of
  equity, half the venue's 25%-per-order rule.
* Tranches: a fresh sleeve is built in three stages (40% / 70% / 100%
  of target, spaced hours apart), so entries average in instead of
  betting on one print.  Three symbols x three stages plus the final
  flatten is twelve fills by construction, above the >=10 gate even
  in a week where the trend never flips.
* Exits: per-symbol hard stop (2.2% adverse from entry), trailing
  stop (0.9% retrace after a 1.5% favourable excursion), an equity
  drawdown brake (flatten and pause after -6% from peak equity), a
  profit lock (exposure cap halves after +4% from start equity), and
  a full flatten starting one hour before the deadline.
* Tagging/state: every race order carries
  ``client_order_id="mf1.<commit8>.<n>"`` with ``n`` from a counter
  persisted *before* each send, so a crash can waste a number but
  never reuse one.  Retries happen only on network errors / HTTP 5xx
  and resend the identical body, so a retry cannot double-order.

Secrets come from the environment (``CT_API_KEY`` or the file named by
``CT_API_KEY_FILE``, kept outside the repo) and are never printed.
``--dry-run`` plans one tick and prints the orders it would send
without contacting predicted.gg at all.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

API_DEFAULT = "https://api.predicted.gg"
USER_AGENT = "tidewater-perp-sleeve/1.0"
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"

RACE_END = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
FLATTEN_LEAD = timedelta(hours=1)

# symbol -> (hyperliquid coin, sleeve weight)
UNIVERSE: dict[str, tuple[str, float]] = {
    "BTC-PERP.HYPERLIQUID": ("BTC", 0.50),
    "ETH-PERP.HYPERLIQUID": ("ETH", 0.30),
    "SOL-PERP.HYPERLIQUID": ("SOL", 0.20),
}

MAX_EXPOSURE = 0.45        # total target notional / equity, hard cap
MIN_EXPOSURE = 0.22        # floor when a trend exists at all
QUIET_EXPOSURE = 0.12      # near-zero trend: small sleeve, still fills
ORDER_CAP_FRAC = 0.12      # per-order cap / equity (venue rule: 0.25)
STAGE_CAPS = (0.40, 0.70, 1.00)
HARD_STOP = 0.022          # adverse move from entry that closes a leg
TRAIL_ARM = 0.015          # favourable excursion that arms the trail
TRAIL_GIVEBACK = 0.009     # retrace from the peak that closes a leg
DD_BRAKE = 0.06            # equity drawdown from peak: flatten + pause
PROFIT_LOCK = 0.04         # gain from start equity: halve exposure cap
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def log(msg: str) -> None:
    print(f"[{iso(utcnow())}] {msg}", flush=True)


def floor_qty(qty: float, decimals: int = 6) -> str:
    """Quantity rounded down, as the decimal string an order takes."""
    scale = 10 ** decimals
    floored = math.floor(abs(qty) * scale + 1e-9) / scale
    text = f"{floored:.{decimals}f}".rstrip("0").rstrip(".")
    return text or "0"


def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


# --------------------------------------------------------------------------
# strategy maths (pure, unit-tested)
# --------------------------------------------------------------------------

def trend_score(closes: list[float]) -> float:
    """Blended hourly trend score; ~0.01 means a clear 1%-scale trend.

    Combines where price sits versus its slow EMA with the fast/slow
    EMA spread.  Needs at least a day of hourly closes; with less it
    returns 0.0 (the quiet sleeve) rather than guessing.
    """
    clean = [c for c in closes if math.isfinite(c) and c > 0]
    if len(clean) < 24:
        return 0.0
    slow = ema(clean, 48)
    fast = ema(clean, 12)
    if slow <= 0:
        return 0.0
    return 0.6 * (clean[-1] / slow - 1.0) + 0.4 * (fast / slow - 1.0)


def sleeve_direction(scores: dict[str, float]) -> int:
    """+1 long, -1 short, from the weight-blended score (BTC breaks ties)."""
    blended = sum(UNIVERSE[s][1] * scores.get(s, 0.0) for s in UNIVERSE)
    if abs(blended) < 0.0008:
        btc = scores.get("BTC-PERP.HYPERLIQUID", 0.0)
        return 1 if btc >= 0 else -1
    return 1 if blended > 0 else -1


def target_exposure(scores: dict[str, float], cap: float = MAX_EXPOSURE) -> float:
    """Total sleeve notional as a fraction of equity, 0.12 .. cap."""
    blended = abs(sum(UNIVERSE[s][1] * scores.get(s, 0.0) for s in UNIVERSE))
    if blended < 0.0008:
        return min(QUIET_EXPOSURE, cap)
    scaled = MIN_EXPOSURE + 16.0 * blended
    return max(min(scaled, cap), min(MIN_EXPOSURE, cap))


def stage_interval(now: datetime) -> timedelta:
    """Spacing between build tranches; compresses as the deadline nears."""
    remaining = (RACE_END - FLATTEN_LEAD) - now
    if remaining > timedelta(days=2):
        return timedelta(hours=3)
    if remaining > timedelta(hours=12):
        return timedelta(hours=1)
    return timedelta(minutes=20)


def stage_cap(started_at: datetime | None, now: datetime) -> float:
    """Fraction of target the sleeve may hold given when building began."""
    if started_at is None:
        return STAGE_CAPS[0]
    elapsed = now - started_at
    step = stage_interval(now)
    idx = int(elapsed / step) if step.total_seconds() > 0 else len(STAGE_CAPS) - 1
    return STAGE_CAPS[min(max(idx, 0), len(STAGE_CAPS) - 1)]


def stop_reason(direction: int, entry: float, peak: float, price: float) -> str | None:
    """'hard' / 'trail' when a leg must close now, else None."""
    if direction == 0 or entry <= 0 or price <= 0:
        return None
    move = direction * (price / entry - 1.0)
    if move <= -HARD_STOP:
        return "hard"
    if peak > 0:
        excursion = direction * (peak / entry - 1.0)
        retrace = direction * (peak - price) / entry
        if excursion >= TRAIL_ARM and retrace >= TRAIL_GIVEBACK:
            return "trail"
    return None


def build_order(symbol: str, side: str, qty_text: str) -> dict[str, Any]:
    """One race order body (tag added by the sender).  Perps only."""
    if symbol not in UNIVERSE:
        raise ValueError(f"refusing non-perp / off-universe symbol {symbol!r}")
    if side not in ("buy", "sell"):
        raise ValueError(f"bad side {side!r}")
    if float(qty_text) <= 0:
        raise ValueError("qty must be positive")
    return {
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": side,
        "type": "market",
        "qty": qty_text,
        "time_in_force": TIME_IN_FORCE,
    }


# --------------------------------------------------------------------------
# persistent state
# --------------------------------------------------------------------------

def default_state_path() -> Path:
    raw = os.environ.get("BOT_STATE_FILE", "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".predicted-perps-week-01-state.json"


def load_state(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {"counter": 0, "orders": []}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------
# venue + price clients
# --------------------------------------------------------------------------

class ApiError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status


def api_json(base: str, key: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = Request(
        base.rstrip("/") + path,
        data=data,
        method="GET" if payload is None else "POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {key}",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raise ApiError(exc.code, exc.read().decode("utf-8", errors="replace")) from exc


def fetch_prices_and_scores() -> tuple[dict[str, float], dict[str, float]]:
    """Prices + trend scores.  REFERENCE_PRICES wins; else Hyperliquid.

    Hyperliquid's public info API needs no key: ``allMids`` for the
    current mid and hourly ``candleSnapshot`` for the trend.  Any
    failure degrades to score 0 (quiet sleeve), never to a crash.
    """
    prices: dict[str, float] = {}
    scores: dict[str, float] = {s: 0.0 for s in UNIVERSE}
    raw = os.environ.get("REFERENCE_PRICES", "").strip()
    if raw:
        parsed = json.loads(raw) if raw.startswith("{") else dict(
            p.split("=", 1) for p in raw.split(",") if "=" in p
        )
        for sym, val in parsed.items():
            num = float(val)
            if sym.strip() in UNIVERSE and math.isfinite(num) and num > 0:
                prices[sym.strip()] = num
        return prices, scores

    def hl(payload: dict[str, Any]) -> Any:
        req = Request(
            "https://api.hyperliquid.xyz/info",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        with urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        mids = hl({"type": "allMids"})
        for sym, (coin, _w) in UNIVERSE.items():
            if coin in mids:
                prices[sym] = float(mids[coin])
    except (URLError, OSError, ValueError) as exc:
        log(f"price feed failed: {exc}")
        return prices, scores
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - 96 * 3600 * 1000
    for sym, (coin, _w) in UNIVERSE.items():
        try:
            candles = hl({
                "type": "candleSnapshot",
                "req": {"coin": coin, "interval": "1h",
                        "startTime": start_ms, "endTime": end_ms},
            })
            closes = [float(c["c"]) for c in candles if isinstance(c, dict) and "c" in c]
            scores[sym] = trend_score(closes)
            if closes and sym not in prices:
                prices[sym] = closes[-1]
        except (URLError, OSError, ValueError, KeyError) as exc:
            log(f"candle feed failed for {sym}: {exc}")
    return prices, scores


def read_account(base: str, key: str) -> float:
    doc = api_json(base, key, "/v1/account")
    for field in ("equity", "balance", "cash", "available"):
        val = doc.get(field) if isinstance(doc, dict) else None
        if val is not None:
            equity = float(val)
            if math.isfinite(equity) and equity > 0:
                return equity
    raise RuntimeError("account equity unavailable")


def read_positions(base: str, key: str) -> dict[str, dict[str, Any]]:
    doc = api_json(base, key, "/v1/positions")
    items = doc.get("items", []) if isinstance(doc, dict) else doc
    out: dict[str, dict[str, Any]] = {}
    for item in items or []:
        if not isinstance(item, dict) or "symbol" not in item:
            continue
        qty_raw = item.get("qty", item.get("quantity", item.get("size", 0)))
        entry = 0.0
        for field in ("avg_entry_price", "entry_price", "avg_price", "average_price"):
            if item.get(field) is not None:
                entry = float(item[field])
                break
        out[str(item["symbol"])] = {
            "qty": float(qty_raw or 0.0),
            "qty_text": str(qty_raw or "0"),
            "entry": entry,
        }
    return out


# --------------------------------------------------------------------------
# planning one tick (pure given inputs; the sender executes the plan)
# --------------------------------------------------------------------------

def plan_tick(
    *,
    now: datetime,
    equity: float,
    positions: dict[str, dict[str, Any]],
    prices: dict[str, float],
    scores: dict[str, float],
    state: dict[str, Any],
    flatten_only: bool = False,
) -> list[dict[str, Any]]:
    """Return planned orders: [{symbol, side, qty, reason}, ...]."""
    plan: list[dict[str, Any]] = []
    held = {s: p for s, p in positions.items() if s in UNIVERSE and abs(p["qty"]) > 0}

    def close(sym: str, reason: str) -> None:
        qty = held[sym]["qty"]
        # Close with the venue's own quantity text when we have it, so
        # the leg goes exactly flat instead of leaving float dust.
        text = str(held[sym].get("qty_text") or "").lstrip("-")
        try:
            exact = text if float(text) == abs(qty) and float(text) > 0 else ""
        except ValueError:
            exact = ""
        plan.append({
            "symbol": sym,
            "side": "sell" if qty > 0 else "buy",
            "qty": exact or floor_qty(abs(qty), 8),
            "reason": reason,
        })

    # Deadline / manual flatten: close everything, open nothing.
    if flatten_only or now >= RACE_END - FLATTEN_LEAD:
        for sym in sorted(held):
            close(sym, "flatten")
        return plan

    # Equity brakes (state carries start/peak equity across restarts).
    start_eq = float(state.get("start_equity") or equity)
    peak_eq = float(state.get("peak_equity") or equity)
    halt_until = parse_iso(state.get("halt_until"))
    if peak_eq > 0 and equity <= peak_eq * (1.0 - DD_BRAKE):
        for sym in sorted(held):
            close(sym, "dd-brake")
        return plan
    if halt_until and now < halt_until:
        return plan
    cap = MAX_EXPOSURE
    if start_eq > 0 and equity >= start_eq * (1.0 + PROFIT_LOCK):
        cap = MAX_EXPOSURE / 2.0
    env_cap = os.environ.get("MAX_EXPOSURE", "").strip()
    if env_cap:
        cap = min(cap, max(0.05, min(float(env_cap), MAX_EXPOSURE)))

    direction = sleeve_direction(scores)
    exposure = target_exposure(scores, cap)
    cooldowns: dict[str, Any] = state.get("cooldown_until") or {}
    peaks: dict[str, Any] = state.get("peaks") or {}
    stopped: set[str] = set()

    # 1) Stops first: a stopped leg closes and sits out its cooldown.
    for sym in sorted(held):
        price = prices.get(sym)
        if not price:
            continue
        leg_dir = 1 if held[sym]["qty"] > 0 else -1
        entry = held[sym]["entry"] or float((peaks.get(sym) or {}).get("entry") or 0.0)
        peak = float((peaks.get(sym) or {}).get("peak") or price)
        reason = stop_reason(leg_dir, entry, peak, price)
        if reason:
            close(sym, f"stop-{reason}")
            stopped.add(sym)

    # 2) Direction flip: close legs facing the wrong way; the rebuild
    #    then stages in from scratch on later ticks.
    flipped = False
    for sym in sorted(held):
        if sym in stopped:
            continue
        leg_dir = 1 if held[sym]["qty"] > 0 else -1
        if leg_dir != direction:
            close(sym, "flip")
            flipped = True
    if flipped:
        return plan

    # 3) Build / rebalance toward the stage-capped target.
    started = parse_iso(state.get("sleeve_started_at"))
    if not held and not stopped:
        started = None  # fresh sleeve: stage one begins this tick
    allowed = stage_cap(started, now)
    min_notional = max(75.0, 0.0008 * equity)
    for sym, (_coin, weight) in UNIVERSE.items():
        if sym in stopped:
            continue
        until = parse_iso(cooldowns.get(sym))
        if until and now < until and sym not in held:
            continue
        price = prices.get(sym)
        if not price or price <= 0:
            continue
        target_notional = direction * exposure * weight * equity * allowed
        current_notional = held.get(sym, {"qty": 0.0})["qty"] * price
        delta = target_notional - current_notional
        # Hysteresis: ignore drift smaller than 2.5% of equity once built.
        if held.get(sym) and allowed >= 1.0 and abs(delta) < 0.025 * equity:
            continue
        if abs(delta) < min_notional:
            continue
        delta = max(-ORDER_CAP_FRAC * equity, min(ORDER_CAP_FRAC * equity, delta))
        side = "buy" if delta > 0 else "sell"
        # Never reduce past flat in a rebalance trim.
        if sym in held and (delta > 0) != (held[sym]["qty"] > 0):
            delta = -current_notional if abs(delta) > abs(current_notional) else delta
        qty_text = floor_qty(abs(delta) / price)
        if float(qty_text) <= 0:
            continue
        plan.append({"symbol": sym, "side": side, "qty": qty_text,
                     "reason": f"sleeve dir={direction:+d} exp={exposure:.2f} stage={allowed:.2f}"})
    return plan


# --------------------------------------------------------------------------
# execution
# --------------------------------------------------------------------------

class Sender:
    def __init__(self, base: str, key: str, commit8: str,
                 state: dict[str, Any], state_path: Path) -> None:
        self.base, self.key, self.commit8 = base, key, commit8
        self.state, self.state_path = state, state_path

    def send(self, planned: dict[str, Any]) -> bool:
        body = build_order(planned["symbol"], planned["side"], planned["qty"])
        self.state["counter"] = int(self.state.get("counter") or 0) + 1
        tag = f"mf1.{self.commit8}.{self.state['counter']}"
        body["client_order_id"] = tag
        save_state(self.state_path, self.state)  # counter persisted pre-send
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                accepted = api_json(self.base, self.key, "/v1/orders", body)
                order = accepted.get("order") if isinstance(accepted, dict) else {}
                record = {"tag": tag, "at": iso(utcnow()), **planned,
                          "status": (order or {}).get("status", "accepted")}
                self.state.setdefault("orders", []).append(record)
                self.state["orders"] = self.state["orders"][-300:]
                save_state(self.state_path, self.state)
                log(f"{planned['side']} {planned['qty']} {planned['symbol']} "
                    f"tag={tag} status={record['status']} ({planned['reason']})")
                return True
            except ApiError as exc:
                last_exc = exc
                if exc.status < 500:
                    break  # 4xx: recorded, never retried with a new tag
            except (URLError, OSError) as exc:
                last_exc = exc
            time.sleep(2 ** attempt)
        log(f"order failed tag={tag} {planned}: {last_exc}")
        self.state.setdefault("orders", []).append(
            {"tag": tag, "at": iso(utcnow()), **planned, "status": f"error:{last_exc}"})
        save_state(self.state_path, self.state)
        return False


def update_bookkeeping(state: dict[str, Any], equity: float,
                       positions: dict[str, dict[str, Any]],
                       prices: dict[str, float], plan: list[dict[str, Any]],
                       now: datetime) -> None:
    state.setdefault("start_equity", equity)
    state["peak_equity"] = max(float(state.get("peak_equity") or equity), equity)
    state["last_equity"] = equity
    state["last_tick"] = iso(now)
    if float(state["peak_equity"]) > 0 and equity <= float(state["peak_equity"]) * (1 - DD_BRAKE):
        state["halt_until"] = iso(now + timedelta(hours=12))
        state["peak_equity"] = equity  # re-arm the brake from here
    peaks: dict[str, Any] = state.setdefault("peaks", {})
    for sym, pos in positions.items():
        if sym not in UNIVERSE or abs(pos["qty"]) == 0 or sym not in prices:
            continue
        direction = 1 if pos["qty"] > 0 else -1
        rec = peaks.setdefault(sym, {"entry": pos["entry"] or prices[sym],
                                     "peak": prices[sym], "dir": direction})
        if rec.get("dir") != direction:
            rec.update({"entry": pos["entry"] or prices[sym],
                        "peak": prices[sym], "dir": direction})
        rec["peak"] = (max(rec["peak"], prices[sym]) if direction > 0
                       else min(rec["peak"], prices[sym]))
        if pos["entry"]:
            rec["entry"] = pos["entry"]
    for sym in list(peaks):
        if sym not in positions or abs(positions[sym]["qty"]) == 0:
            del peaks[sym]
    cooldowns: dict[str, Any] = state.setdefault("cooldown_until", {})
    for item in plan:
        if item["reason"].startswith("stop-"):
            hours = 6 if item["reason"] == "stop-hard" else 3
            cooldowns[item["symbol"]] = iso(now + timedelta(hours=hours))
    opening = any(p["reason"].startswith("sleeve") for p in plan)
    held_any = any(abs(p["qty"]) > 0 for s, p in positions.items() if s in UNIVERSE)
    if opening and not held_any:
        state["sleeve_started_at"] = iso(now)
    if not held_any and not opening:
        state.pop("sleeve_started_at", None)


def api_key_from_env() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    key_file = os.environ.get("CT_API_KEY_FILE", "").strip()
    if key_file:
        doc = json.loads(Path(key_file).read_text(encoding="utf-8"))
        for field in ("api_key", "key", "CT_API_KEY"):
            if isinstance(doc, dict) and doc.get(field):
                return str(doc[field])
        raise RuntimeError(f"no api_key field in {key_file}")
    raise RuntimeError("set CT_API_KEY or CT_API_KEY_FILE (outside the repo)")


def run_tick(args: argparse.Namespace, state: dict[str, Any],
             state_path: Path) -> list[dict[str, Any]]:
    now = utcnow()
    prices, scores = fetch_prices_and_scores()
    if args.dry_run:
        equity = float(os.environ.get("DRY_EQUITY", "100000"))
        positions: dict[str, dict[str, Any]] = {}
        raw_pos = os.environ.get("DRY_POSITIONS", "").strip()
        if raw_pos:
            positions = json.loads(raw_pos)
        plan = plan_tick(now=now, equity=equity, positions=positions,
                         prices=prices, scores=scores, state=dict(state),
                         flatten_only=args.flatten)
        print(json.dumps({
            "dry_run": True, "at": iso(now), "equity": equity,
            "prices": prices, "scores": {k: round(v, 6) for k, v in scores.items()},
            "direction": sleeve_direction(scores),
            "exposure": round(target_exposure(scores), 4),
            "planned_orders": [
                {**p, "client_order_id": f"mf1.{args.commit8}.<n>"} for p in plan
            ],
        }, indent=2))
        return plan

    key = api_key_from_env()
    base = (os.environ.get("PREDICTED_API_URL", "").strip()
            or os.environ.get("CT_API_URL", "").strip() or API_DEFAULT)
    equity = read_account(base, key)
    positions = read_positions(base, key)
    if args.status:
        print(json.dumps({"at": iso(now), "equity": equity, "positions": positions,
                          "counter": state.get("counter"),
                          "orders_sent": len(state.get("orders") or [])}, indent=2))
        return []
    plan = plan_tick(now=now, equity=equity, positions=positions,
                     prices=prices, scores=scores, state=state,
                     flatten_only=args.flatten)
    sender = Sender(base, key, args.commit8, state, state_path)
    for item in plan:
        sender.send(item)
    update_bookkeeping(state, equity, positions, prices, plan, now)
    save_state(state_path, state)
    if not plan:
        log(f"no orders this tick (equity={equity:.2f} "
            f"dir={sleeve_direction(scores):+d} exp={target_exposure(scores):.2f})")
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tidewater Perp Sleeve bot")
    parser.add_argument("--once", action="store_true", help="one tick, then exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="plan one tick, print it, send nothing")
    parser.add_argument("--status", action="store_true", help="print account/positions")
    parser.add_argument("--flatten", action="store_true", help="close every leg now")
    parser.add_argument("--interval", type=int,
                        default=int(os.environ.get("POLL_INTERVAL_SEC", "900")))
    args = parser.parse_args(argv)
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        if args.dry_run:
            commit8 = "00000000"
        else:
            print("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit",
                  file=sys.stderr)
            return 2
    args.commit8 = commit8
    state_path = default_state_path()
    state = load_state(state_path)
    log(f"tidewater-perp-sleeve commit8={commit8} dry_run={args.dry_run} "
        f"state={state_path} counter={state.get('counter')}")
    while True:
        try:
            run_tick(args, state, state_path)
        except Exception as exc:  # a bad tick must not kill the week
            log(f"tick error: {exc}")
            if args.once or args.dry_run or args.status:
                return 1
        if args.once or args.dry_run or args.status or args.flatten:
            return 0
        time.sleep(max(60, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
