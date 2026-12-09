"use strict";
/* CloneMe Live frontend. No build step. Recordings made here stay on
   this device; the API only stores clone profiles, talk line text, and
   a small voice sample the user chooses to save. */

const $ = (id) => document.getElementById(id);
const state = {
  token: localStorage.getItem("cml_token") || "",
  user: null,
  clones: [],
  draft: null, // clone being created
  authMode: "login",
  mirrorStream: null,
  recorder: null,
  recordedChunks: [],
};

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (state.token) headers["Authorization"] = "Bearer " + state.token;
  let body = options.body;
  if (body && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const res = await fetch(path, { method: options.method || "GET", headers, body });
  if (!res.ok) {
    let msg = "Request failed (" + res.status + ")";
    try { msg = (await res.json()).detail || msg; } catch (e) { /* keep default */ }
    throw new Error(msg);
  }
  const type = res.headers.get("content-type") || "";
  return type.includes("application/json") ? res.json() : res.text();
}

function show(view) {
  ["auth", "home", "create", "mirror", "talk", "clones"].forEach((v) => {
    $("view-" + v).classList.toggle("hidden", v !== view);
  });
  window.scrollTo(0, 0);
  if (view === "clones") loadClones().then(renderCloneList);
  if (view === "mirror" || view === "talk") loadClones().then(fillCloneSelects);
  if (view === "talk") loadClones().then(() => renderTalkHistory());
}

document.querySelectorAll("[data-go]").forEach((btn) => {
  btn.addEventListener("click", () => show(btn.dataset.go));
});

/* ---------- auth ---------- */
function setAuthMode(mode) {
  state.authMode = mode;
  $("tab-login").classList.toggle("active", mode === "login");
  $("tab-register").classList.toggle("active", mode === "register");
  $("auth-name-row").classList.toggle("hidden", mode === "login");
  $("auth-submit").textContent = mode === "login" ? "Sign in" : "Create account";
}
$("tab-login").addEventListener("click", () => setAuthMode("login"));
$("tab-register").addEventListener("click", () => setAuthMode("register"));

$("auth-submit").addEventListener("click", async () => {
  $("auth-error").textContent = "";
  try {
    const body = { email: $("auth-email").value, password: $("auth-password").value, display_name: $("auth-name").value };
    const out = await api(state.authMode === "login" ? "/api/auth/login" : "/api/auth/register", { method: "POST", body });
    state.token = out.token; state.user = out.user;
    localStorage.setItem("cml_token", state.token);
    onSignedIn();
  } catch (e) { $("auth-error").textContent = e.message; }
});

$("logout-btn").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch (e) { /* already out */ }
  state.token = ""; state.user = null; state.clones = [];
  localStorage.removeItem("cml_token");
  $("account-bar").classList.add("hidden");
  $("bottom-nav").classList.add("hidden");
  show("auth");
});

function onSignedIn() {
  $("account-email").textContent = state.user.email;
  $("account-bar").classList.remove("hidden");
  $("bottom-nav").classList.remove("hidden");
  show("home");
}

/* ---------- clones ---------- */
async function loadClones() {
  const out = await api("/api/clones");
  state.clones = out.clones;
  return state.clones;
}
const activeClone = () => state.clones.find((c) => c.status === "active") || null;
function cloneById(id) { return state.clones.find((c) => c.id === Number(id)) || null; }

function renderCloneList() {
  const list = $("clone-list");
  list.innerHTML = "";
  if (!state.clones.length) {
    list.innerHTML = "<li>No clones yet. Create your first one.</li>";
    return;
  }
  state.clones.forEach((c) => {
    const li = document.createElement("li");
    li.innerHTML = "<span><strong></strong> <span class='badge'></span><br><small></small></span>";
    li.querySelector("strong").textContent = c.name;
    const badge = li.querySelector(".badge");
    badge.textContent = c.status;
    if (c.status === "active") badge.classList.add("active");
    li.querySelector("small").textContent = c.look + " · pitch " + c.pitch + " · speed " + c.speed + (c.has_voice_sample ? " · voice sample saved" : "");
    const del = document.createElement("button");
    del.className = "btn small"; del.textContent = "Delete";
    del.addEventListener("click", async () => {
      if (!confirm("Delete this clone and its saved files?")) return;
      await api("/api/clones/" + c.id, { method: "DELETE" });
      loadClones().then(renderCloneList);
    });
    li.appendChild(del);
    list.appendChild(li);
  });
}

function fillCloneSelects() {
  ["mirror-clone-select", "talk-clone-select"].forEach((id) => {
    const sel = $(id);
    sel.innerHTML = "";
    state.clones.forEach((c) => {
      const opt = document.createElement("option");
      opt.value = c.id; opt.textContent = c.name + (c.status === "active" ? "" : " (not active)");
      sel.appendChild(opt);
    });
    const act = activeClone();
    if (act) sel.value = act.id;
  });
}

