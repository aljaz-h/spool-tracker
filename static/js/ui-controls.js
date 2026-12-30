/*
 * Spool's own dropdowns, date and time pickers and confirm dialogs (0.208.2).
 * No browser-default control is left on screen; the real form field stays.
 *
 * - <select data-dd> keeps the native select in the page, visually hidden,
 *   as the form field: name, value, required, form=, onchange, x-model,
 *   hx-trigger="change" and autosave all keep working. A button and a
 *   listbox are drawn beside it; choosing sets select.value and sends the
 *   usual input and change events. data-dd="pill" draws the "Sort: Newest"
 *   pill, anything else the form field. Options may carry data-img (a
 *   picture), data-initial + data-tone (a coloured initial, for a person
 *   without a picture), data-icon="users" (everyone) and data-count (a
 *   number, or a short note on the right); <optgroup> gives group headings,
 *   disabled options stay disabled, and more than 10 choices get a search.
 * - <input type="text" data-picker="date|time|datetime"> keeps the exact old
 *   value format (Y-m-d, HH:MM, Y-m-dTHH:MM) in the hidden real input and
 *   shows a readable field with a calendar or a time list. Dates and times
 *   can be typed by hand; the time list steps by 30 minutes but any minute
 *   can be typed. 12/24-hour follows <body data-time-format>, "today" comes
 *   from <body data-today> (the profile's time zone, from the server).
 *   Weeks start on Monday (Spool has no first-day-of-week setting).
 * - <form data-confirm="Question?" data-confirm-label="Delete list"> (or the
 *   same on a submit button) asks with the styled confirm dialog instead of
 *   the browser's confirm(); the dialog starts on Cancel.
 *
 * Menus open in the top layer (the Popover API), so no dialog, transform or
 * overflow can clip them; they flip upwards when there is no room below and
 * become a sheet from the bottom on phones (below the width where the bottom
 * bar shows, 0.216.0; sheets.js gives them the handle, swipe, back button
 * and focus return every phone sheet has). pop._uiClose lets sheets.js close
 * one the same way a choice or Escape would. Everything is set up once per
 * element (data-ui-ready), on load and for every HTMX swap.
 */
