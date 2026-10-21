/* Shared log viewer: follows the bottom, colours lines by level, polls only while visible and not paused.
 * Used by the app logs page, the NoDock log page and the job page.
 *
 * NoDock.initLogViewer({output, lines, toggle, bottom, copy, rawUrl, intervalMs, active, initialText})
 *   output, lines, toggle, bottom, copy: elements or CSS selectors (all but `output` are optional)
 *   rawUrl: URL returning the whole log as text, polled every `intervalMs` (default 2500) when `active` is not false
 *   active: false (or a function returning false) stops polling, e.g. when a job is finished
 *   initialText: text rendered immediately (server-side snapshot)
 *   plain: true writes the text as is (for a <pre>) instead of one numbered row per line
 * Returns {render(text), refresh(), scrollBottom(), text()}.
 */
(function () {
  const pick = (value) => (typeof value === 'string' ? document.querySelector(value) : value || null);

  function logLevel(line) {
    if (/\b(ERROR|CRITICAL|Traceback|Exception)\b/i.test(line)) return 'error';
    if (/\b(WARN|WARNING)\b/i.test(line)) return 'warn';
    if (/\b(INFO)\b/i.test(line)) return 'info';
    return 'plain';
  }

  function initLogViewer(options) {
    const output = pick(options.output);
    if (!output) return null;
    const lines = pick(options.lines);
    const toggle = pick(options.toggle);
    const bottom = pick(options.bottom);
    const copy = pick(options.copy);
    const intervalMs = options.intervalMs || 2500;
    let paused = false;
    let follow = true;
    let current = '';

    const isActive = () => (typeof options.active === 'function' ? options.active() : options.active !== false);
    const atBottom = () => output.scrollTop + output.clientHeight >= output.scrollHeight - 24;
    const scrollBottom = () => {
      output.scrollTop = output.scrollHeight;
      follow = true;
    };

    function render(text) {
      if (text === current && output.dataset.rendered) return;
      const shouldFollow = follow || atBottom();
      current = text || '';
      const body = current.replace(/(\r\n|\r|\n)$/, '');
      if (options.plain) {
        output.textContent = current;
      } else {
        const fragment = document.createDocumentFragment();
        body.split(/\r\n|\r|\n/).forEach((line, index) => {
          const row = document.createElement('div');
          row.className = `system-log-line system-log-line-${logLevel(line)}`;
          const number = document.createElement('span');
          number.className = 'system-log-line-number';
          number.textContent = String(index + 1);
          const content = document.createElement('span');
          content.className = 'system-log-line-content';
          content.textContent = line || ' ';
          row.append(number, content);
          fragment.appendChild(row);
        });
        output.replaceChildren(fragment);
      }
      if (lines) {
        const count = body.trim() ? body.split(/\r\n|\r|\n/).length : 0;
        lines.textContent = `${count} ligne${count > 1 ? 's' : ''}`;
      }
      if (shouldFollow || !output.dataset.rendered) scrollBottom();
      output.dataset.rendered = '1';
    }

    async function refresh() {
      if (paused || document.hidden || !options.rawUrl || !isActive()) return;
      try {
        const response = await fetch(options.rawUrl, { cache: 'no-store' });
        if (response.ok) render(await response.text());
      } catch (_) { /* keep the last text */ }
    }

    output.addEventListener('scroll', () => { follow = atBottom(); });
    if (toggle) {
      toggle.addEventListener('click', () => {
        paused = !paused;
        toggle.textContent = paused ? 'Reprendre' : 'Pause';
        toggle.setAttribute('aria-pressed', String(paused));
      });
    }
    if (bottom) bottom.addEventListener('click', scrollBottom);
    if (copy) {
      copy.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(current || '');
          copy.textContent = 'Copie';
          window.setTimeout(() => { copy.textContent = 'Copier'; }, 1400);
        } catch (_) { /* clipboard refused */ }
      });
    }

    render(options.initialText || '');
    window.requestAnimationFrame(scrollBottom);
    window.addEventListener('load', scrollBottom, { once: true });
    if (options.rawUrl) {
      if (window.NoDock && window.NoDock.poll) window.NoDock.poll(refresh, intervalMs);
      else window.setInterval(refresh, intervalMs);
    }
    return { render, refresh, scrollBottom, text: () => current };
  }

  window.NoDock = window.NoDock || {};
  window.NoDock.initLogViewer = initLogViewer;
  window.initLogViewer = initLogViewer;
})();
