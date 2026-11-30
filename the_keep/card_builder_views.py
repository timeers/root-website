"""Card Builder pages for Keep deck cards (cards/<id>/build/...): a beta for
testers. Lay out a card's front from a title, background and art; saving renders
the front image. The work is shared with the Forge's builder
(the_forge/card_views.py) through services/card_builder*.py.

A deck synced from the Forge is built there: its cards are overwritten on every
sync, so here the builder only points to the Forge."""
from django.contrib import messages
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from the_gatehouse.views import editor_required, tester_onboard_required, tester_required

from .models import Card, DeckGroup
from .services import card_builder_http
from .services.card_builder import builder_config, ready_format
from .utils import user_can_edit

FORGE_SYNCED = "This deck is built in the Forge: change its cards there and sync."


def _forge_synced(group):
    return bool(group.source_fingerprint)


def _deck_url(group):
    return group.get_absolute_url()   # the deck's page, where its cards are edited


def _editable_card(request, card_id):
    """(card, None), or (None, a JSON 403) when this user can't build it here."""
    card = get_object_or_404(Card.objects.select_related('group__post', 'group__language'), pk=card_id)
    if not user_can_edit(request, card.group.post):
        return None, JsonResponse({'ok': False, 'errors': ["You can't edit this deck."]}, status=403)
    if _forge_synced(card.group):
        return None, JsonResponse({'ok': False, 'errors': [FORGE_SYNCED]}, status=403)
    return card, None


@tester_onboard_required
@editor_required
def card_builder(request, card_id):
    """GET the builder; POST JSON saves the design and renders the front."""
    card = get_object_or_404(Card.objects.select_related('group__post', 'group__language'), pk=card_id)
    group = card.group
    if not user_can_edit(request, group.post):
        if request.method == 'POST':
            return JsonResponse({'saved': False, 'errors': ["You can't edit this deck."]}, status=403)
        return HttpResponseForbidden("You do not have permission to edit this deck.")
    if _forge_synced(group):
        if request.method == 'POST':
            return JsonResponse({'saved': False, 'errors': [FORGE_SYNCED]}, status=403)
        return render(request, 'the_keep/card_builder.html', {
            'card': card, 'group': group, 'deck_url': _deck_url(group), 'forge_synced': FORGE_SYNCED})
    if request.method == 'POST':
        return card_builder_http.save_design(request, card)
    if not card_builder_http.stored_format(card):
        # A card is given its format before the builder opens (the deck page's
        # chooser); reached directly, the page asks for one.
        return render(request, 'the_keep/card_builder.html', {
            'card': card, 'group': group, 'deck_url': _deck_url(group),
            'choose_url': reverse('card-builder-start', args=[card.pk])})

    config = builder_config(card, back_url=_deck_url(group), theme_color=group.post.color,
                            show_intros=not request.user.profile.card_builder_onboard, urls={
        'save_url': reverse('card-builder', args=[card.pk]),
        'upload_url': reverse('card-builder-image', args=[card.pk]),
        'remove_url': reverse('card-builder-image-remove', args=[card.pk]),
        'done_url': card.get_absolute_url(),   # where Save goes
    })
    return render(request, 'the_keep/card_builder.html', {
        'card': card, 'group': group, 'deck_url': _deck_url(group), 'config': config})


@tester_required
@editor_required
@require_POST
def card_builder_image(request, card_id):
    card, denied = _editable_card(request, card_id)
    return denied or card_builder_http.upload_image(request, card)


@tester_required
@editor_required
@require_POST
def card_builder_image_remove(request, card_id):
    card, denied = _editable_card(request, card_id)
    return denied or card_builder_http.remove_image(request, card)


@tester_onboard_required
@editor_required
@require_POST
def card_builder_new(request, deckgroup_id):
    """Add a card to the deck in the chosen format (POST `format`) and open it
    in the builder."""
    from the_forge.render_guard import RenderBusy, render_slot

    group = get_object_or_404(DeckGroup.objects.select_related('post', 'language'), pk=deckgroup_id)
    if not user_can_edit(request, group.post):
        return HttpResponseForbidden("You do not have permission to add cards.")
    if _forge_synced(group):
        messages.error(request, FORGE_SYNCED)
        return redirect(_deck_url(group))
    fmt = ready_format(request.POST.get('format'))
    if not fmt:
        messages.error(request, "Choose what kind of card to make.")
        return redirect(_deck_url(group))
    try:
        with render_slot():
            card = card_builder_http.create_card(Card, group, fmt)
    except RenderBusy:
        messages.error(request, "The card renderer is busy: try again in a moment.")
        return redirect(_deck_url(group))
    return redirect(reverse('card-builder', args=[card.pk]) + '?new=1')   # titled "New Card" until named


@tester_onboard_required
@editor_required
@require_POST
def card_builder_start(request, card_id):
    """Give an existing card without a format (a hand-uploaded one) the chosen
    format (POST `format`) and open it in the builder. Its uploaded front stays
    until the first save; a card that has a format keeps it."""
    card = get_object_or_404(Card.objects.select_related('group__post', 'group__language'), pk=card_id)
    group = card.group
    if not user_can_edit(request, group.post):
        return HttpResponseForbidden("You do not have permission to edit this deck.")
    if _forge_synced(group):
        messages.error(request, FORGE_SYNCED)
        return redirect(_deck_url(group))
    fmt = ready_format(request.POST.get('format'))
    if not fmt:
        messages.error(request, "Choose what kind of card to make.")
        return redirect(_deck_url(group))
    card_builder_http.start_card(card, fmt)
    return redirect('card-builder', card.pk)
