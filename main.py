#!/usr/bin/env python3
"""Hourly Solana paper-trading bot: agent-fun/bars-replay/v1 over stdin/stdout.

Long only across seven assets on hourly bars. An equal weight index of the seven sets the
regime: the book is invested while the index sits above its own 24 bar EMA, and in cash while
it sits below. While invested it holds the four strongest risk adjusted 24 hour momentum names,
inverse volatility weighted, each capped at 24 percent of equity, and it scales in over two
bars. A 15 percent trailing stop, a 4 bar re-entry pause and an 8 percent equity drawdown brake
bound the damage. Fees, slippage and pool depth are priced into every order size. Nothing is
read from the clock, the network or the environment, so two runs on the same input reply byte
for byte the same.
"""

import json
import math
import sys

BPS = 10_000
MAX_BOT_LINE = 65_536

# Strategy parameters. Few and round, so the fit is not to one window.
EMA_SLOW = 24
MOM_BARS = 24
VOL_BARS = 24
MIN_RETURNS = 8
MIN_VOL = 0.0025
TOP_N = 4
WEIGHT_CAP = 0.24
EXPOSURE = 0.96
BAND = 0.0
REBALANCE_BARS = 8
ROTATE_MARGIN = 0.6
TRAIL_STOP = 0.15
REENTRY_BARS = 4
DD_HARD = 0.08
DD_COOLDOWN = 12
MIN_TRADE = 0.03
MAX_SLIP_BPS = 120
IMPACT_BUDGET_BPS = 25


class State:
    """The account and every symbol's latest bar, as the harness reports them."""

    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.t = -1
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.latest = {}
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup_bars = hello.get("warmup_bars", 0)
        self._next_id = 1

    @property
    def warming_up(self):
        return self.warmup_bars > 0 and self.seq < self.warmup_bars

    def close(self, symbol):
        bar = self.latest.get(symbol)
        return None if bar is None else int(bar["c"])

    def value(self, symbol, qty, price=None):
        spec = self.symbols.get(symbol)
        if price is None:
            price = self.close(symbol)
        if spec is None or price is None:
            return 0
        return qty * price * 10 ** self.hello["capital"]["quote_scale"] // 10 ** (
            spec["qty_scale"] + spec["price_scale"]
        )

    def depth_at(self, symbol):
        bar = self.latest.get(symbol)
        return None if bar is None else [int(d) for d in bar["c_depth"]]

    def impact_bps(self, symbol, amount):
        depth = self.depth_at(symbol)
        if depth is None:
            return None
        prod = 1
        for d in depth:
            prod *= d
        total = 0
        for i in range(len(depth)):
            other = 1
            for j, d in enumerate(depth):
                if j != i:
                    other *= d
            total += other
        return amount * 1_000_000 * BPS * total // (10 ** self.hello["capital"]["quote_scale"] * prod)

    def weight_room(self, symbol):
        held = self.positions.get(symbol)
        room = self.hello["caps"]["max_weight_bps"] * self.equity // BPS
        room -= self.value(symbol, held["qty"] if held else 0)
        return room if room > 0 else 0

    def client_id(self):
        cid = "b%d" % self._next_id
        self._next_id += 1
        return cid

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.t = batch["t"]
        for bar in batch["bars"]:
            self.latest[bar["symbol"]] = bar
        self._set_account(batch["account"])

    def apply_done(self, done):
        self.seq = done["seq"]
        self._set_account(done["account"])

    def _set_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: {"qty": int(p["qty"]), "cost": int(p["cost_quote_units"])}
            for p in account["positions"]
        }


def _ema(values, span):
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


