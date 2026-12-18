import hashlib
import hmac
import razorpay
import razorpay.errors

from fastapi import HTTPException

from app.core.config import settings
from app.core.error_handling import ExternalServiceError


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


def _extract_gateway_refund_receipt(raw: dict) -> str | None:
    receipt = raw.get("receipt")
    if not receipt and isinstance(raw.get("notes"), dict):
        receipt = raw["notes"].get("refund_number")
    if receipt is None:
        return None
    normalized = str(receipt).strip()
    return normalized or None


def _normalize_gateway_refund(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Invalid gateway refund payload")
    refund_id = raw.get("id")
    if not refund_id:
        raise ValueError("Gateway refund payload missing id")
    normalized = dict(raw)
    normalized["id"] = str(refund_id)
    normalized["receipt"] = _extract_gateway_refund_receipt(raw)
    return normalized


def fetch_razorpay_payment_refunds(
    razorpay_payment_id: str,
    *,
    page_size: int = 100,
    max_pages: int = 50,
) -> list[dict]:
    """
    Fetch and normalize all Razorpay refunds associated with a specific payment ID.

    Handles collection pagination cleanly and translates Razorpay SDK failures
    into ExternalServiceError. Never associates refunds by amount alone.
    """
    normalized_pid = (razorpay_payment_id or "").strip()
    if not normalized_pid:
        raise ValueError("Razorpay payment ID is required")
    if page_size <= 0 or page_size > 100:
        raise ValueError("page_size must be between 1 and 100")
    if max_pages <= 0:
        raise ValueError("max_pages must be positive")

    client = get_razorpay_client()
    collected: list[dict] = []
    seen_ids: set[str] = set()
    skip = 0

    for _ in range(max_pages):
        try:
            response = client.payment.fetch_multiple_refund(
                normalized_pid,
                {"count": page_size, "skip": skip},
            )
        except (
            razorpay.errors.BadRequestError,
            razorpay.errors.GatewayError,
            razorpay.errors.ServerError,
            razorpay.errors.SignatureVerificationError,
        ) as exc:
            raise ExternalServiceError(
                f"Razorpay refund lookup failed for payment {normalized_pid}: {exc}",
                service="razorpay",
            ) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise ExternalServiceError(
                f"Unexpected gateway error fetching refunds for payment {normalized_pid}: {exc}",
                service="razorpay",
            ) from exc

        if isinstance(response, list):
            raw_items = response
            paginated = False
        elif isinstance(response, dict):
            raw_items = response.get("items", [])
            if not isinstance(raw_items, list):
                raise ValueError("Invalid gateway refund collection items")
            paginated = True
        else:
            raise ValueError("Invalid gateway refund collection response")

        if not raw_items:
            break

        new_in_page = 0
        for raw in raw_items:
            item = _normalize_gateway_refund(raw)
            if item["id"] not in seen_ids:
                seen_ids.add(item["id"])
                collected.append(item)
                new_in_page += 1

        if not paginated or len(raw_items) < page_size or new_in_page == 0:
            break
        skip += len(raw_items)

    return collected


def match_razorpay_refund_by_receipt(
    gateway_refunds: list[dict],
    *,
    refund_number: str,
    provider_payment_id: str | None = None,
) -> dict | None:
    """
    Match an authoritative gateway refund strictly by exact refund_number/receipt
    (and payment_id when supplied). Never matches based on amount alone.
    """
    target_receipt = (refund_number or "").strip().upper()
    if not target_receipt:
        raise ValueError("refund_number is required for receipt matching")

    matches: list[dict] = []
    for item in gateway_refunds:
        receipt = _extract_gateway_refund_receipt(item)
        if not receipt or receipt.upper() != target_receipt:
            continue
        if provider_payment_id and item.get("payment_id") != provider_payment_id:
            continue
        matches.append(_normalize_gateway_refund(item))

    if len(matches) > 1:
        raise ValueError(
            f"Multiple gateway refunds matched receipt {target_receipt}"
        )
    return matches[0] if matches else None