"""Tests for the_gatehouse: site concerns, Discord OAuth login, and webhooks.

The bot's own tests (slash commands, LFG, schedule polls, embeds) live in
the_databot/tests.py alongside the code they exercise.
"""
import io
import shutil
import tempfile
from datetime import date, datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo
from unittest import mock

from urllib.parse import quote

import requests
from PIL import Image
from celery.exceptions import Retry
from django.contrib.auth import login as auth_login
from django.contrib.auth.models import User
from django.contrib.auth.signals import user_logged_in
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.core.management import call_command
from django.db import transaction
from django.http import HttpResponse
from django.template import Context, Template
from django.test import Client, SimpleTestCase, TestCase, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from kombu.exceptions import OperationalError as KombuOperationalError

from the_keep.models import Faction, StatusChoices
from the_warroom.models import Game, Effort
from the_gatehouse.models import (DiscordGuild, Profile, DEFAULT_PROFILE_IMAGE,
                                  GUILDS_REFRESH_MAX_AGE, PlayerSchedule,
                                  general_schedule_for, schedules_for, Website)
from the_gatehouse.services.availability import (local_to_utc_hours, utc_to_local_hours,
                                                 hours_to_bitmask, overlap_count,
                                                 format_hour_12, hour_labels,
                                                 availability_matrix, overlap_summary,
                                                 heat_bucket, reachable_buckets,
                                                 week_start_for, week_grid_cells,
                                                 week_grid_columns, general_pattern_local_slots,
                                                 copy_from_general_utc_hours,
                                                 local_week_cell_shape, utc_instant_token)
from the_gatehouse import views
from the_gatehouse.signals import user_logged_in_handler
from the_gatehouse.services.discord_oauth import update_discord_avatar
from the_gatehouse.services.markdown_utils import (render_description_markdown,
                                                    render_description_plaintext,
                                                    render_inline_markdown)
from the_gatehouse.services.steam_openid import (make_link_token, read_link_token,
                                                 verify_response)
from the_gatehouse.tasks import update_post_status


class _NoLoginSignalMixin:
    """force_login fires user_logged_in, whose handler builds absolute URLs from the
    request and enqueues Discord work — neither of which a bare test request supports.
    None of that is under test here, so disconnect it for the duration.

    Duplicated from the_databot/tests.py rather than shared: both suites need it and
    neither app should import the other's tests."""

    def setUp(self):
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)
        super().setUp()


class UpdatePostStatusTaskTest(TestCase):
    def setUp(self):
        self.six_months_ago = timezone.now() - timedelta(days=180)

        self.designer_profile = Profile.objects.create(
            discord="mirz"
        )

        # Create a faction in TESTING with no recent efforts
        self.old_faction = Faction.objects.create(
            title="Old Faction",
            animal="Fox",
            designer=self.designer_profile,
            status=StatusChoices.TESTING,
            date_updated=self.six_months_ago - timedelta(days=10)
        )

        # Create a faction in TESTING with a recent effort
        self.active_faction = Faction.objects.create(
            title="Active Faction",
            animal="Fox",
            designer=self.designer_profile,
            status=StatusChoices.TESTING,
            type=Faction.TypeChoices.MILITANT,
            date_updated=timezone.now()
        )
        self.new_game=Game.objects.create(

        )
        Effort.objects.create(
            game=self.new_game,
            faction=self.active_faction,
            date_posted=timezone.now()
        )

    def test_status_updated_to_inactive(self):
        update_post_status()  # Moves from TESTING -> DEVELOPMENT
        update_post_status()  # Moves from DEVELOPMENT -> INACTIVE

        self.old_faction.refresh_from_db()
        print("Old faction status:", self.old_faction.status)
        self.assertEqual(self.old_faction.status, StatusChoices.INACTIVE.value)

    def test_status_stays_testing_if_recent_effort(self):
        update_post_status()

        self.active_faction.refresh_from_db()
        self.assertEqual(self.active_faction.status, StatusChoices.TESTING.value)


# ── /schedule Discord command ────────────────────────────────────────────────

class InlineGuildSyncOnLoginTests(TestCase):
    """Login refreshes Discord guilds INLINE when the cached group can't be trusted.

    A returning player already has group='P' persisted, so @player_required passes and
    the async refresh is fine. But a first login (never synced) or a still-Outcast user
    renders against a stale group and gets bounced. Those cases sync on the request
    thread, under a budget, so the group is right before the user's first click.

    These tests keep user_logged_in_handler CONNECTED (unlike _NoLoginSignalMixin) since
    the handler is what's under test; the Discord calls and Celery sends are mocked.
    """

    WW_GUILD = [{'id': 'ww-guild'}]

    def setUp(self):
        self.user = User.objects.create_user(username='newbie', password='pw')
        self.profile = self.user.profile
        # Every test patches the Discord boundary; nothing here touches the network.
        for target in ('send_discord_message_task', 'update_discord_avatar_task'):
            p = mock.patch(f'the_gatehouse.signals.{target}')
            p.start()
            self.addCleanup(p.stop)
        # The handler now consults discord_refresh_capability before raising the flag or
        # enqueuing. These users have no SocialAccount, so the real predicate returns
        # 'no_account' and nothing would be enqueued at all. Tests that specifically
        # exercise the no-capability path override this locally.
        # Patched where signals BOUND it (module-level import at signals.py:22), not at
        # its definition -- tasks.py imports it inside the function body, so that call
        # site is patched on the discord_oauth path instead.
        self.capability = mock.patch(
            'the_gatehouse.signals.discord_refresh_capability', return_value='ok')
        self.capability.start()
        self.addCleanup(self._stop_capability)

    def _stop_capability(self):
        """Idempotent: tests that stop the patch early to test the no-token path."""
        try:
            self.capability.stop()
        except RuntimeError:
            pass
    def _login(self):
        """Log in with the signal connected; returns the mocked async task.

        Fires the signal by logging the user in directly against a REAL request from
        RequestFactory, with session + messages attached. client.login() builds a bare
        request with no SERVER_NAME and no message storage, which the handler needs for
        its absolute URLs and welcome message — that's why the rest of the suite
        disconnects the handler, but here the handler is the thing under test.
        """
        request = RequestFactory().get('/')
        SessionMiddleware(lambda r: None).process_request(request)
        request._messages = FallbackStorage(request)
        with mock.patch('the_gatehouse.signals.refresh_user_guilds_task') as task:
            # The async hand-off is wrapped in transaction.on_commit, which never runs
            # inside TestCase's rolled-back transaction unless captured.
            with self.captureOnCommitCallbacks(execute=True):
                auth_login(request, self.user,
                           backend='django.contrib.auth.backends.ModelBackend')
        request.session.save()
        return task

    def _patch_discord(self, guilds, display_name='Newbie'):
        """Patch the Discord boundary as imported inside refresh_user_guilds."""
        guilds_p = mock.patch(
            'the_gatehouse.services.discord_oauth.get_user_guilds', return_value=guilds)
        name_p = mock.patch(
            'the_gatehouse.services.discord_oauth.get_discord_display_name',
            return_value=display_name)
        derive_p = mock.patch(
            'the_gatehouse.services.discord_oauth.derive_guild_membership',
            return_value=(bool(guilds), False, False, False))
        update_p = mock.patch(
            'the_gatehouse.services.discord_oauth.update_user_guilds')
        # refresh_user_guilds imports the predicate INSIDE the function, so it resolves
        # on the discord_oauth module -- separate from the signals-level patch in setUp
        # that gates whether the flag is raised at all. Both are needed.
        cap_p = mock.patch(
            'the_gatehouse.services.discord_oauth.discord_refresh_capability',
            return_value='ok')
        patches = (guilds_p, name_p, derive_p, update_p, cap_p)
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        return mocks[0], mocks[1]

    def test_first_login_in_ww_promotes_inline(self):
        """The bug: a brand-new WW member must be group P before their first click."""
        self._patch_discord(self.WW_GUILD)
        self._login()
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.group, 'P')
        self.assertTrue(self.profile.player)
        self.assertFalse(self.profile.guilds_refreshing)
        self.assertIsNotNone(self.profile.guilds_synced_at)

    def test_successful_inline_sync_does_not_also_enqueue_task(self):
        """Guards the double-refresh bug: no redundant Celery job after an inline sync."""
        self._patch_discord(self.WW_GUILD)
        task = self._login()
        task.delay.assert_not_called()

    def test_returning_player_makes_no_inline_discord_call(self):
        """Regression guard for the outage: the common path must stay fully async."""
        self.profile.group = 'P'
        self.profile.guilds_synced_at = timezone.now()
        self.profile.save(update_fields=['group', 'guilds_synced_at'])

        get_guilds, _ = self._patch_discord(self.WW_GUILD)
        task = self._login()

        get_guilds.assert_not_called()
        task.delay.assert_called_once_with(self.user.id)
        self.profile.refresh_from_db()
        # Change 4: a returning player keeps the background refresh but is never shown
        # the spinner -- they were never blocked on the result.
        self.assertFalse(self.profile.guilds_refreshing)

    def test_discord_failure_falls_back_to_async(self):
        """None means API failure: never demote, keep the spinner, hand off to Celery."""
        self._patch_discord(None)
        task = self._login()

        task.delay.assert_called_once_with(self.user.id)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.group, 'O')
        self.assertTrue(self.profile.guilds_refreshing)
        # A True flag with a NULL timestamp now reads as instantly stale, so the raise
        # must stamp it or the spinner it exists for never renders.
        self.assertIsNotNone(self.profile.guilds_refresh_started_at)

    def test_login_survives_discord_exception(self):
        """A Discord outage must never break login itself."""
        with mock.patch('the_gatehouse.services.discord_oauth.get_user_guilds',
                        side_effect=RuntimeError('discord down')):
            task = self._login()

        task.delay.assert_called_once_with(self.user.id)
        self.profile.refresh_from_db()
        self.assertTrue(self.profile.guilds_refreshing)
        self.assertIsNotNone(self.profile.guilds_refresh_started_at)

    def test_non_ww_user_stays_outcast(self):
        self._patch_discord([])
        self._login()
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.group, 'O')
        self.assertFalse(self.profile.player)

    def test_discord_id_backfill_is_not_clobbered_by_inline_sync(self):
        """The handler's own save() must not write its stale copy over the fresh group."""
        self._patch_discord(self.WW_GUILD)
        with mock.patch('the_gatehouse.signals.get_discord_id', return_value='42'):
            self._login()
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.discord_id, '42')
        self.assertEqual(self.profile.group, 'P')


class RefreshUserGuildsBudgetTests(TestCase):
    """The inline path is bounded by a monotonic deadline, not per-call timeouts."""

    def setUp(self):
        self.user = User.objects.create_user(username='budget', password='pw')
        # These users have no SocialAccount, so the real predicate returns 'no_account'
        # and every refresh below would short-circuit to NO_TOKEN before any HTTP.
        cap_p = mock.patch(
            'the_gatehouse.services.discord_oauth.discord_refresh_capability',
            return_value='ok')
        cap_p.start()
        self.addCleanup(cap_p.stop)

    def _fake_clock(self):
        """A monotonic clock the test advances explicitly, via clock.advance(n)."""
        class Clock:
            now = 0.0
            def __call__(self):
                return self.now
            def advance(self, seconds):
                self.now += seconds
        return Clock()

    def test_budget_exhaustion_skips_the_cosmetic_display_name(self):
        """Group promotion gates access; the nickname can wait for the async task."""
        from the_gatehouse import tasks

        clock = self._fake_clock()

        def slow_guilds(user, timeout=None):
            clock.advance(99)   # a slow Discord eats the whole budget
            return [{'id': 'ww-guild'}]

        with mock.patch.object(tasks.time, 'monotonic', clock), \
             mock.patch('the_gatehouse.services.discord_oauth.get_user_guilds',
                        side_effect=slow_guilds), \
             mock.patch('the_gatehouse.services.discord_oauth.update_user_guilds'), \
             mock.patch('the_gatehouse.services.discord_oauth.derive_guild_membership',
                        return_value=(True, False, False, False)), \
             mock.patch('the_gatehouse.services.discord_oauth.get_discord_display_name'
                        ) as name:
            ok = tasks.refresh_user_guilds(self.user, budget=6)

        # The group promotion still landed and was saved...
        self.assertIs(ok, tasks.GuildSyncResult.OK)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.group, 'P')
        # ...but the optional display-name lookup was skipped.
        name.assert_not_called()

    def test_exhausted_budget_before_first_call_is_transient(self):
        from the_gatehouse import tasks

        clock = self._fake_clock()
        clock.now = 99   # already past the deadline when we start

        with mock.patch.object(tasks.time, 'monotonic', clock), \
             mock.patch('the_gatehouse.services.discord_oauth.get_user_guilds'
                        ) as get_guilds:
            ok = tasks.refresh_user_guilds(self.user, budget=-1)

        # TRANSIENT, not NO_TOKEN: a spent budget is exactly what a retry fixes.
        self.assertIs(ok, tasks.GuildSyncResult.TRANSIENT)
        get_guilds.assert_not_called()

    def test_no_budget_means_no_timeout_override(self):
        """The async task path must keep the historical per-call 5s defaults."""
        from the_gatehouse import tasks

        with mock.patch('the_gatehouse.services.discord_oauth.get_user_guilds',
                        return_value=[]) as get_guilds, \
             mock.patch('the_gatehouse.services.discord_oauth.update_user_guilds'), \
             mock.patch('the_gatehouse.services.discord_oauth.derive_guild_membership',
                        return_value=(False, False, False, False)), \
             mock.patch('the_gatehouse.services.discord_oauth.get_discord_display_name',
                        return_value='x'):
            tasks.refresh_user_guilds(self.user)

        self.assertEqual(get_guilds.call_args.kwargs, {})


class FinishingSigninViewTests(_NoLoginSignalMixin, TestCase):
    """The interstitial holds a user whose sync didn't finish, then routes them on."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='holder', password='pw')
        self.profile = self.user.profile
        self.client.force_login(self.user)
        self.url = reverse('finishing-signin')

    def test_holds_while_refreshing(self):
        self.profile.guilds_refreshing = True
        self.profile.guilds_refresh_started_at = timezone.now()
        self.profile.save(update_fields=['guilds_refreshing',
                                         'guilds_refresh_started_at'])
        response = self.client.get(self.url, {'next': '/some/page/'})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'the_gatehouse/finishing_signin.html')

    def test_forwards_to_next_once_synced_and_player(self):
        self.profile.group = 'P'
        self.profile.guilds_refreshing = False
        self.profile.save(update_fields=['group', 'guilds_refreshing'])
        response = self.client.get(self.url, {'next': '/some/page/'})
        self.assertRedirects(response, '/some/page/', fetch_redirect_response=False)

    def test_non_player_is_not_ping_ponged_back_to_next(self):
        """Sync finished and they're genuinely not in WW: route explicitly, not via next."""
        self.profile.group = 'O'
        self.profile.guilds_refreshing = False
        self.profile.save(update_fields=['group', 'guilds_refreshing'])
        response = self.client.get(self.url, {'next': '/some/page/'})
        self.assertRedirects(response, reverse('woodland-warriors-info'),
                             fetch_redirect_response=False)

    def test_rejects_off_host_next(self):
        self.profile.group = 'P'
        self.profile.guilds_refreshing = False
        self.profile.save(update_fields=['group', 'guilds_refreshing'])
        response = self.client.get(self.url, {'next': 'https://evil.example.com/'})
        self.assertRedirects(response, reverse('site-home'),
                             fetch_redirect_response=False)


class PlayerRequiredInterstitialTests(_NoLoginSignalMixin, TestCase):
    """@player_required sends a mid-sync user to the interstitial, not the WW info page."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='gated', password='pw')
        self.profile = self.user.profile
        self.factory = RequestFactory()

    def _run_decorator(self, path='/gated/page/?x=1'):
        @views.player_required
        def view(request):
            return HttpResponse('ok')

        request = self.factory.get(path)
        request.user = self.user
        return view(request)

    def test_redirects_to_interstitial_while_refreshing(self):
        self.profile.guilds_refreshing = True
        self.profile.guilds_refresh_started_at = timezone.now()
        self.profile.save(update_fields=['guilds_refreshing',
                                         'guilds_refresh_started_at'])
        response = self._run_decorator()
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('finishing-signin'), response.url)
        # The query string must survive the round trip.
        self.assertIn('x%3D1', response.url)

    def test_redirects_to_ww_info_when_not_refreshing(self):
        self.profile.guilds_refreshing = False
        self.profile.save(update_fields=['guilds_refreshing'])
        response = self._run_decorator()
        self.assertRedirects(response, reverse('woodland-warriors-info'),
                             fetch_redirect_response=False)


class SubmissionsTabPrivacyTests(_NoLoginSignalMixin, TestCase):
    """A profile's Submissions tab (submitted + rejected posts) is private: only
    the owner and admins see the tab or can load its content."""

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.other = User.objects.create_user(username='other', password='pw')
        self.admin = User.objects.create_user(username='admin', password='pw')
        self.admin.profile.group = Profile.GroupChoices.ADMIN
        self.admin.profile.save(update_fields=['group'])
        self.player = self.owner.profile
        self.profile_url = reverse('player-detail', args=[self.player.slug])
        self.submitted_url = reverse('submitted-components', args=[self.player.slug])

    def _submit(self, title, status):
        return Faction.objects.create(title=title, animal="Fox", designer=self.player,
                                      submitted_by=self.player, status=status)

    def _tab_shown(self, user=None):
        if user:
            self.client.force_login(user)
        content = self.client.get(self.profile_url).content.decode()
        return 'submissions-tab' in content

    def test_owner_sees_the_tab_with_a_lock(self):
        self._submit("Pending Faction", StatusChoices.SUBMITTED)
        self.client.force_login(self.owner)
        content = self.client.get(self.profile_url).content.decode()
        self.assertIn('submissions-tab', content)
        self.assertIn('bi-lock-fill', content)

    def test_admin_sees_the_tab_on_someone_elses_profile(self):
        self._submit("Pending Faction", StatusChoices.SUBMITTED)
        self.assertTrue(self._tab_shown(self.admin))

    def test_other_user_does_not_see_the_tab(self):
        self._submit("Pending Faction", StatusChoices.SUBMITTED)
        self.assertFalse(self._tab_shown(self.other))

    def test_logged_out_visitor_does_not_see_the_tab(self):
        self._submit("Pending Faction", StatusChoices.SUBMITTED)
        self.assertFalse(self._tab_shown())

    def test_only_rejected_posts_still_show_the_tab(self):
        self._submit("Rejected Faction", StatusChoices.REJECTED)
        self.assertTrue(self._tab_shown(self.owner))

    def test_no_submissions_means_no_tab(self):
        self.assertFalse(self._tab_shown(self.owner))

    def _load_submitted(self, user=None):
        if user:
            self.client.force_login(user)
        return self.client.get(self.submitted_url, headers={'HX-Request': 'true'})

    def test_owner_and_admin_can_load_the_content(self):
        self._submit("Pending Faction", StatusChoices.SUBMITTED)
        self._submit("Rejected Faction", StatusChoices.REJECTED)
        for user in (self.owner, self.admin):
            with self.subTest(user=user.username):
                response = self._load_submitted(user)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "Pending Faction")
                self.assertContains(response, "Rejected Faction")

    def test_other_user_and_visitor_get_404_from_the_content_endpoint(self):
        self._submit("Pending Faction", StatusChoices.SUBMITTED)
        self.assertEqual(self._load_submitted().status_code, 404)
        self.assertEqual(self._load_submitted(self.other).status_code, 404)


class GuildsRefreshStalenessTests(TestCase):
    """guilds_refresh_in_progress expires a flag nothing ever cleared.

    This is the safety net the whole fix rests on: no sweep task, no admin action, no
    migration backfill -- a stranded profile simply reads as not-refreshing once the
    window passes.
    """

    def setUp(self):
        self.profile = User.objects.create_user(username='stale', password='pw').profile

    def test_a_fresh_flag_reads_as_in_progress(self):
        self.profile.guilds_refreshing = True
        self.profile.guilds_refresh_started_at = timezone.now() - timedelta(seconds=10)
        self.assertTrue(self.profile.guilds_refresh_in_progress)

    def test_an_old_flag_reads_as_stale(self):
        self.profile.guilds_refreshing = True
        self.profile.guilds_refresh_started_at = timezone.now() - timedelta(minutes=10)
        self.assertFalse(self.profile.guilds_refresh_in_progress)

    def test_a_flag_with_no_timestamp_reads_as_stale(self):
        """The production-recovery case: rows stranded BEFORE the timestamp field existed
        got NULL from the AddField default, so the migration alone freed them."""
        self.profile.guilds_refreshing = True
        self.profile.guilds_refresh_started_at = None
        self.assertFalse(self.profile.guilds_refresh_in_progress)

    def test_a_cleared_flag_is_never_in_progress(self):
        self.profile.guilds_refreshing = False
        self.profile.guilds_refresh_started_at = timezone.now()
        self.assertFalse(self.profile.guilds_refresh_in_progress)


class RefreshUserGuildsTaskTerminalTests(TestCase):
    """Every terminal path in refresh_user_guilds_task clears the flag -- and only the
    terminal ones do. A pending retry must KEEP it, or the spinner drops while work is
    still queued."""

    def setUp(self):
        self.user = User.objects.create_user(username='terminal', password='pw')
        self.profile = self.user.profile
        self.profile.guilds_refreshing = True
        self.profile.guilds_refresh_started_at = timezone.now()
        self.profile.save(update_fields=['guilds_refreshing',
                                         'guilds_refresh_started_at'])

    def test_a_no_token_user_terminates_instead_of_retrying(self):
        """Headline regression: strand route #1. A permanent failure must not be routed
        through the transient-retry path, where a deploy could drop it forever."""
        from the_gatehouse import tasks

        with mock.patch.object(tasks.refresh_user_guilds_task, 'retry') as retry, \
             mock.patch('the_gatehouse.tasks.refresh_user_guilds',
                        return_value=tasks.GuildSyncResult.NO_TOKEN):
            tasks.refresh_user_guilds_task(self.user.id)

        retry.assert_not_called()
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.guilds_refreshing)
        self.assertIsNone(self.profile.guilds_refresh_started_at)
        # A failed refresh must NOT claim a sync: guilds_synced_at gates needs_sync_now,
        # so stamping it here would suppress the inline retry on the next login.
        self.assertIsNone(self.profile.guilds_synced_at)

    def test_a_pending_retry_does_not_clear_the_flag(self):
        from the_gatehouse import tasks

        with mock.patch('the_gatehouse.tasks.refresh_user_guilds',
                        return_value=tasks.GuildSyncResult.TRANSIENT):
            with self.assertRaises(Retry):
                tasks.refresh_user_guilds_task(self.user.id)

        self.profile.refresh_from_db()
        self.assertTrue(self.profile.guilds_refreshing)

    def test_a_queued_retry_re_stamps_the_timestamp(self):
        """Otherwise the retry ladder (30+60+90s) races GUILDS_REFRESH_MAX_AGE and the
        flag can age out mid-flight, dropping the spinner while work is still queued."""
        from the_gatehouse import tasks

        old = timezone.now() - timedelta(minutes=4)
        self.profile.guilds_refresh_started_at = old
        self.profile.save(update_fields=['guilds_refresh_started_at'])

        with mock.patch('the_gatehouse.tasks.refresh_user_guilds',
                        return_value=tasks.GuildSyncResult.TRANSIENT):
            with self.assertRaises(Retry):
                tasks.refresh_user_guilds_task(self.user.id)

        self.profile.refresh_from_db()
        self.assertGreater(self.profile.guilds_refresh_started_at, old)
        self.assertTrue(self.profile.guilds_refresh_in_progress)

    def test_exhausted_retries_clear_without_claiming_a_sync(self):
        from the_gatehouse import tasks

        task = tasks.refresh_user_guilds_task
        # Task.request is a read-only property backed by a stack; push_request is the
        # supported way to stage a request state for a direct (non-worker) call.
        task.push_request(retries=task.max_retries)
        self.addCleanup(task.pop_request)
        with mock.patch('the_gatehouse.tasks.refresh_user_guilds',
                        return_value=tasks.GuildSyncResult.TRANSIENT):
            task(self.user.id)

        self.profile.refresh_from_db()
        self.assertFalse(self.profile.guilds_refreshing)
        self.assertIsNone(self.profile.guilds_refresh_started_at)
        self.assertIsNone(self.profile.guilds_synced_at)

    def test_an_unexpected_error_is_terminal_and_clears(self):
        from the_gatehouse import tasks

        with mock.patch('the_gatehouse.tasks.refresh_user_guilds',
                        side_effect=RuntimeError('boom')):
            tasks.refresh_user_guilds_task(self.user.id)

        self.profile.refresh_from_db()
        self.assertFalse(self.profile.guilds_refreshing)

    def test_a_profile_whose_user_cannot_be_loaded_is_cleared(self):
        """A bare return here would strand the flag with no task left to clear it."""
        from the_gatehouse import tasks

        # The profile row still points at the user; the task just can't load it.
        with mock.patch('django.contrib.auth.models.UserManager.get_queryset',
                        return_value=User.objects.none()):
            tasks.refresh_user_guilds_task(self.user.id)

        self.profile.refresh_from_db()
        self.assertFalse(self.profile.guilds_refreshing)
        self.assertIsNone(self.profile.guilds_refresh_started_at)

    def test_a_deleted_user_detaches_its_profile_and_the_window_frees_it(self):
        """Profile.user is on_delete=SET_NULL, so deleting the user leaves a profile the
        orphan lookup can no longer find. The staleness window is what frees those --
        documented here so the dead-looking lookup above isn't mistaken for the fix."""
        user_id = self.user.id
        self.user.delete()

        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.user_id)
        self.assertFalse(Profile.objects.filter(user_id=user_id).exists())
        # Still flagged in the DB, but it reads as stale once the window passes.
        self.assertTrue(self.profile.guilds_refreshing)
        self.profile.guilds_refresh_started_at = timezone.now() - timedelta(minutes=10)
        self.assertFalse(self.profile.guilds_refresh_in_progress)


