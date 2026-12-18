#!/usr/bin/env python3
"""Pump.fun 6H Paper Sprint bot (agent-fun/replay/v2, NDJSON on stdin/stdout).

Deterministic momentum bot: no clock, no randomness, no network, stdlib only.
Protocol: harness sends hello, then batch messages (events/marks/fills/account),
then done. The bot answers every batch with exactly one reply echoing its seq,
holding at most max_orders_per_batch orders. Client ids are a plain counter.

Strategy in one paragraph: a barbell, because in this replay the 2-slot
latency plus 1.25%-per-side curve fees make frequent trading a steady bleed
(every churn variant tested on the dev window lost money; holding cash is a
strong baseline and only a net-positive finish pays). Leg one satisfies the
guardrail cheaply: tiny 0.02 SOL round trips in young coins that have just
proven demand (real reserves at least 2.5 SOL within about 900 slots of
creation), paced to reach roughly 28 distinct coins in a 6-hour window and
capped at 34, with mechanical exits (+25% / -15% / about 1200 slots). Leg
two takes at most four asymmetric bets of up to 0.15 SOL following wallets
whose own earlier buys in this same window are, on average, well in profit
when marked to the current curve price — the one signal family that was not
clearly negative in dev testing — exited at +30% / -20% / about 1800 slots.
Once equity reaches 10.3 SOL the lottery leg stops, protecting a positive
finish; an equity guard shrinks stakes after losses so drawdown stays far
from the 50% limit. Each coin is bought at most once.
"""
import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# ---- fixed parameters (lamports / slots / ratios) ----
GUARD_STAKE = 20_000_000          # 0.02 SOL guardrail round trips
LOTTERY_STAKE = 150_000_000       # up to 0.15 SOL asymmetric bets
MAX_LOTTERY_TRADES = 4
MIN_STAKE = 15_000_000            # never buy below 0.015 SOL (guardrail: 0.01)
RESERVE_BPS = 95                  # stake <= 0.95% of real reserves (cap is 1%)
MIN_REAL = 2_500_000_000          # young coin: >= 2.5 SOL real reserves ...
MAX_ENTRY_REAL = 15_000_000_000   # ... but not already pumped past 15 SOL
MAX_AGE_SLOTS = 900               # ... within ~3 minutes of creation
MIN_TRADES = 8                    # and at least 8 observed trades
FLOW_SLOTS = 300                  # buy-flow window
BUY_SHARE_MIN = 0.55
MIN_BUYERS = 3
MIN_FLOW_SOL = 200_000_000        # >= 0.2 SOL traded in the flow window
MAX_ENTRIES_PER_BATCH = 3
COOLDOWN_SLOTS = 600              # no re-entry into a coin just sold
# exits per leg: (take_profit, stop_loss, hard_time_slots)
GUARD_EXIT = (0.25, -0.15, 1200)
LOTTERY_EXIT = (0.30, -0.20, 1800)
TRAIL_ARM = 0.40                  # trailing stop arms after +40% peak
TRAIL_DROP = 0.15                 # exit on a 15% fall from the peak price
SMART_MIN_PRIOR = 8               # wallet needs >=8 scored prior buys ...
SMART_MIN_MEAN = 0.80             # ... averaging >= +80% marked to market
SMART_MIN_AGE = 600               # prior buys scored only after 600 slots
SMART_MIN_BUY = 300_000_000       # only track buys of at least 0.3 SOL
PROFIT_LOCK_EQUITY = 10_300_000_000  # stop lottery bets at 10.3 SOL equity
SLIPPAGE_BPS = 700
PACE_RT_PER_10K_SLOTS = 3.0       # ~28 distinct round trips per 6h window
MAX_GUARD_RT = 34                 # hard cap on guardrail round trips
EQUITY_SOFT = 8_500_000_000       # below 8.5 SOL equity: halve stakes
EQUITY_HARD = 7_500_000_000       # below 7.5 SOL: pace-size stakes only


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    __slots__ = ("price", "real", "complete", "trades", "hist", "flow",
                 "creator", "last_slot", "create_slot")

    def __init__(self):
        self.price = 0.0          # SOL per token (virtual reserves ratio)
        self.real = 0             # real SOL reserves, lamports
        self.complete = False
        self.trades = 0
        self.hist = deque()       # (slot, price) samples, pruned to ~600 slots
        self.flow = deque()       # (slot, is_buy, sol_lamports, user)
        self.creator = ""
        self.last_slot = 0
        self.create_slot = None


