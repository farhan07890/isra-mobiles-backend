from django.urls import path
from .views import (
    CSRFTokenAPIView,
    CurrentCustomerAPIView,
    EmailChangeRequestOTPAPIView,
    EmailChangeVerifyOTPAPIView,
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
    path('auth/me/email/request-otp/', EmailChangeRequestOTPAPIView.as_view(), name='auth-email-change-request'),
    path('auth/me/email/verify/', EmailChangeVerifyOTPAPIView.as_view(), name='auth-email-change-verify'),
]
