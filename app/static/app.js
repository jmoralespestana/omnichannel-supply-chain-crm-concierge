const IS_FILE_PROTO = window.location.protocol === "file:";
const API_BASE = IS_FILE_PROTO ? "http://localhost:8095" : "";
const WS_BASE = IS_FILE_PROTO
  ? "ws://localhost:8095"
  : `${window.location.protocol === "https:" ? "wss:" : "ws:"}//${window.location.host}`;

const SILENT_WAV_URI =
  "data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA";

const sofiaAudio = new Audio();
sofiaAudio.preload = "auto";

const state = {
  snapshot: null,
  activeView: "buyer",
  autoTts: true,
  handsFreeMode: true,
  audioUnlocked: false,
  voiceWs: null,
  voiceStartedAt: 0,
  mediaRecorder: null,
  micStream: null,
  vadInterval: null,
  audioCtx: null,
  audioChunks: [],
  checkoutDeliveryCode: null,
};

const STORY_STEPS = [
  "Hi Sofia, I need 50 Commercial Solar Panels and 22 Hybrid Power Inverters. What do you have available?",
  "Go ahead and reserve all 50 Solar Panels and all 22 Power Inverters, and submit the additional supply request pending Manager approval.",
  "Build an immediate order for 50 Commercial Solar Panels and 15 Lithium Battery Modules to deliver Thursday, Dec 3 at 09:30 AM.",
  "Reserve 10 Hybrid Power Inverters for consolidated delivery on Friday, Dec 5 at 01:00 PM once your restock arrives.",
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

function unlockBrowserAudio() {
  if (state.audioUnlocked) return;
  try {
    sofiaAudio.src = SILENT_WAV_URI;
    const p = sofiaAudio.play();
    if (p && typeof p.then === "function") {
      p.then(() => {
        sofiaAudio.pause();
        sofiaAudio.currentTime = 0;
        state.audioUnlocked = true;
      }).catch(() => {});
    } else {
      state.audioUnlocked = true;
    }
  } catch (_) {}
}

function stopSofiaAudio() {
  try {
    sofiaAudio.onended = null;
    sofiaAudio.onerror = null;
    sofiaAudio.pause();
    sofiaAudio.currentTime = 0;
  } catch (_) {}
  if ("speechSynthesis" in window) {
    window.speechSynthesis.cancel();
  }
}

async function playSofiaMp3(mp3Base64, fallbackText = "", onEnded = null) {
  stopSofiaAudio();
  let b64 = mp3Base64 || "";
  if (!b64 && fallbackText) {
    try {
      const r = await fetch(`${API_BASE}/api/v1/voice/tts`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: fallbackText }),
      });
      const d = await r.json();
      b64 = d.audio_mp3_base64 || "";
    } catch (_) {}
  }

  if (b64) {
    sofiaAudio.src = "data:audio/mp3;base64," + b64;
    sofiaAudio.onended = () => {
      sofiaAudio.onended = null;
      if (typeof onEnded === "function") onEnded();
    };
    sofiaAudio.onerror = () => {
      sofiaAudio.onerror = null;
      if (typeof onEnded === "function") onEnded();
    };
    try {
      await sofiaAudio.play();
      state.audioUnlocked = true;
      return;
    } catch (err) {
      console.warn("Audio play blocked or failed:", err);
    }
  }

  if ("speechSynthesis" in window && fallbackText) {
    const u = new SpeechSynthesisUtterance(fallbackText);
    u.lang = "en-US";
    u.onend = () => {
      if (typeof onEnded === "function") onEnded();
    };
    window.speechSynthesis.speak(u);
    if ((window.speechSynthesis.getVoices() || []).length === 0 && typeof onEnded === "function") {
      setTimeout(onEnded, 300);
    }
  } else if (typeof onEnded === "function") {
    setTimeout(onEnded, 200);
  }
}

