"""Selective sniper + runner ride: a pump.fun 6h paper-trading bot.

Strategy (chosen from offline replay sweeps over the kit's dev window,
Nov 2-3 2026, plus a feature study of what predicts a pump):
- The dev window is hostile: almost every launch dumps, and the best coin
  in it only ever ran a few percent. Broad sniping bleeds on fees
  (a 0.05 SOL stake pays ~2.9% per round trip in curve + tx fees), and
  momentum-chasing buys the top after the pump already happened.
- What actually separates the survivors in this window is the launch
  itself: coins whose creator bought at most 1 SOL of their own coin in
  the create slot, whose curve already holds >= 1 SOL of real reserve,
  and which one or two other wallets bought in the first slots. Those
  coins lose slowly instead of rug-pulling, so a fast +12% take-profit
  with a wide -30% stop and a 30-slot max hold banks the small pumps
  while the losers are cut before they bleed out. A coin that goes quiet
  for 10 slots is exited as stale: dead coins only drift down.
- Selectivity is capped by the guardrail: the final is 6 hours, so the
  filters must still let through ~40 coins in a 6h slice of the dev
  window (the 20-coin minimum needs a 2x margin, because the final
  window's launch rate is unknown). Looser creator-buy / buyer caps
  trade more coins but bleed more; this set is the best point found
  that stays positive on the 6h slice (+0.037 SOL) with 41 coins.
- Size is small on purpose: a 0.03 SOL stake keeps the fixed tx fee
  (105k lamports per order) a small share of each trade while keeping
  enough coins in play to clear the 20-coin guardrail in a 6h final.
- A position that reaches 2x its basis switches to ride mode: TP/SL and
  max-hold no longer apply, and it exits only on a 25% trailing stop or
  a dev sell. In the dev window nothing ever reaches 2x, so the rider
  costs nothing there; in the final it is the only way to catch a runner
  instead of capping it at +12%.

Deterministic: no clock, no randomness, no I/O besides the protocol
stream; iteration order is dict insertion order only. Standard library only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000
FEE_BPS = 125  # protocol 95 + creator 30 bps charged by the curve on each side

# --- Entry filters (swept on the kit dev window) ---
MIN_AGE = 0            # youngest age (slots since create) at which a coin may be bought
MAX_AGE = 3            # oldest age at which a first buy may still be decided
STAKE = 30_000_000     # 0.03 SOL per coin in total
MIN_BUY = 5_000_000    # smallest single buy worth paying the tx fee for
MIN_REAL_SOL = 1_000_000_000    # real SOL reserve window at decision time
MAX_REAL_SOL = 30_000_000_000
MAX_DEV_BUY = 1_000_000_000  # creator's own buys in the create slot, at most
MIN_TRADES = 0
MIN_BUYERS = 1
MAX_BUYERS = 2         # at most two other wallets bought in before entry
MAX_SELL_RATIO_BPS = 10_000
MAX_BIG_SELL_BPS = 10_000
MIN_RUNUP_BPS = 0
MAX_RUNUP_BPS = 1_000_000
FLOW_WINDOW = 10       # slots of recent flow looked at
MIN_FLOW = -(10 ** 15)
MIN_RECENT_BUYERS = 0
SKIP_DEV_SOLD = True
BUY_SLIPPAGE_BPS = 10_000

# --- Exits ---
TP_BPS = 1_200        # +12% take profit
SL_BPS = 3_000        # -30% stop loss
MAX_HOLD = 30         # slots; a position that never moves is closed
STALE_SLOTS = 10      # exit when no trade has hit the coin for this long
EXIT_ON_DEV_SELL = True
RIDE_MULT_BPS = 20_000  # 2x basis: switch a proven winner to ride mode
RIDE_TRAIL_BPS = 2_500  # in ride mode exit 25% below the peak value


def sell_value(tokens, vq, vt):
    """What selling `tokens` against (vq, vt) pays after curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return q - (q * FEE_BPS + BPS - 1) // BPS


