from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.html import format_html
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
    fields = (
        'item_photo',
        'product_name',
        'variant_summary',
        'variant_sku',
        'unit_price',
        'quantity',
        'line_subtotal',
    )
    readonly_fields = fields
    can_delete = False

    @admin.display(description='Photo')
    def item_photo(self, obj):
        if obj and obj.product_image:
            return format_html(
                '<img src="{}" alt="{}" style="width:40px;height:40px;object-fit:contain;border:1px solid #d5d0c5;background:#fff;" />',
                obj.product_image,
                obj.product_name,
            )
        return '—'

    @admin.display(description='Option / Spec')
    def variant_summary(self, obj):
        attrs = obj.variant_attributes if isinstance(obj.variant_attributes, dict) else {}
        parts = [f'{k}: {v}' for k, v in attrs.items() if v not in (None, '')]
        return ', '.join(parts) if parts else 'Standard'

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
        label='Update Note for Customer / Team',
        help_text='Optional message added to order tracking when you change Order Status above.',
    )
    status_note_customer_visible = forms.BooleanField(
        required=False,
        initial=True,
        label='Show this note to the customer',
        help_text=(
            'Keep checked so the customer sees this note in My Orders. '
            'Uncheck if this is an internal desk note.'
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
        labels = {
            'order_status': 'Order Status (Select Next Step)',
        }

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


def _bulk_transition_orders(modeladmin, request, queryset, *, target_status, default_note):
    moved = 0
    for order in queryset:
        try:
            transition_order_status(
                order,
                target_status,
                changed_by=request.user,
                note=default_note,
                is_customer_visible=True,
            )
            moved += 1
        except DjangoValidationError as exc:
            modeladmin.message_user(
                request,
                f'{order.order_number}: {"; ".join(exc.messages)}',
                level=messages.ERROR,
            )

    if moved:
        modeladmin.message_user(
            request,
            f'Updated {moved} order(s) to {Order.OrderStatus(target_status).label}.',
            level=messages.SUCCESS,
        )


@admin.action(description='Confirm selected order(s)')
def confirm_selected_orders(modeladmin, request, queryset):
    _bulk_transition_orders(
        modeladmin,
        request,
        queryset,
        target_status=Order.OrderStatus.CONFIRMED,
        default_note='Order confirmed by store team.',
    )


@admin.action(description='Mark selected order(s) Processing / Packing')
def mark_selected_orders_processing(modeladmin, request, queryset):
    _bulk_transition_orders(
        modeladmin,
        request,
        queryset,
        target_status=Order.OrderStatus.PROCESSING,
        default_note='Order is being packed and prepared.',
    )


@admin.action(description='Mark selected Store Pickup order(s) Ready for Pickup')
def mark_selected_pickup_ready(modeladmin, request, queryset):
    _bulk_transition_orders(
        modeladmin,
        request,
        queryset,
        target_status=Order.OrderStatus.READY_FOR_PICKUP,
        default_note='Order is ready for pickup at ISRA MOBILES.',
    )


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    form = OrderAdminForm
    list_display = (
        'order_number',
        'customer_name',
        'customer_mobile',
        'fulfilment_summary',
        'order_status_badge',
        'payment_status_badge',
        'total_rupees',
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
    actions = [
        confirm_selected_orders,
        mark_selected_orders_processing,
        mark_selected_pickup_ready,
    ]
    readonly_fields = (
        'order_workflow_guide',
        'customer_fulfilment_summary',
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
            'What To Do Next (Store Owner Guide)',
            {
                'fields': (
                    'order_workflow_guide',
                    'customer_fulfilment_summary',
                )
            },
        ),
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
                'classes': ('collapse',),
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
                ),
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

    @admin.display(description='Fulfilment', ordering='fulfilment_method')
    def fulfilment_summary(self, obj):
        if obj.fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP and obj.pickup_date:
            time_str = obj.pickup_time.strftime('%I:%M %p') if obj.pickup_time else ''
            return f'Pickup ({obj.pickup_date.strftime("%d %b")} {time_str})'.strip()
        return obj.get_fulfilment_method_display()

    @admin.display(description='Order Status', ordering='order_status')
    def order_status_badge(self, obj):
        colors = {
            Order.OrderStatus.PENDING: '#8f5714',
            Order.OrderStatus.CONFIRMED: '#0F5C4D',
            Order.OrderStatus.PROCESSING: '#0F5C4D',
            Order.OrderStatus.READY_FOR_PICKUP: '#0F5C4D',
            Order.OrderStatus.SHIPPED: '#0F5C4D',
            Order.OrderStatus.DELIVERED: '#2d6a4f',
            Order.OrderStatus.PICKED_UP: '#2d6a4f',
            Order.OrderStatus.CANCELLED: '#a94442',
        }
        return format_html(
            '<span style="color:{};font-weight:600;">{}</span>',
            colors.get(obj.order_status, '#1c1f1e'),
            obj.get_order_status_display(),
        )

    @admin.display(description='Payment', ordering='payment_status')
    def payment_status_badge(self, obj):
        colors = {
            Order.PaymentStatus.PAID: '#2d6a4f',
            Order.PaymentStatus.PENDING_VERIFICATION: '#8f5714',
            Order.PaymentStatus.FAILED: '#a94442',
            Order.PaymentStatus.REFUNDED: '#686868',
        }
        return format_html(
            '<span style="color:{};font-weight:600;">{}</span>',
            colors.get(obj.payment_status, '#525552'),
            obj.get_payment_status_display(),
        )

    @admin.display(description='Total', ordering='total')
    def total_rupees(self, obj):
        return f'₹{obj.total:,.2f}'

    @admin.display(description='Next Step Guide')
    def order_workflow_guide(self, obj):
        if obj.payment_method == Order.PaymentMethod.UPI_QR:
            recovery_sub = obj.manual_upi_payments.filter(
                status=ManualUPIPayment.Status.NEEDS_RECOVERY
            ).first()
            if recovery_sub:
                return format_html(
                    '<strong>Late UPI Payment Recovery Needed:</strong> Customer submitted UTR <strong>{}</strong> for <strong>₹{}</strong> '
                    'after this order was cancelled or expired (stock reservation already released). Verify the incoming transfer in your '
                    'PhonePe Business App, then click the Manual UPI Payment row below to mark it Refunded or Re-ordered.',
                    recovery_sub.utr_number,
                    obj.total,
                )

            resolved_sub = obj.manual_upi_payments.filter(
                status=ManualUPIPayment.Status.RECOVERY_RESOLVED
            ).first()
            if obj.order_status == Order.OrderStatus.CANCELLED and resolved_sub:
                return format_html(
                    'Order cancelled · Late UPI recovery resolved for UTR <strong>{}</strong>.',
                    resolved_sub.utr_number,
                )

        if obj.order_status in (
            Order.OrderStatus.DELIVERED,
            Order.OrderStatus.PICKED_UP,
            Order.OrderStatus.CANCELLED,
        ):
            return f'Order complete ({obj.get_order_status_display()}).'

        if (
            obj.payment_method == Order.PaymentMethod.UPI_QR
            and obj.payment_status != Order.PaymentStatus.PAID
        ):
            latest_sub = obj.manual_upi_payments.first()
            if (
                latest_sub
                and latest_sub.status == ManualUPIPayment.Status.PENDING_VERIFICATION
            ):
                return format_html(
                    '<strong>Action needed first:</strong> Customer submitted UTR <strong>{}</strong> for <strong>₹{}</strong>. '
                    'Check your PhonePe Business App, then click the Manual UPI Payment row below to Verify & Mark Paid (or Cancel above).',
                    latest_sub.utr_number,
                    obj.total,
                )
            if latest_sub and latest_sub.status == ManualUPIPayment.Status.REJECTED:
                return format_html(
                    '<strong>Previous UTR rejected ({}):</strong> Waiting for customer to submit a valid UTR for <strong>₹{}</strong>. '
                    'Reserved stock remains held while this order stays active; you can Cancel above to release stock.',
                    latest_sub.utr_number,
                    obj.total,
                )
            return format_html(
                '<strong>Waiting for customer payment:</strong> Customer chose PhonePe QR for <strong>₹{}</strong> '
                'and has not submitted a UTR yet. You can only Cancel this order until payment is verified.',
                obj.total,
            )

        if (
            obj.payment_method == Order.PaymentMethod.RAZORPAY
            and obj.payment_status != Order.PaymentStatus.PAID
        ):
            return 'Online Razorpay payment is not yet Paid. Wait for verified payment or Cancel to release reserved stock.'

        next_labels = ', '.join(
            Order.OrderStatus(code).label for code in get_allowed_next_statuses(obj)
        )
        return format_html(
            'Ready to progress. Choose the next Order Status below (<strong>{}</strong>) and click Save.',
            next_labels or 'None',
        )

    @admin.display(description='Customer & Fulfilment At-a-Glance')
    def customer_fulfilment_summary(self, obj):
        contact = f'{obj.customer_name} · +91 {obj.customer_mobile}'
        if obj.customer_email:
            contact = f'{contact} · {obj.customer_email}'

        if obj.fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP:
            date_str = obj.pickup_date.strftime('%d %b %Y') if obj.pickup_date else 'Not specified'
            time_str = obj.pickup_time.strftime('%I:%M %p') if obj.pickup_time else 'Not specified'
            note_part = f' | Note: {obj.pickup_note}' if obj.pickup_note else ''
            return f'{contact} | Store Pickup on {date_str} at {time_str}{note_part}'

        address = ', '.join(
            p for p in (obj.building_details, obj.street_locality, obj.area, obj.city, obj.state) if p
        )
        return f'{contact} | Deliver to: {address} (PIN: {obj.pin_code})'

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
