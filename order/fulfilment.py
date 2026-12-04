"""
order/fulfilment.py
Shipment and order-status rules shared by every path that moves a parcel:
the seller dashboard, Negromart's delivery team (admin), and courier webhooks.

Keeping them here means "delivered" always has the same consequences
(order status, line dates, seller earnings), whoever reports it.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import DateTimeField, ExpressionWrapper, F
from django.utils import timezone

from .models import Order, OrderProduct, Shipment, TrackingEvent

logger = logging.getLogger(__name__)

# Tracking event → shipment status.
EVENT_TO_SHIPMENT_STATUS = {
    'in_transit': 'in_transit',
    'out_for_delivery': 'out_for_delivery',
    'delivered': 'delivered',
    'failed_attempt': 'failed',
    'returned_to_sender': 'returned',
}

# Order lines a seller still has to dispatch.
AWAITING_DISPATCH_ORDER_STATUSES = ('pending', 'processing')


# ── Seller status changes ─────────────────────────────────────────────────────

# A store's part of an order only moves forward. Going back (delivered →
# pending) would reopen work the shopper was told is done, and a cancelled part
# already had its stock returned and refund queued, so it stays cancelled.
SELLER_STATUS_RANK = {'pending': 0, 'processing': 1, 'shipped': 2, 'partially_delivered': 3, 'delivered': 3}

SELLER_CANCEL_REASONS = {
    'out_of_stock': 'Out of stock',
    'cannot_deliver': "Can't deliver to this address",
    'pricing_error': 'Price or listing error',
    'customer_asked': 'Customer asked to cancel',
    'other': 'Other',
}


class SellerStatusError(Exception):
    pass


def seller_status(order, vendor):
    """Where this store's part of the order stands, from its own lines."""
    statuses = set(order.order_products.filter(product__vendor=vendor).values_list('status', flat=True))
    if not statuses or statuses == {'canceled'}:
        return 'canceled'
    statuses.discard('canceled')
    return max(statuses, key=lambda s: SELLER_STATUS_RANK.get(s, 0))


def check_seller_transition(current, new):
    """Raise SellerStatusError unless a store may move its part from `current` to `new`."""
    if current == new:
        return
    if current == 'canceled':
        raise SellerStatusError("This order was cancelled; it can't be reopened.")
    if new == 'canceled':
        if SELLER_STATUS_RANK[current] >= SELLER_STATUS_RANK['delivered']:
            raise SellerStatusError("A delivered order can't be cancelled. The customer can ask for a return instead.")
        return
    if SELLER_STATUS_RANK[new] < SELLER_STATUS_RANK[current]:
        raise SellerStatusError(f"An order can't go back from {current} to {new}.")


def seller_cancel_lines(order, vendor, reason):
    """
    Cancel this store's open lines: put the stock back and, for prepaid orders,
    queue each refund (paid by Negromart staff, admin → Refunds), the same way a
    buyer's or a fraud cancellation does. Returns the lines cancelled.
    """
    from .models import Refund
    from .payment_split import refund_for
    from .sourcing import _restock

    cancelled = []
    with transaction.atomic():
        lines = (order.order_products.select_for_update(of=('self',))
                 .filter(product__vendor=vendor).exclude(status__in=('canceled', 'delivered')))
        for line in lines:
            line.status = 'canceled'
            line.refund_reason = f'Cancelled by the seller: {reason}'[:200]
            line.canceled_by = 'seller'
            line.canceled_at = timezone.now()
            line.save(update_fields=['status', 'refund_reason', 'canceled_by', 'canceled_at', 'date_updated'])
            _restock(line)
            amount = refund_for(line)       # what was paid online for it (order/payment_split.py)
            if amount > 0:
                Refund.objects.create(order_product=line, amount=float(amount), reason=line.refund_reason)
            cancelled.append(line)
    return cancelled


# ── Order status ──────────────────────────────────────────────────────────────

