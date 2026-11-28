"""Card Builder request handling shared by the Keep's views
(the_keep/card_builder_views.py) and the Forge's (the_forge/card_views.py).

Each app's view checks its own permissions and passes the card in; these
functions do the rest and answer in JSON for card_builder.js.

Image slots (the background, each image element) change on the server at once:
an upload replaces the slot's image in the card's stored design and deletes the
one it replaces, and Remove empties it. So a card only ever stores the images its
design shows, and a reload shows what's in each slot."""
import json

from django.db import transaction
from django.http import JsonResponse

from . import card_deck
from .card_builder import (MAX_BODY_BYTES, MAX_DESIGN_IMAGES, clean_design, default_design, image_payload,
                           migrate_design, new_image_key, prepare_upload, referenced_keys, refresh_card_image,
                           card_name, card_tags)

NEW_CARD_TITLE = "New Card"
BUSY_MESSAGE = "The card renderer is busy. Your design is saved: press Save again in a moment."


def _images(card):
    return {image.key: image for image in card.design_images.all()}


def _prune(card, design, images):
    """Delete the stored images `design` doesn't use; return the ones it does."""
    used = referenced_keys(design)
    for key in [k for k in images if k not in used]:
        images.pop(key).delete()   # post_delete removes the file
    return images


def _store(card, design, images):
    """Keep `design` as the card's, drop unused images and redraw the front. A busy
    renderer keeps the design; the front catches up on the next save."""
    from the_forge.render_guard import RenderBusy, render_slot
    card.design = design
    images = _prune(card, design, images)
    try:
        with render_slot():
            refresh_card_image(card, images)
        return True
    except RenderBusy:
        type(card).objects.filter(pk=card.pk).update(design=design)
        return False


def _stored_design(card, images):
    """The card's saved design (its default if it has none yet), cleaned."""
    design, _ = clean_design(migrate_design(card.design) or default_design(title=card.name or ''), images)
    return design or default_design(title=card.name or '')


def _reward_index(design, slot):
    """The reward a Deck slot ('reward-1', 'reward-2') is, or None."""
    if design.get('format') == 'deck' and slot in card_deck.REWARD_SLOTS:
        return card_deck.REWARD_SLOTS.index(slot)
    return None


def _slot_key(design, slot):
    """(found, key) for a slot: 'background', an image element's id, or a Deck
    card's custom-image reward."""
    if slot == 'background':
        return True, design['background'].get('image')
    index = _reward_index(design, slot)
    if index is not None:
        rewards = design['deck']['craft']['rewards']
        reward = rewards[index] if index < len(rewards) else {}
        return True, reward.get('image') if reward.get('kind') == 'image' else None
    for el in design['elements']:
        if el['type'] == 'image' and el['id'] == slot:
            return True, el.get('image')
    return False, None


def _set_slot(design, slot, key):
    if slot == 'background':
        design['background']['image'] = key
        design['background']['offset'] = 0.5   # a new image starts centred
        return
    index = _reward_index(design, slot)
    if index is not None:
        rewards = design['deck']['craft']['rewards']
        while len(rewards) <= index:
            rewards.append({'kind': 'image', 'image': None})
        rewards[index] = {'kind': 'image', 'image': key}
        return
    for el in design['elements']:
        if el['type'] == 'image' and el['id'] == slot:
            el['image'] = key


def _front_url(card):
    return f'{card.front_image.url}?v={card.design_fingerprint[:8]}' if card.front_image else None


def save_design(request, card):
    """POST {design}: clean the design, sync the card's name to its title, render
    the front and drop source images the design no longer uses."""
    from the_forge.render_guard import RenderBusy, render_slot

    if len(request.body) > MAX_BODY_BYTES:
        return JsonResponse({'saved': False, 'errors': ["The design is too large to save."]}, status=413)
    try:
        payload = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'saved': False, 'errors': ["The save request was malformed."]}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({'saved': False, 'errors': ["The save request was malformed."]}, status=400)

    images = _images(card)
    design, errors = clean_design(payload.get('design'), images)
    if errors:
        return JsonResponse({'saved': False, 'errors': errors}, status=400)

    card.design = design
    name = card_name(design)
    if name:
        card.name = name
    tags = card_tags(design)
    if tags is not None:
        card.tags = tags
    try:
        with render_slot():
            refresh_card_image(card, images)
    except RenderBusy:
        # Keep the work; the front stays as it was (and its fingerprint with it).
        type(card).objects.filter(pk=card.pk).update(design=design, name=card.name, tags=card.tags)
        return JsonResponse({'saved': True, 'rendered': False, 'message': BUSY_MESSAGE}, status=503)

    _prune(card, design, images)

    return JsonResponse({'saved': True, 'rendered': True, 'name': card.name or '',
                         'front_url': _front_url(card), 'message': "Saved."})


def upload_image(request, card):
    """POST multipart `image` and `slot`: put the image in that slot of the card's
    stored design, replacing (and deleting) the one there."""
    upload = request.FILES.get('image')
    if not upload:
        return JsonResponse({'ok': False, 'error': "Choose an image to upload."}, status=400)
    images = _images(card)
    design = _stored_design(card, images)
    slot = request.POST.get('slot', '')
    found, current = _slot_key(design, slot)
    if not found:
        return JsonResponse({'ok': False, 'error': "There's nowhere on this card for that image."}, status=400)
    if len(referenced_keys(design) - {current}) >= MAX_DESIGN_IMAGES:
        return JsonResponse({'ok': False, 'error': f"A card can hold {MAX_DESIGN_IMAGES} images."}, status=400)
    try:
        content, width, height, sha = prepare_upload(upload)
    except ValueError as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)
    image = card.design_images.model(card=card, key=new_image_key(images), width=width, height=height, sha=sha)
    image.image.save(content.name, content, save=False)
    image.save()
    images[image.key] = image
    _set_slot(design, slot, image.key)
    _store(card, design, images)
    return JsonResponse({'ok': True, 'slot': slot, 'image': image_payload(image), 'front_url': _front_url(card)})


def remove_image(request, card):
    """POST `slot`: empty that slot of the card's stored design, deleting its image."""
    images = _images(card)
    design = _stored_design(card, images)
    slot = request.POST.get('slot', '')
    found, _ = _slot_key(design, slot)
    if not found:
        return JsonResponse({'ok': False, 'error': "There's no such image on this card."}, status=400)
    _set_slot(design, slot, None)
    _store(card, design, images)
    return JsonResponse({'ok': True, 'slot': slot, 'front_url': _front_url(card)})


def create_card(card_model, group):
    """A new card in `group` with the default design, its front rendered so the
    card is never saved without one. Run inside render_slot(); RenderBusy creates
    nothing."""
    card = card_model(group=group, name=NEW_CARD_TITLE, design=default_design(title=NEW_CARD_TITLE))
    with transaction.atomic():
        refresh_card_image(card, {})
    return card