/* ---------- create flow ---------- */
function createStep(n) {
  [1, 2, 3, 4].forEach((i) => $("create-step-" + i).classList.toggle("hidden", i !== n));
  const labels = { 1: "Step 1 of 4: Name and look", 2: "Step 2 of 4: Consent phrase", 3: "Step 3 of 4: Voice sample and settings", 4: "Step 4 of 4: Review and save" };
  $("create-step-label").textContent = labels[n];
}

$("create-next-1").addEventListener("click", async () => {
  $("create-error-1").textContent = "";
  const name = $("clone-name").value.trim();
  if (!name) { $("create-error-1").textContent = "Give your clone a name."; return; }
  try {
    state.draft = await api("/api/clones", { method: "POST", body: { name, look: $("clone-look").value } });
    $("consent-phrase").textContent = state.draft.consent_phrase;
    createStep(2);
  } catch (e) { $("create-error-1").textContent = e.message; }
});

let consentStream = null;
$("consent-cam-btn").addEventListener("click", async () => {
  try {
    consentStream = await navigator.mediaDevices.getUserMedia({ video: true, audio: true });
    $("consent-video").srcObject = consentStream;
    $("consent-rec-btn").disabled = false;
  } catch (e) { $("create-error-2").textContent = "Camera permission is needed for the consent recording."; }
});
$("consent-rec-btn").addEventListener("click", () => {
  if (!consentStream) return;
  const rec = new MediaRecorder(consentStream);
  const chunks = [];
  rec.ondataavailable = (ev) => chunks.push(ev.data);
  rec.onstop = () => {
    // Kept on this device only; offer a download so the user keeps it.
    const url = URL.createObjectURL(new Blob(chunks, { type: rec.mimeType }));
    const a = document.createElement("a");
    a.href = url; a.download = "clonemelive-consent.webm"; a.textContent = "Download your consent recording";
    a.className = "btn small";
    $("create-step-2").appendChild(a);
    $("consent-rec-btn").textContent = "Record again";
  };
  rec.start();
  $("consent-rec-btn").textContent = "Recording... tap to stop";
  $("consent-rec-btn").onclick = () => rec.stop();
});

$("create-next-2").addEventListener("click", async () => {
  $("create-error-2").textContent = "";
  try {
    state.draft = await api("/api/clones/" + state.draft.id + "/consent", {
      method: "POST", body: { phrase: $("consent-typed").value },
    });
    if (consentStream) { consentStream.getTracks().forEach((t) => t.stop()); consentStream = null; }
    createStep(3);
  } catch (e) { $("create-error-2").textContent = e.message; }
});

$("create-next-3").addEventListener("click", async () => {
  $("create-error-3").textContent = "";
  try {
    const file = $("voice-file").files[0];
    if (file) {
      const form = new FormData();
      form.append("file", file);
      state.draft = await api("/api/clones/" + state.draft.id + "/voice-sample", { method: "POST", body: form });
    }
    state.draft = await api("/api/clones/" + state.draft.id, {
      method: "PATCH",
      body: { pitch: Number($("clone-pitch").value), speed: Number($("clone-speed").value) },
    });
    const dl = $("review-list");
    dl.innerHTML = "";
    [["Name", state.draft.name], ["Look", state.draft.look], ["Status", state.draft.status],
     ["Pitch", state.draft.pitch], ["Speed", state.draft.speed],
     ["Voice sample", state.draft.has_voice_sample ? "Saved to your account" : "Not saved"]].forEach(([k, v]) => {
      const div = document.createElement("div");
      div.innerHTML = "<dt></dt><dd></dd>";
      div.querySelector("dt").textContent = k;
      div.querySelector("dd").textContent = v;
      dl.appendChild(div);
    });
    createStep(4);
  } catch (e) { $("create-error-3").textContent = e.message; }
});

$("create-finish").addEventListener("click", async () => {
  await loadClones();
  state.draft = null;
  $("clone-name").value = ""; $("consent-typed").value = "";
  createStep(1);
  show("clones");
});

/* ---------- mirror ---------- */
let pose = null, poseRunning = false;
function setupPose(videoEl, canvas) {
  if (typeof Pose === "undefined") return; // tracking library did not load: styled mirror fallback
  try {
    pose = new Pose({ locateFile: (f) => "https://cdn.jsdelivr.net/npm/@mediapipe/pose/" + f });
    pose.setOptions({ modelComplexity: 0, smoothLandmarks: true });
    pose.onResults((results) => {
      const ctx = canvas.getContext("2d");
      canvas.width = videoEl.videoWidth || canvas.clientWidth;
      canvas.height = videoEl.videoHeight || canvas.clientHeight;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      if (!results.poseLandmarks) return;
      ctx.save();
      ctx.translate(canvas.width, 0); ctx.scale(-1, 1); // match the mirrored clone side
      ctx.fillStyle = "#ffd98a";
      results.poseLandmarks.forEach((p) => {
        ctx.beginPath(); ctx.arc(p.x * canvas.width, p.y * canvas.height, 4, 0, Math.PI * 2); ctx.fill();
      });
      ctx.restore();
    });
    poseRunning = true;
    const pump = async () => {
      if (!poseRunning || !state.mirrorStream) return;
      if (videoEl.readyState >= 2) { try { await pose.send({ image: videoEl }); } catch (e) { /* next frame */ } }
      requestAnimationFrame(pump);
    };
    pump();
  } catch (e) { pose = null; }
}

