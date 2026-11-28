"""In-app notifications derived from due dates.

No new table: the list is computed from open CAPAs and open tasks, so it is
always accurate and needs no background job. Overdue items come first.
"""
from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_tenant, get_current_user
from app.core.database import get_db
from app.models.corrective_action import CAPAStatus, CorrectiveAction
from app.models.nonconformity import NCRStatus, Nonconformity
from app.models.task import Task, TaskStatus
from app.models.user import User

router = APIRouter()

DUE_SOON_DAYS = 7
NCR_STALE_DAYS = 30
MAX_ITEMS = 20

CLOSED_CAPA = [CAPAStatus.COMPLETED, CAPAStatus.REJECTED]
CLOSED_TASKS = [TaskStatus.DONE, TaskStatus.CANCELLED]


def classify_due(
    due: date, today: date, soon_days: int = DUE_SOON_DAYS
) -> Optional[tuple[str, int]]:
    """Return (bucket, days_until_due) or None when the item is not urgent."""
    days = (due - today).days
    if days < 0:
        return "overdue", days
    if days <= soon_days:
        return "due_soon", days
    return None


def stale_days(
    detected: date, today: date, threshold: int = NCR_STALE_DAYS
) -> Optional[int]:
    """Age in days when an open nonconformity crossed the stale threshold."""
    age = (today - detected).days
    return age if age >= threshold else None


@router.get("")
async def list_notifications(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant=Depends(get_current_tenant),
):
    """Overdue and soon-due CAPAs and tasks for the current organization."""
    today = datetime.now(timezone.utc).date()
    items: list[dict] = []

    capas = (
        await db.execute(
            select(CorrectiveAction).where(
                CorrectiveAction.tenant_id == tenant.id,
                CorrectiveAction.status.notin_(CLOSED_CAPA),
            )
        )
    ).scalars().all()
    for capa in capas:
        bucket = classify_due(capa.due_date, today)
        if not bucket:
            continue
        state, days = bucket
        items.append(
            {
                "id": str(capa.id),
                "kind": "capa",
                "title": capa.title,
                "subtitle": "פעולה מתקנת",
                "href": f"/corrective-actions/{capa.id}",
                "due_date": capa.due_date.isoformat(),
                "days": days,
                "severity": "danger" if state == "overdue" else "warning",
            }
        )

    tasks = (
        await db.execute(
            select(Task).where(
                Task.tenant_id == tenant.id,
                Task.status.notin_(CLOSED_TASKS),
                Task.due_date.is_not(None),
            )
        )
    ).scalars().all()
    for task in tasks:
        bucket = classify_due(task.due_date.date(), today)
        if not bucket:
            continue
        state, days = bucket
        items.append(
            {
                "id": str(task.id),
                "kind": "task",
                "title": task.title,
                "subtitle": "משימה",
                "href": f"/tasks/{task.id}",
                "due_date": task.due_date.date().isoformat(),
                "days": days,
                "severity": "danger" if state == "overdue" else "warning",
            }
        )

    ncrs = (
        await db.execute(
            select(Nonconformity).where(
                Nonconformity.tenant_id == tenant.id,
                Nonconformity.status != NCRStatus.CLOSED,
            )
        )
    ).scalars().all()
    for ncr in ncrs:
        age = stale_days(ncr.detected_at.date(), today)
        if age is None:
            continue
        items.append(
            {
                "id": str(ncr.id),
                "kind": "ncr",
                "title": f"{ncr.number} — {ncr.title}",
                "subtitle": "אי התאמה",
                "href": f"/nonconformities/{ncr.id}",
                "due_date": ncr.detected_at.date().isoformat(),
                "days": -age,
                "age_days": age,
                "severity": "danger",
            }
        )

    items.sort(key=lambda item: (item["days"] >= 0, item["days"]))
    return {
        "total": len(items),
        "overdue": sum(1 for item in items if item["days"] < 0),
        "items": items[:MAX_ITEMS],
    }
