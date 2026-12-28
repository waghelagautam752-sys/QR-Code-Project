import { apiFetch, saveSession, solvePowChallenge } from "./api.js";

const collegeSelect = document.getElementById("college-select");
const customCollegeWrap = document.getElementById("custom-college-wrap");
const customCollegeInput = document.getElementById("custom-college-name");
const errorBox = document.getElementById("signup-error");

function toggleCustomCollege() {
  const isOther = collegeSelect.value === "__other__";
  if (customCollegeWrap) {
    customCollegeWrap.classList.toggle("hidden", !isOther);
  }
}

collegeSelect.addEventListener("change", toggleCustomCollege);

async function loadColleges() {
  try {
    const res = await apiFetch("/api/v1/auth/colleges");
    const colleges = Array.isArray(res) ? res : (res.colleges || []);
    const options = colleges
      .map((c) => `<option value="${c.id}">${c.name} (${c.code})</option>`)
      .join("");
    collegeSelect.innerHTML = `${options}<option value="__other__">Other (Volunteer / Guest)</option>`;
    toggleCustomCollege();
  } catch (err) {
    collegeSelect.innerHTML = `<option value="__other__">Other (Volunteer / Guest)</option>`;
    toggleCustomCollege();
    errorBox.textContent = err.message || "Unable to load colleges";
    errorBox.classList.remove("hidden");
  }
}

document.getElementById("signup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  errorBox.classList.add("hidden");

  const ccCode = document.getElementById("cc-code").value.trim().toUpperCase();
  const password = document.getElementById("password").value;
  const confirmPassword = document.getElementById("confirm-password").value;

  if (password.length < 8) {
    errorBox.textContent = "Password must be at least 8 characters";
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
    password,
  };

  if (collegeSelect.value === "__other__") {
    const customName = customCollegeInput ? customCollegeInput.value.trim() : "";
    payload.custom_college_name = customName || "Other";
  } else if (collegeSelect.value) {
    payload.college_id = Number(collegeSelect.value);
  }

  if (ccCode) {
    payload.cc_code = ccCode;
  }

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
