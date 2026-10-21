/* Deploy recap page (U2): the "Effacer les donnees conservees" option and the confirm button. */
(function () {
  const page = document.getElementById('deploy-recap');
  const form = document.getElementById('deploy-confirm-form');
  if (!page || !form) return;
  const button = form.querySelector('[data-deploy-submit]');
  const reset = document.querySelector('[data-reset-data]');
  const note = page.querySelector('[data-kept-note]');
  const keptText = note ? note.textContent : '';
  const dataSize = page.dataset.dataSize || '';
  const confirmLabel = form.dataset.confirmLabel || 'Deployer';

  function wiping() {
    return Boolean(reset && reset.checked);
  }

  function render() {
    const wipe = wiping();
    page.querySelectorAll('[data-wipe-tag]').forEach((tag) => { tag.hidden = !wipe; });
    if (note) note.textContent = wipe ? 'data/ sera vide avant le deploy.' : keptText;
    if (!button) return;
    button.textContent = wipe ? 'Effacer les donnees et deployer' : confirmLabel;
    button.classList.toggle('btn-danger', wipe);
    button.classList.toggle('btn-primary', !wipe);
  }

  if (reset) reset.addEventListener('change', render);
  form.addEventListener('submit', (event) => {
    if (wiping() && !window.confirm(`Effacer data/ (${dataSize}) puis deployer ?`)) {
      event.preventDefault();
      return;
    }
    if (button) {
      // Disable after the submit is dispatched so the browser still sends the form.
      setTimeout(() => {
        button.disabled = true;
        button.textContent = 'Lancement...';
      }, 0);
    }
  });
  render();
})();
