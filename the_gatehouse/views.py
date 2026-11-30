import json
import logging
from functools import wraps
from datetime import timedelta

from kombu.exceptions import OperationalError

from django.apps import apps
from django.core.paginator import Paginator, EmptyPage
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.cache import cache
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import connection, transaction
from django.db.models import Count, Q, Count, Avg, F
from django.http import JsonResponse, Http404, HttpResponseBadRequest, HttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_exempt
from django.utils.translation import gettext_lazy as _
from django.utils.translation import activate, get_language, ngettext
from django.urls import reverse
from django.views.generic import ListView

from the_warroom.models import (Tournament, Round, Effort, Game, EloSystem,
                                 effort_counts_for_round_q,
                                 effort_counts_for_tournament_q)
from the_keep.models import Faction, Post, RulesFile, LawGroup

from .forms import UserRegisterForm, ProfileUpdateForm, PlayerCreateForm, UserManageForm, MessageForm, GuildJoinRequestForm, GlobalMessageForm, SendNotificationForm, ThemeForm, BackgroundImageForm, ForegroundImageForm, HolidayForm, DiscordNotificationsForm, GuildEditForm, GuildLFGRoleForm, TournamentGuildAutomationForm, PlayerScheduleForm, make_reminder_formset
from .models import Profile, Language, Website, Changelog, DiscordGuild, DiscordGuildJoinRequest, UserNotification, MessageChoices, Theme, BackgroundImage, ForegroundImage, PageChoices, Holiday, PlayerSchedule, general_schedule_for, schedules_for, Supporter
from the_databot.models import GuildLFGRole
from the_databot.services.discordservice import (get_guild_roles, get_guild_forum_channels,
                                      get_forum_channel_info,
                                      get_guild_text_channels, guild_channel_names,
                                      refresh_guild_cache,
                                      bot_in_guild, user_can_manage_guild, _get_guild, register_guild_commands)
from .services.discord_oauth import update_discord_avatar, get_discord_invite_info, get_user_guilds
from .services.steam_openid import build_redirect_url, read_link_token, verify_response
from .services.context_service import get_daily_user_summary
from .services import bmc
from .utils import build_absolute_uri, plural
from .tasks import send_rich_discord_message_task, send_discord_message_task
from the_databot.tasks import register_guild_commands_task

logger = logging.getLogger(__name__)


def trigger_error(request):
    return render(request, '500.html')

def trigger_other_error(request):
    raise Exception("Test 500 error")



def register(request):
    if request.user.is_authenticated:
        return redirect(request.user.profile.get_absolute_url())
    if request.method == 'POST':
        form = UserRegisterForm(request.POST)
        if form.is_valid():
            form.save()
            username = form.cleaned_data.get('username')
            messages.success(request, f'Account created for {username}!')
            return redirect('login')
    else:
        form = UserRegisterForm()
    return render(request, 'the_gatehouse/register.html', {'form': form})

@login_required
def user_settings(request):
    league_status = request.user.profile.league
    if request.method == 'POST':
        # u_form = UserUpdateForm(request.POST, instance=request.user)
        p_form = ProfileUpdateForm(request.POST, 
                                   request.FILES, 
                                   instance=request.user.profile)
        # if u_form.is_valid() and p_form.is_valid():
        if p_form.is_valid():
            # u_form.save()
            p_form.save()
            # Check if user Registered for TTS League
            new_status = p_form.instance.league
            if new_status and not league_status:
                try:
                    # Get the 'Root TTS League' tournament, or return 404 if not found
                    digital_league = get_object_or_404(Tournament, name="Root TTS League")
                    
                    # Add the user to the tournament's players
                    digital_league.players.add(request.user.profile)
                    messages.success(request, f'You are now registered for Root TTS League!')
                except Tournament.DoesNotExist:
                    # Handle the case where the tournament doesn't exist
                    messages.error(request, 'Could not find the Root TTS League.')
            
            messages.success(request, _('Account updated!'))
            return redirect(request.user.profile.get_absolute_url())
        
    else:
        # u_form = UserUpdateForm(instance=request.user)
        p_form = ProfileUpdateForm(instance=request.user.profile)

    # profile.schedules is a reverse MANAGER (a player can have Day by Day
    # week rows too), so the template can't reach General Availability on its
    # own. week_start=None is what picks the standing General row.
    from the_databot.services.time_parsing import describe_timezone
    general_schedule = PlayerSchedule.objects.filter(
        profile=request.user.profile, week_start=None
    ).first()

    context = {
        # 'u_form': u_form,
        'p_form': p_form,
        'availability_hours_count': len(general_schedule.available_hours) if general_schedule else 0,
        'availability_timezone': describe_timezone(request.user.profile.timezone),
        'has_api_key': bool(request.user.profile.api_key_hash),
        'api_key_created': request.user.profile.api_key_created,
        # Raw key is shown exactly once, right after generation; read-and-clear so a page
        # refresh does not show it again (it is not stored anywhere we can re-read it).
        'new_api_key': request.session.pop('new_api_key', None),
    }

    return render(request, 'the_gatehouse/user_settings.html', context)


@login_required
def discord_notification_settings(request):
    profile = request.user.profile
    if request.method == 'POST':
        form = DiscordNotificationsForm(request.POST, instance=profile)
        if form.is_valid():
            form.save()
            messages.success(request, _('Notification preferences updated!'))
            return redirect('discord-notifications')
    else:
        form = DiscordNotificationsForm(instance=profile)

    context = {
        'form': form,
        # The bot can only DM users who share a guild with it.
        'can_receive_dms': profile.can_receive_dms,
        # The standalone boolean toggles (the "your games & activity" card). The
        # two per-component groups (new_notify/stable_notify) + their master
        # checkboxes are laid out separately in the template.
        'activity_fields': [
            'notify_game_recorded',
            'notify_tournament_game_recorded',
            'notify_post_game_recorded',
            'notify_post_approved',
            'notify_survey_response',
        ],
    }
    return render(request, 'the_gatehouse/discord_notifications.html', context)



# How far into the future the week navigator's [>] arrow may go: a ~3 month
# planning horizon. Backward navigation has no such constant -- it just stops
# at the current week, since a past week has already happened.
AVAILABILITY_WEEKS_FORWARD = 12


def _resolve_week_start(raw, today):
    """Clamp a requested week (a date, or None for "general") into the navigable
    range: from the CURRENT week through AVAILABILITY_WEEKS_FORWARD weeks out.
    Always re-validated server-side -- the arrows' presence/absence in the
    template is a UX hint, not the actual guard.
    """
    from .services.availability import week_start_for

    if raw is None:
        return None
    current_week = week_start_for(today)
    furthest = current_week + timedelta(weeks=AVAILABILITY_WEEKS_FORWARD)
    requested_week = week_start_for(raw)
    if requested_week < current_week:
        return current_week
    if requested_week > furthest:
        return furthest
    return requested_week


def _parse_week_param(request, today):
    """The week axis of an availability request: '' / absent -> general. Only
    a form POST's `week_start` or a GET's `?week=` can request a specific
    week; anything else (or a malformed date) falls back to general rather
    than 500ing. Re-validated/clamped via _resolve_week_start regardless of
    what the client claims.

    Returns (week_start, is_week_specific). Standalone (reads only `request`
    and `today`) so it can be shared by any view keyed on a real week, not
    just the single-player editable grid -- see availability_compare.
    """
    from datetime import date as date_cls

    if request.method == 'POST':
        raw_week = request.POST.get('week_start', '')
    else:
        raw_week = request.GET.get('week', '')
    raw_week = (raw_week or '').strip()
    requested_week = None
    if raw_week and raw_week != 'general':
        try:
            requested_week = date_cls.fromisoformat(raw_week)
        except ValueError:
            requested_week = None
    week_start = _resolve_week_start(requested_week, today) if requested_week else None
    is_week_specific = week_start is not None
    return week_start, is_week_specific


def _grid_hour_labels(tz_name, week_start, is_week_specific):
    """hour_labels() for a grid drawn in `tz_name`: rows start at the zone's real
    minute offset ("9:30am" in a :30 zone), measured at the shown week, or at the
    reference week the General grid converts against."""
    from .services.availability import hour_labels
    return hour_labels(_grid_minute(tz_name, week_start, is_week_specific))


def _grid_minute(tz_name, week_start, is_week_specific):
    """The minute past the hour each grid row starts at, for `tz_name` -- see
    services.availability.zone_minute_offset."""
    from .services.availability import zone_minute_offset, week_minute_offset
    if is_week_specific and week_start:
        return week_minute_offset(week_start, tz_name)
    return zone_minute_offset(tz_name)


def _week_grid_template_context(week_start, grid_columns, tz_name, general_hours=()):
    """The template-ready column headers and per-row cell data for a
    week-specific grid, built from week_grid_columns/week_grid_cells.

    Returns (columns, hour_rows):
      columns   -- [{'header_label', 'header_sublabel', 'header_title'}, ...],
                   one per date in `grid_columns`, in order.
      hour_rows -- one entry per hour_labels() row: (hour, short_label,
                   long_label, cells), `cells` having exactly len(columns)
                   entries in column order, each a list of 0/1/2
                   (utc_how, is_preview) pairs for that (column, hour)
                   position (see week_grid_cells for why it's a list, not a
                   single value). Pre-zipped here rather than kept as two
                   parallel lists because Django templates cannot zip two
                   lists or index one by another loop's counter.

    `general_hours` -- the set of UTC hour-of-week ints the general/standing
    pattern implies for THIS week (see copy_from_general_utc_hours), already
    gated by the caller to be empty whenever the week has its own saved row
    (has_own_row) -- a cell's is_preview is simply "is this UTC hour in that
    set," so nothing here needs its own has_own_row check.

    Built here, not in the template, because Django templates cannot index a
    list by a loop variable -- nesting columns x hours to look up one cell
    the way the dateless day*24+hour case can isn't possible for the
    non-contiguous, DST-aware encoding a real UTC week uses.

    None, None when `grid_columns` is None (the general/dateless case, which
    doesn't use this at all).
    """
    from django.utils.formats import date_format
    from .services.availability import week_grid_cells

    if grid_columns is None:
        return None, None

    general_hours = set(general_hours)
    cells = week_grid_cells(week_start, tz_name)
    columns = [{
        'header_label': date_format(local_date, 'D'),
        'header_sublabel': date_format(local_date, 'n/j/y'),
        'header_title': date_format(local_date, 'l, F j, Y'),
    } for local_date in grid_columns]

    hour_rows = []
    # Labelled at the zone's real row start ("9:30am" in a :30 zone) -- measured
    # from THIS tz_name, so a just-changed timezone relabels correctly too.
    for hour, short_label, long_label in _grid_hour_labels(tz_name, week_start, True):
        row_cells = [
            [(utc_how, utc_how in general_hours)
             for utc_how in cells.get((local_date, hour), [])]
            for local_date in grid_columns
        ]
        hour_rows.append((hour, short_label, long_label, row_cells))
    return columns, hour_rows


def _resolve_availability_view(request, profile):
    """Full read-side state for one week target (General or a Day by Day week): the schedule
    row, its hours, the grid's column/cell layout, the navigator's bounds, and
    the "Copy from general" seed. Used for both the full-page render and the
    JSON endpoints, so there is exactly one implementation of "what does this
    week look like."

    Returns a dict; see the keys assigned below. `schedule` is a model
    instance (used by the full-page template) and is NOT JSON-serializable --
    JSON callers should pop it before responding.

    A week-specific row's grid is anchored to the UTC week itself, not
    reassembled into a local week -- `selected_hours` is simply the row's
    stored UTC hours, unconverted (see week_grid_cells/week_grid_columns for
    how those hours are laid out in the player's local-time grid for
    display). Only the GENERAL/standing row still uses the dateless
    reference-Monday conversion (utc_to_local_hours), since it has no real
    calendar week to anchor to.
    """
    from .services.availability import (utc_to_local_hours, week_grid_cells,
                                        week_grid_columns, copy_from_general_utc_hours,
                                        week_start_for)
    from the_databot.services.time_parsing import describe_timezone, valid_timezone

    week_start, is_week_specific = _parse_week_param(request, timezone.now().date())

    if is_week_specific:
        schedule = PlayerSchedule.objects.filter(
            profile=profile, week_start=week_start
        ).first()
    else:
        schedule = general_schedule_for(profile)

    # No profile timezone yet -> the grid renders in UTC and the template's JS
    # pre-selects the browser's zone in the picker. The first save persists it.
    tz_name = profile.timezone if valid_timezone(profile.timezone) else None
    has_own_row = schedule is not None

    grid_columns = None
    if is_week_specific:
        # A week with no row of its own starts BLANK, not auto-prefilled from
        # general -- see "Copy from general" below for the explicit action.
        selected = list(schedule.available_hours) if schedule else []
        grid_columns = week_grid_columns(week_start, tz_name)
    else:
        # Draw the stored UTC hours back in the user's local time -- the
        # general row is still the dateless reference-Monday template.
        selected = utc_to_local_hours(schedule.available_hours, tz_name)

    today = timezone.now().date()
    current_week = week_start_for(today)

    # For the "Copy from general" seed button: which of THIS real week's UTC
    # hours the player's General Availability implies -- see
    # copy_from_general_utc_hours for the local-slot cross-reference this
    # involves.
    copy_from_general_hours = []
    if is_week_specific:
        standing = PlayerSchedule.objects.filter(
            profile=profile, week_start=None
        ).first()
        if standing is not None:
            copy_from_general_hours = copy_from_general_utc_hours(
                standing.available_hours, week_start, tz_name)

    return {
        'week_start': week_start,
        'is_week_specific': is_week_specific,
        'schedule': schedule,
        'tz_name': tz_name,
        'timezone_display': describe_timezone(tz_name) if tz_name else '',
        # Minute past the hour the grid's rows start at (0 unless a :30/:45 zone).
        'grid_minute': _grid_minute(tz_name, week_start, is_week_specific),
        'selected_hours': selected,
        'grid_columns': grid_columns,
        'has_own_row': has_own_row,
        'copy_from_general_hours': copy_from_general_hours,
        'current_week': current_week,
        'prev_week': (week_start - timedelta(weeks=1)
                      if is_week_specific and week_start > current_week else None),
        'next_week': (week_start + timedelta(weeks=1)
                      if is_week_specific and week_start < current_week + timedelta(weeks=AVAILABILITY_WEEKS_FORWARD)
                      else None),
    }


def _apply_availability_action(profile, resolved, form):
    """The write side: interprets `action`/the submitted form against the
    week target already resolved by _resolve_availability_view,
    and persists it. Extracted so it is not duplicated between the
    redirect-based and JSON-based callers.

    Returns (action, message, tag, only_changing_timezone).
    """
    from .services.availability import local_to_utc_hours

    week_start = resolved['week_start']
    is_week_specific = resolved['is_week_specific']
    schedule = resolved['schedule']

    tz_name = form.cleaned_data['timezone']
    local_hours = form.cleaned_data['available_hours']
    # The zone the grid was DRAWN in, which is what those local hours mean. It
    # differs from tz_name exactly when the user is switching zones. Only
    # meaningful for the general/standing row -- a week-specific grid submits
    # real UTC hour-of-week values directly (see the template), so there is
    # nothing to convert for it regardless of which zone it was drawn in.
    drawn_tz = form.cleaned_data['drawn_timezone'] or tz_name
    action = form.data.get('action', 'save')
    # "Update timezone" re-renders under a new timezone instead of saving: the
    # local->UTC mapping needs ZoneInfo's DST rules, which the browser can't
    # reproduce from a fixed offset.
    only_changing_timezone = action == 'change_timezone'

    message, tag = None, None

    if not only_changing_timezone:
        if is_week_specific:
            # The grid submits real UTC hour-of-week ints directly (each cell
            # is keyed by its own UTC hour, labeled in local time only for
            # display) -- no conversion, and always exactly one row, never a
            # split across neighboring weeks.
            PlayerSchedule.objects.update_or_create(
                profile=profile, week_start=week_start,
                defaults={'available_hours': local_hours},
            )
        else:
            utc_hours = local_to_utc_hours(local_hours, drawn_tz)
            schedule.available_hours = utc_hours
            schedule.save(update_fields=['available_hours', 'updated_at'])
        message, tag = _('Availability updated!'), 'success'

    new_display_timezone = form.cleaned_data['display_timezone']
    changed_fields = []
    if profile.timezone != tz_name:
        profile.timezone = tz_name
        changed_fields.append('timezone')
    if profile.display_timezone != new_display_timezone:
        profile.display_timezone = new_display_timezone
        changed_fields.append('display_timezone')
    if changed_fields:
        # update_fields is required: a bare save() re-derives display_name and
        # can delete the profile's existing avatar.
        profile.save(update_fields=changed_fields)

    if only_changing_timezone:
        message, tag = _('Times are now shown in your new timezone.'), 'info'

    return action, message, tag, only_changing_timezone


@login_required
def availability_settings(request):
    """The /availability weekly grid.

    Availability is stored in UTC but drawn, and edited, in the player's own
    timezone -- so every hour crosses this view twice through the conversion
    service. Nothing here does offset arithmetic; see services/availability.py for
    why that distinction matters.

    Edits the player's General Availability (week_start=None) by default.
    `?week=<iso-date>` (or 'general') switches
    between the standing template and a specific real calendar week, navigated via
    [General] [<] [Week of X] [>] and clamped to [this week, +12 weeks].

    A week-specific row's grid IS the real UTC week (see week_grid_cells) --
    each cell is keyed by its own real UTC hour-of-week, labeled in the
    viewer's local time for display only. It is otherwise independent from
    the standing template: it starts blank, not prefilled, with an explicit
    "Copy from general" action to seed it.

    This is the first-load and no-JavaScript-fallback path: the page's own JS
    posts to availability_save / reads from availability_week_data instead once
    it's running, but the <form> here still works end-to-end on its own so the
    page degrades gracefully with JS off. Kept as a redirect-after-POST (not
    JSON) so a refresh after a plain form submit doesn't re-POST.
    """
    from .services.availability import (local_to_utc_hours, utc_to_local_hours,
                                        week_grid_columns, copy_from_general_utc_hours,
                                        hour_labels, DAY_LABELS)

    profile = request.user.profile
    resolved = _resolve_availability_view(request, profile)
    week_start = resolved['week_start']
    is_week_specific = resolved['is_week_specific']
    tz_name = resolved['tz_name']
    selected = resolved['selected_hours']
    grid_columns = resolved['grid_columns']
    copy_from_general_hours = resolved['copy_from_general_hours']

    if request.method == 'POST':
        form = PlayerScheduleForm(request.POST)
        if form.is_valid():
            action, message, tag, only_changing_timezone = _apply_availability_action(
                profile, resolved, form)
            if message:
                getattr(messages, tag)(request, message)

            if not only_changing_timezone:
                # Stay on whichever week they were editing.
                url = reverse('availability')
                params = {}
                if is_week_specific:
                    params['week'] = week_start.isoformat()
                return redirect(f'{url}?{urlencode(params)}' if params else url)

            # Re-label the SAME instants in the new zone. Availability is absolute:
            # switching what timezone you view it in must not change when you are
            # free, so the lit cells shift rows instead of staying put.
            tz_name = form.cleaned_data['timezone']
            local_hours = form.cleaned_data['available_hours']
            if is_week_specific:
                # The grid already submitted real UTC hour-of-week ints, so
                # the SELECTION is unchanged -- only the grid's local-time
                # LABELS (grid_columns) need recomputing for the new zone.
                selected = local_hours
                grid_columns = week_grid_columns(week_start, tz_name)
                # copy_from_general_hours (on `resolved`) was computed for the
                # OLD tz_name at the top of the view -- it's tz-dependent (the
                # general row's dateless->real-week conversion is DST/offset
                # sensitive), so it must be recomputed here too or the
                # preview cells below would be wrong for the new zone.
                standing = PlayerSchedule.objects.filter(
                    profile=profile, week_start=None
                ).first()
                copy_from_general_hours = (
                    copy_from_general_utc_hours(standing.available_hours, week_start, tz_name)
                    if standing is not None else [])
            else:
                drawn_tz = form.cleaned_data['drawn_timezone'] or tz_name
                selected = utc_to_local_hours(
                    local_to_utc_hours(local_hours, drawn_tz), tz_name)
    else:
        form = PlayerScheduleForm(initial={
            'timezone': tz_name or 'UTC',
            'display_timezone': profile.display_timezone,
            'week_start': week_start.isoformat() if week_start else '',
        })

    # Only preview general's pattern when this week has no saved row of its
    # own -- the moment a row exists (even an intentionally empty one), it's
    # authoritative and the preview must not show.
    general_hours = set(copy_from_general_hours) if not resolved['has_own_row'] else set()
    grid_template_columns, hour_rows = _week_grid_template_context(
        week_start, grid_columns, tz_name, general_hours)

    context = {
        'form': form,
        'schedule': resolved['schedule'],
        'selected_hours': selected,
        'timezone_name': tz_name,
        'timezone_display': resolved['timezone_display'],
        'days': DAY_LABELS,
        # (hour, '9am', '9:00 AM') per row -- see services.availability.hour_labels.
        # From the zone the grid is DRAWN in (tz_name, which change_timezone may
        # just have replaced), so a :30 zone's rows read "9:30am".
        'hours': _grid_hour_labels(tz_name, week_start, is_week_specific),
        'grid_minute': _grid_minute(tz_name, week_start, is_week_specific),
        # Week navigator state.
        'is_week_specific': is_week_specific,
        'week_start': week_start,
        # The grid partial's `columns`/`hour_rows` params (§3): only set for a
        # week-specific target, None otherwise -- see _week_grid_template_context.
        'grid_template_columns': grid_template_columns,
        'hour_rows': hour_rows,
        'has_own_row': resolved['has_own_row'],
        'prev_week': resolved['prev_week'],
        'next_week': resolved['next_week'],
        'default_week': resolved['current_week'],
        'copy_from_general_hours': resolved['copy_from_general_hours'],
    }
    return render(request, 'the_gatehouse/availability.html', context)


def _render_grid_html(resolved):
    """The grid partial's rendered HTML for the current week
    target -- reused by the JSON endpoints so a week-switch/save can swap
    #grid-container's innerHTML wholesale instead of JS reconstructing the
    grid's DOM (column count, split/disabled cells) from raw data. One
    rendering path (this template), not two.
    """
    from django.template.loader import render_to_string
    from .services.availability import DAY_LABELS

    # Only preview general's pattern when this week has no saved row of its
    # own -- see availability_settings for the same gate.
    general_hours = (set(resolved['copy_from_general_hours'])
                      if not resolved['has_own_row'] else set())
    columns, hour_rows = _week_grid_template_context(
        resolved['week_start'], resolved['grid_columns'], resolved['tz_name'], general_hours)
    return render_to_string('partials/availability_grid.html', {
        'grid_id': 'availability-grid',
        'field_id': 'id_available_hours',
        'clear_id': 'clear-grid',
        'editable': True,
        'columns': columns,
        'hour_rows': hour_rows,
        'days': DAY_LABELS,
        'hours': _grid_hour_labels(resolved['tz_name'], resolved['week_start'],
                                   resolved['is_week_specific']),
    })


def _availability_state_json(resolved):
    """The JSON-serializable subset of _resolve_availability_view's result,
    shared by availability_week_data and availability_save so both return the
    exact same shape and the client's applyState() only needs one code path.

    `grid_html` is the grid partial's fully rendered markup for this target
    (§3) -- the client swaps #grid-container's innerHTML with it rather than
    reconstructing the grid's DOM (column count, split/disabled cells) from
    raw data client-side, so there is exactly one place (this template) that
    knows how to lay a week out.
    """
    from django.utils.formats import date_format

    week_start = resolved['week_start']
    is_week_specific = resolved['is_week_specific']
    prev_week = resolved['prev_week']
    next_week = resolved['next_week']
    return {
        'is_week_specific': is_week_specific,
        'week_start': week_start.isoformat() if week_start else None,
        'week_label': (
            _('Week of %(date)s') % {'date': date_format(week_start, 'N j, Y')}
            if is_week_specific else _('Default Availability')
        ),
        'prev_week': prev_week.isoformat() if prev_week else None,
        'next_week': next_week.isoformat() if next_week else None,
        # The [>] arrow's target FROM General (jump into the current week) --
        # distinct from `next_week`, which is only set once already week-specific.
        'default_week': resolved['current_week'].isoformat(),
        'has_own_row': resolved['has_own_row'],
        'grid_minute': resolved['grid_minute'],
        'selected_hours': resolved['selected_hours'],
        'grid_html': _render_grid_html(resolved),
        'copy_from_general_hours': resolved['copy_from_general_hours'],
    }


