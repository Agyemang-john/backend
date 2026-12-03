"""
Homepage category cards (core/home_categories.py): shoppable only, rotating by
slot, varied, titled after their content, and personal for shoppers with history.

Run with:  DB_HOST=localhost python manage.py test core.tests_home_categories --keepdb
"""
from datetime import timedelta

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from core import home_categories as hc
from order.models import Cart, CartItem
from product.models import (Brand, Category, Collection, Main_Category, Occasion, OccasionSection, Product,
                            RecentlyViewedProduct, Sub_Category)
from product.test_cards import CardFixtures
from userauths.models import User

URL = '/api/home/categories/'
MIXED = set(hc.MIXED_TITLES)


class HomeCategoryTests(CardFixtures):

    def setUp(self):
        super().setUp()
        Sub_Category.objects.filter(pk=self.sub.pk).update(image='subcategory/card.jpg')
        Category.objects.filter(pk=self.sub.category_id).update(image='category/card.jpg')
        Brand.objects.filter(pk=self.brand.pk).update(image='brands/card.jpg')
        main = Main_Category.objects.create(title='Home Main')
        self.cats, self.subs, self.brands = [], [], []
        # 6 departments x 2 sub-categories, one brand per sub-category, all stocked.
        for c in range(6):
            cat = Category.objects.create(title=f'Dept {c}', slug=f'dept-{c}', main_category=main,
                                          image=f'category/{c}.jpg')
            self.cats.append(cat)
            for s in range(2):
                sub = Sub_Category.objects.create(title=f'Sub {c}-{s}', slug=f'sub-{c}-{s}', category=cat,
                                                  image=f'subcategory/{c}-{s}.jpg')
                brand = Brand.objects.create(title=f'Brand {c}-{s}', slug=f'brand-{c}-{s}', image=f'brands/{c}-{s}.jpg')
                self.subs.append(sub)
                self.brands.append(brand)
                self.product(f'P {c}-{s}', sub_category=sub, brand=brand, trending_score=float(10 * c + s))
        # Nothing to buy here: never shown.
        self.empty_sub = Sub_Category.objects.create(title='Empty', slug='empty', category=self.cats[0],
                                                     engagement_score=1e6, image='subcategory/e.jpg')
        self.sold_out = Sub_Category.objects.create(title='Sold out', slug='sold-out', category=self.cats[0],
                                                    image='subcategory/s.jpg')
        self.product('Gone', sub_category=self.sold_out, total_quantity=0, trending_score=1e6)
        # Hot but not presentable: a catch-all brand and a sub-category without a picture.
        self.others = Brand.objects.create(title='Others', slug='others', image='brands/others.jpg')
        self.no_pic = Sub_Category.objects.create(title='No picture', slug='no-pic', category=self.cats[1])
        self.product('Hot', sub_category=self.no_pic, brand=self.others, trending_score=1e5)
        cache.clear()

    def fashion_department(self):
        """A department with enough sub-categories and brands for a spotlight."""
        main = Main_Category.objects.first()
        dept = Category.objects.create(title='Fashion Wear', slug='fashion-wear', main_category=main,
                                       image='category/f.jpg', page_style='fashion')
        for i in range(4):
            sub = Sub_Category.objects.create(title=f'Fashion {i}', slug=f'fashion-{i}', category=dept,
                                              image=f'subcategory/f{i}.jpg')
            brand = Brand.objects.create(title=f'Label {i}', slug=f'label-{i}', image=f'brands/l{i}.jpg')
            self.product(f'F {i}', sub_category=sub, brand=brand, trending_score=500.0)
        cache.clear()
        return dept

    def test_only_shoppable_presentable_and_full(self):
        for slot in range(20):
            ids = hc.rotation('sub', slot)
            self.assertEqual(len(ids), 4)
            for hidden in (self.empty_sub, self.sold_out, self.no_pic):
                self.assertNotIn(hidden.id, ids)
            brands = hc.rotation('brand', slot)
            self.assertEqual(len(brands), 4)
            self.assertNotIn(self.others.id, brands)
            self.assertEqual(len(hc.rotation('cat', slot)), 4)

    def test_same_within_a_slot_and_rotates_across_slots(self):
        self.assertEqual(hc.rotation('sub', 7), hc.rotation('sub', 7))
        seen = set()
        for slot in range(40):
            seen.update(hc.rotation('sub', slot))
        self.assertGreaterEqual(len(seen), 9)

    def test_mixed_card_takes_one_per_department(self):
        for slot in range(20):
            parents = Sub_Category.objects.filter(pk__in=hc.rotation('sub', slot)).values_list('category_id', flat=True)
            self.assertEqual(len(set(parents)), 4)

    def test_titles_change_with_the_slot(self):
        titles = {hc._shared_plan(slot)['sub'][0]['key'] for slot in range(30)}
        self.assertGreater(len(titles), 1)
        self.assertTrue(titles <= MIXED)   # no department has 4 sub-categories here

    def test_department_spotlight_titles_and_brands_follow_it(self):
        dept = self.fashion_department()
        fashion_subs = set(Sub_Category.objects.filter(category=dept).values_list('id', flat=True))
        fashion_brands = set(Brand.objects.filter(slug__startswith='label-').values_list('id', flat=True))
        spotlights = 0
        for slot in range(0, 40, 2):
            plan = hc._shared_plan(slot)
            title, ids = plan['sub']
            if title['vars'].get('dept') != 'Fashion Wear':
                continue
            spotlights += 1
            self.assertIn(title['key'], set(hc.DEPT_TITLES) | {'home.t.style.fashion'})
            self.assertEqual(set(ids), fashion_subs)
            self.assertEqual(plan['brand'][0], {'key': 'home.t.topBrandsIn', 'vars': {'dept': 'Fashion Wear'}})
            self.assertEqual(set(plan['brand'][1]), fashion_brands)
            self.assertNotIn(dept.id, plan['cat'][1])     # not repeated in the departments card
        self.assertGreater(spotlights, 0)
        for slot in range(1, 20, 2):                       # odd slots mix departments
            self.assertIn(hc._shared_plan(slot)['sub'][0]['key'], MIXED)

    def test_live_occasion_takes_the_first_card(self):
        today = timezone.localdate()
        occ = Occasion.objects.create(title='Christmas', slug='christmas',
                                      start_date=today - timedelta(days=3), end_date=today + timedelta(days=3))
        col = Collection.objects.create(slug='xmas-gifts', title='Gifts')
        col.auto_sub_categories.set(self.subs[:3])
        OccasionSection.objects.create(occasion=occ, title='Gifts', collection=col)
        title, ids = hc._shared_plan(5)['sub']
        self.assertIn(title['key'], {'home.t.readyFor', 'home.t.shopOccasion'})
        self.assertEqual(title['vars'], {'name': 'Christmas'})
        self.assertEqual(set(ids[:3]), {s.id for s in self.subs[:3]})
        self.assertEqual(len(ids), 4)
        # Finished occasions don't (from the next slot: a slot's cards are fixed).
        Occasion.objects.filter(pk=occ.pk).update(end_date=today - timedelta(days=1))
        self.assertEqual(hc._shared_plan(5)['sub'][0]['vars'], {'name': 'Christmas'})
        self.assertIn(hc._shared_plan(7)['sub'][0]['key'], MIXED)

    def test_country_only_occasions_stay_off_the_shared_cards(self):
        from address.models import Country
        today = timezone.localdate()
        occ = Occasion.objects.create(title='Independence Day', slug='independence',
                                      start_date=today - timedelta(days=1), end_date=today + timedelta(days=1))
        country = Country.objects.first() or Country.objects.create(name='Ghana', code='GH')
        occ.countries.add(country)
        col = Collection.objects.create(slug='gh-picks', title='Picks')
        col.auto_sub_categories.set(self.subs[:3])
        OccasionSection.objects.create(occasion=occ, title='Picks', collection=col)
        self.assertIn(hc._shared_plan(5)['sub'][0]['key'], MIXED)
        res = APIClient().get(URL, HTTP_X_COUNTRY=country.code)
        self.assertIn(res.data['cards'][0]['title']['key'], MIXED)

    def test_a_slot_keeps_its_cards_when_scores_refresh(self):
        slot = 11
        before = hc._shared_plan(slot)
        # Scores change a lot mid-slot (the 10-minute stats refresh)...
        Product.objects.update(trending_score=0)
        Product.objects.filter(sub_category=self.subs[0]).update(trending_score=1e6)
        cache.delete_many(['home_cat_stats_v2'] + [f'home_cat_scored_v2:{l}' for l in ('sub', 'brand', 'cat')])
        # ...but the cards shown during this slot don't.
        self.assertEqual(hc._shared_plan(slot), before)

    def test_guest_gets_exactly_what_the_page_rendered(self):
        index = APIClient().get('/api/index/').data
        Product.objects.update(trending_score=0)          # scores refresh in between
        cache.delete_many(['home_cat_stats_v2'] + [f'home_cat_scored_v2:{l}' for l in ('sub', 'brand', 'cat')])
        cards = APIClient().get(URL).data['cards']
        for card, name in zip(cards, ('subcategories', 'brands', 'popular_categories')):
            self.assertEqual([i['id'] for i in card['items']], [i['id'] for i in index[name]])
            self.assertEqual(card['title'], index['card_titles'][name])

    def test_index_carries_the_lists_and_their_titles(self):
        res = APIClient().get('/api/index/')
        self.assertEqual(res.status_code, 200)
        plan = hc._shared_plan(hc.current_slot())
        self.assertEqual([s['id'] for s in res.data['subcategories']], plan['sub'][1])
        self.assertEqual(res.data['card_titles']['subcategories'], plan['sub'][0])
        self.assertEqual(set(res.data['card_titles']), {'subcategories', 'brands', 'popular_categories'})

    def test_guest_without_history_gets_the_shared_cards(self):
        res = APIClient().get(URL)
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.data['personalized'])
        self.assertFalse(res.data['recently_viewed'])
        self.assertEqual([c['type'] for c in res.data['cards']], ['category', 'brand', 'cp'])
        self.assertTrue(all(len(c['items']) == 4 for c in res.data['cards']))
        self.assertTrue(all(c['title']['key'].startswith('home.t.') for c in res.data['cards']))

    def shopper(self, n):
        user = User.objects.create_user('Ama', 'Shopper', f'home-{n}@example.com', f'+23320555{n:04d}', 'Str0ng!Passw0rd')
        api = APIClient()
        api.force_authenticate(user)
        return user, api

    def test_signed_in_shopper_sees_their_interests_first(self):
        shopper, api = self.shopper(1)
        low_a, low_b = self.subs[0], self.subs[1]          # least trending department
        RecentlyViewedProduct.objects.create(user=shopper, product=Product.objects.get(sub_category=low_a))
        cart = Cart.objects.create(user=shopper)
        CartItem.objects.create(cart=cart, product=Product.objects.get(sub_category=low_b), quantity=1)

        data = api.get(URL).data
        self.assertTrue(data['personalized'])
        self.assertTrue(data['recently_viewed'])
        subs, brands, cats = data['cards']
        self.assertIn(subs['title']['key'], set(hc.KEEP_TITLES))
        self.assertEqual([i['id'] for i in subs['items']][:2], [low_b.id, low_a.id])   # cart counts more
        self.assertEqual(brands['title']['key'], 'home.t.brandsForYou')
        self.assertEqual(brands['items'][0]['id'], self.brands[1].id)
        self.assertEqual(cats['title']['key'], 'home.t.exploreMore')
        self.assertNotIn(self.cats[0].id, [i['id'] for i in cats['items']])
        self.assertEqual(len(cats['items']), 4)

    def test_one_interest_is_named_in_the_titles(self):
        shopper, api = self.shopper(2)
        viewed = Product.objects.get(sub_category=self.subs[4])
        RecentlyViewedProduct.objects.create(user=shopper, product=viewed)
        subs, brands, _ = api.get(URL).data['cards']
        self.assertEqual(subs['title'], {'key': 'home.t.becauseViewed', 'vars': {'product': viewed.title}})
        ids = [i['id'] for i in subs['items']]
        self.assertEqual(ids[:2], [self.subs[4].id, self.subs[5].id])   # same department
        self.assertEqual(len(ids), 4)
        self.assertEqual(brands['title'], {'key': 'home.t.brandsLike', 'vars': {'brand': 'Brand 2-0'}})
        self.assertEqual([i['id'] for i in brands['items']][:2], [self.brands[4].id, self.brands[5].id])

    def test_long_product_names_are_shortened(self):
        shopper, api = self.shopper(3)
        Product.objects.filter(sub_category=self.subs[4]).update(title='A' * 80)
        RecentlyViewedProduct.objects.create(user=shopper, product=Product.objects.get(sub_category=self.subs[4]))
        title = api.get(URL).data['cards'][0]['title']['vars']['product']
        self.assertEqual(len(title), hc.TITLE_CHARS)
        self.assertTrue(title.endswith('…'))

    def test_cart_only_shopper_has_no_recently_viewed(self):
        shopper, api = self.shopper(5)
        cart = Cart.objects.create(user=shopper)
        CartItem.objects.create(cart=cart, product=Product.objects.get(sub_category=self.subs[2]), quantity=1)
        data = api.get(URL).data
        self.assertTrue(data['personalized'])
        self.assertFalse(data['recently_viewed'])

    def test_interest_that_sold_out_is_skipped(self):
        shopper, api = self.shopper(4)
        RecentlyViewedProduct.objects.create(user=shopper, product=Product.objects.get(title='Gone'))
        data = api.get(URL).data
        self.assertNotIn(self.sold_out.id, [i['id'] for i in data['cards'][0]['items']])
        self.assertFalse(data['personalized'])

    def test_query_count_is_small(self):
        hc._shared_plan(hc.current_slot())   # warm the shared cache
        with CaptureQueriesContext(connection) as ctx:
            APIClient().get(URL)
        # Occasions + their sections, maybe the spotlight department, and one per card.
        self.assertLessEqual(len(ctx.captured_queries), 6)
