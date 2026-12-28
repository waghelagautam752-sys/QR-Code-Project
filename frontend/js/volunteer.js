import { apiFetch, logout, requireRolePage } from "./api.js";

const user = requireRolePage("volunteer");
if (user) {
  document.getElementById("volunteer-name").textContent = user.full_name;
}
document.getElementById("logout-btn").addEventListener("click", logout);

const alertBox = document.getElementById("vol-alert");
const gameSelect = document.getElementById("game-select");

// --- Top-left Main Menu Drawer & Section Navigation ---
const menuBtn = document.getElementById("volunteer-menu-btn");
const menuCloseBtn = document.getElementById("volunteer-menu-close");
const navDrawer = document.getElementById("volunteer-nav-drawer");
const navBackdrop = document.getElementById("volunteer-nav-backdrop");
const pageTitle = document.getElementById("volunteer-page-title");
const pageSubtitle = document.getElementById("volunteer-page-subtitle");
const navItems = Array.from(document.querySelectorAll(".drawer-nav-item[data-section]"));
const sectionPanels = Array.from(document.querySelectorAll("[data-section-panel]"));
const historyTbody = document.getElementById("volunteer-history-tbody");
const historyRefreshBtn = document.getElementById("history-refresh-btn");

const SECTION_META = {
  scanner: {
    title: "Scanner",
    subtitle: "Scan the participant's QR pass to open verification and award points.",
  },
  history: {
    title: "History",
    subtitle: "Participations recorded from your volunteer desk.",
  },
  profile: {
    title: "Profile",
    subtitle: "Your volunteer account details and assigned games.",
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

function setMenuOpen(isOpen) {
  navDrawer.classList.toggle("is-open", isOpen);
  navDrawer.setAttribute("aria-hidden", String(!isOpen));
  navBackdrop.classList.toggle("hidden", !isOpen);
  menuBtn.setAttribute("aria-expanded", String(isOpen));
}

function showSection(sectionKey, updateHash = true) {
  const target = SECTION_META[sectionKey] ? sectionKey : "scanner";
  pageTitle.textContent = SECTION_META[target].title;
  pageSubtitle.textContent = SECTION_META[target].subtitle;

  if (target !== "scanner") {
    if (typeof mediaStream !== "undefined" && mediaStream) {
      stopScanner();
    }
  } else if (typeof showScannerStage === "function") {
    showScannerStage(false);
  }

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

  if (target === "history") {
    loadVolunteerHistory();
  } else if (target === "profile") {
    loadVolunteerProfile();
  }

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
  showSection(window.location.hash.replace(/^#/, ""), false);
});

async function loadVolunteerHistory() {
  try {
    const data = await apiFetch("/api/v1/volunteer/history");
    const rows = data.items || data.records || [];
    if (rows.length === 0) {
      historyTbody.innerHTML = '<tr><td colspan="3" class="muted">No scans recorded yet.</td></tr>';
      return;
    }
    historyTbody.innerHTML = rows
      .map((r, idx) => `
          <tr>
            <td class="mono">${idx + 1}</td>
            <td><strong>${escapeHtml(r.student_name)}</strong></td>
            <td>${escapeHtml(r.game_name)}</td>
          </tr>
        `)
      .join("");
  } catch (err) {
    historyTbody.innerHTML = `<tr><td colspan="3" class="muted">${escapeHtml(err.message || "Failed to load history")}</td></tr>`;
  }
}

async function loadVolunteerProfile() {
  try {
    const [me, games] = await Promise.all([
      apiFetch("/api/v1/auth/me"),
      apiFetch("/api/v1/volunteers/me/games"),
    ]);
    document.getElementById("profile-name").textContent = me.full_name;
    document.getElementById("profile-email").textContent = me.email;
    document.getElementById("profile-role").textContent = me.role.toUpperCase();
    const gamesList = document.getElementById("profile-games-list");
    if (!games || games.length === 0) {
      gamesList.innerHTML = '<span class="muted">No games assigned.</span>';
    } else {
      gamesList.innerHTML = games
        .map((g) => `<span class="pill pill-participated">${escapeHtml(g.game_name)} (${escapeHtml(g.category)})</span>`)
        .join("");
    }
  } catch (err) {
    showAlert(err.message || "Failed to load profile", "error");
  }
}

historyRefreshBtn.addEventListener("click", loadVolunteerHistory);
const scannerStage = document.getElementById("scanner-stage");
const verificationStage = document.getElementById("verification-stage");
const verifyLoading = document.getElementById("verify-loading");
const verifyLoadingText = document.getElementById("verify-loading-text");
const verifyDetails = document.getElementById("verify-details");
const verifyBadge = document.getElementById("verify-badge");
const submitForm = document.getElementById("submit-form");
const submitBtn = document.getElementById("submit-btn");
const clearBtn = document.getElementById("clear-btn");
const backToScannerWrap = document.getElementById("back-to-scanner-wrap");
const backToScannerBtn = document.getElementById("back-to-scanner-btn");

const scanToggleBtn = document.getElementById("scan-toggle-btn");
const scanPhotoBtn = document.getElementById("scan-photo-btn");
const qrFileInput = document.getElementById("qr-file-input");
const scannerViewport = document.getElementById("scanner-viewport");
const scannerStatusPill = document.getElementById("scanner-status-pill");
const scannerHint = document.getElementById("scanner-hint");
const scannerEngine = document.getElementById("scanner-engine");
const videoEl = document.getElementById("qr-video");
const canvasEl = document.getElementById("qr-canvas");

let currentVerified = null;
let currentIdempotencyKey = null;
let resumeCameraAfterVerify = false;

// Performance & deduplication state
let mediaStream = null;
let scanTimerId = null;
let nativeDetector = null;
let isVerifying = false;
let isSubmitting = false;
let lastScanKey = "";
let lastScanAt = 0;
const SCAN_COOLDOWN_MS = 2800;

function showAlert(message, type = "success") {
  alertBox.className = `alert alert-${type}`;
  alertBox.textContent = message;
  alertBox.classList.remove("hidden");
}

function hideAlert() {
  alertBox.classList.add("hidden");
}

function setScannerPill(text, variant = "neutral") {
  scannerStatusPill.textContent = text;
  scannerStatusPill.className = `pill pill-${variant}`;
}

function setVerifyBadge(text, variant = "neutral") {
  if (!text) {
    verifyBadge.classList.add("hidden");
    return;
  }
  verifyBadge.textContent = text;
  verifyBadge.className = `pill pill-${variant}`;
  verifyBadge.classList.remove("hidden");
}

function resetVerificationPanel() {
  currentVerified = null;
  currentIdempotencyKey = null;
  lastScanKey = "";
  lastScanAt = 0;
  verifyLoading.classList.add("hidden");
  verifyDetails.classList.add("hidden");
  submitForm.classList.add("hidden");
  backToScannerWrap.classList.add("hidden");
  document.getElementById("v-student-name").textContent = "—";
  document.getElementById("v-college-name").textContent = "—";
  document.getElementById("v-game-name").textContent = "—";
  document.getElementById("v-status-msg").textContent = "—";
  setVerifyBadge("");
}

function showScannerStage(autoRestartCamera = false) {
  resetVerificationPanel();
  verificationStage.classList.add("hidden");
  scannerStage.classList.remove("hidden");
  pageTitle.textContent = SECTION_META.scanner.title;
  pageSubtitle.textContent = SECTION_META.scanner.subtitle;
  scannerViewport.classList.remove("is-detected");
  if (autoRestartCamera && resumeCameraAfterVerify && !mediaStream) {
    resumeCameraAfterVerify = false;
    startScanner();
  } else if (!mediaStream) {
    setScannerPill("Scanner Ready", "neutral");
    scannerHint.textContent = "Point camera at the participant's QR pass";
  }
}

function showVerificationStage() {
  resumeCameraAfterVerify = Boolean(mediaStream);
  if (mediaStream) {
    stopScanner();
  }
  scannerStage.classList.add("hidden");
  verificationStage.classList.remove("hidden");
  pageTitle.textContent = "Verification & Award";
  pageSubtitle.textContent = "Review participant details and submit the match result.";
}

async function loadAssignedGames() {
  try {
    const games = await apiFetch("/api/v1/volunteers/me/games");
    if (!games || games.length === 0) {
      gameSelect.innerHTML = '<option value="">No games assigned</option>';
      return;
    }
    gameSelect.innerHTML = games
      .map((g) => `<option value="${g.game_id}">${g.game_name} (${g.category})</option>`)
      .join("");
  } catch (err) {
    showAlert(err.message || "Failed to load assigned games", "error");
  }
}

async function verifyParticipant(qrToken, gameId) {
  const cleanToken = qrToken.trim();
  if (!cleanToken) return;
  if (!gameId) {
    showAlert("Please select an assigned game.", "warning");
    return;
  }
  if (isVerifying) return;

  isVerifying = true;
  hideAlert();
  showVerificationStage();
  verifyDetails.classList.add("hidden");
  submitForm.classList.add("hidden");
  backToScannerWrap.classList.add("hidden");
  verifyLoadingText.textContent = `Verifying ${cleanToken}...`;
  verifyLoading.classList.remove("hidden");

  const tApiStart = performance.now();
  try {
    const res = await apiFetch("/api/v1/qr/verify", {
      method: "POST",
      body: JSON.stringify({ qr_token: cleanToken, game_id: gameId }),
    });
    const apiMs = Math.round(performance.now() - tApiStart);

    verifyLoading.classList.add("hidden");
    verifyDetails.classList.remove("hidden");
    document.getElementById("v-student-name").textContent = res.student_name || "Unknown";
    document.getElementById("v-college-name").textContent = res.college_name || "Unknown";
    document.getElementById("v-game-name").textContent = res.game_name;
    document.getElementById("v-status-msg").textContent = `${res.message} (${apiMs}ms)`;

    if (res.valid && res.eligible) {
      currentVerified = { qr_token: cleanToken, game_id: gameId };
      currentIdempotencyKey = `env-${gameId}-${cleanToken}-${Date.now()}`;
      setVerifyBadge("Eligible", "winner");
      submitForm.classList.remove("hidden");
      backToScannerWrap.classList.add("hidden");
    } else {
      currentVerified = null;
      submitForm.classList.add("hidden");
      backToScannerWrap.classList.remove("hidden");
      if (res.already_participated) {
        setVerifyBadge("Already Participated", "warning");
        showAlert(`${res.student_name}: ${res.message}`, "warning");
      } else {
        setVerifyBadge("Invalid QR", "invalid");
        showAlert(res.message, "error");
      }
    }
  } catch (err) {
    verifyLoading.classList.add("hidden");
    verifyDetails.classList.remove("hidden");
    backToScannerWrap.classList.remove("hidden");
    setVerifyBadge("Verification Error", "invalid");
    showAlert(err.message || "QR verification failed. Check connection and retry.", "error");
  } finally {
    isVerifying = false;
  }
}

const resultSelectEl = document.getElementById("result-select");
const pointsInputEl = document.getElementById("points-input");

if (resultSelectEl && pointsInputEl) {
  resultSelectEl.addEventListener("change", () => {
    pointsInputEl.value = resultSelectEl.value === "winner" ? "10" : "5";
  });
}

submitForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!currentVerified || isSubmitting) return;

  isSubmitting = true;
  submitBtn.disabled = true;
  submitBtn.textContent = "Submitting...";

  const result = resultSelectEl.value;
  const parsedPoints = Number(pointsInputEl ? pointsInputEl.value : (result === "winner" ? 10 : 5));
  const points = Number.isFinite(parsedPoints) ? Math.max(0, Math.min(1000, Math.round(parsedPoints))) : null;
  const notes = document.getElementById("notes-input").value.trim();

  try {
    const res = await apiFetch("/api/v1/participation", {
      method: "POST",
      body: JSON.stringify({
        qr_token: currentVerified.qr_token,
        game_id: currentVerified.game_id,
        result,
        points,
        idempotency_key: currentIdempotencyKey,
        notes,
      }),
    });
    showAlert(res.message, "success");
    loadVolunteerHistory();
    document.getElementById("notes-input").value = "";
    showScannerStage(true);
  } catch (err) {
    showAlert(err.message || "Failed to record participation", "error");
  } finally {
    isSubmitting = false;
    submitBtn.disabled = false;
    submitBtn.textContent = "Confirm & Submit Points";
  }
});

