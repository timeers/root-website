"""The Card Builder's Deck format: a Root deck card laid out from data.

A card has a suit (one of the five, or a custom one: the user's own image and
bar colour), a type (instant or persistent), a title, a crafting cost and a
body: an effect (rich text) or a reward (reward icons and an instruction). The
cost decides the layout: with none, the title goes in the top bar and the box
sits where an Ambush! (instant) or Dominance (persistent) card has it; with a
cost, the cost boards appear and the title moves into the box.

A design in this format keeps its card in `design['deck']` (clean_deck has the
shape). `display_list` turns it into positioned pieces -- rects, images, single
lines of text and wrapped paragraphs (card_text) -- which `render` draws with
ReportLab. The builder's preview builds the same list in card_deck.js
(CardDeck.displayList) from the same LAYOUT numbers and draws it as SVG: change
the layout in both places. See docs/card-builder.md.

Artwork comes from the_keep/static/card_builder/deck/<name>.png|svg (ASSETS);
until a piece is there, an existing site image (PLACEHOLDERS) or a plain drawn
shape stands in.
"""
import hashlib
import json
import os
from functools import lru_cache

from . import card_text

SUITS = ['fox', 'rabbit', 'mouse', 'bird', 'frog']
CUSTOM = 'custom'                 # a custom suit: the user's image and bar colour
SUIT_TAGS = {'fox': 'Fox', 'rabbit': 'Rabbit', 'mouse': 'Mouse', 'bird': 'Bird', 'frog': 'Frog'}
TYPES = ['instant', 'persistent']
BODIES = ['effect', 'reward']     # what the box holds: rich text, or rewards + instruction
COSTS = ['mouse', 'fox', 'rabbit', 'frog', 'wild']
ITEMS = ['sword', 'boot', 'crossbow', 'hammer', 'tea', 'coin', 'torch', 'bag']
REWARD_KINDS = ['item', 'vp', 'card', 'image']
MAX_COST = 4                      # the top boards come in 1-4
MAX_REWARDS = 2
VP_MIN, VP_MAX = -9, 9            # never 0
VP_VALUES = [n for n in range(VP_MIN, VP_MAX + 1) if n]
TITLE_MAX = 60
INSTRUCTION_MAX = 60
TEXT_MAX = 250                    # visible characters of a description (an icon is 1)
DEFAULT_INSTRUCTION = 'Then discard.'
DEFAULT_CUSTOM_COLOR = '#808080'

INK = '#1b1b1b'

# ---- Tune these: the crafting-cost icons ----
# Icons on the bottom-left board: one size for every icon, as a fraction of the
# board's width.
SIDE_COST_ICON = 0.65
# Where they sit, by how many there are (index 0 = one cost ... 3 = four costs):
# (centre x, centre y) as fractions of the board's width and height, in cost
# order. Only the stagger changes with the count. The preview reads these too.
SIDE_COST_STAGGER = [
    [(0.49, 0.49)],
    [(0.62, 0.26), (0.33, 0.70)],
    [(0.64, 0.28), (0.64, 0.72), (0.36, 0.50)],
    [(0.36, 0.50), (0.50, 0.28), (0.50, 0.72), (0.64, 0.50)],
]
# Which cost goes at each of those spots, by count (indexes into the card's
# costs, 0 = the first). The spots are drawn in their SIDE_COST_STAGGER order,
# so a later one overlaps an earlier one; this only changes which cost sits
# where. Three costs: the first on top, the second in the middle (drawn last, so
# in front), the third at the bottom behind it.
SIDE_COST_ORDER = [
    [0],
    [0, 1],
    [0, 2, 1],
    [1, 0, 2, 3],
]
# The top-right board (plank/top/<count>.svg): its height in points, the same for
# every count (its width follows its art's own shape, so it's scaled, never
# stretched), and its icons' size in points (the card is 180 x 249.12 pt).
TOP_COST_BOARD_H = 13.74
TOP_COST_ICON = 14.72
# The icons' inset from the board's ends (fraction of its width).
TOP_COST_PAD = 0.02
# Moves the top board's icons down from its centre, as a fraction of the board's
# height: 0 keeps them centred, negative moves them up.
TOP_COST_DY = -0.02
# Suits without a bottom board of their own borrow one.
SIDE_BOARD_SUIT = {'frog': 'bird', 'custom': 'bird'}

