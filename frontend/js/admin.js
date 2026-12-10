import { apiFetch, logout, requireRolePage } from "./api.js";

requireRolePage("admin");

document.getElementById("logout-btn").addEventListener("click", logout);
document.getElementById("refresh-btn").addEventListener("click", loadAdminDashboard);

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

async function loadAdminDashboard() {
  const errorBox = document.getElementById("admin-error");
  const winnerBanner = document.getElementById("winner-banner");
  errorBox.classList.add("hidden");

  try {
    const [dashboard, recordsData, auditLogs] = await Promise.all([
      apiFetch("/api/v1/admin/dashboard"),
      apiFetch("/api/v1/admin/leaderboard/students"),
      apiFetch("/api/v1/admin/audit-logs"),
    ]);

    document.getElementById("stat-colleges").textContent = dashboard.total_participating_colleges;
    document.getElementById("stat-students").textContent = dashboard.total_registered_students;
    document.getElementById("stat-games").textContent = dashboard.total_games;
    document.getElementById("stat-participations").textContent = dashboard.total_participation_records;
    document.getElementById("stat-points").textContent = dashboard.total_points_distributed;

    const w = dashboard.winner_status;
    winnerBanner.classList.remove("hidden", "alert-success", "alert-warning");
    if (w.status === "tie") {
      winnerBanner.classList.add("alert-warning");
      winnerBanner.innerHTML = `<strong>Tie Detected:</strong> ${escapeHtml(w.message)}<br><small>${escapeHtml(w.tie_breaking_rule)}</small>`;
    } else if (w.status === "winner_declared" && w.winning_college) {
      winnerBanner.classList.add("alert-success");
      winnerBanner.innerHTML = `<strong>Leading / Winning College:</strong> ${escapeHtml(w.winning_college.college_name)} (${w.highest_points} points)`;
    } else {
      winnerBanner.classList.add("alert-warning");
      winnerBanner.textContent = w.message;
    }

    const lbBody = document.getElementById("college-leaderboard-tbody");
    if (!dashboard.college_leaderboard || dashboard.college_leaderboard.length === 0) {
      lbBody.innerHTML = '<tr><td colspan="5" class="muted">No colleges registered.</td></tr>';
    } else {
      lbBody.innerHTML = dashboard.college_leaderboard
        .map((c) => `
          <tr>
            <td><strong>#${c.rank}</strong></td>
            <td>${escapeHtml(c.college_name)} <span class="muted">(${escapeHtml(c.college_code)})</span></td>
            <td><strong>${c.total_points}</strong></td>
            <td>${c.total_participating_students}</td>
            <td>${c.total_game_participations}</td>
          </tr>
        `)
        .join("");
    }

    const recBody = document.getElementById("individual-records-tbody");
    if (!recordsData.records || recordsData.records.length === 0) {
      recBody.innerHTML = '<tr><td colspan="8" class="muted">No participation records yet.</td></tr>';
    } else {
      recBody.innerHTML = recordsData.records
        .map((r) => {
          const resultLabel = r.result === "winner" ? "Winner" : "Participated";
          const statusPill = r.is_valid
            ? '<span class="pill pill-winner">Valid</span>'
            : '<span class="pill pill-invalid">Reversed</span>';
          const toggleLabel = r.is_valid ? "Reverse" : "Restore";
          const nextResult = r.result === "winner" ? "participant" : "winner";
          const switchLabel = r.result === "winner" ? "Set 5 pts" : "Set Winner (10)";
          return `
            <tr>
              <td>${escapeHtml(r.student_name)}</td>
              <td>${escapeHtml(r.college_name)}</td>
              <td>${escapeHtml(r.game_name)}</td>
              <td>${resultLabel}</td>
              <td><strong>${r.is_valid ? r.points : 0}</strong></td>
              <td>${statusPill}</td>
              <td>${escapeHtml(r.volunteer_name)}</td>
              <td>
                <button class="btn btn-secondary btn-sm" data-action="toggle-valid" data-id="${r.participation_id}" data-valid="${!r.is_valid}">${toggleLabel}</button>
                <button class="btn btn-secondary btn-sm" data-action="switch-result" data-id="${r.participation_id}" data-result="${nextResult}">${switchLabel}</button>
              </td>
            </tr>
          `;
        })
        .join("");
    }

    const auditBody = document.getElementById("audit-logs-tbody");
    if (!auditLogs || auditLogs.length === 0) {
      auditBody.innerHTML = '<tr><td colspan="5" class="muted">No audit logs yet.</td></tr>';
    } else {
      auditBody.innerHTML = auditLogs
        .slice(0, 20)
        .map((a) => `
          <tr>
            <td>${escapeHtml(a.created_at)}</td>
            <td>${escapeHtml(a.actor_name || "System")}</td>
            <td><code>${escapeHtml(a.action)}</code></td>
            <td>${escapeHtml(a.entity_type)} #${a.entity_id ?? "-"}</td>
            <td><code>${escapeHtml(JSON.stringify(a.details))}</code></td>
          </tr>
        `)
        .join("");
    }
  } catch (err) {
    errorBox.textContent = err.message || "Failed to load admin dashboard";
    errorBox.classList.remove("hidden");
  }
}