clearBtn.addEventListener("click", () => {
  hideAlert();
  document.getElementById("notes-input").value = "";
  showScannerStage(true);
});

backToScannerBtn.addEventListener("click", () => {
  hideAlert();
  showScannerStage(true);
});

gameSelect.addEventListener("change", () => {
  lastScanKey = "";
  lastScanAt = 0;
});

// --- Persistent High-Speed QR Scanner (Native BarcodeDetector + Downscaled jsQR Fallback) ---
async function initDetector() {
  if ("BarcodeDetector" in window) {
    try {
      const formats = await window.BarcodeDetector.getSupportedFormats();
      if (Array.isArray(formats) && formats.includes("qr_code")) {
        return new window.BarcodeDetector({ formats: ["qr_code"] });
      }
    } catch (_) {}
  }
  return null;
}

function stopScanner() {
  if (scanTimerId) {
    clearTimeout(scanTimerId);
    scanTimerId = null;
  }
  if (mediaStream) {
    mediaStream.getTracks().forEach((t) => t.stop());
    mediaStream = null;
  }
  videoEl.srcObject = null;
  scannerViewport.classList.remove("is-detected");
  scanToggleBtn.textContent = "Start Camera Scan";
  setScannerPill("Scanner Ready", "neutral");
}

function handleDetectedToken(rawToken) {
  const token = String(rawToken || "").trim();
  if (!token) return;

  const gameId = Number(gameSelect.value);
  const scanKey = `${gameId}:${token}`;
  const now = Date.now();

  // Deduplicate: ignore if a verification is already in flight, or if the same student is
  // currently active on screen, or if scanned again within the cooldown window.
  if (isVerifying) return;
  if (currentVerified && currentVerified.qr_token === token && currentVerified.game_id === gameId) return;
  if (scanKey === lastScanKey && now - lastScanAt < SCAN_COOLDOWN_MS) return;

  lastScanKey = scanKey;
  lastScanAt = now;

  // Immediate visual feedback on detection
  scannerViewport.classList.add("is-detected");
  setScannerPill(`Detected: ${token}`, "winner");
  scannerHint.textContent = `QR detected (${token}) — verifying...`;

  setTimeout(() => {
    scannerViewport.classList.remove("is-detected");
  }, 600);

  verifyParticipant(token, gameId);
}

