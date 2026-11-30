import json
import colorsys
import shutil
import tempfile
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from the_gatehouse.models import Profile

from .models import (
    ForgedFaction, FactionSheet, ContentBox, PhaseStep, FactionBack, SetupCard,
    Piece, ForgedDeckGroup, ForgedCardDeck, ForgedCard, CharacterImage,
)
from .services.clone import clone_forged_faction
from .services.clone_flag import clone_in_progress
from . import pdf_engine
from .pdf_cache import fingerprint_back
from .pdf_engine import (
    BACK_BG_SCREEN_OPACITY, BACK_INK_MAX_DARKEN_RATIO, BACK_INK_MIN_CONTRAST,
    _contrast_ratio, _ink_for_wash, _mix_hex,
)


def _rgb01(hex_color):
    """Hex -> (r, g, b) floats, for the hue/saturation assertions below."""
    h = hex_color.lstrip('#')
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


# Smallest valid PNG (1x1) so ImageField validation passes.
_PNG_1x1 = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08'
    b'\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00'
    b'\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
)


def _png(name):
    return SimpleUploadedFile(name, _PNG_1x1, content_type='image/png')


_MEDIA = tempfile.mkdtemp(prefix='forge-clone-test-')


@override_settings(MEDIA_ROOT=_MEDIA)
class CloneForgedFactionTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.designer = Profile.objects.create(discord='designer')
        self.source = ForgedFaction.objects.create(
            designer=self.designer, faction_name='Original',
            published_post=None,
        )
        sheet = FactionSheet.objects.create(
            faction=self.source, snap_points=[{'x': 1, 'y': 2}],
        )
        box = ContentBox.objects.create(sheet=sheet, order=0, title='Box')
        # PhaseStep reachable via BOTH sheet and content_box (the dual-FK node).
        PhaseStep.objects.create(sheet=sheet, content_box=box, phase='birdsong', number=1)
        CharacterImage.objects.create(sheet=sheet, order=0, image=_png('char.png'))

        FactionBack.objects.create(faction=self.source)
        SetupCard.objects.create(faction=self.source)

        # A non-card piece (building) with NO deck_group — exercises the reverse
        # O2O accessor that raises RelatedObjectDoesNotExist when absent.
        Piece.objects.create(
            faction=self.source, type='B', quantity=3, name='Keep',
            small_icon=_png('bldg.png'),
        )

        # Card piece with a quantity intentionally HIGHER than its real card
        # count, and non-zero image versions — the reconcile pass must preserve
        # both against the save()/signal recompute.
        self.piece = Piece.objects.create(
            faction=self.source, type='C', quantity=20,
            small_icon=_png('icon.png'), back_image=_png('back.png'),
        )
        group = ForgedDeckGroup.objects.create(piece=self.piece, name='Deck')
        ForgedCardDeck.objects.create(group=group, deck_index=0)
        self.card_a = ForgedCard.objects.create(group=group, name='A', front_image=_png('a.png'), order=7, tags=['x'])
        self.card_b = ForgedCard.objects.create(group=group, name='B', front_image=_png('b.png'), order=9, tags=['y'])
        # Several save()/signals recompute values on create: ForgedCard.save
        # reassigns order to max+1, and _bubble_forged_card forces the piece
        # quantity to the live card count. Force divergent stored values via
        # .update() (bypassing those) so the clone's reconcile pass is actually
        # exercised — the copy must reproduce the SOURCE's stored values, not the
        # recomputed ones.
        Piece.objects.filter(pk=self.piece.pk).update(quantity=20, front_version=3, back_version=5)
        ForgedCard.objects.filter(pk=self.card_a.pk).update(order=7)
        ForgedCard.objects.filter(pk=self.card_b.pk).update(order=9)
        self.piece.refresh_from_db()

    def _model_counts(self):
        return {
            M: M.objects.count() for M in (
                ForgedFaction, FactionSheet, ContentBox, PhaseStep, CharacterImage,
                FactionBack, SetupCard, Piece, ForgedDeckGroup, ForgedCardDeck, ForgedCard,
            )
        }

    def test_row_counts_double(self):
        before = self._model_counts()
        clone_forged_faction(self.source)
        after = self._model_counts()
        for M, count in before.items():
            self.assertEqual(after[M], count * 2, f'{M.__name__} not duplicated')

    def test_copy_is_independent_faction(self):
        copy = clone_forged_faction(self.source)
        self.assertNotEqual(copy.pk, self.source.pk)
        self.assertEqual(copy.faction_name, 'Original (Copy)')
        self.assertTrue(copy.slug)
        self.assertNotEqual(copy.slug, self.source.slug)
        self.assertEqual(copy.designer_id, self.source.designer_id)
        self.assertIsNone(copy.published_post_id)
        self.assertIsNone(copy.published_translation_id)

    def test_images_are_copied_not_shared(self):
        copy = clone_forged_faction(self.source)
        src_icon = self.source.pieces.get(type='C').small_icon.name
        copy_icon = copy.pieces.get(type='C').small_icon.name
        self.assertTrue(src_icon and copy_icon)
        self.assertNotEqual(src_icon, copy_icon)
        # Source file untouched; copy lives under the copy's slug folder.
        self.assertTrue(self.source.pieces.get(type='C').small_icon.storage.exists(src_icon))
        self.assertIn(copy.slug, copy_icon)

    def test_json_not_shared(self):
        copy = clone_forged_faction(self.source)
        copy_sheet = copy.faction_sheet
        copy_sheet.snap_points.append({'x': 99, 'y': 99})
        copy_sheet.save()
        self.source.faction_sheet.refresh_from_db()
        self.assertEqual(len(self.source.faction_sheet.snap_points), 1)

    def test_scalars_reconciled(self):
        copy = clone_forged_faction(self.source)
        copy_piece = copy.pieces.get(type='C')
        # quantity preserved (not shrunk to the 2-card live count by the signal)
        self.assertEqual(copy_piece.quantity, 20)
        self.assertEqual(copy_piece.front_version, 3)
        self.assertEqual(copy_piece.back_version, 5)
        # card order preserved (not reassigned to max+1 by ForgedCard.save)
        orders = sorted(copy_piece.deck_group.cards.values_list('order', flat=True))
        self.assertEqual(orders, [7, 9])

    def test_dual_fk_node_points_at_copy(self):
        copy = clone_forged_faction(self.source)
        step = copy.faction_sheet.phase_steps.get()
        self.assertEqual(step.sheet_id, copy.faction_sheet.pk)
        self.assertIsNotNone(step.content_box_id)
        # content_box must be the COPY's box, not the original's.
        self.assertEqual(step.content_box.sheet_id, copy.faction_sheet.pk)

    def test_discord_not_sent_during_clone(self):
        with mock.patch('the_gatehouse.tasks.send_rich_discord_message_task.delay') as delay:
            clone_forged_faction(self.source)
        delay.assert_not_called()

    def test_clone_flag_resets(self):
        self.assertFalse(clone_in_progress())
        clone_forged_faction(self.source)
        self.assertFalse(clone_in_progress())

    def test_clone_flag_resets_on_error(self):
        with mock.patch('the_forge.services.clone._walk_subtree', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                clone_forged_faction(self.source)
        self.assertFalse(clone_in_progress())


class AdaptiveInkTests(TestCase):
    """The FactionBack draws its content straight onto a background that is the
    faction color lightened by a 70% white screen -- there are no opaque panels.
    A pale faction therefore paints near-invisible bars and shapes, so the ink is
    darkened just enough to stay visible. See _ink_for_wash in pdf_engine."""

    WASH = BACK_BG_SCREEN_OPACITY
    TARGET = BACK_INK_MIN_CONTRAST

    def setUp(self):
        user = User.objects.create_user(username='inker', password='pw')
        self.profile = user.profile

    def _ink(self, color):
        return _ink_for_wash(color, self.WASH, self.TARGET)

    def _ground(self, color):
        return _mix_hex('#FFFFFF', self.WASH, color)

    # ── _mix_hex ──
    def test_mixing_is_a_plain_composite(self):
        self.assertEqual(_mix_hex('#000000', 0.5, '#FFFFFF'), '#808080')
        self.assertEqual(_mix_hex('#FFFFFF', 0.0, '#123456'), '#123456')
        self.assertEqual(_mix_hex('#FFFFFF', 1.0, '#123456'), '#FFFFFF')

    def test_mixing_accepts_shorthand_hex(self):
        """_relative_luminance expands 3-digit hex, and a faction color is
        free text from the designer, so this must not raise."""
        self.assertEqual(_mix_hex('#FFF', 0.0, '#abc'), '#AABBCC')

    def test_mixing_returns_none_on_junk_rather_than_raising(self):
        """Matches _relative_luminance's contract: a bad color must not take
        down a render."""
        self.assertIsNone(_mix_hex('#FFFFFF', 0.5, 'not-a-color'))

    # ── the guarantee that matters most ──
    def test_a_legible_color_is_returned_completely_unchanged(self):
        """Most factions must render bit-identically, so the SAME string comes
        back -- not an equivalent re-rendering of it."""
        for color in ('#4667b3', '#c22424', '#ff0000', '#1402d9', '#000000'):
            with self.subTest(color=color):
                self.assertIs(self._ink(color), color)

    def test_a_color_just_above_the_target_is_untouched(self):
        """#c3d3c0 sits at 1.38 against its own washed ground, just above the
        1.3 target. It is the case that pins the threshold: this page was judged
        to already look fine, and the target was chosen so it stays that way."""
        self.assertGreater(_contrast_ratio('#c3d3c0', self._ground('#c3d3c0')),
                           self.TARGET)
        self.assertIs(self._ink('#c3d3c0'), '#c3d3c0')

    # ── darkening ──
    def test_a_washed_out_color_is_darkened_until_it_clears_the_target(self):
        """#eaebeb is a near-white grey at 1.13 -- effectively invisible."""
        ink = self._ink('#eaebeb')
        self.assertNotEqual(ink, '#eaebeb')
        self.assertGreaterEqual(
            _contrast_ratio(ink, self._ground('#eaebeb')), self.TARGET)

    def test_darkening_is_minimal_not_merely_sufficient(self):
        """Backing the result off must drop it below the target, proving the
        search returns the SMALLEST qualifying darkening rather than any one."""
        color = '#eaebeb'
        ground = self._ground(color)
        ink = self._ink(color)
        # Recover k, then confirm a slightly smaller one fails.
        k = 1 - (int(ink.lstrip('#')[0:2], 16) / int(color.lstrip('#')[0:2], 16))
        weaker = _mix_hex('#000000', max(k - 0.02, 0.0), color)
        self.assertLess(_contrast_ratio(weaker, ground), self.TARGET)

    def test_darkening_preserves_hue_and_saturation(self):
        """Mixing toward black is multiplicative, so a pale faction still reads
        as its own color -- just deeper -- rather than being recolored."""
        color = '#c9e265'
        ink = self._ink(color)
        self.assertNotEqual(ink, color)
        h1, s1, _ = colorsys.rgb_to_hsv(*_rgb01(color))
        h2, s2, _ = colorsys.rgb_to_hsv(*_rgb01(ink))
        self.assertAlmostEqual(h1, h2, places=2)
        self.assertAlmostEqual(s1, s2, places=2)

    def test_it_never_darkens_past_the_cap(self):
        for color in ('#FFFFFF', '#eaebeb', '#fffedd', '#c9e265'):
            with self.subTest(color=color):
                ink = self._ink(color)
                floor = _mix_hex('#000000', BACK_INK_MAX_DARKEN_RATIO, color)
                # Never darker than the cap allows, on every channel.
                for i in (0, 2, 4):
                    self.assertGreaterEqual(int(ink.lstrip('#')[i:i + 2], 16),
                                            int(floor.lstrip('#')[i:i + 2], 16))

    def test_every_color_that_needs_help_actually_reaches_the_target(self):
        """Swept coarsely across the cube: nothing may fall short, or a faction
        would silently keep an invisible bar."""
        for r in range(0, 256, 51):
            for g in range(0, 256, 51):
                for b in range(0, 256, 51):
                    color = '#%02X%02X%02X' % (r, g, b)
                    ink = self._ink(color)
                    self.assertGreaterEqual(
                        _contrast_ratio(ink, self._ground(color)),
                        self.TARGET - 0.01, msg=color)

    # ── the switch ──
    def test_the_flag_disables_darkening_entirely(self):
        with mock.patch.object(pdf_engine, 'BACK_INK_DARKEN_ENABLED', False):
            self.assertIs(self._ink('#eaebeb'), '#eaebeb')

    def test_the_flag_changes_the_cache_fingerprint(self):
        """Both the PDF cache and the stored WebP preview key off
        fingerprint_back. Without the flag in the payload, toggling it would
        serve the other mode's output and the switch would look broken."""
        faction = ForgedFaction.objects.create(
            faction_name='Ink Flag', color='#eaebeb', designer=self.profile)
        back = FactionBack.objects.create(faction=faction)
        on = fingerprint_back(back)
        with mock.patch.object(pdf_engine, 'BACK_INK_DARKEN_ENABLED', False):
            off = fingerprint_back(back)
        self.assertNotEqual(on, off)



# ── Tabletop Simulator loader / forge -> keep conversion ────────────────────

from django.urls import reverse
from django.utils import timezone

from the_gatehouse.models import Language, UserNotification
from the_keep.models import (
    Card as KeepCard, CardDeck as KeepCardDeck, DeckGroup as KeepDeckGroup,
    Faction as KeepFaction, Piece as KeepPiece,
)
from .forms_publish import (
    ForgedFactionSyncForm, apply_deck_entry, build_deck_plan, build_piece_plan,
    forge_tts_fingerprint,
)
from .services.tts_convert import convert_save, find_forge_urls

_TTS_MEDIA = tempfile.mkdtemp(prefix='forge-tts-test-')


def _save_with(*objects):
    return {'SaveName': 'x', 'ObjectStates': list(objects)}


class TTSConvertTests(TestCase):
    def test_convert_rewrites_only_mapped_strings(self):
        save = _save_with({
            'Name': 'Custom_Tile', 'Nickname': 'Board',
            'CustomImage': {'ImageURL': '{verifycache}https://s/media/forge/factions/f/board/front.webp'},
            'Description': 'keep me',
        })
        url_map = {'{verifycache}https://s/media/forge/factions/f/board/front.webp':
                   '{verifycache}https://s/media/uploads/posts/f/board.webp'}
        converted = convert_save(save, url_map)
        self.assertEqual(converted['ObjectStates'][0]['CustomImage']['ImageURL'],
                         '{verifycache}https://s/media/uploads/posts/f/board.webp')
        self.assertEqual(converted['ObjectStates'][0]['Description'], 'keep me')
        # The input is untouched (deep copy).
        self.assertIn('/media/forge/', save['ObjectStates'][0]['CustomImage']['ImageURL'])
        self.assertEqual(find_forge_urls(converted), [])

    def test_find_forge_urls_names_leftovers(self):
        save = _save_with(
            {'Name': 'Deck', 'Nickname': 'Ambush', 'CustomDeck': {'1': {'FaceURL': 'https://s/media/forge/x/sheet_0.webp'}}},
            {'Name': 'Custom_Tile', 'Nickname': 'Board', 'CustomImage': {'ImageURL': 'https://s/media/uploads/b.webp'}},
        )
        self.assertEqual(find_forge_urls(save), ['Ambush'])


@override_settings(MEDIA_ROOT=_TTS_MEDIA)
class ForgeTTSSyncTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_TTS_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        Language.objects.create(code='en', name='English')
        self.user = User.objects.create_user(username='forgetts', password='pw')
        self.designer = Profile.objects.get(user=self.user)
        self.keep = KeepFaction.objects.create(title='Keep Fox', animal='Fox', designer=self.designer,
                                               component='Faction')
        self.forged = ForgedFaction.objects.create(designer=self.designer, faction_name='Keep Fox',
                                                   published_post=self.keep)
        FactionBack.objects.create(faction=self.forged)
        self.forge_piece = Piece.objects.create(faction=self.forged, type='C', quantity=2, name='Ambush')
        self.group = ForgedDeckGroup.objects.create(piece=self.forge_piece, name='Ambush')
        self.card_a = ForgedCard.objects.create(group=self.group, name='A', front_image=_png('a.png'), tags=['x'])
        self.card_b = ForgedCard.objects.create(group=self.group, name='B', front_image=_png('b.png'))
        self.keep_piece = KeepPiece.objects.create(parent=self.keep, name='Ambush', type='C', quantity=2)

    def _deck_entry(self):
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        return build_deck_plan(forged, build_piece_plan(forged))[0]

    def test_deck_sync_round_trip_updates_cards_in_place(self):
        entry = self._deck_entry()
        self.assertEqual(entry['action'], 'create')
        group = apply_deck_entry(entry, self.keep, self.keep_piece)
        self.assertEqual(group.language.code, 'en')
        self.assertEqual([c.name for c in group.cards.order_by('order')], ['A', 'B'])
        self.assertTrue(self._deck_entry()['in_sync'])

        card_pks = list(group.cards.order_by('order').values_list('pk', flat=True))
        ForgedCard.objects.filter(pk=self.card_a.pk).update(tags=['x', 'y'])  # tags-only edit
        entry = self._deck_entry()
        self.assertFalse(entry['in_sync'])
        apply_deck_entry(entry, self.keep, self.keep_piece)
        self.assertEqual(list(group.cards.order_by('order').values_list('pk', flat=True)), card_pks)
        self.assertEqual(KeepCard.objects.get(pk=card_pks[0]).tags, ['x', 'y'])

    def test_deck_shrink_drops_surplus_cards_and_card_decks(self):
        group = apply_deck_entry(self._deck_entry(), self.keep, self.keep_piece)
        KeepCardDeck.objects.create(group=group, deck_index=3)  # stale, past the end
        self.card_b.delete()
        apply_deck_entry(self._deck_entry(), self.keep, self.keep_piece)
        self.assertEqual(group.cards.count(), 1)
        self.assertEqual(list(group.decks.values_list('deck_index', flat=True)), [0])

    def test_fingerprint_catches_removals_and_color(self):
        base = forge_tts_fingerprint(ForgedFaction.objects.get(pk=self.forged.pk))
        ForgedFaction.objects.filter(pk=self.forged.pk).update(color='#123456')
        recolored = forge_tts_fingerprint(ForgedFaction.objects.get(pk=self.forged.pk))
        self.assertNotEqual(base, recolored)
        Piece.objects.create(faction=self.forged, type='B', quantity=1, name='Roost')
        added = forge_tts_fingerprint(ForgedFaction.objects.get(pk=self.forged.pk))
        Piece.objects.filter(faction=self.forged, name='Roost').delete()
        self.assertNotEqual(added, forge_tts_fingerprint(ForgedFaction.objects.get(pk=self.forged.pk)))

    def test_tts_row_forces_dependent_rows(self):
        Piece.objects.create(faction=self.forged, type='B', quantity=3, name='Roost')
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        roost = forged.pieces.get(name='Roost')
        form = ForgedFactionSyncForm({'sync_tts_json': 'on'}, forged=forged)
        self.assertIn(f'piece_{roost.pk}', form.tts_forced_field_names)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.cleaned_data[f'piece_{roost.pk}'])
        self.assertTrue(form.cleaned_data[f'deck_{self.forge_piece.pk}'])

    def test_deck_row_pulls_in_its_new_piece(self):
        self.keep_piece.delete()
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        form = ForgedFactionSyncForm({f'deck_{self.forge_piece.pk}': 'on'}, forged=forged)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.cleaned_data[f'piece_{self.forge_piece.pk}'])
        form.save()
        new_piece = KeepPiece.objects.get(parent=self.keep, name='Ambush')
        self.assertTrue(KeepDeckGroup.objects.filter(post=self.keep, piece=new_piece).exists())

    def test_deck_only_change_counts_as_sync_available(self):
        # Fields and pieces in sync; only the deck differs. The detail page's
        # "Updates Available" must still light up.
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        KeepFaction.objects.filter(pk=self.keep.pk).update(color=forged.color)
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        form = ForgedFactionSyncForm(forged=forged)
        self.assertEqual([row[0] for row in form.diff_rows if not row[5]], [])
        self.assertTrue(all(e['in_sync'] for e in form.piece_plan))
        self.assertFalse(form.deck_plan[0]['in_sync'])
        self.assertTrue(form.has_changes)

    def test_clone_starts_unpublished(self):
        ForgedFaction.objects.filter(pk=self.forged.pk).update(
            tts_status=ForgedFaction.TTSStatus.APPROVED, tts_json=_save_with({'Name': 'x'}),
            tts_submitted_at=timezone.now(), tts_rejection_reason='old',
            tts_synced_hash='abc', tts_source_fingerprint='def',
        )
        copy = clone_forged_faction(ForgedFaction.objects.get(pk=self.forged.pk))
        self.assertEqual(copy.tts_status, ForgedFaction.TTSStatus.NOT_SUBMITTED)
        self.assertIsNone(copy.tts_submitted_at)
        self.assertEqual(copy.tts_rejection_reason, '')
        self.assertIsNone(copy.tts_json)
        self.assertEqual((copy.tts_synced_hash, copy.tts_source_fingerprint), ('', ''))


