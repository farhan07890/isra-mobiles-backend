import hashlib
import hmac
import json
import logging
import re
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from notifications.services import (
    notify_manual_upi_rejected,
    notify_payment_captured,
    notify_payment_failed,
)
from orders.emails import send_order_emails
from orders.lifecycle import transition_order_status
from orders.models import Order, OrderStatusHistory
from .gateway import (
    PaymentConfigurationError,
    PaymentGatewayError,
    SignatureVerificationError,
    get_payment_gateway,
)
from .models import (
    ManualUPIPayment,
    ManualUPIPaymentAuditLog,
    MerchantUPIQRConfig,
    PaymentAttempt,
    WebhookEvent,
)

logger = logging.getLogger(__name__)


class PaymentStateError(Exception):
    """Raised when an order's current state cannot accept payment actions."""

    def __init__(self, message, *, status_code=400, code='invalid_payment_state'):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class PaymentExpiredError(PaymentStateError):
    """Raised when an unpaid online order has passed its payment window."""

    def __init__(self, message, *, submission=None, order=None):
        super().__init__(message, status_code=410, code='order_payment_expired')
        self.submission = submission
        self.order = order


def hash_guest_access_token(raw_token):
    return hashlib.sha256(str(raw_token).encode('utf-8')).hexdigest()


def verify_guest_access_token(order, provided_token):
    if not order or not order.guest_access_token_hash or not provided_token:
        return False
    expected_hash = order.guest_access_token_hash
    candidate_hash = hash_guest_access_token(str(provided_token).strip())
    return hmac.compare_digest(expected_hash, candidate_hash)


def authorize_order_access(order, *, customer=None, guest_token=''):
    """Verify either authenticated customer ownership or unguessable guest token."""
    if order.customer_id is not None:
        if customer is None or order.customer_id != customer.id:
            raise PermissionDenied('You do not have permission to access this order.')
        return

    if not verify_guest_access_token(order, guest_token):
        raise PermissionDenied('Valid order access credentials are required.')


def is_order_payment_expired(order, *, at_time=None):
    if order.payment_method not in (
        Order.PaymentMethod.RAZORPAY,
        Order.PaymentMethod.UPI_QR,
    ):
        return False
    if order.payment_status == Order.PaymentStatus.PAID:
        return False
    if not order.payment_expires_at:
        return False
    now = at_time or timezone.now()
    return now >= order.payment_expires_at


def _sanitize_failure_text(raw_text, *, max_length=255):
    cleaned = ' '.join(str(raw_text or '').split())
    return cleaned[:max_length]


def _order_amount_paise(order):
    return int((order.total * Decimal('100')).quantize(Decimal('1')))


def expire_unpaid_order(order, *, reason=None):
    """Cancel an expired unpaid online order and release its reserved stock once."""
    cancel_note = (
        reason
        or 'Order cancelled automatically because the online payment window expired.'
    )
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        if locked_order.payment_status == Order.PaymentStatus.PAID:
            return False

        # Never expire if a captured attempt or verified/recovery manual UPI exists
        if locked_order.payment_attempts.filter(
            status=PaymentAttempt.Status.CAPTURED
        ).exists():
            return False
        if locked_order.manual_upi_payments.filter(
            status__in=[
                ManualUPIPayment.Status.VERIFIED,
                ManualUPIPayment.Status.NEEDS_RECOVERY,
            ]
        ).exists():
            return False

        locked_order.payment_attempts.filter(
            status__in=[
                PaymentAttempt.Status.CREATED,
                PaymentAttempt.Status.AUTHORIZED,
            ]
        ).update(
            status=PaymentAttempt.Status.EXPIRED,
            failure_reason='Order payment window expired before capture.',
            updated_at=timezone.now(),
        )

        if locked_order.order_status == Order.OrderStatus.CANCELLED:
            return False

        transition_order_status(
            locked_order,
            Order.OrderStatus.CANCELLED,
            changed_by=None,
            note=cancel_note,
            is_customer_visible=True,
        )
        return True


def _mark_payment_captured(
    order,
    attempt,
    *,
    gateway_payment_id,
    verified_via,
):
    now = timezone.now()
    attempt.gateway_payment_id = gateway_payment_id
    attempt.status = PaymentAttempt.Status.CAPTURED
    attempt.failure_code = ''
    attempt.failure_reason = ''
    attempt.verified_via = verified_via
    attempt.verified_at = now
    attempt.save(
        update_fields=[
            'gateway_payment_id',
            'status',
            'failure_code',
            'failure_reason',
            'verified_via',
            'verified_at',
            'updated_at',
        ]
    )

    if order.payment_status != Order.PaymentStatus.PAID:
        order.payment_status = Order.PaymentStatus.PAID
        order.save(update_fields=['payment_status', 'updated_at'])
        notify_payment_captured(order)
        transaction.on_commit(
            lambda order_id=order.id: send_order_emails(
                order_id,
                event='payment_captured',
            )
        )


def _mark_attempt_needs_recovery(
    order,
    attempt,
    *,
    gateway_payment_id,
    verified_via,
):
    attempt.gateway_payment_id = gateway_payment_id
    attempt.status = PaymentAttempt.Status.NEEDS_RECOVERY
    attempt.failure_code = 'CAPTURED_AFTER_EXPIRY'
    attempt.failure_reason = (
        'Payment captured by gateway after order expired or was cancelled. '
        'Manual refund or fulfillment recovery required.'
    )
    attempt.verified_via = verified_via
    attempt.verified_at = timezone.now()
    attempt.save(
        update_fields=[
            'gateway_payment_id',
            'status',
            'failure_code',
            'failure_reason',
            'verified_via',
            'verified_at',
            'updated_at',
        ]
    )
    OrderStatusHistory.objects.create(
        order=order,
        previous_status=order.order_status,
        new_status=order.order_status,
        changed_by=None,
        note=(
            f'Payment {attempt.reference} ({gateway_payment_id}) captured after '
            'order expiry/cancellation; flagged for manual recovery.'
        ),
        is_customer_visible=False,
    )


