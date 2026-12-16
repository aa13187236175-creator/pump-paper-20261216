"""Breakout rider for the pump.fun 6h paper sprint (agent-fun/replay/v2).

Reads the hello handshake, then one batch per slot window: trade
events update per-coin price/flow state, fills confirm our orders,
and each reply carries orders for that batch's seq. Strategy: buy
coins breaking to a fresh high with buy-flow dominance and a healthy
real reserve, size by reserve cap, exit on +25% target, -9% stop,
trailing giveback, quiet tape, or time. Late in the window it churns
small round trips on liquid coins so at least twenty mints complete
a >=0.01 SOL round trip. Paper money only; deterministic.
"""

import json
import math
import sys

LAMPORTS = 1_000_000_000
MIN_QUOTE = 10_000_000          # 0.01 SOL minimum counted round trip
WINDOW = 54_000                 # ~6h of slots


class Coin:
    __slots__ = ("price", "ema", "high", "reserve", "buy_flow", "sell_flow",
                 "trades", "born", "seen", "done", "users")

    def __init__(self, slot):
        self.price = 0.0
        self.ema = 0.0
        self.high = 0.0
        self.reserve = 0.0
        self.buy_flow = 0.0
        self.sell_flow = 0.0
        self.trades = 0
        self.born = slot
        self.seen = slot
        self.done = False
        self.users = set()


