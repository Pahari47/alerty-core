"""Write SCHEMA.md from the SQLAlchemy models.

Run from backend-alertify:

    ./venv/bin/python -m alertify.db.schema_diagram
"""

from pathlib import Path

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)

import alertify.db.models  # noqa: F401
from alertify.db.base import Base

_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "SCHEMA.md"

_TABLE_ORDER = (
    "plans",
    "workspaces",
    "users",
    "password_reset_nonces",
    "workspace_members",
    "api_keys",
    "projects",
    "monitors",
    "monitor_channels",
    "pings",
    "incidents",
    "channels",
    "channel_groups",
    "channel_group_channels",
    "monitor_channel_groups",
    "discord_installs",
    "slack_installs",
    "events",
    "notifications",
    "notification_attempts",
    "badges",
    "subscriptions",
    "billing_events",
    "feedback",
)


def main() -> None:
    _SCHEMA_PATH.write_text(render_schema())


def render_schema() -> str:
    tables = _ordered_tables()
    lines = [
        "# Database schema",
        "",
        "Generated from `alertify.db.models`. Regenerate after every schema change:",
        "",
        "```bash",
        "cd backend-alertify && ./venv/bin/python -m alertify.db.schema_diagram",
        "```",
        "",
        "An arrow is a foreign key. The label is the column on the child table.",
        "A nullable foreign key is drawn with an open end on the parent.",
        "",
        "## Tables",
        "",
        "```mermaid",
        "erDiagram",
    ]
    for table in tables:
        lines.extend(_relationship_lines(table))
    lines.append("")
    for table in tables:
        lines.extend(_entity_lines(table))
    lines.extend(["```", "", "## Indexes", "", _index_table(tables), ""])
    return "\n".join(lines)


def _ordered_tables() -> list:
    by_name = {table.name: table for table in Base.metadata.tables.values()}
    ordered = [by_name.pop(name) for name in _TABLE_ORDER if name in by_name]
    ordered.extend(by_name[name] for name in sorted(by_name))
    return ordered


def _relationship_lines(table) -> list[str]:
    lines = []
    for column in table.columns:
        for foreign_key in sorted(column.foreign_keys, key=lambda item: item.column.table.name):
            parent = foreign_key.column.table.name
            left = "|o--o{" if column.nullable else "||--o{"
            lines.append(f"    {parent} {left} {table.name} : {column.name}")
    return lines


def _entity_lines(table) -> list[str]:
    unique_columns = _single_column_unique_names(table)
    lines = [f"    {table.name} {{"]
    for column in table.columns:
        markers = []
        if column.primary_key:
            markers.append("PK")
        if column.foreign_keys:
            markers.append("FK")
        if column.name in unique_columns:
            markers.append("UK")
        marker = f" {' '.join(markers)}" if markers else ""
        comment = ' "nullable"' if column.nullable and not column.primary_key else ""
        lines.append(f"        {_column_type(column)} {column.name}{marker}{comment}")
    lines.append("    }")
    return lines


def _single_column_unique_names(table) -> set[str]:
    names: set[str] = set()
    for constraint in table.constraints:
        columns = list(constraint.columns)
        if isinstance(constraint, UniqueConstraint) and len(columns) == 1:
            names.add(columns[0].name)
    for index in table.indexes:
        columns = list(index.columns)
        # A partial unique index is not a table-wide unique key.
        if index.unique and len(columns) == 1 and not _index_predicate(index):
            names.add(columns[0].name)
    return names


def _column_type(column) -> str:
    column_type = column.type
    if column_type.__class__.__name__ == "UUID":
        return "uuid"
    if type(column_type) is Text:
        return "text"
    if isinstance(column_type, String):
        return "string"
    if isinstance(column_type, BigInteger):
        return "bigint"
    if isinstance(column_type, SmallInteger):
        return "smallint"
    if isinstance(column_type, Integer):
        return "int"
    if isinstance(column_type, Boolean):
        return "bool"
    if column_type.__class__.__name__ == "JSONB":
        return "jsonb"
    if isinstance(column_type, DateTime):
        return "timestamptz" if column_type.timezone else "timestamp"
    return column_type.__class__.__name__.lower()


def _index_table(tables) -> str:
    rows = [
        "| Table | Name | Columns | Notes |",
        "|---|---|---|---|",
    ]
    for table in tables:
        rows.extend(_index_rows(table))
    return "\n".join(rows)


def _index_rows(table) -> list[str]:
    rows = []
    primary_key = table.primary_key
    rows.append(
        _index_row(
            table.name,
            primary_key.name or f"pk_{table.name}",
            [column.name for column in primary_key.columns],
            "primary key",
        )
    )
    seen = {primary_key.name}
    unique_constraints = [
        constraint
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    ]
    for constraint in sorted(unique_constraints, key=lambda item: item.name or ""):
        seen.add(constraint.name)
        rows.append(
            _index_row(
                table.name,
                constraint.name or "",
                [column.name for column in constraint.columns],
                "unique",
            )
        )
    for index in sorted(table.indexes, key=lambda item: item.name or ""):
        if index.name in seen:
            continue
        notes = []
        if index.unique:
            notes.append("unique")
        predicate = _index_predicate(index)
        if predicate:
            notes.append(f"partial: {predicate}")
        rows.append(
            _index_row(
                table.name,
                index.name or "",
                [column.name for column in index.columns],
                ", ".join(notes),
            )
        )
    return rows


def _index_predicate(index) -> str:
    where = index.dialect_options.get("postgresql", {}).get("where")
    if where is None:
        return ""
    return getattr(where, "text", str(where))


def _index_row(table: str, name: str, columns: list[str], notes: str) -> str:
    column_list = ", ".join(columns)
    return (
        f"| {table} | `{_cell(name)}` | {column_list} | {_cell(notes)} |"
    )


def _cell(value: str) -> str:
    return value.replace("|", "\\|")


if __name__ == "__main__":
    main()
