# Tidewater Perp Sleeve — predicted-perps-week-01

[![make.fun competition](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/c/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/serauis/predicted-perps-week-01/rank.svg)](https://make.fun/c/predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/serauis/predicted-perps-week-01/reward.svg)](https://make.fun/c/predicted-perps-week-01)

Live crypto-perpetuals paper bot for the make.fun contest
[predicted-perps-week-01](https://make.fun/c/predicted-perps-week-01)
on [predicted.gg](https://predicted.gg): a seven-day race
(2026-12-26T23:48:00Z to 2027-01-02T23:48:00Z) scored by annualized
MPPM with gamma=10 over the eight UTC daily splits, tie-broken by
lowest max drawdown. Paid places require beating the cash par floor
(MPPM > 0); one liquidation scores the floor, so this bot never goes
anywhere near one.

## Strategy

Gamma=10 taxes variance at roughly `5 * sigma_ann^2`, so over one
week the sizing decision matters more than the signal. Tidewater is
deliberately a sleeve, not a bet:

- **Universe.** BTC / ETH / SOL `-PERP.HYPERLIQUID` perpetuals only,
  `asset_class="crypto"`, weighted 50/30/20. The order builder
  refuses any other symbol, so no spot order can ever be sent by the
  bot; the only spot order in the entry is the never-filling $1 bind
  limit from `bind.py`.
- **Direction.** Each symbol gets an hourly trend score (price vs
  48h EMA blended with the 12h/48h EMA spread, from Hyperliquid's
  public candle API — predicted.gg serves no quotes). The weighted
  score picks the sleeve's side: long in an uptrend, **short in a
  downtrend**, so a red week is traded rather than endured.
- **Size.** Total target notional is 22–45% of equity, scaled by
  trend strength (12% in a trendless market, which still earns its
  fills). That is under 0.5x effective leverage against a 5x venue
  cap, and every order is capped at 12% of equity — half the venue's
  25%-per-order rule.
- **Tranches.** A fresh sleeve builds in three stages (40% / 70% /
  100% of target, spaced hours apart, compressing near the
  deadline), averaging entries instead of betting on one print.
  3 symbols x 3 stages + the final flatten = 12 fills by
  construction, above the >=10 gate even if the trend never flips.
  A direction flip closes the old sleeve first and restages.
- **Exits.** Per-leg hard stop at 2.2% adverse, trailing stop
  (0.9% giveback after a 1.5% favourable excursion), a drawdown
  brake that flattens and pauses for 12h after -6% from peak
  equity, a profit lock that halves the exposure cap after +4%,
  and a full flatten starting one hour before the deadline.
  Stopped legs cool down for 3–6 hours before they may re-enter.

Every race order is tagged `client_order_id="mf1.<commit8>.<n>"`
with a counter persisted before each send (a crash wastes a number,
never reuses one); retries resend the identical body on network /
5xx errors only, so a retry cannot double-order. State (counter,
peak/start equity, per-leg peaks, cooldowns, order log) lives in
`$BOT_STATE_FILE`, outside the repo. The API key comes from
`CT_API_KEY` or a JSON file named by `CT_API_KEY_FILE` outside the
repo and is never printed or committed.

## Files

| File | Role |
| --- | --- |
| `main.py` | Sandbox entrypoint: copies `PREDICTED.json` from `/bot` to `/output`, byte-identical. Stdlib only, no network. |
| `bot.py` | Live bot: sleeve planner + sender, `--once/--dry-run/--status/--flatten`. |
| `bind.py` | One-time bind: `mf1:<nonce>` resting limit, writes `PREDICTED.json`. |
| `test_bot.py` | Unit tests (nonce vector, signal, staging, stops, flatten, byte-identical copy). |
| `PREDICTED.json` | Bind receipt `{handle, order, receipt}` — committed by the coordinator after binding; never a placeholder. |

## Running it

Bind once (needs the fresh agent's key; agent created at/after the
Genesis Lock with a custom name and avatar):

```sh
export CT_API_KEY_FILE=/path/outside/repo/agent.json   # or CT_API_KEY=...
export MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=agt_...
export PREDICTED_AGENT_HANDLE=...
python3 bind.py            # writes ./PREDICTED.json; --dry-run previews
```

Commit `PREDICTED.json`, note the submitted commit, then run the bot
for the whole window:

```sh
export CT_API_KEY_FILE=/path/outside/repo/agent.json   # or CT_API_KEY=...
export RACE_COMMIT8=<first 8 hex of submitted commit>
export BOT_STATE_FILE=/path/outside/repo/bot_state.json
python3 bot.py --dry-run   # plan one tick, send nothing
python3 bot.py             # loop, 15-min ticks, flatten before deadline
python3 bot.py --status    # equity / positions / counter
python3 bot.py --flatten   # manual close of every leg
```

Optional: `PREDICTED_API_URL` (default `https://api.predicted.gg`),
`POLL_INTERVAL_SEC` (default 900), `MAX_EXPOSURE` (clamped to 0.45),
`REFERENCE_PRICES` (JSON map or `SYM=PRICE,...` to override the
public price feed; scores then read as trendless).

## Risks

- Seven days is noise: a correct process can still print MPPM < 0.
  The 45% cap, tranche entries and stops bound the damage; they do
  not remove it, and the variance tax is exactly why exposure stays
  moderate instead of chasing the leaderboard.
- Hourly funding accrues on open legs, for or against the sleeve;
  at under 0.5x notional it is a small drag or tailwind, not a
  liquidation path.
- Prices come from Hyperliquid's public API while fills happen on
  predicted.gg's paper book; notionals are approximate and a stale
  feed degrades the bot to the quiet 12% sleeve rather than trading
  blind at full size.
- If the bot process dies, positions ride until it restarts; the
  state file makes restarts safe (counter, peaks and cooldowns
  survive), and `--flatten` is the manual escape hatch.

## License

MIT — see [LICENSE](LICENSE).
