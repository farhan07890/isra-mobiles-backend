from django.core.management.base import BaseCommand
from django.utils import timezone
from orders.models import Order
from payments.models import PaymentAttempt
from payments.services import expire_unpaid_order


class Command(BaseCommand):
    help = (
        'Cancel unpaid online orders whose payment window has expired '
        'and release their reserved stock.'
    )

    def handle(self, *args, **options):
        now = timezone.now()
        expired_orders = (
            Order.objects
            .filter(
                payment_method__in=[
                    Order.PaymentMethod.RAZORPAY,
                    Order.PaymentMethod.UPI_QR,
                ],
                order_status=Order.OrderStatus.PENDING,
                payment_status__in=[
                    Order.PaymentStatus.PENDING,
                    Order.PaymentStatus.FAILED,
                ],
                stock_state=Order.StockState.RESERVED,
                payment_expires_at__isnull=False,
                payment_expires_at__lte=now,
            )
            .exclude(payment_attempts__status=PaymentAttempt.Status.CAPTURED)
            .exclude(
                manual_upi_payments__status__in=[
                    'verified',
                    'needs_recovery',
                ]
            )
            .order_by('id')
        )

        cancelled_count = 0
        for order in expired_orders:
            if expire_unpaid_order(order):
                cancelled_count += 1

        self.stdout.write(
            self.style.SUCCESS(
                f'Expired and released stock for {cancelled_count} unpaid online order(s).'
            )
        )
