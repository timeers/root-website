import os
import re
import inflect
import random
import uuid



from decimal import Decimal
from urllib.parse import urlencode
from datetime import date
from PIL import Image
from dataclasses import dataclass, field
from typing import Optional
from unidecode import unidecode

from django.apps import apps
from django.conf import settings
from django.db import models, transaction
from django.db.models import (
    Count, F, ExpressionWrapper, FloatField, 
    Q, Case, When, Value, OuterRef, Subquery, Max
    )
from django.db.models.functions import Cast, Coalesce
from the_warroom.services.win_rate import points_annotations, win_rate_pct
from django.db.models.query import QuerySet 
from django.utils import timezone 
from django.utils.translation import get_language
from django.utils.text import slugify
from django.urls import reverse
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import MinValueValidator, MaxValueValidator
from django.utils.translation import gettext_lazy as _

from the_gatehouse.models import Profile, Language
from the_gatehouse.utils import int_to_alpha, int_to_roman

from .utils import (validate_hex_color, validate_png, validate_tts_save,
                    delete_old_image, hex_to_rgb, strip_formatting, DEFAULT_TITLES_TRANSLATIONS,
                )

from .services.upload_paths import (
    board_back_upload_path, board_front_upload_path,
    deck_back_upload_path, deck_sheet_upload_path, card_upload_path,
    card_front_upload_path, card_back_upload_path,
    post_icon_upload_path, post_picture_upload_path,
    post_small_upload_path,
    translation_board_back_upload_path, translation_board_front_upload_path, 
    translation_card_back_upload_path, translation_card_front_upload_path,
    translation_small_upload_path,
    piece_upload_path, tts_asset_upload_path,
    piece_figure_mesh_upload_path, piece_figure_texture_upload_path,
    card_design_image_upload_path,
)


# Stable requirements
def get_game_threshold():
    from the_gatehouse.models import Website
    return Website.get_singular_instance().game_threshold

def get_player_threshold():
    from the_gatehouse.models import Website
    return Website.get_singular_instance().player_threshold

p = inflect.engine()

def get_default_language():
    # Return the first Language object if it exists, otherwise return None
    return Language.objects.first()

def get_default_language_id():
    default_language = Language.objects.filter(code='en').values_list('id', flat=True).first()
    return default_language or None  # Return None if no default found


def convert_animals_to_singular(text):
    # Remove any instances of "and" from the input string
    text = text.replace(" and ", ", ")
    # Replace slashes with commas to unify the separator
    text = text.replace("/", ",")
    
    # Split the string by commas
    words = [word.strip() for word in text.split(",")]
    
    # Convert each word to its singular form
    singular_words = [p.singular_noun(word) or word for word in words]
    
    # Capitalize the first letter of each word
    capitalized_words = [word.title() for word in singular_words]

    # Join the words with commas except for the last one
    if len(capitalized_words) > 1:
        final_string = ", ".join(capitalized_words[:-1]) + " and " + capitalized_words[-1]
    else:
        # If there's only one word, just return it
        final_string = capitalized_words[0]
    # only return the first 50 characters
    return final_string[:50]


@dataclass
class StableCheckResult:
    stable_ready: bool
    play_count: int
    unique_players: int
    official_faction_count: int
    game_threshold: int
    player_threshold: int
    faction_threshold: int
    official_map_count: int
    map_threshold: int
    official_deck_count: int
    deck_threshold: int
    win_count: int
    loss_count: int
    official_faction_queryset: Optional[QuerySet] = field(default=None)
    unplayed_faction_queryset: Optional[QuerySet] = field(default=None)
    official_map_queryset: Optional[QuerySet] = field(default=None)
    unplayed_map_queryset: Optional[QuerySet] = field(default=None)
    official_deck_queryset: Optional[QuerySet] = field(default=None)
    unplayed_deck_queryset: Optional[QuerySet] = field(default=None) 






class ColorChoices(models.TextChoices):
    RED = ('#FF0000', _('Red'))
    ORANGE = ('#FFA500', _('Orange'))
    YELLOW = ('#FFFF00', _('Yellow'))
    GREEN = ('#008000', _('Green'))
    BLUE = ('#0000FF', _('Blue'))
    PURPLE = ('#800080', _('Purple'))
    WHITE = ('#FFFFFF', _('White'))
    GREY = ('#808080', _('Grey'))
    BLACK = ('#000000', _('Black'))
    PINK = ('#FFC0CB', _('Pink'))
    BROWN = ('#A52A2A', _('Brown'))
    TAN = ('#D2B48C', _('Tan'))

    @classmethod
    def get_color_by_name(cls, color_name):
        """
        Given a color name, return the corresponding color tuple from ColorChoices.
        Color name should be case-insensitive (e.g., 'red', 'Red', 'RED' all work).
        """
        # Normalize the input color name to be case-insensitive
        color_name = color_name.strip().capitalize()

        # Loop through each choice and match by the 'name' of the color (not the value)
        for color in cls:
            if color_name == color.name.capitalize():  # Use .capitalize() to ensure case-insensitivity
                return color
        return None
    
    @classmethod
    def get_color_group_by_hex(cls, hex_code):
        """
        Given a hex code, return the corresponding color name from ColorChoices.
        Hex code should be case-insensitive (e.g., '#ff0000', '#FF0000', '#Ff0000' all work).
        """

        # Loop through each choice and match by the 'hex' part of the color (first part of the tuple)
        for color in cls:
            if hex_code == color.value:
                return color.name.capitalize()  # Return the color name, properly capitalized
        return None


    @classmethod
    def get_color_label_by_hex(cls, hex_code):
        """
        Given a hex code, return the corresponding color label from ColorChoices.
        Hex code should be case-insensitive (e.g., '#ff0000', '#FF0000', '#Ff0000' all work).
        """

        normalized_hex = hex_code.upper()  # Make it case-insensitive
        # Loop through each choice and match by the 'hex' part of the color (first part of the tuple)
        for color in cls:
            if normalized_hex == color.value.upper():
                return color.label
        return None


class StatusChoices(models.TextChoices):
    STABLE = '1', _('Stable')
    TESTING = '2', _('Testing')
    DEVELOPMENT = '3', _('Development')
    INACTIVE = '4', _('Inactive')
    ABANDONED = '5', _('Abandoned')
    REJECTED = '8', _('Rejected')
    SUBMITTED = '9', _('Submitted')


# The statuses the TTS Library lists a post at (Stable to Inactive).
TTS_LIBRARY_STATUSES = (
    StatusChoices.STABLE, StatusChoices.TESTING,
    StatusChoices.DEVELOPMENT, StatusChoices.INACTIVE,
)

# def get_status_name_from_int(status_int):
#     # Iterate through the choices to find the matching integer
#     for status in StatusChoices:
#         if status.value == str(status_int):  # Compare as string because your choices are strings
#             return status.label
#     return None  # Return None if not found

class PostQuerySet(models.QuerySet):
    def search(self, query=None):
        if query is None or query == "":
            return self.none()
        lookups = Q(title__icontains=query) | Q(designer__discord__icontains=query)
        return self.filter(lookups)
    
class PostManager(models.Manager):
    def get_queryset(self):
        return PostQuerySet(self.model, using=self._db)
    def search(self, query=None):
        return self.get_queryset().search(query=query)

class Expansion(models.Model):
    title = models.CharField(max_length=100)
    designer = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True)
    co_designers_can_edit = models.BooleanField(default=False)
    co_designers = models.ManyToManyField(Profile, related_name="co_designed_expansions", blank=True)
    description = models.TextField(null=True, blank=True)
    lore = models.TextField(null=True, blank=True)
    slug = models.SlugField(unique=True, null=True, blank=True)
    picture = models.ImageField(upload_to='expansions', null=True, blank=True)
    bgg_link = models.CharField(max_length=400, null=True, blank=True)
    tts_link = models.CharField(max_length=400, null=True, blank=True)
    ww_link = models.CharField(max_length=400, null=True, blank=True)
    wr_link = models.CharField(max_length=400, null=True, blank=True)
    pnp_link = models.CharField(max_length=400, null=True, blank=True)
    stl_link = models.CharField(max_length=400, null=True, blank=True)
    leder_games_link = models.CharField(max_length=400, null=True, blank=True)
    rootjam_link = models.CharField(max_length=400, null=True, blank=True)
    fr_link = models.CharField(max_length=400, null=True, blank=True)
    end_date = models.DateTimeField(null=True, blank=True)
    open_roster = models.BooleanField(default=False)
    designers_list = models.CharField(max_length=1000, null=True, blank=True)
    date_modified = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['title']

    # Get groups of components for selected expansion
    def get_posts(self):
        return Post.objects.filter(expansion=self)
    def get_decks(self):
        return Deck.objects.filter(expansion=self)
    def get_maps(self):
        return Map.objects.filter(expansion=self)
    def get_hirelings(self):
        return Hireling.objects.filter(expansion=self)
    def get_vagabonds(self):
        return Vagabond.objects.filter(expansion=self)
    def get_landmarks(self):
        return Landmark.objects.filter(expansion=self)
    def get_factions(self):
        return Faction.objects.filter(expansion=self).exclude(component="Clockwork")
    def get_clockwork(self):
        return Faction.objects.filter(expansion=self, component="Clockwork")
    
    def get_absolute_url(self):
        return reverse('expansion-detail', kwargs={'slug': self.slug})
    def __str__(self):
        return self.title
    
    def count_links(self, user):

        # List of link field names you want to check
        link_fields = ['bgg_link', 'tts_link', 'ww_link', 'wr_link', "fr_link", 'pnp_link', 'stl_link', 'leder_games_link', 'rootjam_link']

        # # Only include wr_link if user is authenticated and has in_wr = True
        # if getattr(user, 'is_authenticated', False) and getattr(user.profile, 'in_weird_root', False):
        #     link_fields.append('wr_link')

        # Count how many of these fields are not None or empty
        count = 0
        for field in link_fields:
            if getattr(self, field):  # Checks if the field value is not None or empty string
                count += 1
        return count

    def get_designers_list(self):
        designers = []

        if self.designer:
            designers.append(self.designer)

        designers.extend(self.co_designers.all())

        names = [d.name for d in designers if d]

        if not names:
            return ""
        if len(names) == 1:
            return names[0]
        if len(names) == 2:
            return f"{names[0]} and {names[1]}"
        
        # 3 or more
        return ", ".join(names[:-1]) + f", and {names[-1]}"

    def save(self, *args, **kwargs):

        # Check if the image field has changed (only works if the instance is already saved)
        if self.pk:  # If the object already exists in the database
            old_instance = Expansion.objects.get(pk=self.pk)
            field_name = 'picture'

            old_image = getattr(old_instance, field_name)
            new_image = getattr(self, field_name)
            # Only delete the old file when it's being replaced by a different uploaded file.
            # Comparing by .name avoids ImageFieldFile equality quirks that could
            # otherwise delete the file when it wasn't actually changing.
            if old_image and new_image and old_image.name != new_image.name:
                delete_old_image(old_image)

        super().save(*args, **kwargs)

        # Update designers_list after save
        designers_list = self.get_designers_list()
        # print(f'Designers list {designers_list}')
        if self.designers_list != designers_list:
            # print("Designers list does not match")
            # print(f"Old:{self.designers_list}")
            # print(f"New:{designers_list}")
            self.designers_list = designers_list
            Expansion.objects.filter(pk=self.pk).update(designers_list=designers_list)

