"""checks.py - post-build validation for Cerebral.
Run from Cerebral/ after a build:
    python checks.py --dash ../cerebral_dash.duckdb --db ../tta.duckdb
Exit code 1 on any FAIL (add --strict to fail on WARN too).
"""
import argparse, datetime as dt, sys
import duckdb

PASS, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"
RESULTS = []

def report(name, status, detail=""):
    RESULTS.append((name, status, detail))
    print(f"  [{status:4}] {name}" + (f"  -- {detail}" if detail else ""), flush=True)

def tables(con):
    return {r[0] for r in con.execute(
        "select table_name from information_schema.tables where table_schema='main'").fetchall()}

def cols(con, t):
    return [r[0] for r in con.execute(
        "select column_name from information_schema.columns where table_name=?", [t]).fetchall()]

def q1(con, sql, params=None):
    return con.execute(sql, params or []).fetchone()[0]

def as_date(v):
    return v.date() if isinstance(v, dt.datetime) else v

def yw_ord(y, w): return y * 53 + w

# ---------------------------------------------------------------- structural
REQUIRED_DASH = [
    "dash_brand_week", "dash_brand_alias", "dash_inventory", "dash_acc_product_inv",
    "dash_events_cost", "dash_event_tracker", "dash_newret_week", "dash_loyalty_week",
    "dash_gwp_receipt", "dash_gwp_day",
    "dash_vm_brand_week", "dash_vm_stock_week", "dash_vm_takeover_xref", "dash_vm_placement_week",
]
VM_LAG_WEEKS_OK = 2   # floor sets are logged by hand; allow a little lag before warning
# Tables built from the Alpine IQ redemption file. If these fall behind sales the
# week loaded with no loyalty data (2026-09-28: Alpine file dropped from the
# Monday drop), which must block the upload rather than warn.
LAG_FAIL_PREFIXES = ("dash_loyalty_", "dash_redemption_", "dash_brand_redemption")

def check_tables_present(dash):
    have = tables(dash)
    print(f"  ({len([t for t in have if t.startswith('dash_')])} dash_* tables found)")
    for t in REQUIRED_DASH:
        if t not in have:
            report(f"table present: {t}", FAIL, "missing - a publish step dropped or skipped it"); continue
        n = q1(dash, f'select count(*) from "{t}"')
        report(f"table present: {t}", PASS if n > 0 else FAIL, f"{n:,} rows")

def latest_yw(con, t):
    return con.execute(f'select iso_year, iso_week from "{t}" order by iso_year desc, iso_week desc limit 1').fetchone()

def check_weeks_aligned(dash):
    have = tables(dash)
    ry, rw = latest_yw(dash, "dash_brand_week")
    print(f"  (reference latest week from dash_brand_week = {ry}-W{rw:02d})")
    for t in sorted(have):
        if not t.startswith("dash_") or t == "dash_brand_week": continue
        if t == "dash_model_forecast":      # the forecast is MEANT to be ahead of sales
            continue
        cs = cols(dash, t)
        if "iso_year" not in cs or "iso_week" not in cs: continue
        y, w = latest_yw(dash, t)
        lag = yw_ord(ry, rw) - yw_ord(y, w)
        if lag == 0: report(f"latest week {t}", PASS, f"{y}-W{w:02d}")
        elif t.startswith("dash_vm_") and lag <= VM_LAG_WEEKS_OK: report(f"latest week {t}", PASS, f"{y}-W{w:02d} ({lag}w behind, within VM tolerance)")
        elif lag == -1: report(f"latest week {t}", WARN, f"{y}-W{w:02d} is 1 week ahead of dash_brand_week (partial week from the Monday drop)")
        elif lag < 0: report(f"latest week {t}", FAIL, f"{y}-W{w:02d} is AHEAD of sales")
        elif t.startswith(LAG_FAIL_PREFIXES): report(f"latest week {t}", FAIL, f"{y}-W{w:02d} - {lag} weeks behind sales; loyalty/redemption must match sales (Alpine file missing from the drop?)")
        else: report(f"latest week {t}", WARN, f"{y}-W{w:02d} - {lag} weeks behind sales (re-run vm_ingest?)")

def check_category_stock(dash):
    """dash_category_week must carry shelf context (skus_in_stock etc.) built from
    fact_inventory_week. FAIL when the last two weeks have none - that means the
    source DB reached publish.py without fact_inventory_week, and every
    'category down' reading silently loses its supply-vs-demand context."""
    t = "dash_category_week"
    if t not in tables(dash): report("category stock context", SKIP, "table missing"); return
    if "skus_in_stock" not in cols(dash, t):
        report("category stock context", FAIL, "no skus_in_stock column - publish.py stock join missing"); return
    weeks = dash.execute(f'select distinct iso_year, iso_week from "{t}" order by 1 desc, 2 desc limit 2').fetchall()
    cov = [(y, w) + dash.execute(f'select count(*), count(skus_in_stock) from "{t}" where iso_year=? and iso_week=?', [y, w]).fetchone()
           for y, w in weeks]
    txt = "; ".join(f"{y}-W{w:02d} {m}/{n} rows" for y, w, n, m in cov)
    if all(m == 0 for *_, m in cov): report("category stock context", FAIL, txt + " - fact_inventory_week missing from source?")
    elif cov[0][3] == 0: report("category stock context", WARN, txt + " - latest week has no stock context yet")
    else: report("category stock context", PASS, txt)

def check_no_dupes(con, t, keys):
    if t not in tables(con): report(f"unique keys {t}", SKIP, "table missing"); return
    missing = [k for k in keys if k not in cols(con, t)]
    if missing: report(f"unique keys {t}", SKIP, f"no column {missing}"); return
    kl = ", ".join(f'"{k}"' for k in keys)
    d = q1(con, f'select count(*) from (select {kl}, count(*) c from "{t}" group by {kl} having c>1)')
    report(f"unique keys {t}({','.join(keys)})", PASS if d == 0 else FAIL, f"{d} duplicate key groups")

# ------------------------------------------------------------- source (tta.duckdb)
def last_sale_date(db):
    return as_date(q1(db, "select max(txn_ts) from fact_line"))

LAST_SALE = None   # set by check_fact_line_basics; lets later checks skip a partial week

