from django.urls import path
from .variant_gallery import VariantGalleryUploadView
from .views import (
    VendorAccountAPIView,
    OrderSourcingAPIView,
    SourcedItemsAPIView,
    VendorDeletionRequestView,
    VendorStatusAPIView,
    VendorSignupAPIView,
    VendorDetailView,
    VendorProductsView,
    VendorReviewsView,
    VendorOrderDetailView,
    UpdateOrderStatusAPIView,
    BulkOrderStatusAPIView,
    ProductRelatedDataAPIView,
    ProductListCreateView,
    ProductCreateView,
    ProductDetailView,
    VendorPaymentMethodAPIView,  # Updated to APIView
    OpeningHourAPIView,
    AboutManagementAPIView,
    VendorProductReviewsAPIView,
    VendorOrderListAPIView,
    # VendorOrderStatusUpdateAPIView,
    SalesSummaryView,
    SalesTrendView,
    TopProductsView,
    OrderStatusView,
    EngagementView,
    DeliveryPerformanceView,
    LocationAutocompleteView,
    BankValidationView,
    PayoutListView,
    ProductAnalyticsDetailView,
    CheckCustomerAuth,
    ShipmentAPIView,
    TrackingEventAddAPIView,
    MarkVendorViewedAPIView,
    StoreViewAnalyticsView,
    VendorHeartbeatAPIView,
    VendorActivityLogAPIView,
    VendorShopStatusToggleAPIView,
    VendorNotificationPrefsView,
)

from vendor.bulk_upload_views import (
    BulkProductUploadAPIView,
    BulkProductDirectAPIView,
    BulkUploadTemplatAPIView,
    BulkUploadMetaAPIView,
    BulkUploadJobStatusAPIView,
)
from vendor.coupon_views import SellerCouponDetailView, SellerCouponListView
from vendor.flash_sale_views import (
    SellerFlashSaleDetailView, SellerFlashSaleListView, SellerFlashSaleProductsView,
)
from vendor.operations_views import (
    ActionCenterView,
    PlanSummaryView,
    OperationsSettingsView,
    BalanceView,
    LedgerView,
    StatementExportView,
    OrdersExportView,
    VendorReturnListView,
    VendorReturnActionView,
    SellerReviewListView,
    ReviewReplyView,
    ReviewReportView,
)
from vendor.team_views import (
    TeamListView,
    TeamInvitationCreateView,
    TeamInvitationDetailView,
    TeamInvitationLookupView,
    TeamInvitationAcceptView,
    TeamMemberDetailView,
    TeamMemberActivityView,
)