@login_required
def availability_week_data(request):
    """GET JSON: the read-only state for a week target, used by
    the week navigator's arrows/General button to repaint the grid without a
    full page reload. Never writes -- see availability_save for the POST side.
    """
    if request.method != 'GET':
        return JsonResponse({'ok': False, 'message': _('GET required'), 'tag': 'error'}, status=405)
    profile = request.user.profile
    resolved = _resolve_availability_view(request, profile)
    return JsonResponse(_availability_state_json(resolved))


@login_required
def availability_save(request):
    """POST JSON: the AJAX equivalent of availability_settings's POST branch --
    Save goes through here once the page's JS is running (the plain <form>
    still posts to availability_settings when JS is off, so this is
    additive, not a replacement).

    Deliberately excludes "change_timezone": that action only re-renders in a
    new zone and never redirects even on the classic form path, which the
    calling JS handles by re-fetching availability_week_data after updating the
    timezone picker's own hidden fields -- see the template's script.
    """
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'message': _('POST required'), 'tag': 'error'}, status=405)

    profile = request.user.profile
    resolved = _resolve_availability_view(request, profile)
    form = PlayerScheduleForm(request.POST)
    if not form.is_valid():
        errors = ' '.join(
            str(msg) for field_errors in form.errors.values() for msg in field_errors
        )
        return JsonResponse(
            {'ok': False, 'message': errors or _('Could not save your availability.'), 'tag': 'error'},
            status=400,
        )

    _action, message, tag, _only_tz = _apply_availability_action(profile, resolved, form)

    # State may have changed (e.g. has_own_row flips after a first save, or
    # the grid's hours after any save) -- re-resolve rather than patch the
    # stale dict so the response always reflects what's actually on disk now.
    fresh = _resolve_availability_view(request, profile)
    payload = _availability_state_json(fresh)
    payload.update({'ok': True, 'message': message or _('Saved.'), 'tag': tag or 'success'})
    return JsonResponse(payload)


def _can_view_lfg_availability(profile, thread):
    """Whether `profile` may see an LFG thread's availability.

    The three tiers _thread_actor_error uses in Discord -- roster member, the
    thread's host, or a guild moderator -- with one deliberate difference: it
    FAILS OPEN on an empty roster ("no roster, nothing to protect", correct where
    those commands are how a table gets set up). On a web page that would make an
    empty thread's availability readable by anyone, so this fails closed and the
    caller renders the "no players" state instead.

    `guild` and `host` are both nullable (SET_NULL, and host is NULL on threads
    predating the field), so each tier is guarded rather than assumed.
    """
    if thread.players.filter(pk=profile.pk).exists():
        return True
    if thread.host_id and thread.host_id == profile.pk:
        return True
    if thread.guild_id and can_moderate_guild(profile, thread.guild):
        return True
    return False


def _compare_viewer_tz(request):
    """(viewer, tz_name) for a compare request.

    viewer is None for an anonymous visitor. Every player is drawn on the VIEWER's
    clock so they're comparable on one grid; an anonymous visitor has no timezone,
    so UTC (tz_name None)."""
    from the_databot.services.time_parsing import valid_timezone

    viewer = request.user.profile if request.user.is_authenticated else None
    tz_name = (viewer.timezone
               if viewer and valid_timezone(viewer.timezone) else None)
    return viewer, tz_name


def _compare_resolved(viewer, tz_name, profiles, **overrides):
    """The `resolved` dict every compare reader consumes, with a default for EVERY
    key -- _compare_grid_context reads 'viewer', the page reads 'denied_message',
    and so on. One builder so a new roster source (see _resolve_tournament_roster)
    can't forget a key and KeyError somewhere downstream."""
    resolved = {
        'viewer': viewer,
        'series': None,
        'tournament': None,
        'back_url': None,
        # Which back-button wording the page uses; None is "Back to Matches".
        'back_label': None,
        'title': _('Player Availability'),
        'can_view': True,
        'denied_message': None,
        'profiles': profiles,
        'tz_name': tz_name,
        # Only the editable roster page reports these: the slugs that survived
        # resolution (so the URL can be cleaned) and how many were dropped.
        'roster_slugs': None,
        'dropped_count': 0,
    }
    resolved.update(overrides)
    return resolved


def _profiles_from_slugs(slugs, base_qs):
    """(profiles, kept_slugs, dropped_count) for a comma-list of profile slugs,
    limited to `base_qs`.

    A slug outside base_qs -- or one that doesn't exist -- is simply dropped:
    nothing about it reaches the page. kept_slugs keeps the REQUEST order (minus
    the dropped and duplicates), which is what the editable page writes back into
    its URL."""
    wanted = []
    for slug in slugs:
        slug = slug.strip()
        if slug and slug not in wanted:
            wanted.append(slug)
    profiles = list(base_qs.filter(slug__in=wanted).distinct()) if wanted else []
    found = {p.slug for p in profiles}
    kept = [slug for slug in wanted if slug in found]
    return profiles, kept, len(wanted) - len(kept)


def _resolve_compare_roster(request):
    """Which profiles a compare-page request is about, and whether THIS
    viewer may see their hours -- the permission/roster resolution shared by
    the full-page render and the AJAX week-switch endpoint, so there is
    exactly one place that decides who may see whom (a week-switch must
    never be a way to bypass the same checks the full page already runs).

    Returns a dict; see the keys assigned below. Deliberately does NOT touch
    the week axis or resolve any hours -- callers layer that on themselves
    (see availability_compare / availability_compare_week_data), since the
    week axis differs in shape between a GET's `?week=` and nothing else
    compare currently accepts server-side.
    """
    # None for an anonymous visitor. Every permission test below treats that as
    # "not permitted" rather than short-circuiting, because the branches also
    # resolve the page title and roster that the link preview needs.
    viewer, tz_name = _compare_viewer_tz(request)
    series = None
    tournament = None
    back_url = None
    title = _('Player Availability')

    series_id = (request.GET.get('series') or '').strip()
    lfg_id = (request.GET.get('lfg') or '').strip()
    player_slugs = [s for s in (request.GET.get('players') or '').split(',') if s.strip()]

    # A refusal RENDERS rather than 403s, so someone following a link from Discord
    # is told who may open it instead of hitting a wall.
    #
    # What a refused viewer may see is split deliberately:
    #   * player NAMES resolve either way, so a link pasted into Discord unfurls
    #     with who is being compared. The cost is that anyone holding the URL can
    #     read the roster -- accepted, since an unfurler has no session and would
    #     otherwise preview every link as this very refusal.
    #   * AVAILABILITY HOURS never resolve when can_view is False. Callers must
    #     gate their OWN hour-fetching on can_view the same way -- this function
    #     only decides the permission, it does not fetch any hours itself.
    can_view = True
    denied_message = None
    profiles = None          # None = no branch has resolved a roster yet

    if lfg_id:
        from the_databot.models import LFGThread
        if not lfg_id.isdigit():
            raise Http404("No such game thread.")
        thread = get_object_or_404(
            LFGThread.objects.select_related('guild', 'series'), pk=lfg_id)
        # A series-linked thread is a tournament group thread: its roster lives in
        # the player group, NOT in thread.players. Hand it to the series branch so
        # the permission rules stay in one place.
        if thread.series_id:
            series_id = str(thread.series_id)
        else:
            title = thread.nickname or _('Game Thread')
            profiles = list(thread.players.all())
            if not (viewer and _can_view_lfg_availability(viewer, thread)):
                can_view = False
                denied_message = _(
                    "Only the players in this game and its moderators can see "
                    "this availability."
                )

    if series_id and profiles is None:
        from the_warroom.models import MatchSeries, MatchSeat
        # The id comes off the query string, so a non-numeric value must 404
        # rather than blowing up in the ORM with a ValueError.
        if not series_id.isdigit():
            raise Http404("No such match series.")
        series = get_object_or_404(
            MatchSeries.objects.select_related('round__stage__tournament', 'player_group'),
            pk=series_id,
        )
        tournament = series.round.stage.tournament

        # Seated in this series, or able to manage the tournament. Same test the
        # card's Discord-thread button uses. An anonymous visitor is neither.
        seated = viewer is not None and MatchSeat.objects.filter(
            series=series,
            stage_participant__tournament_player__profile=viewer,
        ).exists()
        if not (seated or (viewer and tournament.has_permission(viewer))):
            can_view = False
            denied_message = _(
                "Only the players in this match and its organizers can see "
                "this availability."
            )
        profiles = list(
            Profile.objects.filter(
                tournament_participations__stage_participations__matchseat__series=series
            ).distinct()
        )
        back_url = series.round.get_matches_url()
        title = (series.player_group.name if series.player_group_id
                 else _('Match')) or _('Match')
    elif profiles is None:
        # The general form. Restricted to players the viewer shares a tournament
        # with -- the same circle the series form allows, generalised. This is the
        # filter a future player picker will build its list from.
        #
        # Scoped to the VIEWER's tournaments, so it means nothing anonymously:
        # there is no circle to draw from, and no roster to name in the preview.
        if viewer is None:
            can_view = False
            denied_message = _("Log in to see this availability.")
            profiles = []
        else:
            from the_warroom.models import TournamentPlayer
            my_tournaments = TournamentPlayer.objects.filter(
                profile=viewer
            ).values_list('tournament_id', flat=True)
            profiles, _kept, _dropped = _profiles_from_slugs(
                player_slugs,
                Profile.objects.filter(
                    tournament_participations__tournament_id__in=my_tournaments),
            )

    return _compare_resolved(
        viewer, tz_name, profiles,
        series=series,
        tournament=tournament,
        back_url=back_url,
        title=title,
        can_view=can_view,
        denied_message=denied_message,
    )


def _week_anchored_and_dateless_hours(profile_ids, week_start, tz_name):
    """{profile_id: [utc hour-of-week ints]} for ONE real week (`week_start`),
    correctly distinguishing which precedence level each profile resolved at
    -- unlike schedules_for(profile_ids, week_start=week_start), which walks
    `(week) -> (General)` but returns one flat dict with no way to tell which
    level a profile landed on. That distinction matters here: a Day by Day
    week row's hours are already real UTC hours for THIS week, used as-is; a
    General row is stored against the fixed dateless reference Monday and must
    be reinterpreted via copy_from_general_utc_hours before it means anything
    for a REAL week, or it drifts by the DST offset between whenever it was
    saved and whichever real week is being viewed.
    """
    from .services.availability import copy_from_general_utc_hours

    profile_ids = list(profile_ids)
    if not profile_ids:
        return {}

    # Day by Day rows for THIS week: real hours, no conversion.
    resolved = dict(PlayerSchedule.objects.filter(
        profile_id__in=profile_ids, week_start=week_start,
    ).values_list('profile_id', 'available_hours'))

    # Everyone else: General Availability, converted onto this real week.
    remaining = [pid for pid in profile_ids if pid not in resolved]
    dateless = schedules_for(remaining)
    # Distinct patterns share the same conversion -- memoize so a roster of
    # many players on the same general pattern computes the DST math once.
    converted_cache = {}
    for pid, hours in dateless.items():
        cache_key = tuple(hours)
        if cache_key not in converted_cache:
            converted_cache[cache_key] = copy_from_general_utc_hours(hours, week_start, tz_name)
        resolved[pid] = converted_cache[cache_key]

    return resolved


def _compare_hours_by_profile(resolved, week_start, is_week_specific):
    """{profile_id: [utc_instant_token, ...]} (week-specific mode) or
    {profile_id: [local hour-of-week ints]} (General mode) for every profile
    in `resolved['profiles']`, gated on `resolved['can_view']` exactly like
    the page's own hours-fetching always has been (see
    _resolve_compare_roster's own note on this).

    Week-specific mode: for each of the three weeks in the edge-fill-in
    stitching window (week_start and its neighbors), resolve each profile's
    hours via _week_anchored_and_dateless_hours -- which is DST-correct at
    every precedence level, unlike a blind schedules_for(..., week_start)
    call (see that function's own docstring for the bug this fixes: naive
    UTC-hour reuse for the dateless General row).
    Then keep, per profile, only the tokens that actually appear in
    local_week_cell_shape's output -- the exact set of real instants the
    grid can display this week. utc_instant_token pairs each hour with its
    SOURCE week before comparing, since a bare 0-167 int is ambiguous once
    hours from more than one week are mixed (see that function's docstring
    for the real collision this avoids).

    General mode is unaffected by either DST fix -- it already draws the
    dateless reference-Monday row back in local time via utc_to_local_hours,
    which is internally consistent (no real week involved, so no drift).
    """
    from .services.availability import (utc_to_local_hours, local_week_cell_shape,
                                        utc_instant_token)

    can_view = resolved['can_view']
    profiles = resolved['profiles']
    tz_name = resolved['tz_name']
    profile_ids = [p.id for p in profiles]

    if not can_view:
        return {}

    if not is_week_specific:
        schedules = schedules_for(profile_ids)
        return {pid: utc_to_local_hours(hours, tz_name)
                for pid, hours in schedules.items()}

    prev_week = week_start - timedelta(weeks=1)
    next_week = week_start + timedelta(weeks=1)
    target_hours = _week_anchored_and_dateless_hours(profile_ids, week_start, tz_name)
    prev_hours = _week_anchored_and_dateless_hours(profile_ids, prev_week, tz_name)
    next_hours = _week_anchored_and_dateless_hours(profile_ids, next_week, tz_name)

    cell_shape = local_week_cell_shape(week_start, tz_name)
    displayable_tokens = {
        utc_instant_token(source_week, utc_how)
        for pairs in cell_shape.values()
        for source_week, utc_how in pairs
    }

    result = {}
    for pid in profile_ids:
        tokens = set()
        for source_week, hours in ((week_start, target_hours.get(pid, [])),
                                    (prev_week, prev_hours.get(pid, [])),
                                    (next_week, next_hours.get(pid, []))):
            for utc_how in hours:
                token = utc_instant_token(source_week, utc_how)
                if token in displayable_tokens:
                    tokens.add(token)
        result[pid] = sorted(tokens)
    return result


def _compare_player_sort_key(week_start):
    """Sort key for the compare page's player list: by TIMEZONE, west to east,
    then alphabetically.

    Grouping by zone puts people who share a clock together, which is what makes
    the list readable against a grid drawn on the viewer's own clock. Ordered by
    UTC offset (not zone name, which would scatter e.g. America/New_York and
    America/Los_Angeles by spelling), measured at the SHOWN week so a DST change
    reorders only across weeks it actually affects. Same-offset zones then group
    by name. A profile with no (or an unknown) timezone sorts last.

    Deliberately NOT by hours: those differ per week, so the list used to reshuffle
    on every week-switch now that applyState redraws it."""
    from datetime import datetime, time
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    when = datetime.combine(week_start or timezone.now().date(), time(12),
                            tzinfo=ZoneInfo('UTC'))
    offsets = {}

    def offset(name):
        if name not in offsets:
            try:
                offsets[name] = when.astimezone(ZoneInfo(name)).utcoffset()
            except (ZoneInfoNotFoundError, ValueError, KeyError):
                offsets[name] = None
        return offsets[name]

    def key(player):
        profile = player['profile']
        name = (profile.display_name or '').lower()
        tz = profile.timezone or ''
        off = offset(tz) if tz else None
        if off is None:
            return (1, timedelta(0), '', name)
        return (0, off, tz, name)

    return key


def _compare_time_label(dt, tz_name, fmt):
    """`dt` formatted on the compare page's clock -- the viewer's zone, the same
    one the grid is drawn in -- or UTC without one. tz_name is pre-validated
    (_compare_viewer_tz)."""
    from zoneinfo import ZoneInfo
    from django.utils.formats import date_format
    return date_format(timezone.localtime(dt, ZoneInfo(tz_name or 'UTC')), fmt)


# How long a scheduled game is drawn for on the compare grid. Matches store only
# a start time, so this is a deliberately generous estimate: the start hour plus
# the next three.
COMPARE_GAME_HOURS = 4


def _compare_game_tokens(scheduled_time):
    """The data-how tokens a game starting at `scheduled_time` covers: its start
    rounded to the NEAREST whole UTC hour (every grid cell is exactly one UTC
    hour, even for a :30 viewer), then COMPARE_GAME_HOURS hours from there.

    The same string utc_instant_token builds for that hour
    ('2026-01-05T04:00:00+00:00'), so the client looks each one up directly."""
    from datetime import timezone as dt_timezone
    start = (scheduled_time.astimezone(dt_timezone.utc) + timedelta(minutes=30)
             ).replace(minute=0, second=0, microsecond=0)
    return [(start + timedelta(hours=k)).isoformat() for k in range(COMPARE_GAME_HOURS)]


def _compare_scheduled_games(resolved, week_start, is_week_specific):
    """(player_games, this_game) for the overlay on the compare grid.

    player_games -- {str(profile_id): [{match_id, tokens, label, start_label}]}: the
        roster's scheduled matches in THIS tournament within the shown week,
        minus the series being compared (it is `this_game` instead).
    this_game -- [{match_id, tokens, label, start_label}]: the compared series's own
        scheduled matches in the week (a series can hold several). Only on the
        match compare page.

    start_label is the game's real, unrounded start on the page's clock.
    Empty for a refused viewer, a roster with no tournament (?players=, or an
    LFG thread with no series), or a non-week view.
    """
    from datetime import datetime, time as dt_time, timezone as dt_timezone
    from the_warroom.models import Match
    from the_databot.services.lfg_game import match_label

    tournament = resolved['tournament']
    series = resolved['series']
    if not (resolved['can_view'] and tournament and is_week_specific and week_start):
        return {}, []

    # The grid stitches in edge hours from the neighbouring weeks (see
    # local_week_cell_shape), and a game started before the week can run into
    # it -- so the window is generous; tokens not on the grid simply never match.
    week_midnight = datetime.combine(week_start, dt_time.min, tzinfo=dt_timezone.utc)
    lo = week_midnight - timedelta(days=1, hours=COMPARE_GAME_HOURS)
    hi = week_midnight + timedelta(days=8)

    def entry(match_id, scheduled_time, label):
        return {
            # Lets the client group one match's seated players into one line.
            'match_id': match_id,
            'tokens': _compare_game_tokens(scheduled_time),
            'label': label,
            'start_label': _compare_time_label(scheduled_time, resolved['tz_name'],
                                               'D g:i A'),
        }

    def label_for(group_name, match_name):
        # Mirrors lfg_game.match_label: the group's name, else the match's.
        return group_name or match_name or str(_('Match'))

    player_games = {}
    profile_ids = [p.id for p in resolved['profiles']]
    if profile_ids:
        seat_path = 'series__matchseat__stage_participant__tournament_player__profile_id'
        rows = (Match.objects
                .filter(Q(round__stage__tournament=tournament) | Q(round__tournament=tournament),
                        scheduled_time__gte=lo, scheduled_time__lt=hi,
                        **{f'{seat_path}__in': profile_ids})
                .values('id', 'scheduled_time', 'name', 'series__player_group__name',
                        pid=F(seat_path)))
        if series is not None:
            rows = rows.exclude(series=series)
        for row in rows:
            player_games.setdefault(str(row['pid']), []).append(entry(
                row['id'], row['scheduled_time'],
                label_for(row['series__player_group__name'], row['name'])))

    this_game = []
    if series is not None:
        for match in (series.matches.select_related('series__player_group')
                      .filter(scheduled_time__gte=lo, scheduled_time__lt=hi)
                      .order_by('scheduled_time')):
            this_game.append(entry(match.id, match.scheduled_time, match_label(match)))

    return player_games, this_game


def _compare_grid_context(resolved, week_start, is_week_specific, hours_by_profile):
    """The template-ready context shared by the full-page render and the
    AJAX week-switch endpoint -- `players`/`player_hours_json`/etc, plus the
    week-navigator state. One assembly path so the two responses can never
    disagree about what a given (roster, week) target looks like.
    """
    from .services.availability import (overlap_summary, reachable_buckets,
                                        DAY_LABELS, hour_labels, week_start_for)

    viewer = resolved['viewer']
    profiles = resolved['profiles']
    can_view = resolved['can_view']

    # When each player last saved ANY availability row (General or a Day by
    # Day week) -- and, by being present at all, that they have one. A profile
    # with any PlayerSchedule row (even one whose available_hours is []) counts
    # as having availability, so a week with nothing shown just means they
    # haven't filled in that particular week; only a profile with zero rows
    # anywhere is genuinely "none". One aggregate for the whole roster rather
    # than one query per player. Distinct from the page-level
    # `has_any_availability` key below (whether ANYONE has hours THIS week).
    from django.db.models import Max
    last_updated_by_id = dict(
        PlayerSchedule.objects.filter(profile_id__in=[p.id for p in profiles])
        .values('profile_id').annotate(last=Max('updated_at'))
        .values_list('profile_id', 'last')
    ) if can_view else {}

    players = []
    for profile in (profiles if can_view else []):
        local = hours_by_profile.get(profile.id, [])
        last_updated = last_updated_by_id.get(profile.id)
        players.append({
            'profile': profile,
            'hours': local,
            'hour_count': len(local),
            'has_schedule': profile.id in last_updated_by_id,
            # The name's tooltip, on the page's own clock (the grid's zone).
            'last_updated_label': (
                _('Last updated: %(when)s') % {
                    'when': _compare_time_label(last_updated, resolved['tz_name'],
                                                'M j, Y, g:i A')}
                if last_updated else _('Last updated: never')),
            'is_viewer': viewer is not None and profile.id == viewer.id,
        })
    players.sort(key=_compare_player_sort_key(week_start))

    with_hours = {p['profile'].id: p['hours'] for p in players if p['hours']}

    edit_url = None
    if any(p['is_viewer'] for p in players):
        # Carries the currently-viewed week along, so "My Availability" opens
        # straight to that week's own editable grid rather than always
        # landing on General -- compare has no General mode of its own
        # (is_week_specific is always True here), so week_start is always a
        # real week to hand off.
        edit_params = {}
        if week_start:
            edit_params['week'] = week_start.isoformat()
        edit_url = reverse('availability')
        if edit_params:
            edit_url = f'{edit_url}?{urlencode(edit_params)}'

    today = timezone.now().date()
    current_week = week_start_for(today)
    columns = _compare_grid_columns(week_start, is_week_specific)

    dropped_count = resolved['dropped_count']
    player_games, this_game = _compare_scheduled_games(
        resolved, week_start, is_week_specific)
    return {
        # Scheduled-game overlays (see _compare_scheduled_games).
        'player_games_json': player_games,
        'this_game_json': this_game,
        'players': players,
        'player_count': len(players),
        # Server-side so the heading and the AJAX refresh share one string; the
        # same msgids the template's blocktrans used, so translations carry over.
        'player_count_label': ngettext(
            '%(counter)s Player', '%(counter)s Players', len(players)
        ) % {'counter': len(players)},
        'roster_slugs': resolved['roster_slugs'],
        'dropped_count': dropped_count,
        'dropped_label': ngettext(
            "%(count)s player in this link isn't in this tournament and was left out.",
            "%(count)s players in this link aren't in this tournament and were left out.",
            dropped_count,
        ) % {'count': dropped_count} if dropped_count else None,
        'has_any_availability': bool(with_hours),
        'player_hours_json': {str(pid): hrs for pid, hrs in
                               ((p['profile'].id, p['hours']) for p in players)},
        'player_names_json': {
            str(p['profile'].id): p['profile'].display_name or '' for p in players
        },
        # overlap_summary/reachable_buckets are dead server-side output --
        # the template's own JS (render()/renderSummary()) computes the
        # equivalent client-side from player_hours_json and never reads
        # these context keys. They're also unsafe to call with week-specific
        # mode's `with_hours` here: those values are unambiguous real-instant
        # TOKEN strings (see services.availability.utc_instant_token), not
        # the plain hour-of-week ints overlap_summary's arithmetic requires.
        # Skipped entirely in week-specific mode rather than fed bad input.
        'summary': overlap_summary(with_hours) if not is_week_specific else
                   {'overlap_hours': [], 'total': 0, 'best_block': 0, 'days': 0},
        'legend_buckets': reachable_buckets(len(with_hours)),
        'edit_url': edit_url,
        'days': DAY_LABELS,
        'hours': _grid_hour_labels(resolved['tz_name'], week_start, is_week_specific),
        'columns': columns,
        'hour_rows': _compare_hour_rows(week_start, resolved['tz_name'], is_week_specific, columns),
        'is_week_specific': is_week_specific,
        'week_start': week_start,
        'current_week': current_week,
        'default_week': current_week,
        'prev_week': (week_start - timedelta(weeks=1)
                      if is_week_specific and week_start > current_week else None),
        'next_week': (week_start + timedelta(weeks=1)
                      if is_week_specific and week_start < current_week + timedelta(weeks=AVAILABILITY_WEEKS_FORWARD)
                      else None),
    }


