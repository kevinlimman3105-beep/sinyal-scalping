#!/usr/bin/env python3
"""
Scalp v1 signal (PAPER): 5M Donchian-36 breakout in the direction of the 15M, 1H and 4H trend,
only on a volume spike and a trending 1H market, entered with a LIMIT on the retest.

Backtest (scalp_backtest.py, Binance USD-M 5M data Jun 2025-Nov 2026, 15 majors,
train Jun 2025-Jun 2026 / validation Jul-Nov 2026, fees + slippage included):
  about -0.02R per trade (train) / -0.01R (validation), win rate ~33%, median hold ~20 min;
  portfolio at 0.5% risk, max 1 position: about -25% in 18 months (max drawdown about -31%).
  This was the BEST of ~130 scalping variants tested; none was positive on both periods.
  So the edge is about zero or slightly negative: signals are for paper trading (forward test).

Rules (all 5 filters must pass):
  1. 4H trend   close > EMA20 > EMA50 (short: mirror)
  2. 1H trend   EMA20 > EMA50 and close > EMA50
  3. 15M trend  EMA20 > EMA50 and close > EMA50
  4. ADX14(1H) >= 25
  5. a CLOSED 5M candle beyond the high/low of the previous 36 5M candles (3 hours),
     with volume >= 2x the average of the previous 20 candles
  entry  LIMIT at the broken level, valid 15 minutes after the breakout candle closed
  stop   3.0 x ATR14(5M) from the entry
  exit   trailing stop 2.0 x ATR14(5M) from the best price (Binance Trailing Stop) + time stop 2 hours
  risk   0.5% of equity, round-trip costs <= 20% of the stop distance, max 1 open scalp

  python3 scalp_signal.py --symbol SOLUSDT --equity 50 --fx 16600
Read-only; never places orders.
"""
import argparse
import json
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze  # noqa: E402

LOOK, RVOL_MIN, ADX_MIN = 36, 2.0, 25
K_STOP, K_TRAIL, FILL_MIN, TIME_STOP_MIN = 3.0, 2.0, 15, 120
TF_SEC = {"4h": 14400, "1h": 3600, "15m": 900, "5m": 300}
WIB = 7 * 3600
MIN_NOTIONAL = {"BTC": 100, "ETH": 20}   # Binance USD-M; most other coins 5 USDT. Verify in the order panel.


def wib(ts, fmt="%d %b %H:%M WIB"):
    return time.strftime(fmt, time.gmtime(ts + WIB))


def ema(vals, n):
    out, k, e = [None] * len(vals), 2 / (n + 1), None
    for i, v in enumerate(vals):
        if i == n - 1:
            e = sum(vals[:n]) / n
        elif i >= n:
            e = v * k + e * (1 - k)
        out[i] = e
    return out


def atr(c, n=14):
    out, a = [None] * len(c), None
    trs = [c[0]["h"] - c[0]["l"]] + [max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]),
                                         abs(c[i]["l"] - c[i - 1]["c"])) for i in range(1, len(c))]
    for i, tr in enumerate(trs):
        if i == n:
            a = sum(trs[1:n + 1]) / n
        elif i > n:
            a = (a * (n - 1) + tr) / n
        out[i] = a
    return out


def adx(c, n=14):
    if len(c) < 3 * n:
        return None
    tr, pdm, mdm = [], [], []
    for i in range(1, len(c)):
        up, dn = c[i]["h"] - c[i - 1]["h"], c[i - 1]["l"] - c[i]["l"]
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]), abs(c[i]["l"] - c[i - 1]["c"])))
    s_tr, s_p, s_m = sum(tr[:n]), sum(pdm[:n]), sum(mdm[:n])
    dxs, a = [], None
    for i in range(n, len(tr)):
        s_tr, s_p, s_m = s_tr - s_tr / n + tr[i], s_p - s_p / n + pdm[i], s_m - s_m / n + mdm[i]
        pdi, mdi = (100 * s_p / s_tr, 100 * s_m / s_tr) if s_tr else (0, 0)
        dxs.append(100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0)
        if len(dxs) == n:
            a = sum(dxs) / n
        elif len(dxs) > n:
            a = (a * (n - 1) + dxs[-1]) / n
    return a