def recompute_order_status(order):
    """
    Derive Order.status from its shipments.

    - No shipments                 → unchanged
    - All vendors' shipments delivered → 'delivered'
    - Some delivered               → 'partially_delivered'
    - Any in transit / labelled    → 'shipped'
    - Otherwise                    → 'processing'
    Canceled orders are left alone.
    """
    if order.status == 'canceled':
        return

    shipments = list(order.shipments.all())
    if not shipments:
        return

    statuses = [s.status for s in shipments]
    total_vendors = order.vendors.count()

    if all(s == 'delivered' for s in statuses) and len(statuses) == total_vendors:
        new_status = 'delivered'
    elif any(s == 'delivered' for s in statuses):
        new_status = 'partially_delivered'
    elif any(s in ('out_for_delivery', 'in_transit', 'label_created') for s in statuses):
        new_status = 'shipped'
    else:
        new_status = 'processing'

    if order.status != new_status:
        order.status = new_status
        order.save(update_fields=['status'])


def status_from_lines(order):
    """Whole-order status from its lines (several stores, or a buyer cancelling one item)."""
    statuses = set(order.order_products.values_list('status', flat=True))
    if not statuses or statuses == {'canceled'}:
        return 'canceled'
    statuses.discard('canceled')
    if statuses == {'delivered'}:
        return 'delivered'
    if 'delivered' in statuses:
        return 'partially_delivered'
    if 'shipped' in statuses:
        return 'shipped'
    if 'processing' in statuses:
        return 'processing'
    return 'pending'


# ── Delivery ──────────────────────────────────────────────────────────────────

def on_shipment_delivered(shipment):
    """
    Everything that follows a delivery. Safe to call more than once.
    Line dates are stamped, and the seller's earnings are posted to the
    ledger (which also starts the return-window/payout hold clock).
    """
    now = timezone.now()
    if not shipment.delivered_at:
        Shipment.objects.filter(pk=shipment.pk, delivered_at__isnull=True).update(delivered_at=now)
        shipment.delivered_at = now

    shipment.items.exclude(status='canceled').filter(delivered_date__isnull=True).update(
        status='delivered', delivered_date=shipment.delivered_at,
    )

    from payments.ledger import post_shipment_earnings
    # After commit, so a rollback of the caller never leaves money behind.
    transaction.on_commit(lambda: post_shipment_earnings(shipment.pk))


def record_tracking_event(shipment, *, status, description, event_date,
                          location='', city='', country='', shipment_status=None, courier=False):
    """
    Store a tracking event and apply its consequences. Returns the event.

    `shipment_status` overrides the status derived from the event (a courier
    ending the shipment). `courier=True` is for reports from an external
    courier, which can arrive late and out of order: the event is always kept
    on the timeline, but it only moves the shipment if it is the newest one
    and the shipment hasn't already finished. Otherwise a retried "in transit"
    landing after "delivered" would undo the delivery.
    """
    event = TrackingEvent.objects.create(
        shipment=shipment, status=status, description=description,
        location=location, city=city, country=country, event_date=event_date,
    )

    new_status = shipment_status or EVENT_TO_SHIPMENT_STATUS.get(status)
    if new_status and courier and (
        shipment.status in TERMINAL_SHIPMENT_STATUSES
        or shipment.tracking_events.filter(event_date__gt=event_date).exclude(pk=event.pk).exists()
    ):
        new_status = None

    if new_status and shipment.status != new_status:
        shipment.status = new_status
        shipment.save(update_fields=['status', 'updated_at'])

    if new_status == 'delivered':
        on_shipment_delivered(shipment)

    if new_status in ('delivered', 'returned', 'failed', 'canceled'):
        recompute_order_status(shipment.order)
    return event


