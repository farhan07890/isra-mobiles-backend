from abc import ABC, abstractmethod
from django.db import IntegrityError, transaction
from .models import Notification


class NotificationChannel(ABC):
    """Extensible notification delivery channel interface (in-app now; SMS/email/WhatsApp later)."""

    channel_name = ''

    @abstractmethod
    def deliver(
        self,
        *,
        customer,
        notification_type,
        title,
        message,
        order=None,
        event_key=None,
    ):
        """Deliver one notification to an eligible active customer."""


class InAppNotificationChannel(NotificationChannel):
    channel_name = 'in_app'

    def deliver(
        self,
        *,
        customer,
        notification_type,
        title,
        message,
        order=None,
        event_key=None,
    ):
        if customer is None or not getattr(customer, 'is_active', False):
            return None

        cleaned_key = (event_key or '').strip() or None
        if cleaned_key:
            existing = Notification.objects.filter(event_key=cleaned_key).first()
            if existing is not None:
                return None

        try:
            with transaction.atomic():
                return Notification.objects.create(
                    customer=customer,
                    notification_type=notification_type,
                    title=str(title)[:160],
                    message=str(message),
                    order=order,
                    event_key=cleaned_key,
                )
        except IntegrityError:
            # Concurrent duplicate delivery for the same event_key safely ignored
            return None


def get_enabled_notification_channels():
    """Return active delivery channels for this milestone (in-app only)."""
    return [InAppNotificationChannel()]
