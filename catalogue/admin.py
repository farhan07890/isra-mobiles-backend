from django import forms
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html
from inventory.models import Inventory
from .models import Brand, Category, Product, ProductImage, ProductVariant
from .services import (
    archive_product,
    archive_products,
    delete_product_if_safe,
    get_product_deletion_blockers,
    get_variant_deletion_blockers,
)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'parent', 'is_active')
    prepopulated_fields = {'slug': ('name',)}
    list_filter = ('is_active',)


@admin.register(Brand)
class BrandAdmin(admin.ModelAdmin):
    list_display = ('name', 'is_active')
    prepopulated_fields = {'slug': ('name',)}


class ProductVariantInlineFormSet(forms.BaseInlineFormSet):
    """Prevent deleting variants that are referenced by orders, movements, or stock."""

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
    formset = ProductVariantInlineFormSet
    extra = 1


class ProductImageInline(admin.TabularInline):
    model = ProductImage
    extra = 1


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
    list_display = (
        'name',
        'brand',
        'category',
        'is_active',
        'active_variants_summary',
        'deletion_status_badge',
    )
    prepopulated_fields = {'slug': ('name',)}
    list_filter = ('category', 'brand', 'is_active')
    search_fields = ('name', 'brand__name', 'variants__sku')
    readonly_fields = ('lifecycle_guidance', 'created_at', 'updated_at')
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
            'Uncheck "Is active" and save (or choose "Archive selected products" on the product list) '
            'to archive this product and automatically deactivate its variants.'
        )

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        product = form.instance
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