let scanFrameCount = 0;

async function scanLoop() {
  if (!mediaStream) return;

  try {
    if (!isVerifying && videoEl.readyState >= videoEl.HAVE_CURRENT_DATA && videoEl.videoWidth > 0) {
      scanFrameCount += 1;
      let detected = null;

      if (nativeDetector) {
        try {
          const codes = await nativeDetector.detect(videoEl);
          if (codes && codes.length > 0 && codes[0].rawValue) {
            detected = codes[0].rawValue;
          }
        } catch (_) {
          nativeDetector = null;
        }
      }

      // Full-frame 480px scan (never crops QR corners); fast single pass most frames, attemptBoth every 5th
      if (!detected && typeof window.jsQR === "function") {
        const vw = videoEl.videoWidth;
        const vh = videoEl.videoHeight;
        const targetW = Math.min(480, vw);
        const targetH = Math.max(1, Math.round((vh / vw) * targetW));

        if (canvasEl.width !== targetW || canvasEl.height !== targetH) {
          canvasEl.width = targetW;
          canvasEl.height = targetH;
        }
        const ctx = canvasEl.getContext("2d", { willReadFrequently: true });
        if (ctx) {
          ctx.drawImage(videoEl, 0, 0, targetW, targetH);
          const imgData = ctx.getImageData(0, 0, targetW, targetH);
          const code = window.jsQR(imgData.data, targetW, targetH, {
            inversionAttempts: scanFrameCount % 5 === 0 ? "attemptBoth" : "dontInvert",
          });
          if (code && code.data) {
            detected = code.data;
          }
        }
      }

      if (detected) {
        handleDetectedToken(detected);
      }
    }
  } catch (_) {
    // Never let a transient frame error kill the scan loop
  } finally {
    if (mediaStream) {
      scanTimerId = setTimeout(scanLoop, 70);
    }
  }
}

