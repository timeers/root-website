import random
import uuid
import yaml
import markdown
import os
import json

from collections import defaultdict
from urllib.parse import urlparse, urlencode

from django.utils import timezone 
from django.utils.translation import gettext as _
from django.shortcuts import render, get_object_or_404, redirect
from django.http import Http404, HttpResponse, JsonResponse, HttpResponseBadRequest, FileResponse, HttpResponseForbidden
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.decorators import login_required
from django.db.models import (Count, F, Q, Value, Sum, ProtectedError, Count, 
                                CharField, IntegerField, FloatField, ExpressionWrapper,
                                Case, When, Prefetch, prefetch_related_objects)
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.core.exceptions import PermissionDenied, MultipleObjectsReturned, FieldError, ObjectDoesNotExist
from django.core.cache import cache
from django.conf import settings
from django.db import IntegrityError
from django.templatetags.static import static
from django.urls import reverse, reverse_lazy
from django.contrib import messages
from django.contrib.postgres.search import SearchVector, SearchQuery, SearchRank
from django.utils.translation import get_language

from the_warroom.filters import GameFilter
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django.views.generic import (
    ListView, 
    DetailView, 
    CreateView,
    UpdateView,
    DeleteView
)
from the_warroom.models import Game, ScoreCard, Effort, Tournament, Stage, Round
from the_warroom.services.win_rate import points_annotations, win_rate_mode
from the_gatehouse.models import Profile, Language, Website, DiscordGuild, DiscordGuildJoinRequest, Supporter, SiteArtwork
from the_gatehouse.views import (designer_required_class_based_view,
                                 player_required, player_required_class_based_view,
                                 player_onboard_required, admin_required, editor_onboard_required, editor_required, editor_required_class_based_view)
from the_gatehouse.services.discord_oauth import get_guild_link_config
from the_gatehouse.utils import build_absolute_uri
from the_gatehouse.services.context_service import get_theme, get_thematic_images
from the_gatehouse.tasks import send_rich_discord_message_task, send_discord_message_task
from .tasks import sync_rules_task
from .tts_views import can_view_tts_json, tts_status
from .models import (
    Post, Expansion,
    Faction, Vagabond,
    Map, Deck,
    Hireling, Landmark,
    Piece, Tweak,
    PNPAsset, ColorChoices, PostTranslation,
    FAQ, LawGroup, Law, duplicate_laws_for_language, RulesFile,
    StatusChoices,
    DeckGroup, Card, CardTag
    )
from .forms import (MapCreateForm, 
                    DeckCreateForm, LandmarkCreateForm,
                    HirelingCreateForm, VagabondCreateForm,
                    FactionCreateForm, ExpansionCreateForm,
                    PieceForm, ClockworkCreateForm,
                    StatusConfirmForm, TweakCreateForm,
                    PNPAssetCreateForm, TranslationCreateForm,
                    AddLawForm, EditLawForm, EditLawDescriptionForm,
                    FAQForm, CopyLawGroupForm, LanguageSelectionForm, EditLawGroupForm,
                    YAMLUploadForm,
                    DeckGroupForm, CardForm
)
from .utils import clean_meta_description, generate_comparison_markdown, get_fresh_image_url, user_can_edit
from .services.law_update import (compare_structure_strict, update_laws_by_structure, get_translated_title, 
                                          serialize_group, update_laws_from_yaml, NoPrimeLawError, load_uploaded_yaml)
from .services.tts import build_tts_objects, wrap_tts_save
from .services.faq_helpers import faq_queryset2
from .services.slugify_titles import slugify_deck_group_title
from .services.upload_paths import deck_back_upload_path
from the_tavern.forms import PostCommentCreateForm
from the_tavern.views import bookmark_toggle
from the_tavern.models import Survey

from django.db import models
from django.db.models import OuterRef, Subquery, F, Value, Exists
from django.db.models.functions import Coalesce

from yaml.representer import SafeRepresenter

with open('/etc/config.json') as config_file:
    config = json.load(config_file)

COMPONENT_MAPPING = {
    "post": Post,
    "map": Map,
    "deck": Deck,
    "landmark": Landmark,
    "tweak": Tweak,
    "houserule": Tweak,
    "hireling": Hireling,
    "vagabond": Vagabond,
    "captain": Vagabond,
    "faction": Faction,
    "clockwork": Faction,
    "Map": Map,
    "Deck": Deck,
    "Landmark": Landmark,
    "Tweak": Tweak,
    "Hireling": Hireling,
    "Vagabond": Vagabond,
    "Captain": Vagabond,
    "Faction": Faction,
    "Clockwork": Faction,
}


class DoubleQuoted(str):
    pass

class QuotedDumper(yaml.SafeDumper):
    pass

def quoted_presenter(dumper, data):
    return dumper.represent_scalar('tag:yaml.org,2002:str', data, style='"')

QuotedDumper.add_representer(DoubleQuoted, quoted_presenter)
QuotedDumper.add_representer(str, quoted_presenter)



def expansion_detail_view(request, slug):

    language_code = request.GET.get('lang') or get_language()
    language = Language.objects.filter(code=language_code).first()

    expansion = get_object_or_404(Expansion, slug=slug)

    posts = Post.objects.filter(expansion=expansion).annotate(
        selected_title=Coalesce(
            Subquery(
                PostTranslation.objects.filter(
                    post=OuterRef('pk'),
                    language=language  # Assuming you want the current language
                ).values('translated_title')[:1],
                output_field=models.CharField()
            ),
            'title'  # Fall back to the default title if there's no translation
        ),
        selected_description=Coalesce(
            Subquery(
                PostTranslation.objects.filter(
                    post=OuterRef('pk'),
                    language=language
                ).values('translated_description')[:1],
                output_field=models.TextField()
            ),
            'description'  # Fall back to the default description if there's no translation
        ),
        selected_lore=Coalesce(
            Subquery(
                PostTranslation.objects.filter(
                    post=OuterRef('pk'),
                    language=language
                ).values('translated_lore')[:1],
                output_field=models.TextField()
            ),
            'lore'  # Fall back to the default lore if there's no translation
        )
    )
    factions = posts.filter(component='Faction')
    maps = posts.filter(component='Map')
    decks = posts.filter(component='Deck')
    vagabonds = posts.filter(component='Vagabond')
    landmarks = posts.filter(component='Landmark')
    hirelings = posts.filter(component='Hireling')
    clockworks = posts.filter(component='Clockwork')
    tweaks = posts.filter(component='Tweak')

    links_count = expansion.count_links(request.user)

    tts_link = expansion.tts_link
    bgg_link = expansion.bgg_link
    pnp_link = expansion.pnp_link


    if expansion.open_roster and (expansion.end_date > timezone.now() or not expansion.end_date):
        open_expansion = True
    else:
        open_expansion = False

    # Determine other available languages for this context
    post_exists = Post.objects.filter(
        expansion=expansion,
        language=OuterRef('pk')
    )

    translation_exists = PostTranslation.objects.filter(
        post__expansion=expansion,
        language=OuterRef('pk')
    )

    faq_exists = FAQ.objects.filter(
        post__expansion=expansion,
        language=OuterRef('pk')
    )

    law_exists = Law.objects.filter(
        language=OuterRef("pk"),
        group__post__expansion=expansion
    )

    available_languages = Language.objects.filter(
        Q(Exists(post_exists)) |
        Q(Exists(translation_exists)) |
        Q(Exists(faq_exists)) |
        Q(Exists(law_exists))
    ).exclude(id=language.id).distinct()




    existing_law = Law.objects.filter(group__post__expansion=expansion).first()
    if existing_law:
        available_law = Law.objects.filter(group__post__expansion=expansion, language=language, prime_law=True, group__public=True).first()
    else:  
        available_law = None

    existing_faq = FAQ.objects.filter(post__expansion=expansion).first()
    if existing_faq:
        available_faq = FAQ.objects.filter(post__expansion=expansion, language=language).first()
    else:  
        available_faq = None

    # Count items for the law/faq section
    items_count = sum([
        1 if available_law else 0,
        1 if available_faq else 0,
    ])

    can_edit = user_can_edit(request, expansion)

    wr_link_config = None
    if expansion.wr_link:
        wr_link_config = get_guild_link_config(request, config['WR_GUILD_ID'], expansion.wr_link)
            
    fr_link_config = None
    if expansion.fr_link:
        fr_link_config = get_guild_link_config(request, config['FR_GUILD_ID'], expansion.fr_link)
            

    context = {
        'expansion': expansion,
        'posts': posts,
        'factions': factions,
        'maps': maps,
        'decks': decks,
        'vagabonds': vagabonds,
        'landmarks': landmarks,
        'hirelings': hirelings,
        'clockworks': clockworks,
        'tweaks': tweaks,
        'links_count': links_count,
        'open_expansion': open_expansion,
        'tts_link': tts_link,
        'bgg_link': bgg_link,
        'pnp_link': pnp_link,

        'wr_link_config': wr_link_config,
        'fr_link_config': fr_link_config,

        'items_count': items_count,
        'available_law': available_law,
        'available_faq': available_faq,
        'language_code': language_code,

        'selected_language': language,
        'available_languages': available_languages,

        'can_edit': can_edit,
    }

    return render(request, 'the_keep/expansion_detail.html', context)

@designer_required_class_based_view
class ExpansionCreateView(LoginRequiredMixin, UserPassesTestMixin, CreateView):
    model = Expansion
    form_class = ExpansionCreateForm

    def form_valid(self, form):
        # form.instance.designer = self.request.user.profile  # Set the designer to the logged-in user
        return super().form_valid(form)

    def test_func(self):

        return self.request.user.profile.admin  # Ensure only the designer and admin can delete


    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user  # Pass the current user to the form
        return kwargs
    
@designer_required_class_based_view
class ExpansionUpdateView(LoginRequiredMixin, UserPassesTestMixin, UpdateView):
    model = Expansion
    form_class = ExpansionCreateForm
    def form_valid(self, form):
        # form.instance.designer = self.request.user.profile  # Set the designer to the logged-in user
        return super().form_valid(form)
    
    def test_func(self):
        obj = self.get_object()
        # Only allow access if the logged-in user is the designer of the object
        return self.request.user.profile == obj.designer or self.request.user.profile.admin
    
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user  # Pass the current user to the form
        return kwargs
class ExpansionDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = Expansion
    success_url = '/'  # The default success URL after the post is deleted

    def test_func(self):
        expansion = self.get_object()
        return self.request.user.profile == expansion.designer or self.request.user.profile.admin  # Ensure only the designer and admin can delete

    def post(self, request, *args, **kwargs):
        expansion = self.get_object()
        name = expansion.title

        try:
            # Attempt to delete the post
            response = self.delete(request, *args, **kwargs)
            # Add success message upon successful deletion
            messages.success(request, f"The expansion '{name}' was successfully deleted and has been removed from any related posts.")
            return response
        except ProtectedError:
            # Handle the case where the deletion fails due to foreign key protection
            messages.error(request, f"The expansion '{name}' cannot be deleted because it has been used in a game.")
            # Redirect back to the post detail page
            return redirect('expansion-detail', expansion.slug)
        except IntegrityError:
            # Handle other integrity errors (if any)
            messages.error(request, "An error occurred while trying to delete this post.")
            return redirect('expansion-detail', expansion.slug) 




# START CREATE VIEWS
@player_required
def new_components(request):
    admin_view = request.user.profile.admin
    # The post types, as tiles. `image`: a square static image (optional; a
    # tile without one shows just its name).
    options = [
        {'label': _('Faction'), 'url': reverse('faction-create'), 'image': None},
        {'label': _('Map'), 'url': reverse('map-create'), 'image': None},
        {'label': _('Deck'), 'url': reverse('deck-create'), 'image': None},
        {'label': _('Vagabond'), 'url': reverse('vagabond-create'), 'image': None},
        {'label': _('Landmark'), 'url': reverse('landmark-create'), 'image': None},
        {'label': _('Hireling'), 'url': reverse('hireling-create'), 'image': None},
        {'label': _('Clockwork Faction'), 'url': reverse('clockwork-create'), 'image': None},
        {'label': _('House Rule'), 'url': reverse('tweak-create'), 'image': None},

    ]
    if admin_view:
        options.append({'label': _('Expansion'), 'url': reverse('expansion-create'), 'image': None})
    context = {
        'title': 'New Post',
        'admin_view': admin_view,
        'options': options,
    }
    return render(request, 'the_keep/new.html', context=context)


@player_required_class_based_view
class PostCreateView(LoginRequiredMixin, CreateView):
    """
    A base class for all CreateViews that require a designer field to be set to
    the current logged-in user's profile and also pass the user to the form.
    """
    def form_valid(self, form):
        profile = self.request.user.profile

        if not form.instance.designer:
            form.instance.designer = self.request.user.profile  # Set the designer to the logged-in user

        # If user is NOT in admin group, force status = 9
        if not profile.admin:
            form.instance.status = '9'
        form.instance.submitted_by = profile
        response = super().form_valid(form)

        if response:
            post = self.object
            fields = []
            post_url = f'{settings.SITE_URL}{post.get_absolute_url()}'
            if post.status == '9':
                fields.append({
                        'name': 'Submitted by:',
                        'value': profile.name
                    })
                fields.append({
                        'name': 'Designer:',
                        'value': post.designer.name
                    })
                pending_url = f'{settings.SITE_URL}{reverse("pending-posts")}'
                send_rich_discord_message_task.delay(f'[{post.title}]({post_url})', category='report', title=f'Submitted {post.component}', fields=fields, url=pending_url)
            else:
                fields.append({
                        'name': 'Posted by:',
                        'value': self.request.user.profile.name
                    })
                send_rich_discord_message_task.delay(f'[{post.title}]({post_url})', category='Post Created', title=f'Posted {post.component}', fields=fields)
                
        return response

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user  # Pass the current user to the form
        return kwargs


class MapCreateView(PostCreateView):
    model = Map
    form_class = MapCreateForm
    template_name = 'the_keep/post_form.html'


class DeckCreateView(PostCreateView):
    model = Deck
    form_class = DeckCreateForm
    template_name = 'the_keep/post_form.html'


class LandmarkCreateView(PostCreateView):
    model = Landmark
    form_class = LandmarkCreateForm
    template_name = 'the_keep/post_form.html'


class TweakCreateView(PostCreateView):
    model = Tweak
    form_class = TweakCreateForm
    template_name = 'the_keep/post_form.html'


class HirelingCreateView(PostCreateView):
    model = Hireling
    form_class = HirelingCreateForm
    template_name = 'the_keep/post_form.html'

    def get_form_kwargs(self):
        # Get the default form kwargs
        kwargs = super().get_form_kwargs()
        # Add user to the kwargs
        kwargs['designer'] = self.request.user.profile
        return kwargs


class VagabondCreateView(PostCreateView):
    model = Vagabond
    form_class = VagabondCreateForm
    template_name = 'the_keep/post_form.html'


class FactionCreateView(PostCreateView):
    model = Faction
    form_class = FactionCreateForm
    template_name = 'the_keep/post_form.html'


class ClockworkCreateView(PostCreateView):
    model = Faction
    form_class = ClockworkCreateForm
    template_name = 'the_keep/post_form.html'

# END CREATE VIEWS

@editor_required_class_based_view  
class PostUpdateView(LoginRequiredMixin, UserPassesTestMixin, UpdateView):
    """
    A base class for all UpdateViews that require:
    1. The designer to be set to the current logged-in user.
    2. The date_updated field to be set to the current timestamp.
    3. Checking if the logged-in user is the designer of the object.
    """

    def form_valid(self, form):
        # Ensure the designer is set to the logged-in user's profile
        # if not self.request.user.profile.admin:
        #     form.instance.designer = self.request.user.profile
        form.instance.date_updated = timezone.now()  # Set the updated timestamp

        # Detect a resubmission of a previously Rejected post (Rejected -> Submitted). Capture the
        # status from the DB before saving so we can compare against the new value.
        old_status = type(form.instance).objects.filter(pk=form.instance.pk).values_list('status', flat=True).first()
        resubmitted = (
            old_status == StatusChoices.REJECTED
            and form.instance.status == StatusChoices.SUBMITTED
        )
        if resubmitted:
            # Clear the stale rejection reason now that the designer has addressed it.
            form.instance.rejection_reason = None

        response = super().form_valid(form)

        post = self.object

        if resubmitted:
            # Notify admins exactly like a fresh submission so it re-enters the pending queue flow.
            fields = [
                {'name': 'Submitted by:', 'value': self.request.user.profile.name},
                {'name': 'Designer:', 'value': post.designer.name},
            ]
            pending_url = f'{settings.SITE_URL}{reverse("pending-posts")}'
            send_rich_discord_message_task.delay(
                f'[{post.title}]({settings.SITE_URL}{post.get_absolute_url()})',
                category='report', title=f'Submitted {post.component}', fields=fields, url=pending_url
            )
        else:
            fields = [{'name': 'Edited by:', 'value': self.request.user.profile.name}]
            send_rich_discord_message_task.delay(f'[{post.title}]({settings.SITE_URL}{post.get_absolute_url()})', category='Post Edited', title=f'Edited {post.component}', fields=fields)

        return response

    def test_func(self):
        obj = self.get_object()
        can_edit = user_can_edit(self.request, obj)
        if not can_edit:
            if obj.status == StatusChoices.SUBMITTED:
                messages.error(self.request, f'The {obj.component} "{obj.title}" has been submitted and can only be edited by an Admin user.')
            elif obj.co_designers_can_edit:
                messages.error(self.request, f'The {obj.component} "{obj.title}" can only be edited by {obj.designers_list}.')
            else:
                messages.error(self.request, f'The {obj.component} "{obj.title}" can only be edited by {obj.designer}.')

        # Only allow access if the logged-in user is the designer of the object
        return can_edit

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        # Store the object to be reused in other methods if needed
        self._obj = obj
        return obj

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user  # Pass the current user to the form

        # Pass the 'expansion' from the object (fetched in get_object)
        kwargs['expansion'] = self._obj.expansion if hasattr(self, '_obj') else None

        return kwargs

    

class MapUpdateView(PostUpdateView):
    model = Map
    form_class = MapCreateForm
    template_name = 'the_keep/post_form.html'


class DeckUpdateView(PostUpdateView):
    model = Deck
    form_class = DeckCreateForm
    template_name = 'the_keep/post_form.html'


class LandmarkUpdateView(PostUpdateView):
    model = Landmark
    form_class = LandmarkCreateForm
    template_name = 'the_keep/post_form.html'


class TweakUpdateView(PostUpdateView):
    model = Tweak
    form_class = TweakCreateForm
    template_name = 'the_keep/post_form.html'


class HirelingUpdateView(PostUpdateView):
    model = Hireling
    form_class = HirelingCreateForm
    template_name = 'the_keep/post_form.html'

    def get_form_kwargs(self):
        # Get the default form kwargs
        kwargs = super().get_form_kwargs()
        # Add user to the kwargs
        kwargs['designer'] = self.request.user.profile
        return kwargs


class VagabondUpdateView(PostUpdateView):
    model = Vagabond
    form_class = VagabondCreateForm
    template_name = 'the_keep/post_form.html'

  
class FactionUpdateView(PostUpdateView):
    model = Faction
    form_class = FactionCreateForm
    template_name = 'the_keep/post_form.html'

  
class ClockworkUpdateView(PostUpdateView):
    model = Faction
    form_class = ClockworkCreateForm
    template_name = 'the_keep/post_form.html'

@designer_required_class_based_view
class PostDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = Post
    success_url = '/'  # The default success URL after the post is deleted

    def test_func(self):
        post = self.get_object()
        # print("testing delete function")
        return self.request.user.profile == post.designer  # Ensure only the designer can delete

    def post(self, request, *args, **kwargs):
        # print('Trying to delete')
        post = self.get_object()
        name = post.title

        Klass = COMPONENT_MAPPING.get(post.component)
        obj = get_object_or_404(Klass, slug=post.slug)

        try:
            # # Attempt to delete the post
            # response = self.delete(request, *args, **kwargs)
            # # Add success message upon successful deletion
            # messages.success(request, f"The {post.component} '{name}' was successfully deleted.")
            # return response
            games = obj.get_games_queryset()
            if not games.exists():
                # Abandon the post without deleting
                post.status = 100  # Set the status to abandoned
                rand_int = random.randint(100, 999)
                post.title = f'Deleted {post.component}-{rand_int}'
                if post.component == 'Hireling':
                    hireling = Hireling.objects.get(slug=post.slug)
                    if hireling.other_side:
                        other_side = hireling.other_side
                        other_side.other_side = None
                        hireling.other_side = None
                        other_side.save()
                        hireling.save()

                post.save()
                messages.success(request, f'The {post.component} "{name}" was successfully deleted.')
                return redirect('archive-home')
            else:
                # Do not delete posts with games recorded.
                post.status = 4  # Set the status to inactive
                post.save()
                messages.error(request, f'The {post.component} "{name}" cannot be deleted because it has been used in a game. Status has been set to "Inactive".')
                # Redirect back to the post detail page
                return redirect(obj.get_absolute_url())
            

        except ProtectedError:
            # Handle the case where the deletion fails due to foreign key protection
            messages.error(request, f"The {post.component} '{name}' cannot be deleted because it has been used in a game.")
            # Redirect back to the post detail page
            return redirect(obj.get_absolute_url())
        except IntegrityError:
            # Handle other integrity errors (if any)
            messages.error(request, "An error occurred while trying to delete this post.")
            return redirect(obj.get_absolute_url()) 



def about(request, *args, **kwargs):
    latest_law = RulesFile.objects.filter(post__isnull=True, status=RulesFile.Status.ACTIVE, language__code='en').first()
    if latest_law:
        law_date = latest_law.commit_date
    else:
        law_date = None

    supporters = Supporter.objects.filter(show_publicly=True).select_related('profile')

    # One card per ARTIST, each with their pieces in admin order. Grouped here
    # rather than with {% regroup %}, which only groups ADJACENT rows -- an
    # artist whose pieces aren't consecutive in the order would get two cards.
    # Insertion order puts each artist where their first piece is ordered.
    art_by_artist = {}
    for art in SiteArtwork.objects.filter(show=True).select_related('artist'):
        art_by_artist.setdefault(art.artist, []).append(art)
    art_credits = [{'artist': artist, 'artworks': pieces}
                   for artist, pieces in art_by_artist.items()]

    context = {
        'title': 'About',
        'law_date': law_date,
        'supporters': supporters,
        'art_credits': art_credits,
    }

    return render(request, 'the_keep/about.html', context)


