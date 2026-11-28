"""Forge maps (ForgedMap) published as keep Maps.

What's published is always the last *rendered* map: the generated image and
the layout it was rendered from (ForgedMap.rendered_builder), saved together by
refresh_map_image. The live layout (tts_builder) can be ahead of the image
while the designer works; that's only published after the next Complete."""
import hashlib
import json
from types import SimpleNamespace

from django import forms

from the_keep.forms import MapCreateForm
from the_keep.models import Map, Post
from the_keep.services.tts_map import (apply_builder_counts, build_map_tts_json, check_builder,
                                       clean_builder_state, layout_counts)

from .base import Publisher, Requirement, SyncField, require_thread_link

# A keep post's title is at most this long (Post.title), so a map's name must be too.
MAX_TITLE = Post._meta.get_field('title').max_length


def forged_map_of(forged):
    from ..models import ForgedMap
    try:
        return forged.forged_map
    except ForgedMap.DoesNotExist:
        return None


def rendered(forged):
    """(forged_map, the layout its image was rendered from), or (map, None)
    while there's no rendered map yet."""
    forged_map = forged_map_of(forged)
    if forged_map is None or not forged_map.image_preview or not forged_map.rendered_builder:
        return forged_map, None
    return forged_map, forged_map.rendered_builder


def rendered_errors(state):
    """The builder's errors for a rendered layout (the Forge's rules: at least
    one building slot and one ruin)."""
    stand_in = SimpleNamespace(fixed_clearings=bool(state.get('fixed')))
    errors, _warnings = check_builder(stand_in, state, require_buildings=True)
    return errors


def _count(field):
    def source(forged):
        _forged_map, state = rendered(forged)
        # .get: river_clearings is only counted once the Paths step was reached.
        return layout_counts(state).get(field) if state else None
    return source


def _fixed(forged):
    _forged_map, state = rendered(forged)
    return bool(state.get('fixed')) if state else None


def _layout(forged):
    _forged_map, state = rendered(forged)
    return clean_builder_state(state) if state else None


def _layout_in_sync(forged, current, proposed):
    return clean_builder_state(current or {}) == proposed


def _image(forged):
    forged_map, state = rendered(forged)
    return forged_map.image_preview if state else None


def _image_version(forged):
    forged_map = forged_map_of(forged)
    return (forged_map.preview_version or 0) if forged_map else 0


# ── The setup card (the_keep/services/map_setup_card.py) ──
# One row: the front, the back and the card's text always move together. It's
# in sync when the keep Map's stamp (card_fingerprint) is this card's, not by
# version: a keep Map with its own card can have any version, so comparing them
# could hide the Forge's card, and leaving the row unticked keeps the keep
# Map's own card and back.
def _card(forged):
    forged_map, state = rendered(forged)
    return forged_map.card_image if state and forged_map.card_image else None


def _card_version(forged):
    forged_map = forged_map_of(forged)
    return (forged_map.card_image_version or 0) if forged_map else 0


def _card_in_sync(forged, current, proposed):
    from .diff import sync_target
    forged_map = forged_map_of(forged)
    return bool(current) and getattr(sync_target(forged), 'card_fingerprint', None) == forged_map.card_fingerprint


def _card_applied(forged):
    """After the front is copied: the back (or none), and on a keep Map the
    card's text and stamp."""
    from ..services.upload_paths import copy_image_field
    from .diff import sync_mode, sync_target
    forged_map, target = forged_map_of(forged), sync_target(forged)
    prefix = 'translated_' if sync_mode(forged) == 'translation' else ''
    back = f'{prefix}card_2_image'
    if forged_map.card_2_image:
        setattr(target, back, copy_image_field(forged_map.card_2_image))
        setattr(target, f'{back}_version', forged_map.card_2_image_version or 0)
    elif getattr(target, back):
        if prefix:
            getattr(target, back).delete(save=False)
        setattr(target, back, None)     # (a keep post's save deletes the old file)
    if not prefix:
        target.map_card = forged_map.map_card
        target.card_fingerprint = forged_map.card_fingerprint
    target.save()


