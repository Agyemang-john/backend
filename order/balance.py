"""
order/balance.py
What a pay-on-delivery / part-paid order still owes, and paying it online
before delivery.

What is owed is worked out the same way as the cash the rider collects
(payment_split.cash_to_collect): per store, the open lines (after coupons, less
what was paid online for them) plus that store's delivery fee, until the store
has delivered something (its cash was collected then).

Paying the rest online:
 1. start_payment(): the server checks the order may still be paid online,
    fixes the amount and makes the Paystack reference (the browser chooses
    neither).
 2. Paystack charges the card / MoMo.
 3. confirm_payment(): from our verify call or Paystack's signed webhook. The
    charge must be successful, for that reference, in GHS and at least the
    amount fixed in 1. Done once per reference, under a lock. If less is owed
    by then (a line was cancelled meanwhile) the difference is refunded.

Not offered once a rider is on the way (out for delivery) or an outside courier
has the parcel: their cash amount is fixed at booking and can't be changed.
"""

import logging
import secrets
from decimal import Decimal, ROUND_HALF_UP

import requests
from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from .models import BalancePayment, Order, OrderProduct, Refund

logger = logging.getLogger(__name__)

CURRENCY = 'GHS'
TOLERANCE_PESEWAS = 1
REUSE_PENDING_FOR = 30 * 60          # seconds: a reopened payment window reuses its reference
OPEN_SHIPMENT = ('pending', 'label_created', 'in_transit', 'out_for_delivery')


class BalanceError(Exception):
    def __init__(self, message, code='not_allowed'):
        super().__init__(message)
        self.message, self.code = message, code


