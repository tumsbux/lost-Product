"""build_gp_analysis.py — GP (Gross Profit) Analysis (Schema v6: Power BI whsdd Parity + Supply Use Toggle)
Store + Product + Daily/Monthly trend | Lookback 3 full months + current MTD

Schema v6 upgrades (2026-12-04 Power BI Accounting Parity):
  - Exact Power BI (MYPOS2018_CENTER.whsdd) store-level net sales, cost, discount, refund & GP (0.00 baht diff)
  - Real return-date deductions from rt_detail_lake/rt_header_lake instead of fact_sales.soretflag = 'N'
  - Separate Supply Use / EXCLUDED_ITY slices (sx, px, sum_ex, monthly_ex, daily_totals_ex) powering instant UI toggle
  - Backward-compatible v5 fields preserved for Festival (Cat 22), Minimart (Cat 02), Anomalies & Branch 901

Outputs:
  gp_data/meta.json              — master lookups, available_dates, monthly/daily/festival/b901 summaries
  gp_data/days/YYYY-MM-DD.json   — compact daily slices (incrementally cached)
  gp_data/months/YYYY-MM.json    — pre-aggregated monthly rollups (same compact schema)
  gp_analysis_data.json          — backward-compatible latest non-empty month snapshot

Usage:
  py build_gp_analysis.py                # incremental build + push
  py build_gp_analysis.py --no-push      # incremental build only
  py build_gp_analysis.py --rebuild-all --no-push  # full 3-month rebuild
  py build_gp_analysis.py --months 3     # custom lookback months prior to current (default: 3)
"""

import sys, os, json, argparse, traceback, gc, time
from datetime import date, datetime, timedelta, timezone
from collections import defaultdict

try:
    import mysql.connector
except ImportError:
    print('ERROR: pip install mysql-connector-python')
    sys.exit(1)

# ── config ────────────────────────────────────────────────────────────────────
SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
OUTPUT_FILE  = os.path.join(SCRIPT_DIR, 'gp_analysis_data.json')
DATA_DIR     = os.path.join(SCRIPT_DIR, 'gp_data')
DAYS_DIR     = os.path.join(DATA_DIR, 'days')
MONTHS_DIR   = os.path.join(DATA_DIR, 'months')
META_FILE    = os.path.join(DATA_DIR, 'meta.json')

SCHEMA_VER   = 6
BUILT_BY     = 'antigravity-gemini-4-neon'
EXCLUDED_ITY = {'03', '12', '15', '20', '26'}  # Supply Use, อุปกรณ์ไฟฟ้า, สินทรัพย์, ค่าใช้จ่าย, สินค้าสมนาคุณ
BKK_TZ       = timezone(timedelta(hours=7))

RETRYABLE_ERRNOS = (2006, 2013, 2055, 1205, 1213)
MAX_QUERY_RETRIES = 3
RETRY_DELAY_SECS  = 4

DB_PATHS = [
    os.path.join(SCRIPT_DIR, 'db_config.json'),
    r'F:\co work dashboard\db_config.json',
    r'F:\วพม\server_config.json',
]


def load_db_config():
    for p in DB_PATHS:
        if os.path.exists(p):
            raw = json.load(open(p, encoding='utf-8'))
            if 'db' in raw and isinstance(raw['db'], dict) and 'host' not in raw:
                return raw['db']
            return raw
    raise FileNotFoundError('db_config.json not found')


def get_conn(cfg, database='data-lake'):
    return mysql.connector.connect(
        host=cfg['host'],
        port=int(cfg.get('port', 13306)),
        user=cfg['user'],
        password=cfg['password'],
        database=database,
        charset='utf8mb3',
        connection_timeout=60,
    )


def run_with_retry(fn, *args, **kwargs):
    last_err = None
    for attempt in range(1, MAX_QUERY_RETRIES + 1):
        try:
            return fn(*args, **kwargs)
        except mysql.connector.Error as e:
            last_err = e
            if getattr(e, 'errno', None) in RETRYABLE_ERRNOS and attempt < MAX_QUERY_RETRIES:
                print(f'  [retry {attempt}/{MAX_QUERY_RETRIES}] MySQL errno={e.errno}: {e.msg} — waiting {RETRY_DELAY_SECS}s ...')
                time.sleep(RETRY_DELAY_SECS)
                continue
            raise
    raise last_err


def first_of_month_n_ago(ref_date, n_months):
    total = ref_date.year * 12 + (ref_date.month - 1) - n_months
    y, m = divmod(total, 12)
    return date(y, m + 1, 1)


def r2(v):
    """Round to 2 decimals; cast whole numbers to int to keep JSON compact."""
    val = round(float(v or 0), 2)
    if val == int(val):
        return int(val)
    return val


def r1(v):
    val = round(float(v or 0), 1)
    if val == int(val):
        return int(val)
    return val


def r0(v):
    return int(round(float(v or 0)))


def classify_anomaly_reason(sales, cost, qty, u_price, u_cost):
    if sales == 0 and cost > 0:
        return 'ยิงขาย 0 บาท (แจกฟรี 100%)'
    if u_price > 0 and qty > 0 and (sales / (qty * u_price)) <= 0.55:
        return 'ส่วนลดสูงเกินเกณฑ์ (>50%) ขายต่ำกว่าทุน'
    if u_cost > u_price:
        return 'ราคาทุนป้ายสูงกว่าราคาขายป้าย'
    return 'ต้นทุนต่อหน่วยสูงกว่าราคาขาย'


# ── step 1: dim lookups ──────────────────────────────────────────────────────
def query_stores(cfg):
    print('[1/5] Querying stores from dim_branch ...')
    def _q():
        conn = get_conn(cfg)
        cur = conn.cursor()
        cur.execute("SELECT code, name, dm, rm FROM `data-lake`.dim_branch")
        stores = {}
        for code, name, dm, rm in cur:
            try:
                n = int(str(code).strip())
                stores[f'{n:03d}'] = {'name': name or '', 'dm': dm or '', 'rm': rm or ''}
            except (ValueError, TypeError):
                pass
        cur.close()
        conn.close()
        return stores
    stores = run_with_retry(_q)
    print(f'  {len(stores):,} stores')
    return stores


def query_products(cfg):
    print('[2/5] Querying products from dim_product + item_group + item_type + item_barcode ...')
    def _q_prods():
        conn = get_conn(cfg)
        cur = conn.cursor()
        cur.execute("SELECT iprod, idesc, igrcode, iacst, ipunit3 FROM `data-lake`.dim_product")
        prods = {}
        for iprod, idesc, igrcode, iacst, ipunit3 in cur:
            prods[str(iprod)] = {
                'name': idesc or '',
                'group': str(igrcode or ''),
                'cost': float(iacst or 0),
                'price3': float(ipunit3 or 0),
            }
        cur.close()
        conn.close()
        return prods

    def _q_center():
        conn2 = get_conn(cfg, database='MYPOS2018_CENTER')
        cur2 = conn2.cursor()
        cur2.execute("SELECT igrcode, igrdesc FROM MYPOS2018_CENTER.item_group")
        groups = {str(c): (d or '') for c, d in cur2}
        cur2.execute("SELECT itycode, itydesc FROM MYPOS2018_CENTER.item_type")
        types = {str(c): (d or '') for c, d in cur2}
        cur2.execute("SELECT barcode, parcode FROM MYPOS2018_CENTER.item_barcode WHERE baractive = 'Y'")
        barcodes = {str(b): str(p) for b, p in cur2}
        cur2.close()
        conn2.close()
        return groups, types, barcodes

    prods = run_with_retry(_q_prods)
    groups, types, barcodes = run_with_retry(_q_center)
    print(f'  {len(prods):,} products, {len(groups):,} groups, {len(types):,} types, {len(barcodes):,} barcodes')
    return prods, groups, types, barcodes