def _compare_grid_columns(week_start, is_week_specific):
    """[{'day_label', 'header_label', 'header_sublabel', 'header_title',
    'iso_date'}, ...] for the compare partial's `columns` param -- shared by
    the full-page render and the AJAX endpoint so both build the header/date
    labels identically.

    `day_label` is the FULL weekday name (DAY_LABELS, e.g. "Monday") and
    still drives the per-cell data-label attribute (the hover tooltip and
    click-detail panel's text) exactly as before this was extended.
    `header_label`/`header_sublabel`/`header_title` are the single-user
    week-specific grid's own two-line dated header fields (see
    _week_grid_template_context) -- header_label is the ABBREVIATED weekday
    ("Mon", via date_format(d, 'D')), a DIFFERENT string from day_label used
    only for the compact header row, never for data-label.

    A week-specific column's date is simply `week_start + i days`: that IS
    the local calendar date each column represents by construction (slot
    i*24+h in local_week_cell_shape's output corresponds to exactly this
    date), so no further timezone conversion belongs here -- the conversion
    already happened when the hours themselves were re-projected onto this
    local frame.
    """
    from django.utils.formats import date_format
    from .services.availability import DAY_LABELS

    if not is_week_specific:
        return [{'day_label': day, 'header_label': day, 'header_sublabel': '',
                  'header_title': day, 'iso_date': None} for day in DAY_LABELS]

    columns = []
    for i in range(7):
        local_date = week_start + timedelta(days=i)
        columns.append({
            'day_label': DAY_LABELS[i],
            'header_label': date_format(local_date, 'D'),
            'header_sublabel': date_format(local_date, 'n/j/y'),
            'header_title': date_format(local_date, 'l, F j, Y'),
            'iso_date': local_date.isoformat(),
        })
    return columns


def _compare_hour_rows(week_start, tz_name, is_week_specific, columns):
    """[(hour, short_label, long_label, cells), ...] for the compare
    partial's cell grid -- mirrors _week_grid_template_context's hour_rows
    for the single-user grid (same reason: Django templates cannot index a
    list by a loop variable, so columns x hours is pre-assembled here, not
    nested template loops -- and for the same reason, `cells` is pre-zipped
    with `columns` here rather than passed as a separate parallel list the
    template would need to zip itself, which Django templates cannot do).

    `cells` has 7 entries (one per day column, in order), each a
    `(column, tokens)` pair -- `column` is the matching entry from
    `columns` (so the template never needs to index columns by the cell
    loop's own counter) and `tokens` is a list of 0, 1, or 2 `data-how`
    TOKEN strings for that (day, hour) position -- 0 -> disabled cell,
    1 -> ordinary cell, 2 -> DST fall-back split cell (see
    local_week_cell_shape). Each token is utc_instant_token's real-UTC-
    instant string, unambiguous across the three-week stitching window (see
    that function's docstring for why a bare hour-of-week int is not safe
    here).

    General mode (`is_week_specific` False) needs none of this -- returns
    None, since the dateless reference week has no real DST transitions and
    the partial's own General-mode columns carry no data-date/split concept.
    """
    from .services.availability import local_week_cell_shape, utc_instant_token

    if not is_week_specific:
        return None

    cell_shape = local_week_cell_shape(week_start, tz_name)
    hour_rows = []
    # Each local row holds the UTC hour starting at H:MM, so label it that way
    # ("9:30am" for a :30 viewer) -- the row -> token mapping is unchanged.
    for hour, short_label, long_label in _grid_hour_labels(tz_name, week_start, True):
        row_cells = []
        for day in range(7):
            local_slot = day * 24 + hour
            tokens = [utc_instant_token(source_week, utc_how)
                      for source_week, utc_how in cell_shape[local_slot]]
            row_cells.append((columns[day], tokens))
        hour_rows.append((hour, short_label, long_label, row_cells))
    return hour_rows


def _render_compare_grid_html(resolved, week_start, is_week_specific, hours_by_profile):
    """The compare grid partial's rendered HTML for one (roster, week)
    target -- reused by the AJAX endpoint so a week-switch can swap
    #compare-grid's container innerHTML wholesale. One rendering path (this
    template), not two -- mirrors _render_grid_html for the single-user grid.
    """
    from django.template.loader import render_to_string

    columns = _compare_grid_columns(week_start, is_week_specific)
    hour_rows = _compare_hour_rows(week_start, resolved['tz_name'], is_week_specific, columns)

    return render_to_string('partials/compare_grid.html', {
        'columns': columns,
        'hours': _grid_hour_labels(resolved['tz_name'], week_start, is_week_specific),
        'hour_rows': hour_rows,
    })


def _resolve_compare_week(request, today):
    """The week axis for the compare page: unlike the single-user page,
    compare has no General mode -- a specific real date is always more
    useful than the dateless "usual pattern" view when comparing several
    players. So `_parse_week_param`'s own General result (week_start=None)
    is only a STARTING point here, immediately defaulted to the current
    week rather than left as General; `?week=general` (an old/bookmarked
    link from before this changed) resolves the same way. Always returns
    (week_start, True).
    """
    from .services.availability import week_start_for

    week_start, _is_week_specific = _parse_week_param(request, today)
    return week_start or week_start_for(today), True


def _compare_state(request, resolved):
    """(week_start, is_week_specific, hours_by_profile, grid_ctx) for one
    resolved roster -- the week + hours + context chain both the full page and
    the AJAX endpoint run, for every roster source."""
    today = timezone.now().date()
    week_start, is_week_specific = _resolve_compare_week(request, today)
    hours_by_profile = _compare_hours_by_profile(resolved, week_start, is_week_specific)
    grid_ctx = _compare_grid_context(resolved, week_start, is_week_specific, hours_by_profile)
    return week_start, is_week_specific, hours_by_profile, grid_ctx


def _compare_meta_description(profiles):
    """Link-preview text. Built from `profiles` rather than `players` so it still
    names people on a refused page -- an unfurler has no session, so keying it on
    can_view would make every shared link preview as the refusal notice."""
    from the_keep.utils import clean_meta_description

    names = [p.name for p in profiles]
    if not names:
        return _('Compare when players are free to play.')
    if len(names) > 1:
        joined = '%s and %s' % (', '.join(names[:-1]), names[-1])
    else:
        joined = names[0]
    return clean_meta_description(
        _('Comparing the weekly availability of %(players)s.') % {'players': joined})


def _compare_page_context(resolved, grid_ctx, *, roster_editable=False,
                          week_data_url=None, search_url=None):
    """The full compare page's context, for any roster source.

    `roster_editable` turns on the tournament page's search / add / remove;
    the read-only page leaves it off. compare_config is what the page's script
    reads, so it never hardcodes a URL of its own."""
    week_start = grid_ctx['week_start']
    return {
        **grid_ctx,
        'series': resolved['series'],
        'tournament': resolved['tournament'],
        'back_url': resolved['back_url'],
        'back_label': resolved['back_label'],
        'title': resolved['title'],
        # False renders an explanation instead of the grid. The player lists above
        # are empty in that case, so nothing about them reaches the template.
        'can_view': resolved['can_view'],
        'denied_message': resolved['denied_message'],
        'meta_description': _compare_meta_description(resolved['profiles']),
        'timezone_name': resolved['tz_name'] or 'UTC',
        'roster_editable': roster_editable,
        'compare_config': {
            'weekDataUrl': week_data_url or reverse('availability-compare-week-data'),
            'searchUrl': search_url,
            'editable': roster_editable,
            'weekStart': week_start.isoformat() if week_start else None,
            'rosterSlugs': grid_ctx['roster_slugs'] or [],
            'droppedLabel': grid_ctx['dropped_label'],
        },
    }


def _compare_week_json(resolved, week_start, is_week_specific, hours_by_profile,
                       grid_ctx, *, roster_editable=False):
    """The AJAX payload that repaints the compare page for one (roster, week):
    the grid fragment, every player's hours, and the player list itself.

    The list is re-rendered from the same partial the page includes, so a
    week-switch or an add/remove redraws every place a player appears from ONE
    response -- the count heading and the per-row hour counts included."""
    from django.template.loader import render_to_string
    from django.utils.formats import date_format

    return JsonResponse({
        'ok': True,
        'is_week_specific': is_week_specific,
        'week_start': week_start.isoformat() if week_start else None,
        'week_label': _('Week of %(date)s') % {'date': date_format(week_start, 'M j, Y')},
        'prev_week': grid_ctx['prev_week'].isoformat() if grid_ctx['prev_week'] else None,
        'next_week': grid_ctx['next_week'].isoformat() if grid_ctx['next_week'] else None,
        'default_week': grid_ctx['default_week'].isoformat(),
        'grid_html': _render_compare_grid_html(
            resolved, week_start, is_week_specific, hours_by_profile),
        'player_list_html': render_to_string(
            'the_gatehouse/partials/compare_player_rows.html',
            {'players': grid_ctx['players'], 'roster_editable': roster_editable}),
        'player_count': grid_ctx['player_count'],
        'player_count_label': grid_ctx['player_count_label'],
        'roster_slugs': grid_ctx['roster_slugs'],
        'dropped_count': grid_ctx['dropped_count'],
        'dropped_label': grid_ctx['dropped_label'],
        'player_hours_json': grid_ctx['player_hours_json'],
        'player_names_json': grid_ctx['player_names_json'],
        'player_games_json': grid_ctx['player_games_json'],
        'this_game_json': grid_ctx['this_game_json'],
        'has_any_availability': grid_ctx['has_any_availability'],
        'edit_url': grid_ctx['edit_url'],
    })


def _compare_get_required(request):
    if request.method != 'GET':
        return JsonResponse({'ok': False, 'message': _('GET required'), 'tag': 'error'}, status=405)
    return None


def availability_compare(request):
    """Compare several players' weekly availability on one grid.

    Driven by a SET OF PROFILES rather than by a match, which is what makes it
    reusable: `?players=<slug>,<slug>` is the general form and `?series=<id>` is a
    convenience that resolves one match series' seats. A future "pick some
    players" page is this same view with a different way of filling ?players=.

    Keyed on the SERIES, not the match: seats hang off MatchSeries, and a series
    can hold several matches that all share one roster.

    Deliberately NOT @login_required: the link is handed out in Discord, so an
    anonymous visitor is shown who may open the page and a login button back to
    it, rather than being bounced through OAuth with no idea what they followed.

    Always shows one specific real UTC week (fixed 7-column Mon-Sun, drawn in
    the viewer's local time, with edge fill-in from the neighboring real
    weeks -- see local_week_cell_shape), defaulting to the CURRENT week when
    no `?week=` is given -- see _resolve_compare_week. Re-validated/clamped
    the same way the single-user page's week navigator is (_parse_week_param).
    """
    resolved = _resolve_compare_roster(request)
    *_state, grid_ctx = _compare_state(request, resolved)
    return render(request, 'the_gatehouse/availability_compare.html',
                  _compare_page_context(resolved, grid_ctx))


def availability_compare_week_data(request):
    """GET JSON: the read-only compare-grid state for one (roster, week)
    target, used by the week navigator's tabs/arrows to repaint the grid
    without a full page reload. Never writes.

    Deliberately NOT @login_required, unlike availability_week_data -- that
    view is gated because it edits the LOGGED-IN user's own schedule; this
    one only ever reads, and must match availability_compare's own gating
    (anonymous-accessible, permission decided per-roster by
    _resolve_compare_roster) so a week-switch can't be used to see anything
    the full page itself would refuse.
    """
    not_get = _compare_get_required(request)
    if not_get:
        return not_get
    resolved = _resolve_compare_roster(request)
    return _compare_week_json(resolved, *_compare_state(request, resolved))


@login_required
def generate_api_key(request):
    if request.method != 'POST':
        return redirect('user-settings')

    # generate_api_key() returns the raw key exactly once (only its hash is stored).
    raw_key = request.user.profile.generate_api_key()

    # AJAX: return the key inline so the page can show it without a reload or banner.
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({
            'api_key': raw_key,
            'created': request.user.profile.api_key_created.strftime('%Y-%m-%d'),
        })

    # Non-JS fallback: stash the key for a one-time display, then redirect (PRG).
    request.session['new_api_key'] = raw_key
    messages.success(request, _('A new API key has been generated. Copy it now — it will not be shown again.'))
    return redirect('user-settings')


# ── Personal box score tokens ────────────────────────────────────────────────
# A token for the Tabletop Simulator uploader that isn't tied to a Discord game
# thread. Everything about it happens on the site: the token is shown here, the
# upload stages onto a site-only LFGThread, and the record form finishes it. See
# the_databot.services.personal_boxscore.

# Unused, unexpired tokens one profile may hold at once, and how soon after the
# last one another may be generated.
BOXSCORE_TOKEN_LIVE_LIMIT = 3
BOXSCORE_TOKEN_COOLDOWN = timedelta(seconds=30)


