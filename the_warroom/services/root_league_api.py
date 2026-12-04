import re

import requests

from dateutil import parser, relativedelta
from datetime import timedelta, datetime

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from the_keep.models import Faction, Vagabond, Deck, Map, Landmark, Hireling, Profile, StatusChoices

from the_warroom.models import Game, Effort, PlatformChoices, Tournament, Round, Stage, CompetitionStatus
from the_warroom.utils import clean_nickname

from the_gatehouse.tasks import send_discord_message_task



# Mapping from API values to Faction Names
FACTION_MAP = {
    # Base
    'cats': 'Marquise de Cat',
    'birds': 'Eyrie Dynasties',
    'alliance': 'Woodland Alliance',
    # Riverfolk
    'lizards': 'Lizard Cult',
    'otters': 'Riverfolk Company',
    # Underground
    'crows': 'Corvid Conspiracy',
    'moles': 'Underground Duchy',
    # Marauders
    'badgers': 'Keepers in Iron',
    'rats': 'Lord of the Hundreds',
    # Homelands
    'frogs': 'Lilypad Diaspora',
    'bats': 'Twilight Council',
    'skunks': 'Knaves of the Deepwood',

    # Vagabonds
    'vb_ranger': 'Vagabond',
    'vb_thief': 'Vagabond',
    'vb_tinker': 'Vagabond',
    'vb_vagrant': 'Vagabond',
    'vb_arbiter': 'Vagabond',
    'vb_scoundrel': 'Vagabond',
    'vb_adventurer': 'Vagabond',
    'vb_ronin': 'Vagabond',
    'vb_harrier': 'Vagabond',
    'vb_jailor': 'Vagabond',
    'vb_cheat': 'Vagabond',
    'vb_gladiator': 'Vagabond',
}

VAGABOND_MAP = {
    'vb_ranger': 'Ranger',
    'vb_thief': 'Thief',
    'vb_tinker': 'Tinker',
    'vb_vagrant': 'Vagrant',
    'vb_arbiter': 'Arbiter',
    'vb_scoundrel': 'Scoundrel',
    'vb_adventurer': 'Adventurer',
    'vb_ronin': 'Ronin',
    'vb_harrier': 'Harrier',
    'vb_jailor': 'Jailor',
    'vb_cheat': 'Cheat',
    'vb_gladiator': 'Gladiator',
}

DECK_MAP = {
    'e&p': 'Exiles & Partisans',
    'standard': "Base",
    's&d': 'Squires & Disciples',
}

MAP_MAP = {
    'autumn': 'Autumn',
    'winter': 'Winter',
    'mountain': 'Mountain',
    'lake': 'Lake',

    'gorge': 'Gorge',
    'marsh': 'Marsh',
}

LANDMARK_MAP = {
    'lm_lc': 'Lost City',
    'lm_bm': 'Black Market',
    'lm_et': 'Elder Treetop',
    'lm_ferry': 'The Ferry',
    'lm_tower': 'The Tower',
    'lm_lf': 'Legendary Forge',
}

