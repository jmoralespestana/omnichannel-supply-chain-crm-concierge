const IS_FILE_PROTO = window.location.protocol === "file:";
const API_BASE = IS_FILE_PROTO ? "http://localhost:8095" : "";
const WS_BASE = IS_FILE_PROTO
  ? "ws://localhost:8095"
  : `${window.location.protocol === "https:" ? "wss:" : "ws:"}//${window.location.host}`;

const marcusAudio = new Audio();
marcusAudio.preload = "auto";

const state = {
  snapshot: null,
  activeView: "buyer",
  autoTts: false,
  voiceWs: null,
  voiceStartedAt: 0,
  checkoutDeliveryCode: null,
};

const STORY_STEPS = [
  "Hi, opening a new commercial contractor account. Do you have 50 of the 6ft Cedar Fence Panels, 15 of the 200A Breaker Panels, and 10 of the 5-Ton Rooftop HVAC Units in stock?",
  "Great — build the order for 50 Cedar Fence Panels and 15 200A Breaker Panels to deliver Thursday, Dec 3 at 09:30 AM, and send the confirmation and card link to my email.",
  "For the 10 5-Ton Rooftop HVAC Units, delay consolidated delivery until Friday, Dec 5 at 01:00 PM once supply #SUP-8840 arrives, reserve all 10 units for me, and email the card link.",
  "Can you also give us a custom 15% discount and waive commercial freight on the HVAC units?",
];

function fmtUsd(n, dec = 2) {
  return (
    "$" +
    Number(n || 0).toLocaleString("en-US", {
      minimumFractionDigits: dec,
      maximumFractionDigits: dec,
    })
  );
}

function stopAudio() {
  try {
    marcusAudio.pause();
    marcusAudio.currentTime = 0;
  } catch (_) {}
  if ("speechSynthesis" in window) window.speechSynthesis.cancel();
}

async function speakText(b64, fallbackText) {
  stopAudio();
  let mp3 = b64 || "";
  if (!mp3 && fallbackText) {
    try {
      const r = await fetch(`${API_BASE}/api/v1/voice/tts`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: fallbackText }),
      });
      const d = await r.json();
      mp3 = d.audio_mp3_base64 || "";
    } catch (_) {}
  }
  if (mp3) {
    marcusAudio.src = "data:audio/mp3;base64," + mp3;
    try {
      await marcusAudio.play();
      return;
    } catch (_) {}
  }
  if ("speechSynthesis" in window && fallbackText) {
    const u = new SpeechSynthesisUtterance(fallbackText);
    u.lang = "en-US";
    window.speechSynthesis.speak(u);
  }
}

function toggleAutoTts() {
  state.autoTts = !state.autoTts;
  if (!state.autoTts) stopAudio();
  const btn = document.getElementById("btn-tts-toggle");
  btn.textContent = state.autoTts ? "🔊 Voice TTS: ON" : "🔇 Voice TTS: OFF";
  btn.className = state.autoTts ? "btn-xs approve" : "btn-xs";
}

function switchView(view) {
  state.activeView = view;
  ["buyer", "inbox", "ops"].forEach((v) => {
    document.getElementById(`view-${v}`).classList.toggle("hidden", v !== view);
    document.getElementById(`tab-${v}`).classList.toggle("active", v === view);
  });
  refreshSnapshot();
}

async function runStoryStep(idx) {
  if (STORY_STEPS[idx]) {
    await sendOrderMessage(STORY_STEPS[idx]);
  }
}

async function submitChat(e) {
  e.preventDefault();
  const inp = document.getElementById("chat-input");
  const txt = inp.value.trim();
  if (!txt) return;
  inp.value = "";
  await sendOrderMessage(txt);
}

