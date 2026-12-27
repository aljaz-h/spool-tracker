/* 0.211.0: blocks that refresh themselves after a change (tracker/live.py).

   A block opts in with data-live="watch rating list notif" (the kinds of change it shows), optionally
   data-live-title="<pk>" (only changes to that title, or changes not tied to one title) and
   data-live-url="<url>" (where its fresh copy comes from; data-live-swap="inner" when that answer is
   the block's content rather than the block). Without a URL it is taken, by id, from a fresh copy of
   the page itself, so it always matches what a refresh would show.

   - A change is the "spool:changed" event, sent by the server in HX-Trigger (or by
     spoolLive.changed() for fetch-based actions).
   - Nothing refreshes while a change request is still on its way: the click never waits for the
     blocks, and five quick clicks give one refresh after the last answer.
   - The newest refresh wins: an older one still loading is cancelled.
   - A block that can't be seen (a closed tab, a menu that isn't open) is marked stale and refreshes
     when it scrolls or opens into view. A block with an open menu or a field being typed in waits.
   - Back: a page that comes back from the browser's memory compares the spool_rev cookie with the
     one it last saw and refreshes its blocks if something changed in between. */
(() => {
  const KINDS = ['watch', 'rating', 'list', 'notif'];
  const rev = () => (document.cookie.match(/(?:^|;\s*)spool_rev=(\d+)/) || [])[1] || '';
  // What this page was drawn with: the server writes it into the page. A copy from the browser's cache
  // (Back) carries an older one than the cookie, and refreshes its blocks once it has loaded.
  let seenRev = document.querySelector('meta[name="spool-rev"]')?.content ?? rev();
  let inflight = 0;
  let pending = null;
  let timer = null;
  let generation = 0;
  let controllers = [];
  let lastSource = null; // the element the last change came from

  const isChange = (e) => {
    const verb = (e.detail?.requestConfig?.verb || e.detail?.verb || '').toLowerCase();
    return verb && verb !== 'get';
  };
  document.addEventListener('htmx:beforeRequest', (e) => {
    if (!isChange(e)) return;
    inflight += 1;
    lastSource = e.detail.elt;
    // On the request itself: htmx's own afterRequest does not reach the page when the control was
    // removed meanwhile and the request failed.
    e.detail.xhr.addEventListener('loadend', () => {
      inflight = Math.max(0, inflight - 1);
      if (!inflight && pending) schedule();
    }, { once: true });
  });

  function note(detail) {
    if (!pending) pending = { kinds: new Set(), titles: new Set(), any: false };
    (detail?.kinds?.length ? detail.kinds : KINDS).forEach((k) => pending.kinds.add(k));
    if (detail?.title == null) pending.any = true;
    else pending.titles.add(String(detail.title));
    schedule();
  }
  const schedule = () => { clearTimeout(timer); timer = setTimeout(run, 30); };

  const matches = (el, p) => {
    const kinds = (el.dataset.live || '').split(/\s+/);
    if (!kinds.some((k) => p.kinds.has(k))) return false;
    const t = el.dataset.liveTitle;
    return !t || p.any || p.titles.has(t);
  };
  // The boxes a block draws: itself, or for a display:contents wrapper (nested ones too) its children's.
  const boxes = (el) => (getComputedStyle(el).display === 'contents' ? [...el.children].flatMap(boxes) : [el]);
  const hidden = (el) => !boxes(el).some((b) => b.getClientRects().length);
  const busy = (el) => {
    const a = document.activeElement;
    if (lastSource && el.contains(lastSource)) {
      // The change came from this block: show its result, unless it came from a popup meant to stay open
      // (the rating popup, data-live-keep) - then the block follows once that closes.
      const keep = lastSource.closest('[data-live-keep]');
      return !!(keep && keep.getClientRects().length);
    }
    return !!el.querySelector('[aria-expanded="true"]')
      || (a && el.contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName));
  };

  function run() {
    if (inflight) return; // the last answer schedules us again
    const p = pending;
    pending = null;
    if (!p) return;
    seenRev = rev();
    const now = [];
    document.querySelectorAll('[data-live]').forEach((el) => {
      if (!matches(el, p)) return;
      if (hidden(el)) stale(el);
      else if (busy(el)) wait(el);
      else now.push(el);
    });
    refresh(now);
  }

  // Seen later: refresh when it comes into view.
  const owners = new WeakMap(); // observed box -> its block
  const watchBoxes = (el, on) => boxes(el).forEach((b) => {
    if (on) { owners.set(b, el); seen.observe(b); } else { owners.delete(b); seen.unobserve(b); }
  });
  const seen = new IntersectionObserver((entries) => entries.forEach((en) => {
    const el = owners.get(en.target) || en.target;
    if (!en.isIntersecting || !el.isConnected || !el.dataset.liveStale) return;
    watchBoxes(el, false);
    delete el.dataset.liveStale;
    refresh([el]);
  }));
  function stale(el) { el.dataset.liveStale = '1'; watchBoxes(el, true); }
  // Busy: look again shortly; the menu or the field will be done.
  function wait(el) {
    el.dataset.liveStale = '1';
    const again = () => {
      if (!el.isConnected || !el.dataset.liveStale) return;
      if (busy(el)) { setTimeout(again, 400); return; }
      delete el.dataset.liveStale;
      if (hidden(el)) stale(el); else refresh([el]);
    };
    setTimeout(again, 400);
  }

  async function get(url, fragment, signal) {
    const headers = fragment ? { 'HX-Request': 'true' } : {};
    const r = await fetch(url, { headers, signal, credentials: 'same-origin', cache: 'no-store' });
    if (!r.ok) throw new Error(String(r.status));
    return new DOMParser().parseFromString(await r.text(), 'text/html');
  }

  async function refresh(els) {
    if (!els.length) return;
    const mine = ++generation;
    controllers.forEach((c) => c.abort());
    controllers = [];
    const byUrl = new Map();
    const fromPage = [];
    els.forEach((el) => {
      const u = el.dataset.liveUrl;
      if (!u) fromPage.push(el);
      else (byUrl.get(u) || byUrl.set(u, []).get(u)).push(el);
    });
    const job = (url, fragment, list) => {
      const c = new AbortController();
      controllers.push(c);
      return get(url, fragment, c.signal).then((doc) => {
        if (mine !== generation) return;
        list.forEach((el) => {
          if (el.dataset.liveSwap === 'inner') swap(el, doc.body.innerHTML, 'innerHTML');
          else {
            const fresh = doc.getElementById(el.id);
            if (fresh) swap(el, fresh.outerHTML, 'outerHTML');
          }
        });
      }).catch(() => { list.forEach((el) => { if (el.isConnected) el.dataset.liveStale = '1'; }); });
    };
    const jobs = [];
    byUrl.forEach((list, url) => jobs.push(job(url, true, list)));
    if (fromPage.length) jobs.push(job(location.pathname + location.search, false, fromPage));
    await Promise.allSettled(jobs);
    document.dispatchEvent(new CustomEvent('spool:live-refreshed'));
  }

  // Swaps one block, keeping the keyboard focus where it was (by id, else by position in the block).
  function swap(el, html, style) {
    if (!el.isConnected) return;
    if (el.dataset.liveSig === html) return; // nothing new: leave it alone (no flicker, menus stay as they are)
    const active = document.activeElement;
    let focus = null;
    if (active && active !== document.body && el.contains(active)) {
      if (active.id) focus = { id: active.id };
      else focus = { index: [...el.querySelectorAll('a,button,input,select,textarea,[tabindex]')].indexOf(active) };
    }
    const id = el.id;
    watchBoxes(el, false);
    htmx.swap(el, html, { swapStyle: style, swapDelay: 0, settleDelay: 0 });
    const now = style === 'outerHTML' ? document.getElementById(id) : el;
    if (!now) return;
    now.dataset.liveSig = html;
    delete now.dataset.liveStale;
    if (focus) {
      const target = focus.id ? document.getElementById(focus.id)
        : now.querySelectorAll('a,button,input,select,textarea,[tabindex]')[focus.index];
      target?.focus({ preventScroll: true });
    }
  }

  document.addEventListener('spool:changed', (e) => note(e.detail));
  // History: a day whose last play was just removed goes too, instead of an empty heading.
  document.addEventListener('htmx:afterSettle', () => {
    let gone = false;
    document.querySelectorAll('.hist-day').forEach((day) => {
      if (!day.querySelector('.hist-card')) { day.remove(); gone = true; }
    });
    // History pages by date: the page fetches its days again (static/js/history-groups.js).
    if (gone) document.dispatchEvent(new CustomEvent('spool:history-day-removed'));
  });
  window.addEventListener('pageshow', () => {
    // A fresh page, a copy from the HTTP cache or one restored from the back/forward cache: if a change
    // happened after it was drawn, its blocks catch up. No jump: blocks swap in place.
    if (rev() !== seenRev) note(null);
  });
  window.spoolLive = { changed: note, refresh: (sel) => refresh([...document.querySelectorAll(sel || '[data-live]')]) };
})();
