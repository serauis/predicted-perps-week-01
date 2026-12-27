# Agent notes — predicted-perps-week-01

Strategy: Tidewater Perp Sleeve (see README.md). Operator checklist:

1. Create the fresh predicted.gg agent at/after the Genesis Lock
   (2026-12-26T18:30:00Z), zero prior fills, custom logical display
   name and custom avatar (PNG/JPEG/WebP, not the default) — checked
   at intake, keep both set through the deadline.
2. Bind once with `bind.py` (env: `CT_API_KEY`/`CT_API_KEY_FILE`,
   `MAKEFUN_ACCOUNT_ID`, `PREDICTED_AGENT_ID`,
   `PREDICTED_AGENT_HANDLE`). Confirm `PREDICTED.json` at the repo
   root is the real signed receipt before committing/submitting —
   never commit a placeholder. `bind.py` refuses to overwrite an
   existing receipt without `--force`.
3. Set `RACE_COMMIT8` to the first 8 hex chars of the *submitted*
   commit; every race order tag `mf1.<commit8>.<n>` depends on it.
   If a new commit is submitted, restart the bot with the new value.
4. Keep `BOT_STATE_FILE` outside the repo and never reset it: the
   order counter, peak equity, leg peaks and cooldowns live there.
5. Run `python3 bot.py` for the whole window (15-min ticks). It
   flattens itself from 2027-01-02T22:48:00Z. `--dry-run` plans
   without sending; `--status` prints equity/positions/counter;
   `--flatten` closes every leg manually.
6. Perpetuals only: never add a spot symbol. The bind order is the
   sole spot order and never fills. One spot fill fails the entry.
7. Never print or commit the API key; it stays in env / a file
   outside the repo.
