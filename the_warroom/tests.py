import json
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.auth.signals import user_logged_in
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models import Prefetch
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from datetime import date, datetime, timedelta, timezone as dt_timezone

from the_gatehouse.models import (
    DiscordGuild, Profile, PlayerSchedule, schedules_for,
)
from the_databot.models import (
    GuildLFGRole, LFGThread, LFGSeat, LFGDraft, LFGDraftPick,
    BoxScoreUploadToken,
)
from the_databot.services.lfg_game import lfg_option_querysets
from the_keep.models import (
    Deck, Faction, Hireling, Landmark, Map, StatusChoices, Tweak, Vagabond,
)
from the_warroom.services.box_score_import import (
    BoxScoreImportError, assign_assumed_steam_ids, is_plausible_steam_id,
    normalize_turns, parse_box_score_json, resolve_import,
    resolve_participant_player, resolve_participant_players,
    validate_participants,
)
from the_gatehouse.signals import user_logged_in_handler
from the_warroom.forms import GameCreateForm
from the_databot.tasks import create_match_threads_task
from the_warroom.services.grouping import GroupingService
from the_warroom.models import (
    CompetitionStatus, Effort, FormatChoices, Game, Match, MatchReminderSent, MatchSeat,
    MatchSeries, PlayerGroup, Round, ScheduledGameReminder, Stage,
    StageParticipant, Tournament, TournamentPlayer,
)
from the_warroom.views import (
    _can_record_match, user_can_record_in_round, _prefill_undrafted,
)


class GuildRecordingAccessTests(TestCase):
    """The GUILD recording_access tier lets any member of the linked guild
    record games, even if they are not a stage participant."""

    def setUp(self):
        self.guild = DiscordGuild.objects.create(guild_id="1001", name="Test Guild")

        self.member = Profile.objects.create(discord="member")
        self.member.guilds.add(self.guild)

        self.outsider = Profile.objects.create(discord="outsider")

        self.tournament = Tournament.objects.create(
            name="Guild Tournament",
            guild=self.guild,
            recording_access=Tournament.RecordingAccessTypes.GUILD,
        )

    def test_member_can_record_under_guild_access(self):
        self.assertTrue(self.tournament.guild_members_can_record(self.member))

    def test_non_member_cannot_record(self):
        self.assertFalse(self.tournament.guild_members_can_record(self.outsider))

    def test_lower_tier_denies_guild_members(self):
        self.tournament.recording_access = Tournament.RecordingAccessTypes.REGISTERED
        self.tournament.save()
        self.assertFalse(self.tournament.guild_members_can_record(self.member))

    def test_cleared_guild_denies_members(self):
        self.tournament.guild = None
        self.tournament.save()
        self.assertFalse(self.tournament.guild_members_can_record(self.member))

    def test_helpers_include_guild_tier(self):
        self.assertTrue(self.tournament.players_can_record_matches())
        self.assertTrue(self.tournament.players_can_record_standalone())


class GameCreateFormGuildRoundTests(TestCase):
    """A guild-only user (not a stage participant) sees a round only when the
    tournament grants GUILD recording access."""

    def setUp(self):
        self.guild = DiscordGuild.objects.create(guild_id="2002", name="Round Guild")

        self.user = User.objects.create_user(username="guildonly", password="x")
        self.user.profile.guilds.add(self.guild)

        self.tournament = Tournament.objects.create(
            name="Round Tournament",
            guild=self.guild,
            recording_access=Tournament.RecordingAccessTypes.GUILD,
            is_active=True,
        )
        self.stage = Stage.objects.create(
            tournament=self.tournament, name="Stage 1", order=1, is_active=True
        )
        self.round = Round.objects.create(
            stage=self.stage, round_number=1, is_active=True
        )

    def _round_ids(self):
        form = GameCreateForm(profile=self.user.profile)
        return set(form.fields['round'].queryset.values_list('id', flat=True))

    def test_guild_member_sees_round_under_guild_access(self):
        self.assertIn(self.round.id, self._round_ids())

    def test_guild_member_hidden_under_registered_access(self):
        self.tournament.recording_access = Tournament.RecordingAccessTypes.REGISTERED
        self.tournament.save()
        self.assertNotIn(self.round.id, self._round_ids())


class GameCreateFormProfileWithoutUserTests(TestCase):
    """The form takes a Profile, so it must build for one with NO linked User.

    That is not hypothetical: a box score uploaded through Discord records as the
    uploader's Profile, and ensure_profile_from_discord creates those without a
    User at all (Profile.user is nullable). The form used to read
    `user.profile.weird` unguarded, which made this case an AttributeError --
    i.e. unrecordable.
    """

    def test_a_profile_with_no_user_can_build_the_form(self):
        profile = Profile.objects.create(discord="nouserhere", discord_id="404404")
        self.assertIsNone(profile.user)

        form = GameCreateForm(profile=profile)  # must not raise

        # A bot-made profile is OUTCAST, so it gets the restricted content set.
        self.assertFalse(form.fields['deck'].queryset.filter(official=False).exists())

    def test_no_profile_at_all_falls_back_to_official_content(self):
        """Least privilege, not a crash: an absent profile is treated as
        non-Weird rather than being allowed everything."""
        form = GameCreateForm(profile=None)

        for field in ('deck', 'map', 'landmarks', 'tweaks', 'hirelings'):
            self.assertFalse(
                form.fields[field].queryset.filter(official=False).exists(),
                f"{field} should be restricted to official content")

    def test_no_profile_offers_no_rounds(self):
        """The round queryset is built inside `if profile:`, so no profile means
        no tournament rounds to record into."""
        form = GameCreateForm(profile=None)
        self.assertEqual(list(form.fields['round'].queryset), [])


class PlayableRoundGuildTests(TestCase):
    """user_can_record_in_round (which drives the nav-header New Game button /
    playable_round) honors guild membership under GUILD access."""

    def setUp(self):
        self.guild = DiscordGuild.objects.create(guild_id="3003", name="Nav Guild")

        self.member = User.objects.create_user(username="navmember", password="x")
        self.member.profile.guilds.add(self.guild)

        self.outsider = User.objects.create_user(username="navoutsider", password="x")

        self.tournament = Tournament.objects.create(
            name="Nav Tournament",
            guild=self.guild,
            recording_access=Tournament.RecordingAccessTypes.GUILD,
            is_active=True,
        )
        self.stage = Stage.objects.create(
            tournament=self.tournament, name="Stage 1", order=1, is_active=True
        )
        self.round = Round.objects.create(
            stage=self.stage, round_number=1, is_active=True
        )

    def test_guild_member_can_record_in_round(self):
        self.assertTrue(user_can_record_in_round(self.round, self.member))

    def test_non_member_cannot_record_in_round(self):
        self.assertFalse(user_can_record_in_round(self.round, self.outsider))

    def test_guild_member_denied_under_lower_tier(self):
        self.tournament.recording_access = Tournament.RecordingAccessTypes.REGISTERED
        self.tournament.save()
        self.assertFalse(user_can_record_in_round(self.round, self.member))


class GuildMatchRecordingTests(TestCase):
    """Under GUILD access a guild member may record standalone games, but NOT
    match games -- match recording stays limited to seated participants (and
    managers/group moderators). Guarded by _can_record_match."""

    def setUp(self):
        self.guild = DiscordGuild.objects.create(guild_id="4004", name="Match Guild")

        self.member = User.objects.create_user(username="matchmember", password="x")
        self.member.profile.guilds.add(self.guild)

        self.tournament = Tournament.objects.create(
            name="Match Tournament",
            guild=self.guild,
            recording_access=Tournament.RecordingAccessTypes.GUILD,
            is_active=True,
        )
        self.stage = Stage.objects.create(
            tournament=self.tournament, name="Stage 1", order=1, is_active=True
        )
        self.round = Round.objects.create(
            stage=self.stage, round_number=1, is_active=True
        )
        self.series = MatchSeries.objects.create(round=self.round)
        self.match = Match.objects.create(round=self.round, series=self.series)

    def test_guild_member_cannot_record_match(self):
        # Guild membership grants standalone recording, but the member is not
        # seated in this match's series, so match recording must be denied.
        self.assertFalse(_can_record_match(self.member.profile, self.match))


class ExtraRoundsCountingTests(TestCase):
    """A game in tournament A's round can also be counted in tournament B via
    extra_rounds, without joining B's bracket/primary-round relations."""

    def setUp(self):
        # Tournament A (the game's primary home)
        self.tour_a = Tournament.objects.create(name="Discord Tournament", is_active=True)
        self.stage_a = Stage.objects.create(tournament=self.tour_a, name="A1", order=1, is_active=True)
        self.round_a = Round.objects.create(stage=self.stage_a, round_number=1, is_active=True)

        # Tournament B (the aggregate that should also count the game)
        self.tour_b = Tournament.objects.create(name="2026 Games", is_active=True)
        self.stage_b = Stage.objects.create(tournament=self.tour_b, name="B1", order=1, is_active=True)
        self.round_b = Round.objects.create(stage=self.stage_b, round_number=1, is_active=True)

        self.player = Profile.objects.create(discord="player1")
        self.game = Game.objects.create(round=self.round_a, final=True)
        Effort.objects.create(game=self.game, player=self.player)

    def test_baseline_counts_only_primary(self):
        self.assertEqual(self.tour_a.game_count(), 1)
        self.assertEqual(self.tour_b.game_count(), 0)

    def test_extra_round_counts_in_both_tournaments(self):
        self.game.extra_rounds.add(self.round_b)
        self.assertEqual(self.tour_a.game_count(), 1)
        self.assertEqual(self.tour_b.game_count(), 1)
        self.assertEqual(self.round_b.game_count(), 1)
        self.assertEqual(self.stage_b.game_count(), 1)

    def test_extra_round_counts_players(self):
        self.game.extra_rounds.add(self.round_b)
        self.assertEqual(self.tour_b.all_player_count(), 1)
        self.assertEqual(self.round_b.all_player_count, 1)

    def test_no_double_count_when_both_rounds_same_tournament(self):
        # An extra round within the SAME tournament must not double-count the game.
        other_round_a = Round.objects.create(stage=self.stage_a, round_number=2, is_active=True)
        self.game.extra_rounds.add(other_round_a)
        self.assertEqual(self.tour_a.game_count(), 1)

    def test_extra_round_excluded_from_primary_relations(self):
        self.game.extra_rounds.add(self.round_b)
        # Bucket B (primary-only) relations must ignore the extra association.
        self.assertNotIn(self.game, self.round_b.games.all())
        self.assertFalse(Game.objects.filter(round=self.round_b).exists())
        self.assertEqual(self.game.get_tournament(), self.tour_a)


@override_settings(WIN_RATE_MODE='win_share')
class ExtraRoundsLeaderboardAggregateTests(TestCase):
    """Leaderboard AGGREGATES (not just counts) must not double-count a game that
    reaches a tournament through several rounds.

    ExtraRoundsCountingTests covers game_count()/all_player_count(). These cover the
    win-rate path, which spans the same round/extra_rounds OR but multiplies effort
    rows rather than game rows -- the failure mode is a doubled win count on a series
    leaderboard, not a doubled game count.
    """

    def setUp(self):
        self.tour_a = Tournament.objects.create(name="Aggregate Tournament", is_active=True)
        self.stage_a = Stage.objects.create(tournament=self.tour_a, name="A1", order=1, is_active=True)
        self.round_a = Round.objects.create(stage=self.stage_a, round_number=1, is_active=True)

        self.tour_b = Tournament.objects.create(name="Other Tournament", is_active=True)
        self.stage_b = Stage.objects.create(tournament=self.tour_b, name="B1", order=1, is_active=True)
        self.round_b = Round.objects.create(stage=self.stage_b, round_number=1, is_active=True)

        self.player = Profile.objects.create(discord="agg_player")
        self.faction = Faction.objects.create(title="Agg Faction", type="M", reach=5,
                                              animal="cat", designer=self.player)
        self.game = Game.objects.create(round=self.round_a, final=True, test_match=False)
        Effort.objects.create(game=self.game, player=self.player,
                              faction=self.faction, win=True)
        # The post-commit Celery task never runs inside a TestCase.
        from the_warroom.services.win_share_service import refresh_game_win_shares
        refresh_game_win_shares(self.game)

    def _winrate(self, tournament):
        from the_warroom.models import filtered_winrate
        return filtered_winrate(player=self.player, tournament=tournament)

    def test_or_across_extra_rounds_multiplies_raw_rows(self):
        """Documents WHY the dedup below is required.

        The round/extra_rounds OR emits two independent join chains, so a game reaching
        the tournament through several legs yields the SAME effort row more than once.
        Two separate safeguards currently mask this -- the queryset-level .distinct() and
        the distinct=True on each Count in filtered_winrate -- so removing only one keeps
        totals correct, and a test asserting only on totals will not notice. This test
        pins the underlying duplication directly.

        Measured threshold: duplication begins at TWO extra rounds in the same
        tournament (one extra round still collapses to a single row), and the raw row
        count then scales with the number of extra rounds.
        """
        from the_warroom.models import effort_counts_for_tournament_q

        def raw_rows():
            return list(Effort.objects
                        .filter(game__final=True, player=self.player)
                        .filter(effort_counts_for_tournament_q(self.tour_a))
                        .values_list('id', flat=True))

        # One extra round: no multiplication yet.
        self.game.extra_rounds.add(
            Round.objects.create(stage=self.stage_a, round_number=2, is_active=True))
        self.assertEqual(len(raw_rows()), 1)

        # Two extra rounds: the same effort row now comes back twice.
        self.game.extra_rounds.add(
            Round.objects.create(stage=self.stage_a, round_number=3, is_active=True))
        ids = raw_rows()
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(set(ids)), 1, "same effort row, duplicated by the OR")

        # Three: scales with the number of legs.
        self.game.extra_rounds.add(
            Round.objects.create(stage=self.stage_a, round_number=4, is_active=True))
        self.assertEqual(len(raw_rows()), 3)

        # Dedup must bring it back to one.
        self.assertEqual(
            Effort.objects.filter(game__final=True, player=self.player)
            .filter(effort_counts_for_tournament_q(self.tour_a)).distinct().count(), 1)

    def test_duplicate_legs_do_not_inflate(self):
        """Primary round AND two extra rounds, all inside the SAME tournament.

        This is the regression guard: the game counts once, so the player has exactly
        one effort and one win -- not two or three.
        """
        extra1 = Round.objects.create(stage=self.stage_a, round_number=2, is_active=True)
        extra2 = Round.objects.create(stage=self.stage_a, round_number=3, is_active=True)
        self.game.extra_rounds.add(extra1, extra2)

        stats = self._winrate(self.tour_a)
        self.assertEqual(stats['total'], 1)
        self.assertEqual(stats['games'], 1)
        self.assertEqual(stats['win_points'], 1)
        self.assertEqual(stats['win_rate'], 100.0)

    def test_leaderboard_boards_do_not_inflate_across_duplicate_legs(self):
        """The rendered boards themselves -- not just filtered_winrate -- must show one
        effort and one win for a game that reaches the tournament through three legs."""
        extra1 = Round.objects.create(stage=self.stage_a, round_number=2, is_active=True)
        extra2 = Round.objects.create(stage=self.stage_a, round_number=3, is_active=True)
        self.game.extra_rounds.add(extra1, extra2)

        qs = self._winrate(self.tour_a)['qs']
        players = Profile.leaderboard(effort_qs=qs, limit=10, game_threshold=1)
        self.assertEqual(len(players), 1)
        self.assertEqual(players[0].total_efforts, 1)
        self.assertEqual(players[0].tourney_points, 1)
        self.assertEqual(players[0].win_rate, 100.0)

        factions = Faction.leaderboard(effort_qs=qs, limit=10, game_threshold=1)
        self.assertEqual(len(factions), 1)
        self.assertEqual(factions[0].total_efforts, 1)
        self.assertEqual(factions[0].tourney_points, 1)

    def test_extra_round_only_still_counts(self):
        """A game whose ONLY link to tournament B is via extra_rounds still counts."""
        self.game.extra_rounds.add(self.round_b)

        stats = self._winrate(self.tour_b)
        self.assertEqual(stats['total'], 1)
        self.assertEqual(stats['win_rate'], 100.0)

    def test_game_with_no_primary_round_counts_via_extra(self):
        """round=None is legitimate: a game can reach a tournament purely via extras."""
        self.game.round = None
        self.game.save()
        self.game.extra_rounds.add(self.round_b)

        stats = self._winrate(self.tour_b)
        self.assertEqual(stats['total'], 1)
        self.assertEqual(stats['win_rate'], 100.0)

    def test_unrelated_tournament_counts_nothing(self):
        tour_c = Tournament.objects.create(name="Unrelated", is_active=True)
        stats = self._winrate(tour_c)
        self.assertEqual(stats['total'], 0)

    def test_roster_aggregate_matches_across_duplicate_legs(self):
        """The roster shape used by the series leaderboard page agrees with
        filtered_winrate even when the game reaches the tournament twice."""
        from django.db.models import Count, Q
        from the_warroom.models import effort_counts_for_tournament_q

        extra1 = Round.objects.create(stage=self.stage_a, round_number=2, is_active=True)
        self.game.extra_rounds.add(extra1)

        counts_q = effort_counts_for_tournament_q(self.tour_a, prefix='efforts__game')
        row = (Profile.objects.filter(counts_q).distinct().annotate(
            total_efforts=Count('efforts', distinct=True,
                                filter=counts_q & Q(efforts__game__final=True)),
            win_count=Count('efforts', distinct=True,
                            filter=counts_q & Q(efforts__win=True,
                                                efforts__game__final=True)),
        ).get(pk=self.player.pk))
        self.assertEqual(row.total_efforts, 1)
        self.assertEqual(row.win_count, 1)


@override_settings(WIN_RATE_MODE='coalition')
class ExtraRoundsLeaderboardAggregateCoalitionModeTests(ExtraRoundsLeaderboardAggregateTests):
    """The same no-inflation guards under the previous win rule."""


class ExtraRoundsControlTests(TestCase):
    """Add/remove extra-round endpoints authorize against the round's tournament.

    The user_logged_in signal handler builds absolute URIs and adds messages,
    neither of which a bare force_login request supports; disconnect it for these
    auth-flow tests.
    """

    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        super().setUp()
        self._build()

    @staticmethod
    def _make_player(username):
        user = User.objects.create_user(username=username, password="x")
        profile = user.profile
        profile.group = Profile.GroupChoices.PLAYER
        profile.player_onboard = True
        profile.save()
        return user

    def _build(self):
        # Designer of tournament B
        self.designer = self._make_player("designer")
        self.tour_b = Tournament.objects.create(
            name="2026 Games", designer=self.designer.profile, is_active=True
        )
        self.stage_b = Stage.objects.create(tournament=self.tour_b, name="B1", order=1, is_active=True)
        self.round_b = Round.objects.create(stage=self.stage_b, round_number=1, is_active=True)
        # A second round in the same tournament B (used for one-per-tournament tests).
        self.round_b2 = Round.objects.create(stage=self.stage_b, round_number=2, is_active=True)

        # A game living in an unrelated tournament A
        self.tour_a = Tournament.objects.create(name="Discord", is_active=True)
        self.stage_a = Stage.objects.create(tournament=self.tour_a, name="A1", order=1, is_active=True)
        self.round_a = Round.objects.create(stage=self.stage_a, round_number=1, is_active=True)
        self.game = Game.objects.create(round=self.round_a, final=True)

        self.outsider = self._make_player("outsider")

    def _add_url(self):
        return reverse('game-add-extra-round', args=[self.game.id])

    def _remove_url(self):
        return reverse('game-remove-extra-round', args=[self.game.id, self.round_b.id])

    def test_designer_can_add_extra_round(self):
        self.client.force_login(self.designer)
        resp = self.client.post(self._add_url(), {'round_id': self.round_b.id})
        self.assertEqual(resp.status_code, 200)
        self.assertIn(self.round_b, self.game.extra_rounds.all())

    def test_non_designer_forbidden(self):
        self.client.force_login(self.outsider)
        resp = self.client.post(self._add_url(), {'round_id': self.round_b.id})
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn(self.round_b, self.game.extra_rounds.all())

    def test_designer_can_remove_extra_round(self):
        self.game.extra_rounds.add(self.round_b)
        self.client.force_login(self.designer)
        resp = self.client.post(self._remove_url())
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(self.round_b, self.game.extra_rounds.all())

    def test_non_designer_cannot_remove(self):
        self.game.extra_rounds.add(self.round_b)
        self.client.force_login(self.outsider)
        resp = self.client.post(self._remove_url())
        self.assertEqual(resp.status_code, 403)
        self.assertIn(self.round_b, self.game.extra_rounds.all())

    def test_cannot_add_second_round_from_same_tournament(self):
        # Game already counts in tournament B via round_b; adding round_b2 (same
        # tournament) must be rejected and leave extra_rounds unchanged.
        self.game.extra_rounds.add(self.round_b)
        self.client.force_login(self.designer)
        resp = self.client.post(self._add_url(), {'round_id': self.round_b2.id})
        self.assertEqual(resp.status_code, 400)
        self.assertNotIn(self.round_b2, self.game.extra_rounds.all())
        self.assertIn(self.round_b, self.game.extra_rounds.all())

    def test_addable_rounds_excludes_occupied_tournament(self):
        from the_warroom.views import _extra_rounds_control_context
        self.game.extra_rounds.add(self.round_b)
        context = _extra_rounds_control_context(self.game, self.designer.profile)
        addable = list(context['addable_rounds'])
        # round_b is already added; round_b2 shares its tournament, so neither is offered.
        self.assertNotIn(self.round_b, addable)
        self.assertNotIn(self.round_b2, addable)


class EloSeasonTests(TestCase):
    """Season boundaries reset/reseed the local Elo replay per the season's reset_mode,
    and games are numbered 0 (preseason) / 1 / 2... by date."""

    def setUp(self):
        from datetime import datetime, timezone as dt_tz
        from the_warroom.models import EloSystem, EloSeason

        self.dt = lambda m, d: datetime(2026, m, d, 12, 0, tzinfo=dt_tz.utc)

        self.system = EloSystem.objects.create(
            name="Local S", calculation_type=EloSystem.CalculationType.LOCAL,
            min_players=2, max_players=6, k_factor=32, k_provisional=32,
            provisional_games=0, initial_rating=1500,
        )
        self.tournament = Tournament.objects.create(name="T", elo_system=self.system)
        self.stage = Stage.objects.create(tournament=self.tournament, name="S", order=1)
        self.round = Round.objects.create(stage=self.stage, round_number=1)

        self.p1 = Profile.objects.create(discord="p1")
        self.p2 = Profile.objects.create(discord="p2")
        self.EloSeason = EloSeason

    def _make_game(self, month, day, winner, loser):
        """A final 2-player game on the given date; winner beats loser."""
        game = Game.objects.create(round=self.round, date_posted=self.dt(month, day),
                                   final=True, cached_player_count=2)
        Effort.objects.create(game=game, player=winner, win=True)
        Effort.objects.create(game=game, player=loser, win=False)
        return game

    def _recompute(self, cutoff):
        from the_warroom.services.elo_service import recompute_system_from
        recompute_system_from(self.system, cutoff)

    def test_no_seasons_is_plain_replay(self):
        from the_warroom.models import EloRating, EloParticipant
        self._make_game(1, 5, self.p1, self.p2)
        self._recompute(self.dt(1, 1))
        # p1 won, so p1 rating rose above and p2 fell below initial.
        self.assertGreater(EloParticipant.objects.get(elo_system=self.system, player=self.p1).rating, 1500)
        self.assertLess(EloParticipant.objects.get(elo_system=self.system, player=self.p2).rating, 1500)
        self.assertEqual(EloRating.objects.filter(elo_system=self.system).count(), 2)

    def test_hard_reset_starts_new_season_at_initial(self):
        from the_warroom.models import EloRating
        # Season 0: p1 beats p2 twice in January -> p1 climbs.
        self._make_game(1, 5, self.p1, self.p2)
        g_jan2 = self._make_game(1, 20, self.p1, self.p2)
        # HARD season 1 starts Feb 1.
        self.EloSeason.objects.create(elo_system=self.system, start_date=self.dt(2, 1),
                                      reset_mode=self.EloSeason.ResetMode.HARD)
        g_feb = self._make_game(2, 10, self.p2, self.p1)
        self._recompute(self.dt(1, 1))

        # First season-1 game: both players enter at initial_rating (HARD reset).
        feb_rows = EloRating.objects.filter(game=g_feb)
        self.assertEqual(feb_rows.count(), 2)
        for r in feb_rows:
            self.assertEqual(r.rating_before, 1500)
        # Season-0 rows are preserved and did NOT reset (p1's 2nd Jan win builds on the 1st).
        jan2_p1 = EloRating.objects.get(game=g_jan2, player=self.p1)
        self.assertGreater(jan2_p1.rating_before, 1500)

    def test_soft_reset_seeds_from_prior_season(self):
        from the_warroom.models import EloRating
        # Season 0: p1 beats p2 -> p1 ends above 1500.
        self._make_game(1, 5, self.p1, self.p2)
        # SOFT season 1, factor 0.5 -> seed compresses halfway toward 1500.
        self.EloSeason.objects.create(elo_system=self.system, start_date=self.dt(2, 1),
                                      reset_mode=self.EloSeason.ResetMode.SOFT,
                                      soft_reset_factor=0.5)
        g_feb = self._make_game(2, 10, self.p1, self.p2)
        self._recompute(self.dt(1, 1))

        end_s0 = EloRating.objects.get(game__date_posted=self.dt(1, 5), player=self.p1).rating_after
        seed = EloRating.objects.get(game=g_feb, player=self.p1).rating_before
        self.assertAlmostEqual(seed, end_s0 + 0.5 * (1500 - end_s0), places=6)
        self.assertNotAlmostEqual(seed, 1500, places=3)  # not a full reset

    def test_soft_reset_seeds_on_midseason_recompute(self):
        """The dirty-watermark path: a recompute whose cutoff lands INSIDE a SOFT season
        must still regenerate the seed from the prior season's final (not hard-reset)."""
        from the_warroom.models import EloRating
        self._make_game(1, 5, self.p1, self.p2)  # season 0
        self.EloSeason.objects.create(elo_system=self.system, start_date=self.dt(2, 1),
                                      reset_mode=self.EloSeason.ResetMode.SOFT,
                                      soft_reset_factor=0.5)
        g_feb = self._make_game(2, 10, self.p1, self.p2)  # season 1
        # Establish full history first (as a from-scratch recompute would).
        self._recompute(self.dt(1, 1))
        # Then recompute from INSIDE season 1 (mimics an effort edit dated Feb 10).
        self._recompute(self.dt(2, 10))
        end_s0 = EloRating.objects.get(game__date_posted=self.dt(1, 5), player=self.p1).rating_after
        seed = EloRating.objects.get(game=g_feb, player=self.p1).rating_before
        self.assertAlmostEqual(seed, end_s0 + 0.5 * (1500 - end_s0), places=6)
        self.assertNotAlmostEqual(seed, 1500, places=3)

    def test_none_reset_carries_ratings_across(self):
        from the_warroom.models import EloRating
        self._make_game(1, 5, self.p1, self.p2)
        self.EloSeason.objects.create(elo_system=self.system, start_date=self.dt(2, 1),
                                      reset_mode=self.EloSeason.ResetMode.NONE)
        g_feb = self._make_game(2, 10, self.p1, self.p2)
        self._recompute(self.dt(1, 1))
        end_s0 = EloRating.objects.get(game__date_posted=self.dt(1, 5), player=self.p1).rating_after
        seed = EloRating.objects.get(game=g_feb, player=self.p1).rating_before
        self.assertAlmostEqual(seed, end_s0, places=6)  # carried across unchanged

    def test_season_number_derivation(self):
        from the_warroom.services.elo_service import _season_number_for
        starts = [self.dt(2, 1), self.dt(5, 1)]
        self.assertEqual(_season_number_for(starts, self.dt(1, 15)), 0)  # preseason
        self.assertEqual(_season_number_for(starts, self.dt(2, 1)), 1)   # boundary inclusive
        self.assertEqual(_season_number_for(starts, self.dt(3, 1)), 1)
        self.assertEqual(_season_number_for(starts, self.dt(6, 1)), 2)

    def test_creating_hard_season_marks_system_dirty(self):
        from the_warroom.models import EloSystem
        self.EloSeason.objects.create(elo_system=self.system, start_date=self.dt(2, 1),
                                      reset_mode=self.EloSeason.ResetMode.HARD)
        self.system.refresh_from_db()
        self.assertEqual(self.system.recompute_from, self.dt(2, 1))

    def test_matchapi_season_number(self):
        self.EloSeason.objects.create(elo_system=self.system, start_date=self.dt(2, 1),
                                      reset_mode=self.EloSeason.ResetMode.HARD)
        g_jan = self._make_game(1, 5, self.p1, self.p2)
        g_feb = self._make_game(2, 10, self.p1, self.p2)
        jan = dict(g_jan.get_elo_systems_with_seasons())
        feb = dict(g_feb.get_elo_systems_with_seasons())
        self.assertEqual(jan[self.system], 0)  # preseason
        self.assertEqual(feb[self.system], 1)


class EloEligibleGamesTests(TestCase):
    """`Game.objects.eligible_for_elo_system` is the one definition of "this system
    rates this game", shared by the rating engine, the download API's elo_system
    filter and the Elo games page. These lock the three together."""

    def setUp(self):
        from datetime import datetime, timezone as dt_tz
        from the_warroom.models import EloSystem

        self.dt = lambda m, d: datetime(2026, m, d, 12, 0, tzinfo=dt_tz.utc)
        self.system = EloSystem.objects.create(
            name="Bounded S", slug="bounded-s",
            calculation_type=EloSystem.CalculationType.LOCAL,
            min_players=2, max_players=4,
        )
        self.tournament = Tournament.objects.create(name="T", elo_system=self.system)
        self.stage = Stage.objects.create(tournament=self.tournament, name="S", order=1)
        self.round = Round.objects.create(stage=self.stage, round_number=1)

        # A second series feeding nothing, for the extra_rounds case.
        self.other = Tournament.objects.create(name="Other")
        self.other_stage = Stage.objects.create(tournament=self.other, name="OS", order=1)
        self.other_round = Round.objects.create(stage=self.other_stage, round_number=1)

    def _game(self, round=None, players=2, **kwargs):
        opts = {'final': True, 'test_match': False, 'date_posted': self.dt(1, 5)}
        opts.update(kwargs)
        return Game.objects.create(round=round, cached_player_count=players, **opts)

    def _eligible(self):
        return set(Game.objects.eligible_for_elo_system(self.system))

    def test_excludes_test_matches(self):
        """The engine has always skipped test matches; the API filter and
        game_is_eligible used not to. Regression guard for that fix -- note the
        rest of the suite cannot catch it, as its fixtures never set test_match."""
        from the_warroom.services.elo_service import _eligible_games_for_system

        real = self._game(round=self.round)
        test = self._game(round=self.round, test_match=True)

        self.assertEqual(self._eligible(), {real})
        self.assertNotIn(test, self._eligible())
        # The page queryset and the rating engine must agree exactly.
        self.assertEqual(self._eligible(), set(_eligible_games_for_system(self.system)))
        # ...and so must the per-game predicate behind the API's elo_systems field.
        self.assertTrue(self.system.game_is_eligible(real))
        self.assertFalse(self.system.game_is_eligible(test))

    def test_excludes_unfinished_games(self):
        self._game(round=self.round, final=False)
        self.assertEqual(self._eligible(), set())

    def test_respects_player_bounds(self):
        too_few = self._game(round=self.round, players=1)
        ok = self._game(round=self.round, players=4)
        too_many = self._game(round=self.round, players=5)
        self.assertEqual(self._eligible(), {ok})
        self.assertFalse(self.system.game_is_eligible(too_few))
        self.assertFalse(self.system.game_is_eligible(too_many))

    def test_includes_extra_round_games(self):
        """A game whose primary round belongs elsewhere still counts if an extra
        round points into a series using this system."""
        game = self._game(round=self.other_round)
        self.assertEqual(self._eligible(), set())
        game.extra_rounds.add(self.round)
        self.assertEqual(self._eligible(), {game})

    def test_no_duplicate_when_primary_and_extra_both_match(self):
        game = self._game(round=self.round)
        game.extra_rounds.add(self.round)
        self.assertEqual(len(Game.objects.eligible_for_elo_system(self.system)), 1)

    def test_api_filter_excludes_test_matches(self):
        from the_warroom.api.game_filters import GameFilter

        real = self._game(round=self.round)
        self._game(round=self.round, test_match=True)

        filtered = GameFilter.filter_elo_system(Game.objects.all(), 'elo_system', self.system)
        self.assertEqual(set(filtered), {real})

    def test_counting_is_structural_only(self):
        """counting_for_elo_system keeps the counting_for_* convention: attachment
        only, no eligibility gate."""
        test = self._game(round=self.round, test_match=True)
        unfinished = self._game(round=self.round, final=False)
        self.assertEqual(set(Game.objects.counting_for_elo_system(self.system)),
                         {test, unfinished})


class EloSystemPageTests(TestCase):
    """The three Elo system tabs render publicly."""

    def setUp(self):
        from the_warroom.models import EloSystem
        self.system = EloSystem.objects.create(name="Public S", slug="public-s")

    def test_tabs_render_anonymously(self):
        for name in ('elo-system-leaderboard-page', 'elo-system-games-page',
                     'elo-system-details-page'):
            with self.subTest(url=name):
                response = self.client.get(reverse(name, args=[self.system.slug]))
                self.assertEqual(response.status_code, 200)

    def test_get_absolute_url_is_the_leaderboard(self):
        """The bare-slug route is canonical. `elo-system-leaderboard-page` is a
        second name for the same view (the nav header links to it), so this pins
        the URL get_absolute_url actually builds and then checks both names land
        on the leaderboard -- asserting the two reverse() calls are equal would
        be false by design, since only one of them is canonical."""
        self.assertEqual(
            self.system.get_absolute_url(),
            reverse('elo-system-home-page', args=[self.system.slug]),
        )
        for name in ('elo-system-home-page', 'elo-system-leaderboard-page'):
            with self.subTest(url=name):
                response = self.client.get(reverse(name, args=[self.system.slug]))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context['active_page'], 'leaderboard')

    def test_get_absolute_url_is_none_without_a_slug(self):
        """The field is nullable, so templates guard on this rather than 500."""
        from the_warroom.models import EloSystem
        self.assertIsNone(EloSystem(name="Unslugged").get_absolute_url())


class GameApiTournamentTests(TestCase):
    """The api/games `tournament` field lists every round a game counts toward
    (primary + extra_rounds), and the tournament filter matches games linked to a
    tournament through any of those rounds."""

    def setUp(self):
        self.alpha = Tournament.objects.create(name="Alpha Cup")
        self.beta = Tournament.objects.create(name="Beta Cup")
        self.alpha_stage = Stage.objects.create(tournament=self.alpha, name="Groups", order=0)
        self.beta_stage = Stage.objects.create(tournament=self.beta, name="Finals", order=0)
        self.alpha_round = Round.objects.create(round_number=1, stage=self.alpha_stage, name="A01")
        self.beta_round = Round.objects.create(round_number=2, stage=self.beta_stage, name="B01")

    def _serialize(self, game):
        from the_warroom.api.game_serializers import GameSerializer
        return GameSerializer(game).data['tournament']

    def test_primary_round_only(self):
        game = Game.objects.create(round=self.alpha_round, final=True)
        data = self._serialize(game)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['series'], self.alpha.slug)
        self.assertEqual(data[0]['round'], self.alpha_round.slug)

    def test_no_round_returns_empty_list(self):
        game = Game.objects.create(final=True)
        self.assertEqual(self._serialize(game), [])

    def test_primary_and_extra_rounds_listed(self):
        game = Game.objects.create(round=self.alpha_round, final=True)
        game.extra_rounds.add(self.beta_round)
        data = self._serialize(game)
        # Primary first, then the extra round.
        self.assertEqual([e['series'] for e in data], [self.alpha.slug, self.beta.slug])
        self.assertEqual([e['round'] for e in data], [self.alpha_round.slug, self.beta_round.slug])

    def test_extra_round_duplicate_of_primary_not_repeated(self):
        game = Game.objects.create(round=self.alpha_round, final=True)
        game.extra_rounds.add(self.alpha_round)  # same as primary
        data = self._serialize(game)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['round'], self.alpha_round.slug)

    def _filter_pks(self, tournament):
        from the_warroom.api.game_filters import GameFilter
        f = GameFilter({'tournament': tournament.slug}, queryset=Game.objects.filter(final=True))
        return set(f.qs.values_list('pk', flat=True))

    def test_filter_matches_primary_round_tournament(self):
        game = Game.objects.create(round=self.alpha_round, final=True)
        self.assertIn(game.pk, self._filter_pks(self.alpha))

    def test_filter_matches_extra_round_tournament(self):
        # Linked to Beta ONLY via an extra round — must still match the Beta filter.
        game = Game.objects.create(round=self.alpha_round, final=True)
        game.extra_rounds.add(self.beta_round)
        self.assertIn(game.pk, self._filter_pks(self.beta))

    def test_filter_excludes_unrelated_tournament(self):
        game = Game.objects.create(round=self.alpha_round, final=True)
        self.assertNotIn(game.pk, self._filter_pks(self.beta))


class GameApiHouseRulesTests(TestCase):
    """House rules (the Tweak model, Game.tweaks) in the game download API: a
    `houserules` slug list on each game, and filters to match."""

    def setUp(self):
        self.designer = Profile.objects.create(discord="hrdesigner")
        self.riverboats = Tweak.objects.create(title="Rowdy Riverboats",
                                               designer=self.designer)
        self.ferry = Tweak.objects.create(title="Free Ferry", designer=self.designer)
        self.both = Game.objects.create(final=True)
        self.both.tweaks.add(self.riverboats, self.ferry)
        self.one = Game.objects.create(final=True)
        self.one.tweaks.add(self.riverboats)
        self.none = Game.objects.create(final=True)

    def _pks(self, data):
        from the_warroom.api.game_filters import GameFilter
        f = GameFilter(data, queryset=Game.objects.filter(final=True))
        pks = list(f.qs.values_list('pk', flat=True))
        self.assertEqual(len(pks), len(set(pks)), "duplicate rows")
        return set(pks)

    def test_each_game_lists_its_house_rule_slugs(self):
        from the_warroom.api.game_serializers import GameSerializer
        self.assertCountEqual(GameSerializer(self.both).data['houserules'],
                              [self.riverboats.slug, self.ferry.slug])
        self.assertEqual(GameSerializer(self.none).data['houserules'], [])

    def test_the_filter_matches_games_with_all_selected_house_rules(self):
        self.assertEqual(self._pks({'houserules': [self.riverboats.slug]}),
                         {self.both.pk, self.one.pk})
        self.assertEqual(
            self._pks({'houserules': [self.riverboats.slug, self.ferry.slug]}),
            {self.both.pk})

    def test_the_presence_filter_splits_with_and_without(self):
        self.assertEqual(self._pks({'houserules_present': 'has'}),
                         {self.both.pk, self.one.pk})
        self.assertEqual(self._pks({'houserules_present': 'none'}), {self.none.pk})

    def test_house_rules_cost_no_query_per_game(self):
        """Prefetched with the rest: a page of many games takes the same number
        of queries as a page of one."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from rest_framework.test import APIRequestFactory, force_authenticate
        from the_warroom.api.views import GameListView

        user = User.objects.create_user(username="hrapi", password="x")

        def count():
            request = APIRequestFactory().get('/api/games/')
            force_authenticate(request, user=user)
            with CaptureQueriesContext(connection) as ctx:
                response = GameListView.as_view()(request)
                response.render()
            return len(ctx.captured_queries)

        few = count()
        for _ in range(4):
            game = Game.objects.create(final=True)
            game.tweaks.add(self.riverboats, self.ferry)
        self.assertEqual(count(), few)


class UndraftedPrefillTests(TestCase):
    """_prefill_undrafted seeds the game-level undrafted_* fields from the one
    drafted faction no seat took."""

    def setUp(self):

        self.designer = Profile.objects.create(discord="undp", discord_id="900")
        self.factions = [
            Faction.objects.create(
                title=f"Undrafted Faction {i}", animal="Fox",
                designer=self.designer, status=StatusChoices.STABLE,
                official=True, component="Faction",
                type=Faction.TypeChoices.MILITANT)
            for i in range(3)
        ]
        # The real title is what GameCreateForm.clean() keys off.
        self.knaves = Faction.objects.create(
            title="Knaves of the Deepwood", animal="Mole", designer=self.designer,
            status=StatusChoices.STABLE, official=True, component="Faction",
            type=Faction.TypeChoices.INSURGENT)
        self.thread = LFGThread.objects.create(thread_id="1303834523347400001")

    def _vagabond(self, title, captain=False):
        return Vagabond.objects.create(
            title=title, animal="Fox", designer=self.designer,
            status=StatusChoices.STABLE, official=True, captain=captain)

    def _opts(self):
        return lfg_option_querysets(self.thread, None)

    def _seat(self, n, faction):
        p = Profile.objects.create(discord=f"unds{n}", discord_id=f"91{n}")
        return LFGSeat.objects.create(thread=self.thread, profile=p,
                                      seat_number=n, faction=faction)

    class _Form:
        def __init__(self):
            self.initial = {}

    def test_prefills_the_leftover_faction(self):
        draft = LFGDraft.objects.create(thread=self.thread)
        for i, f in enumerate(self.factions[:2], 1):
            LFGDraftPick.objects.create(draft=draft, faction=f, order=i)
        self._seat(1, self.factions[0])

        form = self._Form()
        _prefill_undrafted(form, self.thread, self._opts())
        self.assertEqual(form.initial['undrafted_faction'], self.factions[1].pk)

    def test_prefills_the_leftover_vagabond(self):
        draft = LFGDraft.objects.create(thread=self.thread)
        LFGDraftPick.objects.create(draft=draft, faction=self.factions[0], order=1)
        vb = self._vagabond("Undrafted Prefill Ranger")
        LFGDraftPick.objects.create(draft=draft, faction=self.factions[1],
                                    vagabond=vb, order=2)
        self._seat(1, self.factions[0])

        form = self._Form()
        _prefill_undrafted(form, self.thread, self._opts())
        self.assertEqual(form.initial['undrafted_vagabond'], vb.pk)

    def test_prefills_four_captains_with_knaves_as_the_faction(self):
        """The faction prefill is load-bearing: clean() CLEARS undrafted_captains
        unless undrafted_faction is Knaves."""
        draft = LFGDraft.objects.create(thread=self.thread)
        LFGDraftPick.objects.create(draft=draft, faction=self.factions[0], order=1)
        caps = [self._vagabond(f"Undrafted Cap {i}", captain=True) for i in range(4)]
        pick = LFGDraftPick.objects.create(draft=draft, faction=self.knaves, order=2)
        pick.captains.set(caps)
        self._seat(1, self.factions[0])

        form = self._Form()
        _prefill_undrafted(form, self.thread, self._opts())
        self.assertEqual(form.initial['undrafted_faction'], self.knaves.pk)
        self.assertEqual(set(form.initial['undrafted_captains']),
                         {c.pk for c in caps})

    def test_a_short_captain_roll_is_not_prefilled(self):
        """clean() requires exactly 4 or none, so seeding 3 would fail on submit."""
        draft = LFGDraft.objects.create(thread=self.thread)
        LFGDraftPick.objects.create(draft=draft, faction=self.factions[0], order=1)
        caps = [self._vagabond(f"Short Cap {i}", captain=True) for i in range(3)]
        pick = LFGDraftPick.objects.create(draft=draft, faction=self.knaves, order=2)
        pick.captains.set(caps)
        self._seat(1, self.factions[0])

        form = self._Form()
        _prefill_undrafted(form, self.thread, self._opts())
        self.assertNotIn('undrafted_captains', form.initial)
        self.assertEqual(form.initial['undrafted_faction'], self.knaves.pk)

    def test_no_prefill_mid_pick(self):
        draft = LFGDraft.objects.create(thread=self.thread)
        for i, f in enumerate(self.factions, 1):
            LFGDraftPick.objects.create(draft=draft, faction=f, order=i)
        self._seat(1, self.factions[0])

        form = self._Form()
        _prefill_undrafted(form, self.thread, self._opts())
        self.assertEqual(form.initial, {})

    def test_no_prefill_without_a_draft(self):
        self._seat(1, self.factions[0])
        form = self._Form()
        _prefill_undrafted(form, self.thread, self._opts())
        self.assertEqual(form.initial, {})


class CreateGameThreadsEndpointTests(TestCase):
    """The Create Game Threads endpoint posts into a Discord server, so it re-checks
    permission itself — the button being hidden is not access control."""

    def setUp(self):
        # force_login fires user_logged_in, whose handler builds absolute URLs from the
        # request and enqueues Discord work -- neither of which a bare test request
        # supports, and none of it is under test here.
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)
        self.guild = DiscordGuild.objects.create(guild_id="910100", name="Threads Guild",
                                                 bot_member=True)
        # The endpoint gates on Tournament.has_permission (designer/moderator/admin),
        # not on the stricter `can_manage` the template uses, so being the designer is
        # enough here.
        self.host = User.objects.create_user(username="host", password="pw")
        self.outsider = User.objects.create_user(username="outsider", password="pw")

        self.tournament = Tournament.objects.create(
            name="Threads Cup", guild=self.guild, designer=self.host.profile,
            game_threads_channel="300000000000000033")
        self.stage = Stage.objects.create(tournament=self.tournament, name="S1", order=1)
        self.round = Round.objects.create(
            stage=self.stage, round_number=1,
            bracket_status=Round.BracketStatusChoices.FINALIZED)
        self.group = PlayerGroup.objects.create(
            round=self.round, group_number=1, name="Group A")
        self.series = MatchSeries.objects.create(
            round=self.round, player_group=self.group, number_of_games=1)
        # A series only gets a thread while it has a match still to play.
        self.match = Match.objects.create(
            round=self.round, series=self.series, match_number=1)

    def _url(self, tournament=None, stage=None, round=None):
        return reverse('round-create-game-threads', kwargs={
            'tournament_slug': (tournament or self.tournament).slug,
            'stage_slug': (stage or self.stage).slug,
            'round_slug': (round or self.round).slug,
        })

    def _post(self, url=None):
        with mock.patch.object(create_match_threads_task, 'delay') as delay:
            response = self.client.post(url or self._url())
        return response, delay

    def test_moderator_queues_the_task(self):
        self.client.force_login(self.host)
        response, delay = self._post()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.assertEqual(response.json()['queued'], 1)
        delay.assert_called_once()

    def test_anonymous_is_rejected_and_queues_nothing(self):
        response, delay = self._post()
        self.assertIn(response.status_code, (302, 403))
        delay.assert_not_called()

    def test_non_moderator_is_forbidden(self):
        self.client.force_login(self.outsider)
        response, delay = self._post()
        self.assertEqual(response.status_code, 403)
        delay.assert_not_called()

    def test_get_only_reads_the_count(self):
        """No state change via GET, so a crafted link can't trigger it. GET is
        allowed -- the confirm modal refetches the count with it -- but must
        never queue the task."""
        self.client.force_login(self.host)
        with mock.patch.object(create_match_threads_task, 'delay') as delay:
            response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertIn('count', response.json())
        delay.assert_not_called()

    def test_another_tournaments_round_is_not_reachable(self):
        """Chained scoping: the round must belong to the stage, the stage to the
        tournament. A mismatched slug 404s rather than acting."""
        other_t = Tournament.objects.create(name="Other Cup", designer=self.host.profile)
        other_s = Stage.objects.create(tournament=other_t, name="S1", order=1)
        other_r = Round.objects.create(stage=other_s, round_number=1)
        self.client.force_login(self.host)
        response, delay = self._post(self._url(round=other_r))
        self.assertEqual(response.status_code, 404)
        delay.assert_not_called()

    def test_missing_channel_is_rejected(self):
        Tournament.objects.filter(pk=self.tournament.pk).update(game_threads_channel=None)
        self.client.force_login(self.host)
        response, delay = self._post()
        self.assertEqual(response.status_code, 400)
        delay.assert_not_called()

    def test_missing_guild_is_rejected(self):
        Tournament.objects.filter(pk=self.tournament.pk).update(guild=None)
        self.client.force_login(self.host)
        response, delay = self._post()
        self.assertEqual(response.status_code, 400)
        delay.assert_not_called()

    def test_nothing_to_do_is_rejected(self):
        self.group.discord_thread = f"https://discord.com/channels/{self.guild.guild_id}/999"
        self.group.save()
        self.client.force_login(self.host)
        response, delay = self._post()
        self.assertEqual(response.status_code, 400)
        delay.assert_not_called()

    def test_count_uses_empty_string_not_isnull(self):
        """discord_thread is blank-not-null: an __isnull filter would match nothing
        and the button would always claim every match already has a thread."""
        from the_warroom.views import _threads_to_create_count
        self.assertEqual(_threads_to_create_count(self.round), 1)
        self.group.discord_thread = f"https://discord.com/channels/{self.guild.guild_id}/999"
        self.group.save()
        self.assertEqual(_threads_to_create_count(self.round), 0)

    def test_a_series_with_no_matches_is_not_counted(self):
        from the_warroom.views import _threads_to_create_count
        self.match.delete()
        self.assertEqual(_threads_to_create_count(self.round), 0)

    def test_a_series_with_only_completed_matches_is_not_counted(self):
        """Nothing left to coordinate, so no thread to create."""
        from the_warroom.views import _threads_to_create_count
        Match.objects.filter(pk=self.match.pk).update(status=CompetitionStatus.COMPLETED)
        self.assertEqual(_threads_to_create_count(self.round), 0)

    def test_one_open_match_is_enough(self):
        from the_warroom.views import _threads_to_create_count
        Match.objects.filter(pk=self.match.pk).update(status=CompetitionStatus.COMPLETED)
        Match.objects.create(round=self.round, series=self.series, match_number=2)
        self.assertEqual(_threads_to_create_count(self.round), 1)

    def test_several_open_matches_count_the_series_once(self):
        """One thread per series, not per match."""
        from the_warroom.views import _threads_to_create_count
        Match.objects.create(round=self.round, series=self.series, match_number=2)
        self.assertEqual(_threads_to_create_count(self.round), 1)

    def test_a_round_of_completed_series_is_rejected(self):
        Match.objects.filter(pk=self.match.pk).update(status=CompetitionStatus.COMPLETED)
        self.client.force_login(self.host)
        response, delay = self._post()
        self.assertEqual(response.status_code, 400)
        delay.assert_not_called()


class GuildOnEveryClassificationTests(TestCase):
    """A guild used to be League-only; switching to Tournament or Game Group cleared
    it. Every classification may now link one."""

    def setUp(self):
        self.guild_a = DiscordGuild.objects.create(guild_id="930100", name="A")
        self.guild_b = DiscordGuild.objects.create(guild_id="930200", name="B")
        self.user = User.objects.create_user(username="cls", password="pw")
        self.user.profile.guilds.add(self.guild_a, self.guild_b)

    def test_player_settings_form_offers_guild_for_every_type(self):
        from the_warroom.forms import TournamentPlayerSettingsForm
        for cls in (Tournament.ClassificationTypes.LEAGUE,
                    Tournament.ClassificationTypes.TOURNAMENT,
                    Tournament.ClassificationTypes.GROUP):
            with self.subTest(classification=cls):
                t = Tournament.objects.create(name=f"T {cls}", classification=cls)
                form = TournamentPlayerSettingsForm(instance=t)
                self.assertIn('guild', form.fields)

    def test_non_admin_can_change_the_guild_on_a_tournament(self):
        """Previously the view silently reverted this for non-League types."""
        from the_warroom.forms import TournamentDynamicUpdateForm
        t = Tournament.objects.create(
            name="Cls Cup", guild=self.guild_a,
            classification=Tournament.ClassificationTypes.TOURNAMENT)
        form = TournamentDynamicUpdateForm(instance=t, user=self.user)
        self.assertIn(self.guild_b, form.fields['guild'].queryset)

    def test_switching_classification_keeps_the_guild(self):
        t = Tournament.objects.create(
            name="Keep Cup", guild=self.guild_a,
            classification=Tournament.ClassificationTypes.LEAGUE)
        t.classification = Tournament.ClassificationTypes.GROUP
        t.save()
        t.refresh_from_db()
        self.assertEqual(t.guild, self.guild_a)


class ResultsChannelAnnounceTests(TestCase):
    """A submitted game is announced in the series' results_channel, naming whoever
    recorded it. Unit-level: the announce block's message + guard, without driving the
    whole record-game form."""

    CHANNEL = "200000000000000011"
    TEXT = [{"id": CHANNEL, "name": "results"}]

    def setUp(self):
        self.guild = DiscordGuild.objects.create(guild_id="940100", name="Res Guild",
                                                 bot_member=True)
        self.recorder = Profile.objects.create(discord="rec", display_name="Recorder Rita")
        self.tournament = Tournament.objects.create(
            name="Res Cup", guild=self.guild, results_channel=self.CHANNEL)

    def _post(self, message, **kwargs):
        from the_databot import tasks
        from the_warroom.services.channel_posts import post_to_tournament_channel
        with mock.patch("the_databot.services.discordservice.get_guild_text_channels",
                        return_value=self.TEXT), \
             mock.patch.object(tasks.post_channel_message_task, "delay") as delay:
            sent = post_to_tournament_channel(self.tournament, 'results_channel',
                                              message, **kwargs)
        return sent, delay

    def test_the_content_reaches_the_task_unchanged(self):
        """This class builds its own message, so it tests the TRANSPORT: what the
        caller hands over is what gets queued. The view's wording is covered by
        ResultsChannelViewAnnounceTests, which drives the real view."""
        msg = (f'Game recorded by {self.recorder.name}. '
               f'See the results [here](https://example.com/game/1/).')
        sent, delay = self._post(msg)
        self.assertTrue(sent)
        content = delay.call_args.args[1]
        self.assertIn("Game recorded by Recorder Rita.", content)
        self.assertIn("See the results [here]", content)

    def test_allowed_mentions_is_forwarded_when_given(self):
        """Required for any content carrying a mention: without it the task posts
        no allowed_mentions key, and Discord's default notifies everyone named."""
        _sent, delay = self._post("hi", allowed_mentions={"parse": []})
        self.assertEqual(delay.call_args.kwargs["allowed_mentions"], {"parse": []})

    def test_omitting_allowed_mentions_posts_exactly_as_before(self):
        """Every pre-existing caller passes nothing, and must keep queueing a bare
        (channel, content) call -- the parameter is additive, not a behaviour change."""
        _sent, delay = self._post("hi")
        self.assertNotIn("allowed_mentions", delay.call_args.kwargs)

    def test_profile_name_falls_back_when_no_display_name(self):
        bare = Profile.objects.create(discord="justdiscord")
        self.assertEqual(bare.name, "justdiscord")

    def test_no_results_channel_means_no_post(self):
        Tournament.objects.filter(pk=self.tournament.pk).update(results_channel=None)
        self.tournament.refresh_from_db()
        sent, delay = self._post("anything")
        self.assertFalse(sent)
        delay.assert_not_called()


class ResultsChannelViewAnnounceTests(TestCase):
    """Every game recorded into a tournament with a results_channel announces
    there once -- match, LFG, or standalone -- and never again on a later edit.

    View-level counterpart to ResultsChannelAnnounceTests above, which exercises
    post_to_tournament_channel directly. The bug these cover was mode gating:
    the announce block used to live inside the `elif match_mode` branch, so LFG
    and standalone games never reached it at all.
    """

    CHANNEL = "200000000000000022"

    def setUp(self):
        user_logged_in.disconnect(user_logged_in_handler)

        self.guild = DiscordGuild.objects.create(guild_id="950100", name="Res Guild",
                                                 bot_member=True)
        self.user = User.objects.create_user(username="recorder", password="x")
        # Bind the profile once: `user.profile` re-queries on each attribute
        # access, so assigning through it and saving separately loses the change.
        self.profile = self.user.profile
        self.profile.discord = "recorder"
        # group "A" backs both the `admin` and `player` properties -- the latter
        # is what @player_required checks, so without it the view redirects to
        # onboarding and the form never runs.
        self.profile.group = "A"
        self.profile.player_onboard = True
        self.profile.save()
        self.profile.guilds.add(self.guild)

        self.tournament = Tournament.objects.create(
            name="Res Cup", guild=self.guild, results_channel=self.CHANNEL,
            is_active=True)
        self.stage = Stage.objects.create(tournament=self.tournament, name="S1",
                                          order=1, is_active=True)
        self.round = Round.objects.create(
            stage=self.stage, round_number=1, is_active=True,
            bracket_status=Round.BracketStatusChoices.FINALIZED)

        # Post.save() builds a designers list, so these need one to exist.
        _d = self.profile
        self.map = Map.objects.create(title="Autumn", clearings=12, designer=_d)
        self.deck = Deck.objects.create(title="Standard", card_total=54, designer=_d)
        # `animal` is required: Faction.save() derives a default picture from it.
        self.faction_a = Faction.objects.create(title="Marquise", type="M", reach=10,
                                                animal="cat", designer=_d)
        self.faction_b = Faction.objects.create(title="Eyrie", type="M", reach=7,
                                                animal="bird", designer=_d)

        self.opponent = Profile.objects.create(discord="opponent")
        self.client.force_login(self.user)

    def tearDown(self):
        user_logged_in.connect(user_logged_in_handler)

    def _payload(self, **extra):
        """A minimal valid two-player game submission."""
        data = {
            'platform': 'Tabletop Simulator',
            'type': 'Live',
            'map': self.map.pk,
            'deck': self.deck.pk,
            'round': self.round.pk,
            'final': 'True',
            'date_posted': '2026-01-01 12:00:00',
            'form-TOTAL_FORMS': '2',
            'form-INITIAL_FORMS': '0',
            'form-MIN_NUM_FORMS': '0',
            'form-MAX_NUM_FORMS': '1000',
            'form-0-faction': self.faction_a.pk,
            'form-0-player': self.profile.pk,
            'form-0-score': '30',
            'form-0-win': 'on',
            'form-1-faction': self.faction_b.pk,
            'form-1-player': self.opponent.pk,
            'form-1-score': '20',
        }
        data.update(extra)
        return data

    def _seat(self, series, profile, seat_number):
        """Seat a profile in a match series. Match mode restricts the effort
        formset's player choices to seated participants (_get_match_profiles),
        so a match submission needs the full Profile -> TournamentPlayer ->
        StageParticipant -> MatchSeat chain to validate."""
        tp = TournamentPlayer.objects.create(profile=profile,
                                             tournament=self.tournament)
        sp = StageParticipant.objects.create(stage=self.stage, tournament_player=tp)
        return MatchSeat.objects.create(series=series, stage_participant=sp,
                                        seat_number=seat_number)

    def _record_committed(self, url, payload):
        """POST a game with every Discord path patched, running the on_commit
        callbacks -- they otherwise never fire inside TestCase's transaction.

        Patched on services.game_recording, NOT views: the save path (and every
        announcement in it) lives there now so the Discord box-score path can
        record a game without a request. The view only builds the forms."""
        svc = 'the_warroom.services.game_recording.'
        with mock.patch(svc + 'post_to_tournament_channel') as announce, \
             mock.patch(svc + 'post_channel_message_task') as thread_post, \
             mock.patch(svc + 'edit_channel_message_task') as edit_task, \
             mock.patch(svc + 'send_rich_discord_message_task'):
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(url, payload)
        return resp, announce, thread_post, edit_task

    def test_standalone_game_announces(self):
        """The case that never fired before: no match, no LFG thread, just a
        round that belongs to a tournament."""
        url = reverse('record-game')
        resp, announce, _, _ = self._record_committed(url, self._payload())
        self.assertEqual(Game.objects.count(), 1)
        announce.assert_called_once()
        args = announce.call_args.args
        self.assertEqual(args[0], self.tournament)
        self.assertEqual(args[1], 'results_channel')
        self.assertIn('See the results [here]', args[2])

    def test_game_outside_a_tournament_does_not_announce(self):
        """A round with no tournament resolves to None and is skipped."""
        orphan = Round.objects.create(round_number=9, is_active=True)
        url = reverse('record-game')
        _, announce, _, _ = self._record_committed(
            url, self._payload(round=orphan.pk))
        announce.assert_not_called()

    def test_editing_a_final_game_does_not_repost(self):
        """The repost guard: `game_was_final` is read AFTER any rebinding, so a
        second submission against an already-final game stays silent."""
        url = reverse('record-game')
        _, announce, _, _ = self._record_committed(url, self._payload())
        announce.assert_called_once()

        game = Game.objects.get()
        edit_url = reverse('game-update', kwargs={'id': game.id})
        efforts = list(game.efforts.order_by('seat'))
        edit_payload = self._payload(**{
            'form-INITIAL_FORMS': '2',
            'form-0-id': efforts[0].pk,
            'form-1-id': efforts[1].pk,
            'nickname': 'renamed',
        })
        _, announce2, _, _ = self._record_committed(edit_url, edit_payload)
        announce2.assert_not_called()

    def test_resubmitting_to_a_match_that_already_has_a_final_game_does_not_repost(self):
        """The guard's real teeth. Posting to ?match=<id> WITHOUT an id rebinds
        `obj` to the match's existing game at views.py:1218 -- after
        `initial_game_status` was read off a blank Game() and frozen at False.
        A guard keyed on initial_game_status would see "not final -> final" and
        announce a second time; `game_was_final`, read after the rebinding, sees
        the game as already final and stays quiet.
        """
        series = MatchSeries.objects.create(round=self.round)
        match = Match.objects.create(round=self.round, series=series)
        self._seat(series, self.profile, 1)
        self._seat(series, self.opponent, 2)

        match_url = f"{reverse('record-game')}?match={match.pk}"
        _, announce, _, _ = self._record_committed(match_url, self._payload(
            match_id=match.pk))
        announce.assert_called_once()

        match.refresh_from_db()
        self.assertIsNotNone(match.game_id, "match should now hold the game")
        game = match.game
        efforts = list(game.efforts.order_by('seat'))

        # Same URL, still no `id` in the path -- this is the rebinding path.
        # INITIAL_FORMS must match the saved efforts or the stale-submission
        # guard redirects before the view ever reaches the announce block.
        _, announce2, _, _ = self._record_committed(match_url, self._payload(
            match_id=match.pk,
            **{
                'form-INITIAL_FORMS': '2',
                'form-0-id': efforts[0].pk,
                'form-1-id': efforts[1].pk,
            }))
        announce2.assert_not_called()
        self.assertEqual(Game.objects.count(), 1, "must not have created a 2nd game")

    def test_lfg_game_announces_in_both_the_thread_and_the_results_channel(self):
        """LFG games used to reach only their own thread: the results-channel
        post sat behind `elif match_mode`, which the LFG branch short-circuited.
        Both messages must now go out -- they have different audiences."""
        role = GuildLFGRole.objects.create(guild=self.guild, name="TTS LFG",
                                           tournament=self.tournament)
        thread = LFGThread.objects.create(thread_id="300000000000000033",
                                          guild=self.guild, lfg_role=role,
                                          host=self.profile)
        thread.players.add(self.profile, self.opponent)

        url = f"{reverse('record-game')}?lfg={thread.pk}"
        _, announce, thread_post, _ = self._record_committed(
            url, self._payload(lfg_id=thread.pk))

        announce.assert_called_once()
        self.assertEqual(announce.call_args.args[0], self.tournament)
        self.assertEqual(announce.call_args.args[1], 'results_channel')
        # ...and the LFG thread still got its own post.
        thread_post.delay.assert_called_once()
        self.assertEqual(thread_post.delay.call_args.args[0], thread.thread_id)

    def test_match_game_announces_in_both_the_group_thread_and_results_channel(self):
        """The pre-existing match behaviour must survive the lift: one results
        post AND the group-thread post, not one at the expense of the other."""
        # match_thread_id reads the URL off the series' PlayerGroup and only
        # accepts it when the guild in the URL is the tournament's own guild.
        group = PlayerGroup.objects.create(
            round=self.round,
            discord_thread=f"https://discord.com/channels/{self.guild.guild_id}"
                           f"/400000000000000044")
        series = MatchSeries.objects.create(round=self.round, player_group=group)
        match = Match.objects.create(round=self.round, series=series)
        self._seat(series, self.profile, 1)
        self._seat(series, self.opponent, 2)

        url = f"{reverse('record-game')}?match={match.pk}"
        _, announce, thread_post, _ = self._record_committed(
            url, self._payload(match_id=match.pk))

        announce.assert_called_once()
        thread_post.delay.assert_called_once()

    # ── naming the game, linking its thread, tagging its recorder ──

    def _match_with_thread(self, thread_guild=None):
        """A match whose group thread URL points at `thread_guild` (default: the
        tournament's own guild, which match_thread_id requires)."""
        guild_id = thread_guild or self.guild.guild_id
        group = PlayerGroup.objects.create(
            round=self.round,
            discord_thread=f"https://discord.com/channels/{guild_id}"
                           f"/400000000000000044")
        series = MatchSeries.objects.create(round=self.round, player_group=group)
        match = Match.objects.create(round=self.round, series=series)
        self._seat(series, self.profile, 1)
        self._seat(series, self.opponent, 2)
        return match, group

    def test_the_recorder_is_tagged_without_pinging(self):
        """BOTH halves are the feature. A <@id> with no allowed_mentions is a
        ping -- Discord's default parses every mention -- so asserting only the
        tag would let the notification regress silently."""
        self.profile.discord_id = "700000000000000007"
        self.profile.save(update_fields=["discord_id"])

        _, announce, _, _ = self._record_committed(
            reverse('record-game'), self._payload())

        self.assertIn(f"<@{self.profile.discord_id}>", announce.call_args.args[2])
        self.assertEqual(announce.call_args.kwargs["allowed_mentions"],
                         {"parse": []})

    def test_a_recorder_without_a_discord_id_falls_back_to_a_plain_name(self):
        """discord_id is null AND blank. A literal "<@>" would make Discord
        reject the whole payload with a 400, so the guard is load-bearing."""
        self.assertFalse(self.profile.discord_id)
        _, announce, _, _ = self._record_committed(
            reverse('record-game'), self._payload())

        content = announce.call_args.args[2]
        self.assertIn(f"recorded by {self.profile.name}.", content)
        self.assertNotIn("<@", content)

    def test_a_match_game_links_the_group_thread(self):
        match, group = self._match_with_thread()
        url = f"{reverse('record-game')}?match={match.pk}"
        _, announce, _, _ = self._record_committed(
            url, self._payload(match_id=match.pk, nickname="Grand Final"))

        self.assertIn(f"[Grand Final]({group.discord_thread})",
                      announce.call_args.args[2])

    def test_an_lfg_game_links_the_lfg_thread(self):
        role = GuildLFGRole.objects.create(guild=self.guild, name="TTS LFG",
                                           tournament=self.tournament)
        thread = LFGThread.objects.create(thread_id="300000000000000033",
                                          guild=self.guild, lfg_role=role,
                                          host=self.profile)
        thread.players.add(self.profile, self.opponent)

        url = f"{reverse('record-game')}?lfg={thread.pk}"
        _, announce, _, _ = self._record_committed(
            url, self._payload(lfg_id=thread.pk, nickname="Friday Night"))

        self.assertIn(f"[Friday Night]({thread.thread_url()})",
                      announce.call_args.args[2])

    def test_recording_the_game_strips_the_tracked_boxscore_messages_record_line(self):
        """A boxscore-API upload staged a "record the game" link on some earlier
        message; once the game is actually recorded, that link is stale and the
        message should be rewritten back to its stored pre-record-line body."""
        role = GuildLFGRole.objects.create(guild=self.guild, name="TTS LFG 2",
                                           tournament=self.tournament)
        thread = LFGThread.objects.create(
            thread_id="300000000000000099", guild=self.guild, lfg_role=role,
            host=self.profile, boxscore_message_id="555444333",
            boxscore_message_body="Box score uploaded — 2 seats, 1 turns.")
        thread.players.add(self.profile, self.opponent)

        url = f"{reverse('record-game')}?lfg={thread.pk}"
        _, _, _, edit_task = self._record_committed(
            url, self._payload(lfg_id=thread.pk))

        edit_task.delay.assert_called_once_with(
            thread.thread_id, "555444333",
            "Box score uploaded — 2 seats, 1 turns.")

    def test_recording_a_match_strips_the_group_threads_record_line(self):
        """The same rewrite, for a thread that records in MATCH mode.

        A tournament group thread is promoted out of lfg_mode (its ?lfg= link
        can't record a series), so while this rewrite lived inside the lfg_mode
        branch it never ran for exactly the threads a box score is uploaded
        from -- leaving a stale "record the game" link in the thread forever.
        """
        series = MatchSeries.objects.create(round=self.round)
        match = Match.objects.create(round=self.round, series=series,
                                     match_number=1)
        self._seat(series, self.profile, 1)
        self._seat(series, self.opponent, 2)
        LFGThread.objects.create(
            thread_id="300000000000000097", guild=self.guild, series=series,
            boxscore_message_id="555444222",
            boxscore_message_body="Box score uploaded — 2 seats, 1 turns.")

        url = f"{reverse('record-game')}?match={match.id}"
        _, _, _, edit_task = self._record_committed(
            url, self._payload(match_id=match.id))

        edit_task.delay.assert_called_once_with(
            "300000000000000097", "555444222",
            "Box score uploaded — 2 seats, 1 turns.")

    def test_editing_a_recorded_game_does_not_rewrite_the_message_again(self):
        """The rewrite is a one-shot: the message is already back to its stored
        body, so later edits must not keep re-sending the same edit."""
        role = GuildLFGRole.objects.create(guild=self.guild, name="TTS LFG 4",
                                           tournament=self.tournament)
        thread = LFGThread.objects.create(
            thread_id="300000000000000096", guild=self.guild, lfg_role=role,
            host=self.profile, boxscore_message_id="555444111",
            boxscore_message_body="Box score uploaded.")
        thread.players.add(self.profile, self.opponent)

        url = f"{reverse('record-game')}?lfg={thread.pk}"
        _, _, _, edit_task = self._record_committed(
            url, self._payload(lfg_id=thread.pk))
        edit_task.delay.assert_called_once()

        game = Game.objects.get()
        efforts = list(game.efforts.order_by('seat'))
        edit_url = reverse('game-update', kwargs={'id': game.id})
        _, _, _, edit_task2 = self._record_committed(edit_url, self._payload(**{
            'form-INITIAL_FORMS': '2',
            'form-0-id': efforts[0].pk,
            'form-1-id': efforts[1].pk,
            'nickname': 'renamed',
        }))
        edit_task2.delay.assert_not_called()

    def test_recording_the_game_leaves_no_boxscore_message_untouched(self):
        """The common case: no boxscore-API upload ever happened for this
        thread, so there is nothing to edit."""
        role = GuildLFGRole.objects.create(guild=self.guild, name="TTS LFG 3",
                                           tournament=self.tournament)
        thread = LFGThread.objects.create(thread_id="300000000000000098",
                                          guild=self.guild, lfg_role=role,
                                          host=self.profile)
        thread.players.add(self.profile, self.opponent)

        url = f"{reverse('record-game')}?lfg={thread.pk}"
        _, _, _, edit_task = self._record_committed(
            url, self._payload(lfg_id=thread.pk))

        edit_task.delay.assert_not_called()

    def test_a_game_with_no_thread_names_it_without_a_link(self):
        """A standalone game still gets its NAME -- an improvement on the bare
        word "Game" -- just no link to jump to."""
        _, announce, _, _ = self._record_committed(
            reverse('record-game'), self._payload(nickname="Ladder Game"))

        content = announce.call_args.args[2]
        self.assertTrue(content.startswith("Ladder Game recorded by"), content)
        self.assertNotIn("](https://discord.com", content)

    def test_a_thread_url_in_the_wrong_guild_is_not_linked(self):
        """The schedule announcement interpolates discord_thread raw; this one
        gates on match_thread_id, so a stale or mistyped URL degrades to the
        unlinked name rather than publishing a link into another server."""
        match, group = self._match_with_thread(thread_guild="999999999999999999")
        url = f"{reverse('record-game')}?match={match.pk}"
        _, announce, _, _ = self._record_committed(
            url, self._payload(match_id=match.pk, nickname="Grand Final"))

        content = announce.call_args.args[2]
        self.assertNotIn(group.discord_thread, content)
        self.assertTrue(content.startswith("Grand Final recorded by"), content)

    def test_a_game_with_no_nickname_falls_back_to_a_platform_name(self):
        """Game.nickname is null AND blank. Mirrors the rich-message title's own
        fallback, so both announcements for one game agree on its name."""
        _, announce, _, _ = self._record_committed(
            reverse('record-game'), self._payload())

        self.assertTrue(
            announce.call_args.args[2].startswith("Tabletop Simulator Game recorded by"),
            announce.call_args.args[2])


class MatchModeSeatOrderTests(ResultsChannelViewAnnounceTests):
    """Row order in match mode.

    MatchSeat.seat_number is nullable and in practice just the order players were
    ADDED to the match. When the linked group thread holds a real seating -- set
    by /seating, /adset or a box score -- that is the order the game was played
    in, so it drives the form instead.
    """

    def _thread_for(self, series, order, seating_set=True, factions=None,
                    turns_data=None):
        """A group thread seating `order` 1..N.

        An entry may be a Profile or None -- None is a seat the box score
        recorded but nobody could identify, which is the case the faction
        fallback exists for. `factions` is a parallel list, same length."""
        thread = LFGThread.objects.create(
            thread_id=f"seatorder-{series.pk}", series=series,
            seating_set=seating_set, turns_data=turns_data or [])
        for i, profile in enumerate(order, 1):
            LFGSeat.objects.create(
                thread=thread, profile=profile, seat_number=i,
                faction=(factions or [None] * len(order))[i - 1])
        return thread

    def _rows(self, match):
        """The player pk pre-filled into each formset row, in row order."""
        response = self.client.get(f"{reverse('record-game')}?match={match.pk}")
        return [f.initial.get('player') for f in response.context['formset'].forms]

    def _factions(self, match):
        """The faction pk pre-filled into each row, in row order."""
        response = self.client.get(f"{reverse('record-game')}?match={match.pk}")
        return [f.initial.get('faction') for f in response.context['formset'].forms]

    def _grid(self, match):
        """The prefilled score grid, keyed by form row index.

        Read from grid_prefill_json -- the view serialises it there for the
        client rather than exposing the dict itself. Keys come back as STRINGS
        through JSON, so they are normalised to ints here."""
        response = self.client.get(f"{reverse('record-game')}?match={match.pk}")
        payload = json.loads(response.context['grid_prefill_json'])
        return {int(k): v for k, v in payload['rows'].items()}

    def _faction(self, title):
        from the_keep.models import Faction
        return Faction.objects.create(title=title, type="M", reach=5,
                                      animal="cat", designer=self.profile)

    def _match_with(self, seat_order):
        series = MatchSeries.objects.create(round=self.round)
        match = Match.objects.create(round=self.round, series=series)
        for i, profile in enumerate(seat_order, 1):
            self._seat(series, profile, i)
        return match, series

    # ── faction fallback for seats nobody claimed ───────────────────────────

    def test_an_unclaimed_seats_faction_reaches_its_row(self):
        """The reported bug. A box score recorded Woodland Alliance for a player
        nobody could identify; the seat has a faction and no profile, so the
        profile join cannot reach it and the faction was simply lost."""
        wa = self._faction("Woodland Alliance")
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.profile, self.opponent, None],
                         factions=[None, None, wa])
        factions = self._factions(match)
        self.assertEqual(len(factions), 3)
        self.assertEqual(factions[2], wa.pk)

    def test_an_unclaimed_seat_never_displaces_a_players_faction(self):
        """THE safety property. A profile-less seat is placed positionally, so
        the guarantee that it cannot land on a real player's row has to hold
        even when it comes FIRST in the thread's seating."""
        a = self._faction("Alpha")
        b = self._faction("Beta")
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [None, self.profile, self.opponent],
                         factions=[a, b, None])
        factions = self._factions(match)
        # profile keeps Beta -- the unclaimed Alpha did not take its row.
        rows = self._rows(match)
        self.assertEqual(factions[rows.index(self.profile.pk)], b.pk)
        self.assertNotIn(a.pk, factions[:2])

    def test_two_unclaimed_seats_take_distinct_rows(self):
        a = self._faction("Alpha")
        b = self._faction("Beta")
        match, series = self._match_with([self.profile])
        self._thread_for(series, [self.profile, None, None],
                         factions=[None, a, b])
        factions = self._factions(match)
        self.assertEqual(len(factions), 3)
        self.assertEqual(sorted(f for f in factions[1:]), sorted([a.pk, b.pk]))

    def test_the_profile_join_still_wins_where_it_applies(self):
        """The fallback must not change how a SEATED player's faction is
        joined -- that stays keyed on profile, not position."""
        a = self._faction("Alpha")
        match, series = self._match_with([self.profile, self.opponent])
        # Thread seats them in the opposite order, so a positional join would
        # put Alpha on the wrong player.
        self._thread_for(series, [self.opponent, self.profile],
                         factions=[a, None])
        rows = self._rows(match)
        factions = self._factions(match)
        self.assertEqual(factions[rows.index(self.opponent.pk)], a.pk)

    def test_an_unclaimed_seat_with_no_faction_is_ignored(self):
        match, series = self._match_with([self.profile])
        self._thread_for(series, [self.profile, None], factions=[None, None])
        self.assertEqual(self._factions(match), [None, None])

    # ── equal seat counts: no spare row for an unidentified seat ────────────
    #
    # Every test above seats FEWER players in the match than the box score
    # captured, so max(seat_count, len(captured_seats)) creates a trailing row
    # that no MatchSeat occupies and the profile-less seat lands there. The
    # 3-vs-3 case has no such row: `unclaimed` comes up empty, the seat mapped
    # to None, and its faction and scores were silently dropped while a real
    # participant was auto-filled onto its row.

    def _third(self):
        return Profile.objects.create(discord="third")

    def test_equal_counts_still_place_an_unidentified_seats_faction(self):
        """The reported bug: 3 match seats, 3 captured seats, the last
        unidentified. No spare row exists, so the seat has to take its own."""
        wa = self._faction("Woodland Alliance")
        match, series = self._match_with(
            [self.profile, self.opponent, self._third()])
        self._thread_for(series, [self.profile, self.opponent, None],
                         factions=[None, None, wa])
        self.assertEqual(self._factions(match)[2], wa.pk)

    def test_equal_counts_leave_an_unidentified_seats_player_blank(self):
        """MatchSeat cannot express "nobody identified" -- the whole chain to
        profile is non-nullable -- so the roster used to supply a real player
        for a seat the box score explicitly could not resolve."""
        match, series = self._match_with(
            [self.profile, self.opponent, self._third()])
        self._thread_for(series, [self.profile, self.opponent, None])
        rows = self._rows(match)
        self.assertEqual(len(rows), 3)
        self.assertIsNone(rows[2])
        # The identified seats keep their own players.
        self.assertEqual(rows[0], self.profile.pk)
        self.assertEqual(rows[1], self.opponent.pk)

    # ── tournament-blocked components are summarised on the banner ──────────
    #
    # Match mode narrows every component field to the tournament's asset list,
    # so a thread can hold a value the form cannot offer. Those used to be a
    # messages.warning per field -- and the per-seat faction/vagabond drops had
    # no warning at all, since _apply_picked_seat has no request. They are now
    # collected into one list the match banner renders.

    def _blocked(self, match):
        response = self.client.get(f"{reverse('record-game')}?match={match.pk}")
        return response.context['blocked_components']

    def _official_only(self):
        """Switch the tournament to OFFICIAL assets. The factions _faction()
        builds are official=False by default, so this blocks them without
        touching any asset list by hand."""
        from the_warroom.models import AssetModeChoices
        self.tournament.asset_mode = AssetModeChoices.OFFICIAL
        self.tournament.save(update_fields=['asset_mode'])

    def test_a_blocked_faction_is_named_on_the_banner_with_its_seat(self):
        """This one had NO warning before: _apply_picked_seat drops a faction the
        tournament forbids and has no request to message through, so the field
        just came back empty with nothing said."""
        blocked_faction = self._faction("Contraband Cats")
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.profile, self.opponent],
                         factions=[None, blocked_faction])
        self._official_only()
        blocked = self._blocked(match)
        self.assertEqual(blocked, ["Contraband Cats (seat 2)"])
        # ...and the field really is empty, which is what the banner explains.
        self.assertIsNone(self._factions(match)[1])

    def test_an_allowed_faction_leaves_the_banner_clean(self):
        """The banner must stay on its normal message when nothing was dropped,
        or every match game would look like it had a problem."""
        allowed = self._faction("Legal Cats")
        allowed.official = True
        allowed.save(update_fields=['official'])
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.profile, self.opponent],
                         factions=[None, allowed])
        self._official_only()
        self.assertEqual(self._blocked(match), [])
        self.assertEqual(self._factions(match)[1], allowed.pk)

    def test_the_blocked_list_is_free_of_duplicates(self):
        """Two seats on the same forbidden faction is one problem, not two."""
        blocked_faction = self._faction("Contraband Cats")
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.profile, self.opponent],
                         factions=[blocked_faction, blocked_faction])
        self._official_only()
        # Distinct seats, so both are named -- but neither string repeats.
        blocked = self._blocked(match)
        self.assertEqual(len(blocked), len(set(blocked)))

    def test_equal_counts_still_prefill_an_unidentified_seats_scores(self):
        match, series = self._match_with(
            [self.profile, self.opponent, self._third()])
        self._thread_for(series, [self.profile, self.opponent, None],
                         turns_data=[self._turns(1, [2, 5, 9]),
                                     self._turns(2, [1, 4, 8]),
                                     self._turns(3, [3, 6, 7])])
        grid = self._grid(match)
        self.assertIn(2, grid)
        self.assertTrue(grid[2]['cells'])

    def test_where_the_unidentified_seat_sits_does_not_shift_the_others(self):
        """Order-independence. A profile join is an exact answer and is settled
        FIRST, so an unidentified seat early in the seating takes the leftover
        row rather than grabbing one a later join needs -- which would shift
        every row after it and put scores on the wrong players.

        Note the blank row is NOT row 0: the identified seats keep the rows
        their profiles map to, and the unidentified one gets what is left."""
        match, series = self._match_with(
            [self.profile, self.opponent, self._third()])
        self._thread_for(series, [None, self.profile, self.opponent])
        rows = self._rows(match)
        # Both identified players are present, each exactly once.
        self.assertIn(self.profile.pk, rows)
        self.assertIn(self.opponent.pk, rows)
        # Exactly one row is left blank for the seat nobody could identify.
        self.assertEqual(rows.count(None), 1)

    def test_the_unidentified_row_is_the_one_carrying_its_box_score(self):
        """The blank player and the prefilled scores must be the SAME row --
        the failure mode being a score sitting under someone else's name."""
        match, series = self._match_with(
            [self.profile, self.opponent, self._third()])
        self._thread_for(series, [None, self.profile, self.opponent],
                         turns_data=[self._turns(1, [7, 7, 7]),
                                     self._turns(2, [2, 5, 9]),
                                     self._turns(3, [1, 4, 8])])
        rows = self._rows(match)
        grid = self._grid(match)
        blank = rows.index(None)
        # Seat 1's scores (the unidentified one) landed on the blank row.
        self.assertEqual([c['value'] for c in grid[blank]['cells']], [7, 7, 7])

    # ── box score scores in match mode ──────────────────────────────────────

    def _turns(self, seat_no, scores, dominance=None):
        entry = {"turn_order": seat_no,
                 "turns": [{"turn": i + 1, "score": v}
                           for i, v in enumerate(scores)]}
        if dominance:
            entry["dominance"] = dominance
        return entry

    def test_match_mode_prefills_the_score_grid(self):
        """Never implemented: the turns_data block lived inside `if lfg_mode`,
        so a match recorded from a box score had every score retyped by hand."""
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.profile, self.opponent],
                         turns_data=[self._turns(1, [2, 5, 9]),
                                     self._turns(2, [1, 4, 8])])
        grid = self._grid(match)
        self.assertIn(0, grid)
        self.assertIn(1, grid)
        self.assertTrue(grid[0]['cells'])

    def test_scores_follow_the_player_not_the_position(self):
        """turn_order 1 belongs to whoever the thread seated first, so when the
        rows are reordered the score must travel with them."""
        match, series = self._match_with([self.profile, self.opponent])
        # Thread seats opponent FIRST, so turn_order 1 is theirs.
        self._thread_for(series, [self.opponent, self.profile],
                         turns_data=[self._turns(1, [9, 9, 9]),
                                     self._turns(2, [1, 1, 1])])
        rows = self._rows(match)
        grid = self._grid(match)
        opp_row = rows.index(self.opponent.pk)
        self.assertEqual(grid[opp_row]['cells'][0]['value'], 9)

    def test_the_suit_dominance_is_prefilled(self):
        """Effort.dominance IS the suit (Fox / Mouse / Frog); there is no
        separate field. A recorder would otherwise retype it."""
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.profile, self.opponent],
                         turns_data=[self._turns(1, [2], dominance="Fox")])
        response = self.client.get(f"{reverse('record-game')}?match={match.pk}")
        forms = response.context['formset'].forms
        self.assertEqual(forms[0].initial.get('dominance'), "Fox")

    def test_scores_are_skipped_when_the_seating_is_not_real(self):
        """seating_set False means the rows follow MatchSeat order, which bears
        no relation to box-score seat numbers -- a score would land on the wrong
        player. Absent beats wrong."""
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.profile, self.opponent],
                         seating_set=False,
                         turns_data=[self._turns(1, [2, 5, 9])])
        self.assertEqual(self._grid(match), {})

    def test_a_malformed_turns_entry_drops_only_itself(self):
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.profile, self.opponent],
                         turns_data=[{"turn_order": 1, "turns": "not-a-list"},
                                     self._turns(2, [1, 4, 8])])
        grid = self._grid(match)
        self.assertNotIn(0, grid)
        self.assertIn(1, grid)

    def test_an_entry_for_an_unknown_seat_is_ignored(self):
        match, series = self._match_with([self.profile])
        self._thread_for(series, [self.profile],
                         turns_data=[self._turns(7, [2, 5, 9])])
        self.assertEqual(self._grid(match), {})

    def test_the_thread_seating_drives_the_row_order(self):
        match, series = self._match_with([self.profile, self.opponent])
        # The thread says the opposite order.
        self._thread_for(series, [self.opponent, self.profile])
        self.assertEqual(self._rows(match), [self.opponent.pk, self.profile.pk])

    def test_no_player_is_placed_when_the_seating_is_filler(self):
        """seating_set False means /pick assigned factions without seating, so
        those seat numbers assert nothing -- and MatchSeat's own numbering is just
        the order players were ADDED. With no real order, no player is placed on a
        row: a guessed seating reads exactly like a known one to the recorder."""
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.opponent, self.profile], seating_set=False)
        self.assertEqual(self._rows(match), [None, None])

    def test_no_player_is_placed_with_no_thread(self):
        """The common case: a match recorded without any Discord thread. The
        roster still sizes the form and still fills the dropdown -- only the
        ordering is withheld, because nothing established one."""
        match, _series = self._match_with([self.profile, self.opponent])
        self.assertEqual(self._rows(match), [None, None])

    def test_the_roster_is_still_offered_when_no_player_is_placed(self):
        """Withholding the ORDER must not withhold WHO: the dropdown stays scoped
        to the match participants so the recorder picks from the right four."""
        match, _series = self._match_with([self.profile, self.opponent])
        response = self.client.get(f"{reverse('record-game')}?match={match.pk}")
        formset = response.context['formset']
        self.assertEqual(len(formset.forms), 2)
        self.assertCountEqual(
            list(formset.forms[0].fields['player'].queryset),
            [self.profile, self.opponent])

    def test_a_player_the_thread_does_not_seat_keeps_their_place_at_the_end(self):
        """MatchSeat stays authoritative for WHO plays: someone absent from the
        box score still gets a row, just after the seated ones."""
        third = Profile.objects.create(discord='thirdp', discord_id='9903')
        match, series = self._match_with([self.profile, self.opponent, third])
        self._thread_for(series, [self.opponent, self.profile])
        self.assertEqual(self._rows(match),
                         [self.opponent.pk, self.profile.pk, third.pk])

    def test_an_extra_seat_in_the_thread_gets_its_own_row(self):
        """A box score can seat more players than the bracket knows about. The
        row exists so the faction and score are visible; its player cannot be
        chosen, because the dropdown is restricted to match participants."""
        stranger = Profile.objects.create(discord='stranger5', discord_id='9905')
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.profile, self.opponent, stranger])
        rows = self._rows(match)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[:2], [self.profile.pk, self.opponent.pk])
        self.assertIsNone(rows[2])

    def test_the_extra_row_cannot_offer_the_off_roster_player(self):
        stranger = Profile.objects.create(discord='stranger6', discord_id='9906')
        match, series = self._match_with([self.profile, self.opponent])
        self._thread_for(series, [self.profile, self.opponent, stranger])
        response = self.client.get(f"{reverse('record-game')}?match={match.pk}")
        choices = response.context['formset'].forms[2].fields['player'].queryset
        self.assertNotIn(stranger.pk, [p.pk for p in choices])


class MatchLinkGameTests(TestCase):
    """The moderator-only 'link an existing game to a scheduled match' endpoint.

    Covers the three writes the link performs (link, roster sync, nickname), the
    unlink that reverses only the link, and the permission/state gates -- the
    endpoint is reachable independently of the button that opens it.
    """

    def setUp(self):
        user_logged_in.disconnect(user_logged_in_handler)

        self.user = User.objects.create_user(username="mod", password="x")
        self.profile = self.user.profile
        self.profile.discord = "mod"
        # Group "A" backs both `admin` and `player`; the endpoint's gate mirrors
        # can_manage, which requires profile.player as well as has_permission.
        self.profile.group = "A"
        self.profile.player_onboard = True
        self.profile.save()

        self.tournament = Tournament.objects.create(name="Link Cup", is_active=True)
        self.stage = Stage.objects.create(tournament=self.tournament, name="S1",
                                          order=1, is_active=True)
        self.round = Round.objects.create(
            stage=self.stage, round_number=1, is_active=True,
            bracket_status=Round.BracketStatusChoices.FINALIZED)

        _d = self.profile
        self.map = Map.objects.create(title="Autumn", clearings=12, designer=_d)
        self.deck = Deck.objects.create(title="Standard", card_total=54, designer=_d)
        self.faction_a = Faction.objects.create(title="Marquise", type="M", reach=10,
                                                animal="cat", designer=_d)
        self.faction_b = Faction.objects.create(title="Eyrie", type="M", reach=7,
                                                animal="bird", designer=_d)

        self.group = PlayerGroup.objects.create(round=self.round, group_number=1,
                                                name="Group A")
        self.series = MatchSeries.objects.create(
            round=self.round, player_group=self.group, number_of_games=1)
        self.match = Match.objects.create(round=self.round, series=self.series)

        self.p1 = Profile.objects.create(discord="alice")
        self.p2 = Profile.objects.create(discord="bob")
        self._seat(self.p1, 1)
        self._seat(self.p2, 2)

        self.client.force_login(self.user)

    def tearDown(self):
        user_logged_in.connect(user_logged_in_handler)

    def _seat(self, profile, seat_number):
        tp = TournamentPlayer.objects.create(profile=profile,
                                             tournament=self.tournament)
        sp = StageParticipant.objects.create(stage=self.stage, tournament_player=tp)
        return MatchSeat.objects.create(series=self.series, stage_participant=sp,
                                        seat_number=seat_number)

    def _game(self, players, final=True):
        """A recorded game in the match's round that no match has claimed."""
        game = Game.objects.create(round=self.round, map=self.map, deck=self.deck,
                                   final=final)
        for i, (profile, faction) in enumerate(players, start=1):
            Effort.objects.create(game=game, player=profile, faction=faction,
                                  seat=i, win=(i == 1))
        return game

    def _url(self):
        return reverse('match-link-game', kwargs={'match_id': self.match.pk})

    def _link(self, game):
        return self.client.post(self._url(),
                                data=json.dumps({'game_id': game.pk}),
                                content_type='application/json')

    # --- GET: candidates ---

    def test_lists_unlinked_games_in_the_round(self):
        game = self._game([(self.p1, self.faction_a), (self.p2, self.faction_b)])
        body = json.loads(self.client.get(self._url()).content)
        self.assertTrue(body['success'])
        self.assertEqual([g['id'] for g in body['games']], [game.pk])

    def test_exact_roster_game_sorts_first(self):
        """The game whose players equal the seats is nearly always the wanted one,
        so it must outrank a newer game that merely overlaps."""
        self._game([(self.p1, self.faction_a)])          # partial, newer
        exact = self._game([(self.p1, self.faction_a),
                            (self.p2, self.faction_b)])
        body = json.loads(self.client.get(self._url()).content)
        self.assertEqual(body['games'][0]['id'], exact.pk)
        self.assertTrue(body['games'][0]['exact_roster'])

    def test_excludes_games_from_other_rounds_and_linked_games(self):
        other_round = Round.objects.create(
            stage=self.stage, round_number=2,
            bracket_status=Round.BracketStatusChoices.FINALIZED)
        Game.objects.create(round=other_round, map=self.map, deck=self.deck)

        taken = self._game([(self.p1, self.faction_a)])
        other_match = Match.objects.create(round=self.round, series=self.series,
                                           game=taken)
        self.assertTrue(other_match.pk)

        body = json.loads(self.client.get(self._url()).content)
        self.assertEqual(body['games'], [])

    def test_get_is_allowed(self):
        """Regression: the sibling endpoint is POST-only, and copying its
        decorator would 405 the candidate fetch."""
        self.assertEqual(self.client.get(self._url()).status_code, 200)

    # --- GET: rendered candidate cards ---

    def _card(self, game_id=None):
        """The rendered HTML for one candidate (the first, unless given an id)."""
        body = json.loads(self.client.get(self._url()).content)
        for row in body['games']:
            if game_id is None or row['id'] == game_id:
                return row['html']
        self.fail(f'game {game_id} not among the candidates')

    def test_card_shows_faction_icons_and_the_winner_laurel(self):
        """The point of the card: each player's faction icon, with winner.png laid
        over the winner's."""
        game = self._game([(self.p1, self.faction_a), (self.p2, self.faction_b)])
        html = self._card(game.pk)

        self.assertIn(self.faction_a.small_icon.url, html)
        self.assertIn(self.faction_b.small_icon.url, html)
        self.assertIn('winner.png', html)
        # _game() marks only the first effort as the winner, so exactly one laurel.
        self.assertEqual(html.count('winner.png'), 1)
        self.assertIn(self.p1.display_name, html)
        self.assertIn(self.p2.display_name, html)

    def test_card_skips_an_effort_with_no_faction(self):
        """Effort.faction is nullable and cache_bust returns '' for an empty field,
        which would render a broken image."""
        game = Game.objects.create(round=self.round, map=self.map, deck=self.deck,
                                   final=True)
        Effort.objects.create(game=game, player=self.p1, faction=self.faction_a,
                              seat=1, win=True)
        Effort.objects.create(game=game, player=self.p2, faction=None, seat=2)

        html = self._card(game.pk)
        self.assertNotIn('src=""', html)
        self.assertIn(self.p1.display_name, html)
        # The factionless row is dropped entirely rather than rendered iconless.
        self.assertNotIn(self.p2.display_name, html)

    def test_card_shows_the_date_and_only_shows_a_nickname_when_set(self):
        """A nickname-less game gets the date alone -- no invented placeholder
        title, which would read identically on every card."""
        plain = self._game([(self.p1, self.faction_a)])
        self.assertEqual(plain.nickname, None)
        html = self._card(plain.pk)
        self.assertIn(plain.date_posted.strftime('%b'), html)

        plain.nickname = 'Semifinal rematch'
        plain.save(update_fields=['nickname'])
        html = self._card(plain.pk)
        self.assertIn('Semifinal rematch', html)
        self.assertIn(plain.date_posted.strftime('%b'), html)

    def test_card_marks_the_exact_roster_match_and_drafts(self):
        exact = self._game([(self.p1, self.faction_a), (self.p2, self.faction_b)])
        self.assertIn('Roster match', self._card(exact.pk))

        draft = self._game([(self.p1, self.faction_a)], final=False)
        draft_html = self._card(draft.pk)
        self.assertIn('Draft', draft_html)
        self.assertNotIn('Roster match', draft_html)

    def test_card_escapes_user_entered_text(self):
        """Nicknames and display names are user-entered; the template autoescapes
        them, which is what replaced the JS textContent handling."""
        game = self._game([(self.p1, self.faction_a)])
        game.nickname = '<script>alert(1)</script>'
        game.save(update_fields=['nickname'])

        html = self._card(game.pk)
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertIn('&lt;script&gt;', html)

    def test_candidate_cards_render_without_extra_queries(self):
        """The cards must render entirely from prefetched data.

        Faction is multi-table inheritance, so an unprefetched effort.faction costs
        a SELECT on the_keep_post per effort. Measured around the RENDER only --
        counting the whole helper would bury 4 extra queries under the candidate
        queryset's own cost, and counting a full request would add context-processor
        queries that move when the fixture creates Profiles.
        """
        # Distinct factions per seat: reusing two factions lets Django's per-queryset
        # instance cache dedupe the lookups, hiding the N+1 entirely.
        seats = []
        for i in range(4):
            profile = Profile.objects.create(discord=f"extra{i}")
            faction = Faction.objects.create(title=f"Extra {i}", type="M", reach=5,
                                             animal=f"beast{i}", designer=self.profile)
            seats.append((profile, faction))
        self._game(seats)

        games = list(
            Game.objects.filter(round_id=self.round.id, match__isnull=True)
            .prefetch_related(
                'efforts__player',
                Prefetch('efforts__faction',
                         queryset=Faction.objects.only(*Faction.LEADERBOARD_FIELDS))))

        with CaptureQueriesContext(connection) as ctx:
            for game in games:
                render_to_string('the_warroom/partials/link_game_candidate.html',
                                 {'game': game, 'exact_roster': False})

        self.assertEqual(
            len(ctx), 0,
            f'card rendering issued {len(ctx)} queries; it must read only '
            f'prefetched data')

    # --- POST: link ---

    def test_link_sets_game_status_nickname_and_roster(self):
        game = self._game([(self.p1, self.faction_a), (self.p2, self.faction_b)])
        response = self._link(game)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)['success'])

        self.match.refresh_from_db()
        game.refresh_from_db()
        self.assertEqual(self.match.game_id, game.pk)
        self.assertEqual(self.match.status, CompetitionStatus.COMPLETED)
        # match.name is derived from the player group in Match.save(), and is what
        # record_game_v2.html posts as the nickname in match mode.
        self.assertEqual(game.nickname, self.match.name)
        self.assertEqual(game.nickname, "Group A")

    def test_link_returns_rerendered_card(self):
        game = self._game([(self.p1, self.faction_a), (self.p2, self.faction_b)])
        body = json.loads(self._link(game).content)
        self.assertEqual(body['series_id'], self.series.pk)
        self.assertIn('<div class="card', body['html'])

    def test_link_replaces_roster_with_the_games_players(self):
        """Seats mirror who actually played: a scheduled player who didn't play
        loses their seat, and a player who did gains one."""
        ringer = Profile.objects.create(discord="ringer")
        game = self._game([(self.p1, self.faction_a), (ringer, self.faction_b)])
        self._link(game)

        seated = set(MatchSeat.objects
                     .filter(series=self.series)
                     .values_list('stage_participant__tournament_player__profile_id',
                                  flat=True))
        self.assertEqual(seated, {self.p1.pk, ringer.pk})

    def test_link_registers_players_missing_from_the_tournament(self):
        outsider = Profile.objects.create(discord="outsider")
        game = self._game([(self.p1, self.faction_a), (outsider, self.faction_b)])
        self._link(game)

        tp = TournamentPlayer.objects.filter(tournament=self.tournament,
                                             profile=outsider).first()
        self.assertIsNotNone(tp)
        self.assertTrue(StageParticipant.objects.filter(
            stage=self.stage, tournament_player=tp).exists())

    def test_link_dedupes_a_player_holding_two_efforts(self):
        """Nothing constrains Effort.player to be unique within a game (coalition
        and coop games seat one profile twice), which would otherwise create two
        MatchSeat rows for the same person."""
        game = Game.objects.create(round=self.round, map=self.map, deck=self.deck,
                                   final=True)
        Effort.objects.create(game=game, player=self.p1, faction=self.faction_a,
                              seat=1, win=True)
        Effort.objects.create(game=game, player=self.p1, faction=self.faction_b,
                              seat=2)
        self._link(game)

        self.assertEqual(MatchSeat.objects.filter(series=self.series).count(), 1)

    def test_linking_a_draft_game_leaves_the_match_active(self):
        game = self._game([(self.p1, self.faction_a)], final=False)
        self._link(game)
        self.match.refresh_from_db()
        self.assertEqual(self.match.status, CompetitionStatus.ACTIVE)

    def test_link_rejects_a_match_that_already_has_a_game(self):
        first = self._game([(self.p1, self.faction_a)])
        self._link(first)
        second = self._game([(self.p2, self.faction_b)])

        response = self._link(second)
        self.assertEqual(response.status_code, 400)
        self.match.refresh_from_db()
        self.assertEqual(self.match.game_id, first.pk)

    def test_link_rejects_a_game_in_another_round(self):
        other_round = Round.objects.create(
            stage=self.stage, round_number=2,
            bracket_status=Round.BracketStatusChoices.FINALIZED)
        game = Game.objects.create(round=other_round, map=self.map, deck=self.deck)
        self.assertEqual(self._link(game).status_code, 400)

    # --- POST: unlink ---

    def _unlink(self):
        return self.client.post(self._url(),
                                data=json.dumps({'action': 'unlink'}),
                                content_type='application/json')

    def test_unlink_clears_the_link_but_keeps_nickname_and_roster(self):
        ringer = Profile.objects.create(discord="ringer")
        game = self._game([(self.p1, self.faction_a), (ringer, self.faction_b)])
        self._link(game)

        self.assertEqual(self._unlink().status_code, 200)

        self.match.refresh_from_db()
        game.refresh_from_db()
        self.assertIsNone(self.match.game_id)
        self.assertEqual(self.match.status, CompetitionStatus.PENDING)
        # Deliberately NOT reverted -- link kept no "before" state to restore.
        self.assertEqual(game.nickname, "Group A")
        seated = set(MatchSeat.objects
                     .filter(series=self.series)
                     .values_list('stage_participant__tournament_player__profile_id',
                                  flat=True))
        self.assertEqual(seated, {self.p1.pk, ringer.pk})

    def test_unlink_keeps_the_match_name(self):
        """Match.save() rewrites self.name from the player group regardless of
        update_fields, so the unlink must restrict the fields it saves."""
        game = self._game([(self.p1, self.faction_a)])
        self._link(game)
        original = Match.objects.get(pk=self.match.pk).name

        self._unlink()
        self.assertEqual(Match.objects.get(pk=self.match.pk).name, original)

    def test_unlink_clears_series_winners(self):
        game = self._game([(self.p1, self.faction_a), (self.p2, self.faction_b)])
        self._link(game)
        self.assertTrue(MatchSeries.objects.get(pk=self.series.pk).winners.exists())

        self._unlink()
        series = MatchSeries.objects.get(pk=self.series.pk)
        self.assertFalse(series.winners.exists())
        self.assertEqual(series.status, CompetitionStatus.PENDING)

    def test_link_and_unlink_leave_the_tournament_open(self):
        """Finishing the last scheduled match no longer closes anything:
        competitions close only by end date or by a moderator. Unlinking keeps
        the hidden stage/round and the tournament ACTIVE too."""
        game = self._game([(self.p1, self.faction_a), (self.p2, self.faction_b)])
        self._link(game)
        self.tournament.refresh_from_db()
        self.assertEqual(self.tournament.status, CompetitionStatus.ACTIVE)

        self._unlink()
        for obj in (self.tournament, self.stage, self.round):
            obj.refresh_from_db()
            self.assertEqual(obj.status, CompetitionStatus.ACTIVE)

    def test_unlink_leaves_a_multi_game_series_active(self):
        """A best-of series whose other games are still recorded stays Active,
        not Pending -- the other_completed branch."""
        self.series.number_of_games = 3
        self.series.save(update_fields=['number_of_games'])
        sibling = Match.objects.create(round=self.round, series=self.series,
                                       status=CompetitionStatus.COMPLETED)
        self.assertTrue(sibling.pk)

        game = self._game([(self.p1, self.faction_a)])
        self._link(game)
        self._unlink()

        self.assertEqual(MatchSeries.objects.get(pk=self.series.pk).status,
                         CompetitionStatus.ACTIVE)

    def test_unlink_rejects_a_match_with_no_game(self):
        self.assertEqual(self._unlink().status_code, 400)

    def test_unlink_relists_the_game_as_a_candidate(self):
        game = self._game([(self.p1, self.faction_a)])
        self._link(game)
        self._unlink()

        body = json.loads(self.client.get(self._url()).content)
        self.assertEqual([g['id'] for g in body['games']], [game.pk])

    # --- Gates ---

    def test_non_moderator_is_refused(self):
        other = User.objects.create_user(username="rando", password="x")
        p = other.profile
        p.group = "P"          # player, but not a tournament moderator
        p.player_onboard = True
        p.save()
        self.client.force_login(other)

        self.assertEqual(self.client.get(self._url()).status_code, 403)
        game = self._game([(self.p1, self.faction_a)])
        self.assertEqual(self._link(game).status_code, 403)

    def test_unfinalized_bracket_is_refused(self):
        self.round.bracket_status = Round.BracketStatusChoices.DRAFT
        self.round.save(update_fields=['bracket_status'])
        game = self._game([(self.p1, self.faction_a)])
        self.assertEqual(self._link(game).status_code, 400)


class BoxScoreImportNormalizeTests(TestCase):
    """`normalize_turns` -- the one place the wire format's turn entries are
    interpreted, shared by the JSON upload and the LFG prefill."""

    def test_cumulative_scores_pass_through(self):
        cells, notes = normalize_turns([
            {'turn': 1, 'score': 3},
            {'turn': 2, 'score': 8, 'dominance': True},
        ])
        self.assertEqual(cells, [
            {'turn': 1, 'value': 3, 'dominance': False},
            {'turn': 2, 'value': 8, 'dominance': True},
        ])
        self.assertEqual(notes, [])

    def test_missing_turns_backfill_with_the_previous_total(self):
        # A gap means the score didn't move -- the grid needs a contiguous run
        # from turn 1, matching the server's Phase-1 backfill.
        cells, _ = normalize_turns([{'turn': 1, 'score': 5}, {'turn': 4, 'score': 20}])
        self.assertEqual([c['value'] for c in cells], [5, 5, 5, 20])

    def test_delta_keys_accumulate_into_a_running_total(self):
        cells, notes = normalize_turns([
            {'turn': 1, 'generic_points': 3},
            {'turn': 2, 'battle_points': 5, 'generic_points': 1},
        ])
        self.assertEqual([c['value'] for c in cells], [3, 9])
        # Category detail can't be shown by the V2 grid, so say so.
        self.assertEqual(len(notes), 1)
        self.assertIn('collapsed', notes[0])

    def test_a_turns_data_row_pastes_in_unchanged(self):
        # ScoreCard.turns_data carries BOTH a cumulative game_points_total and
        # per-turn deltas; the cumulative key must win.
        cells, _ = normalize_turns([
            {'turn_number': 1, 'total_points': 4, 'battle_points': 4,
             'game_points_total': 4, 'dominance': False},
            {'turn_number': 2, 'total_points': 6, 'battle_points': 6,
             'game_points_total': 10, 'dominance': True},
        ])
        self.assertEqual([c['value'] for c in cells], [4, 10])
        self.assertTrue(cells[1]['dominance'])

    def test_empty_and_missing_turns_are_not_errors(self):
        self.assertEqual(normalize_turns(None)[0], [])
        self.assertEqual(normalize_turns([])[0], [])

    def test_malformed_turns_are_rejected(self):
        for bad in ([{'turn': 0, 'score': 1}],
                    [{'turn': 1, 'score': 'abc'}],
                    [{'score': 5}],
                    [{'turn': 99, 'score': 1}],
                    'not-a-list'):
            with self.assertRaises(BoxScoreImportError):
                normalize_turns(bad)

    def test_duplicate_seat_numbers_are_rejected(self):
        with self.assertRaises(BoxScoreImportError):
            validate_participants([{'turn_order': 1}, {'turn_order': 1}])


class SeatNumberingValidationTests(TestCase):
    """Every participant must carry turn_order, and the values must be exactly
    1..N. Seat order is taken from turn_order, so a file that disagrees with
    itself has to say what it means rather than being seated by array position."""

    def _parse(self, seats):
        return parse_box_score_json(json.dumps({'participants': seats}))

    def test_a_clean_run_is_accepted(self):
        self._parse([{'turn_order': 1}, {'turn_order': 2}, {'turn_order': 3}])

    def test_the_array_order_does_not_have_to_match(self):
        """The whole point: [2, 1, 3] is valid and gets reordered downstream."""
        self._parse([{'turn_order': 2}, {'turn_order': 1}, {'turn_order': 3}])

    def test_the_seat_alias_is_accepted(self):
        self._parse([{'seat': 1}, {'seat': 2}])

    def test_a_duplicate_is_rejected_by_number(self):
        with self.assertRaises(BoxScoreImportError) as caught:
            self._parse([{'turn_order': 1}, {'turn_order': 1}])
        self.assertIn('share turn_order 1', str(caught.exception))

    def test_a_gap_is_rejected_and_names_the_missing_seat(self):
        with self.assertRaises(BoxScoreImportError) as caught:
            self._parse([{'turn_order': 1}, {'turn_order': 2}, {'turn_order': 4}])
        self.assertIn('turn_order 3 is missing', str(caught.exception))

    def test_a_participant_missing_turn_order_is_rejected_by_position(self):
        with self.assertRaises(BoxScoreImportError) as caught:
            self._parse([{'turn_order': 1}, {'turn_order': 2}, {}])
        self.assertIn('Participant 3', str(caught.exception))

    def test_a_file_with_no_turn_order_at_all_is_rejected(self):
        with self.assertRaises(BoxScoreImportError):
            self._parse([{'player': 'a'}, {'player': 'b'}])

    def test_n_is_the_file_count_not_a_roster_size(self):
        """This runs in the parser with no roster in scope. Five participants
        numbered 1-5 are internally consistent, whatever the game seats -- the
        seating gates reconcile that, not this check."""
        self._parse([{'turn_order': i} for i in range(1, 6)])

    def test_stored_turns_data_with_a_gap_is_still_valid(self):
        """THE reason this is not folded into validate_participants: decompose
        drops a participant with no turns and no dominance, so a real 4-player
        game can persist 3 entries. LFGThread.clean() runs the OTHER validator on
        that stored data and must keep accepting it."""
        validate_participants([{'turn_order': 1}, {'turn_order': 2},
                               {'turn_order': 4}])


class BoxScoreImportParseTests(TestCase):
    def test_a_bare_participants_list_is_accepted(self):
        # So a thread's stored turns_data can be pasted in directly.
        payload = parse_box_score_json(json.dumps([{'turn_order': 1}]))
        self.assertEqual(payload['participants'], [{'turn_order': 1}])

    def test_unusable_files_report_why(self):
        for raw, fragment in [('', 'empty'),
                              ('not json{', 'valid JSON'),
                              ('{"title": "x"}', 'participants')]:
            with self.assertRaises(BoxScoreImportError) as caught:
                parse_box_score_json(raw)
            self.assertIn(fragment, str(caught.exception))


class BoxScoreImportResolveTests(TestCase):
    """Resolution against the querysets the form's dropdowns are built from.

    That is the whole legality mechanism: a faction outside the supplied
    queryset simply doesn't resolve, so no separate "is this allowed" rule
    exists here to drift from the three that already govern the form.
    """

    def setUp(self):
        self.designer = Profile.objects.create(discord="designer")
        self.marquise = Faction.objects.create(title="Marquise", type="M", reach=10,
                                               animal="cat", designer=self.designer)
        self.eyrie = Faction.objects.create(title="Eyrie Dynasties", type="M", reach=7,
                                            animal="bird", designer=self.designer)
        self.vagabond_faction = Faction.objects.create(
            title="Vagabond", type="M", reach=5, animal="vagabond", designer=self.designer)
        self.ranger = Vagabond.objects.create(title="Ranger", animal="Fox",
                                              designer=self.designer)
        self.deck = Deck.objects.create(title="Squires & Disciples", card_total=54,
                                        designer=self.designer)
        self.map = Map.objects.create(title="Autumn", clearings=12, designer=self.designer)
        self.player = Profile.objects.create(discord="alice")

    def _buckets(self, factions=None, players=None):
        return {
            'factions': factions if factions is not None else Faction.objects.all(),
            'maps': Map.objects.all(),
            'decks': Deck.objects.all(),
            'vagabonds': Vagabond.objects.all(),
            'captains': Vagabond.objects.filter(captain=True),
            'landmarks': Landmark.objects.all(),
            'tweaks': Tweak.objects.all(),
            'hirelings': Hireling.objects.all(),
        }

    def _resolve(self, participants, *, factions=None, players=None, **kwargs):
        kwargs.setdefault('seat_limit', None)
        kwargs.setdefault('locked_indices', ())
        kwargs.setdefault('game_data', {})
        kwargs.setdefault('allow_game_fields', False)
        return resolve_import(
            participants,
            option_querysets=self._buckets(factions=factions),
            player_queryset=players if players is not None else Profile.objects.all(),
            **kwargs)

    def test_house_rules_are_read_from_houserules(self):
        rule = Tweak.objects.create(title="Rowdy Riverboats", designer=self.designer)
        result = self._resolve([{'turn_order': 1}], allow_game_fields=True,
                               game_data={'houserules': [rule.slug]})
        self.assertEqual(result.game['tweaks'], [rule.pk])

    def test_an_unknown_house_rule_is_named_as_one(self):
        result = self._resolve([{'turn_order': 1}], allow_game_fields=True,
                               game_data={'houserules': ['no-such-rule']})
        self.assertTrue(any('no house rule matching' in m for m in result.skipped),
                        result.skipped)

    def test_an_exported_game_imports_its_house_rules_back(self):
        """The API's `houserules` is the importer's key, so a downloaded game
        uploads back with its house rules."""
        from the_warroom.api.game_serializers import GameSerializer
        rule = Tweak.objects.create(title="Rowdy Riverboats", designer=self.designer)
        game = Game.objects.create(final=True)
        game.tweaks.add(rule)
        Effort.objects.create(game=game, faction=self.marquise, player=self.player,
                              seat=1, score=10)
        exported = json.loads(json.dumps(GameSerializer(game).data))
        result = self._resolve(exported['participants'], allow_game_fields=True,
                               game_data=exported)
        self.assertEqual(result.game['tweaks'], [rule.pk])

    def test_slugs_resolve_to_primary_keys(self):
        result = self._resolve([{'turn_order': 1, 'faction': self.marquise.slug,
                                 'player': self.player.slug}])
        self.assertEqual(result.seats[0]['form_index'], 0)
        self.assertEqual(result.seats[0]['fields']['faction'], self.marquise.pk)
        self.assertEqual(result.seats[0]['fields']['player'], self.player.pk)
        self.assertEqual(result.skipped, [])

    def test_a_faction_outside_the_allowed_set_is_skipped_not_selected(self):
        result = self._resolve(
            [{'turn_order': 1, 'faction': self.marquise.slug,
              'turns': [{'turn': 1, 'score': 7}]}],
            factions=Faction.objects.filter(pk=self.eyrie.pk))
        self.assertNotIn('faction', result.seats[0]['fields'])
        self.assertIn('not playable here', result.skipped[0])
        # The rest of the seat still imports.
        self.assertEqual(result.seats[0]['cells'][0]['value'], 7)

    def test_an_unknown_slug_reads_differently_from_a_disallowed_one(self):
        result = self._resolve([{'turn_order': 1, 'faction': 'no-such-faction'}])
        self.assertIn('no faction matching', result.skipped[0])

    def test_a_player_off_the_roster_is_skipped(self):
        result = self._resolve([{'turn_order': 1, 'player': self.player.slug}],
                               players=Profile.objects.none())
        self.assertIn('not available for this game', result.skipped[0])

    # ── Steam id matching ───────────────────────────────────────────────────

    def test_a_steam_id_resolves_the_player(self):
        self.player.steam_id = '76561197960265728'
        self.player.save(update_fields=['steam_id'])
        result = self._resolve(
            [{'turn_order': 1, 'player_steam_id': self.player.steam_id}])
        self.assertEqual(result.seats[0]['fields']['player'], self.player.pk)
        self.assertEqual(result.skipped, [])

    def test_a_verified_steam_id_beats_a_slug_naming_someone_else(self):
        """The Steam id was proven through Steam's OpenID endpoint; the slug is
        just a name the exporter wrote down."""
        other = Profile.objects.create(discord='bsother', display_name='Other')
        self.player.steam_id = '76561197960265728'
        self.player.save(update_fields=['steam_id'])
        result = self._resolve([{'turn_order': 1,
                                 'player_steam_id': self.player.steam_id,
                                 'player': other.slug}])
        self.assertEqual(result.seats[0]['fields']['player'], self.player.pk)

    def test_an_unknown_steam_id_falls_back_to_the_slug(self):
        result = self._resolve([{'turn_order': 1,
                                 'player_steam_id': '76561190000000000',
                                 'player': self.player.slug}])
        self.assertEqual(result.seats[0]['fields']['player'], self.player.pk)

    def test_a_high_range_steam_id_is_matched(self):
        """Regression: a "7656119" prefix match would reject real accounts."""
        self.player.steam_id = '76561200107749376'
        self.player.save(update_fields=['steam_id'])
        result = self._resolve(
            [{'turn_order': 1, 'player_steam_id': self.player.steam_id}])
        self.assertEqual(result.seats[0]['fields']['player'], self.player.pk)

    def test_a_steam_id_outside_the_roster_does_not_resolve(self):
        self.player.steam_id = '76561197960265728'
        self.player.save(update_fields=['steam_id'])
        result = self._resolve(
            [{'turn_order': 1, 'player_steam_id': self.player.steam_id}],
            players=Profile.objects.none())
        # A seat that resolved nothing yields no seat entry at all, so the skip
        # message is the whole signal -- and it must say what actually failed.
        self.assertIn('Steam account', result.skipped[0])
        self.assertFalse(any('player' in s['fields'] for s in result.seats))

    def test_the_old_format_still_resolves_exactly_as_before(self):
        """No player_steam_id anywhere -- the regression guard for every export
        written before the exporter learned to emit one."""
        result = self._resolve([{'turn_order': 1, 'faction': self.marquise.slug,
                                 'player': self.player.slug}])
        self.assertEqual(result.seats[0]['fields']['player'], self.player.pk)
        self.assertEqual(result.seats[0]['fields']['faction'], self.marquise.pk)
        self.assertEqual(result.skipped, [])

    def test_tournament_score_above_zero_marks_a_sub_30_win(self):
        # Without this a dominance/coalition/timed win would import with no
        # winner: the form only auto-checks Win at 30+.
        result = self._resolve([{'turn_order': 1, 'faction': self.marquise.slug,
                                 'tournament_score': 1,
                                 'turns': [{'turn': 1, 'score': 11}]}])
        self.assertIs(result.seats[0]['fields']['win'], True)

    def test_a_coalition_half_point_still_counts_as_a_win(self):
        result = self._resolve([{'turn_order': 1, 'tournament_score': 0.5}])
        self.assertIs(result.seats[0]['fields']['win'], True)

    def test_the_vagabond_can_take_a_coalition(self):
        """EffortCreateForm.clean nests its Chameleander check inside the "not
        Vagabond" branch, so BOTH factions keep coalition_with. Gating on
        Chameleander alone silently dropped every Vagabond coalition."""
        result = self._resolve([{'turn_order': 1, 'faction': self.vagabond_faction.slug,
                                 'vagabond': self.ranger.slug,
                                 'coalition': self.marquise.slug}])
        self.assertEqual(result.seats[0]['fields']['coalition_with'], self.marquise.pk)
        self.assertEqual(result.skipped, [])

    def test_the_chameleander_can_take_a_coalition(self):
        chameleander = Faction.objects.create(title="Chameleander", type="M", reach=6,
                                              animal="lizard", designer=self.designer)
        result = self._resolve([{'turn_order': 1, 'faction': chameleander.slug,
                                 'coalition': self.marquise.slug}])
        self.assertEqual(result.seats[0]['fields']['coalition_with'], self.marquise.pk)
        self.assertEqual(result.skipped, [])

    def test_any_other_faction_still_cannot_take_a_coalition(self):
        result = self._resolve([{'turn_order': 1, 'faction': self.eyrie.slug,
                                 'coalition': self.marquise.slug}])
        self.assertNotIn('coalition_with', result.seats[0]['fields'])
        self.assertIn('only applies to', result.skipped[0])

    def test_a_zero_tournament_score_is_a_loss(self):
        result = self._resolve([{'turn_order': 1, 'tournament_score': 0}])
        self.assertIs(result.seats[0]['fields']['win'], False)

    def test_brazen_demagogue_needs_a_dominance(self):
        # Nothing else on this seat resolves, so it contributes no row at all --
        # only the reason it was dropped.
        result = self._resolve([{'turn_order': 1, 'brazen_demagogue': True}])
        self.assertEqual(result.seats, [])
        self.assertIn('needs a dominance', result.skipped[0])

    def test_brazen_without_dominance_leaves_the_rest_of_the_seat_intact(self):
        result = self._resolve([{'turn_order': 1, 'faction': self.marquise.slug,
                                 'brazen_demagogue': True}])
        self.assertNotIn('brazen_demagogue', result.seats[0]['fields'])
        self.assertEqual(result.seats[0]['fields']['faction'], self.marquise.pk)

    def test_brazen_demagogue_survives_an_unset_deck(self):
        # The deck may not be chosen yet. The save path clears an invalid value,
        # so resolving it here loses nothing and keeps the data alive.
        result = self._resolve([{'turn_order': 1, 'dominance': 'Fox',
                                 'brazen_demagogue': True}])
        self.assertIs(result.seats[0]['fields']['brazen_demagogue'], True)

    def test_a_wrong_deck_keeps_brazen_but_warns(self):
        result = self._resolve(
            [{'turn_order': 1, 'dominance': 'Fox', 'brazen_demagogue': True}],
            game_data={'_current_deck_title': 'Base'})
        self.assertIs(result.seats[0]['fields']['brazen_demagogue'], True)
        self.assertTrue(any('will be cleared' in n for n in result.notes))

    def test_dependent_fields_follow_their_faction(self):
        # A vagabond only applies to the Vagabond faction, mirroring
        # EffortCreateForm.clean, so the importer can't build a rejected state.
        result = self._resolve([{'turn_order': 1, 'faction': self.marquise.slug,
                                 'vagabond': self.ranger.slug}])
        self.assertNotIn('vagabond', result.seats[0]['fields'])
        self.assertIn('Vagabond faction', result.skipped[0])

        ok = self._resolve([{'turn_order': 1, 'faction': self.vagabond_faction.slug,
                             'vagabond': self.ranger.slug}])
        self.assertEqual(ok.seats[0]['fields']['vagabond'], self.ranger.pk)

    def test_starting_leader_only_applies_to_the_eyrie(self):
        result = self._resolve([{'turn_order': 1, 'faction': self.eyrie.slug,
                                 'starting_leader': 'Despot'}])
        self.assertEqual(result.seats[0]['fields']['starting_leader'], 'Despot')

        wrong = self._resolve([{'turn_order': 1, 'faction': self.marquise.slug,
                                'starting_leader': 'Despot'}])
        self.assertNotIn('starting_leader', wrong.seats[0]['fields'])

    def test_an_unknown_dominance_is_rejected(self):
        result = self._resolve([{'turn_order': 1, 'faction': self.marquise.slug,
                                 'dominance': 'Platypus'}])
        self.assertNotIn('dominance', result.seats[0]['fields'])
        self.assertIn('unknown dominance', result.skipped[0].lower())

    def test_seats_past_the_limit_are_dropped(self):
        result = self._resolve(
            [{'turn_order': 1, 'faction': self.marquise.slug},
             {'turn_order': 5, 'faction': self.marquise.slug}],
            seat_limit=4)
        self.assertEqual([s['form_index'] for s in result.seats], [0])
        self.assertIn('only has 4 seats', result.skipped[0])

    def test_a_locked_row_keeps_its_scorecard(self):
        # A detailed scorecard is server-owned; the file's turns must not touch it.
        result = self._resolve(
            [{'turn_order': 1, 'faction': self.marquise.slug,
              'turns': [{'turn': 1, 'score': 5}]}],
            locked_indices={0})
        self.assertEqual(result.seats[0]['cells'], [])
        self.assertIn('locked', result.skipped[0])

    def test_game_fields_resolve_and_lowercased_timing_maps_back(self):
        result = self._resolve(
            [{'turn_order': 1}],
            allow_game_fields=True,
            game_data={'board_map': self.map.slug, 'deck': self.deck.slug,
                       'title': 'Round 3', 'random_suits': True,
                       'turn_timing': 'live'})
        self.assertEqual(result.game['map'], self.map.pk)
        self.assertEqual(result.game['deck'], self.deck.pk)
        self.assertEqual(result.game['nickname'], 'Round 3')
        self.assertIs(result.game['random_clearing'], True)
        # The API lowercases Game.type on the way out.
        self.assertEqual(result.game['type'], 'Live')

    def test_a_tournament_in_the_file_is_reported_not_applied(self):
        # The round comes from how the form was opened; importing an exported
        # game must never silently reassign it.
        result = self._resolve([{'turn_order': 1}], allow_game_fields=True,
                               game_data={'tournament': [{'round': 'r1'}]})
        self.assertNotIn('round', result.game)
        self.assertTrue(any('round' in n for n in result.notes))


class LFGThreadTurnsDataTests(TestCase):
    """`LFGThread.turns_data` -- storage for a thread's box score, and the
    validation that keeps the record form able to trust it."""

    def test_a_malformed_box_score_is_refused_on_clean(self):
        thread = LFGThread(thread_id="t-bad")
        thread.turns_data = [{'turn_order': 1, 'turns': [{'turn': 0, 'score': 5}]}]
        with self.assertRaises(ValidationError) as caught:
            thread.clean()
        self.assertIn('turns_data', caught.exception.message_dict)

    def test_a_valid_box_score_passes(self):
        thread = LFGThread(thread_id="t-ok")
        thread.turns_data = [{'turn_order': 1, 'turns': [{'turn': 1, 'score': 5}]}]
        thread.clean()   # must not raise

    def test_the_field_defaults_to_empty(self):
        thread = LFGThread.objects.create(thread_id="t-empty")
        self.assertEqual(thread.turns_data, [])
        thread.clean()


class BoxScoreUploadApiTests(TestCase):
    """The Tabletop Simulator upload endpoint.

    A TTS object cannot keep a secret, so it ships with no credential: a player
    already authorized for the thread mints a one-time token and pastes it in.
    These tests are mostly about what that token CANNOT do.
    """

    # Every participant carries a Steam id: the API path requires one, since the
    # TTS object identifies players by Steam account and a seat without one can't
    # be resolved by Gate 0 either. The batched resolver /boxscore uses now
    # trusts ONLY a verified (or previously-assumed) Steam id -- never the slug
    # -- so Alice and Bob must actually hold these ids for a clean upload to
    # auto-match at all.
    ALICE_STEAM = '76561198000000001'
    BOB_STEAM = '76561198000000002'

    def setUp(self):
        # Never fetch the bot's emoji from the live Discord API: the result is
        # cached process-wide, so whichever test fetched first decided every later
        # summary's rendering. {} = no emoji, which is what these assertions expect.
        _emoji = mock.patch('the_databot.services.discordservice._APP_EMOJI', {})
        _emoji.start()
        self.addCleanup(_emoji.stop)
        self.alice = Profile.objects.create(discord='ttsalice', discord_id='801',
                                            display_name='Alice',
                                            steam_id=self.ALICE_STEAM)
        self.bob = Profile.objects.create(discord='ttsbob', discord_id='802',
                                          display_name='Bob',
                                          steam_id=self.BOB_STEAM)
        self.thread = LFGThread.objects.create(thread_id='tts-thread-1')
        self.thread.players.set([self.alice, self.bob])

    def _doc(self, **kw):
        return {'participants': [
            {'turn_order': 1, 'player': self.alice.slug,
             'player_steam_id': self.ALICE_STEAM,
             'turns': [{'turn': 1, 'score': 3}]},
            {'turn_order': 2, 'player': self.bob.slug,
             'player_steam_id': self.BOB_STEAM,
             'turns': [{'turn': 1, 'score': 5}]},
        ], **kw}

    def _post(self, doc, token_raw, raw_body=None):
        body = raw_body if raw_body is not None else json.dumps(doc)
        with mock.patch('the_databot.discord_interactions.post_boxscore_result_task.delay'), \
                mock.patch('the_databot.discord_interactions.post_boxscore_prompt_task.delay') as prompt, \
                mock.patch('the_databot.discord_interactions.record_lfg_components_task.delay'):
            response = self.client.post(
                reverse('api-boxscore-upload'), data=body,
                content_type='application/json',
                HTTP_AUTHORIZATION=f'Game-Token {token_raw}')
        return response, prompt

    def _token(self):
        return BoxScoreUploadToken.issue(self.thread, self.alice)

    # ── the happy path ──

    def test_a_clean_upload_applies_without_prompting(self):
        _t, raw = self._token()
        response, prompt = self._post(self._doc(), raw)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'applied')
        self.thread.refresh_from_db()
        self.assertTrue(self.thread.turns_data)
        self.assertFalse(prompt.called)

    # ── the issuer is notified ──

    def _post_capturing_message(self, doc, token_raw):
        """The clean-apply post, with its kwargs. Patched at the task boundary so
        the retry wrapper stays in the picture -- calling the service function
        directly from the request path would lose both the retry and the
        off-request-path posting."""
        with mock.patch('the_databot.discord_interactions.post_boxscore_result_task.delay') as post, \
                mock.patch('the_databot.discord_interactions.post_boxscore_prompt_task.delay'), \
                mock.patch('the_databot.discord_interactions.record_lfg_components_task.delay'):
            self.client.post(
                reverse('api-boxscore-upload'), data=json.dumps(doc),
                content_type='application/json',
                HTTP_AUTHORIZATION=f'Game-Token {token_raw}')
        return post

    def test_a_clean_upload_pings_the_issuer(self):
        """Someone sitting in TTS gets no signal otherwise -- the only ping used
        to be the sweep's reminder, up to an hour later."""
        _t, raw = self._token()
        post = self._post_capturing_message(self._doc(), raw)

        content = post.call_args.args[2]
        self.assertIn(f'<@{self.alice.discord_id}>', content)
        self.assertIn('your box score was saved', content)
        # BOTH halves are required: allowed_mentions is a filter over what the
        # content already says, not a trigger. A <@id> with no allowed_mentions
        # renders as a mention and notifies nobody.
        self.assertEqual(post.call_args.kwargs['allowed_mentions'],
                         {'users': [self.alice.discord_id]})

    def test_the_gated_prompt_pings_only_the_issuer(self):
        """An explicit id list, not parse: ["users"]: a box score's labels are
        arbitrary text from the file, so a broad parse would let an uploaded
        name ping the channel."""
        stranger = Profile.objects.create(discord='ttsgated', discord_id='804',
                                          steam_id='76561198000000804')
        _t, raw = self._token()
        doc = {'participants': [
            {'turn_order': 1, 'player': stranger.slug,
             'player_steam_id': stranger.steam_id,
             'turns': [{'turn': 1, 'score': 3}]}]}
        _response, prompt = self._post(doc, raw)

        self.assertTrue(prompt.called)
        body = prompt.call_args.args[1]
        self.assertIn(f'<@{self.alice.discord_id}>', body['content'])
        self.assertEqual(body['allowed_mentions'],
                         {'users': [self.alice.discord_id]})

    def test_an_issuer_with_no_discord_id_still_names_its_source(self):
        """issued_by is SET_NULL and discord_id is nullable AND blankable. The
        mention is an improvement, never a requirement -- and "" must not become
        a literal <@>, which Discord rejects as a 400.

        The heading names the source either way, which is why the greeting is
        simply absent here rather than replaced by a sourceless stand-in."""
        ghost = Profile.objects.create(discord='ghost', discord_id='')
        _token, raw = BoxScoreUploadToken.issue(self.thread, ghost)
        post = self._post_capturing_message(self._doc(), raw)

        content = post.call_args.args[2]
        self.assertNotIn('<@', content)
        self.assertTrue(content.startswith('### Tabletop Simulator Box Score'),
                        content)
        self.assertIsNone(post.call_args.kwargs['allowed_mentions'])

    def test_the_response_carries_a_printable_message_and_no_link(self):
        """The object at the table gets a confirmation, not a record link.

        Whoever is holding it usually isn't the one who records -- and for a
        match game the link it used to carry was the wrong shape anyway. The
        link lives in the Discord thread, where everyone who can act on it is."""
        _t, raw = self._token()
        body = self._post(self._doc(), raw)[0].json()
        self.assertTrue(body['message'])
        self.assertNotIn('record_url', body)
        self.assertNotIn('http', body['message'])

    def test_a_dashed_lowercase_token_is_accepted(self):
        """Humans retype these; normalize() folds case and strips separators."""
        _t, raw = self._token()
        typed = BoxScoreUploadToken.group(raw).lower()
        self.assertEqual(self._post(self._doc(), typed)[0].status_code, 200)

    # ── what the token cannot do ──

    def test_a_token_works_exactly_once(self):
        _t, raw = self._token()
        self._post(self._doc(), raw)
        replay = self._post(self._doc(), raw)[0]
        self.assertEqual(replay.status_code, 401)
        self.assertEqual(replay.json()['error'], 'token_used')

    def test_an_expired_token_is_refused(self):
        from datetime import timedelta as td
        from django.utils import timezone as dj_timezone
        token, raw = self._token()
        BoxScoreUploadToken.objects.filter(pk=token.pk).update(
            expires_at=dj_timezone.now() - td(minutes=1))
        response = self._post(self._doc(), raw)[0]
        self.assertEqual(response.json()['error'], 'token_expired')

    def test_a_malformed_upload_still_burns_the_token(self):
        """No token survives a bad paste any more.

        There used to be a reusable `test_mode` token that was deliberately NOT
        burned here, so one malformed upload wouldn't retire a 30-day admin
        credential. That exemption is gone, so the rule is now unconditional --
        which is the invariant worth pinning, since nothing else asserts the
        CANCELLED transition on this path.
        """
        token, raw = self._token()
        response = self._post({'participants': 'not a list'}, raw)[0]
        self.assertEqual(response.status_code, 400)
        token.refresh_from_db()
        self.assertEqual(token.status, BoxScoreUploadToken.Status.CANCELLED)
        self.assertIsNone(token.payload)

    def test_an_unknown_token_and_a_wrong_thread_are_indistinguishable(self):
        """Otherwise the endpoint is an oracle for which threads and tokens
        exist. Used/expired ARE distinguished -- those are states of a token the
        holder legitimately had."""
        other = LFGThread.objects.create(thread_id='tts-thread-2')
        _t, other_raw = BoxScoreUploadToken.issue(other, self.alice)
        unknown = self._post(self._doc(), 'AAAABBBBCCCC')[0]
        self.assertEqual(unknown.json()['error'], 'invalid_token')
        # A token for another thread resolves, but stages onto ITS thread -- it
        # can never write to this one.
        self._post(self._doc(), other_raw)
        self.thread.refresh_from_db()
        self.assertFalse(self.thread.turns_data)

    def test_a_missing_header_is_refused(self):
        response = self.client.post(
            reverse('api-boxscore-upload'), data=json.dumps(self._doc()),
            content_type='application/json')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'invalid_token')

    def test_an_already_recorded_game_is_refused(self):
        game = Game.objects.create()
        self.thread.game = game
        self.thread.save(update_fields=['game'])
        _t, raw = self._token()
        response = self._post(self._doc(), raw)[0]
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'already_recorded')

    # ── malformed input fails synchronously, so TTS can report it ──

    def test_invalid_json_is_reported_to_the_client(self):
        _t, raw = self._token()
        response = self._post(None, raw, raw_body='not json at all')[0]
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_box_score')
        self.assertTrue(response.json()['message'])

    def test_a_file_with_no_participants_is_reported(self):
        _t, raw = self._token()
        response = self._post({'participants': []}, raw)[0]
        self.assertEqual(response.status_code, 400)

    def test_an_absurd_participant_count_is_refused(self):
        _t, raw = self._token()
        doc = {'participants': [{'turn_order': i + 1} for i in range(40)]}
        response = self._post(doc, raw)[0]
        self.assertEqual(response.status_code, 400)

    def test_an_oversize_body_is_refused_before_parsing(self):
        _t, raw = self._token()
        response = self._post(None, raw, raw_body='x' * (300 * 1024))[0]
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()['error'], 'too_large')

    # ── turn_order drives the seating ──

    def test_seats_follow_turn_order_not_array_order(self):
        """The bug this fixes: seats were numbered by array position while
        turns_data was keyed by turn_order, so the two disagreed silently."""
        token, raw = self._token()
        doc = {'participants': [
            {'turn_order': 2, 'player': self.alice.slug,
             'player_steam_id': self.ALICE_STEAM,
             'turns': [{'turn': 1, 'score': 3}]},
            {'turn_order': 1, 'player': self.bob.slug,
             'player_steam_id': self.BOB_STEAM,
             'turns': [{'turn': 1, 'score': 5}]},
        ]}
        self._post(doc, raw)
        self.thread.refresh_from_db()
        seated = [(s.seat_number, s.profile_id)
                  for s in self.thread.seats.order_by('seat_number')]
        # Bob said seat 1 despite being second in the array.
        self.assertEqual(seated, [(1, self.bob.pk), (2, self.alice.pk)])

    def test_a_seat_number_gap_is_refused_before_anything_is_written(self):
        token, raw = self._token()
        doc = {'participants': [
            {'turn_order': 1, 'player': self.alice.slug,
             'player_steam_id': self.ALICE_STEAM,
             'turns': [{'turn': 1, 'score': 3}]},
            {'turn_order': 3, 'player': self.bob.slug,
             'player_steam_id': self.BOB_STEAM,
             'turns': [{'turn': 1, 'score': 5}]},
        ]}
        response, _ = self._post(doc, raw)
        self.assertEqual(response.status_code, 400)
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.seats.count(), 0)
        self.assertFalse(self.thread.turns_data)

    # ── Steam ids: required HERE, not in the shared parser ──

    def test_a_seat_without_a_steam_id_is_refused(self):
        token, raw = self._token()
        doc = self._doc()
        del doc['participants'][1]['player_steam_id']
        response, _ = self._post(doc, raw)
        self.assertEqual(response.status_code, 400)
        # `error` is the machine code; `message` is what TTS prints at the table.
        self.assertEqual(response.json()['error'], 'invalid_box_score')
        self.assertIn('Steam ID', response.json()['message'])

    def test_a_malformed_steam_id_is_refused(self):
        token, raw = self._token()
        doc = self._doc()
        doc['participants'][0]['player_steam_id'] = '123'
        response, _ = self._post(doc, raw)
        self.assertEqual(response.status_code, 400)

    def test_the_same_file_still_parses_for_the_other_entry_points(self):
        """The requirement is TTS-only. The site's own game export carries slugs
        and no Steam ids, and the record-form import modal reads that export, so
        the shared parser must keep accepting it."""
        doc = self._doc()
        for participant in doc['participants']:
            del participant['player_steam_id']
        payload = parse_box_score_json(json.dumps(doc))
        self.assertEqual(len(payload['participants']), 2)

    # ── correcting a mistaken upload ──

    def test_a_second_upload_replaces_the_seating_entirely(self):
        """A file with one player too many can be undone by uploading the right
        one: the reseat deletes every prior seat rather than merging, so the
        stray seat goes. This is what makes keeping an over-sized file safe."""
        stranger = Profile.objects.create(discord='ttsextra', discord_id='804',
                                          steam_id='76561198000000003')
        self.thread.players.add(stranger)
        _token, raw = self._token()
        big = {'participants': [
            {'turn_order': 1, 'player': self.alice.slug,
             'player_steam_id': self.ALICE_STEAM,
             'turns': [{'turn': 1, 'score': 3}]},
            {'turn_order': 2, 'player': self.bob.slug,
             'player_steam_id': self.BOB_STEAM,
             'turns': [{'turn': 1, 'score': 5}]},
            {'turn_order': 3, 'player': stranger.slug,
             'player_steam_id': stranger.steam_id,
             'turns': [{'turn': 1, 'score': 7}]},
        ]}
        self._post(big, raw)
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.seats.count(), 3)

        # The corrected file disagrees with what is now seated, so it is PARKED
        # for confirmation rather than applied silently -- a seat count changing
        # under you is exactly what Gate 2 exists to show.
        token2, raw2 = self._token()
        response, prompt = self._post(self._doc(), raw2)
        self.assertEqual(response.json()['status'], 'pending_confirmation')
        prompt.assert_called_once()
        token2.refresh_from_db()
        self.assertEqual(len(token2.payload['seats']), 2)

        # Confirming applies it, and the reseat clears the stray third seat
        # rather than merging into it.
        from the_databot.discord_interactions import _boxscore_apply
        _boxscore_apply(self.thread, token2.payload, self.thread.thread_id)
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.seats.count(), 2)
        self.assertEqual(len(self.thread.turns_data), 2)
        self.assertNotIn(stranger.pk,
                         [s.profile_id for s in self.thread.seats.all()])

    # ── the completion summary ──

    def test_the_summary_names_factions_and_scores_per_seat(self):
        """It used to be a bare "1. Name  2. Name", which told you LESS than the
        confirm prompt you had just approved. Same renderer both sides now."""
        token, raw = self._token()
        doc = self._doc()
        doc['participants'][0]['faction'] = 'marquise-de-cat'
        with mock.patch(
                'the_databot.discord_interactions.post_boxscore_result_task.delay'
        ) as posted, \
                mock.patch('the_databot.discord_interactions.post_boxscore_prompt_task.delay'), \
                mock.patch('the_databot.discord_interactions.record_lfg_components_task.delay'):
            self.client.post(
                reverse('api-boxscore-upload'), data=json.dumps(doc),
                content_type='application/json',
                HTTP_AUTHORIZATION=f'Game-Token {raw}')
        summary = posted.call_args[0][2] if posted.call_args else ''
        # No "Seating:" label any more: the summary's own heading titles the list,
        # so a second title under it was noise. The seat lines are the assertion.
        self.assertNotIn('Seating:', summary)
        self.assertIn('1. Alice', summary)
        # The faction TITLE when the asset exists, else the slug -- this test DB
        # has no Faction rows, so the slug is the correct fallback here. Either
        # way the seat now carries its faction, which the old summary dropped.
        self.assertIn('marquise-de-cat', summary)
        # Final score from the last turn cell, keyed by turn_order.
        self.assertIn('(3)', summary)
        self.assertIn('2. Bob', summary)
        self.assertIn('(5)', summary)

    def test_the_summary_scores_follow_turn_order_not_array_order(self):
        """The score keys are turn_order; the rendered seat numbers are 1..N by
        position. Those agree only because participants are sorted first -- if
        that ever stops, every score lands on the wrong player."""
        _token, raw = self._token()
        doc = {'participants': [
            {'turn_order': 2, 'player': self.bob.slug,
             'player_steam_id': self.BOB_STEAM,
             'turns': [{'turn': 1, 'score': 9}]},
            {'turn_order': 1, 'player': self.alice.slug,
             'player_steam_id': self.ALICE_STEAM,
             'turns': [{'turn': 1, 'score': 4}]},
        ]}
        with mock.patch(
                'the_databot.discord_interactions.post_boxscore_result_task.delay'
        ) as posted, \
                mock.patch('the_databot.discord_interactions.post_boxscore_prompt_task.delay'), \
                mock.patch('the_databot.discord_interactions.record_lfg_components_task.delay'):
            self.client.post(
                reverse('api-boxscore-upload'), data=json.dumps(doc),
                content_type='application/json',
                HTTP_AUTHORIZATION=f'Game-Token {raw}')
        summary = posted.call_args[0][2] if posted.call_args else ''
        self.assertIn('1. Alice (4)', summary)
        self.assertIn('2. Bob (9)', summary)

    # ── a mismatch continues in Discord ──

    def test_a_mismatch_parks_the_payload_and_prompts_in_the_thread(self):
        """A seat that resolves to a real profile who is NOT in this game is a
        roster mismatch -- worth confirming, unlike a seat that names nobody at
        all."""
        stranger = Profile.objects.create(discord='ttsstranger', discord_id='803',
                                          steam_id='76561198000000803')
        token, raw = self._token()
        doc = {'participants': [
            {'turn_order': 1, 'player': stranger.slug,
             'player_steam_id': stranger.steam_id,
             'turns': [{'turn': 1, 'score': 3}]}]}
        response, prompt = self._post(doc, raw)

        self.assertEqual(response.json()['status'], 'pending_confirmation')
        self.thread.refresh_from_db()
        self.assertFalse(self.thread.turns_data)   # nothing written yet
        self.assertTrue(prompt.called)

        token.refresh_from_db()
        self.assertEqual(token.status, BoxScoreUploadToken.Status.PENDING)
        self.assertTrue(token.payload)
        self.assertTrue(token.prompt_expires_at)

    def test_the_response_never_names_players(self):
        """import_box_score warns that a careless response leaks a roster; the
        same applies here, so details live in the thread instead."""
        stranger = Profile.objects.create(discord='ttssecret', discord_id='804',
                                          display_name='Secret Person')
        _t, raw = self._token()
        doc = {'participants': [
            {'turn_order': 1, 'player': stranger.slug,
             'turns': [{'turn': 1, 'score': 3}]}]}
        body = json.dumps(self._post(doc, raw)[0].json())
        self.assertNotIn('Secret Person', body)
        self.assertNotIn(stranger.slug, body)
        self.assertNotIn('Alice', body)

    def test_a_hostile_label_is_bounded_before_it_is_stored(self):
        """The label is RENDERED into a Discord message and the file is supplied
        by an unauthenticated client -- unbounded, it could blow past Discord's
        2000-char content limit or smuggle markdown into the comparison."""
        token, raw = self._token()
        doc = {'participants': [
            {'turn_order': 1, 'player': 'x' * 5000 + '@everyone `**',
             'player_steam_id': '76561198000000805',
             'turns': [{'turn': 1, 'score': 3}]}]}
        self._post(doc, raw)
        token.refresh_from_db()
        label = token.payload['seats'][0]['label']
        self.assertLessEqual(len(label), 32)
        for char in '`*@':
            self.assertNotIn(char, label)

    def test_the_raw_identifiers_are_kept_for_a_retry(self):
        """Try Again re-resolves from these after someone links their account."""
        token, raw = self._token()
        doc = {'participants': [
            {'turn_order': 1, 'player': 'nobody-here',
             'player_steam_id': '76561197960265728',
             'turns': [{'turn': 1, 'score': 3}]}]}
        self._post(doc, raw)
        token.refresh_from_db()
        seat = token.payload['seats'][0]
        self.assertEqual(seat['player_slug'], 'nobody-here')
        self.assertEqual(seat['player_steam_id'], '76561197960265728')

    def test_a_match_threads_roster_is_never_touched(self):
        """A series thread's roster lives in the bracket, not thread.players --
        so an upload must not touch it. Driven through _boxscore_apply directly:
        standing up a Round/Stage/Series here would test that wiring instead of
        this rule."""
        from the_databot import discord_interactions as di
        stranger = Profile.objects.create(discord='ttsoutsider', discord_id='805')
        before = set(self.thread.players.values_list('pk', flat=True))
        pending = {
            'entries': [], 'items': [], 'notes': [], 'component_titles': [],
            'filename': 'tts', 'thread_pk': self.thread.pk,
            'seats': [{'profile_pk': stranger.pk, 'label': 'Outsider',
                       'faction_slug': None, 'vagabond_slug': None,
                       'captain_slugs': [], 'discarded_slug': None}],
        }
        self.thread.series_id = 1     # truthy: the branch only checks series_id
        with mock.patch.object(di, '_boxscore_reseat', return_value=[]):
            di._boxscore_apply(self.thread, pending, self.thread.thread_id)
        self.assertEqual(set(self.thread.players.values_list('pk', flat=True)),
                         before)

    # ── the tracked success message ──

    def _post_running_result_task(self, doc, token_raw, post_full_return_value):
        """As _post, but runs post_boxscore_result_task's real body inline (its
        own .delay is normally mocked to a no-op) so the message-id/body
        tracking it does actually lands, the same way run_capture=True does
        for record_lfg_components_task elsewhere."""
        from the_databot import tasks
        from the_databot.discord_interactions import post_boxscore_result_task
        with mock.patch(
                'the_databot.services.discordservice.post_channel_message_full',
                return_value=post_full_return_value) as post_full, \
                mock.patch.object(
                    post_boxscore_result_task, 'delay',
                    side_effect=lambda *a, **k: tasks.post_boxscore_result_task(*a, **k)), \
                mock.patch('the_databot.discord_interactions.post_boxscore_prompt_task.delay'), \
                mock.patch('the_databot.discord_interactions.record_lfg_components_task.delay'):
            self.client.post(
                reverse('api-boxscore-upload'), data=json.dumps(doc),
                content_type='application/json',
                HTTP_AUTHORIZATION=f'Game-Token {token_raw}')
        return post_full

    def test_a_clean_upload_tracks_the_posted_message_and_record_link(self):
        """The message id/body must be recorded on the thread so a later
        manage_game recording -- or a re-upload -- can rewrite this message."""
        from the_databot.services.discordservice import THREAD_OK
        _t, raw = self._token()
        post_full = self._post_running_result_task(
            self._doc(), raw, (THREAD_OK, '999888777'))
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.boxscore_message_id, '999888777')
        content = post_full.call_args.kwargs['content']
        self.assertIn('Review and record the game', content)
        # The tracked body has the record line stripped; the POSTED content does not.
        self.assertNotIn('Review and record the game', self.thread.boxscore_message_body)

    def test_a_reupload_retires_the_previous_boxscore_message(self):
        """Two clean uploads to the same thread must not both leave a live
        "record the game" link behind -- the first message gets its link
        stripped once the second becomes the thread's current one."""
        from the_databot.services.discordservice import THREAD_OK
        from the_databot import tasks
        _t1, raw1 = self._token()
        self._post_running_result_task(self._doc(), raw1, (THREAD_OK, '111'))
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.boxscore_message_id, '111')
        first_body = self.thread.boxscore_message_body

        _t2, raw2 = self._token()
        with mock.patch.object(
                tasks.edit_channel_message_task, 'delay') as edit:
            self._post_running_result_task(self._doc(), raw2, (THREAD_OK, '222'))
        self.thread.refresh_from_db()

        self.assertEqual(self.thread.boxscore_message_id, '222')
        edit.assert_called_once_with(self.thread.thread_id, '111', first_body)


class BoxScoreMatchRosterGateTests(TestCase):
    """A match roster mismatch continues in DISCORD, never as an API error.

    A match thread's roster is a closed set -- only an admin editing the match
    on the site can change it -- so the upload can't be confirmed past, and
    can't be fixed at the table either. It used to raise straight out to the
    TTS client as a 400 invalid_box_score: the token died, nothing was posted,
    and the one person who could act (an admin, in Discord) never heard about
    it. Now it posts Gate 3 -- the box score plus who's wrong, with Try Again
    and Cancel.
    """

    ALICE_STEAM = '76561198000000301'
    BOB_STEAM = '76561198000000302'

    def setUp(self):
        self.alice = Profile.objects.create(discord='gatealice', discord_id='951',
                                            display_name='Alice',
                                            steam_id=self.ALICE_STEAM)
        self.bob = Profile.objects.create(discord='gatebob', discord_id='952',
                                          display_name='Bob',
                                          steam_id=self.BOB_STEAM)
        # A REAL series: the button handler re-reads the thread from the
        # database, so a series_id set only on the instance would read back as
        # None there and take the plain-LFG branch instead of this gate.
        tournament = Tournament.objects.create(name='Gate Tournament',
                                               is_active=True)
        stage = Stage.objects.create(tournament=tournament, name='Stage 1',
                                     order=1, is_active=True)
        round_ = Round.objects.create(stage=stage, round_number=1, is_active=True)
        self.series = MatchSeries.objects.create(round=round_)
        self.thread = LFGThread.objects.create(thread_id='tts-match-thread',
                                               series=self.series)
        self.thread.players.set([self.alice, self.bob])

    # The Gate 3 tests below upload against a match of Alice ALONE: with no
    # match player left unseated, an outsider seat has nobody it could be, so the
    # seat prompt (which asks who played on the outsider's account) has nothing
    # to offer and Gate 3's "an admin must fix the roster" is the right answer.

    def _seat(self, turn_order, profile, steam_id):
        return {'turn_order': turn_order, 'player': profile.slug,
                'player_steam_id': steam_id, 'turns': [{'turn': 1, 'score': 3}]}

    def _upload(self, participants, roster=None):
        """boxscore_upload_from_api against a MATCH thread, with the prompt task
        captured.

        _thread_roster is patched because a real match roster lives behind a
        PlayerGroup/MatchSeat this fixture doesn't build -- standing one up
        would test that wiring instead of this gate."""
        from the_databot import discord_interactions as di
        roster = self.thread.players.all() if roster is None else roster
        token, _raw = BoxScoreUploadToken.issue(self.thread, self.alice)
        raw_body = json.dumps({'participants': participants}).encode()
        with mock.patch('the_databot.discord_interactions.post_boxscore_result_task.delay'), \
                mock.patch('the_databot.discord_interactions.post_boxscore_prompt_task.delay') as prompt, \
                mock.patch('the_databot.discord_interactions.record_lfg_components_task.delay'), \
                mock.patch.object(di, '_thread_roster',
                                  return_value=(list(roster), None)):
            result = di.boxscore_upload_from_api(self.thread, raw_body, token)
        return result, prompt, token

    def test_an_intruder_prompts_in_the_thread_instead_of_raising(self):
        """THE reported bug: a seat naming somebody outside the match answered
        the TTS object with an error and posted nothing anyone could act on."""
        stranger = Profile.objects.create(discord='gatestranger', discord_id='953',
                                          steam_id='76561198000000399')
        result, prompt, _token = self._upload([
            self._seat(1, self.alice, self.ALICE_STEAM),
            self._seat(2, stranger, stranger.steam_id),
        ], roster=[self.alice])
        self.assertEqual(result['status'], 'pending_confirmation')
        self.assertTrue(prompt.called)

    def test_the_prompt_names_who_and_says_an_admin_must_fix_it(self):
        """The summary is the point: a bare "couldn't save" would drop exactly
        the part the reader can act on."""
        stranger = Profile.objects.create(discord='gatestranger2', discord_id='954',
                                          display_name='Stranger',
                                          steam_id='76561198000000398')
        _result, prompt, _token = self._upload([
            self._seat(1, self.alice, self.ALICE_STEAM),
            self._seat(2, stranger, stranger.steam_id),
        ], roster=[self.alice])
        content = prompt.call_args.args[1]['content']
        self.assertIn('Stranger', content)
        self.assertIn('not in this match', content)
        # The box score itself is summarised, not just the complaint.
        self.assertIn('From this box score', content)

    def test_the_client_is_told_to_look_in_discord_not_to_confirm(self):
        """The TTS object reads this at the table. Telling it to "confirm or
        cancel" would point at buttons this gate doesn't have -- and the person
        holding it usually isn't the admin who can fix the roster anyway."""
        stranger = Profile.objects.create(discord='gatemsg', discord_id='961',
                                          steam_id='76561198000000391')
        result, _prompt, _token = self._upload([
            self._seat(1, self.alice, self.ALICE_STEAM),
            self._seat(2, stranger, stranger.steam_id),
        ], roster=[self.alice])
        self.assertIn('admin', result['message'])
        self.assertNotIn('confirm', result['message'].lower())
        # Still no names in the response -- those live in the thread.
        self.assertNotIn('Alice', result['message'])

    def test_the_prompt_offers_try_again_and_cancel(self):
        """Not Confirm/Cancel: confirming can't add somebody to a match, so the
        only moves are re-check (after an admin fixes it) or give up."""
        stranger = Profile.objects.create(discord='gatestranger3', discord_id='955',
                                          steam_id='76561198000000397')
        _result, prompt, _token = self._upload([
            self._seat(1, self.alice, self.ALICE_STEAM),
            self._seat(2, stranger, stranger.steam_id),
        ], roster=[self.alice])
        buttons = prompt.call_args.args[1]['components'][0]['components']
        labels = [b['label'] for b in buttons]
        self.assertEqual(labels, ['Try Again', 'Cancel'])
        self.assertTrue(buttons[0]['custom_id'].startswith('boxscore_roster_retry:'))

    def test_the_token_stays_pending_so_try_again_can_find_it(self):
        """The old path CANCELLED the token on its way out, so even after an
        admin fixed the roster there was nothing left to retry."""
        stranger = Profile.objects.create(discord='gatestranger4', discord_id='956',
                                          steam_id='76561198000000396')
        _result, _prompt, token = self._upload([
            self._seat(1, self.alice, self.ALICE_STEAM),
            self._seat(2, stranger, stranger.steam_id),
        ], roster=[self.alice])
        token.refresh_from_db()
        # Not CANCELLED, and the payload is parked where Try Again looks for it.
        # (The ISSUED -> PENDING claim is the VIEW's, which this in-process call
        # skips -- what matters here is that the gate didn't retire the token.)
        self.assertNotEqual(token.status, BoxScoreUploadToken.Status.CANCELLED)
        self.assertTrue(token.payload)
        self.assertTrue(token.prompt_expires_at)

    def test_a_missing_match_player_also_prompts(self):
        """The other half of the balance: the file has no seat for somebody the
        match says played."""
        carol = Profile.objects.create(discord='gatecarol', discord_id='957',
                                       display_name='Carol',
                                       steam_id='76561198000000395')
        self.thread.players.add(carol)
        result, prompt, _token = self._upload([
            self._seat(1, self.alice, self.ALICE_STEAM),
            self._seat(2, self.bob, self.BOB_STEAM),
        ])
        self.assertEqual(result['status'], 'pending_confirmation')
        self.assertIn('Carol', prompt.call_args.args[1]['content'])

    def test_a_clean_match_upload_still_applies(self):
        """The gate must not fire when the file and the match agree."""
        result, prompt, _token = self._upload([
            self._seat(1, self.alice, self.ALICE_STEAM),
            self._seat(2, self.bob, self.BOB_STEAM),
        ])
        self.assertEqual(result['status'], 'applied')
        self.assertFalse(prompt.called)

    def _press_try_again(self, token, roster):
        """Click Try Again on the posted gate.

        PICK_OPEN as the last arg, never a snowflake: the prompt is posted into
        the thread, so an owner-locked id would short-circuit the authorization
        the handler is supposed to do itself.
        """
        from the_databot import discord_interactions as di
        # The VIEW claims ISSUED -> PENDING before the upload runs; this suite
        # calls boxscore_upload_from_api in-process and skips that, and
        # _boxscore_load only finds PENDING tokens.
        BoxScoreUploadToken.objects.filter(pk=token.pk).update(
            status=BoxScoreUploadToken.Status.PENDING)
        payload = {
            'data': {'custom_id': f'boxscore_roster_retry:t:{token.pk}:{di.PICK_OPEN}'},
            'channel_id': self.thread.thread_id,
            'member': {'user': {'id': self.alice.discord_id,
                                'username': 'gatealice'}},
        }
        with mock.patch.object(di.record_lfg_components_task, 'delay', mock.Mock()), \
                mock.patch.object(di, '_thread_roster',
                                  return_value=(list(roster), None)):
            response = di.COMPONENT_HANDLERS['boxscore_roster_retry'](payload)
        return json.loads(response.content)['data']

    def test_try_again_re_renders_the_gate_while_it_still_mismatches(self):
        """Nothing changed on the site yet, so the same gate comes back -- with
        a "last checked" line, which is the only way to tell the click did
        anything at all."""
        stranger = Profile.objects.create(discord='gateretry1', discord_id='959',
                                          display_name='Stranger',
                                          steam_id='76561198000000393')
        _result, _prompt, token = self._upload([
            self._seat(1, self.alice, self.ALICE_STEAM),
            self._seat(2, stranger, stranger.steam_id),
        ], roster=[self.alice])
        token.refresh_from_db()

        data = self._press_try_again(token, [self.alice])

        self.assertIn('Stranger', data['content'])
        self.assertIn('Last checked', data['content'])
        labels = [b['label'] for b in data['components'][0]['components']]
        self.assertEqual(labels, ['Try Again', 'Cancel'])

    def test_try_again_applies_once_an_admin_fixes_the_roster(self):
        """THE point of the button: the admin adds the player on the site, this
        re-checks against the CURRENT roster, and the upload goes through with
        no re-upload and no new token."""
        stranger = Profile.objects.create(discord='gateretry2', discord_id='960',
                                          display_name='Stranger',
                                          steam_id='76561198000000392')
        _result, _prompt, token = self._upload([
            self._seat(1, self.alice, self.ALICE_STEAM),
            self._seat(2, stranger, stranger.steam_id),
        ], roster=[self.alice])
        token.refresh_from_db()

        # What an admin editing the match on the site amounts to here.
        fixed = [self.alice, stranger]
        data = self._press_try_again(token, fixed)

        self.assertNotIn('not in this match', data['content'])
        self.assertEqual(data.get('components'), [])
        self.thread.refresh_from_db()
        self.assertTrue(self.thread.turns_data)

    def test_a_plain_lfg_thread_keeps_its_confirm_prompt(self):
        """Gate 3 is for CLOSED rosters. A plain LFG thread adds whoever the
        file names, so an off-roster seat there is still Gate 2's Confirm."""
        from the_databot import discord_interactions as di
        stranger = Profile.objects.create(discord='gateopen', discord_id='958',
                                          steam_id='76561198000000394')
        open_thread = LFGThread.objects.create(thread_id='tts-open-thread')
        open_thread.players.set([self.alice, self.bob])
        token, _raw = BoxScoreUploadToken.issue(open_thread, self.alice)
        raw_body = json.dumps({'participants': [
            self._seat(1, stranger, stranger.steam_id)]}).encode()
        with mock.patch('the_databot.discord_interactions.post_boxscore_result_task.delay'), \
                mock.patch('the_databot.discord_interactions.post_boxscore_prompt_task.delay') as prompt, \
                mock.patch('the_databot.discord_interactions.record_lfg_components_task.delay'):
            di.boxscore_upload_from_api(open_thread, raw_body, token)
        labels = [b['label'] for b
                  in prompt.call_args.args[1]['components'][0]['components']]
        self.assertEqual(labels, ['Confirm', 'Cancel'])


class BoxScoreSeatAssignTests(TestCase):
    """The seat prompt, from a Tabletop Simulator upload: who actually played a
    seat the Steam ids can't settle -- someone playing on an outsider's account
    in a match, or two seats on one account.

    The answer is for ONE upload. Nothing here may write a steam_id or an
    assumed_steam_id; the account a seat was played on is shown, not learned.
    """

    ALICE_STEAM = '76561198000000601'
    BOB_STEAM = '76561198000000602'
    STRANGER_STEAM = '76561198000000609'

    def setUp(self):
        self.alice = Profile.objects.create(discord='saalice', discord_id='971',
                                            display_name='Alice',
                                            steam_id=self.ALICE_STEAM)
        self.bob = Profile.objects.create(discord='sabob', discord_id='972',
                                          display_name='Bob',
                                          steam_id=self.BOB_STEAM)
        self.stranger = Profile.objects.create(discord='sastranger',
                                               discord_id='979',
                                               display_name='Stranger',
                                               steam_id=self.STRANGER_STEAM)
        tournament = Tournament.objects.create(name='Assign Tournament',
                                               is_active=True)
        stage = Stage.objects.create(tournament=tournament, name='Stage 1',
                                     order=1, is_active=True)
        round_ = Round.objects.create(stage=stage, round_number=1, is_active=True)
        self.series = MatchSeries.objects.create(round=round_)
        self.thread = LFGThread.objects.create(thread_id='tts-assign-thread',
                                               series=self.series)
        # The match: Alice and Bob. _thread_roster is patched to this (see
        # BoxScoreMatchRosterGateTests._upload for why).
        self.roster = [self.alice, self.bob]

    def _seat(self, turn_order, name, steam_id):
        return {'turn_order': turn_order, 'player': name,
                'player_steam_id': steam_id, 'turns': [{'turn': 1, 'score': 3}]}

    def _patches(self):
        from the_databot import discord_interactions as di
        return (mock.patch('the_databot.discord_interactions.post_boxscore_result_task.delay'),
                mock.patch('the_databot.discord_interactions.post_boxscore_prompt_task.delay'),
                mock.patch('the_databot.discord_interactions.record_lfg_components_task.delay'),
                mock.patch.object(di, '_thread_roster',
                                  side_effect=lambda *a, **k: (list(self.roster), None)))

    def _upload(self, participants):
        from the_databot import discord_interactions as di
        token, _raw = BoxScoreUploadToken.issue(self.thread, self.alice)
        raw_body = json.dumps({'participants': participants}).encode()
        result_p, prompt_p, capture_p, roster_p = self._patches()
        with result_p, prompt_p as prompt, capture_p, roster_p:
            result = di.boxscore_upload_from_api(self.thread, raw_body, token)
        # The view claims ISSUED -> PENDING; in-process calls skip it, and the
        # click handlers only find PENDING tokens.
        BoxScoreUploadToken.objects.filter(pk=token.pk).update(
            status=BoxScoreUploadToken.Status.PENDING)
        body = prompt.call_args.args[1] if prompt.called else None
        return result, body, token

    def _click(self, action, token, *args, values=None):
        """Press a button / change a select on the posted (PICK_OPEN) prompt."""
        from the_databot import discord_interactions as di
        custom_id = ':'.join([action, 't', str(token.pk), *map(str, args),
                              di.PICK_OPEN])
        payload = {'data': {'custom_id': custom_id},
                   'channel_id': self.thread.thread_id,
                   'member': {'user': {'id': self.alice.discord_id,
                                       'username': 'saalice'}}}
        if values is not None:
            payload['data']['values'] = [str(v) for v in values]
        result_p, prompt_p, capture_p, roster_p = self._patches()
        with result_p, prompt_p, capture_p, roster_p:
            response = di.COMPONENT_HANDLERS[action](payload)
        return json.loads(response.content)['data']

    def _selects(self, body):
        return [row['components'][0] for row in body.get('components') or []
                if row['components'][0].get('type') == 3]

    def _steam_ids(self, *profiles):
        return [tuple(Profile.objects.filter(pk=p.pk).values_list(
            'steam_id', 'assumed_steam_id').get()) for p in profiles]

    # ── someone played on an outsider's account ─────────────────────────────

    def test_an_outsider_seat_asks_who_played_it(self):
        result, body, _token = self._upload([
            self._seat(1, 'saalice', self.ALICE_STEAM),
            self._seat(2, 'stranger-login', self.STRANGER_STEAM),
        ])
        from the_databot import discord_interactions as di
        self.assertEqual(result['status'], 'pending_confirmation')
        self.assertEqual(result['message'], di.BOXSCORE_ASSIGN_MESSAGE)
        selects = self._selects(body)
        self.assertEqual(len(selects), 1)
        # Leave blank, plus the one match player not already seated. Never
        # Alice (seated) or the outsider (not in the match).
        values = [o['value'] for o in selects[0]['options']]
        self.assertEqual(values, ['0', str(self.bob.pk)])
        self.assertIn("isn't in this match", body['content'])

    def test_picking_the_real_player_applies_for_this_upload_only(self):
        before = self._steam_ids(self.alice, self.bob, self.stranger)
        _result, _body, token = self._upload([
            self._seat(1, 'saalice', self.ALICE_STEAM),
            self._seat(2, 'stranger-login', self.STRANGER_STEAM),
        ])
        self._click('boxscore_as_pick', token, 1, values=[self.bob.pk])
        data = self._click('boxscore_as_ok', token)

        self.assertEqual(data['components'], [])
        seats = list(self.thread.seats.order_by('seat_number')
                     .values_list('profile_id', flat=True))
        self.assertEqual(seats, [self.alice.pk, self.bob.pk])
        self.assertIn("Bob (on Stranger's account)", data['content'])
        # Nobody's identity moved.
        self.assertEqual(self._steam_ids(self.alice, self.bob, self.stranger),
                         before)

    def test_an_untouched_dropdown_saves_as_blank_instead_of_looping(self):
        _result, body, token = self._upload([
            self._seat(1, 'saalice', self.ALICE_STEAM),
            self._seat(2, 'stranger-login', self.STRANGER_STEAM),
        ])
        # What the dropdown shows is what Save does.
        default = [o['value'] for o in self._selects(body)[0]['options']
                   if o['default']]
        self.assertEqual(default, ['0'])

        data = self._click('boxscore_as_ok', token)
        self.assertEqual(data['components'], [])
        seats = list(self.thread.seats.order_by('seat_number')
                     .values_list('profile_id', flat=True))
        self.assertEqual(seats, [self.alice.pk, None])

    def test_a_pick_that_is_no_longer_a_candidate_is_refused(self):
        _result, _body, token = self._upload([
            self._seat(1, 'saalice', self.ALICE_STEAM),
            self._seat(2, 'stranger-login', self.STRANGER_STEAM),
        ])
        # Forged: the outsider isn't in the match, so can't be offered.
        self._click('boxscore_as_pick', token, 1, values=[self.stranger.pk])
        data = self._click('boxscore_as_ok', token)

        self.assertIn("can't take that seat", data['content'])
        self.assertTrue(self._selects(data))
        self.assertFalse(self.thread.seats.exists())

    def test_the_seat_prompt_comes_before_gate_two_on_a_seated_match(self):
        """Gate 2 used to show first, and its Confirm then failed the roster
        check inside apply and cancelled the upload."""
        LFGSeat.objects.create(thread=self.thread, profile=self.alice, seat_number=1)
        LFGSeat.objects.create(thread=self.thread, profile=self.bob, seat_number=2)
        self.thread.seating_set = True
        self.thread.save(update_fields=['seating_set'])

        _result, body, _token = self._upload([
            self._seat(1, 'saalice', self.ALICE_STEAM),
            self._seat(2, 'stranger-login', self.STRANGER_STEAM),
        ])
        self.assertTrue(self._selects(body))
        self.assertNotIn('Confirm', [b.get('label') for row in body['components']
                                     for b in row['components']])

    # ── two seats on one account ────────────────────────────────────────────

    def test_two_seats_on_a_match_players_account_are_both_asked(self):
        """Without the prompt this read "no seat for Bob" -- true, but it hid
        that the file had seated Alice twice."""
        _result, body, token = self._upload([
            self._seat(1, 'saalice', self.ALICE_STEAM),
            self._seat(2, 'saalice', self.ALICE_STEAM),
        ])
        selects = self._selects(body)
        self.assertEqual(len(selects), 2)
        self.assertNotIn('no seat for', body['content'])

        self._click('boxscore_as_pick', token, 0, values=[self.alice.pk])
        self._click('boxscore_as_pick', token, 1, values=[self.bob.pk])
        data = self._click('boxscore_as_ok', token)
        self.assertEqual(data['components'], [])
        seats = list(self.thread.seats.order_by('seat_number')
                     .values_list('profile_id', flat=True))
        self.assertEqual(seats, [self.alice.pk, self.bob.pk])

    def test_claiming_someone_releases_them_from_another_seat(self):
        _result, _body, token = self._upload([
            self._seat(1, 'saalice', self.ALICE_STEAM),
            self._seat(2, 'saalice', self.ALICE_STEAM),
        ])
        self._click('boxscore_as_pick', token, 0, values=[self.bob.pk])
        self._click('boxscore_as_pick', token, 1, values=[self.bob.pk])
        token.refresh_from_db()
        self.assertEqual(token.payload['seat_picks'], {'1': self.bob.pk})

    # ── Try Again re-reads identities, both ways ────────────────────────────

    def test_try_again_moves_a_seat_back_when_a_wrong_assumed_id_is_cleared(self):
        """THE reported case: the outsider only ASSUMED this id (a wrong Gate 0
        answer once). An admin clears it; Try Again must stop naming them and
        go back to asking who the seat is."""
        self.bob.steam_id = None          # free for Gate 0's dropdown
        self.bob.save(update_fields=['steam_id'])
        self.stranger.steam_id = None
        self.stranger.assumed_steam_id = '76561198000000688'
        self.stranger.save(update_fields=['steam_id', 'assumed_steam_id'])

        _result, body, token = self._upload([
            self._seat(1, 'saalice', self.ALICE_STEAM),
            self._seat(2, 'MrDrouf1', '76561198000000688'),
        ])
        self.assertTrue(self._selects(body))           # the seat prompt

        Profile.objects.filter(pk=self.stranger.pk).update(assumed_steam_id=None)
        data = self._click('boxscore_retry', token)

        # Back at Gate 0, about that seat only, under the file's own name.
        self.assertTrue(data['components'][0]['components'][0]['custom_id']
                        .startswith('boxscore_g0_pick:'))
        self.assertIn('MrDrouf1', data['content'])
        self.assertNotIn('Stranger', data['content'])
        options = [o['value'] for o in data['components'][0]['components'][0]['options']]
        self.assertIn(str(self.bob.pk), options)

    def test_try_again_seats_the_player_who_verified_the_id(self):
        """The other way round: the right player links the account (which
        releases the wrong player's assumed copy), and Try Again seats them."""
        self.stranger.steam_id = None
        self.stranger.assumed_steam_id = '76561198000000688'
        self.stranger.save(update_fields=['steam_id', 'assumed_steam_id'])
        _result, _body, token = self._upload([
            self._seat(1, 'saalice', self.ALICE_STEAM),
            self._seat(2, 'MrDrouf1', '76561198000000688'),
        ])

        # What linking does (the_gatehouse steam link view).
        Profile.objects.filter(pk=self.stranger.pk).update(assumed_steam_id=None)
        Profile.objects.filter(pk=self.bob.pk).update(steam_id='76561198000000688')
        data = self._click('boxscore_retry', token)

        self.assertEqual(data['components'], [])
        seats = list(self.thread.seats.order_by('seat_number')
                     .values_list('profile_id', flat=True))
        self.assertEqual(seats, [self.alice.pk, self.bob.pk])

    def test_try_again_leaves_an_assigned_seat_alone(self):
        """An assignment is a person's answer, not a guess to re-derive: the id
        still points at Alice, and re-resolving must not put her back."""
        from the_databot import discord_interactions as di
        pending = {'seats': [{
            'profile_pk': self.bob.pk, 'label': 'Bob', 'assigned': True,
            'account_pk': self.alice.pk, 'file_label': 'saalice',
            'player_slug': 'saalice', 'player_steam_id': self.ALICE_STEAM,
        }]}
        with mock.patch.object(di, '_thread_roster',
                               return_value=(list(self.roster), None)):
            di._boxscore_reresolve(self.thread, pending, self.thread.thread_id)
        self.assertEqual(pending['seats'][0]['profile_pk'], self.bob.pk)
        self.assertFalse(pending.get('gate_zero_only'))


class ThreadRecordUrlTests(TestCase):
    """The record link a box score result posts, per kind of thread.

    A tournament group thread spans a whole best-of-N, so LFGThread.game can't
    hold its result: recording it has to be ?match=<Match pk>, the same mode
    /record picks. It used to emit ?lfg=<thread pk> for every thread alike,
    which lands on a form that cannot record the game.
    """

    SITE = 'https://www.therootdatabase.com'

    def setUp(self):
        self.alice = Profile.objects.create(discord='urlalice', discord_id='971')
        tournament = Tournament.objects.create(name='URL Cup', is_active=True)
        stage = Stage.objects.create(tournament=tournament, name='S1', order=1,
                                     is_active=True)
        self.round = Round.objects.create(stage=stage, round_number=1,
                                          is_active=True)
        self.series = MatchSeries.objects.create(round=self.round)

    def _url(self, thread):
        from the_databot import discord_interactions as di
        with mock.patch.dict(di.config, {'SITE_URL': self.SITE}):
            return di._thread_record_url(thread)

    def test_a_plain_lfg_thread_records_by_thread(self):
        """Unchanged: an LFG thread IS the game, so ?lfg= is right for it."""
        thread = LFGThread.objects.create(thread_id='url-plain')
        url, is_record = self._url(thread)
        self.assertEqual(url, f'{self.SITE}/record/game/?lfg={thread.id}')
        self.assertTrue(is_record)

    def test_a_series_thread_records_by_match(self):
        """THE bug: a group thread must record in match mode."""
        match = Match.objects.create(round=self.round, series=self.series,
                                     match_number=1)
        thread = LFGThread.objects.create(thread_id='url-series',
                                          series=self.series)
        url, is_record = self._url(thread)
        self.assertEqual(url, f'{self.SITE}/record/game/?match={match.id}')
        self.assertTrue(is_record)

    def test_a_series_thread_picks_the_first_unrecorded_match(self):
        """Best-of-N: game 1 is in the books, so the link is for game 2."""
        game = Game.objects.create()
        Match.objects.create(round=self.round, series=self.series,
                             match_number=1, game=game)
        second = Match.objects.create(round=self.round, series=self.series,
                                      match_number=2)
        thread = LFGThread.objects.create(thread_id='url-bo3',
                                          series=self.series)
        url, is_record = self._url(thread)
        self.assertEqual(url, f'{self.SITE}/record/game/?match={second.id}')
        self.assertTrue(is_record)

    def test_a_fully_recorded_series_links_to_the_game(self):
        """Nothing left to record -- so don't offer a recording form."""
        game = Game.objects.create()
        Match.objects.create(round=self.round, series=self.series,
                             match_number=1, game=game)
        thread = LFGThread.objects.create(thread_id='url-done',
                                          series=self.series)
        url, is_record = self._url(thread)
        self.assertEqual(url, f'{self.SITE}/game/{game.id}/')
        self.assertFalse(is_record)

    def test_a_recorded_lfg_thread_links_to_the_game(self):
        game = Game.objects.create()
        thread = LFGThread.objects.create(thread_id='url-recorded', game=game)
        url, is_record = self._url(thread)
        self.assertEqual(url, f'{self.SITE}/game/{game.id}/')
        self.assertFalse(is_record)

    def test_the_wording_follows_the_link(self):
        """A view link must not be introduced as "record the game"."""
        from the_databot import discord_interactions as di
        game = Game.objects.create()
        recorded = LFGThread.objects.create(thread_id='url-word-1', game=game)
        pending = LFGThread.objects.create(thread_id='url-word-2')
        with mock.patch.dict(di.config, {'SITE_URL': self.SITE}):
            self.assertIn('already recorded',
                          di._boxscore_record_line(recorded))
            self.assertIn('Review and record',
                          di._boxscore_record_line(pending))

    def test_no_site_url_means_no_line(self):
        from the_databot import discord_interactions as di
        thread = LFGThread.objects.create(thread_id='url-nosite')
        with mock.patch.dict(di.config, {'SITE_URL': ''}):
            self.assertIsNone(di._boxscore_record_line(thread))


class ManageGameModeTests(TestCase):
    """manage_game's mode resolution and its already-recorded redirects.

    Two hardening rules, both about landing somewhere that can't do the wrong
    thing: a ?lfg= pointing at a tournament group thread records in MATCH mode
    (old links are already posted in threads, so the view can't trust the
    param), and a request to record a game that already exists shows the game
    rather than opening an editable form over a saved result.
    """

    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        self.user = User.objects.create_user(username='mgmode', password='x')
        profile = self.user.profile
        # ADMIN: `admin` is derived from group, and it's what clears the
        # per-mode permission gates so these tests can reach the mode logic.
        profile.group = Profile.GroupChoices.ADMIN
        profile.player_onboard = True
        profile.save()
        self.profile = profile

        self.tournament = Tournament.objects.create(name='Mode Cup',
                                                    is_active=True)
        self.stage = Stage.objects.create(tournament=self.tournament,
                                          name='S1', order=1, is_active=True)
        self.round = Round.objects.create(
            stage=self.stage, round_number=1, is_active=True,
            bracket_status=Round.BracketStatusChoices.FINALIZED)
        self.series = MatchSeries.objects.create(round=self.round)
        self.client.force_login(self.user)

    def test_a_series_thread_is_promoted_to_match_mode(self):
        """?lfg= on a group thread would otherwise record in LFG mode, which
        skips the bracket wiring and tries to set LFGThread.game -- a field the
        model forbids a series thread from having."""
        match = Match.objects.create(round=self.round, series=self.series,
                                     match_number=1)
        thread = LFGThread.objects.create(thread_id='mode-series',
                                          series=self.series)
        response = self.client.get(f'/record/game/?lfg={thread.id}')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['match_mode'])
        self.assertFalse(response.context['lfg_mode'])
        self.assertEqual(response.context['match'], match)

    def test_a_plain_lfg_thread_stays_in_lfg_mode(self):
        thread = LFGThread.objects.create(thread_id='mode-plain')
        thread.players.add(self.profile)
        response = self.client.get(f'/record/game/?lfg={thread.id}')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['lfg_mode'])
        self.assertFalse(response.context['match_mode'])

    def test_an_already_recorded_match_shows_the_game(self):
        """Not the edit form: the link said "record", so opening an editable
        form over a saved result invites overwriting it by accident."""
        game = Game.objects.create()
        Match.objects.create(round=self.round, series=self.series,
                             match_number=1, game=game)
        match = Match.objects.get(game=game)
        response = self.client.get(f'/record/game/?match={match.id}')
        self.assertRedirects(response, f'/game/{game.id}/',
                             fetch_redirect_response=False)

    def test_an_already_recorded_lfg_thread_shows_the_game(self):
        game = Game.objects.create()
        thread = LFGThread.objects.create(thread_id='mode-recorded', game=game)
        thread.players.add(self.profile)
        response = self.client.get(f'/record/game/?lfg={thread.id}')
        self.assertRedirects(response, f'/game/{game.id}/',
                             fetch_redirect_response=False)


class _AvailabilityFixtureMixin:
    """A tournament, stage, round, and a roster with hand-picked availability.

    Hours are chosen so every overlap below is arithmetic you can check by eye:
        A = {10, 11, 12, 13}
        B = {11, 12, 13, 14}
        C = {12, 13}
        D = no schedule at all
    -> intersection of A/B/C = {12, 13}; union = {10..14}
    """

    A_HOURS = [10, 11, 12, 13]
    B_HOURS = [11, 12, 13, 14]
    C_HOURS = [12, 13]

    def setUp(self):
        # force_login fires user_logged_in, whose handler builds absolute URIs and
        # enqueues Discord work that a bare test request can't support.
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        super().setUp()
        self.tournament = Tournament.objects.create(
            name="Availability Tournament", is_active=True
        )
        self.stage = Stage.objects.create(
            tournament=self.tournament, name="Stage 1", order=1, is_active=True,
            grouping_type=Stage.GroupingTypeChoices.AVAILABILITY,
        )
        self.round = Round.objects.create(
            stage=self.stage, round_number=1, is_active=True
        )

    def _player(self, name, hours=None):
        """A TournamentPlayer, optionally with a General Availability schedule."""
        user = User.objects.create_user(username=name, password="x")
        profile = Profile.objects.filter(user=user).first() or Profile.objects.create(
            user=user, discord=name, display_name=name
        )
        if hours is not None:
            PlayerSchedule.objects.create(profile=profile, available_hours=hours)
        tp = TournamentPlayer.objects.create(
            tournament=self.tournament, profile=profile,
            status=TournamentPlayer.StatusChoices.REGISTERED,
        )
        StageParticipant.objects.create(
            stage=self.stage, tournament_player=tp,
            status=StageParticipant.ParticipantStatus.ACTIVE,
        )
        return tp

    def _group_with(self, *tournament_players):
        group = PlayerGroup.objects.create(round=self.round, group_number=1)
        for tp in tournament_players:
            group.tournament_players.add(tp)
        return group


class SchedulesForTests(_AvailabilityFixtureMixin, TestCase):
    """The bulk resolver and its week -> General precedence."""

    def test_a_week_row_beats_general_for_that_week(self):
        tp = self._player("pref", hours=self.A_HOURS)
        week = date(2026, 9, 14)
        PlayerSchedule.objects.create(
            profile=tp.profile, week_start=week, available_hours=self.C_HOURS)
        self.assertEqual(schedules_for([tp.profile_id], week_start=week)[tp.profile_id],
                         self.C_HOURS)
        # ...and only for that week.
        self.assertEqual(schedules_for([tp.profile_id])[tp.profile_id], self.A_HOURS)

    def test_falls_back_to_general_schedule(self):
        """The core of the request: a general schedule counts for a tournament."""
        tp = self._player("gen", hours=self.A_HOURS)
        resolved = schedules_for([tp.profile_id], week_start=date(2026, 9, 14))
        self.assertEqual(resolved[tp.profile_id], self.A_HOURS)

    def test_empty_week_row_wins_over_general(self):
        """A row that EXISTS wins at its level even if available_hours is [] -- an
        explicit "no availability" is a real answer, not the absence of one."""
        tp = self._player("empty", hours=self.A_HOURS)
        week = date(2026, 9, 14)
        PlayerSchedule.objects.create(profile=tp.profile, week_start=week, available_hours=[])
        resolved = schedules_for([tp.profile_id], week_start=week)
        self.assertEqual(resolved[tp.profile_id], [])

    def test_omits_players_with_no_schedule(self):
        tp = self._player("none")
        resolved = schedules_for([tp.profile_id])
        self.assertNotIn(tp.profile_id, resolved)

    def test_empty_input_returns_empty_mapping(self):
        self.assertEqual(schedules_for([]), {})

    def test_resolves_a_roster_in_one_query(self):
        """The whole reason this helper exists -- per-profile lookups were N+1."""
        tps = [self._player(f"bulk{i}", hours=self.A_HOURS) for i in range(20)]
        profile_ids = [tp.profile_id for tp in tps]
        with CaptureQueriesContext(connection) as ctx:
            resolved = schedules_for(profile_ids)
        self.assertEqual(len(resolved), 20)
        self.assertEqual(len(ctx.captured_queries), 1)

    def test_week_start_is_keyword_only(self):
        """It used to take a tournament second; a stale positional call must
        fail loudly rather than bind a Tournament to week_start."""
        with self.assertRaises(TypeError):
            schedules_for([], self.tournament)


class RecalculateOverlapTests(_AvailabilityFixtureMixin, TestCase):
    """PlayerGroup overlap, now sourced from schedules."""

    def test_computes_known_intersection(self):
        group = self._group_with(
            self._player("a", hours=self.A_HOURS),
            self._player("b", hours=self.B_HOURS),
            self._player("c", hours=self.C_HOURS),
        )
        group.recalculate_overlap()
        group.refresh_from_db()

        self.assertEqual(group.overlap_hours, [12, 13])
        self.assertEqual(group.all_hours, [10, 11, 12, 13, 14])
        self.assertEqual(group.total_overlap_hours, 2)
        self.assertEqual(group.best_consecutive_block, 2)
        self.assertEqual(group.days_with_overlap, [0])

    def test_general_schedule_player_counts_toward_overlap(self):
        """Previously a player without a survey contributed nothing at all."""
        group = self._group_with(
            self._player("g1", hours=self.A_HOURS),
            self._player("g2", hours=self.B_HOURS),
        )
        group.recalculate_overlap()
        group.refresh_from_db()
        self.assertEqual(group.overlap_hours, [11, 12, 13])

    def test_group_without_schedules_clears_metrics(self):
        group = self._group_with(self._player("n1"), self._player("n2"))
        group.recalculate_overlap()
        group.refresh_from_db()
        self.assertEqual(group.overlap_hours, [])
        self.assertEqual(group.total_overlap_hours, 0)

    def test_edited_schedule_takes_effect_without_resync(self):
        """Schedules are read live, so the old staleness class is gone."""
        p1 = self._player("e1", hours=self.A_HOURS)
        group = self._group_with(p1, self._player("e2", hours=self.A_HOURS))
        group.recalculate_overlap()
        group.refresh_from_db()
        self.assertEqual(group.overlap_hours, self.A_HOURS)

        schedule = PlayerSchedule.objects.get(profile=p1.profile)
        schedule.available_hours = self.C_HOURS
        schedule.save(update_fields=['available_hours'])

        group.recalculate_overlap()
        group.refresh_from_db()
        self.assertEqual(group.overlap_hours, self.C_HOURS)

    def test_accepts_a_prefetched_mapping(self):
        """Loop callers pass the roster mapping in rather than re-querying."""
        p1 = self._player("pf1", hours=self.A_HOURS)
        p2 = self._player("pf2", hours=self.B_HOURS)
        group = self._group_with(p1, p2)
        schedules = schedules_for([p1.profile_id, p2.profile_id])

        with CaptureQueriesContext(connection) as ctx:
            group.recalculate_overlap(schedules=schedules)
        # The members query and the save, but no schedule lookup.
        self.assertLessEqual(len(ctx.captured_queries), 4)
        group.refresh_from_db()
        self.assertEqual(group.overlap_hours, [11, 12, 13])

    def test_a_round_with_no_start_date_groups_identically_to_before(self):
        """No round.start_date -> week_start is never resolved -> behaviourally a
        no-op for every tournament that never touches week-specific availability
        (this fixture's round has no start_date, matching every existing test
        above -- this just makes that assumption explicit)."""
        self.assertIsNone(self.round.start_date)
        group = self._group_with(
            self._player("nd1", hours=self.A_HOURS),
            self._player("nd2", hours=self.B_HOURS),
        )
        group.recalculate_overlap()
        group.refresh_from_db()
        self.assertEqual(group.overlap_hours, [11, 12, 13])

    def test_week_specific_row_for_the_rounds_week_is_preferred(self):
        """A player's Day by Day override for the ISO week containing
        round.start_date beats their General Availability."""
        from the_gatehouse.services.availability import week_start_for
        from the_gatehouse.models import PlayerSchedule as PS

        self.round.start_date = date(2026, 9, 16)  # a Wednesday
        self.round.save(update_fields=['start_date'])
        rounds_week = week_start_for(self.round.start_date)

        p1 = self._player("w1", hours=self.A_HOURS)
        # p1's week row (for the round's own week) should beat their General
        # (A_HOURS) row.
        PS.objects.create(
            profile=p1.profile, week_start=rounds_week, available_hours=self.B_HOURS,
        )
        p2 = self._player("w2", hours=self.B_HOURS)

        group = self._group_with(p1, p2)
        group.recalculate_overlap()
        group.refresh_from_db()
        # p1 resolves to B_HOURS (week-specific), p2 to B_HOURS (general) -> full overlap.
        self.assertEqual(group.overlap_hours, self.B_HOURS)

    def test_week_specific_row_for_a_different_week_is_ignored(self):
        """A week-specific row for some OTHER week must not leak into this
        round's overlap -- only the round's own week is consulted."""
        from the_gatehouse.services.availability import week_start_for
        from the_gatehouse.models import PlayerSchedule as PS

        self.round.start_date = date(2026, 9, 16)
        self.round.save(update_fields=['start_date'])
        other_week = week_start_for(self.round.start_date) + timedelta(weeks=5)

        p1 = self._player("ow1", hours=self.A_HOURS)
        PS.objects.create(
            profile=p1.profile, week_start=other_week,
            available_hours=[0, 1],  # would break the overlap below if consulted
        )
        p2 = self._player("ow2", hours=self.B_HOURS)

        group = self._group_with(p1, p2)
        group.recalculate_overlap()
        group.refresh_from_db()
        self.assertEqual(group.overlap_hours, [11, 12, 13])


class GroupingFromSchedulesTests(_AvailabilityFixtureMixin, TestCase):
    """The grouping service reads availability from schedules."""

    def test_generates_groups_from_general_schedules(self):
        """A roster that never answered a survey can now be grouped at all."""
        # get_min_players() defaults to 4, so a smaller roster forms no group.
        for i in range(4):
            self._player(f"grp{i}", hours=self.A_HOURS)

        GroupingService.generate_availability_groups(self.stage, self.round)

        groups = list(self.round.player_groups.all())
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].tournament_players.count(), 4)
        self.assertEqual(groups[0].overlap_hours, self.A_HOURS)

    def test_players_without_availability_are_left_ungrouped(self):
        for i in range(4):
            self._player(f"has{i}", hours=self.A_HOURS)
        no_hours = self._player("without")

        GroupingService.generate_availability_groups(self.stage, self.round)

        grouped_ids = set(
            TournamentPlayer.objects.filter(player_groups__round=self.round)
            .values_list('id', flat=True)
        )
        self.assertNotIn(no_hours.id, grouped_ids)

    def test_manually_added_player_with_general_schedule_is_grouped(self):
        """The headline behaviour change: no survey response required."""
        for i in range(3):
            self._player(f"seed{i}", hours=self.A_HOURS)

        user = User.objects.create_user(username="manual", password="x")
        profile = Profile.objects.filter(user=user).first() or Profile.objects.create(
            user=user, discord="manual", display_name="manual"
        )
        PlayerSchedule.objects.create(
            profile=profile, available_hours=self.A_HOURS
        )
        # add_player() returns None and fans the player out to active stages itself.
        self.tournament.add_player(profile)
        tp = TournamentPlayer.objects.get(tournament=self.tournament, profile=profile)

        GroupingService.generate_availability_groups(self.stage, self.round)

        grouped_ids = set(
            TournamentPlayer.objects.filter(player_groups__round=self.round)
            .values_list('id', flat=True)
        )
        self.assertIn(tp.id, grouped_ids)


class SurveyAvailabilityWriteTests(_AvailabilityFixtureMixin, TestCase):
    """Availability is written by the respondent's own submission, to their
    GENERAL schedule, from a General Availability (WA) answer.

    It used to be written by the grouping sync, which runs over EVERY accepted
    response on every call -- so one player submitting rewrote everyone else's
    hours from their older responses.
    """

    def _respond(self, profile, hours, series=True, question_type=None):
        """A real response to a one-question survey, as the take view saves it."""
        from the_tavern.models import Answer, Question, Survey, SurveyResponse
        survey = Survey.objects.create(
            title=f'Availability {Survey.objects.count()}',
            series=self.tournament if series else None)
        question = Question.objects.create(
            survey=survey, text='When?', order=1, required=False,
            question_type=question_type or Question.QuestionType.WEEKLY_AVAILABILITY)
        response = SurveyResponse.objects.create(survey=survey, profile=profile)
        if question.question_type == Question.QuestionType.WEEKLY_AVAILABILITY:
            Answer.objects.create(response=response, question=question,
                                  availability_hours=list(hours))
        else:
            Answer.objects.create(response=response, question=question, text_answer='hi')
        return survey, response

    def _save(self, profile, hours, **kwargs):
        from the_tavern.views import _save_response_availability
        _save_response_availability(*self._respond(profile, hours, **kwargs))

    def _general(self, profile):
        return PlayerSchedule.objects.get(profile=profile, week_start=None)

    def test_submission_writes_general_availability(self):
        tp = self._player("sub")
        self._save(tp.profile, self.A_HOURS)
        self.assertEqual(self._general(tp.profile).available_hours, sorted(self.A_HOURS))

    def test_resubmitting_updates_the_same_row(self):
        tp = self._player("resub")
        self._save(tp.profile, self.A_HOURS)
        self._save(tp.profile, self.C_HOURS)

        rows = PlayerSchedule.objects.filter(profile=tp.profile, week_start=None)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().available_hours, sorted(self.C_HOURS))

    def test_submission_does_not_touch_another_players_schedule(self):
        """The bug the move exists to prevent."""
        player_a = self._player("writer")
        player_b = self._player("bystander", hours=self.C_HOURS)

        self._save(player_a.profile, self.A_HOURS)

        self.assertEqual(self._general(player_b.profile).available_hours, self.C_HOURS)

    def test_survey_without_a_tournament_writes_general_too(self):
        tp = self._player("standalone")
        self._save(tp.profile, self.A_HOURS, series=False)
        self.assertEqual(self._general(tp.profile).available_hours, sorted(self.A_HOURS))

    def test_a_survey_that_never_asked_writes_nothing(self):
        """No WA answer, no write: an unrelated poll must not be able to clear
        what the player set on /availability."""
        from the_tavern.models import Question
        tp = self._player("noanswers", hours=self.C_HOURS)
        self._save(tp.profile, [], question_type=Question.QuestionType.OPEN_ENDED)
        self.assertEqual(self._general(tp.profile).available_hours, self.C_HOURS)

    def test_an_empty_answer_clears_general_availability(self):
        """"Free at no hour" is an answer, and has to be recordable."""
        tp = self._player("clearing")
        PlayerSchedule.objects.create(profile=tp.profile, available_hours=list(self.A_HOURS))

        self._save(tp.profile, [])

        self.assertEqual(self._general(tp.profile).available_hours, [])

    def test_grouping_sync_no_longer_writes_availability(self):
        """sync_survey_responses_to_tournament still enrols, but writes no hours."""
        tp = self._player("syncme", hours=self.C_HOURS)

        survey = mock.Mock()
        survey.responses.filter.return_value.select_related.return_value.order_by.return_value = []
        survey.has_waitlist = False
        survey.waitlist_threshold = None
        survey.stage_id = None

        GroupingService.sync_survey_responses_to_tournament(self.tournament, survey)

        self.assertEqual(self._general(tp.profile).available_hours, self.C_HOURS)


class AvailabilityComparePageTests(_AvailabilityFixtureMixin, TestCase):
    """/availability/compare/ -- the per-match availability grid and its access rule."""

    def setUp(self):
        super().setUp()
        self.url = reverse('availability-compare')

    def _series_with(self, *tournament_players):
        """A MatchSeries seating these players, as the matches page would have."""
        series = MatchSeries.objects.create(round=self.round)
        for i, tp in enumerate(tournament_players, start=1):
            participant = StageParticipant.objects.get(
                stage=self.stage, tournament_player=tp
            )
            MatchSeat.objects.create(
                series=series, stage_participant=participant, seat_number=i
            )
        return series

    def _login(self, tp):
        self.client.force_login(tp.profile.user)

    def test_seated_player_can_view(self):
        a = self._player("cmp_a", hours=self.A_HOURS)
        b = self._player("cmp_b", hours=self.B_HOURS)
        series = self._series_with(a, b)

        self._login(a)
        response = self.client.get(self.url, {'series': series.id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['player_count'], 2)

    def test_tournament_moderator_can_view(self):
        a = self._player("mod_a", hours=self.A_HOURS)
        series = self._series_with(a)

        mod = self._player("the_mod", hours=self.B_HOURS)
        self.tournament.moderators.add(mod.profile)

        self._login(mod)
        response = self.client.get(self.url, {'series': series.id})
        self.assertEqual(response.status_code, 200)

    def test_unrelated_logged_in_user_is_told_who_may_view(self):
        """Availability is only for the people it concerns -- but the page now
        RENDERS the refusal instead of 403-ing, so someone following a link from
        Discord is told who may open it. It must still resolve no HOURS."""
        a = self._player("priv_a", hours=self.A_HOURS)
        series = self._series_with(a)

        outsider = User.objects.create_user(username="outsider", password="x")
        Profile.objects.filter(user=outsider).first() or Profile.objects.create(
            user=outsider, discord="outsider", display_name="outsider"
        )
        self.client.force_login(outsider)
        response = self.client.get(self.url, {'series': series.id})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['can_view'])
        self.assertEqual(response.context['player_count'], 0)
        # No AVAILABILITY. Names are a deliberate exception -- they go in the
        # link preview so a URL pasted into Discord unfurls usefully.
        self.assertEqual(response.context['player_hours_json'], {})

    def test_anonymous_gets_the_page_and_a_way_back_to_it(self):
        """Was a redirect. The link is handed out in Discord, so bouncing an
        anonymous visitor through OAuth told them nothing about what they had
        followed -- now they are shown who may open it, and a login that
        returns them here."""
        a = self._player("anon_a", hours=self.A_HOURS)
        series = self._series_with(a)
        response = self.client.get(self.url, {'series': series.id})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['can_view'])
        self.assertEqual(response.context['player_hours_json'], {})
        body = response.content.decode()
        self.assertIn('Log in with Discord', body)
        self.assertIn(f'next=/availability/compare/%3Fseries%3D{series.id}', body)

    def test_hours_are_shown_in_the_viewers_timezone(self):
        """Compare has no General mode -- a request with no ?week= resolves
        to the CURRENT real week (see _resolve_compare_week), and hours are
        real-instant tokens for that week (see utc_instant_token), not bare
        local hour-of-week ints. copy_from_general_utc_hours reinterprets
        the general row's dateless-reference-week hours against the real
        current week's own DST state, which is why this asserts against
        that function's own output rather than a fixed hardcoded value --
        the wall-clock hour (5am/6am New York) is what's invariant here,
        not the raw UTC hour, across whichever DST state the current week
        happens to be in when this test runs."""
        from the_gatehouse.services.availability import (
            copy_from_general_utc_hours, utc_instant_token, week_start_for)

        a = self._player("tz_a", hours=[10, 11])
        series = self._series_with(a)
        a.profile.timezone = 'America/New_York'
        a.profile.save(update_fields=['timezone'])

        self._login(a)
        response = self.client.get(self.url, {'series': series.id})
        target_week = week_start_for(date.today())
        expected_utc = copy_from_general_utc_hours([10, 11], target_week, 'America/New_York')
        expected = sorted(utc_instant_token(target_week, h) for h in expected_utc)
        self.assertEqual(sorted(response.context['players'][0]['hours']), expected)

    def test_series_with_no_seats_renders_a_message(self):
        viewer = self._player("empty_mod", hours=self.A_HOURS)
        self.tournament.moderators.add(viewer.profile)
        series = MatchSeries.objects.create(round=self.round)

        self._login(viewer)
        response = self.client.get(self.url, {'series': series.id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['player_count'], 0)

    def test_seated_players_without_availability_render_a_message(self):
        a = self._player("noavail_a")
        b = self._player("noavail_b")
        series = self._series_with(a, b)

        self._login(a)
        response = self.client.get(self.url, {'series': series.id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['player_count'], 2)
        self.assertFalse(response.context['has_any_availability'])

    def test_edit_button_points_at_the_right_schedule(self):
        """The edit link also carries ?week= for whichever week is currently
        shown, so "My Availability" opens straight to that week's own
        editable grid instead of always landing on General."""
        from the_gatehouse.services.availability import week_start_for

        # Only a general schedule -> the general page, still week-scoped
        # (compare itself has no General mode -- it's always one real week).
        a = self._player("edit_a", hours=self.A_HOURS)
        series = self._series_with(a)
        self._login(a)
        response = self.client.get(self.url, {'series': series.id})
        target_week = week_start_for(date.today())
        self.assertEqual(response.context['edit_url'],
                          f"{reverse('availability')}?week={target_week.isoformat()}")

    def test_no_edit_button_for_a_viewer_who_is_not_playing(self):
        a = self._player("noedit_a", hours=self.A_HOURS)
        series = self._series_with(a)
        mod = self._player("noedit_mod", hours=self.B_HOURS)
        self.tournament.moderators.add(mod.profile)

        self._login(mod)
        response = self.client.get(self.url, {'series': series.id})
        self.assertIsNone(response.context['edit_url'])

    def test_malformed_series_id_is_a_404_not_a_crash(self):
        """The id comes off the query string, so it must not reach the ORM raw."""
        viewer = self._player("bad_id", hours=self.A_HOURS)
        self._login(viewer)
        self.assertEqual(self.client.get(self.url, {'series': 'abc'}).status_code, 404)
        self.assertEqual(self.client.get(self.url, {'series': '999999'}).status_code, 404)

    def test_players_form_compares_arbitrary_players(self):
        """The reusable path a future player picker will use."""
        a = self._player("gen_a", hours=self.A_HOURS)
        b = self._player("gen_b", hours=self.B_HOURS)
        self._login(a)
        response = self.client.get(
            self.url, {'players': f'{a.profile.slug},{b.profile.slug}'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['player_count'], 2)

    def test_players_form_excludes_players_you_share_no_tournament_with(self):
        a = self._player("share_a", hours=self.A_HOURS)
        stranger_user = User.objects.create_user(username="stranger", password="x")
        stranger = Profile.objects.filter(user=stranger_user).first() or Profile.objects.create(
            user=stranger_user, discord="stranger", display_name="stranger"
        )
        PlayerSchedule.objects.create(
            profile=stranger, available_hours=self.A_HOURS
        )

        self._login(a)
        response = self.client.get(
            self.url, {'players': f'{a.profile.slug},{stranger.slug}'}
        )
        names = [p['profile'].id for p in response.context['players']]
        self.assertIn(a.profile_id, names)
        self.assertNotIn(stranger.id, names)


class CompareLastUpdatedAndGamesTests(_AvailabilityFixtureMixin, TestCase):
    """The compare page's player-name "Last updated" tooltip, and its overlay of
    scheduled games (the roster's other matches, plus the match being compared)."""

    def setUp(self):
        super().setUp()
        from the_gatehouse.services.availability import week_start_for
        self.url = reverse('availability-compare')
        self.week_data_url = reverse('availability-compare-week-data')
        self.week = week_start_for(timezone.now().date())
        # Tuesday of the shown week, 00:00 UTC.
        self.tuesday = timezone.make_aware(
            datetime.combine(self.week + timedelta(days=1), datetime.min.time()),
            dt_timezone.utc)

    def _series_with(self, *tournament_players):
        series = MatchSeries.objects.create(round=self.round)
        for i, tp in enumerate(tournament_players, start=1):
            participant = StageParticipant.objects.get(
                stage=self.stage, tournament_player=tp)
            MatchSeat.objects.create(
                series=series, stage_participant=participant, seat_number=i)
        return series

    def _match(self, series, when):
        return Match.objects.create(round=self.round, series=series, scheduled_time=when)

    def _login(self, tp, tz=None):
        if tz:
            Profile.objects.filter(pk=tp.profile_id).update(timezone=tz)
        self.client.force_login(tp.profile.user)

    def _token(self, hour_of_week):
        from the_gatehouse.services.availability import utc_instant_token
        return utc_instant_token(self.week, hour_of_week)

    # ── Last updated ─────────────────────────────────────────────────────────
    def test_last_updated_is_the_latest_row_on_the_viewers_clock(self):
        from zoneinfo import ZoneInfo
        from django.utils.formats import date_format
        a = self._player("lu_a", hours=self.A_HOURS)
        # A Day by Day row for some later week, saved more recently than General.
        PlayerSchedule.objects.create(profile=a.profile, week_start=self.week + timedelta(weeks=3),
                                      available_hours=self.C_HOURS)
        series = self._series_with(a)
        older = self.tuesday - timedelta(days=30)
        newer = self.tuesday - timedelta(days=2, hours=3, minutes=10)
        PlayerSchedule.objects.filter(profile=a.profile, week_start=None).update(updated_at=older)
        PlayerSchedule.objects.filter(profile=a.profile, week_start__isnull=False).update(
            updated_at=newer)

        self._login(a, tz='Asia/Tokyo')
        response = self.client.get(self.url, {'series': series.id})
        expected = 'Last updated: ' + date_format(
            timezone.localtime(newer, ZoneInfo('Asia/Tokyo')), 'M j, Y, g:i A')
        self.assertEqual(response.context['players'][0]['last_updated_label'], expected)
        self.assertContains(response, f'data-bs-title="{expected}"')

    def test_a_player_without_availability_was_never_updated(self):
        a = self._player("lu_has", hours=self.A_HOURS)
        d = self._player("lu_none")
        series = self._series_with(a, d)
        self._login(a)
        response = self.client.get(self.url, {'series': series.id})
        none_row = next(p for p in response.context['players']
                        if p['profile'].id == d.profile_id)
        self.assertEqual(none_row['last_updated_label'], 'Last updated: never')
        self.assertFalse(none_row['has_schedule'])

    def test_a_player_without_availability_is_ticked_like_anyone_else(self):
        """No availability no longer disables the checkbox: the row says "none",
        and the player selects, counts and draws games like everyone else."""
        import re
        a = self._player("tk_a", hours=self.A_HOURS)
        d = self._player("tk_none")
        series = self._series_with(a, d)
        self._login(a)

        def toggle(html):
            return re.search(r'<input[^>]*id="player-%d"[^>]*>' % d.profile_id,
                             html, re.S).group(0)

        page = self.client.get(self.url, {'series': series.id}).content.decode()
        data = self.client.get(self.week_data_url, {'series': series.id}).json()
        for html in (page, data['player_list_html']):
            tag = toggle(html)
            self.assertIn('checked', tag)
            self.assertNotIn('disabled', tag)
        self.assertIn('data-no-schedule="1"', page)

    def test_a_player_without_availability_still_has_games_drawn(self):
        a = self._player("tkg_a", hours=self.A_HOURS)
        d = self._player("tkg_none")
        compared = self._series_with(a, d)
        self._match(self._series_with(d), self.tuesday + timedelta(hours=12))
        self._login(a)
        games = self.client.get(self.url, {'series': compared.id}).context['player_games_json']
        self.assertIn(str(d.profile_id), games)

    def test_week_data_carries_the_tooltip(self):
        a = self._player("lu_wd", hours=self.A_HOURS)
        series = self._series_with(a)
        self._login(a)
        data = self.client.get(self.week_data_url, {'series': series.id}).json()
        self.assertIn('data-bs-title="Last updated:', data['player_list_html'])

    # ── Scheduled games ──────────────────────────────────────────────────────
    def test_another_match_is_overlaid_for_four_hours_from_the_rounded_start(self):
        a = self._player("g_a", hours=self.A_HOURS)
        b = self._player("g_b", hours=self.B_HOURS)
        compared = self._series_with(a, b)
        other = self._series_with(b)
        match = self._match(other, self.tuesday + timedelta(hours=14, minutes=40))

        self._login(a)
        response = self.client.get(self.url, {'series': compared.id})
        games = response.context['player_games_json']
        self.assertEqual(list(games), [str(b.profile_id)])
        # The client groups a match's seated players into one tooltip line by this.
        self.assertEqual(games[str(b.profile_id)][0]['match_id'], match.id)
        # 14:40 rounds UP to 15:00; Tuesday 15:00 UTC is hour-of-week 39.
        self.assertEqual(games[str(b.profile_id)][0]['tokens'],
                         [self._token(39 + k) for k in range(4)])

    def test_a_start_before_half_past_rounds_down(self):
        a = self._player("rd_a", hours=self.A_HOURS)
        compared = self._series_with(a)
        other = self._series_with(a)
        self._match(other, self.tuesday + timedelta(hours=14, minutes=20))
        self._login(a)
        games = self.client.get(self.url, {'series': compared.id}).context['player_games_json']
        self.assertEqual(games[str(a.profile_id)][0]['tokens'][0], self._token(38))

    def test_the_compared_match_is_this_game_not_a_scheduled_one(self):
        a = self._player("tg_a", hours=self.A_HOURS)
        compared = self._series_with(a)
        self._match(compared, self.tuesday + timedelta(hours=14, minutes=40))
        self._login(a)
        response = self.client.get(self.url, {'series': compared.id})
        self.assertEqual(response.context['player_games_json'], {})
        this_game = response.context['this_game_json']
        self.assertEqual(len(this_game), 1)
        self.assertEqual(this_game[0]['tokens'][0], self._token(39))
        self.assertTrue(this_game[0]['label'])

    def test_an_unscheduled_compared_match_draws_nothing(self):
        a = self._player("tg_none", hours=self.A_HOURS)
        compared = self._series_with(a)
        Match.objects.create(round=self.round, series=compared)
        self._login(a)
        response = self.client.get(self.url, {'series': compared.id})
        self.assertEqual(response.context['this_game_json'], [])

    def test_the_start_label_is_unrounded_on_the_viewers_clock(self):
        from zoneinfo import ZoneInfo
        from django.utils.formats import date_format
        a = self._player("sl_a", hours=self.A_HOURS)
        compared = self._series_with(a)
        other = self._series_with(a)
        when = self.tuesday + timedelta(hours=14, minutes=40)
        self._match(other, when)
        self._login(a, tz='Asia/Tokyo')
        games = self.client.get(self.url, {'series': compared.id}).context['player_games_json']
        self.assertEqual(
            games[str(a.profile_id)][0]['start_label'],
            date_format(timezone.localtime(when, ZoneInfo('Asia/Tokyo')), 'D g:i A'))

    def test_games_outside_the_week_or_tournament_are_left_out(self):
        a = self._player("out_a", hours=self.A_HOURS)
        compared = self._series_with(a)
        later = self._series_with(a)
        self._match(later, self.tuesday + timedelta(days=21))

        # The same player, seated in another tournament's match this week.
        other_t = Tournament.objects.create(name="Elsewhere", is_active=True)
        other_stage = Stage.objects.create(tournament=other_t, name="S", order=1)
        other_round = Round.objects.create(stage=other_stage, round_number=1)
        other_tp = TournamentPlayer.objects.create(tournament=other_t, profile=a.profile)
        participant = StageParticipant.objects.create(
            stage=other_stage, tournament_player=other_tp,
            status=StageParticipant.ParticipantStatus.ACTIVE)
        other_series = MatchSeries.objects.create(round=other_round)
        MatchSeat.objects.create(series=other_series, stage_participant=participant,
                                 seat_number=1)
        Match.objects.create(round=other_round, series=other_series,
                             scheduled_time=self.tuesday + timedelta(hours=12))

        self._login(a)
        response = self.client.get(self.url, {'series': compared.id})
        self.assertEqual(response.context['player_games_json'], {})

    def test_a_refused_viewer_gets_no_games(self):
        a = self._player("rf_a", hours=self.A_HOURS)
        compared = self._series_with(a)
        self._match(self._series_with(a), self.tuesday + timedelta(hours=12))
        outsider = self._player("rf_out", hours=self.B_HOURS)
        self._login(outsider)
        response = self.client.get(self.url, {'series': compared.id})
        self.assertFalse(response.context['can_view'])
        self.assertEqual(response.context['player_games_json'], {})
        self.assertEqual(response.context['this_game_json'], [])

    def test_week_data_carries_the_games(self):
        a = self._player("wdg_a", hours=self.A_HOURS)
        compared = self._series_with(a)
        self._match(compared, self.tuesday + timedelta(hours=10))
        self._match(self._series_with(a), self.tuesday + timedelta(hours=20))
        self._login(a)
        data = self.client.get(self.week_data_url, {'series': compared.id}).json()
        self.assertEqual(len(data['this_game_json']), 1)
        self.assertIn(str(a.profile_id), data['player_games_json'])

    def test_detail_panel_escapes_player_names(self):
        """showDetail builds HTML from display names; they must be escaped."""
        a = self._player("xss_a", hours=self.A_HOURS)
        series = self._series_with(a)
        self._login(a)
        body = self.client.get(self.url, {'series': series.id}).content.decode()
        self.assertIn('escapeHtml(NAMES[id])', body)
        self.assertIn('escapeHtml(cellLabel(cell))', body)


# A zone changes clocks once or twice a year, so no window fixed to today's date
# reliably holds a DST week: the tests that need one scan forward a full year and
# widen the compare page's navigable window (read at call time) to reach it.
_DST_WEEKS_FORWARD = 53


def _first_week_from(start_week, predicate):
    """The first week within _DST_WEEKS_FORWARD of `start_week` satisfying `predicate`."""
    for i in range(_DST_WEEKS_FORWARD + 1):
        candidate = start_week + timedelta(weeks=i)
        if predicate(candidate):
            return candidate
    raise AssertionError("no qualifying week in the forward window")


def _next_us_fallback_week():
    from the_gatehouse.services.availability import week_grid_cells, week_start_for
    return _first_week_from(
        week_start_for(date.today()),
        lambda week: any(len(v) == 2 for v in week_grid_cells(week, 'America/New_York').values()))


def _wide_week_window():
    return mock.patch('the_gatehouse.views.AVAILABILITY_WEEKS_FORWARD', _DST_WEEKS_FORWARD)


class AvailabilityCompareDSTTests(_AvailabilityFixtureMixin, TestCase):
    """Week-specific compare mode's two DST fixes: General Availability
    rows reinterpreted for the REAL week being viewed (not naively reused as
    if they were already that week's own UTC hours), and DST fall-back/
    spring-forward split/disabled cells matching the single-user grid."""

    def setUp(self):
        super().setUp()
        self.url = reverse('availability-compare')
        self.week_url = reverse('availability-compare-week-data')

    def _series_with(self, *tournament_players):
        series = MatchSeries.objects.create(round=self.round)
        for i, tp in enumerate(tournament_players, start=1):
            participant = StageParticipant.objects.get(
                stage=self.stage, tournament_player=tp
            )
            MatchSeat.objects.create(
                series=series, stage_participant=participant, seat_number=i
            )
        return series

    def _login(self, tp):
        self.client.force_login(tp.profile.user)

    def test_general_row_wall_clock_is_preserved_across_dst(self):
        """The exact scenario reported: '5pm Monday' general availability in
        America/New_York must render as 5pm local on a REAL week, not drift
        by the offset between when it was saved (the dateless winter
        reference week) and whenever it's viewed. Scans forward from the
        current week for one in EDT rather than using a hardcoded date: the
        page's navigable window is forward-only and bounded
        (AVAILABILITY_WEEKS_FORWARD), so a fixed calendar date eventually
        falls outside it and is silently clamped back to the current week,
        masking the very bug under test. The window is widened for the
        request since EDT can be months away."""
        from the_gatehouse.services.availability import (
            local_to_utc_hours, copy_from_general_utc_hours, utc_instant_token, week_start_for)

        five_pm_monday = 0 * 24 + 17
        general_hours = local_to_utc_hours([five_pm_monday], 'America/New_York')
        a = self._player("dst_a")
        PlayerSchedule.objects.create(
            profile=a.profile, available_hours=general_hours)
        a.profile.timezone = 'America/New_York'
        a.profile.save(update_fields=['timezone'])
        series = self._series_with(a)
        self._login(a)

        # The bug's own signature: naively reusing the stored UTC hour
        # (rather than reinterpreting the wall-clock pattern for THIS real
        # week) gives a DIFFERENT hour whenever the week's DST state differs
        # from the dateless reference week's (winter/EST).
        target_week = _first_week_from(
            week_start_for(date.today()),
            lambda week: copy_from_general_utc_hours(
                general_hours, week, 'America/New_York') != general_hours)
        expected = utc_instant_token(
            target_week,
            copy_from_general_utc_hours(general_hours, target_week, 'America/New_York')[0])
        naive_token = utc_instant_token(target_week, general_hours[0])
        self.assertNotEqual(expected, naive_token)

        with _wide_week_window():
            response = self.client.get(self.url, {'series': series.id, 'week': target_week.isoformat()})
        hours = response.context['player_hours_json'][str(a.profile.id)]
        self.assertEqual(hours, [expected])

    def test_explicit_week_row_still_wins_over_general(self):
        """Row-exists-wins is preserved under the rework: an explicit
        week-specific row (even empty) is never reinterpreted through
        copy_from_general_utc_hours -- it's already real hours for this
        week, used as-is."""
        from the_gatehouse.services.availability import utc_instant_token, week_start_for

        a = self._player("rowwins_a", hours=[10, 11, 12])
        series = self._series_with(a)
        target_week = week_start_for(date.today()) + timedelta(weeks=1)
        PlayerSchedule.objects.create(
            profile=a.profile, week_start=target_week, available_hours=[])
        self._login(a)

        response = self.client.get(self.url, {'series': series.id, 'week': target_week.isoformat()})
        self.assertEqual(response.context['player_hours_json'][str(a.profile.id)], [])

    def test_both_precedence_levels_resolve_correctly(self):
        """(week) -> (General): a Day by Day row's real hours are used as-is,
        while the dateless General row needs copy_from_general_utc_hours
        applied for the real week being shown."""
        from the_gatehouse.services.availability import (
            local_to_utc_hours, copy_from_general_utc_hours, utc_instant_token, week_start_for)

        target_week = week_start_for(date.today()) + timedelta(weeks=1)
        tz = 'America/New_York'

        # Mid-week UTC hours -- the ones near either boundary of the real
        # week can legitimately spill into a NEIGHBOR week's local frame
        # (see local_week_cell_shape's own docstring on edge fill-in), so
        # this test picks hours safely away from either edge to isolate the
        # precedence-level behavior under test from that unrelated mechanic.
        # Day by Day week row -- real hours, used as-is, even over General.
        p1 = self._player("lvl1", hours=local_to_utc_hours([0 * 24 + 17], tz))
        p1.profile.timezone = tz
        p1.profile.save(update_fields=['timezone'])
        PlayerSchedule.objects.create(
            profile=p1.profile, week_start=target_week, available_hours=[70])

        # General -- dateless, needs the wall-clock fix.
        p2 = self._player("lvl2", hours=local_to_utc_hours([0 * 24 + 9], tz))  # 9am Monday
        p2.profile.timezone = tz
        p2.profile.save(update_fields=['timezone'])

        series = self._series_with(p1, p2)
        self._login(p1)
        response = self.client.get(self.url, {'series': series.id, 'week': target_week.isoformat()})
        hours = response.context['player_hours_json']

        self.assertEqual(hours[str(p1.profile.id)], [utc_instant_token(target_week, 70)])
        implied = copy_from_general_utc_hours(
            local_to_utc_hours([0 * 24 + 9], tz), target_week, tz)
        self.assertEqual(hours[str(p2.profile.id)],
                          sorted(utc_instant_token(target_week, h) for h in implied))

    def test_dst_fall_back_week_renders_split_cells(self):
        from the_gatehouse.services.availability import week_grid_cells

        a = self._player("split_a", hours=[9])
        a.profile.timezone = 'America/New_York'
        a.profile.save(update_fields=['timezone'])
        series = self._series_with(a)
        self._login(a)

        # US fall-back: local Sunday 1am repeats.
        fallback_week = _next_us_fallback_week()
        with _wide_week_window():
            response = self.client.get(self.url, {'series': series.id, 'week': fallback_week.isoformat()})
        body = response.content.decode()
        self.assertIn('avail-cell-split', body)
        self.assertIn('avail-cell--split', body)

        cells = week_grid_cells(fallback_week, 'America/New_York')
        split_utc_hours = [v for v in cells.values() if len(v) == 2][0]
        self.assertEqual(len(split_utc_hours), 2)
        import re
        hows = re.findall(r'data-how="([^"]+)"[^>]*class="avail-cell avail-cell--split', body)
        # Two distinct tokens for the split cell's two halves.
        self.assertEqual(len(set(hows[:2])), 2) if hows else None

    def test_dst_spring_forward_week_renders_a_disabled_cell(self):
        """Scans forward for a real spring-forward week rather than a hardcoded
        date -- a fixed calendar date eventually falls outside
        AVAILABILITY_WEEKS_FORWARD and gets silently clamped to the current
        week, masking the very gap under test (same trap the single-user
        grid's own test_a_zero_offset_week_has_seven_columns_not_eight was
        written to avoid).

        The window is widened to a full year for the duration: a zone springs
        forward once a year, so no 12-week window contains one year-round
        (this failed every day from Sydney's early-October change until the
        next July). The views read the constant at call time, so the patch
        reaches the clamp."""
        from the_gatehouse.services.availability import local_week_cell_shape, week_start_for

        a = self._player("gap_a", hours=[9])
        a.profile.timezone = 'Australia/Sydney'
        a.profile.save(update_fields=['timezone'])
        series = self._series_with(a)
        self._login(a)

        weeks_forward = 53
        current_week = week_start_for(date.today())
        springfwd_week = None
        for i in range(weeks_forward + 1):
            candidate = current_week + timedelta(weeks=i)
            shape = local_week_cell_shape(candidate, 'Australia/Sydney')
            if any(len(v) == 0 for v in shape.values()):
                springfwd_week = candidate
                break
        self.assertIsNotNone(springfwd_week, "No spring-forward week found in the forward window")

        with mock.patch('the_gatehouse.views.AVAILABILITY_WEEKS_FORWARD', weeks_forward):
            response = self.client.get(self.url, {'series': series.id, 'week': springfwd_week.isoformat()})
        self.assertContains(response, 'avail-cell--disabled')

    def test_split_cell_halves_show_independent_overlap(self):
        """The whole point of the split-cell rework: two players free at
        DIFFERENT halves of a fall-back slot must not both read as 'free' on
        both halves -- each half is its own independent real instant."""
        from the_gatehouse.services.availability import week_grid_cells

        fallback_week = _next_us_fallback_week()
        cells = week_grid_cells(fallback_week, 'America/New_York')
        first_how, second_how = [v for v in cells.values() if len(v) == 2][0]

        # Week-SPECIFIC rows (not general/dateless) so the stored hour is
        # used as-is, real UTC hour for THIS week -- a general row here
        # would go through copy_from_general_utc_hours' wall-clock
        # reinterpretation and land on a different real hour entirely.
        a = self._player("half_a")
        b = self._player("half_b")
        PlayerSchedule.objects.create(
            profile=a.profile, week_start=fallback_week,
            available_hours=[first_how])
        PlayerSchedule.objects.create(
            profile=b.profile, week_start=fallback_week,
            available_hours=[second_how])
        a.profile.timezone = 'America/New_York'
        a.profile.save(update_fields=['timezone'])
        series = self._series_with(a, b)
        self._login(a)

        with _wide_week_window():
            response = self.client.get(self.week_url, {'series': series.id, 'week': fallback_week.isoformat()})
        data = response.json()
        from the_gatehouse.services.availability import utc_instant_token
        a_hours = set(data['player_hours_json'][str(a.profile.id)])
        b_hours = set(data['player_hours_json'][str(b.profile.id)])
        first_token = utc_instant_token(fallback_week, first_how)
        second_token = utc_instant_token(fallback_week, second_how)
        self.assertIn(first_token, a_hours)
        self.assertNotIn(second_token, a_hours)
        self.assertIn(second_token, b_hours)
        self.assertNotIn(first_token, b_hours)

    def test_ajax_grid_html_matches_full_page_render_on_a_dst_week(self):
        a = self._player("ajaxdst_a", hours=[9])
        a.profile.timezone = 'America/New_York'
        a.profile.save(update_fields=['timezone'])
        series = self._series_with(a)
        self._login(a)

        fallback_week = _next_us_fallback_week()
        with _wide_week_window():
            page = self.client.get(self.url, {'series': series.id, 'week': fallback_week.isoformat()})
            ajax = self.client.get(self.week_url, {'series': series.id, 'week': fallback_week.isoformat()})
        self.assertIn('avail-cell-split', page.content.decode())
        self.assertTrue(ajax.json()['ok'])
        self.assertIn(ajax.json()['grid_html'].strip(), page.content.decode())


class MatchesPageAvailabilityButtonTests(_AvailabilityFixtureMixin, TestCase):
    """The card button appears only where it leads somewhere useful."""

    def _series_with(self, *tournament_players):
        series = MatchSeries.objects.create(round=self.round)
        for i, tp in enumerate(tournament_players, start=1):
            participant = StageParticipant.objects.get(
                stage=self.stage, tournament_player=tp
            )
            MatchSeat.objects.create(
                series=series, stage_participant=participant, seat_number=i
            )
        return series

    def test_flag_is_true_when_a_seated_player_has_availability(self):
        series = self._series_with(
            self._player("btn_a", hours=self.A_HOURS), self._player("btn_b")
        )
        from the_warroom.views import _attach_series_availability
        _attach_series_availability([series])
        self.assertTrue(series.has_availability)

    def test_flag_is_false_when_nobody_has_availability(self):
        series = self._series_with(self._player("btn_c"), self._player("btn_d"))
        from the_warroom.views import _attach_series_availability
        _attach_series_availability([series])
        self.assertFalse(series.has_availability)

    def test_flag_is_false_for_a_series_with_no_seats(self):
        series = MatchSeries.objects.create(round=self.round)
        from the_warroom.views import _attach_series_availability
        _attach_series_availability([series])
        self.assertFalse(series.has_availability)

    def test_resolves_every_series_in_one_query(self):
        """One bulk lookup for the page, not one per series."""
        all_series = [
            self._series_with(self._player(f"bulk_{i}", hours=self.A_HOURS))
            for i in range(5)
        ]
        from the_warroom.views import _attach_series_availability
        with CaptureQueriesContext(connection) as ctx:
            _attach_series_availability(all_series)
        schedule_queries = [
            q for q in ctx.captured_queries if 'playerschedule' in q['sql'].lower()
        ]
        self.assertEqual(len(schedule_queries), 1)


class ParticipantResolutionTests(TestCase):
    """Three tiers of identity, in descending order of trust: a VERIFIED steam
    id, an ASSUMED one (a human's answer at Gate 0), then the slug -- which is
    derived from the Discord name and so is a name match in an id's clothing.

    resolve_participant_player (website importer) uses all three tiers.
    resolve_participant_players (/boxscore) excludes the slug tier -- an
    automated Discord match relies only on an actual Steam identity -- so the
    two resolvers agree everywhere EXCEPT a slug-only participant, where the
    batched one intentionally returns None instead of matching by name."""

    STEAM = "76561198000000201"

    def setUp(self):
        self.alice = Profile.objects.create(discord="resalice", discord_id="801")
        self.bob = Profile.objects.create(discord="resbob", discord_id="802")
        # Slugs are always lowercase; the box score may not be.
        self.wyvern = Profile.objects.create(discord="wyvernelement",
                                             discord_id="803")

    def _both(self, participant, queryset=None):
        """(single, batched) results. The two resolvers agree except on a
        slug-only participant -- see the class docstring."""
        qs = queryset if queryset is not None else Profile.objects.all()
        return (resolve_participant_player(participant, qs),
                resolve_participant_players([participant], qs)[0])

    def test_an_assumed_id_matches_when_nothing_is_verified(self):
        self.bob.assumed_steam_id = self.STEAM
        self.bob.save(update_fields=["assumed_steam_id"])
        single, batched = self._both({"player_steam_id": self.STEAM})
        self.assertEqual(single, self.bob)
        self.assertEqual(batched, self.bob)

    def test_a_verified_id_beats_another_profiles_assumed_id(self):
        """The invariant the whole design rests on. Because resolution exhausts
        the verified tier first, an assumed id that duplicates a verified one is
        unreachable rather than wrong -- which is why assign_assumed_steam_ids
        needs no guard against writing one. Reorder the tiers and that stops
        being true."""
        self.alice.steam_id = self.STEAM
        self.alice.save(update_fields=["steam_id"])
        self.bob.assumed_steam_id = self.STEAM
        self.bob.save(update_fields=["assumed_steam_id"])

        single, batched = self._both({"player_steam_id": self.STEAM})
        self.assertEqual(single, self.alice)
        self.assertEqual(batched, self.alice)

    def test_an_assumed_id_beats_a_slug(self):
        """A deliberate answer about a Steam account outranks a name."""
        self.bob.assumed_steam_id = self.STEAM
        self.bob.save(update_fields=["assumed_steam_id"])
        single, batched = self._both(
            {"player": self.alice.slug, "player_steam_id": self.STEAM})
        self.assertEqual(single, self.bob)
        self.assertEqual(batched, self.bob)

    def test_the_slug_still_matches_when_no_steam_id_does(self):
        """Kept as a last resort for the website importer: a hand-authored file
        may carry no id at all. /boxscore has no use for it -- with no Steam id
        to go on, there's nothing to write as an assumed identity either, so the
        batched resolver leaves the seat for Gate 0 / unlinkable to handle."""
        single, batched = self._both({"player": self.alice.slug})
        self.assertEqual(single, self.alice)
        self.assertIsNone(batched)

    def test_a_slug_matches_regardless_of_case(self):
        """A box score carries whatever the exporter typed, while every stored
        slug is lowercase -- so "WyvernElement" used to miss "wyvernelement"
        entirely and the player was reported as unmatched. Only the website
        importer's slug tier is exercised here; see
        test_the_slug_still_matches_when_no_steam_id_does for why /boxscore
        does not match this participant at all."""
        for sent in ("wyvernelement", "WyvernElement", "WYVERNELEMENT"):
            with self.subTest(sent=sent):
                single, batched = self._both({"player": sent})
                self.assertEqual(single, self.wyvern)
                self.assertIsNone(batched)

    def test_a_verified_id_still_beats_a_case_insensitive_slug(self):
        """Loosening the slug tier must not let it overtake a real identity."""
        self.alice.steam_id = self.STEAM
        self.alice.save(update_fields=["steam_id"])

        single, batched = self._both(
            {"player": "WyvernElement", "player_steam_id": self.STEAM})

        self.assertEqual(single, self.alice)
        self.assertEqual(batched, self.alice)

    def test_an_assumed_id_outside_the_queryset_is_not_pulled_in(self):
        """Scoping still holds for the new tier: someone who isn't playing
        cannot be seated by it."""
        self.bob.assumed_steam_id = self.STEAM
        self.bob.save(update_fields=["assumed_steam_id"])
        only_alice = Profile.objects.filter(pk=self.alice.pk)
        single, batched = self._both({"player_steam_id": self.STEAM},
                                     queryset=only_alice)
        self.assertIsNone(single)
        self.assertIsNone(batched)

    def test_boxscore_never_matches_by_slug_alone(self):
        """The one deliberate divergence between the two resolvers: a
        steam-id-less participant is a name match wearing an id's clothing, fine
        for the website importer's error messaging but not for an automated
        Discord match. /boxscore leaves it for Gate 0 (if it has a Steam id to
        ask about) or unlinkable reporting instead."""
        single = resolve_participant_player(
            {"player": self.alice.slug}, Profile.objects.all())
        batched = resolve_participant_players(
            [{"player": self.alice.slug}], Profile.objects.all())[0]
        self.assertEqual(single, self.alice)
        self.assertIsNone(batched)


class AssumedSteamIdWriteTests(TestCase):
    """Persisting a Gate 0 answer. Writes assumed_steam_id, never steam_id."""

    STEAM = "76561198000000301"

    def setUp(self):
        self.alice = Profile.objects.create(discord="wralice", discord_id="811")
        self.bob = Profile.objects.create(discord="wrbob", discord_id="812")

    def test_it_writes_the_assumed_field_and_not_the_verified_one(self):
        self.assertEqual(assign_assumed_steam_ids([(self.alice.pk, self.STEAM)]), 1)
        self.alice.refresh_from_db()
        self.assertEqual(self.alice.assumed_steam_id, self.STEAM)
        self.assertIsNone(self.alice.steam_id)

    def test_reassigning_an_id_releases_the_previous_holder(self):
        """assumed_steam_id is unique=True, so without the release this raises
        IntegrityError -- inside a Discord interaction, where an unhandled
        exception is a 500 rather than a message."""
        assign_assumed_steam_ids([(self.alice.pk, self.STEAM)])
        assign_assumed_steam_ids([(self.bob.pk, self.STEAM)])

        self.alice.refresh_from_db()
        self.bob.refresh_from_db()
        self.assertIsNone(self.alice.assumed_steam_id)
        self.assertEqual(self.bob.assumed_steam_id, self.STEAM)

    def test_an_over_long_id_is_refused(self):
        """player_steam_id is cleaned to 100 chars but the column holds 17.
        SQLite stores the overflow silently, so this asserts the REJECTION --
        production is PostgreSQL, which would raise DataError instead."""
        self.assertFalse(is_plausible_steam_id("7" * 40))
        self.assertEqual(assign_assumed_steam_ids([(self.alice.pk, "7" * 40)]), 0)
        self.alice.refresh_from_db()
        self.assertIsNone(self.alice.assumed_steam_id)

    def test_a_non_numeric_id_is_refused(self):
        self.assertFalse(is_plausible_steam_id("abcdefghijklmnopq"))
        self.assertEqual(
            assign_assumed_steam_ids([(self.alice.pk, "abcdefghijklmnopq")]), 0)

    def test_one_id_cannot_land_on_two_profiles(self):
        """A mis-click, and a uniqueness breach if it went through."""
        assign_assumed_steam_ids([(self.alice.pk, self.STEAM),
                                  (self.bob.pk, self.STEAM)])
        holders = Profile.objects.filter(assumed_steam_id=self.STEAM).count()
        self.assertEqual(holders, 1)

    def test_it_saves_with_update_fields(self):
        """Not an optimisation: a bare save() re-derives display_name and runs
        Profile.save()'s avatar-deletion branch."""
        with mock.patch.object(Profile, "save", autospec=True) as saved:
            assign_assumed_steam_ids([(self.alice.pk, self.STEAM)])
        self.assertTrue(saved.called)
        self.assertEqual(saved.call_args.kwargs.get("update_fields"),
                         ["assumed_steam_id"])


# ---------------------------------------------------------------------------
# Match.save() re-arms the reminders when the scheduled time moves -- i.e. it
# deletes the MatchReminderSent rows, so the sweep announces the NEW time.
#
# Every real caller passes update_fields=["scheduled_time"], so these tests go
# through the REAL call shape and assert against stored rows, never the
# in-memory instance (which would pass even if nothing reached the database).
# ---------------------------------------------------------------------------
class RoundMatchesUrlTests(TestCase):
    """Round/Match/MatchSeries agree on where a round's matches live.

    Round.get_matches_url() knew only two of the four tournament layouts, which
    did NOT 404 -- it silently rendered the wrong page, because
    round_matches_page resolves its stage with get_single_stage() and in simple
    mode both the hidden stage and the round exist. The first two tests here are
    those regressions; the rest pin the delegation that keeps one copy of the
    branching.
    """

    def _layout(self, *, use_stages, use_rounds):
        """A tournament/stage/round/series in one of the four layouts."""
        tournament = Tournament.objects.create(
            name=f"T {use_stages}-{use_rounds}", use_stages=use_stages)
        stage = Stage.objects.create(tournament=tournament, name="S1", order=1,
                                     use_rounds=use_rounds)
        round_obj = Round.objects.create(stage=stage, round_number=1)
        series = MatchSeries.objects.create(round=round_obj, number_of_games=1)
        return tournament, stage, round_obj, series

    def test_simple_matches_mode_uses_the_tournament_page(self):
        """No stages + a hidden stage with no rounds. Previously returned a
        round-scoped URL, leaking a round the layout says does not exist."""
        tournament, _stage, round_obj, _series = self._layout(
            use_stages=False, use_rounds=False)
        self.assertTrue(tournament._is_simple_matches_mode())
        self.assertEqual(
            round_obj.get_matches_url(),
            reverse('tournament-matches-page', kwargs={'slug': tournament.slug}))

    def test_a_stage_without_rounds_uses_the_stage_page(self):
        """Previously returned a round_slug for a round the stage never shows."""
        tournament, stage, round_obj, _series = self._layout(
            use_stages=True, use_rounds=False)
        self.assertEqual(
            round_obj.get_matches_url(),
            reverse('stage-matches-page', kwargs={
                'tournament_slug': tournament.slug, 'stage_slug': stage.slug}))

    def test_a_tournament_without_stages_uses_the_simple_round_page(self):
        tournament, _stage, round_obj, _series = self._layout(
            use_stages=False, use_rounds=True)
        self.assertEqual(
            round_obj.get_matches_url(),
            reverse('round-matches-simple', kwargs={
                'tournament_slug': tournament.slug, 'round_slug': round_obj.slug}))

    def test_the_full_hierarchy_uses_the_round_page(self):
        tournament, stage, round_obj, _series = self._layout(
            use_stages=True, use_rounds=True)
        self.assertEqual(
            round_obj.get_matches_url(),
            reverse('round-matches-page', kwargs={
                'tournament_slug': tournament.slug, 'stage_slug': stage.slug,
                'round_slug': round_obj.slug}))

    def test_a_stageless_round_does_not_raise(self):
        """Round.stage is nullable, which is why get_tournament() exists. The old
        self.stage.tournament raised AttributeError here."""
        tournament = Tournament.objects.create(name="Stageless", use_stages=False)
        round_obj = Round.objects.create(round_number=1, tournament=tournament)
        self.assertTrue(round_obj.get_matches_url())   # must not raise

    def test_match_and_round_agree_in_every_layout(self):
        """Match.get_matches_url() defers to the round, so the two cannot drift."""
        for use_stages in (False, True):
            for use_rounds in (False, True):
                with self.subTest(use_stages=use_stages, use_rounds=use_rounds):
                    _t, _s, round_obj, series = self._layout(
                        use_stages=use_stages, use_rounds=use_rounds)
                    match = Match.objects.create(round=round_obj, series=series)
                    self.assertEqual(match.get_matches_url(),
                                     round_obj.get_matches_url())

    def test_a_series_url_is_its_rounds_url(self):
        _t, _s, round_obj, series = self._layout(use_stages=True, use_rounds=True)
        Match.objects.create(round=round_obj, series=series)
        self.assertEqual(series.get_matches_url(), round_obj.get_matches_url())

    def test_a_series_with_no_matches_still_has_a_url(self):
        """A bye, or a bracket slot nobody is drawn into. Going through a
        representative Match would answer None for exactly these."""
        _t, _s, round_obj, series = self._layout(use_stages=True, use_rounds=True)
        self.assertFalse(series.matches.exists())
        self.assertEqual(series.get_matches_url(), round_obj.get_matches_url())


class MatchReminderResetTests(TestCase):

    def setUp(self):
        self.tournament = Tournament.objects.create(name="Reset Tournament")
        self.stage = Stage.objects.create(
            tournament=self.tournament, name="Stage 1", order=1)
        self.round = Round.objects.create(stage=self.stage, round_number=1)
        self.group = PlayerGroup.objects.create(
            round=self.round, group_number=1, name="Group A")
        self.series = MatchSeries.objects.create(
            round=self.round, player_group=self.group, number_of_games=1)
        self.reminder = ScheduledGameReminder.objects.create(
            tournament=self.tournament, match_reminder_minutes=60)
        self.start = timezone.now() + timedelta(hours=2)
        self.match = Match.objects.create(
            round=self.round, series=self.series, scheduled_time=self.start)
        self._mark_reminded()

    def _mark_reminded(self):
        """Claim it the way the sweep does."""
        self.sent_at = timezone.now()
        MatchReminderSent.objects.create(
            match=self.match, reminder=self.reminder, sent_at=self.sent_at)
        self.match.refresh_from_db()

    def _stored(self):
        return MatchReminderSent.objects.filter(match=self.match).count()

    def test_rescheduling_rearms_the_reminder(self):
        self.match.scheduled_time = self.start + timedelta(hours=1)
        self.match.save(update_fields=["scheduled_time"])
        self.assertEqual(self._stored(), 0)

    def test_clearing_the_time_rearms_the_reminder(self):
        """The /schedule clear path."""
        self.match.scheduled_time = None
        self.match.save(update_fields=["scheduled_time"])
        self.assertEqual(self._stored(), 0)

    def test_saving_an_unchanged_time_keeps_the_claim(self):
        """Otherwise any unrelated save would re-send a reminder already given."""
        self.match.name = "Renamed"
        self.match.save(update_fields=["name"])
        self.assertEqual(self._stored(), 1)

    def test_a_full_save_also_rearms(self):
        """A bare save() passes no update_fields at all -- it can still move the
        time, so it must not be skipped by the update_fields guard."""
        self.match.scheduled_time = self.start + timedelta(hours=3)
        self.match.save()
        self.assertEqual(self._stored(), 0)

    def test_a_save_that_cannot_move_the_time_costs_no_extra_query(self):
        """The guard is `scheduled_time in update_fields`: a save that does not
        write that column cannot need a re-arm, so it must not pay for the
        lookup. (Only the UPDATE itself.)"""
        match = Match.objects.get(pk=self.match.pk)
        match.name = "Renamed"
        with self.assertNumQueries(1):
            match.save(update_fields=["name"])

    def test_rearming_costs_nothing_when_there_is_nothing_to_clear(self):
        """A match that was never reminded still reschedules cleanly -- the
        DELETE simply matches no rows."""
        MatchReminderSent.objects.all().delete()
        match = Match.objects.get(pk=self.match.pk)
        match.scheduled_time = self.start + timedelta(hours=4)
        match.save(update_fields=["scheduled_time"])
        self.assertEqual(self._stored(), 0)

    def test_a_rescheduled_match_is_reminded_again(self):
        """End to end: the reset is only worth anything if the sweep then picks
        the match back up and announces the NEW time."""
        from the_databot import tasks
        from the_gatehouse.models import DiscordGuild

        guild = DiscordGuild.objects.create(
            guild_id="900300", name="Reset Guild", bot_member=True)
        self.tournament.guild = guild
        self.tournament.save(update_fields=["guild"])
        self.group.discord_thread = "https://discord.com/channels/900300/4242"
        self.group.save(update_fields=["discord_thread"])

        # Move it into the window; the setUp claim must not suppress this.
        # +35, not +30: the target moment (scheduled - the 60m lead) then
        # lands at now-25, with margin inside the sweep's catch-up window
        # rather than sitting exactly on its boundary.
        new_time = timezone.now() + timedelta(minutes=35)
        self.match.scheduled_time = new_time
        self.match.save(update_fields=["scheduled_time"])

        with mock.patch.object(tasks.post_channel_message_task, "delay") as delay:
            tasks.remind_upcoming_matches()
        self.assertEqual(delay.call_count, 1)
        self.assertIn(f"<t:{int(new_time.timestamp())}:", delay.call_args.args[1])


class ImportBoxScoreSourceTests(TestCase):
    """`import_box_score` accepts a .json upload OR pasted text.

    Both doorways share every check below the parse -- the mode/permission logic
    especially, which the view's own docstring warns is what stops this endpoint
    becoming a way to read a tournament's roster from a game you may not record.
    Before this pair of doorways existed the view had NO test coverage at all, so
    these also pin the file path.
    """

    def setUp(self):
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)
        super().setUp()

        self.user = User.objects.create_user(username="importer", password="x")
        self.profile = self.user.profile
        self.profile.discord = "importer"
        self.profile.group = "P"
        self.profile.player_onboard = True
        self.profile.save()

        self.faction = Faction.objects.create(
            title="Marquise", type="M", reach=10, animal="cat",
            designer=self.profile)
        self.client.force_login(self.user)

    DOC = {"participants": [
        {"turn_order": 1, "faction": "marquise",
         "turns": [{"turn": 1, "score": 3}, {"turn": 2, "score": 7}]},
    ]}

    def _post(self, **data):
        return self.client.post(reverse('import-box-score'), data=data)

    def _as_file(self, doc):
        return SimpleUploadedFile(
            "game.json", json.dumps(doc).encode(), content_type="application/json")

    # ── the two doorways agree ──

    def test_pasted_text_resolves_like_the_same_file(self):
        """THE requirement: a second doorway, not a second importer."""
        pasted = self._post(box_score_text=json.dumps(self.DOC))
        uploaded = self._post(box_score_file=self._as_file(self.DOC))

        self.assertEqual(pasted.status_code, 200)
        self.assertEqual(uploaded.status_code, 200)
        self.assertTrue(pasted.json()['ok'])
        self.assertEqual(pasted.json(), uploaded.json())

    def test_a_file_wins_when_both_are_sent(self):
        """Documented precedence, so a stale textarea can't override the file the
        user just picked."""
        other = {"participants": [
            {"turn_order": 1, "turns": [{"turn": 1, "score": 99}]}]}
        response = self._post(box_score_file=self._as_file(self.DOC),
                              box_score_text=json.dumps(other))
        self.assertEqual(response.status_code, 200)
        cells = response.json()['participants'][0]['cells']
        self.assertNotIn(99, [c['value'] for c in cells])

    def test_house_rules_from_a_thread_game_are_noted_as_ignored(self):
        """An LFG game gets its details from the thread, so a file's house rules
        are dropped -- and said to be, like its map or hirelings."""
        thread = LFGThread.objects.create(thread_id="import-hr-thread")
        thread.players.set([self.profile])
        doc = dict(self.DOC, houserules=["rowdy-riverboats"])
        response = self._post(box_score_text=json.dumps(doc), lfg_id=thread.pk)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any('were ignored' in n for n in response.json()['notes']))

    # ── refusals ──

    def test_neither_source_is_refused(self):
        response = self._post()
        self.assertEqual(response.status_code, 400)
        self.assertIn("choose a file", response.json()['error'])

    def test_whitespace_only_text_is_refused(self):
        response = self._post(box_score_text="   \n  ")
        self.assertEqual(response.status_code, 400)
        self.assertIn("choose a file", response.json()['error'])

    def test_oversized_text_is_refused(self):
        response = self._post(box_score_text="x" * (512 * 1024 + 1))
        self.assertEqual(response.status_code, 400)
        self.assertIn("too large", response.json()['error'])

    def test_the_text_cap_is_measured_in_bytes(self):
        """Characters would let a multi-byte paste past the file threshold."""
        # Just under the cap in characters, comfortably over it in UTF-8 bytes.
        response = self._post(box_score_text="é" * (512 * 1024 - 10))
        self.assertEqual(response.status_code, 400)
        self.assertIn("too large", response.json()['error'])

    def test_malformed_text_reports_the_parser_error(self):
        response = self._post(box_score_text="{not json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("JSON", response.json()['error'])

    def test_malformed_text_and_file_report_the_same_thing(self):
        pasted = self._post(box_score_text="{not json")
        uploaded = self._post(box_score_file=SimpleUploadedFile(
            "game.json", b"{not json", content_type="application/json"))
        self.assertEqual(pasted.json()['error'], uploaded.json()['error'])

    # ── permissions are not bypassed by the new doorway ──

    def test_pasted_text_still_fails_the_match_permission_check(self):
        """The check that matters: the docstring warns this endpoint would
        otherwise leak a tournament's roster to someone who may not record it."""
        tournament = Tournament.objects.create(name="Cup", is_active=True)
        stage = Stage.objects.create(tournament=tournament, name="S1", order=1,
                                     is_active=True)
        round_obj = Round.objects.create(stage=stage, round_number=1,
                                         is_active=True)
        group = PlayerGroup.objects.create(round=round_obj, group_number=1,
                                           name="Group A")
        series = MatchSeries.objects.create(round=round_obj, player_group=group,
                                            number_of_games=1)
        match = Match.objects.create(round=round_obj, series=series)

        response = self._post(box_score_text=json.dumps(self.DOC),
                              match_id=match.id)
        self.assertEqual(response.status_code, 403)

    def test_an_anonymous_user_cannot_paste(self):
        self.client.logout()
        response = self._post(box_score_text=json.dumps(self.DOC))
        self.assertNotEqual(response.status_code, 200)


class GameDeleteUnwindsLFGThreadTests(TestCase):
    """Deleting a game must leave its LFG thread usable again.

    LFGThread.game is SET_NULL so the link clears itself, but `status` was only
    ever SET to RECORDED -- never cleared -- which stranded the thread with no
    game and a "recorded" status. /boxscore token then refused forever, and the
    cleanup sweep counted the thread as finished.

    Note the sibling receiver this mirrors (game_pre_delete_reevaluate_match,
    which resets a Match) has no tests of its own; these cover the LFG half only.
    """

    def setUp(self):
        self.designer = Profile.objects.create(discord="gddesigner",
                                               discord_id="7900")
        self.map = Map.objects.create(title="GD Map", slug="gd-map", clearings=12,
                                      designer=self.designer, official=True,
                                      status=StatusChoices.STABLE)
        self.deck = Deck.objects.create(title="GD Deck", slug="gd-deck",
                                        card_total=54, designer=self.designer,
                                        official=True,
                                        status=StatusChoices.STABLE)

    def _game(self, final=True):
        return Game.objects.create(map=self.map, deck=self.deck, final=final)

    def _thread(self, game, status, thread_id="gd-thread"):
        return LFGThread.objects.create(thread_id=thread_id, game=game,
                                        status=status)

    # ── the reported bug ──

    def test_deleting_a_recorded_game_reopens_its_thread(self):
        game = self._game()
        thread = self._thread(game, LFGThread.Status.RECORDED)

        game.delete()

        thread.refresh_from_db()
        self.assertIsNone(thread.game_id)
        self.assertEqual(thread.status, LFGThread.Status.OPEN)

    def test_the_reset_bumps_last_activity(self):
        """Half the fix: the cleanup sweep keys its window off last_activity, so
        a stale value would keep the thread eligible for pruning."""
        game = self._game()
        thread = self._thread(game, LFGThread.Status.RECORDED)
        LFGThread.objects.filter(pk=thread.pk).update(
            last_activity=timezone.now() - timedelta(days=200))
        before = LFGThread.objects.get(pk=thread.pk).last_activity

        game.delete()

        thread.refresh_from_db()
        self.assertGreater(thread.last_activity, before)

    # ── what it must NOT touch ──

    def test_a_cancelled_thread_is_not_reopened(self):
        """CANCELLED records a human's decision, not a consequence of the game.

        Defensive: nothing in the codebase writes this status today (the cleanup
        sweep only reads it), so the test sets it by hand.
        """
        game = self._game()
        thread = self._thread(game, LFGThread.Status.CANCELLED)

        game.delete()

        thread.refresh_from_db()
        self.assertIsNone(thread.game_id)      # SET_NULL still applies
        self.assertEqual(thread.status, LFGThread.Status.CANCELLED)

    def test_deleting_a_draft_game_leaves_the_thread_open(self):
        """A save-progress draft links the thread but leaves it OPEN, so there is
        nothing to repair -- which is why the receiver filters on RECORDED."""
        game = self._game(final=False)
        thread = self._thread(game, LFGThread.Status.OPEN)

        game.delete()

        thread.refresh_from_db()
        self.assertIsNone(thread.game_id)
        self.assertEqual(thread.status, LFGThread.Status.OPEN)

    def test_deleting_a_game_with_no_thread_does_not_raise(self):
        self._game().delete()          # must not raise
        self.assertEqual(Game.objects.count(), 0)

    # ── the second consequence ──

    def test_the_cleanup_sweep_no_longer_treats_it_as_finished(self):
        """A RECORDED thread is pruned after recorded_after_days (30); an OPEN one
        only after stale_after_days (180). A thread whose game was deleted is an
        active game again and must get the long window."""
        from the_databot.tasks import cleanup_stale_lfg_threads

        game = self._game()
        thread = self._thread(game, LFGThread.Status.RECORDED)
        # Old enough for the "done" window, nowhere near the "abandoned" one.
        LFGThread.objects.filter(pk=thread.pk).update(
            last_activity=timezone.now() - timedelta(days=60))
        self.assertEqual(cleanup_stale_lfg_threads(dry_run=True), 1)

        game.delete()

        self.assertEqual(cleanup_stale_lfg_threads(dry_run=True), 0)


class TournamentAvailabilityPageTests(_AvailabilityFixtureMixin, TestCase):
    """series/<slug>/availability/compare/ -- the compare page with a roster the
    tournament's host or moderators pick, via search / add / remove."""

    def setUp(self):
        super().setUp()
        self.url = reverse('tournament-availability', kwargs={'slug': self.tournament.slug})
        self.week_url = reverse('tournament-availability-week-data',
                                kwargs={'slug': self.tournament.slug})
        self.search_url = reverse('tournament-availability-search',
                                  kwargs={'slug': self.tournament.slug})
        self.host = self._onboarded("host")
        self.tournament.designer = self.host
        self.tournament.save(update_fields=["designer"])

    def _onboarded(self, username):
        user = User.objects.create_user(username=username, password="x")
        profile = user.profile
        profile.group = Profile.GroupChoices.PLAYER
        profile.player_onboard = True
        profile.save()
        return profile

    def _login(self, profile):
        self.client.force_login(profile.user)

    def _outsider(self, name="outsider"):
        """A profile with hours but no TournamentPlayer in this tournament."""
        profile = self._onboarded(name)
        # A display name distinct from the slug: the slug legitimately appears in
        # the requested URL (og:url), the name must not appear anywhere.
        profile.display_name = f"{name} Secret Name"
        profile.save(update_fields=["display_name"])
        PlayerSchedule.objects.create(
            profile=profile, available_hours=self.A_HOURS)
        return profile

    # ── access ───────────────────────────────────────────────────────────────
    def test_host_moderator_and_admin_can_open_it(self):
        mod = self._onboarded("mod")
        self.tournament.moderators.add(mod)
        admin = self._onboarded("site_admin")
        admin.group = Profile.GroupChoices.ADMIN
        admin.save(update_fields=["group"])
        for profile in (self.host, mod, admin):
            with self.subTest(profile=profile.user.username):
                self._login(profile)
                self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_a_plain_tournament_player_is_refused_everywhere(self):
        tp = self._player("plain", hours=self.A_HOURS)
        tp.profile.group = Profile.GroupChoices.PLAYER
        tp.profile.player_onboard = True
        tp.profile.save()
        self._login(tp.profile)
        for url in (self.url, self.week_url, self.search_url):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)

    # ── roster ───────────────────────────────────────────────────────────────
    def test_an_empty_roster_still_renders_the_search(self):
        self._login(self.host)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['player_count'], 0)
        self.assertContains(response, 'id="player-search"')
        self.assertContains(response, 'id="player-empty"')
        self.assertNotContains(response, "There are no players to compare yet")

    def test_players_outside_the_tournament_are_dropped(self):
        a = self._player("in_a", hours=self.A_HOURS)
        outsider = self._outsider()
        self._login(self.host)
        players = f"{a.profile.slug},{outsider.slug},no-such-slug"

        response = self.client.get(self.url, {'players': players})
        self.assertEqual([p['profile'].id for p in response.context['players']],
                         [a.profile_id])
        self.assertNotIn(str(outsider.id), response.context['player_hours_json'])
        self.assertNotContains(response, outsider.display_name)
        self.assertNotIn(str(outsider.id), response.context['player_names_json'])
        self.assertEqual(response.context['roster_slugs'], [a.profile.slug])
        self.assertEqual(response.context['dropped_count'], 2)
        self.assertIn("left out", response.context['dropped_label'])

        data = self.client.get(self.week_url, {'players': players}).json()
        self.assertEqual(data['roster_slugs'], [a.profile.slug])
        self.assertEqual(data['dropped_count'], 2)
        self.assertNotIn(str(outsider.id), data['player_hours_json'])

    def test_week_data_redraws_the_list_with_remove_buttons(self):
        a = self._player("wd_a", hours=self.A_HOURS)
        b = self._player("wd_b", hours=self.B_HOURS)
        self._login(self.host)
        data = self.client.get(
            self.week_url, {'players': f"{a.profile.slug},{b.profile.slug}"}).json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['player_count'], 2)
        self.assertEqual(data['player_count_label'], "2 Players")
        for tp in (a, b):
            self.assertIn(f'data-remove-player="{tp.profile.slug}"',
                          data['player_list_html'])

    # ── search ───────────────────────────────────────────────────────────────
    def test_search_covers_every_status_and_skips_the_roster(self):
        reg = self._player("srch_reg")
        wait = self._player("srch_wait")
        elim = self._player("srch_elim")
        TournamentPlayer.objects.filter(pk=wait.pk).update(
            status=TournamentPlayer.StatusChoices.WAITLIST)
        TournamentPlayer.objects.filter(pk=elim.pk).update(
            status=TournamentPlayer.StatusChoices.ELIMINATED)
        outsider = self._outsider("srch_out")
        self._login(self.host)

        response = self.client.get(
            self.search_url, {'q': 'srch', 'exclude': reg.profile.slug})
        html = response.content.decode()
        self.assertNotIn(f'data-add-player="{reg.profile.slug}"', html)
        self.assertIn(f'data-add-player="{wait.profile.slug}"', html)
        self.assertIn(f'data-add-player="{elim.profile.slug}"', html)
        self.assertNotIn(f'data-add-player="{outsider.slug}"', html)
        # The compare variant of the shared card: a +, never the trash button.
        self.assertNotIn("bi-trash", html)

    def test_an_empty_search_lists_players_and_skips_null_slugs(self):
        a = self._player("empty_a")
        nameless = self._player("empty_b")
        Profile.objects.filter(pk=nameless.profile_id).update(slug=None)
        self._login(self.host)
        html = self.client.get(self.search_url).content.decode()
        self.assertIn(f'data-add-player="{a.profile.slug}"', html)
        self.assertNotIn('data-add-player="None"', html)

    def test_players_sort_by_timezone_then_name(self):
        """West to east by UTC offset, then alphabetically; no timezone last.
        Hours play no part, so the list doesn't reshuffle between weeks."""
        rows = [
            ("tz_tokyo", "Asia/Tokyo", self.A_HOURS),
            ("tz_ny_b", "America/New_York", self.C_HOURS),
            ("tz_none", None, self.B_HOURS),
            ("tz_la", "America/Los_Angeles", []),
            ("tz_ny_a", "America/New_York", self.A_HOURS),
        ]
        slugs = []
        for name, tz, hours in rows:
            tp = self._player(name, hours=hours)
            Profile.objects.filter(pk=tp.profile_id).update(
                timezone=tz, display_name=name)
            slugs.append(tp.profile.slug)
        self._login(self.host)
        response = self.client.get(self.url, {'players': ','.join(slugs)})
        self.assertEqual(
            [p['profile'].display_name for p in response.context['players']],
            ["tz_la", "tz_ny_a", "tz_ny_b", "tz_tokyo", "tz_none"])

    def test_scheduled_games_show_but_there_is_no_this_game(self):
        """No match is being compared here, so every scheduled match in the
        tournament is a "Scheduled Game" and this_game is empty."""
        a = self._player("tg_tour", hours=self.A_HOURS)
        series = MatchSeries.objects.create(round=self.round)
        MatchSeat.objects.create(
            series=series, seat_number=1,
            stage_participant=StageParticipant.objects.get(stage=self.stage, tournament_player=a))
        from the_gatehouse.services.availability import week_start_for
        week = week_start_for(timezone.now().date())
        Match.objects.create(
            round=self.round, series=series,
            scheduled_time=timezone.make_aware(
                datetime.combine(week + timedelta(days=2), datetime.min.time()),
                dt_timezone.utc) + timedelta(hours=18))
        self._login(self.host)
        response = self.client.get(self.url, {'players': a.profile.slug})
        self.assertEqual(response.context['this_game_json'], [])
        self.assertIn(str(a.profile_id), response.context['player_games_json'])

    def test_search_shows_only_the_top_two(self):
        for name in ("top_a", "top_b", "top_c"):
            self._player(name)
        self._login(self.host)
        html = self.client.get(self.search_url, {'q': 'top_'}).content.decode()
        self.assertEqual(html.count('data-add-player='), 2)

    # ── entry point ──────────────────────────────────────────────────────────
    def test_the_settings_hub_links_to_it(self):
        mod = self._onboarded("hub_mod")
        self.tournament.moderators.add(mod)
        hub = reverse('tournament-settings', kwargs={'slug': self.tournament.slug})
        for profile in (self.host, mod):
            with self.subTest(profile=profile.user.username):
                self._login(profile)
                self.assertContains(self.client.get(hub), self.url)


class MatchSeriesDisplayNameTests(TestCase):
    """MatchSeries.display_name replaced the stored MatchSeries.name, whose only
    writer was bye creation. A bye has no PlayerGroup, so its label comes from
    its one seat -- derived rather than snapshotted, so it follows renames."""

    def setUp(self):
        self.tournament = Tournament.objects.create(name="Bye T", use_stages=True)
        self.stage = Stage.objects.create(tournament=self.tournament, name="S1",
                                          order=1, use_rounds=True)
        self.round = Round.objects.create(
            stage=self.stage, round_number=1,
            grouping_status=Round.GroupingStatusChoices.FINALIZED)

    def _participant(self, discord, display_name):
        profile = Profile.objects.create(discord=discord, display_name=display_name)
        tp = TournamentPlayer.objects.create(profile=profile,
                                             tournament=self.tournament)
        sp = StageParticipant.objects.create(stage=self.stage, tournament_player=tp)
        return profile, tp, sp

    def _bracket_with_one_bye(self):
        """One grouped pair plus one ungrouped participant, who gets the bye."""
        group = PlayerGroup.objects.create(round=self.round, group_number=1,
                                           name="Group A")
        for i in range(2):
            _p, tp, _sp = self._participant(f"grouped{i}", f"Grouped {i}")
            group.tournament_players.add(tp)
        profile, _tp, sp = self._participant("byeplayer", "Bye Player")
        from the_warroom.services.bracket import BracketService
        BracketService.generate_round_bracket(self.round, create_byes=True)
        return MatchSeries.objects.get(round=self.round, is_bye=True), profile, sp

    def test_bye_is_named_after_its_player(self):
        bye, _profile, sp = self._bracket_with_one_bye()
        self.assertEqual(bye.display_name, "Bye Player")
        self.assertEqual(str(bye), "Bye Player")
        self.assertEqual(bye.matchseat_set.count(), 1)
        self.assertEqual(list(bye.winners.all()), [sp])

    def test_bye_name_follows_a_rename(self):
        bye, profile, _sp = self._bracket_with_one_bye()
        profile.display_name = "Renamed"
        profile.save(update_fields=["display_name"])
        self.assertEqual(MatchSeries.objects.get(pk=bye.pk).display_name, "Renamed")

    def test_grouped_series_uses_the_group_name(self):
        group = PlayerGroup.objects.create(round=self.round, group_number=3,
                                           name="Table Three")
        series = MatchSeries.objects.create(round=self.round, player_group=group)
        self.assertEqual(series.display_name, "Table Three")
        group.name = ""
        group.save(update_fields=["name"])
        self.assertEqual(MatchSeries.objects.get(pk=series.pk).display_name, "Group 3")

    def test_unnamed_series_falls_back_in_str(self):
        series = MatchSeries.objects.create(round=self.round)
        self.assertEqual(series.display_name, "")
        self.assertEqual(str(series), f"Series {series.id} in Round 1")

    def test_prefetched_bye_names_cost_no_queries(self):
        self._bracket_with_one_bye()
        byes = list(MatchSeries.objects.filter(round=self.round, is_bye=True)
                    .prefetch_related(
                        'matchseat_set__stage_participant__tournament_player__profile'))
        with self.assertNumQueries(0):
            self.assertEqual([b.display_name for b in byes], ["Bye Player"])

    def test_series_json_carries_the_bye_name(self):
        from the_warroom.views import _build_series_response
        bye, _profile, _sp = self._bracket_with_one_bye()
        self.assertEqual(_build_series_response(bye)['name'], "Bye Player")


class PersonalBoxScoreTests(TestCase):
    """A personal (site-only) box score token, from upload to recorded game.

    No Discord anywhere: the upload stages onto a site-only thread, a fully
    matched box score auto-records, and anything else waits for the owner to
    finish it on the record form -- which stands in for the Discord gates.
    """

    ALICE_STEAM = '76561198000044401'
    BOB_STEAM = '76561198000044402'
    CAROL_STEAM = '76561198000044403'

    def setUp(self):
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        self.user = User.objects.create_user(username='pbowner', password='x')
        self.owner = self.user.profile
        self.owner.discord = 'pbowner'
        self.owner.group = Profile.GroupChoices.PLAYER
        self.owner.player_onboard = True
        self.owner.save()

        self.alice = Profile.objects.create(
            discord='pbalice', display_name='Alice', steam_id=self.ALICE_STEAM,
            group=Profile.GroupChoices.PLAYER, player_onboard=True)
        self.bob = Profile.objects.create(
            discord='pbbob', display_name='Bob', steam_id=self.BOB_STEAM,
            group=Profile.GroupChoices.PLAYER, player_onboard=True)
        # No Steam id at all: the file can't match her, so she is someone the
        # owner picks for a blank seat.
        self.carol = Profile.objects.create(
            discord='pbcarol', display_name='Carol',
            group=Profile.GroupChoices.PLAYER, player_onboard=True)

        d = self.owner
        self.map = Map.objects.create(title='PB Map', slug='pb-map', clearings=12,
                                      designer=d, official=True,
                                      status=StatusChoices.STABLE)
        self.deck = Deck.objects.create(title='PB Deck', slug='pb-deck', card_total=54,
                                        designer=d, official=True,
                                        status=StatusChoices.STABLE)
        self.fox = Faction.objects.create(
            title='PB Fox', slug='pb-fox', animal='Fox', designer=d,
            status=StatusChoices.STABLE, official=True,
            component='Faction', type=Faction.TypeChoices.MILITANT)
        self.bird = Faction.objects.create(
            title='PB Bird', slug='pb-bird', animal='Bird', designer=d,
            status=StatusChoices.STABLE, official=True,
            component='Faction', type=Faction.TypeChoices.MILITANT)

    # ── helpers ──

    def _doc(self, second_steam=None, second_name='pbbob', map_deck=True):
        doc = {'participants': [
            {'turn_order': 1, 'player': 'pbalice',
             'player_steam_id': self.ALICE_STEAM, 'faction': self.fox.slug,
             'tournament_score': 1,
             'turns': [{'turn': t, 'score': t * 10} for t in range(1, 4)]},
            {'turn_order': 2, 'player': second_name,
             'player_steam_id': second_steam or self.BOB_STEAM,
             'faction': self.bird.slug, 'tournament_score': 0,
             'turns': [{'turn': t, 'score': t * 7} for t in range(1, 4)]},
        ]}
        if map_deck:
            doc.update(board_map=self.map.slug, deck=self.deck.slug)
        return doc

    def _upload(self, doc, raw=None):
        """POST to the TTS endpoint with every Discord path patched. Returns
        (response, token, mocks) -- the mocks are there to prove nothing was
        posted to Discord."""
        if raw is None:
            token, raw = BoxScoreUploadToken.issue_personal(self.owner)
        else:
            token = None
        svc = 'the_warroom.services.game_recording.'
        di = 'the_databot.discord_interactions.'
        with mock.patch(di + 'record_lfg_components_task.delay'), \
                mock.patch(di + 'post_boxscore_result_task.delay') as result_post, \
                mock.patch(di + 'post_boxscore_prompt_task.delay') as prompt_post, \
                mock.patch(svc + 'post_channel_message_task') as thread_post, \
                mock.patch(svc + 'edit_channel_message_task') as edit_post, \
                mock.patch(svc + 'send_rich_discord_message_task'), \
                self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse('api-boxscore-upload'), data=json.dumps(doc),
                content_type='application/json',
                HTTP_AUTHORIZATION=f'Game-Token {raw}')
        discord = [result_post, prompt_post, thread_post.delay, edit_post.delay]
        return response, token, discord

    def _assert_no_discord(self, discord):
        for m in discord:
            m.assert_not_called()

    def _unmatched_upload(self):
        """An upload whose seat 2 is an unknown Steam id named 'Carol'."""
        response, token, discord = self._upload(
            self._doc(second_steam=self.CAROL_STEAM, second_name='Carol'))
        token.refresh_from_db()
        return response, token, discord

    # ── minting ──

    def test_issue_personal_makes_a_site_only_thread(self):
        token, raw = BoxScoreUploadToken.issue_personal(self.owner)
        thread = token.thread
        self.assertTrue(thread.personal)
        self.assertEqual(thread.host, self.owner)
        self.assertTrue(thread.thread_id.startswith('web-'))
        self.assertIsNone(thread.guild_id)
        self.assertEqual(token.token_hash, BoxScoreUploadToken.hash_token(raw))

    # ── a clean upload ──

    def test_a_clean_upload_auto_records_a_standalone_game(self):
        response, token, discord = self._upload(self._doc())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'applied')
        game = Game.objects.get()
        self.assertTrue(game.final)
        self.assertIsNone(game.round_id)
        # The owner records it although they did not play.
        self.assertEqual(game.recorder, self.owner)
        self.assertEqual({e.player for e in game.efforts.all()},
                         {self.alice, self.bob})
        thread = token.thread
        thread.refresh_from_db()
        self.assertEqual(thread.status, LFGThread.Status.RECORDED)
        self._assert_no_discord(discord)

    def test_map_and_deck_are_set_before_auto_record_runs(self):
        """The capture task is mocked out (as it is queued in production), so
        the game can only have its map/deck if _boxscore_apply set them itself."""
        self._upload(self._doc())
        game = Game.objects.get()
        self.assertEqual(game.map, self.map)
        self.assertEqual(game.deck, self.deck)

    # ── falling back to the record link ──

    def test_no_map_or_deck_falls_back_to_review(self):
        response, token, discord = self._upload(self._doc(map_deck=False))
        self.assertEqual(response.json()['status'], 'pending_confirmation')
        self.assertIn('boxscore-token', response.json()['message'])
        self.assertEqual(Game.objects.count(), 0)
        token.refresh_from_db()
        self.assertEqual(token.status, BoxScoreUploadToken.Status.APPLIED)
        self.assertIsNotNone(token.payload)
        self._assert_no_discord(discord)

    def test_a_failing_auto_record_falls_back_to_review(self):
        with mock.patch('the_databot.services.boxscore_autorecord._attempt',
                        side_effect=RuntimeError('boom')):
            response, _token, _ = self._upload(self._doc())
        self.assertEqual(response.json()['status'], 'pending_confirmation')
        self.assertEqual(Game.objects.count(), 0)

    def test_an_unmatched_player_waits_for_review(self):
        response, token, discord = self._unmatched_upload()
        self.assertEqual(response.json()['status'], 'pending_confirmation')
        self.assertIn('1 player', response.json()['message'])
        self.assertEqual(Game.objects.count(), 0)
        self.assertEqual(token.status, BoxScoreUploadToken.Status.APPLIED)
        seats = list(token.thread.seats.order_by('seat_number'))
        self.assertEqual([s.profile for s in seats], [self.alice, None])
        self.assertEqual(token.payload['seats'][1]['label'], 'Carol')
        self._assert_no_discord(discord)

    def test_an_unexpected_error_cancels_the_token_and_clears_its_payload(self):
        token, raw = BoxScoreUploadToken.issue_personal(self.owner)
        with mock.patch('the_databot.discord_interactions._boxscore_apply',
                        side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                self._upload(self._doc(), raw=raw)
        token.refresh_from_db()
        self.assertEqual(token.status, BoxScoreUploadToken.Status.CANCELLED)
        self.assertIsNone(token.payload)

    def test_a_used_personal_token_points_at_the_page(self):
        token, raw = BoxScoreUploadToken.issue_personal(self.owner)
        self._upload(self._doc(), raw=raw)
        response, _t, _ = self._upload(self._doc(), raw=raw)
        self.assertEqual(response.status_code, 401)
        self.assertIn('Box Score Token page', response.json()['message'])

    def test_a_personal_upload_is_never_restorable_in_discord(self):
        from the_databot import discord_interactions as di
        _r, token, _ = self._unmatched_upload()
        BoxScoreUploadToken.objects.filter(pk=token.pk).update(
            status=BoxScoreUploadToken.Status.CANCELLED)
        self.assertIsNone(di._boxscore_restorable(token.thread, self.owner))

    # ── the record form ──

    def _form_url(self, thread):
        return f"{reverse('record-game')}?lfg={thread.pk}"

    def test_the_form_offers_gate_zero_choices_for_a_blank_seat(self):
        _r, token, _ = self._unmatched_upload()
        self.client.force_login(self.user)
        response = self.client.get(self._form_url(token.thread))
        self.assertEqual(response.status_code, 200)
        forms = response.context['formset'].forms
        matched = set(forms[0].fields['player'].queryset)
        blank = set(forms[1].fields['player'].queryset)
        self.assertEqual(matched, {self.alice})
        # No verified Steam id, not already seated.
        self.assertIn(self.carol, blank)
        self.assertNotIn(self.alice, blank)
        self.assertNotIn(self.bob, blank)
        self.assertContains(response, 'Box score says: <strong>Carol</strong>')

    def test_someone_else_cannot_record_a_personal_upload(self):
        _r, token, _ = self._unmatched_upload()
        other = User.objects.create_user(username='pbother', password='x')
        other.profile.group = Profile.GroupChoices.PLAYER
        other.profile.player_onboard = True
        other.profile.save()
        self.client.force_login(other)
        response = self.client.get(self._form_url(token.thread))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('?lfg=', response.url)

    def _record_carol(self, thread):
        data = {
            'platform': 'Tabletop Simulator', 'type': 'Live',
            'map': self.map.pk, 'deck': self.deck.pk, 'final': 'True',
            'date_posted': '2026-01-01 12:00:00', 'lfg_id': thread.pk,
            'form-TOTAL_FORMS': '2', 'form-INITIAL_FORMS': '0',
            'form-MIN_NUM_FORMS': '0', 'form-MAX_NUM_FORMS': '1000',
            'form-0-player': self.alice.pk, 'form-0-faction': self.fox.pk,
            'form-0-score': '30', 'form-0-win': 'on',
            'form-1-player': self.carol.pk, 'form-1-faction': self.bird.pk,
            'form-1-score': '21',
        }
        svc = 'the_warroom.services.game_recording.'
        self.client.force_login(self.user)
        with mock.patch(svc + 'post_channel_message_task') as thread_post, \
                mock.patch(svc + 'edit_channel_message_task'), \
                mock.patch(svc + 'send_rich_discord_message_task'), \
                self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._form_url(thread), data)
        return response, thread_post

    def test_recording_learns_the_blank_seats_steam_id(self):
        _r, token, _ = self._unmatched_upload()
        response, thread_post = self._record_carol(token.thread)
        self.assertEqual(response.status_code, 302)
        game = Game.objects.get()
        self.assertEqual(game.recorder, self.owner)
        self.carol.refresh_from_db()
        self.assertEqual(self.carol.assumed_steam_id, self.CAROL_STEAM)
        # Carried onto the thread so a later edit validates.
        thread = token.thread
        thread.refresh_from_db()
        self.assertIn(self.carol, thread.players.all())
        self.assertEqual(thread.seats.get(seat_number=2).profile, self.carol)
        # Never posted to the synthetic thread id.
        thread_post.delay.assert_not_called()

        # ...and the next upload with her matches on its own.
        response, _t, _ = self._upload(
            self._doc(second_steam=self.CAROL_STEAM, second_name='Carol'))
        self.assertEqual(response.json()['status'], 'applied')

    def test_a_shared_steam_id_is_left_blank_and_never_learned(self):
        """Two seats on one unknown account. No gate runs on a personal thread,
        so both go in blank for the owner to fill -- and recording must not
        teach that account to whoever was picked."""
        doc = self._doc(second_steam=self.CAROL_STEAM, second_name='Carol')
        doc['participants'][0]['player_steam_id'] = self.CAROL_STEAM
        doc['participants'][0]['player'] = 'Carol'
        response, token, _ = self._upload(doc)
        self.assertEqual(response.json()['status'], 'pending_confirmation')
        thread = token.thread
        self.assertEqual(list(thread.seats.order_by('seat_number')
                              .values_list('profile_id', flat=True)), [None, None])

        # Both rows draw from the blank-seat pool, which leaves verified
        # players out -- so the owner and Carol, neither of whom is.
        data = {
            'platform': 'Tabletop Simulator', 'type': 'Live',
            'map': self.map.pk, 'deck': self.deck.pk, 'final': 'True',
            'date_posted': '2026-01-01 12:00:00', 'lfg_id': thread.pk,
            'form-TOTAL_FORMS': '2', 'form-INITIAL_FORMS': '0',
            'form-MIN_NUM_FORMS': '0', 'form-MAX_NUM_FORMS': '1000',
            'form-0-player': self.owner.pk, 'form-0-faction': self.fox.pk,
            'form-0-score': '30', 'form-0-win': 'on',
            'form-1-player': self.carol.pk, 'form-1-faction': self.bird.pk,
            'form-1-score': '21',
        }
        svc = 'the_warroom.services.game_recording.'
        self.client.force_login(self.user)
        with mock.patch(svc + 'post_channel_message_task'), \
                mock.patch(svc + 'edit_channel_message_task'), \
                mock.patch(svc + 'send_rich_discord_message_task'), \
                self.captureOnCommitCallbacks(execute=True):
            self.client.post(self._form_url(thread), data)
        self.assertEqual(Game.objects.count(), 1)
        for profile in (self.owner, self.carol):
            profile.refresh_from_db()
            self.assertIsNone(profile.assumed_steam_id)

    def test_a_shared_verified_account_still_offers_its_owner(self):
        """Alice's own account on two seats: both are blank, and the blank-seat
        pool (which leaves out verified players) must still offer Alice."""
        response, token, _ = self._upload(
            self._doc(second_steam=self.ALICE_STEAM, second_name='pbalice'))
        self.client.force_login(self.user)
        page = self.client.get(self._form_url(token.thread))
        forms = page.context['formset'].forms
        self.assertIn(self.alice, set(forms[0].fields['player'].queryset))
        self.assertIn(self.alice, set(forms[1].fields['player'].queryset))

    def test_recording_never_overwrites_an_existing_assumed_id(self):
        self.carol.assumed_steam_id = '76561198000044499'
        self.carol.save(update_fields=['assumed_steam_id'])
        _r, token, _ = self._unmatched_upload()
        self._record_carol(token.thread)
        self.assertEqual(Game.objects.count(), 1)
        self.carol.refresh_from_db()
        self.assertEqual(self.carol.assumed_steam_id, '76561198000044499')

    def test_editing_a_recorded_personal_game_still_validates(self):
        _r, token, _ = self._unmatched_upload()
        self._record_carol(token.thread)
        game = Game.objects.get()
        response = self.client.get(reverse('game-update', args=[game.id]))
        self.assertEqual(response.status_code, 200)
        forms = response.context['formset'].forms
        self.assertIn(self.carol, set(forms[1].fields['player'].queryset))


class DraftStatisticsTests(TestCase):
    """/statistics/drafting/: pick rate when offered, per seat and overall.

    Draft pools come from the real derivation (refresh_game_draft_options), so
    these also pin how the page reads that cache. The draft runs in reverse seat
    order: in a 4-player game seat 4 picks first from all five options, seat 1
    last from the final two (its pick plus the undrafted leftover).
    """

    def setUp(self):
        self.designer = Profile.objects.create(discord="dsdesigner")
        def faction(title, **kw):
            return Faction.objects.create(title=title, type="M", reach=5,
                                          animal=title.lower(), designer=self.designer, **kw)
        self.cats = faction("DS Cats")
        self.birds = faction("DS Birds")
        self.mice = faction("DS Mice")
        self.lizards = faction("DS Lizards")
        self.otters = faction("DS Otters")
        self.vb_faction = faction("Vagabond")
        self.ranger = Vagabond.objects.create(title="DS Ranger", animal="Raccoon",
                                              designer=self.designer)
        self.thief = Vagabond.objects.create(title="DS Thief", animal="Raccoon",
                                             designer=self.designer)
        self.players = [Profile.objects.create(discord=f"dsp{i}") for i in range(6)]

    def _game(self, picks, leftover, *, final=True, test_match=False, date=None,
              leftover_vagabond=None, winners=()):
        """A drafted game. `picks` lists (faction, vagabond) from seat 1 up;
        `winners` lists the winning seats (their win_share is then derived)."""
        from the_warroom.services.draft_service import refresh_game_draft_options
        from the_warroom.services.win_share_service import refresh_game_win_shares
        game = Game.objects.create(final=final, test_match=test_match,
                                   undrafted_faction=leftover,
                                   undrafted_vagabond=leftover_vagabond)
        for seat, (fac, vb) in enumerate(picks, start=1):
            Effort.objects.create(game=game, player=self.players[seat - 1],
                                  faction=fac, vagabond=vb, seat=seat,
                                  win=seat in winners)
        refresh_game_win_shares(game)
        Game.objects.filter(pk=game.pk).update(cached_player_count=len(picks))
        if date is not None:
            Game.objects.filter(pk=game.pk).update(date_posted=date)
        refresh_game_draft_options(game)
        return game

    def _four(self, **kw):
        # Seat 4 picks Cats first from all five; seat 1 is left Otters vs the
        # leftover Lizards and takes Otters.
        return self._game([(self.otters, None), (self.mice, None),
                           (self.birds, None), (self.cats, None)],
                          leftover=self.lizards, **kw)

    def _stats(self, player_count=4, games=None, **kw):
        from the_warroom.services.draft_stats import draft_pick_rates
        games = games if games is not None else Game.objects.filter(
            final=True, test_match=False, cached_player_count=player_count)
        return draft_pick_rates(games, player_count, **kw)

    def _row(self, rows, obj):
        return next(r for r in rows if r['object'].pk == obj.pk)

    def test_rates_per_seat_and_overall(self):
        self._four()
        stats = self._stats(min_offered=0)
        self.assertEqual(stats['seats'], [1, 2, 3, 4])
        self.assertEqual(stats['games_counted'], 1)

        cats = self._row(stats['factions'], self.cats)
        # Only seat 4 ever saw the Cats -- and took them.
        self.assertEqual(cats['seats'][3], {'taken': 1, 'offered': 1, 'rate': 1.0})
        # Never offered at seats 1-3: unknown, not 0%.
        self.assertIsNone(cats['seats'][0]['rate'])
        self.assertEqual(cats['overall'], {'taken': 1, 'offered': 1, 'rate': 1.0})

        # The leftover was offered to every seat and never taken...
        lizards = self._row(stats['factions'], self.lizards)
        self.assertEqual([c['offered'] for c in lizards['seats']], [1, 1, 1, 1])
        # ...but Overall is per GAME: in one draft, taken in none.
        self.assertEqual(lizards['overall'], {'taken': 0, 'offered': 1, 'rate': 0.0})

        # Otters: offered to all four seats, but it's one game, and seat 1 took
        # them -- so 1 of 1 games, not 1 of 4 seat offers.
        otters = self._row(stats['factions'], self.otters)
        self.assertEqual(sum(c['offered'] for c in otters['seats']), 4)
        self.assertEqual(otters['overall'], {'taken': 1, 'offered': 1, 'rate': 1.0})

    def test_overall_is_taken_games_over_drafted_games(self):
        """The example: taken in some games, left undrafted in the rest."""
        for _ in range(2):
            self._four()                    # Lizards left over
        self._game([(self.otters, None), (self.mice, None),
                    (self.birds, None), (self.lizards, None)], leftover=self.cats)
        stats = self._stats(min_offered=0)
        lizards = self._row(stats['factions'], self.lizards)
        self.assertEqual(lizards['overall'], {'taken': 1, 'offered': 3, 'rate': 1 / 3})

    def test_vagabonds_combine_into_one_row_and_split_in_their_own_table(self):
        self._game([(self.otters, None), (self.mice, None),
                    (self.birds, None), (self.vb_faction, self.ranger)], leftover=self.lizards)
        self._game([(self.otters, None), (self.mice, None),
                    (self.birds, None), (self.vb_faction, self.thief)], leftover=self.lizards)
        stats = self._stats(min_offered=0)

        vb_row = self._row(stats['factions'], self.vb_faction)
        self.assertEqual(vb_row['seats'][3], {'taken': 2, 'offered': 2, 'rate': 1.0})
        names = {r['object'].pk for r in stats['vagabonds']}
        self.assertEqual(names, {self.ranger.pk, self.thief.pk})
        self.assertEqual(self._row(stats['vagabonds'], self.ranger)['overall']['taken'], 1)

    def test_player_count_picks_the_games_and_the_columns(self):
        self._four()
        self._game([(self.otters, None), (self.mice, None), (self.birds, None)],
                   leftover=self.lizards)
        self.assertEqual(self._stats(4)['games_counted'], 1)
        three = self._stats(3)
        self.assertEqual(three['seats'], [1, 2, 3])
        self.assertEqual(three['games_counted'], 1)

    def test_undrafted_test_and_unfinished_games_contribute_nothing(self):
        Game.objects.create(final=True)                 # no undrafted faction
        self._four(test_match=True)
        self._four(final=False)
        self.assertEqual(self._stats()['games_counted'], 0)

    def test_low_samples_are_flagged_and_sorted_last(self):
        """The minimum counts GAMES a faction was in the draft."""
        self._four()
        self._game([(self.otters, None), (self.mice, None),
                    (self.birds, None), (self.lizards, None)], leftover=self.vb_faction)
        stats = self._stats(min_offered=2)
        # Cats: taken in their only draft (100%) -- one game, below the minimum.
        cats = self._row(stats['factions'], self.cats)
        self.assertTrue(cats['low_sample'])
        # Otters were in both drafts.
        self.assertFalse(self._row(stats['factions'], self.otters)['low_sample'])
        self.assertTrue(stats['factions'][-1]['low_sample'])
        self.assertFalse(stats['factions'][0]['low_sample'])

    def test_a_player_filter_keeps_only_their_own_seats(self):
        """Their picks and passes, not their opponents'."""
        self._four()
        seat_four = self.players[3]                     # took the Cats, first pick
        stats = self._stats(min_offered=0, player=seat_four)
        cats = self._row(stats['factions'], self.cats)
        self.assertEqual(cats['overall'], {'taken': 1, 'offered': 1, 'rate': 1.0})
        # Otters were in their pool too, and passed on.
        otters = self._row(stats['factions'], self.otters)
        self.assertEqual(otters['overall'], {'taken': 0, 'offered': 1, 'rate': 0.0})
        # Nothing from the other three seats.
        self.assertEqual([c['offered'] for c in otters['seats']], [0, 0, 0, 1])

    def test_win_rate_averages_win_share(self):
        """Cats: sole winner in one game, a loser in another -- 50% over 2."""
        self._four(winners=(4,))                          # Cats (seat 4) win alone
        self._game([(self.otters, None), (self.mice, None),
                    (self.birds, None), (self.cats, None)],
                   leftover=self.lizards, winners=(1,))   # Otters win; Cats lose
        stats = self._stats(min_offered=0)
        cats = self._row(stats['factions'], self.cats)
        self.assertEqual(cats['win_rate']['efforts'], 2)
        self.assertAlmostEqual(cats['win_rate']['rate'], 0.5)
        self.assertEqual(cats['win_rate']['percent'], 50)
        self.assertAlmostEqual(cats['win_rate']['wins'], 1.0)

    @override_settings(WIN_RATE_MODE='win_share')
    def test_a_shared_win_counts_as_a_share(self):
        self._four(winners=(1, 4))                        # Otters and Cats share it
        cats = self._row(self._stats(min_offered=0)['factions'], self.cats)
        self.assertAlmostEqual(cats['win_rate']['rate'], 0.5)
        self.assertAlmostEqual(cats['win_rate']['wins'], 0.5)
        # Shown as wins/played, the fractional share included.
        body = self._get(threshold=0).content.decode()
        self.assertIn("0.5/1", body)

    @override_settings(WIN_RATE_MODE='coalition')
    def test_win_rate_follows_coalition_mode(self):
        """Coalition mode: a co-op win is a full win each, a coalition half."""
        self._four(winners=(1, 4))                        # co-op: Otters and Cats
        cats = self._row(self._stats(min_offered=0)['factions'], self.cats)
        self.assertAlmostEqual(cats['win_rate']['rate'], 1.0)
        self.assertAlmostEqual(cats['win_rate']['wins'], 1)

        game = self._four(winners=(1, 4))                 # now a coalition
        effort = game.efforts.get(seat=1)
        effort.coalition_with = self.cats
        effort.save()                                     # sets game.coalition_win
        # ...and re-saves the game, whose player count a task would restore.
        Game.objects.filter(pk=game.pk).update(cached_player_count=4)
        cats = self._row(self._stats(min_offered=0)['factions'], self.cats)
        self.assertAlmostEqual(cats['win_rate']['wins'], 1.5)
        self.assertEqual(cats['win_rate']['percent'], 75)
        body = self._get(threshold=0).content.decode()
        self.assertIn("1.5/2", body)

    def test_an_only_undrafted_faction_has_no_win_rate(self):
        self._four(winners=(4,))
        lizards = self._row(self._stats(min_offered=0)['factions'], self.lizards)
        self.assertIsNone(lizards['win_rate']['rate'])
        self.assertEqual(lizards['win_rate']['efforts'], 0)

    def test_a_players_win_rate_is_only_their_efforts(self):
        self._four(winners=(4,))                          # players[3] wins with Cats
        self._game([(self.cats, None), (self.mice, None),
                    (self.birds, None), (self.otters, None)],
                   leftover=self.lizards, winners=(4,))   # players[0] loses with Cats
        stats = self._stats(min_offered=0, player=self.players[3])
        cats = self._row(stats['factions'], self.cats)
        self.assertEqual(cats['win_rate']['efforts'], 1)
        self.assertAlmostEqual(cats['win_rate']['rate'], 1.0)

    # ── the page ─────────────────────────────────────────────────────────────

    def _get(self, **params):
        from django.urls import reverse
        return self.client.get(reverse('draft-statistics'), params)

    def test_the_page_renders_the_tables(self):
        self._game([(self.otters, None), (self.mice, None),
                    (self.birds, None), (self.vb_faction, self.ranger)], leftover=self.lizards)
        response = self._get(threshold=0)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("Draft Statistics", body)
        self.assertIn("Seat 4", body)
        self.assertNotIn("Seat 5", body)
        self.assertIn("DS Ranger", body)            # the vagabond table
        self.assertEqual(response.context['player_count'], 4)

    def test_the_factions_filter_still_counts_through_the_subquery(self):
        """The filtered games reach the stats as a pk subquery."""
        self._four()
        self._game([(self.otters, None), (self.lizards, None),
                    (self.birds, None), (self.mice, None)], leftover=self.cats)
        response = self._get(factions=[self.cats.pk], threshold=0)
        # Cats are played in the first game and the undrafted leftover in the
        # second: both drafts include them.
        self.assertEqual(response.context['stats']['games_counted'], 2)

    def test_the_page_filters_to_one_players_picks(self):
        self._four()
        response = self._get(picker=self.players[3].slug, threshold=0)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['picker'], self.players[3])
        cats = next(r for r in response.context['stats']['factions']
                    if r['object'].pk == self.cats.pk)
        self.assertEqual(cats['overall']['offered'], 1)
        self.assertIn("Showing only", response.content.decode())

    def _games_counted(self, **params):
        return self._get(threshold=0, **params).context['stats']['games_counted']

    def test_the_content_filter_defaults_to_official_only(self):
        self._four()
        fan = self._game([(self.otters, None), (self.lizards, None),
                          (self.birds, None), (self.mice, None)], leftover=self.cats)
        Game.objects.exclude(pk=fan.pk).update(official=True)
        Game.objects.filter(pk=fan.pk).update(official=False)
        response = self._get(threshold=0)
        self.assertEqual(response.context['form']['official'].value(), 'true')
        self.assertEqual(response.context['stats']['games_counted'], 1)
        self.assertFalse(response.context['has_filters'])
        # "All Games" (an empty choice) is kept, not replaced by the default.
        self.assertEqual(self._games_counted(official=''), 2)

    def test_the_factions_filter_counts_drafts_where_it_was_left_over(self):
        """The fix: "in the draft", not just played. Lizards are the leftover."""
        self._four()
        self.assertEqual(self._games_counted(factions=[self.lizards.pk]), 1)

    def test_several_factions_must_all_be_in_the_draft(self):
        self._four()                                      # Cats played, Lizards left over
        self._game([(self.otters, None), (self.mice, None),
                    (self.birds, None), (self.lizards, None)], leftover=self.vb_faction)
        self.assertEqual(self._games_counted(factions=[self.cats.pk, self.lizards.pk]), 1)
        self.assertEqual(self._games_counted(factions=[self.otters.pk, self.lizards.pk]), 2)

    def test_the_vagabonds_filter_counts_an_undrafted_character(self):
        self._game([(self.otters, None), (self.mice, None),
                    (self.birds, None), (self.cats, None)],
                   leftover=self.vb_faction, leftover_vagabond=self.ranger)
        self.assertEqual(self._games_counted(vagabonds=[self.ranger.pk]), 1)
        self.assertEqual(self._games_counted(vagabonds=[self.thief.pk]), 0)

    def test_columns_run_overall_seats_then_win_rate(self):
        self._four(winners=(4,))
        body = self._get(threshold=0).content.decode()
        header = body[body.index('<thead>'):body.index('</thead>')]
        self.assertLess(header.index('Overall'), header.index('Seat 1'))
        self.assertLess(header.index('Seat 4'), header.index('Win Rate'))

    def test_the_empty_state(self):
        response = self._get()
        self.assertEqual(response.status_code, 200)
        self.assertIn("No draft data", response.content.decode())

    def test_a_bad_player_count_falls_back_instead_of_erroring(self):
        self._four()
        response = self._get(player_count="99")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['player_count'], 4)



class HiddenLevelNormalizationTests(TestCase):
    """With use_rounds / use_stages off the default round / stage is hidden and
    must be a pure pass-through: ACTIVE, active, undated, no overrides. Each
    test seeds a stale value a visible-era edit (or the old creation code)
    could have left behind."""

    def setUp(self):
        today = timezone.now().date()
        self.future = today + timedelta(days=7)
        self.past = today - timedelta(days=3)
        self.tournament = Tournament.objects.create(
            name="Hidden T", use_stages=True, min_players=4, default_format='')
        self.stage = Stage.objects.create(tournament=self.tournament, name="S1",
                                          order=1, start_date=self.future)
        self.round = Round.objects.create(stage=self.stage, round_number=1)
        # Seed stale values with a queryset update so no normalization runs.
        Round.objects.filter(pk=self.round.pk).update(
            start_date=self.future, end_date=self.future, is_active=False,
            status=CompetitionStatus.COMPLETED, min_players=3, game_threshold=9)

    def _assert_pass_through(self, obj):
        obj.refresh_from_db()
        self.assertIsNone(obj.start_date)
        self.assertIsNone(obj.end_date)
        self.assertTrue(obj.is_active)
        self.assertEqual(obj.status, CompetitionStatus.ACTIVE)
        self.assertIsNone(obj.min_players)
        self.assertIsNone(obj.game_threshold)

    def test_moving_stage_start_earlier_unblocks_hidden_round(self):
        """The original report: stage moved from 11/1 to 10/23, the hidden
        round kept 11/1 and blocked recording."""
        self.stage.start_date = self.past
        self.stage.save()
        self._assert_pass_through(self.round)
        self.assertTrue(Round.objects.is_available().filter(pk=self.round.pk).exists())

    def test_hidden_round_inherits_stage_settings(self):
        self.stage.min_players = 5
        self.stage.save()
        self.round.refresh_from_db()
        self.assertEqual(self.round.get_min_players(), 5)

    def test_disabling_rounds_normalizes_the_round(self):
        self.stage.use_rounds = True
        self.stage.save(update_fields=['use_rounds'])
        self.round.refresh_from_db()
        self.assertEqual(self.round.min_players, 3)  # visible: untouched

        self.stage.use_rounds = False
        self.stage.save(update_fields=['use_rounds'])
        self._assert_pass_through(self.round)

    def test_visible_round_is_untouched(self):
        self.stage.use_rounds = True
        self.stage.start_date = self.past
        self.stage.save()
        self.round.refresh_from_db()
        self.assertEqual(self.round.start_date, self.future)
        self.assertEqual(self.round.min_players, 3)
        self.assertFalse(self.round.is_active)

    def test_disabling_stages_normalizes_stage_and_its_hidden_round(self):
        Stage.objects.filter(pk=self.stage.pk).update(
            is_active=False, status=CompetitionStatus.COMPLETED, min_players=3,
            game_threshold=9, stage_format=FormatChoices.SINGLE_ELIM)
        self.tournament.use_stages = False
        self.tournament.save(update_fields=['use_stages'])
        self._assert_pass_through(self.stage)
        self.assertIsNone(self.stage.stage_format)
        self._assert_pass_through(self.round)

    def test_hidden_stage_follows_tournament_format(self):
        """Creation used to copy default_format into stage_format, so changing
        the tournament's format later never reached the bracket."""
        Stage.objects.filter(pk=self.stage.pk).update(stage_format=FormatChoices.SINGLE_ELIM)
        self.tournament.use_stages = False
        self.tournament.default_format = FormatChoices.DOUBLE_ELIM
        self.tournament.save()
        self.round.refresh_from_db()
        self.assertEqual(self.round.get_format(), FormatChoices.DOUBLE_ELIM)

    def test_visible_stage_is_untouched(self):
        Stage.objects.filter(pk=self.stage.pk).update(min_players=3)
        self.tournament.start_date = self.past
        self.tournament.save()
        self.stage.refresh_from_db()
        self.assertEqual(self.stage.start_date, self.future)
        self.assertEqual(self.stage.min_players, 3)


class HiddenLevelAutoCompleteTests(TestCase):
    """Brackets never auto-complete a round/stage/tournament; reopen_round
    reverses an old completion with is_active/end_date guards."""

    def _layout(self, *, use_stages, use_rounds,
                access=Tournament.RecordingAccessTypes.MODERATORS):
        self.tournament = Tournament.objects.create(
            name=f"AC {use_stages}-{use_rounds}", use_stages=use_stages,
            recording_access=access)
        self.stage = Stage.objects.create(tournament=self.tournament, name="S1",
                                          order=1, use_rounds=use_rounds)
        self.round = Round.objects.create(stage=self.stage, round_number=1)
        self.series = MatchSeries.objects.create(round=self.round, number_of_games=1)
        self.match = Match.objects.create(round=self.round, series=self.series,
                                          status=CompetitionStatus.COMPLETED)

    def _complete(self):
        """Mark the nearest visible level COMPLETED, as the old bracket
        auto-completion did (or a moderator's close would)."""
        if self.stage.use_rounds:
            Round.objects.filter(pk=self.round.pk).update(status=CompetitionStatus.COMPLETED)
        if self.tournament.use_stages:
            Stage.objects.filter(pk=self.stage.pk).update(status=CompetitionStatus.COMPLETED)
        else:
            Tournament.objects.filter(pk=self.tournament.pk).update(
                status=CompetitionStatus.COMPLETED)
        for obj in (self.tournament, self.stage, self.round):
            obj.refresh_from_db()

    def _reopen(self, round_obj=None):
        from the_warroom.services.bracket import BracketService
        BracketService.reopen_round(round_obj or self.round)
        for obj in (self.tournament, self.stage, self.round):
            obj.refresh_from_db()

    def test_finishing_every_series_closes_nothing(self):
        from the_warroom.services.bracket import BracketService
        for use_stages, use_rounds in ((True, True), (True, False),
                                       (False, True), (False, False)):
            with self.subTest(use_stages=use_stages, use_rounds=use_rounds):
                self._layout(use_stages=use_stages, use_rounds=use_rounds)
                BracketService.on_game_complete(self.match)
                for obj in (self.tournament, self.stage, self.round):
                    obj.refresh_from_db()
                    self.assertEqual(obj.status, CompetitionStatus.ACTIVE)

    def test_hidden_round_reopens_the_completed_tournament(self):
        self._layout(use_stages=False, use_rounds=False)
        self._complete()
        self._reopen()
        self.assertEqual(self.tournament.status, CompetitionStatus.ACTIVE)

    def test_new_round_reopens_an_auto_completed_stage(self):
        """A round added after its stage auto-completed is ACTIVE itself, which
        the old 'round must be COMPLETED' gate ignored -- the stage stayed shut."""
        self._layout(use_stages=True, use_rounds=True)
        self._complete()
        self.assertEqual(self.stage.status, CompetitionStatus.COMPLETED)
        new_round = Round.objects.create(stage=self.stage, round_number=2)
        self._reopen(new_round)
        self.assertEqual(self.stage.status, CompetitionStatus.ACTIVE)
        self.assertEqual(self.round.status, CompetitionStatus.COMPLETED)

    def test_reopen_leaves_manually_closed_and_ended_parents_alone(self):
        self._layout(use_stages=True, use_rounds=False)
        yesterday = timezone.now().date() - timedelta(days=1)
        Stage.objects.filter(pk=self.stage.pk).update(
            status=CompetitionStatus.COMPLETED, is_active=False)
        Tournament.objects.filter(pk=self.tournament.pk).update(
            status=CompetitionStatus.COMPLETED, end_date=yesterday)
        self._reopen()
        self.assertEqual(self.stage.status, CompetitionStatus.COMPLETED)
        self.assertEqual(self.tournament.status, CompetitionStatus.COMPLETED)

    def test_completed_survives_a_save_that_leaves_dates_alone(self):
        """The edit form re-saves everything; a description tweak must not
        reopen a finished bracket (status_toggle_scripts.html expects this)."""
        self._layout(use_stages=False, use_rounds=False)
        self._complete()
        self.tournament.description = "Thanks for playing"
        self.tournament.save()
        self.tournament.refresh_from_db()
        self.assertEqual(self.tournament.status, CompetitionStatus.COMPLETED)

        self.tournament.end_date = timezone.now().date() + timedelta(days=7)
        self.tournament.save()
        self.tournament.refresh_from_db()
        self.assertEqual(self.tournament.status, CompetitionStatus.ACTIVE)

    def test_disabling_stages_leaves_tournament_status_alone(self):
        self._layout(use_stages=True, use_rounds=False)
        self._complete()
        self.tournament.use_stages = False
        self.tournament.save(update_fields=['use_stages'])
        self.tournament.refresh_from_db()
        self.stage.refresh_from_db()
        self.assertEqual(self.tournament.status, CompetitionStatus.ACTIVE)
        self.assertEqual(self.stage.status, CompetitionStatus.ACTIVE)

    def test_nightly_tournament_completion_skips_hidden_levels(self):
        from the_warroom.tasks import update_competition_statuses
        self._layout(use_stages=False, use_rounds=False)
        Tournament.objects.filter(pk=self.tournament.pk).update(
            end_date=timezone.now().date() - timedelta(days=1))
        update_competition_statuses()
        for obj in (self.tournament, self.stage, self.round):
            obj.refresh_from_db()
        self.assertEqual(self.tournament.status, CompetitionStatus.COMPLETED)
        self.assertEqual(self.stage.status, CompetitionStatus.ACTIVE)
        self.assertEqual(self.round.status, CompetitionStatus.ACTIVE)


class EffortWinShareTests(TestCase):
    """Effort.win_share: a game is worth 1.0, split evenly among its winners.

    Most tests call refresh_game_win_shares directly, like DraftStatisticsTests does
    with refresh_game_draft_options. The last one drives it through the effort signals
    and the post-save task.
    """

    def setUp(self):
        self.designer = Profile.objects.create(discord="wsdesigner")
        self.factions = [
            Faction.objects.create(title=f"WS Faction {i}", type="M", reach=5,
                                   animal=f"ws{i}", designer=self.designer)
            for i in range(4)
        ]
        self.players = [Profile.objects.create(discord=f"wsp{i}") for i in range(4)]

    def _game(self, wins):
        """A final game with one seat per entry in `wins` (True = that seat won)."""
        game = Game.objects.create(final=True)
        for seat, win in enumerate(wins, start=1):
            Effort.objects.create(game=game, player=self.players[seat - 1],
                                  faction=self.factions[seat - 1], seat=seat, win=win)
        return game

    def _refresh(self, game):
        from the_warroom.services.win_share_service import refresh_game_win_shares
        return refresh_game_win_shares(game)

    def _shares(self, game):
        return list(game.efforts.order_by('seat').values_list('win_share', flat=True))

    def test_single_winner_gets_the_whole_game(self):
        game = self._game([False, True, False, False])
        self._refresh(game)
        self.assertEqual(self._shares(game), [0, 1.0, 0, 0])

    def test_shared_win_splits_evenly(self):
        game = self._game([True, True, True, False])
        self._refresh(game)
        shares = self._shares(game)
        for share in shares[:3]:
            self.assertAlmostEqual(share, 1 / 3)
        self.assertEqual(shares[3], 0)
        self.assertAlmostEqual(sum(shares), 1.0)

    def test_no_winner_gives_everyone_zero(self):
        game = self._game([False, False, False, False])
        self._refresh(game)
        self.assertEqual(self._shares(game), [0, 0, 0, 0])

    def test_losing_a_cowinner_gives_the_other_the_whole_game(self):
        game = self._game([True, True, False, False])
        self._refresh(game)
        self.assertEqual(self._shares(game), [0.5, 0.5, 0, 0])

        effort = game.efforts.get(seat=2)
        effort.win = False
        effort.save()
        self._refresh(game)
        self.assertEqual(self._shares(game), [1.0, 0, 0, 0])

    def test_deleting_a_winner_recomputes_the_rest(self):
        game = self._game([True, True, True, False])
        self._refresh(game)
        game.efforts.get(seat=3).delete()
        self._refresh(game)
        self.assertEqual(self._shares(game), [0.5, 0.5, 0])

    def test_refresh_without_changes_writes_nothing(self):
        game = self._game([True, True, True, False])
        self.assertEqual(self._refresh(game), 3)
        self.assertEqual(self._refresh(game), 0)

    def test_saving_an_effort_updates_shares_through_the_task(self):
        from the_warroom import tasks
        # Celery isn't eager in tests: run this task inline and stub the other
        # tasks effort/game saves queue, which would otherwise try to reach Redis.
        for name in ('update_cached_winrates', 'update_game_player_count',
                     'update_tournament_counts'):
            p = mock.patch.object(getattr(tasks, name), 'delay')
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(tasks.update_game_draft_options, 'delay',
                              side_effect=tasks.update_game_draft_options)
        p.start()
        self.addCleanup(p.stop)

        # Create the game inside the capture block too: nothing commits in a TestCase,
        # so a draft-refresh callback queued outside it would stay pending and the
        # per-transaction dedup would fold this game into it, out of the block's view.
        with self.captureOnCommitCallbacks(execute=True):
            game = self._game([True, True, False, False])
            effort = game.efforts.get(seat=2)
            effort.win = False
            effort.save()
        self.assertEqual(self._shares(game), [1.0, 0, 0, 0])


class WinRateModeFixture:
    """Shared games for the WIN_RATE_MODE tests, all in one tournament round.

      solo       A wins alone                      (B loses)
      coalition  A and B win, B coalition_with A   (C loses)
      co-op      A and B win, no coalition         (C loses)
      three-way  A, B and D win, B and D in
                 coalition with A                  (C loses)

    Per mode, A's points (4 efforts) and B's (4 efforts, losing the solo game):
      win_share  A = 1 + .5 + .5 + 1/3 = 7/3,  B = .5 + .5 + 1/3 = 4/3
      coalition  A = 1 + .5 + 1 + .5  = 3,    B = .5 + 1 + .5    = 2
    and raw wins A = 4, B = 3 in both.
    """

    A_SHARE, B_SHARE = 7 / 3, 4 / 3
    A_COALITION, B_COALITION = 3.0, 2.0

    def setUp(self):
        from the_warroom.services.win_share_service import refresh_game_win_shares
        self.refresh = refresh_game_win_shares
        self.designer = Profile.objects.create(discord="wr_designer")
        self.a, self.b, self.c, self.d = (
            Profile.objects.create(discord=f"wr_{n}", display_name=f"wr {n}")
            for n in "abcd")
        def faction(title):
            return Faction.objects.create(title=title, type="M", reach=5,
                                          animal=title.lower(), designer=self.designer)
        self.fa, self.fb, self.fc, self.fd = (faction(f"WR {n}") for n in "ABCD")

        self.tournament = Tournament.objects.create(name="WR Series", is_active=True)
        self.stage = Stage.objects.create(tournament=self.tournament, name="WR S1",
                                          order=1, is_active=True)
        self.round = Round.objects.create(stage=self.stage, round_number=1, is_active=True)

        self.solo = self._game([(self.a, self.fa, True, None),
                                (self.b, self.fb, False, None)])
        self.coalition = self._game([(self.a, self.fa, True, None),
                                     (self.b, self.fb, True, self.fa),
                                     (self.c, self.fc, False, None)])
        self.coop = self._game([(self.a, self.fa, True, None),
                                (self.b, self.fb, True, None),
                                (self.c, self.fc, False, None)])
        self.three = self._game([(self.a, self.fa, True, None),
                                 (self.b, self.fb, True, self.fa),
                                 (self.d, self.fd, True, self.fa),
                                 (self.c, self.fc, False, None)])

    def _game(self, seats, **kw):
        game = Game.objects.create(round=self.round, final=True, test_match=False, **kw)
        for seat, (player, fac, win, coalition_with) in enumerate(seats, start=1):
            Effort.objects.create(game=game, player=player, faction=fac, seat=seat,
                                  win=win, coalition_with=coalition_with)
        # The post-commit Celery task never runs inside a TestCase.
        self.refresh(game)
        return game

    def _expected(self, share, coalition):
        from the_warroom.services.win_rate import win_rate_mode
        return share if win_rate_mode() == 'win_share' else coalition


@override_settings(WIN_RATE_MODE='win_share')
class WinRateModeTests(WinRateModeFixture, TestCase):
    """Every converted site in win_share mode. The coalition-mode subclass
    below reruns them against the previous rules."""

    def test_filtered_winrate(self):
        from the_warroom.models import filtered_winrate
        stats = filtered_winrate(player=self.a)
        self.assertEqual(stats['total'], 4)
        self.assertAlmostEqual(stats['win_points'],
                               self._expected(self.A_SHARE, self.A_COALITION))
        self.assertAlmostEqual(stats['win_rate'],
                               self._expected(self.A_SHARE, self.A_COALITION) / 4 * 100)

        faction = filtered_winrate(faction=self.fb)
        self.assertAlmostEqual(faction['win_points'],
                               self._expected(self.B_SHARE, self.B_COALITION))

    def test_profile_and_faction_leaderboards(self):
        from the_warroom.models import filtered_winrate
        qs = filtered_winrate()['qs']
        players = {p.pk: p for p in Profile.leaderboard(effort_qs=qs, limit=10,
                                                         game_threshold=1)}
        self.assertEqual(players[self.a.pk].total_efforts, 4)
        self.assertAlmostEqual(players[self.a.pk].tourney_points,
                               self._expected(self.A_SHARE, self.A_COALITION))
        self.assertAlmostEqual(players[self.b.pk].win_rate,
                               self._expected(self.B_SHARE, self.B_COALITION) / 4 * 100)

        factions = {f.pk: f for f in Faction.leaderboard(effort_qs=qs, limit=10,
                                                          game_threshold=1)}
        self.assertAlmostEqual(factions[self.fa.pk].tourney_points,
                               self._expected(self.A_SHARE, self.A_COALITION))
        self.assertAlmostEqual(factions[self.fd.pk].tourney_points,
                               self._expected(1 / 3, 0.5))

    def test_cached_fields(self):
        from the_warroom.services.winrate_service import calculate_and_cache_winrate
        calculate_and_cache_winrate(self.b)
        self.b.refresh_from_db()
        self.assertEqual(self.b.cached_plays, 4)
        self.assertAlmostEqual(self.b.cached_tourney_points,
                               self._expected(self.B_SHARE, self.B_COALITION))
        self.assertAlmostEqual(
            self.b.cached_winrate,
            round(self._expected(self.B_SHARE, self.B_COALITION) / 4 * 100, 1))

    def test_component_stats_box(self):
        response = self.client.get(reverse('faction-games', args=[self.fa.slug]))
        self.assertEqual(response.status_code, 200)
        ctx = response.context
        self.assertEqual(ctx['total_efforts'], 4)
        self.assertAlmostEqual(ctx['tourney_points'],
                               self._expected(self.A_SHARE, self.A_COALITION))
        self.assertAlmostEqual(ctx['win_rate'],
                               self._expected(self.A_SHARE, self.A_COALITION) / 4 * 100)
        # "Recorded Wins": the summed share, or the previous raw count.
        self.assertAlmostEqual(ctx['win_count'], self._expected(self.A_SHARE, 4))

    def test_rosters(self):
        from the_warroom.views import (
            _round_roster_queryset, _stage_roster_queryset, _tournament_roster_queryset,
        )
        for roster in (_tournament_roster_queryset(self.tournament),
                       _stage_roster_queryset(self.stage),
                       _round_roster_queryset(self.round)):
            rows = {p.pk: p for p in roster}
            self.assertEqual(rows[self.a.pk].total_efforts, 4)
            self.assertAlmostEqual(rows[self.a.pk].points,
                                   self._expected(self.A_SHARE, self.A_COALITION))
            self.assertAlmostEqual(rows[self.a.pk].display_wins, self._expected(self.A_SHARE, 4))
            self.assertAlmostEqual(rows[self.b.pk].win_rate,
                                   self._expected(self.B_SHARE, self.B_COALITION) / 4 * 100)
            self.assertAlmostEqual(rows[self.c.pk].points, 0)

    def test_roster_ordering_uses_display_wins(self):
        """Most efforts first (A and B 4, C 3), then the shown win figure: A's
        (7/3, or the raw 4) outranks B's (4/3, or the raw 3)."""
        from the_warroom.views import _tournament_roster_queryset
        order = [p.pk for p in _tournament_roster_queryset(self.tournament)]
        self.assertEqual(order[:3], [self.a.pk, self.b.pk, self.c.pk])

    def test_stage_advancement_rate(self):
        from the_warroom.views import _build_game_only_advancement_context
        for profile in (self.a, self.b, self.c, self.d):
            tp = TournamentPlayer.objects.create(profile=profile, tournament=self.tournament)
            StageParticipant.objects.create(stage=self.stage, tournament_player=tp)
        ctx = _build_game_only_advancement_context(self.stage)
        players = ctx['eligible_players']
        # Ordered by win rate: A (7/12 or the raw 4/4) first.
        self.assertEqual(players[0]['sp'].tournament_player.profile, self.a)

    def test_api_tournament_score(self):
        from the_warroom.api.game_serializers import ParticipantSerializer
        def score(game, player):
            return ParticipantSerializer(game.efforts.get(player=player)).data['tournament_score']
        self.assertEqual(score(self.solo, self.a), 1)
        # Coalition: 0.5 each either way.
        self.assertEqual(score(self.coalition, self.a), self._expected(0.5, 1))
        self.assertEqual(score(self.coalition, self.b), 0.5)
        # Co-op: split in win_share mode; 1 each under the previous rule.
        self.assertEqual(score(self.coop, self.a), self._expected(0.5, 1))
        self.assertEqual(score(self.three, self.d), self._expected(0.333, 0.5))
        self.assertEqual(score(self.three, self.c), 0)

    def test_effort_points(self):
        from the_warroom.services.win_rate import effort_points
        effort = self.three.efforts.get(player=self.b)
        self.assertAlmostEqual(effort_points(effort, 'raw'), self._expected(1 / 3, 1))
        self.assertAlmostEqual(effort_points(effort, 'coalition_with'),
                               self._expected(1 / 3, 0.5))
        loser = self.three.efforts.get(player=self.c)
        self.assertEqual(effort_points(loser, 'raw'), 0)


@override_settings(WIN_RATE_MODE='coalition')
class WinRateCoalitionModeTests(WinRateModeTests):
    """The same sites under WIN_RATE_MODE='coalition': each must give exactly
    the numbers it gave before win_share, including the raw win columns."""


@override_settings(WIN_RATE_MODE='win_share')
class WinRateDuplicateRowTests(WinRateModeFixture, TestCase):
    """A game reaching the tournament through several rounds repeats effort rows
    in the join. Sum(win_share) can't de-duplicate (distinct=True drops equal
    values), so the converted sites must avoid the repeats altogether."""

    def setUp(self):
        super().setUp()
        for n in (2, 3):
            extra = Round.objects.create(stage=self.stage, round_number=n, is_active=True)
            for game in (self.solo, self.coalition, self.coop, self.three):
                game.extra_rounds.add(extra)

    def test_filtered_winrate_tournament(self):
        from the_warroom.models import filtered_winrate
        stats = filtered_winrate(player=self.b, tournament=self.tournament)
        self.assertEqual(stats['total'], 4)
        self.assertAlmostEqual(stats['win_points'], self.B_SHARE)

    def test_tournament_roster(self):
        from the_warroom.views import _tournament_roster_queryset
        rows = {p.pk: p for p in _tournament_roster_queryset(self.tournament)}
        self.assertEqual(rows[self.b.pk].total_efforts, 4)
        self.assertAlmostEqual(rows[self.b.pk].points, self.B_SHARE)

    def test_points_annotations_refuses_distinct(self):
        from the_warroom.services.win_rate import points_annotations
        with self.assertRaises(ValueError):
            points_annotations(distinct=True)


@override_settings(WIN_RATE_MODE='coalition')
class WinRateDuplicateRowCoalitionModeTests(WinRateDuplicateRowTests):
    B_SHARE = WinRateModeFixture.B_COALITION

    def test_points_annotations_refuses_distinct(self):
        from the_warroom.services.win_rate import points_annotations
        # Coalition mode's Counts de-duplicate fine.
        self.assertIn('points', points_annotations(distinct=True))


@override_settings(WIN_RATE_MODE='win_share')
class WinRateFixesTests(WinRateModeFixture, TestCase):
    """Fixes that apply in both modes."""

    def test_task_recaches_every_winner_after_shares(self):
        """Flipping one effort's win changes the OTHER winners' shares; the task
        re-caches them once the shares are current."""
        from the_warroom.tasks import update_game_draft_options
        from the_warroom.services.winrate_service import calculate_and_cache_winrate
        calculate_and_cache_winrate(self.a)
        # D loses the three-way game: A's share there goes 1/3 -> 1/2. No
        # signals, as if only D's objects had been re-cached.
        Effort.objects.filter(game=self.three, player=self.d).update(win=False)
        update_game_draft_options(self.three.pk)
        self.a.refresh_from_db()
        self.assertAlmostEqual(self.a.cached_tourney_points, 1 + .5 + .5 + .5)

    def test_coalition_win_cleared_on_edit(self):
        self.coalition.refresh_from_db()
        self.assertTrue(self.coalition.coalition_win)
        effort = self.coalition.efforts.get(player=self.b)
        effort.coalition_with = None
        effort.save()
        self.coalition.refresh_from_db()
        self.assertFalse(self.coalition.coalition_win)

    def test_coalition_win_kept_while_any_coalition_remains(self):
        effort = self.three.efforts.get(player=self.b)
        effort.coalition_with = None
        effort.save()
        self.three.refresh_from_db()
        self.assertTrue(self.three.coalition_win)

    def test_coalition_win_cleared_after_delete(self):
        self.coalition.efforts.get(player=self.b).delete()
        self.refresh(self.coalition)
        self.coalition.refresh_from_db()
        self.assertFalse(self.coalition.coalition_win)

    @override_settings(WIN_RATE_MODE='coalition')
    def test_removed_coalition_stops_halving_in_coalition_mode(self):
        """The one intended change to coalition-mode numbers: a coalition edited
        out of a game no longer halves its winners."""
        from the_warroom.models import filtered_winrate
        effort = self.coalition.efforts.get(player=self.b)
        effort.coalition_with = None
        effort.save()
        # The coalition game is now an ordinary co-op: 1 each, so A gets 3.5.
        self.assertAlmostEqual(filtered_winrate(player=self.a)['win_points'], 3.5)

    def test_player_stats_boards_not_swapped(self):
        response = self.client.get(reverse('player-stats', args=[self.a.slug]))
        self.assertEqual(response.status_code, 200)
        efforts = Effort.objects.filter(player=self.a, game__test_match=False,
                                        game__final=True)
        top = Faction.leaderboard(effort_qs=efforts, game_threshold=2)
        most = Faction.leaderboard(top_quantity=True, effort_qs=efforts, game_threshold=1)
        self.assertEqual([f.pk for f in response.context['top_factions']],
                         [f.pk for f in top])
        self.assertEqual([f.pk for f in response.context['most_factions']],
                         [f.pk for f in most])

    def test_faction_wins_and_losses(self):
        self.assertEqual(self.fa.wins(), 4)
        self.assertEqual(self.fc.losses(), 3)
        self.assertEqual(self.fc.wins(), 0)


class DefaultStageRoundInvariantTests(TestCase):
    """Deleting a tournament's last stage (or a stage's last round) recreates the
    hidden default and turns use_stages/use_rounds off; deleting the tournament
    (or the stage) itself must not. The work runs on_commit, so every delete is
    wrapped in captureOnCommitCallbacks(execute=True)."""

    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        self.designer = User.objects.create_user(username="stagedesigner", password="x")
        profile = self.designer.profile
        profile.group = Profile.GroupChoices.PLAYER
        profile.player_onboard = True
        profile.save()

        self.tournament = Tournament.objects.create(
            name="Invariant Series", designer=profile, is_active=True, use_stages=True,
        )
        self.stage = Stage.objects.create(
            tournament=self.tournament, name="Groups", order=1, use_rounds=True,
        )
        self.round = Round.objects.create(stage=self.stage, name="Week 1", round_number=1)

    def _delete(self, obj):
        with self.captureOnCommitCallbacks(execute=True):
            obj.delete()

    def _assert_default_stage(self):
        self.tournament.refresh_from_db()
        self.assertFalse(self.tournament.use_stages)
        stages = list(self.tournament.stages.all())
        self.assertEqual([s.name for s in stages], ['Stage 1'])
        self.assertFalse(stages[0].use_rounds)
        self.assertEqual([r.name for r in stages[0].rounds.all()], ['Round 1'])

    def test_deleting_one_of_two_stages_creates_nothing(self):
        other = Stage.objects.create(tournament=self.tournament, name="Finals", order=2)
        Round.objects.create(stage=other, name="Final", round_number=1)
        self._delete(other)
        self.tournament.refresh_from_db()
        self.assertTrue(self.tournament.use_stages)
        self.assertEqual(list(self.tournament.stages.all()), [self.stage])

    def test_deleting_last_stage_creates_default_stage_and_round(self):
        self._delete(self.stage)
        self._assert_default_stage()

    def _add_players(self):
        """One player per TournamentPlayer status, each in the original stage."""
        players = {}
        for status in TournamentPlayer.StatusChoices:
            profile = Profile.objects.create(discord=f"invariant_{status}")
            tp = TournamentPlayer.objects.create(tournament=self.tournament,
                                                 profile=profile, status=status)
            StageParticipant.objects.create(stage=self.stage, tournament_player=tp)
            players[status] = tp
        return players

    def test_deleting_last_stage_carries_players_into_default_stage(self):
        players = self._add_players()
        self._delete(self.stage)
        stage = self.tournament.stages.get()
        statuses = dict(stage.participants.values_list('tournament_player_id', 'status'))
        S = StageParticipant.ParticipantStatus
        self.assertEqual(statuses, {
            players[TournamentPlayer.StatusChoices.REGISTERED].pk: S.ACTIVE,
            # Waitlisted players join too, as add_player does in a flat series.
            players[TournamentPlayer.StatusChoices.WAITLIST].pk: S.ACTIVE,
            players[TournamentPlayer.StatusChoices.ELIMINATED].pk: S.ELIMINATED,
        })

    def test_ensure_default_stage_is_idempotent_for_participants(self):
        self._add_players()
        self._delete(self.stage)
        stage = self.tournament.stages.get()
        self.assertIsNone(self.tournament.ensure_default_stage())
        self.assertEqual(stage.participants.count(), len(TournamentPlayer.StatusChoices))

    def test_deleting_tournament_recreates_nothing(self):
        tournament_id = self.tournament.pk
        self._delete(self.tournament)
        self.assertFalse(Stage.objects.filter(tournament_id=tournament_id).exists())
        self.assertFalse(Round.objects.filter(stage__tournament_id=tournament_id).exists())

    def test_deleting_last_round_creates_default_round(self):
        self._delete(self.round)
        self.stage.refresh_from_db()
        self.assertFalse(self.stage.use_rounds)
        self.assertEqual([r.name for r in self.stage.rounds.all()], ['Round 1'])

    def test_deleting_one_of_two_rounds_creates_nothing(self):
        Round.objects.create(stage=self.stage, name="Week 2", round_number=2)
        self._delete(self.round)
        self.stage.refresh_from_db()
        self.assertTrue(self.stage.use_rounds)
        self.assertEqual([r.name for r in self.stage.rounds.all()], ['Week 2'])

    def test_deleting_stage_does_not_recreate_its_rounds(self):
        other = Stage.objects.create(tournament=self.tournament, name="Finals", order=2)
        Round.objects.create(stage=other, name="Final", round_number=1)
        stage_id = self.stage.pk
        self._delete(self.stage)
        self.assertFalse(Round.objects.filter(stage_id=stage_id).exists())
        self.assertEqual(list(self.tournament.stages.all()), [other])

    def test_stage_delete_view_creates_default_stage(self):
        self.client.force_login(self.designer)
        url = reverse('stage-delete', kwargs={
            'tournament_slug': self.tournament.slug, 'stage_slug': self.stage.slug,
        })
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(url)
        self.assertEqual(resp.status_code, 302)
        self._assert_default_stage()

    def test_round_delete_view_creates_default_round(self):
        self.client.force_login(self.designer)
        url = reverse('round-delete', kwargs={
            'tournament_slug': self.tournament.slug, 'stage_slug': self.stage.slug,
            'round_slug': self.round.slug, 'pk': self.round.pk,
        })
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(url)
        self.assertEqual(resp.status_code, 302)
        self.stage.refresh_from_db()
        self.assertFalse(self.stage.use_rounds)
        self.assertEqual([r.name for r in self.stage.rounds.all()], ['Round 1'])

    def test_disable_stages_repairs_stageless_tournament(self):
        # Old broken state: a plain delete outside captureOnCommitCallbacks never
        # runs the on_commit repair inside TestCase.
        self.stage.delete()
        self.client.force_login(self.designer)
        resp = self.client.post(reverse('tournament-disable-stages', kwargs={
            'tournament_slug': self.tournament.slug,
        }))
        self.assertEqual(resp.status_code, 200)
        self._assert_default_stage()

    def test_create_view_creates_one_default_stage_and_round(self):
        self.client.force_login(self.designer)
        resp = self.client.post(reverse('tournament-dynamic-create'), {
            'name': 'Fresh Series',
            'classification': Tournament.ClassificationTypes.TOURNAMENT,
            'platform': 'Root Digital',
            'asset_mode': 1,
            'recording_access': 'moderators',
            'coalition_type': 'One',
            'tab_order': ','.join(Tournament.NAV_TABS),
            'max_players': 4,
            'min_players': 4,
            'leaderboard_positions': 10,
            'game_threshold': 1,
        })
        self.assertEqual(resp.status_code, 302)
        tournament = Tournament.objects.get(name='Fresh Series')
        self.tournament = tournament
        self._assert_default_stage()

    def test_backfill_command(self):
        from io import StringIO
        from django.core.management import call_command

        self.stage.delete()  # on_commit repair never runs outside the capture block
        legacy = Tournament.objects.create(name="Legacy Playtests")
        Round.objects.create(tournament=legacy, name="2020", round_number=1)

        call_command('ensure_default_stages', stdout=StringIO())
        self.assertFalse(self.tournament.stages.exists())  # dry run writes nothing

        call_command('ensure_default_stages', '--apply', stdout=StringIO())
        self._assert_default_stage()
        self.assertFalse(legacy.stages.exists())  # legacy stage-less rounds: skipped


class ReopenSchedulingTests(TestCase):
    """Settings-hub "Skip grouping" and "Enable Match Scheduling" ask first, and
    can be undone (round_reopen_scheduling) while nothing is built on the round.

    The user_logged_in handler is disconnected for bare force_login requests,
    as in ExtraRoundsControlTests.
    """

    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        self.designer = ExtraRoundsControlTests._make_player("reopen_designer")
        self.outsider = ExtraRoundsControlTests._make_player("reopen_outsider")
        self.tournament = Tournament.objects.create(
            name="Reopen Series", designer=self.designer.profile, is_active=True,
            classification=Tournament.ClassificationTypes.TOURNAMENT, use_stages=True,
        )
        self.stage = Stage.objects.create(tournament=self.tournament, name="Reopen Stage",
                                          order=1, is_active=True, use_rounds=True)
        self.round = Round.objects.create(stage=self.stage, round_number=1, is_active=True)
        self.client.force_login(self.designer)

    def _kwargs(self):
        return {'tournament_slug': self.tournament.slug, 'stage_slug': self.stage.slug,
                'round_slug': self.round.slug}

    def _reopen(self, **data):
        return self.client.post(reverse('round-reopen-scheduling', kwargs=self._kwargs()), data)

    def _skip(self):
        return self.client.post(reverse('round-grouping-setup', kwargs=self._kwargs()),
                                {'action': 'skip_grouping'})

    def _enable(self):
        return self.client.post(reverse('round-enable-matches', kwargs=self._kwargs()))

    def _statuses(self):
        self.round.refresh_from_db()
        return self.round.grouping_status, self.round.bracket_status

    DRAFT = (Round.GroupingStatusChoices.DRAFT, Round.BracketStatusChoices.DRAFT)
    FINALIZED = (Round.GroupingStatusChoices.FINALIZED, Round.BracketStatusChoices.FINALIZED)

    def _round_hub(self):
        return self.client.get(reverse('round-settings', kwargs=self._kwargs()))

    # ── reopening ────────────────────────────────────────────────────────────

    def test_enable_then_reopen(self):
        self.tournament.classification = Tournament.ClassificationTypes.GROUP
        self.tournament.save()
        self._enable()
        self.assertEqual(self._statuses(), self.FINALIZED)
        self._reopen()
        self.assertEqual(self._statuses(), self.DRAFT)

    def test_skip_then_reopen_restores_set_up_groups(self):
        from the_warroom.views import _grouping_step
        self._skip()
        self.assertEqual(self._statuses(), self.FINALIZED)
        response = self._reopen()
        self.assertEqual(self._statuses(), self.DRAFT)
        self.assertEqual(_grouping_step(self.round), 'no_groups')
        self.assertRedirects(response, self.round.get_settings_url(),
                             fetch_redirect_response=False)

    def _assert_refused(self):
        self.assertEqual(self._statuses(), self.FINALIZED)
        self.assertFalse(self.round.can_reopen_scheduling())
        self._reopen()
        self.assertEqual(self._statuses(), self.FINALIZED)

    def test_refused_with_match_series(self):
        self._skip()
        MatchSeries.objects.create(round=self.round)
        self._assert_refused()

    def test_refused_with_match(self):
        self._skip()
        Match.objects.create(round=self.round, series=MatchSeries.objects.create(round=self.round))
        self._assert_refused()

    def test_refused_with_game(self):
        self._skip()
        Game.objects.create(round=self.round, final=True)
        self._assert_refused()

    def test_refused_with_extra_round_game(self):
        self._skip()
        other = Round.objects.create(stage=self.stage, round_number=2, is_active=True)
        Game.objects.create(round=other, final=True).extra_rounds.add(self.round)
        self._assert_refused()

    def test_refused_when_only_groups_are_finalized(self):
        """Finalized groups waiting for a bracket are the normal flow, not a skip."""
        self.round.grouping_status = Round.GroupingStatusChoices.FINALIZED
        self.round.save()
        self.assertFalse(self.round.can_reopen_scheduling())
        self._reopen()
        self.assertEqual(self._statuses(),
                         (Round.GroupingStatusChoices.FINALIZED, Round.BracketStatusChoices.DRAFT))

    # ── redirect, permission, method ─────────────────────────────────────────

    def test_next_same_site_path_is_honoured(self):
        self._skip()
        hub = reverse('tournament-settings', kwargs={'slug': self.tournament.slug})
        response = self._reopen(next=hub)
        self.assertRedirects(response, hub, fetch_redirect_response=False)

    def test_next_external_url_is_ignored(self):
        self._skip()
        response = self._reopen(next='https://evil.example/')
        self.assertRedirects(response, self.round.get_settings_url(),
                             fetch_redirect_response=False)

    def test_outsider_forbidden(self):
        self._skip()
        self.client.force_login(self.outsider)
        self.assertEqual(self._reopen().status_code, 403)
        self.assertEqual(self._statuses(), self.FINALIZED)

    def test_get_not_allowed(self):
        response = self.client.get(reverse('round-reopen-scheduling', kwargs=self._kwargs()))
        self.assertEqual(response.status_code, 405)

    # ── the settings hub ─────────────────────────────────────────────────────

    def test_skip_button_asks_first(self):
        body = self._round_hub().content.decode()
        self.assertIn('value="skip_grouping"', body)
        self.assertIn('data-confirm-title="Skip grouping?"', body)
        self.assertIn('id="settingsConfirmModal"', body)

    def test_undo_skip_button_only_while_reopenable(self):
        reopen_url = reverse('round-reopen-scheduling', kwargs=self._kwargs())
        self.assertNotIn(reopen_url, self._round_hub().content.decode())
        self._skip()
        body = self._round_hub().content.decode()
        self.assertIn(reopen_url, body)
        self.assertIn('Undo skip, set up groups', body)
        MatchSeries.objects.create(round=self.round)
        self.assertNotIn(reopen_url, self._round_hub().content.decode())

    def test_enable_button_asks_first_and_can_be_turned_off(self):
        self.tournament.classification = Tournament.ClassificationTypes.GROUP
        self.tournament.save()
        body = self._round_hub().content.decode()
        self.assertIn('data-confirm-title="Enable match scheduling?"', body)
        self._enable()
        body = self._round_hub().content.decode()
        self.assertIn('Turn off match scheduling', body)
        self.assertIn(reverse('round-reopen-scheduling', kwargs=self._kwargs()), body)

    def test_flat_series_hub_offers_undo_and_returns_to_it(self):
        """A flat series shows the grouping card on the series hub."""
        Tournament.objects.filter(pk=self.tournament.pk).update(use_stages=False)
        Stage.objects.filter(pk=self.stage.pk).update(use_rounds=False)
        hub = reverse('tournament-settings', kwargs={'slug': self.tournament.slug})
        self.assertIn('data-confirm-title="Skip grouping?"', self.client.get(hub).content.decode())
        self._skip()
        body = self.client.get(hub).content.decode()
        self.assertIn('Undo skip, set up groups', body)
        response = self._reopen(next=hub)
        self.assertRedirects(response, hub, fetch_redirect_response=False)
        self.assertEqual(self._statuses(), self.DRAFT)

    def test_multi_round_schedule_rows_offer_turn_off(self):
        self.tournament.classification = Tournament.ClassificationTypes.LEAGUE
        self.tournament.save()
        Round.objects.create(stage=self.stage, round_number=2, is_active=True)
        self._enable()
        stage_hub = reverse('stage-settings', kwargs={
            'tournament_slug': self.tournament.slug, 'stage_slug': self.stage.slug})
        body = self.client.get(stage_hub).content.decode()
        self.assertIn(reverse('round-reopen-scheduling', kwargs=self._kwargs()), body)
        self.assertIn('Turn off', body)
        # The other round's Enable asks first too.
        self.assertIn('data-confirm-title="Enable match scheduling?"', body)

    # ── stage grouping URL redirects ─────────────────────────────────────────

    def test_stage_grouping_url_redirects_when_stage_uses_rounds(self):
        url = reverse('stage-grouping-setup', kwargs={
            'tournament_slug': self.tournament.slug, 'stage_slug': self.stage.slug})
        self.assertRedirects(self.client.get(url), reverse('stage-settings', kwargs={
            'tournament_slug': self.tournament.slug, 'stage_slug': self.stage.slug}),
            fetch_redirect_response=False)

    def test_stage_grouping_url_redirects_when_stage_has_no_rounds(self):
        empty = Stage.objects.create(tournament=self.tournament, name="Empty Stage",
                                     order=2, is_active=True, use_rounds=False)
        self.assertFalse(empty.rounds.exists())
        url = reverse('stage-grouping-setup', kwargs={
            'tournament_slug': self.tournament.slug, 'stage_slug': empty.slug})
        self.assertRedirects(self.client.get(url), reverse('stage-settings', kwargs={
            'tournament_slug': self.tournament.slug, 'stage_slug': empty.slug}),
            fetch_redirect_response=False)


class StageAddAllPlayersTests(TestCase):
    """The stage player page's "Add All" button adds every tournament player not
    in the stage yet, with the status a one-at-a-time add gives them."""

    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        self.designer = ExtraRoundsControlTests._make_player("addall_designer")
        self.outsider = ExtraRoundsControlTests._make_player("addall_outsider")
        self.tournament = Tournament.objects.create(
            name="Add All Series", designer=self.designer.profile, is_active=True, use_stages=True)
        self.stage = Stage.objects.create(tournament=self.tournament, name="Add All Stage",
                                          order=1, is_active=True)
        self.tps = {
            status: TournamentPlayer.objects.create(
                tournament=self.tournament, status=status,
                profile=Profile.objects.create(discord=f"addall_{status}"))
            for status in TournamentPlayer.StatusChoices
        }
        self.kwargs = {'tournament_slug': self.tournament.slug, 'stage_slug': self.stage.slug}
        self.client.force_login(self.designer)

    def _add_all(self):
        return self.client.post(reverse('stage-add-all-players', kwargs=self.kwargs))

    def _statuses(self):
        return dict(self.stage.participants.values_list('tournament_player__status', 'status'))

    def test_adds_everyone_with_mirrored_status(self):
        response = self._add_all()
        self.assertRedirects(response, reverse('stage-manage-players', kwargs=self.kwargs),
                             fetch_redirect_response=False)
        S, T = StageParticipant.ParticipantStatus, TournamentPlayer.StatusChoices
        self.assertEqual(self._statuses(), {
            T.REGISTERED: S.ACTIVE, T.WAITLIST: S.ACTIVE, T.ELIMINATED: S.ELIMINATED,
        })

    def test_leaves_existing_participants_alone(self):
        registered = self.tps[TournamentPlayer.StatusChoices.REGISTERED]
        StageParticipant.objects.create(stage=self.stage, tournament_player=registered,
                                        status=StageParticipant.ParticipantStatus.ADVANCED)
        self._add_all()
        self.assertEqual(self.stage.participants.count(), 3)
        self.assertEqual(self.stage.participants.get(tournament_player=registered).status,
                         StageParticipant.ParticipantStatus.ADVANCED)
        # Running it again adds nothing.
        self._add_all()
        self.assertEqual(self.stage.participants.count(), 3)

    def test_only_this_tournaments_players(self):
        other = Tournament.objects.create(name="Other Add All", is_active=True)
        TournamentPlayer.objects.create(tournament=other,
                                        profile=Profile.objects.create(discord="addall_other"))
        self._add_all()
        self.assertEqual(self.stage.participants.count(), 3)

    def test_outsider_forbidden_and_get_not_allowed(self):
        self.assertEqual(self.client.get(reverse('stage-add-all-players', kwargs=self.kwargs)).status_code, 405)
        self.client.force_login(self.outsider)
        self.assertEqual(self._add_all().status_code, 403)
        self.assertFalse(self.stage.participants.exists())

    def test_button_shows_only_while_players_are_missing(self):
        page = reverse('stage-manage-players', kwargs=self.kwargs)
        self.assertContains(self.client.get(page), 'Add All (3)')
        self._add_all()
        self.assertNotContains(self.client.get(page), 'Add All (')

    def test_single_add_uses_the_same_status_rule(self):
        eliminated = self.tps[TournamentPlayer.StatusChoices.ELIMINATED]
        response = self.client.post(
            reverse('stage-move-player', kwargs=self.kwargs),
            data=json.dumps({'player_id': eliminated.profile_id, 'from_group': '', 'to_group': 'players'}),
            content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stage.participants.get(tournament_player=eliminated).status,
                         StageParticipant.ParticipantStatus.ELIMINATED)
        self.assertContains(response, 'data-group="eliminated"')


class ByeListDisplayTests(TestCase):
    """Byes show as one "Byes" section per round on the bracket and matches
    pages, not as a one-player match card each. Byes are built the way
    services/bracket.py builds them."""

    def setUp(self):
        self.tournament = Tournament.objects.create(name="Bye Display Series", is_active=True,
                                                    use_stages=True)
        self.stage = Stage.objects.create(tournament=self.tournament, name="Bye Stage",
                                          order=1, is_active=True, use_rounds=True)
        self.round = Round.objects.create(
            stage=self.stage, name="Bye Round", round_number=1, is_active=True,
            grouping_status=Round.GroupingStatusChoices.FINALIZED,
            bracket_status=Round.BracketStatusChoices.FINALIZED)

        grouped = [self._participant(f"Grouped Player {i}") for i in range(2)]
        group = PlayerGroup.objects.create(round=self.round, group_number=1, name="Table Alpha")
        series = MatchSeries.objects.create(round=self.round, player_group=group)
        Match.objects.create(round=self.round, series=series)
        for seat, sp in enumerate(grouped, start=1):
            MatchSeat.objects.create(series=series, stage_participant=sp, seat_number=seat)

        self.zed = self._bye(self._participant("Zed Bye"))
        self.amy = self._bye(self._participant("amy Bye"))

    def _participant(self, name):
        profile = Profile.objects.create(discord=name.lower().replace(' ', '_'), display_name=name)
        tp = TournamentPlayer.objects.create(tournament=self.tournament, profile=profile)
        return StageParticipant.objects.create(stage=self.stage, tournament_player=tp)

    def _bye(self, sp):
        series = MatchSeries.objects.create(round=self.round, is_bye=True, number_of_games=0,
                                            status=CompetitionStatus.COMPLETED)
        series.winners.add(sp)
        Match.objects.create(round=self.round, series=series, status=CompetitionStatus.COMPLETED)
        MatchSeat.objects.create(series=series, stage_participant=sp, seat_number=1)
        return sp

    def _prefetched_round(self):
        return Round.objects.prefetch_related(
            'matches__series__winners__tournament_player__profile').get(pk=self.round.pk)

    def _stage_kwargs(self):
        return {'tournament_slug': self.tournament.slug, 'stage_slug': self.stage.slug}

    # ── model ────────────────────────────────────────────────────────────────

    def test_bye_participants_sorted_and_only_byes(self):
        self.assertEqual(self.round.bye_participants(), [self.amy, self.zed])

    def test_bye_participants_same_from_prefetched_round(self):
        self.assertEqual(self._prefetched_round().bye_participants(), [self.amy, self.zed])

    def test_bracket_matches_excludes_byes(self):
        matches = self._prefetched_round().bracket_matches()
        self.assertEqual(len(matches), 1)
        self.assertFalse(matches[0].series.is_bye)

    # ── pages ────────────────────────────────────────────────────────────────

    def _assert_bye_section(self, body):
        self.assertEqual(body.count('card bye-list'), 1)
        self.assertIn('These players advance automatically.', body)
        self.assertLess(body.index('amy Bye'), body.index('Zed Bye'))
        # The old one-card-per-bye markup is gone.
        self.assertNotIn('badge bg-info">Bye', body)

    def test_stage_bracket_page(self):
        body = self.client.get(reverse('stage-bracket-page', kwargs=self._stage_kwargs())).content.decode()
        self._assert_bye_section(body)
        self.assertIn('Table Alpha', body)

    def test_series_bracket_page(self):
        body = self.client.get(reverse('tournament-bracket-page',
                                       kwargs={'slug': self.tournament.slug})).content.decode()
        self._assert_bye_section(body)
        self.assertIn('Table Alpha', body)

    def test_matches_pages(self):
        for url in (reverse('stage-matches-page', kwargs=self._stage_kwargs()),
                    reverse('round-matches-page', kwargs={**self._stage_kwargs(),
                                                          'round_slug': self.round.slug})):
            response = self.client.get(url)
            body = response.content.decode()
            self._assert_bye_section(body)
            # Styled like a match card: a card-header with the bold title.
            self.assertInHTML('<strong>Byes</strong>', body)
            self.assertEqual([s.player_group.name for s in response.context['match_series']],
                             ['Table Alpha'])

    def test_byes_only_round_isnt_called_empty(self):
        MatchSeries.objects.filter(round=self.round, is_bye=False).delete()
        body = self.client.get(reverse('stage-matches-page', kwargs=self._stage_kwargs())).content.decode()
        self.assertNotIn('No matches have been scheduled yet.', body)
        self._assert_bye_section(body)

    def test_draft_bracket_shows_no_byes(self):
        Round.objects.filter(pk=self.round.pk).update(bracket_status=Round.BracketStatusChoices.DRAFT)
        body = self.client.get(reverse('stage-bracket-page', kwargs=self._stage_kwargs())).content.decode()
        self.assertNotIn('bye-list', body)

    # ── queries ──────────────────────────────────────────────────────────────

    def _count_queries(self, url):
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(url)
        return len(ctx.captured_queries)

    def test_more_byes_cost_no_more_queries(self):
        urls = [reverse('stage-bracket-page', kwargs=self._stage_kwargs()),
                reverse('tournament-bracket-page', kwargs={'slug': self.tournament.slug}),
                reverse('stage-matches-page', kwargs=self._stage_kwargs())]
        for url in urls:
            self.client.get(url)  # warm per-process caches the first load fills
        before = [self._count_queries(url) for url in urls]
        self._bye(self._participant("Third Bye"))
        self.assertEqual([self._count_queries(url) for url in urls], before)

    def test_prefetched_round_finds_byes_without_queries(self):
        round = self._prefetched_round()
        with self.assertNumQueries(0):
            self.assertEqual(round.bye_participants(), [self.amy, self.zed])


class EditByesTests(TestCase):
    """Byes can be added and removed from the matches page's Byes dialog
    (round_edit_byes), and seating a player in a real match deletes their bye."""

    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        from the_warroom.services.bracket import BracketService
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)
        self.BracketService = BracketService

        self.designer = ExtraRoundsControlTests._make_player("byes_designer")
        self.outsider = ExtraRoundsControlTests._make_player("byes_outsider")
        self.tournament = Tournament.objects.create(
            name="Edit Byes Series", designer=self.designer.profile, is_active=True,
            use_stages=True, classification=Tournament.ClassificationTypes.TOURNAMENT)
        self.stage = Stage.objects.create(tournament=self.tournament, name="Edit Byes Stage",
                                          order=1, is_active=True, use_rounds=True)
        self.round = Round.objects.create(
            stage=self.stage, name="Edit Byes Round", round_number=1, is_active=True,
            grouping_status=Round.GroupingStatusChoices.FINALIZED,
            bracket_status=Round.BracketStatusChoices.FINALIZED)

        self.seated = [self._participant(f"Seated {i}") for i in range(2)]
        self.group = PlayerGroup.objects.create(round=self.round, group_number=1, name="Table One")
        self.group.tournament_players.add(*[sp.tournament_player for sp in self.seated])
        self.series = MatchSeries.objects.create(round=self.round, player_group=self.group)
        Match.objects.create(round=self.round, series=self.series)
        for seat, sp in enumerate(self.seated, start=1):
            MatchSeat.objects.create(series=self.series, stage_participant=sp, seat_number=seat)

        self.bye_a = self._participant("Bye Alpha")
        self.bye_b = self._participant("Bye Beta")
        BracketService.create_bye(self.round, self.bye_a)
        BracketService.create_bye(self.round, self.bye_b)
        self.free = self._participant("Free Active")
        self.free_eliminated = self._participant(
            "Free Eliminated", status=StageParticipant.ParticipantStatus.ELIMINATED)

        self.kwargs = {'tournament_slug': self.tournament.slug, 'stage_slug': self.stage.slug,
                       'round_slug': self.round.slug}
        self.client.force_login(self.designer)

    def _participant(self, name, status=StageParticipant.ParticipantStatus.ACTIVE):
        profile = Profile.objects.create(discord=name.lower().replace(' ', '_'), display_name=name)
        tp = TournamentPlayer.objects.create(tournament=self.tournament, profile=profile)
        return StageParticipant.objects.create(stage=self.stage, tournament_player=tp, status=status)

    def _byes(self):
        return set(self.round.bye_participants())

    def _edit_byes(self, add=(), remove=()):
        return self.client.post(
            reverse('round-edit-byes', kwargs=self.kwargs),
            data=json.dumps({'add_participant_ids': [sp.id for sp in add],
                             'remove_participant_ids': [sp.id for sp in remove]}),
            content_type='application/json')

    def _matches_url(self):
        return reverse('round-matches-page', kwargs=self.kwargs)

    # ── service ──────────────────────────────────────────────────────────────

    def test_create_bye_builds_the_generation_rows(self):
        series = MatchSeries.objects.get(round=self.round, is_bye=True, winners=self.bye_a)
        self.assertEqual(series.status, CompetitionStatus.COMPLETED)
        self.assertEqual(series.number_of_games, 0)
        self.assertEqual([m.status for m in series.matches.all()], [CompetitionStatus.COMPLETED])
        self.assertEqual([(s.stage_participant, s.seat_number) for s in series.matchseat_set.all()],
                         [(self.bye_a, 1)])

    def test_generation_still_creates_byes(self):
        Round.objects.filter(pk=self.round.pk).update(bracket_status=Round.BracketStatusChoices.DRAFT)
        self.round.refresh_from_db()
        self.BracketService.generate_round_bracket(self.round, create_byes=True)
        # Generation gives byes to ACTIVE ungrouped participants only.
        self.assertEqual(self._byes(), {self.bye_a, self.bye_b, self.free})

    def test_remove_byes_deletes_series_match_and_seat(self):
        series_id = MatchSeries.objects.get(round=self.round, is_bye=True, winners=self.bye_a).pk
        self.assertEqual(self.BracketService.remove_byes(self.round, self.bye_a), 1)
        self.assertFalse(MatchSeries.objects.filter(pk=series_id).exists())
        self.assertFalse(Match.objects.filter(series_id=series_id).exists())
        self.assertFalse(MatchSeat.objects.filter(series_id=series_id).exists())

    def test_matched_ids_include_a_group_member_without_a_seat(self):
        self.group.tournament_players.add(self.free.tournament_player)
        self.assertIn(self.free.id, self.round.matched_participant_ids())
        self.assertTrue({sp.id for sp in self.seated} <= self.round.matched_participant_ids())
        self.assertNotIn(self.bye_a.id, self.round.matched_participant_ids())

    # ── rule 3: a seat in a real match drops the bye ─────────────────────────

    def test_seat_created_directly_drops_bye(self):
        MatchSeat.objects.create(series=self.series, stage_participant=self.bye_a, seat_number=3)
        self.assertEqual(self._byes(), {self.bye_b})

    def test_creating_a_bye_keeps_it(self):
        self.BracketService.create_bye(self.round, self.free)
        self.assertIn(self.free, self._byes())

    def test_edit_series_seat_drops_bye_and_reports_it(self):
        bye_id = MatchSeries.objects.get(round=self.round, is_bye=True, winners=self.bye_a).pk
        response = self.client.post(
            reverse('round-edit-series', kwargs=self.kwargs),
            data=json.dumps({'series_id': self.series.id, 'name': 'Table One',
                             'add_seat_participant_ids': [self.bye_a.id],
                             'card_type': 'matches', 'series_index': 1}),
            content_type='application/json')
        data = response.json()
        self.assertTrue(data['success'], data)
        self.assertEqual(data['removed_bye_series_ids'], [bye_id])
        self.assertNotIn('Bye Alpha', data['byes_html'])
        self.assertIn('Bye Beta', data['byes_html'])
        self.assertEqual(self._byes(), {self.bye_b})

    # ── endpoint ─────────────────────────────────────────────────────────────

    def test_add_any_status_and_remove(self):
        response = self._edit_byes(add=[self.free, self.free_eliminated], remove=[self.bye_a])
        data = response.json()
        self.assertTrue(data['success'], data)
        self.assertEqual(self._byes(), {self.bye_b, self.free, self.free_eliminated})
        self.assertIn('Free Eliminated', data['html'])
        self.assertNotIn('Bye Alpha', data['html'])
        eligible = {e['id'] for e in data['byes']['eligible']}
        # The removed bye is free again; matched players and current byes aren't offered.
        self.assertEqual(eligible, {self.bye_a.id})
        self.assertEqual({e['id'] for e in data['byes']['current']},
                         {self.bye_b.id, self.free.id, self.free_eliminated.id})

    def test_refuses_a_matched_player_without_partial_changes(self):
        response = self._edit_byes(add=[self.seated[0]], remove=[self.bye_a])
        self.assertEqual(response.status_code, 400)
        self.assertIn('already in a match', response.json()['error'])
        self.assertEqual(self._byes(), {self.bye_a, self.bye_b})

    def test_refuses_another_stages_participant(self):
        other_stage = Stage.objects.create(tournament=self.tournament, name="Other Stage", order=2)
        tp = TournamentPlayer.objects.create(tournament=self.tournament,
                                             profile=Profile.objects.create(discord="other_stage_sp"))
        other = StageParticipant.objects.create(stage=other_stage, tournament_player=tp)
        self.assertEqual(self._edit_byes(add=[other]).status_code, 400)

    def test_refuses_draft_bracket(self):
        Round.objects.filter(pk=self.round.pk).update(bracket_status=Round.BracketStatusChoices.DRAFT)
        self.assertEqual(self._edit_byes(add=[self.free]).status_code, 400)
        self.assertNotIn(self.free, self._byes())

    def test_outsider_forbidden_and_get_not_allowed(self):
        self.assertEqual(self.client.get(reverse('round-edit-byes', kwargs=self.kwargs)).status_code, 405)
        self.client.force_login(self.outsider)
        self.assertEqual(self._edit_byes(add=[self.free]).status_code, 403)
        self.assertNotIn(self.free, self._byes())

    # ── page ─────────────────────────────────────────────────────────────────

    def test_editor_sees_card_and_dialog_with_no_byes(self):
        MatchSeries.objects.filter(round=self.round, is_bye=True).delete()
        body = self.client.get(self._matches_url()).content.decode()
        self.assertIn('No byes this round.', body)
        self.assertIn('onclick="openByeEditModal()"', body)
        self.assertIn('id="byeEditModal"', body)

    def test_anonymous_viewer(self):
        self.client.logout()
        body = self.client.get(self._matches_url()).content.decode()
        self.assertIn('Bye Alpha', body)
        self.assertNotIn('openByeEditModal()', body)
        MatchSeries.objects.filter(round=self.round, is_bye=True).delete()
        self.assertNotIn('bye-list', self.client.get(self._matches_url()).content.decode())

    def test_bracket_pages_have_no_edit_button(self):
        for url in (reverse('stage-bracket-page', kwargs={'tournament_slug': self.tournament.slug,
                                                          'stage_slug': self.stage.slug}),
                    reverse('tournament-bracket-page', kwargs={'slug': self.tournament.slug})):
            body = self.client.get(url).content.decode()
            self.assertIn('Bye Alpha', body)
            self.assertNotIn('openByeEditModal()', body)

    def test_names_are_escaped_in_the_dialog_data(self):
        """The Byes dialog's data is a json_script block, so a name can't close the
        script tag. (Checked on that block alone: the match edit dialog's own
        data on this page is written with |safe.)"""
        import re
        self._participant('</script><b>x')
        body = self.client.get(self._matches_url()).content.decode()
        block = re.search(r'<script id="bye-data" type="application/json">(.*?)</script>',
                          body, re.S).group(1)
        self.assertNotIn('</script>', block)
        self.assertIn('\\u003C/script\\u003E\\u003Cb\\u003Ex', block)

    # ── Leagues and Game Groups ──────────────────────────────────────────────

    def _as_classification(self, classification):
        Tournament.objects.filter(pk=self.tournament.pk).update(classification=classification)

    def test_no_empty_card_or_dialog_for_leagues_and_groups(self):
        MatchSeries.objects.filter(round=self.round, is_bye=True).delete()
        for classification in (Tournament.ClassificationTypes.LEAGUE,
                               Tournament.ClassificationTypes.GROUP):
            self._as_classification(classification)
            body = self.client.get(self._matches_url()).content.decode()
            self.assertNotIn('bye-list', body, classification)
            self.assertNotIn('id="byeEditModal"', body, classification)

    def test_existing_byes_show_read_only_for_leagues(self):
        self._as_classification(Tournament.ClassificationTypes.LEAGUE)
        body = self.client.get(self._matches_url()).content.decode()
        self.assertIn('Bye Alpha', body)
        self.assertNotIn('openByeEditModal()', body)

    def test_endpoint_refuses_leagues_and_groups(self):
        for classification in (Tournament.ClassificationTypes.LEAGUE,
                               Tournament.ClassificationTypes.GROUP):
            self._as_classification(classification)
            self.assertEqual(self._edit_byes(add=[self.free]).status_code, 400)
        self.assertNotIn(self.free, self._byes())

    def test_match_edit_refresh_keeps_league_card_read_only(self):
        self._as_classification(Tournament.ClassificationTypes.LEAGUE)
        data = self.client.post(
            reverse('round-edit-series', kwargs=self.kwargs),
            data=json.dumps({'series_id': self.series.id, 'name': 'Table One',
                             'add_seat_participant_ids': [self.bye_a.id],
                             'card_type': 'matches', 'series_index': 1}),
            content_type='application/json').json()
        self.assertIn('Bye Beta', data['byes_html'])
        self.assertNotIn('openByeEditModal()', data['byes_html'])


@override_settings(
    WIN_RATE_MODE='win_share',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)
class QualifierStandingsTests(TestCase):
    """Qualifier standings: window/threshold counting, interleaved ordering,
    stable ranks under filters, and edit permissions."""

    def setUp(self):
        from the_warroom.models import EloSystem, EloParticipant, Qualifier
        from django.core.cache import cache
        cache.clear()
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        self.dt = lambda m, d: datetime(2026, m, d, 12, 0, tzinfo=dt_timezone.utc)

        self.system = EloSystem.objects.create(
            name="Q Elo", slug="q-elo", calculation_type=EloSystem.CalculationType.ROOTELO,
            min_players=2, max_players=6,
        )
        self.tournament = Tournament.objects.create(name="Q Series", elo_system=self.system)
        stage = Stage.objects.create(tournament=self.tournament, name="S", order=1)
        self.round = Round.objects.create(stage=stage, round_number=1)

        self.designer = self._make_player("qdesigner")
        self.other = self._make_player("qother")

        # a: 3 games, 3 wins. b: 3 games, 0 wins. c: 1 game, 1 win (provisional).
        self.a = Profile.objects.create(discord="alpha", display_name="Alpha")
        self.b = Profile.objects.create(discord="bravo", display_name="Bravo")
        self.c = Profile.objects.create(discord="charlie", display_name="Charlie")
        for day in (2, 3):
            self._game(day, self.a, self.b)
        self._game(4, self.a, self.b, self.c)
        # Outside the window, a test match, and a non-final game: none count.
        self._game(20, self.b, self.a)
        self._game(5, self.b, self.a, test_match=True)
        self._game(5, self.b, self.a, final=False)

        EloParticipant.objects.create(elo_system=self.system, player=self.a, rating=1400, rank=2, tier='fox')
        EloParticipant.objects.create(elo_system=self.system, player=self.b, rating=1300, rank=3, tier='mouse')
        EloParticipant.objects.create(elo_system=self.system, player=self.c, rating=1600, rank=1, tier='stag')

        self.Qualifier = Qualifier
        self.qualifier = Qualifier.objects.create(
            name="Winter Qualifier", designer=self.designer.profile,
            start_date=date(2026, 1, 1), end_date=date(2026, 1, 10),
            game_threshold=3, qualifier_places=1, tournament=self.tournament,
        )

    @staticmethod
    def _make_player(username):
        user = User.objects.create_user(username=username, password="x")
        profile = user.profile
        profile.group = Profile.GroupChoices.PLAYER
        profile.player_onboard = True
        profile.save()
        return user

    def _game(self, day, winner, *losers, final=True, test_match=False):
        from the_warroom.services.win_share_service import refresh_game_win_shares
        game = Game.objects.create(round=self.round, date_posted=self.dt(1, day), final=final,
                                   test_match=test_match, cached_player_count=1 + len(losers))
        Effort.objects.create(game=game, player=winner, win=True)
        for loser in losers:
            Effort.objects.create(game=game, player=loser, win=False)
        refresh_game_win_shares(game)
        return game

    def _rows(self, qualifier=None):
        from the_warroom.services.qualifier import build_standings
        return {r.name: r for r in build_standings(qualifier or self.qualifier)}

    def test_window_counts_only_final_non_test_games(self):
        rows = self._rows()
        self.assertEqual(rows['Alpha'].games, 3)
        self.assertEqual(rows['Bravo'].games, 3)
        self.assertEqual(rows['Charlie'].games, 1)

    def test_tournament_ranks_by_win_rate_and_threshold(self):
        rows = self._rows()
        self.assertEqual(rows['Alpha'].rank, 1)
        self.assertAlmostEqual(rows['Alpha'].score, 100.0)
        self.assertTrue(rows['Alpha'].qualified)
        self.assertEqual(rows['Bravo'].rank, 2)
        self.assertFalse(rows['Bravo'].qualified)  # qualifier_places=1
        self.assertIsNone(rows['Charlie'].rank)
        self.assertTrue(rows['Charlie'].provisional)

    def test_elo_source_uses_current_rating_interleaved(self):
        from the_warroom.services.qualifier import build_standings
        q = self.Qualifier.objects.create(
            name="Elo Q", start_date=date(2026, 1, 1), end_date=date(2026, 1, 10),
            game_threshold=3, qualifier_places=2, elo_system=self.system,
        )
        order = [r.name for r in build_standings(q)]
        # Charlie has the top rating but is provisional: listed first, unranked.
        self.assertEqual(order, ['Charlie', 'Alpha', 'Bravo'])
        rows = self._rows(q)
        self.assertIsNone(rows['Charlie'].rank)
        self.assertEqual(rows['Alpha'].rank, 1)
        self.assertEqual(rows['Alpha'].score, 1400)

    def test_untiered_rootelo_player_cannot_qualify(self):
        from the_warroom.models import EloParticipant, EloSystem
        # A tier without a rank still counts (the squirrel case)...
        EloParticipant.objects.filter(elo_system=self.system, player=self.b).update(
            rank=None, tier='squirrel')
        # ...but a placeholder tier doesn't: Alpha shows a dash and can't qualify.
        EloParticipant.objects.filter(elo_system=self.system, player=self.a).update(
            tier='unassigned')
        q = self.Qualifier.objects.create(
            name="Rank Q", start_date=date(2026, 1, 1), end_date=date(2026, 1, 10),
            game_threshold=3, qualifier_places=2, elo_system=self.system,
        )
        rows = self._rows(q)
        self.assertIsNone(rows['Alpha'].score)
        self.assertIsNone(rows['Alpha'].rank)  # met the threshold, but untiered on RootELO
        self.assertFalse(rows['Alpha'].qualified)
        self.assertEqual(rows['Bravo'].rank, 1)
        self.assertTrue(rows['Bravo'].qualified)

        # The threshold filter goes by games played, so untiered Alpha stays listed.
        resp = self.client.get(q.get_absolute_url(), {'show': 'threshold'})
        self.assertEqual(sorted(r.name for r in resp.context['rows']), ['Alpha', 'Bravo'])

        # LOCAL systems never set tier, so it isn't required there.
        self.system.calculation_type = EloSystem.CalculationType.LOCAL
        self.system.save()
        q.save()  # new updated_at -> fresh cache key
        rows = self._rows(q)
        self.assertEqual(rows['Alpha'].score, 1400)
        self.assertTrue(rows['Alpha'].qualified)

    def test_filters_keep_ranks(self):
        url = self.qualifier.get_absolute_url()
        resp = self.client.get(url, {'q': 'brav'})
        rows = list(resp.context['rows'])
        self.assertEqual([r.name for r in rows], ['Bravo'])
        self.assertEqual(rows[0].rank, 2)

        resp = self.client.get(url, {'show': 'threshold'})
        self.assertEqual([r.name for r in resp.context['rows']], ['Alpha', 'Bravo'])

        resp = self.client.get(url)  # default is all
        self.assertEqual(resp.context['show'], 'all')
        self.assertEqual(len(resp.context['rows']), 3)

        resp = self.client.get(url, {'q': 'bravo'}, HTTP_HX_REQUEST='true')
        self.assertTemplateUsed(resp, 'the_warroom/partials/qualifier_table.html')
        self.assertTemplateNotUsed(resp, 'the_warroom/qualifier_detail.html')

    def test_anonymous_can_view(self):
        resp = self.client.get(self.qualifier.get_absolute_url())
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context['can_edit'])
        self.assertContains(resp, 'noindex')

    def test_edit_permissions(self):
        url = self.qualifier.get_edit_url()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.designer)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_create_sets_designer_and_single_source(self):
        self.client.force_login(self.other)
        resp = self.client.post(reverse('qualifier-create'), {
            'name': 'New', 'source': 'tournament',
            'tournament': self.tournament.pk, 'elo_system': self.system.pk,
            'start_date': '2026-01-01', 'end_date': '2026-01-31',
            'game_threshold': 3, 'qualifier_places': 4,
        })
        q = self.Qualifier.objects.get(name='New')
        self.assertRedirects(resp, q.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(q.designer, self.other.profile)
        self.assertEqual(q.tournament, self.tournament)
        self.assertIsNone(q.elo_system)  # the unselected source is cleared
        self.assertNotEqual(q.slug, 'new')

    def test_form_validation(self):
        from the_warroom.forms import QualifierForm
        base = {'name': 'X', 'start_date': '2026-02-01', 'end_date': '2026-01-01',
                'game_threshold': 3, 'qualifier_places': 4}
        form = QualifierForm({**base, 'source': 'elo'}, user=self.other)
        self.assertFalse(form.is_valid())
        self.assertIn('elo_system', form.errors)
        self.assertIn('end_date', form.errors)

    def test_description_modal_only_when_set(self):
        url = self.qualifier.get_absolute_url()
        self.assertNotContains(self.client.get(url), 'qualifierInfoModal')
        self.qualifier.description = 'Top players earn a **seat** at Worlds.'
        self.qualifier.save()
        resp = self.client.get(url)
        self.assertContains(resp, 'qualifierInfoModal')
        self.assertContains(resp, '<strong>seat</strong>', html=True)

    def test_elo_modal_shows_last_calculated(self):
        q = self.Qualifier.objects.create(
            name="Elo Info Q", start_date=date(2026, 1, 1), end_date=date(2026, 1, 10),
            elo_system=self.system,
        )
        resp = self.client.get(q.get_absolute_url())
        self.assertContains(resp, 'qualifierInfoModal')  # no description, still has info
        self.assertContains(resp, "haven't been calculated yet")

        self.system.last_calculated_at = timezone.now() - timedelta(hours=3)
        self.system.save()
        resp = self.client.get(q.get_absolute_url())
        self.assertContains(resp, 'ratings last updated 3')


class EloLastCalculatedTests(TestCase):
    """EloSystem.last_calculated_at is stamped by successful calculations only."""

    def setUp(self):
        from the_warroom.models import EloSystem
        self.EloSystem = EloSystem

    def test_local_replay_stamps(self):
        from the_warroom.services.elo_service import recompute_system_from
        system = self.EloSystem.objects.create(
            name="Stamp Local", calculation_type=self.EloSystem.CalculationType.LOCAL)
        self.assertIsNone(system.last_calculated_at)
        recompute_system_from(system, datetime(2026, 1, 1, tzinfo=dt_timezone.utc))
        system.refresh_from_db()
        self.assertIsNotNone(system.last_calculated_at)

    def test_rootelo_refresh_stamps_only_on_success(self):
        import requests
        from the_warroom.tasks import _refresh_one_rootelo_system
        system = self.EloSystem.objects.create(
            name="Stamp Root", api_url="https://example.com/feed.json")

        with mock.patch('the_warroom.tasks.requests.get',
                        side_effect=requests.RequestException("down")):
            _refresh_one_rootelo_system(system)
        system.refresh_from_db()
        self.assertIsNone(system.last_calculated_at)

        with mock.patch('the_warroom.tasks.requests.get') as get:
            get.return_value.json.return_value = {'players': {}}
            _refresh_one_rootelo_system(system, dry_run=True)
            system.refresh_from_db()
            self.assertIsNone(system.last_calculated_at)
            _refresh_one_rootelo_system(system)
        system.refresh_from_db()
        self.assertIsNotNone(system.last_calculated_at)

    # ── the feed's updated_at ────────────────────────────────────────────────

    def _refresh_with(self, feed=None, *, json_error=False, **system_kw):
        """Refresh a fresh ROOTELO system from a mocked feed; returns
        (system, summary)."""
        from the_warroom.tasks import _refresh_one_rootelo_system
        system = self.EloSystem.objects.create(
            name=f"Feed {self.EloSystem.objects.count()}",
            api_url="https://example.com/feed.json", **system_kw)
        with mock.patch('the_warroom.tasks.requests.get') as get:
            if json_error:
                get.return_value.json.side_effect = ValueError("not json")
            else:
                get.return_value.json.return_value = feed
            summary = _refresh_one_rootelo_system(system)
        system.refresh_from_db()
        return system, summary

    def test_rootelo_refresh_stamps_the_feeds_updated_at(self):
        expected = datetime(2026, 11, 28, 0, 27, tzinfo=dt_timezone.utc)
        system, summary = self._refresh_with({'updated_at': '2026-11-28 00:27 UTC', 'players': {}})
        self.assertEqual(system.last_calculated_at, expected)
        self.assertEqual(summary['updated_at'], expected)

    def test_rootelo_refresh_accepts_an_iso_updated_at(self):
        system, _ = self._refresh_with({'updated_at': '2026-11-28T00:27:00+00:00', 'players': {}})
        self.assertEqual(system.last_calculated_at, datetime(2026, 11, 28, 0, 27, tzinfo=dt_timezone.utc))

    def test_rootelo_refresh_falls_back_to_now_on_a_bad_updated_at(self):
        for value in ('garbage', '5', '', 12345):
            with self.subTest(value=value):
                before = timezone.now()
                system, summary = self._refresh_with({'updated_at': value, 'players': {}})
                self.assertIsNone(summary['updated_at'])
                self.assertGreaterEqual(system.last_calculated_at, before)
                self.assertLessEqual(system.last_calculated_at, timezone.now())

    def test_rootelo_refresh_clamps_a_future_updated_at_to_now(self):
        ahead = (timezone.now() + timedelta(days=1)).strftime('%Y-%m-%d %H:%M UTC')
        system, _ = self._refresh_with({'updated_at': ahead, 'players': {}})
        self.assertLessEqual(system.last_calculated_at, timezone.now())

    def test_rootelo_refresh_writes_nothing_for_a_bad_feed(self):
        from the_warroom.models import EloParticipant
        for kw in ({'feed': []}, {'feed': {'players': []}}, {'json_error': True}):
            with self.subTest(**{k: repr(v) for k, v in kw.items()}):
                system, summary = self._refresh_with(**kw)
                self.assertTrue(summary['error'])
                self.assertIsNone(system.last_calculated_at)
                self.assertFalse(EloParticipant.objects.filter(elo_system=system).exists())

    def test_rootelo_refresh_still_upserts_players_with_updated_at(self):
        from the_warroom.models import EloParticipant
        player = Profile.objects.create(discord="feedfox")
        system, summary = self._refresh_with(
            {'updated_at': '2026-11-28 00:27 UTC',
             'players': {player.slug: {'elo': 1400, 'rank': 1, 'tier': 'fox', 'games': 57, 'wins': 29.0}}},
            url_key_source=self.EloSystem.UrlKeySource.SLUG)
        self.assertEqual(summary['created'], 1)
        ep = EloParticipant.objects.get(elo_system=system, player=player)
        self.assertEqual((ep.rating, ep.rank, ep.tier), (1400, 1, 'fox'))


class RdlImportTests(TestCase):
    """Root Digital League API import: the API reports a match's tournament
    as a numeric id, which must resolve to a named round, never a stage named
    after the id."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.designer = Profile.objects.create(discord='rdldesigner')
        self.player = Profile.objects.create(discord='rdlplayer', rdl_cannonical_dwd='Player+12')
        self.tournament = Tournament.objects.create(name='Root Digital League')
        self.lh_stage = Stage.objects.create(tournament=self.tournament, name='Landmarks & Hirelings', order=1)
        Round.objects.create(name='LH01', stage=self.lh_stage, tournament=self.tournament, round_number=1)
        Round.objects.create(name='LH02', stage=self.lh_stage, tournament=self.tournament, round_number=2)
        self.hireling = Hireling.objects.create(
            title='Forest Patrol', animal='Cat', designer=self.designer,
            status=StatusChoices.STABLE, official=True)
        self.landmark = Landmark.objects.create(
            title='Lost City', designer=self.designer,
            status=StatusChoices.STABLE, official=True)

        for target in ('the_gatehouse.tasks.send_discord_message_task.delay',
                       'the_warroom.tasks.send_rich_discord_message_task.delay',
                       'the_warroom.services.root_league_api.send_discord_message_task.delay',
                       'the_warroom.tasks.time.sleep'):
            patcher = mock.patch(target)
            setattr(self, target.rsplit('.', 2)[-2] + '_mock', patcher.start())
            self.addCleanup(patcher.stop)
        self.rich_delay = self.send_rich_discord_message_task_mock

    # ── helpers ──

    def _match(self, match_id=1, tournament='27', **kw):
        data = {
            'id': match_id, 'tournament': tournament, 'title': 'Live',
            'hirelings': ['h_cats_p'], 'landmarks': ['lm_lc'],
            'date_closed': '2026-11-20T10:00:00Z', 'date_modified': '2026-11-20T10:00:00Z',
            'turn_timing': 'live', 'deck': 'e&p', 'board_map': 'winter', 'random_suits': True,
            'participants': [{
                'player': 'Player+12', 'player_id': 1, 'coalition': None, 'faction': 'cats',
                'game_score': 30, 'dominance': '', 'tournament_score': '1.00', 'turn_order': 1,
            }],
        }
        data.update(kw)
        return data

    def _response(self, payload, status=200):
        response = mock.Mock(status_code=status)
        response.json.return_value = payload
        if status >= 400:
            import requests
            response.raise_for_status.side_effect = requests.HTTPError(str(status))
        return response

    def _api(self, names_by_id, pages=None):
        """Fake requests.get: name probes answer from names_by_id
        ({'27': 'LH04'}); match listing calls return pages in order."""
        pages = list(pages or [])

        def fake_get(url, params=None, **kwargs):
            params = params or {}
            if 'tournament__name' in params and 'tournament' in params:
                name = names_by_id.get(str(params['tournament']))
                return self._response({'count': 5 if name == params['tournament__name'] else 0})
            if pages:
                return self._response(pages.pop(0))
            return self._response({'results': [], 'next': None})

        patcher = mock.patch('requests.get', side_effect=fake_get)
        get = patcher.start()
        self.addCleanup(patcher.stop)
        return get

    def _probe_calls(self, get):
        return [c for c in get.call_args_list if 'tournament__name' in (c.kwargs.get('params') or {})]

    def _resolve(self, value):
        from the_warroom.services.root_league_api import resolve_league_round
        return resolve_league_round(value, timezone.now(), self.tournament)

    # ── hirelings / landmarks ──

    def test_update_keeps_list_format_hirelings_and_landmarks(self):
        from the_warroom.services.root_league_api import create_game_from_api, update_game_from_api
        self._api({'27': 'LH03'})
        game = create_game_from_api(self._match(tournament='LH03'))
        self.assertEqual(list(game.hirelings.all()), [self.hireling])

        update_game_from_api(game, self._match(tournament='LH03'))

        game.refresh_from_db()
        self.assertEqual(list(game.hirelings.all()), [self.hireling])
        self.assertEqual(list(game.landmarks.all()), [self.landmark])

    # ── tournament id → round ──

    def test_numeric_id_resolves_to_existing_unmapped_round_and_saves_id(self):
        lh03 = Round.objects.create(name='LH03', stage=self.lh_stage, tournament=self.tournament, round_number=3)
        get = self._api({'26': 'LH03'})

        self.assertEqual(self._resolve('26'), lh03)
        lh03.refresh_from_db()
        self.assertEqual(lh03.league_tournament_id, '26')

        get.reset_mock()
        self.assertEqual(self._resolve('26'), lh03)
        get.assert_not_called()

    def test_numeric_id_for_next_round_creates_it_in_the_series_stage(self):
        self._api({'27': 'LH03'})

        game_round = self._resolve('27')

        self.assertEqual(game_round.name, 'LH03')
        self.assertEqual(game_round.stage, self.lh_stage)
        self.assertEqual(game_round.league_tournament_id, '27')
        self.assertFalse(Stage.objects.filter(name='27').exists())

    def test_skipped_round_is_found_by_looking_ahead_and_back(self):
        self._api({'27': 'LH04', '26': 'LH03'})

        self.assertEqual(self._resolve('27').name, 'LH04')
        # LH03 is now a gap between LH02 and LH04
        self.assertEqual(self._resolve('26').name, 'LH03')

    def test_unresolved_id_raises_caches_miss_and_creates_nothing(self):
        from the_warroom.services.root_league_api import UnresolvedLeagueTournament
        get = self._api({})
        stages, rounds = Stage.objects.count(), Round.objects.count()

        with self.assertRaises(UnresolvedLeagueTournament):
            self._resolve('99')
        self.assertEqual((Stage.objects.count(), Round.objects.count()), (stages, rounds))

        get.reset_mock()
        with self.assertRaises(UnresolvedLeagueTournament):
            self._resolve('99')
        get.assert_not_called()

        # Mapping a round in admin applies even while the miss is cached
        lh03 = Round.objects.create(name='LH03', stage=self.lh_stage, tournament=self.tournament,
                                    round_number=3, league_tournament_id='99')
        self.assertEqual(self._resolve('99'), lh03)

    def test_numeric_stage_is_not_a_candidate_prefix(self):
        bad_stage = Stage.objects.create(tournament=self.tournament, name='26', order=2)
        Round.objects.create(name='26', stage=bad_stage, tournament=self.tournament, round_number=1)
        get = self._api({'27': 'LH03'})

        self._resolve('27')

        probed = {c.kwargs['params']['tournament__name'] for c in self._probe_calls(get)}
        self.assertFalse(any(name.isdigit() or name.startswith('2') for name in probed))

    def test_legacy_round_name_uses_prefix_logic(self):
        get = self._api({})

        game_round = self._resolve('LH03')

        self.assertEqual(game_round.name, 'LH03')
        self.assertEqual(game_round.stage, self.lh_stage)
        self.assertEqual(self._probe_calls(get), [])

    def test_get_game_round_refuses_a_numeric_name(self):
        from the_warroom.services.root_league_api import get_game_round, UnresolvedLeagueTournament
        with self.assertRaises(UnresolvedLeagueTournament):
            get_game_round(date_closed=timezone.now(), round_name='26', tournament=self.tournament)

    # ── tasks ──

    def test_import_counts_unresolved_id_as_error(self):
        from the_warroom.tasks import import_league_games
        self._api({}, pages=[{'results': [self._match(tournament='99')], 'next': None}])

        summary = import_league_games()

        self.assertIn('1 errors', summary)
        self.assertFalse(Game.objects.filter(league_id='1').exists())
        fields = self.rich_delay.call_args.kwargs['fields']
        self.assertIn('Unknown RDL tournament id 99', fields[0]['value'])

    def test_update_sends_one_summary_and_skips_unclosed(self):
        from the_warroom.services.root_league_api import create_game_from_api
        from the_warroom.tasks import update_league_games
        self._api({'27': 'LH03'})
        for match_id in (1, 2):
            create_game_from_api(self._match(match_id=match_id))
        modified = {'date_modified': '2026-11-21T10:00:00Z'}
        self._api({'27': 'LH03'}, pages=[
            {'results': [self._match(match_id=1, **modified), self._match(match_id=3, date_closed=None)],
             'next': 'page2'},
            {'results': [self._match(match_id=2, **modified)], 'next': None},
        ])

        summary = update_league_games()

        self.assertIn('2 updated, 1 skipped, 0 errors', summary)
        self.assertEqual(self.rich_delay.call_count, 1)

    def test_update_with_no_results_does_not_crash(self):
        from the_warroom.tasks import update_league_games
        self._api({})
        self.assertIn('0 updated', update_league_games())

    # ── cleanup command ──

    def _numeric_round(self, name='26'):
        stage = Stage.objects.create(tournament=self.tournament, name=name, order=5)
        game_round = Round.objects.create(name=name, stage=stage, tournament=self.tournament, round_number=1)
        game = Game.objects.create(round=game_round, league_id=f'g{name}')
        return stage, game_round, game

    def _fix(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('fix_rdl_numeric_rounds', *args, stdout=out)
        return out.getvalue()

    def test_cleanup_merges_into_existing_round(self):
        lh03 = Round.objects.create(name='LH03', stage=self.lh_stage, tournament=self.tournament, round_number=3)
        stage, numeric, game = self._numeric_round()
        self._api({'26': 'LH03'})

        self._fix('--apply')

        game.refresh_from_db()
        lh03.refresh_from_db()
        self.assertEqual(game.round, lh03)
        self.assertEqual(lh03.league_tournament_id, '26')
        self.assertFalse(Round.objects.filter(pk=numeric.pk).exists())
        self.assertFalse(Stage.objects.filter(pk=stage.pk).exists())

    def test_cleanup_merges_into_round_the_import_already_mapped(self):
        lh03 = Round.objects.create(name='LH03', stage=self.lh_stage, tournament=self.tournament, round_number=3)
        stage, numeric, game = self._numeric_round()
        self._api({'26': 'LH03'})
        # A new LH03 game imported before the cleanup maps the id onto LH03
        self.assertEqual(self._resolve('26'), lh03)

        self._fix('--apply')

        game.refresh_from_db()
        self.assertEqual(game.round, lh03)
        self.assertFalse(Round.objects.filter(pk=numeric.pk).exists())
        self.assertFalse(Stage.objects.filter(pk=stage.pk).exists())

    def test_cleanup_renames_in_order_and_dry_run_changes_nothing(self):
        stage26, round26, game26 = self._numeric_round('26')
        _stage27, round27, game27 = self._numeric_round('27')
        self._api({'26': 'LH03', '27': 'LH04'})

        output = self._fix()
        self.assertIn('Dry run', output)
        round26.refresh_from_db()
        self.assertEqual(round26.name, '26')

        self._fix('--apply')

        round26.refresh_from_db()
        round27.refresh_from_db()
        self.assertEqual((round26.name, round26.stage, round26.league_tournament_id), ('LH03', self.lh_stage, '26'))
        self.assertEqual((round27.name, round27.stage, round27.league_tournament_id), ('LH04', self.lh_stage, '27'))
        self.assertFalse(Stage.objects.filter(name__in=['26', '27']).exists())
        game26.refresh_from_db()
        self.assertEqual(game26.round, round26)


class RdlNewPlayerProfileTests(TestCase):
    """create_efforts_from_api: matching an unknown RDL player to a profile, and
    the user_updates message when a new profile's discord is already taken."""

    def setUp(self):
        self.game = Game.objects.create()
        delay = mock.patch('the_warroom.services.root_league_api.send_discord_message_task.delay')
        self.delay = delay.start()
        self.addCleanup(delay.stop)

    def _import(self, api_discord, player='Newbie+77'):
        from the_warroom.services.root_league_api import create_efforts_from_api
        participants = [{
            'player': player, 'player_id': 5, 'coalition': None, 'faction': 'cats',
            'game_score': 30, 'dominance': '', 'tournament_score': '1.00', 'turn_order': 1,
        }]
        with mock.patch('the_warroom.services.root_league_api.fetch_api_discord_name',
                        return_value=api_discord):
            create_efforts_from_api(self.game, participants)

    def test_real_discord_links_existing_profile_without_dwd(self):
        existing = Profile.objects.create(discord='real_handle')
        with self.captureOnCommitCallbacks(execute=True):
            self._import('real_handle')
        existing.refresh_from_db()
        self.assertEqual(existing.dwd, 'Newbie+0077')
        self.assertFalse(Profile.objects.filter(discord='newbie77').exists())
        self.delay.assert_not_called()

    def test_taken_discord_with_other_dwd_creates_profile_and_notifies(self):
        Profile.objects.create(discord='real_handle', dwd='Someone+0001')
        with self.captureOnCommitCallbacks(execute=True):
            self._import('real_handle')
        self.assertTrue(Profile.objects.filter(discord='newbie77').exists())
        self.delay.assert_called_once()
        message = self.delay.call_args.args[0]
        self.assertIn('newbie77', message)
        self.assertIn('real_handle', message)

    def test_no_message_when_the_import_rolls_back(self):
        from django.db import transaction
        Profile.objects.create(discord='real_handle', dwd='Someone+0001')
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    self._import('real_handle')
                    raise RuntimeError('a later participant failed')
            except RuntimeError:
                pass
        self.assertFalse(Profile.objects.filter(discord='newbie77').exists())
        self.delay.assert_not_called()

    def test_free_discord_creates_profile_without_message(self):
        with self.captureOnCommitCallbacks(execute=True):
            self._import('fresh_handle')
        self.assertTrue(Profile.objects.filter(discord='fresh_handle', dwd='Newbie+0077').exists())
        self.delay.assert_not_called()


class RdlDeletedGamesTests(TestCase):
    """check_all_league_rounds: a game missing from its round's API list is
    deleted only when RDL 404s it, moved when RDL has it under another round,
    and otherwise left alone."""

    def setUp(self):
        self.tournament = Tournament.objects.create(name='Root Digital League')
        self.stage = Stage.objects.create(tournament=self.tournament, name='LH', order=1)
        self.lh04 = Round.objects.create(name='LH04', stage=self.stage, tournament=self.tournament,
                                         round_number=4, league_tournament_id='27')
        self.lh05 = Round.objects.create(name='LH05', stage=self.stage, tournament=self.tournament,
                                         round_number=5, league_tournament_id='28')
        self.listed = {}     # round league_tournament_id / name -> API ids listed for it
        self.details = {}    # league_id -> 404 / 500 / Exception / match dict (a 200)
        self.calls = []

        for target in ('the_warroom.tasks.send_discord_message_task.delay',
                       'the_warroom.tasks.send_rich_discord_message_task.delay',
                       'the_warroom.tasks.time.sleep'):
            patcher = mock.patch(target)
            setattr(self, target.rsplit('.', 2)[-2] + '_mock', patcher.start())
            self.addCleanup(patcher.stop)
        patcher = mock.patch('the_warroom.tasks.requests.get', side_effect=self._get)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ── helpers ──

    def _response(self, payload=None, status=200):
        import requests
        response = mock.Mock(status_code=status)
        response.json.return_value = payload
        if status >= 400:
            response.raise_for_status.side_effect = requests.HTTPError(str(status))
        return response

    def _get(self, url, params=None, **kw):
        from the_warroom.tasks import BASE_URL
        self.calls.append((url, params))
        if url == BASE_URL:
            key = params.get('tournament') or params.get('tournament__name')
            if key not in self.listed:
                return self._response({'detail': 'bad'}, status=400)
            ids = self.listed[key]
            return self._response({'count': len(ids), 'next': None,
                                   'results': [{'id': int(i)} for i in ids]})
        league_id = url[len(BASE_URL):].strip('/')
        answer = self.details.get(league_id, {'id': int(league_id), 'tournament': '27'})
        if answer is Exception:
            import requests
            raise requests.ConnectionError('down')
        if isinstance(answer, int):
            return self._response(None, status=answer)
        return self._response(answer)

    def _games(self, league_round, *ids):
        return [Game.objects.create(round=league_round, league_id=str(i), final=True) for i in ids]

    def _run(self, delete=True):
        from the_warroom.tasks import check_all_league_rounds
        return check_all_league_rounds(delete=delete)

    def _report(self):
        args, kwargs = self.send_rich_discord_message_task_mock.call_args
        return kwargs['title'], {f['name']: f['value'] for f in kwargs['fields']}

    # ── tests ──

    def test_a_game_rdl_404s_is_deleted(self):
        self._games(self.lh04, 1, 2, 3)
        self.listed['27'] = ['1', '2']
        self.details['3'] = 404
        self._run(delete=True)
        self.assertFalse(Game.objects.filter(league_id='3').exists())
        self.assertEqual(Game.objects.filter(round=self.lh04).count(), 2)
        title, fields = self._report()
        self.assertEqual(title, 'RDL Game Sync')
        self.assertIn('LH04: Deleted', fields)

    def test_a_game_rdl_still_has_in_this_round_is_kept(self):
        self._games(self.lh04, 1, 2, 3)
        self.listed.update({'27': ['1', '2'], '28': ['9']})
        self.details['3'] = {'id': 3, 'tournament': '27'}
        results = self._run(delete=True)
        self.assertTrue(Game.objects.filter(league_id='3', round=self.lh04).exists())
        self.assertNotIn('LH04', results)
        self.send_rich_discord_message_task_mock.assert_not_called()

    def test_a_game_rdl_has_under_another_round_is_moved(self):
        g1, _g2, g3 = self._games(self.lh04, 1, 2, 3)
        Effort.objects.create(game=g3, seat=1)
        self.listed['27'] = ['1', '2']
        self.listed['28'] = ['3']
        self.details['3'] = {'id': 3, 'tournament': '28'}
        self._run(delete=True)
        g3.refresh_from_db()
        self.assertEqual(g3.round, self.lh05)
        self.assertEqual(g3.efforts.count(), 1)
        self.assertIn('LH04: Moved to LH05', self._report()[1])

    def test_an_unmapped_tournament_id_is_resolved_like_the_import(self):
        _g1, g2 = self._games(self.lh04, 1, 2)
        self.listed['27'] = ['1']
        self.details['2'] = {'id': 2, 'tournament': '99', 'date_closed': '2026-11-20T10:00:00Z'}
        with mock.patch('the_warroom.tasks.resolve_league_round', return_value=self.lh05) as resolve:
            self._run(delete=True)
        resolve.assert_called_once()
        g2.refresh_from_db()
        self.assertEqual(g2.round, self.lh05)

    def test_an_unresolvable_tournament_id_leaves_the_game(self):
        from the_warroom.services.root_league_api import UnresolvedLeagueTournament
        _g1, g2 = self._games(self.lh04, 1, 2)
        self.listed['27'] = ['1']
        self.details['2'] = {'id': 2, 'tournament': '99', 'date_closed': '2026-11-20T10:00:00Z'}
        with mock.patch('the_warroom.tasks.resolve_league_round',
                        side_effect=UnresolvedLeagueTournament('99')):
            self._run(delete=True)
        g2.refresh_from_db()
        self.assertEqual(g2.round, self.lh04)
        self.assertIn('LH04: Not checked (API error)', self._report()[1])

    def test_a_failed_lookup_leaves_the_game(self):
        self._games(self.lh04, 1, 2, 3)
        self.listed['27'] = ['1']
        self.details['2'] = 500
        self.details['3'] = Exception
        self._run(delete=True)
        self.assertEqual(Game.objects.filter(round=self.lh04).count(), 3)
        self.assertEqual(self._report()[1]['LH04: Not checked (API error)'], '• 2\n• 3')

    def test_nothing_is_deleted_when_a_listed_game_cant_be_looked_up(self):
        self._games(self.lh04, 1, 2, 3)
        self.listed['27'] = ['1', '2']
        self.details = {'1': 404, '2': 404, '3': 404}     # every lookup 404s
        self._run(delete=True)
        self.assertEqual(Game.objects.filter(round=self.lh04).count(), 3)

    def test_a_mapped_round_is_listed_by_its_id(self):
        self._games(self.lh04, 1)
        self.listed['27'] = ['1']
        self.listed['28'] = ['5']
        self._run(delete=True)
        lists = [params for url, params in self.calls if params]
        self.assertIn({'tournament': '27', 'limit': 200}, lists)
        self.assertFalse(any('tournament__name' in p for p in lists))

    def test_an_unmapped_round_is_listed_by_its_name(self):
        legacy = Round.objects.create(name='A08', tournament=self.tournament, round_number=1)
        self._games(legacy, 1)
        self.listed.update({'27': ['9'], '28': ['8'], 'A08': ['1']})
        self._run(delete=True)
        self.assertIn({'tournament__name': 'A08', 'limit': 200}, [p for _u, p in self.calls if p])

    def test_one_rounds_list_failing_doesnt_stop_the_others(self):
        self._games(self.lh04, 1)
        self._games(self.lh05, 5, 6)
        self.listed['28'] = ['5']                          # 27 answers 400
        self.details['6'] = 404
        results = self._run(delete=True)
        self.assertIn('error', results['LH04'])
        self.assertFalse(Game.objects.filter(league_id='6').exists())
        self.assertTrue(Game.objects.filter(league_id='1').exists())

    def test_a_numeric_round_is_skipped(self):
        numeric = Round.objects.create(name='26', stage=self.stage, tournament=self.tournament, round_number=3)
        self._games(numeric, 1)
        self.listed.update({'27': ['9'], '28': ['8']})
        self._run(delete=True)
        self.assertTrue(Game.objects.filter(league_id='1').exists())
        self.assertFalse(any(p and '26' in p.values() for _u, p in self.calls))

    def test_deleting_over_half_a_round_is_refused(self):
        self._games(self.lh04, 1, 2, 3)
        self.listed['27'] = ['1']
        self.details.update({'2': 404, '3': 404})
        self._run(delete=True)
        self.assertEqual(Game.objects.filter(round=self.lh04).count(), 3)
        self.send_discord_message_task_mock.assert_called_once()
        self.assertIn('LH04: Refused (>50%)', self._report()[1])

    def test_a_dry_run_writes_nothing(self):
        g1, g2, g3, _g4, _g5 = self._games(self.lh04, 1, 2, 3, 4, 5)
        self.listed['27'] = ['4', '5']
        self.details.update({'1': 404, '2': {'id': 2, 'tournament': '28'},
                             '3': {'id': 3, 'tournament': '99'}})
        with mock.patch('the_warroom.tasks.resolve_league_round') as resolve:
            self._run(delete=False)
        resolve.assert_not_called()
        self.assertEqual(Game.objects.filter(round=self.lh04).count(), 5)
        title, fields = self._report()
        self.assertEqual(title, 'RDL Game Sync (dry run)')
        self.assertEqual(fields['LH04: Would delete'], '• 1')
        self.assertEqual(fields['LH04: Would move to LH05'], '• 2')
        self.assertEqual(fields['LH04: Would re-check (tournament id 99)'], '• 3')

    def test_a_deletion_is_found_when_the_counts_match(self):
        self._games(self.lh04, 1, 2, 3)
        self.listed['27'] = ['1', '2', '4']                # 3 deleted, 4 not imported yet
        self.details['3'] = 404
        self._run(delete=True)
        self.assertFalse(Game.objects.filter(league_id='3').exists())
