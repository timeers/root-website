/* Wrapped card text for the Card Builder's preview: the browser half of
   the_keep/services/card_text.py, which lays the same text out for the real
   render. The rules (faces, greedy wrap, centring, leading, fit) are described
   there; keep the two in step.

   CardText.ready()            resolves once the four faces have loaded (until
                               then canvas measures a fallback font)
   CardText.layout(html, maxW, maxH, sizeMax, sizeMin)
                               -> {size, height, width, overflow, lines: [{width, pieces: [[text, style, x]]}]}
   CardText.draw(textNode, laid, x, top, width, color, align)
                               fills an SVG <text> with one <tspan> per piece,
                               lines centred or (align 'left') flush left */
(function () {
  'use strict';

  const FACES = { r: 'cb-baskerville', b: 'cb-baskerville-bold', i: 'cb-baskerville-italic',
                  bi: 'cb-baskerville-bolditalic', lum: 'cb-luminari' };
  const LEADING = 1.15;
  const ASCENT = 0.75;
  const SIZE_STEP = 0.25;
  const WIDTH_TOLERANCE = 0.01;
  const MEASURE_PX = 1000;      // measured big, then scaled to 1 pt
  const SVGNS = 'http://www.w3.org/2000/svg';

  const canvas = document.createElement('canvas').getContext('2d');
  try { canvas.fontKerning = 'none'; } catch (e) { /* older browsers */ }
  try { canvas.textRendering = 'optimizeSpeed'; } catch (e) { /* no ligatures where supported */ }

  const unitCache = new Map();
  function unitWidth(text, style) {
    const key = style + '\u0000' + text;
    if (!unitCache.has(key)) {
      canvas.font = `${MEASURE_PX}px "${FACES[style]}"`;
      unitCache.set(key, canvas.measureText(text).width / MEASURE_PX);
    }
    return unitCache.get(key);
  }

  function ready() {
    if (!document.fonts || !document.fonts.load) return Promise.resolve();
    return Promise.all(Object.values(FACES).map(f => document.fonts.load(`${MEASURE_PX}px "${f}"`)))
      .then(() => unitCache.clear(), () => unitCache.clear());
  }

  // [[text, style] | null]: styled runs, null for a line break (card_text.parse_runs).
  function parseRuns(html) {
    const root = document.createElement('div');
    root.innerHTML = html || '';
    const runs = [];
    (function walk(node, bold, italic) {
      for (const child of node.childNodes) {
        if (child.nodeType === Node.TEXT_NODE) {
          const text = child.nodeValue.replace(/​/g, '').replace(/ /g, ' ').replace(/\s+/g, ' ');
          if (text) runs.push([text, (bold ? 'b' : '') + (italic ? 'i' : '') || 'r']);
        } else if (child.nodeType === Node.ELEMENT_NODE) {
          const tag = child.tagName.toLowerCase();
          if (tag === 'br') { runs.push(null); continue; }
          walk(child, bold || tag === 'strong' || tag === 'b', italic || tag === 'em' || tag === 'i');
        }
      }
    })(root, false, false);
    const out = [];
    for (const run of runs) {
      if (run === null) { out.push(null); continue; }
      let [text, style] = run;
      const last = out[out.length - 1];
      if (last && last[0].endsWith(' ') && text.startsWith(' ')) text = text.slice(1);
      if (text) out.push([text, style]);
    }
    return out;
  }

  function paragraphs(runs) {
    const paras = [[]];
    for (const run of runs) {
      if (run === null) paras.push([]);
      else paras[paras.length - 1].push(run);
    }
    return paras;
  }

  function words(para) {
    const out = [];
    let current = [];
    for (const [text, style] of para) {
      text.split(' ').forEach((chunk, i) => {
        if (i > 0 && current.length) { out.push(current); current = []; }
        if (chunk) current.push([chunk, style]);
      });
    }
    if (current.length) out.push(current);
    return out;
  }

  function wrap(paras, size, maxW) {
    const space = unitWidth(' ', 'r') * size;
    const lines = [];
    for (const para of paras) {
      let line = [], lineW = 0;
      for (const word of words(para)) {
        const wordW = word.reduce((w, [t, s]) => w + unitWidth(t, s), 0) * size;
        if (line.length && lineW + space + wordW > maxW + WIDTH_TOLERANCE) {
          lines.push([line, lineW]);
          line = [];
          lineW = 0;
        }
        lineW = line.length ? lineW + space + wordW : wordW;
        line.push([word, wordW]);
      }
      lines.push([line, lineW]);
    }
    return { lines, space };
  }

  const blockHeight = (n, size) => (n ? (n - 1) * size * LEADING + size : 0);

  function layout(html, maxW, maxH, sizeMax, sizeMin) {
    const paras = paragraphs(parseRuns(html));
    let size = sizeMax;
    let result, fits;
    for (;;) {
      result = wrap(paras, size, maxW);
      const widest = Math.max(0, ...result.lines.map(l => l[1]));
      fits = blockHeight(result.lines.length, size) <= maxH + WIDTH_TOLERANCE && widest <= maxW + WIDTH_TOLERANCE;
      if (fits || size - SIZE_STEP < sizeMin - 1e-9) break;
      size = Math.round((size - SIZE_STEP) * 10000) / 10000;
    }
    let lines = result.lines.map(([ws, lineW]) => {
      const pieces = [];
      let x = 0;
      ws.forEach(([word], i) => {
        if (i) x += result.space;
        for (const [text, style] of word) {
          pieces.push([text, style, x]);
          x += unitWidth(text, style) * size;
        }
      });
      return { width: lineW, pieces };
    });
    if (!lines.some(l => l.pieces.length)) lines = [];
    return { size, height: blockHeight(lines.length, size), width: Math.max(0, ...lines.map(l => l.width)), lines,
             overflow: lines.length > 0 && !fits };
  }

  // Fill an SVG <text> with the layout, centred across [x, x + width], the block
  // starting at `top` (card_text.draw).
  function draw(textNode, laid, x, top, width, color, align = 'center') {
    textNode.textContent = '';
    textNode.setAttribute('fill', color || '#000000');
    textNode.setAttribute('font-size', laid.size);
    laid.lines.forEach((line, i) => {
      const baseline = top + ASCENT * laid.size + i * laid.size * LEADING;
      const left = align === 'left' ? x : x + (width - line.width) / 2;
      for (const [text, style, dx] of line.pieces) {
        const span = document.createElementNS(SVGNS, 'tspan');
        span.setAttribute('x', left + dx);
        span.setAttribute('y', baseline);
        span.setAttribute('font-family', FACES[style]);
        span.textContent = text;
        textNode.appendChild(span);
      }
    });
  }

  window.CardText = { ready, layout, draw, parseRuns, unitWidth, FACES, LEADING, ASCENT };
})();
