import logging

from app.core.logging import configure_logging
from app.core.security import hash_password, verify_password

logger = logging.getLogger(__name__)


if __name__ == "__main__":
    configure_logging()
    password = "MySecretPassword123"
    hashed = hash_password(password)
    logger.info("Password verification valid=%s", verify_password(password, hashed))
    logger.info(
        "Wrong password verification valid=%s",
        verify_password("wrongpassword", hashed),
    )
