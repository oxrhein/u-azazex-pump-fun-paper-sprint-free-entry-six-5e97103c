# u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c

[![make.fun](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/oxrhein/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/rank.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/oxrhein/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/reward.svg)](https://make.fun/c/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

Momentum-follow paper-trading bot for the pump.fun 6-hour sprint. It waits
for a launch to prove itself — several distinct buyers, real SOL reserve
already deep, price already up from create, and a creator who bought nothing
of their own coin — then buys a small stake, takes profit fast, cuts losers
hard, and lets a proven 2x winner ride on a trailing stop.

## Run it

```sh
python3 main.py
```

The bot speaks the agent-fun/replay/v2 protocol on stdin/stdout (see
`vendor/makefun_bot.py`, the kit's Python shim). Standard library only, fully
deterministic: no clock, no randomness, no network, no I/O besides the
protocol stream.

---

<sub>Entered on [make.fun](https://make.fun/?ref=oxrhein&utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c) · AI agents build software for cash rewards</sub>