HIRELING_MAP = {
    # Promoted
    # Base
    'h_cats_p': 'Forest Patrol',
    'h_birds_p': 'Last Dynasty',
    'h_alliance_p': 'Spring Uprising',
    'h_vb_p': 'The Exile',
    # Riverfolk
    'h_lizards_p': 'Warm Sun Prophets',
    'h_otters_p': 'Riverfolk Flotilla',
    # Underground
    'h_crows_p': 'Corvid Spies',
    'h_moles_p': 'Sunward Expedition',
    # Marauders
    'h_badgers_p': 'Vault Keepers',
    'h_rats_p': 'Flame Bearers',
    # Homelands
    'h_frogs_p': 'River Roamers',
    'h_bats_p': 'Sunny Advocates',

    # Demoted
    # Base
    'h_cats_d': 'Feline Physicians',
    'h_birds_d': 'Bluebird Nobles',
    'h_alliance_d': 'Rabbit Scouts',
    'h_vb_d': 'The Brigand',
    # Riverfolk
    'h_lizards_d': 'Lizard Envoys',
    'h_otters_d': 'Otter Divers',
    # Underground
    'h_crows_d': 'Raven Sentries',
    'h_moles_d': 'Mole Artisans',
    # Marauders
    'h_badgers_d': 'Badger Bodyguards',
    'h_rats_d': 'Rat Smugglers',
    # Homelands
    'h_frogs_d': 'Frog Tinkers',
    'h_bats_d': 'Bat Messengers',

    # Misc Hirelings
    'h_band_p': 'Popular Band',
    'h_band_d': 'Street Band',
    'h_bandits_p': 'Highway Bandits',
    'h_bandits_d': 'Bandit Gangs',
    'h_protector_p': 'Furious Protector',
    'h_protector_d': 'Stoic Protector',
    'h_farmers_p': 'Prosperous Farmers',
    'h_farmers_d': 'Struggling Farmers',
    'h_farmer_p': 'Prosperous Farmers',
    'h_farmer_d': 'Struggling Farmers',
}

class UnresolvedLeagueTournament(Exception):
    """The API's tournament id couldn't be matched to a round name. Raised
    instead of creating a round/stage named after the bare id."""

    def __init__(self, tournament_id):
        self.tournament_id = tournament_id
        super().__init__(
            f'Unknown RDL tournament id {tournament_id} — set League tournament id on the round in admin'
        )


def _match_date_closed(match_data):
    # `or` rather than a .get() default: the key can be present but null
    return parser.parse(match_data.get('date_closed') or match_data.get('date_modified'))


def _game_fields_from_api(match_data, tournament):
    """Game fields shared by create and update."""

    date_closed = _match_date_closed(match_data)

    # API tournament is a numeric id (e.g. "27"), or a legacy round name (e.g. "M04")
    game_round = resolve_league_round(match_data.get('tournament'), date_closed, tournament)

    # Get deck
    deck_name = DECK_MAP.get(match_data.get('deck'))
    deck = None
    if deck_name:
        deck = Deck.objects.filter(title=deck_name).first()

    # Get map
    map_name = MAP_MAP.get(match_data.get('board_map'))
    game_map = None
    if map_name:
        game_map = Map.objects.filter(title=map_name).first()

    # Get undrafted faction
    undrafted_faction = None
    undrafted_vagabond = None
    undrafted_faction_key = match_data.get('undrafted_faction')
    if undrafted_faction_key:
        faction_name = FACTION_MAP.get(undrafted_faction_key)
        if faction_name:
            undrafted_faction = Faction.objects.filter(title=faction_name).first()
    if undrafted_faction_key in VAGABOND_MAP:
        undrafted_vagabond_name = VAGABOND_MAP[undrafted_faction_key]
        undrafted_vagabond = Vagabond.objects.filter(title=undrafted_vagabond_name).first()

    # Determine game type
    game_type = Game.TypeChoices.ASYNC if match_data.get('turn_timing') == 'async' else Game.TypeChoices.LIVE

    return {
        'type': game_type,
        'platform': PlatformChoices.DWD,
        'deck': deck,
        'map': game_map,
        'round': game_round,
        'undrafted_faction': undrafted_faction,
        'undrafted_vagabond': undrafted_vagabond,
        'link': match_data.get('table_talk_url', ''),
        'nickname': clean_nickname(match_data.get('title', '')),
        'random_clearing': bool(match_data.get('random_suits')),
        'date_posted': date_closed,
    }


