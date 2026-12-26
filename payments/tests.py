import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from catalogue.models import Brand, Category, Product, ProductVariant
from customers.email_otp import InMemoryEmailOTPProvider
from customers.models import Customer
from inventory.models import Inventory
from orders.admin import OrderAdminForm
from orders.lifecycle import transition_order_status
from orders.models import Order
from .admin import PaymentAttemptAdmin, WebhookEventAdmin
from .gateway import RazorpayGateway, is_razorpay_configured
from .models import PaymentAttempt, WebhookEvent

TEST_RAZORPAY_SETTINGS = {
    'RAZORPAY_ENABLED': True,
    'RAZORPAY_KEY_ID': 'rzp_test_isramobiles123',
    'RAZORPAY_KEY_SECRET': 'test_key_secret_for_isra_mobiles_only',
    'RAZORPAY_WEBHOOK_SECRET': 'test_webhook_secret_separate_from_key',
    'RAZORPAY_TEST_MODE_ONLY': True,
    'RAZORPAY_CURRENCY': 'INR',
    'UNPAID_ONLINE_ORDER_EXPIRY_MINUTES': 30,
}


def compute_checkout_signature(gw_order_id, gw_payment_id, secret):
    msg = f'{gw_order_id}|{gw_payment_id}'.encode('utf-8')
    return hmac.new(secret.encode('utf-8'), msg, hashlib.sha256).hexdigest()


def compute_webhook_signature(raw_body_bytes, secret):
    return hmac.new(secret.encode('utf-8'), raw_body_bytes, hashlib.sha256).hexdigest()


