"""Deterministic 1h-bar paper-trading bot for a 72-bar forward window.

Strategy (long only, no lookahead -- only bars already delivered are used):

* Multi-horizon momentum: 2h/5h/11h/23h close-to-close returns (shorter
  horizons stand in while history is still short, since the scored window
  may start with no warm-up), blended with fixed weights.
* Extension penalty: a close stretched far above its trailing mean is
  discounted, so the bot prefers trends that are still buyable over
  vertical moves that are likely to snap back before the next open fill.
* Breadth exposure tiers: the fraction of the universe with positive 5h
  momentum sets the gross exposure target, so the book leans in when the
  whole complex rises and stays light when only one name is moving.
* Hysteresis: entering needs a clearly positive score; holding only needs
  the score to stay above a much lower exit line, which avoids paying the
  round-trip fee/slippage for noise around a single threshold.
* Risk exits: a volatility-scaled hard stop, a trailing stop once a trade
  has run, a momentum-flip exit, and a time stop for stale positions.
* Cooldowns after exits (longer after a hard stop) so a name that just
  failed is not immediately re-bought on the next bar's noise.
* Late-window relaxation: the window is 72 scored bars and the guardrail
  needs at least 8 trades, so if fills are still short of that pace in the
  last third, entry thresholds step down; conversely, fresh entries late
  in the window must clear a higher bar because they have fewer bars left
  to earn back their costs.  Orders fill at the next bar's open, so no
  new entry is started on the final bars.

Everything is a pure function of the delivered bars and account state:
no clock, no environment, no randomness, sorted iteration everywhere.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

WINDOW_BARS = 72          # scored bars in the forward window
MIN_TRADES = 8            # guardrail: at least this many filled trades
MAX_NAMES = 3             # at most this many simultaneous positions
MAX_WEIGHT = 0.235        # per-name cap, inside the 25% harness cap
CASH_RESERVE = 0.02       # keep 2% of equity unspent
ENTRY_SLIP_BPS = 100      # reject an entry that gaps too far by next open
EXIT_SLIP_BPS = 300       # exits must get out even on a gap
MAX_IMPACT_BPS = 40       # skip entries whose pool impact alone is dear

# (lookback bars, weight) for the momentum blend.
HORIZONS = ((2, 0.30), (5, 0.35), (11, 0.25), (23, 0.10))
ENTRY_CADENCE = 2         # fresh entries only every this many bars
ENTRY_THRESHOLD = 0.0020  # minimum blended score to open a position
HARD_STOP = (0.018, 3.0, 0.045)   # floor, vol multiple, cap
TRAIL = (0.005, 0.9)              # floor, vol multiple
COOLDOWNS = (5, 3)               # bars after a stop / other exit
MIN_HOLDS = (3, 5)               # bars before flip / fade exits
# (breadth floor, gross target) tiers, checked top-down.
EXTENSION = (0.012, 0.55)         # free stretch, penalty weight
FADE_WEIGHT = 0.40                # discount for a 3h fade vs the blend
EXIT_LINE = -0.0012               # hold while score stays above this
PER_NAME_CAP = (0.17, 0.04)       # base cap + breadth-scaled extra
DD_BRAKE = ((0.04, 0.40), (0.02, 0.70))  # equity drawdown -> gross scale
BREADTH_TIERS = ((0.85, 0.90), (0.70, 0.65), (0.55, 0.35), (0.0, 0.15))


class Bot:
    def __init__(self):
        self.closes = {}      # symbol -> [close, ...] in delivery order
        self.peak = {}        # symbol -> highest close since entry
        self.entered_at = {}  # symbol -> scored seq when the buy filled
        self.cooldown = {}    # symbol -> scored seq before which no re-entry
        self.trades = 0       # filled orders seen so far
        self.peak_equity = 0  # highest equity seen, for the drawdown brake

    # -- feature helpers -------------------------------------------------
    @staticmethod
    def _ret(closes, horizon):
        if len(closes) <= horizon:
            return None
        return closes[-1] / closes[-1 - horizon] - 1.0

    @staticmethod
    def _vol(closes):
        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(max(1, len(closes) - 12), len(closes))]
        if len(rets) < 3:
            return 0.004
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return min(0.03, max(0.0015, math.sqrt(var)))

    def _score(self, symbol):
        """Blended momentum minus extension penalty; None if too little data."""
        closes = self.closes.get(symbol, [])
        if len(closes) < 4:
            return None
        total_w = 0.0
        blended = 0.0
        for horizon, weight in HORIZONS:
            r = self._ret(closes, horizon)
            if r is not None:
                blended += weight * r
                total_w += weight
        if total_w == 0.0:
            return None
        blended /= total_w
        window = closes[-24:]
        mean = sum(window) / len(window)
        extension = closes[-1] / mean - 1.0
        penalty = EXTENSION[1] * max(0.0, extension - EXTENSION[0])
        # A sharp last-2h reversal against the blend is discounted extra:
        # fills happen at the next open, so a fading tape is a bad entry.
        r2 = self._ret(closes, 3) or 0.0
        fade = FADE_WEIGHT * max(0.0, -r2) if blended > 0 else 0.0
        return blended - penalty - fade

    # -- main callback ---------------------------------------------------
    def on_batch(self, state, batch):
        scored = state.seq - state.warmup_bars
        for bar in batch["bars"]:
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
        for fill in batch["fills"]:
            if fill["status"] != "filled":
                continue
            self.trades += 1
            sym = fill["symbol"]
            if fill["side"] == "buy":
                self.entered_at[sym] = scored
                closes = self.closes.get(sym)
                if closes:
                    self.peak[sym] = closes[-1]
            else:
                self.entered_at.pop(sym, None)
                self.peak.pop(sym, None)
        if state.warming_up:
            return []

        symbols = sorted(state.symbols)
        scores = {s: self._score(s) for s in symbols}
        vols = {s: self._vol(self.closes.get(s, [])) for s in symbols}
        ranked = sorted((s for s in symbols if scores[s] is not None),
                        key=lambda s: (-scores[s], s))

        # Breadth: share of names with positive 5h momentum.
        breadth_pool = [s for s in symbols
                        if self._ret(self.closes.get(s, []), 5) is not None]
        if breadth_pool:
            breadth = sum(1 for s in breadth_pool
                          if self._ret(self.closes[s], 5) > 0) / len(breadth_pool)
        else:
            breadth = 0.5
        gross_target = BREADTH_TIERS[-1][1]
        for floor, target in BREADTH_TIERS:
            if breadth >= floor:
                gross_target = target
                break

        # Drawdown brake: if equity is already well off its peak, the
        # regime is hurting this book; scale gross down until it recovers
        # rather than averaging into the same tape at full size.
        self.peak_equity = max(self.peak_equity, state.equity)
        if self.peak_equity > 0:
            drawdown = 1.0 - state.equity / self.peak_equity
            for dd_floor, scale in DD_BRAKE:
                if drawdown >= dd_floor:
                    gross_target *= scale
                    break

        # Entry threshold: firm early, relaxed late only if the trade
        # count is behind the guardrail pace, firmer again for brand-new
        # entries in the last bars (too little time to earn costs back).
        threshold = ENTRY_THRESHOLD
        behind = self.trades < MIN_TRADES
        if behind and scored >= 48:
            threshold *= 0.55
        if behind and scored >= 60:
            threshold *= 0.60
        if scored >= 62 and not behind:
            threshold *= 1.6
        exit_line = EXIT_LINE
        if behind and scored >= 60:
            exit_line = -0.0040  # hold on; churn only burns fees now

        orders = []
        selling = set()

        # --- exits first -------------------------------------------------
        for sym in sorted(state.positions):
            holding = state.positions[sym]
            value = state.value(sym, holding.qty)
            if value <= 0 or holding.cost <= 0:
                continue
            gain = value / holding.cost - 1.0
            closes = self.closes.get(sym, [])
            if closes:
                self.peak[sym] = max(self.peak.get(sym, closes[-1]), closes[-1])
            peak = self.peak.get(sym)
            peak_gain = (peak / closes[-1] - 1.0) if peak and closes else 0.0
            held = scored - self.entered_at.get(sym, scored)
            score = scores.get(sym)
            r2 = self._ret(closes, 3) or 0.0

            hard_stop = -min(HARD_STOP[2], max(HARD_STOP[0], HARD_STOP[1] * vols[sym]))
            trail_width = max(TRAIL[0], TRAIL[1] * vols[sym])
            reason = None
            if gain <= hard_stop:
                reason = "stop"
            elif peak_gain >= trail_width and gain > 0.004:
                reason = "trail"
            elif score is not None and score < -0.0035 and r2 < 0 and held >= MIN_HOLDS[0]:
                reason = "flip"
            elif held >= 36 and gain < 0.003:
                reason = "stale"
            elif (score is not None and score < exit_line and held >= MIN_HOLDS[1]
                    and sym not in ranked[:MAX_NAMES]):
                reason = "fade"
            if reason:
                orders.append({"side": "sell", "symbol": sym, "qty": holding.qty,
                               "max_slippage_bps": EXIT_SLIP_BPS})
                selling.add(sym)
                self.cooldown[sym] = scored + (COOLDOWNS[0] if reason == "stop" else COOLDOWNS[1])

        # --- entries -----------------------------------------------------
        # No fresh entry so late that it cannot earn its costs back,
        # unless the trade-count guardrail still needs fills.
        if scored >= WINDOW_BARS - 3 and not behind:
            return orders
        held_names = [s for s in state.positions if s not in selling]
        slots = max(0, MAX_NAMES - len(held_names))

        # Cadence: hourly score noise is not information; only open fresh
        # positions on a 2-bar rhythm (stops above still act every bar).
        # The guardrail rescue below may still act off-cadence late on.
        on_cadence = ENTRY_CADENCE <= 1 or scored % ENTRY_CADENCE == 1
        candidates = []
        for sym in ranked if slots > 0 else []:
            if sym in state.positions or sym in selling:
                continue
            if scored < self.cooldown.get(sym, -1) and scores[sym] < 2.0 * threshold:
                continue
            if on_cadence and scores[sym] > threshold:
                candidates.append(sym)
            if len(candidates) >= slots:
                break
        # Guardrail rescue: very late and still short of trades, take the
        # strongest name even on a merely non-negative score.
        if not candidates and behind and scored >= 62:
            for sym in ranked:
                if sym not in state.positions and sym not in selling \
                        and scores[sym] > -0.001:
                    candidates = [sym]
                    break
        if not candidates:
            return orders

        # Size: split the gross target across held + new names, tilted by
        # score, capped per name, funded only from cash on hand (sell
        # proceeds from this same reply cannot fund buys).
        names = held_names + candidates
        per_name = gross_target / max(1, len(names))
        # Per-name cap grows with breadth: concentrate only when the whole
        # complex confirms, stay diversified when a lone name is moving.
        name_cap = min(MAX_WEIGHT, PER_NAME_CAP[0] + PER_NAME_CAP[1] * breadth)
        cash_budget = max(0, state.cash - int(CASH_RESERVE * state.equity))
        buys = candidates
        score_sum = sum(max(scores[s], 0.0) for s in buys) or 1.0
        for sym in buys:
            tilt = 0.75 + 0.5 * (max(scores[sym], 0.0) / score_sum)
            target = int(min(name_cap, per_name * tilt) * state.equity)
            spend = min(target, cash_budget, state.weight_room(sym))
            if spend <= 0:
                continue
            impact = state.impact_bps(sym, spend)
            if impact is not None and impact > MAX_IMPACT_BPS:
                continue
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": spend,
                           "max_slippage_bps": ENTRY_SLIP_BPS})
            cash_budget -= spend

        cap = state.hello["caps"]["max_orders_per_bar"]
        return orders[:cap]


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
