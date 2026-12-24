from django.urls import path
from .views import (
    MyOrderDetailAPIView,
    MyOrderListAPIView,
    OrderCreateAPIView,
    checkout_config,
)

urlpatterns = [
    path('orders/config/', checkout_config, name='orders-config'),
    path('orders/my/', MyOrderListAPIView.as_view(), name='my-orders-list'),
    path(
        'orders/my/<str:order_number>/',
        MyOrderDetailAPIView.as_view(),
        name='my-orders-detail',
    ),
    path('orders/', OrderCreateAPIView.as_view(), name='order-create'),
]