def home(request, *args, **kwargs):

    # faction_count = Faction.objects.filter(status__lte=4, official=False).count()
    # deck_count = Deck.objects.filter(status__lte=4, official=False).count()
    # map_count = Map.objects.filter(status__lte=4, official=False).count()
    # official_faction_count = Faction.objects.filter(status__lte=4, official=True).count()
    # official_deck_count = Deck.objects.filter(status__lte=4, official=True).count()
    # official_map_count = Map.objects.filter(status__lte=4, official=True).count()
    # game_count = Game.objects.filter(final=True).count()

    if request.user.is_authenticated:
        send_discord_message_task.delay(f'[{request.user}]({build_absolute_uri(request, request.user.profile.get_absolute_url())}) ({request.user.profile.group}) on Home Page')
    
    context = {
        'title': 'Home',
        # 'faction_count': faction_count,
        # 'deck_count': deck_count,
        # 'map_count': map_count,
        # 'official_faction_count': official_faction_count,
        # 'official_deck_count': official_deck_count,
        # 'official_map_count': official_map_count,
        # 'game_count': game_count,
    }

    return render(request, 'the_keep/home.html', context)


def home_new(request, *args, **kwargs):
    """Preview of the redesigned home page. Served from a separate URL so the
    live home page (`home`) stays untouched until this is promoted. Shows live
    stat counts and the newest fan factions, cached to avoid per-hit DB work."""

    def _build_home_data():
        return {
            'faction_count': Faction.objects.filter(status__lte=4, official=False).count(),
            'map_count': Map.objects.filter(status__lte=4, official=False).count(),
            'deck_count': Deck.objects.filter(status__lte=4, official=False).count(),
            'game_count': Game.objects.filter(final=True).exclude(round__stage__tournament__name='Root Digital League').count(),
            'newest_factions': list(
                Faction.objects.filter(status__lte=4, official=False)
                .select_related('designer')
                .order_by('-date_posted')[:2]
            ),
            'newest_maps': list(
                Map.objects.filter(status__lte=4, official=False)
                .select_related('designer')
                .order_by('-date_posted')[:2]
            ),
            'newest_decks': list(
                Deck.objects.filter(status__lte=4, official=False)
                .select_related('designer')
                .order_by('-date_posted')[:2]
            ),
        }

    home_data = cache.get_or_set('home_new_stats', _build_home_data, 300)

    context = {
        'title': 'Home',
        **home_data,
    }

    return render(request, 'the_keep/home_new.html', context)


def translations_view(request, slug):

    post = get_object_or_404(Post, slug=slug)

    Klass = COMPONENT_MAPPING.get(post.component)
    obj = get_object_or_404(Klass, slug=slug)
    # Get a list of other available translations
    other_translations = obj.translations.all()
    languages_count = Language.objects.all().count() - 1
    # print(languages_count)
    if languages_count > other_translations.count():
        available_languages = True
    else:
        available_languages = False
    # print(available_languages)
    context = {
        'object': obj,
        'other_translations': other_translations,
        'available_languages': available_languages,
        'can_edit': user_can_edit(request, post),
    }

    return render(request, 'the_keep/post_translations.html', context)

@editor_required
def create_post_translation(request, slug, lang=None):
    post = get_object_or_404(Post, slug=slug)  # Get the post object
    
    if not user_can_edit(request, post):
        messages.error(request, f'You are not authorized to translate { post.title }.')
        raise PermissionDenied()

    if lang:
        # Check if there's an existing translation for this post and language
        existing_translation = PostTranslation.objects.filter(post=post, language__code=lang).first()
    else:
        existing_translation = None

    if request.method == 'POST':
                # If updating, prepopulate the form with the existing translation, otherwise create a new one
        if existing_translation:
            form = TranslationCreateForm(request.POST, request.FILES, instance=existing_translation, post=post, user=post.designer)
        else:
            form = TranslationCreateForm(request.POST, request.FILES, post=post, user=post.designer)

        if form.is_valid():
            # Explicitly set the 'post' field to the post passed into the form
            translation = form.save(commit=False)
            translation.post = post  # Make sure post is set

            is_new = translation.pk is None
            # Save the translation
            translation.save()

            post_url = post.get_absolute_url()
    
            fields = []
            if is_new:
                fields.append({
                        'name': 'Posted by:',
                        'value': request.user.profile.name
                    })
                send_rich_discord_message_task.delay(f'[{translation.translated_title}]({settings.SITE_URL}{translation.get_absolute_url()})', category='Post Created', title=f'New {translation.post.component} Translation', fields=fields)
            else:
                fields.append({
                        'name': 'Edited by:',
                        'value': request.user.profile.name
                    })
                send_rich_discord_message_task.delay(f'[{translation.translated_title}]({settings.SITE_URL}{translation.get_absolute_url()})', category='Post Edited', title=f'Edited {translation.post.component} Translation', fields=fields)


            # Append the lang query parameter to the URL
            redirect_url = f"{post_url}?lang={translation.language.code}"

            return redirect(redirect_url)
    else:
        # If GET request, initialize the form with either a new instance or an existing one
        if existing_translation:
            form = TranslationCreateForm(instance=existing_translation, post=post, user=post.designer)
        else:
            form = TranslationCreateForm(post=post, user=post.designer)
    
    context = {
        'form': form,
        'post': post
    }

    return render(request, 'the_keep/translation_form.html', context)

# def captain_detail_view(request, slug):

#     language_code = request.GET.get('lang') or get_language()
#     language = Language.objects.filter(code=language_code).first()

#     obj = get_object_or_404(Vagabond, slug=slug, captain=True)

#     # Get fresh urls for each piece
#     warriors = []
#     for piece in obj.warriors():
#         if piece.small_icon:
#             piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
#         warriors.append(piece)

#     buildings = []
#     for piece in obj.buildings():
#         if piece.small_icon:
#             piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
#         buildings.append(piece)

#     tokens = []
#     for piece in obj.tokens():
#         if piece.small_icon:
#             piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
#         tokens.append(piece)

#     cards = []
#     for piece in obj.cards():
#         if piece.small_icon:
#             piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
#         cards.append(piece)

#     otherpieces = []
#     for piece in obj.otherpieces():
#         if piece.small_icon:
#             piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
#         otherpieces.append(piece)

#     # Get the translation if available, fallback to default
#     object_translation = obj.translations.filter(language=language).first()

#     available_translations = obj.translations.all().count()


#     object_title = object_translation.translated_title if object_translation and object_translation.translated_title else obj.title
#     object_lore = object_translation.translated_lore if object_translation and object_translation.translated_lore else obj.lore
#     object_description = object_translation.translated_description if object_translation and object_translation.translated_description else obj.description

#     object_animal = object_translation.translated_animal if object_translation and object_translation.translated_animal else obj.animal

#     captain_ability = object_translation.ability if object_translation and object_translation.captain_ability else obj.captain_ability
    
#     object_card_2_image = (
#         object_translation.translated_card_2_image
#         if object_translation and object_translation.translated_card_2_image
#         else obj.card_2_image
#     )
#     object_card_2_image_url = get_fresh_image_url(object_card_2_image)

#     if obj.based_on:
#         translation = PostTranslation.objects.filter(
#             post=obj.based_on,
#             language=language
#         ).values_list('translated_title', flat=True).first()

#         based_on_title = translation or obj.based_on.title
#     else:
#         based_on_title = None

#     view_status = 4
#     if request.user.is_authenticated:
#         view_status = request.user.profile.view_status

#     related_posts = Post.objects.filter(based_on=obj, status__lte=view_status)

#     if obj.color_group:
#         color_group = ColorChoices.get_color_group_by_hex(obj.color_group)
#         color_label = ColorChoices.get_color_label_by_hex(obj.color_group)
#         object_color = obj.color_group
#     else:
#         if obj.based_on and obj.based_on.color_group:
#             color_group = ColorChoices.get_color_group_by_hex(obj.based_on.color_group)
#             color_label = ColorChoices.get_color_label_by_hex(obj.based_on.color_group)
#             object_color = obj.based_on.color_group
#         else:
#             color_group = None
#             color_label = None
#             object_color = None

#     absolute_uri = build_absolute_uri(request, obj.get_absolute_url())

#     # Meta Tags
#     meta_description = obj.get_meta_description(language)
#     meta_image_url = obj.get_meta_image_url(language)

#     can_edit = user_can_edit(request, obj)

#     context = {
#         'object': obj,

#         'related_posts': related_posts,

#         'color_group': color_group,
#         'color_label': color_label,
#         'object_color': object_color,
#         'object_title': object_title,
#         'object_lore': object_lore,
#         'object_description': object_description,
#         'object_animal': object_animal,
#         'captain_ability': captain_ability,

#         'object_card_2_image_url': object_card_2_image_url,


#         'object_translation': object_translation,
#         'available_translations': available_translations,
#         'language_code': language_code,
#         'language': language,

#         'based_on_title': based_on_title,

#         'absolute_uri': absolute_uri,

#         'can_edit': can_edit,

#         'meta_description': meta_description,
#         'meta_image_url': meta_image_url,

#         # pieces
#         'warriors': warriors,
#         'buildings': buildings,
#         'tokens': tokens,
#         'cards': cards,
#         'otherpieces': otherpieces,
#     }

#     return render(request, 'the_keep/captain_detail.html', context)

def ultimate_component_view(request, slug, component):
    
    language_code = request.GET.get('lang') or get_language()
    language = Language.objects.filter(code=language_code).first()


    post = get_object_or_404(Post, slug=slug)

    Klass = COMPONENT_MAPPING.get(post.component)
    obj = get_object_or_404(Klass, slug=slug, component=COMPONENT_TYPE_MAP.get(component.lower()))

    # Get fresh urls for each piece
    warriors = []
    for piece in obj.warriors():
        if piece.small_icon:
            piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
        warriors.append(piece)

    buildings = []
    for piece in obj.buildings():
        if piece.small_icon:
            piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
        buildings.append(piece)

    tokens = []
    for piece in obj.tokens():
        if piece.small_icon:
            piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
        tokens.append(piece)

    cards = []
    for piece in obj.cards():
        if piece.small_icon:
            piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
        cards.append(piece)

    otherpieces = []
    for piece in obj.otherpieces():
        if piece.small_icon:
            piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
        otherpieces.append(piece)

    has_decks = obj.decks.exists()

    # Get the translation if available, fallback to default
    object_translation = obj.translations.filter(language=language).first()

    # If no translation exists for the selected language, display the post's native language
    if not object_translation and language != post.language:
        language = post.language
        language_code = language.code if language else 'en'

    existing_law = Law.objects.filter(group__post=post).first()
    if existing_law:
        editable_law = Law.objects.filter(group__post=post, language=language, prime_law=True).first()
        available_law = Law.objects.filter(group__post=post, language=language, prime_law=True, group__public=True).first()
    elif component == "Captain":
        editable_law = None
        available_law = obj.get_captain_law(language)
    else:
        editable_law = None
        available_law = post.get_linked_law(language)

    existing_faq = FAQ.objects.filter(post=post).first()
    if existing_faq:
        available_faq = FAQ.objects.filter(post=post, language=language).first()
    else:
        available_faq = None

    # Get available surveys for this post
    available_surveys = []
    if request.user.is_authenticated:
        profile = request.user.profile

        # Get surveys linked to this post
        post_surveys = Survey.objects.filter(post=post)

        for survey in post_surveys:
            # Include if survey is available (active) OR user can see results
            if survey.is_available() or survey.can_see_results(profile):
                available_surveys.append(survey)
    else:
        # For anonymous users, show link if there are:
        # 1. Active surveys they could take after logging in, OR
        # 2. Closed surveys with public results they could view after logging in
        # The post-surveys view will handle login redirect if needed
        now = timezone.now()

        available_surveys = Survey.objects.filter(post=post).filter(
            Q(is_active=True) |  # Active surveys
            Q(is_active=False, show_results_on_close=True)  # Closed surveys with public results
        ).exclude(
            # Exclude surveys that haven't started yet
            start_date__gt=now
        )

    has_tts_json = can_view_tts_json(request, obj)

    # Count items for the law/faq/surveys/cards/TTS JSON section
    items_count = sum([
        1 if available_law else 0,
        1 if available_faq else 0,
        1 if available_surveys else 0,
        1 if has_decks else 0,
        1 if has_tts_json else 0,
    ])


    available_translations = obj.translations.all().count()


    object_title = object_translation.translated_title if object_translation and object_translation.translated_title else obj.title
    object_lore = object_translation.translated_lore if object_translation and object_translation.translated_lore else obj.lore
    object_description = object_translation.translated_description if object_translation and object_translation.translated_description else obj.description

    object_animal = object_translation.translated_animal if object_translation and object_translation.translated_animal else obj.animal

    object_ability = None
    object_ability_description = None
    if obj.component == 'Vagabond':
            if component == 'Vagabond':
                object_ability = object_translation.ability if object_translation and object_translation.ability else obj.ability
                object_ability_description = object_translation.ability_description if object_translation and object_translation.ability_description else obj.ability_description
            else:
                object_ability_description = object_translation.captain_ability if object_translation and object_translation.captain_ability else obj.captain_ability

    # Timestamped and translated images
    object_board_image = (
        object_translation.translated_board_image
        if object_translation and object_translation.translated_board_image
        else obj.board_image
    )
    object_board_image_url = get_fresh_image_url(object_board_image)

    object_board_2_image = (
        object_translation.translated_board_2_image
        if object_translation and object_translation.translated_board_2_image
        else obj.board_2_image
    )
    object_board_2_image_url = get_fresh_image_url(object_board_2_image)

    small_board_image = (
        object_translation.small_board_image
        if object_translation and object_translation.translated_board_image
        else obj.small_board_image
    )
    small_board_image_url = get_fresh_image_url(small_board_image)

    small_board_2_image = (
        object_translation.small_board_2_image
        if object_translation and object_translation.translated_board_2_image
        else obj.small_board_2_image
    )
    small_board_2_image_url = get_fresh_image_url(small_board_2_image)

    object_card_image = (
        object_translation.translated_card_image
        if object_translation and object_translation.translated_card_image
        else obj.card_image
    )
    object_card_image_url = get_fresh_image_url(object_card_image)

    object_card_2_image = (
        object_translation.translated_card_2_image
        if object_translation and object_translation.translated_card_2_image
        else obj.card_2_image
    )
    object_card_2_image_url = get_fresh_image_url(object_card_2_image)

    object_picture_url = get_fresh_image_url(obj.picture)

    # Hireling "other side": its own translated/timestamped images. The other
    # side is a separate Hireling with its own translations, so look up its
    # translation for the current language (picture has no translated variant).
    other_side_picture_url = None
    other_side_board_image_url = None
    other_side_url = None
    other_side_title = None
    other_side = getattr(obj, 'other_side', None)
    if other_side:
        other_side_translation = other_side.translations.filter(language=language).first()
        other_side_title = (
            other_side_translation.translated_title
            if other_side_translation and other_side_translation.translated_title
            else other_side.title
        )
        other_side_picture_url = get_fresh_image_url(other_side.picture)
        other_side_board_image = (
            other_side_translation.translated_board_image
            if other_side_translation and other_side_translation.translated_board_image
            else other_side.board_image
        )
        other_side_board_image_url = get_fresh_image_url(other_side_board_image)
        # Keep the link in the current language so it matches the image shown.
        other_side_url = other_side.get_absolute_url(language_code=language_code)


    # Links
    tts_link = object_translation.tts_link if object_translation and object_translation.tts_link else obj.tts_link
    bgg_link = object_translation.bgg_link if object_translation and object_translation.bgg_link else obj.bgg_link
    pnp_link = object_translation.pnp_link if object_translation and object_translation.pnp_link else obj.pnp_link


    if obj.based_on:
        translation = PostTranslation.objects.filter(
            post=obj.based_on,
            language=language
        ).values_list('translated_title', flat=True).first()

        based_on_title = translation or obj.based_on.title
    else:
        based_on_title = None



    if request.user.is_authenticated:
        # print('here')
        send_discord_message_task.delay(f'[{request.user}]({build_absolute_uri(request, request.user.profile.get_absolute_url())}) ({request.user.profile.group}) viewed {obj.component}: {obj.title} ({language_code})')
    # else:
    #     send_discord_message_task.delay(f'{get_uuid(request)} viewed {obj.component}: {obj.title} ({language_code})')

    # print(f'Stable Ready: {stable_ready}')
    view_status = 4
    if request.user.is_authenticated:
        view_status = request.user.profile.view_status

        
    related_posts = Post.objects.filter(based_on=obj, status__lte=view_status)



    # Add the post that the current object is based on (if it exists)
    if obj.based_on:
        related_posts |= Post.objects.filter(id=obj.based_on.id, status__lte=view_status)
        related_posts |= Post.objects.filter(based_on=obj.based_on, status__lte=view_status).exclude(id=obj.id)

    if obj.component == 'Vagabond':
        related_posts |= Post.objects.filter(title='Vagabond')

    related_posts = related_posts.annotate(
            selected_title=Coalesce(
                Subquery(
                    PostTranslation.objects.filter(
                        post=OuterRef('pk'),
                        language=language  # Assuming you want the current language
                    ).values('translated_title')[:1],
                    output_field=models.CharField()
                ),
                'title'  # Fall back to the default title if there's no translation
            )
        ).distinct()
    
    # Start with the base queryset. The Captain view counts games where this
    # vagabond was selected as one of an effort's captains.
    if component == 'Captain':
        games = obj.get_captain_games_queryset()
    else:
        games = obj.get_games_queryset()

    stable_ready = None
    testing_ready = None
    if user_can_edit(request, obj):
        stable_ready_result = obj.stable_check()
        stable_ready = stable_ready_result.stable_ready
        if obj.status == '3' and games.count() > 0:
            testing_ready = True

    # Apply the conditional filter if needed
    if request.user.is_authenticated:
        if not request.user.profile.weird:
            games = games.filter(official=True)

    playtests = games.filter(test_match=True).count()
    games_total = games.count()

    # The "Games" leaderboard card links here; on the captain view it must point
    # at the captain games page instead of the regular vagabond games page.
    games_url = obj.get_captain_games_url() if component == 'Captain' else obj.get_games_url()

    # Pre-format counts with thousands separators so labels read "View 1,234 Games".
    games_total_display = f"{games_total:,}"
    playtests_display = f"{playtests:,}"

    if games_total == 1:
        if playtests:
            games_label = _("View 1 Playtest")
        else:
            games_label = _("View 1 Game")
    elif playtests == games_total and playtests != 0:
        games_label = _("View %(count)s Playtests") % {'count': games_total_display}
    elif playtests:
        if playtests == 1:
            games_label = _("View %(count)s Games (1 Playtest)") % {
                'count': games_total_display
            }
        else:
            games_label = _("View %(count)s Games (%(tests)s Playtests)") % {
                'count': games_total_display,
                'tests': playtests_display,
            }
    else:
        games_label = _("View %(count)s Games") % {'count': games_total_display}


    
    if post.component == "Faction" or post.component == "Clockwork":
        efforts = Effort.objects.filter(game__in=games, faction=post)
    elif post.component == "Vagabond":
        efforts = Effort.objects.filter(game__in=games, vagabond=post)
    else:
        efforts = Effort.objects.filter(game__in=games)

    if language_code == 'ru' or language_code == 'pl':
        # Special width for languages with large "low" translation
        attribute_map = {
            "L": '50%',     
            "M": '76%',
            "H": '100%',
            "N": '2%',
        }
    elif language_code == 'nl':

        attribute_map = {
            "L": '30%',
            "M": '59%',
            "H": '100%',
            "N": '2%',
        }
    elif language_code == 'fr':
        attribute_map = {
            "L": '37%',
            "M": '65%',
            "H": '100%',
            "N": '2%',
        }
    else:
        attribute_map = {
            "L": '28%',
            "M": '59%',
            "H": '100%',
            "N": '2%',
        }

    if obj.component == 'Faction':
        complexity_value = attribute_map.get(obj.complexity, 1)
        aggression_value = attribute_map.get(obj.aggression, 1)
        card_wealth_value = attribute_map.get(obj.card_wealth, 1)
        crafting_ability_value = attribute_map.get(obj.crafting_ability, 1)
    else:
        complexity_value = None
        aggression_value = None
        card_wealth_value = None
        crafting_ability_value = None

    # Get top players for factions
    top_players = []
    most_players = []

    scorecard_count = None
    detail_scorecard_count = None

    if obj.component == "Faction":
        top_players = Profile.leaderboard(effort_qs=efforts, limit=10, game_threshold=5)
        most_players = Profile.leaderboard(effort_qs=efforts, limit=10, top_quantity=True, game_threshold=1)

        scorecard_count = ScoreCard.objects.filter(faction__slug=obj.slug, effort__isnull=False).count()
        detail_scorecard_count = ScoreCard.objects.filter(faction__slug=obj.slug, effort__isnull=False, total_generic_points=0).count()


    links_count = obj.count_links(request.user)

    if obj.color_group:
        color_group = ColorChoices.get_color_group_by_hex(obj.color_group)
        color_label = ColorChoices.get_color_label_by_hex(obj.color_group)
        object_color = obj.color_group
    else:
        if obj.based_on and obj.based_on.color_group:
            color_group = ColorChoices.get_color_group_by_hex(obj.based_on.color_group)
            color_label = ColorChoices.get_color_label_by_hex(obj.based_on.color_group)
            object_color = obj.based_on.color_group
        else:
            color_group = None
            color_label = None
            object_color = None

    absolute_uri = f'{build_absolute_uri(request, obj.get_absolute_url())}?lang={language_code}'

    # Meta Tags
    meta_title = object_title
    meta_description = obj.get_meta_description(language)
    meta_image_url = obj.get_meta_image_url(language)

    can_edit = user_can_edit(request, obj)

    wr_link_config = None
    if obj.wr_link:
        wr_link_config = get_guild_link_config(request, config['WR_GUILD_ID'], obj.wr_link)

    fr_link_config = None
    if obj.fr_link:
        fr_link_config = get_guild_link_config(request, config['FR_GUILD_ID'], obj.fr_link)

    context = {
        'object': obj,
        'component': component,
        'games_url': games_url,
        'games_total': games_total,
        'games_label': games_label,
        'top_players': top_players,
        'most_players': most_players,
        'stable_ready': stable_ready,
        'testing_ready': testing_ready,
        'related_posts': related_posts,
        'links_count': links_count,
        'scorecard_count': scorecard_count,
        'detail_scorecard_count': detail_scorecard_count,
        'color_group': color_group,
        'color_label': color_label,
        'object_color': object_color,
        'object_title': object_title,
        'object_lore': object_lore,
        'object_description': object_description,
        'object_animal': object_animal,
        'object_ability': object_ability,
        'object_ability_description': object_ability_description,
        'object_board_image_url': object_board_image_url,
        'object_board_2_image_url': object_board_2_image_url,
        'object_card_image_url': object_card_image_url,
        'object_card_2_image_url': object_card_2_image_url,
        'object_picture_url': object_picture_url,
        'other_side_picture_url': other_side_picture_url,
        'other_side_board_image_url': other_side_board_image_url,
        'other_side_url': other_side_url,
        'other_side_title': other_side_title,

        'small_board_image_url': small_board_image_url,
        'small_board_2_image_url': small_board_2_image_url,


        'object_translation': object_translation,
        'available_translations': available_translations,
        'language_code': language_code,
        'language': language,

        'based_on_title': based_on_title,

        'crafting_ability_value': crafting_ability_value,
        'card_wealth_value': card_wealth_value,
        'aggression_value': aggression_value,
        'complexity_value': complexity_value,

        'absolute_uri': absolute_uri,

        'available_law': available_law,
        'existing_law': existing_law,
        'editable_law': editable_law,

        'available_faq': available_faq,
        'existing_faq': existing_faq,

        'available_surveys': available_surveys,

        'can_edit': can_edit,

        'items_count': items_count,

        'tts_link': tts_link,
        'bgg_link': bgg_link,
        'pnp_link': pnp_link,

        'wr_link_config': wr_link_config,
        'fr_link_config': fr_link_config,

        'meta_title': meta_title,
        'meta_description': meta_description,
        'meta_image_url': meta_image_url,

        # pieces
        'warriors': warriors,
        'buildings': buildings,
        'tokens': tokens,
        'cards': cards,
        'otherpieces': otherpieces,
        'has_decks': has_decks,
        'has_tts_json': has_tts_json,
    }
    if request.htmx:
            return render(request, 'the_keep/partials/game_list.html', context)

    if post.component == Post.ComponentChoices.MAP:
        # The layout summary card (as on the map builder's review step).
        from .services.tts_map import map_summary
        context['map_summary'] = map_summary(obj)
    return render(request, 'the_keep/post_detail.html', context)



