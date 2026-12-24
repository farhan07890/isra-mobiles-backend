import logging
import os
from django.conf import settings
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)


class SMSDeliveryError(Exception):
    pass


class SMSProviderNotConfiguredError(SMSDeliveryError):
    pass


class BaseSMSProvider:
    def send_otp(self, mobile_number: str, otp_code: str, expiry_minutes: int) -> None:
        raise NotImplementedError


class ConsoleSMSProvider(BaseSMSProvider):
    """Development-only OTP delivery backend that outputs OTPs to the Django console."""

    def send_otp(self, mobile_number: str, otp_code: str, expiry_minutes: int) -> None:
        if not settings.DEBUG:
            raise SMSProviderNotConfiguredError(
                'Console OTP delivery cannot be used when DEBUG is False.'
            )
        message = (
            f'[ISRA MOBILES DEV OTP] +91 {mobile_number} -> {otp_code} '
            f'(expires in {expiry_minutes} minutes)'
        )
        print(message, flush=True)
        logger.info(message)


class InMemorySMSProvider(BaseSMSProvider):
    """Test-only backend capturing issued OTP messages in memory."""

    outbox = []

    def send_otp(self, mobile_number: str, otp_code: str, expiry_minutes: int) -> None:
        self.outbox.append({
            'mobile_number': mobile_number,
            'otp_code': otp_code,
            'expiry_minutes': expiry_minutes,
        })


class UnconfiguredProductionSMSProvider(BaseSMSProvider):
    """Fail-safe guard used in production until a real SMS provider is configured."""

    def send_otp(self, mobile_number: str, otp_code: str, expiry_minutes: int) -> None:
        raise SMSProviderNotConfiguredError(
            'No production SMS provider is configured.'
        )


def get_sms_provider() -> BaseSMSProvider:
    backend_setting = getattr(settings, 'OTP_DELIVERY_BACKEND', '') or os.getenv(
        'OTP_DELIVERY_BACKEND',
        '',
    )
    backend = str(backend_setting).strip()

    if not backend:
        if settings.DEBUG:
            return ConsoleSMSProvider()
        return UnconfiguredProductionSMSProvider()

    normalized = backend.lower()
    if normalized == 'console':
        if not settings.DEBUG:
            raise SMSProviderNotConfiguredError(
                'Console OTP delivery is disabled in production (DEBUG=False).'
            )
        return ConsoleSMSProvider()

    if normalized == 'in_memory':
        return InMemorySMSProvider()

    if normalized == 'unconfigured':
        return UnconfiguredProductionSMSProvider()

    try:
        provider_cls = import_string(backend)
    except ImportError as exc:
        raise SMSProviderNotConfiguredError(
            f'Configured SMS provider "{backend}" could not be imported.'
        ) from exc

    if not isinstance(provider_cls, type) or not issubclass(provider_cls, BaseSMSProvider):
        raise SMSProviderNotConfiguredError(
            f'Configured SMS provider "{backend}" must inherit from BaseSMSProvider.'
        )

    return provider_cls()
