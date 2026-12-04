"""
What an order needs before it can be placed: the same rules the checkout pages
enforce step by step, checked again on the server so skipping a page (or calling
the API directly) can't place an order with a half-filled address or an item
with no delivery option.
"""

from product.models import ProductDeliveryOption


def address_problem(address):
    """A message when the address is missing what the address form requires, else None."""
    if address is None:
        return "No active address found. Please add a delivery address."
    def has(value):
        return bool(value and str(value).strip())
    missing = [label for label, ok in (
        ("name", has(address.full_name)),
        ("phone number", has(address.mobile)),
        ("town", address.pickup_point_id or has(address.town)),
        ("street address", address.pickup_point_id or has(address.address)),
    ) if not ok]
    if missing:
        return f"Your delivery address is missing its {', '.join(missing)}. Edit it, then place your order."
    return None


def delivery_problem(cart_items):
    """A message naming an item with no (or no longer offered) delivery option, else None."""
    for item in cart_items:
        if not item.delivery_option_id:
            return f"Choose a delivery option for '{item.product.title}' before placing your order."
        offered = ProductDeliveryOption.objects.filter(
            product_id=item.product_id, delivery_option_id=item.delivery_option_id,
        ).exists()
        if not offered:
            return (f"The delivery option for '{item.product.title}' is no longer available. "
                    "Choose another one, then place your order.")
    return None
