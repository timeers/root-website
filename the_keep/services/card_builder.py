"""Card Builder: lay out a poker-size card in the browser, render it here.

A card's `design` is a small versioned JSON layout. The builder page
(the_keep/static/the_keep/card_builder.js) draws it live as SVG; on save this
module cleans it and renders the real front the way the Forge's setup cards are
made: a ReportLab PDF page (the_forge/pdf_engine.py card size and fonts), turned
into a WebP with PyMuPDF.

Shared by the Keep's Card and the Forge's ForgedCard: each has `design`,
`design_fingerprint` and a `design_images` set of source images (CardDesignImage /
ForgedCardDesignImage) that the design refers to by `key`.

Design shape (coordinates are 0-1 fractions of the card, measured from the top
left like SVG; sizes are points on the 180 x 249.12 pt card):

    {"v": 1, "format": "custom",
     "background": {"color": "#808080", "image": null | key,
                    "offset": 0.5},                  # always grey and centred:
                                                     # see cover_rect
     "elements": [                                   # drawn bottom to top
        {"id": "art", "type": "image", "image": key | null,
         "x": 0.08, "y": 0.16, "w": 0.84},           # top left, width; height
                                                     # follows the image's shape
        {"id": "title", "type": "text", "role": "title", "text": "...",
         "font": "Luminari", "size": 16, "y": 0.1, "color": "#1b1b1b"}]}

Art is placed whole, like a FactionSheet's character images: moved, and scaled
with its shape kept; the card's edge trims whatever hangs off it. The background
image covers the card, centred; without one the card is grey (DEFAULT_BACKGROUND,
the Map Builder's MAP_BLANK). The art and background geometry and the title fit are
mirrored in card_builder.js (art_rect, cover_rect, fitted_size): change them in
both places. See docs/card-builder.md.
"""
import copy
import hashlib
import json
import os
import re
import secrets
import sys
from io import BytesIO

from . import card_deck, card_text

DESIGN_VERSION = 1
# Bump to re-render every built card (the fingerprint includes it).
CARD_BUILDER_RENDER_VERSION = 6

# A ceiling on stored source images per card, not a choice offered to users: the
# builder has one image per slot (background, art), and later formats may add a
# few more slots.
MAX_DESIGN_IMAGES = 5
MAX_ELEMENTS = 12
MAX_TEXT = 255
MAX_BODY_BYTES = 64 * 1024
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
UPLOAD_MAX_PX = 1600            # long side of a stored source image

SIZE_MIN, SIZE_MAX = 4.0, 48.0  # text size, points
ART_MIN_W, ART_MAX_W = 0.1, 2.5  # art width, card widths
ART_PLACEHOLDER_ASPECT = 0.75   # height/width of the empty art frame (editor only)
TITLE_MARGIN = 0.06             # title keeps this card fraction clear each side

# A card without art is this grey (the Map Builder's MAP_BLANK): there's no
# colour choice, the art or the grey.
DEFAULT_BACKGROUND = '#808080'
DEFAULT_TEXT_COLOR = '#000000'
# The title's colour presets; the faction's or post's own colour joins them
# (swatches()), and the colour picker gives any other.
TITLE_SWATCHES = [('#000000', 'Black')]
# The title's font toggle: (design font, label). Plain Baskerville stays in FONTS
# for body text; titles use the bold.
TITLE_FONTS = [('Luminari', 'Luminari'), ('Baskerville-Bold', 'Baskerville')]

# Font name in the design -> registered ReportLab font (the_forge/pdf_engine.py).
FONTS = {
    'Luminari': 'Luminari',
    'Baskerville': 'Baskerville',
    'Baskerville-Bold': 'Baskerville-Bold',
}

