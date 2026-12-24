from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import F
from django.utils.html import format_html
from catalogue.models import ProductVariant
from .models import Inventory, InventoryMovement
from .services import add_stock, adjust_stock


class LowStockStatusFilter(admin.SimpleListFilter):
    title = 'stock level'
    parameter_name = 'stock_level'

    def lookups(self, request, model_admin):
        return (
            ('low_or_out', 'Low or Out of Stock (needs attention)'),
            ('low_only', 'Low Stock Only'),
            ('out_of_stock', 'Out of Stock'),
            ('unconfigured', 'Unconfigured'),
            ('in_stock', 'Healthy Stock (> threshold)'),
        )

    def queryset(self, request, queryset):
        annotated = queryset.annotate(
            available_qty=F('on_hand_stock') - F('reserved_stock'),
        )
        value = self.value()
        if value == 'low_or_out':
            return (
                annotated.filter(is_configured=False)
                | annotated.filter(available_qty__lte=F('low_stock_threshold'))
            )
        if value == 'low_only':
            return annotated.filter(
                is_configured=True,
                available_qty__gt=0,
                available_qty__lte=F('low_stock_threshold'),
            )
        if value == 'out_of_stock':
            return annotated.filter(is_configured=True, available_qty__lte=0)
        if value == 'unconfigured':
            return annotated.filter(is_configured=False)
        if value == 'in_stock':
            return annotated.filter(
                is_configured=True,
                available_qty__gt=F('low_stock_threshold'),
            )
        return queryset


class InventoryMovementInline(admin.TabularInline):
    model = InventoryMovement
    extra = 0
    fields = (
        'created_at',
        'movement_type',
        'quantity_signed',
        'on_hand_transition',
        'reserved_transition',
        'available_transition',
        'order',
        'created_by',
        'reason',
    )
    readonly_fields = fields
    can_delete = False
    ordering = ('-created_at', '-id')

    @admin.display(description='Qty')
    def quantity_signed(self, obj):
        if obj.movement_type == InventoryMovement.MovementType.ADDITION:
            return f'+{obj.quantity}'
        if obj.movement_type == InventoryMovement.MovementType.MANUAL_ADJUSTMENT:
            return f'{obj.quantity:+d}'
        return str(obj.quantity)

    @admin.display(description='Physical (on hand)')
    def on_hand_transition(self, obj):
        return f'{obj.on_hand_before} -> {obj.on_hand_after}'

    @admin.display(description='Reserved')
    def reserved_transition(self, obj):
        return f'{obj.reserved_before} -> {obj.reserved_after}'

    @admin.display(description='Available')
    def available_transition(self, obj):
        return f'{obj.available_before} -> {obj.available_after}'

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class InventoryAdminForm(forms.ModelForm):
    STOCK_ACTION_CHOICES = (
        ('', 'No stock movement (configuration / threshold only)'),
        ('add', 'Add Stock (+)'),
        ('adjust', 'Manual Stock Adjustment (+ / -)'),
    )

    stock_action = forms.ChoiceField(
        choices=STOCK_ACTION_CHOICES,
        required=False,
        label='Stock action',
        help_text='Select an audited action to change physical stock quantities.',
    )
    quantity_change = forms.IntegerField(
        required=False,
        label='Quantity / Delta',
        help_text=(
            'Enter a positive number to add stock, or a positive/negative '
            'non-zero adjustment (e.g. 5 or -2) for a manual adjustment.'
        ),
    )
    adjustment_reason = forms.CharField(
        required=False,
        max_length=255,
        label='Reason / Note',
        help_text='Mandatory for manual stock adjustments; recommended for stock additions.',
    )

    class Meta:
        model = Inventory
        fields = ('variant', 'low_stock_threshold')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields.pop('variant', None)
        else:
            self.fields['variant'].queryset = (
                ProductVariant.objects
                .select_related('product')
                .filter(inventory__isnull=True)
                .order_by('product__name', 'sku')
            )

    def clean(self):
        cleaned_data = super().clean()
        stock_action = cleaned_data.get('stock_action') or ''
        qty = cleaned_data.get('quantity_change')
        reason = (cleaned_data.get('adjustment_reason') or '').strip()

        if not stock_action:
            if qty is not None:
                self.add_error(
                    'stock_action',
                    'Choose Add Stock or Manual Stock Adjustment to apply this quantity.',
                )
            if reason:
                self.add_error(
                    'stock_action',
                    'Choose a stock action to record this adjustment reason.',
                )
            return cleaned_data

        if qty is None:
            self.add_error('quantity_change', 'Enter a quantity for the selected stock action.')
            return cleaned_data

        current_on_hand = self.instance.on_hand_stock if self.instance.pk else 0
        current_reserved = self.instance.reserved_stock if self.instance.pk else 0

        if stock_action == 'add':
            if qty <= 0:
                self.add_error('quantity_change', 'Stock addition quantity must be greater than zero.')
        elif stock_action == 'adjust':
            if qty == 0:
                self.add_error('quantity_change', 'Manual adjustment cannot be zero.')
            if not reason:
                self.add_error(
                    'adjustment_reason',
                    'A reason is mandatory for manual stock adjustments.',
                )
            projected_on_hand = current_on_hand + qty
            if projected_on_hand < 0:
                self.add_error(
                    'quantity_change',
                    'Adjustment cannot reduce physical stock below zero.',
                )
            elif projected_on_hand < current_reserved:
                self.add_error(
                    'quantity_change',
                    f'Cannot reduce physical stock below reserved stock ({current_reserved}).',
                )

        return cleaned_data


