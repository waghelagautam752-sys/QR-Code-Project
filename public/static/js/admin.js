import { apiFetch, getToken, logout, refreshAccessToken, requireRolePage } from "./api.js?v=e7440c66ef";

requireRolePage("admin");

document.getElementById("logout-btn").addEventListener("click", logout);

const errorBox = document.getElementById("admin-error");
const statusBox = document.getElementById("admin-status");

// Cached reference lists for modals and tables
let cachedColleges = [];
let cachedCCCodes = [];
let cachedGames = [];
let cachedStudents = [];
let cachedVolunteers = [];
let activeSection = "home";
let refreshInFlight = false;

// Pagination state
const PARTICIPATIONS_PAGE_SIZE = 25;
const USERS_PAGE_SIZE = 50;
let participationsPage = 1;
let participationsTotal = 0;
let studentsOffset = 0;
let studentsTotal = 0;
let volunteersOffset = 0;
let volunteersTotal = 0;

// Live Graph SSE + ETag snapshot fallback state
let liveEventSource = null;
let livePollTimerId = null;
let liveReconnectTimerId = null;
let liveReconnectDelayMs = 2000;
let liveSnapshotEtag = null;
let liveForcePolling = false;
let liveLastRecords = null;
let liveLastAuditLogs = [];

const SECTION_META = {
  home: {
    kicker: "01 // HOME & LIVE GRAPH",
    title: "College Competition Dashboard",
    subtitle: "Live college rankings, valid participations, and winner tracking.",
  },
  students: {
    kicker: "02 // COLLEGE MANAGEMENT",
    title: "Add College",
    subtitle: "Add colleges available during student registration.",
  },
  volunteers: {
    kicker: "03 // VOLUNTEER MANAGEMENT",
    title: "Add Volunteer",
    subtitle: "Create volunteer accounts, assign games, and view admin activity.",
  },
  games: {
    kicker: "04 // GAMES MANAGEMENT",
    title: "Add Games",
    subtitle: "Create, edit, or delete games available for volunteers.",
  },
  activity: {
    kicker: "05 // ACTIVITY LOG",
    title: "Admin Activity Log",
    subtitle: "Plain-English record of real administrator actions.",
  },
  reset: {
    kicker: "06 // RESET CONTROL",
    title: "Reset Navigation",
    subtitle: "Reset competition scores and participation records.",
  },
};

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function showError(message) {
  errorBox.textContent = message;
  errorBox.classList.remove("hidden");
  statusBox.classList.add("hidden");
}

function showStatus(message) {
  statusBox.textContent = message;
  statusBox.classList.remove("hidden");
  errorBox.classList.add("hidden");
}

function clearBanners() {
  errorBox.classList.add("hidden");
  statusBox.classList.add("hidden");
}

function formatTime(value) {
  if (!value) return "—";
  return String(value).replace("T", " ").slice(0, 19);
}

// --- Top-Left Menu Drawer & Section Routing ---
const menuBtn = document.getElementById("admin-menu-btn");
const menuCloseBtn = document.getElementById("admin-menu-close");
const navDrawer = document.getElementById("admin-nav-drawer");
const navBackdrop = document.getElementById("admin-nav-backdrop");
const navItems = Array.from(document.querySelectorAll(".drawer-nav-item[data-section]"));
const sectionPanels = Array.from(document.querySelectorAll("[data-section-panel]"));

function setMenuOpen(isOpen) {
  navDrawer.classList.toggle("is-open", isOpen);
  navDrawer.setAttribute("aria-hidden", String(!isOpen));
  navBackdrop.classList.toggle("hidden", !isOpen);
  menuBtn.setAttribute("aria-expanded", String(isOpen));
}

function showSection(sectionKey, updateHash = true) {
  const target = SECTION_META[sectionKey] ? sectionKey : "home";
  activeSection = target;
  document.getElementById("admin-page-kicker").textContent = SECTION_META[target].kicker;
  document.getElementById("admin-page-title").textContent = SECTION_META[target].title;
  document.getElementById("admin-page-subtitle").textContent = SECTION_META[target].subtitle;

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

  if (target === "home" && document.visibilityState === "visible") {
    startLiveSync();
  } else {
    stopLiveSync();
  }

  loadActiveSection(false);
}

menuBtn.addEventListener("click", () => setMenuOpen(!navDrawer.classList.contains("is-open")));
menuCloseBtn.addEventListener("click", () => setMenuOpen(false));
navBackdrop.addEventListener("click", () => setMenuOpen(false));

navItems.forEach((btn) => {
  btn.addEventListener("click", () => {
    clearBanners();
    showSection(btn.getAttribute("data-section"));
    setMenuOpen(false);
  });
});

window.addEventListener("hashchange", () => {
  showSection(window.location.hash.replace(/^#/, ""), false);
});

// --- Modal Helpers ---
function openModal(id) {
  document.getElementById(id).classList.remove("hidden");
}

function closeModal(id) {
  document.getElementById(id).classList.add("hidden");
}

function isAnyModalOpen() {
  return Boolean(document.querySelector(".env-modal-backdrop:not(.hidden)"));
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (navDrawer.classList.contains("is-open")) {
      setMenuOpen(false);
      menuBtn.focus();
    }
    document.querySelectorAll(".env-modal-backdrop:not(.hidden)").forEach((m) => m.classList.add("hidden"));
  }
});

// Click backdrop to close non-destructive modals
["modal-volunteer-created", "modal-edit-cc", "modal-edit-student", "modal-edit-volunteer", "modal-edit-game"].forEach((id) => {
  const el = document.getElementById(id);
  el.addEventListener("click", (e) => {
    if (e.target === el) closeModal(id);
  });
});