# The card formats (templates). A card's format is chosen before the builder
# opens (the deck page's "what kind of card?" chooser, card_format_picker.html)
# and can't change after. `steps` are its builder steps, in order
# (card_builder.js STEP_INFO names and explains them). `icon` and `hint` (one
# sentence) are for the chooser, which lists the ready ones.
FORMATS = [
    {'key': 'custom', 'label': 'Custom', 'ready': True, 'icon': 'bi-palette',
     'steps': ['layout', 'text', 'review'],
     'hint': 'A title and a piece of art, placed wherever you like.'},
    {'key': 'deck', 'label': 'Deck', 'ready': True, 'icon': 'bi-collection',
     'steps': ['layout', 'text', 'review'],
     'hint': 'A suited card for a shared deck, with a crafting cost, an effect or a reward.'},
    {'key': 'vagabond', 'label': 'Vagabond', 'ready': False, 'hint': 'Vagabond character card.'},
    {'key': 'captain', 'label': 'Captain', 'ready': False, 'hint': 'Captain card.'},
    {'key': 'leader', 'label': 'Leader', 'ready': False, 'hint': 'Faction leader card.'},
    {'key': 'minister', 'label': 'Minister', 'ready': False, 'hint': 'Minister card.'},
    {'key': 'landmark', 'label': 'Landmark', 'ready': False, 'hint': 'Landmark card.'},
]
FORMAT_KEYS = {f['key'] for f in FORMATS}


def ready_formats():
    """The formats a card can be made in now."""
    return [f for f in FORMATS if f['ready']]


def ready_format(key):
    """`key` if it's a ready format, else None."""
    return key if key in {f['key'] for f in ready_formats()} else None

_ID_RE = re.compile(r'^[a-z0-9_-]{1,20}$')
_KEY_RE = re.compile(r'^[0-9a-f]{8}$')
_HEX_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')


def card_size():
    """(width, height) of the card in points."""
    from the_forge.pdf_engine import CARD_SLOT_H, CARD_SLOT_W
    return float(CARD_SLOT_W), float(CARD_SLOT_H)


# ---------- Designs ----------

def _custom_elements(title):
    return [
        {'id': 'art', 'type': 'image', 'image': None, 'x': 0.08, 'y': 0.16, 'w': 0.84},
        {'id': 'title', 'type': 'text', 'role': 'title', 'text': title or '',
         'font': 'Luminari', 'size': 16.0, 'y': 0.1, 'color': DEFAULT_TEXT_COLOR},
    ]


def _deck_preset(title):
    deck = card_deck.default_deck()
    deck['title'] = title or ''
    return {'elements': [], 'deck': deck}


# A format's starting design: its elements and any format block of its own.
FORMAT_PRESETS = {
    'custom': lambda title: {'elements': _custom_elements(title)},
    'deck': _deck_preset,
}


def default_design(fmt=None, title=''):
    """A design in format `fmt`, or with none chosen yet (None: a card the
    builder hasn't been given a format for; its page shows the chooser)."""
    preset = FORMAT_PRESETS.get(fmt, FORMAT_PRESETS['custom'])(title)
    return {
        'v': DESIGN_VERSION,
        'format': fmt if fmt in FORMAT_KEYS else None,
        'background': {'color': DEFAULT_BACKGROUND, 'image': None, 'offset': 0.5},
        **preset,
    }


def migrate_design(design):
    """Upgrade a stored design to DESIGN_VERSION. Only v1 exists so far (its
    first drafts framed art in a cropped `box`: that becomes the art's place)."""
    if not isinstance(design, dict):
        return design
    design = copy.deepcopy(design)
    design.setdefault('v', DESIGN_VERSION)
    for el in design.get('elements') or []:
        if isinstance(el, dict) and el.get('type') == 'image' and 'box' in el and 'w' not in el:
            box = el.pop('box')
            el.pop('crop', None)
            if isinstance(box, (list, tuple)) and len(box) == 4:
                el.update(x=box[0], y=box[1], w=box[2])
    return design


def _num(value, default, lo, hi):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN
        return default
    return round(min(max(value, lo), hi), 4)


def _color(value, default):
    return value if isinstance(value, str) and _HEX_RE.match(value) else default


def _text(value):
    return value.strip()[:MAX_TEXT] if isinstance(value, str) else ''


