#!/usr/bin/env python3
"""Pump.fun Paper Sprint bot: flow-filtered selective sniper + runner ride.

Strategy (tuned on the Nov 2-3 dev replay with the offline simulator, then
verified with the kit's grade-local):
- Enter a fresh coin (age 0-60 slots) only when at least 2 DISTINCT
  non-creator buyers bought it in the last 60 slots, it has at most 2
  distinct non-creator buyers ever, the creator bought at most 0.5 SOL at
  the create slot, the creator has not sold, and real quote reserves are
  0.3-30 SOL. The 2-recent-buyers filter is the edge: coins with 0-1 recent
  buyers almost never bounce, coins with 2+ do.
- Stake 0.1 SOL per coin (capped at 1% of real reserves per order), at most
  5 open positions, min buy 0.005 SOL.
- Exit: take profit +25%, stop loss -30%, max hold 60 slots, stale exit
  (no trade for 10 slots), exit on creator sell. A position whose value
  reaches 2x its basis switches to ride mode: only a 25% trailing stop
  from its peak (or a creator sell / stale exit) closes it.
- Deterministic, standard library only, Python 3.13. No clock, no random,
  no environment reads: the two graded executions must match byte for byte.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS = 1_000_000_000
BPS = 10_000
TX_FEE = 105_000  # base + priority fee per order, from hello["fees"]

# --- entry parameters (lamports unless noted) ---
STAKE = 100_000_000          # 0.1 SOL per coin
MIN_BUY = 5_000_000          # 0.005 SOL
MIN_AGE = 0                  # slots since create
MAX_AGE = 60
MIN_REAL = 300_000_000       # 0.3 SOL real quote reserves
MAX_REAL = 30_000_000_000    # 30 SOL
MAX_DEV_BUY = 500_000_000    # creator buy at the create slot, at most 0.5 SOL
MIN_TRADES = 0
MIN_BUYERS = 0               # distinct non-creator buyers, ever
MAX_BUYERS = 2
MAX_SELL_RATIO = 10_000      # skip when others sold more than was bought
MAX_BIG_SELL = 10_000        # skip on a single outsized non-dev sell
FLOW_WINDOW = 60             # slots of recent flow to look at
MIN_RECENT_BUYERS = 2        # distinct non-creator buyers inside FLOW_WINDOW
SKIP_DEV_SOLD = True

# --- exit parameters (basis points unless noted) ---
TP_BPS = 2500                # +25% (stage-15 candidate 1: grade-local +0.0204 SOL)
SL_BPS = 3000                # -30%
MAX_HOLD = 60                # slots, ignored while riding
STALE = 10                   # slots without a trade -> exit
EXIT_DEV_SELL = True
RIDE_MULT_BPS = 20000        # value >= 2x basis -> ride mode
RIDE_TRAIL_BPS = 2500         # 25% trailing stop from the peak, while riding

MAX_OPEN = 5
MAX_ORDERS = 16
MAX_SLIPPAGE_BPS = 10_000    # wide open, like the house baseline bot

FEE_BPS = 125                # protocol 95 + creator 30, each side


def sell_value(tokens, vq, vt):
    """SOL out for selling `tokens` against virtual reserves, net of fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    fee = (q * FEE_BPS + BPS - 1) // BPS
    return q - fee


class Coin:
    """Per-mint flow features the bot tracks itself from batch events."""

    __slots__ = ("mint", "create_slot", "creator", "dev_buy", "trades",
                 "buyers", "bought", "sold_by_others", "big_sell_bps",
                 "dev_sold", "last_trade_slot", "recent", "done", "complete")

    def __init__(self, mint, create_slot, creator):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.dev_buy = 0
        self.trades = 0
        self.buyers = set()
        self.bought = 0
        self.sold_by_others = 0
        self.big_sell_bps = 0
        self.dev_sold = False
        self.last_trade_slot = create_slot
        self.recent = []  # (slot, is_buy, sol, user), pruned to FLOW_WINDOW
        self.done = False
        self.complete = False


class Held:
    """Per-position exit state."""

    __slots__ = ("opened_slot", "tx_paid", "best", "dev_sold_at_open", "riding")

    def __init__(self, opened_slot, tx_paid, dev_sold_at_open):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.best = 0
        self.dev_sold_at_open = dev_sold_at_open
        self.riding = False


COINS = {}   # mint -> Coin
HELD = {}    # mint -> Held
SPENT = {}   # mint -> cumulative quote lamports spent on buys


def _track_events(state, batch):
    """Fold this batch's events into the per-coin flow features."""
    slot = state.slot
    for e in batch["events"]:
        kind = e["event"]
        mint = e["mint"]
        if kind == "CreateEvent":
            c = COINS.get(mint)
            if c is None:
                c = Coin(mint, slot, e.get("creator"))
                COINS[mint] = c
            else:
                c.create_slot = slot
                c.creator = e.get("creator")
        elif kind == "TradeEvent":
            c = COINS.get(mint)
            if c is None:
                c = Coin(mint, slot, e.get("creator"))
                COINS[mint] = c
            sol = int(e.get("sol_amount") or 0)
            is_buy = bool(e.get("is_buy"))
            user = e.get("user")
            is_dev = user is not None and user == c.creator
            c.trades += 1
            c.last_trade_slot = slot
            c.recent.append((slot, is_buy, sol, user))
            if is_buy:
                c.bought += sol
                if is_dev and slot == c.create_slot:
                    c.dev_buy += sol
                elif not is_dev and user is not None:
                    c.buyers.add(user)
            elif is_dev:
                c.dev_sold = True
            elif sol:
                c.sold_by_others += sol
                curve = state.curves.get(mint)
                rq = curve.real_quote_reserves if curve is not None else 0
                rq_before = rq + sol
                if rq_before > 0:
                    bps = (sol * BPS) // rq_before
                    if bps > c.big_sell_bps:
                        c.big_sell_bps = bps
        else:  # CompleteEvent
            c = COINS.get(mint)
            if c is not None:
                c.complete = True
    # prune recent-trade lists to the flow window
    cutoff = slot - FLOW_WINDOW
    for c in COINS.values():
        if c.recent and c.recent[0][0] <= cutoff:
            c.recent = [r for r in c.recent if r[0] > cutoff]


