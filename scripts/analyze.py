#!/usr/bin/env python3
"""
Market analyzer for crypto USDT perpetual scalping (read-only, no orders).

Fetches public candles + derivatives data and computes, per timeframe:
EMA20/50/200, RSI14, ATR14, MACD(12,26,9), volume ratio, session VWAP,
swing points, trend label, last BOS/CHoCH, recent liquidity sweeps,
unmitigated FVGs near price, equal highs/lows, dealing-range position.

Sources (Binance public API is often geo-blocked from cloud sandboxes):
  okx       -> ETH-USDT-SWAP (USDT-margined perp, closest Binance proxy)
  cryptocom -> ETHUSD-PERP
  auto      -> try okx, then cryptocom

Usage:
  python3 analyze.py --symbol ETHUSDT [--source auto] [--out analysis.json]
  python3 analyze.py --symbol ETHUSDT --from-file candles.json   # offline

Output: compact JSON (also printed). Only COMPLETED candles are used for
indicators/structure; the forming candle is reported separately.
"""
import argparse
import json
import sys
import time
import urllib.request

TFS = ["4h", "1h", "15m", "5m"]
TF_SEC = {"4h": 14400, "1h": 3600, "15m": 900, "5m": 300}
OKX_BAR = {"4h": "4H", "1h": "1H", "15m": "15m", "5m": "5m"}
UA = {"User-Agent": "Mozilla/5.0 (analysis-script)"}


# ---------------------------------------------------------------- fetching
def http_json(url, timeout=12):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def base_of(symbol):
    s = symbol.upper().replace("/", "").replace("-", "")
    for q in ("USDT", "USDC", "USD"):
        if s.endswith(q):
            return s[: -len(q)]
    return s


def fetch_okx(symbol, limit):
    inst = f"{base_of(symbol)}-USDT-SWAP"
    out = {}
    for tf in TFS:
        d = http_json(f"https://www.okx.com/api/v5/market/candles?instId={inst}&bar={OKX_BAR[tf]}&limit={min(limit,300)}")
        if d.get("code") != "0" or not d.get("data"):
            raise RuntimeError(f"okx candles {tf}: {d.get('msg')}")
        rows = []
        for r in reversed(d["data"]):
            rows.append({"t": int(r[0]) // 1000, "o": float(r[1]), "h": float(r[2]), "l": float(r[3]),
                         "c": float(r[4]), "v": float(r[7] or 0) if len(r) > 7 else float(r[5]),
                         "closed": (r[8] == "1") if len(r) > 8 else None})
        out[tf] = rows
    deriv = {}
    try:
        f = http_json(f"https://www.okx.com/api/v5/public/funding-rate?instId={inst}")["data"][0]
        deriv["funding_rate"] = float(f["fundingRate"])
        deriv["next_funding_utc"] = time.strftime("%H:%M", time.gmtime(int(f["fundingTime"]) // 1000))
    except Exception:
        pass
    try:
        oi = http_json(f"https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId={inst}")["data"][0]
        deriv["oi_usd"] = round(float(oi["oiUsd"]))
    except Exception:
        pass
    try:
        oih = http_json(f"https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-volume?ccy={base_of(symbol)}&period=1H")["data"]
        if len(oih) >= 5:
            now_oi, prev_oi = float(oih[0][1]), float(oih[4][1])
            deriv["oi_change_4h_pct"] = round((now_oi / prev_oi - 1) * 100, 2) if prev_oi else None
    except Exception:
        pass
    try:
        ls = http_json(f"https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy={base_of(symbol)}&period=1H")["data"]
        deriv["long_short_account_ratio"] = float(ls[0][1])
    except Exception:
        pass
    try:
        tk = http_json(f"https://www.okx.com/api/v5/market/ticker?instId={inst}")["data"][0]
        bid, ask, last = float(tk["bidPx"]), float(tk["askPx"]), float(tk["last"])
        deriv["last"] = last
        deriv["spread_pct"] = round((ask - bid) / last * 100, 4)
        deriv["high24h"], deriv["low24h"] = float(tk["high24h"]), float(tk["low24h"])
    except Exception:
        pass
    return {"source": f"OKX {inst}", "candles": out, "derivatives": deriv}


def fetch_cryptocom(symbol, limit):
    inst = f"{base_of(symbol)}USD-PERP"
    out = {}
    now = time.time()
    for tf in TFS:
        d = http_json(f"https://api.crypto.com/exchange/v1/public/get-candlestick?instrument_name={inst}&timeframe={tf}&count={min(limit,300)}")
        rows = []
        for r in sorted(d["result"]["data"], key=lambda x: x["t"]):
            t = int(r["t"]) // 1000
            rows.append({"t": t, "o": float(r["o"]), "h": float(r["h"]), "l": float(r["l"]),
                         "c": float(r["c"]), "v": float(r["v"]) * float(r["c"]),
                         "closed": t + TF_SEC[tf] <= now})
        out[tf] = rows
    deriv = {}
    try:
        tk = http_json(f"https://api.crypto.com/exchange/v1/public/get-tickers?instrument_name={inst}")["result"]["data"][0]
        last, bid, ask = float(tk["a"]), float(tk["b"]), float(tk["k"])
        deriv["last"] = last
        deriv["spread_pct"] = round((ask - bid) / last * 100, 4)
    except Exception:
        pass
    try:
        fr = http_json(f"https://api.crypto.com/exchange/v1/public/get-valuations?instrument_name={inst}&valuation_type=estimated_funding_rate&count=1")
        deriv["funding_rate_hourly"] = float(fr["result"]["data"][0]["v"])
    except Exception:
        pass
    return {"source": f"Crypto.com {inst}", "candles": out, "derivatives": deriv}


# -------------------------------------------------------------- indicators
def ema_series(vals, n):
    if len(vals) < n:
        return None
    k = 2 / (n + 1)
    e = sum(vals[:n]) / n
    out = [None] * (n - 1) + [e]
    for v in vals[n:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def atr(c, n=14):
    if len(c) < n + 1:
        return None
    trs = [max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]), abs(c[i]["l"] - c[i - 1]["c"]))
           for i in range(1, len(c))]
    a = sum(trs[:n]) / n
    for t in trs[n:]:
        a = (a * (n - 1) + t) / n
    return a


