"""
How a cart may be paid, decided per product by its seller (Product.payment_option):

  full     the shopper pays this item online             (upfront 100%)
  cod      pay on delivery is allowed                    (upfront 0%)
  deposit  30 / 50 / 70% online, the rest on delivery    (paid plans only:
           SubscriptionPlan.can_take_deposits; without it the item is 'full')

At checkout the shopper can always pay everything online. "Pay on delivery"
means: pay each item's upfront share now (Paystack), and the rest — the other
item shares plus delivery — in cash to the rider. When nothing is due upfront
it is a plain cash-on-delivery order; otherwise a `part_payment` order with
Order.amount_paid / balance_due and OrderProduct.prepaid_amount per line.
It isn't offered when every item must be paid in full, or when Negromart has
withdrawn pay on delivery from the shopper (risk.services.cod_allowed).

Refunds use refund_for(line): what the shopper actually paid online for it.
"""

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal('0.01')


def _money(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def upfront_percent(product, deposits_allowed=None):
    """Share of this product's price paid online when the shopper picks pay on delivery (0–100)."""
    from product.models import Product
    option = getattr(product, 'payment_option', Product.PAY_FULL) or Product.PAY_FULL
    if option == Product.PAY_ON_DELIVERY:
        return 0
    if option == Product.PAY_DEPOSIT and product.deposit_percent in Product.DEPOSIT_PERCENTS:
        if deposits_allowed is None:
            deposits_allowed = store_takes_deposits(product.vendor)
        # The plan lapsed: the safe choice for the seller is full payment.
        return product.deposit_percent if deposits_allowed else 100
    return 100


def store_takes_deposits(vendor):
    if vendor is None:
        return False
    from payments.entitlements import has_feature
    return has_feature(vendor, 'can_take_deposits')


def payment_label(product):
    """What the product page says about paying for it."""
    pct = upfront_percent(product)
    if pct == 0:
        return {'option': 'cod', 'percent': 0}
    if pct == 100:
        return {'option': 'full', 'percent': 100}
    return {'option': 'deposit', 'percent': pct}


@dataclass
class Split:
    total: Decimal                    # everything (items + delivery − coupons)
    upfront: Decimal                  # paid online when the shopper picks pay on delivery
    balance: Decimal                  # collected by the rider
    available: bool                   # is pay on delivery offered at all
    reason: str = ''                  # why not, for the shopper
    lines: dict = field(default_factory=dict)   # cart item pk → upfront share (Decimal)

    @property
    def is_part_payment(self):
        return self.available and self.upfront > 0

    def as_dict(self):
        return {
            'available': self.available,
            'reason': self.reason,
            'upfront': str(self.upfront),
            'balance': str(self.balance),
            'total': str(self.total),
        }


def split_cart(cart, quote=None, user=None):
    """The pay-on-delivery split of `cart` as it stands."""
    quote = quote if quote is not None else cart.coupon_quote()
    total = _money(cart.calculate_grand_total(quote=quote))
    items = list(cart.cart_items.select_related('product__vendor', 'variant'))
    lines, upfront, all_full = {}, Decimal('0'), bool(items)
    deposit_cache = {}
    for item in items:
        vendor = item.product.vendor
        if vendor is not None and vendor.pk not in deposit_cache:
            deposit_cache[vendor.pk] = store_takes_deposits(vendor)
        pct = upfront_percent(item.product, deposit_cache.get(vendor.pk if vendor else None, False))
        paid = Decimal(item.amount) - Decimal(quote.share(item.pk))
        share = _money(paid * pct / 100)
        lines[item.pk] = share
        upfront += share
        all_full = all_full and pct == 100
    upfront = min(upfront, total)

    reason = ''
    if all_full:
        reason = "The seller asks for these items to be paid online."
    elif user is not None:
        from risk.services import cod_allowed
        allowed, why = cod_allowed(user)
        if not allowed:
            reason = why
    available = not reason and total > 0
    return Split(total=total, upfront=upfront if available else total,
                 balance=(total - upfront) if available else Decimal('0'),
                 available=available, reason=reason, lines=lines)


def refund_for(line):
    """What goes back to the shopper if `line` is cancelled before it is handed over."""
    order = line.order
    if order.payment_method == 'cash_on_delivery':
        return Decimal('0')
    if order.payment_method == 'part_payment':
        return Decimal(line.prepaid_amount or 0)
    return Decimal(line.paid_amount)


def paid_online(order):
    """Everything charged online for `order` (fees included), for 'refund the rest' sums."""
    if order.payment_method == 'cash_on_delivery':
        return Decimal('0')
    if order.payment_method == 'part_payment':
        return Decimal(order.amount_paid or 0)
    return Decimal(order.total or 0)


def cash_to_collect(order, lines, delivery_fee):
    """Cash the rider collects for these lines of one store (plus that store's delivery fee)."""
    if order.payment_method not in ('cash_on_delivery', 'part_payment'):
        return None
    # paid_amount is after the coupon: the shopper never owes the discounted part.
    prepaid = (lambda l: Decimal('0')) if order.payment_method == 'cash_on_delivery' \
        else (lambda l: Decimal(l.prepaid_amount or 0))
    owed = sum((Decimal(l.paid_amount) - prepaid(l) for l in lines if l.status != 'canceled'), Decimal('0'))
    return _money(owed + Decimal(delivery_fee or 0))


def refuse_at_door(order):
    """
    The shopper refused a pay-on-delivery / part-paid order at the door (staff
    record it in the admin). Lines not yet delivered are cancelled and their
    stock goes back (the parcel returns to the seller). For part payments each
    store keeps up to its delivery cost from what was paid online and the rest
    is refunded. The cancelled order counts towards the shopper's pay-on-delivery
    refusals (risk.rules.refused_cod_count). Returns the total refunded.
    """
    from django.db import transaction
    from django.utils import timezone

    from .fulfilment import status_from_lines
    from .models import Order, Refund
    from .sourcing import _restock

    if order.payment_method not in Order.PAY_AT_DOOR:
        raise ValueError("Only pay-on-delivery orders can be refused at the door.")
    refunded = Decimal('0')
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        lines = list(order.order_products.select_for_update(of=('self',)).select_related('product__vendor')
                     .exclude(status__in=('canceled', 'delivered')))
        by_store = {}
        now = timezone.now()
        for line in lines:
            line.status = 'canceled'
            line.refund_reason = 'Refused at the door'
            line.canceled_by = 'admin'
            line.canceled_at = now
            line.save(update_fields=['status', 'refund_reason', 'canceled_by', 'canceled_at', 'date_updated'])
            _restock(line)
            by_store.setdefault(line.product.vendor if line.product else None, []).append(line)

        if order.payment_method == 'part_payment':
            for vendor, own in by_store.items():
                paid = sum((Decimal(l.prepaid_amount or 0) for l in own), Decimal('0'))
                fee = order.calculate_vendor_delivery_fee(vendor).total if vendor else Decimal('0')
                back = max(Decimal('0'), _money(paid - Decimal(fee or 0)))
                if back > 0:
                    Refund.objects.create(order_product=own[0], amount=float(back),
                                          reason=f'Refused at the door: deposit less delivery (GHS {fee:,.2f})')
                    refunded += back
        order.status = status_from_lines(order)
        order.save(update_fields=['status', 'date_updated'])
    return refunded
