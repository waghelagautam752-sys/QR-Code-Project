import { apiFetch, logout, requireRolePage } from "./api.js";

const user = requireRolePage("volunteer");
if (user) {
  document.getElementById("volunteer-name").textContent = user.full_name;
}
document.getElementById("logout-btn").addEventListener("click", logout);

const alertBox = document.getElementById("vol-alert");
const gameSelect = document.getElementById("game-select");
const qrInput = document.getElementById("qr-input");
const verifyBtn = document.getElementById("verify-btn");
const verifyEmpty = document.getElementById("verify-empty");
const verifyLoading = document.getElementById("verify-loading");
const verifyLoadingText = document.getElementById("verify-loading-text");
const verifyDetails = document.getElementById("verify-details");
const verifyBadge = document.getElementById("verify-badge");
const submitForm = document.getElementById("submit-form");
const submitBtn = document.getElementById("submit-btn");
const clearBtn = document.getElementById("clear-btn");

const scanToggleBtn = document.getElementById("scan-toggle-btn");
const scanPhotoBtn = document.getElementById("scan-photo-btn");
const qrFileInput = document.getElementById("qr-file-input");
const scannerBox = document.getElementById("scanner-box");
const scannerViewport = document.getElementById("scanner-viewport");
const scannerStatusPill = document.getElementById("scanner-status-pill");
const scannerHint = document.getElementById("scanner-hint");
const scannerEngine = document.getElementById("scanner-engine");
const videoEl = document.getElementById("qr-video");
const canvasEl = document.getElementById("qr-canvas");

let currentVerified = null;
let currentIdempotencyKey = null;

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
  verifyDetails.classList.add("hidden");
  submitForm.classList.add("hidden");
  verifyEmpty.classList.remove("hidden");
  setVerifyBadge("");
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

async function verifyParticipant(qrToken, gameId, fromScanner = false) {
  const cleanToken = qrToken.trim();
  if (!cleanToken) return;
  if (!gameId) {
    showAlert("Please select an assigned game.", "warning");
    return;
  }
  if (isVerifying) return;

  isVerifying = true;
  verifyBtn.disabled = true;
  hideAlert();
  verifyEmpty.classList.add("hidden");
  verifyLoadingText.textContent = `Verifying ${cleanToken}...`;
  verifyLoading.classList.remove("hidden");

  try {
    const res = await apiFetch("/api/v1/qr/verify", {
      method: "POST",
      body: JSON.stringify({ qr_token: cleanToken, game_id: gameId }),
    });

    verifyLoading.classList.add("hidden");
    verifyDetails.classList.remove("hidden");
    document.getElementById("v-student-name").textContent = res.student_name || "Unknown";
    document.getElementById("v-college-name").textContent = res.college_name || "Unknown";
    document.getElementById("v-game-name").textContent = res.game_name;
    document.getElementById("v-status-msg").textContent = res.message;

    if (res.valid && res.eligible) {
      currentVerified = { qr_token: cleanToken, game_id: gameId };
      currentIdempotencyKey = `env-${gameId}-${cleanToken}-${Date.now()}`;
      setVerifyBadge("Eligible", "winner");
      submitForm.classList.remove("hidden");
      if (fromScanner && mediaStream) {
        setScannerPill("Verified — Submit Result", "winner");
        scannerHint.textContent = "Verified! Submit points or scan the next student.";
      }
    } else {
      currentVerified = null;
      submitForm.classList.add("hidden");
      if (res.already_participated) {
        setVerifyBadge("Already Participated", "warning");
        showAlert(`${res.student_name}: ${res.message}`, "warning");
      } else {
        setVerifyBadge("Invalid QR", "invalid");
        showAlert(res.message, "error");
      }
      if (fromScanner && mediaStream) {
        setScannerPill("Ready for Next Scan", "participated");
        scannerHint.textContent = "Scanner stays active — present the next QR pass.";
      }
    }
  } catch (err) {
    verifyLoading.classList.add("hidden");
    setVerifyBadge("Verification Error", "invalid");
    showAlert(err.message || "QR verification failed. Check connection and retry.", "error");
    if (fromScanner && mediaStream) {
      setScannerPill("Ready for Next Scan", "participated");
    }
  } finally {
    isVerifying = false;
    verifyBtn.disabled = false;
  }
}