def _translation_card_in_sync(forged, current, proposed):
    """A translation has no stamp: its front's version, and its back matching
    whether the Forge card has one."""
    target_version = getattr(_translation(forged), 'translated_card_image_version', 0) or 0
    forged_map = forged_map_of(forged)
    has_back = bool(getattr(_translation(forged), 'translated_card_2_image', None))
    return bool(current) and _card_version(forged) <= target_version and has_back == bool(forged_map.card_2_image)


def _translation(forged):
    from .diff import sync_target
    return sync_target(forged)


class MapSubmitForm(MapCreateForm):
    """Submit a Forge map as a new keep Map. The name, language and the counts
    come from the map (its rendered layout) and are shown read-only; the
    designer adds the lore, description, links, what it's based on, its
    version and artist."""

    EDITABLE_FIELDS = {
        'lore', 'description', 'ww_link', 'bgg_link', 'tts_link', 'wr_link', 'fr_link',
        'pnp_link', 'stl_link', 'based_on', 'version', 'artist', 'river_clearings',
    }
    # The link rule is require_thread_link's (clean), not PostCreateForm's.
    require_post_links = False
    OPTIONAL_LINK_FIELDS = ('bgg_link', 'tts_link', 'wr_link', 'fr_link', 'pnp_link', 'stl_link')

    def __init__(self, *args, forged=None, **kwargs):
        if forged is None:
            raise ValueError('MapSubmitForm requires forged')
        self.forged = forged
        forged_map, state = rendered(forged)
        counts = layout_counts(state) if state else {}
        initial = kwargs.setdefault('initial', {})
        initial.setdefault('title', forged.faction_name)
        initial.setdefault('language', forged.language_id)
        if state:
            initial.update(counts)
            initial['fixed_clearings'] = bool(state.get('fixed'))
        super().__init__(*args, **kwargs)

        # PostCreateForm sets the language from the user's profile: use the map's.
        if 'language' in self.fields and forged.language_id:
            self.fields['language'].initial = forged.language_id

        # Not on this page: images come from the map, and the rest can be set
        # on the published Map later, as for any post (and as Forge factions do).
        for name in ('board_image', 'card_image', 'card_2_image', 'picture', 'small_icon',
                     'designer', 'co_designers', 'co_designers_can_edit', 'moderators', 'official',
                     'in_root_digital', 'expansion', 'status', 'art_by_kyle_ferrin', 'ai_generated_art',
                     'rootjam_link', 'leder_games_link'):
            self.fields.pop(name, None)

        # Every link is optional on its own: clean() requires a thread on one
        # of Woodland Warriors, French Root or Board Game Geek.
        for name in ('ww_link',) + self.OPTIONAL_LINK_FIELDS:
            if name in self.fields:
                self.fields[name].required = False

        # Everything else is the map's own, shown but not editable. Django
        # still validates these against their initial values, which a
        # completed map always satisfies (the Forge builder requires a clearing,
        # a building slot and a ruin).
        for name, field in self.fields.items():
            if name not in self.EDITABLE_FIELDS:
                field.disabled = True
        # River clearings come from the map's rivers once its Paths step has
        # been reached; older maps (no Paths step yet) still enter them here.
        if 'river_clearings' in counts and 'river_clearings' in self.fields:
            self.fields['river_clearings'].disabled = True

        # The details card's inputs (map_submit.html).
        details = {
            'lore': ('Lore', {'rows': 3, 'placeholder': 'Thematic text for your map.'}),
            'description': ('How to Play', {'rows': 4, 'placeholder': 'Special instructions or details about how to setup or play on this map.'}),
            'version': ('Version', {'placeholder': 'e.g. 1.0'}),
            'river_clearings': ('River Clearings', {'min': 0, 'placeholder': '0'}),
            'based_on': ('Based On', {}),
            'artist': ('Artist', {}),
        }
        for name, (label, attrs) in details.items():
            field = self.fields.get(name)
            if field is None:
                continue
            field.label = label
            field.help_text = ''
            css = 'form-select' if name in ('based_on', 'artist') else 'form-control'
            field.widget.attrs.update({'class': css, **attrs})

    def clean(self):
        cleaned = super().clean()
        require_thread_link(self, cleaned)
        return cleaned