@login_required
def boxscore_tokens(request):
    from the_databot.models import BoxScoreUploadToken
    from the_databot.services.personal_boxscore import personal_upload_rows

    hours = int(BoxScoreUploadToken.TOKEN_TTL.total_seconds() // 3600)
    return render(request, 'the_gatehouse/boxscore_tokens.html', {
        'rows': personal_upload_rows(request.user.profile),
        # Shown exactly once, right after generation: only the hash is stored.
        'new_token': request.session.pop('new_boxscore_token', None),
        'token_hours': hours,
    })


@login_required
@require_POST
def generate_boxscore_token(request):
    from the_databot.models import BoxScoreUploadToken

    profile = request.user.profile
    live = BoxScoreUploadToken.objects.filter(
        issued_by=profile, thread__personal=True,
        status=BoxScoreUploadToken.Status.ISSUED, expires_at__gt=timezone.now())
    latest = (BoxScoreUploadToken.objects
              .filter(issued_by=profile, thread__personal=True)
              .order_by('-created_at').values_list('created_at', flat=True).first())
    if latest and timezone.now() - latest < BOXSCORE_TOKEN_COOLDOWN:
        messages.warning(request, _('You just generated a token. Wait a few seconds before making another.'))
    elif live.count() >= BOXSCORE_TOKEN_LIVE_LIMIT:
        messages.warning(request, _('You already have %(n)s unused tokens. Use or revoke one before generating another.')
                         % {'n': BOXSCORE_TOKEN_LIVE_LIMIT})
    else:
        _token, raw = BoxScoreUploadToken.issue_personal(profile)
        request.session['new_boxscore_token'] = BoxScoreUploadToken.group(raw)
    return redirect('boxscore-tokens')


@login_required
@require_POST
def revoke_boxscore_token(request, pk):
    from the_databot.models import BoxScoreUploadToken

    # Conditional on ISSUED, so a revoke can't race an upload that already
    # claimed the token.
    revoked = BoxScoreUploadToken.objects.filter(
        pk=pk, issued_by=request.user.profile, thread__personal=True,
        status=BoxScoreUploadToken.Status.ISSUED,
    ).update(status=BoxScoreUploadToken.Status.CANCELLED)
    if revoked:
        messages.success(request, _('Token revoked.'))
    else:
        messages.warning(request, _("That token can't be revoked — it may already have been used."))
    return redirect('boxscore-tokens')


@login_required
@require_POST
def discard_boxscore_upload(request, pk):
    from the_databot.models import LFGThread

    # Only an unrecorded upload, and conditional in the query itself so a
    # discard can't race a recording. The token cascades with the thread.
    deleted, _by_model = LFGThread.objects.filter(
        pk=pk, host=request.user.profile, personal=True,
        status=LFGThread.Status.OPEN, game__isnull=True,
    ).delete()
    if deleted:
        messages.success(request, _('Upload discarded.'))
    else:
        messages.warning(request, _("That upload can't be discarded — it may already be recorded."))
    return redirect('boxscore-tokens')


# ── Steam account linking ────────────────────────────────────────────────────
# Attaches a verified SteamID64 to a Profile so Tabletop Simulator box scores can be
# matched to site profiles by id rather than by display name. Entered either from the
# settings page (logged in) or from the bot's /link steam (a signed token, possibly
# logged out) -- see the_gatehouse.services.steam_openid.

STEAM_LINK_SESSION_KEY = 'steam_link_profile_pk'


def _steam_return_urls():
    """(return_to, realm) for the OpenID handshake, from the ONE canonical host.

    Deliberately not build_absolute_uri(): that reads request.get_host(), and
    ALLOWED_HOSTS accepts both therootdatabase.com and www.therootdatabase.com. Steam
    pins the user's saved approval to the realm and requires return_to to sit under it,
    so a host-derived value would yield two different realms depending on which URL the
    visitor typed. settings.SITE_URL exists precisely for links that must not depend on
    the Host header, and the bot builds its /link steam URL from the same value.
    """
    site = (settings.SITE_URL or '').rstrip('/')
    return f"{site}{reverse('steam-link-callback')}", f"{site}/"


def steam_link_start(request):
    """Begin the Steam handshake for the profile this visitor may link.

    NOT @login_required, on purpose: the ?t= token path is what lets someone who ran
    /link steam in Discord -- and may have no site login at all -- complete the flow.
    """
    profile = None

    token = request.GET.get('t')
    if token:
        profile_pk = read_link_token(token)
        if profile_pk is None:
            messages.error(request, _('That Steam link has expired. Run /link steam again to get a new one.'))
            return redirect('databot-info')
        profile = Profile.objects.filter(pk=profile_pk).first()
        if profile is None:
            messages.error(request, _('That Steam link is no longer valid. Run /link steam again to get a new one.'))
            return redirect('databot-info')
    elif request.user.is_authenticated:
        profile = request.user.profile
    else:
        return redirect(settings.LOGIN_URL)

    # The session -- not a query parameter -- is what the callback trusts. Writing it
    # also gives an anonymous visitor a session cookie, which survives Steam's
    # top-level GET redirect back under SameSite=Lax.
    request.session[STEAM_LINK_SESSION_KEY] = profile.pk

    return_to, realm = _steam_return_urls()
    return redirect(build_redirect_url(return_to, realm))


def steam_link_callback(request):
    """Where Steam sends the user back. Verifies the claim, then stores the id."""
    profile_pk = request.session.pop(STEAM_LINK_SESSION_KEY, None)
    landing = 'user-settings' if request.user.is_authenticated else 'databot-info'

    if profile_pk is None:
        messages.error(request, _('That Steam link expired before it could be completed. Please try again.'))
        return redirect(landing)

    profile = Profile.objects.filter(pk=profile_pk).first()
    if profile is None:
        messages.error(request, _('Could not find the profile to link. Please try again.'))
        return redirect(landing)

    # Everything in request.GET is attacker-supplied until Steam confirms it.
    steam_id = verify_response(request.GET)
    if not steam_id:
        messages.error(request, _('Could not verify your Steam account. Please try again.'))
        return redirect(landing)

    # steam_id is unique: check before writing so a duplicate is a message rather than
    # an IntegrityError. Mirrors the discord_id conflict branch in signals.py.
    clash = Profile.objects.filter(steam_id=steam_id).exclude(pk=profile.pk).exists()
    if clash:
        logger.warning("Steam id already linked to another profile (attempted for profile %s)", profile.pk)
        messages.error(request, _('That Steam account is already linked to another profile.'))
        return redirect(landing)

    # Verifying settles this id, so retire every guess about it: the one on this
    # profile is now redundant, and one on ANY other profile is a wrong guess
    # that resolution would never reach again (verified outranks assumed). Left
    # behind it is invisible stale data that will mislead the next reader.
    with transaction.atomic():
        Profile.objects.filter(assumed_steam_id=steam_id).exclude(
            pk=profile.pk).update(assumed_steam_id=None)

        # update_fields is required, not an optimisation: a bare save() re-derives
        # display_name and runs the avatar-deletion branch in Profile.save().
        profile.steam_id = steam_id
        if profile.assumed_steam_id == steam_id:
            profile.assumed_steam_id = None
            profile.save(update_fields=['steam_id', 'assumed_steam_id'])
        else:
            profile.save(update_fields=['steam_id'])

    messages.success(request, _('Your Steam account is now linked!'))
    return redirect(landing)


@login_required
@require_POST
def steam_unlink(request):
    profile = request.user.profile
    if profile.steam_id:
        profile.steam_id = None
        profile.save(update_fields=['steam_id'])
        messages.success(request, _('Your Steam account has been unlinked.'))
    return redirect('user-settings')



# Decorators
def designer_required(view_func):
    @login_required  # Ensure the user is authenticated
    @wraps(view_func)  # Preserve the original function's metadata
    def wrapper(request, *args, **kwargs):
        profile = request.user.profile
        
        # Check if user is a designer
        if profile.designer:
            return view_func(request, *args, **kwargs)  # Proceed with the original view
        else:
            messages.error(request, "You do not have full permissions to view this page.")
            raise PermissionDenied() 
    return wrapper

def designer_onboard_required(view_func):
    @login_required  # Ensure the user is authenticated
    @wraps(view_func)  # Preserve the original function's metadata
    def wrapper(request, *args, **kwargs):
        profile = request.user.profile
        
        # Check if user is a designer and if they are onboarded
        if profile.designer:
            if not profile.designer_onboard:
                # Capture the current URL the user is visiting
                next_url = request.GET.get('next', request.path)
                
                # Redirect to onboarding page with `next` as a query parameter
                return redirect(f'{reverse("onboard-user", args=["designer"])}?next={next_url}')

            else:
                return view_func(request, *args, **kwargs)  # Proceed with the original view
        else:
            messages.error(request, "You do not have full permissions to view this page.")
            raise PermissionDenied() 
    return wrapper

def designer_required_class_based_view(view_class):
    """Decorator to apply to class-based views."""
    view_class.dispatch = method_decorator(designer_onboard_required)(view_class.dispatch)
    return view_class


def editor_required(view_func):
    @login_required  # Ensure the user is authenticated
    @wraps(view_func)  # Preserve the original function's metadata
    def wrapper(request, *args, **kwargs):
        profile = request.user.profile
        
        # Check if user is a editor
        if profile.editor:
            return view_func(request, *args, **kwargs)  # Proceed with the original view
        else:
            messages.error(request, "You do not have full permissions to view this page.")
            raise PermissionDenied() 
    return wrapper

def editor_onboard_required(view_func):
    @login_required  # Ensure the user is authenticated
    @wraps(view_func)  # Preserve the original function's metadata
    def wrapper(request, *args, **kwargs):
        profile = request.user.profile
        
        # Check if user is a editor and if they are onboarded
        if profile.editor:
            if not profile.editor_onboard:
                # Capture the current URL the user is visiting
                next_url = request.GET.get('next', request.path)
                
                # Redirect to onboarding page with `next` as a query parameter
                return redirect(f'{reverse("onboard-user", args=["editor"])}?next={next_url}')

            else:
                return view_func(request, *args, **kwargs)  # Proceed with the original view
        else:
            messages.error(request, "You do not have full permissions to view this page.")
            raise PermissionDenied() 
    return wrapper

def editor_required_class_based_view(view_class):
    """Decorator to apply to class-based views."""
    view_class.dispatch = method_decorator(editor_onboard_required)(view_class.dispatch)
    return view_class


def forge_onboard_required(view_func):
    @player_onboard_required
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        profile = request.user.profile
        if not profile.player:
            messages.error(request, "You do not have full permissions to view this page.")
            raise PermissionDenied()
        if not profile.forge_onboard:
            next_url = request.GET.get('next', request.path)
            return redirect(f'{reverse("onboard-user", args=["forge"])}?next={next_url}')
        return view_func(request, *args, **kwargs)
    return wrapper



def _not_a_player_redirect(request):
    """Where to send a logged-in user who isn't (yet) a player.

    Normally the Woodland Warriors info page. But if their Discord guild sync is still
    in flight (login couldn't finish it inline), the cached group may simply be stale —
    bouncing them there would be wrong. Hold them on the interstitial instead, which
    forwards to where they were headed once the sync lands.
    """
    if request.user.profile.guilds_refresh_in_progress:
        # get_full_path(), not path: keep any query string across the round trip.
        next_url = urlencode({'next': request.get_full_path()})
        return redirect(f'{reverse("finishing-signin")}?{next_url}')
    return redirect(reverse('woodland-warriors-info'))


def player_required(view_func):
    @login_required  # Ensure the user is authenticated
    @wraps(view_func)  # Preserve the original function's metadata
    def wrapper(request, *args, **kwargs):
        if request.user.profile.player:
            return view_func(request, *args, **kwargs)
        else:
            return _not_a_player_redirect(request)
    return wrapper

def player_onboard_required(view_func):
    @login_required  # Ensure the user is authenticated
    @wraps(view_func)  # Preserve the original function's metadata
    def wrapper(request, *args, **kwargs):
        if request.user.profile.player:
            if request.user.profile.player_onboard == False:
                # Capture the current URL the user is visiting
                next_url = request.GET.get('next', request.path)

                # Redirect to onboarding page with `next` as a query parameter
                return redirect(f'{reverse("onboard-user", args=["player"])}?next={next_url}')

            else:
                return view_func(request, *args, **kwargs)
        else:
            return _not_a_player_redirect(request)
    return wrapper


# ── Tournament availability compare (host / moderators) ─────────────────────
# The compare page with an EDITABLE roster: a tournament's host or moderators
# search its players and add or remove them. Same template, same JS, same
# helpers as availability_compare -- only the roster source differs. Defined
# down here because the decorators above must exist first.

def _get_managed_tournament(request, slug):
    """The tournament, or PermissionDenied unless the viewer may manage it --
    the host, a tournament moderator, or a site admin (has_permission). Django
    turns PermissionDenied into a 403 for the JSON and fragment endpoints too."""
    tournament = get_object_or_404(Tournament, slug=slug)
    if not tournament.has_permission(request.user.profile):
        raise PermissionDenied()
    return tournament


def _resolve_tournament_roster(request, tournament):
    """The editable page's roster: whichever `?players=` slugs are players in
    THIS tournament (any status). Anyone else is dropped, so nothing about them
    reaches the page; roster_slugs/dropped_count let the page clean its URL and
    say so."""
    viewer, tz_name = _compare_viewer_tz(request)
    slugs = (request.GET.get('players') or '').split(',')
    profiles, kept, dropped = _profiles_from_slugs(
        slugs,
        Profile.objects.filter(tournament_participations__tournament=tournament),
    )
    return _compare_resolved(
        viewer, tz_name, profiles,
        # The roster and the match overlay's tournament -- not a schedule axis.
        tournament=tournament,
        title=_('%(tournament)s Availability') % {'tournament': tournament.name},
        back_url=reverse('tournament-settings', kwargs={'slug': tournament.slug}),
        back_label='settings',
        roster_slugs=kept,
        dropped_count=dropped,
    )


@player_onboard_required
def tournament_availability(request, slug):
    """Compare availability for any players of a tournament, picked by its host or
    moderators with search / add / remove. The roster rides in `?players=` so a
    reload or a shared link restores it."""
    tournament = _get_managed_tournament(request, slug)
    resolved = _resolve_tournament_roster(request, tournament)
    *_state, grid_ctx = _compare_state(request, resolved)
    return render(request, 'the_gatehouse/availability_compare.html',
                  _compare_page_context(
                      resolved, grid_ctx, roster_editable=True,
                      week_data_url=reverse('tournament-availability-week-data',
                                            kwargs={'slug': slug}),
                      search_url=reverse('tournament-availability-search',
                                         kwargs={'slug': slug})))


@player_required
def tournament_availability_week_data(request, slug):
    """GET JSON for tournament_availability: the same payload as
    availability_compare_week_data, used for week-switches AND for every add or
    remove (the roster is just a different `?players=`)."""
    not_get = _compare_get_required(request)
    if not_get:
        return not_get
    tournament = _get_managed_tournament(request, slug)
    resolved = _resolve_tournament_roster(request, tournament)
    return _compare_week_json(resolved, *_compare_state(request, resolved),
                              roster_editable=True)


@player_required
def tournament_availability_search(request, slug):
    """HTML fragment: the tournament's players (any status) matching `?q=`, minus
    the ones already on the roster (`?exclude=slug,slug`). Only the top TWO: the
    search pane is short, and Enter adds the first, so typing narrows rather
    than scrolling. An empty query lists the first two alphabetically, so the box
    is useful before anyone types."""
    from the_warroom.views import _tournament_profile_search

    tournament = _get_managed_tournament(request, slug)
    query = (request.GET.get('q') or '').strip()
    exclude = [s.strip() for s in (request.GET.get('exclude') or '').split(',') if s.strip()]
    # Null slugs are excluded: the add button is keyed on the slug.
    players = _tournament_profile_search(
        tournament, query, Q(slug__in=exclude) | Q(slug__isnull=True),
    ).distinct().order_by('display_name')[:2]
    return render(request, 'the_gatehouse/partials/compare_player_search_results.html', {
        'players': players,
        'query': query,
    })


def player_required_class_based_view(view_class):
    """Decorator to apply to class-based views."""
    view_class.dispatch = method_decorator(player_onboard_required)(view_class.dispatch)
    return view_class

def tester_required(view_func):
    """A tester (agreement or not). A beta feature's views also go on the
    Beta Features page: add them to BETA_FEATURES (the_gatehouse/beta_features.py)."""
    @login_required  # Ensure the user is authenticated
    @wraps(view_func)  # Preserve the original function's metadata
    def wrapper(request, *args, **kwargs):
        if request.user.profile.player and request.user.profile.tester:
            return view_func(request, *args, **kwargs) 
        else:
            raise PermissionDenied()  # 403 Forbidden
    wrapper.beta_gated = True   # found by BetaRegistryTests
    return wrapper

def tester_required_class_based_view(view_class):
    """Decorator to apply to class-based views."""
    view_class.dispatch = method_decorator(tester_required)(view_class.dispatch)
    return view_class

def tester_onboard_required(view_func):
    """A tester who has accepted the beta tester agreement. A tester who
    hasn't is sent to it (and back here after); anyone else is refused.
    A beta feature's views also go on the Beta Features page: add them to
    BETA_FEATURES (the_gatehouse/beta_features.py)."""
    @player_onboard_required
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        profile = request.user.profile
        if not profile.tester:
            messages.error(request, "You do not have full permissions to view this page.")
            raise PermissionDenied()
        if not profile.tester_onboard:
            next_url = request.GET.get('next', request.path)
            return redirect(f'{reverse("onboard-user", args=["tester"])}?next={next_url}')
        return view_func(request, *args, **kwargs)
    wrapper.beta_gated = True   # found by BetaRegistryTests
    return wrapper

def tester_onboard_required_class_based_view(view_class):
    """Decorator to apply to class-based views."""
    view_class.dispatch = method_decorator(tester_onboard_required)(view_class.dispatch)
    return view_class



def admin_required(view_func):
    @login_required  # Ensure the user is authenticated
    @wraps(view_func)  # Preserve the original function's metadata
    def wrapper(request, *args, **kwargs):
        if request.user.profile.admin:
            return view_func(request, *args, **kwargs)  # Continue to the view
        else:
            messages.error(request, "You must be a site admin to view this page.")
            raise PermissionDenied()   # 403 Forbidden
    return wrapper

def admin_onboard_required(view_func):
    @login_required  # Ensure the user is authenticated
    @wraps(view_func)  # Preserve the original function's metadata
    def wrapper(request, *args, **kwargs):
        if request.user.profile.admin:
            if request.user.profile.admin_onboard == False:
                # Capture the current URL the user is visiting
                next_url = request.GET.get('next', request.path)
                
                # Redirect to onboarding page with `next` as a query parameter
                return redirect(f'{reverse("onboard-user", args=["admin"])}?next={next_url}')

                # return redirect('onboard-user', user_type = 'admin')
            
            else:
                return view_func(request, *args, **kwargs)  # Continue to the view
        else:
            messages.error(request, "You must be a site admin to view this page.")
            raise PermissionDenied()   # 403 Forbidden
    return wrapper

def admin_required_class_based_view(view_class):
    """Decorator to apply to class-based views."""
    view_class.dispatch = method_decorator(admin_onboard_required)(view_class.dispatch)
    return view_class


def can_moderate_guild(profile, guild):
    """Site admins OR members of guild.guild_moderators may manage a guild."""
    if profile.admin:
        return True
    return guild.guild_moderators.filter(pk=profile.pk).exists()


def _looks_like_snowflake(guild_id):
    """Whether `guild_id` has the shape of a Discord id (17-20 digits).

    Cheap junk filter: the guild id in a manage-page URL is whatever the user typed,
    and rejecting obvious non-ids here avoids a Discord round trip per bad guess."""
    return bool(guild_id) and guild_id.isdigit() and 17 <= len(guild_id) <= 20


def claim_guild_for_user(user, guild_id):
    """Create/refresh the DiscordGuild for `guild_id` and make `user` a moderator, when
    Discord confirms the bot is in the guild AND the user can manage it. Returns the
    guild, or None when either check fails or we can't tell.

    /help's "Manage this server" link is built from the interaction payload alone, so it
    points at the manage page for guilds we may never have recorded — the bot can be added
    without the /databot/added/ redirect completing, and sync_bot_guilds creates rows with
    no moderators. This re-runs that redirect's verification on demand so those users land
    on the page instead of a 404/403.

    Unlike databot_added, which records the guild before checking permission (the bot did
    just join, so the row should exist either way), this verifies BEFORE writing: its
    guild_id comes from a URL anyone can type."""
    if not _looks_like_snowflake(guild_id):
        return None
    # bot_in_guild returns None when it can't tell; treat uncertainty as "no" rather than
    # recording a guild we haven't confirmed. It also short-circuits the expensive member
    # fetch below for any guild the bot isn't in.
    if not bot_in_guild(guild_id):
        return None
    if not user_can_manage_guild(user, guild_id):
        return None

    guild_data = _get_guild(guild_id) or {}
    name = guild_data.get('name') or f"Guild {guild_id}"
    icon_hash = guild_data.get('icon') or ''
    description = guild_data.get('description') or ''

    guild, created = DiscordGuild.objects.get_or_create(
        guild_id=guild_id,
        defaults={
            'name': name,
            'actual_name': name,
            'icon_hash': icon_hash,
            'description': description,
            'bot_member': True,
        }
    )
    if not created:
        guild.actual_name = name
        guild.icon_hash = icon_hash
        guild.description = description
        guild.bot_member = True
        guild.save(update_fields=['actual_name', 'icon_hash', 'description', 'bot_member'])

    profile = user.profile
    profile.guilds.add(guild)
    guild.guild_moderators.add(profile)

    # Only for a guild we've just started tracking: an existing row already has its
    # command set registered, and re-pushing it on a permission check is a wasted write.
    if created:
        register_guild_commands(guild)

    return guild


def refresh_guild_commands(guild):
    """Re-register a guild's slash commands after an LFG-role change.

    Enqueued with no countdown so it lands promptly (an LFG role add/edit/delete can flip
    /lfg between its SINGLE and MULTI shapes, or change its tag choices). If the broker is
    unreachable, fall back to an inline PUT so the refresh is never silently dropped —
    apply_async raises when Redis is down, which would otherwise 500 the save.
    """
    try:
        register_guild_commands_task.apply_async((guild.id,))
        return True
    except OperationalError:
        logger.warning("Celery broker unavailable; registering guild %s commands inline",
                       guild.guild_id)
        return register_guild_commands(guild)





@player_required
def add_player(request):
    if request.method == 'POST' and request.htmx:
        form = PlayerCreateForm(request.POST)
        if form.is_valid():
            player = form.save(commit=False)  # Save the new player to the database
            if not player.display_name:
                player.display_name = player.discord
            player.save()
            response_data = {
                'id': player.id,
                'discord': str(player),  # Include the new player's details
                'message': f"Player '{player}' registered successfully!",
            }
            return JsonResponse(response_data)  # Return a success JSON response
        else:
            # If the form is invalid, include the form errors in the response
            errors = form.errors.as_json()  # Serialize the errors into JSON format
            return JsonResponse({'error': errors}, status=400)  # Return the errors in JSON

    return JsonResponse({'error': 'Invalid request'}, status=400)  # Return a 400 error for invalid requests



def _can_view_submissions(user, player):
    """Submitted/rejected posts are private: the owner and admins only."""
    # getattr, not user.profile: a User can exist without a Profile.
    profile = getattr(user, 'profile', None) if user.is_authenticated else None
    return profile is not None and (profile == player or profile.admin)


def _submissions_for(player):
    """A profile's Submissions tab: the submitted and rejected posts they
    submitted, or that someone else submitted naming them as the designer."""
    from the_keep.models import StatusChoices
    return Post.objects.filter(
        Q(submitted_by=player) | Q(designer=player),
        status__in=[StatusChoices.SUBMITTED, StatusChoices.REJECTED],
    ).distinct()


def player_page_view(request, slug=None):
    if slug:
        player = get_object_or_404(Profile, slug=slug.lower())
    else:
        # Viewing one's own page requires being logged in.
        if not request.user.is_authenticated:
            return redirect(f'{reverse("discord_login")}?next={request.get_full_path()}')
        player = request.user.profile
    games_played = player.games_played
    view_status = 4
    if request.user.is_authenticated:
        view_status = request.user.profile.view_status
    components = Post.objects.filter(
        Q(designer=player) | Q(co_designers=player)
    ).filter(status__lte=view_status).distinct()
    show_submissions = (
        _can_view_submissions(request.user, player)
        and _submissions_for(player).exists()
    )
    posts_count = components.count()
    # Feed-backed elo standings (systems with an api_url). Only these carry the
    # rank/tier/icon the badge needs; other ROOTELO systems are locally computed.
    rootelo_participants = (
        player.elo_participations
              .filter(elo_system__calculation_type=EloSystem.CalculationType.ROOTELO)
              .exclude(elo_system__api_url__isnull=True)
              .exclude(elo_system__api_url__exact='')
              .select_related('elo_system')
    )
    context = {
        'player': player,
        'is_supporting_member': Supporter.active_members().filter(profile=player).exists(),
        'bmc_url': bmc.BMC_PAGE_URL,
        'games_played': games_played,
        'posts_count': posts_count,
        'show_submissions': show_submissions,
        'rootelo_participants': rootelo_participants,
        }
    return render(request, 'the_gatehouse/profile_detail.html', context=context)


def dwd_profile_redirect(request, dwd):
    """Resolve a Direwolf Digital username to a profile and redirect to its
    canonical slug URL. Stored dwd values use the format ``username+1234``;
    the URL substitutes a dash for the ``+`` (``username-1234``) so the value
    is URL-safe. The username portion is always alphanumeric, so only the
    final dash is the separator to restore.
    """
    dwd_value, sep, suffix = dwd.rpartition('-')
    if sep:
        dwd_value = f'{dwd_value}+{suffix}'
    else:
        dwd_value = dwd
    # Prefer the canonical DWD value the Root League API reported, falling back
    # to the (standardized) dwd field for profiles that predate it.
    player = Profile.objects.filter(rdl_cannonical_dwd__iexact=dwd_value).first()
    if not player:
        player = get_object_or_404(Profile, dwd__iexact=dwd_value)
    return redirect(player.get_absolute_url())


def designer_component_view(request, slug):
    # Get the designer object using the slug from the URL path
    designer = get_object_or_404(Profile, slug=slug.lower())
    view_status = 4
    if request.user.is_authenticated:
        view_status = request.user.profile.view_status
    # Get the component from the query parameters
    component = request.GET.get('component')
    # Filter posts based on the designer and the component (if provided)
    components = Post.objects.filter(
        (Q(designer=designer) |
        Q(co_designers=designer)) &
        Q(status__lte=view_status)
    ).distinct()
    if component:
        components = components.filter(component__icontains=component)
    # print(f'Components: {components.count()}')
    # Get the total count of components (total posts matching the filter)
    total_count = components.count()
 
    # Pagination
    paginator = Paginator(components, settings.PAGE_SIZE)  # Show 10 posts per page
 
    # Get the current page number from the request (default to 1)
    page_number = request.GET.get('page')  # e.g., ?page=2
    page_obj = paginator.get_page(page_number)  # Get the page object for the current page

    # print(f'Page: {page_number}')
    context = {
        'posts': page_obj,
        'total_count': total_count,  # Pass the total count to the template
        'bookmark_page': False,
        'player': designer,
    }


    if request.htmx:
        return render(request, "the_gatehouse/partials/profile_post_list.html", context)  
    raise Http404("Object not found") 
    # return render(request, "the_gatehouse/partials/profile_post_list.html", context)  
    # return redirect('player-detail', slug=slug)





def artist_component_view(request, slug):
    # Get the artist object using the slug from the URL path
    artist = get_object_or_404(Profile, slug=slug.lower())

    # Get the component from the query parameters
    component = request.GET.get('component')  # e.g., /artist/john-doe/component/?component=some_component
    # Filter posts based on the artist and the component (if provided)
    if component:
        components = artist.artist_posts.filter(component__icontains=component)
    else:
        components = artist.artist_posts.all()
    # print(f'Components: {components.count()}')
    # Get the total count of components (total posts matching the filter)
    total_count = components.count()
 
    # Pagination
    paginator = Paginator(components, settings.PAGE_SIZE)  # Show 10 posts per page
 
    # Get the current page number from the request (default to 1)
    page_number = request.GET.get('page')  # e.g., ?page=2
    # print("Page", page_number)
    page_obj = paginator.get_page(page_number)  # Get the page object for the current page

    # print(f'Page: {page_number}')
    context = {
        'posts': page_obj,
        'total_count': total_count,  # Pass the total count to the template
        'artist_page': True,
        'player': artist,
    }


    if request.htmx:
        return render(request, "the_gatehouse/partials/profile_post_list.html", context)  
    raise Http404("Object not found")
    # return render(request, "the_gatehouse/partials/profile_post_list.html", context) 
    # return redirect('player-detail', slug=slug)



def submitted_component_view(request, slug):
    # Get the artist object using the slug from the URL path
    profile = get_object_or_404(Profile, slug=slug.lower())
    # 404 rather than 403, so the response doesn't reveal that private submissions exist.
    if not _can_view_submissions(request.user, profile):
        raise Http404("Object not found")

    # Get the component from the query parameters
    component = request.GET.get('component')  # e.g., /artist/john-doe/component/?component=some_component
    # Filter posts based on the artist and the component (if provided)
    components = _submissions_for(profile)
    if component:
        components = components.filter(component__icontains=component)
    # print(f'Components: {components.count()}')
    # Get the total count of components (total posts matching the filter)
    total_count = components.count()
 
    # Pagination
    paginator = Paginator(components, settings.PAGE_SIZE)  # Show 10 posts per page
 
    # Get the current page number from the request (default to 1)
    page_number = request.GET.get('page')  # e.g., ?page=2
    # print("Page", page_number)
    page_obj = paginator.get_page(page_number)  # Get the page object for the current page

    # print(f'Page: {page_number}')
    context = {
        'posts': page_obj,
        'total_count': total_count,  # Pass the total count to the template
        'submitted_page': True,
        'player': profile,
    }


    if request.htmx:
        return render(request, "the_gatehouse/partials/profile_post_list.html", context)  
    raise Http404("Object not found")
    # return render(request, "the_gatehouse/partials/profile_post_list.html", context) 
    # return redirect('player-detail', slug=slug)


@login_required
def user_bookmarks(request):
    player = request.user.profile
    context = {
        'player': player,
        }
    return render(request, 'the_gatehouse/user_bookmarks.html', context=context)


@login_required
def post_bookmarks(request, slug):
    Post = apps.get_model('the_keep', 'Post')
    components = Post.objects.filter(postbookmark__player=request.user.profile)
    
    # print(f'Components: {components.count()}')
    # Get the total count of components (total posts matching the filter)
    total_count = components.count()
 
    # Pagination
    paginator = Paginator(components, settings.PAGE_SIZE)  # Show 10 posts per page
 
    # Get the current page number from the request (default to 1)
    page_number = request.GET.get('page')  # e.g., ?page=2
    page_obj = paginator.get_page(page_number)  # Get the page object for the current page
    # print(f'Page: {page_number}')
    context = {
        'posts': page_obj,
        'total_count': total_count,  # Pass the total count to the template
        'bookmark_page': True,
        'player': request.user.profile,
    }
    if request.htmx:
        return render(request, "the_gatehouse/partials/profile_post_list.html", context)   
    raise Http404("Object not found")
    # return render(request, "the_gatehouse/partials/profile_post_list.html", context)
    # return redirect('player-detail', slug=slug)

@login_required
def game_bookmarks(request, slug):
    
    Game = apps.get_model('the_warroom', 'Game')
    games = Game.objects.filter(gamebookmark__player=request.user.profile)
    
    # print(f'games: {games.count()}')
    # Get the total count of games (total posts matching the filter)
    total_count = games.count()
 
    # Pagination
    paginator = Paginator(games, settings.PAGE_SIZE)  # Show 10 posts per page
 
    # Get the current page number from the request (default to 1)
    page_number = request.GET.get('page')  # e.g., ?page=2
    page_obj = paginator.get_page(page_number)  # Get the page object for the current page
    # print(f'Page: {page_number}')
    context = {
        'games': page_obj,
        'total_count': total_count,  # Pass the total count to the template
        'page_obj': page_obj,
        'player': request.user.profile,
        'bookmark_page': True
    }
    if request.htmx:
        return render(request, 'the_gatehouse/partials/profile_game_list.html', context=context)
    raise Http404("Object not found")




@login_required
def onboard_user(request, user_type=None):
    """
    This view handles the onboarding process for players, designers and admins.
    It updates the onboard fields depending on the user_type passed.
    """
    
    profile = request.user.profile
    if request.method == 'POST':
        
        # Check the user_type and update the corresponding onboarding field
        if user_type == 'player' and not profile.player_onboard:
            if profile.player:
                profile.player_onboard = True
                profile.save()
                messages.info(request, "Welcome!")
            else:
                messages.warning(request, f"You do not have access to the {user_type} role")
        elif user_type == 'editor' and not profile.editor_onboard:
            if profile.editor:
                profile.editor_onboard = True
                profile.save()
                messages.info(request, "Thank you!")
            else:
                messages.warning(request, f"You do not have access to the {user_type} role")
        elif user_type == 'designer' and not profile.designer_onboard:
            if profile.designer:
                profile.designer_onboard = True
                profile.editor_onboard = True
                profile.save()
                messages.info(request, "Welcome, go make some cool stuff!")
            else:
                messages.warning(request, f"You do not have access to the {user_type} role")
        elif user_type == 'admin' and not profile.admin_onboard:
            if profile.admin:
                profile.admin_onboard = True
                profile.save()
                messages.info(request, "Thank you for helping out!")
            else:
                messages.warning(request, f"You do not have access to the {user_type} role")
        elif user_type == 'forge' and not profile.forge_onboard:
            if profile.player:
                profile.forge_onboard = True
                profile.save()
                messages.info(request, "Welcome to the Forge!")
            else:
                messages.warning(request, f"You do not have access to the {user_type} role")
        elif user_type == 'tester' and not profile.tester_onboard:
            if profile.tester:
                profile.tester_onboard = True
                profile.save()
                messages.info(request, "Thanks for helping test, happy bug hunting!")
            else:
                messages.warning(request, f"You do not have access to the {user_type} role")
        else:
            # Handle cases where the user is already onboarded
            messages.info(request, f"You already have access to the {user_type} role")
            
        # Redirect to a relevant page after onboarding
        next_url = request.POST.get('next', 'archive-home')  # Fallback to a default URL if no `next`
        if next_url:
            return redirect(next_url)
        else:
            return redirect('site-home')

    context = {
        'user_type': user_type,
        'active_user': profile,
    }

    # Load onboard page with relevant onboard data
    return render(request, 'the_gatehouse/onboard_user.html', context)


@login_required
def onboard_decline(request, user_type=None):
    """
    This view handles the onboarding process for players, testers, designers and admins.
    It updates the onboard fields depending on the user_type passed.
    """
    decline_choices = {
    "admin": "D",
    "designer": "P",
    "editor": "P",
    "player": "P",
    }
    # print(user_type)
    # print(decline_choices[user_type])
    decline_type = decline_choices.get(user_type)
    # If a user refuses to accept website policies they will demote themselves
    if request.method == 'POST':
        profile = request.user.profile
        # Refused admin become designers. Refused designers become players. Refused players become banned (deactivated)
        # print(decline_type)
        if decline_type:
            profile.group = decline_type

        match user_type:
            case "admin":
                profile.admin_onboard = False
                messages.error(request, "Contact an Administrator if you change your mind")
            case "designer":
                profile.designer_onboard = False
                messages.error(request, "Contact an Administrator if you would like to post")
            case "editor":
                profile.editor_onboard = False
                messages.error(request, "Contact an Administrator if you would like to edit your posts")
            case "player":
                profile.player_onboard = False
                messages.warning(request, "Once you accept you will be able to record games")
            case "forge":
                profile.forge_onboard = False
                messages.warning(request, "You can revisit the Forge agreement at any time")
            case "tester":
                # (Still a tester: asked again at the next tester page.)
                profile.tester_onboard = False
                messages.warning(request, "You can revisit the tester agreement at any time")
            case _:
                profile.player_onboard = False
                messages.error(request, "An error occured")
        profile.save()

        # Redirect to homepage
        return redirect('archive-home') 
    
    # Load onboard page with relevant onboard data
    return render(request, 'the_gatehouse/onboard_user.html')



def player_stats(request, slug):
    tournament_slug = request.GET.get('tournament_slug')
    round_slug = request.GET.get('round_slug')
    player = get_object_or_404(Profile, slug=slug)
    tournament = None
    tournament_round = None
    if tournament_slug:
        tournament = get_object_or_404(Tournament, slug=tournament_slug)
        if round_slug:
            tournament_round = get_object_or_404(Round, tournament=tournament, slug=round_slug)

    if tournament_round:
        efforts = Effort.objects.filter(
            effort_counts_for_round_q(tournament_round),
            player=player, game__final=True
        ).distinct()
    elif tournament:
        efforts = Effort.objects.filter(
            effort_counts_for_tournament_q(tournament),
            player=player, game__final=True
        ).distinct()
    else:
        efforts = Effort.objects.filter(player=player, game__test_match=False, game__final=True)

    game_threshold = 2



    win_games = 0
    all_games = efforts.count()
    coalition_games = 0
    for effort in efforts:
        if effort.win:
            if effort.coalition_with:
                coalition_games += 1
            else:
                win_games += 1
    
    win_points = win_games + (coalition_games * .5)
    win_rate = win_points / all_games if all_games > 0 else 0

    top_factions = Faction.leaderboard(effort_qs=efforts, game_threshold=game_threshold)
    most_factions = Faction.leaderboard(top_quantity=True, effort_qs=efforts, game_threshold=1)

    context = {
        'player': player,
        'selected_tournament': tournament,
        'tournament_round': tournament_round,
        'top_factions': top_factions,
        'most_factions': most_factions,
        'all_games': all_games,
        'win_points': win_points,
        'win_rate': win_rate,
    }
    if request.htmx:
        return render(request, 'the_warroom/partials/player_stats.html', context)

    return render(request, 'the_warroom/player_tournament_stats.html', context)


@player_required_class_based_view
class ProfileListView(ListView):
    model = Profile
    template_name = 'the_gatehouse/profiles_list.html'
    context_object_name = 'objects'

        
    # Filter the queryset if there is a search query
    def get_queryset(self):
        queryset = super().get_queryset()

        # Get the search query from the GET parameters
        search_query = self.request.GET.get('search', '')
        
        # If a search query is provided, filter the queryset based on title, category, and shared_by
        if search_query:
            queryset = queryset.filter(
                Q(display_name__icontains=search_query) |
                Q(discord__icontains=search_query) |
                Q(dwd__icontains=search_query)
            )
        queryset = queryset.prefetch_related('efforts')
        queryset = queryset.annotate(
            active_posts_count=Count('posts', filter=Q(posts__status__lte=4), distinct=True),
            complete_games_count=Count('efforts', filter=Q(efforts__game__final=True), distinct=True)
        )
        queryset = queryset.order_by('display_name')
        return queryset


    def get_context_data(self, **kwargs):
        # Add current user to the context data
        context = super().get_context_data(**kwargs)
        context['player_form'] = PlayerCreateForm()

        return context
    
    def render_to_response(self, context, **response_kwargs):
        # Check if it's an HTMX request
        if self.request.headers.get('HX-Request') == 'true':
            # Only return the part of the template that HTMX will update
            return render(self.request, 'the_gatehouse/partials/profiles_list_table.html', context)

        return super().render_to_response(context, **response_kwargs)


@admin_onboard_required
def manage_user(request, slug):
    user_to_edit = get_object_or_404(Profile, slug=slug.lower())

    # If form is submitted (POST request)
    if request.method == 'POST':
        # Pass request.POST as the first argument and user_to_edit as a keyword argument
        form = UserManageForm(request.POST, user_to_edit=user_to_edit, current_user=request.user.profile)

        # If the form is valid, save the new user_to_edit status
        if form.is_valid():
            update_user = False
            update_message = "No changes were made"
            # Handle updating the group status
            if form.cleaned_data.get('group'):
                user_to_edit.group = form.cleaned_data['group']
                update_user = True
                update_message  = f'{user_to_edit.name} has been updated.'
                match user_to_edit.group:
                    case 'D':
                        user_to_edit.admin_onboard = False
                    case 'E':
                        user_to_edit.admin_onboard = False
                        user_to_edit.designer_onboard = False
                    case 'P':
                        user_to_edit.admin_onboard = False
                        user_to_edit.designer_onboard = False
                        user_to_edit.editor_onboard = False
                    case 'B':
                        user_to_edit.admin_onboard = False
                        user_to_edit.designer_onboard = False
                        user_to_edit.editor_onboard = False
                        user_to_edit.player_onboard = False
            
            if form.cleaned_data.get('dwd'):
                user_to_edit.dwd = form.cleaned_data['dwd']
                update_user = True
                update_message  = f'{user_to_edit.name} has been updated.'

            # Handle updating the nominate_admin status
            if form.cleaned_data.get('nominate_admin'):
                # Logic for nominating admin
                if user_to_edit.admin_nominated and user_to_edit.admin_nominated != request.user.profile:
                    user_to_edit.group = "A"
                    user_to_edit.admin_dismiss = None
                    update_message = f'{user_to_edit.name} has been promoted to Moderator.'
                else:
                    user_to_edit.admin_nominated = request.user.profile
                    update_message = f'{user_to_edit.name} has been recommended as Moderator.'
                update_user = True

            # Handle updating the dismiss_admin status
            if form.cleaned_data.get('dismiss_admin'):
                # Logic for dismissing admin
                if user_to_edit.admin_dismiss and user_to_edit.admin_dismiss != request.user.profile:
                    user_to_edit.group = "D"
                    user_to_edit.admin_nominated = None
                    user_to_edit.admin_onboard = False
                    update_message = f'{user_to_edit.name} has been removed from the Moderator group.'
                else:
                    user_to_edit.admin_dismiss = request.user.profile
                    update_message = f'You have voted to remove {user_to_edit.name} from the Moderator group.'
                update_user = True



            # Save the user if any change was made
            if update_user:
                user_to_edit.save()
                send_discord_message_task.delay(f'{user_to_edit.discord} ({user_to_edit.group}) updated by {request.user.profile.discord}', category='user_updates')

            # Redirect with a success message
            messages.success(request, update_message)
            # Redirect after the form is successfully saved
            return redirect(user_to_edit.get_absolute_url())
        else:
            # Handle form validation errors (optional)
            messages.error(request, 'There were errors in the form submission.')



    # If GET request, render the form with the current user's status pre-filled
    else:
        # Pre-populate the form with the current status of the user
        form = UserManageForm(initial={'group': user_to_edit.group}, user_to_edit=user_to_edit, current_user=request.user.profile)

    context = {
        'user_to_edit': user_to_edit,
        'form': form,
    }
    return render(request, 'the_gatehouse/manage_user.html', context)


def get_feedback_context(request, message_category, feedback_subject=None):
    # Title Mapping for message categories
    title_mapping = {
        'general': 'General Feedback',
        'bug': 'Bug Report',
        'feature': 'Feature Request',
        'usability': 'Usability Feedback',
        'outdated': 'Outdated Information',
        'incorrect': 'Incorrect Information',
        'translation': 'Existing Translation Missing',
        'offensive': 'Offensive Image/Language',
        'spam': 'Spam',
        'faction': 'Faction Request',
        'map': 'Map Request',
        'deck': 'Deck Request',
        'other': 'Other',
        'weird-root': 'Weird Root',
        'french-root': 'French Root',
        'forge-feature': 'Forge Feature Request',
        'forge-bug': 'Forge Layout Bug'
    }

    response_mapping = {
        "feedback": _('Thank you for your feedback!'),
        "request": _('Your request has been received'),
        "report": _('Your report has been received'),
        "weird-root": _('Your request has been received, you should receive a Discord DM once an admin sees your request.'),
        "french-root": _('Your request has been received'),
        "bug": _('Thank you for your report'),
        "forge-feedback": _('Thank you for your feedback!'),
    }

    # Page Title Logic
    if message_category == 'report':
        page_title = _('Report {subject}').format(subject=feedback_subject)
    elif message_category == 'weird-root':
        page_title = _('Request Invite to Weird Root')
    elif message_category == 'french-root':
        page_title = _('Request Invite to French Root')
    elif message_category == 'bug':
        page_title = _('Bug Report')
    elif message_category == 'request':
        page_title = _('Request a New Post')
    elif message_category == 'forge-feedback':
        page_title = _('Forge Feedback')
    elif message_category:
        page_title = _('Send {category}').format(category=message_category.title())
    else:
        page_title = _('Send Feedback')


    # Authentication Check
    if not request.user.is_authenticated and (message_category == 'request' or message_category == 'weird-root' or message_category == 'french-root'):
        messages.error(request, "You must be logged in to view this page.")
        raise PermissionDenied()

    # Author determination logic
    if not request.user.is_authenticated:
        author = None
    else:
        author = request.user.profile.discord

    # Form processing
    if request.method == 'POST':
        form = MessageForm(request.POST, author=author, message_category=message_category)
        if form.is_valid():
            title = form.cleaned_data['title']
            message_title = title_mapping.get(title, "General")

            message = form.cleaned_data['message']
            fields = []
            if not request.user.is_authenticated:
                from_user = form.cleaned_data['author']
                if not from_user:
                    from_user = "Anonymous User"
            else:
                from_user = f'[{request.user}]({build_absolute_uri(request, request.user.profile.get_absolute_url())}) ({request.user.profile.group})'

            fields.append({'name': 'From', 'value': from_user})

            # Add subject if provided
            if feedback_subject:
                fields.append({'name': 'Subject', 'value': feedback_subject})

            # Send Discord message
            send_rich_discord_message_task.delay(message, author_name=author, category=message_category, title=message_title, fields=fields)

            # Set success response message
            response_message = response_mapping.get(message_category, 'Your message has been sent!')
            messages.success(request, response_message)
            # return redirect('archive-home')
    else:
        form = MessageForm(author=author, message_category=message_category)

    return {
        'form': form,
        'title': page_title
    }


def discord_feedback(request):

    message_category = request.GET.get('category', 'feedback')  # Default to 'feedback' if not provided
    feedback_subject = request.GET.get('feedback_subject', None)  # Default to None if not provided

    if message_category == 'report':
        page_title = f'Report {feedback_subject}'
    elif message_category == 'weird-root':
        page_title = f'Request Invite to Weird Root'
    elif message_category == 'french-root':
        page_title = f'Request Invite to French Root'
    elif message_category:
        page_title = f"Send {message_category.title()}"
    else:
        page_title = "Send Feedback"

    if not request.user.is_authenticated and (message_category == 'request' or message_category == 'weird-root' or message_category == 'french-root'):
        messages.error(request, "You must be logged in to view this page.")
        raise PermissionDenied() 

    response_mapping = {
        "feedback": _('Thank you for your feedback!'),
        "request": _('Your request has been received'),
        "report": _('Your report has been received'),
        "weird-root": _('Your request has been received, you should receive a Discord DM once an admin sees your request.'),
        "french-root": _('Your request has been received, you should receive a Discord DM once an admin sees your request.'),
    }
    title_mapping = {
        'general': 'General Feedback',
        'bug': 'Bug Report',
        'feature': 'Feature Request',
        'usability': 'Usability Feedback',
        'outdated': 'Outdated Information',
        'incorrect': 'Incorrect Information',
        'translation': 'Existing Translation Missing',
        'offensive': 'Offensive Image/Language',
        'spam': 'Spam',
        'faction': 'Faction Request',
        'map': 'Map Request',
        'deck': 'Deck Request',
        'other': 'Other',
        'weird-root': 'Weird Root',
        'french-root': 'French Root'
    }

    if not request.user.is_authenticated:
        author = None
    else:
        author = request.user.profile.discord

    # form_class = form_mapping.get(message_category, FeedbackForm)

    if request.method == 'POST':
        form = MessageForm(request.POST, author=author, message_category=message_category)
        if form.is_valid():
            # Get form data
            title = form.cleaned_data['title']
            message_title = title_mapping.get(title, "General")
            
            message = form.cleaned_data['message']
            fields = []
            author = None
            if not request.user.is_authenticated:
                # author = form.cleaned_data['author']
                from_user = form.cleaned_data['author']
                if not from_user:
                    from_user = "Anonymous User"
            else:
                # author = request.user.profile.discord
                from_user = f'[{request.user}]({build_absolute_uri(request, request.user.profile.get_absolute_url())}) ({request.user.profile.group})'

            fields.append({
                    'name': 'From',
                    'value': from_user
                })
            # Add in subject
            if feedback_subject:
                fields.append({
                    'name': 'Subject', 
                    'value': feedback_subject
                    })
                
            # Call the function to send the message to Discord
            send_rich_discord_message_task.delay(message, author_name=author, category=message_category, title=message_title, fields=fields)
            # Redirect and return a success message
            response_message = response_mapping.get(message_category, 'Your message has been sent!')
            messages.success(request, response_message)
            return redirect('archive-home')
    else:
        form = MessageForm(author=author, message_category=message_category)


    context = {
        'form': form,
        'title': page_title
    }

    return render(request, 'the_gatehouse/discord_feedback.html', context)



def general_feedback(request):
    message_category = 'feedback'
    feedback_subject = None

    context = get_feedback_context(request, message_category=message_category, feedback_subject=feedback_subject)

    # If form is valid (i.e., handled in the utility function)
    if request.method == 'POST' and context.get('form').is_valid():
        return redirect('archive-home')

    return render(request, 'the_gatehouse/discord_feedback.html', context)

def post_feedback(request, slug):

    post = get_object_or_404(Post, slug=slug)

    language_code = get_language()
    language = Language.objects.filter(code=language_code).first()
    object_translation = post.translations.filter(language=language).first()
    object_title = object_translation.translated_title if object_translation and object_translation.translated_title else post.title


    message_category = 'report'
    feedback_subject = f'{post.get_component_display()}: {object_title}'

    context = get_feedback_context(request, message_category=message_category, feedback_subject=feedback_subject)

    # If form is valid (i.e., handled in the utility function)
    if request.method == 'POST' and context.get('form').is_valid():
        return redirect(post.get_absolute_url())

    return render(request, 'the_gatehouse/discord_feedback.html', context)

@login_required
def post_request(request):

    if request.user.profile.player:
        return redirect('new-components')

    message_category = 'request'

    context = get_feedback_context(request, message_category=message_category)

    # If form is valid (i.e., handled in the utility function)
    if request.method == 'POST' and context.get('form').is_valid():
        return redirect('archive-home')

    return render(request, 'the_gatehouse/discord_feedback.html', context)


@player_onboard_required
def player_feedback(request, slug):

    player = get_object_or_404(Profile, slug=slug.lower())

    message_category = 'report'
    feedback_subject = f'User: {player.discord}'

    context = get_feedback_context(request, message_category=message_category, feedback_subject=feedback_subject)

    # If form is valid (i.e., handled in the utility function)
    if request.method == 'POST' and context.get('form').is_valid():
        return redirect(player.get_absolute_url())

    return render(request, 'the_gatehouse/discord_feedback.html', context)

def game_feedback(request, id):

    game = get_object_or_404(Game, id=id)

    message_category = 'report'
    feedback_subject = f'Game: {id}'

    context = get_feedback_context(request, message_category=message_category, feedback_subject=feedback_subject)

    # If form is valid (i.e., handled in the utility function)
    if request.method == 'POST' and context.get('form').is_valid():
        return redirect(game.get_absolute_url())

    return render(request, 'the_gatehouse/discord_feedback.html', context)



def law_feedback(request, slug, language_code):

    language = Language.objects.filter(code=language_code).first()
    law_group = get_object_or_404(LawGroup, slug=slug)
    prime_law = law_group.get_prime_law(language=language)

    message_category = 'report'
    feedback_subject = f'Law: {law_group} ({language_code})'

    context = get_feedback_context(request, message_category=message_category, feedback_subject=feedback_subject)

    # If form is valid (i.e., handled in the utility function)
    if request.method == 'POST' and context.get('form').is_valid():
        return redirect(prime_law.get_absolute_url())

    return render(request, 'the_gatehouse/discord_feedback.html', context)

def faq_feedback(request, slug=None):

    if slug:
        post = get_object_or_404(Post, slug=slug)
    else:
        post = None

    message_category = 'report'
    if post:
        feedback_subject = f'{post.title}: FAQ'
    else:
        feedback_subject = 'FAQ Feedback'

    context = get_feedback_context(request, message_category=message_category, feedback_subject=feedback_subject)

    # If form is valid (i.e., handled in the utility function)
    
    if request.method == 'POST' and context.get('form').is_valid():
        if post:
            return redirect(post.get_absolute_url())
        else:
            return redirect('faq-home')

    return render(request, 'the_gatehouse/discord_feedback.html', context)


def bug_report(request):

    feedback_subject = "Bug Report"
    message_category = 'bug'

    context = get_feedback_context(request, message_category=message_category, feedback_subject=feedback_subject)

    # If form is valid (i.e., handled in the utility function)
    if request.method == 'POST' and context.get('form').is_valid():
        return redirect('site-home')

    return render(request, 'the_gatehouse/discord_feedback.html', context)


def forge_feedback(request):
    context = get_feedback_context(request, message_category='forge-feedback')

    if request.method == 'POST' and context.get('form').is_valid():
        return redirect('forge-home')

    return render(request, 'the_gatehouse/discord_feedback.html', context)


def forge_faction_feedback(request, pk):
    from the_forge.models import ForgedFaction
    faction = get_object_or_404(ForgedFaction, pk=pk)
    feedback_subject = f'Forged Faction: {faction.faction_name} (#{faction.pk})'

    context = get_feedback_context(request, message_category='forge-feedback', feedback_subject=feedback_subject)

    if request.method == 'POST' and context.get('form').is_valid():
        return redirect('forge-faction-detail', pk=faction.pk)

    return render(request, 'the_gatehouse/discord_feedback.html', context)


@player_required
def weird_root_invite(request, slug=None):
    if slug:
        post = get_object_or_404(Post, slug=slug)
        feedback_subject = f'{post.component}: {post.title}'
    else:
        feedback_subject = "Generic Invite"
    message_category = 'weird-root'
    

    context = get_feedback_context(request, message_category=message_category, feedback_subject=feedback_subject)

    # If form is valid (i.e., handled in the utility function)
    if request.method == 'POST' and context.get('form').is_valid():
        request.user.profile.in_weird_root = True
        request.user.profile.save()
        if slug:
            return redirect(post.get_absolute_url())
        else:
            return redirect('archive-home')


    return render(request, 'the_gatehouse/discord_feedback.html', context)

@player_required
def french_root_invite(request, slug=None):
    if slug:
        post = get_object_or_404(Post, slug=slug)
        feedback_subject = f'{post.component}: {post.title}'
    else:
        feedback_subject = "Generic Invite"
    message_category = 'french-root'
    

    context = get_feedback_context(request, message_category=message_category, feedback_subject=feedback_subject)

    # If form is valid (i.e., handled in the utility function)
    if request.method == 'POST' and context.get('form').is_valid():
        request.user.profile.in_french_root = True
        request.user.profile.save()
        if slug:
            return redirect(post.get_absolute_url())
        else:
            return redirect('archive-home')

    return render(request, 'the_gatehouse/discord_feedback.html', context)

def _parse_invite_code(invite_input):
    """Extract Discord invite code from various input formats."""
    from urllib.parse import urlparse

    invite_input = invite_input.strip()

    if invite_input.startswith('discord.gg/') or invite_input.startswith('discord.com/'):
        invite_input = 'https://' + invite_input

    parsed = urlparse(invite_input)

    if parsed.netloc in ('discord.gg', 'www.discord.gg'):
        code = parsed.path.strip('/')
        if code:
            return code.split('?')[0]

    if parsed.netloc in ('discord.com', 'www.discord.com'):
        path = parsed.path.strip('/')
        if path.startswith('invite/'):
            code = path[7:]
            if code:
                return code.split('?')[0]

    # Treat as raw invite code
    clean = invite_input.split('?')[0].strip('/')
    if clean and len(clean) <= 32 and all(c.isalnum() or c in '-_' for c in clean):
        return clean

    return None


@login_required
def add_guild_from_invite(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Invalid request body.'}, status=400)

    invite_input = body.get('invite', '').strip()
    if not invite_input:
        return JsonResponse({'success': False, 'error': 'Please provide a Discord invite link or code.'}, status=400)

    invite_code = _parse_invite_code(invite_input)
    if not invite_code:
        return JsonResponse({
            'success': False,
            'error': 'Could not parse a valid invite code. Accepted formats: discord.gg/CODE, discord.com/invite/CODE, or just the code.'
        }, status=400)

    guild_info = get_discord_invite_info(invite_code)
    if not guild_info.get('success'):
        return JsonResponse({'success': False, 'error': guild_info.get('error', 'Invalid or expired invite link.')}, status=400)

    guild_id = guild_info['guild_id']

    with open('/etc/config.json') as config_file:
        config = json.load(config_file)
    if guild_id == config['WW_GUILD_ID']:
        return JsonResponse({'success': False, 'error': 'This guild cannot be added via invite link.'}, status=400)

    user_guilds = get_user_guilds(request.user)
    if user_guilds is None:
        return JsonResponse({
            'success': False,
            'error': 'Could not verify your Discord guild membership. Please try logging out and back in.'
        }, status=400)

    user_guild_ids = [g['id'] for g in user_guilds]
    if guild_id not in user_guild_ids:
        return JsonResponse({
            'success': False,
            'error': 'You must be a member of this Discord server to add it. Join the server first, then try again.'
        }, status=403)

    guild, created = DiscordGuild.objects.get_or_create(
        guild_id=guild_id,
        defaults={
            'name': guild_info['name'],
            'actual_name': guild_info['name'],
            'description': guild_info.get('description') or '',
            'icon_hash': guild_info.get('icon_hash') or '',
            'banner_hash': guild_info.get('banner_hash') or '',
            'member_count': guild_info.get('member_count', 0),
            'online_count': guild_info.get('online_count', 0),
        }
    )
    if not created:
        guild.actual_name = guild_info['name']
        guild.description = guild_info.get('description') or ''
        guild.icon_hash = guild_info.get('icon_hash') or ''
        guild.banner_hash = guild_info.get('banner_hash') or ''
        guild.member_count = guild_info.get('member_count', 0)
        guild.online_count = guild_info.get('online_count', 0)
        guild.save()

    request.user.profile.guilds.add(guild)

    # Auto-grant guild moderation when the user has server-management permission in
    # Discord (Manage Guild / Administrator, or is the owner). Add-only: we never strip
    # someone who was added manually or whose Discord perms later change. Cheap here —
    # one deliberate single-guild action — unlike sweeping every guild on a list page.
    if user_can_manage_guild(request.user, guild_id):
        guild.guild_moderators.add(request.user.profile)

    return JsonResponse({
        'success': True,
        'guild': {
            'id': guild.id,
            'guild_id': guild.guild_id,
            'name': guild.guild_name(),
            'icon_url': guild.get_icon_url() or '',
        }
    })


def woodland_warriors_info(request):
    with open('/etc/config.json') as config_file:
        ext_config = json.load(config_file)
    ww_guild_id = ext_config.get('WW_GUILD_ID')

    guild = DiscordGuild.objects.filter(guild_id=ww_guild_id).first() if ww_guild_id else None
    guild_icon_url = guild.get_icon_url() if guild else None

    config = Website.get_singular_instance()
    return render(request, 'the_gatehouse/woodland_warriors_info.html', {
        'woodland_warriors_invite': config.woodland_warriors_invite,
        'guild_icon_url': guild_icon_url,
    })

def _databot_invite_url():
    """Discord OAuth authorize URL that adds the bot to a guild, or None if unconfigured.

    Shared by databot_info (to decide whether to show the CTAs) and databot_add (which
    redirects to it once the visitor is signed in)."""
    from urllib.parse import quote

    with open('/etc/config.json') as config_file:
        ext_config = json.load(config_file)
    discord_id = ext_config.get('DISCORD_ID')

    # The bot is primarily HTTP-interactions (slash commands), but /lfg needs the
    # bot to be a guild member with thread powers: it creates a game thread, posts
    # in it, edits the original message to link its title, and DMs notify
    # subscribers (which requires a shared guild). So the invite requests the `bot`
    # scope alongside applications.commands, with these permissions:
    #   View Channel (1<<10) | Send Messages (1<<11) | Embed Links (1<<14)
    #   | Create Public Threads (1<<34) | Send Messages in Threads (1<<38)
    LFG_BOT_PERMISSIONS = (1 << 10) | (1 << 11) | (1 << 14) | (1 << 34) | (1 << 38)
    # response_type=code + redirect_uri make Discord bounce the user back to us after
    # they pick a server (with ?guild_id=...), so databot_added can create the
    # DiscordGuild and drop them on its manage page. The redirect_uri must be listed in
    # the app's OAuth2 Redirects in the Discord Developer Portal or Discord rejects it.
    site_url = ext_config.get('SITE_URL', '').rstrip('/')
    redirect_uri = f"{site_url}/databot/added/"
    return (
        f"https://discord.com/oauth2/authorize?client_id={discord_id}"
        "&scope=bot+applications.commands"
        f"&permissions={LFG_BOT_PERMISSIONS}"
        "&response_type=code"
        f"&redirect_uri={quote(redirect_uri, safe='')}"
    ) if discord_id and site_url else None


@tester_onboard_required
def beta_features(request):
    """/beta/: the features in beta (BETA_FEATURES), for testers who have
    accepted the tester agreement."""
    from the_gatehouse.beta_features import AREAS, resolve_beta_features

    features = resolve_beta_features()
    used = {f['area'] for f in features}
    return render(request, 'the_gatehouse/beta_features.html', {
        'title': 'Beta Features',
        'features': features,
        'areas': [{'key': k, **v} for k, v in AREAS.items() if k in used],
    })


def databot_info(request):
    """Public landing page for the Root Database Discord bot: what it does, its
    commands, and an 'Add to Server' invite. No login required — link unfurlers are
    anonymous, so gating this page would hide its Open Graph tags from Discord. The
    'Add to Server' CTAs point at databot_add, which is where the login gate lives."""
    from the_databot.services.discord_commands import (grouped_commands, LFG_HELP_INTRO,
                                            LFG_HELP_STEPS)

    if request.user.is_authenticated:
        send_discord_message_task.delay(f'[{request.user}]({build_absolute_uri(request, request.user.profile.get_absolute_url())}) ({request.user.profile.group}) viewed Databot Info', category='user_updates')

    invite_url = _databot_invite_url()

    # Whether the visitor shares a guild with the bot (Discord's DM requirement),
    # same check as the notification settings page. Public page: anonymous or
    # profile-less visitors are treated as unable to receive DMs.
    profile = getattr(request.user, 'profile', None) if request.user.is_authenticated else None
    can_receive_dms = profile.can_receive_dms if profile else False

    return render(request, 'the_gatehouse/databot_info.html', {
        'invite_url': invite_url,
        # collapse_parents: this page lists every command with no guild to filter
        # against, so /lookup's nine near-identical subcommand rows are noise here.
        # /help keeps them expanded -- there they say which lookups a server has.
        'command_groups': list(grouped_commands(collapse_parents=True)),
        # Same copy /help category:LFG renders; bodies carry inline markup expanded by
        # the `lfg_body` filter.
        'lfg_intro': LFG_HELP_INTRO,
        'lfg_steps': LFG_HELP_STEPS,
        'can_receive_dms': can_receive_dms,
        'user_is_authenticated': request.user.is_authenticated,
    })


@login_required
def databot_add(request):
    """Login gate in front of Discord's bot-invite flow.

    /databot/ is public so unfurlers see its meta tags, but only signed-in users reach
    Discord's authorize screen — databot_added needs a request.user to attach the new
    guild to. @login_required (not player_onboard) deliberately matches databot_added,
    so this never blocks someone who could complete the flow."""
    invite_url = _databot_invite_url()
    if not invite_url:
        messages.error(request, "The Databot invite isn't configured right now.")
        return redirect('databot-info')
    return redirect(invite_url)


@login_required
def databot_added(request):
    """OAuth redirect target after a user adds the bot to a server via /databot/.

    Discord returns here with ?guild_id=... (and an unused ?code=...). We record the
    guild, make the adder a moderator when Discord says they can manage the server, and
    drop them on the guild's manage page. The guild starts with only /help available."""
    guild_id = request.GET.get('guild_id')
    if not guild_id:
        # No guild in the callback: the user cancelled, or authorized without picking a
        # server. Nothing to record.
        messages.info(request, "No server was added. Pick a server when adding the bot.")
        return redirect('databot-info')

    # guild_id is an attacker-controllable query param, so confirm the bot is actually in
    # this guild before creating a DiscordGuild row and attaching it to the user. None
    # (couldn't tell) is treated as "not added" — we don't record on uncertainty.
    if not bot_in_guild(guild_id):
        messages.error(request, "We couldn't confirm the bot was added to that server. Please try again.")
        return redirect('databot-info')

    profile = request.user.profile
    guild_data = _get_guild(guild_id) or {}
    name = guild_data.get('name') or f"Guild {guild_id}"
    icon_hash = guild_data.get('icon') or ''
    description = guild_data.get('description') or ''

    guild, created = DiscordGuild.objects.get_or_create(
        guild_id=guild_id,
        defaults={
            'name': name,
            'actual_name': name,
            'icon_hash': icon_hash,
            'description': description,
            'bot_member': True,
        }
    )
    if not created:
        guild.actual_name = name
        guild.icon_hash = icon_hash
        guild.description = description
        guild.bot_member = True
        guild.save(update_fields=['actual_name', 'icon_hash', 'description', 'bot_member'])

    profile.guilds.add(guild)

    # Push the initial command set (default whitelist is empty → only /help) so the server's
    # slash menu is correct immediately.
    register_guild_commands(guild)

    # Auto-grant guild moderation only when Discord says the user can manage the server
    # (Manage Guild / Administrator / owner), mirroring add_guild_from_invite.
    if user_can_manage_guild(request.user, guild_id):
        guild.guild_moderators.add(profile)
        messages.success(request, f"Added {guild.guild_name()}! Enable the commands you want below.")
        return redirect('edit-guild', guild_id=guild.guild_id)

    # The bot is in the server, but this user can't manage it, so sending them to the edit
    # page would 403. Record the guild and let them know who can manage it.
    messages.warning(
        request,
        f"Added {guild.guild_name()}, but you need the Manage Server permission (or a site "
        "admin) to manage its commands."
    )
    return redirect('databot-info')


GUILD_PAGE_SIZE = 20  # local; NOT settings.PAGE_SIZE (25)


@player_onboard_required
def manage_guilds(request):
    profile = request.user.profile
    is_admin = profile.admin
    guilds = (DiscordGuild.objects.all() if is_admin
              else profile.moderated_guilds.all()).order_by('name')
    page_obj = Paginator(guilds, GUILD_PAGE_SIZE).get_page(request.GET.get('page'))
    context = {'guilds': page_obj, 'page_obj': page_obj, 'is_admin': is_admin}
    template = ('the_gatehouse/partials/guild_list.html' if request.htmx
                else 'the_gatehouse/manage_guilds.html')
    return render(request, template, context)


@player_onboard_required
def edit_guild(request, guild_id):
    from the_databot.services.discord_commands import WHITELISTABLE, whitelistable_commands
    profile = request.user.profile
    guild = DiscordGuild.objects.filter(guild_id=guild_id).first()
    if guild is None or not can_moderate_guild(profile, guild):
        # Reached from /help's manage link for a guild we never recorded, or one recorded
        # by sync_bot_guilds with no moderators. Ask Discord whether this user can manage
        # it before 404ing/403ing them. GET only: a real POST is always preceded by a GET
        # of this page, so by then the claim has happened and the check above passes —
        # which keeps the write path's permission check local and free of API calls.
        if request.method == 'POST':
            raise PermissionDenied()
        claimed = claim_guild_for_user(request.user, guild_id)
        if claimed is None:
            if guild is not None:
                raise PermissionDenied()
            messages.info(request, "We don't have that server on record. Add the bot to "
                                   "it to manage its commands.")
            return redirect('manage-guilds')
        guild = claimed

    if request.method == 'POST':
        # Guild Details (invite / rules / approval settings) is admin-only and isn't
        # rendered for non-admins, so don't bind it from their POST — an empty form
        # would wipe those fields. Non-admins can still update moderators + commands.
        form = GuildEditForm(request.POST, instance=guild) if profile.admin else GuildEditForm(instance=guild)
        if not profile.admin or form.is_valid():
            if profile.admin:
                form.save()
            mod_ids = request.POST.getlist('moderators')
            valid_mods = Profile.objects.filter(pk__in=mod_ids)
            # A non-admin must not remove their own access.
            if not profile.admin and profile.pk not in {m.pk for m in valid_mods}:
                valid_mods = Profile.objects.filter(Q(pk__in=mod_ids) | Q(pk=profile.pk))
                messages.info(request, "You can't remove yourself from a guild you moderate.")
            guild.guild_moderators.set(valid_mods)

            # Enabled commands: keep only real, whitelistable names (never trust the
            # client). Only save + re-register with Discord when the set actually changed,
            # so an unrelated save (e.g. editing the invite message) doesn't fire an API
            # call. /help is always available and isn't in this list.
            # This stays synchronous: it's a full page POST (latency is fine) and the user
            # needs the warning below when Discord rejects it. It's also the authoritative
            # last write — LFG-role modal saves always happen before this button is
            # clicked, and register_guild_commands re-reads guild.lfg_roles.
            submitted = set(request.POST.getlist('enabled_commands'))
            new_commands = [n for n in WHITELISTABLE if n in submitted]
            if set(new_commands) != set(guild.enabled_commands or []):
                guild.enabled_commands = new_commands
                guild.save(update_fields=['enabled_commands'])
                if not register_guild_commands(guild):
                    messages.warning(request, "Saved, but Discord didn't accept the command "
                                              "changes. They'll sync on the next attempt.")

            messages.success(request, 'Guild updated.')
            return redirect('edit-guild', guild_id=guild.guild_id)
    else:
        form = GuildEditForm(instance=guild)

    # The daily sync_bot_guilds task refreshes bot_member in bulk, so it can be stale
    # right after inviting the bot. If it says the bot isn't here, do one cheap probe
    # (cached ~5 min) and flip the flag when the bot is actually present — otherwise the
    # LFG dropdowns would needlessly fall back to manual entry until the next sync.
    if not guild.bot_member and bot_in_guild(guild.guild_id):
        guild.bot_member = True
        guild.save(update_fields=['bot_member'])

    lfg_add_form = GuildLFGRoleForm(guild=guild)
    lfg_add_ctx = _lfg_field_context(guild, lfg_add_form)

    # Series linked to this guild, each pre-rendered into row context so the template
    # needs no per-field dict lookups. The channel-name lookup is skipped entirely when
    # no series are linked, so guilds without any pay nothing for this card.
    # prefetch the reminders: _tournament_row_ctx lists them per row, which is one
    # query per series without this.
    guild_tournaments = list(
        guild.tournaments.all().prefetch_related('reminders').order_by('name'))
    channel_names = guild_channel_names(guild) if guild_tournaments else {}
    tournament_rows = [_tournament_row_ctx(t, guild, channel_names)
                       for t in guild_tournaments]

    context = {'form': form, 'guild': guild,
               'moderators': guild.guild_moderators.all(),
               'tournament_rows': tournament_rows,
               'lfg_roles': guild.lfg_roles.select_related('tournament').all(),
               'lfg_add_form': lfg_add_form,
               'lfg_add_ctx': lfg_add_ctx,
               'add_ctx': _lfg_add_controls_ctx(guild, lfg_add_ctx),
               'whitelist_options': whitelistable_commands(),  # [(name, desc), ...]
               'enabled_commands': set(guild.enabled_commands or []),
               'is_admin': profile.admin}
    return render(request, 'the_gatehouse/edit_guild.html', context)


@login_required
def hx_save_lfg_role(request, guild_id, pk=None):
    from the_databot.services.discord_commands import LFG_TAG_LIMIT
    guild = get_object_or_404(DiscordGuild, guild_id=guild_id)
    if not can_moderate_guild(request.user.profile, guild):
        raise PermissionDenied()
    role = get_object_or_404(GuildLFGRole, pk=pk, guild=guild) if pk else None

    # GET returns the modal body: the add form (no pk) or an existing role's edit form.
    # ?display=1 returns the read-only row instead (kept for callers that swap a row back).
    if request.method == 'GET':
        if role is not None and request.GET.get('display'):
            return render(request, 'the_gatehouse/partials/lfg_role_row.html',
                          {'role': role, 'guild': guild})
        edit_form = GuildLFGRoleForm(instance=role, guild=guild)
        return render(request, 'the_gatehouse/partials/lfg_role_form.html',
                      {'form': edit_form, 'role': role, 'guild': guild,
                       'field_ctx': _lfg_field_context(guild, edit_form)})
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    form = GuildLFGRoleForm(request.POST, instance=role, guild=guild)
    if form.is_valid():
        # Discord caps a slash-command option at 25 choices, so a guild can have at most
        # LFG_TAG_LIMIT tags. Block adding beyond that (edits don't grow the count).
        if pk is None and guild.lfg_roles.count() >= LFG_TAG_LIMIT:
            form.add_error(
                'role_id',
                f'Discord allows at most {LFG_TAG_LIMIT} LFG tags per server.')
            return render(request, 'the_gatehouse/partials/lfg_role_form.html',
                          {'form': form, 'role': role, 'guild': guild,
                           'field_ctx': _lfg_field_context(guild, form)}, status=422)
        obj = form.save(commit=False)
        obj.guild = guild
        # `name` isn't a form field — derive it from the picked role's real Discord name
        # (cached from the dropdown render). Fall back to the existing name (edit) or the
        # role id so `name` (part of the unique_together key) is never empty.
        roles = get_guild_roles(guild.guild_id)
        discord_name = next(
            (r['name'] for r in (roles or []) if r['id'] == obj.role_id), None)
        obj.name = discord_name or obj.name or obj.role_id
        try:
            obj.validate_unique()   # (guild, name) — guild set after validation
        except ValidationError:
            # `name` isn't rendered, so attach the message to the visible role field.
            form.add_error('role_id', 'This guild already has an LFG entry for that role.')
        else:
            obj.save()
            # A tag change can flip /lfg between SINGLE/MULTI or change its choices.
            refresh_guild_commands(guild)
            # The modal body gets a short "saved" stub; the row list, the Add button's
            # state and the forum-tag map are all refreshed out-of-band from a FRESH
            # field_ctx (the freed/used role set just changed). HX-Trigger closes the
            # modal client-side (see static/js/lfg_role_modal.js).
            fresh_ctx = _lfg_field_context(guild, GuildLFGRoleForm(guild=guild))
            response = render(request, 'the_gatehouse/partials/lfg_role_saved.html',
                              {'role': obj, 'guild': guild, 'created': pk is None,
                               'field_ctx': fresh_ctx,
                               'add_ctx': _lfg_add_controls_ctx(guild, fresh_ctx)})
            response['HX-Trigger'] = 'lfgRoleSaved'
            return response
    return render(request, 'the_gatehouse/partials/lfg_role_form.html',
                  {'form': form, 'role': role, 'guild': guild,
                   'field_ctx': _lfg_field_context(guild, form)}, status=422)


@login_required
def refresh_guild_discord_cache(request, guild_id):
    """Drop this guild's cached Discord reads and reload the page.

    Roles/channels/tags are cached ~5 min with no invalidation, so something created in
    Discord moments ago is invisible here (and, since the send-time channel check reads
    the same lists, can't be posted to) until the TTL lapses. This is the manual escape
    hatch. A full redirect rather than an HTMX swap: every dropdown on the page is built
    from these lookups, so rebuilding the whole page is the honest refresh.
    """
    guild = get_object_or_404(DiscordGuild, guild_id=guild_id)
    if not can_moderate_guild(request.user.profile, guild):
        raise PermissionDenied()
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    refresh_guild_cache(guild.guild_id)
    # bot_member is a DB column, not a cache entry -- re-probe it here too so a guild
    # the bot just joined stops falling back to manual-entry inputs. The cache was just
    # cleared, so this is a live call.
    is_member = bot_in_guild(guild.guild_id)
    if is_member != guild.bot_member:
        guild.bot_member = is_member
        guild.save(update_fields=['bot_member'])

    messages.success(request, 'Refreshed roles and channels from Discord.')
    return redirect('edit-guild', guild_id=guild.guild_id)


@login_required
def hx_delete_lfg_role(request, guild_id, pk):
    guild = get_object_or_404(DiscordGuild, guild_id=guild_id)
    if not can_moderate_guild(request.user.profile, guild):
        raise PermissionDenied()
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    get_object_or_404(GuildLFGRole, pk=pk, guild=guild).delete()
    # Removing a tag can flip /lfg between SINGLE/MULTI or change its choices.
    refresh_guild_commands(guild)
    # Remove the row (hx-swap="outerHTML" on an empty response) and OOB-refresh the Add
    # button + forum-tag map so the freed role reappears in its dropdown and the button
    # un-disables if every role had been used. HX-Trigger closes the confirm modal.
    fresh_ctx = _lfg_field_context(guild, GuildLFGRoleForm(guild=guild))
    response = render(request, 'the_gatehouse/partials/lfg_role_deleted.html',
                      {'guild': guild, 'field_ctx': fresh_ctx,
                       'add_ctx': _lfg_add_controls_ctx(guild, fresh_ctx)})
    response['HX-Trigger'] = 'lfgRoleSaved'
    return response


def _lfg_add_controls_ctx(guild, field_ctx):
    """Context for the 'Add LFG Role' button: whether it can be enabled, and why not.
    Kept separate from _lfg_field_context (which is Discord-sourced dropdown data) because
    `at_limit` is a plain DB count. Used by every render of lfg_add_controls.html so the
    page-load, save and delete paths all agree."""
    from the_databot.services.discord_commands import LFG_TAG_LIMIT
    return {'guild': guild,
            'no_roles_left': field_ctx['no_roles_left'],
            'at_limit': guild.lfg_roles.count() >= LFG_TAG_LIMIT,
            'tag_limit': LFG_TAG_LIMIT}


def _lfg_field_context(guild, form):
    """Data for the LFG-role form's role/forum/tag/restricted-channel dropdowns,
    fetched from Discord (cached ~5 min) at render time. The role, forum-channel and
    restricted-channel selects are rendered server-side; the tag select's options are
    owned entirely by the client (static/js/lfg_forum_tags.js), which rebuilds them
    from `forum_tag_map` (a single page-level JSON blob) on load, after each HTMX
    swap, and on channel change. The tag select is only seeded server-side with the
    saved option so an edit form is correct with no flash even before JS runs.
    Reading selections from the bound form keeps them on a POST-invalid re-render.
    Any list fetch returning None makes that control fall back to a manual text
    input (see lfg_role_form_fields.html)."""
    role_sel = str(form['role_id'].value() or '')
    channel_sel = str(form['forum_channel_id'].value() or '')
    tag_sel = str(form['forum_tag_id'].value() or '')
    restricted_channel_sel = str(form['restricted_channel_id'].value() or '')

    # Only hit Discord if the bot is actually in this guild. Otherwise every roles/
    # forums/tags/channels call 404s/403s (and the tag-map loop fires one request per
    # channel), spamming errors and making the page slow. bot_member is kept current
    # by sync_bot_guilds. When absent, treat lists as unfetchable (None) so the fields
    # fall back to manual text inputs (see lfg_role_form_fields.html).
    if guild.bot_member:
        roles = get_guild_roles(guild.guild_id)
        forums = get_guild_forum_channels(guild.guild_id)
        text_channels = get_guild_text_channels(guild.guild_id)
    else:
        roles = None
        forums = None
        text_channels = None

    # Hide roles already used by this guild so the same role can't be added twice —
    # but keep the one this form is editing (role_sel) so it still shows on an edit
    # form. `no_roles_left` (only meaningful when the fetch succeeded) tells the add
    # form there's nothing left to add. Deleting a role frees its id again (the delete
    # view re-renders a fresh add form). role_id is unique per guild via (guild, name).
    used_role_ids = set(guild.lfg_roles.values_list('role_id', flat=True)) - {role_sel}
    if roles is not None:
        roles = [r for r in roles if r['id'] not in used_role_ids]
    no_roles_left = roles is not None and not roles

    # Pre-fetch every forum's tags so the tag dropdown can be built client-side with
    # no round-trip. get_forum_channel_info is cached ~5 min (successes only), and a
    # guild has few forums, so worst case is a handful of Discord GETs on a cold cache;
    # every later render hits the cache. A failed fetch still gets an (empty-tags) entry
    # so the client distinguishes "known forum, no tags" from "nothing selected".
    forum_tag_map = {}
    for f in (forums or []):
        finfo = get_forum_channel_info(f['id'])
        if finfo and finfo['is_forum']:
            forum_tag_map[f['id']] = {'requires_tag': finfo['requires_tag'], 'tags': finfo['tags']}
        else:
            forum_tag_map[f['id']] = {'requires_tag': False, 'tags': []}

    # Name for the saved tag's seeded <option> (JS replaces the full list on load).
    tag_selected_name = next(
        (t['name'] for t in forum_tag_map.get(channel_sel, {}).get('tags', [])
         if t['id'] == tag_sel), '')
    return {
        'roles': roles, 'role_ids': [r['id'] for r in roles] if roles else [],
        'no_roles_left': no_roles_left,
        'forums': forums, 'forum_ids': [f['id'] for f in forums] if forums else [],
        'forum_tag_map': forum_tag_map,
        'role_selected': role_sel, 'channel_selected': channel_sel,
        'tag_selected': tag_sel, 'tag_selected_name': tag_selected_name,
        'text_channels': text_channels,
        'text_channel_ids': [c['id'] for c in text_channels] if text_channels else [],
        'restricted_channel_selected': restricted_channel_sel,
    }


def _tournament_channel_context(guild, form):
    """Data for a series' channel dropdowns, fetched from Discord (cached ~5 min) at
    render time. Three independent lists: results/schedule/moderators are TEXT channels,
    game threads is a FORUM channel, and the match moderator role comes from the guild's
    ROLES. Any fetch returning None makes only ITS control fall back to a manual text
    input (see tournament_channels_form_fields.html) — one list failing must not degrade
    the others. Reading selections off the bound form keeps them on a POST-invalid
    re-render.

    Callers must run after edit_guild's bot_member refresh (views.py ~1795): a stale flag
    would drop every control to manual entry for a guild the bot is really in."""
    if guild.bot_member:
        text_channels = get_guild_text_channels(guild.guild_id)
        forum_channels = get_guild_forum_channels(guild.guild_id)
        roles = get_guild_roles(guild.guild_id)
    else:
        text_channels = None
        forum_channels = None
        roles = None

    game_threads_sel = str(form['game_threads_channel'].value() or '')
    tag_sel = str(form['game_threads_tag'].value() or '')

    # Pre-fetch every forum's tags so the tag dropdown can be rebuilt client-side with no
    # round-trip when the forum changes. Mirrors _lfg_field_context; get_forum_channel_info
    # is cached ~5 min (successes only) and a guild has few forums, so a cold cache costs a
    # handful of GETs. A failed fetch still gets an (empty-tags) entry so the client can
    # tell "known forum, no tags" from "nothing selected". `requires_tag` rides along so
    # the template can mark the field required — a tag-required forum rejects every post
    # without one, which is what breaks Create Game Threads.
    forum_tag_map = {}
    for f in (forum_channels or []):
        finfo = get_forum_channel_info(f['id'])
        if finfo and finfo['is_forum']:
            forum_tag_map[f['id']] = {'requires_tag': finfo['requires_tag'], 'tags': finfo['tags']}
        else:
            forum_tag_map[f['id']] = {'requires_tag': False, 'tags': []}

    # Name for the saved tag's seeded <option>, so an edit form is correct before JS runs.
    tag_selected_name = next(
        (t['name'] for t in forum_tag_map.get(game_threads_sel, {}).get('tags', [])
         if t['id'] == tag_sel), '')

    return {
        'text_channels': text_channels,
        'text_channel_ids': [c['id'] for c in text_channels] if text_channels else [],
        'forum_channels': forum_channels,
        'forum_channel_ids': [c['id'] for c in forum_channels] if forum_channels else [],
        'forum_tag_map': forum_tag_map,
        # Deliberately NOT filtered by _lfg_field_context's used_role_ids rule: that
        # exists so one LFG tag can't be added twice, which has no bearing here — a
        # moderator role may legitimately also be an LFG role.
        'roles': roles,
        'role_ids': [r['id'] for r in roles] if roles else [],
        'results_selected': str(form['results_channel'].value() or ''),
        'schedule_selected': str(form['schedule_channel'].value() or ''),
        'game_threads_selected': game_threads_sel,
        'tag_selected': tag_sel,
        'tag_selected_name': tag_selected_name,
        'moderator_role_selected': str(form['match_moderator_role'].value() or ''),
        'moderators_selected': str(form['moderators_channel'].value() or ''),
    }


def _forum_tag_name(tournament):
    """The display NAME of a series' game-threads forum tag, or None.

    Stored as a snowflake, so showing it raw would be meaningless -- unlike a
    channel, whose id at least resolves through channel_names. Resolved against the
    forum's own tag list, which is where tag names live; get_forum_channel_info
    caches per channel, so listing N series that share a forum costs one lookup.

    None whenever the answer can't be trusted: no tag set, no forum to look it up
    in, Discord unreachable, or a tag that no longer exists on that forum. Returning
    the id instead would put a bare 19-digit number on the row, which reads as
    noise; saying nothing is the honest answer, and the edit modal still shows the
    stored value.
    """
    tag_id = tournament.game_threads_tag
    channel_id = tournament.game_threads_channel
    if not tag_id or not channel_id:
        return None
    from the_databot.services.discordservice import get_forum_channel_info
    info = get_forum_channel_info(channel_id)
    if not info:
        return None
    name = next((t['name'] for t in info.get('tags') or []
                 if str(t['id']) == str(tag_id)), None)
    return name or None


def _moderator_role_name(tournament, guild):
    """"@Name" for a series' match moderator role, or None.

    Same honesty rule as _forum_tag_name: a role id is a bare snowflake, so showing it
    raw would put 19 digits of noise on the row. None whenever the answer can't be
    trusted -- no role set, no guild, the bot isn't in it, Discord unreachable, or a
    role that no longer exists. The edit modal still shows the stored value.

    get_guild_roles is cached ~5 min, so listing N series costs one lookup.
    """
    role_id = tournament.match_moderator_role
    if not role_id or not guild or not guild.bot_member:
        return None
    roles = get_guild_roles(guild.guild_id)
    name = next((r['name'] for r in (roles or []) if str(r['id']) == str(role_id)), None)
    return f'@{name}' if name else None


def _tournament_row_ctx(tournament, guild, channel_names):
    """Context for one series row. Channel names are resolved HERE rather than in the
    template: the row shows three channels, and a template-side dict lookup per field
    would need a filter and still couldn't express the id fallback cleanly.

    `channel_names` is built once per render and passed in, so listing N series costs no
    extra Discord lookups. An id absent from the map (Discord unreachable, or the channel
    deleted since) displays as the raw id.
    """
    def label(channel_id, prefix='#'):
        if not channel_id:
            return None
        name = channel_names.get(channel_id)
        return f'{prefix}{name}' if name else channel_id

    # Reminders are ROWS now, so the line lists every configured lead time. No rows
    # means reminders are off and the whole line is dropped by the filter below.
    # 0 is a real value ("at start time"), which is why this builds from the row
    # list rather than testing truthiness on a number.
    leads = [r.match_reminder_minutes for r in tournament.reminders.all()]
    reminder_text = ', '.join(
        ngettext('%(count)d minute before', '%(count)d minutes before', m)
        % {'count': m} for m in leads) if leads else None

    # (label, value, tag) -- `tag` is the forum tag NAME shown after the value with a
    # tag icon, and is None on every row that has no tag concept.
    channels = [
        (_('Results'), label(tournament.results_channel), None),
        (_('Schedule'), label(tournament.schedule_channel), None),
        # Forum channels aren't addressed with a # in Discord's UI. The forum's tag
        # rides on this same line -- it is a property OF that forum, not a separate
        # destination, so giving it its own row would overstate it.
        (_('Game threads'), label(tournament.game_threads_channel, prefix=''),
         _forum_tag_name(tournament)),
        # Prefixed @ the way Discord writes a role. Same honesty rule as
        # _forum_tag_name: an unresolvable id shows nothing rather than 19 raw digits.
        (_('Match moderator role'), _moderator_role_name(tournament, guild), None),
        (_('Moderator signups'), label(tournament.moderators_channel), None),
        # Not a channel, but it lives on the same form for the same reason (it only
        # works with a guild the bot is in), so it belongs in the same summary.
        # Carries its unit: a bare "30" beside three channel names reads as an id.
        (ngettext('Match reminder', 'Match reminders', len(leads)),
         reminder_text, None),
        # Shown only when OFF, because the filter below drops falsy values and the
        # field defaults to ON: a row for the default would appear on every series
        # and say nothing, while the surprising state -- players setting times with
        # no moderator confirmation -- is the one worth surfacing. So the VALUE
        # carries the meaning rather than the label.
        (_('Match scheduling'),
         None if tournament.require_participant_schedule_confirmation
         else _('Players can set times'), None),
    ]
    return {'tournament': tournament, 'guild': guild,
            'channels': [(lbl, val, tag) for lbl, val, tag in channels if val]}


@login_required
def hx_save_tournament_channels(request, guild_id, pk):
    """Edit one series' Discord channels from the Edit Guild page. Commits on its own
    (like the LFG-role modal), so the main guild form's unsaved input is never touched."""
    guild = get_object_or_404(DiscordGuild, guild_id=guild_id)
    if not can_moderate_guild(request.user.profile, guild):
        raise PermissionDenied()
    # `guild=guild` is the cross-guild guard: a moderator of one guild can't reach a
    # series linked to another (404, not 403 — they shouldn't learn it exists).
    tournament = get_object_or_404(Tournament, pk=pk, guild=guild)

    if request.method == 'GET':
        edit_form = TournamentGuildAutomationForm(instance=tournament, guild=guild)
        return render(request, 'the_gatehouse/partials/tournament_channels_form.html',
                      {'form': edit_form, 'tournament': tournament, 'guild': guild,
                       'formset': make_reminder_formset(instance=tournament),
                       'field_ctx': _tournament_channel_context(guild, edit_form)})
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    form = TournamentGuildAutomationForm(request.POST, instance=tournament, guild=guild)
    formset = make_reminder_formset(request.POST, instance=tournament)
    # BOTH must validate before EITHER is written: a bad reminder row must not
    # leave the channels saved and the modal reopened showing an error, which
    # would read as though nothing had been saved at all.
    if form.is_valid() and formset.is_valid():
        with transaction.atomic():
            obj = form.save()
            formset.save()
        # The modal body gets a short "saved" stub; the row is refreshed out-of-band so
        # the displayed channel names update. HX-Trigger closes the modal client-side
        # (see static/js/tournament_channels_modal.js). No refresh_guild_commands here —
        # these fields don't affect slash-command registration.
        response = render(request, 'the_gatehouse/partials/tournament_channels_saved.html',
                          _tournament_row_ctx(obj, guild, guild_channel_names(guild)))
        response['HX-Trigger'] = 'tournamentChannelsSaved'
        return response
    return render(request, 'the_gatehouse/partials/tournament_channels_form.html',
                  {'form': form, 'tournament': tournament, 'guild': guild,
                   'formset': formset,
                   'field_ctx': _tournament_channel_context(guild, form)}, status=422)


@login_required
def join_discord_server(request):
    origin = request.GET.get("origin")
    invite = request.GET.get("invite")

    config = Website.get_singular_instance()
    invite_map = {
        config.french_root_invite: "in_french_root",
        config.woodland_warriors_invite: "in_woodland_warriors",
        config.weird_root_invite: "in_weird_root",
    }

    field_to_update = invite_map.get(invite)
    if field_to_update:
        setattr(request.user.profile, field_to_update, True)
        request.user.profile.save()

    return redirect(origin or "/")


def status_check(request):
    # Check database connection
    try:
        # Run a simple database query to check if it's responding
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'Database error: {str(e)}'}, status=500)

    # Check if the cache is working (optional, if you're using Django caching)
    try:
        cache.set('status_check', 'ok', timeout=1)
        if cache.get('status_check') != 'ok':
            raise Exception('Cache check failed')
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': f'Cache error: {str(e)}'}, status=500)

    # Return a successful status
    return JsonResponse({'status': 'ok'}, status=200)


