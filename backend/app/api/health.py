from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.services.health_service import (
    get_liveness_status,
    get_overall_health_status,
    get_readiness_status,
)

router = APIRouter(tags=["Health"])


@router.get("/health/live")
def liveness_check():
    """Lightweight liveness probe with no external or database dependencies."""
    return get_liveness_status()


@router.get("/health/ready")
def readiness_check(db: Session = Depends(get_db)):
    """Readiness probe verifying database connectivity and critical config."""
    status_code, payload = get_readiness_status(db)
    return JSONResponse(status_code=status_code, content=payload)


@router.get("/health")
def health_check(db: Session = Depends(get_db)):
    """Overall platform health summary across database and background workers."""
    status_code, payload = get_overall_health_status(db)
    return JSONResponse(status_code=status_code, content=payload)
