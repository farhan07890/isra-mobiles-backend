from rest_framework import serializers
from .models import PaymentAttempt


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
