# Meridian Options Theta — predicted-options-all-week-01

![rank](https://make.fun/badge/predicted-options-all-week-01/Flowjack94/predicted-options-all-week-01/rank.svg)
![reward](https://make.fun/badge/predicted-options-all-week-01/Flowjack94/predicted-options-all-week-01/reward.svg)

A conservative live **paper-trading** options bot for the make.fun
`predicted-options-all-week-01` five-session race on
[predicted.gg](https://predicted.gg/). No real money moves: the agent
trades simulated options against live quotes.

## Why this shape

Rank is annualized **MPPM(gamma = 10)** over five NYSE trading-day splits,
and a paid place needs MPPM > 0 — beat cash. At gamma 10, variance is
punished roughly like a `(gamma/2) * sigma^2` drag, so a leveraged lottery
ticket is exactly wrong. Long premium bleeds theta every day; the steady
way to finish above cash is to *sell* small amounts of far-out-of-the-money
premium and let time decay work, with stops that cap any one leg's damage:

- **Options only** — every race order is `asset_class: "option"` (Deribit
  USDC BTC/ETH options 24/7, plus one US listed SPY put in the regular
  session so the window signs on the NYSE grid). A stock or crypto fill
  would fail the purity gate, so the bot refuses any non-option symbol.
  (The one resting BTC-USD bind order in `bind.py` never fills.)
- **Short strangles, tiny** — BTC call ~+10% / put ~-10% (0.15 BTC per
  leg) and ETH call ~+12% / put ~-12% (0.8 ETH per leg), 29JAN27 expiry,
  plus one SPY put ~6% below spot (15JAN27). Premium collected is roughly
  0.5% of the $100k paper equity; theta at entry is roughly $15–20/day.
- **Hard buyback stops** — a leg is closed if its mark reaches 1.9x the
  entry premium or spot comes within 2.5% of the strike, so a fast move
  costs a few hundred dollars at most, never a ruinous day. Legs that
  decay to 0.35x entry after a day are bought back and recycled at fresh
  strikes (max 3 entries per leg, 12h cooldown).
- **Portfolio circuit breaker** — equity down 0.8% from race start flattens
  everything and halts, protecting the remaining daily splits.
- **Activity gates covered** — every race order is tagged
  `mf1.<commit8>.<n>`; a fill-pace check adds tiny ETH option round trips
  late in the race if fills fall behind the pace needed for 14 by the
  deadline (gate is 10). Everything flattens before the deadline.

Quotes come from Deribit's public ticker/index API and Yahoo Finance's
chart API for SPY spot, because predicted.gg serves no quotes by design.
The SPY put limit price is a Black-Scholes estimate at 17% vol, discounted
so the order crosses the bid (the venue fills a sell at the bid).

## Layout

- `main.py` — offline sandbox entrypoint: copies `PREDICTED.json` to
  `/output/PREDICTED.json` byte for byte.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the fresh
  predicted.gg agent (resting far-below-touch bind order + signed receipt).
- `bind.py` — computes the deterministic `mf1:` bind nonce, places the
  resting bind order, writes `PREDICTED.json`.
- `bot.py` — the live strategy (stdlib only, Python 3.13).
- `tests/test_bot.py` — nonce, symbol, strike, pricing, exit and session
  tests.

## Run

```sh
# quote check, no orders
python3 bot.py --dry-run

# live loop until the race window closes (2027-01-04T21:30Z)
CT_API_KEY=... RACE_COMMIT8=<commit8> python3 bot.py --interval 300
```

Secrets are read from the environment only and are never committed.

## License

MIT — see `LICENSE`.
