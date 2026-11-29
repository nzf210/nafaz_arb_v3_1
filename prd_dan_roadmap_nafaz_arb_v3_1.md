# Roadmap Nafaz Arb V3.1 — High Aggressive

> **Status:** Roadmap (tanpa perubahan kode) · **Disusun:** 2026-11-29 · **Basis kode:** `feat/profitability-optimization` @ `b92d825`

| Atribut | Nilai |
| :--- | :--- |
| Profil strategi | High |
| Modal target per posisi | $20–$100 |
| Prioritas utama | Net profit |
| Gaya eksekusi | Agresif adaptif |
| Cakupan | Roadmap, tanpa perubahan kode |

**Prinsip:** mode High harus *agresif dalam mencari peluang*, bukan *agresif dalam membiarkan kerugian*. Jangan mulai dari menambah exchange atau menurunkan filter scanner. Mulai dari **PnL hardening → dual-leg execution → Central Risk Manager**. Setelah ketiganya lolos, barulah naikkan agresivitas scanner dan aktifkan tiga engine secara bertahap.

---

## 0. Status kode saat ini (temuan audit)

Temuan di bawah merujuk ke kode pada commit `b92d825` dan menjadi dasar prioritas roadmap.

### 0.1 PnL, fee & funding accounting (P0-1)

| # | Temuan | Lokasi | Dampak |
| :--- | :--- | :--- | :--- |
| F1 | Close selalu memakai `fallback_estimated_fees=True`; `fee_status` tetap `"complete"` walau fee hasil estimasi | `executor-py/execution_unwind.py` (`_store_pnl`), `executor-py/pnl.py` (`compute_realized_pnl`) | Net PnL tercampur estimasi tetapi terlihat terverifikasi |
| F2 | Backfill fee via `fetch_my_trades` menjumlahkan `fee.cost` tanpa melihat currency lalu ditulis sebagai `USDT`; jika `order_id` kosong, semua trade di jendela waktu ikut dihitung | `execution_unwind.py` (`_refresh_close_prices`), `execution.py` (`_execute_live_legs`) | Fee dalam BASE / token diskon salah dihitung |
| F3 | `_convert_fee_to_usdt` hanya mendukung USDT/USD dan base asset | `pnl.py` | Fee aset lain (mis. MX, OKB) → `None` / jatuh ke estimasi |
| F4 | Item funding history **tanpa timestamp lolos filter**; history kosong dikembalikan sebagai `0.0` (bukan "unknown") | `pnl.py` (`get_real_leg_funding`) | Settlement palsu; funding 0 dianggap verified |
| F5 | Fallback funding menghitung `elapsed // interval` × **rate saat ini**, bukan boundary settlement aktual × rate historis; `all_available` tetap `True` | `pnl.py` (`calculate_position_funding`, `estimate_net_exit_pnl`) | Off-by-one settlement; estimasi dianggap aktual |
| F6 | Cache funding tak terbatas (key per menit per posisi) dan dapat menyimpan hasil sebelum settlement final terposting | `pnl.py` (`_FUNDING_HISTORY_CACHE`) | Memory growth; settlement baru tertutup cache |
| F7 | `all_funding_available = True if ... else True` (no-op) | `pnl.py` (`estimate_net_exit_pnl`) | Status estimasi selalu optimistis |
| F8 | `realized_pnl_summary` memakai `COALESCE(net_pnl, realized - fees)` tanpa filter `pnl_status` | `executor-py/db.py` | Trade incomplete ikut dihitung sebagai profit |
| F9 | `closed_trades` tidak punya kolom sumber fee/funding maupun status verifikasi | `configs/init.sql` | Tidak bisa membedakan verified / estimated / incomplete |

### 0.2 Execution engine (P0-2)

| # | Temuan | Lokasi |
| :--- | :--- | :--- |
| E1 | Hanya menangani `filled_a > filled_b`; **leg B overfill** (retry market / late fill setelah cancel gagal) tidak ditangani | `execution.py` (`_execute_live_legs`) |
| E2 | Leg A: limit lalu langsung cancel tanpa jendela fill / flag IOC eksplisit → zero-fill rate tinggi | `execution.py` (`_place_leg_a`) |
| E3 | Retry leg B: attempt ≥ 1 langsung **market** tanpa cek sisa edge vs slippage + fee | `execution.py` (`_fill_leg_b_with_retries`) |
| E4 | Biaya emergency unwind tidak dihitung/persist sebagai realized loss | `execution.py` (`_handle_unhedged_leg_a`, `_emergency_unwind`) |
| E5 | Tidak ada metrik eksekusi (slippage vs VWAP sinyal, matched ratio, unwind cost) | — |

