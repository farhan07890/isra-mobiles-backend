import re
from rest_framework import serializers
from .models import ManualUPIPayment, PaymentAttempt

_GATEWAY_ID_REGEX = re.compile(r'^[A-Za-z0-9_]{3,100}$')
_SIGNATURE_REGEX = re.compile(r'^[A-Za-z0-9_-]{8,256}$')


def _validate_gateway_identifier(value, label='Gateway ID'):
    cleaned = str(value or '').strip()
    if not _GATEWAY_ID_REGEX.fullmatch(cleaned):
        raise serializers.ValidationError(f'Invalid {label} format.')
    return cleaned


class PaymentCreateSerializer(serializers.Serializer):
    order_number = serializers.CharField(max_length=32)
    access_token = serializers.CharField(
        max_length=128,
        required=False,
        allow_blank=True,
        default='',
    )


class PaymentVerifySerializer(serializers.Serializer):
    order_number = serializers.CharField(max_length=32)
    razorpay_order_id = serializers.CharField(max_length=100)
    razorpay_payment_id = serializers.CharField(max_length=100)
    razorpay_signature = serializers.CharField(max_length=256)
    access_token = serializers.CharField(
        max_length=128,
        required=False,
        allow_blank=True,
        default='',
    )

    def validate_razorpay_order_id(self, value):
        return _validate_gateway_identifier(value, 'Razorpay order ID')

    def validate_razorpay_payment_id(self, value):
        return _validate_gateway_identifier(value, 'Razorpay payment ID')

    def validate_razorpay_signature(self, value):
        cleaned = str(value or '').strip()
        if not _SIGNATURE_REGEX.fullmatch(cleaned):
            raise serializers.ValidationError('Invalid payment signature format.')
        return cleaned


class PaymentFailureSerializer(serializers.Serializer):
    order_number = serializers.CharField(max_length=32)
    razorpay_order_id = serializers.CharField(max_length=100)
    razorpay_payment_id = serializers.CharField(
        max_length=100,
        required=False,
        allow_blank=True,
        default='',
    )
    error_code = serializers.CharField(
        max_length=80,
        required=False,
        allow_blank=True,
        default='',
    )
    error_description = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        default='',
    )
    access_token = serializers.CharField(
        max_length=128,
        required=False,
        allow_blank=True,
        default='',
    )

    def validate_razorpay_order_id(self, value):
        return _validate_gateway_identifier(value, 'Razorpay order ID')

    def validate_razorpay_payment_id(self, value):
        cleaned = str(value or '').strip()
        if not cleaned:
            return ''
        return _validate_gateway_identifier(cleaned, 'Razorpay payment ID')


class PaymentAttemptSafeSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = PaymentAttempt
        fields = [
            'reference',
            'gateway',
            'gateway_order_id',
            'gateway_payment_id',
            'amount',
            'currency',
            'status',
            'status_display',
            'failure_code',
            'failure_reason',
            'verified_at',
            'created_at',
        ]


class ManualUPIUTRSubmitSerializer(serializers.Serializer):
    order_number = serializers.CharField(max_length=32)
    utr_number = serializers.CharField(max_length=64)
    payer_note = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        default='',
    )
    access_token = serializers.CharField(
        max_length=128,
        required=False,
        allow_blank=True,
        default='',
    )


class ManualUPIPaymentSafeSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = ManualUPIPayment
        fields = [
            'reference',
            'utr_number',
            'expected_amount',
            'currency',
            'status',
            'status_display',
            'rejection_reason',
            'merchant_name_snapshot',
            'merchant_upi_id_snapshot',
            'submitted_at',
            'reviewed_at',
        ]
