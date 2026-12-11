import hashlib
import hmac
import razorpay

from fastapi import HTTPException

from app.core.config import settings


def get_razorpay_client():

    if not settings.RAZORPAY_KEY_ID:
        raise HTTPException(
            status_code=503,
            detail="Razorpay is not configured",
        )

    if not settings.RAZORPAY_KEY_SECRET:
        raise HTTPException(
            status_code=503,
            detail="Razorpay is not configured",
        )

    client = razorpay.Client(
        auth=(
            settings.RAZORPAY_KEY_ID,
            settings.RAZORPAY_KEY_SECRET,
        )
    )

    return client


def verify_razorpay_signature(
    razorpay_order_id: str,
    razorpay_payment_id: str,
    razorpay_signature: str,
):
    client = get_razorpay_client()

    try:
        client.utility.verify_payment_signature({
            "razorpay_order_id": razorpay_order_id,
            "razorpay_payment_id": razorpay_payment_id,
            "razorpay_signature": razorpay_signature,
        })
    except razorpay.errors.SignatureVerificationError as exc:
        raise ValueError("Invalid payment signature") from exc


def fetch_razorpay_payment(razorpay_payment_id: str):
    client = get_razorpay_client()

    return client.payment.fetch(razorpay_payment_id)


def verify_razorpay_webhook_signature(
    webhook_body: bytes,
    received_signature: str,
) -> None:

    webhook_secret = settings.RAZORPAY_WEBHOOK_SECRET

    if not webhook_secret:
        raise HTTPException(
            status_code=503,
            detail="Razorpay webhook is not configured",
        )

    expected_signature = hmac.new(
        webhook_secret.encode("utf-8"),
        webhook_body,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(
        expected_signature,
        received_signature,
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid webhook signature",
        )
        

def create_razorpay_refund(
    payment_id: str,
    amount: int,
    refund_number: str,
    speed: str,
):
    client = get_razorpay_client()

    data = {
        "amount": amount,
        "speed": "optimum" if speed == "optimum" else "normal",
        "receipt": refund_number,
        "notes": {
            "refund_number": refund_number,
        },
    }

    return client.payment.refund(
        payment_id,
        data,
    )
    

def fetch_razorpay_refund(refund_id: str):
    client = get_razorpay_client()

    return client.refund.fetch(refund_id)

def fetch_razorpay_order_payments(razorpay_order_id: str):
    client = get_razorpay_client()

    return client.order.payments(razorpay_order_id)