@csrf_exempt
@require_POST
def bmc_webhook(request):
    """Buy Me a Coffee webhook receiver. Logic lives in services/bmc.py.

    Non-2xx makes BMC retry (15/30/45/60 min), which is what we want for real
    failures; duplicates of an already-recorded event are acknowledged with 200."""
    secret = settings.BMC_WEBHOOK_SECRET
    if not secret:
        return HttpResponse("webhook not configured", status=503)
    if not bmc.verify_signature(request.body, secret, request.headers.get('X-Signature-Sha256', '')):
        return HttpResponse("invalid signature", status=401)
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return HttpResponseBadRequest("bad request")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("bad request")
    try:
        bmc.process_event(payload)
    except Exception:
        logger.exception("BMC webhook processing failed for %s", payload.get('type'))
        return HttpResponse("error", status=500)
    return HttpResponse("ok")


def profile_guilds_status(request):
    """HTMX poll target for the header avatar "syncing Discord roles" spinner.

    While refresh_user_guilds_task is running (guilds_refresh_in_progress) return an
    empty 200 so the hidden poller (hx-swap="none") leaves the spinner untouched. Once
    the task clears the flag, emit HX-Refresh so the page reloads with fresh
    group/membership and the spinner gone. HX-Refresh is emitted ONLY on the cleared
    branch (and thus only once) so there's no reload loop. Anonymous / no-profile
    requests get a plain empty 200 and never trigger a refresh."""
    profile = getattr(request.user, 'profile', None)
    if profile is None or profile.guilds_refresh_in_progress:
        return HttpResponse(status=200)

    response = HttpResponse(status=200)
    response['HX-Refresh'] = 'true'
    return response