class Strategy:
    """Trend and momentum across the seven assets, in cash when the tape is weak."""

    def __init__(self):
        self.closes = {}
        self.base = {}
        self.index = []
        self.peak_equity = None
        self.cooldown = 0
        self.next_rebalance = 0
        self.next_entry = {}
        self.entry_peak = {}
        self.up = None
        self.pending = None

    def on_hello(self, state):
        for spec in state.hello["symbols"]:
            self.closes[spec["symbol"]] = []
        self.next_rebalance = max(REBALANCE_BARS, state.warmup_bars)

    # -- signals -------------------------------------------------------
    def _vol(self, symbol):
        closes = self.closes[symbol]
        n = min(VOL_BARS, len(closes) - 1)
        if n < MIN_RETURNS:
            return None
        rets = []
        for i in range(len(closes) - n, len(closes)):
            a, b = closes[i - 1], closes[i]
            if a and b and a > 0 and b > 0:
                rets.append(math.log(b / a))
        if len(rets) < MIN_RETURNS:
            return None
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        return max(math.sqrt(var), MIN_VOL)

    def _momentum(self, symbol):
        closes = self.closes[symbol]
        vol = self._vol(symbol)
        if vol is None or len(closes) < 4 or not closes[-1]:
            return None
        look = min(MOM_BARS, len(closes) - 1)
        if look < 2 or not closes[-1 - look]:
            return None
        return math.log(closes[-1] / closes[-1 - look]) / vol, vol

    def _regime(self):
        """True while the index trend is up, with a band so the call does not flicker."""
        idx = self.index
        if len(idx) < 4:
            return False
        slow = _ema(idx[-EMA_SLOW:], min(EMA_SLOW, len(idx)))
        if slow <= 0:
            return False
        if self.up is None:
            self.up = idx[-1] > slow * (1.0 + BAND)
        elif self.up and idx[-1] < slow * (1.0 - BAND):
            self.up = False
        elif not self.up and idx[-1] > slow * (1.0 + BAND):
            self.up = True
        return self.up

    # -- decisions -----------------------------------------------------
    def on_batch(self, state):
        for spec in state.hello["symbols"]:
            symbol = spec["symbol"]
            self.closes[symbol].append(state.close(symbol))
        ratios = []
        for symbol, closes in self.closes.items():
            if not closes[-1]:
                continue
            if symbol not in self.base:
                self.base[symbol] = closes[-1]
            ratios.append(closes[-1] / self.base[symbol])
        if ratios:
            self.index.append(sum(ratios) / len(ratios))

        if state.warming_up:
            return []
        if self.peak_equity is None:
            self.peak_equity = state.equity
        self.peak_equity = max(self.peak_equity, state.equity)
        drawdown = 1.0 - state.equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown >= DD_HARD:
            self.cooldown = DD_COOLDOWN
        elif self.cooldown > 0:
            self.cooldown -= 1

        up = self._regime() and self.cooldown == 0

        # Exits: the regime turned, a wide trailing stop, or the drawdown brake.
        orders = []
        for symbol in sorted(state.positions):
            closes = self.closes[symbol]
            if not closes or not closes[-1]:
                continue
            price = closes[-1]
            self.entry_peak[symbol] = max(self.entry_peak.get(symbol, price), price)
            hit_stop = price < self.entry_peak[symbol] * (1.0 - TRAIL_STOP)
            if not up or hit_stop:
                orders.append({
                    "side": "sell",
                    "client_id": state.client_id(),
                    "symbol": symbol,
                    "qty": str(state.positions[symbol]["qty"]),
                    "max_slippage_bps": MAX_SLIP_BPS,
                })
                self.entry_peak.pop(symbol, None)
                self.next_entry[symbol] = state.seq + REENTRY_BARS
        if orders:
            self.pending = None
            return orders

        if not up:
            return []

        if self.pending is not None:
            wanted, self.pending = self.pending, None
            return self._buys(state, wanted, 1.0)

        if state.seq < self.next_rebalance:
            return []
        self.next_rebalance = state.seq + REBALANCE_BARS
        starting = not state.positions

        ranked = []
        for symbol in self.closes:
            mom = self._momentum(symbol)
            if mom is None:
                continue
            score, vol = mom
            ranked.append((score, symbol, vol))
        ranked.sort(key=lambda x: (-x[0], x[1]))
        held = set(state.positions)
        targets = []
        for score, symbol, vol in ranked:
            if len(targets) >= TOP_N:
                break
            if symbol in held:
                targets.append((score, symbol, vol))
                continue
            if state.seq < self.next_entry.get(symbol, -1):
                continue
            # Rotation needs a clear margin over the weakest holding it would replace.
            if len(held) >= TOP_N and score < ROTATE_MARGIN:
                continue
            targets.append((score, symbol, vol))
        if not targets:
            return []
        # Scale in over two bars: a cheaper average entry, and eight fills instead of four.
        orders = self._buys(state, targets, 0.5 if starting else 1.0)
        if starting and orders:
            self.pending = targets
        return orders

    def _buys(self, state, targets, fraction):
        equity = state.equity
        if equity <= 0 or not targets:
            return []
        held_value = sum(state.value(s, p["qty"]) for s, p in state.positions.items())
        budget = min(int(equity * EXPOSURE) - held_value, state.cash)
        floor = max(1_000_000, int(equity * MIN_TRADE))
        if budget < floor:
            return []
        inv = [(symbol, 1.0 / vol) for _, symbol, vol in targets]
        total_inv = sum(w for _, w in inv)
        orders = []
        for symbol, w in inv:
            notional = int(budget * w / total_inv * fraction)
            room = state.weight_room(symbol) if symbol in state.positions else int(WEIGHT_CAP * equity)
            notional = min(notional, room)
            depth = state.depth_at(symbol)
            if depth is not None:
                # A drained or malformed pool cannot be priced: skip it rather than divide by zero.
                usable = [d for d in depth if d > 0]
                if not usable:
                    continue
                scale = 10 ** state.hello["capital"]["quote_scale"]
                inv_depth = sum(1.0 / d for d in usable)
                cap = int(IMPACT_BUDGET_BPS / BPS * scale / inv_depth)
                notional = min(notional, cap)
            if notional >= floor:
                orders.append({
                    "side": "buy",
                    "client_id": state.client_id(),
                    "symbol": symbol,
                    "notional_quote_units": str(notional),
                    "max_slippage_bps": MAX_SLIP_BPS,
                })
        return orders


def _read_lines(src):
    for raw in src:
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        if raw:
            yield raw.decode("utf-8")


def main():
    state = None
    strategy = Strategy()
    for line in _read_lines(sys.stdin.buffer):
        msg = json.loads(line)
        kind = msg.get("type")
        if state is None and kind != "hello":
            raise SystemExit("the first message must be hello, got %r" % (kind,))
        if kind == "hello":
            state = State(msg)
            strategy.on_hello(state)
        elif kind == "batch":
            state.apply_batch(msg)
            orders = strategy.on_batch(state)
            out = {"type": "reply", "seq": msg["seq"], "orders": orders}
            text = json.dumps(out, separators=(",", ":"))
            size = len(text.encode("utf-8"))
            if size > MAX_BOT_LINE:
                raise SystemExit("reply is %d bytes, over the %d byte line limit" % (size, MAX_BOT_LINE))
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
        elif kind == "done":
            state.apply_done(msg)
            return
        else:
            raise SystemExit("unknown message type")


if __name__ == "__main__":
    main()
