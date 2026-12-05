from django.urls import reverse
from rest_framework import serializers

from .models import (Map, Deck, Landmark, Tweak, Hireling, Vagabond, Faction, Post,
                     ColorChoices, Law, FAQ)



class BasePostSerializer(serializers.ModelSerializer):
    designer_display_name = serializers.SerializerMethodField()
    absolute_url = serializers.SerializerMethodField()

    class Meta:
        fields = ['title', 'component', 'designer_display_name', 'absolute_url']

    def get_designer_display_name(self, obj):
        # Assuming designer is a related field, safely get the display name
        return obj.designer.display_name if obj.designer else None

    def get_absolute_url(self, obj):
        # Get the relative URL from the model's get_absolute_url method
        relative_url = obj.get_absolute_url()
        
        # Get the current request object (this is available in DRF views)
        request = self.context.get('request')
        if request:
            # Build the full URL (host + relative path)
            return request.build_absolute_uri(relative_url)
        else:
            # If no request object is available, fallback to just the relative URL
            return relative_url
class MapSerializer(BasePostSerializer):
    class Meta(BasePostSerializer.Meta):
        model = Map

class DeckSerializer(BasePostSerializer):
    class Meta(BasePostSerializer.Meta):
        model = Deck

class LandmarkSerializer(BasePostSerializer):
    class Meta(BasePostSerializer.Meta):
        model = Landmark

class TweakSerializer(BasePostSerializer):
    class Meta(BasePostSerializer.Meta):
        model = Tweak

class HirelingSerializer(BasePostSerializer):
    class Meta(BasePostSerializer.Meta):
        model = Hireling

class VagabondSerializer(BasePostSerializer):
    class Meta(BasePostSerializer.Meta):
        model = Vagabond

class FactionSerializer(BasePostSerializer):
    class Meta(BasePostSerializer.Meta):
        model = Faction


# ── Component detail API ────────────────────────────────────────────────────
# What the component detail page (views.ultimate_component_view) shows, as JSON.
# The view passes `request`, `language`, `language_code` and `translation`
# (the post's PostTranslation for that language, or None) in the context.

def _t(obj, translation, field, translated_field=None):
    """The translated value when the translation has one, else the post's own."""
    value = getattr(translation, translated_field or f'translated_{field}', None) if translation else None
    return value or getattr(obj, field)


def _person(profile):
    return {'name': profile.name, 'slug': profile.slug} if profile else None


def _choice(obj, field):
    return {'code': getattr(obj, field), 'label': getattr(obj, f'get_{field}_display')()}


