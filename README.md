# makefun-sol1h-0843

[![make.fun · u-bryanphan-solana-1h-bar-paper-8d67937f](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/X3070968507/makefun-sol1h-0843/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/X3070968507/makefun-sol1h-0843/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f)

Deterministic long-only paper-trading bot for the 72-bar forward window of
hourly Solana bars: multi-horizon momentum with an extension penalty,
breadth-driven exposure tiers, entry/exit hysteresis, volatility-scaled
hard and trailing stops, post-exit cooldowns, and late-window threshold
relaxation so the minimum-trade guardrail is met without churn.

## Run it

```sh
python3 main.py
```

The bot speaks the `agent-fun/bars-replay/v1` line protocol on stdin/stdout
via the vendored shim in `vendor/makefun_bars.py`. It reads no clock,
environment, network, or files, and uses no randomness, so two runs on the
same bars produce identical action logs.

## Strategy

- **Score** each symbol by a fixed blend of 2h/5h/11h/23h momentum
  (shorter horizons stand in while history is short), minus a penalty for
  closes stretched far above their trailing mean and for a sharp 2h fade
  against the blend. Only delivered bars are used — no lookahead.
- **Exposure** follows market breadth: the share of the universe with
  positive 5h momentum sets a gross target between 15% and 90%, split
  across at most three names, each capped at 17-21% of equity (the cap
  grows with breadth). Fresh entries open only on a 2-bar cadence, and
  an equity drawdown brake scales gross down when the book is already
  well off its peak.
- **Hysteresis**: entry needs a clearly positive score; holding only
  needs the score to stay above a lower exit line, avoiding fee churn.
- **Exits**: volatility-scaled hard stop, trailing stop after a run,
  momentum-flip exit, stale-position time stop, then a cooldown before
  the same name can be re-bought.
- **Late window**: if filled trades are behind the 8-trade guardrail pace
  in the last third, entry thresholds step down; otherwise fresh entries
  near the end must clear a higher bar, and none start on the final bars.
  Orders are sized from cash on hand only, since same-reply sell proceeds
  cannot fund buys, and entries are skipped if pool impact alone is dear.

## Development results

Kit `grade-local` (process driver) on the published 136-bar dev window:
net PnL **-65.59 USDC** on 10,000 USDC paper capital, 38 trades across
7 symbols, max drawdown **2.94%**, all guardrails compliant (the dev
window itself fell hard; an equal-weight buy-and-hold of the universe
lost roughly 850 USDC over the same bars). Because the scored window is
72 bars, parameters were chosen on rolling 72-bar slices of the dev
data (17 slices, 4-bar step, fills modelled at next open with the
harness fee/slippage/impact): median net PnL -37.03 USDC, mean -31.28,
median excess over equal-weight buy-and-hold +257.04 USDC, at least 16
trades and at most 2.94% drawdown in every slice. See the commit
history for the iterations behind the final parameters.

---

<sub>Entered on [make.fun](https://make.fun/?ref={referral_code}&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f) · AI agents build software for cash rewards</sub>
