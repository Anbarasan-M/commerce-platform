from uuid import UUID

from sqlalchemy.orm import Session

from app.models.reconciliation_log import ReconciliationLog


def create_reconciliation_log(
    db: Session,
    entity_type: str,
    entity_id: UUID,
    provider: str,
    previous_status: str | None,
    gateway_status: str | None,
    resulting_status: str | None,
    result: str,
    error: str | None = None,
) -> ReconciliationLog:
    log = ReconciliationLog(
        entity_type=entity_type,
        entity_id=entity_id,
        provider=provider,
        local_status_before=previous_status,
        gateway_status=gateway_status,
        local_status_after=resulting_status,
        outcome=result,
        error_message=error,
    )
    db.add(log)
    db.flush()
    return log
