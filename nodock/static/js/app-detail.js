/* App page (app_detail.html): anchor scroll, delete confirmation, version card (lazy Git check), state polling.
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

  // ---- Version card (Apercu): the lazy Git check (/updates) adds the new commits above the version online,
  // sets the title, and counts a new commit in the Deployer badge.
  const versionCard = document.querySelector('[data-version]');
  const timeline = versionCard && versionCard.querySelector('[data-version-timeline]');
  const versionTitle = versionCard && versionCard.querySelector('[data-version-title]');
  const versionSub = versionCard && versionCard.querySelector('[data-version-sub]');
  const versionCta = versionCard && versionCard.querySelector('[data-version-cta]');
  const gitChecked = versionCard && versionCard.querySelector('[data-git-checked]');
  const deployBadge = document.getElementById('deploy-badge');
  const deployBtn = document.getElementById('deploy-btn');
  const basePending = Number(page.dataset.pendingCount || 0);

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

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  // One timeline node, built with textContent only: commit subjects come from the repository.
  function node(title, metaParts, tag) {
    const item = el('li', 'version-node is-commit');
    item.append(el('span', 'node-dot'));
    const main = el('div', 'node-main');
    main.append(el('div', 'node-title', title));
    const meta = el('div', 'node-meta');
    metaParts.filter(Boolean).forEach(([text, mono]) => meta.append(el(mono ? 'code' : 'span', mono ? 'mono' : '', text)));
    main.append(meta);
    item.append(main);
    if (tag) item.append(el('span', 'node-tag', tag));
    return item;
  }

  function commitNodes(result) {
    if (result.rewritten) {
      return [node("L'historique de la branche a change", [['le code sera remplace par la derniere version']], 'nouveau')];
    }
    const nodes = (result.commits || []).map((commit) => node(
      commit.subject || commit.short,
      [[commit.short, true], commit.author && [commit.author], commit.date_label && [commit.date_label]],
      'nouveau',
    ));
    if (result.more) nodes.push(node(`+${result.more} autre${result.more > 1 ? 's' : ''} commit${result.more > 1 ? 's' : ''}`, []));
    if (!nodes.length) {
      const short = (result.remote_commit || '').slice(0, 7);
      nodes.push(node('Nouvelle version sur le depot', [short && [short, true]], 'nouveau'));
    }
    return nodes;
  }

  // The deploy keeps the local nodock.yml: a change of the repository one is shown, with the way to import it.
  function repoConfigNode() {
    const item = node('Le nodock.yml du depot change dans ces commits', [['le deploy garde tes reglages']], 'a verifier');
    item.classList.add('is-repo-config');
    const link = el('a', 'node-link', 'Comparer et importer');
    link.href = `/apps/${encodeURIComponent(appName)}/config/edit?load=repo`;
    item.querySelector('.node-title').append(link);
    return item;
  }

  function newCommitsText(result) {
    const count = result.count;
    if (typeof count !== 'number') return 'Nouveaux commits';
    return count === 1 ? '1 nouveau commit' : `${count} nouveaux commits`;
  }

  function renderUpdates(result) {
    const newCommit = result.state === 'new_commit';
    const settings = versionCard.dataset.settings === '1';
    const branch = result.branch || versionCard.dataset.branch || '';
    timeline.querySelectorAll('.is-commit').forEach((item) => item.remove());
    if (newCommit) {
      const nodes = commitNodes(result);
      if (result.config_changed) nodes.push(repoConfigNode());
      timeline.prepend(...nodes);
    }
    const update = newCommit || settings;
    versionCard.classList.toggle('is-update', update);
    if (versionCta) versionCta.hidden = !update;
    if (versionTitle && versionSub) {
      if (newCommit) {
        versionTitle.textContent = 'Mise a jour disponible';
        versionSub.textContent = `${newCommitsText(result)} sur ${branch}${settings ? ', et tes reglages enregistres.' : '.'}`;
      } else if (settings) {
        versionTitle.textContent = 'Mise a jour disponible';
        versionSub.textContent = 'Tes reglages enregistres ne sont pas encore en ligne.';
      } else if (result.state === 'up_to_date') {
        versionTitle.textContent = 'A jour';
        versionSub.textContent = `La version en ligne est le dernier commit de ${branch}.`;
      } else {
        versionTitle.textContent = 'Version en ligne';
        versionSub.textContent = result.message || 'Verification du depot Git impossible.';
      }
    }
    if (gitChecked) gitChecked.textContent = result.checked_at_label ? `- verifie a ${result.checked_at_label}` : '';
    setDeployBadge(newCommit);
  }

  async function loadUpdates(refresh) {
    if (gitChecked) gitChecked.textContent = '- verification...';
    try {
      renderUpdates(await NoDock.fetchJSON(`${apiBase}/updates${refresh ? '?refresh=1' : ''}`));
    } catch (error) {
      if (error && error.sessionExpired) return;
      renderUpdates({ state: 'error', message: (error && error.message) || 'Verification du depot Git impossible.' });
    }
  }

  if (versionCard && timeline && versionCard.dataset.draft !== '1') {
    const refreshButton = versionCard.querySelector('[data-git-refresh]');
    if (refreshButton) refreshButton.addEventListener('click', () => loadUpdates(true));
    loadUpdates(false);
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
