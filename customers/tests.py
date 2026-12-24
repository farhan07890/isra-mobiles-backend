from datetime import timedelta
from decimal import Decimal
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from catalogue.models import Category, Product, ProductVariant
from inventory.models import Inventory
from orders.models import Order
from .models import Customer, PhoneOTP
from .otp import generate_secure_otp, hash_otp, verify_otp_hash
from .sms import InMemorySMSProvider


@override_settings(OTP_DELIVERY_BACKEND='in_memory')
class CustomerAuthAPITests(APITestCase):
    def setUp(self):
        cache.clear()
        InMemorySMSProvider.outbox.clear()
        self.request_otp_url = reverse('auth-request-otp')
        self.verify_otp_url = reverse('auth-verify-otp')
        self.logout_url = reverse('auth-logout')
        self.me_url = reverse('auth-me')
        self.csrf_url = reverse('auth-csrf')

    def _request_otp_and_capture(self, mobile='9876543210'):
        before_len = len(InMemorySMSProvider.outbox)
        response = self.client.post(
            self.request_otp_url,
            {'mobile_number': mobile},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(InMemorySMSProvider.outbox), before_len + 1)
        return response, InMemorySMSProvider.outbox[-1]['otp_code']

    def test_otp_generation_and_hashing_never_stores_plaintext(self):
        otp_code = generate_secure_otp()
        self.assertRegex(otp_code, r'^\d{6}$')

        otp_hash = hash_otp('9876543210', otp_code)
        self.assertNotIn(otp_code, otp_hash)
        self.assertTrue(verify_otp_hash('9876543210', otp_code, otp_hash))
        self.assertFalse(verify_otp_hash('9876543211', otp_code, otp_hash))

    def test_request_otp_normalizes_mobile_and_never_returns_otp(self):
        response, otp_code = self._request_otp_and_capture('+91 98765-43210')
        self.assertNotIn(otp_code, str(response.data))
        self.assertNotIn('otp', response.data)

        record = PhoneOTP.objects.get()
        self.assertEqual(record.mobile_number, '9876543210')
        self.assertNotEqual(record.otp_hash, otp_code)
        self.assertNotIn(otp_code, record.otp_hash)

    def test_invalid_mobile_number_rejected(self):
        for bad_mobile in ('1234567890', '5987654321', '98765', 'invalid'):
            response = self.client.post(
                self.request_otp_url,
                {'mobile_number': bad_mobile},
                format='json',
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(PhoneOTP.objects.count(), 0)

    def test_new_customer_creation_and_existing_customer_login(self):
        _, otp1 = self._request_otp_and_capture('09876543210')
        verify_res = self.client.post(
            self.verify_otp_url,
            {'mobile_number': '+91 9876543210', 'otp': otp1},
            format='json',
        )
        self.assertEqual(verify_res.status_code, status.HTTP_200_OK)
        self.assertTrue(verify_res.data['is_new_customer'])
        self.assertEqual(verify_res.data['customer']['mobile_number'], '9876543210')
        self.assertEqual(verify_res.data['customer']['email'], '')

        customer = Customer.objects.get(mobile_number='9876543210')
        self.assertFalse(customer.user.has_usable_password())

        # Verify HttpOnly session cookie was set
        self.assertIn('sessionid', verify_res.cookies)
        self.assertTrue(verify_res.cookies['sessionid']['httponly'])

        # Logout and log back in as existing customer
        self.client.post(self.logout_url)

        # Backdate first OTP so resend cooldown has elapsed
        PhoneOTP.objects.update(created_at=timezone.now() - timedelta(seconds=120))

        _, otp2 = self._request_otp_and_capture('9876543210')
        login_res = self.client.post(
            self.verify_otp_url,
            {'mobile_number': '9876543210', 'otp': otp2},
            format='json',
        )
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)
        self.assertFalse(login_res.data['is_new_customer'])
        self.assertEqual(Customer.objects.count(), 1)

    def test_request_otp_response_is_identical_for_new_and_existing_accounts(self):
        res_new, _ = self._request_otp_and_capture('9876543210')
        Customer.get_or_create_for_mobile('9123456789')
        res_existing, _ = self._request_otp_and_capture('9123456789')

        self.assertEqual(res_new.data, res_existing.data)

    def test_invalid_otp_and_max_attempts_lockout(self):
        _, real_otp = self._request_otp_and_capture('9876543210')
        wrong_otp = '000000' if real_otp != '000000' else '111111'

        for attempt in range(5):
            res = self.client.post(
                self.verify_otp_url,
                {'mobile_number': '9876543210', 'otp': wrong_otp},
                format='json',
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        otp_record = PhoneOTP.objects.get()
        self.assertEqual(otp_record.attempt_count, 5)
        self.assertTrue(otp_record.is_invalidated)

        # Even with the right OTP on the 6th attempt, verification must fail
        sixth = self.client.post(
            self.verify_otp_url,
            {'mobile_number': '9876543210', 'otp': real_otp},
            format='json',
        )
        self.assertEqual(sixth.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Customer.objects.count(), 0)

    def test_expired_otp_cannot_be_verified(self):
        _, otp_code = self._request_otp_and_capture('9876543210')
        PhoneOTP.objects.update(expires_at=timezone.now() - timedelta(seconds=1))

        res = self.client.post(
            self.verify_otp_url,
            {'mobile_number': '9876543210', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(PhoneOTP.objects.get().is_invalidated)

    def test_otp_cannot_be_reused_after_verification(self):
        _, otp_code = self._request_otp_and_capture('9876543210')
        ok_res = self.client.post(
            self.verify_otp_url,
            {'mobile_number': '9876543210', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(ok_res.status_code, status.HTTP_200_OK)

        reuse_res = self.client.post(
            self.verify_otp_url,
            {'mobile_number': '9876543210', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(reuse_res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_issuing_new_otp_invalidates_previous_otp(self):
        _, first_otp = self._request_otp_and_capture('9876543210')
        PhoneOTP.objects.update(created_at=timezone.now() - timedelta(seconds=70))

        _, second_otp = self._request_otp_and_capture('9876543210')
        first_record = PhoneOTP.objects.order_by('created_at').first()
        self.assertTrue(first_record.is_invalidated)

        # Previous OTP fails even if it matches the first OTP string
        if first_otp != second_otp:
            fail_res = self.client.post(
                self.verify_otp_url,
                {'mobile_number': '9876543210', 'otp': first_otp},
                format='json',
            )
            self.assertEqual(fail_res.status_code, status.HTTP_400_BAD_REQUEST)

        ok_res = self.client.post(
            self.verify_otp_url,
            {'mobile_number': '9876543210', 'otp': second_otp},
            format='json',
        )
        self.assertEqual(ok_res.status_code, status.HTTP_200_OK)

    def test_resend_cooldown_and_window_rate_limiting(self):
        self._request_otp_and_capture('9876543210')

        # Immediate second request hits 60s cooldown
        cooldown_res = self.client.post(
            self.request_otp_url,
            {'mobile_number': '9876543210'},
            format='json',
        )
        self.assertEqual(cooldown_res.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn('retry_after', cooldown_res.data)

        # Simulate 4 more requests spaced 65s apart inside the 15-min window (total 5)
        for i in range(4):
            PhoneOTP.objects.update(
                created_at=timezone.now() - timedelta(seconds=65)
            )
            self._request_otp_and_capture('9876543210')

        PhoneOTP.objects.order_by('-created_at').filter(
            id=PhoneOTP.objects.order_by('-created_at').first().id
        ).update(created_at=timezone.now() - timedelta(seconds=65))

        # 6th request in window exceeds OTP_REQUEST_MAX_PER_WINDOW=5
        limit_res = self.client.post(
            self.request_otp_url,
            {'mobile_number': '9876543210'},
            format='json',
        )
        self.assertEqual(limit_res.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @override_settings(DEBUG=False, OTP_DELIVERY_BACKEND='')
    def test_production_fails_safely_without_sms_provider(self):
        res = self.client.post(
            self.request_otp_url,
            {'mobile_number': '9876543210'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(PhoneOTP.objects.count(), 0)

    @override_settings(DEBUG=False, OTP_DELIVERY_BACKEND='console')
    def test_production_refuses_console_otp_fallback(self):
        res = self.client.post(
            self.request_otp_url,
            {'mobile_number': '9876543210'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(PhoneOTP.objects.count(), 0)

    def test_unauthenticated_restrictions_optional_email_and_logout(self):
        # Unauthenticated requests to /me/ and /logout/ are rejected
        self.assertEqual(
            self.client.get(self.me_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.patch(
                self.me_url,
                {'email': 'a@example.com'},
                format='json',
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.post(self.logout_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Authenticate via OTP
        _, otp_code = self._request_otp_and_capture('9876543210')
        self.client.post(
            self.verify_otp_url,
            {'mobile_number': '9876543210', 'otp': otp_code},
            format='json',
        )

        me_res = self.client.get(self.me_url)
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertEqual(me_res.data['mobile_number'], '9876543210')
        self.assertEqual(me_res.data['email'], '')
        self.assertNotIn('otp_hash', me_res.data)

        # Optional email can be added later via PATCH /me/, mobile remains unchanged
        patch_res = self.client.patch(
            self.me_url,
            {'email': 'customer@example.com', 'mobile_number': '9999999999'},
            format='json',
        )
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['email'], 'customer@example.com')
        self.assertEqual(patch_res.data['mobile_number'], '9876543210')

        # Logout invalidates session
        logout_res = self.client.post(self.logout_url)
        self.assertEqual(logout_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.get(self.me_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_csrf_protection_enforced_on_authenticated_mutations(self):
        csrf_client = APIClient(enforce_csrf_checks=True)
        _, otp_code = self._request_otp_and_capture('9876543210')

        # Authenticate with csrf_client
        csrf_client.post(
            self.verify_otp_url,
            {'mobile_number': '9876543210', 'otp': otp_code},
            format='json',
        )

        # Missing CSRF token fails with 403
        no_csrf = csrf_client.patch(
            self.me_url,
            {'email': 'csrf@example.com'},
            format='json',
        )
        self.assertEqual(no_csrf.status_code, status.HTTP_403_FORBIDDEN)

        # Fetch CSRF cookie & send X-CSRFToken -> succeeds
        csrf_res = csrf_client.get(self.csrf_url)
        csrf_token = csrf_res.data['csrfToken']
        ok_patch = csrf_client.patch(
            self.me_url,
            {'email': 'csrf@example.com'},
            format='json',
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(ok_patch.status_code, status.HTTP_200_OK)

    def test_inactive_customer_blocked_from_login_and_session(self):
        customer, _ = Customer.get_or_create_for_mobile('9876543210')
        customer.is_active = False
        customer.save()

        _, otp_code = self._request_otp_and_capture('9876543210')
        verify_res = self.client.post(
            self.verify_otp_url,
            {'mobile_number': '9876543210', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(verify_res.status_code, status.HTTP_403_FORBIDDEN)

    def test_authenticated_and_guest_checkout_preserve_compatibility(self):
        category = Category.objects.create(name='Phones', slug='phones')
        product = Product.objects.create(
            name='Test Phone',
            slug='test-phone',
            category=category,
        )
        variant = ProductVariant.objects.create(
            product=product,
            sku='TP-128',
            price=Decimal('15000.00'),
        )
        Inventory.objects.create(
            variant=variant,
            on_hand_stock=5,
            low_stock_threshold=2,
            is_configured=True,
        )
        order_url = reverse('order-create')

        # 1. Guest checkout still works without login (customer is None)
        guest_res = self.client.post(
            order_url,
            {
                'customer_name': 'Guest User',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'items': [{'product_id': product.id, 'variant_id': variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(guest_res.status_code, status.HTTP_201_CREATED)
        guest_order = Order.objects.get(order_number=guest_res.data['order_number'])
        self.assertIsNone(guest_order.customer)

        # 2. Authenticated customer checkout links Order.customer without modifying guest order
        _, otp_code = self._request_otp_and_capture('9876543210')
        self.client.post(
            self.verify_otp_url,
            {'mobile_number': '9876543210', 'otp': otp_code},
            format='json',
        )
        auth_res = self.client.post(
            order_url,
            {
                'customer_name': 'Auth User',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'items': [{'product_id': product.id, 'variant_id': variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(auth_res.status_code, status.HTTP_201_CREATED)
        auth_order = Order.objects.get(order_number=auth_res.data['order_number'])
        self.assertEqual(auth_order.customer.mobile_number, '9876543210')

        # Historical guest order remains untouched
        guest_order.refresh_from_db()
        self.assertIsNone(guest_order.customer)
