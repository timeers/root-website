"""Card Builder request handling shared by the Keep's views
(the_keep/card_builder_views.py) and the Forge's (the_forge/card_views.py).

Each app's view checks its own permissions and passes the card in; these
functions do the rest and answer in JSON for card_builder.js.

Every change goes through one commit (_commit): the design is cleaned, the
card's name and tags follow it, the front is rendered and source images the
design no longer uses are deleted. Saving commits the page's design; so do image
uploads and removals, which send the page's current design along with the image
(card_builder.js queues them, so each is built from the latest state). An upload
is therefore "save, with this image in this slot", and the server never mixes
the page's edits with an older stored design.

Slots: 'background', a Custom card's image elements (by id), 'suit' (a Deck
card's custom suit image) and 'reward' (adds an image reward to a Deck card)."""
import json
from functools import wraps

from django.db import transaction
from django.http import JsonResponse

from . import card_deck
from .card_builder import (MAX_BODY_BYTES, MAX_DESIGN_IMAGES, card_icons, card_name, card_tags, clean_design,
                           default_design, image_payload, migrate_design, new_image_key, prepare_upload,
                           referenced_keys, refresh_card_image)

FORMAT_LOCKED = "This card's format can't change: start a new card for another format."
BUSY_MESSAGE = "The card renderer is busy. Your design is saved: press Save again in a moment."


def _images(card):
    return {image.key: image for image in card.design_images.all()}


def _prune(design, images):
    """Delete the stored images `design` doesn't use; return the ones it does."""
    used = referenced_keys(design)
    for key in [k for k in images if k not in used]:
        images.pop(key).delete()   # post_delete removes the file
    return images


def _commit(card, design, images):
    """Make `design` the card's: name and tags follow it, the front is redrawn and
    unused images go. Returns False when the renderer was busy (the design, name
    and tags are kept; the front catches up on the next commit)."""
    from the_forge.render_guard import RenderBusy, render_slot
    card.design = design
    name = card_name(design)
    if name:
        card.name = name
    tags = card_tags(design)
    if tags is not None:
        card.tags = tags
    images = _prune(design, images)
    try:
        with render_slot():
            refresh_card_image(card, images)
        return True
    except RenderBusy:
        type(card).objects.filter(pk=card.pk).update(design=design, name=card.name, tags=card.tags)
        return False


def _stored_design(card, images):
    """The card's saved design (its default if it has none yet), cleaned."""
    design, _ = clean_design(migrate_design(card.design) or default_design(title=card.name or ''), images)
    return design or default_design(title=card.name or '')


def stored_format(card):
    """The format the card was built in, or None (a hand-uploaded card)."""
    return (card.design or {}).get('format') if isinstance(card.design, dict) else None


def _format_error(card, design):
    """An error when `design` would change the card's format (it's locked once set)."""
    fmt = stored_format(card)
    return FORMAT_LOCKED if fmt and design.get('format') != fmt else None


def _sent_design(request, card, images):
    """(design, error): the page's current design, sent with an upload or removal
    (a `design` form field), cleaned; the stored one if the page didn't send it."""
    raw = request.POST.get('design')
    if raw is None:
        return _stored_design(card, images), None
    if len(raw) > MAX_BODY_BYTES:
        return None, "The design is too large to save."
    try:
        design, errors = clean_design(json.loads(raw), images)
    except (ValueError, TypeError):
        return None, "The design was malformed."
    if errors:
        return None, errors[0]
    locked = _format_error(card, design)
    return (None, locked) if locked else (design, None)


def _is_deck(design):
    return design.get('format') == 'deck' and isinstance(design.get('deck'), dict)


def _slot_key(design, slot):
    """(found, key) for a slot that holds one image."""
    if slot == 'background':
        return True, design['background'].get('image')
    if slot == 'suit' and _is_deck(design):
        return True, design['deck']['custom'].get('image')
    for el in design['elements']:
        if el['type'] == 'image' and el['id'] == slot:
            return True, el.get('image')
    return False, None