class Post(models.Model):
    
    class ComponentChoices(models.TextChoices):
        MAP = 'Map', _('Map')
        DECK = 'Deck', _('Deck')
        HIRELING = 'Hireling', _('Hireling')
        VAGABOND = 'Vagabond', _('Vagabond')
        LANDMARK = 'Landmark', _('Landmark')
        FACTION = 'Faction', _('Faction')
        CLOCKWORK = 'Clockwork', _('Clockwork')
        TWEAK = 'Tweak', _('House Rule')



    title = models.CharField(max_length=40)
    discord_channel_id = models.CharField(max_length=32, blank=True, null=True)
    designer = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, related_name='posts')
    submitted_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, blank=True, null=True, related_name='submissions')
    rejection_reason = models.TextField(blank=True, null=True)
    co_designers_can_edit = models.BooleanField(default=False)
    co_designers = models.ManyToManyField(Profile, related_name="co_designed_posts", blank=True)
    moderators = models.ManyToManyField(
        Profile,
        related_name="moderated_posts",
        blank=True,
        help_text="Profiles who can edit this post even though they do not own it.",
    )
    animal = models.CharField(max_length=50, null=True, blank=True)
    slug = models.SlugField(unique=True, null=True, blank=True)
    expansion = models.ForeignKey(Expansion, on_delete=models.SET_NULL, null=True, blank=True, related_name='posts')
    lore = models.TextField(null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    date_posted = models.DateTimeField(default=timezone.now)
    artist = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, related_name='artist_posts', blank=True)
    art_by_kyle_ferrin = models.BooleanField(default=False)
    ai_generated_art = models.BooleanField(default=False)
    official = models.BooleanField(default=False)
    in_root_digital = models.BooleanField(default=False)
    status = models.CharField(max_length=15 , default=StatusChoices.DEVELOPMENT, choices=StatusChoices.choices)
    version = models.CharField(max_length=40, blank=True, null=True)
    language = models.ForeignKey(Language, on_delete=models.SET_DEFAULT, null=True, blank=True, default=get_default_language)

    bgg_link = models.CharField(max_length=400, null=True, blank=True)
    tts_link = models.CharField(max_length=400, null=True, blank=True)
    ww_link = models.CharField(max_length=400, null=True, blank=True)
    wr_link = models.CharField(max_length=400, null=True, blank=True)
    pnp_link = models.CharField(max_length=400, null=True, blank=True)
    stl_link = models.CharField(max_length=400, null=True, blank=True)
    leder_games_link = models.CharField(max_length=400, null=True, blank=True)
    rootjam_link = models.CharField(max_length=400, null=True, blank=True)
    fr_link = models.CharField(max_length=400, null=True, blank=True)
    based_on = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True)
    # Admin-only (kept out of every form, including the Django admin). Built by the
    # site (the keep builder or the forge sync) or uploaded and reviewed on the
    # post's TTS JSON page, then served to the in-game TTS loader exactly as
    # stored -- including any LuaScript an admin accepted.
    tts_json = models.JSONField(
        null=True, blank=True,
        validators=[validate_tts_save],
        help_text=(
            "A TTS save or Save Object file (must contain ObjectStates), served as stored to the in-game "
            "TTS Library. Generate it or upload it on the post's TTS JSON page. Uploaded maps carry their "
            "own tags (\"Map Object\", \"RTT Map\", \"Ruin\", \"Clearing Marker\", \"Suit: fox|rabbit|mouse|bird\") "
            "and an optional \"BoardLayout\" key -- see tts/BOARD_LAYOUT.md."
        ),
    )
    # Derived from tts_json whenever it's written (never part of it): where it
    # came from, plus what the loader needs (deck roles, map board, ...). See
    # the_keep/services/tts_inspect.py.
    tts_info = models.JSONField(null=True, blank=True)
    small_icon = models.ImageField(upload_to=post_icon_upload_path, null=True, blank=True)

    picture = models.ImageField(upload_to=post_picture_upload_path, null=True, blank=True)
    board_image = models.ImageField(upload_to=board_front_upload_path, null=True, blank=True)
    card_image = models.ImageField(upload_to=card_front_upload_path, null=True, blank=True)
    board_2_image = models.ImageField(upload_to=board_back_upload_path, null=True, blank=True)
    card_2_image = models.ImageField(upload_to=card_back_upload_path, null=True, blank=True)
    board_image_version = models.PositiveIntegerField(default=0)
    card_image_version = models.PositiveIntegerField(default=0)
    board_2_image_version = models.PositiveIntegerField(default=0)
    card_2_image_version = models.PositiveIntegerField(default=0)
    small_icon_version = models.PositiveIntegerField(default=0)


    bookmarks = models.ManyToManyField(Profile, related_name='bookmarkedposts', through='PostBookmark')
    color = models.CharField(
        max_length=7,
        blank=True,
        null=True,
        validators=[validate_hex_color],
        help_text="Enter a hex color code (e.g., #RRGGBB)."
    )
    color_group = models.CharField(max_length=30, choices=ColorChoices.choices, blank=True, null=True)

    color_r = models.IntegerField(blank=True, null=True)
    color_g = models.IntegerField(blank=True, null=True)
    color_b = models.IntegerField(blank=True, null=True)
    component = models.CharField(max_length=20, choices=ComponentChoices.choices, null=True, blank=True)
    sorting = models.IntegerField(default=10)
    component_snippet = models.CharField(max_length=100, null=True, blank=True)
    designers_list = models.CharField(max_length=1000, null=True, blank=True)
    date_updated = models.DateTimeField(default=timezone.now)
    date_modified = models.DateTimeField(auto_now=True)

    small_picture = models.ImageField(upload_to=post_small_upload_path, null=True, blank=True)
    small_board_image = models.ImageField(upload_to=post_small_upload_path, null=True, blank=True)
    small_card_image = models.ImageField(upload_to=post_small_upload_path, null=True, blank=True)
    small_board_2_image = models.ImageField(upload_to=post_small_upload_path, null=True, blank=True)
    small_card_2_image = models.ImageField(upload_to=post_small_upload_path, null=True, blank=True)


    objects = PostManager()

    class Meta:
        indexes = [
            models.Index(fields=['title']),
            models.Index(fields=['designer']),
            models.Index(fields=['status']),
            models.Index(fields=['language']),
        ]


    @classmethod
    def get_color_group(cls, color_group):
        """
        Get all posts that have the same color group.
        The tolerance defines how strict the color match should be.
        """
        # Query to find posts with the same color group
        queryset = cls.objects.filter(Q(color_group=color_group) | Q(based_on__color_group=color_group))

        return queryset

    # Method to clean the animal name: remove special characters and handle plurals
    def clean_animal_name(self, name):
        # Remove special characters (keep only alphabetic characters and spaces)
        name = re.sub(r'[^a-zA-Z\s]', '', name)
       
        # Convert plural to singular
        singular_name = p.singular_noun(name) or name  # `singular_noun` returns None if no plural found
        return singular_name

    def matching_animals(self):
        # Check if animal is None or empty
        if not self.animal:
            return Post.objects.none()  # or return an empty queryset
 
        # # Remove any instances of "and" from the animal string
        # cleaned_animal_string = self.animal.replace("and", "").strip()

        base_animal_string = self.animal or ""
        
        # Add translated animals from all translations
        translated_animals = [
            t.translated_animal for t in self.translations.all()
            if t.translated_animal
        ]
        all_animals_combined = " ".join([base_animal_string] + translated_animals)

        # Clean out "and" and extra spaces
        cleaned_animal_string = all_animals_combined.replace(" and ", " ").strip()

        # Split the animal into individual animals and clean them
        animals_list = cleaned_animal_string.split()
        cleaned_animals_list = [self.clean_animal_name(animal) for animal in animals_list]
 
        # Build the query to check if the cleaned animals appear in other objects
        query = Q()
        for animal in cleaned_animals_list:
            query |= Q(animal__icontains=animal)|Q(translations__translated_animal__icontains=animal)
 
        # Query other objects that contain at least one of the cleaned animals
        return Post.objects.filter(query).exclude(id=self.id).distinct()


    def count_links(self, user):

        # List of link field names you want to check
        link_fields = ['bgg_link', 'tts_link', 'ww_link', 'wr_link', "fr_link", 'pnp_link', 'stl_link', 'leder_games_link', 'rootjam_link']

        # # Only include wr_link if user is authenticated and has in_wr = True
        # if getattr(user, 'is_authenticated', False) and getattr(user.profile, 'in_weird_root', False):
        #     link_fields.append('wr_link')

        # Count how many of these fields are not None or empty
        count = 0
        for field in link_fields:
                if getattr(self, field):  # Checks if the field value is not None or empty string
                    count += 1
        
        return count

    def warriors(self):
        return Piece.objects.filter(parent=self, type=Piece.TypeChoices.WARRIOR)
    def buildings(self):
        return Piece.objects.filter(parent=self, type=Piece.TypeChoices.BUILDING)
    def tokens(self):
        return Piece.objects.filter(parent=self, type=Piece.TypeChoices.TOKEN)
    def cards(self):
        return Piece.objects.filter(parent=self, type=Piece.TypeChoices.CARD)
    def otherpieces(self):
        return Piece.objects.filter(parent=self, type=Piece.TypeChoices.OTHER)

    def delete(self, *args, **kwargs):
        for piece in self.pieces.all():
            if piece.small_icon:
                piece_image = getattr(piece, "small_icon")
                delete_old_image(piece_image)

        # Delete the old image file from storage before deleting the instance
        image_fields = ['card_image', 'picture', 'small_icon', 'board_image', 'board_2_image', 'card_2_image']
        for field_name in image_fields:
            post_image = getattr(self, field_name)

            # The image has changed, so check if it's not a default image
            if post_image and not post_image.name.startswith('default_images/'):
                # Delete non-default images
                print(f'deleting {post_image}')
                delete_old_image(post_image)
            else:
                print(f'not deleting {post_image}')
        
        # Now delete the post instance
        super().delete(*args, **kwargs)


    def save(self, *args, **kwargs):
        # Check if the image field has changed
        if self.pk:  # If the object already exists in the database
            old_instance = Post.objects.get(pk=self.pk)
            # List of fields to check and delete old images if necessary
            image_fields = ['card_image', 'picture', 'small_icon', 'board_image', 'board_2_image', 'card_2_image']
            versioned_image_fields = {
                'board_image': 'board_image_version',
                'board_2_image': 'board_2_image_version',
                'card_image': 'card_image_version',
                'card_2_image': 'card_2_image_version',
                'small_icon': 'small_icon_version',
            }
            for field_name in image_fields:
                old_image = getattr(old_instance, field_name)
                new_image = getattr(self, field_name)
                if old_image != new_image:
                    # The image has changed, so check if it's not a default image
                    if old_image and not old_image.name.startswith('default_images/'):
                        # Delete non-default images
                        self._delete_old_image(old_image)
                    version_attr = versioned_image_fields.get(field_name)
                    if version_attr and getattr(self, version_attr) == getattr(old_instance, version_attr):
                        # Caller didn't bump the version explicitly; do it for them so
                        # forge-side sync can detect that the keep image was replaced.
                        setattr(self, version_attr, (getattr(self, version_attr) or 0) + 1)
            # Leaving SUBMITTED means the post was reviewed. Only an approval
            # (a move to a real, active status) counts as a new post — a
            # rejection (SUBMITTED -> REJECTED) is not, so it must not trigger
            # the "New Post" announcement / approval DM / designer promotion.
            if (old_instance.status == StatusChoices.SUBMITTED
                    and self.status not in (StatusChoices.SUBMITTED, StatusChoices.REJECTED)):
                new_post = True
                approved_from_submitted = True
            else:
                new_post = False
                approved_from_submitted = False
            # Transition into Stable (from any other status) on an existing post.
            # Compare as strings: some callers set status to the raw int 1 rather
            # than StatusChoices.STABLE ('1'), and 1 == '1' is False in Python,
            # which would silently skip the "marked Stable" notification.
            became_stable = (str(old_instance.status) != StatusChoices.STABLE
                             and str(self.status) == StatusChoices.STABLE)
        else:
            new_post = True
            approved_from_submitted = False
            became_stable = False


        if self.color:
            rgb = hex_to_rgb(self.color)
            self.color_r, self.color_g, self.color_b = rgb

        if self.animal:
            animals = convert_animals_to_singular(self.animal)
            self.animal = animals

        if not self.language:
            language = Language.objects.first()
            self.language = language

        super().save(*args, **kwargs)

        # Update designers_list after save
        designers_list = self.get_designers_list()
        if self.designers_list != designers_list:
            self.designers_list = designers_list
            Post.objects.filter(pk=self.pk).update(designers_list=designers_list)
        # If the post is new and not in submittal status
        if new_post and self.status != StatusChoices.SUBMITTED:
            from the_gatehouse.tasks import send_rich_discord_message_task
            fields = []
            fields.append({
                    'name': 'By:',
                    'value': self.designers_list
                })
            send_rich_discord_message_task.delay(f'[{self.title}]({settings.SITE_URL}{self.get_absolute_url()})', category='New Post', title=f'New {self.component}', fields=fields)

            # Broadcast a DM to everyone opted into this component's "new post" group
            from the_databot.services.notifyservice import notify_new_component
            notify_new_component(self)

            # DM the designer if their submission was just approved (submitted -> dev)
            if approved_from_submitted:
                from the_databot.services.notifyservice import notify_post_approved
                notify_post_approved(self)

            # If the designer is registered and the post was submitted by an admin, update the designer's profile
            if self.designer.group == "P":
                self.designer.group = "E"
                self.designer.save(update_fields=["group"])

        # Broadcast a DM to everyone opted into this component's "marked Stable"
        # group. Outside the new_post block: a stable transition is on an existing
        # post, so new_post is False here.
        if became_stable:
            from the_databot.services.notifyservice import notify_component_stable
            notify_component_stable(self)


    def _delete_old_image(self, old_image):
        """Helper method to delete old image if it exists."""
        if not old_image.name.startswith('default_images/'):
            if old_image and os.path.exists(old_image.path):
                os.remove(old_image.path)
                print(f"Old image deleted: {old_image}")
        else:
            print(f"Default image saved: {old_image}")


    def _resize_image(self, image_field, max_size):
        """Helper method to resize the image if necessary."""
        try:
            if image_field and os.path.exists(image_field.path):  # Check if the image exists
                img = Image.open(image_field.path)

                # Resize if the image is larger than the max_size
                if img.height > max_size or img.width > max_size:
                    # Calculate the new size while maintaining the aspect ratio
                    if img.width > img.height:
                        ratio = max_size / img.width
                        new_size = (max_size, int(img.height * ratio))
                    else:
                        ratio = max_size / img.height
                        new_size = (int(img.width * ratio), max_size)

                    # Resize image and save
                    img = img.resize(new_size, Image.LANCZOS)
                    img.save(image_field.path)
                    print(f'Resized image saved at: {image_field.path}')
                else:
                    print(f'Original image saved at: {image_field.path}')
        except Exception as e:
            print(f"Error resizing image: {e}")

    def get_absolute_url(self, language_code=None):
        # Determine the base URL
        match self.component:
            case "Map":
                url = reverse('map-detail', kwargs={'slug': self.slug})
            case "Deck":
                url = reverse('deck-detail', kwargs={'slug': self.slug})
            case "Landmark":
                url = reverse('landmark-detail', kwargs={'slug': self.slug})
            case "Tweak":
                url = reverse('tweak-detail', kwargs={'slug': self.slug})
            case "Hireling":
                url = reverse('hireling-detail', kwargs={'slug': self.slug})        
            case "Vagabond":
                url = reverse('vagabond-detail', kwargs={'slug': self.slug})
            case "Clockwork":
                url = reverse('clockwork-detail', kwargs={'slug': self.slug})
            case _:
                url = reverse('faction-detail', kwargs={'slug': self.slug})

        # Append language_code if provided
        if language_code:
            query = urlencode({'lang': language_code})
            url = f"{url}?{query}"

        return url


    def get_edit_url(self):
        match self.component:
            case "Map":
                return reverse('map-update', kwargs={'slug': self.slug})
            case "Deck":
                return reverse('deck-update', kwargs={'slug': self.slug})
            case "Landmark":
                return reverse('landmark-update', kwargs={'slug': self.slug})
            case "Tweak":
                return reverse('tweak-update', kwargs={'slug': self.slug})
            case "Hireling":
                return reverse('hireling-update', kwargs={'slug': self.slug})        
            case "Vagabond":
                return reverse('vagabond-update', kwargs={'slug': self.slug})
            case "Clockwork":
                return reverse('clockwork-update', kwargs={'slug': self.slug})
            case _:
                return reverse('faction-update', kwargs={'slug': self.slug})

    def get_games_url(self):
        match self.component:
            case "Map":
                return reverse('map-games', kwargs={'slug': self.slug})
            case "Deck":
                return reverse('deck-games', kwargs={'slug': self.slug})
            case "Landmark":
                return reverse('landmark-games', kwargs={'slug': self.slug})
            case "Tweak":
                return reverse('tweak-games', kwargs={'slug': self.slug})
            case "Hireling":
                return reverse('hireling-games', kwargs={'slug': self.slug})        
            case "Vagabond":
                return reverse('vagabond-games', kwargs={'slug': self.slug})
            case "Clockwork":
                return reverse('clockwork-games', kwargs={'slug': self.slug})
            case _:
                return reverse('faction-games', kwargs={'slug': self.slug})

 
    def __str__(self):
        return self.title
    
    
    def get_plays_queryset(self):
        match self.component:
            case "Map" | "Deck" | "Landmark" | "Tweak" | "Hireling":
                return self.games.order_by('-date_posted') 
            case "Faction" | "Vagabond" | "Clockwork":
                return self.efforts.order_by('-date_posted') 
            case _:
                return Post.objects.none()  # or return an empty queryset

    def get_games_queryset(self):
        Game = apps.get_model('the_warroom', 'Game')
        Effort = apps.get_model('the_warroom', 'Effort')
        match self.component:
            case "Map" | "Deck" | "Landmark" | "Tweak" | "Hireling":
                return self.games.order_by('-date_posted')  # Return a queryset directly
            case "Vagabond":
                # Use an id__in subquery so games with multiple matching efforts
                # are not returned more than once (see Profile.get_games_queryset).
                game_ids = Effort.objects.filter(
                    vagabond=self, game__final=True
                ).values_list('game', flat=True)
                return Game.objects.filter(id__in=game_ids).order_by('-date_posted')
            case "Faction" | "Clockwork":
                game_ids = Effort.objects.filter(
                    faction=self, game__final=True
                ).values_list('game', flat=True)
                return Game.objects.filter(id__in=game_ids).order_by('-date_posted')

            case _:
                return Game.objects.none()  # No games if no component matches

    def plays(self):
        plays = self.get_plays_queryset()
        return plays.count() if plays else 0
    
    def get_designers_list(self):
        designers = [self.designer] + list(self.co_designers.all())
        names = [d.name for d in designers]

        if len(names) == 0:
            return ""
        if len(names) == 1:
            return names[0]
        if len(names) == 2:
            return f"{names[0]} and {names[1]}"
        
        # 3 or more
        return ", ".join(names[:-1]) + f", and {names[-1]}"
    
    def fan_prefix(self):
        return "" if self.official else "Fan "

    def get_meta_description(self, language=None):
        raise NotImplementedError("Subclass must implement this.")

    def get_translated_field(self, field_name, language=None):
        """
        Returns the translated field if available for the given language,
        otherwise returns the default field on the object.
        """
        if field_name != 'ability' and field_name != 'ability_description' and field_name != 'bgg_link' and field_name != 'pnp_link' and field_name != 'tts_link':
            translated_field_name = f"translated_{field_name}"
        else:
            translated_field_name = field_name

        if language:
            translation = self.translations.filter(language=language).first()
            if translation:
                value = getattr(translation, translated_field_name, None)
                if value:
                    return value

        # fallback to original post
        return getattr(self, field_name)

    def get_translated_image_url(self, field_name, language=None):
        """
        Returns the URL of a translated image field, or default if not available.
        Returns None if no image exists.
        """
        image_field = self.get_translated_field(field_name, language)
        if image_field:
            try:
                return image_field.url
            except ValueError:  # in case the file is missing
                return None
        return None

    def get_linked_law(self, language):
        """""
        Returns the linked law for that language if any
        """""
        return self.linked_laws.filter(language=language).last()
    
    def has_only_one_card(self) -> bool:
        cards = list(
            self.pieces.filter(type=Piece.TypeChoices.CARD).values_list('id', flat=True)[:2]
        )
        return len(cards) == 1



    class Meta:
        ordering = ['sorting', '-official', 'status', '-date_posted', 'id']



