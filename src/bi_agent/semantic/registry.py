"""Certified metric and dimension registry.

In production this is generated from the dbt / MetricFlow semantic models
(self-hosted MetricFlow >= 0.209.0, Apache 2.0). Here it is the same contract in
code so the compiler, validator, retriever and evaluator share one source of truth.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Dimension:
    name: str
    table: str          # dimension table (or fact table for degenerate dims)
    column: str
    join_key: str | None  # fact column joined to table.<join_key>; None = column lives on the fact
    description: str
    synonyms: tuple[str, ...] = ()
    sensitive: bool = False


@dataclass(frozen=True)
class Metric:
    metric_id: str
    version: str
    domain: str
    description: str
    fact_table: str
    kind: str  # "sum" | "ratio_semi_additive"
    numerator: str
    denominator: str | None = None
    snapshot_column: str | None = None  # semi-additive metrics: take the last snapshot in period
    allowed_dimensions: tuple[str, ...] = ()
    date_column: str = "business_date"
    synonyms: tuple[str, ...] = ()
    components: tuple[str, ...] = ()   # metrics whose sum equals this one (for decomposition)
    restricted_roles: tuple[str, ...] = ()  # roles required in addition to normal scope
    unit: str = "USD"
    requires_case: bool = False  # case-scoped investigation metric: data limited to ONE assigned case


DIMENSIONS: dict[str, Dimension] = {
    d.name: d
    for d in [
        Dimension("state_code", "dim_region", "state_code", "region_id",
                  "US state of the booking branch (two-letter code)", ("state", "states")),
        Dimension("sales_region", "dim_region", "sales_region", "region_id",
                  "Bank sales region (West, Central, East)", ("region", "regions", "sales region")),
        Dimension("product", "dim_product", "product_name", "product_id",
                  "Banking product", ("product", "products", "card type")),
        Dimension("product_line", "dim_product", "product_line", "product_id",
                  "Product line: consumer or commercial", ("line", "commercial", "consumer")),
        Dimension("customer_segment", "dim_segment", "segment_name", "segment_id",
                  "Customer segment (mass, affluent, premium, small_business)",
                  ("segment", "segments", "customer segment")),
    ]
}


METRICS: dict[str, Metric] = {
    m.metric_id: m
    for m in [
        Metric(
            "net_card_revenue", "v3", "card_banking",
            "Recognized card interest, interchange and fee revenue, net of adjustments",
            "fact_daily_card_revenue", "sum", "net_revenue_usd",
            allowed_dimensions=("state_code", "sales_region", "product", "customer_segment"),
            synonyms=("card revenue", "credit card revenue", "net card revenue"),
            components=("card_interest_revenue", "card_interchange_revenue", "card_fee_revenue"),
        ),
        Metric(
            "card_interest_revenue", "v2", "card_banking", "Recognized card interest revenue",
            "fact_daily_card_revenue", "sum", "interest_revenue_usd",
            allowed_dimensions=("state_code", "sales_region", "product", "customer_segment"),
            synonyms=("interest revenue",),
        ),
        Metric(
            "card_interchange_revenue", "v2", "card_banking", "Recognized card interchange revenue",
            "fact_daily_card_revenue", "sum", "interchange_revenue_usd",
            allowed_dimensions=("state_code", "sales_region", "product", "customer_segment"),
            synonyms=("interchange", "interchange revenue"),
        ),
        Metric(
            "card_fee_revenue", "v2", "card_banking", "Recognized card fee revenue",
            "fact_daily_card_revenue", "sum", "fee_revenue_usd",
            allowed_dimensions=("state_code", "sales_region", "product", "customer_segment"),
            synonyms=("fee revenue", "fees"),
        ),
        Metric(
            "delinquency_rate", "v4", "lending",
            "Balance 30+ days past due divided by outstanding balance, at the last reporting date",
            "fact_loan_snapshot", "ratio_semi_additive", "delinquent_balance_usd", "outstanding_balance_usd",
            snapshot_column="reporting_date", date_column="reporting_date",
            allowed_dimensions=("state_code", "sales_region", "product", "product_line", "customer_segment"),
            synonyms=("delinquency", "delinquency rate", "dpd rate"), unit="ratio",
        ),
        Metric(
            "fraud_loss", "v1", "fraud", "Confirmed fraud losses, net of recoveries",
            "fact_fraud_alerts", "sum", "confirmed_loss_usd", date_column="alert_date",
            allowed_dimensions=("state_code", "sales_region", "product"),
            synonyms=("fraud loss", "fraud losses", "fraud exposure"),
            restricted_roles=("fraud_analyst", "risk_manager", "cfo"),
        ),
        Metric(
            "case_fraud_loss", "v1", "fraud",
            "Confirmed losses on alerts linked to one fraud investigation case",
            "fact_fraud_case_alerts", "sum", "confirmed_loss_usd", date_column="alert_date",
            allowed_dimensions=("state_code", "product"), synonyms=("case losses", "case fraud loss"),
            restricted_roles=("fraud_analyst",), requires_case=True,
        ),
    ]
}

# Approved join graph: (fact, dimension table) -> key. Anything else is rejected by the validator.
APPROVED_JOINS: dict[tuple[str, str], str] = {
    (fact, d.table): d.join_key
    for fact in {m.fact_table for m in METRICS.values()}
    for d in DIMENSIONS.values()
    if d.join_key
}

FACT_COLUMNS: dict[str, tuple[str, ...]] = {
    "fact_daily_card_revenue": (
        "business_date", "region_id", "product_id", "segment_id", "interest_revenue_usd",
        "interchange_revenue_usd", "fee_revenue_usd", "net_revenue_usd", "customer_count",
    ),
    "fact_loan_snapshot": (
        "reporting_date", "region_id", "product_id", "segment_id", "outstanding_balance_usd",
        "delinquent_balance_usd", "loan_count",
    ),
    "fact_fraud_alerts": (
        "alert_date", "region_id", "product_id", "segment_id", "alert_count", "confirmed_loss_usd",
        "customer_count",
    ),
    "fact_fraud_case_alerts": (
        "case_id", "alert_date", "region_id", "product_id", "segment_id", "alert_count", "confirmed_loss_usd",
        "customer_count",
    ),
}
# Column that carries the population (distinct customers / loans) used by disclosure control.
POPULATION_COLUMN = {"fact_daily_card_revenue": "customer_count", "fact_loan_snapshot": "loan_count",
                     "fact_fraud_alerts": "customer_count", "fact_fraud_case_alerts": "customer_count"}
DATE_COLUMN = {"fact_daily_card_revenue": "business_date", "fact_loan_snapshot": "reporting_date",
               "fact_fraud_alerts": "alert_date", "fact_fraud_case_alerts": "alert_date"}
DIM_COLUMNS: dict[str, tuple[str, ...]] = {
    "dim_region": ("region_id", "state_code", "state_name", "sales_region"),
    "dim_product": ("product_id", "product_name", "product_line"),
    "dim_segment": ("segment_id", "segment_name"),
}
TABLE_COLUMNS: dict[str, tuple[str, ...]] = {**FACT_COLUMNS, **DIM_COLUMNS}


@dataclass
class DomainPolicy:
    domain: str
    snapshot_prefix: str  # current published snapshot is resolved per domain
    restricted: bool = False
    notes: list[str] = field(default_factory=list)


DOMAINS = {
    "card_banking": DomainPolicy("card_banking", "v"),
    "lending": DomainPolicy("lending", "v"),
    "fraud": DomainPolicy("fraud", "v", restricted=True),
}


def metric(metric_id: str) -> Metric:
    try:
        return METRICS[metric_id]
    except KeyError as e:
        raise KeyError(f"unknown metric {metric_id!r}") from e
