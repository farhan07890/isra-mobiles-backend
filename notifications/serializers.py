from rest_framework import serializers
from .models import Notification


class NotificationSerializer(serializers.ModelSerializer):
    notification_type_display = serializers.CharField(
        source='get_notification_type_display',
        read_only=True,
    )
    order_number = serializers.SerializerMethodField()
    order_url = serializers.SerializerMethodField()

    class Meta:
        model = Notification
        fields = [
            'id',
            'notification_type',
            'notification_type_display',
            'title',
            'message',
            'order_number',
            'order_url',
            'is_read',
            'created_at',
            'read_at',
        ]

    def _owned_order(self, obj):
        if (
            obj.order_id is not None
            and obj.order is not None
            and obj.order.customer_id == obj.customer_id
        ):
            return obj.order
        return None

    def get_order_number(self, obj):
        order = self._owned_order(obj)
        return order.order_number if order is not None else None

    def get_order_url(self, obj):
        order = self._owned_order(obj)
        if order is None:
            return None
        return f'/my-orders/{order.order_number}/'
