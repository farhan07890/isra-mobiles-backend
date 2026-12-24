from rest_framework import serializers
from inventory.services import get_variant_stock_summary
from .models import Category, Brand, Product, ProductVariant, ProductImage


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ['id', 'name', 'slug', 'description']


class BrandSerializer(serializers.ModelSerializer):
    class Meta:
        model = Brand
        fields = ['id', 'name', 'slug', 'logo_url']


class ActiveProductVariantListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        iterable = data.all() if hasattr(data, 'all') else data
        active_variants = [
            variant for variant in iterable if variant.is_active
        ]
        return super().to_representation(active_variants)


class ProductVariantSerializer(serializers.ModelSerializer):
    stock_status = serializers.SerializerMethodField()
    in_stock = serializers.SerializerMethodField()
    low_stock = serializers.SerializerMethodField()
    available_stock = serializers.SerializerMethodField()

    class Meta:
        model = ProductVariant
        list_serializer_class = ActiveProductVariantListSerializer
        fields = [
            'id',
            'sku',
            'attributes',
            'price',
            'compare_at_price',
            'stock_status',
            'in_stock',
            'low_stock',
            'available_stock',
        ]

    def _stock_summary(self, obj):
        cache_attr = '_cached_stock_summary'
        summary = getattr(obj, cache_attr, None)
        if summary is None:
            summary = get_variant_stock_summary(obj)
            setattr(obj, cache_attr, summary)
        return summary

    def get_stock_status(self, obj):
        return self._stock_summary(obj)['stock_status']

    def get_in_stock(self, obj):
        return self._stock_summary(obj)['in_stock']

    def get_low_stock(self, obj):
        return self._stock_summary(obj)['low_stock']

    def get_available_stock(self, obj):
        return self._stock_summary(obj)['available_stock']


class ProductImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductImage
        fields = [
            'id',
            'image',
            'alt_text',
            'is_primary',
            'display_order'
        ]



class ProductSerializer(serializers.ModelSerializer):
    category = CategorySerializer(read_only=True)
    brand = BrandSerializer(read_only=True)
    variants = ProductVariantSerializer(many=True, read_only=True)
    images = ProductImageSerializer(many=True, read_only=True)

    class Meta:
        model = Product
        fields = [
            'id',
            'name',
            'slug',
            'category',
            'brand',
            'description',
            'variants',
            'images',
            'created_at'
        ]

