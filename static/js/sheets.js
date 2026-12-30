/*
 * Phone sheets (0.216.0, phone-prompt.md version 1).
 *
 * Below the width where the bottom bar shows (63.99rem, Tailwind's lg), every
 * dropdown, menu, popover, picker and popup opens as the same sheet from the
 * bottom of the screen. Computers are untouched: nothing here acts unless the
 * phone query matches when a panel opens.
 *
 * How: the panels stay where they are in the page (Alpine scopes, $refs and
 * htmx targets keep working) and are shown in the browser's top layer, so
 * they cover the bottom bar and no ancestor can clip them. A panel counts
 * when it is one of the floating kinds below (or carries data-sheet) and
 * becomes visible; it is noticed by watching class/style/open changes and
 * popover toggles, so each menu's own open/close code is left as it was.
 *
 * - A handle at the top; closes by swiping down (from the handle, or from
 *   anywhere while the sheet is scrolled to its top), a tap outside, Escape
 *   and the back button (back only closes the sheet, the page stays).
 * - At most 85% of the screen high (less with the keyboard open), scrolls
 *   inside; the page behind doesn't scroll.
 * - Focus moves into the sheet and back to the button afterwards; Tab stays
 *   inside; screen readers get role=dialog unless the panel has its own role.
 * - Sheets can stack (a date picker inside "Mark watched"): Escape and back
 *   close the top one only.
 *
 * data-sheet="screen" (the phone search screen) only takes part in the
 * history (back closes it), Escape and focus return: it draws itself.
 *
 * Closing goes through each menu's own state, so the page stays consistent:
 * data-sheet-close="<Alpine expression>" when the panel has one, the nearest
 * Alpine `open` otherwise, ui-controls' own close for its dropdowns and
 * pickers, dialog.close() for dialogs.
 */
