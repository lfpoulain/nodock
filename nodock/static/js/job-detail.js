/* Job page (job_detail.html). Polls only while the task is queued or running and only while the page is visible.
 * A finished task never redirects, except the deletion of an app that ends while the page is open (back to /).
 * Data attributes of #job-page: data-job-id, data-kind, data-initial-status (JSON). */
(function () {
  const page = document.getElementById('job-page');
  if (!page || !window.NoDock || !window.NoDock.initLogViewer) return;
  const NoDock = window.NoDock;
  const jobId = page.dataset.jobId;
  const kind = page.dataset.kind;
  let status = 'queued';
  try {
    status = JSON.parse(page.dataset.initialStatus);
  } catch (_) { /* treated as active: the first poll corrects it */ }
  const active = () => status === 'queued' || status === 'running';
  const log = document.getElementById('job-log');

  const viewer = NoDock.initLogViewer({
    output: log,
    lines: '#job-log-lines',
    toggle: '#job-log-refresh-toggle',
    bottom: '#job-log-bottom',
    copy: '#job-log-copy',
    rawUrl: `/jobs/${jobId}/log`,
    intervalMs: 2000,
    active,
    plain: true,
    initialText: log.textContent,
  });

  if (!active()) return;
  const badge = document.getElementById('job-status-badge');
  const poller = NoDock.poll(async () => {
    if (!active()) return;
    let job;
    try {
      job = await NoDock.fetchJSON(`/api/v1/jobs/${jobId}`);
    } catch (error) {
      if (error && error.sessionExpired) window.location.reload();
      return;
    }
    status = job.status;
    if (badge) {
      badge.className = `badge badge-${status}`;
      badge.innerHTML = NoDock.badge(status, 'job');
    }
    if (active()) return;
    poller.stop();
    if (viewer) await viewer.refresh();
    window.location.href = status === 'success' && kind === 'app-delete' ? '/' : window.location.pathname;
  }, 2000);
})();