function toggleAutoTts() {
  unlockBrowserAudio();
  state.autoTts = !state.autoTts;
  if (!state.autoTts) stopSofiaAudio();
  const btn = document.getElementById("btn-tts-toggle");
  btn.textContent = state.autoTts ? "🔊 Chat Voice: ON" : "🔇 Chat Voice: OFF";
  btn.className = state.autoTts ? "btn-xs approve" : "btn-xs";
}

function toggleHandsFree() {
  state.handsFreeMode = !state.handsFreeMode;
  const btn = document.getElementById("btn-handsfree");
  if (btn) {
    btn.textContent = state.handsFreeMode ? "🔁 Hands-Free: ON" : "🔁 Hands-Free: OFF";
    btn.className = state.handsFreeMode ? "btn-xs approve" : "btn-xs";
  }
  if (!state.handsFreeMode && state.mediaRecorder && state.mediaRecorder.state === "recording") {
    stopMicCaptureOnly(true);
  } else if (state.handsFreeMode && state.voiceWs && sofiaAudio.paused) {
    startSmartVoiceCapture();
  }
}

async function speakMessageById(msgId) {
  unlockBrowserAudio();
  if (!state.snapshot) return;
  const msg = (state.snapshot.messages || []).find((m) => m.id === msgId);
  if (msg && msg.body) {
    await playSofiaMp3("", msg.body);
  }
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
  unlockBrowserAudio();
  if (STORY_STEPS[idx]) {
    await sendOrderMessage(STORY_STEPS[idx]);
  }
}

async function submitChat(e) {
  e.preventDefault();
  unlockBrowserAudio();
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
  if (state.autoTts && !data.bot_silenced && (data.audio_mp3_base64 || data.reply)) {
    await playSofiaMp3(data.audio_mp3_base64, data.reply || "");
  }
}

function stopMicCaptureOnly(discard = false) {
  if (state.vadInterval) {
    clearInterval(state.vadInterval);
    state.vadInterval = null;
  }
  const bar = document.getElementById("mic-level-bar");
  if (bar) bar.style.width = "0%";
  if (state.mediaRecorder && state.mediaRecorder.state === "recording") {
    state.mediaRecorder._discardOnStop = discard;
    state.mediaRecorder.stop();
  } else if (state.micStream) {
    state.micStream.getTracks().forEach((t) => t.stop());
    state.micStream = null;
  }
}

function appendVoiceTurn(who, text) {
  const el = document.getElementById("voice-log");
  if (!el || !text) return;
  const d = document.createElement("div");
  d.style.padding = "0.28rem 0.45rem";
  d.style.borderRadius = "6px";
  d.style.background = who === "YOU" ? "rgba(59,130,246,0.16)" : "rgba(34,197,94,0.14)";
  d.innerHTML = `<strong>${who === "YOU" ? "🗣️ You:" : "🤖 Sofia:"}</strong> ${text}`;
  el.appendChild(d);
  el.scrollTop = el.scrollHeight;
}

