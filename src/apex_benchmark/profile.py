"""A warehouse-independent fingerprint of a table, proving a load holds exactly the release.

The same aggregate query runs over the release's own Parquet in DuckDB (the reference) and over the
loaded table in any warehouse, and every value must match. Only aggregates that every supported
warehouse computes identically are used: counts, minimum and maximum, exact integer sums, total
string length and the number of true values. Floating-point sums are left out, because summation
order changes their last digits.
"""

import datetime as dt
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal

import duckdb

from apex_benchmark.release import Column, LogicalType, Table, parquet_source

Quote = Callable[[str], str]
Value = int | float | str | None


@dataclass(frozen=True)
class Measure:
    label: str
    """What is measured, e.g. `amount.max`; shown when two profiles disagree."""
    sql: str


def measures(columns: Sequence[Column], quote: Quote) -> list[Measure]:
    found = [Measure("rows", "COUNT(*)")]
    for column in columns:
        ref = quote(column.name)
        found.append(Measure(f"{column.name}.non_null", f"COUNT({ref})"))
        match column.type:
            case LogicalType.STRING:
                found.append(Measure(f"{column.name}.total_length", f"SUM(LENGTH({ref}))"))
            case LogicalType.BOOLEAN:
                found.append(Measure(f"{column.name}.true", f"SUM(CASE WHEN {ref} THEN 1 ELSE 0 END)"))
            case LogicalType.INTEGER:
                found += [
                    Measure(f"{column.name}.min", f"MIN({ref})"),
                    Measure(f"{column.name}.max", f"MAX({ref})"),
                    # Widened first: Databricks sums BIGINT as BIGINT and overflows on large ids.
                    Measure(f"{column.name}.sum", f"SUM(CAST({ref} AS DECIMAL(38, 0)))"),
                ]
            case LogicalType.DOUBLE | LogicalType.DATE | LogicalType.TIMESTAMP | LogicalType.TIMESTAMP_TZ:
                found += [
                    Measure(f"{column.name}.min", f"MIN({ref})"),
                    Measure(f"{column.name}.max", f"MAX({ref})"),
                ]
    return found


def profile_query(source: str, columns: Sequence[Column], quote: Quote) -> tuple[list[str], str]:
    """The measure labels, and one query computing them all from `source` (a table name or table function)."""
    found = measures(columns, quote)
    select = ",\n  ".join(f"{measure.sql} AS m{i}" for i, measure in enumerate(found))
    return [measure.label for measure in found], f"SELECT\n  {select}\nFROM {source}"


def normalize(value: object) -> Value:
    """One comparable form for what different warehouse drivers return for the same aggregate."""
    match value:
        case None:
            return None
        case bool():
            return int(value)
        case int() | float() | str():
            return value
        case Decimal() if value == value.to_integral_value():
            return int(value)
        case Decimal():
            return float(value)
        case dt.datetime() if value.tzinfo is not None:
            # Drivers return an aware timestamp in the session's zone; the instant is what must match.
            return value.astimezone(dt.UTC).isoformat(sep=" ")
        case dt.datetime():
            return value.isoformat(sep=" ")
        case dt.date():
            return value.isoformat()
        case _:
            raise TypeError(f"no comparable form for {type(value).__name__} {value!r}")


def duckdb_quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def reference_profile(table: Table) -> dict[str, Value]:
    """The table's profile computed straight from the release's Parquet."""
    labels, sql = profile_query(parquet_source(table.files), table.columns, duckdb_quote)
    with duckdb.connect() as connection:
        row = connection.execute(sql).fetchone()
    assert row is not None
    return dict(zip(labels, (normalize(value) for value in row), strict=True))


def differences(expected: dict[str, Value], actual: dict[str, Value]) -> list[str]:
    return [
        f"{label}: release {expected[label]!r}, loaded {actual.get(label)!r}"
        for label in expected
        if expected[label] != actual.get(label)
    ]
