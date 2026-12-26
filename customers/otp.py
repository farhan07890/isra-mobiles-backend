from datetime import timedelta
import re
import secrets
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from .email_otp import get_email_otp_provider
from .models import Customer, EmailOTP

OTP_FORMAT_REGEX = re.compile(r'^\d{6}$')


class OTPError(Exception):
    def __init__(self, message, status_code=400, retry_after=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after


class OTPCooldownError(OTPError):
    def __init__(self, message, retry_after):
        super().__init__(message, status_code=429, retry_after=retry_after)


class OTPRateLimitError(OTPError):
    def __init__(self, message, retry_after=None):
        super().__init__(message, status_code=429, retry_after=retry_after)


class OTPVerificationError(OTPError):
    def __init__(self, message, status_code=400):
        super().__init__(message, status_code=status_code)


def _get_otp_settings():
    return {
        'expiry_seconds': getattr(settings, 'OTP_EXPIRY_SECONDS', 300),
        'max_attempts': getattr(settings, 'OTP_MAX_ATTEMPTS', 5),
        'cooldown_seconds': getattr(settings, 'OTP_RESEND_COOLDOWN_SECONDS', 60),
        'request_window_seconds': getattr(settings, 'OTP_REQUEST_WINDOW_SECONDS', 900),
        'request_max_per_window': getattr(settings, 'OTP_REQUEST_MAX_PER_WINDOW', 5),
        'verify_window_seconds': getattr(settings, 'OTP_VERIFY_WINDOW_SECONDS', 900),
        'verify_max_failures_per_window': getattr(
            settings,
            'OTP_VERIFY_MAX_FAILURES_PER_WINDOW',
            15,
        ),
    }


def generate_secure_otp():
    return f'{secrets.randbelow(1_000_000):06d}'


def hash_otp(identifier, raw_otp):
    normalized = str(identifier or '').strip().lower()
    return make_password(f'{normalized}:{raw_otp}')


def verify_otp_hash(identifier, raw_otp, otp_hash):
    normalized = str(identifier or '').strip().lower()
    return check_password(f'{normalized}:{raw_otp}', otp_hash)


def issue_otp(email, requested_ip=None):
    normalized_email = str(email or '').strip().lower()
    cfg = _get_otp_settings()
    now = timezone.now()

    latest_otp = (
        EmailOTP.objects
        .filter(email=normalized_email)
        .order_by('-created_at')
        .first()
    )
    if latest_otp is not None:
        elapsed = (now - latest_otp.created_at).total_seconds()
        if elapsed < cfg['cooldown_seconds']:
            retry_after = max(1, int(cfg['cooldown_seconds'] - elapsed + 0.999))
            raise OTPCooldownError(
                f'Please wait {retry_after} seconds before requesting another OTP.',
                retry_after=retry_after,
            )

    window_start = now - timedelta(seconds=cfg['request_window_seconds'])
    recent_request_count = EmailOTP.objects.filter(
        email=normalized_email,
        created_at__gte=window_start,
    ).count()
    if recent_request_count >= cfg['request_max_per_window']:
        raise OTPRateLimitError(
            'Too many OTP requests for this email address. Please try again later.',
            retry_after=cfg['request_window_seconds'],
        )

    raw_otp = generate_secure_otp()
    otp_hash = hash_otp(normalized_email, raw_otp)
    expires_at = now + timedelta(seconds=cfg['expiry_seconds'])
    expiry_minutes = max(1, cfg['expiry_seconds'] // 60)
    provider = get_email_otp_provider()

    with transaction.atomic():
        EmailOTP.objects.select_for_update().filter(
            email=normalized_email,
            is_used=False,
            is_invalidated=False,
        ).update(is_invalidated=True)

        EmailOTP.objects.create(
            email=normalized_email,
            otp_hash=otp_hash,
            expires_at=expires_at,
            max_attempts=cfg['max_attempts'],
            requested_ip=requested_ip,
        )

        # Deliver inside transaction so provider failures roll back un-delivered OTPs
        provider.send_otp(normalized_email, raw_otp, expiry_minutes=expiry_minutes)

    return {
        'cooldown_seconds': cfg['cooldown_seconds'],
        'expires_in_seconds': cfg['expiry_seconds'],
    }


def _consume_verified_email_otp(email, raw_otp, on_verified):
    normalized_email = str(email or '').strip().lower()
    cfg = _get_otp_settings()
    otp_code = str(raw_otp or '').strip()

    if not OTP_FORMAT_REGEX.fullmatch(otp_code):
        raise OTPVerificationError('Enter a valid 6-digit OTP.')

    now = timezone.now()
    window_start = now - timedelta(seconds=cfg['verify_window_seconds'])
    recent_failures = (
        EmailOTP.objects
        .filter(email=normalized_email, created_at__gte=window_start)
        .aggregate(total_attempts=Sum('attempt_count'))
        .get('total_attempts')
        or 0
    )
    if recent_failures >= cfg['verify_max_failures_per_window']:
        raise OTPRateLimitError(
            'Too many failed OTP verification attempts. Please try again later.',
            retry_after=cfg['verify_window_seconds'],
        )

    failure_error = None
    outcome = None

    with transaction.atomic():
        otp_record = (
            EmailOTP.objects
            .select_for_update()
            .filter(
                email=normalized_email,
                is_used=False,
                is_invalidated=False,
            )
            .order_by('-created_at')
            .first()
        )

        if otp_record is None:
            failure_error = OTPVerificationError(
                'Invalid or expired OTP. Please request a new OTP.'
            )
        elif now >= otp_record.expires_at:
            otp_record.is_invalidated = True
            otp_record.save(update_fields=['is_invalidated'])
            failure_error = OTPVerificationError(
                'This OTP has expired. Please request a new OTP.'
            )
        elif otp_record.attempt_count >= otp_record.max_attempts:
            otp_record.is_invalidated = True
            otp_record.save(update_fields=['is_invalidated'])
            failure_error = OTPVerificationError(
                'Maximum verification attempts exceeded. Please request a new OTP.'
            )
        elif not verify_otp_hash(normalized_email, otp_code, otp_record.otp_hash):
            otp_record.attempt_count += 1
            fields_to_update = ['attempt_count']
            if otp_record.attempt_count >= otp_record.max_attempts:
                otp_record.is_invalidated = True
                fields_to_update.append('is_invalidated')
            otp_record.save(update_fields=fields_to_update)

            if otp_record.is_invalidated:
                failure_error = OTPVerificationError(
                    'Maximum verification attempts exceeded. Please request a new OTP.'
                )
            else:
                remaining = otp_record.max_attempts - otp_record.attempt_count
                failure_error = OTPVerificationError(
                    f'Invalid OTP. {remaining} attempt(s) remaining.'
                )
        else:
            otp_record.is_used = True
            otp_record.used_at = now
            otp_record.save(update_fields=['is_used', 'used_at'])
            outcome, failure_error = on_verified(normalized_email)

    if failure_error is not None:
        raise failure_error

    return outcome


def verify_otp_and_login_customer(email, raw_otp):
    def _login_verified_email(normalized_email):
        customer, created = Customer.get_or_create_for_email(normalized_email)
        if not customer.is_active or not customer.user.is_active:
            return None, OTPVerificationError(
                'This customer account is inactive.',
                status_code=403,
            )
        return (customer, created), None

    return _consume_verified_email_otp(email, raw_otp, _login_verified_email)


def request_email_change_otp(customer, new_email, requested_ip=None):
    normalized_email = str(new_email or '').strip().lower()
    if customer.email and customer.email.strip().lower() == normalized_email:
        raise OTPError(
            'Enter a different email address from your current one.',
            status_code=400,
        )

    if Customer.objects.filter(email__iexact=normalized_email).exclude(pk=customer.pk).exists():
        raise OTPError(
            'This email address is already registered to another account.',
            status_code=400,
        )

    return issue_otp(normalized_email, requested_ip=requested_ip)


def verify_and_update_customer_email(customer, new_email, raw_otp):
    def _apply_verified_email(normalized_email):
        locked_customer = (
            Customer.objects
            .select_for_update()
            .select_related('user')
            .get(pk=customer.pk)
        )
        if not locked_customer.is_active or not locked_customer.user.is_active:
            return None, OTPVerificationError(
                'This customer account is inactive.',
                status_code=403,
            )

        if (
            Customer.objects
            .filter(email__iexact=normalized_email)
            .exclude(pk=locked_customer.pk)
            .exists()
        ):
            return None, OTPVerificationError(
                'This email address is already registered to another account.',
                status_code=400,
            )

        locked_customer.email = normalized_email
        locked_customer.save(update_fields=['email', 'updated_at'])
        locked_customer.user.email = normalized_email
        locked_customer.user.save(update_fields=['email'])
        return locked_customer, None

    return _consume_verified_email_otp(new_email, raw_otp, _apply_verified_email)