class UnusableTokenReportTests(TestCase):
    """A Discord account whose token stopped working is a real fault and must surface --
    but at most once a day, since it would otherwise re-report on every single login."""

    def setUp(self):
        self.user = User.objects.create_user(username='revoked', password='pw')
        cache.clear()
        self.addCleanup(cache.clear)

    def _refresh(self, capability):
        from the_gatehouse import tasks
        with mock.patch(
            'the_gatehouse.services.discord_oauth.discord_refresh_capability',
            return_value=capability), \
             mock.patch('the_gatehouse.tasks.send_discord_message_task') as send:
            result = tasks.refresh_user_guilds(self.user)
        return result, send

    def test_a_revoked_token_is_reported(self):
        from the_gatehouse import tasks

        result, send = self._refresh('no_token')

        self.assertIs(result, tasks.GuildSyncResult.NO_TOKEN)
        send.delay.assert_called_once()
        self.assertEqual(send.delay.call_args.kwargs['category'], 'report')

    def test_an_admin_password_login_is_not_reported(self):
        """'no_account' is the ordinary ModelBackend login (Django admin), not a fault."""
        from the_gatehouse import tasks

        result, send = self._refresh('no_account')

        self.assertIs(result, tasks.GuildSyncResult.NO_TOKEN)
        send.delay.assert_not_called()

    def test_the_report_is_sent_at_most_once_a_day(self):
        """An alert that repeats on every login is an alert that gets muted."""
        _, first = self._refresh('no_token')
        _, second = self._refresh('no_token')

        first.delay.assert_called_once()
        second.delay.assert_not_called()


class LoginFlagIsRaisedOnlyWhenNeededTests(TestCase):
    """Change 4: the flag is raised only for users whose cached group can't be trusted
    AND whose refresh could actually start."""

    def setUp(self):
        self.user = User.objects.create_user(username='gatekeep', password='pw')
        self.profile = self.user.profile
        for target in ('send_discord_message_task', 'update_discord_avatar_task'):
            p = mock.patch(f'the_gatehouse.signals.{target}')
            p.start()
            self.addCleanup(p.stop)

    def _login(self, delay_side_effect=None):
        request = RequestFactory().get('/')
        SessionMiddleware(lambda r: None).process_request(request)
        request._messages = FallbackStorage(request)
        with mock.patch('the_gatehouse.signals.refresh_user_guilds_task') as task:
            if delay_side_effect is not None:
                task.delay.side_effect = delay_side_effect
            with self.captureOnCommitCallbacks(execute=True):
                auth_login(request, self.user,
                           backend='django.contrib.auth.backends.ModelBackend')
        request.session.save()
        return task

    def test_an_admin_password_login_never_raises_the_flag(self):
        """Strand route #1: no SocialAccount means nothing can ever clear a flag, and the
        old code still enqueued a task that burned its whole 180s ladder finding out."""
        with mock.patch('the_gatehouse.signals.discord_refresh_capability',
                        return_value='no_account'), \
             mock.patch('the_gatehouse.tasks.send_discord_message_task') as send:
            task = self._login()

        self.profile.refresh_from_db()
        self.assertFalse(self.profile.guilds_refreshing)
        self.assertIsNone(self.profile.guilds_refresh_started_at)
        task.delay.assert_not_called()
        send.delay.assert_not_called()

    def test_a_dead_broker_at_login_does_not_strand_anyone(self):
        """The flag commits True before the post-commit enqueue runs. Without the catch,
        a Redis outage strands every user who logs in during it -- and 500s the login."""
        with mock.patch('the_gatehouse.signals.discord_refresh_capability',
                        return_value='ok'), \
             mock.patch('the_gatehouse.signals.refresh_user_guilds',
                        return_value=None):
            self._login(delay_side_effect=KombuOperationalError('redis down'))

        self.profile.refresh_from_db()
        self.assertFalse(self.profile.guilds_refreshing)
        self.assertIsNone(self.profile.guilds_refresh_started_at)

    def test_a_discord_id_resolved_on_a_no_sync_login_still_persists(self):
        """dirty_fields can now be empty, and Django SKIPS a save() with an empty
        update_fields -- which would silently drop this write."""
        self.profile.group = 'P'
        self.profile.guilds_synced_at = timezone.now()   # needs_sync_now is False
        self.profile.save(update_fields=['group', 'guilds_synced_at'])

        with mock.patch('the_gatehouse.signals.discord_refresh_capability',
                        return_value='ok'), \
             mock.patch('the_gatehouse.signals.get_discord_id', return_value='4242'):
            self._login()

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.discord_id, '4242')
        self.assertFalse(self.profile.guilds_refreshing)


class GuildsRefreshingPollerRenderTests(TestCase):
    """The poller must disappear for a stale flag -- this is what protects the E/P cohort
    from an unbounded every-2s XHR on every page."""

    TEMPLATE = "{% include 'includes/_guilds_refreshing_poller.html' %}"

    def setUp(self):
        self.user = User.objects.create_user(username='poller', password='pw')
        self.profile = self.user.profile

    def _render(self):
        return Template(self.TEMPLATE).render(Context({'user': self.user}))

    def test_the_poller_renders_for_a_fresh_flag(self):
        self.profile.guilds_refreshing = True
        self.profile.guilds_refresh_started_at = timezone.now()
        self.profile.save(update_fields=['guilds_refreshing',
                                         'guilds_refresh_started_at'])
        self.assertIn('/profile/guilds-status/', self._render())

    def test_the_poller_is_absent_for_a_stale_flag(self):
        self.profile.guilds_refreshing = True
        self.profile.guilds_refresh_started_at = timezone.now() - timedelta(minutes=10)
        self.profile.save(update_fields=['guilds_refreshing',
                                         'guilds_refresh_started_at'])
        self.assertNotIn('/profile/guilds-status/', self._render())

    def test_the_poller_carries_a_cap_longer_than_the_staleness_window(self):
        """A 3m cap would strip the poller before a legitimately slow 5m sync goes stale,
        leaving a spinner that never clears. The cap must outlast the window."""
        self.profile.guilds_refreshing = True
        self.profile.guilds_refresh_started_at = timezone.now()
        self.profile.save(update_fields=['guilds_refreshing',
                                         'guilds_refresh_started_at'])
        self.assertIn('wait 6m then remove me', self._render())
        self.assertGreater(timedelta(minutes=6), GUILDS_REFRESH_MAX_AGE)


class _AvatarTestMixin:
    """Helpers for driving update_discord_avatar without touching the network."""

    @staticmethod
    def _png_bytes(size=(1024, 1024)):
        buffer = io.BytesIO()
        Image.new('RGBA', size, (10, 200, 90, 255)).save(buffer, format='PNG')
        return buffer.getvalue()

    def _write_avatar(self, user, avatar='abc', status=200):
        """Run the avatar download the way the Celery task does."""
        social = type('SA', (), {
            'extra_data': {'id': '80351110224678912', 'avatar': avatar}
        })()
        response = type('Resp', (), {
            'content': self._png_bytes(), 'status_code': status
        })()
        with mock.patch(
            'the_gatehouse.services.discord_oauth.SocialAccount'
        ) as social_mock, mock.patch(
            'the_gatehouse.services.discord_oauth.requests.get',
            return_value=response,
        ):
            social_mock.objects.filter.return_value.first.return_value = social
            return update_discord_avatar(user, force=True)


class ProfileAvatarConcurrencyTests(_AvatarTestMixin, TestCase):
    """Profile.image is written by a Celery task while requests hold their own
    in-memory copy of the profile. Profile.save() used to delete whichever file
    it considered 'old', which meant a stale copy deleted the avatar the worker
    had just downloaded and reverted the pointer to the default.
    """

    def setUp(self):
        self.media_root = tempfile.mkdtemp(prefix='avatar-tests-')
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)
        patcher = override_settings(MEDIA_ROOT=self.media_root)
        patcher.enable()
        self.addCleanup(patcher.disable)

        self.user = User.objects.create_user(username='avataruser', password='x')
        self.user.refresh_from_db()

    def test_stale_bare_save_keeps_avatar(self):
        """A request that loaded the profile BEFORE the avatar landed must not
        delete the file or revert the pointer when it saves its own change."""
        stale = Profile.objects.get(pk=self.user.profile.pk)
        self.assertEqual(stale.image.name, DEFAULT_PROFILE_IMAGE)

        self._write_avatar(User.objects.get(pk=self.user.pk))
        written = Profile.objects.get(pk=self.user.profile.pk).image.name
        self.assertNotEqual(written, DEFAULT_PROFILE_IMAGE)

        stale.player_onboard = True
        stale.save()

        final = Profile.objects.get(pk=self.user.profile.pk)
        self.assertEqual(final.image.name, written)
        self.assertTrue(final.image.storage.exists(final.image.name))
        # The edit the request actually intended must still persist.
        self.assertTrue(final.player_onboard)

    def test_update_fields_save_leaves_image_file_alone(self):
        """The deletion check runs before super().save(), so a save that doesn't
        write `image` used to delete the file while leaving the DB pointer intact
        — a valid-looking path aimed at nothing."""
        stale = Profile.objects.get(pk=self.user.profile.pk)
        self._write_avatar(User.objects.get(pk=self.user.pk))
        written = Profile.objects.get(pk=self.user.profile.pk).image.name

        stale.player_onboard = True
        stale.save(update_fields=['player_onboard'])

        final = Profile.objects.get(pk=self.user.profile.pk)
        self.assertEqual(final.image.name, written)
        self.assertTrue(final.image.storage.exists(final.image.name))

    def test_genuine_replacement_still_cleans_up_old_file(self):
        """The original cleanup behaviour must survive the fix."""
        self._write_avatar(User.objects.get(pk=self.user.pk))
        first = Profile.objects.get(pk=self.user.profile.pk).image.name

        self._write_avatar(User.objects.get(pk=self.user.pk), avatar='zzz')

        final = Profile.objects.get(pk=self.user.profile.pk)
        self.assertNotEqual(final.image.name, first)
        self.assertTrue(final.image.storage.exists(final.image.name))
        self.assertFalse(final.image.storage.exists(first))

    def test_deliberate_reset_to_default_still_works(self):
        """repair_profile_avatars resets via queryset update, which bypasses the
        stale-revert guard in save()."""
        self._write_avatar(User.objects.get(pk=self.user.pk))
        profile = Profile.objects.get(pk=self.user.profile.pk)

        Profile.objects.filter(pk=profile.pk).update(image=DEFAULT_PROFILE_IMAGE)

        self.assertEqual(
            Profile.objects.get(pk=profile.pk).image.name, DEFAULT_PROFILE_IMAGE
        )

    def test_saved_avatar_is_really_webp(self):
        """The upload path always produces a .webp name, so the bytes must be
        WebP too rather than PNG under a .webp extension."""
        self._write_avatar(User.objects.get(pk=self.user.pk))
        profile = Profile.objects.get(pk=self.user.profile.pk)

        self.assertTrue(profile.image.name.endswith('.webp'))
        self.assertEqual(Image.open(profile.image.path).format, 'WEBP')

    def test_user_without_custom_avatar_gets_discord_default(self):
        """A falsy avatar hash used to return early, leaving the profile unset."""
        result = self._write_avatar(User.objects.get(pk=self.user.pk), avatar=None)

        profile = Profile.objects.get(pk=self.user.profile.pk)
        self.assertIsNotNone(result)
        self.assertNotEqual(profile.image.name, DEFAULT_PROFILE_IMAGE)
        self.assertTrue(profile.image.storage.exists(profile.image.name))


class RepairProfileAvatarsCommandTests(_AvatarTestMixin, TestCase):

    def setUp(self):
        self.media_root = tempfile.mkdtemp(prefix='avatar-repair-')
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)
        patcher = override_settings(MEDIA_ROOT=self.media_root)
        patcher.enable()
        self.addCleanup(patcher.disable)

        self.user = User.objects.create_user(username='repairuser', password='x')
        self.user.refresh_from_db()

    def _break_avatar(self):
        """Point the profile at a file that isn't there, the dead-link state."""
        self._write_avatar(User.objects.get(pk=self.user.pk))
        profile = Profile.objects.get(pk=self.user.profile.pk)
        profile.image.storage.delete(profile.image.name)
        return profile.image.name

    def test_dry_run_reports_without_writing(self):
        broken = self._break_avatar()
        out = io.StringIO()
        call_command('repair_profile_avatars', '--dry-run', stdout=out)

        self.assertIn('missing 1', out.getvalue())
        self.assertEqual(
            Profile.objects.get(pk=self.user.profile.pk).image.name, broken
        )

    def test_resets_to_default_when_no_discord_account(self):
        self._break_avatar()
        out = io.StringIO()
        call_command('repair_profile_avatars', stdout=out)

        self.assertEqual(
            Profile.objects.get(pk=self.user.profile.pk).image.name,
            DEFAULT_PROFILE_IMAGE,
        )

    def test_healthy_profiles_are_left_alone(self):
        self._write_avatar(User.objects.get(pk=self.user.pk))
        good = Profile.objects.get(pk=self.user.profile.pk).image.name
        out = io.StringIO()
        call_command('repair_profile_avatars', stdout=out)

        self.assertIn('missing 0', out.getvalue())
        self.assertEqual(
            Profile.objects.get(pk=self.user.profile.pk).image.name, good
        )




# ── Steam account linking ────────────────────────────────────────────────────

STEAM_ID = "76561197960265728"
# Outside the "7656119" prefix: an individual SteamID64 is
# (1<<56)|(1<<52)|(1<<32)|account_id, so it crosses into 765612... as account ids
# grow, and Steam already issues these.
STEAM_ID_HIGH = "76561200107749376"


def _steam_callback_params(steam_id=STEAM_ID):
    """A well-formed Steam OpenID callback query string. Signature values are
    arbitrary here -- what makes a claim trustworthy is the check_authentication
    round trip, which every test below controls explicitly."""
    return {
        "openid.mode": "id_res",
        "openid.claimed_id": f"https://steamcommunity.com/openid/id/{steam_id}",
        "openid.identity": f"https://steamcommunity.com/openid/id/{steam_id}",
        "openid.sig": "not-checked-locally",
        "openid.signed": "signed,op_endpoint,claimed_id,identity",
    }


def _mock_steam_verify(is_valid=True):
    """Patch the outbound check_authentication POST."""
    body = "ns:http://specs.openid.net/auth/2.0\nis_valid:%s\n" % ("true" if is_valid else "false")
    response = mock.Mock(text=body)
    response.raise_for_status = mock.Mock()
    return mock.patch("the_gatehouse.services.steam_openid.requests.post",
                      return_value=response)


class SteamOpenIDVerifyTest(TestCase):
    """verify_response is the security boundary: request.GET is attacker-supplied
    until Steam confirms it."""

    def test_valid_response_returns_steam_id(self):
        with _mock_steam_verify(True):
            self.assertEqual(verify_response(_steam_callback_params()), STEAM_ID)

    def test_high_range_steam_id_is_accepted(self):
        """Regression: a "7656119" prefix match would reject real accounts."""
        with _mock_steam_verify(True):
            self.assertEqual(
                verify_response(_steam_callback_params(STEAM_ID_HIGH)), STEAM_ID_HIGH)

    def test_forged_claim_is_rejected_when_steam_says_invalid(self):
        with _mock_steam_verify(False):
            self.assertIsNone(verify_response(_steam_callback_params()))

    def test_lookalike_host_is_rejected(self):
        params = _steam_callback_params()
        params["openid.claimed_id"] = (
            f"https://steamcommunity.com.evil.tld/openid/id/{STEAM_ID}")
        with _mock_steam_verify(True):
            self.assertIsNone(verify_response(params))

    def test_network_error_returns_none(self):
        with mock.patch("the_gatehouse.services.steam_openid.requests.post",
                        side_effect=requests.RequestException("boom")):
            self.assertIsNone(verify_response(_steam_callback_params()))

    def test_junk_query_makes_no_outbound_request(self):
        with mock.patch("the_gatehouse.services.steam_openid.requests.post") as post:
            self.assertIsNone(verify_response({}))
            self.assertIsNone(verify_response({"openid.mode": "cancel"}))
            self.assertIsNone(verify_response({"openid.mode": "id_res"}))
            self.assertFalse(post.called)


class SteamLinkTokenTest(TestCase):
    def test_round_trip(self):
        self.assertEqual(read_link_token(make_link_token(7)), 7)

    def test_tampered_token_is_rejected(self):
        token = make_link_token(7)
        self.assertIsNone(read_link_token(token[:-4] + "aaaa"))

    def test_garbage_and_empty_are_rejected(self):
        self.assertIsNone(read_link_token("nonsense"))
        self.assertIsNone(read_link_token(None))
        self.assertIsNone(read_link_token(""))

    def test_expired_token_is_rejected(self):
        token = make_link_token(7)
        with mock.patch("the_gatehouse.services.steam_openid.STEAM_LINK_MAX_AGE", -1):
            self.assertIsNone(read_link_token(token))


class SteamLinkFlowTest(_NoLoginSignalMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="steamer", password="pw")
        self.profile = self.user.profile
        self.profile.discord = "steamer"
        self.profile.save()

    def _start_session(self, profile=None):
        """Put a profile pk in the session the way steam_link_start does."""
        session = self.client.session
        session[views.STEAM_LINK_SESSION_KEY] = (profile or self.profile).pk
        session.save()

    def _reload(self):
        return Profile.objects.get(pk=self.profile.pk)

    # -- start --------------------------------------------------------------

    def test_start_redirects_logged_in_user_to_steam(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("steam-link-start"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(
            "https://steamcommunity.com/openid/login?"))
        self.assertEqual(self.client.session[views.STEAM_LINK_SESSION_KEY],
                         self.profile.pk)

    def test_start_anonymous_without_token_goes_to_login(self):
        response = self.client.get(reverse("steam-link-start"))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("steamcommunity.com", response["Location"])

    def test_start_with_valid_token_works_while_logged_out(self):
        """The whole point of the bot hand-off: no site login required."""
        token = make_link_token(self.profile.pk)
        response = self.client.get(reverse("steam-link-start"), {"t": token})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(
            "https://steamcommunity.com/openid/login?"))
        self.assertEqual(self.client.session[views.STEAM_LINK_SESSION_KEY],
                         self.profile.pk)

    def test_start_with_expired_token_does_not_reach_steam(self):
        token = make_link_token(self.profile.pk)
        with mock.patch("the_gatehouse.services.steam_openid.STEAM_LINK_MAX_AGE", -1):
            response = self.client.get(reverse("steam-link-start"), {"t": token})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("steamcommunity.com", response["Location"])
        self.assertNotIn(views.STEAM_LINK_SESSION_KEY, self.client.session)

    def test_start_uses_canonical_site_url_not_request_host(self):
        """realm/return_to must not follow the Host header, or Steam re-prompts."""
        self.client.force_login(self.user)
        with override_settings(SITE_URL="https://www.therootdatabase.com"):
            response = self.client.get(reverse("steam-link-start"),
                                       HTTP_HOST="therootdatabase.com")
        self.assertIn(quote("https://www.therootdatabase.com/", safe=""),
                      response["Location"])

    # -- callback -----------------------------------------------------------

    def test_callback_stores_verified_steam_id(self):
        self.client.force_login(self.user)
        self._start_session()
        with _mock_steam_verify(True):
            response = self.client.get(reverse("steam-link-callback"),
                                       _steam_callback_params())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._reload().steam_id, STEAM_ID)

    def test_callback_ignores_forged_claim(self):
        """Someone hand-crafting the callback URL must not be able to claim an id."""
        self.client.force_login(self.user)
        self._start_session()
        with _mock_steam_verify(False):
            self.client.get(reverse("steam-link-callback"), _steam_callback_params())
        self.assertIsNone(self._reload().steam_id)

    def test_callback_without_session_writes_nothing(self):
        self.client.force_login(self.user)
        with _mock_steam_verify(True):
            self.client.get(reverse("steam-link-callback"), _steam_callback_params())
        self.assertIsNone(self._reload().steam_id)

    def test_callback_does_not_steal_an_id_linked_elsewhere(self):
        other = Profile.objects.create(discord="other", steam_id=STEAM_ID)
        self.client.force_login(self.user)
        self._start_session()
        with _mock_steam_verify(True):
            self.client.get(reverse("steam-link-callback"), _steam_callback_params())
        self.assertIsNone(self._reload().steam_id)
        self.assertEqual(Profile.objects.get(pk=other.pk).steam_id, STEAM_ID)

    def test_callback_relinking_same_id_to_same_profile_is_fine(self):
        self.profile.steam_id = STEAM_ID
        self.profile.save(update_fields=["steam_id"])
        self.client.force_login(self.user)
        self._start_session()
        with _mock_steam_verify(True):
            self.client.get(reverse("steam-link-callback"), _steam_callback_params())
        self.assertEqual(self._reload().steam_id, STEAM_ID)

    def test_anonymous_callback_lands_somewhere_public(self):
        """A logged-out user finishing the bot flow must not be bounced to login."""
        self._start_session()
        with _mock_steam_verify(True):
            response = self.client.get(reverse("steam-link-callback"),
                                       _steam_callback_params())
        self.assertEqual(self._reload().steam_id, STEAM_ID)
        followed = self.client.get(response["Location"])
        self.assertEqual(followed.status_code, 200)

    def test_callback_does_not_clobber_display_name(self):
        """save(update_fields=...) keeps Profile.save's display_name branch away."""
        self.profile.display_name = "Keep Me"
        self.profile.save()
        self.client.force_login(self.user)
        self._start_session()
        with _mock_steam_verify(True):
            self.client.get(reverse("steam-link-callback"), _steam_callback_params())
        self.assertEqual(self._reload().display_name, "Keep Me")

    # -- unlink -------------------------------------------------------------

    def test_unlink_clears_on_post(self):
        self.profile.steam_id = STEAM_ID
        self.profile.save(update_fields=["steam_id"])
        self.client.force_login(self.user)
        self.client.post(reverse("steam-unlink"))
        self.assertIsNone(self._reload().steam_id)

    def test_unlink_rejects_get(self):
        self.profile.steam_id = STEAM_ID
        self.profile.save(update_fields=["steam_id"])
        self.client.force_login(self.user)
        response = self.client.get(reverse("steam-unlink"))
        self.assertEqual(response.status_code, 405)
        self.assertEqual(self._reload().steam_id, STEAM_ID)

    def test_unlink_requires_login(self):
        response = self.client.post(reverse("steam-unlink"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])


