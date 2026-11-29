"""Synthetic banking warehouse (local stand-in for Redshift Serverless governed marts).

Every reconciled load is published to an immutable, versioned schema
(`analytics_<snapshot_id>`) - the v1.2 snapshot-pinning mechanism, since Redshift has
no native time travel. Figures are synthetic and calibrated so the worked example in
the architecture document reproduces exactly: California net card revenue
$20.0M (Q2 2026) -> $17.6M (Q3 2026), driven by interest -$1.2M, interchange -$0.8M,
fee -$0.4M.
"""

from __future__ import annotations

import argparse
import csv
import random
import tempfile
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import duckdb

STATES = [  # region_id, code, name, sales region, scale vs CA
    (1, "CA", "California", "West", Decimal("1.00")),
    (2, "TX", "Texas", "Central", Decimal("0.80")),
    (3, "NV", "Nevada", "West", Decimal("0.20")),
    (4, "AZ", "Arizona", "West", Decimal("0.30")),
    (5, "NY", "New York", "East", Decimal("0.90")),
    (6, "FL", "Florida", "East", Decimal("0.60")),
]
CARD_PRODUCTS = [(1, "Cash Rewards Card", "consumer", Decimal("0.50")),
                 (2, "Travel Card", "consumer", Decimal("0.30")),
                 (3, "Business Card", "commercial", Decimal("0.20"))]
LOAN_PRODUCTS = [(4, "Auto Loan", "consumer"), (5, "Mortgage", "consumer"), (6, "Commercial Term Loan", "commercial")]
SEGMENTS = [(1, "mass", Decimal("0.45")), (2, "affluent", Decimal("0.30")), (3, "premium", Decimal("0.15")),
            (4, "small_business", Decimal("0.10"))]

# California quarterly targets in USD millions: (interest, interchange, fee)
CA_TARGETS = {
    1: (Decimal("9.8"), Decimal("6.5"), Decimal("3.2")),
    2: (Decimal("10.0"), Decimal("6.6"), Decimal("3.4")),
    3: (Decimal("8.8"), Decimal("5.8"), Decimal("3.0")),
}
STATE_DRIFT = {"TX": (1.00, 1.02, 1.04), "NV": (1.0, 1.0, 0.97), "AZ": (1.0, 1.01, 1.03),
               "NY": (1.0, 1.01, 1.0), "FL": (1.0, 0.99, 1.02)}
SNAPSHOTS = {"v2026q2_1": date(2026, 7, 1), "v2026q3_1": date(2026, 10, 1)}
CENT = Decimal("0.01")


def _quarter_days(q: int) -> list[date]:
    start = date(2026, 3 * q - 2, 1)
    end = date(2026, 3 * q + 1, 1) if q < 4 else date(2027, 1, 1)
    return [start + timedelta(days=i) for i in range((end - start).days)]


