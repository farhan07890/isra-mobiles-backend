import re
import uuid
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone


_UPI_ID_REGEX = re.compile(r'^[A-Za-z0-9._-]{2,}@[A-Za-z0-9.-]{2,}$')


def generate_payment_reference():
    date_part = timezone.now().strftime('%Y%m%d')
    for _ in range(10):
        candidate = f'PAY-{date_part}-{uuid.uuid4().hex[:8].upper()}'
        if not PaymentAttempt.objects.filter(reference=candidate).exists():
            return candidate
    return f'PAY-{date_part}-{uuid.uuid4().hex[:12].upper()}'


def generate_manual_upi_reference():
    date_part = timezone.now().strftime('%Y%m%d')
    for _ in range(10):
        candidate = f'UPI-{date_part}-{uuid.uuid4().hex[:8].upper()}'
        if not ManualUPIPayment.objects.filter(reference=candidate).exists():
            return candidate
    return f'UPI-{date_part}-{uuid.uuid4().hex[:12].upper()}'


class PaymentAttempt(models.Model):
    """Tracks individual online payment gateway attempts for an order."""

    class Gateway(models.TextChoices):
        RAZORPAY = 'razorpay', 'Razorpay'

    class Status(models.TextChoices):
        CREATED = 'created', 'Created'
        AUTHORIZED = 'authorized', 'Authorized (Awaiting Capture)'
        CAPTURED = 'captured', 'Captured'
        FAILED = 'failed', 'Failed'
        EXPIRED = 'expired', 'Expired'
        NEEDS_RECOVERY = 'needs_recovery', 'Captured After Expiry (Recovery Needed)'

    reference = models.CharField(
        max_length=40,
        unique=True,
        editable=False,
    )
    order = models.ForeignKey(
        'orders.Order',
        on_delete=models.CASCADE,
        related_name='payment_attempts',
    )
    gateway = models.CharField(
        max_length=25,
        choices=Gateway.choices,
        default=Gateway.RAZORPAY,
        db_index=True,
    )
    gateway_order_id = models.CharField(
        max_length=100,
        unique=True,
        null=True,
        blank=True,
    )
    gateway_payment_id = models.CharField(
        max_length=100,
        unique=True,
        null=True,
        blank=True,
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    amount_paise = models.PositiveIntegerField()
    currency = models.CharField(max_length=10, default='INR')
    status = models.CharField(
        max_length=25,
        choices=Status.choices,
        default=Status.CREATED,
        db_index=True,
    )
    failure_code = models.CharField(max_length=80, blank=True)
    failure_reason = models.TextField(blank=True)
    verified_via = models.CharField(max_length=30, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['order', '-created_at'], name='pay_attempt_order_created_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['order'],
                condition=Q(status='created'),
                name='unique_active_created_attempt_per_order',
            ),
            models.CheckConstraint(
                condition=Q(amount_paise__gt=0),
                name='payment_attempt_amount_paise_positive',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = generate_payment_reference()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.reference} ({self.order.order_number} · {self.status})'


class WebhookEvent(models.Model):
    """Stores processed gateway webhook event IDs cleanly for idempotency."""

    class ProcessingStatus(models.TextChoices):
        RECEIVED = 'received', 'Received'
        PROCESSED = 'processed', 'Processed'
        IGNORED = 'ignored', 'Ignored'
        FAILED = 'failed', 'Failed'

    gateway = models.CharField(
        max_length=25,
        choices=PaymentAttempt.Gateway.choices,
        default=PaymentAttempt.Gateway.RAZORPAY,
    )
    event_id = models.CharField(max_length=120, unique=True)
    event_type = models.CharField(max_length=80, db_index=True)
    gateway_order_id = models.CharField(max_length=100, blank=True, db_index=True)
    gateway_payment_id = models.CharField(max_length=100, blank=True, db_index=True)
    payment_attempt = models.ForeignKey(
        PaymentAttempt,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='webhook_events',
    )
    processing_status = models.CharField(
        max_length=20,
        choices=ProcessingStatus.choices,
        default=ProcessingStatus.RECEIVED,
    )
    note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'{self.gateway}:{self.event_type} ({self.event_id})'


class MerchantUPIQRConfig(models.Model):
    """Dynamic PhonePe / UPI Merchant QR configuration managed via Django Admin and Cloudinary."""

    label = models.CharField(
        max_length=100,
        default='Primary PhonePe Merchant QR',
        help_text='Internal label to identify this merchant QR setup in Django Admin.',
    )
    merchant_name = models.CharField(
        max_length=120,
        help_text='Display name shown to customers alongside the PhonePe / UPI QR.',
    )
    upi_id = models.CharField(
        max_length=120,
        blank=True,
        verbose_name='Merchant UPI ID (VPA)',
        help_text='Optional business UPI ID / VPA (e.g. merchant@ybl). Avoid personal phone-number VPAs.',
    )
    qr_image = models.ImageField(
        upload_to='payment_qr/',
        help_text='Merchant PhonePe / UPI QR image stored cleanly in configured media storage (Cloudinary in production).',
    )
    instructions = models.TextField(
        blank=True,
        default=(
            'Scan the PhonePe / UPI Merchant QR or pay to the Merchant UPI ID for the exact '
            'Order Total, then submit your payment reference / UTR below. Orders stay Pending '
            'Verification until checked against our merchant account.'
        ),
    )
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text='Only one active configuration is shown at checkout. Saving this as active deactivates other entries.',
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='updated_upi_qr_configs',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_active', '-updated_at', '-id']
        verbose_name = 'Merchant UPI QR Config'
        verbose_name_plural = 'Merchant UPI QR Configs'

    def clean(self):
        errors = {}
        self.merchant_name = (self.merchant_name or '').strip()
        self.upi_id = (self.upi_id or '').strip()
        self.label = (self.label or '').strip() or 'Primary PhonePe Merchant QR'
        self.instructions = (self.instructions or '').strip()

        if self.is_active and not self.merchant_name:
            errors['merchant_name'] = 'Merchant display name is required for an active QR config.'
        if self.is_active and not self.qr_image:
            errors['qr_image'] = 'Upload a merchant QR image before activating UPI QR checkout.'
        if self.upi_id and not _UPI_ID_REGEX.fullmatch(self.upi_id):
            errors['upi_id'] = 'Enter a valid UPI ID format (for example: isramobiles@ybl).'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.merchant_name = (self.merchant_name or '').strip()
        self.upi_id = (self.upi_id or '').strip()
        self.label = (self.label or '').strip() or 'Primary PhonePe Merchant QR'
        self.instructions = (self.instructions or '').strip()

        with transaction.atomic():
            if self.is_active:
                qs = MerchantUPIQRConfig.objects.filter(is_active=True)
                if self.pk:
                    qs = qs.exclude(pk=self.pk)
                qs.update(is_active=False)
            super().save(*args, **kwargs)

    def __str__(self):
        state = 'Active' if self.is_active else 'Inactive'
        return f'{self.label} · {self.merchant_name or "Unset"} ({state})'


class ManualUPIPayment(models.Model):
    """Stores customer-submitted UTR references for manual merchant reconciliation."""

    class Status(models.TextChoices):
        PENDING_VERIFICATION = 'pending_verification', 'Pending Verification'
        VERIFIED = 'verified', 'Verified & Approved'
        REJECTED = 'rejected', 'Rejected'
        EXPIRED = 'expired', 'Expired'
        NEEDS_RECOVERY = 'needs_recovery', 'Late Payment (Recovery Needed)'
        RECOVERY_RESOLVED = 'recovery_resolved', 'Late Payment Recovery Resolved'

    reference = models.CharField(
        max_length=40,
        unique=True,
        editable=False,
    )
    order = models.ForeignKey(
        'orders.Order',
        on_delete=models.CASCADE,
        related_name='manual_upi_payments',
    )
    merchant_qr_config = models.ForeignKey(
        MerchantUPIQRConfig,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='submissions',
    )
    merchant_name_snapshot = models.CharField(max_length=120, blank=True)
    merchant_upi_id_snapshot = models.CharField(max_length=120, blank=True)
    utr_number = models.CharField(max_length=64, db_index=True)
    expected_amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=10, default='INR')
    payer_note = models.CharField(max_length=255, blank=True)
    status = models.CharField(
        max_length=25,
        choices=Status.choices,
        default=Status.PENDING_VERIFICATION,
        db_index=True,
    )
    rejection_reason = models.CharField(max_length=255, blank=True)
    review_note = models.TextField(
        blank=True,
        help_text='Internal administrator reconciliation note (never exposed to customers).',
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_upi_payments',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-submitted_at', '-id']
        verbose_name = 'Manual UPI / PhonePe Payment'
        verbose_name_plural = 'Manual UPI / PhonePe Payments'
        indexes = [
            models.Index(fields=['order', '-submitted_at'], name='manual_upi_order_sub_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['utr_number'],
                condition=Q(
                    status__in=[
                        'pending_verification',
                        'verified',
                        'needs_recovery',
                    ]
                ),
                name='unique_active_or_verified_manual_upi_utr',
            ),
            models.UniqueConstraint(
                fields=['order'],
                condition=Q(status='pending_verification'),
                name='unique_pending_manual_upi_per_order',
            ),
            models.CheckConstraint(
                condition=Q(expected_amount__gt=0),
                name='manual_upi_expected_amount_positive',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = generate_manual_upi_reference()
        self.utr_number = re.sub(r'\s+', '', str(self.utr_number or '')).upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.reference} · {self.order.order_number} · {self.utr_number} ({self.status})'


class ManualUPIPaymentAuditLog(models.Model):
    """Append-only audit trail for manual UPI UTR submissions and admin verification actions."""

    class Action(models.TextChoices):
        UTR_SUBMITTED = 'utr_submitted', 'Customer Submitted UTR'
        APPROVED_PAID = 'approved_paid', 'Admin Verified & Marked Paid'
        REJECTED = 'rejected', 'Admin Rejected UTR'
        EXPIRED = 'expired', 'Marked Expired / Cancelled'
        RECOVERY_FLAGGED = 'recovery_flagged', 'Flagged Late Payment for Manual Recovery'
        RECOVERY_RESOLVED = 'recovery_resolved', 'Admin Resolved Late Payment Recovery'

    manual_payment = models.ForeignKey(
        ManualUPIPayment,
        on_delete=models.CASCADE,
        related_name='audit_logs',
    )
    order = models.ForeignKey(
        'orders.Order',
        on_delete=models.CASCADE,
        related_name='upi_audit_logs',
    )
    action = models.CharField(
        max_length=30,
        choices=Action.choices,
        db_index=True,
    )
    previous_status = models.CharField(
        max_length=25,
        choices=ManualUPIPayment.Status.choices,
        blank=True,
    )
    new_status = models.CharField(
        max_length=25,
        choices=ManualUPIPayment.Status.choices,
    )
    utr_snapshot = models.CharField(max_length=64)
    expected_amount = models.DecimalField(max_digits=10, decimal_places=2)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='upi_payment_audit_events',
    )
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['created_at', 'id']
        verbose_name = 'Manual UPI Audit Log'
        verbose_name_plural = 'Manual UPI Audit Logs'

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise ValueError(
                'ManualUPIPaymentAuditLog entries are append-only and cannot be modified.'
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.order.order_number} · {self.action} · {self.utr_snapshot}'
