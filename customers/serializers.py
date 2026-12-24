from rest_framework import serializers
from core.validators import normalize_indian_mobile
from .models import Customer


class RequestOTPSerializer(serializers.Serializer):
    mobile_number = serializers.CharField(max_length=20)

    def validate_mobile_number(self, value):
        return normalize_indian_mobile(value)


class VerifyOTPSerializer(serializers.Serializer):
    mobile_number = serializers.CharField(max_length=20)
    otp = serializers.CharField(max_length=10)

    def validate_mobile_number(self, value):
        return normalize_indian_mobile(value)

    def validate_otp(self, value):
        cleaned = str(value or '').strip()
        if not cleaned.isdigit() or len(cleaned) != 6:
            raise serializers.ValidationError('Enter a valid 6-digit OTP.')
        return cleaned


class CustomerSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()

    class Meta:
        model = Customer
        fields = [
            'id',
            'name',
            'mobile_number',
            'email',
            'is_active',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'name', 'mobile_number', 'is_active', 'created_at', 'updated_at']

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


class CustomerProfileUpdateSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(required=False, allow_blank=True)

    class Meta:
        model = Customer
        fields = ['email']

    def validate_email(self, value):
        return value.strip() if value else ''

    def update(self, instance, validated_data):
        email = validated_data.get('email', instance.email)
        instance.email = email
        instance.save(update_fields=['email', 'updated_at'])

        if instance.user.email != email:
            instance.user.email = email
            instance.user.save(update_fields=['email'])

        return instance