# ── step 2: chunked daily queries ────────────────────────────────────────────
def query_daily_whsdd_range(cfg, d_start, d_end_excl):
    """Exact Power BI accounting source (MYPOS2018_CENTER.whsdd).
    Returns dict[dt_str][whs_str] = [net_sale, net_cost, disc, refund_amt, ret_cost].
    """
    def _q():
        conn = get_conn(cfg, database='MYPOS2018_CENTER')
        cur = conn.cursor()
        cur.execute("""
            SELECT DATE_FORMAT(sa.whsdddate, '%Y-%m-%d') AS dt,
                   sa.whsddno,
                   SUM(sa.whsddpnetamt - sa.whsddprct) AS net_sale,
                   SUM(sa.whsddpnetcost - sa.whsddprctcost) AS net_cost,
                   SUM(sa.whsddptotdisc + sa.whsddpdisc) AS disc,
                   SUM(sa.whsddprct) AS refund_amt,
                   SUM(sa.whsddprctcost) AS ret_cost
            FROM MYPOS2018_CENTER.whsdd AS sa
            WHERE sa.whsdddate >= %s AND sa.whsdddate < %s
              AND sa.whsddno NOT IN ('999', '901', 'WPT', 'WBT', 'WHC')
              AND sa.whsddstatus <> 'N'
            GROUP BY dt, sa.whsddno
        """, (d_start.isoformat(), d_end_excl.isoformat()))
        by_day = defaultdict(dict)
        for dt, whs, net_sale, net_cost, disc, refund_amt, ret_cost in cur:
            dt_str = dt.decode() if isinstance(dt, (bytes, bytearray)) else str(dt)
            w_str = str(whs).strip().zfill(3)
            by_day[dt_str][w_str] = [
                float(net_sale or 0.0),
                float(net_cost or 0.0),
                float(disc or 0.0),
                float(refund_amt or 0.0),
                float(ret_cost or 0.0),
            ]
        cur.close()
        conn.close()
        return by_day
    return run_with_retry(_q)


def query_daily_returns_range(cfg, d_start, d_end_excl):
    """Actual return-date product returns from data-lake.rt_detail_lake + rt_header_lake.
    Returns dict[dt_str] -> list of (whs, iprod, rqty, ramt, rcost).
    """
    def _q():
        conn = get_conn(cfg)
        cur = conn.cursor()
        cur.execute("""
            SELECT DATE_FORMAT(h.rtdate, '%Y-%m-%d') AS dt,
                   h.rttowhs, r.iprod,
                   SUM(r.rtqty) AS rqty,
                   SUM(r.rtlineamt) AS ramt,
                   SUM(r.rtcstunit * r.rtqty) AS rcost
            FROM `data-lake`.rt_detail_lake r
            JOIN `data-lake`.rt_header_lake h ON r.rtno = h.rtno
            WHERE h.rtdate >= %s AND h.rtdate < %s
              AND h.rtstatus <> 'C' AND r.rtdstatus <> 'C'
              AND h.rttowhs >= '001' AND h.rttowhs <= '500'
            GROUP BY dt, h.rttowhs, r.iprod
        """, (d_start.isoformat(), d_end_excl.isoformat()))
        by_day = defaultdict(list)
        for dt, whs, iprod, rqty, ramt, rcost in cur:
            dt_str = dt.decode() if isinstance(dt, (bytes, bytearray)) else str(dt)
            by_day[dt_str].append((
                str(whs).strip().zfill(3),
                str(iprod),
                float(rqty or 0.0),
                float(ramt or 0.0),
                float(rcost or 0.0),
            ))
        cur.close()
        conn.close()
        return by_day
    return run_with_retry(_q)


def query_daily_gp_range(cfg, d_start, d_end_excl):
    """Returns list of (dt_str, sotowhs, iprod, sales, cost, sku_disc, bill_disc, qty).
    Includes ALL non-cancelled sales lines (no soretflag='N' filter) using gross cost (socstunit * soqty);
    actual returns are deducted by return_date via whsdd (store-level) & rt_detail_lake (product-level).
    """
    def _q():
        conn = get_conn(cfg)
        cur = conn.cursor()
        cur.execute("""
            SELECT DATE_FORMAT(sodate, '%Y-%m-%d') as dt,
                   sotowhs, iprod,
                   SUM(net_sales_amt) as sales,
                   SUM(socstunit * soqty) as cost,
                   SUM(soqty * sopricdisc) as sku_disc,
                   SUM(solineamt - net_sales_amt) as bill_disc,
                   SUM(soqty) as qty
            FROM `data-lake`.fact_sales FORCE INDEX (idx_optimize_sales_report)
            WHERE sodate >= %s AND sodate < %s
              AND solinetype NOT IN ('C','R')
              AND sotowhs >= '001' AND sotowhs <= '500'
            GROUP BY dt, sotowhs, iprod
        """, (d_start.isoformat(), d_end_excl.isoformat()))
        rows = []
        for dt, sotowhs, iprod, sales, cost, sku_disc, bill_disc, qty in cur:
            dt_str = dt.decode() if isinstance(dt, (bytes, bytearray)) else str(dt)
            rows.append((
                dt_str,
                str(sotowhs).zfill(3),
                str(iprod),
                float(sales) if sales else 0.0,
                float(cost) if cost else 0.0,
                float(sku_disc) if sku_disc else 0.0,
                float(bill_disc) if bill_disc else 0.0,
                float(qty) if qty else 0.0,
            ))
        cur.close()
        conn.close()
        return rows
    return run_with_retry(_q)