// --- Live College SVG Bar Graph ---
function renderLiveCollegeGraph(colleges, winnerStatus) {
  const container = document.getElementById("live-college-graph");
  const updatedEl = document.getElementById("live-graph-updated");
  updatedEl.textContent = `UPDATED ${new Date().toLocaleTimeString()}`;

  if (!colleges || colleges.length === 0) {
    container.innerHTML = '<p class="muted">No colleges registered yet.</p>';
    return;
  }

  const maxPoints = Math.max(10, ...colleges.map((c) => Number(c.total_points) || 0));
  const topPoints = Math.max(...colleges.map((c) => Number(c.total_points) || 0));
  const isTie = Boolean(winnerStatus && winnerStatus.is_tie && topPoints > 0);
  const winningId = winnerStatus && winnerStatus.winning_college ? winnerStatus.winning_college.college_id : null;

  const rowHeight = 56;
  const labelWidth = 175;
  const rightPad = 140;
  const viewW = 760;
  const barMaxW = viewW - labelWidth - rightPad;
  const viewH = colleges.length * rowHeight + 34;

  const rowsSvg = colleges
    .map((c, idx) => {
      const pts = Number(c.total_points) || 0;
      const pct = maxPoints > 0 ? pts / maxPoints : 0;
      const barW = Math.max(pts > 0 ? 18 : 4, Math.round(pct * barMaxW));
      const y = idx * rowHeight + 24;
      const isLeader = topPoints > 0 && (c.college_id === winningId || (isTie && pts === topPoints));
      const fill = isLeader ? "url(#env-bar-gold)" : "url(#env-bar-blaze)";
      const badgeText = isLeader ? (isTie ? "TIE LEADER" : "WINNING") : `#${c.rank}`;
      const badgeFill = isLeader ? "#FFD60A" : "rgba(255,140,0,0.22)";
      const badgeTextColor = isLeader ? "#070404" : "#FFD60A";
      const displayName = c.college_name.length > 21 ? `${c.college_name.slice(0, 19)}…` : c.college_name;

      return `
        <g class="live-graph-row ${isLeader ? "is-leader" : ""}" transform="translate(0, ${y})">
          <text x="0" y="13" fill="#FFFDF7" font-family="Space Grotesk, sans-serif" font-size="13" font-weight="700">${escapeHtml(displayName)}</text>
          <text x="0" y="29" fill="#C2A89C" font-family="JetBrains Mono, monospace" font-size="10">${escapeHtml(c.college_code)} · ${c.total_participating_students} std · ${c.total_game_participations} plays</text>
          <rect x="${labelWidth}" y="4" width="${barMaxW}" height="24" rx="4" fill="rgba(255,255,255,0.06)" stroke="rgba(255,140,0,0.22)" stroke-width="1" />
          <rect class="live-graph-bar" x="${labelWidth}" y="4" width="${barW}" height="24" rx="4" fill="${fill}" />
          <text x="${labelWidth + barW + 10}" y="20" fill="${isLeader ? "#FFD60A" : "#FFFDF7"}" font-family="JetBrains Mono, monospace" font-size="12" font-weight="700">${pts} pts</text>
          <rect x="${viewW - 82}" y="6" width="80" height="20" rx="3" fill="${badgeFill}" />
          <text x="${viewW - 42}" y="20" text-anchor="middle" fill="${badgeTextColor}" font-family="JetBrains Mono, monospace" font-size="10" font-weight="700">${escapeHtml(badgeText)}</text>
        </g>
      `;
    })
    .join("");

  container.innerHTML = `
    <svg class="live-graph-svg" viewBox="0 0 ${viewW} ${viewH}" role="img" aria-label="Live college points bar chart">
      <defs>
        <linearGradient id="env-bar-gold" x1="0" y1="0" x2="1" y2="0">
          <stop offset="0%" stop-color="#FF8C00" />
          <stop offset="55%" stop-color="#FFD60A" />
          <stop offset="100%" stop-color="#FFF59D" />
        </linearGradient>
        <linearGradient id="env-bar-blaze" x1="0" y1="0" x2="1" y2="0">
          <stop offset="0%" stop-color="#FF1744" />
          <stop offset="65%" stop-color="#FF3D00" />
          <stop offset="100%" stop-color="#FF8C00" />
        </linearGradient>
      </defs>
      <text x="${labelWidth}" y="12" fill="#C2A89C" font-family="JetBrains Mono, monospace" font-size="10">0 PTS</text>
      <text x="${labelWidth + barMaxW}" y="12" text-anchor="end" fill="#C2A89C" font-family="JetBrains Mono, monospace" font-size="10">SCALE: ${maxPoints} PTS</text>
      ${rowsSvg}
    </svg>
  `;
}

function updatePaginationControls(prevBtnId, nextBtnId, infoId, { page, totalPages, total }) {
  const prevBtn = document.getElementById(prevBtnId);
  const nextBtn = document.getElementById(nextBtnId);
  const infoEl = document.getElementById(infoId);
  const safeTotalPages = Math.max(1, totalPages);
  const safePage = Math.max(1, Math.min(page, safeTotalPages));
  if (prevBtn) prevBtn.disabled = safePage <= 1;
  if (nextBtn) nextBtn.disabled = safePage >= safeTotalPages;
  if (infoEl) infoEl.textContent = `Page ${safePage} of ${safeTotalPages} (${total} total)`;
}

function setLiveBadge(text, variant = "winner") {
  const badge = document.getElementById("live-stream-badge");
  if (!badge) return;
  badge.textContent = text;
  badge.className = `pill pill-${variant}`;
}

function renderDashboardMetrics(dashboard) {
  if (!dashboard) return;
  document.getElementById("stat-colleges").textContent = dashboard.total_participating_colleges ?? 0;
  document.getElementById("stat-students").textContent = dashboard.total_registered_students ?? 0;
  document.getElementById("stat-games").textContent = dashboard.total_games ?? 0;
  document.getElementById("stat-participations").textContent = dashboard.total_participation_records ?? 0;
  document.getElementById("stat-points").textContent = dashboard.total_points_distributed ?? 0;

  const winnerBanner = document.getElementById("winner-banner");
  const w = dashboard.winner_status;
  if (w) {
    winnerBanner.classList.remove("hidden", "alert-success", "alert-warning");
    if (w.status === "tie") {
      winnerBanner.classList.add("alert-warning");
      winnerBanner.innerHTML = `<strong>Tie Detected:</strong> ${escapeHtml(w.message)}<br><small>${escapeHtml(w.tie_breaking_rule)}</small>`;
    } else if (w.status === "winner_declared" && w.winning_college) {
      winnerBanner.classList.add("alert-success");
      winnerBanner.innerHTML = `<strong>Currently Winning College:</strong> ${escapeHtml(w.winning_college.college_name)} (${w.highest_points} points)`;
    } else {
      winnerBanner.classList.add("alert-warning");
      winnerBanner.textContent = w.message;
    }
  }

  renderLiveCollegeGraph(dashboard.college_leaderboard || [], w);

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
}

