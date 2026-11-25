// The Links card with icon inputs: the Forge's submit pages
// (the_forge/partials/_submit_links.html) and the Keep's post form
// (the_keep/partials/post_links.html). One of the required links (a thread)
// must be filled in; the other links fold away under "Add more links" until
// one of the required ones is valid. The links are checked in the browser
// before submitting, with the same rules as the_keep.forms.PostCreateForm.
//
// Each card is a [data-link-inputs] element configured by data attributes:
//   data-thread-links   the required links, e.g. "ww_link,fr_link,bgg_link"
//   data-also-counts    links outside the required group that also satisfy
//                       the rule (an admin's Weird Root link)
//   data-missing-message  the message when no required link is filled in
//   data-ww-guild / data-wr-guild / data-fr-guild  Discord guild ids
//   data-open="1"       editing: the more links open, the toggle always shown
//                       and no missing-link check (the server's looser rule)
//   data-toggle-always="1"  the toggle shown from the start (still closed)
// Inside it: [data-link-required] (the required group), [data-link-toggle]
// (its button: [data-link-toggle-btn]) and [data-link-more] (the rest).
// A row hidden with display:none (RootJam, without a RootJam expansion)
// doesn't count.
(function () {
  // Mirrors the server rule in the_keep.forms.discord_thread_guild_error --
  // anchor the whole URL and compare the CAPTURED guild id, rather than
  // searching for the prefix anywhere in the string. Keeping the two in step
  // matters: a looser check here would let the form submit and then fail
  // server-side, which is a worse experience than being told inline.
  var DISCORD_THREAD_RE =
    /^https:\/\/(?:discord\.com|discordapp\.com)\/channels\/(\d+)\/(\d+)(?:\/\d+)?\/?$/;

  function isWellFormedUrl(value) {
    try {
      var u = new URL(value);
      return u.protocol === 'http:' || u.protocol === 'https:';
    } catch (e) {
      return false;
    }
  }

  function list(value) {
    return (value || '').split(',').map(function (s) { return s.trim(); }).filter(Boolean);
  }

  function init(root) {
    var cfg = root.dataset;
    var guildId = cfg.wwGuild || '';
    var wrGuildId = cfg.wrGuild || '';
    var frGuildId = cfg.frGuild || '';
    var threadNames = list(cfg.threadLinks);
    var alsoNames = list(cfg.alsoCounts);
    var open = cfg.open === '1';
    var toggleAlways = open || cfg.toggleAlways === '1';
    var missingMessage = cfg.missingMessage || 'Please add a link to a thread.';

    var requiredBox = root.querySelector('[data-link-required]');
    var toggleWrap = root.querySelector('[data-link-toggle]');
    var btn = root.querySelector('[data-link-toggle-btn]');
    var box = root.querySelector('[data-link-more]');
    var wwInput = root.querySelector('input[name="ww_link"]');

    function isValidWwLink(value) {
      if (!value || !guildId) return false;
      var found = DISCORD_THREAD_RE.exec(value.trim());
      return !!found && found[1] === String(guildId);
    }

    // Each entry mirrors a server-side rule from the_keep/forms.py.
    // `test(value)` returns null if OK or an error message string if not.
    var OPTIONAL_LINK_RULES = {
      bgg_link: {
        test: function (v) {
          return v.indexOf('boardgamegeek.com/thread/') === -1
            ? 'Link must point to a BoardGameGeek thread.' : null;
        }
      },
      tts_link: {
        test: function (v) {
          return v.indexOf('steamcommunity.com/sharedfiles/') === -1
            ? 'Link must point to a Steam Workshop shared file.' : null;
        }
      },
      wr_link: {
        test: function (v) {
          return (!wrGuildId || v.indexOf('discord.com/channels/' + wrGuildId) === -1)
            ? 'Link must point to the Weird Root Discord server.' : null;
        }
      },
      fr_link: {
        test: function (v) {
          return (!frGuildId || v.indexOf('discord.com/channels/' + frGuildId) === -1)
            ? 'Link must point to the French Root Discord server.' : null;
        }
      },
      pnp_link: {
        test: function (v) {
          return (v.indexOf('dropbox.com') === -1
                  && v.indexOf('drive.google.com') === -1
                  && v.indexOf('docs.google.com') === -1)
            ? 'PNP link must be a Dropbox or Google Drive URL.' : null;
        }
      },
      leder_games_link: {
        test: function (v) {
          return (v.indexOf('ledergames.com/products') === -1
                  && v.indexOf('ledergames.com/collections/games/products/') === -1)
            ? 'Link must point to a Leder Games product.' : null;
        }
      },
      rootjam_link: {
        test: function (v) {
          return v.indexOf('itch.io/') === -1
            ? 'Link must point to an itch.io page.' : null;
        }
      },
      stl_link: { test: function () { return null; } }
    };

    function shown(input) {
      var row = input.closest('.forge-link-row');
      return !row || row.style.display !== 'none';
    }

    function inputsFor(names) {
      return names.map(function (name) {
        return root.querySelector('input[name="' + name + '"]');
      }).filter(function (input) { return input && shown(input); });
    }
    function threadInputs() { return inputsFor(threadNames); }

    // A thread link that passes the same rules as the server.
    function isValidThreadLink(input) {
      var v = (input.value || '').trim();
      if (!v) return false;
      if (input.name === 'ww_link') return isValidWwLink(v);
      var rule = OPTIONAL_LINK_RULES[input.name];
      return isWellFormedUrl(v) && !(rule && rule.test(v));
    }

    function setOpen(expanded) {
      if (!box) return;
      box.style.display = expanded ? '' : 'none';
      if (btn) btn.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    }

    // "Add more links" appears once one of the required thread links is
    // valid, and folds away again if none is (unless it's always shown).
    function updateToggleVisibility() {
      if (!toggleWrap) return;
      if (toggleAlways || inputsFor(threadNames.concat(alsoNames)).some(isValidThreadLink)) {
        toggleWrap.style.display = '';
      } else {
        toggleWrap.style.display = 'none';
        setOpen(false);
      }
    }

    threadInputs().forEach(function (input) {
      input.addEventListener('input', updateToggleVisibility);
      input.addEventListener('change', updateToggleVisibility);
    });
    // (A required row shown or hidden later, like RootJam's, signals with an
    // input event on its field.)
    root.addEventListener('input', function (e) {
      if (e.target && threadNames.indexOf(e.target.name) !== -1) updateToggleVisibility();
    });

    if (btn && box) {
      btn.addEventListener('click', function () {
        setOpen(box.style.display === 'none');
      });
    }

    // Initial state: show the toggle if a thread link is already valid (or
    // always), and expand the more links when editing, or when any of them
    // already has content or an error, so a failed submit's errors stay visible.
    updateToggleVisibility();
    if (box) {
      var hasContent = Array.prototype.some.call(box.querySelectorAll('input'), function (input) {
        return (input.value || '').trim() !== '';
      }) || box.querySelector('ul.errorlist, .alert-danger');
      if (open || (hasContent && toggleWrap && toggleWrap.style.display !== 'none')) setOpen(true);
    }

    var form = root.closest('form');
    if (!form) return;

    function clearFieldError(anchorEl) {
      if (!anchorEl) return;
      var existing = anchorEl.parentNode.querySelector('.forge-js-error');
      if (existing) existing.remove();
      anchorEl.classList.remove('forge-field-invalid');
    }

    function setFieldError(anchorEl, message) {
      if (!anchorEl) return;
      clearFieldError(anchorEl);
      var msg = document.createElement('div');
      msg.className = 'forge-js-error alert alert-danger py-2 px-3 mt-2 mb-0';
      msg.textContent = message;
      anchorEl.parentNode.insertBefore(msg, anchorEl.nextSibling);
      anchorEl.classList.add('forge-field-invalid');
    }

    // No thread link at all: outline the required ones and say so once, under them.
    function showMissingThread() {
      threadInputs().forEach(function (input) {
        input.closest('.forge-link-input-group').classList.add('forge-field-invalid');
      });
      var msg = document.createElement('div');
      msg.className = 'forge-js-error forge-missing-thread alert alert-danger py-2 px-3 mt-2 mb-0';
      msg.textContent = missingMessage;
      requiredBox.appendChild(msg);
    }

    function clearMissingThread() {
      if (!requiredBox) return;
      var msg = requiredBox.querySelector('.forge-missing-thread');
      if (!msg) return;
      msg.remove();
      threadInputs().forEach(function (input) {
        input.closest('.forge-link-input-group').classList.remove('forge-field-invalid');
      });
    }

    form.addEventListener('submit', function (e) {
      var errors = [];
      var missing = false;
      // A Woodland Warriors link must be a thread in the WW guild: two
      // distinct messages, matching the server, since "wrong shape" and
      // "wrong server" need different fixes. The other links are checked with
      // the rules above.
      var wwGroup = wwInput ? wwInput.closest('.forge-link-input-group') : null;
      clearFieldError(wwGroup);
      var wwValue = wwInput ? wwInput.value.trim() : '';
      clearMissingThread();
      var anyThread = inputsFor(threadNames.concat(alsoNames)).some(function (input) {
        return input.value.trim() !== '';
      });
      if (!open && !anyThread && requiredBox) {
        // The required ones are outlined, with one message under them.
        showMissingThread();
        missing = true;
      }
      if (wwValue && !isValidWwLink(wwValue)) {
        var parsed = DISCORD_THREAD_RE.exec(wwValue);
        errors.push({
          anchor: wwGroup,
          msg: parsed
            ? 'That thread is in a different Discord server. Please link a thread in Woodland Warriors.'
            : 'That is not a Discord thread link. In Discord, right-click the thread and choose Copy Link.',
          focus: wwInput,
        });
      }

      // The other links: only checked if filled in (and shown).
      Object.keys(OPTIONAL_LINK_RULES).forEach(function (linkName) {
        var input = root.querySelector('input[name="' + linkName + '"]');
        if (!input || !shown(input)) return;
        var group = input.closest('.forge-link-input-group');
        clearFieldError(group);
        var v = (input.value || '').trim();
        if (!v) return;
        if (!isWellFormedUrl(v)) {
          errors.push({ anchor: group, msg: 'Please enter a valid URL.', focus: input });
          return;
        }
        var ruleErr = OPTIONAL_LINK_RULES[linkName].test(v);
        if (ruleErr) {
          errors.push({ anchor: group, msg: ruleErr, focus: input });
        }
      });

      if (missing && errors.length === 0) {
        e.preventDefault();
        requiredBox.scrollIntoView({ behavior: 'smooth', block: 'center' });
        var firstInput = threadInputs()[0];
        if (firstInput) setTimeout(function () { firstInput.focus(); }, 250);
      }
      if (errors.length > 0) {
        e.preventDefault();
        errors.forEach(function (err) { setFieldError(err.anchor, err.msg); });
        // (A bad link in the folded section: open it so the error shows.)
        if (box && errors.some(function (err) { return box.contains(err.anchor); })) setOpen(true);
        var first = errors[0];
        if (first.anchor && typeof first.anchor.scrollIntoView === 'function') {
          first.anchor.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
        if (first.focus && typeof first.focus.focus === 'function') {
          setTimeout(function () { first.focus.focus(); }, 250);
        }
      }
    });

    // Clear inline errors as the user fixes them.
    ['ww_link'].concat(Object.keys(OPTIONAL_LINK_RULES)).forEach(function (linkName) {
      var input = root.querySelector('input[name="' + linkName + '"]');
      if (!input) return;
      input.addEventListener('input', function () {
        clearFieldError(input.closest('.forge-link-input-group'));
        // Typing in any of the required ones answers "add a thread link".
        if (threadNames.concat(alsoNames).indexOf(linkName) !== -1) clearMissingThread();
      });
    });
  }

  function start() {
    document.querySelectorAll('[data-link-inputs]').forEach(init);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
