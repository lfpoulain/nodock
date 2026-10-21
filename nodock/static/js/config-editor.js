/* nodock.yml editor (U4): live validation, honest reformat notice, diff against the saved file, repo file card. */
(function () {
  const NoDock = window.NoDock;
  const root = document.getElementById('config-editor');
  if (!root) return;

  const form = root.querySelector('[data-config-edit-form]');
  const textarea = root.querySelector('[data-config-text]');
  const state = root.querySelector('[data-config-validation-state]');
  const box = root.querySelector('[data-config-validation-box]');
  const warnings = root.querySelector('[data-config-warning-list]');
  const reformat = root.querySelector('[data-config-reformat]');
  const diff = root.querySelector('[data-config-diff]');
  const normalizeButton = root.querySelector('[data-normalize-config]');
  let latestNormalized = '';
  let timer = null;
  let controller = null;

  function setState(label, kind, message) {
    state.textContent = label;
    box.className = `config-validation-box ${kind}`;
    box.textContent = message;
  }

  function render(payload) {
    warnings.replaceChildren();
    reformat.classList.add('hidden');
    if (!payload.ok) {
      const where = payload.line ? ` (ligne ${payload.line})` : '';
      setState('invalide', 'invalid', `${payload.error || 'YAML invalide.'}${where}`);
      diff.textContent = 'Validation impossible tant que le YAML est invalide.';
      latestNormalized = '';
      return;
    }
    latestNormalized = payload.normalized_yaml || '';
    setState('valide', 'valid', 'YAML valide.');
    (payload.warnings || []).forEach((message) => {
      const item = document.createElement('div');
      item.className = 'form-warn';
      item.textContent = message;
      warnings.append(item);
    });
    // Saving rewrites the file from the parsed values: say so when the typed text would change.
    reformat.classList.toggle('hidden', latestNormalized.trim() === textarea.value.trim());
    diff.textContent = payload.diff_saved || payload.diff || 'Aucun changement.';
  }

  async function validate() {
    if (controller) controller.abort();
    controller = new AbortController();
    state.textContent = 'verification...';
    try {
      const response = await fetch(root.dataset.validateUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'x-csrf-token': NoDock.csrf() },
        body: JSON.stringify({ nodock_config_text: textarea.value }),
        signal: controller.signal,
      });
      if (response.redirected || response.status === 401 || response.status === 403) {
        setState('invalide', 'invalid', 'Session expiree : recharge la page (copie ton texte avant).');
        return;
      }
      if (!response.ok) {
        setState('invalide', 'invalid', `Verification indisponible (erreur ${response.status}).`);
        return;
      }
      render(await response.json());
    } catch (error) {
      if (error.name === 'AbortError') return;
      setState('invalide', 'invalid', 'Verification indisponible.');
    }
  }

  textarea.addEventListener('input', () => {
    state.textContent = 'modifie';
    window.clearTimeout(timer);
    timer = window.setTimeout(validate, 350);
  });
  normalizeButton?.addEventListener('click', () => {
    if (!latestNormalized) return;
    textarea.value = latestNormalized;
    form.dataset.dirty = '1';
    validate();
  });

  // nodock.yml of the repository: read without cloning; "Copier dans l'editeur" never overwrites silently.
  async function loadRepoCard() {
    const card = root.querySelector('[data-repo-config-card]');
    if (!card) return;
    const status = card.querySelector('[data-repo-config-status]');
    const ref = card.querySelector('[data-repo-config-ref]');
    const actions = card.querySelector('[data-repo-config-actions]');
    const details = card.querySelector('[data-repo-config-details]');
    try {
      const info = await NoDock.fetchJSON(root.dataset.repoConfigUrl);
      if (info.state === 'found') {
        ref.textContent = info.ref;
        status.textContent = `Trouve sur ${info.ref}.`;
      } else if (info.state === 'absent') {
        status.textContent = 'absent : le depot ne contient pas de nodock.yml.';
      } else if (info.fallback === 'deployed') {
        ref.textContent = info.ref;
        status.textContent = `${info.ref} (depot illisible sans clone).`;
      } else {
        status.textContent = 'Depot illisible sans clone : impossible de lire son nodock.yml.';
      }
      if (info.text) {
        actions.classList.remove('hidden');
        details.classList.remove('hidden');
        details.querySelector('code').textContent = info.text;
        card.querySelector('[data-repo-config-copy]').addEventListener('click', () => {
          if (form.dataset.dirty === '1' && !window.confirm("Remplacer le texte de l'editeur ?")) return;
          textarea.value = info.text;
          form.dataset.dirty = '1';
          validate();
        });
      }
    } catch (error) {
      status.textContent = error && error.sessionExpired ? 'Session expiree : recharge la page.' : 'Lecture du depot impossible pour le moment.';
    }
  }

  validate();
  loadRepoCard();
})();
