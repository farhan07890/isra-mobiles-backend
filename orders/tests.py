from datetime import date, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from catalogue.models import Brand, Category, Product, ProductVariant
from customers.email_otp import InMemoryEmailOTPProvider
from customers.models import Customer
from inventory.models import Inventory
from .admin import OrderAdmin, OrderAdminForm, confirm_selected_orders
from .lifecycle import transition_order_status
from .models import Order, OrderItem, OrderStatusHistory


class OrderCheckoutAPITests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(
            name='Smartphones',
            slug='smartphones',
        )
        self.brand = Brand.objects.create(
            name='Samsung',
            slug='samsung',
        )
        self.product = Product.objects.create(
            name='Samsung Galaxy S22',
            slug='samsung-galaxy-s22',
            category=self.category,
            brand=self.brand,
        )
        self.active_variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-128-BLK',
            attributes={'storage': '128GB', 'colour': 'Phantom Black'},
            price=Decimal('25000.00'),
            is_active=True,
        )
        self.second_variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-256-GRN',
            attributes={'storage': '256GB', 'colour': 'Green'},
            price=Decimal('29000.00'),
            is_active=True,
        )
        self.inactive_variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-512-WHT',
            attributes={'storage': '512GB', 'colour': 'White'},
            price=Decimal('35000.00'),
            is_active=False,
        )
        Inventory.objects.create(
            variant=self.active_variant,
            on_hand_stock=10,
            low_stock_threshold=3,
            is_configured=True,
        )
        Inventory.objects.create(
            variant=self.second_variant,
            on_hand_stock=10,
            low_stock_threshold=3,
            is_configured=True,
        )
        self.url = reverse('order-create')

    def test_empty_cart_cannot_create_order(self):
        response = self.client.post(
            self.url,
            {
                'customer_name': 'Amina Khan',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'items': [],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.count(), 0)

    def test_guest_home_delivery_checkout_and_snapshot_persistence(self):
        payload = {
            'customer_name': 'Amina Khan',
            'customer_mobile': '+91 98765 43210',
            'customer_email': '',
            'fulfilment_method': 'home_delivery',
            'building_details': 'Flat 402, Noor Residency',
            'street_locality': 'MG Road',
            'area': 'Camp',
            'city': 'Pune',
            'state': 'Maharashtra',
            'pin_code': '411001',
            'delivery_instructions': 'Call before delivery',
            'items': [
                {
                    'product_id': self.product.id,
                    'variant_id': self.active_variant.id,
                    'quantity': 2,
                },
                {
                    'product_id': self.product.id,
                    'variant_id': self.second_variant.id,
                    'quantity': 1,
                },
            ],
        }
        response = self.client.post(self.url, payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        order = Order.objects.get(order_number=response.data['order_number'])
        self.assertEqual(order.customer_mobile, '9876543210')
        self.assertEqual(order.fulfilment_method, Order.FulfilmentMethod.HOME_DELIVERY)
        self.assertEqual(order.pin_code, '411001')
        self.assertEqual(order.subtotal, Decimal('79000.00'))
        self.assertIsNone(order.delivery_charge)
        self.assertEqual(order.total, Decimal('79000.00'))
        self.assertEqual(order.order_status, Order.OrderStatus.PENDING)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        self.assertEqual(order.items.count(), 2)

        # Updating catalogue price afterward must not alter historical OrderItem snapshot
        self.active_variant.price = Decimal('21000.00')
        self.active_variant.save()
        saved_item = order.items.get(variant=self.active_variant)
        self.assertEqual(saved_item.unit_price, Decimal('25000.00'))
        self.assertEqual(saved_item.line_subtotal, Decimal('50000.00'))
        self.assertEqual(saved_item.product_name, 'Samsung Galaxy S22')
        self.assertEqual(saved_item.variant_sku, 'S22-128-BLK')

    @override_settings(
        STORE_PICKUP_LOCATION='ISRA MOBILES Flagship Store, Test Address',
        DELIVERY_CHARGE=Decimal('150.00'),
    )
    def test_store_pickup_checkout_ignores_delivery_fields_and_charges(self):
        response = self.client.post(
            self.url,
            {
                'customer_name': 'Zaid Shaikh',
                'customer_mobile': '09876543210',
                'fulfilment_method': 'store_pickup',
                'building_details': 'Should be cleared',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.active_variant.id,
                        'quantity': 1,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        order = Order.objects.get(order_number=response.data['order_number'])
        self.assertEqual(order.fulfilment_method, Order.FulfilmentMethod.STORE_PICKUP)
        self.assertEqual(order.pickup_location, 'ISRA MOBILES Flagship Store, Test Address')
        self.assertEqual(order.building_details, '')
        self.assertEqual(order.delivery_charge, Decimal('0.00'))
        self.assertEqual(order.total, Decimal('25000.00'))

    @override_settings(DELIVERY_CHARGE=Decimal('150.00'))
    def test_configured_delivery_charge_added_on_backend(self):
        response = self.client.post(
            self.url,
            {
                'customer_name': 'Tariq Ali',
                'customer_mobile': '9123456789',
                'fulfilment_method': 'home_delivery',
                'building_details': '12B Park View',
                'street_locality': 'Station Road',
                'area': 'Central',
                'city': 'Mumbai',
                'state': 'Maharashtra',
                'pin_code': '400001',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.active_variant.id,
                        'quantity': 1,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['delivery_charge'], '150.00')
        self.assertEqual(response.data['total'], '25150.00')

    def test_invalid_indian_mobile_number_rejected(self):
        for bad_mobile in ('1234567890', '98765', 'abcdefghij', '5999999999'):
            response = self.client.post(
                self.url,
                {
                    'customer_name': 'Test User',
                    'customer_mobile': bad_mobile,
                    'fulfilment_method': 'store_pickup',
                    'items': [
                        {
                            'product_id': self.product.id,
                            'variant_id': self.active_variant.id,
                            'quantity': 1,
                        }
                    ],
                },
                format='json',
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn('customer_mobile', response.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_inactive_or_nonexistent_variant_rejected(self):
        for bad_variant_id in (self.inactive_variant.id, 999999):
            response = self.client.post(
                self.url,
                {
                    'customer_name': 'Test User',
                    'customer_mobile': '9876543210',
                    'fulfilment_method': 'store_pickup',
                    'items': [
                        {
                            'product_id': self.product.id,
                            'variant_id': bad_variant_id,
                            'quantity': 1,
                        }
                    ],
                },
                format='json',
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(OrderItem.objects.count(), 0)

    def test_tampered_frontend_prices_and_statuses_are_ignored(self):
        response = self.client.post(
            self.url,
            {
                'customer_name': 'Tamper Test',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'subtotal': '1.00',
                'total': '1.00',
                'payment_status': 'paid',
                'order_status': 'completed',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.active_variant.id,
                        'unit_price': '1.00',
                        'quantity': 2,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(order_number=response.data['order_number'])
        self.assertEqual(order.subtotal, Decimal('50000.00'))
        self.assertEqual(order.total, Decimal('50000.00'))
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        self.assertEqual(order.order_status, Order.OrderStatus.PENDING)
        self.assertEqual(order.items.first().unit_price, Decimal('25000.00'))

    def test_home_delivery_requires_complete_address_and_valid_pin(self):
        response = self.client.post(
            self.url,
            {
                'customer_name': 'Incomplete Address',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'home_delivery',
                'pin_code': '012345',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.active_variant.id,
                        'quantity': 1,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        for field in ('building_details', 'street_locality', 'area', 'city', 'state', 'pin_code'):
            self.assertIn(field, response.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_checkout_config_endpoint_returns_defaults(self):
        response = self.client.get(reverse('orders-config'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data['store_pickup_location'])
        self.assertIsNone(response.data['delivery_charge'])
        self.assertFalse(response.data['delivery_charge_configured'])


class MyOrdersAPITests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Smartphones', slug='smartphones')
        self.product = Product.objects.create(
            name='Samsung Galaxy S22',
            slug='samsung-galaxy-s22',
            category=self.category,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-128-BLK',
            attributes={'storage': '128GB', 'colour': 'Phantom Black'},
            price=Decimal('25000.00'),
        )
        self.customer_a, _ = Customer.get_or_create_for_mobile('9876543210')
        self.customer_b, _ = Customer.get_or_create_for_mobile('9123456789')
        self.list_url = reverse('my-orders-list')

    def _create_order(self, customer, name, mobile, qty=1):
        order = Order.objects.create(
            customer=customer,
            customer_name=name,
            customer_mobile=mobile,
            fulfilment_method=Order.FulfilmentMethod.HOME_DELIVERY,
            building_details='Flat 1',
            street_locality='MG Road',
            area='Camp',
            city='Pune',
            state='Maharashtra',
            pin_code='411001',
            subtotal=Decimal('25000.00') * qty,
            delivery_charge=None,
            total=Decimal('25000.00') * qty,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            variant=self.variant,
            product_name=self.product.name,
            product_slug=self.product.slug,
            variant_sku=self.variant.sku,
            variant_attributes=self.variant.attributes,
            unit_price=self.variant.price,
            quantity=qty,
            line_subtotal=self.variant.price * qty,
        )
        return order

    def test_unauthenticated_access_returns_401(self):
        order_a = self._create_order(self.customer_a, 'Customer A', '9876543210')
        self.assertEqual(
            self.client.get(self.list_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        detail_url = reverse(
            'my-orders-detail',
            kwargs={'order_number': order_a.order_number},
        )
        self.assertEqual(
            self.client.get(detail_url).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_customer_can_view_only_own_orders_and_not_guest_or_other_customers(self):
        order_a1 = self._create_order(self.customer_a, 'Customer A', '9876543210', qty=1)
        order_a2 = self._create_order(self.customer_a, 'Customer A', '9876543210', qty=2)
        order_b = self._create_order(self.customer_b, 'Customer B', '9123456789', qty=1)
        # Historical guest order with same mobile number as Customer A
        guest_same_mobile = self._create_order(None, 'Guest A', '9876543210', qty=1)

        self.client.force_login(self.customer_a.user)

        # Even if client passes spoofed query params, backend uses authenticated customer only
        res = self.client.get(f'{self.list_url}?customer_id={self.customer_b.id}&mobile=9123456789')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['count'], 2)

        returned_numbers = [row['order_number'] for row in res.data['results']]
        # Newest first
        self.assertEqual(returned_numbers, [order_a2.order_number, order_a1.order_number])
        self.assertNotIn(order_b.order_number, returned_numbers)
        self.assertNotIn(guest_same_mobile.order_number, returned_numbers)
        # Internal database IDs are not exposed
        self.assertNotIn('id', res.data['results'][0])
        self.assertNotIn('customer', res.data['results'][0])

        # Detail endpoint succeeds for Customer A's order
        detail_a = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': order_a1.order_number})
        )
        self.assertEqual(detail_a.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_a.data['order_number'], order_a1.order_number)
        self.assertEqual(len(detail_a.data['items']), 1)
        self.assertNotIn('id', detail_a.data)
        self.assertNotIn('id', detail_a.data['items'][0])

        # Detail endpoint returns 404 for Customer B's order and historical guest order
        detail_b = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': order_b.order_number})
        )
        self.assertEqual(detail_b.status_code, status.HTTP_404_NOT_FOUND)

        detail_guest = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': guest_same_mobile.order_number})
        )
        self.assertEqual(detail_guest.status_code, status.HTTP_404_NOT_FOUND)

    def test_my_orders_pagination_works(self):
        orders = [
            self._create_order(self.customer_a, 'Customer A', '9876543210')
            for _ in range(12)
        ]
        self.client.force_login(self.customer_a.user)

        page1 = self.client.get(f'{self.list_url}?page=1')
        self.assertEqual(page1.status_code, status.HTTP_200_OK)
        self.assertEqual(page1.data['count'], 12)
        self.assertEqual(page1.data['total_pages'], 2)
        self.assertEqual(len(page1.data['results']), 10)
        self.assertIsNotNone(page1.data['next'])
        self.assertIsNone(page1.data['previous'])
        self.assertEqual(page1.data['results'][0]['order_number'], orders[-1].order_number)

        page2 = self.client.get(f'{self.list_url}?page=2')
        self.assertEqual(page2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(page2.data['results']), 2)
        self.assertIsNone(page2.data['next'])
        self.assertIsNotNone(page2.data['previous'])
        self.assertEqual(page2.data['results'][-1]['order_number'], orders[0].order_number)

    def test_inactive_customer_cannot_access_order_history(self):
        order_a = self._create_order(self.customer_a, 'Customer A', '9876543210')
        self.client.force_login(self.customer_a.user)

        self.customer_a.is_active = False
        self.customer_a.save()

        list_res = self.client.get(self.list_url)
        self.assertIn(list_res.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

        detail_res = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': order_a.order_number})
        )
        self.assertIn(detail_res.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))


class OrderLifecycleAndTrackingTests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Smartphones', slug='smartphones')
        self.product = Product.objects.create(
            name='Samsung Galaxy S22',
            slug='samsung-galaxy-s22',
            category=self.category,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-128-BLK',
            attributes={'storage': '128GB'},
            price=Decimal('25000.00'),
        )
        Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=10,
            low_stock_threshold=3,
            is_configured=True,
        )
        self.customer_a, _ = Customer.get_or_create_for_mobile('9876543210')
        self.customer_b, _ = Customer.get_or_create_for_mobile('9123456789')
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='admin_tester',
            email='admin@example.com',
            password='unused_test_password_123',
        )

    def _create_order(
        self,
        customer=None,
        fulfilment='home_delivery',
        payment_method=Order.PaymentMethod.PAY_ON_DELIVERY,
    ):
        return Order.objects.create(
            customer=customer,
            customer_name='Test Customer',
            customer_mobile='9876543210',
            fulfilment_method=fulfilment,
            payment_method=payment_method,
            building_details='Flat 1' if fulfilment == 'home_delivery' else '',
            street_locality='MG Road' if fulfilment == 'home_delivery' else '',
            area='Camp' if fulfilment == 'home_delivery' else '',
            city='Pune' if fulfilment == 'home_delivery' else '',
            state='Maharashtra' if fulfilment == 'home_delivery' else '',
            pin_code='411001' if fulfilment == 'home_delivery' else '',
            subtotal=Decimal('25000.00'),
            delivery_charge=Decimal('0.00') if fulfilment == 'store_pickup' else None,
            total=Decimal('25000.00'),
        )

    def test_valid_home_delivery_and_store_pickup_lifecycles_and_payment_remains_pending(self):
        delivery_order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        for next_status in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.SHIPPED,
            Order.OrderStatus.DELIVERED,
        ):
            delivery_order, entry = transition_order_status(
                delivery_order,
                next_status,
                changed_by=self.admin_user,
                note=f'Moved to {next_status}',
                is_customer_visible=True,
            )
            self.assertEqual(entry.new_status, next_status)

        self.assertEqual(delivery_order.order_status, Order.OrderStatus.DELIVERED)
        self.assertEqual(delivery_order.payment_status, Order.PaymentStatus.PENDING)
        self.assertEqual(delivery_order.status_history.count(), 4)

        pickup_order = self._create_order(self.customer_a, Order.FulfilmentMethod.STORE_PICKUP)
        for next_status in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.READY_FOR_PICKUP,
            Order.OrderStatus.PICKED_UP,
        ):
            pickup_order, _ = transition_order_status(
                pickup_order,
                next_status,
                changed_by=self.admin_user,
            )

        self.assertEqual(pickup_order.order_status, Order.OrderStatus.PICKED_UP)
        self.assertEqual(pickup_order.payment_status, Order.PaymentStatus.PENDING)

    def test_invalid_transitions_and_fulfilment_mismatches_are_blocked(self):
        delivery_order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)

        # Skipping intermediate steps blocked
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.SHIPPED)
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.DELIVERED)

        # Store-pickup statuses blocked for home delivery
        transition_order_status(delivery_order, Order.OrderStatus.CONFIRMED)
        transition_order_status(delivery_order, Order.OrderStatus.PROCESSING)
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.READY_FOR_PICKUP)

        # Home-delivery statuses blocked for store pickup
        pickup_order = self._create_order(self.customer_a, Order.FulfilmentMethod.STORE_PICKUP)
        transition_order_status(pickup_order, Order.OrderStatus.CONFIRMED)
        transition_order_status(pickup_order, Order.OrderStatus.PROCESSING)
        with self.assertRaises(ValidationError):
            transition_order_status(pickup_order, Order.OrderStatus.SHIPPED)

        # Backwards and terminal transitions blocked
        transition_order_status(delivery_order, Order.OrderStatus.SHIPPED)
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.PROCESSING)

        transition_order_status(delivery_order, Order.OrderStatus.DELIVERED)
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.CANCELLED)

    def test_cancellation_rules_for_delivery_and_pickup(self):
        delivery_order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        transition_order_status(delivery_order, Order.OrderStatus.CONFIRMED)
        transition_order_status(delivery_order, Order.OrderStatus.CANCELLED)
        self.assertEqual(delivery_order.order_status, Order.OrderStatus.CANCELLED)
        with self.assertRaises(ValidationError):
            transition_order_status(delivery_order, Order.OrderStatus.CONFIRMED)

        # Cannot cancel after shipped for home delivery
        shipped_order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        for st in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.SHIPPED,
        ):
            transition_order_status(shipped_order, st)
        with self.assertRaises(ValidationError):
            transition_order_status(shipped_order, Order.OrderStatus.CANCELLED)

        # Can cancel from ready_for_pickup before collection
        pickup_order = self._create_order(self.customer_a, Order.FulfilmentMethod.STORE_PICKUP)
        for st in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.READY_FOR_PICKUP,
        ):
            transition_order_status(pickup_order, st)
        transition_order_status(pickup_order, Order.OrderStatus.CANCELLED)
        self.assertEqual(pickup_order.order_status, Order.OrderStatus.CANCELLED)

    def test_status_history_is_append_only_and_checkout_creates_initial_history(self):
        self.client.force_login(self.customer_a.user)
        res = self.client.post(
            reverse('order-create'),
            {
                'customer_name': 'Amina',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)

        order = Order.objects.get(order_number=res.data['order_number'])
        history = list(order.status_history.all())
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].previous_status, '')
        self.assertEqual(history[0].new_status, Order.OrderStatus.PENDING)
        self.assertTrue(history[0].is_customer_visible)

        # Existing history entries cannot be overwritten
        history[0].note = 'Tampered note'
        with self.assertRaises(ValueError):
            history[0].save()

    def test_internal_notes_hidden_from_customer_detail_api_and_customer_cannot_mutate_status(self):
        order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        transition_order_status(
            order,
            Order.OrderStatus.CONFIRMED,
            changed_by=self.admin_user,
            note='INTERNAL: Check IMEI sticker before packing.',
            is_customer_visible=False,
        )
        transition_order_status(
            order,
            Order.OrderStatus.PROCESSING,
            changed_by=self.admin_user,
            note='Your smartphone passed QC and is being packed.',
            is_customer_visible=True,
        )

        self.client.force_login(self.customer_a.user)
        detail_url = reverse('my-orders-detail', kwargs={'order_number': order.order_number})
        res = self.client.get(detail_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        history = res.data['status_history']
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]['new_status'], 'confirmed')
        self.assertEqual(history[0]['message'], '')
        self.assertNotIn('INTERNAL', str(res.data))
        self.assertNotIn('is_customer_visible', history[0])
        self.assertNotIn('changed_by', history[0])
        self.assertEqual(
            history[1]['message'],
            'Your smartphone passed QC and is being packed.',
        )

        # Customer B cannot access Customer A's order or status history
        self.client.force_login(self.customer_b.user)
        other_res = self.client.get(detail_url)
        self.assertEqual(other_res.status_code, status.HTTP_404_NOT_FOUND)

        # Customer A cannot mutate order status via PATCH/POST
        self.client.force_login(self.customer_a.user)
        patch_res = self.client.patch(
            detail_url,
            {'order_status': 'delivered'},
            format='json',
        )
        self.assertEqual(patch_res.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_existing_order_without_status_history_and_guest_order_lifecycle(self):
        legacy_order = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        self.assertEqual(legacy_order.status_history.count(), 0)

        self.client.force_login(self.customer_a.user)
        res = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': legacy_order.order_number})
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['status_history'], [])
        self.assertEqual(res.data['order_status'], 'pending')

        # Guest order can still transition cleanly and remains excluded from Customer A's My Orders
        guest_order = self._create_order(None, Order.FulfilmentMethod.STORE_PICKUP)
        transition_order_status(
            guest_order,
            Order.OrderStatus.CONFIRMED,
            changed_by=self.admin_user,
        )
        self.assertEqual(guest_order.order_status, Order.OrderStatus.CONFIRMED)
        self.assertEqual(guest_order.status_history.count(), 1)
        guest_res = self.client.get(
            reverse('my-orders-detail', kwargs={'order_number': guest_order.order_number})
        )
        self.assertEqual(guest_res.status_code, status.HTTP_404_NOT_FOUND)

    def test_admin_form_restricts_invalid_transitions_and_records_history(self):
        order = self._create_order(self.customer_a, Order.FulfilmentMethod.STORE_PICKUP)
        form = OrderAdminForm(instance=order)
        allowed_keys = [choice[0] for choice in form.fields['order_status'].choices]
        self.assertEqual(allowed_keys, ['pending', 'confirmed', 'cancelled'])

        order_admin = OrderAdmin(Order, AdminSite())
        rf = RequestFactory()
        request = rf.post('/admin/orders/order/')
        request.user = self.admin_user

        # Invalid transition rejected by Admin form
        invalid_form = OrderAdminForm(
            data={
                'order_status': 'shipped',
                'payment_status': 'pending',
            },
            instance=order,
        )
        self.assertFalse(invalid_form.is_valid())
        self.assertIn('order_status', invalid_form.errors)

        valid_form = OrderAdminForm(
            data={
                'order_status': 'confirmed',
                'status_note': 'Confirmed at store desk.',
                'status_note_customer_visible': True,
                'payment_status': 'pending',
            },
            instance=order,
        )
        self.assertTrue(valid_form.is_valid(), valid_form.errors)
        updated_obj = valid_form.save(commit=False)
        order_admin.save_model(request, updated_obj, valid_form, change=True)

        order.refresh_from_db()
        self.assertEqual(order.order_status, 'confirmed')
        entry = order.status_history.get()
        self.assertEqual(entry.changed_by, self.admin_user)
        self.assertEqual(entry.note, 'Confirmed at store desk.')
        self.assertTrue(entry.is_customer_visible)

        # Quick bulk Confirm action succeeds for Pay on Delivery but blocks unpaid UPI QR orders
        unpaid_upi = self._create_order(
            self.customer_a,
            Order.FulfilmentMethod.STORE_PICKUP,
            payment_method=Order.PaymentMethod.UPI_QR,
        )
        pod_pending = self._create_order(self.customer_a, Order.FulfilmentMethod.HOME_DELIVERY)
        req_bulk = rf.post('/admin/orders/order/')
        req_bulk.user = self.admin_user
        with patch.object(order_admin, 'message_user'):
            confirm_selected_orders(
                order_admin,
                req_bulk,
                Order.objects.filter(pk__in=[unpaid_upi.pk, pod_pending.pk]),
            )
        unpaid_upi.refresh_from_db()
        pod_pending.refresh_from_db()
        self.assertEqual(unpaid_upi.order_status, Order.OrderStatus.PENDING)
        self.assertEqual(pod_pending.order_status, Order.OrderStatus.CONFIRMED)