urlpatterns = [
    # Vendor Routes
    path('location/autocomplete/', LocationAutocompleteView.as_view(), name='location-autocomplete'),
    path('check/', CheckCustomerAuth.as_view(), name='check-auth'),
    path('my-status/', VendorStatusAPIView.as_view(), name='vendor-my-status'),
    path('register/', VendorSignupAPIView.as_view(), name='vendor-register'),

    # Store team (owner / admin / staff). lookup/ and accept/ come before
    # <int:invitation_id>/ only for readability; the int converter can't match them.
    path('team/', TeamListView.as_view(), name='vendor-team'),
    path('team/invitations/', TeamInvitationCreateView.as_view(), name='vendor-team-invite'),
    path('team/invitations/lookup/', TeamInvitationLookupView.as_view(), name='vendor-team-invite-lookup'),
    path('team/invitations/accept/', TeamInvitationAcceptView.as_view(), name='vendor-team-invite-accept'),
    path('team/invitations/<int:invitation_id>/', TeamInvitationDetailView.as_view(), name='vendor-team-invite-detail'),
    path('team/invitations/<int:invitation_id>/resend/', TeamInvitationDetailView.as_view(), name='vendor-team-invite-resend'),
    path('team/members/<int:member_id>/', TeamMemberDetailView.as_view(), name='vendor-team-member'),
    path('team/members/<int:member_id>/activity/', TeamMemberActivityView.as_view(), name='vendor-team-member-activity'),

    # Day-to-day operations (vendor/operations_views.py)
    path('action-center/', ActionCenterView.as_view(), name='vendor-action-center'),
    path('plan/', PlanSummaryView.as_view(), name='vendor-plan'),
    path('variants/<int:variant_id>/images/', VariantGalleryUploadView.as_view(), name='vendor-variant-images'),
    path('operations-settings/', OperationsSettingsView.as_view(), name='vendor-operations-settings'),
    path('finance/balance/', BalanceView.as_view(), name='vendor-finance-balance'),
    path('finance/ledger/', LedgerView.as_view(), name='vendor-finance-ledger'),
    path('finance/statement.csv', StatementExportView.as_view(), name='vendor-finance-statement'),
    path('orders/export.csv', OrdersExportView.as_view(), name='vendor-orders-export'),
    path('returns/', VendorReturnListView.as_view(), name='vendor-returns'),
    path('returns/<str:reference>/<str:action>/', VendorReturnActionView.as_view(), name='vendor-return-action'),
    path('reviews/manage/', SellerReviewListView.as_view(), name='vendor-reviews-manage'),
    path('reviews/<int:pk>/reply/', ReviewReplyView.as_view(), name='vendor-review-reply'),
    path('reviews/<int:pk>/report/', ReviewReportView.as_view(), name='vendor-review-report'),

    # Flash sales on the store's own products (vendor/flash_sale_views.py)
    path('flash-sales/', SellerFlashSaleListView.as_view(), name='vendor-flash-sales'),
    path('flash-sales/products/', SellerFlashSaleProductsView.as_view(), name='vendor-flash-sale-products'),
    path('flash-sales/<int:pk>/', SellerFlashSaleDetailView.as_view(), name='vendor-flash-sale-detail'),
    # Coupon codes for the store's own products (vendor/coupon_views.py)
    path('coupons/', SellerCouponListView.as_view(), name='vendor-coupons'),
    path('coupons/<int:pk>/', SellerCouponDetailView.as_view(), name='vendor-coupon-detail'),
    path('product-related-data/', ProductRelatedDataAPIView.as_view(), name='product-related-data'),

    # Product Routes
    path('products/', ProductListCreateView.as_view(), name='product-list-create'),
    path('products/create/', ProductCreateView.as_view(), name='product-create'),
    path('products/<int:pk>/', ProductDetailView.as_view(), name='product-detail'),
    # Payment Method Route
    path('payment-method/', VendorPaymentMethodAPIView.as_view(), name='vendor-payment-method'),
    path('validate-bank/', BankValidationView.as_view(), name='validate-bank'),
    path('payouts/', PayoutListView.as_view(), name='payout-list'),

    # Opening Hours Route
    path('opening-hours/', OpeningHourAPIView.as_view(), name='opening-hours-list'),
    path('opening-hours/<int:pk>/', OpeningHourAPIView.as_view(), name='opening-hours-detail'),

    # About Route
    path('about/management/', AboutManagementAPIView.as_view(), name='about-detail'),
    # Vendor account (business details + documents)
    path('account/', VendorAccountAPIView.as_view(), name='vendor-account'),
    path('deletion-request/', VendorDeletionRequestView.as_view(), name='vendor-deletion-request'),

    path("reviews/", VendorProductReviewsAPIView.as_view(), name="vendor-reviews"),
    path("reviews/<int:pk>/", VendorProductReviewsAPIView.as_view(), name="vendor-review-update"),

    path('orders/', VendorOrderListAPIView.as_view(), name='vendor-order-list'),
    path('orders/<int:id>/detail/', VendorOrderDetailView.as_view(), name='vendor-order-detail'),
    path('orders/bulk-status/', BulkOrderStatusAPIView.as_view(), name='vendor-order-bulk-status'),
    path('orders/<int:id>/status/', UpdateOrderStatusAPIView.as_view(), name='vendor-order-status-update'),
    path('orders/<int:id>/shipment/', ShipmentAPIView.as_view(), name='vendor-shipment-list-create'),
    path('orders/<int:id>/sourcing/', OrderSourcingAPIView.as_view(), name='vendor-order-sourcing'),
    path('sourced-items/', SourcedItemsAPIView.as_view(), name='vendor-sourced-items'),
    path('orders/<int:id>/shipment/<str:shipment_id>/', ShipmentAPIView.as_view(), name='vendor-shipment-update'),
    path('orders/<int:id>/shipment/<str:shipment_id>/event/', TrackingEventAddAPIView.as_view(), name='vendor-tracking-event'),

    # Ananlitics Views
    path('sales-summary/', SalesSummaryView.as_view(), name='sales-summary'),
    path('sales-trend/', SalesTrendView.as_view(), name='sales-trend'),
    path('top-products/', TopProductsView.as_view(), name='top-products'),
    path('order-status/', OrderStatusView.as_view(), name='order-status'),
    path('engagement/', EngagementView.as_view(), name='engagement'),
    path('store-views/', StoreViewAnalyticsView.as_view(), name='store-view-analytics'),
    path('delivery-performance/', DeliveryPerformanceView.as_view(), name='delivery-performance'),

    # Shop on/off toggle (seller-controlled)
    path('shop/status/', VendorShopStatusToggleAPIView.as_view(), name='vendor-shop-status'),

    # Notification preferences
    path('notification-preferences/', VendorNotificationPrefsView.as_view(), name='vendor-notification-prefs'),

    # Activity tracking
    path('activity/heartbeat/', VendorHeartbeatAPIView.as_view(), name='vendor-heartbeat'),
    path('activity/log/', VendorActivityLogAPIView.as_view(), name='vendor-activity-log'),

    path('seller-detail/mark-viewed/', MarkVendorViewedAPIView.as_view(), name='vendor-mark-viewed'),
    path('seller-detail/<slug:slug>/', VendorDetailView.as_view(), name='vendor-detail'),
    path('seller-detail/<slug:slug>/products/', VendorProductsView.as_view(), name='vendor-products'),
    path('seller-detail/<slug:slug>/reviews/', VendorReviewsView.as_view(), name='vendor-reviews'),

    path('products/<int:pk>/analytics/', ProductAnalyticsDetailView.as_view(), name='product-analytics-detail'),

    path(
        "products/bulk-upload/",
        BulkProductUploadAPIView.as_view(),
        name="bulk-product-upload",
    ),
    path(
        "products/bulk-upload/direct/",
        BulkProductDirectAPIView.as_view(),
        name="bulk-product-direct",
    ),
    path(
        "products/bulk-upload/template/",
        BulkUploadTemplatAPIView.as_view(),
        name="bulk-upload-template",
    ),
    path(
        "products/bulk-upload/meta/",
        BulkUploadMetaAPIView.as_view(),
        name="bulk-upload-meta",
    ),
    path(
        "products/bulk-upload/job/<uuid:job_id>/",
        BulkUploadJobStatusAPIView.as_view(),
        name="bulk-upload-job-status",
    ),
]

# Note: Removed router.urls since payment-method now uses APIView