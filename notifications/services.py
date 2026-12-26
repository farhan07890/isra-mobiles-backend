from .channels import get_enabled_notification_channels
from .models import Notification

ORDER_STATUS_NOTIFICATION_SPECS = {
    'confirmed': (
        Notification.NotificationType.ORDER_CONFIRMED,
        'Order {order_number} confirmed',
        'Your order {order_number} has been confirmed and queued for preparation.',
    ),
    'processing': (
        Notification.NotificationType.ORDER_PROCESSING,
        'Order {order_number} is being processed',
        'Your order {order_number} is currently being inspected and packed.',
    ),
    'shipped': (
        Notification.NotificationType.ORDER_SHIPPED,
        'Order {order_number} shipped',
        'Your order {order_number} has been dispatched for home delivery.',
    ),
    'ready_for_pickup': (
        Notification.NotificationType.ORDER_READY_FOR_PICKUP,
        'Order {order_number} ready for pickup',
        'Your order {order_number} is packed and ready for collection at ISRA MOBILES.',
    ),
    'delivered': (
        Notification.NotificationType.ORDER_DELIVERED,
        'Order {order_number} delivered',
        'Your order {order_number} has been delivered. Thank you for shopping with ISRA MOBILES.',
    ),
    'picked_up': (
        Notification.NotificationType.ORDER_PICKED_UP,
        'Order {order_number} picked up',
        'Your order {order_number} has been collected from ISRA MOBILES.',
    ),
    'cancelled': (
        Notification.NotificationType.ORDER_CANCELLED,
        'Order {order_number} cancelled',
        'Your order {order_number} has been cancelled.',
    ),
}


def dispatch_customer_notification(
    *,
    customer,
    notification_type,
    title,
    message,
    order=None,
    event_key=None,
):
    """Send a notification across configured channels only for valid active customers."""
    if customer is None or not getattr(customer, 'is_active', False):
        return []

    delivered = []
    for channel in get_enabled_notification_channels():
        result = channel.deliver(
            customer=customer,
            notification_type=notification_type,
            title=title,
            message=message,
            order=order,
            event_key=event_key,
        )
        if result is not None:
            delivered.append(result)
    return delivered


def notify_order_status_changed(order, *, history_entry=None):
    """Create customer-safe notification on order status transitions (never for guests or internal notes)."""
    customer = getattr(order, 'customer', None)
    if customer is None or not getattr(customer, 'is_active', False):
        return []

    spec = ORDER_STATUS_NOTIFICATION_SPECS.get(order.order_status)
    if spec is None:
        return []

    notification_type, title_tmpl, default_msg_tmpl = spec
    title = title_tmpl.format(order_number=order.order_number)
    message = default_msg_tmpl.format(order_number=order.order_number)

    if (
        history_entry is not None
        and getattr(history_entry, 'is_customer_visible', False)
        and (getattr(history_entry, 'note', '') or '').strip()
    ):
        safe_note = history_entry.note.strip()
        message = f'{message} Note: {safe_note}'

    return dispatch_customer_notification(
        customer=customer,
        notification_type=notification_type,
        title=title,
        message=message,
        order=order,
        event_key=f'order_status:{order.id}:{order.order_status}',
    )


def notify_payment_captured(order):
    """Notify customer once when an online payment is confirmed captured (without sensitive payment details)."""
    customer = getattr(order, 'customer', None)
    if customer is None or not getattr(customer, 'is_active', False):
        return []

    return dispatch_customer_notification(
        customer=customer,
        notification_type=Notification.NotificationType.PAYMENT_CAPTURED,
        title=f'Payment received for order {order.order_number}',
        message=(
            f'Online payment for order {order.order_number} has been confirmed. '
            'You can follow order progress in My Orders.'
        ),
        order=order,
        event_key=f'payment_captured:{order.id}',
    )


def notify_payment_failed(order, attempt):
    """Notify customer safely when an online payment attempt fails (idempotent per attempt)."""
    customer = getattr(order, 'customer', None)
    if customer is None or not getattr(customer, 'is_active', False):
        return []

    attempt_id = getattr(attempt, 'id', None) or 'unknown'
    return dispatch_customer_notification(
        customer=customer,
        notification_type=Notification.NotificationType.PAYMENT_FAILED,
        title=f'Payment unsuccessful for order {order.order_number}',
        message=(
            f'Your online payment attempt for order {order.order_number} did not complete. '
            'Open your order details to retry payment.'
        ),
        order=order,
        event_key=f'payment_failed:{order.id}:{attempt_id}',
    )


def notify_manual_upi_rejected(order, manual_payment):
    """Notify customer safely when a submitted manual UPI reference could not be verified."""
    customer = getattr(order, 'customer', None)
    if customer is None or not getattr(customer, 'is_active', False):
        return []

    submission_id = getattr(manual_payment, 'id', None) or 'unknown'
    reason = (getattr(manual_payment, 'rejection_reason', '') or '').strip()
    suffix = f' Reason: {reason}' if reason else ''
    return dispatch_customer_notification(
        customer=customer,
        notification_type=Notification.NotificationType.PAYMENT_FAILED,
        title=f'UPI payment verification update for {order.order_number}',
        message=(
            f'Your submitted UPI reference for order {order.order_number} could not be matched '
            f'with our merchant statement.{suffix} Open your order details to submit a valid reference.'
        ),
        order=order,
        event_key=f'manual_upi_rejected:{order.id}:{submission_id}',
    )
