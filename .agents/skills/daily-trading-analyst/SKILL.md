---
name: daily-trading-analyst
description: >-
  Prosedur analisis intraday harian v2.0 berbasis MT5 read-only dengan Dual-Engine
  (H1 Donchian20 Scale-Out + London Asia-Box Breakout), Session Gate WIB, Daily
  Circuit Breaker, filter berita ekonomi, dan lot otomatis anti-MC. Gunakan setiap
  kali pengguna menanyakan setup hari ini, arah BUY/SELL, atau titik Entry, SL, dan TP.
---

# Daily Trading Analyst v2.0 (Dual-Engine & Anti-MC)

Ikuti langkah singkat berikut secara berurutan menggunakan tool **`mt5-readonly`**:

## Langkah 1: Cek Akun, Circuit Breaker & Status Market
- Panggil `get_account_status()`.
- Jika `forex_market_open == false`, langsung beri tahu market sedang tutup.
- Catat saldo, tipe akun (`DEMO`/`REAL`), dan jumlah posisi aktif (maksimal 3).

## Langkah 2: Pindai Pasar dengan `scan_calm_pairs(mode="opportunity")`
- Periksa **`daily_circuit_breaker`**: jika `tripped == true` (rugi hari ini `>= 4.0%`), wajib sarankan **ISTIRAHAT / NO TRADE** sampai besok.
- Periksa **`session_gate`**:
  - **`LONDON_PRIME` (`14:00–18:15 WIB`):** Engine A (`H1_DONCHIAN20_SCALE`) & Engine B (`LONDON_ASIABOX_2R`) aktif.
  - **`ASIA_SELECTIVE` (`07:30–13:59 WIB`):** Hanya Engine A (`H1_DONCHIAN20_SCALE`).
  - **`AVOID_OVERLAP_NY` (`18:16–22:59 WIB`):** Jangan ambil setup reguler — hanya boleh evaluasi news jika ada `POST_NEWS_OPPORTUNITY`.
  - **`AVOID_ROLLOVER` (`23:00–07:29 WIB`):** Wajib **NO TRADE**.
- Prioritaskan pair yang sudah memicu **`v2_signal` (`BUY`/`SELL`)** dengan `news_status` bukan `RELEASE_SHOCK`/`NEWS_UNCERTAIN` dan `spread_to_atr_pct <= 25%`.

## Langkah 3: Cek Berita Ekonomi (Bila Perlu)
- Panggil `get_economic_news(days_ahead=1, min_impact="Medium")` untuk cek jam news merah hari ini.
- Jika ada berita aktif (`-60` s/d `+90` menit) pada pair kandidat, cek dengan `analyze_news_opportunity(symbol)`:
  - `OPPORTUNITY_HIGH` → boleh diambil mengikuti rencana reaksi bersih.
  - `WAIT_SHOCK` / `AVOID_UNCERTAIN` → skip pair tersebut.

## Langkah 4: Validasi Level & Hitung Lot Aman (Default Risiko 2.0%)
- Untuk kandidat terbaik (maksimal 1–2 pair), pakai angka `v2_plan` dari `scan_calm_pairs` dan cek ruang gerak dengan `get_session_levels(symbol)` agar TP1 tidak langsung menabrak PDH/PDL.
- Hitung lot menggunakan `calculate_position_size(symbol, entry_price, stop_loss, risk_percent=2.0)` (atau pakai `risk_percent` sesuai permintaan eksplisit pengguna, maksimal `5.0%`).
- Rencana exit:
  - **Engine A (`H1_DONCHIAN20_SCALE`):** Partial close **60% di TP1 (`+0.65R`)**, lalu geser SL sisa 40% ke **Breakeven** menuju **TP2 (`+1.8R`)**.
  - **Engine B (`LONDON_ASIABOX_2R`):** Target **TP2 (`+2.0R`)**, opsional BE di `+1.0R`.
- Jika tidak ada kandidat valid, katakan jujur **TUNGGU / NO TRADE** dengan 1–2 alasan singkat.

## Langkah 5: Format Output "Kartu Setup Harian" (Ringkas & Mudah Dibaca)
Sajikan dalam bahasa Indonesia sederhana, **pendek, tanpa tabel rumit**:
1. **Status Sesi & Akun:** Jam WIB, status sesi (`London Prime` / `Asia Selektif` / `Avoid`), saldo, dan status batas rugi harian.
2. **Keputusan:** **`BUY [PAIR]` / `SELL [PAIR]` / `TUNGGU (NO TRADE)`** + nama mesin (`H1 Donchian` / `London Asia-Box` / `News`).
3. **Angka Siap Input (bila ada setup):**
   - **Entry:** ...
   - **SL:** ... *(estimasi rugi ~2%)*
   - **TP1:** ... *(Engine A: partial close 60% + geser SL ke BE)*
   - **TP2:** ... *(target akhir)*
   - **Lot:** ... lot
4. **Alasan Singkat (maks 2–3 poin).**

## Langkah 6: Eksekusi & Pantau Posisi (Hanya Atas Perintah Eksplisit)
- **Jangan eksekusi order sebelum pengguna memerintahkan secara eksplisit.**
- Gunakan `place_order(...)`, `modify_position(ticket, move_sl_to_breakeven=True)`, `close_position(ticket, volume=...)`, dan `cancel_pending_order(ticket)` sesuai instruksi.
- Gunakan `check_positions_health()` untuk cek posisi yang sudah mencapai **TP1 Scale-Out (`+0.65R`)** atau **Breakeven (`+1.0R`)**, dan `get_trade_history(days=30)` untuk memantau target 30 trade Demo sebelum evaluasi pindah ke akun Real.
