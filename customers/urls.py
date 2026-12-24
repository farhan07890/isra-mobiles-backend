from django.urls import path
from .views import (
    CSRFTokenAPIView,
    CurrentCustomerAPIView,
    LogoutAPIView,
    RequestOTPAPIView,
    VerifyOTPAPIView,
)

urlpatterns = [
    path('auth/csrf/', CSRFTokenAPIView.as_view(), name='auth-csrf'),
    path('auth/request-otp/', RequestOTPAPIView.as_view(), name='auth-request-otp'),
    path('auth/verify-otp/', VerifyOTPAPIView.as_view(), name='auth-verify-otp'),
    path('auth/logout/', LogoutAPIView.as_view(), name='auth-logout'),
    path('auth/me/', CurrentCustomerAPIView.as_view(), name='auth-me'),
]