# Where everything goes, as fractions of the card (x of its width, y of its
# height) or points (text sizes). Artwork is drawn at its own size (the SVGs are
# drawn at card scale); `fallback` sizes (fractions of the card's width and
# height) are only for placeholders while a piece's art is missing.
LAYOUT = {
    'bar': {'h': 0.113},
    # The thin line just under the top bar: its thickness in points, its colour,
    # and a gap between it and the bar (points; 0 = touching).
    'bar_line': {'width': 0.8, 'color': '#ffffff', 'gap': 0.0},
    'circle': {'cx': 0.147, 'cy': 0.105, 'r': 0.103},
    # The suit circle's white ring when it's a custom suit (points).
    'circle_ring': {'width': 1.6, 'color': '#ffffff'},
    # A card with no cost has its title in the bar: right-aligned at `right`.
    # Its size follows its length: a title as wide as `full_until` (or narrower)
    # gets `size`, one as wide as `min_from` (or wider) gets `min`, and widths
    # between scale evenly. It also shrinks to fit between `left` (clear of the
    # suit circle) and `right`, but never below `min`.
    'bar_title': {'right': 0.95, 'left': 0.27, 'baseline': 0.083, 'size': 16, 'min': 14, 'spacing': 0.0,
                  'full_until': 'Ambush!', 'min_from': 'Dominance'},
    # Anchored by its top-right corner.
    'top_cost': {'right': 0.9433, 'top': 0.04, 'fallback_h': 0.058, 'fallback_slot': 0.08},
    # Anchored by its bottom-left corner.
    'side_cost': {'left': 0.045, 'bottom': 0.95, 'fallback': (0.155, 0.163)},
    # Text boxes, anchored by their bottom and their right edge or centre;
    # padding as fractions of the box. `box` is a card with a cost; without one,
    # an instant card's box sits at `instant_box` (where an Ambush! card has it)
    # and a persistent card's at `persistent_box` (where a Dominance card has it).
    'box': {'right': 0.958, 'bottom': 0.972, 'pad_x': 0.06, 'pad_y': 0.1, 'fallback': (0.74, 0.2)},
    'instant_box': {'cx': 0.5, 'bottom': 0.915, 'pad_x': 0.06, 'pad_y': 0.1, 'fallback': (0.74, 0.2)},
    'persistent_box': {'cx': 0.5, 'bottom': 0.827, 'pad_x': 0.06, 'pad_y': 0.1, 'fallback': (0.73, 0.227)},
    # Box titles: largest and smallest size (points), the gap below (fraction of
    # the card's height), and extra space between letters as a fraction of the
    # font size (0 = the font's own spacing; 0.03 spreads it a little).
    'title': {'size': 12, 'min': 8, 'gap': 0.005, 'spacing': 0.042},
    'text': {'size': 9.5, 'min': 6},
    # Rewards row: icons, a comma between rewards (its size and its gap each side
    # as fractions of the icon), then the instruction.
    'rewards': {'icon': 0.13, 'gap': 0.02, 'instruction_w': 0.22, 'instruction_size': 8,
                'comma_size': 0.6, 'comma_gap': 0.06, 'comma_baseline': 0.92},
}
COLORS = {
    'plank': '#9a6a3f', 'plank_edge': '#5c3b1e',
    'parchment': '#f1e2bd', 'stone': '#d4d4d0', 'box_edge': '#3d3020',
    'wild': '#d9c7a1',
}
# The box's art, by type and whether the card has a cost (an instant card
# without one has the Ambush! box).
BOX_STYLE = {'instant': {'cost': 'parchment', 'none': 'ambush'},
             'persistent': {'cost': 'stone', 'none': 'stone'}}

ASSET_DIR = 'card_builder/deck'
# Every piece of artwork by name; each may be supplied as <name>.png or .svg
# under ASSET_DIR. Missing ones fall back to PLACEHOLDERS, or a drawn shape.
ASSET_NAMES = (
    [f'suit/{s}' for s in SUITS] + [f'cost/{c}' for c in COSTS]
    + [f'plank/top/{n}' for n in range(1, MAX_COST + 1)]
    + [f'plank/side/{s}' for s in SUITS if s not in SIDE_BOARD_SUIT]
    + ['box/parchment', 'box/stone', 'box/ambush', 'bar_texture']
    + [f'reward/item/{i}' for i in ITEMS] + ['reward/vp', 'reward/card']
    + [f'reward/vp/{n}' for n in VP_VALUES]
)
PLACEHOLDERS = {
    **{f'suit/{s}': f'images/tags/{SUIT_TAGS[s]}_Tag.png' for s in SUITS},
    'cost/fox': 'pdf/inline/fox_craft.png', 'cost/mouse': 'pdf/inline/mouse_craft.png',
    'cost/rabbit': 'pdf/inline/rabbit_craft.png', 'cost/frog': 'images/tags/Frog_Tag.png',
    **{f'reward/item/{i}': f'pdf/inline/item_{i}.png' for i in ITEMS},
    **{f'reward/vp/{n}': f'pdf/inline/{n}VP.png' for n in VP_VALUES},
    'reward/card': 'pdf/inline/+card.png',
    # Ambush! has no box of its own yet.
    'box/ambush': f'{ASSET_DIR}/box/parchment.svg',
}