class Bot:
    def __init__(self):
        self.caps = {"max_open_positions": 5, "max_orders_per_batch": 16,
                     "max_order_bps_of_real_reserve": 100}
        self.tx_fee = 105_000
        self.coins = {}
        self.positions = {}       # mint -> dict(entry_price, entry_slot, peak, cost)
        self.pending_buy = set()
        self.pending_sell = set()
        self.sold_at = {}         # mint -> slot of last sell fill
        self.round_trips = set()  # mints with a completed buy+sell
        self.bought = set()
        self.counter = 0
        self.first_slot = None
        self.cash = 10 * LAMPORTS
        self.user_buys = {}       # user -> [(mint, price, slot)] big buys only
        self.lottery_trades = 0
        self.pending_kind = {}    # mint -> "guard" | "lottery"

    # ---------- helpers ----------
    def coin(self, mint):
        c = self.coins.get(mint)
        if c is None:
            c = Coin()
            self.coins[mint] = c
        return c

    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    @staticmethod
    def price_at(c, slot):
        """Last sampled price at or before slot (hist is slot-ordered)."""
        best = None
        for s, p in c.hist:
            if s > slot:
                break
            best = p
        return best

    def equity(self, account_positions):
        total = self.cash
        for pos in account_positions:
            c = self.coins.get(pos.get("mint", ""))
            tokens = _int(pos.get("token_amount"))
            if c is not None and c.price > 0:
                total += int(tokens * c.price)
            else:
                total += _int(pos.get("cost_lamports"))
        return total

    # ---------- message handling ----------
    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        for k in self.caps:
            if isinstance(caps.get(k), int) and caps[k] > 0:
                self.caps[k] = caps[k]
        fees = msg.get("fees") or {}
        self.tx_fee = _int(fees.get("base_fee_lamports"), 5000) + \
            _int(fees.get("priority_fee_lamports"), 100000)
        capital = (msg.get("capital") or {}).get("lamports")
        if capital is not None:
            self.cash = _int(capital, self.cash)

    def ingest(self, batch):
        slot = _int(batch.get("slot"))
        if self.first_slot is None:
            self.first_slot = slot
        for e in batch.get("events") or []:
            if not isinstance(e, dict):
                continue
            mint = e.get("mint")
            if not isinstance(mint, str) or not mint:
                continue
            c = self.coin(mint)
            kind = e.get("event")
            eslot = _int(e.get("slot"), slot)
            if kind == "CreateEvent":
                c.create_slot = eslot
                c.creator = e.get("creator") or e.get("user") or ""
                vs = _int(e.get("virtual_sol_reserves"))
                vt = _int(e.get("virtual_token_reserves"))
                if vs > 0 and vt > 0:
                    c.price = vs / vt
                    c.hist.append((eslot, c.price))
            elif kind == "CompleteEvent":
                c.complete = True
            elif kind == "TradeEvent":
                vs = _int(e.get("virtual_sol_reserves"))
                vt = _int(e.get("virtual_token_reserves"))
                if vs > 0 and vt > 0:
                    c.price = vs / vt
                    if not c.hist or c.hist[-1][0] != eslot:
                        c.hist.append((eslot, c.price))
                    else:
                        c.hist[-1] = (eslot, c.price)
                c.real = _int(e.get("real_sol_reserves"), c.real)
                c.trades += 1
                c.last_slot = eslot
                if not c.creator:
                    c.creator = e.get("creator") or ""
                c.flow.append((eslot, bool(e.get("is_buy")),
                               _int(e.get("sol_amount")), e.get("user") or ""))
                if e.get("is_buy") and _int(e.get("sol_amount")) >= SMART_MIN_BUY \
                        and c.price > 0 and e.get("user"):
                    hist = self.user_buys.setdefault(e["user"], [])
                    hist.append((mint, c.price, eslot))
                    if len(hist) > 60:
                        del hist[:-60]
                while c.hist and c.hist[0][0] < eslot - 1400:
                    c.hist.popleft()
                while c.flow and c.flow[0][0] < eslot - 400:
                    c.flow.popleft()
        for m in batch.get("marks") or []:
            if not isinstance(m, dict):
                continue
            mint = m.get("mint")
            if not isinstance(mint, str):
                continue
            c = self.coin(mint)
            vs = _int(m.get("virtual_quote_reserves"))
            vt = _int(m.get("virtual_token_reserves"))
            if vs > 0 and vt > 0:
                c.price = vs / vt
            c.real = _int(m.get("real_quote_reserves"), c.real)
        for f in batch.get("fills") or []:
            if not isinstance(f, dict):
                continue
            mint = f.get("mint")
            if not isinstance(mint, str):
                continue
            side = f.get("side")
            status = f.get("status")
            if side == "buy":
                self.pending_buy.discard(mint)
                if status == "filled":
                    self.bought.add(mint)
                    tokens = _int(f.get("token_amount"))
                    quote = _int(f.get("quote_lamports"))
                    entry = (quote / tokens) if tokens > 0 else 0.0
                    self.positions[mint] = {
                        "entry_price": entry,
                        "entry_slot": _int(f.get("slot"), slot),
                        "peak": entry,
                        "cost": quote,
                        "kind": self.pending_kind.pop(mint, "guard"),
                    }
            elif side == "sell":
                self.pending_sell.discard(mint)
                if status == "filled":
                    self.sold_at[mint] = _int(f.get("slot"), slot)
                    if mint in self.bought:
                        self.round_trips.add(mint)
                    self.positions.pop(mint, None)

    def on_batch(self, batch):
        slot = _int(batch.get("slot"))
        self.ingest(batch)
        account = batch.get("account") or {}
        self.cash = _int(account.get("cash_lamports"), self.cash)
        held = {}
        for pos in account.get("positions") or []:
            if isinstance(pos, dict) and isinstance(pos.get("mint"), str):
                held[pos["mint"]] = pos
        # Drop local position records the account no longer shows (harness
        # closes on completion / end flatten), keep the rest in sync.
        for mint in list(self.positions):
            if mint not in held and mint not in self.pending_sell:
                self.positions.pop(mint, None)
        orders = []
        max_orders = self.caps["max_orders_per_batch"]

        # ---- exits first ----
        for mint in sorted(held):
            if len(orders) >= max_orders or mint in self.pending_sell:
                continue
            rec = self.positions.get(mint)
            c = self.coins.get(mint)
            if rec is None or c is None or c.price <= 0 or rec["entry_price"] <= 0:
                continue
            if c.price > rec["peak"]:
                rec["peak"] = c.price
            pnl = c.price / rec["entry_price"] - 1.0
            held_slots = slot - rec["entry_slot"]
            peak_pnl = rec["peak"] / rec["entry_price"] - 1.0
            take_profit, stop_loss, hard_time = (
                LOTTERY_EXIT if rec.get("kind") == "lottery" else GUARD_EXIT)
            reason = None
            if pnl >= take_profit:
                reason = "tp"
            elif pnl <= stop_loss:
                reason = "sl"
            elif peak_pnl >= TRAIL_ARM and c.price <= rec["peak"] * (1.0 - TRAIL_DROP):
                reason = "trail"
            elif held_slots >= hard_time:
                reason = "hard_time"
            if reason:
                tokens = _int(held[mint].get("token_amount"))
                if tokens > 0:
                    orders.append({"side": "sell", "client_id": self.next_id(),
                                   "mint": mint, "token_amount": str(tokens),
                                   "max_slippage_bps": SLIPPAGE_BPS})
                    self.pending_sell.add(mint)

        # ---- entries ----
        open_count = len(held) + len(self.pending_buy - set(held))
        room = self.caps["max_open_positions"] - open_count
        if room > 0 and len(orders) < max_orders:
            elapsed = max(slot - (self.first_slot or slot), 0)
            equity = self.equity(list(held.values()))
            events = [e for e in (batch.get("events") or [])
                      if isinstance(e, dict) and e.get("event") == "TradeEvent"
                      and isinstance(e.get("mint"), str)]

            def try_buy(mint, stake, kind):
                nonlocal room
                c = self.coins.get(mint)
                if c is None or room <= 0 or len(orders) >= max_orders:
                    return False
                cap = c.real * min(RESERVE_BPS,
                                   self.caps["max_order_bps_of_real_reserve"]) // 10000
                stake = min(stake, cap, self.cash // 4)
                if stake < MIN_STAKE or self.cash < stake + self.tx_fee:
                    return False
                orders.append({"side": "buy", "client_id": self.next_id(),
                               "mint": mint, "quote_lamports": str(stake),
                               "max_slippage_bps": SLIPPAGE_BPS})
                self.pending_buy.add(mint)
                self.pending_kind[mint] = kind
                self.cash -= stake + self.tx_fee
                room -= 1
                return True

            def available(mint):
                return (mint not in held and mint not in self.pending_buy
                        and mint not in self.pending_sell
                        and mint not in self.bought
                        and slot - self.sold_at.get(mint, -10 ** 9) >= COOLDOWN_SLOTS)

            # Leg two first: rare smart-wallet signals should not lose the
            # last position slot to a guardrail trade.
            if self.lottery_trades < MAX_LOTTERY_TRADES \
                    and equity < PROFIT_LOCK_EQUITY and equity >= EQUITY_SOFT:
                seen = set()
                for e in events:
                    mint = e["mint"]
                    if mint in seen or not e.get("is_buy"):
                        continue
                    seen.add(mint)
                    if not available(mint):
                        continue
                    c = self.coins.get(mint)
                    if c is None or c.complete or c.price <= 0 \
                            or c.real < 4 * MIN_REAL:
                        continue  # lottery stake needs a deep enough curve
                    user = e.get("user") or ""
                    scored = []
                    for old_mint, old_price, old_slot in self.user_buys.get(user, []):
                        if slot - old_slot <= SMART_MIN_AGE or old_mint == mint:
                            continue
                        oc = self.coins.get(old_mint)
                        if oc is not None and oc.price > 0 and old_price > 0:
                            scored.append(min(oc.price / old_price - 1.0, 2.0))
                    if len(scored) < SMART_MIN_PRIOR:
                        continue
                    if sum(scored) / len(scored) < SMART_MIN_MEAN:
                        continue
                    if try_buy(mint, LOTTERY_STAKE, "lottery"):
                        self.lottery_trades += 1
                        if self.lottery_trades >= MAX_LOTTERY_TRADES:
                            break

            # Leg one: paced tiny guardrail round trips in young coins.
            pace_target = PACE_RT_PER_10K_SLOTS * elapsed / 10000.0
            guard_open = sum(1 for r in self.positions.values()
                             if r.get("kind") != "lottery")
            want_guard = (len(self.round_trips) + guard_open
                          < min(pace_target + 2.0, MAX_GUARD_RT))
            if want_guard and equity >= EQUITY_HARD:
                candidates = []
                seen = set()
                for e in events:
                    mint = e["mint"]
                    if mint in seen:
                        continue
                    seen.add(mint)
                    if not available(mint):
                        continue
                    c = self.coins.get(mint)
                    if c is None or c.complete or c.price <= 0:
                        continue
                    if c.create_slot is None:
                        continue  # age unknown: not a proven young coin
                    age = slot - c.create_slot
                    if age > MAX_AGE_SLOTS or c.real < MIN_REAL \
                            or c.real > MAX_ENTRY_REAL or c.trades < MIN_TRADES:
                        continue
                    buy_vol = sell_vol = 0
                    buyers = set()
                    creator_sold = False
                    for s, is_buy, amt, user in c.flow:
                        if s < slot - FLOW_SLOTS:
                            continue
                        if is_buy:
                            buy_vol += amt
                            if user:
                                buyers.add(user)
                        else:
                            sell_vol += amt
                            if user and user == c.creator and amt >= 200_000_000:
                                creator_sold = True
                    total = buy_vol + sell_vol
                    if total < MIN_FLOW_SOL or creator_sold:
                        continue
                    share = buy_vol / total if total else 0.0
                    if share < BUY_SHARE_MIN or len(buyers) < MIN_BUYERS:
                        continue
                    score = (share - 0.5) + min(len(buyers), 30) * 0.01 \
                        - age / 10000.0
                    candidates.append((score, mint))
                candidates.sort(key=lambda t: (-t[0], t[1]))
                entries = 0
                for _score, mint in candidates:
                    if entries >= MAX_ENTRIES_PER_BATCH:
                        break
                    if try_buy(mint, GUARD_STAKE, "guard"):
                        entries += 1
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            seq = _int(msg.get("seq"))
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            out.write(json.dumps({"type": "reply", "seq": seq,
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
