// Shared API client for Envision.
// Stores only the authenticated user's JWT and basic role metadata (never scores or leaderboards).

const TOKEN_KEY = "envision_token";
const USER_KEY = "envision_user";
const AUTH_NO_RETRY_RE = /^\/api\/(?:v1\/)?auth\/(?:login|refresh|logout|register)(?:\?|$)/;

let refreshPromise = null;

export function saveSession(token, user) {
  localStorage.setItem(TOKEN_KEY, token);
  localStorage.setItem(USER_KEY, JSON.stringify({
    id: user.id,
    full_name: user.full_name,
    role: user.role,
    college_name: user.college_name || null,
  }));
}

export function getToken() {
  return localStorage.getItem(TOKEN_KEY) || sessionStorage.getItem(TOKEN_KEY);
}

export function getCurrentUserMeta() {
  const raw = localStorage.getItem(USER_KEY) || sessionStorage.getItem(USER_KEY);
  try {
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

export function clearLocalSession() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
  sessionStorage.removeItem(TOKEN_KEY);
  sessionStorage.removeItem(USER_KEY);
}

export function logout() {
  const token = getToken();
  const headers = token ? { Authorization: `Bearer ${token}` } : {};
  clearLocalSession();
  try {
    fetch("/api/v1/auth/logout", {
      method: "POST",
      credentials: "include",
      headers,
      keepalive: true,
    }).catch(() => {});
  } catch {
    // Best-effort server logout
  }
  window.location.href = "/";
}

export function requireRolePage(expectedRole) {
  const user = getCurrentUserMeta();
  if (!user || user.role !== expectedRole) {
    window.location.href = "/";
    return null;
  }
  return user;
}

export async function refreshAccessToken() {
  if (refreshPromise) return refreshPromise;
  refreshPromise = (async () => {
    const resp = await fetch("/api/v1/auth/refresh", {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data?.access_token) {
      return null;
    }
    localStorage.setItem(TOKEN_KEY, data.access_token);
    if (data.user) {
      saveSession(data.access_token, data.user);
    }
    return data.access_token;
  })().finally(() => {
    refreshPromise = null;
  });
  return refreshPromise;
}

export async function solvePowChallenge(challenge) {
  const prefix = String(challenge.prefix || "");
  const difficulty = Number(challenge.difficulty || 0);
  if (difficulty <= 0) return "0";

  const encoder = new TextEncoder();
  const fullBytes = Math.floor(difficulty / 8);
  const remBits = difficulty % 8;
  const mask = remBits > 0 ? (0xff << (8 - remBits)) & 0xff : 0;

  for (let nonce = 0; nonce < 2_000_000; nonce += 1) {
    const nonceStr = String(nonce);
    const buf = await crypto.subtle.digest("SHA-256", encoder.encode(`${prefix}:${nonceStr}`));
    const bytes = new Uint8Array(buf);
    let ok = true;
    for (let i = 0; i < fullBytes; i += 1) {
      if (bytes[i] !== 0) {
        ok = false;
        break;
      }
    }
    if (ok && remBits > 0 && (bytes[fullBytes] & mask) !== 0) {
      ok = false;
    }
    if (ok) return nonceStr;
    if (nonce > 0 && nonce % 1024 === 0) {
      await new Promise((r) => setTimeout(r, 0));
    }
  }
  throw new Error("Could not complete security check. Please retry.");
}

export async function apiFetch(path, options = {}, _retried = false) {
  const token = getToken();
  const headers = {
    "Content-Type": "application/json",
    ...(options.headers || {}),
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  const resp = await fetch(path, {
    credentials: "include",
    ...options,
    headers,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    if (resp.status === 401 && !_retried && !AUTH_NO_RETRY_RE.test(path)) {
      const freshToken = await refreshAccessToken();
      if (freshToken) {
        return apiFetch(path, options, true);
      }
      logout();
    }
    const msg =
      (typeof data.error === "object" && data.error?.message) ||
      (typeof data.detail === "object" && data.detail?.message) ||
      (typeof data.detail === "string" && data.detail) ||
      `Request failed (${resp.status})`;
    throw new Error(msg);
  }
  return data;
}
