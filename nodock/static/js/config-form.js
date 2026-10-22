/* App page scripts of the edit tabs (U4): Configuration form, repo nodock.yml card and the Fichiers keep form. */
(function () {
  const NoDock = window.NoDock;
  const form = document.getElementById('config-form');

  // --- Configuration form -----------------------------------------------------------------------
  function initConfigForm() {
    if (!form) return;
    const installCommand = document.getElementById('settings-install-command');
    const packageManager = document.getElementById('settings-package-manager');
    const packageManagerField = document.getElementById('settings-package-manager-field');
    const packageManagerHint = document.getElementById('settings-package-manager-hint');
    const versionSelect = document.getElementById('settings-runtime-version');
    const versionLabel = form.querySelector('[data-version-label]');
    const segment = form.querySelector('[data-runtime-seg]');
    const versionData = JSON.parse(form.dataset.runtimeVersions || '{}');
    const managerData = JSON.parse(form.dataset.packageManagers || '{}');
    const versionLabels = { node: 'Version Node', python: 'Version Python' };

    function syncPackageManagerMode() {
      if (!installCommand || !packageManager) return;
      const manualInstall = installCommand.value.trim().length > 0;
      packageManager.disabled = manualInstall;
      packageManagerField?.classList.toggle('field-disabled', manualInstall);
      if (packageManagerHint) {
        packageManagerHint.textContent = manualInstall
          ? "Ignore : une commande d'installation est renseignee."
          : "Utilise tant que la commande d'installation est vide.";
      }
    }

    function fillSelect(select, entries, current) {
      select.replaceChildren();
      entries.forEach(([value, label]) => {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = label;
        select.append(option);
      });
      select.value = entries.some(([value]) => value === current) ? current : entries[0][0];
    }

    function syncRuntime() {
      const checked = segment?.querySelector('input:checked');
      const runtime = checked ? checked.value : 'auto';
      segment?.querySelectorAll('label').forEach((label) => {
        label.classList.toggle('active', label.querySelector('input')?.checked === true);
      });
      if (versionSelect) {
        const kind = runtime === 'node' ? 'node' : 'python';
        const data = versionData[kind] || { options: [], auto: 'Auto' };
        const wanted = versionSelect.dataset.kind === kind || !versionSelect.dataset.kind ? versionSelect.value : '';
        fillSelect(versionSelect, [['', data.auto], ...data.options.map((item) => [item.value, item.label])], wanted);
        versionSelect.dataset.kind = kind;
        if (versionLabel) versionLabel.textContent = versionLabels[runtime] || 'Version';
      }
      if (packageManager) {
        const allowed = managerData[runtime] || managerData.auto || [];
        const current = packageManager.value;
        fillSelect(packageManager, [['', 'Auto'], ...allowed.map((value) => [value, value])], current);
      }
    }

    installCommand?.addEventListener('input', syncPackageManagerMode);
    segment?.addEventListener('change', () => {
      syncRuntime();
      form.dataset.dirty = '1';
    });
    syncPackageManagerMode();
    if (versionSelect) versionSelect.dataset.kind = form.querySelector('[data-runtime-seg] input:checked')?.value === 'node' ? 'node' : 'python';

    const branch = document.getElementById('settings-source-branch');
    const urlInput = document.getElementById('settings-source-url');
    const datalist = document.getElementById('settings-branch-list');
    let branchesFor = '';
    branch?.addEventListener('focus', async () => {
      const url = (urlInput?.value || '').trim();
      if (!url || !datalist || branchesFor === url) return;
      branchesFor = url;
      try {
        const data = await NoDock.fetchJSON(`${form.dataset.branchesUrl}?source_url=${encodeURIComponent(url)}`, {
          headers: { Accept: 'application/json', 'x-csrf-token': NoDock.csrf() },
        });
        datalist.replaceChildren(...(data.branches || []).map((name) => {
          const option = document.createElement('option');
          option.value = name;
          return option;
        }));
      } catch (_) {
        branchesFor = ''; // the field stays usable by typing
      }
    });

    // The sticky save bar says whether something is waiting to be saved (same events as the dirty guard).
    const status = form.querySelector('[data-dirty-status]');
    if (status) {
      const bar = status.parentElement;
      const show = (dirty) => {
        status.textContent = dirty ? status.dataset.dirty : status.dataset.clean;
        bar.classList.toggle('is-dirty', dirty);
      };
      form.addEventListener('input', () => show(true));
      form.addEventListener('change', () => show(true));
      form.addEventListener('reset', () => show(false));
    }
  }

  // --- nodock.yml of the repository (card of the Configuration tab) -------------------------------
  async function initRepoConfigCard() {
    const card = document.getElementById('repo-config-card');
    if (!card) return;
    const text = card.querySelector('[data-repo-config-text]');
    const action = card.querySelector('[data-repo-config-import]');
    const show = (message, importable) => {
      text.textContent = message;
      action.classList.toggle('hidden', !importable);
      if (importable) action.href = card.dataset.importUrl;
    };
    try {
      const info = await NoDock.fetchJSON(card.dataset.repoConfigUrl);
      if (info.state === 'found') {
        if (info.error) show(`nodock.yml du depot illisible : ${info.error}`, false);
        else if (info.differs) show(`Trouve sur ${info.ref}. Il differe du prochain deploy.`, true);
        else show('Identique au prochain deploy.', false);
      } else if (info.state === 'absent') {
        show('Le depot ne contient pas de nodock.yml : NoDock utilise la detection automatique.', false);
      } else if (info.fallback === 'deployed') {
        show(`Depot illisible sans clone : version du ${info.ref}.`, true);
      } else {
        show('Depot illisible sans clone : impossible de verifier son nodock.yml.', false);
      }
    } catch (error) {
      show(error && error.sessionExpired ? 'Session expiree : recharge la page.' : 'Lecture du depot impossible pour le moment.', false);
    }
  }

  // --- Fichiers tab: the free-text keep form names the path in its confirmation ------------------
  function initKeepForm() {
    document.querySelectorAll('form[data-keep-form]').forEach((keepForm) => {
      keepForm.addEventListener('submit', () => {
        const path = (keepForm.querySelector('input[name="path"]')?.value || '').trim();
        keepForm.dataset.confirm = (keepForm.dataset.confirmTemplate || '').replace('__PATH__', path);
      });
    });
  }

  NoDock.initStartProcessList(document);
  initConfigForm();
  initKeepForm();
  initRepoConfigCard();
})();
