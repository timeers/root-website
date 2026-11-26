/* The Card Builder's Deck format in the browser: the preview half of
   the_keep/services/card_deck.py. displayList mirrors card_deck.display_list
   piece for piece (same LAYOUT numbers, from config.deck), and Renderer draws the
   pieces as SVG, reusing each piece's node by key so images never reload.

   CardDeck.displayList(design, images, W, H, cfg) -> [piece]
   new CardDeck.Renderer(group, cfg).render(pieces, images) */
(function () {
  'use strict';

  const SVGNS = 'http://www.w3.org/2000/svg';
  const T = () => window.CardText;

  function contain(x, y, w, h, iw, ih) {
    const scale = Math.min(w / iw, h / ih);
    const dw = iw * scale, dh = ih * scale;
    return [x + (w - dw) / 2, y + (h - dh) / 2, dw, dh];
  }

  function displayList(design, images, W, H, cfg) {
    const L = cfg.layout, C = cfg.colors, A = cfg.assets;
    const deck = design.deck;
    const items = [];

    const img = (key, name, x, y, w, h) => {
      const a = A[name];
      if (!a) return false;
      const [cx, cy, cw, ch] = contain(x, y, w, h, a.w, a.h);
      items.push({ t: 'img', k: key, src: name, x: cx, y: cy, w: cw, h: ch });
      return true;
    };
    const imgStretch = (key, name, x, y, w, h) => {
      if (!A[name]) return false;
      items.push({ t: 'img', k: key, src: name, x, y, w, h });
      return true;
    };
    const lineX = (text, style, size, x, anchor) => {
      const width = T().unitWidth(text, style) * size;
      return anchor === 'end' ? x - width : anchor === 'middle' ? x - width / 2 : x;
    };
    const text = (key, str, style, size, x, baseline, anchor = 'start', fill = cfg.ink) => {
      items.push({ t: 'text', k: key, text: str, style, size, x: lineX(str, style, size, x, anchor), y: baseline, fill });
    };
    const costIcon = (key, cost, x, y, size) => {
      if (!img(key, `cost/${cost}`, x, y, size, size)) {
        items.push({ t: 'rect', k: key, x, y, w: size, h: size, r: size * 0.15,
                     fill: C.wild, stroke: C.plank_edge, sw: 0.5 });
        text(key + '-q', '?', 'b', size * 0.7, x + size / 2, y + size * 0.75, 'middle');
      }
    };
    const plank = (key, name, x, y, w, h) => {
      if (!imgStretch(key, name, x, y, w, h)) {
        items.push({ t: 'rect', k: key, x, y, w, h, r: 1.5, fill: C.plank, stroke: C.plank_edge, sw: 0.6 });
      }
    };
    const box = (key, style, x, y, w, h) => {
      if (!imgStretch(key, `box/${style}`, x, y, w, h)) {
        items.push({ t: 'rect', k: key, x, y, w, h, r: 1, fill: style === 'stone' ? C.stone : C.parchment,
                     stroke: C.box_edge, sw: 0.8 });
      }
    };
    const bar = () => {
      items.push({ t: 'rect', k: 'bar', x: 0, y: 0, w: W, h: L.bar.h * H, fill: deck.bar_color });
      imgStretch('bar-texture', 'bar_texture', 0, 0, W, L.bar.h * H);
    };
    const suitCircle = () => {
      const c = L.circle, r = c.r * W;
      img('suit', `suit/${deck.suit}`, c.cx * W - r, c.cy * H - r, 2 * r, 2 * r);
    };
    const barText = () => {
      const str = cfg.bar_text[deck.kind];
      if (str) text('bar-text', str, 'lum', L.bar_text.size, L.bar_text.right * W, L.bar_text.baseline * H, 'end');
    };
    const titleSize = (title, maxW) => {
      const unit = T().unitWidth(title, 'lum');
      return unit <= 0 ? L.title.size : Math.max(L.title.min, Math.min(L.title.size, maxW / unit));
    };
    const reward = (key, kind, src, x, y, size) => {
      if (kind === 'item') img(key, `reward/item/${src.item}`, x, y, size, size);
      else if (kind === 'card') img(key, 'reward/card', x, y, size, size);
      else if (kind === 'vp') {
        if (A['reward/vp']) {
          img(key, 'reward/vp', x, y, size, size);
          text(key + '-n', `+${src.value}`, 'b', size * 0.42, x + size / 2, y + size * 0.62, 'middle');
        } else {
          img(key, `reward/vp/${src.value}`, x, y, size, size);
        }
      } else if (kind === 'image') {
        const [cx, cy, cw, ch] = contain(x, y, size, size, src.width, src.height);
        items.push({ t: 'img', k: key, upload: src.key, x: cx, y: cy, w: cw, h: ch });
      }
    };
    const drawableRewards = () => {
      const out = [];
      for (const r of deck.craft.rewards.slice(0, cfg.limits.rewards)) {
        if (r.kind === 'image') {
          const up = images[r.image];
          if (up && up.width && up.height) out.push(['image', up]);
        } else {
          out.push([r.kind, r]);
        }
      }
      return out;
    };
    // card_deck._grow_box
    const growBox = (spec, style, title, body) => {
      const x0 = spec.left * W, x1 = spec.right * W;
      const padX = spec.pad_x * W, padY = spec.pad_y * H;
      const innerW = x1 - x0 - 2 * padX;
      const maxInnerH = spec.max_h * H - 2 * padY;
      const tSize = title ? titleSize(title, innerW) : 0;
      const titleH = tSize;
      let gap = title ? L.title.gap * H : 0;
      let bodyH = 0, laid = null, rewards = null, instr = null;
      if (body[0] === 'para' && body[1]) {
        laid = T().layout(body[1], innerW, maxInnerH - titleH - gap, L.text.size, L.text.min);
        bodyH = laid.height;
      } else if (body[0] === 'rewards') {
        rewards = body[1];
        const icon = L.rewards.icon * W;
        if (body[2]) instr = T().layout(body[2], L.rewards.instruction_w * W, icon, L.rewards.instruction_size, L.text.min);
        bodyH = (rewards.length || (instr && instr.lines.length)) ? icon : 0;
      }
      if (!bodyH) gap = 0;
      const contentH = titleH + gap + bodyH;
      const boxH = Math.min(Math.max(contentH + 2 * padY, spec.min_h * H), spec.max_h * H);
      const top = spec.bottom * H - boxH;
      box('box', style, x0, top, x1 - x0, boxH);
      let y = top + (boxH - contentH) / 2;
      if (title) {
        text('title', title, 'lum', tSize, (x0 + x1) / 2, y + T().ASCENT * tSize, 'middle');
        y += titleH + gap;
      }
      if (laid && laid.lines.length) {
        items.push({ t: 'para', k: 'text', laid, x: x0 + padX, top: y, w: innerW, fill: cfg.ink });
      } else if (body[0] === 'rewards' && bodyH) {
        const icon = L.rewards.icon * W, rgap = L.rewards.gap * W;
        const instrW = instr && instr.lines.length ? instr.width : 0;
        const rowW = rewards.length * icon + Math.max(rewards.length - 1, 0) * rgap
          + (instrW && rewards.length ? rgap + instrW : instrW);
        let x = (x0 + x1) / 2 - rowW / 2;
        rewards.forEach(([kind, src], i) => {
          reward(`reward-${i + 1}`, kind, src, x, y, icon);
          x += icon + rgap;
        });
        if (instrW) {
          items.push({ t: 'para', k: 'instruction', laid: instr, x, top: y + (icon - instr.height) / 2, w: instrW, fill: cfg.ink });
        }
      }
    };
    const costs = () => {
      const cost = deck.craft.cost;
      if (!cost.length) return;
      let s = L.top_cost;
      let icon = s.icon * W, gap = s.gap * W, pad = s.pad * W;
      const w = cost.length * icon + (cost.length - 1) * gap + 2 * pad;
      let x = s.right * W - w, y = s.top * H;
      plank('top-plank', 'plank/top', x, y, w, icon + 2 * pad);
      cost.forEach((c, i) => costIcon(`top-cost-${i}`, c, x + pad + i * (icon + gap), y + pad, icon));
      s = L.side_cost;
      icon = s.icon * W; gap = s.gap * W; pad = s.pad * W;
      const h = cost.length * icon + (cost.length - 1) * gap + 2 * pad;
      x = s.left * W; y = s.bottom * H - h;
      plank('side-plank', 'plank/side', x, y, icon + 2 * pad, h);
      cost.forEach((c, i) => costIcon(`side-cost-${i}`, c, x + pad, y + pad + i * (icon + gap), icon));
    };

    if (deck.kind === 'dominance') {
      items.push({ t: 'rect', k: 'paper', x: 0, y: 0, w: W, h: H, fill: C.dominance_paper });
      bar();
      imgStretch('template', `dominance/${deck.suit}`, 0, 0, W, H);
      suitCircle();
      barText();
      const s = L.dominance_box;
      const x0 = s.left * W, x1 = s.right * W, top = s.top * H, bottom = s.bottom * H;
      if (!A[`dominance/${deck.suit}`]) box('box', 'stone', x0, top, x1 - x0, bottom - top);
      const padX = s.pad_x * W, padY = s.pad_y * H;
      if (deck.text) {
        const laid = T().layout(deck.text, x1 - x0 - 2 * padX, bottom - top - 2 * padY, L.text.size + 1, L.text.min);
        items.push({ t: 'para', k: 'text', laid, x: x0 + padX, top: top + (bottom - top - laid.height) / 2,
                     w: x1 - x0 - 2 * padX, fill: cfg.ink });
      }
      return items;
    }
    bar();
    suitCircle();
    if (deck.kind === 'ambush') {
      barText();
      growBox(L.ambush_box, 'ambush', '', ['para', deck.text]);
      return items;
    }
    costs();
    const craft = deck.craft;
    const body = craft.type === 'item' ? ['rewards', drawableRewards(), craft.instruction] : ['para', deck.text];
    growBox(L.box, cfg.box_style[craft.type], deck.title, body);
    return items;
  }

  // Draws pieces into an SVG <g>, one node per piece key, kept between draws.
  class Renderer {
    constructor(group, cfg) {
      this.group = group;
      this.cfg = cfg;
      this.nodes = new Map();   // key -> node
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
        } else if (item.t === 'img') {
          n = this.node(item, 'image');
          const href = item.src ? this.cfg.assets[item.src].url : (images[item.upload] || {}).url;
          Renderer.set(n, { href, x: item.x, y: item.y, width: item.w, height: item.h });
        } else if (item.t === 'text') {
          n = this.node(item, 'text');
          Renderer.set(n, { x: item.x, y: item.y, 'font-size': item.size, fill: item.fill,
                            'font-family': T().FACES[item.style] });
          if (n.textContent !== item.text) n.textContent = item.text;
        } else if (item.t === 'para') {
          n = this.node(item, 'text');
          T().draw(n, item.laid, item.x, item.top, item.w, item.fill);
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

  window.CardDeck = { displayList, Renderer };
})();
