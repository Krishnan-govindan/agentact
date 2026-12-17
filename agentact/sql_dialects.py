"""Postgres-style SQL -> the connected database's dialect, with the time functions fixed.

The semantic layer writes every order and chart once, in Postgres SQL
(`date_trunc('hour', now()) - INTERVAL '2 hours'`), and sqlglot translates it.
sqlglot gets most dialects right but not the time arithmetic of a few, so those
nodes are rewritten first:

- SQLite:      no date_trunc  -> DATETIME(STRFTIME(...)) / DATE(x, modifiers)
- SQL Server:  no INTERVAL    -> DATEADD(unit, -n, x); DATETRUNC needs 2022, so DATEADD/DATEDIFF
- Oracle:      INTERVAL '720' HOUR overflows its 2-digit precision -> NUMTODSINTERVAL; TRUNC(x, fmt)
- MySQL:       sqlglot's date_trunc emulation leans on year 0 -> DATE_FORMAT / DATE
- BigQuery:    integer intervals (INTERVAL 2 HOUR); ISOWEEK (its WEEK starts on Sunday)
- Every dialect, Postgres included: a / b divides as doubles (integer division made CTR 0)

"Now" is UTC wherever the database lets us say so.

A replayed connection (see replay.py) doesn't use the database clock at all: its "now" is a
fixed UTC hour worked out in Python and written `agentact_at('2026-11-20 13:00:00')`. Each
dialect gets the text literal it compares exactly with any time column, so a session time
zone that isn't UTC can't move the window:

- Postgres, Redshift, DuckDB: '...+00'. An untyped literal takes the column's type; a column
  without a time zone ignores the offset, a column with one uses it.
- Snowflake, BigQuery (and Spanner, which uses it): '...+00:00'. Snowflake and Spanner would
  otherwise read the text in America/Los_Angeles.
- Oracle: TO_TIMESTAMP with an explicit format (a bare string depends on NLS settings).
- SQL Server: 'YYYY-MM-DDTHH:MM:SS', the one text form DATETIME reads the same in every language.
- SQLite, MySQL, MariaDB, ClickHouse: the plain text. SQLite compares it as text, so the data
  must be stored as 'YYYY-MM-DD HH:MM:SS' (what `cli load-public` writes).
"""
from __future__ import annotations

import logging
from datetime import datetime

import sqlglot
from sqlglot import exp

# sqlglot warns on every query whose ORDER BY position cannot carry NULLS LAST; the order of
# NULLs is cosmetic here, and the warning would flood the logs on every tick
logging.getLogger("sqlglot").setLevel(logging.ERROR)

_UNITS = {"MINUTE": "MINUTE", "MINUTES": "MINUTE", "HOUR": "HOUR", "HOURS": "HOUR", "DAY": "DAY",
          "DAYS": "DAY", "WEEK": "WEEK", "WEEKS": "WEEK", "MONTH": "MONTH", "MONTHS": "MONTH",
          "YEAR": "YEAR", "YEARS": "YEAR"}


def _fn(name: str, *args) -> exp.Expression:
    """A function written exactly as named (sqlglot will not reinterpret it)."""
    return exp.Anonymous(this=name, expressions=[a if isinstance(a, exp.Expression) else exp.Literal.string(a)
                                                 for a in args])


def _unit(node) -> str | None:
    u = node.args.get("unit")
    return _UNITS.get((u.name if u is not None else "").upper())


def _interval(node: exp.Interval) -> tuple[int, str] | None:
    """INTERVAL '2 hours' parses as ('2', HOURS); returns (2, 'HOUR')."""
    unit = _unit(node)
    try:
        n = int(float(node.this.name))
    except (AttributeError, ValueError):
        return None
    return (n, unit) if unit else None


def _sqlite_trunc(unit: str, x: exp.Expression):
    if unit == "HOUR":
        return _fn("DATETIME", _fn("STRFTIME", "%Y-%m-%d %H:00:00", x))
    if unit == "MINUTE":
        return _fn("DATETIME", _fn("STRFTIME", "%Y-%m-%d %H:%M:00", x))
    mods = {"DAY": [], "WEEK": ["-6 days", "weekday 1"], "MONTH": ["start of month"], "YEAR": ["start of year"]}
    return _fn("DATETIME", _fn("DATE", x, *mods[unit])) if unit in mods else None


