/* Publication tab: live DNS and certificate checks, password fields. */
(function () {
  const panel = document.getElementById('panel-publish');
  if (!panel) return;

  const CHIP = { ok: 'chip-ok', valid: 'chip-ok', pending: 'chip-pending', unknown: 'chip-muted', waiting: 'chip-pending' };
  const DNS_LABEL = { ok: 'DNS correct', missing: 'DNS absent', mismatch: 'DNS vers un autre serveur', unknown: 'DNS a verifier', invalid: 'Nom invalide' };
  const CERT_LABEL = { valid: 'HTTPS valide', pending: 'Certificat en attente', unreachable: 'Caddy injoignable' };

  function setChip(element, state, label) {
    element.className = `chip ${CHIP[state] || 'chip-danger'}`;
    element.textContent = label;
  }

  // Password fields only when a new password is asked.
  const authFields = panel.querySelector('[data-auth-fields]');
  const radios = panel.querySelectorAll('input[name="auth_mode"]');
  function syncAuth() {
    const set = panel.querySelector('[data-auth-set]');
    const on = Boolean(set && set.checked);
    if (authFields) {
      authFields.hidden = !on;
      authFields.querySelectorAll('input').forEach((input) => { input.required = on; });
    }
  }
  radios.forEach((radio) => radio.addEventListener('change', syncAuth));
  syncAuth();

  // "Verifier le DNS" next to the domain field.
  const dnsButton = panel.querySelector('[data-dns-check]');
  const dnsResult = panel.querySelector('[data-dns-result]');
  if (dnsButton && dnsResult) {
    dnsButton.addEventListener('click', async () => {
      const host = (document.getElementById('publish-hosts').value || '').trim().split(/[\s,]+/)[0];
      if (!host) return;
      dnsButton.disabled = true;
      dnsResult.textContent = 'Verification...';
      try {
        const response = await fetch(`/api/v1/publish/dns?host=${encodeURIComponent(host)}`);
        const data = await response.json();
        dnsResult.textContent = data.message || 'Verification impossible.';
        dnsResult.className = `field-hint ${data.state === 'ok' ? 'text-ok' : ''}`;
      } catch (error) {
        dnsResult.textContent = 'Verification impossible.';
      } finally {
        dnsButton.disabled = false;
      }
    });
  }

  // Status card: DNS, certificate and Caddy state of each published domain, refreshed while pending.
  const status = panel.querySelector('[data-publish-check]');
  if (!status) return;
  const detail = panel.querySelector('[data-check-detail]');
  const proxyState = panel.querySelector('[data-proxy-state]');
  let rounds = 0;

  async function refresh() {
    rounds += 1;
    let pending = false;
    try {
      const response = await fetch(status.dataset.publishCheck);
      if (!response.ok) throw new Error();
      const data = await response.json();
      const messages = [];
      for (const item of data.hosts || []) {
        const row = status.querySelector(`[data-host="${CSS.escape(item.host)}"]`);
        if (!row) continue;
        setChip(row.querySelector('[data-dns]'), item.dns.state, DNS_LABEL[item.dns.state] || item.dns.state);
        if (item.dns.state !== 'ok') messages.push(item.dns.message);
        const cert = row.querySelector('[data-cert]');
        if (item.certificate) {
          const label = item.certificate.state === 'valid' && item.certificate.days_left != null
            ? `HTTPS valide (${item.certificate.days_left} j)` : (CERT_LABEL[item.certificate.state] || item.certificate.state);
          setChip(cert, item.certificate.state, label);
          if (item.certificate.state !== 'valid') { messages.push(item.certificate.message); pending = true; }
        } else {
          cert.hidden = true;
        }
      }
      if (data.proxy && proxyState) {
        proxyState.textContent = data.proxy.message || '';
        if (data.proxy.state === 'pending' || data.proxy.state === 'waiting') pending = true;
        if (data.proxy.state === 'error') messages.unshift(`Caddy : ${data.proxy.message}`);
      }
      if (detail) detail.textContent = messages.join(' ');
    } catch (error) {
      if (detail) detail.textContent = 'Verification impossible pour le moment.';
    }
    // A certificate usually arrives within a minute: keep checking for a few minutes.
    if (pending && rounds < 30) setTimeout(refresh, 8000);
  }
  refresh();
})();
