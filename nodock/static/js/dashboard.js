/* Dashboard (dashboard.html): search, filter tabs and a 10 s refresh of GET /api/v1/apps while the page is visible.
 * The refresh updates badges, chips, the tiles and the address links; a new or removed app reloads the page. */
(function () {
  const page = document.getElementById('dashboard');
  if (!page || !window.NoDock) return;
  const NoDock = window.NoDock;
  const rows = Array.from(document.querySelectorAll('#apps-tbody tr'));
  const rowByName = new Map(rows.map((row) => [row.dataset.name, row]));
  const searchInput = document.getElementById('app-search');
  const filterTabs = document.getElementById('filter-tabs');
  const emptyFilter = document.getElementById('apps-empty-filter');
  let activeFilter = 'all';

  const RUNTIME_MONOGRAM = { python: 'Py', node: 'JS', static: '</>' };
  const OPEN_ICON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><path d="M15 3h6v6"/><path d="M10 14 21 3"/></svg>';

  const isRunning = (status) => status === 'running' || status === 'scheduled';
  const needsCheck = (status, failed) => status === 'crashed' || status === 'starting' || failed;

  function matchesFilter(row, filter) {
    const status = row.dataset.status;
    if (filter === 'running') return isRunning(status);
    if (filter === 'check') return needsCheck(status, row.dataset.failed === '1');
    if (filter === 'stopped') return status === 'stopped';
    if (filter === 'draft') return status === 'draft';
    return true;
  }

  function applyFilters() {
    const query = searchInput ? searchInput.value.trim().toLowerCase() : '';
    let visible = 0;
    rows.forEach((row) => {
      const show = matchesFilter(row, activeFilter) && (!query || (row.dataset.search || '').includes(query));
      row.style.display = show ? '' : 'none';
      if (show) visible += 1;
    });
    if (emptyFilter) emptyFilter.classList.toggle('hidden', visible !== 0);
  }

  if (filterTabs) {
    filterTabs.addEventListener('click', (event) => {
      const button = event.target.closest('.filter-tab');
      if (!button) return;
      filterTabs.querySelectorAll('.filter-tab').forEach((item) => item.classList.remove('active'));
      button.classList.add('active');
      activeFilter = button.dataset.filter;
      applyFilters();
    });
  }
  if (searchInput) searchInput.addEventListener('input', applyFilters);

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function pendingNodes(app) {
    if (app.display_status === 'draft') return [el('span', 'muted', 'a deployer')];
    const nodes = [];
    if (app.has_changes) {
      const chip = el('span', 'chip chip-pending', 'modifs en attente');
      if (app.pending_title) chip.title = app.pending_title;
      nodes.push(chip);
    }
    if (app.git_state === 'new_commit') {
      if (nodes.length) nodes.push(document.createTextNode(' '));
      nodes.push(el('span', 'chip chip-new', 'nouveau commit'));
    }
    if (!nodes.length) nodes.push(el('span', 'muted', 'a jour'));
    return nodes;
  }

  function addressNodes(app) {
    const openUrl = app.open_url || app.direct_url;
    if (app.display_status !== 'running' || !openUrl) return [el('span', 'muted', '-')];
    const box = el('div', 'dashboard-row-actions');
    const open = el('a', 'btn btn-ghost btn-icon');
    open.href = openUrl;
    open.target = '_blank';
    open.rel = 'noreferrer';
    open.title = "Ouvrir l'app";
    open.setAttribute('aria-label', `Ouvrir ${app.display_name || app.name}`);
    open.innerHTML = OPEN_ICON;
    box.append(open);
    if (app.direct_url && app.deployed_port) {
      const direct = el('a', 'mono link', `:${app.deployed_port}`);
      direct.style.fontSize = '12px';
      direct.href = app.direct_url;
      direct.target = '_blank';
      direct.rel = 'noreferrer';
      direct.title = `Acces direct ${app.direct_url}`;
      box.append(direct);
    }
    return [box];
  }

  function deployedNodes(app) {
    if (!app.deployed_commit) return [el('span', 'muted', '-')];
    const code = el('code', 'mono', app.deployed_commit.slice(0, 7));
    code.title = app.deployed_commit;
    const nodes = [code];
    if (app.deployed_at_label) {
      nodes.push(document.createTextNode(' '));
      const when = el('span', 'muted', app.deployed_at_label);
      when.style.fontSize = '12px';
      nodes.push(when);
    }
    return nodes;
  }

  function update(app, row) {
    const failed = app.last_deploy_status === 'failed';
    row.dataset.status = app.display_status;
    row.dataset.failed = failed ? '1' : '0';
    const badge = row.querySelector('[data-app-status]');
    if (badge) {
      badge.className = `badge badge-${app.display_status}`;
      badge.innerHTML = NoDock.badge(app.display_status, 'status', app.next_run_label || '');
    }
    const chip = row.querySelector('[data-failed-chip]');
    if (chip) {
      chip.classList.toggle('hidden', !failed);
      chip.title = failed && app.last_deploy_at_label ? `Dernier deploy echoue le ${app.last_deploy_at_label}` : '';
    }
    const fill = (selector, nodes) => {
      const cell = row.querySelector(selector);
      if (cell) cell.replaceChildren(...nodes);
    };
    fill('[data-deployed]', deployedNodes(app));
    fill('[data-pending]', pendingNodes(app));
    fill('[data-pending-mobile]', pendingNodes(app));
    fill('[data-address]', addressNodes(app));
    const runtime = app.runtime;
    const pill = row.querySelector('[data-runtime] .rt-pill');
    if (pill && runtime) {
      pill.className = `rt-pill rt-${runtime.type}`;
      pill.textContent = `${runtime.label}${runtime.version ? ` ${runtime.version}` : ''}${runtime.planned ? ' (prevu)' : ''}`;
    }
    const tile = row.querySelector('.rt-tile');
    if (tile && runtime) {
      tile.className = `rt-tile rt-${runtime.type}`;
      tile.textContent = RUNTIME_MONOGRAM[runtime.type] || '?';
      tile.title = runtime.label;
    }
  }

  function setTile(name, count, text) {
    const tile = document.querySelector(`[data-stat="${name}"]`);
    if (!tile) return;
    tile.classList.toggle('is-quiet', count === 0);
    const value = tile.querySelector('[data-stat-value]');
    if (value) value.textContent = text === undefined ? String(count) : text;
  }

  function updateCounts(apps) {
    const running = apps.filter((app) => isRunning(app.display_status)).length;
    const deployed = apps.filter((app) => app.display_status !== 'draft');
    const draft = apps.length - deployed.length;
    setTile('running', running, `${running} / ${apps.length}`);
    const delta = document.getElementById('stat-delta');
    if (delta) delta.textContent = `${deployed.length} deployee${deployed.length > 1 ? 's' : ''} - ${draft} jamais deployee${draft > 1 ? 's' : ''}`;
    setTile('check', apps.filter((app) => needsCheck(app.display_status, app.last_deploy_status === 'failed')).length);
    setTile('pending', deployed.filter((app) => app.has_changes).length);
    setTile('commit', deployed.filter((app) => app.git_state === 'new_commit').length);
  }

  async function refresh() {
    let apps;
    try {
      apps = await NoDock.fetchJSON('/api/v1/apps');
    } catch (error) {
      if (error && error.sessionExpired) window.location.reload();
      return;
    }
    if (apps.length !== rows.length || apps.some((app) => !rowByName.has(app.name))) {
      window.location.reload();
      return;
    }
    apps.forEach((app) => update(app, rowByName.get(app.name)));
    updateCounts(apps);
    applyFilters();
  }

  NoDock.poll(refresh, 10000);
})();
