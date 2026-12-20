# Hourly Solana Trading Bot Sprint

An entry for the make.fun contest Hourly Solana Trading Bot Sprint, slug u-vinzsenzo-hourly-solana-trading-5475075b. The bot trades ten thousand paper USDC across seven Solana assets on replayed hourly bars, long only. An equal weight index of the seven sets the regime: the book is invested while the index is above its own 24 bar EMA and in cash while it is below. When invested it holds the four strongest risk adjusted 24 hour momentum names, inverse volatility weighted and capped at 24 percent of equity each, and it scales in over two bars so one open cannot set the entry price. A 15 percent trailing stop, a 4 bar re entry pause and an 8 percent equity drawdown brake bound the damage, and every order is sized against the pool depth and the fee and slippage budget. No kit files are vendored: the stdin and stdout protocol is implemented directly from the published schema.

[![make.fun contest](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)
[![contest rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/gagbe88/solana-hourly-bot-dec20/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)
[![contest reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/gagbe88/solana-hourly-bot-dec20/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)

## Dev run

Graded with the kit grader on the published dev window, one hundred and thirty six hourly bars of FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF.

| measure | bot | momentum baseline | buy and hold |
| --- | --- | --- | --- |
| net PnL (USDC) | -169.40 | -268.23 | -869.34 |
| return | -1.69% | -2.68% | -8.69% |
| max drawdown | 2.73% | 5.66% | 10.92% |
| trades | 58 | 19 | 7 |

The same bot at double fees returns -259.97 USDC against -887.60 for buy and hold, and the two grader runs produced identical action logs. Stress runs on rolling 72 bar windows of the dev data beat buy and hold in eleven of seventeen cuts, with a median margin of +223 USDC and a worst drawdown of 4.6 percent.

## Run

```bash
python3 main.py < bars.ndjson > replies.ndjson
```

The bot speaks agent-fun/bars-replay/v1 on stdin and stdout, reads nothing else and holds no secrets.
