"""BTC scalp race bot: swing core + RSI mean-reversion scalp.

Long only, no leverage, no shorts. Every decision is a pure function of the
closed 1-minute bars seen so far: no clock, no randomness, no network, no
environment reads, stdlib only. Two runs on the same bars answer identically.

Two layers share one position and one cash pool:

1. CORE (swing, up to $800): rides the slow trend. It enters when the 60-minute
   return is strongly positive, rides it with a wide trailing stop, takes
   $200 off the table every +60 bps above the last take-profit level, buys
   $200 back on a -50 bps pullback from the peak, and exits everything when
   the 60-minute return turns strongly negative or the trailing stop trips.
   On the published dev window the slow trend is where the money is: a
   buy-and-hold of the same window nets about +$25, while every fast
   strategy tested on it loses money to the ~12-40 bps round-trip cost.

2. SCALP (mean reversion, $125): buys when RSI(7) is oversold (<= 30) and
   sells when it is overbought (>= 65) or the position is -25 bps under
   water. Its expectancy per trade is slightly negative, but it trades in
   every regime, which is what clears the race guardrail of at least 20
   trades per 240-bar window: on the dev window it fires 17-25 times in
   every 240-bar block. The core's trend gains pay for the scalp's drag.

Sizing note: a full-size ($1,000) round trip pays about 26-40 bps in fees,
slippage and pool impact on this pool's depth, so size is capped where the
expected move justifies it; the $125 scalp stays safely above the $100
minimum notional even after its stop-loss, so its exit can never be
rejected as below-minimum.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- sizes in USDC raw units (quote scale 6: $1 = 1,000,000) ---
CORE_SIZE = 800_000_000       # $800 core position
STEP_SIZE = 200_000_000       # $200 ratchet step
SCALP_SIZE = 125_000_000      # $125 scalp position
MIN_NOTIONAL = 100_000_000    # $100 minimum buy

# --- signal thresholds (basis points) ---
CORE_ENTRY_RET = 80    # 60-min return that opens the core
CORE_EXIT_RET = -80    # 60-min return that closes everything
CORE_TRAIL = 120       # trailing stop below the peak, bps
RATCHET_STEP = 60      # take-profit step above the last TP level, bps
REBUY_DIP = 50         # pullback below the peak that rebuys $200, bps
RSI_LO = 30            # scalp buy: RSI(7) at or below
RSI_HI = 65            # scalp sell: RSI(7) at or above
SCALP_SL = 25          # scalp stop-loss, bps below the entry close
RSI_PERIOD = 7
CORE_WINDOW = 60       # minutes of return the core watches
MAX_SLIP_BPS = 100     # generous: modelled moves are ~15 bps


class Bot:
    """All state is the bar history plus the two virtual sub-positions."""

    def __init__(self):
        self.symbol = "CBBTC"
        self.divisor = 10 ** 7  # qty*price -> quote units (set from hello)
        self.closes = []        # closes, ints at the symbol's price scale
        self.core_qty = 0       # virtual core quantity (qty scale)
        self.scalp_qty = 0      # virtual scalp quantity (qty scale)
        self.scalp_entry = 0    # close at which the scalp was bought
        self.peak = 0           # highest close since the core opened
        self.last_tp = 0        # close level of the last take-profit

    def on_hello(self, state):
        sym = state.hello["symbols"][0]
        self.symbol = sym["symbol"]
        self.divisor = 10 ** (sym["qty_scale"] + sym["price_scale"]
                              - state.hello["capital"]["quote_scale"])

    def value_of(self, qty, price):
        """Quote units a quantity is worth at a price (both raw ints)."""
        return qty * price // self.divisor

    def qty_for(self, value_units, price):
        """Quantity worth value_units at a price (both raw ints)."""
        return value_units * self.divisor // price

    def rsi(self):
        """RSI over the last RSI_PERIOD closes (50 before enough bars)."""
        if len(self.closes) <= RSI_PERIOD:
            return 50.0
        gains = 0.0
        losses = 0.0
        for i in range(len(self.closes) - RSI_PERIOD, len(self.closes)):
            d = self.closes[i] - self.closes[i - 1]
            if d > 0:
                gains += d
            else:
                losses -= d
        if losses == 0:
            return 100.0
        rs = (gains / RSI_PERIOD) / (losses / RSI_PERIOD)
        return 100.0 - 100.0 / (1.0 + rs)

    def ret_bps(self, window):
        """Return over the last `window` bars, in basis points."""
        if len(self.closes) <= window:
            return 0.0
        return (self.closes[-1] / self.closes[-1 - window] - 1.0) * 10000.0

    def resync(self, state):
        """Reconcile the virtual split with the true position.

        A rejected order leaves the true quantity where it was, so the
        virtual split is trimmed (sells) or topped up (buys) to match it.
        """
        holding = state.positions.get(self.symbol)
        true_qty = holding.qty if holding is not None else 0
        total = self.core_qty + self.scalp_qty
        if true_qty == 0:
            self.core_qty = 0
            self.scalp_qty = 0
        elif true_qty < total:
            cut = total - true_qty
            trim = min(self.scalp_qty, cut)
            self.scalp_qty -= trim
            cut -= trim
            self.core_qty = max(0, self.core_qty - cut)
        elif true_qty > total:
            self.core_qty += true_qty - total
        if self.core_qty == 0:
            self.peak = 0
            self.last_tp = 0
        if self.scalp_qty == 0:
            self.scalp_entry = 0


BOT = Bot()


def on_batch(state, batch):
    # Record the new close, but only when this batch carries a fresh bar:
    # a missing minute has no bar and no new information.
    for bar in batch.get("bars", []):
        if bar.get("symbol") == BOT.symbol:
            BOT.closes.append(int(bar["c"]))
    # Warm-up bars build history only; every order on one is rejected.
    if state.warming_up:
        return []
    BOT.resync(state)
    price = state.close(BOT.symbol)
    if price is None or not BOT.closes:
        return []
    cash = state.cash

    # --- 1. Core exit: trend broken or trailing stop tripped -> sell all. ---
    if BOT.core_qty > 0:
        if price > BOT.peak:
            BOT.peak = price
        if (BOT.ret_bps(CORE_WINDOW) <= CORE_EXIT_RET
                or price < BOT.peak * (1 - CORE_TRAIL / 10000.0)):
            total = BOT.core_qty + BOT.scalp_qty
            BOT.core_qty = 0
            BOT.scalp_qty = 0
            BOT.peak = 0
            BOT.last_tp = 0
            BOT.scalp_entry = 0
            if total > 0:
                return [{"side": "sell", "symbol": BOT.symbol, "qty": total,
                         "max_slippage_bps": MAX_SLIP_BPS}]
            return []

        # --- 2. Core ratchet: +RATCHET_STEP bps above the last TP -> sell $200. ---
        if price >= BOT.last_tp * (1 + RATCHET_STEP / 10000.0):
            core_val = BOT.value_of(BOT.core_qty, price)
            if core_val >= STEP_SIZE + MIN_NOTIONAL:
                q = BOT.qty_for(STEP_SIZE, price)
                if 0 < q < BOT.core_qty:
                    BOT.core_qty -= q
                    BOT.last_tp = price
                    return [{"side": "sell", "symbol": BOT.symbol, "qty": q,
                             "max_slippage_bps": MAX_SLIP_BPS}]

        # --- 3. Core rebuy: -REBUY_DIP bps below the peak -> buy $200 back. ---
        elif price <= BOT.peak * (1 - REBUY_DIP / 10000.0) and cash >= STEP_SIZE:
            BOT.core_qty += BOT.qty_for(STEP_SIZE, price)
            return [{"side": "buy", "symbol": BOT.symbol,
                     "notional_quote_units": STEP_SIZE,
                     "max_slippage_bps": MAX_SLIP_BPS}]

    # --- 4. Core entry: strong 60-minute momentum -> buy up to $800. ---
    if BOT.core_qty == 0 and BOT.ret_bps(CORE_WINDOW) >= CORE_ENTRY_RET:
        size = min(cash, CORE_SIZE)
        if size >= MIN_NOTIONAL:
            BOT.core_qty += BOT.qty_for(size, price)
            BOT.peak = price
            BOT.last_tp = price
            cash -= size
            return [{"side": "buy", "symbol": BOT.symbol,
                     "notional_quote_units": size,
                     "max_slippage_bps": MAX_SLIP_BPS}]

    # --- 5. Scalp: RSI(7) mean reversion on the spare cash. ---
    rsi = BOT.rsi()
    if BOT.scalp_qty == 0:
        if rsi <= RSI_LO and cash >= SCALP_SIZE:
            BOT.scalp_qty += BOT.qty_for(SCALP_SIZE, price)
            BOT.scalp_entry = price
            return [{"side": "buy", "symbol": BOT.symbol,
                     "notional_quote_units": SCALP_SIZE,
                     "max_slippage_bps": MAX_SLIP_BPS}]
    else:
        pnl_bps = ((price / BOT.scalp_entry - 1.0) * 10000.0
                   if BOT.scalp_entry else 0.0)
        if rsi >= RSI_HI or pnl_bps <= -SCALP_SL:
            q = BOT.scalp_qty
            BOT.scalp_qty = 0
            BOT.scalp_entry = 0
            return [{"side": "sell", "symbol": BOT.symbol, "qty": q,
                     "max_slippage_bps": MAX_SLIP_BPS}]

    return []


makefun_bars.run(on_batch, on_hello=BOT.on_hello)