class PostTranslation(models.Model):
    post = models.ForeignKey(Post, related_name='translations', on_delete=models.CASCADE)
    date_modified = models.DateTimeField(auto_now=True)
    language = models.ForeignKey(Language, on_delete=models.CASCADE)
    designer = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name='translations')

    translated_title = models.CharField(max_length=40, null=True, blank=True)

    translated_board_image = models.ImageField(upload_to=translation_board_front_upload_path, null=True, blank=True)
    translated_card_image = models.ImageField(upload_to=translation_card_front_upload_path, null=True, blank=True)
    translated_board_2_image = models.ImageField(upload_to=translation_board_back_upload_path, null=True, blank=True)
    translated_card_2_image = models.ImageField(upload_to=translation_card_back_upload_path, null=True, blank=True)
    # Mirrors the per-image version pattern on Faction so the forge sync diff
    # can compare against the source `preview_version` instead of file paths
    # (which always differ because the forge preview and the translation copy
    # live under different upload paths). Bumped by the sync save flow when
    # the matching image is copied from the forge. card_2 isn't currently
    # produced by the forge but is wired in for future symmetry.
    translated_board_image_version = models.PositiveIntegerField(default=0)
    translated_card_image_version = models.PositiveIntegerField(default=0)
    translated_board_2_image_version = models.PositiveIntegerField(default=0)
    translated_card_2_image_version = models.PositiveIntegerField(default=0)
    
    translated_lore = models.TextField(null=True, blank=True)
    translated_description = models.TextField(null=True, blank=True)
    translated_animal = models.CharField(max_length=25, null=True, blank=True)

    ability = models.CharField(max_length=150, null=True, blank=True)
    ability_description = models.TextField(null=True, blank=True)

    captain_ability = models.TextField(null=True, blank=True)

    bgg_link = models.CharField(max_length=400, null=True, blank=True)
    tts_link = models.CharField(max_length=400, null=True, blank=True)
    pnp_link = models.CharField(max_length=400, null=True, blank=True)

    version = models.CharField(max_length=40, blank=True, null=True)

    small_board_image = models.ImageField(upload_to=translation_small_upload_path, null=True, blank=True)
    small_card_image = models.ImageField(upload_to=translation_small_upload_path, null=True, blank=True)
    small_board_2_image = models.ImageField(upload_to=translation_small_upload_path, null=True, blank=True)
    small_card_2_image = models.ImageField(upload_to=translation_small_upload_path, null=True, blank=True)

    class Meta:
        unique_together = ('post', 'language')
        indexes = [
            models.Index(fields=['language', 'translated_title']),
            models.Index(fields=['post', 'language']),
        ]

    def __str__(self):
        if self.translated_title:
            return self.translated_title
        else:
            return f'{self.post.title} ({self.language.code})'

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        parent_url = self.post.get_absolute_url()
        translation_url = parent_url + f'?lang={self.language.code}'
        return translation_url
    

class PostBookmark(models.Model):
    player = models.ForeignKey(Profile, on_delete=models.CASCADE)
    post = models.ForeignKey(Post, on_delete=models.CASCADE)
    public = models.BooleanField(default=False)
    date_posted = models.DateTimeField(default=timezone.now)
    date_modified = models.DateTimeField(auto_now=True)
    def __str__(self):
        return f"{self.player.name}: {self.post.title} - {self.post.designer.name}"




class Deck(Post):
    card_total = models.PositiveIntegerField()
    def save(self, *args, **kwargs):
        self.component = 'Deck'  # Set the component type
        self.sorting = 3
        if not self.picture:
            self.picture = 'default_images/deck.png'
        self.component_snippet = f"{self.card_total} Card"

        super().save(*args, **kwargs)  # Call the parent save method


    def stable_check(self):
       
        game_threshold = get_game_threshold()
        player_threshold = get_player_threshold()

        official_factions = Faction.objects.filter(official=True, status=1, component="Faction")
        # This is the "threshold" of all official factions (e.g., total possible)
        faction_threshold = official_factions.count()
        # This filters official factions that have actually appeared in games using this deck
        official_faction_queryset = official_factions.filter(
            efforts__game__deck=self
        ).distinct()
        # And this is the count
        official_faction_count = official_faction_queryset.count()
        unplayed_faction_queryset = official_factions.exclude(
            id__in=official_faction_queryset.values_list('id', flat=True)
        )
        
        official_maps = Map.objects.filter(official=True, status=1)
        map_threshold = official_maps.count()
        official_map_queryset = official_maps.filter(
            games__deck=self
        ).distinct()
        official_map_count = official_map_queryset.count()
        unplayed_map_queryset = official_maps.exclude(
            id__in=official_map_queryset.values_list('id', flat=True)
        )

        deck_threshold = 0
        official_deck_count = 0

        plays = self.get_plays_queryset()
        unique_players = plays.aggregate(
                    total_players=Count('efforts__player', distinct=True)
                )['total_players']
        
        play_count = plays.count()

        win_count = 1
        loss_count = 1

        meets_play_count = play_count >= game_threshold
        meets_player_count = unique_players >= player_threshold
        has_all_factions = official_faction_count >= faction_threshold
        has_all_maps = official_map_count >= map_threshold
        has_all_decks = official_deck_count >= deck_threshold
        has_wins_and_losses = win_count != 0 and loss_count != 0
        is_not_already_stable = self.status != 'Stable'

        stable_ready = all([
            meets_play_count,
            meets_player_count,
            has_all_factions,
            has_all_maps,
            has_all_decks,
            has_wins_and_losses,
            is_not_already_stable,
        ])


        result = StableCheckResult(
            stable_ready=stable_ready,
            play_count=play_count,
            unique_players=unique_players,
            official_faction_count=official_faction_count,
            game_threshold=game_threshold,
            player_threshold=player_threshold,
            faction_threshold=faction_threshold,
            official_map_count=official_map_count,
            map_threshold=map_threshold,
            official_deck_count=official_deck_count,
            deck_threshold=deck_threshold,
            win_count=win_count,
            loss_count=loss_count,
            official_faction_queryset=official_faction_queryset,
            unplayed_faction_queryset=unplayed_faction_queryset,
            official_map_queryset=official_map_queryset,
            unplayed_map_queryset=unplayed_map_queryset
        )
        return result


    def get_meta_description(self, language=None):
        designers = self.get_designers_list()
        base = f"{self.card_total} Card {self.fan_prefix()}Deck by {designers}"
        lore = self.get_translated_field("lore", language)
        description = self.get_translated_field("description", language)
        extra = lore or description or ""
        return f"{base} - {extra}" if extra else base

    def get_meta_image_url(self, language=None):
        return self.get_translated_image_url("card_image", language) or \
               (self.picture.url if self.picture else None)


class Landmark(Post):
    card_text = models.TextField(blank=True, null=True)
    def save(self, *args, **kwargs):
        self.component = 'Landmark'  # Set the component type
        self.sorting = 5
        if not self.picture:
            self.picture = 'default_images/landmark.png'
    
        super().save(*args, **kwargs)  # Call the parent save method

    def stable_check(self):

        game_threshold = get_game_threshold()
        player_threshold = get_player_threshold()

        official_factions = Faction.objects.filter(official=True, status=1, component="Faction")
        faction_threshold = official_factions.count()
        official_faction_queryset = official_factions.filter(efforts__game__landmarks=self).distinct()
        official_faction_count = official_faction_queryset.count()
        unplayed_faction_queryset = official_factions.exclude(
            id__in=official_faction_queryset.values_list('id', flat=True)
        )

        official_maps = Map.objects.filter(official=True, status=1)
        map_threshold = official_maps.count()
        official_map_queryset = official_maps.filter(games__landmarks=self).distinct()
        official_map_count = official_map_queryset.count()
        unplayed_map_queryset = official_maps.exclude(
            id__in=official_map_queryset.values_list('id', flat=True)
        )

        official_decks = Deck.objects.filter(official=True, status=1)
        deck_threshold = official_decks.count() - 1
        official_deck_queryset = official_decks.filter(games__landmarks=self).distinct()
        official_deck_count = official_deck_queryset.count()
        unplayed_deck_queryset = official_decks.exclude(
            id__in=official_deck_queryset.values_list('id', flat=True)
        )

        plays = self.get_plays_queryset()
        unique_players = plays.aggregate(
                    total_players=Count('efforts__player', distinct=True)
                )['total_players']
        

        play_count = plays.count()


        win_count = 1
        loss_count = 1

        meets_play_count = play_count >= game_threshold
        meets_player_count = unique_players >= player_threshold
        has_all_factions = official_faction_count >= faction_threshold
        has_all_maps = official_map_count >= map_threshold
        has_all_decks = official_deck_count >= deck_threshold
        has_wins_and_losses = win_count != 0 and loss_count != 0
        is_not_already_stable = self.status != 'Stable'

        stable_ready = all([
            meets_play_count,
            meets_player_count,
            has_all_factions,
            has_all_maps,
            has_all_decks,
            has_wins_and_losses,
            is_not_already_stable,
        ])


        result = StableCheckResult(
            stable_ready=stable_ready,
            play_count=play_count,
            unique_players=unique_players,
            official_faction_count=official_faction_count,
            game_threshold=game_threshold,
            player_threshold=player_threshold,
            faction_threshold=faction_threshold,
            official_map_count=official_map_count,
            map_threshold=map_threshold,
            official_deck_count=official_deck_count,
            deck_threshold=deck_threshold,
            win_count=win_count,
            loss_count=loss_count,
            official_faction_queryset=official_faction_queryset,
            unplayed_faction_queryset=unplayed_faction_queryset,
            official_map_queryset=official_map_queryset,
            unplayed_map_queryset=unplayed_map_queryset,
            official_deck_queryset=official_deck_queryset,
            unplayed_deck_queryset=unplayed_deck_queryset
        )
        return result

    def get_meta_description(self, language=None):
        designers = self.get_designers_list()
        base = f"{self.fan_prefix()}Landmark by {designers}"
        card_text = self.get_translated_field("card_text", language)
        lore = self.get_translated_field("lore", language)
        description = self.get_translated_field("description", language)
        extra = card_text or lore or description or ""

        return f"{base} - {extra}" if extra else base

    def get_meta_image_url(self, language=None):
        return self.get_translated_image_url("card_image", language) or \
               self.get_translated_image_url("board_image", language) or \
               (self.picture.url if self.picture else None)

class Tweak(Post):
    def save(self, *args, **kwargs):
        self.component = 'Tweak'  # Set the component type
        self.sorting = 8
        if not self.picture:
            self.picture = 'default_images/tweak.png'

        super().save(*args, **kwargs)  # Call the parent save method

    def stable_check(self):

        game_threshold = get_game_threshold()
        player_threshold = get_player_threshold()
        if self.based_on:
            official_factions = Faction.objects.filter(official=True, status=1, component="Faction").exclude(pk=self.based_on.pk)
        else:
            official_factions = Faction.objects.filter(official=True, status=1, component="Faction")
        faction_threshold = official_factions.count()
        official_faction_queryset = official_factions.filter(efforts__game__tweaks=self).distinct()
        official_faction_count = official_faction_queryset.count()
        unplayed_faction_queryset = official_factions.exclude(
            id__in=official_faction_queryset.values_list('id', flat=True)
        )


        official_maps = Map.objects.filter(official=True, status=1)
        map_threshold = official_maps.count()
        official_map_queryset = official_maps.filter(games__tweaks=self).distinct()
        official_map_count = official_map_queryset.count()
        unplayed_map_queryset = official_maps.exclude(
            id__in=official_map_queryset.values_list('id', flat=True)
        )

        official_decks = Deck.objects.filter(official=True, status=1)
        deck_threshold = official_decks.count() - 1
        official_deck_queryset = official_decks.filter(games__tweaks=self).distinct()
        official_deck_count = official_deck_queryset.count()
        unplayed_deck_queryset = official_decks.exclude(
            id__in=official_deck_queryset.values_list('id', flat=True)
        )

        plays = self.get_plays_queryset()
        unique_players = plays.aggregate(
                    total_players=Count('efforts__player', distinct=True)
                )['total_players']
        

        play_count = plays.count()



        win_count = 1
        loss_count = 1

        meets_play_count = play_count >= game_threshold
        meets_player_count = unique_players >= player_threshold
        has_all_factions = official_faction_count >= faction_threshold
        has_all_maps = official_map_count >= map_threshold
        has_all_decks = official_deck_count >= deck_threshold
        has_wins_and_losses = win_count != 0 and loss_count != 0
        is_not_already_stable = self.status != 'Stable'

        stable_ready = all([
            meets_play_count,
            meets_player_count,
            has_all_factions,
            has_all_maps,
            has_all_decks,
            has_wins_and_losses,
            is_not_already_stable,
        ])


        result = StableCheckResult(
            stable_ready=stable_ready,
            play_count=play_count,
            unique_players=unique_players,
            official_faction_count=official_faction_count,
            game_threshold=game_threshold,
            player_threshold=player_threshold,
            faction_threshold=faction_threshold,
            official_map_count=official_map_count,
            map_threshold=map_threshold,
            official_deck_count=official_deck_count,
            deck_threshold=deck_threshold,
            win_count=win_count,
            loss_count=loss_count,
            official_faction_queryset=official_faction_queryset,
            unplayed_faction_queryset=unplayed_faction_queryset,
            official_map_queryset=official_map_queryset,
            unplayed_map_queryset=unplayed_map_queryset,
            official_deck_queryset=official_deck_queryset,
            unplayed_deck_queryset=unplayed_deck_queryset
        )
        return result


        # if play_count >= game_threshold and self.status != 'Stable' and unique_players >= player_threshold and official_faction_count >= faction_threshold and official_map_count >= map_threshold and official_deck_count >= deck_threshold:
        #     stable_ready = True
        # else:
        #     stable_ready = False
        # print(f'Stable Ready: {stable_ready}, Plays: {play_count}/{game_threshold}, Players: {unique_players}/{player_threshold}, Official Factions: {official_faction_count}/{faction_threshold}')
        # return (stable_ready, play_count, unique_players, official_faction_count, game_threshold, player_threshold, faction_threshold, official_map_count, map_threshold, official_deck_count, deck_threshold)
    def get_meta_description(self, language=None):
        designers = self.get_designers_list()
        base = f"House Rule by {designers}"

        lore = self.get_translated_field("lore", language)
        description = self.get_translated_field("description", language)
        extra = lore or description or ""

        return f"{base} - {extra}" if extra else base
    
    def get_meta_image_url(self, language=None):
        return (self.picture.url if self.picture else None)

