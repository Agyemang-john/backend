"""
product/tests_page_style.py
Condition tags (Renewed / Used) and the per-category product page style.

Run with:  DB_HOST=localhost python manage.py test product.tests_page_style --keepdb
"""
from django.test import SimpleTestCase
from rest_framework.test import APIClient

from product import cards
from product.models import Category, Main_Category, Product, Sub_Category
from product.page_style import page_style_for
from product.test_cards import CardFixtures


class _Cat:
    def __init__(self, title, page_style='', parent=None, attr=None):
        self.title, self.page_style = title, page_style
        if attr:
            setattr(self, attr, parent)


def tree(main, cat, sub, styles=('', '', '')):
    m = _Cat(main, styles[0])
    c = _Cat(cat, styles[1], m, 'main_category')
    return _Cat(sub, styles[2], c, 'category')


class PageStyleRulesTests(SimpleTestCase):

    def test_guessed_from_the_most_specific_name(self):
        self.assertEqual(page_style_for(tree('Food & Groceries', 'Bakery', 'Croissants')), 'grocery')
        self.assertEqual(page_style_for(tree('Computers & Accessories', 'Laptops', '2 in 1 Laptops')), 'electronics')
        self.assertEqual(page_style_for(tree('Fashion', 'Men', 'Sweatshirts')), 'fashion')
        self.assertEqual(page_style_for(tree('Books', 'Fiction', 'Novels')), 'books')
        self.assertEqual(page_style_for(tree('Home', 'Kitchen', 'Pans')), 'standard')
        self.assertEqual(page_style_for(None), 'standard')

    def test_a_set_style_wins_and_lower_levels_override(self):
        self.assertEqual(page_style_for(tree('Home', 'Kitchen', 'Pans', ('grocery', '', ''))), 'grocery')
        self.assertEqual(page_style_for(tree('Food', 'Gadgets', 'Blenders', ('grocery', 'electronics', ''))), 'electronics')
        self.assertEqual(page_style_for(tree('Fashion', 'Men', 'Watches', ('', '', 'standard'))), 'standard')

    def test_words_inside_other_words_do_not_match(self):
        self.assertEqual(page_style_for(tree('Home', 'Chat devices', 'Thatch')), 'standard')


class ConditionAndPageTests(CardFixtures):

    def test_card_shows_renewed_and_used_but_not_new(self):
        renewed = self.product('Card Laptop', product_type='renewed')
        used = self.product('Card Camera', product_type='used')
        new = self.product('Card Phone')
        got = cards.card_extras([renewed.pk, used.pk, new.pk])
        self.assertEqual((got[renewed.pk]['condition'], got[used.pk]['condition'], got[new.pk]['condition']),
                         ('renewed', 'used', None))

    def test_product_page_carries_condition_and_page_style(self):
        main = Main_Category.objects.create(title='Computers & Accessories')
        sub = Sub_Category.objects.create(title='2 in 1 Laptops',
                                          category=Category.objects.create(title='Laptops', main_category=main))
        laptop = self.product('Card EliteBook', product_type='renewed', sub_category=sub)
        res = APIClient().get(f'/api/v1/product/{laptop.sku}/{laptop.slug}/')
        self.assertEqual(res.status_code, 200, res.content[:300])
        self.assertEqual(res.data['page_style'], 'electronics')
        self.assertEqual(res.data['product']['product_type'], 'renewed')

    def test_old_condition_values_are_refused(self):
        p = self.product('Card Old')
        p.product_type = 'grocery'
        with self.assertRaises(Exception):
            p.full_clean(exclude=['image', 'sku', 'pid', 'slug'])
