from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView
from customers.security import (
    CustomerSessionAuthentication,
    IsActiveCustomer,
    get_authenticated_customer,
)
from .models import Notification
from .serializers import NotificationSerializer


class NotificationsPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 50

    def get_paginated_response(self, data):
        unread_count = getattr(self, 'unread_count', 0)
        return Response({
            'count': self.page.paginator.count,
            'unread_count': unread_count,
            'next': self.get_next_link(),
            'previous': self.get_previous_link(),
            'page': self.page.number,
            'page_size': self.get_page_size(self.request),
            'total_pages': self.page.paginator.num_pages,
            'results': data,
        })


class NotificationListAPIView(generics.ListAPIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]
    serializer_class = NotificationSerializer
    pagination_class = NotificationsPagination

    def get_queryset(self):
        customer = get_authenticated_customer(self.request)
        queryset = (
            Notification.objects
            .filter(customer=customer)
            .select_related('order')
            .order_by('-created_at', '-id')
        )
        unread_param = (self.request.query_params.get('unread') or '').strip().lower()
        if unread_param in ('1', 'true', 'yes'):
            queryset = queryset.filter(is_read=False)
        return queryset

    def list(self, request, *args, **kwargs):
        customer = get_authenticated_customer(request)
        self.paginator.unread_count = Notification.objects.filter(
            customer=customer,
            is_read=False,
        ).count()
        return super().list(request, *args, **kwargs)


class NotificationUnreadCountAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]

    def get(self, request):
        customer = get_authenticated_customer(request)
        unread_count = Notification.objects.filter(
            customer=customer,
            is_read=False,
        ).count()
        return Response({'unread_count': unread_count}, status=status.HTTP_200_OK)


class NotificationMarkReadAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]

    def post(self, request, notification_id):
        customer = get_authenticated_customer(request)
        with transaction.atomic():
            notification = get_object_or_404(
                Notification.objects.select_for_update(),
                pk=notification_id,
                customer=customer,
            )
            notification.mark_as_read()
            unread_count = Notification.objects.filter(
                customer=customer,
                is_read=False,
            ).count()

        return Response(
            {
                'notification': NotificationSerializer(notification).data,
                'unread_count': unread_count,
            },
            status=status.HTTP_200_OK,
        )


class NotificationMarkAllReadAPIView(APIView):
    authentication_classes = [CustomerSessionAuthentication]
    permission_classes = [IsActiveCustomer]

    def post(self, request):
        customer = get_authenticated_customer(request)
        with transaction.atomic():
            now = timezone.now()
            updated_count = (
                Notification.objects
                .filter(customer=customer, is_read=False)
                .update(is_read=True, read_at=now)
            )
        return Response(
            {
                'marked_read': updated_count,
                'unread_count': 0,
            },
            status=status.HTTP_200_OK,
        )
