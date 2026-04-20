from django.core.management.base import BaseCommand

from apps.core.category_seed import seed_category_products


class Command(BaseCommand):
    help = "Seed sample products arranged under structured top-level categories."

    def handle(self, *args, **options):
        summary = seed_category_products()
        self.stdout.write(self.style.SUCCESS(f"Category product seed complete: {summary}"))
