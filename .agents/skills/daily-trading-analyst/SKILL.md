---
name: daily-trading-analyst
description: >-
  Prosedur analisis intraday harian berbasis MT5 read-only untuk akun Cent / lot kecil
  pada pair forex mayor yang kalem, lengkap dengan filter kalender berita ekonomi (WIB)
  dan perhitungan ukuran lot anti-MC. Gunakan setiap kali pengguna menanyakan setup bagus
  hari ini, arah BUY/SELL, atau titik Entry, SL, dan TP.
---

# Daily Trading Analyst (Intraday Pair Kalem & Anti-MC)

Ikuti urutan langkah berikut secara berurutan menggunakan tool dari **`mt5-readonly`**:

## Langkah 1: Cek Status Akun, Posisi Terbuka & Jam Market
- Panggil `get_account_status()`.
- Catat:
  - Apakah `forex_market_open` bernilai `true`? Jika `false` (akhir pekan), langsung beri tahu pengguna bahwa pasar forex sedang tutup dan beri saran untuk menunggu market buka Senin pagi WIB (kecuali sekadar evaluasi data penutupan Jumat).
  - Jenis akun (`trade_mode`, `currency`, `is_cent_account`), `balance`, `equity`, dan `open_positions_count`.
  - Jika sudah ada >= 3 posisi aktif atau `floating_profit` negatif cukup besar, ingatkan pengguna agar jangan menambah risiko dulu.

## Langkah 2: Cek Kalender Berita Ekonomi & Peluang News (WIB)
- Panggil `get_economic_news(days_ahead=2, min_impact="Medium")`.
- Catat `danger_currencies_now` (sedang dekat rilis), `post_news_opportunity_currencies` (baru rilis 5–60 menit lalu, berpotensi ada momentum lanjutan), serta `upcoming_high_impact_today`.
- **Jangan otomatis menghindari semua news**: jika ada berita High/Medium aktif pada suatu mata uang (`-60` s/d `+90` menit), evaluasi dulu menggunakan `analyze_news_opportunity(symbol)`:
  - `OPPORTUNITY_HIGH` / `OPPORTUNITY_MODERATE` → **ambil peluang** mengikuti arah reaksi bersih & tren H1.
  - `WATCHLIST_PRE_NEWS` → tampilkan level *Pre-News Box* dan pemicu breakout-nya.
  - `WAIT_SHOCK` (`-5` s/d `+5` menit) → tunggu 1 candle M5 selesai.
  - `AVOID_UNCERTAIN` → **menjauh** karena *whipsaw*, spread lebar, atau pidato tak terarah.

## Langkah 3: Pindai Pair Peluang & Kalem
- Panggil `scan_calm_pairs(mode="opportunity")` (atau `mode="calm"` bila ingin mencari pair yang paling tenang).
- Cari kandidat terbaik dengan kriteria:
  1. `alignment` adalah `ALIGNED_BULL` atau `ALIGNED_BEAR`.
  2. `news_status` adalah `POST_NEWS_OPPORTUNITY` (dan lolos `analyze_news_opportunity`) atau `CLEAR` (atau `PRE_NEWS_WATCH` sebagai watchlist). Hindari yang berstatus `RELEASE_SHOCK` atau `NEWS_UNCERTAIN`.
  3. `spread_to_atr_pct <= 25.0`.
  4. `m15_rsi14` belum jenuh ekstrem berlawanan dengan arah (misal untuk BUY hindari RSI > 72; untuk SELL hindari RSI < 28).
- Jika tidak ada satu pun pair yang memenuhi kriteria di atas, jangan memaksakan entry — rekomendasikan **TUNGGU / NO TRADE**.

## Langkah 4: Verifikasi Struktur Harga (1–2 Kandidat Terbaik)
Untuk kandidat terbaik dari Langkah 3:
1. Panggil `get_session_levels(symbol)` untuk melihat `previous_day` (`pdh`, `pdl`) dan high/low sesi (`asia_07_15_wib`, `london_14_23_wib`, `new_york_19_04_wib`).
2. Panggil `get_candles(symbol, "H1", 20)` dan `get_candles(symbol, "M15", 25)` untuk melihat struktur swing terakhir dan posisi harga terhadap EMA20/EMA50/EMA200.
3. Pastikan ruang gerak menuju target TP1 (minimal 1.5x jarak SL) tidak langsung terhalang oleh `pdh`/`pdl` atau batas atas/bawah sesi hari ini.

