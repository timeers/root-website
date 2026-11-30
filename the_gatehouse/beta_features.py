"""The features in beta, as shown to testers on the Beta Features page (/beta/).

Every beta gate belongs to an entry here:
  * a URL whose view uses tester_required / tester_onboard_required -> url_names
  * a BETA_COMMAND_VARIANTS key (the_databot/services/discord_commands.py) -> commands
  * a template with an {% if user.profile.tester %} block -> templates

Add the entry when the feature ships to testers; delete it (or the part that's
gone) when the feature goes public. BetaRegistryTests (the_gatehouse/tests.py)
fails in both directions: a gate no entry claims, or a claim whose gate is gone.
"""
from dataclasses import dataclass

from django.urls import NoReverseMatch, reverse


@dataclass(frozen=True)
class BetaFeature:
    key: str                    # stable slug: the card's id, for #anchors
    title: str
    area: str                   # an AREAS key: the chip and the filter
    icon: str                   # Bootstrap icon name, without 'bi-'
    stage: str                  # a STAGES key: the status pill
    summary: str
    try_this: tuple = ()        # short "things to try" bullets
    url_name: str | None = None # the feature's page; None when there isn't one
    link_label: str = 'Open'
    where: str = ''             # how to find it when there's no page to link
    featured: bool = False      # the wide card at the top of the grid
    # What this feature gates (see the module docstring)
    url_names: tuple = ()
    commands: tuple = ()
    templates: tuple = ()


# 'icon' is a Bootstrap icon name; 'mask' instead names an .icon-mask class
# (main.css) for a logo drawn in the text colour, like the Forge's.
AREAS = {
    'forge': {'label': 'The Forge', 'mask': 'icon-forge'},
    'keep': {'label': 'The Keep', 'icon': 'archive'},
    'databot': {'label': 'Databot', 'icon': 'discord'},
    'stats': {'label': 'Statistics', 'icon': 'bar-chart-line'},
}

STAGES = {
    'new': {'label': 'Developing'},
    'testing': {'label': 'Testing'},
    'tuning': {'label': 'Tuning'},
}


BETA_FEATURES = (
    BetaFeature(
        key='map-builder',
        title='Map Builder',
        area='forge',
        icon='map',
        stage='tuning',
        featured=True,
        summary=(
            'Build a Root map from scratch: place clearings, draw paths, rivers, lakes and '
            'oceans, scatter forests and buildings, then export it for print or Tabletop '
            'Simulator with a generated setup card.'
        ),
        try_this=(
            'Upload board art, or go without and print on a grey board',
            'Drag between clearings to draw paths and rivers; drag a path to bend it',
            'Make a map with a lake or two as well as coastal oceans to see if the setup card renders correctly',
            'Write setup rules for special paths on the Rules step',
            'Download the PDF, image or TTS file from the map page',
            'Try out the map in TTS to see if the snap points are correct, clearing markers, items and ruins spawn correctly',
        ),
        url_name='forge-map-list',
        link_label='Open My Maps',
        url_names=(
            'forge-map-list', 'forge-map-create', 'forge-map-detail', 'forge-map-builder',
            'forge-map-art', 'forge-map-pdf', 'forge-map-webp', 'forge-map-tts',
            'forge-map-setup-card', 'forge-map-setup-card-render',
            'forge-map-submit', 'forge-map-link', 'forge-map-unlink', 'forge-map-sync',
        ),
    ),
    BetaFeature(
        key='card-builder',
        title='Card Builder',
        area='forge',
        icon='postcard',
        stage='testing',
        summary=(
            'Design card fronts right on the card, step by step (Layout, Text, Review), '
            'for deck cards in the Keep and cards in the Forge.'
        ),
        try_this=(
            'This feature will let you create a deck from scratch. Currently it is hooked up to edit cards page. '
            'Make a new card with "Add Card" on a deck, and pick a Card Builder template',
            'Press "Edit" on a card and pick a template to rebuild it in the Card Builder',
            'On Layout, click the suit circle, the crafting cost bar and the art box on the card itself',
            'On Text, type the title and the effect straight onto the card, with icons from the toolbar',
        ),
        where='Open a deck in the Keep or the Forge, then use its Add Card button or a card\'s Edit button.',
        url_names=(
            'card-builder', 'card-builder-new', 'card-builder-start', 'card-builder-image',
            'card-builder-image-remove',
            'forge-card-builder', 'forge-card-builder-new', 'forge-card-builder-start', 'forge-card-builder-image',
            'forge-card-builder-image-remove',
        ),
        templates=(
            'the_keep/deckgroup/detail.html',
            'the_keep/deckgroup/partials/deck_editing.html',
            'the_keep/deckgroup/partials/card_row.html',
            'the_forge/forged_deckgroup_detail.html',
            'the_forge/partials/forged_card_row.html',
        ),
    ),
    BetaFeature(
        key='tts-library',
        title='TTS Library',
        area='forge',
        icon='pc-display',
        stage='testing',
        featured=True,
        summary=(
            'The TTS Library is an experimental proof of concept Tabletop Simulator object. '
            'In TTS it lists all the objects from the Database with json so that they can be easily played without saving other objects. '
            'Users will submit a Forge faction or map to be listed in the Tabletop Simulator Library. '
            'An admin reviews it, and once listed, later TTS exports update the listed version.'
        ),
        try_this=(
            'Download the Library object, put it in Tabletop Simulator\'s Saved Objects folder, '
            'and search the library from Tabletop Simulator',
            'Submit a finished faction or map from the "Add to the TTS Library" section of its Forge page',
            'Withdraw a submission, or resubmit one that wasn\'t approved',
        ),
        url_name='api-tts-loader-object',
        link_label='Download the Library object',
        templates=(
            'the_forge/forgedfaction_detail.html',
            'the_forge/map_detail.html',
        ),
    ),
    BetaFeature(
        key='schedule-beta',
        title='/schedule-beta polls',
        area='databot',
        icon='calendar-week',
        stage='tuning',
        summary=(
            'Scheduling polls that can offer alternative times to vote on, as a /schedule-beta '
            'command running beside the regular /schedule. Only in the beta test server.'
        ),
        try_this=(
            'Run /schedule-beta poll in the beta test server',
            'Add alternative times for players to vote on',
        ),
        url_name='databot-info',
        link_label='About the Databot',
        commands=('schedule',),
    ),
)


def resolve_beta_features():
    """BETA_FEATURES as dicts for the page: each with its link resolved (None if
    its URL name no longer resolves) and its area and stage looked up."""
    features = []
    for feature in BETA_FEATURES:
        try:
            url = reverse(feature.url_name) if feature.url_name else None
        except NoReverseMatch:
            url = None
        features.append({
            **feature.__dict__,
            'url': url,
            'area_info': AREAS[feature.area],
            'stage_info': STAGES[feature.stage],
        })
    return features
