from dataclasses import dataclass
from datetime import timedelta

from django.db import models, transaction
from django.db.models import Q, Sum, Max, Prefetch, Count, Value
from django.db.models.functions import Coalesce

from django.utils import timezone
from django.utils.translation import gettext_lazy
from django.urls import reverse
from urllib.parse import urlencode
from django.core.validators import MinValueValidator, MaxValueValidator
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError

from the_gatehouse.models import Profile, DiscordGuild, validate_discord_snowflake
from the_gatehouse.utils import NameConvention
from the_keep.models import Deck, Map, Faction, Landmark, Hireling, Vagabond, Tweak, StatusChoices
from the_keep.utils import delete_old_image


@dataclass
class EditPermission:
    allowed: bool
    reason: str = None
    def __bool__(self):
        return self.allowed
    @property
    def reason_label(self):
        labels = {
            'recorder': 'Recorder Actions',
            'participant': 'Match Participant Actions',
            'group_moderator': 'Group Moderator Actions',
            'organizer': 'Organizer Actions',
            'admin': 'Admin Actions',
        }
        return labels.get(self.reason, '')

class PlatformChoices(models.TextChoices):
    TTS = 'Tabletop Simulator'
    # HRF = 'hrf.com' # :(
    DWD = 'Root Digital'
    IRL = 'In Person'
    # ETC = 'Other'

class AssetModeChoices(models.IntegerChoices):
    OPEN = 1, 'Open Assets'           # Any asset can be used
    OFFICIAL = 2, 'Official Only'      # All official content included automatically
    SELECTED = 3, 'Selected Only'      # Only specifically selected assets


class FormatChoices(models.TextChoices):
    SINGLE_ELIM = 'Single Elimination', 'Single Elimination'
    DOUBLE_ELIM = 'Double Elimination', 'Double Elimination'
    SWISS = 'Swiss', 'Swiss'
    ROUND_ROBIN = 'Round Robin', 'Round Robin'
    POOL_PLAY = 'Pool Play', 'Pool Play'
    CUSTOM = 'Custom', 'Custom'

class VideoPlatformChoices(models.TextChoices):
    YOUTUBE = 'youtube', 'YouTube'
    TWITCH = 'twitch', 'Twitch'

class GameQuerySet(models.QuerySet):
    def only_official_components(self):
        return self.filter(official=True)
        # return self.exclude(
        #     Q(efforts__faction__official=False) |
        #     Q(efforts__vagabond__official=False) |
        #     Q(deck__official=False) |
        #     Q(map__official=False) |
        #     Q(hirelings__official=False) |
        #     Q(landmarks__official=False)
        # )

    def counting_for_round(self, round):
        """Games that count toward a round, via the primary FK or an extra round."""
        return self.filter(Q(round=round) | Q(extra_rounds=round)).distinct()

    def counting_for_stage(self, stage):
        """Games that count toward a stage, via the primary FK or an extra round."""
        return self.filter(Q(round__stage=stage) | Q(extra_rounds__stage=stage)).distinct()

    def counting_for_tournament(self, tournament):
        """Games that count toward a tournament, via the primary FK or an extra round.

        Only the ``__stage__tournament`` path is used (the direct ``round__tournament``
        path is no longer used). Counting-only: this does NOT imply bracket/match/
        grouping participation in the extra round's tournament.
        """
        return self.filter(
            Q(round__stage__tournament=tournament)
            | Q(extra_rounds__stage__tournament=tournament)
        ).distinct()

    def counting_for_elo_system(self, elo_system):
        """Games structurally attached to an elo system, via the primary FK or an
        extra round. Structural only -- says nothing about rating eligibility."""
        return self.filter(game_counts_for_elo_system_q(elo_system)).distinct()

    def eligible_for_elo_system(self, elo_system):
        """Games this system actually rates: structurally attached AND eligible."""
        return self.filter(
            game_counts_for_elo_system_q(elo_system), elo_eligibility_q(elo_system)
        ).distinct()


def game_counts_for_round_q(round):
    """Q on Game matching its primary or extra round."""
    return Q(round=round) | Q(extra_rounds=round)


def game_counts_for_stage_q(stage):
    """Q on Game matching a stage via its primary or extra round."""
    return Q(round__stage=stage) | Q(extra_rounds__stage=stage)


def game_counts_for_tournament_q(tournament):
    """Q on Game matching a tournament via its primary or extra round."""
    return Q(round__stage__tournament=tournament) | Q(extra_rounds__stage__tournament=tournament)


def game_counts_for_elo_system_q(elo_system):
    """Q on Game matching an elo system via its primary or extra round's tournament."""
    return (Q(round__stage__tournament__elo_system=elo_system)
            | Q(extra_rounds__stage__tournament__elo_system=elo_system))


def elo_eligibility_q(elo_system):
    """Q for the rating-eligibility predicate: final, not a test match, in bounds.

    The single source of truth for "this system rates this game", shared by the
    rating engine, the download API's elo_system filter and the Elo games page.
    Mirrors EloSystem.game_is_eligible() row for row -- change both together.
    """
    return Q(final=True, test_match=False,
             cached_player_count__gte=elo_system.min_players,
             cached_player_count__lte=elo_system.max_players)


def effort_counts_for_round_q(round, prefix='game'):
    """Q matching efforts whose game counts toward a round (primary or extra)."""
    return Q(**{f'{prefix}__round': round}) | Q(**{f'{prefix}__extra_rounds': round})


def effort_counts_for_stage_q(stage, prefix='game'):
    """Q matching efforts whose game counts toward a stage (primary or extra)."""
    return (Q(**{f'{prefix}__round__stage': stage})
            | Q(**{f'{prefix}__extra_rounds__stage': stage}))


def effort_counts_for_tournament_q(tournament, prefix='game'):
    """Q matching efforts whose game counts toward a tournament (primary or extra)."""
    return (Q(**{f'{prefix}__round__stage__tournament': tournament})
            | Q(**{f'{prefix}__extra_rounds__stage__tournament': tournament}))


def effort_counts_for_elo_system_q(elo_system, prefix='game'):
    """Q matching efforts whose game counts toward an elo system (primary or extra)."""
    return (Q(**{f'{prefix}__round__stage__tournament__elo_system': elo_system})
            | Q(**{f'{prefix}__extra_rounds__stage__tournament__elo_system': elo_system}))


class TournamentQuerySet(models.QuerySet):
    def open(self):
        """Return tournaments that are still open (end_date is null or in the future)"""
        return self.filter(
            Q(end_date__isnull=True) | Q(end_date__gt=timezone.now().date())
        )

    def is_available(self):
        """Filter for available tournaments."""
        now = timezone.now().date()
        return self.exclude(
            Q(is_active=False) |
            Q(status=CompetitionStatus.COMPLETED) |
            Q(start_date__gt=now) |
            Q(end_date__lt=now)
        )

    def not_available(self):
        """Filter for unavailable tournaments."""
        now = timezone.now().date()
        return self.filter(
            Q(is_active=False) |
            Q(status=CompetitionStatus.COMPLETED) |
            Q(start_date__gt=now) |
            Q(end_date__lt=now)
        )


class RoundQuerySet(models.QuerySet):
    def open(self):
        """Return rounds that are still open (end_date is null or in the future)"""
        return self.filter(
            Q(end_date__isnull=True) | Q(end_date__gt=timezone.now().date())
        )

    def is_available(self):
        """Filter for available rounds (cascades from stage and tournament)."""
        now = timezone.now().date()
        return self.exclude(
            # Round's own fields
            Q(is_active=False) |
            Q(status=CompetitionStatus.COMPLETED) |
            Q(start_date__gt=now) |
            Q(end_date__lt=now) |
            # Parent stage
            Q(stage__is_active=False) |
            Q(stage__status=CompetitionStatus.COMPLETED) |
            Q(stage__start_date__gt=now) |
            Q(stage__end_date__lt=now) |
            # Parent tournament
            Q(stage__tournament__is_active=False) |
            Q(stage__tournament__status=CompetitionStatus.COMPLETED) |
            Q(stage__tournament__start_date__gt=now) |
            Q(stage__tournament__end_date__lt=now)
        )

    def not_available(self):
        """Filter for unavailable rounds."""
        now = timezone.now().date()
        return self.filter(
            Q(is_active=False) |
            Q(status=CompetitionStatus.COMPLETED) |
            Q(start_date__gt=now) |
            Q(end_date__lt=now)
        )

class CompetitionStatus(models.TextChoices):
    ACTIVE = "Active"
    PENDING = "Pending"
    COMPLETED = "Completed"


def _should_recalculate_status(instance, update_fields, old):
    """Whether save() should rederive status from is_active and dates.

    Skipped for status-only saves (the caller set status deliberately), and
    COMPLETED is sticky: a completed status survives a save that leaves the
    dates and is_active untouched, so editing a description doesn't reopen a
    finished competition. `old` is the stored row (start_date, end_date,
    is_active) or None for an unsaved instance. Mirrors the form's status
    preview (status_toggle_scripts.html), which keeps showing Completed until
    the dates or active state change."""
    if update_fields and 'status' in update_fields and 'is_active' not in update_fields:
        return False
    if instance.status == CompetitionStatus.COMPLETED and old is not None:
        return (old['start_date'], old['end_date'], old['is_active']) != (
            instance.start_date, instance.end_date, instance.is_active)
    return True


# A hidden (stages/rounds disabled) Stage or Round is a pass-through: always
# open, undated, and with no overrides, so only the visible parent governs.
_HIDDEN_LEVEL_VALUES = {
    'start_date': None, 'end_date': None,
    'is_active': True, 'status': CompetitionStatus.ACTIVE,
    'min_players': None, 'max_players': None,
    'game_threshold': None, 'leaderboard_positions': None,
}


def _normalize_hidden(queryset, values):
    """Apply `values` to the rows of `queryset` that differ from them. A
    queryset update, so _recalculate_status can't overwrite the result and no
    save() cascade recurses."""
    differs = Q()
    for field, value in values.items():
        differs |= Q(**{f'{field}__isnull': False}) if value is None else ~Q(**{field: value})
    queryset.filter(differs).update(**values)

ASSET_TYPES = {
    'maps': Map,
    'factions': Faction,
    'decks': Deck,
    'vagabonds': Vagabond,
    'landmarks': Landmark,
    'tweaks': Tweak,
    'hirelings': Hireling,
}

# A configurable Elo rating system that can be assigned to a Tournament. Games in that
# tournament are eligible for the system when they are finalized and their player count
# falls within min_players/max_players. `Local` math is not implemented yet; only the
# external `RootELO` strategy is used for now.
class EloSystem(models.Model):
    class CalculationType(models.TextChoices):
        # Stored value is a simplified lowercase string; second element is the
        # human-readable label (mirrors Tournament.RecordingAccessTypes).
        LOCAL = 'local', 'Local'
        ROOTELO = 'rootelo', 'RootELO'

    class UrlKeySource(models.TextChoices):
        # Which Profile attribute supplies the {key} in player_detail_url_template.
        # CANONICAL keeps the historical behaviour: rdl_cannonical_dwd with its
        # '+' separator swapped to '-' (e.g. 'Tricholome+4276' -> 'Tricholome-4276').
        # The others use the raw attribute value verbatim.
        CANONICAL = 'canonical', 'RDL Canonical DWD'
        SLUG = 'slug', 'Slug'
        DISCORD = 'discord', 'Discord'
        PK = 'pk', 'ID (pk)'

    # --- Identity / cosmetic (changing these never affects ratings) ---
    name = models.CharField(max_length=100)
    slug = models.SlugField(unique=True, null=True, blank=True)
    owner = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name='elo_systems'
    )

    # --- External source (ROOTELO systems only) ---
    # When set, the daily refresh_rootelo_ranks task pulls this feed and upserts
    # EloParticipant rows. Leave blank for LOCAL systems (they're computed here).
    api_url = models.URLField(max_length=300, null=True, blank=True,
                              help_text="Rootelo live_elo JSON feed URL.")
    # {key} is replaced with the player reference chosen by url_key_source.
    player_detail_url_template = models.CharField(
        max_length=300, null=True, blank=True,
        help_text="External player detail page, with {key} placeholder.",
        default="https://tricholome.github.io/rootelo/trends.html?player={key}",
    )
    # Which Profile field the {key} above is drawn from (see UrlKeySource).
    url_key_source = models.CharField(
        max_length=20, choices=UrlKeySource.choices, default=UrlKeySource.CANONICAL,
        help_text="Which player reference the player detail URL uses.",
    )

    # --- ELIGIBILITY fields: change WHICH games are rated. Editing any of these forces a
    #     full-history replay (the set of rated games changes). ---
    calculation_type = models.CharField(
        max_length=20, choices=CalculationType.choices, default=CalculationType.ROOTELO
    )
    min_players = models.PositiveSmallIntegerField(default=2)
    max_players = models.PositiveSmallIntegerField(default=6)

    # --- MATH fields: change HOW MUCH each game moves ratings. Editing any of these forces a
    #     full-history replay (every game's delta changes). ---
    k_factor = models.FloatField(default=40)
    k_provisional = models.FloatField(default=80)
    provisional_games = models.IntegerField(default=10)
    initial_rating = models.FloatField(default=1200)

    # --- Internal bookkeeping (not user-editable) ---
    # When non-null, this system has pending rating changes: the scheduled recompute task
    # replays eligible games from this date_posted forward, then clears the field. Set by
    # mark-dirty signals to min(existing value, earliest affected game's date_posted).
    recompute_from = models.DateTimeField(null=True, blank=True, db_index=True)
    # When this system's ratings last finished calculating: a successful LOCAL
    # replay, or for ROOTELO the feed's updated_at (when RootELO recalculated),
    # falling back to the fetch time when the feed doesn't give a usable one
    # (dry runs and failed fetches don't count). Null until the first one.
    last_calculated_at = models.DateTimeField(null=True, blank=True, editable=False)

    # Field groups — a change to any field in EITHER group requires a full-history replay.
    # A future EloSystem form uses these to warn the user what kind of change they're making:
    #   ELIGIBILITY_FIELDS -> "This changes which games count toward ratings."
    #   MATH_FIELDS        -> "This changes how ratings are calculated for all past games."
    # Both cases -> "Saving will recompute this system's entire rating history."
    ELIGIBILITY_FIELDS = ('calculation_type', 'min_players', 'max_players')
    MATH_FIELDS = ('k_factor', 'k_provisional', 'provisional_games', 'initial_rating')
    RECOMPUTE_FIELDS = ELIGIBILITY_FIELDS + MATH_FIELDS

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        """Canonical URL: the leaderboard tab.

        Returns None when the system has no slug (the field is nullable), so callers
        must guard: {% if elo_system.get_absolute_url %}. Raising NoReverseMatch here
        would break any list page that happens to include an unslugged system."""
        if not self.slug:
            return None
        return reverse('elo-system-home-page', kwargs={'slug': self.slug})

    def game_is_eligible(self, game):
        """True if the game is rateable: finalized, not a test match, and its cached
        player count is within bounds.

        `final` is required so only completed games can be rated, and test matches are
        never rated (the recompute signals skip them). The player-count check uses the
        denormalized count (no per-call effort counting). The queryset-level twin of
        this predicate is elo_eligibility_q() -- change both together."""
        return (
            game.final
            and not game.test_match
            and self.min_players <= game.cached_player_count <= self.max_players
        )

    def mark_dirty_from(self, dt):
        """Lower the recompute_from watermark to dt (earliest affected date). Idempotent.

        Uses a filtered .update() so concurrent marks race safely toward the minimum
        without a lost update. The scheduled recompute task replays from this date."""
        if dt is not None and (self.recompute_from is None or dt < self.recompute_from):
            EloSystem.objects.filter(pk=self.pk).filter(
                Q(recompute_from__isnull=True) | Q(recompute_from__gt=dt)
            ).update(recompute_from=dt)


# A season boundary within one EloSystem. A season is the date interval
# [start_date, next_season.start_date); a game's season is DERIVED from its
# date_posted. Games before the first boundary are "season 0" (the implicit
# preseason); the first EloSeason row is season 1, the next season 2, etc.
# Each row's reset_mode governs the transition INTO the season it represents
# (season 1's row governs the season-0 -> season-1 reset).
class EloSeason(models.Model):
    class ResetMode(models.TextChoices):
        # Mirrors EloSystem.CalculationType: lowercase stored value + label.
        NONE = 'none', 'No Reset'      # label only; ratings carry across the boundary
        SOFT = 'soft', 'Soft Reset'    # seed from prior-season rating, compressed toward mean
        HARD = 'hard', 'Hard Reset'    # everyone back to initial_rating

    elo_system = models.ForeignKey(EloSystem, on_delete=models.CASCADE, related_name='seasons')
    # Inclusive lower bound. DateTime (not Date) so it compares directly against the
    # engine's played_at / date_posted values with no date-vs-datetime ambiguity.
    start_date = models.DateTimeField(db_index=True)
    name = models.CharField(max_length=100, blank=True)  # optional cosmetic label
    reset_mode = models.CharField(
        max_length=20, choices=ResetMode.choices, default=ResetMode.HARD
    )
    # Only used when reset_mode == SOFT. Seed for a player entering the season:
    #   seeded = r + soft_reset_factor * (initial_rating - r)
    # 0.0 = carry rating unchanged, 1.0 = full reset to initial_rating.
    soft_reset_factor = models.FloatField(
        default=0.0, validators=[MinValueValidator(0.0), MaxValueValidator(1.0)]
    )

    class Meta:
        unique_together = ('elo_system', 'start_date')
        ordering = ['elo_system', 'start_date']

    def __str__(self):
        return f'{self.name or self.start_date:%Y-%m-%d} @ {self.elo_system}'