def partial_week():
    """True when the sales data ends mid-week (last sale not on a Sunday)."""
    return LAST_SALE is not None and LAST_SALE.weekday() != 6

def step_back(y, w):
    """The ISO week before (y, w)."""
    d = dt.date.fromisocalendar(y, w, 1) - dt.timedelta(days=1)
    return d.isocalendar()[0], d.isocalendar()[1]

def check_fact_line_basics(db):
    nulls = q1(db, "select count(*) from fact_line where store_key is null")
    report("fact_line: no NULL store_key", PASS if nulls == 0 else FAIL, f"{nulls:,} null rows")
    bad = q1(db, "select count(*) from fact_line where store_key not in (1,2,3,4)")
    report("fact_line: store_key in {1,2,3,4}", PASS if bad == 0 else FAIL, f"{bad:,} rows outside")
    nb = q1(db, """select count(*) from fact_line
                   where (brand is null or trim(brand)='') and category not in ('Accessory')
                     and product not ilike '%sample%' and net_sales > 0""")
    report("fact_line: cannabis lines have a brand", PASS if nb == 0 else WARN,
           f"{nb:,} paid non-accessory lines with blank brand (missing from every brand table)")
    ly, lw = latest_yw(db, "fact_line")
    n = q1(db, "select count(*) from fact_line where iso_year=? and iso_week=?", [ly, lw])
    report(f"fact_line: latest week {ly}-W{lw:02d} populated", PASS if n > 1000 else WARN, f"{n:,} lines")
    global LAST_SALE
    last = last_sale_date(db); age = (dt.date.today() - last).days
    LAST_SALE = last
    report("fact_line: sales data current (<= 8 days old)", PASS if age <= 8 else FAIL,
           f"last sale {last}, {age}d ago - Monday drop missing or unprocessed?")
    report("fact_line: latest week complete (last sale on a Sunday)", PASS if last.weekday() == 6 else WARN,
           f"last sale is a {last:%A}; {ly}-W{lw:02d} is a partial week on every weekly chart")

def check_inventory_fresh(db):
    last = last_sale_date(db)
    nxt = last + dt.timedelta(days=1)
    expected = nxt - dt.timedelta(days=nxt.weekday())          # Monday of the week after the last sale
    real = as_date(q1(db, "select max(snapshot_date) from fact_inventory where source is null or source='dutchie_export'"))
    newest = as_date(q1(db, "select max(snapshot_date) from fact_inventory"))
    report("fact_inventory: Dutchie export covers the latest sales week",
           PASS if real and real >= expected else FAIL,
           f"newest export {real}, expected >= {expected} (last sale {last}) - Monday drop missing Current Inventory?")
    report("fact_inventory: newest snapshot of any kind", PASS if (last - newest).days <= 7 else WARN,
           f"{newest} ({(last - newest).days}d before last sale)")
    neg = q1(db, "select count(*) from fact_inventory where qty_on_hand < 0")
    report("fact_inventory: no negative qty_on_hand", PASS if neg == 0 else FAIL, f"{neg:,} rows")
    if "fact_inventory_week" in tables(db):
        qc = [c for c in cols(db, "fact_inventory_week") if "qty" in c.lower() or "floor" in c.lower()]
        if qc:
            n = q1(db, "select " + " + ".join(f'(select count(*) from fact_inventory_week where "{c}" < 0)' for c in qc))
            report("fact_inventory_week: no negative stock", PASS if n == 0 else FAIL, f"{n:,} rows across {qc}")

def check_dim_event(db):
    check_no_dupes(db, "dim_event", ["event_id"])
    z = q1(db, "select count(*) from dim_event where cost_recorded = false and net_tta_cost is not null")
    report("dim_event: unrecorded cost stays NULL (never $0)", PASS if z == 0 else FAIL,
           f"{z} rows with cost_recorded=false but a net_tta_cost value")
    z = q1(db, "select count(*) from dim_event where cost_recorded = true and net_tta_cost is null")
    report("dim_event: recorded cost has a value", PASS if z == 0 else FAIL, f"{z} rows")
    over = q1(db, "select count(*) from dim_event where net_tta_cost > gross_cost + 0.01")
    report("dim_event: net_tta_cost <= gross_cost", PASS if over == 0 else FAIL, f"{over} rows")
    d = q1(db, "select count(*) from dim_event where abs(coalesce(realloc_delta,0)) > 0.01")
    big = q1(db, "select count(*) from dim_event where abs(coalesce(realloc_delta,0)) > 1000")
    report("dim_event: shared-cost re-split vs Airtable export", PASS if d == 0 else WARN,
           f"{d} rows differ from the export ({big} by more than $1,000)")
    ns = q1(db, """select count(*) from (select airtable_record_id, n_stores,
                   count(*) filter (where store_key > 0) c from dim_event group by 1,2 having c > n_stores)""")
    report("dim_event: per-store rows <= n_stores (store 0 = all-stores row)", PASS if ns == 0 else FAIL, f"{ns} events over")
    z = q1(db, "select count(*) from (select airtable_record_id from dim_event group by 1 having count(*) filter (where store_key = 0) > 1)")
    report("dim_event: at most one all-stores row per event", PASS if z == 0 else FAIL, f"{z} events")

# ---------------------------------------------------------- reconciliation
def check_category_vs_basket(dash, weeks=8, tol=0.005):
    """The Charts tab reads net sales from two tables: dash_category_week
    (toggle off, and the category bars) and dash_basket_week (the Week over
    week headline). Both are built from the same sales, so per store and week
    they should agree. A gap means the tab can show two different net sales
    figures for one week. WARN only: it flags the gap without blocking the
    Monday upload."""
    rows = dash.execute("""
        with c as (select store_key, iso_year, iso_week, sum(net) net
                   from dash_category_week group by 1,2,3),
             b as (select store_key, iso_year, iso_week, sum(net) net
                   from dash_basket_week group by 1,2,3)
        select coalesce(c.store_key, b.store_key), coalesce(c.iso_year, b.iso_year),
               coalesce(c.iso_week, b.iso_week), coalesce(c.net, 0), coalesce(b.net, 0)
        from c full join b using (store_key, iso_year, iso_week)
        order by 2 desc, 3 desc, 1""").fetchall()
    if not rows:
        report("charts: category net = basket net", WARN, "no rows to compare"); return
    recent = sorted({(y, w) for _, y, w, _, _ in rows}, reverse=True)[:weeks]
    worst, n_bad, n = None, 0, 0
    for sk, y, w, c, b in rows:
        if (y, w) not in recent: continue
        n += 1
        gap = abs(c - b) / max(abs(b), abs(c), 1)
        if gap > tol: n_bad += 1
        if worst is None or gap > worst[0]: worst = (gap, sk, y, w, c, b)
    gap, sk, y, w, c, b = worst
    detail = (f"{n - n_bad} of {n} store-weeks agree over the last {len(recent)} weeks; "
              f"biggest gap {gap:.2%} (store {sk}, {y}-W{w:02d}: "
              f"category ${c:,.0f} vs basket ${b:,.0f})")
    report("charts: category net = basket net", PASS if n_bad == 0 else WARN, detail)


