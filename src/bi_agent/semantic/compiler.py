"""Deterministic certified-metric compiler (the MetricFlow role in v1.2 §04).

Takes a validated AnalyticalRequest and produces parameterized SQL against the
pinned, immutable snapshot schema. The LLM never writes the financial formula on
this path. A `MetricFlowCompiler` adapter with the same interface can replace this
class when a dbt project is available; the gateway validates either output the same way.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from bi_agent.contracts import AnalyticalRequest, FilterOp, ProposalRejected
from bi_agent.semantic.registry import DATE_COLUMN, DIMENSIONS, POPULATION_COLUMN, Metric, metric

MIN_GROUP = 10  # mirrors privacy.disclosure.MIN_GROUP (kept here to avoid an import cycle)

GRANULARITY = {"day": "day", "month": "month", "quarter": "quarter", "year": "year"}


def snapshot_schema(snapshot_id: str) -> str:
    if not snapshot_id.replace("_", "").isalnum():
        raise ProposalRejected("invalid snapshot id")
    return f"analytics_{snapshot_id}"


@dataclass
class CompiledQuery:
    sql: str
    params: dict[str, object]
    metric_id: str
    metric_version: str
    output_columns: list[str]
    disclosure_column: str | None
    source: str = "certified"
    notes: list[str] = field(default_factory=list)


def _range(req: AnalyticalRequest) -> tuple[date, date]:
    start, end = req.start, req.end_exclusive
    if req.comparison:
        start = min(start, req.comparison.start)
        end = max(end, req.comparison.end_exclusive)
    return start, end


def compile_request(req: AnalyticalRequest) -> CompiledQuery:
    m: Metric = metric(req.metric_id)
    if m.version != req.metric_version:
        raise ProposalRejected(f"metric {m.metric_id} is at {m.version}, request pinned {req.metric_version}")
    for d in req.dimensions:
        if d not in m.allowed_dimensions:
            raise ProposalRejected(f"{d} is not a certified dimension of {m.metric_id}")
    for f in req.filters:
        if f.dimension not in m.allowed_dimensions:
            raise ProposalRejected(f"cannot filter {m.metric_id} by {f.dimension}")

    schema = snapshot_schema(req.snapshot_id)
    gran = GRANULARITY[req.time_granularity]
    params: dict[str, object] = {}
    joins: dict[str, str] = {}

    def dim_expr(name: str) -> str:
        d = DIMENSIONS[name]
        if d.join_key is None:
            return f"f.{d.column}"
        alias = {"dim_region": "r", "dim_product": "p", "dim_segment": "s"}[d.table]
        joins[d.table] = f"JOIN {schema}.{d.table} AS {alias} ON f.{d.join_key} = {alias}.{d.join_key}"
        return f"{alias}.{d.column}"

    select = [f"DATE_TRUNC('{gran}', f.{m.date_column}) AS period_start"]
    group = ["1"]
    out_cols = ["period_start"]
    for i, d in enumerate(req.dimensions, start=2):
        select.append(f"{dim_expr(d)} AS {d}")
        group.append(str(i))
        out_cols.append(d)

    if m.kind == "sum":
        select.append(f"SUM(f.{m.numerator}) AS value")
    elif m.kind == "ratio_semi_additive":
        select.append(
            f"CAST(SUM(f.{m.numerator}) AS DOUBLE) / NULLIF(SUM(f.{m.denominator}), 0) AS value"
        )
    else:  # pragma: no cover - registry guarantees kinds
        raise ProposalRejected(f"unsupported metric kind {m.kind}")
    out_cols.append("value")

    disclosure = None
    if m.fact_table in POPULATION_COLUMN:
        disclosure = "_population"
        select.append(f"MAX(f.{POPULATION_COLUMN[m.fact_table]}) AS _population")

    start, end = _range(req)
    params["start_date"] = start
    params["end_date"] = end
    where = [f"f.{m.date_column} >= $start_date", f"f.{m.date_column} < $end_date"]

    for fi, f in enumerate(req.filters):
        names = []
        for vi, v in enumerate(f.values):
            key = f"f{fi}_{vi}"
            params[key] = v
            names.append(f"${key}")
        op = "IN" if f.op == FilterOp.IN else "NOT IN"
        where.append(f"{dim_expr(f.dimension)} {op} ({', '.join(names)})")

    if m.kind == "ratio_semi_additive" and m.snapshot_column:
        where.append(
            f"f.{m.snapshot_column} IN (SELECT MAX(x.{m.snapshot_column}) FROM {schema}.{m.fact_table} AS x "
            f"WHERE x.{m.snapshot_column} >= $start_date AND x.{m.snapshot_column} < $end_date "
            f"GROUP BY DATE_TRUNC('{gran}', x.{m.snapshot_column}))"
        )

    sql = (
        "SELECT " + ", ".join(select)
        + f" FROM {schema}.{m.fact_table} AS f "
        + " ".join(joins[t] for t in sorted(joins))
        + " WHERE " + " AND ".join(where)
        + " GROUP BY " + ", ".join(group)
    )
    if req.ranking:
        # v1.2.3: rank only groups that may be disclosed. Ranking before suppression would reveal
        # where a hidden small group sits in the order even though its value is blanked.
        if disclosure:
            sql += f" HAVING MAX(f.{POPULATION_COLUMN[m.fact_table]}) >= {MIN_GROUP}"
        sql += f" ORDER BY value {req.ranking.order.upper()} LIMIT {int(req.ranking.limit)}"
    else:
        sql += " ORDER BY " + ", ".join(group)
    return CompiledQuery(sql=sql, params=params, metric_id=m.metric_id, metric_version=m.version,
                         output_columns=out_cols, disclosure_column=disclosure)


# ---------------------------------------------------------------------------------------------
# Privacy probe (v1.2.3): population of the DIFFERENCE between the new request and earlier ones.
_ALIAS = {"dim_region": "r", "dim_product": "p", "dim_segment": "s"}


def _predicate(r: AnalyticalRequest, tag: str, date_col: str, params: dict, dim_expr) -> str:
    start, end = _range(r)
    params[f"{tag}_s"], params[f"{tag}_e"] = start, end
    parts = [f"f.{date_col} >= ${tag}_s", f"f.{date_col} < ${tag}_e"]
    for fi, f in enumerate(r.filters):
        names = []
        for vi, v in enumerate(f.values):
            params[f"{tag}_{fi}_{vi}"] = v
            names.append(f"${tag}_{fi}_{vi}")
        parts.append(f"{dim_expr(f.dimension)} {'IN' if f.op == FilterOp.IN else 'NOT IN'} ({', '.join(names)})")
    return "(" + " AND ".join(parts) + ")"


def region_population_sql(req: AnalyticalRequest, fact_table: str,
                          prior: list[AnalyticalRequest]) -> tuple[str, dict]:
    """One statement: for each earlier request H, the smallest group population (at the new
    request's grouping) of the regions H minus R and R minus H. A small non-empty region means the
    two answers could be subtracted to reveal a group under the minimum size. This covers changes
    to several dimensions at once, IN/NOT IN mixes, nested or overlapping periods and different
    metrics on the same fact table - every pairwise difference, not one hand-written case.

    Executor-internal and trusted: it uses UNION ALL, which the model-facing validator forbids.
    """
    schema = snapshot_schema(req.snapshot_id)
    pop, date_col = POPULATION_COLUMN[fact_table], DATE_COLUMN[fact_table]
    joins: dict[str, str] = {}

    def dim_expr(name: str) -> str:
        d = DIMENSIONS[name]
        if d.join_key is None:
            return f"f.{d.column}"
        a = _ALIAS[d.table]
        joins[d.table] = f"JOIN {schema}.{d.table} AS {a} ON f.{d.join_key} = {a}.{d.join_key}"
        return f"{a}.{d.column}"

    params: dict[str, object] = {}
    group = [dim_expr(d) for d in req.dimensions]
    r_pred = _predicate(req, "r", date_col, params, dim_expr)
    branches = []
    for i, h in enumerate(prior):
        h_pred = _predicate(h, f"h{i}", date_col, params, dim_expr)
        for inc, exc in ((h_pred, r_pred), (r_pred, h_pred)):
            branches.append((i, inc, exc))
    group_sql = (" GROUP BY " + ", ".join(group)) if group else ""
    join_sql = " ".join(joins[t] for t in sorted(joins))
    parts = [f"SELECT {i} AS k, MAX(f.{pop}) AS p FROM {schema}.{fact_table} AS f {join_sql} "
             f"WHERE {inc} AND NOT {exc}{group_sql}" for i, inc, exc in branches]
    sql = "SELECT k, MIN(p) AS p FROM (" + " UNION ALL ".join(parts) + ") AS u WHERE p IS NOT NULL GROUP BY k"
    return sql, params