def macd_hist(closes):
    e12, e26 = ema_series(closes, 12), ema_series(closes, 26)
    if not e12 or not e26:
        return None, None
    line = [a - b for a, b in zip(e12[25:], e26[25:])]
    sig = ema_series(line, 9)
    if not sig:
        return None, None
    return line[-1] - sig[-1], line[-2] - sig[-2]


def session_vwap(c):
    if not c:
        return None
    day0 = c[-1]["t"] - (c[-1]["t"] % 86400)
    pv = vv = 0.0
    for k in c:
        if k["t"] >= day0:
            tp = (k["h"] + k["l"] + k["c"]) / 3
            pv += tp * k["v"]
            vv += k["v"]
    return pv / vv if vv else None


# ---------------------------------------------------------------- structure
def swings(c, left=2, right=2):
    hs, ls = [], []
    for i in range(left, len(c) - right):
        win = c[i - left:i + right + 1]
        if c[i]["h"] == max(k["h"] for k in win):
            hs.append((i, c[i]["h"]))
        if c[i]["l"] == min(k["l"] for k in win):
            ls.append((i, c[i]["l"]))
    return hs, ls


def trend_label(hs, ls):
    if len(hs) < 2 or len(ls) < 2:
        return "unknown"
    hh, hl = hs[-1][1] > hs[-2][1], ls[-1][1] > ls[-2][1]
    if hh and hl:
        return "up (HH/HL)"
    if not hh and not hl:
        return "down (LH/LL)"
    return "range/mixed"


def structure_events(c, hs, ls):
    """Walk candles; break of last confirmed swing by CLOSE = BOS/CHoCH."""
    events, last_dir = [], None
    hi_i = lo_i = 0
    sh = sl = None
    hs_map, ls_map = dict(hs), dict(ls)
    for i in range(len(c)):
        # a swing at index j is confirmed 2 bars later
        j = i - 2
        if j in hs_map:
            sh = (j, hs_map[j])
        if j in ls_map:
            sl = (j, ls_map[j])
        if sh and c[i]["c"] > sh[1] and sh[0] != hi_i:
            kind = "CHoCH" if last_dir == "bear" else "BOS"
            events.append({"type": f"bull {kind}", "level": sh[1], "t": c[i]["t"]})
            last_dir, hi_i = "bull", sh[0]
        if sl and c[i]["c"] < sl[1] and sl[0] != lo_i:
            kind = "CHoCH" if last_dir == "bull" else "BOS"
            events.append({"type": f"bear {kind}", "level": sl[1], "t": c[i]["t"]})
            last_dir, lo_i = "bear", sl[0]
    return events


def sweeps(c, hs, ls, lookback=12):
    out = []
    start = max(0, len(c) - lookback)
    for i in range(start, len(c)):
        for j, lvl in hs:
            if j >= i - 2:
                continue
            untouched = max(k["h"] for k in c[j + 1:i]) <= lvl
            if untouched and c[i]["h"] > lvl and c[i]["c"] < lvl:
                out.append({"type": "sweep high (bearish)", "level": lvl, "t": c[i]["t"]})
        for j, lvl in ls:
            if j >= i - 2:
                continue
            untouched = min(k["l"] for k in c[j + 1:i]) >= lvl
            if untouched and c[i]["l"] < lvl and c[i]["c"] > lvl:
                out.append({"type": "sweep low (bullish)", "level": lvl, "t": c[i]["t"]})
    return out[-3:]


