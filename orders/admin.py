from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError as DjangoValidationError
from payments.models import ManualUPIPayment, PaymentAttempt
from .lifecycle import (
    get_allowed_next_statuses,
    transition_order_status,
    validate_status_transition,
)
from .models import Order, OrderItem, OrderStatusHistory


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = (
        'product',
        'variant',
        'product_name',
        'product_slug',
        'variant_sku',
        'variant_attributes',
        'unit_price',
        'quantity',
        'line_subtotal',
    )
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class OrderStatusHistoryInline(admin.TabularInline):
    model = OrderStatusHistory
    extra = 0
    fields = (
        'created_at',
        'previous_status',
        'new_status',
        'changed_by',
        'is_customer_visible',
        'note',
    )
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class PaymentAttemptInline(admin.TabularInline):
    model = PaymentAttempt
    extra = 0
    fields = (
        'reference',
        'gateway',
        'amount',
        'currency',
        'status',
        'gateway_order_id',
        'gateway_payment_id',
        'verified_via',
        'verified_at',
        'failure_reason',
        'created_at',
    )
    readonly_fields = fields
    can_delete = False
    ordering = ('-created_at', '-id')

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ManualUPIPaymentInline(admin.TabularInline):
    model = ManualUPIPayment
    extra = 0
    fields = (
        'reference',
        'utr_number',
        'expected_amount',
        'currency',
        'status',
        'rejection_reason',
        'reviewed_by',
        'reviewed_at',
        'submitted_at',
    )
    readonly_fields = fields
    can_delete = False
    ordering = ('-submitted_at', '-id')
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class OrderAdminForm(forms.ModelForm):
    status_note = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 2}),
        label='Status update note',
        help_text='Optional note recorded in order status history when changing status.',
    )
    status_note_customer_visible = forms.BooleanField(
        required=False,
        initial=True,
        label='Visible to customer',
        help_text=(
            'Check to show this note on the customer My Orders timeline. '
            'Uncheck for internal admin-only notes.'
        ),
    )

    class Meta:
        model = Order
        fields = (
            'order_status',
            'building_details',
            'street_locality',
            'area',
            'city',
            'state',
            'pin_code',
            'delivery_instructions',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and 'order_status' in self.fields:
            current = self.instance.order_status
            allowed_codes = [current]
            for next_status in get_allowed_next_statuses(self.instance):
                if next_status not in allowed_codes:
                    allowed_codes.append(next_status)
            self.fields['order_status'].choices = [
                (code, Order.OrderStatus(code).label) for code in allowed_codes
            ]

    def clean(self):
        cleaned_data = super().clean()
        if not self.instance or not self.instance.pk:
            return cleaned_data

        original = Order.objects.get(pk=self.instance.pk)
        new_status = cleaned_data.get('order_status')
        note = (cleaned_data.get('status_note') or '').strip()

        if new_status and new_status != original.order_status:
            try:
                validate_status_transition(original, new_status)
            except DjangoValidationError as exc:
                self.add_error('order_status', exc)
        elif note:
            self.add_error(
                'status_note',
                'Select a new order status to attach a status update note.',
            )

        return cleaned_data


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    form = OrderAdminForm
    list_display = (
        'order_number',
        'customer_name',
        'customer_mobile',
        'fulfilment_method',
        'order_status',
        'payment_status',
        'stock_state',
        'total',
        'created_at',
    )
    list_filter = (
        'order_status',
        'payment_status',
        'payment_method',
        'fulfilment_method',
        'pickup_date',
        'created_at',
    )
    search_fields = ('order_number', 'customer_name', 'customer_mobile', 'customer_email')
    readonly_fields = (
        'order_number',
        'customer',
        'customer_name',
        'customer_mobile',
        'customer_email',
        'fulfilment_method',
        'pickup_location',
        'pickup_date',
        'pickup_time',
        'pickup_note',
        'subtotal',
        'delivery_charge',
        'total',
        'payment_method',
        'payment_status',
        'payment_expires_at',
        'stock_state',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        (
            'Order Status & Workflow',
            {
                'fields': (
                    'order_number',
                    'order_status',
                    'status_note',
                    'status_note_customer_visible',
                    'payment_method',
                    'payment_status',
                    'payment_expires_at',
                    'stock_state',
                    'created_at',
                    'updated_at',
                )
            },
        ),
        (
            'Customer Details',
            {
                'fields': (
                    'customer',
                    'customer_name',
                    'customer_mobile',
                    'customer_email',
                )
            },
        ),
        (
            'Fulfilment & Delivery Address',
            {
                'fields': (
                    'fulfilment_method',
                    'pickup_location',
                    'pickup_date',
                    'pickup_time',
                    'pickup_note',
                    'building_details',
                    'street_locality',
                    'area',
                    'city',
                    'state',
                    'pin_code',
                    'delivery_instructions',
                )
            },
        ),
        (
            'Server-Calculated Totals',
            {
                'fields': (
                    'subtotal',
                    'delivery_charge',
                    'total',
                )
            },
        ),
    )
    inlines = [
        OrderItemInline,
        ManualUPIPaymentInline,
        PaymentAttemptInline,
        OrderStatusHistoryInline,
    ]

    def has_add_permission(self, request):
        return False

    def save_model(self, request, obj, form, change):
        if change and obj.pk:
            original_status = (
                Order.objects
                .values_list('order_status', flat=True)
                .get(pk=obj.pk)
            )
            new_status = form.cleaned_data.get('order_status', original_status)
            if new_status != original_status:
                obj.order_status = original_status
                super().save_model(request, obj, form, change)
                transition_order_status(
                    obj,
                    new_status,
                    changed_by=request.user,
                    note=form.cleaned_data.get('status_note', ''),
                    is_customer_visible=form.cleaned_data.get(
                        'status_note_customer_visible',
                        False,
                    ),
                )
                return

        super().save_model(request, obj, form, change)
