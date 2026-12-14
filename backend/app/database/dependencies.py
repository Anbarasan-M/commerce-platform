from collections.abc import Generator
import logging

from sqlalchemy.orm import Session

from app.database.database import SessionLocal

logger = logging.getLogger(__name__)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()

    try:
        yield db
    except Exception:
        logger.warning("Rolling back database session after unhandled exception")
        db.rollback()
        raise
    finally:
        db.close()