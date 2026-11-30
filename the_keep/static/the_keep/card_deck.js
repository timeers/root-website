/* The Card Builder's Deck format in the browser: the preview half of
   the_keep/services/card_deck.py. displayList mirrors card_deck.display_list
   piece for piece (same LAYOUT numbers and tunables, from config.deck), and
   Renderer draws the pieces as SVG, reusing each piece's node by key so images
   never reload.

   CardDeck.displayList(design, images, W, H, cfg) -> [piece]
   CardDeck.barColor(deck, cfg) -> the top bar's colour
   new CardDeck.Renderer(group, cfg).render(pieces, images) */
(function () {
  'use strict';

  const SVGNS = 'http://www.w3.org/2000/svg';
  const T = () => window.CardText;
  const CUSTOM = 'custom';

  function contain(x, y, w, h, iw, ih) {
    const scale = Math.min(w / iw, h / ih);
    const dw = iw * scale, dh = ih * scale;
    return [x + (w - dw) / 2, y + (h - dh) / 2, dw, dh];
  }

  // card_deck.bar_color: the suit's own colour, or a custom suit's chosen one.
  function barColor(deck, cfg) {
    if (deck.suit === CUSTOM) return (deck.custom && deck.custom.color) || cfg.default_custom_color;
    return (cfg.suits.find(s => s.key === deck.suit) || cfg.suits[0]).color;
  }

  function displayList(design, images, W, H, cfg) {
    const L = cfg.layout, C = cfg.colors, A = cfg.assets;
    const deck = design.deck;
    const items = [];
    // Where the editable parts sit, for the builder's controls over the card
    // (card_builder.js), including the empty ones that draw nothing: the suit
    // circle, the box, the title, the text, the rewards and the costs. Points,
    // like the items. Not drawn, and not part of the server's display list.
    const anchors = items.anchors = { costs: [] };

    const dims = (name) => (A[name] ? [A[name].w, A[name].h] : null);
    const size = (name, fw, fh) => dims(name) || [fw, fh];
    const img = (key, name, x, y, w, h) => {
      const d = dims(name);
      if (!d) return false;
      const [cx, cy, cw, ch] = contain(x, y, w, h, d[0], d[1]);
      items.push({ t: 'img', k: key, src: name, x: cx, y: cy, w: cw, h: ch });
      return true;
    };
    const imgStretch = (key, name, x, y, w, h) => {
      if (!A[name]) return false;
      items.push({ t: 'img', k: key, src: name, x, y, w, h });
      return true;
    };
    // card_deck._art: artwork filling the rect, or a drawn stand-in.
    const art = (key, name, x, y, w, h, fill, stroke, sw = 0.6, r = 1.0) => {
      if (A[name]) items.push({ t: 'img', k: key, src: name, x, y, w, h });
      else items.push({ t: 'rect', k: key, x, y, w, h, r, fill, stroke, sw });
    };
    // card_deck._line_width: glyphs plus `spacing` points between letters.
    const lineWidth = (text, style, sz, spacing = 0) =>
      T().unitWidth(text, style) * sz + Math.max(text.length - 1, 0) * spacing;
    const lineX = (text, style, sz, x, anchor, spacing = 0) => {
      const width = lineWidth(text, style, sz, spacing);
      return anchor === 'end' ? x - width : anchor === 'middle' ? x - width / 2 : x;
    };
    const text = (key, str, style, sz, x, baseline, anchor = 'start', fill = cfg.ink, spacing = 0) => {
      const item = { t: 'text', k: key, text: str, style, size: sz,
                     x: lineX(str, style, sz, x, anchor, spacing), y: baseline, fill };
      if (spacing) item.spacing = spacing;
      items.push(item);
    };
    const para = (key, laid, x, top, w, clip, align = 'center') => {
      const item = { t: 'para', k: key, laid, x, top, w, fill: cfg.ink, align };
      if (laid.overflow) item.clip = clip;
      items.push(item);
    };
    const costIcon = (key, cost, x, y, sz) => {
      if (!img(key, `cost/${cost}`, x, y, sz, sz)) {
        items.push({ t: 'rect', k: key, x, y, w: sz, h: sz, r: sz * 0.15, fill: C.wild, stroke: C.plank_edge, sw: 0.5 });
        text(key + '-q', '?', 'b', sz * 0.7, x + sz / 2, y + sz * 0.75, 'middle');
      }
    };
    const bar = () => {
      items.push({ t: 'rect', k: 'bar', x: 0, y: 0, w: W, h: L.bar.h * H, fill: barColor(deck, cfg) });
      imgStretch('bar-texture', 'bar_texture', 0, 0, W, L.bar.h * H);
      const line = L.bar_line;   // the thin line under the bar
      if (line.width > 0) {
        items.push({ t: 'rect', k: 'bar-line', x: 0, y: L.bar.h * H + line.gap, w: W, h: line.width, fill: line.color });
      }
    };
    // card_deck._suit_circle
    const suitCircle = () => {
      const c = L.circle, r = c.r * W, cx = c.cx * W, cy = c.cy * H;
      anchors.circle = { cx, cy, r };
      if (deck.suit !== CUSTOM) {
        img('suit', `suit/${deck.suit}`, cx - r, cy - r, 2 * r, 2 * r);
        return;
      }
      const ring = L.circle_ring;
      const up = images[(deck.custom || {}).image];
      if (up && up.width && up.height) {
        const scale = Math.max(2 * r / up.width, 2 * r / up.height);
        const w = up.width * scale, h = up.height * scale;
        items.push({ t: 'circle', k: 'suit-bg', cx, cy, r, fill: barColor(deck, cfg) });   // shows through clear parts
        items.push({ t: 'img', k: 'suit', upload: up.key, x: cx - w / 2, y: cy - h / 2, w, h, circle: [cx, cy, r] });
        items.push({ t: 'circle', k: 'suit-ring', cx, cy, r: r - ring.width / 2, stroke: ring.color, sw: ring.width });
      } else {
        items.push({ t: 'circle', k: 'suit', cx, cy, r: r - ring.width / 2, fill: barColor(deck, cfg),
                     stroke: ring.color, sw: ring.width });
      }
    };
    // card_deck._fit_size
    const fitSize = (str, maxW, spec) => {
      const unit = T().unitWidth(str, 'lum') + Math.max(str.length - 1, 0) * spec.spacing;
      return unit <= 0 ? spec.size : Math.max(spec.min, Math.min(spec.size, maxW / unit));
    };
    // card_deck._scaled_size
    const lumUnit = (str, spacing) => T().unitWidth(str, 'lum') + Math.max(str.length - 1, 0) * spacing;
    const scaledSize = (str, maxW, spec) => {
      const unit = lumUnit(str, spec.spacing);
      const full = lumUnit(spec.full_until, spec.spacing), least = lumUnit(spec.min_from, spec.spacing);
      const t = least > full ? Math.min(Math.max((unit - full) / (least - full), 0), 1) : (unit > full ? 1 : 0);
      let size = spec.size - t * (spec.size - spec.min);
      if (unit > 0) size = Math.min(size, maxW / unit);
      return Math.max(spec.min, size);
    };
    const barTitle = () => {
      const b = L.bar_title;
      anchors.title = { where: 'bar', left: b.left * W, right: b.right * W, baseline: b.baseline * H,
                        size: deck.title ? scaledSize(deck.title, (b.right - b.left) * W, b) : b.size,
                        spacing: b.spacing };
      if (!deck.title) return;
      const sz = anchors.title.size;
      text('bar-title', deck.title, 'lum', sz, b.right * W, b.baseline * H, 'end', cfg.ink, b.spacing * sz);
    };
    const reward = (key, kind, src, x, y, sz) => {
      if (kind === 'item') img(key, `reward/item/${src.item}`, x, y, sz, sz);
      else if (kind === 'card') img(key, 'reward/card', x, y, sz, sz);
      else if (kind === 'vp') {
        if (A['reward/vp']) {
          img(key, 'reward/vp', x, y, sz, sz);
          text(key + '-n', `${src.value > 0 ? '+' : ''}${src.value}`, 'b', sz * 0.42, x + sz / 2, y + sz * 0.62, 'middle');
        } else {
          img(key, `reward/vp/${src.value}`, x, y, sz, sz);
        }
      } else if (kind === 'image') {
        const [cx, cy, cw, ch] = contain(x, y, sz, sz, src.width, src.height);
        items.push({ t: 'img', k: key, upload: src.key, x: cx, y: cy, w: cw, h: ch });
      }
    };
    const drawableRewards = () => {
      const out = [];
      for (const r of deck.rewards.slice(0, cfg.limits.rewards)) {
        if (r.kind === 'image') {
          const up = images[r.image];
          if (up && up.width && up.height) out.push(['image', up]);
        } else {
          out.push([r.kind, r]);
        }
      }
      return out;
    };
    // card_deck._fixed_box
    const fixedBox = (spec, style, title, body) => {
      const name = `box/${style}`;
      const [bw, bh] = size(name, spec.fallback[0] * W, spec.fallback[1] * H);
      const x0 = 'right' in spec ? spec.right * W - bw : spec.cx * W - bw / 2;
      const y0 = spec.bottom * H - bh;
      art('box', name, x0, y0, bw, bh, style === 'stone' ? C.stone : C.parchment, C.box_edge, 0.8);
      const padX = spec.pad_x * bw, padY = spec.pad_y * bh;
      const ix = x0 + padX, iy = y0 + padY, iw = bw - 2 * padX, ih = bh - 2 * padY;
      const tSize = title ? fitSize(title, iw, L.title) : 0;
      let gap = title ? L.title.gap * H : 0;
      const room = Math.max(ih - tSize - gap, 0);
      let bodyH = 0, laid = null, rewards = null, instr = null, icon = 0;
      if (body[0] === 'para' && body[1]) {
        laid = T().layout(body[1], iw, room, L.text.size, L.text.min);
        bodyH = Math.min(laid.height, room);
      } else if (body[0] === 'rewards') {
        rewards = body[1];
        icon = Math.min(L.rewards.icon * W, room);
        if (body[2]) instr = T().layout(body[2], L.rewards.instruction_w * W, icon, L.rewards.instruction_size, L.text.min);
        bodyH = (rewards.length || (instr && instr.lines.length)) ? icon : 0;
      }
      if (!bodyH) gap = 0;
      const contentH = tSize + gap + bodyH;
      let y = iy + Math.max(ih - contentH, 0) / 2;
      const clip = [x0, y0, bw, bh];
      anchors.box = { x: x0, y: y0, w: bw, h: bh, ix, iy, iw, ih };
      if (title !== null) {   // a card with a cost: the title sits at the top of the box's content
        anchors.title = { where: 'box', x: ix, w: iw, top: y, size: tSize || L.title.size, spacing: L.title.spacing,
                          empty: !title, box: [y0, y0 + bh] };
      }
      if (title) {
        text('title', title, 'lum', tSize, x0 + bw / 2, y + T().ASCENT * tSize, 'middle', cfg.ink,
             L.title.spacing * tSize);
        y += tSize + gap;
      }
      // Where the body is drawn (or, empty, would start). Whether each part is
      // empty is passed on: the builder moves an empty part's field clear of the
      // others, and leaves the drawn ones where they are.
      if (body[0] === 'para') {
        anchors.text = { x: ix, top: y, w: iw, h: room, empty: !(laid && laid.lines.length),
                         size: laid && laid.lines.length ? laid.size : L.text.size };
      }
      if (body[0] === 'rewards') {
        // The rewards row (the "+" goes at its start, or before a lone reward)
        // and the instruction beside it, also while they're empty.
        const sz = Math.min(L.rewards.icon * W, room);
        anchors.rewards = { y, icon: sz, cx: x0 + bw / 2, items: [], instruction: null,
                            empty: !rewards.length && !(instr && instr.lines.length) };
      }
      if (laid && laid.lines.length) {
        para('text', laid, ix, y, iw, clip);
      } else if (body[0] === 'rewards' && bodyH) {
        const R = L.rewards;
        const rgap = R.gap * W;
        // Rewards are separated by a comma, as on the printed cards.
        const commaSize = R.comma_size * icon, commaGap = R.comma_gap * icon;
        const sepW = 2 * commaGap + T().unitWidth(',', 'b') * commaSize;
        const instrW = instr && instr.lines.length ? instr.width : 0;
        const rowW = rewards.length * icon + Math.max(rewards.length - 1, 0) * sepW
          + (instrW && rewards.length ? rgap + instrW : instrW);
        let x = x0 + bw / 2 - rowW / 2;
        rewards.forEach(([kind, src], i) => {
          anchors.rewards.items.push({ x, y, s: icon, kind, index: i });
          reward(`reward-${i + 1}`, kind, src, x, y, icon);
          x += icon;
          if (i < rewards.length - 1) {
            text(`reward-comma-${i + 1}`, ',', 'b', commaSize, x + commaGap, y + R.comma_baseline * icon);
            x += sepW;
          }
        });
        if (instrW) {
          if (rewards.length) x += rgap;
          // "Then discard." reads as a block of its own: its lines align left.
          para('instruction', instr, x, y + (icon - instr.height) / 2, instrW, clip, 'left');
          anchors.rewards.instruction = { x, top: y + (icon - instr.height) / 2, w: R.instruction_w * W,
                                          h: instr.height, size: instr.size };
        }
      }
      if (anchors.rewards && !anchors.rewards.instruction) {
        // No instruction yet: its place, after the rewards (or the row's middle).
        const R = L.rewards, a = anchors.rewards, last = a.items[a.items.length - 1];
        const x = last ? last.x + last.s + R.gap * W : a.cx - R.instruction_w * W / 2;
        a.instruction = { x, top: a.y + (a.icon - R.instruction_size) / 2, w: R.instruction_w * W,
                          h: R.instruction_size, size: R.instruction_size };
      }
    };
    // card_deck._costs: the top board for the count, the suit's side board with
    // the icons staggered (SIDE_COST_STAGGER).
    const costs = () => {
      const cost = deck.cost.slice(0, cfg.limits.cost);
      const n = cost.length;
      const t = L.top_cost;
      let name = `plank/top/${n}`;
      // card_deck._costs: its art's shape at the fixed height; the icons a fixed size.
      let [w, h] = size(name, n * t.fallback_slot * W, t.fallback_h * H);
      [w, h] = [w * cfg.top_cost_board_h / h, cfg.top_cost_board_h];
      let x = t.right * W - w, y = t.top * H;
      art('top-plank', name, x, y, w, h, C.plank, C.plank_edge, 0.6, 1.5);
      let icon = cfg.top_cost_icon;
      const innerX = x + cfg.top_cost_pad * w, innerW = w * (1 - 2 * cfg.top_cost_pad);
      cost.forEach((c, i) => {
        const cx = innerX + innerW * (i + 0.5) / n;
        costIcon(`top-cost-${i}`, c, cx - icon / 2, y + (h - icon) / 2 + cfg.top_cost_dy * h, icon);
        anchors.costs.push({ x: cx - icon / 2, y: y + (h - icon) / 2 + cfg.top_cost_dy * h, s: icon, index: i });
      });
      const s = L.side_cost;
      const suit = cfg.side_board_suit[deck.suit] || deck.suit;
      name = `plank/side/${suit}`;
      [w, h] = size(name, s.fallback[0] * W, s.fallback[1] * H);
      x = s.left * W; y = s.bottom * H - h;
      art('side-plank', name, x, y, w, h, C.plank, C.plank_edge, 0.6, 1.5);
      icon = cfg.side_cost_icon * w;
      // card_deck.SIDE_COST_ORDER: which cost goes at each spot.
      cfg.side_cost_stagger[n - 1].forEach(([fx, fy], i) => {
        const k = cfg.side_cost_order[n - 1][i];
        costIcon(`side-cost-${i}`, cost[k], x + fx * w - icon / 2, y + fy * h - icon / 2, icon);
      });
    };

    // card_deck.display_list: the cost decides the layout.
    bar();
    suitCircle();
    const hasCost = deck.cost.length > 0;
    const body = deck.body === 'reward' ? ['rewards', drawableRewards(), deck.instruction] : ['para', deck.text];
    const style = cfg.box_style[deck.type][hasCost ? 'cost' : 'none'];
    anchors.bar = { h: L.bar.h * H };
    if (hasCost) {
      costs();
      fixedBox(L.box, style, deck.title, body);
    } else {
      barTitle();
      fixedBox(deck.type === 'instant' ? L.instant_box : L.persistent_box, style, null, body);
    }
    return items;
  }

  // Draws pieces into an SVG <g>, one node per piece key, kept between draws.
  class Renderer {
    constructor(group, cfg) {
      this.group = group;
      this.cfg = cfg;
      this.nodes = new Map();   // key -> node
      this.clips = new Map();   // key -> <clipPath>
    }

    node(item, tag) {
      let n = this.nodes.get(item.k);
      if (!n || n.tagName !== tag) {
        if (n) n.remove();
        n = document.createElementNS(SVGNS, tag);
        if (tag === 'image') n.setAttribute('preserveAspectRatio', 'none');
        this.nodes.set(item.k, n);
      }
      return n;
    }

    // A <clipPath> for a piece, a rect (`clip`) or a circle (`circle`), kept by key.
    clipFor(item) {
      const shape = item.circle ? 'circle' : 'rect';
      const id = `cb-clip-deck-${item.k}`;
      let cp = this.clips.get(item.k);
      if (!cp || cp.firstChild.tagName !== shape) {
        if (cp) cp.remove();
        cp = document.createElementNS(SVGNS, 'clipPath');
        cp.setAttribute('id', id);
        cp.appendChild(document.createElementNS(SVGNS, shape));
        this.group.ownerSVGElement.querySelector('defs').appendChild(cp);
        this.clips.set(item.k, cp);
      }
      if (item.circle) {
        const [cx, cy, r] = item.circle;
        Renderer.set(cp.firstChild, { cx, cy, r });
      } else {
        const [x, y, w, h] = item.clip;
        Renderer.set(cp.firstChild, { x, y, width: w, height: h });
      }
      return id;
    }

    static set(n, attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === null || v === undefined) n.removeAttribute(k);
        else if (n.getAttribute(k) !== String(v)) n.setAttribute(k, v);
      }
    }

    render(items, images) {
      const used = new Set();
      let before = null;
      for (const item of items) {
        let n;
        if (item.t === 'rect') {
          n = this.node(item, 'rect');
          Renderer.set(n, { x: item.x, y: item.y, width: item.w, height: item.h, rx: item.r || null,
                            fill: item.fill, stroke: item.stroke || null, 'stroke-width': item.stroke ? item.sw : null });
        } else if (item.t === 'circle') {
          n = this.node(item, 'circle');
          Renderer.set(n, { cx: item.cx, cy: item.cy, r: item.r, fill: item.fill || 'none',
                            stroke: item.stroke || null, 'stroke-width': item.stroke ? item.sw : null });
        } else if (item.t === 'img') {
          n = this.node(item, 'image');
          const href = item.src ? this.cfg.assets[item.src].url : (images[item.upload] || {}).url;
          Renderer.set(n, { href, x: item.x, y: item.y, width: item.w, height: item.h,
                            'clip-path': item.circle ? `url(#${this.clipFor(item)})` : null });
        } else if (item.t === 'text') {
          n = this.node(item, 'text');
          Renderer.set(n, { x: item.x, y: item.y, 'font-size': item.size, fill: item.fill,
                            'font-family': T().FACES[item.style], 'letter-spacing': item.spacing || null });
          if (n.textContent !== item.text) n.textContent = item.text;
        } else if (item.t === 'para') {
          n = this.node(item, 'g');   // its text, and an <image> per inline icon
          T().draw(n, item.laid, item.x, item.top, item.w, item.fill, item.align);
          // Too long for its box even at the smallest size: trimmed to the box.
          Renderer.set(n, { 'clip-path': item.clip ? `url(#${this.clipFor(item)})` : null });
        }
        used.add(item.k);
        const next = before ? before.nextSibling : this.group.firstChild;
        if (next !== n) this.group.insertBefore(n, next);
        before = n;
      }
      for (const [k, n] of this.nodes) {
        if (!used.has(k)) { n.remove(); this.nodes.delete(k); }
      }
    }

    clear() {
      this.render([], {});
    }
  }

  window.CardDeck = { displayList, barColor, Renderer };
})();