class AvailabilityConversionTests(TestCase):
    """Local <-> UTC hour-of-week conversion.

    These exercise the reasons the availability code uses ZoneInfo instead of a
    stored numeric offset: DST, sub-hour zones, and week wraparound.
    """

    def test_local_hour_converts_to_utc(self):
        # Monday 09:00 in New York (EST, UTC-5) is Monday 14:00 UTC.
        self.assertEqual(local_to_utc_hours([9], 'America/New_York'), [14])

    def test_round_trip_is_identity_for_whole_hour_zones(self):
        for tz_name in ('America/New_York', 'Europe/Berlin', 'Asia/Tokyo', 'UTC'):
            with self.subTest(tz=tz_name):
                original = [9, 10, 11, 38, 39, 167]
                utc = local_to_utc_hours(original, tz_name)
                self.assertEqual(utc_to_local_hours(utc, tz_name), original)

    def test_dst_zone_differs_between_january_and_july(self):
        """The regression a fixed numeric offset cannot catch.

        New York is UTC-5 in January and UTC-4 in July, so the same wall-clock hour
        maps to different UTC hours. A stored offset would apply one of them all
        year; ZoneInfo applies the one that actually holds at that moment.
        """
        january = datetime(2024, 1, 1, 9, tzinfo=ZoneInfo('America/New_York'))
        july = datetime(2024, 7, 1, 9, tzinfo=ZoneInfo('America/New_York'))
        self.assertNotEqual(
            january.astimezone(dt_timezone.utc).hour,
            july.astimezone(dt_timezone.utc).hour,
        )

    def test_wraps_forward_across_the_week_boundary(self):
        # Sunday 23:00 in New York (UTC-5) is Monday 04:00 UTC -> hour 4, not 171.
        sunday_23 = 6 * 24 + 23
        self.assertEqual(local_to_utc_hours([sunday_23], 'America/New_York'), [4])

    def test_wraps_backward_across_the_week_boundary(self):
        # Monday 00:00 in Tokyo (UTC+9) is Sunday 15:00 UTC -> hour 159, not -9.
        self.assertEqual(local_to_utc_hours([0], 'Asia/Tokyo'), [159])

    def test_half_hour_zone_row_maps_to_the_hour_starting_inside_it(self):
        """In a :30 zone local row H is the hour starting at H:30 -- the only
        whole UTC hour that starts inside it. The old rule rounded H:00 DOWN to
        the UTC hour containing it, which redisplayed one row earlier."""
        # Kolkata (+5:30): Monday 09:30 local is 04:00 UTC.
        self.assertEqual(local_to_utc_hours([9], 'Asia/Kolkata'), [4])
        # St. John's in January (-3:30): Monday 09:30 local is 13:00 UTC.
        self.assertEqual(local_to_utc_hours([9], 'America/St_Johns'), [13])

    SUB_HOUR_ZONES = ('Asia/Kolkata', 'America/St_Johns', 'Asia/Kathmandu',
                      'Australia/Adelaide', 'Australia/Eucla', 'Pacific/Chatham',
                      'Pacific/Marquesas')

    def test_round_trip_is_identity_for_sub_hour_zones(self):
        """The drift regression: a saved selection must redisplay in the SAME
        rows, every hour of the week, so re-saving never slides it."""
        every_hour = list(range(168))
        for tz_name in self.SUB_HOUR_ZONES:
            with self.subTest(tz=tz_name):
                utc = local_to_utc_hours(every_hour, tz_name)
                # One distinct UTC hour per row: nothing collides or is skipped.
                self.assertEqual(len(utc), 168)
                self.assertEqual(utc_to_local_hours(utc, tz_name), every_hour)

    def test_whole_hour_zones_convert_exactly_as_before(self):
        """Rounding up only differs from rounding down off the hour, so whole-hour
        zones are untouched: each local hour is just shifted by the offset."""
        for tz_name, offset in (('America/New_York', -5), ('Europe/London', 0),
                                ('Asia/Tokyo', 9), ('UTC', 0)):
            with self.subTest(tz=tz_name):
                self.assertEqual(
                    local_to_utc_hours(range(168), tz_name),
                    sorted((h - offset) % 168 for h in range(168)))

    def test_zone_minute_offset(self):
        from the_gatehouse.services.availability import zone_minute_offset
        cases = {'America/St_Johns': 30, 'Asia/Kolkata': 30, 'Asia/Kathmandu': 45,
                 'Australia/Eucla': 45, 'America/New_York': 0, 'UTC': 0,
                 'Not/AZone': 0, None: 0}
        for tz_name, minute in cases.items():
            with self.subTest(tz=tz_name):
                self.assertEqual(zone_minute_offset(tz_name), minute)

    def test_hour_labels_start_at_the_zone_minute(self):
        labels = hour_labels(30)
        self.assertEqual(labels[9], (9, '9:30am', '9:30 AM'))
        self.assertEqual(labels[0], (0, '12:30am', '12:30 AM'))
        self.assertEqual(labels[12], (12, '12:30pm', '12:30 PM'))
        self.assertEqual(hour_labels(45)[23], (23, '11:45pm', '11:45 PM'))

    def test_unknown_timezone_falls_back_to_utc(self):
        self.assertEqual(local_to_utc_hours([9], 'Not/AZone'), [9])
        self.assertEqual(local_to_utc_hours([9], None), [9])

    def test_out_of_range_and_junk_values_are_dropped(self):
        self.assertEqual(local_to_utc_hours([999, -4, 'x', None, 5], 'UTC'), [5])

    def test_bitmask_overlap_counts_shared_hours(self):
        self.assertEqual(
            overlap_count(hours_to_bitmask([1, 2, 3, 4]), hours_to_bitmask([3, 4, 5])),
            2,
        )

    def test_bitmask_matches_set_intersection(self):
        a, b = [0, 5, 23, 100, 167], [5, 23, 99, 167]
        self.assertEqual(
            overlap_count(hours_to_bitmask(a), hours_to_bitmask(b)),
            len(set(a) & set(b)),
        )

    def test_twelve_hour_labels_handle_midnight_and_noon(self):
        """The off-by-one trap: hour 0 is 12 AM and hour 12 is 12 PM, not 0."""
        self.assertEqual(format_hour_12(0), '12:00 AM')
        self.assertEqual(format_hour_12(12), '12:00 PM')
        self.assertEqual(format_hour_12(11), '11:00 AM')
        self.assertEqual(format_hour_12(13), '1:00 PM')
        self.assertEqual(format_hour_12(23), '11:00 PM')

    def test_compact_hour_labels_keep_am_pm(self):
        self.assertEqual(format_hour_12(0, compact=True), '12am')
        self.assertEqual(format_hour_12(9, compact=True), '9am')
        self.assertEqual(format_hour_12(12, compact=True), '12pm')
        self.assertEqual(format_hour_12(23, compact=True), '11pm')

    def test_hour_labels_covers_the_whole_day(self):
        labels = hour_labels()
        self.assertEqual(len(labels), 24)
        self.assertEqual(labels[0], (0, '12am', '12:00 AM'))
        self.assertEqual(labels[12], (12, '12pm', '12:00 PM'))
        self.assertEqual(labels[23], (23, '11pm', '11:00 PM'))


class SubHourZoneAvailabilityPageTests(_NoLoginSignalMixin, TestCase):
    """:30/:45 timezones on the availability pages: rows are labelled at their
    real start ("9:30am") and what is picked is exactly what is stored."""

    VISIBLE_NOTE = 'mt-2 mb-0" id="halfhour-note"'
    HIDDEN_NOTE = 'mt-2 mb-0 d-none" id="halfhour-note"'
    # The rendered row label itself -- the bare text also appears in a script
    # comment, so it alone would prove nothing.
    ROW_930 = '<span class="hour-text">9:30am</span>'
    ROW_9 = '<span class="hour-text">9am</span>'

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='halfhour', password='pw')
        self.profile = self.user.profile
        self.client.force_login(self.user)
        self.url = reverse('availability')

    def _set_timezone(self, tz_name):
        Profile.objects.filter(pk=self.profile.pk).update(timezone=tz_name)

    def _save_general(self, hours):
        return self.client.post(self.url, {
            'timezone': 'Asia/Kolkata', 'drawn_timezone': 'Asia/Kolkata',
            'available_hours': hours, 'action': 'save',
        })

    def test_general_save_is_exact_and_never_drifts(self):
        """The reported bug: each re-save slid a half-hour player's hours one
        row earlier. Row 9 (9:30am) must store UTC 04:00 and come back as 9."""
        self._save_general('9')
        schedule = PlayerSchedule.objects.get(profile=self.profile)
        self.assertEqual(schedule.available_hours, [4])

        response = self.client.get(self.url)
        self.assertEqual(response.context['selected_hours'], [9])
        self.assertContains(response, self.ROW_930)
        self.assertContains(response, self.VISIBLE_NOTE)

        # Re-save exactly what came back: no drift.
        self._save_general(','.join(map(str, response.context['selected_hours'])))
        schedule.refresh_from_db()
        self.assertEqual(schedule.available_hours, [4])

    def test_week_grid_labels_rows_at_the_zone_minute(self):
        from the_gatehouse.services.availability import week_start_for
        week = week_start_for(timezone.now().date()).isoformat()

        self._set_timezone('America/St_Johns')
        response = self.client.get(self.url, {'week': week})
        self.assertContains(response, self.ROW_930)
        self.assertContains(response, self.VISIBLE_NOTE)

        self._set_timezone('America/New_York')
        response = self.client.get(self.url, {'week': week})
        self.assertNotContains(response, self.ROW_930)
        self.assertContains(response, self.ROW_9)
        self.assertContains(response, self.HIDDEN_NOTE)

    def test_changing_to_a_half_hour_zone_relabels_the_grid(self):
        """change_timezone swaps tz_name after the page's state was resolved, so
        the labels must be measured from the NEW zone."""
        self._set_timezone('America/New_York')
        response = self.client.post(self.url, {
            'timezone': 'Asia/Kolkata', 'drawn_timezone': 'America/New_York',
            'available_hours': '', 'action': 'change_timezone',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['hours'][9][1], '9:30am')
        self.assertContains(response, self.VISIBLE_NOTE)

    def test_compare_rows_are_labelled_and_hold_the_right_instant(self):
        from the_gatehouse import views
        from the_gatehouse.services.availability import (utc_instant_token,
                                                         week_start_for)
        week = week_start_for(timezone.now().date())
        columns = views._compare_grid_columns(week, True)
        rows = views._compare_hour_rows(week, 'Asia/Kolkata', True, columns)
        hour, short_label, long_label, cells = rows[9]
        self.assertEqual((short_label, long_label), ('9:30am', '9:30 AM'))
        # Monday's 9:30 cell (+5:30) is Monday 04:00 UTC.
        _column, tokens = cells[0]
        self.assertEqual(tokens, [utc_instant_token(week, 4)])


class PlayerScheduleModelTests(TestCase):
    """The schedule model, its accessors, and the NULL-uniqueness gap."""

    def setUp(self):
        self.user = User.objects.create_user(username='scheduler', password='pw')
        self.profile = self.user.profile

    def test_general_schedule_accessor_is_idempotent(self):
        """unique_together cannot enforce this -- NULL is distinct from NULL in a
        unique index -- so the accessor is the only thing preventing duplicates."""
        first = general_schedule_for(self.profile)
        second = general_schedule_for(self.profile)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(
            PlayerSchedule.objects.filter(profile=self.profile).count(),
            1,
        )

    def test_as_bitmask_sets_a_bit_per_hour(self):
        schedule = general_schedule_for(self.profile)
        schedule.available_hours = [0, 3, 167]
        mask = schedule.as_bitmask()
        self.assertTrue(mask & (1 << 0))
        self.assertTrue(mask & (1 << 3))
        self.assertTrue(mask & (1 << 167))
        self.assertFalse(mask & (1 << 1))

    def test_schedules_for_falls_back_to_the_general_schedule(self):
        general = general_schedule_for(self.profile)
        general.available_hours = [1, 2, 3]
        general.save(update_fields=['available_hours'])
        self.assertEqual(schedules_for([self.profile.id])[self.profile.id], [1, 2, 3])


class AvailabilityViewTests(_NoLoginSignalMixin, TestCase):
    """The /availability page: rendering, saving, and the Profile.save() trap."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='gridder', password='pw')
        self.profile = self.user.profile
        self.client.force_login(self.user)
        self.url = reverse('availability')

    def test_requires_login(self):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])

    def test_renders_the_grid(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'the_gatehouse/availability.html')

    def test_the_grid_is_marked_editable(self):
        """`availability-grid--editable` is what scopes `touch-action` in
        main.css to the grids that actually drag-paint. The read-only grids
        (compare, survey results) share every other class name, so without this
        marker they inherit a touch constraint they have no gesture for -- which
        is what stopped them scrolling on a phone."""
        response = self.client.get(self.url)
        self.assertContains(response, 'availability-grid--editable')

    def test_unsaved_changes_modal_replaces_the_native_confirm(self):
        """Regression guard for two real bugs found in the same session: (1)
        a mouse drag-paint never dispatches a click event (pointerdown's own
        preventDefault suppresses it per the Pointer Events spec), so the old
        click-based dirty-tracking silently never fired for a mouse-driven
        edit; (2) the fix must not simply fire on every grid (re-)init, which
        would mark the page dirty on every load/week-switch with zero actual
        edits. Both are JS-runtime behaviors this template test cannot fully
        exercise, but it does assert the STATIC contract the JS fix depends
        on: the 3-option modal markup exists, initGrid() passes onChange
        (not the old click listener), and the old 2-option window.confirm()
        call is gone."""
        response = self.client.get(self.url)
        body = response.content.decode()
        self.assertContains(response, 'id="unsaved-changes-modal"')
        self.assertContains(response, 'id="unsaved-discard"')
        self.assertContains(response, 'id="unsaved-save"')
        self.assertIn('onChange:', body)
        self.assertNotIn('window.confirm(', body)
        # The old click-based dirty marker on #grid-container must be gone,
        # not left redundant alongside onChange (a second, permanently-dead
        # mechanism invites exactly the same regression again later).
        self.assertNotIn(
            "gridContainer.addEventListener('click', function (e) {\n"
            "    if (e.target.closest('.avail-cell, .avail-day-header, .avail-hour-label')) {",
            body)

    def test_post_saves_utc_hours_and_updates_profile_timezone(self):
        response = self.client.post(self.url, {
            'timezone': 'America/New_York',
            'available_hours': '9,10',
            'action': 'save',
        })
        self.assertRedirects(response, self.url)

        schedule = PlayerSchedule.objects.get(profile=self.profile)
        # 09:00 and 10:00 EST -> 14:00 and 15:00 UTC.
        self.assertEqual(schedule.available_hours, [14, 15])

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, 'America/New_York')

    def test_saved_hours_render_back_in_local_time(self):
        schedule = general_schedule_for(self.profile)
        schedule.available_hours = [14, 15]
        schedule.save(update_fields=['available_hours'])
        self.profile.timezone = 'America/New_York'
        self.profile.save(update_fields=['timezone'])

        response = self.client.get(self.url)
        self.assertEqual(response.context['selected_hours'], [9, 10])

    def test_an_old_tournament_link_is_ignored_not_a_404(self):
        """Tournament-specific availability is gone; a bookmarked
        ?tournament= link just shows the player's own availability."""
        response = self.client.get(self.url, {'tournament': 'some-cup'})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['is_week_specific'])

    def test_invalid_timezone_is_rejected(self):
        response = self.client.post(self.url, {
            'timezone': 'Not/AZone',
            'available_hours': '9',
            'action': 'save',
        })
        self.assertEqual(response.status_code, 200)  # redisplayed, not saved
        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.timezone)
        self.assertFalse(
            PlayerSchedule.objects.filter(profile=self.profile)
            .exclude(available_hours=[]).exists()
        )

    def test_an_uncurated_zone_is_accepted(self):
        """The page adds the browser-detected zone on top of the curated list,
        and the curated list has gaps (Darwin, Kabul, Nuuk...). Any real zone
        must save, or those players can never set their timezone here."""
        response = self.client.post(self.url, {
            'timezone': 'Australia/Darwin',
            'available_hours': '9',
            'action': 'save',
        })
        self.assertRedirects(response, self.url)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, 'Australia/Darwin')

    def test_a_legacy_alias_is_saved_canonical(self):
        self.client.post(self.url, {
            'timezone': 'Asia/Calcutta', 'available_hours': '', 'action': 'save'})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, 'Asia/Kolkata')

    def test_an_uncurated_profile_zone_renders_selected(self):
        """Before, it wasn't an option at all: the select fell back to its first
        entry (Honolulu) and the next save silently overwrote the profile."""
        self.profile.timezone = 'Australia/Darwin'
        self.profile.save(update_fields=['timezone'])

        response = self.client.get(self.url)

        self.assertContains(response, 'Your current timezone')
        self.assertRegex(response.content.decode(),
                         r'<option value="Australia/Darwin"\s+selected>')

    def test_the_page_loads_the_browser_detection_script(self):
        self.assertContains(self.client.get(self.url), 'timezone_select.js')

    def test_empty_grid_clears_availability(self):
        schedule = general_schedule_for(self.profile)
        schedule.available_hours = [1, 2, 3]
        schedule.save(update_fields=['available_hours'])

        self.client.post(self.url, {
            'timezone': 'UTC', 'available_hours': '', 'action': 'save',
        })
        schedule.refresh_from_db()
        self.assertEqual(schedule.available_hours, [])

    def test_saving_does_not_delete_the_profile_avatar(self):
        """Profile.save() deletes the stored avatar unless update_fields excludes
        'image'. Every writer of profile.timezone must pass update_fields; this
        locks that in."""
        self.profile.image = 'profile_pics/real_avatar.png'
        self.profile.save(update_fields=['image'])

        self.client.post(self.url, {
            'timezone': 'Europe/Berlin', 'available_hours': '9', 'action': 'save',
        })

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.image.name, 'profile_pics/real_avatar.png')

    def test_timezone_change_keeps_unsaved_selection_and_does_not_save_hours(self):
        """Re-rendering under a new zone must not silently discard painted cells,
        and must not commit them either."""
        response = self.client.post(self.url, {
            'timezone': 'Asia/Tokyo',
            'drawn_timezone': 'UTC',
            'available_hours': '9,10',
            'action': 'change_timezone',
        })
        self.assertEqual(response.status_code, 200)
        # Same instants, relabelled: 09:00/10:00 UTC is 18:00/19:00 in Tokyo.
        self.assertEqual(response.context['selected_hours'], [18, 19])

        schedule = PlayerSchedule.objects.get(profile=self.profile)
        self.assertEqual(schedule.available_hours, [])

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, 'Asia/Tokyo')

    def test_changing_timezone_moves_the_selection_not_the_hours(self):
        """Availability is ABSOLUTE. Viewing it in another zone relabels the same
        instants, so the lit rows shift -- 12am in UTC-7 must not stay lit at 12am
        once the grid is redrawn in UTC-8."""
        response = self.client.post(self.url, {
            'timezone': 'America/Anchorage',      # UTC-9 in January
            'drawn_timezone': 'America/Los_Angeles',  # UTC-8 in January
            'available_hours': '0',               # Monday 12am Pacific
            'action': 'change_timezone',
        })
        self.assertEqual(response.status_code, 200)
        # Monday 00:00 Pacific is 08:00 UTC, which is 23:00 Sunday in Anchorage.
        self.assertNotIn(0, response.context['selected_hours'])
        self.assertEqual(response.context['selected_hours'], [6 * 24 + 23])

    def test_saving_interprets_hours_in_the_zone_they_were_drawn_in(self):
        """The picker may differ from the zone the grid was rendered in; the hours
        mean what they meant when painted."""
        self.client.post(self.url, {
            'timezone': 'Asia/Tokyo',
            'drawn_timezone': 'America/New_York',
            'available_hours': '9',
            'action': 'save',
        })
        schedule = PlayerSchedule.objects.get(profile=self.profile)
        # 09:00 New York -> 14:00 UTC, NOT 09:00 Tokyo -> 00:00 UTC.
        self.assertEqual(schedule.available_hours, [14])

    def test_unknown_drawn_timezone_falls_back_to_the_submitted_one(self):
        """A junk hidden field must not reject the form and lose the grid."""
        response = self.client.post(self.url, {
            'timezone': 'UTC',
            'drawn_timezone': 'Not/AZone',
            'available_hours': '5',
            'action': 'save',
        })
        self.assertRedirects(response, self.url)
        schedule = PlayerSchedule.objects.get(profile=self.profile)
        self.assertEqual(schedule.available_hours, [5])

    def test_settings_page_shows_the_availability_card(self):
        # The settings cards (API key, Steam, Availability) sit behind
        # {% if user.profile.player %}, so the card only renders for a player.
        self.profile.group = Profile.GroupChoices.PLAYER
        schedule = general_schedule_for(self.profile)
        schedule.available_hours = [1, 2, 3]
        schedule.save(update_fields=['available_hours'])
        self.profile.save(update_fields=['group'])

        response = self.client.get(reverse('user-settings'))
        self.assertEqual(response.context['availability_hours_count'], 3)
        self.assertContains(response, reverse('availability'))


class WeekStartForTests(TestCase):
    """Monday-of-the-week boundary arithmetic."""

    def test_monday_maps_to_itself(self):
        self.assertEqual(week_start_for(date(2026, 9, 14)), date(2026, 9, 14))

    def test_sunday_maps_back_to_the_same_week(self):
        self.assertEqual(week_start_for(date(2026, 9, 20)), date(2026, 9, 14))

    def test_every_day_of_the_week_maps_to_the_same_monday(self):
        monday = date(2026, 9, 14)
        for offset in range(7):
            with self.subTest(offset=offset):
                self.assertEqual(week_start_for(monday + timedelta(days=offset)), monday)