def color_group_view(request, color_name):

    language_code = get_language()
    language_object = Language.objects.filter(code=language_code).first()

    color_name = str(color_name).capitalize()
    color_group = ColorChoices.get_color_by_name(color_name)
    color_label = ColorChoices.get_color_label_by_hex(color_group)


    matching_colors = Post.objects.filter(Q(color_group=color_group) | Q(based_on__color_group=color_group)).annotate(
                selected_title=Coalesce(
                    Subquery(
                        PostTranslation.objects.filter(
                            post=OuterRef('pk'),
                            language=language_object  # Assuming you want the current language
                        ).values('translated_title')[:1],
                        output_field=models.CharField()
                    ),
                    'title'  # Fall back to the default title if there's no translation
                ),
                selected_description=Coalesce(
                    Subquery(
                        PostTranslation.objects.filter(
                            post=OuterRef('pk'),
                            language=language_object
                        ).values('translated_description')[:1],
                        output_field=models.TextField()
                    ),
                    'description'  # Fall back to the default description if there's no translation
                ),
                selected_lore=Coalesce(
                    Subquery(
                        PostTranslation.objects.filter(
                            post=OuterRef('pk'),
                            language=language_object
                        ).values('translated_lore')[:1],
                        output_field=models.TextField()
                    ),
                    'lore'  # Fall back to the default lore if there's no translation
                )
            ).distinct()

    if not color_group:
        # Get the referring URL
        referer = request.META.get('HTTP_REFERER')
        messages.error(request, f'No posts matching the color "{color_name}" were found.')
        # If there's a valid referer, redirect back to it, otherwise redirect to home
        if referer:
            return redirect(request.META.get('HTTP_REFERER'))
        else:
            return redirect('archive-home')
        
    match_title = _("{} Components").format(color_label)
    context = {
        'posts': matching_colors,
        'match_title': match_title,
        'color_group': color_group,
    }
    return render(request, 'the_keep/similar_posts.html', context)

def animal_match_view(request, slug):

    language_code = get_language()
    language_object = Language.objects.filter(code=language_code).first()
    # post = get_object_or_404(Post, slug=slug)
    post = Post.objects.filter(slug=slug).annotate(
                selected_title=Coalesce(
                    Subquery(
                        PostTranslation.objects.filter(
                            post=OuterRef('pk'),
                            language=language_object  # Assuming you want the current language
                        ).values('translated_title')[:1],
                        output_field=models.CharField()
                    ),
                    'title'  # Fall back to the default title if there's no translation
                ),
                selected_description=Coalesce(
                    Subquery(
                        PostTranslation.objects.filter(
                            post=OuterRef('pk'),
                            language=language_object
                        ).values('translated_description')[:1],
                        output_field=models.TextField()
                    ),
                    'description'  # Fall back to the default description if there's no translation
                ),
                selected_lore=Coalesce(
                    Subquery(
                        PostTranslation.objects.filter(
                            post=OuterRef('pk'),
                            language=language_object
                        ).values('translated_lore')[:1],
                        output_field=models.TextField()
                    ),
                    'lore'  # Fall back to the default lore if there's no translation
                )
            ).first()
    # This page is public and identical for every visitor, but the matching-animals
    # query (icontains OR per animal word across a M2M) plus the per-row FK access in
    # partials/post.html is expensive — a scraper hitting it uncached pinned a worker
    # for 269s in prod. Cache the fully-resolved match list per (slug, language) so the
    # heavy work runs at most once per window. select_related the FKs the template reads
    # (designer.image, based_on.color, artist.name) so a cache miss still avoids N+1.
    def _build_matching_posts():
        qs = post.matching_animals().annotate(
                selected_title=Coalesce(
                    Subquery(
                        PostTranslation.objects.filter(
                            post=OuterRef('pk'),
                            language=language_object  # Assuming you want the current language
                        ).values('translated_title')[:1],
                        output_field=models.CharField()
                    ),
                    'title'  # Fall back to the default title if there's no translation
                ),
                selected_description=Coalesce(
                    Subquery(
                        PostTranslation.objects.filter(
                            post=OuterRef('pk'),
                            language=language_object
                        ).values('translated_description')[:1],
                        output_field=models.TextField()
                    ),
                    'description'  # Fall back to the default description if there's no translation
                ),
                selected_lore=Coalesce(
                    Subquery(
                        PostTranslation.objects.filter(
                            post=OuterRef('pk'),
                            language=language_object
                        ).values('translated_lore')[:1],
                        output_field=models.TextField()
                    ),
                    'lore'  # Fall back to the default lore if there's no translation
                )
            ).select_related('designer', 'based_on', 'artist').distinct()
        return list(qs)  # evaluate now so the N+1 resolves once, before caching

    matching_posts = cache.get_or_set(
        f'animal_match:{slug}:{language_code}', _build_matching_posts, 300
    )
    # Try to get the translated animal name from PostTranslation
    translated_animal = None
    if language_object:
        translation = post.translations.filter(language=language_object).first()
        if translation and translation.translated_animal:
            translated_animal = translation.translated_animal

    # Use translated animal if it exists, otherwise fallback to post.animal
    animal_name = translated_animal or post.animal or ""

    match_title = _("{} Components").format(animal_name)
    description = _("Other {} Components:").format(animal_name)
    
    context = {
        'original_post': post,
        'posts': matching_posts,
        'match_title': match_title,
        'description': description
    }
    return render(request, 'the_keep/similar_posts.html', context)



def component_games(request, slug, component):
    
    post = get_object_or_404(Post, slug=slug)

    Klass = COMPONENT_MAPPING.get(post.component)
    # "Captain" is a view of a Vagabond, so match on the underlying component.
    obj_component = post.component if component == "Captain" else component
    obj = get_object_or_404(Klass, slug=slug, component=obj_component)

    # Start with the base queryset
    if component == "Captain":
        games = obj.get_captain_games_queryset()
    else:
        games = obj.get_games_queryset()

    # Apply the conditional filter if needed
    if request.user.is_authenticated:
        if not request.user.profile.weird:
            games = games.filter(official=True)

    # Apply distinct, select_related for FKs, prefetch_related for M2M + efforts
    opts = Game.with_efforts()
    games = games.distinct().select_related(
        *opts['select'], 'undrafted_faction', 'undrafted_vagabond'
    ).prefetch_related(
        *opts['prefetch'], 'hirelings', 'landmarks', 'tweaks'
    )

    game_filter = GameFilter(request.GET, user=request.user, queryset=games)

    # Get the filtered queryset
    filtered_games = game_filter.qs.distinct()
    
    # Get top players for factions
    win_count = 0
    coalition_count = 0
    win_rate = 0
    tourney_points = 0
    total_efforts = 0
    # On first load get faction and VB Stats
    page_number = request.GET.get('page')  # Get the page number from the request
    # print(page_number)
    if not page_number:
        
        if component == "Captain":
            efforts = Effort.objects.filter(game__in=filtered_games.values('id'), captains=obj)
        elif obj.component == "Faction":
            efforts = Effort.objects.filter(game__in=filtered_games.values('id'), faction=obj)
        elif obj.component == "Vagabond":
            efforts = Effort.objects.filter(game__in=filtered_games.values('id'), vagabond=obj)
        else:
            efforts = Effort.objects.filter(game__in=filtered_games.values('id'))

        # Points and the shown win count follow settings.WIN_RATE_MODE
        # (services/win_rate.py). The legacy coalition_count is only computed in
        # coalition mode.
        game_values = efforts.aggregate(
            total_efforts=Count('id'),
            **points_annotations(),
        )

        if component == "Captain" or obj.component == "Faction" or obj.component == "Vagabond":
            # Access the aggregated values from the dictionary returned by .aggregate()
            total_efforts = game_values['total_efforts']
            win_count = game_values['display_wins'] or 0
            coalition_count = game_values.get('coalition_count') or 0
            tourney_points = game_values['points'] or 0
        if total_efforts > 0:
            win_rate = tourney_points / total_efforts * 100
        else:
            win_rate = 0
    # Paginate games
    paginate_by = settings.PAGE_SIZE
    paginator = Paginator(filtered_games, paginate_by)  # Use the queryset directly
    try:
        page_obj = paginator.get_page(page_number)  # Get the specific page of games
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)  # Redirect to the last page if invalid

    language_code = get_language()
    language = Language.objects.filter(code=language_code).first()

    is_captain = component == "Captain"
    games_url = obj.get_captain_games_url() if is_captain else obj.get_games_url()

    # Meta Tags
    absolute_uri = build_absolute_uri(request, games_url)
    games_noun = 'Captain Games' if is_captain else 'Games'
    meta_title = f'{obj.title} {games_noun}'
    meta_description = (
        f'Games recorded with {obj.title} as a captain' if is_captain
        else f'Games recorded with {obj.title}'
    )
    meta_image_url = obj.get_meta_image_url(language)

    filtered_count = paginator.count
    has_filters = any(v for k, v in request.GET.items() if k != 'page')
    games_total = games.count() if has_filters else filtered_count

    context = {
        'object': obj,
        'is_captain': is_captain,
        'games_url': games_url,
        'games_total': games_total,
        'filtered_games': filtered_count,
        'games': page_obj,  # Pagination applied here
        'is_paginated': paginator.num_pages > 1,
        'form': game_filter.form,
        'filterset': game_filter,
        'win_count': win_count,
        'coalition_count': coalition_count,
        'win_rate': win_rate,
        'tourney_points': tourney_points,
        'win_rate_mode': win_rate_mode(),
        'total_efforts': total_efforts,

        'absolute_uri': absolute_uri,
        'meta_title': meta_title,
        'meta_description': meta_description,
        'meta_image_url': meta_image_url,
    }
    if request.htmx:
            return render(request, 'the_keep/partials/game_list.html', context)
    return render(request, 'the_keep/post_games.html', context)




@login_required
@bookmark_toggle(Post)
def bookmark_post(request, obj):
    return render(request, 'the_keep/partials/bookmarks.html', {'object': obj})



# Search Page
def list_view(request, slug=None):

    if request.user.is_authenticated:
        send_discord_message_task.delay(f'[{request.user}]({build_absolute_uri(request, request.user.profile.get_absolute_url())}) ({request.user.profile.group}) viewing The Archive')
    
    theme = get_theme(request)

    background_image, foreground_images, theme_artists, background_pattern = get_thematic_images(theme=theme, page='library')

    posts, search, search_type, designer, faction_type, reach_value, status, language_code, expansion = _search_components(request, slug)
    # designers = Profile.objects.annotate(posts_count=Count('posts')).filter(posts_count__gt=0)
    if request.user.is_authenticated:
        view_status = request.user.profile.view_status
    else:
        view_status = 4
        
    designer_annotations = {
        "posts_count": Count("posts", distinct=True) + Count("co_designed_posts", distinct=True),
        "valid_posts_count": Count(
            "posts",
            filter=Q(posts__status__lte=view_status),
            distinct=True
        ) + Count(
            "co_designed_posts",
            filter=Q(co_designed_posts__status__lte=view_status),
            distinct=True
        )
    }

    designer_filters = Q(valid_posts_count__gt=0)

    # If user is authenticated and not weird, require at least one official post
    if request.user.is_authenticated and not request.user.profile.weird:
        designer_annotations["official_posts_count"] = Count(
            "posts",
            filter=Q(posts__official=True),
            distinct=True
        ) + Count(
            "co_designed_posts",
            filter=Q(co_designed_posts__official=True),
            distinct=True
        )
        designer_filters &= Q(official_posts_count__gt=0)

    # Query designers
    designers = Profile.objects.annotate(**designer_annotations).filter(designer_filters)


    used_languages = Language.objects.filter(
            Q(post__isnull=False) | Q(posttranslation__isnull=False)
        ).distinct()
    expansions = Expansion.objects.all()
    context = {
        "posts": posts, 
        'search': search or "", 
        'search_type': search_type or "",
        'faction_type': faction_type or "",
        'reach_value': reach_value or "",
        'status': status or "",
        "designers": designers,
        'designer': designer,
        'is_search_view': False,
        'slug': slug,
        'background_image': background_image,
        'foreground_images': foreground_images,
        'background_pattern': background_pattern,
        'page_artists': theme_artists,
        'used_languages': used_languages,
        'language_code': language_code,
        'selected_expansion': expansion,
        'expansions': expansions,
        }
    # if request.htmx:
    #     return render(request, "the_keep/partials/search_body.html", context)    

    return render(request, "the_keep/list.html", context)


def search_view(request, slug=None):
    
    if not request.htmx:
        return redirect('archive-home')
    
    posts, search, search_type, designer, faction_type, reach_value, status, language_code, expansion = _search_components(request, slug)
    # Get all designers (Profiles) who have at least one post
    view_status = 4
    if request.user.is_authenticated:
        view_status = request.user.profile.view_status
        if request.user.profile.weird:
            # Filter designers who have at least one post with a status less than or equal to the user's view_status
            designers = Profile.objects.annotate(
                posts_count=Count('posts'),
                valid_posts_count=Count('posts', filter=Q(posts__status__lte=view_status))
            ).filter(posts_count__gt=0, valid_posts_count__gt=0)
        else:
            # Filter designers who have at least one post with 'official' property set to True
            designers = Profile.objects.annotate(
                official_posts_count=Count('posts', filter=Q(posts__official=True)),
                valid_posts_count=Count('posts', filter=Q(posts__status__lte=view_status))
                ).filter(official_posts_count__gt=0, valid_posts_count__gt=0)
    else:
        designers = Profile.objects.annotate(
            posts_count=Count('posts'),
            valid_posts_count=Count('posts', filter=Q(posts__status__lte=view_status))
            ).filter(posts_count__gt=0, valid_posts_count__gt=0)
    expansions = Expansion.objects.all()
    context = {
        "posts": posts, 
        'search': search or "", 
        'search_type': search_type or "",
        'faction_type': faction_type or "",
        'reach_value': reach_value or "",
        'status': status or "",
        "designers": designers,
        'designer': designer,
        'is_search_view': True,
        'slug': slug,
        'language_code': language_code,
        'selected_expansion': expansion,
        'expansions': expansions,
        }


    response = render(request, "the_keep/partials/search_results.html", context)

    # Push the filters onto the browser URL using the page's own path (not the
    # /hx/search/ endpoint). HTMX sends the current page URL in HX-Current-URL.
    current_url = request.headers.get('HX-Current-URL')
    page_path = urlparse(current_url).path if current_url else reverse('archive-home')
    # Only keep parameters that actually have a value so the pushed URL stays clean.
    # Exclude 'page' so infinite-scroll requests don't leak ?page=N into the URL.
    query_string = urlencode({k: v for k, v in request.GET.items() if v and k != 'page'})
    response['HX-Push-Url'] = f'{page_path}?{query_string}' if query_string else page_path

    return response


def _search_components(request, slug=None):
    search = request.GET.get('search')
    search_type = request.GET.get('search_type', '')
    faction_type = request.GET.get('faction_type', '')
    reach_value = request.GET.get('reach_value', '')
    status = request.GET.get('status', '')
    designer = request.GET.get('designer') 
    language_code = request.GET.get('language_code', '')
    expansion = request.GET.get('expansion', '')
    page = request.GET.get('page')

    view_status = 4
    if request.user.is_authenticated:
        view_status = request.user.profile.view_status

    if faction_type or reach_value:
        if request.user.is_authenticated:
            if request.user.profile.weird:
                posts = Faction.objects.filter(status__lte=view_status).prefetch_related('designer')
            else:
                posts = Faction.objects.filter(official=True, status__lte=view_status).prefetch_related('designer')
        else:
            posts = Faction.objects.filter(status__lte=view_status).prefetch_related('designer')

        if faction_type:
            posts = posts.filter(type=faction_type, status__lte=view_status)
        if reach_value:
            posts = posts.filter(reach=reach_value, status__lte=view_status)

    else:
        if request.user.is_authenticated:
            if request.user.profile.weird:
                posts = Post.objects.filter(status__lte=view_status).prefetch_related('designer')
            else:
                posts = Post.objects.filter(official=True, status__lte=view_status).prefetch_related('designer')
        else:
            posts = Post.objects.filter(status__lte=view_status).prefetch_related('designer')

    if slug:
        player = get_object_or_404(Profile, slug=slug)
        posts = posts.filter(designer=player)
    if search:
        # posts = posts.filter(title__icontains=search)
        posts = posts.filter(Q(title__icontains=search)|Q(animal__icontains=search)|Q(translations__translated_title__icontains=search)|Q(expansion__title__icontains=search))
        
    if search_type:
        posts = posts.filter(component__icontains=search_type)

    if designer:
        posts = posts.filter(
            Q(designer__id=designer) |
            Q(co_designers__id=designer)
        )

    if expansion:
        posts = posts.filter(expansion__id=expansion)



    if status:
        if status == 'Official':
            posts = posts.filter(official=True)
        else:
            posts = posts.filter(status=status)

    if language_code:
        posts = posts.filter(Q(language__code=language_code)|Q(translations__language__code=language_code))
        language_object = Language.objects.filter(code=language_code).first()
    else:
        language = get_language()
        language_object = Language.objects.filter(code=language).first()
    if not language_object:
        # Fallback to default language or raise an appropriate exception
        language_object = Language.objects.get(code='en')

    # print(language, language_object)
    # Annotate each post with the translated title and description, using Coalesce to fall back to default values
    posts = posts.annotate(
        selected_title=Coalesce(
            Subquery(
                PostTranslation.objects.filter(
                    post=OuterRef('pk'),
                    language=language_object  # Assuming you want the current language
                ).values('translated_title')[:1],
                output_field=models.CharField()
            ),
            'title'  # Fall back to the default title if there's no translation
        ),
        selected_description=Coalesce(
            Subquery(
                PostTranslation.objects.filter(
                    post=OuterRef('pk'),
                    language=language_object
                ).values('translated_description')[:1],
                output_field=models.TextField()
            ),
            'description'  # Fall back to the default description if there's no translation
        ),
        selected_lore=Coalesce(
            Subquery(
                PostTranslation.objects.filter(
                    post=OuterRef('pk'),
                    language=language_object
                ).values('translated_lore')[:1],
                output_field=models.TextField()
            ),
            'lore'  # Fall back to the default lore if there's no translation
        )
    ).distinct().order_by('sorting', '-official', 'status', '-date_posted', 'id')
    
    paginator = Paginator(posts, settings.PAGE_SIZE)

    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1

    try:
        posts = paginator.page(page)
    except PageNotAnInteger:
        posts = paginator.page(1)
    except EmptyPage:
        posts = paginator.page(paginator.num_pages)
    return posts, search or "", search_type or "", designer or "", faction_type or "", reach_value or "", status or "", language_code or "", expansion or ""









# ADVANCED SEARCH VIEWS

def get_view_status(user):
    if user.is_authenticated:
        return user.profile.view_status
    return 4


def get_profiles(user, view_status, component, selected_id, related_name):
    """
    To fetch profiles based on the related post type.
    :user: The current user
    :view_status: Integer representing max visible post status
    :component: The component to filter posts on
    :selected_id: A profile ID to ensure is always included
    :related_name: The related name for posts (e.g., 'posts', 'artist_posts')
    """

    # Build dynamic filter keys
    posts_field = f"{related_name}"
    official_filter = Q(**{f"{posts_field}__official": True})
    valid_filter = Q(**{f"{posts_field}__status__lte": view_status, f"{posts_field}__component": component})

    # Annotate
    base_queryset = Profile.objects.annotate(
        posts_count=Count(posts_field),
        official_posts_count=Count(posts_field, filter=official_filter),
        valid_posts_count=Count(posts_field, filter=valid_filter)
    )

    # Apply filters depending on user
    if not user.is_authenticated or user.profile.weird:
        filtered_queryset = base_queryset.filter(
            posts_count__gt=0,
            valid_posts_count__gt=0
        )
    else:
        filtered_queryset = base_queryset.filter(
            official_posts_count__gt=0,
            valid_posts_count__gt=0
        )

    # Always include selected profile
    if selected_id:
        filtered_queryset = filtered_queryset | base_queryset.filter(id=selected_id)

    return filtered_queryset.distinct()


def get_designers(user, view_status, component, selected_id):
    designers = get_profiles(
        user, view_status, component, selected_id, related_name='posts'
    )
    co_designers = get_profiles(
        user, view_status, component, selected_id, related_name='co_designed_posts'
    )

    # merge and remove duplicates
    return (designers | co_designers).distinct()
    # return get_profiles(user, view_status, component, selected_id, related_name='posts')

def get_artists(user, view_status, component, selected_id):
    return get_profiles(user, view_status, component, selected_id, related_name='artist_posts')


def build_post_queryset(user, view_status, component):

    Klass = COMPONENT_MAPPING.get(component)

    qs = Klass.objects.prefetch_related('designer').filter(status__lte=view_status, component=COMPONENT_TYPE_MAP.get(component.lower()))

    if user.is_authenticated and not user.profile.weird:
        qs = qs.filter(official=True)

    return qs

