import { apiFetch, logout, requireRolePage } from "./api.js";
import { renderQRPassSVG } from "./qr.js";

requireRolePage("student");

document.getElementById("logout-btn").addEventListener("click", logout);

const downloadQrBtn = document.getElementById("download-qr-btn");
let currentQrPass = null;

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

let qrRefreshTimer = null;

function scheduleQrRefresh(refreshAfterSeconds) {
  if (qrRefreshTimer) clearTimeout(qrRefreshTimer);
  const waitMs = Math.max(12, Number(refreshAfterSeconds || 30) - 5) * 1000;
  qrRefreshTimer = setTimeout(() => {
    if (document.visibilityState === "visible") {
      refreshQrPass();
    } else {
      scheduleQrRefresh(refreshAfterSeconds);
    }
  }, waitMs);
}

async function refreshQrPass() {
  try {
    const qrData = await apiFetch("/api/v1/students/me/qr");
    document.getElementById("qr-svg-container").innerHTML = renderQRPassSVG(qrData.qr_token);
    currentQrPass = qrData;
    downloadQrBtn.disabled = false;
    scheduleQrRefresh(qrData.refresh_after_s);
  } catch (_) {
    scheduleQrRefresh(10);
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && currentQrPass) {
    refreshQrPass();
  }
});

async function loadStudentDashboard() {
  const errorBox = document.getElementById("student-error");
  try {
    const [profileData, qrData, historyData] = await Promise.all([
      apiFetch("/api/v1/students/me"),
      apiFetch("/api/v1/students/me/qr"),
      apiFetch("/api/v1/students/me/participation"),
    ]);

    document.getElementById("student-name").textContent = qrData.student_name;
    document.getElementById("college-name").textContent = qrData.college_name;
    document.getElementById("student-phone").textContent = profileData.phone || "—";
    document.getElementById("student-cc-code").textContent = profileData.cc_code || "—";
    document.getElementById("qr-svg-container").innerHTML = renderQRPassSVG(qrData.qr_token);
    currentQrPass = qrData;
    downloadQrBtn.disabled = false;
    scheduleQrRefresh(qrData.refresh_after_s);

    const tbody = document.getElementById("participation-tbody");
    if (!historyData.participations || historyData.participations.length === 0) {
      tbody.innerHTML = '<tr><td colspan="2" class="muted">No game participations recorded yet.</td></tr>';
      return;
    }

    tbody.innerHTML = historyData.participations
      .map((item, idx) => `
          <tr>
            <td class="mono">${idx + 1}</td>
            <td><strong>${escapeHtml(item.game_name)}</strong></td>
          </tr>
        `)
      .join("");
  } catch (err) {
    errorBox.textContent = err.message || "Unable to load student dashboard";
    errorBox.classList.remove("hidden");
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
