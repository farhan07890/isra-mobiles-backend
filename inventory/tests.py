from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, close_old_connections
from django.db.models import F
from django.test import RequestFactory
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase, APITransactionTestCase
from catalogue.models import Brand, Category, Product, ProductVariant
from orders.lifecycle import transition_order_status
from orders.models import Order, OrderItem
from .admin import (
    InventoryAdmin,
    InventoryAdminForm,
    InventoryMovementAdmin,
    LowStockStatusFilter,
)
from .models import Inventory, InventoryMovement
from .services import (
    add_stock,
    adjust_stock,
    deduct_reserved_stock_for_order,
    release_reserved_stock_for_order,
)


def _create_catalogue_fixture():
    category = Category.objects.create(name='Smartphones', slug='smartphones')
    brand = Brand.objects.create(name='Samsung', slug='samsung')
    product = Product.objects.create(
        name='Samsung Galaxy S23',
        slug='samsung-galaxy-s23',
        category=category,
        brand=brand,
    )
    variant_a = ProductVariant.objects.create(
        product=product,
        sku='S23-128-BLK',
        attributes={'storage': '128GB', 'colour': 'Black'},
        price=Decimal('32000.00'),
        is_active=True,
    )
    variant_b = ProductVariant.objects.create(
        product=product,
        sku='S23-256-GRN',
        attributes={'storage': '256GB', 'colour': 'Green'},
        price=Decimal('36000.00'),
        is_active=True,
    )
    inactive_variant = ProductVariant.objects.create(
        product=product,
        sku='S23-512-WHT',
        attributes={'storage': '512GB', 'colour': 'White'},
        price=Decimal('42000.00'),
        is_active=False,
    )
    return product, variant_a, variant_b, inactive_variant


def _checkout_payload(items, *, fulfilment='home_delivery'):
    payload = {
        'customer_name': 'Amina Khan',
        'customer_mobile': '9876543210',
        'customer_email': '',
        'fulfilment_method': fulfilment,
        'items': items,
    }
    if fulfilment == 'home_delivery':
        payload.update({
            'building_details': 'Flat 202, Noor Residency',
            'street_locality': 'MG Road',
            'area': 'Camp',
            'city': 'Pune',
            'state': 'Maharashtra',
            'pin_code': '411001',
        })
    return payload


