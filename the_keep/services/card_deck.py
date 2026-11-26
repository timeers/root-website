"""The Card Builder's Deck format: a Root deck card (craftable, Ambush! or
Dominance) laid out from data.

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
from functools import lru_cache

from . import card_text

SUITS = ['fox', 'rabbit', 'mouse', 'bird', 'frog']
SUIT_TAGS = {'fox': 'Fox', 'rabbit': 'Rabbit', 'mouse': 'Mouse', 'bird': 'Bird', 'frog': 'Frog'}
KINDS = ['craftable', 'ambush', 'dominance']
KIND_LABELS = {'craftable': 'Craftable', 'ambush': 'Ambush!', 'dominance': 'Dominance'}
CRAFT_TYPES = ['item', 'persistent', 'instant']
COSTS = ['mouse', 'fox', 'rabbit', 'frog', 'wild']
ITEMS = ['sword', 'boot', 'crossbow', 'hammer', 'tea', 'coin', 'torch', 'bag']
REWARD_KINDS = ['item', 'vp', 'card', 'image']
MAX_COST = 5
MAX_REWARDS = 2
VP_MIN, VP_MAX = 1, 9
TITLE_MAX = 60
INSTRUCTION_MAX = 60
TEXT_MAX = 400                  # visible characters of a description
DEFAULT_INSTRUCTION = 'Then discard.'
REWARD_SLOTS = ['reward-1', 'reward-2']   # image slots (card_builder_http)

INK = '#1b1b1b'
BAR_TEXT = {'ambush': 'Ambush!', 'dominance': 'Dominance'}

# Every position and size, as fractions of the card (x of its width, y of its
# height; icon sizes of its width) or points (text sizes). Sent to the preview.
LAYOUT = {
    'bar': {'h': 0.113},
    'circle': {'cx': 0.147, 'cy': 0.105, 'r': 0.103},
    'bar_text': {'right': 0.95, 'baseline': 0.083, 'size': 17},
    'top_cost': {'right': 0.95, 'top': 0.035, 'icon': 0.072, 'gap': 0.008, 'pad': 0.012},
    'side_cost': {'left': 0.04, 'bottom': 0.972, 'icon': 0.105, 'gap': 0.012, 'pad': 0.02},
    'box': {'left': 0.215, 'right': 0.958, 'bottom': 0.972, 'min_h': 0.17, 'max_h': 0.42,
            'pad_x': 0.035, 'pad_y': 0.022},
    'ambush_box': {'left': 0.07, 'right': 0.93, 'bottom': 0.915, 'min_h': 0.17, 'max_h': 0.4,
                   'pad_x': 0.04, 'pad_y': 0.028},
    'dominance_box': {'left': 0.14, 'right': 0.86, 'top': 0.6, 'bottom': 0.76, 'pad_x': 0.04, 'pad_y': 0.02},
    'title': {'size': 15, 'min': 8, 'gap': 0.012},
    'text': {'size': 9.5, 'min': 6},
    'rewards': {'icon': 0.085, 'gap': 0.02, 'instruction_w': 0.22, 'instruction_size': 9},
}
COLORS = {
    'plank': '#9a6a3f', 'plank_edge': '#5c3b1e',
    'parchment': '#f1e2bd', 'stone': '#d4d4d0', 'box_edge': '#3d3020',
    'dominance_paper': '#f3ead3', 'wild': '#d9c7a1',
}
BOX_STYLE = {'item': 'parchment', 'instant': 'parchment', 'persistent': 'stone',
             'ambush': 'ambush', 'dominance': 'stone'}

ASSET_DIR = 'card_builder/deck'
# Every piece of artwork by name; each may be supplied as <name>.png or .svg
# under ASSET_DIR. Missing ones fall back to PLACEHOLDERS, or a drawn shape.
ASSET_NAMES = (
    [f'suit/{s}' for s in SUITS] + [f'cost/{c}' for c in COSTS]
    + ['plank/top', 'plank/side', 'box/parchment', 'box/stone', 'box/ambush', 'bar_texture']
    + [f'reward/item/{i}' for i in ITEMS] + ['reward/vp', 'reward/card']
    + [f'reward/vp/{n}' for n in range(VP_MIN, VP_MAX + 1)]
    + [f'dominance/{s}' for s in SUITS]
)
PLACEHOLDERS = {
    **{f'suit/{s}': f'images/tags/{SUIT_TAGS[s]}_Tag.png' for s in SUITS},
    'cost/fox': 'pdf/inline/fox_craft.png', 'cost/mouse': 'pdf/inline/mouse_craft.png',
    'cost/rabbit': 'pdf/inline/rabbit_craft.png', 'cost/frog': 'images/tags/Frog_Tag.png',
    **{f'reward/item/{i}': f'pdf/inline/item_{i}.png' for i in ITEMS},
    **{f'reward/vp/{n}': f'pdf/inline/{n}VP.png' for n in range(VP_MIN, VP_MAX + 1)},
    'reward/card': 'pdf/inline/+card.png',
}


# ---------- Data ----------

def suit_color(suit):
    from the_keep.models import SUIT_HEX
    return SUIT_HEX[SUIT_TAGS.get(suit, 'Fox')].lower()


def default_deck():
    return {
        'suit': 'fox', 'kind': 'craftable', 'bar_color': suit_color('fox'), 'title': '',
        'craft': {'type': 'item', 'cost': [], 'rewards': [], 'instruction': DEFAULT_INSTRUCTION},
        'text': '',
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
        return {'kind': 'vp', 'value': min(max(value, VP_MIN), VP_MAX)}
    if kind == 'card':
        return {'kind': 'card'}
    image = raw.get('image')
    return {'kind': 'image', 'image': image if image in image_keys else None}


def clean_deck(raw, image_keys, hex_re):
    """The deck block, every field checked; fields the kind doesn't use are kept
    (so switching kind back loses nothing) but not drawn."""
    raw = raw if isinstance(raw, dict) else {}
    base = default_deck()
    suit = _choice(raw.get('suit'), SUITS, base['suit'])
    craft = raw.get('craft') if isinstance(raw.get('craft'), dict) else {}
    cost = [c for c in (craft.get('cost') or []) if c in COSTS][:MAX_COST] if isinstance(craft.get('cost'), list) else []
    rewards = craft.get('rewards') if isinstance(craft.get('rewards'), list) else []
    rewards = [r for r in (_clean_reward(r, image_keys) for r in rewards[:MAX_REWARDS]) if r]
    instruction = craft.get('instruction')
    bar = raw.get('bar_color')
    return {
        'suit': suit,
        'kind': _choice(raw.get('kind'), KINDS, base['kind']),
        'bar_color': bar.lower() if isinstance(bar, str) and hex_re.match(bar) else suit_color(suit),
        'title': raw['title'].strip()[:TITLE_MAX] if isinstance(raw.get('title'), str) else '',
        'craft': {
            'type': _choice(craft.get('type'), CRAFT_TYPES, 'item'),
            'cost': cost,
            'rewards': rewards,
            'instruction': instruction.strip()[:INSTRUCTION_MAX] if isinstance(instruction, str) else DEFAULT_INSTRUCTION,
        },
        'text': card_text.sanitize(raw.get('text') or '', max_chars=TEXT_MAX) if isinstance(raw.get('text'), str) else '',
    }


def image_keys(deck):
    """The upload keys a deck block refers to (its custom-image rewards)."""
    craft = (deck or {}).get('craft') or {}
    return {r.get('image') for r in craft.get('rewards') or [] if r.get('kind') == 'image'} - {None}


def card_name(deck):
    """The card's name: a craftable card's title; '<Suit> Ambush' / '<Suit> Dominance'."""
    suit = SUIT_TAGS.get(deck.get('suit'), 'Fox')
    if deck.get('kind') == 'ambush':
        return f'{suit} Ambush'
    if deck.get('kind') == 'dominance':
        return f'{suit} Dominance'
    return deck.get('title') or ''


def card_tags(deck):
    """CardTag values: the suit, then Dominance for a dominance card (the suit
    first, as Discord colours an embed by the first tag)."""
    suit = SUIT_TAGS.get(deck.get('suit'), 'Fox')
    return [suit, 'Dominance'] if deck.get('kind') == 'dominance' else [suit]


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


def _asset_size(path):
    if path.endswith('.svg'):
        drawing = _svg(path)
        return float(drawing.width), float(drawing.height)
    from PIL import Image
    with Image.open(path) as im:
        return im.size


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


def _line_x(text, style, size, x, anchor):
    width = card_text.unit_width(text, style) * size
    return x - width if anchor == 'end' else x - width / 2 if anchor == 'middle' else x


def _text(items, key, text, style, size, x, baseline, fill=INK, anchor='start'):
    items.append({'t': 'text', 'k': key, 'text': text, 'style': style, 'size': size,
                  'x': _line_x(text, style, size, x, anchor), 'y': baseline, 'fill': fill})


def _cost_icon(items, key, cost, x, y, size):
    if not _img(items, key, f'cost/{cost}', x, y, size, size):
        # Placeholder: a tile with a "?" (the wild cost, until its art is in).
        items.append({'t': 'rect', 'k': key, 'x': x, 'y': y, 'w': size, 'h': size, 'r': size * 0.15,
                      'fill': COLORS['wild'], 'stroke': COLORS['plank_edge'], 'sw': 0.5})
        _text(items, key + '-q', '?', 'b', size * 0.7, x + size / 2, y + size * 0.75, anchor='middle')


def _plank(items, key, name, x, y, w, h):
    if not _img_stretch(items, key, name, x, y, w, h):
        items.append({'t': 'rect', 'k': key, 'x': x, 'y': y, 'w': w, 'h': h, 'r': 1.5,
                      'fill': COLORS['plank'], 'stroke': COLORS['plank_edge'], 'sw': 0.6})


def _img_stretch(items, key, name, x, y, w, h):
    """Artwork stretched to fill the rect (planks and boxes grow with content)."""
    if asset(name):
        items.append({'t': 'img', 'k': key, 'src': name, 'x': x, 'y': y, 'w': w, 'h': h})
        return True
    return False


def _box(items, key, style, x, y, w, h):
    if not _img_stretch(items, key, f'box/{style}', x, y, w, h):
        fill = COLORS['stone'] if style == 'stone' else COLORS['parchment']
        items.append({'t': 'rect', 'k': key, 'x': x, 'y': y, 'w': w, 'h': h, 'r': 1,
                      'fill': fill, 'stroke': COLORS['box_edge'], 'sw': 0.8})


def _rewards(deck, images):
    """The rewards that can be drawn: [(kind, source)]."""
    out = []
    for r in deck['craft']['rewards'][:MAX_REWARDS]:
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
            _text(items, key + '-n', f'+{src["value"]}', 'b', size * 0.42, x + size / 2, y + size * 0.62,
                  anchor='middle')
        else:
            _img(items, key, f'reward/vp/{src["value"]}', x, y, size, size)
    elif kind == 'image':
        cx, cy, cw, ch = _contain(x, y, size, size, src.width, src.height)
        items.append({'t': 'img', 'k': key, 'upload': src.key, 'x': cx, 'y': cy, 'w': cw, 'h': ch})


def _bar(items, deck, W, H):
    L = LAYOUT
    items.append({'t': 'rect', 'k': 'bar', 'x': 0, 'y': 0, 'w': W, 'h': L['bar']['h'] * H, 'fill': deck['bar_color']})
    _img_stretch(items, 'bar-texture', 'bar_texture', 0, 0, W, L['bar']['h'] * H)


def _suit_circle(items, deck, W, H):
    c = LAYOUT['circle']
    r = c['r'] * W
    _img(items, 'suit', f'suit/{deck["suit"]}', c['cx'] * W - r, c['cy'] * H - r, 2 * r, 2 * r)


def _bar_text(items, deck, W, H):
    text = BAR_TEXT.get(deck['kind'])
    if text:
        b = LAYOUT['bar_text']
        _text(items, 'bar-text', text, 'lum', b['size'], b['right'] * W, b['baseline'] * H, anchor='end')


def _title_size(title, max_w):
    t = LAYOUT['title']
    unit = card_text.unit_width(title, 'lum')
    return t['size'] if unit <= 0 else max(t['min'], min(t['size'], max_w / unit))


def _grow_box(items, deck, W, H, spec, style, title, body):
    """A box anchored at its bottom that grows up to fit `title` (one line) and a
    body: ('para', html) or ('rewards', [(kind, source)], instruction)."""
    L = LAYOUT
    x0, x1 = spec['left'] * W, spec['right'] * W
    pad_x, pad_y = spec['pad_x'] * W, spec['pad_y'] * H
    inner_w = x1 - x0 - 2 * pad_x
    max_inner_h = spec['max_h'] * H - 2 * pad_y

    title_size = _title_size(title, inner_w) if title else 0
    title_h = title_size
    gap = L['title']['gap'] * H if title else 0

    body_h, laid, rewards, instr = 0, None, None, None
    if body[0] == 'para' and body[1]:
        laid = card_text.layout(body[1], inner_w, max_inner_h - title_h - gap, L['text']['size'], L['text']['min'])
        body_h = laid['height']
    elif body[0] == 'rewards':
        rewards, instruction = body[1], body[2]
        icon = L['rewards']['icon'] * W
        if instruction:
            instr = card_text.layout(instruction, L['rewards']['instruction_w'] * W, icon,
                                     L['rewards']['instruction_size'], L['text']['min'])
        body_h = icon if (rewards or (instr and instr['lines'])) else 0
    if not body_h:
        gap = 0

    content_h = title_h + gap + body_h
    box_h = min(max(content_h + 2 * pad_y, spec['min_h'] * H), spec['max_h'] * H)
    bottom = spec['bottom'] * H
    top = bottom - box_h
    _box(items, 'box', style, x0, top, x1 - x0, box_h)

    y = top + (box_h - content_h) / 2
    if title:
        _text(items, 'title', title, 'lum', title_size, (x0 + x1) / 2, y + card_text.ASCENT * title_size,
              anchor='middle')
        y += title_h + gap
    if laid and laid['lines']:
        items.append({'t': 'para', 'k': 'text', 'laid': laid, 'x': x0 + pad_x, 'top': y, 'w': inner_w, 'fill': INK})
    elif body[0] == 'rewards' and body_h:
        icon = L['rewards']['icon'] * W
        rgap = L['rewards']['gap'] * W
        instr_w = instr['width'] if instr and instr['lines'] else 0
        row_w = len(rewards) * icon + max(len(rewards) - 1, 0) * rgap + (rgap + instr_w if instr_w and rewards else instr_w)
        x = (x0 + x1) / 2 - row_w / 2
        for i, (kind, src) in enumerate(rewards):
            _reward(items, f'reward-{i + 1}', kind, src, x, y, icon)
            x += icon + rgap
        if instr_w:
            items.append({'t': 'para', 'k': 'instruction', 'laid': instr, 'x': x, 'top': y + (icon - instr['height']) / 2,
                          'w': instr_w, 'fill': INK})


def _costs(items, deck, W, H):
    cost = deck['craft']['cost']
    if not cost:
        return
    t = LAYOUT['top_cost']
    icon, gap, pad = t['icon'] * W, t['gap'] * W, t['pad'] * W
    w = len(cost) * icon + (len(cost) - 1) * gap + 2 * pad
    x, y = t['right'] * W - w, t['top'] * H
    _plank(items, 'top-plank', 'plank/top', x, y, w, icon + 2 * pad)
    for i, c in enumerate(cost):
        _cost_icon(items, f'top-cost-{i}', c, x + pad + i * (icon + gap), y + pad, icon)

    s = LAYOUT['side_cost']
    icon, gap, pad = s['icon'] * W, s['gap'] * W, s['pad'] * W
    h = len(cost) * icon + (len(cost) - 1) * gap + 2 * pad
    x, y = s['left'] * W, s['bottom'] * H - h
    _plank(items, 'side-plank', 'plank/side', x, y, icon + 2 * pad, h)
    for i, c in enumerate(cost):
        _cost_icon(items, f'side-cost-{i}', c, x + pad, y + pad + i * (icon + gap), icon)


def display_list(design, images, W, H):
    """The deck card as positioned pieces, drawn in order over the art."""
    deck = design['deck']
    kind = deck['kind']
    items = []
    if kind == 'dominance':
        items.append({'t': 'rect', 'k': 'paper', 'x': 0, 'y': 0, 'w': W, 'h': H, 'fill': COLORS['dominance_paper']})
        _bar(items, deck, W, H)
        _img_stretch(items, 'template', f'dominance/{deck["suit"]}', 0, 0, W, H)
        _suit_circle(items, deck, W, H)
        _bar_text(items, deck, W, H)
        spec = LAYOUT['dominance_box']
        x0, x1, top, bottom = spec['left'] * W, spec['right'] * W, spec['top'] * H, spec['bottom'] * H
        if not asset(f'dominance/{deck["suit"]}'):
            _box(items, 'box', 'stone', x0, top, x1 - x0, bottom - top)
        pad_x, pad_y = spec['pad_x'] * W, spec['pad_y'] * H
        if deck['text']:
            laid = card_text.layout(deck['text'], x1 - x0 - 2 * pad_x, bottom - top - 2 * pad_y,
                                    LAYOUT['text']['size'] + 1, LAYOUT['text']['min'])
            items.append({'t': 'para', 'k': 'text', 'laid': laid, 'x': x0 + pad_x,
                          'top': top + (bottom - top - laid['height']) / 2, 'w': x1 - x0 - 2 * pad_x, 'fill': INK})
        return items

    _bar(items, deck, W, H)
    _suit_circle(items, deck, W, H)
    if kind == 'ambush':
        _bar_text(items, deck, W, H)
        _grow_box(items, deck, W, H, LAYOUT['ambush_box'], 'ambush', '', ('para', deck['text']))
        return items

    craft = deck['craft']
    _costs(items, deck, W, H)
    if craft['type'] == 'item':
        body = ('rewards', _rewards(deck, images), craft['instruction'])
    else:
        body = ('para', deck['text'])
    _grow_box(items, deck, W, H, LAYOUT['box'], BOX_STYLE[craft['type']], deck['title'], body)
    return items


# ---------- Rendering ----------

def _draw_asset(c, name, x, y, w, h, card_h, dpi):
    from the_forge.pdf_engine import _prepare_scaled_image
    found = asset(name)
    if not found:
        return
    path = found[1]
    if path.endswith('.svg'):
        from reportlab.graphics import renderPDF
        drawing = _svg(path)
        c.saveState()
        c.translate(x, card_h - y - h)
        c.scale(w / drawing.width, h / drawing.height)
        renderPDF.draw(drawing, c, 0, 0)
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
            if img:
                path = _prepare_scaled_image(img.image.path, item['w'], item['h'], dpi=dpi)
                c.drawImage(path, item['x'], H - item['y'] - item['h'], item['w'], item['h'], mask='auto')
        elif t == 'text':
            c.setFillColor(HexColor(item['fill']))
            c.setFont(card_text.FACES[item['style']], item['size'])
            c.drawString(item['x'], H - item['y'], item['text'])
        elif t == 'para':
            card_text.draw(c, item['laid'], item['x'], item['top'], item['w'], H, item['fill'])