# Current standing for a player in one local Elo system. Rebuilt by the scheduled recompute.
class EloParticipant(models.Model):
    """One row per (elo_system, player). Denormalized current rating for leaderboards."""
    elo_system = models.ForeignKey(EloSystem, on_delete=models.CASCADE, related_name='participants')
    player = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='elo_participations')
    rating = models.FloatField()
    games_played = models.PositiveIntegerField(default=0)
    wins = models.FloatField(default=0)  # float: coalition win counts as 0.5
    updated_at = models.DateTimeField(auto_now=True)  # debugging

    # Rootelo badge display cache (populated for ROOTELO systems by the daily task).
    rank = models.PositiveIntegerField(null=True, blank=True)        # null when unranked
    tier = models.CharField(max_length=30, null=True, blank=True)    # "stag", "unranked", ...
    bg_color = models.CharField(max_length=9, null=True, blank=True)  # "#C686FF" or null
    icon_url = models.URLField(max_length=300, null=True, blank=True)
    win_rate = models.CharField(max_length=10, null=True, blank=True)  # feed string e.g. "88.9%"
    feed_key = models.CharField(max_length=100, null=True, blank=True)  # e.g. 'led_slash-3579'

    class Meta:
        unique_together = ('elo_system', 'player')
        indexes = [models.Index(fields=['elo_system', '-rating'])]  # leaderboard order

    def __str__(self):
        return f'{self.player} @ {self.elo_system}: {self.rating:.0f}'

    @property
    def has_rank(self):
        """True when this participant has a real rank to show. The tile
        supplies a placeholder icon when icon_url is missing."""
        return self.rank is not None

    @property
    def trends_url(self):
        """Trends page for this participant. The {key} in the system's
        player_detail_url_template is drawn from the player field chosen by the system's
        url_key_source. Case is preserved (the trends site's query is case-
        sensitive). For the CANONICAL source, rdl_cannonical_dwd's '+' separator
        becomes '-' (e.g. 'Tricholome+4276' -> 'Tricholome-4276'). Returns None
        when the template or the chosen reference value is missing (e.g. a
        dwd-fallback match has no canonical value, which would be a broken link)."""
        system = self.elo_system
        tmpl = system.player_detail_url_template
        if not tmpl:
            return None

        source = system.url_key_source
        Source = EloSystem.UrlKeySource
        if source == Source.CANONICAL:
            canonical = self.player.rdl_cannonical_dwd
            if not canonical:
                return None
            name, sep, num = canonical.rpartition('+')
            key = f'{name}-{num}' if sep else canonical
        elif source == Source.PK:
            key = self.player.pk
        else:  # SLUG or DISCORD — use the attribute value verbatim
            key = getattr(self.player, source, None)

        if not key:
            return None
        return tmpl.format(key=key)


# History row: the rating change one game produced for one player in one local Elo system.
class EloRating(models.Model):
    elo_system = models.ForeignKey(EloSystem, on_delete=models.CASCADE, related_name='ratings')
    # SET_NULL (not CASCADE): deleting a Game must NOT wipe these rows before the post_delete
    # recompute can run; the forward replay deletes them by played_at instead.
    game = models.ForeignKey('Game', on_delete=models.SET_NULL, null=True, related_name='elo_ratings')
    player = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='elo_ratings')
    rating_before = models.FloatField()
    rating_after = models.FloatField()
    win_credit = models.FloatField(default=0)  # 1.0 solo win, 0.5 coalition, 0 loss
    played_at = models.DateTimeField(db_index=True)  # copied from game.date_posted
    updated_at = models.DateTimeField(auto_now=True)  # debugging

    class Meta:
        constraints = [
            # Partial constraint: uniqueness holds only for real games. Orphaned rows
            # (game=NULL after a delete) are transient and swept by the recompute task.
            models.UniqueConstraint(
                fields=['elo_system', 'game', 'player'],
                condition=Q(game__isnull=False),
                name='uniq_elorating_system_game_player',
            )
        ]
        indexes = [models.Index(fields=['elo_system', 'played_at'])]

    def __str__(self):
        return f'{self.player} {self.rating_before:.0f}->{self.rating_after:.0f} ({self.elo_system})'