@login_required
def finishing_signin(request):
    """Hold page for a user whose Discord guild sync didn't finish during login.

    Reached from @player_required when the cached group would deny access but
    `guilds_refresh_in_progress` says the group may simply be stale. Polls the existing
    profile-guilds-status endpoint; once the flag clears, that endpoint emits HX-Refresh
    and the reload lands back here to be routed on.
    """
    next_url = request.GET.get('next', '')
    if not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = reverse(settings.LOGIN_REDIRECT_URL)

    profile = request.user.profile
    if not profile.guilds_refresh_in_progress:
        # Sync is done — decide on the REAL answer, not on the assumption that they're a
        # player now. Sending a genuine non-player to `next` would just bounce them back
        # through @player_required; route them explicitly instead.
        if profile.player:
            return redirect(next_url)
        return redirect(reverse('woodland-warriors-info'))

    return render(request, 'the_gatehouse/finishing_signin.html', {
        'next_url': next_url,
    })




def set_language_custom(request):
    language_code = request.POST.get('language')

    # Validate language code
    if language_code not in dict(settings.LANGUAGES):
        return HttpResponseBadRequest("Invalid language code")

    # Activate it for the current request
    activate(language_code)

    # Save it to the session
    request.session['language'] = language_code
    request.session['django_language'] = language_code

    # Optional: Save it to the user's profile
    if request.user.is_authenticated:
        profile = getattr(request.user, 'profile', None)
        if profile and hasattr(profile, 'language'):
            lang_obj = Language.objects.filter(code=language_code).first()
            if lang_obj:
                profile.language = lang_obj
                profile.save()

    # Redirect back (use ?next= in your form or JS to set this)
    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER', '/')
    return redirect(next_url)


