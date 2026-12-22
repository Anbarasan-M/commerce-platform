import logging

from fastapi import APIRouter, Request, Header, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.services.payment_gateway import (
    verify_razorpay_webhook_signature,
)
from app.services.payment_webhook_service import (
    enqueue_razorpay_webhook,
)


router = APIRouter(
    prefix="/webhooks",
    tags=["Payment Webhooks"],
)


@router.post("/razorpay")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str = Header(
        alias="X-Razorpay-Signature"
    ),
    x_razorpay_event_id: str = Header(
        alias="x-razorpay-event-id",
        min_length=1,
        max_length=100,
    ),
    db: Session = Depends(get_db),
):
    # Read the exact original request body.
    raw_body = await request.body()

    # Verify before parsing or processing.
    verify_razorpay_webhook_signature(
        raw_body,
        x_razorpay_signature,
    )

    try:
        payload = await request.json()
    except Exception:
        logging.getLogger(__name__).warning(
            "Rejected Razorpay webhook with invalid JSON",
            extra={"event_id": x_razorpay_event_id},
        )
        raise HTTPException(
            status_code=400,
            detail="Invalid webhook JSON",
        )

    if not isinstance(payload, dict):
        logging.getLogger(__name__).warning(
            "Rejected Razorpay webhook with non-object JSON payload",
            extra={"event_id": x_razorpay_event_id},
        )
        raise HTTPException(
            status_code=400,
            detail="Invalid webhook payload",
        )

    try:
        return enqueue_razorpay_webhook(
            db=db,
            event_id=x_razorpay_event_id,
            payload=payload,
        )

    except ValueError as exc:
        logging.getLogger(__name__).warning(
            "Rejected Razorpay webhook: %s",
            exc,
            extra={"event_id": x_razorpay_event_id},
        )
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )