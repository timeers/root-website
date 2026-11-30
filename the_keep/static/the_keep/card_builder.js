/* Card Builder: lay out a card's front (includes/card_builder.html).

   The card is drawn live as SVG from `design` (the JSON the server stores on the
   card: the_keep/services/card_builder.py has its shape). The SVG's viewBox is
   the card in points (180 x 249.12), the same units the server draws in, and
   artRect, coverRect and fittedSize mirror the server's art_rect, cover_rect and
   fitted_size: change them in both places. Save sends the design; the server
   cleans it, renders the real front (ReportLab) and stores it.

   Each step's controls sit over the card (#cb-ui), as in the Map Builder: the
   suit circle, the crafting cost, the art and the type on Layout; the title and
   the box's text or rewards, typed on the card in its own faces, on Text. They're
   placed from the layout itself (a Deck card's display list anchors, card_deck.js;
   a Custom card's elements), so they follow it exactly. 1em in #cb-ui is one point
   of the card, so the controls scale with it.

   Each image slot (background, art, a Deck card's custom suit, its image
   rewards) is changed on the server at once: an upload (upload_url) puts the
   image in the card's saved design and deletes the one it replaces; a removal
   (remove_url) empties the slot. So a reload shows what's in each slot. */
(function () {
  'use strict';

  const configEl = document.getElementById('card-builder-config');
  if (!configEl) return;
  const config = JSON.parse(configEl.textContent);
  const W = config.card.w, H = config.card.h;
  const LIMITS = config.limits;
  const SVGNS = 'http://www.w3.org/2000/svg';
  const FONT_FAMILY = { 'Luminari': 'cb-luminari', 'Baskerville': 'cb-baskerville', 'Baskerville-Bold': 'cb-baskerville-bold' };
  const ART_KEEP_ON = 0.05;     // art can hang off the card, but this much stays on
  const NUDGE = 0.005;          // arrow keys, card fraction
  // The red ×'s drawing: includes/builder_x.html, the same markup.
  const X_SVG = '<svg viewBox="0 0 32 32" aria-hidden="true" focusable="false"><circle class="bu-x-ring" cx="16" cy="16" r="17"/>'
    + '<circle class="bu-x-disc" cx="16" cy="16" r="15"/><path class="bu-x-cross" d="M12 12 L20 20 M20 12 L12 20"/></svg>';

  let design = JSON.parse(JSON.stringify(config.design));
  const images = {};
  config.images.forEach(img => { images[img.key] = img; });
  const FORMAT = design.format;

  let selected = null;          // the Custom art's id, while it's selected
  let drag = null;
  let dirty = false;
  let saving = false;
  let uploadTarget = null;      // where the next upload goes: a slot
  let editingKey = null;        // the text being typed on the card (its SVG text is hidden)

  // ── Steps ─────────────────────────────────────────────────────────────────
  // card_builder.FORMATS gives each format its steps; these name and explain
  // them. `info` is the step's card (opened on a first visit, and by the "i").
  const STEP_INFO = {
    layout: {
      name: 'Layout', heading: 'Layout and Icons',
      info: {
        deck: 'Click the suit to change it, choose a suit or upload your own (and choose a color). '
          + 'Add crafting costs from the bar on the right: clear them all with the red x icon. '
          + 'Upload art in the middle: it fills the card (63.5 × 88.9 mm), and without it the card is grey. '
          + 'Then choose Instant (paper box) or Persistent (stone box).',
        custom: 'Upload art for the whole card in the box (without it the card is grey). '
          + 'Place a piece of art over it: click its frame to upload, drag it to move it and drag a corner to resize it; its × removes it.',
      },
      hint: { deck: 'Click the suit, the crafting cost or the art to change them.',
              custom: 'Drag the art to move it; drag a corner to resize it.' },
    },
    text: {
      name: 'Content', heading: 'Content and Text',
      info: {
        deck: 'Click the title or the box to add text. '
          + 'The switch above the box chooses an Effect (rules text: bold, italics and icons from the toolbar) '
          + 'or a Reward: + adds one, × removes one, the arrows change victory points, and the instruction beside them can be edited. '
          + 'Long text shrinks to fit its box.',
        custom: 'Click the title to type it on the card. Pick its font, color and size from the bar above it, '
          + 'and drag the grip to move it up or down.',
      },
      hint: { deck: 'Click the title or the box to type on the card.',
              custom: 'Click the title to type it; drag the grip to move it.' },
    },
    review: {
      name: 'Review', heading: 'Review and Save',
      info: 'Your card as it is now, and as it will be. Save to render it and add it to your deck.',
      hint: '',
    },
  };
  const pick = (v) => (v && typeof v === 'object' ? v[FORMAT] || '' : v || '');
  const fmtInfo = config.formats.find(f => f.key === FORMAT) || {};
  const STEPS = (fmtInfo.steps || []).map(k => ({
    key: k, name: STEP_INFO[k].name, heading: STEP_INFO[k].heading, info: pick(STEP_INFO[k].info), hint: pick(STEP_INFO[k].hint),
  }));
  let step = 0;
  const stepKey = () => STEPS[step] && STEPS[step].key;
  // The Custom art can be selected and dragged on Layout.
  const editing = () => FORMAT !== 'deck' && stepKey() === 'layout';
  const visited = new Set([0]);

  const $ = (id) => document.getElementById(id);
  const svg = $('cb-svg'), content = $('cb-content'), overlay = $('cb-overlay');
  const builder = document.querySelector('.cb-builder');
  const stage = $('cb-stage'), wrap = $('cb-card-wrap'), ui = $('cb-ui');

  // ── Helpers ───────────────────────────────────────────────────────────────
  function el(tag, attrs, parent) {
    const node = document.createElementNS(SVGNS, tag);
    setAttrs(node, attrs);
    if (parent) parent.appendChild(node);
    return node;
  }
  function setAttrs(node, attrs) {
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined) node.removeAttribute(k);
      else if (node.getAttribute(k) !== String(v)) node.setAttribute(k, v);
    }
  }
  const clamp = (v, lo, hi) => Math.min(Math.max(v, lo), hi);
  const round4 = (v) => Math.round(v * 10000) / 10000;
  const element = (id) => design.elements.find(e => e.id === id);
  const titleEl = () => design.elements.find(e => e.type === 'text' && e.role === 'title');
  const artEl = () => design.elements.find(e => e.type === 'image');
  const isDeck = () => FORMAT === 'deck' && !!design.deck;
  function button(className, title, html) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = className;
    btn.title = title;
    btn.setAttribute('aria-label', title);
    if (html) btn.innerHTML = html;
    return btn;
  }
  function xButton(title) {
    return button('bu-x bu-x-sm cb-mark-x', title, X_SVG);
  }

  // Mirrors card_builder.art_rect: [x, y, w, h] in points, height from the
  // image's shape (the empty frame's shape when there's no image yet).
  function artRect(e) {
    const img = images[e.image];
    const aspect = img ? img.height / img.width : LIMITS.art_placeholder_aspect;
    const w = e.w * W;
    return [e.x * W, e.y * H, w, w * aspect];
  }
  // Mirrors card_builder.cover_rect: the background image covering the card,
  // centred (the overhang trimmed equally each side).
  function coverRect(iw, ih) {
    const scale = Math.max(W / iw, H / ih);
    const dw = iw * scale, dh = ih * scale;
    return [(W - dw) / 2, (H - dh) / 2, dw, dh];
  }
  // Mirrors card_builder.fitted_size: shrink to fit the card's width. Width is
  // linear in size (no kerning), so one measurement gives the fit.
  function fittedSize(textNode, size) {
    const len = textNode.getComputedTextLength();
    if (!len) return size;
    const maxW = W * (1 - 2 * LIMITS.title_margin);
    return Math.max(LIMITS.size_min, Math.min(size, maxW / (len / size)));
  }
  // Keep at least a sliver of the art on the card.
  function clampArt(e) {
    const [, , w, h] = artRect(e);
    e.x = round4(clamp(e.x, ART_KEEP_ON - w / W, 1 - ART_KEEP_ON));
    e.y = round4(clamp(e.y, ART_KEEP_ON - h / H, 1 - ART_KEEP_ON));
    e.w = round4(e.w);
  }
  function pointer(evt) {
    const pt = svg.createSVGPoint();
    pt.x = evt.clientX;
    pt.y = evt.clientY;
    return pt.matrixTransform(svg.getScreenCTM().inverse());
  }

  // ── Drawing (nodes made once, then updated) ───────────────────────────────
  const bgRect = el('rect', { x: 0, y: 0, width: W, height: H }, content);
  const bgImage = el('image', { preserveAspectRatio: 'none' }, content);
  const nodes = {};             // element id -> {root, ...parts}
  const deckLayer = el('g', { id: 'cb-deck' }, content);
  const deckRenderer = new CardDeck.Renderer(deckLayer, config.deck);
  let anchors = null;           // the Deck card's anchors (card_deck.js displayList)
  let deckOverflow = false;     // the card's text is too long for its box

  function placeImage(node, img, rect) {
    if (!img) {
      node.style.display = 'none';
      return;
    }
    node.style.display = '';
    setAttrs(node, { href: img.url, x: rect[0], y: rect[1], width: rect[2], height: rect[3] });
  }

  function makeNode(e) {
    if (e.type === 'image') {
      const root = el('g', { 'data-id': e.id });
      const image = el('image', { preserveAspectRatio: 'none' }, root);
      const frame = el('rect', { class: 'cb-placeholder' }, root);
      const label = el('text', { class: 'cb-placeholder-label' }, root);
      label.textContent = 'Art: click or drop an image';
      const hit = el('rect', { class: 'cb-hit', 'data-id': e.id, 'data-part': 'body' }, root);
      return { root, image, frame, label, hit };
    }
    const root = el('text', { 'text-anchor': 'middle', 'data-id': e.id, 'data-part': 'body' });
    return { root };
  }

  function updateNode(node, e) {
    if (e.type === 'image') {
      const r = artRect(e);
      const img = images[e.image];
      placeImage(node.image, img, r);
      const empty = !img && editing();   // the empty frame: the editor's only, never rendered
      node.frame.style.display = empty ? '' : 'none';
      node.label.style.display = empty ? '' : 'none';
      setAttrs(node.frame, { x: r[0], y: r[1], width: r[2], height: r[3] });
      setAttrs(node.label, { x: r[0] + r[2] / 2, y: r[1] + r[3] / 2 + 2.5 });
      setAttrs(node.hit, { x: r[0], y: r[1], width: r[2], height: r[3] });
      node.root.style.display = img || editing() ? '' : 'none';
    } else if (e.type === 'text') {
      setAttrs(node.root, {
        x: W / 2, y: e.y * H, fill: e.color, 'font-size': e.size,
        'font-family': FONT_FAMILY[e.font] || FONT_FAMILY.Luminari, class: 'cb-text',
      });
      if (node.root.textContent !== e.text) node.root.textContent = e.text;
      e._fitted = e.text ? fittedSize(node.root, e.size) : e.size;
      setAttrs(node.root, { 'font-size': e._fitted });
      // Typed on the card: the field shows the text instead.
      node.root.style.visibility = editingKey === 'custom-title' ? 'hidden' : '';
    }
  }

  function drawCard() {
    setAttrs(bgRect, { fill: design.background.color });
    const bg = images[design.background.image];
    placeImage(bgImage, bg, bg && coverRect(bg.width, bg.height));

    let before = bgImage;
    const ids = new Set();
    for (const e of design.elements) {
      ids.add(e.id);
      const node = nodes[e.id] || (nodes[e.id] = makeNode(e));
      if (before.nextSibling !== node.root) content.insertBefore(node.root, before.nextSibling);
      before = node.root;
      updateNode(node, e);
    }
    for (const id of Object.keys(nodes)) {
      if (!ids.has(id)) { nodes[id].root.remove(); delete nodes[id]; }
    }
    // A Deck card's bars, boxes and text, over everything else (card_deck.js).
    if (deckLayer.parentNode !== content || content.lastChild !== deckLayer) content.appendChild(deckLayer);
    if (isDeck()) {
      const pieces = CardDeck.displayList(design, images, W, H, config.deck);
      anchors = pieces.anchors;
      deckOverflow = pieces.some(p => p.t === 'para' && p.laid.overflow);
      deckRenderer.render(pieces, images);
      // The text being typed on the card is shown by its field, not the drawing.
      const hidden = { 'deck-title': ['title', 'bar-title'], 'deck-text': ['text'], 'deck-instruction': ['instruction'] }[editingKey] || [];
      deckRenderer.nodes.forEach((node, key) => { node.style.visibility = hidden.includes(key) ? 'hidden' : ''; });
    } else {
      anchors = null;
      deckOverflow = false;
      deckRenderer.clear();
    }
  }

  function handle(x, y, id, part) {
    el('circle', { cx: x, cy: y, r: 2.6, class: 'cb-handle' }, overlay);
    el('circle', { cx: x, cy: y, r: 6, class: 'cb-handle-hit', 'data-id': id, 'data-part': part }, overlay);
  }

  // The Custom art's outline and corner handles, while it's selected.
  function drawSelection() {
    overlay.textContent = '';
    const e = selected && element(selected);
    if (!e || !editing() || e.type !== 'image' || !images[e.image]) return;
    const [x, y, w, h] = artRect(e);
    el('rect', { x, y, width: w, height: h, class: 'cb-outline' }, overlay);
    handle(x, y, e.id, 'nw');
    handle(x + w, y, e.id, 'ne');
    handle(x, y + h, e.id, 'sw');
    handle(x + w, y + h, e.id, 'se');
  }

  // The card, its selection and the step's controls.
  function render() {
    drawCard();
    drawSelection();
    renderUI();
  }

  // ── Controls over the card ────────────────────────────────────────────────
  let scale = 1;                 // pixels per card point
  const pct = (v, of) => `${(v / of * 100).toFixed(3)}%`;
  // Place a control in card points (x, y the top left; w, h optional).
  function place(node, x, y, w, h) {
    node.style.left = pct(x, W);
    node.style.top = pct(y, H);
    node.style.width = w === undefined ? '' : pct(w, W);
    node.style.height = h === undefined ? '' : pct(h, H);
  }
  // A control's own height or width, in card points.
  const ptH = (node) => node.offsetHeight / scale;
  const ptW = (node) => node.offsetWidth / scale;
  function show(node, on) {
    if (node) node.classList.toggle('cb-on', !!on);
  }
  // Rebuilt only when what it shows changes.
  function rebuild(node, sig, build) {
    if (node.dataset.sig === sig) return;
    node.dataset.sig = sig;
    node.textContent = '';
    build(node);
  }

  function renderUI() {
    scale = wrap.clientWidth / W || 1;
    ui.style.fontSize = `${scale}px`;
    wrap.classList.toggle('cb-small', wrap.clientWidth < 380);
    const key = stepKey();
    ui.querySelectorAll('.cb-ctl').forEach(node => show(node, false));
    ui.dataset.editing = editingKey || '';
    renderArtBox(key);
    if (isDeck()) {
      if (key === 'layout') renderDeckLayout();
      if (key === 'text') renderDeckText();
    } else {
      if (key === 'layout') renderCustomLayout();
      if (key === 'text') renderCustomText();
    }
    if (popFor && !popFor.isConnected) closePop();
    updateChrome();
  }

  // The art box (Layout, both formats): the background art, covering the card.
  const upload = $('cb-upload'), clearArt = $('cb-remove-art');
  function renderArtBox(key) {
    const box = $('cb-art-box');
    if (key !== 'layout') return;
    let top, bottom;
    if (isDeck()) {
      const a = anchors;
      top = Math.max(a.circle.cy + a.circle.r, a.bar.h) + 0.05 * H;
      bottom = a.box.y - (design.deck.cost.length ? 0.08 : 0.035) * H;
      if (bottom - top < 0.16 * H) top = bottom - 0.16 * H;
    } else {
      top = 0.67 * H;
      bottom = 0.95 * H;
    }
    place(box, 0.08 * W, top, 0.84 * W, bottom - top);
    show(box, true);
    const has = !!images[design.background.image];
    upload.classList.toggle('is-art', has);
    const title = upload.querySelector('.bu-upload-title');
    title.textContent = has ? title.dataset.replace : title.dataset.upload;
    clearArt.classList.toggle('d-none', !has);
  }

  // ── Deck: Layout ──────────────────────────────────────────────────────────
  const deckCfg = config.deck;
  const assetUrl = (name) => (deckCfg.assets[name] || {}).url;
  function deckChange(fn) {
    return (evt) => {
      if (!isDeck()) return;
      fn(design.deck, evt);
      dirty = true;
      render();
    };
  }

  function renderDeckLayout() {
    const d = design.deck, a = anchors;
    // The suit circle, and the custom suit's colour dot at its bottom left.
    const hit = $('cb-suit-hit'), dot = $('cb-suit-dot');
    place(hit, a.circle.cx - a.circle.r, a.circle.cy - a.circle.r, 2 * a.circle.r, 2 * a.circle.r);
    show(hit, true);
    if (d.suit === 'custom') {
      const r = a.circle.r;
      place(dot, a.circle.cx - r * 0.78 - 11 / scale, a.circle.cy + r * 0.62 - 11 / scale);
      dot.style.background = CardDeck.barColor(d, deckCfg);
      show(dot, true);
    }
    // The crafting cost bar, under the top bar on the right.
    const bar = $('cb-cost-bar');
    show(bar, true);
    bar.style.left = '';
    bar.style.right = '3%';
    bar.style.top = pct(a.bar.h + 4, H);
    const full = d.cost.length >= deckCfg.limits.cost;
    bar.querySelectorAll('[data-cost]').forEach(btn => { btn.disabled = full; });
    $('cb-cost-clear').disabled = !d.cost.length;
    // A × on each cost on the card's top board.
    const marks = $('cb-cost-marks');
    show(marks, true);
    rebuild(marks, `${a.costs.map(c => [c.x, c.y, c.s].map(v => v.toFixed(2)).join()).join('|')}`, (node) => {
      a.costs.forEach((c, i) => {
        const x = xButton(`Remove ${d.cost[i]}`);
        x.style.left = pct(c.x + c.s, W);
        x.style.top = pct(c.y, H);
        x.style.transform = 'translate(-60%, -40%)';
        x.addEventListener('click', deckChange((dd) => { dd.cost.splice(i, 1); }));
        node.appendChild(x);
      });
    });
    // Instant or persistent: above the box with a cost, below it without
    // (the box sits higher then).
    const type = $('cb-type');
    show(type, true);
    type.querySelectorAll('[data-type]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.type === d.type);
      btn.setAttribute('aria-checked', btn.dataset.type === d.type);
    });
    const tw = ptW(type), th = ptH(type);
    const ty = d.cost.length ? a.box.y - th - 3 : a.box.y + a.box.h + 3;
    place(type, a.box.x + a.box.w / 2 - tw / 2, ty);
  }

  // The crafting cost bar's buttons, made once.
  if (isDeck()) {
    const bar = $('cb-cost-bar');
    for (const cost of deckCfg.costs) {
      const url = assetUrl(`cost/${cost}`);
      const btn = button('', `Add ${cost}`, url ? `<img src="${url}" alt="">` : cost[0].toUpperCase());
      btn.dataset.cost = cost;
      btn.addEventListener('click', deckChange((d) => {
        if (d.cost.length < deckCfg.limits.cost) d.cost.push(cost);
      }));
      bar.appendChild(btn);
    }
    $('cb-cost-clear').addEventListener('click', deckChange((d) => { d.cost = []; }));
    $('cb-type').querySelectorAll('[data-type]').forEach(btn =>
      btn.addEventListener('click', deckChange((d) => { d.type = btn.dataset.type; })));
    $('cb-body').querySelectorAll('[data-body]').forEach(btn =>
      btn.addEventListener('click', deckChange((d) => { d.body = btn.dataset.body; })));
    $('cb-suit-hit').addEventListener('click', (evt) => togglePop(evt.currentTarget, buildSuitPop));
    $('cb-suit-dot').addEventListener('click', (evt) => togglePop(evt.currentTarget, buildColorPop));
  }

  // The suit choices: the five suits, the custom one (once it has an image),
  // then Upload, which replaces the custom suit's image.
  function buildSuitPop(pop) {
    const d = design.deck;
    const row = document.createElement('div');
    row.className = 'bu-pick';
    for (const suit of deckCfg.suits) {
      const url = assetUrl(`suit/${suit.key}`);
      const btn = button(d.suit === suit.key ? 'selected' : '', suit.label,
                         url ? `<img src="${url}" alt="">` : suit.label[0]);
      btn.addEventListener('click', () => { closePop(); deckChange((dd) => { dd.suit = suit.key; })(); });
      row.appendChild(btn);
    }
    const own = images[d.custom.image];
    if (own) {
      const btn = button(`cb-round${d.suit === 'custom' ? ' selected' : ''}`, 'Your suit', `<img src="${own.url}" alt="">`);
      btn.addEventListener('click', () => { closePop(); deckChange((dd) => { dd.suit = 'custom'; })(); });
      row.appendChild(btn);
    }
    const up = button('', own ? 'Upload a new suit image' : 'Upload your own suit',
                      '<span class="cb-upload-choice"><i class="bi bi-upload"></i></span>');
    up.addEventListener('click', () => { closePop(); pickFile('suit'); });
    row.appendChild(up);
    pop.appendChild(row);
  }

  // The custom suit's top bar colour: the suits' colours, or any colour.
  function buildColorPop(pop) {
    const d = design.deck;
    const title = document.createElement('div');
    title.className = 'cb-pop-title';
    title.textContent = 'Top bar colour';
    const row = document.createElement('div');
    row.className = 'cb-swatches';
    const set = (color) => deckChange((dd) => { dd.custom.color = color; })();
    for (const s of deckCfg.suits) {
      const sw = button(`cb-swatch${s.color === (d.custom.color || '').toLowerCase() ? ' active' : ''}`, s.label);
      sw.style.background = s.color;
      sw.addEventListener('click', () => set(s.color));
      row.appendChild(sw);
    }
    const any = document.createElement('input');
    any.type = 'color';
    any.value = d.custom.color || '#808080';
    any.title = 'Any colour';
    any.setAttribute('aria-label', 'Any colour');
    any.addEventListener('input', () => set(any.value));
    row.appendChild(any);
    pop.append(title, row);
  }

  // ── Deck: Text ────────────────────────────────────────────────────────────
  const ADD_SIZE = 0.75;   // the add-a-reward tile, as a share of a reward's size
  const EFFECT_EXAMPLES = { instant: 'What the card does…', persistent: 'What the card does…' };

  // A field's place and face: x, top, width, height and size in card points;
  // spacing a share of the size (the layout's letter spacing).
  function setField(field, { x, top, w, h, size, face, align, spacing, color }) {
    place(field, x, top, w);
    const line = size * CardText.LEADING;
    field.style.minHeight = `${line * scale}px`;
    field.style.maxHeight = h ? `${Math.max(h, line) * scale}px` : '';
    field.style.fontSize = `${size * scale}px`;
    field.style.fontFamily = face;
    field.style.textAlign = align || 'center';
    field.style.letterSpacing = spacing ? `${spacing}em` : '';
    field.style.setProperty('--cb-ink', color || deckCfg.ink || '#1b1b1b');
    show(field, true);
  }
  // A field's text from the design, unless it's being typed in.
  function fillField(field, value, rich) {
    if (document.activeElement === field) return;
    if (rich) {
      const html = window.forgeRichText ? window.forgeRichText.htmlToEditorHtml(value || '') : '';
      if (field.dataset.value !== (value || '')) { field.innerHTML = html; field.dataset.value = value || ''; }
    } else if (field.textContent !== (value || '')) {
      field.textContent = value || '';
    }
  }

  function renderDeckText() {
    const d = design.deck, a = anchors, t = a.title;
    const effect = d.body === 'effect';
    // A field with text sits on the text the card draws. An empty one has no
    // drawn place of its own, so it's moved clear of its neighbour: an empty
    // title above the body, an empty body under the title, and both empty either
    // side of the box's middle. `gap` keeps their dashed outlines (2px out, 1.5px
    // wide) apart at any size.
    const gap = 9 / scale;
    let titleTop = t.top, bodyShift = 0, compactRow = null;
    if (t.where === 'box') {
      const titleLine = t.size * CardText.LEADING;
      const bodyTop = effect ? a.text.top : a.rewards.y;
      const bodyEmpty = effect ? a.text.empty : a.rewards.empty;
      if (t.empty && bodyEmpty) {
        titleTop = bodyTop - titleLine - gap / 2;
        bodyShift = gap / 2;
      } else if (t.empty) {
        // Over the rewards row only the title's own outline needs clearing (the
        // row has none at its top), so it sits closer.
        titleTop = bodyTop - titleLine - (effect ? gap : 2 / scale);
      } else if (bodyEmpty && effect) {
        bodyShift = Math.max(0, t.top + titleLine + gap - bodyTop);
      } else if (bodyEmpty) {
        // An empty reward row shows only its "+" and the instruction's line.
        // They go under the title, the "+" sized to the room left in the box
        // (up to its usual size), the line centred on it.
        const top = t.top + titleLine + gap;
        compactRow = { top, size: Math.max(6, Math.min(a.rewards.icon * ADD_SIZE, t.box[1] - 1 - top)) };
      }
    }

    // Effect or Reward, above the box (and above an empty title moved over it).
    const body = $('cb-body');
    show(body, true);
    body.querySelectorAll('[data-body]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.body === d.body);
      btn.setAttribute('aria-checked', btn.dataset.body === d.body);
    });
    const above = Math.min(a.box.y, t.where === 'box' ? titleTop - 2 : a.box.y);
    place(body, a.box.x + a.box.w / 2 - ptW(body) / 2, above - ptH(body) - 3);

    // The title: in the top bar without a cost, at the top of the box with one.
    const title = $('cb-deck-title');
    if (t.where === 'bar') {
      setField(title, { x: t.left, top: t.baseline - CardText.ASCENT * t.size, w: t.right - t.left, size: t.size,
                        face: 'cb-luminari', align: 'right', spacing: t.spacing });
    } else {
      setField(title, { x: t.x, top: titleTop, w: t.w, size: t.size, face: 'cb-luminari', spacing: t.spacing });
    }
    fillField(title, d.title);

    const text = $('cb-deck-text'), instr = $('cb-deck-instruction'), marks = $('cb-reward-marks');
    if (effect) {
      const x = a.text;
      text.dataset.placeholder = EFFECT_EXAMPLES[d.type];
      setField(text, { x: x.x, top: x.top + bodyShift, w: x.w, h: x.h, size: x.size, face: 'cb-baskerville' });
      fillField(text, d.text, true);
    } else {
      // An empty row (no rewards, no instruction) moves clear with its "+".
      let r = a.rewards;
      if (bodyShift) {
        r = { ...r, y: r.y + bodyShift, instruction: { ...r.instruction, top: r.instruction.top + bodyShift } };
      } else if (compactRow) {
        const line = r.instruction.size * CardText.LEADING;
        r = { ...r, add: compactRow,
              instruction: { ...r.instruction, top: compactRow.top + (compactRow.size - line) / 2 } };
      }
      setField(instr, { x: r.instruction.x, top: r.instruction.top, w: r.instruction.w, size: r.instruction.size,
                        face: 'cb-baskerville', align: 'left' });
      fillField(instr, d.instruction);
      show(marks, true);
      renderRewardMarks(marks, r);
    }
    const over = $('cb-overflow');
    over.hidden = !deckOverflow;
    if (deckOverflow) {
      show(over, true);
      place(over, a.box.x + a.box.w - ptW(over) - 2, a.box.y + a.box.h - ptH(over) / 2);
    }
  }

  // Each reward's ×, victory points' arrows, and the "+" (where the rewards go,
  // or before a lone one).
  function renderRewardMarks(marks, r) {
    const d = design.deck;
    const sig = JSON.stringify([d.rewards, r.items.map(i => [i.x, i.y, i.s].map(v => v.toFixed(2))), r.y.toFixed(2),
                                r.cx.toFixed(2), r.instruction.x.toFixed(2), scale.toFixed(2), r.add || null]);
    rebuild(marks, sig, (node) => {
      r.items.forEach((it) => {
        const reward = d.rewards[it.index];
        const x = xButton('Remove this reward');
        x.style.left = pct(it.x + it.s, W);
        x.style.top = pct(it.y, H);
        x.style.transform = 'translate(-60%, -40%)';
        x.addEventListener('click', deckChange((dd) => { dd.rewards.splice(it.index, 1); }));
        node.appendChild(x);
        if (reward && reward.kind === 'vp') {
          // From -9 to +9, skipping 0 (a reward of nothing).
          const steps = document.createElement('div');
          steps.className = 'cb-vp-steps';
          const stepBtn = (delta, label, icon) => {
            const b = button('', label, `<i class="bi bi-caret-${icon}-fill"></i>`);
            const next = reward.value + delta + (reward.value + delta === 0 ? delta : 0);
            b.disabled = next < deckCfg.limits.vp_min || next > deckCfg.limits.vp_max;
            b.addEventListener('click', deckChange((dd) => { dd.rewards[it.index].value = next; }));
            return b;
          };
          steps.append(stepBtn(1, 'More victory points', 'up'), stepBtn(-1, 'Fewer victory points', 'down'));
          steps.style.left = pct(it.x, W);
          steps.style.top = pct(it.y + it.s / 2, H);
          steps.style.transform = 'translate(-85%, -50%)';
          node.appendChild(steps);
        }
      });
      if (d.rewards.length < deckCfg.limits.rewards) {
        // An empty reward slot: a tile the size of a reward, before the first
        // reward (or, with none yet, before the instruction), a reward's gap
        // away, and clear of the victory points' arrows when they come first.
        const add = button('cb-add', 'Add a reward', '<i class="bi bi-plus-lg"></i>');
        const first = r.items[0];
        const slot = first ? first.s : r.icon;
        // A little smaller than a reward, centred on the row (or as fitted, r.add).
        const size = r.add ? r.add.size : slot * ADD_SIZE;
        const gap = deckCfg.layout.rewards.gap * W;
        const arrows = first && (d.rewards[first.index] || {}).kind === 'vp' ? 22 / scale : 0;
        const right = (first ? first.x : r.instruction.x) - gap - arrows;
        place(add, right - size, r.add ? r.add.top : (first ? first.y : r.y) + (slot - size) / 2, size, size);
        add.addEventListener('click', (evt) => togglePop(evt.currentTarget, buildRewardPop));
        node.appendChild(add);
      }
    });
  }

  // The rewards to add: the items, victory points, a card, or your own image.
  function buildRewardPop(pop) {
    const row = document.createElement('div');
    row.className = 'bu-pick';
    const add = (reward) => () => {
      closePop();
      // A new reward goes first: drawn on the left, by the add button.
      deckChange((d) => { if (d.rewards.length < deckCfg.limits.rewards) d.rewards.unshift(reward); })();
    };
    const vpArt = assetUrl('reward/vp') ? 'reward/vp' : 'reward/vp/1';
    const choices = [
      ...deckCfg.items.map(item => ({ label: item, art: `reward/item/${item}`, reward: { kind: 'item', item } })),
      { label: 'Victory points', art: vpArt, reward: { kind: 'vp', value: 1 } },
      { label: 'Draw a card', art: 'reward/card', reward: { kind: 'card' } },
    ];
    for (const c of choices) {
      const url = assetUrl(c.art);
      const btn = button('selected', c.label, url ? `<img src="${url}" alt="">` : c.label[0]);
      btn.addEventListener('click', add(c.reward));
      row.appendChild(btn);
    }
    const own = button('', 'Your own image', '<span class="cb-upload-choice"><i class="bi bi-upload"></i></span>');
    own.addEventListener('click', () => { closePop(); pickFile('reward'); });
    row.appendChild(own);
    pop.appendChild(row);
  }

  // ── Custom: Layout and Text ───────────────────────────────────────────────
  function renderCustomLayout() {
    const art = artEl(), x = $('cb-art-x');
    if (art && images[art.image]) {
      const [ax, ay, aw] = artRect(art);
      x.style.left = pct(ax + aw, W);
      x.style.top = pct(ay, H);
      x.style.width = '';
      show(x, true);
    }
  }

  function renderCustomText() {
    const t = titleEl();
    if (!t) return;
    const size = t._fitted || t.size;
    const field = $('cb-title-field');
    const top = t.y * H - CardText.ASCENT * size;
    setField(field, { x: W * LIMITS.title_margin, top, w: W * (1 - 2 * LIMITS.title_margin), size,
                      face: FONT_FAMILY[t.font] || FONT_FAMILY.Luminari, color: t.color });
    fillField(field, t.text);
    // Its bar (font, colour, size) above it, or below when there's no room.
    const bar = $('cb-title-bar');
    show(bar, true);
    bar.querySelectorAll('[data-font]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.font === t.font);
      btn.setAttribute('aria-checked', btn.dataset.font === t.font);
    });
    bar.querySelectorAll('.cb-swatch').forEach(sw =>
      sw.classList.toggle('active', sw.dataset.color === (t.color || '').toLowerCase()));
    if (document.activeElement !== $('cb-title-color')) $('cb-title-color').value = t.color;
    const fitted = t._fitted !== undefined && t._fitted < t.size - 0.05;
    $('cb-title-size-out').textContent = fitted ? `${t.size} → ${t._fitted.toFixed(1)}` : `${t.size} pt`;
    const bw = ptW(bar), bh = ptH(bar);
    let by = top - bh - 6;
    if (by < 2) by = top + size * CardText.LEADING + 6;
    place(bar, clamp(W / 2 - bw / 2, 2, W - bw - 2), by);
    // The grip, to the field's left.
    const grip = $('cb-title-grip');
    show(grip, true);
    place(grip, W * LIMITS.title_margin - ptW(grip) - 3, top + size * CardText.LEADING / 2 - ptH(grip) / 2);
  }

  function titleChange(fn) {
    return (evt) => {
      const t = titleEl();
      if (!t) return;
      fn(t, evt);
      dirty = true;
      render();
    };
  }
  if (!isDeck()) {
    const bar = $('cb-title-bar');
    bar.querySelectorAll('[data-font]').forEach(btn =>
      btn.addEventListener('click', titleChange((t) => { t.font = btn.dataset.font; })));
    const colors = $('cb-title-colors'), picker = $('cb-title-color');
    for (const { color, label } of config.swatches.title) {
      const sw = button('cb-swatch', label);
      sw.dataset.color = color.toLowerCase();
      sw.style.background = color;
      sw.addEventListener('click', titleChange((t) => { t.color = color; }));
      colors.insertBefore(sw, picker);
    }
    picker.addEventListener('input', titleChange((t) => { t.color = picker.value; }));
    $('cb-title-smaller').addEventListener('click', titleChange((t) => { t.size = clamp(t.size - 0.5, LIMITS.size_min, LIMITS.size_max); }));
    $('cb-title-bigger').addEventListener('click', titleChange((t) => { t.size = clamp(t.size + 0.5, LIMITS.size_min, LIMITS.size_max); }));
    // The grip moves the title up or down.
    const grip = $('cb-title-grip');
    grip.addEventListener('pointerdown', (evt) => {
      const t = titleEl();
      if (!t) return;
      drag = { part: 'title', start: pointer(evt), y: t.y };
      grip.setPointerCapture(evt.pointerId);
      evt.preventDefault();
    });
    grip.addEventListener('pointermove', (evt) => {
      if (!drag || drag.part !== 'title') return;
      const t = titleEl();
      t.y = round4(clamp(drag.y + (pointer(evt).y - drag.start.y) / H, 0.04, 0.99));
      dirty = true;
      render();
    });
    const endGrip = (evt) => {
      if (drag && drag.part === 'title') drag = null;
      if (grip.hasPointerCapture(evt.pointerId)) grip.releasePointerCapture(evt.pointerId);
    };
    grip.addEventListener('pointerup', endGrip);
    grip.addEventListener('pointercancel', endGrip);
    grip.addEventListener('keydown', (evt) => {
      const d = { ArrowUp: -1, ArrowDown: 1 }[evt.key];
      if (!d) return;
      evt.preventDefault();
      titleChange((t) => { t.y = round4(clamp(t.y + d * NUDGE, 0.04, 0.99)); })();
    });
    $('cb-art-x').addEventListener('click', () => { const art = artEl(); if (art) removeImage(art.id); });
  }

  // ── Text fields typed on the card ─────────────────────────────────────────
  // The inline icons: the Forge picker's, and (a Forge faction's card) the
  // faction's own custom icons, first, by their names.
  const inlineIcons = {}, iconLabels = {};
  for (const [key, icon] of Object.entries((config.deck && config.deck.inline_icons) || {})) {
    inlineIcons[key] = icon.url;
    iconLabels[key] = icon.label || key;
  }
  const textEditor = window.CardTextEditor
    ? CardTextEditor.create({ host: stage, icons: inlineIcons, order: (config.deck && config.deck.inline_keywords) || [],
                              labels: iconLabels })
    : null;
  function wireField(field, keyName, opts, apply) {
    if (!field || !textEditor) return;
    textEditor.attach(field, {
      ...opts,
      onInput: (value) => {
        apply(value);
        if (opts.rich) field.dataset.value = value;
        dirty = true;
        drawCard();
        renderUI();
      },
    });
    field.addEventListener('focus', () => { editingKey = keyName; closePop(); drawCard(); renderUI(); });
    field.addEventListener('blur', () => { if (editingKey === keyName) editingKey = null; drawCard(); renderUI(); });
  }
  if (isDeck()) {
    wireField($('cb-deck-title'), 'deck-title', { single: true, maxLength: deckCfg.limits.title },
              (v) => { design.deck.title = v; });
    // Its toolbar takes the Effect / Reward switch's place while it's typed in.
    wireField($('cb-deck-text'), 'deck-text', { rich: true, toolbarAt: () => $('cb-body') },
              (v) => { design.deck.text = v; });
    wireField($('cb-deck-instruction'), 'deck-instruction', { single: true, maxLength: deckCfg.limits.instruction },
              (v) => { design.deck.instruction = v; });
  } else {
    wireField($('cb-title-field'), 'custom-title', { single: true, maxLength: LIMITS.text },
              (v) => { const t = titleEl(); if (t) t.text = v; });
  }

  // ── Popover (one at a time) ───────────────────────────────────────────────
  const pop = $('cb-pop');
  let popFor = null;
  function closePop() {
    if (!popFor) return;
    popFor.setAttribute('aria-expanded', 'false');
    popFor = null;
    pop.classList.remove('show');
  }
  function togglePop(target, build) {
    if (popFor === target) { closePop(); return; }
    closePop();
    pop.textContent = '';
    build(pop);
    popFor = target;
    target.setAttribute('aria-expanded', 'true');
    // Under the control (above it when there's no room below), arrow at it.
    const s = stage.getBoundingClientRect(), r = target.getBoundingClientRect();
    pop.style.left = '0px';
    pop.style.top = '0px';
    const pw = pop.offsetWidth, ph = pop.offsetHeight;
    const cx = r.left - s.left + r.width / 2;
    const left = clamp(cx - pw / 2, 4, Math.max(4, s.width - pw - 4));
    const below = r.bottom - s.top + ph + 12 < s.height + 40 || r.top - s.top < ph + 12;
    pop.style.left = `${left}px`;
    pop.style.top = `${below ? r.bottom - s.top + 10 : r.top - s.top - ph - 10}px`;
    pop.classList.toggle('below', below);
    pop.style.setProperty('--bu-arrow-x', `${clamp(cx - left, 14, pw - 14)}px`);
    pop.classList.add('show');
  }
  document.addEventListener('pointerdown', (evt) => {
    if (popFor && !pop.contains(evt.target) && !popFor.contains(evt.target)) closePop();
  });

  // ── The page around the card ──────────────────────────────────────────────
  function updateChrome() {
    const s = STEPS[step];
    $('cb-heading').textContent = s.heading;
    document.querySelectorAll('#cb-progress [data-step]').forEach(btn => {
      const i = Number(btn.dataset.step);
      btn.classList.toggle('active', i === step);
      btn.classList.toggle('done', visited.has(i) && i !== step);
      if (i === step) btn.setAttribute('aria-current', 'step'); else btn.removeAttribute('aria-current');
    });
    $('cb-back').style.visibility = step > 0 ? 'visible' : 'hidden';
    const last = step === STEPS.length - 1;
    $('cb-next').hidden = last;
    $('cb-save').hidden = !last;   // saving finishes the card: only on the last step
    builder.classList.toggle('cb-reviewing', s.key === 'review');
    $('cb-stage-hint').textContent = s.hint;
    if (stepBar) { stepBar.fit(); stepBar.place(); }
  }

  function alertBox(kind, lines) {
    const box = $('cb-alert');
    box.textContent = '';
    if (!lines || !lines.length) return;
    const div = document.createElement('div');
    div.className = `alert alert-${kind} py-2 small`;
    for (const line of lines) {
      const p = document.createElement('div');
      p.textContent = line;
      div.appendChild(p);
    }
    box.appendChild(div);
  }

  // Review shows the card's image as it was when the page opened beside the
  // preview. Uploads redraw (and replace) the stored image as you go, so the
  // original is fetched now and kept in memory.
  (function loadOldImage() {
    const img = $('cb-old-img'), empty = $('cb-old-empty');
    const showOld = (url) => { img.hidden = !url; empty.hidden = !!url; if (url) img.src = url; };
    showOld(null);
    if (!config.front_url) return;
    fetch(config.front_url, { credentials: 'same-origin' })
      .then(r => (r.ok ? r.blob() : Promise.reject()))
      .then(blob => showOld(URL.createObjectURL(blob)), () => showOld(config.front_url));
  })();

  // ── Step cards: each step's explanation ───────────────────────────────────
  const card = $('cb-step-card'), cardOk = $('cb-card-ok');
  const introduced = new Set();
  let cardReturn = null;

  // The step card's box centred on el (the builder), not the window: the
  // page's content column sits off the window's middle. Kept on screen.
  function centreCardOn(cardEl, el) {
    const box = cardEl.firstElementChild, r = el.getBoundingClientRect();
    const room = Math.max(0, (window.innerWidth - box.offsetWidth) / 2 - 16);
    const dx = (r.left + r.width / 2) - window.innerWidth / 2;
    cardEl.style.setProperty('--bu-dx', `${Math.max(-room, Math.min(room, dx))}px`);
  }
  function openCard() {
    const s = STEPS[step];
    $('cb-card-heading').textContent = s.heading;
    $('cb-card-hint').textContent = s.info;
    cardReturn = document.activeElement;
    centreCardOn(card, builder);
    card.classList.add('show');
    card.setAttribute('aria-hidden', 'false');
    cardOk.focus({ preventScroll: true });
  }
  function closeCard() {
    card.classList.remove('show');
    card.setAttribute('aria-hidden', 'true');
    if (cardReturn && document.body.contains(cardReturn)) cardReturn.focus({ preventScroll: true });
    cardReturn = null;
  }
  // A step's card opens by itself on its first visit, until the user's first
  // saved card (config.show_intros); the "i" button always opens it.
  function introduceStep() {
    if (!config.show_intros || introduced.has(step)) return;
    introduced.add(step);
    openCard();
  }
  cardOk.addEventListener('click', closeCard);
  card.addEventListener('click', (evt) => { if (evt.target === card) closeCard(); });
  $('cb-info').addEventListener('click', openCard);

  // ── Steps ─────────────────────────────────────────────────────────────────
  function goTo(n) {
    step = clamp(n, 0, STEPS.length - 1);
    visited.add(step);
    if (!editing()) selected = null;
    if (document.activeElement && ui.contains(document.activeElement)) document.activeElement.blur();
    closePop();
    alertBox(null, []);
    render();
    introduceStep();
  }
  const stepBar = StepProgress.create({
    bar: $('cb-progress'),
    thumb: $('cb-progress-thumb'),
    steps: STEPS,
    slots: STEPS.length,
    prefix: 'cb',
    current: () => step,
    onSelect: (i) => { if (i !== step) goTo(i); },
  });
  $('cb-back').addEventListener('click', () => goTo(step - 1));
  $('cb-next').addEventListener('click', () => goTo(step + 1));

  // ── Selecting and dragging the Custom art ─────────────────────────────────
  svg.addEventListener('pointerdown', (evt) => {
    if (evt.button > 0 || !editing()) return;
    const target = evt.target.closest('[data-id]');
    const e = target && element(target.dataset.id);
    if (!e || e.type !== 'image') {
      if (selected) { selected = null; render(); }
      return;
    }
    const changed = selected !== e.id;
    selected = e.id;
    drag = { id: e.id, part: target.dataset.part || 'body', start: pointer(evt), orig: { ...e }, rect: artRect(e), moved: false };
    svg.setPointerCapture(evt.pointerId);
    evt.preventDefault();
    if (changed) render();
  });

  svg.addEventListener('pointermove', (evt) => {
    if (!drag || !drag.id) return;
    const e = element(drag.id);
    if (!e) return;
    const p = pointer(evt);
    const dx = p.x - drag.start.x, dy = p.y - drag.start.y;
    if (!drag.moved && Math.hypot(dx, dy) < 0.5) return;
    if (!images[e.image]) return;   // the empty frame only opens the file picker
    drag.moved = true;
    const o = drag.orig;
    if (drag.part === 'body') {
      e.x = o.x + dx / W;
      e.y = o.y + dy / H;
    } else {
      // A corner: shape kept, the opposite corner stays put. Whichever axis
      // the pointer moved further along sets the size, so the corner follows it
      // (the FactionSheet's character images resize the same way).
      const [x, y, w, h] = drag.rect;
      const part = drag.part;
      const dw = part.includes('e') ? dx : -dx;
      const dh = part.includes('s') ? dy : -dy;
      const width = Math.abs(dw) >= Math.abs(dh) ? w + dw : (h + dh) * (w / h);
      const nw = clamp(width, LIMITS.art_min_w * W, LIMITS.art_max_w * W);
      const nh = nw * (h / w);
      e.w = nw / W;
      e.x = (part.includes('w') ? x + w - nw : x) / W;
      e.y = (part.includes('n') ? y + h - nh : y) / H;
    }
    clampArt(e);
    dirty = true;
    render();
  });

  function endDrag(evt) {
    if (!drag || !drag.id) return;
    const { moved, id } = drag;
    drag = null;
    if (svg.hasPointerCapture(evt.pointerId)) svg.releasePointerCapture(evt.pointerId);
    const e = element(id);
    // A click on the empty frame uploads the art.
    if (!moved && e && !images[e.image]) pickFile(e.id);
    if (moved) render();
  }
  svg.addEventListener('pointerup', endDrag);
  svg.addEventListener('pointercancel', endDrag);

  document.addEventListener('keydown', (evt) => {
    if (evt.key === 'Escape' && popFor) {
      const back = popFor;
      closePop();
      back.focus();
      return;
    }
    if (!editing() || !selected) return;
    if (evt.target.closest('input, select, textarea, [contenteditable="true"]')) return;
    const e = element(selected);
    if (!e) return;
    if (evt.key === 'Escape') { selected = null; render(); return; }
    const d = { ArrowUp: [0, -1], ArrowDown: [0, 1], ArrowLeft: [-1, 0], ArrowRight: [1, 0] }[evt.key];
    if (!d) return;
    evt.preventDefault();
    e.x += d[0] * NUDGE;
    e.y += d[1] * NUDGE;
    clampArt(e);
    dirty = true;
    render();
  });

  // ── Image slots ───────────────────────────────────────────────────────────
  // 'background', the Custom art's id, and a Deck card's custom suit image
  // ('suit') and image rewards ('reward': each upload adds one).
  function slotKey(slot) {
    if (slot === 'background') return design.background.image;
    if (slot === 'suit') return isDeck() ? design.deck.custom.image : null;
    const e = element(slot);
    return e ? e.image : null;
  }
  // Puts an image in a slot (the server has already committed the same).
  function setSlot(slot, key) {
    if (slot === 'background') {
      design.background.image = key;
    } else if (slot === 'suit') {
      if (!isDeck()) return;
      design.deck.custom.image = key;
      if (key) design.deck.suit = 'custom';
    } else if (slot === 'reward') {
      if (isDeck() && key) design.deck.rewards.unshift({ kind: 'image', image: key });   // first, as the server put it
    } else {
      const e = element(slot);
      if (!e) return;
      e.image = key;   // keeps its place and width; its height follows the new image
      if (key) { clampArt(e); selected = e.id; }
    }
  }
  function pickFile(target) {
    uploadTarget = target;
    $('cb-file').click();
  }
  upload.addEventListener('click', () => pickFile('background'));
  clearArt.addEventListener('click', () => removeImage('background'));

  // ── Requests ──────────────────────────────────────────────────────────────
  // Saves, uploads and removals each commit the whole design on the server
  // (card_builder_http._commit), so they run one at a time, each sending the
  // design as it is when its turn comes: an upload in flight can't then be
  // undone by a save sent with an older design.
  function csrfToken() {
    const input = document.querySelector('.cb-builder input[name=csrfmiddlewaretoken]');
    return input ? input.value : '';
  }
  // The JSON headers make the Forge's permission check answer 403, not a redirect.
  function request(url, body, isJson) {
    const headers = { 'X-CSRFToken': csrfToken(), 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json' };
    if (isJson) headers['Content-Type'] = 'application/json';
    return fetch(url, { method: 'POST', headers, body, credentials: 'same-origin' })
      .then(resp => resp.json().catch(() => ({ errors: [`The server answered ${resp.status}.`] }))
        .then(data => ({ ok: resp.ok, status: resp.status, data })));
  }
  let queue = Promise.resolve();
  function enqueue(task) {
    const run = queue.then(task, task);
    queue = run.catch(() => {});
    return run;
  }
  function payloadDesign() {
    const copy = JSON.parse(JSON.stringify(design));
    copy.elements.forEach(e => { delete e._fitted; });
    return copy;
  }
  // Send a commit: the design goes as it is now. Edits made while it's away keep
  // the page marked unsaved.
  function commit(url, body, isJson) {
    const changed = dirty;
    dirty = false;
    return request(url, body, isJson).then(result => {
      const { ok, data } = result;
      if (!ok && !data.saved) dirty = dirty || changed;
      const title = $('cb-page-title');
      if (title && data.name) title.textContent = data.name;
      return result;
    }, (err) => {
      dirty = dirty || changed;
      throw err;
    });
  }
  function slotForm(slot) {
    const form = new FormData();
    form.append('slot', slot);
    form.append('design', JSON.stringify(payloadDesign()));
    return form;
  }

  function uploadFile(file, target) {
    if (!file || !target) return;
    if (!file.type.startsWith('image/')) { alertBox('warning', ["That file isn't an image."]); return; }
    if (file.size > LIMITS.upload_mb * 1024 * 1024) {
      alertBox('warning', [`Images must be under ${LIMITS.upload_mb} MB.`]);
      return;
    }
    wrap.classList.add('cb-uploading');
    alertBox('info', ['Uploading…']);
    enqueue(() => {
      const form = slotForm(target);
      form.append('image', file);
      return commit(config.upload_url, form, false).then(({ ok, data }) => {
        if (!ok || !data.ok) {
          alertBox('danger', [data.error || (data.errors || ['The upload failed.'])[0]]);
          return;
        }
        images[data.image.key] = data.image;
        setSlot(target, data.image.key);
        alertBox(null, []);
        render();
      });
    }).catch(() => alertBox('danger', ["The upload didn't reach the server: check your connection."]))
      .finally(() => wrap.classList.remove('cb-uploading'));
  }
  function removeImage(slot) {
    if (!slot || !slotKey(slot)) return;
    enqueue(() => commit(config.remove_url, slotForm(slot), false).then(({ ok, data }) => {
      if (!ok || !data.ok) {
        alertBox('danger', [data.error || (data.errors || ['The image could not be removed.'])[0]]);
        return;
      }
      setSlot(slot, null);
      render();
    })).catch(() => alertBox('danger', ["The request didn't reach the server: check your connection."]));
  }
  $('cb-file').addEventListener('change', (evt) => {
    uploadFile(evt.target.files[0], uploadTarget);
    evt.target.value = '';
  });

  // Drop an image on the card (Layout): on the art box it's the card's art; a
  // Custom card's placed art takes it anywhere else.
  wrap.addEventListener('dragover', (evt) => {
    if (stepKey() !== 'layout') return;
    evt.preventDefault();
    const onBox = !!evt.target.closest('#cb-art-box');
    upload.classList.toggle('is-drop', onBox || isDeck());
    wrap.classList.toggle('cb-dropping', !onBox && !isDeck());
  });
  wrap.addEventListener('dragleave', (evt) => {
    if (wrap.contains(evt.relatedTarget)) return;
    upload.classList.remove('is-drop');
    wrap.classList.remove('cb-dropping');
  });
  wrap.addEventListener('drop', (evt) => {
    upload.classList.remove('is-drop');
    wrap.classList.remove('cb-dropping');
    if (stepKey() !== 'layout') return;
    evt.preventDefault();
    const onBox = !!evt.target.closest('#cb-art-box');
    const target = onBox || isDeck() ? 'background' : (artEl() && artEl().id);
    uploadFile(evt.dataTransfer.files[0], target);
  });

  // ── Saving ────────────────────────────────────────────────────────────────
  const saveBtn = $('cb-save');
  // Saving finishes: the card's page (config.done_url) once it's rendered.
  let leaving = false;
  function save() {
    if (saving) return;
    saving = true;
    saveBtn.disabled = true;
    saveBtn.querySelector('span').textContent = 'Saving…';
    enqueue(() => commit(config.save_url, JSON.stringify({ design: payloadDesign() }), true).then(({ data }) => {
      if (!data.saved) {
        alertBox('danger', data.errors || ['The card could not be saved.']);
        return;
      }
      if (!data.rendered) {   // busy: the design is kept, the image isn't redrawn yet
        alertBox('warning', [data.message]);
        return;
      }
      dirty = false;
      leaving = true;
      saveBtn.querySelector('span').textContent = 'Saved';
      window.location.href = config.done_url;
    })).catch(() => {
      alertBox('danger', ["The save didn't reach the server: check your connection and try again."]);
    }).finally(() => {
      if (leaving) return;   // the button stays as it is while the page goes
      saving = false;
      saveBtn.disabled = false;
      saveBtn.querySelector('span').textContent = 'Save';
    });
  }
  saveBtn.addEventListener('click', () => save());

  window.addEventListener('beforeunload', (evt) => {
    if (!dirty) return;
    evt.preventDefault();
    evt.returnValue = '';
  });

  // ── Start ─────────────────────────────────────────────────────────────────
  if (config.deck) CardText.setIcons(config.deck.inline_icons);   // before anything lays text out
  if (config.notice) alertBox('warning', [config.notice]);
  render();
  introduceStep();
  // The card's controls follow its size.
  if (window.ResizeObserver) new ResizeObserver(() => renderUI()).observe(wrap);
  // The title's fit is measured in its font, which may load after the first draw.
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => render());
  // Wrapped text is measured in its faces: lay it out again once they're in.
  CardText.ready().then(() => render());
})();
