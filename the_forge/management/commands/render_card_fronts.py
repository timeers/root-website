"""Re-render the fronts of Card Builder cards whose design or artwork changed.

A built card's front image is only redrawn when the card is saved. After new or
edited artwork (the_keep/static/card_builder/deck/) or a renderer change, this
brings every built card's front up to date, Keep and Forge alike, without each
card being saved by hand. Cards whose front was uploaded by hand (no
design_fingerprint) are left alone.

    python manage.py render_card_fronts [--dry-run]
"""
from django.core.management.base import BaseCommand

from the_forge.models import ForgedCard
from the_keep.models import Card
from the_keep.services.card_builder import card_icons, design_fingerprint, refresh_card_image


class Command(BaseCommand):
    help = "Re-render built cards' fronts whose design or artwork has changed."

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Only count the stale cards.')

    def handle(self, *args, dry_run=False, **options):
        total = 0
        for model in (Card, ForgedCard):
            cards = (model.objects.exclude(design=None).exclude(design_fingerprint='')
                     .prefetch_related('design_images'))
            stale = 0
            for card in cards:
                images = {image.key: image for image in card.design_images.all()}
                with card_icons(card):   # its faction's custom icons count in its fingerprint
                    current = design_fingerprint(card.design, images) == card.design_fingerprint
                if current:
                    continue
                stale += 1
                if not dry_run:
                    refresh_card_image(card, images)
            total += stale
            self.stdout.write(f'{model.__name__}: {stale} stale front(s)'
                              f'{"" if dry_run else " re-rendered"}.')
        self.stdout.write(f'{total} in all.')
