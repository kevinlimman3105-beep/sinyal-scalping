#!/usr/bin/env python3
"""
Scalping backtest on Binance USD-M 5M history (data.binance.vision, downloads itself).
Costs: limit entry 0.09% round trip, market 0.14% (fees + slippage). Results in R per trade.

  python3 -I scripts/scalp_backtest.py --v1            # Scalp v1 only (current rules), ~3 min
  python3 -I scripts/scalp_backtest.py --grid          # full research grid (~130 variants)

Last run (Jun 2025-Nov 2026, 15 majors, split 2026-07-01):
  Scalp v1 (5M breakout L36, 15M/1H/4H trend, rvol>=2, ADX1H>=25, limit retest, SL 3xATR5, trail 2xATR5, 2h)
    train -0.024R (4,076 trades) / validation -0.005R (1,529 trades), median hold ~20 min.
  No variant (5M/15M breakouts, EMA pullbacks, TP 1.5-3R or trailing, volume/ADX/session filters)
  was positive on both periods. Change the live rules only if a variant beats v1 on BOTH periods
  after costs and its neighbouring parameters agree.
"""
import bisect, calendar, json, math, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bt_core as B

SPLIT = calendar.timegm(time.strptime("2026-07-01", "%Y-%m-%d"))
TFSEC = {"P5": 300, "P15": 900, "P1h": 3600, "P4h": 14400}


def trend(P, j, short, mode):
    e20, e50, c = P["e20"][j], P["e50"][j], P["c"][j][4]
    if e20 is None or e50 is None:
        return False
    if mode == "strict":
        return (c < e20 < e50) if short else (c > e20 > e50)
    return (e20 < e50 and c < e50) if short else (e20 > e50 and c > e50)


def events(D, ex, look, filt):
    """Donchian breakout on exec TF with trend filters [(pack, mode)]."""
    P = D[ex]; c = P["c"]; sec = TFSEC[ex]; ev = []
    for j in range(max(look, 60), len(c)):
        t_end = c[j][0] + sec
        cl = c[j][4]
        hi = max(x[2] for x in c[j - look:j]); lo = min(x[3] for x in c[j - look:j])
        for short in (False, True):
            if not (cl < lo if short else cl > hi):
                continue
            ok = True
            for pk, mode in filt:
                Q = D[pk]; k = B.last_closed(Q, TFSEC[pk], t_end)
                if k < 60 or not trend(Q, k, short, mode):
                    ok = False; break
            if not ok:
                continue
            ev.append({"t": t_end, "short": short, "close": cl, "lvl": lo if short else hi, "a": P["atr"][j],
                       "a1h": D["P1h"]["atr"][B.last_closed(D["P1h"], 3600, t_end)]})
    return ev


def events_pullback(D, ex, filt):
    """Trend pullback: exec bar dips to EMA20 then a later close beyond the previous bar's high (long)."""
    P = D[ex]; c = P["c"]; sec = TFSEC[ex]; ev = []; armed = {False: None, True: None}
    for j in range(60, len(c)):
        t_end = c[j][0] + sec
        o, h, l, cl = c[j][1], c[j][2], c[j][3], c[j][4]
        e20 = P["e20"][j]; a = P["atr"][j]
        for short in (False, True):
            ok = True
            for pk, mode in filt:
                Q = D[pk]; k = B.last_closed(Q, TFSEC[pk], t_end)
                if k < 60 or not trend(Q, k, short, mode):
                    ok = False; break
            if not ok:
                armed[short] = None; continue
            if armed[short] is None:
                if (h >= e20) if short else (l <= e20):
                    armed[short] = {"j": j, "ext": h if short else l}
                continue
            ar = armed[short]
            ar["ext"] = max(ar["ext"], h) if short else min(ar["ext"], l)
            if j - ar["j"] > 6:
                armed[short] = None; continue
            prev = c[j - 1]
            if (cl < prev[3]) if short else (cl > prev[2]):
                ev.append({"t": t_end, "short": short, "close": cl, "lvl": cl, "a": a, "ext": ar["ext"],
                           "a1h": D["P1h"]["atr"][B.last_closed(D["P1h"], 3600, t_end)]})
                armed[short] = None
    return ev


