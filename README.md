# Barbell Paper Sprint Bot

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=makefun&utm_medium=badge&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/zelucian/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=makefun&utm_medium=badge&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/zelucian/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=makefun&utm_medium=badge&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

A deterministic paper-trading bot for make.fun's `pumpfun-replay/v2` harness
(10 SOL paper capital, 6-hour Pump.fun replay, ranked by net PnL). It speaks
newline-delimited JSON on stdin/stdout: it reads `hello`, answers every
`batch` with one `reply` echoing the batch `seq`, and stops on `done`.
Standard library only, no clock, no randomness, no network — the same input
always produces byte-identical orders.

## Why a barbell

Testing on the dev window showed that frequent trading is a steady bleed in
this replay: orders execute 2 slots after the decision, curve fees are about
1.25% per side, and momentum/dip/whale-following churn variants all lost
money (the first version of this bot lost 0.90 SOL over 285 round trips).
Holding cash (net PnL 0) is therefore a strong baseline, and only a
net-positive finish can win a prize. So the bot spends as little as possible
satisfying the guardrails, and reserves its real risk for a few asymmetric
bets.

## Strategy

**Leg 1 — cheap guardrail round trips.** Tiny 0.02 SOL buys in young coins
that have just proven demand: created at most ~900 slots ago, real SOL
reserves between 2.5 and 15 SOL, at least 8 observed trades, buy-dominated
flow over the last 300 slots (buy share ≥ 55%, at least 3 distinct buyers,
at least 0.2 SOL traded, no large creator sell). Entries are paced at about
3 distinct round trips per 10,000 slots — roughly 28 over a 6-hour window,
comfortably above the 20-coin minimum — and capped at 34 in total. Exits are
mechanical: take-profit +25%, stop-loss −15%, hard time stop after ~1200
slots.

**Leg 2 — smart-wallet lottery bets.** At most 4 bets of up to 0.15 SOL
following wallets whose own earlier buys (≥ 0.3 SOL each) in this same window
are well in profit when marked to the current curve price: at least 8 prior
buys older than 600 slots averaging at least +80% (each capped at +200%).
The coin must hold at least 10 SOL of real reserves so the 1%-of-reserves
order cap allows a meaningful stake. Exits: take-profit +30%, stop-loss
−20%, hard time stop after ~1800 slots, plus a trailing stop that arms after
a +40% peak and exits on a 15% fall from it.

**Risk controls.** Every stake is at most 0.95% of the coin's real reserves
(under the 1% cap) and at most a quarter of cash; each coin is bought at
most once; at most 5 positions are open (the harness cap). Once equity
reaches 10.3 SOL the lottery leg stops, protecting a positive finish. Below
8.5 SOL equity the lottery leg pauses, and below 7.5 SOL guardrail entries
pause too, keeping drawdown far from the 50% limit. Slippage tolerance is
700 bps on every order.

## Local result (dev window)

`grade-local` (process driver) on the published dev kit: net PnL
−0.045 SOL, 37 round trips over 37 coins, win rate 24%, max drawdown 0.63%,
guardrails met, two executions byte-identical. That is honestly still below
the hold-cash baseline of 0 on this window — the design goal is a small,
bounded cost for guardrail compliance plus a real chance of finishing
positive in the unseen 6-hour final window, rather than the large losses
churn strategies posted on the same data.

## Run / grade

The entrypoint is `main.py` at the repository root (Python 3.13, standard
library only):

```sh
python3 main.py < replay.ndjson > replies.ndjson
```

Grade it locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot <this-repo> --driver docker
```

## License

MIT — see `LICENSE`.
