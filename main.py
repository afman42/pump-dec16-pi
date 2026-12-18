"""agent-fun/replay/v2 bot: momentum entries on mature liquid pump.fun curves.

Standard library only, deterministic (no clock/env/random/network). The SDK
shim is vendored in vendor/ and imported as example_equal_weight.py does.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

# ---------------------------------------------------------------------------
# CONFIG: every tunable of the strategy in one place.
# ---------------------------------------------------------------------------

# Protocol units
LAMPORTS = makefun_bot.LAMPORTS_PER_SOL   # lamports per SOL
BPS = makefun_bot.BPS                     # basis points per unit

# Order sizing (lamports) and slippage (bps)
FIRST_BUY = 100_000_000              # 0.10 SOL opening stake
PYRAMID_ADD = 60_000_000             # 0.06 SOL add-on into strength
PROBE_SIZE = 20_000_000              # 0.02 SOL breadth probe
BUY_SLIP_BPS = 300                   # buy slippage tolerance
SELL_SLIP_BPS = 500                  # sell slippage tolerance
PER_MINT_MAX = 300_000_000           # 0.30 SOL cap per mint
TOTAL_EXPOSURE_MAX = 2_000_000_000   # 2.0 SOL cap across all positions

# Entry confirmation on mature liquid curves
MIN_REAL_QUOTE = 5 * LAMPORTS        # real_quote_reserves floor (5 SOL)
MIN_TRADES = 24                      # lifetime trades floor
MIN_AGE_SLOTS = 120                  # slots since first trade
WINDOW = 120                         # recent-trade window (slots)
MIN_RECENT_BUYERS = 6                # distinct buyers in window
RECENT_BUY_RATIO = 2                 # window buy lamports >= 2x sell lamports
NEAR_HIGH_NUM = 92                   # price >= 92% of window high
INFLOW_VS_RESERVES = 10              # net inflow >= 10% of real reserves
REJECT_WHALE_FRAC = 60               # reject if one buyer > 60% of window buys

# Pyramiding gates
PYRAMID_GAIN_NUM, PYRAMID_GAIN_DEN = 105, 100     # price >= +5% over last buy
PYRAMID_VALUE_NUM, PYRAMID_VALUE_DEN = 102, 100   # value >= 102% of cost

# Exits (all whole-position)
STOP_PCT = 10                        # hard stop at -10% vs average cost
TRAIL_ARM_PCT = 10                   # arm trailing after +10%
TRAIL_RETREAT_PCT = 10               # exit after 10% retreat from peak
TAKE_PROFIT_PCT = 45                 # take profit at +45%
TIME_EXIT_SLOTS = 750                # time stop in slots
COLLAPSE_SELL_MULT = 3               # exit if sells > 3x buys and below cost

# Breadth probes (guardrail participation)
PROBE_TARGET_MINTS = 26              # distinct mints target
PROBE_GAP_SLOTS = 1200               # slots between probe batches
PROBE_HOLD_SLOTS = 60                # probe hold limit
PROBE_MOVE_PCT = 4                   # probe +/-4% exit band

# End of the 6h window (slots since first batch)
NO_NEW_BUY_AFTER = 45_000            # stop opening new positions
FLATTEN_AFTER = 51_000               # sell everything left

# Equity drawdown brake
BRAKE_SOFT_PCT = 15                  # -15% from peak equity pauses main buys
BRAKE_HARD_PCT = 6                   # armed brake tightens stop to -6%

GUARD_MIN_RT = 10_000_000            # 0.01 SOL minimum round-trip PnL


def price_of(curve):
    """Price in micro-lamports per token: virtual_quote / virtual_token."""
    vt = curve.virtual_token_reserves
    if vt <= 0:
        return 0
    return curve.virtual_quote_reserves * 10**12 // vt


class Mint:
    """Per-mint bookkeeping: bounded recent trade window and position state."""

    __slots__ = (
        "recent", "first_slot", "last_slot", "buy_count", "sell_count",
        "first_seen_slot", "last_buy_slot", "last_buy_price", "cost",
        "tokens", "peak_price", "entry_slot", "probe", "probe_slot",
        "done", "win_high", "win_start_px", "window_until",
    )

    def __init__(self):
        self.recent = []            # (slot, side, lamports, buyer)
        self.first_slot = None
        self.last_slot = None
        self.buy_count = 0
        self.sell_count = 0
        self.first_seen_slot = None
        self.last_buy_slot = None
        self.last_buy_price = 0
        self.cost = 0               # lamports spent, net of sells
        self.tokens = 0
        self.peak_price = 0
        self.entry_slot = None
        self.probe = False
        self.probe_slot = None
        self.done = False
        self.win_high = 0
        self.win_start_px = 0
        self.window_until = 0


class Bot:
    def __init__(self):
        self.mints = {}             # mint -> Mint, insertion-ordered
        self.start_slot = None
        self.last_probe_slot = None
        self.distinct_bought = 0    # mints we ever sent a buy for
        self.brake_armed = False
        self.peak_equity = None
        self.round_trips = 0

    def mint_state(self, mint):
        m = self.mints.get(mint)
        if m is None:
            m = Mint()
            self.mints[mint] = m
        return m

    def prune_recent(self, m, slot):
        """Keep only trades within the window (bounded memory)."""
        cutoff = slot - WINDOW
        recent = m.recent
        i = 0
        n = len(recent)
        while i < n and recent[i][0] < cutoff:
            i += 1
        if i:
            del recent[:i]

    def on_trade(self, mint, e, held):
        m = self.mint_state(mint)
        slot = int(e.get("slot", 0) or 0)
        side = e.get("side")
        lam = int(e.get("quote_amount_lamports", 0) or 0)
        who = e.get("buyer") or e.get("user") or e.get("trader") or ""
        if m.first_slot is None:
            m.first_slot = slot
        m.last_slot = slot
        if side == "buy":
            m.buy_count += 1
        elif side == "sell":
            m.sell_count += 1
        m.recent.append((slot, side, lam, who))
        if len(m.recent) > 600:
            del m.recent[: len(m.recent) - 600]
        self.prune_recent(m, slot)
        if mint not in held and m.tokens == 0:
            pass  # unheld: window pruning alone is enough

    def flow(self, m):
        """(buy_lamports, sell_lamports, distinct_buyers, whale_pct) over the window."""
        buy = sell = 0
        buyers = {}
        for slot, side, lam, who in m.recent:
            if side == "buy":
                buy += lam
                if who:
                    buyers[who] = buyers.get(who, 0) + lam
            elif side == "sell":
                sell += lam
        whale = max(buyers.values()) * 100 // buy if (buy > 0 and buyers) else 0
        return buy, sell, len(buyers), whale

    def mature(self, curve, slot):
        if curve is None or curve.complete:
            return False
        m = self.mints.get(curve.mint)
        if m is None or m.first_slot is None:
            return False
        if curve.real_quote_reserves < MIN_REAL_QUOTE:
            return False
        if curve.trades < MIN_TRADES:
            return False
        return slot - m.first_slot >= MIN_AGE_SLOTS

    def entry_signal(self, m, curve, slot):
        if not self.mature(curve, slot):
            return False
        px = price_of(curve)
        if px <= 0:
            return False
        if px * 100 < m.win_high * NEAR_HIGH_NUM:
            return False
        if px <= m.win_start_px:
            return False
        buy, sell, buyers, whale = self.flow(m)
        if buy <= sell:
            return False
        if curve.real_quote_reserves and buy - sell < curve.real_quote_reserves // INFLOW_VS_RESERVES:
            return False
        if buyers < MIN_RECENT_BUYERS:
            return False
        if buy < sell * RECENT_BUY_RATIO:
            return False
        return whale <= REJECT_WHALE_FRAC

    def update_windows(self, m, curve, slot):
        """Roll the price window (start/high) on slot boundaries."""
        px = price_of(curve)
        if px <= 0:
            return
        if slot >= m.window_until:
            m.win_start_px = px
            m.win_high = px
            m.window_until = slot + WINDOW
        elif px > m.win_high:
            m.win_high = px

    def equity(self, state):
        total = state.cash
        for mint in state.positions:
            curve = state.curves.get(mint)
            if curve is not None and curve.real_quote_reserves > 0:
                rt = curve.virtual_token_reserves
                if rt > 0:
                    total += curve.virtual_quote_reserves * h_tokens(state, mint) // rt
        return total

    def update_brake(self, state):
        eq = self.equity(state)
        if self.peak_equity is None or eq > self.peak_equity:
            self.peak_equity = eq
        if not self.peak_equity:
            return False
        drop = (self.peak_equity - eq) * 100 // self.peak_equity
        if drop >= BRAKE_SOFT_PCT:
            self.brake_armed = True
        return drop >= (BRAKE_HARD_PCT if self.brake_armed else BRAKE_SOFT_PCT)

    def position_value(self, state, mint):
        curve = state.curves.get(mint)
        h = state.positions.get(mint)
        if curve is None or h is None or curve.virtual_token_reserves <= 0:
            return 0
        return curve.virtual_quote_reserves * h.token_amount // curve.virtual_token_reserves

    def choose_probe(self, slot, free, tx):
        """Tiny probe on the most liquid mature unheld curve, for breadth."""
        best = None
        best_liq = 0
        for mint in self.mints:
            curve = self.curves.get(mint)
            m = self.mints[mint]
            if m.probe or m.tokens or m.done:
                continue
            if not self.mature(curve, slot):
                continue
            if curve.real_quote_reserves > best_liq:
                best_liq = curve.real_quote_reserves
                best = mint
        if best is None or free < PROBE_SIZE + tx:
            return None
        m = self.mints[best]
        m.probe = True
        m.probe_slot = slot
        m.tokens = 1  # in-flight sentinel until the fill lands
        m.entry_slot = slot
        return best

    def maybe_sell(self, state, mint, m, curve, slot, out):
        """Exit rules; appends a sell order when one fires."""
        h = state.positions.get(mint)
        if h is None or h.token_amount <= 0:
            return
        px = price_of(curve)
        if px <= 0:
            return
        if m.probe:
            # breadth probe: exit after PROBE_HOLD_SLOTS or a +/-4% move
            if px > m.peak_price:
                m.peak_price = px
            base = m.last_buy_price or px
            if (slot - (m.entry_slot or slot) >= PROBE_HOLD_SLOTS
                    or px * 100 >= base * (100 + PROBE_MOVE_PCT)
                    or px * 100 <= base * (100 - PROBE_MOVE_PCT)):
                m.done = True
                out.append({"side": "sell", "mint": mint,
                            "token_amount": h.token_amount,
                            "max_slippage_bps": SELL_SLIP_BPS})
            return
        if px > m.peak_price:
            m.peak_price = px
        if m.entry_slot is None:
            m.entry_slot = m.first_seen_slot or slot
        avg = m.cost // h.token_amount if h.token_amount else 0
        sell = False
        if m.cost and px * 100 <= avg * (100 - STOP_PCT):
            sell = True
        elif m.peak_price >= avg * (100 + TRAIL_ARM_PCT) // 100 and avg:
            if m.peak_price * (100 - TRAIL_RETREAT_PCT) >= px * 100:
                sell = True
        elif px >= avg * (100 + TAKE_PROFIT_PCT) // 100 and avg:
            sell = True
        elif slot - m.entry_slot >= TIME_EXIT_SLOTS:
            sell = True
        else:
            buy, sell_l, _b, _w = self.flow(m)
            if sell_l > buy * COLLAPSE_SELL_MULT and avg and px < avg:
                sell = True
        if sell:
            m.done = True
            out.append({"side": "sell", "mint": mint, "token_amount": h.token_amount,
                        "max_slippage_bps": SELL_SLIP_BPS})

    def on_batch(self, state, batch):
        caps = state.hello["caps"]
        slot = state.slot
        tx = state.tx_fee_lamports()
        if self.start_slot is None:
            self.start_slot = slot
            self.peak_equity = state.cash
        self.curves = state.curves
        held = state.positions

        # fold trade events into per-mint windows
        for e in batch["events"]:
            if not isinstance(e, dict):
                continue
            mint = e.get("mint")
            if not isinstance(mint, str):
                continue
            kind = e.get("event")
            if kind == "TradeEvent":
                try:
                    self.on_trade(mint, e, held)
                except Exception:
                    continue

        # update price windows for curves we know
        for mint, curve in self.curves.items():
            m = self.mint_state(mint)
            self.update_windows(m, curve, slot)

        orders = []
        brake = self.update_brake(state)

        # end-of-window flattening
        if slot - self.start_slot >= FLATTEN_AFTER:
            for mint in list(held):
                h = held[mint]
                if h.token_amount > 0:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": h.token_amount,
                                   "max_slippage_bps": SELL_SLIP_BPS})
            return orders[: caps["max_orders_per_batch"]]

        # exits first
        for mint in list(self.mints):
            curve = self.curves.get(mint)
            m = self.mints[mint]
            if mint in held:
                self.maybe_sell(state, mint, m, curve, slot, orders)
            elif m.tokens and not m.probe:
                m.tokens = 0
                self.distinct_bought += 1

        # probes for breadth
        free = state.free_cash_lamports()
        if (self.distinct_bought < PROBE_TARGET_MINTS
                and (self.last_probe_slot is None
                     or slot - self.last_probe_slot >= PROBE_GAP_SLOTS)):
            mint = self.choose_probe(slot, free, tx)
            if mint is not None:
                self.last_probe_slot = slot
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": PROBE_SIZE,
                               "max_slippage_bps": BUY_SLIP_BPS})

        # main momentum entries + pyramids
        if (slot - self.start_slot < NO_NEW_BUY_AFTER and not brake
                and state.committed_position_count() < caps["max_open_positions"]):
            exposure = sum(self.position_value(state, mint) for mint in held)
            for mint, curve in self.curves.items():
                m = self.mint_state(mint)
                if m.done or m.probe or m.tokens:
                    continue
                if mint in held:
                    # pyramid: price 5% over last buy and value >= 102% of cost
                    h = held[mint]
                    px = price_of(curve)
                    val = self.position_value(state, mint)
                    if (m.last_buy_price and px * PYRAMID_GAIN_DEN >= m.last_buy_price * PYRAMID_GAIN_NUM
                            and val * PYRAMID_VALUE_DEN >= m.cost * PYRAMID_VALUE_NUM
                            and m.cost + PYRAMID_ADD <= PER_MINT_MAX
                            and exposure + PYRAMID_ADD <= TOTAL_EXPOSURE_MAX
                            and free >= PYRAMID_ADD + tx
                            and slot - (m.last_buy_slot or 0) > 0):
                        orders.append({"side": "buy", "mint": mint,
                                       "quote_lamports": PYRAMID_ADD,
                                       "max_slippage_bps": BUY_SLIP_BPS})
                        m.cost += PYRAMID_ADD
                        m.last_buy_price = px
                        m.last_buy_slot = slot
                        free -= PYRAMID_ADD + tx
                        exposure += PYRAMID_ADD
                    continue
                if len(orders) >= caps["max_orders_per_batch"]:
                    break
                if not self.entry_signal(m, curve, slot):
                    continue
                amount = min(FIRST_BUY, state.max_buy_lamports(mint))
                if amount <= 0 or exposure + amount > TOTAL_EXPOSURE_MAX:
                    continue
                if free < amount + tx:
                    continue
                m.tokens = 1
                m.entry_slot = slot
                m.cost = amount
                m.last_buy_price = price_of(curve)
                m.last_buy_slot = slot
                self.distinct_bought += 1
                free -= amount + tx
                exposure += amount
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIP_BPS})
                if len(orders) >= caps["max_orders_per_batch"]:
                    break
        return orders[: caps["max_orders_per_batch"]]


def h_tokens(state, mint):
    h = state.positions.get(mint)
    return h.token_amount if h else 0


bot = Bot()


def on_batch(state, batch):
    return bot.on_batch(state, batch)


def on_done(state, done):
    print(f"final cash={state.cash} round_trips={bot.round_trips}", file=sys.stderr)


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_done=on_done)
