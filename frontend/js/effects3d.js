// Electric Aurora UI Motion Engine:
// 1. Lightweight hero constellation particle canvas
// 2. Interactive cursor-tracking spotlight glow on cards/bento tiles
// 3. Holographic 3D prism cube with inertia/momentum drag + live AZ/EL telemetry
// 4. Scroll progress bar + IntersectionObserver reveals
// Zero impact on forms, auth, API calls, or QR code scannability.

const prefersReducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

// 1. Scroll Progress Rail
const progressBar = document.getElementById("env-scroll-progress-bar");
if (progressBar) {
  let ticking = false;
  const updateProgress = () => {
    const scrollTop = window.scrollY || document.documentElement.scrollTop;
    const maxScroll = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
    progressBar.style.transform = `scaleX(${Math.min(1, Math.max(0, scrollTop / maxScroll)).toFixed(4)})`;
    ticking = false;
  };
  window.addEventListener("scroll", () => {
    if (!ticking) {
      ticking = true;
      requestAnimationFrame(updateProgress);
    }
  }, { passive: true });
  updateProgress();
}

// 2. IntersectionObserver Reveals
const revealEls = document.querySelectorAll(".env-reveal");
if (revealEls.length > 0) {
  if (prefersReducedMotion || !("IntersectionObserver" in window)) {
    revealEls.forEach((el) => el.classList.add("is-visible"));
  } else {
    const io = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add("is-visible");
          io.unobserve(entry.target);
        }
      });
    }, { threshold: 0.12 });
    revealEls.forEach((el) => io.observe(el));
  }
}

// 3. Cursor-Tracking Spotlight Glow on Cards, Step Tiles & Bento Tiles
document.querySelectorAll(".card, .step-card, .env-bento-tile").forEach((el) => {
  el.addEventListener("pointermove", (e) => {
    const r = el.getBoundingClientRect();
    el.style.setProperty("--mx", `${((e.clientX - r.left) / r.width) * 100}%`);
    el.style.setProperty("--my", `${((e.clientY - r.top) / r.height) * 100}%`);
  });
});

// 4. Lightweight Constellation Particle Canvas (Hero only)
const canvas = document.getElementById("env-fx-canvas");
if (canvas && !prefersReducedMotion) {
  const ctx = canvas.getContext("2d");
  const colors = ["#FF3D00", "#FF8C00", "#FFD60A", "#FF1744"];
  const mouse = { x: -9999, y: -9999 };
  let w = 0;
  let h = 0;
  let particles = [];

  const resize = () => {
    const rect = canvas.parentElement.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    w = rect.width;
    h = rect.height;
    canvas.width = Math.max(1, Math.floor(w * dpr));
    canvas.height = Math.max(1, Math.floor(h * dpr));
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  };

  const initParticles = () => {
    const count = Math.min(42, Math.max(20, Math.floor(w / 32)));
    particles = Array.from({ length: count }, (_, i) => ({
      x: Math.random() * w,
      y: Math.random() * h,
      vx: (Math.random() - 0.5) * 0.45,
      vy: (Math.random() - 0.5) * 0.45,
      r: 1.3 + Math.random() * 1.9,
      c: colors[i % colors.length],
    }));
  };

  const parent = canvas.parentElement;
  parent.addEventListener("pointermove", (e) => {
    const rect = parent.getBoundingClientRect();
    mouse.x = e.clientX - rect.left;
    mouse.y = e.clientY - rect.top;
  });
  parent.addEventListener("pointerleave", () => {
    mouse.x = -9999;
    mouse.y = -9999;
  });

  window.addEventListener("resize", () => {
    resize();
    initParticles();
  });

  resize();
  initParticles();

  const draw = () => {
    ctx.clearRect(0, 0, w, h);
    for (let i = 0; i < particles.length; i++) {
      const p = particles[i];
      p.x += p.vx;
      p.y += p.vy;
      if (p.x < 0 || p.x > w) p.vx *= -1;
      if (p.y < 0 || p.y > h) p.vy *= -1;

      const mdx = p.x - mouse.x;
      const mdy = p.y - mouse.y;
      const mDist = Math.hypot(mdx, mdy);
      if (mDist < 120 && mDist > 0.1) {
        const push = (1 - mDist / 120) * 0.6;
        p.x += (mdx / mDist) * push;
        p.y += (mdy / mDist) * push;
      }

      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
      ctx.fillStyle = p.c;
      ctx.fill();

      for (let j = i + 1; j < particles.length; j++) {
        const q = particles[j];
        const dist = Math.hypot(p.x - q.x, p.y - q.y);
        if (dist < 115) {
          ctx.beginPath();
          ctx.moveTo(p.x, p.y);
          ctx.lineTo(q.x, q.y);
          ctx.strokeStyle = `rgba(255, 140, 0, ${(1 - dist / 115) * 0.22})`;
          ctx.lineWidth = 1;
          ctx.stroke();
        }
      }
    }
    requestAnimationFrame(draw);
  };
  requestAnimationFrame(draw);
}

// 5. Interactive Holographic 3D Glass Prism Cube with Inertia Drag
const stage = document.getElementById("env-3d-stage");
const rig = document.getElementById("env-3d-rig");
const telemetryEl = document.getElementById("env-3d-telemetry");