document.getElementById("individual-records-tbody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const id = btn.getAttribute("data-id");
  const action = btn.getAttribute("data-action");
  const payload = {};
  if (action === "toggle-valid") {
    payload.is_valid = btn.getAttribute("data-valid") === "true";
  } else if (action === "switch-result") {
    payload.result = btn.getAttribute("data-result");
  }
  try {
    await apiFetch(`/api/v1/admin/participation/${id}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
    await loadAdminDashboard();

// --- Admin Create Student / Volunteer ---
const newRoleSelect = document.getElementById("new-role");
const newCollegeWrap = document.getElementById("new-college-wrap");
const newGamesWrap = document.getElementById("new-games-wrap");
const newCollegeSelect = document.getElementById("new-college");
const newGamesSelect = document.getElementById("new-games");
const createUserAlert = document.getElementById("create-user-alert");

async function loadUserCreationOptions() {
  try {
    const [colleges, games] = await Promise.all([
      apiFetch("/api/v1/auth/colleges"),
      apiFetch("/api/v1/admin/games"),
    ]);
    newCollegeSelect.innerHTML = colleges
      .map((c) => `<option value="${c.id}">${escapeHtml(c.name)} (${escapeHtml(c.code)})</option>`)
      .join("");
    newGamesSelect.innerHTML = games
      .map((g) => `<option value="${g.game_id}">${escapeHtml(g.game_name)} (${escapeHtml(g.category)})</option>`)
      .join("");
  } catch (_) {}
}

newRoleSelect.addEventListener("change", () => {
  const isVolunteer = newRoleSelect.value === "volunteer";
  newCollegeWrap.classList.toggle("hidden", isVolunteer);
  newGamesWrap.classList.toggle("hidden", !isVolunteer);
});

document.getElementById("create-user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  createUserAlert.classList.add("hidden");

  const role = newRoleSelect.value;
  const payload = {
    full_name: document.getElementById("new-name").value.trim(),
    email: document.getElementById("new-email").value.trim(),
    password: document.getElementById("new-password").value,
    role,
  };
  if (role === "student") {
    payload.college_id = Number(newCollegeSelect.value);
  } else {
    payload.game_ids = Array.from(newGamesSelect.selectedOptions).map((opt) => Number(opt.value));
  }

  try {
    const created = await apiFetch("/api/v1/admin/users", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    createUserAlert.className = "alert alert-success";
    createUserAlert.textContent =
      created.role === "student"
        ? `Created student ${created.full_name} (QR: ${created.qr_token})`
        : `Created volunteer ${created.full_name} (Assigned games: ${created.assigned_game_ids.length})`;
    createUserAlert.classList.remove("hidden");
    e.target.reset();
    newRoleSelect.dispatchEvent(new Event("change"));
    await loadAdminDashboard();
  } catch (err) {
    createUserAlert.className = "alert alert-error";
    createUserAlert.textContent = err.message || "Failed to create account";
    createUserAlert.classList.remove("hidden");
  }
});

loadUserCreationOptions();
  } catch (err) {
    const errorBox = document.getElementById("admin-error");
    errorBox.textContent = err.message || "Failed to update record";
    errorBox.classList.remove("hidden");
  }
});

loadAdminDashboard();

// --- Admin Create Student / Volunteer ---
const newRoleSelect = document.getElementById("new-role");
const newCollegeWrap = document.getElementById("new-college-wrap");
const newGamesWrap = document.getElementById("new-games-wrap");
const newCollegeSelect = document.getElementById("new-college");
const newGamesSelect = document.getElementById("new-games");
const createUserAlert = document.getElementById("create-user-alert");

async function loadUserCreationOptions() {
  try {
    const [colleges, games] = await Promise.all([
      apiFetch("/api/v1/auth/colleges"),
      apiFetch("/api/v1/admin/games"),
    ]);
    newCollegeSelect.innerHTML = colleges
      .map((c) => `<option value="${c.id}">${escapeHtml(c.name)} (${escapeHtml(c.code)})</option>`)
      .join("");
    newGamesSelect.innerHTML = games
      .map((g) => `<option value="${g.game_id}">${escapeHtml(g.game_name)} (${escapeHtml(g.category)})</option>`)
      .join("");
  } catch (_) {}
}

newRoleSelect.addEventListener("change", () => {
  const isVolunteer = newRoleSelect.value === "volunteer";
  newCollegeWrap.classList.toggle("hidden", isVolunteer);
  newGamesWrap.classList.toggle("hidden", !isVolunteer);
});

document.getElementById("create-user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  createUserAlert.classList.add("hidden");

  const role = newRoleSelect.value;
  const payload = {
    full_name: document.getElementById("new-name").value.trim(),
    email: document.getElementById("new-email").value.trim(),
    password: document.getElementById("new-password").value,
    role,
  };
  if (role === "student") {
    payload.college_id = Number(newCollegeSelect.value);
  } else {
    payload.game_ids = Array.from(newGamesSelect.selectedOptions).map((opt) => Number(opt.value));
  }

  try {
    const created = await apiFetch("/api/v1/admin/users", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    createUserAlert.className = "alert alert-success";
    createUserAlert.textContent =
      created.role === "student"
        ? `Created student ${created.full_name} (QR: ${created.qr_token})`
        : `Created volunteer ${created.full_name} (Assigned games: ${created.assigned_game_ids.length})`;
    createUserAlert.classList.remove("hidden");
    e.target.reset();
    newRoleSelect.dispatchEvent(new Event("change"));
    await loadAdminDashboard();
  } catch (err) {
    createUserAlert.className = "alert alert-error";
    createUserAlert.textContent = err.message || "Failed to create account";
    createUserAlert.classList.remove("hidden");
  }
});

loadUserCreationOptions();