class StorePickupScheduleAndOrderEmailTests(APITestCase):
    def setUp(self):
        InMemoryEmailOTPProvider.outbox.clear()
        self.category = Category.objects.create(name='Accessories', slug='accessories')
        self.brand = Brand.objects.create(name='MI', slug='mi')
        self.product = Product.objects.create(
            name='MI Wireless Headphones',
            slug='mi-wireless-headphones',
            category=self.category,
            brand=self.brand,
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            sku='MI-HP-BLK',
            attributes={'colour': 'Black'},
            price=Decimal('999.00'),
            is_active=True,
        )
        Inventory.objects.create(
            variant=self.variant,
            on_hand_stock=10,
            low_stock_threshold=2,
            is_configured=True,
        )
        self.order_create_url = reverse('order-create')

    def test_store_pickup_saves_schedule_note_and_rejects_past_date(self):
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        tomorrow = timezone.localdate() + timedelta(days=1)

        bad_res = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Amina Khan',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'pickup_date': yesterday,
                'pickup_time': '14:30',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('pickup_date', bad_res.data)

        ok_res = self.client.post(
            self.order_create_url,
            {
                'customer_name': 'Amina Khan',
                'customer_mobile': '9876543210',
                'customer_email': 'amina@gmail.com',
                'fulfilment_method': 'store_pickup',
                'pickup_date': tomorrow.isoformat(),
                'pickup_time': '15:30',
                'pickup_note': 'Will inspect headphones before leaving.',
                'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
            },
            format='json',
        )
        self.assertEqual(ok_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(ok_res.data['pickup_date'], tomorrow.isoformat())
        self.assertEqual(ok_res.data['pickup_time'], '15:30:00')
        self.assertEqual(ok_res.data['pickup_note'], 'Will inspect headphones before leaving.')

        order = Order.objects.get(order_number=ok_res.data['order_number'])
        self.assertEqual(order.pickup_date, tomorrow)
        self.assertEqual(order.pickup_time, time(15, 30))
        self.assertEqual(order.pickup_note, 'Will inspect headphones before leaving.')

    @override_settings(
        EMAIL_OTP_DELIVERY_BACKEND='in_memory',
        SHOP_OWNER_EMAIL='owner@isramobiles.test',
    )
    def test_store_pickup_order_sends_emails_to_customer_and_shop_owner(self):
        tomorrow = timezone.localdate() + timedelta(days=1)

        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Farhan Ahmed',
                    'customer_mobile': '9876543210',
                    'customer_email': 'customer@gmail.com',
                    'fulfilment_method': 'store_pickup',
                    'pickup_date': tomorrow.isoformat(),
                    'pickup_time': '16:45',
                    'pickup_note': 'Coming around 4:45 PM',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(InMemoryEmailOTPProvider.outbox), 2)

        recipients = [entry['to'] for entry in InMemoryEmailOTPProvider.outbox]
        self.assertEqual(recipients, ['customer@gmail.com', 'owner@isramobiles.test'])
        for mail in InMemoryEmailOTPProvider.outbox:
            self.assertIn(res.data['order_number'], mail['subject'] + mail['text'])
            self.assertIn('Coming around 4:45 PM', mail['text'])
            self.assertIn('04:45 PM', mail['text'])
            self.assertIn('maps.app.goo.gl/PguY9VrjvK2APnUy8', mail['text'])

    def test_checkout_config_exposes_store_pickup_map_url(self):
        cfg_res = self.client.get(reverse('orders-config'))
        self.assertEqual(cfg_res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            cfg_res.data['store_pickup_map_url'],
            'https://maps.app.goo.gl/PguY9VrjvK2APnUy8?g_st=ac',
        )

    @override_settings(
        DEBUG=False,
        EMAIL_OTP_DELIVERY_BACKEND='',
        GOOGLE_APPS_SCRIPT_OTP_URL='',
        GOOGLE_APPS_SCRIPT_OTP_SECRET='',
        SHOP_OWNER_EMAIL='owner@isramobiles.test',
    )
    def test_email_provider_failure_never_blocks_order_placement(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                self.order_create_url,
                {
                    'customer_name': 'Safe Order User',
                    'customer_mobile': '9876543210',
                    'customer_email': 'safe@gmail.com',
                    'fulfilment_method': 'store_pickup',
                    'pickup_date': tomorrow.isoformat(),
                    'pickup_time': '11:00',
                    'items': [{'product_id': self.product.id, 'variant_id': self.variant.id, 'quantity': 1}],
                },
                format='json',
            )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