function renderParticipationsTable(recordsData) {
  const recBody = document.getElementById("individual-records-tbody");
  const countPill = document.getElementById("participations-count-pill");
  const items = recordsData?.records || recordsData?.items || [];
  participationsTotal = Number(recordsData?.total ?? items.length);
  const pageSize = Number(recordsData?.page_size || PARTICIPATIONS_PAGE_SIZE);
  const currentPage = Number(recordsData?.page || participationsPage);
  participationsPage = currentPage;

  if (countPill) countPill.textContent = `${participationsTotal} RECORDS`;
  updatePaginationControls("participations-prev-btn", "participations-next-btn", "participations-page-info", {
    page: currentPage,
    totalPages: Math.ceil(participationsTotal / pageSize),
    total: participationsTotal,
  });

  if (!recBody) return;
  if (items.length === 0) {
    recBody.innerHTML = '<tr><td colspan="8" class="muted">No participation records yet.</td></tr>';
    return;
  }
  recBody.innerHTML = items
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
          <td class="inline-actions">
            <button class="btn btn-secondary btn-sm" data-action="toggle-valid" data-id="${r.participation_id}" data-valid="${!r.is_valid}">${toggleLabel}</button>
            <button class="btn btn-secondary btn-sm" data-action="switch-result" data-id="${r.participation_id}" data-result="${nextResult}">${switchLabel}</button>
          </td>
        </tr>
      `;
    })
    .join("");
}

// --- Render Helpers ---
function renderHome(dashboard, recordsData) {
  renderDashboardMetrics(dashboard);
  if (recordsData) {
    liveLastRecords = recordsData;
    renderParticipationsTable(recordsData);
  }
}

function renderCCCodes(ccCodes) {
  const tbody = document.getElementById("cc-codes-tbody");
  if (!tbody) return;
  if (!ccCodes || ccCodes.length === 0) {
    tbody.innerHTML = '<tr><td colspan="4" class="muted">No CC codes configured.</td></tr>';
    return;
  }
  tbody.innerHTML = ccCodes
    .map((cc) => `
      <tr>
        <td><strong>${escapeHtml(cc.name)}</strong></td>
        <td class="mono">${escapeHtml(cc.code)}</td>
        <td class="mono">${cc.student_count}</td>
        <td class="inline-actions">
          <button class="btn btn-secondary btn-sm" type="button" data-cc-action="edit" data-id="${cc.id}">Edit</button>
          <button class="btn btn-danger btn-sm" type="button" data-cc-action="delete" data-id="${cc.id}" ${cc.student_count > 0 ? 'title="Cannot delete while students are assigned"' : ""}>Delete</button>
        </td>
      </tr>
    `)
    .join("");
}

function renderStudentsTables(students, total = students.length) {
  studentsTotal = Number(total ?? students.length);
  const countPill = document.getElementById("students-count-pill");
  if (countPill) countPill.textContent = `${studentsTotal} STUDENTS`;
  const resetCountPill = document.getElementById("reset-students-count");
  if (resetCountPill) resetCountPill.textContent = `${studentsTotal} STUDENTS`;

  updatePaginationControls("students-prev-btn", "students-next-btn", "students-page-info", {
    page: Math.floor(studentsOffset / USERS_PAGE_SIZE) + 1,
    totalPages: Math.ceil(studentsTotal / USERS_PAGE_SIZE),
    total: studentsTotal,
  });

  const adminBody = document.getElementById("admin-students-tbody");
  const resetBody = document.getElementById("reset-students-tbody");

  if (!students || students.length === 0) {
    if (adminBody) adminBody.innerHTML = '<tr><td colspan="10" class="muted">No students registered yet.</td></tr>';
    if (resetBody) resetBody.innerHTML = '<tr><td colspan="10" class="muted">No students registered yet.</td></tr>';
    return;
  }

  if (adminBody) {
    adminBody.innerHTML = students
    .map((s, idx) => `
      <tr>
        <td class="mono">${studentsOffset + idx + 1}</td>
        <td><strong>${escapeHtml(s.full_name)}</strong></td>
        <td class="mono">${escapeHtml(s.email)}</td>
        <td class="mono">${escapeHtml(s.phone || "—")}</td>
        <td>${escapeHtml(s.college_name || "—")}</td>
        <td class="mono">${escapeHtml(s.cc_code || "—")}</td>
        <td class="mono">${escapeHtml(s.qr_token || s.static_qr_code || "—")}</td>
        <td class="mono">${s.total_participations ?? 0}</td>
        <td class="mono"><strong>${s.total_points ?? 0}</strong></td>
        <td><button class="btn btn-secondary btn-sm" type="button" data-student-edit="${s.id}">Edit</button></td>
      </tr>
    `)
    .join("");

  }

  if (resetBody) {
    resetBody.innerHTML = students
    .map((s, idx) => `
      <tr>
        <td class="mono">${studentsOffset + idx + 1}</td>
        <td><strong>${escapeHtml(s.full_name)}</strong></td>
        <td class="mono">${escapeHtml(s.email)}</td>
        <td class="mono">${escapeHtml(s.phone || "—")}</td>
        <td>${escapeHtml(s.college_name || "—")}</td>
        <td class="mono">${escapeHtml(s.cc_code || "—")}</td>
        <td class="mono">${escapeHtml(s.qr_token || s.static_qr_code || "—")}</td>
        <td class="mono">${s.total_participations ?? 0}</td>
        <td class="mono"><strong>${s.total_points ?? 0}</strong></td>
        <td>${s.is_active ? '<span class="pill pill-winner">Active</span>' : '<span class="pill pill-invalid">Disabled</span>'}</td>
      </tr>
    `)
    .join("");
  }
}

function renderAuditLogsTable(auditLogs) {
  const auditBody = document.getElementById("audit-logs-tbody");
  if (!auditBody) return;
  const realAdminLogs = (auditLogs || []).filter(
    (a) => a.actor_role === "admin" && !["LOGIN_SUCCESS", "LOGOUT"].includes(a.action)
  );
  const formatActionLabel = (action) =>
    String(action || "Activity")
      .toLowerCase()
      .split("_")
      .filter(Boolean)
      .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
      .join(" ");

  const formatDetailsText = (details) => {
    if (!details || typeof details !== "object") return details ? String(details) : "—";
    const entries = Object.entries(details).filter(([, v]) => v !== null && v !== undefined && v !== "");
    if (entries.length === 0) return "—";
    return entries
      .map(([k, v]) => {
        const label = k.replaceAll("_", " ").replace(/\b\w/g, (c) => c.toUpperCase());
        const val = Array.isArray(v) ? v.join(", ") : typeof v === "boolean" ? (v ? "Yes" : "No") : String(v);
        return `${label}: ${val}`;
      })
      .join(" · ");
  };

  if (realAdminLogs.length === 0) {
    auditBody.innerHTML = '<tr><td colspan="5" class="muted">No admin activity recorded yet.</td></tr>';
  } else {
    auditBody.innerHTML = realAdminLogs
      .slice(0, 50)
      .map((a) => `
        <tr>
          <td class="mono">${escapeHtml(formatTime(a.created_at))}</td>
          <td>${escapeHtml(a.actor_name || "Admin")}</td>
          <td><strong>${escapeHtml(formatActionLabel(a.action))}</strong></td>
          <td>${escapeHtml(formatActionLabel(a.entity_type))}</td>
          <td>${escapeHtml(formatDetailsText(a.details))}</td>
        </tr>
      `)
      .join("");
  }
}

function renderVolunteersTables(volunteers, recordsData, auditLogs, total = volunteers.length) {
  volunteersTotal = Number(total ?? volunteers.length);
  document.getElementById("volunteers-count-pill").textContent = `${volunteersTotal} VOLUNTEERS`;
  document.getElementById("reset-volunteers-count").textContent = `${volunteersTotal} VOLUNTEERS`;

  const volPage = {
    page: Math.floor(volunteersOffset / USERS_PAGE_SIZE) + 1,
    totalPages: Math.ceil(volunteersTotal / USERS_PAGE_SIZE),
    total: volunteersTotal,
  };
  updatePaginationControls("volunteers-prev-btn", "volunteers-next-btn", "volunteers-page-info", volPage);
  updatePaginationControls("reset-volunteers-prev-btn", "reset-volunteers-next-btn", "reset-volunteers-page-info", volPage);

  const volBody = document.getElementById("admin-volunteers-tbody");
  const resetVolBody = document.getElementById("reset-volunteers-tbody");

  if (!volunteers || volunteers.length === 0) {
    volBody.innerHTML = '<tr><td colspan="10" class="muted">No volunteers created yet.</td></tr>';
    resetVolBody.innerHTML = '<tr><td colspan="10" class="muted">No volunteers created yet.</td></tr>';
  } else {
    volBody.innerHTML = volunteers
      .map((v, idx) => `
        <tr>
          <td class="mono">${volunteersOffset + idx + 1}</td>
          <td><strong>${escapeHtml(v.full_name)}</strong></td>
          <td class="mono">${escapeHtml(v.email)}</td>
          <td class="mono">${escapeHtml(v.phone || "—")}</td>
          <td>${v.assigned_game_names.length ? escapeHtml(v.assigned_game_names.join(", ")) : '<span class="muted">None</span>'}</td>
          <td class="mono"><strong>${v.total_scans ?? 0}</strong></td>
          <td class="mono">${v.valid_scans ?? 0}</td>
          <td class="mono">${v.reversed_scans ?? 0}</td>
          <td>${v.is_active ? '<span class="pill pill-winner">Active</span>' : '<span class="pill pill-invalid">Disabled</span>'}</td>
          <td class="inline-actions">
            <button class="btn btn-secondary btn-sm" type="button" data-vol-edit="${v.id}">Edit</button>
            <button class="btn btn-danger btn-sm" type="button" data-vol-delete="${v.id}">Delete</button>
          </td>
        </tr>
      `)
      .join("");

    resetVolBody.innerHTML = volunteers
      .map((v, idx) => `
        <tr>
          <td class="mono">${volunteersOffset + idx + 1}</td>
          <td><strong>${escapeHtml(v.full_name)}</strong></td>
          <td class="mono">${escapeHtml(v.email)}</td>
          <td class="mono">${escapeHtml(v.phone || "—")}</td>
          <td>${v.assigned_game_names.length ? escapeHtml(v.assigned_game_names.join(", ")) : '<span class="muted">None</span>'}</td>
          <td class="mono"><strong>${v.total_scans ?? 0}</strong></td>
          <td class="mono">${v.valid_scans ?? 0}</td>
          <td class="mono">${v.reversed_scans ?? 0}</td>
          <td>${v.is_active ? '<span class="pill pill-winner">Active</span>' : '<span class="pill pill-invalid">Disabled</span>'}</td>
          <td class="mono">${escapeHtml(formatTime(v.created_at))}</td>
        </tr>
      `)
      .join("");
  }

  const scanBody = document.getElementById("volunteer-audit-scans-tbody");
  if (scanBody && recordsData) {
    const recs = recordsData.records || recordsData.items || [];
    if (recs.length === 0) {
      scanBody.innerHTML = '<tr><td colspan="9" class="muted">No student QR scans recorded yet.</td></tr>';
    } else {
      scanBody.innerHTML = recs
        .map((r) => `
          <tr>
            <td class="mono">${escapeHtml(formatTime(r.created_at))}</td>
            <td><strong>${escapeHtml(r.volunteer_name)}</strong></td>
            <td>${escapeHtml(r.student_name)}</td>
            <td class="mono">${escapeHtml(r.student_email)}</td>
            <td>${escapeHtml(r.college_name)}</td>
            <td>${escapeHtml(r.game_name)}</td>
            <td>${r.result === "winner" ? "Winner" : "Participant"}</td>
            <td class="mono"><strong>${r.is_valid ? r.points : 0}</strong></td>
            <td>${r.is_valid ? '<span class="pill pill-winner">Valid</span>' : '<span class="pill pill-invalid">Reversed</span>'}</td>
          </tr>
        `)
        .join("");
    }
  }

  if (auditLogs) {
    renderAuditLogsTable(auditLogs);
  }
}

function renderGamesTable(games) {
  document.getElementById("games-count-pill").textContent = `${games.length} GAMES`;
  const tbody = document.getElementById("admin-games-tbody");
  if (!games || games.length === 0) {
    tbody.innerHTML = '<tr><td colspan="7" class="muted">No games created yet.</td></tr>';
    return;
  }
  tbody.innerHTML = games
    .map((g, idx) => `
      <tr>
        <td class="mono">${idx + 1}</td>
        <td><strong>${escapeHtml(g.game_name)}</strong></td>
        <td>${escapeHtml(g.category)}</td>
        <td>${g.description ? escapeHtml(g.description) : '<span class="muted">—</span>'}</td>
        <td class="mono">${g.volunteer_count ?? 0}</td>
        <td class="mono">${g.participation_count ?? 0}</td>
        <td class="inline-actions">
          <button class="btn btn-secondary btn-sm" type="button" data-game-action="edit" data-id="${g.game_id}">Edit</button>
          <button class="btn btn-danger btn-sm" type="button" data-game-action="delete" data-id="${g.game_id}" ${(g.participation_count || 0) > 0 ? 'title="Cannot delete while participation records exist"' : ""}>Delete</button>
        </td>
      </tr>
    `)
    .join("");
}

function populateGameSelects(games) {
  const sorted = [...(games || [])].sort((a, b) =>
    String(a.game_name || "").localeCompare(String(b.game_name || ""), undefined, { sensitivity: "base" })
  );
  const html = sorted
    .map((g) => `<option value="${g.game_id}">${escapeHtml(g.game_name)} (${escapeHtml(g.category)})</option>`)
    .join("");
  const createSelect = document.getElementById("vol-games");
  const editSelect = document.getElementById("edit-vol-games");
  const listSize = Math.max(4, Math.min(sorted.length, 12));
  createSelect.size = listSize;
  editSelect.size = listSize;
  const prevCreate = new Set(Array.from(createSelect.selectedOptions).map((o) => o.value));
  createSelect.innerHTML = html;
  Array.from(createSelect.options).forEach((o) => {
    o.selected = prevCreate.has(o.value);
  });
  editSelect.innerHTML = html;
}

// --- Live Graph SSE + ETag Snapshot Fallback ---
function applyLiveSnapshot(snapshot) {
  if (!snapshot) return;
  const kpis = snapshot.summary_kpis || {};
  renderDashboardMetrics({
    total_participating_colleges: kpis.total_participating_colleges ?? (snapshot.college_leaderboard || []).length,
    total_registered_students: kpis.total_registered_students ?? 0,
    total_games: kpis.total_games ?? 0,
    total_participation_records: kpis.total_participation_records ?? 0,
    total_points_distributed: kpis.total_points_distributed ?? 0,
    winner_status: snapshot.winner_status,
    college_leaderboard: snapshot.college_leaderboard || [],
  });
}

async function fetchGraphSnapshotWithETag(_retried = false) {
  const token = getToken();
  if (!token) return;
  const headers = { Authorization: `Bearer ${token}` };
  if (liveSnapshotEtag) {
    headers["If-None-Match"] = liveSnapshotEtag;
  }
  try {
    const resp = await fetch("/api/live/graph-snapshot", {
      method: "GET",
      credentials: "same-origin",
      headers,
    });
    if (resp.status === 304) {
      return;
    }
    if (resp.status === 401 && !_retried) {
      try {
        await refreshAccessToken();
        return fetchGraphSnapshotWithETag(true);
      } catch (_) {
        await logout();
        return;
      }
    }
    if (!resp.ok) return;
    const etag = resp.headers.get("ETag");
    if (etag) liveSnapshotEtag = etag;
    const snapshot = await resp.json().catch(() => null);
    if (snapshot) applyLiveSnapshot(snapshot);
  } catch (_) {
    // Transient network error — keep UI steady until next poll/reconnect.
  }
}

function stopLiveFallbackPolling() {
  if (livePollTimerId !== null) {
    clearInterval(livePollTimerId);
    livePollTimerId = null;
  }
}

function startLiveFallbackPolling(intervalMs = 10000) {
  if (livePollTimerId !== null) return;
  setLiveBadge("POLLING", "participated");
  fetchGraphSnapshotWithETag();
  livePollTimerId = setInterval(() => {
    if (document.visibilityState === "visible" && activeSection === "home" && !isAnyModalOpen()) {
      fetchGraphSnapshotWithETag();
    }
  }, intervalMs);
}

function stopLiveSync() {
  if (liveReconnectTimerId !== null) {
    clearTimeout(liveReconnectTimerId);
    liveReconnectTimerId = null;
  }
  stopLiveFallbackPolling();
  if (liveEventSource) {
    liveEventSource.close();
    liveEventSource = null;
  }
  if (document.visibilityState !== "visible") {
    setLiveBadge("PAUSED", "neutral");
  }
}

function scheduleLiveSSEReconnect() {
  if (liveForcePolling || liveReconnectTimerId !== null) return;
  if (document.visibilityState !== "visible" || activeSection !== "home") return;
  const delay = liveReconnectDelayMs;
  liveReconnectDelayMs = Math.min(30000, liveReconnectDelayMs * 2);
  liveReconnectTimerId = setTimeout(() => {
    liveReconnectTimerId = null;
    if (document.visibilityState === "visible" && activeSection === "home") {
      startLiveSync();
    }
  }, delay);
}

let liveHealthChecked = false;

async function detectServerlessPollingFromHealth() {
  if (liveHealthChecked) return liveForcePolling;
  liveHealthChecked = true;
  try {
    const resp = await fetch("/api/health", { method: "GET", credentials: "same-origin" });
    if (resp.ok) {
      const health = await resp.json().catch(() => null);
      if (health && health.serverless_polling) {
        liveForcePolling = true;
      }
    }
  } catch (_) {
    // Non-fatal; SSE will self-downgrade if serverless_polling event arrives.
  }
  return liveForcePolling;
}

async function startLiveSync() {
  if (document.visibilityState !== "visible" || activeSection !== "home") return;
  if (!liveHealthChecked) {
    await detectServerlessPollingFromHealth();
    if (document.visibilityState !== "visible" || activeSection !== "home") return;
  }
  if (liveForcePolling || typeof window.EventSource !== "function") {
    startLiveFallbackPolling(10000);
    return;
  }
  if (liveEventSource) return;

  const token = getToken();
  if (!token) return;

  const url = `/api/live/graph-stream?token=${encodeURIComponent(token)}`;
  const es = new EventSource(url);
  liveEventSource = es;

  es.onopen = () => {
    liveReconnectDelayMs = 2000;
    stopLiveFallbackPolling();
    setLiveBadge("LIVE STREAM", "winner");
  };

  es.addEventListener("graph_update", (ev) => {
    try {
      const snapshot = JSON.parse(ev.data);
      applyLiveSnapshot(snapshot);
    } catch (_) {}
  });

  es.addEventListener("serverless_polling", (ev) => {
    liveForcePolling = true;
    let pollMs = 10000;
    try {
      const info = JSON.parse(ev.data);
      if (Number(info.poll_interval_ms) >= 3000) {
        pollMs = Number(info.poll_interval_ms);
      }
    } catch (_) {}
    if (liveEventSource === es) {
      es.close();
      liveEventSource = null;
    }
    startLiveFallbackPolling(pollMs);
  });

  es.onerror = () => {
    if (liveEventSource === es) {
      es.close();
      liveEventSource = null;
    }
    if (document.visibilityState === "visible" && activeSection === "home") {
      startLiveFallbackPolling(10000);
      scheduleLiveSSEReconnect();
    }
  };
}

// --- Lazy Per-Tab Data Loaders ---
async function loadParticipationsPage(showErrors = false) {
  try {
    const recordsData = await apiFetch(
      `/api/v1/admin/participations?page=${participationsPage}&page_size=${PARTICIPATIONS_PAGE_SIZE}`
    );
    liveLastRecords = recordsData;
    renderParticipationsTable(recordsData);
  } catch (err) {
    if (showErrors) showError(err.message || "Failed to load participation records");
  }
}

async function loadStudentsPage(showErrors = false) {
  try {
    const studentsData = await apiFetch(
      `/api/v1/admin/users?role=student&limit=${USERS_PAGE_SIZE}&offset=${studentsOffset}`
    );
    const students = Array.isArray(studentsData) ? studentsData : (studentsData.users || []);
    const total = Array.isArray(studentsData) ? students.length : (studentsData.total ?? students.length);
    cachedStudents = students;
    renderStudentsTables(students, total);
  } catch (err) {
    if (showErrors) showError(err.message || "Failed to load students");
  }
}

async function loadVolunteersPage(showErrors = false) {
  try {
    const volunteersData = await apiFetch(
      `/api/v1/admin/users?role=volunteer&limit=${USERS_PAGE_SIZE}&offset=${volunteersOffset}`
    );
    const volunteers = Array.isArray(volunteersData) ? volunteersData : (volunteersData.users || []);
    const total = Array.isArray(volunteersData) ? volunteers.length : (volunteersData.total ?? volunteers.length);
    cachedVolunteers = volunteers;
    renderVolunteersTables(volunteers, liveLastRecords, liveLastAuditLogs, total);
  } catch (err) {
    if (showErrors) showError(err.message || "Failed to load volunteers");
  }
}

async function loadActiveSection(showErrors = true) {
  if (refreshInFlight) return;
  refreshInFlight = true;
  try {
    if (activeSection === "home") {
      const [dashboard, recordsData] = await Promise.all([
        apiFetch("/api/v1/admin/dashboard"),
        apiFetch(`/api/v1/admin/participations?page=${participationsPage}&page_size=${PARTICIPATIONS_PAGE_SIZE}`),
      ]);
      renderHome(dashboard, recordsData);
    } else if (activeSection === "students") {
      const [collegesData, ccCodes] = await Promise.all([
        apiFetch("/api/v1/admin/colleges"),
        apiFetch("/api/v1/admin/cc-codes"),
      ]);
      const colleges = Array.isArray(collegesData) ? collegesData : (collegesData.colleges || []);
      cachedColleges = colleges;
      cachedCCCodes = ccCodes;
      try { renderCollegesTable(colleges); } catch (e) { console.error("renderCollegesTable:", e); }
      try { renderCCCodes(ccCodes); } catch (e) { console.error("renderCCCodes:", e); }
    } else if (activeSection === "volunteers") {
      const [games, volunteersData] = await Promise.all([
        apiFetch("/api/v1/admin/games"),
        apiFetch(`/api/v1/admin/users?role=volunteer&limit=${USERS_PAGE_SIZE}&offset=${volunteersOffset}`),
      ]);
      const volunteers = Array.isArray(volunteersData) ? volunteersData : (volunteersData.users || []);
      const total = Array.isArray(volunteersData) ? volunteers.length : (volunteersData.total ?? volunteers.length);
      cachedGames = games;
      cachedVolunteers = volunteers;
      populateGameSelects(games);
      renderVolunteersTables(volunteers, liveLastRecords, null, total);
    } else if (activeSection === "games") {
      const games = await apiFetch("/api/v1/admin/games");
      cachedGames = games;
      populateGameSelects(games);
      renderGamesTable(games);
    } else if (activeSection === "activity") {
      const auditLogsData = await apiFetch("/api/v1/admin/audit-logs");
      const auditLogs = Array.isArray(auditLogsData) ? auditLogsData : (auditLogsData.items || []);
      liveLastAuditLogs = auditLogs;
      renderAuditLogsTable(auditLogs);
    } else if (activeSection === "reset") {
      const [studentsData, volunteersData] = await Promise.all([
        apiFetch(`/api/v1/admin/users?role=student&limit=${USERS_PAGE_SIZE}&offset=${studentsOffset}`),
        apiFetch(`/api/v1/admin/users?role=volunteer&limit=${USERS_PAGE_SIZE}&offset=${volunteersOffset}`),
      ]);
      const students = Array.isArray(studentsData) ? studentsData : (studentsData.users || []);
      const sTotal = Array.isArray(studentsData) ? students.length : (studentsData.total ?? students.length);
      const volunteers = Array.isArray(volunteersData) ? volunteersData : (volunteersData.users || []);
      const vTotal = Array.isArray(volunteersData) ? volunteers.length : (volunteersData.total ?? volunteers.length);
      cachedStudents = students;
      cachedVolunteers = volunteers;
      renderStudentsTables(students, sTotal);
      renderVolunteersTables(volunteers, liveLastRecords, null, vTotal);
    }
  } catch (err) {
    if (showErrors) {
      showError(err.message || "Failed to load admin data");
    }
  } finally {
    refreshInFlight = false;
  }
}

async function refreshAllData(showErrors = true) {
  return loadActiveSection(showErrors);
}

document.getElementById("refresh-btn").addEventListener("click", async () => {
  const btn = document.getElementById("refresh-btn");
  clearBanners();
  btn.disabled = true;
  btn.textContent = "Refreshing...";
  refreshInFlight = false;
  try {
    await refreshAllData(true);
    showStatus("Dashboard refreshed.");
  } finally {
    btn.disabled = false;
    btn.textContent = "Refresh";
  }
});

// --- Individual Participation Actions (Reverse / Switch Result) ---
const indivRecordsTbody = document.getElementById("individual-records-tbody");
if (indivRecordsTbody) indivRecordsTbody.addEventListener("click", async (e) => {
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
    await apiFetch(`/api/v1/admin/participations/${id}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
    showStatus("Participation record updated.");
    await refreshAllData(true);
  } catch (err) {
    showError(err.message || "Failed to update record");
  }
});

