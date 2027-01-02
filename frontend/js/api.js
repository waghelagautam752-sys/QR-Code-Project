// Shared API client for Envision.
// Stores only the authenticated user's JWT and basic role metadata (never scores or leaderboards).

const TOKEN_KEY = "envision_token";
const USER_KEY = "envision_user";
const AUTH_NO_RETRY_RE = /^\/api\/(?:v1\/)?auth\/(?:login|refresh|logout|register)(?:\?|$)/;

let refreshPromise = null;
let logoutInFlight = false;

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
  try {
    return raw ? JSON.parse(raw) : null;
  } catch (_) {
    return null;
  }
}

export async function logout() {
  if (logoutInFlight) return;
  logoutInFlight = true;
  const token = getToken();
  try {
    const headers = {};
    if (token) {
      headers["Authorization"] = `Bearer ${token}`;
    }
    await fetch("/api/v1/auth/logout", {
      method: "POST",
      credentials: "same-origin",
      keepalive: true,
      headers,
    });
  } catch (_) {
    // Best-effort server revocation before clearing local session.
  } finally {
    sessionStorage.removeItem(TOKEN_KEY);
    sessionStorage.removeItem(USER_KEY);
    window.location.href = "/";
  }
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

async function parseJsonSafe(resp) {
  if (resp.status === 204 || resp.status === 304) {
    return { data: {}, parseError: false };
  }
  let text = "";
  try {
    text = await resp.text();
  } catch (_) {
    return { data: {}, parseError: true };
  }
  if (!text) {
    return { data: {}, parseError: false };
  }
  try {
    return { data: JSON.parse(text), parseError: false };
  } catch (_) {
    return { data: {}, parseError: true };
  }
}

function extractErrorMessage(resp, data, parseError) {
  if (data && typeof data === "object") {
    const msg =
      (typeof data.error === "object" && data.error?.message) ||
      (typeof data.detail === "object" && data.detail?.message) ||
      (typeof data.detail === "string" && data.detail);
    if (msg) return msg;
  }
  if (parseError) {
    if (resp.status === 502 || resp.status === 503 || resp.status === 504) {
      return `Service temporarily unavailable (HTTP ${resp.status}). Please retry shortly.`;
    }
    return `Unexpected server response (HTTP ${resp.status}).`;
  }
  return `Request failed (${resp.status})`;
}

export async function refreshAccessToken() {
  if (refreshPromise) return refreshPromise;
  refreshPromise = (async () => {
    const resp = await fetch("/api/v1/auth/refresh", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
    });
    const { data, parseError } = await parseJsonSafe(resp);
    if (!resp.ok || parseError || !data?.access_token) {
      throw new Error(extractErrorMessage(resp, data, parseError));
    }
    sessionStorage.setItem(TOKEN_KEY, data.access_token);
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

export async function apiFetch(path, options = {}) {
  const { _retried = false, ...fetchOptions } = options;
  const token = getToken();
  const headers = {
    "Content-Type": "application/json",
    ...(fetchOptions.headers || {}),
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  const resp = await fetch(path, {
    credentials: fetchOptions.credentials || "same-origin",
    ...fetchOptions,
    headers,
  });

  if (resp.status === 401 && !AUTH_NO_RETRY_RE.test(path) && !_retried) {
    try {
      await refreshAccessToken();
    } catch (_) {
      await logout();
      throw new Error("Session expired. Please sign in again.");
    }
    return apiFetch(path, { ...fetchOptions, _retried: true });
  }

  const { data, parseError } = await parseJsonSafe(resp);
  if (!resp.ok) {
    throw new Error(extractErrorMessage(resp, data, parseError));
  }
  if (parseError) {
    throw new Error(extractErrorMessage(resp, data, parseError));
  }
  return data;
}
