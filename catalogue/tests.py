import tempfile
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import models
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from customers.models import Customer
from inventory.models import Inventory, InventoryMovement
from inventory.services import add_stock
from orders.models import Order, OrderItem
from .admin import ProductVariantInlineFormSet
from .models import Brand, Category, Product, ProductImage, ProductVariant
from .serializers import ProductSerializer
from .services import archive_product, delete_product_if_safe, get_product_deletion_blockers


class ProductVariantAPITests(APITestCase):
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
            description='Refurbished flagship smartphone.',
        )
        self.active_variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-128-BLK',
            attributes={'storage': '128GB', 'colour': 'Phantom Black'},
            price=Decimal('25000.00'),
            compare_at_price=Decimal('32000.00'),
            is_active=True,
        )
        self.second_active_variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-256-GRN',
            attributes={'storage': '256GB', 'colour': 'Green'},
            price=Decimal('29000.00'),
            compare_at_price=None,
            is_active=True,
        )
        self.inactive_variant = ProductVariant.objects.create(
            product=self.product,
            sku='S22-512-WHT',
            attributes={'storage': '512GB', 'colour': 'White'},
            price=Decimal('34000.00'),
            compare_at_price=Decimal('38000.00'),
            is_active=False,
        )

    def test_product_detail_returns_only_active_variants(self):
        url = reverse('product-detail', kwargs={'slug': self.product.slug})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        variant_skus = [item['sku'] for item in response.data['variants']]
        self.assertEqual(variant_skus, ['S22-128-BLK', 'S22-256-GRN'])
        self.assertNotIn('S22-512-WHT', variant_skus)

    def test_product_list_returns_only_active_variants(self):
        url = reverse('product-list')
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        variant_skus = [item['sku'] for item in response.data[0]['variants']]
        self.assertEqual(variant_skus, ['S22-128-BLK', 'S22-256-GRN'])

    def test_product_with_no_active_variants_returns_empty_variants_list(self):
        product_no_variants = Product.objects.create(
            name='USB-C Cable',
            slug='usb-c-cable',
            category=self.category,
        )
        ProductVariant.objects.create(
            product=product_no_variants,
            sku='CABLE-INACTIVE',
            price=Decimal('499.00'),
            is_active=False,
        )

        url = reverse('product-detail', kwargs={'slug': product_no_variants.slug})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['variants'], [])

    def test_serializer_directly_filters_inactive_variants(self):
        serialized = ProductSerializer(self.product).data
        variant_ids = [item['id'] for item in serialized['variants']]
        self.assertEqual(
            variant_ids,
            [self.active_variant.id, self.second_active_variant.id],
        )
        self.assertNotIn(self.inactive_variant.id, variant_ids)

    def test_catalogue_exposes_customer_safe_stock_metadata_without_internal_fields(self):
        Inventory.objects.create(
            variant=self.active_variant,
            on_hand_stock=10,
            reserved_stock=2,
            low_stock_threshold=3,
            is_configured=True,
        )
        Inventory.objects.create(
            variant=self.second_active_variant,
            on_hand_stock=3,
            reserved_stock=1,
            low_stock_threshold=3,
            is_configured=True,
        )

        url = reverse('product-detail', kwargs={'slug': self.product.slug})
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        by_sku = {item['sku']: item for item in response.data['variants']}
        first = by_sku['S22-128-BLK']
        self.assertEqual(first['stock_status'], 'in_stock')
        self.assertTrue(first['in_stock'])
        self.assertFalse(first['low_stock'])
        self.assertEqual(first['available_stock'], 8)
        for forbidden in ('on_hand_stock', 'reserved_stock', 'low_stock_threshold', 'movements'):
            self.assertNotIn(forbidden, first)

        second = by_sku['S22-256-GRN']
        self.assertEqual(second['stock_status'], 'low_stock')
        self.assertTrue(second['in_stock'])
        self.assertTrue(second['low_stock'])
        self.assertEqual(second['available_stock'], 2)

    def test_unconfigured_or_missing_inventory_appears_out_of_stock(self):
        Inventory.objects.create(
            variant=self.active_variant,
            on_hand_stock=0,
            reserved_stock=0,
            is_configured=False,
        )
        # second_active_variant has no Inventory record at all
        url = reverse('product-list')
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        for variant in response.data[0]['variants']:
            self.assertEqual(variant['stock_status'], 'out_of_stock')
            self.assertFalse(variant['in_stock'])
            self.assertEqual(variant['available_stock'], 0)


