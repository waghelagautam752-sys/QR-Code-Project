import { apiFetch, saveSession } from "./api.js";

const collegeSelect = document.getElementById("college-select");
const errorBox = document.getElementById("signup-error");

async function loadColleges() {
  try {
    const colleges = await apiFetch("/api/v1/auth/colleges");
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

  const payload = {
    full_name: document.getElementById("full-name").value.trim(),
    email: document.getElementById("email").value.trim(),
    college_id: Number(collegeSelect.value),
    password: document.getElementById("password").value,
  };

  try {
    const data = await apiFetch("/api/v1/auth/register", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    saveSession(data.access_token, data.user);
    window.location.href = "/student";
  } catch (err) {
    errorBox.textContent = err.message || "Registration failed";
    errorBox.classList.remove("hidden");
  }
});

loadColleges();