def query_daily_anomalies_range(cfg, d_start, d_end_excl, prods, barcodes):
    """Returns dict[dt_str] -> list of compact anomaly rows (top 40 per day by loss).
    Aligned with main retail dashboard: sotowhs BETWEEN '001' AND '500', net_sales_amt, excludes EXCLUDED_ITY.
    """
    def _q():
        conn = get_conn(cfg)
        cur = conn.cursor(dictionary=True)
        cur.execute("""
            SELECT DATE_FORMAT(sodate, '%Y-%m-%d') as sodate, sono, sotowhs, iprod,
                   soqty, sopricunit, net_sales_amt, socstunit, total_cost,
                   (total_cost - net_sales_amt) as loss
            FROM `data-lake`.fact_sales FORCE INDEX (idx_optimize_sales_report)
            WHERE sodate >= %s AND sodate < %s
              AND sotowhs >= '001' AND sotowhs <= '500'
              AND total_cost > net_sales_amt
              AND soqty > 0
              AND solinetype NOT IN ('C','R')
              AND soretflag = 'N'
            ORDER BY sodate, (total_cost - net_sales_amt) DESC
        """, (d_start.isoformat(), d_end_excl.isoformat()))
        raw = cur.fetchall()
        cur.close()
        conn.close()
        return raw

    raw = run_with_retry(_q)
    by_day = defaultdict(list)
    for r in raw:
        dt = str(r['sodate'])
        if len(by_day[dt]) >= 40:
            continue
        ip = str(r['iprod'])
        master = ip
        if ip not in prods and ip in barcodes:
            master = barcodes[ip]
        ty = prods.get(master, {}).get('group', '')[:2]
        if ty in EXCLUDED_ITY:
            continue
        whs = str(r['sotowhs']).zfill(3)
        parcode = barcodes.get(ip, master)
        qty = float(r['soqty'] or 0)
        u_price = float(r['sopricunit'] or 0)
        u_cost = float(r['socstunit'] or 0)
        sales = float(r['net_sales_amt'] or 0)
        cost = float(r['total_cost'] or 0)
        loss = cost - sales
        disc = max(0.0, (qty * u_price) - sales)
        reason = classify_anomaly_reason(sales, cost, qty, u_price, u_cost)
        # compact: [sono, sodate, whs, iprod, parcode, qty, u_price, u_cost, disc, sales, cost, loss, reason]
        by_day[dt].append([
            str(r['sono']), dt, whs, master, parcode,
            r2(qty), r2(u_price), r2(u_cost), r2(disc),
            r2(sales), r2(cost), r2(loss), reason,
        ])
    return by_day


def query_branch_901_daily_range(cfg, d_start, d_end_excl, barcodes):
    """Returns (b9s_by_day, b9p_by_day, b9a_by_day) for Branch 901.
    b9s_by_day stores exact uncapped daily totals: [sales, cost, sku_disc, bill_disc, qty, tx_cnt].
    """
    def _q():
        conn = get_conn(cfg)
        cur = conn.cursor(dictionary=True)

        # 1. Exact uncapped daily totals for Branch 901
        cur.execute("""
            SELECT DATE_FORMAT(sodate, '%Y-%m-%d') as dt,
                   SUM(net_sales_amt) as sales,
                   SUM(total_cost) as cost,
                   SUM(soqty * sopricdisc) as sku_disc,
                   SUM(solineamt - net_sales_amt) as bill_disc,
                   SUM(soqty) as qty,
                   COUNT(*) as tx_cnt
            FROM `data-lake`.fact_sales FORCE INDEX (idx_optimize_sales_report)
            WHERE sodate >= %s AND sodate < %s
              AND sotowhs = '901'
              AND solinetype NOT IN ('C','R')
              AND soretflag = 'N'
            GROUP BY dt
            ORDER BY dt
        """, (d_start.isoformat(), d_end_excl.isoformat()))
        sum_raw = cur.fetchall()

        # 2. Daily products (top 80/day)
        cur.execute("""
            SELECT DATE_FORMAT(sodate, '%Y-%m-%d') as dt,
                   iprod,
                   SUM(soqty) as qty,
                   SUM(net_sales_amt) as sales,
                   SUM(total_cost) as cost
            FROM `data-lake`.fact_sales FORCE INDEX (idx_optimize_sales_report)
            WHERE sodate >= %s AND sodate < %s
              AND sotowhs = '901'
              AND solinetype NOT IN ('C','R')
              AND soretflag = 'N'
            GROUP BY dt, iprod
            ORDER BY dt, sales DESC
        """, (d_start.isoformat(), d_end_excl.isoformat()))
        prods_raw = cur.fetchall()

        # 3. Daily anomalies (net_sales_amt, top 30/day)
        cur.execute("""
            SELECT DATE_FORMAT(sodate, '%Y-%m-%d') as sodate, sono, iprod,
                   soqty, sopricunit, net_sales_amt, socstunit, total_cost,
                   (total_cost - net_sales_amt) as loss
            FROM `data-lake`.fact_sales FORCE INDEX (idx_optimize_sales_report)
            WHERE sodate >= %s AND sodate < %s
              AND sotowhs = '901'
              AND total_cost > net_sales_amt
              AND soqty > 0
              AND solinetype NOT IN ('C','R')
              AND soretflag = 'N'
            ORDER BY sodate, (total_cost - net_sales_amt) DESC
        """, (d_start.isoformat(), d_end_excl.isoformat()))
        anom_raw = cur.fetchall()
        cur.close()
        conn.close()
        return sum_raw, prods_raw, anom_raw

    sum_raw, prods_raw, anom_raw = run_with_retry(_q)

    b9s_by_day = {}
    for r in sum_raw:
        dt = str(r['dt'])
        b9s_by_day[dt] = [
            r2(r['sales']), r2(r['cost']), r2(r['sku_disc']),
            r2(r['bill_disc']), r0(r['qty']), int(r['tx_cnt'] or 0),
        ]

    b9p_by_day = defaultdict(list)
    for r in prods_raw:
        dt = str(r['dt'])
        if len(b9p_by_day[dt]) >= 80:
            continue
        ip = str(r['iprod'])
        b9p_by_day[dt].append([
            ip, barcodes.get(ip, ip),
            r0(r['qty']), r2(r['sales']), r2(r['cost']),
        ])

    b9a_by_day = defaultdict(list)
    for a in anom_raw:
        dt = str(a['sodate'])
        if len(b9a_by_day[dt]) >= 30:
            continue
        ip = str(a['iprod'])
        u_p = float(a['sopricunit'] or 0)
        u_c = float(a['socstunit'] or 0)
        s = float(a['net_sales_amt'] or 0)
        c = float(a['total_cost'] or 0)
        q = float(a['soqty'] or 0)
        disc = max(0.0, (q * u_p) - s)
        reason = classify_anomaly_reason(s, c, q, u_p, u_c)
        # compact: [sono, sodate, iprod, parcode, qty, u_price, u_cost, disc, sales, cost, loss, reason]
        b9a_by_day[dt].append([
            str(a['sono']), dt, ip, barcodes.get(ip, ip),
            r2(q), r2(u_p), r2(u_c), r2(disc),
            r2(s), r2(c), r2(c - s), reason,
        ])
    return b9s_by_day, b9p_by_day, b9a_by_day


def query_branch_901_monthly(cfg, start_date):
    def _q():
        conn = get_conn(cfg)
        cur = conn.cursor(dictionary=True)
        cur.execute("""
            SELECT
                CONCAT(YEAR(sodate), '-', LPAD(MONTH(sodate),2,'0')) as mo,
                SUM(net_sales_amt) as sales,
                SUM(total_cost) as cost,
                SUM(soqty * sopricdisc) as sku_disc,
                SUM(solineamt - net_sales_amt) as bill_disc,
                SUM(soqty) as qty,
                (SUM(net_sales_amt) - SUM(total_cost)) as gp,
                ((SUM(net_sales_amt) - SUM(total_cost)) / NULLIF(SUM(net_sales_amt), 0) * 100) as gp_pct,
                COUNT(*) as tx_cnt
            FROM `data-lake`.fact_sales FORCE INDEX (idx_optimize_sales_report)
            WHERE sotowhs = '901'
              AND sodate >= %s
              AND solinetype NOT IN ('C','R')
              AND soretflag = 'N'
            GROUP BY mo
            ORDER BY mo
        """, (start_date.isoformat(),))
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return rows

    rows = run_with_retry(_q)
    monthly = []
    for m in rows:
        mo = m['mo'].decode() if isinstance(m['mo'], (bytes, bytearray)) else str(m['mo'])
        monthly.append({
            'month': mo,
            'sales': round(float(m['sales'] or 0), 2),
            'cost': round(float(m['cost'] or 0), 2),
            'sku_disc': round(float(m['sku_disc'] or 0), 2),
            'bill_disc': round(float(m['bill_disc'] or 0), 2),
            'qty': round(float(m['qty'] or 0), 0),
            'gp': round(float(m['gp'] or 0), 2),
            'gp_pct': round(float(m['gp_pct'] or 0), 1),
            'tx_cnt': int(m['tx_cnt'] or 0),
        })
    return monthly


