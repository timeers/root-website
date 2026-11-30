"""Card Builder pages for Forge deck cards (forge/card/<pk>/build/...): a beta
for testers, built on the same page, script and render code as the Keep's
builder (the_keep/card_builder_views.py, the_keep/services/card_builder*.py).
A built card's design and source images go to the Keep when the deck syncs."""
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from the_gatehouse.views import forge_onboard_required, tester_onboard_required, tester_required
from the_keep.services import card_builder_http
from the_keep.services.card_builder import builder_config, ready_format

from .models import ForgedCard, ForgedDeckGroup
from .render_guard import RenderBusy, render_slot
from .views import _forbid_if_not_editor


def _card(pk):
    return get_object_or_404(ForgedCard.objects.select_related('group__piece__faction'), pk=pk)


@tester_onboard_required
@forge_onboard_required
def card_builder(request, pk):
    """GET the builder; POST JSON saves the design and renders the front."""
    card = _card(pk)
    group = card.group
    faction = group.piece.faction
    if (resp := _forbid_if_not_editor(request, faction)):
        return resp
    if request.method == 'POST':
        return card_builder_http.save_design(request, card)
    deck_url = reverse('forge-deckgroup-detail', args=[group.pk])
    if not card_builder_http.stored_format(card):
        # A card is given its format before the builder opens (the deck page's
        # chooser); reached directly, the page asks for one.
        return render(request, 'the_forge/card_builder.html', {
            'card': card, 'group': group, 'faction': faction, 'deck_url': deck_url,
            'choose_url': reverse('forge-card-builder-start', args=[card.pk])})

    config = builder_config(card, back_url=deck_url, theme_color=faction.color,
                            show_intros=not request.user.profile.card_builder_onboard, urls={
        'save_url': reverse('forge-card-builder', args=[card.pk]),
        'upload_url': reverse('forge-card-builder-image', args=[card.pk]),
        'remove_url': reverse('forge-card-builder-image-remove', args=[card.pk]),
        'done_url': card.get_absolute_url(),   # where Save goes
    })
    return render(request, 'the_forge/card_builder.html', {
        'card': card, 'group': group, 'faction': faction, 'deck_url': deck_url, 'config': config})


@tester_required
@require_POST
def card_builder_image(request, pk):
    card = _card(pk)
    if (resp := _forbid_if_not_editor(request, card.group.piece.faction)):
        return resp
    return card_builder_http.upload_image(request, card)


@tester_required
@require_POST
def card_builder_image_remove(request, pk):
    card = _card(pk)
    if (resp := _forbid_if_not_editor(request, card.group.piece.faction)):
        return resp
    return card_builder_http.remove_image(request, card)


@tester_onboard_required
@forge_onboard_required
@require_POST
def card_builder_new(request, group_pk):
    """Add a card to the deck in the chosen format (POST `format`) and open it
    in the builder."""
    group = get_object_or_404(ForgedDeckGroup.objects.select_related('piece__faction'), pk=group_pk)
    if (resp := _forbid_if_not_editor(request, group.piece.faction)):
        return resp
    fmt = ready_format(request.POST.get('format'))
    if not fmt:
        messages.error(request, "Choose what kind of card to make.")
        return redirect('forge-deckgroup-detail', group.pk)
    try:
        with render_slot():
            card = card_builder_http.create_card(ForgedCard, group, fmt)
    except RenderBusy:
        messages.error(request, "The card renderer is busy: try again in a moment.")
        return redirect('forge-deckgroup-detail', group.pk)
    return redirect(reverse('forge-card-builder', args=[card.pk]) + '?new=1')   # titled "New Card" until named


@tester_onboard_required
@forge_onboard_required
@require_POST
def card_builder_start(request, pk):
    """Give an existing card without a format (a hand-uploaded one) the chosen
    format (POST `format`) and open it in the builder. Its uploaded front stays
    until the first save; a card that has a format keeps it."""
    card = _card(pk)
    if (resp := _forbid_if_not_editor(request, card.group.piece.faction)):
        return resp
    fmt = ready_format(request.POST.get('format'))
    if not fmt:
        messages.error(request, "Choose what kind of card to make.")
        return redirect('forge-deckgroup-detail', card.group.pk)
    card_builder_http.start_card(card, fmt)
    return redirect('forge-card-builder', card.pk)
