/* NoDock shared client helpers (window.NoDock). Loaded by base.html on every page. */
(function () {
  // Read from a JSON block: the Content-Security-Policy forbids inline scripts.
  const labels = (() => {
    try {
      return JSON.parse(document.getElementById('nodock-labels')?.textContent || '{}');
    } catch {
      return {};
    }
  })();
  window.NODOCK_LABELS = labels;
  const secretKey = new RegExp(labels.secret_key_pattern || 'KEY|TOKEN|SECRET|PASS|PWD|PRIVATE|CREDENTIAL', 'i');
  const statusDots = labels.status_dots || ['running', 'starting', 'deploying'];
  const jobDots = labels.job_dots || ['queued', 'running'];
  const guarded = new Set();
  let guardInstalled = false;

  function badge(status, family = 'status', nextRun = '') {
    const names = (family === 'job' ? labels.job : labels.status) || {};
    const dots = family === 'job' ? jobDots : statusDots;
    let label = names[status] || status || 'inconnu';
    if (family === 'status' && status === 'scheduled' && nextRun) label += ` (${labels.next_run || 'prochaine execution'} ${nextRun})`;
    const dot = dots.includes(status) ? '<span class="badge-dot"></span>' : '';
    return `${dot}${label}`;
  }

  function poll(fn, ms) {
    let timer = null;
    const run = async () => {
      if (document.hidden) return;
      try { await fn(); } catch (_) { /* a poll must never break the page */ }
    };
    const start = () => {
      if (timer === null) timer = window.setInterval(run, ms);
    };
    const stop = () => {
      if (timer !== null) window.clearInterval(timer);
      timer = null;
    };
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        stop();
      } else {
        run();
        start();
      }
    });
    start();
    return { run, stop };
  }

  function csrf() {
    const field = document.querySelector('input[name="csrf_token"]');
    if (field) return field.value;
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : '';
  }

  async function fetchJSON(url, opts = {}) {
    const options = { headers: { Accept: 'application/json' }, cache: 'no-store', ...opts };
    const response = await fetch(url, options);
    if (response.redirected || response.status === 401 || response.status === 403) {
      throw { sessionExpired: true };
    }
    let body = null;
    try { body = await response.json(); } catch (_) { body = null; }
    if (!response.ok) {
      const error = new Error((body && (body.detail || body.error)) || `Erreur ${response.status}`);
      error.status = response.status;
      error.body = body;
      throw error;
    }
    return body;
  }

  function isSecretKey(key) {
    return secretKey.test(key || '');
  }

  function isDirty() {
    return Array.from(guarded).some((form) => form.isConnected && form.dataset.dirty === '1');
  }

  function initDirtyGuard(root = document) {
    root.querySelectorAll('form[data-dirty-guard]').forEach((form) => {
      if (guarded.has(form)) return;
      guarded.add(form);
      const mark = () => { form.dataset.dirty = '1'; };
      form.addEventListener('input', mark);
      form.addEventListener('change', mark);
      form.addEventListener('submit', () => { form.dataset.dirty = '0'; });
      form.addEventListener('reset', () => { form.dataset.dirty = '0'; });
    });
    if (guardInstalled) return;
    guardInstalled = true;
    window.addEventListener('beforeunload', (event) => {
      if (!isDirty()) return;
      event.preventDefault();
      event.returnValue = '';
    });
  }

  function showSpinner(title, text) {
    let modal = document.getElementById('nd-spinner');
    if (!modal) {
      modal = document.createElement('div');
      modal.id = 'nd-spinner';
      modal.className = 'modal-backdrop';
      modal.setAttribute('role', 'alertdialog');
      modal.setAttribute('aria-modal', 'true');
      modal.innerHTML = '<div class="modal-panel"><div class="modal-spinner"></div><h2 data-spinner-h></h2><p data-spinner-p></p></div>';
      document.body.append(modal);
    }
    modal.querySelector('[data-spinner-h]').textContent = title || '';
    modal.querySelector('[data-spinner-p]').textContent = text || '';
    modal.classList.remove('hidden');
  }

  document.addEventListener('click', (event) => {
    const reveal = event.target.closest?.('[data-reveal]');
    if (reveal) {
      const holder = reveal.closest('td, li, div') || reveal.parentElement;
      const value = holder && holder.querySelector('.secret-value');
      if (value) {
        const shown = value.dataset.shown === '1';
        value.textContent = shown ? '********' : value.dataset.value || '';
        value.dataset.shown = shown ? '0' : '1';
        reveal.textContent = shown ? 'Afficher' : 'Masquer';
      }
      return;
    }
    const spinner = event.target.closest?.('a[data-spinner-title], button[data-spinner-title]');
    if (spinner && spinner.tagName === 'A') {
      showSpinner(spinner.dataset.spinnerTitle, spinner.dataset.spinnerText);
    }
  });

  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
      event.preventDefault();
      return;
    }
    const submitter = event.submitter;
    const source = submitter && submitter.dataset.spinnerTitle ? submitter : form.dataset.spinnerTitle ? form : null;
    if (source) showSpinner(source.dataset.spinnerTitle, source.dataset.spinnerText);
  });

  function startProcessRow(name = '', command = '') {
    const row = document.createElement('div');
    row.className = 'start-process-row';
    const nameInput = document.createElement('input');
    nameInput.className = 'input mono';
    nameInput.name = 'start_process_name';
    nameInput.placeholder = 'worker';
    nameInput.value = name;
    const commandInput = document.createElement('textarea');
    commandInput.className = 'textarea mono';
    commandInput.name = 'start_process_command';
    commandInput.rows = 2;
    commandInput.placeholder = 'node worker.js';
    commandInput.value = command;
    const remove = document.createElement('button');
    remove.className = 'btn btn-sm';
    remove.type = 'button';
    remove.dataset.removeStartProcess = '1';
    remove.textContent = 'Retirer';
    row.append(nameInput, commandInput, remove);
    return row;
  }

  function initStartProcessList(root = document) {
    root.querySelectorAll('[data-add-start-process]').forEach((button) => {
      if (button.dataset.startProcessReady === '1') return;
      button.dataset.startProcessReady = '1';
      button.addEventListener('click', () => {
        const list = button.closest('.field')?.querySelector('[data-start-process-list]');
        list?.appendChild(startProcessRow());
      });
    });
  }

  document.addEventListener('click', (event) => {
    const button = event.target.closest?.('[data-remove-start-process]');
    if (!button) return;
    button.closest('.start-process-row')?.remove();
  });

  // Sidebar: number of apps, queued and running tasks, PM2 line. Refreshed every 10 s while the page is visible.
  async function refreshSidebar() {
    let data;
    try {
      data = await fetchJSON('/api/v1/jobs/active');
    } catch (_) {
      return;
    }
    const byId = (id) => document.getElementById(id);
    const apps = byId('sb-apps-count');
    if (apps) {
      apps.textContent = data.apps_total;
      apps.classList.remove('hidden');
    }
    const running = byId('sb-running');
    if (running) running.textContent = `${data.apps_running} en marche / ${data.apps_total}`;
    const jobs = byId('sb-jobs-count');
    if (jobs) {
      jobs.textContent = data.count;
      jobs.classList.toggle('hidden', !data.count);
    }
    const pm2 = data.pm2 || {};
    if (pm2.ok !== null && pm2.ok !== undefined) {
      const down = pm2.ok === false;
      const dot = byId('sb-pm2-dot');
      const text = byId('sb-pm2-text');
      const line = byId('sb-pm2');
      if (dot) dot.classList.toggle('pm2-dot-off', down);
      if (text) text.textContent = down ? 'PM2 ne repond pas' : 'PM2 repond';
      if (line) {
        if (down && pm2.error) line.title = pm2.error;
        else line.removeAttribute('title');
      }
    }
  }

  function initSidebar() {
    if (!document.getElementById('sb-jobs-count')) return;
    poll(refreshSidebar, 10000).run();
  }

  // "Type d'execution": the schedule field only shows for the planned (cron) mode.
  function initRunModeField(root = document) {
    root.querySelectorAll('select[data-run-mode]').forEach((select) => {
      const form = select.closest('form');
      const sync = () => {
        form?.querySelectorAll('[data-cron-field]').forEach((field) => {
          field.classList.toggle('hidden', select.value !== 'cron');
        });
      };
      if (select.dataset.runModeReady !== '1') {
        select.dataset.runModeReady = '1';
        select.addEventListener('change', sync);
      }
      sync();
    });
  }

  window.NoDock = {
    labels,
    initRunModeField,
    badge,
    poll,
    isDirty,
    isSecretKey,
    csrf,
    fetchJSON,
    startProcessRow,
    initStartProcessList,
    initDirtyGuard,
    initSidebar,
    showSpinner,
      initAquaPackageAutocomplete(root = document) {
      root.querySelectorAll('[data-aqua-package-input]').forEach((input) => {
        if (input.dataset.aquaAutocompleteReady === '1') return;
        input.dataset.aquaAutocompleteReady = '1';
        const field = input.closest('[data-aqua-package-field]') || input.parentElement;
        const list = field ? field.querySelector('[data-aqua-package-suggestions]') : null;
        if (!list) return;
  
        let timer = null;
        let activeIndex = -1;
        let controller = null;
        const debounce = 180;
  
        const activeLine = () => {
          const value = input.value || '';
          const cursor = input.selectionStart || 0;
          const start = value.lastIndexOf('\n', Math.max(0, cursor - 1)) + 1;
          const nextBreak = value.indexOf('\n', cursor);
          const end = nextBreak === -1 ? value.length : nextBreak;
          const raw = value.slice(start, end);
          const query = raw.trim().split('@', 1)[0];
          return { value, start, end, query };
        };
  
        const hide = () => {
          activeIndex = -1;
          list.classList.add('hidden');
          list.replaceChildren();
        };
  
        const setActive = (index) => {
          const items = [...list.querySelectorAll('[data-aqua-package-name]')];
          if (!items.length) {
            activeIndex = -1;
            return;
          }
          activeIndex = (index + items.length) % items.length;
          items.forEach((item, itemIndex) => item.classList.toggle('active', itemIndex === activeIndex));
          items[activeIndex].scrollIntoView({ block: 'nearest' });
        };
  
        const insertPackage = (name) => {
          const line = activeLine();
          input.value = `${line.value.slice(0, line.start)}${name}${line.value.slice(line.end)}`;
          const cursor = line.start + name.length;
          input.focus();
          input.setSelectionRange(cursor, cursor);
          input.dispatchEvent(new Event('input', { bubbles: true }));
          hide();
        };
  
        const render = (packages) => {
          list.replaceChildren();
          if (!packages.length) {
            const item = document.createElement('div');
            item.className = 'aqua-suggest-empty';
            item.textContent = 'Aucun package trouve';
            list.append(item);
            list.classList.remove('hidden');
            return;
          }
          packages.forEach((pkg, index) => {
            const item = document.createElement('button');
            item.type = 'button';
            item.className = 'aqua-suggest-item';
            item.dataset.aquaPackageName = pkg.name;
            item.textContent = pkg.name;
            item.addEventListener('mousedown', (event) => event.preventDefault());
            item.addEventListener('click', () => insertPackage(pkg.name));
            item.addEventListener('mouseenter', () => setActive(index));
            list.append(item);
          });
          list.classList.remove('hidden');
          setActive(0);
        };
  
        const update = () => {
          const { query } = activeLine();
          if (query.length < 3) {
            hide();
            return;
          }
          if (controller) controller.abort();
          controller = new AbortController();
          fetch(`/api/v1/aqua/packages?q=${encodeURIComponent(query)}`, { signal: controller.signal })
            .then((res) => (res.ok ? res.json() : { packages: [] }))
            .then((data) => render(data.packages || []))
            .catch((error) => {
              if (error.name !== 'AbortError') hide();
            });
        };
  
        const schedule = () => {
          window.clearTimeout(timer);
          timer = window.setTimeout(update, debounce);
        };
  
        input.addEventListener('input', schedule);
        input.addEventListener('click', schedule);
        input.addEventListener('keyup', (event) => {
          if (!['ArrowUp', 'ArrowDown', 'Enter', 'Escape'].includes(event.key)) schedule();
        });
        input.addEventListener('keydown', (event) => {
          if (list.classList.contains('hidden')) return;
          const items = [...list.querySelectorAll('[data-aqua-package-name]')];
          if (event.key === 'Escape') {
            hide();
          } else if (event.key === 'ArrowDown' && items.length) {
            event.preventDefault();
            setActive(activeIndex + 1);
          } else if (event.key === 'ArrowUp' && items.length) {
            event.preventDefault();
            setActive(activeIndex - 1);
          } else if (event.key === 'Tab' && activeIndex >= 0 && items[activeIndex]) {
            event.preventDefault();
            insertPackage(items[activeIndex].dataset.aquaPackageName);
          } else if (event.key === 'Enter') {
            hide();
          }
        });
        input.addEventListener('blur', () => window.setTimeout(hide, 120));
      });
    }
  };

  function init() {
    initDirtyGuard();
    initSidebar();
    initRunModeField();
    window.NoDock.initAquaPackageAutocomplete();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