def check_brand_week_vs_fact(dash, db):
    y, w = latest_yw(dash, "dash_brand_week")
    if partial_week(): y, w = step_back(y, w)   # a partial week never reconciles; judge the last complete one
    d_tot = q1(dash, "select sum(net) from dash_brand_week where iso_year=? and iso_week=?", [y, w]) or 0
    f_tot = q1(db, "select sum(net_sales) from fact_line where iso_year=? and iso_week=?", [y, w]) or 0
    diff = abs(d_tot - f_tot) / f_tot if f_tot else 1
    report(f"dash_brand_week net = fact_line net_sales ({y}-W{w:02d})", PASS if diff <= 0.005 else FAIL,
           f"dash ${d_tot:,.0f} vs fact ${f_tot:,.0f} ({diff:.2%})")
    for sk in (1, 2, 3, 4):
        d = q1(dash, "select sum(net) from dash_brand_week where iso_year=? and iso_week=? and store_key=?", [y, w, sk]) or 0
        f = q1(db, "select sum(net_sales) from fact_line where iso_year=? and iso_week=? and store_key=?", [y, w, sk]) or 0
        if f == 0 and d == 0: continue
        dd = abs(d - f) / f if f else 1
        report(f"  store {sk} reconciles", PASS if dd <= 0.005 else FAIL, f"${d:,.0f} vs ${f:,.0f}")

def check_dash_inventory_current(dash, db):
    snap = as_date(q1(dash, "select max(snapshot_date) from dash_inventory"))
    real = as_date(q1(db, "select max(snapshot_date) from fact_inventory where source is null or source='dutchie_export'"))
    report("dash_inventory: built from newest Dutchie export", PASS if snap == real else FAIL,
           f"dash_inventory {snap} vs newest export {real}")
    d_tot = q1(dash, "select sum(qoh) from dash_inventory") or 0
    fcols = cols(db, "fact_inventory")
    where = "snapshot_date = ?" + (" and sellable" if "sellable" in fcols else "")
    f_tot = q1(db, f"select sum(qty_on_hand) from fact_inventory where {where}", [snap]) or 0
    diff = abs(d_tot - f_tot) / f_tot if f_tot else 1
    report("dash_inventory qoh = fact_inventory (same snapshot)", PASS if diff <= 0.02 else WARN,
           f"dash {d_tot:,.0f} vs fact {f_tot:,.0f} ({diff:.1%})")

# ----------------------------------------------------- business invariants
ALIAS_JOIN = "join dash_brand_alias a on w.brand = a.alias and a.alias <> a.canonical"

def check_alias_applied(dash):
    for t, sev in (("dash_brand_week", FAIL), ("dash_vm_brand_week", FAIL), ("dash_gwp_day", FAIL), ("dash_gwp_receipt", WARN)):
        if t not in tables(dash): continue
        leak = q1(dash, f"select count(*) from {t} w {ALIAS_JOIN}")
        report(f"brand aliases applied in {t}", PASS if leak == 0 else sev, f"{leak} rows still on a raw alias (e.g. 'Ruby Farms')")

def check_gwp(dash, db=None):
    # received (dash_gwp_receipt) vs given out (dash_gwp_day), brand canonicalised on both sides
    rows = dash.execute("""
        with r as (select coalesce(a.canonical, r.brand) brand, r.store_key, min(day) first_receipt, sum(units_received) recv
                   from dash_gwp_receipt r left join dash_brand_alias a on r.brand = a.alias group by 1,2),
             o as (select coalesce(a.canonical, o.brand) brand, o.store_key, sum(units) out_, max(day) last_out
                   from dash_gwp_day o left join dash_brand_alias a on o.brand = a.alias group by 1,2)
        select r.brand, r.store_key, r.first_receipt, r.recv, coalesce(o.out_, 0), o.last_out
        from r left join o using (brand, store_key) order by 1,2""").fetchall()
    if not rows: report("gwp: receipts present", WARN, "dash_gwp_receipt is empty"); return
    last = last_sale_date(db) if db else dt.date.today()
    for brand, sk, first, recv, out, last_out in rows:
        first = as_date(first)
        if out > recv:
            report(f"gwp: {brand} store {sk} units out <= received", WARN, f"out {out:.0f} > received {recv:.0f} - receipt log incomplete?")
        elif out == 0 and (last - first).days >= 7:
            report(f"gwp: {brand} store {sk} free units recorded", FAIL, f"received {recv:.0f} on {first}, nothing in dash_gwp_day - GWP lines not being captured")
        else:
            report(f"gwp: {brand} store {sk} out <= received", PASS, f"{out:.0f} / {recv:.0f} ({out/recv:.0%})")

def check_event_tracker(dash):
    t = "dash_event_tracker"
    check_no_dupes(dash, t, ["airtable_record_id", "bucket"])
    z = q1(dash, f"select count(*) from {t} where signups <> signups_matchable + signups_unmatchable")
    report("event tracker: signups = matchable + unmatchable", PASS if z == 0 else FAIL, f"{z} rows")
    for d in ("d0", "d30", "d90"):
        z = q1(dash, f"select count(*) from {t} where buyers_{d} > signups_matchable")
        report(f"event tracker: buyers_{d} <= matchable", PASS if z == 0 else FAIL, f"{z} rows")
    z = q1(dash, f"select count(*) from {t} where buyers_d0 > buyers_d30 or buyers_d30 > buyers_d90")
    report("event tracker: buyers monotonic d0 <= d30 <= d90", PASS if z == 0 else FAIL, f"{z} rows")
    z = q1(dash, f"select count(*) from {t} where (mature_d90 and not mature_d30) or (mature_d30 and not mature_d0)")
    report("event tracker: maturity flags consistent", PASS if z == 0 else FAIL, f"{z} rows")
    z = q1(dash, f"select count(*) from {t} where cost_recorded = false and net_tta_cost is not null")
    report("event tracker: unrecorded cost is NULL not $0", PASS if z == 0 else FAIL, f"{z} rows")

