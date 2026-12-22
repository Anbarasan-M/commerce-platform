from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATABASE_URL: str
    DB_ECHO: bool = False
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800
    DB_POOL_PRE_PING: bool = True

    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = 30
    PASSWORD_MIN_LENGTH: int = 8
    PASSWORD_MAX_LENGTH: int = 128
    JWT_ISSUER: str | None = None
    JWT_AUDIENCE: str | None = None

    CORS_ALLOWED_ORIGINS: list[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]

    RATE_LIMIT_ENABLED: bool = True
    AUTH_RATE_LIMIT_REQUESTS: int = 20
    AUTH_RATE_LIMIT_WINDOW_SECONDS: int = 60

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )
    
    RAZORPAY_KEY_ID: str
    RAZORPAY_KEY_SECRET: str
    RAZORPAY_WEBHOOK_SECRET: str | None = None

    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "json"

    HEALTH_DB_TIMEOUT_SECONDS: float = 2.0
    HEALTH_WEBHOOK_STALE_SECONDS: int = 300
    HEALTH_WORKER_HEARTBEAT_TTL_SECONDS: int = 120
    HEALTH_RECONCILIATION_HEARTBEAT_TTL_SECONDS: int = 900
    HEALTH_RESERVATION_EXPIRY_STALE_SECONDS: int = 300
    HEALTH_SETTLEMENT_AUDIT_STALE_SECONDS: int = 300
    HEALTH_JOB_PRUNE_STALE_SECONDS: int = 7200

    WEBHOOK_WORKER_POLL_INTERVAL_SECONDS: float = 5.0
    WEBHOOK_WORKER_BATCH_SIZE: int = 20

    RECONCILIATION_INTERVAL_SECONDS: float = 300.0
    RECONCILIATION_RUN_IMMEDIATELY: bool = True

    RESERVATION_EXPIRY_INTERVAL_SECONDS: float = 60.0
    RESERVATION_EXPIRY_BATCH_SIZE: int = 50

    SETTLEMENT_AUDIT_POLL_INTERVAL_SECONDS: float = 5.0
    SETTLEMENT_AUDIT_BATCH_SIZE: int = 50

    JOB_RUN_PRUNE_INTERVAL_SECONDS: float = 3600.0

    PAYMENT_CLOSURE_RECONCILIATION_WINDOW_HOURS: int = 48
    PAYMENT_CLOSURE_RECONCILIATION_MAX_ATTEMPTS: int = 8
    PAYMENT_CLOSURE_RECONCILIATION_PROBE_SCHEDULE_MINUTES: list[int] = [
        15,
        60,
        180,
        360,
        720,
        1440,
        2160,
        2820,
    ]
    PAYMENT_CLOSURE_RECONCILIATION_MIN_COOLDOWN_MINUTES: int = 30

    JOB_RUN_RETENTION_DAYS: int = 30
    JOB_RUN_LEASE_TTL_SECONDS: int = 600

    METRICS_ENABLED: bool = True

    @field_validator(
        "WEBHOOK_WORKER_POLL_INTERVAL_SECONDS",
        "RECONCILIATION_INTERVAL_SECONDS",
        "RESERVATION_EXPIRY_INTERVAL_SECONDS",
        "SETTLEMENT_AUDIT_POLL_INTERVAL_SECONDS",
        "JOB_RUN_PRUNE_INTERVAL_SECONDS",
        "HEALTH_DB_TIMEOUT_SECONDS",
    )
    @classmethod
    def validate_positive_float(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("Interval/timeout configuration must be positive")
        return value

    @field_validator(
        "WEBHOOK_WORKER_BATCH_SIZE",
        "RESERVATION_EXPIRY_BATCH_SIZE",
        "SETTLEMENT_AUDIT_BATCH_SIZE",
        "JOB_RUN_RETENTION_DAYS",
        "JOB_RUN_LEASE_TTL_SECONDS",
        "HEALTH_WEBHOOK_STALE_SECONDS",
        "HEALTH_WORKER_HEARTBEAT_TTL_SECONDS",
        "HEALTH_RECONCILIATION_HEARTBEAT_TTL_SECONDS",
        "HEALTH_RESERVATION_EXPIRY_STALE_SECONDS",
        "HEALTH_SETTLEMENT_AUDIT_STALE_SECONDS",
        "HEALTH_JOB_PRUNE_STALE_SECONDS",
        "REFRESH_TOKEN_EXPIRE_DAYS",
        "PASSWORD_RESET_TOKEN_EXPIRE_MINUTES",
        "PASSWORD_MIN_LENGTH",
        "PASSWORD_MAX_LENGTH",
    )
    @classmethod
    def validate_positive_int(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("Batch size, retention, and threshold settings must be positive")
        return value

settings = Settings()