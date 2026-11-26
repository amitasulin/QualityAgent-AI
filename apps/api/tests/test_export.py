"""Organization backup helpers (no database required)."""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum

from app.models.base import Base
from app.services.export import (
    CHILD_TABLES,
    EXCLUDED_COLUMNS,
    _json_value,
    _order_column,
    _row_to_dict,
    _tenant_tables,
    backup_filename,
)


class _Status(str, Enum):
    ACTIVE = "active"


def test_json_value_serialises_database_types():
    identifier = uuid.uuid4()
    assert _json_value(identifier) == str(identifier)
    assert _json_value(_Status.ACTIVE) == "active"
    assert _json_value(datetime(2026, 11, 16, 9, 5, tzinfo=timezone.utc)).startswith(
        "2026-11-16T09:05"
    )
    assert _json_value(date(2026, 11, 16)) == "2026-11-16"
    assert _json_value(Decimal("12.50")) == "12.50"
    assert _json_value([identifier]) == [str(identifier)]
    assert _json_value({"k": _Status.ACTIVE}) == {"k": "active"}
    assert _json_value(b"raw") is None
    assert _json_value(None) is None


def test_tenant_tables_include_only_tenant_scoped_tables():
    names = [table.name for table in _tenant_tables()]
    assert "organizations" not in names
    assert "file_objects" in names
    assert "document_versions" not in names
    assert "ncr_attachments" not in names
    for table in _tenant_tables():
        assert "tenant_id" in table.c


def test_child_tables_point_at_existing_columns():
    for child, (parent, foreign_key) in CHILD_TABLES.items():
        assert child in Base.metadata.tables
        assert parent in Base.metadata.tables
        assert foreign_key in Base.metadata.tables[child].c


def test_excluded_columns_exist():
    for table_name, columns in EXCLUDED_COLUMNS.items():
        table = Base.metadata.tables[table_name]
        for column in columns:
            assert column in table.c


def test_row_to_dict_drops_secrets_and_binary_content():
    users = Base.metadata.tables["users"]
    row = {column.name: None for column in users.columns}
    row["password_hash"] = "not-for-export"
    assert "password_hash" not in _row_to_dict(users, row)

    files = Base.metadata.tables["file_objects"]
    file_row = {column.name: None for column in files.columns}
    file_row["content"] = b"binary"
    assert "content" not in _row_to_dict(files, file_row)


def test_backup_filename_is_stable_and_ascii():
    name = backup_filename(datetime(2026, 11, 16, 9, 5, tzinfo=timezone.utc))
    assert name == "qualityagent-backup-20261116-0905.zip"


def test_order_column_never_evaluates_sql_expressions():
    """Regression: ``column or column`` raises on SQLAlchemy clause objects."""
    for table in _tenant_tables():
        column = _order_column(table)
        assert column is None or column.name in {"created_at", "id"}
    for name in CHILD_TABLES:
        column = _order_column(Base.metadata.tables[name])
        assert column is None or column.name in {"created_at", "id"}