# Qualifier standings: the top players of ONE source (an Elo system or a
# Tournament) over a date window. Players with game_threshold games in the window
# are ranked; players with fewer (but at least one) are shown unranked. The
# standings themselves are computed in services/qualifier.py.
class Qualifier(models.Model):
    # Slugs that would be shadowed by a fixed route under qualifier/.
    RESERVED_SLUGS = {'new'}

    name = models.CharField(max_length=100)
    slug = models.SlugField(unique=True, blank=True)
    description = models.TextField(blank=True, help_text='Supports basic Markdown: **bold**, *italic*, links, lists, headings.')
    designer = models.ForeignKey(
        Profile, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='designed_qualifiers',
        help_text='Owner can edit and delete this qualifier.'
    )
    start_date = models.DateField()
    end_date = models.DateField()
    game_threshold = models.PositiveSmallIntegerField(default=5, validators=[MinValueValidator(1)])
    qualifier_places = models.PositiveSmallIntegerField(default=8, validators=[MinValueValidator(1)])

    # Exactly one source is required by clean(). The DB only forbids BOTH, because
    # SET_NULL can legitimately clear a source when it is deleted.
    elo_system = models.ForeignKey(
        EloSystem, on_delete=models.SET_NULL, null=True, blank=True, related_name='qualifiers'
    )
    tournament = models.ForeignKey(
        'Tournament', on_delete=models.SET_NULL, null=True, blank=True, related_name='qualifiers'
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)  # part of the standings cache key

    class Meta:
        ordering = ['-start_date']
        constraints = [
            models.CheckConstraint(
                condition=~(Q(elo_system__isnull=False) & Q(tournament__isnull=False)),
                name='qualifier_single_source',
            )
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        errors = {}
        if bool(self.elo_system_id) == bool(self.tournament_id):
            errors[NON_FIELD_ERRORS] = 'Choose either an ELO system or a tournament.'
        if self.start_date and self.end_date and self.end_date < self.start_date:
            errors['end_date'] = 'End date must be on or after the start date.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = self._unique_slug()
        super().save(*args, **kwargs)

    def _unique_slug(self):
        from django.utils.text import slugify
        base = slugify(self.name)[:40] or 'qualifier'
        slug, n = base, 1
        taken = Qualifier.objects.exclude(pk=self.pk)
        while slug in self.RESERVED_SLUGS or taken.filter(slug=slug).exists():
            n += 1
            slug = f'{base}-{n}'
        return slug

    @property
    def is_elo(self):
        return self.elo_system_id is not None

    @property
    def source(self):
        return self.elo_system if self.is_elo else self.tournament

    def can_edit(self, user):
        """Designer or admin. Takes the user so anonymous viewers are safe."""
        profile = getattr(user, 'profile', None) if user.is_authenticated else None
        if profile is None:
            return False
        return profile.admin or (self.designer_id is not None and profile.pk == self.designer_id)

    def window(self):
        """Aware [start 00:00, day after end 00:00) bounds for Game.date_posted, so
        the whole end day counts."""
        from datetime import datetime, time
        lo = timezone.make_aware(datetime.combine(self.start_date, time.min))
        hi = timezone.make_aware(datetime.combine(self.end_date + timedelta(days=1), time.min))
        return lo, hi

    def get_absolute_url(self):
        return reverse('qualifier-detail', kwargs={'slug': self.slug})

    def get_edit_url(self):
        return reverse('qualifier-update', kwargs={'slug': self.slug})


def first_supported_tab(visible_tabs, supported):
    """First key in ``visible_tabs`` also present in ``supported``, else None.

    ``supported`` is any container of tab keys -- in practice each level's own
    route mapping, so membership means "this level has a page for that tab".
    Round passes a mapping without 'surveys', which is how the missing round
    surveys tab is skipped without a special case.
    """
    for key in visible_tabs:
        if key in supported:
            return key
    return None


# This is a Tournament (or Series). It can be a structured tournament or a loose grouping of playtests to show stats and leaderboards for specific games.
# Currently hidden on the site and not really being used.
class Tournament(models.Model):
    class CoalitionTypes(models.TextChoices):
        NONE = "None"
        ONE = "One"
        ALL = "All"
    class ClassificationTypes(models.TextChoices):
        LEAGUE = "League"
        TOURNAMENT = "Tournament"
        GROUP = "Game Group"
    class RecordingAccessTypes(models.TextChoices):
        MODERATORS = "moderators", "Moderators Only"
        SCHEDULED = "scheduled", "Scheduled Match Players"
        REGISTERED = "registered_players", "Registered Players"
        GUILD = "guild", "Guild Members"
    class RulesPlatformChoices(models.TextChoices):
        GOOGLE = 'google', 'Google Drive'
        DROPBOX = 'dropbox', 'Dropbox'

    # Canonical nav tab keys in default order. Drives the settings form and the
    # per-tab visibility/order passed to the nav headers, so adding a tab here
    # makes it controllable everywhere. 'overview' is included now that it can
    # be hidden and reordered like any other tab.
    NAV_TABS = ['overview', 'leaderboard', 'games', 'bracket', 'players', 'surveys', 'details', 'elo']

    # key -> (url name, kwarg name for this tournament's slug). The surveys page
    # lives in the_tavern and takes `tournament_slug` while every warroom
    # tournament route takes bare `slug`, so the kwarg name travels with the route.
    TAB_URL_NAMES = {
        'overview':    ('tournament-detail', 'slug'),
        'leaderboard': ('tournament-leaderboard-page', 'slug'),
        'games':       ('tournament-games-page', 'slug'),
        'bracket':     ('tournament-bracket-page', 'slug'),
        'players':     ('tournament-roster-page', 'slug'),
        # the_tavern/urls.py -- NOT 'slug'
        'surveys':     ('tournament-surveys', 'tournament_slug'),
        'details':     ('tournament-details-page', 'slug'),
        # Tournament-level only: Stage and Round have no elo tab, so their
        # mappings deliberately omit this key (first_supported_tab skips it).
        'elo':         ('tournament-elo-page', 'tournament_slug'),
    }

    type = "Tournament"
    name = models.CharField(max_length=30, unique=True)
    designer = models.ForeignKey(
        Profile, 
        on_delete=models.SET_NULL, 
        null=True, blank=True, 
        related_name='hosted_tournaments',
        help_text='Owner can update the Series, add new rounds, manage player and assets.'
        )
    moderators = models.ManyToManyField(
        Profile,
        blank=True,
        related_name='moderated_tournaments',
        help_text='Moderators can manage players, stages, rounds, and surveys but cannot edit the Series itself.'
    )
    description = models.TextField(null=True, blank=True, help_text='Supports basic Markdown: **bold**, *italic*, links, lists, headings.')
    rules = models.TextField(null=True, blank=True, help_text='Tournament rules that participants must agree to when registering.')
    rules_link = models.URLField(
        max_length=1000, null=True, blank=True,
        help_text='Optional link to an external rules document. Must be a Google Drive or Dropbox link.'
    )
    rules_platform = models.CharField(
        max_length=10, blank=True,
        choices=RulesPlatformChoices.choices,
        help_text='Auto-detected from rules_link URL.'
    )
    picture = models.ImageField(upload_to='tournaments', null=True, blank=True)

    classification = models.CharField(
        max_length=50,
        choices=ClassificationTypes.choices,
        default=ClassificationTypes.TOURNAMENT,
        help_text='Group: casual game group. League: semi-competitive. Tournament: structured and competitive.'
    )

    default_format = models.CharField(
        max_length=32,
        null=True,
        blank=True,
        choices=FormatChoices.choices,
    )

    # Elo rating system this tournament's games are eligible for (SET_NULL so removing a
    # system doesn't delete tournaments). Eligibility per game also depends on player count.
    elo_system = models.ForeignKey(
        'EloSystem', 
        on_delete=models.SET_NULL, 
        null=True, blank=True, 
        related_name='tournaments',
        help_text='Games from this series will feed into the selected ELO system.'
    )

    # Access & Roster
    guild = models.ForeignKey(DiscordGuild, on_delete=models.SET_NULL, null=True, blank=True, related_name='tournaments', help_text='Link this League with a Guild to allow members to record games')

    # Discord channels in `guild` that this series posts into. Deliberately NOT on any
    # Tournament form — they're guild plumbing, edited by a guild moderator from the Edit
    # Guild page (see TournamentGuildAutomationForm / hx_save_tournament_channels).
    # Snowflake-only, matching every other channel id in the project: a stored name would
    # go stale the moment the channel is renamed, and the cached channel lists already
    # supply names for display.
    results_channel = models.CharField(max_length=32, blank=True, null=True,
                                       validators=[validate_discord_snowflake],
                                       help_text='Discord text channel where submitted game results are announced.')
    schedule_channel = models.CharField(max_length=32, blank=True, null=True,
                                        validators=[validate_discord_snowflake],
                                        help_text='Discord text channel where confirmed match times are announced.')
    game_threads_channel = models.CharField(max_length=32, blank=True, null=True,
                                            validators=[validate_discord_snowflake],
                                            help_text='Discord FORUM channel where a thread is created for each match.')
    # Deliberately NO validate_discord_snowflake: that validator's message is written for
    # a ROLE id ("Copy Role ID"), which would be nonsense on a forum tag. GuildLFGRole.
    # forum_tag_id -- the equivalent field on the working /lfg path -- has none either.
    # Required by forums with Discord's "require tag when posting" flag, which reject any
    # post without applied_tags; validated against the forum's real tags in
    # TournamentGuildAutomationForm.clean().
    game_threads_tag = models.CharField(max_length=32, blank=True, null=True,
                                        help_text='Optional forum tag applied to each created game thread. Required if the forum requires a tag.')
    # Who may claim a match as its moderator with /join as moderator, and where that is
    # announced. Both live here rather than on DiscordGuild because moderation is
    # per-SERIES: one guild can run several, with different people trusted to moderate
    # each. Edited from the Edit Guild page like the channels above, for the same reason
    # -- they only mean anything with a guild linked and the bot in it.
    match_moderator_role = models.CharField(
        max_length=32, blank=True, null=True,
        validators=[validate_discord_snowflake],
        help_text='Discord role whose members can claim a match as its moderator with '
                  '/join as moderator. Leave blank to require approval instead.')
    moderators_channel = models.CharField(
        max_length=32, blank=True, null=True,
        validators=[validate_discord_snowflake],
        help_text='Discord text channel where match moderator signups are announced.')
    thread_message = models.TextField(
        blank=True, null=True,
        help_text=(
            "Optional extra text appended to a match thread's first message when it's "
            "created. Supports {record_link}, {availability_link}, and {rules_link} "
            "placeholders -- each substitutes to a plain link, so wrap it in markdown "
            "yourself for link text, e.g. [record it here]({record_link})."
        ),
    )
    open_roster = models.BooleanField(default=True, help_text='Allow any player to be added to a game. If disabled, only registered players will be available.')
    recording_access = models.CharField(
        max_length=20,
        choices=RecordingAccessTypes.choices,
        default=RecordingAccessTypes.MODERATORS,
        help_text=(
            'Who can record game results. Moderators Only: only admins, owner, and '
            'moderators. Scheduled Match Players: the above, plus players in a scheduled '
            'match can record that match. Registered Players: the above, plus registered '
            'players can record standalone games for rounds. Guild Members: the above, '
            'plus any member of the linked guild can record games for rounds.'
        ),
    )
    # Whether a time has to be CONFIRMED before it is written:
    #
    #   True (default) — NOBODY sets a time on their own say-so. Every /schedule set
    #                    posts a public request that a moderator confirms or
    #                    cancels, including a request made BY a moderator -- they
    #                    just approve their own with one more click.
    #   False          — anyone who passes Match.can_schedule sets the time directly.
    #
    # Moderators used to be exempt, which made this read as "players need approval"
    # rather than "times need confirming", and skipped the second look for the people
    # who schedule most often. Approving is still moderator-only
    # (MOD_SCHEDULE_REASONS); being one no longer exempts you from the step.
    #
    # /schedule poll is NOT gated on this: asking the players to agree is always
    # allowed, and a unanimous roster writes the time itself with no moderator step.
    #
    # Applies under EVERY recording_access tier: scheduling no longer consults that
    # setting (see Match.can_schedule), so there is always a roster to poll.
    require_participant_schedule_confirmation = models.BooleanField(
        default=True,
        verbose_name="Require Player Confirmation for Scheduling",
        help_text=(
            "Require a time to be confirmed before it's set. When on, every time "
            "set with /schedule set waits for a moderator to confirm it — including "
            "a moderator's own. When off, any player in the game can set the time "
            "directly. /schedule poll, which asks every player to agree, works "
            "either way."
        ),
    )
    # Player management handled via TournamentPlayer
    # Use get_players_queryset(), get_waitlist_players_queryset(), get_eliminated_players_queryset()
    publicly_visible = models.BooleanField(default=False)

    # Asset Settings
    asset_mode = models.IntegerField(
        choices=AssetModeChoices.choices,
        default=AssetModeChoices.OPEN,
        help_text='Open: any asset. Official: all official assets. Selected: only chosen assets.'
    )
    include_clockwork = models.BooleanField(default=False)
    show_assets = models.BooleanField(
        default=True,
        help_text="Show the Allowed Assets section on detail pages."
    )

    # Nav tab visibility
    # Legacy field, superseded by `tab_order`. Still written on save and still
    # read by visible_tabs() as a fallback for rows the backfill hasn't reached
    # (see the backfill_tab_order management command). Do not drop it until
    # every row has a tab_order.
    hidden_tabs = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "Deprecated: superseded by tab_order. List of nav tab keys to hide. "
            "Kept as a fallback for tournaments not yet backfilled."
        ),
    )
    tab_order = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "Ordered list of visible nav tab keys, first = landing tab. "
            "Empty means not yet backfilled; visibility then falls back to hidden_tabs."
        ),
    )

    factions = models.ManyToManyField(Faction, blank=True, related_name='tournaments')
    maps = models.ManyToManyField(Map, blank=True, related_name='tournaments')
    decks = models.ManyToManyField(Deck, blank=True, related_name='tournaments')
    hirelings = models.ManyToManyField(Hireling, blank=True, related_name='tournaments')
    landmarks = models.ManyToManyField(Landmark, blank=True, related_name='tournaments')
    tweaks = models.ManyToManyField(Tweak, blank=True, related_name='tournaments')
    vagabonds = models.ManyToManyField(Vagabond, blank=True, related_name='tournaments')

    enforce_player_count = models.BooleanField(default=False)
    max_players = models.PositiveSmallIntegerField(default=4,validators=[MinValueValidator(2)])
    min_players = models.PositiveSmallIntegerField(default=4,validators=[MinValueValidator(2)])

    # Submission Settings
    platform = models.CharField(max_length=20, choices=PlatformChoices.choices, default=None, null=True, blank=True)
    link_required = models.BooleanField(default=False)
    video_link_required = models.BooleanField(default=False)
    box_score_required = models.BooleanField(default=False)

    # Leaderboard Settings
    game_threshold = models.IntegerField(default=0,validators=[MinValueValidator(0)])
    leaderboard_positions = models.IntegerField(default=15, validators=[MinValueValidator(3), MaxValueValidator(30)])

    teams = models.BooleanField(default=False)
    coalition_type = models.CharField(
        max_length=50,
        choices=CoalitionTypes.choices,
        default=CoalitionTypes.ONE
    )

    start_date = models.DateField(
        null=True,
        blank=True,
    )
    end_date = models.DateField(
        null=True,
        blank=True,
        )

    slug = models.SlugField(unique=True, null=True, blank=True)

    use_stages = models.BooleanField(default=False, help_text='Enable if you want multiple stages.')

    is_active = models.BooleanField(
        default=True,
        help_text="Whether this tournament is currently active and visible to users"
    )

    objects = TournamentQuerySet.as_manager()

    status = models.CharField(
        max_length=16,
        choices=CompetitionStatus.choices,
        default=CompetitionStatus.PENDING
    )

    # Denormalized counts for the series home listing (kept in sync
    # asynchronously via signals + update_tournament_counts). The live
    # game_count()/all_player_count() remain the source of truth.
    cached_game_count = models.PositiveIntegerField(default=0)
    cached_player_count = models.PositiveIntegerField(default=0)

    @property
    def is_open(self):
        """Check if tournament is currently open (end_date is null or in the future)"""
        if self.end_date is None:
            return True
        return timezone.now().date() < self.end_date

    def get_effective_status(self):
        """Return own status (tournament has no parent)."""
        return self.status

    def is_available(self):
        """Check if tournament is currently available."""
        if not self.is_active:
            return False
        if self.status == CompetitionStatus.COMPLETED:
            return False
        now = timezone.now().date()
        if self.start_date and now < self.start_date:
            return False
        if self.end_date and now > self.end_date:
            return False
        return True

    def has_started(self):
        """Check if tournament has started."""
        now = timezone.now().date()
        if self.start_date and now < self.start_date:
            return False
        return True

    def has_ended(self):
        """Check if tournament has ended."""
        now = timezone.now().date()
        if self.end_date and now > self.end_date:
            return True
        return False

    def has_permission(self, profile):
        """Check if profile is designer, moderator, or admin."""
        return profile.admin or profile == self.designer or self.moderators.filter(pk=profile.pk).exists()

    def players_can_record_matches(self):
        """Seated players may record their own scheduled match (SCHEDULED, REGISTERED, GUILD)."""
        return self.recording_access in (
            self.RecordingAccessTypes.SCHEDULED,
            self.RecordingAccessTypes.REGISTERED,
            self.RecordingAccessTypes.GUILD,
        )

    def requires_schedule_confirmation(self):
        """True when a proposed time must be confirmed before it is written.

        Read differently by the two scheduling commands:

          /schedule poll — always polls the roster regardless of this flag, and
            writes the time once everyone has confirmed. No moderator step follows.
          /schedule set  — when True, EVERY set becomes a request that ONE MODERATOR
            confirms (never a roster poll -- that is what the poll command is for),
            a moderator's own set included. When False, anyone who passes
            Match.can_schedule writes it directly. See
            discord_interactions._direct_set_allowed.

        Deliberately does NOT consider recording_access -- nor does can_schedule any
        more, so this flag is the only thing deciding whether /schedule set may write
        on the invoker's say-so."""
        return self.require_participant_schedule_confirmation

    def sends_match_reminders(self):
        """True when this series pings players before a match. Requires at least one
        reminder configured AND a guild the bot can post in -- the thread post would
        403 otherwise. Mirrors the gates in remind_upcoming_matches, which filters in
        the queryset rather than calling this (one query beats one per row).

        No rows is the "off" switch, so this tests existence rather than a value --
        0 minutes is a real reminder ("at start time"), not an absent one."""
        return bool(self.guild_id and self.guild.bot_member
                    and self.reminders.exists())

    def players_can_record_standalone(self):
        """Registered players may record standalone games for rounds (REGISTERED, GUILD)."""
        return self.recording_access in (
            self.RecordingAccessTypes.REGISTERED,
            self.RecordingAccessTypes.GUILD,
        )

    def guild_members_can_record(self, profile):
        """Under GUILD access, any member of the linked guild may record games
        for this tournament's rounds, even if not a stage participant."""
        if self.recording_access != self.RecordingAccessTypes.GUILD:
            return False
        if not self.guild_id:
            return False
        return profile.guilds.filter(pk=self.guild_id).exists()

    def visible_tabs(self):
        """Ordered list of visible nav tab keys.

        Rows not yet backfilled (empty tab_order) fall back to the legacy
        hidden_tabs field, so navs look the same between deploy and the
        backfill command running. Falls back again to ['overview'] so a corrupt
        row degrades to a minimal nav instead of raising from landing_tab().
        """
        # Drop unknown keys (e.g. a tab removed from NAV_TABS) but keep order.
        tabs = [k for k in (self.tab_order or []) if k in self.NAV_TABS]
        if tabs:
            return tabs
        hidden = self.hidden_tabs or []
        return [k for k in self.NAV_TABS if k not in hidden] or ['overview']

    def tab_visible(self, key):
        """Whether a nav tab is enabled. Unknown keys are not visible."""
        return key in self.visible_tabs()

    def landing_tab(self):
        """The tab key that this series' canonical URL points at."""
        tabs = self.visible_tabs()
        return tabs[0] if tabs else 'overview'

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        """Canonical URL: always the bare landing page, which renders whichever
        tab is first per the owner's configuration (see tournament_landing_page)."""
        return reverse('tournament-detail', kwargs={'slug': self.slug})

    def get_settings_url(self):
        return reverse('tournament-settings', kwargs={'slug': self.slug})

    def get_schedule_url(self):
        return reverse('tournament-schedule-page', kwargs={'slug': self.slug})

    def _is_simple_matches_mode(self):
        """True when there is no bracket to lay out: no stages, and the single
        hidden stage has no rounds. The 'Bracket' tab is really Matches here.

        The one source of truth for this layout test -- the nav label, the tab
        URL, both tournament views, and Match.get_matches_url() all defer to it,
        so the routing can't drift into a redirect loop.
        """
        if self.use_stages:
            return False
        only_stage = self.stages.first()
        return bool(only_stage and not only_stage.use_rounds)

    def ensure_default_stage(self):
        """Give a tournament with no stages the generic hidden "Stage 1" (with its
        default "Round 1") and turn use_stages off. Returns the new stage, or None
        if the tournament already had one. Idempotent: used by the create view,
        after the last stage is deleted (signals.py), from the disable-stages
        toggle, and by the ensure_default_stages command.

        The tournament's existing players join the new stage: deleting the last
        stage took their StageParticipants with it (see
        Stage.add_all_tournament_players)."""
        with transaction.atomic():
            if self.stages.exists():
                return None
            if self.use_stages:
                self.use_stages = False
                self.save(update_fields=['use_stages'])
            # No stage_format: the stage is hidden (use_stages off) and inherits
            # default_format, so later format changes apply.
            stage = Stage.objects.create(tournament=self, name='Stage 1', order=1)
            stage.ensure_default_round()
            stage.add_all_tournament_players()
            return stage

    def _bracket_url_name(self):
        """The bracket tab links to the bracket page only when there is a
        multi-stage/round layout to lay out; otherwise it is really showing
        Matches. Mirrors Stage._bracket_url_name() one level up."""
        if self._is_simple_matches_mode():
            return 'tournament-matches-page'
        return 'tournament-bracket-page'

    def get_bracket_url(self):
        """URL of the bracket tab, which is the matches page in simple mode."""
        return reverse(self._bracket_url_name(), kwargs={'slug': self.slug})

    @property
    def bracket_tab_label(self):
        """Label for the shared 'Bracket' nav tab. The tab links to the bracket
        page, which falls back to the editable matches view when there's no
        multi-round/stage layout to lay out (no stages + single stage with no
        rounds) -- mirrors ``tournament_bracket_page``. In that case the tab is
        really showing Matches, so name it accordingly."""
        if self._is_simple_matches_mode():
            return gettext_lazy('Matches')
        return gettext_lazy('Bracket')

    def get_edit_url(self):
        return reverse('tournament-dynamic-update', kwargs={'slug': self.slug})

    def get_players_url(self):
        return reverse('tournament-manage-players', kwargs={'slug': self.slug})

    def get_assets_url(self):
        return reverse('tournament-manage-assets', kwargs={'slug': self.slug})

    def get_update_url(self):
        return reverse('tournament-dynamic-update', kwargs={'slug': self.slug})

    def get_asset_querysets(self):
        """Return a dict of querysets for each asset type, filtered by asset_mode."""
        if self.asset_mode == AssetModeChoices.OPEN:
            assets = {key: model.objects.all() for key, model in ASSET_TYPES.items()}
        elif self.asset_mode == AssetModeChoices.OFFICIAL:
            assets = {key: model.objects.filter(official=True) for key, model in ASSET_TYPES.items()}
        else:
            # SELECTED mode
            assets = {key: getattr(self, key).all() for key in ASSET_TYPES}

        if self.platform == PlatformChoices.DWD:
            assets = {key: qs.filter(in_root_digital=True) for key, qs in assets.items()}

        if not self.include_clockwork:
            assets['factions'] = assets['factions'].exclude(component="Clockwork")

        return assets

    def game_count(self):
        # Counts the number of games associated with this tournament (primary or extra round)
        return Game.objects.counting_for_tournament(self).filter(final=True).count()

    def get_game_queryset(self):
        games = Game.objects.counting_for_tournament(self).filter(final=True)
        return games


    def all_player_count(self):
        return Effort.objects.filter(effort_counts_for_tournament_q(self)).values('player').distinct().count()

    def refresh_cached_counts(self):
        """Recompute and persist the denormalized game/player counts from the
        live counters (the single source of truth). Called async from signals
        and by the recalculate_tournament_counts backfill command."""
        self.cached_game_count = self.game_count()
        self.cached_player_count = self.all_player_count()
        self.save(update_fields=['cached_game_count', 'cached_player_count'])


    def all_player_queryset(self):
        """All players in the tournament (active, waitlist, and eliminated)."""
        from the_gatehouse.models import Profile
        return Profile.objects.filter(
            tournament_participations__tournament=self
        ).distinct()

    def get_players_queryset(self):
        """Active players in the tournament (ACTIVE status)."""
        from the_gatehouse.models import Profile
        from the_warroom.models import TournamentPlayer
        return Profile.objects.filter(
            tournament_participations__tournament=self,
            tournament_participations__status=TournamentPlayer.StatusChoices.REGISTERED
        ).distinct()

    def get_waitlist_players_queryset(self):
        """Waitlisted players in the tournament."""
        from the_gatehouse.models import Profile
        from the_warroom.models import TournamentPlayer
        return Profile.objects.filter(
            tournament_participations__tournament=self,
            tournament_participations__status=TournamentPlayer.StatusChoices.WAITLIST
        ).distinct()

    def get_eliminated_players_queryset(self):
        """Eliminated players in the tournament."""
        from the_gatehouse.models import Profile
        from the_warroom.models import TournamentPlayer
        return Profile.objects.filter(
            tournament_participations__tournament=self,
            tournament_participations__status=TournamentPlayer.StatusChoices.ELIMINATED
        ).distinct()

    def move_player(self, profile, from_status, to_status):
        """Update a player's status in the tournament."""
        from the_warroom.models import TournamentPlayer
        tp = TournamentPlayer.objects.filter(
            tournament=self,
            profile=profile
        ).first()

        if tp is None:
            if from_status is not None:
                raise ValueError(f"Player {profile} not found in tournament")
            TournamentPlayer.objects.create(
                tournament=self,
                profile=profile,
                status=to_status,
            )
        else:
            if to_status is None:
                tp.delete()
            else:
                tp.set_status(to_status)
                tp.save(update_fields=['status', 'waitlist_position'])

    def remove_player_from_tournament(self, profile):
        """Remove a player completely from the tournament."""
        from the_warroom.models import TournamentPlayer
        TournamentPlayer.objects.filter(
            tournament=self,
            profile=profile
        ).delete()

    def add_player(self, profile, status=None):
        """Add a profile to this tournament. If status is REGISTERED, also propagates to all active/pending stages."""
        if status is None:
            status = TournamentPlayer.StatusChoices.REGISTERED
        tp, created = TournamentPlayer.objects.get_or_create(
            profile=profile,
            tournament=self,
            defaults={'status': status}
        )
        if not created:
            tp.set_status(status)
            tp.save(update_fields=['status', 'waitlist_position'])
        if status == TournamentPlayer.StatusChoices.REGISTERED or not self.use_stages:
            stages = self.stages.all() if not self.use_stages else self.stages.filter(status__in=[CompetitionStatus.PENDING, CompetitionStatus.ACTIVE])
            for stage in stages:
                StageParticipant.objects.get_or_create(
                    tournament_player=tp,
                    stage=stage,
                    defaults={'status': StageParticipant.ParticipantStatus.ACTIVE}
                )

    def _recalculate_status(self):
        """Recalculate status from is_active and dates."""
        now = timezone.now().date()
        if not self.is_active:
            # An unsaved tournament has no stages yet, so it cannot have games.
            has_games = bool(self.pk) and Game.objects.filter(round__stage__tournament=self).exists()
            self.status = CompetitionStatus.COMPLETED if has_games else CompetitionStatus.PENDING
            return
        if self.end_date and self.end_date < now:
            self.status = CompetitionStatus.COMPLETED
        elif self.start_date and self.start_date > now:
            self.status = CompetitionStatus.PENDING
        else:
            self.status = CompetitionStatus.ACTIVE

    def _cascade_dates_to_children(self):
        """Clamp child stage dates and propagate to rounds."""
        for stage in self.stages.all():
            changed = False
            if self.end_date and stage.end_date and stage.end_date > self.end_date:
                stage.end_date = self.end_date
                changed = True
            if self.start_date and stage.start_date and stage.start_date < self.start_date:
                stage.start_date = self.start_date
                changed = True
            if changed:
                # Stage dates changed — save will recalculate status and cascade to rounds
                stage.save()
            else:
                # Stage dates unchanged but tournament dates changed —
                # still need to check rounds against tournament's range
                stage._cascade_dates_to_children()

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        old_instance = Tournament.objects.filter(pk=self.pk).first() if self.pk else None
        old_row = (None if old_instance is None else {
            'start_date': old_instance.start_date,
            'end_date': old_instance.end_date,
            'is_active': old_instance.is_active,
        })
        if _should_recalculate_status(self, update_fields, old_row):
            self._recalculate_status()

        # Auto-detect the rules link platform for icon display
        if self.rules_link:
            if 'dropbox.com' in self.rules_link:
                self.rules_platform = self.RulesPlatformChoices.DROPBOX
            elif 'drive.google.com' in self.rules_link or 'docs.google.com' in self.rules_link:
                self.rules_platform = self.RulesPlatformChoices.GOOGLE
            else:
                self.rules_platform = ''
        else:
            self.rules_platform = ''

        # Track date changes for cascading to children
        old_start = None
        old_end = None

        # Check if the image field has changed (only works if the instance is already saved)
        if old_instance is not None:
            old_start = old_instance.start_date
            old_end = old_instance.end_date
            # List of fields to check and delete old images if necessary
            field_name = 'picture'

            old_image = getattr(old_instance, field_name)
            new_image = getattr(self, field_name)
            if old_image != new_image:
                delete_old_image(old_image)

            # SECURITY: these ids are snowflakes belonging to the OLD guild. Leaving
            # them set after a re-point (or an unlink) would announce this series'
            # matches into a server it's no longer tied to -- and, for the moderator
            # role, would let a role in that other server claim these matches. Nothing
            # else clears them -- they're only writable from the Edit Guild page, which
            # a moderator of the new guild can't use to clean up the old one's ids.
            if old_instance.guild_id != self.guild_id:
                self.results_channel = None
                self.schedule_channel = None
                self.game_threads_channel = None
                # The tag belongs to the OLD guild's forum, so it goes with the channel.
                self.game_threads_tag = None
                self.match_moderator_role = None
                self.moderators_channel = None
                # update_fields would otherwise drop these columns from the UPDATE and
                # silently discard the clear. Only needed when the caller named `guild`
                # -- any other partial save can't have changed it.
                if update_fields and 'guild' in update_fields:
                    kwargs['update_fields'] = list(update_fields) + [
                        'results_channel', 'schedule_channel', 'game_threads_channel',
                        'game_threads_tag', 'match_moderator_role',
                        'moderators_channel']

        super().save(*args, **kwargs)

        # Cascade date changes to child stages
        if self.pk and (old_start != self.start_date or old_end != self.end_date):
            self._cascade_dates_to_children()

        if not self.use_stages:
            self._normalize_hidden_stages()

    def _normalize_hidden_stages(self):
        """With stages disabled the default stage is hidden and the tournament
        governs. Reset it to a pass-through (see _HIDDEN_LEVEL_VALUES): stale
        dates, a COMPLETED status, is_active=False or an override kept from
        when it was visible would otherwise block or override the tournament
        with nothing on screen to explain it. stage_format too -- creation used
        to copy default_format into it, so later format changes never applied.
        The update skips Stage.save(), so hidden rounds are normalized here."""
        _normalize_hidden(self.stages.all(), {**_HIDDEN_LEVEL_VALUES, 'stage_format': None})
        for stage in self.stages.filter(use_rounds=False):
            stage._normalize_hidden_rounds()



