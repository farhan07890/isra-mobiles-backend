from django.contrib import admin
from .models import Notification


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = (
        'created_at',
        'customer',
        'notification_type',
        'title',
        'order',
        'is_read',
        'read_at',
    )
    list_filter = ('notification_type', 'is_read', 'created_at')
    search_fields = (
        'customer__email',
        'customer__mobile_number',
        'title',
        'message',
        'order__order_number',
    )
    list_select_related = ('customer', 'order')
    readonly_fields = (
        'customer',
        'notification_type',
        'title',
        'message',
        'order',
        'event_key',
        'is_read',
        'created_at',
        'read_at',
    )
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
