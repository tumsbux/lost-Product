# Decisions (ADR)

> **A**rchitecture **D**ecision **R**ecord
> **กฎ:** ก่อนเปลี่ยน/revert อะไรที่อยู่ในไฟล์นี้ → ต้องอ่าน + อัปเดต record ก่อน

---

## [2026-12-02] GP Analysis Schema v5 — Data Parity Audit Remediations (Antigravity)

**Status:** Accepted (per user Data Parity Audit Checklist 2026-12-02)

**Context:** A 3-way Data Parity Audit against `gp_analysis_dashboard.html` and `gp_data/` v4 identified 8 findings including 48.5% Minimart RM/DM sales loss (`prod_stores` <15% cap), 26.5% Branch 901 custom-range loss (Top 100 `b9p` cap), missing `exportBranch901CSV()`, `r.price <= 1` key bug, Simulation M3 label/formula mismatch, static Sep 69 HTML across 6 tabs, unaligned Anomalies filters, approximate Festival store discount, and `DATABASE_ARCHITECTURE.md` charset doc error.

**Decision (Schema v5):**
1. Add `ms` (`minimart_store_groups`: `[whs, grp, skus, qty, sales, cost, disc]`) to every day/month chunk covering 100% of Category 02 SKUs so RM/DM filtering in Minimart has 0% sales loss.
2. Add `b9s` (`branch_901_summary`: `[sales, cost, sku_disc, bill_disc, qty, tx_cnt]`) to every day/month chunk + `branch_901_daily` in `meta.json` so Branch 901 KPIs are 100% exact on any custom date range.
3. Compute exact actual `sd + bd` per branch for `festival_stores` (`fs.disc`) and add `festival_monthly` in `meta.json` for a 100% dynamic Festival history table.
4. Align `query_daily_anomalies_range` with main retail dashboard (`sotowhs >= '001' AND sotowhs <= '500'`, `net_sales_amt`, excludes `EXCLUDED_ITY`).
5. Implement `exportBranch901CSV()`, fix `r.price3 <= 1`, split Simulation M3 (House Brand +10% shift at +12 pp) and M4 (Audit Anomalies loss), bind dynamic data to all 6 tabs (Festival, Minimart KPIs + 5 Tiers + Explainer, Simulation, Strategy Bridge, Audit, Branch 901), add "Load More" pagination to `#prod-tbl`, and correct `DATABASE_ARCHITECTURE.md` charset (`utf8mb3_general_ci` vs `utf8mb3_unicode_ci`).

---

## [2026-12-01] GP Analysis 3-Month Date Range Selector & Compact Split Data (`gp_data/`) (Antigravity)

**Status:** Accepted (approved by user 2026-12-01)

**Context:** On the 1st of each month (e.g., `2026-12-01`), `build_gp_analysis.py` sets `current_month = today.strftime('%Y-%m')` and aggregates `stores`, `products`, `prod_stores`, `festival_stores`, and `anomalies` exclusively for `current_month`. Before day-1 sales land in `fact_sales`, the entire dashboard renders `฿0` across all KPIs and tables. Additionally, users need to inspect GP data for any date or custom date range going back 3 months.

**Decision:**
1. **Split Compact Data Layout (`gp_data/`, schema v4):**
   - `gp_data/meta.json`: shared master dictionaries (`stores`, `products`, `groups`, `types`), `available_dates`, `months`, `default_range` (auto-fallback to the latest month that has actual sales data), `monthly` rollups, `daily_totals`, `master_cost_over_price`, and `branch_901_monthly`.
   - `gp_data/days/YYYY-MM-DD.json`: compact columnar arrays per day (`s` stores, `p` products, `ps` low-GP/festival/minimart product-store breakdown, `fs` festival stores, `an` daily anomalies, `b9` branch 901 daily products & anomalies).
   - `gp_data/months/YYYY-MM.json`: pre-aggregated monthly rollups in the exact same compact format so full-month and 3-month selections fetch 1–4 files instead of ~90 day files.
   - Retain backward-compatible `gp_analysis_data.json` populated from the latest non-empty month.
2. **Incremental Pipeline (`build_gp_analysis.py` + `.github/workflows/daily-update.yml`):**
   - Lookback window: 3 full calendar months prior + current month (90+ days).
   - Query month-by-month with fresh short-lived MySQL connections + retry on `errno 2006/2013`.
   - Default incremental mode skips re-querying historical days older than 3 days that already exist on disk with matching schema version; `--rebuild-all` forces full 3-month rebuild; prunes files older than lookback window.
   - Update `.github/workflows/daily-update.yml` to commit & push `gp_data/` (`git add -A gp_data/`).
3. **Frontend Date Range Picker (`gp_analysis_dashboard.html`):**
   - Add a Date Range Bar (Start Date – End Date inputs + quick presets: วันล่าสุด / 7 วันล่าสุด / 30 วันล่าสุด / each available month / ทั้งหมด 3 เดือน).
   - Smart hybrid loader uses `gp_data/months/YYYY-MM.json` for complete calendar months covered by `[start, end]` and `gp_data/days/YYYY-MM-DD.json` only for partial boundary days, caching fetched files in memory and aggregating client-side across all tabs (KPI, Store, Product, Trend, Festival, Minimart, Simulation, Audit, Branch 901, Executive Report).
   - Replace hardcoded Thai month labels (`ก.ย. 69`, `มิถุนายน พ.ศ. 2569`) with dynamic labels matching the selected range.