def initiate_payment_for_order(order, *, gateway_name='razorpay'):
    """Create or reuse an active Razorpay payment order from server-side Order total."""
    gateway = get_payment_gateway(gateway_name, require_api_keys=True)
    should_expire = False

    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)

        if locked_order.payment_method != Order.PaymentMethod.RAZORPAY:
            raise PaymentStateError(
                'Online Razorpay checkout is only available for orders using Razorpay.',
                status_code=400,
                code='invalid_payment_method',
            )

        if locked_order.payment_status == Order.PaymentStatus.PAID:
            raise PaymentStateError(
                'This order has already been paid.',
                status_code=409,
                code='already_paid',
            )

        if locked_order.order_status == Order.OrderStatus.CANCELLED:
            raise PaymentStateError(
                'This order has been cancelled and cannot accept payments.',
                status_code=400,
                code='order_cancelled',
            )

        if is_order_payment_expired(locked_order):
            should_expire = True
        else:
            expected_paise = _order_amount_paise(locked_order)
            if expected_paise <= 0:
                raise PaymentStateError(
                    'Order payable amount must be greater than zero.',
                    status_code=400,
                    code='invalid_amount',
                )

            currency = getattr(settings, 'RAZORPAY_CURRENCY', 'INR')
            active_attempt = (
                PaymentAttempt.objects
                .select_for_update()
                .filter(
                    order=locked_order,
                    gateway=gateway.gateway_name,
                    status=PaymentAttempt.Status.CREATED,
                )
                .first()
            )
            if (
                active_attempt is not None
                and active_attempt.gateway_order_id
                and active_attempt.amount_paise == expected_paise
                and active_attempt.currency == currency
            ):
                return active_attempt, False, locked_order, gateway.key_id

            attempt = PaymentAttempt.objects.create(
                order=locked_order,
                gateway=gateway.gateway_name,
                amount=locked_order.total,
                amount_paise=expected_paise,
                currency=currency,
                status=PaymentAttempt.Status.CREATED,
            )

            gw_order = gateway.create_gateway_order(
                amount_paise=expected_paise,
                currency=currency,
                receipt=attempt.reference,
                notes={
                    'order_number': locked_order.order_number,
                    'attempt_reference': attempt.reference,
                },
            )
            gw_order_id = str(gw_order.get('id') or '').strip()
            if not gw_order_id:
                raise PaymentGatewayError(
                    'Razorpay did not return a valid gateway order ID.'
                )

            gw_amount = gw_order.get('amount')
            gw_currency = str(gw_order.get('currency') or currency).upper()
            if (gw_amount is not None and int(gw_amount) != expected_paise) or (
                gw_currency != currency
            ):
                raise PaymentGatewayError(
                    'Gateway order amount or currency mismatch.'
                )

            attempt.gateway_order_id = gw_order_id
            attempt.save(update_fields=['gateway_order_id', 'updated_at'])

            if locked_order.payment_status == Order.PaymentStatus.FAILED:
                locked_order.payment_status = Order.PaymentStatus.PENDING
                locked_order.save(update_fields=['payment_status', 'updated_at'])

            return attempt, True, locked_order, gateway.key_id

    if should_expire:
        expire_unpaid_order(order)
        raise PaymentExpiredError(
            'Your payment window for this order has expired and reserved stock has been released. '
            'Please place a new order.'
        )