class Map(Post):
    clearings = models.PositiveIntegerField(default=12)
    forests = models.PositiveIntegerField(blank=True, null=True)
    river_clearings = models.PositiveIntegerField(blank=True, null=True)
    building_slots = models.PositiveIntegerField(blank=True, null=True)
    ruins = models.PositiveIntegerField(blank=True, null=True, default=4)
    fixed_clearings = models.BooleanField(default=False)
    default_landmark = models.ForeignKey(Landmark, on_delete=models.PROTECT, null=True, blank=True)
    # The map builder's layout (VP track, items, clearings, forests, buildings),
    # in 0-1 image coordinates; the site generates the TTS JSON from it. See
    # the_keep/services/tts_map.py.
    tts_builder = models.JSONField(null=True, blank=True)
    # Its setup card's text (the_keep/services/map_setup_card.py): the card's
    # images are the post's card_image / card_2_image. card_fingerprint is what
    # those were rendered from: for a Forge map, which Forge card they are.
    map_card = models.JSONField(default=dict, blank=True)
    card_fingerprint = models.CharField(max_length=32, blank=True, default='')
    def save(self, *args, **kwargs):
        self.component = 'Map'  # Set the component type
        self.sorting = 2
        if not self.picture:
            self.picture = 'default_images/map.png'

        self.component_snippet = f"{self.clearings} Clearing"

        
        super().save(*args, **kwargs)








    def stable_check(self):

        game_threshold = get_game_threshold()
        player_threshold = get_player_threshold()

        official_factions = Faction.objects.filter(official=True, status=1, component="Faction")
        faction_threshold = official_factions.count()
        official_faction_queryset = official_factions.filter(efforts__game__map=self).distinct()
        official_faction_count = official_faction_queryset.count()
        unplayed_faction_queryset = official_factions.exclude(
            id__in=official_faction_queryset.values_list('id', flat=True)
        )


        map_threshold = 0
        official_map_count = 0
        
        official_decks = Deck.objects.filter(official=True, status=1)
        deck_threshold = official_decks.count() - 1
        official_deck_queryset = official_decks.filter(games__map=self).distinct()
        official_deck_count = official_deck_queryset.count()
        unplayed_deck_queryset = official_decks.exclude(
            id__in=official_deck_queryset.values_list('id', flat=True)
        )
       
        plays = self.get_plays_queryset()

        unique_players = plays.aggregate(
                    total_players=Count('efforts__player', distinct=True)
                )['total_players']
        
        play_count = plays.count()



        win_count = 1
        loss_count = 1

        meets_play_count = play_count >= game_threshold
        meets_player_count = unique_players >= player_threshold
        has_all_factions = official_faction_count >= faction_threshold
        has_all_maps = official_map_count >= map_threshold
        has_all_decks = official_deck_count >= deck_threshold
        has_wins_and_losses = win_count != 0 and loss_count != 0
        is_not_already_stable = self.status != 'Stable'

        stable_ready = all([
            meets_play_count,
            meets_player_count,
            has_all_factions,
            has_all_maps,
            has_all_decks,
            has_wins_and_losses,
            is_not_already_stable,
        ])


        result = StableCheckResult(
            stable_ready=stable_ready,
            play_count=play_count,
            unique_players=unique_players,
            official_faction_count=official_faction_count,
            game_threshold=game_threshold,
            player_threshold=player_threshold,
            faction_threshold=faction_threshold,
            official_map_count=official_map_count,
            map_threshold=map_threshold,
            official_deck_count=official_deck_count,
            deck_threshold=deck_threshold,
            win_count=win_count,
            loss_count=loss_count,
            official_faction_queryset=official_faction_queryset,
            unplayed_faction_queryset=unplayed_faction_queryset,
            official_deck_queryset=official_deck_queryset,
            unplayed_deck_queryset=unplayed_deck_queryset
        )
        return result


        # if play_count >= game_threshold and self.status != 'Stable' and unique_players >= player_threshold and official_faction_count >= faction_threshold and official_map_count >= map_threshold and official_deck_count >= deck_threshold:
        #     stable_ready = True
        # else:
        #     stable_ready = False
        # print(f'Stable Ready: {stable_ready}, Plays: {play_count}/{game_threshold}, Players: {unique_players}/{player_threshold}, Official Factions: {official_faction_count}/{faction_threshold}')
        # return (stable_ready, play_count, unique_players, official_faction_count, game_threshold, player_threshold, faction_threshold, official_map_count, map_threshold, official_deck_count, deck_threshold)
    def get_meta_description(self, language=None):
        designers = self.get_designers_list()
        base = f"{self.clearings} clearing {self.fan_prefix()}Map by {designers}"
        lore = self.get_translated_field("lore", language)
        description = self.get_translated_field("description", language)
        extra = lore or description or ""
        return f"{base} - {extra}" if extra else base

    def get_meta_image_url(self, language=None):
        return (self.picture.url if self.picture else None)

class Vagabond(Post):
    class AbilityChoices(models.TextChoices):
        NONE = 'None'
        ANY = 'Any'
        TORCH = 'Torch'
        BAG = 'Bag'
        TEA = 'Tea'
        BOOTS = 'Boots'
        COINS = 'Coins'
        SWORD = 'Sword'
        HAMMER = 'Hammer'
        CROSSBOW = 'Crossbow'
        OTHER = 'Other'


    is_vagabond = models.BooleanField(default=True)
    ability_item = models.CharField(max_length=150, choices=AbilityChoices.choices, default=AbilityChoices.NONE)
    ability = models.CharField(max_length=150)
    ability_description = models.TextField(null=True, blank=True)
    # Cached leaderboard inputs (coalition formula); see calculate_and_cache_winrate.
    cached_winrate = models.FloatField(null=True, blank=True, db_index=True)
    cached_plays = models.IntegerField(null=True, blank=True, db_index=True)
    cached_tourney_points = models.FloatField(null=True, blank=True)
    # Per-platform cached leaderboard inputs, maintained alongside the overall
    # cached_* fields by calculate_and_cache_winrate.
    cached_irl_winrate = models.FloatField(null=True, blank=True, db_index=True)
    cached_irl_plays = models.IntegerField(null=True, blank=True, db_index=True)
    cached_irl_tourney_points = models.FloatField(null=True, blank=True)
    cached_dwd_winrate = models.FloatField(null=True, blank=True, db_index=True)
    cached_dwd_plays = models.IntegerField(null=True, blank=True, db_index=True)
    cached_dwd_tourney_points = models.FloatField(null=True, blank=True)
    cached_tts_winrate = models.FloatField(null=True, blank=True, db_index=True)
    cached_tts_plays = models.IntegerField(null=True, blank=True, db_index=True)
    cached_tts_tourney_points = models.FloatField(null=True, blank=True)
    starting_coins = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(4)])
    starting_boots = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(4)])
    starting_bag = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(4)])
    starting_tea = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(4)])
    starting_hammer = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(4)])
    starting_crossbow = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(4)])
    starting_sword = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(4)])
    starting_torch = models.PositiveIntegerField(default=1, validators=[MinValueValidator(0),MaxValueValidator(2)])
    
    captain = models.BooleanField(default=False)
    captain_ability = models.TextField(null=True, blank=True)
    captain_coins = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(2)])
    captain_boots = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(2)])
    captain_bag = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(2)])
    captain_tea = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(2)])
    captain_hammer = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(2)])
    captain_crossbow = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(2)])
    captain_sword = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0),MaxValueValidator(2)])
    
    def save(self, *args, **kwargs):
        self.component = 'Vagabond'  # Set the component type
        self.sorting = 4
        if not self.picture or self.picture == 'default_images/animals/default_animal.png':
            self.picture = animal_default_picture(self)


        super().save(*args, **kwargs)  # Call the parent save method

    
    def wins(self):
        # plays = self.get_plays_queryset()
        # wins = plays.filter(win=True, game__test_match=False)
        wins = self.efforts.filter(win=True, game__test_match=False, game__final=True)
        return wins.count()
    
    def losses(self):
        # plays = self.get_plays_queryset()
        # wins = plays.filter(win=True, game__test_match=False)
        losses = self.efforts.filter(win=False, game__test_match=False, game__final=True)
        return losses.count()


    def get_wins_queryset(self):
        return self.efforts.all().filter(win=True, game__test_match=False, game__final=True)

    @property
    def winrate(self):
        # Coalition-based leaderboard formula (coalition wins count as half),
        # the site's single source of truth. See filtered_winrate().
        from the_warroom.models import filtered_winrate
        return filtered_winrate(vagabond=self)['win_rate']

    def stable_check(self):

        game_threshold = get_game_threshold()
        player_threshold = get_player_threshold()

        # Thresholds from all official Faction, Map, Decks
        official_factions = Faction.objects.filter(official=True, status=1, component="Faction")
        faction_threshold = official_factions.count()
        official_faction_queryset = official_factions.filter(efforts__game__efforts__vagabond=self).distinct()
        official_faction_count = official_faction_queryset.count()
        unplayed_faction_queryset = official_factions.exclude(
            id__in=official_faction_queryset.values_list('id', flat=True)
        )

        official_maps = Map.objects.filter(official=True, status=1)
        map_threshold = official_maps.count()
        official_map_queryset = official_maps.filter(games__efforts__vagabond=self).distinct()
        official_map_count = official_map_queryset.count()
        unplayed_map_queryset = official_maps.exclude(
            id__in=official_map_queryset.values_list('id', flat=True)
        )

        official_decks = Deck.objects.filter(official=True, status=1)
        deck_threshold = official_decks.count() - 1 # Taking 1 out for base deck
        official_deck_queryset = official_decks.filter(games__efforts__vagabond=self).distinct()
        official_deck_count = official_deck_queryset.count()
        unplayed_deck_queryset = official_decks.exclude(
            id__in=official_deck_queryset.values_list('id', flat=True)
        )

        
        plays = self.get_plays_queryset()
        unique_players = plays.aggregate(
                    total_players=Count('player', distinct=True)
                )['total_players']
        

        play_count = plays.count()

        win_count = self.wins()
        loss_count = self.losses()


        meets_play_count = play_count >= game_threshold
        meets_player_count = unique_players >= player_threshold
        has_all_factions = official_faction_count >= faction_threshold
        has_all_maps = official_map_count >= map_threshold
        has_all_decks = official_deck_count >= deck_threshold
        has_wins_and_losses = win_count != 0 and loss_count != 0
        is_not_already_stable = self.status != 'Stable'

        stable_ready = all([
            meets_play_count,
            meets_player_count,
            has_all_factions,
            has_all_maps,
            has_all_decks,
            has_wins_and_losses,
            is_not_already_stable,
        ])


        result = StableCheckResult(
            stable_ready=stable_ready,
            play_count=play_count,
            unique_players=unique_players,
            official_faction_count=official_faction_count,
            game_threshold=game_threshold,
            player_threshold=player_threshold,
            faction_threshold=faction_threshold,
            official_map_count=official_map_count,
            map_threshold=map_threshold,
            official_deck_count=official_deck_count,
            deck_threshold=deck_threshold,
            win_count=win_count,
            loss_count=loss_count,
            official_faction_queryset=official_faction_queryset,
            unplayed_faction_queryset=unplayed_faction_queryset,
            official_map_queryset=official_map_queryset,
            unplayed_map_queryset=unplayed_map_queryset,
            official_deck_queryset=official_deck_queryset,
            unplayed_deck_queryset=unplayed_deck_queryset
        )
        return result

        # print(f'Stable Ready: {stable_ready}, Plays: {play_count}/{game_threshold}, Players: {unique_players}/{player_threshold}, Official Factions: {official_faction_count}/{faction_threshold}')
        # return (stable_ready, play_count, unique_players, official_faction_count, game_threshold, player_threshold, faction_threshold, official_map_count, map_threshold, official_deck_count, deck_threshold, win_count, loss_count)
    def get_meta_description(self, language=None):
        designers = self.get_designers_list()
        base = f"{self.fan_prefix()}Vagabond by {designers}"
        ability = self.get_translated_field("ability", language)
        ability_description = self.get_translated_field("ability_description", language)
        extra = f"{ability}: {ability_description}"
        
        return f"{base} - {extra}" if extra else base

    def get_meta_image_url(self, language=None):
        return self.get_translated_image_url("card_image", language) or \
               (self.picture.url if self.picture else None)

    def get_captain_law(self, language):
        """""
        Returns the captain law for that language if any
        """""
        return self.linked_laws.filter(language=language).first()

    def get_captain_games_url(self):
        # Games where this vagabond was selected as one of an effort's captains
        # (Knaves of the Deepwood). Mirrors Post.get_games_url for the captain view.
        return reverse('captain-games', kwargs={'slug': self.slug})

    def get_captain_games_queryset(self):
        # Final games containing an effort that selected this vagabond as a captain.
        Game = apps.get_model('the_warroom', 'Game')
        Effort = apps.get_model('the_warroom', 'Effort')
        game_ids = Effort.objects.filter(
            captains=self, game__final=True
        ).values_list('game', flat=True)
        return Game.objects.filter(id__in=game_ids).order_by('-date_posted')

