// Shared API client for Envision.
// Stores only the authenticated user's JWT and basic role metadata (never scores or leaderboards).

const TOKEN_KEY = "envision_token";
const USER_KEY = "envision_user";

export function saveSession(token, user) {
  sessionStorage.setItem(TOKEN_KEY, token);
  sessionStorage.setItem(USER_KEY, JSON.stringify({
    id: user.id,
    full_name: user.full_name,
    role: user.role,
    college_name: user.college_name || null,
  }));
}

export function getToken() {
  return sessionStorage.getItem(TOKEN_KEY);
}

export function getCurrentUserMeta() {
  const raw = sessionStorage.getItem(USER_KEY);
  return raw ? JSON.parse(raw) : null;
}

export function logout() {
  sessionStorage.removeItem(TOKEN_KEY);
  sessionStorage.removeItem(USER_KEY);
  window.location.href = "/";
}

export function requireRolePage(expectedRole) {
  const token = getToken();
  const user = getCurrentUserMeta();
  if (!token || !user || user.role !== expectedRole) {
    window.location.href = "/";
    return null;
  }
  return user;
}

export async function apiFetch(path, options = {}) {
  const token = getToken();
  const headers = {
    "Content-Type": "application/json",
    ...(options.headers || {}),
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  const resp = await fetch(path, { ...options, headers });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    if (resp.status === 401) {
      logout();
    }
    throw new Error(data.detail || `Request failed (${resp.status})`);
  }
  return data;
}
