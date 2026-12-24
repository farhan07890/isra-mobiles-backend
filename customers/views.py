from django.contrib.auth import login, logout
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import ensure_csrf_cookie
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from .otp import OTPError, issue_otp, verify_otp_and_login_customer
from .security import (
    CustomerSessionAuthentication,
    IsActiveCustomer,
    OTPRequestRateThrottle,
    OTPVerifyRateThrottle,
    get_authenticated_customer,
)
from .serializers import (
    CustomerProfileUpdateSerializer,
    CustomerSerializer,
    RequestOTPSerializer,
    VerifyOTPSerializer,
)
from .sms import SMSDeliveryError


def _get_client_ip(request):
    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded_for:
        return forwarded_for.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR')


@method_decorator(ensure_csrf_cookie, name='dispatch')
class CSRFTokenAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({'csrfToken': get_token(request)})


class RequestOTPAPIView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [OTPRequestRateThrottle]

    def post(self, request):
        serializer = RequestOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        mobile_number = serializer.validated_data['mobile_number']

        try:
            otp_meta = issue_otp(
                mobile_number,
                requested_ip=_get_client_ip(request),
            )
        except OTPError as exc:
            headers = {}
            if exc.retry_after:
                headers['Retry-After'] = str(exc.retry_after)
            payload = {'detail': exc.message}
            if exc.retry_after:
                payload['retry_after'] = exc.retry_after
            return Response(payload, status=exc.status_code, headers=headers)
        except SMSDeliveryError:
            return Response(
                {
                    'detail': (
                        'OTP delivery service is currently unavailable. '
                        'Please try again later.'
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            {
                'detail': 'If this mobile number is valid, an OTP has been sent.',
                'cooldown_seconds': otp_meta['cooldown_seconds'],
                'expires_in_seconds': otp_meta['expires_in_seconds'],
            },
            status=status.HTTP_200_OK,
        )


class VerifyOTPAPIView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [OTPVerifyRateThrottle]

    def post(self, request):
        serializer = VerifyOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        mobile_number = serializer.validated_data['mobile_number']
        otp_code = serializer.validated_data['otp']

        try:
            customer, is_new_customer = verify_otp_and_login_customer(
                mobile_number,
                otp_code,
            )
        except OTPError as exc:
            headers = {}
            if exc.retry_after:
                headers['Retry-After'] = str(exc.retry_after)
            return Response(
                {'detail': exc.message},
                status=exc.status_code,
                headers=headers,
            )

        login(
            request,
            customer.user,
            backend='django.contrib.auth.backends.ModelBackend',
        )
        # Ensure a fresh CSRF token cookie is issued after session rotation
        get_token(request)

        return Response(
            {
                'customer': CustomerSerializer(customer).data,
                'is_new_customer': is_new_customer,
            },
            status=status.HTTP_200_OK,
        )


class LogoutAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]

    def post(self, request):
        logout(request)
        return Response(
            {'detail': 'Logged out successfully.'},
            status=status.HTTP_200_OK,
        )


class CurrentCustomerAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]

    def get(self, request):
        customer = get_authenticated_customer(request)
        return Response(CustomerSerializer(customer).data, status=status.HTTP_200_OK)

    def patch(self, request):
        customer = get_authenticated_customer(request)
        serializer = CustomerProfileUpdateSerializer(
            customer,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        updated_customer = serializer.save()
        return Response(
            CustomerSerializer(updated_customer).data,
            status=status.HTTP_200_OK,
        )