def _tsql_trunc(unit: str, x: exp.Expression):
    day = exp.cast(exp.cast(x.copy(), "DATE"), "DATETIME2", dialect="tsql")
    if unit in ("MINUTE", "HOUR"):
        return _fn("DATEADD", exp.var(unit), _fn("DATEDIFF", exp.var(unit), exp.Literal.number(0), x),
                   exp.Literal.number(0))
    if unit == "DAY":
        return day
    if unit == "WEEK":  # Monday, whatever @@DATEFIRST says
        back = exp.Neg(this=exp.Paren(this=exp.Mod(
            this=exp.Paren(this=exp.Sub(this=exp.Add(this=_fn("DATEPART", exp.var("WEEKDAY"), x.copy()),
                                                     expression=exp.var("@@DATEFIRST")),
                                        expression=exp.Literal.number(2))),
            expression=exp.Literal.number(7))))
        return _fn("DATEADD", exp.var("DAY"), back, day)
    if unit == "MONTH":
        return exp.cast(_fn("DATEFROMPARTS", _fn("YEAR", x), _fn("MONTH", x.copy()), exp.Literal.number(1)),
                        "DATETIME2", dialect="tsql")
    if unit == "YEAR":
        return exp.cast(_fn("DATEFROMPARTS", _fn("YEAR", x), exp.Literal.number(1), exp.Literal.number(1)),
                        "DATETIME2", dialect="tsql")
    return None


def _oracle_trunc(unit: str, x: exp.Expression):
    fmt = {"MINUTE": "MI", "HOUR": "HH24", "DAY": "DD", "WEEK": "IW", "MONTH": "MM", "YEAR": "YYYY"}.get(unit)
    return _fn("TRUNC", x, fmt) if fmt else None


def _mysql_trunc(unit: str, x: exp.Expression):
    if unit in ("MINUTE", "HOUR"):
        fmt = "%Y-%m-%d %H:%i:00" if unit == "MINUTE" else "%Y-%m-%d %H:00:00"
        return _fn("TIMESTAMP", _fn("DATE_FORMAT", x, fmt))
    if unit == "DAY":
        return _fn("TIMESTAMP", _fn("DATE", x))
    if unit == "WEEK":
        return _fn("TIMESTAMP", _fn("DATE_SUB", _fn("DATE", x),
                                    exp.Interval(this=_fn("WEEKDAY", x.copy()), unit=exp.var("DAY"))))
    if unit == "MONTH":
        return _fn("TIMESTAMP", _fn("DATE_FORMAT", x, "%Y-%m-01"))
    if unit == "YEAR":
        return _fn("TIMESTAMP", _fn("DATE_FORMAT", x, "%Y-01-01"))
    return None


def _bigquery_trunc(unit: str, x: exp.Expression):
    # BigQuery's WEEK starts on Sunday; Postgres (and every other dialect here) on Monday
    return _fn("TIMESTAMP_TRUNC", x, exp.var("ISOWEEK")) if unit == "WEEK" else None


def _clickhouse_trunc(unit: str, x: exp.Expression):
    # dateTrunc returns a Date for week, month and year; keep every bucket a DateTime
    return _fn("toDateTime", _fn("dateTrunc", unit.lower(), x)) if unit in ("WEEK", "MONTH", "YEAR") else None


_TRUNC = {"clickhouse": _clickhouse_trunc, "sqlite": _sqlite_trunc, "tsql": _tsql_trunc, "oracle": _oracle_trunc, "mysql": _mysql_trunc,
          "bigquery": _bigquery_trunc}
_NOW = {"tsql": lambda: _fn("SYSUTCDATETIME"), "oracle": lambda: _fn("SYS_EXTRACT_UTC", exp.var("SYSTIMESTAMP")),
        "mysql": lambda: _fn("UTC_TIMESTAMP")}


def _shift(dialect: str, x: exp.Expression, n: int, unit: str):
    """x + n units (n may be negative), or None to keep sqlglot's own rendering."""
    if dialect == "tsql":
        return _fn("DATEADD", exp.var(unit), exp.Literal.number(n), x)
    if dialect == "oracle":
        fn = "NUMTOYMINTERVAL" if unit in ("MONTH", "YEAR") else "NUMTODSINTERVAL"
        return exp.Add(this=x, expression=_fn(fn, exp.Literal.number(n), unit))
    if dialect == "bigquery":
        iv = exp.Interval(this=exp.Literal.number(abs(n)), unit=exp.var(unit))
        return exp.Sub(this=x, expression=iv) if n < 0 else exp.Add(this=x, expression=iv)
    return None