### 0.3 Risk (P0-3)

| # | Temuan | Lokasi |
| :--- | :--- | :--- |
| R1 | Logika risiko tersebar: consumer (max posisi, kill switch, asset lock), watchdog (margin, unwind unverified), exit monitor (leg drawdown) — **belum ada Central Risk Manager** | `consumer.py`, `watchdog.py`, `exit_monitor.py` |
| R2 | Belum ada daily loss limit, risk-per-idea (% equity), cap eksposur per exchange/total, maupun model equity bot | — |
| R3 | `max_open_positions` diambil dari profil pertama yang memiliki nilai (ambigu global vs per profil) | `consumer.py` (`refresh_profiles_from_db`) |
| R4 | Kill switch tidak dipicu oleh data stale, lonjakan slippage, atau unmatched exposure | `watchdog.py` |

### 0.4 Scanner & strategi (P1/P2)

| # | Temuan | Lokasi |
| :--- | :--- | :--- |
| S1 | `ComputeMetrics` hanya memakai funding saat ini × 24 jam; tidak ada stabilitas/histori funding | `scanner-go/internal/engine/matrix_evaluator.go` |
| S2 | Basis hanya dipakai sebagai filter (`max_initial_basis_spread`), bukan sumber edge | `scanner-go/internal/engine/route_builder.go` |
| S3 | Belum ada engine price-spread arbitrage | — |
| S4 | `dry_run` hanya merekam order simulasi pada harga VWAP — **belum ada paper trading** dengan fill model & PnL | `execution.py` (`_record_dry_run`) |
| S5 | Konfigurasi aktual: OKX & MEXC aktif, Bybit `enabled: false`, `enable_spot_perp_cross_cex: false`, freshness 2.500 ms / 120 s | `configs/exchanges.yaml`, `configs/scanner.base.yaml` |

---

## 1. Tahap prioritas: profit benar-benar terukur (P0)

Wajib selesai sebelum agresivitas dinaikkan.

| Area | Pekerjaan roadmap | Hasil yang diharapkan | Menutup |
| :--- | :--- | :--- | :--- |
| Fee accounting | Pisahkan fee aktual dan fee estimasi (per leg, entry & exit) | Profit bersih tidak tercampur estimasi | F1, F2 |
| Funding accounting | Validasi timestamp dan periode funding; tolak item tanpa timestamp; bedakan "kosong" vs "0" | Tidak ada funding settlement palsu | F4, F5, F7 |
| Funding cache | Cache terbatas (LRU/TTL), invalidasi setelah boundary settlement, jangan cache hasil kosong | Data funding lebih konsisten | F6 |
| PnL aggregation | Tandai PnL yang belum lengkap; statistik hanya dari `verified` | Statistik profit terverifikasi | F8, F9 |
| Fee conversion | Konversi fee aset non-USDT via harga referensi bertimestamp | Biaya transaksi lebih akurat | F2, F3 |

### Model status PnL

| Status | Definisi | Masuk statistik profit bersih? |
| :--- | :--- | :--- |
| `verified` | Kedua leg ter-price dari fill aktual; semua fee aktual dari exchange (terkonversi USDT); funding dari settlement history bertimestamp dalam rentang posisi | **Ya** |
| `estimated` | Ada komponen fee/funding hasil estimasi | Tidak — ditampilkan terpisah |
| `incomplete` | Ada leg tak ter-price / data hilang / unwind belum terverifikasi | Tidak |

Kolom yang direncanakan pada `closed_trades`: `fee_source_a`, `fee_source_b` (`actual` / `estimated` / `missing`), `funding_source` (`settlement` / `estimated` / `missing`), `pnl_verification` (`verified` / `estimated` / `incomplete`), `unwind_cost_usdt`.