class InventoryModelAndServiceTests(APITestCase):
    def setUp(self):
        self.product, self.variant_a, self.variant_b, self.inactive_variant = (
            _create_catalogue_fixture()
        )
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='inventory_admin',
            email='inv@example.com',
            password='unused_test_password_123',
        )

    def test_inventory_creation_available_calculation_and_validation(self):
        inv = Inventory.objects.create(
            variant=self.variant_a,
            on_hand_stock=12,
            reserved_stock=4,
            low_stock_threshold=5,
            is_configured=True,
        )
        inv.full_clean()
        self.assertEqual(inv.available_stock, 8)
        self.assertEqual(inv.stock_status, 'in_stock')
        self.assertFalse(inv.is_low_stock)

        # Low stock boundary check
        inv.reserved_stock = 7
        inv.full_clean()
        self.assertEqual(inv.available_stock, 5)
        self.assertTrue(inv.is_low_stock)
        self.assertEqual(inv.stock_status, 'low_stock')

        # Reserved cannot exceed on hand (clean + DB constraint)
        inv.reserved_stock = 13
        with self.assertRaises(ValidationError):
            inv.full_clean()

        with self.assertRaises(IntegrityError):
            Inventory.objects.filter(pk=inv.pk).update(
                reserved_stock=F('on_hand_stock') + 1
            )

    def test_unconfigured_inventory_cannot_hold_stock(self):
        inv = Inventory(
            variant=self.variant_a,
            on_hand_stock=5,
            reserved_stock=0,
            is_configured=False,
        )
        with self.assertRaises(ValidationError):
            inv.full_clean()

    def test_add_stock_and_manual_adjustment_create_append_only_movements(self):
        inv = Inventory.objects.create(
            variant=self.variant_a,
            on_hand_stock=0,
            reserved_stock=0,
            low_stock_threshold=3,
            is_configured=False,
        )
        inv, add_mov = add_stock(
            inv,
            10,
            user=self.admin_user,
            reason='Supplier invoice #INV-101',
        )
        self.assertTrue(inv.is_configured)
        self.assertEqual(inv.on_hand_stock, 10)
        self.assertEqual(inv.available_stock, 10)
        self.assertEqual(add_mov.movement_type, InventoryMovement.MovementType.ADDITION)
        self.assertEqual(add_mov.quantity, 10)
        self.assertEqual(add_mov.on_hand_before, 0)
        self.assertEqual(add_mov.on_hand_after, 10)

        # Manual adjustment requires a non-empty reason
        with self.assertRaises(ValidationError):
            adjust_stock(inv, -2, user=self.admin_user, reason='   ')

        # Manual reduction succeeds with reason
        inv, adj_mov = adjust_stock(
            inv,
            -3,
            user=self.admin_user,
            reason='Cycle count shrinkage adjustment',
        )
        self.assertEqual(inv.on_hand_stock, 7)
        self.assertEqual(adj_mov.movement_type, InventoryMovement.MovementType.MANUAL_ADJUSTMENT)
        self.assertEqual(adj_mov.quantity, -3)
        self.assertEqual(adj_mov.on_hand_before, 10)
        self.assertEqual(adj_mov.on_hand_after, 7)

        # Cannot reduce on_hand below reserved_stock
        inv.reserved_stock = 4
        inv.save(update_fields=['reserved_stock'])
        with self.assertRaises(ValidationError):
            adjust_stock(inv, -4, user=self.admin_user, reason='Too large deduction')

        # Append-only movement protection (instance save, delete, queryset update/delete)
        add_mov.reason = 'Tampered reason'
        with self.assertRaises(ValidationError):
            add_mov.save()
        with self.assertRaises(ValidationError):
            add_mov.delete()
        with self.assertRaises(ValidationError):
            InventoryMovement.objects.filter(pk=add_mov.pk).update(reason='Tampered')
        with self.assertRaises(ValidationError):
            InventoryMovement.objects.filter(pk=add_mov.pk).delete()

    def test_admin_prevents_silent_stock_overwrite_and_filters_low_stock(self):
        inv_low = Inventory.objects.create(
            variant=self.variant_a,
            on_hand_stock=4,
            reserved_stock=1,
            low_stock_threshold=4,
            is_configured=True,
        )
        inv_ok = Inventory.objects.create(
            variant=self.variant_b,
            on_hand_stock=20,
            reserved_stock=2,
            low_stock_threshold=4,
            is_configured=True,
        )

        # Admin form has no direct on_hand_stock/reserved_stock fields and enforces reason
        bad_form = InventoryAdminForm(
            data={
                'low_stock_threshold': 4,
                'stock_action': 'adjust',
                'quantity_change': 2,
                'adjustment_reason': '',
            },
            instance=inv_low,
        )
        self.assertFalse(bad_form.is_valid())
        self.assertIn('adjustment_reason', bad_form.errors)
        self.assertNotIn('on_hand_stock', bad_form.fields)
        self.assertNotIn('reserved_stock', bad_form.fields)

        factory = RequestFactory()
        request = factory.post('/admin/inventory/inventory/')
        request.user = self.admin_user
        from django.contrib.messages.storage.fallback import FallbackStorage

        setattr(request, 'session', 'session')
        setattr(request, '_messages', FallbackStorage(request))

        inv_admin = InventoryAdmin(Inventory, AdminSite())
        good_form = InventoryAdminForm(
            data={
                'low_stock_threshold': 6,
                'stock_action': 'add',
                'quantity_change': 5,
                'adjustment_reason': 'Restocked from Mumbai warehouse',
            },
            instance=inv_low,
        )
        self.assertTrue(good_form.is_valid(), good_form.errors)
        obj = good_form.save(commit=False)
        inv_admin.save_model(request, obj, good_form, change=True)

        inv_low.refresh_from_db()
        self.assertEqual(inv_low.on_hand_stock, 9)
        self.assertEqual(inv_low.low_stock_threshold, 6)
        self.assertEqual(InventoryMovement.objects.filter(inventory=inv_low).count(), 1)

        # Low-stock filter check (inv_low: 9 - 1 = 8 > 6 healthy; inv_ok: 18 > 4)
        # Drop inv_low available via reservation check -> set threshold higher to simulate low
        inv_low.low_stock_threshold = 8
        inv_low.save(update_fields=['low_stock_threshold'])

        filter_inst = LowStockStatusFilter(
            request,
            {'stock_level': ['low_only']},
            Inventory,
            inv_admin,
        )
        filtered_ids = list(
            filter_inst.queryset(request, Inventory.objects.all()).values_list('id', flat=True)
        )
        self.assertEqual(filtered_ids, [inv_low.id])
        self.assertNotIn(inv_ok.id, filtered_ids)

        out_filter = LowStockStatusFilter(
            request,
            {'stock_level': ['in_stock']},
            Inventory,
            inv_admin,
        )
        healthy_ids = list(
            out_filter.queryset(request, Inventory.objects.all()).values_list('id', flat=True)
        )
        self.assertEqual(healthy_ids, [inv_ok.id])

        mov_admin = InventoryMovementAdmin(InventoryMovement, AdminSite())
        self.assertFalse(mov_admin.has_add_permission(request))
        self.assertFalse(mov_admin.has_change_permission(request))
        self.assertFalse(mov_admin.has_delete_permission(request))


