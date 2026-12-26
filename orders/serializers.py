from datetime import timedelta
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from catalogue.models import ProductVariant
from core.validators import normalize_indian_mobile, validate_indian_pin_code
from inventory.services import reserve_stock_for_order
from payments.gateway import is_razorpay_configured
from payments.serializers import ManualUPIPaymentSafeSerializer
from payments.services import get_safe_merchant_upi_config, is_upi_qr_configured
from .emails import send_order_emails
from .models import Order, OrderItem, OrderStatusHistory


def resolve_product_image_url(product, request=None):
    images = list(product.images.all())
    if not images:
        return ''

    primary = next((img for img in images if img.is_primary), images[0])
    if not primary.image:
        return ''

    url = primary.image.url
    if request is not None:
        return request.build_absolute_uri(url)
    return url


class OrderItemInputSerializer(serializers.Serializer):
    variant_id = serializers.IntegerField(min_value=1)
    product_id = serializers.IntegerField(min_value=1, required=False)
    quantity = serializers.IntegerField(min_value=1, max_value=99)


class OrderItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderItem
        fields = [
            'id',
            'product_id',
            'variant_id',
            'product_name',
            'product_slug',
            'product_image',
            'variant_sku',
            'variant_attributes',
            'unit_price',
            'quantity',
            'line_subtotal',
        ]


class OrderSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    fulfilment_method_display = serializers.CharField(
        source='get_fulfilment_method_display',
        read_only=True,
    )
    order_status_display = serializers.CharField(
        source='get_order_status_display',
        read_only=True,
    )
    payment_status_display = serializers.CharField(
        source='get_payment_status_display',
        read_only=True,
    )
    payment_method_display = serializers.CharField(
        source='get_payment_method_display',
        read_only=True,
    )
    delivery_charge_configured = serializers.SerializerMethodField()
    latest_manual_upi = serializers.SerializerMethodField()
    merchant_upi_qr = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'order_number',
            'customer_name',
            'customer_mobile',
            'customer_email',
            'fulfilment_method',
            'fulfilment_method_display',
            'pickup_location',
            'pickup_date',
            'pickup_time',
            'pickup_note',
            'building_details',
            'street_locality',
            'area',
            'city',
            'state',
            'pin_code',
            'delivery_instructions',
            'subtotal',
            'delivery_charge',
            'delivery_charge_configured',
            'total',
            'order_status',
            'order_status_display',
            'payment_status',
            'payment_status_display',
            'payment_method',
            'payment_method_display',
            'payment_expires_at',
            'latest_manual_upi',
            'merchant_upi_qr',
            'items',
            'created_at',
        ]

    def get_delivery_charge_configured(self, obj):
        return obj.delivery_charge is not None

    def get_latest_manual_upi(self, obj):
        if obj.payment_method != Order.PaymentMethod.UPI_QR:
            return None
        submission = obj.manual_upi_payments.first()
        return ManualUPIPaymentSafeSerializer(submission).data if submission is not None else None

    def get_merchant_upi_qr(self, obj):
        if obj.payment_method != Order.PaymentMethod.UPI_QR:
            return None
        return get_safe_merchant_upi_config(
            request=self.context.get('request'),
            fallback_to_latest=True,
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context.get('include_guest_token'):
            raw_token = getattr(instance, '_generated_guest_access_token', None)
            if raw_token:
                data['guest_access_token'] = raw_token
        return data


class MyOrderItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderItem
        fields = [
            'product_name',
            'product_slug',
            'product_image',
            'variant_sku',
            'variant_attributes',
            'unit_price',
            'quantity',
            'line_subtotal',
        ]


class MyOrderListSerializer(serializers.ModelSerializer):
    fulfilment_method_display = serializers.CharField(
        source='get_fulfilment_method_display',
        read_only=True,
    )
    order_status_display = serializers.CharField(
        source='get_order_status_display',
        read_only=True,
    )
    payment_status_display = serializers.CharField(
        source='get_payment_status_display',
        read_only=True,
    )
    payment_method_display = serializers.CharField(
        source='get_payment_method_display',
        read_only=True,
    )
    item_count = serializers.SerializerMethodField()
    item_summary = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'order_number',
            'created_at',
            'order_status',
            'order_status_display',
            'payment_status',
            'payment_status_display',
            'payment_method',
            'payment_method_display',
            'fulfilment_method',
            'fulfilment_method_display',
            'pickup_date',
            'pickup_time',
            'total',
            'item_count',
            'item_summary',
        ]

    def get_item_count(self, obj):
        return sum(item.quantity for item in obj.items.all())

    def get_item_summary(self, obj):
        return [
            {
                'product_name': item.product_name,
                'variant_sku': item.variant_sku,
                'variant_attributes': item.variant_attributes,
                'quantity': item.quantity,
                'product_image': item.product_image,
            }
            for item in obj.items.all()
        ]