def _distribute(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split total across weights to the cent, exact to the cent (remainder on the last item)."""
    s = sum(weights)
    parts = [(total * w / s).quantize(CENT, ROUND_HALF_UP) for w in weights]
    parts[-1] += total - sum(parts)
    return parts


def build_card_rows(rng: random.Random) -> list[tuple]:
    rows = []
    for q, (i_m, x_m, f_m) in CA_TARGETS.items():
        days = _quarter_days(q)
        day_w = [Decimal(1) + Decimal(rng.randint(-8, 8)) / 100 + (Decimal("0.06") if d.weekday() < 5 else 0)
                 for d in days]
        for region_id, code, _name, _sr, scale in STATES:
            drift = Decimal(str(STATE_DRIFT.get(code, (1, 1, 1))[q - 1]))
            targets = [t * Decimal(1_000_000) * scale * drift for t in (i_m, x_m, f_m)]
            combos = [(p, s) for p in CARD_PRODUCTS for s in SEGMENTS]
            combo_w = [p[3] * s[2] for p, s in combos]
            cells = [(di, ci) for di in range(len(days)) for ci in range(len(combos))]
            cell_w = [day_w[di] * combo_w[ci] for di, ci in cells]
            parts = [_distribute(t.quantize(CENT), cell_w) for t in targets]
            for k, (di, ci) in enumerate(cells):
                (pid, _pn, _pl, _pw), (sid, sname, _sw) = combos[ci]
                interest, interchange, fee = parts[0][k], parts[1][k], parts[2][k]
                base = int(4000 * float(scale) * float(_pw) * float(_sw)) + rng.randint(0, 40)
                if code == "NV" and sname == "premium" and pid == 2:
                    base = 4  # deliberately tiny group for disclosure-control tests
                rows.append((days[di], region_id, pid, sid, interest, interchange, fee,
                             interest + interchange + fee, base))
    return rows


def build_loan_rows(rng: random.Random) -> list[tuple]:
    rows = []
    month_ends = [date(2026, m + 1, 1) - timedelta(days=1) for m in range(1, 10)]  # Jan..Sep
    for mi, d in enumerate(month_ends):
        for region_id, code, _n, _sr, scale in STATES:
            for pid, _pn, line in LOAN_PRODUCTS:
                for sid, sname, sw in SEGMENTS:
                    if line == "commercial" and sname != "small_business":
                        continue
                    outstanding = (Decimal(250_000_000) * scale * sw).quantize(CENT)
                    base_rate = Decimal("0.021") if line == "consumer" else Decimal("0.015")
                    trend = Decimal("0.0012") * mi if code == "CA" else Decimal("0.0002") * mi
                    if code == "CA" and pid == 4:
                        trend += Decimal("0.0010") * mi  # auto loans drive the CA increase
                    rate = base_rate + trend + Decimal(rng.randint(-5, 5)) / 10000
                    rows.append((d, region_id, pid, sid, outstanding, (outstanding * rate).quantize(CENT),
                                 int(1200 * float(scale) * float(sw)) + 1))
    return rows


def build_case_rows(rng: random.Random) -> list[tuple]:
    rows = []
    for case_id, (region_id, product_id) in CASES.items():
        for m in (7, 8, 9):
            d = date(2026, m, 5 + rng.randint(0, 20))
            loss = Decimal(rng.randint(2_000, 9_000)).quantize(CENT)
            rows.append((case_id, d, region_id, product_id, 3, rng.randint(1, 3), loss, rng.randint(1, 3)))
    return rows


def build_fraud_rows(rng: random.Random) -> list[tuple]:
    rows = []
    for m in range(1, 10):
        d = date(2026, m, 15)
        for region_id, _c, _n, _sr, scale in STATES:
            for pid, *_ in CARD_PRODUCTS:
                for sid, *_ in SEGMENTS:
                    alerts = int(30 * float(scale)) + rng.randint(0, 5)
                    loss = (Decimal(18_000) * scale * Decimal(rng.randint(80, 120)) / 100).quantize(CENT)
                    rows.append((d, region_id, pid, sid, alerts, loss, alerts))
    return rows


DDL = {
    "dim_region": "region_id INTEGER, state_code VARCHAR, state_name VARCHAR, sales_region VARCHAR",
    "dim_product": "product_id INTEGER, product_name VARCHAR, product_line VARCHAR",
    "dim_segment": "segment_id INTEGER, segment_name VARCHAR",
    "fact_daily_card_revenue": (
        "business_date DATE, region_id INTEGER, product_id INTEGER, segment_id INTEGER, "
        "interest_revenue_usd DECIMAL(18,2), interchange_revenue_usd DECIMAL(18,2), "
        "fee_revenue_usd DECIMAL(18,2), net_revenue_usd DECIMAL(18,2), customer_count INTEGER"
    ),
    "fact_loan_snapshot": (
        "reporting_date DATE, region_id INTEGER, product_id INTEGER, segment_id INTEGER, "
        "outstanding_balance_usd DECIMAL(18,2), delinquent_balance_usd DECIMAL(18,2), loan_count INTEGER"
    ),
    "fact_fraud_alerts": (
        "alert_date DATE, region_id INTEGER, product_id INTEGER, segment_id INTEGER, alert_count INTEGER, "
        "confirmed_loss_usd DECIMAL(18,2), customer_count INTEGER"
    ),
    "fact_fraud_case_alerts": (
        "case_id VARCHAR, alert_date DATE, region_id INTEGER, product_id INTEGER, segment_id INTEGER, "
        "alert_count INTEGER, confirmed_loss_usd DECIMAL(18,2), customer_count INTEGER"
    ),
}
DATE_COL = {"fact_daily_card_revenue": "business_date", "fact_loan_snapshot": "reporting_date",
            "fact_fraud_alerts": "alert_date", "fact_fraud_case_alerts": "alert_date"}
# Investigation cases: few customers each (individual-level data, visible only inside the case).
CASES = {"CASE-1042": (1, 2), "CASE-2077": (2, 1), "CASE-3310": (5, 3)}  # case -> (region_id, product_id)


def _bulk(con: duckdb.DuckDBPyConnection, table: str, rows: list[tuple]) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".csv", newline="", delete=False) as fh:
        csv.writer(fh).writerows(rows)
        name = fh.name
    con.execute(f"COPY {table} FROM '{name}' (HEADER false)")
    Path(name).unlink()


def seed(path: str | Path = ":memory:", seed_value: int = 7) -> duckdb.DuckDBPyConnection:
    rng = random.Random(seed_value)
    con = duckdb.connect(str(path))
    con.execute("CREATE SCHEMA IF NOT EXISTS staging")
    con.execute("CREATE SCHEMA IF NOT EXISTS meta")
    for t, cols in DDL.items():
        con.execute(f"CREATE OR REPLACE TABLE staging.{t} ({cols})")
    con.executemany("INSERT INTO staging.dim_region VALUES (?, ?, ?, ?)", [s[:4] for s in STATES])
    con.executemany("INSERT INTO staging.dim_product VALUES (?, ?, ?)",
                    [p[:3] for p in CARD_PRODUCTS] + list(LOAN_PRODUCTS))
    con.executemany("INSERT INTO staging.dim_segment VALUES (?, ?)", [s[:2] for s in SEGMENTS])
    _bulk(con, "staging.fact_daily_card_revenue", build_card_rows(rng))
    _bulk(con, "staging.fact_loan_snapshot", build_loan_rows(rng))
    _bulk(con, "staging.fact_fraud_alerts", build_fraud_rows(rng))
    _bulk(con, "staging.fact_fraud_case_alerts", build_case_rows(rng))

    con.execute(
        "CREATE OR REPLACE TABLE meta.snapshots (snapshot_id VARCHAR, watermark DATE, published BOOLEAN, "
        "reconciled BOOLEAN)"
    )
    for sid, watermark in SNAPSHOTS.items():
        publish_snapshot(con, sid, watermark)
    con.execute("DROP SCHEMA staging CASCADE")
    return con


def publish_snapshot(con: duckdb.DuckDBPyConnection, snapshot_id: str, watermark: date) -> None:
    """Atomically publish an immutable versioned schema containing data before `watermark`."""
    schema = f"analytics_{snapshot_id}"
    con.execute("BEGIN")
    con.execute(f"CREATE SCHEMA {schema}")
    for t in DDL:
        if t in DATE_COL:
            con.execute(f"CREATE TABLE {schema}.{t} AS SELECT * FROM staging.{t} WHERE {DATE_COL[t]} < ?",
                        [watermark])
        else:
            con.execute(f"CREATE TABLE {schema}.{t} AS SELECT * FROM staging.{t}")
    con.execute("INSERT INTO meta.snapshots VALUES (?, ?, TRUE, TRUE)", [snapshot_id, watermark])
    con.execute("COMMIT")


def main() -> None:  # pragma: no cover - CLI
    ap = argparse.ArgumentParser(description="Build the synthetic banking warehouse")
    ap.add_argument("--path", default="data/warehouse.duckdb")
    a = ap.parse_args()
    Path(a.path).parent.mkdir(parents=True, exist_ok=True)
    if Path(a.path).exists():
        Path(a.path).unlink()
    con = seed(a.path)
    print(con.execute("SELECT * FROM meta.snapshots").fetchall())


if __name__ == "__main__":  # pragma: no cover
    main()
