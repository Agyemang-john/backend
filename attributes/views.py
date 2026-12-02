from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from product.models import Product, Sub_Category
from vendor.access import Capability, get_current_vendor, require_capability

from . import compare, services
from .models import AttributeDefinition


class SubCategoryAttributesView(APIView):
    """The attributes that apply to a sub-category (for the seller form and filters)."""
    permission_classes = [AllowAny]

    def get(self, request, pk):
        sub = get_object_or_404(Sub_Category.objects.only('pk', 'category_id'), pk=pk)
        return Response({'results': [services.definition_json(d) for d in services.definitions_for(sub)]})


class SellerProductAttributesView(APIView):
    """GET the form (definitions + current values) · PUT {values: {slug: value}}."""
    permission_classes = [IsAuthenticated, require_capability(Capability.MANAGE_CATALOG)]

    def _product(self, request, pk):
        vendor = get_current_vendor(request.user)
        return get_object_or_404(Product.objects.select_related('sub_category'), pk=pk, vendor=vendor)

    def _payload(self, product):
        defs = services.definitions_for(product.sub_category)
        return {
            'definitions': [services.definition_json(d) for d in defs],
            'values': services.values_for_edit(product),
            'missing_required': services.missing_required(product, defs),
        }

    def get(self, request, pk):
        return Response(self._payload(self._product(request, pk)))

    def put(self, request, pk):
        product = self._product(request, pk)
        values = request.data.get('values')
        if not isinstance(values, dict):
            return Response({'detail': 'Send {"values": {...}}.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            services.save_values(product, values)
        except services.AttributeValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self._payload(product))


class CompareView(APIView):
    """?ids=1,2,3 → side-by-side table for up to four published products (attributes/compare.py)."""
    permission_classes = [AllowAny]

    def get(self, request):
        ids = compare.parse_ids(request.query_params.get('ids'))
        return Response(compare.compare_table(ids, request))


class SimilarCompareView(APIView):
    """The product page's "Compare with similar items": this product plus up to four close substitutes."""
    permission_classes = [AllowAny]

    def get(self, request, pk):
        product = get_object_or_404(Product.published.select_related('sub_category'), pk=pk)
        return Response(compare.similar_table(product, request))
