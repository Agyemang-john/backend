"""
Customer cancellations (Walmart-style): the shopper can cancel any item until
the store ships it.

An item can be cancelled while
  - its line is still `pending` or `processing` (the seller hasn't marked it shipped), and
  - no parcel holding it has been handed to the courier. A parcel that is only
    booked (`pending` / `label_created`) is cancelled with the courier first; if
    the courier refuses (already collected) nothing changes.
Imported / made-to-order items keep their own rule (order/sourcing.py): free
until the seller orders them abroad, after that only once they are late.

Cancelling puts the stock back, queues the refund for card / MoMo orders (paid
by Negromart staff, admin → Refunds; delivery and packaging fees too when the
whole order is cancelled), updates the order status and tells the shopper and
each store. Customer cancellations don't count against the store's
cancellation rate (OrderProduct.canceled_by).
"""

import logging
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import Order, OrderProduct, Refund
from .payment_split import paid_online, refund_for

logger = logging.getLogger(__name__)

CUSTOMER_CANCEL_REASONS = {
    'mistake': 'Ordered by mistake',
    'changed_mind': 'Changed my mind',
    'better_price': 'Found a better price',
    'too_long': 'Delivery takes too long',
    'wrong_details': 'Wrong address or payment method',
    'other': 'Other',
}

OPEN_STATUSES = ('pending', 'processing')
# Parcel statuses the courier hasn't collected yet: can still be called off.
BOOKED_ONLY = ('pending', 'label_created')
DONE_SHIPMENT = ('canceled',)


class CancelError(Exception):
    pass


def _late_or_unordered(line):
    from .sourcing import cancel_reason
    return cancel_reason(line) is not None


def why_not(line):
    """None when the shopper may cancel `line` now, else a short reason."""
    if line.status == 'canceled':
        return "This item is already cancelled."
    if line.status not in OPEN_STATUSES:
        return "This item has already shipped. You can return it once it arrives."
    shipments = [s for s in line.shipments.all() if s.status not in DONE_SHIPMENT]
    if any(s.status not in BOOKED_ONLY for s in shipments):
        return "This item is already with the courier. You can return it once it arrives."
    if line.sourcing_status and line.sourcing_status != 'awaiting' and not _late_or_unordered(line):
        return "The seller has already ordered this item for you, so it can't be cancelled until it is late."
    return None


def can_cancel(line):
    return why_not(line) is None


def _release_parcels(lines):
    """
    Take the cancelled lines out of their booked parcels. A parcel left with
    nothing to deliver is cancelled with the courier (which may refuse: then
    DeliveryProviderError propagates and the transaction is rolled back).
    """
    from .fulfilment import cancel_shipment
    line_ids = {l.pk for l in lines}
    seen = set()
    for line in lines:
        for shipment in line.shipments.exclude(status__in=DONE_SHIPMENT):
            if shipment.pk in seen:
                continue
            seen.add(shipment.pk)
            remaining = shipment.items.exclude(status='canceled').exclude(pk__in=line_ids)
            if remaining.exists():
                shipment.items.remove(*[l for l in lines if l.pk in line_ids])
            else:
                cancel_shipment(shipment)


