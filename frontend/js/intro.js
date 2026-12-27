/**
 * ENVISION ARENA — Premium Cinematic 3D Typography Intro
 * Timeline (10.0s total):
 *   0.0s – 1.5s : Black screen + subtle atmospheric lighting & depth
 *   1.5s – 5.5s : Choreographed 3D letter arrivals with 360° axis rotations
 *   5.5s – 7.0s : Final assembly, natural settle & specular light highlight
 *   7.0s – 8.5s : Hold completed title with subtle cinematic lighting
 *   8.5s – 10.0s: Fade to complete blackness & reveal Envision Arena website
 */

(() => {
  const overlay = document.getElementById("intro-overlay");
  if (!overlay) return;

  const prefersReduced =
    window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const finishImmediately = () => {
    document.body.classList.remove("intro-active");
    overlay.classList.add("is-hidden");
    overlay.setAttribute("aria-hidden", "true");
  };

  if (prefersReduced) {
    finishImmediately();
    return;
  }

  const canvas = document.getElementById("intro-canvas");
  const ctx = canvas ? canvas.getContext("2d", { alpha: true }) : null;
  const vignette = document.getElementById("intro-vignette");
  const lockup = document.getElementById("intro-lockup");
  const wordEnvision = document.getElementById("intro-word-envision");
  const wordArena = document.getElementById("intro-word-arena");
  const sweepEl = document.getElementById("intro-sweep");
  const rimLineEl = document.getElementById("intro-rim-line");
  const blackoutEl = document.getElementById("intro-blackout");
  const skipBtn = document.getElementById("intro-skip");

  const WORD_1 = "ENVISION";
  const WORD_2 = "ARENA";

  // Smooth cinematic easing functions
  const clamp01 = (v) => (v < 0 ? 0 : v > 1 ? 1 : v);
  const lerp = (a, b, t) => a + (b - a) * t;

  // Smooth acceleration + long, controlled deceleration (zero bounce)
  const easeInOutQuart = (t) =>
    t < 0.5 ? 8 * t * t * t * t : 1 - Math.pow(-2 * t + 2, 4) / 2;

  const easeOutExpo = (t) =>
    t === 1 ? 1 : 1 - Math.pow(2, -10 * t);

  const easeInOutCubic = (t) =>
    t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;

  // Choreographed 3D trajectories for all 13 letters
  // Each letter has a distinct 3D origin (x, y, z in viewport-relative units)
  // and a full 360-degree rotation around its primary/compound 3D axis.
  const TRAJECTORIES = [
    // ENVISION (indices 0..7)
    { order: 0,  x: -0.46, y: -0.26, z: -980,  rx: 360,  ry: -180, rz: -45  }, // E
    { order: 4,  x: -0.32, y:  0.34, z:  460,  rx: -180, ry:  360, rz:  30  }, // N
    { order: 7,  x: -0.14, y: -0.42, z: -760,  rx: 360,  ry:  120, rz: -25  }, // V
    { order: 10, x:  0.00, y:  0.38, z: -1150, rx: 0,    ry:  360, rz:  18  }, // I
    { order: 11, x:  0.04, y: -0.38, z:  500,  rx: -360, ry: -120, rz: -20  }, // S
    { order: 8,  x:  0.18, y:  0.40, z: -820,  rx: 140,  ry: -360, rz:  32  }, // I
    { order: 5,  x:  0.34, y: -0.32, z:  440,  rx: -360, ry:  180, rz: -38  }, // O
    { order: 1,  x:  0.48, y:  0.24, z: -960,  rx: 180,  ry:  360, rz:  45  }, // N

    // ARENA (indices 8..12)
    { order: 2,  x: -0.42, y:  0.36, z: -860,  rx: -360, ry:  160, rz:  40  }, // A
    { order: 6,  x: -0.22, y: -0.36, z:  420,  rx: 160,  ry: -360, rz: -28  }, // R
    { order: 12, x:  0.00, y:  0.04, z: -1250, rx: 360,  ry:  360, rz:  0   }, // E (focal center)
    { order: 9,  x:  0.24, y: -0.34, z:  430,  rx: -160, ry:  360, rz:  28  }, // N
    { order: 3,  x:  0.44, y:  0.34, z: -880,  rx: 360,  ry: -160, rz: -40  }, // A
  ];

  // Build 3D extruded letter elements
  const letterItems = [];

  const createWordLetters = (word, container, startIdx) => {
    for (let i = 0; i < word.length; i++) {
      const char = word[i];
      const slot = document.createElement("span");
      slot.className = "intro-letter-slot";

      const letter = document.createElement("span");
      letter.className = "intro-letter";

      // 4 subtle 3D extrusion depth layers behind the primary face
      const depths = [-6, -4.5, -3, -1.5];
      for (const dz of depths) {
        const depthEl = document.createElement("span");
        depthEl.className = "intro-letter-depth";
        depthEl.setAttribute("aria-hidden", "true");
        depthEl.textContent = char;
        depthEl.style.transform = `translateZ(${dz}px)`;
        letter.appendChild(depthEl);
      }

      const faceEl = document.createElement("span");
      faceEl.className = "intro-letter-face";
      faceEl.textContent = char;
      letter.appendChild(faceEl);

      slot.appendChild(letter);
      container.appendChild(slot);

      const traj = TRAJECTORIES[startIdx + i];
      // Orchestrated stagger across 1.5s – 5.5s:
      // 13 letters * 180ms stagger = 2160ms; travel duration = 1840ms
      // Last letter starts at 1500 + 12*180 = 3660ms, finishes at 5500ms
      const startTime = 1500 + traj.order * 180;
      const duration = 1840;

      letterItems.push({
        el: letter,
        traj,
        startTime,
        duration,
        lastBlur: -1,
      });
    }
  };

  createWordLetters(WORD_1, wordEnvision, 0);
  createWordLetters(WORD_2, wordArena, WORD_1.length);

  // Canvas atmospheric particles & volumetric lighting
  let width = 0;
  let height = 0;
  let dpr = 1;

  const MOTES_COUNT = 42;
  const motes = Array.from({ length: MOTES_COUNT }, (_, idx) => ({
    x: ((idx * 73) % 100) / 100,
    y: ((idx * 41 + 17) % 100) / 100,
    z: 0.25 + ((idx * 29) % 75) / 100,
    vx: (((idx % 7) - 3) * 0.000018),
    vy: -0.000015 - ((idx % 5) * 0.000008),
    radius: 0.6 + (idx % 3) * 0.55,
    alpha: 0.14 + (idx % 4) * 0.09,
    lime: idx % 5 === 0,
  }));

  const resizeCanvas = () => {
    if (!canvas) return;
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    width = window.innerWidth;
    height = window.innerHeight;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    if (ctx) {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
  };

  resizeCanvas();
  window.addEventListener("resize", resizeCanvas, { passive: true });

  const renderAtmosphere = (elapsed) => {
    if (!ctx || !width || !height) return;
    ctx.clearRect(0, 0, width, height);

    // 0.0s – 1.5s: gentle atmospheric emergence from pure black
    const introGlow = clamp01((elapsed - 250) / 1250);
    // 8.5s – 9.3s: dim down into blackout
    const outDim = 1 - clamp01((elapsed - 8500) / 800);
    const masterAlpha = easeInOutCubic(introGlow) * outDim;

    if (masterAlpha <= 0.001) return;

    const cx = width * 0.5;
    const cy = height * 0.5;

    // Subtle deep volumetric radial glow
    const holdPulse =
      elapsed > 5500 ? 1 + 0.08 * Math.sin((elapsed - 5500) * 0.0025) : 1;
    const glowRadius = Math.max(width, height) * 0.48 * holdPulse;

    const grad = ctx.createRadialGradient(cx, cy, 0, cx, cy, glowRadius);
    grad.addColorStop(0, `rgba(227, 255, 5, ${0.065 * masterAlpha})`);
    grad.addColorStop(0.35, `rgba(236, 229, 209, ${0.032 * masterAlpha})`);
    grad.addColorStop(0.7, `rgba(20, 22, 16, ${0.02 * masterAlpha})`);
    grad.addColorStop(1, "rgba(0, 0, 0, 0)");

    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, width, height);

    // Subtle anamorphic horizontal light hint during assembly & hold
    if (elapsed > 1400) {
      const beamStrength =
        clamp01((elapsed - 1400) / 1800) *
        (elapsed > 5500 ? 0.11 : 0.055) *
        masterAlpha;
      const beamGrad = ctx.createLinearGradient(0, cy, width, cy);
      beamGrad.addColorStop(0, "rgba(227, 255, 5, 0)");
      beamGrad.addColorStop(0.5, `rgba(227, 255, 5, ${beamStrength})`);
      beamGrad.addColorStop(1, "rgba(227, 255, 5, 0)");
      ctx.fillStyle = beamGrad;
      ctx.fillRect(0, cy - 1.5, width, 3);
    }

    // Floating 3D depth dust motes
    for (let i = 0; i < motes.length; i++) {
      const m = motes[i];
      m.x = (m.x + m.vx * 16 + 1) % 1;
      m.y = (m.y + m.vy * 16 + 1) % 1;
      const px = m.x * width;
      const py = m.y * height;
      const a = m.alpha * masterAlpha;
      ctx.fillStyle = m.lime
        ? `rgba(227, 255, 5, ${a})`
        : `rgba(236, 229, 209, ${a * 0.75})`;
      ctx.beginPath();
      ctx.arc(px, py, m.radius * m.z, 0, Math.PI * 2);
      ctx.fill();
    }
  };

  let rafId = 0;
  let startTs = 0;
  let finished = false;
  let skipRequested = false;

  const cleanup = () => {
    cancelAnimationFrame(rafId);
    window.removeEventListener("resize", resizeCanvas);
    finishImmediately();
  };

  if (skipBtn) {
    skipBtn.addEventListener("click", () => {
      if (finished) return;
      skipRequested = true;
      finished = true;
      if (blackoutEl) blackoutEl.style.opacity = "1";
      setTimeout(cleanup, 260);
    });
  }

  const tick = (now) => {
    if (finished || skipRequested) return;
    if (!startTs) startTs = now;
    const elapsed = now - startTs;

    // Show subtle vignette & skip button after initial pure black beat
    if (elapsed > 350 && vignette && !vignette.classList.contains("is-active")) {
      vignette.classList.add("is-active");
    }
    if (elapsed > 1500 && skipBtn && !skipBtn.classList.contains("is-visible")) {
      skipBtn.classList.add("is-visible");
    }

    // 1. Atmospheric background canvas
    renderAtmosphere(elapsed);

    // 2. Individual 3D alphabet trajectories (1.5s – 5.5s)
    const vw = width || window.innerWidth;
    const vh = height || window.innerHeight;
    const isMobile = vw < 640;
    const spreadScale = isMobile ? 0.72 : 1;

    for (let i = 0; i < letterItems.length; i++) {
      const item = letterItems[i];
      const rawT = clamp01((elapsed - item.startTime) / item.duration);

      if (rawT <= 0) {
        item.el.style.opacity = "0";
        continue;
      }

      const eased = easeInOutQuart(rawT);
      const inv = 1 - eased;

      // Smooth 3D position converging to (0, 0, 0)
      const tx = item.traj.x * vw * spreadScale * inv;
      const ty = item.traj.y * vh * spreadScale * inv;
      const tz = item.traj.z * (isMobile ? 0.75 : 1) * inv;

      // Smooth 360-degree rotation resolving to (0, 0, 0)
      const rx = item.traj.rx * inv;
      const ry = item.traj.ry * inv;
      const rz = item.traj.rz * inv;

      // Smooth fade-in during first 22% of flight
      const opacity = clamp01(rawT / 0.22);

      // Subtle velocity-coupled motion blur (peaks mid-flight, 0 at rest)
      const velocity = Math.sin(rawT * Math.PI);
      const blurPx = rawT >= 0.985 ? 0 : +(velocity * 3.2).toFixed(2);

      item.el.style.opacity = opacity.toFixed(3);
      item.el.style.transform = `translate3d(${tx.toFixed(2)}px, ${ty.toFixed(2)}px, ${tz.toFixed(2)}px) rotateX(${rx.toFixed(2)}deg) rotateY(${ry.toFixed(2)}deg) rotateZ(${rz.toFixed(2)}deg)`;

      if (blurPx !== item.lastBlur) {
        item.el.style.filter = blurPx > 0.05 ? `blur(${blurPx}px)` : "none";
        item.lastBlur = blurPx;
      }
    }

    // 3. Title Assembly & Subtle Final Settle + Lighting (5.5s – 8.5s)
    if (lockup) {
      if (elapsed >= 5300 && elapsed < 8500) {
        // Gentle final Z-dolly settle from +18px to 0px between 5.3s and 6.4s
        const settleT = easeOutExpo(clamp01((elapsed - 5300) / 1100));
        const zSettle = lerp(18, 0, settleT);
        lockup.style.transform = `translate3d(0, 0, ${zSettle.toFixed(2)}px)`;
      } else if (elapsed >= 8500) {
        // Subtle recession during fade to black
        const outT = easeInOutCubic(clamp01((elapsed - 8500) / 800));
        const scale = lerp(1, 0.965, outT);
        lockup.style.transform = `translate3d(0, 0, 0) scale(${scale.toFixed(4)})`;
      }
    }

    // Horizon rim line expansion (5.55s – 6.6s)
    if (rimLineEl) {
      if (elapsed >= 5550 && elapsed <= 8500) {
        const lineT = easeOutExpo(clamp01((elapsed - 5550) / 1050));
        rimLineEl.style.opacity = clamp01(lineT * 1.4).toFixed(3);
        rimLineEl.style.transform = `scaleX(${lineT.toFixed(4)})`;
      } else if (elapsed > 8500) {
        const fadeT = 1 - clamp01((elapsed - 8500) / 600);
        rimLineEl.style.opacity = fadeT.toFixed(3);
      }
    }

    // Specular light sweep across completed title (5.85s – 7.15s)
    if (sweepEl) {
      if (elapsed >= 5850 && elapsed <= 7150) {
        const sweepT = easeInOutCubic((elapsed - 5850) / 1300);
        const xPct = lerp(-110, 120, sweepT);
        const sweepAlpha = Math.sin(sweepT * Math.PI) * 0.95;
        sweepEl.style.opacity = sweepAlpha.toFixed(3);
        sweepEl.style.transform = `translate3d(${xPct.toFixed(1)}%, 0, 40px)`;
      } else {
        sweepEl.style.opacity = "0";
      }
    }

    // 4. Final Transition (8.5s – 10.0s)
    // 8.5s – 9.3s: Fade scene into complete blackness
    // 9.3s – 10.0s: Smoothly reveal the actual Envision Arena website
    if (blackoutEl && elapsed >= 8500 && elapsed < 9300) {
      const blackT = easeInOutCubic((elapsed - 8500) / 800);
      blackoutEl.style.opacity = blackT.toFixed(3);
    } else if (elapsed >= 9300 && elapsed < 10000) {
      if (blackoutEl) blackoutEl.style.opacity = "1";
      if (document.body.classList.contains("intro-active")) {
        document.body.classList.remove("intro-active");
      }
      if (skipBtn) skipBtn.style.opacity = "0";
      const revealT = easeInOutCubic((elapsed - 9300) / 700);
      overlay.style.opacity = (1 - revealT).toFixed(3);
    } else if (elapsed >= 10000) {
      finished = true;
      cleanup();
      return;
    }

    rafId = requestAnimationFrame(tick);
  };

  rafId = requestAnimationFrame(tick);
})();