# ── step 3: build compact day chunk ──────────────────────────────────────────
def build_day_chunk(dt_str, day_rows, prods, barcodes, anoms, b9s, b9p, b9a, whsdd_day=None, ret_day_rows=None):
    """Aggregate resolved rows for a single date into compact schema v6 chunk.
    - s   : exact Power BI (whsdd) per-store totals [whs, net_sale, net_cost, disc, refund_amt]
    - sx  : EXCLUDED_ITY (Supply Use / non-merch) per-store totals [whs, sales, cost, disc] (net of returns)
    - p   : retail products (excluding EXCLUDED_ITY, net of rt_detail_lake returns)
    - px  : EXCLUDED_ITY products (net of rt_detail_lake returns)
    """
    fs_store_all = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])  # fallback if whsdd missing: sales, cost, disc, refund
    excl_store   = defaultdict(lambda: [0.0, 0.0, 0.0])       # sales, cost, disc
    prod_agg     = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0])  # qty, sales, cost, sku_disc, bill_disc
    excl_prod    = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0])  # qty, sales, cost, sku_disc, bill_disc
    ps_agg       = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0.0]))  # sales, cost, qty
    fest_map     = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0, set()])  # qty, sales, cost, exact_disc, gp, sku_set
    mini_sg_agg  = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, set()])  # (whs, grp) -> sales, cost, disc, qty, sku_set

    for _, whs, iprod, sales, cost, sd, bd, qty in day_rows:
        master = iprod
        if iprod not in prods and iprod in barcodes:
            master = barcodes[iprod]
        pi = prods.get(master, {})
        gr = pi.get('group', '')
        ty = gr[:2]
        disc = sd + bd

        fa = fs_store_all[whs]
        fa[0] += sales; fa[1] += cost; fa[2] += disc

        if ty in EXCLUDED_ITY:
            es = excl_store[whs]
            es[0] += sales; es[1] += cost; es[2] += disc
            ep = excl_prod[master]
            ep[0] += qty; ep[1] += sales; ep[2] += cost; ep[3] += sd; ep[4] += bd
            continue

        pa = prod_agg[master]
        pa[0] += qty; pa[1] += sales; pa[2] += cost; pa[3] += sd; pa[4] += bd

        psa = ps_agg[master][whs]
        psa[0] += sales; psa[1] += cost; psa[2] += qty

        if ty == '22':
            st = fest_map[whs]
            st[0] += qty; st[1] += sales; st[2] += cost
            st[3] += disc
            st[4] += (sales - cost)
            st[5].add(master)
        elif ty == '02':
            mg = mini_sg_agg[(whs, gr or '02999')]
            mg[0] += sales; mg[1] += cost; mg[2] += disc; mg[3] += qty
            mg[4].add(master)

    # Deduct actual return-date returns (rt_detail_lake) from product & excluded-ITY slices
    for whs, iprod, rqty, ramt, rcost in (ret_day_rows or []):
        master = iprod
        if iprod not in prods and iprod in barcodes:
            master = barcodes[iprod]
        pi = prods.get(master, {})
        gr = pi.get('group', '')
        ty = gr[:2]

        fa = fs_store_all[whs]
        fa[0] -= ramt; fa[1] -= rcost; fa[3] += ramt

        if ty in EXCLUDED_ITY:
            es = excl_store[whs]
            es[0] -= ramt; es[1] -= rcost
            ep = excl_prod[master]
            ep[0] -= rqty; ep[1] -= ramt; ep[2] -= rcost
        else:
            pa = prod_agg[master]
            pa[0] -= rqty; pa[1] -= ramt; pa[2] -= rcost
            psa = ps_agg[master][whs]
            psa[0] -= ramt; psa[1] -= rcost; psa[2] -= rqty
            if ty == '22':
                st = fest_map[whs]
                st[0] -= rqty; st[1] -= ramt; st[2] -= rcost; st[4] -= (ramt - rcost)
            elif ty == '02':
                mg = mini_sg_agg[(whs, gr or '02999')]
                mg[0] -= ramt; mg[1] -= rcost; mg[3] -= rqty

    # Authoritative store table = exact MYPOS2018_CENTER.whsdd (matches Power BI to 0.00 baht)
    whsdd_day = whsdd_day or {}
    if whsdd_day:
        store_agg = {whs: [v[0], v[1], v[2], v[3]] for whs, v in whsdd_day.items()}
    else:
        store_agg = fs_store_all

    if not store_agg and not prod_agg and not excl_prod:
        return None

    tot_s   = sum(v[0] for v in store_agg.values())
    tot_c   = sum(v[1] for v in store_agg.values())
    tot_d   = sum(v[2] for v in store_agg.values())
    tot_ref = sum(v[3] for v in store_agg.values())
    tot_g   = tot_s - tot_c
    tot_p   = (tot_g / tot_s * 100.0) if tot_s else 0.0

    excl_s_tot = sum(v[0] for v in excl_store.values())
    excl_c_tot = sum(v[1] for v in excl_store.values())
    excl_d_tot = sum(v[2] for v in excl_store.values())
    ex_s = tot_s - excl_s_tot
    ex_c = tot_c - excl_c_tot
    ex_d = tot_d - excl_d_tot
    ex_g = ex_s - ex_c
    ex_p = (ex_g / ex_s * 100.0) if ex_s else 0.0

    s_list  = [[whs, r2(v[0]), r2(v[1]), r2(v[2]), r2(v[3])] for whs, v in sorted(store_agg.items())]
    sx_list = [[whs, r2(v[0]), r2(v[1]), r2(v[2])] for whs, v in sorted(excl_store.items()) if any(abs(x) > 0.001 for x in v)]
    p_list  = [[ip, r0(v[0]), r2(v[1]), r2(v[2]), r2(v[3]), r2(v[4])] for ip, v in sorted(prod_agg.items())]
    px_list = [[ip, r0(v[0]), r2(v[1]), r2(v[2]), r2(v[3]), r2(v[4])] for ip, v in sorted(excl_prod.items())]

    # Product x Store detail for low-GP (<20%) or Cat 22 Festival
    ps_out = {}
    for ip, smap in ps_agg.items():
        pa = prod_agg[ip]
        ty = prods.get(ip, {}).get('group', '')[:2]
        pgp = ((pa[1] - pa[2]) / pa[1] * 100.0) if pa[1] > 0 else -999.0
        if pgp >= 20.0 and ty != '22':
            continue
        detail = [[whs, r2(v[0]), r2(v[1]), r0(v[2])] for whs, v in smap.items()]
        detail.sort(key=lambda x: x[1], reverse=True)
        ps_out[ip] = detail

    # Festival Category 22 stores with exact discount
    fs_list = [[whs, r0(v[0]), r2(v[1]), r2(v[2]), r2(v[3]), r2(v[4]), len(v[5])] for whs, v in sorted(fest_map.items())]

    # Minimart Category 02 store x subgroup exact breakdown (100% of all Cat 02 SKUs)
    ms_list = [
        [whs, grp, len(v[4]), r0(v[3]), r2(v[0]), r2(v[1]), r2(v[2])]
        for (whs, grp), v in sorted(mini_sg_agg.items())
    ]

    return {
        'v': SCHEMA_VER,
        'id': dt_str,
        'days': 1,
        'sum': [r2(tot_s), r2(tot_d), r2(tot_c), r2(tot_g), r2(tot_p), len(s_list), len(p_list) + len(px_list), r2(tot_ref)],
        'sum_ex': [r2(ex_s), r2(ex_d), r2(ex_c), r2(ex_g), r2(ex_p), len(s_list), len(p_list)],
        's': s_list,
        'sx': sx_list,
        'p': p_list,
        'px': px_list,
        'ps': ps_out,
        'fs': fs_list,
        'ms': ms_list,
        'an': anoms or [],
        'b9s': b9s or [0, 0, 0, 0, 0, 0],
        'b9p': b9p or [],
        'b9a': b9a or [],
    }


