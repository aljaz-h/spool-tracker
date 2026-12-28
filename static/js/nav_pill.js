/* 0.213.0: the top bar's pill (partials/topbar.html) with two gliding fills.
 *
 * - The hover fill slides under the item the pointer is on, from item to item; it fades in where the
 *   pointer enters and fades out when it leaves (it stays on an item whose menu is open).
 * - The current page's fill starts sliding to the item you click at once; the new page carries on with
 *   the same slide, on the same clock (sessionStorage carries it, so it also works on a full load).
 * - With Animations off both just jump: no slide, no fade. Without this script the items keep their
 *   own plain fills (the CSS only hides those once the pill has .is-fluid).
 */
(() => {
  const KEY = 'spool.navFrom';
  const moving = () => document.body.dataset.animations === 'on';
  // The slide's time: the CSS token the fills' transition uses.
  // (the built CSS may write it as ".22s" or "220ms").
  const SLIDE_MS = () => {
    const v = getComputedStyle(document.documentElement).getPropertyValue('--motion-sheet').trim();
    const n = parseFloat(v);
    if (!(n > 0)) return 220;
    return /ms$/.test(v) ? n : n * 1000;
  };

  function place(el, item, pill) {
    const p = pill.getBoundingClientRect();
    const r = item.getBoundingClientRect();
    el.style.setProperty('--x', `${r.left - p.left - pill.clientLeft}px`);
    el.style.setProperty('--w', `${r.width}px`);
  }
  // Moves without a transition (the first placement, or a jump).
  function jump(el, item, pill) {
    el.classList.add('is-still');
    place(el, item, pill);
    void el.offsetWidth;
    el.classList.remove('is-still');
  }

  function setup(pill) {
    if (pill.dataset.fluid) return;
    pill.dataset.fluid = '1';
    const items = () => [...pill.querySelectorAll('.nav-pill-item')];
    const glow = document.createElement('span');
    glow.className = 'nav-pill-glow';
    glow.setAttribute('aria-hidden', 'true');
    const cur = document.createElement('span');
    cur.className = 'nav-pill-cur';
    cur.setAttribute('aria-hidden', 'true');
    pill.prepend(cur, glow);
    pill.classList.add('is-fluid');

    const current = () => pill.querySelector('.nav-pill-item[aria-current="page"]');
    const open = () => pill.querySelector('.nav-pill-item[aria-expanded="true"]');
    let on = null; // the item the hover fill is on

    const showGlow = (item) => {
      if (!item) {
        glow.classList.remove('is-on');
        on = null;
        return;
      }
      if (!on || !moving()) jump(glow, item, pill);
      else place(glow, item, pill);
      glow.classList.add('is-on');
      on = item;
    };

    // The current page's fill. After a click in the pill it carries on with the slide the old page
    // started (same start, same curve, same clock), so it doesn't stop and start again at the swap.
    const here = current();
    cur.classList.toggle('is-on', !!here);
    let from = null;
    try { from = JSON.parse(sessionStorage.getItem(KEY) || 'null'); sessionStorage.removeItem(KEY); } catch (e) { /* private mode */ }
    if (here) {
      jump(cur, here, pill);
      const left = from ? SLIDE_MS() - (Date.now() - from.t) : 0;
      if (from && moving() && left > 0 && from.w > 0 && cur.animate) {
        const to = cur.style;
        cur.animate([
          { translate: `${from.x}px 0`, width: `${from.w}px` },
          { translate: `${to.getPropertyValue('--x')} 0`, width: to.getPropertyValue('--w') },
        ], { duration: SLIDE_MS(), delay: left - SLIDE_MS(), easing: 'ease-out' });
      }
    }

    items().forEach((item) => item.addEventListener('pointerenter', () => showGlow(item)));
    pill.addEventListener('pointerleave', () => showGlow(open()));
    // A menu opening or closing (by click, Escape or a click outside) moves the hover fill along.
    new MutationObserver(() => {
      if (!pill.matches(':hover')) showGlow(open());
    }).observe(pill, { subtree: true, attributes: true, attributeFilter: ['aria-expanded'] });

    // A click on a link in the pill: the current fill starts sliding to its item at once; the next page
    // is told where the slide started and when.
    pill.addEventListener('click', (e) => {
      const link = e.target.closest('a[href]');
      if (!link || !here || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
      // A link in a menu (Movies, History...) belongs to the menu's button.
      const target = link.closest('.nav-pill-item') || link.closest('.relative')?.querySelector('.nav-pill-item');
      const p = pill.getBoundingClientRect();
      const r = cur.getBoundingClientRect();
      try { sessionStorage.setItem(KEY, JSON.stringify({ x: r.left - p.left - pill.clientLeft, w: r.width, t: Date.now() })); } catch (err) { /* private mode */ }
      if (target && target !== here && moving()) place(cur, target, pill);
    });

    const again = () => {
      if (!pill.isConnected) return;
      if (current()) jump(cur, current(), pill);
      if (on) jump(glow, on, pill);
    };
    addEventListener('resize', again);
    // Fonts still loading change the items' widths once: place the fills again then. Not when they are
    // already there (ready resolves at once, and the jump would cancel the slide that just started).
    if (document.fonts && document.fonts.status !== 'loaded') document.fonts.ready.then(again);
  }

  const run = () => document.querySelectorAll('.nav-pill').forEach(setup);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', run);
  else run();
  // hx-boost swaps the whole body, header included.
  document.addEventListener('htmx:afterSettle', run);
})();
