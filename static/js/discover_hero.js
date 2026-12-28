/* 0.213.0 (mockup 56): the Movies / TV shows / Anime hero and its trending row (discover_hero.html).
 *
 * - The slides change every 6 seconds; the current poster's white line fills up meanwhile. They stop
 *   while the pointer or the keyboard focus is in the hero, while the tab is hidden, and while one of
 *   the hero's menus is open (then nothing changes at all).
 * - Pointing at a poster: after 220 ms the hero changes to it (crossing the row quickly changes
 *   nothing). While the pointer is in the row no poster changes its width; the current one grows when
 *   the pointer leaves the row, or at a click. A click makes a poster the current one at once; a click
 *   on the current one opens its page. Touch: a tap is a click.
 * - Backgrounds: only the first one comes with the page, the next one loads one slide ahead, and a
 *   poster you point at starts loading its own at once. A slide is only shown once its background is
 *   there (or failed), so the old one stays until then: never a black flash.
 * - Arrow keys move between the posters, Enter picks one (Enter on the current one opens it).
 * - Nothing here is announced: the slides change by themselves, so there is no live region.
 */
(() => {
  const SLIDE_MS = 6000;
  const POINT_MS = 220;
  const still = () => document.body.dataset.animations !== 'on' || matchMedia('(prefers-reduced-motion: reduce)').matches;

  window.discoverHero = (n) => ({
    n,
    i: 0, // the slide shown
    big: 0, // the poster drawn wide (follows i, except while the pointer is in the row)
    hover: false,
    focus: false,
    inRow: false,
    elapsed: 0,
    want: -1, // a slide waiting for its background
    wantGrow: false, // ...and whether it grows when it comes (a click asked for it)
    last: 0,
    raf: 0,
    pointTimer: 0,

    init() {
      const first = this.art(0);
      if (first && !first.complete) first.addEventListener('load', () => this.prime(1), { once: true });
      else this.prime(1);
      this.last = performance.now();
      if (this.n > 1) this.raf = requestAnimationFrame((t) => this.tick(t));
      this._vis = () => { this.last = performance.now(); };
      document.addEventListener('visibilitychange', this._vis);
    },
    destroy() {
      cancelAnimationFrame(this.raf);
      clearTimeout(this.pointTimer);
      document.removeEventListener('visibilitychange', this._vis);
    },

    art(k) { return this.$root.querySelectorAll('.discover-hero-art')[k]; },
    poster(k) { return this.$root.querySelectorAll('.dh-p')[k]; },
    // Starts loading slide k's background (its src waits in data-src until then).
    prime(k) {
      const img = this.art(k);
      if (!img || !img.dataset.src) return;
      if (img.dataset.srcset) img.srcset = img.dataset.srcset;
      img.src = img.dataset.src;
      delete img.dataset.src;
    },
    menuOpen() { return !!this.$root.querySelector('[aria-expanded="true"]'); },
    paused() { return this.hover || this.focus || document.hidden || this.menuOpen(); },

    tick(t) {
      const d = Math.min(Math.max(t - this.last, 0), 100);
      this.last = t;
      if (!this.paused() && this.want < 0) {
        this.elapsed += d;
        if (this.elapsed >= SLIDE_MS) this.go((this.i + 1) % this.n);
      }
      this.line();
      this.raf = requestAnimationFrame((u) => this.tick(u));
    },
    line() {
      const p = this.poster(this.i);
      const fill = p && p.querySelector('.dh-p-line > span');
      if (fill) fill.style.transform = `scaleX(${Math.min(1, this.elapsed / SLIDE_MS)})`;
    },

    // Show slide k once its background is there (or has failed).
    go(k, grow = false) {
      if (this.menuOpen()) return;
      if (k === this.i) {
        // Back to the shown one: a slide still loading no longer comes.
        this.want = -1;
        this.wantGrow = false;
        if (grow) this.big = k;
        return;
      }
      if (k === this.want) { this.wantGrow = this.wantGrow || grow; return; }
      this.prime(k);
      const img = this.art(k);
      if (img && img.getAttribute('src') && !img.complete) {
        this.want = k;
        this.wantGrow = grow;
        const done = () => {
          if (this.want !== k) return;
          if (this.menuOpen()) {
            // A menu opened meanwhile: nothing changes under it.
            this.want = -1;
            this.wantGrow = false;
            if (!this.inRow) this.big = this.i;
            return;
          }
          this.show(k, this.wantGrow);
        };
        img.addEventListener('load', done, { once: true });
        img.addEventListener('error', done, { once: true });
        return;
      }
      this.show(k, grow);
    },
    show(k, grow) {
      const old = this.poster(this.i)?.querySelector('.dh-p-line > span');
      if (old) old.style.transform = 'scaleX(0)';
      this.want = -1;
      this.wantGrow = false;
      this.i = k;
      this.elapsed = 0;
      if (grow || !this.inRow) this.big = k;
      this.prime((k + 1) % this.n);
      this.reveal(k);
    },

    // The pointer in the hero or the row: a mouse or a pen. A touch only
    // taps (pick), it doesn't stay anywhere.
    enter(e, what) { if (e.pointerType !== 'touch') this[what] = true; },
    // Keyboard focus stops the slides; a click's focus doesn't (the pointer
    // leaving is what counts then).
    focusIn(e) { this.focus = e.target.matches(':focus-visible'); },
    focusOut(e) { if (!this.$root.contains(e.relatedTarget)) this.focus = false; },
    // Pointer on a poster (a mouse or a pen; a touch is a tap, handled by pick).
    point(k, e) {
      if (e && e.pointerType === 'touch') return;
      this.prime(k);
      clearTimeout(this.pointTimer);
      this.pointTimer = setTimeout(() => this.go(k), POINT_MS);
    },
    unpoint() { clearTimeout(this.pointTimer); },
    leaveRow() {
      this.inRow = false;
      clearTimeout(this.pointTimer);
      if (this.want < 0) this.big = this.i;
    },
    pick(k) {
      clearTimeout(this.pointTimer);
      if (k === this.i && this.big === k) {
        // The current one: open its page, the way its View details link does.
        this.$root.querySelectorAll('.discover-hero-slide')[k]?.querySelector('[data-hero-open]')?.click();
        return;
      }
      this.go(k, true);
    },
    key(e) {
      const posters = [...this.$root.querySelectorAll('.dh-p')];
      const at = posters.indexOf(document.activeElement);
      if (at < 0) return;
      const to = { ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: posters.length - 1 }[e.key];
      if (to === undefined) return;
      e.preventDefault();
      const next = posters[Math.max(0, Math.min(posters.length - 1, to))];
      next.focus({ preventScroll: true });
      this.reveal(posters.indexOf(next), true);
    },
    // A row that scrolls (below 1024px): bring poster k into view, sideways only, never the page.
    reveal(k, now = false) {
      const row = this.$root.querySelector('.dh-row');
      if (!row || row.scrollWidth <= row.clientWidth + 1) return;
      const place = () => {
        const p = this.poster(k);
        if (!p) return;
        const left = p.offsetLeft - (row.clientWidth - p.offsetWidth) / 2;
        row.scrollTo({ left: Math.max(0, left), behavior: still() || now ? 'auto' : 'smooth' });
      };
      // The poster grows first (its width is part of where it lands).
      if (still() || now) requestAnimationFrame(place);
      else setTimeout(place, 300);
    },
  });
})();
