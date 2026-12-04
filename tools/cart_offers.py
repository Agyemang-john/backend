"""
tools/cart_offers.py
Cart offers: a store gives a special discount to the shoppers who have its
products in their cart.

The seller sees, per product, how many shoppers have it in their cart (never
who they are), picks products, a % off and how long it lasts, and sends. Each
shopper gets a personal store coupon:
  - only for them (Coupon.only_for), once, only on the store's products that
    are in their cart;
  - clipped for them already, so it applies by itself at checkout (no code);
  - paid by the store, like every store coupon (ledger SELLER_DISCOUNT).
They hear about it in the app, by email unless they turned off "Offers from
stores", and by SMS if the seller ticks it (from the store's monthly SMS
allowance, the same one as Messages to followers).

Who counts as "has it in their cart":
  - a signed-in, active shopper, not on the store's own team;
  - the line was added between MIN_IN_CART and MAX_IN_CART ago and can be
    bought now (live, in stock, shop open);
  - the shopper got no cart offer from this store in the last COOLDOWN, so
    sending again only reaches new people and nobody is flooded.

Delivery is a Celery task (tools.tasks.send_cart_offer). requeue_stuck picks
up offers left queued while the worker was down.
"""
import logging
import secrets
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .models import CartOffer, CartOfferSend

logger = logging.getLogger(__name__)

MIN_PERCENT = 5
MAX_PERCENT = 50
MIN_DAYS = 1
MAX_DAYS = 14
DEFAULT_DAYS = 3
MIN_IN_CART = timedelta(hours=1)
MAX_IN_CART = timedelta(days=30)
COOLDOWN = timedelta(days=7)
MAX_RECIPIENTS = 500
MAX_LINES = 20000
STUCK_QUEUED = timedelta(minutes=3)
STUCK_SENDING = timedelta(hours=1)


class CartOfferError(ValueError):
    """Message is safe to show to the seller."""


# ── Who has the store's products in their cart ──────────────────────────────

def _team(vendor):
    from vendor.models import VendorMember
    return set(VendorMember.objects.filter(vendor=vendor).values_list('user_id', flat=True)) | {vendor.user_id}


def _cooling(vendor, now):
    return set(CartOfferSend.objects.filter(vendor=vendor, created_at__gte=now - COOLDOWN)
               .values_list('user_id', flat=True))


def carts(vendor, product_ids=None, now=None):
    """
    ({user_id: [product ids]} of shoppers who can get an offer now, cooling user ids).
    Newest carts first.
    """
    from engagement.cart_reminders import _buyable
    from order.models import CartItem

    now = now or timezone.now()
    lines = (CartItem.objects.filter(cart__user__isnull=False, cart__user__is_active=True, product__vendor=vendor,
                                     product__status='published', created_at__lte=now - MIN_IN_CART,
                                     created_at__gte=now - MAX_IN_CART)
             .select_related('product__vendor', 'variant', 'cart').order_by('-created_at'))
    if product_ids:
        lines = lines.filter(product_id__in=product_ids)
    team, cooling = _team(vendor), _cooling(vendor, now)
    out, waiting = defaultdict(list), set()
    for line in lines[:MAX_LINES]:
        uid = line.cart.user_id
        if uid in team or not _buyable(line):
            continue
        if uid in cooling:
            waiting.add(uid)
            continue
        if line.product_id not in out[uid]:
            out[uid].append(line.product_id)
    return dict(out), waiting