def _set_slot(design, slot, key):
    if slot == 'background':
        design['background']['image'] = key
        design['background']['offset'] = 0.5   # a new image starts centred
    elif slot == 'suit' and _is_deck(design):
        design['deck']['custom']['image'] = key
        if key:
            design['deck']['suit'] = card_deck.CUSTOM
    elif slot == 'reward' and _is_deck(design):
        # A new reward goes first: on the card it's drawn on the left, by the
        # builder's add button.
        design['deck']['rewards'].insert(0, {'kind': 'image', 'image': key})
    else:
        for el in design['elements']:
            if el['type'] == 'image' and el['id'] == slot:
                el['image'] = key


def _front_url(card):
    return f'{card.front_image.url}?v={card.design_fingerprint[:8]}' if card.front_image else None


def _with_card_icons(handler):
    """Run a request on a card with its faction's custom icons allowed in its
    text (card_builder.card_icons), so cleaning keeps them and the render draws them."""
    @wraps(handler)
    def wrapper(request, card, *args, **kwargs):
        with card_icons(card):
            return handler(request, card, *args, **kwargs)
    return wrapper


@_with_card_icons
def save_design(request, card):
    """POST {design}: commit the page's design."""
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
    locked = _format_error(card, design)
    if locked:
        return JsonResponse({'saved': False, 'errors': [locked]}, status=400)
    if not _commit(card, design, images):
        return JsonResponse({'saved': True, 'rendered': False, 'message': BUSY_MESSAGE}, status=503)
    profile = request.user.profile
    if not profile.card_builder_onboard:
        # Their first saved card: the step cards stop opening by themselves.
        type(profile).objects.filter(pk=profile.pk).update(card_builder_onboard=True)
    return JsonResponse({'saved': True, 'rendered': True, 'name': card.name or '',
                         'front_url': _front_url(card), 'message': "Saved."})


@_with_card_icons
def upload_image(request, card):
    """POST multipart `image`, `slot` and the page's `design`: commit the design
    with the image in that slot (the one it replaces goes)."""
    upload = request.FILES.get('image')
    if not upload:
        return JsonResponse({'ok': False, 'error': "Choose an image to upload."}, status=400)
    images = _images(card)
    # The design is checked before the file is stored, so a bad one leaves nothing behind.
    design, error = _sent_design(request, card, images)
    if error:
        return JsonResponse({'ok': False, 'error': error}, status=400)
    slot = request.POST.get('slot', '')
    if slot == 'reward' and _is_deck(design):
        if len(design['deck']['rewards']) >= card_deck.MAX_REWARDS:
            return JsonResponse({'ok': False, 'error': f"A card has at most {card_deck.MAX_REWARDS} rewards."},
                                status=400)
        current = None
    else:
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
    _commit(card, design, images)
    return JsonResponse({'ok': True, 'slot': slot, 'image': image_payload(image), 'name': card.name or '',
                         'front_url': _front_url(card)})


@_with_card_icons
def remove_image(request, card):
    """POST `slot` and the page's `design`: commit the design with that slot empty
    (its image goes)."""
    images = _images(card)
    design, error = _sent_design(request, card, images)
    if error:
        return JsonResponse({'ok': False, 'error': error}, status=400)
    slot = request.POST.get('slot', '')
    found, _ = _slot_key(design, slot)
    if not found:
        return JsonResponse({'ok': False, 'error': "There's no such image on this card."}, status=400)
    _set_slot(design, slot, None)
    _commit(card, design, images)
    return JsonResponse({'ok': True, 'slot': slot, 'name': card.name or '', 'front_url': _front_url(card)})


def create_card(card_model, group, fmt):
    """A new card in `group`, in format `fmt`, with no name or title (the user
    adds one if they want), its front rendered so the card is never saved
    without one. Run inside render_slot(); RenderBusy creates nothing."""
    card = card_model(group=group, name='', design=default_design(fmt))
    with transaction.atomic():
        refresh_card_image(card, {})
    return card


def start_card(card, fmt):
    """Give a card without a format (a hand-uploaded one) format `fmt`, so the
    builder can open it. Not rendered: its uploaded front stays until the first
    save. A card that has a format keeps it."""
    if stored_format(card):
        return
    card.design = default_design(fmt, title=card.name or '')
    type(card).objects.filter(pk=card.pk).update(design=card.design)
