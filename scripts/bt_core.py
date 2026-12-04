#!/usr/bin/env python3
"""
Backtest for this skill on Binance USD-M futures history (data.binance.vision; downloads itself).
Change a rule only if it beats the current one on BOTH the train and validation periods,
after costs, and its neighbouring parameter values agree.

  python3 -I scripts/backtest.py --start 2025-06 --end 2026-11 --split 2026-07-01 --data bt_data

Strategies:
  breakout_v4  (current) 1H Donchian-24 breakout with strict 4H+1H trend, limit on retest,
               SL 2xATR1H, trailing 3.5xATR1H, 72h time stop
  smc_v3       (retired) 1H FVG retest, 15M close trigger, sweep, limit at zone edge, TP 2R
Results are R multiples net of fees/slippage; ambiguous 5M bars count against the trade.
Last run (Jun 2025-Nov 2026, 15 majors): breakout_v4 train +0.06R / val +0.14R per trade;
smc_v3 train -0.06R / val -0.02R (best variant), -0.14R / -0.19R as shipped.
"""
import argparse
import calendar
import time
import urllib.request

import bisect
import csv
import glob
import io
import math
import os
import zipfile

DATA = "bt_data"


# ------------------------------------------------------------------ data
def load_5m(sym, data=DATA):
    rows = {}
    for z in sorted(glob.glob(os.path.join(data, f"{sym}-5m-*.zip"))):
        with zipfile.ZipFile(z) as zf:
            for name in zf.namelist():
                for r in csv.reader(io.StringIO(zf.read(name).decode())):
                    if r and r[0].isdigit():
                        t = int(r[0]) // 1000
                        rows[t] = (t, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
    return [rows[k] for k in sorted(rows)]


def load_funding(sym, data=DATA):
    out = []
    for z in sorted(glob.glob(os.path.join(data, f"{sym}-fundingRate-*.zip"))):
        with zipfile.ZipFile(z) as zf:
            for name in zf.namelist():
                for r in csv.reader(io.StringIO(zf.read(name).decode())):
                    if r and r[0].isdigit():
                        out.append((int(r[0]) // 1000, float(r[2])))
    out.sort()
    return out


def aggregate(c5, minutes):
    sec, out, cur = minutes * 60, [], None
    for t, o, h, l, c, v in c5:
        b = t - t % sec
        if cur and cur[0] == b:
            cur = (b, cur[1], max(cur[2], h), min(cur[3], l), c, cur[5] + v)
        else:
            if cur:
                out.append(cur)
            cur = (b, o, h, l, c, v)
    if cur:
        out.append(cur)
    return out


# ------------------------------------------------------------------ indicators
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
    trs = [c[0][2] - c[0][3]] + [max(c[i][2] - c[i][3], abs(c[i][2] - c[i - 1][4]), abs(c[i][3] - c[i - 1][4]))
                                 for i in range(1, len(c))]
    for i, tr in enumerate(trs):
        if i == n:
            a = sum(trs[1:n + 1]) / n
        elif i > n:
            a = (a * (n - 1) + tr) / n
        out[i] = a
    return out


def adx(c, n=14):
    out = [None] * len(c)
    if len(c) < 3 * n:
        return out
    tr, pdm, mdm = [], [], []
    for i in range(1, len(c)):
        up, dn = c[i][2] - c[i - 1][2], c[i - 1][3] - c[i][3]
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(c[i][2] - c[i][3], abs(c[i][2] - c[i - 1][4]), abs(c[i][3] - c[i - 1][4])))
    s_tr, s_p, s_m = sum(tr[:n]), sum(pdm[:n]), sum(mdm[:n])
    dxs, a = [], None
    for i in range(n, len(tr)):
        s_tr = s_tr - s_tr / n + tr[i]
        s_p = s_p - s_p / n + pdm[i]
        s_m = s_m - s_m / n + mdm[i]
        pdi, mdi = 100 * s_p / s_tr if s_tr else 0, 100 * s_m / s_tr if s_tr else 0
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0
        dxs.append(dx)
        if len(dxs) == n:
            a = sum(dxs) / n
        elif len(dxs) > n:
            a = (a * (n - 1) + dx) / n
        out[i + 1] = a
    return out


def pack(c):
    cl = [k[4] for k in c]
    return {"c": c, "t": [k[0] for k in c], "e20": ema(cl, 20), "e50": ema(cl, 50), "atr": atr(c), "adx": adx(c)}


def last_closed(P, sec, t_end):
    """index of last bar of pack P (bar length sec) fully closed at time t_end"""
    return bisect.bisect_right(P["t"], t_end - sec) - 1


def bias_at(P1h, P4h, t_end, short):
    j, k = last_closed(P1h, 3600, t_end), last_closed(P4h, 14400, t_end)
    if j < 60 or k < 60:
        return None
    e20, e50, c = P1h["e20"][j], P1h["e50"][j], P1h["c"][j][4]
    q20, q50, q = P4h["e20"][k], P4h["e50"][k], P4h["c"][k][4]
    h1 = (e20 < e50 and c < e50) if short else (e20 > e50 and c > e50)
    h4 = (q < q20 < q50) if short else (q > q20 > q50)
    h4_not_against = not ((q > q20 > q50) if short else (q < q20 < q50))
    return {"strict": h1 and h4, "loose": h1 and h4_not_against, "adx1h": P1h["adx"][j]}


# ------------------------------------------------------------------ setups
def build(sym):
    c5 = load_5m(sym)
    c15, c1h, c4h = aggregate(c5, 15), aggregate(c5, 60), aggregate(c5, 240)
    return {"sym": sym, "c5": c5, "t5": [k[0] for k in c5], "P15": pack(c15), "P1h": pack(c1h), "P4h": pack(c4h),
            "fund": load_funding(sym)}


def detect(D, tap_window=4, zone_age=80, ex="P15", zn="P1h"):
    """Walk exec-TF bars; zones = unfilled zone-TF FVGs; trigger = exec close back out of the zone."""
    P15, P1h = D[ex], D[zn]
    esec, zsec = {"P15": 900, "P1h": 3600, "P4h": 14400}[ex], {"P15": 900, "P1h": 3600, "P4h": 14400}[zn]
    c15, c1h = P15["c"], P1h["c"]
    zones = {"bear": [], "bull": []}
    seen1h = -1
    sw_hi, sw_lo = [], []
    armed = {"bear": None, "bull": None}
    events = []
    for i in range(2, len(c15)):
        t, o, h, l, c, v = c15[i]
        t_end = t + esec
        j1 = last_closed(P1h, zsec, t_end)
        while seen1h < j1:
            seen1h += 1
            j = seen1h
            if j >= 2:
                a, b = c1h[j - 2], c1h[j]
                if a[3] > b[2]:
                    zones["bear"].append({"lo": b[2], "hi": a[3], "j": j, "used": False})
                if a[2] < b[3]:
                    zones["bull"].append({"lo": a[2], "hi": b[3], "j": j, "used": False})
            hj, lj = c1h[j][2], c1h[j][3]
            zones["bear"] = [z for z in zones["bear"] if hj < z["hi"] and j - z["j"] <= zone_age]
            zones["bull"] = [z for z in zones["bull"] if lj > z["lo"] and j - z["j"] <= zone_age]
        k = i - 2
        if k >= 2:
            win = c15[k - 2:k + 3]
            if c15[k][2] == max(x[2] for x in win):
                sw_hi.append((k, c15[k][2]))
            if c15[k][3] == min(x[3] for x in win):
                sw_lo.append((k, c15[k][3]))
        a1h = P1h["atr"][j1] if j1 >= 20 else None
        if not a1h:
            continue
        for side in ("bear", "bull"):
            short = side == "bear"
            ar = armed[side]
            if ar is None:
                for z in zones[side]:
                    if z["used"]:
                        continue
                    touched = (h >= z["lo"] and o < z["lo"]) if short else (l <= z["hi"] and o > z["hi"])
                    if touched:
                        liq = [s[1] for s in (sw_hi if short else sw_lo) if s[0] < i]
                        ar = armed[side] = {"z": z, "i": i, "ext": h if short else l, "liq": liq}
                        z["used"] = True
                        break
            if ar is None:
                continue
            z = ar["z"]
            ar["ext"] = max(ar["ext"], h) if short else min(ar["ext"], l)
            too_far = (ar["ext"] > z["hi"] + a1h) if short else (ar["ext"] < z["lo"] - a1h)
            if too_far or i - ar["i"] >= tap_window:
                armed[side] = None
                continue
            if not ((c < z["lo"]) if short else (c > z["hi"])):
                continue
            armed[side] = None
            swept = any((x < ar["ext"]) if short else (x > ar["ext"]) for x in ar["liq"])
            e20q, a15 = P15["e20"][i], P15["atr"][i]
            chase = a15 and ((e20q - c) if short else (c - e20q)) > 2 * a15
            fi = bisect.bisect_right(D["fund"], (t_end, 9)) - 1
            events.append({"sym": D["sym"], "t": t_end, "short": short, "close": c, "zlo": z["lo"], "zhi": z["hi"],
                           "ext": ar["ext"], "a1h": a1h, "swept": swept, "chase": bool(chase),
                           "fund": D["fund"][fi][1] if fi >= 0 else 0.0, "hour": (t_end // 3600) % 24})
        # drop swings taken out by this bar (after the arming snapshot) and old ones
        sw_hi = [s for s in sw_hi if i - s[0] <= 16 and s[1] > h]
        sw_lo = [s for s in sw_lo if i - s[0] <= 16 and s[1] < l]
    return events


# ------------------------------------------------------------------ simulation
def simulate(D, ev, cfg):
    """Return trade dict or None (filtered / not filled)."""
    short, c5, t5 = ev["short"], D["c5"], D["t5"]
    sg = -1 if short else 1
    buf = cfg.get("buf", 0.3) * ev["a1h"]
    sl = ev["ext"] + buf if short else ev["ext"] - buf
    mode = cfg.get("entry", "limit_edge")
    if mode == "close":
        entry, cost = ev["close"], cfg.get("cost_mkt", 0.0014)
    elif mode == "limit_edge":
        entry, cost = (ev["zlo"] if short else ev["zhi"]), cfg.get("cost_lmt", 0.0009)
    else:  # limit_mid
        entry, cost = (ev["zlo"] + ev["zhi"]) / 2, cfg.get("cost_lmt", 0.0009)
    d = abs(entry - sl)
    if d <= 0 or (sl - entry) * sg > 0:
        return None
    cpx = entry * cost
    if cfg.get("gates", True):
        if d < 0.3 * ev["a1h"] or cpx / d > 0.2:
            return None
    unit = d + cpx
    tp_r = cfg.get("tp", 2.0)
    tp = entry + sg * (tp_r * unit + cpx)
    one_r = entry + sg * (1.0 * unit + cpx)
    i0 = bisect.bisect_left(t5, ev["t"])           # first 5m bar after trigger close
    n = len(c5)
    # ---- fill
    fill_i = None
    if mode == "close":
        fill_i = i0
        start = i0
    else:
        for x in range(i0, min(n, i0 + cfg.get("fill_bars", 12))):
            hx, lx = c5[x][2], c5[x][3]
            if (lx <= one_r) if short else (hx >= one_r):   # ran away without us
                return None
            if (hx >= entry) if short else (lx <= entry):
                fill_i = x
                break
        if fill_i is None:
            return None
        start = fill_i
        hx, lx = c5[fill_i][2], c5[fill_i][3]
        if (hx >= sl) if short else (lx <= sl):
            return {"t": ev["t"], "r": -1.0, "res": "sl", "exit_i": fill_i}
        start = fill_i + 1
    # ---- manage
    ex = cfg.get("exit", "fixed")
    hold = cfg.get("hold_bars", 96)
    stop, part, r_acc, size = sl, False, 0.0, 1.0
    for x in range(start, min(n, start + hold)):
        hx, lx = c5[x][2], c5[x][3]
        hit_sl = (hx >= stop) if short else (lx <= stop)
        if hit_sl:
            r_stop = ((stop - entry) * sg - cpx) / unit
            return {"t": ev["t"], "r": r_acc + size * r_stop, "res": "sl" if stop == sl else "be", "exit_i": x}
        if ex in ("be", "partial") and not part and ((lx <= one_r) if short else (hx >= one_r)):
            part = True
            if ex == "partial":
                r_acc += 0.5 * 1.0
                size = 0.5
            stop = entry + sg * cpx            # breakeven net of costs
            if (lx <= tp) if short else (hx >= tp):
                return {"t": ev["t"], "r": r_acc + size * tp_r, "res": "tp", "exit_i": x}
            continue
        if (lx <= tp) if short else (hx >= tp):
            return {"t": ev["t"], "r": r_acc + size * tp_r, "res": "tp", "exit_i": x}
    x = min(n - 1, start + hold - 1)
    px = c5[x][4]
    return {"t": ev["t"], "r": r_acc + size * (((px - entry) * sg - cpx) / unit), "res": "time", "exit_i": x}


def passes(ev, cfg, ctx):
    if ev["chase"]:
        return False
    if cfg.get("sweep", True) and not ev["swept"]:
        return False
    b = ctx["bias"]
    if b is None or not b[cfg.get("bias", "strict")]:
        return False
    if cfg.get("adx_min") and (b["adx1h"] or 0) < cfg["adx_min"]:
        return False
    if cfg.get("btc") and ctx.get("btc") is not None and not ctx["btc"]:
        return False
    fr = ev["fund"]
    if cfg.get("fund") == "not_crowded":       # skip when funding already leans our way hard
        if (ev["short"] and fr < -0.0001) or (not ev["short"] and fr > 0.0003):
            return False
    if cfg.get("fund") == "with_crowd":
        if (ev["short"] and fr > 0.0001) or (not ev["short"] and fr < 0):
            return False
    return True


def run_cfg(datasets, events, ctxs, cfg):
    trades = []
    for sym, evs in events.items():
        D = datasets[sym]
        busy = -1
        for ev, ctx in zip(evs, ctxs[sym]):
            if ev["t"] <= busy or not passes(ev, cfg, ctx):
                continue
            tr = simulate(D, ev, cfg)
            if tr is None:
                continue
            tr["sym"], tr["short"] = sym, ev["short"]
            trades.append(tr)
            busy = D["t5"][tr["exit_i"]]
    return trades


def stats(tr):
    n = len(tr)
    if not n:
        return {"n": 0}
    rs = [x["r"] for x in tr]
    m = sum(rs) / n
    sd = (sum((r - m) ** 2 for r in rs) / (n - 1)) ** 0.5 if n > 1 else 0
    gw, gl = sum(r for r in rs if r > 0), -sum(r for r in rs if r < 0)
    eq = pk = dd = 0.0
    for x in sorted(tr, key=lambda x: x["t"]):
        eq += x["r"]
        pk = max(pk, eq)
        dd = min(dd, eq - pk)
    return {"n": n, "win%": round(100 * sum(r > 0 for r in rs) / n, 1), "expR": round(m, 3),
            "t": round(m / (sd / math.sqrt(n)), 2) if sd else 0, "PF": round(gw / gl, 2) if gl else None,
            "dd": round(dd, 1), "totR": round(sum(rs), 1)}


# ------------------------------------------------------------------ breakout v4
def events_breakout(D, look=24):
    P1,P4=D["P1h"],D["P4h"]; c=P1["c"]; ev=[]
    for j in range(max(look,60), len(c)):
        t_end=c[j][0]+3600
        hi=max(x[2] for x in c[j-look:j]); lo=min(x[3] for x in c[j-look:j])
        cl=c[j][4]
        for short in (False,True):
            brk = cl<lo if short else cl>hi
            if not brk: continue
            b=bias_at(P1,P4,t_end,short)
            if not b or not b["strict"]: continue
            ev.append({"t":t_end,"short":short,"close":cl,"a1h":P1["atr"][j],"lvl":lo if short else hi,"adx":b["adx1h"]})
    return ev


def sim(D, ev, cfg):
    c5,t5=D["c5"],D["t5"]; sg=-1 if ev["short"] else 1
    a=ev["a1h"]; cost=cfg.get("cost",0.0014)
    if cfg["entry"]=="close":
        entry=ev["close"]; i0=bisect.bisect_left(t5,ev["t"]); start=i0
    else:  # retest limit at breakout level
        entry=ev["lvl"]; cost=cfg.get("cost_l",0.0009); i0=bisect.bisect_left(t5,ev["t"]); start=None
        for x in range(i0,min(len(c5),i0+cfg.get("fill",48))):
            if (c5[x][2]>=entry) if ev["short"] else (c5[x][3]<=entry): start=x; break
        if start is None: return None
    sl=entry - sg*cfg["k"]*a; d=cfg["k"]*a; cpx=entry*cost; unit=d+cpx
    if cpx/d>0.2: return None
    tp=entry+sg*(cfg["tp"]*unit+cpx) if cfg["tp"] else None
    stop=sl; best=entry
    for x in range(start, min(len(c5), start+cfg["hold"])):
        hx,lx=c5[x][2],c5[x][3]
        if (hx>=stop) if ev["short"] else (lx<=stop):
            return {"t":ev["t"],"r":((stop-entry)*sg-cpx)/unit,"exit_i":x}
        if tp and ((lx<=tp) if ev["short"] else (hx>=tp)):
            return {"t":ev["t"],"r":cfg["tp"],"exit_i":x}
        if cfg.get("trail"):
            best = min(best,lx) if ev["short"] else max(best,hx)
            ns = best + sg*-1*cfg["trail"]*a
            stop = min(stop,ns) if ev["short"] else max(stop,ns)
    x=min(len(c5)-1,start+cfg["hold"]-1); px=c5[x][4]
    return {"t":ev["t"],"r":((px-entry)*sg-cpx)/unit,"exit_i":x}


def run_breakout(datasets, cfg, look=24):
    trades = []
    for s, D in datasets.items():
        busy = -1
        for ev in events_breakout(D, look):
            if ev["t"] <= busy:
                continue
            r = sim(D, ev, cfg)
            if r is None:
                continue
            r["sym"] = s
            trades.append(r)
            busy = D["t5"][r["exit_i"]]
    return trades


def portfolio(trades, datasets, maxpos, risk=0.005):
    tr = sorted(trades, key=lambda x: x["t"])
    open_, taken = [], []
    for x in tr:
        end = datasets[x["sym"]]["t5"][x["exit_i"]]
        open_ = [e for e in open_ if e > x["t"]]
        if len(open_) >= maxpos:
            continue
        open_.append(end)
        taken.append((end, x["r"]))
    eq = pk = 1.0
    dd = 0.0
    for _, r in sorted(taken):
        eq *= 1 + risk * r
        pk = max(pk, eq)
        dd = min(dd, eq / pk - 1)
    return {"trades": len(taken), "return_pct": round(100 * (eq - 1), 1), "max_dd_pct": round(100 * dd, 1)}


def months_between(a, b):
    y, m = map(int, a.split("-"))
    y2, m2 = map(int, b.split("-"))
    out = []
    while (y, m) <= (y2, m2):
        out.append(f"{y}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def download(syms, months, data_dir):
    import os
    os.makedirs(data_dir, exist_ok=True)
    for s in syms:
        for m in months:
            for kind, name in (("klines/{s}/5m", "{s}-5m-{m}.zip"), ("fundingRate/{s}", "{s}-fundingRate-{m}.zip")):
                f = os.path.join(data_dir, name.format(s=s, m=m))
                if os.path.exists(f):
                    continue
                url = f"https://data.binance.vision/data/futures/um/monthly/{kind.format(s=s)}/{name.format(s=s, m=m)}"
                try:
                    urllib.request.urlretrieve(url, f)
                except Exception as e:
                    print(f"skip {s} {m}: {e}")


SYMS = "BTCUSDT ETHUSDT SOLUSDT XRPUSDT DOGEUSDT BNBUSDT ADAUSDT AVAXUSDT LINKUSDT LTCUSDT DOTUSDT TRXUSDT BCHUSDT NEARUSDT SUIUSDT"

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=SYMS.replace(" ", ","))
    ap.add_argument("--start", required=True, help="YYYY-MM")
    ap.add_argument("--end", required=True, help="YYYY-MM (last completed month)")
    ap.add_argument("--split", required=True, help="YYYY-MM-DD: train before, validation after")
    ap.add_argument("--data", default="bt_data")
    ap.add_argument("--strategy", default="breakout_v4,smc_v3")
    a = ap.parse_args()
    syms = a.symbols.split(",")
    download(syms, months_between(a.start, a.end), a.data)
    split = calendar.timegm(time.strptime(a.split, "%Y-%m-%d"))
    ds = {}
    for s in syms:
        c5 = load_5m(s, a.data)
        if len(c5) < 5000:
            print(f"skip {s}: not enough data")
            continue
        c15, c1h, c4h = aggregate(c5, 15), aggregate(c5, 60), aggregate(c5, 240)
        ds[s] = {"sym": s, "c5": c5, "t5": [k[0] for k in c5], "P15": pack(c15), "P1h": pack(c1h),
                 "P4h": pack(c4h), "fund": load_funding(s, a.data)}
    for strat in a.strategy.split(","):
        if strat == "breakout_v4":
            tr = run_breakout(ds, {"entry": "retest", "k": 2.0, "tp": None, "trail": 3.5, "hold": 864})
        else:
            evs = {s: detect(D) for s, D in ds.items()}
            ctx = {s: [{"bias": bias_at(ds[s]["P1h"], ds[s]["P4h"], e["t"], e["short"]), "btc": None}
                       for e in evs[s]] for s in evs}
            tr = run_cfg(ds, evs, ctx, {"entry": "limit_edge", "exit": "fixed", "tp": 2.0, "buf": 0.6})
        tn = [x for x in tr if x["t"] < split]
        va = [x for x in tr if x["t"] >= split]
        print(strat, "TRAIN", stats(tn))
        print(strat, "VAL  ", stats(va))
        print(strat, "per coin expR", {s: stats([x for x in tr if x["sym"] == s]).get("expR") for s in ds})
        for mp in (1, 2):
            print(strat, f"portfolio max {mp} posisi @0.5%:", portfolio(tr, ds, mp))