class Faction(Post):
    class TypeChoices(models.TextChoices):
        MILITANT = 'M', _('Militant')  # Marked for translation
        INSURGENT = 'I', _('Insurgent')
        CLOCKWORK = 'C', _('Clockwork')
        UNKNOWN = 'U', _('Unknown')
    
    class StyleChoices(models.TextChoices):
        NONE = 'N', _('None')  # Marked for translation
        LOW = 'L', _('Low')  # Marked for translation
        MODERATE = 'M', _('Moderate')  # Marked for translation
        HIGH = 'H', _('High')  # Marked for translation

    type = models.CharField(max_length=10, choices=TypeChoices.choices)
    reach = models.IntegerField(validators=[MinValueValidator(0), MaxValueValidator(10)], default=0)
    complexity = models.CharField(max_length=1, choices=StyleChoices.choices, default=StyleChoices.NONE)
    card_wealth = models.CharField(max_length=1, choices=StyleChoices.choices, default=StyleChoices.NONE)
    aggression = models.CharField(max_length=1, choices=StyleChoices.choices, default=StyleChoices.NONE)
    crafting_ability = models.CharField(max_length=1, choices=StyleChoices.choices, default=StyleChoices.NONE)
    # Cached leaderboard inputs (coalition formula); see calculate_and_cache_winrate.
    cached_winrate = models.FloatField(null=True, blank=True, db_index=True)
    cached_plays = models.IntegerField(null=True, blank=True, db_index=True)
    cached_tourney_points = models.FloatField(null=True, blank=True)
    # Per-platform cached leaderboard inputs, maintained alongside the overall
    # cached_* fields by calculate_and_cache_winrate.
    cached_irl_winrate = models.FloatField(null=True, blank=True, db_index=True)
    cached_irl_plays = models.IntegerField(null=True, blank=True, db_index=True)
    cached_irl_tourney_points = models.FloatField(null=True, blank=True)
    cached_dwd_winrate = models.FloatField(null=True, blank=True, db_index=True)
    cached_dwd_plays = models.IntegerField(null=True, blank=True, db_index=True)
    cached_dwd_tourney_points = models.FloatField(null=True, blank=True)
    cached_tts_winrate = models.FloatField(null=True, blank=True, db_index=True)
    cached_tts_plays = models.IntegerField(null=True, blank=True, db_index=True)
    cached_tts_tourney_points = models.FloatField(null=True, blank=True)


    def __add__(self, other):
        if isinstance(other, Faction):
            return self.reach + other.reach
        return NotImplemented
    

    def save(self, *args, **kwargs):
        
        if not self.small_icon:  # Only set if it's not already defined
            self.small_icon = 'default_images/default_faction_icon.png'
        if not self.picture or self.picture == 'default_images/animals/default_animal.png': #Update animal if default was previously used.
            self.picture = animal_default_picture(self)

        if self.type == "C":
            self.component = 'Clockwork'
            self.sorting = 7
        else:
            self.component = 'Faction'  # Set the component type
            self.sorting = 1
            if self.reach > 0:
                self.component_snippet = f"{self.get_type_display()} ({self.reach} Reach)"
            elif self.type != "U":
                self.component_snippet = f"{self.get_type_display()}"
            else:
                self.component_snippet = ""
        super().save(*args, **kwargs)  # Call the parent save method

    # def get_absolute_url(self):
    #     if self.component == 'Clockwork':
    #         return reverse('clockwork-detail', kwargs={'slug': self.slug})
    #     else:
    #         return reverse('faction-detail', kwargs={'slug': self.slug})
    
    def wins(self):
        plays = self.get_plays_queryset()
        wins = plays.filter(win=True, game__test_match=False, game__final=True)
        return wins.count()

    def losses(self):
        plays = self.get_plays_queryset()
        losses = plays.filter(win=False, game__test_match=False, game__final=True)
        return losses.count()

    def get_wins_queryset(self):
        return self.efforts.all().filter(win=True, game__test_match=False, game__final=True)

    @property
    def winrate(self):
        # Coalition-based leaderboard formula (coalition wins count as half),
        # the site's single source of truth. See filtered_winrate().
        from the_warroom.models import filtered_winrate
        return filtered_winrate(faction=self)['win_rate']


    # Columns the leaderboard boards actually read: the template needs
    # small_icon/small_icon_version/title (+ the annotations), get_absolute_url() needs
    # slug, and the as_json payload adds small_icon.url. `component`/`official` back the
    # filters. Everything else on Post/Faction is deferred -- see _leaderboard_annotated.
    LEADERBOARD_FIELDS = (
        'title', 'slug', 'small_icon', 'small_icon_version',
        'picture', 'component', 'official', 'color',
    )

    @classmethod
    def _leaderboard_annotated(cls, effort_qs, game_threshold=10, include_fan_content=True):
        """The annotated, threshold-filtered board queryset, WITHOUT ordering or slicing.

        Split out of leaderboard() so a caller needing both the "top" (by win rate) and
        "most" (by tourney points) boards can build this once and order it twice, instead
        of running the same aggregate twice. See leaderboard_pair().
        """
        # Start with the base queryset for factions.
        # .only(...) matters a lot here: Faction is multi-table inheritance, so hydrating
        # full instances fetches all 58 columns across the_keep_faction AND the_keep_post.
        # Measured on the largest series, that model hydration cost ~0.18s while the
        # aggregate itself was ~0.02s -- 8x the actual query. These are the fields the
        # leaderboard template and the as_json payload actually read; touching only them
        # triggers no deferred-field reloads (verified: zero extra queries).
        queryset = cls.objects.filter(
            efforts__in=effort_qs,
            efforts__game__final=True,
            component='Faction'
        ).only(*cls.LEADERBOARD_FIELDS)
        if not include_fan_content:
            queryset = queryset.filter(official=True)

        # Annotate with the total efforts and win points (services/win_rate.py)
        queryset = queryset.annotate(
            total_efforts=Count('efforts'),
            **points_annotations('efforts__'),
        )

        # Filter factions who have enough efforts
        queryset = queryset.filter(total_efforts__gte=game_threshold)

        # Annotate with win_rate after filtering
        queryset = queryset.annotate(
            win_rate=win_rate_pct('points', 'total_efforts'),
            tourney_points=F('points'),
        )

        return queryset

    @classmethod
    def leaderboard(cls, effort_qs, top_quantity=False, limit=5, game_threshold=10, as_json=False, link_builder=None, include_fan_content=True):
        """
        Get the factions with the highest winrate (or most wins for top_quantity) from the effort_qs
        The limit is how many factions will be displayed.
        The game threshold is how many games a faction needs to play to qualify.
        If as_json=True, returns a list of dicts with title, win_rate, tourney_points, url, and image_url.
        link_builder: optional callable(faction) -> str URL. Defaults to faction-detail.
        include_fan_content: when True (default) show all factions; pass False to
        exclude unofficial (fan-made) factions (e.g. the /stats default).
        """
        queryset = cls._leaderboard_annotated(
            effort_qs, game_threshold=game_threshold, include_fan_content=include_fan_content)
        return cls._leaderboard_finish(queryset, top_quantity=top_quantity, limit=limit,
                                       as_json=as_json, link_builder=link_builder)

    @classmethod
    def leaderboard_pair(cls, effort_qs, limit=5, game_threshold=10, as_json=False,
                         link_builder=None, include_fan_content=True):
        """Both boards ("top" by win rate, "most" by tourney points) from ONE annotated
        queryset. Equivalent to calling leaderboard() twice with the same game_threshold,
        but builds the expensive annotation once. Returns (top, most).

        Only valid when both boards use the SAME game_threshold -- a different threshold
        changes the HAVING filter, making them genuinely different queries. Callers with
        mismatched thresholds must keep using leaderboard() twice.

        Evaluates the aggregate ONCE and sorts the two orderings in Python. Slicing the
        same queryset twice would not help: querysets are lazy, so each slice re-executes
        the SQL. The row set here is small (the threshold-qualifying factions, from which
        only `limit` are shown), so in-memory sorting is far cheaper than a second
        aggregate over the whole effort table.
        """
        queryset = cls._leaderboard_annotated(
            effort_qs, game_threshold=game_threshold, include_fan_content=include_fan_content)
        # The translated-title annotation is applied here rather than post-slice (as the
        # single-board path does), so the one evaluation carries it for both orderings.
        queryset = cls._annotate_selected_title(queryset)
        rows = list(queryset)
        top = cls._leaderboard_finish_rows(
            sorted(rows, key=lambda o: (-o.win_rate, -o.total_efforts, o.pk))[:limit],
            as_json=as_json, link_builder=link_builder)
        most = cls._leaderboard_finish_rows(
            sorted(rows, key=lambda o: (-o.tourney_points, -o.win_rate, o.pk))[:limit],
            as_json=as_json, link_builder=link_builder)
        return top, most

    @classmethod
    def _annotate_selected_title(cls, queryset):
        """Attach the active language's translated title, falling back to `title`."""
        language_code = get_language()
        return queryset.annotate(
            selected_title=Coalesce(
                Subquery(
                    PostTranslation.objects.filter(
                        post=OuterRef('pk'),
                        language__code=language_code
                    ).values('translated_title')[:1]
                ),
                F('title')  # Fallback
            )
        )

    @classmethod
    def _leaderboard_finish(cls, queryset, top_quantity=False, limit=5, as_json=False,
                            link_builder=None):
        """Order, slice, translate and materialize an annotated board queryset."""
        # Order the queryset
        # `pk` is a deterministic final tie-break: without it, rows with equal
        # win_rate/tourney_points come back in whatever order the database happens to
        # produce, which shifts when the fetched column set changes. Matches the
        # leaderboard_pair() sort keys so both paths agree.
        if top_quantity:
            queryset = queryset.order_by('-tourney_points', '-win_rate', 'pk')
        else:
            queryset = queryset.order_by('-win_rate', '-total_efforts', 'pk')

        queryset = queryset[:limit]

        # Annotate with translated title
        queryset = cls._annotate_selected_title(queryset)

        return cls._leaderboard_finish_rows(list(queryset), as_json=as_json,
                                            link_builder=link_builder)

    @classmethod
    def _leaderboard_finish_rows(cls, results, as_json=False, link_builder=None):
        """Decorate already-ordered, already-sliced board rows (link + optional JSON)."""
        for faction in results:
            if link_builder:
                faction.leaderboard_link = link_builder(faction)
            else:
                faction.leaderboard_link = reverse('faction-detail', kwargs={'slug': faction.slug})

        # Return as JSON if requested
        if as_json:
            return [
                {
                    'title': faction.selected_title,
                    'win_rate': round(faction.win_rate, 2),
                    'tourney_points': round(faction.tourney_points, 2),
                    'total_efforts': faction.total_efforts,
                    'url': faction.get_absolute_url(),
                    'slug': faction.slug,
                    'image_url': faction.small_icon.url if faction.small_icon else None,
                }
                for faction in results
            ]

        return results



    def stable_check(self):

        game_threshold = get_game_threshold()
        player_threshold = get_player_threshold()

        if self.based_on:
            official_factions = Faction.objects.filter(official=True, status=1, component="Faction").exclude(Q(id=self.id) | Q(pk=self.based_on.pk))
        else:
            official_factions = Faction.objects.filter(official=True, status=1, component="Faction").exclude(id=self.id)
        faction_threshold = official_factions.count()
        official_faction_queryset = official_factions.filter(efforts__game__efforts__faction=self).distinct()
        official_faction_count = official_faction_queryset.count()
        unplayed_faction_queryset = official_factions.exclude(
            id__in=official_faction_queryset.values_list('id', flat=True)
        ).exclude(id=self.id)

        official_maps = Map.objects.filter(official=True, status=1)
        map_threshold = official_maps.count()
        official_map_queryset = official_maps.filter(games__efforts__faction=self).distinct()
        official_map_count = official_map_queryset.count()
        unplayed_map_queryset = official_maps.exclude(
            id__in=official_map_queryset.values_list('id', flat=True)
        )

        official_decks = Deck.objects.filter(official=True, status=1)
        deck_threshold = official_decks.count() - 1
        official_deck_queryset = official_decks.filter(games__efforts__faction=self).distinct()
        official_deck_count = official_deck_queryset.count()
        unplayed_deck_queryset = official_decks.exclude(
            id__in=official_deck_queryset.values_list('id', flat=True)
        )

        plays = self.get_plays_queryset()
        
        if self.component == 'Faction':
            unique_players = plays.aggregate(
                        total_players=Count('player', distinct=True)
                    )['total_players']
        else:
            # unique_players = plays.aggregate(
            #         total_players=Count('player', distinct=True)
            #     )['total_players']
            unique_players = Profile.objects.filter(efforts__game__efforts__faction=self).distinct().count()

        play_count = plays.count()



        win_count = self.wins()
        loss_count = self.losses()


        meets_play_count = play_count >= game_threshold
        meets_player_count = unique_players >= player_threshold
        has_all_factions = official_faction_count >= faction_threshold
        has_all_maps = official_map_count >= map_threshold
        has_all_decks = official_deck_count >= deck_threshold
        has_wins_and_losses = win_count != 0 and loss_count != 0
        is_not_already_stable = self.status != 'Stable'

        stable_ready = all([
            meets_play_count,
            meets_player_count,
            has_all_factions,
            has_all_maps,
            has_all_decks,
            has_wins_and_losses,
            is_not_already_stable,
        ])


        result = StableCheckResult(
            stable_ready=stable_ready,
            play_count=play_count,
            unique_players=unique_players,
            official_faction_count=official_faction_count,
            game_threshold=game_threshold,
            player_threshold=player_threshold,
            faction_threshold=faction_threshold,
            official_map_count=official_map_count,
            map_threshold=map_threshold,
            official_deck_count=official_deck_count,
            deck_threshold=deck_threshold,
            win_count=win_count,
            loss_count=loss_count,
            official_faction_queryset=official_faction_queryset,
            unplayed_faction_queryset=unplayed_faction_queryset,
            official_map_queryset=official_map_queryset,
            unplayed_map_queryset=unplayed_map_queryset,
            official_deck_queryset=official_deck_queryset,
            unplayed_deck_queryset=unplayed_deck_queryset
        )
        return result



        # if play_count >= game_threshold and self.status != 'Stable' and unique_players >= player_threshold and official_faction_count >= faction_threshold and official_map_count >= map_threshold and official_deck_count >= deck_threshold and win_count != 0 and loss_count != 0:
        #     stable_ready = True
        # else:
        #     stable_ready = False
        # print(f'Stable Ready: {stable_ready}, Plays: {play_count}/{game_threshold}, Players: {unique_players}/{player_threshold}, Official Factions: {official_faction_count}/{faction_threshold}')
        # return (stable_ready, play_count, unique_players, official_faction_count, game_threshold, player_threshold, faction_threshold, official_map_count, map_threshold, official_deck_count, deck_threshold, win_count, loss_count)


    def get_meta_description(self, language=None):
        designers = self.get_designers_list()
        parts = []

        # --- Shared faction logic ---
        if self.reach > 0:
            parts.append(f"{self.reach} Reach")

        # type “U” means skip (your template logic)
        if self.type != "U":
            parts.append(self.get_type_display())

        parts.append(f"{self.fan_prefix()}Faction by {designers}")

        # --- based_on logic ---
        if self.based_on:
            parts.append(f"based on {self.based_on.title}")

        # --- extra text (lore / description) ---
        lore = self.get_translated_field("lore", language)
        description = self.get_translated_field("description", language)
        extra = lore or description or ""

        if extra:
            parts.append(f'- {extra}')

        return " ".join(parts)
    
    def get_meta_image_url(self, language=None):
        # Clockwork & Faction share board_image / fallback to picture
        board_url = self.get_translated_image_url("board_image", language)
        card_url = self.get_translated_image_url("card_image", language)

        return board_url or card_url or (self.picture.url if self.picture else None)