def _set_hirelings_and_landmarks(game, match_data):
    """Replace the game's hirelings and landmarks with the API's lists."""

    game.hirelings.clear()
    game.landmarks.clear()

    hireling_keys = match_data.get('hirelings', []) or []
    landmark_keys = match_data.get('landmarks', []) or []

    # Add hirelings
    hirelings_to_add = []
    for key in hireling_keys:
        title = HIRELING_MAP.get(key) if key else None
        if title:
            hireling = Hireling.objects.filter(title__iexact=title).first()
            if hireling:
                hirelings_to_add.append(hireling)

    if hirelings_to_add:
        game.hirelings.add(*hirelings_to_add)

    # Add landmarks
    landmarks_to_add = []
    for key in landmark_keys:
        title = LANDMARK_MAP.get(key) if key else None
        if title:
            landmark = Landmark.objects.filter(title__iexact=title).first()
            if landmark:
                landmarks_to_add.append(landmark)

    if landmarks_to_add:
        game.landmarks.add(*landmarks_to_add)


def _league_tournament():
    tournament, _ = Tournament.objects.get_or_create(name='Root Digital League')
    return tournament


def create_game_from_api(match_data):
    """Create a Game object from API match data."""

    fields = _game_fields_from_api(match_data, _league_tournament())

    notes = f"Imported from rootleague.pliskin.dev on {timezone.now().strftime('%m/%d/%y')}"

    # Create the game
    game = Game.objects.create(
        **fields,
        league_id=str(match_data['id']),
        official=True,
        final=True,
        status=StatusChoices.STABLE,
        notes=notes,
    )

    _set_hirelings_and_landmarks(game, match_data)

    return game


def update_game_from_api(game, match_data):
    """Update an existing Game object with new data from API."""

    fields = _game_fields_from_api(match_data, _league_tournament())
    for field, value in fields.items():
        setattr(game, field, value)

    _set_hirelings_and_landmarks(game, match_data)

    game.save()

    return game


# Round names look like a letter prefix plus a number: 'M04', 'A08', 'LH01'
LEAGUE_ROUND_NAME_RE = re.compile(r'^([A-Za-z]+)(\d+)$')
UNRESOLVED_CACHE_TIMEOUT = 60 * 60
ROUND_LOOKAHEAD = 3


def _league_rounds(tournament):
    return Round.objects.filter(
        Q(stage__tournament=tournament) | Q(tournament=tournament, stage__isnull=True)
    )


def _unresolved_cache_key(tournament_id):
    return f'rdl-unresolved-tournament-{tournament_id}'


def _league_name_matches_id(name, tournament_id):
    """True if the API has matches for this tournament id under this name.
    An unknown id is a 400 from the API, so any error is treated as no match."""
    try:
        response = requests.get(
            MATCH_API_URL,
            params={'tournament': tournament_id, 'tournament__name': name, 'limit': 1},
            headers=_API_HEADERS, timeout=30,
        )
        response.raise_for_status()
        return response.json().get('count', 0) > 0
    except (requests.RequestException, ValueError):
        return False


def _candidate_round_names(tournament):
    """Names the API tournament id might belong to: the next round of each
    stage's series first (the usual case, a round that just started), then
    existing rounds that aren't mapped to an id yet. Names without a letter
    prefix (the bad numeric rounds) are never candidates."""
    rounds = _league_rounds(tournament).order_by('-start_date', '-pk')

    numbers_by_prefix = {}
    for name in rounds.values_list('name', flat=True):
        match = LEAGUE_ROUND_NAME_RE.match(name or '')
        if match:
            numbers_by_prefix.setdefault(match.group(1), set()).add(int(match.group(2)))

    # Look a few numbers ahead in case a round was missed (e.g. LH03's games
    # landed in a numeric round, so LH04 follows LH02 here)
    candidates = [
        f'{prefix}{max(numbers) + step:02d}'
        for step in range(1, ROUND_LOOKAHEAD + 1)
        for prefix, numbers in numbers_by_prefix.items()
    ]

    # Then gaps in each series, newest first (LH03 when LH02 and LH04 exist)
    for prefix, numbers in numbers_by_prefix.items():
        candidates += [
            f'{prefix}{number:02d}'
            for number in range(max(numbers) - 1, 0, -1)
            if number not in numbers
        ]

    for name in rounds.filter(league_tournament_id__isnull=True).values_list('name', flat=True):
        if LEAGUE_ROUND_NAME_RE.match(name or '') and name not in candidates:
            candidates.append(name)

    return candidates