def apply_courier_updates(provider_code, updates):
    """
    Apply TrackingUpdates from an external courier, whether its webhook pushed
    them or order.tasks.sync_courier_tracking polled for them. Returns how
    many were applied; duplicates and unknown shipments are skipped.
    """
    from .models import DeliveryWebhookEvent

    applied = 0
    touched_orders = set()
    for update in updates:
        base = Shipment.objects.select_related('order', 'vendor').filter(provider=provider_code)
        shipment = (base.filter(shipment_id=update.shipment_lookup).first()
                    or base.filter(external_reference=update.shipment_lookup).first())
        if shipment is None:
            logger.warning("courier update: unknown shipment %s from %s", update.shipment_lookup, provider_code)
            continue
        status_before = shipment.status
        with transaction.atomic():
            # Claimed in the same transaction as the event they guard, so a
            # failure part-way leaves the notification unclaimed for the retry.
            # event_id stops a retried webhook; state_key stops a milestone that
            # polling already caught up on from being applied again by a late
            # webhook (or the other way round).
            duplicate = False
            for key in filter(None, (update.event_id, update.state_key)):
                _, first_time = DeliveryWebhookEvent.objects.get_or_create(provider=provider_code, event_id=key)
                duplicate = duplicate or not first_time
            if duplicate:
                continue
            event = record_tracking_event(
                shipment, status=update.status, description=update.description,
                event_date=update.event_date, location=update.location, city=update.city,
                country=update.country, shipment_status=update.shipment_status or None, courier=True,
            )
        notify_tracking_event(shipment, event)
        if update.shipment_status and shipment.status == update.shipment_status != status_before:
            notify_seller_delivery_problem(shipment, event)
        touched_orders.add(shipment.order_id)
        applied += 1
    for order_id in touched_orders:
        broadcast_tracking(order_id)
    return applied


# ── Ship-by deadlines ─────────────────────────────────────────────────────────
# A seller has `vendor.handling_days` from the order date to hand the parcel
# over, plus the longest sourcing time of its lines when it first has to get
# the item (order/sourcing.py). Derived, not stored: it stays correct if the
# seller changes the setting, and it costs no write on the order-creation path.

def _sourcing_days(order, vendor):
    cache = getattr(order, '_prefetched_objects_cache', {})
    if 'order_products' in cache:
        return max((op.sourcing_max_days for op in cache['order_products']
                    if op.product_id and op.product and op.product.vendor_id == vendor.pk), default=0)
    from django.db.models import Max
    return (OrderProduct.objects.filter(order=order, product__vendor=vendor)
            .aggregate(m=Max('sourcing_max_days'))['m'] or 0)


def ship_by_for(order, vendor):
    return order.date_created + timedelta(days=vendor.handling_days + _sourcing_days(order, vendor))


def awaiting_dispatch_orders(vendor):
    """Paid orders containing this store's items with no shipment yet."""
    return (
        Order.objects
        .filter(vendors=vendor, is_ordered=True, status__in=AWAITING_DISPATCH_ORDER_STATUSES)
        .exclude(shipments__vendor=vendor)
        .distinct()
    )


def late_orders(vendor, now=None):
    cutoff = (now or timezone.now()) - timedelta(days=vendor.handling_days)
    # Orders whose sourced lines still have time left are not late yet.
    sourcing_in_time = (
        OrderProduct.objects
        .filter(product__vendor=vendor, sourcing_max_days__gt=0)
        .annotate(due=ExpressionWrapper(F('date_created') + F('sourcing_max_days') * timedelta(days=1),
                                       output_field=DateTimeField()))
        .filter(due__gte=cutoff)
        .values('order_id')
    )
    return awaiting_dispatch_orders(vendor).filter(date_created__lt=cutoff).exclude(pk__in=sourcing_in_time)


def vendor_lines(order, vendor):
    return OrderProduct.objects.filter(order=order, product__vendor=vendor)


# ── Booking, cancelling and live updates ──────────────────────────────────────
# One path for every caller (seller dashboard, admin, webhooks), so a courier
# integration is exercised the same way whoever triggers it. Before this the
# admin "create shipment" never called the provider at all, and cancelling an
# order left the parcel booked with the courier.

TERMINAL_SHIPMENT_STATUSES = ('delivered', 'canceled', 'returned')