## Langkah 5: Tentukan Entry, SL, TP & Hitung Lot Aman
- **Entry:** Gunakan harga `ask` (untuk BUY) atau `bid` (untuk SELL) dari kondisi terkini.
- **Stop Loss (SL):** Letakkan secara logis di balik swing low/high M15 terdekat atau sekitar **1.2x – 1.5x `m15_atr14`** dari entry.
- **Take Profit (TP):** Gunakan referensi R:R **1:1.5** sebagai TP1 (konservatif) dan **1:2.0** sebagai TP2 (optimal), disesuaikan bila ada level PDH/PDL terdekat.
- Panggil `calculate_position_size(symbol, entry_price, stop_loss, risk_percent=5.0)` (atau gunakan sizing langsung dari `analyze_news_opportunity`, yaitu 5.0% untuk `OPPORTUNITY_HIGH` dan 2.5% untuk `OPPORTUNITY_MODERATE`). Jika `recommended_lot == 0.0` (saldo belum cukup untuk minimal lot), tampilkan `warning` dengan jujur.

## Langkah 6: Format Output "Kartu Setup Harian"
Sajikan jawaban dalam bahasa Indonesia yang ringkas, mudah dipahami pemula, tanpa jargon rumit:

1. **Status Market & Berita Hari Ini (WIB):** Buka/Tutup + jam news merah terdekat (kalau ada).
2. **Kondisi Akun:** Saldo, tipe akun (Demo/Real/Cent), dan jumlah posisi aktif.
3. **Rekomendasi Utama:** **`BUY` / `SELL` / `TUNGGU (NO TRADE)`** beserta nama pair-nya.
4. **Rincian Angka (jika ada setup layak):**
   - **Entry:** ...
   - **Stop Loss (SL):** ...
   - **Take Profit 1 (TP1):** ... *(target aman)*
   - **Take Profit 2 (TP2):** ... *(target lanjutan)*
   - **Lot Aman (Risiko ~5%):** ... lot *(estimasi rugi maksimal jika kena SL & estimasi profit jika kena TP1/TP2)*
5. **Alasan Singkat (maksimal 3 poin):** Arah tren H1 & M15, posisi harga terhadap level harian/sesi (atau katalis & skor keyakinan news jika ada), dan kondisi spread.
6. **Catatan Disiplin:** Pengingat singkat untuk selalu memasang SL, tidak masuk di jendela shock `-5` s/d `+5` menit rilis, dan menjauh bila verdict `AVOID_UNCERTAIN`.

## Langkah 7: Eksekusi Order (Opsional — Hanya Atas Perintah Eksplisit Pengguna)
- **Jangan pernah memanggil tool eksekusi secara otomatis** saat pengguna hanya meminta analisa.
- Jika pengguna secara eksplisit menyetujui dan memerintahkan eksekusi (mis. *"eksekusi setup ini"*, *"pasang pending di ..."*, *"geser SL ke BE"*, *"close 50%"*):
  - Gunakan `place_order(...)` (bisa `dry_run=True` dulu bila pengguna ingin simulasi margin/cek broker, atau langsung eksekusi di akun Demo).
  - Gunakan `modify_position(ticket, move_sl_to_breakeven=True)` untuk menggeser SL ke Breakeven saat sudah profit.
  - Gunakan `close_position(ticket, volume=...)` untuk tutup penuh atau *partial close*, dan `cancel_pending_order(ticket)` untuk membatalkan pending order.
  - Gunakan `check_positions_health()` saat pengguna ingin memantau posisi aktif (R-multiple, kesiapan BE, korelasi USD, news mendekat) dan `get_trade_history(days=7)` untuk evaluasi profitabilitas strategi.
  - Selalu laporkan kembali `order_ticket` / `deal_ticket`, harga eksekusi, volume, SL, TP, dan estimasi risiko.