(() => {
  'use strict';

  const PHONE = window.matchMedia('(max-width: 63.99rem)');
  let uid = 0;
  const nextId = (p) => `${p}-${++uid}`;

  const hide = (el) => {
    el.classList.add('ui-native');
    el.setAttribute('tabindex', '-1');
    el.setAttribute('aria-hidden', 'true');
  };

  const fire = (el) => {
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };

  // A value set from script (Alpine's x-model, a reset) updates the drawn field too.
  const watchValue = (el, onChange) => {
    const proto = Object.getPrototypeOf(el);
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (!desc || !desc.set) return;
    Object.defineProperty(el, 'value', {
      configurable: true,
      get() { return desc.get.call(this); },
      set(v) { desc.set.call(this, v); onChange(); },
    });
  };

  const labelText = (el) => {
    if (el.dataset.ddLabel) return el.dataset.ddLabel;
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l) return l.textContent.trim();
    }
    const wrap = el.closest('label');
    if (wrap) {
      const t = [...wrap.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent.trim()).join(' ').trim();
      if (t) return t;
    }
    return el.getAttribute('aria-label') || el.getAttribute('title') || '';
  };

  // ---------------------------------------------------------------- popover
  const openPop = (button, pop) => {
    try { pop.showPopover(); } catch (e) { pop.classList.add('is-open'); }
    if (PHONE.matches) {
      ['top', 'left', 'bottom', 'right', 'maxHeight'].forEach((k) => { pop.style[k] = ''; });
      return;
    }
    const w = Math.max(button.offsetWidth, pop.offsetWidth);
    pop.style.minWidth = button.offsetWidth + 'px';
    if (window.positionPopover) window.positionPopover(button, pop, w, false);
  };
  const closePop = (pop) => {
    try { pop.hidePopover(); } catch (e) { pop.classList.remove('is-open'); }
  };
  const isOpen = (pop) => { try { return pop.matches(':popover-open'); } catch (e) { return pop.classList.contains('is-open'); } };

  // Outside click / scroll closes whichever menu is open.
  let current = null;
  document.addEventListener('pointerdown', (e) => {
    if (current && !current.root.contains(e.target)) current.close(false);
  }, true);
  // Not for a height-only change on phones: that's the on-screen keyboard.
  let lastWidth = window.innerWidth;
  window.addEventListener('resize', () => {
    const sameWidth = window.innerWidth === lastWidth;
    lastWidth = window.innerWidth;
    if (current && !(PHONE.matches && sameWidth)) current.close(false);
  });
  // On scroll the open menu follows its field; it closes once the field is off screen.
  document.addEventListener('scroll', (e) => {
    if (!current || PHONE.matches || current.pop.contains(e.target)) return;
    const anchor = current.anchor;
    const r = anchor.getBoundingClientRect();
    if (r.bottom < 0 || r.top > window.innerHeight) { current.close(false); return; }
    if (window.positionPopover) window.positionPopover(anchor, current.pop, Math.max(anchor.offsetWidth, current.pop.offsetWidth), false);
  }, true);

  // ---------------------------------------------------------------- dropdown
  function enhanceSelect(select) {
    if (select.dataset.uiReady) return;
    select.dataset.uiReady = '1';
    const pill = select.dataset.dd === 'pill';
    const label = labelText(select);
    // data-dd-label="" on a pill: no visible key ("2026" alone), the label
    // (from aria-label) stays for screen readers.
    const showKey = pill && label && select.dataset.ddLabel !== '';
    const root = document.createElement('span');
    root.className = 'dd' + (pill ? ' dd-pill' : ' dd-field');
    select.parentNode.insertBefore(root, select);
    root.appendChild(select);
    hide(select);

    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'dd-btn ' + (pill ? 'pill-select' : (select.getAttribute('class') || '').replace(/\bui-native\b/, ''));
    const listId = nextId('dd-list');
    const valueId = nextId('dd-value');
    const nameId = nextId('dd-name');
    button.setAttribute('aria-haspopup', 'listbox');
    button.setAttribute('aria-expanded', 'false');
    button.setAttribute('aria-controls', listId);
    button.innerHTML = `${showKey ? `<span class="dd-btn-label pill-select-key" id="${nameId}"></span>` : `<span class="sr-only" id="${nameId}"></span>`}<span class="dd-btn-value" id="${valueId}"></span><svg class="dd-caret" viewBox="0 0 16 16" aria-hidden="true"><path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
    button.querySelector(`#${nameId}`).textContent = label;
    button.setAttribute('aria-labelledby', `${nameId} ${valueId}`);
    if (select.disabled) button.disabled = true;
    // /ui-kit/ shows the focused state without a keyboard (mockup 49).
    if (select.dataset.ddDemo === 'focus') button.classList.add('is-focus-demo');
    root.appendChild(button);
    // A wrapping <label> opens the menu like the select did.
    const wrapLabel = root.parentElement && root.parentElement.closest('label');
    if (wrapLabel) wrapLabel.addEventListener('click', (e) => { if (!root.contains(e.target)) { e.preventDefault(); button.click(); } });

    const pop = document.createElement('div');
    pop.className = 'dd-pop menu-surface';
    pop.setAttribute('popover', 'manual');
    pop.innerHTML = `<div class="dd-sheet-head" aria-hidden="true"></div>`;
    pop.querySelector('.dd-sheet-head').textContent = label;
    const search = document.createElement('input');
    search.type = 'search';
    search.className = 'dd-search';
    search.placeholder = 'Search';
    search.setAttribute('aria-label', `Search ${label || 'choices'}`);
    search.setAttribute('autocomplete', 'off');
    const list = document.createElement('div');
    list.id = listId;
    list.className = 'dd-list';
    list.setAttribute('role', 'listbox');
    list.tabIndex = -1;
    const searchWrap = document.createElement('div');
    searchWrap.className = 'dd-search-wrap';
    searchWrap.innerHTML = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="4.5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M10.5 10.5L14 14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';
    searchWrap.appendChild(search);
    pop.appendChild(searchWrap);
    pop.appendChild(list);
    root.appendChild(pop);

    let items = [];
    let active = -1;
    let typed = '';
    let typedAt = 0;

    const sync = () => {
      const opt = select.options[select.selectedIndex];
      button.querySelector('.dd-btn-value').textContent = opt ? opt.textContent.trim() : '';
      button.disabled = select.disabled;
    };
    watchValue(select, sync);
    select.addEventListener('change', sync);
    select.addEventListener('input', sync);
    select.addEventListener('ui-sync', sync);
    button.addEventListener('focus', sync);
    button.addEventListener('pointerenter', sync);
    // The hidden select may still be reached by a <label for>: send focus on.
    select.addEventListener('focus', () => button.focus());
    select.addEventListener('invalid', () => { button.setAttribute('aria-invalid', 'true'); button.focus(); });
    sync();

    const build = () => {
      list.innerHTML = '';
      items = [];
      const opts = [...select.options];
      const enabled = opts.filter((o) => !o.disabled);
      list.setAttribute('aria-label', `${label || 'Choices'}, ${enabled.length} choice${enabled.length === 1 ? '' : 's'}`);
      search.hidden = opts.length <= 10;
      searchWrap.hidden = search.hidden;
      let group = null;
      let pos = 0;
      opts.forEach((o) => {
        const og = o.parentElement.tagName === 'OPTGROUP' ? o.parentElement : null;
        let parent = list;
        if (og) {
          if (!group || group.og !== og) {
            const g = document.createElement('div');
            g.setAttribute('role', 'group');
            const h = document.createElement('div');
            h.className = 'dd-group';
            h.id = nextId('dd-g');
            h.textContent = og.label;
            g.setAttribute('aria-labelledby', h.id);
            g.appendChild(h);
            list.appendChild(g);
            group = { og, el: g };
          }
          parent = group.el;
        }
        const row = document.createElement('div');
        row.className = 'dd-opt';
        row.id = nextId('dd-o');
        row.setAttribute('role', 'option');
        row.setAttribute('aria-selected', o.selected ? 'true' : 'false');
        row.setAttribute('aria-setsize', String(opts.length));
        row.setAttribute('aria-posinset', String(++pos));
        if (o.disabled || (og && og.disabled)) row.setAttribute('aria-disabled', 'true');
        if (o.dataset.img) {
          const img = document.createElement('img');
          img.src = o.dataset.img;
          img.alt = '';
          img.loading = 'lazy';
          img.className = 'dd-opt-img';
          row.appendChild(img);
        } else if (o.dataset.initial) {
          const a = document.createElement('span');
          a.className = 'dd-opt-img dd-opt-avatar';
          a.setAttribute('aria-hidden', 'true');
          a.textContent = o.dataset.initial;
          if (o.dataset.tone) a.style.background = o.dataset.tone;
          row.appendChild(a);
        } else if (o.dataset.icon === 'users') {
          const ic = document.createElement('span');
          ic.className = 'dd-opt-img dd-opt-icon';
          ic.setAttribute('aria-hidden', 'true');
          ic.innerHTML = '<svg viewBox="0 0 24 24"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/></svg>';
          row.appendChild(ic);
        }
        const t = document.createElement('span');
        t.className = 'dd-opt-text';
        t.textContent = o.textContent.trim();
        row.appendChild(t);
        if (o.dataset.count) {
          const c = document.createElement('span');
          c.className = 'dd-opt-count';
          c.textContent = o.dataset.count;
          row.appendChild(c);
        }
        const check = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        check.setAttribute('viewBox', '0 0 16 16');
        check.setAttribute('aria-hidden', 'true');
        check.setAttribute('class', 'dd-opt-check');
        check.innerHTML = '<path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/>';
        row.appendChild(check);
        row.addEventListener('pointerdown', (e) => e.preventDefault());
        row.addEventListener('click', () => choose(items.indexOf(row)));
        row.addEventListener('pointermove', () => setActive(items.indexOf(row), false));
        parent.appendChild(row);
        items.push(row);
        row._option = o;
        row._search = ` ${o.textContent} ${o.dataset.count || ''}`.toLowerCase().replace(/[^a-z0-9\u00c0-\u024f]+/g, ' ');
      });
    };

    const usable = (i) => items[i] && !items[i].hidden && items[i].getAttribute('aria-disabled') !== 'true';
    const setActive = (i, scroll = true) => {
      if (i < 0 || i >= items.length) return;
      items.forEach((r) => r.classList.remove('is-active'));
      active = i;
      items[i].classList.add('is-active');
      const host = search.hidden ? list : search;
      host.setAttribute('aria-activedescendant', items[i].id);
      if (scroll) items[i].scrollIntoView({ block: 'nearest' });
    };
    const step = (from, dir) => {
      let i = from;
      for (let n = 0; n < items.length; n++) {
        i += dir;
        if (i < 0 || i >= items.length) return from;
        if (usable(i)) return i;
      }
      return from;
    };
    const first = () => step(-1, 1);
    const last = () => step(items.length, -1);

    const open = () => {
      if (button.disabled) return;
      if (current && current.root !== root) current.close(false);
      build();
      search.value = '';
      openPop(button, pop);
      button.setAttribute('aria-expanded', 'true');
      root.classList.add('is-open');
      current = { root, pop, close, anchor: button };
      const sel = items.findIndex((r) => r._option.selected);
      setActive(sel >= 0 && usable(sel) ? sel : first());
      (search.hidden ? list : search).focus({ preventScroll: true });
    };
    function close(refocus = true) {
      if (!isOpen(pop) && !root.classList.contains('is-open')) return;
      closePop(pop);
      button.setAttribute('aria-expanded', 'false');
      root.classList.remove('is-open');
      if (current && current.root === root) current = null;
      if (refocus) button.focus({ preventScroll: true });
    }
    const choose = (i) => {
      if (!usable(i)) return;
      const o = items[i]._option;
      const changed = !o.selected;
      select.value = o.value;
      o.selected = true;
      sync();
      button.removeAttribute('aria-invalid');
      close();
      if (changed) fire(select);
    };

    const typeahead = (ch) => {
      const now = Date.now();
      typed = now - typedAt > 700 ? ch : typed + ch;
      typedAt = now;
      const start = typed.length === 1 ? active + 1 : active;
      for (let n = 0; n < items.length; n++) {
        const i = (start + n) % items.length;
        if (usable(i) && items[i].textContent.trim().toLowerCase().startsWith(typed.toLowerCase())) { setActive(i); return true; }
      }
      return false;
    };

    button.addEventListener('click', () => (root.classList.contains('is-open') ? close() : open()));
    button.addEventListener('keydown', (e) => {
      if (['ArrowDown', 'ArrowUp', 'Enter', ' '].includes(e.key)) { e.preventDefault(); open(); }
      else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) { open(); typeahead(e.key); e.preventDefault(); }
    });
    const keys = (e) => {
      const inSearch = e.target === search;
      switch (e.key) {
        case 'ArrowDown': e.preventDefault(); setActive(step(active, 1)); break;
        case 'ArrowUp': e.preventDefault(); setActive(step(active, -1)); break;
        case 'Home': if (!inSearch) { e.preventDefault(); setActive(first()); } break;
        case 'End': if (!inSearch) { e.preventDefault(); setActive(last()); } break;
        case 'PageDown': { e.preventDefault(); let i = active; for (let n = 0; n < 7; n++) i = step(i, 1); setActive(i); break; }
        case 'PageUp': { e.preventDefault(); let i = active; for (let n = 0; n < 7; n++) i = step(i, -1); setActive(i); break; }
        case 'Enter': e.preventDefault(); choose(active); break;
        case ' ': if (!inSearch) { e.preventDefault(); choose(active); } break;
        case 'Escape': e.preventDefault(); e.stopPropagation(); close(); break;
        case 'Tab': close(false); break;
        default:
          if (!inSearch && e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) typeahead(e.key);
      }
    };
    list.addEventListener('keydown', keys);
    search.addEventListener('keydown', keys);
    search.addEventListener('input', () => {
      const q = search.value.trim().toLowerCase();
      // A word that starts with what was typed ("l": Lisbon, Ljubljana, London).
      items.forEach((r) => { r.hidden = !!q && !r._search.includes(' ' + q); });
      list.querySelectorAll('[role="group"]').forEach((g) => { g.hidden = ![...g.querySelectorAll('.dd-opt')].some((r) => !r.hidden); });
      if (!usable(active)) setActive(first());
    });
    pop.addEventListener('toggle', (e) => { if (e.newState === 'closed' && root.classList.contains('is-open')) close(false); });
    pop._uiClose = () => close(false);
  }

  // ---------------------------------------------------------------- dates and times
  const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
  const SHORT = MONTHS.map((m) => m.slice(0, 3));
  const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const pad = (n) => String(n).padStart(2, '0');
  const h24 = () => document.body.dataset.timeFormat === '24';
  const iso = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const fromIso = (s) => {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s || '');
    return m ? new Date(+m[1], +m[2] - 1, +m[3]) : null;
  };
  const today = () => fromIso(document.body.dataset.today) || new Date();
  const yesterday = () => { const t = today(); return new Date(t.getFullYear(), t.getMonth(), t.getDate() - 1); };
  // "Fri, Dec 25, 2026" (mockup 49).
  const showDate = (d) => (d ? `${DAYS[(d.getDay() + 6) % 7]}, ${SHORT[d.getMonth()]} ${d.getDate()}, ${d.getFullYear()}` : '');
  const valid = (y, m, d) => {
    const x = new Date(y, m, d);
    return x.getFullYear() === y && x.getMonth() === m && x.getDate() === d ? x : null;
  };
  // Typed dates: 2026-12-25, 25.12.2026, 12/25/2026, Dec 25 2026, 25 Dec 2026, today.
  const parseDate = (raw) => {
    // A leading weekday ("Fri, Dec 25, 2026", as the field shows it) is ignored.
    const s = raw.trim().toLowerCase().replace(/,/g, ' ').replace(/\s+/g, ' ').replace(/^(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.? /, '');
    if (!s) return null;
    if (s === 'today') return today();
    let m = /^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$/.exec(s);
    if (m) return valid(+m[1], +m[2] - 1, +m[3]);
    m = /^(\d{1,2})\.(\d{1,2})\.(\d{2,4})\.?$/.exec(s);
    if (m) return valid(+m[3] < 100 ? 2000 + +m[3] : +m[3], +m[2] - 1, +m[1]);
    m = /^(\d{1,2})\/(\d{1,2})\/(\d{2,4})$/.exec(s);
    if (m) return valid(+m[3] < 100 ? 2000 + +m[3] : +m[3], +m[1] - 1, +m[2]);
    const mon = (w) => SHORT.findIndex((x) => w.startsWith(x.toLowerCase()));
    m = /^([a-z]+)\.? (\d{1,2}) (\d{4})$/.exec(s);
    if (m && mon(m[1]) >= 0) return valid(+m[3], mon(m[1]), +m[2]);
    m = /^(\d{1,2}) ([a-z]+)\.? (\d{4})$/.exec(s);
    if (m && mon(m[2]) >= 0) return valid(+m[3], mon(m[2]), +m[1]);
    return null;
  };
  // Typed times: 20:30, 2030, 8:30 pm, 8pm, 8.30.
  const parseTime = (raw) => {
    const s = raw.trim().toLowerCase().replace(/\s+/g, '');
    const m = /^(\d{1,2})(?:[:.h]?(\d{2}))?(am|pm|a|p)?$/.exec(s);
    if (!m) return null;
    let h = +m[1];
    const min = m[2] ? +m[2] : 0;
    if (m[3]) {
      if (h < 1 || h > 12) return null;
      h = (h % 12) + (m[3].startsWith('p') ? 12 : 0);
    }
    if (h > 23 || min > 59) return null;
    return `${pad(h)}:${pad(min)}`;
  };
  const showTime = (v) => {
    if (!v) return '';
    const [h, m] = v.split(':').map(Number);
    if (h24()) return `${pad(h)}:${pad(m)}`;
    return `${h % 12 || 12}:${pad(m)} ${h < 12 ? 'AM' : 'PM'}`;
  };

  const makeField = (real, kind, labelled) => {
    const vis = document.createElement('input');
    vis.type = 'text';
    vis.className = (real.getAttribute('class') || '').replace(/\bui-native\b/, '') + ' ui-picker-input';
    vis.autocomplete = 'off';
    vis.placeholder = kind === 'time' ? (h24() ? '20:30' : '8:30 PM') : 'Fri, Dec 25, 2026';
    vis.setAttribute('aria-haspopup', kind === 'time' ? 'listbox' : 'dialog');
    vis.setAttribute('aria-expanded', 'false');
    if (labelled) vis.setAttribute('aria-label', labelled);
    if (real.required) { vis.required = true; real.required = false; real.dataset.wasRequired = '1'; }
    if (real.disabled) vis.disabled = true;
    return vis;
  };

  // The calendar or clock drawn inside the field's right edge (mockup 49); a
  // click on it opens the field like a click on the text does.
  const fieldIcon = (kind, vis) => {
    const i = document.createElement('span');
    i.className = `ui-picker-icon ui-picker-icon-${kind}`;
    i.setAttribute('aria-hidden', 'true');
    i.innerHTML = kind === 'date'
      ? '<svg viewBox="0 0 16 16"><rect x="2.5" y="3.5" width="11" height="10" rx="2" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M2.5 6.5h11M5.5 2v3M10.5 2v3" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>'
      : '<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="5.75" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M8 5v3.25l2 1.25" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    i.addEventListener('pointerdown', (e) => { e.preventDefault(); vis.focus(); vis.click(); });
    return i;
  };

  const part = (vis, icon) => {
    const p = document.createElement('span');
    p.className = 'ui-picker-part';
    p.append(vis, icon);
    return p;
  };

  function datePop(root, vis, getValue, setValue, min, max) {
    const pop = document.createElement('div');
    pop.className = 'dp-pop menu-surface';
    pop.setAttribute('popover', 'manual');
    pop.setAttribute('role', 'dialog');
    pop.setAttribute('aria-label', 'Choose a date');
    root.appendChild(pop);
    let view = null;
    let focusDay = null;
    const inRange = (d) => (!min || iso(d) >= min) && (!max || iso(d) <= max);
    const render = () => {
      const y = view.getFullYear();
      const mo = view.getMonth();
      const first = new Date(y, mo, 1);
      const lead = (first.getDay() + 6) % 7;
      const days = new Date(y, mo + 1, 0).getDate();
      const sel = getValue();
      const t = iso(today());
      let cells = '';
      for (let i = 0; i < lead; i++) cells += '<span></span>';
      for (let d = 1; d <= days; d++) {
        const date = new Date(y, mo, d);
        const v = iso(date);
        const ok = inRange(date);
        cells += `<button type="button" class="dp-day${v === sel ? ' is-selected' : ''}${v === t ? ' is-today' : ''}" data-v="${v}" tabindex="${focusDay && iso(focusDay) === v ? 0 : -1}"${ok ? '' : ' disabled aria-disabled="true"'} aria-label="${DAYS[(date.getDay() + 6) % 7]}, ${MONTHS[mo]} ${d}, ${y}"${v === sel ? ' aria-pressed="true"' : ''}>${d}</button>`;
      }
      pop.innerHTML = `<div class="dp-head"><button type="button" class="dp-nav" data-step="-1" aria-label="Previous month"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M10 4L6 8l4 4" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/></svg></button><span class="dp-title" aria-live="polite">${MONTHS[mo]} ${y}</span><button type="button" class="dp-nav" data-step="1" aria-label="Next month"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 4l4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/></svg></button></div><div class="dp-week" aria-hidden="true">${DAYS.map((d) => `<span>${d.slice(0, 1)}</span>`).join('')}</div><div class="dp-grid">${cells}</div><div class="dp-foot"><button type="button" class="dp-yesterday"${inRange(yesterday()) ? '' : ' disabled'}>Yesterday</button><button type="button" class="dp-today"${inRange(today()) ? '' : ' disabled'}>Today</button></div>`;
    };
    const focusOn = (d) => {
      if (d.getMonth() !== view.getMonth() || d.getFullYear() !== view.getFullYear()) view = new Date(d.getFullYear(), d.getMonth(), 1);
      focusDay = d;
      render();
      const b = pop.querySelector(`[data-v="${iso(d)}"]`);
      if (b) b.focus({ preventScroll: true });
    };
    const api = {
      root,
      pop,
      anchor: vis,
      open(focus) {
        if (current && current.root !== root) current.close(false);
        const sel = fromIso(getValue()) || today();
        view = new Date(sel.getFullYear(), sel.getMonth(), 1);
        focusDay = sel;
        render();
        openPop(vis, pop);
        vis.setAttribute('aria-expanded', 'true');
        current = api;
        if (focus) focusOn(sel);
      },
      close(refocus = true) {
        if (!isOpen(pop)) return;
        closePop(pop);
        vis.setAttribute('aria-expanded', 'false');
        if (current === api) current = null;
        if (refocus) vis.focus({ preventScroll: true });
      },
    };
    pop._uiClose = () => api.close(false);
    pop.addEventListener('pointerdown', (e) => { if (e.target.closest('button')) e.preventDefault(); });
    pop.addEventListener('click', (e) => {
      const nav = e.target.closest('.dp-nav');
      if (nav) { view = new Date(view.getFullYear(), view.getMonth() + +nav.dataset.step, 1); focusDay = null; render(); return; }
      const quick = e.target.closest('.dp-today, .dp-yesterday');
      if (quick) {
        const t = quick.classList.contains('dp-today') ? today() : yesterday();
        if (inRange(t)) { setValue(iso(t)); api.close(); }
        return;
      }
      const day = e.target.closest('.dp-day');
      if (day && !day.disabled) { setValue(day.dataset.v); api.close(); }
    });
    pop.addEventListener('keydown', (e) => {
      const day = e.target.closest('.dp-day');
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); api.close(); return; }
      if (!day) return;
      const d = fromIso(day.dataset.v);
      const move = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[e.key];
      if (move) { e.preventDefault(); focusOn(new Date(d.getFullYear(), d.getMonth(), d.getDate() + move)); }
      else if (e.key === 'PageUp' || e.key === 'PageDown') { e.preventDefault(); focusOn(new Date(d.getFullYear(), d.getMonth() + (e.key === 'PageUp' ? -1 : 1), Math.min(d.getDate(), 28))); }
      else if (e.key === 'Home') { e.preventDefault(); focusOn(new Date(d.getFullYear(), d.getMonth(), d.getDate() - ((d.getDay() + 6) % 7))); }
      else if (e.key === 'End') { e.preventDefault(); focusOn(new Date(d.getFullYear(), d.getMonth(), d.getDate() + (6 - ((d.getDay() + 6) % 7)))); }
    });
    return api;
  }

  function timePop(root, vis, getValue, setValue) {
    const pop = document.createElement('div');
    pop.className = 'dd-pop menu-surface tp-pop';
    pop.setAttribute('popover', 'manual');
    const list = document.createElement('div');
    list.className = 'dd-list';
    list.setAttribute('role', 'listbox');
    list.setAttribute('aria-label', 'Times, every 30 minutes');
    list.id = nextId('tp');
    vis.setAttribute('aria-controls', list.id);
    pop.appendChild(list);
    root.appendChild(pop);
    const rows = [];
    for (let i = 0; i < 48; i++) {
      const v = `${pad(Math.floor(i / 2))}:${i % 2 ? '30' : '00'}`;
      const r = document.createElement('div');
      r.className = 'dd-opt';
      r.id = nextId('tp-o');
      r.setAttribute('role', 'option');
      r.dataset.v = v;
      r.addEventListener('pointerdown', (e) => e.preventDefault());
      r.addEventListener('click', () => { setValue(v); api.close(); });
      list.appendChild(r);
      rows.push(r);
    }
    let active = -1;
    const setActive = (i) => {
      if (i < 0 || i >= rows.length) return;
      rows.forEach((r) => r.classList.remove('is-active'));
      active = i;
      rows[i].classList.add('is-active');
      vis.setAttribute('aria-activedescendant', rows[i].id);
      rows[i].scrollIntoView({ block: 'nearest' });
    };
    const api = {
      root,
      pop,
      anchor: vis,
      open() {
        if (current && current.root !== root) current.close(false);
        const v = getValue();
        rows.forEach((r) => {
          r.textContent = showTime(r.dataset.v);
          r.setAttribute('aria-selected', r.dataset.v === v ? 'true' : 'false');
        });
        openPop(vis, pop);
        vis.setAttribute('aria-expanded', 'true');
        current = api;
        const [h, m] = (v || '19:00').split(':').map(Number);
        const i = Math.min(47, h * 2 + (m >= 30 ? 1 : 0));
        rows[i].scrollIntoView({ block: 'center' });
        setActive(i);
      },
      close(refocus = false) {
        if (!isOpen(pop)) return;
        closePop(pop);
        vis.setAttribute('aria-expanded', 'false');
        vis.removeAttribute('aria-activedescendant');
        if (current === api) current = null;
        if (refocus) vis.focus({ preventScroll: true });
      },
      key(e) {
        if (!isOpen(pop)) {
          if (e.key === 'ArrowDown' || (e.key === 'ArrowUp' && e.altKey)) { e.preventDefault(); api.open(); }
          return;
        }
        if (e.key === 'ArrowDown') { e.preventDefault(); setActive(active + 1); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(active - 1); }
        else if (e.key === 'PageDown') { e.preventDefault(); setActive(Math.min(47, active + 6)); }
        else if (e.key === 'PageUp') { e.preventDefault(); setActive(Math.max(0, active - 6)); }
        else if (e.key === 'Enter' && active >= 0) { e.preventDefault(); setValue(rows[active].dataset.v); api.close(); }
        else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); api.close(); }
      },
    };
    pop._uiClose = () => api.close(false);
    return api;
  }

  function enhancePicker(real) {
    if (real.dataset.uiReady) return;
    real.dataset.uiReady = '1';
    const kind = real.dataset.picker;
    const label = labelText(real);
    const root = document.createElement('span');
    root.className = `ui-picker ui-picker-${kind}`;
    real.parentNode.insertBefore(root, real);
    root.appendChild(real);
    hide(real);
    const min = real.getAttribute('min') || real.dataset.min || '';
    const max = real.getAttribute('max') || real.dataset.max || '';

    const parts = { date: null, time: null };
    const getDate = () => (kind === 'datetime' ? real.value.slice(0, 10) : real.value);
    const getTime = () => (kind === 'datetime' ? real.value.slice(11, 16) : real.value);
    const write = (date, time) => {
      const v = kind === 'date' ? date : kind === 'time' ? time : (date && time ? `${date}T${time}` : '');
      if (real.value === v) { show(); return; }
      real.value = v;
      fire(real);
    };
    const show = () => {
      if (parts.date) { parts.date.value = showDate(fromIso(getDate())); parts.date.removeAttribute('aria-invalid'); }
      if (parts.time) { parts.time.value = showTime(getTime()); parts.time.removeAttribute('aria-invalid'); }
    };
    watchValue(real, show);
    real.addEventListener('input', show);

    if (kind === 'date' || kind === 'datetime') {
      const vis = makeField(real, 'date', kind === 'datetime' ? `${label || 'Date'}, date` : label);
      root.appendChild(part(vis, fieldIcon('date', vis)));
      parts.date = vis;
      const cal = datePop(root, vis, getDate, (v) => write(v, getTime() || '20:00'), min.slice(0, 10), max.slice(0, 10));
      vis.addEventListener('click', () => (isOpen(cal.pop) ? cal.close(false) : cal.open(false)));
      vis.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowDown' || (e.key === 'Enter' && !vis.value.trim())) { e.preventDefault(); cal.open(true); }
        else if (e.key === 'Escape' && isOpen(cal.pop)) { e.preventDefault(); e.stopPropagation(); cal.close(); }
        else if (e.key === 'Enter') { commitDate(); }
      });
      const commitDate = () => {
        const raw = vis.value;
        if (!raw.trim()) { if (kind === 'date') write('', ''); return; }
        const d = parseDate(raw);
        if (!d || (min && iso(d) < min.slice(0, 10)) || (max && iso(d) > max.slice(0, 10))) { vis.setAttribute('aria-invalid', 'true'); return; }
        write(iso(d), getTime() || '20:00');
      };
      vis.addEventListener('change', commitDate);
    }
    if (kind === 'time' || kind === 'datetime') {
      const vis = makeField(real, 'time', kind === 'datetime' ? `${label || 'Time'}, time` : label);
      root.appendChild(part(vis, fieldIcon('time', vis)));
      parts.time = vis;
      const tl = timePop(root, vis, getTime, (v) => write(getDate() || iso(today()), v));
      vis.setAttribute('role', 'combobox');
      vis.setAttribute('aria-autocomplete', 'none');
      vis.addEventListener('click', () => (isOpen(tl.pop) ? tl.close() : tl.open()));
      vis.addEventListener('keydown', tl.key);
      const commitTime = () => {
        const raw = vis.value;
        if (!raw.trim()) { if (kind === 'time') write('', ''); return; }
        const t = parseTime(raw);
        if (!t) { vis.setAttribute('aria-invalid', 'true'); return; }
        write(getDate() || iso(today()), t);
      };
      vis.addEventListener('change', commitTime);
      vis.addEventListener('blur', () => setTimeout(() => { if (document.activeElement !== vis) tl.close(); }, 120));
    }
    // A form keeps the typed text if it is submitted straight from the field.
    const form = real.form;
    if (form) form.addEventListener('submit', () => { if (parts.date) parts.date.dispatchEvent(new Event('change')); if (parts.time) parts.time.dispatchEvent(new Event('change')); }, true);
    show();
  }

  // ---------------------------------------------------------------- confirm
  const ask = (el) => window.confirmModal(el.dataset.confirm, { label: el.dataset.confirmLabel, danger: el.dataset.confirmTone !== 'neutral' });
  document.addEventListener('submit', (e) => {
    const form = e.target;
    const btn = e.submitter && e.submitter.dataset.confirm ? e.submitter : null;
    const asker = btn || (form.dataset && form.dataset.confirm ? form : null);
    if (!asker || form._uiConfirmed) { form._uiConfirmed = false; return; }
    e.preventDefault();
    e.stopImmediatePropagation();
    const submitter = e.submitter;
    ask(asker).then((ok) => {
      if (!ok) return;
      form._uiConfirmed = true;
      form.requestSubmit(submitter || undefined);
    });
  }, true);

  // ---------------------------------------------------------------- undo toast
  // remove_from_list and "Remove last watched" (0.211.0) answer with HX-Trigger
  // spool:undo-toast {message, url, token}: the UI kit toast with Undo for 8
  // seconds (paused while hovered or focused). Undo posts the token back; the
  // blocks that show it then refresh themselves (static/js/live.js).
  const UNDO_MS = 8000;
  const toastStack = () => {
    let stack = document.getElementById('toast-stack');
    if (!stack) {
      stack = document.createElement('div');
      stack.id = 'toast-stack';
      stack.setAttribute('aria-live', 'polite');
      stack.className = 'toast-stack fixed top-[4.5rem] lg:top-[6rem] inset-x-4 sm:inset-x-auto sm:right-4 sm:w-[27rem] z-[100] flex flex-col gap-2.5 pointer-events-none';
      document.body.appendChild(stack);
    }
    return stack;
  };
  const showUndoToast = (detail) => {
    const tpl = document.getElementById('undo-toast-tpl');
    if (!tpl || !detail || !detail.token) return;
    const el = tpl.content.firstElementChild.cloneNode(true);
    el.querySelector('[data-toast-text]').textContent = detail.message || 'Removed';
    let timer = null;
    const dismiss = () => {
      clearTimeout(timer);
      el.classList.add('spool-toast-leaving');
      setTimeout(() => el.remove(), 180);
    };
    const arm = () => { clearTimeout(timer); timer = setTimeout(dismiss, UNDO_MS); };
    el.querySelector('.toast-close').addEventListener('click', dismiss);
    const undo = el.querySelector('[data-toast-undo]');
    undo.addEventListener('click', () => {
      undo.disabled = true;
      clearTimeout(timer);
      const body = new FormData();
      body.append('token', detail.token);
      const send = () => fetch(detail.url, {
        method: 'POST', body, credentials: 'same-origin',
        headers: { 'X-CSRFToken': document.cookie.match(/csrftoken=([^;]+)/)?.[1] || '' },
      }).then((r) => {
        if (r.status >= 500) throw new Error(String(r.status));
        return r.json().catch(() => ({}));
      }).then((data) => {
        if (data && data.restored) {
          // 0.211.0: no reload - the blocks that show it refresh themselves (static/js/live.js).
          const kinds = data.kinds || ['list'];
          if (kinds.includes('list')) document.body.dispatchEvent(new CustomEvent('list-changed', { bubbles: true }));
          window.spoolLive?.changed({ title: data.title ?? null, kinds });
          // 0.212.0: History's group panel puts the play back at its old place itself.
          if (typeof detail.onRestored === 'function') detail.onRestored(data);
          el.querySelector('[data-toast-text]').textContent = data.message || 'Back on the list';
          undo.remove();
          arm();
          return;
        }
        el.querySelector('[data-toast-text]').textContent = data && data.reason === 'already' ? 'It is already back on the list' : 'Could not undo that';
        undo.remove();
        arm();
      }).catch(() => {
        // Offline or a server error: say so, with Try again (static/js/actions.js).
        undo.disabled = false;
        arm();
        window.spoolActions?.failed(() => { undo.disabled = true; send(); });
      });
      send();
    });
    el.addEventListener('mouseenter', () => clearTimeout(timer));
    el.addEventListener('mouseleave', arm);
    el.addEventListener('focusin', () => clearTimeout(timer));
    el.addEventListener('focusout', arm);
    toastStack().appendChild(el);
    arm();
  };
  document.addEventListener('spool:undo-toast', (e) => showUndoToast(e.detail));

  // ---------------------------------------------------------------- pinned bars
  // A sticky bar marked data-stick-bg gets .is-stuck while it is pinned, so
  // it only paints the page colour behind itself then (title page tabs: see
  // .tl-tabs in app.css). Checked once per frame while scrolling.
  const trackStuck = () => {
    const bars = document.querySelectorAll('[data-stick-bg]');
    if (!bars.length) return;
    const update = () => bars.forEach((bar) => {
      const style = getComputedStyle(bar);
      const pin = parseFloat(style.top) || 0;
      bar.classList.toggle('is-stuck', style.position === 'sticky' && bar.getBoundingClientRect().top <= pin + 0.5);
    });
    let queued = false;
    const later = () => {
      if (queued) return;
      queued = true;
      requestAnimationFrame(() => { queued = false; update(); });
    };
    window.addEventListener('scroll', later, { passive: true });
    window.addEventListener('resize', later, { passive: true });
    update();
  };
  document.addEventListener('DOMContentLoaded', trackStuck);
  // ---------------------------------------------------------------- content warnings
  // The opened content warnings (content_warnings_open.html): group pills,
  // Show all, the three folded groups and Find a topic, all on the tiles
  // already in the page (0 requests). Each list shows `limit` tiles (12),
  // and CSS hides ranks from `phoneLimit` (6) on a phone (.is-past-phone).
  window.cwOpen = (limit, phoneLimit) => ({
    limit,
    phoneLimit,
    q: '',
    group: '',
    fold: '',
    more: {},
    counts: {},
    hits: 0,
    get searching() { return this.q.trim().length > 0; },
    init() {
      ['q', 'group', 'fold', 'more'].forEach((key) => this.$watch(key, () => this.apply()));
      this.apply();
    },
    pick(group) { this.group = group; this.more = { ...this.more, yes: false }; },
    toggle(key) {
      this.fold = this.fold === key ? '' : key;
      this.more = { ...this.more, [key]: false };
    },
    // Shows the first `limit` tiles of a list that match its filter (all of
    // them once Show all was used) and returns how many match.
    limitList(list, key) {
      const group = key === 'yes' ? this.group : '';
      let rank = 0;
      list.querySelectorAll('.cw-tile').forEach((tile) => {
        const match = !group || tile.dataset.group === group;
        tile.hidden = !match || (!this.more[key] && rank >= this.limit);
        tile.classList.toggle('is-past-phone', match && !this.more[key] && rank >= this.phoneLimit);
        if (match) rank += 1;
      });
      return rank;
    },
    apply() {
      const counts = {};
      this.$root.querySelectorAll('[data-list]').forEach((list) => {
        const key = list.dataset.list;
        if (key === 'all') return;
        counts[key] = this.limitList(list, key);
      });
      this.counts = counts;
      const query = this.q.trim().toLowerCase();
      let hits = 0;
      this.$root.querySelectorAll('[data-list="all"] .cw-tile').forEach((tile) => {
        const hit = query !== '' && tile.dataset.name.includes(query);
        tile.hidden = !hit;
        if (hit) hits += 1;
      });
      this.hits = hits;
    },
  });

  // ---------------------------------------------------------------- start
  const scan = (root) => {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll('select[data-dd]:not([data-ui-ready])').forEach(enhanceSelect);
    root.querySelectorAll('input[data-picker]:not([data-ui-ready])').forEach(enhancePicker);
  };
  window.spoolUi = { scan };
  document.addEventListener('DOMContentLoaded', () => scan(document));
  document.addEventListener('htmx:load', (e) => scan(e.target));
  // Alpine's x-model sets option.selected itself once it starts; redraw then.
  document.addEventListener('alpine:initialized', () => document.querySelectorAll('select[data-ui-ready]').forEach((s) => s.dispatchEvent(new Event('ui-sync'))));
  document.addEventListener('htmx:afterSettle', () => document.querySelectorAll('select[data-ui-ready]').forEach((s) => s.dispatchEvent(new Event('ui-sync'))));
})();