@admin.register(Inventory)
class InventoryAdmin(admin.ModelAdmin):
    form = InventoryAdminForm
    list_display = (
        'product_name',
        'variant_sku',
        'variant_active_status',
        'on_hand_stock',
        'reserved_stock',
        'available_stock_display',
        'low_stock_threshold',
        'stock_health_badge',
        'updated_at',
    )
    list_filter = (LowStockStatusFilter, 'is_configured', 'variant__is_active')
    search_fields = ('variant__product__name', 'variant__sku')
    list_select_related = ('variant', 'variant__product')
    inlines = [InventoryMovementInline]

    def get_readonly_fields(self, request, obj=None):
        fields = [
            'on_hand_stock',
            'reserved_stock',
            'available_stock_display',
            'stock_health_badge',
            'is_configured',
            'updated_at',
        ]
        if obj is not None:
            fields.insert(0, 'variant')
        return fields

    def get_fieldsets(self, request, obj=None):
        variant_field = ('variant',) if obj is not None else ('variant',)
        return (
            (
                'Variant & Stock Balances (Read-Only)',
                {
                    'fields': (
                        *variant_field,
                        'on_hand_stock',
                        'reserved_stock',
                        'available_stock_display',
                        'stock_health_badge',
                        'is_configured',
                        'low_stock_threshold',
                        'updated_at',
                    )
                },
            ),
            (
                'Add or Adjust Stock (Audited)',
                {
                    'fields': (
                        'stock_action',
                        'quantity_change',
                        'adjustment_reason',
                    )
                },
            ),
        )

    @admin.display(description='Product', ordering='variant__product__name')
    def product_name(self, obj):
        return obj.variant.product.name

    @admin.display(description='SKU', ordering='variant__sku')
    def variant_sku(self, obj):
        return obj.variant.sku

    @admin.display(description='Variant Active', boolean=True, ordering='variant__is_active')
    def variant_active_status(self, obj):
        return obj.variant.is_active

    @admin.display(description='Available')
    def available_stock_display(self, obj):
        if not obj.pk:
            return 0
        return obj.available_stock

    @admin.display(description='Stock Health')
    def stock_health_badge(self, obj):
        if not obj.pk:
            return 'New'
        if not obj.is_configured:
            return format_html(
                '<span style="color:#9a5b13;font-weight:600;">Unconfigured (0 purchasable)</span>'
            )
        available = obj.available_stock
        if available <= 0:
            return format_html(
                '<span style="color:#a94442;font-weight:600;">Out of stock</span>'
            )
        if available <= obj.low_stock_threshold:
            return format_html(
                '<span style="color:#9a5b13;font-weight:600;">Low stock ({} left)</span>',
                available,
            )
        return format_html(
            '<span style="color:#2d6a4f;font-weight:600;">In stock ({} available)</span>',
            available,
        )

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        stock_action = form.cleaned_data.get('stock_action') or ''
        qty = form.cleaned_data.get('quantity_change')
        reason = (form.cleaned_data.get('adjustment_reason') or '').strip()

        if change and obj.pk:
            # Never overwrite stock counters from direct model saves.
            persisted = Inventory.objects.get(pk=obj.pk)
            obj.on_hand_stock = persisted.on_hand_stock
            obj.reserved_stock = persisted.reserved_stock
            obj.is_configured = True
            super().save_model(request, obj, form, change)
        else:
            obj.on_hand_stock = 0
            obj.reserved_stock = 0
            obj.is_configured = True
            super().save_model(request, obj, form, change)

        try:
            if stock_action == 'add' and qty:
                _, movement = add_stock(obj, qty, user=request.user, reason=reason)
                messages.success(
                    request,
                    f'Added {qty} unit(s) to {obj.variant.sku}. {movement.on_hand_before} -> {movement.on_hand_after}.',
                )
            elif stock_action == 'adjust' and qty:
                _, movement = adjust_stock(obj, qty, user=request.user, reason=reason)
                messages.success(
                    request,
                    f'Adjusted {obj.variant.sku} by {qty:+d}. {movement.on_hand_before} -> {movement.on_hand_after}.',
                )
        except DjangoValidationError as exc:
            messages.error(request, '; '.join(exc.messages))