class OrderInventoryIntegrationTests(APITestCase):
    def setUp(self):
        self.product, self.variant_a, self.variant_b, self.inactive_variant = (
            _create_catalogue_fixture()
        )
        self.inv_a = Inventory.objects.create(
            variant=self.variant_a,
            on_hand_stock=5,
            reserved_stock=0,
            low_stock_threshold=2,
            is_configured=True,
        )
        self.inv_b = Inventory.objects.create(
            variant=self.variant_b,
            on_hand_stock=3,
            reserved_stock=0,
            low_stock_threshold=2,
            is_configured=True,
        )
        self.url = reverse('order-create')
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='lifecycle_admin',
            email='lifecycle@example.com',
            password='unused_test_password_123',
        )

    def test_successful_reservation_and_duplicate_variant_merging(self):
        payload = _checkout_payload([
            {'product_id': self.product.id, 'variant_id': self.variant_a.id, 'quantity': 2},
            {'product_id': self.product.id, 'variant_id': self.variant_a.id, 'quantity': 1},
            {'product_id': self.product.id, 'variant_id': self.variant_b.id, 'quantity': 2},
        ])
        response = self.client.post(self.url, payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        order = Order.objects.get(order_number=response.data['order_number'])
        self.assertEqual(order.stock_state, Order.StockState.RESERVED)

        self.inv_a.refresh_from_db()
        self.inv_b.refresh_from_db()
        self.assertEqual(self.inv_a.on_hand_stock, 5)
        self.assertEqual(self.inv_a.reserved_stock, 3)
        self.assertEqual(self.inv_a.available_stock, 2)
        self.assertEqual(self.inv_b.on_hand_stock, 3)
        self.assertEqual(self.inv_b.reserved_stock, 2)
        self.assertEqual(self.inv_b.available_stock, 1)

        movements = InventoryMovement.objects.filter(order=order)
        self.assertEqual(movements.count(), 2)
        self.assertTrue(
            all(m.movement_type == InventoryMovement.MovementType.RESERVATION for m in movements)
        )

    def test_insufficient_stock_and_transaction_rollback_prevent_partial_orders(self):
        # First variant has enough (2 <= 5), second variant lacks stock (4 > 3)
        payload = _checkout_payload([
            {'product_id': self.product.id, 'variant_id': self.variant_a.id, 'quantity': 2},
            {'product_id': self.product.id, 'variant_id': self.variant_b.id, 'quantity': 4},
        ])
        response = self.client.post(self.url, payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Only 3 unit(s) available', str(response.data['items']))

        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(OrderItem.objects.count(), 0)
        self.assertEqual(InventoryMovement.objects.count(), 0)
        self.inv_a.refresh_from_db()
        self.inv_b.refresh_from_db()
        self.assertEqual(self.inv_a.reserved_stock, 0)
        self.assertEqual(self.inv_b.reserved_stock, 0)

    def test_inactive_unconfigured_and_missing_inventory_variants_rejected(self):
        # 1. Inactive variant (even if inventory row exists)
        Inventory.objects.create(
            variant=self.inactive_variant,
            on_hand_stock=10,
            is_configured=True,
        )
        res_inactive = self.client.post(
            self.url,
            _checkout_payload([
                {'product_id': self.product.id, 'variant_id': self.inactive_variant.id, 'quantity': 1}
            ]),
            format='json',
        )
        self.assertEqual(res_inactive.status_code, status.HTTP_400_BAD_REQUEST)

        # 2. Unconfigured zero-stock variant (e.g. migrated legacy variant)
        unconfigured = ProductVariant.objects.create(
            product=self.product,
            sku='S23-UNCONF',
            price=Decimal('30000.00'),
            is_active=True,
        )
        Inventory.objects.create(
            variant=unconfigured,
            on_hand_stock=0,
            reserved_stock=0,
            is_configured=False,
        )
        res_unconf = self.client.post(
            self.url,
            _checkout_payload([
                {'product_id': self.product.id, 'variant_id': unconfigured.id, 'quantity': 1}
            ]),
            format='json',
        )
        self.assertEqual(res_unconf.status_code, status.HTTP_400_BAD_REQUEST)

        # 3. Missing inventory record entirely (must NOT be treated as unlimited)
        no_inv = ProductVariant.objects.create(
            product=self.product,
            sku='S23-NO-INV',
            price=Decimal('30000.00'),
            is_active=True,
        )
        res_missing = self.client.post(
            self.url,
            _checkout_payload([
                {'product_id': self.product.id, 'variant_id': no_inv.id, 'quantity': 1}
            ]),
            format='json',
        )
        self.assertEqual(res_missing.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.count(), 0)

    def test_cancellation_releases_reserved_stock_exactly_once(self):
        response = self.client.post(
            self.url,
            _checkout_payload([
                {'product_id': self.product.id, 'variant_id': self.variant_a.id, 'quantity': 3}
            ]),
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(order_number=response.data['order_number'])

        self.inv_a.refresh_from_db()
        self.assertEqual(self.inv_a.reserved_stock, 3)
        self.assertEqual(self.inv_a.available_stock, 2)

        transition_order_status(
            order,
            Order.OrderStatus.CANCELLED,
            changed_by=self.admin_user,
            note='Customer cancelled before dispatch.',
        )
        order.refresh_from_db()
        self.inv_a.refresh_from_db()
        self.assertEqual(order.stock_state, Order.StockState.RELEASED)
        self.assertEqual(self.inv_a.on_hand_stock, 5)
        self.assertEqual(self.inv_a.reserved_stock, 0)
        self.assertEqual(self.inv_a.available_stock, 5)

        release_movements = InventoryMovement.objects.filter(
            order=order,
            movement_type=InventoryMovement.MovementType.RESERVATION_RELEASE,
        )
        self.assertEqual(release_movements.count(), 1)

        # Calling release directly again is an idempotent no-op
        second_attempt = release_reserved_stock_for_order(order, user=self.admin_user)
        self.assertEqual(second_attempt, [])
        self.inv_a.refresh_from_db()
        self.assertEqual(self.inv_a.reserved_stock, 0)
        self.assertEqual(release_movements.count(), 1)

    def test_shipped_and_picked_up_deduct_stock_exactly_once(self):
        # 1. Home delivery -> shipped deducts on_hand and reserved once
        delivery_res = self.client.post(
            self.url,
            _checkout_payload(
                [{'product_id': self.product.id, 'variant_id': self.variant_a.id, 'quantity': 2}],
                fulfilment='home_delivery',
            ),
            format='json',
        )
        self.assertEqual(delivery_res.status_code, status.HTTP_201_CREATED)
        delivery_order = Order.objects.get(order_number=delivery_res.data['order_number'])

        for next_status in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.SHIPPED,
        ):
            transition_order_status(delivery_order, next_status, changed_by=self.admin_user)

        delivery_order.refresh_from_db()
        self.inv_a.refresh_from_db()
        self.assertEqual(delivery_order.stock_state, Order.StockState.DEDUCTED)
        self.assertEqual(self.inv_a.on_hand_stock, 3)
        self.assertEqual(self.inv_a.reserved_stock, 0)
        self.assertEqual(self.inv_a.available_stock, 3)

        # Moving to delivered or retrying direct deduction does NOT deduct again
        transition_order_status(
            delivery_order,
            Order.OrderStatus.DELIVERED,
            changed_by=self.admin_user,
        )
        self.assertEqual(deduct_reserved_stock_for_order(delivery_order), [])
        self.inv_a.refresh_from_db()
        self.assertEqual(self.inv_a.on_hand_stock, 3)
        self.assertEqual(
            InventoryMovement.objects.filter(
                order=delivery_order,
                movement_type=InventoryMovement.MovementType.SALE_DEDUCTION,
            ).count(),
            1,
        )

        # 2. Store pickup -> picked_up deducts on_hand and reserved once
        pickup_res = self.client.post(
            self.url,
            _checkout_payload(
                [{'product_id': self.product.id, 'variant_id': self.variant_b.id, 'quantity': 2}],
                fulfilment='store_pickup',
            ),
            format='json',
        )
        self.assertEqual(pickup_res.status_code, status.HTTP_201_CREATED)
        pickup_order = Order.objects.get(order_number=pickup_res.data['order_number'])

        for next_status in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.READY_FOR_PICKUP,
        ):
            transition_order_status(pickup_order, next_status, changed_by=self.admin_user)

        # Still reserved before pickup
        self.inv_b.refresh_from_db()
        self.assertEqual(self.inv_b.on_hand_stock, 3)
        self.assertEqual(self.inv_b.reserved_stock, 2)

        transition_order_status(
            pickup_order,
            Order.OrderStatus.PICKED_UP,
            changed_by=self.admin_user,
        )
        pickup_order.refresh_from_db()
        self.inv_b.refresh_from_db()
        self.assertEqual(pickup_order.stock_state, Order.StockState.DEDUCTED)
        self.assertEqual(self.inv_b.on_hand_stock, 1)
        self.assertEqual(self.inv_b.reserved_stock, 0)
        self.assertEqual(self.inv_b.available_stock, 1)

    def test_pre_inventory_orders_never_modify_stock_on_lifecycle_changes(self):
        legacy_delivery = Order.objects.create(
            customer_name='Legacy Buyer',
            customer_mobile='9876543210',
            fulfilment_method=Order.FulfilmentMethod.HOME_DELIVERY,
            building_details='Flat 1',
            street_locality='Road 1',
            area='Camp',
            city='Pune',
            state='Maharashtra',
            pin_code='411001',
            subtotal=Decimal('32000.00'),
            total=Decimal('32000.00'),
            stock_state=Order.StockState.NONE,
        )
        OrderItem.objects.create(
            order=legacy_delivery,
            product=self.product,
            variant=self.variant_a,
            product_name=self.product.name,
            product_slug=self.product.slug,
            variant_sku=self.variant_a.sku,
            unit_price=self.variant_a.price,
            quantity=4,
            line_subtotal=Decimal('128000.00'),
        )

        # Ship & deliver legacy order -> stock remains 5 on_hand, 0 reserved
        for st in (
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PROCESSING,
            Order.OrderStatus.SHIPPED,
            Order.OrderStatus.DELIVERED,
        ):
            transition_order_status(legacy_delivery, st, changed_by=self.admin_user)

        self.inv_a.refresh_from_db()
        self.assertEqual(self.inv_a.on_hand_stock, 5)
        self.assertEqual(self.inv_a.reserved_stock, 0)
        self.assertEqual(InventoryMovement.objects.filter(order=legacy_delivery).count(), 0)

        # Cancel a second legacy order -> stock still untouched
        legacy_cancel = Order.objects.create(
            customer_name='Legacy Cancel',
            customer_mobile='9876543210',
            fulfilment_method=Order.FulfilmentMethod.STORE_PICKUP,
            subtotal=Decimal('32000.00'),
            delivery_charge=Decimal('0.00'),
            total=Decimal('32000.00'),
            stock_state=Order.StockState.NONE,
        )
        OrderItem.objects.create(
            order=legacy_cancel,
            product=self.product,
            variant=self.variant_a,
            product_name=self.product.name,
            product_slug=self.product.slug,
            variant_sku=self.variant_a.sku,
            unit_price=self.variant_a.price,
            quantity=4,
            line_subtotal=Decimal('128000.00'),
        )
        transition_order_status(
            legacy_cancel,
            Order.OrderStatus.CANCELLED,
            changed_by=self.admin_user,
        )
        self.inv_a.refresh_from_db()
        self.assertEqual(self.inv_a.on_hand_stock, 5)
        self.assertEqual(self.inv_a.reserved_stock, 0)
        self.assertEqual(InventoryMovement.objects.filter(order=legacy_cancel).count(), 0)


class ConcurrentCheckoutReservationTests(APITransactionTestCase):
    def test_concurrent_checkouts_do_not_oversell_last_unit(self):
        product, variant_a, _, _ = _create_catalogue_fixture()
        Inventory.objects.create(
            variant=variant_a,
            on_hand_stock=1,
            reserved_stock=0,
            low_stock_threshold=1,
            is_configured=True,
        )

        url = reverse('order-create')
        payload = _checkout_payload(
            [{'product_id': product.id, 'variant_id': variant_a.id, 'quantity': 1}],
            fulfilment='store_pickup',
        )

        def place_order(_idx):
            close_old_connections()
            try:
                client = self.client_class()
                response = client.post(url, payload, format='json')
                return response.status_code, response.data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(place_order, range(2)))

        statuses = sorted(code for code, _ in results)
        self.assertEqual(
            statuses,
            [status.HTTP_201_CREATED, status.HTTP_400_BAD_REQUEST],
            f'Unexpected concurrent checkout results: {results}',
        )
        rejected_data = next(data for code, data in results if code == status.HTTP_400_BAD_REQUEST)
        self.assertIn('out of stock', str(rejected_data['items']).lower())

        inv = Inventory.objects.get(variant=variant_a)
        self.assertEqual(inv.on_hand_stock, 1)
        self.assertEqual(inv.reserved_stock, 1)
        self.assertEqual(inv.available_stock, 0)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(
            InventoryMovement.objects.filter(
                variant=variant_a,
                movement_type=InventoryMovement.MovementType.RESERVATION,
            ).count(),
            1,
        )
