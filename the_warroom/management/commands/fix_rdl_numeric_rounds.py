from django.core.management.base import BaseCommand
from django.db import transaction

from the_warroom.models import Game, Stage
from the_warroom.services.root_league_api import (
    LEAGUE_ROUND_NAME_RE, _league_rounds, _league_tournament,
    find_league_round_name, find_prefix_stage,
)


class Command(BaseCommand):
    help = (
        'Fix RDL rounds/stages named after a bare API tournament id (e.g. "26"): '
        'match each id to its real round name, merge into or rename to that round, '
        'and delete the numeric stages left empty. Dry run unless --apply.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the changes (default is a dry run)')

    def handle(self, *args, **options):
        apply = options['apply']
        tournament = _league_tournament()

        # Always run in a transaction and roll back a dry run, so later ids see
        # earlier fixes (renaming 26 -> LH03 makes LH04 a candidate for 27)
        with transaction.atomic():
            numeric_rounds = sorted(
                (r for r in _league_rounds(tournament).select_related('stage') if (r.name or '').isdigit()),
                key=lambda r: int(r.name),
            )
            if not numeric_rounds:
                self.stdout.write('No numeric RDL rounds found.')

            for numeric_round in numeric_rounds:
                self._fix_round(numeric_round, tournament)

            for stage in Stage.objects.filter(tournament=tournament):
                if stage.name.isdigit() and not stage.rounds.exists():
                    self.stdout.write(f'Delete empty stage "{stage.name}" ({stage.participants.count()} participants)')
                    stage.delete()

            if not apply:
                transaction.set_rollback(True)
                self.stdout.write(self.style.WARNING('Dry run — nothing saved. Re-run with --apply.'))
            else:
                self.stdout.write(self.style.SUCCESS('Done.'))

    def _fix_round(self, numeric_round, tournament):
        tournament_id = numeric_round.name
        game_count = numeric_round.games.count()

        other_rounds = _league_rounds(tournament).exclude(pk=numeric_round.pk)

        # The import may already have mapped this id to its real round (e.g. LH03
        # games imported after deploy), and mapped rounds aren't probe candidates
        target = other_rounds.filter(league_tournament_id=tournament_id).first()
        round_name = target.name if target else find_league_round_name(tournament_id, tournament)
        if not round_name:
            self.stdout.write(self.style.ERROR(
                f'Round "{tournament_id}": no round name matches this API id — skipped'
            ))
            return

        target = target or other_rounds.filter(name=round_name).first()

        if target:
            # Match.round cascades, so a round with matches is never deleted here
            if numeric_round.matches.exists():
                self.stdout.write(self.style.ERROR(
                    f'Round "{tournament_id}" -> {round_name}: has matches, merge it by hand — skipped'
                ))
                return

            Game.objects.filter(round=numeric_round).update(round=target)
            self._move_extra_rounds(numeric_round, target)

            target.league_tournament_id = tournament_id
            target.save(update_fields=['league_tournament_id'])
            numeric_round.delete()
            self.stdout.write(f'Round "{tournament_id}" -> merged {game_count} games into existing {round_name}')
            return

        old_stage = numeric_round.stage
        prefix = LEAGUE_ROUND_NAME_RE.match(round_name).group(1)
        stage = find_prefix_stage(prefix, tournament)

        numeric_round.name = round_name
        numeric_round.league_tournament_id = tournament_id
        if stage:
            numeric_round.stage = stage
            numeric_round.round_number = stage.rounds.count() + 1
            numeric_round.save()
            self.stdout.write(
                f'Round "{tournament_id}" -> renamed to {round_name} ({game_count} games), moved to stage "{stage.name}"'
            )
        else:
            numeric_round.save()
            if old_stage and old_stage.name.isdigit():
                old_stage.name = prefix
                old_stage.save()
            self.stdout.write(
                f'Round "{tournament_id}" -> renamed to {round_name} ({game_count} games), '
                f'stage renamed to "{prefix}"'
            )

    def _move_extra_rounds(self, numeric_round, target):
        """Re-point extra_rounds links at the target, skipping games already counted there."""
        through = Game.extra_rounds.through
        already = set(
            through.objects.filter(round=target).values_list('game_id', flat=True)
        ) | set(Game.objects.filter(round=target).values_list('pk', flat=True))
        links = through.objects.filter(round=numeric_round)
        through.objects.bulk_create([
            through(game_id=link.game_id, round=target)
            for link in links if link.game_id not in already
        ])
        links.delete()
