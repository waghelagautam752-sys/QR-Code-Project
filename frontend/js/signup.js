import { apiFetch, saveSession, solvePowChallenge } from "./api.js";

const collegeSelect = document.getElementById("college-select");
const errorBox = document.getElementById("signup-error");

async function loadColleges() {
  try {
    const res = await apiFetch("/api/v1/auth/colleges");
    const colleges = Array.isArray(res) ? res : (res.colleges || []);
    collegeSelect.innerHTML = colleges
      .map((c) => `<option value="${c.id}">${c.name} (${c.code})</option>`)
      .join("");
  } catch (err) {
    errorBox.textContent = err.message || "Unable to load colleges";
    errorBox.classList.remove("hidden");
  }
}

document.getElementById("signup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  errorBox.classList.add("hidden");

  const phone = document.getElementById("phone").value.trim();
  const ccCode = document.getElementById("cc-code").value.trim().toUpperCase();
  const password = document.getElementById("password").value;
  const confirmPassword = document.getElementById("confirm-password").value;

  const normalizedPhone = phone.replace(/[\s\-().]/g, "");
  if (!/^\+?\d{10,15}$/.test(normalizedPhone)) {
    errorBox.textContent = "Please enter a valid phone number (10-15 digits)";
    errorBox.classList.remove("hidden");
    return;
  }

  if (!/^[A-Z0-9][A-Z0-9_\-/]{1,63}$/.test(ccCode)) {
    errorBox.textContent = "CC code must be 2-64 characters using letters, numbers, '-', '_', or '/'";
    errorBox.classList.remove("hidden");
    return;
  }

  if (password !== confirmPassword) {
    errorBox.textContent = "Passwords do not match";
    errorBox.classList.remove("hidden");
    return;
  }

  const payload = {
    full_name: document.getElementById("full-name").value.trim(),
    email: document.getElementById("email").value.trim(),
    phone: normalizedPhone,
    cc_code: ccCode,
    college_id: Number(collegeSelect.value),
    password,
    confirm_password: confirmPassword,
  };

  try {
    const challenge = await apiFetch("/api/v1/auth/challenge");
    const pow_nonce = await solvePowChallenge(challenge);
    const data = await apiFetch("/api/v1/auth/register", {
      method: "POST",
      body: JSON.stringify({
        ...payload,
        challenge_token: challenge.challenge_token,
        pow_nonce,
      }),
    });
    saveSession(data.access_token, data.user);
    window.location.href = "/student";
  } catch (err) {
    errorBox.textContent = err.message || "Registration failed";
    errorBox.classList.remove("hidden");
  }
});

loadColleges();
