"""Build a complete backup of one organization.

The archive is self-contained: every tenant table as JSON, every stored file as
its original bytes, and a manifest that maps file keys back to names. It is
meant for customer-owned backups and for moving data between environments.
"""
from __future__ import annotations

import io
import json
import uuid
import zipfile
from datetime import date, datetime, time, timezone
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.base import Base
from app.models.file_object import FileObject
from app.models.organization import Organization

FORMAT = "qualityagent-backup"
FORMAT_VERSION = 1

# Never export secrets or raw file bytes inside the JSON tables.
EXCLUDED_COLUMNS: dict[str, set[str]] = {
    "users": {"password_hash"},
    "file_objects": {"content"},
}

# Tables that belong to the tenant through a parent row instead of tenant_id.
CHILD_TABLES: dict[str, tuple[str, str]] = {
    # child table: (parent table, foreign key on the child)
    "document_versions": ("documents", "document_id"),
    "ncr_attachments": ("nonconformities", "ncr_id"),
}


def _json_value(value: Any) -> Any:
    """Convert database values into JSON-safe Python objects."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (bytes, bytearray, memoryview)):
        # Binary columns are exported as files, never inside JSON.
        return None
    return str(value)


def _row_to_dict(table, row) -> dict[str, Any]:
    excluded = EXCLUDED_COLUMNS.get(table.name, set())
    return {
        column.name: _json_value(row[column.name])
        for column in table.columns
        if column.name not in excluded
    }


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


def backup_filename(now: datetime | None = None) -> str:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M")
    return f"qualityagent-backup-{stamp}.zip"


def _tenant_tables() -> list:
    """Every tenant-scoped table except ``organizations`` itself.

    Sorted by name for a stable archive layout; insert order does not matter
    because each table is written to its own JSON file.
    """
    return [
        table
        for name, table in sorted(Base.metadata.tables.items())
        if "tenant_id" in table.c and name != "organizations"
    ]


def _order_column(table):
    """Pick a stable ordering column without evaluating SQL expressions."""
    column = table.c.get("created_at")
    if column is None:
        column = table.c.get("id")
    return column


async def _fetch_tenant_rows(db: AsyncSession, table, tenant_id: uuid.UUID) -> list:
    stmt = select(table).where(table.c.tenant_id == tenant_id)
    order_column = _order_column(table)
    if order_column is not None:
        stmt = stmt.order_by(order_column)
    result = await db.execute(stmt)
    return result.mappings().all()


async def _fetch_child_rows(
    db: AsyncSession,
    table,
    parent_name: str,
    foreign_key: str,
    tenant_id: uuid.UUID,
) -> list:
    parent = Base.metadata.tables[parent_name]
    parent_ids = select(parent.c.id).where(parent.c.tenant_id == tenant_id)
    stmt = select(table).where(table.c[foreign_key].in_(parent_ids))
    order_column = _order_column(table)
    if order_column is not None:
        stmt = stmt.order_by(order_column)
    result = await db.execute(stmt)
    return result.mappings().all()


def _readme(organization: Organization) -> str:
    return (
        "גיבוי מלא של QualityAgent\n"
        "========================\n\n"
        f"ארגון: {organization.name}\n"
        f"הופק: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n\n"
        "מה יש בארכיון:\n"
        "- metadata.json: פרטי הגיבוי, הארגון ומספר הרשומות בכל טבלה.\n"
        "- data/<table>.json: כל הרשומות של הארגון, טבלה לכל קובץ.\n"
        "- files/manifest.json: מיפוי בין מפתח הקובץ לשם, לסוג ול-Checksum.\n"
        "- files/<key>: הקבצים עצמם, בדיוק כפי שהועלו.\n\n"
        "שמות משתמשים וסיסמאות: סיסמאות אינן נכללות בגיבוי מטעמי אבטחה.\n"
    )


async def build_organization_archive(
    db: AsyncSession, organization: Organization
) -> bytes:
    """Return a ZIP archive with all data and files of the organization."""
    counts: dict[str, int] = {}
    files = (
        await db.execute(
            select(FileObject)
            .where(FileObject.tenant_id == organization.id)
            .order_by(FileObject.created_at)
        )
    ).scalars().all()

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for table in _tenant_tables():
            rows = await _fetch_tenant_rows(db, table, organization.id)
            payload = [_row_to_dict(table, row) for row in rows]
            counts[table.name] = len(payload)
            archive.writestr(f"data/{table.name}.json", _dump(payload))

        for name, (parent, foreign_key) in CHILD_TABLES.items():
            table = Base.metadata.tables[name]
            rows = await _fetch_child_rows(
                db, table, parent, foreign_key, organization.id
            )
            payload = [_row_to_dict(table, row) for row in rows]
            counts[name] = len(payload)
            archive.writestr(f"data/{name}.json", _dump(payload))

        manifest = []
        for file_object in files:
            archive.writestr(f"files/{file_object.key}", file_object.content)
            manifest.append(
                {
                    "key": file_object.key,
                    "path": f"files/{file_object.key}",
                    "file_name": file_object.file_name,
                    "mime_type": file_object.mime_type,
                    "size_bytes": file_object.size_bytes,
                    "checksum": file_object.checksum,
                    "uploaded_by_id": (
                        str(file_object.uploaded_by_id)
                        if file_object.uploaded_by_id
                        else None
                    ),
                    "created_at": _json_value(file_object.created_at),
                }
            )
        counts["files"] = len(files)
        archive.writestr("files/manifest.json", _dump(manifest))

        metadata = {
            "format": FORMAT,
            "format_version": FORMAT_VERSION,
            "app_version": settings.APP_VERSION,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "organization": _row_to_dict(
                Base.metadata.tables["organizations"],
                {
                    column.name: getattr(organization, column.name)
                    for column in Base.metadata.tables["organizations"].columns
                },
            ),
            "counts": counts,
            "tables": sorted(counts),
        }
        archive.writestr("metadata.json", _dump(metadata))
        archive.writestr("README.txt", _readme(organization))

    return buffer.getvalue()
