from collections import defaultdict
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from orders.models import Order
from .models import Inventory, InventoryMovement


def _resolve_staff_user(user):
    if user is None:
        return None
    user_model = get_user_model()
    if isinstance(user, user_model) and getattr(user, 'is_authenticated', False):
        return user
    return None


def _resolve_variant(variant_or_inventory):
    if isinstance(variant_or_inventory, Inventory):
        return variant_or_inventory.variant_id, variant_or_inventory.variant
    return variant_or_inventory.id, variant_or_inventory


def _lock_or_create_inventory(variant_or_inventory):
    variant_id, variant = _resolve_variant(variant_or_inventory)
    inventory = (
        Inventory.objects
        .select_for_update()
        .filter(variant_id=variant_id)
        .first()
    )
    if inventory is None:
        inventory, _ = Inventory.objects.get_or_create(
            variant=variant,
            defaults={
                'on_hand_stock': 0,
                'reserved_stock': 0,
                'is_configured': False,
            },
        )
        inventory = Inventory.objects.select_for_update().get(pk=inventory.pk)
    return inventory


def _record_movement(
    *,
    inventory,
    movement_type,
    quantity,
    on_hand_before,
    reserved_before,
    available_before,
    order=None,
    user=None,
    reason='',
):
    return InventoryMovement.objects.create(
        inventory=inventory,
        variant=inventory.variant,
        movement_type=movement_type,
        quantity=quantity,
        on_hand_before=on_hand_before,
        on_hand_after=inventory.on_hand_stock,
        reserved_before=reserved_before,
        reserved_after=inventory.reserved_stock,
        available_before=available_before,
        available_after=inventory.available_stock,
        order=order,
        created_by=_resolve_staff_user(user),
        reason=(reason or '').strip() or InventoryMovement.MovementType(movement_type).label,
    )


def get_variant_stock_summary(variant):
    """Return customer-safe stock metadata for a catalogue ProductVariant."""
    product = getattr(variant, 'product', None)
    if (
        not getattr(variant, 'is_active', False)
        or (product is not None and not getattr(product, 'is_active', True))
    ):
        return {
            'stock_status': 'out_of_stock',
            'in_stock': False,
            'low_stock': False,
            'available_stock': 0,
        }

    try:
        inventory = variant.inventory
    except Inventory.DoesNotExist:
        inventory = None

    if inventory is None or not inventory.is_configured or inventory.available_stock <= 0:
        return {
            'stock_status': 'out_of_stock',
            'in_stock': False,
            'low_stock': False,
            'available_stock': 0,
        }

    available = inventory.available_stock
    low_stock = available <= inventory.low_stock_threshold
    return {
        'stock_status': 'low_stock' if low_stock else 'in_stock',
        'in_stock': True,
        'low_stock': low_stock,
        'available_stock': available,
    }


def add_stock(variant_or_inventory, quantity, *, user=None, reason=''):
    """Atomically increase physical stock on hand and record an addition movement."""
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
        raise ValidationError('Stock addition quantity must be a positive integer.')

    cleaned_reason = (reason or '').strip() or 'Stock added'

    with transaction.atomic():
        inventory = _lock_or_create_inventory(variant_or_inventory)
        on_hand_before = inventory.on_hand_stock
        reserved_before = inventory.reserved_stock
        available_before = inventory.available_stock

        inventory.on_hand_stock = on_hand_before + quantity
        inventory.is_configured = True
        inventory.full_clean()
        inventory.save(update_fields=['on_hand_stock', 'is_configured', 'updated_at'])

        movement = _record_movement(
            inventory=inventory,
            movement_type=InventoryMovement.MovementType.ADDITION,
            quantity=quantity,
            on_hand_before=on_hand_before,
            reserved_before=reserved_before,
            available_before=available_before,
            user=user,
            reason=cleaned_reason,
        )

    return inventory, movement