def book_shipment(order, vendor, items, provider, **fields):
    """
    Create a shipment for `vendor`'s `items` and hand it to `provider`.
    Raises DeliveryProviderError (with nothing saved) if the provider refuses.
    """
    from .delivery import DeliveryProviderError

    fields.setdefault('fulfilled_by', provider.fulfilled_by)
    # One shipment per store per order (unique_together), so a delivery the
    # courier cancelled is cleared out before booking its replacement. It
    # carries no money: earnings are only posted on delivery.
    Shipment.objects.filter(order=order, vendor=vendor, status='canceled',
                            ledger_posted_at__isnull=True).delete()
    shipment = Shipment.objects.create(order=order, vendor=vendor, provider=provider.code, **fields)
    shipment.items.set(items)
    try:
        booking = provider.book(shipment)
    except DeliveryProviderError:
        shipment.delete()
        raise
    except Exception as exc:
        # A provider bug or network library error must not leave a shipment
        # that looks booked but that no courier knows about.
        shipment.delete()
        logger.exception("delivery: %s failed to book shipment for order %s", provider.code, order.pk)
        raise DeliveryProviderError(f"{provider.name} could not book this delivery.") from exc

    shipment.tracking_number = shipment.tracking_number or booking.tracking_number
    shipment.tracking_url = shipment.tracking_url or booking.tracking_url
    shipment.carrier = shipment.carrier or booking.carrier_name or provider.name
    shipment.external_reference = booking.external_reference
    shipment.label_url = booking.label_url
    shipment.provider_data = booking.raw
    shipment.save(update_fields=['tracking_number', 'tracking_url', 'carrier', 'external_reference',
                                 'label_url', 'provider_data', 'updated_at'])
    return shipment


def cancel_shipment(shipment):
    """
    Cancel with the courier first, then locally. Raises DeliveryProviderError
    if the courier refuses (e.g. already out for delivery) and changes nothing.
    """
    from .delivery import get_provider

    if shipment.status in TERMINAL_SHIPMENT_STATUSES:
        return shipment
    get_provider(shipment.provider).cancel(shipment)
    shipment.status = 'canceled'
    shipment.save(update_fields=['status', 'updated_at'])
    return shipment


def cancel_open_shipments(order, vendor=None):
    """
    Cancel every shipment of `order` that is still moving, or only `vendor`'s
    when a store cancels its part of a shared order. Stops at the first refusal.
    """
    shipments = order.shipments.exclude(status__in=TERMINAL_SHIPMENT_STATUSES)
    if vendor is not None:
        shipments = shipments.filter(vendor=vendor)
    for shipment in shipments:
        cancel_shipment(shipment)


def broadcast_tracking(order_id):
    """Push the latest tracking snapshot to the customer's WebSocket group."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        from .serializers import OrderTrackingSerializer

        channel_layer = get_channel_layer()
        if not channel_layer:
            return
        order = Order.objects.prefetch_related(
            'vendors',
            'shipments__tracking_events',
            'shipments__items__product',
            'shipments__vendor',
        ).get(id=order_id)
        async_to_sync(channel_layer.group_send)(
            f'order_tracking_{order_id}',
            {'type': 'tracking_update', 'data': OrderTrackingSerializer(order).data},
        )
    except Exception as exc:
        logger.warning("Broadcast tracking failed for order %s: %s", order_id, exc)


def notify_seller_delivery_problem(shipment, event):
    """The courier ended a shipment; the seller has to act (rebook or resolve)."""
    vendor = shipment.vendor
    if not vendor or not vendor.user_id:
        return
    from notification.utils import send_notification
    order = shipment.order
    next_step = ("You can book the delivery again from the order page." if shipment.status == 'canceled'
                 else "Negromart support will follow up on this parcel.")
    send_notification(
        recipient=vendor.user, verb="vendor_delivery_problem", target=order,
        data={
            "order_number": order.order_number,
            "message": f"{shipment.carrier or 'The courier'}: {event.description} "
                       f"(order #{order.order_number}). {next_step}",
            "url": f"/orders/{order.id}/detail/",
        },
    )


def notify_tracking_event(shipment, event):
    """Tell the buyer about a tracking event, whoever reported it."""
    order = shipment.order
    if not order.user:
        return
    from notification.utils import send_notification
    send_notification(
        recipient=order.user,
        verb="customer_order_delivered" if event.status == "delivered" else "customer_tracking_update",
        target=order,
        data={
            "order_number": order.order_number,
            "vendor_name": shipment.vendor.name if shipment.vendor else "",
            "event_status": event.get_status_display(),
            "description": event.description,
            "location": ", ".join(filter(None, [event.city, event.country])),
            "message": event.description,
            "url": f"/dashboard/order-history/{order.id}/",
        },
    )
