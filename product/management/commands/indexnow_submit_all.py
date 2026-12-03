"""
Announce every storefront sitemap page to IndexNow (Bing) once.
Run after setting INDEXNOW_KEY in production; after that, product saves are
announced automatically (product/indexnow.py).

    python manage.py indexnow_submit_all            # send
    python manage.py indexnow_submit_all --dry-run  # only count
"""
from django.core.management.base import BaseCommand

from product import indexnow


class Command(BaseCommand):
    help = 'Send every storefront sitemap URL to IndexNow (Bing).'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Count the URLs without sending.')

    def handle(self, *args, dry_run=False, **options):
        if not indexnow.enabled():
            self.stderr.write('IndexNow is off: set INDEXNOW_KEY, and FRONTEND_BASE_URL to the https storefront.')
            return
        if dry_run:
            self.stdout.write(f'{len(indexnow.all_paths())} URL(s) would be sent.')
            return
        sent = indexnow.submit_all()
        self.stdout.write(self.style.SUCCESS(f'IndexNow accepted {sent} URL(s).') if sent
                          else self.style.ERROR('IndexNow accepted nothing; see the log (403 = key file not live yet).'))
