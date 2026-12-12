import { apiFetch, logout, requireRolePage } from "./api.js";
import { renderQRPassSVG } from "./qr.js";

requireRolePage("student");

document.getElementById("logout-btn").addEventListener("click", logout);

const downloadQrBtn = document.getElementById("download-qr-btn");
let currentQrPass = null;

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

    ctx.fillStyle = "#0f172a";
    ctx.font = "700 26px ui-monospace, SFMono-Regular, Menlo, monospace";
    ctx.fillText(currentQrPass.qr_token, width / 2, 616);

    ctx.fillStyle = "#475569";
    ctx.font = "500 18px -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif";
    ctx.fillText(`${currentQrPass.student_name} — ${currentQrPass.college_name}`, width / 2, 652);

    URL.revokeObjectURL(url);

    const link = document.createElement("a");
    link.download = `envision-qr-${currentQrPass.qr_token}.png`;
    link.href = canvas.toDataURL("image/png");
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  };
  img.src = url;
}

downloadQrBtn.addEventListener("click", downloadQRPassAsPNG);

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
    currentQrPass = qrData;
    downloadQrBtn.disabled = false;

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