@override_settings(MEDIA_ROOT=_TTS_MEDIA, SITE_URL='https://example.test')
class ForgeTTSConversionEndToEndTests(TestCase):
    """Real builders, no PDF rendering: a back preview stands in for the renders."""

    def setUp(self):
        Language.objects.create(code='en', name='English')
        self.designer = Profile.objects.create(discord='e2edesigner')
        self.keep = KeepFaction.objects.create(title='E2E Fox', animal='Fox', designer=self.designer,
                                               component='Faction')
        self.forged = ForgedFaction.objects.create(
            designer=self.designer, faction_name='E2E Fox', published_post=self.keep,
            vp_marker=_png('vp.png'),
        )
        back = FactionBack.objects.create(faction=self.forged)
        back.image_preview.save('back.png', _png('back.png'))
        FactionBack.objects.filter(pk=back.pk).update(preview_version=1)
        piece = Piece.objects.create(faction=self.forged, type='C', quantity=2, name='Ambush',
                                     small_icon=_png('icon.png'))
        group = ForgedDeckGroup.objects.create(piece=piece, name='Ambush', back_image=_png('dback.png'))
        ForgedCard.objects.create(group=group, name='A', front_image=_png('a.png'))
        ForgedCard.objects.create(group=group, name='B', front_image=_png('b.png'))

    def test_sync_writes_keep_only_json_and_reports_in_sync(self):
        from .views import _sync_keep_tts_json

        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        form = ForgedFactionSyncForm({'sync_tts_json': 'on'}, forged=forged)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertIsNone(_sync_keep_tts_json(self.forged.pk))

        stored = KeepFaction.objects.get(pk=self.keep.pk).tts_json
        dumped = json.dumps(stored)
        self.assertNotIn('/media/forge/', dumped)
        self.assertIn('https://example.test/media/uploads/', dumped)
        nicknames = [o.get('Nickname') for o in stored['ObjectStates']]
        self.assertIn('Ambush', nicknames)
        # The Root Box Score seats a faction through "<name> - ..." and builds its
        # row from "<name> VP"; both must share the faction's name.
        self.assertIn('E2E Fox - Faction Board', nicknames)
        self.assertIn('E2E Fox VP', nicknames)

        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        fresh = ForgedFactionSyncForm(forged=forged)
        self.assertTrue(fresh.tts_plan['in_sync'], fresh.tts_plan)

        # A removal on the forge side makes the TTS row stale again.
        ForgedFaction.objects.filter(pk=self.forged.pk).update(vp_marker='')
        stale = ForgedFactionSyncForm(forged=ForgedFaction.objects.get(pk=self.forged.pk))
        self.assertFalse(stale.tts_plan['in_sync'])


@override_settings(MEDIA_ROOT=_TTS_MEDIA)
class TTSLibrarySubmissionTests(TestCase):
    """Designer submits to the TTS Library; an admin approves or rejects."""

    def setUp(self):
        # force_login fires user_logged_in, whose handler needs a real request
        # (same workaround as the_gatehouse's _NoLoginSignalMixin).
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        self.user = User.objects.create_user(username='ttsdesigner', password='pw')
        self.designer = Profile.objects.get(user=self.user)
        self.admin_user = User.objects.create_user(username='ttsadmin', password='pw')
        Profile.objects.filter(user=self.admin_user).update(group='A')
        self.other_user = User.objects.create_user(username='ttsother', password='pw')
        self.forged = ForgedFaction.objects.create(designer=self.designer, faction_name='Library Fox')
        FactionBack.objects.create(faction=self.forged)

        fake_save = (_save_with({'Name': 'Custom_Tile'}), None, (None, None, None))
        for target, kwargs in (
            ('the_forge.views._build_forged_tts_save', {'return_value': fake_save}),
            ('the_forge.views.send_rich_discord_message_task.delay', {}),
            ('the_forge.views.send_discord_message_task.delay', {}),
        ):
            patcher = mock.patch(target, **kwargs)
            setattr(self, target.rsplit('.', 2)[-2] if target.endswith('.delay') else 'build', patcher.start())
            self.addCleanup(patcher.stop)

    def _status(self):
        return ForgedFaction.objects.get(pk=self.forged.pk).tts_status

    def _set(self, **fields):
        ForgedFaction.objects.filter(pk=self.forged.pk).update(**fields)

    def test_only_the_designer_can_submit(self):
        url = reverse('forge-faction-tts-submit', args=[self.forged.pk])
        self.client.force_login(self.other_user)
        self.client.post(url)
        self.assertEqual(self._status(), ForgedFaction.TTSStatus.NOT_SUBMITTED)

        self.client.force_login(self.user)
        self.client.post(url)
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        self.assertEqual(forged.tts_status, ForgedFaction.TTSStatus.SUBMITTED)
        self.assertIsNotNone(forged.tts_submitted_at)
        self.assertEqual(forged.tts_json['ObjectStates'][0]['Name'], 'Custom_Tile')
        self.assertEqual(self.send_rich_discord_message_task.call_count, 1)
        self.assertIn('forge/tts-library/pending/', self.send_rich_discord_message_task.call_args.kwargs['url'])

    def test_resubmit_after_rejection_clears_the_reason(self):
        self._set(tts_status=ForgedFaction.TTSStatus.REJECTED, tts_rejection_reason='Fix the board')
        self.client.force_login(self.user)
        self.client.post(reverse('forge-faction-tts-submit', args=[self.forged.pk]))
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        self.assertEqual(forged.tts_status, ForgedFaction.TTSStatus.SUBMITTED)
        self.assertEqual(forged.tts_rejection_reason, '')

    def test_withdraw_and_remove(self):
        self.client.force_login(self.user)
        url = reverse('forge-faction-tts-withdraw', args=[self.forged.pk])
        self._set(tts_status=ForgedFaction.TTSStatus.SUBMITTED)
        self.client.post(url)
        self.assertEqual(self._status(), ForgedFaction.TTSStatus.NOT_SUBMITTED)
        self.send_discord_message_task.assert_not_called()

        self._set(tts_status=ForgedFaction.TTSStatus.APPROVED)
        self.client.post(url)
        self.assertEqual(self._status(), ForgedFaction.TTSStatus.NOT_SUBMITTED)
        self.send_discord_message_task.assert_called_once()

    def test_review_is_admin_only(self):
        self._set(tts_status=ForgedFaction.TTSStatus.SUBMITTED, tts_json=_save_with({'Name': 'x'}))
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('forge-tts-library-pending')).status_code, 403)
        self.assertEqual(self.client.post(reverse('forge-tts-library-approve', args=[self.forged.pk])).status_code, 403)
        self.assertEqual(self._status(), ForgedFaction.TTSStatus.SUBMITTED)

    def test_approve_notifies_the_designer(self):
        self._set(tts_status=ForgedFaction.TTSStatus.SUBMITTED, tts_json=_save_with({'Name': 'x'}))
        self.client.force_login(self.admin_user)
        self.client.post(reverse('forge-tts-library-approve', args=[self.forged.pk]))
        self.assertEqual(self._status(), ForgedFaction.TTSStatus.APPROVED)
        note = UserNotification.objects.get(profile=self.designer)
        self.assertIn('approved', note.message)

    def test_reject_stores_feedback_and_notifies(self):
        self._set(tts_status=ForgedFaction.TTSStatus.SUBMITTED, tts_json=_save_with({'Name': 'x'}))
        self.client.force_login(self.admin_user)
        self.client.post(reverse('forge-tts-library-reject', args=[self.forged.pk]), {'message': 'Fix the board'})
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        self.assertEqual(forged.tts_status, ForgedFaction.TTSStatus.REJECTED)
        self.assertEqual(forged.tts_rejection_reason, 'Fix the board')
        self.assertIn('Fix the board', UserNotification.objects.get(profile=self.designer).message)

    def test_review_of_withdrawn_submission_is_a_no_op(self):
        # Designer withdrew before the admin clicked Approve.
        self._set(tts_json=_save_with({'Name': 'x'}))
        self.client.force_login(self.admin_user)
        self.client.post(reverse('forge-tts-library-approve', args=[self.forged.pk]))
        self.assertEqual(self._status(), ForgedFaction.TTSStatus.NOT_SUBMITTED)
        self.assertFalse(UserNotification.objects.filter(profile=self.designer).exists())

    def test_pending_page_lists_only_submitted(self):
        self._set(tts_status=ForgedFaction.TTSStatus.SUBMITTED, tts_submitted_at=timezone.now())
        ForgedFaction.objects.create(designer=self.designer, faction_name='Approved Fox',
                                     tts_status=ForgedFaction.TTSStatus.APPROVED)
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse('forge-tts-library-pending'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([f.pk for f in response.context['pending_factions']], [self.forged.pk])

    def test_detail_card_message_follows_status(self):
        # The detail page sits behind the forge onboarding gate.
        Profile.objects.filter(pk=self.designer.pk).update(
            group='D', player_onboard=True, forge_onboard=True, tester=True, tester_onboard=True)
        self.client.force_login(self.user)
        url = reverse('forge-faction-detail', args=[self.forged.pk])
        cases = [
            ({}, 'Add to the TTS Library'),
            ({'tts_status': ForgedFaction.TTSStatus.SUBMITTED, 'tts_submitted_at': timezone.now()}, 'Awaiting Approval'),
            ({'tts_status': ForgedFaction.TTSStatus.APPROVED}, 'In the TTS Library'),
            ({'tts_status': ForgedFaction.TTSStatus.REJECTED, 'tts_rejection_reason': 'Needs a decree'}, 'Needs a decree'),
        ]
        for fields, expected in cases:
            with self.subTest(expected=expected):
                if fields:
                    self._set(**fields)
                content = self.client.get(url).content.decode()
                self.assertIn(expected, content)
                # The publish control no longer lives in the Download dropdown.
                self.assertNotIn('Publish to TTS Library', content)

    def test_admin_sees_review_panel_on_submitted_faction(self):
        Profile.objects.filter(user=self.admin_user).update(player_onboard=True, forge_onboard=True, tester=True, tester_onboard=True)
        self.client.force_login(self.admin_user)
        url = reverse('forge-faction-detail', args=[self.forged.pk])
        self.assertNotIn('TTS Library Review', self.client.get(url).content.decode())
        self._set(tts_status=ForgedFaction.TTSStatus.SUBMITTED, tts_submitted_at=timezone.now())
        content = self.client.get(url).content.decode()
        self.assertIn('TTS Library Review', content)
        self.assertIn(reverse('forge-tts-library-approve', args=[self.forged.pk]), content)
        # The designer's own submit card is for editors only.
        self.assertNotIn('Awaiting Approval', content)


# ── Forge post types (component), Clockwork, and the published_post link ─────

from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command

from the_keep.models import Map as KeepMap
from .forms_publish import ForgedFactionLinkForm, ForgedFactionSubmitForm, submit_prerequisites_missing
from .views import _link_candidate_exists


@override_settings(MEDIA_ROOT=_TTS_MEDIA)
class ForgeComponentTests(TestCase):
    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        Language.objects.create(code='en', name='English')
        self.user = User.objects.create_user(username='typedesigner', password='pw')
        self.designer = Profile.objects.get(user=self.user)
        Profile.objects.filter(pk=self.designer.pk).update(group='D', player_onboard=True, forge_onboard=True, tester=True, tester_onboard=True)
        self.designer.refresh_from_db()

    def _draft(self, component='Faction', **kwargs):
        return ForgedFaction.objects.create(designer=self.designer, faction_name=kwargs.pop('name', 'Draft'),
                                            component=component, **kwargs)

    def test_type_flags(self):
        self.assertEqual(self._draft(name='Plain').component, 'Faction')
        for component, is_faction, setup in (('Faction', True, True), ('Clockwork', True, False),
                                             ('Map', False, False), ('Deck', False, False)):
            with self.subTest(component=component):
                draft = ForgedFaction(component=component)
                self.assertEqual((draft.is_faction, draft.uses_setup_card), (is_faction, setup))

    def test_any_type_holds_pieces_decks_and_cards_and_clones_them(self):
        draft = self._draft('Deck', name='Deck Draft')
        piece = Piece.objects.create(faction=draft, type='C', quantity=1, name='Cards')
        group = ForgedDeckGroup.objects.create(piece=piece, name='Cards')
        ForgedCard.objects.create(group=group, name='A', front_image=_png('a.png'))
        copy = clone_forged_faction(draft)
        self.assertEqual(copy.component, 'Deck')
        self.assertEqual(ForgedCard.objects.filter(group__piece__faction=copy).count(), 1)

    def test_non_faction_drafts_are_kept_out_of_faction_flows(self):
        # A Deck draft: Map drafts have their own pages (ForgedMapTests).
        draft = self._draft('Deck', name='Deck Draft')
        self.client.force_login(self.user)
        detail = reverse('forge-faction-detail', args=[draft.pk])
        for name in ('forge-faction-submit', 'forge-faction-sync'):
            self.assertRedirects(self.client.get(reverse(name, args=[draft.pk])), detail, fetch_redirect_response=False)
        self.assertRedirects(self.client.post(reverse('forge-sheet-create', args=[draft.pk])), detail,
                             fetch_redirect_response=False)
        content = self.client.get(detail).content.decode()
        self.assertNotIn('Submit as New', content)
        self.assertNotIn('Add to the TTS Library', content)

    def test_chooser_and_typed_create(self):
        self.client.force_login(self.user)
        content = self.client.get(reverse('forge-new')).content.decode()
        self.assertIn(reverse('forge-faction-create'), content)
        self.assertIn(reverse('forge-clockwork-create'), content)
        self.assertIn('New Forged Clockwork Faction',
                      self.client.get(reverse('forge-clockwork-create')).content.decode())
        for url, expected in ((reverse('forge-clockwork-create'), 'Clockwork'),
                              (reverse('forge-faction-create'), 'Faction')):
            with self.subTest(expected=expected):
                self.client.post(url, {'faction_name': f'{expected} Made', 'language': Language.objects.get().pk,
                                       'color': '#5f788a', 'secondary_color': '#000000',
                                       'background_tile_size': 33})
                self.assertEqual(ForgedFaction.objects.get(faction_name=f'{expected} Made').component, expected)

    def test_clockwork_has_no_adset_card(self):
        draft = self._draft('Clockwork', name='Gears')
        FactionSheet.objects.create(faction=draft)
        FactionBack.objects.create(faction=draft)
        self.client.force_login(self.user)
        detail = reverse('forge-faction-detail', args=[draft.pk])
        self.assertRedirects(self.client.post(reverse('forge-setup-card-create', args=[draft.pk])), detail,
                             fetch_redirect_response=False)
        self.assertFalse(SetupCard.objects.filter(faction=draft).exists())
        self.assertNotIn('Setup Card', submit_prerequisites_missing(draft))
        content = self.client.get(detail).content.decode()
        self.assertNotIn('Adset Card</h4>', content)
        self.assertNotIn('Adset Card', [r['label'] for r in self.client.get(detail).context['submit_requirements']])

    def test_clockwork_submit_form_publishes_type_c(self):
        draft = self._draft('Clockwork', name='Gears')
        FactionSheet.objects.create(faction=draft)
        FactionBack.objects.create(faction=draft)
        form = ForgedFactionSubmitForm(forged_faction=draft, user=self.user)
        self.assertNotIn('type', form.fields)
        self.assertNotIn('reach', form.fields)
        self.assertEqual((form.instance.type, form.instance.reach), ('C', 0))
        # The keep turns type 'C' into a Clockwork on save.
        form.instance.title, form.instance.designer, form.instance.animal = 'Gears', self.designer, 'Fox'
        form.instance.save()
        self.assertEqual(form.instance.component, 'Clockwork')

    def test_link_candidates_match_the_draft_type(self):
        KeepFaction.objects.create(title='Gears', animal='Fox', designer=self.designer, type='M', reach=6)
        clockwork_draft = self._draft('Clockwork', name='Gears')
        self.assertFalse(_link_candidate_exists(self.designer, clockwork_draft))
        keep_clockwork = KeepFaction.objects.create(title='Cogs', animal='Fox', designer=self.designer, type='C')
        ForgedFaction.objects.filter(pk=clockwork_draft.pk).update(faction_name='Cogs')
        clockwork_draft.refresh_from_db()
        self.assertTrue(_link_candidate_exists(self.designer, clockwork_draft))
        form = ForgedFactionLinkForm(user=self.user, forged=clockwork_draft)
        values = [value for value, _label in form.fields['target'].choices]
        self.assertEqual(values, [f'post:{keep_clockwork.pk}'])
        faction = KeepFaction.objects.get(title='Gears')
        bad = ForgedFactionLinkForm({'target': f'post:{faction.pk}'}, user=self.user, forged=clockwork_draft)
        self.assertFalse(bad.is_valid())

    def test_linked_faction_is_no_longer_a_candidate(self):
        keep = KeepFaction.objects.create(title='Linked', animal='Fox', designer=self.designer, type='M', reach=6)
        self._draft(name='Other', published_post=keep)
        self.assertFalse(KeepFaction.objects.filter(pk=keep.pk, source_forged_post__isnull=True).exists())
        self.assertFalse(_link_candidate_exists(self.designer, self._draft(name='Linked')))

    def test_published_keep_post_returns_the_concrete_type(self):
        keep_faction = KeepFaction.objects.create(title='Fox Folk', animal='Fox', designer=self.designer, type='M', reach=6)
        keep_map = KeepMap.objects.create(title='Fall Map', designer=self.designer)
        faction_draft = self._draft(name='Fox Folk', published_post=keep_faction)
        self.assertIsInstance(faction_draft.published_keep_post, KeepFaction)
        map_draft = self._draft('Map', name='Fall Map', published_post=keep_map)
        self.assertIsInstance(map_draft.published_keep_post, KeepMap)
        # A mismatched component falls back to the base Post instead of None.
        other_map = KeepMap.objects.create(title='Winter Map', designer=self.designer)
        mismatched = self._draft('Vagabond', name='Odd')
        ForgedFaction.objects.filter(pk=mismatched.pk).update(published_post=other_map)
        mismatched.refresh_from_db()
        self.assertEqual(mismatched.published_keep_post.pk, other_map.pk)
        # The cache follows the link.
        map_draft.published_post = None
        self.assertIsNone(map_draft.published_keep_post)

    def test_clean_rejects_type_mismatched_links(self):
        keep_faction = KeepFaction.objects.create(title='Fox Folk', animal='Fox', designer=self.designer, type='M', reach=6)
        with self.assertRaises(ValidationError):
            ForgedFaction(component='Vagabond', published_post=keep_faction).clean()
        ForgedFaction(component='Clockwork', published_post=keep_faction).clean()  # same Faction model
        from the_keep.models import PostTranslation
        translation = PostTranslation.objects.create(post=keep_faction, language=Language.objects.get(),
                                                     translated_title='Zorros')
        with self.assertRaises(ValidationError):
            ForgedFaction(component='Map', published_translation=translation).clean()
        with self.assertRaises(ValidationError):
            ForgedFaction(published_post=keep_faction, published_translation=translation).clean()

    def test_unlink_clears_both_links(self):
        keep = KeepFaction.objects.create(title='Fox Folk', animal='Fox', designer=self.designer, type='M', reach=6)
        draft = self._draft(name='Fox Folk', published_post=keep)
        ForgedFaction.objects.filter(pk=draft.pk).update(published_faction=keep)
        self.client.force_login(self.user)
        self.client.post(reverse('forge-faction-unlink', args=[draft.pk]))
        draft.refresh_from_db()
        self.assertIsNone(draft.published_post_id)
        self.assertIsNone(draft.published_faction_id)


class BackfillForgePublishedPostTests(TestCase):
    def setUp(self):
        Language.objects.create(code='en', name='English')
        self.designer = Profile.objects.create(discord='backfill')
        self.keep = KeepFaction.objects.create(title='Fox Folk', animal='Fox', designer=self.designer, type='M', reach=6)

    def _run(self, *args):
        out = StringIO()
        call_command('backfill_forge_published_post', *args, stdout=out)
        return out.getvalue()

    def test_moves_the_link_and_is_idempotent(self):
        draft = ForgedFaction.objects.create(designer=self.designer, faction_name='Fox Folk')
        ForgedFaction.objects.filter(pk=draft.pk).update(published_faction=self.keep)
        unlinked = ForgedFaction.objects.create(designer=self.designer, faction_name='Loose')

        self.assertIn('would have moved 1', self._run('--dry-run'))
        draft.refresh_from_db()
        self.assertIsNone(draft.published_post_id)

        self.assertIn('moved 1', self._run())
        draft.refresh_from_db()
        self.assertEqual((draft.published_post_id, draft.published_faction_id), (self.keep.pk, None))

        self.assertIn('moved 0', self._run())
        unlinked.refresh_from_db()
        self.assertIsNone(unlinked.published_post_id)

    def test_disagreeing_links_are_reported_and_left_alone(self):
        other = KeepFaction.objects.create(title='Other', animal='Fox', designer=self.designer, type='M', reach=6)
        draft = ForgedFaction.objects.create(designer=self.designer, faction_name='Fox Folk', published_post=other)
        ForgedFaction.objects.filter(pk=draft.pk).update(published_faction=self.keep)
        self.assertIn('Skipped', self._run())
        draft.refresh_from_db()
        self.assertEqual((draft.published_post_id, draft.published_faction_id), (other.pk, self.keep.pk))


class ForgedFactionAdminTests(TestCase):
    def test_component_and_legacy_link_are_read_only(self):
        from django.contrib import admin
        model_admin = admin.site._registry[ForgedFaction]
        self.assertIn('component', model_admin.readonly_fields)
        self.assertIn('published_faction', model_admin.readonly_fields)
        self.assertIn('published_post', model_admin.raw_id_fields)


class ForgeTTSNamingTests(TestCase):
    def test_board_and_vp_marker_share_the_faction_name(self):
        from .services.tts import TTSForgedFactionBoard, place_markers_for_faction
        from the_keep.services.tts import SiteURLRequest
        designer = Profile.objects.create(discord='namingdesigner')
        forged = ForgedFaction.objects.create(designer=designer, faction_name='Fox Folk')
        board = TTSForgedFactionBoard(forged, request=SiteURLRequest()).to_dict()
        self.assertEqual(board['Nickname'], 'Fox Folk - Faction Board')
        forged.vp_marker = 'forge/factions/fox-folk/board/vp_marker.webp'
        markers = place_markers_for_faction(forged, request=SiteURLRequest())
        self.assertEqual([m['Nickname'] for m in markers], ['Fox Folk VP'])

    def test_faction_boards_have_no_tooltip(self):
        from .services.tts import TTSForgedFactionBoard, TTSForgedFactionDecree
        from the_keep.models import Faction as KeepFaction
        from the_keep.services.tts import SiteURLRequest, TTSBoard
        designer = Profile.objects.create(discord='tooltipdesigner')
        forged = ForgedFaction.objects.create(designer=designer, faction_name='Fox Folk')
        self.assertFalse(TTSForgedFactionBoard(forged, request=SiteURLRequest()).to_dict()['Tooltip'])
        self.assertFalse(TTSForgedFactionDecree(forged, request=SiteURLRequest()).to_dict()['Tooltip'])
        keep = KeepFaction.objects.create(title='Fox Folk', animal='Fox', designer=designer, component='Faction')
        self.assertFalse(TTSBoard(keep, request=SiteURLRequest()).to_dict()['Tooltip'])


# ── Forge maps (forge/map/) ─────────────────────────────────────────────────

from io import BytesIO

from the_keep.services.tts_map import FORGE_FRAME, OFFICIAL_RATIO, MapGeometry, print_layout
from .models import ForgedMap
from .pdf_cache import fingerprint_map
from .services.forge_map import default_state as default_map_state


def _image_upload(width, height, name='art.png', fmt='PNG'):
    from PIL import Image
    buf = BytesIO()
    Image.new('RGB', (width, height), (120, 160, 90)).save(buf, format=fmt)
    return SimpleUploadedFile(name, buf.getvalue(), content_type=f'image/{fmt.lower()}')


def _fixed_layout(**extra):
    state = {
        'track_y': 0.95, 'items': [0.22, 0.04], 'logo': [0.8, 0.07], 'fixed': True,
        'clearings': [
            {'centre': [0.3, 0.4], 'marker': [0.3, 0.48], 'number': 1, 'suit': 'fox'},
            {'centre': [0.6, 0.5], 'marker': [0.68, 0.5], 'number': 2, 'suit': 'city'},
        ],
        'forests': [[0.45, 0.45]],
        'buildings': [{'at': [0.33, 0.4], 'ruin': False}, {'at': [0.62, 0.48], 'ruin': True}],
    }
    state.update(extra)
    return state


@override_settings(MEDIA_ROOT=_TTS_MEDIA, SITE_URL='https://example.test')
class ForgedMapTesterGateTests(TestCase):
    """Maps are for testers who've accepted the tester agreement
    (tester_onboard_required); faction publishing, which maps share, isn't."""

    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)
        self.user = User.objects.create_user(username='surveyor', password='pw')
        Profile.objects.filter(user=self.user).update(group='D', player_onboard=True, forge_onboard=True)
        self.client.force_login(self.user)

    def test_a_non_tester_is_refused(self):
        self.assertEqual(self.client.get(reverse('forge-map-list')).status_code, 403)

    def test_a_tester_who_hasnt_accepted_is_sent_to_the_agreement(self):
        Profile.objects.filter(user=self.user).update(tester=True)
        response = self.client.get(reverse('forge-map-list'))
        self.assertRedirects(response, reverse('onboard-user', args=['tester']) + '?next=' + reverse('forge-map-list'),
                             fetch_redirect_response=False)

    def test_only_the_map_routes_of_the_shared_publishing_views_are_gated(self):
        from django.urls import resolve
        from the_forge import views
        self.assertIs(resolve(reverse('forge-faction-submit', args=[1])).func, views.forgedfaction_submit)
        self.assertIsNot(resolve(reverse('forge-map-submit', args=[1])).func, views.forgedfaction_submit)


