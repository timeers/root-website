/* On-card text fields for the Card Builder (card_builder.js): a contenteditable
   placed over the card's own text, in its faces and sizes.

   Rich fields (a Deck card's effect) get the Forge faction editor's tools, as
   forge_editor.js gives its track and legend fields (that file is unchanged):
   a mini toolbar above the field (Bold, Italic, Bold Italic) and the inline
   icon picker, a popover under the field on desktop and a bar pinned above the
   keyboard on phones. Styles and icons go through window.forgeRichText, so the
   field saves the same HTML (forgeRichText.serialize) as the Forge's editors.

   CardTextEditor.create({host, icons, order, labels})
     host    the element the toolbar and picker are placed in (position: relative)
     icons   {key: url} the inline icons
     order   the icons' keys, in picker order (a Forge faction's own icons first)
     labels  {key: name} the icons' tooltips (a custom icon's name; else its key)
   -> {attach(field, {rich, single, maxLength, toolbarAt, onInput}), hide(), place()}
       attach   wires a field once; onInput(value) gets its HTML (rich) or text;
                toolbarAt() (optional) gives the element whose place the toolbar
                takes instead of sitting just above the field
       hide     closes the toolbar and picker */
(function () {
  'use strict';

  const STYLES = [
    { style: 'bold', html: '<b>B</b>', title: 'Bold' },
    { style: 'italic', html: '<i>i</i>', title: 'Italic' },
    { style: 'bolditalic', html: '<b><i>Bi</i></b>', title: 'Bold Italic' },
  ];

  // forge_editor.js isMobileLike: a touch screen or a narrow one.
  const isMobileLike = () =>
    (window.matchMedia && window.matchMedia('(pointer: coarse)').matches) || window.innerWidth < 768;

  function create({ host, icons, order, labels = {} }) {
    const rt = () => window.forgeRichText;
    let active = null;        // the field being edited (rich only)
    let toolbarAt = null;     // its toolbarAt option
    let savedRange = null;    // its caret, kept while a tool button has the press
    let vvHandler = null;

    // The mini toolbar, above the field.
    const toolbar = document.createElement('div');
    toolbar.className = 'forge-mini-toolbar cb-mini-toolbar';
    toolbar.hidden = true;
    for (const s of STYLES) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.dataset.style = s.style;
      btn.title = s.title;
      btn.setAttribute('aria-label', s.title);
      btn.innerHTML = s.html;
      toolbar.appendChild(btn);
    }
    host.appendChild(toolbar);

    // The icon picker: under the field, or pinned above the keyboard.
    const picker = document.createElement('div');
    picker.className = 'forge-icon-picker cb-icon-picker';
    picker.hidden = true;
    const panel = document.createElement('div');
    panel.className = 'forge-icon-picker__panel';
    for (const key of order || Object.keys(icons)) {
      if (!icons[key]) continue;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'forge-icon-picker__btn';
      btn.dataset.iconKey = key;
      btn.title = labels[key] || key;
      btn.setAttribute('aria-label', labels[key] || key);
      const img = document.createElement('img');
      img.src = icons[key];
      img.alt = '';
      btn.appendChild(img);
      panel.appendChild(btn);
    }
    picker.appendChild(panel);
    host.appendChild(picker);

    // A press on a tool keeps the caret in the field (no blur).
    for (const tools of [toolbar, picker]) {
      tools.addEventListener('mousedown', (evt) => evt.preventDefault());
      tools.addEventListener('touchstart', (evt) => {
        if (evt.target.closest('button')) evt.preventDefault();
      }, { passive: false });
    }

    function restoreRange() {
      const sel = window.getSelection();
      let range = savedRange;
      if (!range || !active.contains(range.startContainer) || !active.contains(range.endContainer)) {
        range = document.createRange();
        range.selectNodeContents(active);
        range.collapse(false);
      }
      sel.removeAllRanges();
      sel.addRange(range);
      return range;
    }

    toolbar.addEventListener('click', (evt) => {
      const btn = evt.target.closest('button[data-style]');
      if (!btn || !active || !rt()) return;
      restoreRange();
      if (btn.dataset.style === 'bolditalic') rt().applyBoldItalicAt(active);
      else rt().applyStyleAt(active, btn.dataset.style);
      active.dispatchEvent(new Event('input', { bubbles: true }));
      refreshToolbar();
    });

    picker.addEventListener('click', (evt) => {
      const btn = evt.target.closest('button[data-icon-key]');
      if (!btn || !active) return;
      const key = btn.dataset.iconKey;
      const range = restoreRange();
      const img = document.createElement('img');
      img.setAttribute('data-forge-image', key);
      img.src = icons[key];
      img.alt = key;
      img.className = 'inline-icon';
      range.deleteContents();
      range.insertNode(img);
      const after = document.createRange();
      after.setStartAfter(img);
      after.collapse(true);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(after);
      savedRange = after.cloneRange();
      active.focus();
      active.dispatchEvent(new Event('input', { bubbles: true }));
    });

    // forge_editor.js refreshMiniToolbarActiveState: B, I and BI exclude each other.
    function refreshToolbar() {
      if (!active || !rt() || !rt().activeStylesAt) return;
      const on = rt().activeStylesAt(active);
      const both = !!(on.bold && on.italic);
      const show = { bold: !!on.bold && !both, italic: !!on.italic && !both, bolditalic: both };
      toolbar.querySelectorAll('button[data-style]').forEach((btn) => {
        btn.dataset.active = show[btn.dataset.style] ? 'true' : 'false';
      });
    }

    function place() {
      if (!active) return;
      const r = active.getBoundingClientRect(), h = host.getBoundingClientRect();
      const clampLeft = (left, width) => Math.min(Math.max(left, 4), Math.max(4, h.width - width - 4));
      // The toolbar sits above the field, or in the place it was given.
      const tw = toolbar.offsetWidth || 120;
      const at = toolbarAt && toolbarAt();
      if (at) {
        const a = at.getBoundingClientRect();
        toolbar.style.left = `${clampLeft(a.left - h.left + (a.width - tw) / 2, tw)}px`;
        toolbar.style.top = `${a.top - h.top + (a.height - toolbar.offsetHeight) / 2}px`;
      } else {
        toolbar.style.left = `${clampLeft(r.left - h.left + (r.width - tw) / 2, tw)}px`;
        toolbar.style.top = `${r.top - h.top - toolbar.offsetHeight - 6}px`;
      }
      // The picker: a bar above the keyboard on phones, else under the field.
      const mobile = isMobileLike();
      picker.classList.toggle('forge-icon-picker--keyboard', mobile);
      if (mobile) {
        picker.style.position = 'fixed';
        picker.style.left = '0';
        picker.style.right = '0';
        picker.style.top = 'auto';
        picker.style.bottom = '0';
        watchViewport();
      } else {
        unwatchViewport();
        const pw = panel.offsetWidth || 280;
        picker.style.position = 'absolute';
        picker.style.left = `${clampLeft(r.left - h.left + (r.width - pw) / 2, pw)}px`;
        picker.style.top = `${r.bottom - h.top + 6}px`;
        picker.style.right = '';
        picker.style.bottom = '';
      }
    }

    // forge_editor.js attachViewportListener: follow the soft keyboard.
    function watchViewport() {
      if (vvHandler || !window.visualViewport) return;
      let raf = 0;
      const update = () => {
        raf = 0;
        const vv = window.visualViewport;
        picker.style.bottom = `${Math.max(0, window.innerHeight - vv.height - vv.offsetTop)}px`;
      };
      vvHandler = () => { if (!raf) raf = requestAnimationFrame(update); };
      window.visualViewport.addEventListener('resize', vvHandler);
      window.visualViewport.addEventListener('scroll', vvHandler);
      update();
    }
    function unwatchViewport() {
      if (!vvHandler || !window.visualViewport) return;
      window.visualViewport.removeEventListener('resize', vvHandler);
      window.visualViewport.removeEventListener('scroll', vvHandler);
      vvHandler = null;
    }

    function hide() {
      toolbar.hidden = true;
      picker.hidden = true;
      unwatchViewport();
      active = null;
      savedRange = null;
    }

    document.addEventListener('selectionchange', () => {
      if (!active) return;
      const sel = window.getSelection();
      if (!sel || sel.rangeCount === 0) return;
      const range = sel.getRangeAt(0);
      if (!active.contains(range.startContainer)) return;
      savedRange = range.cloneRange();
      if (rt() && rt().maintainPendingMark) rt().maintainPendingMark(active);
      refreshToolbar();
    });
    window.addEventListener('resize', () => { if (active) place(); });

    function attach(field, { rich = false, single = false, maxLength = 0, toolbarAt: at = null, onInput }) {
      field.contentEditable = 'true';
      field.spellcheck = true;
      field.setAttribute('role', 'textbox');
      if (!single) field.setAttribute('aria-multiline', 'true');
      field.addEventListener('keydown', (evt) => {
        if (evt.key === 'Enter' && single) { evt.preventDefault(); field.blur(); }
        if (evt.key === 'Escape') field.blur();
      });
      // Pasted text comes in plain, as a single line where only one is allowed.
      field.addEventListener('paste', (evt) => {
        evt.preventDefault();
        let text = (evt.clipboardData || window.clipboardData).getData('text/plain') || '';
        if (single) text = text.replace(/\s*\n\s*/g, ' ');
        document.execCommand('insertText', false, text);
      });
      field.addEventListener('input', () => {
        if (!rich && maxLength && field.textContent.length > maxLength) {
          field.textContent = field.textContent.slice(0, maxLength);
          const range = document.createRange();
          range.selectNodeContents(field);
          range.collapse(false);
          const sel = window.getSelection();
          sel.removeAllRanges();
          sel.addRange(range);
        }
        const value = rich && rt() ? rt().serialize(field) : field.textContent.replace(/ /g, ' ');
        onInput(value);
        if (active === field) place();
      });
      field.addEventListener('focus', () => {
        if (!rich) { hide(); return; }
        active = field;
        toolbarAt = at;
        toolbar.hidden = false;
        picker.hidden = !panel.children.length;
        place();
        refreshToolbar();
      });
      field.addEventListener('blur', () => {
        // A press on a tool keeps focus (mousedown is cancelled), so a blur means
        // the user went elsewhere.
        if (active === field) hide();
      });
    }

    return { attach, hide, place: () => place() };
  }

  window.CardTextEditor = { create };
})();