async function startScanner() {
  if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    showAlert(
      "Live camera streaming requires HTTPS or localhost on phones. Use \"Scan Photo / Camera\" right now — it works on every device over Wi-Fi.",
      "warning"
    );
    return;
  }

  hideAlert();
  setScannerPill("Starting Camera...", "warning");
  scanToggleBtn.disabled = true;

  try {
    nativeDetector = await initDetector();
    try {
      mediaStream = await navigator.mediaDevices.getUserMedia({
        video: {
          facingMode: { ideal: "environment" },
          width: { ideal: 1280 },
          height: { ideal: 720 },
        },
        audio: false,
      });
    } catch (_) {
      mediaStream = await navigator.mediaDevices.getUserMedia({
        video: true,
        audio: false,
      });
    }

    videoEl.setAttribute("playsinline", "true");
    videoEl.setAttribute("webkit-playsinline", "true");
    videoEl.muted = true;
    videoEl.srcObject = mediaStream;
    await videoEl.play();

    scanToggleBtn.textContent = "Stop Camera";
    setScannerPill("Scanning Live", "participated");
    scannerHint.textContent = "Point camera at the participant's QR pass";
    scannerEngine.textContent = nativeDetector ? "Hardware BarcodeDetector + jsQR" : "Fast Canvas jsQR";

    scanLoop();
  } catch (err) {
    stopScanner();
    showAlert(`Unable to start camera: ${err.message || err}`, "error");
  } finally {
    scanToggleBtn.disabled = false;
  }
}

