import logging

from sqlalchemy import text

from app.core.logging import configure_logging
from app.database.database import engine

logger = logging.getLogger(__name__)


if __name__ == "__main__":
    configure_logging()
    try:
        with engine.connect() as connection:
            result = connection.execute(text("SELECT version()"))
            logger.info("Database version=%s", result.fetchone())
        logger.info("Database connection successful")
    except Exception:
        logger.exception("Database connection failed")
