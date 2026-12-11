(() => {
  const PIN_KEY = 'peopleSystemAdminPin';
  const UNLOCK_KEY = 'peopleSystemEditUnlocked';

  const adminHeaders = (extra = {}) => {
    const pin = sessionStorage.getItem(PIN_KEY) || '';
    return pin ? { ...extra, 'X-Admin-Pin': pin } : { ...extra };
  };
  const clearAuth = () => { sessionStorage.removeItem(PIN_KEY); sessionStorage.removeItem(UNLOCK_KEY); };
  const check = async pin => {
    if (!pin) return false;
    try { return (await fetch('/api/admin/edit-check', { method: 'POST', headers: { 'X-Admin-Pin': pin } })).ok; }
    catch (_) { return false; }
  };
  const requireEditPin = async (message = 'Enter Edit PIN to continue') => {
    const cached = sessionStorage.getItem(PIN_KEY) || '';
    if (await check(cached)) { sessionStorage.setItem(UNLOCK_KEY, 'true'); return true; }
    if (cached) clearAuth();
    const pin = window.prompt(message);
    if (!pin || !await check(pin.trim())) return false;
    sessionStorage.setItem(PIN_KEY, pin.trim());
    sessionStorage.setItem(UNLOCK_KEY, 'true');
    return true;
  };

  // Export before validation so all protected pages share the same current PIN.
  window.adminHeaders = adminHeaders;
  window.requireEditPin = requireEditPin;
  window.peopleEditAuthReady = (async () => {
    const ready = await requireEditPin('Edit PIN required');
    document.documentElement.style.visibility = 'visible';
    return ready;
  })();
})();
