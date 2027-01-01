/* 0.212.0: History's episode groups (mockup 53).

   The "4 episodes" button on a group tile opens one panel inside the day, over the full width, right
   below the row of posters that holds the tile (tracker/templates/tracker/partials/history_group_*.html).

   - One panel on the page. Opening another closes the first; the button you clicked stays where it is
     on the screen. The panel follows its row when the window is resized.
   - Its content is loaded when it opens (views.history_group_panel), from cached names and pictures; a
     second request fills in what the cache didn't have. A panel that was loaded is shown again without
     loading, unless something changed since (the spool_rev cookie, tracker/live.py).
   - Remove one: gone at once, toast with Undo (the play undo from 0.211.0); Remove all: asked first.
     When the server has answered, the day is fetched again (tile, dashes, day total, rail); the heatmap
     refreshes itself (static/js/live.js). A failed save puts everything back, with "Couldn't save that".
   - Escape closes the panel and puts the focus back on its button. In select mode the button does nothing.
   - 0.212.1: a single tile's "Remove from history" works like a group's: no question, Undo in the toast. */
(() => {
  const PANEL_ID = 'hist-group-panel';
  const STEP = 40;
  const csrf = () => document.cookie.match(/csrftoken=([^;]+)/)?.[1] || '';
  const rev = () => (document.cookie.match(/(?:^|;\s*)spool_rev=(\d+)/) || [])[1] || '';
  const newKey = () => (window.crypto?.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`);
  const days = () => document.querySelector('.hist-days');
  const idsOf = (tile) => (tile?.dataset.groupIds || '').split(',').filter(Boolean);
  const btnOf = (tile) => tile?.querySelector('[data-group-toggle]');
  const dayId = (el) => el?.closest('.hist-day')?.getAttribute('aria-labelledby') || '';

  let panel = null; // the open panel
  let owner = null; // its tile
  let cache = []; // loaded panels: { node, rev }
  let writes = 0; // removes and undos still on their way
  let generation = 0;
  const dirty = new Set(); // days to fetch again
  let reopen = null; // a panel closed by a remove, opened again by its Undo
  let swapping = false; // refresh() is swapping the days itself

  function post(url, data, headers = {}) {
    const body = new FormData();
    Object.entries(data).forEach(([k, v]) => body.append(k, v));
    return fetch(url, { method: 'POST', body, credentials: 'same-origin', headers: { 'X-CSRFToken': csrf(), ...headers } })
      .then((r) => {
        // A signed-out session answers with the sign-in page (redirected): that is no save.
        if (!r.ok || r.redirected) throw new Error(String(r.status));
        return r;
      });
  }

  // ------------------------------------------------------------------ placement
  const cardsOf = (grid) => [...grid.children].filter((c) => c !== panel && c.classList.contains('hist-card') && !c.hidden);
  const columns = (grid) => getComputedStyle(grid).gridTemplateColumns.split(' ').filter(Boolean).length || 1;
  function place() {
    if (!panel || !owner || !owner.isConnected) return;
    const grid = owner.parentElement;
    const cards = cardsOf(grid);
    const i = cards.indexOf(owner);
    if (i < 0) return;
    const cols = columns(grid);
    const last = cards[Math.min(cards.length - 1, Math.floor(i / cols) * cols + cols - 1)];
    if (panel.parentElement === grid && last.nextElementSibling === panel) return;
    const focused = panel.contains(document.activeElement) ? document.activeElement : null;
    last.after(panel);
    focused?.focus({ preventScroll: true });
  }
  const resized = new ResizeObserver(() => place());

  // ------------------------------------------------------------------ open / close
  function open(tile, { keepButton = true } = {}) {
    const btn = btnOf(tile);
    if (!btn) return;
    const before = btn.getBoundingClientRect().top;
    if (panel) close({ focus: false });
    const ids = tile.dataset.groupIds;
    let entry = cache.find((c) => c.node.dataset.ids === ids);
    if (entry && entry.rev !== rev()) {
      cache = cache.filter((c) => c !== entry);
      entry = null;
    }
    panel = entry ? entry.node : build(ids);
    owner = tile;
    btn.setAttribute('aria-expanded', 'true');
    panel.classList.add('is-entering');
    place();
    if (keepButton) {
      const after = btn.getBoundingClientRect().top;
      if (Math.abs(after - before) > 0.5) window.scrollBy({ top: after - before, behavior: 'instant' });
    }
    requestAnimationFrame(() => requestAnimationFrame(() => panel?.classList.remove('is-entering')));
    resized.disconnect();
    resized.observe(tile.parentElement);
    if (!entry) load(panel);
  }

  function close({ focus = true } = {}) {
    if (!panel) return;
    const btn = btnOf(owner);
    btn?.setAttribute('aria-expanded', 'false');
    const hadFocus = panel.contains(document.activeElement);
    panel.remove();
    resized.disconnect();
    panel = null;
    owner = null;
    if (btn && (focus || hadFocus)) btn.focus({ preventScroll: true });
  }

  function build(ids) {
    const el = document.createElement('section');
    el.id = PANEL_ID;
    el.className = 'hist-group-panel';
    el.setAttribute('aria-labelledby', `${PANEL_ID}-title`);
    el.dataset.ids = ids;
    el.dataset.allIds = ids;
    el.innerHTML = '<div class="hgp-loading" role="status"><span class="sr-only">Loading episodes</span></div>';
    return el;
  }

  async function load(node) {
    const url = days()?.dataset.groupPanelUrl;
    if (!url) return;
    try {
      const html = await (await post(url, { ids: node.dataset.ids })).text();
      node.innerHTML = html;
      cache.push({ node, rev: rev() });
      const list = node.querySelector('[data-rows][data-fill]');
      if (list) {
        delete list.dataset.fill;
        fill(node, [...list.querySelectorAll('[data-event-id]')].map((li) => li.dataset.eventId));
      }
    } catch (err) {
      node.innerHTML = '<p class="hgp-error">Couldn’t load these episodes. <button type="button" class="hgp-retry" data-panel-retry>Try again</button></p>';
    }
  }

  // Names and pictures TMDB's cache didn't have yet: asked for once, after the list is showing.
  async function fill(node, ids) {
    const list = node.querySelector('[data-rows]');
    if (!list || !ids.length) return;
    try {
      const html = await (await post(days().dataset.groupPanelUrl, { ids: ids.join(','), fill: '1' })).text();
      const tpl = document.createElement('template');
      tpl.innerHTML = html;
      tpl.content.querySelectorAll('[data-event-id]').forEach((fresh) => {
        const old = list.querySelector(`[data-event-id="${fresh.dataset.eventId}"]`);
        if (!old) return;
        const art = old.querySelector('.hgp-art');
        const name = old.querySelector('.hgp-name');
        art?.replaceWith(fresh.querySelector('.hgp-art'));
        if (name) name.textContent = fresh.querySelector('.hgp-name')?.textContent || name.textContent;
        const x = old.querySelector('[data-remove]');
        const freshX = fresh.querySelector('[data-remove]');
        if (x && freshX) x.setAttribute('aria-label', freshX.getAttribute('aria-label'));
      });
    } catch (err) { /* the cached rows stay */ }
  }

  async function more(btn) {
    const node = panel;
    const list = node.querySelector('[data-rows]');
    const loaded = new Set([...list.querySelectorAll('[data-event-id]')].map((li) => li.dataset.eventId));
    const next = node.dataset.ids.split(',').filter((i) => !loaded.has(i)).slice(0, STEP);
    if (!next.length) { btn.remove(); return; }
    btn.disabled = true;
    try {
      const r = await post(days().dataset.groupPanelUrl, { ids: next.join(','), part: 'rows' });
      const html = await r.text();
      const tpl = document.createElement('template');
      tpl.innerHTML = html;
      const first = tpl.content.querySelector('.hgp-name');
      list.append(tpl.content);
      if (r.headers.get('X-Spool-Missing') === '1') fill(node, next);
      first?.focus();
      updateMore(node);
    } catch (err) {
      window.spoolActions?.failed(() => more(btn));
    } finally {
      btn.disabled = false;
    }
  }
  function updateMore(node) {
    const btn = node.querySelector('[data-more]');
    if (!btn) return;
    const loaded = new Set([...node.querySelectorAll('[data-event-id]')].map((li) => li.dataset.eventId));
    const rest = node.dataset.ids.split(',').filter((i) => !loaded.has(i)).length;
    if (rest <= 0) btn.remove();
    else btn.textContent = `Show ${Math.min(rest, STEP)} more`;
  }

  // ------------------------------------------------------------------ removing
  // The panel head after a change: "Remove all N" and "13:44 to 15:55".
  function updateHead(node) {
    const ids = node.dataset.ids.split(',').filter(Boolean);
    const all = node.querySelector('[data-remove-all]');
    if (all) {
      all.dataset.count = String(ids.length);
      all.dataset.undo = ids.length <= 100 ? '1' : '0';
      const label = all.querySelector('span');
      if (label) label.textContent = `Remove all ${ids.length}`;
    }
    const rows = [...node.querySelectorAll('[data-event-id]')].filter((li) => !li.hidden);
    const span = node.querySelector('.hgp-span');
    if (span && rows.length) {
      const loadedAll = rows.length >= ids.length;
      const first = rows[0].querySelector('.hgp-when')?.textContent.trim();
      const parts = span.textContent.split(' to ');
      const last = loadedAll ? rows[rows.length - 1].querySelector('.hgp-when')?.textContent.trim() : (parts[1] || parts[0]);
      span.textContent = first === last ? first : `${first} to ${last}`;
    }
  }

  // The tile, at once: its dashes, the count and the ids it posts, worked out from the plays it was
  // drawn with and the ones removed since (several removes can be on their way at once, and fail apart).
  function tileState(tile) {
    if (!tile._groups) tile._groups = { all: idsOf(tile), removed: new Set() };
    return tile._groups;
  }
  function drawTile(tile) {
    const s = tileState(tile);
    const left = s.all.filter((i) => !s.removed.has(i));
    const dashes = tile.querySelectorAll('.hist-strip span');
    s.all.forEach((id, i) => { if (dashes[i]) dashes[i].hidden = s.removed.has(id); });
    tile.dataset.groupIds = left.join(',');
    const cb = tile.querySelector('[name=event_ids]');
    if (cb) cb.value = left.join(',');
    const label = btnOf(tile)?.querySelector('span');
    if (label) label.textContent = label.textContent.replace(/^\d+/, String(left.length));
  }
  const tileOf = (id) => [...document.querySelectorAll('[data-group-ids]')].find((t) => idsOf(t).includes(id));

  function toast(data, onRestored) {
    if (!data?.undo?.token) return;
    document.dispatchEvent(new CustomEvent('spool:undo-toast', {
      detail: { message: data.message, url: data.undo.url, token: data.undo.token, onRestored },
    }));
  }

  // One play, by its id: from the open panel, or again from "Try again" whether or not a panel is open.
  function removeOne(id, key = newKey()) {
    const tile = tileOf(id);
    if (!tile) return;
    const open_ = owner === tile ? panel : null;
    const node = open_ || cache.find((c) => c.node.dataset.ids.split(',').includes(id))?.node || null;
    const li = node?.querySelector(`[data-event-id="${id}"]`) || null;
    const visible = () => (node ? [...node.querySelectorAll('[data-event-id]')].filter((x) => !x.hidden) : []);
    const at = li ? visible().indexOf(li) : -1;
    if (li) li.hidden = true;
    tileState(tile).removed.add(id);
    drawTile(tile);
    if (node) node.dataset.ids = tile.dataset.groupIds;
    const single = idsOf(tile).length < 2;
    const day = dayId(tile);
    if (single && open_) {
      reopen = null;
      close({ focus: true });
    } else if (node) {
      const rest = visible();
      if (open_) (rest[Math.min(at, rest.length - 1)]?.querySelector('[data-remove]') || node.querySelector('[data-panel-close]'))?.focus();
      updateHead(node);
      updateMore(node);
    }
    writes += 1;
    post(days().dataset.groupRemoveUrl, { ids: id }, { 'X-Spool-Key': key })
      .then((r) => r.json().catch(() => ({})))
      .then((data) => {
        const entry = cache.find((c) => c.node === node);
        if (entry) entry.rev = rev();
        dirty.add(day);
        window.spoolLive?.changed({ title: null, kinds: ['watch'] });
        if (node && li) toast(data, () => restored(node, li, id, single && !!open_, day));
        else toast(data, () => { dirty.add(day); writes += 1; done(); });
      })
      .catch(() => {
        tileState(tile).removed.delete(id);
        drawTile(tile);
        if (li) li.hidden = false;
        if (node) {
          node.dataset.ids = tile.dataset.groupIds;
          updateHead(node);
          updateMore(node);
        }
        if (single && open_ && tile.isConnected && !panel) open(tile, { keepButton: false });
        window.spoolActions?.failed(() => removeOne(id, key));
      })
      .finally(done);
  }

  // Undo: the play is back. Its row comes back at its old place; the day is fetched again.
  function restored(node, li, id, single, day) {
    li.hidden = false;
    const back = new Set([...node.dataset.ids.split(','), id]);
    node.dataset.ids = node.dataset.allIds.split(',').filter((i) => back.has(i)).join(',');
    const entry = cache.find((c) => c.node === node);
    if (entry) entry.rev = rev();
    updateHead(node);
    updateMore(node);
    if (single) reopen = node;
    dirty.add(day);
    writes += 1;
    done();
  }

  async function removeAll(btn) {
    const tile = owner;
    const n = idsOf(tile).length;
    const name = panel.querySelector('.hgp-title')?.textContent.trim() || '';
    const undo = btn.dataset.undo === '1';
    const question = `Remove all ${n} plays of "${name}" from your watch history?${undo ? '' : " This can't be undone."}`;
    if (!(await window.confirmModal(question, { label: 'Remove from history', danger: true }))) return;
    sendAll(tile, idsOf(tile), newKey());
  }

  function sendAll(tile, ids, key) {
    const day = tile.closest('.hist-day');
    const id = dayId(tile);
    if (owner === tile) close({ focus: false });
    // The focus goes to the nearest tile left in the day (next, else previous), without scrolling.
    const cards = cardsOf(tile.parentElement);
    const at = cards.indexOf(tile);
    const near = cards[at + 1] || cards[at - 1];
    tile.hidden = true;
    place(); // another tile's open panel: still right below its row
    const empty = !cardsOf(tile.parentElement).length;
    if (empty && day) day.hidden = true;
    (near?.querySelector('.hist-card-title') || document.querySelector('#history-content a, #history-content button'))?.focus({ preventScroll: true });
    writes += 1;
    post(days().dataset.groupRemoveUrl, { ids: ids.join(',') }, { 'X-Spool-Key': key })
      .then((r) => r.json().catch(() => ({})))
      .then((data) => {
        dirty.add(id);
        window.spoolLive?.changed({ title: null, kinds: ['watch'] });
        toast(data, () => { dirty.add(id); writes += 1; done(); });
      })
      .catch(() => {
        tile.hidden = false;
        if (day) day.hidden = false;
        place();
        window.spoolActions?.failed(() => { if (tile.isConnected) sendAll(tile, ids, key); });
      })
      .finally(done);
  }

  // ------------------------------------------------------------------ the day, fetched again
  function done() {
    writes = Math.max(0, writes - 1);
    if (!writes) refresh();
  }

  async function refresh() {
    if (!dirty.size) return;
    const mine = ++generation;
    let doc;
    try {
      const r = await fetch(location.pathname + location.search, { headers: { 'HX-Request': 'true' }, credentials: 'same-origin', cache: 'no-store' });
      if (!r.ok || r.redirected) throw new Error(String(r.status));
      doc = new DOMParser().parseFromString(await r.text(), 'text/html');
    } catch (err) {
      return; // the next change, or a reload, catches up
    }
    if (mine !== generation || writes) return;
    const content = document.getElementById('history-content');
    if (!content) return;
    const keep = panel;
    const keepIds = new Set((keep?.dataset.ids || '').split(',').filter(Boolean));
    const focused = keep?.contains(document.activeElement) ? document.activeElement : null;
    // A single tile's title with the focus (where a remove left it) keeps it across the swap.
    const titleOf = content.contains(document.activeElement) && document.activeElement.matches('.hist-card-title')
      ? document.activeElement.closest('.hist-card')?.id : null;
    // 0.219.4: where that tile sits on screen, so a swap of its day can't move the page under it
    // (Chrome's scroll anchoring could, at the bottom of the page).
    const titleTop = titleOf ? document.getElementById(titleOf)?.getBoundingClientRect().top : null;
    let wholePage = false;
    if (keep) { keep.remove(); resized.disconnect(); }
    panel = null;
    owner = null;
    swapping = true;
    const list = (root) => [...root.querySelectorAll('section.hist-day')].map((s) => s.getAttribute('aria-labelledby')).join('|');
    if (dirty.has('') || list(doc) !== list(content) || [...content.querySelectorAll('section.hist-day')].some((s) => s.hidden)) {
      // A day went or came back: the whole page of days, so paging by date skips no day.
      wholePage = true;
      htmx.swap(content, doc.body.innerHTML, { swapStyle: 'innerHTML', swapDelay: 0, settleDelay: 0 });
    } else {
      dirty.forEach((id) => {
        const fresh = doc.querySelector(`section.hist-day[aria-labelledby="${id}"]`);
        const now = content.querySelector(`section.hist-day[aria-labelledby="${id}"]`);
        if (fresh && now) htmx.swap(now, fresh.outerHTML, { swapStyle: 'outerHTML', swapDelay: 0, settleDelay: 0 });
      });
    }
    swapping = false;
    dirty.clear();
    if (titleOf) document.getElementById(titleOf)?.querySelector('.hist-card-title')?.focus({ preventScroll: true });
    if (titleTop != null && !wholePage) {
      const moved = (document.getElementById(titleOf)?.getBoundingClientRect().top ?? titleTop) - titleTop;
      if (Math.abs(moved) > 0.5) window.scrollBy({ top: moved, behavior: 'instant' });
    }
    const findTile = (ids) => [...content.querySelectorAll('[data-group-ids]')].find((t) => idsOf(t).some((i) => ids.has(i)));
    if (keep) {
      const tile = findTile(keepIds);
      const ids = tile ? idsOf(tile) : [];
      if (tile && ids.length === keepIds.size && ids.every((i) => keepIds.has(i))) attach(keep, tile, focused);
      else {
        // Its plays changed under it (a single tile between two groups went or came back, so they
        // joined or split): the old rows don't match, so the tile's panel opens fresh.
        cache = cache.filter((c) => c.node !== keep);
        if (tile) {
          open(tile, { keepButton: false });
          if (focused) btnOf(tile)?.focus({ preventScroll: true });
        }
      }
    } else if (reopen) {
      const node = reopen;
      reopen = null;
      const tile = findTile(new Set(node.dataset.ids.split(',')));
      if (tile) {
        node.dataset.ids = tile.dataset.groupIds;
        open(tile, { keepButton: false });
      }
    }
    document.dispatchEvent(new CustomEvent('spool:history-refreshed'));
  }

  function attach(node, tile, focused) {
    panel = node;
    owner = tile;
    node.dataset.ids = tile.dataset.groupIds;
    const entry = cache.find((c) => c.node === node);
    if (entry) entry.rev = rev();
    btnOf(tile)?.setAttribute('aria-expanded', 'true');
    place();
    resized.observe(tile.parentElement);
    updateHead(node);
    updateMore(node);
    if (focused?.isConnected) focused.focus({ preventScroll: true });
  }

  // ------------------------------------------------------------------ events
  document.addEventListener('click', (e) => {
    const toggle = e.target.closest('[data-group-toggle]');
    if (toggle) {
      if (toggle.getAttribute('aria-disabled') === 'true') return; // select mode: the checkbox selects the group
      const tile = toggle.closest('[data-history-tile]');
      if (owner === tile) close(); else open(tile);
      return;
    }
    // A single tile's "..." menu (0.212.1): removed like a group's episode, no question, with Undo.
    const one = e.target.closest('[data-single-remove]');
    if (one) {
      const tile = one.closest('.hist-card');
      if (tile && !tile.hidden && days()?.dataset.groupRemoveUrl) sendAll(tile, [one.dataset.singleRemove], newKey());
      return;
    }
    if (!panel || !panel.contains(e.target)) return;
    if (e.target.closest('[data-panel-close]')) close();
    else if (e.target.closest('[data-remove]')) {
      const li = e.target.closest('[data-event-id]');
      if (!li.hidden) removeOne(li.dataset.eventId);
    }
    else if (e.target.closest('[data-remove-all]')) removeAll(e.target.closest('[data-remove-all]'));
    else if (e.target.closest('[data-more]')) more(e.target.closest('[data-more]'));
    else if (e.target.closest('[data-panel-retry]')) { panel.innerHTML = ''; load(panel); }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || !panel || document.querySelector('dialog[open]')) return;
    const a = document.activeElement;
    if (a && a !== document.body && !panel.contains(a) && !owner?.contains(a)) return;
    e.preventDefault();
    close();
  });
  // Leaving by a boosted link: the page htmx keeps for Back has no open panel, and a page it puts
  // back starts with nothing open or loaded.
  document.addEventListener('htmx:beforeHistorySave', () => { if (panel) close({ focus: false }); });
  document.addEventListener('htmx:historyRestore', () => {
    document.querySelectorAll(`#${PANEL_ID}`).forEach((p) => p.remove());
    document.querySelectorAll('[data-group-toggle][aria-expanded="true"]').forEach((b) => b.setAttribute('aria-expanded', 'false'));
    panel = null;
    owner = null;
    cache = [];
  });
  // A single tile's own remove that empties its day (static/js/live.js takes the day away): fetch
  // the page of days again, so the next date moves up instead of being skipped.
  document.addEventListener('spool:history-day-removed', () => {
    dirty.add('');
    if (!writes) refresh();
  });
  // History content swapped by paging or filters: the panel and what was loaded belong to the old page.
  document.addEventListener('htmx:beforeSwap', (e) => {
    const t = e.detail.target;
    if (!swapping && t && (t.id === 'history-content' || t.id === 'history-page')) {
      if (panel) close({ focus: false });
      cache = [];
    }
  });
})();
