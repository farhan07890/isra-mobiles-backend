import base64
import hashlib
import hmac
import json
import re
from abc import ABC, abstractmethod
from urllib import error as urllib_error
from urllib import request as urllib_request
from django.conf import settings

_GATEWAY_ID_REGEX = re.compile(r'^[A-Za-z0-9_]{3,100}$')


class PaymentConfigurationError(Exception):
    """Raised when online payment gateway credentials are missing or unsafe."""


class PaymentGatewayError(Exception):
    """Raised when communicating with the external payment gateway fails."""


class SignatureVerificationError(Exception):
    """Raised when a payment checkout or webhook signature is invalid."""


def _is_valid_key_prefix(key_id):
    return key_id.startswith('rzp_test_') or key_id.startswith('rzp_live_')


def is_razorpay_configured():
    if not getattr(settings, 'RAZORPAY_ENABLED', False):
        return False
    key_id = (getattr(settings, 'RAZORPAY_KEY_ID', '') or '').strip()
    key_secret = (getattr(settings, 'RAZORPAY_KEY_SECRET', '') or '').strip()
    if not key_id or not key_secret or not _is_valid_key_prefix(key_id):
        return False
    if key_id.startswith('rzp_live_') and (
        getattr(settings, 'RAZORPAY_TEST_MODE_ONLY', True)
        or getattr(settings, 'DEBUG', False)
    ):
        return False
    return True


def get_razorpay_mode():
    if not is_razorpay_configured():
        return None
    key_id = (getattr(settings, 'RAZORPAY_KEY_ID', '') or '').strip()
    return 'live' if key_id.startswith('rzp_live_') else 'test'


class PaymentGateway(ABC):
    """Abstract gateway interface so additional payment providers can plug in later."""

    gateway_name = ''

    @abstractmethod
    def create_gateway_order(self, *, amount_paise, currency, receipt, notes=None):
        """Create an order at the remote gateway and return its payload."""

    @abstractmethod
    def fetch_payment(self, gateway_payment_id):
        """Fetch authoritative payment state from the remote gateway."""

    @abstractmethod
    def verify_checkout_signature(self, *, gateway_order_id, gateway_payment_id, signature):
        """Verify checkout callback HMAC signature using constant-time comparison."""

    @abstractmethod
    def verify_webhook_signature(self, *, raw_body, signature):
        """Verify webhook HMAC signature using the separate webhook secret."""


class RazorpayGateway(PaymentGateway):
    gateway_name = 'razorpay'
    api_base_url = 'https://api.razorpay.com/v1'
    timeout_seconds = 15

    def __init__(
        self,
        *,
        key_id=None,
        key_secret=None,
        webhook_secret=None,
        require_api_keys=True,
    ):
        self.key_id = (
            getattr(settings, 'RAZORPAY_KEY_ID', '') if key_id is None else key_id
        ).strip()
        self.key_secret = (
            getattr(settings, 'RAZORPAY_KEY_SECRET', '')
            if key_secret is None
            else key_secret
        ).strip()
        self.webhook_secret = (
            getattr(settings, 'RAZORPAY_WEBHOOK_SECRET', '')
            if webhook_secret is None
            else webhook_secret
        ).strip()

        if require_api_keys:
            if not getattr(settings, 'RAZORPAY_ENABLED', False):
                raise PaymentConfigurationError(
                    'Online payment is currently disabled.'
                )
            if not self.key_id or not self.key_secret:
                raise PaymentConfigurationError(
                    'Razorpay payment gateway credentials are not configured.'
                )
            if not _is_valid_key_prefix(self.key_id):
                raise PaymentConfigurationError(
                    'Razorpay Key ID format is invalid.'
                )
            if self.key_id.startswith('rzp_live_') and (
                getattr(settings, 'RAZORPAY_TEST_MODE_ONLY', True)
                or getattr(settings, 'DEBUG', False)
            ):
                raise PaymentConfigurationError(
                    'Live Razorpay keys are blocked while running in test-mode-only or DEBUG configuration.'
                )

    def _auth_header(self):
        token = base64.b64encode(
            f'{self.key_id}:{self.key_secret}'.encode('utf-8')
        ).decode('ascii')
        return f'Basic {token}'

    def _request_json(self, method, path, payload=None):
        url = f'{self.api_base_url}{path}'
        data = None
        headers = {
            'Authorization': self._auth_header(),
            'Accept': 'application/json',
        }
        if payload is not None:
            data = json.dumps(payload).encode('utf-8')
            headers['Content-Type'] = 'application/json'

        req = urllib_request.Request(
            url,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib_request.urlopen(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read().decode('utf-8')
                return json.loads(raw) if raw else {}
        except urllib_error.HTTPError as exc:
            err_body = exc.read().decode('utf-8', errors='replace')
            description = 'Payment gateway rejected the request.'
            try:
                parsed = json.loads(err_body)
                err_desc = parsed.get('error', {}).get('description')
                if err_desc:
                    description = str(err_desc)[:200]
            except (ValueError, AttributeError):
                pass
            raise PaymentGatewayError(description) from exc
        except (urllib_error.URLError, TimeoutError, ValueError) as exc:
            raise PaymentGatewayError(
                'Unable to communicate with Razorpay right now. Please try again.'
            ) from exc

    def create_gateway_order(self, *, amount_paise, currency, receipt, notes=None):
        payload = {
            'amount': int(amount_paise),
            'currency': str(currency).upper(),
            'receipt': str(receipt)[:40],
            'payment_capture': 1,
        }
        if notes:
            payload['notes'] = {str(k): str(v) for k, v in notes.items()}
        return self._request_json('POST', '/orders', payload)

    def fetch_payment(self, gateway_payment_id):
        cleaned_id = str(gateway_payment_id or '').strip()
        if not cleaned_id:
            raise PaymentGatewayError('Gateway payment ID is required.')
        if not _GATEWAY_ID_REGEX.fullmatch(cleaned_id):
            raise PaymentGatewayError('Gateway payment ID format is invalid.')
        return self._request_json('GET', f'/payments/{cleaned_id}')

    def verify_checkout_signature(self, *, gateway_order_id, gateway_payment_id, signature):
        if not gateway_order_id or not gateway_payment_id or not signature:
            return False
        message = f'{gateway_order_id}|{gateway_payment_id}'.encode('utf-8')
        expected = hmac.new(
            self.key_secret.encode('utf-8'),
            message,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, str(signature).strip())

    def verify_webhook_signature(self, *, raw_body, signature):
        if not self.webhook_secret:
            raise PaymentConfigurationError(
                'Razorpay webhook secret is not configured.'
            )
        if not raw_body or not signature:
            return False
        body_bytes = (
            raw_body if isinstance(raw_body, bytes) else str(raw_body).encode('utf-8')
        )
        expected = hmac.new(
            self.webhook_secret.encode('utf-8'),
            body_bytes,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, str(signature).strip())


def get_payment_gateway(gateway_name='razorpay', *, require_api_keys=True):
    if gateway_name == 'razorpay':
        return RazorpayGateway(require_api_keys=require_api_keys)
    raise PaymentConfigurationError(f'Unsupported payment gateway: {gateway_name}')