def merge_day_chunks_to_month(mo_str, day_chunks, prods):
    """Merge compact day chunks into one compact monthly rollup chunk (exact same schema v6)."""
    store_agg   = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])  # sales, cost, disc, refund
    excl_store  = defaultdict(lambda: [0.0, 0.0, 0.0])       # sales, cost, disc
    prod_agg    = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0])
    excl_prod   = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0])
    ps_agg      = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0.0]))
    fest_agg    = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0, 0])
    mini_sg_agg = defaultdict(lambda: [0, 0.0, 0.0, 0.0, 0.0])
    all_an      = []
    b9s_tot     = [0.0, 0.0, 0.0, 0.0, 0.0, 0]
    b9p_agg     = {}
    all_b9a     = []

    for ch in day_chunks:
        for sr in ch.get('s', []):
            whs, s, c, d = sr[0], sr[1], sr[2], sr[3]
            ref = sr[4] if len(sr) > 4 else 0.0
            st = store_agg[whs]
            st[0] += s; st[1] += c; st[2] += d; st[3] += ref
        for whs, s, c, d in ch.get('sx', []):
            es = excl_store[whs]
            es[0] += s; es[1] += c; es[2] += d
        for ip, q, s, c, sd, bd in ch.get('p', []):
            pa = prod_agg[ip]
            pa[0] += q; pa[1] += s; pa[2] += c; pa[3] += sd; pa[4] += bd
        for ip, q, s, c, sd, bd in ch.get('px', []):
            ep = excl_prod[ip]
            ep[0] += q; ep[1] += s; ep[2] += c; ep[3] += sd; ep[4] += bd
        for ip, rows in ch.get('ps', {}).items():
            pmap = ps_agg[ip]
            for whs, s, c, q in rows:
                psa = pmap[whs]
                psa[0] += s; psa[1] += c; psa[2] += q
        for whs, q, s, c, d, g, skus in ch.get('fs', []):
            ft = fest_agg[whs]
            ft[0] += q; ft[1] += s; ft[2] += c; ft[3] += d; ft[4] += g; ft[5] = max(ft[5], skus)
        for whs, grp, skus, q, s, c, d in ch.get('ms', []):
            mg = mini_sg_agg[(whs, grp)]
            if skus > mg[0]:
                mg[0] = skus
            mg[1] += q; mg[2] += s; mg[3] += c; mg[4] += d
        all_an.extend(ch.get('an', []))
        b9s = ch.get('b9s') or [0, 0, 0, 0, 0, 0]
        for idx in range(6):
            b9s_tot[idx] += b9s[idx]
        for ip, pc, q, s, c in ch.get('b9p', []):
            if ip not in b9p_agg:
                b9p_agg[ip] = [pc, 0.0, 0.0, 0.0]
            b9p_agg[ip][1] += q; b9p_agg[ip][2] += s; b9p_agg[ip][3] += c
        all_b9a.extend(ch.get('b9a', []))

    tot_s   = sum(v[0] for v in store_agg.values())
    tot_c   = sum(v[1] for v in store_agg.values())
    tot_d   = sum(v[2] for v in store_agg.values())
    tot_ref = sum(v[3] for v in store_agg.values())
    tot_g   = tot_s - tot_c
    tot_p   = (tot_g / tot_s * 100.0) if tot_s else 0.0

    excl_s_tot = sum(v[0] for v in excl_store.values())
    excl_c_tot = sum(v[1] for v in excl_store.values())
    excl_d_tot = sum(v[2] for v in excl_store.values())
    ex_s = tot_s - excl_s_tot
    ex_c = tot_c - excl_c_tot
    ex_d = tot_d - excl_d_tot
    ex_g = ex_s - ex_c
    ex_p = (ex_g / ex_s * 100.0) if ex_s else 0.0

    s_list  = [[whs, r2(v[0]), r2(v[1]), r2(v[2]), r2(v[3])] for whs, v in sorted(store_agg.items())]
    sx_list = [[whs, r2(v[0]), r2(v[1]), r2(v[2])] for whs, v in sorted(excl_store.items()) if any(abs(x) > 0.001 for x in v)]
    p_list  = [[ip, r0(v[0]), r2(v[1]), r2(v[2]), r2(v[3]), r2(v[4])] for ip, v in sorted(prod_agg.items())]
    px_list = [[ip, r0(v[0]), r2(v[1]), r2(v[2]), r2(v[3]), r2(v[4])] for ip, v in sorted(excl_prod.items())]

    ps_out = {}
    for ip, smap in ps_agg.items():
        pa = prod_agg.get(ip)
        ty = prods.get(ip, {}).get('group', '')[:2]
        if pa and pa[1] > 0:
            pgp = (pa[1] - pa[2]) / pa[1] * 100.0
            if pgp >= 15.0 and ty != '22':
                continue
        detail = [[whs, r2(v[0]), r2(v[1]), r0(v[2])] for whs, v in smap.items()]
        detail.sort(key=lambda x: x[1], reverse=True)
        ps_out[ip] = detail

    fs_list = [[whs, r0(v[0]), r2(v[1]), r2(v[2]), r2(v[3]), r2(v[4]), v[5]] for whs, v in sorted(fest_agg.items())]
    ms_list = [[whs, grp, v[0], r0(v[1]), r2(v[2]), r2(v[3]), r2(v[4])] for (whs, grp), v in sorted(mini_sg_agg.items())]

    all_an.sort(key=lambda x: x[11], reverse=True)
    b9p_list = [[ip, v[0], r0(v[1]), r2(v[2]), r2(v[3])] for ip, v in b9p_agg.items()]
    b9p_list.sort(key=lambda x: x[3], reverse=True)
    all_b9a.sort(key=lambda x: x[10], reverse=True)

    return {
        'v': SCHEMA_VER,
        'id': mo_str,
        'days': len(day_chunks),
        'sum': [r2(tot_s), r2(tot_d), r2(tot_c), r2(tot_g), r2(tot_p), len(s_list), len(p_list) + len(px_list), r2(tot_ref)],
        'sum_ex': [r2(ex_s), r2(ex_d), r2(ex_c), r2(ex_g), r2(ex_p), len(s_list), len(p_list)],
        's': s_list,
        'sx': sx_list,
        'p': p_list,
        'px': px_list,
        'ps': ps_out,
        'fs': fs_list,
        'ms': ms_list,
        'an': all_an[:250],
        'b9s': [r2(b9s_tot[0]), r2(b9s_tot[1]), r2(b9s_tot[2]), r2(b9s_tot[3]), r0(b9s_tot[4]), int(b9s_tot[5])],
        'b9p': b9p_list[:100],
        'b9a': all_b9a[:100],
    }


