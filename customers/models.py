from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.utils import timezone


class Customer(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='customer',
    )
    mobile_number = models.CharField(
        max_length=15,
        unique=True,
        db_index=True,
    )
    email = models.EmailField(blank=True)
    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.mobile_number

    @classmethod
    def get_or_create_for_mobile(cls, mobile_number):
        with transaction.atomic():
            existing = (
                cls.objects
                .select_related('user')
                .filter(mobile_number=mobile_number)
                .first()
            )
            if existing is not None:
                return existing, False

            User = get_user_model()
            base_username = f'cust_{mobile_number}'
            username = base_username
            suffix = 1
            while User.objects.filter(username=username).exists():
                username = f'{base_username}_{suffix}'
                suffix += 1

            user = User(username=username, is_active=True)
            user.set_unusable_password()
            user.save()

            customer = cls.objects.create(
                user=user,
                mobile_number=mobile_number,
                is_active=True,
            )
            return customer, True


class PhoneOTP(models.Model):
    mobile_number = models.CharField(max_length=15, db_index=True)
    otp_hash = models.CharField(max_length=255)

    expires_at = models.DateTimeField()
    attempt_count = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=5)

    is_used = models.BooleanField(default=False)
    is_invalidated = models.BooleanField(default=False)
    used_at = models.DateTimeField(null=True, blank=True)

    requested_ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['mobile_number', '-created_at']),
        ]

    @property
    def is_expired(self):
        return timezone.now() >= self.expires_at

    @property
    def remaining_attempts(self):
        return max(0, self.max_attempts - self.attempt_count)

    def __str__(self):
        return f'OTP({self.mobile_number}, used={self.is_used}, invalidated={self.is_invalidated})'