def _image_key(value, image_keys):
    return value if isinstance(value, str) and value in image_keys else None


def _clean_element(raw, image_keys):
    kind = raw.get('type')
    if kind == 'image':
        # Art may hang off the card's edges (it's trimmed there), but not leave it.
        return {
            'id': raw['id'], 'type': 'image',
            'image': _image_key(raw.get('image'), image_keys),
            'x': _num(raw.get('x'), 0.08, -ART_MAX_W, 1),
            'y': _num(raw.get('y'), 0.16, -ART_MAX_W, 1),
            'w': _num(raw.get('w'), 0.84, ART_MIN_W, ART_MAX_W),
        }
    if kind == 'text':
        role = raw.get('role') if raw.get('role') in ('title', 'text') else 'text'
        return {
            'id': raw['id'], 'type': 'text', 'role': role,
            'text': _text(raw.get('text')),
            'font': raw.get('font') if raw.get('font') in FONTS else 'Luminari',
            'size': _num(raw.get('size'), 16.0, SIZE_MIN, SIZE_MAX),
            'y': _num(raw.get('y'), 0.1, 0.02, 1),
            'color': _color(raw.get('color'), DEFAULT_TEXT_COLOR),
        }
    return None


def clean_design(raw, image_keys):
    """Return (design, errors). Out-of-range values are clamped and unknown keys
    dropped; errors are only for a design that can't be used at all."""
    raw = migrate_design(raw)
    if not isinstance(raw, dict):
        return None, ["The card design is missing."]
    if raw.get('v') != DESIGN_VERSION:
        return None, ["This card design is from a newer version of the builder: reload the page."]
    elements = raw.get('elements')
    if not isinstance(elements, list):
        return None, ["The card design has no elements."]
    if len(elements) > MAX_ELEMENTS:
        return None, [f"A card can have at most {MAX_ELEMENTS} elements."]
    image_keys = set(image_keys)
    background = raw.get('background') if isinstance(raw.get('background'), dict) else {}
    design = {
        'v': DESIGN_VERSION,
        'format': raw.get('format') if raw.get('format') in FORMAT_KEYS else None,
        'background': {
            # Always grey and centred: the builder has no colour or position for it.
            'color': DEFAULT_BACKGROUND,
            'image': _image_key(background.get('image'), image_keys),
            'offset': 0.5,
        },
        'elements': [],
    }
    seen = set()
    for item in elements:
        if not isinstance(item, dict):
            continue
        el_id = item.get('id')
        if not isinstance(el_id, str) or not _ID_RE.match(el_id) or el_id in seen:
            continue
        el = _clean_element(item, image_keys)
        if el:
            seen.add(el_id)
            design['elements'].append(el)
    if design['format'] == 'deck':
        design['deck'] = card_deck.clean_deck(raw.get('deck'), image_keys, _HEX_RE)
    return design, []


def referenced_keys(design):
    """The image keys a design draws."""
    if not design:
        return set()
    keys = {e.get('image') for e in design.get('elements', []) if e.get('type') == 'image'}
    keys.add((design.get('background') or {}).get('image'))
    if design.get('format') == 'deck':
        keys |= card_deck.image_keys(design.get('deck'))
    keys.discard(None)
    return keys


def card_name(design):
    """The name a card takes from its design ('' leaves the card's own)."""
    if (design or {}).get('format') == 'deck' and design.get('deck'):
        return card_deck.card_name(design['deck'])
    return title_text(design)


def card_tags(design):
    """The card's tags from its design, or None to leave them as they are."""
    if (design or {}).get('format') == 'deck' and design.get('deck'):
        return card_deck.card_tags(design['deck'])
    return None


def title_text(design):
    for el in (design or {}).get('elements', []):
        if el.get('type') == 'text' and el.get('role') == 'title':
            return el.get('text') or ''
    return ''


