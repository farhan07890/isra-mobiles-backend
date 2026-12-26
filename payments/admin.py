from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.utils.html import format_html
from .models import (
    ManualUPIPayment,
    ManualUPIPaymentAuditLog,
    MerchantUPIQRConfig,
    PaymentAttempt,
    WebhookEvent,
)
from .services import (
    PaymentStateError,
    approve_manual_upi_payment,
    reject_manual_upi_payment,
)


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


@admin.register(MerchantUPIQRConfig)
class MerchantUPIQRConfigAdmin(admin.ModelAdmin):
    list_display = (
        'label',
        'merchant_name',
        'upi_id',
        'is_active',
        'qr_thumbnail',
        'updated_at',
        'updated_by',
    )
    list_filter = ('is_active', 'updated_at')
    search_fields = ('label', 'merchant_name', 'upi_id')
    readonly_fields = ('qr_preview', 'updated_by', 'created_at', 'updated_at')
    fields = (
        'label',
        'merchant_name',
        'upi_id',
        'qr_image',
        'qr_preview',
        'instructions',
        'is_active',
        'updated_by',
        'created_at',
        'updated_at',
    )

    @admin.display(description='QR Preview')
    def qr_thumbnail(self, obj):
        if obj.qr_image:
            return format_html(
                '<img src="{}" alt="QR" style="width:42px;height:42px;object-fit:contain;border:1px solid #d5d0c5;background:#fff;" />',
                obj.qr_image.url,
            )
        return 'No image'

    @admin.display(description='Current QR Image Preview')
    def qr_preview(self, obj):
        if obj and obj.qr_image:
            return format_html(
                '<img src="{}" alt="Merchant QR" style="max-width:220px;max-height:220px;object-fit:contain;border:1px solid #d5d0c5;padding:6px;background:#fff;" />',
                obj.qr_image.url,
            )
        return 'Upload a PhonePe / UPI QR image above and save.'

    def save_model(self, request, obj, form, change):
        obj.updated_by = request.user
        super().save_model(request, obj, form, change)


class ManualUPIPaymentAuditLogInline(admin.TabularInline):
    model = ManualUPIPaymentAuditLog
    extra = 0
    fields = (
        'created_at',
        'action',
        'previous_status',
        'new_status',
        'utr_snapshot',
        'expected_amount',
        'actor',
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


class ManualUPIPaymentAdminForm(forms.ModelForm):
    DECISION_CHOICES = (
        ('', '— No verification action (save without changing payment status) —'),
        ('approve_paid', 'Verify incoming credit in merchant account & mark Order PAID'),
        ('reject_utr', 'Reject submitted UTR (requires rejection reason below)'),
    )

    verification_decision = forms.ChoiceField(
        choices=DECISION_CHOICES,
        required=False,
        label='Reconciliation Decision',
        help_text=(
            'Only select Approve after confirming the exact amount and UTR inside your '
            'PhonePe Business / bank statement.'
        ),
    )
    reconciliation_note = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 2}),
        label='Admin Audit Note (Internal)',
        help_text='Recorded append-only in ManualUPIPaymentAuditLog.',
    )
    rejection_reason_input = forms.CharField(
        required=False,
        max_length=255,
        label='Customer-Visible Rejection Reason',
        help_text='Required when rejecting a UTR (for example: UTR not found in merchant statement).',
    )

    class Meta:
        model = ManualUPIPayment
        fields = ()

    def clean(self):
        cleaned = super().clean()
        decision = cleaned.get('verification_decision') or ''
        rejection_reason = (cleaned.get('rejection_reason_input') or '').strip()

        if decision and self.instance and self.instance.pk:
            if self.instance.status != ManualUPIPayment.Status.PENDING_VERIFICATION:
                raise DjangoValidationError(
                    'Only Pending Verification submissions can be approved or rejected.'
                )
        if decision == 'reject_utr' and not rejection_reason:
            self.add_error(
                'rejection_reason_input',
                'Provide a rejection reason so the customer knows why verification failed.',
            )
        return cleaned


@admin.action(
    description='Verify selected UPI UTR payment(s) against merchant account & mark PAID'
)
def approve_selected_manual_upi_payments(modeladmin, request, queryset):
    if not (request.user and request.user.is_active and request.user.is_staff):
        raise PermissionDenied('Only active staff administrators can verify payments.')

    approved = 0
    for submission in queryset.select_related('order'):
        try:
            approve_manual_upi_payment(
                submission,
                admin_user=request.user,
                review_note='Approved via Django Admin bulk action after merchant reconciliation.',
            )
            approved += 1
        except (PaymentStateError, PermissionDenied, DjangoValidationError) as exc:
            msg = getattr(exc, 'message', None) or str(exc)
            modeladmin.message_user(
                request,
                f'{submission.reference} ({submission.order.order_number}): {msg}',
                level=messages.ERROR,
            )

    if approved:
        modeladmin.message_user(
            request,
            f'Verified and marked {approved} order payment(s) as PAID.',
            level=messages.SUCCESS,
        )