def closed(rows, tf, now):
    return [r for r in rows if r.get("closed") is True or (r.get("closed") is None and r["t"] + TF_SEC[tf] <= now)]


def trend(rows, strict):
    cl = [r["c"] for r in rows]
    e20, e50 = ema(cl, 20)[-1], ema(cl, 50)[-1]
    c = cl[-1]
    if e20 is None or e50 is None:
        return "?"
    if strict:
        return "up" if c > e20 > e50 else "down" if c < e20 < e50 else "flat"
    return "up" if e20 > e50 and c > e50 else "down" if e20 < e50 and c < e50 else "flat"


def dec_of(x):
    s = f"{x:.10f}".rstrip("0")
    return max(2, min(8, len(s.split(".")[1]) if "." in s else 2))


def qty_step(px):
    return 0.001 if px >= 1000 else 0.01 if px >= 10 else 0.1 if px >= 1 else 1.0


def evaluate(symbol, data, now, equity=None, risk=0.005, leverage=10, fx=None,
             fee_in=0.0002, fee_out=0.0005, slip=0.0002):
    C = {tf: closed(data["candles"][tf], tf, now) for tf in TF_SEC}
    c5 = C["5m"]
    out = {"symbol": symbol, "source": data["source"] + " (proxy, bukan Binance)", "data_wib": wib(now),
           "setup": "Scalp v1: breakout 5M searah tren 15M/1H/4H (PAPER)", "mode": "PAPER"}
    if len(c5) < 80 or len(C["1h"]) < 60 or len(C["4h"]) < 55 or len(C["15m"]) < 55:
        out.update(status="NO TRADE", reason="data candle tidak cukup")
        return out
    if now - (c5[-1]["t"] + 300) > 600:
        out.update(status="NO TRADE", reason="data 5M basi")
        return out
    t4, t1, t15 = trend(C["4h"], True), trend(C["1h"], False), trend(C["15m"], False)
    a1h = adx(C["1h"])
    out["filters"] = {"trend_4h": t4, "trend_1h": t1, "trend_15m": t15, "adx_1h": round(a1h or 0, 1)}
    if not (t4 == t1 == t15 and t4 in ("up", "down")):
        out.update(status="NO TRADE", filters_passed=sum(x in ("up", "down") for x in (t4, t1, t15)),
                   reason=f"tren tidak searah (4H {t4}, 1H {t1}, 15M {t15})")
        return out
    short = t4 == "down"
    out["direction"] = "SHORT" if short else "LONG"
    at5 = atr(c5)
    n = len(c5)
    passed = 3 + (1 if (a1h or 0) >= ADX_MIN else 0)
    # breakout candles still inside the 15-minute limit window
    live, gone = None, False
    for b in range(n - 1, n - 1 - LOOK, -1):
        bar = c5[b]
        if bar["t"] + 300 + FILL_MIN * 60 < now:
            break
        prev = c5[b - LOOK:b]
        lvl = min(r["l"] for r in prev) if short else max(r["h"] for r in prev)
        if not ((bar["c"] < lvl) if short else (bar["c"] > lvl)):
            continue
        vols = [r["v"] for r in c5[b - 20:b]]
        rvol = bar["v"] / (sum(vols) / len(vols)) if sum(vols) else 0
        if rvol < RVOL_MIN:
            continue
        touched = any((r["h"] >= lvl) if short else (r["l"] <= lvl) for r in c5[b + 1:])
        if touched:
            gone = True
            continue
        live = {"i": b, "level": lvl, "atr": at5[b], "rvol": rvol, "close_epoch": bar["t"] + 300}
        break
    prev = c5[n - LOOK:n]
    watch = min(r["l"] for r in prev) if short else max(r["h"] for r in prev)
    if (a1h or 0) < ADX_MIN or not live:
        out.update(status="WAIT", filters_passed=passed, watch_level=round(watch, dec_of(watch)),
                   trigger=f"candle 5M close {'di bawah' if short else 'di atas'} {round(watch, dec_of(watch))} "
                           f"dengan volume ≥2x, lalu limit di level itu",
                   reason=(f"ADX 1H {a1h:.0f} < {ADX_MIN} (pasar belum trending)" if (a1h or 0) < ADX_MIN else
                           "breakout terakhir sudah di-retest" if gone else "belum ada breakout 5M bervolume"))
        return out
    passed += 1
    entry, d = live["level"], K_STOP * live["atr"]
    dp = dec_of(entry)
    sl = entry + d if short else entry - d
    cost_px = entry * (fee_in + fee_out + 2 * slip)
    hard = []
    if cost_px / d > 0.2:
        hard.append(f"biaya {cost_px / d * 100:.0f}% dari jarak SL (>20%)")
    trail_abs = K_TRAIL * live["atr"]
    cb = trail_abs / entry * 100
    out.update(status="NO TRADE" if hard else "READY", hard_fail=hard, filters_passed=passed,
               entry_limit=round(entry, dp), stop_loss=round(sl, dp),
               trailing={"callback_pct": round(max(cb, 0.1), 2), "abs": trail_abs,
                         "note": "callback < 0,1%: Binance pakai 0,1%" if cb < 0.1 else None},
               atr5m=live["atr"], rvol=round(live["rvol"], 1),
               breakout_close_epoch=live["close_epoch"], breakout_candle_wib=wib(live["close_epoch"]),
               limit_valid_until_epoch=live["close_epoch"] + FILL_MIN * 60,
               limit_valid_until=wib(live["close_epoch"] + FILL_MIN * 60, "%H:%M WIB"),
               time_stop=f"tutup {TIME_STOP_MIN // 60} jam setelah terisi bila masih terbuka",
               reason=f"breakout 5M volume {live['rvol']:.1f}x, ADX 1H {a1h:.0f}, tren 4H/1H/15M searah")
    if equity:
        budget = equity * risk
        step = qty_step(entry)
        qty = math.floor(budget / (d + cost_px) / step + 1e-9) * step
        notional = qty * entry
        size = {"risk_budget_usdt": round(budget, 2), "qty": round(qty, 6), "notional_usdt": round(notional, 2),
                "margin_usdt": round(notional / leverage, 2), "leverage": leverage,
                "fee_usdt": round(qty * cost_px, 3)}
        if fx:
            size["risk_idr"] = round(budget * fx)
        mn = MIN_NOTIONAL.get(analyze.base_of(symbol), 5)
        if notional < mn:
            out["status"] = "NO TRADE"
            out["hard_fail"].append(f"posisi {notional:.1f} USDT di bawah min notional Binance {mn} USDT")
        if notional / leverage > equity * 0.5:
            out["status"] = "NO TRADE"
            out["hard_fail"].append("margin > 50% equity, naikkan leverage atau skip")
        out["size"] = size
    return out


def fetch(symbol):
    errors = []
    for fn in (analyze.fetch_okx, analyze.fetch_cryptocom):
        try:
            return fn(symbol, 300)
        except Exception as e:
            errors.append(str(e))
    raise RuntimeError("; ".join(errors))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", required=True)
    p.add_argument("--from-file", help="JSON {source, candles:{tf:[{t,o,h,l,c,v,closed}]}}")
    p.add_argument("--equity", type=float)
    p.add_argument("--risk", type=float, default=0.005)
    p.add_argument("--leverage", type=float, default=10)
    p.add_argument("--fx", type=float)
    a = p.parse_args()
    sym = a.symbol.upper()
    try:
        data = json.load(open(a.from_file)) if a.from_file else fetch(sym)
    except Exception as e:
        print(json.dumps({"symbol": sym, "status": "NO TRADE", "reason": f"data tidak tersedia: {e}"}))
        return
    print(json.dumps(evaluate(sym, data, time.time(), a.equity, a.risk, a.leverage, a.fx), ensure_ascii=False))


if __name__ == "__main__":
    main()