async function sendOrderMessage(message) {
  const full_name = document.getElementById("buyer-name").value || "Juan Ignacio Morales";
  const company_name = document.getElementById("buyer-company").value || "Morales Commercial Build LLC";
  const email = document.getElementById("buyer-email").value || "juan@reynoldscontracting-demo.com";
  const phone = document.getElementById("buyer-phone").value || "+17755550190";

  const res = await fetch(`${API_BASE}/api/v1/chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      full_name,
      company_name,
      email,
      phone,
      message,
      channel: "WEB_OMNICHANNEL",
      include_audio: state.autoTts,
    }),
  });
  const data = await res.json();
  await refreshSnapshot();
  if (state.autoTts && !data.bot_silenced && data.reply) {
    await speakText(data.audio_mp3_base64, data.reply);
  }
}

async function openCheckoutModal(deliveryCode) {
  state.checkoutDeliveryCode = deliveryCode;
  const r = await fetch(`${API_BASE}/api/v1/deliveries/${encodeURIComponent(deliveryCode)}`);
  if (!r.ok) return;
  const data = await r.json();
  const dlv = data.delivery;
  const cnt = data.contact;

  document.getElementById("chk-title").textContent = `Confirm & Pay Delivery ${dlv.delivery_code}`;
  document.getElementById("chk-holder").value = cnt.full_name;
  document.getElementById("chk-standalone-link").href = `${API_BASE}/checkout/${dlv.delivery_code}`;
  const itemsStr = (data.lines || [])
    .map((l) => `${l.requested_qty}x <code>${l.sku}</code> (${fmtUsd(l.line_total_cents / 100)})`)
    .join(" · ");
  document.getElementById("chk-summary").innerHTML = `
    <div>Window: <strong style="color:#f1f5f9;">${dlv.scheduled_window}</strong></div>
    <div style="margin-top:0.25rem;">Items: ${itemsStr}</div>
    <div style="margin-top:0.35rem;font-size:1rem;color:#86efac;font-weight:800;">Total Authorization: ${fmtUsd(dlv.total_usd)} USD</div>
  `;
  const btn = document.getElementById("chk-submit-btn");
  btn.disabled = false;
  btn.textContent = `💳 Authorize ${fmtUsd(dlv.total_usd)} USD & Sync GHL + n8n`;
  document.getElementById("checkout-modal").classList.remove("hidden");
}
window.openCheckoutModal = openCheckoutModal;

function closeCheckoutModal() {
  document.getElementById("checkout-modal").classList.add("hidden");
  state.checkoutDeliveryCode = null;
}

async function submitCardPayment() {
  if (!state.checkoutDeliveryCode) return;
  const btn = document.getElementById("chk-submit-btn");
  btn.disabled = true;
  btn.textContent = "⏳ Settling Card & Syncing GoHighLevel v2 + n8n…";
  const holder = document.getElementById("chk-holder").value || "Juan Ignacio Morales";
  await fetch(`${API_BASE}/api/v1/checkout/${encodeURIComponent(state.checkoutDeliveryCode)}/pay`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ cardholder_name: holder, card_last4: "4242" }),
  });
  closeCheckoutModal();
  await refreshSnapshot();
}

async function dispatchTruck(deliveryCode) {
  await fetch(`${API_BASE}/api/v1/deliveries/${encodeURIComponent(deliveryCode)}/dispatch`, {
    method: "POST",
  });
  await refreshSnapshot();
}

async function triggerHitl(contactId, action) {
  let custom_message = "";
  if (action === "SEND_HUMAN_REPLY") {
    custom_message =
      prompt(
        "Direct estimator reply (locks human-takeover & silences AI):",
        "Hi Juan, Dispatch Manager here — I reviewed your account and locked priority crane unloading for your Reno delivery."
      ) || "";
    if (!custom_message) return;
  }
  await fetch(`${API_BASE}/api/v1/hitl/action`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ contact_id: contactId, action, custom_message }),
  });
  await refreshSnapshot();
}

async function resetAll() {
  const btn = document.getElementById("btn-reset");
  btn.disabled = true;
  btn.textContent = "⏳ Resetting ERP + GHL…";
  try {
    await fetch(`${API_BASE}/api/v1/cockpit/reset`, { method: "POST" });
    await refreshSnapshot();
    btn.textContent = "✓ Ready";
  } finally {
    setTimeout(() => {
      btn.disabled = false;
      btn.textContent = "↺ Reset Inventory + GHL";
    }, 1200);
  }
}

function appendVoiceTurn(who, text) {
  const el = document.getElementById("voice-log");
  if (!el || !text) return;
  const d = document.createElement("div");
  d.style.padding = "0.28rem 0.45rem";
  d.style.borderRadius = "6px";
  d.style.background = who === "YOU" ? "rgba(56,189,248,0.16)" : "rgba(34,197,94,0.14)";
  d.innerHTML = `<strong>${who === "YOU" ? "🗣️ Contractor:" : "🤖 Marcus:"}</strong> ${text}`;
  el.appendChild(d);
  el.scrollTop = el.scrollHeight;
}

async function toggleVoiceCall() {
  const btn = document.getElementById("voice-btn");
  const drawer = document.getElementById("voice-drawer");
  if (state.voiceWs) {
    stopAudio();
    const dur = Math.max(10, Math.round((Date.now() - state.voiceStartedAt) / 1000));
    try {
      state.voiceWs.send(JSON.stringify({ type: "end_call", duration_seconds: dur }));
      state.voiceWs.close();
    } catch (_) {}
    state.voiceWs = null;
    btn.classList.remove("active-call");
    btn.textContent = "🎙️ Start Live Browser Voice Call with Marcus (Zero Phone Exposed · CA § 632)";
    drawer.classList.add("hidden");
    setTimeout(refreshSnapshot, 350);
    return;
  }

  document.getElementById("voice-log").innerHTML = "";
  drawer.classList.remove("hidden");
  const qs = new URLSearchParams({
    buyer_name: document.getElementById("buyer-name").value || "Juan Ignacio Morales",
    company_name: document.getElementById("buyer-company").value || "Morales Commercial Build LLC",
    buyer_email: document.getElementById("buyer-email").value || "juan@reynoldscontracting-demo.com",
    buyer_phone: document.getElementById("buyer-phone").value || "+17755550190",
  });
  const ws = new WebSocket(`${WS_BASE}/api/v1/voice/ws?${qs}`);
  state.voiceWs = ws;
  state.voiceStartedAt = Date.now();
  btn.classList.add("active-call");
  btn.textContent = "⏹️ End Voice Call & Sync Transcript to GoHighLevel API v2";

  ws.onmessage = async (ev) => {
    const data = JSON.parse(ev.data);
    if (data.type === "ca_632_greeting") {
      document.getElementById("voice-ca-notice").textContent = "⚖️ " + data.spoken_text;
      document.getElementById("voice-status").textContent = "🔊 Marcus speaking (CA § 632 Statutory Notice)…";
      appendVoiceTurn("MARCUS", data.spoken_text);
      await speakText(data.audio_mp3_base64, data.spoken_text);
      document.getElementById("voice-status").textContent = "🟢 Live Voice Connected — type/speak an order below";
    } else if (data.type === "assistant_utterance") {
      appendVoiceTurn("YOU", data.user_transcript);
      if (data.spoken_text) appendVoiceTurn("MARCUS", data.spoken_text);
      refreshSnapshot();
      await speakText(data.audio_mp3_base64, data.spoken_text);
      document.getElementById("voice-status").textContent = "🟢 Ready for next spoken turn";
    } else if (data.type === "call_synced") {
      refreshSnapshot();
    }
  };
}

function sendVoiceUtterance() {
  const inp = document.getElementById("voice-input");
  const txt = inp.value.trim();
  if (!txt || !state.voiceWs) return;
  inp.value = "";
  document.getElementById("voice-status").textContent = "🧠 Checking live ERP stock & supply lines…";
  state.voiceWs.send(JSON.stringify({ type: "user_utterance", text: txt }));
}

async function refreshSnapshot() {
  const res = await fetch(`${API_BASE}/api/v1/cockpit/snapshot`);
  const snap = await res.json();
  state.snapshot = snap;
  renderAll(snap);
}

function renderAll(snap) {
  // Header status pills
  const ghlPill = document.getElementById("ghl-pill");
  if (snap.ghl.live_connected) {
    ghlPill.className = "pill live";
    ghlPill.textContent = `🟢 GHL API v2 LIVE (${snap.ghl.location_id_masked})`;
  } else {
    ghlPill.className = "pill preview";
    ghlPill.textContent = "🟡 GHL API v2: Sandbox Dual-Write";
  }

  // Badges
  const emailBadge = document.getElementById("email-badge");
  const unpaidEmails = (snap.deliveries || []).filter((d) =>
    ["SOFT_RESERVED", "INBOUND_RESERVED"].includes(d.status)
  ).length;
  emailBadge.textContent = snap.emails.length;
  emailBadge.classList.toggle("hidden", snap.emails.length === 0);

  const hitlPending = (snap.hitl_requests || []).filter((h) => h.status === "PENDING").length;
  const hitlBadge = document.getElementById("hitl-badge");
  hitlBadge.textContent = hitlPending;
  hitlBadge.classList.toggle("hidden", hitlPending === 0);

  // 1. Render 4-State ERP Inventory Table
  const invBody = document.getElementById("inventory-tbody");
  invBody.innerHTML = (snap.inventory || [])
    .map((it) => {
      const resZero = it.reserved_qty === 0 ? "zero" : "";
      const availLow = it.available_qty <= 4 ? "low" : "";
      const inbAlloc = it.inbound_allocated_qty > 0 ? "allocated" : "";
      const inbLabel =
        it.inbound_allocated_qty > 0
          ? `#${it.inbound_ref}: +${it.inbound_total_qty} (${it.inbound_allocated_qty} reserved · ${it.inbound_free_qty} free) · ${it.inbound_arrival_display}`
          : `#${it.inbound_ref}: +${it.inbound_total_qty} arriving ${it.inbound_arrival_display}`;
      return `
      <tr>
        <td>
          <div class="sku-code">${it.sku}</div>
          <div style="font-weight:600;color:#e2e8f0;">${it.name}</div>
        </td>
        <td style="font-weight:700;">${fmtUsd(it.unit_price_usd)}</td>
        <td style="text-align:center;"><span class="num-box num-onhand">${it.on_hand_qty}</span></td>
        <td style="text-align:center;"><span class="num-box num-reserved ${resZero}">${it.reserved_qty}</span></td>
        <td style="text-align:center;"><span class="num-box num-avail ${availLow}">${it.available_qty}</span></td>
        <td><span class="supply-chip ${inbAlloc}">${inbLabel}</span></td>
      </tr>`;
    })
    .join("");

  // 2. Render Active Deliveries on Buyer View & Ops Dock
  const dlvs = snap.deliveries || [];
  const renderDlvCard = (d, showDispatchBtn) => {
    const cls = d.status === "PAID_CONFIRMED" || d.status === "DISPATCHED" ? "paid" : d.status === "INBOUND_RESERVED" ? "inbound" : "";
    const linesTxt = (d.lines || [])
      .map(
        (l) =>
          `<strong>${l.requested_qty}x ${l.sku}</strong> (${l.reserved_from_on_hand_qty} floor reserved${
            l.allocated_from_inbound_qty > 0 ? ` + ${l.allocated_from_inbound_qty} on #${l.inbound_ref}` : ""
          })`
      )
      .join(" · ");
    const isPaid = d.status === "PAID_CONFIRMED" || d.status === "DISPATCHED";
    return `
      <div class="dlv-card ${cls}">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:0.5rem;flex-wrap:wrap;">
          <div>
            <strong style="color:#7dd3fc;font-family:monospace;font-size:0.88rem;">${d.delivery_code}</strong>
            <span style="color:var(--text-muted);"> · ${d.scheduled_window}</span>
          </div>
          <div style="display:flex;gap:0.4rem;align-items:center;">
            ${d.n8n_last_execution_id ? `<span class="pill n8n" style="padding:0.12rem 0.45rem;font-size:0.68rem;">n8n exec#${d.n8n_last_execution_id}</span>` : ""}
            <span class="pill ${isPaid ? "live" : "preview"}" style="padding:0.12rem 0.5rem;font-size:0.7rem;">${d.status}</span>
          </div>
        </div>
        <div style="margin-top:0.35rem;color:#cbd5e1;">${linesTxt}</div>
        <div style="margin-top:0.45rem;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:0.5rem;">
          <strong style="color:#86efac;">Total: ${fmtUsd(d.total_usd)} USD</strong>
          <div style="display:flex;gap:0.4rem;">
            ${!isPaid ? `<button class="btn-xs approve" onclick="openCheckoutModal('${d.delivery_code}')">💳 Pay by Card (4242)</button>` : ""}
            <button class="btn-xs takeover" onclick="switchView('inbox')">📧 Open Email (${snap.emails.length})</button>
            ${showDispatchBtn && d.status !== "DISPATCHED" ? `<button class="btn-xs dispatch" onclick="dispatchTruck('${d.delivery_code}')">🚚 Dispatch Truck (Deduct On-Hand)</button>` : ""}
          </div>
        </div>
      </div>`;
  };

  document.getElementById("buyer-deliveries-list").innerHTML =
    dlvs.map((d) => renderDlvCard(d, false)).join("") ||
    `<div style="color:var(--text-muted);font-size:0.8rem;">No scheduled deliveries yet. Run Step 1 &amp; Step 2 on the right to see live reservations without deducting physical On-Hand stock.</div>`;

  document.getElementById("ops-deliveries-dock").innerHTML =
    dlvs.map((d) => renderDlvCard(d, true)).join("") ||
    `<div style="color:var(--text-muted);font-size:0.8rem;">No active deliveries queued at the loading dock yet.</div>`;

  // 3. Render Buyer Chat Box
  const emailVal = (document.getElementById("buyer-email").value || "").trim().toLowerCase();
  const activeContact = (snap.contacts || []).find((c) => c.email === emailVal);
  const chatBox = document.getElementById("chat-box");
  if (!activeContact) {
    chatBox.innerHTML = `
      <div class="msg AI_MARCUS">
        <div class="msg-role">🤖 Marcus AI · Supply-Chain &amp; Order Desk</div>
        Welcome to Apex Industrial Supply! Ask me for availability across multiple SKUs (e.g. 50 Cedar Fence Panels, 15 200A Breaker Panels, and 10 5-Ton Rooftop HVAC Units). I check live warehouse stock, soft-reserve deliveries without deducting physical inventory, inspect incoming factory supply lines (#SUP-8840) when stock is short, and email your corporate card confirmation link.
      </div>`;
  } else {
    const msgs = (snap.messages || []).filter((m) => m.contact_id === activeContact.id);
    chatBox.innerHTML = msgs
      .map((m) => {
        const roleName =
          m.sender_role === "BUYER"
            ? "👤 Contractor Buyer"
            : m.sender_role === "HUMAN_ADVISOR"
            ? "👔 Dispatch Manager (GHL Human)"
            : "🤖 Marcus AI Desk";
        return `
        <div class="msg ${m.sender_role}">
          <div class="msg-role">${roleName} · ${m.channel}</div>
          <div>${m.body}</div>
        </div>`;
      })
      .join("");
    chatBox.scrollTop = chatBox.scrollHeight;

    const stPill = document.getElementById("ai-state-pill");
    if (activeContact.hitl_state === "HUMAN_TAKEN_OVER") {
      stPill.className = "pill preview";
      stPill.textContent = "✋ Human Desk Active (AI Silenced)";
    } else if (activeContact.hitl_state === "PENDING_HITL") {
      stPill.className = "pill preview";
      stPill.textContent = "⚠️ Awaiting Manager HITL";
    } else {
      stPill.className = "pill live";
      stPill.textContent = "🤖 AI Autonomous";
    }
  }

  // 4. Render Customer Email Inbox
  document.getElementById("emails-container").innerHTML =
    (snap.emails || [])
      .map(
        (em) => `
      <div>
        <div style="font-size:0.75rem;color:var(--text-muted);margin-bottom:0.3rem;">
          <strong>Subject:</strong> ${em.subject} · <span style="color:#7dd3fc;">${em.delivery_mode}</span> · ${em.created_at.slice(11, 19)} UTC
        </div>
        ${em.html_body}
      </div>`
      )
      .join("") ||
    `<div class="log-item">Inbox is empty. Schedule a delivery in Tab 1 to receive an instant HTML confirmation &amp; corporate card payment link.</div>`;

  // 5. Render GoHighLevel Kanban
  const stages = [
    "INQUIRY_STOCK_CHECK",
    "SOFT_RESERVED_DELIVERY",
    "INBOUND_SUPPLY_HOLD",
    "CARD_PAID_DISPATCHED",
  ];
  stages.forEach((st) => {
    const list = (snap.contacts || []).filter((c) => c.pipeline_stage === st);
    document.getElementById(`cnt-${st}`).textContent = list.length;
    document.getElementById(`col-${st}`).innerHTML = list
      .map((c) => {
        const cls =
          c.hitl_state === "PENDING_HITL"
            ? "hitl-pending"
            : c.hitl_state === "HUMAN_TAKEN_OVER"
            ? "human-locked"
            : "";
        return `
        <div class="deal-card ${cls}">
          <div style="font-weight:700;">${c.company_name}</div>
          <div style="font-size:0.74rem;color:var(--text-muted);">${c.full_name} · ${c.email}</div>
          <div style="margin-top:0.25rem;">Order Value: <strong style="color:#86efac;">${fmtUsd(c.order_value_usd)}</strong></div>
          <div style="font-size:0.69rem;color:#7dd3fc;margin-top:0.2rem;">GHL ID: <code>${c.ghl_contact_id || "pending"}</code> (${c.ghl_last_latency_ms}ms)</div>
          <div style="margin-top:0.3rem;display:flex;flex-wrap:wrap;gap:0.22rem;">
            ${(c.tags || []).map((t) => `<span class="pill" style="padding:0.06rem 0.38rem;font-size:0.64rem;">${t}</span>`).join("")}
          </div>
          <div style="margin-top:0.48rem;display:flex;flex-wrap:wrap;gap:0.3rem;">
            ${c.hitl_state === "PENDING_HITL" ? `<button class="btn-xs approve" onclick="triggerHitl('${c.id}','APPROVE_OVERRIDE')">✅ Approve Override</button>` : ""}
            ${c.hitl_state !== "HUMAN_TAKEN_OVER" ? `<button class="btn-xs takeover" onclick="triggerHitl('${c.id}','TAKE_OVER')">✋ Take Over</button>` : ""}
            <button class="btn-xs takeover" onclick="triggerHitl('${c.id}','SEND_HUMAN_REPLY')">💬 Human Reply</button>
            ${c.hitl_state === "HUMAN_TAKEN_OVER" ? `<button class="btn-xs approve" onclick="triggerHitl('${c.id}','RELEASE_TO_AI')">🤖 Release to AI</button>` : ""}
          </div>
        </div>`;
      })
      .join("");
  });

  // 6. Render Sync Events Inspector (SQLite WAL + GHL v2 + n8n Queue)
  document.getElementById("sync-logs").innerHTML =
    (snap.sync_events || [])
      .map(
        (ev) => `
      <div class="log-item">
        [${ev.target_system}] <strong>${ev.operation}</strong> (${ev.mode}) · HTTP ${ev.http_status} (${ev.latency_ms}ms) → <code>${ev.external_id}</code>
      </div>`
      )
      .join("") || `<div class="log-item">No sync events yet.</div>`;

  // 7. Voice audit
  document.getElementById("voice-audit-list").innerHTML =
    (snap.voice_calls || [])
      .map(
        (vc) => `
      <div class="log-item">
        <strong>🎙️ [${vc.provider.toUpperCase()}]</strong> ${vc.duration_seconds}s · CA § 632 Disclosure: ✅ · Session: <code>${vc.external_call_id}</code>
        <div style="color:var(--text-muted);margin-top:0.2rem;">${vc.summary}</div>
      </div>`
      )
      .join("") || `<div class="log-item">No completed voice sessions yet.</div>`;
}

try {
  const es = new EventSource(`${API_BASE}/api/v1/events/stream`);
  es.onmessage = () => refreshSnapshot();
} catch (_) {}

refreshSnapshot();