# ---------- Data ----------

def suit_color(suit):
    from the_keep.models import SUIT_HEX
    return SUIT_HEX[SUIT_TAGS.get(suit, 'Fox')].lower()


def bar_color(deck):
    """The top bar's colour: the suit's own, or a custom suit's chosen one."""
    if deck.get('suit') == CUSTOM:
        return (deck.get('custom') or {}).get('color') or DEFAULT_CUSTOM_COLOR
    return suit_color(deck.get('suit'))


def default_deck():
    return {
        'suit': 'fox', 'custom': {'image': None, 'color': DEFAULT_CUSTOM_COLOR},
        'type': 'instant', 'title': '', 'cost': [],
        'body': 'effect', 'rewards': [], 'instruction': DEFAULT_INSTRUCTION, 'text': '',
    }


def _choice(value, options, default):
    return value if value in options else default


def _clean_reward(raw, image_keys):
    if not isinstance(raw, dict) or raw.get('kind') not in REWARD_KINDS:
        return None
    kind = raw['kind']
    if kind == 'item':
        return {'kind': 'item', 'item': _choice(raw.get('item'), ITEMS, 'sword')}
    if kind == 'vp':
        try:
            value = int(raw.get('value'))
        except (TypeError, ValueError):
            value = 1
        return {'kind': 'vp', 'value': min(max(value, VP_MIN), VP_MAX) or 1}
    if kind == 'card':
        return {'kind': 'card'}
    image = raw.get('image')   # an image reward without its upload is dropped
    return {'kind': 'image', 'image': image} if image in image_keys else None


def clean_deck(raw, image_keys, hex_re):
    """The deck block, every field checked and anything missing defaulted. A custom
    suit's image and colour are kept while an official suit is chosen (not drawn),
    so switching back restores them; both bodies are kept, only the chosen one
    is drawn."""
    raw = raw if isinstance(raw, dict) else {}
    base = default_deck()
    custom = raw.get('custom') if isinstance(raw.get('custom'), dict) else {}
    color = custom.get('color')
    cost = raw.get('cost') if isinstance(raw.get('cost'), list) else []
    rewards = raw.get('rewards') if isinstance(raw.get('rewards'), list) else []
    instruction = raw.get('instruction')
    return {
        'suit': _choice(raw.get('suit'), SUITS + [CUSTOM], base['suit']),
        'custom': {
            'image': custom.get('image') if custom.get('image') in image_keys else None,
            'color': color.lower() if isinstance(color, str) and hex_re.match(color) else DEFAULT_CUSTOM_COLOR,
        },
        'type': _choice(raw.get('type'), TYPES, base['type']),
        'title': raw['title'].strip()[:TITLE_MAX] if isinstance(raw.get('title'), str) else '',
        'cost': [c for c in cost if c in COSTS][:MAX_COST],
        'body': _choice(raw.get('body'), BODIES, base['body']),
        'rewards': [r for r in (_clean_reward(r, image_keys) for r in rewards) if r][:MAX_REWARDS],
        'instruction': instruction.strip()[:INSTRUCTION_MAX] if isinstance(instruction, str) else DEFAULT_INSTRUCTION,
        'text': card_text.sanitize(raw['text'], max_chars=TEXT_MAX) if isinstance(raw.get('text'), str) else '',
    }


def image_keys(deck):
    """The upload keys a deck block refers to: its custom suit's image and its
    image rewards (kept whichever suit or body is showing)."""
    deck = deck or {}
    keys = {r.get('image') for r in deck.get('rewards') or [] if r.get('kind') == 'image'}
    keys.add((deck.get('custom') or {}).get('image'))
    return keys - {None}


def card_name(deck):
    """The card's name: its title."""
    return deck.get('title') or ''


