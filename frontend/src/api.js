// Minimal fetch helper for this plugin's frontend bundle. It's a separate module-federation
// bundle and can't import host internals (e.g. datamodel/api), so it reads the API base off the
// global the host sets (window.__nagelfluh_api) and the auth token off localStorage — same
// pattern plugins/ymerflow-gcp/frontend/src/api.js uses.
export function apiFetch(path, options = {}) {
  const token = localStorage.getItem('auth_token');
  const apiBase = window.__nagelfluh_api ?? 'http://localhost:8000';
  return fetch(`${apiBase}${path}`, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(options.headers || {}),
    },
  });
}

export function apiBase() {
  return window.__nagelfluh_api ?? 'http://localhost:8000';
}