class CustomerOrderStatusHistorySerializer(serializers.ModelSerializer):
    previous_status_display = serializers.CharField(
        source='get_previous_status_display',
        read_only=True,
    )
    new_status_display = serializers.CharField(
        source='get_new_status_display',
        read_only=True,
    )
    message = serializers.SerializerMethodField()

    class Meta:
        model = OrderStatusHistory
        fields = [
            'previous_status',
            'previous_status_display',
            'new_status',
            'new_status_display',
            'message',
            'created_at',
        ]

    def get_message(self, obj):
        if obj.is_customer_visible and obj.note:
            return obj.note
        return ''


class MyOrderDetailSerializer(serializers.ModelSerializer):
    items = MyOrderItemSerializer(many=True, read_only=True)
    status_history = CustomerOrderStatusHistorySerializer(many=True, read_only=True)
    fulfilment_method_display = serializers.CharField(
        source='get_fulfilment_method_display',
        read_only=True,
    )
    order_status_display = serializers.CharField(
        source='get_order_status_display',
        read_only=True,
    )
    payment_status_display = serializers.CharField(
        source='get_payment_status_display',
        read_only=True,
    )
    payment_method_display = serializers.CharField(
        source='get_payment_method_display',
        read_only=True,
    )
    delivery_charge_configured = serializers.SerializerMethodField()
    latest_manual_upi = serializers.SerializerMethodField()
    merchant_upi_qr = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'order_number',
            'customer_name',
            'customer_mobile',
            'customer_email',
            'fulfilment_method',
            'fulfilment_method_display',
            'pickup_location',
            'pickup_date',
            'pickup_time',
            'pickup_note',
            'building_details',
            'street_locality',
            'area',
            'city',
            'state',
            'pin_code',
            'delivery_instructions',
            'subtotal',
            'delivery_charge',
            'delivery_charge_configured',
            'total',
            'order_status',
            'order_status_display',
            'payment_status',
            'payment_status_display',
            'payment_method',
            'payment_method_display',
            'payment_expires_at',
            'latest_manual_upi',
            'merchant_upi_qr',
            'items',
            'status_history',
            'created_at',
        ]

    def get_delivery_charge_configured(self, obj):
        return obj.delivery_charge is not None

    def get_latest_manual_upi(self, obj):
        if obj.payment_method != Order.PaymentMethod.UPI_QR:
            return None
        submission = obj.manual_upi_payments.first()
        return ManualUPIPaymentSafeSerializer(submission).data if submission is not None else None

    def get_merchant_upi_qr(self, obj):
        if obj.payment_method != Order.PaymentMethod.UPI_QR:
            return None
        return get_safe_merchant_upi_config(
            request=self.context.get('request'),
            fallback_to_latest=True,
        )


