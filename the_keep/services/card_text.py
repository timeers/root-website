"""Wrapped card text, laid out the same way here and in the browser.

The Card Builder's preview (the_keep/static/the_keep/card_text.js) and its
ReportLab render both lay text out with the rules below, so a line breaks in the
same place in both. Change one, change the other.

- Text is the Forge rich-text editor's storage HTML (forge_richtext.js): plain
  text with <strong>, <em> (bold-italic is <em><strong>), <br> and inline icons
  <img data-forge-image="KEY"> (KEY one of the Forge picker's keywords). Anything
  else is dropped, keeping its text.
- An icon is a run of its own, (key, 'icon'): ICON_H x size tall, as wide as its
  picture's aspect ratio makes it, its bottom ICON_DROP x size below the
  baseline. It is part of the word it touches (no break either side unless
  there's a space).
- Four faces, all Baskerville (registered by the_forge/pdf_engine.py).
- Width is linear in size (neither side kerns), so each piece is measured once at
  1 pt and scaled. A space is always measured in the regular face.
- Greedy wrap: words go on the line until the next one would pass the width
  (+ WIDTH_TOLERANCE); a word wider than the box gets a line to itself.
- Lines are centred. Line pitch is size * LEADING; the first baseline sits
  ASCENT * size below the block's top, and the block's height is
  (lines - 1) * pitch + size.
- Fit: from size_max down in SIZE_STEP steps to size_min, the first size whose
  block fits the box (height and width). Below that, size_min overflows.
"""
import contextvars
import hashlib
import os
import re
from contextlib import contextmanager
from functools import lru_cache
from html.parser import HTMLParser
from xml.sax.saxutils import escape

FACES = {
    'r': 'Baskerville',
    'b': 'Baskerville-Bold',
    'i': 'Baskerville-Italic',
    'bi': 'Baskerville-BoldItalic',
    'lum': 'Luminari',          # single-line titles (not used in wrapped text)
}
LEADING = 1.15
ASCENT = 0.75
ICON_H = 1.0
ICON_DROP = 0.2
ICON = 'icon'                   # the style of an icon run
SIZE_STEP = 0.25
WIDTH_TOLERANCE = 0.01


# A card's own extra icons, while its text is cleaned, laid out or drawn: a Forge
# faction's custom inline icons (custom_image_N, from its faction sheet), which
# only its cards may use. {key: (file path, width / height, url, label)}; set with
# card_icons() (card_builder.icons_for_card).
_CARD_ICONS = contextvars.ContextVar('card_text_card_icons', default=None)


@contextmanager
def card_icons(icons):
    """Within this block, `icons` ({key: (path, aspect, url, label)}) are allowed
    in card text alongside the Forge picker's own."""
    token = _CARD_ICONS.set(dict(icons) if icons else None)
    try:
        yield
    finally:
        _CARD_ICONS.reset(token)


@lru_cache(maxsize=1)
def _picker_keys():
    from the_forge.inline_images import picker_keywords
    return frozenset(picker_keywords())


def icon_keys():
    """The inline icons allowed in card text: the Forge picker's keywords, and the
    card's own (card_icons)."""
    extra = _CARD_ICONS.get()
    return _picker_keys() | frozenset(extra) if extra else _picker_keys()


@lru_cache(maxsize=None)
def _picker_icon_file(key):
    from PIL import Image
    from the_forge.pdf_engine import _inline_image_path
    path = _inline_image_path(key) if key in _picker_keys() else None
    if not path or not os.path.exists(path):
        return None
    with Image.open(path) as im:
        return path, im.size[0] / im.size[1]


def icon_file(key):
    """(file path, width / height) for an icon keyword, or None."""
    extra = _CARD_ICONS.get()
    if extra and key in extra:
        return extra[key][0], extra[key][1]
    return _picker_icon_file(key)


def card_icon_keys():
    """The card's own icon keys (card_icons), in order."""
    return list(_CARD_ICONS.get() or {})