def card_tags(deck):
    """CardTag values: an official suit's tag (a custom suit has none), plus
    Dominance for a card with no cost and "Dominance" in its title."""
    tags = [] if deck.get('suit') == CUSTOM else [SUIT_TAGS.get(deck.get('suit'), 'Fox')]
    if not deck.get('cost') and 'dominance' in (deck.get('title') or '').lower():
        tags.append('Dominance')
    return tags


# ---------- Assets ----------

@lru_cache(maxsize=None)
def asset(name):
    """(static path, file path, width, height) for a piece of artwork, or None."""
    from django.contrib.staticfiles import finders
    candidates = [f'{ASSET_DIR}/{name}.png', f'{ASSET_DIR}/{name}.svg']
    if name in PLACEHOLDERS:
        candidates.append(PLACEHOLDERS[name])
    for static_path in candidates:
        path = finders.find(static_path)
        if path:
            w, h = _asset_size(path)
            return static_path, path, w, h
    return None


PNG_DPI = 300   # artwork PNGs are exported at 300 dpi of their printed size


def _asset_size(path):
    """A piece's own size in points: an SVG's mm size, a PNG's pixels at PNG_DPI."""
    if path.endswith('.svg'):
        drawing = _svg(path)
        return float(drawing.width), float(drawing.height)
    from PIL import Image
    with Image.open(path) as im:
        return im.size[0] * 72 / PNG_DPI, im.size[1] * 72 / PNG_DPI


@lru_cache(maxsize=None)
def _svg(path):
    from svglib.svglib import svg2rlg
    return svg2rlg(path)


def assets_config():
    """{name: {url, w, h}} for the preview, for the artwork that exists."""
    from django.templatetags.static import static
    out = {}
    for name in ASSET_NAMES:
        found = asset(name)
        if found:
            out[name] = {'url': static(found[0]), 'w': found[2], 'h': found[3]}
    return out


def constants_digest(module):
    """Fingerprint of a module's layout settings (its upper-case constants that are
    plain data: LAYOUT, SIDE_COST_STAGGER, SIDE_COST_ORDER, TOP_COST_ICON, ...):
    part of a design's fingerprint, so changing one redraws the cards it affects,
    with no render version to bump."""
    settings = {}
    for name, value in sorted(vars(module).items()):
        if not name.isupper():
            continue
        try:
            settings[name] = json.loads(json.dumps(value, sort_keys=True))
        except (TypeError, ValueError):
            continue   # not plain data (a compiled pattern, a set, ...)
    return hashlib.md5(json.dumps(settings, sort_keys=True).encode()).hexdigest()


def assets_digest():
    """Fingerprint of the artwork files in use (name, file, modified time): part
    of a Deck design's fingerprint, so new or edited artwork redraws its cards."""
    parts = []
    for name in ASSET_NAMES:
        found = asset(name)
        if found:
            try:
                mtime = os.path.getmtime(found[1])
            except OSError:
                mtime = 0
            parts.append(f'{name}|{found[0]}|{mtime}')
    return hashlib.md5('\n'.join(parts).encode()).hexdigest()


def _asset_dims(name):
    found = asset(name)
    return (found[2], found[3]) if found else None


# ---------- Layout ----------

def _contain(x, y, w, h, iw, ih):
    """(x, y, w, h) of an iw x ih picture fitted inside the box, centred."""
    scale = min(w / iw, h / ih)
    dw, dh = iw * scale, ih * scale
    return x + (w - dw) / 2, y + (h - dh) / 2, dw, dh


def _img(items, key, name, x, y, w, h):
    dims = _asset_dims(name)
    if dims:
        cx, cy, cw, ch = _contain(x, y, w, h, *dims)
        items.append({'t': 'img', 'k': key, 'src': name, 'x': cx, 'y': cy, 'w': cw, 'h': ch})
        return True
    return False


def _line_width(text, style, size, spacing=0.0):
    """A line's width: its glyphs, plus `spacing` points between letters."""
    return card_text.unit_width(text, style) * size + max(len(text) - 1, 0) * spacing


def _line_x(text, style, size, x, anchor, spacing=0.0):
    width = _line_width(text, style, size, spacing)
    return x - width if anchor == 'end' else x - width / 2 if anchor == 'middle' else x


def _text(items, key, text, style, size, x, baseline, fill=INK, anchor='start', spacing=0.0):
    """One line of text. `spacing` adds points between letters (letter spacing)."""
    item = {'t': 'text', 'k': key, 'text': text, 'style': style, 'size': size,
            'x': _line_x(text, style, size, x, anchor, spacing), 'y': baseline, 'fill': fill}
    if spacing:
        item['spacing'] = spacing
    items.append(item)


