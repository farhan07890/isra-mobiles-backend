from django.contrib import admin
from django.db.models import F, Q
from catalogue.models import Product
from inventory.models import Inventory
from orders.models import Order
from payments.models import ManualUPIPayment, MerchantUPIQRConfig

admin.site.site_header = 'ISRA MOBILES — Store Admin'
admin.site.site_title = 'ISRA MOBILES Admin'
admin.site.index_title = 'Store Operations Dashboard'
admin.site.index_template = 'core/admin/store_index.html'

_orig_each_context = admin.site.each_context


def _store_each_context(request):
    context = _orig_each_context(request)
    user = getattr(request, 'user', None)
    match = getattr(request, 'resolver_match', None)
    if (
        match is not None
        and match.url_name == 'index'
        and user is not None
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
        and getattr(user, 'is_staff', False)
    ):
        low_or_out_count = Inventory.objects.filter(
            Q(is_configured=False)
            | Q(on_hand_stock__lte=F('reserved_stock') + F('low_stock_threshold'))
        ).count()
        context['store_dashboard'] = {
            'active_products_count': Product.objects.filter(is_active=True).count(),
            'pending_orders_count': Order.objects.filter(
                order_status=Order.OrderStatus.PENDING
            ).count(),
            'pending_upi_count': ManualUPIPayment.objects.filter(
                status=ManualUPIPayment.Status.PENDING_VERIFICATION
            ).count(),
            'low_stock_count': low_or_out_count,
            'has_active_qr': MerchantUPIQRConfig.objects.filter(is_active=True).exists(),
        }
    return context


admin.site.each_context = _store_each_context