def _float_division(tree: exp.Expression) -> None:
    """a / b divides integers as integers in Postgres, SQLite and SQL Server: CTR and CVR
    (clicks / impressions, conversions / clicks) would always be 0. Divide as doubles."""
    for node in tree.find_all(exp.Div):
        if not isinstance(node.this, exp.Cast):
            node.set("this", exp.cast(node.this, "DOUBLE"))


def _rewrite(tree: exp.Expression, dialect: str) -> exp.Expression:
    trunc, now = _TRUNC.get(dialect), _NOW.get(dialect)
    # CAST(x AS NUMERIC) is exact in Postgres, but a bare DECIMAL has scale 0 in SQL Server,
    # MySQL, Snowflake and ClickHouse: a CPA of 28.47 would read 28. Use a double instead.
    for node in tree.find_all(exp.Cast):
        if node.to.this == exp.DataType.Type.DECIMAL and not node.to.expressions:
            node.set("to", exp.DataType.build("DOUBLE"))
        # A DATE time column is cast to a timestamp. In BigQuery (and Spanner) that has to be a
        # TIMESTAMP (UTC), not a DATETIME: a DATETIME can't be compared with '...+00:00'.
        elif dialect == "bigquery" and node.to.this == exp.DataType.Type.TIMESTAMP:
            node.set("to", exp.DataType.build("TIMESTAMPTZ"))
    if now:
        for node in list(tree.find_all(exp.CurrentTimestamp)):
            node.replace(now())
    if trunc:  # innermost first, so nested truncs are already rewritten when their parent is
        for node in reversed(list(tree.find_all(exp.TimestampTrunc, exp.DateTrunc))):
            unit = _unit(node)
            new = trunc(unit, node.this.copy()) if unit else None
            if new is not None:
                node.replace(new)
    if dialect in ("tsql", "oracle", "bigquery"):
        for node in reversed(list(tree.find_all(exp.Sub, exp.Add))):
            iv = node.expression
            if isinstance(iv, exp.Interval) and (parsed := _interval(iv)):
                n, unit = parsed
                new = _shift(dialect, node.this.copy(), -n if isinstance(node, exp.Sub) else n, unit)
                if new is not None:
                    node.replace(new)
    return tree


AT_FN = "agentact_at"


def at(ts: datetime) -> str:
    """A fixed UTC instant in semantic-layer SQL (naive datetimes are UTC)."""
    return f"{AT_FN}('{ts:%Y-%m-%d %H:%M:%S}')"


def _at_literal(text: str, dialect: str) -> exp.Expression:
    if dialect in ("postgres", "postgresql", "redshift", "duckdb"):
        return exp.Literal.string(text + "+00")
    if dialect in ("snowflake", "bigquery"):
        return exp.Literal.string(text + "+00:00")
    if dialect == "oracle":
        return _fn("TO_TIMESTAMP", text, "YYYY-MM-DD HH24:MI:SS")
    if dialect == "tsql":
        return exp.Literal.string(text.replace(" ", "T"))
    return exp.Literal.string(text)


def _fixed_instants(tree: exp.Expression, dialect: str) -> None:
    for node in list(tree.find_all(exp.Anonymous)):
        if str(node.this).lower() == AT_FN:
            args = node.expressions
            if len(args) != 1 or not isinstance(args[0], exp.Literal) or not args[0].is_string:
                raise ValueError(f"{AT_FN} takes one 'YYYY-MM-DD HH:MM:SS' string")
            text = args[0].name
            datetime.strptime(text, "%Y-%m-%d %H:%M:%S")  # nothing else gets into the SQL
            node.replace(_at_literal(text, dialect))


def transpile(sql: str, dialect: str) -> str:
    """Postgres SQL (as the semantic layer writes it) in the target dialect."""
    dialect = (dialect or "postgres").lower()
    tree = sqlglot.parse_one(sql, read="postgres")
    _float_division(tree)
    _fixed_instants(tree, dialect)
    if dialect in ("postgres", "postgresql"):
        return tree.sql(dialect="postgres")
    return _rewrite(tree, dialect).sql(dialect=dialect)