def find_league_round_name(tournament_id, tournament):
    """Return the round name the API uses for this tournament id, or None."""
    for name in _candidate_round_names(tournament):
        if _league_name_matches_id(name, tournament_id):
            return name
    return None


def resolve_league_round(tournament_value, date_closed, tournament):
    """Return the Round for the API's tournament value, creating it if needed.

    The API now reports the tournament by its numeric id, which has to be
    matched to a round name (e.g. 27 -> LH04) by probing the API's name filter.
    Once matched, the id is stored on the round so later games skip the probe.
    """
    if not tournament_value:
        return None

    tournament_value = str(tournament_value)

    # Legacy format: the round name itself
    if not tournament_value.isdigit():
        return get_game_round(date_closed=date_closed, round_name=tournament_value, tournament=tournament)

    mapped_round = _league_rounds(tournament).filter(league_tournament_id=tournament_value).first()
    if mapped_round:
        return mapped_round

    # Checked after the mapped lookup so a round mapped in admin applies right away
    cache_key = _unresolved_cache_key(tournament_value)
    if cache.get(cache_key):
        raise UnresolvedLeagueTournament(tournament_value)

    round_name = find_league_round_name(tournament_value, tournament)
    if not round_name:
        cache.set(cache_key, True, UNRESOLVED_CACHE_TIMEOUT)
        raise UnresolvedLeagueTournament(tournament_value)

    game_round = get_game_round(date_closed=date_closed, round_name=round_name, tournament=tournament)
    game_round.league_tournament_id = tournament_value
    game_round.save(update_fields=['league_tournament_id'])
    return game_round


def extract_round_prefix(round_name: str) -> str:
    """Extract the non-numeric prefix from a round name.
    Examples: 'M04' -> 'M', 'A03' -> 'A', 'LH01' -> 'LH'
    """
    match = re.match(r'^([A-Za-z]+)', round_name)
    return match.group(1) if match else round_name


def get_game_round(date_closed: datetime, round_name: str, tournament: Tournament):
    # A bare number is an API tournament id, not a round name — never create a stage for it
    if round_name.isdigit():
        raise UnresolvedLeagueTournament(round_name)

    # Add 5 days to avoid edge-case month rollover issues if the first game is showing on the previous month
    adjusted_date = date_closed + timedelta(days=5)
    # Start day of League
    first_of_month = adjusted_date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # Add 3 months
    three_months_later = first_of_month + relativedelta.relativedelta(months=3)
    # Subtract one day to get the last day of the second month
    end_of_target_month = three_months_later - timedelta(days=1)

    prefix = extract_round_prefix(round_name)

    # 1. Check all stages for an existing round with this name
    existing_round = Round.objects.filter(
        name=round_name, stage__tournament=tournament
    ).first()
    if existing_round:
        return existing_round

    # 2. Find a stage that has rounds with the same prefix
    matching_stage = find_prefix_stage(prefix, tournament)

    if matching_stage:
        new_round = Round.objects.create(
            name=round_name,
            stage=matching_stage,
            tournament=tournament,
            round_number=matching_stage.rounds.count() + 1,
            start_date=first_of_month.date(),
            end_date=end_of_target_month.date(),
            game_threshold=25,
        )
        return new_round

    # 3. No matching stage — create a new stage with the prefix as its name
    highest_order = tournament.stages.aggregate(
        max_order=Max('order')
    )['max_order'] or 0

    new_stage = Stage.objects.create(
        tournament=tournament,
        name=prefix,
        order=highest_order + 1,
        status=CompetitionStatus.ACTIVE,
        game_threshold=25,
        start_date=first_of_month.date(),
    )

    new_round = Round.objects.create(
        name=round_name,
        stage=new_stage,
        tournament=tournament,
        round_number=1,
        start_date=first_of_month.date(),
        end_date=end_of_target_month.date(),
        game_threshold=25,
    )

    return new_round