class Hireling(Post):
    class TypeChoices(models.TextChoices):
        PROMOTED = 'P', _('Promoted')
        DEMOTED = 'D', _('Demoted')

    type = models.CharField(max_length=1, choices=TypeChoices.choices)
    # promoted = models.ForeignKey('self', on_delete=models.SET_NULL, related_name='demoted_side', blank=True, null=True)
    # demoted = models.ForeignKey('self', on_delete=models.SET_NULL, related_name='promoted_side', blank=True, null=True)
    other_side = models.OneToOneField('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='other_side_of')

    def save(self, commit=True, *args, **kwargs):
        self.component = 'Hireling'  # Set the component type
        self.sorting = 6
        if not self.picture or self.picture == 'default_images/animals/default_animal.png':
            self.picture = animal_default_picture(self)
        self.component_snippet = f"{self.get_type_display()}"

        super().save(*args, **kwargs)

        # # Handle the reverse relationship for `other_side` before saving
        # if self.other_side:
        #     other_side = self.other_side

        #     # Check if the other side already has a reverse relationship to this object
        #     if other_side.other_side == self:
        #         # If it does, clear the reverse relationship first
        #         other_side.other_side = None
        #         other_side.save()  # Save the other side to ensure consistency

        #     # Now, set the reverse relationship from the other side
        #     other_side.other_side = self
        #     other_side.save()  # Save the other side to ensure consistency

        #     # Also ensure the current object (self) doesn't have any conflicting `other_side`
        #     if self != other_side:
        #         self.other_side = other_side
        #         self.save()

        return self

        # super().save(*args, **kwargs)  # Call the parent save method

    def stable_check(self):

        game_threshold = get_game_threshold()
        player_threshold = get_player_threshold()

        if self.based_on:
            official_factions = Faction.objects.filter(official=True, status=1, component="Faction").exclude(pk=self.based_on.pk)
        else:
            official_factions = Faction.objects.filter(official=True, status=1, component="Faction")
        faction_threshold = official_factions.count()
        official_faction_queryset = official_factions.filter(efforts__game__hirelings=self).distinct()
        official_faction_count = official_faction_queryset.count()
        unplayed_faction_queryset = official_factions.exclude(
            id__in=official_faction_queryset.values_list('id', flat=True)
        )

        official_maps = Map.objects.filter(official=True, status=1)
        map_threshold = official_maps.count()
        official_map_queryset = official_maps.filter(games__hirelings=self).distinct()
        official_map_count = official_map_queryset.count()
        unplayed_map_queryset = official_maps.exclude(
            id__in=official_map_queryset.values_list('id', flat=True)
        )

        official_decks = Deck.objects.filter(official=True, status=1)
        deck_threshold = official_decks.count() - 1
        official_deck_queryset = official_decks.filter(games__hirelings=self).distinct()
        official_deck_count = official_deck_queryset.count()
        unplayed_deck_queryset = official_decks.exclude(
            id__in=official_deck_queryset.values_list('id', flat=True)
        )

        plays = self.get_plays_queryset()
        unique_players = plays.aggregate(
                    total_players=Count('efforts__player', distinct=True)
                )['total_players']
        

        play_count = plays.count()

        win_count = 1
        loss_count = 1

        meets_play_count = play_count >= game_threshold
        meets_player_count = unique_players >= player_threshold
        has_all_factions = official_faction_count >= faction_threshold
        has_all_maps = official_map_count >= map_threshold
        has_all_decks = official_deck_count >= deck_threshold
        has_wins_and_losses = win_count != 0 and loss_count != 0
        is_not_already_stable = self.status != 'Stable'

        stable_ready = all([
            meets_play_count,
            meets_player_count,
            has_all_factions,
            has_all_maps,
            has_all_decks,
            has_wins_and_losses,
            is_not_already_stable,
        ])


        result = StableCheckResult(
            stable_ready=stable_ready,
            play_count=play_count,
            unique_players=unique_players,
            official_faction_count=official_faction_count,
            game_threshold=game_threshold,
            player_threshold=player_threshold,
            faction_threshold=faction_threshold,
            official_map_count=official_map_count,
            map_threshold=map_threshold,
            official_deck_count=official_deck_count,
            deck_threshold=deck_threshold,
            win_count=win_count,
            loss_count=loss_count,
            official_faction_queryset=official_faction_queryset,
            unplayed_faction_queryset=unplayed_faction_queryset,
            official_map_queryset=official_map_queryset,
            unplayed_map_queryset=unplayed_map_queryset,
            official_deck_queryset=official_deck_queryset,
            unplayed_deck_queryset=unplayed_deck_queryset
        )
        return result



        # if play_count >= game_threshold and self.status != 'Stable' and unique_players >= player_threshold and official_faction_count >= faction_threshold and official_map_count >= map_threshold and official_deck_count >= deck_threshold:
        #     stable_ready = True
        # else:
        #     stable_ready = False
        # print(f'Stable Ready: {stable_ready}, Plays: {play_count}/{game_threshold}, Players: {unique_players}/{player_threshold}, Official Factions: {official_faction_count}/{faction_threshold}')
        # return (stable_ready, play_count, unique_players, official_faction_count, game_threshold, player_threshold, faction_threshold, official_map_count, map_threshold, official_deck_count, deck_threshold)
    def get_meta_description(self, language=None):
        designers = self.get_designers_list()
        base = f"{self.get_type_display()} {self.fan_prefix()}Hireling by {designers}"

        if self.based_on:
            base += f" for {self.based_on.title} by {self.based_on.designer.name}"

        lore = self.get_translated_field("lore", language)
        description = self.get_translated_field("description", language)
        extra = lore or description or ""

        return f"{base} - {extra}" if extra else base

    def get_meta_image_url(self, language=None):
        return self.get_translated_image_url("board_image", language) or \
               self.get_translated_image_url("card_image", language) or \
               (self.picture.url if self.picture else None)

PIECE_NAME_TRANSLATIONS = {
    'Warrior': {
        'fr': 'Guerrier',      # French
        'es': 'Guerrero',      # Spanish
        'de': 'Krieger',       # German
        'it': 'Guerriero',     # Italian
        'pt': 'Guerreiro',     # Portuguese
        'nl': 'Strijder',      # Dutch
        'pl': 'Wojownik',      # Polish
        'ru': 'Воин',          # Russian
        'ja': '戦士',           # Japanese
        'zh-hans': '战士',     # Chinese (Simplified)
        'zh-hant': '戰士',     # Chinese (Traditional)
        'ko': '전사',           # Korean
        'tr': 'Savaşçı',       # Turkish
    },
    'Warriors': {
        'fr': 'Guerriers',
        'es': 'Guerreros',
        'de': 'Krieger',
        'it': 'Guerrieri',
        'pt': 'Guerreiros',
        'nl': 'Strijders',
        'pl': 'Wojownicy',
        'ru': 'Воины',
        'ja': '戦士たち',
        'zh-hans': '战士们',
        'zh-hant': '戰士們',
        'ko': '전사들',
        'tr': 'Savaşçılar',
    }
}



def post_model_for_component(component):
    """The Post subclass for a Post.ComponentChoices value (Clockwork is a Faction)."""
    return {
        Post.ComponentChoices.MAP: Map,
        Post.ComponentChoices.DECK: Deck,
        Post.ComponentChoices.LANDMARK: Landmark,
        Post.ComponentChoices.TWEAK: Tweak,
        Post.ComponentChoices.HIRELING: Hireling,
        Post.ComponentChoices.VAGABOND: Vagabond,
        Post.ComponentChoices.FACTION: Faction,
        Post.ComponentChoices.CLOCKWORK: Faction,
    }.get(component)


class Piece(models.Model):
    class TypeChoices(models.TextChoices):
        WARRIOR = 'W'
        BUILDING = 'B'
        TOKEN = 'T'
        CARD = 'C'
        OTHER = 'O'
    # uuid = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    name = models.CharField(max_length=30)
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1), MaxValueValidator(99)])
    description = models.TextField(null=True, blank=True)
    suited = models.BooleanField(default=False)
    parent = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='pieces')
    type = models.CharField(max_length=1, choices=TypeChoices.choices)
    small_icon = models.ImageField(upload_to=piece_upload_path, null=True, blank=True)
    back_image = models.ImageField(upload_to=piece_upload_path, null=True, blank=True)
    front_version = models.PositiveIntegerField(default=0)
    back_version = models.PositiveIntegerField(default=0)
    # Warriors' Tabletop Simulator figure: generated from small_icon on
    # Generate (figure_fingerprint), or copied from the linked Forge piece on
    # sync (figure_source_fingerprint is the Forge figure's fingerprint then).
    figure_mesh = models.FileField(upload_to=piece_figure_mesh_upload_path, null=True, blank=True)
    figure_texture = models.ImageField(upload_to=piece_figure_texture_upload_path, null=True, blank=True)
    figure_fingerprint = models.CharField(max_length=32, blank=True, default='')
    figure_source_fingerprint = models.CharField(max_length=32, blank=True, default='')
    figure_size = models.JSONField(null=True, blank=True)

    def __str__(self):
        return f'{self.name} ({self.type})'
    
    @property
    def get_name(self):
        language_code = get_language()
        translations = PIECE_NAME_TRANSLATIONS.get(self.name, {})
        return translations.get(language_code, self.name)

    def  get_absolute_url(self):
        match self.parent.component:
            case "Map":
                return reverse('map-detail', kwargs={'slug': self.parent.slug})
            case "Deck":
                return reverse('deck-detail', kwargs={'slug': self.parent.slug})
            case "Landmark":
                return reverse('landmark-detail', kwargs={'slug': self.parent.slug})
            case "Tweak":
                return reverse('tweak-detail', kwargs={'slug': self.parent.slug})
            case "Hireling":
                return reverse('hireling-detail', kwargs={'slug': self.parent.slug})        
            case "Vagabond":
                return reverse('vagabond-detail', kwargs={'slug': self.parent.slug})
            case "Clockwork":
                return reverse('clockwork-detail', kwargs={'slug': self.parent.slug})
            case _:
                return reverse('faction-detail', kwargs={'slug': self.parent.slug})
    

    def save(self, *args, **kwargs):
        if self.pk:
            try:
                old_instance = Piece.objects.get(pk=self.pk)
            except Piece.DoesNotExist:
                old_instance = None
            if old_instance is not None:
                for field_name, version_attr in (
                    ('small_icon', 'front_version'),
                    ('back_image', 'back_version'),
                ):
                    old_image = getattr(old_instance, field_name)
                    new_image = getattr(self, field_name)
                    if old_image and old_image != new_image:
                        delete_old_image(old_image)
                    if new_image and old_image != new_image and getattr(self, version_attr) == getattr(old_instance, version_attr):
                        # Caller didn't bump the version explicitly; do it for them
                        # so sync diffs detect a change.
                        setattr(self, version_attr, (getattr(self, version_attr) or 0) + 1)

        super().save(*args, **kwargs)



    def delete(self, *args, **kwargs):
        for field_name in ('small_icon', 'back_image', 'figure_mesh', 'figure_texture'):
            image = getattr(self, field_name, None)
            if image and os.path.isfile(image.path):
                os.remove(image.path)

        super().delete(*args, **kwargs)


def animal_default_picture(instance):
    animal_lower = instance.animal.lower()
    if animal_lower == "mongoose" or animal_lower == "meerkat" or animal_lower == 'ferret':
        animal_lower = 'weasel'
    if animal_lower == "tortoise":
        animal_lower = 'turtle'
    if animal_lower == "puppy" or animal_lower == "canine" or animal_lower == "pup" or animal_lower == "hound" or animal_lower == "pooch":
        animal_lower = 'dog'
    if animal_lower == "warthog" or animal_lower == "pig" or animal_lower == "hog":
        animal_lower = 'boar'
    if animal_lower == "hare" or animal_lower == "bunny":
        animal_lower = 'rabbit'
    if animal_lower == "bees" or animal_lower == "wasp" or animal_lower == "wasps":
        animal_lower = 'bee'
    if animal_lower == "gator" or animal_lower == "aligator" or animal_lower == "croc" or animal_lower == "crocodile":
        animal_lower = 'lizard'
    if animal_lower == "person" or animal_lower == "people" or animal_lower == "man":
        animal_lower = 'human'
    if animal_lower == "tarsier":
        animal_lower = 'monkey'
    return check_for_image('animals', animal_lower)


## Using the os Media folder
def check_for_image(folder, image_png_name):
    # Construct the full path to the folder
    folder_path = os.path.join(settings.MEDIA_ROOT, f'default_images/{folder}')

    # Check if the folder exists
    if not os.path.exists(folder_path):
        print('Specified folder does not exist.')
        return f'default_images/{folder}/default_{folder}.png'

    matching_images = []    
    # Iterate through the files in the specified folder
    for filename in os.listdir(folder_path):
        if filename.endswith(f'{image_png_name}.png'):
            matching_images.append(os.path.join(f'default_images/{folder}', filename))  # Append the relative path

    if matching_images:
        return random.choice(matching_images)  # Return a random matching image
    return f'default_images/{folder}/default_{folder}.png'




class PNPAsset(models.Model):

    class CategoryChoices(models.TextChoices):
        FACTION = 'Faction', _('Faction')
        MAP = 'Map', _('Map')
        DECK = 'Deck', _('Deck')
        VAGABOND = 'Vagabond', _('Vagabond')
        LANDMARK = 'Landmark', _('Landmark')
        HIRELING = 'Hireling', _('Hireling')
        ICONS = 'Icons', _('Icons')
        GUIDE = 'Guide', _('Guide')
        INFO = 'Info', _('Info')
        OTHER = 'Other', _('Other')

    class FileChoices(models.TextChoices):
        PDF = 'PDF', 'PDF'
        XCF = 'XCF', 'XCF'
        PNG = 'PNG', 'PNG'
        JPEG = 'JPEG', 'JPEG'
        DOC = 'DOC', 'DOC'
        PSD = 'PSD', 'PSD'
        VIDEO = 'Video', _('Video')
        SAI2 = 'Sai2', 'Sai2'
        SVG = 'SVG', 'SVG'
        OTHER = 'Other', _('Other')

    date_updated = models.DateTimeField(default=timezone.now)
    date_modified = models.DateTimeField(auto_now=True)
    title = models.CharField(max_length=50)
    link = models.URLField(max_length=300)
    file_type = models.CharField(choices=FileChoices, max_length=10, default="XCF")
    category = models.CharField(choices=CategoryChoices, max_length=15)
    shared_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, related_name='assets', null=True, blank=True)
    pinned = models.BooleanField(default=False)
    description = models.TextField(null=True, blank=True)

    def get_absolute_url(self):
        return reverse('asset-detail', kwargs={'pk': self.id})

    class Meta:
        ordering = ['pinned', 'category', 'date_updated']

    def __str__(self):
        return f'{self.title} - {self.category} ({self.file_type})'


