from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.dispatch import receiver
from order.models import Cart
from django.db.models.signals import post_save, post_delete, m2m_changed
from product.models import Product, ProductReview, ReviewMedia
from django.core.cache import cache
from django.db.models import Avg, Count


@receiver(user_logged_in)
def merge_carts(sender, request, user, **kwargs):
    try:
        device = request.COOKIES['device']
    except KeyError:
        device = None

    if device:
        anonymous_cart_items = Cart.objects.filter(session_id=device)
        for item in anonymous_cart_items:
            cart_item, created = Cart.objects.get_or_create(
                user=user, 
                product=item.product,
                variant=item.variant or None,
                quantity = item.quantity
            )
            if not created:
                cart_item.quantity += item.quantity
                cart_item.save()
            item.delete()
            
@receiver(user_logged_out)
def save_carts_before_logout(sender, request, user, **kwargs):
    try:
        device = request.COOKIES['device']
    except KeyError:
        device = None

    if device:
        anonymous_cart_items = Cart.objects.filter(user=user)
        for item in anonymous_cart_items:
            cart_item, created = Cart.objects.get_or_create(
                session_id=device,
                product=item.product,
                variant=item.variant or None,
                quantity = item.quantity
            )
            if not created:
                cart_item.quantity += item.quantity
                cart_item.save()
            item.delete()


def product_detail_cache_key(product):
    # Must match product/views.get_cached_product_data.
    return f"product_detail_v4:{product.sku}:{product.slug}"


@receiver([post_save, post_delete], sender=Product)
def invalidate_category_cache(sender, instance, **kwargs):
    cache.delete(product_detail_cache_key(instance))


@receiver(m2m_changed, sender=Product.available_in_regions.through)
def invalidate_on_region_change(sender, instance, action, reverse, **kwargs):
    # The storefront decides "ships to you" from the cached available_in_regions,
    # and regions are saved with .set() after Product.save(), so post_save
    # alone would leave the old list cached.
    if not reverse:
        if action in ('post_add', 'post_remove', 'post_clear'):
            cache.delete(product_detail_cache_key(instance))
        return
    # Edited from the Country side: instance is a Country. A clear() has to be
    # caught before the rows go, while we can still see which products had it.
    if action == 'pre_clear':
        products = Product.objects.filter(available_in_regions=instance)
    elif action in ('post_add', 'post_remove'):
        products = Product.objects.filter(pk__in=kwargs.get('pk_set') or ())
    else:
        return
    cache.delete_many([product_detail_cache_key(p) for p in products.only('sku', 'slug')])


@receiver([post_save, post_delete], sender=ProductReview)
def sync_product_rating(sender, instance, **kwargs):
    if not instance.product_id:
        return
    stats = ProductReview.objects.filter(
        product_id=instance.product_id, status=True
    ).aggregate(avg=Avg('rating'), count=Count('id'))
    Product.objects.filter(pk=instance.product_id).update(
        avg_rating=round(stats['avg'] or 0.0, 2),
        review_count=stats['count'] or 0,
    )


# ── Review summary cache & media flag (product/review_views.py) ──────────────

@receiver([post_save, post_delete], sender=ProductReview)
def invalidate_review_summary(sender, instance, **kwargs):
    if instance.product_id:
        from .review_views import summary_cache_key
        cache.delete(summary_cache_key(instance.product_id))


@receiver([post_save, post_delete], sender=ReviewMedia)
def sync_review_media_flag(sender, instance, **kwargs):
    """Keep ProductReview.has_media true only while it has visible media (staff may hide some)."""
    if not instance.review_id:
        return
    from .review_views import summary_cache_key
    visible = ReviewMedia.objects.filter(review_id=instance.review_id, is_hidden=False).exists()
    ProductReview.objects.filter(pk=instance.review_id).exclude(has_media=visible).update(has_media=visible)
    product_id = ProductReview.objects.filter(pk=instance.review_id).values_list('product_id', flat=True).first()
    if product_id:
        cache.delete(summary_cache_key(product_id))


# ── Storefront cards (product/cards.py) ──────────────────────────────────────
# Cards are cached per product for a few minutes; drop one as soon as what it
# shows changes (swatches, sizes, stock badge, delivery days, flash-sale label).
from product.models import FlashSale, ProductDeliveryOption, Variants  # noqa: E402


@receiver([post_save, post_delete], sender=Product)
@receiver([post_save, post_delete], sender=Variants)
@receiver([post_save, post_delete], sender=ProductDeliveryOption)
@receiver([post_save, post_delete], sender=FlashSale)
def forget_product_card(sender, instance, **kwargs):
    from product.cards import forget
    product_id = instance.pk if sender is Product else getattr(instance, 'product_id', None)
    if product_id:
        forget(product_id)


# ── IndexNow (product/indexnow.py): tell Bing when a product page changes ──
from django.db.models.signals import pre_save  # noqa: E402


@receiver(pre_save, sender=Product)
def remember_indexnow_state(sender, instance, **kwargs):
    from product import indexnow
    if not indexnow.enabled() or not instance.pk:
        return
    instance._indexnow_before = (Product.objects.filter(pk=instance.pk)
                                 .values_list('status', 'slug').first())


@receiver(post_save, sender=Product)
@receiver(post_delete, sender=Product)
def announce_product_change(sender, instance, **kwargs):
    from product import indexnow
    if not indexnow.enabled():
        return
    paths = []
    if kwargs.get('signal') is post_delete:
        # Its page is gone (now a 404).
        if instance.status == 'published':
            paths.append(indexnow.product_path(instance))
    else:
        before = getattr(instance, '_indexnow_before', None)
        was_live = bool(before and before[0] == 'published')
        if instance.status == 'published' or was_live:
            # Live now: its page changed. Live before only: its page is gone.
            paths.append(indexnow.product_path(instance))
        if was_live and before[1] and before[1] != instance.slug:
            paths.append(f'/{instance.sku}/{before[1]}')      # old address, now a redirect
    indexnow.queue(*paths)