async function toggleVoiceCall() {
  unlockBrowserAudio();
  const btn = document.getElementById("voice-btn");
  const drawer = document.getElementById("voice-drawer");
  if (state.voiceWs) {
    stopSofiaAudio();
    stopMicCaptureOnly(true);
    const dur = Math.max(8, Math.round((Date.now() - state.voiceStartedAt) / 1000));
    try {
      state.voiceWs.send(JSON.stringify({ type: "end_call", duration_seconds: dur }));
      state.voiceWs.close();
    } catch (_) {}
    state.voiceWs = null;
    btn.classList.remove("active-call");
    btn.textContent = "🎙️ Speak Live with Sofia Now (Bidirectional Mic · Zero Phone Exposed · CA § 632)";
    drawer.classList.add("hidden");
    setTimeout(refreshSnapshot, 350);
    return;
  }

  document.getElementById("voice-log").innerHTML = "";
  document.getElementById("voice-status").textContent = "⏳ Connecting secure voice line with Sofia…";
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
  btn.textContent = "⏹️ Hang Up & Sync Call Transcript/Summary to GoHighLevel v2";

  ws.onmessage = async (ev) => {
    const data = JSON.parse(ev.data);
    if (data.type === "ca_632_greeting") {
      document.getElementById("voice-ca-notice").textContent = "⚖️ " + data.spoken_text;
      document.getElementById("voice-status").textContent = "🔊 Sofia speaking (CA § 632 Disclosure)…";
      appendVoiceTurn("SOFIA", data.spoken_text);
      await playSofiaMp3(data.audio_mp3_base64, data.spoken_text, () => {
        if (!state.voiceWs) return;
        if (state.handsFreeMode) {
          startSmartVoiceCapture();
        } else {
          document.getElementById("voice-status").textContent = "🟢 Your turn: click '🎤 Speak' or type below";
        }
      });
    } else if (data.type === "assistant_utterance") {
      if (data.user_transcript) {
        appendVoiceTurn("YOU", data.user_transcript);
      }
      if (data.bot_silenced) {
        document.getElementById("voice-status").textContent = "✋ Human dispatcher took over the call (AI silenced)";
        refreshSnapshot();
        return;
      }
      const toolsUsed = (data.tool_calls || []).map((t) => t.name).join(", ");
      document.getElementById("voice-status").textContent = toolsUsed
        ? `🔊 Sofia speaking (Tools invoked: ${toolsUsed})…`
        : "🔊 Sofia speaking…";
      if (data.spoken_text) {
        appendVoiceTurn("SOFIA", data.spoken_text);
      }
      refreshSnapshot();
      await playSofiaMp3(data.audio_mp3_base64, data.spoken_text || "", () => {
        if (!state.voiceWs) return;
        if (state.handsFreeMode) {
          startSmartVoiceCapture();
        } else {
          document.getElementById("voice-status").textContent = "🟢 Your turn: click '🎤 Speak' or type below";
        }
      });
    } else if (data.type === "call_synced") {
      refreshSnapshot();
    }
  };
}

function sendVoiceUtterance() {
  unlockBrowserAudio();
  const inp = document.getElementById("voice-input");
  const txt = inp.value.trim();
  if (!txt || !state.voiceWs) return;
  stopSofiaAudio();
  stopMicCaptureOnly(true);
  inp.value = "";
  document.getElementById("voice-status").textContent = "🧠 Sofia checking live ERP stock & supply lines…";
  state.voiceWs.send(JSON.stringify({ type: "user_utterance", text: txt }));
}

async function toggleAudioRecording() {
  unlockBrowserAudio();
  if (!state.voiceWs) {
    alert("Start the live call with Sofia using the green button above first.");
    return;
  }
  if (state.mediaRecorder && state.mediaRecorder.state === "recording") {
    stopMicCaptureOnly(false);
    return;
  }
  stopSofiaAudio();
  await startSmartVoiceCapture();
}