def fvgs(c, price, lookback=80):
    out = []
    start = max(2, len(c) - lookback)
    for i in range(start, len(c)):
        a, b = c[i - 2], c[i]
        if a["h"] < b["l"]:
            lo, hi, kind = a["h"], b["l"], "bull"
        elif a["l"] > b["h"]:
            lo, hi, kind = b["h"], a["l"], "bear"
        else:
            continue
        later = c[i + 1:]
        if kind == "bull":
            deepest = min([k["l"] for k in later], default=hi)
            if deepest <= lo:
                continue
            status = "partial" if deepest < hi else "unfilled"
        else:
            deepest = max([k["h"] for k in later], default=lo)
            if deepest >= hi:
                continue
            status = "partial" if deepest > lo else "unfilled"
        out.append({"kind": kind, "low": round(lo, 6), "high": round(hi, 6), "status": status,
                    "dist_pct": round((((lo + hi) / 2) / price - 1) * 100, 2)})
    out.sort(key=lambda x: abs(x["dist_pct"]))
    return out[:4]


def equal_levels(pts, tol):
    eq = []
    for a in range(len(pts)):
        for b in range(a + 1, len(pts)):
            if abs(pts[a][1] - pts[b][1]) <= tol:
                eq.append(round((pts[a][1] + pts[b][1]) / 2, 6))
    return sorted(set(eq))[-3:]


def r(x, nd=4):
    return None if x is None else round(x, nd)


def analyze_tf(rows, tf):
    closed = [k for k in rows if k.get("closed") is not False]
    forming = rows[-1] if rows and rows[-1].get("closed") is False else None
    c = closed
    if len(c) < 30:
        return {"error": f"not enough completed candles ({len(c)})"}
    closes = [k["c"] for k in c]
    price = closes[-1]
    e20, e50, e200 = ema_series(closes, 20), ema_series(closes, 50), ema_series(closes, 200)
    a = atr(c)
    mh, mh_prev = macd_hist(closes)
    vol_base = sum(k["v"] for k in c[-21:-1]) / 20
    hs, ls = swings(c)
    ev = structure_events(c, hs, ls)
    rng = c[-50:]
    rh, rl = max(k["h"] for k in rng), min(k["l"] for k in rng)
    res = {
        "candles_used": len(c),
        "last_closed_t_utc": time.strftime("%m-%d %H:%M", time.gmtime(c[-1]["t"])),
        "close": price,
        "ema20": r(e20[-1] if e20 else None), "ema50": r(e50[-1] if e50 else None),
        "ema200": r(e200[-1] if e200 else None),
        "rsi14": r(rsi(closes), 1), "atr14": r(a), "atr_pct": r(a / price * 100 if a else None, 3),
        "macd_hist": r(mh), "macd_hist_rising": (mh > mh_prev) if mh is not None else None,
        "vol_ratio_vs20": r(c[-1]["v"] / vol_base if vol_base else None, 2),
        "trend": trend_label(hs, ls),
        "ema_stack": ("bull" if e50 and price > e20[-1] > e50[-1] else
                      "bear" if e50 and price < e20[-1] < e50[-1] else "mixed"),
        "swing_highs": [round(x[1], 6) for x in hs[-3:]],
        "swing_lows": [round(x[1], 6) for x in ls[-3:]],
        "last_structure": [dict(e, t=time.strftime("%m-%d %H:%M", time.gmtime(e["t"]))) for e in ev[-2:]],
        "recent_sweeps": [dict(s, t=time.strftime("%m-%d %H:%M", time.gmtime(s["t"]))) for s in sweeps(c, hs, ls)],
        "fvg_near": fvgs(c, price),
        "equal_highs": equal_levels(hs[-8:], (a or 0) * 0.15),
        "equal_lows": equal_levels(ls[-8:], (a or 0) * 0.15),
        "range50_high": rh, "range50_low": rl,
        "range50_pos_pct": r((price - rl) / (rh - rl) * 100 if rh > rl else None, 1),
        "last_candle_range_atr": r((c[-1]["h"] - c[-1]["l"]) / a if a else None, 2),
    }
    if tf in ("15m", "5m"):
        res["vwap_session_utc"] = r(session_vwap(c))
    if forming:
        res["forming"] = {"o": forming["o"], "h": forming["h"], "l": forming["l"], "c": forming["c"]}
    return res


# ---------------------------------------------------------------- v4 breakout context
def _atr_series(c, n=14):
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


