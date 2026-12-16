"""Six-hour pump.fun paper sprint bot (agent-fun/replay/v2).

Protocol: a hello line, then batches. Each batch carries trade
events, fills for earlier orders, marks, and the account snapshot;
the reply echoes the batch seq with fresh orders. The book keeps a
per-coin tape (price, EMA, decaying high, reserve, buy/sell flow).
Entries chase breakouts: price lifting off its EMA near a fresh
high, buyers dominating flow, reserve in a sane band, several
distinct users. Exits: +25% target, -9% stop, trailing giveback
after +9%, stale tape, age cap, end-of-window flatten. If round
trips lag late in the window, small churn trades on liquid coins
top the count up past twenty. Deterministic, paper money only.
"""

import json
import math
import sys

SOL = 1_000_000_000
COUNTED = 10_000_000            # 0.01 SOL: smallest counted round trip
SPAN = 54_000                   # slots in roughly six hours


class Tape:
    __slots__ = ("px", "ema", "peak", "reserve", "inflow", "outflow",
                 "prints", "born", "seen", "graduated", "users")

    def __init__(self, slot):
        self.px = 0.0
        self.ema = 0.0
        self.peak = 0.0
        self.reserve = 0.0
        self.inflow = 0.0
        self.outflow = 0.0
        self.prints = 0
        self.born = slot
        self.seen = slot
        self.graduated = False
        self.users = set()


