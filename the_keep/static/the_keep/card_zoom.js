/* Click a card on a deck page to see it zoomed in a modal
   (includes/card_zoom_modal.html). A card is any .card-hover element with
   data-card-id, -name, -text, -image and, optionally, -faqs (JSON [{q, a}]);
   its tags are the .lg-faction-icon images in it. Clicks on its buttons (Edit, Delete) don't open it. A page opened
   with ?highlight_card=<id> opens that card. */
(function () {
  'use strict';

  const modal = document.getElementById('cardDetailModal');
  if (!modal) return;
  const $ = (id) => document.getElementById(id);
  const copyIcon = $('copy-card-link-icon');
  const parse = (raw) => { try { return JSON.parse(raw || '[]') || []; } catch (e) { return []; } };

  function show(card) {
    const d = card.dataset;
    if (copyIcon) {
      const url = new URL(window.location.href);
      url.searchParams.set('highlight_card', d.cardId);
      url.hash = '';
      copyIcon.dataset.cardUrl = url.toString();
    }
    $('card-detail-name').textContent = d.cardName || '';
    $('card-detail-image').src = d.cardImage || '';

    const text = (d.cardText || '').trim();
    $('card-detail-text').textContent = text;
    $('card-detail-text-container').style.display = text ? 'block' : 'none';

    // The card's own tag icons (the row draws them with their real static URLs).
    const tags = $('card-detail-tags');
    tags.textContent = '';
    for (const icon of card.querySelectorAll('img.lg-faction-icon')) {
      const img = document.createElement('img');
      img.className = 'lg-faction-icon';
      img.src = icon.src;
      img.alt = icon.alt;
      img.style.margin = '0 8px';
      tags.appendChild(img);
    }

    // Written as text: an FAQ's words never become markup.
    const faqs = parse(d.cardFaqs);
    const list = $('card-detail-faqs');
    list.textContent = '';
    for (const faq of faqs) {
      const div = document.createElement('div');
      div.className = 'mb-2 p-2 border rounded';
      const q = document.createElement('strong');
      q.textContent = 'Q:';
      const a = document.createElement('strong');
      a.textContent = 'A:';
      div.append(q, ` ${faq.q || ''}`, document.createElement('br'), a, ` ${faq.a || ''}`);
      list.appendChild(div);
    }
    $('card-detail-faqs-container').style.display = faqs.length ? 'block' : 'none';

    bootstrap.Modal.getOrCreateInstance(modal).show();
  }

  if (copyIcon) {
    copyIcon.addEventListener('click', async function () {
      if (!this.dataset.cardUrl) return;
      try {
        await navigator.clipboard.writeText(this.dataset.cardUrl);
        this.classList.replace('bi-link-45deg', 'bi-clipboard2-check');
        this.classList.add('text-success');
        setTimeout(() => {
          this.classList.replace('bi-clipboard2-check', 'bi-link-45deg');
          this.classList.remove('text-success');
        }, 1700);
      } catch (err) {
        alert('Failed to copy link.');
      }
    });
  }

  document.addEventListener('click', (e) => {
    const card = e.target.closest('.card-hover[data-card-id]');
    if (!card || e.target.closest('button, a, input, label')) return;
    show(card);
  });

  const highlight = new URLSearchParams(window.location.search).get('highlight_card');
  if (highlight) {
    document.addEventListener('DOMContentLoaded', () => {
      const card = document.querySelector(`.card-hover[data-card-id="${CSS.escape(highlight)}"]`);
      if (card) show(card);
    });
  }

  window.CardZoom = { show };
})();
