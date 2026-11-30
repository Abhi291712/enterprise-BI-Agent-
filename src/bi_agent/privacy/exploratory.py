"""Disclosure analysis for model-written (exploratory) SQL - v1.2.2.

The executor never trusts anything the model wrote about disclosure: a `_population`
column in generated SQL is rejected outright, and the population used for suppression
comes from a query the EXECUTOR builds from the same FROM / JOIN / WHERE / GROUP BY.

Exploratory SQL is accepted only in a shape whose disclosure safety can be established:

- one governed fact table, joined only to dimension tables on approved keys (validator);
- an aggregate query: GROUP BY over certified dimension columns only, every other output
  an aggregate (SUM / AVG / COUNT and arithmetic over them);
- WHERE is a conjunction of exactly: `<fact date> >= $start_date`, `<fact date> < $end_date`,
  and per-dimension `IN ($p, ...)`, `NOT IN ($p, ...)` or `= $p` predicates;
- no HAVING, subqueries, CTEs, window functions or MIN / MAX (single-entity extremes).

Anything else is refused ("disclosure safety cannot be established"). The accepted shape
maps onto an AnalyticalRequest, so exploratory queries share the SAME differencing history
as certified ones (a certified total minus an exploratory "excluding NV" is caught).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlglot import exp

from bi_agent.contracts import AnalyticalRequest, Filter, FilterOp, Route
from bi_agent.semantic.registry import DATE_COLUMN, DIMENSIONS, METRICS, POPULATION_COLUMN, TABLE_COLUMNS

RESERVED = "_population"
RESERVED_OUTPUT = {RESERVED, "suppressed", "period_start"}
NON_MEASURE = {"case_id", "region_id", "product_id", "segment_id"}
# Measure columns per fact: everything that is not a key or the date column.
MEASURES = {t: frozenset(c for c in cols if c not in NON_MEASURE and c != DATE_COLUMN.get(t))
            for t, cols in TABLE_COLUMNS.items() if t in POPULATION_COLUMN}
ARITH = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Paren, exp.Neg)
CASTABLE = {"DOUBLE", "DECIMAL", "FLOAT", "NUMERIC", "BIGINT"}


def _check_value(e: exp.Expression, fact_alias: str, measures: frozenset[str], inside_agg: bool) -> None:
    """Closed grammar for exploratory measures. Anything not listed is refused, in particular
    CASE / IF / FILTER (conditional aggregation computes a SUBGROUP whose population was never
    checked), DISTINCT, string functions and window functions."""
    if isinstance(e, VALUE_AGGS):
        if inside_agg:
            raise UnsafeQuery("nested aggregates are not allowed")
        arg = e.this
        if isinstance(e, exp.Count) and isinstance(arg, exp.Distinct):
            raise UnsafeQuery("COUNT(DISTINCT ...) is not allowed in exploratory SQL")
        if not (isinstance(arg, exp.Column) and arg.table == fact_alias and arg.name in measures):
            raise UnsafeQuery("aggregates must be applied directly to an approved measure column "
                              "(conditional aggregation is not allowed)")
        return
    if isinstance(e, exp.Literal):
        if e.is_string:
            raise UnsafeQuery("string literals are not allowed in measures")
        return
    if isinstance(e, ARITH):
        for child in e.iter_expressions():
            _check_value(child, fact_alias, measures, inside_agg)
        return
    if isinstance(e, exp.Cast) and e.to.this.name.upper() in CASTABLE:
        _check_value(e.this, fact_alias, measures, inside_agg)
        return
    if isinstance(e, exp.Nullif) and isinstance(e.expression, exp.Literal) and not e.expression.is_string:
        _check_value(e.this, fact_alias, measures, inside_agg)
        return
    raise UnsafeQuery(f"{type(e).__name__} is not allowed in an exploratory measure")
VALUE_AGGS = (exp.Sum, exp.Avg, exp.Count)
# The certified metric whose differencing history an exploratory query over this fact joins.
TABLE_METRIC = {"fact_daily_card_revenue": METRICS["net_card_revenue"],
                "fact_loan_snapshot": METRICS["delinquency_rate"], "fact_fraud_alerts": METRICS["fraud_loss"]}
NOT_EXPLORABLE = {"fact_fraud_case_alerts"}  # case data only through the case-scoped certified metric


class UnsafeQuery(ValueError):
    """Disclosure safety of this exploratory query cannot be established."""


@dataclass
class ExploratoryShape:
    fact_table: str
    group_aliases: list[str]          # output column names of the grouping keys, in order
    value_columns: tuple[str, ...]    # output columns that carry measures (suppressed when small)
    population_sql: str               # executor-built population query (same FROM/WHERE/GROUP BY)
    request: AnalyticalRequest        # canonical form for authorization + differencing history


def _dim_of(col: exp.Column, aliases: dict[str, str]):
    table = aliases.get(col.table)
    for d in DIMENSIONS.values():
        if d.table == table and d.column == col.name:
            return d
    return None


def analyze(tree: exp.Select, snapshot_schema: str, params: dict, snapshot_id: str,
            request_id: str) -> ExploratoryShape:
    for node in tree.walk():
        if isinstance(node, (exp.Subquery, exp.With, exp.CTE, exp.Window, exp.Having)) or (
                isinstance(node, exp.Select) and node is not tree):
            raise UnsafeQuery(f"{type(node).__name__} is not allowed in exploratory SQL")
        if isinstance(node, (exp.Min, exp.Max)):
            raise UnsafeQuery("MIN/MAX can reveal a single entity; use SUM, AVG or COUNT")
        if isinstance(node, exp.Alias) and node.alias.lower() == RESERVED:
            raise UnsafeQuery("the _population column is reserved for the executor")
        if isinstance(node, exp.Identifier) and node.name.lower() == RESERVED:
            raise UnsafeQuery("the _population column is reserved for the executor")
    if tree.args.get("having"):
        raise UnsafeQuery("HAVING is not allowed in exploratory SQL")

    aliases = {t.alias_or_name: t.name for t in tree.find_all(exp.Table)}
    facts = [(a, t) for a, t in aliases.items() if t in POPULATION_COLUMN]
    if len(facts) != 1:
        raise UnsafeQuery("exploratory SQL must read exactly one fact table")
    fact_alias, fact = facts[0]
    if fact in NOT_EXPLORABLE:
        raise UnsafeQuery("investigation case data is only available through the case-scoped metric")
    metric = TABLE_METRIC.get(fact)
    if metric is None:
        raise UnsafeQuery(f"{fact} has no certified disclosure policy")

    # ---- GROUP BY: certified dimension columns only, each also a select output
    selects = list(tree.expressions)
    group = tree.args.get("group")
    if group is None or not group.expressions:
        raise UnsafeQuery("exploratory SQL must aggregate with GROUP BY over certified dimensions")
    out_names = [s.alias_or_name for s in selects]
    if len({n.lower() for n in out_names}) != len(out_names):
        raise UnsafeQuery("output column names must be unique")
    if any(n.lower() in RESERVED_OUTPUT for n in out_names):
        raise UnsafeQuery("output column name is reserved")
    group_idx: list[int] = []
    for g in group.expressions:
        if isinstance(g, exp.Literal) and not g.is_string:
            i = int(g.this) - 1
        elif isinstance(g, exp.Column) and not g.table and g.name in out_names:
            i = out_names.index(g.name)
        else:
            i = next((k for k, s in enumerate(selects) if s.unalias() == g), -1)
        if not 0 <= i < len(selects):
            raise UnsafeQuery("every GROUP BY key must be one of the selected columns")
        group_idx.append(i)
    dims: list[str] = []
    group_exprs: list[exp.Expression] = []
    for i in group_idx:
        e = selects[i].unalias()
        d = _dim_of(e, aliases) if isinstance(e, exp.Column) else None
        if d is None:
            raise UnsafeQuery("GROUP BY keys must be certified dimension columns")
        if d.name not in metric.allowed_dimensions:
            raise UnsafeQuery(f"{d.name} has no disclosure policy for {fact}")
        dims.append(d.name)
        group_exprs.append(e)

    # ---- every non-group output must match the closed aggregate grammar (v1.2.3)
    measures = MEASURES[fact]
    value_cols = []
    for k, s in enumerate(selects):
        if k in group_idx:
            continue
        inner = s.unalias()
        if not inner.find(*VALUE_AGGS):
            raise UnsafeQuery(f"{s.alias_or_name} must be an aggregate")
        _check_value(inner, fact_alias, measures, inside_agg=False)
        value_cols.append(s.alias_or_name)
    if not value_cols:
        raise UnsafeQuery("exploratory SQL must return at least one aggregate")

    # ---- ORDER BY may use grouping keys only: ordering by a measure would reveal the rank of a
    # suppressed group even though its value is blanked
    order = tree.args.get("order")
    for o in (order.expressions if order else []):
        e = o.this
        if isinstance(e, exp.Literal) and not e.is_string:
            ok = int(e.this) - 1 in group_idx
        elif isinstance(e, exp.Column) and not e.table:
            ok = e.name in out_names and out_names.index(e.name) in group_idx
        else:
            ok = any(e == selects[i].unalias() for i in group_idx)
        if not ok:
            raise UnsafeQuery("ORDER BY may only use grouping keys (ranking by a measure can reveal hidden groups)")

    # ---- WHERE: closed predicate shapes only
    where = tree.args.get("where")
    if where is None:
        raise UnsafeQuery("a date range ($start_date / $end_date) is required")
    conj = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
    date_col = DATE_COLUMN[fact]
    have_start = have_end = False
    filters: list[Filter] = []

    def is_fact_date(c: exp.Expression) -> bool:
        return isinstance(c, exp.Column) and c.name == date_col and aliases.get(c.table) == fact

    def param(p: exp.Expression) -> str:
        if not isinstance(p, exp.Placeholder) or p.name not in params:
            raise UnsafeQuery("filter values must be bound parameters")
        return p.name

    def dim_filter(col: exp.Expression, holders: list[exp.Expression], op: FilterOp) -> None:
        d = _dim_of(col, aliases) if isinstance(col, exp.Column) else None
        if d is None:
            raise UnsafeQuery("filters must be on certified dimension columns")
        vals = []
        for h in holders:
            v = params[param(h)]
            if not isinstance(v, str):
                raise UnsafeQuery("dimension filter values must be strings")
            vals.append(v)
        filters.append(Filter(dimension=d.name, op=op, values=tuple(vals)))

    for p in conj:
        p = p.unnest()
        if isinstance(p, exp.GTE) and is_fact_date(p.this) and param(p.expression) == "start_date":
            have_start = True
        elif isinstance(p, exp.LT) and is_fact_date(p.this) and param(p.expression) == "end_date":
            have_end = True
        elif isinstance(p, exp.In) and not p.args.get("query"):
            dim_filter(p.this, p.expressions, FilterOp.IN)
        elif isinstance(p, exp.Not) and isinstance(p.this.unnest(), exp.In):
            inner = p.this.unnest()
            dim_filter(inner.this, inner.expressions, FilterOp.NOT_IN)
        elif isinstance(p, exp.EQ):
            dim_filter(p.this, [p.expression], FilterOp.IN)
        else:
            raise UnsafeQuery(f"predicate '{p.sql()[:60]}' is not an allowed filter shape")
    if not (have_start and have_end):
        raise UnsafeQuery("a date range ($start_date / $end_date) on the fact date is required")
    start, end = params["start_date"], params["end_date"]
    if not (isinstance(start, date) and isinstance(end, date)):
        raise UnsafeQuery("start_date / end_date must be dates")

    try:
        req = AnalyticalRequest(
            request_id=request_id, domain=metric.domain, metric_id=metric.metric_id,
            metric_version=metric.version, dimensions=tuple(dims), filters=tuple(filters),
            start=start, end_exclusive=end, snapshot_id=snapshot_id, route=Route.EXPLORATORY)
    except ValueError as e:
        raise UnsafeQuery(f"query does not map to a governed request: {e}") from None

    # ---- the executor's own population query: same FROM / JOIN / WHERE / GROUP BY
    pop = tree.copy()
    group_aliases = [out_names[i] for i in group_idx]
    pop.set("expressions", [e.copy().as_(a) for e, a in zip(group_exprs, group_aliases, strict=True)]
            + [exp.Max(this=exp.column(POPULATION_COLUMN[fact], table=fact_alias)).as_(RESERVED)])
    pop.set("group", exp.Group(expressions=[e.copy() for e in group_exprs]))
    for k in ("order", "limit", "offset", "distinct"):
        pop.set(k, None)
    return ExploratoryShape(fact, group_aliases, tuple(value_cols), pop.sql(dialect="duckdb"), req)