class Sprinter:
    def __init__(self):
        self.tapes = {}
        self.cash = 10 * SOL
        self.positions = {}
        self.entries = {}
        self.inflight = {}
        self.blocked_until = {}
        self.finished = set()
        self.counted_buys = set()
        self.max_open = 5
        self.max_orders = 16
        self.reserve_bps = 100
        self.first_slot = None
        self.seq_no = 0
        self.best_equity = 10.0

    def hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_open = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        self.reserve_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        capital = (msg.get("capital") or {}).get("lamports")
        if capital:
            self.cash = int(capital)
            self.best_equity = self.cash / SOL

    def fill(self, note, slot):
        sent = self.inflight.pop(note.get("client_id", ""), None)
        mint = note.get("mint", "")
        if note.get("status") != "filled":
            if sent and sent[0] == "buy":
                self.blocked_until[mint] = slot + 450
            return
        quote = int(note.get("quote_lamports", "0"))
        tokens = int(note.get("token_amount", "0"))
        if note.get("side") == "buy":
            if quote >= COUNTED:
                self.counted_buys.add(mint)
            if tokens > 0:
                px = quote / tokens
                self.entries[mint] = [px, slot, px, bool(sent and sent[3])]
        elif mint in self.counted_buys:
            self.finished.add(mint)
            self.entries.pop(mint, None)

    def trade(self, mint, slot, px, reserve, sol, is_buy, user):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = self.tapes[mint] = Tape(slot)
        gap = slot - tape.seen
        if tape.px > 0 and gap > 0:
            fade = math.exp(-gap / 450.0)
            tape.inflow *= fade
            tape.outflow *= fade
            pull = 1.0 - math.exp(-max(gap, 1) / 650.0)
            tape.ema += pull * (px - tape.ema)
            tape.peak = max(px, tape.peak * math.exp(-gap / 1600.0))
        elif tape.px == 0:
            tape.ema = tape.peak = px
        tape.px = px
        tape.reserve = reserve
        if is_buy:
            tape.inflow += sol
        else:
            tape.outflow += sol
        tape.prints += 1
        if user and len(tape.users) < 48:
            tape.users.add(user)
        tape.seen = slot

    def equity(self):
        total = self.cash / SOL
        for mint, (tokens, cost) in self.positions.items():
            tape = self.tapes.get(mint)
            total += (tokens * tape.px if tape and tape.px > 0
                      else cost) / SOL
        return total

    def tag(self, kind):
        self.seq_no += 1
        return kind + str(self.seq_no)

    def exits(self, slot, elapsed):
        orders = []
        selling = {p[1] for p in self.inflight.values() if p[0] == "sell"}
        for mint in sorted(self.positions):
            tokens, cost = self.positions[mint]
            if tokens <= 0 or mint in selling:
                continue
            pos = self.entries.get(mint)
            if pos is None:
                px = cost / tokens
                pos = self.entries[mint] = [px, slot, px, False]
            tape = self.tapes.get(mint)
            px = tape.px if tape and tape.px > 0 else pos[0]
            pos[2] = max(pos[2], px)
            pnl = px / pos[0] - 1.0 if pos[0] > 0 else 0.0
            age = slot - pos[1]
            stale = tape is None or slot - tape.seen > 550
            churn_done = pos[3] and (age >= 380 or pnl >= 0.022
                                     or pnl <= -0.032)
            if (elapsed > SPAN - 2500 or pnl >= 0.25 or pnl <= -0.09
                    or (pnl >= 0.09 and px <= pos[2] * 0.91)
                    or age >= 2200 or (stale and age > 170) or churn_done
                    or (tape is not None and tape.reserve < 1.5
                        and pnl < -0.03)):
                cid = self.tag("s")
                orders.append({"side": "sell", "client_id": cid,
                               "mint": mint, "token_amount": str(tokens),
                               "max_slippage_bps": 600})
                self.inflight[cid] = ("sell", mint, slot, pos[3])
        return orders

    def entries_now(self, slot, elapsed, touched, budget):
        if budget <= 0 or elapsed > SPAN - 3500:
            return []
        buying = {p[1] for p in self.inflight.values() if p[0] == "buy"}
        room = self.max_open - len(self.positions) - len(buying)
        if room <= 0:
            return []
        done = len(self.finished | (set(self.positions)
                                    & self.counted_buys) | buying)
        churn = (elapsed > 24000 and done < 20) or \
                (elapsed > 38000 and done < 22)
        eq = self.equity()
        self.best_equity = max(self.best_equity, eq)
        if eq < 0.60 * self.best_equity and not churn:
            return []
        scale = 0.45 if eq < 0.80 * self.best_equity else 1.0

        ranked = []
        for mint in touched:
            if mint in self.positions or mint in buying:
                continue
            if slot < self.blocked_until.get(mint, 0):
                continue
            tape = self.tapes.get(mint)
            if tape is None or tape.graduated or tape.px <= 0 \
                    or tape.ema <= 0:
                continue
            flow = tape.inflow + tape.outflow
            imbalance = (tape.inflow - tape.outflow) / flow if flow else 0
            if churn:
                if mint in self.finished:
                    continue
                if not (3.0 <= tape.reserve <= 90.0 and tape.prints >= 6
                        and imbalance > -0.15):
                    continue
                score = tape.inflow + imbalance
            else:
                if mint in self.finished:
                    continue
                if not 6.0 <= tape.reserve <= 85.0:
                    continue
                lift = tape.px / tape.ema - 1.0
                near_peak = tape.px >= tape.peak * 0.985
                if not (0.035 <= lift <= 0.65 and near_peak):
                    continue
                if imbalance < 0.12 or tape.inflow < 1.0:
                    continue
                if len(tape.users) < 5 or tape.prints < 16:
                    continue
                if slot - tape.born < 55:
                    continue
                score = 1.5 * lift + 0.8 * imbalance \
                    + min(tape.inflow, 10.0) / 20.0
            ranked.append((-score, mint))
        ranked.sort()

        orders = []
        spendable = self.cash / SOL - 0.05
        for _neg, mint in ranked[:min(budget, room)]:
            tape = self.tapes[mint]
            cap = tape.reserve * self.reserve_bps / 10000.0 * 0.9
            size = min(0.06, cap) if churn else min(0.28 * scale, cap,
                                                    spendable * 0.5)
            if size * SOL < COUNTED * 1.15 or size > spendable:
                continue
            cid = self.tag("b")
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(int(size * SOL)),
                           "max_slippage_bps": 600})
            self.inflight[cid] = ("buy", mint, slot, churn)
            spendable -= size
        return orders

    def batch(self, msg):
        slot = int(msg.get("slot", 0))
        if self.first_slot is None:
            self.first_slot = slot
        elapsed = slot - self.first_slot
        account = msg.get("account") or {}
        if account.get("cash_lamports") is not None:
            self.cash = int(account["cash_lamports"])
        self.positions = {p["mint"]: (int(p["token_amount"]),
                                       int(p["cost_lamports"]))
                          for p in account.get("positions") or []}
        for note in msg.get("fills") or []:
            self.fill(note, slot)
        for cid in [k for k, p in self.inflight.items()
                    if slot - p[2] > 85]:
            side, mint = self.inflight.pop(cid)[:2]
            if side == "buy":
                self.blocked_until[mint] = slot + 250
        touched = set()
        for ev in msg.get("events") or []:
            mint = ev.get("mint")
            if not mint:
                continue
            kind = ev.get("event")
            if kind == "CreateEvent":
                if mint not in self.tapes:
                    self.tapes[mint] = Tape(slot)
            elif kind == "CompleteEvent":
                tape = self.tapes.setdefault(mint, Tape(slot))
                tape.graduated = True
            elif kind == "TradeEvent":
                vt = int(ev.get("virtual_token_reserves", "0"))
                vs = int(ev.get("virtual_sol_reserves", "0"))
                if vt <= 0 or vs <= 0:
                    continue
                self.trade(
                    mint, slot, vs / vt,
                    int(ev.get("real_sol_reserves", "0")) / SOL,
                    int(ev.get("sol_amount", "0")) / SOL,
                    bool(ev.get("is_buy")), ev.get("user"))
                touched.add(mint)
        for mark in msg.get("marks") or []:
            tape = self.tapes.get(mark.get("mint"))
            if tape is None:
                continue
            vt = int(mark.get("virtual_token_reserves", "0"))
            vs = int(mark.get("virtual_quote_reserves", "0"))
            if vt > 0 and vs > 0:
                tape.px = vs / vt
                tape.reserve = int(mark.get("real_quote_reserves", "0")) / SOL
        orders = self.exits(slot, elapsed)
        orders += self.entries_now(slot, elapsed, touched,
                                   self.max_orders - len(orders))
        return {"type": "reply", "seq": msg.get("seq", 0), "orders": orders}


def main():
    bot = Sprinter()
    for raw in sys.stdin:
        if not raw.strip():
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.hello(msg)
        elif kind == "batch":
            sys.stdout.write(json.dumps(bot.batch(msg),
                                        separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
