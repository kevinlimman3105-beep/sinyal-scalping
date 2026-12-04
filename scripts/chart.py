#!/usr/bin/env python3
"""Render a candle chart (default 5M) with entry / stop lines for a Telegram signal (PNG).

Usage: python3 -I scripts/chart.py --symbol SOLUSDT --entry 142.5 --sl 138.9 --direction LONG --out chart.png
"""
import argparse
import json
import time
import urllib.request

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

UA = {"User-Agent": "Mozilla/5.0 (chart-script)"}
WIB = 7 * 3600
BG, GRID, TXT = "#0b0b0b", "#1f1f1f", "#bdbdbd"
UP, DOWN = "#26a69a", "#ef5350"


def http_json(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=12) as r:
        return json.loads(r.read().decode())


def candles(symbol, n, tf="5m"):
    okx_bar = {"5m": "5m", "15m": "15m", "1h": "1H"}[tf]
    base = symbol.upper().replace("USDT", "")
    try:
        d = http_json(f"https://www.okx.com/api/v5/market/candles?instId={base}-USDT-SWAP&bar={okx_bar}&limit={n}")
        rows = [(int(r[0]) // 1000, *map(float, r[1:5])) for r in reversed(d["data"])]
        return rows, "OKX"
    except Exception:
        d = http_json(f"https://api.crypto.com/exchange/v1/public/get-candlestick?instrument_name={base}USD-PERP&timeframe={tf}&count={n}")
        rows = [(int(r["t"]) // 1000, float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"]))
                for r in sorted(d["result"]["data"], key=lambda x: x["t"])]
        return rows, "Crypto.com"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", required=True)
    p.add_argument("--entry", type=float, required=True)
    p.add_argument("--sl", type=float, required=True)
    p.add_argument("--direction", default="LONG")
    p.add_argument("--bars", type=int, default=72)
    p.add_argument("--tf", default="5m", choices=["5m", "15m", "1h"])
    p.add_argument("--out", required=True)
    a = p.parse_args()

    rows, src = candles(a.symbol, a.bars, a.tf)
    fig, ax = plt.subplots(figsize=(9, 5), dpi=120)
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
    for i, (_, o, h, l, c) in enumerate(rows):
        col = UP if c >= o else DOWN
        ax.vlines(i, l, h, color=col, linewidth=0.8)
        ax.add_patch(plt.Rectangle((i - 0.35, min(o, c)), 0.7, max(abs(c - o), 1e-12), color=col))

    n = len(rows)
    for y, col, label in ((a.entry, "#378ADD", f"Entry {a.entry:g}"), (a.sl, DOWN, f"SL {a.sl:g}")):
        ax.axhline(y, color=col, linestyle="--", linewidth=1.1)
        ax.text(n + 0.8, y, label, color="white", fontsize=9, va="center",
                bbox=dict(boxstyle="round,pad=0.25", fc=col, ec="none"))

    lo = min(min(r[3] for r in rows), a.sl, a.entry)
    hi = max(max(r[2] for r in rows), a.sl, a.entry)
    pad = (hi - lo) * 0.06
    ax.set_ylim(lo - pad, hi + pad)
    ax.set_xlim(-1, n + 9)
    ticks = list(range(0, n, 12))
    ax.set_xticks(ticks)
    ax.set_xticklabels([time.strftime("%H:%M" if a.tf != "1h" else "%d/%m %H:%M", time.gmtime(rows[i][0] + WIB)) for i in ticks])
    ax.yaxis.tick_right()
    ax.tick_params(colors=TXT, labelsize=8)
    ax.grid(color=GRID, linewidth=0.6)
    for s in ax.spines.values():
        s.set_visible(False)
    arrow = "LONG" if a.direction.upper() == "LONG" else "SHORT"
    base = a.symbol.upper().replace("USDT", "")
    ax.set_title(f"{base}/USDT perp · {a.tf.upper()} · {arrow} · data {src} (WIB)", color=TXT, fontsize=10, loc="left")
    fig.tight_layout()
    fig.savefig(a.out, facecolor=BG)


if __name__ == "__main__":
    main()