class ForgedMapTests(TestCase):
    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        Language.objects.get_or_create(code='en', defaults={'name': 'English'})
        self.user = User.objects.create_user(username='cartographer', password='pw')
        self.designer = Profile.objects.get(user=self.user)
        Profile.objects.filter(pk=self.designer.pk).update(group='D', player_onboard=True, forge_onboard=True, tester=True, tester_onboard=True)
        self.client.force_login(self.user)

    def _create(self, name='Highlands'):
        result = self.client.post(reverse('forge-map-create'),
                                  {'name': name, 'art': _image_upload(1090, 1000)}).json()
        self.assertTrue(result['ok'], result)
        draft = ForgedFaction.objects.get(pk=result['pk'])
        self.assertEqual(result['builder_url'], reverse('forge-map-builder', args=[draft.pk]))
        return draft

    def _upload(self, draft, width=1090, height=1000):
        return self.client.post(reverse('forge-map-art', args=[draft.pk]), {'art': _image_upload(width, height)})

    def _save(self, draft, state, generate=False, **extra):
        return self.client.post(reverse('forge-map-builder', args=[draft.pk]),
                                json.dumps({'state': state, 'generate': generate, **extra}),
                                content_type='application/json')

    def test_faction_pages_leave_maps_out(self):
        draft = self._create()
        ForgedFaction.objects.create(designer=self.designer, faction_name='Otters', component='Faction')
        content = self.client.get(reverse('forge-faction-list')).content.decode()
        self.assertIn('Otters', content)
        self.assertNotIn('Highlands', content)
        self.assertIn('Highlands', self.client.get(reverse('forge-map-list')).content.decode())
        detail = reverse('forge-map-detail', args=[draft.pk])
        for name in ('forge-faction-detail', 'forge-faction-edit', 'forge-faction-tts'):
            with self.subTest(name=name):
                self.assertRedirects(self.client.get(reverse(name, args=[draft.pk])), detail,
                                     fetch_redirect_response=False)
        # Deleting a map goes back to the maps.
        response = self.client.post(reverse('forge-faction-delete', args=[draft.pk]))
        self.assertRedirects(response, reverse('forge-map-list'), fetch_redirect_response=False)

    def test_new_map_opens_the_builder_on_its_upload_step(self):
        draft = self._create()
        self.assertEqual(draft.component, 'Map')
        self.assertEqual(draft.forged_map.tts_builder['logo'], [0.8, 0.07])
        config = self.client.get(reverse('forge-map-builder', args=[draft.pk])).context['config']
        self.assertTrue(config['upload_step'])
        self.assertIn('map/art.webp', config['image'])
        self.assertIsNone(config['create_url'])
        self.assertEqual((config['width'], config['height']), FORGE_FRAME)
        self.assertEqual(set(config['print']), {'vp', 'items', 'logo'})
        self.assertEqual(config['step_text']['upload']['link']['url'], reverse('map-create'))
        self.assertIn("AI-generated", config['step_text']['upload']['hint'])
        self.assertEqual(config['expected'], {'clearings': None, 'forests': None, 'buildings': None, 'ruins': None})

    def test_new_map_is_created_from_its_name_and_art(self):
        # A visit opens the builder with nothing created.
        response = self.client.get(reverse('forge-map-create'))
        self.assertEqual(response.status_code, 200)
        config = response.context['config']
        self.assertEqual(config['create_url'], reverse('forge-map-create'))
        self.assertIsNone(config['save_url'])
        self.assertEqual(config['map_name'], '')
        self.assertIsNone(config['image'])
        self.assertIn('New Map', response.content.decode())
        self.assertFalse(ForgedFaction.objects.filter(component='Map').exists())

        # Next sends the name and art: the slug (its media folder) comes from the name.
        state = {**default_map_state(), 'logo': [0.3, 0.1]}
        result = self.client.post(reverse('forge-map-create'), {
            'name': '  Highlands  ', 'art': _image_upload(2000, 1000), 'state': json.dumps(state),
        }).json()
        self.assertTrue(result['ok'])
        self.assertTrue(result['cropped'])
        draft = ForgedFaction.objects.get(pk=result['pk'])
        self.assertEqual((draft.faction_name, draft.slug, draft.component), ('Highlands', 'highlands', 'Map'))
        self.assertEqual(draft.forged_map.art.name, 'forge/factions/highlands/map/art.webp')
        self.assertEqual(draft.forged_map.tts_builder['logo'], [0.3, 0.1])
        self.assertEqual(self.client.get(reverse('forge-map-builder', args=[draft.pk])).context['config']['map_name'],
                         'Highlands')

        # Renaming later keeps the folder; a blank name keeps the old one.
        result = self._save(draft, _fixed_layout(), name='Lowlands').json()
        self.assertEqual(result['name'], 'Lowlands')
        result = self._save(draft, _fixed_layout(), name='   ').json()
        self.assertEqual(result['name'], 'Lowlands')
        self.assertIn('Your map needs a name: kept "Lowlands".', result['warnings'])
        draft.refresh_from_db()
        self.assertEqual(draft.slug, 'highlands')

    def test_new_map_needs_a_name_and_only_usable_art(self):
        url = reverse('forge-map-create')
        response = self.client.post(url, {'name': '  ', 'art': _image_upload(1090, 1000)})
        self.assertEqual((response.status_code, response.json()['field']), (400, 'name'))
        bad = SimpleUploadedFile('art.png', b'not an image', content_type='image/png')
        response = self.client.post(url, {'name': 'Highlands', 'art': bad})
        self.assertEqual((response.status_code, response.json()['field']), (400, 'art'))
        # Nothing half-made is left behind.
        self.assertFalse(ForgedFaction.objects.filter(component='Map').exists())
        self.assertFalse(ForgedMap.objects.exists())
        # The art is optional: a name is enough.
        result = self.client.post(url, {'name': 'Highlands'}).json()
        self.assertTrue(result['ok'], result)
        self.assertIsNone(result['image'])
        self.assertFalse(ForgedMap.objects.get(faction_id=result['pk']).art)

    def test_art_is_cropped_to_the_official_shape(self):
        draft = self._create()
        result = self._upload(draft, 2000, 1000).json()
        self.assertTrue(result['ok'])
        self.assertTrue(result['cropped'])
        self.assertAlmostEqual(result['width'] / result['height'], OFFICIAL_RATIO, places=2)
        self.assertEqual(result['height'], 1000)   # cropped, not stretched
        forged_map = ForgedMap.objects.get(faction=draft)
        self.assertTrue(forged_map.art_cropped)
        self.assertTrue(forged_map.art.name.endswith('map/art.webp'))
        first = fingerprint_map(forged_map)

        result = self._upload(draft, 1090, 1000).json()
        self.assertFalse(result['cropped'])
        forged_map.refresh_from_db()
        self.assertEqual(forged_map.art_version, 3)   # created with art, then two uploads
        self.assertFalse(forged_map.art_cropped)
        self.assertNotEqual(fingerprint_map(forged_map), first)

    def test_art_upload_refuses_other_files_and_other_people(self):
        draft = self._create()
        bad = SimpleUploadedFile('art.png', b'not an image', content_type='image/png')
        response = self.client.post(reverse('forge-map-art', args=[draft.pk]), {'art': bad})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['ok'])
        other = User.objects.create_user(username='someone', password='pw')
        Profile.objects.filter(user=other).update(group='D', player_onboard=True, forge_onboard=True, tester=True, tester_onboard=True)
        self.client.force_login(other)
        self.assertEqual(self._upload(draft).status_code, 403)

    def test_save_keeps_the_logo_and_the_suit_setting(self):
        draft = self._create()
        response = self._save(draft, _fixed_layout(logo=[0.5, 0.5], extra='dropped'))
        self.assertTrue(response.json()['saved'])
        forged_map = ForgedMap.objects.get(faction=draft)
        self.assertEqual(forged_map.tts_builder['logo'], [0.5, 0.5])
        self.assertNotIn('extra', forged_map.tts_builder)
        self.assertTrue(forged_map.fixed_clearings)

    def test_complete_needs_a_finished_layout_not_art(self):
        draft = self._create()
        layout = _fixed_layout()
        del layout['clearings'][0]['suit']
        result = self._save(draft, layout, generate=True).json()
        self.assertFalse(result['ok'])
        self.assertFalse(ForgedMap.objects.get(faction=draft).image_preview)
        # Without art (it's optional), a finished layout completes.
        ForgedMap.objects.filter(faction=draft).update(art=None)
        result = self._save(draft, _fixed_layout(), generate=True).json()
        self.assertTrue(result['ok'], result)
        self.assertTrue(ForgedMap.objects.get(faction=draft).image_preview)

    def test_complete_generates_the_map_image_and_tts_json(self):
        draft = self._create()
        self._upload(draft)
        result = self._save(draft, _fixed_layout(), generate=True).json()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['redirect'], reverse('forge-map-detail', args=[draft.pk]))
        forged_map = ForgedMap.objects.get(faction=draft)
        self.assertTrue(forged_map.image_preview.name.endswith('map/front.webp'))
        self.assertFalse(forged_map.preview_stale)
        self.assertAlmostEqual(forged_map.image_preview.width / forged_map.image_preview.height, OFFICIAL_RATIO, places=2)
        draft.refresh_from_db()
        board = draft.tts_json['ObjectStates'][0]
        self.assertIn('map/front.webp', board['CustomImage']['ImageURL'])
        self.assertEqual(board['Nickname'], 'Highlands')
        markers = [o for o in draft.tts_json['ObjectStates'] if 'Suit: city' in (o.get('Tags') or [])]
        self.assertEqual(len(markers), 1)
        self.assertEqual(len(draft.tts_json['BoardLayout']['clearings']), 2)
        self.assertTrue(Profile.objects.get(pk=self.designer.pk).map_builder_onboard)

        # The map page: the name, the generated image and the read-only layout.
        response = self.client.get(reverse('forge-map-detail', args=[draft.pk]))
        content = response.content.decode()
        self.assertIn('Highlands', content)
        self.assertIn(forged_map.image_preview.url, content)
        self.assertTrue(response.context['config']['readonly'])
        self.assertIn(reverse('forge-map-builder', args=[draft.pk]), content)
        for name in ('forge-map-pdf', 'forge-map-webp', 'forge-map-tts'):
            self.assertIn(reverse(name, args=[draft.pk]), content)
        self.assertNotIn('Layers as PDF', content)

    def test_downloads_are_for_the_designer(self):
        draft = self._create()
        self._upload(draft)
        self._save(draft, _fixed_layout())
        pdf = self.client.get(reverse('forge-map-pdf', args=[draft.pk]))
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf['Content-Type'], 'application/pdf')
        webp = self.client.get(reverse('forge-map-webp', args=[draft.pk]))
        self.assertEqual(webp.status_code, 200)
        self.assertEqual(webp['Content-Type'], 'image/webp')
        tts = self.client.get(reverse('forge-map-tts', args=[draft.pk]))
        self.assertEqual(tts.status_code, 200)
        self.assertIn('ObjectStates', json.loads(b''.join(tts.streaming_content) if tts.streaming else tts.content))

        other = User.objects.create_user(username='someone', password='pw')
        Profile.objects.filter(user=other).update(group='D', player_onboard=True, forge_onboard=True, tester=True, tester_onboard=True)
        self.client.force_login(other)
        for name in ('forge-map-pdf', 'forge-map-webp', 'forge-map-tts'):
            with self.subTest(name=name):
                self.assertRedirects(self.client.get(reverse(name, args=[draft.pk])), reverse('forge-home'),
                                     fetch_redirect_response=False)

    def test_print_layout_turns_lines_to_the_marker_and_keeps_icons_upright(self):
        geometry = MapGeometry(*FORGE_FRAME)
        layout = print_layout(geometry, _fixed_layout())
        below, right = layout['suits']
        self.assertAlmostEqual(below['angle'], 90)    # marker straight below: the art's own position
        self.assertAlmostEqual(right['angle'], 0)     # marker to the right: 3 o'clock
        self.assertEqual([b['ruin'] for b in layout['buildings']], [False, True])
        self.assertEqual(print_layout(geometry, _fixed_layout(fixed=False))['suits'], [])

        from .map_pdf_engine import MapLayoutEngine
        canvas = mock.MagicMock()
        engine = MapLayoutEngine(mock.MagicMock())
        with mock.patch('the_forge.map_pdf_engine.renderPDF.draw'):
            engine._draw_suit(canvas, right)
        # The line is turned (90 - 0: from 6 o'clock to 3 o'clock); the icon isn't.
        canvas.rotate.assert_called_once_with(90)
        # Only the line is scaled to the clearing: the icon keeps its own size.
        canvas.scale.assert_called_once()

    def test_renaming_a_completed_map_renames_its_tts_json(self):
        draft = self._create()
        self._upload(draft)
        self._save(draft, _fixed_layout(), generate=True)
        self._save(draft, _fixed_layout(), name='Lowlands')
        draft.refresh_from_db()
        board = draft.tts_json['ObjectStates'][0]
        self.assertEqual(board['Nickname'], 'Lowlands')
        self.assertIn('RTT Map: Lowlands', board['Tags'])

    def test_tts_library_card_submit_and_withdraw(self):
        draft = self._create()
        detail = reverse('forge-map-detail', args=[draft.pk])
        response = self.client.get(detail)
        self.assertEqual(response.context['tts_state'], 'not_ready')
        self.assertIn('Complete the map in the map builder before submitting', response.content.decode())

        self._upload(draft)
        self._save(draft, _fixed_layout(), generate=True)
        response = self.client.get(detail)
        self.assertEqual(response.context['tts_state'], 'can_submit')
        self.assertIn(reverse('forge-faction-tts-submit', args=[draft.pk]), response.content.decode())

        with mock.patch('the_forge.views.send_rich_discord_message_task.delay'):
            response = self.client.post(reverse('forge-faction-tts-submit', args=[draft.pk]))
        self.assertRedirects(response, detail, fetch_redirect_response=False)
        draft.refresh_from_db()
        self.assertEqual(draft.tts_status, ForgedFaction.TTSStatus.SUBMITTED)
        self.assertIn('ObjectStates', draft.tts_json)

        response = self.client.post(reverse('forge-faction-tts-withdraw', args=[draft.pk]))
        self.assertRedirects(response, detail, fetch_redirect_response=False)
        draft.refresh_from_db()
        self.assertEqual(draft.tts_status, ForgedFaction.TTSStatus.NOT_SUBMITTED)

    def test_approved_map_is_served_to_the_loader_as_a_map(self):
        draft = self._create()
        self._upload(draft)
        self._save(draft, _fixed_layout(fixed=False), generate=True)
        ForgedFaction.objects.filter(pk=draft.pk).update(tts_status=ForgedFaction.TTSStatus.APPROVED)
        from the_keep.api_views import TTSForgeDetailView
        from rest_framework.test import APIRequestFactory
        request = APIRequestFactory().get('/')
        data = TTSForgeDetailView.as_view()(request, pk=draft.pk).data
        self.assertEqual(data['component'], 'Map')
        self.assertEqual(data['map_board'], 1)
        self.assertTrue(data['shuffle'])   # random suits: the coordinator shuffles its markers


