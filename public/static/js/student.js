import { apiFetch, logout, requireRolePage } from "./api.js?v=d632d72231";
import { renderQRPassSVG } from "./qr.js?v=8b7d5f6978";

requireRolePage("student");

document.getElementById("logout-btn").addEventListener("click", logout);

const downloadQrBtn = document.getElementById("download-qr-btn");
const qrContainer = document.getElementById("qr-svg-container");
const qrCountdownWrap = document.getElementById("qr-countdown-wrap");
const qrCountdownSec = document.getElementById("qr-countdown-sec");
let currentQrPass = null;
let qrRefreshTimerId = null;
let qrCountdownTimerId = null;
let qrRefreshAfterS = 0;
let qrExpiresAtMs = 0;
let qrGraceUntilMs = 0;
let qrRefreshInFlight = false;

// --- Top-left Main Menu Drawer & Section Navigation ---
const menuBtn = document.getElementById("student-menu-btn");
const menuCloseBtn = document.getElementById("student-menu-close");
const navDrawer = document.getElementById("student-nav-drawer");
const navBackdrop = document.getElementById("student-nav-backdrop");
const pageTitle = document.getElementById("student-page-title");
const navItems = Array.from(document.querySelectorAll(".drawer-nav-item[data-section]"));
const sectionPanels = Array.from(document.querySelectorAll("[data-section-panel]"));

const SECTION_TITLES = {
  profile: "Profile",
  scanner: "Participant QR Code",
  history: "History",
};

function setMenuOpen(isOpen) {
  navDrawer.classList.toggle("is-open", isOpen);
  navDrawer.setAttribute("aria-hidden", String(!isOpen));
  navBackdrop.classList.toggle("hidden", !isOpen);
  menuBtn.setAttribute("aria-expanded", String(isOpen));
}

function showSection(sectionKey, updateHash = true) {
  const target = SECTION_TITLES[sectionKey] ? sectionKey : "scanner";
  pageTitle.textContent = SECTION_TITLES[target];

  sectionPanels.forEach((panel) => {
    panel.classList.toggle("hidden", panel.getAttribute("data-section-panel") !== target);
  });

  navItems.forEach((btn) => {
    const active = btn.getAttribute("data-section") === target;
    btn.classList.toggle("is-active", active);
    if (active) {
      btn.setAttribute("aria-current", "page");
    } else {
      btn.removeAttribute("aria-current");
    }
  });

  if (updateHash && window.location.hash !== `#${target}`) {
    window.history.replaceState(null, "", `#${target}`);
  }
}

menuBtn.addEventListener("click", () => {
  const isOpen = navDrawer.classList.contains("is-open");
  setMenuOpen(!isOpen);
});
menuCloseBtn.addEventListener("click", () => setMenuOpen(false));
navBackdrop.addEventListener("click", () => setMenuOpen(false));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && navDrawer.classList.contains("is-open")) {
    setMenuOpen(false);
    menuBtn.focus();
  }
});

navItems.forEach((btn) => {
  btn.addEventListener("click", () => {
    showSection(btn.getAttribute("data-section"));
    setMenuOpen(false);
  });
});

