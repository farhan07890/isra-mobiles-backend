import uuid
from django.db import models
from django.db.models import Q
from django.utils import timezone


def generate_payment_reference():
    date_part = timezone.now().strftime('%Y%m%d')
    for _ in range(10):
        candidate = f'PAY-{date_part}-{uuid.uuid4().hex[:8].upper()}'
        if not PaymentAttempt.objects.filter(reference=candidate).exists():
            return candidate
    return f'PAY-{date_part}-{uuid.uuid4().hex[:12].upper()}'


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
