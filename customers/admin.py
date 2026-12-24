from django.contrib import admin
from .models import Customer, PhoneOTP


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ('mobile_number', 'email', 'is_active', 'created_at', 'updated_at')
    list_filter = ('is_active', 'created_at')
    search_fields = ('mobile_number', 'email')
    readonly_fields = ('user', 'created_at', 'updated_at')


@admin.register(PhoneOTP)
class PhoneOTPAdmin(admin.ModelAdmin):
    list_display = (
        'mobile_number',
        'attempt_count',
        'max_attempts',
        'is_used',
        'is_invalidated',
        'expires_at',
        'created_at',
    )
    list_filter = ('is_used', 'is_invalidated', 'created_at')
    search_fields = ('mobile_number',)
    readonly_fields = (
        'mobile_number',
        'attempt_count',
        'max_attempts',
        'is_used',
        'is_invalidated',
        'used_at',
        'expires_at',
        'requested_ip',
        'created_at',
    )
    exclude = ('otp_hash',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