def build_master_cost_over_price(prods, barcodes, groups):
    master_list = []
    for ip, p in prods.items():
        c = p.get('cost', 0)
        pr3 = p.get('price3', 0)
        if c > pr3 and pr3 > 0 and c > 0:
            grp_code = p.get('group', '')
            grp_name = groups.get(grp_code, grp_code)
            master_list.append({
                'iprod': ip,
                'parcode': barcodes.get(ip, ip),
                'name': p.get('name', ''),
                'group': grp_code,
                'group_name': grp_name,
                'cost': round(c, 2),
                'price3': round(pr3, 2),
                'diff': round(c - pr3, 2),
                'diff_pct': round((c - pr3) / pr3 * 100, 1),
            })
    master_list.sort(key=lambda x: x['diff'], reverse=True)
    return master_list[:150]


def expand_chunk_to_legacy_payload(chunk, meta_obj, stores, prods, groups, types, b901_monthly, master_over):
    """Build backward-compatible gp_analysis_data.json from the default (latest non-empty) month chunk."""
    s_sum = chunk['sum']
    store_list = []
    for sr in chunk['s']:
        whs, sales, cost, disc = sr[0], sr[1], sr[2], sr[3]
        refund = sr[4] if len(sr) > 4 else 0.0
        si = stores.get(whs, {})
        gp = sales - cost
        store_list.append({
            'code': whs,
            'name': si.get('name', ''),
            'dm': si.get('dm', ''),
            'rm': si.get('rm', ''),
            'sales': round(sales, 2),
            'cost': round(cost, 2),
            'disc': round(disc, 2),
            'refund': round(refund, 2),
            'gp': round(gp, 2),
            'gp_pct': round(gp / sales * 100, 2) if sales else 0,
            'trend': [],
        })
    store_list.sort(key=lambda x: x['gp_pct'])

    prod_list = []
    for ip, qty, sales, cost, sd, bd in list(chunk['p']) + list(chunk.get('px', [])):
        pi = prods.get(ip, {})
        gr = pi.get('group', '')
        ty = gr[:2]
        gp = sales - cost
        disc = sd + bd
        prod_list.append({
            'iprod': ip,
            'name': pi.get('name', ''),
            'group': gr,
            'group_name': groups.get(gr, ''),
            'type_code': ty,
            'type_name': types.get(ty, ''),
            'qty': qty,
            'sales': round(sales, 2),
            'cost': round(cost, 2),
            'disc': round(disc, 2),
            'sku_disc': round(sd, 2),
            'bill_disc': round(bd, 2),
            'gp': round(gp, 2),
            'gp_pct': round(gp / sales * 100, 1) if sales else 0,
        })
    prod_list.sort(key=lambda x: x['gp_pct'])

    prod_stores = {}
    for ip, rows in chunk['ps'].items():
        detail = []
        for whs, sales, cost, qty in rows:
            si = stores.get(whs, {})
            gp = sales - cost
            detail.append({
                'c': whs, 'n': si.get('name', ''),
                's': round(sales, 2), 'k': round(cost, 2),
                'g': round(gp, 2), 'p': round(gp / sales * 100, 1) if sales else 0,
                'q': qty,
            })
        prod_stores[ip] = detail

    fest_list = []
    for whs, qty, sales, cost, disc, gp, skus in chunk['fs']:
        si = stores.get(whs, {})
        fest_list.append({
            'code': whs, 'name': si.get('name', ''), 'dm': si.get('dm', ''), 'rm': si.get('rm', ''),
            'qty': qty, 'sales': round(sales, 2), 'cost': round(cost, 2),
            'disc': round(disc, 2), 'gp': round(gp, 2), 'skus': skus,
        })
    fest_list.sort(key=lambda x: x['gp'])

    an_list = []
    for row in chunk['an']:
        sono, dt, whs, ip, pc, qty, u_p, u_c, disc, sales, cost, loss, reason = row
        si = stores.get(whs, {'name': f'สาขา {whs}', 'dm': '', 'rm': ''})
        pi = prods.get(ip, {'name': 'ไม่พบชื่อสินค้า'})
        an_list.append({
            'sono': sono, 'sodate': dt, 'branch_code': whs, 'branch_name': si['name'],
            'dm': si['dm'], 'rm': si['rm'], 'iprod': ip, 'parcode': pc, 'name': pi['name'],
            'qty': qty, 'u_price': u_p, 'u_cost': u_c, 'disc': disc,
            'sales': sales, 'cost': cost, 'loss': loss, 'reason': reason,
        })

    b9s = chunk.get('b9s') or [0, 0, 0, 0, 0, 0]
    b9_gp = b9s[0] - b9s[1]
    b9_prods = []
    for ip, pc, qty, sales, cost in chunk['b9p']:
        pi = prods.get(ip, {'name': 'ไม่พบชื่อสินค้า', 'group': ''})
        gr = pi.get('group', '')
        gp = sales - cost
        b9_prods.append({
            'iprod': ip, 'parcode': pc, 'name': pi['name'], 'group_name': groups.get(gr, gr),
            'qty': qty, 'sales': sales, 'cost': cost, 'gp': round(gp, 2),
            'gp_pct': round(gp / sales * 100, 1) if sales else 0,
        })

    b9_anoms = []
    for row in chunk['b9a']:
        sono, dt, ip, pc, qty, u_p, u_c, disc, sales, cost, loss, reason = row
        pi = prods.get(ip, {'name': 'ไม่พบชื่อสินค้า'})
        b9_anoms.append({
            'sono': sono, 'sodate': dt, 'iprod': ip, 'parcode': pc, 'name': pi['name'],
            'qty': qty, 'u_price': u_p, 'u_cost': u_c, 'disc': disc,
            'sales': sales, 'cost': cost, 'loss': loss, 'reason': reason,
        })

    return {
        '_meta': meta_obj['_meta'],
        'summary': {
            'sales': s_sum[0], 'disc': s_sum[1], 'cost': s_sum[2],
            'gp': s_sum[3], 'gp_pct': s_sum[4],
            'store_count': s_sum[5], 'product_count': s_sum[6],
            'refund': s_sum[7] if len(s_sum) > 7 else 0,
        },
        'monthly': meta_obj['monthly'],
        'stores': store_list,
        'products': prod_list,
        'prod_stores': prod_stores,
        'festival_stores': fest_list,
        'minimart_store_groups': chunk.get('ms', []),
        'anomalies': {'transactions': an_list, 'master_cost_over_price': master_over},
        'branch_901': {
            'summary': {
                'sales': b9s[0], 'cost': b9s[1], 'sku_disc': b9s[2], 'bill_disc': b9s[3],
                'gp': round(b9_gp, 2), 'gp_pct': round(b9_gp / b9s[0] * 100, 1) if b9s[0] else 0,
                'qty': b9s[4], 'tx_cnt': b9s[5],
            },
            'monthly': b901_monthly, 'products_mtd': b9_prods, 'anomalies': b9_anoms,
        },
    }