@admin.register(InventoryMovement)
class InventoryMovementAdmin(admin.ModelAdmin):
    list_display = (
        'created_at',
        'product_name',
        'variant_sku',
        'movement_type',
        'quantity_display',
        'on_hand_transition',
        'reserved_transition',
        'available_transition',
        'order',
        'created_by',
        'reason',
    )
    list_filter = ('movement_type', 'created_at')
    search_fields = (
        'variant__product__name',
        'variant__sku',
        'order__order_number',
        'reason',
    )
    list_select_related = ('variant', 'variant__product', 'order', 'created_by')
    readonly_fields = (
        'inventory',
        'variant',
        'movement_type',
        'quantity',
        'on_hand_before',
        'on_hand_after',
        'reserved_before',
        'reserved_after',
        'available_before',
        'available_after',
        'order',
        'created_by',
        'reason',
        'created_at',
    )
    actions = None

    @admin.display(description='Product', ordering='variant__product__name')
    def product_name(self, obj):
        return obj.variant.product.name

    @admin.display(description='SKU', ordering='variant__sku')
    def variant_sku(self, obj):
        return obj.variant.sku

    @admin.display(description='Qty')
    def quantity_display(self, obj):
        if obj.movement_type == InventoryMovement.MovementType.ADDITION:
            return f'+{obj.quantity}'
        if obj.movement_type == InventoryMovement.MovementType.MANUAL_ADJUSTMENT:
            return f'{obj.quantity:+d}'
        return str(obj.quantity)

    @admin.display(description='Physical')
    def on_hand_transition(self, obj):
        return f'{obj.on_hand_before} -> {obj.on_hand_after}'

    @admin.display(description='Reserved')
    def reserved_transition(self, obj):
        return f'{obj.reserved_before} -> {obj.reserved_after}'

    @admin.display(description='Available')
    def available_transition(self, obj):
        return f'{obj.available_before} -> {obj.available_after}'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