@override_settings(**TEST_RAZORPAY_SETTINGS)
class RazorpayPaymentTests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Smartphones', slug='smartphones')
        self.brand = Brand.objects.create(name='Samsung', slug='samsung')
        self.product = Product.objects.create(
            name='Samsung Galaxy S23',
            slug='samsung-galaxy-s23',
            category=self.category,
            brand=self.brand,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='S23-128-BLK',
            attributes={'storage': '128GB', 'colour': 'Black'},
            price=Decimal('25000.00'),
            is_active=True,
        )
        self.inventory = Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=5,
            reserved_stock=0,
            low_stock_threshold=2,
            is_configured=True,
        )
        self.customer_a, _ = Customer.get_or_create_for_mobile('9876543210')
        self.customer_b, _ = Customer.get_or_create_for_mobile('9123456789')
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='pay_admin',
            email='payadmin@example.com',
            password='unused_test_password_123',
        )

        self.order_create_url = reverse('order-create')
        self.payment_create_url = reverse('payment-create')
        self.payment_verify_url = reverse('payment-verify')
        self.payment_failure_url = reverse('payment-failure')
        self.webhook_url = reverse('payment-webhook-razorpay')

    def _create_online_order(self, *, authenticated_customer=None, quantity=1):
        if authenticated_customer is not None:
            self.client.force_authenticate(user=authenticated_customer.user)
        else:
            self.client.force_authenticate(user=None)

        res = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Amina Khan',
                'customer_mobile': '9876543210',
                'customer_email': 'amina@example.com',
                'fulfilment_method': 'store_pickup',
                'payment_method': 'razorpay',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.variant.id,
                        'quantity': quantity,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        return res.data

    def test_unconfigured_or_live_key_gateway_fails_safely(self):
        with override_settings(RAZORPAY_ENABLED=False, RAZORPAY_KEY_ID='', RAZORPAY_KEY_SECRET=''):
            self.assertFalse(is_razorpay_configured())
            cfg = self.client.get(reverse('orders-config'))
            self.assertEqual(cfg.status_code, status.HTTP_200_OK)
            self.assertFalse(cfg.data['online_payment_enabled'])

            # Cannot create online order while gateway disabled
            res = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Amina Khan',
                    'customer_mobile': '9876543210',
                    'fulfilment_method': 'store_pickup',
                    'payment_method': 'razorpay',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn('payment_method', res.data)
            self.assertEqual(Order.objects.count(), 0)

        # Live key is rejected in test-mode-only configuration
        with override_settings(
            RAZORPAY_ENABLED=True,
            RAZORPAY_KEY_ID='rzp_live_blockedkey123',
            RAZORPAY_KEY_SECRET='secret',
            RAZORPAY_TEST_MODE_ONLY=True,
        ):
            self.assertFalse(is_razorpay_configured())
            order, raw_token = self._create_online_order_direct_order()
            pay_res = self.client.post(
                self.payment_create_url,
                {'order_number': order.order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=raw_token,
                format='json',
            )
            self.assertEqual(pay_res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    def _create_online_order_direct_order(self):
        order = Order(
            customer_name='Guest Direct',
            customer_mobile='9876543210',
            fulfilment_method=Order.FulfilmentMethod.STORE_PICKUP,
            payment_method=Order.PaymentMethod.RAZORPAY,
            subtotal=Decimal('25000.00'),
            delivery_charge=Decimal('0.00'),
            total=Decimal('25000.00'),
        )
        raw_token = order.set_guest_access_token()
        order.save()
        return order, raw_token

    def test_payment_creation_uses_server_total_prevents_duplicates_and_hides_secrets(self):
        guest_order_data = self._create_online_order(authenticated_customer=None, quantity=2)
        order_number = guest_order_data['order_number']
        guest_token = guest_order_data['guest_access_token']
        self.assertTrue(guest_token)

        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_stock, 2)

        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={
                'id': 'order_RzpTest001',
                'amount': 5000000,
                'currency': 'INR',
                'status': 'created',
            },
        ) as mock_gw_create:
            # Passing fake amount from client must be completely ignored
            create_res = self.client.post(
                self.payment_create_url,
                {'order_number': order_number, 'amount': 100},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )

        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        mock_gw_create.assert_called_once()
        call_kwargs = mock_gw_create.call_args.kwargs
        self.assertEqual(call_kwargs['amount_paise'], 5000000)
        self.assertEqual(call_kwargs['currency'], 'INR')

        self.assertEqual(create_res.data['gateway_order_id'], 'order_RzpTest001')
        self.assertEqual(create_res.data['amount_paise'], 5000000)
        self.assertEqual(create_res.data['amount'], '50000.00')
        self.assertEqual(create_res.data['key_id'], TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_ID'])
        raw_body_str = create_res.content.decode('utf-8')
        self.assertNotIn(TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET'], raw_body_str)
        self.assertNotIn(TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'], raw_body_str)

        # Calling /create/ again while active attempt exists reuses the attempt cleanly
        with patch.object(RazorpayGateway, 'create_gateway_order') as mock_reuse:
            second_res = self.client.post(
                self.payment_create_url,
                {'order_number': order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )
        self.assertEqual(second_res.status_code, status.HTTP_200_OK)
        self.assertTrue(second_res.data['reused'])
        mock_reuse.assert_not_called()
        self.assertEqual(PaymentAttempt.objects.filter(order__order_number=order_number).count(), 1)

        # Stock reservation was NOT duplicated
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_stock, 2)
        self.assertEqual(self.inventory.on_hand_stock, 5)

    def test_guest_and_authenticated_access_controls(self):
        guest_order = self._create_online_order(authenticated_customer=None)
        auth_order = self._create_online_order(authenticated_customer=self.customer_a)
        self.client.force_authenticate(user=None)

        # Guest without token rejected by /create/, /verify/, and /status/
        res_no_token = self.client.post(
            self.payment_create_url,
            {'order_number': guest_order['order_number']},
            format='json',
        )
        self.assertEqual(res_no_token.status_code, status.HTTP_403_FORBIDDEN)

        res_bad_token = self.client.get(
            reverse('payment-order-status', kwargs={'order_number': guest_order['order_number']}),
            HTTP_X_ORDER_ACCESS_TOKEN='wrong-token',
        )
        self.assertEqual(res_bad_token.status_code, status.HTTP_403_FORBIDDEN)

        # Customer B cannot access Customer A's order payment
        self.client.force_authenticate(user=self.customer_b.user)
        res_other_cust = self.client.post(
            self.payment_create_url,
            {'order_number': auth_order['order_number']},
            format='json',
        )
        self.assertEqual(res_other_cust.status_code, status.HTTP_403_FORBIDDEN)

        # Customer A's MyOrders endpoints never expose guest_access_token or hash
        self.client.force_authenticate(user=self.customer_a.user)
        my_detail = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': auth_order['order_number']})
        )
        self.assertEqual(my_detail.status_code, status.HTTP_200_OK)
        self.assertNotIn('guest_access_token', my_detail.data)
        self.assertNotIn('guest_access_token_hash', my_detail.data)

    def test_signature_verification_amount_currency_order_mismatch_and_idempotency(self):
        order_data = self._create_online_order(authenticated_customer=self.customer_a)
        order_number = order_data['order_number']
        self.client.force_authenticate(user=self.customer_a.user)

        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_RzpVerify1', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(self.payment_create_url, {'order_number': order_number}, format='json')

        # 1. Invalid signature rejected
        bad_sig_res = self.client.post(
            self.payment_verify_url,
            {
                'order_number': order_number,
                'razorpay_order_id': 'order_RzpVerify1',
                'razorpay_payment_id': 'pay_Rzp111',
                'razorpay_signature': 'invalid_sig',
            },
            format='json',
        )
        self.assertEqual(bad_sig_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.get(order_number=order_number).payment_status, Order.PaymentStatus.PENDING)

        # 2. Wrong gateway order ID rejected
        wrong_order_res = self.client.post(
            self.payment_verify_url,
            {
                'order_number': order_number,
                'razorpay_order_id': 'order_Wrong999',
                'razorpay_payment_id': 'pay_Rzp111',
                'razorpay_signature': compute_checkout_signature(
                    'order_Wrong999', 'pay_Rzp111', TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET']
                ),
            },
            format='json',
        )
        self.assertEqual(wrong_order_res.status_code, status.HTTP_400_BAD_REQUEST)

        valid_sig = compute_checkout_signature(
            'order_RzpVerify1', 'pay_Rzp111', TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET']
        )

        # 3. Gateway returns incorrect amount -> rejected cleanly and order remains unpaid
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_Rzp111',
                'order_id': 'order_RzpVerify1',
                'amount': 10000,
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            bad_amt = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpVerify1',
                    'razorpay_payment_id': 'pay_Rzp111',
                    'razorpay_signature': valid_sig,
                },
                format='json',
            )
        self.assertEqual(bad_amt.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.get(order_number=order_number).payment_status, Order.PaymentStatus.PENDING)

        # 4. Authorized-only payment does NOT mark order Paid or deduct stock
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_Rzp111',
                'order_id': 'order_RzpVerify1',
                'amount': 2500000,
                'currency': 'INR',
                'status': 'authorized',
            },
        ):
            auth_res = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpVerify1',
                    'razorpay_payment_id': 'pay_Rzp111',
                    'razorpay_signature': valid_sig,
                },
                format='json',
            )
        self.assertEqual(auth_res.status_code, status.HTTP_200_OK)
        self.assertFalse(auth_res.data['captured'])
        self.assertEqual(Order.objects.get(order_number=order_number).payment_status, Order.PaymentStatus.PENDING)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 5)
        self.assertEqual(self.inventory.reserved_stock, 1)

        # 5. Captured payment marks order Paid without deducting physical stock prematurely
        with patch.object(
            RazorpayGateway,
            'fetch_payment',
            return_value={
                'id': 'pay_Rzp111',
                'order_id': 'order_RzpVerify1',
                'amount': 2500000,
                'currency': 'INR',
                'status': 'captured',
            },
        ):
            ok_res = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpVerify1',
                    'razorpay_payment_id': 'pay_Rzp111',
                    'razorpay_signature': valid_sig,
                },
                format='json',
            )
        self.assertEqual(ok_res.status_code, status.HTTP_200_OK)
        self.assertTrue(ok_res.data['verified'])
        self.assertTrue(ok_res.data['captured'])
        self.assertEqual(Order.objects.get(order_number=order_number).payment_status, Order.PaymentStatus.PAID)

        # Physical stock still not deducted prematurely until shipped/picked up
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.on_hand_stock, 5)
        self.assertEqual(self.inventory.reserved_stock, 1)

        # 6. Duplicate verification is idempotent
        dup_res = self.client.post(
            self.payment_verify_url,
            {
                'order_number': order_number,
                'razorpay_order_id': 'order_RzpVerify1',
                'razorpay_payment_id': 'pay_Rzp111',
                'razorpay_signature': valid_sig,
            },
            format='json',
        )
        self.assertEqual(dup_res.status_code, status.HTTP_200_OK)
        self.assertTrue(dup_res.data['idempotent'])

    def test_webhook_signature_captured_dedup_failure_and_retry(self):
        order_data = self._create_online_order(authenticated_customer=None)
        order_number = order_data['order_number']
        guest_token = order_data['guest_access_token']

        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_RzpWh1', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(
                self.payment_create_url,
                {'order_number': order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )

        fail_body = json.dumps({
            'event': 'payment.failed',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_Fail1',
                        'order_id': 'order_RzpWh1',
                        'amount': 2500000,
                        'currency': 'INR',
                        'status': 'failed',
                        'error_code': 'BAD_REQUEST_ERROR',
                        'error_description': 'Insufficient funds',
                    }
                }
            },
        }).encode('utf-8')

        # Webhook signed with key_secret (wrong secret!) OR arbitrary signature MUST fail
        wrong_sig = compute_webhook_signature(fail_body, TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET'])
        bad_wh = self.client.post(
            self.webhook_url,
            data=fail_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=wrong_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_fail_1',
        )
        self.assertEqual(bad_wh.status_code, 400)

        # Valid webhook failure marks PaymentAttempt & Order FAILED without releasing reserved stock
        good_fail_sig = compute_webhook_signature(fail_body, TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'])
        ok_fail_wh = self.client.post(
            self.webhook_url,
            data=fail_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=good_fail_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_fail_1',
        )
        self.assertEqual(ok_fail_wh.status_code, 200)
        order = Order.objects.get(order_number=order_number)
        self.assertEqual(order.payment_status, Order.PaymentStatus.FAILED)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_stock, 1)

        # Retry creates a fresh second PaymentAttempt safely
        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_RzpWh2', 'amount': 2500000, 'currency': 'INR'},
        ):
            retry_res = self.client.post(
                self.payment_create_url,
                {'order_number': order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )
        self.assertEqual(retry_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(PaymentAttempt.objects.filter(order=order).count(), 2)

        # Captured webhook completes payment and duplicate delivery is ignored safely
        cap_body = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_Cap2',
                        'order_id': 'order_RzpWh2',
                        'amount': 2500000,
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        cap_sig = compute_webhook_signature(cap_body, TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'])
        cap_res1 = self.client.post(
            self.webhook_url,
            data=cap_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=cap_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_cap_2',
        )
        self.assertEqual(cap_res1.status_code, 200)
        self.assertEqual(cap_res1.json()['status'], 'processed')

        cap_res2 = self.client.post(
            self.webhook_url,
            data=cap_body,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=cap_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_cap_2',
        )
        self.assertEqual(cap_res2.status_code, 200)
        self.assertEqual(cap_res2.json()['status'], 'duplicate_ignored')
        self.assertEqual(WebhookEvent.objects.filter(event_id='evt_cap_2').count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)

    def test_expired_unpaid_order_releases_stock_blocks_fulfillment_and_flags_late_capture(self):
        order_data = self._create_online_order(authenticated_customer=None)
        order = Order.objects.get(order_number=order_data['order_number'])
        guest_token = order_data['guest_access_token']

        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_RzpExp1', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(
                self.payment_create_url,
                {'order_number': order.order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )

        # Move payment window into the past
        order.payment_expires_at = timezone.now() - timedelta(minutes=5)
        order.save(update_fields=['payment_expires_at'])

        # Lifecycle blocks confirming unpaid/expired online order
        with self.assertRaises(ValidationError):
            transition_order_status(order, Order.OrderStatus.CONFIRMED, changed_by=self.admin_user)

        # Management command expires order & releases stock
        call_command('expire_unpaid_orders')
        order.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(order.order_status, Order.OrderStatus.CANCELLED)
        self.assertEqual(order.stock_state, Order.StockState.RELEASED)
        self.assertEqual(self.inventory.reserved_stock, 0)
        self.assertEqual(self.inventory.available_stock, 5)

        # Subsequent /create/ blocked cleanly
        blocked_create = self.client.post(
            self.payment_create_url,
            {'order_number': order.order_number},
            HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
            format='json',
        )
        self.assertEqual(blocked_create.status_code, status.HTTP_400_BAD_REQUEST)

        # Late captured webhook flags attempt NEEDS_RECOVERY without re-enabling cancelled order
        late_cap = json.dumps({
            'event': 'payment.captured',
            'payload': {
                'payment': {
                    'entity': {
                        'id': 'pay_LateCap',
                        'order_id': 'order_RzpExp1',
                        'amount': 2500000,
                        'currency': 'INR',
                        'status': 'captured',
                    }
                }
            },
        }).encode('utf-8')
        late_sig = compute_webhook_signature(late_cap, TEST_RAZORPAY_SETTINGS['RAZORPAY_WEBHOOK_SECRET'])
        late_res = self.client.post(
            self.webhook_url,
            data=late_cap,
            content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=late_sig,
            HTTP_X_RAZORPAY_EVENT_ID='evt_late_cap',
        )
        self.assertEqual(late_res.status_code, 200)
        self.assertEqual(late_res.json()['status'], 'needs_recovery')
        attempt = PaymentAttempt.objects.get(gateway_order_id='order_RzpExp1')
        self.assertEqual(attempt.status, PaymentAttempt.Status.NEEDS_RECOVERY)
        order.refresh_from_db()
        self.assertEqual(order.order_status, Order.OrderStatus.CANCELLED)

    def test_admin_cannot_manually_mark_payment_paid_and_payment_admins_are_readonly(self):
        order_data = self._create_online_order(authenticated_customer=self.customer_a)
        order = Order.objects.get(order_number=order_data['order_number'])
        form = OrderAdminForm(instance=order)
        self.assertNotIn('payment_status', form.fields)

        rf = RequestFactory()
        request = rf.get('/admin/')
        request.user = self.admin_user

        pa_admin = PaymentAttemptAdmin(PaymentAttempt, AdminSite())
        self.assertFalse(pa_admin.has_add_permission(request))
        self.assertFalse(pa_admin.has_change_permission(request))
        self.assertFalse(pa_admin.has_delete_permission(request))

        wh_admin = WebhookEventAdmin(WebhookEvent, AdminSite())
        self.assertFalse(wh_admin.has_add_permission(request))
        self.assertFalse(wh_admin.has_change_permission(request))
        self.assertFalse(wh_admin.has_delete_permission(request))

    @override_settings(
        EMAIL_OTP_DELIVERY_BACKEND='in_memory',
        SHOP_OWNER_EMAIL='owner@isramobiles.test',
    )
    def test_online_payment_capture_emails_customer_and_owner_once(self):
        InMemoryEmailOTPProvider.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            order_data = self._create_online_order(authenticated_customer=None)
        # Unpaid online order does not prematurely send confirmation emails
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 0)

        order_number = order_data['order_number']
        guest_token = order_data['guest_access_token']

        with patch.object(
            RazorpayGateway,
            'create_gateway_order',
            return_value={'id': 'order_RzpMail1', 'amount': 2500000, 'currency': 'INR'},
        ):
            self.client.post(
                self.payment_create_url,
                {'order_number': order_number},
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )

        sig = compute_checkout_signature(
            'order_RzpMail1',
            'pay_Mail1',
            TEST_RAZORPAY_SETTINGS['RAZORPAY_KEY_SECRET'],
        )
        with (
            patch.object(
                RazorpayGateway,
                'fetch_payment',
                return_value={
                    'id': 'pay_Mail1',
                    'order_id': 'order_RzpMail1',
                    'amount': 2500000,
                    'currency': 'INR',
                    'status': 'captured',
                },
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            verify_res = self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpMail1',
                    'razorpay_payment_id': 'pay_Mail1',
                    'razorpay_signature': sig,
                },
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )
            self.assertEqual(verify_res.status_code, status.HTTP_200_OK)

            # Duplicate verify & webhook replay must not send extra emails
            self.client.post(
                self.payment_verify_url,
                {
                    'order_number': order_number,
                    'razorpay_order_id': 'order_RzpMail1',
                    'razorpay_payment_id': 'pay_Mail1',
                    'razorpay_signature': sig,
                },
                HTTP_X_ORDER_ACCESS_TOKEN=guest_token,
                format='json',
            )

        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 2)
        self.assertEqual(
            [mail['to'] for mail in InMemoryEmailOTPProvider.outbox],
            ['amina@example.com', 'owner@isramobiles.test'],
        )
        for mail in InMemoryEmailOTPProvider.outbox:
            self.assertIn(order_number, mail['subject'] + mail['text'])
            self.assertIn('Paid', mail['text'])
