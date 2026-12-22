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

settings = Settings()