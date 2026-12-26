import html
import logging
import os
import re
from django.conf import settings
from customers.email_otp import EmailDeliveryError, get_email_otp_provider
from .models import Order

logger = logging.getLogger(__name__)


def get_shop_owner_emails():
    raw_value = (
        getattr(settings, 'SHOP_OWNER_EMAIL', '')
        or os.getenv('SHOP_OWNER_EMAIL', '')
    )
    candidates = re.split(r'[,;]+', str(raw_value or ''))
    emails = []
    seen = set()
    for candidate in candidates:
        cleaned = candidate.strip()
        lowered = cleaned.lower()
        if cleaned and '@' in cleaned and lowered not in seen:
            seen.add(lowered)
            emails.append(cleaned)
    return emails


def get_customer_order_email(order):
    direct_email = (getattr(order, 'customer_email', '') or '').strip()
    if direct_email:
        return direct_email
    customer = getattr(order, 'customer', None)
    if customer is not None and getattr(customer, 'email', None):
        return str(customer.email).strip()
    return ''


def _format_variant_summary(item):
    attrs = item.variant_attributes or {}
    if isinstance(attrs, dict) and attrs:
        parts = [f'{k}: {v}' for k, v in attrs.items() if v not in (None, '')]
        if parts:
            return f"{', '.join(parts)} ({item.variant_sku})"
    return item.variant_sku or ''


def _format_pickup_schedule(order):
    date_str = order.pickup_date.strftime('%d %b %Y') if order.pickup_date else 'Not specified'
    time_str = order.pickup_time.strftime('%I:%M %p') if order.pickup_time else 'Not specified'
    return date_str, time_str


def _build_fulfilment_lines(order):
    if order.fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP:
        date_str, time_str = _format_pickup_schedule(order)
        lines = [
            ('Fulfilment Method', 'Store Pickup'),
            (
                'Pickup Location',
                order.pickup_location or 'ISRA MOBILES Store (to be confirmed via mobile)',
            ),
            ('Preferred Pickup Date', date_str),
            ('Preferred Pickup Time', time_str),
        ]
        if (order.pickup_note or '').strip():
            lines.append(('Pickup Note', order.pickup_note.strip()))
        map_url = (getattr(settings, 'STORE_PICKUP_MAP_URL', '') or '').strip()
        if map_url:
            lines.append(('Store Map (Google Maps)', map_url))
        return lines

    address_parts = [
        ', '.join(p for p in (order.building_details, order.street_locality) if p),
        ', '.join(p for p in (order.area, order.city, order.state) if p),
        f'PIN: {order.pin_code}' if order.pin_code else '',
    ]
    full_address = ' | '.join(part for part in address_parts if part)
    lines = [
        ('Fulfilment Method', 'Home Delivery'),
        ('Delivery Address', full_address or '—'),
    ]
    if (order.delivery_instructions or '').strip():
        lines.append(('Delivery Instructions', order.delivery_instructions.strip()))
    return lines