@admin.register(ManualUPIPayment)
class ManualUPIPaymentAdmin(admin.ModelAdmin):
    form = ManualUPIPaymentAdminForm
    list_display = (
        'reference',
        'order_number',
        'utr_number',
        'expected_amount',
        'status',
        'order_payment_status',
        'submitted_at',
        'reviewed_by',
        'reviewed_at',
    )
    list_filter = ('status', 'submitted_at', 'reviewed_at')
    search_fields = (
        'reference',
        'utr_number',
        'order__order_number',
        'order__customer_mobile',
        'order__customer_name',
    )
    list_select_related = ('order', 'reviewed_by', 'merchant_qr_config')
    readonly_fields = (
        'reference',
        'order',
        'utr_number',
        'expected_amount',
        'currency',
        'status',
        'payer_note',
        'merchant_qr_config',
        'merchant_name_snapshot',
        'merchant_upi_id_snapshot',
        'rejection_reason',
        'review_note',
        'reviewed_by',
        'reviewed_at',
        'submitted_at',
        'updated_at',
    )
    fieldsets = (
        (
            'Submitted Payment Details (Immutable Snapshot)',
            {
                'fields': (
                    'reference',
                    'order',
                    'utr_number',
                    'expected_amount',
                    'currency',
                    'status',
                    'payer_note',
                    'merchant_name_snapshot',
                    'merchant_upi_id_snapshot',
                    'submitted_at',
                )
            },
        ),
        (
            'Authorised Merchant Reconciliation',
            {
                'fields': (
                    'verification_decision',
                    'reconciliation_note',
                    'rejection_reason_input',
                    'rejection_reason',
                    'review_note',
                    'reviewed_by',
                    'reviewed_at',
                    'updated_at',
                )
            },
        ),
    )
    inlines = [ManualUPIPaymentAuditLogInline]
    actions = [approve_selected_manual_upi_payments]

    @admin.display(description='Order', ordering='order__order_number')
    def order_number(self, obj):
        return obj.order.order_number

    @admin.display(description='Order Payment Status', ordering='order__payment_status')
    def order_payment_status(self, obj):
        return obj.order.get_payment_status_display()

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        decision = form.cleaned_data.get('verification_decision') or ''
        note = (form.cleaned_data.get('reconciliation_note') or '').strip()
        rejection_reason = (form.cleaned_data.get('rejection_reason_input') or '').strip()

        if decision == 'approve_paid':
            try:
                updated_submission, _ = approve_manual_upi_payment(
                    obj,
                    admin_user=request.user,
                    review_note=note,
                )
                obj.status = updated_submission.status
                obj.reviewed_by = updated_submission.reviewed_by
                obj.reviewed_at = updated_submission.reviewed_at
                obj.review_note = updated_submission.review_note
                messages.success(
                    request,
                    f'{obj.reference} verified cleanly and order {obj.order.order_number} marked PAID.',
                )
            except (PaymentStateError, PermissionDenied, DjangoValidationError) as exc:
                msg = getattr(exc, 'message', None) or str(exc)
                messages.error(request, msg)
            return

        if decision == 'reject_utr':
            try:
                updated_submission, _ = reject_manual_upi_payment(
                    obj,
                    admin_user=request.user,
                    rejection_reason=rejection_reason,
                    review_note=note,
                )
                obj.status = updated_submission.status
                obj.rejection_reason = updated_submission.rejection_reason
                obj.reviewed_by = updated_submission.reviewed_by
                obj.reviewed_at = updated_submission.reviewed_at
                obj.review_note = updated_submission.review_note
                messages.warning(
                    request,
                    f'{obj.reference} rejected; customer can submit a corrected reference.',
                )
            except (PaymentStateError, PermissionDenied, DjangoValidationError) as exc:
                msg = getattr(exc, 'message', None) or str(exc)
                messages.error(request, msg)
            return

        if note and obj.pk:
            ManualUPIPayment.objects.filter(pk=obj.pk).update(review_note=note)


@admin.register(ManualUPIPaymentAuditLog)
class ManualUPIPaymentAuditLogAdmin(admin.ModelAdmin):
    list_display = (
        'created_at',
        'order_number',
        'action',
        'utr_snapshot',
        'expected_amount',
        'previous_status',
        'new_status',
        'actor',
    )
    list_filter = ('action', 'new_status', 'created_at')
    search_fields = (
        'order__order_number',
        'manual_payment__reference',
        'utr_snapshot',
    )
    list_select_related = ('order', 'manual_payment', 'actor')
    readonly_fields = (
        'manual_payment',
        'order',
        'action',
        'previous_status',
        'new_status',
        'utr_snapshot',
        'expected_amount',
        'actor',
        'note',
        'created_at',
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
