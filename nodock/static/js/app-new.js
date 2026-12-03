/* New app page: paste a Git URL, read the repository without cloning, show what NoDock will run.
   Detected values are only displayed (and posted for the start command): "auto" stays "auto". */
(() => {
  const root = document.getElementById('new-app');
  const form = document.getElementById('new-app-form');
  if (!root || !form) return;
  const $ = (id) => document.getElementById(id);
  const urlInput = $('source-url');
  const nameInput = $('name');
  const branchInput = $('source-branch');
  const branchList = $('branch-options');
  const versionSelect = $('runtime-version');
  const startInput = $('start-command');
  const portInput = $('port');
  const ignorePort = $('ignore-repo-port');
  const installInput = $('install-command');
  const buildInput = $('build-command');
  const migrateInput = $('migrate-command');
  const runModeSelect = $('run-mode');
  const cronInput = $('cron');
  const runModeHint = $('run-mode-hint');
  const advanced = $('advanced-options');
  const pmInput = $('package-manager');
  const startList = form.querySelector('[data-start-process-list]');
  const statusLine = $('detect-status');
  const launchCard = $('launch-card');
  const csrf = form.querySelector('input[name="csrf_token"]').value;
  const radios = Array.from(form.querySelectorAll('input[name="runtime_type"]'));
  const staticStart = root.dataset.staticStart || '.';
  const LANG = { python: 'Python', node: 'Node', static: 'Site statique' };
  const rows = {};
  for (const el of form.querySelectorAll('[data-row]')) {
    rows[el.dataset.row] = {
      view: el.querySelector('[data-view]'), chip: el.querySelector('[data-chip]'), pill: el.querySelector('[data-pill]'),
      edit: el.querySelector('[data-edit]'), toggle: el.querySelector('[data-toggle]'),
    };
  }

  let detected = null;
  let defaultBranch = '';
  let revision = 0;
  let timer = null;
  let lastUrl = '';
  const touched = {};

  const selectedRuntime = () => (radios.find((r) => r.checked) || {}).value || 'auto';
  const slugFromUrl = (value) => (value.trim().replace(/\/$/, '').split('/').pop() || '')
    .replace(/\.git$/i, '').toLowerCase().replace(/[^a-z0-9-]+/g, '-').replace(/^-+|-+$/g, '');

  function readTouched() {
    touched.name = Boolean(nameInput.value);
    touched.branch = Boolean(branchInput.value);
    touched.runtime = selectedRuntime() !== 'auto';
    touched.version = Boolean(versionSelect.value);
    touched.port = Boolean(portInput.value);
    touched.start = Boolean(startInput.value);
    touched.runMode = Boolean(runModeSelect.value);
  }

  const RUN_MODE_HINT = runModeHint ? runModeHint.textContent : '';
  /* "Type d'execution": the repository's nodock.yml wins, else a one-shot script is suggested (never forced:
     the field stays editable and the advanced options open so the choice is visible). */
  function renderRunMode() {
    if (!runModeSelect) return;
    const mode = detected && !touched.runMode ? (detected.run_mode || '') : null;
    if (mode !== null) {
      runModeSelect.value = mode;
      cronInput.value = mode === 'cron' ? (detected.cron || '') : '';
      NoDock.initRunModeField(form);
    }
    const fromRepo = detected?.sources?.run_mode === 'nodock.yml';
    if (mode && runModeSelect.value === mode) {
      advanced.open = true;
      runModeHint.textContent = fromRepo
        ? 'Defini par le nodock.yml du depot.'
        : "Suggestion : ce script ne lance pas de serveur et semble se terminer seul. Choisis Service si c'est un bot ou une boucle sans fin.";
    } else {
      runModeHint.textContent = RUN_MODE_HINT;
    }
  }

  function setChip(chip, text, kind) {
    if (!chip) return;
    chip.textContent = text || '';
    chip.className = `chip chip-${kind || 'muted'}${text ? '' : ' hidden'}`;
  }

  function sourceChip(chip, key, source) {
    if (source === 'touched') return setChip(chip, 'choisi par toi', 'muted');
    if (source === 'nodock.yml') return setChip(chip, 'nodock.yml du depot', 'muted');
    if (source === 'detection') {
      const file = (detected?.marker_files || [])[0];
      return setChip(chip, file ? `detecte (${file})` : 'detecte', 'muted');
    }
    return setChip(chip, 'par defaut', 'muted');
  }

  function setStatus(kind, text) {
    statusLine.className = kind === 'ok' ? 'form-success' : kind === 'error' ? 'form-error' : 'muted';
    statusLine.textContent = text;
  }

  async function gitApi(path, params) {
    const response = await fetch(`${path}?${new URLSearchParams(params)}`, { headers: { 'x-csrf-token': csrf } });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || 'Lecture impossible.');
    return data;
  }

  function effectiveType() {
    const chosen = selectedRuntime();
    return chosen !== 'auto' ? chosen : (detected?.runtime_type || '');
  }

  function familyOf(type) { return type === 'node' ? 'node' : 'python'; }

  function syncVersionOptions() {
    const type = effectiveType();
    const family = familyOf(type);
    for (const el of versionSelect.querySelectorAll('optgroup[data-runtime], option[data-runtime]')) {
      el.hidden = el.dataset.runtime !== family;
      if (el.tagName === 'OPTGROUP') el.disabled = el.hidden;
      else el.disabled = el.hidden || !el.value;
    }
    const current = versionSelect.selectedOptions[0];
    if (current && current.dataset.runtime && current.dataset.runtime !== family) {
      versionSelect.value = '';
      touched.version = false;
    }
    const label = type === 'static' ? 'Python utilise pour servir les fichiers' : `Version ${LANG[family]}`;
    $('runtime-version-label').textContent = label;
    return family;
  }

  function defaultVersion(family) {
    const option = Array.from(versionSelect.options).find((o) => o.dataset.runtime === family && o.dataset.default === '1');
    return option ? option.value : '';
  }

  function renderRuntime() {
    const row = rows.runtime;
    const type = effectiveType();
    const family = syncVersionOptions();
    const explicit = versionSelect.value;
    const note = $('runtime-install-note');
    row.pill.className = type ? `rt-pill rt-${type}` : 'rt-pill hidden';
    row.pill.textContent = LANG[type] || '';
    let text;
    note.classList.add('hidden');
    if (explicit) {
      text = `${LANG[family]} ${explicit}`;
    } else if (!type) {
      text = detected ? 'Auto (detecte au deploy)' : 'Auto';
    } else {
      const version = defaultVersion(family);
      text = version ? `Auto (${LANG[family]} ${version})` : 'Auto';
      if (!version) {
        note.textContent = `Auto : ${LANG[family]} (version recommandee) sera installe au premier deploy`;
        note.classList.remove('hidden');
      }
    }
    const repoVersion = detected?.sources?.runtime_version === 'nodock.yml' && !explicit ? detected.runtime_version : '';
    if (repoVersion) text = `${LANG[family]} ${repoVersion}`;
    row.view.textContent = text;
    if (touched.runtime || touched.version) sourceChip(row.chip, 'runtime', 'touched');
    else sourceChip(row.chip, 'runtime', repoVersion ? 'nodock.yml' : (detected?.sources?.runtime_type || ''));
  }

  function renderStart() {
    const row = rows.start;
    const typed = startInput.value.trim();
    const fallback = !typed && effectiveType() === 'static' ? staticStart : '';
    const text = typed || fallback;
    row.view.textContent = text || 'introuvable';
    if (text) {
      sourceChip(row.chip, 'start', touched.start ? 'touched' : (fallback ? 'default' : (detected?.sources?.start_command || '')));
      return;
    }
    if (detected) {
      setChip(row.chip, 'introuvable', 'pending');
      row.view.textContent = '-';
      row.edit.classList.remove('hidden');
    } else {
      row.view.textContent = '-';
      setChip(row.chip, '', 'muted');
    }
  }

  function renderPort() {
    const row = rows.port;
    const repoPort = detected?.sources?.port === 'nodock.yml' ? detected.port : null;
    $('ignore-port-row').classList.toggle('hidden', !repoPort);
    const typed = portInput.value.trim();
    if (typed) {
      row.view.textContent = typed;
      sourceChip(row.chip, 'port', 'touched');
    } else if (repoPort && !ignorePort.checked) {
      row.view.textContent = String(repoPort);
      sourceChip(row.chip, 'port', 'nodock.yml');
    } else {
      row.view.textContent = 'Automatique (choisi au deploy)';
      setChip(row.chip, '', 'muted');
    }
  }

  function renderBranch() {
    const row = rows.branch;
    const explicit = branchInput.value.trim();
    row.view.textContent = explicit || defaultBranch || detected?.source_branch || '-';
    setChip(row.chip, explicit ? 'choisi par toi' : 'par defaut du depot', 'muted');
  }

  function renderRepoInfo() {
    const env = $('env-view');
    const config = $('repo-config-view');
    config.replaceChildren();
    const info = detected?.env_example;
    if (!detected) {
      env.textContent = '-';
      config.textContent = '-';
      return;
    }
    if (!detected.readable) env.textContent = 'Lecture impossible avant le premier deploy.';
    else if (info?.found) env.textContent = `.env.example trouve : ${info.count} variable${info.count > 1 ? 's' : ''} (${info.empty} a remplir)`;
    else env.textContent = 'Aucun .env.example';
    const chip = document.createElement('span');
    if (!detected.readable) {
      chip.className = 'chip chip-pending';
      chip.style.whiteSpace = 'normal';
      chip.textContent = 'Impossible a verifier sans cloner (depot prive ou SSH) : la detection se fera au premier deploy.';
    } else if (detected.repo_config?.found) {
      chip.className = 'chip chip-ok';
      chip.style.whiteSpace = 'normal';
      chip.textContent = 'Trouve dans le depot : ses reglages sont utilises.';
    } else {
      chip.className = 'muted';
      chip.textContent = 'Absent : NoDock utilise la detection.';
    }
    config.append(chip);
    const warnings = $('detect-warnings');
    const lines = (detected.warnings || []).map((w) => `Attention : ${w}`);
    warnings.textContent = lines.join('\n');
    warnings.classList.toggle('hidden', !lines.length);
    installInput.placeholder = detected.install_command || 'Automatique';
  }

  function render() {
    renderBranch();
    renderRuntime();
    renderStart();
    renderPort();
    renderRunMode();
    renderRepoInfo();
  }

  function applyDetection() {
    if (!detected) return;
    if (!touched.name && !nameInput.value) nameInput.value = slugFromUrl(urlInput.value);
    if (!touched.start) startInput.value = detected.start_command || '';
    render();
  }

  async function detect() {
    clearTimeout(timer);
    const url = urlInput.value.trim();
    if (!url) return;
    const seq = ++revision;
    lastUrl = url;
    launchCard.classList.remove('hidden');
    if (!touched.name) nameInput.value = slugFromUrl(url);
    setStatus('idle', 'Lecture du depot sans le cloner...');
    $('submit-btn').textContent = 'Detection en cours...';
    try {
      const branches = await gitApi('/api/v1/git/branches', { source_url: url });
      if (seq !== revision) return;
      defaultBranch = branches.default_branch || '';
      branchList.replaceChildren(...(branches.branches || []).map((b) => Object.assign(document.createElement('option'), { value: b })));
      const branch = branchInput.value.trim() || defaultBranch;
      const chosen = selectedRuntime();
      detected = await gitApi('/api/v1/git/runtime', {
        source_url: url,
        source_branch: branch,
        runtime_type: touched.runtime && chosen !== 'auto' ? chosen : '',
      });
      if (seq !== revision) return;
      setStatus('ok', `Depot lu : branche ${detected.source_branch || branch || defaultBranch || '?'}.`);
      if (detected.source_branch && !defaultBranch) defaultBranch = detected.source_branch;
      applyDetection();
    } catch (error) {
      if (seq !== revision) return;
      setStatus('error', `Depot introuvable ou inaccessible : ${error.message}`);
    } finally {
      if (seq === revision) $('submit-btn').textContent = 'Continuer';
    }
  }

  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(detect, 400);
  }

  function clearProcesses() { startList.replaceChildren(); }

  function resetForNewUrl() {
    revision++;
    clearTimeout(timer);
    detected = null;
    defaultBranch = '';
    for (const key of Object.keys(touched)) touched[key] = false;
    clearProcesses();
    for (const input of [branchInput, startInput, portInput, installInput, buildInput, migrateInput, pmInput]) input.value = '';
    runModeSelect.value = '';
    cronInput.value = '';
    NoDock.initRunModeField(form);
    ignorePort.checked = false;
    radios.find((r) => r.value === 'auto').checked = true;
    versionSelect.value = '';
    nameInput.value = slugFromUrl(urlInput.value);
    branchList.replaceChildren();
    for (const row of Object.values(rows)) row.edit.classList.add('hidden');
    setStatus('idle', 'La detection demarre des que l\'URL est collee.');
    render();
  }

  urlInput.addEventListener('input', () => {
    resetForNewUrl();
    if (!urlInput.value.trim()) launchCard.classList.add('hidden');
  });
  urlInput.addEventListener('paste', schedule);

  // Repositories of the connected GitHub account: picking one fills the URL and starts the detection.
  const githubBox = $('github-repos');
  const githubSelect = $('github-repo-select');
  if (githubBox && githubSelect) {
    fetch(githubBox.dataset.url)
      .then((response) => response.json())
      .then((data) => {
        const repos = data.repositories || [];
        if (!repos.length) return;
        for (const repo of repos) {
          const option = document.createElement('option');
          option.value = repo.clone_url;
          option.textContent = repo.full_name + (repo.private ? ' (prive)' : '');
          githubSelect.append(option);
        }
        githubBox.classList.remove('hidden');
      })
      .catch(() => {});
    githubSelect.addEventListener('change', () => {
      if (!githubSelect.value) return;
      urlInput.value = githubSelect.value;
      urlInput.dispatchEvent(new Event('input'));
      schedule();
    });
  }
  urlInput.addEventListener('blur', () => { if (urlInput.value.trim() && urlInput.value.trim() !== lastUrl) schedule(); });
  urlInput.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter') return;
    event.preventDefault();
    schedule();
  });
  $('detect-btn').addEventListener('click', () => { lastUrl = ''; detect(); });

  nameInput.addEventListener('input', () => { touched.name = Boolean(nameInput.value); });
  branchInput.addEventListener('change', () => { touched.branch = Boolean(branchInput.value.trim()); renderBranch(); if (urlInput.value.trim()) detect(); });
  radios.forEach((radio) => radio.addEventListener('change', () => {
    touched.runtime = selectedRuntime() !== 'auto';
    renderRuntime();
    renderStart();
    if (urlInput.value.trim() && lastUrl) detect();
  }));
  versionSelect.addEventListener('change', () => { touched.version = Boolean(versionSelect.value); renderRuntime(); });
  startInput.addEventListener('input', () => { touched.start = Boolean(startInput.value.trim()); renderStart(); });
  portInput.addEventListener('input', () => { touched.port = Boolean(portInput.value.trim()); renderPort(); });
  ignorePort.addEventListener('change', renderPort);
  runModeSelect.addEventListener('change', () => { touched.runMode = Boolean(runModeSelect.value); renderRunMode(); });
  for (const [key, row] of Object.entries(rows)) {
    row.toggle.addEventListener('click', () => {
      row.edit.classList.toggle('hidden');
      if (!row.edit.classList.contains('hidden')) row.edit.querySelector('input:not([type=radio]), textarea, select')?.focus();
    });
  }

  const subdomain = $('subdomain');
  function updateSubdomainHint() {
    const hint = $('subdomain-hint');
    if (!subdomain || !hint) return;
    const label = subdomain.value.trim() || nameInput.value.trim() || '<nom>';
    const template = root.dataset.urlPattern || '';
    hint.textContent = `Adresse : ${template.replace('{subdomain}', label)}`;
  }
  subdomain?.addEventListener('input', updateSubdomainHint);
  nameInput.addEventListener('input', updateSubdomainHint);

  form.addEventListener('submit', (event) => {
    if (launchCard.classList.contains('hidden')) {
      // Nothing was read yet: show the card (name must be visible to be validated) and detect first.
      event.preventDefault();
      event.stopImmediatePropagation();
      detect();
    }
  }, true);

  /* Re-render after a server-side error: keep every submitted value, re-read the repository. */
  readTouched();
  updateSubdomainHint();
  render();
  if (urlInput.value.trim()) detect();
})();