(() => {
  'use strict';

  const PHONE = window.matchMedia('(max-width: 63.99rem)');
  const PANELS = '.spool-popover, .menu-surface, [x-ref="panel"], .dd-pop, .dp-pop, [data-sheet]';
  const DIALOGS = 'dialog.modal';
  const SKIP = '[data-sheet="off"], .dock-bar, .spool-tooltip';
  const stack = []; // { el, box, opener, kind, entries, added: {...}, handle }
  let lastTap = null;
  let ignorePops = 0;
  let pendingBack = null;
  let swallowClick = false;
  let passThrough = null;

  const top = () => stack[stack.length - 1];
  const isPanel = (el) => el && el.nodeType === 1 && el.matches(PANELS) && !el.matches(SKIP) && !el.closest('.dock-bar');
  const isDialog = (el) => el && el.nodeType === 1 && el.matches(DIALOGS) && !el.matches(SKIP);
  const inSheet = (node) => stack.some((s) => s.el.contains(node));

  // The button a panel was opened from: the focused element, or on iOS
  // (where a tapped button doesn't take focus) the last thing tapped.
  document.addEventListener('pointerdown', (e) => {
    lastTap = e.target.closest && e.target.closest('button, a, [role="button"], [tabindex], input, label, summary');
  }, true);

  const floating = (el) => {
    if (el.hasAttribute('data-sheet')) return true;
    if (el.hasAttribute('popover') || el.classList.contains('spool-popover')) return true;
    const pos = getComputedStyle(el).position;
    return pos === 'fixed' || pos === 'absolute';
  };

  const shown = (el) => {
    if (!el.isConnected) return false;
    if (el.tagName === 'DIALOG') return el.open;
    // One rule for every panel, whether or not present() put it in the top
    // layer (so nothing present() changes can flip it, which would loop):
    // its open class if it has one, and actually drawn. A panel whose owner
    // hid it (x-show's display: none) is closed even while in the top layer.
    if (el.classList.contains('spool-popover') && !el.classList.contains('spool-popover-open')) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };

  // The part of a dialog that becomes the sheet: its box, not the full-screen <dialog>.
  const boxOf = (dlg) => dlg.querySelector(':scope > .modal-box, :scope > .confirm-box, :scope > div:not(.modal-backdrop)') || dlg;

  // ------------------------------------------------------------- history
  // Each open sheet owns one history entry, so the back button closes it.
  // htmx handles popstate through window.onpopstate and would restore the
  // page for an entry it made; pops that only close a sheet never reach it.
  const wrapPopstate = () => {
    const orig = window.onpopstate;
    if (orig && orig.__spoolSheets) return;
    const wrapped = function (e) {
      if (ignorePops > 0) { ignorePops--; return; }
      const s = top();
      if (s && s.entries > 0) {
        closeSheet(s, 'pop');
        return;
      }
      if (e.state && e.state.spoolSheet) { ignorePops++; history.back(); return; } // a stale sheet entry: step over it
      if (orig) return orig.call(this, e);
    };
    wrapped.__spoolSheets = true;
    window.onpopstate = wrapped;
  };
  document.addEventListener('DOMContentLoaded', () => setTimeout(wrapPopstate, 0));
  document.addEventListener('htmx:load', () => setTimeout(wrapPopstate, 0));

  // The page behind a sheet can't scroll, but what it shows can change while
  // the sheet is open (a row marked watched grows or shrinks). The browser
  // would then "restore" the old scroll position when the sheet's entry is
  // taken back and jump the page, so sheet entries restore nothing; the
  // browser's own setting comes back once they are gone.
  let savedRestoration = null;
  const manualScroll = () => {
    if (savedRestoration !== null || !('scrollRestoration' in history)) return;
    savedRestoration = history.scrollRestoration;
    history.scrollRestoration = 'manual';
  };
  window.addEventListener('popstate', () => {
    if (savedRestoration === null || pendingBack || (history.state && history.state.spoolSheet)) return;
    if (stack.some((x) => x.entries > 0)) return;
    history.scrollRestoration = savedRestoration;
    savedRestoration = null;
  });

  const pushEntry = () => {
    if (pendingBack) { clearTimeout(pendingBack.t); const n = pendingBack.n; pendingBack = null; return n; } // hand the entries over
    manualScroll();
    try { history.pushState({ ...(history.state || {}), spoolSheet: Date.now() }, ''); return 1; } catch (e) { return 0; }
  };
  const dropEntries = (n) => {
    if (n <= 0) return;
    // A moment later, so a sheet opening right after this one closed (a menu
    // handing over to the popup it opens) takes the entries over instead.
    if (pendingBack) { clearTimeout(pendingBack.t); n += pendingBack.n; }
    pendingBack = { n, t: setTimeout(() => {
      const k = pendingBack ? pendingBack.n : 0;
      pendingBack = null;
      if (k && history.state && history.state.spoolSheet) { ignorePops++; history.go(-k); }
    }, 30) };
  };

  // ------------------------------------------------------------- open
  function present(el) {
    const dialog = el.tagName === 'DIALOG';
    const box = dialog ? boxOf(el) : el;
    const active = document.activeElement;
    const opener = active && active !== document.body && !el.contains(active) ? active : lastTap;
    const screen = el.dataset.sheet === 'screen';
    const s = { el, box, opener, kind: dialog ? 'dialog' : screen ? 'screen' : 'panel', entries: 0, added: {}, handle: null };
    stack.push(s);
    if (screen) {
      s.entries = pushEntry();
      el.dispatchEvent(new CustomEvent('spool:sheet-open', { bubbles: true }));
      return;
    }

    el.classList.add('is-sheet');
    if (box !== el) box.classList.add('is-sheet-box');
    if (!dialog) {
      if (!el.hasAttribute('role')) { el.setAttribute('role', 'dialog'); s.added.role = true; }
      if (el.getAttribute('role') === 'dialog' && !el.hasAttribute('aria-modal')) { el.setAttribute('aria-modal', 'true'); s.added.modal = true; }
      if (!el.hasAttribute('aria-label') && !el.hasAttribute('aria-labelledby')) {
        const h = el.querySelector('h1, h2, h3, .font-semibold, .menu-title');
        const name = (h && h.textContent.trim()) || (opener && (opener.getAttribute('aria-label') || opener.textContent.trim())) || 'Menu';
        el.setAttribute('aria-label', name.replace(/\s+/g, ' ').slice(0, 80));
        s.added.label = true;
      }
      if (!el.hasAttribute('tabindex')) { el.setAttribute('tabindex', '-1'); s.added.tabindex = true; }
      // The top layer: above the bottom bar and every stacking context.
      if (typeof el.showPopover === 'function') {
        if (!el.hasAttribute('popover')) { el.setAttribute('popover', 'manual'); s.added.popover = true; }
        try { if (!el.matches(':popover-open')) el.showPopover(); } catch (e) { /* shown already */ }
      }
    }
    const handle = document.createElement('div');
    handle.className = 'sheet-handle';
    handle.setAttribute('aria-hidden', 'true');
    box.insertBefore(handle, box.firstChild);
    s.handle = handle;

    document.documentElement.classList.add('sheet-lock');
    s.entries = pushEntry();
    sizeForKeyboard();

    // Focus: ui-controls' dropdowns and pickers place it themselves (the
    // chosen row, the search box, the time field); everything else gets the
    // sheet itself, so the next Tab reaches its first control and no text
    // field raises the keyboard on its own.
    if (!dialog && !el.matches('.dd-pop, .dp-pop') && !el.contains(document.activeElement)) {
      el.focus({ preventScroll: true });
    }
    el.dispatchEvent(new CustomEvent('spool:sheet-open', { bubbles: true }));
  }

  // ------------------------------------------------------------- close
  // Ask the menu to close itself; the watcher below then tidies up.
  function requestClose(s) {
    const el = s.el;
    if (s.kind === 'dialog') { el.close(); return; }
    if (typeof el._uiClose === 'function') { el._uiClose(); }
    else if (el.dataset.sheetClose && window.Alpine) { window.Alpine.evaluate(el, el.dataset.sheetClose); }
    else {
      const host = el.closest('[x-data]');
      const data = host && window.Alpine ? window.Alpine.$data(host) : null;
      // The flag the panel's own x-show reads ("open", "more"...).
      const xs = (el.getAttribute('x-show') || '').trim();
      if (/^[A-Za-z_$][\w$]*$/.test(xs) && window.Alpine) window.Alpine.evaluate(el, `${xs} = false`);
      else if (data && data.open === true) data.open = false;
      else if (el.classList.contains('spool-popover-open')) el.classList.remove('spool-popover-open');
      else { try { el.hidePopover(); } catch (e) { el.style.display = 'none'; } }
    }
    // A menu that didn't react: close it here.
    if (s.kind === 'screen') return;
    setTimeout(() => { if (stack.includes(s) && shown(el)) { try { el.hidePopover(); } catch (e) { /* */ } finish(s, 'force'); } }, 400);
  }

  // Called when the panel is no longer shown (or must go): undo what present() did.
  function finish(s, how) {
    const i = stack.indexOf(s);
    if (i < 0) return;
    // Sheets opened from this one go first.
    for (let j = stack.length - 1; j > i; j--) if (s.el.contains(stack[j].el)) finish(stack[j], how === 'pop' ? 'nested' : how);
    const k = stack.indexOf(s);
    stack.splice(k, 1);
    const el = s.el;
    el.classList.remove('is-sheet', 'sheet-dragging');
    s.box.classList.remove('is-sheet-box');
    s.box.style.transform = '';
    if (s.handle) s.handle.remove();
    if (s.added.role) el.removeAttribute('role');
    if (s.added.modal) el.removeAttribute('aria-modal');
    if (s.added.label) el.removeAttribute('aria-label');
    if (s.added.tabindex) el.removeAttribute('tabindex');
    if (s.added.popover) {
      try { if (el.matches(':popover-open')) el.hidePopover(); } catch (e) { /* */ }
      el.removeAttribute('popover');
    }
    // History: a sheet below another hands its entry to the one above it.
    if (k < stack.length) stack[k].entries += s.entries;
    else if (how === 'pop') dropEntries(s.entries - 1);
    else if (how !== 'nested' && how !== 'navigate') dropEntries(s.entries);
    if (!stack.some((x) => x.kind !== 'screen')) document.documentElement.classList.remove('sheet-lock');
    // Focus back to the button, unless something else (a popup it opened) took it.
    const f = document.activeElement;
    if (s.opener && s.opener.isConnected && (!f || f === document.body || el.contains(f) || !f.isConnected)) {
      try { s.opener.focus({ preventScroll: true }); } catch (e) { /* */ }
    }
    el.dispatchEvent(new CustomEvent('spool:sheet-close', { bubbles: true }));
  }

  function closeSheet(s, how) {
    if (how === 'pop') {
      // The browser already went back one entry for this sheet.
      s.entries = Math.max(0, s.entries);
      requestClose(s);
      finish(s, 'pop');
      return;
    }
    requestClose(s);
  }

  // ------------------------------------------------------------- watcher
  // Only a panel going from hidden to shown is a menu opening: something
  // that is always on screen and only changes class is left alone.
  const known = new WeakMap();
  const remember = (root, added) => {
    if (!PHONE.matches || !root || root.nodeType !== 1) return;
    const all = root.matches(`${PANELS}, ${DIALOGS}`) ? [root] : [];
    root.querySelectorAll(`${PANELS}, ${DIALOGS}`).forEach((n) => all.push(n));
    all.forEach((n) => {
      if (known.has(n)) return;
      // A menu made and opened in one go (phone-rows' row menus): it was
      // opened, not always there, so it is a menu opening.
      let opened = false;
      try { opened = !!added && n.matches(':popover-open') && !n.classList.contains('spool-popover'); } catch (e) { /* */ }
      if (opened) { known.set(n, false); check(n); } else known.set(n, shown(n));
    });
  };
  document.addEventListener('DOMContentLoaded', () => remember(document.body));
  PHONE.addEventListener('change', () => remember(document.body));
  const check = (el) => {
    const s = stack.find((x) => x.el === el);
    const now = shown(el);
    const before = known.get(el);
    known.set(el, now);
    if (s) { if (!now) finish(s, 'owner'); return; }
    if (!PHONE.matches || !now || before !== false) return;
    // Never a loop: a panel that keeps flipping open and closed is left alone.
    const f = el._sheetFlips && el._sheetFlips.t > Date.now() - 1000 ? el._sheetFlips : { t: Date.now(), n: 0 };
    el._sheetFlips = f;
    if (++f.n > 6) return;
    if (el.tagName === 'DIALOG' ? isDialog(el) : (isPanel(el) && floating(el))) present(el);
  };
  const observer = new MutationObserver((muts) => {
    if (!PHONE.matches && !stack.length) return;
    const seen = new Set();
    for (const m of muts) {
      const t = m.target;
      if (m.type === 'childList') { m.addedNodes.forEach((n) => remember(n, true)); continue; }
      if (m.type === 'attributes' && t.nodeType === 1 && (isPanel(t) || isDialog(t))) seen.add(t);
    }
    stack.forEach((s) => { if (!s.el.isConnected) seen.add(s.el); });
    seen.forEach(check);
  });
  observer.observe(document.documentElement, { subtree: true, childList: true, attributes: true, attributeFilter: ['class', 'style', 'open', 'hidden'] });
  // Popovers change state without an attribute changing.
  document.addEventListener('toggle', (e) => {
    if (!isPanel(e.target)) return;
    if (e.newState === 'open' && !known.has(e.target)) known.set(e.target, false);
    check(e.target);
  }, true);
  // A dialog closed by its own form/Escape.
  document.addEventListener('close', (e) => { if (isDialog(e.target)) check(e.target); }, true);

  // Turning the phone (or resizing a window) across the line: no sheets above it.
  PHONE.addEventListener('change', () => { if (!PHONE.matches) stack.slice().reverse().forEach((s) => { requestClose(s); finish(s, 'force'); }); });

  // ------------------------------------------------------------- input
  // Escape: the top sheet only, before any page-wide Escape handler.
  document.addEventListener('keydown', (e) => {
    const s = top();
    if (!s) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopImmediatePropagation();
      closeSheet(s);
      return;
    }
    if (e.key === 'Tab' && s.kind === 'panel') {
      const items = [...s.el.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')]
        .filter((n) => n.getClientRects().length && !n.closest('[aria-hidden="true"], .ui-native'));
      if (!items.length) { e.preventDefault(); return; }
      const first = items[0];
      const last = items[items.length - 1];
      if (e.shiftKey && (document.activeElement === first || document.activeElement === s.el)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  }, true);

  // A sheet whose owner already closed it (its x-show flag is false) and
  // that is only fading out: it no longer catches taps.
  const closing = (s) => {
    const xs = (s.el.getAttribute('x-show') || '').trim();
    if (!window.Alpine || !/^[A-Za-z_$][\w$]*$/.test(xs)) return false;
    try { return !window.Alpine.evaluate(s.el, xs); } catch (err) { return false; }
  };
  // A tap outside the top sheet closes it, and nothing behind it reacts.
  document.addEventListener('pointerdown', (e) => {
    const s = stack.slice().reverse().find((x) => !closing(x));
    if (!s || s.kind !== 'panel') return;
    if (s.el.contains(e.target)) return;
    e.preventDefault();
    e.stopPropagation();
    swallowClick = true;
    closeSheet(s);
  }, true);
  document.addEventListener('click', (e) => {
    if (swallowClick) { swallowClick = false; e.preventDefault(); e.stopPropagation(); }
  }, true);
  document.addEventListener('pointerup', () => { setTimeout(() => { swallowClick = false; }, 350); }, true);

  // The page behind doesn't scroll.
  document.addEventListener('touchmove', (e) => {
    if (stack.some((s) => s.kind !== 'screen') && !inSheet(e.target)) e.preventDefault();
  }, { capture: true, passive: false });

  // A link inside a sheet: close the sheets first (their history entries
  // too), then follow it, so back from the next page comes back here.
  document.addEventListener('click', (e) => {
    if (!stack.length || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.target.closest && e.target.closest('a[href]');
    if (!a || !inSheet(a) || a === passThrough) return;
    if (a.target && a.target !== '_self') return;
    if (a.hasAttribute('download')) return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin) return;
    if (url.pathname === location.pathname && url.search === location.search && url.hash) return; // same-page anchor
    e.preventDefault();
    e.stopImmediatePropagation();
    leaveSheets(() => { passThrough = a; a.click(); passThrough = null; });
  }, true);

  // Close every sheet and take their history entries back, then run then():
  // what a link or a choice that navigates needs, so the next page's entry
  // comes after this page's and back returns here.
  function leaveSheets(then) {
    let n = stack.reduce((sum, s) => sum + s.entries, 0);
    stack.slice().reverse().forEach((s) => { s.entries = 0; requestClose(s); finish(s, 'navigate'); });
    if (pendingBack) { clearTimeout(pendingBack.t); n += pendingBack.n; pendingBack = null; }
    if (n > 0 && history.state && history.state.spoolSheet) {
      ignorePops++;
      let done = false;
      const once = () => { if (done) return; done = true; window.removeEventListener('popstate', once); setTimeout(then, 0); };
      window.addEventListener('popstate', once);
      setTimeout(once, 400);
      history.go(-n);
    } else {
      setTimeout(then, 0);
    }
  }

  // The same for a search form (GET) sent from a sheet or the search screen.
  let passForm = null;
  document.addEventListener('submit', (e) => {
    const f = e.target;
    if (!stack.length || f === passForm || !inSheet(f)) return;
    if ((f.getAttribute('method') || 'get').toLowerCase() !== 'get' || f.hasAttribute('hx-get') || f.hasAttribute('hx-post')) return;
    const n = stack.reduce((sum, s) => sum + s.entries, 0);
    if (!n || !(history.state && history.state.spoolSheet)) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    const submitter = e.submitter || null;
    leaveSheets(() => { passForm = f; f.requestSubmit(submitter); passForm = null; });
  }, true);

  // htmx keeps a copy of the page for the back button: never one with a sheet open.
  document.addEventListener('htmx:beforeHistorySave', () => {
    stack.slice().reverse().forEach((s) => { s.entries = 0; requestClose(s); finish(s, 'navigate'); });
  });

  // Swipe down to close.
  let drag = null;
  document.addEventListener('touchstart', (e) => {
    const s = top();
    if (!s || s.kind === 'screen' || e.touches.length !== 1 || !s.box.contains(e.target)) return;
    // Only from the handle, or where nothing between the finger and the
    // sheet is scrolled down (then the swipe is the list scrolling back up).
    let scrolled = false;
    for (let n = e.target; n && n !== s.box.parentNode; n = n.parentElement) if (n.scrollTop > 0) { scrolled = true; break; }
    const onHandle = e.target === s.handle;
    drag = { s, y0: e.touches[0].clientY, t0: Date.now(), dy: 0, live: false, allowed: onHandle || !scrolled };
  }, { capture: true, passive: true });
  document.addEventListener('touchmove', (e) => {
    if (!drag || !drag.allowed) return;
    const dy = e.touches[0].clientY - drag.y0;
    if (!drag.live) {
      if (dy > 8) { drag.live = true; drag.s.el.classList.add('sheet-dragging'); }
      else if (dy < -4) { drag.allowed = false; return; }
      else return;
    }
    drag.dy = Math.max(0, dy);
    drag.s.box.style.transform = `translateY(${drag.dy}px)`;
    e.preventDefault();
  }, { capture: true, passive: false });
  const endDrag = () => {
    if (!drag) return;
    const { s, dy, t0, live } = drag;
    drag = null;
    if (!live) return;
    s.el.classList.remove('sheet-dragging');
    const fast = dy / Math.max(1, Date.now() - t0) > 0.6;
    if (dy > 90 || (fast && dy > 30)) { closeSheet(s); return; }
    s.box.classList.add('spool-snap-back');
    s.box.style.transform = '';
    setTimeout(() => s.box.classList.remove('spool-snap-back'), 240);
  };
  document.addEventListener('touchend', endDrag, true);
  document.addEventListener('touchcancel', endDrag, true);

  // ------------------------------------------------------------- keyboard
  // With the on-screen keyboard open the sheet sits on top of it and keeps
  // the focused field in view (iOS doesn't resize the page for it).
  function sizeForKeyboard() {
    const vv = window.visualViewport;
    const root = document.documentElement;
    if (!vv) return;
    const kb = Math.max(0, window.innerHeight - vv.height - vv.offsetTop);
    root.style.setProperty('--sheet-kb', kb > 40 ? `${Math.round(kb)}px` : '0px');
    root.style.setProperty('--sheet-vh', `${Math.round(vv.height)}px`);
  }
  if (window.visualViewport) {
    const onVV = () => {
      if (!stack.length) return;
      sizeForKeyboard();
      const f = document.activeElement;
      if (f && inSheet(f) && /^(INPUT|TEXTAREA|SELECT)$/.test(f.tagName)) f.scrollIntoView({ block: 'nearest' });
    };
    window.visualViewport.addEventListener('resize', onVV);
    window.visualViewport.addEventListener('scroll', onVV);
  }
  document.addEventListener('focusin', (e) => {
    if (stack.length && inSheet(e.target) && /^(INPUT|TEXTAREA)$/.test(e.target.tagName)) setTimeout(() => e.target.scrollIntoView({ block: 'nearest' }), 300);
  });

  window.spoolSheets = {
    phone: () => PHONE.matches,
    open: () => stack.map((s) => s.el),
    close: () => { const s = top(); if (s) closeSheet(s); },
    leave: (then) => leaveSheets(then),
  };
})();