class OrderCreateSerializer(serializers.Serializer):
    customer_name = serializers.CharField(max_length=150)
    customer_mobile = serializers.CharField(max_length=20)
    customer_email = serializers.EmailField(
        required=False,
        allow_blank=True,
        default='',
    )

    fulfilment_method = serializers.ChoiceField(
        choices=Order.FulfilmentMethod.choices,
    )
    payment_method = serializers.ChoiceField(
        choices=Order.PaymentMethod.choices,
        required=False,
        default=Order.PaymentMethod.PAY_ON_DELIVERY,
    )
    building_details = serializers.CharField(
        max_length=200,
        required=False,
        allow_blank=True,
        default='',
    )
    street_locality = serializers.CharField(
        max_length=200,
        required=False,
        allow_blank=True,
        default='',
    )
    area = serializers.CharField(
        max_length=150,
        required=False,
        allow_blank=True,
        default='',
    )
    city = serializers.CharField(
        max_length=100,
        required=False,
        allow_blank=True,
        default='',
    )
    state = serializers.CharField(
        max_length=100,
        required=False,
        allow_blank=True,
        default='',
    )
    pin_code = serializers.CharField(
        max_length=10,
        required=False,
        allow_blank=True,
        default='',
    )
    delivery_instructions = serializers.CharField(
        required=False,
        allow_blank=True,
        default='',
    )
    pickup_date = serializers.DateField(
        required=False,
        allow_null=True,
        default=None,
    )
    pickup_time = serializers.TimeField(
        required=False,
        allow_null=True,
        default=None,
    )
    pickup_note = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        default='',
    )

    items = OrderItemInputSerializer(many=True, allow_empty=False)

    def validate_customer_name(self, value):
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError('Full name is required.')
        return cleaned

    def validate_customer_mobile(self, value):
        return normalize_indian_mobile(value)

    def validate_customer_email(self, value):
        return value.strip() if value else ''

    def validate_payment_method(self, value):
        if value == Order.PaymentMethod.RAZORPAY and not is_razorpay_configured():
            raise serializers.ValidationError(
                'Online payment is currently unavailable. Please choose another payment method.'
            )
        if value == Order.PaymentMethod.UPI_QR and not is_upi_qr_configured():
            raise serializers.ValidationError(
                'PhonePe / UPI QR payment is currently unavailable. Please choose another payment method.'
            )
        return value

    def validate(self, attrs):
        fulfilment_method = attrs['fulfilment_method']
        errors = {}

        if fulfilment_method == Order.FulfilmentMethod.HOME_DELIVERY:
            required_address_fields = {
                'building_details': 'House / building details are required.',
                'street_locality': 'Street / locality is required.',
                'area': 'Area is required.',
                'city': 'City is required.',
                'state': 'State is required.',
            }
            for field_name, message in required_address_fields.items():
                cleaned = attrs.get(field_name, '').strip()
                if not cleaned:
                    errors[field_name] = message
                attrs[field_name] = cleaned

            pin_raw = attrs.get('pin_code', '').strip()
            if not pin_raw:
                errors['pin_code'] = 'PIN code is required.'
            else:
                try:
                    attrs['pin_code'] = validate_indian_pin_code(pin_raw)
                except serializers.ValidationError as exc:
                    errors['pin_code'] = exc.detail[0]

            attrs['delivery_instructions'] = attrs.get(
                'delivery_instructions',
                '',
            ).strip()
            attrs['pickup_date'] = None
            attrs['pickup_time'] = None
            attrs['pickup_note'] = ''
        else:
            for field_name in (
                'building_details',
                'street_locality',
                'area',
                'city',
                'state',
                'pin_code',
                'delivery_instructions',
            ):
                attrs[field_name] = ''

            pickup_date = attrs.get('pickup_date')
            if pickup_date is not None and pickup_date < timezone.localdate():
                errors['pickup_date'] = 'Pickup / store visit date cannot be in the past.'

            attrs['pickup_note'] = (attrs.get('pickup_note') or '').strip()

        if errors:
            raise serializers.ValidationError(errors)

        return attrs

    def create(self, validated_data):
        raw_items = validated_data.pop('items')
        request = self.context.get('request')
        authenticated_customer = self.context.get('customer')

        # Merge quantities if the same variant appears more than once in the request
        merged_items = {}
        for item in raw_items:
            variant_id = item['variant_id']
            product_id = item.get('product_id')
            qty = item['quantity']

            if variant_id in merged_items:
                existing = merged_items[variant_id]
                if (
                    product_id is not None
                    and existing['product_id'] is not None
                    and existing['product_id'] != product_id
                ):
                    raise serializers.ValidationError({
                        'items': 'Conflicting product IDs provided for the same variant.'
                    })
                existing['quantity'] += qty
                if existing['product_id'] is None:
                    existing['product_id'] = product_id
            else:
                merged_items[variant_id] = {
                    'variant_id': variant_id,
                    'product_id': product_id,
                    'quantity': qty,
                }

        variant_ids = sorted(merged_items.keys())

        with transaction.atomic():
            variants = (
                ProductVariant.objects
                .select_for_update()
                .select_related('product')
                .prefetch_related('product__images')
                .filter(id__in=variant_ids)
                .order_by('id')
            )
            variants_by_id = {variant.id: variant for variant in variants}

            order_items_to_create = []
            subtotal = Decimal('0.00')

            for variant_id, item_req in merged_items.items():
                variant = variants_by_id.get(variant_id)
                if (
                    variant is None
                    or not variant.is_active
                    or not variant.product.is_active
                ):
                    raise serializers.ValidationError({
                        'items': (
                            f'Product variant (ID {variant_id}) is no longer '
                            'available or inactive.'
                        )
                    })

                expected_product_id = item_req['product_id']
                if (
                    expected_product_id is not None
                    and variant.product_id != expected_product_id
                ):
                    raise serializers.ValidationError({
                        'items': (
                            f'Variant ID {variant_id} does not belong to '
                            f'product ID {expected_product_id}.'
                        )
                    })

                # Always price items from PostgreSQL, ignoring any client-supplied prices
                unit_price = variant.price
                quantity = item_req['quantity']
                line_subtotal = (unit_price * quantity).quantize(Decimal('0.01'))
                subtotal += line_subtotal

                order_items_to_create.append(
                    OrderItem(
                        product=variant.product,
                        variant=variant,
                        product_name=variant.product.name,
                        product_slug=variant.product.slug,
                        product_image=resolve_product_image_url(
                            variant.product,
                            request=request,
                        ),
                        variant_sku=variant.sku,
                        variant_attributes=dict(variant.attributes or {}),
                        unit_price=unit_price,
                        quantity=quantity,
                        line_subtotal=line_subtotal,
                    )
                )

            subtotal = subtotal.quantize(Decimal('0.01'))
            fulfilment_method = validated_data['fulfilment_method']

            if fulfilment_method == Order.FulfilmentMethod.STORE_PICKUP:
                delivery_charge = Decimal('0.00')
                pickup_location = getattr(settings, 'STORE_PICKUP_LOCATION', '')
            else:
                delivery_charge = getattr(settings, 'DELIVERY_CHARGE', None)
                pickup_location = ''

            total = (
                subtotal + (delivery_charge or Decimal('0.00'))
            ).quantize(Decimal('0.01'))

            payment_method = validated_data['payment_method']
            if payment_method == Order.PaymentMethod.RAZORPAY:
                payment_expires_at = timezone.now() + timedelta(
                    minutes=getattr(settings, 'UNPAID_ONLINE_ORDER_EXPIRY_MINUTES', 30)
                )
            elif payment_method == Order.PaymentMethod.UPI_QR:
                payment_expires_at = timezone.now() + timedelta(
                    minutes=getattr(settings, 'UNPAID_UPI_QR_ORDER_EXPIRY_MINUTES', 60)
                )
            else:
                payment_expires_at = None

            order = Order(
                customer=authenticated_customer,
                customer_name=validated_data['customer_name'],
                customer_mobile=validated_data['customer_mobile'],
                customer_email=validated_data['customer_email'],
                fulfilment_method=fulfilment_method,
                pickup_location=pickup_location,
                pickup_date=validated_data['pickup_date'],
                pickup_time=validated_data['pickup_time'],
                pickup_note=validated_data['pickup_note'],
                building_details=validated_data['building_details'],
                street_locality=validated_data['street_locality'],
                area=validated_data['area'],
                city=validated_data['city'],
                state=validated_data['state'],
                pin_code=validated_data['pin_code'],
                delivery_instructions=validated_data['delivery_instructions'],
                subtotal=subtotal,
                delivery_charge=delivery_charge,
                total=total,
                order_status=Order.OrderStatus.PENDING,
                payment_status=Order.PaymentStatus.PENDING,
                payment_method=payment_method,
                payment_expires_at=payment_expires_at,
            )
            if authenticated_customer is None:
                order._generated_guest_access_token = order.set_guest_access_token()
            order.save()

            for order_item in order_items_to_create:
                order_item.order = order

            OrderItem.objects.bulk_create(order_items_to_create)

            variant_quantities = {
                variant_id: item_req['quantity']
                for variant_id, item_req in merged_items.items()
            }
            try:
                reserve_stock_for_order(
                    order,
                    variant_quantities,
                    variants_by_id=variants_by_id,
                    user=request.user if request is not None else None,
                )
            except DjangoValidationError as exc:
                raise serializers.ValidationError({
                    'items': list(exc.messages),
                })

            OrderStatusHistory.objects.create(
                order=order,
                previous_status='',
                new_status=Order.OrderStatus.PENDING,
                changed_by=None,
                note='Order placed.',
                is_customer_visible=True,
            )

            if payment_method in (
                Order.PaymentMethod.PAY_ON_DELIVERY,
                Order.PaymentMethod.UPI_QR,
            ):
                transaction.on_commit(
                    lambda order_id=order.id: send_order_emails(
                        order_id,
                        event='order_placed',
                    )
                )

        return order
