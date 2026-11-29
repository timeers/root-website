/* Card Builder: lay out a card's front (includes/card_builder.html).

   The card is drawn live as SVG from `design` (the JSON the server stores on the
   card: the_keep/services/card_builder.py has its shape). The SVG's viewBox is
   the card in points (180 x 249.12), the same units the server draws in, and
   artRect, coverRect and fittedSize mirror the server's art_rect, cover_rect and
   fitted_size: change them in both places. Save sends the design; the server
   cleans it, renders the real front (ReportLab) and stores it.

   The card's SVG nodes are made once and then only updated, so dragging never
   reloads an image (no flicker). Art is placed whole, like a FactionSheet's
   character images: drag it to move it, drag a corner to scale it (its shape
   kept); the card's edge trims whatever hangs off.

   Each image slot (background, art) holds one image, changed on the server at
   once: an upload (upload_url) puts the image in the card's saved design and
   deletes the one it replaces; Remove (remove_url) empties the slot. So a reload
   shows what's in each slot, and only those images are stored. */
(function () {
  'use strict';

  const configEl = document.getElementById('card-builder-config');
  if (!configEl) return;
  const config = JSON.parse(configEl.textContent);
  const W = config.card.w, H = config.card.h;
  const LIMITS = config.limits;
  const SVGNS = 'http://www.w3.org/2000/svg';
  const FONT_FAMILY = { 'Luminari': 'cb-luminari', 'Baskerville': 'cb-baskerville', 'Baskerville-Bold': 'cb-baskerville-bold' };
  const ART_DEFAULT = { x: 0.08, y: 0.16, w: 0.84 };   // card_builder._custom_elements
  const ART_KEEP_ON = 0.05;     // art can hang off the card, but this much stays on
  const NUDGE = 0.005;          // arrow keys, card fraction

  let design = JSON.parse(JSON.stringify(config.design));
  if (config.locked_format) design.format = config.locked_format;
  const images = {};
  config.images.forEach(img => { images[img.key] = img; });
  let frontUrl = config.front_url;

  let selected = null;          // an element id
  let drag = null;
  let dirty = false;
  let saving = false;
  let uploadTarget = null;      // 'background' | an image element id: where the next upload goes

  // Steps. Format comes first and decides the rest (card_builder.FORMATS
  // `steps`): until Next locks a format in, the track shows only Format, with
  // the rest of it empty. A caller can fix the format (config.locked_format),
  // which leaves Format out.
  const STEP_INFO = {
    format: { name: 'Format', heading: 'Choose a format',
              hint: 'The kind of card this is. It decides the steps that follow.' },
    background: { name: 'Background', heading: 'Background',
                  hint: 'A colour or an image to fill the card behind everything else.' },
    content: { name: 'Title & Art', short: 'Title', heading: 'Title & Art',
               hint: 'Name the card and add art. Drag them on the card to place them.' },
    card: { name: 'Card', heading: 'Suit and kind',
            hint: "The card's suit, what kind of card it is, and the colour of its top bar." },
    text: { name: 'Text', heading: 'Text',
            hint: "What the card says. Long text shrinks to fit its box." },
    review: { name: 'Review', heading: 'Review and save',
              hint: "Save to render the card's image. You can come back and change it any time." },
  };
  const formatInfo = (key) => config.formats.find(f => f.key === key);
  // A format's steps: its own list, or (Deck) the list for the card's kind.
  function formatSteps(key) {
    const f = formatInfo(key) || {};
    if (f.steps_by_kind) return f.steps_by_kind[(design.deck || {}).kind] || Object.values(f.steps_by_kind)[0];
    return f.steps || [];
  }
  // Room on the track for the longest format's steps, so it doesn't jump when
  // a format's steps fill it in.
  const MAX_SLOTS = 1 + Math.max(1, ...config.formats.map(f =>
    Math.max((f.steps || []).length, ...Object.values(f.steps_by_kind || {}).map(l => l.length))));
  let chosenFormat = config.locked_format || design.format || null;   // picked on the Format step
  let STEPS = [];
  function stepList() {
    const after = (key) => formatSteps(key).map(k =>
      ({ key: k, ...STEP_INFO[k], ...(((formatInfo(key) || {}).labels || {})[k] || {}) }));
    if (config.locked_format) return after(config.locked_format);
    const format = { key: 'format', ...STEP_INFO.format };
    // The rest only once Next has locked in the format now chosen.
    return design.format && chosenFormat === design.format ? [format, ...after(design.format)] : [format];
  }
  STEPS = stepList();
  // A card that has its format already opens on the step after it.
  let step = STEPS.length > 1 && !config.locked_format ? 1 : 0;
  const editing = () => STEPS[step] && STEPS[step].key === 'content';   // things on the card can be selected and dragged
  const visited = new Set([0, step]);

  const $ = (id) => document.getElementById(id);
  const svg = $('cb-svg'), content = $('cb-content'), overlay = $('cb-overlay');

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

  // Mirrors card_builder.art_rect: [x, y, w, h] in points, height from the
  // image's shape (the empty frame's shape when there's no image yet).
  function artRect(e) {
    const img = images[e.image];
    const aspect = img ? img.height / img.width : LIMITS.art_placeholder_aspect;
    const w = e.w * W;
    return [e.x * W, e.y * H, w, w * aspect];
  }
  // Mirrors card_builder.cover_rect: the background image, covering the card.
  // It overhangs on one axis only, and `offset` (0-1) places it along that axis.
  function coverRect(iw, ih, offset) {
    const scale = Math.max(W / iw, H / ih);
    const dw = iw * scale, dh = ih * scale;
    return [(W - dw) * offset, (H - dh) * offset, dw, dh];
  }
  // The axis the background image can slide along, and how far (points):
  // {axis: 'x' | 'y', spare} or null when it fits the card exactly (or there's none).
  function bgSlide() {
    const bg = images[design.background.image];
    if (!bg) return null;
    const [, , dw, dh] = coverRect(bg.width, bg.height, 0.5);
    if (dw - W > 0.5) return { axis: 'x', spare: dw - W };
    if (dh - H > 0.5) return { axis: 'y', spare: dh - H };
    return null;
  }
  const onBackgroundStep = () => STEPS[step] && STEPS[step].key === 'background';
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
  const isDeck = () => design.format === 'deck' && !!design.deck;
  let deckOverflow = false;     // the card's text is too long for its box (card_text overflow)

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
      label.textContent = 'Art: upload or drop an image';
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
      const empty = !e.text;
      node.root.style.display = empty && !editing() ? 'none' : '';
      setAttrs(node.root, {
        x: W / 2, y: e.y * H, fill: e.color, 'font-size': e.size,
        'font-family': FONT_FAMILY[e.font] || FONT_FAMILY.Luminari,
        class: `cb-text${empty ? ' cb-empty-text' : ''}`,
      });
      const text = empty ? 'Card title' : e.text;
      if (node.root.textContent !== text) node.root.textContent = text;
      e._fitted = fittedSize(node.root, e.size);
      setAttrs(node.root, { 'font-size': e._fitted });
    }
  }

  function drawCard() {
    setAttrs(bgRect, { fill: design.background.color });
    const bg = images[design.background.image];
    placeImage(bgImage, bg, bg && coverRect(bg.width, bg.height, design.background.offset ?? 0.5));
    // On the background step the whole card slides the background image.
    const slide = onBackgroundStep() && bgSlide();
    svg.classList.toggle('cb-slide-x', !!slide && slide.axis === 'x');
    svg.classList.toggle('cb-slide-y', !!slide && slide.axis === 'y');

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
      deckOverflow = pieces.some(p => p.t === 'para' && p.laid.overflow);
      deckRenderer.render(pieces, images);
    } else {
      deckOverflow = false;
      deckRenderer.clear();
    }
  }

  function handle(x, y, id, part) {
    el('circle', { cx: x, cy: y, r: 2.6, class: 'cb-handle' }, overlay);
    el('circle', { cx: x, cy: y, r: 6, class: 'cb-handle-hit', 'data-id': id, 'data-part': part }, overlay);
  }

  function drawSelection() {
    overlay.textContent = '';
    const e = selected && element(selected);
    if (!e || !editing()) return;
    if (e.type === 'image') {
      const [x, y, w, h] = artRect(e);
      el('rect', { x, y, width: w, height: h, class: 'cb-outline' }, overlay);
      handle(x, y, e.id, 'nw');
      handle(x + w, y, e.id, 'ne');
      handle(x, y + h, e.id, 'sw');
      handle(x + w, y + h, e.id, 'se');
    } else if (e.type === 'text') {
      const node = nodes[e.id] && nodes[e.id].root;
      if (!node) return;
      const b = node.getBBox();
      const pad = 1.5;
      el('rect', { x: b.x - pad, y: b.y - pad, width: b.width + 2 * pad, height: b.height + 2 * pad,
                   class: 'cb-outline' }, overlay);
      handle(b.x + b.width + pad, b.y + b.height + pad, e.id, 'size');
    }
  }

  // The card and its selection; the panel too unless mid-drag.
  function render(panel = true) {
    drawCard();
    drawSelection();
    if (panel) updatePanel();
    else updateTitleSize();
  }

  // ── Panel ─────────────────────────────────────────────────────────────────
  function setValue(input, value) {
    if (document.activeElement !== input && input.value !== String(value)) input.value = value;
  }

  function fillSlot(slot, key) {
    const img = images[key];
    slot.classList.toggle('cb-filled', !!img);
    const thumb = slot.querySelector('.cb-slot-thumb');
    if ((thumb.dataset.key || '') !== (img ? key : '')) {
      thumb.dataset.key = img ? key : '';
      thumb.style.backgroundImage = img ? `url("${img.url}")` : '';
    }
    slot.querySelector('.cb-slot-upload span').textContent = img ? 'Replace' : 'Upload';
  }

  function renderFormats() {
    const grid = $('cb-formats');
    grid.textContent = '';
    for (const f of config.formats) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'cb-format';
      btn.disabled = !f.ready;
      btn.classList.toggle('active', chosenFormat === f.key);
      btn.innerHTML = '<span class="cb-format-name"></span><span class="small text-muted"></span>';
      btn.querySelector('.cb-format-name').textContent = f.label;
      btn.querySelector('.text-muted').textContent = f.ready ? f.hint : 'Coming soon';
      btn.addEventListener('click', () => {
        chosenFormat = f.key;
        // A different format: its steps aren't known until Next locks it in.
        rebuildSteps();
        render();
      });
      grid.appendChild(btn);
    }
  }

  function renderReview() {
    const img = $('cb-front');
    if (frontUrl && img.getAttribute('src') !== frontUrl) img.src = frontUrl;
    img.hidden = !frontUrl;
    $('cb-front-caption').textContent = dirty
      ? 'The last saved image. You have unsaved changes: Save to update it.'
      : 'The saved image, as it appears in the deck.';
    const fmt = config.formats.find(f => f.key === design.format);
    const title = titleEl();
    const art = artEl();
    let rows = [
      ['Title', (title && title.text) || 'None'],
      ['Format', fmt ? fmt.label : design.format],
      ['Background', images[design.background.image] ? 'Image' : 'Colour'],
      ['Art', art && images[art.image] ? 'Yes' : 'None'],
    ];
    if (isDeck()) {
      const d = design.deck;
      const suit = config.deck.suits.find(x => x.key === d.suit);
      const kind = config.deck.kinds.find(x => x.key === d.kind);
      rows = [['Format', 'Deck'], ['Suit', suit ? suit.label : d.suit], ['Kind', kind ? kind.label : d.kind]];
      if (d.kind === 'craftable') {
        rows.push(['Title', d.title || 'None'], ['Type', d.craft.type[0].toUpperCase() + d.craft.type.slice(1)],
                  ['Cost', d.craft.cost.length ? d.craft.cost.join(', ') : 'None']);
      }
      if (d.kind !== 'dominance') rows.push(['Art', images[design.background.image] ? 'Yes' : 'None']);
    }
    const dl = $('cb-summary');
    dl.textContent = '';
    for (const [k, v] of rows) {
      const dt = document.createElement('dt');
      dt.textContent = k;
      const dd = document.createElement('dd');
      dd.textContent = v;
      dl.append(dt, dd);
    }
  }

  function stageHint() {
    if (onBackgroundStep()) {
      const slide = bgSlide();
      if (slide) return `Drag the background ${slide.axis === 'x' ? 'left or right' : 'up or down'} to position it.`;
      return 'The preview of your card.';
    }
    if (!editing()) return 'The preview of your card.';
    const e = selected && element(selected);
    if (e && e.type === 'text') return 'Drag the title up or down; drag its corner to resize it.';
    if (e && e.type === 'image') return 'Drag the art to move it; drag a corner to resize it.';
    return 'Click the title or the art to adjust it.';
  }

  function updateTitleSize() {
    const t = titleEl();
    if (!t) return;
    setValue($('cb-title-size'), t.size);
    const fitted = t._fitted !== undefined && t._fitted < t.size - 0.05;
    $('cb-title-size-out').textContent = fitted
      ? `${t.size} pt (shrunk to ${t._fitted.toFixed(1)} pt to fit)` : `${t.size} pt`;
  }

  function updatePanel() {
    const s = STEPS[step];
    $('cb-heading').textContent = s.heading;
    $('cb-hint').textContent = s.hint;
    document.querySelectorAll('.cb-section').forEach(sec => sec.classList.toggle('active', sec.dataset.panel === s.key));
    document.querySelectorAll('#cb-progress [data-step]').forEach(btn => {
      const i = Number(btn.dataset.step);
      btn.classList.toggle('active', i === step);
      btn.classList.toggle('done', visited.has(i) && i !== step);
      if (i === step) btn.setAttribute('aria-current', 'step'); else btn.removeAttribute('aria-current');
    });
    const locked = STEPS.length > 1 || !!config.locked_format;
    $('cb-back').style.visibility = step > 0 ? 'visible' : 'hidden';
    $('cb-next').hidden = locked && step === STEPS.length - 1;
    $('cb-next').disabled = s.key === 'format' && !chosenFormat;
    $('cb-save').hidden = !locked;   // nothing to save before there's a format
    $('cb-stage-hint').textContent = stageHint();
    if (stepBar) { stepBar.fit(); stepBar.place(); }

    if (s.key === 'format') {
      renderFormats();
    } else if (s.key === 'background') {
      setValue($('cb-bg-color'), design.background.color);
      markSwatches($('cb-swatches'), design.background.color);
      fillSlot($('cb-bg-slot'), design.background.image);
    } else if (s.key === 'card') {
      renderDeckCard();
    } else if (s.key === 'text') {
      renderDeckText();
    } else if (s.key === 'content') {
      const t = titleEl();
      document.querySelector('[data-select="title"]').hidden = !t;
      if (t) {
        setValue($('cb-title-text'), t.text);
        document.querySelectorAll('#cb-title-font [data-font]').forEach(btn => {
          const on = btn.dataset.font === t.font;
          btn.classList.toggle('active', on);
          btn.setAttribute('aria-checked', on);
        });
        setValue($('cb-title-color'), t.color);
        markSwatches($('cb-title-swatches'), t.color);
        updateTitleSize();
      }
      const art = artEl();
      document.querySelector('[data-select="art"]').hidden = !art;
      if (art) fillSlot($('cb-art-slot'), art.image);
      document.querySelectorAll('[data-select]').forEach(g => {
        const target = g.dataset.select === 'title' ? titleEl() : artEl();
        g.classList.toggle('cb-current', !!target && target.id === selected);
      });
    } else {
      renderReview();
    }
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

  // ── Steps ─────────────────────────────────────────────────────────────────
  function rebuildSteps() {
    const keys = STEPS.map(x => x.key).join();
    STEPS = stepList();
    if (STEPS.map(x => x.key).join() === keys) return;
    step = Math.min(step, STEPS.length - 1);
    visited.clear();
    visited.add(step);
    if (stepBar) stepBar.setSteps(STEPS, MAX_SLOTS);
  }
  // Next on the Format step: lock the chosen format in. A different one from
  // before starts from its own layout, keeping the title's text.
  // Saved at once, like the image slots, so a reload keeps it.
  function lockFormat() {
    if (chosenFormat !== design.format) {
      const preset = (formatInfo(chosenFormat) || {}).preset;
      if (preset) {
        // The format's starting design (elements, and its own block, e.g. deck),
        // keeping the title's text.
        const oldTitle = (titleEl() || {}).text || (design.deck || {}).title || '';
        const fresh = JSON.parse(JSON.stringify(preset));
        design.elements = fresh.elements || [];
        delete design.deck;
        if (fresh.deck) design.deck = fresh.deck;
        if (titleEl()) titleEl().text = oldTitle;
        if (design.deck) design.deck.title = oldTitle.slice(0, config.deck.limits.title);
      }
      design.format = chosenFormat;
      selected = null;
      dirty = true;
      save(true);
    }
    rebuildSteps();
  }
  function goTo(n) {
    step = clamp(n, 0, STEPS.length - 1);
    visited.add(step);
    if (!editing()) selected = null;
    alertBox(null, []);
    render();
  }
  const stepBar = StepProgress.create({
    bar: $('cb-progress'),
    thumb: $('cb-progress-thumb'),
    steps: STEPS,
    slots: MAX_SLOTS,
    prefix: 'cb',
    current: () => step,
    onSelect: (i) => { if (i !== step) goTo(i); },
  });
  $('cb-back').addEventListener('click', () => goTo(step - 1));
  $('cb-next').addEventListener('click', () => {
    if (STEPS[step].key === 'format') {
      if (!chosenFormat) return;
      lockFormat();
    }
    goTo(step + 1);
  });

  // ── Selecting and dragging on the card ────────────────────────────────────
  svg.addEventListener('pointerdown', (evt) => {
    if (evt.button > 0) return;
    if (onBackgroundStep()) {
      // Slide the background image along the one axis it overhangs on.
      const slide = bgSlide();
      if (!slide) return;
      drag = { part: 'background', start: pointer(evt), slide,
               offset: design.background.offset ?? 0.5, moved: false };
      svg.setPointerCapture(evt.pointerId);
      evt.preventDefault();
      return;
    }
    if (!editing()) return;
    const target = evt.target.closest('[data-id]');
    const e = target && element(target.dataset.id);
    if (!e) {
      if (selected) { selected = null; render(); }
      return;
    }
    const changed = selected !== e.id;
    selected = e.id;
    const p = pointer(evt);
    drag = { id: e.id, part: target.dataset.part || 'body', start: p, orig: JSON.parse(JSON.stringify(e)), moved: false };
    if (e.type === 'text') drag.startDist = Math.max(Math.abs(p.x - W / 2), 1);
    if (e.type === 'image') drag.rect = artRect(e);
    svg.setPointerCapture(evt.pointerId);
    evt.preventDefault();
    if (changed) render();
  });

  svg.addEventListener('pointermove', (evt) => {
    if (!drag) return;
    if (drag.part === 'background') {
      const p = pointer(evt);
      const d = drag.slide.axis === 'x' ? p.x - drag.start.x : p.y - drag.start.y;
      if (!drag.moved && Math.abs(d) < 0.5) return;
      drag.moved = true;
      // Dragging the image right/down shows more of its left/top: offset falls.
      design.background.offset = round4(clamp(drag.offset - d / drag.slide.spare, 0, 1));
      dirty = true;
      render(false);
      return;
    }
    const e = element(drag.id);
    if (!e) return;
    const p = pointer(evt);
    const dx = p.x - drag.start.x, dy = p.y - drag.start.y;
    if (!drag.moved && Math.hypot(dx, dy) < 0.5) return;
    drag.moved = true;
    const o = drag.orig;
    if (e.type === 'text') {
      if (drag.part === 'size') {
        const size = o.size * Math.abs(p.x - W / 2) / drag.startDist;
        e.size = Math.round(clamp(size, LIMITS.size_min, LIMITS.size_max) * 2) / 2;
      } else {
        e.y = round4(clamp(o.y + dy / H, 0.02, 1));
      }
    } else if (e.type === 'image') {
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
    }
    dirty = true;
    render(false);
  });

  function endDrag(evt) {
    if (!drag) return;
    const moved = drag.moved;
    drag = null;
    if (svg.hasPointerCapture(evt.pointerId)) svg.releasePointerCapture(evt.pointerId);
    if (moved) render();
  }
  svg.addEventListener('pointerup', endDrag);
  svg.addEventListener('pointercancel', endDrag);

  document.addEventListener('keydown', (evt) => {
    if (!editing() || !selected) return;
    if (evt.target.closest('input, select, textarea, [contenteditable]')) return;
    const e = element(selected);
    if (!e) return;
    if (evt.key === 'Escape') { selected = null; render(); return; }
    const d = { ArrowUp: [0, -1], ArrowDown: [0, 1], ArrowLeft: [-1, 0], ArrowRight: [1, 0] }[evt.key];
    if (!d) return;
    evt.preventDefault();
    if (e.type === 'text') {
      e.y = round4(clamp(e.y + d[1] * NUDGE, 0.02, 1));
    } else if (e.type === 'image') {
      e.x += d[0] * NUDGE;
      e.y += d[1] * NUDGE;
      clampArt(e);
    }
    dirty = true;
    render();
  });

  // ── Panel inputs ──────────────────────────────────────────────────────────
  function onTitle(fn) {
    return (evt) => {
      const t = titleEl();
      if (!t) return;
      fn(t, evt);
      selected = t.id;
      dirty = true;
      render();
    };
  }
  $('cb-title-text').addEventListener('input', onTitle((t, evt) => { t.text = evt.target.value.slice(0, LIMITS.text); }));
  document.querySelectorAll('#cb-title-font [data-font]').forEach(btn =>
    btn.addEventListener('click', onTitle((t) => { t.font = btn.dataset.font; })));
  $('cb-title-size').addEventListener('input', onTitle((t, evt) => { t.size = Number(evt.target.value); }));
  $('cb-title-smaller').addEventListener('click', onTitle((t) => { t.size = clamp(t.size - 0.5, LIMITS.size_min, LIMITS.size_max); }));
  $('cb-title-bigger').addEventListener('click', onTitle((t) => { t.size = clamp(t.size + 0.5, LIMITS.size_min, LIMITS.size_max); }));
  $('cb-title-text').addEventListener('focus', () => { const t = titleEl(); if (t) { selected = t.id; render(); } });

  // Colour presets: a round button each, before the colour picker.
  function makeSwatches(container, presets, picker, setColor) {
    for (const { color, label } of presets) {
      const sw = document.createElement('button');
      sw.type = 'button';
      sw.className = 'cb-swatch';
      sw.dataset.color = color;
      sw.title = label;
      sw.setAttribute('aria-label', label);
      sw.style.background = color;
      sw.addEventListener('click', () => setColor(color));
      container.insertBefore(sw, picker);
    }
    picker.addEventListener('input', (evt) => setColor(evt.target.value));
  }
  function markSwatches(container, color) {
    container.querySelectorAll('.cb-swatch').forEach(sw =>
      sw.classList.toggle('active', sw.dataset.color.toLowerCase() === (color || '').toLowerCase()));
  }
  makeSwatches($('cb-swatches'), config.swatches.background, $('cb-bg-color'), (color) => {
    design.background.color = color;
    dirty = true;
    render();
  });
  makeSwatches($('cb-title-swatches'), config.swatches.title, $('cb-title-color'),
               (color) => onTitle((t) => { t.color = color; })());

  // The two image slots: 'background', or the art element's id.
  // A Deck card's custom-image rewards are slots too: 'reward-1', 'reward-2'.
  const rewardIndex = (slot) => (isDeck() ? config.deck.reward_slots.indexOf(slot) : -1);
  function slotKey(slot) {
    if (slot === 'background') return design.background.image;
    const r = rewardIndex(slot);
    if (r >= 0) {
      const reward = design.deck.craft.rewards[r];
      return reward && reward.kind === 'image' ? reward.image : null;
    }
    const e = element(slot);
    return e ? e.image : null;
  }
  function setSlot(slot, key) {
    const old = slotKey(slot);
    if (old && old !== key) delete images[old];   // the server deleted it
    const r = rewardIndex(slot);
    if (slot === 'background') {
      design.background.image = key;
      design.background.offset = 0.5;   // a new image starts centred
    } else if (r >= 0) {
      const rewards = design.deck.craft.rewards;
      while (rewards.length <= r) rewards.push({ kind: 'image', image: null });
      rewards[r] = { kind: 'image', image: key };
    } else {
      const e = element(slot);
      if (!e) return;
      e.image = key;   // keeps its place and width; its height follows the new image
      if (key) { clampArt(e); selected = e.id; }
    }
  }
  function wireSlot(el, slot) {
    el.querySelector('.cb-slot-upload').addEventListener('click', () => {
      uploadTarget = slot();
      $('cb-file').click();
    });
    el.querySelector('.cb-slot-remove').addEventListener('click', () => removeImage(slot()));
  }
  wireSlot($('cb-bg-slot'), () => 'background');
  wireSlot($('cb-art-slot'), () => artEl() && artEl().id);
  $('cb-art-slot').querySelector('.cb-slot-reset').addEventListener('click', () => {
    const art = artEl();
    if (!art) return;
    Object.assign(art, ART_DEFAULT);
    selected = art.id;
    dirty = true;
    render();
  });

  // ── Requests ──────────────────────────────────────────────────────────────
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

  function uploadFile(file, target) {
    if (!file || !target) return;
    if (!file.type.startsWith('image/')) { alertBox('warning', ["That file isn't an image."]); return; }
    if (file.size > LIMITS.upload_mb * 1024 * 1024) {
      alertBox('warning', [`Images must be under ${LIMITS.upload_mb} MB.`]);
      return;
    }
    const form = new FormData();
    form.append('image', file);
    form.append('slot', target);
    const panel = document.querySelector('.cb-panel');
    panel.classList.add('cb-uploading');
    alertBox('info', ['Uploading…']);
    request(config.upload_url, form, false).then(({ ok, data }) => {
      if (!ok || !data.ok) {
        alertBox('danger', [data.error || (data.errors || ['The upload failed.'])[0]]);
        return;
      }
      // Saved with the card already (the rest of the design waits for Save).
      images[data.image.key] = data.image;
      setSlot(target, data.image.key);
      if (data.front_url) frontUrl = data.front_url;
      alertBox(null, []);
      render();
    }).catch(() => alertBox('danger', ["The upload didn't reach the server: check your connection."]))
      .finally(() => panel.classList.remove('cb-uploading'));
  }
  function removeImage(slot) {
    if (!slot || !slotKey(slot)) return;
    const form = new FormData();
    form.append('slot', slot);
    request(config.remove_url, form, false).then(({ ok, data }) => {
      if (!ok || !data.ok) {
        alertBox('danger', [data.error || (data.errors || ['The image could not be removed.'])[0]]);
        return;
      }
      setSlot(slot, null);
      if (data.front_url) frontUrl = data.front_url;
      render();
    }).catch(() => alertBox('danger', ["The request didn't reach the server: check your connection."]));
  }
  $('cb-file').addEventListener('change', (evt) => {
    uploadFile(evt.target.files[0], uploadTarget);
    evt.target.value = '';
  });

  // Drop an image on the card: it becomes the art.
  const wrap = $('cb-card-wrap');
  wrap.addEventListener('dragover', (evt) => {
    if (!editing() || !artEl()) return;
    evt.preventDefault();
    wrap.classList.add('cb-dropping');
  });
  wrap.addEventListener('dragleave', () => wrap.classList.remove('cb-dropping'));
  wrap.addEventListener('drop', (evt) => {
    wrap.classList.remove('cb-dropping');
    if (!editing() || !artEl()) return;
    evt.preventDefault();
    uploadFile(evt.dataTransfer.files[0], artEl().id);
  });

  // ── Saving ────────────────────────────────────────────────────────────────
  function payloadDesign() {
    const copy = JSON.parse(JSON.stringify(design));
    copy.elements.forEach(e => { delete e._fitted; });
    return copy;
  }
  const saveBtn = $('cb-save');
  // `quiet`: no "Saved." message (a save made for the user, e.g. locking a format).
  function save(quiet = false) {
    if (saving) return;
    saving = true;
    saveBtn.disabled = true;
    saveBtn.querySelector('span').textContent = 'Saving…';
    const body = JSON.stringify({ design: payloadDesign() });
    const changed = dirty;
    dirty = false;   // edits made while saving mark it again
    request(config.save_url, body, true).then(({ data }) => {
      if (!data.saved) {
        dirty = dirty || changed;
        alertBox('danger', data.errors || ['The card could not be saved.']);
        return;
      }
      if (!data.rendered) {   // busy: the design is kept, the image isn't redrawn yet
        alertBox('warning', [data.message]);
        return;
      }
      frontUrl = data.front_url;
      const title = $('cb-page-title');
      if (title && data.name) title.textContent = data.name;
      if (!quiet) alertBox('success', [data.message || 'Saved.']);
      render();
    }).catch(() => {
      dirty = dirty || changed;
      alertBox('danger', ["The save didn't reach the server: check your connection and try again."]);
    }).finally(() => {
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

  // ── Deck panels (Card and Text steps) ─────────────────────────────────────
  const deckCfg = config.deck;
  const assetUrl = (name) => (deckCfg.assets[name] || {}).url;
  const suitColor = (key) => (deckCfg.suits.find(x => x.key === key) || {}).color;
  function deckChange(fn) {
    return (evt) => {
      if (!isDeck()) return;
      fn(design.deck, evt);
      dirty = true;
      render();
    };
  }
  function iconOrMark(name, mark) {
    const url = assetUrl(name);
    if (!url) return document.createTextNode(mark);
    const img = document.createElement('img');
    img.src = url;
    img.alt = '';
    return img;
  }
  // Built once; renderDeckCard / renderDeckText keep them in step with the design.
  for (const suit of deckCfg.suits) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'cb-suit';
    btn.dataset.suit = suit.key;
    btn.title = suit.label;
    btn.setAttribute('role', 'radio');
    btn.setAttribute('aria-label', suit.label);
    btn.appendChild(iconOrMark(`suit/${suit.key}`, suit.label[0]));
    // The bar follows the suit unless its colour was changed by hand.
    btn.addEventListener('click', deckChange((d) => {
      if ((d.bar_color || '').toLowerCase() === suitColor(d.suit)) d.bar_color = suit.color;
      d.suit = suit.key;
    }));
    $('cb-deck-suits').appendChild(btn);
  }
  for (const kind of deckCfg.kinds) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'cb-toggle-option';
    btn.dataset.kind = kind.key;
    btn.setAttribute('role', 'radio');
    btn.textContent = kind.label;
    // The kind decides the steps that follow (Dominance has no Art step).
    btn.addEventListener('click', () => {
      if (!isDeck() || design.deck.kind === kind.key) return;
      design.deck.kind = kind.key;
      dirty = true;
      rebuildSteps();
      render();
    });
    $('cb-deck-kind').appendChild(btn);
  }
  makeSwatches($('cb-deck-bar-swatches'), deckCfg.suits.map(x => ({ color: x.color, label: x.label })),
               $('cb-deck-bar-color'), (color) => deckChange((d) => { d.bar_color = color; })());
  document.querySelectorAll('#cb-deck-type [data-type]').forEach(btn =>
    btn.addEventListener('click', deckChange((d) => { d.craft.type = btn.dataset.type; })));
  for (const cost of deckCfg.costs) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'cb-cost-add';
    btn.dataset.cost = cost;
    btn.title = `Add ${cost}`;
    btn.appendChild(iconOrMark(`cost/${cost}`, '?'));
    btn.addEventListener('click', deckChange((d) => {
      if (d.craft.cost.length < deckCfg.limits.cost) d.craft.cost.push(cost);
    }));
    $('cb-deck-cost-add').appendChild(btn);
  }
  $('cb-deck-title').addEventListener('input', deckChange((d, evt) => { d.title = evt.target.value; }));
  $('cb-deck-instruction').addEventListener('input', deckChange((d, evt) => { d.craft.instruction = evt.target.value; }));
  $('cb-deck-text').addEventListener('input', deckChange((d, evt) => { d.text = evt.target.value; }));
  const DESCRIPTION_EXAMPLES = {
    craftable: 'What the card does, e.g. "Place two warriors in a clearing with your pieces. Discard this."',
    ambush: 'e.g. "In battle in a matching clearing, you may spend this to ambush: As defender, deal two hits immediately."',
    dominance: 'e.g. "You win the game if you rule three mouse clearings at the start of your Birdsong."',
  };
  const REWARD_DEFAULTS = { item: { kind: 'item', item: 'sword' }, vp: { kind: 'vp', value: 1 },
                            card: { kind: 'card' }, image: { kind: 'image', image: null } };
  document.querySelectorAll('.cb-reward').forEach(row => {
    const i = Number(row.dataset.reward);
    row.querySelector('.cb-reward-kind').addEventListener('change', deckChange((d, evt) => {
      const rewards = d.craft.rewards;
      if (!evt.target.value) { rewards.splice(i, 1); return; }
      const next = { ...REWARD_DEFAULTS[evt.target.value] };
      if (i < rewards.length) rewards[i] = next; else rewards.push(next);
    }));
    row.querySelector('.cb-reward-item').addEventListener('change', deckChange((d, evt) => {
      if (d.craft.rewards[i]) d.craft.rewards[i].item = evt.target.value;
    }));
    row.querySelector('.cb-reward-vp').addEventListener('input', deckChange((d, evt) => {
      const v = Math.round(Number(evt.target.value));
      if (d.craft.rewards[i] && v) d.craft.rewards[i].value = clamp(v, deckCfg.limits.vp_min, deckCfg.limits.vp_max);
    }));
    wireSlot(row.querySelector('.cb-slot'), () => deckCfg.reward_slots[i]);
  });

  function renderDeckCard() {
    const d = design.deck;
    if (!d) return;
    document.querySelectorAll('#cb-deck-suits [data-suit]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.suit === d.suit);
      btn.setAttribute('aria-checked', btn.dataset.suit === d.suit);
    });
    document.querySelectorAll('#cb-deck-kind [data-kind]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.kind === d.kind);
      btn.setAttribute('aria-checked', btn.dataset.kind === d.kind);
    });
    setValue($('cb-deck-bar-color'), d.bar_color);
    markSwatches($('cb-deck-bar-swatches'), d.bar_color);
  }

  function renderDeckText() {
    const d = design.deck;
    if (!d) return;
    const craftable = d.kind === 'craftable';
    const item = craftable && d.craft.type === 'item';
    const show = { craftable, item, description: !item };
    document.querySelectorAll('[data-deck-show]').forEach(g => { g.hidden = !show[g.dataset.deckShow]; });
    $('cb-deck-text-label').textContent = d.kind === 'dominance' ? 'Win condition' : 'Description';
    // An example of what goes here, shown while it's empty (forge_richtext.css).
    const editor = document.querySelector('[data-deck-show="description"] .forge-rich-text-editor');
    if (editor) editor.dataset.placeholder = DESCRIPTION_EXAMPLES[d.kind] || DESCRIPTION_EXAMPLES.craftable;
    $('cb-deck-text-overflow').hidden = !deckOverflow;
    setValue($('cb-deck-title'), d.title);
    setValue($('cb-deck-instruction'), d.craft.instruction);
    document.querySelectorAll('#cb-deck-type [data-type]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.type === d.craft.type);
      btn.setAttribute('aria-checked', btn.dataset.type === d.craft.type);
    });
    // The cost row, redrawn only when the cost changes.
    const row = $('cb-deck-cost-row');
    const sig = d.craft.cost.join();
    if (row.dataset.sig !== sig) {
      row.dataset.sig = sig;
      row.textContent = '';
      d.craft.cost.forEach((cost, i) => {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'cb-cost-chip';
        chip.title = `Remove ${cost}`;
        chip.appendChild(iconOrMark(`cost/${cost}`, '?'));
        chip.addEventListener('click', deckChange((dd) => { dd.craft.cost.splice(i, 1); }));
        row.appendChild(chip);
      });
    }
    $('cb-deck-cost-count').textContent = `${d.craft.cost.length} / ${deckCfg.limits.cost}`;
    document.querySelectorAll('#cb-deck-cost-add [data-cost]').forEach(btn => {
      btn.disabled = d.craft.cost.length >= deckCfg.limits.cost;
    });
    document.querySelectorAll('.cb-reward').forEach(rowEl => {
      const i = Number(rowEl.dataset.reward);
      const r = d.craft.rewards[i];
      const kindSel = rowEl.querySelector('.cb-reward-kind');
      setValue(kindSel, r ? r.kind : '');
      // The second reward only once there's a first.
      rowEl.hidden = i > d.craft.rewards.length;
      rowEl.querySelector('.cb-reward-item').hidden = !r || r.kind !== 'item';
      if (r && r.kind === 'item') setValue(rowEl.querySelector('.cb-reward-item'), r.item);
      rowEl.querySelector('.cb-reward-vp').hidden = !r || r.kind !== 'vp';
      if (r && r.kind === 'vp') setValue(rowEl.querySelector('.cb-reward-vp'), r.value);
      rowEl.querySelector('.cb-reward-image').hidden = !r || r.kind !== 'image';
      if (r && r.kind === 'image') fillSlot(rowEl.querySelector('.cb-slot'), r.image);
    });
  }

  // ── Start ─────────────────────────────────────────────────────────────────
  if (config.notice) alertBox('warning', [config.notice]);
  render();
  // The title's fit is measured in its font, which may load after the first draw.
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => render());
  // Wrapped text is measured in its faces: lay it out again once they're in.
  CardText.ready().then(() => render());
})();