class PostDetailSerializer(serializers.ModelSerializer):
    title = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    language = serializers.SerializerMethodField()
    available_languages = serializers.SerializerMethodField()
    absolute_url = serializers.SerializerMethodField()
    designer = serializers.SerializerMethodField()
    co_designers = serializers.SerializerMethodField()
    artist = serializers.SerializerMethodField()
    expansion = serializers.SerializerMethodField()
    based_on = serializers.SerializerMethodField()
    animal = serializers.SerializerMethodField()
    lore = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    color_group = serializers.SerializerMethodField()
    picture_url = serializers.SerializerMethodField()
    small_icon_url = serializers.SerializerMethodField()
    board_image_url = serializers.SerializerMethodField()
    small_board_image_url = serializers.SerializerMethodField()
    card_image_url = serializers.SerializerMethodField()
    links = serializers.SerializerMethodField()
    law_url = serializers.SerializerMethodField()
    faq_url = serializers.SerializerMethodField()
    games_total = serializers.SerializerMethodField()

    class Meta:
        model = Post
        fields = [
            'title', 'slug', 'component', 'status', 'version', 'date_updated',
            'language', 'available_languages', 'absolute_url',
            'designer', 'co_designers', 'designers_list', 'artist',
            'art_by_kyle_ferrin', 'ai_generated_art', 'official',
            'expansion', 'based_on',
            'animal', 'lore', 'description', 'color', 'color_group',
            'picture_url', 'small_icon_url', 'board_image_url', 'small_board_image_url', 'card_image_url',
            'links', 'law_url', 'faq_url', 'games_total',
        ]

    @property
    def _translation(self):
        return self.context.get('translation')

    def _absolute(self, url):
        request = self.context.get('request')
        return request.build_absolute_uri(url) if request and url else url

    def _image(self, image, version=0):
        # The model's version counter busts caches; get_fresh_image_url would
        # cost two storage calls per image.
        if not image:
            return None
        url = image.url
        return self._absolute(f'{url}?v={version}' if version else url)

    def get_title(self, obj):
        return _t(obj, self._translation, 'title')

    def get_status(self, obj):
        return _choice(obj, 'status')

    def get_language(self, obj):
        return self.context.get('language_code')

    def get_available_languages(self, obj):
        codes = [obj.language.code] if obj.language else []
        codes += [code for code in obj.translations.values_list('language__code', flat=True) if code not in codes]
        return codes

    def get_absolute_url(self, obj):
        return self._absolute(obj.get_absolute_url(language_code=self.context.get('language_code')))

    def get_designer(self, obj):
        return _person(obj.designer)

    def get_co_designers(self, obj):
        return [_person(profile) for profile in obj.co_designers.all()]

    def get_artist(self, obj):
        return _person(obj.artist)

    def get_expansion(self, obj):
        return {'title': obj.expansion.title, 'slug': obj.expansion.slug} if obj.expansion else None

    def get_based_on(self, obj):
        based_on = obj.based_on
        if not based_on:
            return None
        translated = based_on.translations.filter(language=self.context.get('language')).first()
        return {'title': _t(based_on, translated, 'title'), 'slug': based_on.slug,
                'component': based_on.component}

    def get_animal(self, obj):
        return _t(obj, self._translation, 'animal')

    def get_lore(self, obj):
        return _t(obj, self._translation, 'lore')

    def get_description(self, obj):
        return _t(obj, self._translation, 'description')

    def get_color_group(self, obj):
        # Falls back to the parent's group, as the page does.
        hex_code = obj.color_group or (obj.based_on.color_group if obj.based_on else None)
        return ColorChoices.get_color_group_by_hex(hex_code) if hex_code else None

    def get_picture_url(self, obj):
        return self._image(obj.picture)

    def get_small_icon_url(self, obj):
        return self._image(obj.small_icon, obj.small_icon_version)

    def get_board_image_url(self, obj):
        translation = self._translation
        if translation and translation.translated_board_image:
            return self._image(translation.translated_board_image, translation.translated_board_image_version)
        return self._image(obj.board_image, obj.board_image_version)

    def get_small_board_image_url(self, obj):
        translation = self._translation
        if translation and translation.translated_board_image:
            return self._image(translation.small_board_image)
        return self._image(obj.small_board_image)

    def get_card_image_url(self, obj):
        translation = self._translation
        if translation and translation.translated_card_image:
            return self._image(translation.translated_card_image, translation.translated_card_image_version)
        return self._image(obj.card_image, obj.card_image_version)

    def get_links(self, obj):
        translation = self._translation
        links = {
            'bgg': _t(obj, translation, 'bgg_link', 'bgg_link'),
            'tts': _t(obj, translation, 'tts_link', 'tts_link'),
            'pnp': _t(obj, translation, 'pnp_link', 'pnp_link'),
            'ww': obj.ww_link,
            'wr': obj.wr_link,
            'stl': obj.stl_link,
            'leder_games': obj.leder_games_link,
            'rootjam': obj.rootjam_link,
            'fr': obj.fr_link,
        }
        return {name: url for name, url in links.items() if url}

    def get_law_url(self, obj):
        language = self.context.get('language')
        if Law.objects.filter(group__post=obj).exists():
            law = Law.objects.filter(group__post=obj, language=language, prime_law=True, group__public=True).first()
        else:
            law = obj.get_linked_law(language)
        return self._absolute(law.get_absolute_url()) if law else None

    def get_faq_url(self, obj):
        language = self.context.get('language')
        if not language or not FAQ.objects.filter(post=obj, language=language).exists():
            return None
        return self._absolute(reverse('faq-view', kwargs={'slug': obj.slug, 'language_code': language.code}))

    def get_games_total(self, obj):
        return obj.get_games_queryset().count()