def _cost_icon(items, key, cost, x, y, size):
    if not _img(items, key, f'cost/{cost}', x, y, size, size):
        # Placeholder: a tile with a "?" (the wild cost, until its art is in).
        items.append({'t': 'rect', 'k': key, 'x': x, 'y': y, 'w': size, 'h': size, 'r': size * 0.15,
                      'fill': COLORS['wild'], 'stroke': COLORS['plank_edge'], 'sw': 0.5})
        _text(items, key + '-q', '?', 'b', size * 0.7, x + size / 2, y + size * 0.75, anchor='middle')


def _art(items, key, name, x, y, w, h, fill, stroke, sw=0.6, r=1.0):
    """A piece of artwork filling the rect, or a drawn stand-in while it's missing."""
    if asset(name):
        items.append({'t': 'img', 'k': key, 'src': name, 'x': x, 'y': y, 'w': w, 'h': h})
    else:
        items.append({'t': 'rect', 'k': key, 'x': x, 'y': y, 'w': w, 'h': h, 'r': r,
                      'fill': fill, 'stroke': stroke, 'sw': sw})


def _img_stretch(items, key, name, x, y, w, h):
    """Artwork filling the rect (a Dominance template, the bar texture)."""
    if asset(name):
        items.append({'t': 'img', 'k': key, 'src': name, 'x': x, 'y': y, 'w': w, 'h': h})
        return True
    return False


def _size(name, fallback_w, fallback_h):
    """A piece's own size, or the fallback while its art is missing."""
    return _asset_dims(name) or (fallback_w, fallback_h)


def _rewards(deck, images):
    """The rewards that can be drawn: [(kind, source)]."""
    out = []
    for r in deck['rewards'][:MAX_REWARDS]:
        if r['kind'] == 'image':
            img = images.get(r.get('image'))
            if img and img.width and img.height:
                out.append(('image', img))
        else:
            out.append((r['kind'], r))
    return out


def _reward(items, key, kind, src, x, y, size):
    if kind == 'item':
        _img(items, key, f'reward/item/{src["item"]}', x, y, size, size)
    elif kind == 'card':
        _img(items, key, 'reward/card', x, y, size, size)
    elif kind == 'vp':
        if asset('reward/vp'):   # a laurel, the number written over it
            _img(items, key, 'reward/vp', x, y, size, size)
            _text(items, key + '-n', f'{src["value"]:+d}', 'b', size * 0.42, x + size / 2, y + size * 0.62,
                  anchor='middle')
        else:
            _img(items, key, f'reward/vp/{src["value"]}', x, y, size, size)
    elif kind == 'image':
        cx, cy, cw, ch = _contain(x, y, size, size, src.width, src.height)
        items.append({'t': 'img', 'k': key, 'upload': src.key, 'x': cx, 'y': cy, 'w': cw, 'h': ch})


def _bar(items, deck, W, H):
    L = LAYOUT
    items.append({'t': 'rect', 'k': 'bar', 'x': 0, 'y': 0, 'w': W, 'h': L['bar']['h'] * H, 'fill': bar_color(deck)})
    _img_stretch(items, 'bar-texture', 'bar_texture', 0, 0, W, L['bar']['h'] * H)
    line = L['bar_line']
    if line['width'] > 0:
        items.append({'t': 'rect', 'k': 'bar-line', 'x': 0, 'y': L['bar']['h'] * H + line['gap'],
                      'w': W, 'h': line['width'], 'fill': line['color']})