class ProductArchivalAndAdminDeletionTests(APITestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Smartphones', slug='smartphones')
        self.brand = Brand.objects.create(name='Samsung', slug='samsung')
        self.product = Product.objects.create(
            name='Samsung Galaxy S23',
            slug='samsung-galaxy-s23',
            category=self.category,
            brand=self.brand,
            is_active=True,
        )
        self.variant_a = ProductVariant.objects.create(
            product=self.product,
            sku='S23-128-BLK',
            attributes={'storage': '128GB', 'colour': 'Black'},
            price=Decimal('32000.00'),
            is_active=True,
        )
        self.variant_b = ProductVariant.objects.create(
            product=self.product,
            sku='S23-256-GRN',
            attributes={'storage': '256GB', 'colour': 'Green'},
            price=Decimal('36000.00'),
            is_active=True,
        )
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='catalogue_admin',
            email='catadmin@example.com',
            password='unused_test_password_123',
        )

    def test_inventory_movement_protects_preserve_on_delete_protect(self):
        inv_field = InventoryMovement._meta.get_field('inventory')
        var_field = InventoryMovement._meta.get_field('variant')
        self.assertIs(inv_field.remote_field.on_delete, models.PROTECT)
        self.assertIs(var_field.remote_field.on_delete, models.PROTECT)

    def test_archive_product_deactivates_variants_blocks_purchase_and_preserves_inventory(self):
        inv_a, mov_a = add_stock(
            self.variant_a,
            6,
            user=self.admin_user,
            reason='Opening warehouse count',
        )
        inv_b, mov_b = add_stock(
            self.variant_b,
            4,
            user=self.admin_user,
            reason='Opening warehouse count',
        )

        # Archiving via service deactivates product & all active variants
        result = archive_product(self.product)
        self.assertTrue(result['product_archived'])
        self.assertEqual(result['deactivated_variants'], 2)

        self.product.refresh_from_db()
        self.variant_a.refresh_from_db()
        self.variant_b.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.assertFalse(self.variant_a.is_active)
        self.assertFalse(self.variant_b.is_active)

        # Inventory balances and movements remain completely intact
        inv_a.refresh_from_db()
        inv_b.refresh_from_db()
        self.assertEqual(inv_a.on_hand_stock, 6)
        self.assertEqual(inv_b.on_hand_stock, 4)
        self.assertTrue(InventoryMovement.objects.filter(pk=mov_a.pk).exists())
        self.assertTrue(InventoryMovement.objects.filter(pk=mov_b.pk).exists())

        # Archived product disappears from catalogue APIs
        list_res = self.client.get(reverse('product-list'))
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(list_res.data), 0)

        detail_res = self.client.get(
            reverse('product-detail', kwargs={'slug': self.product.slug})
        )
        self.assertEqual(detail_res.status_code, status.HTTP_404_NOT_FOUND)

        # Archived product / variant cannot be purchased via checkout API
        checkout_res = self.client.post(
            reverse('order-create'),
            {
                'customer_name': 'Amina Khan',
                'customer_mobile': '9876543210',
                'fulfilment_method': 'store_pickup',
                'items': [
                    {
                        'product_id': self.product.id,
                        'variant_id': self.variant_a.id,
                        'quantity': 1,
                    }
                ],
            },
            format='json',
        )
        self.assertEqual(checkout_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Order.objects.count(), 0)

    def test_deletion_blocked_for_inventory_movements_and_admin_can_archive_instead(self):
        add_stock(
            self.variant_a,
            3,
            user=self.admin_user,
            reason='Stock receipt #1',
        )
        blockers = get_product_deletion_blockers(self.product)
        self.assertFalse(blockers['can_delete'])
        self.assertEqual(blockers['movement_count'], 1)
        self.assertIn('inventory movement', blockers['summary_message'].lower())

        with self.assertRaises(ValidationError):
            delete_product_if_safe(self.product)

        # Admin delete page renders helpful explanation and Archive Instead CTA
        self.client.force_login(self.admin_user)
        delete_url = reverse('admin:catalogue_product_delete', args=[self.product.pk])
        get_res = self.client.get(delete_url)
        self.assertEqual(get_res.status_code, status.HTTP_200_OK)
        self.assertContains(get_res, 'Cannot Permanently Delete')
        self.assertContains(get_res, 'archive_instead')
        self.assertNotContains(get_res, 'Yes, I’m sure')

        # Raw forged permanent delete POST is safely blocked without deleting
        forged_post = self.client.post(delete_url, {'post': 'yes'})
        self.assertEqual(forged_post.status_code, status.HTTP_302_FOUND)
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        self.assertEqual(InventoryMovement.objects.count(), 1)

        # Clicking "Archive Product & Deactivate Variants Instead" archives safely
        archive_post = self.client.post(delete_url, {'archive_instead': '1'})
        self.assertEqual(archive_post.status_code, status.HTTP_302_FOUND)
        self.product.refresh_from_db()
        self.variant_a.refresh_from_db()
        self.variant_b.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.assertFalse(self.variant_a.is_active)
        self.assertFalse(self.variant_b.is_active)
        self.assertEqual(InventoryMovement.objects.count(), 1)
        self.assertEqual(Inventory.objects.get(variant=self.variant_a).on_hand_stock, 3)

    def test_deletion_blocked_for_order_history_even_without_inventory_movements(self):
        # Legacy order item referencing product & variant with zero inventory movements
        legacy_order = Order.objects.create(
            customer_name='Legacy Customer',
            customer_mobile='9876543210',
            fulfilment_method=Order.FulfilmentMethod.STORE_PICKUP,
            subtotal=Decimal('32000.00'),
            delivery_charge=Decimal('0.00'),
            total=Decimal('32000.00'),
        )
        order_item = OrderItem.objects.create(
            order=legacy_order,
            product=self.product,
            variant=self.variant_a,
            product_name=self.product.name,
            product_slug=self.product.slug,
            variant_sku=self.variant_a.sku,
            unit_price=self.variant_a.price,
            quantity=1,
            line_subtotal=Decimal('32000.00'),
        )

        blockers = get_product_deletion_blockers(self.product)
        self.assertFalse(blockers['can_delete'])
        self.assertEqual(blockers['order_items_count'], 1)
        self.assertEqual(blockers['movement_count'], 0)
        self.assertIn('order history', blockers['summary_message'].lower())

        # Admin delete confirmation + bulk delete_selected both block and explain archival
        self.client.force_login(self.admin_user)
        changelist_url = reverse('admin:catalogue_product_changelist')
        bulk_res = self.client.post(
            changelist_url,
            {
                'action': 'delete_selected',
                '_selected_action': [str(self.product.pk)],
            },
        )
        self.assertEqual(bulk_res.status_code, status.HTTP_200_OK)
        self.assertContains(bulk_res, 'Cannot Permanently Delete Selected Products')
        self.assertContains(bulk_res, 'Archive selected products')
        self.assertNotContains(bulk_res, 'Yes, I’m sure')

        # Archival action via Admin changelist deactivates product & variants while keeping OrderItem links intact
        archive_res = self.client.post(
            changelist_url,
            {
                'action': 'archive_selected_products',
                '_selected_action': [str(self.product.pk)],
            },
        )
        self.assertEqual(archive_res.status_code, status.HTTP_302_FOUND)
        self.product.refresh_from_db()
        self.variant_a.refresh_from_db()
        order_item.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.assertFalse(self.variant_a.is_active)
        self.assertEqual(order_item.product_id, self.product.id)
        self.assertEqual(order_item.variant_id, self.variant_a.id)

        # Inline variant delete formset also blocks deleting referenced variant
        from django.forms import inlineformset_factory
        InlineFS = inlineformset_factory(
            Product,
            ProductVariant,
            fields=('sku', 'price', 'is_active'),
            formset=ProductVariantInlineFormSet,
            extra=0,
            can_delete=True,
        )
        formset = InlineFS(
            data={
                'variants-TOTAL_FORMS': '2',
                'variants-INITIAL_FORMS': '2',
                'variants-MIN_NUM_FORMS': '0',
                'variants-MAX_NUM_FORMS': '1000',
                'variants-0-id': str(self.variant_a.id),
                'variants-0-sku': self.variant_a.sku,
                'variants-0-price': '32000.00',
                'variants-0-is_active': 'on',
                'variants-0-DELETE': 'on',
                'variants-1-id': str(self.variant_b.id),
                'variants-1-sku': self.variant_b.sku,
                'variants-1-price': '36000.00',
                'variants-1-is_active': 'on',
            },
            instance=self.product,
        )
        self.assertFalse(formset.is_valid())
        self.assertIn('order item', ' '.join(formset.non_form_errors()).lower())

    def test_unreferenced_product_can_be_permanently_deleted_after_validation(self):
        # Product with zero movements, zero order history, and unconfigured 0-stock inventory
        Inventory.objects.create(
            variant=self.variant_a,
            on_hand_stock=0,
            reserved_stock=0,
            is_configured=False,
        )
        blockers = get_product_deletion_blockers(self.product)
        self.assertTrue(blockers['can_delete'])

        self.client.force_login(self.admin_user)
        delete_url = reverse('admin:catalogue_product_delete', args=[self.product.pk])
        get_res = self.client.get(delete_url)
        self.assertEqual(get_res.status_code, status.HTTP_200_OK)
        self.assertContains(get_res, 'Relationship check passed')

        post_res = self.client.post(delete_url, {'post': 'yes'})
        self.assertEqual(post_res.status_code, status.HTTP_302_FOUND)
        self.assertFalse(Product.objects.filter(pk=self.product.pk).exists())
        self.assertFalse(ProductVariant.objects.filter(product_id=self.product.pk).exists())

    def test_unchecking_is_active_on_admin_change_page_deactivates_variants(self):
        add_stock(self.variant_a, 2, user=self.admin_user, reason='Initial')
        self.client.force_login(self.admin_user)
        change_url = reverse('admin:catalogue_product_change', args=[self.product.pk])
        res = self.client.post(
            change_url,
            {
                'name': self.product.name,
                'slug': self.product.slug,
                'category': str(self.category.pk),
                'brand': str(self.brand.pk),
                'description': 'Archived from admin form',
                # 'is_active' omitted -> False
                'variants-TOTAL_FORMS': '2',
                'variants-INITIAL_FORMS': '2',
                'variants-MIN_NUM_FORMS': '0',
                'variants-MAX_NUM_FORMS': '1000',
                'variants-0-id': str(self.variant_a.pk),
                'variants-0-sku': self.variant_a.sku,
                'variants-0-attributes': '{"storage": "128GB", "colour": "Black"}',
                'variants-0-price': '32000.00',
                'variants-0-is_active': 'on',
                'variants-1-id': str(self.variant_b.pk),
                'variants-1-sku': self.variant_b.sku,
                'variants-1-attributes': '{"storage": "256GB", "colour": "Green"}',
                'variants-1-price': '36000.00',
                'variants-1-is_active': 'on',
                'images-TOTAL_FORMS': '0',
                'images-INITIAL_FORMS': '0',
                'images-MIN_NUM_FORMS': '0',
                'images-MAX_NUM_FORMS': '1000',
            },
        )
        self.assertEqual(res.status_code, status.HTTP_302_FOUND)
        self.product.refresh_from_db()
        self.variant_a.refresh_from_db()
        self.variant_b.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.assertFalse(self.variant_a.is_active)
        self.assertFalse(self.variant_b.is_active)
        self.assertEqual(Inventory.objects.get(variant=self.variant_a).on_hand_stock, 2)
        self.assertEqual(InventoryMovement.objects.count(), 1)


