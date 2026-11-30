/* The Card Builder's "what kind of card?" chooser on the deck pages
   (includes/card_format_picker.html, testers only).

   CardChooser.open({simple, action})
     simple   called for the Simple option (an image-only card: the page's own
              add or edit modal); the option is hidden without it. It runs once
              the chooser has closed, so the two modals never stack.
     action   the URL the template options post `format` to (a new card, or an
              existing card's build/start/). */
(function () {
  'use strict';

  const el = document.getElementById('cb-chooser');
  if (!el) return;
  // Bootstrap loads after the page content, so the modal is looked up when used.
  const modal = () => bootstrap.Modal.getOrCreateInstance(el);
  const form = el.querySelector('form');
  const simpleBtn = el.querySelector('[data-cb-simple]');
  let onSimple = null;

  simpleBtn.addEventListener('click', () => {
    const run = onSimple;
    onSimple = null;
    el.addEventListener('hidden.bs.modal', () => run && run(), { once: true });
    modal().hide();
  });

  form.addEventListener('submit', () => {
    // One card per press: the options stay disabled until the page changes.
    setTimeout(() => form.querySelectorAll('button').forEach(b => { b.disabled = true; }));
  });

  function open({ simple, action }) {
    onSimple = simple || null;
    simpleBtn.hidden = !simple;
    form.action = action;
    form.querySelectorAll('button').forEach(b => { b.disabled = false; });
    modal().show();
  }

  window.CardChooser = { open };
})();
