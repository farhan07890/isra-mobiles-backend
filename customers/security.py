from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import BasePermission
from rest_framework.throttling import ScopedRateThrottle


class CustomerSessionAuthentication(SessionAuthentication):
    """Session auth enforcing CSRF while returning 401 when unauthenticated."""

    def authenticate_header(self, request):
        return 'Session'


def get_authenticated_customer(request):
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated or not user.is_active:
        return None

    customer = getattr(user, 'customer', None)
    if customer is None or not customer.is_active:
        return None

    return customer


class IsActiveCustomer(BasePermission):
    message = 'Authentication is required.'

    def has_permission(self, request, view):
        return get_authenticated_customer(request) is not None


class OTPRequestRateThrottle(ScopedRateThrottle):
    scope = 'otp_request'


class OTPVerifyRateThrottle(ScopedRateThrottle):
    scope = 'otp_verify'
