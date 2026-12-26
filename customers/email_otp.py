import json
import logging
import os
import urllib.error
import urllib.request
from django.conf import settings
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)


class EmailDeliveryError(Exception):
    pass


class EmailProviderNotConfiguredError(EmailDeliveryError):
    pass


class BaseEmailOTPProvider:
    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> None:
        raise NotImplementedError


class ConsoleEmailOTPProvider(BaseEmailOTPProvider):
    """Development-only OTP delivery backend printing Email OTPs to the server console."""

    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> None:
        if not settings.DEBUG:
            raise EmailProviderNotConfiguredError(
                'Console OTP delivery cannot be used when DEBUG is False.'
            )
        message = (
            f'[ISRA MOBILES DEV EMAIL OTP] {email} -> {otp_code} '
            f'(expires in {expiry_minutes} minutes)'
        )
        print(message, flush=True)
        logger.info(message)


class InMemoryEmailOTPProvider(BaseEmailOTPProvider):
    """Test-only backend capturing issued Email OTP messages in memory."""

    outbox = []

    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> None:
        self.outbox.append({
            'email': email,
            'otp_code': otp_code,
            'expiry_minutes': expiry_minutes,
        })


class UnconfiguredProductionEmailOTPProvider(BaseEmailOTPProvider):
    """Fail-safe guard used in production until Email OTP webhook settings exist."""

    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> None:
        raise EmailProviderNotConfiguredError(
            'No production Email OTP delivery backend is configured.'
        )


class GoogleAppsScriptEmailOTPProvider(BaseEmailOTPProvider):
    """
    Delivers OTP emails over HTTPS port 443 via a user-owned Google Apps Script Web App
    using Gmail (`MailApp.sendEmail`)—free forever without SMTP ports or custom domains.
    """

    def __init__(self, webhook_url='', secret='', timeout_seconds=12):
        self.webhook_url = (
            webhook_url
            or getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_URL', '')
            or os.getenv('GOOGLE_APPS_SCRIPT_OTP_URL', '')
        ).strip()
        self.secret = (
            secret
            or getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_SECRET', '')
            or os.getenv('GOOGLE_APPS_SCRIPT_OTP_SECRET', '')
        ).strip()
        self.timeout_seconds = timeout_seconds

    def send_otp(self, email: str, otp_code: str, expiry_minutes: int) -> None:
        if not self.webhook_url or not self.secret:
            raise EmailProviderNotConfiguredError(
                'Google Apps Script OTP webhook URL or secret is not configured.'
            )

        payload = {
            'secret': self.secret,
            'to': email,
            'subject': 'ISRA MOBILES — Your Verification Code',
            'otp': otp_code,
            'expiry_minutes': expiry_minutes,
            'text': (
                f'Your ISRA MOBILES verification code is {otp_code}. '
                f'It expires in {expiry_minutes} minutes. Do not share this code with anyone.'
            ),
            'html': (
                '<div style="font-family:Arial,sans-serif;max-width:480px;margin:0 auto;padding:24px;border:1px solid #e0dcd3;">'
                '<p style="font-size:11px;letter-spacing:0.1em;text-transform:uppercase;color:#0F5C4D;margin:0 0 8px;">ISRA MOBILES // ACCOUNT SIGN IN</p>'
                '<h2 style="margin:0 0 12px;color:#141615;">Your verification code</h2>'
                f'<p style="font-size:28px;font-weight:700;letter-spacing:6px;margin:16px 0;padding:14px 18px;background:#faf8f4;border:1px solid #c5bfb3;text-align:center;color:#141615;">{otp_code}</p>'
                f'<p style="font-size:13px;color:#525552;line-height:1.5;">Enter this 6-digit code to sign in to your ISRA MOBILES account. This code expires in {expiry_minutes} minutes.</p>'
                '<p style="font-size:12px;color:#6e706c;margin-top:20px;">If you did not request this login, you can safely ignore this email.</p>'
                '</div>'
            ),
        }

        request_obj = urllib.request.Request(
            self.webhook_url,
            data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )

        try:
            with urllib.request.urlopen(request_obj, timeout=self.timeout_seconds) as response:
                status_code = getattr(response, 'status', 200)
                raw_body = response.read().decode('utf-8', errors='replace')
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            logger.error('Apps Script OTP webhook network failure: %s', exc)
            raise EmailDeliveryError('Unable to reach OTP email service.') from exc

        if status_code >= 400:
            logger.error('Apps Script OTP webhook returned HTTP %s', status_code)
            raise EmailDeliveryError('OTP email service rejected the request.')

        try:
            parsed = json.loads(raw_body)
        except (TypeError, ValueError) as exc:
            logger.error('Apps Script OTP webhook returned invalid JSON.')
            raise EmailDeliveryError('Unexpected response from OTP email service.') from exc

        if not isinstance(parsed, dict) or parsed.get('status') != 'success':
            err_msg = (parsed or {}).get('message') if isinstance(parsed, dict) else 'Delivery failed'
            logger.error('Apps Script OTP webhook failed: %s', err_msg)
            raise EmailDeliveryError('OTP email service could not send the code.')


def get_email_otp_provider() -> BaseEmailOTPProvider:
    backend_setting = (
        getattr(settings, 'EMAIL_OTP_DELIVERY_BACKEND', '')
        or os.getenv('EMAIL_OTP_DELIVERY_BACKEND', '')
        or getattr(settings, 'OTP_DELIVERY_BACKEND', '')
        or os.getenv('OTP_DELIVERY_BACKEND', '')
    )
    backend = str(backend_setting or '').strip()

    apps_script_url = (
        getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_URL', '')
        or os.getenv('GOOGLE_APPS_SCRIPT_OTP_URL', '')
    ).strip()
    apps_script_secret = (
        getattr(settings, 'GOOGLE_APPS_SCRIPT_OTP_SECRET', '')
        or os.getenv('GOOGLE_APPS_SCRIPT_OTP_SECRET', '')
    ).strip()

    if not backend:
        if apps_script_url and apps_script_secret:
            return GoogleAppsScriptEmailOTPProvider(
                webhook_url=apps_script_url,
                secret=apps_script_secret,
            )
        if settings.DEBUG:
            return ConsoleEmailOTPProvider()
        return UnconfiguredProductionEmailOTPProvider()

    normalized = backend.lower()
    if normalized == 'console':
        if not settings.DEBUG:
            raise EmailProviderNotConfiguredError(
                'Console OTP delivery is disabled in production (DEBUG=False).'
            )
        return ConsoleEmailOTPProvider()

    if normalized == 'in_memory':
        return InMemoryEmailOTPProvider()

    if normalized == 'unconfigured':
        return UnconfiguredProductionEmailOTPProvider()

    if normalized == 'apps_script':
        return GoogleAppsScriptEmailOTPProvider(
            webhook_url=apps_script_url,
            secret=apps_script_secret,
        )

    try:
        provider_cls = import_string(backend)
    except ImportError as exc:
        raise EmailProviderNotConfiguredError(
            f'Configured Email OTP provider "{backend}" could not be imported.'
        ) from exc

    if not isinstance(provider_cls, type) or not issubclass(provider_cls, BaseEmailOTPProvider):
        raise EmailProviderNotConfiguredError(
            f'Configured Email OTP provider "{backend}" must inherit from BaseEmailOTPProvider.'
        )

    return provider_cls()