function renderCollegesTable(colleges) {
  const tbody = document.getElementById("admin-colleges-tbody");
  if (!tbody) return;
  if (!colleges || colleges.length === 0) {
    tbody.innerHTML = '<tr><td colspan="4" class="muted">No colleges added yet.</td></tr>';
    return;
  }
  tbody.innerHTML = colleges
    .map((c) => `
      <tr>
        <td><strong>${escapeHtml(c.name)}</strong></td>
        <td class="mono">${escapeHtml(c.code)}</td>
        <td>${c.approved === false ? '<span class="pill pill-warning">Pending</span>' : '<span class="pill pill-winner">Active</span>'}</td>
        <td><button class="btn btn-danger btn-sm" type="button" data-college-delete="${c.id}">Delete</button></td>
      </tr>
    `)
    .join("");
}

const adminCollegesTbody = document.getElementById("admin-colleges-tbody");
if (adminCollegesTbody) {
  adminCollegesTbody.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-college-delete]");
    if (!btn) return;
    const id = Number(btn.getAttribute("data-college-delete"));
    const col = cachedColleges.find((c) => c.id === id);
    if (!col) return;
    if (!window.confirm(`Delete college "${col.name}"?`)) return;
    collegeAlert.classList.add("hidden");
    try {
      const res = await apiFetch(`/api/v1/admin/colleges/${id}`, { method: "DELETE" });
      cachedColleges = cachedColleges.filter((c) => c.id !== id);
      renderCollegesTable(cachedColleges);
      showCollegeAlert(res.message || `Deleted college ${col.name}.`, "success");
      await refreshAllData(false);
    } catch (err) {
      showCollegeAlert(err.message || "Failed to delete college", "error");
    }
  });
}

