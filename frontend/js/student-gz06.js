// Envision 2027 — Student Portal GZ-06 // Hazard X-Tape & Typo Zine Background
// Scoped strictly to frontend/student.html. Never touches QR code rendering or API logic.

(() => {
  if (document.getElementById("gz06-bg")) return;

  const layer = document.createElement("div");
  layer.id = "gz06-bg";
  layer.setAttribute("aria-hidden", "true");

  const yellowText =
    "▲ CAUTION // LIVE ZONE &nbsp; ▲ VIP ACCESS // SCAN ONLY &nbsp; ▲ CAUTION // LIVE ZONE &nbsp; ▲ VIP ACCESS // SCAN ONLY &nbsp;";
  const redText =
    "★ ENVISION 2027 &nbsp; ★ +10 WINNER &nbsp; ★ ENVISION ARENA &nbsp; ★ ENVISION 2027 &nbsp; ★ +10 WINNER &nbsp; ★ ENVISION ARENA &nbsp;";

  layer.innerHTML = `
    <div class="gz06-halftone"></div>
    <div class="gz06-typo-wall" id="gz06-typo-wall">
      <div class="gz06-typo-line gz06-typo-line--1">ENVISION ARENA &nbsp; // &nbsp; ENVISION ARENA &nbsp; // &nbsp; ENVISION ARENA</div>
      <div class="gz06-typo-line gz06-typo-line--2">ENVISION &nbsp; 2027 &nbsp; ENVISION &nbsp; 2027</div>
      <div class="gz06-typo-line gz06-typo-line--3">2027 ARENA &nbsp; ★ &nbsp; SCAN PASS &nbsp; ★ &nbsp; 2027 ARENA</div>
    </div>

    <div class="gz06-cross gz06-cross--a"></div>
    <div class="gz06-cross gz06-cross--b"></div>

    <div class="gz06-tape gz06-tape--tr">
      <div class="gz06-tape-hazard"></div>
      <div class="gz06-tape-band">
        <span class="gz06-tape-track">${yellowText}${yellowText}</span>
      </div>
    </div>

    <div class="gz06-tape gz06-tape--bl">
      <div class="gz06-tape-hazard"></div>
      <div class="gz06-tape-band">
        <span class="gz06-tape-track">${yellowText}${yellowText}</span>
      </div>
    </div>

    <div class="gz06-tape gz06-tape--br">
      <div class="gz06-tape-hazard"></div>
      <div class="gz06-tape-band">
        <span class="gz06-tape-track gz06-tape-track--rev">${yellowText}${yellowText}</span>
      </div>
    </div>

    <div class="gz06-tape gz06-tape--br-cross">
      <div class="gz06-tape-hazard--red"></div>
      <div class="gz06-tape-band gz06-tape-band--blaze">
        <span class="gz06-tape-track gz06-tape-track--rev">${redText}${redText}</span>
      </div>
    </div>
  `;

  document.body.prepend(layer);

  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (reduced) return;

  const wall = document.getElementById("gz06-typo-wall");
  window.addEventListener("pointermove", (e) => {
    const px = ((e.clientX / window.innerWidth) - 0.5) * -18;
    const py = ((e.clientY / window.innerHeight) - 0.5) * -14;
    wall.style.setProperty("--gz-px", `${px.toFixed(1)}px`);
    wall.style.setProperty("--gz-py", `${py.toFixed(1)}px`);
  }, { passive: true });
})();
