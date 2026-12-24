import logging
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from customers.security import CustomerSessionAuthentication, get_authenticated_customer
from orders.models import Order
from orders.serializers import OrderSerializer
from .gateway import (
    PaymentConfigurationError,
    PaymentGatewayError,
    SignatureVerificationError,
    is_razorpay_configured,
)
from .serializers import (
    PaymentAttemptSafeSerializer,
    PaymentCreateSerializer,
    PaymentFailureSerializer,
    PaymentVerifySerializer,
)
from .services import (
    PaymentExpiredError,
    PaymentStateError,
    authorize_order_access,
    initiate_payment_for_order,
    process_razorpay_webhook,
    record_verified_failure,
    verify_and_complete_payment,
)

logger = logging.getLogger(__name__)


def _extract_guest_token(request, validated_data=None):
    header_token = (request.headers.get('X-Order-Access-Token') or '').strip()
    if header_token:
        return header_token
    if validated_data:
        return (validated_data.get('access_token') or '').strip()
    return ''


class PaymentCreateAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = PaymentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        order = Order.objects.filter(
            order_number=data['order_number'].strip()
        ).first()
        if order is None:
            return Response(
                {'detail': 'Order not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            authorize_order_access(
                order,
                customer=get_authenticated_customer(request),
                guest_token=_extract_guest_token(request, data),
            )
            attempt, created, locked_order, key_id = initiate_payment_for_order(order)
        except PermissionDenied as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except PaymentConfigurationError as exc:
            return Response(
                {'detail': str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except PaymentExpiredError as exc:
            return Response(
                {'detail': exc.message, 'code': exc.code},
                status=status.HTTP_410_GONE,
            )
        except PaymentStateError as exc:
            return Response(
                {'detail': exc.message, 'code': exc.code},
                status=exc.status_code,
            )
        except PaymentGatewayError as exc:
            return Response(
                {'detail': str(exc)},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return Response(
            {
                'attempt_reference': attempt.reference,
                'gateway': attempt.gateway,
                'gateway_order_id': attempt.gateway_order_id,
                'key_id': key_id,
                'amount': f'{attempt.amount:.2f}',
                'amount_paise': attempt.amount_paise,
                'currency': attempt.currency,
                'order_number': locked_order.order_number,
                'payment_status': locked_order.payment_status,
                'payment_expires_at': locked_order.payment_expires_at,
                'reused': not created,
                'prefill': {
                    'name': locked_order.customer_name,
                    'contact': locked_order.customer_mobile,
                    'email': locked_order.customer_email,
                },
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PaymentVerifyAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = PaymentVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        order = Order.objects.filter(
            order_number=data['order_number'].strip()
        ).first()
        if order is None:
            return Response(
                {'detail': 'Order not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            authorize_order_access(
                order,
                customer=get_authenticated_customer(request),
                guest_token=_extract_guest_token(request, data),
            )
            result = verify_and_complete_payment(
                order,
                gateway_order_id=data['razorpay_order_id'].strip(),
                gateway_payment_id=data['razorpay_payment_id'].strip(),
                signature=data['razorpay_signature'].strip(),
            )
        except PermissionDenied as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except PaymentConfigurationError as exc:
            return Response(
                {'detail': str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except SignatureVerificationError as exc:
            return Response(
                {'detail': str(exc), 'verified': False},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except PaymentExpiredError as exc:
            return Response(
                {'detail': exc.message, 'code': exc.code, 'verified': False},
                status=status.HTTP_410_GONE,
            )
        except PaymentStateError as exc:
            return Response(
                {'detail': exc.message, 'code': exc.code, 'verified': False},
                status=exc.status_code,
            )
        except PaymentGatewayError as exc:
            return Response(
                {'detail': str(exc), 'verified': False},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        updated_order = result['order']
        return Response(
            {
                'verified': result['verified'],
                'captured': result['captured'],
                'idempotent': result['idempotent'],
                'attempt_reference': result['attempt'].reference,
                'payment_status': updated_order.payment_status,
                'order': OrderSerializer(updated_order, context={'request': request}).data,
            },
            status=status.HTTP_200_OK,
        )


class PaymentFailureAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = PaymentFailureSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        order = Order.objects.filter(
            order_number=data['order_number'].strip()
        ).first()
        if order is None:
            return Response(
                {'detail': 'Order not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            authorize_order_access(
                order,
                customer=get_authenticated_customer(request),
                guest_token=_extract_guest_token(request, data),
            )
        except PermissionDenied as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)

        attempt = record_verified_failure(
            order,
            gateway_order_id=data['razorpay_order_id'].strip(),
            gateway_payment_id=data.get('razorpay_payment_id', '').strip(),
            error_code=data.get('error_code', ''),
            error_description=data.get('error_description', ''),
        )
        order.refresh_from_db()
        return Response(
            {
                'recorded': bool(
                    attempt is not None and attempt.status == 'failed'
                ),
                'payment_status': order.payment_status,
                'order': OrderSerializer(order, context={'request': request}).data,
            },
            status=status.HTTP_200_OK,
        )


class PaymentOrderStatusAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [AllowAny]

    def get(self, request, order_number):
        order = get_object_or_404(
            Order.objects.prefetch_related('items', 'payment_attempts'),
            order_number=order_number,
        )
        try:
            authorize_order_access(
                order,
                customer=get_authenticated_customer(request),
                guest_token=_extract_guest_token(request),
            )
        except PermissionDenied as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)

        latest_attempt = order.payment_attempts.first()
        return Response(
            {
                'online_payment_enabled': is_razorpay_configured(),
                'order': OrderSerializer(order, context={'request': request}).data,
                'latest_attempt': (
                    PaymentAttemptSafeSerializer(latest_attempt).data
                    if latest_attempt is not None
                    else None
                ),
            },
            status=status.HTTP_200_OK,
        )


@csrf_exempt
@require_POST
def razorpay_webhook(request):
    signature = (request.headers.get('X-Razorpay-Signature') or '').strip()
    event_id_header = (request.headers.get('X-Razorpay-Event-Id') or '').strip()

    try:
        result = process_razorpay_webhook(
            raw_body=request.body,
            signature=signature,
            event_id_header=event_id_header,
        )
    except PaymentConfigurationError:
        return JsonResponse(
            {'detail': 'Payment webhook is not configured.'},
            status=503,
        )
    except SignatureVerificationError:
        return JsonResponse(
            {'detail': 'Invalid webhook signature.'},
            status=400,
        )
    except ValidationError:
        return JsonResponse(
            {'detail': 'Malformed webhook payload.'},
            status=400,
        )
    except Exception:
        logger.exception('Unexpected error processing Razorpay webhook.')
        return JsonResponse(
            {'detail': 'Webhook processing error.'},
            status=500,
        )

    return JsonResponse(result, status=200)
