/* Wrapped's image buttons: one click to download a recap as a PNG, or to copy
   it so it can be pasted straight into a chat or a post. If the image hasn't
   been made yet it is made first (one request), then used; nothing here
   reloads the page. Copying needs the browser's image clipboard, which only
   exists on https pages and on localhost - elsewhere the Copy buttons hide
   and Download is all there is. */
(function () {
  const canCopy = !!(window.isSecureContext && navigator.clipboard && window.ClipboardItem);

  function hideCopyIfUnsupported() {
    document.querySelectorAll('[data-act="copy"], [data-copy-url]').forEach((el) => { if (!canCopy) el.hidden = true; });
  }
  hideCopyIfUnsupported();
  // The phone's own share menu, where the browser can share a file (0.219.3).
  const canShareFiles = (() => {
    try {
      return !!(navigator.canShare && navigator.canShare({ files: [new File([new Blob(['x'], { type: 'image/png' })], 'x.png', { type: 'image/png' })] }));
    } catch (error) {
      return false;
    }
  })();
  document.querySelectorAll('[data-act="share"]').forEach((el) => { el.hidden = !canShareFiles; });

  /* The Share popup's size and "Show on it": the preview and the form follow
     at once; the picture is only made when Copy, Download or Share is pressed. */
  document.addEventListener('change', (event) => {
    const root = event.target.closest('[data-wpg-picture]');
    if (!root) return;
    const sized = root.querySelector('input[name="wpg-fmt"]:checked');
    if (!sized) return;
    const fmt = sized.value;
    const hide = [...root.querySelectorAll('input[name="wpg-show"]')].filter((i) => !i.checked).map((i) => i.value).join(',');
    const query = '?fmt=' + encodeURIComponent(fmt) + '&hide=' + encodeURIComponent(hide);
    const frame = root.querySelector('iframe');
    const box = root.querySelector('.wrapped-card-box');
    const height = parseInt(sized.dataset.h, 10) || 1350;
    if (box) box.style.setProperty('--ch', height);
    if (frame) {
      frame.style.height = height + 'px';
      frame.src = root.dataset.frame + query;
    }
    const group = root.querySelector('[data-wrapped-actions]');
    if (group) {
      group.querySelector('input[name="fmt"]').value = fmt;
      group.querySelector('input[name="hide"]').value = hide;
      delete group.dataset.url;  // the next press makes a picture with these choices
      delete group.dataset.name;
      group.dataset.choice = String((parseInt(group.dataset.choice || '0', 10) || 0) + 1);
    }
    // Reload-safe: the address keeps the choices (and reopens the popup).
    const url = new URL(window.location.href);
    url.searchParams.set('fmt', fmt);
    url.searchParams.set('hide', hide);
    window.history.replaceState(window.history.state, '', url.toString());
  });

  /* The phone's share menu has to open soon after the tap. Making the
     picture can take longer than the browser allows, so the file is kept on
     the group: when the menu is refused, the next tap shares it at once. */
  async function shareFile(group, url, name) {
    if (group && group.shareReady && group.shareReady.url === url) return group.shareReady.file;
    const response = await fetch(url, { credentials: 'same-origin' });
    if (!response.ok) throw new Error('image not found');
    const blob = await response.blob();
    const file = new File([blob], name || 'spool-wrapped.png', { type: 'image/png' });
    if (group) group.shareReady = { url, file };
    return file;
  }

  /* A recap was just saved: bring the page up to date without reloading it -
     the buttons (now with Re-create and the image's address), the hint under
     the preview and the Saved recaps list are swapped for the server's. */
  async function refreshSaved() {
    try {
      const response = await fetch(window.location.href, { credentials: 'same-origin', headers: { Accept: 'text/html' } });
      if (!response.ok) return;
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      // Only the Saved recaps row: the popup's group already holds the
      // picture it just made, with the choices as they are now.
      const fresh = doc.querySelector('.wpg-saved');
      const current = document.querySelector('.wpg-saved');
      if (fresh && current) current.replaceWith(fresh);
      else if (fresh) document.getElementById('wpg-share').after(fresh);
      hideCopyIfUnsupported();
    } catch (error) {
      console.warn('Wrapped page refresh failed:', error);
    }
  }

  function flash(button, text, ms) {
    const label = button.querySelector('span') || button;
    const original = button.dataset.label || label.textContent;
    button.dataset.label = original;
    label.textContent = text;
    clearTimeout(button._t);
    button._t = setTimeout(() => { label.textContent = original; }, ms || 2200);
  }

  async function copyImage(url) {
    const response = await fetch(url, { credentials: 'same-origin' });
    if (!response.ok) throw new Error('image not found');
    const blob = await response.blob();
    // The clipboard only takes PNG for images, which is what this is.
    await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob.type === 'image/png' ? blob : new Blob([blob], { type: 'image/png' }) })]);
  }

  function download(url, name) {
    const a = document.createElement('a');
    a.href = url;
    a.download = name || 'spool-wrapped.png';
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  /* Makes the image for the page's current period and options if the
     group doesn't have one yet; returns {url, name}. */
  async function ensureImage(group) {
    if (group.dataset.url) return { url: group.dataset.url, name: group.dataset.name };
    const form = group.querySelector('form[data-create]');
    // The choices can change while the picture is made: a picture made for
    // older choices is never kept for, or handed out with, the newer ones.
    const choice = group.dataset.choice || '0';
    const response = await fetch(form.action, {
      method: 'POST',
      body: new FormData(form),
      credentials: 'same-origin',
      headers: { Accept: 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.ok) throw new Error(data.message || "Couldn't make the image.");
    if ((group.dataset.choice || '0') !== choice) throw new Error('The choices changed. Press it again.');
    group.dataset.url = data.url;
    group.dataset.name = data.name;
    return data;
  }

  /* The year and month pickers: choosing an option opens that period's page.
     The options hold plain numbers; the address is built here from fixed text
     and those numbers (anything that isn't a whole number is ignored), so a
     value taken from the page is never used as an address. */
  const wholeNumber = (text) => {
    const number = parseInt(text, 10);
    return Number.isInteger(number) && number > 0 ? number : null;
  };
  document.addEventListener('change', (event) => {
    const select = event.target.closest('select[data-wp-nav]');
    if (!select) return;
    if (select.dataset.wpNav === 'period') {
      // 0.219.0 page: "2026" (a year) or "2026-12" (a month).
      const [y, m] = String(select.value).split('-');
      const year = wholeNumber(y);
      const month = m === undefined ? null : wholeNumber(m);
      if (year === null) return;
      if (month !== null && month <= 12) window.location.assign('/wrapped/' + year + '/' + month + '/');
      else if (m === undefined) window.location.assign('/wrapped/' + year + '/');
      return;
    }
    const chosen = wholeNumber(select.value);
    if (chosen === null) return;
    if (select.dataset.wpNav === 'month') {
      const year = wholeNumber(select.dataset.wpYear);
      if (year !== null) window.location.assign('/wrapped/' + year + '/' + chosen + '/');
      return;
    }
    const kind = select.dataset.wpKind;
    if (kind === 'review') window.location.assign('/wrapped/' + chosen + '/review/');
    else if (kind === 'monthly') {
      const month = wholeNumber(select.dataset.wpMonth);
      if (month !== null) window.location.assign('/wrapped/' + chosen + '/' + month + '/');
    } else window.location.assign('/wrapped/' + chosen + '/');
  });

  document.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-act], [data-copy-url]');
    if (!button) return;
    event.preventDefault();
    const group = button.closest('[data-wrapped-actions]');
    const act = button.dataset.act || 'copy';
    const needsMaking = group && !group.dataset.url;
    if (button.disabled) return;
    button.disabled = true;
    try {
      if (act === 'share' && group && group.dataset.url && group.shareReady && group.shareReady.url === group.dataset.url) {
        await navigator.share({ files: [group.shareReady.file] });
        flash(button, 'Shared');
        return;
      }
      let image;
      let justSaved = false;
      if (button.dataset.copyUrl) image = { url: button.dataset.copyUrl };
      else {
        if (needsMaking) flash(button, 'Making image…', 60000);
        image = await ensureImage(group);
        justSaved = needsMaking;
      }
      if (act === 'share') {
        const file = await shareFile(group, image.url, image.name);
        try {
          await navigator.share({ files: [file] });
          flash(button, justSaved ? 'Shared and saved' : 'Shared');
        } catch (error) {
          if (!error || error.name !== 'NotAllowedError') throw error;
          flash(button, 'Ready, tap Share again', 6000);
        }
      } else if (act === 'copy') {
        await copyImage(image.url);
        flash(button, justSaved ? 'Copied and saved ✓' : 'Copied ✓');
      } else {
        download(image.url, image.name);
        flash(button, justSaved ? 'Saved ✓' : 'Downloading…', 1800);
      }
      // Making the image saves it as a recap: update the page so it shows
      // up under "Saved recaps" right away.
      if (justSaved) setTimeout(refreshSaved, 1800);
    } catch (error) {
      if (error && error.name === 'AbortError') return;  // the share menu was closed
      flash(button, act === 'copy' ? "Couldn't copy" : act === 'share' ? "Couldn't share" : "Couldn't make it", 3000);
      console.warn('Wrapped image action failed:', error);
    } finally {
      button.disabled = false;
    }
  });
})();
