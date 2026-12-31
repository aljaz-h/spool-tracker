/*
 * Rows on phones (0.216.0, phone-prompt.md version 1, "Sideways scrolling").
 * Below the width where the bottom bar shows; computers are untouched.
 *
 * - A row of buttons, tabs or filters that doesn't fit never scrolls
 *   sideways: it becomes one dropdown button (the chosen item's name and a
 *   chevron) that opens a sheet with the items. Choosing one clicks the
 *   original, so links, htmx and Alpine tabs work exactly as before. A row
 *   that fits stays as it is.
 * - The title page's tabs show the tabs that fit and put the rest in "More"
 *   (the chosen tab always stays in view).
 * - Rows that do scroll sideways (posters, cast, Continue watching, the
 *   heatmap) get a soft fade where there is more: CSS masks in app.css,
 *   switched by data-hfade here ("r", "l", "l r"). A mask never blocks taps.
 */
(() => {
  'use strict';

  const PHONE = window.matchMedia('(max-width: 63.99rem)');
  const DD_ROWS = '.hist-type, .lst-who, .discover-type, .discover-tabs, .st-jump, .bdg-nav, .ntf-cats, .set-logs-bar > .seg, .pf-dept-seg, .tabs-line, .cw-pills';
  const MORE_ROWS = '.tl-tabs';
  // Always a dropdown on phones, even when it would fit (0.217.0: Movies/TV/Anime's
  // one row of buttons: type, category, filters).
  const ALWAYS_DD = '.discover-type, .discover-tabs, .hist-type, .lst-who, .bdg-nav';
  const FADE_ROWS = '.media-row, .landscape-row, .dash-continue, .shelf-row, .tl-people, .tl-similar-row, .scroll-row, .heat-scroll, .season-tiles, .lst-added-row, .pp-pins, .tl-scroll, .bdg-almost-list, .pf-years';
  const CHEVRON = '<svg viewBox="0 0 24 24" aria-hidden="true" class="w-4 h-4 flex-none"><path d="m6 9 6 6 6-6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  const CHECK = '<svg viewBox="0 0 16 16" aria-hidden="true" class="dd-opt-check"><path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  const isActive = (b) => {
    const cur = b.getAttribute('aria-current');
    return (cur && cur !== 'false') || b.getAttribute('aria-selected') === 'true' || b.getAttribute('aria-pressed') === 'true'
      || b.classList.contains('is-active') || b.classList.contains('active') || !!(b.querySelector && b.querySelector('input:checked'));
  };
  // "Episodes 228", not "Episodes228": the parts of the label, spaced.
  const labelOf = (b) => {
    const parts = [...b.childNodes].map((n) => (n.nodeType === 1 && n.matches('svg, .sr-only') ? '' : n.textContent || '').trim()).filter(Boolean);
    return (parts.join(' ') || b.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
  };
  const itemsOf = (row) => [...row.querySelectorAll('a[href], button, label')]
    .filter((b) => !b.closest('.row-dd, .row-dd-menu, .row-more') && !(b.parentElement && b.parentElement.closest('a, button, label')) && labelOf(b));

  // ------------------------------------------------------------- the sheet
  // One menu panel per row, next to it in the page (it goes when an htmx
  // swap replaces the row); sheets.js shows it as a phone sheet.
  function menuFor(host, title) {
    if (host._rowMenu && host._rowMenu.isConnected) return host._rowMenu;
    const panel = document.createElement('div');
    panel.className = 'menu-surface row-dd-menu';
    panel.setAttribute('popover', 'manual');
    panel.setAttribute('data-sheet', '');
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-label', title || 'Choose');
    panel._uiClose = () => { try { panel.hidePopover(); } catch (e) { /* closed */ } };
    host.insertAdjacentElement('afterend', panel);
    host._rowMenu = panel;
    return panel;
  }
  function openMenu(button, host, items, title) {
    const panel = menuFor(host, title);
    panel.innerHTML = '';
    if (title) {
      const h = document.createElement('div');
      h.className = 'dd-sheet-head';
      h.textContent = title;
      panel.appendChild(h);
    }
    const list = document.createElement('div');
    list.className = 'row-dd-list';
    items.forEach((item) => {
      const opt = document.createElement('button');
      opt.type = 'button';
      opt.className = 'dd-opt';
      opt.setAttribute('aria-pressed', isActive(item) ? 'true' : 'false');
      opt.innerHTML = `<span class="dd-opt-text"></span>${CHECK}`;
      opt.querySelector('.dd-opt-text').textContent = labelOf(item);
      opt.addEventListener('click', () => {
        const choose = () => { item.click(); setTimeout(refreshAll, 60); };
        const navigates = item.tagName === 'A' && (!item.hasAttribute('@click') || item.hasAttribute('data-phone-href')) && !item.getAttribute('href').startsWith('#');
        if (navigates && window.spoolSheets) window.spoolSheets.leave(choose);
        else { panel._uiClose(); choose(); }
      });
      list.appendChild(opt);
    });
    panel.appendChild(list);
    button.setAttribute('aria-expanded', 'true');
    const off = () => { button.setAttribute('aria-expanded', 'false'); panel.removeEventListener('toggle', onToggle); };
    const onToggle = (e) => { if (e.newState === 'closed') off(); };
    panel.addEventListener('toggle', onToggle);
    try { panel.showPopover(); } catch (e) { /* shown */ }
  }

  // ------------------------------------------------------------- dropdown rows
  const titleOf = (row) => row.getAttribute('aria-label') || (row.closest('[aria-label]') && row.closest('[aria-label]').getAttribute('aria-label')) || '';

  function dropdown(row) {
    let btn = row._rowDd;
    if (!PHONE.matches) { unDropdown(row); return; }
    row.classList.remove('rowdd-hidden');
    const over = row.matches(ALWAYS_DD) ? row.getClientRects().length > 0 : row.clientWidth > 0 && row.scrollWidth > row.clientWidth + 2;
    if (!over) { unDropdown(row); return; }
    if (!btn || !btn.isConnected) {
      // The row was swapped out for a new one (Badges' categories come back
      // out of band with each category): its old dropdown goes with it.
      const prev = row.previousElementSibling;
      if (prev && prev.classList.contains('row-dd') && prev._row !== row) prev.remove();
      btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'row-dd';
      btn.setAttribute('aria-haspopup', 'dialog');
      btn.setAttribute('aria-expanded', 'false');
      btn.innerHTML = `<span class="row-dd-label"></span>${CHEVRON}`;
      btn.addEventListener('click', () => openMenu(btn, row, itemsOf(row), titleOf(row)));
      row.insertAdjacentElement('beforebegin', btn);
      row._rowDd = btn;
      btn._row = row;
    }
    const items = itemsOf(row);
    const cur = items.find(isActive);
    const title = titleOf(row);
    btn.querySelector('.row-dd-label').textContent = cur ? labelOf(cur) : title || 'Choose';
    btn.setAttribute('aria-label', `${title ? `${title}: ` : ''}${cur ? labelOf(cur) : 'choose'}`);
    row.classList.add('rowdd-hidden');
  }
  function unDropdown(row) {
    row.classList.remove('rowdd-hidden');
    if (row._rowDd) { row._rowDd.remove(); row._rowDd = null; }
  }

  // ------------------------------------------------------------- tabs + More
  // The tabs, also those inside a display: contents wrapper (the title page's
  // Cast and Media tabs arrive later inside <span class="contents">).
  const tabsOf = (seg) => [...seg.querySelectorAll(':scope > button, :scope > a, :scope > .contents > button, :scope > .contents > a')]
    .filter((b) => !b.classList.contains('row-more'));
  function fitMore(nav) {
    const seg = nav.querySelector(':scope > .seg') || nav;
    const tabs = tabsOf(seg);
    tabs.forEach((t) => t.classList.remove('fit-hidden'));
    let more = seg.querySelector(':scope > .row-more');
    if (!PHONE.matches || nav.clientWidth === 0 || nav.scrollWidth <= nav.clientWidth + 2) {
      if (more) more.remove();
      return;
    }
    if (!more) {
      more = document.createElement('button');
      more.type = 'button';
      more.className = 'seg-item row-more';
      more.setAttribute('aria-haspopup', 'dialog');
      more.setAttribute('aria-expanded', 'false');
      more.innerHTML = `<span>More</span>${CHEVRON}`;
      more.addEventListener('click', () => openMenu(more, nav, tabsOf(seg).filter((t) => t.classList.contains('fit-hidden')), nav.getAttribute('aria-label') || 'More'));
      seg.appendChild(more);
    }
    const gap = parseFloat(getComputedStyle(seg).columnGap) || 0;
    const room = nav.clientWidth - more.getBoundingClientRect().width - gap - 2;
    const widths = tabs.map((t) => t.getBoundingClientRect().width + gap);
    const keep = [];
    let used = 0;
    tabs.forEach((t, i) => { if (used + widths[i] <= room) { keep.push(i); used += widths[i]; } });
    const active = tabs.findIndex(isActive);
    if (active >= 0 && !keep.includes(active)) {
      // The chosen tab stays in view: drop tabs from the end until it fits.
      while (keep.length && used + widths[active] > room) used -= widths[keep.pop()];
      keep.push(active);
    }
    tabs.forEach((t, i) => t.classList.toggle('fit-hidden', !keep.includes(i)));
    if (!tabs.some((t) => t.classList.contains('fit-hidden'))) more.remove();
  }

  // ------------------------------------------------------------- fades
  // Measured and written separately, so a page full of rows is laid out once.
  function fadeValue(row) {
    if (!PHONE.matches) return null;
    const max = row.scrollWidth - row.clientWidth;
    const x = Math.abs(row.scrollLeft);
    return [x > 2 ? 'l' : '', max - x > 2 ? 'r' : ''].filter(Boolean).join(' ');
  }
  function setFade(row, v) {
    if (v === null) { if (row.hasAttribute('data-hfade')) row.removeAttribute('data-hfade'); }
    else if (row.getAttribute('data-hfade') !== v) row.setAttribute('data-hfade', v);
  }
  function fade(row) { setFade(row, fadeValue(row)); }

  // ------------------------------------------------------------- wiring
  // Everything that changed waits for the next frame and is done in one go:
  // the rows that turn into a dropdown or "More" first, then every fade is
  // measured before any is written (no layout per row while a page loads).
  const queue = new Set();
  let frame = 0;
  function schedule(el) {
    queue.add(el);
    if (!frame) frame = requestAnimationFrame(flush);
  }
  function flush() {
    frame = 0;
    const els = [...queue].filter((el) => el.isConnected);
    queue.clear();
    if (!PHONE.matches) {
      // Computers: only undo what a phone width did (no measuring).
      els.forEach((el) => {
        if (el.matches(MORE_ROWS) && el.querySelector('.fit-hidden, .row-more')) fitMore(el);
        else if (el.matches(DD_ROWS) && (el._rowDd || el.classList.contains('rowdd-hidden'))) dropdown(el);
        if (el.matches(FADE_ROWS)) setFade(el, null);
      });
      return;
    }
    els.forEach(rowNow);
    const fades = els.filter((el) => el.matches(FADE_ROWS));
    const values = fades.map(fadeValue);
    fades.forEach((el, i) => setFade(el, values[i]));
  }
  // A row that becomes a dropdown or "More" does so at once (no frame
  // with the long row first); only the fades wait for the frame.
  function rowNow(el) {
    if (!PHONE.matches || !el.isConnected) return;
    if (el.matches(MORE_ROWS)) fitMore(el);
    else if (el.matches(DD_ROWS)) dropdown(el);
  }
  const sized = new ResizeObserver((entries) => entries.forEach((e) => schedule(e.target)));
  function attach(root) {
    if (!root || root.nodeType !== 1) return;
    const all = [];
    if (root.matches(`${DD_ROWS}, ${MORE_ROWS}, ${FADE_ROWS}`)) all.push(root);
    root.querySelectorAll(`${DD_ROWS}, ${MORE_ROWS}, ${FADE_ROWS}`).forEach((n) => all.push(n));
    all.forEach((el) => {
      if (!el._rowsReady) {
        el._rowsReady = true;
        sized.observe(el);
        if (el.matches(FADE_ROWS)) el.addEventListener('scroll', () => fade(el), { passive: true });
        if (el.matches(MORE_ROWS)) {
          // The chosen tab changes (Alpine): keep it in view.
          new MutationObserver(() => { clearTimeout(el._fitT); el._fitT = setTimeout(() => fitMore(el), 30); })
            .observe(el, { subtree: true, attributes: true, attributeFilter: ['class', 'aria-selected'] });
        }
        if (el.matches(DD_ROWS)) {
          el.addEventListener('click', () => setTimeout(() => schedule(el), 60));
          // The chosen item or a count changes without the row resizing
          // (Alpine, a live update): the dropdown's label follows.
          // Its own class is ours (rowdd-hidden): that alone never counts.
          new MutationObserver((recs) => { if (recs.some((r) => r.target !== el || r.type !== 'attributes')) schedule(el); }).observe(el, {
            subtree: true, childList: true, characterData: true,
            attributes: true, attributeFilter: ['class', 'aria-current', 'aria-selected', 'aria-pressed'],
          });
        }
      }
      rowNow(el);  // observing also reports its size once: that does the fade
    });
  }
  // ------------------------------------------------------------- phone addresses
  // A link with data-phone-href goes there on phones (Stats' sections, 0.218.0),
  // and a link to a Stats page opens one section there: Overview.
  const STATS_PATH = /^\/(profile\/\d+\/)?stats\/$/;
  function phoneLinks(root) {
    (root.querySelectorAll ? [root, ...root.querySelectorAll('a[href]')] : []).forEach((a) => {
      if (!a.matches || !a.matches('a[href]')) return;
      if (a.hasAttribute('data-phone-href')) {
        if (!a.dataset.deskHref) a.dataset.deskHref = a.getAttribute('href');
        a.setAttribute('href', PHONE.matches ? a.dataset.phoneHref : a.dataset.deskHref);
        return;
      }
      let url;
      try { url = new URL(a.getAttribute('href'), location.href); } catch (e) { return; }
      if (url.origin !== location.origin || !STATS_PATH.test(url.pathname)) return;
      if (PHONE.matches && !url.searchParams.has('section')) {
        a.dataset.deskHref = a.getAttribute('href');
        url.searchParams.set('section', 'overview');
        a.setAttribute('href', url.pathname + url.search);
      } else if (!PHONE.matches && a.dataset.deskHref) {
        a.setAttribute('href', a.dataset.deskHref);
        delete a.dataset.deskHref;
      }
    });
  }

  function refreshAll() { document.querySelectorAll(`${DD_ROWS}, ${MORE_ROWS}, ${FADE_ROWS}`).forEach(schedule); }

  document.addEventListener('DOMContentLoaded', () => { attach(document.body); phoneLinks(document.body); });
  document.addEventListener('htmx:load', (e) => { attach(e.target); phoneLinks(e.target); });
  document.addEventListener('htmx:afterSettle', () => setTimeout(refreshAll, 0));
  document.addEventListener('alpine:initialized', () => setTimeout(refreshAll, 0));
  window.addEventListener('load', refreshAll);
  PHONE.addEventListener('change', () => { refreshAll(); phoneLinks(document.body); });
})();