def group_dates_into_chunks(date_list, max_span_days=31):
    """Group sorted dates into contiguous [start, end_excl) ranges capped at max_span_days."""
    if not date_list:
        return []
    ranges = []
    cur_start = date_list[0]
    cur_end = date_list[0]
    for d in date_list[1:]:
        if (d - cur_end).days <= 2 and (d - cur_start).days < max_span_days:
            cur_end = d
        else:
            ranges.append((cur_start, cur_end + timedelta(days=1)))
            cur_start = d
            cur_end = d
    ranges.append((cur_start, cur_end + timedelta(days=1)))
    return ranges


def write_json_compact(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))


def push_to_github():
    import subprocess
    push_script = os.path.join(SCRIPT_DIR, 'push_lost_product_files.py')
    if not os.path.exists(push_script):
        print('WARNING: push_lost_product_files.py not found — skipping push')
        return
    result = subprocess.run(
        [sys.executable, push_script, OUTPUT_FILE, '-m', 'data(gp): rebuild gp_analysis_data.json'],
        capture_output=True, text=True,
    )
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr, file=sys.stderr)


# ── main ──────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--no-push', action='store_true')
    parser.add_argument('--rebuild-all', action='store_true', help='Force re-query all days in the 3-month window')
    parser.add_argument('--months', type=int, default=3, help='Full lookback months prior to current month (default: 3)')
    parser.add_argument('--refresh-days', type=int, default=4, help='Always re-query last N days for late ETL syncs (default: 4)')
    args = parser.parse_args()

    cfg = load_db_config()
    today = datetime.now(BKK_TZ).date()
    current_month = today.strftime('%Y-%m')
    start_date = first_of_month_n_ago(today, args.months)
    refresh_cutoff = today - timedelta(days=max(1, args.refresh_days) - 1)

    os.makedirs(DAYS_DIR, exist_ok=True)
    os.makedirs(MONTHS_DIR, exist_ok=True)

    print(f'=== GP Analysis Builder v{SCHEMA_VER} === window={start_date} -> {today} (months={args.months}, rebuild_all={args.rebuild_all})')
    t_all = time.time()
    try:
        stores = query_stores(cfg)
        prods, groups, types, barcodes = query_products(cfg)
        gc.collect()

        # Determine which dates need querying from MySQL
        dates_to_query = []
        d = start_date
        while d <= today:
            dt_str = d.isoformat()
            day_path = os.path.join(DAYS_DIR, f'{dt_str}.json')
            need = args.rebuild_all or (d >= refresh_cutoff) or (not os.path.exists(day_path))
            if not need:
                try:
                    existing = json.load(open(day_path, encoding='utf-8'))
                    if existing.get('v') != SCHEMA_VER:
                        need = True
                except Exception:
                    need = True
            if need:
                dates_to_query.append(d)
            d += timedelta(days=1)

        ranges = group_dates_into_chunks(dates_to_query, max_span_days=31)
        print(f'[3/5] Dates to query from MySQL: {len(dates_to_query)} ({len(ranges)} chunk(s))')

        for idx, (r_start, r_end_excl) in enumerate(ranges, 1):
            t0 = time.time()
            r_end_incl = r_end_excl - timedelta(days=1)
            print(f'  Chunk {idx}/{len(ranges)}: {r_start} .. {r_end_incl} ...')
            raw_rows = query_daily_gp_range(cfg, r_start, r_end_excl)
            whsdd_by_day = query_daily_whsdd_range(cfg, r_start, r_end_excl)
            ret_by_day = query_daily_returns_range(cfg, r_start, r_end_excl)
            anoms_by_day = query_daily_anomalies_range(cfg, r_start, r_end_excl, prods, barcodes)
            b9s_by_day, b9p_by_day, b9a_by_day = query_branch_901_daily_range(cfg, r_start, r_end_excl, barcodes)

            rows_by_day = defaultdict(list)
            for row in raw_rows:
                rows_by_day[row[0]].append(row)
            del raw_rows
            gc.collect()

            cur_d = r_start
            written = 0
            while cur_d < r_end_excl:
                dt_str = cur_d.isoformat()
                day_path = os.path.join(DAYS_DIR, f'{dt_str}.json')
                day_rows = rows_by_day.get(dt_str, [])
                chunk = build_day_chunk(
                    dt_str, day_rows, prods, barcodes,
                    anoms_by_day.get(dt_str, []),
                    b9s_by_day.get(dt_str, [0, 0, 0, 0, 0, 0]),
                    b9p_by_day.get(dt_str, []),
                    b9a_by_day.get(dt_str, []),
                    whsdd_day=whsdd_by_day.get(dt_str),
                    ret_day_rows=ret_by_day.get(dt_str),
                )
                if chunk:
                    write_json_compact(day_path, chunk)
                    written += 1
                elif os.path.exists(day_path):
                    os.remove(day_path)
                cur_d += timedelta(days=1)
            print(f'    wrote {written} day file(s) in {time.time()-t0:.1f}s')

        # Prune day/month files outside window
        min_date_str = start_date.isoformat()
        min_mo_str = start_date.strftime('%Y-%m')
        for fn in os.listdir(DAYS_DIR):
            if fn.endswith('.json') and fn[:-5] < min_date_str:
                os.remove(os.path.join(DAYS_DIR, fn))
        for fn in os.listdir(MONTHS_DIR):
            if fn.endswith('.json') and fn[:-5] < min_mo_str:
                os.remove(os.path.join(MONTHS_DIR, fn))

        # Load all active day files and build monthly rollups + meta
        print('[4/5] Building monthly rollups & gp_data/meta.json ...')
        day_files = sorted(fn for fn in os.listdir(DAYS_DIR) if fn.endswith('.json'))
        if not day_files:
            raise RuntimeError('No daily GP data found in window!')

        available_dates = []
        month_dates = defaultdict(list)
        month_day_chunks = defaultdict(list)
        daily_totals = []
        daily_totals_ex = []
        b901_daily = []
        used_prods = set()
        used_stores = set()

        for fn in day_files:
            dt_str = fn[:-5]
            ch = json.load(open(os.path.join(DAYS_DIR, fn), encoding='utf-8'))
            available_dates.append(dt_str)
            mo = dt_str[:7]
            month_dates[mo].append(dt_str)
            month_day_chunks[mo].append(ch)
            sm = ch['sum']
            smx = ch.get('sum_ex') or sm
            # [date, sales, cost, disc, gp, gp_pct, store_count]
            daily_totals.append([dt_str, sm[0], sm[2], sm[1], sm[3], sm[4], sm[5]])
            daily_totals_ex.append([dt_str, smx[0], smx[2], smx[1], smx[3], smx[4], smx[5]])
            b9s = ch.get('b9s') or [0, 0, 0, 0, 0, 0]
            b9g = b9s[0] - b9s[1]
            b9p_pct = round(b9g / b9s[0] * 100, 1) if b9s[0] else 0
            b901_daily.append([dt_str, b9s[0], b9s[1], b9s[2], b9s[3], r2(b9g), b9p_pct, b9s[4], b9s[5]])

            for srow in ch.get('s', []):
                used_stores.add(srow[0])
            for prow in ch.get('p', []):
                used_prods.add(prow[0])
            for pxrow in ch.get('px', []):
                used_prods.add(pxrow[0])
            for arow in ch.get('an', []):
                used_stores.add(arow[2])
                used_prods.add(arow[3])
            for brow in ch.get('b9p', []):
                used_prods.add(brow[0])
            for barow in ch.get('b9a', []):
                used_prods.add(barow[2])

        monthly_list = []
        monthly_ex_list = []
        festival_monthly = []
        month_chunks = {}
        for mo in sorted(month_day_chunks.keys()):
            m_chunk = merge_day_chunks_to_month(mo, month_day_chunks[mo], prods)
            month_chunks[mo] = m_chunk
            write_json_compact(os.path.join(MONTHS_DIR, f'{mo}.json'), m_chunk)
            ms = m_chunk['sum']
            msx = m_chunk.get('sum_ex') or ms
            monthly_list.append({
                'month': mo,
                'sales': ms[0],
                'cost': ms[2],
                'disc': ms[1],
                'gp': ms[3],
                'gp_pct': ms[4],
                'refund': ms[7] if len(ms) > 7 else 0,
                'is_mtd': mo == current_month,
                'days': m_chunk['days'],
            })
            monthly_ex_list.append({
                'month': mo,
                'sales': msx[0],
                'cost': msx[2],
                'disc': msx[1],
                'gp': msx[3],
                'gp_pct': msx[4],
                'is_mtd': mo == current_month,
                'days': m_chunk['days'],
            })
            # Real Festival (Cat 22) monthly history
            fs_rows = m_chunk.get('fs', [])
            f_s = sum(r[2] for r in fs_rows)
            f_c = sum(r[3] for r in fs_rows)
            f_d = sum(r[4] for r in fs_rows)
            f_g = sum(r[5] for r in fs_rows)
            f_q = sum(r[1] for r in fs_rows)
            festival_monthly.append({
                'month': mo,
                'days': m_chunk['days'],
                'is_mtd': mo == current_month,
                'qty': r0(f_q),
                'sales': r2(f_s),
                'cost': r2(f_c),
                'disc': r2(f_d),
                'gp': r2(f_g),
                'gp_pct': r1(f_g / f_s * 100) if f_s else 0,
            })

        latest_date = available_dates[-1]
        default_month = latest_date[:7]
        default_dates = month_dates[default_month]
        default_start = default_dates[0]
        default_end = default_dates[-1]
        days_elapsed = int(default_end.split('-')[2])

        b901_monthly = query_branch_901_monthly(cfg, start_date)
        master_over = build_master_cost_over_price(prods, barcodes, groups)

        # Compact master dictionaries
        stores_dict = {}
        for code in sorted(used_stores | set(stores.keys())):
            si = stores.get(code, {'name': f'สาขา {code}', 'dm': '', 'rm': ''})
            stores_dict[code] = [si['name'], si['dm'], si['rm']]

        prods_dict = {}
        for ip in sorted(used_prods):
            pi = prods.get(ip, {'name': '', 'group': ''})
            prods_dict[ip] = [pi['name'], pi['group']]

        meta_obj = {
            '_meta': {
                'schema': SCHEMA_VER,
                'built_by': BUILT_BY,
                'built_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
                'current_month': default_month,
                'calendar_month': current_month,
                'latest_date': latest_date,
                'min_date': available_dates[0],
                'max_date': latest_date,
                'default_start': default_start,
                'default_end': default_end,
                'days_elapsed': days_elapsed,
                'months': sorted(month_day_chunks.keys()),
                'has_gp_data': True,
            },
            'available_dates': available_dates,
            'month_dates': dict(month_dates),
            'stores': stores_dict,
            'groups': groups,
            'types': types,
            'prods': prods_dict,
            'monthly': monthly_list,
            'monthly_ex': monthly_ex_list,
            'festival_monthly': festival_monthly,
            'daily_totals': daily_totals,
            'daily_totals_ex': daily_totals_ex,
            'master_cost_over_price': master_over,
            'branch_901_monthly': b901_monthly,
            'branch_901_daily': b901_daily,
        }
        write_json_compact(META_FILE, meta_obj)

        # Step 5: backward-compatible gp_analysis_data.json for default (latest non-empty) month
        print(f'[5/5] Writing backward-compatible gp_analysis_data.json (default month: {default_month}) ...')
        legacy_payload = expand_chunk_to_legacy_payload(
            month_chunks[default_month], meta_obj, stores, prods, groups, types, b901_monthly, master_over
        )
        write_json_compact(OUTPUT_FILE, legacy_payload)

        fb_copy = r'F:\facebook\gp_data.json'
        try:
            with open(fb_copy, 'w', encoding='utf-8') as f:
                json.dump(legacy_payload, f, ensure_ascii=False, separators=(',', ':'))
        except Exception:
            pass

        meta_mb = os.path.getsize(META_FILE) / 1024 / 1024
        legacy_mb = os.path.getsize(OUTPUT_FILE) / 1024 / 1024
        total_days_mb = sum(os.path.getsize(os.path.join(DAYS_DIR, fn)) for fn in day_files) / 1024 / 1024
        total_months_mb = sum(os.path.getsize(os.path.join(MONTHS_DIR, fn)) for fn in os.listdir(MONTHS_DIR) if fn.endswith('.json')) / 1024 / 1024
        s = legacy_payload['summary']
        print(f'\n=== Done in {time.time()-t_all:.1f}s ===')
        print(f'  Window       : {available_dates[0]} -> {latest_date} ({len(available_dates)} days, {len(monthly_list)} months)')
        print(f'  Default View : {default_start} -> {default_end} ({default_month})')
        print(f'  Net Sales    : ฿{s["sales"]:,.0f} | Cost: ฿{s["cost"]:,.0f} | GP: ฿{s["gp"]:,.0f} ({s["gp_pct"]:.1f}%)')
        print(f'  Sizes        : meta={meta_mb:.2f} MB | months={total_months_mb:.2f} MB | days={total_days_mb:.2f} MB | legacy={legacy_mb:.2f} MB')

        if not args.no_push:
            push_to_github()
        else:
            print('(--no-push: skipping GitHub push)')

    except Exception as e:
        print(f'ERROR: {type(e).__name__}: {e!r}')
        traceback.print_exc()
        sys.exit(1)


if __name__ == '__main__':
    main()