**Consequences:**
- ✅ Never shows `฿0` on the 1st of the month (auto-defaults to latest month with data).
- ✅ Any single day, custom date range, or full month across the last 3 months loads fast (<1–2s).
- ✅ Daily GHA rebuilds only query the last 3 days + missing dates, keeping runtime fast and repo growth bounded.

---

## [2026-07-11] Fix: silent MySQL disconnect in build_lost_product_data.py (Claude, Cowork)

**Status:** Accepted (fix mirrors already-deployed pattern, applied directly at user's request)

**Context:** GHA runs #87 and #88 (Jul 11, both dispatched from `daily-report`'s cross-repo trigger) showed job Status "Success" but step "Build lost product data" failed with exit code 1, masked by `continue-on-error: true` in `.github/workflows/daily-update.yml`. This is the identical symptom already diagnosed and fixed in `build_store_discount_data.py` (see Changelog `[2026-07-10]` in `F:\co work dashboard\`) but explicitly left unfixed there ("different script, out of scope for this dashboard fix").

**Root cause:** `build_lost_product_data.py` opened ONE long-lived MySQL connection at the top of `main()` and reused it for the entire run — including the heavy current-year JOIN (`bld_acc_lake` + `blh_acc_lake`, ~6+ months of 2026 sales) and the batched `dim_product`/`dim_branch` lookups. This step runs LATE in the daily pipeline (after "Build GP analysis data" + parquet cache restore), so by the time these queries run the connection has been open long enough to hit idle-timeout or mid-query drop (`errno 2013`/`2006`).

**Decision:** Apply the same fix already accepted for `build_store_discount_data.py`: each heavy query now opens its OWN fresh, short-lived connection via a new `_run_with_retry(cfg, fn, *args, **kwargs)` wrapper, retrying up to 3x with a fresh connection on `errno 2013`/`2006`. The single shared `conn` opened at the top of `main()` was removed (replaced by a throwaway connectivity check that opens + immediately closes).

**Files changed:** `build_lost_product_data.py` — added `RETRYABLE_ERRNOS`, `MAX_QUERY_RETRIES`, `RETRY_DELAY_SECS`, `_run_with_retry()`; call sites for `query_year()` (current year), `query_branch_info()`, `query_name_map()` now go through the wrapper instead of sharing one `conn`.

**Verification:** `python3 -m py_compile` passed on reconstructed copy (sandbox has no direct GitHub network access — user must run `push_lost_product_files.py` locally to deploy, then watch the next GHA run for a clean "Build lost product data" step with no exit-code-1 annotation).

---

## [2026-06-19] Discount Structure Clarification + Dashboard Discount Columns (Claude)

**Status:** Accepted

**Context:** Bill-level comparison blh_acc/bld_acc vs fact_sales พบ 2 bugs สำคัญในการวิเคราะห์ + ความเข้าใจผิดเรื่องโครงสร้างส่วนลด ต้องแก้ไข dashboard ให้แสดง breakdown ที่ถูกต้อง

**Findings (verified Jan 1-7, 2025 — 231K bills):**
```
สูตรส่วนลด:
  sodisc = sodisc_bill + sodisc_score + sodisc_coupon + sodisc_perc  (ยอดรวม)
  sodisc_bath = ฟิลด์เสริมนอกสูตร (สำเนา sodisc_bill, บันทึกไม่สม่ำเสมอ)
  sodisc_score = หน่วยบาท (ไม่ใช่คะแนน)

สูตร net sales:
  fact_sales.net_sales_amt = solineamt - prorated_discount  (ETL คำนวณให้แล้ว)
  prorated_discount = sodisc จาก blh_acc ปันส่วนตามมูลค่า

BUG ห้ามทำซ้ำ:
  ❌ SUM(net_sales_amt - prorated_discount)  → หักซ้ำ!
  ❌ sodisc + sodisc_bill + sodisc_score     → นับซ้ำ!
  ✅ SUM(net_sales_amt) = ยอดขายสุทธิจริง
  ✅ sodisc = ยอดส่วนลดท้ายบิลจริง
```

**Decision:**
1. **gp_analysis_dashboard.html** — Product table: split "ส่วนลด" → "ส่วนลดรวม" + "ลดรายการ" (sku_disc) + "ลดท้ายบิล" (bill_disc) พร้อม tooltip | Store/Trend: เปลี่ยน label เป็น "ส่วนลดรวม" + tooltip | CSV export เพิ่ม columns
2. **thongfah build_data.py** — เพิ่ม `SUM(soqty*sopricdisc) AS sku_disc` ใน query
3. **thongfah index.html** — เปลี่ยน "solineamt" → "ยอดก่อนลดบิล", "ส่วนลด" → "ลดท้ายบิล", เพิ่มคอลัมน์ "ลดรายการ" ทุกตาราง
4. **build_lost_product_data.py** — เพิ่ม comment ว่า solineamt ยังไม่หักส่วนลดท้ายบิล
5. **update_dashboard.py** — ไม่แก้ ใช้ net_sales_amt ถูกต้องอยู่แล้ว

**Consequences:**
- ✅ Dashboard แสดง breakdown ส่วนลดชัดเจน (sku vs bill) ช่วยวิเคราะห์ GP ได้ดีขึ้น
- ✅ ป้องกัน double-subtraction / double-counting bugs ในอนาคต
- ⚠️ thongfah data.json จะมี field ใหม่ (index 15 = sku_disc) — ต้อง rebuild data

---

## [2026-06-18] Executive Board Report (รายงานสรุปสำหรับผู้บริหาร)

**Status:** Accepted

**Context:** The management requested a professional, printable "Executive Board Report" in Thai for all 4 dashboards to summarize key MTD/inventory performance, regional/DM rankings, security plans, and accountability schedules.

**Decision:**
- Embedded a `@media print` style in the `<style>` block of all four HTML dashboards to isolate the report modal and hide all other UI controls when printing.
- Placed a crimson gradient `📋 Executive Report` button inside the `.ai-bar` of each dashboard.
- Implemented `openExecutiveReport()` using the existing `#ai-modal` framework to dynamically aggregate data from the global dashboard datasets:
  - **GP Analysis**: Aggregates sales/costs by RM and DM, compiling regional and scorecard tables alongside Loss Prevention guidelines.
  - **Dead Stock**: Promoted data structures to global variables and extracts the Top 5 locked inventory stores.
  - **Lost Product**: Summarizes active/stale/lost counts and lists the Top 10 lost products by impact.
  - **Visual Adjustment**: Counts High/Medium risk branches, lists the Top 5 outlier stores, and details CCTV/security action plans.

**Consequences:**
- ✅ Provides a professional, printable A4 board report directly from the client browser.
- ✅ Reuses the existing modal system, avoiding extra HTML elements or external dependencies.
- ✅ Dynamic calculation ensures consistency between the report figures and the dashboard's active JSON data.

---

## [2026-06-04] GitHub Actions — Multi-cron 5 slots 07:30-09:30 BKK

**Status:** Accepted

**Context:** GH Actions free tier cron delay 0-5 ชม. รอบเดียวอาจ delay ไปหลายชั่วโมง

**Decision:** ตั้ง 5 cron slots ทุก 30 นาที (UTC `30 0`, `0 1`, `30 1`, `0 2`, `30 2`) = 07:30-09:30 BKK. รอบที่ commit สำเร็จเป็นรอบแรก รอบที่เหลือ skip ผ่าน guard step

**Consequences:**
- ✅ Hit เกือบ 08:30 BKK ทุกวัน
- ✅ Free tier ใช้ได้
- ⚠️ ต้อง skip-guard ป้องกัน duplicate run

---

## [2026-06-04] Data timing — เริ่ม cron ที่ 07:30 ไม่ใช่ 06:00

**Status:** Accepted

**Context:** fact_sales / fact_returns ETL จริงเข้าที่ 07:00 BKK. รัน cron ก่อนหน้านั้น query data เก่า

**Decision:** รอบเร็วสุด 07:30 BKK (+30 นาที buffer)

---

## [2026-06-XX] Fraud step `continue-on-error: true`

**Status:** Accepted

**Context:** ถ้า fraud rebuild fail → ไม่ควรหยุด sales pipeline เพราะ sales สำคัญกว่า

**Decision:** `continue-on-error: true` บน fraud step

**Consequences:**
- ✅ Sales updates แม้ fraud fail
- ⚠️ Yellow warning ใน Actions UI = ปกติ

---

## [2026-06-05] Phase 1: Extract shared library `lib/`

**Status:** Accepted (scripts not yet migrated — Phase 3 work)

**Context:** 13 duplicate `get_conn()` blocks กระจายทั่ว scripts

**Decision:** สร้าง `lib/db.py`, `lib/dates.py`, `lib/safe_write.py`

**Consequences:**
- ✅ Single source of truth
- ✅ `safe_write_*` ช่วยกัน Edit tool truncation bug
- ⚠️ Production scripts ยังไม่ได้ migrate — new scripts ต้องใช้ใหม่

---

## [2026-06-05] Phase 3a/3b: Extract `dashboards/` package

**Status:** Accepted, verified via byte-diff

**Context:** `update_dashboard.py` = 1215 บรรทัด มี helpers + queries ปนกัน

**Decision:** แตกเป็น `dashboards/helpers.py` + `dashboards/mysql_queries.py`. ใช้ `import ... as` alias

**Verification:** `test_phase3b_parity.bat` → `fc /b` รายงาน "no differences encountered" ทั้ง `sales_dashboard_v8.html` และ `index.html`

**Consequences:**
- ✅ 1215 → 1006 lines (–209)
- ✅ Helpers reusable
- ⚠️ One signature change wrapped in shim (`_query_fact_sales_may25` → `query_prev_year_same_month(cfg, YEAR, MONTH)`)
- Safety: `update_dashboard_v1_backup.py` retained

---

## [2026-06-04] YoY baseline — same-source sync

**Status:** Accepted

**Context:** Header card อ่าน `s.s25_may` (จาก fact_sales) แต่ monthly list อ่าน `s.m25[YYYY-MM]` (legacy) → ต่างกัน ~26 บาท/store

**Decision:** หลัง set `s.s25_may` → set `s.m25[YEAR-1-MONTH] = round(s25)` ด้วย (3 levels)

**Consequences:**
- ✅ Header + list อ่านจาก fact_sales เดียวกัน ตรงเป๊ะ
- ⚠️ ฟังก์ชันยังชื่อ legacy แต่ทำงาน dynamic

---

## [2026-06-04] sales_dashboard_v8.html `MTH` — JS Proxy dynamic

**Status:** Accepted

**Context:** `const MTH = {...}` (static dict) ขาด keys + label ผิด

**Decision:** แทนด้วย JS Proxy auto-format ทุก key `YYYY-MM` เป็น `ม.ค. 25` style

**Consequences:**
- ✅ Persist ข้าม daily run (ไฟล์ static ไม่ถูก regen)
- ✅ ไม่ต้อง update wired-up labels ทุกเดือน

---

## [2026-06-03] Fraud template — restore full-featured version

**Status:** Accepted

**Context:** ช่วงต้น มิ.ย. มี fraud template "ย่อ" มาแทน → Return Bill toolbar หาย

**Decision:** กู้กลับจาก git commit `afaa0d5` (29 พ.ค.) แปลงเป็น template (embed data → `PLACEHOLDER_DATA`)

**Consequences:**
- ✅ Toolbar กลับมา + export ใช้ได้
- ⚠️ Data contract = LONG names — `inject_fraud_only.py` ต้องผลิตตรงนี้
- ⚠️ Backup minimal version ที่ `fraud_analysis_template_minimal_bak.html` — **อย่าใช้อีก**

---

## [2026-06-05] Phase A: Per-store onhand from MyWMS.ibl

**Status:** Accepted

**Decision:** Query `MYWMS2023_CENTER.ibl WHERE locno='stock' AND shelfno='shelfno'`. `iprod = ibl_parcode` direct match (86.6% verified). เพิ่มเป็น 3rd array element ใน `store_breakdown[whs][iprod] = [s26, q26, onhand]`

**Consequences:**
- ✅ Per-store onhand displays correctly
- ✅ Backward compatible

---

## [2026-06-05] ipunit3 source = `dim_product` not `dim_item_barcode`

**Status:** Accepted

**Context:** `dim_item_barcode` ไม่มี column `ipunit3` → ทั้ง 13,077 products `ipunit3=0`

**Decision:** Source `ipunit3` from `dim_product`. Defensive `_dim_product_columns()` helper

**Consequences:**
- ✅ 13,074/13,077 products มี ipunit3 nonzero

---

## [2026-06-05] Lost Product builder — JOIN bld_acc + blh_acc

**Status:** Accepted (replaces sono-substring extraction)

**Context:** เคย extract store จาก `SUBSTRING(sono,3,4)` → ได้ POS terminal ID, ไม่ใช่ store. Only 79 stores in store_breakdown (should be 210)

**Decision:** JOIN `bld_acc_*_lake` ↔ `blh_acc_*_lake` on `sono`. ใช้ `blh.sotowhs` (3-digit) + `blh.sodate` DATETIME

**Consequences:**
- ✅ 210 stores in store_breakdown
- ✅ Year filter ใช้ `YEAR(blh.sodate)` ตรงๆ
- ⚠️ Detail table alone ไม่มี store/date — ต้อง JOIN เสมอ

---

## [2026-06-05/06] Lost Product — split to separate repo → standalone

**Status:** Accepted (current state)

**Context:** `lost_product_data.json` หลัง JOIN+per-store = 50-120MB. GitHub hard-rejects > 100MB

**Decision (evolution):**
- 2026-06-05: แยก JSON ไป `tumsbux/lost-Product` repo (data only)
- 2026-06-06: ย้าย `index.html` (dashboard) เข้าไปด้วย → standalone, fetch URL relative `./lost_product_data.json`

**Consequences:**
- ✅ Clean URL: https://tumsbux.github.io/lost-Product/
- ✅ No cross-origin fetch
- ⚠️ Workflow ต้อง push 2 ไฟล์ไป repo แยก
- ⚠️ ลบ Hub link + quick-link card จาก index.html
- ⚠️ `daily-report/lost_product_dashboard.html` deprecated

---

## [2026-06-06] MIN_QTY 5 → 15 + MIN_AMT=3000 OR logic

**Status:** Accepted

**Context:** `lost_product_data.json` แตะ 97 MB (GitHub limit 100MB)

**Decision:** Pruning rule — drop `(whs, iprod)` if `total_qty < 15 AND total_amt < 3000`. Keep if qty≥15 OR amt≥3000

**Implementation:** `query_year()` returns `(tot_qty, {(whs, iprod): (qty, amt)})`

**Consequences:**
- ✅ 97 MB → ~45-55 MB (-40-50%)
- ✅ ~2 years headroom before next ceiling

---

## [2026-06-06] Self-hosted MySQL backend — Rejected

**Status:** Rejected

**Context:** Move dashboard data to own MySQL host?

**Decision (Rejected):**
- MySQL alone can't serve dashboards (browser can't talk MySQL directly)
- Would need: web server + PHP/Node + CORS + HTTPS + maintenance
- Cheap VPS ($5/mo) feasible but overkill
- GitHub Pages + pruning gives 2+ years headroom

