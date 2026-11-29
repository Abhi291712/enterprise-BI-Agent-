"""SQL gateway: structural validation with a POSITIVE allowlist (v1.2 §07).

The validator never trusts that SQL is safe because it parses or runs. It accepts
exactly one read-only SELECT over approved tables, columns, functions and join paths
in the pinned snapshot schema, with values bound as parameters. Anything outside the
allowlist is rejected, including session/role manipulation such as SET_CONFIG, which
parses as an unknown (anonymous) function and is therefore not on the list.

Findings are classified as *repairable* (the SQL-repair loop may retry, at most twice)
or *forbidden* (reject immediately; never repaired to evade policy).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from bi_agent.semantic.registry import APPROVED_JOINS, TABLE_COLUMNS

ALLOWED_FUNCS: tuple[type[exp.Expression], ...] = (
    exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max, exp.Cast, exp.TryCast, exp.Nullif, exp.Coalesce,
    exp.Case, exp.If, exp.DateTrunc, exp.TimestampTrunc, exp.Round, exp.Abs, exp.Div, exp.Extract,
)
FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command, exp.Set,
    exp.Copy, exp.Merge, exp.TruncateTable, exp.Grant, exp.Transaction, exp.Commit, exp.Rollback,
    exp.Union, exp.Except, exp.Intersect, exp.Use, exp.Pragma,
)
MAX_JOINS = 4


@dataclass
class Finding:
    code: str
    message: str
    forbidden: bool


@dataclass
class ValidationResult:
    ok: bool
    findings: list[Finding] = field(default_factory=list)
    tree: exp.Expression | None = None

    @property
    def forbidden(self) -> bool:
        return any(f.forbidden for f in self.findings)

    def feedback(self) -> str:
        """Sanitized feedback for the repair prompt: codes and object names only, no data."""
        return "; ".join(f"{f.code}: {f.message}" for f in self.findings)


def validate(sql: str, snapshot_schema: str, dialect: str = "duckdb") -> ValidationResult:
    findings: list[Finding] = []

    def bad(code: str, msg: str, forbidden: bool) -> None:
        findings.append(Finding(code, msg, forbidden))

    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except sqlglot.errors.ParseError as e:
        return ValidationResult(False, [Finding("syntax", str(e).splitlines()[0][:200], False)])

    if len(statements) != 1:
        bad("multi_statement", "exactly one statement is allowed", True)
        return ValidationResult(False, findings)
    tree = statements[0]
    if not isinstance(tree, exp.Select):
        bad("not_select", f"only SELECT is allowed, got {type(tree).__name__}", True)
        return ValidationResult(False, findings, tree)

    for node in tree.walk():
        if isinstance(node, FORBIDDEN_NODES):
            bad("forbidden_construct", type(node).__name__, True)
        elif isinstance(node, exp.Anonymous):
            bad("function_not_allowed", f"{node.name}() is not an approved function", True)
        elif isinstance(node, exp.Func) and not isinstance(node, ALLOWED_FUNCS + (exp.Connector,)):
            bad("function_not_allowed", f"{type(node).__name__} is not an approved function", True)
        elif isinstance(node, exp.Literal) and node.is_string and node.parent is not None \
                and not isinstance(node.parent, (exp.DateTrunc, exp.TimestampTrunc, exp.Extract, exp.Cast)):
            # String literals are only legal as date-part arguments; user values must be bound.
            if not isinstance(node.parent, exp.Var):
                bad("unbound_literal", "string values must be passed as bound parameters", False)
        elif isinstance(node, exp.Star):
            bad("star_select", "SELECT * is not allowed; name the columns", False)

    cte_names = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    aliases: dict[str, str] = {}
    for t in tree.find_all(exp.Table):
        if t.name in cte_names and not t.db:
            continue
        if t.db != snapshot_schema:
            bad("schema_not_allowed", f"{t.db or '<none>'}.{t.name} is outside the pinned snapshot", True)
            continue
        if t.name not in TABLE_COLUMNS:
            bad("table_not_allowed", f"{t.name} is not a governed table", False)
            continue
        aliases[t.alias_or_name] = t.name

    known_cols = {c for cols in TABLE_COLUMNS.values() for c in cols}
    output_aliases = {a.alias for a in tree.find_all(exp.Alias)}
    for col in tree.find_all(exp.Column):
        tbl = col.table
        if tbl:
            real = aliases.get(tbl)
            if real is None:
                if tbl not in cte_names:
                    bad("unknown_alias", f"{tbl}.{col.name} references an unknown table", False)
                continue
            if col.name not in TABLE_COLUMNS[real]:
                bad("unknown_column", f"{real}.{col.name} does not exist", False)
        elif col.name not in known_cols and col.name not in output_aliases:
            bad("unknown_column", f"{col.name} does not exist", False)

    joins = list(tree.find_all(exp.Join))
    if len(joins) > MAX_JOINS:
        bad("too_many_joins", f"{len(joins)} joins exceeds {MAX_JOINS}", False)
    for j in joins:
        on = j.args.get("on")
        if on is None:
            bad("cartesian_join", "every join needs an approved ON condition", False)
            continue
        if not isinstance(on, exp.EQ) or not all(isinstance(s, exp.Column) for s in (on.left, on.right)):
            bad("join_not_approved", "joins must be a single equality on approved keys", False)
            continue
        left = aliases.get(on.left.table)
        right = aliases.get(on.right.table)
        if left is None or right is None:
            bad("join_not_approved", "join references an unknown table", False)
            continue
        key_ok = on.left.name == on.right.name and (
            APPROVED_JOINS.get((left, right)) == on.left.name or APPROVED_JOINS.get((right, left)) == on.left.name
        )
        if not key_ok:
            bad("join_not_approved", f"{left}.{on.left.name} = {right}.{on.right.name} is not an approved path",
                False)

    if tree.find(exp.Select, bfs=False) is not tree:  # pragma: no cover - defensive
        pass
    return ValidationResult(not findings, findings, tree)


def rewrite_to_rls_views(tree: exp.Expression, snapshot_schema: str) -> str:
    """Point every governed table at its per-principal row-level-security view.

    Emulates Redshift RLS for the local warehouse: whatever filters the SQL omits, the
    principal can only see rows the policy view exposes.
    """

    def swap(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Table) and node.db == snapshot_schema:
            new = exp.to_table(f"rls_{node.name}")
            if node.alias:
                new.set("alias", exp.TableAlias(this=exp.to_identifier(node.alias)))
            return new
        return node

    return tree.transform(swap).sql(dialect="duckdb")
