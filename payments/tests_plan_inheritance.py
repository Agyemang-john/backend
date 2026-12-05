"""
Higher plans include everything lower plans include (payments/entitlements.with_lower_tiers).

Run with:  DB_HOST=localhost python manage.py test payments.tests_plan_inheritance --keepdb
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from payments import entitlements
from payments.models import SubscriptionPlan, VendorSubscription
from vendor.models import Vendor
from vendor.tests_operations import TEST_SETTINGS, make_user


@override_settings(**TEST_SETTINGS)
class PlanInheritanceTests(TestCase):

    def setUp(self):
        cache.clear()
        for target in ('vendor.models.send_vendor_approval_email.delay', 'vendor.models.send_vendor_sms.delay'):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        SubscriptionPlan.objects.all().delete()
        plan = lambda **kw: SubscriptionPlan.objects.create(price=Decimal('10'), **kw)
        self.free = plan(name='Free', tier='free', max_products=10)
        self.basic = plan(name='Basic', tier='basic', max_products=100, can_bulk_edit=True,
                          listing_assistant_monthly_limit=30)
        # Pro has bulk upload and the API; Enterprise was set up without them by mistake.
        self.pro = plan(name='Pro', tier='pro', max_products=500, can_access_bulk_upload=True, can_use_api=True,
                        broadcast_sms_monthly_limit=300, commission_rate=Decimal('8.00'))
        self.enterprise = plan(name='Enterprise', tier='enterprise', max_products=5000,
                               broadcast_sms_monthly_limit=100, commission_rate=Decimal('6.00'))
        self.vendor = self.store(self.enterprise)

    def store(self, plan, n=1):
        vendor = Vendor.objects.create(name=f'Shop {n}', user=make_user(n), email=f'shop{n}@example.com',
                                       contact=f'+23355000{n:04d}', is_approved=True, status='VERIFIED')
        VendorSubscription.objects.create(vendor=vendor, plan=plan, status='active',
                                          end_date=timezone.now() + timedelta(days=30))
        return vendor

    def test_enterprise_gets_everything_pro_and_basic_have(self):
        self.assertTrue(entitlements.has_feature(self.vendor, 'can_access_bulk_upload'))
        self.assertTrue(entitlements.has_feature(self.vendor, 'can_use_api'))
        self.assertTrue(entitlements.has_feature(self.vendor, 'can_bulk_edit'))
        plan = entitlements.plan_for_vendor(self.vendor)
        self.assertEqual(plan.name, 'Enterprise')
        self.assertEqual(plan.broadcast_sms_monthly_limit, 300)      # the higher allowance wins
        self.assertEqual(plan.max_products, 5000)                     # its own, higher one stays
        self.assertEqual(plan.listing_assistant_monthly_limit, 30)
        self.assertEqual(plan.commission_rate, Decimal('6.00'))       # money terms are the plan's own

    def test_permission_gates_use_it(self):
        from payments.subscription_permissions import require_feature
        request = mock.Mock(user=mock.Mock(is_authenticated=True, current_vendor=self.vendor))
        self.assertTrue(require_feature('can_access_bulk_upload')().has_permission(request, None))

    def test_lower_plans_do_not_get_higher_features(self):
        basic_store = self.store(self.basic, n=2)
        self.assertFalse(entitlements.has_feature(basic_store, 'can_access_bulk_upload'))
        self.assertEqual(entitlements.plan_for_vendor(basic_store).broadcast_sms_monthly_limit, 0)

    def test_inactive_plans_are_ignored(self):
        SubscriptionPlan.objects.filter(pk=self.pro.pk).update(is_active=False)
        entitlements.forget_plan_tiers()
        self.assertFalse(entitlements.has_feature(self.vendor, 'can_use_api'))

    def test_editing_a_plan_applies_at_once(self):
        self.assertFalse(entitlements.has_feature(self.vendor, 'can_take_deposits'))
        self.basic.can_take_deposits = True
        self.basic.save()                                             # signal clears the cached tiers
        self.assertTrue(entitlements.has_feature(self.store(self.enterprise, n=3), 'can_take_deposits'))

    def test_the_merged_plan_is_never_saved(self):
        plan = entitlements.plan_for_vendor(self.vendor)
        with self.assertRaises(RuntimeError):
            plan.save()
        self.enterprise.refresh_from_db()
        self.assertFalse(self.enterprise.can_access_bulk_upload)