scanToggleBtn.addEventListener("click", () => {
  if (mediaStream) {
    stopScanner();
  } else {
    startScanner();
  }
});

// Universal cross-device QR photo/camera fallback (works on iOS, Android, and plain HTTP Wi-Fi)
async function decodeImageFile(file) {
  const imgUrl = URL.createObjectURL(file);
  try {
    const img = await new Promise((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("Could not load selected image"));
      el.src = imgUrl;
    });

    const detector = await initDetector();
    if (detector) {
      try {
        const codes = await detector.detect(img);
        if (codes && codes.length > 0 && codes[0].rawValue) {
          return codes[0].rawValue;
        }
      } catch (_) {}
    }

    if (typeof window.jsQR === "function") {
      const ctx = canvasEl.getContext("2d", { willReadFrequently: true });
      const widths = [Math.min(1000, img.naturalWidth), Math.min(640, img.naturalWidth), Math.min(400, img.naturalWidth)];
      for (const targetW of widths) {
        if (targetW < 1) continue;
        const scale = targetW / img.naturalWidth;
        const targetH = Math.max(1, Math.round(img.naturalHeight * scale));
        canvasEl.width = targetW;
        canvasEl.height = targetH;
        ctx.drawImage(img, 0, 0, targetW, targetH);
        const data = ctx.getImageData(0, 0, targetW, targetH);
        const code = window.jsQR(data.data, targetW, targetH, {
          inversionAttempts: "attemptBoth",
        });
        if (code && code.data) {
          return code.data;
        }
      }
    }
    return null;
  } finally {
    URL.revokeObjectURL(imgUrl);
  }
}

scanPhotoBtn.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    qrFileInput.value = "";
    qrFileInput.click();
  }
});
scanPhotoBtn.addEventListener("click", () => {
  qrFileInput.value = "";
});

qrFileInput.addEventListener("change", async () => {
  const file = qrFileInput.files && qrFileInput.files[0];
  if (!file) return;
  hideAlert();
  setScannerPill("Reading QR Image...", "warning");
  try {
    const token = await decodeImageFile(file);
    if (!token) {
      setScannerPill("No QR Found", "invalid");
      showAlert("Could not detect a QR code in that photo. Try moving closer with better lighting.", "warning");
      return;
    }
    const gameId = Number(gameSelect.value);
    setScannerPill(`Detected: ${token.trim()}`, "winner");
    await verifyParticipant(token.trim(), gameId);
  } catch (err) {
    setScannerPill("Read Error", "invalid");
    showAlert(err.message || "Unable to read QR image.", "error");
  }
});

loadAssignedGames();
showSection(window.location.hash.replace(/^#/, ""), false);
