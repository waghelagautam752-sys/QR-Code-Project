import { apiFetch, getCurrentUserMeta, saveSession, solvePowChallenge } from "./api.js?v=d632d72231";

const ROLE_ROUTES = {
  student: "/student",
  volunteer: "/volunteer",
  admin: "/admin",
};

const existing = getCurrentUserMeta();
if (existing && ROLE_ROUTES[existing.role]) {
  window.location.href = ROLE_ROUTES[existing.role];
}

const form = document.getElementById("login-form");
const errorBox = document.getElementById("login-error");
const passwordInput = document.getElementById("password");
const togglePasswordBtn = document.getElementById("toggle-password");

if (passwordInput && togglePasswordBtn) {
  const EYE_OPEN_ICON = `
    <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="square" aria-hidden="true">
      <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z" />
      <circle cx="12" cy="12" r="3" />
    </svg>
    <span>Show</span>
  `;
  const EYE_OFF_ICON = `
    <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="square" aria-hidden="true">
      <path d="M3 3l18 18" />
      <path d="M10.6 10.6a3 3 0 0 0 4.2 4.2" />
      <path d="M9.9 5.2A10.7 10.7 0 0 1 12 5c6.5 0 10 7 10 7a17.6 17.6 0 0 1-3.2 4.1" />
      <path d="M6.2 6.2A17.7 17.7 0 0 0 2 12s3.5 7 10 7a10.4 10.4 0 0 0 4.2-.8" />
    </svg>
    <span>Hide</span>
  `;

  togglePasswordBtn.addEventListener("click", () => {
    const showing = passwordInput.type === "text";
    passwordInput.type = showing ? "password" : "text";
    togglePasswordBtn.setAttribute("aria-pressed", String(!showing));
    togglePasswordBtn.setAttribute("aria-label", showing ? "Show password" : "Hide password");
    togglePasswordBtn.innerHTML = showing ? EYE_OPEN_ICON : EYE_OFF_ICON;
  });
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  errorBox.classList.add("hidden");
  const email = document.getElementById("email").value.trim();
  const password = document.getElementById("password").value;

  try {
    const challenge = await apiFetch("/api/v1/auth/challenge");
    const pow_nonce = await solvePowChallenge(challenge);
    const data = await apiFetch("/api/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({
        email,
        password,
        challenge_token: challenge.challenge_token,
        pow_nonce,
      }),
    });
    saveSession(data.access_token, data.user);
    window.location.href = ROLE_ROUTES[data.user.role] || "/";
  } catch (err) {
    errorBox.textContent = err.message || "Sign in failed";
    errorBox.classList.remove("hidden");
  }
});