def summary(vendor, product_ids=None, now=None):
    """
    What the seller page shows: every product in carts with its shopper count, and
    how many shoppers (and SMS numbers) the chosen products reach together.
    """
    from product.models import Product
    from .broadcasts import sms_allowance, sms_numbers

    now = now or timezone.now()
    targets, waiting = carts(vendor, now=now)
    chosen = set(product_ids or [])
    picked = _pick({uid: ids for uid, ids in targets.items() if not chosen or chosen & set(ids)})
    per_product = defaultdict(int)
    for ids in targets.values():
        for pid in ids:
            per_product[pid] += 1
    products = []
    for p in Product.objects.filter(pk__in=list(per_product)).only('pk', 'title', 'price', 'image', 'sku', 'slug'):
        try:
            image = p.image.url if p.image else ''
        except ValueError:
            image = ''
        products.append({'id': p.pk, 'title': p.title, 'price': str(p.price), 'image': image,
                         'shoppers': per_product[p.pk]})
    products.sort(key=lambda r: (-r['shoppers'], r['title']))
    sms_limit, sms_used = sms_allowance(vendor)
    return {
        'shoppers': len(targets),
        'selected_shoppers': len(picked),
        'waiting': len(waiting),
        'sms_reachable': len(sms_numbers(picked)) if sms_limit else 0,
        'products': products,
        'sms_allowance': sms_limit, 'sms_used': sms_used,
        'limits': {'min_percent': MIN_PERCENT, 'max_percent': MAX_PERCENT, 'min_days': MIN_DAYS,
                   'max_days': MAX_DAYS, 'default_days': DEFAULT_DAYS, 'max_recipients': MAX_RECIPIENTS,
                   'cooldown_days': COOLDOWN.days, 'min_hours_in_cart': int(MIN_IN_CART.total_seconds() // 3600)},
        'busy': CartOffer.objects.filter(vendor=vendor, status__in=[CartOffer.QUEUED, CartOffer.SENDING]).exists(),
    }


# ── Sending ──────────────────────────────────────────────────────────────────

def _int(value, low, high, name):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise CartOfferError(f'{name}: enter a whole number.')
    if not low <= number <= high:
        raise CartOfferError(f'{name}: between {low} and {high}.')
    return number


def _pick(targets):
    """Newest carts first, up to MAX_RECIPIENTS."""
    return dict(list(targets.items())[:MAX_RECIPIENTS])


def create(vendor, user, percent, valid_days, product_ids=None, with_sms=False, note=''):
    """Check and queue an offer. Raises CartOfferError."""
    from chat import moderation
    from product.models import Product
    from tools.models import ToolUsage
    from .broadcasts import sms_allowance, sms_numbers

    percent = _int(percent, MIN_PERCENT, MAX_PERCENT, 'Discount %')
    valid_days = _int(valid_days, MIN_DAYS, MAX_DAYS, 'Valid for (days)')
    ids = list(dict.fromkeys(int(i) for i in (product_ids or []) if str(i).isdigit()))
    if ids and Product.objects.filter(vendor=vendor, pk__in=ids, status='published').count() != len(ids):
        raise CartOfferError('Choose your own live products.')
    note = ' '.join(str(note or '').split())[:120]
    if note:
        found = moderation.check(note)
        if found:
            raise CartOfferError(moderation.explain(found))
    if CartOffer.objects.filter(vendor=vendor, status__in=[CartOffer.QUEUED, CartOffer.SENDING]).exists():
        raise CartOfferError('Your last offer is still going out. Try again in a minute.')

    targets, waiting = carts(vendor, ids or None)
    if not targets:
        raise CartOfferError(
            'Nobody can get this offer right now. '
            + (f'{len(waiting)} shopper(s) already got an offer from you in the last {COOLDOWN.days} days. '
               if waiting else '')
            + f'Shoppers count once an item has been in their cart for {int(MIN_IN_CART.total_seconds() // 3600)} hour(s).')
    targets = _pick(targets)

    sms_count = 0
    if with_sms:
        sms_limit, sms_used = sms_allowance(vendor)
        if not sms_limit:
            raise CartOfferError('Your plan does not include SMS. Turn SMS off, or upgrade to send texts too.')
        sms_count = len(sms_numbers(targets))
        if not sms_count:
            raise CartOfferError('None of these shoppers can get an SMS (it needs a verified Ghana phone number). '
                                 'Turn SMS off to send in the app and by email.')
        if not ToolUsage.take_many(vendor, 'broadcast_sms', sms_count, sms_limit):
            raise CartOfferError(f'This needs {sms_count} SMS and you have {max(sms_limit - sms_used, 0)} left this '
                                 'month. Turn SMS off or choose fewer products.')

    offer = CartOffer.objects.create(vendor=vendor, created_by=user, percent=percent, valid_days=valid_days,
                                     product_ids=ids, note=note, with_sms=bool(sms_count), sms_reserved=sms_count)
    from tools.tasks import send_cart_offer
    transaction.on_commit(lambda: send_cart_offer.delay(offer.pk))
    return offer


def _coupon(offer, user, product_ids, now):
    from product.models import ClippedCoupon, Coupon
    for _ in range(5):          # a clash on the random code is astronomically rare; retry anyway
        code = f'CART{offer.vendor_id}-{secrets.token_hex(3).upper()}'
        if not Coupon.objects.filter(code=code).exists():
            break
    coupon = Coupon.objects.create(
        code=code, vendor=offer.vendor, discount_percentage=float(offer.percent), valid_from=now,
        valid_to=now + timedelta(days=offer.valid_days), max_uses=1, per_user_limit=1, only_for=user,
        clippable=True,     # clipped below: applies by itself at checkout
    )
    coupon.applicable_products.set(product_ids)
    ClippedCoupon.objects.get_or_create(user=user, coupon=coupon)
    return coupon


def sms_text(offer, valid_to):
    from engagement.emails import site_url
    site = site_url().replace('https://', '').replace('http://', '')
    return (f"{offer.vendor.name[:30]}: {offer.percent}% off the items from our store in your Negromart cart, "
            f"until {timezone.localtime(valid_to):%d %b}. It applies at checkout: {site}/cart "
            f"Stop: {site}/dashboard/alerts")


def _product_rows(product_ids):
    from engagement.emails import absolute_media, site_url
    from product.models import Product
    rows = {}
    for p in Product.objects.filter(pk__in=product_ids).only('pk', 'title', 'price', 'image', 'sku', 'slug'):
        try:
            image = p.image.url if p.image else ''
        except ValueError:
            image = ''
        rows[p.pk] = {'title': p.title, 'price': p.price, 'image_url': absolute_media(image),
                      'url': f'{site_url()}/{p.sku}/{p.slug}?utm_source=cart_offer&utm_medium=email'}
    return rows


def deliver(offer_id, now=None):
    """Send one queued offer (Celery). Safe to run twice: only a queued offer is sent."""
    from engagement.emails import base_context, build_email, opted_out_user_ids, send_batch, site_url
    from engagement.models import EmailOptOut
    from notification.utils import send_notification
    from tools.models import ToolUsage
    from .broadcasts import _send_sms, sms_numbers

    if not CartOffer.objects.filter(pk=offer_id, status=CartOffer.QUEUED).update(status=CartOffer.SENDING):
        return 0
    offer = CartOffer.objects.select_related('vendor').get(pk=offer_id)
    store = offer.vendor
    now = now or timezone.now()
    sent = emailed = sms_sent = 0
    error = ''
    try:
        targets, _ = carts(store, offer.product_ids or None, now)
        targets = _pick(targets)
        users = {u.pk: u for u in get_user_model().objects.filter(pk__in=list(targets), is_active=True)
                 .only('pk', 'email', 'first_name')}
        blocked = opted_out_user_ids(list(users), EmailOptOut.STORE_OFFERS)
        products = _product_rows({pid for ids in targets.values() for pid in ids})
        cart_url = f'{site_url()}/cart?utm_source=cart_offer&utm_medium=email'
        mails, reached = [], []
        valid_to = now + timedelta(days=offer.valid_days)
        for uid, ids in targets.items():
            user = users.get(uid)
            if user is None:
                continue
            with transaction.atomic():
                coupon = _coupon(offer, user, ids, now)
                CartOfferSend.objects.create(offer=offer, vendor=store, user=user, coupon=coupon, product_ids=ids)
            valid_to = coupon.valid_to
            sent += 1
            reached.append(uid)
            first = products.get(ids[0], {}).get('title', 'an item')
            more = f' and {len(ids) - 1} more' if len(ids) > 1 else ''
            headline = f'{offer.percent}% off {first}{more} in your cart'
            try:
                send_notification(user, 'customer_store_offer', data={
                    'message': f'{store.name}: {headline}, until {timezone.localtime(coupon.valid_to):%d %b}. '
                               'It applies by itself at checkout.',
                    'url': '/cart', 'store': store.name})
            except Exception:  # noqa: BLE001 - notification is best effort
                logger.exception('cart offer %s notification for user %s failed', offer.pk, uid)
            if user.email and uid not in blocked:
                ctx = {**base_context(user, EmailOptOut.STORE_OFFERS), 'store_name': store.name,
                       'store_url': cart_url, 'button_text': 'Go to my cart', 'headline': headline,
                       'percent': offer.percent, 'valid_to': coupon.valid_to, 'auto_applied': True,
                       'intro': (f'the {"item" if len(ids) == 1 else "items"} from {store.name} in your cart '
                                 f'{"is" if len(ids) == 1 else "are"} now {offer.percent}% off, just for you.'),
                       'body': offer.note,
                       'products': [products[pid] for pid in ids if pid in products][:4],
                       'reason': f"You're getting this because you have items from {store.name} in your cart on Negromart."}
                mails.append(build_email(user, f'{store.name}: {headline}', 'store_offer', ctx))
            if len(mails) >= 100:
                emailed += send_batch(mails)
                mails = []
        emailed += send_batch(mails)
    except Exception as exc:
        logger.exception('Cart offer %s failed after %s recipients', offer.pk, sent)
        CartOffer.objects.filter(pk=offer.pk).update(status=CartOffer.FAILED, recipients=sent, emailed=emailed,
                                                     error=f'Stopped: {type(exc).__name__}'[:200])
        ToolUsage.give_back_many(store, 'broadcast_sms', offer.sms_reserved)
        raise

    if offer.sms_reserved and reached:
        numbers = list(sms_numbers(reached).values())[:offer.sms_reserved]   # never more than was reserved
        try:
            sms_sent = _send_sms(numbers, sms_text(offer, valid_to)) if numbers else 0
        except Exception as exc:   # app and email went out; report the SMS problem, keep the rest
            logger.exception('Cart offer %s SMS failed', offer.pk)
            error = f'SMS not sent: {exc}'[:200]
    if offer.sms_reserved - sms_sent > 0:
        ToolUsage.give_back_many(store, 'broadcast_sms', offer.sms_reserved - sms_sent)
    if not sent:
        error = error or 'Nobody could get it any more (they ordered, emptied their cart or got another offer).'
    CartOffer.objects.filter(pk=offer.pk).update(status=CartOffer.SENT, recipients=sent, emailed=emailed,
                                                 sms_sent=sms_sent, error=error, sent_at=timezone.now())
    return sent


def requeue_stuck(now=None):
    """Beat job: send offers left queued (worker was down), close ones that stopped half-way."""
    from tools.models import ToolUsage
    from tools.tasks import send_cart_offer

    now = now or timezone.now()
    queued = list(CartOffer.objects.filter(status=CartOffer.QUEUED, created_at__lt=now - STUCK_QUEUED)
                  .values_list('pk', flat=True)[:100])
    for pk in queued:
        send_cart_offer.delay(pk)
    stopped = 0
    for o in CartOffer.objects.filter(status=CartOffer.SENDING, created_at__lt=now - STUCK_SENDING).select_related('vendor'):
        if CartOffer.objects.filter(pk=o.pk, status=CartOffer.SENDING).update(
                status=CartOffer.FAILED, error='Stopped before it finished. Please send it again.'):
            stopped += 1
            ToolUsage.give_back_many(o.vendor, 'broadcast_sms', o.sms_reserved)
    return {'requeued': len(queued), 'stopped': stopped}


# ── Results ──────────────────────────────────────────────────────────────────

def history(vendor, limit=30):
    """Recent offers with how many shoppers used them and the sales they brought."""
    from product.models import CouponRedemption, Product

    offers = list(CartOffer.objects.filter(vendor=vendor).order_by('-created_at')[:limit])
    coupon_offer = dict(CartOfferSend.objects.filter(offer__in=offers, coupon__isnull=False)
                        .values_list('coupon_id', 'offer_id'))
    used, sales, given = defaultdict(int), defaultdict(Decimal), defaultdict(Decimal)
    for r in (CouponRedemption.objects.filter(coupon_id__in=list(coupon_offer))
              .select_related('order').prefetch_related('order__order_products__product')):
        oid = coupon_offer[r.coupon_id]
        used[oid] += 1
        given[oid] += r.amount or 0
        if r.order_id:
            # Only this store's items count as the offer's sales.
            sales[oid] += sum((line.price * line.quantity for line in r.order.order_products.all()
                               if getattr(line.product, 'vendor_id', None) == vendor.pk), Decimal('0'))
    titles = dict(Product.objects.filter(pk__in={pid for o in offers for pid in o.product_ids})
                  .values_list('pk', 'title'))
    return [{
        'id': o.pk, 'percent': o.percent, 'valid_days': o.valid_days, 'note': o.note,
        'products': [titles.get(pid, 'Removed product') for pid in o.product_ids],
        'status': o.status, 'recipients': o.recipients, 'emailed': o.emailed,
        'with_sms': o.with_sms, 'sms_sent': o.sms_sent, 'error': o.error,
        'used': used[o.pk], 'sales': str(sales[o.pk].quantize(Decimal('0.01'))),
        'discount_given': str(given[o.pk].quantize(Decimal('0.01'))),
        'created_at': o.created_at.isoformat(), 'sent_at': o.sent_at.isoformat() if o.sent_at else None,
    } for o in offers]