def _suit_circle(items, deck, W, H, images):
    """The suit circle, top left: an official suit's tag; a custom suit's image
    cropped to the circle over the bar's colour (which shows through its clear
    parts), with a white ring (its colour, ringed, until there's an image)."""
    c = LAYOUT['circle']
    r = c['r'] * W
    cx, cy = c['cx'] * W, c['cy'] * H
    if deck['suit'] != CUSTOM:
        _img(items, 'suit', f'suit/{deck["suit"]}', cx - r, cy - r, 2 * r, 2 * r)
        return
    ring = LAYOUT['circle_ring']
    img = images.get(deck['custom'].get('image'))
    if img and img.width and img.height:
        # The bar's colour behind it, showing through any clear parts.
        items.append({'t': 'circle', 'k': 'suit-bg', 'cx': cx, 'cy': cy, 'r': r, 'fill': bar_color(deck)})
        # Cover the circle's square; the circle clips it.
        scale = max(2 * r / img.width, 2 * r / img.height)
        w, h = img.width * scale, img.height * scale
        items.append({'t': 'img', 'k': 'suit', 'upload': img.key, 'x': cx - w / 2, 'y': cy - h / 2, 'w': w, 'h': h,
                      'circle': [cx, cy, r]})
        items.append({'t': 'circle', 'k': 'suit-ring', 'cx': cx, 'cy': cy, 'r': r - ring['width'] / 2,
                      'stroke': ring['color'], 'sw': ring['width']})
    else:
        items.append({'t': 'circle', 'k': 'suit', 'cx': cx, 'cy': cy, 'r': r - ring['width'] / 2,
                      'fill': bar_color(deck), 'stroke': ring['color'], 'sw': ring['width']})


def _fit_size(text, max_w, spec):
    """The largest size up to spec['size'] at which `text` (Luminari, with
    spec['spacing'] letter spacing, which scales with it) fits max_w; never below
    spec['min']."""
    unit = card_text.unit_width(text, 'lum') + max(len(text) - 1, 0) * spec['spacing']
    return spec['size'] if unit <= 0 else max(spec['min'], min(spec['size'], max_w / unit))


def _lum_unit(text, spacing):
    return card_text.unit_width(text, 'lum') + max(len(text) - 1, 0) * spacing


def _scaled_size(text, max_w, spec):
    """spec['size'] for text up to as wide as spec['full_until'], spec['min']
    from as wide as spec['min_from'], evenly between; then capped to fit max_w
    (never below spec['min'])."""
    unit = _lum_unit(text, spec['spacing'])
    full, least = _lum_unit(spec['full_until'], spec['spacing']), _lum_unit(spec['min_from'], spec['spacing'])
    t = min(max((unit - full) / (least - full), 0), 1) if least > full else (1 if unit > full else 0)
    size = spec['size'] - t * (spec['size'] - spec['min'])
    if unit > 0:
        size = min(size, max_w / unit)
    return max(spec['min'], size)


def _bar_title(items, deck, W, H):
    """A card with no cost: its title in the top bar, right-aligned."""
    title = deck['title']
    if not title:
        return
    b = LAYOUT['bar_title']
    size = _scaled_size(title, (b['right'] - b['left']) * W, b)
    _text(items, 'bar-title', title, 'lum', size, b['right'] * W, b['baseline'] * H, anchor='end',
          spacing=b['spacing'] * size)


def _para(items, key, laid, x, top, w, clip, align='center'):
    item = {'t': 'para', 'k': key, 'laid': laid, 'x': x, 'top': top, 'w': w, 'fill': INK, 'align': align}
    if laid['overflow']:
        item['clip'] = list(clip)   # too long even at the smallest size: trimmed to the box
    items.append(item)


