import { apiFetch, getCurrentUserMeta, getToken } from "./api.js";

const base = "/api/v1/whatsapp-otp";
const section = document.getElementById("whatsapp-otp");
const sendForm = document.getElementById("wa-send");
const verifyForm = document.getElementById("wa-verify");
const message = document.getElementById("wa-message");
const user = getCurrentUserMeta();
let challenge;
let request;

const labels = {
  queued: "Code queued. Check WhatsApp or use Check Delivery Status.",
  sending: "Sending your code. Check WhatsApp shortly.",
  accepted: "WhatsApp accepted the code for sending.",
  sent: "Code sent. Check WhatsApp.",
  delivered: "Code delivered. Check WhatsApp.",
  read: "Code delivered. Check WhatsApp.",
  failed: "Delivery failed. Check the number and try again after the resend cooldown.",
  unknown: "Delivery is unconfirmed. Check WhatsApp before requesting another code.",
  expired: "This code is no longer usable. Request another code.",
  verified: "WhatsApp number verified.",
};

function show(status) {
  message.textContent = labels[status] || "Delivery status unavailable.";
  verifyForm.classList.toggle("hidden", ["verified", "expired", "failed"].includes(status));
}

async function check() {
  if (challenge) show((await apiFetch(`${base}/challenges/${challenge}`)).status);
}

async function perform(action) {
  const buttons = [...section.querySelectorAll("button")];
  for (const button of buttons) button.disabled = true;
  try {
    await action();
  } catch (error) {
    message.textContent = error.message;
  } finally {
    for (const button of buttons) button.disabled = false;
  }
}

sendForm.addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    const phone = document.getElementById("wa-phone").value.trim();
    if (!/^\+[1-9][0-9]{7,14}$/.test(phone)) throw new Error("Enter the number with its country code, without spaces.");
    if (request?.phone !== phone) request = { phone, request_id: crypto.randomUUID(), consent: true };
    const result = await apiFetch(`${base}/challenges`, { method: "POST", body: JSON.stringify(request) });
    challenge = result.challenge_id;
    request = null;
    sendForm.reset();
    show("queued");
  });
});

verifyForm.addEventListener("submit", (event) => {
  event.preventDefault();
  perform(async () => {
    const code = document.getElementById("wa-code").value;
    await apiFetch(`${base}/challenges/${challenge}/verify`, { method: "POST", body: JSON.stringify({ code }) });
    verifyForm.reset();
    show("verified");
  });
});

document.getElementById("wa-status").addEventListener("click", () => perform(check));
if (user?.role === "student" && getToken()) {
  perform(async () => {
    const state = await apiFetch(`${base}/enabled`);
    if (!state.enabled) return;
    section.classList.remove("hidden");
    if (state.latest) {
      challenge = state.latest.challenge_id;
      show(state.latest.status);
    }
  });
}