# ── Beta testers (admins) ───────────────────────────────────────────────────
# Every tester and whether they've accepted the tester agreement
# (onboard_user 'tester'), a search to invite players, and a way to remove them.

TESTER_SEARCH_LIMIT = 8


def _tester_counts():
    testers = Profile.objects.filter(tester=True)
    total = testers.count()
    accepted = testers.filter(tester_onboard=True).count()
    return {'total': total, 'accepted': accepted, 'waiting': total - accepted}


@admin_onboard_required
def manage_testers(request):
    testers = Profile.objects.filter(tester=True).order_by('tester_onboard', 'display_name')
    return render(request, 'the_gatehouse/manage_testers.html', {
        'testers': testers,
        'counts': _tester_counts(),
    })


@admin_onboard_required
def tester_search(request):
    """HTMX: players who could be invited (signed-up players who aren't testers
    yet) whose discord or display name contains `?q=`. Nothing until something
    is typed."""
    query = (request.GET.get('q') or '').strip()
    players = Profile.objects.none()
    if query:
        players = Profile.objects.filter(
            group__in=['A', 'D', 'E', 'P'], user__isnull=False, tester=False,
        ).filter(
            Q(discord__icontains=query) | Q(display_name__icontains=query)
        ).exclude(slug__isnull=True).order_by('display_name')[:TESTER_SEARCH_LIMIT]
    return render(request, 'the_gatehouse/partials/tester_search_results.html', {
        'players': players,
        'query': query,
    })


@admin_onboard_required
@require_POST
def tester_invite(request, slug):
    """HTMX: make a player a tester (they still have to accept the agreement).
    Swaps out their search result; their new row and the counts go out of band."""
    profile = get_object_or_404(Profile, slug=slug, user__isnull=False)
    if not profile.player:
        return HttpResponseBadRequest("Only players can be testers.")
    profile.tester = True
    profile.tester_onboard = False
    profile.save(update_fields=['tester', 'tester_onboard'])
    return render(request, 'the_gatehouse/partials/tester_invited.html', {
        'tester': profile,
        'counts': _tester_counts(),
    })


@admin_onboard_required
@require_POST
def tester_remove(request, slug):
    """HTMX: no longer a tester. Removes their row; the counts go out of band."""
    profile = get_object_or_404(Profile, slug=slug)
    profile.tester = False
    profile.tester_onboard = False
    profile.save(update_fields=['tester', 'tester_onboard'])
    return render(request, 'the_gatehouse/partials/tester_counts.html', {
        'counts': _tester_counts(),
        'oob': True,
    })


@admin_onboard_required
def admin_dashboard(request):

    website = Website.get_singular_instance()
    new_rules = RulesFile.objects.filter(status=RulesFile.Status.NEW).count()
    last_law_check = website.last_law_check
    formatted_date = last_law_check.strftime("%B %d, %Y, %-I:%M%p")
    daily_user_summary = get_daily_user_summary()
    admin_users = Profile.objects.filter(group="A", user__isnull=False).count()
    designer_users = Profile.objects.filter(group="D", user__isnull=False).count()
    editor_users = Profile.objects.filter(group="E", user__isnull=False).count()
    registered_users = Profile.objects.filter(group="P", user__isnull=False).count()
    unregistered_users = Profile.objects.filter(group="O", user__isnull=False).count()

    # Guild invites
    pending_guild_invites_count = DiscordGuildJoinRequest.objects.filter(
        status=DiscordGuildJoinRequest.Status.PENDING
    ).count()

    # Pending posts (submitted status = '9')
    from the_keep.models import StatusChoices
    pending_posts_count = Post.objects.filter(status=StatusChoices.SUBMITTED).count()

    # Forged Factions submitted to the TTS Library. Local import: the_forge.views
    # imports this module at load time.
    from the_forge.models import ForgedFaction
    pending_tts_count = ForgedFaction.objects.filter(
        tts_status=ForgedFaction.TTSStatus.SUBMITTED
    ).count()

    tester_counts = _tester_counts()
    law_url = reverse('manage-law-updates')
    admin_url = reverse('admin:index')
    guild_invites_url = reverse('pending-guild-invites')
    pending_posts_url = reverse('pending-posts')
    global_message_url = reverse('set-global-message')
    send_notification_url = reverse('send-notification')
    manage_themes_url = reverse('manage-themes')
    manage_holidays_url = reverse('manage-holidays')
    manage_guilds_url = reverse('manage-guilds')
    guild_count = DiscordGuild.objects.count()
    theme_count = Theme.objects.count()
    active_theme_count = Theme.objects.filter(active=True).count()
    holiday_count = Holiday.objects.count()
    from datetime import date as _date
    from django.db.models import Q, F
    _today_doy = _date.today().timetuple().tm_yday
    current_holiday = Holiday.objects.filter(
        Q(start_day_of_year__lte=_today_doy, end_day_of_year__gte=_today_doy)
        | Q(start_day_of_year__gt=F('end_day_of_year'), end_day_of_year__gte=_today_doy)
        | Q(start_day_of_year__gt=F('end_day_of_year'), start_day_of_year__lte=_today_doy)
    ).first()
    holiday_theme = Theme.objects.filter(holiday=current_holiday, active=True).first() if current_holiday else None
    current_theme = holiday_theme or website.default_theme
    

        # Example Widget
        # {
        #     "title": "Player Stats",
        #     "subtitle": "Performance summary",
        #     "image": "/static/images/ambush.jpg",
        #     "fields": [
        #         {"title": "Games Played", "content": 42},
        #     ],
        #     "buttons": [
        #         {
        #             "icon": '<i class="bi bi-chevron-right"></i>',
        #             "label": "Games Played", 
        #             "link": 'x', 
        #             "custom": True,
        #             "button_color": 'black', 
        #             "text_color": "white", 
        #             "hover_color": 'blue', 
        #             "text_hover_color": "grey"
        #          },
        #         {
        #             "icon": '<i class="bi bi-chevron-right"></i>',
        #             "label": "Games Played", 
        #             "link": 'x', 
        #             "class": 'primary', 
        #             "size": "sm", 
        #          },
        #     ],
        # },

    widgets = [
        {
            "title": "Law of Root",
            "subtitle": "Sync Status with Leder Card Library",
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": "Last Updated", "content": formatted_date},
                {"title": "Available Updates", "content": new_rules},
            ],
            "buttons": [
                {
                    "label": "Manage Updates",
                    "link": law_url,
                    "class": 'primary' if new_rules > 0 else 'secondary',
                 },
            ],
        },
        {
            "title": "Pending Posts",
            "subtitle": "Posts Awaiting Review",
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": "Submitted Posts", "content": pending_posts_count},
            ],
            "buttons": [
                {
                    "label": "View Pending Posts",
                    "link": pending_posts_url,
                    "class": 'primary' if pending_posts_count > 0 else 'secondary',
                 },
            ],
        },
        {
            "title": "Beta Testers",
            "subtitle": "Testers and the Tester Agreement",
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": "Testers", "content": tester_counts['total']},
                {"title": "Waiting to Accept", "content": tester_counts['waiting']},
            ],
            "buttons": [
                {
                    "label": "Manage Testers",
                    "link": reverse('manage-testers'),
                    "class": 'primary' if tester_counts['waiting'] > 0 else 'secondary',
                 },
            ],
        },
        {
            "title": "TTS Library",
            "subtitle": "Forged Factions Awaiting Review",
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": "Pending Submissions", "content": pending_tts_count},
            ],
            "buttons": [
                {
                    "label": "View Submissions",
                    "link": reverse('forge-tts-library-pending'),
                    "class": 'primary' if pending_tts_count > 0 else 'secondary',
                 },
            ],
        },
        {
            "title": "Guild Invites",
            "subtitle": "Discord Guild Join Requests",
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": "Pending Requests", "content": pending_guild_invites_count},
            ],
            "buttons": [
                {
                    "label": "Manage Invites",
                    "link": guild_invites_url,
                    "class": 'primary' if pending_guild_invites_count > 0 else 'secondary',
                 },
            ],
        },
        {
            "title": "Guilds",
            "subtitle": "Manage Discord guild settings, moderators, and LFG roles",
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": "Total Guilds", "content": guild_count},
            ],
            "buttons": [
                {
                    "label": "Manage Guilds",
                    "link": manage_guilds_url,
                    "class": "primary",
                },
            ],
        },
        {
            "title": "User Stats",
            "subtitle": "Root Database Users",
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": "Admin", "content": admin_users},
                {"title": "Designers", "content": designer_users},
                {"title": "Editors", "content": editor_users},
                {"title": "Registered", "content": registered_users},
                {"title": "Unregistered", "content": unregistered_users},
            ]
        },
        {
            "title": f"Daily Users – {daily_user_summary['date'].strftime('%b %d, %Y')}",
            "subtitle": daily_user_summary["message"],
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": f["name"], "content": f["value"]} for f in daily_user_summary["fields"]
            ]
        },
        {
            "title": "Global Message",
            "subtitle": "Site-wide alert shown to all users",
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": "Current Message", "content": website.global_message or "—"},
                {"title": "Type", "content": website.message_type},
            ],
            "buttons": [
                {
                    "label": "Set Message",
                    "link": global_message_url,
                    "class": "primary" if website.global_message else "secondary",
                },
            ],
        },
        {
            "title": "Send Notification",
            "subtitle": "Send a message to one or more users",
            "image": "/static/images/ambush.jpg",
            "fields": [],
            "buttons": [
                {
                    "label": "Send Notification",
                    "link": send_notification_url,
                    "class": "primary",
                },
            ],
        },
        {
            "title": "Themes",
            "subtitle": "Manage visual themes and images",
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": "Current Theme", "content": current_theme.name if current_theme else "None"},
            ],
            "buttons": [
                {
                    "label": "Manage Themes",
                    "link": manage_themes_url,
                    "class": "primary",
                },
            ],
        },
        {
            "title": "Holidays",
            "subtitle": "Manage holiday date ranges for theme activation",
            "image": "/static/images/ambush.jpg",
            "fields": [
                {"title": "Current Holiday", "content": current_holiday.name if current_holiday else "None"},
            ],
            "buttons": [
                {
                    "label": "Manage Holidays",
                    "link": manage_holidays_url,
                    "class": "primary",
                },
            ],
        },

        # {
        #     "title": "Admin Site",
        #     "subtitle": "View the Django Admin Site",
        #     "image": "/static/images/ambush.jpg",
        #     "buttons": [
        #         {
        #             "label": "Go To Admin", 
        #             "link": admin_url, 
        #             "class": 'primary',
        #             "size": 'lg',

        #          },
        #     ],
        # },

    ]


    context = {
        'widgets': widgets,
        'admin_url': admin_url,
    }

    return render(request, 'the_gatehouse/admin_dashboard.html', context) 

@login_required
def sync_discord_avatar(request):
    profile = request.user.profile

    cooldown = timedelta(seconds=60)

    if profile.last_avatar_sync and timezone.now() - profile.last_avatar_sync < cooldown:
        messages.warning(request, "Please wait before syncing again.")
        return redirect(request.META.get('HTTP_REFERER', '/'))


    result = update_discord_avatar(request.user, force=True)

    # Queryset update, not profile.save(): the download above already saved the
    # profile, so a full save() here would re-run the image-deletion check and a
    # second lossy resize against the file it just wrote.
    Profile.objects.filter(pk=profile.pk).update(last_avatar_sync=timezone.now())

    if result:
        messages.success(request, "Your Discord avatar has been synced successfully!")
    else:
        messages.warning(request, "Could not sync avatar. Make sure your Discord account is connected.")

    return redirect(request.META.get('HTTP_REFERER', '/'))


def latest_changelog_redirect(request):
    latest_changelog = Changelog.objects.first()
    return redirect('changelog-select-view', slug=latest_changelog.slug)

def changelog_select_view(request, slug):

    selected_changelog = get_object_or_404(Changelog, slug=slug)
    all_changelogs = Changelog.objects.all()
    title = "Updates"
    meta_title = f'Update {selected_changelog.version} - {selected_changelog.title} ({selected_changelog.date.strftime("%B %Y")})'
    if selected_changelog.description:
        meta_description = f"{selected_changelog.description}"
    else:
        meta_description = ''

    if hasattr(request, 'htmx') and request.htmx:
        template_name = 'the_gatehouse/partials/changelog_list.html'
    else:
        template_name = 'the_gatehouse/changelog_select.html'

    # Pagination
    paginate_by = settings.PAGE_SIZE
    paginator = Paginator(all_changelogs, paginate_by)

    # Find which page contains the selected changelog
    selected_page = 1
    for i, changelog in enumerate(all_changelogs):
        if changelog.slug == slug:
            selected_page = (i // paginate_by) + 1
            break

    page_number = request.GET.get('page', selected_page)

    try:
        page_obj = paginator.get_page(page_number)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "meta_description": meta_description,
        'meta_title': meta_title,
        "title": title,
        'changelogs': page_obj,
        'is_paginated': paginator.num_pages > 1,
        'page_obj': page_obj,
        'selected_changelog': selected_changelog,
    }

    return render(request, template_name, context)


