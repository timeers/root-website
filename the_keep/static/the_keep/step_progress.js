/* A builder's step progress bar: a button per step on a pill-shaped track,
   with a highlight that slides to the current step. Shared by the Map Builder
   (map_builder.js, prefix 'mb') and the Card Builder (card_builder.js, prefix
   'cb'); each styles its own bar (map_builder.css / card_builder.css) with the
   prefixed classes this makes.

   StepProgress.create({bar, thumb, steps, prefix, current, onSelect, slots?})
   builds the buttons (steps: [{name, short?}]) and returns {fit, place,
   setSteps}: call fit and place after the current step changes (the caller sets
   the buttons' active/done classes). setSteps(steps, slots?) swaps the buttons
   for another list. `slots` (default: the number of steps) sizes the track: more
   slots than steps leaves the rest of it empty, for steps not known yet. */
(function () {
  'use strict';

  // The highlight covers the current step's number and name, centred on them.
  // A long name can be wider than its share of the bar (it spills over both
  // sides, centred), so the highlight is measured from the text, never
  // narrower than the step's own share.
  const THUMB_PAD = 12;     // px either side of the text
  const THUMB_INSET = 3;    // the bar's padding

  function create({ bar, thumb, steps, prefix, current, onSelect, slots }) {
    const P = prefix;
    // The steps' names: full, else short, else none (just the numbers): the
    // longest that fits in every step's share of the bar, with a little room
    // either side. (The highlight may reach a little past its share: place.)
    const MODES = [`${P}-names-full`, `${P}-names-short`, `${P}-names-none`];
    // px either side of a step's number and name, by mode: short names need
    // more (at their narrowest they crowd the numbers: numbers only, then).
    const ROOM = { [MODES[0]]: 4, [MODES[1]]: 10 };
    let namesWidth = null;

    function setSteps(list, count) {
      bar.querySelectorAll('[data-step]').forEach(btn => btn.remove());
      bar.style.setProperty(`--${P}-steps`, Math.max(count || 0, list.length));
      list.forEach((s, i) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.setAttribute('role', 'listitem');
        btn.dataset.step = i;
        btn.innerHTML = `<span class="${P}-step-num"></span><span class="${P}-step-name"></span>`;
        btn.querySelector(`.${P}-step-num`).textContent = i + 1;
        const name = btn.querySelector(`.${P}-step-name`);
        if (s.short) {
          name.innerHTML = `<span class="${P}-name-full"></span><span class="${P}-name-short"></span>`;
          name.querySelector(`.${P}-name-full`).textContent = s.name;
          name.querySelector(`.${P}-name-short`).textContent = s.short;
        } else {
          name.textContent = s.name;
        }
        btn.addEventListener('click', () => onSelect(i));
        bar.appendChild(btn);
      });
      namesWidth = null;   // re-fit the names to the new list
    }
    setSteps(steps, slots);

    function fit() {
      if (!bar.clientWidth || bar.clientWidth === namesWidth) return;
      namesWidth = bar.clientWidth;
      const parts = `.${P}-step-num, .${P}-name-full, .${P}-name-short, .${P}-step-name:not(:has(span))`;
      const fits = (room) => [...bar.querySelectorAll('[data-step]')].every(btn => {
        let used = 0, shown = 0;
        for (const child of btn.querySelectorAll(parts)) {
          const w = child.getBoundingClientRect().width;
          if (w) { used += w; shown++; }
        }
        const gap = parseFloat(getComputedStyle(btn).columnGap) || 0;
        return used + gap * Math.max(shown - 1, 0) + 2 * room <= btn.clientWidth;
      });
      for (const mode of MODES) {
        bar.classList.remove(...MODES);
        bar.classList.add(mode);
        if (mode === MODES[2] || fits(ROOM[mode])) break;
      }
    }

    function place() {
      const btn = bar.querySelector(`[data-step="${current()}"]`);
      if (!thumb || !btn) return;
      const area = bar.getBoundingClientRect();
      if (!area.width) return;   // hidden (read-only): nothing to place
      const cell = btn.getBoundingClientRect();
      let left = Infinity, right = -Infinity;
      for (const child of btn.children) {   // the number and the name (whichever of its labels shows)
        const r = child.getBoundingClientRect();
        if (!r.width) continue;
        left = Math.min(left, r.left);
        right = Math.max(right, r.right);
      }
      const centre = left < right ? (left + right) / 2 : cell.left + cell.width / 2;
      const textWidth = left < right ? right - left + 2 * THUMB_PAD : 0;
      const width = Math.min(Math.max(cell.width, textWidth), area.width - 2 * THUMB_INSET);
      // Centred on the text, but kept inside the bar (the first and last steps).
      const x = Math.min(Math.max(centre - area.left - width / 2, THUMB_INSET), area.width - THUMB_INSET - width);
      thumb.style.left = `${x}px`;
      thumb.style.width = `${width}px`;
    }

    window.addEventListener('resize', () => { fit(); place(); });
    // The step names' font (and so their widths) may load after the first layout.
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(() => { namesWidth = null; fit(); place(); });
    }
    return { fit, place, setSteps };
  }

  window.StepProgress = { create };
})();