def icons_config():
    """{key: {url, aspect, label}} for the preview: the same aspect ratios as here,
    the card's own icons included."""
    from the_forge.inline_images import FORGE_INLINE_IMAGES
    extra = _CARD_ICONS.get() or {}
    out = {}
    for key in sorted(icon_keys()):
        found = icon_file(key)
        if not found:
            continue
        if key in extra:
            out[key] = {'url': extra[key][2], 'aspect': found[1], 'label': extra[key][3]}
        else:
            out[key] = {'url': FORGE_INLINE_IMAGES[key], 'aspect': found[1], 'label': key}
    return out


def icons_digest(html):
    """Fingerprint of the icon files a text uses (so a changed icon redraws it)."""
    parts = []
    for run in parse_runs(html):
        if run and run[1] == ICON:
            found = icon_file(run[0])
            if found:
                parts.append(f'{run[0]}|{os.path.getmtime(found[0])}')
    return hashlib.md5('\n'.join(sorted(set(parts))).encode()).hexdigest() if parts else ''


def _style(bold, italic):
    return ('b' if bold else '') + ('i' if italic else '') or 'r'


class _Parser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.bold = 0
        self.italic = 0
        self.runs = []        # [(text, style)] with None for a line break

    def handle_starttag(self, tag, attrs):
        if tag in ('strong', 'b'):
            self.bold += 1
        elif tag in ('em', 'i'):
            self.italic += 1
        else:
            self._empty(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        # <br/> and <img .../> arrive here, not through handle_starttag.
        self._empty(tag, attrs)

    def _empty(self, tag, attrs):
        if tag == 'br':
            self.runs.append(None)
        elif tag == 'img':
            key = dict(attrs).get('data-forge-image')
            if key in icon_keys():
                self.runs.append((key, ICON))

    def handle_endtag(self, tag):
        if tag in ('strong', 'b'):
            self.bold = max(0, self.bold - 1)
        elif tag in ('em', 'i'):
            self.italic = max(0, self.italic - 1)

    def handle_data(self, data):
        # Runs of whitespace (and the editor's zero-width and no-break spaces)
        # become one space; a space at a run's edge is kept, as it separates the
        # run from the next one.
        text = re.sub(r'\s+', ' ', data.replace('\u200b', '').replace('\xa0', ' '))
        if text:
            self.runs.append((text, _style(self.bold, self.italic)))


def parse_runs(html):
    """[(text, style) | None]: styled runs, None for a line break."""
    parser = _Parser()
    parser.feed(html or '')
    parser.close()
    # Whitespace collapses across runs, as the browser shows it.
    out = []
    for run in parser.runs:
        if run is None:
            out.append(None)
            continue
        text, style = run
        if style == ICON:
            out.append(run)
            continue
        last = out[-1] if out else None
        if last is not None and last[1] != ICON and last[0].endswith(' ') and text.startswith(' '):
            text = text[1:]
        if text:
            out.append((text, style))
    return out


def sanitize(html, max_chars=None):
    """The storage HTML rebuilt from its runs: only <strong>, <em>, <br> and known
    icons (written exactly as the editor stores them) survive. `max_chars` caps
    the visible text; an icon counts as one character."""
    parts = []
    used = 0
    for run in parse_runs(html):
        if run is None:
            parts.append('<br>')
            continue
        text, style = run
        if style == ICON:
            if max_chars is not None:
                if used >= max_chars:
                    break
                used += 1
            parts.append(f'<img data-forge-image="{escape(text, {chr(34): "&quot;"})}">')
            continue
        if max_chars is not None:
            text = text[:max(0, max_chars - used)]
            used += len(text)
            if not text:
                break
        piece = escape(text)
        if 'b' in style:
            piece = f'<strong>{piece}</strong>'
        if 'i' in style:
            piece = f'<em>{piece}</em>'
        parts.append(piece)
    return ''.join(parts).strip()


def plain_text(html):
    return '\n'.join(''.join(t for t, s in para if s != ICON).strip()
                     for para in _paragraphs(parse_runs(html))).strip()


def _paragraphs(runs):
    paras, current = [], []
    for run in runs:
        if run is None:
            paras.append(current)
            current = []
        else:
            current.append(run)
    paras.append(current)
    return paras


def _words(para):
    """A paragraph's words, each a list of (text, style) pieces (a word may change
    style part way, like '**You**r'; an icon joins the word it touches)."""
    words, current = [], []
    for text, style in para:
        if style == ICON:
            current.append((text, style))
            continue
        chunks = text.split(' ')
        for i, chunk in enumerate(chunks):
            if i > 0 and current:
                words.append(current)
                current = []
            if chunk:
                current.append((chunk, style))
    if current:
        words.append(current)
    return words


_unit_cache = {}


def unit_width(text, style):
    """Width of `text` in `style` at 1 pt."""
    key = (text, style)
    if key not in _unit_cache:
        import the_forge.pdf_engine  # noqa: F401  (registers the fonts)
        from reportlab.pdfbase import pdfmetrics
        _unit_cache[key] = pdfmetrics.stringWidth(text, FACES[style], 1)
    return _unit_cache[key]


def piece_unit(text, style):
    """Width at 1 pt of a piece: text, or an icon (ICON_H tall, its own shape)."""
    if style == ICON:
        found = icon_file(text)
        return ICON_H * found[1] if found else 0.0
    return unit_width(text, style)


def _wrap(paras, size, max_w):
    space = unit_width(' ', 'r') * size
    lines = []
    for para in paras:
        line, line_w = [], 0.0
        for word in _words(para):
            word_w = sum(piece_unit(t, s) for t, s in word) * size
            if line and line_w + space + word_w > max_w + WIDTH_TOLERANCE:
                lines.append((line, line_w))
                line, line_w = [], 0.0
            line_w = word_w if not line else line_w + space + word_w
            line.append((word, word_w))
        lines.append((line, line_w))
    return lines, space


def block_height(n_lines, size):
    return (n_lines - 1) * size * LEADING + size if n_lines else 0


def layout(html, max_w, max_h, size_max, size_min):
    """Lay `html` out within max_w x max_h points: {size, height, width, lines,
    overflow}, each line {width, pieces: [(text or icon key, style, x, w)]}, x
    from the line's left edge."""
    paras = _paragraphs(parse_runs(html))
    size = size_max
    while True:
        lines, space = _wrap(paras, size, max_w)
        widest = max((w for _, w in lines), default=0)
        fits = block_height(len(lines), size) <= max_h + WIDTH_TOLERANCE and widest <= max_w + WIDTH_TOLERANCE
        if fits or size - SIZE_STEP < size_min - 1e-9:
            break
        size = round(size - SIZE_STEP, 4)
    out = []
    for words, line_w in lines:
        pieces, x = [], 0.0
        for i, (word, word_w) in enumerate(words):
            if i:
                x += space
            for text, style in word:
                w = piece_unit(text, style) * size
                pieces.append((text, style, x, w))
                x += w
        out.append({'width': line_w, 'pieces': pieces})
    if not any(line['pieces'] for line in out):
        out = []
    return {'size': size, 'height': block_height(len(out), size),
            'width': max((l['width'] for l in out), default=0), 'lines': out,
            'overflow': bool(out) and not fits}


def draw(c, laid, x, top, width, card_h, color='#000000', align='center', dpi=250):
    """Draw a layout across [x, x + width], its block starting at `top` (points
    from the card's top), its lines centred or (align='left') flush left. Icons
    are embedded for `dpi`."""
    from reportlab.lib.colors import HexColor
    size = laid['size']
    c.setFillColor(HexColor(color))
    for i, line in enumerate(laid['lines']):
        baseline = top + ASCENT * size + i * size * LEADING
        left = x if align == 'left' else x + (width - line['width']) / 2
        for text, style, dx, w in line['pieces']:
            if style == ICON:
                found = icon_file(text)
                if found:
                    from the_forge.pdf_engine import _prepare_scaled_image
                    h = ICON_H * size
                    path = _prepare_scaled_image(found[0], w, h, dpi=dpi)
                    c.drawImage(path, left + dx, card_h - (baseline + ICON_DROP * size), w, h, mask='auto')
                continue
            c.setFont(FACES[style], size)
            c.drawString(left + dx, card_h - baseline, text)