# ── Publishing a Forge map to the Root Database (the_forge/publishing/) ─────

class _MapPublishBase(TestCase):
    """Setup and helpers for the map publishing tests."""
    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)
        patcher = mock.patch('the_forge.views.send_rich_discord_message_task')
        patcher.start()
        self.addCleanup(patcher.stop)

        self.english, _ = Language.objects.get_or_create(code='en', defaults={'name': 'English'})
        self.french, _ = Language.objects.get_or_create(code='fr', defaults={'name': 'French'})
        self.user = User.objects.create_user(username='mapmaker', password='pw')
        self.designer = Profile.objects.get(user=self.user)
        Profile.objects.filter(pk=self.designer.pk).update(group='D', player_onboard=True, forge_onboard=True, tester=True, tester_onboard=True)
        self.designer.refresh_from_db()
        self.client.force_login(self.user)
        from the_keep.forms import config
        self.ww_link = f"https://discord.com/channels/{config['WW_GUILD_ID']}/123456789012345678"

    def _create(self, name='Highlands', language=None):
        data = {'name': name, 'art': _image_upload(1090, 1000)}
        if language is not None:
            data['language'] = language.pk
        result = self.client.post(reverse('forge-map-create'), data).json()
        self.assertTrue(result['ok'], result)
        return ForgedFaction.objects.get(pk=result['pk'])

    def _save(self, draft, state, generate=False, **extra):
        return self.client.post(reverse('forge-map-builder', args=[draft.pk]),
                                json.dumps({'state': state, 'generate': generate, **extra}),
                                content_type='application/json')

    def _completed(self, name='Highlands', **layout):
        draft = self._create(name)
        result = self._save(draft, _fixed_layout(**layout), generate=True).json()
        self.assertTrue(result['ok'], result)
        draft.refresh_from_db()
        return draft

    def _submit(self, draft):
        return self.client.post(reverse('forge-map-submit', args=[draft.pk]),
                                {'ww_link': self.ww_link, 'lore': 'Hills and hollows.'})

    def _sync_form(self, draft):
        from .publishing.diff import ForgedPostSyncForm
        draft = ForgedFaction.objects.get(pk=draft.pk)
        return ForgedPostSyncForm(forged=draft)