def breakout_v4(rows_1h, rows_4h, rows_5m, look=24, recent=6, fill_hours=4):
    """Donchian-24 1H breakout in the direction of a strict 4H+1H trend (backtested v4 setup)."""
    c = [k for k in rows_1h if k.get("closed") is not False]
    q = [k for k in rows_4h if k.get("closed") is not False]
    if len(c) < 60 or len(q) < 60:
        return {"error": "not enough 1H/4H candles"}
    cl = [k["c"] for k in c]
    e20, e50 = ema_series(cl, 20), ema_series(cl, 50)
    q20, q50 = ema_series([k["c"] for k in q], 20), ema_series([k["c"] for k in q], 50)
    a = _atr_series(c)
    last = c[-1]["c"]
    qc = q[-1]["c"]
    h4 = "bull" if qc > q20[-1] > q50[-1] else "bear" if qc < q20[-1] < q50[-1] else "mixed"
    h1 = "bull" if (e20[-1] > e50[-1] and last > e50[-1]) else "bear" if (e20[-1] < e50[-1] and last < e50[-1]) else "mixed"
    trend = h4 if h4 == h1 else "mixed"
    now = time.time()
    after = rows_5m or []
    found = []
    for b in range(len(c) - recent, len(c)):
        prior = c[b - look:b]
        hi, lo = max(k["h"] for k in prior), min(k["l"] for k in prior)
        for d, lvl, ok in (("up", hi, c[b]["c"] > hi), ("down", lo, c[b]["c"] < lo)):
            if not ok:
                continue
            end = c[b]["t"] + 3600
            later = [k for k in after if k["t"] >= end] + [k for k in c[b + 1:]]
            retested = any((k["l"] <= lvl) if d == "up" else (k["h"] >= lvl) for k in later)
            found.append({"dir": d, "level": r(lvl, 8), "bar_close_utc": time.strftime("%m-%d %H:%M", time.gmtime(end)),
                          "bar_close_epoch": end, "bars_ago": len(c) - 1 - b, "atr1h": r(a[b], 8),
                          "retested": retested, "limit_expired": now > end + fill_hours * 3600})
    prior = c[-look:]
    return {"trend_4h": h4, "trend_1h": h1, "trend": trend, "atr1h": r(a[-1], 8), "last_close_1h": last,
            "donchian24_high": max(k["h"] for k in prior), "donchian24_low": min(k["l"] for k in prior),
            "breakouts": found}


def prior_day(rows_1h):
    if not rows_1h:
        return None
    day0 = rows_1h[-1]["t"] - rows_1h[-1]["t"] % 86400
    prev = [k for k in rows_1h if day0 - 86400 <= k["t"] < day0]
    today = [k for k in rows_1h if k["t"] >= day0]
    out = {}
    if prev:
        out["PDH"], out["PDL"] = max(k["h"] for k in prev), min(k["l"] for k in prev)
    if today:
        out["today_high"], out["today_low"] = max(k["h"] for k in today), min(k["l"] for k in today)
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", required=True)
    p.add_argument("--source", default="auto", choices=["auto", "okx", "cryptocom"])
    p.add_argument("--limit", type=int, default=300)
    p.add_argument("--from-file", help="JSON {source, candles:{tf:[{t,o,h,l,c,v,closed}]}}")
    p.add_argument("--out", default="analysis.json")
    a = p.parse_args()

    data, errors = None, []
    if a.from_file:
        data = json.load(open(a.from_file))
    else:
        order = ["okx", "cryptocom"] if a.source == "auto" else [a.source]
        for src in order:
            try:
                data = (fetch_okx if src == "okx" else fetch_cryptocom)(a.symbol, a.limit)
                break
            except Exception as e:
                errors.append(f"{src}: {e}")
    if not data:
        print(json.dumps({"error": "no data", "details": errors}))
        sys.exit(1)

    tfs = {tf: analyze_tf(data["candles"][tf], tf) for tf in TFS if tf in data["candles"]}
    price = data.get("derivatives", {}).get("last") or tfs.get("5m", {}).get("close")
    out = {
        "symbol": a.symbol.upper(),
        "source": data["source"] + " (proxy, not Binance)",
        "fetched_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "fetched_epoch": int(time.time()),
        "price": price,
        "levels": prior_day(data["candles"].get("1h", [])),
        "derivatives": data.get("derivatives", {}),
        "tf": tfs,
        "breakout_v4": breakout_v4(data["candles"].get("1h", []), data["candles"].get("4h", []),
                                   data["candles"].get("5m", [])),
        "fetch_errors": errors or None,
    }
    with open(a.out, "w") as f:
        json.dump(out, f, indent=1)
    print(json.dumps(out, separators=(",", ":")))


if __name__ == "__main__":
    main()
