from django.conf import settings
from rest_framework import generics, status
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from customers.security import (
    CustomerSessionAuthentication,
    IsActiveCustomer,
    get_authenticated_customer,
)
from payments.gateway import get_razorpay_mode, is_razorpay_configured
from payments.services import get_safe_merchant_upi_config
from .models import Order
from .serializers import (
    MyOrderDetailSerializer,
    MyOrderListSerializer,
    OrderCreateSerializer,
    OrderSerializer,
)


class MyOrdersPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 50

    def get_paginated_response(self, data):
        return Response({
            'count': self.page.paginator.count,
            'next': self.get_next_link(),
            'previous': self.get_previous_link(),
            'page': self.page.number,
            'page_size': self.get_page_size(self.request),
            'total_pages': self.page.paginator.num_pages,
            'results': data,
        })


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def checkout_config(request):
    pickup_location = getattr(settings, 'STORE_PICKUP_LOCATION', '')
    pickup_map_url = getattr(settings, 'STORE_PICKUP_MAP_URL', '')
    delivery_charge = getattr(settings, 'DELIVERY_CHARGE', None)
    online_enabled = is_razorpay_configured()
    upi_qr = get_safe_merchant_upi_config(request=request)

    return Response({
        'store_pickup_location': pickup_location or None,
        'store_pickup_map_url': pickup_map_url or None,
        'delivery_charge': (
            f'{delivery_charge:.2f}' if delivery_charge is not None else None
        ),
        'delivery_charge_configured': delivery_charge is not None,
        'online_payment_enabled': online_enabled,
        'online_payment_gateway': 'razorpay' if online_enabled else None,
        'online_payment_mode': get_razorpay_mode() if online_enabled else None,
        'payment_currency': getattr(settings, 'RAZORPAY_CURRENCY', 'INR'),
        'upi_qr_enabled': upi_qr['enabled'],
        'upi_qr_merchant_name': upi_qr['merchant_name'],
        'upi_qr_vpa': upi_qr['upi_id'],
        'upi_qr_image_url': upi_qr['qr_image_url'],
        'upi_qr_instructions': upi_qr['instructions'],
    })


class OrderCreateAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        customer = get_authenticated_customer(request)
        serializer = OrderCreateSerializer(
            data=request.data,
            context={'request': request, 'customer': customer},
        )
        serializer.is_valid(raise_exception=True)
        order = serializer.save()

        response_data = OrderSerializer(
            order,
            context={'request': request, 'include_guest_token': True},
        ).data
        return Response(response_data, status=status.HTTP_201_CREATED)


class MyOrderListAPIView(generics.ListAPIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    serializer_class = MyOrderListSerializer
    pagination_class = MyOrdersPagination

    def get_queryset(self):
        customer = get_authenticated_customer(self.request)
        return (
            Order.objects
            .filter(customer=customer)
            .prefetch_related('items')
            .order_by('-created_at', '-id')
        )


class MyOrderDetailAPIView(generics.RetrieveAPIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    serializer_class = MyOrderDetailSerializer
    lookup_field = 'order_number'

    def get_queryset(self):
        customer = get_authenticated_customer(self.request)
        return (
            Order.objects
            .filter(customer=customer)
            .prefetch_related('items', 'status_history', 'manual_upi_payments')
        )
