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
})();
