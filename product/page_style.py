"""
product/page_style.py
Which product page a category gets. Like Amazon and Walmart, the page is the
same everywhere but leads with what matters for the kind of item:

    grocery      key features and ingredients/nutrition first, no size guide
    electronics  a "key specs" table under the title (screen size, RAM...)
    fashion      size guide next to the sizes, fit & care first
    books        author/publisher/pages as key details under the title
    standard     everything else

Set on a main category, category or sub-category in admin ("Product page
style"); blank inherits from the level above. With nothing set anywhere, the
category names decide (e.g. "Food & Groceries" → grocery), so it works before
anyone configures it.
"""
import re

STANDARD, GROCERY, ELECTRONICS, FASHION, BOOKS = 'standard', 'grocery', 'electronics', 'fashion', 'books'
STYLE_CHOICES = [
    ('', 'Same as the level above'),
    (STANDARD, 'Standard'),
    (GROCERY, 'Grocery & food'),
    (ELECTRONICS, 'Electronics'),
    (FASHION, 'Fashion & clothing'),
    (BOOKS, 'Books'),
]
STYLES = {value for value, _ in STYLE_CHOICES if value}

# Words in a category name that suggest a style, checked from the most specific level up.
_GUESSES = [
    (GROCERY, r'grocer|food|beverage|drink|snack|pantry|fresh|bakery|dairy|meat|fruit|vegetable|cereal|spice|tea\b|coffee|wine|juice'),
    (BOOKS, r'\bbooks?\b|novel|textbook|magazine|comic'),
    (ELECTRONICS, r'electronic|computer|laptop|phone|tablet|\btv|television|camera|audio|headphone|gaming|console|'
                  r'appliance|printer|monitor|smart ?watch|accessor(y|ies) for (phones|computers)'),
    (FASHION, r'fashion|cloth|apparel|wear\b|shoe|sneaker|dress|shirt|jean|trouser|bag|jewel|watch|underwear|'
              r'\bmen\b|\bwomen\b|\bkids\b|boys|girls|footwear|\bhats?\b|\bsocks?\b'),
]


def _guess(title):
    text = (title or '').casefold()
    for style, pattern in _GUESSES:
        if re.search(pattern, text):
            return style
    return None


def page_style_for(sub_category):
    """The page style for products in `sub_category` (sub → category → main, set values first, then names)."""
    if sub_category is None:
        return STANDARD
    category = getattr(sub_category, 'category', None)
    main = getattr(category, 'main_category', None) if category else None
    levels = [obj for obj in (sub_category, category, main) if obj is not None]
    for obj in levels:
        if getattr(obj, 'page_style', '') in STYLES:
            return obj.page_style
    for obj in levels:
        style = _guess(obj.title)
        if style:
            return style
    return STANDARD