class Coin:
    __slots__ = (
        "mint", "create_slot", "creator", "vq0", "vt0", "dev_buy", "trades",
        "buyers", "bought", "sold_by_others", "big_sell_bps", "dev_sold",
        "last_trade_slot", "recent", "spent_sent",
        "done", "complete",
    )

    def __init__(self, mint, create_slot, creator, vq0, vt0):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.dev_buy = 0
        self.trades = 0
        self.buyers = set()
        self.bought = 0
        self.sold_by_others = 0
        self.big_sell_bps = 0
        self.dev_sold = False
        self.last_trade_slot = create_slot
        self.recent = []  # (slot, is_buy, sol, user), oldest first
        self.spent_sent = 0
        self.done = False
        self.complete = False


class Held:
    __slots__ = ("opened_slot", "tx_paid", "best", "dev_sold_at_open", "riding")

    def __init__(self, opened_slot, tx_paid, dev_sold_at_open):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.best = 0
        self.dev_sold_at_open = dev_sold_at_open
        self.riding = False


class Bot:
    def __init__(self):
        self.coins = {}          # mint -> Coin, insertion order
        self.held = {}           # mint -> Held
        self.selling = {}        # mint -> True (a sell is in flight)

    # -- event intake -------------------------------------------------
    def read_events(self, batch):
        for e in batch["events"]:
            kind = e["event"]
            if kind == "CreateEvent":
                self.coins[e["mint"]] = Coin(
                    e["mint"], e["slot"], e["creator"],
                    int(e["virtual_quote_reserves"]),
                    int(e["virtual_token_reserves"]),
                )
            elif kind == "TradeEvent":
                c = self.coins.get(e["mint"])
                if c is None:
                    continue
                sol = int(e["sol_amount"])
                c.trades += 1
                c.last_trade_slot = e["slot"]
                c.recent.append((e["slot"], e["is_buy"], sol, e["user"]))
                is_dev = e["user"] == c.creator
                if e["is_buy"]:
                    c.bought += sol
                    if is_dev and e["slot"] == c.create_slot:
                        c.dev_buy += sol
                    elif not is_dev:
                        c.buyers.add(e["user"])
                elif is_dev:
                    c.dev_sold = True
                else:
                    c.sold_by_others += sol
                    rq_before = int(e["real_quote_reserves"]) + sol
                    if rq_before > 0:
                        bps = (sol * BPS) // rq_before
                        if bps > c.big_sell_bps:
                            c.big_sell_bps = bps
            else:  # CompleteEvent
                c = self.coins.get(e["mint"])
                if c is not None:
                    c.complete = True
                    c.done = True

    def flow(self, coin, slot):
        """Net lamports bought minus sold and distinct buyers, last FLOW_WINDOW slots."""
        start = slot - FLOW_WINDOW
        drop = 0
        while drop < len(coin.recent) and coin.recent[drop][0] <= start:
            drop += 1
        if drop:
            del coin.recent[:drop]
        net = 0
        buyers = set()
        for (_slot, is_buy, sol, user) in coin.recent:
            if is_buy:
                net += sol
                if user != coin.creator:
                    buyers.add(user)
            else:
                net -= sol
        return net, len(buyers)

    def has_pending(self, state, mint, side):
        for p in state.pending.values():
            if p.order["mint"] == mint and p.order["side"] == side:
                return True
        return False

    # -- main callback ------------------------------------------------
    def on_batch(self, state, batch):
        self.read_events(batch)
        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        marks = {}
        for m in batch["marks"]:
            marks[m["mint"]] = (int(m["virtual_quote_reserves"]),
                                int(m["virtual_token_reserves"]))

        # Bookkeeping from fills: tx fees paid, positions opened, harness closes.
        for f in batch["fills"]:
            if f["client_id"].startswith("_"):
                self.held.pop(f["mint"], None)
                self.selling.pop(f["mint"], None)
                continue
            h = self.held.get(f["mint"])
            if f["status"] != "rejected" and h is not None:
                h.tx_paid += int(f["tx_fee_lamports"])
            if (f["side"] == "buy" and f["status"] == "filled"
                    and h is None):
                coin = self.coins.get(f["mint"])
                self.held[f["mint"]] = Held(
                    f["slot"], int(f["tx_fee_lamports"]),
                    coin.dev_sold if coin is not None else False)
        for mint in list(self.selling):
            if not self.has_pending(state, mint, "sell"):
                del self.selling[mint]
        for mint in list(self.held):
            if (mint not in state.positions and mint not in self.selling
                    and not self.has_pending(state, mint, "buy")):
                del self.held[mint]

        # Exits first.
        for mint, pos in list(state.positions.items()):
            if len(orders) >= cap:
                break
            if mint in self.selling:
                continue
            coin = self.coins.get(mint)
            h = self.held.get(mint)
            if h is None:
                h = Held(state.slot, tx,
                         coin.dev_sold if coin is not None else False)
                self.held[mint] = h
            mk = marks.get(mint)
            if mk is None:
                curve = state.curves.get(mint)
                if curve is None:
                    continue
                mk = (curve.virtual_quote_reserves,
                      curve.virtual_token_reserves)
            value = sell_value(int(pos.token_amount), mk[0], mk[1]) - tx
            basis = int(pos.cost_lamports) + h.tx_paid
            if value > h.best:
                h.best = value
            if not h.riding and basis > 0 and value * BPS >= basis * RIDE_MULT_BPS:
                h.riding = True
                h.best = value
            exit_now = False
            if basis > 0 and not h.riding:
                if value * BPS >= basis * (BPS + TP_BPS):
                    exit_now = True
                if value * BPS <= basis * (BPS - SL_BPS):
                    exit_now = True
            if h.riding:
                if value * BPS <= h.best * (BPS - RIDE_TRAIL_BPS):
                    exit_now = True
            if not h.riding and state.slot - h.opened_slot >= MAX_HOLD:
                exit_now = True
            if coin is not None and STALE_SLOTS and state.slot - coin.last_trade_slot >= STALE_SLOTS:
                exit_now = True
            if (coin is not None and EXIT_ON_DEV_SELL and coin.dev_sold
                    and not h.dev_sold_at_open):
                exit_now = True
            if not exit_now:
                continue
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": int(pos.token_amount),
                           "max_slippage_bps": 10_000})
            self.selling[mint] = True
            if coin is not None:
                coin.done = True

        # Entries: buy fresh launches that pass the filters.
        free = state.free_cash_lamports() - tx * len(orders)
        open_count = state.committed_position_count()
        for coin in self.coins.values():
            if len(orders) >= cap:
                break
            if coin.done or coin.complete:
                continue
            age = state.slot - coin.create_slot
            if age > MAX_AGE:
                coin.done = True
                continue
            if age < MIN_AGE:
                continue
            if open_count >= state.hello["caps"]["max_open_positions"]:
                continue
            curve = state.curves.get(coin.mint)
            if curve is None or curve.complete:
                continue
            if coin.dev_sold and SKIP_DEV_SOLD:
                coin.done = True
                continue
            rq = curve.real_quote_reserves
            if rq < MIN_REAL_SOL or rq > MAX_REAL_SOL:
                continue
            if coin.dev_buy > MAX_DEV_BUY:
                continue
            if (coin.trades < MIN_TRADES or len(coin.buyers) < MIN_BUYERS
                    or len(coin.buyers) > MAX_BUYERS):
                continue
            if coin.bought > 0 and (coin.sold_by_others * BPS
                                    > coin.bought * MAX_SELL_RATIO_BPS):
                continue
            if coin.big_sell_bps > MAX_BIG_SELL_BPS:
                continue
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
            runup = (vq * coin.vt0 * BPS) // (vt * coin.vq0) if vt and coin.vq0 else 0
            if runup > MAX_RUNUP_BPS or runup < MIN_RUNUP_BPS:
                continue
            net, recent_buyers = self.flow(coin, state.slot)
            if net < MIN_FLOW or recent_buyers < MIN_RECENT_BUYERS:
                continue
            room = STAKE - coin.spent_sent
            if room < MIN_BUY:
                continue
            max_buy = state.max_buy_lamports(coin.mint)
            amount = room if room < max_buy else max_buy
            if amount < MIN_BUY:
                continue
            if free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": coin.mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            coin.spent_sent += amount
            open_count += 1
        return orders


BOT = Bot()

if __name__ == "__main__":
    makefun_bot.run(BOT.on_batch)