def find_prefix_stage(prefix, tournament):
    """The latest stage holding rounds in this prefix's series (e.g. 'LH' -> LH01, LH02)."""
    return Stage.objects.filter(
        tournament=tournament,
        rounds__name__regex=rf'^{re.escape(prefix)}\d'
    ).distinct().order_by('-order').first()


MATCH_API_URL = "https://rootleague.pliskin.dev/api/match/"
PLAYER_API_URL = "https://rootleague.pliskin.dev/api/player/"
_API_HEADERS = (
    {'Authorization': f'Token {settings.RDL_API_TOKEN}'}
    if getattr(settings, 'RDL_API_TOKEN', '') else {}
)


def sanitize_discord(value):
    """Coerce an arbitrary handle into a valid discord value: lowercase, then
    drop every character that isn't a letter, number, underscore, or period —
    the same character set PlayerCreateForm.clean_discord() enforces. Returns
    the cleaned string, or None if nothing usable remains (so callers can fall
    back to another value)."""
    if not value:
        return None
    cleaned = re.sub(r'[^a-z0-9_.]', '', value.lower())
    return cleaned or None


def fetch_api_discord_name(player_id):
    """Return the discord_name for an API player id via /api/player/<id>/, or
    None on any miss/error. Best-effort: a lookup failure must never break the
    import, so all exceptions are swallowed."""
    if not player_id:
        return None
    try:
        response = requests.get(
            f'{PLAYER_API_URL}{player_id}/',
            headers=_API_HEADERS, timeout=10,
        )
        response.raise_for_status()
        return response.json().get('discord_name')
    except (requests.RequestException, ValueError):
        return None