def sim(D, ev, cfg):
    c5, t5 = D["c5"], D["t5"]; sh = ev["short"]; sg = -1 if sh else 1
    a = ev["a"]
    i0 = bisect.bisect_left(t5, ev["t"])
    if cfg["entry"] == "retest":
        entry = ev["lvl"]; cost = 0.0009; start = None
        for x in range(i0, min(len(c5), i0 + cfg["fill"])):
            if (c5[x][2] >= entry) if sh else (c5[x][3] <= entry):
                start = x; break
        if start is None:
            return None
    else:
        entry = ev["close"]; cost = 0.0014; start = i0
    if cfg.get("sl_ext") and "ext" in ev:
        d = abs(entry - ev["ext"]) + 0.3 * a
    else:
        d = cfg["k"] * a
    cpx = entry * cost
    if d <= 0 or cpx / d > cfg.get("gate", 0.2):
        return None
    unit = d + cpx
    stop = entry - sg * d
    tp = entry + sg * (cfg["tp"] * unit + cpx) if cfg.get("tp") else None
    best = entry
    for x in range(start, min(len(c5), start + cfg["hold"])):
        hx, lx = c5[x][2], c5[x][3]
        if (hx >= stop) if sh else (lx <= stop):
            return {"t": ev["t"], "r": ((stop - entry) * sg - cpx) / unit, "exit_i": x}
        if tp and ((lx <= tp) if sh else (hx >= tp)):
            return {"t": ev["t"], "r": cfg["tp"], "exit_i": x}
        if cfg.get("trail"):
            best = min(best, lx) if sh else max(best, hx)
            ns = best - sg * cfg["trail"] * a
            stop = min(stop, ns) if sh else max(stop, ns)
    x = min(len(c5) - 1, start + cfg["hold"] - 1)
    return {"t": ev["t"], "r": ((c5[x][4] - entry) * sg - cpx) / unit, "exit_i": x}


def run(ds, evmap, cfg):
    out = []
    for s, evs in evmap.items():
        D = ds[s]; busy = -1
        for ev in evs:
            if ev["t"] <= busy:
                continue
            r = sim(D, ev, cfg)
            if r is None:
                continue
            r["sym"] = s; out.append(r); busy = D["t5"][r["exit_i"]]
    return out