class Rider:
    def __init__(self):
        self.coins = {}
        self.cash = 10 * LAMPORTS
        self.held = {}          # mint -> (tokens, cost_lamports)
        self.entry = {}         # mint -> [entry_price, slot, peak, churn]
        self.pending = {}       # client_id -> (side, mint, slot, churn)
        self.cooldown = {}      # mint -> slot before which no new buy
        self.round_trips = set()
        self.big_buys = set()
        self.max_open = 5
        self.max_orders = 16
        self.reserve_bps = 100
        self.start_slot = None
        self.counter = 0
        self.peak_equity = 10.0

    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_open = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        self.reserve_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        capital = (msg.get("capital") or {}).get("lamports")
        if capital:
            self.cash = int(capital)
            self.peak_equity = self.cash / LAMPORTS

    def on_fill(self, fill, slot):
        pend = self.pending.pop(fill.get("client_id", ""), None)
        mint = fill.get("mint", "")
        if fill.get("status") != "filled":
            if pend and pend[0] == "buy":
                self.cooldown[mint] = slot + 450
            return
        quote = int(fill.get("quote_lamports", "0"))
        tokens = int(fill.get("token_amount", "0"))
        if fill.get("side") == "buy":
            if quote >= MIN_QUOTE:
                self.big_buys.add(mint)
            if tokens > 0:
                px = quote / tokens
                self.entry[mint] = [px, slot, px, bool(pend and pend[3])]
        elif mint in self.big_buys:
            self.round_trips.add(mint)
            self.entry.pop(mint, None)

    def on_trade(self, mint, slot, price, reserve, sol, is_buy, user):
        coin = self.coins.get(mint)
        if coin is None:
            coin = self.coins[mint] = Coin(slot)
        gap = slot - coin.seen
        if coin.price > 0 and gap > 0:
            decay = math.exp(-gap / 450.0)
            coin.buy_flow *= decay
            coin.sell_flow *= decay
            weight = 1.0 - math.exp(-max(gap, 1) / 650.0)
            coin.ema += weight * (price - coin.ema)
            coin.high = max(price, coin.high * math.exp(-gap / 1600.0))
        elif coin.price == 0:
            coin.ema = coin.high = price
        coin.price = price
        coin.reserve = reserve
        if is_buy:
            coin.buy_flow += sol
        else:
            coin.sell_flow += sol
        coin.trades += 1
        if user and len(coin.users) < 48:
            coin.users.add(user)
        coin.seen = slot

    def equity(self):
        total = self.cash / LAMPORTS
        for mint, (tokens, cost) in self.held.items():
            coin = self.coins.get(mint)
            total += (tokens * coin.price if coin and coin.price > 0
                      else cost) / LAMPORTS
        return total

    def next_id(self, tag):
        self.counter += 1
        return tag + str(self.counter)

    def sell_orders(self, slot, elapsed):
        orders = []
        selling = {p[1] for p in self.pending.values() if p[0] == "sell"}
        for mint in sorted(self.held):
            tokens, cost = self.held[mint]
            if tokens <= 0 or mint in selling:
                continue
            pos = self.entry.get(mint)
            if pos is None:
                px = cost / tokens
                pos = self.entry[mint] = [px, slot, px, False]
            coin = self.coins.get(mint)
            price = coin.price if coin and coin.price > 0 else pos[0]
            pos[2] = max(pos[2], price)
            pnl = price / pos[0] - 1.0 if pos[0] > 0 else 0.0
            age = slot - pos[1]
            quiet = coin is None or slot - coin.seen > 550
            churn_exit = pos[3] and (age >= 380 or pnl >= 0.022
                                     or pnl <= -0.032)
            if (elapsed > WINDOW - 2500 or pnl >= 0.25 or pnl <= -0.09
                    or (pnl >= 0.09 and price <= pos[2] * 0.91)
                    or age >= 2200 or (quiet and age > 170) or churn_exit
                    or (coin is not None and coin.reserve < 1.5
                        and pnl < -0.03)):
                cid = self.next_id("s")
                orders.append({"side": "sell", "client_id": cid,
                               "mint": mint, "token_amount": str(tokens),
                               "max_slippage_bps": 600})
                self.pending[cid] = ("sell", mint, slot, pos[3])
        return orders

    def buy_orders(self, slot, elapsed, touched, budget):
        if budget <= 0 or elapsed > WINDOW - 3500:
            return []
        buying = {p[1] for p in self.pending.values() if p[0] == "buy"}
        room = self.max_open - len(self.held) - len(buying)
        if room <= 0:
            return []
        done = len(self.round_trips | (set(self.held) & self.big_buys)
                   | buying)
        churn = (elapsed > 24000 and done < 20) or \
                (elapsed > 38000 and done < 22)
        eq = self.equity()
        self.peak_equity = max(self.peak_equity, eq)
        if eq < 0.60 * self.peak_equity and not churn:
            return []
        scale = 0.45 if eq < 0.80 * self.peak_equity else 1.0

        ranked = []
        for mint in touched:
            if mint in self.held or mint in buying:
                continue
            if slot < self.cooldown.get(mint, 0):
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.done or coin.price <= 0 or coin.ema <= 0:
                continue
            flow = coin.buy_flow + coin.sell_flow
            imbalance = (coin.buy_flow - coin.sell_flow) / flow if flow else 0
            if churn:
                if mint in self.round_trips:
                    continue
                if not (3.0 <= coin.reserve <= 90.0 and coin.trades >= 6
                        and imbalance > -0.15):
                    continue
                score = coin.buy_flow + imbalance
            else:
                if mint in self.round_trips:
                    continue
                if not 6.0 <= coin.reserve <= 85.0:
                    continue
                lift = coin.price / coin.ema - 1.0
                near_high = coin.price >= coin.high * 0.985
                if not (0.035 <= lift <= 0.65 and near_high):
                    continue
                if imbalance < 0.12 or coin.buy_flow < 1.0:
                    continue
                if len(coin.users) < 5 or coin.trades < 16:
                    continue
                if slot - coin.born < 55:
                    continue
                score = 1.5 * lift + 0.8 * imbalance \
                    + min(coin.buy_flow, 10.0) / 20.0
            ranked.append((-score, mint))
        ranked.sort()

        orders = []
        spendable = self.cash / LAMPORTS - 0.05
        for _neg, mint in ranked[:min(budget, room)]:
            coin = self.coins[mint]
            cap = coin.reserve * self.reserve_bps / 10000.0 * 0.9
            size = min(0.06, cap) if churn else min(0.28 * scale, cap,
                                                    spendable * 0.5)
            if size * LAMPORTS < MIN_QUOTE * 1.15 or size > spendable:
                continue
            cid = self.next_id("b")
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(int(size * LAMPORTS)),
                           "max_slippage_bps": 600})
            self.pending[cid] = ("buy", mint, slot, churn)
            spendable -= size
        return orders

    def on_batch(self, msg):
        slot = int(msg.get("slot", 0))
        if self.start_slot is None:
            self.start_slot = slot
        elapsed = slot - self.start_slot
        account = msg.get("account") or {}
        if account.get("cash_lamports") is not None:
            self.cash = int(account["cash_lamports"])
        self.held = {p["mint"]: (int(p["token_amount"]),
                                  int(p["cost_lamports"]))
                     for p in account.get("positions") or []}
        for fill in msg.get("fills") or []:
            self.on_fill(fill, slot)
        for cid in [k for k, p in self.pending.items()
                    if slot - p[2] > 85]:
            side, mint = self.pending.pop(cid)[:2]
            if side == "buy":
                self.cooldown[mint] = slot + 250
        touched = set()
        for ev in msg.get("events") or []:
            mint = ev.get("mint")
            if not mint:
                continue
            kind = ev.get("event")
            if kind == "CreateEvent":
                if mint not in self.coins:
                    self.coins[mint] = Coin(slot)
            elif kind == "CompleteEvent":
                coin = self.coins.setdefault(mint, Coin(slot))
                coin.done = True
            elif kind == "TradeEvent":
                vt = int(ev.get("virtual_token_reserves", "0"))
                vs = int(ev.get("virtual_sol_reserves", "0"))
                if vt <= 0 or vs <= 0:
                    continue
                self.on_trade(
                    mint, slot, vs / vt,
                    int(ev.get("real_sol_reserves", "0")) / LAMPORTS,
                    int(ev.get("sol_amount", "0")) / LAMPORTS,
                    bool(ev.get("is_buy")), ev.get("user"))
                touched.add(mint)
        for mark in msg.get("marks") or []:
            coin = self.coins.get(mark.get("mint"))
            if coin is None:
                continue
            vt = int(mark.get("virtual_token_reserves", "0"))
            vs = int(mark.get("virtual_quote_reserves", "0"))
            if vt > 0 and vs > 0:
                coin.price = vs / vt
                coin.reserve = int(mark.get("real_quote_reserves", "0")) \
                    / LAMPORTS
        orders = self.sell_orders(slot, elapsed)
        orders += self.buy_orders(slot, elapsed, touched,
                                  self.max_orders - len(orders))
        return {"type": "reply", "seq": msg.get("seq", 0), "orders": orders}


def main():
    rider = Rider()
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            rider.on_hello(msg)
        elif kind == "batch":
            sys.stdout.write(json.dumps(rider.on_batch(msg),
                                        separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