def _render_order_html(*, eyebrow, heading, intro, order, detail_rows, items):
    safe_eyebrow = html.escape(eyebrow)
    safe_heading = html.escape(heading)
    safe_intro = html.escape(intro)

    def _format_html_value(val):
        raw = str(val or '')
        if raw.startswith('https://') or raw.startswith('http://'):
            safe_url = html.escape(raw, quote=True)
            return (
                f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" '
                'style="color:#0F5C4D;text-decoration:underline;">Open Store Location on Google Maps &#8599;</a>'
            )
        return html.escape(raw)

    rows_html = ''.join(
        f'<tr><td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;color:#525552;font-size:13px;width:40%;">{html.escape(label)}</td>'
        f'<td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;color:#141615;font-size:13px;font-weight:600;">{_format_html_value(value)}</td></tr>'
        for label, value in detail_rows
    )

    items_html = ''.join(
        '<tr>'
        f'<td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;font-size:13px;color:#141615;">'
        f'<strong>{html.escape(item.product_name)}</strong><br>'
        f'<span style="color:#6e706c;font-size:12px;">{html.escape(_format_variant_summary(item))}</span>'
        '</td>'
        f'<td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;font-size:13px;text-align:center;">{item.quantity}</td>'
        f'<td style="padding:8px 10px;border-bottom:1px solid #e6e2d8;font-size:13px;text-align:right;font-weight:600;">&#8377;{item.line_subtotal:.2f}</td>'
        '</tr>'
        for item in items
    )

    return (
        '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;padding:24px;background:#ffffff;border:1px solid #e0dcd3;">'
        f'<p style="font-size:11px;letter-spacing:0.1em;text-transform:uppercase;color:#0F5C4D;margin:0 0 8px;">{safe_eyebrow}</p>'
        f'<h2 style="margin:0 0 10px;color:#141615;">{safe_heading}</h2>'
        f'<p style="font-size:14px;color:#525552;line-height:1.5;margin:0 0 18px;">{safe_intro}</p>'
        '<table style="width:100%;border-collapse:collapse;margin-bottom:20px;background:#faf8f4;border:1px solid #e0dcd3;">'
        f'{rows_html}'
        '</table>'
        '<p style="font-size:12px;letter-spacing:0.08em;text-transform:uppercase;color:#0F5C4D;margin:0 0 8px;font-weight:700;">Ordered Items</p>'
        '<table style="width:100%;border-collapse:collapse;margin-bottom:16px;border:1px solid #e0dcd3;">'
        '<thead><tr style="background:#faf8f4;">'
        '<th style="padding:8px 10px;text-align:left;font-size:12px;color:#525552;border-bottom:1px solid #e0dcd3;">Product</th>'
        '<th style="padding:8px 10px;text-align:center;font-size:12px;color:#525552;border-bottom:1px solid #e0dcd3;">Qty</th>'
        '<th style="padding:8px 10px;text-align:right;font-size:12px;color:#525552;border-bottom:1px solid #e0dcd3;">Subtotal</th>'
        '</tr></thead>'
        f'<tbody>{items_html}</tbody>'
        '</table>'
        f'<p style="font-size:15px;font-weight:700;color:#141615;text-align:right;margin:0;">Final Order Total: &#8377;{order.total:.2f}</p>'
        '</div>'
    )


def _render_order_text(*, heading, intro, detail_rows, items, order):
    lines = [
        heading,
        '=' * len(heading),
        intro,
        '',
        *[f'{label}: {value}' for label, value in detail_rows],
        '',
        'Ordered Items:',
        *[
            f'- {item.product_name} ({_format_variant_summary(item)}) x {item.quantity} = Rs. {item.line_subtotal:.2f}'
            for item in items
        ],
        '',
        f'Final Order Total: Rs. {order.total:.2f}',
    ]
    return '\n'.join(lines)


def build_customer_order_email(order, *, event='order_placed'):
    items = list(order.items.all())
    is_paid_event = event == 'payment_captured'

    subject = (
        f'ISRA MOBILES — Payment Confirmed & Order {order.order_number}'
        if is_paid_event
        else f'ISRA MOBILES — Order Confirmation ({order.order_number})'
    )
    heading = (
        'Payment received — your order is confirmed!'
        if is_paid_event
        else 'Thank you for your order with ISRA MOBILES.'
    )
    intro = (
        f'Hi {order.customer_name}, we have confirmed your online payment for order {order.order_number}.'
        if is_paid_event
        else f'Hi {order.customer_name}, we have received your order {order.order_number}. Our team will keep you updated via mobile or account portal.'
    )

    detail_rows = [
        ('Order Number', order.order_number),
        ('Order Status', order.get_order_status_display()),
        ('Payment Method', order.get_payment_method_display()),
        ('Payment Status', order.get_payment_status_display()),
        ('Customer Mobile', f'+91 {order.customer_mobile}'),
        *_build_fulfilment_lines(order),
    ]

    return {
        'subject': subject,
        'text': _render_order_text(
            heading=heading,
            intro=intro,
            detail_rows=detail_rows,
            items=items,
            order=order,
        ),
        'html': _render_order_html(
            eyebrow='ISRA MOBILES // ORDER CONFIRMATION',
            heading=heading,
            intro=intro,
            order=order,
            detail_rows=detail_rows,
            items=items,
        ),
    }


