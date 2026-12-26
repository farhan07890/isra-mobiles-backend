import hashlib
import hmac
import secrets
import uuid
from django.conf import settings
from django.db import models
from django.utils import timezone


def generate_order_number():
    date_part = timezone.now().strftime('%Y%m%d')
    for _ in range(10):
        candidate = f'IM-{date_part}-{uuid.uuid4().hex[:6].upper()}'
        if not Order.objects.filter(order_number=candidate).exists():
            return candidate
    return f'IM-{date_part}-{uuid.uuid4().hex[:10].upper()}'


class Order(models.Model):
    class FulfilmentMethod(models.TextChoices):
        HOME_DELIVERY = 'home_delivery', 'Home Delivery'
        STORE_PICKUP = 'store_pickup', 'Store Pickup'

    class OrderStatus(models.TextChoices):
        PENDING = 'pending', 'Pending'
        CONFIRMED = 'confirmed', 'Confirmed'
        PROCESSING = 'processing', 'Processing'
        READY_FOR_PICKUP = 'ready_for_pickup', 'Ready for Pickup'
        SHIPPED = 'shipped', 'Shipped'
        DELIVERED = 'delivered', 'Delivered'
        PICKED_UP = 'picked_up', 'Picked Up'
        CANCELLED = 'cancelled', 'Cancelled'

    class PaymentStatus(models.TextChoices):
        PENDING = 'pending', 'Pending'
        PENDING_VERIFICATION = 'pending_verification', 'Pending Verification'
        PAID = 'paid', 'Paid'
        FAILED = 'failed', 'Failed'
        REFUNDED = 'refunded', 'Refunded'

    class PaymentMethod(models.TextChoices):
        PAY_ON_DELIVERY = 'pay_on_delivery', 'Pay on Delivery / Store Pickup'
        RAZORPAY = 'razorpay', 'Online Payment (Razorpay)'
        UPI_QR = 'upi_qr', 'PhonePe / UPI QR (Manual Verification)'

    class StockState(models.TextChoices):
        NONE = 'none', 'No Inventory Reservation'
        RESERVED = 'reserved', 'Stock Reserved'
        RELEASED = 'released', 'Reservation Released'
        DEDUCTED = 'deducted', 'Stock Deducted'

    order_number = models.CharField(
        max_length=32,
        unique=True,
        editable=False,
    )

    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
    )
    customer_name = models.CharField(max_length=150)
    customer_mobile = models.CharField(max_length=15, db_index=True)
    customer_email = models.EmailField(blank=True)

    fulfilment_method = models.CharField(
        max_length=20,
        choices=FulfilmentMethod.choices,
    )
    pickup_location = models.TextField(blank=True)
    pickup_date = models.DateField(null=True, blank=True)
    pickup_time = models.TimeField(null=True, blank=True)
    pickup_note = models.TextField(blank=True)

    building_details = models.CharField(max_length=200, blank=True)
    street_locality = models.CharField(max_length=200, blank=True)
    area = models.CharField(max_length=150, blank=True)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)
    pin_code = models.CharField(max_length=10, blank=True)
    delivery_instructions = models.TextField(blank=True)

    subtotal = models.DecimalField(max_digits=10, decimal_places=2)
    delivery_charge = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )
    total = models.DecimalField(max_digits=10, decimal_places=2)

    order_status = models.CharField(
        max_length=25,
        choices=OrderStatus.choices,
        default=OrderStatus.PENDING,
    )
    payment_status = models.CharField(
        max_length=20,
        choices=PaymentStatus.choices,
        default=PaymentStatus.PENDING,
    )
    payment_method = models.CharField(
        max_length=25,
        choices=PaymentMethod.choices,
        default=PaymentMethod.PAY_ON_DELIVERY,
    )
    payment_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
    )
    guest_access_token_hash = models.CharField(
        max_length=64,
        blank=True,
        editable=False,
    )
    stock_state = models.CharField(
        max_length=20,
        choices=StockState.choices,
        default=StockState.NONE,
        editable=False,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def set_guest_access_token(self):
        raw_token = secrets.token_urlsafe(32)
        self.guest_access_token_hash = hashlib.sha256(
            raw_token.encode('utf-8')
        ).hexdigest()
        return raw_token

    def verify_guest_access_token(self, raw_token):
        if not self.guest_access_token_hash or not raw_token:
            return False
        candidate_hash = hashlib.sha256(
            str(raw_token).strip().encode('utf-8')
        ).hexdigest()
        return hmac.compare_digest(self.guest_access_token_hash, candidate_hash)

    def save(self, *args, **kwargs):
        if not self.order_number:
            self.order_number = generate_order_number()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.order_number} ({self.customer_name})'


class OrderItem(models.Model):
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='items',
    )
    product = models.ForeignKey(
        'catalogue.Product',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_items',
    )
    variant = models.ForeignKey(
        'catalogue.ProductVariant',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_items',
    )

    # Immutable snapshot of product and variant details at order time
    product_name = models.CharField(max_length=200)
    product_slug = models.SlugField(max_length=200, blank=True)
    product_image = models.CharField(max_length=500, blank=True)
    variant_sku = models.CharField(max_length=100)
    variant_attributes = models.JSONField(default=dict, blank=True)

    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField()
    line_subtotal = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f'{self.product_name} ({self.variant_sku}) x {self.quantity}'


class OrderStatusHistory(models.Model):
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='status_history',
    )
    previous_status = models.CharField(
        max_length=25,
        choices=Order.OrderStatus.choices,
        blank=True,
    )
    new_status = models.CharField(
        max_length=25,
        choices=Order.OrderStatus.choices,
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_status_changes',
    )
    note = models.TextField(blank=True)
    is_customer_visible = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        verbose_name_plural = 'Order status histories'

    def set_guest_access_token(self):
        raw_token = secrets.token_urlsafe(32)
        self.guest_access_token_hash = hashlib.sha256(
            raw_token.encode('utf-8')
        ).hexdigest()
        return raw_token

    def verify_guest_access_token(self, raw_token):
        if not self.guest_access_token_hash or not raw_token:
            return False
        candidate_hash = hashlib.sha256(
            str(raw_token).strip().encode('utf-8')
        ).hexdigest()
        return hmac.compare_digest(self.guest_access_token_hash, candidate_hash)

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise ValueError(
                'OrderStatusHistory entries are append-only and cannot be modified.'
            )
        super().save(*args, **kwargs)

    def __str__(self):
        prev = self.previous_status or 'initial'
        return f'{self.order.order_number}: {prev} -> {self.new_status}'