// --- Add College CRUD ---
const collegeAlert = document.getElementById("college-alert");
function showCollegeAlert(msg, type = "success") {
  if (!collegeAlert) return;
  collegeAlert.className = `alert alert-${type}`;
  collegeAlert.textContent = msg;
  collegeAlert.classList.remove("hidden");
}

const createCollegeForm = document.getElementById("create-college-form");
if (createCollegeForm) {
  createCollegeForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    collegeAlert.classList.add("hidden");
    const name = document.getElementById("college-name-input").value.trim();
    const code = document.getElementById("college-code-input").value.trim().toUpperCase();
    try {
      const created = await apiFetch("/api/v1/admin/colleges", {
        method: "POST",
        body: JSON.stringify({ name, code, approved: true }),
      });
      if (!cachedColleges.some((c) => c.id === created.id)) {
        cachedColleges = [...cachedColleges, created].sort((a, b) =>
          String(a.name || "").localeCompare(String(b.name || ""), undefined, { sensitivity: "base" })
        );
      }
      renderCollegesTable(cachedColleges);
      showCollegeAlert(`Added college: ${created.name} (${created.code})`, "success");
      e.target.reset();
      await refreshAllData(false);
    } catch (err) {
      showCollegeAlert(err.message || "Failed to add college", "error");
    }
  });
}

