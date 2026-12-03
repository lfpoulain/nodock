/* Settings page behaviour (kept out of the template for the Content-Security-Policy). */
(function () {
  const globalRows = document.getElementById('global-env-rows');
  const globalTemplate = document.getElementById('global-env-row-template');
  const addGlobalRow = document.getElementById('add-global-env-row');

  function bindGlobalRow(row) {
    row.querySelector('.global-env-remove-row').addEventListener('click', () => {
      row.remove();
      if (!globalRows.querySelector('.global-env-row')) addGlobalEnvRow();
    });
  }

  function addGlobalEnvRow() {
    const row = globalTemplate.content.firstElementChild.cloneNode(true);
    globalRows.appendChild(row);
    bindGlobalRow(row);
    row.querySelector('input[name="global_key"]').focus();
  }

  globalRows.querySelectorAll('.global-env-row').forEach(bindGlobalRow);
  addGlobalRow.addEventListener('click', addGlobalEnvRow);

  // GitHub card: the repositories the NoDock app may read.
  const github = document.querySelector('[data-github-repos]');
  const list = github && github.querySelector('[data-github-repo-list]');
  if (list) {
    fetch(github.dataset.githubRepos)
      .then((response) => response.json())
      .then((data) => {
        if (data.error) { list.textContent = data.error; return; }
        const repos = data.repositories || [];
        if (!repos.length) { list.textContent = 'aucun : choisis-en sur GitHub'; return; }
        list.replaceChildren(...repos.map((repo, index) => {
          const item = document.createElement('span');
          item.className = 'mono';
          item.textContent = repo.full_name + (repo.private ? ' (prive)' : '') + (index < repos.length - 1 ? ', ' : '');
          return item;
        }));
      })
      .catch(() => { list.textContent = 'GitHub injoignable pour le moment.'; });
  }
})();