def adjust_stock(variant_or_inventory, delta, *, user=None, reason=''):
    """Atomically adjust physical stock on hand with a mandatory audit reason."""
    if not isinstance(delta, int) or isinstance(delta, bool) or delta == 0:
        raise ValidationError('Manual stock adjustment must be a non-zero integer.')

    cleaned_reason = (reason or '').strip()
    if not cleaned_reason:
        raise ValidationError('A reason is required for manual stock adjustments.')

    with transaction.atomic():
        inventory = _lock_or_create_inventory(variant_or_inventory)
        on_hand_before = inventory.on_hand_stock
        reserved_before = inventory.reserved_stock
        available_before = inventory.available_stock

        new_on_hand = on_hand_before + delta
        if new_on_hand < 0:
            raise ValidationError(
                'Adjustment cannot make physical stock on hand negative.'
            )
        if new_on_hand < reserved_before:
            raise ValidationError(
                f'Cannot reduce physical stock below currently reserved stock '
                f'({reserved_before} unit(s) reserved for open orders).'
            )

        inventory.on_hand_stock = new_on_hand
        inventory.is_configured = True
        inventory.full_clean()
        inventory.save(update_fields=['on_hand_stock', 'is_configured', 'updated_at'])

        movement = _record_movement(
            inventory=inventory,
            movement_type=InventoryMovement.MovementType.MANUAL_ADJUSTMENT,
            quantity=delta,
            on_hand_before=on_hand_before,
            reserved_before=reserved_before,
            available_before=available_before,
            user=user,
            reason=cleaned_reason,
        )

    return inventory, movement


def reserve_stock_for_order(order, variant_quantities, *, variants_by_id=None, user=None):
    """Validate and atomically reserve stock for every variant in a new order."""
    if not variant_quantities:
        raise ValidationError('Order must include at least one variant to reserve stock.')

    sorted_variant_ids = sorted(variant_quantities.keys())

    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        if locked_order.stock_state != Order.StockState.NONE:
            raise ValidationError('Stock reservation has already been processed for this order.')

        inventories = (
            Inventory.objects
            .select_for_update()
            .select_related('variant', 'variant__product')
            .filter(variant_id__in=sorted_variant_ids)
            .order_by('variant_id')
        )
        inventories_by_variant_id = {inv.variant_id: inv for inv in inventories}

        insufficient_errors = []
        for variant_id in sorted_variant_ids:
            requested_qty = variant_quantities[variant_id]
            inventory = inventories_by_variant_id.get(variant_id)
            variant = (
                inventory.variant
                if inventory is not None
                else (variants_by_id or {}).get(variant_id)
            )
            variant_label = (
                f'{variant.product.name} ({variant.sku})'
                if variant is not None
                else f'Variant ID {variant_id}'
            )

            if variant is None or not variant.is_active or not variant.product.is_active:
                insufficient_errors.append(
                    f'{variant_label} is inactive or no longer available.'
                )
                continue

            if inventory is None or not inventory.is_configured:
                insufficient_errors.append(
                    f'{variant_label} is currently out of stock.'
                )
                continue

            available = inventory.available_stock
            if available <= 0:
                insufficient_errors.append(
                    f'{variant_label} is out of stock.'
                )
            elif requested_qty > available:
                insufficient_errors.append(
                    f'Only {available} unit(s) available for {variant_label}, '
                    f'but {requested_qty} requested.'
                )

        if insufficient_errors:
            raise ValidationError(insufficient_errors)

        movements = []
        for variant_id in sorted_variant_ids:
            qty = variant_quantities[variant_id]
            inventory = inventories_by_variant_id[variant_id]
            on_hand_before = inventory.on_hand_stock
            reserved_before = inventory.reserved_stock
            available_before = inventory.available_stock

            inventory.reserved_stock = reserved_before + qty
            inventory.full_clean()
            inventory.save(update_fields=['reserved_stock', 'updated_at'])

            movements.append(
                _record_movement(
                    inventory=inventory,
                    movement_type=InventoryMovement.MovementType.RESERVATION,
                    quantity=qty,
                    on_hand_before=on_hand_before,
                    reserved_before=reserved_before,
                    available_before=available_before,
                    order=locked_order,
                    user=user,
                    reason=f'Reserved for order {locked_order.order_number}',
                )
            )

        locked_order.stock_state = Order.StockState.RESERVED
        locked_order.save(update_fields=['stock_state', 'updated_at'])

    order.stock_state = locked_order.stock_state
    order.updated_at = locked_order.updated_at
    return movements


def _collect_order_variant_quantities(order):
    quantities = defaultdict(int)
    for item in order.items.select_related('variant').all():
        if item.variant_id is not None and item.quantity > 0:
            quantities[item.variant_id] += item.quantity
    return dict(quantities)