def check_takeover_calendar(dash):
    t = "dash_vm_takeover_xref"
    rows = dash.execute(f"""select takeover, max(covered_days) from {t}
                            where iso_year=2026 and iso_week=20 and in_window group by 1""").fetchall()
    m = {r[0]: r[1] for r in rows}
    ok = m.get("Timeless") == 4 and m.get("Woodstock", 0) <= 3
    report("takeover: W20 split Woodstock Mon-Wed / Timeless from May 14", PASS if ok else FAIL, str(m))
    z = q1(dash, f"select count(*) from {t} where covered_days < 0 or covered_days > 7")
    report("takeover: covered_days within 0-7", PASS if z == 0 else FAIL, f"{z} rows")
    z = q1(dash, f"select count(*) from {t} where in_window and phase not in ('before','during','after')")
    report("takeover: phase values valid", PASS if z == 0 else WARN, f"{z} rows with unexpected phase")

def check_stock_week(dash):
    t = "dash_vm_stock_week"
    tot = q1(dash, f"select count(*) from {t}") or 1
    unk = q1(dash, f"select count(*) from {t} where products > 0 and products_unknown = products")
    report("stock-week: fully-unknowable brand-weeks < 10%", PASS if unk / tot < 0.10 else WARN, f"{unk/tot:.1%}")
    z = q1(dash, f"select count(*) from {t} where floor_start < 0 or floor_end < 0 or total_end < 0")
    report("stock-week: no negative stock", PASS if z == 0 else FAIL, f"{z} rows")
    z = q1(dash, f"select count(*) from {t} where floor_sell_through < 0 or floor_sell_through > 1.5")
    report("stock-week: floor_sell_through sane (0-150%)", PASS if z == 0 else WARN, f"{z} rows")
    # publish_vm.py: brand_stockout = floor empty at week end, OR every product that was on the
    # floor provably ran dry (so products_stocked_out > 0). Anything else is a contradiction.
    z = q1(dash, f"select count(*) from {t} where brand_stockout and floor_end > 0 and products_stocked_out = 0")
    report("stock-week: brand_stockout has a cause (empty floor or a stocked-out product)", PASS if z == 0 else FAIL, f"{z} rows")
    z = q1(dash, f"select count(*) from {t} where brand_stockout and floor_end > 0")
    report("stock-week: stocked-out brands with floor stock at week end", PASS if z == 0 else WARN,
           f"{z} rows - stock ended on the floor for a product that never started there or was moved to floor (ledger gap?)")
    z = q1(dash, f"select count(*) from {t} where products_stocked_out > products or products_unknown > products or products_on_floor_end > products")
    report("stock-week: product counters <= products", PASS if z == 0 else FAIL, f"{z} rows")


# ------------------------------------------------- build-quality guards (2026-10)
def _ym(y, w): return f"{y}-W{w:02d}"

def check_margin_sanity(dash):
    """(a) gm/net per store-week must sit in 10-80% once the week has real volume.
    Reads dash_brand_week, so it catches a bad cost feed before the app does."""
    t = "dash_brand_week"
    if t not in tables(dash): report("margin sanity per store-week", SKIP, "table missing"); return
    rows = dash.execute(f"""select store_key, iso_year, iso_week, sum(gm) g, sum(net) n, sum(gm)/sum(net) m
        from {t} where store_key > 0 group by 1,2,3
        having sum(net) > 20000 and (sum(gm)/sum(net) < 0.10 or sum(gm)/sum(net) > 0.80)
        order by 1,2,3""").fetchall()
    if not rows: report("margin sanity per store-week (10-80%, net > $20k)", PASS, "all store-weeks in range"); return
    txt = "; ".join(f"store {sk} {_ym(y, w)} {m:.0%} (${n:,.0f})" for sk, y, w, g, n, m in rows[:12])
    report("margin sanity per store-week (10-80%, net > $20k)", FAIL,
           f"{len(rows)} store-weeks out of range: {txt}" + (" ..." if len(rows) > 12 else ""))

def check_days_open(dash):
    """(b) a week cannot have more than 7 trading days."""
    t = "dash_basket_week"
    if t not in tables(dash) or "days_open" not in cols(dash, t): report("days_open <= 7", SKIP, "table/column missing"); return
    n = q1(dash, f"select count(*) from {t} where days_open > 7")
    report("days_open <= 7 in dash_basket_week", PASS if n == 0 else FAIL,
           f"{n} rows over 7 (Monday 00:xx Delivery orders counted as an 8th day?)")
    if "days_open" in cols(dash, "dash_category_week"):
        n = q1(dash, "select count(*) from dash_category_week where days_open > 7")
        report("days_open <= 7 in dash_category_week", PASS if n == 0 else FAIL, f"{n} rows over 7")

def check_redemption_drop(dash):
    """(c) latest week's chain redemption $ vs the mean of the prior four weeks.
    A missing Alpine file shows up as a cliff here even when the week row exists."""
    t = "dash_basket_week"
    if t not in tables(dash): report("redemption $ vs prior 4 weeks", SKIP, "table missing"); return
    rows = dash.execute(f"""select iso_year, iso_week, sum(redeem_value) from {t}
        group by 1,2 order by 1 desc, 2 desc limit 6""").fetchall()
    if len(rows) < 5: report("redemption $ vs prior 4 weeks", SKIP, "fewer than 5 weeks"); return
    if partial_week() and len(rows) >= 6: rows = rows[1:]   # latest week is partial: judge the last complete one
    (y, w, cur), prior = rows[0], rows[1:5]
    base = sum((r[2] or 0) for r in prior) / 4
    cur = cur or 0
    ratio = cur / base if base else 1
    st = FAIL if ratio < 0.40 else WARN if ratio < 0.60 else PASS
    report(f"redemption $ {_ym(y, w)} vs prior 4-week mean", st,
           f"${cur:,.0f} vs ${base:,.0f} ({ratio:.0%}); WARN < 60%, FAIL < 40%")

