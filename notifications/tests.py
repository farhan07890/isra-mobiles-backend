import hashlib
import hmac
import json
from decimal import Decimal
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from catalogue.models import Category, Product, ProductVariant
from customers.models import Customer
from inventory.models import Inventory
from orders.lifecycle import transition_order_status
from orders.models import Order
from payments.gateway import RazorpayGateway
from .models import Notification
from .services import dispatch_customer_notification

TEST_RAZORPAY_SETTINGS = {
    'RAZORPAY_ENABLED': True,
    'RAZORPAY_KEY_ID': 'rzp_test_notif123',
    'RAZORPAY_KEY_SECRET': 'notif_test_secret_only',
    'RAZORPAY_WEBHOOK_SECRET': 'notif_webhook_secret_only',
    'RAZORPAY_TEST_MODE_ONLY': True,
}


def compute_checkout_signature(gw_order_id, gw_payment_id, secret):
    msg = f'{gw_order_id}|{gw_payment_id}'.encode('utf-8')
    return hmac.new(secret.encode('utf-8'), msg, hashlib.sha256).hexdigest()


def compute_webhook_signature(raw_body_bytes, secret):
    return hmac.new(secret.encode('utf-8'), raw_body_bytes, hashlib.sha256).hexdigest()


@override_settings(**TEST_RAZORPAY_SETTINGS)
class CustomerNotificationTests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Smartphones', slug='smartphones')
        self.product = Product.objects.create(
            name='Samsung Galaxy S23',
            slug='samsung-galaxy-s23',
            category=self.category,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='S23-128-BLK',
            price=Decimal('25000.00'),
            is_active=True,
        )
        Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=10,
            reserved_stock=0,
            low_stock_threshold=2,
            is_configured=True,
        )
        self.customer_a, _ = Customer.get_or_create_for_mobile('9876543210')
        self.customer_b, _ = Customer.get_or_create_for_mobile('9123456789')
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='notif_admin',
            email='notifadmin@example.com',
            password='unused_test_password_123',
        )

        self.list_url = reverse('notification-list')
        self.unread_count_url = reverse('notification-unread-count')
        self.read_all_url = reverse('notification-mark-all-read')

    def _create_order(self, customer=None, fulfilment='home_delivery', payment_method='pay_on_delivery'):
        order = Order(
            customer=customer,
            customer_name='Customer Test',
            customer_mobile=customer.mobile_number if customer else '9988776655',
            fulfilment_method=fulfilment,
            payment_method=payment_method,
            building_details='Flat 1' if fulfilment == 'home_delivery' else '',
            street_locality='MG Road' if fulfilment == 'home_delivery' else '',
            area='Camp' if fulfilment == 'home_delivery' else '',
            city='Pune' if fulfilment == 'home_delivery' else '',
            state='Maharashtra' if fulfilment == 'home_delivery' else '',
            pin_code='411001' if fulfilment == 'home_delivery' else '',
            subtotal=Decimal('25000.00'),
            delivery_charge=Decimal('0.00') if fulfilment == 'store_pickup' else None,
            total=Decimal('25000.00'),
        )
        if customer is None:
            order.set_guest_access_token()
        order.save()
        return order

    def test_order_lifecycle_notifications_created_for_delivery_and_pickup_excluding_internal_notes(self):
        delivery_order = self._create_order(
            customer=self.customer_a,
            fulfilment=Order.FulfilmentMethod.HOME_DELIVERY,
        )
        transition_order_status(
            delivery_order,
            Order.OrderStatus.CONFIRMED,
            changed_by=self.admin_user,
            note='INTERNAL: IMEI check passed at desk.',
            is_customer_visible=False,
        )
        transition_order_status(
            delivery_order,
            Order.OrderStatus.PROCESSING,
            changed_by=self.admin_user,
            note='Packed with protective wrap.',
            is_customer_visible=True,
        )
        transition_order_status(delivery_order, Order.OrderStatus.SHIPPED, changed_by=self.admin_user)
        transition_order_status(delivery_order, Order.OrderStatus.DELIVERED, changed_by=self.admin_user)

        pickup_order = self._create_order(
            customer=self.customer_a,
            fulfilment=Order.FulfilmentMethod.STORE_PICKUP,
        )
        for next_st in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.READY_FOR_PICKUP,
            Order.OrderStatus.PICKED_UP,
        ):
            transition_order_status(pickup_order, next_st, changed_by=self.admin_user)

        cancel_order = self._create_order(
            customer=self.customer_a,
            fulfilment=Order.FulfilmentMethod.STORE_PICKUP,
        )
        transition_order_status(
            cancel_order,
            Order.OrderStatus.CANCELLED,
            changed_by=self.admin_user,
            note='Cancelled upon customer request.',
            is_customer_visible=True,
        )

        notifs = list(Notification.objects.filter(customer=self.customer_a))
        types = {n.notification_type for n in notifs}
        self.assertEqual(
            types,
            {
                Notification.NotificationType.ORDER_CONFIRMED,
                Notification.NotificationType.ORDER_PROCESSING,
                Notification.NotificationType.ORDER_SHIPPED,
                Notification.NotificationType.ORDER_DELIVERED,
                Notification.NotificationType.ORDER_READY_FOR_PICKUP,
                Notification.NotificationType.ORDER_PICKED_UP,
                Notification.NotificationType.ORDER_CANCELLED,
            },
        )
        self.assertEqual(Notification.objects.filter(customer=self.customer_b).count(), 0)

        # Internal admin notes must NEVER appear in customer notifications
        for n in notifs:
            self.assertNotIn('INTERNAL', n.message)
            self.assertNotIn('IMEI', n.message)

        # Customer-visible note IS preserved on the matching notification
        proc_notif = Notification.objects.get(
            order=delivery_order,
            notification_type=Notification.NotificationType.ORDER_PROCESSING,
        )
        self.assertIn('Packed with protective wrap.', proc_notif.message)

    def test_guest_orders_and_inactive_customers_never_generate_notifications(self):
        guest_order = self._create_order(
            customer=None,
            fulfilment=Order.FulfilmentMethod.HOME_DELIVERY,
        )
        for next_st in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.SHIPPED,
            Order.OrderStatus.DELIVERED,
        ):
            transition_order_status(guest_order, next_st, changed_by=self.admin_user)

        self.assertEqual(Notification.objects.count(), 0)

        # Inactive customer should not receive notifications
        self.customer_b.is_active = False
        self.customer_b.save(update_fields=['is_active'])
        inactive_order = self._create_order(
            customer=self.customer_b,
            fulfilment=Order.FulfilmentMethod.STORE_PICKUP,
        )
        transition_order_status(
            inactive_order,
            Order.OrderStatus.CONFIRMED,
            changed_by=self.admin_user,
        )
        self.assertEqual(Notification.objects.count(), 0)

    def test_payment_capture_and_failure_notifications_deduplicate_retries_and_hide_payment_secrets(self):
        self.client.force_authenticate(user=self.customer_a.user)
        order_res = self.client.post(
            reverse('order-create'),
            {
                'customer_name': 'Amina Khan',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'payment_method': 'razorpay',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(order_res.status_code, status.HTTP_201_CREATED)
        order_number = order_res.data['order_number']

        # 1. Create attempt #1 -> payment.failed webhook retried twice -> single failure notification
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_Notif1', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(
                reverse('payment-create'),
                {'order_number': order_number},
                format='json',
            )

        fail_body = json.dumps({
            'event': 'payment.failed',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_SecretFail01',
                        'order_id': 'order_Notif1',
                        'amount': 2500000,
                        'currency': 'INR',
                        'status': 'failed',
                        'error_code': 'BAD_REQUEST_ERROR',
                        'error_description': 'Insufficient balance',
                    }
                }
            },
        }).encode('utf-8')
        fail_sig = compute_webhook_signature(fail_body, TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'])

        for _ in range(2):
            wh_res = self.client.post(
                reverse('payment-webhook-razorpay'),
                data=fail_body,
                content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE=fail_sig,
                HTTP_X_RAZORPAY_EVENT_ID='evt_notif_fail_1',
            )
            self.assertEqual(wh_res.status_code, 200)

        failed_notifs = Notification.objects.filter(
            customer=self.customer_a,
            notification_type=Notification.NotificationType.PAYMENT_FAILED,
        )
        self.assertEqual(failed_notifs.count(), 1)
        self.assertNotIn('pay_SecretFail01', failed_notifs[0].message)
        self.assertNotIn('order_Notif1', failed_notifs[0].message)

        # 2. Retry payment -> capture verify + webhook retry -> single captured notification
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_Notif2', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(
                reverse('payment-create'),
                {'order_number': order_number},
                format='json',
            )

        verify_sig = compute_checkout_signature(
            'order_Notif2', 'pay_SecretOk02', TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET']
        )
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_SecretOk02',
                'order_id': 'order_Notif2',
                'amount': 2500000,
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            for _ in range(2):
                ver = self.client.post(
                    reverse('payment-verify'),
                    {
                        'order_number': order_number,
                        'razorpay_order_id': 'order_Notif2',
                        'razorpay_payment_id': 'pay_SecretOk02',
                        'razorpay_signature': verify_sig,
                    },
                    format='json',
                )
                self.assertEqual(ver.status_code, status.HTTP_200_OK)

        # Follow up with webhook capture for same order -> no duplicate captured notification
        cap_body = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_SecretOk02',
                        'order_id': 'order_Notif2',
                        'amount': 2500000,
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        cap_sig = compute_webhook_signature(cap_body, TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'])
        self.client.post(
            reverse('payment-webhook-razorpay'),
            data=cap_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=cap_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_notif_cap_2',
        )

        cap_notifs = Notification.objects.filter(
            customer=self.customer_a,
            notification_type=Notification.NotificationType.PAYMENT_CAPTURED,
        )
        self.assertEqual(cap_notifs.count(), 1)
        self.assertNotIn('pay_SecretOk02', cap_notifs[0].message)
        self.assertNotIn('order_Notif2', cap_notifs[0].message)

    def test_duplicate_event_key_idempotency(self):
        first = dispatch_customer_notification(
            customer=self.customer_a,
            notification_type=Notification.NotificationType.ORDER_CONFIRMED,
            title='Order updated',
            message='Order confirmed.',
            event_key='unique-event-key-123',
        )
        second = dispatch_customer_notification(
            customer=self.customer_a,
            notification_type=Notification.NotificationType.ORDER_CONFIRMED,
            title='Order updated',
            message='Order confirmed.',
            event_key='unique-event-key-123',
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 0)
        self.assertEqual(Notification.objects.filter(event_key='unique-event-key-123').count(), 1)

    def test_api_auth_ownership_read_unread_mark_all_and_pagination(self):
        # 1. Unauthenticated requests blocked with 401
        self.client.force_authenticate(user=None)
        for endpoint in (self.list_url, self.unread_count_url):
            self.assertEqual(self.client.get(endpoint).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.post(self.read_all_url).status_code, status.HTTP_401_UNAUTHORIZED)

        # Create 12 notifications for customer A and 1 for customer B
        order_a = self._create_order(customer=self.customer_a)
        order_b = self._create_order(customer=self.customer_b)

        for idx in range(12):
            dispatch_customer_notification(
                customer=self.customer_a,
                notification_type=Notification.NotificationType.ORDER_PROCESSING,
                title=f'Update #{idx + 1}',
                message=f'Update body {idx + 1}',
                order=order_a,
                event_key=f'pag-test-{idx}',
            )
        notif_b = dispatch_customer_notification(
            customer=self.customer_b,
            notification_type=Notification.NotificationType.ORDER_CONFIRMED,
            title='Customer B Only',
            message='Private to B',
            order=order_b,
            event_key='priv-b-1',
        )[0]

        self.client.force_authenticate(user=self.customer_a.user)

        # Unread count & paginated list
        cnt_res = self.client.get(self.unread_count_url)
        self.assertEqual(cnt_res.status_code, status.HTTP_200_OK)
        self.assertEqual(cnt_res.data['unread_count'], 12)

        page1 = self.client.get(f'{self.list_url}?page=1&page_size=5')
        self.assertEqual(page1.status_code, status.HTTP_200_OK)
        self.assertEqual(page1.data['count'], 12)
        self.assertEqual(page1.data['total_pages'], 3)
        self.assertEqual(len(page1.data['results']), 5)
        self.assertEqual(page1.data['results'][0]['order_number'], order_a.order_number)
        self.assertEqual(
            page1.data['results'][0]['order_url'],
            f'/my-orders/{order_a.order_number}/',
        )

        # Customer A cannot see or mark Customer B's notification as read
        other_read = self.client.post(
            reverse('notification-mark-read', kwargs={'notification_id': notif_b.id})
        )
        self.assertEqual(other_read.status_code, status.HTTP_404_NOT_FOUND)
        notif_b.refresh_from_db()
        self.assertFalse(notif_b.is_read)

        # Customer A marks one notification as read
        target_id = page1.data['results'][0]['id']
        mark_one = self.client.post(
            reverse('notification-mark-read', kwargs={'notification_id': target_id})
        )
        self.assertEqual(mark_one.status_code, status.HTTP_200_OK)
        self.assertTrue(mark_one.data['notification']['is_read'])
        self.assertIsNotNone(mark_one.data['notification']['read_at'])
        self.assertEqual(mark_one.data['unread_count'], 11)

        # Customer A marks all notifications read without affecting Customer B
        mark_all = self.client.post(self.read_all_url)
        self.assertEqual(mark_all.status_code, status.HTTP_200_OK)
        self.assertEqual(mark_all.data['marked_read'], 11)
        self.assertEqual(mark_all.data['unread_count'], 0)
        notif_b.refresh_from_db()
        self.assertFalse(notif_b.is_read)
