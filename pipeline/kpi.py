"""Daily KPI digest with a simple anomaly flag.

For the last complete day in the marts, each KPI is compared with the mean and standard
deviation of the 28 days before it. A |z| above 3 is flagged. The digest is
stored in ops.kpi_digest and returned as a short text for chat.
"""

from datetime import date
import statistics

from pipeline import ops

WINDOW_DAYS = 28
Z_THRESHOLD = 3.0

# metric -> (label, format, SQL returning (day, value) for every day)
METRICS = {
    "gross_revenue_usd": (
        "Gross revenue",
        "${:,.0f}",
        "select date_day, gross_revenue_usd from {platinum}.mart_finance_daily",
    ),
    "net_revenue_usd": (
        "Net revenue",
        "${:,.0f}",
        "select date_day, net_revenue_usd from {platinum}.mart_finance_daily",
    ),
    "orders": (
        "Orders",
        "{:,.0f}",
        "select date_day, orders from {platinum}.mart_finance_daily",
    ),
    "refund_amount_usd": (
        "Refunds",
        "${:,.0f}",
        "select date_day, refund_amount_usd from {platinum}.mart_finance_daily",
    ),
    "sessions": (
        "Sessions",
        "{:,.0f}",
        """select session_date, sum(sessions) from {platinum}.mart_marketing_daily
           group by 1""",
    ),
    "session_conversion_rate": (
        "Conversion rate",
        "{:.2%}",
        """select session_date, sum(converted_sessions)::numeric / nullif(sum(sessions), 0)
           from {platinum}.mart_marketing_daily group by 1""",
    ),
}


def score(history: list[float], value: float) -> tuple[float | None, float | None]:
    """Baseline mean and z-score of `value` against `history`."""
    if len(history) < 2:
        return None, None
    mean = statistics.fmean(history)
    spread = statistics.stdev(history)
    if spread == 0:
        return mean, 0.0 if value == mean else None
    return mean, (value - mean) / spread


def series(conn, sql: str, as_of: date) -> tuple[float | None, list[float]]:
    rows = conn.execute(
        f"""with s(day, value) as ({sql})
            select day, value from s
            where day between %s::date - {WINDOW_DAYS} and %s::date order by day""",
        (as_of, as_of),
    ).fetchall()
    values = {day: float(value) for day, value in rows if value is not None}
    current = values.pop(as_of, None)
    return current, list(values.values())


def build(conn) -> tuple[date, list[dict]]:
    platinum = ops.schema("platinum")
    # The newest session day is still filling up when the 01:00 extraction runs,
    # so the digest reports the day before it: the last complete day.
    (as_of,) = conn.execute(
        f"select max(session_date) - 1 from {platinum}.mart_marketing_daily"
    ).fetchone()
    if as_of is None:
        raise ValueError("mart_marketing_daily is empty; nothing to digest")
    results = []
    for metric, (label, fmt, sql) in METRICS.items():
        value, history = series(conn, sql.format(platinum=platinum), as_of)
        baseline, z = (None, None) if value is None else score(history, value)
        results.append(
            {
                "metric": metric,
                "label": label,
                "format": fmt,
                "value": value,
                "baseline": baseline,
                "zscore": z,
                "is_anomaly": z is not None and abs(z) > Z_THRESHOLD,
            }
        )
    return as_of, results


def store(conn, as_of: date, results: list[dict]) -> None:
    (captured_at,) = conn.execute("select now()").fetchone()
    for r in results:
        conn.execute(
            """insert into ops.kpi_digest
               (captured_at, as_of, metric, value, baseline, zscore, is_anomaly)
               values (%s, %s, %s, %s, %s, %s, %s)""",
            (
                captured_at,
                as_of,
                r["metric"],
                r["value"],
                r["baseline"],
                r["zscore"],
                r["is_anomaly"],
            ),
        )


def message(as_of: date, results: list[dict]) -> str:
    lines = [f":bar_chart: Web analytics digest for {as_of.isoformat()}"]
    for r in results:
        if r["value"] is None:
            lines.append(f"• {r['label']}: no data")
            continue
        text = f"• {r['label']}: {r['format'].format(r['value'])}"
        if r["baseline"] is not None:
            text += f" (28-day avg {r['format'].format(r['baseline'])})"
        if r["is_anomaly"]:
            text += f" :warning: z={r['zscore']:+.1f}"
        lines.append(text)
    return "\n".join(lines)
