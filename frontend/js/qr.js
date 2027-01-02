// Renders a crisp, standards-compliant ISO/IEC 18004 QR code SVG using qrcode-generator.
// Never emits fake/unscannable fallback grids; renders an accessible retry state if unavailable.

function escapeAttr(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function renderQRErrorState(message, size) {
  const safeSize = Math.max(120, Number.isFinite(Number(size)) ? Math.round(Number(size)) : 200);
  const safeMsg = escapeAttr(message);
  return `<div class="qr-error-state" role="alert" style="width:${safeSize}px;min-height:${safeSize}px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:0.75rem;padding:1rem;text-align:center;background:#fff;color:#0f172a;border:2px dashed #dc2626;border-radius:6px;box-sizing:border-box;">
    <strong style="font-size:0.9rem;color:#991b1b;">QR Code Unavailable</strong>
    <span style="font-size:0.78rem;line-height:1.35;color:#334155;">${safeMsg}</span>
    <button type="button" class="btn btn-secondary btn-sm" data-qr-retry="true">Retry</button>
  </div>`;
}

export function renderQRPassSVG(token, size = 200) {
  const cleanToken = String(token ?? "").trim();
  const safeSize = Math.max(100, Number.isFinite(Number(size)) ? Math.round(Number(size)) : 200);

  if (!cleanToken) {
    return renderQRErrorState("No valid pass token was returned. Please retry.", safeSize);
  }

  if (typeof window !== "undefined" && typeof window.qrcode === "function") {
    try {
      const qr = window.qrcode(0, "M");
      qr.addData(cleanToken);
      qr.make();

      const count = qr.getModuleCount();
      const margin = 4;
      const total = count + margin * 2;
      const rects = [];

      for (let r = 0; r < count; r++) {
        for (let c = 0; c < count; c++) {
          if (qr.isDark(r, c)) {
            rects.push(`<rect x="${c + margin}" y="${r + margin}" width="1" height="1"/>`);
          }
        }
      }

      const safeLabel = escapeAttr(`QR Pass for ${cleanToken}`);
      return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${total} ${total}" width="${safeSize}" height="${safeSize}" shape-rendering="crispEdges" role="img" aria-label="${safeLabel}">
      <rect width="${total}" height="${total}" fill="#ffffff"/>
      <g fill="#000000">${rects.join("")}</g>
    </svg>`;
    } catch (_) {
      return renderQRErrorState("Unable to generate your scannable QR pass. Please retry.", safeSize);
    }
  }

  return renderQRErrorState(
    "QR encoder could not load offline. Check your connection and retry.",
    safeSize
  );
}