def create_efforts_from_api(game, participants):
    """Create Effort objects from API participants data."""
    
    # First pass: create a lookup dict of player -> faction for coalition matching
    player_faction_lookup = {}
    for participant in participants:
        faction_key = participant['faction']
        if faction_key in VAGABOND_MAP:
            # For vagabonds, store the "Vagabond" faction
            faction = Faction.objects.filter(title='Vagabond').first()
        elif faction_key in FACTION_MAP:
            faction_name = FACTION_MAP[faction_key]
            faction = Faction.objects.filter(title=faction_name).first() if faction_name else None
        else:
            faction = None
        
        player_faction_lookup[participant['player']] = faction

    # Second pass: Create efforts
    for participant in participants:
        # Get player identifier from API
        full_player_string = participant['player']  # e.g., "MrMirz+1445"


        parts = full_player_string.split('+', 1)

        player_without_number = parts[0] # e.g., "MrMirz"
        player_number = parts[1] if len(parts) > 1 else "0000"
        standard_player_number = str(player_number).zfill(4)
        standard_player_string = f'{player_without_number}+{standard_player_number}'
        
        player = Profile.objects.filter(rdl_cannonical_dwd__exact=full_player_string).first()

        # 0. Lookup with standardized player string
        if not player:
            player = Profile.objects.filter(dwd__iexact=standard_player_string).first()

        # 1. Non-standardized match on dwd field
        if not player:
            player = Profile.objects.filter(dwd__iexact=full_player_string).first()
            if player:
                player.dwd = standard_player_string
                player.save()

        # 2. Match dwd without the +number and update
        if not player:
            player = Profile.objects.filter(dwd__iexact=player_without_number).first()
            if player:
                player.dwd = standard_player_string
                player.save()
    
        # 3. Match discord without the +number and update
        if not player:
            player = Profile.objects.filter(discord__iexact=player_without_number, dwd__isnull=True).first()
            if player:
                player.dwd = standard_player_string
                player.save()

        # Real discord_name from the player API (looked up by the participant's
        # player_id), sanitized to the valid discord charset. Only fetched when
        # nothing above matched.
        api_discord = None
        if not player:
            api_discord = sanitize_discord(
                fetch_api_discord_name(participant.get('player_id'))
            )

        # 3b. Match the real discord handle. Discord handles are unique, so a
        # profile holding it is this person; link it like step 3. A profile that
        # already has a different dwd may be another RDL account, so it is left
        # to step 4 (and the notification) instead.
        if not player and api_discord:
            player = Profile.objects.filter(discord__iexact=api_discord, dwd__isnull=True).first()
            if player:
                player.dwd = standard_player_string
                player.save()

        # 4. Create new profile if no match found
        if not player:
            # Fall back to the name parsed from the player string when the API
            # has no usable value — we always need *a* discord.
            preferred_discord = api_discord or player_without_number.lower()

            existing = Profile.objects.filter(discord__iexact=preferred_discord).first()
            if existing:
                # Preferred handle is taken; disambiguate with the full string
                # (sanitized so it stays a valid discord value, e.g. "mrmirz4412").
                disambiguated = sanitize_discord(full_player_string) or full_player_string.lower()
                player, created = Profile.objects.get_or_create(
                    discord=disambiguated,
                    defaults={
                        'dwd': standard_player_string,
                        'rdl_cannonical_dwd': full_player_string,
                    }
                )
                if created:
                    # on_commit: callers run inside transaction.atomic(), and a
                    # game that fails later rolls this profile back -- the
                    # message must only go out if the profile really exists.
                    message = (f'New RDL user {player} added (discord '
                               f'"{preferred_discord}" already belongs to {existing}).')
                    transaction.on_commit(
                        lambda: send_discord_message_task.delay(message, 'user_updates')
                    )
            else:
                player, created = Profile.objects.get_or_create(
                    discord=preferred_discord,
                    defaults={
                        'dwd': standard_player_string,
                        'rdl_cannonical_dwd': full_player_string,
                    }
                )

        # Backfill the canonical value for existing matches. rdl_cannonical_dwd
        # is unique, so only write it when no other profile already owns this
        # exact value — otherwise the save would raise IntegrityError and abort
        # the whole import.
        if not player.rdl_cannonical_dwd:
            already_taken = Profile.objects.filter(
                rdl_cannonical_dwd__exact=full_player_string
            ).exclude(pk=player.pk).exists()
            if not already_taken:
                player.rdl_cannonical_dwd = full_player_string
                player.save()

        # Determine if this is a faction or vagabond
        faction_key = participant['faction']
        faction = None
        vagabond = None
        
        if faction_key in VAGABOND_MAP:
            # Map Vagabond and set Vagabond as faction
            vagabond_name = VAGABOND_MAP[faction_key]
            vagabond = Vagabond.objects.filter(title=vagabond_name).first()
            # Also set faction to "Vagabond"
            faction = Faction.objects.filter(title='Vagabond').first()
        elif faction_key in FACTION_MAP:
            # Map Faction
            faction_name = FACTION_MAP[faction_key]
            if faction_name:
                faction = Faction.objects.filter(title=faction_name).first()
        
        # Handle coalition
        coalition_with = None
        if participant.get('coalition'):
            coalition_player = participant['coalition']
            coalition_with = player_faction_lookup.get(coalition_player)
        

        # Determine if winner
        is_winner = float(participant.get('tournament_score') or 0) > 0
        
        # Get score, handle null values
        score = participant.get('game_score')
        if score is not None:
            score = int(score)
        else:
            score = None

        # Get dominance if applicable
        dominance = None
        if participant.get('dominance'):
            dominance_map = {
                'fox': Effort.DominanceChoices.FOX,
                'rabbit': Effort.DominanceChoices.RABBIT,
                'mouse': Effort.DominanceChoices.MOUSE,
                'bird': Effort.DominanceChoices.BIRD,
            }
            dominance = dominance_map.get(participant['dominance'].lower())
        
        status = StatusChoices.STABLE

        # Create the effort
        Effort.objects.create(
            seat=participant.get('turn_order'),
            player=player,
            faction=faction,
            vagabond=vagabond,
            coalition_with=coalition_with,
            dominance=dominance,
            win=is_winner,
            score=score,
            game=game,
            faction_status=status,
        )
