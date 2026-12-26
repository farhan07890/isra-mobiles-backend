from datetime import timedelta
from decimal import Decimal
import io
import json
from unittest.mock import patch
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from catalogue.models import Category, Product, ProductVariant
from inventory.models import Inventory
from orders.models import Order
from .email_otp import (
    EmailDeliveryError,
    GoogleAppsScriptEmailOTPProvider,
    InMemoryEmailOTPProvider,
)
from .models import Customer, EmailOTP
from .otp import generate_secure_otp, hash_otp, verify_otp_hash


class _FakeHTTPResponse:
    def __init__(self, status_code=200, body=None):
        self.status = status_code
        self._raw = json.dumps(body or {}).encode('utf-8')

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


@override_settings(EMAIL_OTP_DELIVERY_BACKEND='in_memory')
class CustomerAuthAPITests(APITestCase):
    def setUp(self):
        cache.clear()
        InMemoryEmailOTPProvider.outbox.clear()
        self.request_otp_url = reverse('auth-request-otp')
        self.verify_otp_url = reverse('auth-verify-otp')
        self.logout_url = reverse('auth-logout')
        self.me_url = reverse('auth-me')
        self.csrf_url = reverse('auth-csrf')

    def _request_otp_and_capture(self, email='customer@gmail.com'):
        before_len = len(InMemoryEmailOTPProvider.outbox)
        response = self.client.post(
            self.request_otp_url,
            {'email': email},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), before_len + 1)
        return response, InMemoryEmailOTPProvider.outbox[-1]['otp_code']

    def test_otp_generation_and_hashing_never_stores_plaintext(self):
        otp_code = generate_secure_otp()
        self.assertRegex(otp_code, r'^\d{6}$')

        otp_hash = hash_otp('customer@gmail.com', otp_code)
        self.assertNotIn(otp_code, otp_hash)
        self.assertTrue(verify_otp_hash('CUSTOMER@GMAIL.COM', otp_code, otp_hash))
        self.assertFalse(verify_otp_hash('other@gmail.com', otp_code, otp_hash))

    def test_request_otp_normalizes_email_and_never_returns_otp(self):
        response, otp_code = self._request_otp_and_capture('  Customer.Test@Gmail.COM  ')
        self.assertNotIn(otp_code, str(response.data))
        self.assertNotIn('otp', response.data)

        record = EmailOTP.objects.get()
        self.assertEqual(record.email, 'customer.test@gmail.com')
        self.assertNotEqual(record.otp_hash, otp_code)
        self.assertNotIn(otp_code, record.otp_hash)

    def test_invalid_email_rejected(self):
        for bad_email in ('not-an-email', 'customer@', '@gmail.com', 'user@localhost', 'user@domain', '   '):
            response = self.client.post(
                self.request_otp_url,
                {'email': bad_email},
                format='json',
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(EmailOTP.objects.count(), 0)

    def test_new_customer_creation_and_existing_customer_login(self):
        _, otp1 = self._request_otp_and_capture('User.One@Gmail.com')
        verify_res = self.client.post(
            self.verify_otp_url,
            {'email': 'user.one@gmail.com', 'otp': otp1},
            format='json',
        )
        self.assertEqual(verify_res.status_code, status.HTTP_200_OK)
        self.assertTrue(verify_res.data['is_new_customer'])
        self.assertEqual(verify_res.data['customer']['email'], 'user.one@gmail.com')
        self.assertEqual(verify_res.data['customer']['mobile_number'], '')

        customer = Customer.objects.get(email='user.one@gmail.com')
        self.assertIsNone(customer.mobile_number)
        self.assertFalse(customer.user.has_usable_password())

        # Verify HttpOnly session cookie was set
        self.assertIn('sessionid', verify_res.cookies)
        self.assertTrue(verify_res.cookies['sessionid']['httponly'])

        # Logout and log back in as existing customer
        self.client.post(self.logout_url)

        # Backdate first OTP so resend cooldown has elapsed
        EmailOTP.objects.update(created_at=timezone.now() - timedelta(seconds=120))

        _, otp2 = self._request_otp_and_capture('user.one@gmail.com')
        login_res = self.client.post(
            self.verify_otp_url,
            {'email': 'USER.ONE@GMAIL.COM', 'otp': otp2},
            format='json',
        )
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)
        self.assertFalse(login_res.data['is_new_customer'])
        self.assertEqual(Customer.objects.count(), 1)

    def test_request_otp_response_is_identical_for_new_and_existing_accounts(self):
        res_new, _ = self._request_otp_and_capture('new.user@gmail.com')
        Customer.get_or_create_for_email('existing.user@gmail.com')
        res_existing, _ = self._request_otp_and_capture('existing.user@gmail.com')

        self.assertEqual(res_new.data, res_existing.data)

    def test_invalid_otp_and_max_attempts_lockout(self):
        _, real_otp = self._request_otp_and_capture('lockout@gmail.com')
        wrong_otp = '000000' if real_otp != '000000' else '111111'

        for _ in range(5):
            res = self.client.post(
                self.verify_otp_url,
                {'email': 'lockout@gmail.com', 'otp': wrong_otp},
                format='json',
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        otp_record = EmailOTP.objects.get()
        self.assertEqual(otp_record.attempt_count, 5)
        self.assertTrue(otp_record.is_invalidated)

        # Even with the right OTP on the 6th attempt, verification must fail
        sixth = self.client.post(
            self.verify_otp_url,
            {'email': 'lockout@gmail.com', 'otp': real_otp},
            format='json',
        )
        self.assertEqual(sixth.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Customer.objects.count(), 0)

    def test_expired_otp_cannot_be_verified(self):
        _, otp_code = self._request_otp_and_capture('expired@gmail.com')
        EmailOTP.objects.update(expires_at=timezone.now() - timedelta(seconds=1))

        res = self.client.post(
            self.verify_otp_url,
            {'email': 'expired@gmail.com', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(EmailOTP.objects.get().is_invalidated)

    def test_otp_cannot_be_reused_after_verification(self):
        _, otp_code = self._request_otp_and_capture('reuse@gmail.com')
        ok_res = self.client.post(
            self.verify_otp_url,
            {'email': 'reuse@gmail.com', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(ok_res.status_code, status.HTTP_200_OK)

        reuse_res = self.client.post(
            self.verify_otp_url,
            {'email': 'reuse@gmail.com', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(reuse_res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_issuing_new_otp_invalidates_previous_otp(self):
        _, first_otp = self._request_otp_and_capture('rotate@gmail.com')
        EmailOTP.objects.update(created_at=timezone.now() - timedelta(seconds=70))

        _, second_otp = self._request_otp_and_capture('rotate@gmail.com')
        first_record = EmailOTP.objects.order_by('created_at').first()
        self.assertTrue(first_record.is_invalidated)

        if first_otp != second_otp:
            fail_res = self.client.post(
                self.verify_otp_url,
                {'email': 'rotate@gmail.com', 'otp': first_otp},
                format='json',
            )
            self.assertEqual(fail_res.status_code, status.HTTP_400_BAD_REQUEST)

        ok_res = self.client.post(
            self.verify_otp_url,
            {'email': 'rotate@gmail.com', 'otp': second_otp},
            format='json',
        )
        self.assertEqual(ok_res.status_code, status.HTTP_200_OK)

    def test_resend_cooldown_and_window_rate_limiting(self):
        self._request_otp_and_capture('ratelimit@gmail.com')

        cooldown_res = self.client.post(
            self.request_otp_url,
            {'email': 'ratelimit@gmail.com'},
            format='json',
        )
        self.assertEqual(cooldown_res.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn('retry_after', cooldown_res.data)

        for _ in range(4):
            EmailOTP.objects.update(
                created_at=timezone.now() - timedelta(seconds=65)
            )
            self._request_otp_and_capture('ratelimit@gmail.com')

        EmailOTP.objects.order_by('-created_at').filter(
            id=EmailOTP.objects.order_by('-created_at').first().id
        ).update(created_at=timezone.now() - timedelta(seconds=65))

        limit_res = self.client.post(
            self.request_otp_url,
            {'email': 'ratelimit@gmail.com'},
            format='json',
        )
        self.assertEqual(limit_res.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_apps_script_provider_posts_json_and_handles_failures(self):
        captured = {}

        def fake_urlopen(request_obj, timeout=12):
            captured['url'] = request_obj.full_url
            captured['payload'] = json.loads(request_obj.data.decode('utf-8'))
            return _FakeHTTPResponse(200, {'status': 'success'})

        provider = GoogleAppsScriptEmailOTPProvider(
            webhook_url='https://script.google.com/macros/s/demo/exec',
            secret='top-secret-key',
        )
        with patch('customers.email_otp.urllib.request.urlopen', side_effect=fake_urlopen):
            provider.send_otp('buyer@gmail.com', '654321', expiry_minutes=5)

        self.assertEqual(captured['url'], 'https://script.google.com/macros/s/demo/exec')
        self.assertEqual(captured['payload']['secret'], 'top-secret-key')
        self.assertEqual(captured['payload']['to'], 'buyer@gmail.com')
        self.assertEqual(captured['payload']['otp'], '654321')
        self.assertEqual(captured['payload']['expiry_minutes'], 5)

        with patch(
            'customers.email_otp.urllib.request.urlopen',
            return_value=_FakeHTTPResponse(200, {'status': 'error', 'message': 'Unauthorized'}),
        ):
            with self.assertRaises(EmailDeliveryError):
                provider.send_otp('buyer@gmail.com', '654321', expiry_minutes=5)

    @override_settings(
        DEBUG=False,
        EMAIL_OTP_DELIVERY_BACKEND='',
        OTP_DELIVERY_BACKEND='',
        GOOGLE_APPS_SCRIPT_OTP_URL='',
        GOOGLE_APPS_SCRIPT_OTP_SECRET='',
    )
    def test_production_fails_safely_without_email_provider(self):
        res = self.client.post(
            self.request_otp_url,
            {'email': 'prod@gmail.com'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(EmailOTP.objects.count(), 0)

    @override_settings(DEBUG=False, EMAIL_OTP_DELIVERY_BACKEND='console')
    def test_production_refuses_console_otp_fallback(self):
        res = self.client.post(
            self.request_otp_url,
            {'email': 'prod@gmail.com'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(EmailOTP.objects.count(), 0)

    def test_unauthenticated_restrictions_optional_mobile_and_logout(self):
        self.assertEqual(
            self.client.get(self.me_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.patch(
                self.me_url,
                {'mobile_number': '9876543210'},
                format='json',
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.post(self.logout_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Authenticate via email OTP
        _, otp_code = self._request_otp_and_capture('me@gmail.com')
        self.client.post(
            self.verify_otp_url,
            {'email': 'me@gmail.com', 'otp': otp_code},
            format='json',
        )

        me_res = self.client.get(self.me_url)
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertEqual(me_res.data['email'], 'me@gmail.com')
        self.assertEqual(me_res.data['mobile_number'], '')
        self.assertNotIn('otp_hash', me_res.data)

        # Invalid mobile rejected
        bad_mobile_res = self.client.patch(
            self.me_url,
            {'mobile_number': '12345'},
            format='json',
        )
        self.assertEqual(bad_mobile_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Optional contact mobile can be saved via PATCH /me/, email stays immutable
        patch_res = self.client.patch(
            self.me_url,
            {'mobile_number': '+91 98765-43210', 'email': 'hacker@gmail.com'},
            format='json',
        )
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['mobile_number'], '9876543210')
        self.assertEqual(patch_res.data['email'], 'me@gmail.com')

        # Blank clears optional contact mobile on profile
        clear_res = self.client.patch(
            self.me_url,
            {'mobile_number': ''},
            format='json',
        )
        self.assertEqual(clear_res.status_code, status.HTTP_200_OK)
        self.assertEqual(clear_res.data['mobile_number'], '')

        # Logout invalidates session
        logout_res = self.client.post(self.logout_url)
        self.assertEqual(logout_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.get(self.me_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_csrf_protection_enforced_on_authenticated_mutations(self):
        csrf_client = APIClient(enforce_csrf_checks=True)
        _, otp_code = self._request_otp_and_capture('csrf@gmail.com')

        csrf_client.post(
            self.verify_otp_url,
            {'email': 'csrf@gmail.com', 'otp': otp_code},
            format='json',
        )

        # Missing CSRF token fails with 403
        no_csrf = csrf_client.patch(
            self.me_url,
            {'mobile_number': '9876543210'},
            format='json',
        )
        self.assertEqual(no_csrf.status_code, status.HTTP_403_FORBIDDEN)

        # Fetch CSRF cookie & send X-CSRFToken -> succeeds
        csrf_res = csrf_client.get(self.csrf_url)
        csrf_token = csrf_res.data['csrfToken']
        ok_patch = csrf_client.patch(
            self.me_url,
            {'mobile_number': '9876543210'},
            format='json',
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(ok_patch.status_code, status.HTTP_200_OK)

    def test_inactive_customer_blocked_from_login_and_session(self):
        customer, _ = Customer.get_or_create_for_email('inactive@gmail.com')
        customer.is_active = False
        customer.save()

        _, otp_code = self._request_otp_and_capture('inactive@gmail.com')
        verify_res = self.client.post(
            self.verify_otp_url,
            {'email': 'inactive@gmail.com', 'otp': otp_code},
            format='json',
        )
        self.assertEqual(verify_res.status_code, status.HTTP_403_FORBIDDEN)

    def test_checkout_requires_mobile_and_preserves_guest_compatibility(self):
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

        # 2. Authenticate via email OTP (no saved mobile number yet)
        _, otp_code = self._request_otp_and_capture('buyer@gmail.com')
        self.client.post(
            self.verify_otp_url,
            {'email': 'buyer@gmail.com', 'otp': otp_code},
            format='json',
        )

        # Order without customer_mobile MUST be rejected even for logged-in email customers
        missing_mobile_res = self.client.post(
            order_url,
            {
                'customer_name': 'Auth User',
                'customer_mobile': '',
                'fulfilment_method': 'store_pickup',
                'items': [{'product_id': product.id, 'variant_id': variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(missing_mobile_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Authenticated customer checkout providing mandatory mobile links Order.customer
        auth_res = self.client.post(
            order_url,
            {
                'customer_name': 'Auth User',
                'customer_mobile': '+91 91234-56789',
                'customer_email': 'buyer@gmail.com',
                'fulfilment_method': 'store_pickup',
                'items': [{'product_id': product.id, 'variant_id': variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(auth_res.status_code, status.HTTP_201_CREATED)
        auth_order = Order.objects.get(order_number=auth_res.data['order_number'])
        self.assertEqual(auth_order.customer.email, 'buyer@gmail.com')
        self.assertEqual(auth_order.customer_mobile, '9123456789')

        # Historical guest order remains untouched
        guest_order.refresh_from_db()
        self.assertIsNone(guest_order.customer)

    def test_profile_name_and_mobile_update_in_my_account(self):
        _, otp_code = self._request_otp_and_capture('profile@gmail.com')
        self.client.post(
            self.verify_otp_url,
            {'email': 'profile@gmail.com', 'otp': otp_code},
            format='json',
        )

        patch_res = self.client.patch(
            self.me_url,
            {
                'name': '  Syed   Farhan  ',
                'mobile_number': '+91 98765-43210',
                'email': 'ignored@gmail.com',
            },
            format='json',
        )
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['name'], 'Syed Farhan')
        self.assertEqual(patch_res.data['mobile_number'], '9876543210')
        self.assertEqual(patch_res.data['email'], 'profile@gmail.com')

        # Clearing mobile & updating name keeps email intact
        clear_res = self.client.patch(
            self.me_url,
            {'name': 'Farhan Ahmed', 'mobile_number': ''},
            format='json',
        )
        self.assertEqual(clear_res.status_code, status.HTTP_200_OK)
        self.assertEqual(clear_res.data['name'], 'Farhan Ahmed')
        self.assertEqual(clear_res.data['mobile_number'], '')
        self.assertEqual(clear_res.data['email'], 'profile@gmail.com')

    def test_authenticated_otp_verified_email_change_and_security_checks(self):
        change_request_url = reverse('auth-email-change-request')
        change_verify_url = reverse('auth-email-change-verify')

        # 1. Unauthenticated requests rejected
        self.assertEqual(
            self.client.post(change_request_url, {'email': 'new@gmail.com'}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.client.post(change_verify_url, {'email': 'new@gmail.com', 'otp': '123456'}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Create another customer owning taken@gmail.com
        Customer.get_or_create_for_email('taken@gmail.com')

        # Log in as primary@gmail.com
        _, login_otp = self._request_otp_and_capture('primary@gmail.com')
        self.client.post(
            self.verify_otp_url,
            {'email': 'primary@gmail.com', 'otp': login_otp},
            format='json',
        )

        # 2. Same email or email belonging to another account rejected cleanly
        same_res = self.client.post(
            change_request_url,
            {'email': 'PRIMARY@gmail.com'},
            format='json',
        )
        self.assertEqual(same_res.status_code, status.HTTP_400_BAD_REQUEST)

        taken_res = self.client.post(
            change_request_url,
            {'email': 'taken@gmail.com'},
            format='json',
        )
        self.assertEqual(taken_res.status_code, status.HTTP_400_BAD_REQUEST)

        # 3. Request OTP to new email address
        before_len = len(InMemoryEmailOTPProvider.outbox)
        req_res = self.client.post(
            change_request_url,
            {'email': 'updated.user@gmail.com'},
            format='json',
        )
        self.assertEqual(req_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), before_len + 1)
        new_email_otp = InMemoryEmailOTPProvider.outbox[-1]['otp_code']

        # Wrong OTP does not change customer email
        wrong_otp = '000000' if new_email_otp != '000000' else '111111'
        bad_verify = self.client.post(
            change_verify_url,
            {'email': 'updated.user@gmail.com', 'otp': wrong_otp},
            format='json',
        )
        self.assertEqual(bad_verify.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get(self.me_url).data['email'], 'primary@gmail.com')

        # 4. Valid OTP updates email on Customer + User without creating duplicate customer
        ok_verify = self.client.post(
            change_verify_url,
            {'email': 'UPDATED.USER@GMAIL.COM', 'otp': new_email_otp},
            format='json',
        )
        self.assertEqual(ok_verify.status_code, status.HTTP_200_OK)
        self.assertEqual(ok_verify.data['customer']['email'], 'updated.user@gmail.com')
        self.assertEqual(Customer.objects.filter(email='primary@gmail.com').count(), 0)
        self.assertEqual(Customer.objects.filter(email='updated.user@gmail.com').count(), 1)
        self.assertEqual(Customer.objects.count(), 2)

        # OTP cannot be replayed after email change
        replay_res = self.client.post(
            change_verify_url,
            {'email': 'updated.user@gmail.com', 'otp': new_email_otp},
            format='json',
        )
        self.assertEqual(replay_res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_csrf_protection_enforced_on_email_change_endpoints(self):
        csrf_client = APIClient(enforce_csrf_checks=True)
        _, otp_code = self._request_otp_and_capture('csrfemail@gmail.com')
        csrf_client.post(
            self.verify_otp_url,
            {'email': 'csrfemail@gmail.com', 'otp': otp_code},
            format='json',
        )

        no_csrf = csrf_client.post(
            reverse('auth-email-change-request'),
            {'email': 'csrfnext@gmail.com'},
            format='json',
        )
        self.assertEqual(no_csrf.status_code, status.HTTP_403_FORBIDDEN)

        csrf_token = csrf_client.get(self.csrf_url).data['csrfToken']
        with_csrf = csrf_client.post(
            reverse('auth-email-change-request'),
            {'email': 'csrfnext@gmail.com'},
            format='json',
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(with_csrf.status_code, status.HTTP_200_OK)
