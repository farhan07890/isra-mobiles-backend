from django.contrib import admin
from .models import PaymentAttempt, WebhookEvent


@admin.register(PaymentAttempt)
class PaymentAttemptAdmin(admin.ModelAdmin):
    list_display = (
        'reference',
        'order_number',
        'gateway',
        'amount',
        'currency',
        'status',
        'gateway_order_id',
        'gateway_payment_id',
        'verified_via',
        'created_at',
    )
    list_filter = ('gateway', 'status', 'currency', 'verified_via', 'created_at')
    search_fields = (
        'reference',
        'order__order_number',
        'gateway_order_id',
        'gateway_payment_id',
    )
    list_select_related = ('order',)
    readonly_fields = (
        'reference',
        'order',
        'gateway',
        'gateway_order_id',
        'gateway_payment_id',
        'amount',
        'amount_paise',
        'currency',
        'status',
        'failure_code',
        'failure_reason',
        'verified_via',
        'verified_at',
        'created_at',
        'updated_at',
    )
    actions = None

    @admin.display(description='Order', ordering='order__order_number')
    def order_number(self, obj):
        return obj.order.order_number

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WebhookEvent)
class WebhookEventAdmin(admin.ModelAdmin):
    list_display = (
        'created_at',
        'gateway',
        'event_type',
        'event_id',
        'processing_status',
        'gateway_order_id',
        'gateway_payment_id',
        'note',
    )
    list_filter = ('gateway', 'event_type', 'processing_status', 'created_at')
    search_fields = (
        'event_id',
        'gateway_order_id',
        'gateway_payment_id',
        'payment_attempt__reference',
        'payment_attempt__order__order_number',
    )
    list_select_related = ('payment_attempt', 'payment_attempt__order')
    readonly_fields = (
        'gateway',
        'event_id',
        'event_type',
        'gateway_order_id',
        'gateway_payment_id',
        'payment_attempt',
        'processing_status',
        'note',
        'created_at',
    )
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
