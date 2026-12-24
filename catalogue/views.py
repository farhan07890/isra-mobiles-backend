from django.db.models import Prefetch
from rest_framework import generics
from .models import Product, ProductVariant
from .serializers import ProductSerializer


def get_active_products_queryset():
    active_variants = Prefetch(
        'variants',
        queryset=(
            ProductVariant.objects
            .filter(is_active=True)
            .select_related('inventory')
        ),
    )
    return (
        Product.objects
        .filter(is_active=True)
        .select_related('category', 'brand')
        .prefetch_related(active_variants, 'images')
    )


class ProductListAPIView(generics.ListAPIView):
    serializer_class = ProductSerializer

    def get_queryset(self):
        return get_active_products_queryset()


class ProductDetailAPIView(generics.RetrieveAPIView):
    serializer_class = ProductSerializer
    lookup_field = 'slug'

    def get_queryset(self):
        return get_active_products_queryset()