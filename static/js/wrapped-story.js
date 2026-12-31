// The Wrapped story (0.219.3, wrapped-prompt.md Part 3, mockup 64).
// A <dialog> with one card at a time. Goes on by itself after 6 seconds
// (the bar's CSS animation; its end moves on), unless the person prefers
// reduced motion. Tap right or arrow right: next. Tap left or arrow left:
// back. Hold or space: pause. Swipe down, X, Escape or the back button:
// close. Pictures load from data-src for the card shown and the next one.
(function () {
  'use strict';
  const dlg = document.querySelector('[data-story]');
  if (!dlg) return;
  const cards = Array.from(dlg.querySelectorAll('.wst-card'));
  const bars = Array.from(dlg.querySelectorAll('.wst-bars > span'));
  const pauseBtn = dlg.querySelector('[data-story-pause]');
  const still = window.matchMedia('(prefers-reduced-motion: reduce)');
  const HOLD_MS = 250;
  let at = 0;
  let paused = false;
  let pushed = false;

  function load(card) {
    if (!card) return;
    card.querySelectorAll('img[data-src]').forEach((img) => {
      img.src = img.dataset.src;
      img.removeAttribute('data-src');
    });
  }

  function setPaused(on) {
    paused = on;
    dlg.classList.toggle('is-paused', on);
    pauseBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
    pauseBtn.setAttribute('aria-label', on ? 'Play' : 'Pause');
  }

  function show(i) {
    at = Math.max(0, Math.min(cards.length - 1, i));
    cards.forEach((c, n) => { c.hidden = n !== at; });
    bars.forEach((b, n) => {
      b.classList.toggle('done', n < at);
      b.classList.remove('now');
    });
    // Restart the bar's animation: off, a reflow, on.
    void bars[at].offsetWidth;
    bars[at].classList.add('now');
    load(cards[at]);
    load(cards[at + 1]);
  }

  function next() {
    if (at < cards.length - 1) show(at + 1);
    else bars[at].classList.add('done');
  }

  function open() {
    if (dlg.open) return;
    dlg.classList.toggle('is-still', still.matches);
    setPaused(false);
    show(0);
    dlg.showModal();
    history.pushState({ wpgStory: true }, '');
    pushed = true;
  }

  function close(fromHistory) {
    if (!dlg.open) return;
    dlg.close();
    if (pushed && !fromHistory) {
      pushed = false;
      history.back();
    }
    pushed = false;
  }

  bars.forEach((b) => b.addEventListener('animationend', () => {
    if (dlg.open && !paused && b.classList.contains('now')) next();
  }));

  document.querySelectorAll('[data-story-open]').forEach((b) => b.addEventListener('click', open));
  dlg.querySelector('[data-story-close]').addEventListener('click', () => close(false));
  pauseBtn.addEventListener('click', () => setPaused(!paused));
  dlg.querySelectorAll('[data-story-share]').forEach((b) => b.addEventListener('click', () => {
    close(false);
    const opener = document.querySelector('.wpg-head [data-wpg-share]');
    if (opener) opener.click();
  }));

  // Escape: the dialog's own cancel, routed through close() for the history.
  dlg.addEventListener('cancel', (e) => { e.preventDefault(); close(false); });
  window.addEventListener('popstate', () => { if (dlg.open) close(true); });

  dlg.addEventListener('keydown', (e) => {
    if (e.target.closest('button') && (e.key === ' ' || e.key === 'Enter')) return;
    if (e.key === 'ArrowRight') { e.preventDefault(); next(); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); show(at - 1); }
    else if (e.key === ' ') { e.preventDefault(); setPaused(!paused); }
  });

  // Taps, holds and swipes on the card. A hold pauses while it lasts.
  let down = null;
  const frame = dlg.querySelector('.wst-frame');
  frame.addEventListener('pointerdown', (e) => {
    if (e.target.closest('.wst-top, .wst-share')) return;
    down = { x: e.clientX, y: e.clientY, t: Date.now(), held: false, was: paused };
    down.timer = setTimeout(() => { if (down) { down.held = true; setPaused(true); } }, HOLD_MS);
  });
  function release(e, cancelled) {
    if (!down) return;
    clearTimeout(down.timer);
    const d = down;
    down = null;
    const dy = e.clientY - d.y;
    if (cancelled) { if (d.held) setPaused(d.was); return; }
    if (dy > 80 && Math.abs(e.clientX - d.x) < dy) { close(false); return; }
    if (d.held) { setPaused(d.was); return; }
    const box = frame.getBoundingClientRect();
    if (e.clientX - box.left < box.width / 3) show(at - 1);
    else next();
  }
  frame.addEventListener('pointerup', (e) => release(e, false));
  frame.addEventListener('pointercancel', (e) => release(e, true));
  // Clicking the dark page around the card closes it.
  dlg.addEventListener('click', (e) => { if (e.target === dlg) close(false); });

  // ?play=1 (a link straight into the story): open once, and
  // take it out of the address so a reload or a back doesn't replay it.
  const params = new URLSearchParams(location.search);
  if (params.get('play') === '1') {
    params.delete('play');
    const q = params.toString();
    history.replaceState(history.state, '', location.pathname + (q ? '?' + q : '') + location.hash);
    open();
  }
})();
