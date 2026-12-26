import re
import uuid
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils.text import slugify
from inventory.models import Inventory, InventoryMovement
from orders.models import OrderItem
from .models import Product, ProductVariant


def generate_unique_slug(model_cls, raw_name, *, exclude_pk=None, max_length=50):
    """Build a unique URL slug automatically from a human display name."""
    base = slugify(str(raw_name or '').strip()) or 'item'
    base = base[:max_length].strip('-') or 'item'
    candidate = base
    counter = 2

    while True:
        qs = model_cls.objects.filter(slug__iexact=candidate)
        if exclude_pk is not None:
            qs = qs.exclude(pk=exclude_pk)
        if not qs.exists():
            return candidate
        suffix = f'-{counter}'
        prefix = base[: max(1, max_length - len(suffix))].strip('-') or 'item'
        candidate = f'{prefix}{suffix}'
        counter += 1


def generate_unique_variant_sku(
    *,
    product_name='',
    storage='',
    colour='',
    exclude_pk=None,
    max_length=100,
):
    """Generate a clean readable unique variant SKU when shop owner leaves SKU blank."""
    def _token(raw, limit):
        cleaned = re.sub(r'[^A-Z0-9]+', '', str(raw or '').upper())
        return cleaned[:limit]

    parts = [
        _token(product_name, 6) or 'ISRA',
        _token(storage, 6),
        _token(colour, 4),
    ]
    prefix = '-'.join(p for p in parts if p)

    for _ in range(12):
        suffix = uuid.uuid4().hex[:4].upper()
        candidate = f'{prefix}-{suffix}'[:max_length]
        qs = ProductVariant.objects.filter(sku__iexact=candidate)
        if exclude_pk is not None:
            qs = qs.exclude(pk=exclude_pk)
        if not qs.exists():
            return candidate

    return f'IM-{uuid.uuid4().hex[:10].upper()}'[:max_length]


def get_variant_deletion_blockers(variant):
    """Inspect all order and inventory dependencies before allowing variant deletion."""
    order_items_count = OrderItem.objects.filter(variant=variant).count()
    movement_count = InventoryMovement.objects.filter(
        Q(variant=variant) | Q(inventory__variant=variant)
    ).count()
    active_stock_count = (
        Inventory.objects
        .filter(variant=variant)
        .filter(Q(on_hand_stock__gt=0) | Q(reserved_stock__gt=0))
        .count()
    )

    reasons = []
    if movement_count > 0:
        reasons.append(
            f'Variant "{variant.sku}" has {movement_count} inventory movement audit '
            'record(s) and is protected from deletion. Set it inactive instead.'
        )
    if order_items_count > 0:
        reasons.append(
            f'Variant "{variant.sku}" appears in {order_items_count} customer order '
            'item(s). Set it inactive instead of deleting it.'
        )
    if active_stock_count > 0:
        reasons.append(
            f'Variant "{variant.sku}" still holds physical or reserved stock. '
            'Reconcile stock to zero or set the variant inactive instead.'
        )

    return {
        'can_delete': not reasons,
        'order_items_count': order_items_count,
        'movement_count': movement_count,
        'active_stock_count': active_stock_count,
        'reasons': reasons,
    }


def get_product_deletion_blockers(product):
    """Validate all dependent relationships before permanent product deletion."""
    order_items_count = OrderItem.objects.filter(
        Q(product=product) | Q(variant__product=product)
    ).count()
    movement_count = InventoryMovement.objects.filter(
        Q(variant__product=product) | Q(inventory__variant__product=product)
    ).count()
    active_stock_count = (
        Inventory.objects
        .filter(variant__product=product)
        .filter(Q(on_hand_stock__gt=0) | Q(reserved_stock__gt=0))
        .count()
    )
    active_variant_count = product.variants.filter(is_active=True).count()
    total_variant_count = product.variants.count()

    reasons = []
    if movement_count > 0:
        reasons.append(
            f'This product has {movement_count} protected inventory movement record(s). '
            'Inventory history cannot be deleted — archive the product instead.'
        )
    if order_items_count > 0:
        reasons.append(
            f'This product is referenced by {order_items_count} customer order item(s). '
            'Products with order history cannot be deleted — archive the product instead.'
        )
    if active_stock_count > 0:
        reasons.append(
            'One or more variants still have physical on-hand or reserved stock. '
            'Archive the product instead to preserve inventory balances.'
        )

    return {
        'can_delete': not reasons,
        'order_items_count': order_items_count,
        'movement_count': movement_count,
        'active_stock_count': active_stock_count,
        'active_variant_count': active_variant_count,
        'total_variant_count': total_variant_count,
        'is_archived': not product.is_active and active_variant_count == 0,
        'reasons': reasons,
        'summary_message': ' '.join(reasons),
    }


def archive_product(product):
    """Safely archive a product and deactivate all active variants without altering stock or history."""
    with transaction.atomic():
        locked_product = Product.objects.select_for_update().get(pk=product.pk)
        was_active = locked_product.is_active
        deactivated_variants = (
            ProductVariant.objects
            .filter(product=locked_product, is_active=True)
            .update(is_active=False)
        )
        if was_active:
            locked_product.is_active = False
            locked_product.save(update_fields=['is_active', 'updated_at'])

    product.is_active = False
    return {
        'product_archived': was_active,
        'deactivated_variants': deactivated_variants,
    }


def archive_products(queryset):
    """Archive every selected product and its active variants atomically."""
    products_archived = 0
    variants_deactivated = 0
    with transaction.atomic():
        for product in queryset.select_for_update().order_by('id'):
            res = archive_product(product)
            if res['product_archived']:
                products_archived += 1
            variants_deactivated += res['deactivated_variants']

    return {
        'products_archived': products_archived,
        'variants_deactivated': variants_deactivated,
    }


def delete_product_if_safe(product):
    """Permanently delete a product only after verifying no dependent records exist."""
    with transaction.atomic():
        locked_product = Product.objects.select_for_update().get(pk=product.pk)
        blockers = get_product_deletion_blockers(locked_product)
        if not blockers['can_delete']:
            raise ValidationError(blockers['reasons'])
        return locked_product.delete()