def apply_filters(qs, filters, component):

    if filters.get('official'):
        official_value = filters['official']
        if isinstance(official_value, bool):
            qs = qs.filter(official=official_value)

    if filters.get('search'):
        search_term = filters['search']
        qs = qs.filter(
            Q(title__icontains=search_term) |
            Q(translations__translated_title__icontains=search_term)
        )

    if filters.get('designer'):
        qs = qs.filter(
            Q(designer__id=filters['designer']) |
            Q(co_designers__id=filters['designer'])
        )

    if filters.get('artist'):
        qs = qs.filter(artist__id=filters['artist'])

    if filters.get('expansion'):
        qs = qs.filter(expansion__id=filters['expansion'])

    if filters.get('status'):
        qs = qs.filter(status=filters['status'])

    if filters.get('language_code'):
        qs = qs.filter(
            Q(language__code=filters['language_code']) |
            Q(translations__language__code=filters['language_code'])
        )

    if component in ["faction", "hireling", "vagabond", "clockwork", "captain"]:
        if filters.get('color'):
            qs = qs.filter(color_group=filters['color'])
        if filters.get('animal'):
            search_animal = filters['animal']
            qs = qs.filter(
                Q(animal__icontains=search_animal) |
                Q(translations__translated_animal__icontains=search_animal)
            )
    
    # Map specific filters
    if component == "map":
        if filters.get('clearings_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="clearings", quantity=filters['clearings_qty'], comparator=filters['clearings_op'])
        if filters.get('forests_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="forests", quantity=filters['forests_qty'], comparator=filters['forests_op'])
        if filters.get('river_clearings_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="river_clearings", quantity=filters['river_clearings_qty'], comparator=filters['river_clearings_op'])
        if filters.get('building_slots_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="building_slots", quantity=filters['building_slots_qty'], comparator=filters['building_slots_op'])
        if filters.get('ruins_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="ruins", quantity=filters['ruins_qty'], comparator=filters['ruins_op'])

    # Vagabond specific filters
    if component == "vagabond":
        if filters.get('ability'):
            qs = qs.filter(ability__icontains=filters['ability'])
        if filters.get('ability_description'):
            qs = qs.filter(ability_description__icontains=filters['ability_description'])
        if filters.get('ability_item'):
            qs = qs.filter(ability_item__iexact=filters['ability_item'])
        if filters.get('coin_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="starting_coins", quantity=filters['coin_qty'], comparator=filters['coin_op'])
        if filters.get('boot_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="starting_boots", quantity=filters['boot_qty'], comparator=filters['boot_op'])
        if filters.get('bag_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="starting_bag", quantity=filters['bag_qty'], comparator=filters['bag_op'])
        if filters.get('tea_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="starting_tea", quantity=filters['tea_qty'], comparator=filters['tea_op'])
        if filters.get('hammer_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="starting_hammer", quantity=filters['hammer_qty'], comparator=filters['hammer_op'])
        if filters.get('crossbow_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="starting_crossbow", quantity=filters['crossbow_qty'], comparator=filters['crossbow_op'])
        if filters.get('sword_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="starting_sword", quantity=filters['sword_qty'], comparator=filters['sword_op'])
        if filters.get('torch_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="starting_torch", quantity=filters['torch_qty'], comparator=filters['torch_op'])


    # Captain specific filters
    if component == "captain":
        qs = qs.filter(captain=True)
        if filters.get('ability'):
            qs = qs.filter(captain_ability__icontains=filters['ability'])
        if filters.get('coin_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="captain_coins", quantity=filters['coin_qty'], comparator=filters['coin_op'])
        if filters.get('boot_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="captain_boots", quantity=filters['boot_qty'], comparator=filters['boot_op'])
        if filters.get('bag_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="captain_bag", quantity=filters['bag_qty'], comparator=filters['bag_op'])
        if filters.get('tea_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="captain_tea", quantity=filters['tea_qty'], comparator=filters['tea_op'])
        if filters.get('hammer_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="captain_hammer", quantity=filters['hammer_qty'], comparator=filters['hammer_op'])
        if filters.get('crossbow_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="captain_crossbow", quantity=filters['crossbow_qty'], comparator=filters['crossbow_op'])
        if filters.get('sword_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="captain_sword", quantity=filters['sword_qty'], comparator=filters['sword_op'])

    # Faction specific filters
    if component == "faction":
        if filters.get('aggression'):
            qs = qs.filter(aggression=filters['aggression'])
        if filters.get('complexity'):
            qs = qs.filter(complexity=filters['complexity'])
        if filters.get('card_wealth'):
            qs = qs.filter(card_wealth=filters['card_wealth'])
        if filters.get('crafting_ability'):
            qs = qs.filter(crafting_ability=filters['crafting_ability'])

        if filters.get('faction_type'):
            qs = qs.filter(type=filters['faction_type'])
        if filters.get('reach_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="reach", quantity=filters['reach_qty'], comparator=filters['reach_op'])


    # Hireling specific filters
    if component == "hireling":
        if filters.get('hireling_type'):
            qs = qs.filter(type=filters['hireling_type'])

    # Deck specific filters
    if component == "deck":
        if filters.get('card_total_qty'):
            qs = filter_by_field_quantity(queryset=qs, field_type="card_total", quantity=filters['card_total_qty'], comparator=filters['card_total_op'])
        
    # Pieces
    if filters.get('warrior_qty'):
        qs = filter_by_piece_quantity(queryset=qs, piece_type="W", quantity=filters['warrior_qty'], comparator=filters['warrior_op'])
    if filters.get('building_qty'):
        qs = filter_by_piece_quantity(queryset=qs, piece_type="B", quantity=filters['building_qty'], comparator=filters['building_op'])
    if filters.get('token_qty'):
        qs = filter_by_piece_quantity(queryset=qs, piece_type="T", quantity=filters['token_qty'], comparator=filters['token_op'])
    if filters.get('card_qty'):
        qs = filter_by_piece_quantity(queryset=qs, piece_type="C", quantity=filters['card_qty'], comparator=filters['card_op'])
    if filters.get('other_qty'):
        qs = filter_by_piece_quantity(queryset=qs, piece_type="O", quantity=filters['other_qty'], comparator=filters['other_op'])

    if filters.get('games_qty'):
        if component in ["faction", "clockwork", "vagabond"]:
            qs = qs.annotate(
                    total_games=Count(
                        'efforts__game',
                        filter=Q(
                            efforts__game__final=True
                        )
                    )
                )     
        else:
            qs = qs.annotate(
                    total_games=Count(
                        'games',
                        filter=Q(
                            games__final=True
                        )
                    )
                )   
            
        games_qty = filters.get('games_qty')
        games_op = filters.get('games_op')

        # Apply exclusion of total_games=0 *unless* it's asking for "0" or "< 1"
        if not (games_qty == "0" or (games_qty == "1" and games_op == "lt")):
            qs = qs.exclude(total_games=0)

        qs = filter_by_field_quantity(queryset=qs, field_type="total_games", quantity=games_qty, comparator=games_op)

    # Winrate
    if component in ["faction", "vagabond", "clockwork"]:
        try:
            winrate_min = float(filters.get('winrate_min', 0))
            winrate_max = float(filters.get('winrate_max', 100))

            if winrate_min != 0 or winrate_max != 100:
                qs = qs.filter(
                    cached_winrate__isnull=False,
                    cached_winrate__gte=winrate_min,
                    cached_winrate__lte=winrate_max,
                )
        except (TypeError, ValueError):
            pass


    return qs

def generate_filters(request):
    filters = {
        'search': request.GET.get('search', ''),
        'status': request.GET.get('status', ''),
        'designer': request.GET.get('designer', ''),
        'artist': request.GET.get('artist', ''),
        'language_code': request.GET.get('language_code', ''),
        'expansion': request.GET.get('expansion', ''),
        'official': request.GET.get('official', ''),
        'animal': request.GET.get('animal', ''),
        'color': request.GET.get('color', ''),
        # Winrate
        'winrate_min': request.GET.get('winrate_min', ''),
        'winrate_max': request.GET.get('winrate_max', ''),  
        # Games played
        'games_qty': request.GET.get('games_qty', ''),
        'games_op': request.GET.get('games_op', ''),
        # factions
        'faction_type': request.GET.get('faction_type', ''),
        'reach_qty': request.GET.get('reach_qty', ''),
        'reach_op': request.GET.get('reach_op', ''),
        'aggression': request.GET.get('aggression', ''),
        'complexity': request.GET.get('complexity', ''),
        'card_wealth': request.GET.get('card_wealth', ''),
        'crafting_ability': request.GET.get('crafting_ability', ''),
        # maps
        'clearings_qty': request.GET.get('clearings_qty', ''),
        'clearings_op': request.GET.get('clearings_op', ''),
        'forests_qty': request.GET.get('forests_qty', ''),
        'forests_op': request.GET.get('forests_op', ''),
        'river_clearings_qty': request.GET.get('river_clearings_qty', ''),
        'river_clearings_op': request.GET.get('river_clearings_op', ''),
        'building_slots_qty': request.GET.get('building_slots_qty', ''),
        'building_slots_op': request.GET.get('building_slots_op', ''),
        'ruins_qty': request.GET.get('ruins_qty', ''),
        'ruins_op': request.GET.get('ruins_op', ''),
        # vagabonds
        'ability': request.GET.get('ability', ''),
        'ability_description': request.GET.get('ability_description', ''),
        'ability_item': request.GET.get('ability_item', ''),
        'coin_qty': request.GET.get('coin_qty', ''),
        'coin_op': request.GET.get('coin_op', ''),
        'boot_qty': request.GET.get('boot_qty', ''),
        'boot_op': request.GET.get('boot_op', ''),
        'bag_qty': request.GET.get('bag_qty', ''),
        'bag_op': request.GET.get('bag_op', ''),
        'tea_qty': request.GET.get('tea_qty', ''),
        'tea_op': request.GET.get('tea_op', ''),
        'hammer_qty': request.GET.get('hammer_qty', ''),
        'hammer_op': request.GET.get('hammer_op', ''),
        'crossbow_qty': request.GET.get('crossbow_qty', ''),
        'crossbow_op': request.GET.get('crossbow_op', ''),
        'sword_qty': request.GET.get('sword_qty', ''),
        'sword_op': request.GET.get('sword_op', ''),
        'torch_qty': request.GET.get('torch_qty', ''),
        'torch_op': request.GET.get('torch_op', ''),
        # hirelings
        'hireling_type': request.GET.get('hireling_type', ''),
        # decks
        'card_total_qty': request.GET.get('card_total_qty', ''),
        'card_total_op': request.GET.get('card_total_op', ''),
        # clockwork
        # house rule
        # pieces
        'warrior_qty': request.GET.get('warrior_qty', ''),
        'warrior_op': request.GET.get('warrior_op', ''),
        'building_qty': request.GET.get('building_qty', ''),
        'building_op': request.GET.get('building_op', ''),
        'token_qty': request.GET.get('token_qty', ''),
        'token_op': request.GET.get('token_op', ''),
        'card_qty': request.GET.get('card_qty', ''),
        'card_op': request.GET.get('card_op', ''),
        'other_qty': request.GET.get('other_qty', ''),
        'other_op': request.GET.get('other_op', ''),
    }

    return filters

LABEL_MAP = {
    "search": "Search Term",
    "designer": "Designer",
    "artist": "Artist",
    "language_code": "Language",
    "expansion": "Expansion",
    "status": "Status",
    "animal": "Animal",
    "color": "Color",
    "games": "Games Played",

    # Faction
    "faction_type": "Faction Type",
    "reach": "Reach",
    "aggression": "Aggression",
    "complexity": "Complexity",
    "card_wealth": "Card Wealth",
    "crafting_ability": "Crafting Ability",

    # Map
    "clearings": "Clearings",
    "forests": "Forests",
    "river_clearings": "River Clearings",
    "building_slots": "Building Slots",
    "ruins": "Ruins",

    # Vagabond
    "ability": "Ability",
    "ability_description": "Ability Description",
    "ability_item": "Ability Item",
    "coin": "Coins",
    "boot": "Boots",
    "bag": "Bags",
    "tea": "Tea",
    "hammer": "Hammers",
    "crossbow": "Crossbows",
    "sword": "Swords",
    "torch": "Torches",

    # Deck
    "card_total": "Deck Card Count",

    # Hireling
    "hireling_type": "Hireling Type",

    # Pieces
    "warrior": "Warrior Count",
    "building": "Building Count",
    "token": "Token Count",
    "card": "Card Count",
    "other": "Other Count",
}


OPERATOR_SYMBOLS = {
    'lt': '<',
    'lte': '≤',
    'gt': '>',
    'gte': '≥',
    'exact': '=',
}


def get_name_from_id(model, id_value):
    try:
        obj = model.objects.get(id=id_value)
        return str(obj)
    except (ObjectDoesNotExist, ValueError):
        return id_value  # Fallback to showing the raw value

def describe_filters(filters):
    descriptions = []
    used_keys = set()

    ID_LOOKUPS = {
        'designer': Profile,
        'artist': Profile,
        'expansion': Expansion,
    }

    for key, value in filters.items():
        
        if key.startswith('winrate'):
            if key == 'winrate_min':
                winrate_min = value
                winrate_max = filters.get('winrate_max', '100')
                if not (winrate_min == "0" and winrate_max == "100") and (winrate_min or winrate_max):
                    if winrate_min == "0":
                        winrate_description = f"Winrate ≤ {winrate_max}%"
                    elif winrate_max == '100':
                        winrate_description = f"Winrate ≥ {winrate_min}%"
                    elif winrate_max == winrate_min:
                        winrate_description = f"Winrate = {winrate_max}%"
                    else:
                        winrate_description = f"Winrate: {winrate_min}%-{winrate_max}%"
                    descriptions.append(winrate_description)
                    used_keys.update({'winrate_max', 'winrate_min'})
        else:

            if not value or key in used_keys:
                continue

            # Quantity/Operator pair
            if key.endswith('_qty'):
                prefix = key[:-4]
                qty = value
                op_key = f"{prefix}_op"
                op = filters.get(op_key, 'exact')

                label = LABEL_MAP.get(prefix, prefix.replace('_', ' ').title())
                symbol = OPERATOR_SYMBOLS.get(op, '=')

                descriptions.append(f"{label} {symbol} {qty}")
                used_keys.update({key, op_key})

            elif key.endswith('_op') and f"{key[:-3]}_qty" in filters:
                continue  # Already handled

            # Handle ID lookups
            elif key in ID_LOOKUPS:
                label = LABEL_MAP.get(key, key.replace('_', ' ').title())
                name = get_name_from_id(ID_LOOKUPS[key], value)
                descriptions.append(f"{label}: {name}")
                used_keys.add(key)
            # Handle statuses
            elif key == "status":
                label = LABEL_MAP.get("status", "Status")
                try:
                    status_label = StatusChoices(value).label
                    descriptions.append(f"{label}: {status_label}")
                except ValueError:
                    descriptions.append(f"{label}: {value}")  # fallback
            elif key == "official":
                if value == "True":
                    descriptions.append("Official Only")
                elif value == "False":
                    descriptions.append("Fan Content Only")

            else:
                label = LABEL_MAP.get(key, key.replace('_', ' ').title())
                descriptions.append(f"{label}: {value}")
                used_keys.add(key)

    return ", ".join(descriptions)



def filter_by_piece_quantity(queryset, *, piece_type, quantity=None, comparator='exact'):
    """
    Filters Posts by the total quantity of a given piece (W, B, T, C, O).
    Input:
        queryset: The base Post queryset.
        piece_type: 'W' (Warrior), 'B' (Building), 'T' (Token), 'C' (Card), 'O' (Other)
        quantity: An integer value to compare against.
        comparator: One of 'lt', 'lte', 'gt', 'gte', 'exact'.
    Output:
        filtered Posts
    """
    # Safety check for valid comparator otherwise return qs
    if comparator not in ['lt', 'lte', 'gt', 'gte', 'exact']:
        return queryset
    # Build the annotation name dynamically
    annotation_name = f'total_{piece_type.lower()}_pieces'
    # Annotate total quantity for the given piece type
    queryset = queryset.annotate(
        **{
            annotation_name: Coalesce(
                Sum('pieces__quantity', filter=Q(pieces__type=piece_type)),
                0
            )
        }
    )
    # Apply the filter if quantity is provided
    try:
        if quantity is not None:
            quantity = int(quantity)
    except (ValueError, TypeError):
        return queryset
    try:
        filter_lookup = {f'{annotation_name}__{comparator}': quantity}
        queryset = queryset.filter(**filter_lookup)
    except FieldError:
        pass
    return queryset

def filter_by_field_quantity(queryset, *, field_type, quantity=None, comparator='exact'):
    """
    Filters Posts by the total quantity of a given field.
    Input:
        queryset: The base Post queryset.
        field_type: the name of the field (eg. clearings, card_amount, forests, building_slots)
        quantity: An integer value to compare against.
        comparator: One of 'lt', 'lte', 'gt', 'gte', 'exact'.
    Output:
        filtered Posts
    """
 
    print(f'Comparator:{comparator}, Field Type:{field_type}, Quantity:{quantity}')
    # Safety check for valid comparator otherwise return qs
    if comparator not in ['lt', 'lte', 'gt', 'gte', 'exact']:
        return queryset
    # Apply the filter if quantity is provided
    try:
        if quantity is not None:
            quantity = int(quantity)
    except (ValueError, TypeError):
        return queryset
    
    try:
        filter_lookup = {f'{field_type}__{comparator}': quantity}
        # print(filter_lookup)
        queryset = queryset.filter(**filter_lookup)
    except FieldError:
        pass

    return queryset


def annotate_with_translations(qs, language_object):
    return qs.annotate(
        selected_title=Coalesce(
            Subquery(
                PostTranslation.objects.filter(
                    post=OuterRef('pk'),
                    language=language_object
                ).values('translated_title')[:1],
                output_field=models.CharField()
            ),
            'title'
        ),
        selected_description=Coalesce(
            Subquery(
                PostTranslation.objects.filter(
                    post=OuterRef('pk'),
                    language=language_object
                ).values('translated_description')[:1],
                output_field=models.TextField()
            ),
            'description'
        ),
        selected_lore=Coalesce(
            Subquery(
                PostTranslation.objects.filter(
                    post=OuterRef('pk'),
                    language=language_object
                ).values('translated_lore')[:1],
                output_field=models.TextField()
            ),
            'lore'
        )
    ).distinct().order_by('sorting', '-official', 'status', '-date_posted', 'id')


def paginate(queryset, page_number):
    paginator = Paginator(queryset, settings.PAGE_SIZE)
    try:
        return paginator.page(page_number)
    except (PageNotAnInteger, EmptyPage, ValueError):
        return paginator.page(1)


def paginate_or_404(queryset, page_number):
    # Like paginate(), but 404s on an out-of-range or non-integer page instead of
    # clamping to page 1 / the last page. Used by the tournament leaderboard views:
    # a valid user only ever links pages within range, so an out-of-range ?page=N
    # (e.g. a bot walking ?page=207) is a 404, not a silent 200 that keeps crawls alive.
    paginator = Paginator(queryset, settings.PAGE_SIZE)
    try:
        return paginator.page(page_number or 1)
    except (PageNotAnInteger, EmptyPage, ValueError):
        raise Http404("Invalid page")

COMPONENT_TYPE_MAP = {
    "map": Post.ComponentChoices.MAP,
    "deck": Post.ComponentChoices.DECK,
    "faction": Post.ComponentChoices.FACTION,
    "vagabond": Post.ComponentChoices.VAGABOND,
    "captain": Post.ComponentChoices.VAGABOND,
    "landmark": Post.ComponentChoices.LANDMARK,
    "hireling": Post.ComponentChoices.HIRELING,
    "clockwork": Post.ComponentChoices.CLOCKWORK,
    "tweak": Post.ComponentChoices.TWEAK,
    "houserule": Post.ComponentChoices.TWEAK,  # tweak alias
    "post": "Post",  # special case if you're handling raw posts
}

def advanced_search(request, component_type='faction'):

    component = COMPONENT_TYPE_MAP.get(component_type.lower())
    
    if not component:
        raise Http404("Invalid component type")

    filters = generate_filters(request)

    page = request.GET.get('page', 1)
    view_status = get_view_status(request.user)

    selected_designer = filters.get('designer', "")
    designers = get_designers(request.user, view_status, component, selected_designer)
    selected_artist = filters.get('artist', "")
    artists = get_artists(request.user, view_status, component, selected_artist)
    if component != "Post":
        expansions = Expansion.objects.filter(posts__component=component).distinct()
    else:
        expansions = Expansion.objects.all()

    # Language logic
    used_languages = Language.objects.filter(
        Q(post__component=component) |
        Q(posttranslation__post__component=component)
    ).distinct()
    language_code = filters.get('language_code') or get_language()
    language_object = Language.objects.filter(code=language_code).first() or Language.objects.get(code='en')

    posts = build_post_queryset(request.user, view_status, component_type)
    posts = apply_filters(posts, filters, component_type)

    post_count = posts.count()
    posts = annotate_with_translations(posts, language_object)
    posts = paginate(posts, page)
    tabs = ["Faction", "Map", "Deck", "Vagabond", "Landmark", "Hireling", "Clockwork", "Houserule", "Captain"]
    
    # Meta data
    if component == "Tweak":
        meta_title = "House Rule Search"
    elif component_type == 'captain':
        meta_title = "Captain Search"
    else:
        meta_title = f"{component} Search"
    filter_description = describe_filters(filters=filters)
    if filter_description:
        meta_description = f'Results: {post_count}, {filter_description}.'
    else:
        if component_type == "clockwork":
            meta_description = f'Search {post_count} Root Clockwork Fan Factions using advanced filters.'
        elif component_type == "houserule":
            meta_description = f'Search {post_count} Root House Rules using advanced filters.'
        elif component_type == "captain":
            meta_description = f'Search {post_count} Root Knave Captains using advanced filters.'
        else:
            meta_description = f'Search {post_count} Root Fan {component}s using advanced filters.'

    # Determine if filters are necessary
    has_piece_type = {
        type_choice.label.lower(): Piece.objects.filter(
            type=type_choice.value,
            parent__component=component
        ).exists()
        for type_choice in Piece.TypeChoices
    }

    # Selected status and available statuses
    selected_status = filters.get('status', "")
    if component_type == "captain":
        has_status = {
            status_choice.name.lower(): Vagabond.objects.filter(
                component=component,
                status=status_choice.value,
                captain=True,
            ).exists()
            for status_choice in StatusChoices
        }
    else:
        has_status = {
            status_choice.name.lower(): Post.objects.filter(
                component=component,
                status=status_choice.value
            ).exists()
            for status_choice in StatusChoices
        }
    # Add the selected status if it's valid
    if selected_status:
        try:
            selected_enum = StatusChoices(selected_status)  # Convert value to enum
            label_key = selected_enum.label.lower()
            has_status[label_key] = True
        except ValueError:
            pass  # In case selected_status is not a valid enum value


    if component == "Vagabond":
        used_item_choices = [
            {"value": item_choice.value, "label": item_choice.label}
            for item_choice in Vagabond.AbilityChoices
            if Vagabond.objects.filter(component=component, ability_item=item_choice.value).exists()
        ]
    else:
        used_item_choices = {}

    # Selected color and available colors
    selected_color = filters.get('color', '')
    # Build the list of used color choices
    used_color_choices = [
        {"value": color_choice.value, "label": color_choice.label}
        for color_choice in ColorChoices
        if Post.objects.filter(component=component, color_group=color_choice.value).exists()
    ]

    if component_type in ["faction", "hireling", "vagabond", "clockwork", "captain"]:
        # If the selected color is valid but not in the list, add it
        if selected_color and selected_color not in [c["value"] for c in used_color_choices]:
            try:
                # Get the label from ColorChoices enum
                selected_enum = ColorChoices(selected_color)
                used_color_choices.append({"value": selected_enum.value, "label": selected_enum.label})
            except ValueError:
                pass  # Skip adding if it's not a valid ColorChoice
    else:
        selected_color = ""

    theme = get_theme(request)
    if selected_color:
        initial_color = selected_color
    else:
        initial_color = theme.theme_color

    context = {
        "initial_color": initial_color,
        "posts": posts,
        "designers": designers,
        "artists": artists,
        "expansions": expansions,
        "used_languages": used_languages,
        "language_code": language_code,
        "tabs": tabs,
        "is_search_view": True,
        "component_type": component_type,
        "meta_title": meta_title,
        "meta_description": meta_description,
        "has_piece_type": has_piece_type,
        "has_status": has_status,
        "color_choices": used_color_choices,


        "search": filters.get('search', ""),
        "status": selected_status,
        "selected_designer": selected_designer,
        "selected_artist": selected_artist,
        "selected_expansion": filters.get('expansion', ""),
        "selected_language": filters.get('language_code', ""),
        "color": selected_color,
        "animal": filters.get('animal', ''),
        "official": filters.get('official', ''),

        # Winrate
        "winrate_min": filters.get('winrate_min', ''),
        "winrate_max": filters.get('winrate_max', ''),

        # Games Played
        'games_qty': filters.get('games_qty', ''),
        'games_op': filters.get('games_op', ''),        

        # Faction Specific
        "faction_style_choices": Faction.StyleChoices.choices,
        "faction_type": filters.get('faction_type', ""),
        "reach_qty": filters.get('reach_qty', ""),
        "reach_op": filters.get('reach_op', ""),
        'aggression': filters.get('aggression', ''),
        'complexity': filters.get('complexity', ''),
        'card_wealth': filters.get('card_wealth', ''),
        'crafting_ability': filters.get('crafting_ability', ''),
        # Map
        'clearings_qty': filters.get('clearings_qty', ''),
        'clearings_op': filters.get('clearings_op', ''),
        'forests_qty': filters.get('forests_qty', ''),
        'forests_op': filters.get('forests_op', ''),
        'river_clearings_qty': filters.get('river_clearings_qty', ''),
        'river_clearings_op': filters.get('river_clearings_op', ''),
        'building_slots_qty': filters.get('building_slots_qty', ''),
        'building_slots_op': filters.get('building_slots_op', ''),
        'ruins_qty': filters.get('ruins_qty', ''),
        'ruins_op': filters.get('ruins_op', ''),
        # Deck
        'card_total_qty': filters.get('card_total_qty', ''),
        'card_total_op': filters.get('card_total_op', ''),
        # Hireling
        'hireling_type': filters.get('hireling_type', ''),
        # Vagabond
        'item_choices': used_item_choices,
        'ability': filters.get('ability', ''),
        'ability_description': filters.get('ability_description', ''),
        'ability_item': filters.get('ability_item', ''),

        'coin_qty': filters.get('coin_qty', ''),
        'coin_op': filters.get('coin_op', ''),
        'boot_qty': filters.get('boot_qty', ''),
        'boot_op': filters.get('boot_op', ''),
        'bag_qty': filters.get('bag_qty', ''),
        'bag_op': filters.get('bag_op', ''),
        'tea_qty': filters.get('tea_qty', ''),
        'tea_op': filters.get('tea_op', ''),
        'hammer_qty': filters.get('hammer_qty', ''),
        'hammer_op': filters.get('hammer_op', ''),
        'crossbow_qty': filters.get('crossbow_qty', ''),
        'crossbow_op': filters.get('crossbow_op', ''),
        'sword_qty': filters.get('sword_qty', ''),
        'sword_op': filters.get('sword_op', ''),
        'torch_qty': filters.get('torch_qty', ''),
        'torch_op': filters.get('torch_op', ''),
        # Landmark

        # Pieces
        "warrior_qty": filters.get('warrior_qty', ""),
        "warrior_op": filters.get('warrior_op', ""),
        "building_qty": filters.get('building_qty', ""),
        "building_op": filters.get('building_op', ""),
        "token_qty": filters.get('token_qty', ""),
        "token_op": filters.get('token_op', ""),
        "card_qty": filters.get('card_qty', ""),
        "card_op": filters.get('card_op', ""),
        "other_qty": filters.get('other_qty', ""),
        "other_op": filters.get('other_op', ""),
    }

    if request.htmx:
        return render(request, "the_keep/partials/advanced_search_results.html", context)    
    else:
        return render(request, "the_keep/advanced_search.html", context)

# END ADVANCED SEARCHES


@editor_required
def add_piece(request, id=None):
    if request.headers.get("HX-Request") != "true":
        raise Http404()

    piece = get_object_or_404(Piece, id=id) if id else Piece()

    piece_type = request.GET.get("piece")
    slug = request.GET.get("slug")
    form_type = request.GET.get("type")
    language_code = request.GET.get("language_code")

    parent = get_object_or_404(Post, slug=slug)
    can_edit = user_can_edit(request, parent)
    if not can_edit:
        raise PermissionDenied()

    if piece_type not in Piece.TypeChoices.values:
        return HttpResponseBadRequest("Invalid piece type")

    form = PieceForm(
        request.POST or None,
        request.FILES or None,
        instance=piece,
    )

    form_id = request.POST.get("form_id") or f"add-piece-form-{uuid.uuid4().hex[:8]}"

    context = {
        "form": form,
        "object": parent,
        "post": parent,
        "piece_type": piece_type,
        "piece": piece,
        "can_edit": can_edit,
        "language_code": language_code,
        "form_id": form_id,
    }

    if request.method == "POST":
        if form.is_valid():
            piece = form.save(commit=False)
            piece.parent = parent
            piece.type = piece_type
            piece.save()

            piece.fresh_small_icon_url = (
                get_fresh_image_url(piece.small_icon)
                if piece.small_icon else None
            )

            context["piece"] = piece

            template = (
                "the_keep/deckgroup/partials/piece_row.html"
                if form_type == "row"
                else "the_keep/partials/piece_line.html"
            )
            return render(request, template, context)            

        template = (
            "the_keep/deckgroup/partials/piece_form_row.html"
            if form_type == "row"
            else "the_keep/partials/piece_add.html"
        )
        return render(request, template, context)

    # GET
    template = (
        "the_keep/deckgroup/partials/piece_form_row.html"
        if form_type == "row"
        else "the_keep/partials/piece_update.html"
        if id
        else "the_keep/partials/piece_add.html"
    )

    return render(request, template, context)

@editor_required
def delete_piece(request, id):
    if not request.htmx:
        raise Http404("Not an HTMX request")
    piece = get_object_or_404(Piece, id=id)
    # Check if the user can edit the parent post
    if user_can_edit(request, piece.parent):
        piece.delete()
        return HttpResponse('')
    else:
        raise PermissionDenied()


@login_required
def post_settings_hub(request, slug):
    """Settings hub page consolidating all post management actions."""
    post = get_object_or_404(Post, slug=slug)
    Klass = COMPONENT_MAPPING.get(post.component)
    obj = get_object_or_404(Klass, slug=slug)

    can_edit = user_can_edit(request, obj)
    if not can_edit:
        raise PermissionDenied

    profile = request.user.profile
    is_designer = profile == obj.designer
    language_code = request.GET.get('lang') or get_language()
    language = Language.objects.filter(code=language_code).first()

    # Stable/Testing readiness (anyone who can edit the post)
    stable_ready = None
    testing_ready = None
    if can_edit:
        games = obj.get_games_queryset()
        stable_ready_result = obj.stable_check()
        stable_ready = stable_ready_result.stable_ready
        if obj.status == '3' and games.count() > 0:
            testing_ready = True

    # Law state
    existing_law = Law.objects.filter(group__post=post).first()
    editable_law = None
    if existing_law:
        editable_law = Law.objects.filter(group__post=post, language=language, prime_law=True).first()

    # FAQ state
    existing_faq = FAQ.objects.filter(post=post).first()
    available_faq = None
    if existing_faq:
        available_faq = FAQ.objects.filter(post=post, language=language).first()

    # Translations count
    available_translations = obj.translations.count()

    # Decks/Cards
    has_decks = obj.decks.exists()

    # Surveys linked to this post
    from the_tavern.models import Survey
    survey_count = Survey.objects.filter(post=post).count()

    # Only admin can delete
    can_delete = profile.admin

    # Linked forge draft (its source), if any. An explicit query rather than the
    # reverse accessor: obj is a Post subclass instance.
    from the_forge.models import ForgedFaction
    forged_faction = ForgedFaction.objects.filter(published_post_id=obj.pk).first()

    context = {
        'object': obj,
        'post': post,
        'object_component': obj.get_component_display(),
        'forged_faction': forged_faction,
        'can_edit': can_edit,
        'is_designer': is_designer,
        'stable_ready': stable_ready,
        'testing_ready': testing_ready,
        'existing_law': existing_law,
        'editable_law': editable_law,
        'available_faq': available_faq,
        'available_translations': available_translations,
        'has_decks': has_decks,
        'survey_count': survey_count,
        'can_delete': can_delete,
        'is_admin': profile.admin,
        'tts_status': tts_status(obj) if profile.admin else None,
        'language_code': language_code,
    }
    return render(request, 'the_keep/post_settings_hub.html', context)


@login_required
def post_pieces_view(request, slug):
    """Standalone page for editing a post's component pieces."""
    post = get_object_or_404(Post, slug=slug)
    Klass = COMPONENT_MAPPING.get(post.component)
    obj = get_object_or_404(Klass, slug=slug)

    if not user_can_edit(request, obj):
        raise PermissionDenied

    language_code = request.GET.get('lang') or get_language()

    warriors = []
    for piece in obj.warriors():
        if piece.small_icon:
            piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
        warriors.append(piece)

    buildings = []
    for piece in obj.buildings():
        if piece.small_icon:
            piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
        buildings.append(piece)

    tokens = []
    for piece in obj.tokens():
        if piece.small_icon:
            piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
        tokens.append(piece)

    cards = []
    for piece in obj.cards():
        if piece.small_icon:
            piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
        cards.append(piece)

    otherpieces = []
    for piece in obj.otherpieces():
        if piece.small_icon:
            piece.fresh_small_icon_url = get_fresh_image_url(piece.small_icon)
        otherpieces.append(piece)

    context = {
        'object': obj,
        'post': post,
        'component': obj.component,
        'can_edit': True,
        'warriors': warriors,
        'buildings': buildings,
        'tokens': tokens,
        'cards': cards,
        'otherpieces': otherpieces,
        'language_code': language_code,
    }
    return render(request, 'the_keep/post_pieces.html', context)


# This view is used to check the status of a Post and return playtest details. The page is intentionally 'game-ified' to encourage playtests with different components.

def status_check(request, slug):
    # Get the Post object based on the slug from the URL
    post = get_object_or_404(Post, slug=slug)

    Klass = COMPONENT_MAPPING.get(post.component)
    obj = get_object_or_404(Klass, slug=slug)

    language_code = get_language()
    language = Language.objects.filter(code=language_code).first()
    object_translation = obj.translations.filter(language=language).first()
    object_title = object_translation.translated_title if object_translation and object_translation.translated_title else obj.title



    stable = obj.stable_check()

    stable_ready = stable.stable_ready
    play_count = stable.play_count
    play_threshold = stable.game_threshold
    player_count = stable.unique_players
    player_threshold = stable.player_threshold
    official_faction_count = stable.official_faction_count
    official_faction_threshold = stable.faction_threshold
    official_map_count = stable.official_map_count
    official_map_threshold = stable.map_threshold
    official_deck_count = stable.official_deck_count
    official_deck_threshold = stable.deck_threshold
    official_faction_queryset = stable.official_faction_queryset
    unplayed_faction_queryset = stable.unplayed_faction_queryset
    official_map_queryset = stable.official_map_queryset
    unplayed_map_queryset = stable.unplayed_map_queryset
    official_deck_queryset = stable.official_deck_queryset
    unplayed_deck_queryset = stable.unplayed_deck_queryset

    
    if obj.component == 'Faction' or obj.component == 'Vagabond' or obj.component == 'Clockwork':
        win_count = stable.win_count
        loss_count = stable.loss_count
        if win_count != 0:
            win_completion = '100%'
        else:
            win_completion = '1%'

        if loss_count != 0:
            loss_completion = '100%'
        else:
            loss_completion = '1%'
    else:
        win_count = 0
        loss_count = 0
        win_completion = '100%'
        loss_completion = '100%'

    play_calculation = max(min(100, play_count/play_threshold*100),1)
    if play_count:
        play_calculation = max(play_calculation,24)
    play_completion = f'{play_calculation}%'

    player_calculation = max(min(100, player_count/player_threshold*100),1)
    if player_count:
        player_calculation = max(player_calculation, 24)
    player_completion = f'{player_calculation}%'

    official_faction_calculation = max(min(100, official_faction_count/official_faction_threshold*100),1)
    if official_faction_count:
        official_faction_calculation = max(official_faction_calculation,24)
    official_faction_completion = f'{official_faction_calculation}%'

    faction_icon_width = f'{1/official_faction_threshold*100}%'

    if official_map_threshold != 0:
        official_map_calculation = max(min(100, official_map_count/official_map_threshold*100),1)
    else:
        official_map_calculation = 1
    if official_map_count:
        official_map_calculation = max(official_map_calculation,24)
    official_map_completion = f'{official_map_calculation}%'
    if official_map_threshold:
        map_icon_width = f'{1/official_map_threshold*100}%'
    else:
        map_icon_width = '100%'

    if official_deck_threshold != 0:
        official_deck_calculation = max(min(100, official_deck_count/official_deck_threshold*100),1)
    else:
        official_deck_calculation = 1
    if official_deck_count:
        official_deck_calculation = max(official_deck_calculation,24)
    official_deck_completion = f'{official_deck_calculation}%'

    if official_deck_threshold:
        deck_icon_width = f'{1/official_deck_threshold*100}%'
    else:
        deck_icon_width = '100%'

    total_threshold = play_threshold + player_threshold + official_deck_threshold + official_faction_threshold + official_map_threshold
    if obj.component == 'Faction' or obj.component == 'Vagabond' or obj.component == 'Clockwork':
        total_threshold += 2
    total_count = min(play_count,play_threshold) + min(player_count,player_threshold) + min(official_deck_count,official_deck_threshold) + min(official_faction_count,official_faction_threshold) + min(official_map_count,official_map_threshold) + min(win_count,1) + min(loss_count,1)
    total_completion = max(min(100, total_count / total_threshold * 100),1)
    if play_count:
        total_completion = max(total_completion,16)
    total_completion = f'{total_completion}%'

    if obj.color:
        object_color = obj.color
    else:
        if request.user.is_authenticated:
            if request.user.profile.theme:
                object_color = request.user.profile.theme.theme_color
            else:
                object_color = "#5f788a"
        else:
            object_color = "#5f788a"
    
    # Meta Tags
    absolute_uri = build_absolute_uri(request, obj.get_absolute_url())
    meta_title = f'{obj.title} Status'
    meta_description = f'{total_completion} Progress towards Stable Status ({total_count}/{total_threshold})'
    meta_image_url = obj.get_meta_image_url(language)

    context = {
        'object': obj,
        'object_color': object_color,
        'object_component': obj.component,
        'object_title': object_title,
        'stable_ready': stable_ready,

        'play_count': play_count,
        'play_threshold': play_threshold,
        'play_completion': play_completion,

        'player_count': player_count,
        'player_threshold': player_threshold,
        'player_completion': player_completion,

        'official_faction_count': official_faction_count,
        'official_faction_threshold': official_faction_threshold,
        'official_faction_completion': official_faction_completion,
        'official_faction_queryset': official_faction_queryset,
        'unplayed_faction_queryset': unplayed_faction_queryset,
        'faction_icon_width': faction_icon_width,

        'official_map_count': official_map_count,
        'official_map_threshold': official_map_threshold,
        'official_map_completion': official_map_completion,
        'official_map_queryset': official_map_queryset,
        'unplayed_map_queryset': unplayed_map_queryset,
        'map_icon_width': map_icon_width,

        'official_deck_count': official_deck_count,
        'official_deck_threshold': official_deck_threshold,
        'official_deck_completion': official_deck_completion,
        'official_deck_queryset': official_deck_queryset,
        'unplayed_deck_queryset': unplayed_deck_queryset,
        'deck_icon_width': deck_icon_width,

        'win_count': win_count,
        'win_completion': win_completion,

        'loss_count': loss_count,
        'loss_completion': loss_completion,

        'total_count': total_count,
        'total_threshold': total_threshold,
        'total_completion': total_completion,

        'absolute_uri': absolute_uri,
        'meta_title': meta_title,
        'meta_description': meta_description,
        'meta_image_url': meta_image_url,
    }

    return render(request, 'the_keep/status_check.html', context)


# This view is so that the owner of a Post can mark it as Stable directly
@player_onboard_required
def confirm_stable(request, slug):
    # Get the Post object based on the slug from the URL
    post = get_object_or_404(Post, slug=slug)

    Klass = COMPONENT_MAPPING.get(post.component)
    obj = get_object_or_404(Klass, slug=slug)

    stable = obj.stable_check()
    # print(stable)
    # if stable[0] == False:
    if stable.stable_ready == False:
        messages.info(request, _('{} has not yet met the stability requirements.').format(object))
        return redirect('status-check', slug=obj.slug)
    
    # Check if the current user can edit this post
    if not user_can_edit(request, obj):
        messages.error(request, _("You are not authorized to make this change."))
        return redirect('status-check', slug=obj.slug)


    # If form is submitted (POST request)
    if request.method == 'POST':
        # Update the `stable` property to True. Use the enum value ('1'), not the
        # raw int 1: Post.save() compares self.status against StatusChoices.STABLE
        # (a string) to detect the Stable transition and fire notify_component_stable.
        # A raw int would make that comparison False and silently skip the DM.
        obj.status = StatusChoices.STABLE
        obj.save()

        # Redirect to a success page or back to the post detail page
        messages.success(request, _('{} has been marked as "Stable".').format(obj.title))
        return redirect(obj.get_absolute_url())

    # If GET request, render the confirmation form
    form = StatusConfirmForm()
    context = {
        'form': form, 
        'post': obj,
        'post_title': post.title,
        'post_component': post.component,
    }
    return render(request, 'the_keep/confirm_stable.html', context)

# This view is so that the owner of a Post can mark it as Testing directly
@player_onboard_required
def confirm_testing(request, slug):
    # Get the Post object based on the slug from the URL
    post = get_object_or_404(Post, slug=slug)

    Klass = COMPONENT_MAPPING.get(post.component)
    obj = get_object_or_404(Klass, slug=slug)

    testing = obj.get_games_queryset().count() > 0

    # print(stable)

    if testing == False:
        messages.info(request, _('{} has not yet recorded a playtest.').format(object))
        return redirect('status-check', slug=obj.slug)
    
    # Check if the current user can edit this post
    if not user_can_edit(request, obj):
        messages.error(request, _("You are not authorized to make this change."))
        return redirect('status-check', slug=obj.slug)

    # If form is submitted (POST request)
    if request.method == 'POST':
        # Update the `testing` property to True
        obj.status = 2
        obj.save()

        # Redirect to a success page or back to the post detail page
        messages.success(request, _('{} has been marked as "Testing".').format(obj.title))
        return redirect(obj.get_absolute_url())

    # If GET request, render the confirmation form
    form = StatusConfirmForm()
    context = {
        'form': form, 
        'post': obj,
        'post_title': post.title,
        'post_component': post.component,
    }
    return render(request, 'the_keep/confirm_testing.html', context)



#### PNP Assets

@player_required_class_based_view
class PNPAssetCreateView(CreateView):
    model = PNPAsset
    form_class = PNPAssetCreateForm
    template_name = 'the_keep/asset_form.html'

    def form_valid(self, form):
        # Set the 'shared_by' field to the current user's profile
        if not self.request.user.profile.admin:
            form.instance.shared_by = self.request.user.profile
         # Unpin resource
        form.instance.pinned = False
        return super().form_valid(form)

    def get_form_kwargs(self):
        # Add the current user to the form kwargs
        kwargs = super().get_form_kwargs()
        kwargs['profile'] = self.request.user.profile
        return kwargs    
    
    def get_success_url(self):
        asset = self.object
        fields = [
            {'name': 'Posted by:', 'value': self.request.user.profile.name},
        ]
        send_rich_discord_message_task.delay(f'{asset}', category='FAQ Law', title='New Asset', fields=fields)
        # Redirect to the asset list
        return reverse_lazy('asset-list') 




@player_required_class_based_view
class PNPAssetUpdateView(UpdateView):
    model = PNPAsset
    form_class = PNPAssetCreateForm  # Reusing the form
    template_name = 'the_keep/asset_form.html'


    def form_valid(self, form):
        # Unpin resource
        # Access the old link value from the model instance
        old_link = form.instance.pk and PNPAsset.objects.get(pk=form.instance.pk).link

        # Check if the link has changed
        if old_link != form.cleaned_data['link']:
            # If the link has changed, set pinned to False
            form.instance.pinned = False
         
        return super().form_valid(form)

    # Optionally, override `get_object` to ensure permissions or ownership checks
    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
                # Ensure the current user can update the object
        if obj.shared_by != self.request.user.profile and not self.request.user.profile.admin:
            raise PermissionDenied("You are not authorized to edit this resource.")
        return obj

    def get_form_kwargs(self):
        # Add the current user to the form kwargs
        kwargs = super().get_form_kwargs()
        kwargs['profile'] = self.request.user.profile
        return kwargs 

    def get_success_url(self):
        asset = self.object
        fields = [
            {'name': 'Edited by:', 'value': self.request.user.profile.name},
        ]
        send_rich_discord_message_task.delay(f'{asset}', category='FAQ Law', title='Edited Asset', fields=fields)
        # Redirect to the asset list
        return reverse_lazy('asset-list') 

class PNPAssetDetailView(DetailView):
    model = PNPAsset
    context_object_name = 'resource'
    template_name = 'the_keep/resource_detail.html'



class PNPAssetListView(ListView):
    model = PNPAsset
    template_name = 'the_keep/asset_list.html'
    context_object_name = 'objects'

        
        # Filter the queryset if there is a search query
    def get_queryset(self):
        queryset = super().get_queryset()

        player_slug = self.kwargs.get('slug')

        if player_slug:
            # Filter for assets shared by player
            queryset = queryset.filter(shared_by__slug=player_slug)
        else:
            # Filter for only pinned assets
            queryset = queryset.filter(pinned=True)
        
        # Get the search query from the GET parameters
        search_query = self.request.GET.get('search', '')
        search_type = self.request.GET.get('search_type', '')
        file_type = self.request.GET.get('file_type', '')

        # If a search query is provided, filter the queryset based on title, category, and shared_by
        if search_query:
            queryset = queryset.filter(
                Q(title__icontains=search_query) |
                Q(shared_by__discord__icontains=search_query)
            )
        if search_type:
            queryset = queryset.filter(category__icontains=search_type)

        if file_type:
            queryset = queryset.filter(file_type__icontains=file_type)

        return queryset


    def get_context_data(self, **kwargs):
        # Add current user to the context data
        context = super().get_context_data(**kwargs)
        context['active_page'] = 'workshop'  # Set active page for navigation
        if self.request.user.is_authenticated:
            context['profile'] = self.request.user.profile  # Adding the user to the context
            context['shared_assets'] = PNPAsset.objects.filter(shared_by__slug=self.request.user.profile.slug)
            # theme = self.request.user.profile.theme
        else:
            context['profile'] = None
            context['shared_assets'] = None
            # theme = None
        theme = get_theme(self.request)
        # background_image = BackgroundImage.objects.filter(theme=theme, page="resources").order_by('?').first()
        # all_foreground_images = ForegroundImage.objects.filter(theme=theme, page="resources")
        # # Group the images by location
        # grouped_by_location = groupby(sorted(all_foreground_images, key=lambda x: x.location), key=lambda x: x.location)
        # # Select a random image from each location
        # foreground_images = [random.choice(list(group)) for _, group in grouped_by_location]
        background_image, foreground_images, theme_artists, background_pattern = get_thematic_images(theme=theme, page='resources')
        context['background_image'] = background_image
        context['foreground_images'] = foreground_images
        context['background_pattern'] = background_pattern
        context['page_artists'] = theme_artists

        
        # Get the search query from the GET parameters
        search_query = self.request.GET.get('search', '')
        search_type = self.request.GET.get('search_type', '')
        file_type = self.request.GET.get('file_type', '')
        if search_query or search_type or file_type:
            queryset = PNPAsset.objects.filter(pinned=False)
        else:
            queryset = PNPAsset.objects.none()

        # If a search query is provided, filter the queryset based on title, category, and shared_by
        if search_query:
            queryset = queryset.filter(
                Q(title__icontains=search_query) |
                Q(shared_by__discord__icontains=search_query)
            )
        if search_type:
            queryset = queryset.filter(category__icontains=search_type)

        if file_type:
            queryset = queryset.filter(file_type__icontains=file_type)

     

        context['unpinned_assets'] = queryset

        return context
    
    def render_to_response(self, context, **response_kwargs):

        # Check if it's an HTMX request
        if self.request.headers.get('HX-Request') == 'true':
            # Only return the part of the template that HTMX will update
            return render(self.request, 'the_keep/partials/asset_list_table.html', context)

        if self.request.user.is_authenticated:
            send_discord_message_task.delay(f'[{self.request.user}]({build_absolute_uri(self.request, self.request.user.profile.get_absolute_url())}) viewing The Workshop')
        # else:
        #     send_discord_message_task.delay(f'{get_uuid(self.request)} viewing The Workshop')

        return super().render_to_response(context, **response_kwargs)


class MyPNPAssetListView(LoginRequiredMixin, ListView):
    model = PNPAsset
    template_name = 'the_keep/asset_list.html'
    context_object_name = 'objects'

    def get_queryset(self):
        queryset = super().get_queryset()
        # Filter for assets shared by the current logged-in user
        queryset = queryset.filter(shared_by=self.request.user.profile)

        # Get the search query from the GET parameters
        search_query = self.request.GET.get('search', '')
        search_type = self.request.GET.get('search_type', '')
        file_type = self.request.GET.get('file_type', '')

        # If a search query is provided, filter the queryset
        if search_query:
            queryset = queryset.filter(Q(title__icontains=search_query))
        if search_type:
            queryset = queryset.filter(category__icontains=search_type)
        if file_type:
            queryset = queryset.filter(file_type__icontains=file_type)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_page'] = 'my-resources'  # Set active page for navigation
        context['profile'] = self.request.user.profile
        context['shared_assets'] = self.get_queryset()

        theme = get_theme(self.request)
        background_image, foreground_images, theme_artists, background_pattern = get_thematic_images(theme=theme, page='resources')
        context['background_image'] = background_image
        context['foreground_images'] = foreground_images
        context['background_pattern'] = background_pattern
        context['page_artists'] = theme_artists

        # Add unpinned_assets as empty for consistency with the template
        context['unpinned_assets'] = PNPAsset.objects.none()

        return context

    def render_to_response(self, context, **response_kwargs):
        # Check if it's an HTMX request
        if self.request.headers.get('HX-Request') == 'true':
            return render(self.request, 'the_keep/partials/asset_list_table.html', context)

        return super().render_to_response(context, **response_kwargs)


@player_required_class_based_view
class PNPAssetDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = PNPAsset
    template_name = 'the_keep/asset_confirm_delete.html'
    success_url = reverse_lazy('asset-list')   # The default success URL after deletion

    def test_func(self):
        asset = self.get_object()
        # print("testing delete function")
        return self.request.user.profile == asset.shared_by or self.request.user.profile.admin  # Ensure only the designer can delete

    def post(self, request, *args, **kwargs):
        # print('Trying to delete')
        asset = self.get_object()
        name = asset.title
        try:
            # Attempt to delete the asset
            response = self.delete(request, *args, **kwargs)
            # Add success message upon successful deletion
            messages.success(request, f"The asset link '{name}' was successfully deleted.")
            return response
        except ProtectedError:
            # Handle the case where the deletion fails due to foreign key protection
            messages.error(request, f"The asset link '{name}' cannot be deleted.")
            # Redirect back to the asset detail page
            return redirect('asset-list')
        except IntegrityError:
            # Handle other integrity errors (if any)
            messages.error(request, "An error occurred while trying to delete this asset.")
            return redirect('asset-list')
        

@admin_required
def pin_asset(request, id):

    obj = get_object_or_404(PNPAsset, id=id)
    asset_pinned = obj.pinned
    if asset_pinned:
        obj.pinned = False
    else:
        obj.pinned = True
    obj.save()

    return render(request, 'the_keep/partials/asset_pins.html', {'obj': obj})



def search_translatable_posts(model, query, language_object, view_status):
    return model.objects.filter(
        Q(title__icontains=query) |
        Q(designer__display_name__icontains=query) |
        Q(designer__discord__icontains=query) |
        Q(translations__translated_title__icontains=query, translations__language=language_object),
        status__lte=view_status
    ).annotate(
        selected_title=Coalesce(
            Subquery(
                PostTranslation.objects.filter(
                    post=OuterRef('pk'),
                    language=language_object
                ).values('translated_title')[:1],
                output_field=models.CharField()
            ),
            'title'
        )
    ).distinct().order_by('status')


def universal_search(request):
    query = request.GET.get('query', '')
    
    
    if request.user.is_authenticated:
        view_status = request.user.profile.view_status
    else:
        view_status = 4

    # If the query is empty, set all results to empty QuerySets
    scorecards = ScoreCard.objects.none()
    translations = PostTranslation.objects.none()
    translated_posts = Post.objects.none()

    language_code = get_language()
    language_object = Language.objects.filter(code=language_code).first()

    if not query:
        factions = Faction.objects.none()
        maps = Map.objects.none()
        decks = Deck.objects.none()
        vagabonds = Vagabond.objects.none()
        landmarks = Landmark.objects.none()
        hirelings = Hireling.objects.none()
        tweaks = Tweak.objects.none()
        expansions = Expansion.objects.none()
        players = Profile.objects.none()
        games = Game.objects.none()
        tournaments = Tournament.objects.none()
        stages = Stage.objects.none()
        rounds = Round.objects.none()
        resources = PNPAsset.objects.none()
        pieces = Piece.objects.none()
        color_group = None
        laws = Law.objects.none()
        bot_laws = Law.objects.none()
        fan_laws = Law.objects.none()
        cards = Card.objects.none()
    else:
        # If the query is not empty, perform the search as usual
        factions = search_translatable_posts(Faction, query, language_object, view_status)
        maps = search_translatable_posts(Map, query, language_object, view_status)
        decks = search_translatable_posts(Deck, query, language_object, view_status)
        vagabonds = search_translatable_posts(Vagabond, query, language_object, view_status)
        landmarks = search_translatable_posts(Landmark, query, language_object, view_status)
        hirelings = search_translatable_posts(Hireling, query, language_object, view_status)
        tweaks = search_translatable_posts(Tweak, query, language_object, view_status)

        expansions = Expansion.objects.filter(
            Q(title__icontains=query)|Q(designer__display_name__icontains=query)|Q(designer__discord__icontains=query))
        players = Profile.objects.filter(Q(display_name__icontains=query)|Q(discord__icontains=query)|Q(dwd__icontains=query))
        
        if request.user.is_authenticated:
            if request.user.profile.player:
                scorecards = ScoreCard.objects.filter(game_group__icontains=query, effort=None, recorder=request.user.profile)
        
        games = Game.objects.filter(nickname__icontains=query)     
        tournaments = Tournament.objects.filter(name__icontains=query)  
        stages = Stage.objects.filter(name__icontains=query, tournament__use_stages=True)
        rounds = Round.objects.filter(name__icontains=query, stage__isnull=False, stage__use_rounds=True)
        resources = PNPAsset.objects.filter(Q(title__icontains=query)|Q(shared_by__display_name__icontains=query)|Q(shared_by__discord__icontains=query), pinned=True)
        pieces = Piece.objects.filter(name__icontains=query, parent__status__lte=view_status).order_by('parent__status')
        color_group = ColorChoices.get_color_by_name(color_name=query)
        if len(query) > 3:
            translations = PostTranslation.objects.filter(
                translated_title__icontains=query,
                post__status__lte=view_status,).exclude(language=language_object)
            translated_posts = Post.objects.filter(
                title__icontains=query,
                language__isnull=False,
                status__lte=view_status,
                translations__isnull=False).exclude(language=language_object).distinct().order_by('status')
            
        # Laws, look for exact matches first, then contains matches
        laws = Law.objects.filter(
            language__code=language_code,
            group__type__in=['Official', 'Appendix'],
            group__public=True
        ).filter(
            (Q(plain_title__iexact=query) | Q(law_code__iexact=query) | Q(plain_description__iexact=query))
        )
        if not laws:
            laws = Law.objects.filter(
                language__code=language_code,
                group__type__in=['Official', 'Appendix'],
                group__public=True
            ).filter(
                (Q(plain_title__icontains=query) | Q(plain_description__icontains=query))
            )

        bot_laws = Law.objects.filter(
            language__code=language_code,
            group__type='Bot',
            group__public=True
        ).filter(
            (Q(plain_title__iexact=query) | Q(law_code__iexact=query))
        )
        if not bot_laws:
            bot_laws = Law.objects.filter(
                language__code=language_code,
                group__type='Bot',
                group__public=True
            ).filter(
                (Q(plain_title__icontains=query))
            )

        fan_laws = Law.objects.filter(
            language__code=language_code,
            group__type='Fan',
            group__public=True
        ).filter(
            (Q(plain_title__iexact=query) | Q(law_code__iexact=query))
        )
        if not fan_laws:
            fan_laws = Law.objects.filter(
                language__code=language_code,
                group__type='Fan',
                group__public=True
            ).filter(
                (Q(plain_title__icontains=query))
            )
        cards = Card.objects.filter(name__icontains=query)

    if color_group:
        color_count = 1
    else:
        color_count = 0

    total_results = (factions.count() + maps.count() + decks.count() + vagabonds.count() +
                     landmarks.count() + hirelings.count() + expansions.count() + 
                     players.count() + games.count() + scorecards.count() + 
                     tournaments.count() + stages.count() + rounds.count() + tweaks.count() + 
                     resources.count() + pieces.count() + color_count + translations.count() + translated_posts.count() +
                     laws.count() + bot_laws.count() + fan_laws.count() +
                     cards.count()
                     )
    
    no_results = total_results == 0

    if total_results < 10:
        result_count = total_results
    elif total_results < 16:
        result_count = 4
    else:
        result_count = 3

    context = {
        'factions': factions[:result_count],
        'maps': maps[:result_count],
        'decks': decks[:result_count],
        'vagabonds': vagabonds[:result_count],
        'landmarks': landmarks[:result_count],
        'hirelings': hirelings[:result_count],
        'tweaks': tweaks[:result_count],
        'expansions': expansions[:result_count],
        'players': players[:result_count],
        'games': games[:result_count],
        'scorecards': scorecards[:result_count],
        'tournaments': tournaments[:result_count],
        'stages': stages[:result_count],
        'rounds': rounds[:result_count],
        'resources': resources[:result_count],
        'pieces': pieces[:result_count],
        'color_group': color_group,
        'translations': translations[:result_count],
        'translated_posts': translated_posts[:result_count],
        'laws': laws[:result_count],
        'bot_laws': bot_laws[:result_count],
        'fan_laws': fan_laws[:result_count],
        'cards': cards[:result_count],
        'no_results': no_results,
        'query': query,
    }

    return render(request, 'the_keep/partials/universal_results.html', context)

# Law of Root views
def with_neighbors(laws):
    neighbors = []
    for i, law in enumerate(laws):
        prev = laws[i - 1] if i > 0 else None
        next = laws[i + 1] if i + 1 < len(laws) else None
        law.prev_law = prev
        law.next_law = next
        neighbors.append(law)
    return neighbors

def apply_neighbors_recursively(laws):
    laws = list(laws)  # Make sure it's a list for indexing
    laws = with_neighbors(laws)
    for law in laws:
        children = sorted(law.children.all(), key=lambda c: c.position)
        
        apply_neighbors_recursively(children)
    return laws

def assign_full_urls(laws, request):
    for law in laws:
        law.full_url = request.build_absolute_uri(law.get_absolute_url())
        if hasattr(law, 'children'):
            assign_full_urls(law.children.all(), request)


@editor_required
def add_law_ajax(request):

    user_profile = request.user.profile
    if request.method == 'POST':

        form = AddLawForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            group = get_object_or_404(LawGroup, id=data['group_id'])
            parent = Law.objects.filter(id=data['parent_id']).first()
            previous = Law.objects.filter(id=data['prev_id']).first()
            next_law = Law.objects.filter(id=data['next_id']).first()
          
            language = get_object_or_404(Language, id=data['language_id'])
       
            reference_ids = request.POST.getlist('reference_laws')
            reference_laws = Law.objects.filter(id__in=reference_ids)

            if group.post:
                if not user_can_edit(request, group.post):
                    messages.error(request, f"You do not have authorization to add laws to {group}.")
                    raise PermissionDenied()
            else:
                if not user_profile.admin:
                    messages.error(request, f"You do not have authorization to add to the Law of Root.")
                    raise PermissionDenied()
                
            position = Law.get_new_position(language=language, previous_law=previous, next_law=next_law, parent_law=parent)

            law = Law.objects.create(
                group=group,
                parent=parent,
                title=data['title'],
                description=data['description'],
                position=position,
                language=language
            )
            if reference_laws:
                law.reference_laws.set(reference_laws)
            law.rebuild_law_codes(group, parent, position)

            return JsonResponse({'status': 'success', 'law_id': law.id})
        else:
            print('bad form')
            for field, errors in form.errors.items():
                print(f"{field}: {errors}")
            return JsonResponse({'status': 'error', 'errors': form.errors}, status=400)
    return JsonResponse({'status': 'error'}, status=400)

@editor_required
def move_law_ajax(request, law_id, direction):
    user_profile = request.user.profile
    if request.method == 'POST':
        law = get_object_or_404(Law, id=law_id)

        if law.group.post:
            if not user_can_edit(request, law.group.post):
                messages.error(request, f"You do not have authorization to move laws in {law.group}.")
                raise PermissionDenied()
        else:
            if not user_profile.admin:
                messages.error(request, f"You do not have authorization to move in the Law of Root.")
                raise PermissionDenied() 

        # Get all sibling laws in order
        siblings = list(
            Law.objects.filter(group=law.group, parent=law.parent, prime_law=False, language=law.language)
            .order_by('position')
        )

        # Annotate with prev/next
        siblings = with_neighbors(siblings)

        # Find the same law in the updated list
        law = next(l for l in siblings if l.id == law_id)

        if direction == 'up' and law.prev_law:
            new_pos = Law.get_new_position(
                language=law.language,
                previous_law=law.prev_law.prev_law,
                next_law=law.prev_law,
                parent_law=law.parent
            )
        elif direction == 'down' and law.next_law:
            new_pos = Law.get_new_position(
                language=law.language,
                previous_law=law.next_law,
                next_law=law.next_law.next_law,
                parent_law=law.parent
            )
        else:
            return JsonResponse({'status': 'error'}, status=400)

        law.position = new_pos
        law.save()
 
        # Find the other law involved in the swap
        swapped_with = law.prev_law if direction == 'up' else law.next_law

        # Recalculate both law codes and their descendant codes
        law.update_code_and_descendants()
        swapped_with.update_code_and_descendants()
        
        return JsonResponse({'status': 'success', 'law_id': law.id})
    return JsonResponse({'status': 'error'}, status=400)


@editor_required
def edit_law_ajax(request):
    user_profile = request.user.profile
    if request.method == 'POST':
        law = get_object_or_404(Law, id=request.POST.get('law_id'))
        if law.group.post:
            if not user_can_edit(request, law.group.post):
                messages.error(request, f"You do not have authorization to edit laws in {law.group}.")
                raise PermissionDenied()
        else:
            if not user_profile.admin:
                messages.error(request, f"You do not have authorization to edit the Law of Root.")
                raise PermissionDenied() 

        form = EditLawForm(request.POST, instance=law)
        if form.is_valid():
            form.save()
            return JsonResponse({'status': 'success'})
        else:
            return JsonResponse({'status': 'error', 'errors': form.errors}, status=400)

    return JsonResponse({'status': 'error'}, status=400)

@editor_required
def edit_law_description_ajax(request):
    user_profile = request.user.profile
    if request.method == 'POST':
        law = get_object_or_404(Law, id=request.POST.get('law_id'))
        if law.group.post:
            if not user_can_edit(request, law.group.post):
                messages.error(request, f"You do not have authorization to edit laws in {law.group}.")
                raise PermissionDenied()
        else:
            if not user_profile.admin:
                messages.error(request, f"You do not have authorization to edit the Law of Root.")
                raise PermissionDenied() 

        form = EditLawDescriptionForm(request.POST, instance=law)
        if form.is_valid():
            form.save()
            return JsonResponse({'status': 'success'})
        else:
            return JsonResponse({'status': 'error', 'errors': form.errors}, status=400)

    return JsonResponse({'status': 'error'}, status=400)


@editor_required
def delete_law_ajax(request):
    user_profile = request.user.profile
    if request.method == 'POST':
        law_id = request.POST.get('law_id')
        if not law_id:
            return JsonResponse({'status': 'error', 'message': 'No ID provided'}, status=400)

        law = get_object_or_404(Law, id=law_id)
        if law.group.post:
            if not user_can_edit(request, law.group.post):
                messages.error(request, f"You do not have authorization to delete laws in {law.group}.")
                raise PermissionDenied()
        else:
            if not user_profile.admin:
                messages.error(request, f"You do not have authorization to delete the Law of Root.")
                raise PermissionDenied() 
        law.delete()

        return JsonResponse({'status': 'success'})
    return JsonResponse({'status': 'error'}, status=400)


@editor_onboard_required
def create_law_group(request, slug):
    post = get_object_or_404(Post, slug=slug)


    user_profile = request.user.profile
    if not user_can_edit(request, post):
        messages.error(request, f"You do not have authorization to create laws for {post}.")
        raise PermissionDenied()


    # Determine which languages are available (don't already have a LawGroup)
    existing_group = LawGroup.objects.filter(post=post).first()

    if existing_group:
        existing_law = Law.objects.filter(group=existing_group).first()
        if existing_law:
            return redirect('law-view', slug=existing_law.group.slug, language_code=existing_law.language.code)

    available_languages = Language.objects.all()


    if request.method == 'POST':
        form = LanguageSelectionForm(request.POST)
        form.fields['language'].queryset = available_languages
        if form.is_valid():
            language = form.cleaned_data['language']

            # Determine related model

            Klass = COMPONENT_MAPPING.get(post.component)
            obj = get_object_or_404(Klass, slug=post.slug)

            translation = PostTranslation.objects.filter(post=post, language=language).first()
            new_title = translation.translated_title if translation else post.title

            # LawGroup creation or redirect
            group, created = LawGroup.objects.get_or_create(
                post=post,
                defaults={'title': new_title}
            )
            if not created and group.laws.exists():
                return redirect('law-view', slug=group.slug, language_code=language.code)

            # Prime law
            Law.objects.create(
                group=group,
                title=group.title,
                description="",
                position=1,
                locked_position=True,
                allow_description=False,
                prime_law=True,
                language=language,
            )

            # Overview law
            Law.objects.create(
                group=group,
                title=get_translated_title("Overview", language.code),
                description="",
                position=1,
                locked_position=True,
                allow_sub_laws=False,
                language=language,
            )

            # Component-specific default laws
            if post.component == 'Map':
                Law.objects.create(
                    group=group,
                    title=get_translated_title("Setup Modifications", language.code),
                    description="",
                    position=2,
                    locked_position=True,
                    language=language,
                )

            elif post.component == 'Vagabond':
                Law.objects.create(
                    group=group,
                    title=get_translated_title("Starting Items", language.code),
                    description="",
                    position=2,
                    locked_position=True,
                    language=language,
                )
                Law.objects.create(
                    group=group,
                    title=f"Special Action: {obj.ability}",
                    description=f"{obj.ability_description}",
                    position=3,
                    locked_position=True,
                    language=language,
                )

            elif post.component in ['Faction', 'Clockwork']:
                rules_law = Law.objects.create(
                    group=group,
                    title=get_translated_title("Faction Rules and Abilities", language.code),
                    description="",
                    position=2,
                    locked_position=True,
                    allow_description=False,
                    language=language,
                )
                if post.component == 'Faction':
                    Law.objects.create(
                        group=group,
                        parent=rules_law,
                        title=get_translated_title("Crafting", language.code),
                        description="",
                        position=1,
                        locked_position=True,
                        allow_sub_laws=False,
                        language=language,
                    )

                setup_law = Law.objects.create(
                    group=group,
                    title=get_translated_title("Faction Setup", language.code),
                    description="",
                    position=3,
                    locked_position=True,
                    allow_description=False,
                    language=language,
                )
          
                Law.objects.create(group=group, parent=setup_law, title="Step 1: X", description="", position=1, language=language)
                Law.objects.create(group=group, parent=setup_law, title="Step 2: XX", description="", position=2, language=language)
                Law.objects.create(group=group, parent=setup_law, title="Step 3: XXX", description="", position=3, language=language)
                

                Law.objects.create(group=group, title=get_translated_title("Birdsong", language.code), description="", position=4, locked_position=True, language=language)
                Law.objects.create(group=group, title=get_translated_title("Daylight", language.code), description="", position=5, locked_position=True, language=language)

                evening_law = Law.objects.create(group=group, title=get_translated_title("Evening", language.code), description="", position=6, locked_position=True, language=language)
                if post.component == 'Faction':
                    Law.objects.create(
                        group=group,
                        parent=evening_law,
                        title=get_translated_title("Draw and Discard", language.code),
                        description="Draw one card, plus one per uncovered draw bonus. Then, if you have more than five cards in your hand, discard cards of your choice until you have five.",
                        position=1,
                        language=language
                    )

            # Discord notification
            fields = [{
                'name': 'Posted by:',
                'value': request.user.profile.name
            }]
            send_rich_discord_message_task.delay(f'{language} Law Created for {obj.title}', category='FAQ Law', title='New Law', fields=fields)

            return redirect('law-view', slug=group.slug, language_code=language.code)
    else:
        form = LanguageSelectionForm()
        form.fields['language'].queryset = available_languages

    return render(request, 'the_keep/law_group_create.html', {
        'form': form,
        'post': post,
    })

@editor_onboard_required
def update_law_group(request, slug, language_code):

    language = Language.objects.filter(code=language_code).first()
    if not language:
        language = Language.objects.filter(code='en').first()

    user_profile = request.user.profile
    source_group = get_object_or_404(LawGroup, slug=slug)
    first_law = Law.objects.filter(group=source_group, language=language).first()
    if first_law:
        language_code = first_law.language.code
    else:
        raise Http404(f"No laws found in {source_group}.")
    # Authorization
    if source_group.post:
        if not user_can_edit(request, source_group.post):
            messages.error(request, f"You do not have authorization to edit {source_group}.")
            raise PermissionDenied()
    else:
        if not user_profile.admin:
            messages.error(request, f"You do not have authorization to edit the Law of Root.")
            raise PermissionDenied()

    if request.method == 'POST':
        form = EditLawGroupForm(request.POST, instance=source_group, user=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, f"{source_group} Law Updated.")
            return redirect('edit-law-view', slug=source_group.slug, language_code=language_code)
    else:
        form = EditLawGroupForm(instance=source_group, user=request.user)

    return render(request, 'the_keep/law_group_edit.html', {
        'form': form,
        'source_group': source_group,
        'language_code': language_code,
    })


@editor_onboard_required
def delete_law_group(request, slug, language_code):
    user_profile = request.user.profile
    source_group = get_object_or_404(LawGroup, slug=slug)
    source_language = get_object_or_404(Language, code=language_code)

    # Authorization
    if source_group.post:
        if not user_can_edit(request, source_group.post):
            messages.error(request, f"You do not have authorization to delete laws in {source_group}.")
            raise PermissionDenied()
    else:
        if not user_profile.admin:
            messages.error(request, f"You do not have authorization to delete the Law of Root.")
            raise PermissionDenied()
        
    # POST: Perform deletion
    if request.method == "POST":
        laws_to_delete = Law.objects.filter(group=source_group, language=source_language)
        count = laws_to_delete.count()
        laws_to_delete.delete()
        messages.success(request, f"Deleted {count} law(s) from {source_group} in {source_language}.")
        if source_group.post:
            return redirect(source_group.post.get_absolute_url()) 
        else:
            return redirect('law-of-root', language_code=language_code) 

    # GET: Show confirmation page
    laws_count = Law.objects.filter(group=source_group, language=source_language).count()

    context = {
        "source_group": source_group,
        "source_language": source_language,
        "laws_count": laws_count,
        'slug': slug,
        'language_code': language_code,
    }

    return render(request, "the_keep/law_group_delete.html", context)

@editor_onboard_required
def copy_law_group_view(request, slug, language_code=None):
    user_profile = request.user.profile
    source_group = get_object_or_404(LawGroup, slug=slug)
    if language_code:
        source_language = get_object_or_404(Language, code=language_code)
    else:
        first_law = Law.objects.filter(group=source_group).order_by('id').first()
        if not first_law:
            source_language = Language.objects.filter(code='en').first()
        else:
            source_language = first_law.language

    existing_laws = Law.objects.filter(group=source_group, language=source_language)
    if not existing_laws:
        return redirect('law-view', slug=slug, language_code=language_code)

    post = source_group.post
    # Admins are always allowed
    if user_profile.admin:
        pass

    # If there's a post, allow only if the user can edit that post
    elif source_group.post:
        if not user_can_edit(request, source_group.post):
            messages.error(request, f"You do not have authorization to copy '{source_group.title}'.")
            raise PermissionDenied()

    # If no post, only admins are allowed (already checked above)
    else:
        messages.error(request, f"You do not have authorization to copy '{source_group.title}'.")
        raise PermissionDenied()
        

    if request.method == "POST":
        # form = CopyLawGroupForm(request.POST, source_group=source_group)
        form = CopyLawGroupForm(source_group=source_group, data=request.POST)
        if form.is_valid():
            target_language = form.cleaned_data['language']
            duplicate_laws_for_language(source_group, source_language, target_language)
            return redirect('law-view', slug=slug, language_code=target_language.code)
    else:
        form = CopyLawGroupForm(source_group=source_group)

    return render(request, 'the_keep/law_group_copy.html', {
        'law_group': source_group,
        'form': form,
        'post': post,
        'language_code': language_code,
        'source_language': source_language,
    })


def law_table_of_contents(request, language_code=''):

    query = request.GET.get("q", "")
    filter_type = request.GET.get('type', 'all')

    if not language_code:
        language_code = get_language()
    language = Language.objects.filter(code=language_code, law__isnull=False).first()
    if not language:
        language = Language.objects.first()
    available_languages_qs = Law.objects.filter(group__public=True).exclude(language=language)
    available_languages = Language.objects.filter(
            law__in=available_languages_qs
        ).exclude(id=language.id).distinct()
    if request.user.is_authenticated and request.user.profile.admin:
        laws = Law.objects.filter(language=language)
    elif request.user.is_authenticated:
        laws = Law.objects.filter(
            Q(language=language) & (
                Q(group__public=True) | Q(group__post__designer=request.user.profile)
            )
        )
    else:
        laws = Law.objects.filter(language=language, group__public=True)

    # Filter by type
    # if filter_type == 'official':
    #     laws = laws.filter(Q(group__post__isnull=True) | Q(group__post__official=True))
    # elif filter_type == 'fan':
    #     laws = laws.filter(group__post__official=False)

    if filter_type == 'official':
        laws = laws.filter(Q(group__type='Official') | Q(group__type='Bot') | Q(group__type='Appendix'))
    elif filter_type == 'fan':
        laws = laws.filter(group__type='Fan')

    

    if query:
        search_q = Q(title__icontains=query) | Q(description__icontains=query)
        # official_laws = laws.filter(Q(search_q) & (Q(group__type="Official") | Q(group__type="Appendix"))).distinct()
        # bot_laws = laws.filter(search_q, group__type="Bot").distinct()
        # fan_laws = laws.filter(search_q, group__type="Fan").distinct()

        # Annotate laws with match strength
        laws_with_rank = laws.filter(Q(search_q)).annotate(
            match_rank=Case(
                When(title__iexact=query, then=0),
                When(title__iexact=query+".", then=0),
                When(title__icontains=query, then=1),
                When(description__icontains=query, then=2),
                default=3,
                output_field=IntegerField(),
            )
        ).order_by('match_rank', 'title')

        official_laws = laws_with_rank.filter(
            Q(group__type__in=["Official", "Appendix"])
        )

        bot_laws = laws_with_rank.filter(group__type="Bot")
        fan_laws = laws_with_rank.filter(group__type="Fan")

        # For postgres
        # query_vec = SearchQuery(query)

        # vector = (
        #     SearchVector('title', weight='A') +
        #     SearchVector('description', weight='B')
        # )

        # laws_with_rank = laws.annotate(
        #     search_vector=vector,
        #     search_rank=SearchRank(vector, query_vec)
        # ).filter(
        #     search_vector=query_vec
        # ).order_by('-search_rank')

        # official_laws = laws_with_rank.filter(group__type__in=["Official", "Appendix"])
        # bot_laws      = laws_with_rank.filter(group__type="Bot")
        # fan_laws      = laws_with_rank.filter(group__type="Fan")


    else:
        official_laws = laws.filter(
            Q(prime_law=True) & (Q(group__type="Official") | Q(group__type="Appendix"))
        )
        bot_laws = laws.filter(prime_law=True, group__type="Bot")
        fan_laws = laws.filter(prime_law=True, group__type="Fan")
    

    date_updated = None
    law_link = None
    if official_laws:
        rule_file = RulesFile.objects.filter(language=language, post__isnull=True, status=RulesFile.Status.ACTIVE).first()
        if rule_file:
            date_updated = rule_file.commit_date
            law_link = f'https://rules.ledergames.com/?product=root&locale={language.locale}&printing={rule_file.version}'

    context = {
        # 'laws': laws,
        'official_laws': official_laws,
        'bot_laws': bot_laws,
        'fan_laws': fan_laws,
        'language_code': language.code,
        'available_languages': available_languages,
        'selected_language': language,
        'query': query,
        'date_updated': date_updated,
        'law_link': law_link,
    }

    if request.htmx:
        return render(request, "the_keep/partials/law_table.html", context)
    return render(request, "the_keep/law_table.html", context)


def get_law_group_context(request, slug, language_code, edit_mode):

    language = Language.objects.filter(code=language_code).first()
    if not language:
        language = Language.objects.filter(code='en').first()

    group = get_object_or_404(LawGroup, slug=slug)

    if group.type == LawGroup.TypeChoices.OFFICIAL:
        title_string = "Law of Root"
    elif group.type == LawGroup.TypeChoices.BOT:
        title_string = "Law of Rootbotics"
    elif group.type == LawGroup.TypeChoices.FAN:
        title_string = "Fan Law of Root"
    elif group.type == LawGroup.TypeChoices.APPENDIX:
        title_string = "Law of Root Appendix"


    law_title = f"{title_string} - {group.title}"


    highlight_id = request.GET.get('highlight_law')
    highlight_group_id = request.GET.get('highlight_group')
    
    law_meta_description = None
    law_meta_title = None
    if highlight_id:
        selected_law = Law.objects.filter(id=highlight_id).first()
        if selected_law:
            if selected_law.prime_law:
                law_meta_title = f"{title_string} - " + clean_meta_description(selected_law.title)
            else:
                law_meta_title = f"{title_string} - " + selected_law.group.title + ": " + selected_law.law_code + " '" + clean_meta_description(selected_law.title) + "'"
            law_meta_description = clean_meta_description(selected_law.description)
    elif highlight_group_id:
        selected_group = LawGroup.objects.filter(id=highlight_group_id).first()
        if selected_group:
            law_meta_title = f"{title_string} - " + clean_meta_description(selected_group.title)
            law_meta_description = ""

    try:
        prime_law = Law.objects.get(group=group, prime_law=True, language=language)
    except Law.DoesNotExist:
        raise Http404("No prime law found for this group and language.")
    except MultipleObjectsReturned:
        raise Http404("Multiple prime laws found; data integrity issue.")

    # Determine other available languages for this context
    available_languages_qs = Law.objects.filter(group__slug=slug).exclude(language=language)

    available_languages = Language.objects.filter(
            law__in=available_languages_qs
        ).exclude(id=language.id).distinct()

    can_edit = user_can_edit(request, group.post)

    raw_top_level = (
        Law.objects
        .filter(group=group, parent__isnull=True, prime_law=False, language=language)
        .order_by('position')
        .select_related('group', 'group__post')
        .prefetch_related(
        'group', 'children__group', 'children__children__group', 'children__children__children__group',
        'reference_laws', 'faqs',
        'children', 'children__reference_laws', 
        'children__children', 'children__children__reference_laws', 
        'children__children__children', 'children__children__children__reference_laws', 
        'children__children__children__children__reference_laws',
        )
    )

    if edit_mode:
        top_level_laws = apply_neighbors_recursively(raw_top_level)
    else:
        top_level_laws = list(raw_top_level)
        assign_full_urls(top_level_laws, request)
    
    previous_group = group.get_previous_by_position(language=language)
    previous_name = previous_group.get_prime_law(language=language) if previous_group else None

    next_group = group.get_next_by_position(language=language)
    next_name = next_group.get_prime_law(language=language) if next_group else None

    date_updated = None
    law_link = None
    if group.type in {group.TypeChoices.OFFICIAL, group.TypeChoices.APPENDIX}:
        rule_file = RulesFile.objects.filter(language=language, post__isnull=True, status=RulesFile.Status.ACTIVE).first()
        if rule_file:
            date_updated = rule_file.commit_date
            law_link = f'https://rules.ledergames.com/?product=root&locale={language.locale}&printing={rule_file.version}'



    return {
        'post': group.post,
        'language_code': language_code,
        'highlight_id': highlight_id,
        'highlight_group_id': highlight_group_id,
        'law_meta_description': law_meta_description,
        'law_meta_title': law_meta_title,
        'title': law_title,
        'edit_authorized': can_edit,
        'selected_language': language,
        'available_languages': available_languages,
        'previous_group': previous_group,
        'previous_name': previous_name,
        'next_group': next_group,
        'next_name': next_name,
        'prime_law': prime_law,
        'top_level_laws': top_level_laws,
        'group': group,
        'edit_mode': edit_mode,
        'date_updated': date_updated,
        'law_link': law_link,
    }

def law_group_view(request, slug, language_code):

    if request.user.is_authenticated:
        user_profile = request.user.profile
    else:
        user_profile = None

    group = get_object_or_404(LawGroup, slug=slug)
    access_denied = False
    if not group.public:
        if not user_profile:
            access_denied = True
        elif group.post:
            if not user_can_edit(request, group.post):
                access_denied = True
        else:
            if not user_profile.admin:
                access_denied = True

    if access_denied:
        messages.error(request, f"You are not authorized to view the Law of { group.title }.")
        raise PermissionDenied() 
    
    context = get_law_group_context(request, slug=slug, edit_mode=False, language_code=language_code)
    
    return render(request, 'the_keep/law_of_root.html', context)

@editor_onboard_required
def law_group_edit_view(request, slug, language_code):

    user_profile = request.user.profile


    language = Language.objects.filter(code=language_code).first()
    if not language:
        language = Language.objects.filter(code='en').first()

    group = get_object_or_404(LawGroup, slug=slug)

    can_edit = user_can_edit(request, group.post)
    if not can_edit:
        if group.post:
            messages.error(request, f"You are not authorized to edit { group.post.title }'s Law.")
        else:
            messages.error(request, f'You are not authorized to edit the Law of Root.')
        raise PermissionDenied()        
    
    if user_profile.admin:
        all_laws = Law.objects.filter(language=language).prefetch_related('group__post')
    else:
        all_laws = Law.objects.filter(
            Q(group__type="Official")
            | Q(group__post__designer=user_profile)
            | Q(group__post__co_designers=user_profile)
            | Q(group__post__moderators=user_profile),
            language=language
                ).distinct().prefetch_related('group__post')

    context = get_law_group_context(request, slug=slug, edit_mode=True, language_code=language_code)
    context['all_laws'] = all_laws

    return render(request, 'the_keep/law_of_root.html', context)


def expansion_law_group(request, expansion_slug, language_code):

    language = Language.objects.filter(code=language_code).first()
    if not language:
        language = Language.objects.filter(code='en').first()

    expansion = get_object_or_404(Expansion, slug=expansion_slug)

    groups = LawGroup.objects.filter(public=True, post__expansion=expansion)

    # Determine other available languages for this context
    available_languages_qs = Law.objects.filter(group__post__expansion__slug=expansion.slug).exclude(language=language)

    available_languages = Language.objects.filter(
            law__in=available_languages_qs
        ).exclude(id=language.id).distinct()

    all_groups_context = []
    for group in groups:
        group_context = get_law_group_context(
            request,
            slug=group.slug,
            edit_mode=False,
            language_code=language_code
        )
        all_groups_context.append(group_context)
    law_title = f'Law of Root: {expansion.title}'
    law_description = f'The strictly defined, formal rules for Root: {expansion.title}.'
    context = {
        "expansion": expansion,
        "groups": all_groups_context,
        'law_title': law_title,
        'law_description': law_description,
        'language_code': language_code,
        'selected_language': language,
        'available_languages': available_languages,
    }

    return render(request, 'the_keep/expansion_law.html', context)

def export_laws_yaml_view(request, group_slug, language_code):
    try:
        group = LawGroup.objects.get(slug=group_slug)
        language = Language.objects.get(code=language_code)
        prime_law = Law.objects.filter(group=group, language=language, prime_law=True).first()
        if not prime_law:
            raise Http404("No prime law found.")

        try:
            output = serialize_group(prime_law, include_id=False)
        except NoPrimeLawError:
            raise Http404("No prime law found.")

        # yml_data = yaml.dump(output, allow_unicode=True, sort_keys=False)
        # Adding double quote and wide lines
        yaml.representer.SafeRepresenter.default_style = '"'
        yaml.representer.SafeRepresenter.default_width = 100000  # effectively disables line breaks

        yml_data = yaml.dump(
            output,
            allow_unicode=True,
            sort_keys=False,
            Dumper=QuotedDumper,
            width=100000  
        )

        response = HttpResponse(yml_data, content_type='application/x-yaml')
        filename = f"{group.slug}_{language_code}.yml"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    except LawGroup.DoesNotExist:
        raise Http404("Law group not found.")
    except Language.DoesNotExist:
        raise Http404("Language not found.")

def download_rule(request, rule_id):
    rule = get_object_or_404(RulesFile, pk=rule_id)
    
    try:
        file_path = rule.file.path
        if os.path.exists(file_path):
            response = FileResponse(open(file_path, 'rb'))
            response['Content-Disposition'] = f'attachment; filename="{os.path.basename(file_path)}"'
            response['Content-Type'] = 'application/x-yaml'
            return response
        else:
            raise Http404("File not found")
    except Exception as e:
        raise Http404("File not found")



@admin_required
def upload_and_compare_yaml_view(request, group_slug, language_code):
    if request.method == 'POST':
        form = YAMLUploadForm(request.POST, request.FILES)
        if form.is_valid():
            uploaded_file = request.FILES['file']
            uploaded_yaml = yaml.safe_load(uploaded_file)

            try:
                group = LawGroup.objects.get(slug=group_slug)
                language = Language.objects.get(code=language_code)
                prime_law = Law.objects.filter(group=group, language=language, prime_law=True).first()
                if not prime_law:
                    return HttpResponse("No prime law found.", status=404)

                generated_yaml = serialize_group(prime_law)

                # Compare structures
                mismatches = compare_structure_strict(generated_yaml, uploaded_yaml)

                if not mismatches:
                    update_laws_by_structure(generated_yaml, uploaded_yaml, language_code)
                    messages.success(request, f'Law for {prime_law.group} successfully updated!')
                    return redirect(prime_law.get_absolute_url())

                return render(request, 'the_keep/law_upload_comparison.html', {
                    'form': form,
                    'mismatches': mismatches,
                })

            except Exception as e:
                return HttpResponse(f"Error: {str(e)}", status=500)

    else:
        form = YAMLUploadForm()

    return render(request, 'the_keep/law_upload_form.html', {'form': form})


@admin_required
def update_official_laws(request, language_code):
    language = Language.objects.get(code=language_code)
    if request.method == 'POST':
        form = YAMLUploadForm(request.POST, request.FILES)
        if form.is_valid():
            uploaded_file = request.FILES['file']
            try:
                uploaded_yaml = load_uploaded_yaml(uploaded_file)
                created, updated, mismatched, errors, all_mismatches = update_laws_from_yaml(uploaded_yaml, language, messages=request)

                if mismatched or errors:
                    parts = []
                    if errors:
                        parts.append(f"Errors in {', '.join(errors)}")
                    if mismatched:
                        parts.append(f"Mismatches in {', '.join(mismatched)}")
                    messages.error(request, ". ".join(parts) + ". Update aborted.")
                    comparison_report = generate_comparison_markdown(all_mismatches)
                    html_report = markdown.markdown(comparison_report, extensions=['fenced_code', 'tables'])
                    context = {
                        'report': html_report,
                        'mismatched': mismatched,
                        'mismatches': all_mismatches,
                        'errors': errors,
                    }
                    return render(request, 'the_keep/law_upload_comparison.html', context)
                else:
                    parts = []
                    if created:
                        parts.append(f"Created Laws for {', '.join(created)}")
                    if updated:
                        parts.append(f"Updated Laws for {', '.join(updated)}")
                    if parts:
                        messages.success(request, ". ".join(parts) + ".")

                return redirect('law-of-root', language_code=language_code)

            except Exception as e:
                return HttpResponse(f"Error processing YAML: {str(e)}", status=500)
    else:
        form = YAMLUploadForm()
    return render(request, 'the_keep/law_upload_form.html', {'form': form})

@admin_required
def manage_law_updates(request):
    new_rules = RulesFile.objects.filter(status=RulesFile.Status.NEW)
    current_rules = RulesFile.objects.filter(status=RulesFile.Status.ACTIVE)

    # Build a dict for the active and new rules
    rules_by_language = defaultdict(lambda: {'active': None, 'new': []})

    # Add active rules
    for rule in current_rules:
        rules_by_language[rule.language.name]['active'] = rule
        rules_by_language[rule.language.name]['id'] = rule.id

    # Add new rules
    for rule in new_rules:
        rules_by_language[rule.language.name]['new'].append(rule)

    last_law_check = Website.get_singular_instance().last_law_check
    context = {
        'rules_by_language': dict(rules_by_language),
        'last_law_check': last_law_check,
    }
    return render(request, 'the_keep/law_of_root_select.html', context)

@admin_required
def activate_rule(request):
    if request.method == "POST":
        rule_id = request.POST.get("rule_id")

        rule = get_object_or_404(RulesFile, id=rule_id)

        uploaded_yaml = load_uploaded_yaml(rule.file)
        created, updated, mismatched, errors, all_mismatches = update_laws_from_yaml(uploaded_yaml, rule.language, messages=request)

        if mismatched or errors:
            parts = []
            if errors:
                parts.append(f"Errors in {', '.join(errors)}")
            if mismatched:
                parts.append(f"Mismatches in {', '.join(mismatched)}")
            messages.error(request, ". ".join(parts) + ". Update aborted.")
            comparison_report = generate_comparison_markdown(all_mismatches)
            html_report = markdown.markdown(comparison_report, extensions=['fenced_code', 'tables'])
            context = {
                'report': html_report,
                'mismatched': mismatched,
                'mismatches': all_mismatches,
                'errors': errors,
            }
            return render(request, 'the_keep/law_upload_comparison.html', context)
        else:
            parts = []
            if created:
                parts.append(f"Created Laws for {', '.join(created)}")
            if updated:
                parts.append(f"Updated Laws for {', '.join(updated)}")
            if parts:
                messages.success(request, ". ".join(parts) + ".")
            rule.activate()

    return redirect('manage-law-updates')


@admin_required
def archive_rule(request):
    if request.method == "POST":
        rule_id = request.POST.get("rule_id")

        rule = get_object_or_404(RulesFile, id=rule_id)

        rule.ignore()
        if rule.status == RulesFile.Status.ARCHIVE:
            messages.success(request, f"Ignored rule {rule} moved to Archive")
        else:
            messages.warning(request, f"Failed to Archive rule {rule}")

    return redirect('manage-law-updates')


@admin_required
def check_for_law_updates(request):

    message = sync_rules_task()
    messages.success(request, message)
    return redirect('manage-law-updates')


def law_preview(request, rule_id):
    rule = get_object_or_404(RulesFile, pk=rule_id)
    
    # Read the YAML file content
    try:
        with open(rule.file.path, 'r', encoding='utf-8') as f:
            file_content = f.read()
    except FileNotFoundError:
        file_content = "File not found."

    context = {
        'rule': rule,
        'file_content': file_content,
    }

    return render(request, 'the_keep/law_preview.html', context)


# FAQs FAQ Views

def faq_queryset(*, language, require_post=True):
    """
    Base FAQ queryset with optimized joins.

    - If require_post=True:
        - filters post__isnull=False
        - select_related post + expansion
        - prefetch post translations
    - Always prefetch reference laws
    """

    qs = FAQ.objects.filter(language=language)

    if require_post:
        qs = qs.filter(post__isnull=False).select_related(
            'post',
            'post__expansion',
        )
    else:
        qs = qs.filter(post__isnull=True)

    prefetches = [
        Prefetch(
            'reference_laws',
            queryset=Law.objects.select_related(
                'group',
                'language',
            )
        ),
        Prefetch(
            'reference_cards',
            queryset=Card.objects.select_related(
                'group',
                'group__post',
                'group__language',
            )
        ),
    ]

    if require_post:
        prefetches.append(
            Prefetch(
                'post__translations',
                queryset=PostTranslation.objects.filter(language=language),
                to_attr='filtered_translations'
            )
        )

    return qs.prefetch_related(*prefetches)


def faq_search(request, slug=None, language_code=None):
    query = request.GET.get("q", "")

    if not language_code:
        language_code = get_language()
    language = get_object_or_404(Language, code=language_code)
    if not language:
        language = Language.objects.first()

    faq_editable = False
    user_profile = Profile.objects.none()
    if request.user.is_authenticated:
        user_profile = request.user.profile

    if slug:
        post = get_object_or_404(
            Post.objects.select_related('designer', 'expansion'),
            slug=slug
        )
        faqs = faq_queryset(
            language=language,
            require_post=True,
        ).filter(post=post)

        # faqs = FAQ.objects.filter(
        #     post=post,
        #     language=language
        # ).select_related(
        #     'post',
        #     'post__expansion',
        # ).prefetch_related(
        #     Prefetch(
        #         'post__translations',
        #         queryset=PostTranslation.objects.filter(language=language),
        #         to_attr='filtered_translations'
        #     ),
        #     Prefetch(
        #         'reference_laws',
        #         queryset=Law.objects.select_related(
        #             'group',
        #             'language',
        #         )
        #     )
        # )

        if user_can_edit(request, post):
            faq_editable = True

    else:
        post = None

        faqs = faq_queryset(
            language=language,
            require_post=False,
        )

        if user_profile and user_profile.admin:
            faq_editable = True


    if query:
        faqs = faqs.filter(
            Q(question__icontains=query)|Q(answer__icontains=query)
            )

    # Determine other available languages for this context
    if slug:
        available_languages_qs = FAQ.objects.filter(post=post).exclude(language=language)
    else:
        available_languages_qs = FAQ.objects.filter(
            Q(post=None) | Q(post__official=True)
        ).exclude(language=language)

    available_languages = Language.objects.filter(
            faq__in=available_languages_qs
        ).exclude(id=language.id).distinct()

    unavailable_languages = Language.objects.exclude(
        faq__in=available_languages_qs
    ).exclude(id=language.id).distinct()

    can_edit = user_can_edit(request, post)

    context = {
        "faqs": faqs,
        "post": post,
        'faq_editable': faq_editable,
        'language_code': language_code,
        'selected_language': language,
        'available_languages': available_languages,
        'unavailable_languages': unavailable_languages,
        'edit_authorized': can_edit,
        }

    if request.htmx:
        return render(request, "the_keep/faq/partials/faq_list.html", context)
    return render(request, "the_keep/faq/website_faq.html", context)


def faq_home(request, language_code=None, expansion_slug=None):
    query = request.GET.get("q", "")
    filter_type = request.GET.get('type', 'all')

    if not language_code:
        language_code = get_language()
    language = get_object_or_404(Language, code=language_code)
    faqs = faq_queryset(
        language=language,
        require_post=True,
    )

    # faqs = FAQ.objects.filter(
    #     post__isnull=False,
    #     language=language
    # ).select_related(
    #     'post',
    #     'post__expansion',
    # ).prefetch_related(
    #     Prefetch(
    #         'post__translations',
    #         queryset=PostTranslation.objects.filter(language=language),
    #         to_attr='filtered_translations'
    #     ),
    #     Prefetch(
    #         'reference_laws',
    #         queryset=Law.objects.select_related(
    #             'group',
    #             'language'
    #         )
    #     )
    # )

    faq_title = "Root FAQ"
    faq_description = "Frequently asked questions for Root and its Fan Factions."
    expansion = None
    if expansion_slug:
        expansion = Expansion.objects.filter(slug=expansion_slug).first()
        if expansion:
            faqs = faqs.filter(post__expansion=expansion)
            faq_title = f'{expansion.title} FAQ'
            faq_description = f"Frequently asked questions for Root: {expansion.title}."

    if filter_type == 'official':
        faqs = faqs.filter(post__official=True)
    elif filter_type == 'fan':
        faqs = faqs.filter(post__official=False)

    if query:
        faqs = faqs.filter(Q(question__icontains=query)|Q(answer__icontains=query)|Q(post__title__icontains=query))

    # Determine other available languages for this context
    faq_language_ids = FAQ.objects.filter(
        post__isnull=False
    ).values_list('language_id', flat=True).distinct()

    if expansion:
        faq_language_ids = FAQ.objects.filter(
            post__expansion=expansion
        ).values_list('language_id', flat=True).distinct()

    available_languages = Language.objects.filter(
        id__in=faq_language_ids
    ).exclude(id=language.id)

    unavailable_languages = Language.objects.exclude(
        id__in=faq_language_ids
    ).exclude(id=language.id)



    # Check if the FAQ can be edited    
    can_edit = user_can_edit(request, expansion)

    context = {
        "faqs": faqs,
        'language_code': language_code,
        'selected_language': language,
        'available_languages': available_languages,
        'unavailable_languages': unavailable_languages,
        'faq_title': faq_title,
        'faq_description': faq_description,
        'expansion_slug': expansion_slug,
        'expansion': expansion,
        'faq_editable': can_edit,
        }

    if request.htmx:
        return render(request, "the_keep/faq/partials/global_faq_list.html", context)
    return render(request, "the_keep/faq/global_faq.html", context)

@editor_required_class_based_view
class FAQCreateView(LoginRequiredMixin, UserPassesTestMixin, CreateView):
    model = FAQ
    form_class = FAQForm
    template_name = 'the_keep/faq/faq_form.html'

    def get_post(self):
        if not hasattr(self, '_post'):
            slug = self.kwargs.get('slug')
            if slug:
                self._post = get_object_or_404(Post, slug=slug)
            else:
                self._post = None
        return self._post

    def get_form(self, form_class=None):
        form = super().get_form(form_class)

        post = self.get_post()
        language_code = self.kwargs.get('language_code')
        language = Language.objects.filter(code=language_code).first() if language_code else None
        laws_qs = Law.objects.filter(language=language)
        if post:
            laws_qs = laws_qs.filter(
                Q(group__post__designer=post.designer) |
                Q(group__post=None) |
                Q(group__post__official=True)
            ).distinct()        

        form.fields['reference_laws'].queryset = laws_qs.distinct()

        if post:
            cards_qs = Card.objects.filter(
                group__post=post,
                group__language=language,
                name__isnull=False,
            ).exclude(name='').select_related('group')
            form.fields['reference_cards'].queryset = cards_qs

            # Add custom widget attributes with card image URLs
            choices = []
            for card in cards_qs:
                choices.append((card.id, card.name, card.front_image.url if card.front_image else ''))
            form.fields['reference_cards'].widget.choices = [
                (card_id, name) for card_id, name, _ in choices
            ]
            # Store image URLs as widget attribute for template access
            form.fields['reference_cards'].widget.card_images = {
                card_id: image_url for card_id, _, image_url in choices
            }
        else:
            form.fields.pop('reference_cards', None)

        return form


    def test_func(self):
        post = self.get_post()
        if post:
            return user_can_edit(self.request, post)
        return self.request.user.is_staff

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['post'] = self.get_post()
        context['language_code'] = self.kwargs.get('language_code')
        return context

    def form_valid(self, form):
        post = self.get_post()
        language_code = self.kwargs.get('language_code')

        if post:
            form.instance.post = post

        if language_code:
            language = Language.objects.filter(code=language_code).first()
            if language:
                form.instance.language = language

        return super().form_valid(form)

    def get_success_url(self):
        answer_preview = self.object.answer
        language_code = self.kwargs.get('language_code')
        if answer_preview and len(answer_preview) > 100:
            answer_preview = answer_preview[:100] + "..."

        fields = [
            {'name': 'Posted by:', 'value': self.request.user.profile.name},
            {'name': 'Question:', 'value': self.object.question},
            {'name': 'Answer:', 'value': answer_preview or ""}
        ]

        post = self.get_post()
        if post:
            send_rich_discord_message_task.delay(f'FAQ Created for {post.title}', category='FAQ Law', title='New FAQ', fields=fields)
            return reverse('faq-view', kwargs={'slug': post.slug, 'language_code': language_code})
        return reverse('lang-faq', kwargs={'language_code': language_code})

@editor_required_class_based_view
class FAQUpdateView(LoginRequiredMixin, UserPassesTestMixin, UpdateView):
    model = FAQ
    form_class = FAQForm
    template_name = 'the_keep/faq/faq_form.html'  # You can reuse the same form template

    def test_func(self):
        faq = self.get_object()
        post = faq.post

        # Allow if the user can edit the post (admin, designer, co-designer w/ edit, moderator)
        if post:
            return user_can_edit(self.request, post)
        # Or allow if user is staff (for FAQs without post)
        return self.request.user.is_staff
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        faq = self.get_object()
        context['post'] = faq.post
        context['language_code'] = faq.language.code
        return context


    def get_success_url(self):
        faq = self.get_object()
        language_code = faq.language.code
        if faq.post:
            return reverse('faq-view', kwargs={'slug': faq.post.slug, 'language_code': language_code})
        return reverse('lang-faq', kwargs={'language_code': language_code})

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        faq = self.get_object()
        post = faq.post
        language = faq.language

        laws_qs = Law.objects.filter(language=language)
        if post:
            laws_qs = laws_qs.filter(
                Q(group__post__designer=post.designer) |
                Q(group__post=None) |
                Q(group__post__official=True)
            ).distinct()        

        form.fields['reference_laws'].queryset = laws_qs.distinct()

        if post:
            cards_qs = Card.objects.filter(
                group__post=post,
                group__language=language,
                name__isnull=False,
            ).exclude(name='').select_related('group')
            form.fields['reference_cards'].queryset = cards_qs

            # Add custom widget attributes with card image URLs
            choices = []
            for card in cards_qs:
                choices.append((card.id, card.name, card.front_image.url if card.front_image else ''))
            form.fields['reference_cards'].widget.choices = [
                (card_id, name) for card_id, name, _ in choices
            ]
            # Store image URLs as widget attribute for template access
            form.fields['reference_cards'].widget.card_images = {
                card_id: image_url for card_id, _, image_url in choices
            }
        else:
            form.fields.pop('reference_cards', None)

        return form


@editor_required_class_based_view
class FAQDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = FAQ
    template_name = 'the_keep/faq/faq_confirm_delete.html'  # Create a simple confirmation template

    def test_func(self):
        faq = self.get_object()
        post = faq.post

        if post:
            return user_can_edit(self.request, post)
        return self.request.user.is_staff

    def get_success_url(self):
        faq = self.get_object()
        if faq.post:
            return reverse('faq-view', kwargs={'slug': faq.post.slug, 'language_code': faq.language.code})
        return reverse('lang-faq', kwargs={'language_code': faq.language.code})


# TTS Json views

# def download_tts_board(request, slug):
#     post = get_object_or_404(
#         Post.objects.prefetch_related("snap_points"),
#         slug=slug,
#     )

#     board = TTSBoard(post, request=request)
#     data = board.to_dict()

#     response = HttpResponse(
#         json.dumps(data, indent=2),
#         content_type="application/json",
#     )

#     filename = f"{post.slug if hasattr(post, 'slug') else post.id}_board.json"
#     response["Content-Disposition"] = f'attachment; filename="{filename}"'

#     return response

# def download_tts_file(request, slug):
#     post = get_object_or_404(
#         Post.objects.prefetch_related("snap_points"),
#         slug=slug,
#     )

#     # Generate faction board object
#     if post.component == "Faction" or post.component == "Clockwork":
#         board = TTSBoard(post, request=request)
#         board_object = board.to_dict()
#     else:
#         board_object = {}

#     # Wrap it into a full save file
#     save_file = wrap_tts_save([board_object], save_name=post.title or "Custom Board")

#     response = HttpResponse(
#         json.dumps(save_file, indent=2),
#         content_type="application/json",
#     )
#     filename = f"{post.slug if hasattr(post, 'slug') else post.id}.json"
#     response["Content-Disposition"] = f'attachment; filename="{filename}"'

#     return response
@admin_required
def download_tts_file(request, slug):
    post = get_object_or_404(
        Post.objects.prefetch_related("snap_points"),
        slug=slug,
    )

    all_objects = build_tts_objects(post, request=request)

    # Add a note if there are no objects
    note = ""
    if not all_objects:
        note = "No objects available for this save."

    # Wrap it into a full save file
    save_file = wrap_tts_save(all_objects, save_name=post.title or "Custom Save")
    if note:
        save_file["Note"] = note

    response = HttpResponse(
        json.dumps(save_file, indent=2),
        content_type="application/json",
    )
    filename = f"{post.slug if hasattr(post, 'slug') else post.id}.json"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'

    return response


def post_cards_router(request, post_slug, language_code):
    post = get_object_or_404(Post, slug=post_slug)
    language = get_object_or_404(Language, code=language_code)
    deckgroups = list(
        DeckGroup.objects.filter(post=post, language=language)[:2]
    )
    if post.has_only_one_card() and len(deckgroups) == 1:
        deckgroup = deckgroups[0]
        return redirect("deckgroup-detail", post_slug=post_slug, language_code=language_code, deckgroup_slug=deckgroup.slug)
    else:
        return redirect("select-deckgroups", post_slug=post_slug, language_code=language_code)


def select_deckgroups(request, post_slug, language_code):
    post = get_object_or_404(Post, slug=post_slug)
    language = get_object_or_404(Language, code=language_code)
    can_edit = user_can_edit(request, post)
    # Annotate card pieces with existing deckgroup for this language
    card_pieces = Piece.objects.filter(
        parent=post, 
        type="C"
    ).prefetch_related(
        Prefetch(
            'decks',  # This is the related_name from DeckGroup.piece
            queryset=DeckGroup.objects.filter(language=language),
            to_attr='existing_deck_list'
        )
    )

    # Convert list to single object for easier template access
    for piece in card_pieces:
        piece.existing_deck = piece.existing_deck_list[0] if piece.existing_deck_list else None
    

    # Get other languages: post's language + translation languages, excluding current
    post_languages = [post.language.id]
    translation_languages = list(post.translations.values_list('language_id', flat=True))
    all_language_ids = set(post_languages + translation_languages)
    
    other_languages = Language.objects.filter(
        id__in=all_language_ids
    ).exclude(
        code=language_code
    )
    title = f"{post} Cards"
    return render(request, "the_keep/deckgroup/list.html", {
        "card_pieces": card_pieces,
        "post": post,
        "selected_language": language,
        "language_code": language_code,
        "other_languages": other_languages,
        "language_code": language_code,
        "can_edit": can_edit,
        "title": title,
    })

def view_deckgroup(request, post_slug, language_code, deckgroup_slug):
    post = get_object_or_404(Post, slug=post_slug)
    language = get_object_or_404(Language, code=language_code)
    has_only_one_card = post.has_only_one_card()
    deckgroup = get_object_or_404(
        DeckGroup,
        slug=deckgroup_slug,
        post=post,
        language=language
    )

    can_edit = user_can_edit(request, post)
    title = deckgroup.name
    highlight_card_id = request.GET.get('highlight_card')
    highlighted_card = None
    absolute_uri = None
    meta_title = f'{deckgroup.name} - {deckgroup.post.title}'
    meta_description = f'{deckgroup.card_count} {deckgroup.name} for {deckgroup.post.title}'
    meta_image_url = deckgroup.back_image.url
    if highlight_card_id:
        highlighted_card = Card.objects.filter(group=deckgroup, id=highlight_card_id).first()
        if highlighted_card:
            # print('highlight')
            absolute_uri = build_absolute_uri(request, highlighted_card.get_absolute_url())
            meta_image_url = highlighted_card.front_image.url
            if highlighted_card.name:
                meta_title = f'{highlighted_card.name} - {deckgroup.name}'
            if highlighted_card.text:
                meta_description = highlighted_card.text

    if not absolute_uri:
        absolute_uri = build_absolute_uri(request, deckgroup.get_absolute_url())

    # Editing happens on this page (Edit Deck, Add Card, each card's Edit and
    # Delete), for users who may edit the post and are editors (the endpoints'
    # editor_required).
    can_edit_deck = can_edit and request.user.profile.editor
    context = {
        "deckgroup": deckgroup,
        "post": post,
        "cards": deckgroup.cards.all().order_by("order").prefetch_related(
            Prefetch('faqs', queryset=FAQ.objects.filter(language=language))
        ),
        'can_edit': can_edit,
        'can_edit_deck': can_edit_deck,
        'card_tags': CardTag.choices,
        'allow_reorganization': deckgroup.allow_reorganization,
        'language_code': language_code,
        "title": title,
        "has_only_one_card": has_only_one_card,
        "highlight_card_id": highlight_card_id,

        "absolute_uri": absolute_uri,
        "meta_title": meta_title,
        "meta_description": meta_description,
        "meta_image_url": meta_image_url,
        }
    return render(request, "the_keep/deckgroup/detail.html", context)


@editor_required
def add_deckgroup(request, post_slug, language_code, piece_id):
    post = get_object_or_404(Post, slug=post_slug)

    can_edit = user_can_edit(request, post)
    if not can_edit:
        messages.error(request, f'You are not authorized to edit { post.title }.')
        raise PermissionDenied() 
    language = get_object_or_404(Language, code=language_code)
    piece = get_object_or_404(Piece, id=piece_id, parent=post)
    title = piece.name
    # DeckGroup must be unique for each post, piece and language combo
    existing = DeckGroup.objects.filter(
            post=post,
            piece=piece,
            language=language,
        ).first()
    if existing:
        return redirect(existing.get_absolute_url())

    deckgroup = DeckGroup(
        post=post, 
        piece=piece, 
        language=language)

    suggested_name = piece.name


    if request.method == "POST":
        form = DeckGroupForm(
            request.POST, 
            request.FILES, 
            instance=deckgroup,
            )
        if form.is_valid():        
            deckgroup.save()
            return redirect(deckgroup.get_absolute_url())
    else:
        form = DeckGroupForm(
            instance=deckgroup,
            initial={'name': suggested_name}
        )
    
    return render(request, "the_keep/deckgroup/create.html", {
        "deckgroup": deckgroup,
        "form": form,
        "post": post,
        "piece": piece,
        "language_code": language_code,
        "title": title,
    })


def edit_deckgroup(request, post_slug, language_code, deckgroup_slug):
    """POST: save the deck's name and back image (the Edit Deck modal on its
    page), then go back to the page. The deck is edited on its own page, so a GET
    (an old /edit/ link) just goes there."""
    post = get_object_or_404(Post, slug=post_slug)
    language = get_object_or_404(Language, code=language_code)
    deckgroup = get_object_or_404(DeckGroup, slug=deckgroup_slug, post=post, language=language)
    if request.method != "POST":
        return redirect(deckgroup.get_absolute_url())

    profile = getattr(request.user, 'profile', None) if request.user.is_authenticated else None
    if not (profile and profile.editor and user_can_edit(request, post)):
        messages.error(request, f'You are not authorized to edit { post.title }.')
        raise PermissionDenied()

    form = DeckGroupForm(request.POST, request.FILES, instance=deckgroup)
    if form.is_valid():
        form.save()
        messages.success(request, _("Deck saved."))
    else:
        errors = "; ".join(e for errs in form.errors.values() for e in errs)
        messages.error(request, _("The deck wasn't saved: %(errors)s") % {'errors': errors})
        deckgroup.refresh_from_db()
    return redirect(deckgroup.get_absolute_url())


@editor_required
def add_card(request, deckgroup_id):
    deckgroup = get_object_or_404(DeckGroup, id=deckgroup_id)
    can_edit = user_can_edit(request, deckgroup.post)
    if not can_edit:
        return HttpResponseForbidden("You do not have permission to add cards.")

    if request.method == "POST":
        form = CardForm(request.POST, request.FILES)
        if form.is_valid():
            card = form.save(commit=False)
            card.group = deckgroup
            card.tags = json.loads(request.POST.get("tags", "[]"))
            card.save()
            return render(request, "the_keep/deckgroup/partials/card_row.html", {
                "card": card,
                "can_edit": True,
            })
        else:
            return HttpResponse(f"Invalid form data: {form.errors}", status=400)
    return HttpResponse("Method not allowed", status=405)


@editor_required
@require_http_methods(["DELETE"])
def delete_card(request, card_id):
    card = get_object_or_404(Card, id=card_id)
    can_edit = user_can_edit(request, card.group.post)
    if not can_edit:
        return HttpResponseForbidden("You do not have permission to delete cards.")
    card.delete()
    return HttpResponse(status=204)


@editor_required
def edit_card(request, card_id):
    card = get_object_or_404(Card, id=card_id)
    can_edit = user_can_edit(request, card.group.post)
    if not can_edit:
        return HttpResponseForbidden("You do not have permission to edit cards.")
    if request.method == "POST":
        form = CardForm(request.POST, request.FILES, instance=card)
        if form.is_valid():
            card = form.save(commit=False)
            card.tags = json.loads(request.POST.get("tags", "[]"))
            if 'front_image' in request.FILES:
                # An uploaded front replaces the Card Builder's: its next save re-renders.
                card.design_fingerprint = ''
            card.save()
            # The row lists the card's FAQs in its deck's language, as the page does.
            prefetch_related_objects([card], Prefetch(
                'faqs', queryset=FAQ.objects.filter(language=card.group.language)))
            return render(request, "the_keep/deckgroup/partials/card_row.html", {
                "card": card,
                "can_edit": True,
            })
        else:
            return HttpResponse(f"Invalid form data: {form.errors}", status=400)
    return HttpResponse("Method not allowed", status=405)

@csrf_exempt
@editor_required
def reorder_cards(request, deckgroup_id):
    if request.method == "POST":
        deckgroup = get_object_or_404(DeckGroup, id=deckgroup_id)
        can_edit = user_can_edit(request, deckgroup.post)
        if not can_edit:
            return HttpResponseForbidden("You do not have permission to reorder cards.")
        data = json.loads(request.body)
        for index, card_id in enumerate(data.get("order", [])):
            Card.objects.filter(id=card_id, group=deckgroup).update(order=index)
        return HttpResponse(status=204)