def verify_and_complete_payment(
    order,
    *,
    gateway_order_id,
    gateway_payment_id,
    signature,
    source='checkout_verify',
):
    """Verify Razorpay checkout signature + authoritative gateway capture state."""
    gateway = get_payment_gateway('razorpay', require_api_keys=True)

    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        attempt = (
            PaymentAttempt.objects
            .select_for_update()
            .filter(
                order=locked_order,
                gateway=PaymentAttempt.Gateway.RAZORPAY,
                gateway_order_id=gateway_order_id,
            )
            .first()
        )
        if attempt is None:
            raise PaymentStateError(
                'No matching payment attempt was found for this order.',
                status_code=400,
                code='attempt_not_found',
            )

        # Idempotent replay guard for already verified payment
        if (
            attempt.status == PaymentAttempt.Status.CAPTURED
            and attempt.gateway_payment_id == gateway_payment_id
            and locked_order.payment_status == Order.PaymentStatus.PAID
        ):
            if not gateway.verify_checkout_signature(
                gateway_order_id=attempt.gateway_order_id,
                gateway_payment_id=gateway_payment_id,
                signature=signature,
            ):
                raise SignatureVerificationError(
                    'Payment signature verification failed.'
                )
            return {
                'verified': True,
                'captured': True,
                'idempotent': True,
                'attempt': attempt,
                'order': locked_order,
            }

        if locked_order.payment_status == Order.PaymentStatus.PAID:
            raise PaymentStateError(
                'This order is already paid via a different transaction.',
                status_code=409,
                code='already_paid_conflict',
            )

        if PaymentAttempt.objects.filter(
            gateway_payment_id=gateway_payment_id
        ).exclude(pk=attempt.pk).exists():
            raise PaymentStateError(
                'This payment ID is already associated with another payment attempt.',
                status_code=409,
                code='payment_replay_rejected',
            )

        # Verify HMAC signature using SERVER-STORED gateway_order_id
        if not gateway.verify_checkout_signature(
            gateway_order_id=attempt.gateway_order_id,
            gateway_payment_id=gateway_payment_id,
            signature=signature,
        ):
            raise SignatureVerificationError(
                'Payment signature verification failed.'
            )

        payment_info = gateway.fetch_payment(gateway_payment_id)
        fetched_id = str(payment_info.get('id') or '').strip()
        fetched_order_id = str(payment_info.get('order_id') or '').strip()
        fetched_amount = payment_info.get('amount')
        fetched_currency = str(payment_info.get('currency') or '').upper()
        fetched_status = str(payment_info.get('status') or '').lower()

        if fetched_id != gateway_payment_id or fetched_order_id != attempt.gateway_order_id:
            raise PaymentStateError(
                'Gateway payment details do not match this order.',
                status_code=400,
                code='payment_order_mismatch',
            )

        try:
            fetched_amount_int = int(fetched_amount)
        except (TypeError, ValueError):
            fetched_amount_int = -1

        if (
            fetched_amount_int != attempt.amount_paise
            or fetched_currency != attempt.currency.upper()
        ):
            attempt.status = PaymentAttempt.Status.FAILED
            attempt.failure_code = 'AMOUNT_CURRENCY_MISMATCH'
            attempt.failure_reason = (
                'Verified payment amount or currency did not match expected order total.'
            )
            attempt.save(
                update_fields=['status', 'failure_code', 'failure_reason', 'updated_at']
            )
            raise PaymentStateError(
                'Verified payment amount or currency does not match the order total.',
                status_code=400,
                code='amount_mismatch',
            )

        # Guard expired / cancelled orders so they cannot later be fulfilled blindly
        order_expired_or_cancelled = (
            locked_order.order_status == Order.OrderStatus.CANCELLED
            or is_order_payment_expired(locked_order)
        )
        if order_expired_or_cancelled:
            if fetched_status == 'captured':
                _mark_attempt_needs_recovery(
                    locked_order,
                    attempt,
                    gateway_payment_id=gateway_payment_id,
                    verified_via=source,
                )
                raise PaymentExpiredError(
                    'This order expired or was cancelled before payment completed. '
                    'Your payment reference has been flagged for recovery.'
                )
            attempt.status = PaymentAttempt.Status.EXPIRED
            attempt.failure_reason = 'Order expired or cancelled before capture.'
            attempt.save(update_fields=['status', 'failure_reason', 'updated_at'])
            raise PaymentExpiredError(
                'This order has expired or been cancelled.'
            )

        if fetched_status == 'captured':
            _mark_payment_captured(
                locked_order,
                attempt,
                gateway_payment_id=gateway_payment_id,
                verified_via=source,
            )
            return {
                'verified': True,
                'captured': True,
                'idempotent': False,
                'attempt': attempt,
                'order': locked_order,
            }

        if fetched_status == 'authorized':
            attempt.gateway_payment_id = gateway_payment_id
            attempt.status = PaymentAttempt.Status.AUTHORIZED
            attempt.failure_code = ''
            attempt.failure_reason = ''
            attempt.save(
                update_fields=[
                    'gateway_payment_id',
                    'status',
                    'failure_code',
                    'failure_reason',
                    'updated_at',
                ]
            )
            return {
                'verified': True,
                'captured': False,
                'idempotent': False,
                'attempt': attempt,
                'order': locked_order,
            }

        err_code = _sanitize_failure_text(
            payment_info.get('error_code') or f'GATEWAY_{fetched_status.upper()}',
            max_length=80,
        )
        err_desc = _sanitize_failure_text(
            payment_info.get('error_description')
            or f'Payment status returned as {fetched_status or "unsuccessful"}.'
        )
        attempt.gateway_payment_id = gateway_payment_id
        attempt.status = PaymentAttempt.Status.FAILED
        attempt.failure_code = err_code
        attempt.failure_reason = err_desc
        attempt.save(
            update_fields=[
                'gateway_payment_id',
                'status',
                'failure_code',
                'failure_reason',
                'updated_at',
            ]
        )
        if locked_order.payment_status != Order.PaymentStatus.PAID:
            locked_order.payment_status = Order.PaymentStatus.FAILED
            locked_order.save(update_fields=['payment_status', 'updated_at'])

        raise PaymentStateError(
            err_desc or 'Payment could not be completed.',
            status_code=400,
            code='payment_not_captured',
        )


def record_verified_failure(
    order,
    *,
    gateway_order_id,
    gateway_payment_id='',
    error_code='',
    error_description='',
):
    """Safely record payment failure without releasing reserved inventory."""
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        if locked_order.payment_status == Order.PaymentStatus.PAID:
            return None

        attempt = (
            PaymentAttempt.objects
            .select_for_update()
            .filter(
                order=locked_order,
                gateway=PaymentAttempt.Gateway.RAZORPAY,
                gateway_order_id=gateway_order_id,
            )
            .first()
        )
        if attempt is None or attempt.status == PaymentAttempt.Status.CAPTURED:
            return attempt

        resolved_code = _sanitize_failure_text(error_code, max_length=80)
        resolved_reason = _sanitize_failure_text(error_description)

        # Verify against Razorpay when payment ID is supplied so spoofed client errors are ignored
        if gateway_payment_id:
            try:
                gateway = get_payment_gateway('razorpay', require_api_keys=True)
                payment_info = gateway.fetch_payment(gateway_payment_id)
                if str(payment_info.get('order_id') or '') != attempt.gateway_order_id:
                    return attempt
                gw_status = str(payment_info.get('status') or '').lower()
                if gw_status != 'failed':
                    return attempt
                resolved_code = _sanitize_failure_text(
                    payment_info.get('error_code') or resolved_code,
                    max_length=80,
                )
                resolved_reason = _sanitize_failure_text(
                    payment_info.get('error_description') or resolved_reason
                )
                attempt.gateway_payment_id = gateway_payment_id
            except (PaymentConfigurationError, PaymentGatewayError):
                # Do not blindly downgrade payment status if gateway verification failed
                return attempt
        else:
            # Unverified browser callback without gateway payment ID: keep stock & attempt retryable
            return attempt

        attempt.status = PaymentAttempt.Status.FAILED
        attempt.failure_code = resolved_code or 'PAYMENT_FAILED'
        attempt.failure_reason = resolved_reason or 'Payment failed at gateway.'
        attempt.save(
            update_fields=[
                'gateway_payment_id',
                'status',
                'failure_code',
                'failure_reason',
                'updated_at',
            ]
        )
        locked_order.payment_status = Order.PaymentStatus.FAILED
        locked_order.save(update_fields=['payment_status', 'updated_at'])
        notify_payment_failed(locked_order, attempt)
        return attempt