def check_store_zero_redemptions(dash):
    """(c2) a store that rang baskets in the latest week but shows zero redemptions.
    This is what an Alpine IQ export pulled with a location filter looks like
    (12 Oct 2026: the W41 file held Union Square only; three stores read $0)."""
    t = "dash_basket_week"
    if t not in tables(dash): report("stores with zero redemptions, latest week", SKIP, "table missing"); return
    y, w = dash.execute(f"select iso_year, iso_week from {t} group by 1,2 order by 1 desc, 2 desc limit 1").fetchone()
    rows = dash.execute(f"""select store_key, sum(baskets), coalesce(sum(redeem_value), 0) from {t}
        where iso_year = {y} and iso_week = {w} and store_key > 0 group by 1 order by 1""").fetchall()
    bad = [f"store {k} ({int(b):,} baskets)" for k, b, r in rows if (b or 0) >= 200 and (r or 0) == 0]
    report(f"stores with zero redemptions {_ym(y, w)}", FAIL if bad else PASS,
           ("; ".join(bad) + " -- was the Alpine IQ export pulled with all locations selected?") if bad
           else f"all {len(rows)} active stores have redemptions")

def check_loyalty_store_ties(dash):
    """(d) store rows (store_key > 0) must add up to the chain row (store_key = 0)
    for the last 8 weeks. Catches any thin-cell cut creeping back in."""
    for t in sorted(x for x in tables(dash) if x.startswith("dash_loyalty_")):
        cs = cols(dash, t)
        if "store_key" not in cs or "iso_week" not in cs: continue
        metrics = [m for m in ("baskets", "net", "redemptions", "redeem_value") if m in cs]
        if not metrics: continue
        weeks = dash.execute(f'select distinct iso_year, iso_week from "{t}" order by 1 desc, 2 desc limit 8').fetchall()
        if not weeks: report(f"loyalty store rows tie to chain: {t}", SKIP, "empty"); continue
        lo = min(yw_ord(y, w) for y, w in weeks)
        worst, where = 1.0, ""
        for m in metrics:
            for y, w, chain, stores in dash.execute(f"""select iso_year, iso_week,
                    sum(case when store_key = 0 then {m} end), sum(case when store_key > 0 then {m} end)
                    from "{t}" where iso_year*53 + iso_week >= ? group by 1,2 order by 1,2""", [lo]).fetchall():
                if not chain: continue
                r = (stores or 0) / chain
                if r < worst: worst, where = r, f"{m} {_ym(y, w)}"
        report(f"loyalty store rows tie to chain: {t}", PASS if worst >= 0.98 else FAIL,
               f"worst {worst:.1%}" + (f" ({where})" if where else "") + " over last 8 weeks; need >= 98%")

def check_newret_swing(dash):
    """(e) new-customer share (chain, id_scope='all') moving > 5 points in a week
    usually means an ID-matching change, not a real shift."""
    t = "dash_newret_week"
    if t not in tables(dash): report("new-customer share swing", SKIP, "table missing"); return
    rows = dash.execute(f"""select iso_year, iso_week,
            sum(case when segment='New' then customers end) * 1.0 / nullif(sum(customers), 0)
        from {t} where store_key = 0 and id_scope = 'all' group by 1,2 order by 1 desc, 2 desc limit 2""").fetchall()
    if len(rows) < 2 or rows[0][2] is None or rows[1][2] is None: report("new-customer share swing", SKIP, "fewer than 2 weeks"); return
    (y, w, cur), (py, pw, prev) = rows
    d = (cur - prev) * 100
    report(f"new-customer share {_ym(y, w)} vs {_ym(py, pw)}", WARN if abs(d) > 5 else PASS,
           f"{cur:.1%} vs {prev:.1%} ({d:+.1f} pts); WARN beyond 5 pts")

def check_brand_name_collisions(dash):
    """(f) brand names that differ only by case, spaces or punctuation but are not
    mapped to one canonical in dash_brand_alias (e.g. 'Ruby Farms' vs 'Ruby')."""
    t = "dash_brand_week"
    if t not in tables(dash) or "dash_brand_alias" not in tables(dash): report("brand name collisions", SKIP, "table missing"); return
    rows = dash.execute(f"""
        with b as (select distinct brand from {t} where brand is not null),
             c as (select b.brand, coalesce(a.canonical, b.brand) canon,
                          regexp_replace(lower(strip_accents(b.brand)), '[^a-z0-9]', '', 'g') norm
                   from b left join (select distinct alias, canonical from dash_brand_alias) a on a.alias = b.brand)
        select norm, list(distinct brand order by brand) from c where norm <> ''
        group by norm having count(distinct brand) > 1 and count(distinct canon) > 1 order by norm""").fetchall()
    if not rows: report("brand name collisions (unaliased)", PASS, "none"); return
    txt = "; ".join(" | ".join(b) for _, b in rows[:15])
    report("brand name collisions (unaliased)", WARN, f"{len(rows)} groups: {txt}" + (" ..." if len(rows) > 15 else ""))

def check_control_buffer(dash, db):
    """(g) control store-days must not hold their own event inside the buffer.
    NOT IMPLEMENTED: dash_events_detail publishes lift results, not the control-day
    set, so the check means re-running the events_onsite.py control selection
    (per-store blocked sets, CONTROL_WINDOW_DAYS, same-weekday filter) against
    dim_event and fact_line - well over 30 lines. Left as an explicit SKIP."""
    report("events: control days clear of own-store events", SKIP,
           "not implemented (needs a re-run of events_onsite control selection)")

# ------------------------------------------------------------ promo lab (2026-10)
PROMO_SKIP = "dash file predates the promo tables - run publish_promo.py after publish_vm.py"