class PlayerSchedulePrecedenceTests(TestCase):
    """schedules_for's (week) -> (General) precedence, including the
    existence-not-truthiness rule: a row that EXISTS wins even if empty --
    and the database constraints that keep one row per level."""

    def setUp(self):
        self.user = User.objects.create_user(username='precedence', password='pw')
        self.profile = self.user.profile
        self.week = date(2026, 9, 14)

    def test_absent_rows_mean_absent_from_the_result(self):
        self.assertEqual(schedules_for([self.profile.id], week_start=self.week), {})

    def test_general_is_the_fallback_for_a_week_without_its_own_row(self):
        general = general_schedule_for(self.profile)
        general.available_hours = [1, 2, 3]
        general.save(update_fields=['available_hours'])
        bulk = schedules_for([self.profile.id], week_start=self.week)
        self.assertEqual(bulk[self.profile.id], [1, 2, 3])

    def test_a_week_row_beats_general(self):
        general = general_schedule_for(self.profile)
        general.available_hours = [5]
        general.save(update_fields=['available_hours'])
        PlayerSchedule.objects.create(
            profile=self.profile, week_start=self.week, available_hours=[6])
        bulk = schedules_for([self.profile.id], week_start=self.week)
        self.assertEqual(bulk[self.profile.id], [6])

    def test_empty_week_row_beats_a_non_empty_general_row(self):
        """Regression guard: the OLD code filtered on `if hours`, so an empty
        row fell through to the next level. That must no longer happen."""
        general = general_schedule_for(self.profile)
        general.available_hours = [1, 2, 3]
        general.save(update_fields=['available_hours'])
        PlayerSchedule.objects.create(
            profile=self.profile, week_start=self.week, available_hours=[])
        bulk = schedules_for([self.profile.id], week_start=self.week)
        self.assertEqual(bulk[self.profile.id], [])

    def test_without_week_start_only_general_is_read(self):
        general = general_schedule_for(self.profile)
        general.available_hours = [1, 2]
        general.save(update_fields=['available_hours'])
        PlayerSchedule.objects.create(
            profile=self.profile, week_start=self.week, available_hours=[3, 4])
        self.assertEqual(schedules_for([self.profile.id])[self.profile.id], [1, 2])

    def test_bulk_resolves_multiple_profiles_at_different_levels(self):
        other_user = User.objects.create_user(username='precedence2', password='pw')
        other_profile = other_user.profile

        PlayerSchedule.objects.create(profile=self.profile, available_hours=[1])
        PlayerSchedule.objects.create(
            profile=other_profile, week_start=self.week, available_hours=[2])
        bulk = schedules_for([self.profile.id, other_profile.id], week_start=self.week)
        self.assertEqual(bulk[self.profile.id], [1])
        self.assertEqual(bulk[other_profile.id], [2])

    def test_profile_with_no_row_at_any_level_is_absent_from_bulk_result(self):
        other_user = User.objects.create_user(username='precedence3', password='pw')
        other_profile = other_user.profile
        PlayerSchedule.objects.create(profile=self.profile, available_hours=[1])
        bulk = schedules_for([self.profile.id, other_profile.id])
        self.assertIn(self.profile.id, bulk)
        self.assertNotIn(other_profile.id, bulk)

    def test_a_second_general_row_is_rejected_by_the_database(self):
        """NULLs are distinct in a plain unique index, so unique_together alone
        let a duplicate General row in; the partial constraint must not."""
        from django.db import IntegrityError, transaction
        general_schedule_for(self.profile)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PlayerSchedule.objects.create(profile=self.profile, available_hours=[1])

    def test_a_second_row_for_the_same_week_is_rejected(self):
        from django.db import IntegrityError, transaction
        PlayerSchedule.objects.create(profile=self.profile, week_start=self.week)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PlayerSchedule.objects.create(profile=self.profile, week_start=self.week)


class WeekGridCellsTests(TestCase):
    """week_grid_cells / week_grid_columns: the UTC-week-direct grid model.
    Every one of the 168 real UTC hours must appear exactly once across the
    returned cells, for any timezone and any week -- including the two DST
    edge cases (fall-back's repeated local hour, spring-forward's skipped
    one), where "once" means split across 2 cells or folded into 0 rather
    than literally one dict entry."""

    WEEK = date(2026, 9, 14)  # a Monday

    def _total_hours_accounted_for(self, cells):
        return sum(len(v) for v in cells.values())

    def test_every_utc_hour_is_accounted_for_exactly_once(self):
        for tz_name in ('UTC', 'America/New_York', 'Asia/Kolkata', 'Pacific/Tongatapu'):
            with self.subTest(tz=tz_name):
                cells = week_grid_cells(self.WEEK, tz_name)
                self.assertEqual(self._total_hours_accounted_for(cells), 168)
                all_hours = sorted(h for hours in cells.values() for h in hours)
                self.assertEqual(all_hours, list(range(168)))

    def test_utc_itself_has_no_partial_boundary_columns(self):
        cells = week_grid_cells(self.WEEK, 'UTC')
        columns = week_grid_columns(self.WEEK, 'UTC')
        self.assertEqual(len(columns), 7)
        for local_date in columns:
            live_hours = [h for h in range(24) if cells.get((local_date, h))]
            self.assertEqual(len(live_hours), 24)

    def test_a_whole_hour_offset_produces_eight_columns_with_partial_ends(self):
        columns = week_grid_columns(self.WEEK, 'America/New_York')
        self.assertEqual(len(columns), 8)
        cells = week_grid_cells(self.WEEK, 'America/New_York')
        first_live = sum(1 for h in range(24) if cells.get((columns[0], h)))
        last_live = sum(1 for h in range(24) if cells.get((columns[-1], h)))
        # One full day's worth of hours split across the two partial ends.
        self.assertEqual(first_live + last_live, 24)
        for local_date in columns[1:-1]:
            self.assertEqual(sum(1 for h in range(24) if cells.get((local_date, h))), 24)

    def test_dst_fall_back_week_has_one_cell_with_two_utc_hours(self):
        # US fall-back 2026: clocks repeat 1:00-1:59am on Nov 1.
        cells = week_grid_cells(date(2026, 10, 26), 'America/New_York')
        multi = {k: v for k, v in cells.items() if len(v) != 1}
        self.assertEqual(len(multi), 1)
        ((local_date, local_hour), utc_hours), = multi.items()
        self.assertEqual(local_date, date(2026, 11, 1))
        self.assertEqual(local_hour, 1)
        self.assertEqual(len(utc_hours), 2)
        self.assertEqual(self._total_hours_accounted_for(cells), 168)

    def test_dst_spring_forward_week_has_one_local_hour_with_no_utc_mapping(self):
        # US spring-forward 2026: 2:00-2:59am never happens on Mar 8. A
        # (date, hour) key with no real UTC hour is simply ABSENT from the
        # dict (not present with an empty list) -- callers use
        # cells.get((date, hour), []), so the two are equivalent everywhere
        # this is consumed.
        cells = week_grid_cells(date(2026, 3, 2), 'America/New_York')
        self.assertNotIn((date(2026, 3, 8), 2), cells)
        self.assertEqual(cells.get((date(2026, 3, 8), 2), []), [])
        self.assertEqual(self._total_hours_accounted_for(cells), 168)


class LocalWeekCellShapeTests(TestCase):
    """local_week_cell_shape: the compare grid's own per-cell DST shape --
    the read-only-multi-player equivalent of week_grid_cells, but on a FIXED
    7-day local week (with edge fill-in from neighboring real weeks) rather
    than that real week's own 7-or-8 local calendar dates. Every entry is a
    (source_week_start, utc_how) PAIR, not a bare int -- utc_instant_token
    is what makes two hours from different source weeks unambiguous (see its
    own docstring for the real collision this avoids)."""

    WEEK = date(2026, 9, 14)  # a Monday, no DST transition that week.

    def _all_tokens(self, shape):
        return [utc_instant_token(wk, h) for pairs in shape.values() for wk, h in pairs]

    def test_every_local_slot_is_accounted_for_exactly_once(self):
        for tz_name in ('UTC', 'America/New_York', 'Asia/Kolkata', 'Pacific/Tongatapu'):
            with self.subTest(tz=tz_name):
                shape = local_week_cell_shape(self.WEEK, tz_name)
                self.assertEqual(set(shape.keys()), set(range(168)))
                tokens = self._all_tokens(shape)
                self.assertEqual(len(tokens), len(set(tokens)),
                                  "every real instant must appear at most once")

    def test_dst_fall_back_week_has_one_split_slot_with_two_distinct_tokens(self):
        # US fall-back 2026: local Nov 1 1am repeats -- UTC hours 149/150 of
        # the week starting Oct 26 (confirmed against week_grid_cells).
        fallback_week = date(2026, 10, 26)
        shape = local_week_cell_shape(fallback_week, 'America/New_York')
        split_slots = {k: v for k, v in shape.items() if len(v) == 2}
        self.assertEqual(len(split_slots), 1)
        ((local_slot, pairs),) = split_slots.items()
        self.assertEqual(local_slot, 6 * 24 + 1)  # Sunday Nov 1 (day index 6), 1am.
        utc_hows = sorted(h for _wk, h in pairs)
        self.assertEqual(utc_hows, [149, 150])
        tokens = [utc_instant_token(wk, h) for wk, h in pairs]
        self.assertEqual(len(set(tokens)), 2)

    def test_dst_spring_forward_week_has_one_disabled_slot(self):
        # US spring-forward 2026: local Mar 8 2am never happens that week.
        springfwd_week = date(2026, 3, 2)
        shape = local_week_cell_shape(springfwd_week, 'America/New_York')
        disabled_slots = [k for k, v in shape.items() if not v]
        self.assertEqual(len(disabled_slots), 1)

    def test_ordinary_week_has_no_split_or_disabled_slots(self):
        shape = local_week_cell_shape(self.WEEK, 'America/New_York')
        self.assertTrue(all(len(v) == 1 for v in shape.values()))

    def test_no_bare_int_collision_across_source_weeks(self):
        """The exact bug found during implementation: on a DST-transition
        week, week_start's own hour N and a neighboring week's own hour N
        are different real instants three weeks apart -- a bare int alone
        would conflate them. Assert every pair's SOURCE week is preserved,
        not just its hour, by checking at least one repeated bare hour value
        resolves to two different tokens across different source weeks."""
        fallback_week = date(2026, 10, 26)
        shape = local_week_cell_shape(fallback_week, 'America/New_York')
        by_bare_hour = {}
        for pairs in shape.values():
            for wk, h in pairs:
                by_bare_hour.setdefault(h, set()).add(wk)
        # At least one bare hour value must be shared by more than one
        # source week -- confirms this test scenario actually exercises the
        # ambiguity utc_instant_token exists to resolve, not a case where
        # it's coincidentally moot.
        shared = {h: weeks for h, weeks in by_bare_hour.items() if len(weeks) > 1}
        self.assertTrue(shared, "fixture must include a bare-hour collision across source weeks")
        for h, weeks in shared.items():
            tokens = {utc_instant_token(wk, h) for wk in weeks}
            self.assertEqual(len(tokens), len(weeks),
                              "each source week's copy of hour %d must be a distinct token" % h)


class CopyFromGeneralUtcHoursTests(TestCase):
    """general_pattern_local_slots / copy_from_general_utc_hours: seeding a
    week-specific grid from the general/standing pattern under the UTC-keyed
    model -- the result must be real UTC hours for the SPECIFIC week asked
    for, not a generic local-hour list."""

    WEEK = date(2026, 9, 14)

    def test_general_pattern_slots_use_monday_zero_weekday(self):
        # UTC hour 9 on the reference week (a Monday) is Monday 09:00 UTC.
        slots = general_pattern_local_slots([9], 'UTC')
        self.assertEqual(slots, {(0, 9)})

    def test_copy_from_general_lands_on_the_correct_real_week(self):
        # A general pattern of "every Monday 9am UTC" should seed exactly one
        # UTC hour in THIS week: hour 9 (Monday 09:00 UTC of self.WEEK).
        result = copy_from_general_utc_hours([9], self.WEEK, 'UTC')
        self.assertEqual(result, [9])

    def test_copy_from_general_in_a_zone_with_no_dst(self):
        # A zone with a constant offset year-round has no reference-week
        # skew to worry about: the general pattern's local (weekday, hour)
        # always lands on the same UTC hour, whichever real week you ask for.
        result = copy_from_general_utc_hours([9], self.WEEK, 'Asia/Tokyo')
        self.assertEqual(result, [9])

    def test_copy_from_general_in_a_dst_zone_inherits_the_known_reference_week_skew(self):
        """The general row is encoded against the FIXED reference week
        (January, standard time) -- see _REFERENCE_MONDAY's own docstring.
        Converting its pattern for a real week in a different DST season (here:
        September, daylight time) shifts by the DST offset difference, exactly
        the same documented, accepted tradeoff every OTHER consumer of the
        general row already has (utc_to_local_hours itself). Not a bug in
        copy_from_general_utc_hours -- it inherits this from the pattern it's
        fed, which already encodes that skew before this function ever sees it."""
        # September (EDT, UTC-4) vs the reference week (January, EST, UTC-5):
        # a 1-hour skew, matching the zone's actual DST offset difference.
        result = copy_from_general_utc_hours([9], self.WEEK, 'America/New_York')
        self.assertEqual(result, [8])

    def test_copy_from_general_lights_up_both_dst_split_cells(self):
        """A general pattern matching the fall-back's repeated local hour
        must seed BOTH real UTC hours at that slot -- the pattern doesn't
        know about this specific week's DST quirk, so it applies to both."""
        fallback_week = date(2026, 10, 26)
        cells = week_grid_cells(fallback_week, 'America/New_York')
        (local_date, local_hour), dst_utc_hours = next(
            (k, v) for k, v in cells.items() if len(v) == 2)
        # Build a general pattern directly targeting that (weekday, hour) slot
        # by round-tripping through local_to_utc_hours on the reference week.
        general_utc_hours = local_to_utc_hours(
            [local_date.weekday() * 24 + local_hour], 'America/New_York')
        result = copy_from_general_utc_hours(general_utc_hours, fallback_week, 'America/New_York')
        self.assertTrue(set(dst_utc_hours).issubset(set(result)))