def process_razorpay_webhook(*, raw_body, signature, event_id_header=''):
    """Verify webhook signature using webhook secret and apply idempotent state updates."""
    gateway = get_payment_gateway('razorpay', require_api_keys=False)
    if not gateway.verify_webhook_signature(raw_body=raw_body, signature=signature):
        raise SignatureVerificationError('Invalid webhook signature.')

    try:
        payload = json.loads(raw_body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError('Invalid JSON webhook payload.') from exc

    if not isinstance(payload, dict):
        raise ValidationError('Invalid webhook payload format.')

    event_type = str(payload.get('event') or '').strip()
    payment_entity = (
        payload.get('payload', {}).get('payment', {}).get('entity', {})
        if isinstance(payload.get('payload'), dict)
        else {}
    )
    if not isinstance(payment_entity, dict):
        payment_entity = {}

    gw_payment_id = str(payment_entity.get('id') or '').strip()
    gw_order_id = str(payment_entity.get('order_id') or '').strip()

    raw_event_id = (event_id_header or '').strip()
    if not raw_event_id:
        digest = hashlib.sha256(raw_body).hexdigest()[:32]
        raw_event_id = f'{event_type or "unknown"}:{gw_payment_id or digest}'

    with transaction.atomic():
        try:
            webhook_event = WebhookEvent.objects.create(
                gateway=PaymentAttempt.Gateway.RAZORPAY,
                event_id=raw_event_id[:120],
                event_type=event_type[:80],
                gateway_order_id=gw_order_id[:100],
                gateway_payment_id=gw_payment_id[:100],
                processing_status=WebhookEvent.ProcessingStatus.RECEIVED,
            )
        except IntegrityError:
            return {'status': 'duplicate_ignored', 'event_id': raw_event_id}

        if event_type not in ('payment.captured', 'payment.failed'):
            webhook_event.processing_status = WebhookEvent.ProcessingStatus.IGNORED
            webhook_event.note = 'Unsupported event type.'
            webhook_event.save(update_fields=['processing_status', 'note'])
            return {'status': 'ignored', 'event_id': raw_event_id}

        attempt = (
            PaymentAttempt.objects
            .select_for_update()
            .filter(
                gateway=PaymentAttempt.Gateway.RAZORPAY,
                gateway_order_id=gw_order_id,
            )
            .first()
        )
        if attempt is None:
            webhook_event.processing_status = WebhookEvent.ProcessingStatus.IGNORED
            webhook_event.note = 'No matching internal payment attempt found.'
            webhook_event.save(update_fields=['processing_status', 'note'])
            return {'status': 'ignored', 'event_id': raw_event_id}

        locked_order = Order.objects.select_for_update().get(pk=attempt.order_id)
        webhook_event.payment_attempt = attempt

        if event_type == 'payment.captured':
            if (
                attempt.status == PaymentAttempt.Status.CAPTURED
                and locked_order.payment_status == Order.PaymentStatus.PAID
            ):
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.IGNORED
                webhook_event.note = 'Payment already reconciled cleanly.'
                webhook_event.save(
                    update_fields=['payment_attempt', 'processing_status', 'note']
                )
                return {'status': 'already_reconciled', 'event_id': raw_event_id}

            if gw_payment_id and PaymentAttempt.objects.filter(
                gateway_payment_id=gw_payment_id
            ).exclude(pk=attempt.pk).exists():
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.FAILED
                webhook_event.note = 'Payment ID already bound to another attempt.'
                webhook_event.save(
                    update_fields=['payment_attempt', 'processing_status', 'note']
                )
                return {'status': 'conflict', 'event_id': raw_event_id}

            try:
                amount_paise = int(payment_entity.get('amount'))
            except (TypeError, ValueError):
                amount_paise = -1
            currency = str(payment_entity.get('currency') or '').upper()

            if amount_paise != attempt.amount_paise or currency != attempt.currency.upper():
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.FAILED
                webhook_event.note = 'Amount or currency mismatch on capture webhook.'
                webhook_event.save(
                    update_fields=['payment_attempt', 'processing_status', 'note']
                )
                return {'status': 'mismatch_rejected', 'event_id': raw_event_id}

            if (
                locked_order.order_status == Order.OrderStatus.CANCELLED
                or is_order_payment_expired(locked_order)
            ):
                _mark_attempt_needs_recovery(
                    locked_order,
                    attempt,
                    gateway_payment_id=gw_payment_id,
                    verified_via='webhook',
                )
                webhook_event.processing_status = WebhookEvent.ProcessingStatus.PROCESSED
                webhook_event.note = 'Captured after order expiry/cancellation; flagged for recovery.'
                webhook_event.save(
                    update_fields=['payment_attempt', 'processing_status', 'note']
                )
                return {'status': 'needs_recovery', 'event_id': raw_event_id}

            _mark_payment_captured(
                locked_order,
                attempt,
                gateway_payment_id=gw_payment_id,
                verified_via='webhook',
            )
            webhook_event.processing_status = WebhookEvent.ProcessingStatus.PROCESSED
            webhook_event.note = 'Payment captured and order marked paid.'
            webhook_event.save(
                update_fields=['payment_attempt', 'processing_status', 'note']
            )
            return {'status': 'processed', 'event_id': raw_event_id}

        # event_type == 'payment.failed'
        if (
            attempt.status == PaymentAttempt.Status.CAPTURED
            or locked_order.payment_status == Order.PaymentStatus.PAID
        ):
            webhook_event.processing_status = WebhookEvent.ProcessingStatus.IGNORED
            webhook_event.note = 'Order already paid; failed webhook ignored.'
            webhook_event.save(
                update_fields=['payment_attempt', 'processing_status', 'note']
            )
            return {'status': 'already_paid_ignored', 'event_id': raw_event_id}

        if gw_payment_id:
            attempt.gateway_payment_id = gw_payment_id
        attempt.status = PaymentAttempt.Status.FAILED
        attempt.failure_code = _sanitize_failure_text(
            payment_entity.get('error_code') or 'PAYMENT_FAILED',
            max_length=80,
        )
        attempt.failure_reason = _sanitize_failure_text(
            payment_entity.get('error_description') or 'Payment failed at gateway.'
        )
        attempt.save(
            update_fields=[
                'gateway_payment_id',
                'status',
                'failure_code',
                'failure_reason',
                'updated_at',
            ]
        )
        locked_order.payment_status = Order.PaymentStatus.FAILED
        locked_order.save(update_fields=['payment_status', 'updated_at'])
        notify_payment_failed(locked_order, attempt)

        webhook_event.processing_status = WebhookEvent.ProcessingStatus.PROCESSED
        webhook_event.note = 'Recorded failed payment webhook without releasing stock.'
        webhook_event.save(
            update_fields=['payment_attempt', 'processing_status', 'note']
        )
        return {'status': 'processed', 'event_id': raw_event_id}


_UTR_REFERENCE_REGEX = re.compile(r'^[A-Z0-9][A-Z0-9._-]{7,49}$')
_DISALLOWED_UTR_PLACEHOLDERS = {
    'TEST1234',
    'TEST0000',
    'PAIDNOWW',
    'PAYMENT1',
    'COMPLETED',
    'SCREENSHOT',
    'PENDING1',
    'NOTAVAILABLE',
}


def get_active_merchant_upi_config():
    """Return the currently active MerchantUPIQRConfig if it has an uploaded QR image."""
    config = (
        MerchantUPIQRConfig.objects
        .filter(is_active=True)
        .order_by('-updated_at', '-id')
        .first()
    )
    if config is None or not config.qr_image or not config.merchant_name:
        return None
    return config


def is_upi_qr_configured():
    return get_active_merchant_upi_config() is not None


def _build_safe_qr_payload(config, *, request=None):
    if config is None or not config.qr_image:
        return {
            'enabled': False,
            'merchant_name': '',
            'upi_id': '',
            'qr_image_url': '',
            'instructions': '',
        }

    qr_url = config.qr_image.url
    if request is not None and qr_url:
        qr_url = request.build_absolute_uri(qr_url)

    return {
        'enabled': bool(config.is_active),
        'merchant_name': config.merchant_name,
        'upi_id': config.upi_id or '',
        'qr_image_url': qr_url,
        'instructions': config.instructions or '',
    }


def get_safe_merchant_upi_config(*, request=None, fallback_to_latest=False):
    config = get_active_merchant_upi_config()
    if config is None and fallback_to_latest:
        config = (
            MerchantUPIQRConfig.objects
            .order_by('-is_active', '-updated_at', '-id')
            .first()
        )
        if config is None or not config.qr_image:
            config = None
    return _build_safe_qr_payload(config, request=request)


def normalize_upi_reference(raw_value):
    """Normalize and validate an incoming UPI transaction / UTR reference without hardcoding one app's format."""
    cleaned = re.sub(r'\s+', '', str(raw_value or '').strip()).upper()
    if not cleaned:
        raise ValidationError('Enter your UPI transaction / UTR reference number.')
    if not _UTR_REFERENCE_REGEX.fullmatch(cleaned):
        raise ValidationError(
            'Enter a valid UPI / bank reference (8 to 50 letters, numbers, hyphens, dots, or underscores).'
        )

    core_chars = cleaned.replace('-', '').replace('_', '').replace('.', '')
    if len(core_chars) < 8 or len(set(core_chars)) < 2 or cleaned in _DISALLOWED_UTR_PLACEHOLDERS:
        raise ValidationError('Please enter the actual UPI transaction / UTR reference shown in your payment app.')

    return cleaned


def submit_manual_upi_utr(order, *, raw_utr, payer_note=''):
    """Record a customer UTR against an order without ever auto-confirming payment or deducting stock."""
    normalized_utr = normalize_upi_reference(raw_utr)
    sanitized_note = _sanitize_failure_text(payer_note, max_length=255)
    expired_submission = None
    expired_order = None

    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)

        if locked_order.payment_method != Order.PaymentMethod.UPI_QR:
            raise PaymentStateError(
                'UTR submission is only allowed for PhonePe / UPI QR orders.',
                status_code=400,
                code='invalid_payment_method',
            )

        if locked_order.payment_status == Order.PaymentStatus.PAID:
            raise PaymentStateError(
                'Payment for this order is already verified and marked Paid.',
                status_code=409,
                code='already_paid',
            )

        if locked_order.manual_upi_payments.filter(
            status=ManualUPIPayment.Status.PENDING_VERIFICATION
        ).exists():
            raise PaymentStateError(
                'A payment reference is already submitted and awaiting verification for this order.',
                status_code=409,
                code='pending_verification_exists',
            )

        if locked_order.manual_upi_payments.filter(
            utr_number=normalized_utr,
            status=ManualUPIPayment.Status.REJECTED,
        ).exists():
            raise PaymentStateError(
                'This payment reference was previously rejected for this order. Please check your receipt and enter the correct reference.',
                status_code=400,
                code='utr_previously_rejected',
            )

        if ManualUPIPayment.objects.filter(
            utr_number=normalized_utr,
            status__in=[
                ManualUPIPayment.Status.PENDING_VERIFICATION,
                ManualUPIPayment.Status.VERIFIED,
                ManualUPIPayment.Status.NEEDS_RECOVERY,
            ],
        ).exists():
            raise PaymentStateError(
                'This UPI / UTR reference has already been submitted for another order.',
                status_code=409,
                code='duplicate_utr',
            )

        qr_config = get_active_merchant_upi_config() or (
            MerchantUPIQRConfig.objects.order_by('-updated_at', '-id').first()
        )
        expected_amount = Decimal(locked_order.total).quantize(Decimal('0.01'))
        if expected_amount <= 0:
            raise PaymentStateError(
                'Order payable amount must be greater than zero.',
                status_code=400,
                code='invalid_amount',
            )

        is_expired_or_cancelled = (
            locked_order.order_status == Order.OrderStatus.CANCELLED
            or is_order_payment_expired(locked_order)
        )

        if is_expired_or_cancelled:
            if locked_order.manual_upi_payments.filter(
                status=ManualUPIPayment.Status.NEEDS_RECOVERY
            ).exists():
                raise PaymentStateError(
                    'A late payment reference is already flagged for manual recovery on this expired order.',
                    status_code=409,
                    code='recovery_already_flagged',
                )

            if locked_order.order_status != Order.OrderStatus.CANCELLED:
                locked_order, _ = transition_order_status(
                    locked_order,
                    Order.OrderStatus.CANCELLED,
                    changed_by=None,
                    note='Order cancelled automatically because the UPI QR payment window expired.',
                    is_customer_visible=True,
                )

            try:
                with transaction.atomic():
                    expired_submission = ManualUPIPayment.objects.create(
                        order=locked_order,
                        merchant_qr_config=qr_config,
                        merchant_name_snapshot=qr_config.merchant_name if qr_config else '',
                        merchant_upi_id_snapshot=qr_config.upi_id if qr_config else '',
                        utr_number=normalized_utr,
                        expected_amount=expected_amount,
                        currency=getattr(settings, 'RAZORPAY_CURRENCY', 'INR'),
                        payer_note=sanitized_note,
                        status=ManualUPIPayment.Status.NEEDS_RECOVERY,
                        review_note='Late UTR submitted after order expiry or cancellation. Inventory already released.',
                    )
            except IntegrityError as exc:
                raise PaymentStateError(
                    'This UPI / UTR reference has already been submitted for another order.',
                    status_code=409,
                    code='duplicate_utr',
                ) from exc

            ManualUPIPaymentAuditLog.objects.create(
                manual_payment=expired_submission,
                order=locked_order,
                action=ManualUPIPaymentAuditLog.Action.RECOVERY_FLAGGED,
                previous_status='',
                new_status=ManualUPIPayment.Status.NEEDS_RECOVERY,
                utr_snapshot=expired_submission.utr_number,
                expected_amount=expired_submission.expected_amount,
                actor=None,
                note=(
                    sanitized_note
                    or 'Customer submitted UPI reference after order expiry/cancellation. Reserved stock released; manual recovery required.'
                ),
            )
            transaction.on_commit(
                lambda order_id=locked_order.id, sub_ref=expired_submission.reference, utr=expired_submission.utr_number, amt=expired_submission.expected_amount: send_order_emails(
                    order_id,
                    event='upi_utr_submitted',
                    extra_rows=[
                        ('URGENT RECOVERY', 'Late UTR submitted AFTER order expiry/cancellation (stock released).'),
                        ('Submission Reference', sub_ref),
                        ('Submitted UTR / Ref', utr),
                        ('Expected Amount', f'Rs. {amt:.2f}'),
                    ],
                )
            )
            expired_order = locked_order
        else:
            try:
                with transaction.atomic():
                    submission = ManualUPIPayment.objects.create(
                        order=locked_order,
                        merchant_qr_config=qr_config,
                        merchant_name_snapshot=qr_config.merchant_name if qr_config else '',
                        merchant_upi_id_snapshot=qr_config.upi_id if qr_config else '',
                        utr_number=normalized_utr,
                        expected_amount=expected_amount,
                        currency=getattr(settings, 'RAZORPAY_CURRENCY', 'INR'),
                        payer_note=sanitized_note,
                        status=ManualUPIPayment.Status.PENDING_VERIFICATION,
                    )
            except IntegrityError as exc:
                raise PaymentStateError(
                    'This UPI / UTR reference cannot be reused or another submission is already awaiting verification.',
                    status_code=409,
                    code='duplicate_utr',
                ) from exc

            locked_order.payment_status = Order.PaymentStatus.PENDING_VERIFICATION
            locked_order.save(update_fields=['payment_status', 'updated_at'])

            ManualUPIPaymentAuditLog.objects.create(
                manual_payment=submission,
                order=locked_order,
                action=ManualUPIPaymentAuditLog.Action.UTR_SUBMITTED,
                previous_status='',
                new_status=ManualUPIPayment.Status.PENDING_VERIFICATION,
                utr_snapshot=submission.utr_number,
                expected_amount=submission.expected_amount,
                actor=None,
                note=sanitized_note or 'Customer submitted UPI reference for manual verification.',
            )

            transaction.on_commit(
                lambda order_id=locked_order.id, sub_ref=submission.reference, utr=submission.utr_number, amt=submission.expected_amount: send_order_emails(
                    order_id,
                    event='upi_utr_submitted',
                    extra_rows=[
                        ('Submission Reference', sub_ref),
                        ('Submitted UTR / Ref', utr),
                        ('Expected Amount', f'Rs. {amt:.2f}'),
                    ],
                )
            )

    if expired_submission is not None:
        raise PaymentExpiredError(
            'This order expired or was cancelled and its reserved stock has been released. '
            'Your payment reference has been flagged for manual recovery review.',
            submission=expired_submission,
            order=expired_order,
        )

    return submission, locked_order