if (stage && rig && !prefersReducedMotion) {
  let rotX = -22;
  let rotY = 34;
  let velX = 0;
  let velY = 0;
  let isDragging = false;
  let lastX = 0;
  let lastY = 0;
  let resumeTimer = null;
  let momentumId = null;

  const updateTelemetry = () => {
    if (!telemetryEl) return;
    const normY = (((Math.round(rotY) % 360) + 360) % 360).toString().padStart(3, "0");
    telemetryEl.innerHTML = `AZ <strong>${normY}&deg;</strong> &bull; EL <strong>${Math.round(rotX)}&deg;</strong>`;
  };

  const applyRotation = () => {
    rig.style.transform = `rotateX(${rotX.toFixed(1)}deg) rotateY(${rotY.toFixed(1)}deg)`;
    updateTelemetry();
  };

  const stopMomentum = () => {
    if (momentumId) {
      cancelAnimationFrame(momentumId);
      momentumId = null;
    }
  };

  const pauseAuto = () => {
    stage.classList.remove("is-auto");
    stopMomentum();
    if (resumeTimer) clearTimeout(resumeTimer);
  };

  const scheduleResume = () => {
    if (resumeTimer) clearTimeout(resumeTimer);
    resumeTimer = setTimeout(() => {
      rig.style.transform = "";
      stage.classList.add("is-auto");
      if (telemetryEl) telemetryEl.innerHTML = "DRAG TO ROTATE";
    }, 2400);
  };

  const runMomentum = () => {
    velX *= 0.92;
    velY *= 0.92;
    rotY += velY;
    rotX = Math.max(-75, Math.min(75, rotX - velX));
    applyRotation();
    if (Math.abs(velX) > 0.08 || Math.abs(velY) > 0.08) {
      momentumId = requestAnimationFrame(runMomentum);
    } else {
      momentumId = null;
      scheduleResume();
    }
  };

  stage.addEventListener("pointerdown", (e) => {
    isDragging = true;
    velX = 0;
    velY = 0;
    stage.classList.add("is-dragging");
    lastX = e.clientX;
    lastY = e.clientY;
    pauseAuto();
    applyRotation();
    stage.setPointerCapture(e.pointerId);
  });

  stage.addEventListener("pointermove", (e) => {
    if (isDragging) {
      const dx = e.clientX - lastX;
      const dy = e.clientY - lastY;
      lastX = e.clientX;
      lastY = e.clientY;
      velY = dx * 0.72;
      velX = dy * 0.72;
      rotY += velY;
      rotX = Math.max(-75, Math.min(75, rotX - velX));
      applyRotation();
      return;
    }
    const rect = stage.getBoundingClientRect();
    const nx = (e.clientX - rect.left) / rect.width - 0.5;
    const ny = (e.clientY - rect.top) / rect.height - 0.5;
    pauseAuto();
    rotY = 34 + nx * 74;
    rotX = -22 - ny * 54;
    applyRotation();
  });

  const endDrag = () => {
    if (!isDragging) return;
    isDragging = false;
    stage.classList.remove("is-dragging");
    if (Math.abs(velX) > 0.25 || Math.abs(velY) > 0.25) {
      momentumId = requestAnimationFrame(runMomentum);
    } else {
      scheduleResume();
    }
  };

  stage.addEventListener("pointerup", endDrag);
  stage.addEventListener("pointercancel", endDrag);
  stage.addEventListener("pointerleave", () => {
    if (!isDragging) scheduleResume();
  });
}

// 6. Subtle 3D Tilt on Decorative Hero Step Tiles Only
if (!prefersReducedMotion) {
  document.querySelectorAll(".steps-grid .step-card").forEach((card) => {
    card.addEventListener("pointermove", (e) => {
      const rect = card.getBoundingClientRect();
      const nx = (e.clientX - rect.left) / rect.width - 0.5;
      const ny = (e.clientY - rect.top) / rect.height - 0.5;
      card.style.transform = `rotateX(${(-ny * 8).toFixed(1)}deg) rotateY(${(nx * 8).toFixed(1)}deg) translateZ(6px)`;
    });
    card.addEventListener("pointerleave", () => {
      card.style.transform = "";
    });
  });
}

// 7. Holographic VIP Pass Foil Sheen, Gentle Tilt & One-Click Demo Prefill
const vipPass = document.getElementById("login-card");
if (vipPass && vipPass.classList.contains("vip-pass")) {
  vipPass.addEventListener("pointermove", (e) => {
    const r = vipPass.getBoundingClientRect();
    const x = (e.clientX - r.left) / r.width;
    const y = (e.clientY - r.top) / r.height;
    vipPass.style.setProperty("--hx", `${(x * 100).toFixed(1)}%`);
    vipPass.style.setProperty("--hy", `${(y * 100).toFixed(1)}%`);
    if (!prefersReducedMotion && window.innerWidth > 960 && !vipPass.contains(document.activeElement)) {
      const ry = (x - 0.5) * 6;
      const rx = (0.5 - y) * 5;
      vipPass.style.transform = `perspective(1000px) rotateX(${rx.toFixed(1)}deg) rotateY(${ry.toFixed(1)}deg)`;
    }
  });
  vipPass.addEventListener("pointerleave", () => {
    vipPass.style.transform = "";
  });
  vipPass.addEventListener("focusin", () => {
    vipPass.style.transform = "";
  });
}

document.querySelectorAll(".vip-demo-chip[data-demo-email]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const emailEl = document.getElementById("email");
    const pwEl = document.getElementById("password");
    if (emailEl) emailEl.value = btn.getAttribute("data-demo-email") || "";
    if (pwEl) pwEl.value = btn.getAttribute("data-demo-pass") || "";
    if (emailEl) emailEl.focus();
  });
});
