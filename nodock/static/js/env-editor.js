/* Variables editor (U4): one row per variable, secrets masked, real deletion, change chips against the deployed env. */
(function () {
  const NoDock = window.NoDock;
  const root = document.getElementById('env-editor');
  const form = document.getElementById('env-editor-form');
  if (!root || !form) return;

  const list = form.querySelector('[data-env-row-list]');
  const template = document.getElementById('env-row-template');
  const deployedKeys = new Set(JSON.parse(root.dataset.deployedKeys || '[]'));
  const hasDeployed = root.dataset.hasDeployed === '1';
  const changeLabels = (NoDock.labels && NoDock.labels.change) || {};
  const chipKinds = { added: 'new', changed: 'pending', removed: 'danger', unchanged: 'muted' };

  function chip(kind, text) {
    const span = document.createElement('span');
    span.className = `chip chip-${kind}`;
    span.textContent = text;
    return span;
  }

  function rowState(row) {
    if (!hasDeployed) return '';
    const key = row.querySelector('[data-env-key]').value.trim();
    if (!key) return '';
    if (!deployedKeys.has(key)) return 'added';
    const value = row.querySelector('[data-env-value]').value;
    if (key === row.dataset.initialKey) {
      if (value !== row.dataset.initialValue) return 'changed';
      return row.dataset.initialState === 'changed' ? 'changed' : 'unchanged';
    }
    return 'changed';
  }

  function refresh(row) {
    const keyInput = row.querySelector('[data-env-key]');
    const valueInput = row.querySelector('[data-env-value]');
    const reveal = row.querySelector('[data-env-reveal]');
    const secret = NoDock.isSecretKey(keyInput.value);
    const revealed = row.dataset.revealed === '1';
    valueInput.type = secret && !revealed ? 'password' : 'text';
    reveal.hidden = !secret;
    reveal.textContent = revealed ? 'Masquer' : 'Afficher';
    const holder = row.querySelector('[data-env-state]');
    holder.replaceChildren();
    const state = rowState(row);
    if (state) holder.append(chip(chipKinds[state], changeLabels[state] || state));
    if (row.dataset.suggested === '1') holder.append(chip('pending', 'a verifier'));
    if (!valueInput.value) holder.append(chip('pending', 'vide'));
  }

  function clearError(row) {
    const message = row.querySelector('[data-row-error]');
    message.hidden = true;
    message.textContent = '';
    const keyInput = row.querySelector('[data-env-key]');
    keyInput.removeAttribute('aria-invalid');
    keyInput.style.borderColor = '';
  }

  function updateCount() {
    const rows = [...list.querySelectorAll('[data-env-row]')].filter((row) => !row.classList.contains('is-removed'));
    const counter = form.querySelector('[data-env-count]');
    if (counter) counter.textContent = String(rows.length);
    const empty = form.querySelector('[data-env-empty]');
    if (empty) empty.hidden = list.querySelector('[data-env-row]') !== null;
  }

  function markDirty() {
    form.dataset.dirty = '1';
  }

  function findRow(key) {
    return [...list.querySelectorAll('[data-env-row]')].find((row) => row.querySelector('[data-env-key]').value.trim() === key);
  }

  function addRow({ key = '', value = '', suggested = false, note = '', top = true } = {}) {
    const row = template.content.firstElementChild.cloneNode(true);
    row.dataset.initialKey = '';
    row.dataset.initialValue = '';
    row.dataset.initialState = '';
    row.dataset.suggested = suggested ? '1' : '0';
    row.querySelector('[data-env-key]').value = key;
    row.querySelector('[data-env-value]').value = value;
    if (note) {
      const hint = document.createElement('span');
      hint.className = 'field-hint';
      hint.dataset.rowNote = '1';
      hint.textContent = note;
      row.querySelector('.env-key-field').append(hint);
    }
    if (top && list.firstChild) list.insertBefore(row, list.firstChild);
    else list.append(row);
    refresh(row);
    updateCount();
    markDirty();
    return row;
  }

  function showError(message) {
    let box = root.querySelector('[data-env-error]');
    if (!box) {
      box = document.createElement('div');
      box.className = 'form-error';
      box.dataset.envError = '1';
      box.style.marginBottom = '16px';
      box.setAttribute('role', 'alert');
      form.before(box);
    }
    box.textContent = message;
    box.hidden = !message;
  }

  // Rows rendered by the server keep their initial values to compute the chip while typing.
  list.querySelectorAll('[data-env-row]').forEach((row) => {
    row.dataset.initialKey = row.querySelector('[data-env-key]').value.trim();
    row.dataset.initialState = row.dataset.state || '';
    row.dataset.suggested = row.querySelector('[data-env-state]').textContent.includes('a verifier') ? '1' : '0';
    refresh(row);
  });
  updateCount();

  form.addEventListener('input', (event) => {
    const row = event.target.closest?.('[data-env-row]');
    if (!row) return;
    clearError(row);
    refresh(row);
  });

  form.addEventListener('click', (event) => {
    const target = event.target;
    const row = target.closest?.('[data-env-row]');
    if (target.closest?.('[data-add-env-row]')) {
      const created = addRow({});
      created.querySelector('[data-env-key]').focus();
      return;
    }
    if (!row) return;
    if (target.closest('[data-env-reveal]')) {
      row.dataset.revealed = row.dataset.revealed === '1' ? '0' : '1';
      refresh(row);
    } else if (target.closest('[data-remove-env-row]')) {
      if (!row.dataset.initialKey) {
        row.remove(); // a row that was never saved just disappears
      } else {
        row.classList.add('is-removed');
        row.querySelectorAll('input').forEach((input) => { input.disabled = true; });
        row.querySelector('[data-remove-env-row]').hidden = true;
        row.querySelector('[data-removed-note]').hidden = false;
      }
      updateCount();
      markDirty();
    } else if (target.closest('[data-undo-env-row]')) {
      row.classList.remove('is-removed');
      row.querySelectorAll('input').forEach((input) => { input.disabled = false; });
      row.querySelector('[data-remove-env-row]').hidden = false;
      row.querySelector('[data-removed-note]').hidden = true;
      updateCount();
    }
  });

  // Suggestions of .env.example: explicit, one by one or all at once.
  function addSuggestion(button) {
    const key = button.dataset.suggestionKey;
    if (!findRow(key)) addRow({ key, value: button.dataset.suggestionValue || '', suggested: true });
    button.remove();
    const box = root.querySelector('[data-env-suggestions]');
    if (box && !box.querySelector('[data-suggestion-key]')) box.hidden = true;
  }
  root.querySelectorAll('[data-suggestion-key]').forEach((button) => button.addEventListener('click', () => addSuggestion(button)));
  root.querySelector('[data-add-all-suggestions]')?.addEventListener('click', () => {
    root.querySelectorAll('[data-suggestion-key]').forEach(addSuggestion);
  });

  // Shared values are fetched only when picked, then copied into a row (no link to Parametres).
  const shared = form.querySelector('[data-shared-select]');
  shared?.addEventListener('change', async () => {
    const key = shared.value;
    shared.value = '';
    if (!key) return;
    try {
      const data = await NoDock.fetchJSON(`/api/v1/global-env/${encodeURIComponent(key)}`);
      const note = 'copiee depuis Parametres ; ne suit pas ses changements';
      const existing = findRow(key);
      if (existing) {
        existing.querySelector('[data-env-value]').value = data.value || '';
        refresh(existing);
        markDirty();
      } else {
        addRow({ key, value: data.value || '', note, top: false });
      }
      showError('');
    } catch (error) {
      showError(error && error.sessionExpired
        ? 'Session expiree : recharge la page (copie tes valeurs avant).'
        : `Valeur partagee introuvable : ${key}.`);
    }
  });

  const focused = list.querySelector('[data-focus]');
  if (focused) {
    const valueInput = focused.querySelector('[data-env-value]');
    const keyInput = focused.querySelector('[data-env-key]');
    (valueInput.value ? keyInput : valueInput).focus();
    focused.scrollIntoView({ block: 'center' });
  }
})();
