from django.db import transaction
from rest_framework import serializers
from core.validators import normalize_indian_mobile
from .models import Customer


def _normalize_otp_email(value):
    cleaned = str(value or '').strip().lower()
    domain = cleaned.split('@', 1)[1] if '@' in cleaned else ''
    if '.' not in domain:
        raise serializers.ValidationError('Enter a valid email address.')
    return cleaned


class RequestOTPSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)

    def validate_email(self, value):
        return _normalize_otp_email(value)


class VerifyOTPSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    otp = serializers.CharField(max_length=10)

    def validate_email(self, value):
        return _normalize_otp_email(value)

    def validate_otp(self, value):
        cleaned = str(value or '').strip()
        if not cleaned.isdigit() or len(cleaned) != 6:
            raise serializers.ValidationError('Enter a valid 6-digit OTP.')
        return cleaned


class CustomerSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    email = serializers.SerializerMethodField()
    mobile_number = serializers.SerializerMethodField()

    class Meta:
        model = Customer
        fields = [
            'id',
            'name',
            'email',
            'mobile_number',
            'is_active',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'name', 'email', 'mobile_number', 'is_active', 'created_at', 'updated_at']

    def get_name(self, obj):
        user_name = obj.user.get_full_name().strip()
        if user_name:
            return user_name
        latest_order_name = (
            obj.orders
            .order_by('-created_at', '-id')
            .values_list('customer_name', flat=True)
            .first()
        )
        return latest_order_name or ''

    def get_email(self, obj):
        return obj.email or ''

    def get_mobile_number(self, obj):
        return obj.mobile_number or ''


class CustomerProfileUpdateSerializer(serializers.ModelSerializer):
    name = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=150,
        write_only=True,
    )
    mobile_number = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=20,
    )

    class Meta:
        model = Customer
        fields = ['name', 'mobile_number']

    def validate_name(self, value):
        return ' '.join(str(value or '').split())

    def validate_mobile_number(self, value):
        cleaned = str(value or '').strip()
        if not cleaned:
            return None
        return normalize_indian_mobile(cleaned)

    def update(self, instance, validated_data):
        with transaction.atomic():
            if 'name' in validated_data:
                instance.user.first_name = validated_data['name']
                instance.user.last_name = ''
                instance.user.save(update_fields=['first_name', 'last_name'])

            if 'mobile_number' in validated_data:
                instance.mobile_number = validated_data['mobile_number']
                instance.save(update_fields=['mobile_number', 'updated_at'])
        return instance