_SHOP_ADMIN_PNG = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00'
    b'\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82'
)


class ShopOwnerSimplifiedAdminTests(APITestCase):
    def setUp(self):
        self._temp_media = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._temp_media.name)
        self._media_override.enable()

        User = get_user_model()
        self.staff_user = User.objects.create_superuser(
            username='shop_owner',
            email='owner@isramobiles.test',
            password='owner_password_123',
        )
        self.customer, _ = Customer.get_or_create_for_email('regular@gmail.com')

    def tearDown(self):
        self._media_override.disable()
        self._temp_media.cleanup()
        super().tearDown()

    def test_store_dashboard_restricted_to_staff_and_shows_quick_actions(self):
        # Unauthenticated or regular non-staff customer cannot access /admin/
        anon_res = self.client.get(reverse('admin:index'))
        self.assertEqual(anon_res.status_code, status.HTTP_302_FOUND)
        self.assertIn('/admin/login/', anon_res['Location'])

        self.client.force_login(self.customer.user)
        cust_res = self.client.get(reverse('admin:index'))
        self.assertEqual(cust_res.status_code, status.HTTP_302_FOUND)

        self.client.force_login(self.staff_user)
        staff_res = self.client.get(reverse('admin:index'))
        self.assertEqual(staff_res.status_code, status.HTTP_200_OK)
        self.assertContains(staff_res, 'ISRA MOBILES — Store Admin')
        self.assertContains(staff_res, 'Store Operations Dashboard')
        self.assertContains(staff_res, '+ Add New Product')
        self.assertContains(staff_res, 'Verify PhonePe UTRs')
        self.assertContains(staff_res, 'PhonePe Merchant QR')

    def test_add_category_brand_and_full_product_with_opening_stock_without_slug_or_json(self):
        self.client.force_login(self.staff_user)

        # Category & Brand creation without typing slugs
        cat_res = self.client.post(
            reverse('admin:catalogue_category_add'),
            {'name': 'Refurbished Phones', 'is_active': 'on'},
        )
        self.assertEqual(cat_res.status_code, status.HTTP_302_FOUND)
        category = Category.objects.get(name='Refurbished Phones')
        self.assertEqual(category.slug, 'refurbished-phones')

        brand_res = self.client.post(
            reverse('admin:catalogue_brand_add'),
            {'name': 'Apple', 'is_active': 'on'},
        )
        self.assertEqual(brand_res.status_code, status.HTTP_302_FOUND)
        brand = Brand.objects.get(name='Apple')
        self.assertEqual(brand.slug, 'apple')

        # Single-screen Add Product: blank slug, blank SKU, plain variant fields, opening stock, photo, and blank extra row
        img = SimpleUploadedFile('iphone14.png', _SHOP_ADMIN_PNG, content_type='image/png')
        add_res = self.client.post(
            reverse('admin:catalogue_product_add'),
            {
                'name': 'iPhone 14',
                'category': str(category.pk),
                'brand': str(brand.pk),
                'description': 'Clean mint condition.',
                'is_active': 'on',
                'slug': '',
                'variants-TOTAL_FORMS': '2',
                'variants-INITIAL_FORMS': '0',
                'variants-MIN_NUM_FORMS': '0',
                'variants-MAX_NUM_FORMS': '1000',
                'variants-0-variant_storage': '128GB',
                'variants-0-variant_colour': 'Midnight',
                'variants-0-variant_condition': 'Refurbished - Grade A',
                'variants-0-sku': '',
                'variants-0-price': '42999.00',
                'variants-0-compare_at_price': '54900.00',
                'variants-0-stock_change': '5',
                'variants-0-is_active': 'on',
                'variants-0-attributes': '{}',
                # Untouched blank row 1 should be ignored safely
                'variants-1-variant_storage': '',
                'variants-1-variant_colour': '',
                'variants-1-variant_condition': '',
                'variants-1-sku': '',
                'variants-1-price': '',
                'variants-1-compare_at_price': '',
                'variants-1-stock_change': '',
                'variants-1-is_active': 'on',
                'variants-1-attributes': '{}',
                'images-TOTAL_FORMS': '1',
                'images-INITIAL_FORMS': '0',
                'images-MIN_NUM_FORMS': '0',
                'images-MAX_NUM_FORMS': '1000',
                'images-0-image': img,
                'images-0-is_primary': 'on',
                'images-0-display_order': '0',
                'images-0-alt_text': '',
            },
        )
        self.assertEqual(add_res.status_code, status.HTTP_302_FOUND)

        product = Product.objects.get(name='iPhone 14')
        self.assertEqual(product.slug, 'iphone-14')
        self.assertEqual(product.variants.count(), 1)
        variant = product.variants.get()
        self.assertTrue(variant.sku.startswith('IPHONE-128GB-MIDN-'))
        self.assertEqual(
            variant.attributes,
            {
                'storage': '128GB',
                'colour': 'Midnight',
                'condition': 'Refurbished - Grade A',
            },
        )
        inv = Inventory.objects.get(variant=variant)
        self.assertTrue(inv.is_configured)
        self.assertEqual(inv.on_hand_stock, 5)
        self.assertEqual(inv.available_stock, 5)
        self.assertEqual(InventoryMovement.objects.filter(variant=variant).count(), 1)
        saved_img = ProductImage.objects.get(product=product)
        self.assertEqual(saved_img.alt_text, 'iPhone 14')

        # Creating a second product with same name generates unique slug automatically without failing
        add_dup_res = self.client.post(
            reverse('admin:catalogue_product_add'),
            {
                'name': 'iPhone 14',
                'category': str(category.pk),
                'brand': str(brand.pk),
                'description': 'Second listing.',
                'is_active': 'on',
                'slug': '',
                'variants-TOTAL_FORMS': '1',
                'variants-INITIAL_FORMS': '0',
                'variants-MIN_NUM_FORMS': '0',
                'variants-MAX_NUM_FORMS': '1000',
                'variants-0-variant_storage': '256GB',
                'variants-0-sku': '',
                'variants-0-price': '46999.00',
                'variants-0-is_active': 'on',
                'variants-0-attributes': '{}',
                'images-TOTAL_FORMS': '0',
                'images-INITIAL_FORMS': '0',
                'images-MIN_NUM_FORMS': '0',
                'images-MAX_NUM_FORMS': '1000',
            },
        )
        self.assertEqual(add_dup_res.status_code, status.HTTP_302_FOUND)
        self.assertTrue(Product.objects.filter(slug='iphone-14-2').exists())

        # Adjusting stock right on the Product change screen requires a reason when negative and logs movement
        change_url = reverse('admin:catalogue_product_change', args=[product.pk])
        missing_reason_res = self.client.post(
            change_url,
            {
                'name': 'iPhone 14',
                'slug': 'iphone-14',
                'category': str(category.pk),
                'brand': str(brand.pk),
                'description': 'Clean mint condition.',
                'is_active': 'on',
                'variants-TOTAL_FORMS': '1',
                'variants-INITIAL_FORMS': '1',
                'variants-MIN_NUM_FORMS': '0',
                'variants-MAX_NUM_FORMS': '1000',
                'variants-0-id': str(variant.pk),
                'variants-0-variant_storage': '128GB',
                'variants-0-variant_colour': 'Midnight',
                'variants-0-variant_condition': 'Refurbished - Grade A',
                'variants-0-sku': variant.sku,
                'variants-0-price': '42999.00',
                'variants-0-stock_change': '-2',
                'variants-0-stock_reason': '',
                'variants-0-is_active': 'on',
                'variants-0-attributes': '{}',
                'images-TOTAL_FORMS': '1',
                'images-INITIAL_FORMS': '1',
                'images-MIN_NUM_FORMS': '0',
                'images-MAX_NUM_FORMS': '1000',
                'images-0-id': str(saved_img.pk),
                'images-0-is_primary': 'on',
                'images-0-display_order': '0',
                'images-0-alt_text': 'iPhone 14',
            },
        )
        self.assertEqual(missing_reason_res.status_code, status.HTTP_200_OK)
        self.assertContains(missing_reason_res, 'Enter a reason when reducing stock')

        valid_adjust_res = self.client.post(
            change_url,
            {
                'name': 'iPhone 14',
                'slug': 'iphone-14',
                'category': str(category.pk),
                'brand': str(brand.pk),
                'description': 'Clean mint condition.',
                'is_active': 'on',
                'variants-TOTAL_FORMS': '1',
                'variants-INITIAL_FORMS': '1',
                'variants-MIN_NUM_FORMS': '0',
                'variants-MAX_NUM_FORMS': '1000',
                'variants-0-id': str(variant.pk),
                'variants-0-variant_storage': '128GB',
                'variants-0-variant_colour': 'Midnight',
                'variants-0-variant_condition': 'Refurbished - Grade A',
                'variants-0-sku': variant.sku,
                'variants-0-price': '41999.00',
                'variants-0-stock_change': '-2',
                'variants-0-stock_reason': 'Sold offline at store counter',
                'variants-0-is_active': 'on',
                'variants-0-attributes': '{}',
                'images-TOTAL_FORMS': '1',
                'images-INITIAL_FORMS': '1',
                'images-MIN_NUM_FORMS': '0',
                'images-MAX_NUM_FORMS': '1000',
                'images-0-id': str(saved_img.pk),
                'images-0-is_primary': 'on',
                'images-0-display_order': '0',
                'images-0-alt_text': 'iPhone 14',
            },
        )
        self.assertEqual(valid_adjust_res.status_code, status.HTTP_302_FOUND)
        inv.refresh_from_db()
        variant.refresh_from_db()
        self.assertEqual(variant.price, Decimal('41999.00'))
        self.assertEqual(inv.on_hand_stock, 3)
        self.assertEqual(InventoryMovement.objects.filter(variant=variant).count(), 2)