def _require_authorised_staff_reviewer(admin_user):
    if (
        admin_user is None
        or not getattr(admin_user, 'is_authenticated', False)
        or not getattr(admin_user, 'is_active', False)
        or not getattr(admin_user, 'is_staff', False)
    ):
        raise PermissionDenied(
            'Only an active authorised administrator can approve or reject manual UPI payments.'
        )


def approve_manual_upi_payment(manual_payment, *, admin_user, review_note=''):
    """Mark a manual UPI submission verified and mark order Paid (keeping stock reserved until shipment/pickup)."""
    _require_authorised_staff_reviewer(admin_user)
    cleaned_note = (review_note or '').strip()
    recovery_flagged_submission = None
    recovery_flagged_order = None

    with transaction.atomic():
        locked_submission = (
            ManualUPIPayment.objects
            .select_for_update()
            .get(pk=manual_payment.pk)
        )
        locked_order = Order.objects.select_for_update().get(pk=locked_submission.order_id)

        if locked_submission.status != ManualUPIPayment.Status.PENDING_VERIFICATION:
            raise PaymentStateError(
                f'Only submissions in Pending Verification status can be approved (current: {locked_submission.get_status_display()}).',
                status_code=400,
                code='invalid_submission_state',
            )
        if locked_order.payment_status == Order.PaymentStatus.PAID:
            raise PaymentStateError(
                'This order is already marked Paid.',
                status_code=409,
                code='already_paid',
            )
        if locked_submission.expected_amount != Decimal(locked_order.total).quantize(Decimal('0.01')):
            raise PaymentStateError(
                'Submission expected amount does not match the current server order total.',
                status_code=409,
                code='amount_mismatch',
            )

        if (
            locked_order.order_status == Order.OrderStatus.CANCELLED
            or is_order_payment_expired(locked_order)
        ):
            if locked_order.order_status != Order.OrderStatus.CANCELLED:
                locked_order, _ = transition_order_status(
                    locked_order,
                    Order.OrderStatus.CANCELLED,
                    changed_by=admin_user,
                    note='Order expired before UPI payment verification; reserved stock released.',
                    is_customer_visible=True,
                )
                locked_submission.refresh_from_db()

            prev_status = locked_submission.status
            now = timezone.now()
            locked_submission.status = ManualUPIPayment.Status.NEEDS_RECOVERY
            locked_submission.reviewed_by = admin_user
            locked_submission.reviewed_at = now
            locked_submission.review_note = (
                cleaned_note
                or 'Late payment verified after order expiry or cancellation. Reserved stock already released; resolve via manual recovery.'
            )
            locked_submission.save(
                update_fields=[
                    'status',
                    'reviewed_by',
                    'reviewed_at',
                    'review_note',
                    'updated_at',
                ]
            )
            ManualUPIPaymentAuditLog.objects.create(
                manual_payment=locked_submission,
                order=locked_order,
                action=ManualUPIPaymentAuditLog.Action.RECOVERY_FLAGGED,
                previous_status=prev_status,
                new_status=ManualUPIPayment.Status.NEEDS_RECOVERY,
                utr_snapshot=locked_submission.utr_number,
                expected_amount=locked_submission.expected_amount,
                actor=admin_user,
                note=locked_submission.review_note,
            )
            recovery_flagged_submission = locked_submission
            recovery_flagged_order = locked_order
        else:
            previous_status = locked_submission.status
            now = timezone.now()
            locked_submission.status = ManualUPIPayment.Status.VERIFIED
            locked_submission.rejection_reason = ''
            if cleaned_note:
                locked_submission.review_note = cleaned_note
            locked_submission.reviewed_by = admin_user
            locked_submission.reviewed_at = now
            locked_submission.save(
                update_fields=[
                    'status',
                    'rejection_reason',
                    'review_note',
                    'reviewed_by',
                    'reviewed_at',
                    'updated_at',
                ]
            )

            # Mark order Paid while preserving RESERVED stock until shipped/picked_up.
            locked_order.payment_status = Order.PaymentStatus.PAID
            locked_order.save(update_fields=['payment_status', 'updated_at'])

            ManualUPIPaymentAuditLog.objects.create(
                manual_payment=locked_submission,
                order=locked_order,
                action=ManualUPIPaymentAuditLog.Action.APPROVED_PAID,
                previous_status=previous_status,
                new_status=ManualUPIPayment.Status.VERIFIED,
                utr_snapshot=locked_submission.utr_number,
                expected_amount=locked_submission.expected_amount,
                actor=admin_user,
                note=cleaned_note or 'Verified incoming transaction against merchant account and marked order Paid.',
            )

            notify_payment_captured(locked_order)
            transaction.on_commit(
                lambda order_id=locked_order.id: send_order_emails(
                    order_id,
                    event='payment_captured',
                )
            )

    if recovery_flagged_submission is not None:
        raise PaymentExpiredError(
            'Order expired or was cancelled before payment approval, and reserved stock has been released. '
            'This submission was moved to Late Payment (Recovery Needed) for manual refund or replacement handling.',
            submission=recovery_flagged_submission,
            order=recovery_flagged_order,
        )

    return locked_submission, locked_order