class FactionDetailSerializer(PostDetailSerializer):
    type = serializers.SerializerMethodField()
    complexity = serializers.SerializerMethodField()
    card_wealth = serializers.SerializerMethodField()
    aggression = serializers.SerializerMethodField()
    crafting_ability = serializers.SerializerMethodField()

    class Meta(PostDetailSerializer.Meta):
        model = Faction
        fields = PostDetailSerializer.Meta.fields + [
            'type', 'reach', 'complexity', 'card_wealth', 'aggression', 'crafting_ability',
        ]

    def get_type(self, obj):
        return _choice(obj, 'type')

    def get_complexity(self, obj):
        return _choice(obj, 'complexity')

    def get_card_wealth(self, obj):
        return _choice(obj, 'card_wealth')

    def get_aggression(self, obj):
        return _choice(obj, 'aggression')

    def get_crafting_ability(self, obj):
        return _choice(obj, 'crafting_ability')


VAGABOND_ITEMS = ['coins', 'boots', 'bag', 'tea', 'hammer', 'crossbow', 'sword', 'torch']


class VagabondDetailSerializer(PostDetailSerializer):
    ability = serializers.SerializerMethodField()
    ability_description = serializers.SerializerMethodField()
    starting_items = serializers.SerializerMethodField()
    captain_ability = serializers.SerializerMethodField()
    captain_items = serializers.SerializerMethodField()

    class Meta(PostDetailSerializer.Meta):
        model = Vagabond
        fields = PostDetailSerializer.Meta.fields + [
            'ability_item', 'ability', 'ability_description', 'starting_items',
            'captain', 'captain_ability', 'captain_items',
        ]

    def get_ability(self, obj):
        return _t(obj, self._translation, 'ability', 'ability')

    def get_ability_description(self, obj):
        return _t(obj, self._translation, 'ability_description', 'ability_description')

    def get_starting_items(self, obj):
        return {item: getattr(obj, f'starting_{item}') for item in VAGABOND_ITEMS}

    def get_captain_ability(self, obj):
        return _t(obj, self._translation, 'captain_ability', 'captain_ability')

    def get_captain_items(self, obj):
        # Captains have no torch.
        return {item: getattr(obj, f'captain_{item}') for item in VAGABOND_ITEMS if item != 'torch'}


class MapDetailSerializer(PostDetailSerializer):
    default_landmark = serializers.SerializerMethodField()

    class Meta(PostDetailSerializer.Meta):
        model = Map
        fields = PostDetailSerializer.Meta.fields + [
            'clearings', 'forests', 'river_clearings', 'building_slots', 'ruins',
            'fixed_clearings', 'default_landmark',
        ]

    def get_default_landmark(self, obj):
        landmark = obj.default_landmark
        return {'title': landmark.title, 'slug': landmark.slug} if landmark else None


class DeckDetailSerializer(PostDetailSerializer):
    class Meta(PostDetailSerializer.Meta):
        model = Deck
        fields = PostDetailSerializer.Meta.fields + ['card_total']


class LandmarkDetailSerializer(PostDetailSerializer):
    class Meta(PostDetailSerializer.Meta):
        model = Landmark
        fields = PostDetailSerializer.Meta.fields + ['card_text']


class HirelingDetailSerializer(PostDetailSerializer):
    type = serializers.SerializerMethodField()
    other_side = serializers.SerializerMethodField()

    class Meta(PostDetailSerializer.Meta):
        model = Hireling
        fields = PostDetailSerializer.Meta.fields + ['type', 'other_side']

    def get_type(self, obj):
        return _choice(obj, 'type')

    def get_other_side(self, obj):
        other_side = obj.other_side
        if not other_side:
            return None
        translated = other_side.translations.filter(language=self.context.get('language')).first()
        return {
            'title': _t(other_side, translated, 'title'),
            'slug': other_side.slug,
            'url': self._absolute(other_side.get_absolute_url(language_code=self.context.get('language_code'))),
        }


class TweakDetailSerializer(PostDetailSerializer):
    class Meta(PostDetailSerializer.Meta):
        model = Tweak


COMPONENT_DETAIL_SERIALIZERS = {
    Post.ComponentChoices.FACTION: FactionDetailSerializer,
    Post.ComponentChoices.CLOCKWORK: FactionDetailSerializer,
    Post.ComponentChoices.VAGABOND: VagabondDetailSerializer,
    Post.ComponentChoices.MAP: MapDetailSerializer,
    Post.ComponentChoices.DECK: DeckDetailSerializer,
    Post.ComponentChoices.LANDMARK: LandmarkDetailSerializer,
    Post.ComponentChoices.HIRELING: HirelingDetailSerializer,
    Post.ComponentChoices.TWEAK: TweakDetailSerializer,
}
