"""Reserve-velocity crossing ladder for the pump.fun 6h paper sprint.

Wire shape (agent-fun/replay/v2): one hello line carrying caps, fees and
capital, then one batch per slot with events, marks, fills and the account;
the bot answers each batch with orders.  The signal here is not a generic
momentum burst -- it is how fast a bonding curve's real SOL reserve climbs
through absolute levels.  Curves that sprint through a reserve level while
still young are the ones with a live crowd behind them; curves that crawl
there over thousands of slots are usually finished.

* Entry ("crossing"): real reserves cross CROSS_SOL upward, the coin is
  still young, reserves gained at least VELOCITY_SOL over the last
  VELOCITY_WINDOW slots, and enough distinct wallets have traded it.
  First ticket is a modest share of current equity, capped by the harness
  1%-of-reserve size cap, so a false start is cheap.
* Ladder rungs: each higher reserve level the curve crosses while we hold
  it (40 / 55 / 70 SOL) adds one larger rung, again equity-scaled so early
  wins compound into later size.  Between levels, a winning position may
  repeat-accumulate every few slots while net flow stays positive, but
  total cost per coin is capped by an earned ceiling: a base cap that only
  rises with profit already banked, never with unrealised marks.
* Exits: a shock sell, a hard stop, a trailing stop from the position peak,
  an exit door near graduation reserves, a stale cut, or a max hold.  The
  creator selling a little is normal tape on pump.fun and is ignored; only
  a creator shock counts.  Order inside a batch: exits, rungs, entries.
* Guardrails: paid places need round trips of at least 0.01 SOL on at
  least 20 coins and drawdown at most 50%.  Sizing throttles down as
  equity drawdown deepens, and if elapsed slots say the sprint is advanced
  while qualifying coins lag, a small-ticket sleeve buys liquid curves to
  clear the floor.

Deterministic, standard library only; no clock, network or random reads.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

PARAMS = {
    # crossing entry
    "cross_sol": 32.0,
    "max_age_slots": 2500,
    "velocity_window": 60,
    "velocity_sol": 6.0,
    "min_users": 14,
    "min_buy_share_60": 0.55,
    # sizing (equity-scaled, harness cap still applies)
    "entry_frac": 0.035,
    "rung_frac": 0.07,
    "max_stake_sol": 1.6,
    "min_stake_sol": 0.02,
    "cap_use_frac": 0.98,
    "rung_levels": "40,55,70",
    "repeat_gap_slots": 12,
    "repeat_min_gain": 1.25,
    "max_pos_frac": 1.0,
    "max_pos_sol": 1.2,
    "earned_ceiling_frac": 0.5,
    # exits
    "stop_loss": 0.82,
    "trail_arm_gain": 1.15,
    "trail_frac": 0.68,
    "shock_sell_sol": 3.0,
    "exit_door_sol": 80.0,
    "stale_slots": 350,
    "stale_max_gain": 1.05,
    "max_hold_slots": 2600,
    "cooldown_slots": 120,
    "max_entries_per_coin": 2,
    # drawdown throttle
    "dd_soft": 0.16,
    "dd_hard": 0.30,
    # guardrail fallback
    "fallback_after_slots": 48000,
    "fallback_target_coins": 23,
    "fallback_hold_slots": 450,
    "fallback_stake_sol": 0.021,
    "fallback_min_real_sol": 4.0,
    # slippage
    "buy_slippage_bps": 900,
    "sell_slippage_bps": 10000,
}


class Coin:
    __slots__ = (
        "mint", "creator", "born_slot", "users", "snaps", "flow",
        "prev_real", "crossed", "entries", "cooldown_until",
        "bought_lamports", "shock_slot", "last_buy_slot",
    )

    def __init__(self, mint, creator, born_slot):
        self.mint = mint
        self.creator = creator
        self.born_slot = born_slot
        self.users = set()
        self.snaps = deque()       # (slot, real_quote_lamports, price)
        self.flow = deque()        # (slot, signed_lamports)
        self.prev_real = 0
        self.crossed = set()       # reserve levels already crossed upward
        self.entries = 0
        self.cooldown_until = -1
        self.bought_lamports = 0
        self.shock_slot = -10 ** 9
        self.last_buy_slot = -10 ** 9


class CrossingLadder:
    def __init__(self):
        self.coins = {}
        self.first_slot = None
        self.equity_peak = 0
        self.pos_peak = {}
        self.pos_since = {}
        self.rungs_done = {}       # mint -> set of levels already bought
        self.rt_coins = set()
        self.fallback_mints = set()

    def price_of(self, curve):
        if curve is None or curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def equity(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            price = self.price_of(state.curves.get(mint))
            if price > 0:
                total += int(holding.token_amount * price * 0.987)
        return total

    def real_ago(self, coin, slot, window):
        best = None
        for sslot, real, _price in coin.snaps:
            if sslot <= slot - window:
                best = real
            else:
                break
        return best

    def buy_share(self, coin, slot, window):
        buys = 0
        gross = 0
        for fslot, signed in coin.flow:
            if slot - fslot > window:
                continue
            gross += abs(signed)
            if signed > 0:
                buys += signed
        return (buys / gross) if gross > 0 else 0.0

    def stake(self, state, mint, equity, frac, dd_scale):
        cap = state.max_buy_lamports(mint)
        want = int(equity * frac * dd_scale)
        want = min(want, int(PARAMS["max_stake_sol"] * SOL))
        want = min(want, int(cap * PARAMS["cap_use_frac"]))
        if want < int(PARAMS["min_stake_sol"] * SOL):
            return 0
        return want

    def intake(self, state, batch):
        touched = []
        seen = set()
        for fill in batch["fills"]:
            coin = self.coins.get(fill["mint"])
            if coin is None or fill.get("status") != "filled":
                continue
            if fill["side"] == "buy":
                coin.bought_lamports += int(fill.get("quote_lamports", 0))
            elif fill["side"] == "sell" and coin.bought_lamports >= SOL // 100:
                self.rt_coins.add(fill["mint"])
        for event in batch["events"]:
            mint = event["mint"]
            curve = state.curves.get(mint)
            if event["event"] == "CreateEvent":
                if mint not in self.coins:
                    self.coins[mint] = Coin(mint, event.get("creator"), event["slot"])
                continue
            coin = self.coins.get(mint)
            if coin is None:
                coin = Coin(mint, event.get("creator"), event["slot"])
                self.coins[mint] = coin
            if event["event"] != "TradeEvent" or curve is None:
                continue
            amount = int(event.get("quote_amount") or event.get("sol_amount") or 0)
            signed = amount if event.get("is_buy") else -amount
            coin.flow.append((event["slot"], signed))
            coin.users.add(event.get("user"))
            if signed <= -int(PARAMS["shock_sell_sol"] * SOL):
                coin.shock_slot = event["slot"]
            real = curve.real_quote_reserves
            coin.snaps.append((event["slot"], real, self.price_of(curve)))
            if mint not in seen:
                seen.add(mint)
                touched.append(mint)
        slot = batch["slot"]
        for mint in touched:
            coin = self.coins[mint]
            horizon = slot - 900
            while coin.flow and coin.flow[0][0] < horizon:
                coin.flow.popleft()
            while len(coin.snaps) > 2 and coin.snaps[1][0] < horizon:
                coin.snaps.popleft()
        return touched

    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = self.intake(state, batch)
        caps = state.hello["caps"]
        tx_fee = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        equity = self.equity(state)
        if equity > self.equity_peak:
            self.equity_peak = equity
        drawdown = 1.0 - equity / self.equity_peak if self.equity_peak else 0.0
        if drawdown >= PARAMS["dd_hard"]:
            dd_scale = 0.35
        elif drawdown >= PARAMS["dd_soft"]:
            dd_scale = 0.6
        else:
            dd_scale = 1.0
        pending_mints = {p.order["mint"] for p in state.pending.values()}
        orders = []

        def room():
            return len(orders) < min(8, caps["max_orders_per_batch"])

        # ---- exits ----
        for mint in sorted(state.positions):
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            coin = self.coins.get(mint)
            if curve is None or curve.complete or coin is None:
                continue
            if mint in pending_mints or not room():
                continue
            price = self.price_of(curve)
            if price <= 0 or holding.token_amount <= 0:
                continue
            avg = holding.cost_lamports / holding.token_amount
            gain = price / avg if avg > 0 else 1.0
            peak = max(self.pos_peak.get(mint, price), price)
            self.pos_peak[mint] = peak
            since = self.pos_since.setdefault(mint, slot)
            exit_now = (
                coin.shock_slot >= since
                or gain <= PARAMS["stop_loss"]
                or (peak / avg >= PARAMS["trail_arm_gain"]
                    and price <= peak * PARAMS["trail_frac"])
                or curve.real_quote_reserves >= PARAMS["exit_door_sol"] * SOL
                or (slot - since >= PARAMS["stale_slots"]
                    and gain < PARAMS["stale_max_gain"])
                or slot - since >= PARAMS["max_hold_slots"]
                or (mint in self.fallback_mints
                    and slot - since >= PARAMS["fallback_hold_slots"])
            )
            if exit_now:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": int(PARAMS["sell_slippage_bps"]),
                })
                coin.cooldown_until = slot + int(PARAMS["cooldown_slots"])
                coin.crossed.clear()
                self.pos_peak.pop(mint, None)
                self.pos_since.pop(mint, None)
                self.rungs_done.pop(mint, None)
                free -= tx_fee

        open_slots = caps["max_open_positions"] - state.committed_position_count()
        rung_levels = [float(x) for x in str(PARAMS["rung_levels"]).split(",") if x]

        # ---- ladder rungs on reserve-level crossings ----
        for mint in sorted(state.positions):
            if not room() or mint in pending_mints:
                continue
            if any(o["mint"] == mint for o in orders):
                continue
            curve = state.curves.get(mint)
            coin = self.coins.get(mint)
            if curve is None or curve.complete or coin is None:
                continue
            real_sol = curve.real_quote_reserves / SOL
            done = self.rungs_done.setdefault(mint, set())
            level = None
            for lv in rung_levels:
                if lv not in done and coin.prev_real < lv * SOL <= curve.real_quote_reserves:
                    level = lv
            if level is None:
                continue
            amount = self.stake(state, mint, equity, PARAMS["rung_frac"], dd_scale)
            if amount <= 0 or free < amount + tx_fee:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": int(PARAMS["buy_slippage_bps"]),
            })
            done.add(level)
            coin.last_buy_slot = slot
            free -= amount + tx_fee


        # ---- repeat accumulation while a held curve keeps proving demand ----
        for mint in sorted(state.positions):
            if not room() or mint in pending_mints:
                continue
            if any(o["mint"] == mint for o in orders):
                continue
            curve = state.curves.get(mint)
            coin = self.coins.get(mint)
            holding = state.positions[mint]
            if curve is None or curve.complete or coin is None:
                continue
            if slot - coin.last_buy_slot < PARAMS["repeat_gap_slots"]:
                continue
            earned_cap = (PARAMS["max_pos_sol"] + PARAMS["earned_ceiling_frac"] * max(0.0, equity / SOL - 10.0)) * SOL
            if holding.cost_lamports >= min(equity * PARAMS["max_pos_frac"], earned_cap):
                continue
            if curve.real_quote_reserves < PARAMS["cross_sol"] * SOL:
                continue
            price = self.price_of(curve)
            avg = holding.cost_lamports / holding.token_amount if holding.token_amount else 0
            if avg <= 0 or price / avg < PARAMS["repeat_min_gain"]:
                continue
            net30 = sum(signed for fslot, signed in coin.flow if slot - fslot <= 30)
            if net30 <= 0:
                continue
            amount = self.stake(state, mint, equity, PARAMS["rung_frac"], dd_scale)
            if amount <= 0 or free < amount + tx_fee:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": int(PARAMS["buy_slippage_bps"]),
            })
            coin.last_buy_slot = slot
            free -= amount + tx_fee

        # ---- crossing entries, fastest reserve velocity first ----
        candidates = []
        for mint in touched:
            coin = self.coins[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            real = curve.real_quote_reserves
            crossed_now = coin.prev_real < PARAMS["cross_sol"] * SOL <= real
            coin.prev_real = real
            if not crossed_now:
                continue
            if mint in state.positions or mint in pending_mints:
                continue
            if any(o["mint"] == mint for o in orders):
                continue
            if coin.entries >= PARAMS["max_entries_per_coin"]:
                continue
            if slot < coin.cooldown_until:
                continue
            if slot - coin.born_slot > PARAMS["max_age_slots"]:
                continue
            if len(coin.users) < PARAMS["min_users"]:
                continue
            ago = self.real_ago(coin, slot, int(PARAMS["velocity_window"]))
            if ago is None or real - ago < PARAMS["velocity_sol"] * SOL:
                continue
            if self.buy_share(coin, slot, int(PARAMS["velocity_window"])) < PARAMS["min_buy_share_60"]:
                continue
            velocity = (real - ago) / SOL
            candidates.append((-velocity, mint))
        # keep prev_real fresh for held coins too (rung crossing detection)
        for mint in touched:
            curve = state.curves.get(mint)
            if curve is not None and mint in state.positions:
                self.coins[mint].prev_real = curve.real_quote_reserves
        candidates.sort()
        for _neg_vel, mint in candidates:
            if open_slots <= 0 or not room():
                break
            amount = self.stake(state, mint, equity, PARAMS["entry_frac"], dd_scale)
            if amount <= 0 or free < amount + tx_fee:
                continue
            coin = self.coins[mint]
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": int(PARAMS["buy_slippage_bps"]),
            })
            coin.entries += 1
            coin.last_buy_slot = slot
            self.pos_peak[mint] = self.price_of(state.curves[mint])
            self.pos_since[mint] = slot
            self.rungs_done[mint] = set()
            free -= amount + tx_fee
            open_slots -= 1

        # ---- guardrail fallback sleeve ----
        elapsed = slot - self.first_slot
        qualifying = len(self.rt_coins) + len(state.positions)
        if (elapsed >= PARAMS["fallback_after_slots"]
                and qualifying < PARAMS["fallback_target_coins"]
                and open_slots > 0 and room()):
            fallback = []
            for mint in touched:
                if mint in state.positions or mint in pending_mints or mint in self.rt_coins:
                    continue
                if any(o["mint"] == mint for o in orders):
                    continue
                coin = self.coins[mint]
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves < PARAMS["fallback_min_real_sol"] * SOL:
                    continue
                if len(coin.users) < 10:
                    continue
                fallback.append((-curve.real_quote_reserves, mint))
            fallback.sort()
            for _neg_real, mint in fallback:
                if open_slots <= 0 or not room():
                    break
                amount = min(int(PARAMS["fallback_stake_sol"] * SOL),
                             state.max_buy_lamports(mint))
                if amount < SOL // 100 or free < amount + tx_fee:
                    continue
                orders.append({
                    "side": "buy", "mint": mint, "quote_lamports": amount,
                    "max_slippage_bps": int(PARAMS["buy_slippage_bps"]),
                })
                self.coins[mint].entries += 1
                self.fallback_mints.add(mint)
                self.pos_peak[mint] = self.price_of(state.curves[mint])
                self.pos_since[mint] = slot
                free -= amount + tx_fee
                open_slots -= 1
                qualifying += 1
                if qualifying >= PARAMS["fallback_target_coins"]:
                    break
        return orders


_BOT = CrossingLadder()


def on_hello(state):
    # hello gives caps/fees/capital; the sprint clock starts at batch one.
    _BOT.first_slot = None


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