class AvailabilityWeekNavigatorTests(_NoLoginSignalMixin, TestCase):
    """The /availability week navigator: [General] [<] [Week of X] [>], and
    the "Fill from General" seed. "No availability"/"Use defaults" as
    dedicated buttons were removed (Clear+Save and simply not-saving cover
    the same two states)."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='navigator', password='pw')
        self.profile = self.user.profile
        self.profile.timezone = 'UTC'
        self.profile.save(update_fields=['timezone'])
        self.client.force_login(self.user)
        self.url = reverse('availability')
        self.today = timezone.now().date()
        self.current_week = week_start_for(self.today)

    def test_general_view_has_no_week(self):
        response = self.client.get(self.url)
        self.assertFalse(response.context['is_week_specific'])

    def test_navigating_to_a_future_week(self):
        target = self.current_week + timedelta(weeks=2)
        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertTrue(response.context['is_week_specific'])
        self.assertEqual(response.context['week_start'], target)

    def test_a_week_beyond_the_forward_cap_is_clamped(self):
        from the_gatehouse.views import AVAILABILITY_WEEKS_FORWARD
        too_far = self.current_week + timedelta(weeks=AVAILABILITY_WEEKS_FORWARD + 5)
        response = self.client.get(self.url, {'week': too_far.isoformat()})
        self.assertEqual(
            response.context['week_start'],
            self.current_week + timedelta(weeks=AVAILABILITY_WEEKS_FORWARD),
        )

    def test_a_week_before_the_current_one_is_clamped_to_today(self):
        past = self.current_week - timedelta(weeks=3)
        response = self.client.get(self.url, {'week': past.isoformat()})
        self.assertEqual(response.context['week_start'], self.current_week)

    def test_a_week_with_no_row_starts_blank_not_prefilled(self):
        general = general_schedule_for(self.profile)
        general.available_hours = [1, 2, 3]
        general.save(update_fields=['available_hours'])
        target = self.current_week + timedelta(weeks=1)
        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertEqual(response.context['selected_hours'], [])

    def test_saving_a_week_specific_row_does_not_touch_the_general_row(self):
        general = general_schedule_for(self.profile)
        general.available_hours = [1, 2]
        general.save(update_fields=['available_hours'])
        target = self.current_week + timedelta(weeks=1)

        self.client.post(self.url, {
            'timezone': 'UTC', 'drawn_timezone': 'UTC',
            'available_hours': '10,11',
            'week_start': target.isoformat(),
            'action': 'save',
        })
        general.refresh_from_db()
        self.assertEqual(general.available_hours, [1, 2])
        week_row = PlayerSchedule.objects.get(
            profile=self.profile, week_start=target)
        self.assertEqual(week_row.available_hours, [10, 11])

    def test_arrow_navigation_moves_by_seven_days(self):
        target = self.current_week + timedelta(weeks=1)
        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertEqual(response.context['next_week'], target + timedelta(days=7))
        self.assertEqual(response.context['prev_week'], target - timedelta(days=7))

    def test_saving_an_empty_grid_persists_an_explicit_empty_row(self):
        """The replacement for the removed "No availability" button: Clear +
        Save must still persist available_hours=[] with the row EXISTING (not
        deleted), so schedules_for's existence-based precedence stops the
        general fallback for this week on purpose."""
        general = general_schedule_for(self.profile)
        general.available_hours = [1, 2, 3]
        general.save(update_fields=['available_hours'])
        target = self.current_week + timedelta(weeks=1)

        self.client.post(self.url, {
            'timezone': 'UTC', 'drawn_timezone': 'UTC',
            'available_hours': '',
            'week_start': target.isoformat(),
            'action': 'save',
        })
        row = PlayerSchedule.objects.get(profile=self.profile, week_start=target)
        self.assertEqual(row.available_hours, [])
        # Subsequent reads resolve to the empty row, NOT the general fallback.
        self.assertEqual(
            schedules_for([self.profile.id], week_start=target)[self.profile.id], [])

    def test_navigating_away_from_an_unsaved_week_leaves_no_row(self):
        """The replacement for the removed "Use defaults" button: simply not
        saving (e.g. switching weeks without hitting Save) leaves no row at
        all, so the general fallback naturally applies -- no explicit delete
        action needed."""
        general = general_schedule_for(self.profile)
        general.available_hours = [1, 2, 3]
        general.save(update_fields=['available_hours'])
        target = self.current_week + timedelta(weeks=1)

        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            PlayerSchedule.objects.filter(
                profile=self.profile, week_start=target).exists()
        )
        self.assertEqual(
            schedules_for([self.profile.id], week_start=target)[self.profile.id], [1, 2, 3])


class AvailabilityAjaxEndpointTests(_NoLoginSignalMixin, TestCase):
    """availability_week_data (GET) and availability_save (POST): the JSON
    equivalents of availability_settings's read/write, used by the page's JS so
    week-switching and saving happen without a full page reload."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='ajaxnav', password='pw')
        self.profile = self.user.profile
        self.profile.timezone = 'UTC'
        self.profile.save(update_fields=['timezone'])
        self.client.force_login(self.user)
        self.week_url = reverse('availability-week-data')
        self.save_url = reverse('availability-save')
        self.today = timezone.now().date()
        self.current_week = week_start_for(self.today)

    def test_week_data_requires_login(self):
        self.client.logout()
        response = self.client.get(self.week_url)
        self.assertEqual(response.status_code, 302)

    def test_week_data_for_general(self):
        general = general_schedule_for(self.profile)
        general.available_hours = [1, 2, 3]
        general.save(update_fields=['available_hours'])
        response = self.client.get(self.week_url)
        data = response.json()
        self.assertFalse(data['is_week_specific'])
        self.assertIsNone(data['week_start'])
        self.assertEqual(data['selected_hours'], [1, 2, 3])

    def test_week_data_default_week_is_the_current_week(self):
        """The [>] arrow's target FROM General -- jump into the current week --
        must be the actual current week, not null/absent."""
        response = self.client.get(self.week_url)
        self.assertEqual(response.json()['default_week'], self.current_week.isoformat())

    def test_week_data_for_a_specific_week(self):
        target = self.current_week + timedelta(weeks=1)
        response = self.client.get(self.week_url, {'week': target.isoformat()})
        data = response.json()
        self.assertTrue(data['is_week_specific'])
        self.assertEqual(data['week_start'], target.isoformat())
        self.assertIn(target.strftime('%b'), data['week_label'])

    def test_week_data_reflects_each_weeks_own_hours_not_the_previous_response(self):
        """Regression for a real bug: the client used to keep showing (and
        would then re-save) whichever hours were on the PREVIOUSLY viewed
        week's grid after switching weeks, because the hidden field wasn't
        updated from the new week's response before the grid repainted. The
        server-side contract this depends on -- that each week's AJAX
        response carries THAT week's own saved hours, not a stale/shared
        value -- is what's verified here; the client-side wiring is the fix,
        this guards the data it must be fed."""
        week_a = self.current_week + timedelta(weeks=1)
        week_b = self.current_week + timedelta(weeks=2)
        PlayerSchedule.objects.create(
            profile=self.profile, week_start=week_a, available_hours=[10, 20])
        PlayerSchedule.objects.create(
            profile=self.profile, week_start=week_b, available_hours=[99, 150])

        data_a = self.client.get(self.week_url, {'week': week_a.isoformat()}).json()
        data_b = self.client.get(self.week_url, {'week': week_b.isoformat()}).json()

        self.assertEqual(data_a['selected_hours'], [10, 20])
        self.assertEqual(data_b['selected_hours'], [99, 150])
        # Fetching week B's data must not have mutated or been influenced by
        # week A's -- re-fetch A to confirm it's still exactly what it was.
        data_a_again = self.client.get(self.week_url, {'week': week_a.isoformat()}).json()
        self.assertEqual(data_a_again['selected_hours'], [10, 20])

    def test_week_data_clamps_out_of_range_weeks_server_side(self):
        """A crafted ?week= beyond the bound must not escape the clamp just
        because it arrived via the JSON endpoint instead of the full page."""
        from the_gatehouse.views import AVAILABILITY_WEEKS_FORWARD
        too_far = self.current_week + timedelta(weeks=AVAILABILITY_WEEKS_FORWARD + 10)
        response = self.client.get(self.week_url, {'week': too_far.isoformat()})
        data = response.json()
        self.assertEqual(
            data['week_start'],
            (self.current_week + timedelta(weeks=AVAILABILITY_WEEKS_FORWARD)).isoformat(),
        )

    def test_week_data_never_writes(self):
        target = self.current_week + timedelta(weeks=1)
        self.client.get(self.week_url, {'week': target.isoformat()})
        self.assertFalse(
            PlayerSchedule.objects.filter(
                profile=self.profile, week_start=target).exists()
        )

    def test_week_data_includes_prev_next_bounds(self):
        target = self.current_week + timedelta(weeks=1)
        response = self.client.get(self.week_url, {'week': target.isoformat()})
        data = response.json()
        self.assertEqual(data['next_week'], (target + timedelta(days=7)).isoformat())
        self.assertEqual(data['prev_week'], (target - timedelta(days=7)).isoformat())

    def test_week_data_at_the_current_week_has_no_prev(self):
        response = self.client.get(self.week_url, {'week': self.current_week.isoformat()})
        data = response.json()
        self.assertIsNone(data['prev_week'])

    def test_save_requires_login(self):
        self.client.logout()
        response = self.client.post(self.save_url, {
            'timezone': 'UTC', 'drawn_timezone': 'UTC', 'available_hours': '', 'action': 'save',
        })
        self.assertEqual(response.status_code, 302)

    def test_save_persists_and_returns_fresh_state(self):
        target = self.current_week + timedelta(weeks=1)
        response = self.client.post(self.save_url, {
            'timezone': 'UTC', 'drawn_timezone': 'UTC',
            'available_hours': '10,11',
            'week_start': target.isoformat(),
            'action': 'save',
        })
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['selected_hours'], [10, 11])
        self.assertTrue(data['has_own_row'])
        row = PlayerSchedule.objects.get(profile=self.profile, week_start=target)
        self.assertEqual(row.available_hours, [10, 11])

    def test_save_does_not_redirect(self):
        """The whole point of the AJAX endpoint: no 3xx, just JSON in place."""
        response = self.client.post(self.save_url, {
            'timezone': 'UTC', 'drawn_timezone': 'UTC', 'available_hours': '5', 'action': 'save',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/json')

    def test_save_empty_grid_persists_an_explicit_empty_row(self):
        """The AJAX equivalent of the removed "No availability" button:
        Clear + Save must persist available_hours=[] with the row EXISTING."""
        target = self.current_week + timedelta(weeks=1)

        response = self.client.post(self.save_url, {
            'timezone': 'UTC', 'drawn_timezone': 'UTC', 'available_hours': '',
            'week_start': target.isoformat(), 'action': 'save',
        })
        self.assertTrue(response.json()['has_own_row'])
        row = PlayerSchedule.objects.get(
            profile=self.profile, week_start=target)
        self.assertEqual(row.available_hours, [])

    def test_save_with_an_invalid_timezone_returns_a_400_error_shape(self):
        response = self.client.post(self.save_url, {
            'timezone': 'Not/AZone', 'drawn_timezone': 'UTC',
            'available_hours': '5', 'action': 'save',
        })
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data['ok'])
        self.assertEqual(data['tag'], 'error')
        # Nothing was written on a validation failure.
        self.assertFalse(
            PlayerSchedule.objects.filter(profile=self.profile)
            .exclude(available_hours=[]).exists()
        )

    def test_save_get_is_rejected(self):
        response = self.client.get(self.save_url)
        self.assertEqual(response.status_code, 405)

    def test_week_data_post_is_rejected(self):
        response = self.client.post(self.week_url)
        self.assertEqual(response.status_code, 405)


class AvailabilityNavigatorRenderTests(_NoLoginSignalMixin, TestCase):
    """The merged navigator card: arrows are HIDDEN (not greyed-out/disabled)
    when there's nowhere to go, and the week-only action buttons are hidden
    on the general view."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='navrender', password='pw')
        self.profile = self.user.profile
        self.client.force_login(self.user)
        self.url = reverse('availability')
        self.today = timezone.now().date()
        self.current_week = week_start_for(self.today)

    def _tag(self, body, element_id):
        """The opening tag's full text, up to its '>' -- wide enough to catch
        a `hidden` attribute that Django may have wrapped onto its own line."""
        start = body.index(f'id="{element_id}"')
        end = body.index('>', start)
        return body[max(0, start - 40):end]

    def test_prev_arrow_is_hidden_at_the_current_week(self):
        response = self.client.get(self.url, {'week': self.current_week.isoformat()})
        self.assertIn('hidden', self._tag(response.content.decode(), 'nav-prev'))

    def test_prev_arrow_is_present_past_the_current_week(self):
        target = self.current_week + timedelta(weeks=2)
        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertNotIn('hidden', self._tag(response.content.decode(), 'nav-prev'))

    def test_next_arrow_is_hidden_at_the_forward_cap(self):
        from the_gatehouse.views import AVAILABILITY_WEEKS_FORWARD
        target = self.current_week + timedelta(weeks=AVAILABILITY_WEEKS_FORWARD)
        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertIn('hidden', self._tag(response.content.decode(), 'nav-next'))

    def test_next_arrow_is_hidden_on_general(self):
        """[>] only steps through real weeks -- switching into week-specific
        mode is the tabs' job now, so the arrow stays hidden (space still
        reserved) until Weekly Availability is actually selected."""
        response = self.client.get(self.url)
        self.assertIn('hidden', self._tag(response.content.decode(), 'nav-next'))

    def test_next_arrow_shown_once_a_week_is_selected(self):
        target = self.current_week + timedelta(weeks=1)
        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertNotIn('hidden', self._tag(response.content.decode(), 'nav-next'))

    def test_arrows_sit_in_fixed_width_slot_wrappers(self):
        """The arrow buttons are wrapped in .avail-week-arrow slots so the
        week label stays centered whether or not the inner button is hidden
        -- confirm the wrapper markup is actually present, not just the
        buttons themselves."""
        response = self.client.get(self.url)
        body = response.content.decode()
        self.assertIn('avail-week-arrow--prev', body)
        self.assertIn('avail-week-arrow--next', body)

    def test_general_tab_active_on_general(self):
        response = self.client.get(self.url)
        self.assertIn('active', self._tag(response.content.decode(), 'tab-general'))
        self.assertNotIn('active', self._tag(response.content.decode(), 'tab-weekly'))

    def test_weekly_tab_active_for_a_specific_week(self):
        target = self.current_week + timedelta(weeks=1)
        response = self.client.get(self.url, {'week': target.isoformat()})
        body = response.content.decode()
        self.assertIn('active', self._tag(body, 'tab-weekly'))
        self.assertNotIn('active', self._tag(body, 'tab-general'))

    def test_weekly_tab_targets_the_current_week_when_on_general(self):
        response = self.client.get(self.url)
        tag = self._tag(response.content.decode(), 'tab-weekly')
        self.assertIn(f'data-week="{self.current_week.isoformat()}"', tag)

    def test_hour_count_badge_is_gone_from_this_page(self):
        response = self.client.get(self.url)
        self.assertNotContains(response, 'id="hour-count"')

    def test_fill_from_general_hidden_on_general(self):
        response = self.client.get(self.url)
        self.assertIn('hidden', self._tag(response.content.decode(), 'copy-from-general'))

    def test_fill_from_general_still_shown_once_the_week_has_its_own_row(self):
        """Confirmed with the user: Fill from General is a general-purpose
        "start over from my usual" tool, not a one-time seed -- it stays
        available even after the week already has its own saved row."""
        target = self.current_week + timedelta(weeks=1)
        PlayerSchedule.objects.create(
            profile=self.profile, week_start=target, available_hours=[1])
        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertNotIn('hidden', self._tag(response.content.decode(), 'copy-from-general'))

    def test_fill_from_general_shown_for_a_week_with_no_row_yet(self):
        target = self.current_week + timedelta(weeks=1)
        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertNotIn('hidden', self._tag(response.content.decode(), 'copy-from-general'))

    def test_the_standalone_which_week_card_is_gone(self):
        """The navigator now lives inside the Weekly Availability card -- no
        separate 'Which week' heading."""
        response = self.client.get(self.url)
        self.assertNotContains(response, 'Which week')

    def test_navigator_lives_inside_the_weekly_availability_card(self):
        """The mode tabs (which now serve as the section header) sit above
        the week navigator, which sits above the grid -- all inside the same
        card, in that order."""
        body = self.client.get(self.url).content.decode()
        tabs_idx = body.index('id="mode-tabs"')
        nav_idx = body.index('id="week-navigator"')
        grid_idx = body.index('id="availability-grid"')
        self.assertTrue(tabs_idx < nav_idx < grid_idx)


# A zone changes clocks once or twice a year, so no window fixed to today's date
# reliably holds a DST week: the tests that need one scan forward a full year and
# widen the page's navigable window (the views read it at call time) to reach it.
_DST_WEEKS_FORWARD = 53


def _first_week_from(start_week, predicate):
    """The first week within _DST_WEEKS_FORWARD of `start_week` satisfying `predicate`."""
    for i in range(_DST_WEEKS_FORWARD + 1):
        candidate = start_week + timedelta(weeks=i)
        if predicate(candidate):
            return candidate
    raise AssertionError("no qualifying week in the forward window")


def _is_us_fallback_week(week):
    return any(len(v) == 2 for v in week_grid_cells(week, 'America/New_York').values())


class WeekSpecificGridRenderTests(_NoLoginSignalMixin, TestCase):
    """The week-specific grid actually renders the UTC-week-direct model:
    real dated columns, disabled boundary cells, DST split cells -- and the
    general row and no other page stay on the untouched dateless rendering."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='gridrender', password='pw')
        self.profile = self.user.profile
        self.profile.timezone = 'America/New_York'
        self.profile.save(update_fields=['timezone'])
        self.client.force_login(self.user)
        self.url = reverse('availability')
        self.today = timezone.now().date()
        self.current_week = week_start_for(self.today)

    def test_week_specific_grid_has_eight_dated_columns(self):
        target = self.current_week + timedelta(weeks=1)
        response = self.client.get(self.url, {'week': target.isoformat()})
        body = response.content.decode()
        self.assertIn('availability-grid--8col', body)
        self.assertIn('avail-day-header--dated', body)
        self.assertEqual(body.count('avail-day-header--dated'), 8)

    def test_week_specific_grid_has_disabled_boundary_cells(self):
        target = self.current_week + timedelta(weeks=1)
        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertContains(response, 'avail-cell--disabled')

    def test_disabled_cells_get_a_legend_entry_in_week_mode(self):
        """Distinct from a plain unselected cell (both used to be flat light
        grey) and explained in the legend, same as the general-preview
        cells already are."""
        target = self.current_week + timedelta(weeks=1)
        response = self.client.get(self.url, {'week': target.isoformat()})
        body = response.content.decode()
        legend_start = body.index('id="availability-legend-disabled"')
        legend_tag_end = body.index('>', legend_start)
        self.assertNotIn('hidden', body[legend_start:legend_tag_end])
        self.assertIn('avail-legend-swatch--disabled', body)

    def test_general_grid_has_no_dated_headers_or_disabled_cells(self):
        response = self.client.get(self.url)
        body = response.content.decode()
        self.assertNotIn('avail-day-header--dated', body)
        self.assertNotIn('avail-cell--disabled', body)
        self.assertNotIn('availability-grid--8col', body)
        legend_start = body.index('id="availability-legend-disabled"')
        legend_tag_end = body.index('>', legend_start)
        self.assertIn('hidden', body[legend_start:legend_tag_end])

    def _get_fallback_week(self):
        fallback_week = _first_week_from(self.current_week, _is_us_fallback_week)
        with mock.patch('the_gatehouse.views.AVAILABILITY_WEEKS_FORWARD', _DST_WEEKS_FORWARD):
            return self.client.get(self.url, {'week': fallback_week.isoformat()})

    def test_dst_fallback_week_renders_split_cells(self):
        response = self._get_fallback_week()
        self.assertContains(response, 'avail-cell--split')

    def test_dst_split_cells_carry_two_distinct_data_how_values(self):
        """Regression for a real bug: availability_grid.js used to overwrite
        EVERY cell's data-how with a freshly computed day*24+hour, which
        collapsed the two split cells (same data-day/data-hour, different
        data-how) onto one key -- selecting the left cell silently saved as
        the right one. The fix is JS-side (preserve a pre-existing data-how
        instead of recomputing it), but the two real UTC hours must already
        be distinct in the server-rendered HTML for that fix to have anything
        correct to preserve -- assert that here."""
        response = self._get_fallback_week()
        body = response.content.decode()
        split_start = body.index('avail-cell-split')
        split_end = body.index('</div>', body.index('</div>', split_start) + 1)
        split_html = body[split_start:split_end]
        import re
        hows = re.findall(r'data-how="(\d+)"', split_html)
        self.assertEqual(len(hows), 2)
        self.assertNotEqual(hows[0], hows[1])

    def test_a_zero_offset_week_has_seven_columns_not_eight(self):
        """A DST zone at its zero-offset time of year renders like General --
        exactly 7 columns, no partial/disabled boundary cells -- confirming
        column count is decided by the real offset that week, not the zone.
        Found by scanning forward for a week where London (a DST zone) is at
        GMT (UTC+0), rather than a hardcoded date that would eventually fall
        outside the navigator's rolling forward window and start clamping."""
        from zoneinfo import ZoneInfo
        self.profile.timezone = 'Europe/London'
        self.profile.save(update_fields=['timezone'])
        tz = ZoneInfo('Europe/London')
        target = None
        for i in range(13):
            candidate = self.current_week + timedelta(weeks=i)
            offset = datetime.combine(candidate, datetime.min.time(), dt_timezone.utc).astimezone(tz).utcoffset()
            if offset == timedelta(0):
                target = candidate
                break
        self.assertIsNotNone(target, "No zero-offset week found in the forward window")

        response = self.client.get(self.url, {'week': target.isoformat()})
        body = response.content.decode()
        self.assertNotIn('availability-grid--8col', body)
        self.assertNotIn('avail-cell--disabled', body)

    def test_saving_a_week_specific_row_touches_no_neighboring_weeks(self):
        """The old local-week reassembly could silently write up to 2-3
        neighboring rows; the UTC-direct model must touch exactly one."""
        target = self.current_week + timedelta(weeks=2)
        self.client.post(self.url, {
            'timezone': 'America/New_York', 'drawn_timezone': 'America/New_York',
            'available_hours': '10,50,100',
            'week_start': target.isoformat(),
            'action': 'save',
        })
        self.assertEqual(
            PlayerSchedule.objects.filter(profile=self.profile,
                                          week_start__isnull=False).count(),
            1,
        )
        row = PlayerSchedule.objects.get(
            profile=self.profile, week_start=target)
        self.assertEqual(row.available_hours, [10, 50, 100])

    def test_ajax_week_data_grid_html_matches_full_page_render(self):
        """The AJAX endpoint's grid_html must be the SAME grid a full page
        load would show for that week -- one rendering path, not two."""
        target = self.current_week + timedelta(weeks=1)
        page = self.client.get(self.url, {'week': target.isoformat()})
        ajax = self.client.get(reverse('availability-week-data'), {'week': target.isoformat()})
        self.assertIn(ajax.json()['grid_html'].strip(), page.content.decode())


class GeneralAvailabilityPreviewTests(_NoLoginSignalMixin, TestCase):
    """A week with no saved row of its own previews the general/standing
    pattern as a striped backdrop (avail-cell--general-preview) instead of
    starting silently blank -- but ONLY when the week truly has no row: the
    moment one exists (even an intentionally empty one from Clear + Save),
    the preview must not show. See the plan's has_own_row gating."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='previewer', password='pw')
        self.profile = self.user.profile
        self.profile.timezone = 'UTC'
        self.profile.save(update_fields=['timezone'])
        self.client.force_login(self.user)
        self.url = reverse('availability')
        self.today = timezone.now().date()
        self.current_week = week_start_for(self.today)

    def test_week_with_no_own_row_previews_exactly_the_general_hours(self):
        general = general_schedule_for(self.profile)
        general.available_hours = [9]  # Monday 9am, reference week.
        general.save(update_fields=['available_hours'])

        target = self.current_week + timedelta(weeks=1)
        expected = copy_from_general_utc_hours(general.available_hours, target, 'UTC')
        self.assertTrue(expected, "test needs a non-empty preview to be meaningful")

        response = self.client.get(self.url, {'week': target.isoformat()})
        body = response.content.decode()
        import re
        cell_tags = re.findall(r'<button[^>]*class="[^"]*avail-cell[^"]*"[^>]*>', body)
        preview_hows = sorted(
            int(re.search(r'data-how="(\d+)"', tag).group(1))
            for tag in cell_tags if 'avail-cell--general-preview' in tag)
        self.assertEqual(preview_hows, sorted(expected))
        # Still starts blank: nothing counted as selected. Checked against
        # the extracted cell tags themselves, not raw page text -- the
        # unqualified string 'is-selected' also appears incidentally in
        # unrelated page-wide CSS/JS boilerplate.
        self.assertTrue(cell_tags)
        self.assertFalse(any('is-selected' in tag for tag in cell_tags))

    def test_week_with_an_intentionally_empty_row_shows_no_preview(self):
        """The exact scenario flagged in review: Clear + Save on a week with
        a non-empty general pattern must NOT show general's pattern striped
        in, even though has_own_row is True only because of an explicit
        empty row, not because the row is missing."""
        general = general_schedule_for(self.profile)
        general.available_hours = [9]
        general.save(update_fields=['available_hours'])

        target = self.current_week + timedelta(weeks=1)
        self.assertTrue(copy_from_general_utc_hours(general.available_hours, target, 'UTC'))

        PlayerSchedule.objects.create(
            profile=self.profile, week_start=target, available_hours=[])

        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertNotContains(response, 'avail-cell--general-preview')

    def test_week_with_its_own_nonempty_row_shows_no_preview(self):
        general = general_schedule_for(self.profile)
        general.available_hours = [9]
        general.save(update_fields=['available_hours'])

        target = self.current_week + timedelta(weeks=1)
        expected = copy_from_general_utc_hours(general.available_hours, target, 'UTC')
        PlayerSchedule.objects.create(
            profile=self.profile, week_start=target, available_hours=expected)

        response = self.client.get(self.url, {'week': target.isoformat()})
        self.assertNotContains(response, 'avail-cell--general-preview')

    def test_general_view_shows_legend_but_hides_the_preview_swatch(self):
        general = general_schedule_for(self.profile)
        general.available_hours = [9]
        general.save(update_fields=['available_hours'])
        response = self.client.get(self.url)
        body = response.content.decode()
        self.assertNotIn('avail-cell--general-preview', body)

        # The legend itself (Available/Unavailable) stays visible on General.
        legend_start = body.index('id="availability-legend"')
        legend_tag_end = body.index('>', legend_start)
        self.assertNotIn('hidden', body[legend_start:legend_tag_end])

        # Only the third "general preview" item is hidden, since General has
        # no "not yet set for this week" distinction to explain.
        preview_item_start = body.index('id="availability-legend-preview"')
        preview_item_tag_end = body.index('>', preview_item_start)
        self.assertIn('hidden', body[preview_item_start:preview_item_tag_end])

    def test_dst_split_cell_previews_only_the_implied_half(self):
        """A DST fall-back slot's two real UTC hours are independently
        marked: if only one of them is in the (already has_own_row-gated)
        general_hours set, only that half's button carries the preview
        class, not both. copy_from_general_utc_hours itself always lights up
        both halves of a fall-back cell together (see its docstring), so
        this exercises _week_grid_template_context directly with a
        hand-built general_hours set to isolate the per-hour zip logic
        (§1/§2 of the plan) from that upstream behaviour."""
        from the_gatehouse.views import _week_grid_template_context

        target = date(2026, 10, 26)  # US fall-back week.
        cells = week_grid_cells(target, 'America/New_York')
        split_key = next((k, v) for k, v in cells.items() if len(v) == 2)
        (local_date, local_hour), utc_hows = split_key
        only_first_half = {utc_hows[0]}

        grid_columns = week_grid_columns(target, 'America/New_York')
        _columns, hour_rows = _week_grid_template_context(
            target, grid_columns, 'America/New_York', only_first_half)

        col_index = grid_columns.index(local_date)
        matching_row = next(r for r in hour_rows if r[0] == local_hour)
        cell_pairs = matching_row[3][col_index]
        self.assertEqual(len(cell_pairs), 2)
        self.assertEqual(dict(cell_pairs), {utc_hows[0]: True, utc_hows[1]: False})

    def test_change_timezone_recomputes_the_preview_for_the_new_zone(self):
        """Regression for the timezone-staleness bug found during planning:
        copy_from_general_hours is tz-dependent, and change_timezone must
        recompute it rather than reusing the value computed for the OLD zone
        at the top of the request."""
        general = general_schedule_for(self.profile)
        general.available_hours = [9]
        general.save(update_fields=['available_hours'])

        # The previews only differ in a week whose New York DST state differs from
        # the (winter) reference week -- Tokyo has no DST.
        target = _first_week_from(
            self.current_week + timedelta(weeks=1),
            lambda week: copy_from_general_utc_hours([9], week, 'America/New_York')
            != copy_from_general_utc_hours([9], week, 'Asia/Tokyo'))
        ny_expected = copy_from_general_utc_hours(general.available_hours, target, 'America/New_York')
        tokyo_expected = copy_from_general_utc_hours(general.available_hours, target, 'Asia/Tokyo')
        self.assertNotEqual(sorted(ny_expected), sorted(tokyo_expected),
                             "test needs a pair of zones whose preview actually differs")

        # Load the week under UTC first (profile default), then submit
        # change_timezone straight to Asia/Tokyo -- the bug reused whatever
        # copy_from_general_hours had been computed for at the TOP of this
        # same request (the OLD profile.timezone, UTC), not the new one.
        with mock.patch('the_gatehouse.views.AVAILABILITY_WEEKS_FORWARD', _DST_WEEKS_FORWARD):
            response = self.client.post(self.url, {
                'timezone': 'Asia/Tokyo', 'drawn_timezone': 'UTC',
                'available_hours': '',
                'week_start': target.isoformat(),
                'action': 'change_timezone',
            })
        body = response.content.decode()
        import re
        cell_tags = re.findall(r'<button[^>]*class="[^"]*avail-cell[^"]*"[^>]*>', body)
        preview_hows = sorted(
            int(re.search(r'data-how="(\d+)"', tag).group(1))
            for tag in cell_tags if 'avail-cell--general-preview' in tag)
        self.assertEqual(preview_hows, sorted(tokyo_expected))


class TimezoneCodeTests(TestCase):
    """time_parsing.timezone_code and Profile.timezone_code."""

    def test_known_zone_returns_a_short_code(self):
        from the_databot.services.time_parsing import timezone_code
        code = timezone_code('America/New_York', at=datetime(2026, 1, 1, tzinfo=dt_timezone.utc))
        self.assertEqual(code, 'EST')

    def test_dst_changes_the_code_for_the_same_zone(self):
        from the_databot.services.time_parsing import timezone_code
        winter = timezone_code('America/New_York', at=datetime(2026, 1, 1, tzinfo=dt_timezone.utc))
        summer = timezone_code('America/New_York', at=datetime(2026, 7, 1, tzinfo=dt_timezone.utc))
        self.assertNotEqual(winter, summer)

    def test_unknown_zone_returns_empty_string_not_an_exception(self):
        from the_databot.services.time_parsing import timezone_code
        self.assertEqual(timezone_code('Not/AZone'), '')
        self.assertEqual(timezone_code(''), '')
        self.assertEqual(timezone_code(None), '')

    def test_profile_property_is_blank_with_no_timezone_set(self):
        user = User.objects.create_user(username='tzcode1', password='pw')
        self.assertEqual(user.profile.timezone_code, '')

    def test_profile_property_reflects_its_timezone(self):
        user = User.objects.create_user(username='tzcode2', password='pw')
        user.profile.timezone = 'Asia/Tokyo'
        user.profile.save(update_fields=['timezone'])
        self.assertEqual(user.profile.timezone_code, 'JST')


class DisplayTimezoneCompareTests(_NoLoginSignalMixin, TestCase):
    """Profile.display_timezone: opt-out badge on the comparison page, editable
    from /availability alongside the timezone picker itself."""

    def setUp(self):
        super().setUp()
        from the_databot.models import LFGThread
        self.user = User.objects.create_user(username='badgeowner', password='pw')
        self.profile = self.user.profile
        self.profile.timezone = 'America/New_York'
        self.profile.save(update_fields=['timezone'])
        general_schedule_for(self.profile).available_hours = [1]
        PlayerSchedule.objects.filter(profile=self.profile, week_start=None).update(
            available_hours=[1])
        self.thread = LFGThread.objects.create(thread_id='tzbadge-thread-1', host=self.profile)
        self.thread.players.set([self.profile])
        self.client.force_login(self.user)
        self.compare_url = reverse('availability-compare')

    def test_defaults_to_true(self):
        self.assertTrue(self.profile.display_timezone)

    def test_badge_shown_by_default(self):
        from the_databot.services.time_parsing import timezone_code
        response = self.client.get(self.compare_url, {'lfg': self.thread.pk})
        self.assertContains(response, 'title="America/New_York"')
        # EST in winter, EDT in summer -- assert whichever actually applies right
        # now rather than hard-coding one, since %Z is correctly DST-aware.
        self.assertContains(response, timezone_code('America/New_York'))

    def test_badge_absent_when_opted_out_even_with_a_timezone_set(self):
        self.profile.display_timezone = False
        self.profile.save(update_fields=['display_timezone'])
        response = self.client.get(self.compare_url, {'lfg': self.thread.pk})
        self.assertNotContains(response, 'title="America/New_York"')

    def test_checkbox_round_trips_through_the_availability_form(self):
        url = reverse('availability')
        response = self.client.get(url)
        self.assertTrue(response.context['form']['display_timezone'].value())

        # An unchecked box posts nothing.
        self.client.post(url, {
            'timezone': 'America/New_York', 'drawn_timezone': 'America/New_York',
            'available_hours': '9', 'action': 'save',
        })
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.display_timezone)

        response = self.client.get(url)
        self.assertFalse(response.context['form']['display_timezone'].value())

    def test_saving_display_timezone_does_not_clobber_the_timezone_field(self):
        """The two fields ride in one update_fields save; only one changing must
        not accidentally drop or skip the other."""
        self.client.post(reverse('availability'), {
            'timezone': 'America/New_York', 'drawn_timezone': 'America/New_York',
            'available_hours': '9', 'action': 'save', 'display_timezone': 'on',
        })
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, 'America/New_York')
        self.assertTrue(self.profile.display_timezone)

        # Now flip only the checkbox off, timezone unchanged.
        self.client.post(reverse('availability'), {
            'timezone': 'America/New_York', 'drawn_timezone': 'America/New_York',
            'available_hours': '9', 'action': 'save',
        })
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, 'America/New_York')
        self.assertFalse(self.profile.display_timezone)


class AvailabilityMatrixTests(TestCase):
    """The comparison page's pure data functions."""

    HOURS = {1: [10, 11, 12, 13], 2: [11, 12, 13, 14], 3: [12, 13]}

    def test_matrix_maps_each_hour_to_who_is_free(self):
        matrix = availability_matrix(self.HOURS)
        self.assertEqual(sorted(matrix[12]), [1, 2, 3])
        self.assertEqual(matrix[10], [1])
        self.assertEqual(matrix[14], [2])

    def test_matrix_omits_hours_nobody_has(self):
        matrix = availability_matrix(self.HOURS)
        self.assertNotIn(9, matrix)
        self.assertNotIn(99, matrix)

    def test_matrix_of_nothing_is_empty(self):
        self.assertEqual(availability_matrix({}), {})
        self.assertEqual(availability_matrix({1: []}), {})

    def test_overlap_summary_on_a_known_fixture(self):
        summary = overlap_summary(self.HOURS)
        self.assertEqual(summary['overlap_hours'], [12, 13])
        self.assertEqual(summary['total'], 2)
        self.assertEqual(summary['best_block'], 2)
        self.assertEqual(summary['days'], 1)

    def test_overlap_summary_with_no_shared_hours(self):
        summary = overlap_summary({1: [10], 2: [20]})
        self.assertEqual(summary['overlap_hours'], [])
        self.assertEqual(summary['total'], 0)

    def test_overlap_summary_of_nothing(self):
        self.assertEqual(overlap_summary({})['total'], 0)

    def test_overlap_summary_wraps_the_week_boundary(self):
        """Sunday 23:00 + Monday 00:00 is one 2-hour block, not two."""
        sunday_23, monday_0 = 6 * 24 + 23, 0
        summary = overlap_summary({1: [sunday_23, monday_0], 2: [sunday_23, monday_0]})
        self.assertEqual(summary['best_block'], 2)

    def test_heat_bucket_is_keyed_on_players_missing(self):
        self.assertEqual(heat_bucket(4, 4), 'heat-0')   # everyone free
        self.assertEqual(heat_bucket(3, 4), 'heat-1')
        self.assertEqual(heat_bucket(2, 4), 'heat-2')
        self.assertEqual(heat_bucket(1, 4), 'heat-3')

    def test_heat_bucket_collapses_far_misses(self):
        self.assertEqual(heat_bucket(1, 5), 'heat-far')
        self.assertEqual(heat_bucket(2, 9), 'heat-far')

    def test_hour_nobody_is_free_gets_no_bucket(self):
        """An empty cell is not the same as a grey one."""
        self.assertIsNone(heat_bucket(0, 4))

    def test_reachable_buckets_truncate_for_small_groups(self):
        """A group of 3 can never be missing 4, so the legend must not claim it."""
        self.assertEqual(reachable_buckets(2), ['heat-0', 'heat-1'])
        self.assertEqual(reachable_buckets(3), ['heat-0', 'heat-1', 'heat-2'])
        self.assertEqual(reachable_buckets(4), ['heat-0', 'heat-1', 'heat-2', 'heat-3'])
        self.assertEqual(
            reachable_buckets(6),
            ['heat-0', 'heat-1', 'heat-2', 'heat-3', 'heat-far'],
        )
        self.assertEqual(reachable_buckets(0), [])