$("mirror-start").addEventListener("click", async () => {
  try {
    state.mirrorStream = await navigator.mediaDevices.getUserMedia({ video: true, audio: true });
    $("mirror-you").srcObject = state.mirrorStream;
    $("mirror-clone").srcObject = state.mirrorStream;
    $("mirror-record").disabled = false;
    $("mirror-status").textContent = "Mirroring live. Your clone side flips and styles your feed; pose dots appear when tracking loads.";
    setupPose($("mirror-you"), $("mirror-overlay"));
  } catch (e) {
    $("mirror-status").textContent = "Camera permission is needed for Mirror Mode.";
  }
});

$("mirror-record").addEventListener("click", () => {
  if (state.recorder && state.recorder.state === "recording") { state.recorder.stop(); return; }
  if (!state.mirrorStream) return;
  state.recordedChunks = [];
  state.recorder = new MediaRecorder(state.mirrorStream);
  state.recorder.ondataavailable = (ev) => state.recordedChunks.push(ev.data);
  state.recorder.onstop = () => {
    const blob = new Blob(state.recordedChunks, { type: state.recorder.mimeType || "video/webm" });
    const url = URL.createObjectURL(blob);
    $("mirror-recording").src = url;
    $("mirror-download").href = url;
    $("mirror-playback").classList.remove("hidden");
    $("mirror-record").textContent = "Record session";
  };
  state.recorder.start();
  $("mirror-record").textContent = "Stop recording";
});

/* ---------- talk ---------- */
function speak(text, clone) {
  return new Promise((resolve) => {
    if (!("speechSynthesis" in window)) { resolve(); return; }
    speechSynthesis.cancel();
    const utter = new SpeechSynthesisUtterance(text);
    if (clone) { utter.pitch = clone.pitch; utter.rate = clone.speed; }
    $("talk-stage").classList.add("speaking");
    $("talk-caption").textContent = text;
    utter.onend = utter.onerror = () => { $("talk-stage").classList.remove("speaking"); resolve(); };
    speechSynthesis.speak(utter);
  });
}

async function renderTalkHistory() {
  const sel = $("talk-clone-select");
  const list = $("talk-history");
  list.innerHTML = "";
  if (!sel.value) { list.innerHTML = "<li>No clone selected yet.</li>"; return; }
  try {
    const out = await api("/api/clones/" + sel.value + "/talks");
    out.talks.forEach((t) => {
      const li = document.createElement("li");
      const span = document.createElement("span"); span.textContent = t.text;
      const play = document.createElement("button"); play.className = "btn small"; play.textContent = "Play";
      play.addEventListener("click", () => speak(t.text, cloneById(sel.value)));
      const del = document.createElement("button"); del.className = "btn small"; del.textContent = "Delete";
      del.addEventListener("click", async () => { await api("/api/talks/" + t.id, { method: "DELETE" }); renderTalkHistory(); });
      const actions = document.createElement("span"); actions.append(play, " ", del);
      li.append(span, actions);
      list.appendChild(li);
    });
    if (!out.talks.length) list.innerHTML = "<li>No lines yet. Say something above.</li>";
  } catch (e) { list.innerHTML = "<li>" + e.message + "</li>"; }
}
$("talk-clone-select").addEventListener("change", renderTalkHistory);

$("talk-say").addEventListener("click", async () => {
  $("talk-error").textContent = "";
  const text = $("talk-text").value.trim();
  const clone = cloneById($("talk-clone-select").value);
  if (!clone) { $("talk-error").textContent = "Create and activate a clone first."; return; }
  if (!text) { $("talk-error").textContent = "Type a line first."; return; }
  try {
    await api("/api/clones/" + clone.id + "/talks", { method: "POST", body: { text } });
    $("talk-text").value = "";
    await renderTalkHistory();
    await speak(text, clone);
  } catch (e) { $("talk-error").textContent = e.message; }
});

$("talk-export").addEventListener("click", async () => {
  const sel = $("talk-clone-select");
  if (!sel.value) return;
  try {
    const text = await api("/api/clones/" + sel.value + "/talks/export");
    const url = URL.createObjectURL(new Blob([text], { type: "text/plain" }));
    const a = document.createElement("a");
    a.href = url; a.download = "clonemelive-talks.txt"; a.click();
    URL.revokeObjectURL(url);
  } catch (e) { $("talk-error").textContent = e.message; }
});

/* ---------- boot ---------- */
(async () => {
  if (!state.token) { show("auth"); return; }
  try {
    const out = await api("/api/auth/me");
    state.user = out.user;
    onSignedIn();
  } catch (e) {
    localStorage.removeItem("cml_token");
    state.token = "";
    show("auth");
  }
})();