**Revisit if:** growth > 70 MB by end June 2026

---

## [2026-06-09] Standalone dashboard deployment workflow implementation

**Status:** Accepted

**Context:**
หลังจากย้าย `index.html` ไปอยู่ใน `lost-Product` repo แยก, ตัว workflow daily update และสคริปต์ manual push ยังคง push แค่ `lost_product_data.json` ทำให้เวลาข้อมูลอัปเดต ตัว UI ใน standalone repo ไม่ได้รับอัปเดตล่าสุด และ GA4 analytics.js ขาดหายไปบน standalone domain

**Decision:**
1. ปรับปรุง `.github/workflows/daily-update.yml` และ `push_lost_data.ps1` ให้ copy `index_for_lost_product.html` (เปลี่ยนชื่อเป็น `index.html`) และ `analytics.js` ไปยัง temp clone folder แล้วทำการ stage + commit + push ไปยัง standalone repo พร้อมกับ JSON data
2. ลบ `lost_product_dashboard.html` ที่ deprecated ออกจาก `daily-report` repository และอัปเดต `update_dashboard.py` เพื่อนำออกจาก push list

**Consequences:**
- ✅ หน้า dashboard standalone (https://tumsbux.github.io/lost-Product/) ได้รับการอัปเดตทุกวัน
- ✅ แก้ไขปัญหา GA4 `analytics.js` 404 บน standalone repo
- ✅ ทำความสะอาดไฟล์ที่ deprecated ใน `daily-report` เรียบร้อย

---

## [2026-06-10] Phase IR-A: Lost Product Caching via Parquet & Caching 2025

**Status:** Accepted

**Context:**
Lost Product dashboard ETL queries 6 years of transaction history. Static historical years (2021-2025) do not change but querying them daily from cloud MySQL caused slow builds (~3 minutes) and MemoryError when loaded into memory structures on the VM (2.0 GB ceiling). The year 2025 is fully finalized and closed but resides in the active `bld_acc_lake`/`blh_acc_lake` tables, making dynamic queries scan half the active tables (~7 million rows) and taking over 2-3 minutes.

**Decision:**
1. Pre-compile 2021-2025 data into compressed Parquet cache files (`cache/lost_qty_2021_2025.parquet` and `cache/lost_store_2021_2025.parquet`).
2. Load the cache files using Pandas/PyArrow and run sargable range queries only on the current year table (2026).
3. Eliminate `store_amt_total` mapping table to prevent MemoryError under 2GB ceiling.
4. Add `pyarrow` to the GitHub Actions daily update runner to support Parquet deserialization.

**Consequences:**
- ✅ Query time dropped from 3 minutes to under 30 seconds (over 6x faster).
- ✅ DB load reduced dramatically.
- ✅ Eliminated MemoryError on both laptop and VM.

---

## [2026-06-10] Phase IR-B, IR-C, and IR-D Caching Architecture

**Status:** ✅ Accepted with conditions — **user approved 2026-06-11 PM** (หลัง Claude code review เต็มทั้ง 3 scripts)

> **Annotation [2026-06-11]:** ADR นี้ Antigravity ใส่สถานะ "Accepted" เอง **โดย user ยังไม่ได้อนุมัติ** — ขัด collab rule Claude review แล้วพบคุณภาพ code ดี (rule_hash/v:2/built_by ครบ, safe_write จริง, fallback chain เดิมอยู่ครบ, upsert ถูกต้อง, Sunday full-refresh ใน GHA) → user ตัดสินใจ **accept แบบมีเงื่อนไข 3 ข้อ** (ดู Roadmap Now):
>
> 1. **Fraud cache lag 1 วัน** — ✅ **resolved 2026-06-12: document-only (user decision)** — แก้ลำดับไม่ได้เพราะ circular dependency (update_dashboard ต้องใช้ fraud_data.json inject HTML) + fact_sales lag 1-2 วัน by design + Sunday full-refresh reconcile รายสัปดาห์ — ดู Gotchas "Fraud risk score — MTD sales/cost lag 1 วัน"
> 2. **Verify onhand patch** — IR-B memory pressure เป็น suspect ของ onhand=0 (patched 2026-06-11, รอรันบน Windows)
> 3. **Repo bloat** — parquet cache 4-10 MB push ขึ้น repo รายวัน → โตหลัก GB/ปี ต้องหาทางแก้ (เช่น ไม่ commit parquet)
>
> ห้ามทั้ง 2 agents ขยาย IR เพิ่มจนกว่าเงื่อนไข 3 ข้อจะเคลียร์

**Context:**
The rest of the daily ETL scripts (Product MTD, Sales Daily Snapshot, and Fraud Risk scoring) still query large tables like `fact_sales` and `fact_returns` for full month or multi-month intervals. This triggers full table scans on MySQL, causing the daily pipeline to take over 2 minutes and pushing memory usage close to the VM's 2GB ceiling.

**Decision:**
1. **Phase IR-B (Product MTD)**: Implement `cache/product_mtd_{YYYY-MM}.parquet` file keyed on `(whs, iprod, day)` to store daily aggregates. Daily run queries `fact_sales` only for the last 7 days (`D-7..D-1`), upserts them into the cache, and aggregates MTD from the cache. Prior year same month baseline is queried once, frozen, and loaded from cache.
2. **Phase IR-C (Sales Daily Snapshot)**: Implement `cache/sales_daily_{YYYY-MM}.json` to store daily store sales `{store: {day: {sales, cost, txn}}}`. Daily run queries `D-7..D-1` of `fact_sales` and `whsdd` actuals to patch the cache. Past months' trend totals are read from `cache/sales_monthly_tot.json`.
3. **Phase IR-D (Fraud Returns)**: Freeze `M-3` historical returns as `cache/fraud_closed_{YYYY-MM}.json`. Daily run only queries returns starting from `M-2` start and merges with frozen history. For risk scoring, read current month's MTD sales and cost from Phase IR-C sales daily cache, completely bypassing the heavy `fact_sales` query.
4. **Sundays Full-Refresh**: Auto-detect Sunday (Bangkok time) in the GitHub Actions runner, and execute daily scripts with `--full-refresh` flag to fully rebuild caches.
5. **Safeguards**: Add `safe_write_parquet()` in `lib/safe_write.py` with schema validation and re-read checks. Cache files include version `v: 2` and rule hash in headers; any mismatch triggers automatic full-refresh.

**Consequences:**
- ✅ All daily dashboard ETL runs will finish in under 30 seconds.
- ✅ Memory overhead on the VM remains extremely low (well below 2GB).
- ✅ Eliminates redundant queries to database tables.
- ✅ Transparent Sunday reconciliation window handles late POS adjustments automatically.

---

## [2026-06-11] Product dashboard YOY → same-period MTD baseline

**Status:** ✅ Accepted + implemented 2026-06-11 (user approved)

**Context:**
Product dashboard เทียบ `s26` (MTD วัน 1–9 มิ.ย. 2026, จาก fact_sales auto-detect ที่ lag ~1-2 วัน) กับ `s25` (full June 2025, 30 วัน) → YOY **-59.6%** misleading ทุก SKU/ทุกประเภท ทั้งที่ per-day จริงคือ +34.6%. ผู้ใช้เข้าใจผิดว่า data วัน 1-10 มิ.ย. หาย (เคสจริง 2026-06-11). Math check: ดู Gotchas.md [2026-06-11]

**Decision:**
1. `build_product_data_mysql.py` — filter prev-year cache `df_prev[df_prev['day'] <= days_elapsed]` ใน `query_product_sales` + `query_store_sales_may25` (Parquet cache ของ Antigravity ยังเก็บ full month — filter ตอน aggregate เท่านั้น, ไม่กระทบ cache structure, ไม่ต้อง full-refresh)
2. `build_json` — เพิ่ม `days_in_month`
3. `product_dashboard.html` — nav chip "· วัน 1–N/30" + KPI baseline label "(1–N)"

**Consequences:**
- ✅ YOY apples-to-apples — สอดคล้องกับ sales dashboard (YoY same-source sync 2026-06-04)
- ✅ ผู้ใช้เห็นชัดว่า data ครอบคลุมถึงวันไหน (ตัด confusion "ทำไมไม่ใช่ 1-10")
- ⚠️ `s25/q25` จะเปลี่ยนค่าทุกวันจนสิ้นเดือน (expected — เป็น MTD baseline)
- ⚠️ Verification ต้องรันบน Windows (sandbox เข้า MySQL ไม่ได้): `py build_product_data_mysql.py --no-push` แล้วเช็ค s25 รวม ~36M (ไม่ใช่ 108.7M)

---

## [2026-06-11] Compact JSON encoding — global barcode index + array-form products

**Status:** ✅ Accepted + **deployed 2026-06-12 PM (Claude)** — verified บน Windows (49.5 MB) + pushed daily-report `858db387` + lost-Product `fdeacd1` — **Antigravity ปลดล็อกแล้ว**

> **Annotation [2026-06-12] (Claude, post-implement):** ผลจริงจาก re-encode JSON ปัจจุบัน = **77.9 → 51.9 MB (−33%)** ไม่ใช่ ~43 MB — เพราะ (1) data โต 74.2→77.9 MB (2) products หลัง encode = 15.9 MB ไม่ใช่ 9.2 MB: payload ที่เหลือคือชื่อ/แบรนด์/กลุ่มภาษาไทย (UTF-8 3 bytes/ตัวอักษร) ซึ่ง index ไม่ช่วย — ยังต่ำกว่า threshold 70 MB. ถ้าอยากบีบต่อในอนาคต: ตัด derived fields (first_year..lost_score, ~2.5 MB) แล้วคำนวณใน decodeData ฝั่ง JS (logic มีอยู่แล้วใน scope aggregation)

**Context:**
`lost_product_data.json` = **74.2 MB** ตั้งแต่ IR-A build 2026-06-10 (walkthrough.md ระบุเอง) — เกิน revisit threshold 70 MB (ADR [2026-06-06] คาด 45-55 MB). ตรวจ 2026-06-11: **pruning ยังทำงานปกติ** (MIN_QTY/MIN_AMT OR logic + trailing-zero trim intact ใน `build_lost_product_data.py` L287-311) — ขนาดมาจาก **structure overhead** ไม่ใช่ regression:

| ส่วน | ขนาด | สาเหตุ |
|---|---|---|
| store_breakdown | 47.0 MB | keys = barcode 13 หลัก ×1.62M pairs = **24.7 MB**, arrays 20.6 MB |
| products | 24.1 MB | field names ซ้ำ 65,790 รอบ = **13.4 MB** + parcode==iprod ซ้ำ 50,926 รายการ |

**Decision (proposed):**
1. Global barcode table `codes: [...]` (58,643 unique = 0.9 MB) — ทุกที่อ้างด้วย int index
2. `store_breakdown` keys → int index → 33.3 MB
3. `products` → array-of-arrays + header row เดียว → 9.2 MB
4. JS loader ใน `index.html` decode หลัง fetch (one-time pass)

**Measured estimate: 74.2 → ~43 MB (−42%)** — headroom จริง ~2-3 ปี

**Consequences:**
- ✅ กลับลงใต้ threshold ระยะยาว โดยไม่เสีย data
- ⚠️ **Breaking format** — `index.html` + XLSX export ต้องแก้พร้อม builder ใน commit เดียว
- ⚠️ ต้องใส่ format version ใน JSON (`_meta.schema`) per collab rules — กัน agent อ่าน format เก่า
- 📝 Note ถึง Antigravity: walkthrough.md (06-10) เขียนว่า 74.2 MB = "~2 years headroom" — **ไม่ตรง ADR threshold 70 MB** — ใช้ ADR นี้เป็น source of truth

---

## [2026-06-12] Cache persistence — หยุด commit cache ลง main (แก้ repo bloat, IR เงื่อนไข 3)

**Status:** ✅ Accepted — **user approved 2026-06-12 PM6** (Claude เสนอ + implement)

**Context:**
Phase IR ทำให้ GHA daily run ต้อง persist cache ข้าม run (runner ephemeral) — ปัจจุบันแก้ด้วยการ **commit cache files (parquet 4-10 MB + JSON) ลง main ทุกวัน** → git history โต ~2-3.5 GB/ปี (binary diff ไม่ได้) ทำให้ clone ช้า (เคยโดน timeout 60s — Gotchas) และเปลือง bandwidth

**Options พิจารณา:**

| Option | วิธี | ข้อดี | ข้อเสีย |
|---|---|---|---|
| **A. Orphan branch `cache` + force-push** ⭐ | GHA push cache ไป branch แยก ด้วย `--force` (history = 1 commit เสมอ) — daily run `fetch origin cache` ก่อน build | ไม่มี bloat ถาวร (branch ขนาด ≈ cache จริง), ไม่มี eviction, ใช้ git เดิม, Windows run ก็ใช้ได้ | ต้องแก้ workflow + push scripts (S) |
| B. `actions/cache` | ใช้ GHA cache action, key = month + rule_hash | สะอาดสุด, ไม่แตะ repo เลย | evict ได้ (7-day unused / 10GB), ไม่ช่วย Windows manual run, ผูกกับ GHA |
| C. Separate cache repo | repo ใหม่ force-push | เหมือน A แต่แยก repo | repo เพิ่มอีกตัว ไม่จำเป็น |
| D. ไม่ commit เลย + full-refresh ทุกวัน | ตัด cache persistence | ง่ายสุด | เสียประโยชน์ IR ทั้งหมด (กลับไป 2-3 นาที + DB load) |

**Decision (proposed): Option A** — orphan branch `cache` ใน daily-report:
1. สร้าง orphan branch ครั้งเดียว: `git checkout --orphan cache && git rm -rf . && cp cache/* && commit && push`
2. GHA workflow: ก่อน build → `git fetch origin cache && git checkout origin/cache -- cache/` (หรือ clone branch แยก depth 1); หลัง build → commit cache ใหม่บน orphan + `push --force`
3. ลบ `cache/` ออกจาก main + เพิ่ม `.gitignore` — main เหลือเฉพาะ code + dashboard files
4. fallback เดิมอยู่แล้ว: cache หาย/hash mismatch → auto `--full-refresh`
5. (optional, ทีหลัง) `git filter-repo` ล้าง cache เก่าใน history main — ทำหลัง rotate PAT + ตกลง Antigravity เพราะ rewrite history กระทบทุก clone

**Consequences:**
- ✅ main history หยุดโต — เหลือ commit code/data dashboard ตามปกติ
- ✅ ไม่มี eviction risk, Windows/VM ใช้ branch เดียวกันได้
- ⚠️ force-push = ไม่มี cache history (ไม่ต้องการอยู่แล้ว)
- ✅ **Implemented 2026-06-12 PM6 (Claude):** `daily-update.yml` (+2 steps: Restore ก่อน build / force-push หลัง build), `update_dashboard.py` + `push_py_to_github.py` (ตัด cache ออกจาก push list), `.gitignore` ใหม่, `setup_cache_branch.py` (one-time: seed branch + ลบ cache/* จาก main ผ่าน Git Data API) — sandbox verified (YAML/py_compile/no null bytes) — ✅ **Deployed 2026-06-12 PM7:** main `d57451ee` → branch `cache` seeded `b42be68c` (11 ไฟล์) → main cleaned `dd6fb478` — เหลือ verify GHA รุ่งขึ้น (push ใช้ `push_cache_migration.py` เฉพาะกิจ — `push_py_to_github.py` พ่วง dashboard HTML เก่า)

---

## [2026-06-12] VM Dashboard Mirror (agent-ab-sandbox) — documented post-hoc

**Status:** 📝 Documented post-hoc (setup เกิดก่อนหน้าโดยไม่มี ADR — ไม่ทราบว่า agent ไหน/เมื่อไหร่)

**Context:**
พบว่ามี container `agent-ab-sandbox.tjinternal.com` (122.155.213.17) serve dashboards ชุดเดียวกับ GitHub Pages ที่ port 48081 (NAT → http.server 8080) + scheduler ดึง commit ใหม่จาก GitHub ทุก 10 นาที (`start_services.py` + `sync_files.py`) — มี user doc ใน `How_To_Modify_Dashboards.md` แต่ไม่มี ADR ตาม collab rules

**Decision (โดยพฤตินัย):**
ยอมรับเป็นส่วนหนึ่งของระบบ — internal mirror ใช้ดู dashboard โดยไม่พึ่ง GitHub Pages — รายละเอียด operations ดู Architecture.md §VM Dashboard Mirror

**Consequences:**
- ไม่มี auto-restart (container PID1=`sh`, ไม่มี cron/systemd) — ตาย 11 มิ.ย. แล้วไม่มีใครรู้จนวันถัดไป → ขอ IT ตั้ง restart policy (Roadmap)
- SSH creds ฝังใน scripts ฝั่ง Windows — ต้องย้ายเป็น config แยก (Roadmap)
- เป็น consumer ของ GitHub main → bug "push ทับด้วยไฟล์เก่า" กระจายถึง VM ด้วย (Gotchas 2026-06-12)

---

## [2026-06-15] push_lost_product_files.py — dedicated push script for lost-Product

**Status:** Accepted

**Context:**
`push_files_api.py` ใน `F:\co work dashboard\` อ่าน `db_config.json` ที่มี `"github_repo": "tumsbux/daily-report"` → ทุก push ผ่าน script นี้ไปที่ daily-report เสมอ แม้รันจาก `F:\lost-Product\` — ทำให้ commits ไปผิด repo

**Decision:**
สร้าง `push_lost_product_files.py` (ใน `F:\lost-Product\`) ที่มี `REPO = 'tumsbux/lost-Product'` hardcoded — รองรับ `--repo-path` flag สำหรับ push ไป subdirectory (เช่น `.github/workflows/foo.yml`)

**Rule:** push ไป lost-Product → `push_lost_product_files.py` เสมอ — ห้ามใช้ `push_files_api.py`

---

## [2026-06-15] weekly-rebuild.yml — GHA อาทิตย์ละครั้งสำหรับ Dead Stock + Visual Adj

**Status:** Accepted — test run ✅ 7m 36s (2026-06-15)

**Context:**
Phase C (Dead Stock) + Phase D (Visual Adjustment) build scripts ใช้เวลา ~20 นาที + MySQL heavy query — ไม่เหมาะ run ทุกวัน และ data เปลี่ยนช้า (stock level ไม่เปลี่ยนรายวัน) — ก่อนหน้านี้ไม่มี GHA = ต้อง manual run บน Windows

**Decision:**
`.github/workflows/weekly-rebuild.yml` ใน `tumsbux/lost-Product`:
- Schedule: Sundays `0 2 * * 0` UTC = 09:00 BKK
- Secrets: DB_HOST/PORT/USER/PASSWORD/DB_DATABASE/GH_PAT
- Build: `build_dead_stock.py --no-push` + `build_visual_adj.py --no-push` (continue-on-error each)
- Commit: `git commit -m "auto: weekly rebuild dead-stock + visual-adj ${DATE}"` + push (skip ถ้า no changes)
- Cleanup: `rm -f db_config.json` (always)
- `workflow_dispatch` สำหรับ manual trigger

**Consequences:**
- ✅ Dead Stock + Visual Adj อัปเดตอัตโนมัติทุกอาทิตย์
- ✅ ไม่กระทบ daily-report pipeline (คนละ repo + คนละ cron)
- ⚠️ Data lag สูงสุด 7 วัน (acceptable สำหรับ stock-level analysis)

---

## 📚 Superseded

- ~~`solinetype = 'N'` filter~~ (pre-2026-05-31) → `solinetype NOT IN ('C','R')` to match mobile app
- ~~Static `const MTH = {...}`~~ (pre-2026-06-04) → JS Proxy dynamic
- ~~`fact_sales` only for YoY card~~ (pre-2026-06-04) → same-source sync
- ~~`so = so[so['lines']>1]` for Return Bill~~ (pre-2026-06-03) → `so_all` (all bills, cap 500)

---

_Last updated: 2026-06-15_