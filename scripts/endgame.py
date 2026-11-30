"""End-of-game rule (game ends Tuesday 1 December 2026, 15:00 Paris = 14:00 UTC).

At the end, the score is money + stock x final price. Cash earns nothing and a
unit bought late has no time to come back, so during the last ENDGAME_TICKS:

fixed orders replace the signal, every tick:
- A: sell 100 units (until the stock is empty);
- B: buy 10 units;
- C: buy 100 units.
The stock and budget guards of algorithm.py still apply (never sell more than
held, never spend below the reserve).

The final-price forecast below is kept for the dashboard only.

Forecast model, per product with a cycle of period P (from signals.PRODUCT_CONFIG):
    price(t) = a + b*t + (c + d*t)*sin(2*pi*t/P) + (e + f*t)*cos(2*pi*t/P)
which is the expanded form of (level + drift*t) * (1 + amplitude*sin(...)).
Fitted by least squares in pure Python (the workflow only installs requests).
"""
import math
from datetime import datetime, timedelta, timezone

END_UTC = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)
ENDGAME_TICKS = 8       # endgame starts when this many ticks (or fewer) remain;
                        # < half a C cycle (12), so it never overrides a whole C swing.
                        # Backtest with x2 orders: 12 -> +79 EUR, 8 -> +184 EUR, 6 -> +52 EUR
TICK_UNCERTAINTY = 3    # +/- ticks around the estimated last tick
NEAR_PEAK = 0.97        # sell only if price >= 97 % of the best price still expected
                        # (buy only if price <= lowest expected / 0.97)
FULL_SELL_GAP = 0.05    # 5 % gap with the forecast final price -> 100 units
MIN_GAP = 0.01          # below +1 % expected gain, not worth selling
MIN_R2 = 0.90           # model must explain 90 % of the price variance
ENDGAME_ORDERS = {"A": -1.0, "B": 0.1, "C": 1.0}  # 1.0 = 100 units per tick
PACE_WINDOW_H = 72      # market pace measured over the last 72 hours
PERIODS = {"A": 48, "C": 24}


# ------------------------------------------------------------------ model fit
def _features(t, period):
    w = 2 * math.pi * t / period
    s, c = math.sin(w), math.cos(w)
    return [1.0, t, s, c, t * s, t * c]


def _solve(a, b):
    """Gaussian elimination with partial pivoting (small dense system)."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        m[col], m[piv] = m[piv], m[col]
        if abs(m[col][col]) < 1e-12:
            return None
        for r in range(col + 1, n):
            f = m[r][col] / m[col][col]
            for k in range(col, n + 1):
                m[r][k] -= f * m[col][k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (m[r][n] - sum(m[r][k] * x[k] for k in range(r + 1, n))) / m[r][r]
    return x


def fit_model(ticks, prices, period):
    """Least-squares fit; returns (coefficients, R^2) or (None, 0)."""
    k = 6
    xtx = [[0.0] * k for _ in range(k)]
    xty = [0.0] * k
    for t, y in zip(ticks, prices):
        f = _features(t, period)
        for i in range(k):
            xty[i] += f[i] * y
            for j in range(k):
                xtx[i][j] += f[i] * f[j]
    coef = _solve(xtx, xty)
    if coef is None:
        return None, 0.0
    mean = sum(prices) / len(prices)
    ss_tot = sum((y - mean) ** 2 for y in prices)
    ss_res = sum((y - predict(coef, t, period)) ** 2 for t, y in zip(ticks, prices))
    return coef, (1 - ss_res / ss_tot) if ss_tot else 0.0


def predict(coef, t, period):
    return sum(c * f for c, f in zip(coef, _features(t, period)))


# ----------------------------------------------------------- remaining ticks
def estimate_remaining_ticks(timestamps, now=None, end=END_UTC):
    """Ticks left before the end, from the market's pace over the last 72 hours
    (the pace speeds up and slows down; the backtest shows that under-estimating
    the remaining ticks costs more than over-estimating them, so we use the
    recent pace rather than a long median).
    Returns (remaining_ticks, hours_per_tick, hours_left)."""
    now = now or datetime.now(timezone.utc)
    ts = [datetime.fromisoformat(x.replace("Z", "+00:00")) for x in timestamps]
    recent = [x for x in ts if x > ts[-1] - timedelta(hours=PACE_WINDOW_H)]
    if len(recent) >= 4:
        gap = (recent[-1] - recent[0]).total_seconds() / 3600 / (len(recent) - 1)
    else:  # too few recent ticks: median gap of the last 48
        gaps = sorted((b - a).total_seconds() / 3600 for a, b in zip(ts[-49:], ts[-48:]))
        gap = gaps[len(gaps) // 2] if gaps else 1.0
    hours_left = max(0.0, (end - now).total_seconds() / 3600)
    return hours_left / gap if gap > 0 else 0.0, gap, hours_left


# --------------------------------------------------------------- the rule
def forecast(product, ticks, prices, remaining):
    """Final-price forecast for one product, or None if no reliable model."""
    period = PERIODS.get(product)
    if period is None or len(prices) < 2 * period:
        return None
    coef, r2 = fit_model(ticks, prices, period)
    if coef is None or r2 < MIN_R2:
        return None
    t_now = ticks[-1]
    t_end = t_now + max(1, round(remaining))
    window = range(t_end - TICK_UNCERTAINTY, t_end + TICK_UNCERTAINTY + 1)
    final = sum(predict(coef, t, period) for t in window) / len(window)
    future = [predict(coef, t, period) for t in range(t_now + 1, t_end + TICK_UNCERTAINTY + 1)]
    return {"final": final, "best_ahead": max(future) if future else final,
            "worst_ahead": min(future) if future else final, "r2": r2, "t_end": t_end}


def endgame_order(product, ticks, prices, base_order, remaining, fc=None):
    """Return (order, phase, reason). Outside the endgame: base order unchanged."""
    if remaining > ENDGAME_TICKS:
        return base_order, "normal", None
    order = ENDGAME_ORDERS.get(product, 0.0)
    side = "vente" if order < 0 else "achat"
    return order, "fin", (f"fin de partie (~{remaining:.0f} ticks restants) : "
                          f"ordre fixe → {side} {abs(order) * 100:.0f} u. par tick")