**Kriteria kelulusan:** setiap posisi memiliki status PnL yang jelas (`verified`, `estimated`, atau `incomplete`). Posisi dengan data belum lengkap tidak boleh dihitung sebagai profit bersih terverifikasi.

---

## 2. Perbaiki execution engine (P0)

Setelah akuntansi PnL. Fokus: mengurangi biaya eksekusi dan risiko posisi hanya terisi pada satu sisi.

1. Tangani ketidakseimbangan fill **dua arah** — leg A lebih besar maupun leg B lebih besar (E1).
2. Gunakan **adaptive limit / IOC** untuk mengejar fill tanpa langsung membayar spread market (E2).
3. **Market fallback** hanya jika estimasi edge tersisa masih menutup slippage dan fee (E3).
4. Jika pasangan order tidak dapat diseimbangkan secara ekonomis, jalankan **unwind** dengan aturan yang jelas (reduce-only, verifikasi flat, batas biaya).
5. Catat **matched quantity, unmatched quantity, average fill price, dan biaya unwind** (E4, E5).

**KPI:** matched-fill ratio, execution slippage (vs VWAP sinyal), failed-entry rate, unwind loss, net PnL setelah semua biaya.

---

## 3. Tiga mesin strategi (P1)

| Engine | Deskripsi | Tujuan |
| :--- | :--- | :--- |
| **A. Funding Carry** | Menangkap funding berulang dan relatif stabil. Prioritaskan funding bersih setelah fee, interval pembayaran, dan perkiraan holding cost (S1). | Pendapatan berulang, posisi lebih terukur |
| **B. Aggressive Arbitrage** | Memperluas pencarian peluang antar-exchange, respons lebih cepat terhadap perubahan spread, adaptive execution (S3). | Menangkap peluang jangka pendek sebelum spread hilang |
| **C. Basis Convergence** | Selisih harga spot vs perpetual yang berpotensi menyempit. Entry mempertimbangkan basis, biaya, likuiditas, dan risiko konvergensi (S2). | Sumber profit tambahan di luar funding carry |

> **Wajib:** ketiga engine memakai **satu Central Risk Manager**. Tidak boleh ada engine yang membuka posisi seolah modal dan eksposur tidak saling berkaitan.

---

## 4. Parameter awal mode High

Rentang eksperimen untuk backtest dan paper trading — **bukan** parameter optimal yang sudah terbukti.

| Parameter | Baseline audit | Eksperimen High |
| :--- | :--- | :--- |
| Modal per posisi | $20 | $20–$100 |
| Core breakeven | 2,5 hari | 1,5–2,5 hari |
| Core net daily yield | 0,10% | 0,10–0,15% |
| Fast breakeven | 0,8 hari | Maks. 0,8 hari |
| Fast net daily yield | 0,15% | 0,15–0,20% |
| Volume 24 jam | $5 juta | $3–5 juta |
| Orderbook freshness | 2.500 ms | 1.000–1.500 ms |
| Funding freshness | 120 detik | 30–60 detik |

Jangan menurunkan filter volume atau yield secara otomatis. Parameter High dijalankan sebagai **profil eksperimen terpisah**, dan setiap perubahan harus diuji terhadap fill rate, slippage, biaya, dan profit bersih.

---

## 5. Risk manager & alokasi modal (P0)

Usulan kebijakan awal untuk diuji:

- Modal posisi $20–$100, disesuaikan dengan minimum order exchange dan estimasi biaya.
- Risiko maksimum per ide: **0,5–1%** dari total modal bot.
- Maksimum posisi aktif awal: **1–2** sampai hasil paper trading tervalidasi.
- Batas kerugian harian awal: **2%** modal bot → hentikan entry baru dan evaluasi posisi terbuka.
- Larang penambahan posisi ketika data funding, orderbook, atau status fill belum valid.
- Kill switch untuk: gangguan exchange, data stale, unmatched exposure, lonjakan slippage (R4).
- Satu sumber kebenaran untuk `max_open_positions` global vs per profil (R3).

Angka risiko di atas adalah rancangan awal, bukan jaminan bahwa risiko aktual selalu berada di bawah batasnya.

---

## 6. Perluasan exchange & route (P1)

Kondisi saat ini: OKX & MEXC aktif, Bybit nonaktif, `enable_spot_perp_cross_cex: false`.