// --- CC Code CRUD ---
const ccAlert = document.getElementById("cc-alert");
function showCcAlert(msg, type = "success") {
  ccAlert.className = `alert alert-${type}`;
  ccAlert.textContent = msg;
  ccAlert.classList.remove("hidden");
}

const createCcFormEl = document.getElementById("create-cc-form");
if (createCcFormEl) createCcFormEl.addEventListener("submit", async (e) => {
  e.preventDefault();
  ccAlert.classList.add("hidden");
  const payload = {
    name: document.getElementById("cc-name-input").value.trim(),
    code: document.getElementById("cc-code-input").value.trim() || null,
  };
  try {
    const created = await apiFetch("/api/v1/admin/cc-codes", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    showCcAlert(`Added CC Code: ${created.name} (${created.code})`, "success");
    e.target.reset();
    await refreshAllData(true);
  } catch (err) {
    showCcAlert(err.message || "Failed to create CC code", "error");
  }
});

const ccCodesTbodyEl = document.getElementById("cc-codes-tbody");
if (ccCodesTbodyEl) ccCodesTbodyEl.addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-cc-action]");
  if (!btn) return;
  const id = Number(btn.getAttribute("data-id"));
  const action = btn.getAttribute("data-cc-action");
  const cc = cachedCCCodes.find((item) => item.id === id);
  if (!cc) return;

  if (action === "edit") {
    document.getElementById("edit-cc-id").value = String(cc.id);
    document.getElementById("edit-cc-name").value = cc.name;
    document.getElementById("edit-cc-code").value = cc.code;
    openModal("modal-edit-cc");
  } else if (action === "delete") {
    ccAlert.classList.add("hidden");
    try {
      await apiFetch(`/api/v1/admin/cc-codes/${id}`, { method: "DELETE" });
      showCcAlert(`Deleted CC Code ${cc.code}.`, "success");
      await refreshAllData(true);
    } catch (err) {
      showCcAlert(err.message || "Failed to delete CC code", "error");
    }
  }
});

document.getElementById("cancel-edit-cc-btn").addEventListener("click", () => closeModal("modal-edit-cc"));
document.getElementById("edit-cc-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = document.getElementById("edit-cc-id").value;
  try {
    const updated = await apiFetch(`/api/v1/admin/cc-codes/${id}`, {
      method: "PATCH",
      body: JSON.stringify({
        name: document.getElementById("edit-cc-name").value.trim(),
        code: document.getElementById("edit-cc-code").value.trim(),
      }),
    });
    closeModal("modal-edit-cc");
    showCcAlert(`Updated CC Code: ${updated.name} (${updated.code})`, "success");
    await refreshAllData(true);
  } catch (err) {
    showCcAlert(err.message || "Failed to update CC code", "error");
  }
});