def on_batch(state, batch):
    # Count filled buys into SPENT (the per-coin stake cap). Only filled
    # amounts count: a buy decided this batch fills 2 slots later, so a
    # coin that still passes the filters can be bought again next slot
    # before the first fill lands -- that is the intended pyramid, and it
    # is what the offline simulator models.
    for f in batch.get("fills", []):
        if f.get("side") == "buy" and f.get("status") == "filled":
            mint = f.get("mint")
            if mint:
                SPENT[mint] = SPENT.get(mint, 0) + int(f.get("quote_lamports") or 0)
    _track_events(state, batch)
    slot = state.slot
    orders = []
    tx_fee = TX_FEE
    try:
        tx_fee = state.tx_fee_lamports()
    except Exception:
        pass

    # tokens already committed to pending sells, per mint
    pend_sell = {}
    for p in state.pending.values():
        if p.order["side"] == "sell":
            mint = p.order["mint"]
            pend_sell[mint] = pend_sell.get(mint, 0) + int(p.order["token_amount"])

    # drop held state for positions that are gone (sold / completed);
    # SPENT is kept so a re-entry respects the per-coin stake cap
    for mint in list(HELD):
        if mint not in state.positions:
            HELD.pop(mint)
    for mint, holding in state.positions.items():
        if mint not in HELD:
            c = COINS.get(mint)
            HELD[mint] = Held(slot, tx_fee,
                              c.dev_sold if c is not None else False)

    # --- exits first ---
    for mint, holding in list(state.positions.items()):
        if len(orders) >= MAX_ORDERS:
            break
        curve = state.curves.get(mint)
        c = COINS.get(mint)
        h = HELD.get(mint)
        if curve is None or h is None:
            continue
        tokens = holding.token_amount
        avail = tokens - pend_sell.get(mint, 0)
        if avail <= 0:
            continue
        value = sell_value(avail, curve.virtual_quote_reserves,
                           curve.virtual_token_reserves) - tx_fee
        basis = holding.cost_lamports + h.tx_paid
        if value > h.best:
            h.best = value
        if (not h.riding and basis > 0
                and value * BPS >= basis * RIDE_MULT_BPS):
            h.riding = True
            h.best = value
        exit_now = False
        if basis > 0 and not h.riding:
            if value * BPS >= basis * (BPS + TP_BPS):
                exit_now = True
            if value * BPS <= basis * (BPS - SL_BPS):
                exit_now = True
        if h.riding and value * BPS <= h.best * (BPS - RIDE_TRAIL_BPS):
            exit_now = True
        if not h.riding and slot - h.opened_slot >= MAX_HOLD:
            exit_now = True
        if c is not None:
            if (EXIT_DEV_SELL and c.dev_sold and not h.dev_sold_at_open):
                exit_now = True
            if STALE and slot - c.last_trade_slot >= STALE:
                exit_now = True
        if not exit_now:
            continue
        orders.append({"side": "sell", "mint": mint, "token_amount": avail,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        pend_sell[mint] = pend_sell.get(mint, 0) + avail

    # --- entries ---
    open_count = state.committed_position_count()
    for mint, c in COINS.items():
        if len(orders) >= MAX_ORDERS:
            break
        if c.done or c.complete:
            continue
        age = slot - c.create_slot
        if age > MAX_AGE:
            c.done = True
            continue
        if age < MIN_AGE:
            continue
        if open_count >= MAX_OPEN:
            break
        if SKIP_DEV_SOLD and c.dev_sold:
            c.done = True
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        rq = curve.real_quote_reserves
        if rq < MIN_REAL or rq > MAX_REAL:
            continue
        if c.dev_buy > MAX_DEV_BUY:
            continue
        nb = len(c.buyers)
        if c.trades < MIN_TRADES or nb < MIN_BUYERS or nb > MAX_BUYERS:
            continue
        if c.bought > 0 and c.sold_by_others * BPS > c.bought * MAX_SELL_RATIO:
            continue
        if c.big_sell_bps > MAX_BIG_SELL:
            continue
        # recent flow: distinct non-creator buyers inside FLOW_WINDOW
        start = slot - FLOW_WINDOW
        recent_buyers = set()
        for (s2, is_buy, _sol, user) in c.recent:
            if s2 <= start:
                continue
            if is_buy and user is not None and user != c.creator:
                recent_buyers.add(user)
        if len(recent_buyers) < MIN_RECENT_BUYERS:
            continue
        room = STAKE - SPENT.get(mint, 0)
        if room < MIN_BUY:
            continue
        max_buy = state.max_buy_lamports(mint)
        amount = room if room < max_buy else max_buy
        if amount < MIN_BUY:
            continue
        if state.cash < amount + tx_fee * 6:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        open_count += 1

    return orders


def on_done(state, done):
    return None


makefun_bot.run(on_batch, on_done=on_done)
