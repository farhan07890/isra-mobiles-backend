from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from inventory.services import (
    deduct_reserved_stock_for_order,
    release_reserved_stock_for_order,
)
from notifications.services import notify_order_status_changed
from .models import Order, OrderStatusHistory

HOME_DELIVERY_TRANSITIONS = {
    Order.OrderStatus.PENDING: (
        Order.OrderStatus.CONFIRMED,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.CONFIRMED: (
        Order.OrderStatus.PROCESSING,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.PROCESSING: (
        Order.OrderStatus.SHIPPED,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.SHIPPED: (
        Order.OrderStatus.DELIVERED,
    ),
    Order.OrderStatus.DELIVERED: (),
    Order.OrderStatus.CANCELLED: (),
}

STORE_PICKUP_TRANSITIONS = {
    Order.OrderStatus.PENDING: (
        Order.OrderStatus.CONFIRMED,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.CONFIRMED: (
        Order.OrderStatus.PROCESSING,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.PROCESSING: (
        Order.OrderStatus.READY_FOR_PICKUP,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.READY_FOR_PICKUP: (
        Order.OrderStatus.PICKED_UP,
        Order.OrderStatus.CANCELLED,
    ),
    Order.OrderStatus.PICKED_UP: (),
    Order.OrderStatus.CANCELLED: (),
}

FULFILMENT_TRANSITION_MAPS = {
    Order.FulfilmentMethod.HOME_DELIVERY: HOME_DELIVERY_TRANSITIONS,
    Order.FulfilmentMethod.STORE_PICKUP: STORE_PICKUP_TRANSITIONS,
}


def get_transition_map_for_order(order):
    return FULFILMENT_TRANSITION_MAPS.get(
        order.fulfilment_method,
        HOME_DELIVERY_TRANSITIONS,
    )


def get_allowed_next_statuses(order):
    transition_map = get_transition_map_for_order(order)
    return list(transition_map.get(order.order_status, ()))


def get_allowed_statuses_for_fulfilment(fulfilment_method):
    transition_map = FULFILMENT_TRANSITION_MAPS.get(
        fulfilment_method,
        HOME_DELIVERY_TRANSITIONS,
    )
    return list(transition_map.keys())


def validate_status_transition(order, new_status):
    valid_choices = {choice[0] for choice in Order.OrderStatus.choices}
    if new_status not in valid_choices:
        raise ValidationError(f'"{new_status}" is not a valid order status.')

    if new_status == order.order_status:
        return

    allowed_for_fulfilment = get_allowed_statuses_for_fulfilment(
        order.fulfilment_method
    )
    if new_status not in allowed_for_fulfilment:
        raise ValidationError(
            f'Status "{Order.OrderStatus(new_status).label}" is not valid for '
            f'{order.get_fulfilment_method_display()} orders.'
        )

    allowed_next = get_allowed_next_statuses(order)
    if new_status not in allowed_next:
        if not allowed_next:
            raise ValidationError(
                f'Orders in "{order.get_order_status_display()}" status '
                'cannot be changed further.'
            )
        allowed_labels = ', '.join(
            Order.OrderStatus(status).label for status in allowed_next
        )
        raise ValidationError(
            f'Cannot transition order from "{order.get_order_status_display()}" '
            f'to "{Order.OrderStatus(new_status).label}". '
            f'Allowed next status(es): {allowed_labels}.'
        )

    if (
        order.payment_method in (
            Order.PaymentMethod.RAZORPAY,
            Order.PaymentMethod.UPI_QR,
        )
        and order.payment_status != Order.PaymentStatus.PAID
        and new_status != Order.OrderStatus.CANCELLED
    ):
        if order.payment_method == Order.PaymentMethod.UPI_QR:
            raise ValidationError(
                'UPI QR orders cannot be confirmed or fulfilled until an authorised '
                'administrator verifies the incoming payment and marks it paid.'
            )
        if order.payment_expires_at and timezone.now() >= order.payment_expires_at:
            raise ValidationError(
                'This unpaid online order has expired and cannot be confirmed or fulfilled. '
                'Cancel it to release reserved stock.'
            )
        raise ValidationError(
            'Online payment orders cannot be confirmed or fulfilled until payment is verified as paid.'
        )


def transition_order_status(
    order,
    new_status,
    *,
    changed_by=None,
    note='',
    is_customer_visible=False,
):
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        if new_status == locked_order.order_status:
            raise ValidationError('Select a different status to record a transition.')

        validate_status_transition(locked_order, new_status)

        previous_status = locked_order.order_status
        locked_order.order_status = new_status
        locked_order.save(update_fields=['order_status', 'updated_at'])

        if new_status == Order.OrderStatus.CANCELLED:
            release_reserved_stock_for_order(
                locked_order,
                user=changed_by,
                reason=note or f'Released reservation on cancellation of order {locked_order.order_number}',
            )
            if locked_order.payment_method == Order.PaymentMethod.UPI_QR:
                from payments.services import expire_manual_upi_for_order

                expire_manual_upi_for_order(
                    locked_order,
                    actor=changed_by,
                    note=note or f'Order {locked_order.order_number} cancelled before payment approval.',
                )
        elif (
            locked_order.fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY
            and new_status == Order.OrderStatus.SHIPPED
        ) or (
            locked_order.fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP
            and new_status == Order.OrderStatus.PICKED_UP
        ):
            deduct_reserved_stock_for_order(
                locked_order,
                user=changed_by,
                reason=note or f'Stock deducted on {new_status.replace("_", " ")} for order {locked_order.order_number}',
            )

        history_entry = OrderStatusHistory.objects.create(
            order=locked_order,
            previous_status=previous_status,
            new_status=new_status,
            changed_by=changed_by,
            note=(note or '').strip(),
            is_customer_visible=bool(is_customer_visible),
        )

        notify_order_status_changed(locked_order, history_entry=history_entry)

    order.order_status = locked_order.order_status
    order.stock_state = locked_order.stock_state
    order.updated_at = locked_order.updated_at
    return locked_order, history_entry