# Discord Server Invites

@player_onboard_required
def guild_join_request(request, guild_id):
    guild = get_object_or_404(DiscordGuild, guild_id=guild_id)
    profile = request.user.profile

    all_approved_requests = guild.join_requests.filter(status=DiscordGuildJoinRequest.Status.APPROVED)

    # Calculate average approval time
    avg_approval_time = all_approved_requests.aggregate(
        avg_time=Avg(F('updated_at') - F('created_at'))
    )['avg_time']

    if avg_approval_time:
        # Get total seconds, hours, or days
        total_seconds = avg_approval_time.total_seconds()

        days = avg_approval_time.days
        hours = int((total_seconds % 86400) // 3600)
        minutes = int((total_seconds % 3600 ) // 60)
        if days != 0:
            formatted_approval_time = f"{plural(days, "day")}, {plural(hours, "hour")}, {plural(minutes, "minute")}"
        elif hours != 0:
            formatted_approval_time = f"{plural(hours, "hour")}, {plural(minutes, "minute")}"
        else:
            if total_seconds < 60:
                formatted_approval_time = "less than a minute"
            else:
                formatted_approval_time = f"{plural(minutes, "minute")}"
    else:
        formatted_approval_time = None

    # Get the next URL from query parameters and resolve it
    next_param = request.GET.get('next', '')
    
    # Resolve next_url to an actual path
    if next_param:
        # If it's already a path (starts with /), use it
        if next_param.startswith('/'):
            next_url = next_param
        else:
            # Otherwise try to reverse it as a URL name
            try:
                next_url = reverse(next_param)
            except:
                # If that fails, default to profile
                next_url = reverse('profile')
    else:
        # No next parameter, use default
        next_url = reverse('profile')

    is_member = profile.guilds.filter(guild_id=guild_id).exists()

    if is_member:
        messages.info(request, f"You are already a member of {guild.name}.")
        return redirect(next_url)

    # Check for existing requests
    existing_request = DiscordGuildJoinRequest.objects.filter(
        profile=profile,
        guild=guild,
    ).first()

    if existing_request:
        if existing_request.status == DiscordGuildJoinRequest.Status.PENDING:
            messages.info(request, f"You already have a pending request for {guild.name}.")
            return redirect(next_url)
        elif existing_request.status == DiscordGuildJoinRequest.Status.APPROVED:
            # Redirect to guild invite page where they can join
            if guild.approval_message:
                approval_message = guild.approval_message
            else:
                approval_message = f"Your request to join {guild.name} has been approved!"
            messages.success(request, approval_message)
            return redirect(f"{reverse('guild-invite', kwargs={'guild_id': guild_id})}?next={next_url}")
        elif existing_request.status == DiscordGuildJoinRequest.Status.REJECTED:
            # Allow resubmission - delete old rejected request
            existing_request.delete()
            messages.warning(request, f"Your previous request was rejected. You may submit a new request.")
        elif existing_request.status == DiscordGuildJoinRequest.Status.WITHDRAWN:
            # Allow resubmission - delete old withdrawn request
            existing_request.delete()
            messages.info(request, f"You previously withdrew your request. You may submit a new one.")
        elif existing_request.status == DiscordGuildJoinRequest.Status.COMPLETED:
            # They completed the join but aren't a member yet?
            messages.info(request, f"You have a completed request for {guild.name}. Please contact an admin.")
            return redirect(next_url)

    if request.method == "POST":
        form = GuildJoinRequestForm(request.POST)
        if form.is_valid():
            if guild.auto_approve_invite:
                DiscordGuildJoinRequest.objects.create(
                    profile=profile,
                    guild=guild,
                    request_message=form.cleaned_data["request_message"],
                    agreement_message=form.cleaned_data["agreement_message"],
                    acknowledgement=form.cleaned_data["acknowledgement"],
                    status=DiscordGuildJoinRequest.Status.APPROVED,
                )
                if next_url:
                    return redirect(f"{reverse('guild-invite', kwargs={'guild_id': guild_id})}?next={next_url}")
                return redirect("guild-invite", guild_id=guild_id)
            else:
                DiscordGuildJoinRequest.objects.create(
                    profile=profile,
                    guild=guild,
                    request_message=form.cleaned_data["request_message"],
                    agreement_message=form.cleaned_data["agreement_message"],
                    acknowledgement=form.cleaned_data["acknowledgement"],
                    status=DiscordGuildJoinRequest.Status.PENDING,
                )
                fields = []
                fields.append({
                    'name': 'Request', 
                    'value': form.cleaned_data["request_message"]
                    })
                fields.append({
                    'name': 'Acknowledgement',
                    'value': form.cleaned_data["agreement_message"]
                })
                message = f'{profile.discord} would like to join {guild.name}'
                invites_url = build_absolute_uri(request, reverse('pending-guild-invites'))
                send_rich_discord_message_task.delay(message, author_name=None, category='weird-root', title=f'Invite Request', fields=fields, url=invites_url)
                messages.info(request, "Your request has been submitted. Please check back here later.")
                return redirect(next_url)
    else:
        form = GuildJoinRequestForm()

    title = f'{guild.name} Invite'

    return render(request, "the_gatehouse/join_guild.html", {
        "guild": guild,
        "form": form,
        "next_url": next_url,
        "title": title,
        "formatted_approval_time": formatted_approval_time,
    })

@player_onboard_required
def guild_invite_view(request, guild_id):
    """Display Discord-style invite card for approved guild"""
    guild = get_object_or_404(DiscordGuild, guild_id=guild_id)
    next_url = request.GET.get('next')

    if not DiscordGuildJoinRequest.objects.filter(
            profile=request.user.profile,
            guild=guild,
            status=DiscordGuildJoinRequest.Status.APPROVED,
        ).exists():
        
        if next_url:
            return redirect(f"{reverse('guild-request', kwargs={'guild_id': guild_id})}?next={next_url}")
        return redirect("guild-request", guild_id=guild_id)

    # Extract invite code from URL
    invite_code = guild.get_invite_code()
    
    discord_info = None
    if invite_code:
        discord_info = get_discord_invite_info(invite_code)
        
        # Update guild info in database if successful
        if discord_info.get('success'):
            guild.actual_name = discord_info['name']
            guild.description = discord_info.get('description', '')
            guild.icon_hash = discord_info.get('icon_hash', '')
            guild.banner_hash = discord_info.get('banner_hash') or discord_info.get('splash_hash', '')
            guild.member_count = discord_info['member_count']
            guild.online_count = discord_info['online_count']
            guild.save()

            # Add computed URLs to discord_info for template
            discord_info['icon_url'] = guild.get_icon_url()
            discord_info['banner_url'] = guild.get_banner_url()

    title = f'Join {guild.name}'

    context = {
        'guild': guild,
        'discord_info': discord_info,
        'next_url': next_url,
        'title': title,
    }

    return render(request, 'the_gatehouse/guild_invite.html', context)


@admin_required
def pending_guild_invites(request):
    """Admin view to manage pending guild join requests."""
    pending_invites = DiscordGuildJoinRequest.objects.filter(
        status=DiscordGuildJoinRequest.Status.PENDING
    ).select_related('profile', 'guild').order_by('-created_at')

    title = "Pending Guild Invites"

    context = {
        'pending_invites': pending_invites,
        'title': title,
    }

    return render(request, 'the_gatehouse/pending_guild_invites.html', context)



@admin_required
def approve_guild_invite(request, invite_id):
    """Approve a pending guild join request."""
    invite = get_object_or_404(DiscordGuildJoinRequest, id=invite_id)

    # Save moderator message and note if provided
    if request.method == 'POST':
        fields_to_update = []

        moderator_message = request.POST.get('moderator_message', '').strip()
        if moderator_message:
            invite.moderator_message = moderator_message
            fields_to_update.append('moderator_message')

        moderator_note = request.POST.get('moderator_note', '').strip()
        if moderator_note:
            invite.moderator_note = moderator_note
            fields_to_update.append('moderator_note')

        if fields_to_update:
            invite.save(update_fields=fields_to_update)

    try:
        invite.approve()
        messages.success(
            request,
            f"Approved {invite.profile.name}'s request to join {invite.guild.name}"
        )

        # Send Discord notification
        send_discord_message_task.delay(
            f"Guild invite approved: {invite.profile.name} → {invite.guild.name} (by {request.user.profile.name})",
            'report'
        )

        # Send user notification
        from .models import UserNotification, MessageChoices
        notification_message = f"Your request to join {invite.guild.name} has been approved!"
        if invite.moderator_message:
            notification_message += f" {invite.moderator_message}"

        UserNotification.create_notification(
            profile=invite.profile,
            message=notification_message,
            message_type=MessageChoices.SUCCESS,
            related_url=reverse('guild-invite', kwargs={'guild_id': invite.guild.guild_id})
        )

    except ValueError as e:
        messages.error(request, str(e))

    return redirect('pending-guild-invites')


@admin_required
def reject_guild_invite(request, invite_id):
    """Reject a pending guild join request."""
    invite = get_object_or_404(DiscordGuildJoinRequest, id=invite_id)

    # Save moderator message and note if provided
    if request.method == 'POST':
        fields_to_update = []

        moderator_message = request.POST.get('moderator_message', '').strip()
        if moderator_message:
            invite.moderator_message = moderator_message
            fields_to_update.append('moderator_message')

        moderator_note = request.POST.get('moderator_note', '').strip()
        if moderator_note:
            invite.moderator_note = moderator_note
            fields_to_update.append('moderator_note')

        if fields_to_update:
            invite.save(update_fields=fields_to_update)

    try:
        invite.reject()
        messages.warning(
            request,
            f"Rejected {invite.profile.name}'s request to join {invite.guild.name}"
        )

        # Send Discord notification
        send_discord_message_task.delay(
            f"Guild invite rejected: {invite.profile.name} → {invite.guild.name} (by {request.user.profile.name})",
            'report'
        )

        # Send user notification
        from .models import UserNotification, MessageChoices
        notification_message = f"Your request to join {invite.guild.name} has been rejected."
        if invite.moderator_message:
            notification_message += f" {invite.moderator_message}"

        UserNotification.create_notification(
            profile=invite.profile,
            message=notification_message,
            message_type=MessageChoices.WARNING,
            related_url=None
        )

    except ValueError as e:
        messages.error(request, str(e))

    return redirect('pending-guild-invites')


@login_required
def mark_guild_invite_clicked(request, guild_id):
    """Add guild to user's profile when they click to join (immediate access to guild links)."""
    guild = get_object_or_404(DiscordGuild, guild_id=guild_id)
    profile = request.user.profile
    # Find the approved invite
    invite = DiscordGuildJoinRequest.objects.filter(
        profile=profile,
        guild=guild,
        status=DiscordGuildJoinRequest.Status.APPROVED
    ).first()

    if invite:
        # Add guild to user's profile immediately so they get access to guild-gated links
        # If they don't actually join Discord, the next sync will remove it
        if guild not in profile.guilds.all():
            profile.guilds.add(guild)
            profile.save()

    # Return success so JavaScript knows it worked
    return JsonResponse({'success': True})




@admin_required
def pending_posts(request):
    """Admin view to manage pending posts."""
    from the_keep.models import StatusChoices

    pending_posts = Post.objects.filter(
        status=StatusChoices.SUBMITTED
    ).select_related('designer', 'submitted_by').order_by('-date_posted')

    title = "Pending Posts"

    context = {
        'pending_posts': pending_posts,
        'title': title,
    }

    return render(request, 'the_gatehouse/pending_posts.html', context)


@admin_required
def approve_post(request, post_id):
    """Approve a pending post and move it to Development status."""
    from the_keep.models import StatusChoices
    from .models import UserNotification, MessageChoices

    post = get_object_or_404(Post, id=post_id)

    if request.method == 'POST':
        try:
            post.status = StatusChoices.DEVELOPMENT
            post.save()

            messages.success(
                request,
                f"Approved '{post.title}' and moved to Development status"
            )

            # Send Discord notification
            send_discord_message_task.delay(
                f"Post approved: {post.title} ({post.get_component_display()}) by {request.user.profile.name}",
                'report'
            )

            # Create user notification for the submitter
            if post.submitted_by:
                UserNotification.create_notification(
                    profile=post.submitted_by,
                    message=f"Your submitted {post.get_component_display()} '{post.title}' has been approved and moved to Development status!",
                    message_type=MessageChoices.SUCCESS,
                    related_post=post,
                    related_url=post.get_absolute_url()
                )

        except Exception as e:
            messages.error(request, f"Error approving post: {str(e)}")

    return redirect('pending-posts')


@admin_required
def reject_post(request, post_id):
    """Reject a pending post, send feedback to the submitter, and let them resubmit."""
    from the_keep.models import StatusChoices
    from .models import UserNotification, MessageChoices

    post = get_object_or_404(Post, id=post_id)

    if request.method == 'POST':
        try:
            message = request.POST.get('message', '').strip()

            post.status = StatusChoices.REJECTED
            post.rejection_reason = message or None
            post.save()

            # The submitter fixes and resubmits it: a Player needs Editor for the
            # edit page (refresh_user_guilds does the same at login).
            submitter = post.submitted_by
            if submitter and submitter.group == Profile.GroupChoices.PLAYER:
                submitter.group = Profile.GroupChoices.EDITOR
                submitter.save(update_fields=['group'])

            messages.warning(
                request,
                f"Rejected '{post.title}'"
            )

            # Send Discord notification
            send_discord_message_task.delay(
                f"Post rejected: {post.title} ({post.get_component_display()}) by {request.user.profile.name}",
                'report'
            )

            # Notify the submitter with the admin's feedback so they can edit and resubmit
            if post.submitted_by:
                default_msg = (
                    f"Your submitted {post.get_component_display()} '{post.title}' was not approved. "
                    f"You can edit it and resubmit for review."
                )
                full_message = f"{default_msg}\n\n{message}" if message else default_msg
                UserNotification.create_notification(
                    profile=post.submitted_by,
                    message=full_message,
                    message_type=MessageChoices.WARNING,
                    related_post=post,
                    related_url=post.get_absolute_url()
                )

        except Exception as e:
            messages.error(request, f"Error rejecting post: {str(e)}")

    return redirect('pending-posts')

def dismiss_global_message(request):
    """Dismiss the global site message for this session."""
    if request.method == 'POST':
        config = Website.get_singular_instance()
        request.session['dismissed_global_msg'] = config.date_modified.isoformat()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'success': True})

    return redirect(request.META.get('HTTP_REFERER', '/'))


@login_required
def dismiss_notification(request, notification_id):
    """Dismiss a user notification.

    POST is the fetch path used by the X button. GET is deliberately allowed so
    the "View" link can dismiss server-side and redirect, instead of firing a
    fetch and racing the navigation that tears it down -- that race is why
    dismissals were intermittently lost. A GET that clears one of the
    requester's own notifications is not a meaningful CSRF target, and
    get_object_or_404 below scopes it to the owner regardless of method.
    """
    from .models import UserNotification

    notification = get_object_or_404(UserNotification, id=notification_id, profile=request.user.profile)
    notification.dismiss()

    # Return JSON for AJAX requests
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'success': True})

    # ?next= carries the notification's related_url. It is stored on the model
    # and may be absolute, so it must be validated or it becomes an open redirect.
    next_url = request.GET.get('next') or request.POST.get('next')
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)

    # Redirect back for regular requests
    return redirect(request.META.get('HTTP_REFERER', '/'))


@login_required
@admin_required
def set_global_message(request):
    website = Website.get_singular_instance()
    if request.method == 'POST':
        form = GlobalMessageForm(request.POST, instance=website)
        if form.is_valid():
            instance = form.save(commit=False)
            if not instance.global_message:
                instance.global_message = None
            instance.save()
            messages.success(request, 'Global message updated.')
            return redirect('admin-dashboard')
    else:
        form = GlobalMessageForm(instance=website)

    context = {
        'form': form,
        'website': website,
    }
    return render(request, 'the_gatehouse/set_global_message.html', context)


@login_required
@admin_required
def send_notification(request, slug=None):
    single_user = None
    if slug:
        single_user = get_object_or_404(Profile, slug=slug)

    if request.method == 'POST':
        form = SendNotificationForm(request.POST)
        if single_user:
            # Override recipients queryset to allow this profile even if hidden
            form.fields['recipients'].queryset = Profile.objects.filter(pk=single_user.pk)
        if form.is_valid():
            message = form.cleaned_data['message']
            message_type = form.cleaned_data['message_type']
            related_url = form.cleaned_data.get('related_url') or None
            recipients = form.cleaned_data['recipients']
            sender = request.user.profile
            for profile in recipients:
                UserNotification.create_notification(
                    profile=profile,
                    message=message,
                    message_type=message_type,
                    related_url=related_url,
                    sender=sender,
                )
            count = recipients.count()
            messages.success(request, f'Notification sent to {count} user{"s" if count != 1 else ""}.')
            if single_user:
                return redirect('player-detail', slug=single_user.slug)
            return redirect('admin-dashboard')
    else:
        if single_user:
            form = SendNotificationForm(initial={'recipients': [single_user]})
            form.fields['recipients'].queryset = Profile.objects.filter(pk=single_user.pk)
        else:
            form = SendNotificationForm()

    notifications = None
    if single_user:
        notifications = single_user.notifications.all().order_by('created_at')

    context = {
        'form': form,
        'single_user': single_user,
        'notifications': notifications,
    }
    return render(request, 'the_gatehouse/send_notification.html', context)


# ── Theme Management ────────────────────────────────────────────────────────


@admin_onboard_required
def manage_themes(request):
    themes = Theme.objects.all().annotate(
        bg_count=Count('backgrounds'),
        fg_count=Count('foregrounds'),
    )
    return render(request, 'the_gatehouse/manage_themes.html', {'themes': themes})


@admin_onboard_required
def manage_theme_edit(request, pk=None):
    theme = get_object_or_404(Theme, pk=pk) if pk else None
    if request.method == 'POST':
        if request.POST.get('_delete') and theme:
            theme.delete()
            messages.success(request, 'Theme deleted.')
            return redirect('manage-themes')
        form = ThemeForm(request.POST, instance=theme)
        if form.is_valid():
            form.save()
            messages.success(request, 'Theme saved.')
            return redirect('manage-themes')
    else:
        form = ThemeForm(instance=theme)
    return render(request, 'the_gatehouse/manage_theme_edit.html', {
        'form': form, 'theme': theme, 'is_edit': theme is not None,
    })


@admin_onboard_required
def manage_theme_images(request, pk):
    theme = get_object_or_404(Theme, pk=pk)
    backgrounds = BackgroundImage.objects.filter(theme=theme).order_by('page', 'name')
    foregrounds = ForegroundImage.objects.filter(theme=theme).order_by('page', 'location', 'name')

    # Build per-page JSON for JS preview
    theme_images = {}
    for page_val, _ in PageChoices.choices:
        bgs_qs = backgrounds.filter(page=page_val)
        bgs = [{'id': b.pk, 'name': b.name, 'url': b.image.url,
                 'bg_color': b.background_color} for b in bgs_qs]
        fgs_by_location = {}
        for fg in foregrounds.filter(page=page_val):
            loc = str(fg.location)
            if loc not in fgs_by_location:
                fgs_by_location[loc] = []
            fgs_by_location[loc].append({
                'id': fg.pk, 'name': fg.name, 'url': fg.image.url,
                'slide': fg.slide, 'speed': fg.speed,
                'depth': fg.depth, 'start_position': fg.start_position,
                'location': fg.location,
            })
        theme_images[page_val] = {
            'backgrounds': bgs,
            'foreground_locations': fgs_by_location,
        }

    selected_page = request.GET.get('page', PageChoices.LIBRARY)
    page_choices  = list(PageChoices.choices)

    # Location groups for the grid template
    title_location_map    = {100: 'Title', 101: 'Second', 102: 'Third'}
    position_location_map = {1: 'Far Left', 3: 'Left', 5: 'Center', 7: 'Right', 9: 'Far Right'}
    title_locations    = [(str(k), v) for k, v in title_location_map.items()]
    position_locations = [(str(k), v) for k, v in position_location_map.items()]

    all_profiles = Profile.objects.all().order_by('display_name')

    return render(request, 'the_gatehouse/manage_theme_images.html', {
        'theme': theme,
        'theme_images_json': json.dumps(theme_images),
        'page_choices_json': json.dumps(page_choices),
        'selected_page': selected_page,
        'page_choices': page_choices,
        'title_locations': title_locations,
        'position_locations': position_locations,
        'all_profiles': all_profiles,
    })


@admin_onboard_required
def manage_holidays(request):
    holidays = Holiday.objects.all()
    return render(request, 'the_gatehouse/manage_holidays.html', {'holidays': holidays})


@admin_onboard_required
def manage_holiday_edit(request, pk=None):
    holiday = get_object_or_404(Holiday, pk=pk) if pk else None
    if request.method == 'POST':
        if request.POST.get('_delete') and holiday:
            holiday.delete()
            messages.success(request, 'Holiday deleted.')
            return redirect('manage-holidays')
        form = HolidayForm(request.POST, instance=holiday)
        if form.is_valid():
            form.save()
            messages.success(request, 'Holiday saved.')
            return redirect('manage-holidays')
    else:
        form = HolidayForm(instance=holiday)
    return render(request, 'the_gatehouse/manage_holiday_edit.html', {
        'form': form, 'holiday': holiday, 'is_edit': holiday is not None,
    })


def _save_with_retry(obj, attempts=5, delay=0.15):
    """Save `obj`, retrying briefly on SQLite 'database is locked' errors.

    Theme image saves each trigger a second write from the small-image
    post_save signal, so overlapping requests can transiently lock SQLite.
    On Postgres this is effectively a no-op (that error message won't occur).
    """
    import time
    from django.db import OperationalError
    for i in range(attempts):
        try:
            obj.save()
            return
        except OperationalError as e:
            if 'database is locked' in str(e).lower() and i < attempts - 1:
                time.sleep(delay)
                continue
            raise


@admin_onboard_required
def hx_save_foreground_image(request, theme_pk, pk=None):
    theme = get_object_or_404(Theme, pk=theme_pk)
    fg = get_object_or_404(ForegroundImage, pk=pk, theme=theme) if pk else None
    if request.method == 'POST':
        form = ForegroundImageForm(request.POST, request.FILES, instance=fg)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.theme = theme
            _save_with_retry(obj)
            response = JsonResponse({'id': obj.pk})
            response['HX-Trigger'] = 'imagesSaved'
            return response
        return JsonResponse({'errors': form.errors}, status=400)
    return JsonResponse({'error': 'POST required'}, status=405)


@admin_onboard_required
def hx_delete_foreground_image(request, theme_pk, pk):
    from django.http import HttpResponse
    theme = get_object_or_404(Theme, pk=theme_pk)
    fg = get_object_or_404(ForegroundImage, pk=pk, theme=theme)
    if request.method == 'POST':
        fg.delete()
        response = HttpResponse(status=204)
        response['HX-Trigger'] = 'imagesSaved'
        return response
    return JsonResponse({'error': 'POST required'}, status=405)


@admin_onboard_required
def hx_save_background_image(request, theme_pk, pk=None):
    theme = get_object_or_404(Theme, pk=theme_pk)
    bg = get_object_or_404(BackgroundImage, pk=pk, theme=theme) if pk else None
    if request.method == 'POST':
        form = BackgroundImageForm(request.POST, request.FILES, instance=bg)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.theme = theme
            _save_with_retry(obj)
            response = JsonResponse({'id': obj.pk})
            response['HX-Trigger'] = 'imagesSaved'
            return response
        return JsonResponse({'errors': form.errors}, status=400)
    return JsonResponse({'error': 'POST required'}, status=405)


@admin_onboard_required
def hx_delete_background_image(request, theme_pk, pk):
    from django.http import HttpResponse
    theme = get_object_or_404(Theme, pk=theme_pk)
    bg = get_object_or_404(BackgroundImage, pk=pk, theme=theme)
    if request.method == 'POST':
        bg.delete()
        response = HttpResponse(status=204)
        response['HX-Trigger'] = 'imagesSaved'
        return response
    return JsonResponse({'error': 'POST required'}, status=405)
