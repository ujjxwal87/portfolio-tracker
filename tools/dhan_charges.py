"""Write each Dhan trade row's ACTUAL charges (STT, stamp, exchange, SEBI, GST, DP) to trades.charges.

Dhan's ledger has no per-trade charge lines. What it does have:
  * one "Trades Executed … Equity Cash" line per trading day = that day's net bill, i.e.
    (buys − sells) + every statutory charge for the day. Bill minus the day's traded value is
    therefore the exact charge total for the day.
  * one "DP Transaction Charges" line, dated the day after a sell day, = ₹12.5 + GST per scrip
    delivered out of the demat.
The day's total is split across that day's rows in proportion to their estimated charges (so
stamp duty lands on buys, not sells); each DP line is split across the scrips sold on the sell
day before it. F&O lines are ignored — the schema stores equity only. DDPI charges are an
account-level fee, not a trade cost, and are left out.

Works off a saved pull (scratch/dhan_raw_<first>.json + dhan_ledger_<first>.json, written by
dhan_import.py), so it needs no live token:

  python tools/dhan_charges.py --client "Sohil Monpara"          # dry run
  python tools/dhan_charges.py --client "Sohil Monpara" --apply

Rows the pull doesn't cover keep charges NULL and the app estimates them from broker rates.
"""
import argparse, collections, datetime, json, os, sys
import psycopg2
from dotenv import load_dotenv

from dhan_import import merge, security_map, CORP_ACTIONS, DUMP, ROOT

load_dotenv(os.path.join(ROOT, "backend", ".env"))

# Must match the app's estimate (src/App.jsx BROKER_RATES / estimateOrderCharges) — used only for
# the split within a day, never for the total.
import re
COMMODITY_ETFS = {"GOLDBEES", "SILVERBEES", "GROWWGOLD", "GROWWSLVR"}
def is_etf(sym):
    return sym in COMMODITY_ETFS or bool(re.search(r"(BEES|ETF)$", sym))

def stt_rate(sym, side):
    # Gold/silver ETFs pay no STT; equity ETFs 0.001% on the sell only; shares 0.1% both sides.
    if sym in COMMODITY_ETFS:
        return 0.0
    if is_etf(sym):
        return 0.00001 if side == "SELL" else 0.0
    return 0.001

def est(sym, side, qty, px):
    v = qty * px
    exch, sebi = v * 0.0000297, v * 0.000001
    return v * stt_rate(sym, side) + exch + sebi + (exch + sebi) * 0.18 + (v * 0.00015 if side == "BUY" else 0)


def iso(d):
    return datetime.datetime.strptime(d, "%b %d, %Y").date().isoformat()


def compute(fills, ledger):
    rows = merge(fills, security_map())          # (sym, day, side) -> {qty, price}
    by_day = collections.defaultdict(list)
    for k in rows:
        by_day[k[1]].append(k)

    # Exact traded value per day straight from the fills (signed: buys +), equity only.
    traded = collections.defaultdict(float)
    for f in fills:
        if (f.get("instrument") or "").upper() != "EQUITY":
            continue
        d = str(f.get("exchangeTime"))[:10]
        s = 1 if f["transactionType"].upper() == "BUY" else -1
        traded[d] += s * float(f["tradedQuantity"]) * float(f["tradedPrice"])

    bill = collections.defaultdict(float)
    dp = []
    for r in ledger:
        n = r["narration"]
        if n == "Trades Executed" and "Equity" in (r.get("voucherdesc") or "") \
                and r.get("exchange") == "NSE_CASH":
            bill[iso(r["voucherdate"])] += float(r["debit"]) - float(r["credit"])
        elif n == "DP Transaction Charges":
            dp.append((iso(r["voucherdate"]), float(r["debit"]) - float(r["credit"])))

    charges, problems = {}, []
    for day, keys in sorted(by_day.items()):
        if day not in bill:
            problems.append(f"{day}: no ledger bill (outside the ledger window?) — left NULL")
            continue
        actual = bill[day] - traded[day]
        e = {k: est(k[0], k[2], rows[k]["qty"], rows[k]["price"]) for k in keys}
        tot = sum(e.values())
        # Sanity: a real day's charges are positive and within a few × the statutory estimate.
        if actual < -0.5 or actual > 3 * tot + 60:
            problems.append(f"{day}: bill {bill[day]:.2f} vs traded {traded[day]:.2f} -> {actual:.2f} "
                            f"(est {tot:.2f}) — left NULL")
            continue
        for k in keys:
            charges[k] = max(0.0, actual) * (e[k] / tot if tot else 1 / len(keys))

    sell_days = sorted({k[1] for k in rows if k[2] == "SELL"})
    for d, amt in dp:
        prior = [s for s in sell_days if s < d]
        if not prior:
            problems.append(f"DP {d} ₹{amt}: no sell day before it — dropped")
            continue
        sd = prior[-1]
        sold = [k for k in rows if k[1] == sd and k[2] == "SELL"]
        # A same-day buy+sell of a scrip never leaves the demat, so it draws no DP charge.
        delivered = [k for k in sold if (k[0], sd, "BUY") not in rows]
        if delivered and len(delivered) < len(sold) and abs(amt / len(delivered) - 14.75) < 0.05:
            sold = delivered
        per = amt / len(sold)
        # More scrips billed than we can see (a sell whose securityId no longer resolves): each
        # visible scrip gets one scrip's fee, not a share of the others'.
        if round(amt / 14.75) > len(sold):
            per = 14.75
        if abs(per - 14.75) > 0.05:
            problems.append(f"DP {d} ₹{amt} over {len(sold)} scrips sold {sd} (₹{per:.2f} each, expected 14.75)")
        for k in sold:
            if k in charges:
                charges[k] += per
    return rows, charges, problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--client", required=True)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    first = a.client.split()[0].lower()
    fills = json.load(open(os.path.join(DUMP, f"dhan_raw_{first}.json")))
    ledger = json.load(open(os.path.join(DUMP, f"dhan_ledger_{first}.json")))
    rows, charges, problems = compute(fills, ledger)

    cfg = CORP_ACTIONS.get(a.client, {})
    # IPO allotments carry no STT/stamp — their true charge is ₹0, not unknown.
    for sym, d, side, *_ in cfg.get("inject", []):
        charges[(sym, d, side)] = 0.0
    for sym in cfg.get("exclude", []):
        for k in [k for k in charges if k[0] == sym]:
            del charges[k]

    for p in problems:
        print("  !", p)
    print(f"\n{len(charges)} rows with actual charges, total ₹{sum(charges.values()):,.2f}")

    c = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                         user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD"), sslmode="require")
    cur = c.cursor()
    cur.execute("select id from portfolio_tracker.clients where name=%s", (a.client,))
    cid = cur.fetchone()
    if not cid:
        sys.exit(f"no client {a.client!r}")
    hit = miss = 0
    for (sym, d, side), amt in sorted(charges.items(), key=lambda kv: kv[0][1]):
        cur.execute("""update portfolio_tracker.trades set charges=%s, updated_at=NOW()
                       where client_id=%s and stock_symbol=%s and date=%s and type=%s""",
                    (round(amt, 2), cid[0], sym, d, side))
        if cur.rowcount:
            hit += cur.rowcount
        else:
            miss += 1
            print(f"  ? no DB row for {d} {sym} {side} (₹{amt:.2f})")
    print(f"{hit} DB rows matched, {miss} unmatched")
    if a.apply:
        c.commit()
        print("written")
    else:
        c.rollback()
        print("[DRY RUN] re-run with --apply to write")


if __name__ == "__main__":
    main()