def build_owner_order_email(order, *, event='order_placed', extra_rows=None):
    items = list(order.items.all())
    is_paid_event = event == 'payment_captured'
    is_utr_event = event == 'upi_utr_submitted'

    if is_paid_event:
        status_tag = 'Online Payment Paid'
        subject = f'[New Order · {status_tag}] {order.order_number} · Rs. {order.total:.2f}'
        intro = (
            f'Payment was verified for order {order.order_number}. '
            'Please review fulfilment details below.'
        )
    elif is_utr_event:
        status_tag = 'UPI UTR Submitted · Check Merchant App'
        subject = f'[Action Required · {status_tag}] {order.order_number} · Rs. {order.total:.2f}'
        intro = (
            f'Customer {order.customer_name} submitted a UPI reference / UTR for order '
            f'{order.order_number}. Please verify the actual incoming credit of Rs. {order.total:.2f} '
            'in your merchant account before approving in Django Admin.'
        )
    else:
        status_tag = order.get_fulfilment_method_display()
        subject = f'[New Order · {status_tag}] {order.order_number} · Rs. {order.total:.2f}'
        intro = (
            f'A new {order.get_fulfilment_method_display().lower()} order was placed by '
            f'{order.customer_name}.'
        )

    heading = (
        f'UPI UTR verification needed ({order.order_number})'
        if is_utr_event
        else f'New order received ({order.order_number})'
    )

    detail_rows = [
        ('Order Number', order.order_number),
        ('Customer Name', order.customer_name),
        ('Customer Mobile', f'+91 {order.customer_mobile}'),
        ('Customer Email', get_customer_order_email(order) or 'Not provided'),
        ('Payment Method', order.get_payment_method_display()),
        ('Payment Status', order.get_payment_status_display()),
        *(extra_rows or []),
        *_build_fulfilment_lines(order),
    ]

    return {
        'subject': subject,
        'text': _render_order_text(
            heading=heading,
            intro=intro,
            detail_rows=detail_rows,
            items=items,
            order=order,
        ),
        'html': _render_order_html(
            eyebrow='ISRA MOBILES // NEW ORDER ALERT',
            heading=heading,
            intro=intro,
            order=order,
            detail_rows=detail_rows,
            items=items,
        ),
    }


def send_order_emails(order_id, *, event='order_placed', extra_rows=None):
    """Deliver order emails safely to both customer and shop owner without breaking checkout."""
    order = (
        Order.objects
        .select_related('customer')
        .prefetch_related('items')
        .filter(pk=order_id)
        .first()
    )
    if order is None:
        return {'customer_sent': False, 'owner_sent_count': 0}

    try:
        provider = get_email_otp_provider()
    except EmailDeliveryError as exc:
        logger.warning('Order email provider unavailable for %s: %s', order.order_number, exc)
        return {'customer_sent': False, 'owner_sent_count': 0}

    customer_sent = False
    owner_sent_count = 0

    customer_email = get_customer_order_email(order)
    if customer_email and event != 'upi_utr_submitted':
        customer_msg = build_customer_order_email(order, event=event)
        try:
            provider.send_email(
                to=customer_email,
                subject=customer_msg['subject'],
                text=customer_msg['text'],
                html=customer_msg['html'],
                metadata={
                    'kind': 'order_customer',
                    'order_number': order.order_number,
                    'event': event,
                },
            )
            customer_sent = True
        except Exception as exc:
            logger.warning(
                'Failed sending customer order email for %s: %s',
                order.order_number,
                exc,
            )

    owner_emails = get_shop_owner_emails()
    if owner_emails:
        owner_msg = build_owner_order_email(order, event=event, extra_rows=extra_rows)
        for owner_email in owner_emails:
            try:
                provider.send_email(
                    to=owner_email,
                    subject=owner_msg['subject'],
                    text=owner_msg['text'],
                    html=owner_msg['html'],
                    metadata={
                        'kind': 'order_owner',
                        'order_number': order.order_number,
                        'event': event,
                    },
                )
                owner_sent_count += 1
            except Exception as exc:
                logger.warning(
                    'Failed sending shop owner order email for %s: %s',
                    order.order_number,
                    exc,
                )

    return {
        'customer_sent': customer_sent,
        'owner_sent_count': owner_sent_count,
    }
