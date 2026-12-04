#!/usr/bin/env python3
"""
Scalping signal bot -> Telegram (read-only, never places orders). Separate from sinyal-bot (intraday v4).

Every 5 minutes (GitHub Actions):
  1. For every coin in watchlist.json: fetch fresh candles (OKX USDT-perp, fallback Crypto.com)
     and run scalp_signal.evaluate().
  2. Send Telegram only for a NEW READY signal whose 15-minute limit is still valid.
     High-impact USD news within 30 minutes holds the signal back.
  3. mode "paper": every sent signal is tracked as a paper trade on the 5M candles that follow
     (fill, stop, trailing, 2h time stop). The result is logged in paper_log.csv and sent as one line.
     Monday morning: weekly recap.

Env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
  python3 scripts/scalp_bot.py --dry-run   # print instead of sending
  python3 scripts/scalp_bot.py --test      # send one test message
  python3 scripts/scalp_bot.py --recap     # send the paper recap now
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import scalp_signal as Q  # noqa: E402

WATCH = os.path.join(ROOT, "watchlist.json")
STATE = os.path.join(ROOT, "state.json")
LOG = os.path.join(ROOT, "paper_log.csv")
WIB = 7 * 3600
CAL_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NEWS_BLOCK_MIN = 30
LOG_FIELDS = ["sent_wib", "symbol", "direction", "entry", "stop", "result", "r", "exit_wib", "note"]


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def send(text, dry):
    if dry:
        print("---- TELEGRAM ----\n" + text + "\n------------------")
        return
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID belum di-set")
        sys.exit(1)
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=15) as r:
        r.read()


def rp(x):
    return f"Rp{x:,}".replace(",", ".")


def card(sig, cfg):
    """Same layout as the intraday bot (sinyal-bot), plus a PAPER line in paper mode."""
    sz = sig.get("size") or {}
    base = sig["symbol"].replace("USDT", "")
    arah = sig["direction"]
    icon = "\U0001F7E2" if arah == "LONG" else "\U0001F534"
    paper = cfg.get("mode", "paper") == "paper"
    idr = f" (≈{rp(sz['risk_idr'])})" if sz.get("risk_idr") else ""
    lev = int(float(sz.get("leverage", cfg.get("leverage", 10))))
    head = "🧪 <b>PAPER (uji coba, jangan dipasang)</b>\n" if paper else ""
    note = ("Scalp paper: bot mencatat hasilnya sendiri. " if paper else "Scalp, backtest belum terbukti untung. ")
    return (
        f"{head}<b>#{base}/USDT - {arah.capitalize()}</b> {icon}\n\n"
        f"Entry: {sig['entry_limit']} (limit, s/d {sig['limit_valid_until']})\n"
        f"Stop Loss: {sig['stop_loss']}\n\n"
        f"Trailing Stop: {sig['trailing']['callback_pct']}%\n"
        f"Time Stop: 2 jam\n\n"
        f"Leverage: x{lev} isolated\n"
        f"Size: {sz.get('qty'):g} {base} ({sz.get('notional_usdt')} USDT)\n"
        f"Risk: {sz.get('risk_budget_usdt')} USDT{idr}\n\n"
        f"<i>{note}Maks {cfg.get('max_open', 2)} posisi. Batalkan limit bila lewat batas. "
        f"Data {sig['source']}, {sig['data_wib']}. Bot tidak membuka order.</i>"
    )


def send_photo(path, caption, dry):
    """sendPhoto with HTML caption; falls back to a text message on any failure."""
    if dry:
        print(f"---- TELEGRAM PHOTO {path} ----\n" + caption + "\n------------------")
        return
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    try:
        boundary = "----scalpbot" + str(int(time.time() * 1000))
        parts = []
        for k, v in (("chat_id", chat), ("caption", caption), ("parse_mode", "HTML")):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        with open(path, "rb") as f:
            img = f.read()
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="chart.png"\r\n'
                     f'Content-Type: image/png\r\n\r\n'.encode() + img + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendPhoto", b"".join(parts),
                                     {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
    except Exception as e:
        print(f"sendPhoto gagal ({e}), kirim teks saja")
        send(caption, dry)


def send_signal(sig, cfg, dry):
    import subprocess
    caption = card(sig, cfg)
    png = os.path.join(ROOT, f"chart_{sig['symbol']}.png")
    try:
        subprocess.run([sys.executable, "-I", os.path.join(HERE, "chart.py"), "--symbol", sig["symbol"],
                        "--entry", str(sig["entry_limit"]), "--sl", str(sig["stop_loss"]),
                        "--direction", sig["direction"], "--tf", "5m", "--out", png],
                       check=True, capture_output=True, timeout=90)
        send_photo(png, caption, dry)
    except Exception as e:
        print(f"chart gagal: {e}")
        send(caption, dry)


def fetch_events():
    from datetime import datetime
    try:
        req = urllib.request.Request(CAL_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            rows = json.loads(r.read().decode())
        return [(datetime.fromisoformat(e["date"]).timestamp(), e["title"]) for e in rows
                if e.get("impact") == "High" and e.get("country") == "USD"]
    except Exception as e:
        print(f"kalender berita gagal: {e}")
        return None


def news_block(events, now):
    if events is None:
        return None
    near = [n for t, n in events if abs(t - now) <= NEWS_BLOCK_MIN * 60]
    return ", ".join(near) or None


# ---------------------------------------------------------------- paper tracking
def track(tr, rows5, now):
    """Replay the 5M candles after the signal. Returns (result, r, exit_epoch, note) or None if still running."""
    sh = tr["direction"] == "SHORT"
    sg = -1 if sh else 1
    entry, d, trail = tr["entry"], abs(tr["entry"] - tr["stop"]), tr["trail_abs"]
    cpx = entry * 0.0009
    unit = d + cpx
    bars = [r for r in rows5 if r["t"] >= tr["breakout_close"] and r["t"] + 300 <= now]
    fill = None
    for i, r in enumerate(bars[:3]):
        if (r["h"] >= entry) if sh else (r["l"] <= entry):
            fill = i
            break
    if fill is None:
        if len(bars) >= 3:
            return "tidak terisi", 0.0, tr["breakout_close"] + 900, "limit kedaluwarsa"
        return None
    # same order as the backtest: from the fill candle on, check the stop first, then move the trail
    stop, best = tr["stop"], entry
    run = bars[fill: fill + 24]
    for r in run:
        if (r["h"] >= stop) if sh else (r["l"] <= stop):
            res = "SL" if stop == tr["stop"] else "trailing"
            return res, round(((stop - entry) * sg - cpx) / unit, 2), r["t"] + 300, ""
        best = min(best, r["l"]) if sh else max(best, r["h"])
        ns = best - sg * trail
        stop = min(stop, ns) if sh else max(stop, ns)
    if len(run) >= 24:
        px = run[-1]["c"]
        return "time stop", round(((px - entry) * sg - cpx) / unit, 2), run[-1]["t"] + 300, ""
    if bars and bars[-1]["t"] + 300 < now - 3600 * 6:
        return "data hilang", 0.0, now, "candle tidak lengkap"
    return None


def append_log(row):
    new = not os.path.exists(LOG)
    with open(LOG, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


def recap(dry, days=7):
    try:
        rows = list(csv.DictReader(open(LOG)))
    except FileNotFoundError:
        rows = []
    done = [r for r in rows if r["result"] not in ("tidak terisi", "data hilang")]

    def summ(rs):
        if not rs:
            return "belum ada trade terisi"
        R = [float(r["r"]) for r in rs]
        win = sum(x > 0 for x in R)
        return (f"{len(R)} trade · win {win}/{len(R)} ({100 * win / len(R):.0f}%) · "
                f"rata-rata {sum(R) / len(R):+.2f}R · total {sum(R):+.1f}R")
    cut = time.strftime("%Y-%m-%d", time.gmtime(time.time() + WIB - days * 86400))
    week = [r for r in done if r["sent_wib"][:10] >= cut]
    msg = (f"📒 <b>Rekap PAPER scalping</b>\n\n7 hari: {summ(week)}\nSejak mulai: {summ(done)}\n"
           f"Tidak terisi: {sum(r['result'] == 'tidak terisi' for r in rows)}\n\n"
           f"<i>Patokan: layak dicoba live hanya bila rata-rata tetap di atas +0,10R setelah minimal 100 trade.</i>")
    send(msg, dry)


# ---------------------------------------------------------------- main loop
def scan(dry):
    cfg = load(WATCH, {})
    state = load(STATE, {})
    sent, paper = state.setdefault("sent", {}), state.setdefault("paper", {})
    now = time.time()
    syms = cfg.get("symbols", [])
    open_syms = {v["symbol"] for v in paper.values()}
    need = sorted(set(syms) | open_syms)

    def get(sym):
        try:
            return Q.fetch(sym)
        except Exception as e:
            return e
    with ThreadPoolExecutor(max_workers=6) as pool:
        datas = dict(zip(need, pool.map(get, need)))
    changed = False

    # 1. update paper trades
    for key in list(paper):
        tr = paper[key]
        d = datas.get(tr["symbol"])
        if isinstance(d, Exception) or d is None:
            continue
        res = track(tr, d["candles"]["5m"], now)
        if res is None:
            continue
        result, r, ex, note = res
        append_log({"sent_wib": tr["sent_wib"], "symbol": tr["symbol"], "direction": tr["direction"],
                    "entry": tr["entry"], "stop": tr["stop"], "result": result, "r": r,
                    "exit_wib": time.strftime("%Y-%m-%d %H:%M", time.gmtime(ex + WIB)), "note": note})
        base = tr["symbol"].replace("USDT", "")
        if result == "tidak terisi":
            send(f"⚪ PAPER #{base} {tr['direction'].capitalize()}: limit tidak terisi, batal.", dry)
        else:
            icon = "✅" if r > 0 else "❌" if r < 0 else "➖"
            send(f"{icon} PAPER #{base} {tr['direction'].capitalize()} selesai: {result}, {r:+.2f}R", dry)
        del paper[key]
        changed = True

    # 2. new signals
    events = None
    max_open = int(cfg.get("max_open", 2))
    for sym in syms:
        d = datas.get(sym)
        if isinstance(d, Exception) or d is None:
            print(f"{sym}: gagal ambil data: {d}")
            continue
        sig = Q.evaluate(sym, d, now, cfg.get("equity_usdt", 50), cfg.get("risk", 0.005),
                         cfg.get("leverage", 10), cfg.get("fx"))
        print(f"{sym}: {sig['status']} {sig.get('direction') or ''} {sig.get('reason', '')} {sig.get('hard_fail') or ''}")
        if sig["status"] != "READY":
            continue
        key = f"{sym}-{sig['direction']}-{sig['breakout_close_epoch']}"
        if key in sent:
            continue
        if now > sig["limit_valid_until_epoch"] - 120:
            print(f"{sym}: terlambat (jadwal GitHub tertunda), limit hampir habis, tidak dikirim")
            sent[key] = int(now)
            changed = True
            continue
        if len(paper) >= max_open:
            print(f"{sym}: sudah {len(paper)} posisi scalp terbuka (maks {max_open}), dilewati")
            continue
        if events is None:
            events = fetch_events() or []
        block = news_block(events, now)
        if block:
            print(f"{sym}: ditahan, berita high-impact: {block}")
            continue
        send_signal(sig, cfg, dry)
        sent[key] = int(now)
        paper[key] = {"symbol": sym, "direction": sig["direction"], "entry": sig["entry_limit"],
                      "stop": sig["stop_loss"], "trail_abs": sig["trailing"]["abs"],
                      "breakout_close": sig["breakout_close_epoch"],
                      "sent_wib": time.strftime("%Y-%m-%d %H:%M", time.gmtime(now + WIB))}
        changed = True

    for k in [k for k, v in sent.items() if v < now - 3 * 86400]:
        del sent[k]
        changed = True

    # 3. weekly recap: Monday 07:00-08:59 WIB, once
    w = time.gmtime(now + WIB)
    week_id = time.strftime("%G-W%V", w)
    if cfg.get("mode", "paper") == "paper" and w.tm_wday == 0 and 7 <= w.tm_hour < 9 and state.get("recap") != week_id:
        recap(dry)
        state["recap"] = week_id
        changed = True

    if changed and not dry:
        with open(STATE, "w") as f:
            json.dump(state, f, indent=1)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--test", action="store_true")
    p.add_argument("--recap", action="store_true")
    a = p.parse_args()
    if a.test:
        send("✅ Bot sinyal SCALPING tersambung (mode PAPER). Pesan hanya dikirim saat setup READY.", a.dry_run)
        return
    if a.recap:
        recap(a.dry_run)
        return
    scan(a.dry_run)


if __name__ == "__main__":
    main()