def _takeover_names():
    """TAKEOVERS names from cerebral_public.py without importing it (that would start Streamlit)."""
    import ast
    from pathlib import Path
    src = (Path(__file__).resolve().parent / "cerebral_public.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "TAKEOVERS" for t in node.targets):
            return [t["name"] for t in ast.literal_eval(node.value)]
    return None

def check_promo_defs(dash):
    """promos.py validates (unique ids, dates, mechanics, params, takeover names) and
    every promo in PROMOS has its row in dash_promo_def."""
    import promos
    try:
        promos.validate_promos(_takeover_names())
        report("promos.py validates", PASS, f"{len(promos.PROMOS)} promos")
    except Exception as e:
        report("promos.py validates", FAIL, str(e).replace("\n", " "))
    if "dash_promo_def" not in tables(dash): report("promo defs published", SKIP, PROMO_SKIP); return
    have = {r[0] for r in dash.execute("select promo_id from dash_promo_def").fetchall()}
    missing = [p["id"] for p in promos.PROMOS if p["id"] not in have]
    report("every promo has a dash_promo_def row", PASS if not missing else FAIL,
           f"{len(have)} rows" + (f"; missing {missing}" if missing else ""))

def check_promo_day(dash):
    """Day rows run through last_day for every active/done promo, counts nest
    (applied <= qualifying <= store baskets), est_discount >= 0, no duplicate
    (promo_id, store_key, day). WARN when an active promo has no qualifying basket
    chain-wide on its last 3 days (a wrong brand pattern or category looks like this)."""
    t = "dash_promo_day"
    if t not in tables(dash) or "dash_promo_def" not in tables(dash): report("promo day rows", SKIP, PROMO_SKIP); return
    check_no_dupes(dash, t, ["promo_id", "store_key", "day"])
    z = q1(dash, f"select count(*) from {t} where applied_baskets > qualifying_baskets or qualifying_baskets > store_baskets")
    report("promo day: applied <= qualifying <= store baskets", PASS if z == 0 else FAIL, f"{z} rows")
    z = q1(dash, f"select count(*) from {t} where est_discount < 0 or est_discount is null")
    report("promo day: est_discount >= 0", PASS if z == 0 else FAIL, f"{z} rows")
    defs = dash.execute("""select promo_id, status, start, "end", last_day, mechanic from dash_promo_def
                           where status in ('active', 'done') order by start""").fetchall()
    for pid, status, start, end, last, mech in defs:
        start, end, last = as_date(start), as_date(end), as_date(last)
        expected = min(end, last)
        mx = as_date(q1(dash, f"select max(day) from {t} where promo_id = ?", [pid]))
        if mx is None:
            report(f"promo day rows: {pid}", WARN if start > last else FAIL, "no day rows")
            continue
        report(f"promo day rows: {pid} through {expected}", PASS if mx >= expected else FAIL,
               f"last day row {mx} ({status})")
        if status == "active":
            lo = last - dt.timedelta(days=2)
            q = q1(dash, f"select coalesce(sum(qualifying_baskets), 0) from {t} where promo_id = ? and in_window and day between ? and ?",
                   [pid, lo, last])
            report(f"promo activity: {pid} last 3 days", PASS if q > 0 else WARN,
                   f"{q:,} qualifying baskets chain-wide" + ("" if q else " - wrong brand pattern or category in promos.py?"))

def check_promo_leak(dash):
    """No dash_promo_* column may carry an identifier (customer / name / phone / email).
    Same rule as publish_promo.leak_check, so the two cannot drift apart."""
    have = sorted(x for x in tables(dash) if x.startswith("dash_promo_"))
    if not have: report("promo tables: no identifier columns", SKIP, PROMO_SKIP); return
    from publish_promo import leak_check
    bad = leak_check(dash)
    report("promo tables: no identifier columns", PASS if not bad else FAIL,
           f"{len(have)} tables scanned" + (f"; {bad}" if bad else ""))

# ------------------------------------------------------- visit rhythm (2026-12)
FREQ_SKIP = "dash file has no dash_freq_* tables - publish_frequency.py has not run on it"
FREQ_TABLES = ["dash_freq_store_week", "dash_freq_regulars", "dash_freq_newcomer",
               "dash_freq_newcomer_cat", "dash_freq_by_size", "dash_freq_meta"]
FREQ_LAG_WEEKS_OK = 1

def check_frequency(dash):
    """publish_frequency.py wrote its tables, they are not empty, the weekly ones
    reach the latest sales week (FAIL when more than one week behind), no column
    looks like a customer identifier, and the rates are inside 0-1. Absent tables
    are a WARN: the step is missing from the refresh, the rest of the file is fine."""
    have = tables(dash)
    missing = [t for t in FREQ_TABLES if t not in have]
    if len(missing) == len(FREQ_TABLES):
        report("visit rhythm tables present", WARN, FREQ_SKIP); return
    if missing:
        report("visit rhythm tables present", FAIL, f"missing {missing} - the publish step stopped part-way"); return
    report("visit rhythm tables present", PASS, f"{len(FREQ_TABLES)} tables")
    from publish_frequency import leak_check
    bad = leak_check(dash)
    report("visit rhythm: no identifier columns", PASS if not bad else FAIL,
           f"{len([t for t in have if t.startswith('dash_freq_')])} tables scanned" + (f"; {bad}" if bad else ""))
    ry, rw = latest_yw(dash, "dash_brand_week")
    for t in ("dash_freq_store_week", "dash_freq_regulars", "dash_freq_newcomer"):
        n = q1(dash, f"select count(*) from {t}")
        if n == 0:
            report(f"visit rhythm: {t} has rows", FAIL, "empty - no cell reached the 25-customer minimum, or the build read no visits")
            continue
        y, w = latest_yw(dash, t)
        lag = yw_ord(ry, rw) - yw_ord(y, w)
        report(f"visit rhythm: {t} reaches the latest sales week", PASS if lag <= FREQ_LAG_WEEKS_OK else FAIL,
               f"{_ym(y, w)} vs sales {_ym(ry, rw)}" + (f" ({lag}w behind)" if lag > 0 else ""))
    for t in ("dash_freq_by_size", "dash_freq_newcomer_cat"):
        n = q1(dash, f"select count(*) from {t}")
        report(f"visit rhythm: {t} has rows", PASS if n > 0 else WARN,
               f"{n:,} rows" + ("" if n else " (needs 60+ days of history / net_ex_<cat> columns on fact_basket)"))
    mn = q1(dash, "select min_customers from dash_freq_meta")
    small = q1(dash, "select (select count(*) from dash_freq_store_week where customers < 25)"
                     " + (select count(*) from dash_freq_regulars where regulars < 25)"
                     " + (select count(*) from dash_freq_newcomer where newcomers < 25)"
                     " + (select count(*) from dash_freq_newcomer_cat where newcomers < 25)"
                     " + (select count(*) from dash_freq_by_size where customers < 25)")
    report("visit rhythm: no cell under 25 customers", PASS if small == 0 and mn >= 25 else FAIL,
           f"{small} rows under 25; built with a minimum of {mn}")
    z = q1(dash, "select (select count(*) from dash_freq_newcomer where not accruing and (rate_30d_any is null"
                 " or rate_30d_any < 0 or rate_30d_any > 1 or rate_30d_same > rate_30d_any + 1e-9))"
                 " + (select count(*) from dash_freq_newcomer where accruing and rate_30d_any is not null)"
                 " + (select count(*) from dash_freq_store_week where median_gap_days < 0"
                 " or first_visit_share < 0 or first_visit_share > 1)")
    report("visit rhythm: rates in range, open cohorts carry no rate", PASS if z == 0 else FAIL, f"{z} rows")

# ------------------------------------------------------------ win-back (2026-12) BEGIN
WINBACK_TABLES = ["dash_winback_cohort", "dash_winback_segment", "dash_winback_meta"]
WINBACK_ABSENT = ("publish_winback.py has not run on this file - the Win-back tab falls back to an assumed rate "
                  "(add the step after 'Publish dashboard file', or the source DB lacks fact_basket)")

def check_winback(dash):
    """publish_winback.py wrote its three tables, they reach the same week as sales,
    every rate is a share between 0 and 1, the 60-day rate is never below the 30-day
    rate in a closed cohort, accruing / suppressed cohorts carry no rates, no published
    count sits under the small-cell threshold, and no column looks like an identifier.
    Absent tables are a WARN: the app copes and says so."""
    have = tables(dash)
    missing = [t for t in WINBACK_TABLES if t not in have]
    if len(missing) == len(WINBACK_TABLES):
        report("win-back tables present", WARN, WINBACK_ABSENT); return
    if missing:
        report("win-back tables present", FAIL, f"missing {missing} - a half-finished publish_winback run"); return
    nc, ns = q1(dash, "select count(*) from dash_winback_cohort"), q1(dash, "select count(*) from dash_winback_segment")
    report("win-back tables present", PASS if nc and ns else FAIL, f"{nc:,} cohort rows, {ns:,} segments")
    if not (nc and ns): return
    through, n_min, closed = dash.execute(
        "select data_through, min_customers, closed_cohorts from dash_winback_meta").fetchone()
    through = as_date(through)
    ry, rw = latest_yw(dash, "dash_brand_week")
    ty, tw, _ = through.isocalendar()
    lag = yw_ord(ry, rw) - yw_ord(ty, tw)
    report("win-back not stale", PASS if lag <= 0 else FAIL,
           f"data through {through} ({ty}-W{tw:02d}); sales {ry}-W{rw:02d}"
           + ("" if lag <= 0 else f" - {lag} weeks behind, publish_winback.py did not run on this build"))
    report("win-back has a closed cohort", PASS if closed else WARN,
           f"{closed} closed months" + ("" if closed else " - history too short for a 60-day follow-up"))
    report("win-back small-cell threshold", PASS if n_min >= 25 else FAIL, f"built with {n_min} customers (rule: 25)")
    z = q1(dash, """select (select count(*) from dash_winback_cohort
                            where rate_30 < 0 or rate_30 > 1 or rate_60 < 0 or rate_60 > 1)
                         + (select count(*) from dash_winback_segment
                            where rate_30 < 0 or rate_30 > 1 or rate_60 < 0 or rate_60 > 1)""")
    report("win-back: return rates within 0-1", PASS if z == 0 else FAIL, f"{z} rows")
    z = q1(dash, "select count(*) from dash_winback_cohort where status = 'closed' and (rate_60 is null or rate_30 is null or rate_60 < rate_30)")
    report("win-back: 60-day rate >= 30-day rate, closed cohorts", PASS if z == 0 else FAIL, f"{z} rows")
    z = q1(dash, """select count(*) from dash_winback_cohort where status <> 'closed'
                    and (rate_30 is not null or rate_60 is not null or returned_30 is not null or returned_60 is not null)""")
    report("win-back: accruing / suppressed cohorts carry no rates", PASS if z == 0 else FAIL, f"{z} rows")
    z = q1(dash, f"""select (select count(*) from dash_winback_cohort where lapsed < {int(n_min)})
                          + (select count(*) from dash_winback_segment where lapsed_people < {int(n_min)} or newly_lapsed < {int(n_min)})""")
    report("win-back: no published group under the threshold", PASS if z == 0 else FAIL, f"{z} rows")
    check_no_dupes(dash, "dash_winback_cohort", ["store_key", "category", "lapse_days", "cohort_month"])
    from publish_winback import leak_check
    bad = leak_check(dash)
    report("win-back tables: no identifier columns", PASS if not bad else FAIL,
           f"{len(WINBACK_TABLES)} tables scanned" + (f"; {bad}" if bad else ""))
# ------------------------------------------------------------ win-back END

# ------------------------------------------------------------------- main
# ------------------------------------------------------------------ model lab
MODEL_SKIP = "publish_model.py has not run on this file"
MODEL_TABLES = ["dash_model_week", "dash_model_summary", "dash_model_coef", "dash_model_fit",
                "dash_model_backtest", "dash_model_backtest_summary", "dash_model_forecast",
                "dash_model_brand", "dash_insights", "dash_model_meta"]

def check_model_tables(dash):
    """publish_model.py wrote every table, the fits cover the last complete week,
    every store x category with enough history got a fit, no coefficient is NaN,
    and R-squared stays in [0, 1]. Not a check that the model is any good - the
    backtest in the tab does that - only that the build ran all the way through."""
    have = tables(dash)
    missing = [t for t in MODEL_TABLES if t not in have]
    if missing:
        report("model tables present", SKIP if len(missing) == len(MODEL_TABLES) else FAIL,
               MODEL_SKIP if len(missing) == len(MODEL_TABLES) else f"missing {missing}")
        return
    if "_empty" in cols(dash, "dash_model_fit"):
        report("model fits exist", FAIL, "dash_model_fit is empty"); return
    y, w = dash.execute("select iso_year, iso_week from dash_model_fit order by week_start desc limit 1").fetchone()
    cy, cw = dash.execute("select iso_year, iso_week from dash_category_week order by 1 desc, 2 desc limit 1").fetchone()
    lag = yw_ord(cy, cw) - yw_ord(y, w)
    report("model fits reach the last complete week", PASS if lag <= 1 else FAIL,
           f"fit {y}-W{w:02d}, sales {cy}-W{cw:02d}")
    none = q1(dash, "select count(*) from dash_model_summary where model_kind = 'none' and n_weeks >= ?",
              [q1(dash, "select min_weeks from dash_model_meta")])
    report("every eligible store x category fitted", PASS if none == 0 else FAIL, f"{none} skipped with enough weeks")
    nan = q1(dash, "select count(*) from dash_model_coef where coef is null or isnan(coef) or isnan(se)")
    report("no NaN coefficients", PASS if nan == 0 else FAIL, f"{nan} rows")
    bad_r2 = q1(dash, "select count(*) from dash_model_summary where r2 is not null and (r2 < -0.001 or r2 > 1.001)")
    report("R-squared in range", PASS if bad_r2 == 0 else FAIL, f"{bad_r2} rows")
    nfit = q1(dash, "select count(*) from dash_model_summary where model_kind != 'none'")
    nstock = q1(dash, "select count(*) from dash_model_summary where model_kind = 'stock'")
    report("stock control in use", PASS if nstock > 0 else WARN,
           f"{nstock} of {nfit} fits carry SKUs-in-stock" + ("" if nstock else " (no inventory history reached dash_category_week)"))
    n_ins = 0 if "_empty" in cols(dash, "dash_insights") else q1(dash, "select count(*) from dash_insights")
    report("TL;DR lines written", PASS if n_ins > 0 else WARN, f"{n_ins} lines" + ("" if n_ins else " (nothing stood out, or the insight rules found no data)"))
    if n_ins:
        blank = q1(dash, "select count(*) from dash_insights where headline is null or length(headline) < 20")
        report("TL;DR lines readable", PASS if blank == 0 else FAIL, f"{blank} blank/short headlines")
        loses = q1(dash, "select count(*) from dash_model_backtest_summary where store_key = 0 and verdict = 'loses'")
        tot = q1(dash, "select count(*) from dash_model_backtest_summary where store_key = 0")
        report("chain forecasts beat or tie 'same as last week'", PASS if tot == 0 or loses <= tot / 2 else WARN,
               f"{loses} of {tot} chain categories lose (the tab says so; a majority losing usually means a data problem upstream)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dash", default="cerebral_dash.duckdb")
    ap.add_argument("--db", default=None, help="tta.duckdb (optional; enables source checks)")
    ap.add_argument("--strict", action="store_true", help="WARN counts as failure")
    a = ap.parse_args()
    try: dash = duckdb.connect(a.dash, read_only=True)
    except Exception as e: print(f"cannot open {a.dash}: {e}"); sys.exit(2)
    db = None
    if a.db:
        try: db = duckdb.connect(a.db, read_only=True)
        except Exception as e: print(f"cannot open {a.db} (is Streamlit holding it?): {e}")

    def run(label, fn, *args):
        try: fn(*args)
        except Exception as e: report(label, FAIL, f"check crashed: {e}")

    print(f"== Cerebral checks  dash={a.dash}  db={a.db or '-'}  {dt.datetime.now():%Y-%m-%d %H:%M}")
    print("-- structural")
    run("tables", check_tables_present, dash); run("weeks", check_weeks_aligned, dash)
    run("dupes brand_week", check_no_dupes, dash, "dash_brand_week", ["store_key", "iso_year", "iso_week", "brand", "category"])
    run("dupes events_cost", check_no_dupes, dash, "dash_events_cost", ["airtable_record_id"])
    run("dupes vm_brand_week", check_no_dupes, dash, "dash_vm_brand_week", ["brand", "store_key", "iso_year", "iso_week"])
    if db:
        print("-- source")
        run("fact_line", check_fact_line_basics, db); run("inventory", check_inventory_fresh, db); run("dim_event", check_dim_event, db)
        print("-- reconciliation")
        run("brand_week", check_brand_week_vs_fact, dash, db); run("dash_inventory", check_dash_inventory_current, dash, db)
    print("-- invariants")
    run("alias", check_alias_applied, dash); run("gwp", check_gwp, dash, db)
    run("event tracker", check_event_tracker, dash)
    run("takeover", check_takeover_calendar, dash); run("stock week", check_stock_week, dash)
    run("category stock", check_category_stock, dash)
    run("category vs basket", check_category_vs_basket, dash)
    print("-- build-quality guards")
    run("margin sanity", check_margin_sanity, dash); run("days_open", check_days_open, dash)
    run("redemption drop", check_redemption_drop, dash); run("zero-redemption stores", check_store_zero_redemptions, dash); run("loyalty ties", check_loyalty_store_ties, dash)
    run("newret swing", check_newret_swing, dash); run("brand collisions", check_brand_name_collisions, dash)
    run("control buffer", check_control_buffer, dash, db)
    print("-- promo lab")
    run("promo defs", check_promo_defs, dash); run("promo day", check_promo_day, dash)
    run("promo leak", check_promo_leak, dash)
    print("-- win-back")
    run("win-back", check_winback, dash)
    print("-- model lab")
    run("model tables", check_model_tables, dash)
    print("-- visit rhythm")
    run("visit rhythm", check_frequency, dash)

    counts = {s: sum(1 for _, st, _ in RESULTS if st == s) for s in (PASS, FAIL, WARN, SKIP)}
    print(f"== {counts[PASS]} pass, {counts[FAIL]} fail, {counts[WARN]} warn, {counts[SKIP]} skip")
    for n, s, d in RESULTS:
        if s == FAIL: print(f"   FAIL {n} -- {d}")
    sys.exit(1 if counts[FAIL] + (counts[WARN] if a.strict else 0) else 0)

if __name__ == "__main__":
    main()
