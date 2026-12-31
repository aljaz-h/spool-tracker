/* 0.211.0: what every change click does, in one place (htmx POST/PUT/PATCH/DELETE).
 *
 * - Working state: the control that sent it is busy (aria-busy, disabled) until the answer. Controls
 *   without an instant result also show a small spinner, after 150 ms (.is-working in app.css).
 * - Instant result for the common actions: a control (or its form) marked data-opt="<name>" shows its
 *   result at the click (OPTIMISTIC below). Each change is recorded and put back exactly if the answer
 *   fails, so a wrong state never stays on the page. The server's answer and the live refresh
 *   (static/js/live.js) then bring the totals that need the server.
 * - Failure (an error answer, no connection, no answer within 20 s): everything is put back and a toast
 *   says "Couldn't save that" with Try again. Try again sends the same X-Spool-Key, so a change that was
 *   saved but whose answer got lost is not saved twice (tracker/live.py).
 * - A double click sends once. Answers that arrive out of order never overwrite newer ones: an answer is
 *   only allowed to swap shared parts of the page (out-of-band swaps, a target another click used since)
 *   while no newer change was sent after it. The live refresh shows the final state once all are in.
 *
 * window.spoolActions.failed(retry) shows the same toast for changes sent with fetch.
 */
(() => {
  if (window.spoolActions) return;
  const CHANGE = /^(post|put|patch|delete)$/i;
  const TIMEOUT_MS = 20000;
  const KEY = 'X-Spool-Key';
  const verbOf = (d) => (d?.requestConfig?.verb || d?.verb || '').toLowerCase();
  const newKey = () => (window.crypto?.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`);

  // ------------------------------------------------------------------ double click
  // The second click of a double click on a change control does nothing (Enter/Space have detail 0).
  document.addEventListener('click', (e) => {
    if (e.detail < 2 || !(e.target instanceof Element)) return;
    const control = e.target.closest('button, a, [role="button"], [role="menuitem"], input[type="submit"]');
    if (!control || !control.closest('[hx-post], [hx-put], [hx-patch], [hx-delete]')) return;
    e.preventDefault();
    e.stopImmediatePropagation();
  }, true);

  // ------------------------------------------------------------------ requests
  let started = 0; // change requests sent so far
  const requests = new WeakMap(); // xhr -> {seq, elt, undo, controls, key, config}
  let swapping = null; // the request whose answer is being swapped in right now

  document.addEventListener('htmx:configRequest', (e) => {
    if (!CHANGE.test(e.detail.verb)) return;
    if (!e.detail.headers[KEY]) e.detail.headers[KEY] = newKey();
  });

  document.addEventListener('htmx:beforeSend', (e) => {
    const info = requests.get(e.detail.xhr);
    if (info && !e.detail.xhr.timeout) e.detail.xhr.timeout = TIMEOUT_MS;
  });
  // Parts a live block refreshes anyway (static/js/live.js) may skip an old answer.
  const refreshed = (el) => !!(el && el.closest && el.closest('[data-live]'));

  document.addEventListener('htmx:beforeRequest', (e) => {
    const d = e.detail;
    if (!CHANGE.test(verbOf(d))) return;
    const info = { seq: ++started, elt: d.elt, undo: null, controls: [], config: d.requestConfig || {} };
    info.key = info.config.headers?.[KEY];
    requests.set(d.xhr, info);
    if (d.target) d.target.__spoolSeq = info.seq;
    // Listened to on the request itself: these always arrive, even when the control was removed meanwhile.
    const xhr = d.xhr;
    xhr.addEventListener('error', () => fail(info));
    xhr.addEventListener('timeout', () => fail(info));
    xhr.addEventListener('abort', () => { info.undo?.(); info.undo = null; });
    xhr.addEventListener('loadend', () => {
      if (swapping === info) swapping = null;
      idle(info);
      if (xhr.status >= 400) fail(info);
    });
    const opt = d.elt.closest?.('[data-opt]');
    if (opt) {
      try { info.undo = optimistic(opt.dataset.opt, d.elt, info.config); } catch (err) { console.error(err); }
    } else info.undo = changedControl(info.config);
    working(info, d, !opt);
  });

  // A control that saves when it changes (settings toggles, selects): it already shows its new value,
  // so a failed save puts back the value it had before.
  const before = new WeakMap();
  const remember = (e) => {
    const el = e.target;
    if (!(el instanceof HTMLInputElement || el instanceof HTMLSelectElement || el instanceof HTMLTextAreaElement)) return;
    if (!before.has(el) || document.activeElement !== el) before.set(el, { value: el.value, checked: el.checked });
  };
  document.addEventListener('pointerdown', remember, true);
  document.addEventListener('focusin', remember, true);
  function changedControl(cfg) {
    const el = cfg.triggeringEvent?.type === 'change' ? cfg.triggeringEvent.target : null;
    if (!(el instanceof HTMLInputElement || el instanceof HTMLSelectElement || el instanceof HTMLTextAreaElement)) return null;
    const old = before.get(el) || (el.type === 'checkbox' ? { checked: !el.checked, value: el.value } : null);
    before.delete(el);
    if (!old) return null;
    return () => {
      if (el.type === 'checkbox' || el.type === 'radio') el.checked = old.checked;
      else el.value = old.value;
    };
  }

  // A plain form (imports, some settings, sign-out of a service): its button shows it is working, and a
  // second press doesn't send it again. The page that comes next replaces it; Back restores it.
  document.addEventListener('submit', (e) => {
    const form = e.target;
    if (e.defaultPrevented || !(form instanceof HTMLFormElement)) return;
    if ((form.getAttribute('method') || 'get').toLowerCase() !== 'post') return;
    if (form.matches('[hx-post], [hx-put], [hx-patch], [hx-delete]')) return;
    if (form.dataset.spoolSending) { e.preventDefault(); return; }
    form.dataset.spoolSending = '1';
    const button = e.submitter || form.querySelector('button[type="submit"], button:not([type]), input[type="submit"]');
    if (button) { button.classList.add('is-working'); button.setAttribute('aria-busy', 'true'); }
    // A form that answers with a download leaves the page where it is.
    setTimeout(() => {
      delete form.dataset.spoolSending;
      if (button) { button.classList.remove('is-working'); button.removeAttribute('aria-busy'); }
    }, 15000);
  });
  window.addEventListener('pageshow', () => {
    document.querySelectorAll('form[data-spool-sending]').forEach((f) => { delete f.dataset.spoolSending; });
    document.querySelectorAll('.is-working').forEach((b) => { b.classList.remove('is-working'); b.removeAttribute('aria-busy'); });
  });

  function working(info, d, spinner) {
    const elt = d.elt;
    let controls = [elt];
    if (elt.tagName === 'FORM') {
      const submitter = info.config.triggeringEvent?.submitter;
      controls = [submitter || elt.querySelector('button[type="submit"], button:not([type]), input[type="submit"]')].filter(Boolean);
    }
    controls.forEach((c) => {
      c.setAttribute('aria-busy', 'true');
      if (spinner && c.matches('button, a, [role="button"], [role="menuitem"], input[type="submit"]')) c.classList.add('is-working');
      if ('disabled' in c && !c.disabled) { c.disabled = true; info.controls.push([c, true]); } else info.controls.push([c, false]);
    });
  }
  const idle = (info) => info.controls.splice(0).forEach(([c, enabled]) => {
    c.removeAttribute('aria-busy');
    c.classList.remove('is-working');
    if (enabled) c.disabled = false;
  });

  // An answer swaps its own part; shared parts only while it is the newest change.
  document.addEventListener('htmx:beforeSwap', (e) => {
    const info = requests.get(e.detail.xhr);
    swapping = info || null;
    const target = e.detail.target;
    if (info && refreshed(target) && (target.__spoolSeq || 0) > info.seq) e.detail.shouldSwap = false;
  });
  document.addEventListener('htmx:oobBeforeSwap', (e) => {
    if (swapping && swapping.seq < started && refreshed(e.detail.target)) e.detail.shouldSwap = false;
  });
  document.addEventListener('htmx:afterSwap', () => { swapping = null; });

  function fail(info) {
    if (info.failed) return;
    info.failed = true;
    info.undo?.();
    info.undo = null;
    failed(() => retry(info));
  }

  // Sends the same change again, with the same key, from the same control when it is still there.
  function retry(info) {
    const cfg = info.config;
    const values = {};
    const data = cfg.formData;
    if (data && typeof data.forEach === 'function') {
      data.forEach((v, k) => {
        if (k in values) values[k] = [].concat(values[k], v);
        else values[k] = v;
      });
    }
    const headers = { [KEY]: info.key || newKey() };
    const source = info.elt && info.elt.isConnected ? info.elt : null;
    // Without its control (the page changed meanwhile) the change is still sent; the live refresh shows it.
    return htmx.ajax(cfg.verb, cfg.path, source ? { source, values, headers } : { source: document.body, values, headers, swap: 'none' });
  }

  // ------------------------------------------------------------------ toast
  const pending = [];
  let toast = null;
  const stack = () => {
    let s = document.getElementById('toast-stack');
    if (!s) {
      s = document.createElement('div');
      s.id = 'toast-stack';
      s.setAttribute('aria-live', 'polite');
      s.className = 'toast-stack fixed top-[4.5rem] lg:top-[6rem] inset-x-4 sm:inset-x-auto sm:right-4 sm:w-[27rem] z-[100] flex flex-col gap-2.5 pointer-events-none';
      document.body.appendChild(s);
    }
    return s;
  };
  function failed(again) {
    if (typeof again === 'function') pending.push(again);
    if (toast && toast.isConnected) return; // one toast; Try again sends every change that failed
    const tpl = document.getElementById('failed-toast-tpl');
    if (!tpl) return;
    toast = tpl.content.firstElementChild.cloneNode(true);
    const el = toast;
    let timer = null;
    const dismiss = () => {
      clearTimeout(timer);
      pending.length = 0;
      el.classList.add('spool-toast-leaving');
      setTimeout(() => el.remove(), 180);
      if (toast === el) toast = null;
    };
    const arm = () => { clearTimeout(timer); timer = setTimeout(dismiss, 12000); };
    el.querySelector('.toast-close').addEventListener('click', dismiss);
    el.querySelector('[data-toast-retry]').addEventListener('click', () => {
      const list = pending.splice(0);
      dismiss();
      list.forEach((fn) => { try { fn(); } catch (err) { console.error(err); } });
    });
    el.addEventListener('mouseenter', () => clearTimeout(timer));
    el.addEventListener('mouseleave', arm);
    el.addEventListener('focusin', () => clearTimeout(timer));
    el.addEventListener('focusout', arm);
    stack().appendChild(el);
    arm();
  }

  // ------------------------------------------------------------------ instant results
  // Small, recorded changes that can be put back exactly.
  function recorder() {
    const steps = [];
    const touched = new Set();
    const did = (el, undo) => { touched.add(el); steps.push(undo); };
    return {
      cls(el, name, on) {
        if (!el || el.classList.contains(name) === on) return;
        el.classList.toggle(name, on);
        did(el, () => el.classList.toggle(name, !on));
      },
      attr(el, name, value) {
        if (!el) return;
        const old = el.getAttribute(name);
        if (old === value) return;
        if (value == null) el.removeAttribute(name); else el.setAttribute(name, value);
        did(el, () => (old == null ? el.removeAttribute(name) : el.setAttribute(name, old)));
      },
      text(node, value) {
        if (!node || node.textContent === value) return;
        const old = node.textContent;
        node.textContent = value;
        did(node.parentElement || node, () => { node.textContent = old; });
      },
      insert(parent, node, before = null) {
        if (!parent) return;
        parent.insertBefore(node, before);
        did(parent, () => node.remove());
      },
      remove(node) {
        if (!node || !node.parentNode) return;
        const parent = node.parentNode;
        const next = node.nextSibling;
        node.remove();
        did(parent, () => parent.insertBefore(node, next));
      },
      undo() { steps.splice(0).reverse().forEach((s) => { try { s(); } catch (_) { /* already replaced */ } }); },
      // A live block with an instant change must take the next refresh even if the server's copy looks the same.
      unseal() { touched.forEach((el) => { const b = el.isConnected && el.closest('[data-live]'); if (b) delete b.dataset.liveSig; }); },
    };
  }

  function optimistic(name, elt, cfg) {
    const fn = OPTIMISTIC[name];
    if (!fn) return null;
    const rec = recorder();
    fn(rec, elt, cfg);
    rec.unseal();
    return () => rec.undo();
  }

  const closeMenu = (wrap) => {
    const data = wrap && window.Alpine && Alpine.$data(wrap);
    if (!data || !('open' in data)) return;
    const panel = wrap.querySelector(':scope > [x-ref="panel"]');
    const opening = !!(panel && panel._x_transitioning);
    data.open = false;
    // Alpine drops a close that comes while the menu is still opening (a quick click), and the menu
    // would stay over the rows below: hide it at once then, the way x-show does.
    if (opening) panel.style.display = 'none';
    else if (panel) {
      // While it fades out it sits over the rows below: a quick next click must reach them.
      panel.style.pointerEvents = 'none';
      setTimeout(() => { panel.style.pointerEvents = ''; }, 250);
    }
  };
  // The menu a menu item sits in, and the button that opened it.
  const menuOf = (elt) => {
    const panel = elt.closest('[x-ref="panel"]');
    const wrap = panel && panel.parentElement;
    return { wrap, button: wrap && wrap.querySelector(':scope > button') };
  };
  const lastText = (el) => {
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, { acceptNode: (n) => (n.textContent.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP) });
    let node = null;
    while (walker.nextNode()) node = walker.currentNode;
    return node;
  };
  const label = (rec, button, text) => {
    const span = [...button.querySelectorAll(':scope > span')].find((s) => !s.classList.contains('sr-only'));
    if (span && !span.children.length) rec.text(span, text);
    else if (span) rec.text(span.firstChild, text);
    else rec.text(lastText(button), text);
  };
  const number = (s) => parseInt(String(s || '').replace(/\D+/g, ''), 10) || 0;

  // The episode list's row for one episode, its done look and the season counts above it.
  const episodeOf = (path) => {
    const m = /\/titles\/(\d+)\/episodes\/(\d+)\/(\d+)\//.exec(path || '');
    return m ? { title: m[1], season: m[2], episode: m[3] } : null;
  };
  function row(ep) {
    const panel = ep && document.getElementById('episodes-panel');
    if (!panel || (panel.dataset.liveTitle && panel.dataset.liveTitle !== ep.title)) return null;
    return panel.querySelector(`[data-episode="${ep.season}-${ep.episode}"]`);
  }
  // "6 watched, 2 left, 1h 36m left": the two counts change at once, the time left follows from the server.
  function seasonCounts(rec, delta) {
    const box = document.querySelector('#episodes-panel [data-season-counts]');
    const node = box && box.firstChild;
    const m = node && node.nodeType === Node.TEXT_NODE && /^(\s*)(\d+) watched, (\d+) left/.exec(node.textContent);
    if (!m) return;
    const watched = Math.max(0, Number(m[2]) + delta);
    const left = Math.max(0, Number(m[3]) - delta);
    rec.text(node, node.textContent.replace(m[0], `${m[1]}${watched} watched, ${left} left`));
    // The phones' "N of M watched" beside the season dropdown (0.217.0).
    const short = document.querySelector('#episodes-panel [data-season-short]');
    if (short) rec.text(short.firstChild, short.textContent.replace(/^\d+/, String(watched)));
  }
  function rowWatched(rec, ep, plays) {
    const r = row(ep);
    if (!r) return;
    const was = r.dataset.state === 'watched';
    const check = r.querySelector('.ep-check');
    if (plays > 0) {
      rec.attr(r, 'data-state', 'watched');
      rec.cls(check, 'is-done', true);
      rec.cls(check, 'is-later', false);
      if (!was) seasonCounts(rec, 1);
    } else {
      rec.attr(r, 'data-state', 'unwatched');
      rec.cls(check, 'is-done', false);
      if (was) seasonCounts(rec, -1);
    }
    if (check) playCount(rec, check, plays);
  }
  // "×N" on an episode's check (shown from 2 plays).
  function playCount(rec, check, plays) {
    const span = check.querySelector('.ep-check-count');
    if (plays > 1) {
      if (span) rec.text(span, `×${plays}`);
      else {
        const s = document.createElement('span');
        s.className = 'ep-check-count';
        s.textContent = `×${plays}`;
        rec.insert(check, s);
      }
    } else if (span) rec.remove(span);
  }
  const playsOn = (check) => {
    const span = check.querySelector('.ep-check-count');
    return span ? number(span.textContent) : (check.classList.contains('is-done') ? 1 : 0);
  };

  // A movie's "Watched / N times" button, or the episode page's "Watched ×N" tile.
  function moviePlays(rec, button, delta) {
    const times = button.querySelector('.tl-times');
    const now = times ? number(times.textContent) : 1;
    const next = Math.max(0, now + delta);
    if (next > 1) {
      if (times) rec.text(times, ` ${next} times`);
      else {
        const host = [...button.querySelectorAll(':scope > span')][0];
        const s = document.createElement('span');
        s.className = 'tl-times';
        s.textContent = ` ${next} times`;
        rec.insert(host, s);
      }
    } else if (times) rec.remove(times);
    if (next === 0) {
      rec.cls(button, 'atile-green', false);
      rec.cls(button, 'atile-next', true);
      label(rec, button, 'Mark watched');
    }
  }

  // 0.213.0: a poster's watched and list buttons (poster_card_watched_button.html,
  // poster_card_list_popover.html). Their look follows data-state/data-on (app.css),
  // the name is the .pa-label text plus aria-label and the tooltip.
  // The same title's buttons elsewhere on the page (0.213.0): the Discover hero and the grid's tile
  // share a data-title-key, and a change in one shows in the other.
  const KINDS = ['pa-watch', 'pa-list'];
  function twins(button) {
    const box = button.closest('[data-title-key]');
    const kind = KINDS.find((k) => button.classList.contains(k));
    if (!box || !kind) return [];
    return [...document.querySelectorAll(`[data-title-key="${CSS.escape(box.dataset.titleKey)}"]`)]
      .filter((b) => b !== box)
      .map((b) => b.querySelector(`.${kind}`))
      .filter(Boolean);
  }
  function posterName(rec, button, text) {
    const span = button.querySelector('.pa-label');
    if (span) rec.text(span.firstChild || span, text);
    rec.attr(button, 'aria-label', text);
    rec.attr(button, 'data-tip', text);
  }
  function posterPlays(rec, button, count) {
    [button, ...twins(button)].forEach((b) => {
      rec.attr(b, 'data-count', String(count));
      if (count <= 0) {
        rec.attr(b, 'data-state', 'none');
        posterName(rec, b, 'Mark watched');
        return;
      }
      rec.attr(b, 'data-state', 'watched');
      posterName(rec, b, count > 1 ? `Watched ${count}\u00d7` : 'Watched');
      rec.attr(b, 'aria-label', count > 1 ? `Watched ${count} times` : 'Watched');
      rec.attr(b, 'data-tip', count > 1 ? `Watched ${count} times` : 'Watched');
    });
  }
  function posterLists(rec, elt) {
    const { button } = menuOf(elt);
    if (!button || !button.classList.contains('pa-list')) return;
    const panel = elt.closest('[x-ref="panel"]');
    const on = panel ? panel.querySelectorAll('.menu-opt[aria-pressed="true"]').length : 0;
    [button, ...twins(button)].forEach((b) => {
      rec.attr(b, 'data-on', String(on));
      posterName(rec, b, on ? `On ${on} list${on === 1 ? '' : 's'}` : 'Add to list');
    });
  }
  // Marking a title finished took it off the Watchlist (middleware.WatchlistRemovalMiddleware): its
  // list menus show it off that list, and their buttons count one list less.
  document.body.addEventListener('spool:watchlist-removed', (e) => {
    (e.detail?.items || []).forEach(({ title, list }) => {
      document.querySelectorAll(`[id^="list-popover-${title}-"]`).forEach((wrap) => {
        const item = wrap.querySelector(`.menu-opt[data-list="${list}"]`);
        if (!item || item.getAttribute('aria-pressed') !== 'true') return;
        item.setAttribute('aria-pressed', 'false');
        item.classList.remove('is-on');
        item.querySelector('.menu-opt-check')?.remove();
        if (item.dataset.add) {
          item.setAttribute('hx-post', item.dataset.add);
          if (window.htmx) htmx.process(item);
        }
        const button = wrap.querySelector(':scope > .pa-list');
        if (!button) return;
        const on = wrap.querySelectorAll('.menu-opt[aria-pressed="true"]').length;
        const name = on ? `On ${on} list${on === 1 ? '' : 's'}` : 'Add to list';
        button.dataset.on = String(on);
        button.setAttribute('aria-label', name);
        button.setAttribute('data-tip', name);
        const label = button.querySelector('.pa-label');
        if (label) label.textContent = name;
        if (!on) {  // (the old look, kept by the list layout: amber only while on a list)
          button.classList.remove('bg-primary/20', 'text-primary', 'hover:bg-primary/30');
          button.classList.add('text-white/80', 'hover:text-white', 'hover:bg-white/10');
        }
      });
    });
  });

  // The server's answer for one of them (a new watched or list button, with its menu) goes to its twins
  // as well, so their menus offer the right choices too.
  document.addEventListener('htmx:load', (e) => {
    const wrap = e.detail?.elt;
    if (!(wrap instanceof Element) || !wrap.matches('.pa-w, .pa-l') || wrap.dataset.mirror) return;
    const button = wrap.querySelector(':scope > .pa-btn');
    if (!button) return;
    twins(button).forEach((twin) => {
      const old = twin.closest('.pa-w, .pa-l');
      if (!old) return;
      const copy = wrap.cloneNode(true);
      copy.dataset.mirror = '1';
      copy.classList.remove('htmx-added', 'htmx-settling', 'htmx-swapping', 'htmx-request');
      old.replaceWith(copy);
      htmx.process(copy);
    });
  });

  function showDone(rec, button) {
    if (button.classList.contains('pa-watch')) {
      // A movie counts one more play; a show is "Watched" (the answer brings its count).
      const plays = number(button.dataset.count);
      posterPlays(rec, button, button.dataset.media === 'movie' ? plays + 1 : Math.max(1, plays));
      return;
    }
    if (button.classList.contains('ep-check')) {
      rec.cls(button, 'is-done', true);
      rec.cls(button, 'is-later', false);
      return;
    }
    rec.cls(button, 'atile-next', false);
    if (button.classList.contains('atile')) rec.cls(button, 'atile-green', true);
    label(rec, button, 'Watched');
  }

  function paintStars(rec, root, value) {
    root.querySelectorAll('.rate-star').forEach((star, i) => {
      const fill = Math.max(0, Math.min(2, value - 2 * i)) * 50;
      let span = star.querySelector('.rate-star-fill');
      if (fill > 0) {
        if (span) rec.attr(span, 'style', `width:${fill}%`);
        else {
          span = document.createElement('span');
          span.className = 'rate-star-fill';
          span.style.width = `${fill}%`;
          span.textContent = '\u2605';
          rec.insert(star, span, star.querySelector('button'));
        }
      } else if (span) rec.remove(span);
    });
  }
  function ratingShown(rec, root, value) {
    const panel = root.closest('[x-ref="panel"]') || root;
    const form = panel.querySelector('form[hx-post$="/rate/"]') || root;
    paintStars(rec, form, value);
    const big = form.querySelector('.text-right > span:first-child');
    if (big) {
      rec.text(big, value ? String(value) : '\u2013');
      rec.cls(big, 'text-ink-faint', !value);
    }
    const tile = panel.parentElement?.querySelector(':scope > button[aria-haspopup]');
    if (tile) {
      rec.attr(tile, 'aria-label', value ? `Your rating: ${value}` : 'Rate');
      rec.attr(tile, 'data-tip', value ? `Your rating: ${value}` : 'Rate');
      const num = tile.querySelector('.tl-ibtn-num');
      if (num && value) rec.text(num, String(value));
    }
  }

  const OPTIMISTIC = {
    // Mark one episode or movie watched: a first-watch menu item, the hero's next episode,
    // the episode page's Mark watched, Search's best match.
    mark(rec, elt, cfg) {
      const { wrap, button } = menuOf(elt);
      const ep = episodeOf(cfg.path);
      const r = ep && row(ep);
      const check = r && r.querySelector('.ep-check');
      // Counted before anything changes: the clicked button may be this row's own check.
      const before = check ? playsOn(check) : 0;
      closeMenu(wrap);
      showDone(rec, button || elt);
      if (ep) rowWatched(rec, ep, before + 1);
    },
    // Watch again (+1) and Remove last watched (-1), from a watched menu or the episode page.
    again(rec, elt, cfg) { plays(rec, elt, cfg, 1); },
    'remove-last': (rec, elt, cfg) => plays(rec, elt, cfg, -1),
    rate(rec, form, cfg) {
      const value = number(cfg.formData?.get?.('rating'));
      if (!value) return;
      if (form.querySelector('[name="open_rating"]')) ratingShown(rec, form, value);
      else paintStars(rec, form, value); // a season's own stars
    },
    'rate-clear': (rec, form) => ratingShown(rec, form, 0),
    list(rec, elt) {
      const on = elt.getAttribute('aria-pressed') !== 'true';
      rec.attr(elt, 'aria-pressed', on ? 'true' : 'false');
      rec.cls(elt, 'is-on', on);
      if (!on) rec.remove(elt.querySelector('.menu-opt-check'));
      posterLists(rec, elt);
    },
    'notif-read': (rec, form) => {
      const r = form.closest('.ntf-row, .notification-row, li');
      if (r) {
        rec.cls(r, 'is-unread', false);
        rec.attr(r, 'data-unread', null);
      }
      rec.attr(form, 'hidden', '');
    },
  };

  function plays(rec, elt, cfg, delta) {
    const ep = episodeOf(cfg.path);
    const { wrap, button } = menuOf(elt);
    closeMenu(wrap);
    if (button && button.classList.contains('ep-check')) {
      const next = Math.max(0, playsOn(button) + delta);
      if (ep && row(ep) && row(ep).contains(button)) rowWatched(rec, ep, next);
      else {
        playCount(rec, button, next);
        rec.cls(button, 'is-done', next > 0);
      }
      return;
    }
    if (button) {
      if (button.classList.contains('tl-status')) moviePlays(rec, button, delta); // the title page's movie button
      // A movie poster's count; a show's poster count is per episode, so its answer shows it.
      else if (button.classList.contains('pa-watch') && button.dataset.media === 'movie') {
        posterPlays(rec, button, Math.max(0, number(button.dataset.count) + delta));
      }
      return; // other watched menus (poster cards): the answer shows it
    }
    // The episode page: "Watched ×N" next to Watch again.
    const tile = elt.parentElement?.querySelector('.atile-green > span');
    if (tile) {
      const now = number(tile.textContent) || 1;
      const next = Math.max(1, now + delta);
      rec.text(tile, next > 1 ? `Watched \u00d7${next}` : 'Watched');
    }
    if (ep) {
      const r = row(ep);
      const check = r && r.querySelector('.ep-check');
      if (check) rowWatched(rec, ep, Math.max(0, playsOn(check) + delta));
    }
  }

  // 0.211.0 Part 4: season and tab changes keep the old content until the
  // new one is there, then fade it in (.spool-fade-in, only with the
  // animations switch on and no reduced motion; the CSS decides). A grey
  // placeholder (.is-loading) covers the old content only when the answer
  // takes longer than 300ms.
  const PANEL_SOURCE = '.season-tile, [role="tab"][hx-get], [role="tablist"] [hx-get], [data-swap-fade]';
  const panelLoads = new WeakMap();
  document.addEventListener('htmx:beforeRequest', (e) => {
    const { elt, target, xhr, requestConfig } = e.detail;
    if (!xhr || !target || (requestConfig?.verb || 'get').toLowerCase() !== 'get' || !elt?.closest?.(PANEL_SOURCE)) return;
    const timer = setTimeout(() => {
      if (!target.isConnected) return;
      target.classList.add('is-loading');
      target.setAttribute('aria-busy', 'true');
    }, 300);
    panelLoads.set(xhr, target);
    xhr.addEventListener('loadend', () => {
      clearTimeout(timer);
      target.classList.remove('is-loading');
      target.removeAttribute('aria-busy');
    }, { once: true });
  });
  document.addEventListener('htmx:afterSwap', (e) => {
    const old = e.detail.xhr && panelLoads.get(e.detail.xhr);
    if (!old) return;
    panelLoads.delete(e.detail.xhr);
    const el = old.isConnected ? old : (old.id && document.getElementById(old.id));
    if (!el) return;
    el.classList.remove('is-loading', 'spool-fade-in');
    el.removeAttribute('aria-busy');
    if (document.body.dataset.animations !== 'on') return;
    void el.offsetWidth;
    el.classList.add('spool-fade-in');
    el.addEventListener('animationend', () => el.classList.remove('spool-fade-in'), { once: true });
  });

  window.spoolActions = { failed };
})();