document.getElementById("verify-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const gameId = Number(gameSelect.value);
  const qrToken = qrInput.value.trim();
  lastScanKey = `${gameId}:${qrToken}`;
  lastScanAt = Date.now();
  await verifyParticipant(qrToken, gameId, false);
});

submitForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!currentVerified || isSubmitting) return;

  isSubmitting = true;
  submitBtn.disabled = true;
  submitBtn.textContent = "Submitting...";

  const result = document.getElementById("result-select").value;
  const notes = document.getElementById("notes-input").value.trim();

  try {
    const res = await apiFetch("/api/v1/participation", {
      method: "POST",
      body: JSON.stringify({
        qr_token: currentVerified.qr_token,
        game_id: currentVerified.game_id,
        result,
        idempotency_key: currentIdempotencyKey,
        notes,
      }),
    });
    showAlert(res.message, "success");
    setVerifyBadge("Recorded", "winner");
    submitForm.classList.add("hidden");
    document.getElementById("v-status-msg").textContent = `Recorded: ${res.result} (+${res.points_awarded} pts)`;
    currentVerified = null;
    currentIdempotencyKey = null;
    qrInput.value = "";
    document.getElementById("notes-input").value = "";

    // Immediately ready for next student in queue without restarting camera
    lastScanKey = "";
    lastScanAt = 0;
    if (mediaStream) {
      setScannerPill("Scanning Live", "participated");
      scannerHint.textContent = "Recorded! Present the next student's QR pass.";
      scannerViewport.classList.remove("is-detected");
    }
  } catch (err) {
    showAlert(err.message || "Failed to record participation", "error");
  } finally {
    isSubmitting = false;
    submitBtn.disabled = false;
    submitBtn.textContent = "Confirm & Submit Points";
  }
});

clearBtn.addEventListener("click", () => {
  qrInput.value = "";
  resetVerificationPanel();
  if (mediaStream) {
    setScannerPill("Scanning Live", "participated");
    scannerHint.textContent = "Point camera at the participant's QR pass";
  }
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
  scannerBox.classList.add("hidden");
  scannerViewport.classList.remove("is-detected");
  scanToggleBtn.textContent = "Start Camera Scan";
  setScannerPill("Scanner Off", "neutral");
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
  qrInput.value = token;

  setTimeout(() => {
    scannerViewport.classList.remove("is-detected");
  }, 600);

  verifyParticipant(token, gameId, true);
}

async function scanLoop() {
  if (!mediaStream) return;

  if (!isVerifying && videoEl.readyState >= videoEl.HAVE_CURRENT_DATA && videoEl.videoWidth > 0) {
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

    if (!detected && typeof window.jsQR === "function") {
      const targetW = Math.min(360, videoEl.videoWidth);
      const scale = targetW / videoEl.videoWidth;
      const targetH = Math.max(1, Math.round(videoEl.videoHeight * scale));
      if (canvasEl.width !== targetW || canvasEl.height !== targetH) {
        canvasEl.width = targetW;
        canvasEl.height = targetH;
      }
      const ctx = canvasEl.getContext("2d", { willReadFrequently: true });
      ctx.drawImage(videoEl, 0, 0, targetW, targetH);
      const imgData = ctx.getImageData(0, 0, targetW, targetH);
      const code = window.jsQR(imgData.data, targetW, targetH, {
        inversionAttempts: "dontInvert",
      });
      if (code && code.data) {
        detected = code.data;
      }
    }

    if (detected) {
      handleDetectedToken(detected);
    }
  }

  // Schedule next scan tick (~80ms -> ~12.5 scans/sec, zero UI freeze)
  if (mediaStream) {
    scanTimerId = setTimeout(scanLoop, 80);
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
          width: { ideal: 640 },
          height: { ideal: 480 },
        },
        audio: false,
      });
    } catch (_) {
      // Fallback for laptops/devices that reject facingMode or resolution constraints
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

    scannerBox.classList.remove("hidden");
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

scanPhotoBtn.addEventListener("click", () => {
  qrFileInput.value = "";
  qrFileInput.click();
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
    qrInput.value = token.trim();
    const gameId = Number(gameSelect.value);
    setScannerPill(`Detected: ${token.trim()}`, "winner");
    await verifyParticipant(token.trim(), gameId, true);
  } catch (err) {
    setScannerPill("Read Error", "invalid");
    showAlert(err.message || "Unable to read QR image.", "error");
  }
});

loadAssignedGames();