def design_fingerprint(design, images):
    """md5 of what the front is drawn from. Images count by key and content hash,
    not file name, so it survives a publish or clone copying them to new paths."""
    used = referenced_keys(design)
    payload = {
        'r': CARD_BUILDER_RENDER_VERSION,
        'd': design,
        'i': sorted((key, images[key].sha) for key in used if key in images),
        # The layout settings: changing one (a margin, a size) redraws the cards.
        'c': card_deck.constants_digest(sys.modules[__name__]),
    }
    if (design or {}).get('format') == 'deck':
        payload['l'] = card_deck.constants_digest(card_deck)   # LAYOUT, the cost boards, ...
        payload['a'] = card_deck.assets_digest()   # new or edited artwork redraws it
        payload['t'] = card_text.icons_digest((design.get('deck') or {}).get('text') or '')   # and icons
    return hashlib.md5(json.dumps(payload, sort_keys=True).encode()).hexdigest()


# ---------- Geometry (mirrored in card_builder.js) ----------

def cover_rect(box, img_w, img_h, offset=0.5):
    """Where to draw an img_w x img_h image so it covers `box` (x, y, w, h, top-left
    origin, any unit): the background image. Covering, it overhangs the box on one
    axis only (wider: left/right; taller: up/down), and `offset` places it along
    that axis: 0 lines up its left/top edges with the box's, 1 its right/bottom,
    0.5 centres it."""
    bx, by, bw, bh = box
    scale = max(bw / img_w, bh / img_h)
    dw, dh = img_w * scale, img_h * scale
    return bx + (bw - dw) * offset, by + (bh - dh) * offset, dw, dh


def art_rect(el, img_w, img_h, card_w, card_h):
    """Where art is drawn, in points from the top left: its width set, its height
    following the image's shape."""
    dw = el['w'] * card_w
    return el['x'] * card_w, el['y'] * card_h, dw, dw * img_h / img_w


def fitted_size(text, font, size, max_w):
    """The text size actually drawn: `size`, shrunk so `text` fits `max_w` points
    (never below SIZE_MIN). Width is linear in size: no kerning on either side."""
    from reportlab.pdfbase import pdfmetrics
    unit = pdfmetrics.stringWidth(text, FONTS.get(font, 'Luminari'), 1)
    if unit <= 0:
        return size
    return max(SIZE_MIN, min(size, max_w / unit))


# ---------- Rendering ----------

def _prepare_cropped_image(src_path, box, draw_w, draw_h, dpi):
    """The `box` (left, top, right, bottom, pixels) of src, scaled for drawing at
    draw_w x draw_h points at `dpi`: cached like pdf_engine._prepare_scaled_image."""
    import tempfile
    from PIL import Image
    target = (max(1, int(round(draw_w * dpi / 72))), max(1, int(round(draw_h * dpi / 72))))
    with open(src_path, 'rb') as f:
        digest = hashlib.md5(f.read()).hexdigest()[:12]
    cache_dir = os.path.join(tempfile.gettempdir(), 'forge_scaled')
    os.makedirs(cache_dir, exist_ok=True)
    key = '_'.join(str(int(v)) for v in box)
    out_path = os.path.join(cache_dir, f'{digest}_crop{key}_{target[0]}x{target[1]}.png')
    if not os.path.exists(out_path):
        with Image.open(src_path) as im:
            im = im.convert('RGBA' if im.mode in ('P', 'LA', 'RGBA') else 'RGB').crop(box)
            im.thumbnail(target, Image.LANCZOS)
            im.save(out_path, optimize=True)
    return out_path


