"""Move each custom inline icon (CustomInlineImage) from its FactionSheet to its
ForgedFaction: the icons now belong to the faction, so its cards (the Card
Builder) can use them as well as its faction board.

Run once on each environment, straight after the migration that adds
CustomInlineImage.faction:

    python manage.py makemigrations && python manage.py migrate
    python manage.py move_custom_inline_images

It's safe to run again (an icon already on its faction is left alone). An icon
whose faction already has an icon in the same slot is reported and left as it
is. Until it has run, inline_images.faction_custom_images still finds the
sheet-only icons, so nothing goes missing in between.
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from the_forge.models import CustomInlineImage


class Command(BaseCommand):
    help = "Move custom inline icons from their FactionSheet to its ForgedFaction."

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Only count what would move.')

    def handle(self, *args, dry_run=False, **options):
        already = CustomInlineImage.objects.filter(faction__isnull=False).count()
        pending = (CustomInlineImage.objects.filter(faction__isnull=True, sheet__isnull=False)
                   .select_related('sheet').order_by('sheet_id', 'slot'))
        moved, clashes = 0, []
        with transaction.atomic():
            for ci in pending:
                faction_id = ci.sheet.faction_id
                clash = (CustomInlineImage.objects.filter(faction_id=faction_id, slot=ci.slot)
                         .exclude(pk=ci.pk).exists())
                if clash:
                    clashes.append(ci)
                    continue
                if not dry_run:
                    # .update(): no save() side effects (the image resize).
                    CustomInlineImage.objects.filter(pk=ci.pk).update(faction_id=faction_id)
                moved += 1
            if dry_run:
                transaction.set_rollback(True)
        orphans = CustomInlineImage.objects.filter(faction__isnull=True, sheet__isnull=True).count()

        verb = 'would move' if dry_run else 'moved'
        self.stdout.write(f'{moved} icon(s) {verb} to their faction; {already} already on one.')
        for ci in clashes:
            self.stdout.write(self.style.WARNING(
                f'  Left on its sheet: "{ci.name}" (pk {ci.pk}, slot {ci.slot}): '
                f'its faction already has an icon in that slot.'))
        if orphans:
            self.stdout.write(self.style.WARNING(f'{orphans} icon(s) have neither a faction nor a sheet.'))
