from django.urls import path
from .views import (
    PaymentCreateAPIView,
    PaymentFailureAPIView,
    PaymentManualUPIUTRSubmitAPIView,
    PaymentOrderStatusAPIView,
    PaymentVerifyAPIView,
    razorpay_webhook,
)

urlpatterns = [
    path('payments/create/', PaymentCreateAPIView.as_view(), name='payment-create'),
    path('payments/verify/', PaymentVerifyAPIView.as_view(), name='payment-verify'),
    path('payments/failure/', PaymentFailureAPIView.as_view(), name='payment-failure'),
    path(
        'payments/upi-qr/submit-utr/',
        PaymentManualUPIUTRSubmitAPIView.as_view(),
        name='payment-upi-qr-submit-utr',
    ),
    path(
        'payments/orders/<str:order_number>/status/',
        PaymentOrderStatusAPIView.as_view(),
        name='payment-order-status',
    ),
    path(
        'payments/webhook/razorpay/',
        razorpay_webhook,
        name='payment-webhook-razorpay',
    ),
]