def _draw_image(c, image, rect, card_w, card_h, dpi, visible=None):
    """Draw `image` (a design-image row) at `rect` (points, top-left origin). Only
    the part on the card (or within `visible`, (x0, y0, x1, y1)) is embedded: art
    hanging off it (Custom art, or a cover-fitted background) would otherwise go
    into the PDF whole, on every card of a sheet."""
    from the_forge.pdf_engine import _prepare_scaled_image
    x, y, dw, dh = rect
    bx0, by0, bx1, by1 = visible or (0, 0, card_w, card_h)
    vx0, vy0 = max(x, bx0), max(y, by0)
    vx1, vy1 = min(x + dw, bx1), min(y + dh, by1)
    if vx1 <= vx0 or vy1 <= vy0:
        return
    if (vx0, vy0, vx1, vy1) == (x, y, x + dw, y + dh):
        path = _prepare_scaled_image(image.image.path, dw, dh, dpi=dpi)
    else:
        sx, sy = image.width / dw, image.height / dh
        box = (round((vx0 - x) * sx), round((vy0 - y) * sy), round((vx1 - x) * sx), round((vy1 - y) * sy))
        path = _prepare_cropped_image(image.image.path, box, vx1 - vx0, vy1 - vy0, dpi)
    c.drawImage(path, vx0, card_h - vy1, vx1 - vx0, vy1 - vy0, mask='auto')


def draw_design(c, design, images, x=0, y=0, dpi=None):
    """Draw a card onto any canvas with its bottom-left corner at (x, y): a page
    of its own, or a cell of a printed sheet. Everything is clipped to the card,
    so nothing spills onto its neighbours. `images` maps key -> design-image row."""
    import the_forge.pdf_engine  # noqa: F401  (registers the card's fonts)
    from the_forge.pdf_engine import CARD_PREVIEW_DPI
    from reportlab.lib.colors import HexColor

    dpi = dpi or CARD_PREVIEW_DPI
    w, h = card_size()
    # The clip comes first, so the page has content before any SVG form begins.
    c.saveState()
    clip = c.beginPath()
    clip.rect(x, y, w, h)
    c.clipPath(clip, stroke=0, fill=0)
    c.translate(x, y)

    background = design['background']
    c.setFillColor(HexColor(background['color']))
    c.rect(0, 0, w, h, stroke=0, fill=1)
    bg = images.get(background.get('image'))
    if bg and bg.width and bg.height:
        _draw_image(c, bg, cover_rect((0, 0, w, h), bg.width, bg.height, background.get('offset', 0.5)),
                    w, h, dpi)

    for el in design['elements']:
        img = images.get(el.get('image')) if el['type'] == 'image' else None
        if img and img.width and img.height:
            _draw_image(c, img, art_rect(el, img.width, img.height, w, h), w, h, dpi)
        elif el['type'] == 'text' and el['text']:
            font = FONTS[el['font']]
            size = fitted_size(el['text'], el['font'], el['size'], w * (1 - 2 * TITLE_MARGIN))
            c.setFillColor(HexColor(el['color']))
            c.setFont(font, size)
            c.drawCentredString(w / 2, h - el['y'] * h, el['text'])
    if design.get('format') == 'deck' and design.get('deck'):
        card_deck.render(c, design, images, w, h, dpi)
    c.restoreState()


def render_design_pdf(design, images):
    """One-page PDF of the card. `images` maps key -> design-image row."""
    from reportlab.pdfgen import canvas
    w, h = card_size()
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(w, h))
    draw_design(c, design, images)
    c.showPage()
    c.save()
    return buf.getvalue()


def refresh_card_image(card, images):
    """Save `card` (its design and name as set by the caller) and, unless its
    front was already drawn from this design, re-render front_image. Returns True
    when it rendered. Run inside render_slot(); RenderBusy leaves the card unsaved.

    Saving through card.save() (not .update()) so the card models delete the
    replaced front file and the Forge bumps its faction's timestamp."""
    from django.core.files.base import ContentFile
    from the_forge.pdf_engine import CARD_PREVIEW_DPI, pdf_bytes_to_webp_bytes

    # The card's text may use its faction's custom icons (card_icons).
    with card_icons(card):
        fingerprint = design_fingerprint(card.design, images)
        if card.front_image and fingerprint == card.design_fingerprint:
            card.save()
            return False
        pdf = render_design_pdf(card.design, images)
    webp = pdf_bytes_to_webp_bytes(pdf, dpi=CARD_PREVIEW_DPI, quality=90)
    card.front_image.save('front.webp', ContentFile(webp), save=False)
    card.design_fingerprint = fingerprint
    card.save()
    return True