@override_settings(MEDIA_ROOT=_TTS_MEDIA, SITE_URL='https://example.test')
class MapPublishTests(_MapPublishBase):

    def test_registry(self):
        from .publishing import publisher_for
        self.assertEqual(publisher_for(ForgedFaction(component='Map')).noun, 'Map')
        self.assertEqual(publisher_for(ForgedFaction(component='Clockwork')).noun, 'Faction')
        self.assertIsNone(publisher_for(ForgedFaction(component='Deck')))
        self.assertIsNone(publisher_for(ForgedFaction(component='Vagabond')))

    def test_an_unfinished_map_cant_be_submitted(self):
        draft = self._create()
        detail = self.client.get(reverse('forge-map-detail', args=[draft.pk]))
        self.assertFalse(detail.context['submit_ready'])
        self.assertIn('Submit as New Map', detail.content.decode())
        response = self.client.get(reverse('forge-map-submit', args=[draft.pk]))
        self.assertRedirects(response, reverse('forge-map-detail', args=[draft.pk]), fetch_redirect_response=False)
        self.assertFalse(KeepMap.objects.exists())

    def test_submit_creates_a_keep_map_with_its_layout_and_tts_json(self):
        draft = self._completed()
        forged_map = draft.forged_map
        self.assertTrue(self.client.get(reverse('forge-map-detail', args=[draft.pk])).context['submit_ready'])
        self.assertEqual(self.client.get(reverse('forge-map-submit', args=[draft.pk])).status_code, 200)

        response = self._submit(draft)
        keep_map = KeepMap.objects.get(title='Highlands')
        self.assertRedirects(response, keep_map.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(keep_map.status, '9')   # a designer's submission waits for review
        self.assertEqual(keep_map.lore, 'Hills and hollows.')
        self.assertEqual(keep_map.ww_link, self.ww_link)
        self.assertTrue(keep_map.board_image)
        self.assertEqual(keep_map.board_image_version, forged_map.preview_version)
        self.assertEqual((keep_map.clearings, keep_map.building_slots, keep_map.ruins, keep_map.forests),
                         (2, 2, 1, 1))
        self.assertTrue(keep_map.fixed_clearings)
        self.assertNotIn('logo', keep_map.tts_builder)
        board = keep_map.tts_json['ObjectStates'][0]['CustomImage']['ImageURL']
        self.assertIn(keep_map.board_image.url, board)
        self.assertNotIn('/forge/', json.dumps(keep_map.tts_json))

        draft.refresh_from_db()
        self.assertEqual(draft.published_post_id, keep_map.pk)
        self.assertFalse(self._sync_form(draft).has_changes)
        page = self.client.get(reverse('forge-map-detail', args=[draft.pk])).content.decode()
        self.assertIn('Up to Date', page)
        self.assertIn('View Map', page)

    def test_a_taken_or_too_long_name_blocks_submit(self):
        draft = self._completed()
        KeepMap.objects.create(title='highlands', designer=self.designer)
        detail = self.client.get(reverse('forge-map-detail', args=[draft.pk]))
        self.assertFalse(detail.context['submit_ready'])
        self.assertRedirects(self._submit(draft), reverse('forge-map-detail', args=[draft.pk]),
                             fetch_redirect_response=False)

        long_draft = self._completed(name='Lowlands')
        ForgedFaction.objects.filter(pk=long_draft.pk).update(faction_name='L' * 41)
        long_draft.refresh_from_db()
        reqs = self.client.get(reverse('forge-map-detail', args=[long_draft.pk])).context['submit_requirements']
        # (Its Unique Name row covers the length too: there's no separate Map Name row.)
        self.assertFalse(any(r['label'] == 'Map Name' for r in reqs))
        name = next(r for r in reqs if r['label'] == 'Unique Name')
        self.assertFalse(name['done'])
        self.assertIn('40 characters', name['warning'])

    def test_forge_maps_need_a_building_slot_and_a_ruin(self):
        draft = self._create()
        layout = _fixed_layout(buildings=[{'at': [0.3, 0.3], 'ruin': False}])
        result = self._save(draft, layout, generate=True).json()
        self.assertFalse(result['ok'])
        self.assertIn('Mark at least one ruin.', result['errors'])
        # The keep's own builder still allows a map without them.
        from the_keep.services.tts_map import check_builder
        errors, _ = check_builder(None, layout)
        self.assertNotIn('Mark at least one ruin.', errors)

    def test_the_rendered_map_is_what_gets_synced(self):
        draft = self._completed()
        self._submit(draft)
        keep_map = KeepMap.objects.get(title='Highlands')

        # Saved but not completed: nothing to publish yet.
        more_forests = _fixed_layout(forests=[[0.45, 0.45], [0.7, 0.7]])
        self._save(draft, more_forests)
        self.assertFalse(self._sync_form(draft).has_changes)
        self.assertIn("been completed yet",
                      self.client.get(reverse('forge-map-detail', args=[draft.pk])).content.decode())

        # Completed: the image, the layout, the forest count, the setup card
        # (it draws the forests) and TTS are out of date.
        self._save(draft, more_forests, generate=True)
        form = self._sync_form(draft)
        stale = {row[0] for row in form.diff_rows if not row[5]}
        self.assertEqual(stale, {'board_image', 'forests', 'card_image'})   # the layout goes with any sync
        self.assertFalse(form.tts_plan['in_sync'])

        # Apply everything but the forest count: it stays as it was.
        response = self.client.post(reverse('forge-map-sync', args=[draft.pk]), {
            'sync_board_image': 'on', 'sync_tts_json': 'on',
        })
        self.assertRedirects(response, reverse('forge-map-detail', args=[draft.pk]), fetch_redirect_response=False)
        keep_map.refresh_from_db()
        self.assertEqual(keep_map.forests, 1)
        self.assertEqual(len(keep_map.tts_builder['forests']), 2)
        self.assertEqual(len(keep_map.tts_json['BoardLayout']['forests']), 2)
        self.assertEqual({row[0] for row in self._sync_form(draft).diff_rows if not row[5]}, {'forests', 'card_image'})

        self.client.post(reverse('forge-map-sync', args=[draft.pk]), {'sync_forests': 'on', 'sync_card_image': 'on'})
        keep_map.refresh_from_db()
        self.assertEqual(keep_map.forests, 2)
        self.assertFalse(self._sync_form(draft).has_changes)

    def test_language_and_the_name_lock(self):
        draft = self._create(language=self.french)
        self.assertEqual(draft.language, self.french)
        self.assertEqual(self._create('Second').language, self.english)   # the default

        self._save(draft, _fixed_layout(), language=self.english.pk, name='Hautes Terres')
        draft.refresh_from_db()
        self.assertEqual((draft.faction_name, draft.language), ('Hautes Terres', self.english))

        self._save(draft, _fixed_layout(), generate=True)
        self._submit(draft)
        config = self.client.get(reverse('forge-map-builder', args=[draft.pk])).context['config']
        self.assertTrue(config['name_locked'])
        self.assertIn('Hautes Terres', config['name_locked_note'])
        self._save(draft, _fixed_layout(), language=self.french.pk, name='Renamed')
        draft.refresh_from_db()
        self.assertEqual((draft.faction_name, draft.language), ('Hautes Terres', self.english))

    def test_link_a_french_map_as_a_translation_and_sync_its_image(self):
        keep_map = KeepMap.objects.create(title='Highlands', designer=self.designer, language=self.english)
        draft = self._completed(name='Hautes Terres')
        ForgedFaction.objects.filter(pk=draft.pk).update(language=self.french)
        draft.refresh_from_db()

        from .forms_publish import ForgedPostLinkForm
        form = ForgedPostLinkForm(user=self.user, forged=draft)
        values = [value for value, _label in form.fields['target'].choices]
        self.assertEqual(values, [f'new_translation:{keep_map.pk}'])
        self.client.post(reverse('forge-map-link', args=[draft.pk]), {'target': f'new_translation:{keep_map.pk}'})
        draft.refresh_from_db()
        translation = draft.published_translation
        self.assertEqual((translation.post_id, translation.language, translation.translated_title),
                         (keep_map.pk, self.french, 'Hautes Terres'))

        self.assertEqual([row[0] for row in self._sync_form(draft).diff_rows],
                         ['translated_board_image', 'translated_card_image'])
        self.client.post(reverse('forge-map-sync', args=[draft.pk]),
                         {'sync_translated_board_image': 'on', 'sync_translated_card_image': 'on'})
        translation.refresh_from_db()
        self.assertTrue(translation.translated_board_image)
        self.assertEqual(translation.translated_board_image_version, draft.forged_map.preview_version)
        self.assertTrue(translation.translated_card_image)
        self.assertFalse(translation.translated_card_2_image)      # no rules: no back
        self.assertFalse(self._sync_form(draft).has_changes)

        self.client.post(reverse('forge-map-unlink', args=[draft.pk]))
        draft.refresh_from_db()
        self.assertIsNone(draft.published_translation_id)

    def test_the_keep_points_a_forge_map_to_the_forge(self):
        draft = self._completed()
        self._submit(draft)
        keep_map = KeepMap.objects.get(title='Highlands')
        KeepMap.objects.filter(pk=keep_map.pk).update(status='3')   # approved: the designer can edit it
        builder = reverse('map-builder', args=[keep_map.slug])
        page = self.client.get(builder).content.decode()
        self.assertIn('This map is built in the Forge', page)
        self.assertIn(reverse('forge-map-detail', args=[draft.pk]), page)
        self.assertEqual(self.client.post(builder, '{}', content_type='application/json').status_code, 403)
        manage = self.client.get(reverse('manage-tts-json', args=[keep_map.slug])).content.decode()
        self.assertIn(reverse('forge-map-builder', args=[draft.pk]), manage)
        self.assertNotIn(builder, manage)
        from the_keep.services.tts_store import generate_unavailable_reason
        KeepMap.objects.filter(pk=keep_map.pk).update(tts_builder={})
        keep_map.refresh_from_db()
        self.assertIn('Sync in the Forge', generate_unavailable_reason(keep_map))


@override_settings(MEDIA_ROOT=_TTS_MEDIA, SITE_URL='https://example.test')
class PublishFollowUpTests(_MapPublishBase):
    """Library listing, delete/unlink, Complete without changes, submit links."""

    def _catalogue_forge_ids(self):
        from rest_framework.test import APIRequestFactory
        from the_keep.api_views import TTSCatalogView
        data = TTSCatalogView.as_view()(APIRequestFactory().get('/')).data
        return {entry['id'] for entry in data['forge']}

    def test_a_draft_linked_to_a_listed_post_leaves_the_tts_library(self):
        draft = self._completed()
        self._submit(draft)
        keep_map = KeepMap.objects.get(title='Highlands')
        ForgedFaction.objects.filter(pk=draft.pk).update(tts_status=ForgedFaction.TTSStatus.APPROVED)
        draft.refresh_from_db()
        # Still Submitted: the keep doesn't list it yet, so the Forge entry stays.
        self.assertIn(draft.pk, self._catalogue_forge_ids())
        self.assertIsNone(draft.library_listed_via)
        for status, listed in (('3', False), ('1', False), ('4', False), ('5', True), ('8', True), ('9', True)):
            with self.subTest(status=status):
                KeepMap.objects.filter(pk=keep_map.pk).update(status=status)
                self.assertEqual(draft.pk in self._catalogue_forge_ids(), listed)
        KeepMap.objects.filter(pk=keep_map.pk).update(status='3')
        from rest_framework.test import APIRequestFactory
        from the_keep.api_views import TTSForgeDetailView
        response = TTSForgeDetailView.as_view()(APIRequestFactory().get('/'), pk=draft.pk)
        self.assertEqual(response.status_code, 404)
        draft = ForgedFaction.objects.get(pk=draft.pk)
        self.assertEqual(draft.library_listed_via.pk, keep_map.pk)
        page = self.client.get(reverse('forge-map-detail', args=[draft.pk])).content.decode()
        self.assertIn('through its Root Database post', page)

    def test_through_a_translation_too(self):
        keep_map = KeepMap.objects.create(title='Highlands', designer=self.designer, language=self.english, status='3')
        draft = self._completed(name='Hautes Terres')
        ForgedFaction.objects.filter(pk=draft.pk).update(language=self.french, tts_status=ForgedFaction.TTSStatus.APPROVED)
        self.client.post(reverse('forge-map-link', args=[draft.pk]), {'target': f'new_translation:{keep_map.pk}'})
        self.assertNotIn(draft.pk, self._catalogue_forge_ids())
        KeepMap.objects.filter(pk=keep_map.pk).update(status='8')
        self.assertIn(draft.pk, self._catalogue_forge_ids())

    def _assert_keep_builder_free(self, keep_map):
        builder = reverse('map-builder', args=[keep_map.slug])
        page = self.client.get(builder).content.decode()
        self.assertNotIn('This map is built in the Forge', page)
        self.assertIn('map-builder-config', page)
        response = self.client.post(builder, json.dumps({'state': keep_map.tts_builder}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        from the_keep.services.tts_store import generate_unavailable_reason
        keep_map.refresh_from_db()
        self.assertNotIn('Forge', generate_unavailable_reason(keep_map) or '')
        # And it can be linked again, by a new draft of the same name.
        from .publishing import publisher_for
        new_draft = self._create('Highlands')
        posts, _translations, _cross = publisher_for(new_draft).link_querysets(new_draft, self.designer)
        self.assertIn(keep_map, posts)

    def test_deleting_the_draft_frees_the_keep_map(self):
        draft = self._completed()
        self._submit(draft)
        keep_map = KeepMap.objects.get(title='Highlands')
        KeepMap.objects.filter(pk=keep_map.pk).update(status='3')
        self.client.post(reverse('forge-faction-delete', args=[draft.pk]))
        self.assertFalse(ForgedFaction.objects.filter(pk=draft.pk).exists())
        self._assert_keep_builder_free(KeepMap.objects.get(pk=keep_map.pk))

    def test_unlinking_frees_the_keep_map(self):
        draft = self._completed()
        self._submit(draft)
        keep_map = KeepMap.objects.get(title='Highlands')
        KeepMap.objects.filter(pk=keep_map.pk).update(status='3')
        self.client.post(reverse('forge-map-unlink', args=[draft.pk]))
        self._assert_keep_builder_free(KeepMap.objects.get(pk=keep_map.pk))

    def test_complete_with_nothing_changed_still_completes_the_map(self):
        draft = self._completed()
        ForgedMap.objects.filter(faction=draft).update(rendered_builder=None)   # rendered before the field existed
        reqs = self.client.get(reverse('forge-map-detail', args=[draft.pk])).context['submit_requirements']
        self.assertFalse(next(r for r in reqs if r['label'] == 'Completed Map')['done'])
        version = ForgedMap.objects.get(faction=draft).preview_version
        result = self._save(draft, _fixed_layout(), generate=True).json()
        self.assertTrue(result['ok'])
        forged_map = ForgedMap.objects.get(faction=draft)
        self.assertEqual(forged_map.preview_version, version)   # not re-rendered
        self.assertEqual(forged_map.rendered_builder, forged_map.tts_builder)
        reqs = self.client.get(reverse('forge-map-detail', args=[draft.pk])).context['submit_requirements']
        self.assertTrue(next(r for r in reqs if r['label'] == 'Completed Map')['done'])

    def test_a_bgg_or_french_root_thread_is_enough_to_submit(self):
        from .publishing.base import THREAD_LINK_MISSING
        draft = self._completed()
        response = self.client.post(reverse('forge-map-submit', args=[draft.pk]), {'lore': 'x'})
        self.assertEqual(response.status_code, 200)
        self.assertIn(THREAD_LINK_MISSING, response.context['form'].non_field_errors())
        # (Only the Forge's message: PostCreateForm's own link rule is off here.)
        from the_keep.forms import PostCreateForm
        self.assertNotIn(PostCreateForm.NEW_POST_LINK_MISSING, response.context['form'].non_field_errors())
        self.assertFalse(KeepMap.objects.exists())
        bgg = 'https://boardgamegeek.com/thread/1234567/highlands'
        response = self.client.post(reverse('forge-map-submit', args=[draft.pk]), {'bgg_link': bgg})
        self.assertEqual(KeepMap.objects.get(title='Highlands').bgg_link, bgg)

        from the_keep.forms import config
        from .forms_publish import ForgedFactionSubmitForm
        faction = ForgedFaction.objects.create(designer=self.designer, faction_name='Otters', component='Faction')
        # The keep only offers a French Root link to French Root members.
        Profile.objects.filter(pk=self.designer.pk).update(in_french_root=True)
        self.user.profile.refresh_from_db()
        fr = f"https://discord.com/channels/{config['FR_GUILD_ID']}/123456789012345678"
        with_fr = ForgedFactionSubmitForm({'fr_link': fr}, forged_faction=faction, user=self.user)
        with_fr.is_valid()
        self.assertNotIn(THREAD_LINK_MISSING, with_fr.non_field_errors())
        without = ForgedFactionSubmitForm({}, forged_faction=faction, user=self.user)
        without.is_valid()
        self.assertIn(THREAD_LINK_MISSING, without.non_field_errors())
        self.assertEqual(len(without.non_field_errors()), 1)


# ── Warrior figures in the TTS export (tts_figures / tts_supply) ────────────

import os as _os

from the_keep.tests import _meeple_bytes
from the_keep.services import tts_supply
from the_keep.services.tts import SiteURLRequest as _SiteURLRequest


def _warrior_png(name='w.png'):
    return SimpleUploadedFile(name, _meeple_bytes(size=(300, 390)), content_type='image/png')


def _piece_with_icon(icon, **fields):
    # Forge piece icons are named by pk, so save the icon once there is one.
    piece = Piece.objects.create(**fields)
    piece.small_icon.save(icon.name, icon)
    return piece


def _decree_png(height):
    from PIL import Image
    out = BytesIO()
    Image.new('RGB', (1650, height), (240, 230, 200)).save(out, format='PNG')
    return SimpleUploadedFile('decree.png', out.getvalue(), content_type='image/png')


@override_settings(MEDIA_ROOT=_TTS_MEDIA, SITE_URL='https://example.test')
class ForgeWarriorExportTests(TestCase):
    def setUp(self):
        Language.objects.get_or_create(code='en', defaults={'name': 'English'})
        self.designer = Profile.objects.create(discord='warriordesigner')
        self.forged = ForgedFaction.objects.create(designer=self.designer, faction_name='Cats',
                                                   color='#d2691e', vp_marker=_png('vp.png'))
        back = FactionBack.objects.create(faction=self.forged)
        back.image_preview.save('back.png', _png('back.png'))
        FactionBack.objects.filter(pk=back.pk).update(preview_version=1)
        self.warrior = _piece_with_icon(_warrior_png(), faction=self.forged, type='W', quantity=8, name='Cat')
        self.roost = _piece_with_icon(_png('saw.png'), faction=self.forged, type='B', quantity=3, name='Sawmill')

    def _export(self):
        from .views import _build_forged_tts_save
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        save_file, error, _parts = _build_forged_tts_save(_SiteURLRequest(), forged, refresh_previews=False)
        self.assertIsNotNone(save_file, error)
        return save_file['ObjectStates']

    def _named(self, objects, name):
        return [o for o in objects if o.get('Nickname') == name]

    def test_supply_and_row_without_decree(self):
        objects = self._export()
        bag, = self._named(objects, 'Cats Supply')
        self.assertEqual(bag['Name'], 'Custom_Model_Bag')
        self.assertEqual(len(bag['ContainedObjects']), 8)
        self.assertEqual({o['Name'] for o in bag['ContainedObjects']}, {'Custom_Model'})
        self.assertEqual(bag['ContainedObjects'][0]['Nickname'], 'Cat Warrior')
        self.assertTrue(bag['CustomMesh']['MeshURL'].endswith('-figure.obj'))
        self.assertAlmostEqual(bag['Transform']['posX'], tts_supply.ROW_START_X)
        warrior = Piece.objects.get(pk=self.warrior.pk)
        self.assertTrue(_os.path.exists(warrior.figure_mesh.path))
        self.assertTrue(_os.path.exists(warrior.figure_texture.path))
        self.assertIn('/pieces/warriors/', warrior.figure_mesh.name)

        # The unmatched building stack and the VP marker follow to the right.
        saw = self._named(objects, 'Sawmill')
        self.assertEqual(len(saw), 3)
        bag_right = bag['Transform']['posX'] + warrior.figure_size[0] * tts_supply.SUPPLY_SCALE / 2
        self.assertGreater(saw[0]['Transform']['posX'] - 0.70858, bag_right)
        vp, = self._named(objects, 'Cats VP')
        self.assertGreaterEqual(vp['Transform']['posX'], 13.0)

    def test_figures_are_reused_and_follow_the_colour(self):
        self._export()
        first = Piece.objects.get(pk=self.warrior.pk)
        mtime = _os.path.getmtime(first.figure_texture.path)
        self._export()
        again = Piece.objects.get(pk=self.warrior.pk)
        self.assertEqual(again.figure_fingerprint, first.figure_fingerprint)
        self.assertEqual(_os.path.getmtime(again.figure_texture.path), mtime)
        ForgedFaction.objects.filter(pk=self.forged.pk).update(color='#3366cc')
        self._export()
        recoloured = Piece.objects.get(pk=self.warrior.pk)
        self.assertNotEqual(recoloured.figure_fingerprint, first.figure_fingerprint)
        from PIL import Image
        with Image.open(recoloured.figure_texture.path) as tex:
            self.assertEqual(tex.getpixel((1000, 1000)), (0x33, 0x66, 0xcc))

    def test_few_warriors_stand_loose(self):
        Piece.objects.filter(pk=self.warrior.pk).update(quantity=3)
        objects = self._export()
        self.assertEqual(self._named(objects, 'Cats Supply'), [])
        self.assertEqual(len(self._named(objects, 'Cat Warrior')), 3)

    def test_unusable_warrior_is_skipped(self):
        bad = _piece_with_icon(_png('ghost.png'), faction=self.forged, type='W', quantity=6,
                               name='Ghost')   # fully transparent
        objects = self._export()
        self.assertEqual(self._named(objects, 'Cats Ghost Supply'), [])
        self.assertEqual(len(self._named(objects, 'Cats Cat Supply')), 1)
        self.assertEqual(Piece.objects.get(pk=bad.pk).figure_fingerprint, '')

    def test_export_has_no_side_effects(self):
        back = FactionBack.objects.get(faction=self.forged)
        fingerprint = fingerprint_back(back)
        updated = ForgedFaction.objects.get(pk=self.forged.pk).last_updated
        back_updated = back.last_updated
        self._export()
        back = FactionBack.objects.get(faction=self.forged)
        self.assertEqual(fingerprint_back(back), fingerprint)
        self.assertEqual(back.last_updated, back_updated)
        self.assertEqual(ForgedFaction.objects.get(pk=self.forged.pk).last_updated, updated)

    def test_decree_moves_the_row_left(self):
        sheet = FactionSheet.objects.create(faction=self.forged, include_decree=True)
        sheet.decree_preview.save('decree.png', _decree_png(560))
        objects = self._export()
        bag, = self._named(objects, 'Cats Supply')
        self.assertAlmostEqual(bag['Transform']['posX'], tts_supply.ROW_START_X_DECREE)
        # It clears the Crafted Improvements tile's north edge.
        from .services.tts import IMPROVEMENTS_TRANSFORM
        length = Piece.objects.get(pk=self.warrior.pk).figure_size[2] * tts_supply.SUPPLY_SCALE
        self.assertGreaterEqual(bag['Transform']['posZ'], IMPROVEMENTS_TRANSFORM['scaleZ'])
        self.assertLess(bag['Transform']['posZ'] + length, 18.8 - 4.0)

    def test_tall_decree_pushes_the_row_past_it(self):
        from .services.tts import board_row
        row = board_row({'posX': 0.0, 'posZ': 18.8, 'scaleX': 9.035468, 'scaleZ': 9.035468})
        first, _z = row.place(2.0, 2.7)          # left of the decree: unaffected
        self.assertAlmostEqual(first, tts_supply.ROW_START_X_DECREE)
        second, _z = row.place(2.0, 2.7)         # would run under it: past its right edge
        self.assertGreater(second - 1.0, 11.70)


@override_settings(MEDIA_ROOT=_TTS_MEDIA, SITE_URL='https://example.test')
class ForgeWarriorSyncTests(TestCase):
    def setUp(self):
        Language.objects.get_or_create(code='en', defaults={'name': 'English'})
        self.designer = Profile.objects.create(discord='warriorsync')
        self.keep = KeepFaction.objects.create(title='Cats', animal='Cat', designer=self.designer,
                                               component='Faction')
        self.forged = ForgedFaction.objects.create(designer=self.designer, faction_name='Cats',
                                                   color='#d2691e', published_post=self.keep)
        back = FactionBack.objects.create(faction=self.forged)
        back.image_preview.save('back.png', _png('back.png'))
        FactionBack.objects.filter(pk=back.pk).update(preview_version=1)
        self.warrior = _piece_with_icon(_warrior_png(), faction=self.forged, type='W', quantity=8, name='Cat')

    def _sync(self):
        from .publishing import publisher_for
        from .views import _sync_keep_tts_json
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        publisher_for(forged).refresh(forged, for_sync=True)
        form = ForgedFactionSyncForm({'sync_tts_json': 'on'}, forged=ForgedFaction.objects.get(pk=self.forged.pk))
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertIsNone(_sync_keep_tts_json(self.forged.pk))
        return KeepFaction.objects.get(pk=self.keep.pk).tts_json

    def test_sync_copies_the_figure(self):
        stored = self._sync()
        self.assertEqual(find_forge_urls(stored), [])
        bag, = [o for o in stored['ObjectStates'] if o.get('Nickname') == 'Cats Supply']
        self.assertIn('/media/uploads/posts/', bag['CustomMesh']['MeshURL'])
        keep_piece = KeepPiece.objects.get(parent=self.keep, type='W')
        forge_piece = Piece.objects.get(pk=self.warrior.pk)
        self.assertEqual(keep_piece.figure_source_fingerprint, forge_piece.figure_fingerprint)
        self.assertTrue(keep_piece.figure_mesh.name.endswith(f'warriors/{keep_piece.pk}-figure.obj'))
        with open(keep_piece.figure_mesh.path) as a, open(forge_piece.figure_mesh.path) as b:
            self.assertEqual(a.read(), b.read())
        fresh = ForgedFactionSyncForm(forged=ForgedFaction.objects.get(pk=self.forged.pk))
        self.assertTrue(fresh.tts_plan['in_sync'], fresh.tts_plan)

    def test_colour_change_recopies_the_figure(self):
        self._sync()
        before = KeepPiece.objects.get(parent=self.keep, type='W').figure_source_fingerprint
        ForgedFaction.objects.filter(pk=self.forged.pk).update(color='#3366cc')
        KeepFaction.objects.filter(pk=self.keep.pk).update(color='#3366cc')
        self._sync()
        keep_piece = KeepPiece.objects.get(parent=self.keep, type='W')
        self.assertNotEqual(keep_piece.figure_source_fingerprint, before)
        from PIL import Image
        with Image.open(keep_piece.figure_texture.path) as tex:
            self.assertEqual(tex.getpixel((1000, 1000)), (0x33, 0x66, 0xcc))

    def test_previously_synced_warrior_gets_a_figure(self):
        self._sync()
        keep_piece = KeepPiece.objects.get(parent=self.keep, type='W')
        _os.remove(keep_piece.figure_mesh.path)
        KeepPiece.objects.filter(pk=keep_piece.pk).update(figure_mesh='', figure_texture='',
                                                         figure_source_fingerprint='')
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        form = ForgedFactionSyncForm(forged=forged)
        self.assertTrue(all(e['in_sync'] for e in form.piece_plan))
        self.assertFalse(form.tts_plan['in_sync'])
        self.assertGreaterEqual(form.tts_plan['stale_count'], 1)
        self._sync()
        keep_piece = KeepPiece.objects.get(pk=keep_piece.pk)
        self.assertTrue(_os.path.exists(keep_piece.figure_mesh.path))

    def test_type_change_and_delete_remove_the_figure(self):
        self._sync()
        forge_piece = Piece.objects.get(pk=self.warrior.pk)
        mesh = forge_piece.figure_mesh.path
        forge_piece.type = 'T'
        forge_piece.save()
        self.assertFalse(_os.path.exists(mesh))
        self.assertEqual(Piece.objects.get(pk=self.warrior.pk).figure_fingerprint, '')
        keep_piece = KeepPiece.objects.get(parent=self.keep, type='W')
        keep_mesh = keep_piece.figure_mesh.path
        keep_piece.delete()
        self.assertFalse(_os.path.exists(keep_mesh))

    def test_clone_leaves_the_figure_behind(self):
        self._sync()
        copy = clone_forged_faction(ForgedFaction.objects.get(pk=self.forged.pk))
        warrior = copy.pieces.get(type='W')
        self.assertFalse(warrior.figure_mesh)
        self.assertEqual(warrior.figure_fingerprint, '')


# ── Sync stage timings (services/sync_timing.py, time_forge_sync) ───────────

class SyncTimingTests(TestCase):
    def test_slow_stages_and_long_syncs_are_logged(self):
        from .services.sync_timing import SyncTimer, sync_stage
        with self.assertLogs('the_forge.services.sync_timing', level='WARNING') as logs:
            with SyncTimer('7 POST', slow_stage=0.0, long_sync=0.0):
                with sync_stage('save: decks'):
                    pass
        text = '\n'.join(logs.output)
        self.assertIn('forge sync 7 POST: starting save: decks', text)
        self.assertIn('forge sync 7 POST: save: decks took', text)
        self.assertIn('forge sync 7 POST: took', text)

    def test_fast_syncs_log_nothing_and_stages_need_a_timer(self):
        from .services.sync_timing import SyncTimer, sync_stage
        with sync_stage('outside a timer'):   # a no-op, never an error
            pass
        lines = []
        with self.assertNoLogs('the_forge.services.sync_timing', level='WARNING'):
            with SyncTimer('7 GET', echo=lines.append) as timer:
                with sync_stage('form'):
                    pass
        self.assertEqual([name for name, _s in timer.stages], ['form'])
        self.assertTrue(lines[0].startswith('form: '))

    def test_a_failed_preview_conversion_is_logged(self):
        from .views import _maybe_save_image_preview
        designer = Profile.objects.create(discord='previewfail')
        forged = ForgedFaction.objects.create(designer=designer, faction_name='Fails')
        back = FactionBack.objects.create(faction=forged)
        with mock.patch('the_forge.pdf_engine.pdf_bytes_to_webp_bytes', side_effect=RuntimeError('fitz')):
            with self.assertLogs('the_forge.views', level='ERROR') as logs:
                _maybe_save_image_preview(back, b'%PDF', 'abc', 'back')
        self.assertIn('back preview of FactionBack', logs.output[0])
        self.assertEqual(FactionBack.objects.get(pk=back.pk).preview_fingerprint, '')


@override_settings(MEDIA_ROOT=_TTS_MEDIA, SITE_URL='https://example.test')
class TimeForgeSyncCommandTests(TestCase):
    def setUp(self):
        Language.objects.get_or_create(code='en', defaults={'name': 'English'})
        self.designer = Profile.objects.create(discord='timesync')
        self.keep = KeepFaction.objects.create(title='Timed Fox', animal='Fox', designer=self.designer,
                                               component='Faction')
        self.forged = ForgedFaction.objects.create(designer=self.designer, faction_name='Timed Fox',
                                                   published_post=self.keep)
        back = FactionBack.objects.create(faction=self.forged)
        back.image_preview.save('back.png', _png('back.png'))
        FactionBack.objects.filter(pk=back.pk).update(preview_version=1)

    def _run(self, *args):
        from django.core.management import call_command
        out = StringIO()
        with mock.patch('the_forge.publishing.faction.FactionPublisher.refresh'):  # no PDF renders
            call_command('time_forge_sync', str(self.forged.pk), *args, stdout=out)
        return out.getvalue()

    def test_default_only_times_the_page_load(self):
        out = self._run()
        self.assertIn('refresh: ', out)
        self.assertIn('form: ', out)
        self.assertIn('sync_tts_json', out)          # listed as out of date
        self.assertIn('total: ', out)
        keep = KeepFaction.objects.get(pk=self.keep.pk)
        self.assertIsNone(keep.tts_json)
        self.assertFalse(keep.board_2_image)

    def test_apply_tts_syncs_only_the_tts_row_and_what_it_needs(self):
        KeepFaction.objects.filter(pk=self.keep.pk).update(version='1.0')
        ForgedFaction.objects.filter(pk=self.forged.pk).update(pnp_version='2.0')
        out = self._run('--apply-tts')
        for stage in ('save: ', 'tts: forge export', 'tts: url map', 'tts: store', 'Synced.'):
            self.assertIn(stage, out)
        keep = KeepFaction.objects.get(pk=self.keep.pk)
        self.assertTrue(keep.tts_json)
        self.assertTrue(keep.board_2_image)            # forced by the TTS row
        self.assertEqual(keep.version, '1.0')          # text rows are never applied
        # Nothing left to do on a second run.
        self.assertIn('nothing to apply', self._run('--apply-tts'))

    def test_unlinked_draft_is_refused(self):
        from django.core.management import CommandError
        ForgedFaction.objects.filter(pk=self.forged.pk).update(published_post=None)
        with self.assertRaises(CommandError):
            self._run()


@override_settings(MEDIA_ROOT=_TTS_MEDIA, SITE_URL='https://example.test')
class TTSAssetFingerprintLengthTests(TestCase):
    """Production (Postgres) enforces TTSAsset.source_fingerprint's 64
    characters; the dev database (SQLite) doesn't. Marker and decree
    fingerprints used to embed the file path, so a long faction slug broke
    the sync ("value too long for type character varying(64)")."""

    def test_fingerprints_fit_whatever_the_slug(self):
        from the_keep.models import TTSAsset
        from .forms_publish import forge_tts_asset_sources
        designer = Profile.objects.create(discord='longslug')
        keep = KeepFaction.objects.create(title='Archivists of Parliament', animal='Owl', designer=designer,
                                          component='Faction')
        forged = ForgedFaction.objects.create(designer=designer, published_post=keep,
                                              faction_name='The Most Honourable Archivists of Parliament')
        forged.vp_marker.save('vp.png', _png('vp.png'))
        forged.relationship_marker.save('rel.png', _png('rel.png'))
        forged = ForgedFaction.objects.get(pk=forged.pk)
        limit = TTSAsset._meta.get_field('source_fingerprint').max_length
        sources = forge_tts_asset_sources(forged)
        self.assertEqual(len(sources), 2)
        self.assertGreater(len(forged.vp_marker.name), limit)   # the path alone wouldn't fit
        for _role, _label, _image, fingerprint in sources:
            self.assertLessEqual(len(fingerprint), limit)

        form = ForgedFactionSyncForm({'ttsasset_vp_marker': 'on', 'ttsasset_relationship_marker': 'on'},
                                     forged=forged)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(keep.tts_assets.count(), 2)
        self.assertTrue(all(e['in_sync'] for e in ForgedFactionSyncForm(
            forged=ForgedFaction.objects.get(pk=forged.pk)).tts_asset_plan))


# ── Warriors: "Use image on Faction Back" ────────────────────────────────────

@override_settings(MEDIA_ROOT=_TTS_MEDIA)
class WarriorBackImageTests(TestCase):
    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)

        Language.objects.get_or_create(code='en', defaults={'name': 'English'})
        self.user = User.objects.create_user(username='warriorback', password='pw')
        self.designer = Profile.objects.get(user=self.user)
        Profile.objects.filter(pk=self.designer.pk).update(group='D', player_onboard=True, forge_onboard=True, tester=True, tester_onboard=True)
        self.client.force_login(self.user)
        self.forged = ForgedFaction.objects.create(designer=self.designer, faction_name='Back Cats', color='#d2691e')
        self.back = FactionBack.objects.create(faction=self.forged)
        self.warrior = _piece_with_icon(_warrior_png(), faction=self.forged, type='W', quantity=10, name='Cat')

    # ── the PDF engine ──
    def _drawn(self, piece):
        """'image' or 'svg': what the Faction Back draws for `piece`."""
        from io import BytesIO
        from reportlab.pdfgen import canvas as rl_canvas
        from .pdf_engine import FactionBackLayoutEngine
        engine = FactionBackLayoutEngine(FactionBack.objects.get(pk=self.back.pk))
        c = rl_canvas.Canvas(BytesIO())
        with mock.patch.object(c, 'drawImage') as draw_image, \
                mock.patch('the_forge.pdf_engine.renderPDF.draw') as draw_svg:
            engine._draw_piece(c, Piece.objects.get(pk=piece.pk), 0, 0, 200, 60)
        if draw_image.called:
            return 'image'
        return 'svg' if draw_svg.called else None

    def test_back_draws_the_image_only_when_asked(self):
        self.assertEqual(self._drawn(self.warrior), 'svg')                   # default: off
        Piece.objects.filter(pk=self.warrior.pk).update(use_image_on_back=True)
        self.assertEqual(self._drawn(self.warrior), 'image')
        no_image = Piece.objects.create(faction=self.forged, type='W', quantity=3, name='Kit',
                                        use_image_on_back=True)
        self.assertEqual(self._drawn(no_image), 'svg')
        building = _piece_with_icon(_png('saw.png'), faction=self.forged, type='B', quantity=3, name='Sawmill')
        self.assertEqual(self._drawn(building), 'image')                     # other types unchanged

    def test_toggling_rerenders_the_back(self):
        before = fingerprint_back(FactionBack.objects.get(pk=self.back.pk))
        Piece.objects.filter(pk=self.warrior.pk).update(use_image_on_back=True)
        self.assertNotEqual(fingerprint_back(FactionBack.objects.get(pk=self.back.pk)), before)

    # ── the editor ──
    def _post(self, rows):
        """Save the Faction Back editor with `rows`: dicts of piece_* values."""
        from .forms import FactionBackForm
        form = FactionBackForm(back=self.back)
        data = {name: form[name].value() for name in form.fields
                if name not in ('back_image',) and form[name].value() is not None}
        for key in ('piece_id', 'piece_type', 'piece_name', 'piece_quantity', 'piece_clear_icon',
                    'piece_clear_back', 'piece_use_image'):
            data[key] = [row.get(key, '0' if 'clear' in key or 'use' in key else '') for row in rows]
        response = self.client.post(reverse('forge-back-edit', args=[self.back.pk]), data)
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and
                         response.context['form'].errors)

    def _warrior_row(self, **values):
        return {'piece_id': str(self.warrior.pk), 'piece_type': 'W', 'piece_name': 'Cat',
                'piece_quantity': '10', **values}

    def test_saving_the_setting(self):
        self._post([self._warrior_row(piece_use_image='1')])
        self.assertTrue(Piece.objects.get(pk=self.warrior.pk).use_image_on_back)
        self._post([self._warrior_row(piece_use_image='0')])
        self.assertFalse(Piece.objects.get(pk=self.warrior.pk).use_image_on_back)

    def test_clearing_the_image_turns_it_off(self):
        self._post([self._warrior_row(piece_use_image='1', piece_clear_icon='1')])
        warrior = Piece.objects.get(pk=self.warrior.pk)
        self.assertFalse(warrior.small_icon)
        self.assertFalse(warrior.use_image_on_back)

    def test_card_rows_keep_the_lists_aligned(self):
        card = Piece.objects.create(faction=self.forged, type='C', quantity=1, name='Ambush')
        self._post([
            {'piece_id': str(card.pk), 'piece_type': 'C', 'piece_name': 'Ambush', 'piece_quantity': '1'},
            self._warrior_row(piece_use_image='1'),
        ])
        self.assertTrue(Piece.objects.get(pk=self.warrior.pk).use_image_on_back)
        self.assertFalse(Piece.objects.get(pk=card.pk).use_image_on_back)

    def test_the_checkbox(self):
        Piece.objects.create(faction=self.forged, type='W', quantity=3, name='Kit')
        _piece_with_icon(_png('saw.png'), faction=self.forged, type='B', quantity=3, name='Sawmill')
        html = self.client.get(reverse('forge-back-edit', args=[self.back.pk])).content.decode()
        rows = {}
        for chunk in html.split('class="border rounded p-2 mb-2 piece-row"')[1:]:
            name = chunk.split('name="piece_name" value="', 1)[1].split('"', 1)[0]
            rows[name] = chunk.split('class="border rounded p-2 mb-2 piece-row"')[0]
        import re

        def checkbox(row):
            return re.search(r'<input type="checkbox"[^>]*data-use-image[^-][^>]*>', row).group(0)

        cat, kit, saw = rows['Cat'], rows['Kit'], rows['Sawmill']
        self.assertIn('Use image on Faction Back', cat)
        self.assertNotIn('disabled', checkbox(cat))      # has an image
        self.assertIn('disabled', checkbox(kit))         # no image
        self.assertNotIn('Use image on Faction Back', saw)
        # The blank template row (shared with the cardboard editor) starts hidden.
        template = html.split('id="piece-row-template"', 1)[1].split('</template>', 1)[0]
        self.assertRegex(template, r'data-use-image-row[^>]*\bhidden\b')


# ── Forge maps: optional art and Paths & Rivers ─────────────────────────────

def _paths_layout(special=False):
    paths = [
        {'kind': 'path', 'a': {'c': 0}, 'b': {'c': 1}},
        {'kind': 'river', 'a': {'c': 1}, 'b': {'p': 0}},
    ]
    if special:   # added last, but printed under the plain path
        paths.append({'kind': 'special', 'a': {'c': 0}, 'b': {'p': 1}})
    return _fixed_layout(visited=['clearings', 'buildings', 'forests', 'paths'], paths=paths)


@override_settings(MEDIA_ROOT=_TTS_MEDIA, SITE_URL='https://example.test')
class ForgedMapPathsTests(TestCase):
    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)
        Language.objects.get_or_create(code='en', defaults={'name': 'English'})
        self.user = User.objects.create_user(username='riverbuilder', password='pw')
        self.designer = Profile.objects.get(user=self.user)
        Profile.objects.filter(pk=self.designer.pk).update(group='D', player_onboard=True, forge_onboard=True, tester=True, tester_onboard=True)
        self.client.force_login(self.user)

    def _create(self, art=False):
        data = {'name': 'Riverlands'}
        if art:
            data['art'] = _image_upload(1090, 1000)
        result = self.client.post(reverse('forge-map-create'), data).json()
        self.assertTrue(result['ok'], result)
        return ForgedFaction.objects.get(pk=result['pk'])

    def _complete(self, draft, layout=None):
        response = self.client.post(reverse('forge-map-builder', args=[draft.pk]),
                                    json.dumps({'state': layout or _paths_layout(), 'generate': True}),
                                    content_type='application/json')
        return response.json()

    def _printed_paths(self, draft):
        """How many of the map's paths the PDF engine prints (not counting the
        river links through clearings and to the edge)."""
        from .map_pdf_engine import MapLayoutEngine
        forged_map = ForgedMap.objects.get(faction=draft)
        with mock.patch.object(MapLayoutEngine, '_draw_path') as draw_path:
            MapLayoutEngine(forged_map).build(BytesIO())
        return sum(1 for call in draw_path.call_args_list if 'middle' in call.args[1])

    def test_print_order(self):
        """Without art, bottom to top: rivers (links first), paths, clearing
        circles, suits, buildings, then item track < VP track < Root logo."""
        from .map_pdf_engine import MapLayoutEngine
        draft = self._create()
        self.assertTrue(self._complete(draft, _paths_layout(special=True))['ok'])
        forged_map = ForgedMap.objects.get(faction=draft)
        order = []

        def record(name):
            def fn(_self, _c, item, *_rest):
                if name == 'image':
                    order.append(_os.path.basename(str(item)).split('.')[0])
                elif name == 'path':
                    order.append(item['kind'] if 'middle' in item else 'river-link')
                else:
                    order.append(name)
            return fn

        with mock.patch.object(MapLayoutEngine, '_draw_image', record('image')), \
                mock.patch.object(MapLayoutEngine, '_draw_path', record('path')), \
                mock.patch.object(MapLayoutEngine, '_draw_clearing', record('clearing')), \
                mock.patch.object(MapLayoutEngine, '_draw_suit', record('suit')):
            MapLayoutEngine(forged_map).build(BytesIO())
        firsts = {k: order.index(k) for k in ('river-link', 'river', 'special', 'path', 'clearing', 'suit')}
        self.assertEqual(sorted(firsts, key=firsts.get), ['river-link', 'river', 'special', 'path', 'clearing', 'suit'])
        self.assertGreater(order.index('suit'), max(i for i, k in enumerate(order) if k == 'clearing'))
        self.assertEqual(order[-3:], ['root_map_items', 'root_map_vp', 'root_map_logo'])

    def test_lakes_are_printed_from_their_outline_first(self):
        from .map_pdf_engine import MapLayoutEngine
        draft = self._create()
        layout = _fixed_layout(visited=['clearings', 'buildings', 'forests', 'paths'],
                               paths=[{'kind': 'lake', 'a': {'c': 0}, 'b': {'c': 1}}])
        layout['lake_shapes'] = [[[0.25, 0.35], [0.65, 0.35], [0.65, 0.55], [0.25, 0.55]]]
        self.assertTrue(self._complete(draft, layout)['ok'])
        forged_map = ForgedMap.objects.get(faction=draft)
        self.assertEqual(len(forged_map.tts_builder['lake_shapes']), 1)
        order = []
        with mock.patch.object(MapLayoutEngine, '_draw_lakes', lambda _s, _c, rings: order.append(('lakes', len(rings)))), \
                mock.patch.object(MapLayoutEngine, '_draw_path', lambda _s, _c, item, *_r: order.append(item['kind'])), \
                mock.patch.object(MapLayoutEngine, '_draw_clearing', lambda *_a: order.append('clearing')):
            MapLayoutEngine(forged_map).build(BytesIO())
        self.assertEqual(order[0], ('lakes', 1))
        self.assertNotIn('lake', order)                  # its outline is filled; no line
        # Without an outline, it's printed as a river line.
        state = dict(forged_map.tts_builder)
        del state['lake_shapes']
        ForgedMap.objects.filter(pk=forged_map.pk).update(tts_builder=state)
        forged_map.refresh_from_db()
        order.clear()
        with mock.patch.object(MapLayoutEngine, '_draw_lakes', lambda _s, _c, rings: order.append(('lakes', len(rings)))), \
                mock.patch.object(MapLayoutEngine, '_draw_path', lambda _s, _c, item, *_r: order.append(item['kind'])), \
                mock.patch.object(MapLayoutEngine, '_draw_clearing', lambda *_a: order.append('clearing')):
            MapLayoutEngine(forged_map).build(BytesIO())
        self.assertIn('lake', order)
        # And a real render doesn't fail either way.
        from .map_pdf_engine import render_map_pdf
        self.assertTrue(render_map_pdf(forged_map, target_dpi=20))

    def test_a_map_without_art_completes_with_its_paths_printed(self):
        draft = self._create()
        result = self._complete(draft)
        self.assertTrue(result['ok'], result)
        forged_map = ForgedMap.objects.get(faction=draft)
        self.assertTrue(forged_map.image_preview)
        self.assertEqual(len(forged_map.tts_builder['paths']), 2)
        self.assertEqual(self._printed_paths(draft), 2)
        # The grey board: the rendered image's corner is MAP_BLANK.
        from PIL import Image
        from the_keep.services.tts_map import MAP_BLANK
        with Image.open(forged_map.image_preview.path) as im:
            corner = im.convert('RGB').getpixel((5, im.height // 2))
        self.assertEqual('#%02x%02x%02x' % corner, MAP_BLANK)

    def test_a_map_with_art_doesnt_print_its_paths(self):
        draft = self._create(art=True)
        self.assertTrue(self._complete(draft)['ok'])
        self.assertEqual(self._printed_paths(draft), 0)

    def test_downloads_work_without_art(self):
        draft = self._create()
        self.assertTrue(self._complete(draft)['ok'])
        for name in ('forge-map-pdf', 'forge-map-webp', 'forge-map-tts'):
            with self.subTest(name):
                self.assertEqual(self.client.get(reverse(name, args=[draft.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('forge-map-detail', args=[draft.pk])).status_code, 200)

    def test_removing_the_art(self):
        from .pdf_cache import fingerprint_map
        draft = self._create(art=True)
        forged_map = ForgedMap.objects.get(faction=draft)
        before = (fingerprint_map(forged_map), forged_map.art_version)
        result = self.client.post(reverse('forge-map-art', args=[draft.pk]), {'remove': '1'}).json()
        self.assertTrue(result['ok'])
        forged_map = ForgedMap.objects.get(faction=draft)
        self.assertFalse(forged_map.art)
        self.assertGreater(forged_map.art_version, before[1])
        self.assertNotEqual(fingerprint_map(forged_map), before[0])   # re-renders

    def test_publishing_needs_original_art_and_carries_river_clearings(self):
        from .publishing.map import MapPublisher, MapSubmitForm
        draft = self._create()
        self.assertTrue(self._complete(draft)['ok'])
        forged = ForgedFaction.objects.get(pk=draft.pk)
        publisher = MapPublisher()
        # Submitting needs the map's own art ("Original Art"), though building and printing don't.
        missing = [r.label for r in publisher.prerequisites(forged) if not r.done]
        self.assertEqual(missing, ['Original Art'])
        ForgedMap.objects.filter(faction=draft).update(art='forge/maps/art.webp')
        forged = ForgedFaction.objects.get(pk=draft.pk)
        self.assertTrue(all(r.done for r in publisher.prerequisites(forged)), publisher.prerequisites(forged))
        # River clearings come from the rivers (clearing 1 only: the river's
        # other end is a path's middle), read-only on submit, and synced.
        form = MapSubmitForm(forged=forged, user=self.user)
        self.assertTrue(form.fields['river_clearings'].disabled)
        self.assertEqual(form.initial['river_clearings'], 1)
        field = next(f for f in publisher.post_fields(forged) if f.name == 'river_clearings')
        self.assertEqual(field.source(forged), 1)

    def test_older_maps_keep_entering_river_clearings(self):
        from .publishing.map import MapPublisher, MapSubmitForm
        draft = self._create()
        self.assertTrue(self._complete(draft, _fixed_layout())['ok'])   # never reached the Paths step
        forged = ForgedFaction.objects.get(pk=draft.pk)
        self.assertFalse(MapSubmitForm(forged=forged, user=self.user).fields['river_clearings'].disabled)
        field = next(f for f in MapPublisher().post_fields(forged) if f.name == 'river_clearings')
        self.assertIsNone(field.source(forged))

    def test_the_builder_page_has_the_paths_step(self):
        html = self.client.get(reverse('forge-map-create')).content.decode()
        for marker in ('id="mb-path-mode"', 'id="mb-draw-kind"', 'id="mb-pop-kind"', 'id="mb-remove-art"',
                       '"paths_step": true', 'background: #808080',
                       # The shared upload box: its red × clears the art (builder_ui.css).
                       'bu-upload-clear', 'without art, your map is printed on a grey background',
                       'the_keep/builder_ui.css'):
            self.assertIn(marker, html)
        draft = self._create()
        html = self.client.get(reverse('forge-map-builder', args=[draft.pk])).content.decode()
        self.assertIn('"paths_step": true', html)

    def test_detail_page_has_the_layout_summary(self):
        draft = self._create()
        self.assertTrue(self._complete(draft)['ok'])
        response = self.client.get(reverse('forge-map-detail', args=[draft.pk]))
        summary = response.context['summary']
        self.assertEqual([(t['kind'], t['count']) for t in summary['path_tiles']], [('path', 1), ('river', 1)])
        self.assertIn('id="map-layout-summary"', response.content.decode())

    def test_the_special_path_name_is_kept_and_published(self):
        from the_keep.models import Map as KeepMap
        from .publishing.map import MapPublisher
        draft = self._create()
        layout = _paths_layout(special=True)
        layout['special_path_name'] = 'Bridges'
        self.assertTrue(self._complete(draft, layout)['ok'])
        forged_map = ForgedMap.objects.get(faction=draft)
        self.assertEqual(forged_map.tts_builder['special_path_name'], 'Bridges')
        summary = self.client.get(reverse('forge-map-detail', args=[draft.pk])).context['summary']
        self.assertIn('Bridges', [t['label'] for t in summary['path_tiles']])
        # Published with the rendered layout (what submit and sync carry to the keep Map).
        forged = ForgedFaction.objects.get(pk=draft.pk)
        keep_map = KeepMap.objects.create(title='Riverlands', designer=self.designer, clearings=2)
        MapPublisher().always_sync(forged, keep_map)
        self.assertEqual(KeepMap.objects.get(pk=keep_map.pk).tts_builder['special_path_name'], 'Bridges')


# ── Map setup cards (the_keep/services/map_setup_card.py) ───────────────────
@override_settings(MEDIA_ROOT=_TTS_MEDIA, SITE_URL='https://example.test')
class MapSetupCardTests(_MapPublishBase):

    def _card_post(self, draft, rules=(), **fields):
        data = {'modifications': '', 'raging_river': 'no', **fields,
                'rule_name': [name for name, _text in rules], 'rule_text': [text for _name, text in rules]}
        return self.client.post(reverse('forge-map-setup-card', args=[draft.pk]), data)

    def _map(self, draft):
        return ForgedMap.objects.get(faction_id=draft.pk)

    def test_complete_renders_a_front_only_card(self):
        draft = self._completed()
        forged_map = self._map(draft)
        self.assertTrue(forged_map.card_image.name.endswith('map/card_front.webp'))
        self.assertFalse(forged_map.card_2_image)
        self.assertEqual(forged_map.card_image_version, 1)
        self.assertEqual(len(forged_map.card_fingerprint), 32)
        self.assertFalse(forged_map.card_stale)
        page = self.client.get(reverse('forge-map-detail', args=[draft.pk])).content.decode()
        self.assertIn('Setup Card', page)
        self.assertIn(forged_map.card_image.url, page)

    def test_the_editor_saves_and_renders_the_card(self):
        draft = self._create()
        self.assertTrue(self._save(draft, _paths_layout(special=True), generate=True).json()['ok'])
        page = self.client.get(reverse('forge-map-setup-card', args=[draft.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        self.assertIn('name="special_rule_red"', html)      # it has (red) special paths
        self.assertIn('data-special-section="red">', html)  # (shown)
        self.assertIn('data-special-section="green" hidden', html)
        self.assertIn('id="msc-divides-red-no"', html)
        self.assertIn('name="raging_river"', html)          # and rivers
        self.assertNotIn('data-river-section hidden', html)
        self.assertIn('The river divides forests', html)

        response = self._card_post(draft, rules=[('Ferry', 'Move along the river (spend a card).'), ('', '')],
                                   special_rule_red='Only the ruler may cross.', modifications='Skip ruins.',
                                   raging_river='yes')
        self.assertRedirects(response, reverse('forge-map-detail', args=[draft.pk]), fetch_redirect_response=False)
        forged_map = self._map(draft)
        self.assertEqual(forged_map.map_card, {
            'special_paths': {'red': {'name': '', 'rule': 'Only the ruler may cross.', 'divides_forests': True}},
            'modifications': 'Skip ruins.', 'raging_river': True,
            'rules': [{'name': 'Ferry', 'text': 'Move along the river (spend a card).'}]})
        self.assertTrue(forged_map.card_2_image)            # rules: a back
        self.assertEqual(forged_map.card_2_image_version, 1)
        # The Forge's TTS JSON carries the card, rules side as its back.
        card = [o for o in draft.__class__.objects.get(pk=draft.pk).tts_json['ObjectStates'] if o.get('Name') == 'Card']
        self.assertEqual(len(card), 1)
        self.assertEqual(card[0]['Tags'], ['Map Object'])
        self.assertFalse(card[0]['HideWhenFaceDown'])
        deck = next(iter(card[0]['CustomDeck'].values()))
        self.assertIn('card_front.webp', deck['FaceURL'])
        self.assertIn('card_back.webp', deck['BackURL'])

        # Nothing for the back (no setup modifications, special path rule, Raging
        # River or rules): the back goes, and the front shows twice in TTS.
        self._card_post(draft)
        forged_map = self._map(draft)
        self.assertFalse(forged_map.card_2_image)
        self.assertEqual(forged_map.card_2_image_version, 2)
        card = [o for o in draft.__class__.objects.get(pk=draft.pk).tts_json['ObjectStates'] if o.get('Name') == 'Card']
        deck = next(iter(card[0]['CustomDeck'].values()))
        self.assertIn('card_front.webp', deck['BackURL'])

    def test_special_paths_dividing_forests_is_saved(self):
        draft = self._create()
        self.assertTrue(self._save(draft, _paths_layout(special=True), generate=True).json()['ok'])
        self._card_post(draft, special_divides_red='no')
        self.assertFalse(self._map(draft).map_card['special_paths']['red']['divides_forests'])
        self._card_post(draft, special_divides_red='yes')
        self.assertNotIn('red', self._map(draft).map_card['special_paths'])     # (the default: nothing kept)

    def test_the_builder_has_a_rules_step_that_saves_the_card(self):
        draft = self._create()
        page = self.client.get(reverse('forge-map-builder', args=[draft.pk]))
        self.assertTrue(page.context['config']['rules_step'])
        html = page.content.decode()
        self.assertIn('id="mb-rules"', html)
        self.assertIn('data-embedded', html)               # (no buttons: saved with the layout)
        self.assertNotIn('Save Setup Card', html)
        layout = _paths_layout(special=True)
        card = {'special_name_red': ['Bridges'], 'special_rule_red': ['Cross by day.'], 'raging_river': ['yes']}
        result = self._save(draft, layout, card=card).json()
        self.assertEqual(result['card_errors'], [])
        forged_map = self._map(draft)
        self.assertEqual(forged_map.map_card['special_paths']['red']['name'], 'Bridges')
        self.assertTrue(forged_map.map_card['raging_river'])
        # Too much for the card: not saved, and Complete is refused.
        result = self._save(draft, layout, generate=True,
                            card={**card, 'modifications': ['x' * 300], 'rule_name': [f'R{n}' for n in range(6)],
                                  'rule_text': ['y' * 300] * 6}).json()
        self.assertTrue(result['card_errors'])
        self.assertFalse(result['ok'])
        self.assertEqual(self._map(draft).map_card['special_paths']['red']['name'], 'Bridges')
        # The read-only builder (the map's page) has no Rules step.
        detail = self.client.get(reverse('forge-map-detail', args=[draft.pk]))
        self.assertFalse(detail.context['config']['rules_step'])
        self.assertNotIn('id="mb-rules"', detail.content.decode())

    def test_sections_only_for_what_the_map_has(self):
        draft = self._completed()
        html = self.client.get(reverse('forge-map-setup-card', args=[draft.pk])).content.decode()
        # Every special path type's section is there, hidden (their text kept), as is Raging River's.
        for key in ('red', 'green', 'orange'):
            self.assertIn(f'data-special-section="{key}" hidden', html)
        self.assertIn('data-river-section hidden', html)
        self.assertIn('name="modifications"', html)

    def test_text_that_wont_fit_is_refused_with_the_law_note(self):
        draft = self._completed()
        long = 'Word ' * 59
        response = self._card_post(draft, rules=[(f'Rule {n}', long) for n in range(6)])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['form'].overflow, 'back')
        self.assertIn('Need more room?', response.content.decode())
        self.assertEqual(self._map(draft).map_card, {})
        # Too many rules.
        response = self._card_post(draft, rules=[(f'Rule {n}', 'x') for n in range(7)])
        self.assertIn('6 rules at most', response.content.decode())

    def test_only_editors(self):
        draft = self._completed()
        other = User.objects.create_user(username='stranger', password='pw')
        Profile.objects.filter(user=other).update(group='D', player_onboard=True, forge_onboard=True, tester=True, tester_onboard=True)
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse('forge-map-setup-card', args=[draft.pk])).status_code, 302)
        self._card_post(draft, modifications='Hacked.')
        self.assertEqual(self._map(draft).map_card, {})

    def test_submit_and_sync_carry_the_card(self):
        draft = self._completed()
        self._card_post(draft, rules=[('Ferry', 'Cross the river.')])
        self._submit(draft)
        keep_map = KeepMap.objects.get(title='Highlands')
        forged_map = self._map(draft)
        self.assertTrue(keep_map.card_image and keep_map.card_2_image)
        self.assertEqual(keep_map.map_card, forged_map.map_card)
        self.assertEqual(keep_map.card_fingerprint, forged_map.card_fingerprint)
        self.assertEqual(keep_map.card_image_version, forged_map.card_image_version)
        self.assertNotIn('/forge/', json.dumps(keep_map.tts_json))
        self.assertFalse(self._sync_form(draft).has_changes)

        # A new rule: one Setup Card row; applying it updates the card, back, text and stamp.
        self._card_post(draft, rules=[('Ferry', 'Cross the river.'), ('Fog', 'No battles in clearing 1.')])
        form = self._sync_form(draft)
        self.assertEqual({row[0] for row in form.diff_rows if not row[5]}, {'card_image'})
        # The TTS JSON doesn't change: the card's images keep their URLs.
        self.assertTrue(form.tts_plan['in_sync'])
        self.client.post(reverse('forge-map-sync', args=[draft.pk]), {'sync_card_image': 'on'})
        keep_map.refresh_from_db()
        forged_map = self._map(draft)
        self.assertEqual(len(keep_map.map_card['rules']), 2)
        self.assertEqual(keep_map.card_fingerprint, forged_map.card_fingerprint)
        self.assertTrue(keep_map.card_2_image)

        # No rules any more: applying the row clears the keep Map's back.
        self._card_post(draft)
        self.client.post(reverse('forge-map-sync', args=[draft.pk]), {'sync_card_image': 'on'})
        keep_map.refresh_from_db()
        self.assertFalse(keep_map.card_2_image)
        self.assertEqual(keep_map.map_card['rules'], [])

    def test_linking_keeps_a_keep_maps_own_card_until_its_row_is_ticked(self):
        from django.core.files.uploadedfile import SimpleUploadedFile as Upload
        keep_map = KeepMap.objects.create(title='Highlands', designer=self.designer, language=self.english,
                                          card_image=Upload('own.webp', _image_upload(50, 70).read()),
                                          card_2_image=Upload('own_back.webp', _image_upload(50, 70).read()))
        KeepMap.objects.filter(pk=keep_map.pk).update(card_image_version=7, card_2_image_version=7)
        draft = self._completed()
        self.client.post(reverse('forge-map-link', args=[draft.pk]), {'target': f'post:{keep_map.pk}'})
        draft.refresh_from_db()
        self.assertEqual(draft.published_post_id, keep_map.pk)
        form = self._sync_form(draft)
        # The Forge card is at version 1, but the row shows: it's compared by its stamp.
        self.assertIn('card_image', {row[0] for row in form.diff_rows if not row[5]})
        own = (keep_map.card_image.name, keep_map.card_2_image.name)
        self.client.post(reverse('forge-map-sync', args=[draft.pk]), {'sync_board_image': 'on'})
        keep_map.refresh_from_db()
        self.assertEqual((keep_map.card_image.name, keep_map.card_2_image.name), own)
        self.assertEqual(keep_map.map_card, {})

    def test_renaming_makes_the_card_out_of_date_until_re_rendered(self):
        draft = self._completed()
        self._save(draft, _fixed_layout(), name='Lowlands')
        forged_map = self._map(draft)
        self.assertTrue(forged_map.card_stale)
        from .publishing import publisher_for
        reqs = {r.label: r for r in publisher_for(ForgedFaction.objects.get(pk=draft.pk)).prerequisites(
            ForgedFaction.objects.get(pk=draft.pk))}
        # (Its own row no more: Completed Map covers it, saying what to do.)
        self.assertNotIn('Setup Card', reqs)
        self.assertFalse(reqs['Completed Map'].done)
        self.assertIn('setup card is out of date', reqs['Completed Map'].warning)
        self.assertIn('The setup card is out of date',
                      self.client.get(reverse('forge-map-detail', args=[draft.pk])).content.decode())
        self.client.post(reverse('forge-map-setup-card-render', args=[draft.pk]))
        forged_map = self._map(draft)
        self.assertFalse(forged_map.card_stale)
        self.assertEqual(forged_map.card_image_version, 2)
        reqs = {r.label: r for r in publisher_for(ForgedFaction.objects.get(pk=draft.pk)).prerequisites(
            ForgedFaction.objects.get(pk=draft.pk))}
        self.assertTrue(reqs['Completed Map'].done)

    def test_moving_the_logo_leaves_the_card_alone(self):
        draft = self._completed()
        before = self._map(draft)
        self._save(draft, _fixed_layout(logo=[0.2, 0.2]), generate=True)
        after = self._map(draft)
        self.assertNotEqual(after.preview_version, before.preview_version)
        self.assertEqual((after.card_image_version, after.card_fingerprint),
                         (before.card_image_version, before.card_fingerprint))

    def test_editing_the_card_leaves_the_map_image_alone(self):
        draft = self._completed()
        before = self._map(draft)
        self._card_post(draft, modifications='Skip ruins.')
        after = self._map(draft)
        self.assertEqual(fingerprint_map(after), fingerprint_map(before))
        self.assertEqual(after.preview_version, before.preview_version)
        self.assertFalse(after.preview_stale)

    def test_the_pdf_download_ends_with_the_card(self):
        import fitz
        from .map_pdf_engine import render_map_pdf
        draft = self._completed()
        forged_map = self._map(draft)
        # The map's own image never draws the card.
        self.assertEqual(fitz.open(stream=render_map_pdf(forged_map), filetype='pdf').page_count, 1)
        pdf = self.client.get(reverse('forge-map-pdf', args=[draft.pk])).content
        self.assertEqual(fitz.open(stream=pdf, filetype='pdf').page_count, 2)
        self._card_post(draft, rules=[('Ferry', 'Cross the river.')])
        pdf = self.client.get(reverse('forge-map-pdf', args=[draft.pk])).content
        self.assertEqual(fitz.open(stream=pdf, filetype='pdf').page_count, 3)

    def test_deleting_the_map_deletes_its_card(self):
        import os
        draft = self._completed()
        self._card_post(draft, rules=[('Ferry', 'Cross the river.')])
        forged_map = self._map(draft)
        paths = [forged_map.card_image.path, forged_map.card_2_image.path]
        self.assertTrue(all(os.path.exists(p) for p in paths))
        forged_map.delete()
        self.assertFalse(any(os.path.exists(p) for p in paths))

    def test_backfill_command(self):
        draft = self._completed()
        ForgedMap.objects.filter(faction_id=draft.pk).update(card_image='', card_fingerprint='')
        out = StringIO()
        call_command('render_map_setup_cards', stdout=out)
        self.assertIn('1 setup card(s) rendered', out.getvalue())
        self.assertTrue(self._map(draft).card_image)


# ── Card Builder ──────────────────────────────────────────────────────────────

from the_keep.services import card_builder as cb
from .models import ForgedCardDesignImage


class _ForgeCardBuilderBase(TestCase):
    """A designer with a Forge deck of one card, and builder request helpers."""

    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        from the_gatehouse.signals import user_logged_in_handler
        user_logged_in.disconnect(user_logged_in_handler)
        self.addCleanup(user_logged_in.connect, user_logged_in_handler)
        Language.objects.create(code='en', name='English')
        self.user = User.objects.create_user(username='cardsmith', password='pw')
        self.designer = Profile.objects.get(user=self.user)
        Profile.objects.filter(pk=self.designer.pk).update(group='D', player_onboard=True, forge_onboard=True,
                                                           tester=True, tester_onboard=True)
        self.keep = KeepFaction.objects.create(title='Card Fox', animal='Fox', designer=self.designer,
                                               component='Faction')
        self.forged = ForgedFaction.objects.create(designer=self.designer, faction_name='Card Fox',
                                                   published_post=self.keep)
        piece = Piece.objects.create(faction=self.forged, type='C', quantity=1, name='Ambush')
        self.group = ForgedDeckGroup.objects.create(piece=piece, name='Ambush')
        self.card = ForgedCard.objects.create(group=self.group, name='Old', front_image=_png('a.png'))
        self.keep_piece = KeepPiece.objects.create(parent=self.keep, name='Ambush', type='C', quantity=1)
        self.client.force_login(self.user)
        self.url = reverse('forge-card-builder', args=[self.card.pk])

    def _save(self, design):
        body = {'design': design}
        return self.client.post(self.url, json.dumps(body), content_type='application/json',
                                HTTP_ACCEPT='application/json', HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def _upload(self):
        return self.client.post(reverse('forge-card-builder-image', args=[self.card.pk]),
                                {'image': _image_upload(40, 20), 'slot': 'art'}, HTTP_ACCEPT='application/json',
                                HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def _built_card(self):
        key = self._upload().json()['image']['key']
        design = cb.default_design(title='Fox Raid')
        design['elements'][0]['image'] = key
        response = self._save(design)
        self.assertEqual(response.status_code, 200, response.content)
        self.card.refresh_from_db()
        return key



@override_settings(MEDIA_ROOT=_TTS_MEDIA)
class ForgeCardBuilderTests(_ForgeCardBuilderBase):
    def test_save_renders_the_front(self):
        self._built_card()
        self.assertEqual(self.card.name, 'Fox Raid')
        from PIL import Image
        with Image.open(self.card.front_image.path) as im:
            self.assertEqual(im.size, (625, 865))
        self.assertTrue(self.card.design_fingerprint)

    def test_testers_only_and_editors_only(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        Profile.objects.filter(pk=self.designer.pk).update(tester=False)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self._upload().status_code, 403)
        other = User.objects.create_user(username='intruder', password='pw')
        Profile.objects.filter(user=other).update(group='D', player_onboard=True, forge_onboard=True,
                                                  tester=True, tester_onboard=True)
        self.client.force_login(other)
        # A fetch gets a real 403, not the redirect a page would.
        self.assertEqual(self._save(cb.default_design(title='No')).status_code, 403)
        self.assertEqual(self._upload().status_code, 403)

    def test_deck_page_chooser_is_for_testers(self):
        page = reverse('forge-deckgroup-detail', args=[self.group.pk])
        entry_points = ('id="cb-chooser"', 'data-cb-simple',
                        f'data-card-chooser="{reverse("forge-card-builder-new", args=[self.group.pk])}"',
                        f'data-builder-start="{reverse("forge-card-builder-start", args=[self.card.pk])}"',
                        reverse('forge-card-builder', args=[self.card.pk]))
        response = self.client.get(page)
        self.assertEqual(response.status_code, 200)
        for entry in entry_points:
            self.assertContains(response, entry)
        self.assertContains(response, 'data-builder-format=""')
        self.assertNotContains(response, 'id="edit-card-builder"')
        Profile.objects.filter(pk=self.designer.pk).update(tester=False)
        response = self.client.get(page)
        self.assertEqual(response.status_code, 200)
        for entry in entry_points:
            self.assertNotContains(response, entry)

    def test_first_saved_card_stops_the_step_cards(self):
        self.client.post(reverse('forge-card-builder-start', args=[self.card.pk]), {'format': 'custom'})
        self.assertTrue(self.client.get(self.url).context['config']['show_intros'])
        self.assertEqual(self._save(cb.default_design('custom', title='Fox')).status_code, 200)
        self.assertTrue(Profile.objects.get(pk=self.designer.pk).card_builder_onboard)
        self.assertFalse(self.client.get(self.url).context['config']['show_intros'])

    def test_deck_page_cards_zoom_and_header(self):
        response = self.client.get(reverse('forge-deckgroup-detail', args=[self.group.pk]))
        self.assertEqual(response.status_code, 200)
        # Every card opens the zoom, even for an editor (its buttons don't).
        self.assertContains(response, 'class="card p-3 text-center h-100 card-hover"')
        self.assertContains(response, 'id="cardDetailModal"')
        self.assertNotContains(response, 'id="copy-card-link-icon"')   # a draft has no public link
        self.assertContains(response, 'deck-header-name">Ambush</h1>')
        self.assertContains(response, 'id="edit-deck-btn"')

    def test_new_card_opens_in_the_builder(self):
        response = self.client.post(reverse('forge-card-builder-new', args=[self.group.pk]), {'format': 'deck'})
        card = self.group.cards.exclude(pk=self.card.pk).get()
        builder = reverse('forge-card-builder', args=[card.pk])
        self.assertRedirects(response, builder + '?new=1', fetch_redirect_response=False)
        self.assertContains(self.client.get(builder + '?new=1'), '<span id="cb-page-title">New Card</span>')
        self.assertContains(self.client.get(builder), '<span id="cb-page-title">Edit Card</span>')
        self.assertTrue(card.front_image)
        self.assertEqual(card.design['format'], 'deck')
        self.assertEqual((card.name, card.design['deck']['title']), ('', ''))

    def test_new_card_needs_a_ready_format(self):
        for data in ({}, {'format': 'nope'}, {'format': 'leader'}):
            self.client.post(reverse('forge-card-builder-new', args=[self.group.pk]), data)
        self.assertEqual(self.group.cards.count(), 1)

    def test_new_card_while_busy_makes_nothing(self):
        from .render_guard import RenderBusy
        with mock.patch('the_forge.card_views.render_slot', side_effect=RenderBusy):
            self.client.post(reverse('forge-card-builder-new', args=[self.group.pk]), {'format': 'deck'})
        self.assertEqual(self.group.cards.count(), 1)

    def test_start_gives_a_hand_made_card_a_format(self):
        start = reverse('forge-card-builder-start', args=[self.card.pk])
        self.assertContains(self.client.get(self.url), f'action="{start}"')   # the chooser, not the builder
        front = self.card.front_image.name
        self.assertRedirects(self.client.post(start, {'format': 'custom'}), self.url, fetch_redirect_response=False)
        self.card.refresh_from_db()
        self.assertEqual(self.card.design['format'], 'custom')
        self.assertEqual(self.card.front_image.name, front)
        config = self.client.get(self.url).context['config']
        self.assertEqual(config['done_url'],
                         reverse('forge-deckgroup-detail', args=[self.group.pk]) + f'#card-{self.card.pk}')
        Profile.objects.filter(pk=self.designer.pk).update(tester=False)
        self.assertEqual(self.client.post(start, {'format': 'deck'}).status_code, 403)

    def test_faction_custom_icons_are_offered_kept_and_drawn(self):
        from .models import CustomInlineImage
        from the_keep.services import card_builder as cbuild
        # The icon is the faction's own: no FactionSheet needed.
        self.assertFalse(FactionSheet.objects.filter(faction=self.forged).exists())
        CustomInlineImage.objects.create(faction=self.forged, slot=0, name='Lantern',
                                         image=_image_upload(40, 20, 'lantern.png'))
        self.client.post(reverse('forge-card-builder-start', args=[self.card.pk]), {'format': 'deck'})
        # The builder offers the faction's icons first, by name, with their shapes.
        deck = self.client.get(self.url).context['config']['deck']
        self.assertEqual(deck['inline_keywords'][0], 'custom_image_0')
        self.assertEqual((deck['inline_icons']['custom_image_0']['label'], deck['inline_icons']['custom_image_0']['aspect']),
                         ('Lantern', 2.0))
        self.assertIn('custom_image_0', deck['inline_icon_urls'])
        # Saved text keeps it, and the front is drawn with it.
        design = cbuild.default_design('deck', title='Glow')
        design['deck']['text'] = 'Light <img data-forge-image="custom_image_0"> it.'
        self.assertEqual(self._save(design).status_code, 200)
        self.card.refresh_from_db()
        self.assertIn('data-forge-image="custom_image_0"', self.card.design['deck']['text'])
        with cbuild.card_icons(self.card):
            self.assertEqual(cbuild.design_fingerprint(self.card.design, {}), self.card.design_fingerprint)
        # Another faction's card can't use them: the icon is dropped.
        other = ForgedFaction.objects.create(designer=self.designer, faction_name='Other')
        group = ForgedDeckGroup.objects.create(piece=Piece.objects.create(faction=other, type='C', quantity=1, name='X'), name='X')
        stranger = ForgedCard.objects.create(group=group, name='S', design=design)
        self.assertNotIn('custom_image_0', cbuild.cleaned_design(stranger)['deck']['text'])
        # The Keep's synced copy (its post published from this faction) keeps it, in step.
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        entry = build_deck_plan(forged, build_piece_plan(forged))[0]
        keep_card = apply_deck_entry(entry, self.keep, self.keep_piece).cards.get()
        self.assertIn('custom_image_0', cbuild.cleaned_design(keep_card)['deck']['text'])
        with cbuild.card_icons(keep_card):
            self.assertEqual(cbuild.design_fingerprint(keep_card.design, {}), keep_card.design_fingerprint)

    def test_sync_copies_the_design_and_its_images(self):
        key = self._built_card()
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        entry = build_deck_plan(forged, build_piece_plan(forged))[0]
        group = apply_deck_entry(entry, self.keep, self.keep_piece)
        keep_card = group.cards.get()
        self.assertEqual(keep_card.design, self.card.design)
        self.assertEqual(keep_card.design_fingerprint, self.card.design_fingerprint)
        copy = keep_card.design_images.get()
        self.assertEqual((copy.key, copy.sha), (key, self.card.design_images.get().sha))
        self.assertNotEqual(copy.image.name, self.card.design_images.get().image.name)
        # Still in step with its images after the copy: the Keep wouldn't redraw it.
        self.assertEqual(cb.design_fingerprint(keep_card.design, {copy.key: copy}), keep_card.design_fingerprint)

        # A second sync replaces the Keep's copies rather than piling them up.
        old_path = copy.image.path
        ForgedCard.objects.filter(pk=self.card.pk).update(text='changed')
        forged = ForgedFaction.objects.get(pk=self.forged.pk)
        apply_deck_entry(build_deck_plan(forged, build_piece_plan(forged))[0], self.keep, self.keep_piece)
        self.assertEqual(keep_card.design_images.count(), 1)
        import os
        self.assertFalse(os.path.exists(old_path))

    def test_clone_copies_the_design_images(self):
        self._built_card()
        copy = clone_forged_faction(self.forged)
        card = ForgedCard.objects.get(group__piece__faction=copy)
        image = ForgedCardDesignImage.objects.get(card=card)
        self.assertEqual(card.design, self.card.design)
        self.assertNotEqual(image.image.name, self.card.design_images.get().image.name)
        # Same keys and content: the copied front still counts as drawn from it.
        self.assertEqual(cb.design_fingerprint(card.design, {image.key: image}), card.design_fingerprint)


@override_settings(MEDIA_ROOT=_TTS_MEDIA)
class CardSheetVectorTests(_ForgeCardBuilderBase):
    """The printable card sheet draws built cards from their design, as vectors."""

    def _sheet(self):
        from io import BytesIO
        from .pdf_engine import ForgedCardsLayoutEngine
        buf = BytesIO()
        ForgedCardsLayoutEngine(self.forged).build(buf)
        return buf.getvalue()

    def _deck_card(self, title):
        card = ForgedCard.objects.create(group=self.group, name='x', front_image=_png('d.png'))
        self.card, self.url = card, reverse('forge-card-builder', args=[card.pk])
        design = cb.default_design('deck', title=title)
        design['deck']['cost'] = ['mouse']
        self.assertEqual(self._save(design).status_code, 200)
        return card

    def test_built_cards_are_vectors_and_uploads_stay_images(self):
        import fitz
        self._built_card()                       # Custom: title "Fox Raid" over uploaded art
        self._deck_card('Sword')
        self._deck_card('Shield')
        ForgedCard.objects.create(group=self.group, name='Uploaded', front_image=_png('u.png'))
        pdf = self._sheet()
        text = fitz.open(stream=pdf, filetype='pdf')[0].get_text()
        for title in ('Fox Raid', 'Sword', 'Shield'):
            self.assertIn(title, text)           # real text, not pixels
        # Each SVG (top board, fox board, parchment box) is in the PDF once,
        # however many cards use it.
        self.assertEqual(pdf.count(b'/Subtype /Form'), 3)

    def test_art_hanging_off_a_card_is_clipped_to_it(self):
        import fitz
        from .pdf_engine import CARD_SLOT_W, CARD_SLOT_H, ForgedCardsLayoutEngine
        key = self._upload().json()['image']['key']
        design = cb.default_design('custom', title='')
        design['elements'][0].update(image=key, x=0.5, w=2.0)   # far past the right edge
        self._save(design)
        ForgedCard.objects.exclude(pk=self.card.pk).delete()
        engine = ForgedCardsLayoutEngine(self.forged)
        page = fitz.open(stream=self._sheet(), filetype='pdf')[0]
        pix = page.get_pixmap(matrix=fitz.Matrix(1, 1))
        x0, y0 = engine._card_origin(1)          # the empty cell beside it
        px = int(x0 + CARD_SLOT_W / 2)
        py = int(page.rect.height - (y0 + CARD_SLOT_H / 2))
        self.assertEqual(pix.pixel(px, py), (255, 255, 255))

    def test_sheet_cache_key_follows_designs(self):
        from .pdf_cache import fingerprint_cards
        self._built_card()
        before = fingerprint_cards(self.forged)
        ForgedCard.objects.filter(pk=self.card.pk).update(design_fingerprint='0' * 32)
        self.assertNotEqual(fingerprint_cards(self.forged), before)

    def test_render_card_fronts_redraws_only_stale_cards(self):
        from io import StringIO
        from django.core.management import call_command
        self._built_card()
        self.card.refresh_from_db()
        fresh = self.card.front_image.name
        out = StringIO()
        call_command('render_card_fronts', stdout=out)
        self.card.refresh_from_db()
        self.assertEqual(self.card.front_image.name, fresh)       # up to date: untouched
        ForgedCard.objects.filter(pk=self.card.pk).update(design_fingerprint='stale')
        call_command('render_card_fronts', stdout=out)
        self.card.refresh_from_db()
        self.assertNotEqual(self.card.front_image.name, fresh)
        self.assertNotEqual(self.card.design_fingerprint, 'stale')


@override_settings(MEDIA_ROOT=_TTS_MEDIA)
class FactionCustomIconTests(_ForgeCardBuilderBase):
    """A faction's own inline icons (CustomInlineImage) belong to the faction,
    moved there from its FactionSheet by move_custom_inline_images."""

    def setUp(self):
        super().setUp()
        self.sheet = FactionSheet.objects.create(faction=self.forged)

    def _icon(self, slot=0, name='Lantern', card_icon=False, **link):
        from .models import CustomInlineImage
        link = link or {'faction': self.forged}
        return CustomInlineImage.objects.create(slot=slot, name=name, card_icon=card_icon,
                                                image=_image_upload(20, 20, f'{name}.png'), **link)

    def _move(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('move_custom_inline_images', *args, stdout=out)
        return out.getvalue()

    def test_the_command_moves_sheet_icons_to_their_faction(self):
        old = self._icon(sheet=self.sheet)          # its old home only
        done = self._icon(slot=1, name='Done')      # already the faction's
        self.assertIn('1 icon(s) would move', self._move('--dry-run'))
        old.refresh_from_db()
        self.assertIsNone(old.faction_id)
        self.assertIn('1 icon(s) moved', self._move())
        old.refresh_from_db()
        self.assertEqual(old.faction_id, self.forged.pk)
        self.assertIn('0 icon(s) moved', self._move())   # safe to run again
        done.refresh_from_db()
        self.assertEqual(done.faction_id, self.forged.pk)

    def test_the_command_leaves_an_icon_whose_slot_is_taken(self):
        self._icon(slot=0, name='Kept')
        clash = self._icon(slot=0, name='Clash', sheet=self.sheet)
        self.assertIn('Left on its sheet: "Clash"', self._move())
        clash.refresh_from_db()
        self.assertIsNone(clash.faction_id)

    def test_icons_not_yet_moved_still_count(self):
        from .inline_images import faction_custom_images, faction_inline_images
        old = self._icon(sheet=self.sheet)
        self.assertEqual(list(faction_custom_images(self.forged)), [old])
        self.assertIn('custom_image_0', faction_inline_images(self.forged))
        self._move()
        self.assertEqual(list(faction_custom_images(self.forged)), [old])   # once, not twice

    def test_the_board_editor_adds_icons_to_the_faction(self):
        response = self.client.post(reverse('forge-custom-inline-image-add', args=[self.sheet.pk]),
                                    {'name': 'Gem', 'image': _image_upload(20, 20, 'gem.png')})
        self.assertEqual(response.status_code, 200, response.content)
        from .models import CustomInlineImage
        ci = CustomInlineImage.objects.get(name='Gem')
        self.assertEqual((ci.faction_id, ci.sheet_id), (self.forged.pk, None))
        data = self.client.get(reverse('forge-sheet-inline-images-json', args=[self.sheet.pk])).json()
        self.assertEqual(data['labels'], {'custom_image_0': 'Gem'})
        self.assertEqual(data['keywords'][0], 'custom_image_0')
        # Editing it works without a sheet link (the old check went through it).
        response = self.client.post(reverse('forge-custom-inline-image-edit', args=[ci.pk]), {'name': 'Jewel'})
        self.assertEqual(response.status_code, 200, response.content)
        ci.refresh_from_db()
        self.assertEqual(ci.name, 'Jewel')

    def test_the_limit_counts_the_factions_icons(self):
        from .limits import MAX_CUSTOM_INLINE_IMAGES
        for n in range(MAX_CUSTOM_INLINE_IMAGES):
            self._icon(slot=n, name=f'i{n}')
        response = self.client.post(reverse('forge-custom-inline-image-add', args=[self.sheet.pk]),
                                    {'name': 'One more', 'image': _image_upload(20, 20, 'more.png')})
        self.assertEqual(response.status_code, 400)

    def test_card_cost_choices_and_the_sheet_pdf_use_the_factions_icons(self):
        from .models import PhaseStep
        self._icon(card_icon=True)
        step = PhaseStep.objects.create(sheet=self.sheet, phase='birdsong', number=1,
                                        action_type=PhaseStep.ActionType.CARD)
        self.assertIn(('card_custom_image_0', 'Lantern'), step.allowed_cost_choices())
        path = pdf_engine._inline_image_path('custom_image_0', sheet=self.sheet)
        self.assertTrue(path and path.endswith('.png'))

    def test_deleting_the_sheet_keeps_the_factions_icons(self):
        icon = self._icon(sheet=self.sheet)
        self._move()
        self.sheet.delete()
        icon.refresh_from_db()
        self.assertEqual((icon.faction_id, icon.sheet_id), (self.forged.pk, None))

    def test_a_clone_has_the_icons_once_on_the_new_faction(self):
        self._icon(sheet=self.sheet)
        self._move()
        self._icon(slot=1, name='New')
        copy = clone_forged_faction(ForgedFaction.objects.get(pk=self.forged.pk))
        from .models import CustomInlineImage
        icons = CustomInlineImage.objects.filter(faction=copy).order_by('slot')
        self.assertEqual([(i.slot, i.name) for i in icons], [(0, 'Lantern'), (1, 'New')])
        self.assertEqual(icons[0].sheet_id, copy.faction_sheet.pk)   # its old sheet link follows the copy
        self.assertEqual(CustomInlineImage.objects.filter(faction=self.forged).count(), 2)