class AvailabilityCompareLFGTests(_NoLoginSignalMixin, TestCase):
    """The compare page can compare an LFG thread's roster, and REFUSES by
    rendering rather than 403-ing."""

    def setUp(self):
        super().setUp()
        from the_databot.models import LFGThread
        self.url = reverse('availability-compare')

        self.members = []
        for i in range(3):
            user = User.objects.create_user(username=f'lfgp{i}', password='pw')
            profile = user.profile
            profile.timezone = 'UTC'
            profile.save(update_fields=['timezone'])
            PlayerSchedule.objects.create(
                profile=profile, available_hours=[10, 11, 12])
            self.members.append(profile)

        self.thread = LFGThread.objects.create(thread_id='cmp-thread-1',
                                               host=self.members[0])
        self.thread.players.set(self.members)

        outsider = User.objects.create_user(username='lfgout', password='pw')
        self.outsider = outsider.profile

    def _get(self, profile, **params):
        self.client.force_login(profile.user)
        return self.client.get(self.url, params)

    def test_the_compare_grid_is_not_marked_editable(self):
        """This grid only pins a detail panel -- it has no drag-paint. The
        `--editable` marker is what carries `touch-action` in main.css, and a
        touch constraint here is pure loss: it stopped the grid scrolling
        sideways on a phone, so the right-hand days were unreachable."""
        response = self._get(self.members[1], lfg=self.thread.pk)
        self.assertContains(response, 'availability-grid')
        self.assertNotContains(response, 'availability-grid--editable')

    def test_a_roster_member_sees_the_comparison(self):
        response = self._get(self.members[1], lfg=self.thread.pk)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['can_view'])
        self.assertEqual(response.context['player_count'], 3)

    def test_the_host_sees_the_comparison(self):
        response = self._get(self.members[0], lfg=self.thread.pk)
        self.assertTrue(response.context['can_view'])

    def test_an_outsider_gets_an_explanation_not_a_403(self):
        response = self._get(self.outsider, lfg=self.thread.pk)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['can_view'])

    def test_a_refusal_leaks_no_availability(self):
        """Rendering instead of raising must not become a way to read when people
        are FREE. Names are a deliberate exception -- they go in the link preview
        so a URL pasted into Discord unfurls as something useful -- but the hours
        behind them stay gated."""
        response = self._get(self.outsider, lfg=self.thread.pk)
        self.assertEqual(response.context['player_count'], 0)
        self.assertEqual(response.context['players'], [])
        self.assertEqual(response.context['player_hours_json'], {})
        self.assertFalse(response.context['has_any_availability'])

    def test_a_refusal_still_names_the_players_for_the_link_preview(self):
        """The cost of that exception, pinned so it stays a decision rather than
        a drift: anyone holding the URL can read the roster."""
        response = self._get(self.outsider, lfg=self.thread.pk)
        description = response.context['meta_description']
        for member in self.members:
            self.assertIn(member.name, description)

    def test_an_empty_roster_is_not_public(self):
        """_thread_actor_error fails OPEN on an empty roster, which is right in
        Discord and wrong on the web."""
        from the_databot.models import LFGThread
        empty = LFGThread.objects.create(thread_id='cmp-thread-empty')
        response = self._get(self.outsider, lfg=empty.pk)
        self.assertFalse(response.context['can_view'])

    def test_a_non_numeric_lfg_id_is_a_404(self):
        response = self._get(self.members[0], lfg='nope')
        self.assertEqual(response.status_code, 404)

    def test_a_missing_thread_is_a_404(self):
        response = self._get(self.members[0], lfg=999999)
        self.assertEqual(response.status_code, 404)

    # ── logged out ──────────────────────────────────────────────────────────

    def test_a_logged_out_visitor_gets_the_page_not_a_redirect(self):
        """The link is handed out in Discord, so bouncing an anonymous visitor
        through OAuth tells them nothing about what they followed."""
        response = self.client.get(self.url, {'lfg': self.thread.pk})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['can_view'])

    def test_a_logged_out_visitor_is_offered_a_login_back_to_this_page(self):
        response = self.client.get(self.url, {'lfg': self.thread.pk})
        body = response.content.decode()
        self.assertIn('Log in with Discord', body)
        # The return trip must survive the QUERY STRING: the ? and = are encoded
        # so they stay part of `next` instead of terminating it. (Django's
        # urlencode filter leaves / alone, which is harmless here.)
        self.assertIn(f'next=/availability/compare/%3Flfg%3D{self.thread.pk}', body)

    def test_a_logged_in_but_refused_viewer_is_not_told_to_log_in(self):
        """They already are. Only the logged-out branch gets the button."""
        response = self._get(self.outsider, lfg=self.thread.pk)
        self.assertNotIn('Log in with Discord', response.content.decode())

    def test_a_logged_out_visitor_sees_no_availability(self):
        response = self.client.get(self.url, {'lfg': self.thread.pk})
        self.assertEqual(response.context['player_count'], 0)
        self.assertEqual(response.context['player_hours_json'], {})

    def test_the_link_preview_names_the_players_anonymously(self):
        """The unfurler has no session, so this is the ONLY case that matters
        for a preview -- if it keyed on can_view every shared link would preview
        as the refusal notice."""
        response = self.client.get(self.url, {'lfg': self.thread.pk})
        body = response.content.decode()
        self.assertIn('og:description', body)
        for member in self.members:
            self.assertIn(member.name, response.context['meta_description'])

    def test_a_players_link_previews_generically_when_logged_out(self):
        """?players= scopes to tournaments the VIEWER shares, so it resolves
        nobody without a session -- there is no roster to name."""
        slugs = ','.join(p.slug for p in self.members)
        response = self.client.get(self.url, {'players': slugs})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['can_view'])
        for member in self.members:
            self.assertNotIn(member.name, response.context['meta_description'])


class AvailabilityCompareWeekSpecificTests(_NoLoginSignalMixin, TestCase):
    """The compare page's ?week= mode: week-specific PlayerSchedule rows
    (falling back to general per player), edge fill-in from neighboring real
    weeks due to timezone differences, and the AJAX week-switch endpoint."""

    def setUp(self):
        super().setUp()
        from the_databot.models import LFGThread
        self.url = reverse('availability-compare')
        self.week_url = reverse('availability-compare-week-data')

        self.members = []
        for i in range(2):
            user = User.objects.create_user(username=f'wkp{i}', password='pw')
            profile = user.profile
            profile.timezone = 'UTC'
            profile.save(update_fields=['timezone'])
            PlayerSchedule.objects.create(
                profile=profile, available_hours=[10, 11, 12])
            self.members.append(profile)

        self.thread = LFGThread.objects.create(thread_id='wk-thread-1',
                                               host=self.members[0])
        self.thread.players.set(self.members)

        self.viewer = self.members[0]
        self.today = timezone.now().date()
        self.current_week = week_start_for(self.today)
        self.target_week = self.current_week + timedelta(weeks=1)

    def _get(self, url=None, **params):
        self.client.force_login(self.viewer.user)
        return self.client.get(url or self.url, params)

    def test_week_specific_row_overrides_general_for_that_player(self):
        PlayerSchedule.objects.create(
            profile=self.members[1],
            week_start=self.target_week, available_hours=[50, 51])
        response = self._get(lfg=self.thread.pk, week=self.target_week.isoformat())
        hours = response.context['player_hours_json']
        # player_hours_json is keyed by real-instant tokens (utc_instant_token)
        # in week-specific mode, not bare hour-of-week ints -- see
        # local_week_cell_shape's docstring for why a bare int is ambiguous
        # once hours from more than one source week are in play.
        expected = sorted(utc_instant_token(self.target_week, h) for h in [50, 51])
        self.assertEqual(sorted(hours[str(self.members[1].id)]), expected)
        # member[0] has no week-specific row -> falls back to general
        # [10,11,12], reinterpreted for THIS real week via
        # copy_from_general_utc_hours -- UTC (no DST), so the wall-clock
        # values are unchanged, but the token is still real-week-anchored.
        expected_general = sorted(
            utc_instant_token(self.target_week, h)
            for h in copy_from_general_utc_hours([10, 11, 12], self.target_week, 'UTC'))
        self.assertEqual(sorted(hours[str(self.members[0].id)]), expected_general)

    def test_explicitly_empty_week_specific_row_is_not_general_fallback(self):
        """A row EXISTS (even empty) -> it wins at its level, same
        row-exists-wins semantics schedules_for already guarantees
        elsewhere."""
        PlayerSchedule.objects.create(
            profile=self.members[1],
            week_start=self.target_week, available_hours=[])
        response = self._get(lfg=self.thread.pk, week=self.target_week.isoformat())
        hours = response.context['player_hours_json']
        self.assertEqual(hours[str(self.members[1].id)], [])

    def test_edge_fill_in_pulls_from_the_neighboring_real_week(self):
        """A positive-offset zone spills the target week's own late UTC hours
        onto local next-Monday -- verified directly during planning: for
        Asia/Tokyo the gap this leaves is local slots 0-8 (this week's own
        Monday morning), filled from the PREVIOUS real week's own late UTC
        hours (159-167) once resolved."""
        self.viewer.timezone = 'Asia/Tokyo'
        self.viewer.save(update_fields=['timezone'])
        prev_week = self.target_week - timedelta(weeks=1)
        PlayerSchedule.objects.create(
            profile=self.members[1],
            week_start=self.target_week, available_hours=[])
        PlayerSchedule.objects.create(
            profile=self.members[1],
            week_start=prev_week, available_hours=[159, 163, 167])
        response = self._get(lfg=self.thread.pk, week=self.target_week.isoformat())
        hours = sorted(response.context['player_hours_json'][str(self.members[1].id)])
        # Tokens are real-instant strings tagged with their SOURCE week (see
        # utc_instant_token) -- these three hours are prev_week's own, not
        # target_week's, even though they land on target_week's local slots
        # 0/4/8 once converted.
        expected = sorted(utc_instant_token(prev_week, h) for h in [159, 163, 167])
        self.assertEqual(hours, expected)

    def test_ajax_grid_html_matches_full_page_render(self):
        page = self._get(lfg=self.thread.pk, week=self.target_week.isoformat())
        ajax = self.client.get(self.week_url, {
            'lfg': self.thread.pk, 'week': self.target_week.isoformat()})
        self.assertTrue(ajax.json()['ok'])
        self.assertIn(ajax.json()['grid_html'].strip(), page.content.decode())

    def test_ajax_edit_url_carries_the_switched_to_week(self):
        """"My Availability" must follow the week the grid switches to, not
        stay pinned to whichever week the page first loaded with."""
        self.client.force_login(self.viewer.user)
        next_week = self.target_week + timedelta(weeks=1)
        ajax = self.client.get(self.week_url, {
            'lfg': self.thread.pk, 'week': next_week.isoformat()})
        data = ajax.json()
        self.assertIn(f'week={next_week.isoformat()}', data['edit_url'])
        page = self._get(lfg=self.thread.pk, week=next_week.isoformat())
        self.assertEqual(data['edit_url'], page.context['edit_url'])

    def test_ajax_endpoint_requires_get(self):
        self.client.force_login(self.viewer.user)
        response = self.client.post(self.week_url, {'lfg': self.thread.pk})
        self.assertEqual(response.status_code, 405)

    def test_ajax_endpoint_enforces_the_same_permission_as_the_full_page(self):
        """A refused viewer's week-switch must not leak hours -- the new
        endpoint re-runs the exact same can_view logic as the full page,
        not a weaker check of its own."""
        outsider = User.objects.create_user(username='wkout', password='pw')
        self.client.force_login(outsider)
        response = self.client.get(self.week_url, {
            'lfg': self.thread.pk, 'week': self.target_week.isoformat()})
        data = response.json()
        self.assertEqual(data['player_hours_json'], {})
        self.assertFalse(data['has_any_availability'])

    def test_no_week_param_defaults_to_the_current_week(self):
        """The compare page has no General mode: a specific real date is
        always more useful than the dateless "usual pattern" when comparing
        several players, so the page always shows one real week, defaulting
        to the current one on first load."""
        response = self._get(lfg=self.thread.pk)
        self.assertTrue(response.context['is_week_specific'])
        self.assertEqual(response.context['week_start'], self.current_week)

    def test_week_equals_general_also_defaults_to_the_current_week(self):
        """An old/bookmarked ?week=general link (from before General mode
        was removed) must not 404 or render a dateless grid -- it resolves
        the same way a bare request does."""
        response = self._get(lfg=self.thread.pk, week='general')
        self.assertTrue(response.context['is_week_specific'])
        self.assertEqual(response.context['week_start'], self.current_week)

    def test_dated_column_headers_replace_the_plain_day_name(self):
        """Column headers match the single-user weekly grid's own two-line
        weekday+date header, not a bare 'Mon'."""
        response = self._get(lfg=self.thread.pk)
        body = response.content.decode()
        self.assertContains(response, 'avail-day-header--dated')
        self.assertIn('avail-day-weekday', body)
        self.assertIn('avail-day-date', body)

    def test_no_mode_tabs_are_rendered(self):
        response = self._get(lfg=self.thread.pk)
        body = response.content.decode()
        self.assertNotIn('compare-mode-tabs', body)
        self.assertNotIn('compare-tab-general', body)
        self.assertNotIn('compare-tab-weekly', body)


