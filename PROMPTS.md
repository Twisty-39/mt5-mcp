# Panduan & Prompt Siap Pakai (`mt5-readonly`)

Kumpulan prompt copy-paste untuk menjalankan analisa harian, cek peluang news, simulasi/eksekusi order (Model A), monitoring posisi, hingga evaluasi performa menggunakan MCP server `mt5-readonly` (`server.py`).

---

## Checklist Cepat Sebelum Mulai (30 Detik di MT5)

1. Aplikasi **MetaTrader 5** terbuka & status koneksi pojok kanan bawah **hijau**.
2. **Market Watch (`Ctrl + M`)** hanya berisi **6–15 simbol utama** (`EURUSD`, `AUDUSD`, `USDCAD`, `USDJPY`, `GBPUSD`, `XAUUSD`) — jangan klik *Show All*.
3. Tombol **`Algo Trading`** di toolbar atas MT5 menyala **hijau** *(wajib bila ingin eksekusi, geser SL/BE, atau close posisi)*.

---

## 1. Master Prompt "All-in-One" *(1x Klik Saat Buka Sesi: 07:30 atau 14:00 WIB)*

```text
Lakukan briefing sesi sekarang pakai mt5-readonly:
1. Cek kesehatan posisi aktif (check_positions_health) — beri tahu kalau ada yang siap Partial TP1 (+0.65R) atau BE (+1R).
2. Cek jadwal news terdekat (WIB) dan status batas rugi harian.
3. Pindai pair mayor mode opportunity dengan strategi v2.0 (H1 Donchian20 + London Asia-Box) lalu berikan 1 Kartu Setup Harian terbaik yang ringkas (jangan eksekusi sebelum saya setujui).
```

---

## 2. Cari Setup Harian (Analisa Rutin)

```text
Analisiskan pasar sekarang menggunakan mt5-readonly. Cek status akun, jadwal berita WIB, pindai pair mayor mode opportunity, lalu tampilkan Kartu Setup Harian terbaik lengkap dengan Entry, SL, TP1, TP2, dan lot otomatisnya. Jangan eksekusi order dulu.
```

---

## 3. Analisa Pair Spesifik *(Contoh: Emas `XAUUSD` atau Pair Lain)*

```text
Pakai mt5-readonly untuk analisa XAUUSD di H4, H1, dan M15 beserta session levels (PDH/PDL & Asia-London-NY) dan peluang news-nya. Beri tahu bias utamanya, zona entry paling ideal, SL, TP1/TP2, dan ukuran lot amannya.
```

*(Ganti `XAUUSD` dengan simbol lain yang aktif di broker, mis. `EURUSD`, `GBPJPY`, `USDCHF`.)*

---

## 4. Analisa Peluang News *(Sebelum / 5–60 Menit Setelah News Merah)*

```text
Cek jadwal news High/Medium hari ini lalu jalankan analyze_news_opportunity untuk EURUSD dan USDJPY. Beri tahu apakah statusnya OPPORTUNITY_HIGH, WATCHLIST_PRE_NEWS, WAIT_SHOCK, atau AVOID_UNCERTAIN beserta rencana entry-nya kalau layak diambil.
```

---

## 5. Simulasi & Eksekusi Order *(Model A — Semi-Auto)*

### A. Simulasi dulu tanpa buka posisi (`dry_run=True`)
```text
Jalankan simulasi dry_run=True untuk [BUY/SELL] [PAIR] dengan SL [ANGKA_SL] dan TP [ANGKA_TP] (risiko default 2% / margin-aware). Tampilkan lot, estimasi risiko, dan sisa free margin-nya.
```

### B. Eksekusi Market Order nyata
```text
Eksekusi sekarang [BUY/SELL] [PAIR] dengan SL [ANGKA_SL] dan TP [ANGKA_TP] pakai lot otomatis (risiko 2%).
```
*(Jika ingin lot tertentu, tambahkan: `...pakai volume [JUMLAH] lot.`)*

### C. Pasang Pending Order (`Limit` / `Stop` otomatis)
```text
Pasang pending order [BUY/SELL] [PAIR] di harga entry [ANGKA_ENTRY], SL [ANGKA_SL], TP [ANGKA_TP] dengan risiko 2%.
```

---

## 6. Pantau & Kelola Posisi Aktif

### Cek kesehatan semua posisi (R-multiple, kesiapan BE, korelasi USD, news mendekat)
```text
Cek kesehatan semua posisi aktif sekarang pakai check_positions_health. Beri tahu mana yang sudah >= +1R untuk digeser ke Breakeven dan apakah ada peringatan news atau korelasi USD.
```

### Geser SL ke Breakeven (BE)
```text
Geser SL posisi [PAIR / nomor ticket] ke breakeven sekarang.
```

### Ubah SL/TP manual
```text
Ubah posisi ticket [NOMOR_TICKET]: SL jadi [ANGKA_SL] dan TP jadi [ANGKA_TP].
```

### Partial Close atau Close Penuh
```text
Partial close posisi ticket [NOMOR_TICKET] sebanyak [VOLUME] lot, lalu geser sisa SL-nya ke breakeven.
```

```text
Tutup penuh posisi [PAIR / nomor ticket] sekarang.
```

### Batalkan Pending Order
```text
Batalkan pending order ticket [NOMOR_TICKET].
```

---

## 7. Evaluasi Profitabilitas *(Akhir Hari / Akhir Minggu)*

```text
Jalankan get_trade_history untuk 7 hari terakhir (dan bandingkan juga khusus only_bot_magic=True). Tampilkan Win Rate, Profit Factor, Expectancy, Max Drawdown, pair mana yang paling profit, dan sesi WIB mana yang paling cocok untuk strategi kita.
```

---

## Ringkasan Pengaman Otomatis (Guardrails)

| Pengaman | Nilai Default | Fungsi |
| :--- | :--- | :--- |
| `MT5_ALLOW_REAL_TRADING` | `false` | Mengunci eksekusi hanya untuk akun **DEMO** |
| `MT5_ENABLE_TRADING` | `true` | Sakelar utama mengaktifkan/mematikan tool eksekusi |
| `MT5_MAX_RISK_PERCENT` | `5.0` | Batas keras risiko maksimal per trade (default sizing `2.0%`) |
| `MT5_MAX_MARGIN_PCT` | `60.0` | Batas maksimal penggunaan free margin per order (anti `10019 No money`) |
| `MT5_MAX_DAILY_LOSS_PCT` | `4.0` | Daily Circuit Breaker: otomatis blokir entry baru jika rugi hari ini >= 4% |
| `MT5_MAX_OPEN_POSITIONS` | `3` | Batas total posisi terbuka + pending order |
| **Mandatory SL** | Wajib `> 0` | Menolak order baru atau modifikasi tanpa Stop Loss |
| **Anti-Double Entry** | Aktif | Memblokir duplikat posisi/pending searah di simbol yang sama |
| **Auto-Journal** | `journal.jsonl` | Mencatat otomatis setiap eksekusi, modifikasi, dan penutupan posisi secara lokal |