window.addEventListener("hashchange", () => {
  const hashSection = window.location.hash.replace(/^#/, "");
  showSection(hashSection, false);
});

showSection(window.location.hash.replace(/^#/, ""), false);

function downloadQRPassAsPNG() {
  if (!currentQrPass) return;
  const svgEl = document.querySelector("#qr-svg-container svg");
  if (!svgEl) return;

  const svgData = new XMLSerializer().serializeToString(svgEl);
  const svgBlob = new Blob([svgData], { type: "image/svg+xml;charset=utf-8" });
  const url = URL.createObjectURL(svgBlob);

  const img = new Image();
  img.onload = () => {
    const width = 600;
    const height = 700;
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");

    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, width, height);

    ctx.fillStyle = "#0f172a";
    ctx.font = "700 24px -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("ENVISION EVENT PASS", width / 2, 48);

    ctx.drawImage(img, 50, 72, 500, 500);

    ctx.fillStyle = "#475569";
    ctx.font = "500 18px -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif";
    ctx.fillText(`${currentQrPass.student_name} — ${currentQrPass.college_name}`, width / 2, 620);

    URL.revokeObjectURL(url);

    const link = document.createElement("a");
    link.download = "envision-qr-pass.png";
    link.href = canvas.toDataURL("image/png");
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  };
  img.src = url;
}

downloadQrBtn.addEventListener("click", downloadQRPassAsPNG);

function clearQrTimers() {
  if (qrRefreshTimerId !== null) {
    clearTimeout(qrRefreshTimerId);
    qrRefreshTimerId = null;
  }
  if (qrCountdownTimerId !== null) {
    clearInterval(qrCountdownTimerId);
    qrCountdownTimerId = null;
  }
}

function updateQrCountdownDisplay() {
  if (!qrCountdownWrap || !qrCountdownSec) return;
  if (qrRefreshAfterS <= 0 || qrExpiresAtMs <= 0) {
    qrCountdownWrap.classList.add("hidden");
    return;
  }
  const remainingS = Math.max(0, Math.ceil((qrExpiresAtMs - Date.now()) / 1000));
  qrCountdownSec.textContent = String(remainingS);
  qrCountdownWrap.classList.remove("hidden");
}

function computeServerRemainingMs(qrData, fallbackS) {
  const explicitRemainingS = Number(qrData?.remaining_s);
  if (Number.isFinite(explicitRemainingS) && explicitRemainingS > 0) {
    return explicitRemainingS * 1000;
  }
  const parsedExpiry = qrData?.expires_at ? Date.parse(qrData.expires_at) : NaN;
  const parsedServerNow = qrData?.server_time ? Date.parse(qrData.server_time) : NaN;
  if (Number.isFinite(parsedExpiry) && Number.isFinite(parsedServerNow)) {
    return Math.max(1000, Math.min(fallbackS * 1000, parsedExpiry - parsedServerNow));
  }
  return fallbackS * 1000;
}

function scheduleQrRotation(qrData) {
  clearQrTimers();
  const refreshAfter = Number(qrData?.refresh_after_s || 0);
  qrRefreshAfterS = Number.isFinite(refreshAfter) && refreshAfter > 0 ? refreshAfter : 0;

  if (qrRefreshAfterS <= 0) {
    qrExpiresAtMs = 0;
    qrGraceUntilMs = 0;
    if (qrCountdownWrap) qrCountdownWrap.classList.add("hidden");
    return;
  }

  const remainingMs = computeServerRemainingMs(qrData, qrRefreshAfterS);
  const nowMs = Date.now();
  qrExpiresAtMs = nowMs + remainingMs;
  qrGraceUntilMs = qrExpiresAtMs + qrRefreshAfterS * 1000;

  if (document.visibilityState !== "visible") {
    updateQrCountdownDisplay();
    return;
  }

  const delayMs = Math.max(1000, remainingMs + 250);
  updateQrCountdownDisplay();
  qrCountdownTimerId = setInterval(updateQrCountdownDisplay, 1000);
  qrRefreshTimerId = setTimeout(() => {
    refreshQRPass();
  }, delayMs);
}

function renderQrData(qrData) {
  document.getElementById("student-name").textContent = qrData.student_name || "—";
  document.getElementById("college-name").textContent = qrData.college_name || "—";
  qrContainer.innerHTML = renderQRPassSVG(qrData.qr_token);
  const hasSvg = Boolean(qrContainer.querySelector("svg"));
  currentQrPass = hasSvg ? qrData : null;
  downloadQrBtn.disabled = !hasSvg;
  if (hasSvg) {
    scheduleQrRotation(qrData);
  } else {
    clearQrTimers();
    if (qrCountdownWrap) qrCountdownWrap.classList.add("hidden");
  }
}

async function refreshQRPass() {
  if (qrRefreshInFlight) return;
  qrRefreshInFlight = true;
  const errorBox = document.getElementById("student-error");
  try {
    const qrData = await apiFetch("/api/v1/students/me/qr", { cache: "no-store" });
    errorBox.classList.add("hidden");
    renderQrData(qrData);
  } catch (err) {
    errorBox.textContent = err.message || "Unable to refresh QR pass";
    errorBox.classList.remove("hidden");
    clearQrTimers();
    if (currentQrPass && (qrRefreshAfterS <= 0 || Date.now() < qrGraceUntilMs)) {
      updateQrCountdownDisplay();
      if (qrRefreshAfterS > 0) {
        qrCountdownTimerId = setInterval(updateQrCountdownDisplay, 1000);
        qrRefreshTimerId = setTimeout(() => {
          refreshQRPass();
        }, 3000);
      }
    } else {
      qrContainer.innerHTML = renderQRPassSVG("");
      currentQrPass = null;
      downloadQrBtn.disabled = true;
      if (qrCountdownWrap) qrCountdownWrap.classList.add("hidden");
    }
  } finally {
    qrRefreshInFlight = false;
  }
}

qrContainer.addEventListener("click", (e) => {
  if (e.target.closest("[data-qr-retry]")) {
    refreshQRPass();
  }
});

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") {
    clearQrTimers();
    return;
  }
  if (!currentQrPass) {
    refreshQRPass();
    return;
  }
  if (qrRefreshAfterS <= 0) return;
  if (Date.now() >= qrExpiresAtMs - 1000) {
    refreshQRPass();
  } else {
    clearQrTimers();
    const remainingMs = Math.max(1000, qrExpiresAtMs - Date.now() + 250);
    updateQrCountdownDisplay();
    qrCountdownTimerId = setInterval(updateQrCountdownDisplay, 1000);
    qrRefreshTimerId = setTimeout(() => {
      refreshQRPass();
    }, remainingMs);
  }
});