class LawGroup(models.Model):
    class TypeChoices(models.TextChoices):
        OFFICIAL = 'Official', _('Official')
        BOT = 'Bot', _('Bot')
        FAN = 'Fan', _('Fan')
        APPENDIX = 'Appendix', _('Appendix')
    post = models.ForeignKey(Post, on_delete=models.CASCADE, null=True, blank=True)
    abbreviation = models.CharField(max_length=10, null=True, blank=True)
    title = models.CharField(max_length=50, null=True, blank=True)
    position = models.FloatField(editable=False, default=0)
    type = models.CharField(choices=TypeChoices, max_length=10, default="Fan")
    public = models.BooleanField(default=False)
    slug = models.SlugField(unique=True, null=True, blank=True)

    class Meta:
        ordering = ['position']
        # unique_together = ('post', 'language')

    
    def __str__(self):
        return f'{self.abbreviation} - {self.title}'
    
    def save(self, *args, **kwargs):
        # Get the original abbreviation before saving
        abbreviation_changed = False
        if self.pk:
            old_abbr = LawGroup.objects.filter(pk=self.pk).values_list('abbreviation', flat=True).first()
            abbreviation_changed = (old_abbr != self.abbreviation)

        if not self.title and self.post:
            self.title = self.post.title
        if not self.abbreviation:
            self.abbreviation = self.generate_abbreviation()

        self.position = self.derive_position_from_abbreviation()
        
        super().save(*args, **kwargs)

        # If the abbreviation changed, rebuild law codes
        if abbreviation_changed:
            for law in self.laws.all():
                law.update_code_and_descendants()



    def generate_abbreviation(self):
        if self.post or self.title:
            if self.post and self.post.title:
                words = re.findall(r"\b[\w']+\b", self.post.title)
            else:
                words = re.findall(r"\b[\w']+\b", self.title)

            def is_small_word(word):
                # Normalize leading contractions like "l'École" → "École", "d'Art" → "Art"
                normalized = re.sub(r"^[ldmntcsj]'?", "", word.lower())  # French contractions
                return normalized in small_words

            abbreviation = ''.join(word[0] for word in words if word).upper()

            if len(abbreviation) > 4:
                small_words = {
                    # English
                    'a', 'an', 'and', 'the', 'of', 'in', 'on', 'to', 'with', 'at', 'by', 'for',
                    # Spanish
                    'el', 'la', 'los', 'las', 'de', 'del', 'y', 'en', 'con', 'por', 'para', 'un', 'una', 'unos', 'unas',
                    # French
                    'le', 'la', 'les', 'de', 'des', 'du', 'et', 'en', 'dans', 'avec', 'pour', 'par', 'un', 'une', 'école', 'art',
                    # Dutch
                    'de', 'het', 'een', 'en', 'van', 'in', 'op', 'met', 'voor', 'bij', 'tot', 'onder',
                    # Polish
                    'i', 'w', 'z', 'na', 'do', 'od', 'za', 'po', 'przez', 'dla', 'o', 'u', 'nad', 'pod',
                    # Russian
                    'и', 'в', 'во', 'на', 'с', 'со', 'по', 'от', 'до', 'у', 'о', 'об', 'при', 'без', 'для', 'из', 'над', 'под', 'за',
                }

                filtered_words = [word for word in words if not is_small_word(word)]
                abbreviation = ''.join(word[0] for word in filtered_words if word).upper()

            return abbreviation or '1'
        else:
            return '1'


    def derive_position_from_abbreviation(self):
        # Attempt to convert abbreviation to a number (if it starts with a digit)
        try:
            position = float(self.abbreviation)
            if self.type == "Official" or self.type == "Appendix":
                position += -100_000_000_000
            # Add random float between 0.01 and 0.99
            fractional_offset = random.uniform(0.01, 0.99)
            return position + fractional_offset
        except ValueError:
            # If it's not a number, treat it as an alphabetic string
            return self._alphabetic_position(self.abbreviation)

    def _alphabetic_position(self, abbreviation):
        """
        Convert a string into a lexicographically sortable numeric position,
        scoped by post.sorting.
        """
        abbreviation = str(abbreviation).strip().lower()
        max_len = 4  # Max characters to consider
        padded = abbreviation.ljust(max_len, '\0')  # Null-pad to keep 'a' < 'aa'
        position = 0
        for char in padded:
            position = position * 256 + ord(char)

        if self.type == "Bot":
            base_offset = 0
        elif self.type == "Official" or self.type == "Appendix":
     
            base_offset = -100_000_000_000
        else:
            base_offset = self.post.sorting * 10_000_000_000 if self.post else 0

        # Add random float between 0.01 and 0.99
        fractional_offset = random.uniform(0.01, 0.99)
   
        return base_offset + position + fractional_offset


    def get_previous_by_position(self, language):
        return LawGroup.objects.filter(
            position__lt=self.position,
            laws__language=language,
            public=True,
        ).distinct().order_by('-position').first()

    def get_next_by_position(self, language):
        return LawGroup.objects.filter(
            position__gt=self.position,
            laws__language=language,
            public=True,
        ).distinct().order_by('position').first()
    
    def get_prime_law(self, language):
        return Law.objects.filter(
            group=self,
            language=language,
            prime_law=True,
        ).distinct().order_by('position').first()

class Law(models.Model):
    group = models.ForeignKey(LawGroup, on_delete=models.CASCADE, related_name='laws')
    parent = models.ForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='children')
    title = models.CharField(max_length=100)
    description = models.TextField(null=True, blank=True)
    position = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    law_code = models.CharField(max_length=20, editable=False, blank=True, null=True)
    local_code = models.CharField(max_length=20, editable=False, blank=True, null=True)
    law_index = models.CharField(max_length=20, editable=False, blank=True, null=True)
    level = models.IntegerField(blank=True, null=True)
    locked_position = models.BooleanField(default=False)
    allow_sub_laws = models.BooleanField(default=True)
    allow_description = models.BooleanField(default=True)
    prime_law = models.BooleanField(default=False)
    language = models.ForeignKey(Language, on_delete=models.CASCADE, null=True, blank=True)
    plain_title = models.TextField(null=True, blank=True)
    plain_description = models.TextField(null=True, blank=True)

    linked_post = models.ForeignKey(Post, on_delete=models.SET_NULL, null=True, blank=True, related_name='linked_laws')

    reference_laws = models.ManyToManyField(
        'self',
        symmetrical=False,
        blank=True,
        related_name='referenced_by'
    )

    class Meta:
        ordering = ['group', '-prime_law', 'position']

    def clean(self):
        super().clean()
        if self.prime_law:
            qs = Law.objects.filter(group=self.group, language=self.language, prime_law=True)
            if self.pk:
                qs = qs.exclude(pk=self.pk)
            if qs.exists():
                raise ValidationError("There can only be one prime law per group and language.")

    def save(self, *args, **kwargs):
        if self.position == Decimal('0.00'):
            self.position = self.get_next_position()

        is_new = self.pk is None

        # Calculate level based on number of parents
        if not self.level:
            level = 0
            parent = self.parent
            while parent:
                level += 1
                parent = parent.parent
            self.level = level

        # Ensure title ends with proper punctuation
        # if self.title and self.level > 0:
        #     if not re.search(r'[.?!:;”\'"]$', self.title.strip()):
        #         self.title = self.title.strip() + '.'

        self.plain_title = strip_formatting(self.title)
        self.plain_description = strip_formatting(self.description)

        super().save(*args, **kwargs)

        # Only generate law_code if it's missing or if it's a new object
        if not self.law_code or not self.local_code or not self.law_index or is_new:
            law_code, local_code, law_index = self.generate_code()
            self.law_code = law_code
            self.local_code = local_code
            self.law_index = law_index
            # self.law_code = self.generate_code()
            super().save(update_fields=['law_code', 'local_code', 'law_index'])
        
    def delete(self, *args, **kwargs):
        group = self.group
        parent = self.parent
        deleted_position = self.position
        super().delete(*args, **kwargs)
        self.rebuild_law_codes(group, parent, deleted_position)

    def generate_code(self):
        def format_code_segment(level, index):
            if level == 0:
                return str(index)
            elif level == 1:
                return str(index)
            elif level == 2:
                return int_to_roman(index).upper()
            elif level == 3:
                return int_to_alpha(index).lower()
            else:
                return str(index)

        # First, build the full ancestor path from root to self

        abbreviation = self.group.abbreviation

        if self.prime_law:
            return abbreviation, abbreviation, ""

        path = []
        current = self
        while current:
            path.insert(0, current)
            current = current.parent

        segments = []
        index_segments = []
        for level, node in enumerate(path):
            siblings = Law.objects.filter(parent=node.parent, group=node.group, prime_law=False, language=self.language).order_by('position')
            index = next((i for i, s in enumerate(siblings, start=1) if s.pk == node.pk), None)
            if index is None:
                index = 1

            # Standard formatted segment for law_code
            segment = format_code_segment(level, index)
            segments.append(segment)

            # Always-plain integer segment for law_index
            index_segments.append(str(index))
        
        # Join first 3 levels with dots, then the rest without separator
        if len(segments) <= 3:
            full_code = '.'.join(segments)
        else:
            prefix = '.'.join(segments[:3])
            suffix = ''.join(segments[3:])
            full_code = f"{prefix}{suffix}"

        law_code = f"{abbreviation}.{full_code}"

        # Local code: just the last segment if there are 2 or more
        local_code = segments[-1] if len(segments) >= 3 else law_code

        # law_index for use with Seyria
        law_index = '.'.join(index_segments)

        return law_code, local_code, law_index



    def get_next_position(self):
        if self.parent:
            last_law = (
                Law.objects.filter(group=self.group, parent=self.parent, prime_law=False, language=self.language)
                .order_by('-position')
                .first()
            )
        else:
            last_law = (
                Law.objects.filter(group=self.group, parent__isnull=True, prime_law=False, language=self.language)
                .order_by('-position')
                .first()
            )
        if last_law:
            return last_law.position + Decimal('1.00')
        else:
            return Decimal('1.00')

    def __str__(self):
        return f'{self.law_code} - {self.title}'

    def get_absolute_url(self):
        url = reverse('law-view', kwargs={
            'slug': self.group.slug,
            'language_code': self.language.code
            })
        query_params = {'highlight_law': self.id}
        return f'{url}?{urlencode(query_params)}'

    def get_edit_url(self):
        url = reverse('edit-law-view', kwargs={
            'slug': self.group.slug,
            'language_code': self.language.code
            })
        # query_params = {'highlight_law': self.id}
        # return f'{url}?{urlencode(query_params)}'
        return url


    def rebuild_law_codes(self, group, parent, deleted_position=0):
        affected_siblings = Law.objects.filter(
            group=group,
            parent=parent,
            position__gt=deleted_position, 
            prime_law=False,
            language=self.language
        ).order_by('position')

        for sibling in affected_siblings:
            # sibling.law_code = sibling.generate_code()
            law_code, local_code, law_index = sibling.generate_code()
            sibling.law_code = law_code
            sibling.local_code = local_code
            sibling.law_index = law_index
            sibling.save(update_fields=['law_code', 'local_code', 'law_index'])
            sibling.rebuild_child_codes()
   



    def rebuild_child_codes(self):
        children = Law.objects.filter(parent=self, language=self.language).order_by('position')
        for child in children:
            # child.law_code = child.generate_code()
            law_code, local_code, law_index = child.generate_code()
            child.law_code = law_code
            child.local_code = local_code
            child.law_index = law_index
            child.save(update_fields=['law_code', 'local_code', 'law_index'])
            child.rebuild_child_codes()



    def update_code_and_descendants(self):
        # self.law_code = self.generate_code()
        law_code, local_code, law_index = self.generate_code()
        self.law_code = law_code
        self.local_code = local_code
        self.law_index = law_index
        self.save(update_fields=['law_code', 'local_code', 'law_index'])
        for child in self.children.all().order_by('position'):
            child.update_code_and_descendants()




    @classmethod
    def get_new_position(cls, language, previous_law=None, next_law=None, parent_law=None):
        if previous_law and next_law:
            return (previous_law.position + next_law.position) / Decimal('2.0')
        elif previous_law:
            return previous_law.position + Decimal('1.0')
        elif next_law:
            return next_law.position / Decimal('2.0')
        elif parent_law:
            last_law = (
                cls.objects
                .filter(group=parent_law.group, parent=parent_law, prime_law=False, language=language)
                .order_by('-position')
                .first()
            )
            if last_law:
                return last_law.position + Decimal('1.0')
            else:
                return Decimal('1.0')
        else:
            return Decimal('1.0')

    def get_law_index(self):
        all_groups = LawGroup.objects.all().order_by('position')  # Adjust ordering if needed
        group_ids = list(all_groups.values_list('id', flat=True))
        group_index = group_ids.index(self.group.id) + 1
        if self.law_index:
            return f"{group_index}.{self.law_index}"
        else:
            return f"{group_index}.0"


@transaction.atomic
def duplicate_laws_for_language(source_group: LawGroup, source_language, target_language):
    def find_translation_key_by_title(title, source_language_code):
        title_lower = title.strip().lower()
        for original_key, translations in DEFAULT_TITLES_TRANSLATIONS.items():
            translated_title = translations.get(source_language_code)
            if translated_title and translated_title.strip().lower() == title_lower:
                return original_key
        return None

    # Filter laws by group + source language
    source_laws = source_group.laws.filter(language=source_language)
    law_mapping = {}

    for law in source_laws:
        new_title = law.title

        if law.prime_law and source_group.post:
            new_title = source_group.post.title
            translation = PostTranslation.objects.filter(
                post=source_group.post,
                language=target_language
            ).first()
            if translation:
                new_title = translation.translated_title
        else:
            match_key = find_translation_key_by_title(
                law.title,
                source_language.code
            )
            if match_key:
                translations = DEFAULT_TITLES_TRANSLATIONS.get(match_key, {})
                new_title = translations.get(target_language.code, match_key)

        new_law = Law.objects.create(
            group=source_group,
            title=new_title,
            description=law.description,
            position=law.position,
            law_code=law.law_code,
            law_index=law.law_index,
            local_code=law.local_code,
            locked_position=law.locked_position,
            allow_sub_laws=law.allow_sub_laws,
            allow_description=law.allow_description,
            prime_law=law.prime_law,
            language=target_language
        )
        law_mapping[law.id] = new_law

    # Set parent relationships on duplicated laws
    for old_law in source_laws:
        if old_law.parent_id:
            new_law = law_mapping[old_law.id]
            new_law.parent = law_mapping.get(old_law.parent_id)
            new_law.save()

    # Rebuild codes for top-level laws
    top_laws = Law.objects.filter(group=source_group, parent=None, language=target_language).order_by('position')
    if top_laws.exists():
        top_laws.first().rebuild_law_codes(source_group, parent=None, deleted_position=0)