async function startSmartVoiceCapture() {
  const recBtn = document.getElementById("btn-record-audio");
  if (!state.voiceWs) return;
  if (state.mediaRecorder && state.mediaRecorder.state === "recording") return;

  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    if (!state.voiceWs) {
      stream.getTracks().forEach((t) => t.stop());
      return;
    }
    state.micStream = stream;
    state.audioChunks = [];
    const mimeType = MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
      ? "audio/webm;codecs=opus"
      : "audio/webm";
    const mr = new MediaRecorder(stream, { mimeType });
    mr._discardOnStop = false;
    state.mediaRecorder = mr;

    mr.ondataavailable = (e) => {
      if (e.data && e.data.size > 0) state.audioChunks.push(e.data);
    };

    mr.onstop = async () => {
      if (state.vadInterval) {
        clearInterval(state.vadInterval);
        state.vadInterval = null;
      }
      const bar = document.getElementById("mic-level-bar");
      if (bar) bar.style.width = "0%";
      stream.getTracks().forEach((t) => t.stop());
      state.micStream = null;
      if (recBtn) recBtn.textContent = "🎤 Speak";

      if (mr._discardOnStop || !state.voiceWs || state.audioChunks.length === 0) {
        return;
      }
      const blob = new Blob(state.audioChunks, { type: "audio/webm" });
      if (blob.size < 800) return;

      const buf = await blob.arrayBuffer();
      let binary = "";
      const bytes = new Uint8Array(buf);
      for (let i = 0; i < bytes.byteLength; i++) binary += String.fromCharCode(bytes[i]);
      const b64 = btoa(binary);
      document.getElementById("voice-status").textContent = "🧠 Listening & executing ERP / Supply-Line tools…";
      state.voiceWs.send(
        JSON.stringify({
          type: "user_audio",
          audio_base64: b64,
          mime_type: "audio/webm",
        })
      );
    };

    // Real-time microphone level meter & silence auto-send (Hands-Free VAD)
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (AudioCtx) {
      if (!state.audioCtx) state.audioCtx = new AudioCtx();
      if (state.audioCtx.state === "suspended") await state.audioCtx.resume();
      const source = state.audioCtx.createMediaStreamSource(stream);
      const analyser = state.audioCtx.createAnalyser();
      analyser.fftSize = 512;
      source.connect(analyser);
      const pcm = new Float32Array(analyser.fftSize);
      let heardSpeech = false;
      let speechMs = 0;
      let silenceAfterSpeechMs = 0;
      let totalElapsedMs = 0;
      const bar = document.getElementById("mic-level-bar");

      state.vadInterval = setInterval(() => {
        if (!state.mediaRecorder || state.mediaRecorder.state !== "recording") return;
        analyser.getFloatTimeDomainData(pcm);
        let sumSq = 0;
        for (let i = 0; i < pcm.length; i++) sumSq += pcm[i] * pcm[i];
        const rms = Math.sqrt(sumSq / pcm.length);
        const pct = Math.min(100, Math.round(rms * 550));
        if (bar) bar.style.width = pct + "%";

        totalElapsedMs += 80;
        if (rms > 0.018) {
          speechMs += 80;
          if (speechMs >= 240) heardSpeech = true;
          silenceAfterSpeechMs = 0;
        } else if (heardSpeech) {
          silenceAfterSpeechMs += 80;
          if (silenceAfterSpeechMs >= 1350) {
            stopMicCaptureOnly(false);
          }
        }
        if (totalElapsedMs >= 16000 && heardSpeech) {
          stopMicCaptureOnly(false);
        }
      }, 80);
    }

    mr.start();
    if (recBtn) recBtn.textContent = "⏹️ Send What I Said";
    document.getElementById("voice-status").textContent =
      "🎤 Listening to you… speak naturally (auto-sends when you pause, or click Send)";
  } catch (err) {
    document.getElementById("voice-status").textContent =
      "⚠️ Microphone permission blocked — allow mic access in browser bar or type below.";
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

async function approvePurchaseOrder(poCode) {
  await fetch(`${API_BASE}/api/v1/purchase-orders/${encodeURIComponent(poCode)}/approve`, {
    method: "POST",
  });
  await refreshSnapshot();
}
window.approvePurchaseOrder = approvePurchaseOrder;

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

async function refreshSnapshot() {
  const res = await fetch(`${API_BASE}/api/v1/cockpit/snapshot`);
  const snap = await res.json();
  state.snapshot = snap;
  renderAll(snap);
}

function renderAll(snap) {
  const ghlPill = document.getElementById("ghl-pill");
  if (snap.ghl.live_connected) {
    ghlPill.className = "pill live";
    ghlPill.textContent = `🟢 GHL API v2 LIVE (${snap.ghl.location_id_masked})`;
  } else {
    ghlPill.className = "pill preview";
    ghlPill.textContent = "🟡 GHL API v2: Sandbox Dual-Write";
  }

  const emailBadge = document.getElementById("email-badge");
  emailBadge.textContent = snap.emails.length;
  emailBadge.classList.toggle("hidden", snap.emails.length === 0);

  const hitlPending = (snap.hitl_requests || []).filter((h) => h.status === "PENDING").length;
  const hitlBadge = document.getElementById("hitl-badge");
  hitlBadge.textContent = hitlPending;
  hitlBadge.classList.toggle("hidden", hitlPending === 0);

  // 1. Render 4-State Internal ERP Inventory Table (shows internal #SUP & #PO badges)
  const posBySku = {};
  (snap.purchase_orders || []).forEach((p) => {
    if (!posBySku[p.sku]) posBySku[p.sku] = [];
    posBySku[p.sku].push(p);
  });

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
      const skuPos = (posBySku[it.sku] || [])
        .map((p) => {
          const badgeIcon = p.status === "PENDING_MANAGER_APPROVAL" ? "⏳" : "✅";
          return `<div style="margin-top:0.22rem;"><span class="supply-chip allocated">${badgeIcon} #${p.po_code}: +${p.deficit_qty} (${p.status})</span></div>`;
        })
        .join("");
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
        <td><span class="supply-chip ${inbAlloc}">${inbLabel}</span>${skuPos}</td>
      </tr>`;
    })
    .join("");

  // 1b. Render Manager Additional Supply Purchase Orders Queue in Ops Cockpit
  const poQueueEl = document.getElementById("ops-po-queue");
  if (poQueueEl) {
    const allPos = snap.purchase_orders || [];
    poQueueEl.innerHTML =
      allPos
        .map((p) => {
          const isPending = p.status === "PENDING_MANAGER_APPROVAL";
          return `
          <div class="dlv-card ${isPending ? "inbound" : "paid"}" style="margin-bottom:0.5rem;">
            <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:0.5rem;">
              <div>
                <strong style="color:#fde68a;font-family:monospace;">${p.po_code}</strong>
                <span> · Linked Delivery: <code>${p.delivery_code}</code> · <strong>+${p.deficit_qty}x ${p.product_name} (${p.sku})</strong></span>
                <div style="font-size:0.74rem;color:var(--text-muted);margin-top:0.15rem;">
                  Vendor: ${p.supplier_name} · Est. Complete Arrival: ${p.estimated_arrival_display}
                </div>
              </div>
              <div style="display:flex;align-items:center;gap:0.45rem;">
                <span class="pill ${isPending ? "preview" : "live"}">${p.status}</span>
                ${
                  isPending
                    ? `<button class="btn-xs approve" onclick="approvePurchaseOrder('${p.po_code}')">✅ Approve Additional Supply Order &amp; Send Card Link</button>`
                    : ""
                }
              </div>
            </div>
          </div>`;
        })
        .join("") ||
      `<div style="color:var(--text-muted);font-size:0.8rem;">No additional supply purchase orders requested yet. When an order exceeds both floor stock and scheduled restock, a pending <code>#PO-5001</code> appears here for Manager approval.</div>`;
  }

  // 2. Render Active Deliveries (Buyer view hides internal #SUP/#PO; Ops view shows full breakdown)
  const dlvs = snap.deliveries || [];
  const pendingPoByDlv = {};
  (snap.purchase_orders || []).forEach((p) => {
    if (p.status === "PENDING_MANAGER_APPROVAL") pendingPoByDlv[p.delivery_code] = p.po_code;
  });

  const renderDlvCard = (d, showDispatchBtn) => {
    const isPaid = d.status === "PAID_CONFIRMED" || d.status === "DISPATCHED";
    const isAwaitingPo = d.status === "PENDING_SUPPLY_APPROVAL";
    const cls = isPaid ? "paid" : d.status === "INBOUND_RESERVED" || isAwaitingPo ? "inbound" : "";
    const linesTxt = (d.lines || [])
      .map((l) => {
        if (!showDispatchBtn) {
          // Customer-safe view: never expose internal #SUP or #PO codes
          const statusNote =
            (l.allocated_from_po_qty || 0) > 0 && isAwaitingPo
              ? "reserved + additional units pending Manager approval"
              : "reserved";
          return `<strong>${l.requested_qty}x ${l.product_name}</strong> (${statusNote})`;
        }
        const supPart = l.allocated_from_inbound_qty > 0 ? ` + ${l.allocated_from_inbound_qty} on #${l.inbound_ref}` : "";
        const poPart = (l.allocated_from_po_qty || 0) > 0 ? ` + ${l.allocated_from_po_qty} on #${l.po_code}` : "";
        return `<strong>${l.requested_qty}x ${l.sku}</strong> (${l.reserved_from_on_hand_qty} floor${supPart}${poPart})`;
      })
      .join(" · ");
    const linkedPendingPo = pendingPoByDlv[d.delivery_code];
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
          <div style="display:flex;gap:0.4rem;flex-wrap:wrap;">
            ${
              isAwaitingPo
                ? showDispatchBtn && linkedPendingPo
                  ? `<button class="btn-xs approve" onclick="approvePurchaseOrder('${linkedPendingPo}')">✅ Approve ${linkedPendingPo} &amp; Send Card Link</button>`
                  : `<span class="pill preview" style="font-size:0.68rem;">🔒 Card Link Unlocks on Manager Approval</span>`
                : !isPaid
                ? `<button class="btn-xs approve" onclick="openCheckoutModal('${d.delivery_code}')">💳 Pay by Card (4242)</button>`
                : ""
            }
            <button class="btn-xs takeover" onclick="switchView('inbox')">📧 Open Email (${snap.emails.length})</button>
            ${showDispatchBtn && d.status !== "DISPATCHED" && !isAwaitingPo ? `<button class="btn-xs dispatch" onclick="dispatchTruck('${d.delivery_code}')">🚚 Dispatch Truck (Deduct On-Hand)</button>` : ""}
          </div>
        </div>
      </div>`;
  };

  document.getElementById("buyer-deliveries-list").innerHTML =
    dlvs.map((d) => renderDlvCard(d, false)).join("") ||
    `<div style="color:var(--text-muted);font-size:0.8rem;">No scheduled deliveries yet. Speak to Sofia via microphone or run Steps 1 &amp; 2 on the right!</div>`;

  document.getElementById("ops-deliveries-dock").innerHTML =
    dlvs.map((d) => renderDlvCard(d, true)).join("") ||
    `<div style="color:var(--text-muted);font-size:0.8rem;">No active deliveries queued at the loading dock yet.</div>`;

  // 3. Render Buyer Chat Box with Sofia Journey-F Listen Buttons
  const emailVal = (document.getElementById("buyer-email").value || "").trim().toLowerCase();
  const activeContact = (snap.contacts || []).find((c) => c.email === emailVal);
  const chatBox = document.getElementById("chat-box");
  if (!activeContact) {
    const welcome =
      "Hi! I'm Sofia, your supply-chain and order specialist at Apex Industrial Supply. Click the green button above to talk to me live with your microphone — try asking for 50 Solar Panels and 22 Power Inverters! I check availability dynamically without exposing confidential purchasing data, soft-reserve deliveries, submit additional supply requests for Manager approval when needed, and email your card confirmation link.";
    const safeW = welcome.replace(/'/g, "\\'");
    chatBox.innerHTML = `
      <div class="msg AI_MARCUS">
        <div class="msg-role" style="display:flex;justify-content:space-between;align-items:center;">
          <span>🤖 Sofia AI · Supply-Chain &amp; Voice Desk</span>
          <button class="btn-xs" style="padding:0.08rem 0.45rem;font-size:0.68rem;" onclick="unlockBrowserAudio();playSofiaMp3('','${safeW}')">🔊 Listen</button>
        </div>
        ${welcome}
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
            : "🤖 Sofia AI Desk";
        return `
        <div class="msg ${m.sender_role}">
          <div class="msg-role" style="display:flex;justify-content:space-between;align-items:center;gap:0.4rem;">
            <span>${roleName} · ${m.channel}</span>
            ${m.sender_role !== "BUYER" ? `<button class="btn-xs" style="padding:0.08rem 0.45rem;font-size:0.68rem;" onclick="speakMessageById('${m.id}')">🔊 Listen</button>` : ""}
          </div>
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

  // 4. Customer Email Inbox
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
    `<div class="log-item">Inbox is empty. Schedule a delivery by voice or chat in Tab 1 to receive an instant HTML confirmation &amp; corporate card payment link.</div>`;

  // 5. GoHighLevel Kanban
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

  // 6. Sync Events Inspector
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