# ---------- Source images ----------

def prepare_upload(upload):
    """Read an uploaded image into the stored form: upright (EXIF), at most
    UPLOAD_MAX_PX on its long side, WebP. Returns (ContentFile, width, height, md5).
    Raises ValueError with a message for the user."""
    from django.core.files.base import ContentFile
    from PIL import Image, ImageOps, UnidentifiedImageError

    if upload.size > MAX_UPLOAD_BYTES:
        raise ValueError(f"Images must be under {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    try:
        with Image.open(upload) as im:
            im.load()
            im = ImageOps.exif_transpose(im)
            alpha = im.mode in ('RGBA', 'LA', 'PA') or (im.mode == 'P' and 'transparency' in im.info)
            im = im.convert('RGBA' if alpha else 'RGB')
            im.thumbnail((UPLOAD_MAX_PX, UPLOAD_MAX_PX), Image.LANCZOS)
            out = BytesIO()
            im.save(out, format='WEBP', quality=90, method=4)
            width, height = im.size
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ValueError("That file isn't an image the builder can read.")
    data = out.getvalue()
    return ContentFile(data, name='design.webp'), width, height, hashlib.md5(data).hexdigest()


def new_image_key(existing):
    while True:
        key = secrets.token_hex(4)
        if key not in existing:
            return key


def image_payload(image):
    return {'key': image.key, 'url': image.image.url, 'width': image.width, 'height': image.height}


def swatches(presets, theme_color=None):
    """Colour presets as [{color, label}]: `presets` and, when it has one, the
    colour of the faction or post the card belongs to."""
    out = [{'color': c, 'label': label} for c, label in presets]
    if theme_color and _HEX_RE.match(theme_color) and theme_color.lower() not in {c for c, _ in presets}:
        out.append({'color': theme_color.lower(), 'label': 'Theme colour'})
    return out


def cleaned_design(card, images=None):
    """The card's design, cleaned (so it's always in today's shape), or a fresh
    design when it has none. For the builder page and the printed sheet, which
    read a stored design without saving it."""
    images = images if images is not None else list(card.design_images.all())
    if card.design:
        with card_icons(card):
            design, _ = clean_design(migrate_design(card.design), {i.key for i in images})
        if design:
            return design
    return default_design(title=card.name or '')


# ---------- A Forge faction's own inline icons ----------

def icons_for_card(card):
    """The custom inline icons a card may use: its Forge faction's own
    (CustomInlineImage, custom_image_N; the same icons as its faction board's
    text). A Forge card's faction is its own; a Keep card's is the Forge faction
    that published its post, so a synced copy draws the same icons. {key: (path,
    aspect, url, label)}, or {} (a Keep-only post has none)."""
    from django.core.exceptions import ObjectDoesNotExist
    from PIL import Image
    from the_forge.inline_images import faction_custom_images
    from the_forge.models import ForgedCard, ForgedFaction
    try:
        if isinstance(card, ForgedCard):
            faction = card.group.piece.faction
        else:
            post_id = card.group.post_id if card.group_id else None
            faction = ForgedFaction.objects.filter(published_post_id=post_id).first() if post_id else None
    except ObjectDoesNotExist:
        faction = None
    icons = {}
    for ci in faction_custom_images(faction):
        if not ci.image:
            continue
        try:
            path = ci.image.path
            with Image.open(path) as im:
                aspect = im.size[0] / im.size[1]
        except (OSError, ValueError, NotImplementedError, ZeroDivisionError):
            continue
        icons[ci.keyword] = (path, aspect, ci.image.url, ci.name or ci.keyword)
    return icons


def card_icons(card):
    """Within this block a card's text may use its faction's custom icons
    (card_text.card_icons): cleaning, fingerprinting, laying out and drawing it."""
    return card_text.card_icons(icons_for_card(card))


def deck_config():
    """What the preview needs to lay out a Deck card (card_deck.js)."""
    from the_keep.models import SUIT_HEX
    from the_forge.inline_images import picker_image_map, picker_keywords
    return {
        'layout': card_deck.LAYOUT, 'colors': card_deck.COLORS, 'box_style': card_deck.BOX_STYLE,
        'assets': card_deck.assets_config(), 'ink': card_deck.INK,
        'suits': [{'key': s, 'label': card_deck.SUIT_TAGS[s], 'color': SUIT_HEX[card_deck.SUIT_TAGS[s]].lower()}
                  for s in card_deck.SUITS],
        'default_custom_color': card_deck.DEFAULT_CUSTOM_COLOR,
        'types': card_deck.TYPES, 'costs': card_deck.COSTS, 'items': card_deck.ITEMS,
        'limits': {'cost': card_deck.MAX_COST, 'rewards': card_deck.MAX_REWARDS, 'vp_min': card_deck.VP_MIN,
                   'vp_max': card_deck.VP_MAX, 'title': card_deck.TITLE_MAX,
                   'instruction': card_deck.INSTRUCTION_MAX, 'text': card_deck.TEXT_MAX},
        'default_instruction': card_deck.DEFAULT_INSTRUCTION,
        'side_cost_icon': card_deck.SIDE_COST_ICON, 'side_cost_stagger': card_deck.SIDE_COST_STAGGER,
        'side_cost_order': card_deck.SIDE_COST_ORDER,
        'top_cost_board_h': card_deck.TOP_COST_BOARD_H, 'top_cost_icon': card_deck.TOP_COST_ICON,
        'top_cost_pad': card_deck.TOP_COST_PAD,
        'top_cost_dy': card_deck.TOP_COST_DY,
        'side_board_suit': card_deck.SIDE_BOARD_SUIT,
        # The Forge rich-text editor's buttons the description offers, and its
        # inline icons (picker order; card_text has their shapes).
        'rich_buttons': ['bold', 'italic', 'bolditalic', 'image'],
        # The card's own (its faction's custom icons, card_icons) come first.
        'inline_keywords': card_text.card_icon_keys()
                           + [k for k in picker_keywords() if k in card_text.icon_keys()],
        'inline_icons': card_text.icons_config(),
        # The editor's keyword -> URL map (it drops icons it can't find here).
        'inline_icon_urls': {**picker_image_map(),
                             **{k: v['url'] for k, v in card_text.icons_config().items()
                                if k in card_text.card_icon_keys()}},
    }


def _deck_config_for(card):
    with card_icons(card):
        return deck_config()


def builder_config(card, *, urls, back_url, theme_color=None, notice=None, show_intros=False):
    """The JSON the builder page reads (json_script 'card-builder-config')."""
    w, h = card_size()
    images = list(card.design_images.all())
    design = cleaned_design(card, images)
    return {
        'card': {'w': w, 'h': h, 'id': card.pk},
        'design': design,
        'images': [image_payload(i) for i in images],
        'front_url': card.front_image.url if card.front_image else None,
        # The formats' steps (the card's own format is fixed).
        'formats': FORMATS,
        'deck': _deck_config_for(card),
        'fonts': list(FONTS),
        'swatches': {'title': swatches(TITLE_SWATCHES, theme_color)},
        'title_fonts': [{'font': f, 'label': label} for f, label in TITLE_FONTS],
        'limits': {
            'images': MAX_DESIGN_IMAGES, 'size_min': SIZE_MIN, 'size_max': SIZE_MAX,
            'art_min_w': ART_MIN_W, 'art_max_w': ART_MAX_W, 'art_placeholder_aspect': ART_PLACEHOLDER_ASPECT,
            'title_margin': TITLE_MARGIN, 'text': MAX_TEXT,
            'upload_mb': MAX_UPLOAD_BYTES // (1024 * 1024),
        },
        'back_url': back_url,
        'notice': notice,
        # Each step's card opens by itself until the user's first saved card.
        'show_intros': show_intros,
        **urls,
    }
