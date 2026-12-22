from datetime import datetime, timedelta, timezone
import uuid

import jwt

from app.core.config import settings


def create_access_token(
    user_id: str,
    roles: list[str] | None = None,
    *,
    token_version: int = 0,
) -> str:
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(
        minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES
    )

    payload: dict = {
        "sub": user_id,
        "type": "access",
        "iat": now,
        "exp": expires_at,
        "jti": str(uuid.uuid4()),
        "ver": int(token_version),
    }
    if roles is not None:
        payload["roles"] = roles
    if settings.JWT_ISSUER:
        payload["iss"] = settings.JWT_ISSUER
    if settings.JWT_AUDIENCE:
        payload["aud"] = settings.JWT_AUDIENCE

    token = jwt.encode(
        payload,
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM
    )

    return token


def decode_access_token(token: str) -> dict | None:
    try:
        decode_kwargs: dict = {
            "algorithms": [settings.JWT_ALGORITHM],
            "options": {"require": ["exp", "sub"]},
        }
        if settings.JWT_ISSUER:
            decode_kwargs["issuer"] = settings.JWT_ISSUER
        if settings.JWT_AUDIENCE:
            decode_kwargs["audience"] = settings.JWT_AUDIENCE
        else:
            decode_kwargs["options"]["verify_aud"] = False

        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            **decode_kwargs,
        )

        if payload.get("type") != "access":
            return None

        return payload

    except jwt.InvalidTokenError:
        return None
