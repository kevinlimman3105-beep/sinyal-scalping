# Bot sinyal SCALPING (terpisah dari sinyal-bot intraday)

Tiap 5 menit bot mengecek 15 coin besar dengan aturan **Scalp v1** dan hanya mengirim pesan Telegram saat setup **READY**. Bot **tidak pernah membuka order**.

**Mode awal: PAPER (uji coba).** Backtest ±130 varian scalping di data Binance Jun 2025–Nov 2026 semuanya rugi setelah fee; Scalp v1 adalah yang terbaik (≈ −0,01 s/d −0,02R per trade; bila dipakai live dengan risiko 0,5% ≈ −25% dalam 18 bulan). Jadi sinyal diberi label UJI COBA, bot mencatat sendiri hasil tiap sinyal di `paper_log.csv`, dan mengirim rekap tiap Senin pagi. Pertimbangkan live hanya bila rata-rata tetap di atas +0,10R setelah minimal 100 trade.

## Aturan Scalp v1
- Tren searah di 4H (close > EMA20 > EMA50), 1H dan 15M (EMA20 > EMA50, close > EMA50). Short: kebalikannya.
- ADX 1H ≥ 25.
- Candle 5M close menembus high/low 36 candle sebelumnya (3 jam) dengan volume ≥ 2× rata-rata.
- Entry LIMIT di level yang ditembus, berlaku 15 menit. SL 3× ATR 5M. Trailing stop 2× ATR 5M. Time stop 2 jam.
- Risiko 0,5% equity, maks 2 posisi scalp, sinyal ditahan bila ada berita AS high-impact ±30 menit.

## Pasang (±10 menit)
1. **Bot Telegram baru** (supaya terpisah dari bot intraday): @BotFather → `/newbot` → simpan token. Kirim `halo` ke bot itu, lalu buka `https://api.telegram.org/bot<TOKEN>/getUpdates` → ambil angka `"chat":{"id":...}`.
2. **Repo public** (menit Actions gratis tanpa batas; token tetap aman di Secrets).
3. Repo → Settings → Secrets and variables → Actions → tambah `TELEGRAM_BOT_TOKEN` dan `TELEGRAM_CHAT_ID`.
4. Tab Actions → **scalp-scanner** → Run workflow (centang "Kirim pesan tes").

## Ubah pengaturan (`watchlist.json`)
| Kolom | Arti |
|---|---|
| `mode` | `paper` (label uji coba + rekap) atau `live` |
| `symbols` | Coin yang dipindai |
| `equity_usdt`, `fx` | Modal Futures (USDT) dan kurs IDR |
| `leverage` | Setelan margin; ukuran posisi tetap dari jarak SL |
| `max_open` | Maks posisi scalp bersamaan |

Catatan: jadwal GitHub kadang telat 5–15 menit. Sinyal yang limit-nya sudah hampir habis tidak dikirim (dan tidak dihitung di paper). Data dari OKX (proxy), harga Binance bisa beda tipis.