def _fixed_box(items, W, H, spec, style, title, body):
    """A text box at its art's own size (fallback size without art), holding a
    one-line title and a body: ('para', html) or ('rewards', [(kind, source)],
    instruction). Text shrinks to fit; the box never grows."""
    L = LAYOUT
    name = f'box/{style}'
    bw, bh = _size(name, spec['fallback'][0] * W, spec['fallback'][1] * H)
    x0 = spec['right'] * W - bw if 'right' in spec else spec['cx'] * W - bw / 2
    y0 = spec['bottom'] * H - bh
    stone = style == 'stone'
    _art(items, 'box', name, x0, y0, bw, bh, COLORS['stone'] if stone else COLORS['parchment'], COLORS['box_edge'], 0.8)

    pad_x, pad_y = spec['pad_x'] * bw, spec['pad_y'] * bh
    ix, iy, iw, ih = x0 + pad_x, y0 + pad_y, bw - 2 * pad_x, bh - 2 * pad_y
    title_size = _fit_size(title, iw, L['title']) if title else 0
    gap = L['title']['gap'] * H if title else 0
    room = max(ih - title_size - gap, 0)

    body_h, laid, rewards, instr, icon = 0, None, None, None, 0
    if body[0] == 'para' and body[1]:
        laid = card_text.layout(body[1], iw, room, L['text']['size'], L['text']['min'])
        body_h = min(laid['height'], room)
    elif body[0] == 'rewards':
        rewards, instruction = body[1], body[2]
        icon = min(L['rewards']['icon'] * W, room)
        if instruction:
            instr = card_text.layout(instruction, L['rewards']['instruction_w'] * W, icon,
                                     L['rewards']['instruction_size'], L['text']['min'])
        body_h = icon if (rewards or (instr and instr['lines'])) else 0
    if not body_h:
        gap = 0

    content_h = title_size + gap + body_h
    y = iy + max(ih - content_h, 0) / 2
    if title:
        _text(items, 'title', title, 'lum', title_size, x0 + bw / 2, y + card_text.ASCENT * title_size,
              spacing=L['title']['spacing'] * title_size,
              anchor='middle')
        y += title_size + gap
    if laid and laid['lines']:
        _para(items, 'text', laid, ix, y, iw, (x0, y0, bw, bh))
    elif body[0] == 'rewards' and body_h:
        R = L['rewards']
        rgap = R['gap'] * W
        # Rewards are separated by a comma, as on the printed cards.
        comma_size = R['comma_size'] * icon
        comma_gap = R['comma_gap'] * icon
        comma_w = card_text.unit_width(',', 'b') * comma_size
        sep_w = 2 * comma_gap + comma_w
        instr_w = instr['width'] if instr and instr['lines'] else 0
        row_w = (len(rewards) * icon + max(len(rewards) - 1, 0) * sep_w
                 + (rgap + instr_w if instr_w and rewards else instr_w))
        x = x0 + bw / 2 - row_w / 2
        for i, (kind, src) in enumerate(rewards):
            _reward(items, f'reward-{i + 1}', kind, src, x, y, icon)
            x += icon
            if i < len(rewards) - 1:
                _text(items, f'reward-comma-{i + 1}', ',', 'b', comma_size, x + comma_gap, y + R['comma_baseline'] * icon)
                x += sep_w
        if instr_w:
            x += rgap if rewards else 0
            # "Then discard." reads as a block of its own: its lines align left.
            _para(items, 'instruction', instr, x, y + (icon - instr['height']) / 2, instr_w, (x0, y0, bw, bh),
                  align='left')


def _costs(items, deck, W, H):
    """The crafting cost, on the top-right board (one per count) and the suit's
    bottom-left board (icons staggered by count)."""
    cost = deck['cost'][:MAX_COST]
    if not cost:
        return
    n = len(cost)
    t = LAYOUT['top_cost']
    name = f'plank/top/{n}'
    # Its art's shape, at the fixed height (the fallback's shape while it's missing).
    w, h = _size(name, n * t['fallback_slot'] * W, t['fallback_h'] * H)
    w, h = w * TOP_COST_BOARD_H / h, TOP_COST_BOARD_H
    x, y = t['right'] * W - w, t['top'] * H
    _art(items, 'top-plank', name, x, y, w, h, COLORS['plank'], COLORS['plank_edge'], r=1.5)
    icon = TOP_COST_ICON
    inner_x, inner_w = x + TOP_COST_PAD * w, w * (1 - 2 * TOP_COST_PAD)
    for i, c in enumerate(cost):
        cx = inner_x + inner_w * (i + 0.5) / n
        _cost_icon(items, f'top-cost-{i}', c, cx - icon / 2, y + (h - icon) / 2 + TOP_COST_DY * h, icon)

    s = LAYOUT['side_cost']
    suit = SIDE_BOARD_SUIT.get(deck['suit'], deck['suit'])
    name = f'plank/side/{suit}'
    w, h = _size(name, s['fallback'][0] * W, s['fallback'][1] * H)
    x, y = s['left'] * W, s['bottom'] * H - h
    _art(items, 'side-plank', name, x, y, w, h, COLORS['plank'], COLORS['plank_edge'], r=1.5)
    icon = SIDE_COST_ICON * w
    for i, ((fx, fy), k) in enumerate(zip(SIDE_COST_STAGGER[n - 1], SIDE_COST_ORDER[n - 1])):
        _cost_icon(items, f'side-cost-{i}', cost[k], x + fx * w - icon / 2, y + fy * h - icon / 2, icon)


def display_list(design, images, W, H):
    """The deck card as positioned pieces, drawn in order over the art."""
    deck = design['deck']
    items = []
    _bar(items, deck, W, H)
    _suit_circle(items, deck, W, H, images)
    has_cost = bool(deck['cost'])
    if deck['body'] == 'reward':
        body = ('rewards', _rewards(deck, images), deck['instruction'])
    else:
        body = ('para', deck['text'])
    style = BOX_STYLE[deck['type']]['cost' if has_cost else 'none']
    if has_cost:
        _costs(items, deck, W, H)
        _fixed_box(items, W, H, LAYOUT['box'], style, deck['title'], body)
    else:
        _bar_title(items, deck, W, H)
        spec = LAYOUT['instant_box'] if deck['type'] == 'instant' else LAYOUT['persistent_box']
        _fixed_box(items, W, H, spec, style, '', body)
    return items


