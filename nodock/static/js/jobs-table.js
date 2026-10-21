/* Task tables (jobs_table.html): refresh only the queued and running rows, only while the page is visible. */
(function () {
  if (!window.NoDock) return;
  const NoDock = window.NoDock;
  const live = (badge) => badge.dataset.status === 'queued' || badge.dataset.status === 'running';
  const badges = () => Array.from(document.querySelectorAll('[data-job-status]'));
  if (!badges().some(live)) return;

  const poller = NoDock.poll(async () => {
    const pending = badges().filter(live);
    if (!pending.length) {
      poller.stop();
      return;
    }
    await Promise.all(pending.map(async (badge) => {
      try {
        const job = await NoDock.fetchJSON(`/api/v1/jobs/${badge.dataset.jobStatus}`);
        badge.dataset.status = job.status;
        badge.className = `badge badge-${job.status}`;
        badge.innerHTML = NoDock.badge(job.status, 'job');
      } catch (_) { /* keep the last status */ }
    }));
  }, 3000);
})();
