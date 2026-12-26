from django import forms
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html
from inventory.models import Inventory
from inventory.services import add_stock, adjust_stock, get_variant_stock_summary
from .models import Brand, Category, Product, ProductImage, ProductVariant
from .services import (
    archive_product,
    archive_products,
    delete_product_if_safe,
    generate_unique_slug,
    generate_unique_variant_sku,
    get_product_deletion_blockers,
    get_variant_deletion_blockers,
)


class CategoryAdminForm(forms.ModelForm):
    slug = forms.SlugField(
        required=False,
        max_length=50,
        label='Web URL Slug (Auto-filled)',
        help_text='Optional — created automatically from Category Name if left blank.',
    )

    class Meta:
        model = Category
        fields = ('name', 'parent', 'description', 'is_active', 'slug')

    def clean(self):
        cleaned = super().clean()
        name = (cleaned.get('name') or '').strip()
        slug = (cleaned.get('slug') or '').strip()
        if name and not slug:
            cleaned['slug'] = generate_unique_slug(
                Category,
                name,
                exclude_pk=self.instance.pk if self.instance and self.instance.pk else None,
            )
        return cleaned


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    form = CategoryAdminForm
    list_display = ('name', 'parent', 'is_active')
    prepopulated_fields = {'slug': ('name',)}
    list_filter = ('is_active',)
    search_fields = ('name',)
    fieldsets = (
        (
            'Category Details',
            {
                'fields': ('name', 'parent', 'description', 'is_active'),
            },
        ),
        (
            'Advanced: Web URL Slug (Auto-filled)',
            {
                'classes': ('collapse',),
                'fields': ('slug',),
            },
        ),
    )


class BrandAdminForm(forms.ModelForm):
    slug = forms.SlugField(
        required=False,
        max_length=50,
        label='Web URL Slug (Auto-filled)',
        help_text='Optional — created automatically from Brand Name if left blank.',
    )

    class Meta:
        model = Brand
        fields = ('name', 'logo_url', 'is_active', 'slug')
        labels = {
            'name': 'Brand Name',
            'logo_url': 'Brand Logo Image URL (Optional)',
            'is_active': 'Visible in Storefront',
        }

    def clean(self):
        cleaned = super().clean()
        name = (cleaned.get('name') or '').strip()
        slug = (cleaned.get('slug') or '').strip()
        if name and not slug:
            cleaned['slug'] = generate_unique_slug(
                Brand,
                name,
                exclude_pk=self.instance.pk if self.instance and self.instance.pk else None,
            )
        return cleaned


@admin.register(Brand)
class BrandAdmin(admin.ModelAdmin):
    form = BrandAdminForm
    list_display = ('name', 'logo_thumbnail', 'is_active')
    prepopulated_fields = {'slug': ('name',)}
    list_filter = ('is_active',)
    search_fields = ('name',)
    readonly_fields = ('logo_preview',)
    fieldsets = (
        (
            'Brand Details',
            {
                'fields': ('name', 'logo_url', 'logo_preview', 'is_active'),
            },
        ),
        (
            'Advanced: Web URL Slug (Auto-filled)',
            {
                'classes': ('collapse',),
                'fields': ('slug',),
            },
        ),
    )

    @admin.display(description='Logo')
    def logo_thumbnail(self, obj):
        if obj.logo_url:
            return format_html(
                '<img src="{}" alt="{}" style="width:32px;height:32px;object-fit:contain;border:1px solid #d5d0c5;background:#fff;" />',
                obj.logo_url,
                obj.name,
            )
        return '—'

    @admin.display(description='Current Logo Preview')
    def logo_preview(self, obj):
        if obj and obj.logo_url:
            return format_html(
                '<img src="{}" alt="{}" style="max-width:120px;max-height:64px;object-fit:contain;border:1px solid #d5d0c5;padding:4px;background:#fff;" />',
                obj.logo_url,
                obj.name,
            )
        return 'Paste an image URL above (optional) to preview the logo.'