def cancel_for_customer(order, user, line_ids=None, reason='', note=''):
    """
    Cancel `line_ids` of `order` (all cancellable lines when None) for its buyer.
    Returns the cancelled lines. Raises CancelError when nothing can be
    cancelled or the reason is missing; DeliveryProviderError if a courier
    refuses to call off a booked parcel.
    """
    from .fulfilment import status_from_lines
    from .sourcing import _restock

    label = CUSTOMER_CANCEL_REASONS.get(reason)
    if not label:
        raise CancelError("Choose why you're cancelling.")
    note = str(note or '').strip()[:120]
    refund_reason = f"Cancelled by the customer: {label}" + (f" ({note})" if note else '')

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.user_id != user.pk:
            raise CancelError("Order not found.")
        lines = list(order.order_products.select_for_update(of=('self',))
                     .select_related('product__vendor').prefetch_related('shipments'))
        if line_ids is not None:
            wanted = {int(i) for i in line_ids}
            chosen = [l for l in lines if l.pk in wanted]
            if len(chosen) != len(wanted):
                raise CancelError("Some of these items aren't in this order.")
            for line in chosen:
                problem = why_not(line)
                if problem:
                    title = line.product.title if line.product else 'An item'
                    raise CancelError(f"{title}: {problem}")
        else:
            chosen = [l for l in lines if can_cancel(l)]
        if not chosen:
            raise CancelError("Nothing in this order can be cancelled any more.")

        _release_parcels(chosen)

        now = timezone.now()
        for line in chosen:
            line.status = 'canceled'
            line.refund_reason = refund_reason[:200]
            line.canceled_by = 'customer'
            line.canceled_at = now
            line.save(update_fields=['status', 'refund_reason', 'canceled_by', 'canceled_at', 'date_updated'])
            _restock(line)
            amount = refund_for(line)       # nothing for pay on delivery; the deposit for part payments
            if amount > 0:
                Refund.objects.create(order_product=line, amount=float(amount), reason=line.refund_reason)

        order.status = status_from_lines(order)
        order.save(update_fields=['status', 'date_updated'])

        # Whole order called off before anything shipped: the delivery and
        # packaging fees go back too (whatever was charged and not yet refunded).
        if paid_online(order) > 0 and order.status == 'canceled':
            refunded = sum(Decimal(str(r.amount)) for r in Refund.objects.filter(order_product__order=order))
            rest = paid_online(order) - refunded
            if rest > Decimal('0.009'):
                Refund.objects.create(order_product=chosen[-1], amount=float(round(rest, 2)),
                                      reason='Delivery and packaging fees (order cancelled by the customer)')

    transaction.on_commit(lambda: _after_cancel(order.pk, [l.pk for l in chosen]))
    return chosen


def _after_cancel(order_id, line_ids):
    """Tell the shopper, each store and the live tracking page."""
    from notification.utils import send_notification

    order = Order.objects.get(pk=order_id)
    lines = list(OrderProduct.objects.filter(pk__in=line_ids).select_related('product__vendor', 'order'))
    refund = sum(Decimal(str(r.amount)) for r in Refund.objects.filter(order_product_id__in=line_ids))
    if order.status == 'canceled':
        refund = sum(Decimal(str(r.amount)) for r in Refund.objects.filter(order_product__order=order))
    prepaid = refund > 0
    whole = order.status == 'canceled'
    what = f"Order #{order.order_number}" if whole else (
        f"{len(lines)} item{'s' if len(lines) != 1 else ''} from order #{order.order_number}")

    try:
        if order.user:
            send_notification(
                recipient=order.user, verb='customer_order_cancelled', target=order,
                data={
                    'order_number': order.order_number,
                    'message': f"{what} {'was' if whole or len(lines) == 1 else 'were'} cancelled."
                               + (f" Your refund of GHS {refund:,.2f} is on its way." if prepaid and refund > 0
                                  else " Nothing is owed."),
                    'url': f"/dashboard/order-history/{order.id}/",
                },
            )
        by_store = {}
        for line in lines:
            vendor = line.product.vendor if line.product else None
            if vendor and vendor.user_id:
                by_store.setdefault(vendor, []).append(line)
        for vendor, own in by_store.items():
            titles = ', '.join(l.product.title for l in own)[:180]
            send_notification(
                recipient=vendor.user, verb='customer_order_cancelled', target=order,
                data={
                    'order_number': order.order_number,
                    'message': f"The customer cancelled {titles} on order #{order.order_number}. "
                               "Don't ship it. The stock is back in your store.",
                    'url': f"/orders/{order.id}/detail/",
                },
            )
    except Exception:  # notifications must never undo a cancellation
        logger.exception("Cancel notifications failed for order %s", order_id)

    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        layer = get_channel_layer()
        if layer:
            async_to_sync(layer.group_send)(f"order_tracking_{order.id}", {
                "type": "status_changed", "status": order.status, "order_id": order.id,
            })
    except Exception:
        logger.exception("Cancel broadcast failed for order %s", order_id)
