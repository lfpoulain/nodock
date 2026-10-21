/* Log viewer of the app logs page and of the Journal NoDock page (templates app_logs.html, system_logs.html).
 * #log-page[data-raw-url] gives the URL polled for the whole log; #log-initial holds the server-side text (JSON). */
(function () {
  const holder = document.getElementById('log-page');
  if (!holder || !window.NoDock || !window.NoDock.initLogViewer) return;
  let initialText = '';
  try {
    initialText = JSON.parse(document.getElementById('log-initial').textContent);
  } catch (_) { /* start empty, the first poll fills it */ }
  window.NoDock.initLogViewer({
    output: '#log-output',
    lines: '#log-lines',
    toggle: '#log-refresh-toggle',
    bottom: '#log-bottom',
    copy: '#log-copy',
    rawUrl: holder.dataset.rawUrl,
    initialText,
  });
})();
