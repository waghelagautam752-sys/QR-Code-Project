import { apiFetch, logout, requireRolePage } from "./api.js";
import { renderQRPassSVG } from "./qr.js";

requireRolePage("student");

document.getElementById("logout-btn").addEventListener("click", logout);

async function loadStudentDashboard() {
  const errorBox = document.getElementById("student-error");
  try {
    const [qrData, historyData] = await Promise.all([
      apiFetch("/api/v1/students/me/qr"),
      apiFetch("/api/v1/students/me/participation"),
    ]);

    document.getElementById("student-name").textContent = qrData.student_name;
    document.getElementById("college-name").textContent = qrData.college_name;
    document.getElementById("qr-svg-container").innerHTML = renderQRPassSVG(qrData.qr_token);
    document.getElementById("qr-token-text").textContent = qrData.qr_token;

    const tbody = document.getElementById("participation-tbody");
    if (!historyData.participations || historyData.participations.length === 0) {
      tbody.innerHTML = '<tr><td colspan="3" class="muted">No game participations recorded yet.</td></tr>';
      return;
    }

    tbody.innerHTML = historyData.participations
      .map((item) => {
        const pillClass = item.result === "Winner" ? "pill-winner" : "pill-participated";
        return `
          <tr>
            <td><strong>${escapeHtml(item.game_name)}</strong></td>
            <td><span class="pill ${pillClass}">${escapeHtml(item.result)}</span></td>
            <td><strong>${Number(item.points_earned)}</strong></td>
          </tr>
        `;
      })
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