def resolve_manual_upi_recovery(
    manual_payment,
    *,
    admin_user,
    resolution,
    review_note='',
):
    """Resolve a late UPI payment after expiry without altering released inventory."""
    _require_authorised_staff_reviewer(admin_user)
    if resolution not in ('refunded', 'reordered'):
        raise ValidationError('Select a valid recovery resolution (refunded or reordered).')
    cleaned_note = (review_note or '').strip()
    if not cleaned_note:
        raise ValidationError('Enter a recovery audit note (e.g. refund UTR or replacement order number).')

    with transaction.atomic():
        locked_submission = (
            ManualUPIPayment.objects
            .select_for_update()
            .get(pk=manual_payment.pk)
        )
        locked_order = Order.objects.select_for_update().get(pk=locked_submission.order_id)

        if locked_submission.status != ManualUPIPayment.Status.NEEDS_RECOVERY:
            raise PaymentStateError(
                'Only submissions in Late Payment (Recovery Needed) status can be resolved.',
                status_code=400,
                code='invalid_recovery_state',
            )

        prev_status = locked_submission.status
        now = timezone.now()
        formatted_note = f'[{resolution.upper()}] {cleaned_note}'
        locked_submission.status = ManualUPIPayment.Status.RECOVERY_RESOLVED
        locked_submission.review_note = formatted_note
        locked_submission.reviewed_by = admin_user
        locked_submission.reviewed_at = now
        locked_submission.save(
            update_fields=[
                'status',
                'review_note',
                'reviewed_by',
                'reviewed_at',
                'updated_at',
            ]
        )

        if resolution == 'refunded' and locked_order.payment_status != Order.PaymentStatus.REFUNDED:
            locked_order.payment_status = Order.PaymentStatus.REFUNDED
            locked_order.save(update_fields=['payment_status', 'updated_at'])

        ManualUPIPaymentAuditLog.objects.create(
            manual_payment=locked_submission,
            order=locked_order,
            action=ManualUPIPaymentAuditLog.Action.RECOVERY_RESOLVED,
            previous_status=prev_status,
            new_status=ManualUPIPayment.Status.RECOVERY_RESOLVED,
            utr_snapshot=locked_submission.utr_number,
            expected_amount=locked_submission.expected_amount,
            actor=admin_user,
            note=formatted_note,
        )

    return locked_submission, locked_order