def _money(value):
    return Decimal(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def pesewas(amount):
    return int((Decimal(str(amount)) * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def _lines(order):
    cache = getattr(order, '_prefetched_objects_cache', {}) or {}
    if 'order_products' in cache:
        return list(cache['order_products'])
    return list(order.order_products.select_related('product__vendor'))


def _vendor_of(line):
    return line.product.vendor if line.product_id and line.product else None


def owed_by_store(order, lines=None):
    """{vendor: Decimal} still to pay for each store's items on `order` (0 when nothing)."""
    if order.payment_method not in Order.PAY_AT_DOOR or order.balance_paid_at:
        return {}
    groups = {}
    for line in (lines if lines is not None else _lines(order)):
        groups.setdefault(_vendor_of(line), []).append(line)
    out = {}
    for vendor, own in groups.items():
        open_lines = [l for l in own if l.status not in ('canceled', 'delivered')]
        if not open_lines:
            continue
        owed = sum((Decimal(l.paid_amount) - Decimal(l.prepaid_amount or 0) for l in open_lines), Decimal('0'))
        # The delivery fee is collected with the store's first delivery.
        if vendor is not None and not any(l.status == 'delivered' for l in own):
            fee = order.calculate_vendor_delivery_fee(vendor)
            owed += Decimal(getattr(fee, 'total', fee) or 0)
        out[vendor] = max(Decimal('0'), _money(owed))
    return out


def balance_left(order, lines=None):
    """Everything `order` still owes (what riders would collect)."""
    return _money(sum(owed_by_store(order, lines).values(), Decimal('0')))


def store_summary(order, vendor, lines):
    """For one store's view: what the shopper paid online for its items and what is left to collect."""
    lines = [l for l in lines if l.status != 'canceled']
    if order.payment_method not in Order.PAY_AT_DOOR:
        paid = sum((Decimal(l.paid_amount) for l in lines), Decimal('0'))
        return {'paid_online': str(_money(paid)), 'to_collect': '0.00', 'paid_in_full': True}
    paid = sum((Decimal(l.prepaid_amount or 0) for l in lines), Decimal('0'))
    collect = owed_by_store(order, lines).get(vendor, Decimal('0'))
    return {'paid_online': str(_money(paid)), 'to_collect': str(_money(collect)),
            'paid_in_full': bool(order.balance_paid_at) or collect <= 0}


def why_not(order, left=None):
    """'' when the shopper may pay the rest of `order` online now, else why not."""
    if not order.is_ordered:
        return "This order isn't placed yet."
    if order.payment_method not in Order.PAY_AT_DOOR:
        return "This order is already paid."
    if order.balance_paid_at:
        return "You've already paid for this order in full."
    if order.status == 'canceled':
        return "This order was cancelled."
    left = balance_left(order) if left is None else left
    if left <= 0:
        return "Nothing is left to pay on this order."
    shipments = order.shipments.filter(status__in=OPEN_SHIPMENT)
    if shipments.filter(status='out_for_delivery').exists():
        return "Your order is out for delivery. Please pay the rider."
    if shipments.exclude(provider='platform').exists():
        return "Your parcel is with the courier, who will collect the rest when they deliver it."
    return ''


def _lock(key):
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [key])


def start_payment(order, user):
    """A BalancePayment for what `order` owes now (reused if the shopper reopens the window)."""
    if order.user_id != getattr(user, 'pk', None):
        raise BalanceError("Order not found.", 'not_found')
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        left = balance_left(order)
        reason = why_not(order, left)
        if reason:
            raise BalanceError(reason)
        recent = timezone.now() - timezone.timedelta(seconds=REUSE_PENDING_FOR)
        pending = order.balance_payments.filter(status=BalancePayment.PENDING, amount=left,
                                                created_at__gte=recent).first()
        if pending:
            return pending
        return BalancePayment.objects.create(
            order=order, user=user, amount=left,
            reference=f"BAL-{order.pk}-{secrets.token_hex(10)}")


def verify_with_paystack(reference):
    """Paystack's record of the charge ({} when it can't be reached)."""
    try:
        response = requests.get(f"https://api.paystack.co/transaction/verify/{reference}",
                                headers={"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}"}, timeout=10)
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.error("Paystack verify failed for balance %s: %s", reference, exc)
        raise BalanceError("We couldn't confirm the payment with Paystack. Please try again in a moment.",
                           'gateway') from exc
    data = body.get('data') or {}
    if not body.get('status'):
        return {}
    return data


def confirm_payment(reference, charge):
    """
    Apply a successful Paystack `charge` (verify API data or signed webhook
    data) to its order. Safe to call any number of times. Returns the
    BalancePayment; raises BalanceError when the charge doesn't match.
    """
    applied = None
    with transaction.atomic():
        _lock(f"balance:{reference}")
        bp = BalancePayment.objects.select_for_update().filter(reference=reference).first()
        if bp is None:
            raise BalanceError("Unknown payment reference.", 'not_found')
        if bp.status != BalancePayment.PENDING:     # already settled (or refused): nothing to do
            return bp

        paid = int(charge.get('amount') or 0)
        currency = (charge.get('currency') or '').upper()
        if charge.get('status') != 'success' or charge.get('reference') != reference:
            raise BalanceError("The payment wasn't completed.", 'not_paid')
        if currency != CURRENCY or paid + TOLERANCE_PESEWAS < pesewas(bp.amount):
            logger.warning("Balance payment mismatch ref=%s paid=%s %s expected=%s %s",
                           reference, paid, currency, pesewas(bp.amount), CURRENCY)
            bp.status, bp.note = BalancePayment.FAILED, f"Paid {paid} {currency}, expected {pesewas(bp.amount)} GHS"
            bp.paid_amount = _money(Decimal(paid) / 100)
            bp.save(update_fields=['status', 'note', 'paid_amount'])
            mismatch = True
        else:
            mismatch = False
    if mismatch:              # raised after the commit, so the failed record stays for staff
        raise BalanceError("The amount paid doesn't match what you owe. Contact support with reference "
                           f"{reference} if you were charged.", 'mismatch')

    with transaction.atomic():
        _lock(f"balance:{reference}")
        bp = BalancePayment.objects.select_for_update().get(reference=reference)
        if bp.status != BalancePayment.PENDING:
            return bp

        received = _money(Decimal(paid) / 100)
        order = Order.objects.select_for_update().get(pk=bp.order_id)
        lines = list(order.order_products.select_for_update(of=('self',)).select_related('product__vendor'))
        left = balance_left(order, lines)
        first_line = lines[0] if lines else None
        now = timezone.now()
        bp.paid_amount, bp.paid_at = received, now

        if left <= 0 or order.balance_paid_at or order.status == 'canceled':
            # Nothing owed any more (paid by another window, or everything was cancelled).
            if first_line is not None:
                Refund.objects.create(order_product=first_line, amount=float(received),
                                      reason=f"Balance payment {reference}: nothing was owed any more")
            bp.status, bp.note = BalancePayment.REFUNDED, 'Nothing owed when it arrived; refunded in full.'
            bp.save(update_fields=['status', 'note', 'paid_amount', 'paid_at'])
            return bp

        if received + Decimal('0.01') < left:
            # More became owed after the payment started (a fee was recalculated):
            # count what arrived against the items; the rest stays due.
            budget = received
            for line in lines:
                if line.status in ('canceled', 'delivered') or budget <= 0:
                    continue
                gap = Decimal(line.paid_amount) - Decimal(line.prepaid_amount or 0)
                take = min(gap, budget)
                if take > 0:
                    line.prepaid_amount = _money(Decimal(line.prepaid_amount or 0) + take)
                    line.save(update_fields=['prepaid_amount', 'date_updated'])
                    budget -= take
            order.amount_paid = _money(Decimal(order.amount_paid or 0) + received - budget)
            order.balance_due = balance_left(order, lines)
            order.save(update_fields=['amount_paid', 'balance_due', 'date_updated'])
            if budget > 0 and first_line is not None:
                Refund.objects.create(order_product=first_line, amount=float(_money(budget)),
                                      reason=f"Balance payment {reference}: could not be applied")
            bp.status, bp.note = BalancePayment.PAID, f"Partly applied: GHS {received - budget:,.2f}"
            bp.save(update_fields=['status', 'note', 'paid_amount', 'paid_at'])
            return bp

        for line in lines:
            if line.status not in ('canceled', 'delivered'):
                line.prepaid_amount = line.paid_amount
                line.save(update_fields=['prepaid_amount', 'date_updated'])
        order.amount_paid = _money(Decimal(order.amount_paid or 0) + left)
        order.balance_due = Decimal('0')
        order.balance_paid_at = now
        order.save(update_fields=['amount_paid', 'balance_due', 'balance_paid_at', 'date_updated'])

        extra = _money(received - left)
        if extra > 0 and first_line is not None:
            Refund.objects.create(order_product=first_line, amount=float(extra),
                                  reason=f"Balance payment {reference}: paid GHS {extra:,.2f} more than was owed")
        bp.status = BalancePayment.PAID
        bp.note = f"Applied GHS {left:,.2f}" + (f"; GHS {extra:,.2f} refunded" if extra > 0 else '')
        bp.save(update_fields=['status', 'note', 'paid_amount', 'paid_at'])
        applied = (order.pk, left)

    if applied:
        transaction.on_commit(lambda: _notify(*applied))
    return bp


def _notify(order_id, amount):
    """Tell the shopper and each store that nothing is to be collected on delivery."""
    from notification.utils import send_notification

    order = Order.objects.get(pk=order_id)
    try:
        if order.user:
            send_notification(
                recipient=order.user, verb='order_balance_paid', target=order,
                data={'order_number': order.order_number,
                      'message': f"Payment received: GHS {amount:,.2f}. Order #{order.order_number} is fully "
                                 "paid. Nothing to pay on delivery.",
                      'url': f"/dashboard/order-history/{order.id}/"})
        stores = {}
        for line in order.order_products.select_related('product__vendor').exclude(status='canceled'):
            vendor = _vendor_of(line)
            if vendor and vendor.user_id:
                stores[vendor.pk] = vendor
        for vendor in stores.values():
            send_notification(
                recipient=vendor.user, verb='order_balance_paid', target=order,
                data={'order_number': order.order_number,
                      'message': f"The customer paid the rest of order #{order.order_number} online. "
                                 "Don't collect cash on delivery.",
                      'url': f"/orders/{order.id}/detail/"})
    except Exception:          # a failed notification must never undo the payment
        logger.exception("Balance payment notifications failed for order %s", order_id)
