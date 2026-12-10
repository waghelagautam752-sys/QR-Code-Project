import { apiFetch, getCurrentUserMeta, saveSession } from "./api.js";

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

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  errorBox.classList.add("hidden");
  const email = document.getElementById("email").value.trim();
  const password = document.getElementById("password").value;

  try {
    const data = await apiFetch("/api/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    });
    saveSession(data.access_token, data.user);
    window.location.href = ROLE_ROUTES[data.user.role] || "/";
  } catch (err) {
    errorBox.textContent = err.message || "Sign in failed";
    errorBox.classList.remove("hidden");
  }
});