def reject_manual_upi_payment(
    manual_payment,
    *,
    admin_user,
    rejection_reason,
    review_note='',
):
    """Reject an unmatched or invalid UTR while keeping order fulfilment blocked."""
    _require_authorised_staff_reviewer(admin_user)
    cleaned_reason = _sanitize_failure_text(rejection_reason, max_length=255)
    if not cleaned_reason:
        raise ValidationError('Provide a rejection reason so the customer knows why verification failed.')
    cleaned_note = (review_note or '').strip()

    with transaction.atomic():
        locked_submission = (
            ManualUPIPayment.objects
            .select_for_update()
            .get(pk=manual_payment.pk)
        )
        locked_order = Order.objects.select_for_update().get(pk=locked_submission.order_id)

        if locked_submission.status != ManualUPIPayment.Status.PENDING_VERIFICATION:
            raise PaymentStateError(
                f'Only submissions in Pending Verification status can be rejected (current: {locked_submission.get_status_display()}).',
                status_code=400,
                code='invalid_submission_state',
            )
        if locked_order.payment_status == Order.PaymentStatus.PAID:
            raise PaymentStateError(
                'Cannot reject a submission on an order that is already Paid.',
                status_code=409,
                code='already_paid',
            )

        previous_status = locked_submission.status
        now = timezone.now()
        locked_submission.status = ManualUPIPayment.Status.REJECTED
        locked_submission.rejection_reason = cleaned_reason
        if cleaned_note:
            locked_submission.review_note = cleaned_note
        locked_submission.reviewed_by = admin_user
        locked_submission.reviewed_at = now
        locked_submission.save(
            update_fields=[
                'status',
                'rejection_reason',
                'review_note',
                'reviewed_by',
                'reviewed_at',
                'updated_at',
            ]
        )

        locked_order.payment_status = Order.PaymentStatus.FAILED
        locked_order.save(update_fields=['payment_status', 'updated_at'])

        ManualUPIPaymentAuditLog.objects.create(
            manual_payment=locked_submission,
            order=locked_order,
            action=ManualUPIPaymentAuditLog.Action.REJECTED,
            previous_status=previous_status,
            new_status=ManualUPIPayment.Status.REJECTED,
            utr_snapshot=locked_submission.utr_number,
            expected_amount=locked_submission.expected_amount,
            actor=admin_user,
            note=cleaned_note or cleaned_reason,
        )

        notify_manual_upi_rejected(locked_order, locked_submission)

    return locked_submission, locked_order


def expire_manual_upi_for_order(order, *, actor=None, note=''):
    """Mark pending manual UPI submissions expired when an order is cancelled."""
    with transaction.atomic():
        pending_qs = list(
            ManualUPIPayment.objects
            .select_for_update()
            .filter(
                order=order,
                status=ManualUPIPayment.Status.PENDING_VERIFICATION,
            )
        )
        now = timezone.now()
        for submission in pending_qs:
            prev_status = submission.status
            submission.status = ManualUPIPayment.Status.EXPIRED
            submission.reviewed_by = actor
            submission.reviewed_at = now
            submission.save(
                update_fields=['status', 'reviewed_by', 'reviewed_at', 'updated_at']
            )
            ManualUPIPaymentAuditLog.objects.create(
                manual_payment=submission,
                order=order,
                action=ManualUPIPaymentAuditLog.Action.EXPIRED,
                previous_status=prev_status,
                new_status=ManualUPIPayment.Status.EXPIRED,
                utr_snapshot=submission.utr_number,
                expected_amount=submission.expected_amount,
                actor=actor,
                note=(note or 'Order cancelled before payment verification.').strip(),
            )
