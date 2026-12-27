"""Unit tests for the Tidewater Perp Sleeve (no network, no secrets)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import base64
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bind
import bot

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
PRICES = {
    "BTC-PERP.HYPERLIQUID": 90000.0,
    "ETH-PERP.HYPERLIQUID": 3000.0,
    "SOL-PERP.HYPERLIQUID": 140.0,
}
UP = {s: 0.01 for s in bot.UNIVERSE}
DOWN = {s: -0.01 for s in bot.UNIVERSE}
FLAT = {s: 0.0 for s in bot.UNIVERSE}


def plan(scores, positions=None, state=None, now=NOW, equity=100000.0, **kw):
    return bot.plan_tick(now=now, equity=equity, positions=positions or {},
                         prices=PRICES, scores=scores, state=state or {}, **kw)


class NonceTest(unittest.TestCase):
    def test_format_and_vector(self):
        nonce = bind.compute_bind_nonce("predicted-perps-week-01", "acct-1", "agt_abc")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        digest = hashlib.sha256(
            b"makefun predicted bind v1\npredicted-perps-week-01\nacct-1\nagt_abc"
        ).digest()
        expect = "mf1:" + base64.b32encode(digest).decode().rstrip("=").lower()[:40]
        self.assertEqual(nonce, expect)

    def test_bind_body_is_the_never_filling_spot_order(self):
        body = bind.bind_order_body(bind.compute_bind_nonce("s", "a", "agt_x"))
        self.assertEqual(body["symbol"], "BTC-USD")
        self.assertEqual(body["asset_class"], "crypto")
        self.assertEqual(body["qty"], "0.0001")
        self.assertEqual(body["limit_price"], "1")
        self.assertEqual(body["time_in_force"], "gtc")
        self.assertEqual(body["side"], "buy")
        self.assertEqual(body["type"], "limit")


class SignalTest(unittest.TestCase):
    def test_trend_score_signs(self):
        rising = [100.0 * (1.001 ** i) for i in range(96)]
        falling = [100.0 * (0.999 ** i) for i in range(96)]
        self.assertGreater(bot.trend_score(rising), 0.003)
        self.assertLess(bot.trend_score(falling), -0.003)
        self.assertEqual(bot.trend_score([100.0] * 10), 0.0)  # too short

    def test_direction_and_exposure_bounds(self):
        self.assertEqual(bot.sleeve_direction(UP), 1)
        self.assertEqual(bot.sleeve_direction(DOWN), -1)
        self.assertEqual(bot.sleeve_direction(FLAT), 1)
        self.assertAlmostEqual(bot.target_exposure(FLAT), bot.QUIET_EXPOSURE)
        huge = {s: 0.5 for s in bot.UNIVERSE}
        self.assertLessEqual(bot.target_exposure(huge), bot.MAX_EXPOSURE)
        self.assertGreaterEqual(bot.target_exposure(UP), bot.MIN_EXPOSURE)


class PlanTest(unittest.TestCase):
    def test_fresh_long_sleeve_is_stage_one_tranches(self):
        orders = plan(UP)
        self.assertEqual(len(orders), 3)
        self.assertTrue(all(o["side"] == "buy" for o in orders))
        for o in orders:
            notional = float(o["qty"]) * PRICES[o["symbol"]]
            self.assertLessEqual(notional, 0.25 * 100000)       # venue cap
            self.assertLessEqual(notional, bot.ORDER_CAP_FRAC * 100000 + 1)
        total = sum(float(o["qty"]) * PRICES[o["symbol"]] for o in orders)
        expect = bot.target_exposure(UP) * bot.STAGE_CAPS[0] * 100000
        self.assertAlmostEqual(total, expect, delta=expect * 0.02)

    def test_fresh_short_sleeve_sells(self):
        orders = plan(DOWN)
        self.assertEqual(len(orders), 3)
        self.assertTrue(all(o["side"] == "sell" for o in orders))

    def test_quiet_market_still_builds_small_sleeve(self):
        orders = plan(FLAT)
        self.assertEqual(len(orders), 3)  # fills gate by construction

    def test_stage_progression_adds_tranches(self):
        state = {"sleeve_started_at": bot.iso(NOW - timedelta(hours=4))}
        held = {
            s: {"qty": (bot.target_exposure(UP) * w * 0.4 * 100000) / PRICES[s],
                "qty_text": "1", "entry": PRICES[s]}
            for s, (_c, w) in bot.UNIVERSE.items()
        }
        orders = plan(UP, positions=held, state=state)
        self.assertEqual(len(orders), 3)
        self.assertTrue(all(o["side"] == "buy" for o in orders))

    def test_direction_flip_closes_before_rebuilding(self):
        held = {s: {"qty": 0.1, "qty_text": "0.1", "entry": PRICES[s]}
                for s in bot.UNIVERSE}
        orders = plan(DOWN, positions=held)
        self.assertEqual(len(orders), 3)
        self.assertTrue(all(o["side"] == "sell" for o in orders))
        self.assertTrue(all(o["reason"] == "flip" for o in orders))

    def test_hard_stop_closes_and_cools_down(self):
        held = {"BTC-PERP.HYPERLIQUID": {"qty": 0.1, "qty_text": "0.1",
                                         "entry": 90000.0 / 0.97}}
        orders = plan(UP, positions=held)
        btc = [o for o in orders if o["symbol"].startswith("BTC")]
        self.assertEqual(len(btc), 1)
        self.assertEqual(btc[0]["reason"], "stop-hard")
        self.assertEqual(btc[0]["side"], "sell")

    def test_trailing_stop(self):
        self.assertEqual(bot.stop_reason(1, 100.0, 102.0, 101.0), "trail")
        self.assertIsNone(bot.stop_reason(1, 100.0, 101.0, 100.5))
        self.assertEqual(bot.stop_reason(-1, 100.0, 98.0, 99.0), "trail")
        self.assertEqual(bot.stop_reason(1, 100.0, 100.0, 97.0), "hard")

    def test_flatten_window_closes_everything_opens_nothing(self):
        held = {s: {"qty": -0.2, "qty_text": "-0.2", "entry": PRICES[s]}
                for s in bot.UNIVERSE}
        late = bot.RACE_END - timedelta(minutes=30)
        orders = plan(UP, positions=held, now=late)
        self.assertEqual(len(orders), 3)
        self.assertTrue(all(o["side"] == "buy" for o in orders))  # cover shorts
        self.assertTrue(all(o["reason"] == "flatten" for o in orders))
        self.assertEqual(plan(UP, now=late), [])  # flat stays flat

    def test_dd_brake_flattens(self):
        held = {"ETH-PERP.HYPERLIQUID": {"qty": 2.0, "qty_text": "2",
                                         "entry": 3000.0}}
        orders = plan(UP, positions=held, equity=93000.0,
                      state={"peak_equity": 100000.0, "start_equity": 100000.0})
        self.assertEqual([o["reason"] for o in orders], ["dd-brake"])

    def test_order_builder_refuses_spot(self):
        with self.assertRaises(ValueError):
            bot.build_order("BTC-USD", "buy", "0.1")
        body = bot.build_order("SOL-PERP.HYPERLIQUID", "sell", "1.5")
        self.assertEqual(body["asset_class"], "crypto")
        self.assertEqual(body["type"], "market")

    def test_tag_format(self):
        self.assertRegex(f"mf1.{'a1b2c3d4'}.7", r"^mf1\.[0-9a-f]{8}\.\d+$")
        self.assertIsNotNone(bot.COMMIT8_RE.match("0123abcd"))
        self.assertIsNone(bot.COMMIT8_RE.match("xyz"))


class MainCopyTest(unittest.TestCase):
    def test_byte_identical_copy(self):
        import main as entry
        payload = b'{"handle":"x","order":{},"receipt":{}}\n\x00\xff'
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "bot")
            out_dir = os.path.join(tmp, "output")
            os.makedirs(src_dir)
            with open(os.path.join(src_dir, "PREDICTED.json"), "wb") as fh:
                fh.write(payload)
            old = {k: os.environ.get(k) for k in ("MAKEFUN_BOT_DIR", "MAKEFUN_OUTPUT_DIR")}
            os.environ["MAKEFUN_BOT_DIR"] = src_dir
            os.environ["MAKEFUN_OUTPUT_DIR"] = out_dir
            try:
                self.assertEqual(entry.main(), 0)
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            with open(os.path.join(out_dir, "PREDICTED.json"), "rb") as fh:
                self.assertEqual(fh.read(), payload)


if __name__ == "__main__":
    unittest.main()
