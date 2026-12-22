"""Safe HTML-escaped transactional email template registry for R6 notifications."""

from dataclasses import dataclass
import html
from typing import Any, Callable
from urllib.parse import quote

from app.core.config import settings


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text_body: str
    html_body: str


class UnknownTemplateError(ValueError):
    """Raised when a notification references an unregistered template_key."""


def _esc(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return html.escape(str(value), quote=True)


def _wrap_html(title: str, paragraphs: list[str], *, cta_label: str | None = None, cta_url: str | None = None) -> str:
    body_parts = [f"<h2>{_esc(title)}</h2>"]
    for p in paragraphs:
        body_parts.append(f"<p>{p}</p>")
    if cta_label and cta_url:
        safe_url = html.escape(cta_url, quote=True)
        body_parts.append(
            f'<p><a href="{safe_url}" style="display:inline-block;padding:10px 16px;'
            f'background:#111827;color:#ffffff;text-decoration:none;border-radius:4px;">'
            f"{_esc(cta_label)}</a></p>"
        )
    body_parts.append("<p style='color:#6b7280;font-size:12px;'>This is an automated message from Commerce Platform.</p>")
    return "<html><body>" + "".join(body_parts) + "</body></html>"


def _fmt_money(payload: dict[str, Any], key: str = "total_amount") -> str:
    amount = payload.get(key)
    currency = str(payload.get("currency") or "INR").upper()
    if amount is None:
        return ""
    return f"{currency} {amount}"


def _build_link(path: str, token: str | None = None) -> str:
    base = (settings.EMAIL_APP_BASE_URL or "http://localhost:3000").rstrip("/")
    if token:
        return f"{base}{path}?token={quote(token, safe='')}"
    return f"{base}{path}"


def _tpl_email_verification(payload: dict[str, Any], secrets: dict[str, Any]) -> RenderedEmail:
    raw_token = secrets.get("token")
    if not raw_token:
        raise ValueError("Missing verification token in secret payload")
    link = _build_link("/verify-email", str(raw_token))
    expires = payload.get("expires_at") or "soon"
    subject = "Verify your email address"
    text_body = (
        f"Hello {payload.get('first_name') or 'there'},\n\n"
        f"Please verify your email address using the link below (expires {expires}):\n{link}\n\n"
        "If you did not create an account, you can safely ignore this email."
    )
    html_body = _wrap_html(
        subject,
        [
            f"Hello {_esc(payload.get('first_name'), 'there')},",
            f"Please confirm your email address. This link expires at {_esc(expires)}.",
            "If you did not create an account, you can safely ignore this message.",
        ],
        cta_label="Verify Email",
        cta_url=link,
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_password_reset(payload: dict[str, Any], secrets: dict[str, Any]) -> RenderedEmail:
    raw_token = secrets.get("token")
    if not raw_token:
        raise ValueError("Missing password reset token in secret payload")
    link = _build_link("/reset-password", str(raw_token))
    expires = payload.get("expires_at") or "soon"
    subject = "Reset your password"
    text_body = (
        "We received a request to reset your password.\n\n"
        f"Use the link below to set a new password (expires {expires}):\n{link}\n\n"
        "If you did not request a password reset, you can safely ignore this email."
    )
    html_body = _wrap_html(
        subject,
        [
            "We received a request to reset your password.",
            f"Use the button below to choose a new password. This link expires at {_esc(expires)}.",
            "If you did not request this, you can safely ignore this email.",
        ],
        cta_label="Reset Password",
        cta_url=link,
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_order_placed(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    order_no = str(payload.get("order_number") or "")
    total = _fmt_money(payload)
    subject = f"Order confirmed: {order_no}"
    text_body = (
        f"Thank you for your order {order_no}.\n"
        + (f"Order total: {total}\n" if total else "")
        + "We will notify you once your payment and shipment updates are available."
    )
    html_body = _wrap_html(
        subject,
        [
            f"Thank you for placing order <strong>{_esc(order_no)}</strong>.",
            f"Order total: <strong>{_esc(total)}</strong>" if total else "Your order is being processed.",
        ],
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_payment_captured(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    order_no = str(payload.get("order_number") or "")
    amount = _fmt_money(payload, "amount")
    subject = f"Payment received for order {order_no}"
    text_body = f"We received your payment of {amount} for order {order_no}. Thank you!"
    html_body = _wrap_html(
        subject,
        [f"Your payment of <strong>{_esc(amount)}</strong> for order <strong>{_esc(order_no)}</strong> was successful."],
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_payment_failed(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    order_no = str(payload.get("order_number") or "")
    amount = _fmt_money(payload, "amount")
    subject = f"Payment failed for order {order_no}"
    text_body = (
        f"Your payment attempt of {amount} for order {order_no} could not be completed. "
        "Please retry checkout from your orders page."
    )
    html_body = _wrap_html(
        subject,
        [
            f"Your payment attempt of <strong>{_esc(amount)}</strong> for order <strong>{_esc(order_no)}</strong> failed.",
            "You can retry payment from your order details page if the order is still open.",
        ],
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_shipment_dispatched(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    order_no = str(payload.get("order_number") or "")
    ship_no = str(payload.get("shipment_number") or "")
    tracking = str(payload.get("tracking_number") or "")
    carrier = str(payload.get("carrier") or "")
    subject = f"Shipment dispatched for order {order_no}"
    details = f"Shipment {ship_no} has been dispatched"
    if carrier:
        details += f" via {carrier}"
    if tracking:
        details += f" (tracking: {tracking})"
    text_body = details + "."
    html_body = _wrap_html(subject, [_esc(details) + "."])
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_shipment_delivered(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    order_no = str(payload.get("order_number") or "")
    ship_no = str(payload.get("shipment_number") or "")
    subject = f"Shipment delivered for order {order_no}"
    text_body = f"Shipment {ship_no} for order {order_no} has been delivered."
    html_body = _wrap_html(
        subject,
        [f"Shipment <strong>{_esc(ship_no)}</strong> for order <strong>{_esc(order_no)}</strong> has been delivered."],
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_order_cancelled(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    order_no = str(payload.get("order_number") or "")
    subject = f"Order cancelled: {order_no}"
    text_body = f"Your order {order_no} has been cancelled."
    html_body = _wrap_html(subject, [f"Order <strong>{_esc(order_no)}</strong> has been cancelled."])
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_refund_initiated(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    order_no = str(payload.get("order_number") or "")
    amount = _fmt_money(payload, "amount")
    subject = f"Refund initiated for order {order_no}"
    text_body = f"A refund of {amount} has been initiated for order {order_no}."
    html_body = _wrap_html(
        subject,
        [f"A refund of <strong>{_esc(amount)}</strong> has been initiated for order <strong>{_esc(order_no)}</strong>."],
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_refund_completed(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    order_no = str(payload.get("order_number") or "")
    amount = _fmt_money(payload, "amount")
    subject = f"Refund completed for order {order_no}"
    text_body = f"Your refund of {amount} for order {order_no} has been completed."
    html_body = _wrap_html(
        subject,
        [f"Your refund of <strong>{_esc(amount)}</strong> for order <strong>{_esc(order_no)}</strong> has been completed."],
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_seller_new_order(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    so_no = str(payload.get("seller_order_number") or "")
    total = _fmt_money(payload)
    subject = f"New seller order received: {so_no}"
    text_body = f"You received a new order {so_no}. Total: {total}. Please review and fulfill it in your seller dashboard."
    html_body = _wrap_html(
        subject,
        [f"You received a new order <strong>{_esc(so_no)}</strong>. Total: <strong>{_esc(total)}</strong>."],
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_seller_order_cancelled(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    so_no = str(payload.get("seller_order_number") or "")
    subject = f"Seller order cancelled: {so_no}"
    text_body = f"Seller order {so_no} has been cancelled."
    html_body = _wrap_html(subject, [f"Seller order <strong>{_esc(so_no)}</strong> has been cancelled."])
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_seller_refund(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    so_no = str(payload.get("seller_order_number") or "")
    amount = _fmt_money(payload, "amount")
    subject = f"Refund affecting seller order {so_no}"
    text_body = f"A refund of {amount} affects seller order {so_no}."
    html_body = _wrap_html(
        subject,
        [f"A refund of <strong>{_esc(amount)}</strong> affects seller order <strong>{_esc(so_no)}</strong>."],
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_seller_settlement_paid(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    settlement_no = str(payload.get("settlement_number") or "")
    amount = _fmt_money(payload, "payout_amount")
    subject = f"Settlement paid: {settlement_no}"
    text_body = f"Your settlement {settlement_no} of {amount} has been marked as paid."
    html_body = _wrap_html(
        subject,
        [f"Your settlement <strong>{_esc(settlement_no)}</strong> of <strong>{_esc(amount)}</strong> has been marked as paid."],
    )
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def _tpl_admin_operational_alert(payload: dict[str, Any], _secrets: dict[str, Any]) -> RenderedEmail:
    alert_title = str(payload.get("title") or "Operational Alert")
    summary = str(payload.get("summary") or "Please inspect the admin monitoring dashboard.")
    subject = f"[Admin Alert] {alert_title}"
    text_body = summary
    html_body = _wrap_html(subject, [_esc(summary)])
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


TemplateRenderer = Callable[[dict[str, Any], dict[str, Any]], RenderedEmail]

TEMPLATE_REGISTRY: dict[str, TemplateRenderer] = {
    "customer.email_verification": _tpl_email_verification,
    "customer.password_reset": _tpl_password_reset,
    "customer.order_placed": _tpl_order_placed,
    "customer.payment_captured": _tpl_payment_captured,
    "customer.payment_failed": _tpl_payment_failed,
    "customer.shipment_dispatched": _tpl_shipment_dispatched,
    "customer.shipment_delivered": _tpl_shipment_delivered,
    "customer.order_cancelled": _tpl_order_cancelled,
    "customer.refund_initiated": _tpl_refund_initiated,
    "customer.refund_completed": _tpl_refund_completed,
    "seller.new_order": _tpl_seller_new_order,
    "seller.order_cancelled": _tpl_seller_order_cancelled,
    "seller.refund_processed": _tpl_seller_refund,
    "seller.settlement_paid": _tpl_seller_settlement_paid,
    "admin.operational_alert": _tpl_admin_operational_alert,
}


def render_notification_template(
    template_key: str,
    *,
    payload: dict[str, Any] | None = None,
    secret_payload: dict[str, Any] | None = None,
) -> RenderedEmail:
    renderer = TEMPLATE_REGISTRY.get(template_key)
    if renderer is None:
        raise UnknownTemplateError(f"Unknown notification template: {template_key!r}")
    return renderer(payload or {}, secret_payload or {})