class MapPublisher(Publisher):
    components = (Post.ComponentChoices.MAP,)
    keep_model = Map
    noun = 'Map'
    detail_url_name = 'forge-map-detail'
    submit_url_name = 'forge-map-submit'
    link_url_name = 'forge-map-link'
    unlink_url_name = 'forge-map-unlink'
    sync_url_name = 'forge-map-sync'
    submit_template = 'the_forge/map_submit.html'
    # The keep TTS JSON is built from the keep's board image and layout (the
    # layout goes with every sync: always_sync).
    tts_forced_fields = ('board_image',)

    # ── Forge side ──────────────────────────────────────────────────────────
    # refresh: nothing. Only the builder's Complete (or a download) renders a
    # map, so publishing never renders and never waits for the renderer.

    def name_problem(self, forged):
        # The builder holds a name to the keep post title's length; one from
        # before that (or set some other way) may be longer.
        if not 0 < len(forged.faction_name or '') <= MAX_TITLE:
            return f'Keep the name to {MAX_TITLE} characters (rename it on the Start step).'
        return None

    def prerequisites(self, forged):
        forged_map, state = rendered(forged)
        has_art = bool(forged_map and forged_map.art)
        reqs = [
            # (Its name: the publish card's Unique Name row, with name_problem.)
            # Art is optional for building and printing a map (a grey board),
            # but a map submitted to the Root Database needs its own.
            Requirement('Original Art', has_art, None if has_art else
                        "Upload your map's art on the builder's Start step."),
        ]
        if state is None:
            reqs.append(Requirement('Completed Map', False,
                                    'Finish the map in the builder and click Complete.'))
        else:
            # Completed: the map, and its setup card up to date with it.
            # Publishing never renders: an out-of-date card (after a rename,
            # new rules saved from the builder, say) is re-rendered from the
            # map's page first. The warning says which needs doing.
            errors = rendered_errors(state)
            if not errors and forged_map.card_stale:
                errors = ["Your setup card is out of date: re-render it from the map's page."]
            reqs.append(Requirement('Completed Map', not errors, ' '.join(errors) or None))
        return reqs

    def pending_note(self, forged):
        """Shown on the publish card when the map has changes that aren't
        rendered yet (so they won't be published)."""
        forged_map = forged_map_of(forged)
        if forged_map and forged_map.rendered_builder and forged_map.preview_stale:
            return "You have changes that haven't been completed yet: click Complete in the builder to publish them."
        return None

    def sync_blocked(self, forged):
        _forged_map, state = rendered(forged)
        if state is None:
            return 'Complete the map in the builder first.'
        errors = rendered_errors(state)
        return ('Fix the map in the builder first: ' + ' '.join(errors)) if errors else None

    # ── Submit ──────────────────────────────────────────────────────────────
    def submit_form(self, forged, user, data=None, files=None):
        if data is None:
            return MapSubmitForm(forged=forged, user=user)
        return MapSubmitForm(data, files, forged=forged, user=user)

    def submit_images(self, forged):
        forged_map, state = rendered(forged)
        if not state:
            return {}
        images = {'board_image': (forged_map.image_preview, forged_map.preview_version or 0)}
        if forged_map.card_image:
            images['card_image'] = (forged_map.card_image, forged_map.card_image_version or 0)
            if forged_map.card_2_image:
                images['card_2_image'] = (forged_map.card_2_image, forged_map.card_2_image_version or 0)
        return images

    def after_submit(self, forged, post, profile):
        """The new Map gets the map's layout and counts (the form already set
        the counts; apply_builder_counts is the keep builder's own writer), then
        its Tabletop Simulator JSON, built on its own (keep) board image."""
        forged_map, state = rendered(forged)
        layout = clean_builder_state(state)
        # The setup card's text and stamp go with its images (submit_images).
        card = {'map_card': forged_map.map_card, 'card_fingerprint': forged_map.card_fingerprint} \
            if forged_map.card_image else {}
        Map.objects.filter(pk=post.pk).update(tts_builder=layout, **card)
        post.tts_builder = layout
        for name, value in card.items():
            setattr(post, name, value)
        apply_builder_counts(post, layout)
        from .tts import store_keep_tts
        store_keep_tts(forged, self, post, profile)

    def submit_context(self, forged, form):
        forged_map, state = rendered(forged)
        from .base import link_context
        return {'forged_map': forged_map, 'counts': layout_counts(state) if state else {}, **link_context()}

    # ── Sync ────────────────────────────────────────────────────────────────
    def post_fields(self, forged):
        return [
            SyncField('board_image', 'Map Image', _image, kind='image',
                      version=_image_version, keep_version_attr='board_image_version'),
            SyncField('clearings', 'Clearings', _count('clearings'), kind='int'),
            SyncField('building_slots', 'Building Slots', _count('building_slots'), kind='int'),
            SyncField('ruins', 'Ruins', _count('ruins'), kind='int'),
            SyncField('forests', 'Forests', _count('forests'), kind='int'),
            SyncField('river_clearings', 'River Clearings', _count('river_clearings'), kind='int'),
            SyncField('fixed_clearings', 'Fixed Clearing Suits', _fixed, kind='bool'),
            SyncField('card_image', 'Setup Card', _card, kind='image', version=_card_version,
                      keep_version_attr='card_image_version', in_sync=_card_in_sync, on_applied=_card_applied),
        ]

    def always_sync(self, forged, target):
        """The layout isn't a row: it goes with every sync. (A layout change
        always comes with a new map image, so there's always a row to sync it
        with.)"""
        layout = _layout(forged)
        if layout is not None and not _layout_in_sync(forged, target.tts_builder, layout):
            Map.objects.filter(pk=target.pk).update(tts_builder=layout)
            target.tts_builder = layout

    def translation_fields(self, forged):
        return [SyncField('translated_board_image', 'Map Image (translation)', _image, kind='image',
                          version=_image_version, keep_version_attr='translated_board_image_version'),
                SyncField('translated_card_image', 'Setup Card (translation)', _card, kind='image',
                          version=_card_version, keep_version_attr='translated_card_image_version',
                          in_sync=_translation_card_in_sync, on_applied=_card_applied)]

    def tts_fingerprint(self, forged):
        forged_map, state = rendered(forged)
        payload = {'image': forged_map.preview_version if forged_map else 0, 'layout': state}
        if forged_map and forged_map.card_image:
            # The TTS JSON's setup card: only its being there (and having a
            # back) changes the JSON; its images' URLs never change.
            payload['card'] = [True, bool(forged_map.card_2_image)]
        return hashlib.md5(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()

    def tts_plan(self, forged, diff_rows, extras):
        from the_keep.utils import tts_json_hash
        if not forged.published_post_id or rendered(forged)[1] is None:
            return None
        keep_map = forged.published_keep_post
        stale_count = sum(1 for row in diff_rows if row[0] in self.tts_forced_fields and not row[5])
        keep_json = keep_map.tts_json
        json_matches = bool(keep_json) and tts_json_hash(keep_json) == forged.tts_synced_hash
        source_matches = self.tts_fingerprint(forged) == forged.tts_source_fingerprint
        return {
            'in_sync': json_matches and source_matches and stale_count == 0,
            'keep_object_count': len(keep_json.get('ObjectStates', [])) if isinstance(keep_json, dict) else 0,
            'keep_replaced': bool(keep_json) and not json_matches,
            'forge_changed': not source_matches,
            'stale_count': stale_count,
        }

    def build_keep_tts(self, forged, target):
        keep_map = Map.objects.get(pk=target.pk)
        if not keep_map.board_image or not keep_map.tts_builder:
            return None, "the Map has no board image or layout yet."
        errors, _warnings = check_builder(keep_map, keep_map.tts_builder)
        if errors:
            return None, ' '.join(errors)
        return build_map_tts_json(keep_map, keep_map.tts_builder), None