1. Optimalkan route **OKX–MEXC** terlebih dahulu.
2. Validasi minimum notional, precision, fee, rate limit, margin, dan unwind.
3. Uji **Bybit sebagai canary** setelah seluruh pemeriksaan lolos.
4. Baru uji **Spot-Perp Cross-CEX** dengan alokasi modal dan collateral terpisah.
5. Perluas route hanya jika tambahan peluang tidak mengorbankan kualitas eksekusi.

---

## 7. Gerbang pengujian sebelum live

| Gate | Nama | Kriteria lulus |
| :--- | :--- | :--- |
| 1 | PnL audit | Funding, fee, dan net PnL dapat direkonsiliasi dengan exchange. Data `incomplete` / `estimated` tidak dianggap profit terverifikasi. |
| 2 | Execution simulation | Lulus uji partial fill dua arah, order timeout, retry, market fallback ber-edge-guard, dan unwind. |
| 3 | Paper trading | Ketiga engine berjalan tanpa modal riil (membutuhkan paper engine dengan fill model — S4). Diukur: net PnL, fill ratio, slippage, drawdown. |
| 4 | Small live canary | Mulai dari modal minimum yang didukung exchange, bukan langsung $100. |
| 5 | Scale up | Ukuran posisi naik bertahap hanya jika hasil live konsisten dengan paper trading dan PnL terverifikasi. |

---

## 8. Urutan deliverable pengembangan

| Urutan | PR | Deliverable | Prioritas | Area kode utama | Menutup |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | PR-1 | PnL, funding, dan fee accounting hardening | P0 | `pnl.py`, `execution_unwind.py`, `execution.py`, `db.py`, `init.sql`, `telegram_formatters.py` | F1–F9 |
| 2 | PR-2 | Dual-leg execution dan unwind protection | P0 | `execution.py`, `execution_unwind.py`, tabel metrik eksekusi | E1–E5 |
| 3 | PR-3 | Central Risk Manager | P0 | `risk_manager.py` (baru), `consumer.py`, `watchdog.py`, `runtime_settings` | R1–R4 |
| 3a | PR-3a | Paper trading engine (prasyarat Gate 3) | P0 | executor (mode paper) | S4 |
| 4 | PR-4 | Dynamic signal dan threshold | P1 | `scanner.base.yaml`, `route_builder.go` | — |
| 5 | PR-5 | Funding Carry Engine enhancement | P1 | `matrix_evaluator.go`, adapter funding | S1 |
| 6 | PR-6 | Aggressive Arbitrage Engine | P1 | engine Go baru + profil | S3 |
| 7 | PR-7 | Bybit canary dan route expansion | P1 | `exchanges.yaml`, adapter Bybit | S5 |
| 8 | PR-8 | Basis Convergence Engine | P2 | `route_builder.go`, `exit_policy.py` | S2 |
| 9 | PR-9 | Dynamic capital allocation | P2 | `risk_manager.py` | — |
| 10 | PR-10 | Performance dashboard dan auto-tuning (hanya dari PnL `verified`) | P2 | Telegram / dashboard | — |

---

## 9. Arsitektur target

```mermaid
flowchart TD
    A["Market Data & Opportunity Scanner<br/>Orderbook • Funding • Basis • Liquidity"]
    A --> B1["Funding Carry"]
    A --> B2["Aggressive Arbitrage"]
    A --> B3["Basis Convergence"]
    B1 --> C["Central Risk Manager<br/>Position sizing • Exposure • Kill switch • Capital allocation"]
    B2 --> C
    B3 --> C
    C --> D["Execution & Unwind Engine<br/>Adaptive limit • IOC • Fill matching • Reconciliation"]
    D --> E["Verified Net PnL & Performance Dashboard"]
```

---

## 10. Rekomendasi keputusan

Jangan mulai dari menambah jumlah exchange atau menurunkan filter scanner. Mulai dari **PR-1 (PnL hardening)**, **PR-2 (dual-leg execution)**, dan **PR-3 (Central Risk Manager)**. Setelah ketiganya lolos Gate 1–2, bangun paper engine (Gate 3), lalu naikkan agresivitas scanner dan aktifkan tiga engine secara bertahap.
