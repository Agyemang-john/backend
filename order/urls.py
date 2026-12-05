from django.urls import path
from . import views
from . import admin_views
from . import returns_views
from . import shared_cart_views

urlpatterns = [
    # ── Returns (customer) ─────────────────────────────────────────────────
    path('returns/', returns_views.CustomerReturnListCreateView.as_view(), name='customer-returns'),
    path('returns/reasons/', returns_views.ReturnReasonsView.as_view(), name='return-reasons'),
    path('returns/<str:reference>/cancel/', returns_views.CustomerReturnCancelView.as_view(), name='customer-return-cancel'),

    # ── Delivery providers (external couriers) ─────────────────────────────
    path('delivery/webhooks/<str:code>/', returns_views.DeliveryWebhookView.as_view(), name='delivery-webhook'),

    # ── Customer tracking ──────────────────────────────────────────────────
    path('tracking/<int:order_id>/', views.OrderTrackingAPIView.as_view(), name='order-tracking'),
    path('<int:order_id>/items/<int:item_id>/cancel/', views.CancelSourcedItemView.as_view(), name='order-item-cancel'),
    path('<int:order_id>/cancel/', views.CustomerCancelOrderView.as_view(), name='order-cancel'),
    path('<int:order_id>/balance/', views.OrderBalanceView.as_view(), name='order-balance'),
    path('<int:order_id>/balance/verify/', views.OrderBalanceVerifyView.as_view(), name='order-balance-verify'),

    # ── Admin tracking management ──────────────────────────────────────────
    path('admin/dashboard/', admin_views.AdminTrackingDashboardView.as_view(), name='admin-tracking-dashboard'),
    path('admin/orders/', admin_views.AdminOrderListView.as_view(), name='admin-order-list'),
    path('admin/orders/<int:order_id>/', admin_views.AdminOrderDetailView.as_view(), name='admin-order-detail'),
    path('admin/orders/<int:order_id>/status/', admin_views.AdminOrderStatusView.as_view(), name='admin-order-status'),
    path('admin/orders/<int:order_id>/broadcast/', admin_views.AdminBroadcastView.as_view(), name='admin-order-broadcast'),
    path('admin/orders/<int:order_id>/shipment/', admin_views.AdminShipmentView.as_view(), name='admin-shipment-list-create'),
    path('admin/orders/<int:order_id>/shipment/<str:shipment_id>/', admin_views.AdminShipmentView.as_view(), name='admin-shipment-update'),
    path('admin/orders/<int:order_id>/shipment/<str:shipment_id>/event/', admin_views.AdminTrackingEventView.as_view(), name='admin-tracking-event'),

    path('add-to-cart/', views.AddToCartView.as_view(), name='add-to-cart'),
    path('remove-cart/', views.RemoveFromCartView.as_view(), name='remove-cart'),
    path('sync-guest-cart/', views.SyncGuestCartView.as_view(), name='sync-cart'),
    path('quantity/', views.CartQuantityView.as_view(), name='quantity'),
    path('cart/', views.CartView.as_view(), name='cart'),
    # Share a cart with friends and family (order/shared_cart.py).
    path('cart/share/', shared_cart_views.ShareCartView.as_view(), name='cart-share'),
    path('cart/shared/<str:token>/', shared_cart_views.SharedCartView.as_view(), name='cart-shared'),
    path('cart/shared/<str:token>/add/', shared_cart_views.AddSharedCartView.as_view(), name='cart-shared-add'),
    path('cart/shared/<str:token>/reply/', shared_cart_views.ReplySharedCartView.as_view(), name='cart-shared-reply'),
    path('info/', views.NavInfo.as_view(), name='info'),
    path('checkout/', views.CheckoutAPIView.as_view(), name='checkout'),
    path('update-delivery/', views.UpdateDeliveryOptionAPIView.as_view(), name='update-delivery'),
    path('summary/', views.CartSummaryAPIView.as_view(), name='summary'),
    path('coupon/', views.CartCouponView.as_view(), name='cart-coupon'),
    path('coupons/offers/', views.CouponOffersView.as_view(), name='coupon-offers'),
    path('coupons/<int:pk>/clip/', views.CouponClipView.as_view(), name='coupon-clip'),
    path('address/default/', views.DefaultAddressAPIView.as_view(), name='default-address'),
    path('receipt/<int:order_id>/', views.OrderReceiptAPIView.as_view(), name='order-receipt'),
]