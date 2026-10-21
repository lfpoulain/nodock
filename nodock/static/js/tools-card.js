/* Outils (aqua) card of the Configuration tab: registry details of the rows, version choice, guided add and "Tester". */
(function () {
  const NoDock = window.NoDock;
  const card = document.getElementById('tools');
  if (!card || !card.hasAttribute('data-tools-card') || !NoDock) return;
  const urls = {
    info: card.dataset.infoUrl,
    search: card.dataset.searchUrl,
    versions: card.dataset.versionsUrl,
    test: card.dataset.testUrl,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function errorMessage(error, fallback) {
    if (error && error.sessionExpired) return 'Session expiree : recharge la page.';
    return (error && error.message) || fallback;
  }

  function commandCodes(commands) {
    const fragment = document.createDocumentFragment();
    commands.forEach((command) => {
      fragment.append(el('code', 'code-inline', command), document.createTextNode(' '));
    });
    return fragment;
  }

  // --- Registry details (description, commands) of rows the server could not describe from its cache ----
  async function hydrateInfo() {
    const pending = [...card.querySelectorAll('[data-needs-info]')];
    const names = [...new Set(pending.map((node) => node.dataset.package).filter(Boolean))].slice(0, 20);
    if (!names.length) return;
    let info = {};
    try {
      const data = await NoDock.fetchJSON(`${urls.info}?names=${encodeURIComponent(names.join(','))}`);
      info = data.info || {};
    } catch (_) {
      return; // the rows stay usable without their description
    }
    pending.forEach((node) => {
      const details = info[node.dataset.package];
      if (!details) return;
      node.removeAttribute('data-needs-info');
      const description = node.querySelector('[data-tool-desc]');
      if (description && details.description) description.textContent = details.description;
      const commands = node.querySelector('[data-tool-commands]');
      if (commands && (details.commands || []).length) commands.replaceChildren(commandCodes(details.commands));
    });
  }

  // --- Version choice of a row: recent GitHub tags, or a typed version when GitHub is unreachable ----------
  function fillVersions(select, input, hint, current, data, error) {
    if (data) {
      const tags = data.versions.includes(current) || !current ? data.versions : [current, ...data.versions];
      select.replaceChildren(...tags.map((tag) => {
        const option = el('option', '', tag === data.latest ? `${tag} (derniere)` : tag);
        option.value = tag;
        return option;
      }));
      select.value = current && tags.includes(current) ? current : tags[0];
      select.classList.remove('hidden');
      select.disabled = false;
      input.classList.add('hidden');
      input.disabled = true;
      hint.textContent = 'Versions recentes publiees sur GitHub.';
      return;
    }
    select.classList.add('hidden');
    select.disabled = true;
    input.classList.remove('hidden');
    input.disabled = false;
    input.value = current || '';
    hint.textContent = `${error} Saisis la version a la main (ex. v1.2.3).`;
  }

  async function openVersionForm(row, toggle) {
    const form = row.querySelector('[data-tool-version-form]');
    if (!form) return;
    const open = form.classList.contains('hidden');
    form.classList.toggle('hidden', !open);
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (!open || form.dataset.loaded === '1') return;
    form.dataset.loaded = '1';
    const select = form.querySelector('[data-version-select]');
    const input = form.querySelector('[data-version-input]');
    const hint = form.querySelector('[data-version-hint]');
    try {
      const data = await NoDock.fetchJSON(`${urls.versions}?name=${encodeURIComponent(row.dataset.package)}`);
      fillVersions(select, input, hint, select.dataset.current || '', data, '');
    } catch (error) {
      fillVersions(select, input, hint, select.dataset.current || '', null, errorMessage(error, 'Versions illisibles.'));
      form.dataset.loaded = '';
    }
  }

  // --- "Tester": <command> --version with the deployed tools environment ---------------------------------
  async function testTool(row, button) {
    const result = row.querySelector('[data-tool-test-result]');
    result.classList.remove('hidden', 'is-ok', 'is-fail');
    result.textContent = 'Test en cours...';
    button.disabled = true;
    try {
      const data = await NoDock.fetchJSON(urls.test, {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'x-csrf-token': NoDock.csrf() },
        body: JSON.stringify({ package: row.dataset.package }),
      });
      if (data.ok) {
        result.classList.add('is-ok');
        result.textContent = `${data.command} ${data.flag} : ${data.output}`;
      } else {
        result.classList.add('is-fail');
        result.textContent = `${data.command ? `${data.command} : ` : ''}${data.error || 'echec'}`;
      }
    } catch (error) {
      result.classList.add('is-fail');
      result.textContent = errorMessage(error, 'Test impossible pour le moment.');
    } finally {
      button.disabled = false;
    }
  }

  card.addEventListener('click', (event) => {
    const toggle = event.target.closest('[data-tool-version-toggle]');
    if (toggle) {
      openVersionForm(toggle.closest('[data-tool-row]'), toggle);
      return;
    }
    const test = event.target.closest('[data-tool-test]');
    if (test) testTool(test.closest('[data-tool-row]'), test);
  });

  // --- Guided add: search the registry (3+ characters), pick a package, pin its latest tag ----------------
  function initAdd() {
    const root = card.querySelector('[data-tool-add]');
    const search = root && root.querySelector('[data-tool-search]');
    const results = root && root.querySelector('[data-tool-results]');
    const form = root && root.querySelector('[data-tool-add-form]');
    if (!search || !results || !form) return;
    const nameField = form.querySelector('[data-add-name]');
    const title = form.querySelector('[data-add-title]');
    const select = form.querySelector('[data-add-select]');
    const input = form.querySelector('[data-add-input]');
    const note = form.querySelector('[data-add-note]');
    const submit = form.querySelector('[data-add-submit]');
    const namePattern = /^[A-Za-z0-9_.-]+(\/[A-Za-z0-9_.-]+)+$/;
    let timer = null;
    let controller = null;

    function hideResults() {
      results.classList.add('hidden');
      results.replaceChildren();
    }

    function resetForm() {
      form.classList.add('hidden');
      nameField.value = '';
    }

    async function choose(name) {
      hideResults();
      search.value = '';
      nameField.value = name;
      title.textContent = name;
      form.classList.remove('hidden');
      submit.disabled = true;
      select.replaceChildren();
      note.textContent = 'Recherche de la derniere version...';
      try {
        const data = await NoDock.fetchJSON(`${urls.versions}?name=${encodeURIComponent(name)}`);
        fillAddVersions(data);
      } catch (error) {
        fillAddVersions(null, errorMessage(error, 'GitHub est injoignable.'));
      }
      submit.disabled = false;
    }

    function fillAddVersions(data, error) {
      if (data) {
        select.replaceChildren(...data.versions.map((tag) => {
          const option = el('option', '', tag === data.latest ? `${tag} (derniere)` : tag);
          option.value = tag;
          return option;
        }));
        select.classList.remove('hidden');
        select.disabled = false;
        input.classList.add('hidden');
        input.disabled = true;
        const describe = () => {
          note.textContent = `La version ${select.value} sera figee : elle ne changera pas tant que tu ne la modifies pas.`;
        };
        select.onchange = describe;
        describe();
        return;
      }
      select.classList.add('hidden');
      select.disabled = true;
      input.classList.remove('hidden');
      input.disabled = false;
      input.value = '';
      input.required = true;
      note.textContent = `${error} Tu peux ajouter l'outil en saisissant la version a la main, il restera fige.`;
    }

    function renderResults(data, query) {
      results.replaceChildren();
      const packages = data.packages || [];
      packages.forEach((pkg) => {
        const item = el('button', 'tool-result');
        item.type = 'button';
        item.append(el('span', 'mono tool-name', pkg.name));
        if (pkg.description) item.append(el('span', 'tool-result-desc', pkg.description));
        if ((pkg.commands || []).length) item.append(el('span', 'tool-result-desc', `Commandes : ${pkg.commands.join(', ')}`));
        item.addEventListener('click', () => choose(pkg.name));
        results.append(item);
      });
      const typed = query.trim().split('@', 1)[0];
      if (namePattern.test(typed) && !packages.some((pkg) => pkg.name === typed)) {
        const item = el('button', 'tool-result');
        item.type = 'button';
        item.append(el('span', 'mono tool-name', typed), el('span', 'tool-result-desc', 'Utiliser ce nom tel quel (non verifie dans le registre)'));
        item.addEventListener('click', () => choose(typed));
        results.append(item);
      }
      if (!results.children.length) results.append(el('div', 'tool-result-empty', 'Aucun outil trouve dans le registre aqua.'));
      if (data.registry === false && packages.length === 0) {
        results.prepend(el('div', 'tool-result-empty', 'Registre aqua indisponible pour le moment : saisis owner/repo.'));
      }
      results.classList.remove('hidden');
    }

    async function update() {
      const query = search.value.trim();
      if (query.length < 3) {
        hideResults();
        return;
      }
      if (controller) controller.abort();
      controller = new AbortController();
      try {
        const data = await NoDock.fetchJSON(`${urls.search}?q=${encodeURIComponent(query)}`, {
          headers: { Accept: 'application/json' },
          signal: controller.signal,
        });
        renderResults(data, query);
      } catch (error) {
        if (error && error.name === 'AbortError') return;
        results.replaceChildren(el('div', 'tool-result-empty', errorMessage(error, 'Recherche impossible pour le moment.')));
        results.classList.remove('hidden');
      }
    }

    search.addEventListener('input', () => {
      window.clearTimeout(timer);
      resetForm();
      timer = window.setTimeout(update, 220);
    });
    search.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') hideResults();
      if (event.key === 'Enter') event.preventDefault();
    });
    form.querySelector('[data-add-cancel]').addEventListener('click', resetForm);
  }

  hydrateInfo();
  initAdd();
})();