// --- Edit Student Modal ---
const adminStudentsTbodyEl = document.getElementById("admin-students-tbody");
if (adminStudentsTbodyEl) adminStudentsTbodyEl.addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-student-edit]");
  if (!btn) return;
  const id = Number(btn.getAttribute("data-student-edit"));
  const s = cachedStudents.find((item) => item.id === id);
  if (!s) return;

  document.getElementById("edit-student-id").value = String(s.id);
  document.getElementById("edit-student-meta").textContent = `${s.full_name} — ${s.email}`;

  const collegeSel = document.getElementById("edit-student-college");
  collegeSel.innerHTML = cachedColleges
    .map((c) => `<option value="${c.id}" ${c.id === s.college_id ? "selected" : ""}>${escapeHtml(c.name)} (${escapeHtml(c.code)})</option>`)
    .join("");

  const ccSel = document.getElementById("edit-student-cc");
  const ccOptions = cachedCCCodes
    .map((cc) => `<option value="${escapeHtml(cc.code)}" ${(s.cc_code || "").toUpperCase() === cc.code.toUpperCase() ? "selected" : ""}>${escapeHtml(cc.name)} (${escapeHtml(cc.code)})</option>`)
    .join("");
  ccSel.innerHTML = `<option value="">— None —</option>${ccOptions}`;
  openModal("modal-edit-student");
});

document.getElementById("cancel-edit-student-btn").addEventListener("click", () => closeModal("modal-edit-student"));
document.getElementById("edit-student-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = document.getElementById("edit-student-id").value;
  try {
    await apiFetch(`/api/v1/admin/users/${id}`, {
      method: "PATCH",
      body: JSON.stringify({
        college_id: Number(document.getElementById("edit-student-college").value),
        cc_code: document.getElementById("edit-student-cc").value,
      }),
    });
    closeModal("modal-edit-student");
    showStatus("Student college / CC assignment updated.");
    await refreshAllData(true);
  } catch (err) {
    showError(err.message || "Failed to update student");
  }
});

// --- Create Volunteer Account + Confirmation Modal ---
const createVolAlert = document.getElementById("create-volunteer-alert");
document.getElementById("close-vol-created-btn").addEventListener("click", () => closeModal("modal-volunteer-created"));

document.getElementById("create-volunteer-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  createVolAlert.classList.add("hidden");

  const fullName = document.getElementById("vol-name").value.trim();
  const email = document.getElementById("vol-email").value.trim();
  const password = document.getElementById("vol-password").value;
  const gameSelect = document.getElementById("vol-games");
  const gameIds = Array.from(gameSelect.selectedOptions).map((opt) => Number(opt.value));
  const selectedGameNames = Array.from(gameSelect.selectedOptions).map((opt) => opt.textContent);

  try {
    const created = await apiFetch("/api/v1/admin/users", {
      method: "POST",
      body: JSON.stringify({
        full_name: fullName,
        email,
        password,
        role: "volunteer",
        game_ids: gameIds,
      }),
    });

    document.getElementById("created-vol-name").textContent = created.full_name;
    document.getElementById("created-vol-email").textContent = created.email;
    document.getElementById("created-vol-password").textContent = password;
    document.getElementById("created-vol-games").textContent = selectedGameNames.length
      ? selectedGameNames.join(", ")
      : "None assigned yet";
    openModal("modal-volunteer-created");

    e.target.reset();
    await refreshAllData(true);
  } catch (err) {
    createVolAlert.className = "alert alert-error";
    createVolAlert.textContent = err.message || "Failed to create volunteer account";
    createVolAlert.classList.remove("hidden");
  }
});

// --- Edit / Delete Volunteer ---
document.getElementById("admin-volunteers-tbody").addEventListener("click", async (e) => {
  const delBtn = e.target.closest("button[data-vol-delete]");
  if (delBtn) {
    const id = Number(delBtn.getAttribute("data-vol-delete"));
    const v = cachedVolunteers.find((item) => item.id === id);
    if (!v) return;
    if (!window.confirm(`Delete volunteer "${v.full_name}" (${v.email})?`)) return;
    try {
      const res = await apiFetch(`/api/v1/admin/users/${id}`, { method: "DELETE" });
      showStatus(res.message || `Removed volunteer ${v.full_name}.`);
      await refreshAllData(true);
    } catch (err) {
      showError(err.message || "Failed to delete volunteer");
    }
    return;
  }
  const btn = e.target.closest("button[data-vol-edit]");
  if (!btn) return;
  const id = Number(btn.getAttribute("data-vol-edit"));
  const v = cachedVolunteers.find((item) => item.id === id);
  if (!v) return;

  document.getElementById("edit-vol-id").value = String(v.id);
  document.getElementById("edit-vol-name").value = v.full_name;
  document.getElementById("edit-vol-email").value = v.email;
  document.getElementById("edit-vol-password").value = "";
  document.getElementById("edit-vol-active").value = v.is_active ? "true" : "false";

  const assignedSet = new Set(v.assigned_game_ids.map(String));
  const editGames = document.getElementById("edit-vol-games");
  editGames.innerHTML = cachedGames
    .map((g) => `<option value="${g.game_id}" ${assignedSet.has(String(g.game_id)) ? "selected" : ""}>${escapeHtml(g.game_name)} (${escapeHtml(g.category)})</option>`)
    .join("");
  openModal("modal-edit-volunteer");
});

