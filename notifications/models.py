from django.db import models
from django.utils import timezone


class Notification(models.Model):
    """Persistent customer-specific in-app notification."""

    class NotificationType(models.TextChoices):
        ORDER_CONFIRMED = 'order_confirmed', 'Order Confirmed'
        ORDER_PROCESSING = 'order_processing', 'Order Processing'
        ORDER_SHIPPED = 'order_shipped', 'Order Shipped'
        ORDER_READY_FOR_PICKUP = 'order_ready_for_pickup', 'Order Ready for Pickup'
        ORDER_DELIVERED = 'order_delivered', 'Order Delivered'
        ORDER_PICKED_UP = 'order_picked_up', 'Order Picked Up'
        ORDER_CANCELLED = 'order_cancelled', 'Order Cancelled'
        PAYMENT_CAPTURED = 'payment_captured', 'Payment Captured'
        PAYMENT_FAILED = 'payment_failed', 'Payment Failed'

    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.CASCADE,
        related_name='notifications',
    )
    notification_type = models.CharField(
        max_length=40,
        choices=NotificationType.choices,
        db_index=True,
    )
    title = models.CharField(max_length=160)
    message = models.TextField()
    order = models.ForeignKey(
        'orders.Order',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notifications',
    )
    event_key = models.CharField(
        max_length=140,
        unique=True,
        null=True,
        blank=True,
    )
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(
                fields=['customer', '-created_at'],
                name='notif_cust_created_idx',
            ),
            models.Index(
                fields=['customer', 'is_read', '-created_at'],
                name='notif_cust_read_created_idx',
            ),
        ]

    def mark_as_read(self):
        if not self.is_read:
            self.is_read = True
            self.read_at = timezone.now()
            self.save(update_fields=['is_read', 'read_at'])
            return True
        return False

    def __str__(self):
        identity = self.customer.email or self.customer.mobile_number or f'Customer#{self.customer_id}'
        return f'{identity}: {self.title}'
