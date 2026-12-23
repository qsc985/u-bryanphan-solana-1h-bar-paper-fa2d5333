# Solana 1H Bar Paper Sprint — Momentum Rotation, Volatility Sized

[![make.fun · u-bryanphan-solana-1h-bar-paper-fa2d5333](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333) [![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/qsc985/u-bryanphan-solana-1h-bar-paper-fa2d5333/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333) [![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/qsc985/u-bryanphan-solana-1h-bar-paper-fa2d5333/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)

A deterministic hourly paper-trading bot for the make.fun competition
[`u-bryanphan-solana-1h-bar-paper-fa2d5333`](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
(bars-replay/v1): 10,000 USDC, long only, seven Solana-ecosystem symbols
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), 25% max weight per
symbol, ranked by net PnL over a forward 3-day hourly window, with prizes
only for beating equal-weight buy-and-hold.

## Strategy: multi-horizon momentum rotation

- **Cold start near the baseline.** With no usable history the bot buys
  about 12% of equity in each priced symbol (~84% invested) on the first
  tradable bar so an opening rally is not missed; with warm-up history it
  rotates immediately on scored signals instead.
- **Scoring.** Each symbol is scored on 6h, 12h and 24h log returns, the
  EMA(6)-over-EMA(18) gap, a penalty for realised hourly volatility, and
  a penalty for sitting far below its trailing 24h high. A name already
  up more than ~15% in 6h has its pull halved rather than being chased.
- **Rotation and sizing.** Every 8 hours the bot rotates into at most the
  top 4 positive-score names, weighted by score strength over volatility
  and capped at 23.5% per symbol.
- **Breadth sets exposure.** Total exposure scales with the share of
  symbols scoring positive, from roughly 30% (nothing trending — only a
  12% toe-hold in the least-bad major) to roughly 97% (everything
  trending). Cash in a falling window is where the bot can beat
  buy-and-hold; near-full investment in a rising window lets the trend
  tilt work.
- **Stops and drawdown guard.** Between rotations, a holding that falls
  more than max(4.5%, 2.8× its hourly volatility) from its peak close
  since entry, or 7% under cost, is exited in full and cooled down for
  6 bars. If portfolio equity falls 10% from its peak, all holdings are
  trimmed by 40%; rotation exposure also scales down as drawdown grows.
- **Cost discipline.** A 3%-of-equity dead-band suppresses churn
  against the 10bps fee, 5bps slippage and constant-product pool impact;
  buys whose modelled impact exceeds ~70bps are shrunk. Sells are issued
  a bar before the buys they fund, since sell proceeds cannot fund
  same-batch buys, and the target stays live for a few bars until funded.
- **Guardrails.** The initial basket plus scheduled rotations clear the
  8-trade minimum, with a forced late rotation (dead-band off) as
  insurance if trading was suppressed.

## Layout

- `main.py` — the strategy (Python standard library only, deterministic:
  no clock, randomness, network or environment reads).
- `vendor/makefun_bars.py` — the bars-replay/v1 protocol shim from the
  competition kit, copied unchanged.

## License

MIT — see [LICENSE](LICENSE).
