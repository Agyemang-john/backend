from django.apps import AppConfig


class PaymentsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'payments'

    def ready(self):
        from django.db.models.signals import post_delete, post_save

        from .entitlements import forget_plan_tiers
        from .models import SubscriptionPlan

        # Stores get their plan plus what lower tiers include (entitlements.with_lower_tiers):
        # recompute that as soon as a plan changes.
        def plans_changed(**kwargs):
            forget_plan_tiers()

        post_save.connect(plans_changed, sender=SubscriptionPlan, weak=False,
                          dispatch_uid='payments.plans_changed.save')
        post_delete.connect(plans_changed, sender=SubscriptionPlan, weak=False,
                            dispatch_uid='payments.plans_changed.delete')