class Stage(models.Model):
    type = "Stage"

    # key -> url name. Unlike Tournament, every stage route (including
    # stage-surveys in the_tavern) takes tournament_slug + stage_slug, so no
    # per-route kwarg mapping is needed. 'bracket' is resolved in
    # get_absolute_url because it depends on use_rounds.
    TAB_URL_NAMES = {
        'overview':    'stage-main-page',
        'leaderboard': 'stage-leaderboard-page',
        'games':       'stage-games-page',
        'bracket':     None,  # see _bracket_url_name()
        'players':     'stage-roster-page',
        'surveys':     'stage-surveys',
        'details':     'stage-details-page',
    }

    class GroupingTypeChoices(models.TextChoices):
        AVAILABILITY = 'availability', 'Availability-based'
        MANUAL = 'manual', 'Manual'
        RANDOM = 'random', 'Random'
        SWISS = 'swiss', 'Avoid Repeats (Swiss)'

    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='stages')

    name = models.CharField(max_length=100)
    description = models.TextField(null=True, blank=True, help_text='Supports basic Markdown: **bold**, *italic*, links, lists, headings.')
    order = models.PositiveIntegerField()

    use_rounds = models.BooleanField(default=False, help_text='Enable if this stage has multiple rounds.')

    stage_format = models.CharField(
        max_length=32,
        choices=FormatChoices.choices,
        null=True, blank=True,
        help_text="Leave blank to use tournament's default format"
    )

    winners_advance_to = models.ForeignKey(
        'self', null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='incoming_winners',
    )
    losers_advance_to = models.ForeignKey(
        'self', null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='incoming_losers',
    )
    advancement_count = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text="For league-style stages: number of top-ranked players who advance."
    )

    status = models.CharField(
        max_length=16,
        choices=CompetitionStatus.choices,
        default=CompetitionStatus.PENDING
    )

    max_players = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
    )
    min_players = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
    )

    config = models.JSONField(default=dict, blank=True)

    # Grouping configuration
    grouping_type = models.CharField(
        max_length=20,
        choices=GroupingTypeChoices.choices,
        default=GroupingTypeChoices.AVAILABILITY
    )
    naming_convention = models.CharField(
        max_length=100,
        choices=NameConvention.choices,
        default=NameConvention.NUMERIC,
        help_text="Convention to use for group names"
    )
    include_waitlist = models.BooleanField(
        default=False,
        help_text="Whether to include waitlisted players in grouping"
    )

    # Leaderboard settings (inherit from Tournament if blank)
    game_threshold = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(0)],

    )
    leaderboard_positions = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(3), MaxValueValidator(30)],

    )

    # Grouping stats
    grouped_count = models.PositiveIntegerField(default=0)
    ungrouped_count = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    slug = models.SlugField(null=True, blank=True)

    start_date = models.DateField(
        null=True,
        blank=True,
    )
    end_date = models.DateField(null=True, blank=True)

    is_active = models.BooleanField(
        default=True,
        help_text="Whether this stage is currently active and visible to users"
    )

    def ensure_default_round(self):
        """Give a stage with no rounds the generic hidden "Round 1" and turn
        use_rounds off. Returns the new round, or None if the stage already had
        one. Idempotent: called after the last round is deleted (signals.py),
        from the disable-rounds toggle, and by the ensure_default_stages command."""
        with transaction.atomic():
            if self.rounds.exists():
                return None
            if self.use_rounds:
                self.use_rounds = False
                self.save(update_fields=['use_rounds'])
            return Round.objects.create(stage=self, name='Round 1', round_number=1)

    def get_game_threshold(self):
        return self.game_threshold if self.game_threshold is not None else self.tournament.game_threshold

    def get_leaderboard_positions(self):
        return self.leaderboard_positions if self.leaderboard_positions is not None else self.tournament.leaderboard_positions

    def get_effective_status(self):
        """Return status considering parent tournament's status."""
        parent_status = self.tournament.status if self.tournament else None
        if parent_status == CompetitionStatus.COMPLETED:
            return CompetitionStatus.COMPLETED
        if parent_status == CompetitionStatus.PENDING:
            return CompetitionStatus.PENDING
        return self.status

    def is_available(self):
        """Check if stage is available (cascades from tournament)."""
        # Check parent tournament first
        if self.tournament and not self.tournament.is_available():
            return False

        # Then check self
        if not self.is_active:
            return False
        if self.status == CompetitionStatus.COMPLETED:
            return False
        now = timezone.now().date()
        if self.start_date and now < self.start_date:
            return False
        if self.end_date and now > self.end_date:
            return False
        return True

    def has_started(self):
        """Check if stage has started."""
        now = timezone.now().date()
        if self.start_date and now < self.start_date:
            return False
        return True

    def has_ended(self):
        """Check if stage has ended."""
        now = timezone.now().date()
        if self.end_date and now > self.end_date:
            return True
        return False

    def _recalculate_status(self):
        """Recalculate status from is_active and dates."""
        now = timezone.now().date()
        if not self.is_active:
            # An unsaved stage has no rounds yet, so it cannot have games.
            has_games = bool(self.pk) and Game.objects.filter(round__stage=self).exists()
            self.status = CompetitionStatus.COMPLETED if has_games else CompetitionStatus.PENDING
            return
        if self.end_date and self.end_date < now:
            self.status = CompetitionStatus.COMPLETED
        elif self.start_date and self.start_date > now:
            self.status = CompetitionStatus.PENDING
        else:
            self.status = CompetitionStatus.ACTIVE

    def _cascade_dates_to_children(self):
        """Clamp child round dates to fit within stage and tournament date range."""
        # Effective boundaries: tighter of stage and tournament dates
        effective_end = self.end_date
        if self.tournament and self.tournament.end_date:
            if effective_end is None or self.tournament.end_date < effective_end:
                effective_end = self.tournament.end_date
        effective_start = self.start_date
        if self.tournament and self.tournament.start_date:
            if effective_start is None or self.tournament.start_date > effective_start:
                effective_start = self.tournament.start_date

        for round_obj in self.rounds.all():
            changed = False
            if effective_end and round_obj.end_date and round_obj.end_date > effective_end:
                round_obj.end_date = effective_end
                changed = True
            if effective_start and round_obj.start_date and round_obj.start_date < effective_start:
                round_obj.start_date = effective_start
                changed = True
            if changed:
                round_obj.save()

    def get_min_players_display(self):
        """Get the minimum players per game for this stage"""
        if not self.tournament.enforce_player_count:
            return None
        return self.min_players or self.tournament.min_players or None

    def get_max_players_display(self):
        """Get the maximum players per game for this stage"""
        if not self.tournament.enforce_player_count:
            return None
        return self.max_players or self.tournament.max_players or None


    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        old = (Stage.objects.filter(pk=self.pk)
               .values('start_date', 'end_date', 'is_active').first()) if self.pk else None
        if _should_recalculate_status(self, update_fields, old):
            self._recalculate_status()

        # Track date changes for cascading to children
        old_start = old['start_date'] if old else None
        old_end = old['end_date'] if old else None

        super().save(*args, **kwargs)

        # Cascade date changes to child rounds
        if self.pk and (old_start != self.start_date or old_end != self.end_date):
            self._cascade_dates_to_children()

        if not self.use_rounds:
            self._normalize_hidden_rounds()

    def _normalize_hidden_rounds(self):
        """With rounds disabled the default round is hidden and the stage
        governs. Reset it to a pass-through (see _HIDDEN_LEVEL_VALUES).
        Leftover dates were the original bug: the clamp in
        _cascade_dates_to_children tightens but never widens, so moving the
        stage start earlier left the round PENDING until the old start date.
        Status likewise -- the stage's status governs a hidden round, so a
        COMPLETED hidden round is always stale."""
        _normalize_hidden(self.rounds.all(), {**_HIDDEN_LEVEL_VALUES, 'round_specific_format': None})

    def __str__(self):
        return f"{self.tournament.name} - {self.name}"

    def _bracket_url_name(self):
        """The bracket tab links to the bracket page only when this stage lays
        out multiple rounds; otherwise it is really showing Matches. Mirrors
        the branch in stage_nav_header.html."""
        return 'stage-bracket-page' if self.use_rounds else 'stage-matches-page'

    def get_absolute_url(self):
        """Canonical URL: always the bare landing page, which renders whichever
        tab is first per the owner's configuration (see stage_landing_page)."""
        # Stages collapse into the tournament when stages are disabled.
        if not self.tournament.use_stages:
            return self.tournament.get_absolute_url()
        return reverse('stage-main-page', kwargs={'tournament_slug': self.tournament.slug, 'stage_slug': self.slug})

    def get_settings_url(self):
        return reverse('stage-settings', kwargs={'tournament_slug': self.tournament.slug, 'stage_slug': self.slug})

    def get_edit_url(self):
        return reverse('stage-update', kwargs={'tournament_slug': self.tournament.slug, 'stage_slug': self.slug})

    def get_players_url(self):
        return reverse('stage-manage-players', kwargs={'tournament_slug': self.tournament.slug, 'stage_slug': self.slug})

    def get_create_round_url(self):
        return reverse('round-create', kwargs={'tournament_slug': self.tournament.slug, 'stage_slug': self.slug})

    def get_schedule_url(self):
        return reverse('stage-schedule-page', kwargs={'tournament_slug': self.tournament.slug, 'stage_slug': self.slug})

    def add_player(self, profile):
        """Add a profile to this stage, creating a TournamentPlayer if needed."""
        tp, _ = TournamentPlayer.objects.get_or_create(
            profile=profile,
            tournament=self.tournament,
            defaults={'status': TournamentPlayer.StatusChoices.REGISTERED}
        )
        StageParticipant.objects.get_or_create(
            tournament_player=tp,
            stage=self,
            defaults={'status': StageParticipant.ParticipantStatus.ACTIVE}
        )

    def tournament_players_not_in_stage(self):
        """The tournament's players who aren't participants in this stage yet."""
        return self.tournament.tournament_players.exclude(stage_participations__stage=self)

    def add_all_tournament_players(self):
        """Add every tournament player not already in this stage, with the status
        StageParticipant.status_for gives them. Returns how many were added."""
        new = [
            StageParticipant(stage=self, tournament_player=tp,
                             status=StageParticipant.status_for(tp))
            for tp in self.tournament_players_not_in_stage()
        ]
        StageParticipant.objects.bulk_create(new)
        return len(new)

    def get_format(self):
        """Get the effective format for this stage"""
        return self.stage_format or self.tournament.default_format

    def game_count(self):
        return Game.objects.counting_for_stage(self).filter(final=True).count()

    @property
    def all_player_count(self):
        return Effort.objects.filter(effort_counts_for_stage_q(self)).values('player').distinct().count()

    def clean(self):
        """Validate stage dates against tournament dates."""
        super().clean()

        if not self.tournament_id:
            return

        # Only validate if parent has dates
        if self.start_date and self.tournament.start_date:
            if self.start_date < self.tournament.start_date:
                raise ValidationError({
                    'start_date': f'Stage cannot start before tournament ({self.tournament.start_date})'
                })

        if self.end_date and self.tournament.end_date:
            if self.end_date > self.tournament.end_date:
                raise ValidationError({
                    'end_date': f'Stage cannot end after tournament ({self.tournament.end_date})'
                })

def promote_n_waitlist_players(tournament, n):
    """
    Promote the top `n` players from the waitlist to ACTIVE and
    create StageParticipants for all non-completed stages.
    Returns the list of TournamentPlayers promoted.
    """
    promoted_players = []

    with transaction.atomic():
        waitlist_players = TournamentPlayer.objects.filter(
            tournament=tournament,
            status=TournamentPlayer.StatusChoices.WAITLIST
        ).order_by('waitlist_position')[:n]

        for tp in waitlist_players:
            tp.status = TournamentPlayer.StatusChoices.REGISTERED
            tp.waitlist_position = None
            tp.save()

            stages = tournament.stages.filter(status__in=[CompetitionStatus.PENDING, CompetitionStatus.ACTIVE])
            for stage in stages:
                StageParticipant.objects.get_or_create(
                    tournament_player=tp,
                    stage=stage,
                    defaults={'status': StageParticipant.ParticipantStatus.ACTIVE}
                )

            promoted_players.append(tp)

        remaining_waitlist = TournamentPlayer.objects.filter(
            tournament=tournament,
            status=TournamentPlayer.StatusChoices.WAITLIST
        ).order_by('waitlist_position')

        for i, tp in enumerate(remaining_waitlist, start=1):
            tp.waitlist_position = i
            tp.save()

    return promoted_players


def add_player_to_waitlist(profile, tournament):
    tp, _ = TournamentPlayer.objects.get_or_create(
        profile=profile,
        tournament=tournament,
        defaults={'status': TournamentPlayer.StatusChoices.WAITLIST}
    )

    tp.set_status(TournamentPlayer.StatusChoices.WAITLIST)
    tp.save()
    return tp



