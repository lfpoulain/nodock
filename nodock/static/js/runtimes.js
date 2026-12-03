/* Runtimes page behaviour (kept out of the template for the Content-Security-Policy). */
(function () {
  for (const group of document.querySelectorAll('[data-runtime-group]')) {
    const kind = group.dataset.runtimeGroup;
    const button = group.querySelector('[data-load-versions]');
    const help = group.querySelector('[data-version-help]');
    const input = group.querySelector('[name="version"]');
    const list = group.querySelector('datalist');
    const select = group.querySelector('[data-version-select]');

    // Picking in the list fills the version field, ready for "Installer".
    if (select) {
      select.addEventListener('change', () => {
        if (select.value) input.value = select.value;
        input.focus();
      });
    }

    button.addEventListener('click', async () => {
      button.disabled = true;
      help.textContent = 'Recherche des versions disponibles...';
      try {
        const response = await fetch(`/api/v1/runtimes/${kind}/available`);
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || 'Chargement impossible.');
        const versions = data.versions || [];
        list.replaceChildren(...versions.map((version) => new Option(version, version)));
        if (select) {
          select.replaceChildren(new Option('Choisir une version disponible...', ''), ...versions.map((version) => new Option(version, version)));
          select.classList.toggle('hidden', !versions.length);
        }
        help.textContent = versions.length
          ? `${versions.length} versions disponibles : choisis dans la liste, ou saisis une version complete.`
          : 'Aucune nouvelle version trouvee. Tu peux saisir une version complete.';
        if (select && versions.length) select.focus();
      } catch (error) {
        help.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
  }
})();