class DismissNotificationTests(_NoLoginSignalMixin, TestCase):
    """Dismissals were silently failing, leaving is_dismissed False so the
    notification returned on the next page load.

    Two independent causes, both covered here:
      1. The base template never rendered {% csrf_token %}, so no csrftoken
         cookie existed for the X button's fetch to read -> 403.
      2. The View link fired a fetch from onclick and navigated immediately,
         so the request raced the page teardown.
    """

    def setUp(self):
        from the_gatehouse.models import UserNotification

        super().setUp()
        self.user = User.objects.create_user(username='notified', password='pw')
        self.other = User.objects.create_user(username='stranger', password='pw')
        self.notification = UserNotification.objects.create(
            profile=self.user.profile,
            message='Your match is scheduled.',
            related_url='/battlefield/',
        )
        self.url = reverse('dismiss-notification', args=[self.notification.id])

    def _refresh(self):
        self.notification.refresh_from_db()
        return self.notification

    def test_posting_dismisses_the_notification(self):
        """The X button's fetch path."""
        self.client.force_login(self.user)
        response = self.client.post(self.url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(self._refresh().is_dismissed)
        self.assertIsNotNone(self.notification.dismissed_at)

    def test_the_base_template_sets_a_csrf_cookie(self):
        """Regression test for bug 1. Without {% csrf_token %} in the base
        template Django has no reason to set the cookie, getCookie() returns
        null, and the dismissal 403s. This failed before the fix."""
        self.client.force_login(self.user)
        response = self.client.get('/')

        self.assertEqual(response.status_code, 200)
        self.assertIn('csrftoken', response.cookies)

    def test_a_missing_csrf_token_is_rejected(self):
        """Pins that CSRF is genuinely enforced, so the fix above is doing real
        work rather than papering over a disabled check."""
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        response = client.post(self.url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

        self.assertEqual(response.status_code, 403)
        self.assertFalse(self._refresh().is_dismissed)

    def test_get_with_next_dismisses_and_redirects(self):
        """The View link's path: no fetch, nothing to race."""
        self.client.force_login(self.user)
        response = self.client.get(self.url, {'next': '/battlefield/'})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/battlefield/')
        self.assertTrue(self._refresh().is_dismissed)

    def test_an_offsite_next_is_refused(self):
        """related_url is stored on the model and may be absolute, so an
        unvalidated next would be an open redirect."""
        self.client.force_login(self.user)
        response = self.client.get(self.url, {'next': 'https://evil.example.com/'})

        self.assertEqual(response.status_code, 302)
        self.assertNotIn('evil.example.com', response['Location'])
        self.assertTrue(self._refresh().is_dismissed)

    def test_another_users_notification_is_404(self):
        """Owner scoping must hold on the newly-allowed GET path too."""
        self.client.force_login(self.other)
        response = self.client.get(self.url, {'next': '/battlefield/'})

        self.assertEqual(response.status_code, 404)
        self.assertFalse(self._refresh().is_dismissed)

    def test_dismissing_twice_is_harmless(self):
        """A double-click or a retry must not error."""
        self.client.force_login(self.user)
        self.client.post(self.url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        response = self.client.post(self.url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(self._refresh().is_dismissed)

    def test_a_dismissed_notification_stops_being_shown(self):
        """The point of all of it: it actually stops appearing.

        Asserts against the same is_dismissed=False filter active_user_data()
        feeds the alert stack from, rather than rendering a page -- the context
        processor wraps its whole body in `except Exception` and falls back to a
        stub context, so a missing fixture there would mask this assertion
        instead of failing it."""
        from the_gatehouse.models import UserNotification

        def shown():
            return list(UserNotification.objects.filter(
                profile=self.user.profile, is_dismissed=False))

        self.assertIn(self.notification, shown())

        self.client.force_login(self.user)
        self.client.post(self.url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

        self.assertNotIn(self.notification, shown())


class TournamentGuildAutomationFormReminderTests(TestCase):
    """The match-reminder formset on the Edit Guild series-channels form.

    Reminders are rows rather than a field now, so "off" is no rows and a
    series can carry several. The channels form's clean() walks an explicit
    list of CHANNEL fields and never touches these.
    """

    def setUp(self):
        from the_warroom.models import Tournament
        self.guild = DiscordGuild.objects.create(
            guild_id="900400", name="Form Guild")
        self.tournament = Tournament.objects.create(
            name="Form Tournament", guild=self.guild)

    def _formset(self, rows, initial=0):
        """`rows` is a list of (minutes, text, delete) tuples."""
        from the_gatehouse.forms import make_reminder_formset
        data = {
            "reminders-TOTAL_FORMS": str(len(rows)),
            "reminders-INITIAL_FORMS": str(initial),
            "reminders-MIN_NUM_FORMS": "0",
            "reminders-MAX_NUM_FORMS": "1000",
        }
        for i, (minutes, text, delete) in enumerate(rows):
            data[f"reminders-{i}-match_reminder_minutes"] = minutes
            data[f"reminders-{i}-reminder_text"] = text
            if delete:
                data[f"reminders-{i}-DELETE"] = "on"
            existing = list(self.tournament.reminders.order_by("pk"))
            if i < initial:
                data[f"reminders-{i}-id"] = str(existing[i].pk)
        return make_reminder_formset(data, instance=self.tournament)

    def test_no_rows_means_no_reminders(self):
        formset = self._formset([])
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.assertEqual(self.tournament.reminders.count(), 0)

    def test_a_row_is_stored(self):
        formset = self._formset([("45", "kickoff soon", False)])
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        reminder = self.tournament.reminders.get()
        self.assertEqual(reminder.match_reminder_minutes, 45)
        self.assertEqual(reminder.reminder_text, "kickoff soon")

    def test_several_rows_are_stored(self):
        """The whole point of the change: more than one reminder per series."""
        formset = self._formset([("60", "an hour out", False),
                                 ("10", "ten minutes out", False)])
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.assertEqual(
            sorted(self.tournament.reminders.values_list(
                "match_reminder_minutes", flat=True)),
            [10, 60])

    def test_zero_is_a_real_lead_time(self):
        """0 means "ping at start time" -- with rows it is no longer the
        ambiguous value NULL had to stand in for."""
        formset = self._formset([("0", "starting now", False)])
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.assertEqual(self.tournament.reminders.get().match_reminder_minutes, 0)

    def test_negative_is_rejected(self):
        """PositiveIntegerField -- a negative lead time is meaningless."""
        self.assertFalse(self._formset([("-5", "nope", False)]).is_valid())

    def test_delete_removes_the_row(self):
        from the_warroom.models import ScheduledGameReminder
        ScheduledGameReminder.objects.create(
            tournament=self.tournament, match_reminder_minutes=30)
        formset = self._formset([("30", "gone", True)], initial=1)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.assertEqual(self.tournament.reminders.count(), 0)

    def test_two_rows_at_the_same_lead_are_rejected(self):
        """The unique constraint, surfaced as a form error rather than a 500."""
        formset = self._formset([("30", "first", False), ("30", "second", False)])
        self.assertFalse(formset.is_valid())


class ScheduleConfirmationToggleTests(TestCase):
    """require_participant_schedule_confirmation on the series-channels form: who
    may set a match time with /schedule set.

    The only non-channel FIELD on that form (reminders are rows), and the only one
    that isn't guild plumbing -- it was previously reachable from the Django admin
    alone."""

    def setUp(self):
        from the_warroom.models import Tournament
        # bot_member defaults to False, so the form's clean() skips every Discord
        # fetch and these tests stay offline.
        self.guild = DiscordGuild.objects.create(
            guild_id="900410", name="Toggle Guild")
        self.tournament = Tournament.objects.create(
            name="Toggle Tournament", guild=self.guild)

    def _form(self, **posted):
        from the_gatehouse.forms import TournamentGuildAutomationForm
        return TournamentGuildAutomationForm(
            {"thread_message": "", **posted},
            instance=self.tournament, guild=self.guild)

    def test_it_defaults_to_requiring_confirmation(self):
        self.assertTrue(self.tournament.require_participant_schedule_confirmation)

    def test_an_unchecked_box_turns_it_off(self):
        """An unchecked checkbox submits NOTHING, which is exactly why this works:
        absent binds to False on a bound ModelForm. A hidden companion input or a
        `value` on the widget would break it."""
        form = self._form()
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.tournament.refresh_from_db()
        self.assertFalse(self.tournament.require_participant_schedule_confirmation)

    def test_a_checked_box_turns_it_back_on(self):
        self.tournament.require_participant_schedule_confirmation = False
        self.tournament.save(
            update_fields=["require_participant_schedule_confirmation"])
        form = self._form(require_participant_schedule_confirmation="on")
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.tournament.refresh_from_db()
        self.assertTrue(self.tournament.require_participant_schedule_confirmation)

    def test_unchecking_is_not_a_validation_error(self):
        """A model BooleanField with a default is blank=True, so the form field is
        not required. If it ever became required, unchecking would fail instead of
        saving False -- which is the subtle way a checkbox like this breaks."""
        from the_gatehouse.forms import TournamentGuildAutomationForm
        field = TournamentGuildAutomationForm().fields[
            "require_participant_schedule_confirmation"]
        self.assertFalse(field.required)

    def test_it_saves_alongside_the_channels(self):
        form = self._form(results_channel="200000000000000011",
                          require_participant_schedule_confirmation="on")
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.tournament.refresh_from_db()
        self.assertEqual(self.tournament.results_channel, "200000000000000011")
        self.assertTrue(self.tournament.require_participant_schedule_confirmation)

    def test_the_summary_row_names_only_the_surprising_state(self):
        """The row list drops falsy values and this defaults to ON, so a row for the
        default would appear on every series and say nothing. Only the state worth
        surfacing -- players setting times unsupervised -- gets a line."""
        from the_gatehouse.views import _tournament_row_ctx
        labels = dict((lbl, val) for lbl, val, _tag in
                      _tournament_row_ctx(self.tournament, self.guild, {})["channels"])
        self.assertNotIn("Match scheduling", labels)

        self.tournament.require_participant_schedule_confirmation = False
        self.tournament.save(
            update_fields=["require_participant_schedule_confirmation"])
        labels = dict((lbl, val) for lbl, val, _tag in
                      _tournament_row_ctx(self.tournament, self.guild, {})["channels"])
        self.assertEqual(labels.get("Match scheduling"), "Players can set times")


class ReminderModalSaveTests(_NoLoginSignalMixin, TestCase):
    """The reminders through the REAL modal endpoint, which saves them in the
    same request as the channels. The formset tests above cover the rows in
    isolation; these cover the two committing (or refusing) together."""

    def setUp(self):
        super().setUp()
        from the_warroom.models import Tournament
        self.user = User.objects.create_user(username="remmod", password="pw")
        self.profile = Profile.objects.get(user=self.user)
        self.guild = DiscordGuild.objects.create(guild_id="911000", name="G")
        self.guild.guild_moderators.add(self.profile)
        self.tournament = Tournament.objects.create(name="T", guild=self.guild)
        self.client.force_login(self.user)
        self.url = reverse('guild-tournament-channels',
                           args=[self.guild.guild_id, self.tournament.pk])

    def _post(self, rows, initial=0, results_channel=""):
        data = {"results_channel": results_channel, "schedule_channel": "",
                "game_threads_channel": "", "game_threads_tag": "",
                "reminders-TOTAL_FORMS": str(len(rows)),
                "reminders-INITIAL_FORMS": str(initial),
                "reminders-MIN_NUM_FORMS": "0", "reminders-MAX_NUM_FORMS": "1000"}
        existing = list(self.tournament.reminders.order_by("pk"))
        for i, (minutes, text, delete) in enumerate(rows):
            data[f"reminders-{i}-match_reminder_minutes"] = minutes
            data[f"reminders-{i}-reminder_text"] = text
            if delete:
                data[f"reminders-{i}-DELETE"] = "on"
            if i < initial:
                data[f"reminders-{i}-id"] = str(existing[i].pk)
        return self.client.post(self.url, data, HTTP_HX_REQUEST="true")

    def test_get_renders_the_formset(self):
        response = self.client.get(self.url, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"TOTAL_FORMS", response.content)

    def test_saving_two_reminders_through_the_modal(self):
        response = self._post([("60", "hour out", False), ("10", "ten out", False)])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.tournament.reminders.count(), 2)

    def test_an_invalid_row_returns_422_and_saves_nothing(self):
        response = self._post([("-5", "bad", False)])
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.tournament.reminders.count(), 0)

    def test_one_bad_row_rolls_back_the_good_ones_beside_it(self):
        """Both or neither. The formset is saved as a unit, so a single invalid
        row must leave NOTHING written -- not the valid rows submitted with it,
        and not the edit to an existing row."""
        self._post([("60", "keep me", False)])
        self.assertEqual(self.tournament.reminders.count(), 1)

        response = self._post(
            [("60", "edited", False), ("-5", "bad", False)], initial=1)

        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.tournament.reminders.count(), 1)
        # The edit to the surviving row was rolled back with the bad one.
        self.assertEqual(self.tournament.reminders.get().reminder_text, "keep me")

    def test_thread_message_saves_through_the_modal(self):
        """thread_message rides on this same guild-plumbing form/endpoint as the
        channel ids -- it's gated by the same guild-moderator permission, not
        edited from the tournament's own content form."""
        data = {"results_channel": "", "schedule_channel": "",
                "game_threads_channel": "", "game_threads_tag": "",
                "thread_message": "Record it [here]({record_link}).",
                "reminders-TOTAL_FORMS": "0", "reminders-INITIAL_FORMS": "0",
                "reminders-MIN_NUM_FORMS": "0", "reminders-MAX_NUM_FORMS": "1000"}
        response = self.client.post(self.url, data, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        self.tournament.refresh_from_db()
        self.assertEqual(self.tournament.thread_message,
                         "Record it [here]({record_link}).")


class RenderDescriptionMarkdownTests(TestCase):
    """Sanitization for the Tournament/Stage/Round/Survey description markdown
    filter -- see the_gatehouse/services/markdown_utils.py."""

    def test_script_tag_is_stripped(self):
        html = render_description_markdown("<script>alert(1)</script>")
        self.assertNotIn("<script", html)
        self.assertNotIn("alert(1)</script>", html)

    def test_img_tag_is_stripped(self):
        html = render_description_markdown('<img src=x onerror=alert(1)>')
        self.assertNotIn("<img", html)
        self.assertNotIn("onerror", html)

    def test_javascript_link_is_neutralized(self):
        html = render_description_markdown("[click me](javascript:alert(1))")
        self.assertNotIn("javascript:", html)
        self.assertNotIn("<a", html)
        self.assertIn("click me", html)

    def test_https_link_gets_safe_rel_and_target(self):
        html = render_description_markdown("[safe](https://example.com)")
        self.assertIn('href="https://example.com"', html)
        self.assertIn('rel="nofollow noopener noreferrer"', html)
        self.assertIn('target="_blank"', html)

    def test_non_http_autolink_is_dropped(self):
        html = render_description_markdown("visit ftp://bad.example.com")
        self.assertNotIn("<a", html)
        self.assertIn("ftp://bad.example.com", html)

    def test_url_inside_code_span_is_not_autolinked(self):
        html = render_description_markdown(
            "`inline code with http://example.com in it`")
        self.assertNotIn("<a", html)
        self.assertIn("<code>", html)

    def test_h1_and_h2_are_demoted_to_h3(self):
        self.assertEqual(render_description_markdown("# Top Heading"), "<h3>Top Heading</h3>")
        self.assertEqual(render_description_markdown("## Sub Heading"), "<h3>Sub Heading</h3>")

    def test_bold_italic_and_lists_render(self):
        html = render_description_markdown("**bold** _italic_\n\n- one\n- two")
        self.assertIn("<strong>bold</strong>", html)
        self.assertIn("<em>italic</em>", html)
        self.assertIn("<li>one</li>", html)
        self.assertIn("<li>two</li>", html)

    def test_empty_value_returns_empty_string(self):
        self.assertEqual(render_description_markdown(""), "")
        self.assertEqual(render_description_markdown(None), "")


class RenderInlineMarkdownTests(SimpleTestCase):
    """The trusted inline renderer for the global message -- see
    the_gatehouse/services/markdown_utils.py."""

    def test_relative_link_opens_in_same_tab(self):
        html = render_inline_markdown("[Survey](/surveys/)")
        self.assertIn('href="/surveys/"', html)
        self.assertIn('class="alert-link"', html)
        self.assertNotIn('target=', html)

    def test_own_site_absolute_link_opens_in_same_tab(self):
        html = render_inline_markdown("[Home](https://www.therootdatabase.com/posts/)")
        self.assertIn('href="https://www.therootdatabase.com/posts/"', html)
        self.assertNotIn('target=', html)

    def test_external_link_opens_in_new_tab(self):
        html = render_inline_markdown("[Discord](https://discord.gg/x)")
        self.assertIn('target="_blank"', html)
        self.assertIn('rel="noopener noreferrer"', html)
        self.assertNotIn('data-external-link-warning', html)

    def test_unsafe_hrefs_are_unlinked(self):
        for href in ('javascript:alert(1)', '//evil.com', '/\\evil.com'):
            with self.subTest(href=href):
                html = render_inline_markdown(f"[x]({href})")
                self.assertNotIn('<a', html)
                self.assertNotIn('javascript:', html)

    def test_raw_html_is_stripped(self):
        html = render_inline_markdown('<script>alert(1)</script><img src=x onerror=alert(1)>')
        self.assertNotIn('<script', html)
        self.assertNotIn('<img', html)

    def test_inline_only(self):
        self.assertEqual(render_inline_markdown("Hello"), "Hello")
        self.assertEqual(render_inline_markdown("**Big** news"), "<strong>Big</strong> news")

    def test_bare_url_is_linked(self):
        html = render_inline_markdown("See https://discord.gg/x now")
        self.assertIn('<a href="https://discord.gg/x"', html)

    def test_empty(self):
        self.assertEqual(render_inline_markdown(""), "")
        self.assertEqual(render_inline_markdown(None), "")


class RenderDescriptionPlaintextTests(TestCase):
    """Plain-text stripping for meta descriptions -- see
    the_gatehouse/services/markdown_utils.py."""

    def test_markdown_syntax_is_stripped(self):
        text = render_description_plaintext(
            "**Bold** and _italic_ with a [link](https://example.com)")
        self.assertNotIn("**", text)
        self.assertNotIn("[", text)
        self.assertIn("Bold", text)
        self.assertIn("link", text)

    def test_html_is_stripped_not_executed(self):
        text = render_description_plaintext("<script>alert(1)</script> hello")
        self.assertNotIn("<script", text)
        self.assertIn("hello", text)

    def test_empty_value_returns_empty_string(self):
        self.assertEqual(render_description_plaintext(""), "")
        self.assertEqual(render_description_plaintext(None), "")


class BoxScoreTokenPageTests(TestCase):
    """The Box Score Token page: generating, listing, revoking and discarding
    personal box score tokens. All scoped to the logged-in profile."""

    def setUp(self):
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)
        self.user = User.objects.create_user(username='bstowner', password='x')
        self.profile = self.user.profile
        self.profile.group = Profile.GroupChoices.PLAYER
        self.profile.player_onboard = True
        self.profile.save()
        self.client.force_login(self.user)

    def _generate(self):
        return self.client.post(reverse('boxscore-token-generate'))

    def _age_tokens(self):
        """Step past the cooldown without sleeping."""
        from the_databot.models import BoxScoreUploadToken
        BoxScoreUploadToken.objects.update(
            created_at=timezone.now() - timedelta(minutes=5))

    def test_the_page_renders_empty(self):
        response = self.client.get(reverse('boxscore-tokens'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Nothing yet')

    def test_the_settings_page_links_to_it(self):
        response = self.client.get(reverse('user-settings'))
        self.assertContains(response, reverse('boxscore-tokens'))

    def test_generate_requires_post(self):
        response = self.client.get(reverse('boxscore-token-generate'))
        self.assertEqual(response.status_code, 405)

    def test_generating_shows_the_token_exactly_once(self):
        from the_databot.models import BoxScoreUploadToken
        response = self._generate()
        # Not fetched: following the redirect would itself be the one showing.
        self.assertRedirects(response, reverse('boxscore-tokens'),
                             fetch_redirect_response=False)
        page = self.client.get(reverse('boxscore-tokens'))
        shown = page.context['new_token']
        self.assertRegex(shown, r'^[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}$')
        token = BoxScoreUploadToken.objects.get()
        self.assertEqual(token.token_hash, BoxScoreUploadToken.hash_token(shown))
        self.assertTrue(token.thread.personal)
        self.assertContains(page, 'Waiting for upload')
        again = self.client.get(reverse('boxscore-tokens'))
        self.assertIsNone(again.context['new_token'])

    def test_a_second_token_inside_the_cooldown_is_refused(self):
        from the_databot.models import BoxScoreUploadToken
        self._generate()
        self._generate()
        self.assertEqual(BoxScoreUploadToken.objects.count(), 1)

    def test_live_tokens_are_capped(self):
        from the_databot.models import BoxScoreUploadToken
        from the_gatehouse.views import BOXSCORE_TOKEN_LIVE_LIMIT
        for _ in range(BOXSCORE_TOKEN_LIVE_LIMIT + 1):
            self._age_tokens()
            self._generate()
        self.assertEqual(BoxScoreUploadToken.objects.count(),
                         BOXSCORE_TOKEN_LIVE_LIMIT)

    def test_revoke_only_your_own_unused_token(self):
        from the_databot.models import BoxScoreUploadToken
        mine, _ = BoxScoreUploadToken.issue_personal(self.profile)
        other = Profile.objects.create(discord='bstother')
        theirs, _ = BoxScoreUploadToken.issue_personal(other)

        self.client.post(reverse('boxscore-token-revoke', args=[theirs.pk]))
        self.client.post(reverse('boxscore-token-revoke', args=[mine.pk]))
        mine.refresh_from_db()
        theirs.refresh_from_db()
        self.assertEqual(mine.status, BoxScoreUploadToken.Status.CANCELLED)
        self.assertEqual(theirs.status, BoxScoreUploadToken.Status.ISSUED)
        self.assertContains(self.client.get(reverse('boxscore-tokens')), 'Revoked')

    def test_a_used_token_cannot_be_revoked(self):
        from the_databot.models import BoxScoreUploadToken
        token, _ = BoxScoreUploadToken.issue_personal(self.profile)
        BoxScoreUploadToken.objects.filter(pk=token.pk).update(
            status=BoxScoreUploadToken.Status.APPLIED, payload={'seats': []})
        self.client.post(reverse('boxscore-token-revoke', args=[token.pk]))
        token.refresh_from_db()
        self.assertEqual(token.status, BoxScoreUploadToken.Status.APPLIED)

    def _review_upload(self, owner=None):
        """A personal upload waiting for review, with one blank seat."""
        from the_databot.models import BoxScoreUploadToken, LFGSeat
        token, _ = BoxScoreUploadToken.issue_personal(owner or self.profile)
        thread = token.thread
        thread.seating_set = True
        thread.save(update_fields=['seating_set'])
        LFGSeat.objects.create(thread=thread, profile=self.profile, seat_number=1)
        LFGSeat.objects.create(thread=thread, profile=None, seat_number=2)
        BoxScoreUploadToken.objects.filter(pk=token.pk).update(
            status=BoxScoreUploadToken.Status.APPLIED, used_at=timezone.now(),
            payload={'seats': [{'label': self.profile.name, 'profile_pk': self.profile.pk},
                               {'label': 'Mystery Player', 'profile_pk': None}]})
        return thread

    def test_a_review_row_names_the_unmatched_player_and_links_the_form(self):
        thread = self._review_upload()
        response = self.client.get(reverse('boxscore-tokens'))
        self.assertContains(response, 'Needs review')
        self.assertContains(response, 'Mystery Player')
        self.assertContains(response, '1 player to match')
        self.assertContains(response, 'Map or deck not in the box score')
        self.assertContains(response, f"{reverse('record-game')}?lfg={thread.pk}")

    def test_a_saved_draft_still_needs_review(self):
        """Save-progress sets thread.game but leaves the thread OPEN."""
        from the_databot.models import LFGThread
        thread = self._review_upload()
        game = Game.objects.create(final=False)
        LFGThread.objects.filter(pk=thread.pk).update(game=game)
        self.assertContains(self.client.get(reverse('boxscore-tokens')), 'Needs review')

    def test_discard_only_your_own_open_upload(self):
        from the_databot.models import LFGThread
        mine = self._review_upload()
        other = Profile.objects.create(discord='bstother2')
        theirs = self._review_upload(owner=other)
        self.client.post(reverse('boxscore-upload-discard', args=[theirs.pk]))
        self.client.post(reverse('boxscore-upload-discard', args=[mine.pk]))
        self.assertFalse(LFGThread.objects.filter(pk=mine.pk).exists())
        self.assertTrue(LFGThread.objects.filter(pk=theirs.pk).exists())

    def test_a_recorded_upload_cannot_be_discarded(self):
        from the_databot.models import LFGThread
        thread = self._review_upload()
        LFGThread.objects.filter(pk=thread.pk).update(status=LFGThread.Status.RECORDED)
        self.client.post(reverse('boxscore-upload-discard', args=[thread.pk]))
        self.assertTrue(LFGThread.objects.filter(pk=thread.pk).exists())


# ─────────────────────────────────────────────────────────────────────────────
# Buy Me a Coffee webhook
# ─────────────────────────────────────────────────────────────────────────────

import hashlib as _hashlib
import hmac as _hmac
import json as _json

from the_gatehouse.models import Supporter, SupportEvent

BMC_TEST_SECRET = 'test-bmc-secret'


@override_settings(BMC_WEBHOOK_SECRET=BMC_TEST_SECRET)
@mock.patch('the_gatehouse.tasks.send_rich_discord_message_task.delay')
class BMCWebhookTests(TestCase):
    url = '/webhooks/bmc/'

    def post(self, payload, secret=BMC_TEST_SECRET, signature=None):
        body = _json.dumps(payload).encode()
        if signature is None:
            signature = _hmac.new(secret.encode(), body, _hashlib.sha256).hexdigest()
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url, data=body, content_type='application/json',
                                    HTTP_X_SIGNATURE_SHA256=signature)

    def donation(self, event_id=10, payment_id=98765, type_='donation.created', live=True, **data):
        base = {'id': payment_id, 'supporter_id': 42, 'supporter_name': 'Alex',
                'supporter_email': 'alex@example.com', 'amount': 15.0, 'coffee_count': 3,
                'currency': 'USD', 'support_note': 'Keep it up', 'note_hidden': 'false',
                'created_at': 1719825600}
        base.update(data)
        return {'event_id': event_id, 'type': type_, 'live_mode': live,
                'created': 1719825600, 'attempt': 1, 'data': base}

    def membership(self, type_, event_id=20, **data):
        base = {'id': 555, 'supporter_id': 42, 'supporter_name': 'Alex', 'status': 'active',
                'amount': 5, 'currency': 'USD', 'started_at': 1719825600,
                'current_period_end': 4102444800, 'membership_level_name': 'Tea Club'}
        base.update(data)
        return {'event_id': event_id, 'type': type_, 'live_mode': True,
                'created': 1719825600, 'attempt': 1, 'data': base}

    def test_donation_creates_supporter_and_event(self, delay):
        resp = self.post(self.donation())
        self.assertEqual(resp.status_code, 200)
        supporter = Supporter.objects.get()
        self.assertEqual((supporter.bmc_supporter_id, supporter.name), ('42', 'Alex'))
        self.assertTrue(supporter.show_publicly)  # gave a name -> listed
        event = SupportEvent.objects.get()
        self.assertEqual(event.supporter, supporter)
        self.assertEqual(str(event.amount), '15.00')
        delay.assert_called_once()
        self.assertIn('bought 3 coffees', delay.call_args.args[0])

    def test_anonymous_donor_not_listed(self, delay):
        self.post(self.donation(supporter_id=None, supporter_email='', supporter_name='Someone'))
        self.post(self.donation(event_id=14, payment_id=3, supporter_id=7, supporter_email='', supporter_name=''))
        self.assertFalse(Supporter.objects.filter(show_publicly=True).exists())
        self.assertEqual(Supporter.objects.count(), 2)

    def test_admin_hide_survives_next_donation(self, delay):
        self.post(self.donation())
        Supporter.objects.update(show_publicly=False)
        self.post(self.donation(event_id=15, payment_id=4))
        self.assertFalse(Supporter.objects.get().show_publicly)

    def test_bad_signature_rejected(self, delay):
        resp = self.post(self.donation(), signature='0' * 64)
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(SupportEvent.objects.exists())

    @override_settings(BMC_WEBHOOK_SECRET='')
    def test_missing_secret_fails_closed(self, delay):
        resp = self.post(self.donation(), secret='')
        self.assertEqual(resp.status_code, 503)
        self.assertFalse(SupportEvent.objects.exists())

    def test_get_not_allowed(self, delay):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_bad_json_rejected(self, delay):
        body = b'not json'
        sig = _hmac.new(BMC_TEST_SECRET.encode(), body, _hashlib.sha256).hexdigest()
        resp = self.client.post(self.url, data=body, content_type='application/json',
                                HTTP_X_SIGNATURE_SHA256=sig)
        self.assertEqual(resp.status_code, 400)

    def test_retry_of_same_payment_is_not_duplicated(self, delay):
        self.post(self.donation(event_id=10))
        # A retry may carry a different event_id; the payment id is what dedupes it.
        resp = self.post(self.donation(event_id=11))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(SupportEvent.objects.count(), 1)
        self.assertEqual(delay.call_count, 1)

    def test_refund_marks_original_donation(self, delay):
        self.post(self.donation())
        self.post(self.donation(event_id=12, type_='donation.refunded', status='refunded', refunded='true'))
        original = SupportEvent.objects.get(event_type='donation.created')
        self.assertTrue(original.refunded)
        refund = SupportEvent.objects.get(event_type='donation.refunded')
        self.assertEqual(refund.supporter, original.supporter)

    def test_membership_start_then_cancel(self, delay):
        self.post(self.membership('membership.started'))
        supporter = Supporter.objects.get()
        self.assertTrue(supporter.is_member)
        self.assertTrue(supporter.is_active_member)
        self.post(self.membership('membership.cancelled', event_id=21, status='canceled',
                                  canceled='true', canceled_at=1719900000))
        supporter.refresh_from_db()
        self.assertFalse(supporter.is_member)
        self.assertIsNotNone(supporter.membership_ends)

    def test_lapsed_membership_is_not_active(self, delay):
        self.post(self.membership('membership.started', current_period_end=1719900000))
        supporter = Supporter.objects.get()
        self.assertTrue(supporter.is_member)
        self.assertFalse(supporter.is_active_member)

    def test_test_events_record_but_create_no_supporter(self, delay):
        # Dashboard test sends always use event_id 1; every press must still land.
        self.post(self.donation(event_id=1, live=False))
        self.post(self.donation(event_id=1, live=False))
        self.assertEqual(SupportEvent.objects.filter(live_mode=False).count(), 2)
        self.assertFalse(Supporter.objects.exists())
        self.assertTrue(delay.call_args.kwargs['title'].startswith('[TEST]'))

    def test_unknown_event_type_acknowledged(self, delay):
        resp = self.post({'event_id': 30, 'type': 'wishlist_payment.created', 'live_mode': True,
                          'created': 1719825600, 'attempt': 1, 'data': {'id': 7}})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(SupportEvent.objects.get().event_type, 'wishlist_payment.created')
        self.assertFalse(Supporter.objects.exists())

    def test_email_fallback_matches_existing_supporter(self, delay):
        self.post(self.donation(supporter_id=None))
        self.post(self.donation(event_id=13, payment_id=2, supporter_id=None))
        self.assertEqual(Supporter.objects.count(), 1)

    def test_broker_down_still_records(self, delay):
        delay.side_effect = KombuOperationalError('broker down')
        resp = self.post(self.donation())
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(SupportEvent.objects.exists())


class AboutSupportersTests(TestCase):
    def test_only_public_supporters_listed_and_slugless_not_linked(self):
        Supporter.objects.create(name='Hidden Person', show_publicly=False)
        Supporter.objects.create(name='Public Pat', show_publicly=True)
        profile = Profile.objects.create(discord='slugless_supporter')
        Profile.objects.filter(pk=profile.pk).update(slug=None)
        Supporter.objects.create(name='Linked', profile=Profile.objects.get(pk=profile.pk), show_publicly=True)
        resp = self.client.get(reverse('keep-about'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Public Pat')
        self.assertNotContains(resp, 'Hidden Person')
        self.assertContains(resp, 'support-btn')
        self.assertNotContains(resp, 'cdnjs.buymeacoffee.com')


class ProfileSupporterTeaTests(TestCase):
    def setUp(self):
        self.profile = Profile.objects.create(discord='tea_member')
        self.profile.refresh_from_db()

    def get(self):
        return self.client.get(reverse('player-detail', args=[self.profile.slug]))

    def test_active_public_member_gets_tea_link(self):
        Supporter.objects.create(profile=self.profile, show_publicly=True, is_member=True,
                                 membership_ends=timezone.now() + timedelta(days=10))
        resp = self.get()
        self.assertContains(resp, 'profile-supporter-tea')
        self.assertContains(resp, 'buymeacoffee.com/mrmirz')

    def test_no_icon_when_private_lapsed_or_not_member(self):
        Supporter.objects.create(profile=self.profile, show_publicly=False, is_member=True)
        Supporter.objects.create(profile=self.profile, show_publicly=True, is_member=True,
                                 membership_ends=timezone.now() - timedelta(days=1))
        Supporter.objects.create(profile=self.profile, show_publicly=True, is_member=False)
        self.assertNotContains(self.get(), 'profile-supporter-tea')


class ChangelogPaginationTests(TestCase):
    """The updates page loads further pages as you scroll (htmx). Every page's
    trigger must ask for the NEXT page of the same view -- the partial used to
    point at /updates/, which redirects to the latest changelog and drops
    ?page, so the third load came back as page 1 again."""

    def setUp(self):
        from the_gatehouse.models import Changelog
        from django.conf import settings
        self.page_size = settings.PAGE_SIZE
        start = date(2020, 1, 1)
        # Three full pages, newest first by date.
        self.changelogs = [
            Changelog.objects.create(version=f"1.{i}", title=f"Release {i}",
                                     date=start + timedelta(days=i))
            for i in range(self.page_size * 3)
        ]
        self.latest = max(self.changelogs, key=lambda c: c.date)

    def _page(self, number):
        url = reverse('changelog-select-view', kwargs={'slug': self.latest.slug})
        return self.client.get(f"{url}?page={number}", HTTP_HX_REQUEST='true')

    def test_each_loaded_page_asks_for_the_next_one(self):
        url = reverse('changelog-select-view', kwargs={'slug': self.latest.slug})
        body = self._page(2).content.decode()
        self.assertIn(f'hx-get="{url}?page=3"', body)
        self.assertNotIn(f'{reverse("changelog-list-view")}?page=', body)

    def test_a_later_page_is_not_the_first_page_again(self):
        first = self._page(1).content.decode()
        third = self._page(3).content.decode()
        oldest = min(self.changelogs, key=lambda c: c.date)
        self.assertIn(oldest.title, third)
        self.assertNotIn(oldest.title, first)
        self.assertNotIn(self.latest.title, third)

    def test_an_appended_page_brings_no_second_container(self):
        """Appended INTO #search-contents, so a wrapper of its own would nest a
        duplicate id with every page."""
        self.assertNotIn('id="search-contents"', self._page(2).content.decode())

    def test_the_last_page_has_no_further_trigger(self):
        self.assertNotIn('hx-trigger="revealed"', self._page(3).content.decode())

    def test_an_older_update_offers_a_way_back_to_the_latest(self):
        """Opened on a later page, nothing newer is reachable by scrolling."""
        oldest = min(self.changelogs, key=lambda c: c.date)
        body = self.client.get(reverse('changelog-select-view',
                                       kwargs={'slug': oldest.slug})).content.decode()
        self.assertIn('Go to latest update', body)
        self.assertIn(f'href="{reverse("changelog-list-view")}"', body)

    def test_the_latest_update_has_no_go_to_latest_button(self):
        body = self.client.get(reverse('changelog-select-view',
                                       kwargs={'slug': self.latest.slug})).content.decode()
        self.assertNotIn('Go to latest update', body)


class ImportChangelogSlugBackfillTests(TestCase):
    """import_changelog skips a version whose text is unchanged without saving
    it, and the slug is set by the save signals -- so a changelog imported
    before slugs existed never got one. Every import now backfills them."""

    def setUp(self):
        from the_gatehouse.models import Changelog
        self.old = Changelog.objects.create(version="1.2.3", date=date(2024, 1, 1))
        Changelog.objects.filter(pk=self.old.pk).update(slug=None)
        self.blank = Changelog.objects.create(version="1.2.4", date=date(2024, 2, 1))
        Changelog.objects.filter(pk=self.blank.pk).update(slug="")
        # No version sections at all, so only the backfill runs.
        tmp = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False)
        tmp.write("# Changelog\n")
        tmp.close()
        self.addCleanup(lambda: __import__("os").remove(tmp.name))
        patcher = mock.patch(
            "the_gatehouse.management.commands.import_changelog.CHANGELOG_PATH",
            tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_missing_and_blank_slugs_are_filled_in(self):
        call_command("import_changelog", stdout=io.StringIO())
        self.old.refresh_from_db()
        self.blank.refresh_from_db()
        self.assertEqual(self.old.slug, "1-2-3")
        self.assertEqual(self.blank.slug, "1-2-4")
        self.assertEqual(self.client.get(
            reverse("changelog-select-view", kwargs={"slug": "1-2-3"})).status_code, 200)

    def test_a_dry_run_changes_nothing(self):
        out = io.StringIO()
        call_command("import_changelog", "--dry-run", stdout=out)
        self.old.refresh_from_db()
        self.assertIsNone(self.old.slug)
        self.assertIn("Would add a slug to 1.2.3", out.getvalue())


class TesterOnboardTests(_NoLoginSignalMixin, TestCase):
    """Testers accept the tester agreement before tester-gated pages
    (tester_onboard_required); declining keeps them a tester."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='tester', password='pw')
        self.profile = self.user.profile
        self.profile.group = Profile.GroupChoices.PLAYER
        self.profile.player_onboard = True
        self.profile.save(update_fields=['group', 'player_onboard'])
        self.factory = RequestFactory()

    def _run_decorator(self, path='/beta/page/'):
        @views.tester_onboard_required
        def view(request):
            return HttpResponse('ok')
        request = self.factory.get(path)
        request.user = self.user
        SessionMiddleware(lambda r: None).process_request(request)
        request._messages = FallbackStorage(request)
        return view(request)

    def _set(self, **fields):
        for name, value in fields.items():
            setattr(self.profile, name, value)
        self.profile.save(update_fields=list(fields))

    def test_a_non_tester_is_refused(self):
        with self.assertRaises(views.PermissionDenied):
            self._run_decorator()

    def test_a_tester_who_hasnt_accepted_is_sent_to_the_agreement(self):
        self._set(tester=True)
        response = self._run_decorator()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('onboard-user', args=['tester']) + '?next=/beta/page/')

    def test_an_onboarded_tester_gets_the_page(self):
        self._set(tester=True, tester_onboard=True)
        self.assertEqual(self._run_decorator().content, b'ok')

    def test_accepting_onboards_and_returns(self):
        self._set(tester=True)
        self.client.force_login(self.user)
        page = self.client.get(reverse('onboard-user', args=['tester']))
        self.assertContains(page, 'Beta Tester')
        response = self.client.post(reverse('onboard-user', args=['tester']), {'next': '/beta/page/'})
        self.assertRedirects(response, '/beta/page/', fetch_redirect_response=False)
        self.profile.refresh_from_db()
        self.assertTrue(self.profile.tester_onboard)

    def test_a_non_tester_cant_accept(self):
        self.client.force_login(self.user)
        self.assertNotContains(self.client.get(reverse('onboard-user', args=['tester'])), 'Beta Tester')
        self.client.post(reverse('onboard-user', args=['tester']), {'next': '/'})
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.tester_onboard)

    def test_declining_keeps_the_tester_and_their_group(self):
        self._set(tester=True)
        self.client.force_login(self.user)
        self.client.post(reverse('onboard-decline', args=['tester']))
        self.profile.refresh_from_db()
        self.assertTrue(self.profile.tester)
        self.assertFalse(self.profile.tester_onboard)
        self.assertEqual(self.profile.group, Profile.GroupChoices.PLAYER)


class ManageTestersTests(_NoLoginSignalMixin, TestCase):
    """The admins' Beta Testers page: the testers, whether they've accepted, and
    an htmx search to invite players and remove testers."""

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user(username='boss', password='pw')
        Profile.objects.filter(user=self.admin).update(group=Profile.GroupChoices.ADMIN,
                                                       admin_onboard=True, player_onboard=True)

        def player(username, display, **fields):
            profile = User.objects.create_user(username=username, password='pw').profile
            profile.group = fields.pop('group', Profile.GroupChoices.PLAYER)
            profile.display_name = display
            profile.discord = username
            for name, value in fields.items():
                setattr(profile, name, value)
            profile.save()
            return profile
        self.player = player('acorn', 'Acorn Smith')
        self.waiting = player('birch', 'Birch Waiting', tester=True)
        self.accepted = player('cedar', 'Cedar Accepted', tester=True, tester_onboard=True)
        self.outcast = player('acornout', 'Acorn Outcast', group=Profile.GroupChoices.OUTCAST)
        self.client.force_login(self.admin)

    def test_only_admins(self):
        self.client.force_login(self.player.user)
        for url, method in ((reverse('manage-testers'), 'get'), (reverse('tester-search') + '?q=a', 'get'),
                            (reverse('tester-invite', args=[self.player.slug]), 'post'),
                            (reverse('tester-remove', args=[self.waiting.slug]), 'post')):
            self.assertEqual(getattr(self.client, method)(url).status_code, 403, url)
        self.waiting.refresh_from_db()
        self.assertTrue(self.waiting.tester)

    def test_the_page_lists_testers_and_whether_they_accepted(self):
        page = self.client.get(reverse('manage-testers')).content.decode()
        self.assertIn('Birch Waiting', page)
        self.assertIn('Cedar Accepted', page)
        self.assertNotIn('Acorn Smith', page)
        waiting_row = page[page.index(f'id="tester-{self.waiting.slug}"'):]
        self.assertIn('Waiting', waiting_row[:waiting_row.index('</button>')])
        accepted_row = page[page.index(f'id="tester-{self.accepted.slug}"'):]
        self.assertIn('Accepted', accepted_row[:accepted_row.index('</button>')])

    def test_search_finds_players_who_could_be_invited(self):
        found = self.client.get(reverse('tester-search'), {'q': 'acorn'}).content.decode()
        self.assertIn('Acorn Smith', found)
        self.assertNotIn('Acorn Outcast', found)               # not a player
        self.assertIn('Acorn Smith', self.client.get(reverse('tester-search'), {'q': 'smith'}).content.decode())
        self.assertNotIn('Birch', self.client.get(reverse('tester-search'), {'q': 'birch'}).content.decode())   # already a tester
        self.assertNotIn('Acorn', self.client.get(reverse('tester-search'), {'q': ''}).content.decode())

    def test_invite_makes_a_tester_who_still_has_to_accept(self):
        response = self.client.post(reverse('tester-invite', args=[self.player.slug]))
        self.assertContains(response, f'id="tester-{self.player.slug}"')
        self.assertContains(response, 'hx-swap-oob')
        self.player.refresh_from_db()
        self.assertTrue(self.player.tester)
        self.assertFalse(self.player.tester_onboard)
        self.assertEqual(self.client.get(reverse('tester-invite', args=[self.player.slug])).status_code, 405)

    def test_remove_clears_both(self):
        self.client.post(reverse('tester-remove', args=[self.accepted.slug]))
        self.accepted.refresh_from_db()
        self.assertFalse(self.accepted.tester)
        self.assertFalse(self.accepted.tester_onboard)

    def test_the_dashboard_links_it(self):
        website = Website.get_singular_instance()      # (the dashboard needs a Law check date)
        website.last_law_check = timezone.now()
        website.save()
        self.assertContains(self.client.get(reverse('admin-dashboard')), reverse('manage-testers'))


class SubmitterEditorTests(_NoLoginSignalMixin, TestCase):
    """A Player who submits a post becomes an Editor (at login, or when the post is
    rejected) so they can fix and resubmit it; the Submissions tab shows a post to
    whoever submitted it and to its designer."""

    def setUp(self):
        super().setUp()
        def user(name, group):
            u = User.objects.create_user(username=name, password='pw')
            Profile.objects.filter(user=u).update(group=group, player_onboard=True)
            u.refresh_from_db()
            return u
        self.submitter = user('submitter', Profile.GroupChoices.PLAYER)
        self.designer = user('designer', Profile.GroupChoices.DESIGNER)
        self.other = user('bystander', Profile.GroupChoices.PLAYER)
        self.admin = user('approver', Profile.GroupChoices.ADMIN)
        Profile.objects.filter(user=self.admin).update(admin_onboard=True)

    def _post(self, status=StatusChoices.SUBMITTED, designer=None):
        return Faction.objects.create(title='Pending Faction', animal='Fox', status=status,
                                      designer=(designer or self.designer).profile,
                                      submitted_by=self.submitter.profile)

    def test_login_promotes_a_player_who_has_submitted(self):
        from the_gatehouse import tasks
        self._post(designer=self.designer)
        with mock.patch('the_gatehouse.services.discord_oauth.discord_refresh_capability', return_value='ok'), \
             mock.patch('the_gatehouse.services.discord_oauth.get_user_guilds', return_value=[{'id': 'ww'}]), \
             mock.patch('the_gatehouse.services.discord_oauth.update_user_guilds'), \
             mock.patch('the_gatehouse.services.discord_oauth.derive_guild_membership',
                        return_value=(True, False, False, False)), \
             mock.patch('the_gatehouse.services.discord_oauth.get_discord_display_name', return_value=None):
            tasks.refresh_user_guilds(self.submitter)
        self.submitter.profile.refresh_from_db()
        self.assertEqual(self.submitter.profile.group, Profile.GroupChoices.EDITOR)

    def test_rejecting_promotes_a_player_submitter_only(self):
        post = self._post()
        self.client.force_login(self.admin)
        with mock.patch('the_gatehouse.views.send_discord_message_task'):
            self.client.post(reverse('reject-post', args=[post.id]), {'message': 'Needs a thread'})
        self.submitter.profile.refresh_from_db()
        self.assertEqual(self.submitter.profile.group, Profile.GroupChoices.EDITOR)
        # A Designer who submitted keeps their group.
        other = Faction.objects.create(title='Another Faction', animal='Fox', status=StatusChoices.SUBMITTED,
                                       designer=self.designer.profile, submitted_by=self.designer.profile)
        with mock.patch('the_gatehouse.views.send_discord_message_task'):
            self.client.post(reverse('reject-post', args=[other.id]), {'message': ''})
        self.designer.profile.refresh_from_db()
        self.assertEqual(self.designer.profile.group, Profile.GroupChoices.DESIGNER)

    def _tab(self, viewer, owner):
        self.client.force_login(viewer)
        return self.client.get(reverse('submitted-components', args=[owner.profile.slug]),
                               HTTP_HX_REQUEST='true')

    def test_the_submitter_and_the_designer_see_it(self):
        self._post()
        for owner in (self.submitter, self.designer):
            response = self._tab(owner, owner)
            self.assertContains(response, 'Pending Faction')
            profile_page = self.client.get(reverse('player-detail', args=[owner.profile.slug]))
            self.assertContains(profile_page, 'submissions-tab')

    def test_others_dont_and_approved_posts_never_show(self):
        self._post()
        self.assertEqual(self._tab(self.other, self.designer).status_code, 404)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse('player-detail', args=[self.designer.profile.slug])),
                               'submissions-tab')
        Faction.objects.update(status=StatusChoices.DEVELOPMENT)
        self.assertNotContains(self._tab(self.designer, self.designer), 'Pending Faction')


class DiscordDisplayNameTests(TestCase):
    """Emoji are stripped from each name before choosing, so an emoji-only
    name falls through to the next one instead of leaving the name blank."""

    def setUp(self):
        from allauth.socialaccount.models import SocialAccount
        self.user = User.objects.create_user(username='djangouser')
        self.social = SocialAccount.objects.create(
            user=self.user, provider='discord', uid='123',
            extra_data={'global_name': 'Foxy', 'username': 'foxhandle'},
        )

    def _name(self, nickname=None, **extra_data):
        from the_gatehouse.services.discord_oauth import get_discord_display_name
        if extra_data:
            self.social.extra_data = extra_data
            self.social.save()
        with mock.patch('the_gatehouse.services.discord_oauth.get_ww_guild_nickname',
                        return_value=nickname):
            return get_discord_display_name(self.user)

    def test_a_usable_nickname_wins(self):
        self.assertEqual(self._name('Woodland Fox'), 'Woodland Fox')

    def test_an_emoji_only_nickname_falls_through_to_global_name(self):
        self.assertEqual(self._name('🦊'), 'Foxy')

    def test_all_emoji_names_fall_through_to_the_discord_username(self):
        self.assertEqual(self._name('🦊', global_name='✨🦊✨', username='foxhandle'), 'foxhandle')

    def test_emoji_are_stripped_from_a_mixed_name(self):
        self.assertEqual(self._name('Fox 🦊'), 'Fox')

    def test_no_discord_account_uses_the_django_username(self):
        from the_gatehouse.services.discord_oauth import get_discord_display_name
        self.social.delete()
        self.assertEqual(get_discord_display_name(self.user), 'djangouser')

    def test_clean_display_name(self):
        from the_gatehouse.services.discord_oauth import clean_display_name
        for value in (None, '', '   ', '🦊', '👨‍👩‍👧', '❤️'):
            self.assertIsNone(clean_display_name(value), repr(value))
        self.assertEqual(clean_display_name(' Fox 🦊 '), 'Fox')


class BetaFeaturesPageTests(_NoLoginSignalMixin, TestCase):
    """/beta/: the features in beta, for testers who accepted the agreement."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='betatester', password='pw')
        self.profile = self.user.profile
        self.profile.group = Profile.GroupChoices.PLAYER
        self.profile.player_onboard = True
        self.profile.save(update_fields=['group', 'player_onboard'])
        self.client.force_login(self.user)

    def _set(self, **fields):
        for name, value in fields.items():
            setattr(self.profile, name, value)
        self.profile.save(update_fields=list(fields))

    def test_a_non_tester_is_refused(self):
        self.assertEqual(self.client.get(reverse('beta-features')).status_code, 403)

    def test_a_tester_who_hasnt_accepted_is_sent_to_the_agreement(self):
        self._set(tester=True)
        response = self.client.get(reverse('beta-features'))
        self.assertRedirects(response, f"{reverse('onboard-user', args=['tester'])}?next=/beta/",
                             fetch_redirect_response=False)

    def test_an_onboarded_tester_sees_every_feature(self):
        from the_gatehouse.beta_features import BETA_FEATURES
        self._set(tester=True, tester_onboard=True)
        response = self.client.get(reverse('beta-features'))
        self.assertEqual(response.status_code, 200)
        for feature in BETA_FEATURES:
            self.assertContains(response, feature.title)
            if feature.url_name:
                self.assertContains(response, f'href="{reverse(feature.url_name)}"')
        # The menu link, on this page as on every other for a tester
        self.assertContains(response, f'href="{reverse("beta-features")}"')

    def test_the_menu_link_is_for_testers_only(self):
        response = self.client.get(reverse('user-settings'))
        self.assertNotContains(response, f'href="{reverse("beta-features")}"')

    def test_every_entry_is_well_formed(self):
        from the_gatehouse.beta_features import AREAS, BETA_FEATURES, STAGES
        keys = [f.key for f in BETA_FEATURES]
        self.assertEqual(len(keys), len(set(keys)), "BETA_FEATURES keys must be unique")
        for feature in BETA_FEATURES:
            with self.subTest(feature=feature.key):
                self.assertIn(feature.area, AREAS)
                self.assertIn(feature.stage, STAGES)
                if feature.url_name:
                    reverse(feature.url_name)      # a renamed URL fails here, not on the page
                else:
                    self.assertTrue(feature.where, "an entry with no page says where to find it")


class BetaRegistryTests(TestCase):
    """Every beta gate belongs to a BETA_FEATURES entry, and every entry's
    gates still exist -- so a feature can't ship to testers without being on
    the Beta Features page, or go public and stay on it."""

    REGISTRY = 'the_gatehouse/beta_features.py'
    # The page's own view and menu link are gated, but aren't a feature
    OWN_URLS = {'beta-features'}
    OWN_TEMPLATES = {'includes/_user_menu_items.html'}

    def _check(self, gated, claimed, kind, field):
        missing, stale = sorted(gated - claimed), sorted(claimed - gated)
        problems = [f"{name} is a beta {kind} but no feature claims it: add it to a feature's "
                    f"`{field}` in {self.REGISTRY}." for name in missing]
        problems += [f"{name} is in BETA_FEATURES `{field}` but is no longer a beta {kind}: "
                     f"if it went public, remove it (or the whole entry) from {self.REGISTRY}."
                     for name in stale]
        self.assertFalse(problems, "\n" + "\n".join(problems))

    def _claimed(self, field):
        from the_gatehouse.beta_features import BETA_FEATURES
        return {name for feature in BETA_FEATURES for name in getattr(feature, field)}

    def test_tester_gated_urls_are_all_claimed(self):
        from django.urls import get_resolver
        from django.urls.resolvers import URLResolver

        def patterns(resolver_patterns):
            for pattern in resolver_patterns:
                if isinstance(pattern, URLResolver):
                    yield from patterns(pattern.url_patterns)
                else:
                    yield pattern

        def gated(callback):
            view_class = getattr(callback, 'view_class', None)
            return (getattr(callback, 'beta_gated', False)
                    or getattr(getattr(view_class, 'dispatch', None), 'beta_gated', False))

        names = {p.name for p in patterns(get_resolver().url_patterns) if p.name and gated(p.callback)}
        self._check(names - self.OWN_URLS, self._claimed('url_names'), 'URL', 'url_names')

    def test_beta_bot_commands_are_all_claimed(self):
        from the_databot.services.discord_commands import BETA_COMMAND_VARIANTS
        self._check(set(BETA_COMMAND_VARIANTS), self._claimed('commands'), 'bot command', 'commands')

    def test_tester_template_blocks_are_all_claimed(self):
        import re
        from pathlib import Path
        from django.conf import settings

        tester_check = re.compile(r'\bprofile\.tester\b')
        found = set()
        for path in Path(settings.BASE_DIR).glob('*/templates/**/*.html'):
            if tester_check.search(path.read_text(encoding='utf-8', errors='ignore')):
                # As a template name: the part after templates/
                parts = path.parts
                found.add('/'.join(parts[parts.index('templates') + 1:]))
        self._check(found - self.OWN_TEMPLATES, self._claimed('templates'), 'template', 'templates')
