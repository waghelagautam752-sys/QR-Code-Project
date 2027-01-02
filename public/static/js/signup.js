import { apiFetch, saveSession, solvePowChallenge } from "./api.js?v=e7440c66ef";

const COLLEGE_FETCH_TIMEOUT_MS = 10000;
const SVG_NS = "http://www.w3.org/2000/svg";

const collegeSelect = document.getElementById("college-select");
const collegeStatus = document.getElementById("college-status");
const collegeStatusText = document.getElementById("college-status-text");
const retryCollegesBtn = document.getElementById("retry-colleges-btn");
const customCollegeWrap = document.getElementById("custom-college-wrap");
const customCollegeInput = document.getElementById("custom-college-name");
const errorBox = document.getElementById("signup-error");

let collegeAbortController = null;

function buildOption(value, label) {
  const option = document.createElement("option");
  option.value = value;
  option.textContent = label;
  return option;
}

function setCollegeStatus({ visible, message = "", showRetry = false, isError = false }) {
  if (!collegeStatus || !collegeStatusText || !retryCollegesBtn) return;
  collegeStatusText.textContent = message;
  collegeStatus.classList.toggle("hidden", !visible);
  collegeStatus.classList.toggle("is-error", isError);
  retryCollegesBtn.classList.toggle("hidden", !showRetry);
}

function createToggleContent(isVisible) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "square");
  svg.setAttribute("aria-hidden", "true");

  if (isVisible) {
    const paths = [
      "M3 3l18 18",
      "M10.6 10.6a3 3 0 0 0 4.2 4.2",
      "M9.9 5.2A10.7 10.7 0 0 1 12 5c6.5 0 10 7 10 7a17.6 17.6 0 0 1-3.2 4.1",
      "M6.2 6.2A17.7 17.7 0 0 0 2 12s3.5 7 10 7a10.4 10.4 0 0 0 4.2-.8",
    ];
    for (const d of paths) {
      const p = document.createElementNS(SVG_NS, "path");
      p.setAttribute("d", d);
      svg.appendChild(p);
    }
  } else {
    const p = document.createElementNS(SVG_NS, "path");
    p.setAttribute("d", "M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z");
    const circle = document.createElementNS(SVG_NS, "circle");
    circle.setAttribute("cx", "12");
    circle.setAttribute("cy", "12");
    circle.setAttribute("r", "3");
    svg.append(p, circle);
  }

  const label = document.createElement("span");
  label.textContent = isVisible ? "Hide" : "Show";
  return [svg, label];
}

function bindPasswordToggle(inputId, buttonId, fieldLabel) {
  const input = document.getElementById(inputId);
  const button = document.getElementById(buttonId);
  if (!input || !button) return;

  button.addEventListener("click", () => {
    const nextVisible = input.type !== "text";
    input.type = nextVisible ? "text" : "password";
    button.setAttribute("aria-pressed", String(nextVisible));
    button.setAttribute("aria-label", `${nextVisible ? "Hide" : "Show"} ${fieldLabel}`);
    button.replaceChildren(...createToggleContent(nextVisible));
  });
}

function toggleCustomCollege() {
  const isOther = collegeSelect.value === "__other__";
  if (customCollegeWrap) {
    customCollegeWrap.classList.toggle("hidden", !isOther);
  }
}

collegeSelect.addEventListener("change", toggleCustomCollege);

if (retryCollegesBtn) {
  retryCollegesBtn.addEventListener("click", () => {
    loadColleges();
  });
}

async function loadColleges() {
  if (collegeAbortController) {
    collegeAbortController.abort();
  }
  const controller = new AbortController();
  collegeAbortController = controller;
  const timeoutId = setTimeout(() => controller.abort(), COLLEGE_FETCH_TIMEOUT_MS);

  collegeSelect.disabled = true;
  collegeSelect.setAttribute("aria-busy", "true");
  collegeSelect.replaceChildren(buildOption("", "Loading colleges..."));
  if (retryCollegesBtn) retryCollegesBtn.disabled = true;
  setCollegeStatus({
    visible: true,
    message: "Loading colleges...",
    showRetry: false,
    isError: false,
  });

  try {
    const res = await apiFetch("/api/v1/auth/colleges", { signal: controller.signal });
    const colleges = (Array.isArray(res) ? res : (res.colleges || [])).filter(
      (c) => !c.is_custom
    );
    const fragment = document.createDocumentFragment();
    fragment.appendChild(buildOption("", "Select your college"));
    for (const c of colleges) {
      fragment.appendChild(buildOption(String(c.id), `${c.name} (${c.code})`));
    }
    fragment.appendChild(buildOption("__other__", "Other"));
    collegeSelect.replaceChildren(fragment);
    setCollegeStatus({ visible: false });
  } catch (err) {
    const message =
      controller.signal.aborted || err.name === "AbortError"
        ? "Timed out while loading colleges. You can retry or select Other."
        : err.message || "Unable to load colleges. You can retry or select Other.";
    collegeSelect.replaceChildren(buildOption("__other__", "Other"));
    setCollegeStatus({
      visible: true,
      message,
      showRetry: true,
      isError: true,
    });
  } finally {
    clearTimeout(timeoutId);
    if (collegeAbortController === controller) {
      collegeAbortController = null;
    }
    collegeSelect.disabled = false;
    collegeSelect.removeAttribute("aria-busy");
    if (retryCollegesBtn) retryCollegesBtn.disabled = false;
    toggleCustomCollege();
  }
}

bindPasswordToggle("password", "toggle-password", "password");
bindPasswordToggle("confirm-password", "toggle-confirm-password", "confirm password");

document.getElementById("signup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  errorBox.classList.add("hidden");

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

  const phoneInput = document.getElementById("phone");
  const phoneValue = phoneInput ? phoneInput.value.trim() : "";

  const payload = {
    full_name: document.getElementById("full-name").value.trim(),
    email: document.getElementById("email").value.trim(),
    phone: phoneValue || null,
    password,
  };

  if (collegeSelect.value === "__other__") {
    const customName = customCollegeInput ? customCollegeInput.value.trim() : "";
    payload.custom_college_name = customName || "Other";
  } else if (collegeSelect.value) {
    payload.college_id = Number(collegeSelect.value);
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