def release_reserved_stock_for_order(order, *, user=None, reason=''):
    """Release reserved stock once when a reserved order is cancelled."""
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        if locked_order.stock_state != Order.StockState.RESERVED:
            return []

        variant_quantities = _collect_order_variant_quantities(locked_order)
        sorted_variant_ids = sorted(variant_quantities.keys())
        inventories = (
            Inventory.objects
            .select_for_update()
            .select_related('variant', 'variant__product')
            .filter(variant_id__in=sorted_variant_ids)
            .order_by('variant_id')
        )
        inventories_by_variant_id = {inv.variant_id: inv for inv in inventories}

        movements = []
        for variant_id in sorted_variant_ids:
            qty = variant_quantities[variant_id]
            inventory = inventories_by_variant_id.get(variant_id)
            if inventory is None:
                continue

            on_hand_before = inventory.on_hand_stock
            reserved_before = inventory.reserved_stock
            available_before = inventory.available_stock

            if reserved_before < qty:
                raise ValidationError(
                    f'Cannot release {qty} unit(s) for {inventory.variant.sku}; '
                    f'only {reserved_before} unit(s) reserved.'
                )

            inventory.reserved_stock = reserved_before - qty
            inventory.full_clean()
            inventory.save(update_fields=['reserved_stock', 'updated_at'])

            movements.append(
                _record_movement(
                    inventory=inventory,
                    movement_type=InventoryMovement.MovementType.RESERVATION_RELEASE,
                    quantity=qty,
                    on_hand_before=on_hand_before,
                    reserved_before=reserved_before,
                    available_before=available_before,
                    order=locked_order,
                    user=user,
                    reason=(
                        (reason or '').strip()
                        or f'Released reservation for cancelled order {locked_order.order_number}'
                    ),
                )
            )

        locked_order.stock_state = Order.StockState.RELEASED
        locked_order.save(update_fields=['stock_state', 'updated_at'])

    order.stock_state = locked_order.stock_state
    order.updated_at = locked_order.updated_at
    return movements


def deduct_reserved_stock_for_order(order, *, user=None, reason=''):
    """Deduct physical and reserved stock once when an order is dispatched or picked up."""
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        if locked_order.stock_state != Order.StockState.RESERVED:
            return []

        variant_quantities = _collect_order_variant_quantities(locked_order)
        sorted_variant_ids = sorted(variant_quantities.keys())
        inventories = (
            Inventory.objects
            .select_for_update()
            .select_related('variant', 'variant__product')
            .filter(variant_id__in=sorted_variant_ids)
            .order_by('variant_id')
        )
        inventories_by_variant_id = {inv.variant_id: inv for inv in inventories}

        movements = []
        for variant_id in sorted_variant_ids:
            qty = variant_quantities[variant_id]
            inventory = inventories_by_variant_id.get(variant_id)
            if inventory is None:
                continue

            on_hand_before = inventory.on_hand_stock
            reserved_before = inventory.reserved_stock
            available_before = inventory.available_stock

            if reserved_before < qty or on_hand_before < qty:
                raise ValidationError(
                    f'Insufficient reserved or physical stock to deduct {qty} unit(s) '
                    f'for {inventory.variant.sku}.'
                )

            inventory.on_hand_stock = on_hand_before - qty
            inventory.reserved_stock = reserved_before - qty
            inventory.full_clean()
            inventory.save(
                update_fields=['on_hand_stock', 'reserved_stock', 'updated_at']
            )

            movements.append(
                _record_movement(
                    inventory=inventory,
                    movement_type=InventoryMovement.MovementType.SALE_DEDUCTION,
                    quantity=qty,
                    on_hand_before=on_hand_before,
                    reserved_before=reserved_before,
                    available_before=available_before,
                    order=locked_order,
                    user=user,
                    reason=(
                        (reason or '').strip()
                        or f'Stock deducted for order {locked_order.order_number}'
                    ),
                )
            )

        locked_order.stock_state = Order.StockState.DEDUCTED
        locked_order.save(update_fields=['stock_state', 'updated_at'])

    order.stock_state = locked_order.stock_state
    order.updated_at = locked_order.updated_at
    return movements