# This is a round of a tournament, series or playtest. It allows for leaderboard splits and a set end date.
class Round(models.Model):
    type = "Round"

    # key -> method name. The helpers already handle the simple/hierarchical
    # URL split, so the landing-tab dispatch just calls them. Note there is no
    # 'surveys' entry: rounds have no surveys tab, and first_supported_tab()
    # relies on that absence to skip the key.
    ROUND_TAB_URL_METHODS = {
        'overview':    'get_overview_url',
        'leaderboard': 'get_leaderboard_url',
        'games':       'get_games_url',
        'bracket':     'get_matches_url',
        'players':     'get_roster_url',
        'details':     'get_details_url',
    }

    name = models.CharField(max_length=255, null=True, blank=True)  # Optional name, e.g., "Quarter-finals", "Finals"
    description = models.TextField(null=True, blank=True, help_text='Supports basic Markdown: **bold**, *italic*, links, lists, headings.')
    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='rounds', null=True, blank=True)  # Link to the tournament
    stage = models.ForeignKey(Stage, on_delete=models.CASCADE, related_name='rounds', null=True, blank=True)  # Link to the stage

    round_specific_format = models.CharField(
        max_length=50, 
        choices=FormatChoices.choices, 
        blank=True,
        null=True,
        help_text="Leave blank to use tournament's default format"
    )

    round_number = models.PositiveIntegerField()  # Round number (e.g., 1, 2, 3, etc.)
    start_date = models.DateField(
        null=True,
        blank=True,
    )
    end_date = models.DateField(null=True, blank=True)

    game_threshold = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(0)],
        )
    leaderboard_positions = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(3), MaxValueValidator(30)],
        )

    max_players = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
    )
    min_players = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
    )

    # The RDL API reports a match's tournament by its numeric id, not its name
    league_tournament_id = models.CharField(
        max_length=20, null=True, blank=True, db_index=True,
        help_text='RDL API tournament id',
    )

    # Grouping lifecycle — scoped to this round, independent of other rounds using the same session
    class GroupingStatusChoices(models.TextChoices):
        PROCESSING = 'processing', 'Processing'
        DRAFT = 'draft', 'Draft'
        FINALIZED = 'finalized', 'Finalized'
        ERROR = 'error', 'Error'

    status = models.CharField(
        max_length=16,
        choices=CompetitionStatus.choices,
        default=CompetitionStatus.PENDING
    )

    grouping_status = models.CharField(
        max_length=20,
        choices=GroupingStatusChoices.choices,
        default=GroupingStatusChoices.DRAFT,
        help_text="Status of the grouping process for this round"
    )
    grouping_notes = models.TextField(
        blank=True,
        help_text="Notes or error messages from the grouping process"
    )

    # Bracket lifecycle
    class BracketStatusChoices(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        FINALIZED = 'finalized', 'Finalized'

    bracket_status = models.CharField(
        max_length=20,
        choices=BracketStatusChoices.choices,
        default=BracketStatusChoices.DRAFT,
        help_text="Status of the bracket for this round"
    )

    slug = models.SlugField(null=True, blank=True)

    is_active = models.BooleanField(
        default=True,
        help_text="Whether this round is currently active and visible to users"
    )

    objects = RoundQuerySet.as_manager()

    @property
    def is_open(self):
        """Check if round is currently open (end_date is null or in the future)"""
        if self.end_date is None:
            return True
        return timezone.now().date() < self.end_date

    def get_effective_status(self):
        """Return status considering parent stage and tournament statuses."""
        if self.stage:
            parent_status = self.stage.get_effective_status()
            if parent_status == CompetitionStatus.COMPLETED:
                return CompetitionStatus.COMPLETED
            if parent_status == CompetitionStatus.PENDING:
                return CompetitionStatus.PENDING
        return self.status

    def is_available(self):
        """Check if round is available (cascades from stage and tournament)."""
        # Check parent stage first
        if self.stage and not self.stage.is_available():
            return False

        # Then check self
        if not self.is_active:
            return False
        if self.status == CompetitionStatus.COMPLETED:
            return False
        now = timezone.now().date()
        if self.start_date and now < self.start_date:
            return False
        if self.end_date and now > self.end_date:
            return False
        return True

    def has_started(self):
        """Check if round has started."""
        now = timezone.now().date()
        if self.start_date and now < self.start_date:
            return False
        return True

    def has_ended(self):
        """Check if round has ended."""
        now = timezone.now().date()
        if self.end_date and now > self.end_date:
            return True
        return False

    def _recalculate_status(self):
        """Recalculate status from is_active and dates."""
        now = timezone.now().date()
        if not self.is_active:
            # An unsaved round cannot have games attached to it yet.
            has_games = bool(self.pk) and Game.objects.filter(round=self).exists()
            self.status = CompetitionStatus.COMPLETED if has_games else CompetitionStatus.PENDING
            return
        if self.end_date and self.end_date < now:
            self.status = CompetitionStatus.COMPLETED
        elif self.start_date and self.start_date > now:
            self.status = CompetitionStatus.PENDING
        else:
            self.status = CompetitionStatus.ACTIVE

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        # The stored row only matters for the sticky-COMPLETED check.
        old = (Round.objects.filter(pk=self.pk)
               .values('start_date', 'end_date', 'is_active').first()
               if self.pk and self.status == CompetitionStatus.COMPLETED else None)
        if _should_recalculate_status(self, update_fields, old):
            self._recalculate_status()
        super().save(*args, **kwargs)

    def get_tournament(self):
        """Return the tournament for this round, preferring stage.tournament over direct FK."""
        if self.stage:
            return self.stage.tournament
        return self.tournament

    @property
    def is_bracket_finalized(self):
        """True once this round's bracket is finalized and its matches are live.
        Mirrors the gate used on the matches page (_stage_matches_context)."""
        return self.bracket_status == self.BracketStatusChoices.FINALIZED

    def can_reopen_scheduling(self):
        """True when this round's bracket is finalized but nothing has been built
        on it yet: no matches, no match series, no games (extra-round games
        included).

        That's the state "Skip grouping" and "Enable Match Scheduling" leave
        behind, so it can be safely put back to draft. The normal grouping flow
        always creates match series before finalizing the bracket, so a round
        finalized that way never qualifies; grouping finalized on its own (real
        groups waiting for a bracket) isn't reopenable either.
        """
        return (
            self.bracket_status == self.BracketStatusChoices.FINALIZED
            and not self.matches.exists()
            and not self.series.exists()
            and not Game.objects.filter(game_counts_for_round_q(self)).exists()
        )

    def bracket_matches(self):
        """This round's matches without the byes, for the bracket view (byes are
        listed together by bye_participants instead). Filtered in Python so a
        prefetched matches__series is reused; .filter() would bypass it."""
        return [m for m in self.matches.all() if not m.series.is_bye]

    def bye_participants(self):
        """The StageParticipants with a bye in this round, sorted by name.

        Reads the prefetched matches when the caller loaded them (both bracket
        views prefetch matches__series__winners__...), costing no queries;
        otherwise it's one query. Iterating self.matches.all() unprefetched
        would be a query per match.
        """
        if 'matches' in getattr(self, '_prefetched_objects_cache', {}):
            seen = {}
            for match in self.matches.all():
                if match.series.is_bye:
                    for participant in match.series.winners.all():
                        seen[participant.pk] = participant
            participants = list(seen.values())
        else:
            participants = list(
                StageParticipant.objects
                .filter(won_series__round=self, won_series__is_bye=True)
                .select_related('tournament_player__profile')
                .distinct()
            )
        return sorted(participants, key=lambda p: (
            (p.tournament_player.profile.display_name or '').lower(), p.pk))

    def matched_participant_ids(self):
        """Ids of the StageParticipants "in a match" this round: seated in a
        non-bye series, or in one of the round's player groups (which stage
        advancement counts too). Group membership is stored as TournamentPlayers,
        so it's mapped back to this stage's participants."""
        if not self.stage_id:
            return set()
        seated = MatchSeat.objects.filter(
            series__round=self, series__is_bye=False,
        ).values_list('stage_participant_id', flat=True)
        grouped = StageParticipant.objects.filter(
            stage_id=self.stage_id, tournament_player__player_groups__round=self,
        ).values_list('pk', flat=True)
        return set(seated) | set(grouped)

    def reopen_scheduling(self):
        """Put grouping and the bracket back to draft (see can_reopen_scheduling).
        Any groups are kept, as draft groups."""
        self.grouping_status = self.GroupingStatusChoices.DRAFT
        self.bracket_status = self.BracketStatusChoices.DRAFT
        self.grouping_notes = ''
        self.save(update_fields=['grouping_status', 'bracket_status', 'grouping_notes'])

    def _stage_slug(self):
        return self.stage.slug if self.stage else None

    def get_overview_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-overview-page-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-overview-page', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_absolute_url(self):
        """Canonical URL: always the bare landing page, which renders whichever
        tab is first per the owner's configuration (see round_landing_page).

        The short-circuits below must stay FIRST. self.stage is nullable, and
        the tournament/stage URLs below need a non-null stage."""
        if not self.stage:
            tournament = self.get_tournament()
            if tournament:
                return tournament.get_absolute_url()
            return '#'

        tournament = self.stage.tournament

        # No stages and no rounds — link to tournament
        if not tournament.use_stages and not self.stage.use_rounds:
            return tournament.get_absolute_url()

        # No rounds — link to stage
        if not self.stage.use_rounds:
            return self.stage.get_absolute_url()

        if not tournament.use_stages:
            return reverse('round-main-page-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-main-page', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_settings_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-settings-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-settings', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_edit_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-update-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-update', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_players_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-manage-players-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-manage-players', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_assets_url(self):
        return reverse('tournament-manage-assets', kwargs={'tournament_slug': self.stage.tournament.slug})

    def get_update_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-update-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-update', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_delete_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-delete-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug,
                'pk': self.id
            })
        return reverse('round-delete', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug,
            'pk': self.id
        })

    def get_leaderboard_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-leaderboard-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-leaderboard-page', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_games_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-games-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-games-page', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_roster_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-roster-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-roster-page', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_details_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-details-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-details-page', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_matches_url(self):
        """URL of the page that lists this round's matches, accounting for the
        variable tournament layout: a stage may skip rounds, and a tournament may
        skip stages.

        The full four-way branch, not the two-way one this used to be. The two
        missing branches did not 404 -- they silently rendered the WRONG page.
        round_matches_page resolves its stage with get_single_stage(), so in
        simple-matches mode the hidden stage and the round both exist and the
        reader landed on a round-scoped page for a tournament whose own nav tab
        calls itself Matches. _is_simple_matches_mode() names itself "the one
        source of truth for this layout test ... so the routing can't drift into
        a redirect loop"; not deferring to it here WAS that drift.

        get_tournament() rather than self.stage.tournament: `stage` is nullable,
        and that accessor exists precisely to fall back to the direct FK.
        """
        tournament = self.get_tournament()
        stage = self.stage

        # Simplified layout -- no stages and the hidden stage has no rounds, so
        # matches live at the tournament level. Must precede the stage branch:
        # both match here, and the stage URL would leak the hidden stage's slug.
        if tournament._is_simple_matches_mode():
            return reverse('tournament-matches-page', kwargs={'slug': tournament.slug})
        # Stage without rounds -- matches live at the stage level.
        if stage and not stage.use_rounds:
            return reverse('stage-matches-page', kwargs={
                'tournament_slug': tournament.slug,
                'stage_slug': stage.slug,
            })
        # Tournament without stages -- simplified round URL (no stage_slug).
        if not tournament.use_stages:
            return reverse('round-matches-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-matches-page', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': stage.slug,
            'round_slug': self.slug
        })

    def get_schedule_url(self):
        tournament = self.stage.tournament
        if not tournament.use_stages:
            return reverse('round-schedule-simple', kwargs={
                'tournament_slug': tournament.slug,
                'round_slug': self.slug
            })
        return reverse('round-schedule-page', kwargs={
            'tournament_slug': tournament.slug,
            'stage_slug': self.stage.slug,
            'round_slug': self.slug
        })

    def get_format(self):
        """Get the effective format for this round"""
        if self.round_specific_format:
            return self.round_specific_format
        if self.stage:
            return self.stage.get_format()
        if self.tournament:
            return self.tournament.default_format
        return None

    def get_game_threshold(self):
        if self.game_threshold is not None:
            return self.game_threshold
        if self.stage:
            return self.stage.get_game_threshold()
        return self.tournament.game_threshold

    def get_leaderboard_positions(self):
        if self.leaderboard_positions is not None:
            return self.leaderboard_positions
        if self.stage:
            return self.stage.get_leaderboard_positions()
        return self.tournament.leaderboard_positions

    def clean(self):
        """Validate round dates against stage dates."""
        super().clean()

        if not self.stage:
            return

        # Only validate if parent has dates
        if self.start_date and self.stage.start_date:
            if self.start_date < self.stage.start_date:
                raise ValidationError({
                    'start_date': f'Round cannot start before stage ({self.stage.start_date})'
                })

        if self.end_date and self.stage.end_date:
            if self.end_date > self.stage.end_date:
                raise ValidationError({
                    'end_date': f'Round cannot end after stage ({self.stage.end_date})'
                })

    def get_min_players(self):
        """Get the minimum players per game for this round"""
        return self.min_players or self.stage.min_players or self.stage.tournament.min_players or 4

    def get_max_players(self):
        """Get the maximum players per game for this round"""
        return self.max_players or self.stage.max_players or self.stage.tournament.max_players or 4

    def get_min_players_display(self):
        """Get the minimum players per game for this stage"""
        if not self.stage.tournament.enforce_player_count:
            return None
        return self.min_players or self.stage.min_players or self.stage.tournament.min_players or None

    def get_max_players_display(self):
        """Get the maximum players per game for this stage"""
        if not self.stage.tournament.enforce_player_count:
            return None
        return self.max_players or self.stage.max_players or self.stage.tournament.max_players or None
    
    def current_player_queryset(self):
        """Return Profiles eligible to play in this round.
        If open_roster: all profiles. Otherwise: stage participants (ACTIVE),
        falling back to tournament-level registered players."""
        tournament = self.get_tournament()
        if tournament.open_roster:
            return Profile.objects.all()
        if self.stage:
            stage_players = Profile.objects.filter(
                tournament_participations__stage_participations__stage=self.stage,
                tournament_participations__stage_participations__status=StageParticipant.ParticipantStatus.ACTIVE,
            )
            if stage_players.exists():
                return stage_players
        return Profile.objects.filter(
            tournament_participations__tournament=tournament,
            tournament_participations__status=TournamentPlayer.StatusChoices.REGISTERED,
        )

    def __str__(self):

        if self.stage:
            tournament = self.stage.tournament
            if self.stage.use_rounds and tournament.use_stages:
                return f"{self.stage.tournament.name} - {self.stage.name} - {self.name}"
            elif self.stage.use_rounds:
                return f'{tournament.name} - {self.name}'
            elif tournament.use_stages:
                return f'{tournament.name} - {self.stage.name}'
            else:
                return tournament.name
        else:
            return self.name

    @property
    def all_player_count(self):
        return Effort.objects.filter(effort_counts_for_round_q(self)).values('player').distinct().count()

    def game_count(self):
        return Game.objects.counting_for_round(self).filter(final=True).count()

    class Meta:
        ordering = ['-round_number']