def split_stats(tr, ds):
    tn = B.stats([x for x in tr if x["t"] < SPLIT]); va = B.stats([x for x in tr if x["t"] >= SPLIT])
    hold = sorted((ds[x["sym"]]["t5"][x["exit_i"]] - x["t"]) / 60 for x in tr) if tr else [0]
    return tn, va, hold[len(hold) // 2]


def load_all(syms, data):
    ds = {}
    for s in syms:
        c5 = B.load_5m(s, data)
        if len(c5) < 5000:
            print("skip", s); continue
        ds[s] = {"sym": s, "c5": c5, "t5": [k[0] for k in c5], "P5": B.pack(c5), "P15": B.pack(B.aggregate(c5, 15)),
                 "P1h": B.pack(B.aggregate(c5, 60)), "P4h": B.pack(B.aggregate(c5, 240))}
    return ds


def v1_events(D):
    ev = events(D, "P5", 36, [("P15", "loose"), ("P1h", "loose"), ("P4h", "strict")])
    out = []
    for e in ev:
        j = B.last_closed(D["P5"], 300, e["t"]); v = [k[5] for k in D["c5"][j - 20:j]]
        k = B.last_closed(D["P1h"], 3600, e["t"])
        if v and sum(v) and D["c5"][j][5] / (sum(v) / len(v)) >= 2 and (D["P1h"]["adx"][k] or 0) >= 25:
            out.append(e)
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2025-06"); ap.add_argument("--end", default="2026-11")
    ap.add_argument("--split", default="2026-07-01"); ap.add_argument("--data", default="bt_data")
    ap.add_argument("--v1", action="store_true"); ap.add_argument("--grid", action="store_true")
    a = ap.parse_args()
    SPLIT = calendar.timegm(time.strptime(a.split, "%Y-%m-%d"))
    syms = B.SYMS.split()
    B.download(syms, B.months_between(a.start, a.end), a.data)
    ds = load_all(syms, a.data)
    if not a.grid:
        tr = run(ds, {s: v1_events(D) for s, D in ds.items()},
                 {"entry": "retest", "k": 3.0, "trail": 2.0, "hold": 24, "fill": 3})
        tn, va, mh = split_stats(tr, ds)
        print("Scalp v1 TRAIN", tn); print("Scalp v1 VAL  ", va); print("median hold (min)", mh)
        print("per coin expR", {s: B.stats([x for x in tr if x["sym"] == s]).get("expR") for s in ds})
        for mp in (1, 2):
            print(f"portfolio max {mp} @0.5%:", B.portfolio(tr, ds, mp))
        sys.exit()
    res = []
    fams = {
        "bo15_L32_1h4h": ("P15", 32, [("P1h", "loose"), ("P4h", "strict")]),
        "bo15_L32_1h": ("P15", 32, [("P1h", "loose")]),
        "bo15_L16_1h4h": ("P15", 16, [("P1h", "loose"), ("P4h", "strict")]),
        "bo15_L48_1h4h": ("P15", 48, [("P1h", "loose"), ("P4h", "strict")]),
        "bo5_L36_15m1h": ("P5", 36, [("P15", "loose"), ("P1h", "loose")]),
        "bo5_L36_15m1h4h": ("P5", 36, [("P15", "loose"), ("P1h", "loose"), ("P4h", "strict")]),
    }
    cfgs = []
    for entry in ("retest", "close"):
        for k in (1.5, 2.0, 3.0):
            for ex in (("trail", 2.0), ("trail", 3.0), ("tp", 1.5), ("tp", 2.0), ("tp", 3.0)):
                cfgs.append({"entry": entry, "k": k, ex[0]: ex[1], "hold": 48, "fill": 6})
    for name, (ex, look, filt) in fams.items():
        evm = {s: events(D, ex, look, filt) for s, D in ds.items()}
        for cfg in cfgs:
            c = dict(cfg)
            if ex == "P5":
                c["hold"] = 24; c["fill"] = 3
            tr = run(ds, evm, c)
            tn, va, mh = split_stats(tr, ds)
            res.append((name, c, tn, va, mh))
            print(name, json.dumps(c), "TR", tn.get("n"), tn.get("expR"), tn.get("t"), "VA", va.get("n"), va.get("expR"), va.get("t"), "hold", round(mh), flush=True)
    for name, filt in (("pb15_1h4h", [("P1h", "loose"), ("P4h", "strict")]), ("pb5_15m1h", [("P15", "loose"), ("P1h", "loose")])):
        ex = "P15" if name.startswith("pb15") else "P5"
        evm = {s: events_pullback(D, ex, filt) for s, D in ds.items()}
        for tpv in (1.5, 2.0, 3.0):
            for trl in (None, 2.0):
                c = {"entry": "close", "sl_ext": True, "tp": None if trl else tpv, "trail": trl, "hold": 48 if ex == "P15" else 24}
                tr = run(ds, evm, c)
                tn, va, mh = split_stats(tr, ds)
                res.append((name, c, tn, va, mh))
                print(name, json.dumps(c), "TR", tn.get("n"), tn.get("expR"), tn.get("t"), "VA", va.get("n"), va.get("expR"), va.get("t"), "hold", round(mh), flush=True)
    json.dump([{"name": a, "cfg": b, "train": c, "val": d, "med_hold_min": e} for a, b, c, d, e in res],
              open("scalp_results.json", "w"), indent=1)