class RulesFile(models.Model):
    class Status(models.TextChoices):
        NEW = "new", "New"
        ACTIVE = "active", "Active"
        ARCHIVE = "archive", "Archive"
    language = models.ForeignKey(Language, on_delete=models.CASCADE)
    version = models.CharField(max_length=20)
    file = models.FileField(upload_to="rules")
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.NEW,
        db_index=True,
    )
    

    # For Rules relating to one Post. Null if uploaded from Github
    post = models.ForeignKey(Post, on_delete=models.CASCADE, null=True, blank=True)  
    owner = models.ForeignKey(Profile, on_delete=models.CASCADE, null=True, blank=True)

    
    # For Github uploads
    sha = models.CharField(max_length=64, db_index=True)
    fetched_at = models.DateTimeField(default=timezone.now)
    commit_date = models.DateTimeField(default=timezone.now)



    class Meta:
        indexes = [
            models.Index(fields=["version", "commit_date"]),
        ]
        ordering = ['post__title' ,"status", 'language__code', "-commit_date"]

    def __str__(self):
        formatted_date = self.commit_date.strftime("%B %d, %Y") if self.commit_date else "Unknown date"
        return f"{self.version} ({formatted_date})"
    
    def activate(self):
        """
        Marks this RulesFile as active and sets any other RulesFiles to old.
        """
        # Mark previous active rules as old
        RulesFile.objects.filter(
            status=RulesFile.Status.ACTIVE, language=self.language, post=self.post
        ).exclude(pk=self.pk).update(status=RulesFile.Status.ARCHIVE)

        RulesFile.objects.filter(
            status=RulesFile.Status.NEW, language=self.language, post=self.post
        ).exclude(pk=self.pk).update(status=RulesFile.Status.ARCHIVE)

        # Set this one as active
        self.status = RulesFile.Status.ACTIVE
        self.save(update_fields=["status"])
    
    def ignore(self):
        if self.status != RulesFile.Status.ACTIVE:
            self.status = RulesFile.Status.ARCHIVE
            self.save(update_fields=['status'])

    def get_absolute_url(self):
        return reverse('law-preview', kwargs={'rule_id': self.id})



class FAQ(models.Model):
    post = models.ForeignKey(Post, on_delete=models.CASCADE, null=True, blank=True)   
    question = models.TextField()
    answer = models.TextField()
    date_posted = models.DateTimeField(default=timezone.now)
    date_modified = models.DateTimeField(auto_now=True)
    language = models.ForeignKey(Language, on_delete=models.CASCADE, null=True, blank=True)
    website = models.BooleanField(default=False)
    reference_laws = models.ManyToManyField(
        Law,
        symmetrical=False,
        blank=True,
        related_name='faqs'
    )
    reference_cards = models.ManyToManyField(
        'Card',
        symmetrical=False,
        blank=True,
        related_name='faqs'
    )

    class Meta:
        ordering = ['-post__official', 'post__sorting', 'post__date_posted', 'post__title', 'date_posted']

    def __str__(self):
        return f'{self.question}'

    def save(self, *args, **kwargs):
        if not self.language:
            self.language = get_default_language()        
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        if re.search(r'\n\s*\n+', self.answer):
            raise ValidationError({
                'answer': 'The answer cannot contain multiple page breaks in a row.'
            })

    def get_post_title(self):
        translations = getattr(self.post, 'filtered_translations', [])
        if translations:
            return translations[0].translated_title
        return self.post.title


class TTSAsset(models.Model):
    """Keep-owned TTS images that have no other home on a Post (the forge decree
    tile and markers), so a forge-converted tts_json never points at forge files."""
    class RoleChoices(models.TextChoices):
        DECREE = 'decree', 'Decree'
        VP_MARKER = 'vp_marker', 'VP Marker'
        RELATIONSHIP_MARKER = 'relationship_marker', 'Relationship Marker'

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='tts_assets')
    role = models.CharField(max_length=30, choices=RoleChoices.choices)
    image = models.ImageField(upload_to=tts_asset_upload_path)
    # Forge-side fingerprint at the last sync; compared to detect stale copies.
    source_fingerprint = models.CharField(max_length=64, blank=True, default='')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['post', 'role'], name='unique_ttsasset_per_post_role')
        ]

    def __str__(self):
        return f"{self.post} - {self.get_role_display()}"


class TTSJsonUpload(models.Model):
    """TTS JSON an admin uploaded on a post's TTS JSON page. Held here between
    upload and review/confirm, then kept as a record of who uploaded what and
    which warnings they accepted."""
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='tts_uploads')
    filename = models.CharField(max_length=255, blank=True, default='')
    tts_json = models.JSONField()
    uploaded_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='tts_uploads')
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # The review's warnings (see inspect_tts_json), as shown when confirmed.
    warnings = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.post} - {self.filename or 'upload'} ({'confirmed' if self.confirmed_at else 'pending'})"


class SnapPoint(models.Model):
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="snap_points"
    )

    # Position
    pos_x = models.FloatField()
    pos_y = models.FloatField()
    pos_z = models.FloatField()

    # Rotation
    rot_x = models.FloatField(default=0)
    rot_y = models.FloatField(default=0)
    rot_z = models.FloatField(default=0)


    def __str__(self):
        return f"SnapPoint ({self.pos_x}, {self.pos_y}, {self.pos_z})"
    
    def to_tts_dict(self):
        return {
            "Position": {
                "x": self.pos_x,
                "y": self.pos_y,
                "z": self.pos_z,
            },
            "Rotation": {
                "x": self.rot_x,
                "y": self.rot_y,
                "z": self.rot_z,
            },
        }



# ----------------------
# Deck Models
# ----------------------

class DeckGroup(models.Model):
    """
    A DeckGroup holds multiple Decks and a common card back image.
    Each deck contains up to 99 cards.
    """
    name = models.CharField(max_length=255)
    post = models.ForeignKey(Post, related_name='decks', on_delete=models.CASCADE)
    piece = models.ForeignKey(Piece, related_name='decks', on_delete=models.CASCADE)
    language = models.ForeignKey(Language, on_delete=models.CASCADE, default=get_default_language)
    allow_reorganization = models.BooleanField(default=False)

    back_image = models.ImageField(upload_to=deck_back_upload_path)
    slug = models.SlugField(null=True, blank=True)
    # Fingerprint of the forge deck this group was last synced from (forge sync).
    source_fingerprint = models.CharField(max_length=32, blank=True, default='')
    # stated_card_count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['post', 'piece', 'language'],
                name='unique_deckgroup_per_post_piece_language'
            )
        ]

    def __str__(self):
        return self.name

    @property
    def ordered_cards(self):
        """Cache ordered card list to avoid repeated queries."""
        if not hasattr(self, '_ordered_cards_cache'):
            self._ordered_cards_cache = list(self.cards.all().order_by('order'))
        return self._ordered_cards_cache

    def get_or_create_deck_for_card_index(self, card_index):
        """Return the CardDeck that should hold this card index."""
        deck_number = card_index // 99
        deck, created = CardDeck.objects.get_or_create(
            group=self,
            deck_index=deck_number
        )
        return deck

    @property
    def card_count(self):
        """
        Returns the actual card count if cards exist, 
        otherwise returns the stated count.
        """
        actual_count = self.cards.count()
        if actual_count > 0:
            return actual_count
        return self.piece.quantity
    
    @property
    def has_actual_cards(self):
        """Check if this deck group has actual cards added."""
        return self.cards.exists()
    
    def get_absolute_url(self):
        return reverse('deckgroup-detail', kwargs={'deckgroup_slug': self.slug, 'post_slug': self.post.slug, 'language_code': self.language.code})

    def get_edit_url(self):
        return reverse('edit-deckgroup', kwargs={'deckgroup_slug': self.slug, 'post_slug': self.post.slug, 'language_code': self.language.code})
                     
    def delete(self, *args, **kwargs):
        back_image = getattr(self, 'back_image')
        if back_image:
            # Delete non-default images
            delete_old_image(back_image)
        super().delete(*args, **kwargs)

class CardDeck(models.Model):
    """
    A Deck contains a batch of up to 99 cards from a DeckGroup.
    """
    group = models.ForeignKey(DeckGroup, related_name="decks", on_delete=models.CASCADE)
    deck_index = models.PositiveIntegerField()
    sprite_sheet = models.ImageField(upload_to=deck_sheet_upload_path, null=True, blank=True)
    sprite_hash = models.CharField(max_length=32, blank=True, null=True)  # store MD5 hash

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["group", "deck_index"],
                name="unique_deck_per_group"
            )
        ]

    @property
    def cards_in_deck(self):
        """Return the cards belonging to this deck."""
        start = self.deck_index * 99
        end = start + 99
        return self.group.ordered_cards[start:end]

    @property
    def card_count(self):
        return len(self.cards_in_deck)

# Single source of truth for suit/tag colors, reusable site-wide (templates, CSS,
# PDF export) and by the Discord bot. Keyed by CardTag value (suit name); values
# are "#RRGGBB" strings. The bot's RANDOM_SUIT_COLORS derives its ints from these,
# so /card and /random Suit can never drift.
SUIT_HEX = {
    "Fox": "#EC2121",
    "Rabbit": "#FFE400",
    "Mouse": "#F78B57",
    "Bird": "#44C3BC",
    "Frog": "#27AE60",
    "Dominance": "#808080",
}


class CardTag(models.TextChoices):
    FOX = "Fox", "Fox"
    RABBIT = "Rabbit", "Rabbit"
    MOUSE = "Mouse", "Mouse"
    BIRD = "Bird", "Bird"
    FROG = "Frog", "Frog"
    DOMINANCE = "Dominance", "Dominance"

    @classmethod
    def hex_for(cls, tag):
        """Representative '#RRGGBB' color for a suit/tag value, or None. The single
        source for suit/tag colors — usable in templates/CSS/PDF directly; Discord
        converts via int(hex.lstrip('#'), 16)."""
        return SUIT_HEX.get(tag) if tag else None

class Card(models.Model):
    """
    A single card in a DeckGroup.
    """
    group = models.ForeignKey(DeckGroup, related_name="cards", on_delete=models.CASCADE)
    name = models.CharField(max_length=255, blank=True, null=True)
    text = models.CharField(max_length=255, blank=True, null=True)
    front_image = models.ImageField(upload_to=card_upload_path)
    tags = models.JSONField(default=list, blank=True, null=True)

    order = models.PositiveIntegerField(editable=False, default=0)  # for deterministic ordering
    # Card Builder layout (the_keep/services/card_builder.py); null = uploaded front.
    design = models.JSONField(null=True, blank=True)
    # Fingerprint of the design front_image was last rendered from.
    design_fingerprint = models.CharField(max_length=32, blank=True, default='')

    def __str__(self):
        if self.name:
            return self.name
        return f"Card {self.id}"

    def save(self, *args, **kwargs):
        if not self.pk:
            max_order = self.group.cards.aggregate(Max('order'))['order__max'] or 0
            self.order = max_order + 1
        else:
            old_instance = Card.objects.get(pk=self.pk)
            # List of fields to check and delete old images if necessary
            field_name = 'front_image'

            old_image = getattr(old_instance, field_name)
            new_image = getattr(self, field_name)
            if old_image != new_image:
                delete_old_image(old_image)

        super().save(*args, **kwargs)

    @property
    def deck(self):
        """Return the deck this card belongs to."""
        return self.group.get_or_create_deck_for_card_index(self.order)

    @property
    def card_index_in_deck(self):
        """Return this card's index within its deck (0-98)."""
        return self.order % 99

    @property
    def tag_string(self):
        return " ".join(self.tags).strip() if self.tags else ""

    def get_absolute_url(self):
        deckgroup = self.group
        url = reverse('deckgroup-detail', kwargs={
            'deckgroup_slug': deckgroup.slug, 
            'post_slug': deckgroup.post.slug, 
            'language_code': deckgroup.language.code})

        query_params = {'highlight_card': self.id}
        return f'{url}?{urlencode(query_params)}'


class CardDesignImage(models.Model):
    """A source image (art, background) the Card Builder draws on a Card, kept
    so the card's design stays editable. `key` is what Card.design refers to."""
    card = models.ForeignKey(Card, related_name='design_images', on_delete=models.CASCADE)
    key = models.CharField(max_length=8)
    image = models.ImageField(upload_to=card_design_image_upload_path)
    sha = models.CharField(max_length=32, blank=True, default='')  # md5 of the stored file
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created']
        constraints = [
            models.UniqueConstraint(fields=['card', 'key'], name='unique_card_design_image_key'),
        ]

    def __str__(self):
        return f"{self.card} image {self.key}"


class FeaturedItem(models.Model):
    date = models.DateField(unique=True)
    object = models.ForeignKey(Post, on_delete=models.CASCADE)

    def __str__(self):
        return f"{self.object} on {self.date}"


def get_or_create_today_featured():
    today = date.today()

    # Check if today's item already exists
    featured = FeaturedItem.objects.filter(date=today).first()
    if featured:
        return featured.object

    # Get all active objects and previously used ones
    all_ids = list(Post.objects.filter(status__lte=3).values_list('id', flat=True))
    used_ids = list(FeaturedItem.objects.values_list('object_id', flat=True))
    unused_ids = list(set(all_ids) - set(used_ids))

    # If everything has been used, reset the history
    if not unused_ids:
        FeaturedItem.objects.all().delete()
        unused_ids = all_ids

    # Pick a random unused object
    random_id = random.choice(unused_ids)
    obj = Post.objects.get(id=random_id)

    # Save for today
    FeaturedItem.objects.create(date=today, object=obj)

    component_mapping = {
            "Map": Map,
            "Deck": Deck,
            "Landmark": Landmark,
            "Tweak": Tweak,
            "Hireling": Hireling,
            "Vagabond": Vagabond,
            "Faction": Faction,
            "Clockwork": Faction,
        }
    Klass = component_mapping.get(obj.component)

    if not Klass:
        raise ValueError(f"Unsupported component type: {obj.component}")

    try:
        return Klass.objects.get(slug=obj.slug)
    except ObjectDoesNotExist:
        raise ValueError(f"No {Klass.__name__} found with slug '{obj.slug}'")