class MatchSeries(models.Model):
    """
    A Series groups multiple Matches in a Round, typically used for
    best-of-X or repeated games where the outcome of the Match Series
    determines advancement.
    """
 
    # Core relations
    round = models.ForeignKey(
        Round,
        on_delete=models.CASCADE,
        related_name="series"
    )
 
    # Optional metadata
    description = models.TextField(blank=True, null=True)
 
    status = models.CharField(
        max_length=16,
        choices=CompetitionStatus.choices,
        default=CompetitionStatus.PENDING
    )
 
    # Players competing in this series
    player_group = models.OneToOneField(
        'PlayerGroup',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='series',
        help_text="Group of players competing in this series"
    )

    # Optional fields for best-of-X style series
    number_of_games = models.PositiveIntegerField(default=1)
    winners = models.ManyToManyField(
        "StageParticipant",
        blank=True,
        related_name="won_series"
    )
    is_bye = models.BooleanField(default=False, help_text="True if this series is a bye (player advances without playing)")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
 
    class Meta:
        ordering = ["round", "id"]
 
    def __str__(self):
        return self.display_name or f"Series {self.id} in Round {self.round.round_number}"

    @property
    def display_name(self):
        """Label for this series: the group's name, or for a bye the seated
        player's name (byes have no PlayerGroup). Derived, not stored, so it
        follows renames.

        Reads matchseat_set.all() rather than .first() so a prefetched
        matchseat_set__stage_participant__tournament_player__profile is honoured
        instead of costing a query per card -- .first() adds an ORDER BY, which
        bypasses the prefetch cache.
        """
        if self.player_group_id:
            return str(self.player_group)
        seat = next(iter(self.matchseat_set.all()), None)
        if seat:
            return seat.stage_participant.tournament_player.profile.display_name
        return ''
 
    def is_complete(self):
        """Return True if series has winners or all matches are complete."""
        if self.winners.exists():
            return True
        # Alternatively, check if all matches are complete
        return all(match.status == CompetitionStatus.COMPLETED for match in self.matches.all())

    def get_matches_url(self):
        """URL of the page listing this series' matches.

        Via the round rather than a representative Match: `round` is non-null, so
        this answers even for a series with no Match rows yet -- a bye, or a
        bracket slot nobody has been drawn into. Going through self.matches would
        return None for exactly those, which is when a link is still useful.
        """
        return self.round.get_matches_url()

    @classmethod
    def needing_thread(cls, round):
        """Series in `round` that Create Game Threads should post a thread for: has a
        PlayerGroup with no thread linked yet, and at least one match still to play.
        A series with no matches, or only completed ones, has nothing to coordinate.

        Shared by the matches-page count and create_match_threads_task so the number
        the modal promises is the number the task creates.

        discord_thread is blank=True WITHOUT null=True, so unlinked is the empty
        string -- an __isnull=True filter would match nothing. Exists rather than a
        join, which would repeat a series once per open match.
        """
        open_matches = Match.objects.filter(
            series=models.OuterRef('pk')).exclude(status=CompetitionStatus.COMPLETED)
        return cls.objects.filter(
            models.Exists(open_matches), round=round,
            player_group__isnull=False, player_group__discord_thread='')

    def get_absolute_url(self, matches_url=None):
        """This series on its matches page: the page URL plus ?highlight_series=<id>,
        which matches.html uses to scroll to and highlight the card -- the same
        pattern as Law/Card's ?highlight_law / ?highlight_card.

        `matches_url` lets a caller rendering many series pass a per-round URL it
        already resolved: get_matches_url() runs a query per call."""
        url = matches_url or self.get_matches_url()
        return f"{url}?{urlencode({'highlight_series': self.id})}"


class Match(models.Model):
    """A single match slot in a tournament bracket. Always belongs to a MatchSeries —
    even standalone matches use a series with number_of_games=1."""
    round = models.ForeignKey(Round, on_delete=models.CASCADE, related_name='matches')
    name = models.CharField(max_length=100, null=True, blank=True)
    match_number = models.PositiveSmallIntegerField(null=True, blank=True)
    series = models.ForeignKey(MatchSeries, on_delete=models.CASCADE, related_name='matches')
    game = models.OneToOneField(
        'Game', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='match',
        help_text="Game played for this match"
    )

    status = models.CharField(
        max_length=16,
        choices=CompetitionStatus.choices,
        default=CompetitionStatus.PENDING
    )
    scheduled_time = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['round', 'match_number']
        unique_together = [('round', 'match_number')]
        indexes = [
            # Serves the Min(scheduled_time)-per-series aggregate behind the
            # matches sort. series_id alone is already indexed (FK); the
            # trailing column is what makes the aggregate index-only.
            models.Index(fields=['series', 'scheduled_time'],
                         name='match_series_sched_idx'),
            # Serves remind_upcoming_matches' candidate scan, which selects on a
            # scheduled_time range. The index above leads on series, so it can't
            # serve a bare scheduled_time range. Which reminders have already
            # gone out is MatchReminderSent's own unique index, which is why this
            # one carries no second field.
            models.Index(fields=['scheduled_time'],
                         name='match_sched_reminder_idx'),
        ]

    def save(self, *args, **kwargs):
        if self.match_number is None:
            last = Match.objects.filter(round=self.round).order_by('match_number').last()
            self.match_number = (last.match_number + 1) if last and last.match_number is not None else 1
        if not self.name and self.series_id and self.series.player_group_id:
            group_name = self.series.player_group.name
            if self.series.number_of_games > 1:
                series_position = Match.objects.filter(series=self.series).count() + 1
                self.name = f"{group_name} Game {series_position}"
            else:
                self.name = group_name

        # A reminder already sent describes a time that no longer applies, so a
        # reschedule must re-arm it -- otherwise the new time is never
        # announced. Done HERE rather than at each caller because every path that
        # writes scheduled_time must do it, and this codebase has already
        # forgotten that once for _cancel_open_proposals (see the "this one was
        # missing" note in the series editor view).
        #
        # Compare against the stored row rather than tracking state on the
        # instance: the writers use update_fields, and several load the row fresh.
        #
        # `scheduled_time in update_fields` is the guard: the only saves that can
        # possibly need a re-arm are the ones writing that column, so an ordinary
        # save still costs no extra query. A save with update_fields=None (a full
        # save) can also move the time, so it is not skipped.
        rearm = False
        if self.pk:
            update_fields = kwargs.get('update_fields')
            touches_time = (update_fields is None
                            or 'scheduled_time' in set(update_fields))
            if touches_time:
                previous = (Match.objects.filter(pk=self.pk)
                            .values_list('scheduled_time', flat=True).first())
                rearm = previous != self.scheduled_time

        super().save(*args, **kwargs)

        # AFTER the save, not before: these are related rows, not a column on
        # this one, so update_fields cannot carry them and there is nothing to
        # widen. Deleting after means a failed save leaves the sent records
        # alone, matching the old behaviour where the column reset rode along
        # with the UPDATE and was rolled back with it.
        if rearm:
            self.reminders_sent.all().delete()

    def clean(self):
        # Ensure game belongs to the same round as the match
        if self.game_id and self.game.round_id != self.round_id:
            raise ValidationError("The assigned game must belong to the same round as the match.")

    @property
    def display_status(self):
        """Status for display purposes. A match that hasn't started but has a
        scheduled time reads as 'Scheduled' rather than the stored 'Pending'."""
        if self.status == CompetitionStatus.PENDING and self.scheduled_time:
            return "Scheduled"
        return self.status

    @property
    def series_position(self):
        """This match's 1-based game number within its multi-game series, or
        None for single-game series. Reads from ``series.matches`` so a
        prefetched set is reused instead of issuing a query."""
        if not self.series_id or self.series.number_of_games <= 1:
            return None
        siblings = sorted(
            self.series.matches.all(),
            key=lambda m: (m.match_number is None, m.match_number),
        )
        for index, sibling in enumerate(siblings, start=1):
            if sibling.pk == self.pk:
                return index
        return None

    @property
    def winners(self):
        """Players who won the game linked to this match."""
        if not self.game_id:
            return Profile.objects.none()
        return Profile.objects.filter(efforts__game_id=self.game_id, efforts__win=True)

    @property
    def player_group(self):
        """Delegates to the series' player group."""
        return self.series.player_group

    @property
    def stage(self):
        """Convenience accessor — equivalent to match.round.stage."""
        return self.round.stage

    def can_schedule(self, profile):
        """Who may set this match's scheduled_time (used by the /schedule Discord
        command): the group moderator, an organizer, or anyone seated on this
        series' roster.

        DELIBERATELY INDEPENDENT OF recording_access. This used to mirror
        Game.can_edit and admit a seated player only when
        players_can_record_matches() -- which answered a scheduling question with
        a RECORDING permission, so under the default MODERATORS tier a player in
        their own group's thread was told to contact the series admin. Being
        unable to record a result is no reason to be unable to say when you can
        play. Whether players must AGREE on a time -- and whether a seated player
        may set one WITHOUT a moderator confirming -- is a separate setting
        (require_participant_schedule_confirmation). Passing this check is the floor
        for either; it does not by itself mean a direct write.

        can_record is the tier-aware sibling that still honors recording_access;
        use that one for anything that writes a result.

        Seating comes from MatchSeat rather than player_group.tournament_players —
        seats are the authoritative roster for a specific series."""
        if not profile or not profile.pk:
            return EditPermission(False)

        group = self.player_group
        if group and group.group_moderator_id == profile.pk:
            return EditPermission(True, 'group_moderator')
        if profile.admin:
            return EditPermission(True, 'admin')

        tournament = self.round.get_tournament()
        if tournament and tournament.has_permission(profile):
            return EditPermission(True, 'organizer')

        if MatchSeat.objects.filter(
            series_id=self.series_id,
            stage_participant__tournament_player__profile=profile,
        ).exists():
            return EditPermission(True, 'participant')

        return EditPermission(False)

    def can_record(self, profile):
        """Who may record a RESULT for this match — the question recording_access
        is actually named for.

        The same tiers as can_schedule, except that a merely seated player gets in
        only when the tournament's recording_access lets players record their own
        matches. Group moderators and organizers bypass the tier, as in
        Game.can_edit.

        Split out of can_schedule when scheduling stopped consulting
        recording_access: the box score flows need the strict rule, and sharing
        one helper would have quietly widened them. Do NOT use this to authorize
        scheduling."""
        if not profile or not profile.pk:
            return EditPermission(False)

        group = self.player_group
        if group and group.group_moderator_id == profile.pk:
            return EditPermission(True, 'group_moderator')
        if profile.admin:
            return EditPermission(True, 'admin')

        tournament = self.round.get_tournament()
        if tournament and tournament.has_permission(profile):
            return EditPermission(True, 'organizer')

        if not tournament or tournament.players_can_record_matches():
            if MatchSeat.objects.filter(
                series_id=self.series_id,
                stage_participant__tournament_player__profile=profile,
            ).exists():
                return EditPermission(True, 'participant')

        return EditPermission(False)

    def get_matches_url(self):
        """URL of the page that lists this match.

        Defers to the round: a match's matches page IS its round's, and the
        layout branching (stage-without-rounds, tournament-without-stages,
        simple-matches mode) belongs in one place. It lived here for a while
        because Round's version knew only two of the four layouts; now that it
        knows all four, keeping a second copy is how the two drift apart again.
        """
        return self.round.get_matches_url()

    def __str__(self):
        return self.name or f"Match {self.id}"


# This is a game with the basic game attributes and a variable number of seats (Efforts) linked to it
class Game(models.Model):
    class TypeChoices(models.TextChoices):
        ASYNC = 'Async'
        LIVE = 'Live'
    component = 'Game'
    # Required
    type = models.CharField(max_length=5, choices=TypeChoices.choices, default=TypeChoices.LIVE)
    platform = models.CharField(max_length=20, choices=PlatformChoices.choices, default=PlatformChoices.TTS)
    deck = models.ForeignKey(Deck, on_delete=models.PROTECT, blank=True, null=True, related_name='games')
    map = models.ForeignKey(Map, on_delete=models.PROTECT,blank=True, null=True, related_name='games')

    round = models.ForeignKey(Round, on_delete=models.SET_NULL, null=True, blank=True, related_name='games')
    extra_rounds = models.ManyToManyField(
        Round, blank=True, related_name='extra_games',
        help_text="Additional rounds this game also counts toward (counting only — "
                  "no bracket/match/grouping participation)."
    )

    # Optional
    landmarks = models.ManyToManyField(Landmark, blank=True, related_name='games')
    tweaks = models.ManyToManyField(Tweak, blank=True, related_name='games')
    hirelings = models.ManyToManyField(Hireling, blank=True, related_name='games')
    undrafted_faction = models.ForeignKey(Faction, on_delete=models.PROTECT, null=True, blank=True, default=None, related_name='undrafted_games')
    undrafted_vagabond = models.ForeignKey(Vagabond, on_delete=models.PROTECT, null=True, blank=True, default=None, related_name='undrafted_games')
    undrafted_captains = models.ManyToManyField(Vagabond, blank=True, related_name='undrafted_captain_games')
    link = models.URLField(max_length=1000, null=True, blank=True)
    video_link = models.URLField(
        max_length=500,
        blank=True,
        help_text="Video stream/recording URL for this group"
    )
    video_platform = models.CharField(
        max_length=10,
        blank=True,
        choices=VideoPlatformChoices.choices,
        help_text="Auto-detected from video_link URL"
    )

    nickname = models.CharField(max_length=50, null=True, blank=True)
    random_clearing = models.BooleanField(default=True)
    notes = models.TextField(null=True, blank=True)
    league_id = models.CharField(max_length=300, null=True, blank=True)


    # Automatic
    date_posted = models.DateTimeField(default=timezone.now, db_index=True)
    date_modified = models.DateTimeField(auto_now=True)
    recorder = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name='games_recorded')

    test_match = models.BooleanField(default=False)
    coalition_win = models.BooleanField(default=False)
    coop = models.BooleanField(default=False)
    solo = models.BooleanField(default=False)
    official = models.BooleanField(default=True)
    final = models.BooleanField(default=False)
    status = models.CharField(max_length=15 , null=True, blank=True, choices=StatusChoices.choices)
    reach_value = models.IntegerField(null=True, blank=True)

    # Denormalized count of efforts (seats) on this game, kept fresh async via the Effort
    # save/delete signal. Raw count (not filtered by final/test_match) so it stays valid as
    # a game moves in/out of final; the `final` gate lives in EloSystem.game_is_eligible().
    cached_player_count = models.PositiveIntegerField(default=0)

    bookmarks = models.ManyToManyField(Profile, related_name='bookmarkedgames', through='GameBookmark')
    objects = GameQuerySet.as_manager()


    def __str__(self):
        return f'Game {self.id}'

    def get_efforts(self):
        return self.efforts.all()

    def get_winners(self):
        return self.get_efforts().filter(win=True)

    def refresh_cached_player_count(self):
        """Recompute cached_player_count from the game's efforts, persisting only if changed."""
        count = self.efforts.count()
        if count != self.cached_player_count:
            self.cached_player_count = count
            self.save(update_fields=['cached_player_count'])

    def get_tournaments(self):
        """All tournaments this game counts toward: its primary round's tournament plus
        every extra_rounds tournament (mirrors GameQuerySet.counting_for_tournament)."""
        tournaments = []
        seen = set()
        rounds = list(self.extra_rounds.all())
        if self.round:
            rounds.append(self.round)
        for rnd in rounds:
            t = rnd.get_tournament()
            if t and t.pk not in seen:
                seen.add(t.pk)
                tournaments.append(t)
        return tournaments

    def get_elo_systems(self):
        """Distinct EloSystems this game is eligible for, across all its tournaments.

        Attribute-access only (no counting): eligibility is a range check against the
        stored cached_player_count. To stay query-free in list views, callers should
        select_related('round__stage__tournament__elo_system') and
        prefetch_related('extra_rounds__stage__tournament__elo_system')."""
        systems = []
        seen = set()
        for t in self.get_tournaments():
            elo = t.elo_system
            if elo and elo.pk not in seen and elo.game_is_eligible(self):
                seen.add(elo.pk)
                systems.append(elo)
        return systems

    def get_elo_systems_with_seasons(self):
        """[(EloSystem, season_number)] for each eligible system.

        season_number is DERIVED from this game's date_posted: it's the count of
        the system's season boundaries at or before that date (0 = preseason, first
        boundary = season 1, ...). Uses the shared _season_number_for so the API label
        always matches the engine's reset points. Query-free when the system's
        `seasons` are prefetched (see with_efforts / GameListView)."""
        from .services.elo_service import _season_number_for
        out = []
        for elo in self.get_elo_systems():
            starts = sorted(s.start_date for s in elo.seasons.all())
            out.append((elo, _season_number_for(starts, self.date_posted)))
        return out

    @property
    def video_source(self):
        """Resolve the video link to show for this game, preferring the game's
        own recording link and falling back to the player group's stream link.

        Returns a dict with ``link``, ``platform`` and ``action`` ('watch' for a
        game recording, 'stream' for a player group's live link), or ``None``
        when no link is available. Accessing the related match/series/player
        group is guarded so games without a tournament match return ``None``.
        """
        if self.video_link:
            return {
                'link': self.video_link,
                'platform': self.video_platform,
                'action': 'watch',
            }
        try:
            group = self.match.series.player_group
        except (Match.DoesNotExist, AttributeError):
            group = None
        if group and group.video_link:
            return {
                'link': group.video_link,
                'platform': group.video_platform,
                'action': 'stream',
            }
        return None

    @staticmethod
    def with_efforts():
        """Standard select/prefetch for game list views."""
        return {
            'select': ['deck', 'map', 'round__stage__tournament__elo_system'],
            'prefetch': [
                Prefetch(
                    'efforts',
                    queryset=Effort.objects.select_related(
                        'player', 'faction', 'vagabond', 'coalition_with'
                    )
                ),
                # Season boundaries for get_elo_systems_with_seasons() — keeps the
                # season-number derivation query-free in list views. Both the primary
                # round and extra_rounds legs, since get_elo_systems() spans both.
                'round__stage__tournament__elo_system__seasons',
                'extra_rounds__stage__tournament__elo_system__seasons',
            ],
        }

    def save(self, *args, **kwargs):
        if self.video_link:
            if 'twitch.tv' in self.video_link:
                self.video_platform = VideoPlatformChoices.TWITCH
            elif 'youtube.com' in self.video_link or 'youtu.be' in self.video_link:
                self.video_platform = VideoPlatformChoices.YOUTUBE
            else:
                self.video_platform = ''
        else:
            self.video_platform = ''
        super().save(*args, **kwargs)

    def clean(self):
        # Check for duplicates among non-blank links
        if self.link:
            if Game.objects.exclude(id=self.id).filter(link=self.link).exists():
                raise ValidationError(f'The link "{self.link}" must be unique.')
        if self.league_id:
            if Game.objects.exclude(id=self.id).filter(league_id=self.league_id).exists():
                raise ValidationError(f'The league id "{self.league_id}" must be unique.')
    
    def get_absolute_url(self):
        return reverse("game-detail", kwargs={"id": self.id})
    
    def get_hx_url(self):
        return reverse("game-hx-detail", kwargs={"id": self.id})
    
    def get_edit_url(self):
        return reverse("game-update", kwargs={"id": self.id})
    
    def get_delete_url(self):
        return reverse("game-delete", kwargs={"id": self.id})

    def get_tournament(self):
        """Return the tournament this game belongs to, if any."""
        if self.round:
            return self.round.get_tournament()
        return None

    def display_title(self):
        """Human title for this game: nickname, else "<Tournament> Game" (via
        get_tournament so flat tournaments with no stage still resolve), else
        "<Platform> Game". Shared by the detail page's Open Graph title and the
        link posted back to an LFG thread when the game is recorded."""
        if self.nickname:
            return self.nickname
        tournament = self.get_tournament()
        return f'{tournament.name} Game' if tournament else f'{self.platform} Game'

    def can_edit(self, profile):
        """Check if profile can edit this game. Returns EditPermission(allowed, reason).
        Checks from lowest to highest permission level."""
        has_match = hasattr(self, 'match') and self.match is not None
        # Recorder: any non-final game, or finalized non-match game
        if profile == self.recorder:
            if not self.final or not has_match:
                return EditPermission(True, 'recorder')
            # Recorder can still edit a finalized match game if it was
            # modified within the last day (grace period for corrections).
            # Uses date_modified (auto_now) so each save resets the window.
            elif self.date_modified >= timezone.now() - timedelta(days=1):
                return EditPermission(True, 'recorder')
        # Match participants can edit non-final match games (unless tournament restricts recording)
        if has_match:
            tournament = self.get_tournament()
            group = self.match.player_group
            if not self.final:
                # Group moderators can always edit their group's non-final match games,
                # regardless of the tournament's recording_access tier.
                if group and group.group_moderator_id == profile.id:
                    return EditPermission(True, 'group_moderator')
                if not tournament or tournament.players_can_record_matches():
                    if Profile.objects.filter(
                        tournament_participations__stage_participations__matchseat__series=self.match.series,
                        pk=profile.pk
                    ).exists():
                        return EditPermission(True, 'participant')
        # Admin: check before organizer so site admins are labeled "admin"
        # rather than "organizer" (Tournament.has_permission also passes for
        # admins, which would otherwise shadow this reason).
        if profile.admin:
            return EditPermission(True, 'admin')
        # Tournament organizer/moderator
        tournament = self.get_tournament()
        if tournament and tournament.has_permission(profile):
            return EditPermission(True, 'organizer')
        return EditPermission(False)

    class Meta:
        ordering = ['-date_posted']
        # Leaderboard/filter support. Every leaderboard query narrows games by some
        # combination of these columns and then joins efforts; before these indexes the
        # planner had only date_posted and the FKs, so it fell back to a full scan.
        # Composites lead with the selective column: `final` alone matches ~all rows
        # (non-final games are transient drafts), so it never leads.
        indexes = [
            models.Index(fields=['platform', 'final', 'test_match'],
                         name='game_platform_final_idx'),
            models.Index(fields=['round', 'final'], name='game_round_final_idx'),
            models.Index(fields=['official', 'final'], name='game_official_final_idx'),
        ]