window.addEventListener("pagehide", clearQrTimers);

async function loadStudentDashboard() {
  const errorBox = document.getElementById("student-error");
  const [profileRes, qrRes, historyRes] = await Promise.allSettled([
    apiFetch("/api/v1/students/me"),
    apiFetch("/api/v1/students/me/qr", { cache: "no-store" }),
    apiFetch("/api/v1/students/me/participation"),
  ]);

  if (profileRes.status === "fulfilled") {
    const profileData = profileRes.value;
    document.getElementById("student-phone").textContent = profileData.phone || "—";
    document.getElementById("student-cc-code").textContent = profileData.cc_code || "—";
  }

  if (qrRes.status === "fulfilled") {
    errorBox.classList.add("hidden");
    renderQrData(qrRes.value);
  } else {
    errorBox.textContent = qrRes.reason?.message || "Unable to load QR pass";
    errorBox.classList.remove("hidden");
    qrContainer.innerHTML = renderQRPassSVG("");
    downloadQrBtn.disabled = true;
  }

  const tbody = document.getElementById("participation-tbody");
  if (historyRes.status === "fulfilled") {
    const historyData = historyRes.value;
    if (!historyData.participations || historyData.participations.length === 0) {
      tbody.innerHTML = '<tr><td colspan="2" class="muted">No game participations recorded yet.</td></tr>';
    } else {
      tbody.innerHTML = historyData.participations
        .map((item, idx) => `
          <tr>
            <td class="mono">${idx + 1}</td>
            <td><strong>${escapeHtml(item.game_name)}</strong></td>
          </tr>
        `)
        .join("");
    }
  } else {
    tbody.innerHTML = '<tr><td colspan="2" class="muted">Unable to load participation history.</td></tr>';
  }
}

function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

loadStudentDashboard();
