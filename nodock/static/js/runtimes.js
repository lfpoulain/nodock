/* Runtimes page behaviour (kept out of the template for the Content-Security-Policy). */
(function () {
  for (const group of document.querySelectorAll('[data-runtime-group]')) {
    const kind = group.dataset.runtimeGroup;
    const button = group.querySelector('[data-load-versions]');
    const help = group.querySelector('[data-version-help]');
    button.addEventListener('click', async () => {
      button.disabled = true;
      help.textContent = 'Recherche des versions disponibles...';
      try {
        const response = await fetch(`/api/v1/runtimes/${kind}/available`);
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || 'Chargement impossible.');
        const list = group.querySelector('datalist');
        list.replaceChildren();
        for (const version of data.versions || []) {
          const option = document.createElement('option');
          option.value = version;
          list.append(option);
        }
        help.textContent = data.versions?.length ? `${data.versions.length} versions disponibles. Choisis dans la liste ou saisis une version complete.` : 'Aucune nouvelle version trouvee. Tu peux saisir une version complete.';
        group.querySelector('[name="version"]').focus();
      } catch (error) {
        help.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
  }
})();