class GameBookmark(models.Model):
    player = models.ForeignKey(Profile, on_delete=models.CASCADE)
    game = models.ForeignKey(Game, on_delete=models.CASCADE)
    public = models.BooleanField(default=False)
    date_posted = models.DateTimeField(default=timezone.now)
    def __str__(self):
        return f"{self.player.name}: {self.game.id}"

# This represents one seat of a game. A faction is required but a player is not.
class Effort(models.Model):
    class DominanceChoices(models.TextChoices):
        MOUSE = 'Mouse'
        FOX = 'Fox'
        RABBIT = 'Rabbit'
        BIRD = 'Bird'
        DARK = 'Dark'
        FROG = 'Frog'
        BEAR = 'Mountain King'
    class LeaderChoices(models.TextChoices):
        CHARISMATIC = 'Charismatic'
        DESPOT = 'Despot'
        COMMANDER = 'Commander'
        BUILDER = 'Builder'
    # class StatusChoices(models.TextChoices):
    #     ACTIVE = 'Active'
    #     ELIMINATED = 'Eliminated'

    seat = models.IntegerField(validators=[MinValueValidator(1)], null=True, blank=True)
    player = models.ForeignKey(Profile, on_delete=models.PROTECT, null=True, blank=True, related_name='efforts')
    faction = models.ForeignKey(Faction, on_delete=models.PROTECT, related_name='efforts', blank=True, null=True)
    vagabond = models.ForeignKey(Vagabond, on_delete=models.PROTECT, null=True, blank=True, default=None, related_name='efforts')
    captains = models.ManyToManyField(Vagabond, blank=True, related_name='efforts_as_captain')
    discarded_captain = models.ForeignKey(Vagabond, on_delete=models.PROTECT, null=True, blank=True, default=None, related_name='discarded_efforts')
    coalition_with = models.ForeignKey(Faction, on_delete=models.PROTECT, null=True, blank=True, related_name='efforts_in_coalition')
    dominance = models.CharField(max_length=20, choices=DominanceChoices.choices, null=True, blank=True)
    starting_leader = models.CharField(max_length=20, choices=LeaderChoices.choices, null=True, blank=True)
    brazen_demagogue = models.BooleanField(default=False)
    win = models.BooleanField(default=False)
    # Derived: this effort's share of the game's win (1 / number of winners, 0 for a
    # loss). Written by refresh_game_win_shares from the post-save Celery task.
    win_share = models.FloatField(default=0, editable=False)
    score = models.IntegerField(validators=[MinValueValidator(0)], null=True, blank=True)
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='efforts')
    faction_status = models.CharField(max_length=50, null=True, blank=True) #This should not be null.
    # notes = models.TextField(null=True, blank=True)
    date_posted = models.DateTimeField(default=timezone.now)
    date_modified = models.DateTimeField(auto_now=True)
    # player_status = models.CharField(max_length=50, choices=StatusChoices.choices, default=StatusChoices.ACTIVE)


    def save(self, *args, **kwargs):
        self.full_clean()  # This ensures the clean() method is called before saving
        super().save(*args, **kwargs)
        update_game = False
        if self.coalition_with and self.win:
            self.game.coalition_win = True
            update_game = True
        elif self.game.coalition_win and not self.game.efforts.filter(
                win=True, coalition_with__isnull=False).exists():
            # The flag was only ever set, so a coalition edited out of the game
            # left it stuck on (Elo and coalition-mode win rates read it). Deletes
            # are covered by refresh_game_win_shares.
            self.game.coalition_win = False
            update_game = True
        if update_game:
            self.game.save()

    def get_absolute_url(self):
        return self.game.get_absolute_url()

    def get_delete_url(self):
        kwargs = {
             "parent_id": self.game.id,
             "id": self.id,
        }
        return reverse("effort-delete", kwargs=kwargs)

    def available_scorecard(self, user):
        # Use Q to filter for scorecards made by the user, with no linked effort, matching faction and score
        scorecards = ScoreCard.objects.filter(
            Q(recorder=user.profile) &
            Q(effort=None) &
            Q(faction=self.faction) &
            Q(total_points=self.score)
        )

        if not scorecards.exists() and self.dominance:
            # Query dominance scorecards if no regular scorecards were found and dominance is True
            dominance_scorecards = ScoreCard.objects.filter(
                Q(recorder=user.profile) &
                Q(effort=None) &
                Q(faction=self.faction) &
                Q(dominance=True)
            )
            return dominance_scorecards.exists()

        # Return True if regular scorecards exist
        return scorecards.exists()


    class Meta:
        ordering = ['game', 'seat']
        # Leaderboard aggregation walks effort->game and groups by player/faction,
        # counting wins. Only single-column FK indexes existed before, and nothing on
        # `win`, so every board scanned and re-sorted the whole effort table.
        indexes = [
            models.Index(fields=['game', 'player'], name='effort_game_player_idx'),
            models.Index(fields=['game', 'faction'], name='effort_game_faction_idx'),
            models.Index(fields=['player', 'win'], name='effort_player_win_idx'),
            models.Index(fields=['faction', 'win'], name='effort_faction_win_idx'),
        ]


class SeatDraftOption(models.Model):
    """One option that was available to one seat during the faction draft.

    The draft unit is (faction, vagabond) — not faction alone — because all 12 vagabond
    variants share a single Faction row ("Vagabond") with the real identity on `vagabond`.
    Ranger and Thief are distinct draft options that would otherwise collapse into one.

    The draft runs in reverse seat order (seat 1 picks last), so a seat's pool is
    everything still unclaimed when it picked: size seat + 1. Rows exist only for drafted
    games — either undrafted field set — and are cached asynchronously by
    refresh_game_draft_options. Derived data: never edit directly.
    """
    effort = models.ForeignKey(Effort, on_delete=models.CASCADE, related_name='draft_options')
    faction = models.ForeignKey(Faction, on_delete=models.PROTECT, related_name='offered_in_efforts')
    vagabond = models.ForeignKey(
        Vagabond, on_delete=models.PROTECT, null=True, blank=True, related_name='offered_in_efforts'
    )
    # Denormalized from Effort.seat: primary grouping dimension of the headline query, and
    # Effort.seat carries NO index. NOTE seat is TURN ORDER and confounds draft position —
    # group winrate by pick_number, not seat.
    seat = models.PositiveSmallIntegerField(null=True, blank=True)
    # Draft position: 1 = picked first (from the full pool), n = picked last. Computed as
    # player_count + 1 - seat, since the draft runs in reverse seat order. NOT recoverable
    # from `seat` alone — the mapping depends on player_count, which varies.
    pick_number = models.PositiveSmallIntegerField(null=True, blank=True)
    # True when this option is the one the seat actually took. Denormalized so offer-rate
    # queries are a single aggregate over this table with no join back to Effort.
    chosen = models.BooleanField(default=False)

    def __str__(self):
        label = self.vagabond.title if self.vagabond else self.faction.title
        return f'Seat {self.seat}: {label}{" (chosen)" if self.chosen else ""}'

    class Meta:
        constraints = [
            # Coalesce because Postgres treats NULLs as distinct in a unique index, so a
            # plain unique_together would NOT prevent duplicate (effort, faction, NULL)
            # rows — and vagabond is NULL on most rows.
            models.UniqueConstraint(
                'effort', 'faction', Coalesce('vagabond', Value(0)),
                name='uniq_seat_draft_option',
            ),
        ]
        indexes = [
            # 'chosen' as a trailing column serves the offered-vs-declined split at no
            # extra cost over a bare ('faction','vagabond') index.
            models.Index(fields=['faction', 'vagabond', 'chosen']),
            models.Index(fields=['seat', 'faction', 'vagabond']),
            models.Index(fields=['pick_number', 'faction', 'vagabond']),
        ]


def filtered_winrate(player=None, faction=None, vagabond=None, deck=None, tournament=None, platform=None):
    """Win rate over Efforts, filtered by any combination of player, faction,
    vagabond, deck, tournament (series), and platform. Points follow
    settings.WIN_RATE_MODE (services/win_rate.py), in a single aggregate query
    so the result matches the site's leaderboards. Returns {total, games, win_points,
    win_rate, qs}, where `total` is the effort count (the win-rate denominator),
    `games` is the distinct game count for display, and `qs` is the filtered
    Effort queryset (e.g. for feeding Faction.leaderboard)."""
    qs = Effort.objects.filter(game__final=True, game__test_match=False)
    if player:
        qs = qs.filter(player=player)
    if faction:
        qs = qs.filter(faction=faction)
    if vagabond:
        qs = qs.filter(vagabond=vagabond)
    if deck:
        qs = qs.filter(game__deck=deck)
    if platform:
        qs = qs.filter(game__platform=platform)
    if tournament:
        # A game__in subquery, not a join through extra_rounds: the join repeats
        # effort rows, which a win_share Sum can't de-duplicate (see win_rate.py).
        qs = qs.filter(game__in=Game.objects.filter(
            game_counts_for_tournament_q(tournament)).values('pk'))
    from the_warroom.services.win_rate import points_annotations
    points = points_annotations()
    agg = qs.aggregate(
        total=Count('id', distinct=True),
        games=Count('game', distinct=True),
        win_points=points['points'],
    )
    total = agg['total'] or 0
    win_points = agg['win_points'] or 0
    win_rate = (win_points / total * 100) if total else 0.0
    return {'total': total, 'games': agg['games'] or 0, 'win_points': win_points, 'win_rate': win_rate, 'qs': qs}


# This is a collection of Turns that makes up the detailed point breakdown of a game. It should be linked to an effort and is marked as final when the total score matches with the effort's score.
class ScoreCard(models.Model):
    effort = models.OneToOneField(Effort, related_name='scorecard', on_delete=models.SET_NULL, null=True, blank=True)
    faction = models.ForeignKey(Faction, related_name='scorecards', on_delete=models.CASCADE)
    recorder = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True)
    description = models.TextField(blank=True)
    date_posted = models.DateTimeField(default=timezone.now)
    game_group = models.CharField(max_length=100, null=True, blank=True)

    total_points = models.IntegerField(default=0)
    total_battle_points = models.IntegerField(default=0)
    total_crafting_points = models.IntegerField(default=0)
    total_faction_points = models.IntegerField(default=0)
    total_other_points = models.IntegerField(default=0)
    total_generic_points = models.IntegerField(default=0)
    dominance = models.BooleanField(default=False)
    final = models.BooleanField(default=False)

    # Per-turn point breakdown, stored as a list of dicts sorted by turn_number.
    # Replaces the TurnScore child model. See get_turns()/set_turns() below.
    turns_data = models.JSONField(default=list, blank=True)
    # True when turns use the detailed category points (battle/crafting/faction/other)
    # rather than generic points. Recomputed by set_turns().
    is_detailed = models.BooleanField(default=False)

    # Fields carried on each turn dict (game_points_total is derived and appended).
    TURN_POINT_FIELDS = (
        'battle_points', 'crafting_points', 'faction_points',
        'other_points', 'generic_points', 'total_points',
    )
    DETAIL_POINT_FIELDS = ('battle_points', 'crafting_points', 'faction_points', 'other_points')

    def get_turns(self):
        """Return the turn dicts sorted by turn_number. Each already carries a
        cumulative ``game_points_total``; a ``game_points`` alias is added for the
        API/chart consumers that expect that key. Single source of truth for reads."""
        turns = sorted(self.turns_data or [], key=lambda t: t.get('turn_number', 0))
        out = []
        for t in turns:
            d = dict(t)
            d['game_points'] = d.get('game_points_total', 0)
            out.append(d)
        return out

    @property
    def turn_count(self):
        return len(self.turns_data or [])

    def any_turn_dominance(self):
        return any(t.get('dominance') for t in (self.turns_data or []))

    def set_turns(self, turns):
        """Single write entry point for turns_data. Normalizes/zero-fills point
        fields, sorts by the given order, renumbers contiguously from 1, recomputes
        each cumulative ``game_points_total`` from ``total_points``, and syncs the
        ``dominance``/``is_detailed`` flags. Does NOT recompute ``total_points`` from
        the category fields — it is stored verbatim as entered."""
        normalized = []
        for turn in turns:
            row = {f: int(turn.get(f) or 0) for f in self.TURN_POINT_FIELDS}
            row['dominance'] = bool(turn.get('dominance'))
            normalized.append((turn.get('turn_number', 0), row))

        # Preserve incoming order for equal turn_numbers, then renumber 1..N.
        normalized.sort(key=lambda pair: pair[0])
        running = 0
        rebuilt = []
        for index, (_orig_number, row) in enumerate(normalized, start=1):
            running += row['total_points']
            row['turn_number'] = index
            row['game_points_total'] = running
            rebuilt.append(row)

        self.turns_data = rebuilt
        self.dominance = any(r['dominance'] for r in rebuilt)
        self.is_detailed = any(
            any(r[f] for f in self.DETAIL_POINT_FIELDS) for r in rebuilt
        )

    def efforts_available(self):
        if self.effort:
            return False
        if self.dominance:
            # If self.dominance is True, filter for efforts where dominance is not null
            available_efforts = Effort.objects.filter(
                Q(game__efforts__player=self.recorder) |  # Player is linked to the game
                Q(game__recorder=self.recorder),  # Recorder is the current user
                scorecard=None, faction=self.faction,  # Effort has no associated scorecard
                dominance__isnull=False
            ).exists()
            # print(f'Faction: {self.faction} - Dominance')
        else:
            # If self.dominance is False, filter for efforts with no dominance and score matching
            available_efforts = Effort.objects.filter(
                Q(game__efforts__player=self.recorder) |  # Player is linked to the game
                Q(game__recorder=self.recorder),  # Recorder is the current user
                scorecard=None, faction=self.faction,
                score=self.total_points,  # Effort has no associated scorecard
                game__final=True
            ).exists()
            available_test_efforts = Effort.objects.filter(
                Q(game__efforts__player=self.recorder) |  # Player is linked to the game
                Q(game__recorder=self.recorder),  # Recorder is the current user
                scorecard=None, faction=self.faction,
                score=self.total_points,  # Effort has no associated scorecard
                game__final=True
            )
           
        return available_efforts

    
    def __str__(self):
        return f"{self.faction} - {self.total_points} points"
    
    def get_absolute_url(self):
        return reverse("detail-scorecard", kwargs={"id": self.id})
    class Meta:
        ordering = ['-date_posted']

    def save(self, *args, recalculate_game_points=False, **kwargs):
        super().save(*args, **kwargs)
        
        # Recalculate if explicitly requested
        if recalculate_game_points:
            self.recalculate_all_game_points()
    
    def recalculate_all_game_points(self):
        """Recalculate game_points for all turns"""
        turns = self.turns.all().order_by('turn_number')
        running_total = 0
        updates = []
        
        for turn in turns:
            running_total += turn.total_points
            if turn.game_points_total != running_total:
                turn.game_points_total = running_total
                updates.append(turn)
        
        if updates:
            TurnScore.objects.bulk_update(updates, ['game_points_total'])