# ---------- Rendering ----------

def _draw_asset(c, name, x, y, w, h, card_h, dpi):
    from the_forge.pdf_engine import _prepare_scaled_image
    found = asset(name)
    if not found:
        return
    path = found[1]
    if path.endswith('.svg'):
        # Each SVG goes into the PDF once, as a form, however many cards use it.
        # The name must be a legal PDF name: never the asset name (it has '/').
        drawing = _svg(path)
        form = 'cb' + hashlib.md5(path.encode()).hexdigest()[:12]
        if not c.hasForm(form):
            from reportlab.graphics import renderPDF
            c.beginForm(form, 0, 0, drawing.width, drawing.height)
            renderPDF.draw(drawing, c, 0, 0)
            c.endForm()
        c.saveState()
        c.translate(x, card_h - y - h)
        c.scale(w / drawing.width, h / drawing.height)
        c.doForm(form)
        c.restoreState()
    else:
        c.drawImage(_prepare_scaled_image(path, w, h, dpi=dpi), x, card_h - y - h, w, h, mask='auto')


def render(c, design, images, W, H, dpi):
    """Draw the deck card's pieces (over the art the caller has drawn)."""
    from reportlab.lib.colors import HexColor
    from the_forge.pdf_engine import _prepare_scaled_image
    for item in display_list(design, images, W, H):
        t = item['t']
        if t == 'rect':
            c.saveState()
            c.setFillColor(HexColor(item['fill']))
            stroke = item.get('stroke')
            if stroke:
                c.setStrokeColor(HexColor(stroke))
                c.setLineWidth(item.get('sw', 0.5))
            y = H - item['y'] - item['h']
            if item.get('r'):
                c.roundRect(item['x'], y, item['w'], item['h'], item['r'], stroke=1 if stroke else 0, fill=1)
            else:
                c.rect(item['x'], y, item['w'], item['h'], stroke=1 if stroke else 0, fill=1)
            c.restoreState()
        elif t == 'img' and 'src' in item:
            _draw_asset(c, item['src'], item['x'], item['y'], item['w'], item['h'], H, dpi)
        elif t == 'img':
            img = images.get(item['upload'])
            if not img:
                continue
            circle = item.get('circle')
            if circle:   # a custom suit's image, cropped to its circle
                from .card_builder import _draw_image
                cx, cy, r = circle
                c.saveState()
                path = c.beginPath()
                path.circle(cx, H - cy, r)
                c.clipPath(path, stroke=0, fill=0)
                _draw_image(c, img, (item['x'], item['y'], item['w'], item['h']), W, H, dpi,
                            visible=(cx - r, cy - r, cx + r, cy + r))
                c.restoreState()
            else:
                path = _prepare_scaled_image(img.image.path, item['w'], item['h'], dpi=dpi)
                c.drawImage(path, item['x'], H - item['y'] - item['h'], item['w'], item['h'], mask='auto')
        elif t == 'circle':
            c.saveState()
            if item.get('fill'):
                c.setFillColor(HexColor(item['fill']))
            if item.get('stroke'):
                c.setStrokeColor(HexColor(item['stroke']))
                c.setLineWidth(item.get('sw', 0.5))
            c.circle(item['cx'], H - item['cy'], item['r'],
                     stroke=1 if item.get('stroke') else 0, fill=1 if item.get('fill') else 0)
            c.restoreState()
        elif t == 'text':
            c.setFillColor(HexColor(item['fill']))
            c.setFont(card_text.FACES[item['style']], item['size'])
            c.drawString(item['x'], H - item['y'], item['text'], charSpace=item.get('spacing', 0))
        elif t == 'para':
            clip = item.get('clip')
            if clip:   # text too long for its box: trimmed to it
                c.saveState()
                path = c.beginPath()
                path.rect(clip[0], H - clip[1] - clip[3], clip[2], clip[3])
                c.clipPath(path, stroke=0, fill=0)
            card_text.draw(c, item['laid'], item['x'], item['top'], item['w'], H, item['fill'],
                           item.get('align', 'center'), dpi=dpi)
            if clip:
                c.restoreState()