class ProductVariantInlineForm(forms.ModelForm):
    """Non-technical variant form: plain Storage, Colour, Condition boxes, auto-SKU, and inline Stock."""

    sku = forms.CharField(
        required=False,
        max_length=100,
        label='SKU Code (Auto if blank)',
        widget=forms.TextInput(attrs={'placeholder': 'Auto-generated', 'style': 'width: 145px;'}),
    )
    variant_storage = forms.CharField(
        required=False,
        max_length=60,
        label='Storage / Spec',
        widget=forms.TextInput(attrs={'placeholder': 'e.g. 128GB', 'style': 'width: 105px;'}),
    )
    variant_colour = forms.CharField(
        required=False,
        max_length=60,
        label='Colour',
        widget=forms.TextInput(attrs={'placeholder': 'e.g. Black', 'style': 'width: 100px;'}),
    )
    variant_condition = forms.CharField(
        required=False,
        max_length=60,
        label='Condition',
        widget=forms.TextInput(attrs={'placeholder': 'New / Refurb', 'style': 'width: 110px;'}),
    )
    stock_change = forms.IntegerField(
        required=False,
        label='Stock (+ / -)',
        widget=forms.NumberInput(attrs={'placeholder': 'e.g. 5', 'style': 'width: 80px;'}),
        help_text='For new variants: opening quantity. For existing: + to add, - to adjust.',
    )
    stock_reason = forms.CharField(
        required=False,
        max_length=200,
        label='Stock Note',
        widget=forms.TextInput(attrs={'placeholder': 'Required if -', 'style': 'width: 120px;'}),
    )

    class Meta:
        model = ProductVariant
        fields = (
            'variant_storage',
            'variant_colour',
            'variant_condition',
            'sku',
            'price',
            'compare_at_price',
            'is_active',
            'attributes',
        )
        labels = {
            'price': 'Selling Price (₹)',
            'compare_at_price': 'Original MRP (₹)',
            'is_active': 'Active',
        }
        widgets = {
            'attributes': forms.HiddenInput(),
            'price': forms.NumberInput(attrs={'placeholder': '₹ Price', 'style': 'width: 105px;'}),
            'compare_at_price': forms.NumberInput(attrs={'placeholder': 'Optional MRP', 'style': 'width: 105px;'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['attributes'].required = False
        if self.instance and self.instance.pk:
            attrs = self.instance.attributes if isinstance(self.instance.attributes, dict) else {}
            self.fields['variant_storage'].initial = attrs.get('storage', '')
            self.fields['variant_colour'].initial = attrs.get('colour') or attrs.get('color') or ''
            self.fields['variant_condition'].initial = attrs.get('condition', '')

    def has_changed(self):
        changed = super().has_changed()
        if not changed:
            return False
        if self.instance and self.instance.pk:
            # Avoid false dirty detection when only empty attributes JSON matches existing empty dict.
            if self.changed_data == ['attributes']:
                raw_attrs = self.data.get(self.add_prefix('attributes'), '')
                if raw_attrs in ('', '{}', 'null') and not (self.instance.attributes or {}):
                    return False
            return True

        # Treat a brand-new extra inline row as changed ONLY if user filled meaningful variant fields.
        meaningful_fields = (
            'variant_storage',
            'variant_colour',
            'variant_condition',
            'sku',
            'price',
            'compare_at_price',
            'stock_change',
            'stock_reason',
        )
        for name in meaningful_fields:
            raw_val = (self.data.get(self.add_prefix(name)) or '').strip()
            if raw_val:
                return True

        raw_attrs = (self.data.get(self.add_prefix('attributes')) or '').strip()
        if raw_attrs and raw_attrs not in ('{}', 'null'):
            return True
        return False

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('DELETE'):
            return cleaned

        raw_storage = (cleaned.get('variant_storage') or '').strip()
        raw_colour = (cleaned.get('variant_colour') or '').strip()
        raw_condition = (cleaned.get('variant_condition') or '').strip()
        stock_change = cleaned.get('stock_change')
        stock_reason = (cleaned.get('stock_reason') or '').strip()
        price = cleaned.get('price')
        sku = (cleaned.get('sku') or '').strip()

        has_plain_input = any(
            self.add_prefix(name) in self.data
            for name in ('variant_storage', 'variant_colour', 'variant_condition')
        )
        has_any_data = bool(
            (self.instance and self.instance.pk)
            or raw_storage
            or raw_colour
            or raw_condition
            or sku
            or price is not None
            or stock_change is not None
        )
        if not has_any_data:
            return cleaned

        # Preserve unknown custom JSON keys while keeping plain Shop-Owner inputs easy to edit.
        base_attrs = cleaned.get('attributes')
        if not isinstance(base_attrs, dict):
            base_attrs = (
                dict(self.instance.attributes)
                if (self.instance and self.instance.pk and isinstance(self.instance.attributes, dict))
                else {}
            )
        else:
            base_attrs = dict(base_attrs)

        if has_plain_input:
            if raw_storage:
                base_attrs['storage'] = raw_storage
            else:
                base_attrs.pop('storage', None)

            if raw_colour:
                base_attrs['colour'] = raw_colour
                base_attrs.pop('color', None)
            else:
                base_attrs.pop('colour', None)
                base_attrs.pop('color', None)

            if raw_condition:
                base_attrs['condition'] = raw_condition
            else:
                base_attrs.pop('condition', None)

        cleaned['attributes'] = base_attrs
        self.instance.attributes = base_attrs

        if not sku:
            parent_name = getattr(self, '_parent_product_name', '') or (
                self.instance.product.name
                if (self.instance and self.instance.product_id)
                else 'ISRA'
            )
            cleaned['sku'] = generate_unique_variant_sku(
                product_name=parent_name,
                storage=raw_storage or base_attrs.get('storage', ''),
                colour=raw_colour or base_attrs.get('colour', ''),
                exclude_pk=self.instance.pk if self.instance and self.instance.pk else None,
            )
        else:
            cleaned['sku'] = sku
            dup_qs = ProductVariant.objects.filter(sku__iexact=sku)
            if self.instance and self.instance.pk:
                dup_qs = dup_qs.exclude(pk=self.instance.pk)
            if dup_qs.exists():
                self.add_error('sku', f'SKU "{sku}" already exists. Leave SKU blank to auto-generate.')

        if stock_change is None:
            if stock_reason:
                self.add_error('stock_change', 'Enter a stock quantity to apply this note.')
        else:
            if not self.instance or not self.instance.pk:
                if stock_change < 0:
                    self.add_error('stock_change', 'Opening stock for a new variant cannot be negative.')
            else:
                if stock_change == 0:
                    self.add_error('stock_change', 'Enter a positive or negative number (or leave blank).')
                elif stock_change < 0:
                    if not stock_reason:
                        self.add_error(
                            'stock_reason',
                            'Enter a reason when reducing stock (e.g. Damaged / Sold offline).',
                        )
                    inv = Inventory.objects.filter(variant=self.instance).first()
                    on_hand = inv.on_hand_stock if inv else 0
                    reserved = inv.reserved_stock if inv else 0
                    projected = on_hand + stock_change
                    if projected < 0:
                        self.add_error('stock_change', f'Cannot reduce stock below 0 (currently {on_hand}).')
                    elif projected < reserved:
                        self.add_error(
                            'stock_change',
                            f'Cannot reduce below {reserved} unit(s) reserved for open orders.',
                        )

        return cleaned


class ProductVariantInlineFormSet(forms.BaseInlineFormSet):
    """Prevent deleting referenced variants and pass parent Product Name for readable auto-SKUs."""

    def _construct_form(self, i, **kwargs):
        form = super()._construct_form(i, **kwargs)
        form._parent_product_name = (
            getattr(self.instance, 'name', '') or self.data.get('name', '')
        )
        return form

    def clean(self):
        super().clean()
        if not self.can_delete:
            return
        for form in self.forms:
            if not getattr(form, 'cleaned_data', None):
                continue
            if form.cleaned_data.get('DELETE') and form.instance.pk:
                blockers = get_variant_deletion_blockers(form.instance)
                if not blockers['can_delete']:
                    raise DjangoValidationError(blockers['reasons'])


class ProductVariantInline(admin.TabularInline):
    model = ProductVariant
    form = ProductVariantInlineForm
    formset = ProductVariantInlineFormSet
    extra = 1
    verbose_name = 'Product Option / Variant & Stock'
    verbose_name_plural = '2. Variants, Pricing & Stock (No JSON needed — leave SKU blank to auto-generate)'
    fields = (
        'variant_storage',
        'variant_colour',
        'variant_condition',
        'sku',
        'price',
        'compare_at_price',
        'current_stock_display',
        'stock_change',
        'stock_reason',
        'is_active',
        'attributes',
    )
    readonly_fields = ('current_stock_display',)

    @admin.display(description='Current Stock')
    def current_stock_display(self, obj):
        if not obj or not obj.pk:
            return 'New variant'
        summary = get_variant_stock_summary(obj)
        inv = Inventory.objects.filter(variant=obj).first()
        if inv is None or not inv.is_configured:
            return format_html('<span style="color:#9a5b13;font-weight:600;">Not initialized</span>')
        avail = summary['available_stock']
        if avail <= 0:
            return format_html(
                '<span style="color:#a94442;font-weight:600;">Out ({} total / {} res)</span>',
                inv.on_hand_stock,
                inv.reserved_stock,
            )
        color = '#9a5b13' if summary['low_stock'] else '#2d6a4f'
        return format_html(
            '<span style="color:{};font-weight:600;">{} avail ({} total)</span>',
            color,
            avail,
            inv.on_hand_stock,
        )


class ProductImageInline(admin.TabularInline):
    model = ProductImage
    extra = 1
    verbose_name = 'Product Photo'
    verbose_name_plural = '3. Product Photos (Stored in Cloudinary)'
    fields = ('image_preview', 'image', 'is_primary', 'display_order', 'alt_text')
    readonly_fields = ('image_preview',)

    @admin.display(description='Preview')
    def image_preview(self, obj):
        if obj and obj.pk and obj.image:
            return format_html(
                '<img src="{}" alt="{}" style="width:52px;height:52px;object-fit:contain;border:1px solid #d5d0c5;background:#fff;" />',
                obj.image.url,
                obj.alt_text or 'Product image',
            )
        return 'New photo'


class ProductAdminForm(forms.ModelForm):
    slug = forms.SlugField(
        required=False,
        max_length=50,
        label='Web URL Slug (Auto-filled)',
        help_text='Optional — created automatically from Product Name if left blank.',
    )

    class Meta:
        model = Product
        fields = (
            'name',
            'category',
            'brand',
            'description',
            'is_active',
            'slug',
        )
        labels = {
            'name': 'Product Name',
            'category': 'Category (click + to create new)',
            'brand': 'Brand (click + to create new)',
            'description': 'Description & Highlights',
            'is_active': 'Show on Storefront (uncheck to Archive safely)',
        }
        help_texts = {
            'name': 'Example: Nothing Phone 2a or Samsung Galaxy S23',
        }

    def clean(self):
        cleaned = super().clean()
        name = (cleaned.get('name') or '').strip()
        slug = (cleaned.get('slug') or '').strip()
        if name and not slug:
            cleaned['slug'] = generate_unique_slug(
                Product,
                name,
                exclude_pk=self.instance.pk if self.instance and self.instance.pk else None,
            )
        return cleaned


@admin.action(description='Archive selected products (deactivate product & active variants)')
def archive_selected_products(modeladmin, request, queryset):
    result = archive_products(queryset)
    modeladmin.message_user(
        request,
        (
            f'Archived {result["products_archived"]} product(s) and deactivated '
            f'{result["variants_deactivated"]} active variant(s). '
            'Existing inventory quantities, movement history, and order history were preserved.'
        ),
        level=messages.SUCCESS,
    )


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    form = ProductAdminForm
    list_display = (
        'name',
        'brand',
        'category',
        'is_active',
        'active_variants_summary',
        'stock_overview_badge',
        'deletion_status_badge',
    )
    prepopulated_fields = {'slug': ('name',)}
    list_filter = ('category', 'brand', 'is_active')
    search_fields = ('name', 'brand__name', 'variants__sku')
    readonly_fields = ('lifecycle_guidance', 'created_at', 'updated_at')
    fieldsets = (
        (
            '1. Basic Product Information',
            {
                'fields': (
                    'name',
                    'category',
                    'brand',
                    'description',
                    'is_active',
                )
            },
        ),
        (
            'Archival & Deletion Protection',
            {
                'classes': ('collapse',),
                'fields': ('lifecycle_guidance',),
            },
        ),
        (
            'Advanced: Web URL Slug & Timestamps (Auto-filled)',
            {
                'classes': ('collapse',),
                'fields': ('slug', 'created_at', 'updated_at'),
            },
        ),
    )
    actions = [archive_selected_products]
    inlines = [ProductVariantInline, ProductImageInline]
    delete_confirmation_template = (
        'admin/catalogue/product/delete_confirmation.html'
    )
    delete_selected_confirmation_template = (
        'admin/catalogue/product/delete_selected_confirmation.html'
    )

    @admin.display(description='Active Variants')
    def active_variants_summary(self, obj):
        total = obj.variants.count()
        active = obj.variants.filter(is_active=True).count()
        return f'{active} / {total} active'

    @admin.display(description='Total Available Stock')
    def stock_overview_badge(self, obj):
        variants = list(obj.variants.filter(is_active=True).select_related('inventory'))
        if not variants:
            return '—'
        total_avail = sum(get_variant_stock_summary(v)['available_stock'] for v in variants)
        if total_avail <= 0:
            return format_html('<span style="color:#a94442;font-weight:600;">Out of stock</span>')
        return format_html('<span style="color:#2d6a4f;font-weight:600;">{} available</span>', total_avail)

    @admin.display(description='Deletion Policy')
    def deletion_status_badge(self, obj):
        blockers = get_product_deletion_blockers(obj)
        if blockers['can_delete']:
            return format_html(
                '<span style="color:#2d6a4f;font-weight:600;">Deletable (no history)</span>'
            )
        if not obj.is_active:
            return format_html(
                '<span style="color:#686868;font-weight:600;">Archived (protected)</span>'
            )
        return format_html(
            '<span style="color:#8f5714;font-weight:600;">Protected — archive instead</span>'
        )

    @admin.display(description='Archival & Deletion Protection')
    def lifecycle_guidance(self, obj):
        if not obj or not obj.pk:
            return 'Save the product to inspect archival or deletion eligibility.'
        blockers = get_product_deletion_blockers(obj)
        if blockers['can_delete']:
            return (
                'Safe to delete: this product has no inventory movements, customer order history, '
                'or positive stock balances.'
            )
        status_prefix = 'Archived (inactive)' if blockers['is_archived'] else 'Protected'
        return (
            f'{status_prefix}: {blockers["summary_message"]} '
            'Uncheck "Show on Storefront" and save (or choose "Archive selected products" on the product list) '
            'to archive this product and automatically deactivate its variants.'
        )

    def save_related(self, request, form, formsets, change):
        # Record pre-existing variant IDs before save_related creates any new variants cleanly.
        variant_formset = None
        image_formset = None
        existing_variant_pks = set()
        for fs in formsets:
            if fs.model is ProductVariant:
                variant_formset = fs
                existing_variant_pks = {
                    f.instance.pk
                    for f in fs.forms
                    if getattr(f, 'instance', None) and f.instance.pk
                }
            elif fs.model is ProductImage:
                image_formset = fs
                product_name = (form.instance.name or '').strip()
                for img_form in fs.forms:
                    cd = getattr(img_form, 'cleaned_data', None)
                    if cd and not cd.get('DELETE') and (cd.get('image') or img_form.instance.pk):
                        if not (cd.get('alt_text') or '').strip() and product_name:
                            img_form.instance.alt_text = product_name

        super().save_related(request, form, formsets, change)
        product = form.instance

        if variant_formset is not None:
            for v_form in variant_formset.forms:
                cd = getattr(v_form, 'cleaned_data', None)
                if not cd or cd.get('DELETE'):
                    continue
                variant = v_form.instance
                if not variant.pk:
                    continue

                is_new_variant = variant.pk not in existing_variant_pks
                stock_delta = cd.get('stock_change')
                stock_reason = (cd.get('stock_reason') or '').strip()

                try:
                    if stock_delta is not None:
                        if stock_delta > 0:
                            add_stock(
                                variant,
                                stock_delta,
                                user=request.user,
                                reason=stock_reason or (
                                    'Opening stock added when creating product'
                                    if is_new_variant
                                    else 'Stock added from product admin'
                                ),
                            )
                            messages.success(
                                request,
                                f'Stock updated for {variant.sku}: +{stock_delta} unit(s).',
                            )
                        elif stock_delta < 0:
                            adjust_stock(
                                variant,
                                stock_delta,
                                user=request.user,
                                reason=stock_reason,
                            )
                            messages.success(
                                request,
                                f'Stock adjusted for {variant.sku}: {stock_delta:+d} unit(s).',
                            )
                        elif is_new_variant and stock_delta == 0:
                            Inventory.objects.get_or_create(
                                variant=variant,
                                defaults={
                                    'on_hand_stock': 0,
                                    'reserved_stock': 0,
                                    'is_configured': True,
                                },
                            )
                except DjangoValidationError as exc:
                    messages.error(
                        request,
                        f'{variant.sku}: {"; ".join(exc.messages)}',
                    )

        if not product.is_active:
            had_active_variants = product.variants.filter(is_active=True).exists()
            result = archive_product(product)
            if had_active_variants or (change and 'is_active' in form.changed_data):
                self.message_user(
                    request,
                    (
                        f'Product "{product.name}" is archived and '
                        f'{result["deactivated_variants"]} active variant(s) were deactivated. '
                        'Inventory quantities and movement/order history were preserved.'
                    ),
                    level=messages.INFO,
                )

    def get_deleted_objects(self, objs, request):
        deletable_objects, model_count, perms_needed, protected = (
            super().get_deleted_objects(objs, request)
        )
        explained_protected = []
        blocked_any = False

        for obj in objs:
            blockers = get_product_deletion_blockers(obj)
            if not blockers['can_delete']:
                blocked_any = True
                explained_protected.append(
                    f'{obj.name}: {blockers["summary_message"]}'
                )

        if not blocked_any and self.has_delete_permission(request):
            perms_needed.discard(Inventory._meta.verbose_name)
            return deletable_objects, model_count, perms_needed, protected

        return deletable_objects, model_count, perms_needed, explained_protected

    def delete_view(self, request, object_id, extra_context=None):
        obj = self.get_object(request, unquote(object_id))
        if obj is not None:
            blockers = get_product_deletion_blockers(obj)
            if request.method == 'POST':
                if 'archive_instead' in request.POST:
                    if not self.has_change_permission(request, obj):
                        raise PermissionDenied
                    result = archive_product(obj)
                    self.message_user(
                        request,
                        (
                            f'Archived "{obj.name}" and deactivated '
                            f'{result["deactivated_variants"]} active variant(s). '
                            'Inventory quantities and movement/order history were preserved.'
                        ),
                        level=messages.SUCCESS,
                    )
                    change_url = reverse(
                        f'admin:{self.opts.app_label}_{self.opts.model_name}_change',
                        args=[obj.pk],
                    )
                    return HttpResponseRedirect(change_url)

                if not blockers['can_delete']:
                    self.message_user(
                        request,
                        blockers['summary_message'],
                        level=messages.ERROR,
                    )
                    change_url = reverse(
                        f'admin:{self.opts.app_label}_{self.opts.model_name}_change',
                        args=[obj.pk],
                    )
                    return HttpResponseRedirect(change_url)

            extra_context = {
                **(extra_context or {}),
                'deletion_blockers': blockers,
                'can_change_product': self.has_change_permission(request, obj),
            }

        return super().delete_view(request, object_id, extra_context=extra_context)

    def delete_model(self, request, obj):
        delete_product_if_safe(obj)

    def delete_queryset(self, request, queryset):
        blocked_messages = []
        for product in queryset:
            blockers = get_product_deletion_blockers(product)
            if not blockers['can_delete']:
                blocked_messages.append(
                    f'"{product.name}": {blockers["summary_message"]}'
                )
        if blocked_messages:
            self.message_user(
                request,
                (
                    'Permanent deletion blocked. Archive protected products instead: '
                    + ' | '.join(blocked_messages)
                ),
                level=messages.ERROR,
            )
            return

        for product in queryset:
            delete_product_if_safe(product)