# This is the poorly named segment of a Scorecard that contains the point breakdown for each Turn
class TurnScore(models.Model):
    scorecard = models.ForeignKey(ScoreCard, related_name='turns', on_delete=models.CASCADE, null=True, blank=True)
    turn_number = models.IntegerField(default=0, validators=[MinValueValidator(1)])
    battle_points = models.IntegerField(default=0)
    crafting_points = models.IntegerField(default=0)
    faction_points = models.IntegerField(default=0)
    other_points = models.IntegerField(default=0)
    generic_points = models.IntegerField(default=0)
    total_points = models.IntegerField(default=0)
    dominance = models.BooleanField(default=False)
    game_points_total = models.IntegerField(default=0)


    def __str__(self):
            return f"Turn {self.turn_number} - Total Points: {self.total_points}"
    class Meta:
        unique_together = ('scorecard', 'turn_number')  # Ensure each game has only one entry per turn_number
        ordering = ['scorecard', 'turn_number']


# ============================================================================
# Player Grouping Models
# ============================================================================

class PlayerGroup(models.Model):
    """
    A group of players for a specific round. Tracks availability overlap metrics.
    """
    round = models.ForeignKey(
        Round,
        on_delete=models.CASCADE,
        related_name='player_groups',
        help_text="The round this group belongs to"
    )

    # Members (M2M to TournamentPlayer)
    tournament_players = models.ManyToManyField(
        'TournamentPlayer',
        blank=True,
        related_name='player_groups',
        help_text="Players assigned to this group"
    )
    best_fit_players = models.ManyToManyField(
        'TournamentPlayer',
        blank=True,
        related_name='best_fit_groups',
        help_text="Players not in the group with good availability overlap"
    )

    # Group-level metadata
    created_by = models.ForeignKey(
        Profile,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='created_player_groups'
    )
    created_via = models.CharField(
        max_length=20,
        choices=Stage.GroupingTypeChoices.choices,
        blank=True,
        help_text="How this group was created"
    )

    # Identification
    group_number = models.PositiveSmallIntegerField(
        default=1,
        help_text="Sequential number within the round"
    )
    name = models.CharField(
        max_length=100,
        blank=True,
        help_text="Optional custom name for this group"
    )
    discord_thread = models.URLField(
        max_length=500,
        blank=True,
        help_text="Discord thread URL for this group"
    )
    video_link = models.URLField(
        max_length=500,
        blank=True,
        help_text="Video stream/recording URL for this group"
    )
    group_moderator = models.ForeignKey(
        Profile,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='moderated_player_groups',
        help_text="Profile who can record scheduled games for this group, even if not a tournament moderator or group member."
    )



    video_platform = models.CharField(
        max_length=10,
        blank=True,
        choices=VideoPlatformChoices.choices,
        help_text="Auto-detected from video_link URL"
    )

    # Availability metrics (for availability-based sessions)
    all_hours = models.JSONField(
        default=list,
        help_text="List of hour-of-week integers (0-167) where any members are available"
    )
    overlap_hours = models.JSONField(
        default=list,
        help_text="List of hour-of-week integers (0-167) where all members overlap"
    )
    total_overlap_hours = models.PositiveSmallIntegerField(
        default=0,
        help_text="Total number of overlapping hours"
    )
    best_consecutive_block = models.PositiveSmallIntegerField(
        default=0,
        help_text="Length of longest consecutive overlapping block"
    )
    days_with_overlap = models.JSONField(
        default=list,
        help_text="List of day indices (0-6) that have overlapping hours"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['round', 'group_number']
        unique_together = ('round', 'group_number')
        verbose_name = 'Player Group'
        verbose_name_plural = 'Player Groups'

    def __str__(self):
        if self.name:
            return self.name
        return f"Group {self.group_number}"

    def save(self, *args, **kwargs):
        if self.video_link:
            if 'twitch.tv' in self.video_link:
                self.video_platform = VideoPlatformChoices.TWITCH
            elif 'youtube.com' in self.video_link or 'youtu.be' in self.video_link:
                self.video_platform = VideoPlatformChoices.YOUTUBE
            else:
                self.video_platform = ''
        else:
            self.video_platform = ''
        super().save(*args, **kwargs)

    @property
    def members(self):
        """Return profiles of players in this group."""
        return Profile.objects.filter(
            tournament_participations__player_groups=self
        )

    @property
    def member_count(self):
        """Return count of players in this group."""
        return self.tournament_players.count()

    def recalculate_overlap(self, schedules=None):
        """
        Recalculate overlap metrics from the members' PlayerSchedules.
        Should be called after adding/removing members.
        Only meaningful for availability-based grouping.

        `schedules` is an optional {profile_id: hours} mapping from
        schedules_for(). This method is called inside loops over many groups, so
        callers that already resolved a roster should pass it in rather than
        letting every group re-query.
        """
        from the_gatehouse.models import schedules_for
        from the_gatehouse.services.availability import week_start_for

        if self.round.stage.grouping_type != Stage.GroupingTypeChoices.AVAILABILITY:
            self._clear_overlap_metrics()
            return

        grouped_players = self.tournament_players.all()

        if not grouped_players.exists():
            self._clear_overlap_metrics()
            return

        if schedules is None:
            # Prefer a player's Day by Day row for the round's own week when
            # they have one; falls through to their General Availability
            # otherwise (see schedules_for's precedence chain) -- a no-op for
            # every player who has never set week-specific availability.
            #
            # NOTE: a fallback player's standing row is encoded against the fixed
            # reference week (services.availability._REFERENCE_MONDAY), not this
            # round's real week, so intersecting it against another player's
            # week-specific (real-dated) row can be off by up to an hour in a
            # DST-observing zone whose DST state differs between the two.
            # Accepted, pre-existing tradeoff (same one _REFERENCE_MONDAY already
            # documents); not pursued further here.
            week_start = (week_start_for(self.round.start_date)
                          if self.round.start_date else None)
            schedules = schedules_for(
                [p.profile_id for p in grouped_players], week_start=week_start,
            )

        # Collect availability for each member. Read live from the schedule, so an
        # edit is reflected without any re-sync.
        availability_sets = []
        for player in grouped_players:
            hours = schedules.get(player.profile_id)
            if hours:
                availability_sets.append(set(hours))

        if not availability_sets:
            self._clear_overlap_metrics()
            return

        # Calculate intersection of all availability (hours where ALL members overlap)
        overlap = availability_sets[0]
        for avail_set in availability_sets[1:]:
            overlap = overlap.intersection(avail_set)

        # Calculate union of all availability (hours where ANY member is available)
        all_hours = set()
        for avail_set in availability_sets:
            all_hours = all_hours.union(avail_set)

        self.all_hours = sorted(list(all_hours))
        self.overlap_hours = sorted(list(overlap))
        self.total_overlap_hours = len(overlap)
        self.best_consecutive_block = self._calculate_best_consecutive(overlap)
        self.days_with_overlap = self._calculate_days_with_overlap(overlap)
        self.save(update_fields=[
            'all_hours', 'overlap_hours', 'total_overlap_hours',
            'best_consecutive_block', 'days_with_overlap'
        ])

    def _clear_overlap_metrics(self):
        self.all_hours = []
        self.overlap_hours = []
        self.total_overlap_hours = 0
        self.best_consecutive_block = 0
        self.days_with_overlap = []
        self.save(update_fields=[
            'all_hours', 'overlap_hours', 'total_overlap_hours',
            'best_consecutive_block', 'days_with_overlap'
        ])

    def _calculate_best_consecutive(self, hours_set):
        """Find longest consecutive run in hour-of-week set."""
        if not hours_set:
            return 0
        sorted_hours = sorted(hours_set)
        max_consecutive = 1
        current = 1
        for i in range(1, len(sorted_hours)):
            if sorted_hours[i] == sorted_hours[i - 1] + 1:
                current += 1
                max_consecutive = max(max_consecutive, current)
            else:
                current = 1
        return max_consecutive

    def _calculate_days_with_overlap(self, hours_set):
        """Determine which days have overlapping availability."""
        days = set()
        for hour in hours_set:
            day_index = hour // 24
            days.add(day_index)
        return sorted(list(days))

    def get_overlap_display(self):
        """Return human-readable overlap summary."""
        if not self.total_overlap_hours:
            return "No overlapping hours"

        day_names = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
        days_display = ', '.join(day_names[d] for d in self.days_with_overlap if d < 7)

        return f"{self.total_overlap_hours}h across {len(self.days_with_overlap)} days ({days_display}), best block: {self.best_consecutive_block}h"


class TournamentPlayer(models.Model):

    class StatusChoices(models.TextChoices):
        REGISTERED = 'registered', 'Registered'
        WAITLIST = 'waitlist', 'On Waitlist'
        ELIMINATED = 'eliminated', 'Eliminated'

    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='tournament_participations')
    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='tournament_players')
    survey_response = models.ForeignKey(
        'the_tavern.SurveyResponse',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='tournament_players',
        help_text="The response that provided this player's availability"
    )
    status = models.CharField(
        max_length=16,
        choices=StatusChoices.choices,
        default=StatusChoices.REGISTERED
    )
    # Availability is NOT stored here. It lives on the_gatehouse.PlayerSchedule,
    # resolved per player as "their Day by Day row for the week, else their General
    # Availability" -- see schedules_for(). That way a player who sets availability on their
    # profile counts even if they never answered a survey, and an edit takes effect
    # without any re-sync.

    waitlist_position = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        unique_together = ('tournament', 'profile')
        ordering = ['profile__display_name']
        verbose_name = 'Tournament Player'
        verbose_name_plural = 'Tournament Players'
        indexes = [
            models.Index(fields=['tournament', 'status']),
            models.Index(fields=['profile', 'status']),
        ]

    def __str__(self):
        return f"{self.profile.display_name} ({self.get_status_display()})"

    def set_status(self, status):
        """Set status and manage waitlist_position consistently."""
        self.status = status
        if status == self.StatusChoices.WAITLIST and self.waitlist_position is None:
            max_pos = TournamentPlayer.objects.filter(
                tournament=self.tournament,
                status=self.StatusChoices.WAITLIST,
            ).aggregate(Max('waitlist_position'))['waitlist_position__max'] or 0
            self.waitlist_position = max_pos + 1
        elif status != self.StatusChoices.WAITLIST:
            self.waitlist_position = None

class StageParticipant(models.Model):
    class ParticipantStatus(models.TextChoices):
        ACTIVE = 'active', 'Active'
        ELIMINATED = 'eliminated', 'Eliminated'
        WITHDRAWN = 'withdrawn', 'Withdrawn'
        ADVANCED = 'advanced', 'Advanced'
    stage = models.ForeignKey(Stage, on_delete=models.CASCADE, related_name='participants')
    tournament_player = models.ForeignKey(TournamentPlayer, on_delete=models.CASCADE, related_name='stage_participations')
    seed = models.IntegerField(null=True, blank=True)
    status = models.CharField(
        max_length=50,
        choices=ParticipantStatus.choices,
        default=ParticipantStatus.ACTIVE
    )

    @classmethod
    def status_for(cls, tournament_player):
        """The status a tournament player joins a stage with: eliminated players
        stay eliminated (so they aren't grouped again); everyone else, waitlisted
        players included, joins active."""
        if tournament_player.status == TournamentPlayer.StatusChoices.ELIMINATED:
            return cls.ParticipantStatus.ELIMINATED
        return cls.ParticipantStatus.ACTIVE

class MatchSeat(models.Model):
    series = models.ForeignKey(MatchSeries, on_delete=models.CASCADE)
    stage_participant = models.ForeignKey(StageParticipant, on_delete=models.CASCADE)
    seat_number = models.IntegerField(null=True, blank=True)

# Only meaningful with a guild linked AND the bot in it: the reminder posts
# into the player group's thread, and remind_upcoming_matches re-checks both
# at send time.
class ScheduledGameReminder(models.Model):
    """One pre-match ping. A series may have several -- 60 minutes before AND
    10 minutes before -- so this is a row per reminder rather than a field on
    Tournament. No rows means the series sends none; that is the "off" switch,
    which is why 0 can be a real value here (ping at start time) where the old
    single field had to reserve NULL for "off"."""

    tournament = models.ForeignKey(
        Tournament, on_delete=models.CASCADE, related_name='reminders')
    match_reminder_minutes = models.PositiveIntegerField(
        verbose_name="Match Reminder Lead Time (minutes)",
        default=60,
        help_text=(
            "How long before the scheduled start this ping is sent. Each "
            "reminder you add is sent separately, so 60 and 10 means two "
            "pings. Use 0 to ping at the start time."
        ),
    )
    reminder_text = models.CharField(
        max_length=100,
        default="your match starts soon",
        verbose_name="Match Reminder Text",
        help_text=(
            "Your wording for this ping. The message is assembled as: player "
            "tags, the game number when the series has more than one game, "
            "this text, the start time, then the moderator. Nothing else is "
            "added around it, so write it as a full phrase."
        ),
    )

    class Meta:
        # Longest lead first, so the list reads in the order the pings go out.
        ordering = ['-match_reminder_minutes']
        constraints = [
            # Two rows at the same lead time would ping the roster twice for
            # one moment. The form can't express it and neither can the DB.
            models.UniqueConstraint(
                fields=['tournament', 'match_reminder_minutes'],
                name='uniq_reminder_per_lead'),
        ]

    def __str__(self):
        return f"{self.match_reminder_minutes}m before ({self.tournament})"


class MatchReminderSent(models.Model):
    """One row per reminder actually posted for one match.

    THE at-most-once claim: the unique constraint below is what stops two
    workers both pinging a roster. A table rather than a timestamp on the match
    because one timestamp cannot say "the 60-minute ping went out but the
    10-minute one has not".

    Cleared by Match.save() when scheduled_time moves -- a reminder already
    sent describes a time that no longer applies.
    """

    match = models.ForeignKey(
        Match, on_delete=models.CASCADE, related_name='reminders_sent')
    reminder = models.ForeignKey(
        ScheduledGameReminder, on_delete=models.CASCADE,
        related_name='sent_records')
    # Written explicitly from the sweep's own `now`, NOT auto_now_add: one pass
    # stamps every reminder it sends identically, and a test can set it.
    sent_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['match', 'reminder'], name='uniq_match_reminder_sent'),
        ]
        indexes = [
            # Nothing reads this today. It is here for a future age-based
            # prune (sent_at__lt=cutoff), which is far cheaper to index now
            # than to migrate onto a table already holding live rows.
            models.Index(fields=['sent_at'], name='match_reminder_sent_idx'),
        ]

    def __str__(self):
        return f"{self.reminder} -> {self.match}"