document.getElementById("cancel-edit-vol-btn").addEventListener("click", () => closeModal("modal-edit-volunteer"));
document.getElementById("edit-volunteer-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = document.getElementById("edit-vol-id").value;
  const newPassword = document.getElementById("edit-vol-password").value;
  const payload = {
    full_name: document.getElementById("edit-vol-name").value.trim(),
    email: document.getElementById("edit-vol-email").value.trim(),
    is_active: document.getElementById("edit-vol-active").value === "true",
    game_ids: Array.from(document.getElementById("edit-vol-games").selectedOptions).map((o) => Number(o.value)),
  };
  if (newPassword) {
    payload.password = newPassword;
  }
  try {
    await apiFetch(`/api/v1/admin/users/${id}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
    closeModal("modal-edit-volunteer");
    showStatus("Volunteer account updated.");
    await refreshAllData(true);
  } catch (err) {
    showError(err.message || "Failed to update volunteer account");
  }
});

// --- Admin-Exclusive Games CRUD ---
const gamesAlert = document.getElementById("games-alert");
function showGamesAlert(msg, type = "success") {
  gamesAlert.className = `alert alert-${type}`;
  gamesAlert.textContent = msg;
  gamesAlert.classList.remove("hidden");
}

document.getElementById("create-game-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  gamesAlert.classList.add("hidden");
  const payload = {
    name: document.getElementById("game-name-input").value.trim(),
    category: document.getElementById("game-category-input").value.trim(),
    description: document.getElementById("game-desc-input").value.trim(),
  };
  try {
    const created = await apiFetch("/api/v1/admin/games", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (!cachedGames.some((g) => g.game_id === created.game_id)) {
      cachedGames = [...cachedGames, created].sort((a, b) => a.game_name.localeCompare(b.game_name));
    }
    populateGameSelects(cachedGames);
    renderGamesTable(cachedGames);
    showGamesAlert(`Added game: ${created.game_name} (${created.category})`, "success");
    e.target.reset();
    await refreshAllData(false);
  } catch (err) {
    showGamesAlert(err.message || "Failed to create game", "error");
  }
});

document.getElementById("admin-games-tbody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-game-action]");
  if (!btn) return;
  const id = Number(btn.getAttribute("data-id"));
  const action = btn.getAttribute("data-game-action");
  const game = cachedGames.find((item) => item.game_id === id);
  if (!game) return;

  if (action === "edit") {
    document.getElementById("edit-game-id").value = String(game.game_id);
    document.getElementById("edit-game-name").value = game.game_name;
    document.getElementById("edit-game-category").value = game.category;
    document.getElementById("edit-game-desc").value = game.description || "";
    openModal("modal-edit-game");
  } else if (action === "delete") {
    gamesAlert.classList.add("hidden");
    try {
      await apiFetch(`/api/v1/admin/games/${id}`, { method: "DELETE" });
      showGamesAlert(`Deleted game: ${game.game_name}.`, "success");
      await refreshAllData(true);
    } catch (err) {
      showGamesAlert(err.message || "Failed to delete game", "error");
    }
  }
});

document.getElementById("cancel-edit-game-btn").addEventListener("click", () => closeModal("modal-edit-game"));
document.getElementById("edit-game-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  gamesAlert.classList.add("hidden");
  const id = document.getElementById("edit-game-id").value;
  try {
    const updated = await apiFetch(`/api/v1/admin/games/${id}`, {
      method: "PATCH",
      body: JSON.stringify({
        name: document.getElementById("edit-game-name").value.trim(),
        category: document.getElementById("edit-game-category").value.trim(),
        description: document.getElementById("edit-game-desc").value.trim(),
      }),
    });
    closeModal("modal-edit-game");
    showGamesAlert(`Updated game: ${updated.game_name} (${updated.category})`, "success");
    await refreshAllData(true);
  } catch (err) {
    showGamesAlert(err.message || "Failed to update game", "error");
  }
});

// --- Pagination Controls ---
const bindPagination = (prevId, nextId, onPrev, onNext) => {
  const prevBtn = document.getElementById(prevId);
  const nextBtn = document.getElementById(nextId);
  if (prevBtn) prevBtn.addEventListener("click", onPrev);
  if (nextBtn) nextBtn.addEventListener("click", onNext);
};

bindPagination(
  "participations-prev-btn",
  "participations-next-btn",
  () => {
    if (participationsPage > 1) {
      participationsPage -= 1;
      loadParticipationsPage(true);
    }
  },
  () => {
    if (participationsPage * PARTICIPATIONS_PAGE_SIZE < participationsTotal) {
      participationsPage += 1;
      loadParticipationsPage(true);
    }
  }
);

bindPagination(
  "students-prev-btn",
  "students-next-btn",
  () => {
    if (studentsOffset > 0) {
      studentsOffset = Math.max(0, studentsOffset - USERS_PAGE_SIZE);
      loadStudentsPage(true);
    }
  },
  () => {
    if (studentsOffset + USERS_PAGE_SIZE < studentsTotal) {
      studentsOffset += USERS_PAGE_SIZE;
      loadStudentsPage(true);
    }
  }
);

const prevVols = () => {
  if (volunteersOffset > 0) {
    volunteersOffset = Math.max(0, volunteersOffset - USERS_PAGE_SIZE);
    loadVolunteersPage(true);
  }
};
const nextVols = () => {
  if (volunteersOffset + USERS_PAGE_SIZE < volunteersTotal) {
    volunteersOffset += USERS_PAGE_SIZE;
    loadVolunteersPage(true);
  }
};
bindPagination("volunteers-prev-btn", "volunteers-next-btn", prevVols, nextVols);
bindPagination("reset-volunteers-prev-btn", "reset-volunteers-next-btn", prevVols, nextVols);

// --- Reset Event Data Modal (Re-auth + Exact Confirmation Phrase -> POST /api/admin/reset/execute) ---
const resetScopeSelect = document.getElementById("reset-scope-select");
const resetPasswordInput = document.getElementById("reset-password-input");
const resetPhraseInput = document.getElementById("reset-phrase-input");
const resetExpectedPhraseEl = document.getElementById("reset-expected-phrase");
const resetTotpInput = document.getElementById("reset-totp-input");
const resetModalError = document.getElementById("reset-modal-error");
const resetExecuteForm = document.getElementById("reset-execute-form");

function updateExpectedResetPhrase() {
  const scope = (resetScopeSelect?.value || "scores_only").toUpperCase();
  const phrase = `CONFIRM RESET ${scope}`;
  if (resetExpectedPhraseEl) resetExpectedPhraseEl.textContent = phrase;
  if (resetPhraseInput) resetPhraseInput.placeholder = phrase;
}

function clearResetModalFields() {
  if (resetPasswordInput) resetPasswordInput.value = "";
  if (resetPhraseInput) resetPhraseInput.value = "";
  if (resetTotpInput) resetTotpInput.value = "";
  if (resetModalError) {
    resetModalError.textContent = "";
    resetModalError.classList.add("hidden");
  }
  updateExpectedResetPhrase();
}

if (resetScopeSelect) {
  resetScopeSelect.addEventListener("change", () => {
    updateExpectedResetPhrase();
    if (resetPhraseInput) resetPhraseInput.value = "";
  });
}

document.getElementById("open-reset-modal-btn").addEventListener("click", () => {
  clearResetModalFields();
  openModal("modal-reset-confirm");
});
document.getElementById("reset-deny-btn").addEventListener("click", () => {
  clearResetModalFields();
  closeModal("modal-reset-confirm");
});

resetExecuteForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = document.getElementById("reset-confirm-btn");
  const scope = resetScopeSelect.value;
  const password = resetPasswordInput.value;
  const confirmation_phrase = resetPhraseInput.value.trim();
  const totpRaw = resetTotpInput.value.trim().replace(/\s+/g, "");
  const payload = { scope, password, confirmation_phrase };
  if (totpRaw) {
    payload.totp_code = totpRaw;
  }

  resetModalError.classList.add("hidden");
  btn.disabled = true;
  btn.textContent = "RESETTING...";
  try {
    const res = await apiFetch("/api/admin/reset/execute", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    clearResetModalFields();
    closeModal("modal-reset-confirm");
    participationsPage = 1;
    studentsOffset = 0;
    volunteersOffset = 0;
    const backupNote = res.backup_filename ? ` Backup saved: ${res.backup_filename}.` : "";
    showStatus(`System reset (${res.scope || scope}) completed.${backupNote}`);
    await loadActiveSection(true);
  } catch (err) {
    resetModalError.textContent = err.message || "Reset failed. Check password, phrase, and TOTP code.";
    resetModalError.classList.remove("hidden");
  } finally {
    btn.disabled = false;
    btn.textContent = "CONFIRM";
  }
});

// --- Initial Load & Visibility-Aware Live Sync ---
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") {
    stopLiveSync();
    return;
  }
  if (activeSection === "home") {
    startLiveSync();
    loadParticipationsPage(false);
  }
});

window.addEventListener("pagehide", stopLiveSync);

showSection(window.location.hash.replace(/^#/, "") || "home", false);
