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
    if (resp.status === 401 && path !== "/api/v1/auth/login") {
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
