/* App page (app_detail.html): anchor scroll, delete confirmation, lazy Git status, state polling.
 * Jinja values come from data-* attributes of #app-page: data-app, data-scroll-to,
 * data-pending-count and data-state (JSON: display_status, active_job_id, has_changes, last_deploy_status). */
(function () {
  const page = document.getElementById('app-page');
  if (!page || !window.NoDock) return;
  const NoDock = window.NoDock;
  const appName = page.dataset.app || '';
  const apiBase = `/api/v1/apps/${encodeURIComponent(appName)}`;

  // ---- Tabs are links: the server renders only the active panel (?tab=, legacy names included).
  // The newest error lines of a crashed app are the ones that matter: show the end of the stderr tail.
  const stderrTail = document.getElementById('stderr-tail');
  if (stderrTail) stderrTail.scrollTop = stderrTail.scrollHeight;

  const anchor = page.dataset.scrollTo || decodeURIComponent(window.location.hash.replace(/^#/, ''));
  if (anchor && !anchor.startsWith('panel-')) {
    const target = document.getElementById(anchor);
    if (target) window.requestAnimationFrame(() => target.scrollIntoView({ block: 'start' }));
  }

  // ---- Delete confirmation: the button unlocks when the app name is typed.
  const confirmName = document.getElementById('confirm-name');
  const deleteBtn = document.getElementById('delete-btn');
  if (confirmName && deleteBtn) {
    confirmName.addEventListener('input', () => {
      deleteBtn.disabled = confirmName.value !== appName;
    });
  }

  // ---- Depot Git card (lazy ls-remote) and the Deployer badge.
  const gitCard = document.getElementById('card-git');
  const gitCommit = gitCard && gitCard.querySelector('[data-git-commit]');
  const gitChip = gitCard && gitCard.querySelector('[data-git-chip]');
  const gitChecked = gitCard && gitCard.querySelector('[data-git-checked]');
  const deployBadge = document.getElementById('deploy-badge');
  const deployBtn = document.getElementById('deploy-btn');
  const basePending = Number(page.dataset.pendingCount || 0);
  const GIT_STATES = {
    up_to_date: ['ok', 'A jour'],
    new_commit: ['new', 'Nouveau commit disponible'],
    unknown: ['muted', 'Commit deploye inconnu'],
    error: ['pending', 'Verification impossible'],
  };

  function setDeployBadge(newCommit) {
    if (!deployBadge || !deployBtn) return;
    const total = basePending + (newCommit ? 1 : 0);
    deployBadge.textContent = String(total);
    deployBadge.classList.toggle('hidden', total === 0);
    const parts = [];
    if (newCommit) parts.push('1 nouveau commit');
    if (basePending) parts.push(`${basePending} ${basePending === 1 ? 'modification' : 'modifications'} en attente`);
    const text = parts.length ? `Deployer (${parts.join(', ')})` : 'Deployer';
    deployBtn.setAttribute('aria-label', text);
    deployBtn.title = text;
  }

  function checkedLabel(result) {
    if (result.checked_at_label) return result.checked_at_label;
    let when = result.checked_at;
    if (typeof when === 'number' && when < 1e12) when *= 1000;
    const date = when ? new Date(when) : new Date();
    return Number.isNaN(date.getTime()) ? '' : date.toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
  }

  function renderGit(result) {
    const [kind, label] = GIT_STATES[result.state] || GIT_STATES.error;
    if (gitCommit) {
      gitCommit.textContent = result.remote_commit ? result.remote_commit.slice(0, 7) : '-';
      gitCommit.title = result.remote_commit || '';
    }
    if (gitChip) {
      const chip = document.createElement('span');
      chip.className = `chip chip-${kind}`;
      chip.textContent = label;
      if (result.message) chip.title = result.message;
      gitChip.replaceChildren(chip);
    }
    if (gitChecked) gitChecked.textContent = `verifie a ${checkedLabel(result)}`;
    // Compact overview (nothing pending): a new commit is something to deploy after all.
    const newCommit = result.state === 'new_commit';
    page.querySelectorAll('[data-git-recap]').forEach((link) => { link.hidden = !newCommit; });
    page.querySelectorAll('[data-same-chip]').forEach((chip) => { chip.hidden = newCommit; });
    setDeployBadge(newCommit);
  }

  async function loadGit(refresh) {
    if (!gitCommit) return;
    gitCommit.textContent = 'verification...';
    try {
      renderGit(await NoDock.fetchJSON(`${apiBase}/git-status${refresh ? '?refresh=1' : ''}`));
    } catch (error) {
      if (error && error.sessionExpired) return;
      renderGit({ state: 'error', message: (error && error.message) || 'Verification impossible.' });
    }
  }

  if (gitCommit) {
    const refreshButton = gitCard.querySelector('[data-git-refresh]');
    if (refreshButton) refreshButton.addEventListener('click', () => loadGit(true));
    loadGit(false);
  }

  // ---- State polling: reload when the app changed, unless a form holds unsaved input.
  let rendered = {};
  try {
    rendered = JSON.parse(page.dataset.state || '{}');
  } catch (_) { /* no baseline: nothing to compare */ }
  const strip = document.getElementById('reload-strip');
  const reloadButton = document.getElementById('reload-btn');
  if (reloadButton) reloadButton.addEventListener('click', () => window.location.reload());
  const norm = (value) => (value === undefined ? null : value);

  async function refreshDetail() {
    let data;
    try {
      data = await NoDock.fetchJSON(apiBase);
    } catch (error) {
      if (error && error.sessionExpired) window.location.reload();
      return;
    }
    const changed = ['display_status', 'active_job_id', 'has_changes', 'last_deploy_status']
      .some((key) => norm(data[key]) !== norm(rendered[key]));
    if (!changed) return;
    if (NoDock.isDirty()) {
      if (strip) strip.classList.remove('hidden');
      return;
    }
    window.location.reload();
  }

  NoDock.poll(refreshDetail, 5000);
})();
