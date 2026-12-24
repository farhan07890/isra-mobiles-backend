from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q


class Inventory(models.Model):
    """Tracks variant-level physical, reserved, and available stock."""

    variant = models.OneToOneField(
        'catalogue.ProductVariant',
        on_delete=models.CASCADE,
        related_name='inventory',
    )
    on_hand_stock = models.PositiveIntegerField(
        default=0,
        help_text='Total physical units currently on hand.',
    )
    reserved_stock = models.PositiveIntegerField(
        default=0,
        help_text='Units reserved for open, unshipped/unpicked orders.',
    )
    low_stock_threshold = models.PositiveIntegerField(
        default=5,
        help_text='Alert threshold when available stock falls at or below this count.',
    )
    is_configured = models.BooleanField(
        default=True,
        help_text=(
            'Indicates whether an administrator has initialized stock '
            'settings for this variant. Unconfigured variants cannot be purchased.'
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['variant__product__name', 'variant__sku']
        verbose_name = 'Inventory record'
        verbose_name_plural = 'Inventory records'
        constraints = [
            models.CheckConstraint(
                condition=Q(on_hand_stock__gte=0),
                name='inventory_on_hand_non_negative',
            ),
            models.CheckConstraint(
                condition=Q(reserved_stock__gte=0),
                name='inventory_reserved_non_negative',
            ),
            models.CheckConstraint(
                condition=Q(reserved_stock__lte=F('on_hand_stock')),
                name='inventory_reserved_lte_on_hand',
            ),
            models.CheckConstraint(
                condition=Q(low_stock_threshold__gte=0),
                name='inventory_low_threshold_non_negative',
            ),
        ]

    @property
    def available_stock(self):
        return max(0, int(self.on_hand_stock) - int(self.reserved_stock))

    @property
    def is_out_of_stock(self):
        return (not self.is_configured) or self.available_stock <= 0

    @property
    def is_low_stock(self):
        return (
            self.is_configured
            and 0 < self.available_stock <= int(self.low_stock_threshold)
        )

    @property
    def needs_attention(self):
        return (
            (not self.is_configured)
            or self.available_stock <= int(self.low_stock_threshold)
        )

    @property
    def stock_status(self):
        if not self.is_configured or self.available_stock <= 0:
            return 'out_of_stock'
        if self.available_stock <= int(self.low_stock_threshold):
            return 'low_stock'
        return 'in_stock'

    def clean(self):
        super().clean()
        errors = {}
        if self.on_hand_stock < 0:
            errors['on_hand_stock'] = 'Physical stock on hand cannot be negative.'
        if self.reserved_stock < 0:
            errors['reserved_stock'] = 'Reserved stock cannot be negative.'
        if self.low_stock_threshold < 0:
            errors['low_stock_threshold'] = 'Low-stock threshold cannot be negative.'
        if self.reserved_stock > self.on_hand_stock:
            errors['reserved_stock'] = (
                'Reserved stock cannot exceed physical stock on hand.'
            )
        if not self.is_configured and (
            self.on_hand_stock > 0 or self.reserved_stock > 0
        ):
            errors['is_configured'] = (
                'Unconfigured inventory records cannot hold positive stock.'
            )
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return (
            f'{self.variant.product.name} ({self.variant.sku}) — '
            f'Available: {self.available_stock}'
        )


class InventoryMovementQuerySet(models.QuerySet):
    """Blocks bulk modification or deletion of historical movement records."""

    def update(self, **kwargs):
        raise ValidationError(
            'Inventory movement records are append-only and cannot be modified.'
        )

    def delete(self):
        raise ValidationError(
            'Inventory movement records are append-only and cannot be deleted.'
        )


class InventoryMovementManager(models.Manager):
    def get_queryset(self):
        return InventoryMovementQuerySet(self.model, using=self._db)


class InventoryMovement(models.Model):
    """Append-only audit ledger of every inventory balance change."""

    class MovementType(models.TextChoices):
        ADDITION = 'addition', 'Stock Addition'
        MANUAL_ADJUSTMENT = 'manual_adjustment', 'Manual Adjustment'
        RESERVATION = 'reservation', 'Order Reservation'
        RESERVATION_RELEASE = 'reservation_release', 'Reservation Release'
        SALE_DEDUCTION = 'sale_deduction', 'Sale Deduction'

    inventory = models.ForeignKey(
        Inventory,
        on_delete=models.PROTECT,
        related_name='movements',
    )
    variant = models.ForeignKey(
        'catalogue.ProductVariant',
        on_delete=models.PROTECT,
        related_name='inventory_movements',
    )
    movement_type = models.CharField(
        max_length=30,
        choices=MovementType.choices,
        db_index=True,
    )
    quantity = models.IntegerField(
        help_text='Quantity moved (signed for manual adjustments).',
    )
    on_hand_before = models.PositiveIntegerField()
    on_hand_after = models.PositiveIntegerField()
    reserved_before = models.PositiveIntegerField()
    reserved_after = models.PositiveIntegerField()
    available_before = models.PositiveIntegerField()
    available_after = models.PositiveIntegerField()
    order = models.ForeignKey(
        'orders.Order',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='inventory_movements',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='inventory_movements',
    )
    reason = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    objects = InventoryMovementManager()

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Inventory movement'
        verbose_name_plural = 'Inventory movements'

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise ValidationError(
                'Inventory movement records are append-only and cannot be modified.'
            )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            'Inventory movement records are append-only and cannot be deleted.'
        )

    def __str__(self):
        return (
            f'{self.variant.sku} · {self.get_movement_type_display()} '
            f'({self.quantity})'
        )
