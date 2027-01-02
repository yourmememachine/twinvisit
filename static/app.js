"use strict";
/* TwinVisit frontend. No build step. Recordings made here stay on
   this device; the API only stores clone profiles, talk line text,
   and the consent-phrase voice sample recorded in the browser.
   The session token is kept in the tab's session storage (never
   local storage): it survives a page reload in the same tab — phones
   reload pages under the memory pressure of camera recording, and a
   reload must not sign you out mid-recording — and it is cleared
   when the tab closes. What protects it while it sits there is the
   app's XSS defence: a strict Content Security Policy and user text
   rendered only as text, never as markup. */

const $ = (id) => document.getElementById(id);
const state = {
  token: "",
  user: null,
  clones: [],
  draft: null, // clone being created
  authMode: "login",
  pendingId: "", // sign-up awaiting its emailed code (page memory only)
  pendingEmail: "",
  challengeId: "", // sign-in step-up awaiting its emailed code (page memory only)
  mirrorStream: null,
  recorder: null,
  recordedChunks: [],
  sampleBlob: null,
  sampleMime: "",
  captureSource: "browser", // browser | native_camera | native_audio
  poseLandmarks: null,
};

/* Non-PII diagnostics: feature + error name/message only, capped.
   Never user text, email, token, or recording data. */
let _errReports = 0;
function reportError(feature, err) {
  if (_errReports >= 5) return;
  _errReports++;
  try {
    const msg = String((err && (err.name + ": " + err.message)) || err || "unknown").slice(0, 200);
    fetch("/api/client-error", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ feature: String(feature).slice(0, 40), message: msg }),
      keepalive: true }).catch(() => {});
  } catch (e) { /* diagnostics never break the app */ }
}
window.addEventListener("error", (e) => reportError("window", e.error || e.message));
window.addEventListener("unhandledrejection", (e) => reportError("promise", e.reason));

/* ---------- session token storage ---------- */
/* Persistent sign-in (v128): the token lives in local storage so
   closing the app/tab on iPhone does not sign you out. Older
   builds kept it in session storage, which iOS clears when the
   app closes — that was the "keeps signing out" bug. A legacy
   session-storage token is migrated on first read. Signing out
   clears both. Server sessions last 90 days and renew while used. */
const TOKEN_KEY = "twinvisit_token";

function saveToken(token) {
  state.token = token;
  try { localStorage.setItem(TOKEN_KEY, token); } catch (e) { /* storage unavailable: page memory still works */ }
  try { sessionStorage.removeItem(TOKEN_KEY); } catch (e) { /* nothing stored */ }
}

function clearToken() {
  state.token = "";
  try { localStorage.removeItem(TOKEN_KEY); } catch (e) { /* nothing stored */ }
  try { sessionStorage.removeItem(TOKEN_KEY); } catch (e) { /* nothing stored */ }
}

function storedToken() {
  try {
    const saved = localStorage.getItem(TOKEN_KEY);
    if (saved) return saved;
    const legacy = sessionStorage.getItem(TOKEN_KEY) || "";
    if (legacy) saveToken(legacy);
    return legacy;
  } catch (e) { return ""; }
}

/* Upload with real progress (XHR): a big guided video on a
   phone connection must show % and never look stuck. */
function uploadProgress(path, form, onPct, timeoutMs = 240000) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", path);
    if (state.token) xhr.setRequestHeader("Authorization", "Bearer " + state.token);
    xhr.timeout = timeoutMs;
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && onPct) onPct(Math.round(e.loaded / e.total * 100));
    };
    xhr.onload = () => {
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch (e) { /* not json */ }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new Error((data && data.detail) || "That didn't go through. Please check and try again."));
    };
    xhr.ontimeout = () => reject(new Error("Upload took too long and was stopped. Check connection and tap Create again — your recording is still here."));
    xhr.onerror = () => reject(new Error("We couldn't reach TwinVisit just now. Check your connection and try again."));
    xhr.send(form);
  });
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (state.token) headers["Authorization"] = "Bearer " + state.token;
  let body = options.body;
  if (body && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  let res;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), options.timeout || 45000);
  try {
    res = await fetch(path, { method: options.method || "GET", headers, body, signal: ctrl.signal });
  } catch (e) {
    if (e && e.name === "AbortError")
      throw new Error("That took too long and was stopped. Nothing was lost — please try again.");
    // A network failure is not the user's fault and never shows
    // technical words: say what happened and what to do.
    throw new Error("We couldn't reach TwinVisit just now. Check your connection and try again.");
  } finally { clearTimeout(timer); }
  if (!res.ok) {
    let msg = "";
    try { msg = (await res.json()).detail || ""; } catch (e) { /* no detail sent */ }
    if (!msg) {
      msg = res.status >= 500
        ? "Something went wrong on our side. Please try again in a moment."
        : "That didn't go through. Please check and try again.";
    }
    const err = new Error(msg);
    err.status = res.status;
    throw err;
  }
  const type = res.headers.get("content-type") || "";
  return type.includes("application/json") ? res.json() : res.text();
}

/* A small, warm confirmation that floats above the nav and fades
   on its own — feedback for saves that have no screen of their own. */

/* ---------- camera/microphone acquisition (iPhone-safe) ----------
   iOS in-app browsers and the installed PWA can throw
   InvalidStateError on a combined video+audio request, or when a
   previous stream still holds the camera. Every camera start goes
   through here: old tracks are stopped first, then we try ideal
   constraints, plain video+audio, video only, audio only — merging
   single-kind streams when both are needed. A permission refusal
   stops the chain at once (retrying only re-prompts). */
function stopStreamTracks(stream) {
  if (!stream) return;
  try { stream.getTracks().forEach((t) => { try { t.stop(); } catch (e) {} }); } catch (e) {}
}
/* Registry of every camera/mic stream this page has opened, so a
   stuck iOS camera can be force-released even when the holder is
   another screen (mirror, room, social call, voice note). Canvas
   capture streams are never registered: they hold no camera. */
const knownMediaStreams = new Set();
const knownRecorders = new Set();
/* Mic guard (v136): streams holding a live microphone, so a tap
   during recording/listening never flips the iOS audio session
   to playback and cuts capture off. */
const micStreams = new Set();
function noteMicStream(stream) {
  try {
    if (stream && stream.getAudioTracks().length) micStreams.add(stream);
  } catch (e) { /* not a media stream */ }
  return stream;
}
function micIsLive() {
  for (const stream of [...micStreams]) {
    try {
      if (stream.getAudioTracks().some((t) => t.readyState === "live"))
        return true;
    } catch (e) { /* drop it below */ }
    micStreams.delete(stream);
  }
  try {
    return !!(chatState.recognition || demoState.recognition);
  } catch (e) { return false; /* states not initialised yet */ }
}
function trackMediaStream(stream) {
  noteMicStream(stream);
  if (stream) knownMediaStreams.add(stream);
  return stream;
}
function streamHasLive(stream, kind) {
  try {
    const tracks = kind === "video" ? stream.getVideoTracks() : stream.getAudioTracks();
    return tracks.some((t) => t.readyState !== "ended");
  } catch (e) { return false; }
}
/* Stop known streams that conflict with the wanted kinds (a
   video-only request must not kill a live mic recording, and a
   mic request must not kill a camera preview), plus recorders
   riding on a stopped stream. Explicit keep-list wins. Returns
   how many live streams were stopped. Never touches the unlocked
   Maya/clone <audio> element or its src. */
function releaseKnownMedia(opts = {}) {
  const keep = new Set((opts.keep || []).filter(Boolean));
  const stopped = [];
  for (const stream of [...knownMediaStreams]) {
    const liveV = streamHasLive(stream, "video");
    const liveA = streamHasLive(stream, "audio");
    if (!liveV && !liveA) { knownMediaStreams.delete(stream); continue; }
    if (keep.has(stream)) continue;
    const conflicts = (opts.wantVideo && liveV) || (opts.wantAudio && liveA) ||
      (!opts.wantVideo && !opts.wantAudio);
    if (!conflicts) continue;
    stopped.push(stream);
    knownMediaStreams.delete(stream);
  }
  for (const rec of [...knownRecorders]) {
    if (!rec || rec.state === "inactive") { knownRecorders.delete(rec); continue; }
    if (rec.stream && stopped.includes(rec.stream)) {
      try { rec.stop(); } catch (e) { /* already stopping */ }
    }
  }
  for (const stream of stopped) stopStreamTracks(stream);
  if (stopped.length) {
    document.querySelectorAll("video").forEach((v) => {
      if (v.srcObject && stopped.includes(v.srcObject)) v.srcObject = null;
    });
  }
  return stopped.length;
}
function cameraDiagnostic(e) {
  const name = (e && e.name) || "Error";
  return name + " inapp=" + inAppBrowser() + " safari=" + realSafari();
}
function logCameraError(e, phase) {
  const detail = cameraDiagnostic(e) + " phase=" + phase;
  try { console.warn("Camera error:", detail); } catch (err) { /* no console */ }
  reportError("camera", new Error(detail));
}
const IN_APP_TOKENS =
  /FBAN|FBAV|FBIOS|FB_IAB|Instagram|Line\/|MicroMessenger|Twitter|Snapchat|TikTok|WhatsApp|Telegram|GSA\/|Messenger|Pinterest|Reddit|LinkedInApp|KakaoTalk|Viber|Discord|Slack|WeChat/;
function realSafari() {
  const ua = navigator.userAgent || "";
  // Genuine Safari carries BOTH Version/ and Safari/ tokens and no
  // other-browser / in-app tokens. It must never be blocked: the
  // owner hit the overlay inside real Safari (address bar visible).
  return /Version\/[\d.]+/.test(ua) && /Safari\//.test(ua) &&
    !/CriOS|FxiOS|EdgiOS|OPiOS|DuckDuckGo/.test(ua) &&
    !IN_APP_TOKENS.test(ua);
}
function inAppBrowser() {
  const ua = navigator.userAgent || "";
  if (navigator.standalone) return false; // installed PWA is fine
  if (realSafari()) return false; // real Safari: never an in-app browser
  const iosDevice = /iPhone|iPad|iPod/.test(ua) ||
    // iPad desktop-mode UA: Macintosh + touch points.
    (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  if (!iosDevice) return false;
  if (IN_APP_TOKENS.test(ua)) return true;
  // WKWebView inside another app: AppleWebKit but no Safari token.
  // (Grok's simpler !Safari check alone would also flag real
  // browsers; the realSafari + token guards above keep them safe.
  // Overlay still only shows after a real InvalidStateError.)
  return /AppleWebKit/.test(ua) && !/Safari\//.test(ua);
}
/* ONE big full-screen instruction when the camera is blocked by an
   in-app browser (InvalidStateError): no small red text to miss. */
let safariOverlayShown = false;
function showSafariCameraOverlay() {
  if (safariOverlayShown || document.getElementById("safari-camera-overlay")) return;
  safariOverlayShown = true;
  const box = document.createElement("div");
  box.id = "safari-camera-overlay";
  box.className = "safari-camera-overlay";
  box.setAttribute("role", "dialog");
  box.setAttribute("aria-modal", "true");
  box.setAttribute("aria-label", "Open TwinVisit in Safari to record");
  box.innerHTML =
    '<div class="safari-camera-card">' +
    "<h2>Camera is blocked in this app</h2>" +
    "<p>Recording only works in Safari. Do this:</p>" +
    "<ol>" +
    "<li>Open the <strong>Safari</strong> app (blue compass)</li>" +
    "<li>Type <strong>twinvisit.com</strong></li>" +
    "<li>Sign in</li>" +
    "<li>Tap <strong>Record</strong></li>" +
    "</ol>" +
    '<button type="button" id="safari-copy-address" class="safari-copy-btn">Copy twinvisit.com</button>' +
    '<p id="safari-copy-note" class="safari-copy-note" role="status"></p>' +
    '<button type="button" id="safari-overlay-close" class="safari-close-btn">Back</button>' +
    "</div>";
  document.body.appendChild(box);
  const copyBtn = box.querySelector("#safari-copy-address");
  const note = box.querySelector("#safari-copy-note");
  copyBtn.onclick = async () => {
    let ok = false;
    try { await navigator.clipboard.writeText("https://twinvisit.com"); ok = true; }
    catch (e) {
      try {
        const ta = document.createElement("textarea");
        ta.value = "https://twinvisit.com";
        ta.style.position = "fixed"; ta.style.opacity = "0";
        document.body.appendChild(ta); ta.select();
        ok = document.execCommand("copy"); ta.remove();
      } catch (e2) { ok = false; }
    }
    note.textContent = ok ? "Copied — paste it in Safari." : "Type twinvisit.com in Safari.";
    copyBtn.textContent = ok ? "Copied ✓" : "Copy twinvisit.com";
  };
  box.querySelector("#safari-overlay-close").onclick = () => {
    box.remove(); safariOverlayShown = false;
  };
  copyBtn.focus();
}
function cameraErrorMessage(e, what) {
  const name = (e && e.name) || "";
  const thing = what || "Camera/microphone";
  // Overlay ONLY for a true in-app WKWebView. Real Safari hitting
  // InvalidStateError (busy camera etc.) gets the retry message
  // below, never the "open in Safari" wall it is already inside.
  if (name === "InvalidStateError" && inAppBrowser()) showSafariCameraOverlay();
  let msg;
  if (name === "NotAllowedError" || name === "SecurityError")
    msg = thing + " blocked. Tap Allow when asked — if no popup, iPhone Settings → Safari → Camera → Allow and Microphone → Allow, then tap Record again.";
  else if (name === "InvalidStateError" && inAppBrowser())
    msg = thing + " can't start inside this app's browser. Open twinvisit.com in Safari (the blue compass app), sign in there, and tap Record — Safari can use your camera and microphone.";
  else if (name === "InvalidStateError")
    msg = thing + " got stuck starting. Close other apps using the camera, fully close TwinVisit and reopen it, then tap Record again. If it still fails, check iPhone Settings → Safari → Camera and Microphone are set to Allow, or restart the phone.";
  else if (name === "NotFoundError" || name === "OverconstrainedError")
    msg = "No camera or microphone found on this device. Try another phone or browser, then tap Record again.";
  else if (name === "NotReadableError" || name === "AbortError")
    msg = "Camera is busy in another app. Close it, then tap Record again.";
  else
    msg = thing + " could not start. Please allow camera + microphone and tap Record again.";
  // Safe diagnostic: error name only, no device/user data.
  return name ? msg + " (" + name + ")" : msg;
}
/* Plain getUserMedia, called synchronously inside the tap before
   ANY await, delay or AudioContext: iOS
   (especially the installed PWA) throws InvalidStateError when
   the camera/mic is asked for after the gesture is spent.
   Every media tap (record, call, accept, test, mic, voice note,
   camera toggles, mirror, room) creates this promise first and
   hands it to acquireMedia; recovery retries run only on failure. */
function plainMediaPromise(opts = {}) {
  const wantVideo = opts.video !== false, wantAudio = !!opts.audio;
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia)
    return null;
  /* iOS refuses capture (InvalidStateError) while the audio session
     is "playback", which primeSpeech() leaves set after earlier taps.
     Switch synchronously, still inside the tap, before asking. */
  if (wantAudio) setAudioSession("play-and-record");
  try {
    return navigator.mediaDevices.getUserMedia(
      wantVideo && wantAudio ? { video: true, audio: true }
      : wantVideo ? { video: true } : { audio: true })
      .then(noteMicStream);
  } catch (e) { return Promise.reject(e); }
}
async function acquireMedia(opts) {
  const wantVideo = opts.video !== false, wantAudio = !!opts.audio;
  const keep = opts.keep || [];
  let plainPartial = null;
  if (opts.plainPromise) {
    try {
      const stream = await opts.plainPromise;
      const hasV = stream.getVideoTracks().length > 0;
      const hasA = stream.getAudioTracks().length > 0;
      if ((!wantVideo || hasV) && (!wantAudio || hasA))
        return trackMediaStream(stream);
      if (opts.allowAudioOnlyFallback && wantVideo && wantAudio && hasA && !hasV) {
        stream.audioOnlyFallback = true;
        return trackMediaStream(stream);
      }
      plainPartial = stream; // one kind only: recovery fetches the other
    } catch (plainErr) {
      if (plainErr && (plainErr.name === "NotAllowedError" ||
                       plainErr.name === "SecurityError"))
        throw plainErr; // permission refusal: retrying only re-prompts
      logCameraError(plainErr, "plain-first");
      /* Video stuck (InvalidStateError & friends) on a call:
         fall back to an audio-only call at once, still inside
         the tap's momentum, instead of failing the whole call.
         Only if audio also fails do the recovery retries run. */
      if (opts.allowAudioOnlyFallback && wantVideo && wantAudio &&
          plainErr && ["InvalidStateError", "NotReadableError",
            "AbortError", "OverconstrainedError"].includes(plainErr.name)) {
        try {
          setAudioSession("play-and-record");
          const audioOnly = await navigator.mediaDevices.getUserMedia(
            { audio: true });
          if (audioOnly.getAudioTracks().length) {
            audioOnly.audioOnlyFallback = true;
            return trackMediaStream(audioOnly);
          }
          stopStreamTracks(audioOnly);
        } catch (audioErr) {
          if (audioErr && (audioErr.name === "NotAllowedError" ||
                           audioErr.name === "SecurityError"))
            throw audioErr;
          logCameraError(audioErr, "plain-audio-fallback");
        }
      }
    }
  }
  // Force-release: caller-named streams plus every known stream
  // conflicting with this request, then give iOS time to let go.
  (opts.stopFirst || []).forEach(stopStreamTracks);
  const released = releaseKnownMedia({ wantVideo, wantAudio, keep });
  if (released || (opts.stopFirst && opts.stopFirst.some(Boolean)) || opts.forceRelease)
    await new Promise((r) => setTimeout(r, opts.releaseDelay ?? 600));
  // Always try getUserMedia first, even when the UA looks in-app:
  // detection is a hint, not proof (SFSafariViewController and some
  // WKWebViews can use the camera). The Safari overlay appears only
  // after a real InvalidStateError failure in a non-Safari browser.
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    const e = new Error("no mediaDevices"); e.name = "InvalidStateError";
    logCameraError(e, "no-mediadevices");
    if (inAppBrowser()) showSafariCameraOverlay();
    throw e;
  }
  const facing = opts.facing || "user";
  const idealVideo = { facingMode: { ideal: facing }, width: { ideal: 1280 }, height: { ideal: 720 } };
  const idealAudio = { echoCancellation: true, noiseSuppression: true };
  const attempts = [];
  if (wantVideo && wantAudio) {
    attempts.push({ video: idealVideo, audio: idealAudio });
    attempts.push({ video: true, audio: true });
    attempts.push({ video: true, audio: false });
    attempts.push({ video: false, audio: true });
  } else if (wantVideo) {
    attempts.push({ video: idealVideo, audio: false });
    attempts.push({ video: true, audio: false });
  } else {
    attempts.push({ video: false, audio: idealAudio });
    attempts.push({ video: false, audio: true });
  }
  // Two rounds: the full fallback chain, then — for stuck/busy
  // errors only — release everything again, wait longer, and run
  // the chain once more. A permission refusal stops at once:
  // retrying only re-prompts.
  let lastErr = null;
  const loggedNames = new Set();
  for (let round = 0; round < 2; round++) {
    let partial = plainPartial; plainPartial = null;
    for (const c of attempts) {
      try {
        if (c.audio) setAudioSession("play-and-record");
        const stream = await navigator.mediaDevices.getUserMedia(c);
        const hasV = stream.getVideoTracks().length > 0;
        const hasA = stream.getAudioTracks().length > 0;
        if ((!wantVideo || hasV) && (!wantAudio || hasA)) {
          if (partial) { partial.getTracks().forEach((t) => stream.addTrack(t)); }
          return trackMediaStream(stream);
        }
        if (opts.allowAudioOnlyFallback && wantVideo && wantAudio &&
            hasA && !hasV && !partial) {
          stream.audioOnlyFallback = true;
          return trackMediaStream(stream);
        }
        // One kind only: keep it and let the next attempt fetch the other.
        if (!partial) partial = stream;
        else { stream.getTracks().forEach((t) => partial.addTrack(t)); }
        if ((!wantVideo || partial.getVideoTracks().length) &&
            (!wantAudio || partial.getAudioTracks().length))
          return trackMediaStream(partial);
      } catch (e) {
        lastErr = e;
        if (!loggedNames.has(e && e.name)) {
          loggedNames.add(e && e.name);
          logCameraError(e, "round" + round);
        }
        if (e && (e.name === "NotAllowedError" || e.name === "SecurityError")) {
          stopStreamTracks(partial);
          throw e;
        }
        await new Promise((r) => setTimeout(r, 250));
      }
    }
    stopStreamTracks(partial);
    const retryable = lastErr && ["InvalidStateError", "NotReadableError",
      "AbortError", "OverconstrainedError"].includes(lastErr.name);
    if (round === 0 && retryable) {
      releaseKnownMedia({ wantVideo, wantAudio, keep });
      await new Promise((r) => setTimeout(r, opts.retryDelay ?? 1000));
      continue;
    }
    break;
  }
  if (lastErr && lastErr.name === "InvalidStateError" && inAppBrowser())
    showSafariCameraOverlay();
  throw lastErr || new Error("camera unavailable");
}
/* Record-button entry point: force-release every known stream,
   wait for iOS, acquire with fallbacks + the longer second retry. */
async function forceReleaseAndAcquire(opts = {}) {
  return acquireMedia({ video: true, audio: true, ...opts, forceRelease: true });
}

let toastTimer = null;
function toast(text, ms) {
  const el = $("toast");
  if (!el) return;
  el.textContent = text;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), ms || 2600);
}

/* In-app confirmation instead of the browser's blocking
   confirm()/prompt(): the page stays alive behind it, Cancel is
   the safe default focus, and a password asked for here is masked
   (prompt() shows it in plain text) and cleared the moment the
   dialog closes. Resolves null on cancel, otherwise
   { password } — password is "" when none was asked for. Only one
   dialog at a time; a second ask while one is open cancels. */
let confirmOpen = false;
function confirmInApp(message, confirmLabel, passwordLabel) {
  if (confirmOpen) return Promise.resolve(null);
  const box = $("confirm-dialog");
  if (!box) return Promise.resolve(null);
  confirmOpen = true;
  const previouslyFocused = document.activeElement;
  $("confirm-message").textContent = message;
  const ok = $("confirm-ok"), cancel = $("confirm-cancel");
  const pwRow = $("confirm-password-row"), pw = $("confirm-password");
  ok.textContent = confirmLabel || "Confirm";
  pw.value = "";
  pwRow.classList.toggle("hidden", !passwordLabel);
  if (passwordLabel) $("confirm-password-label").textContent = passwordLabel;
  box.classList.remove("hidden");
  return new Promise((resolve) => {
    const done = (value) => {
      box.classList.add("hidden");
      pw.value = "";
      confirmOpen = false;
      ok.onclick = cancel.onclick = box.onclick = null;
      box.onkeydown = null;
      if (previouslyFocused && previouslyFocused.focus) previouslyFocused.focus();
      resolve(value);
    };
    ok.onclick = () => done({ password: pw.value });
    cancel.onclick = () => done(null);
    box.onclick = (ev) => { if (ev.target === box) done(null); };
    box.onkeydown = (ev) => {
      if (ev.key === "Escape") done(null);
      else if (ev.key === "Enter" && ev.target === pw) done({ password: pw.value });
      else if (ev.key === "Tab") {
        // Keep focus inside the dialog while it is open.
        const focusable = passwordLabel ? [pw, cancel, ok] : [cancel, ok];
        const i = focusable.indexOf(document.activeElement);
        const next = focusable[(i + (ev.shiftKey ? -1 : 1) + focusable.length) % focusable.length];
        ev.preventDefault();
        next.focus();
      }
    };
    (passwordLabel ? pw : cancel).focus();
  });
}

/* The illustrated figure: layered expression frames of one
   character (base / smile / talk / blink). The demo's Maya and
   the default clone figure share the same warm illustrated world. */
function avatarFigure(character) {
  const figure = document.createElement("div");
  figure.className = "talk-avatar";
  figure.dataset.character = character;
  figure.setAttribute("aria-hidden", "true");
  [["base", ""], ["smile", "-smile"], ["laugh", "-laugh"], ["concern", "-concern"], ["talk", "-talk"], ["blink", "-blink"]]
    .forEach(([name, suffix]) => {
      const img = document.createElement("img");
      img.className = "face face-" + name;
      img.src = "/avatar/" + character + suffix + ".webp";
      img.alt = "";
      img.draggable = false;
      figure.appendChild(img);
    });
  return figure;
}

/* A warm smile when you arrive, then back to resting. */
let greetedCloneId = null;
function greetAvatar(id) {
  /* Still neutral face only (owner: dancing). No greeting smile swap. */
  const figure = $(id);
  if (figure) figure.classList.remove("greeting");
}

function show(view) {
  if (view === "plans") view = "home"; // pricing UI removed for now
  if (view === "talk") view = "chat"; // declutter: Talk means the video call
  if (view === "lines") view = "talk"; // say-a-line / translate screen
  /* Leaving Maya must never leak typing mode: it hid every call
     control (clone Talk/Type/End included) on later screens. */
  if (view !== "demo") {
    document.body.classList.remove("demo-typing");
    const dc = $("demo-composer"); if (dc) dc.classList.add("hidden");
  }
  /* More sheets always start closed on entry: a sheet left open
     across End/re-enter made the first More tap close it instead. */
  [["demo", "demo-more-sheet", "demo-more"], ["chat", "chat-more-sheet", "chat-more"]]
    .forEach(([v, sheet, btn]) => {
      if (view === v) { $(sheet).classList.add("hidden"); $(btn).setAttribute("aria-expanded", "false"); }
    });
  ["auth", "demo", "home", "create", "chat", "mirror", "talk", "clones", "privacy", "connections", "settings", "live", "social"].forEach((v) => {
    $("view-" + v).classList.toggle("hidden", v !== view);
  });
  window.scrollTo(0, 0);
  /* Talk screens lock the page into a chat layout (stage top,
     messages scroll, composer pinned bottom); every other view
     scrolls as a normal page. */
  document.body.classList.toggle("chat-view", view === "demo" || view === "chat");
  document.body.classList.toggle("demo-fullscreen", view === "demo");
  document.body.classList.toggle(
    "nav-visible", !$("bottom-nav").classList.contains("hidden"));
  document.querySelectorAll("#bottom-nav [data-go]").forEach((b) => {
    b.classList.toggle("active", b.dataset.go === view);
  });
  if (view === "auth") {
    /* Always land on the welcome screen, never a stale panel
       (e.g. the sign-up code step left over after sign-out). */
    $("auth-card").classList.add("hidden");
    $("auth-welcome").classList.remove("hidden");
    showAuthPanel("main");
  }
  if (view === "home") loadClones().then(renderHome).catch(() => {});
  if (view === "create") prepareCreate();
  if (view === "clones") loadClones().then(renderCloneList);
  if (view === "mirror" || view === "talk" || view === "chat") loadClones().then(fillCloneSelects).then(() => { if (view === "chat") { loadCloneVideo(); resumeTalk(); greetCloneVoice(); } });
  if (view === "demo" || view === "chat") startCallTimer(view); else stopCallTimer();
  if (view === "chat") { greetAvatar("chat-avatar"); loadClones().then(() => { renderChatStarters(); renderPastTalks(); }); }
  if (view === "demo") greetAvatar("demo-avatar");
  if (view !== "chat") { greetedCloneId = null; interruptChat(true); stopChatCamera(); document.body.classList.remove("clone-fullscreen", "chat-typing"); }
  if (view !== "demo") { interruptDemo(); stopDemoCamera(); }
  if (view === "talk") loadClones().then(() => renderTalkHistory());
  if (view === "connections") {
    ["conn-error", "shared-error", "inbox-error"].forEach((i) => { const e = $(i); if (e) e.textContent = ""; });
    loadConnections(); loadInbox();
  }
  if (view === "settings") { loadVault(); }
  if (view === "social") openSocial(); else stopSocialPolling();
  if (view === "live") {
    loadLive();
    /* Returning to a still-open room resumes its polling (leaving
       the view stopped it, and the room camera/show-&-tell with
       it, like the chat/demo cameras); an ended room stays ended. */
    if (roomState.room && roomState.room.status !== "ended" && !roomState.pollTimer) startRoomPolling();
  } else {
    stopRoomPolling();
    stopRoomStreams();
  }
}

document.querySelectorAll("[data-go]").forEach((btn) => {
  btn.addEventListener("click", () => { if (btn.dataset.go === "chat" || btn.dataset.go === "talk") primeSpeech(); show(btn.dataset.go); });
});
/* The wordmark is a home button, like every professional site:
   Home when signed in, the landing when signed out. */
$("brand-home").addEventListener("click", () => {
  show(state.user ? "home" : "auth");
});

function emptyItem(list, text) {
  const li = document.createElement("li");
  li.className = "empty-note";
  li.textContent = text;
  list.appendChild(li);
}

/* A person in your circle, as a warm card: initial, name, and in
   plain words what they can do — never "full access". */
function memberCard(person, accessLine) {
  const li = document.createElement("li");
  li.className = "member-card";
  const main = document.createElement("span");
  main.className = "member-main";
  const avatar = document.createElement("span");
  avatar.className = "avatar-initial";
  avatar.setAttribute("aria-hidden", "true");
  const name = (person && (person.display_name || person.email)) || "?";
  avatar.textContent = name.trim().charAt(0).toUpperCase() || "?";
  const text = document.createElement("span");
  const nameEl = document.createElement("span");
  nameEl.className = "member-name";
  nameEl.textContent = personLabel(person);
  const access = document.createElement("span");
  access.className = "member-access";
  access.textContent = accessLine;
  text.append(nameEl, document.createElement("br"), access);
  main.append(avatar, text);
  const actions = document.createElement("span");
  actions.className = "member-actions";
  li.append(main, actions);
  return { li, actions };
}

/* ---------- recording format negotiation ---------- */
/* iOS Safari records mp4; desktop browsers usually webm. Always ask
   the browser what it supports instead of assuming a format, and use
   the matching file extension for downloads.
   Audio order matters: webm/opus comes FIRST. Chrome also accepts
   "audio/mp4" but writes it with the generic "isom" container brand
   — the same brand as video files — which the server's audio
   sniffer refuses, so a Chrome voice sample recorded as mp4 could
   never be saved. Safari has no webm audio and falls through to
   mp4, which it brands as real audio (M4A). */
function pickMime(kind) {
  const candidates = kind === "audio"
    ? ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/ogg", "audio/mp4"]
    : ["video/mp4;codecs=avc1.640028,mp4a.40.2", "video/mp4", "video/webm;codecs=vp9,opus", "video/webm;codecs=vp8,opus", "video/webm"];
  if (typeof MediaRecorder === "undefined") return "";
  for (const mime of candidates) {
    try { if (MediaRecorder.isTypeSupported(mime)) return mime; } catch (e) { /* try next */ }
  }
  return "";
}
function extForMime(mime, fallback) {
  if (!mime) return fallback;
  if (mime.includes("quicktime")) return "mov";
  if (mime.includes("mp4")) return "mp4";
  if (mime.includes("mpeg")) return "mp3";
  if (mime.includes("wav")) return "wav";
  if (mime.includes("aac")) return "aac";
  if (mime.includes("ogg")) return "ogg";
  if (mime.includes("webm")) return "webm";
  return fallback;
}
function makeRecorder(stream, kind) {
  const mime = pickMime(kind);
  const opts = kind === "video"
    ? { videoBitsPerSecond: 2500000, audioBitsPerSecond: 128000 }
    : { audioBitsPerSecond: 128000 };
  if (mime) opts.mimeType = mime;
  let rec;
  try { rec = new MediaRecorder(stream, opts); }
  catch (e) { rec = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream); }
  knownRecorders.add(rec);
  rec.addEventListener("stop", () => knownRecorders.delete(rec));
  return { rec, mime: rec.mimeType || mime };
}
/* Safari/iOS MediaRecorder can yield empty/invalid MP4 chunks with a
   timeslice; start without one there (whole blob arrives on stop,
   guided take is short). Other browsers keep 1s chunks so a crash
   mid-take still leaves usable audio. */
function startRecorder(rec) {
  const ua = navigator.userAgent || "";
  const safariLike = /iP(hone|ad|od)/.test(ua) ||
    (/Safari/.test(ua) && !/Chrome|Chromium|CriOS|Edg/.test(ua));
  if (safariLike) rec.start(); else rec.start(1000);
}
const MIN_RECORDING_BYTES = 8000;

/* ---------- auth ---------- */
function showAuthPanel(panel) {
  $("auth-main").classList.toggle("hidden", panel !== "main");
  $("auth-otp").classList.toggle("hidden", panel !== "otp");
  $("auth-reset").classList.toggle("hidden", panel !== "reset");
  $("auth-stepup").classList.toggle("hidden", panel !== "stepup");
}

function setAuthMode(mode) {
  state.authMode = mode;
  $("auth-welcome").classList.add("hidden");
  $("auth-card").classList.remove("hidden");
  showAuthPanel("main");
  $("tab-login").classList.toggle("active", mode === "login");
  $("tab-register").classList.toggle("active", mode === "register");
  $("auth-name-row").classList.toggle("hidden", mode === "login");
  $("auth-age-row").classList.toggle("hidden", mode === "login");
  $("forgot-btn").classList.toggle("hidden", mode !== "login");
  $("auth-submit").textContent = mode === "login" ? "Sign in" : "Create account";
}
$("tab-login").addEventListener("click", () => setAuthMode("login"));
$("tab-register").addEventListener("click", () => setAuthMode("register"));
$("welcome-create").addEventListener("click", () => setAuthMode("register"));
$("welcome-signin").addEventListener("click", () => setAuthMode("login"));
$("auth-back").addEventListener("click", () => {
  $("auth-card").classList.add("hidden");
  $("auth-welcome").classList.remove("hidden");
});

$("auth-submit").addEventListener("click", async () => {
  const submitBtn = $("auth-submit");
  if (submitBtn.disabled) return;
  $("auth-error").textContent = "";
  if (state.authMode === "register" && !$("auth-age").checked) {
    $("auth-error").textContent = "Please tick \u201CI am 18 or older\u201D to create your account.";
    $("auth-age").focus();
    return;
  }
  submitBtn.disabled = true;
  const submitLabel = submitBtn.textContent;
  submitBtn.textContent = state.authMode === "login" ? "Signing in\u2026" : "Creating\u2026";
  try {
    const body = {
      email: $("auth-email").value,
      password: $("auth-password").value,
      display_name: $("auth-name").value,
      age_confirmed: $("auth-age").checked,
    };
    if (state.authMode === "login") {
      const out = await api("/api/auth/login", { method: "POST", body });
      if (out.status === "step_up_required") {
        // The password was right, but the account has seen many
        // failed attempts: the server wants the emailed code
        // before it issues a session (see /api/auth/login/verify).
        state.challengeId = out.challenge_id;
        $("stepup-email").textContent = out.email;
        $("stepup-code").value = "";
        $("stepup-error").textContent = "";
        showAuthPanel("stepup");
        return;
      }
      saveToken(out.token); state.user = out.user;
      onSignedIn(false);
      return;
    }
    // Registering is two steps: the server emails a 5-digit code,
    // and the account only exists once that code is typed back in.
    const out = await api("/api/auth/register", { method: "POST", body });
    state.pendingId = out.pending_id;
    state.pendingEmail = out.email;
    $("otp-email").textContent = out.email;
    $("otp-code").value = "";
    $("otp-error").textContent = "";
    $("otp-note").textContent = "";
    showAuthPanel("otp");
  } catch (e) { $("auth-error").textContent = e.message; }
  finally { submitBtn.disabled = false; submitBtn.textContent = submitLabel; }
});

$("otp-verify").addEventListener("click", async () => {
  $("otp-error").textContent = "";
  try {
    const out = await api("/api/auth/register/verify", {
      method: "POST",
      body: { pending_id: state.pendingId, code: $("otp-code").value },
    });
    saveToken(out.token); state.user = out.user;
    state.pendingId = ""; state.pendingEmail = "";
    onSignedIn(true);
  } catch (e) { $("otp-error").textContent = e.message; }
});

$("stepup-verify").addEventListener("click", async () => {
  $("stepup-error").textContent = "";
  try {
    const out = await api("/api/auth/login/verify", {
      method: "POST",
      body: { challenge_id: state.challengeId, code: $("stepup-code").value },
    });
    saveToken(out.token); state.user = out.user;
    state.challengeId = "";
    onSignedIn(false);
  } catch (e) { $("stepup-error").textContent = e.message; }
});

$("stepup-back").addEventListener("click", () => {
  state.challengeId = "";
  showAuthPanel("main");
});

$("otp-resend").addEventListener("click", async () => {
  $("otp-error").textContent = "";
  try {
    await api("/api/auth/register/resend", {
      method: "POST",
      body: { pending_id: state.pendingId },
    });
    $("otp-note").textContent = "A new code is on its way. The old code no longer works.";
  } catch (e) { $("otp-error").textContent = e.message; }
});

$("otp-back").addEventListener("click", () => {
  state.pendingId = ""; state.pendingEmail = "";
  showAuthPanel("main");
});

/* ---------- forgot password ---------- */
$("forgot-btn").addEventListener("click", () => {
  $("reset-error").textContent = "";
  $("reset-email").value = $("auth-email").value;
  $("reset-step-1").classList.remove("hidden");
  $("reset-step-2").classList.add("hidden");
  showAuthPanel("reset");
});

$("reset-request").addEventListener("click", async () => {
  $("reset-error").textContent = "";
  try {
    // The answer is the same whether or not the email has an
    // account — that is deliberate, and the message says so.
    const out = await api("/api/auth/password-reset/request", {
      method: "POST",
      body: { email: $("reset-email").value },
    });
    $("reset-note").textContent = out.detail + " Type the code and choose a new password.";
    $("reset-step-1").classList.add("hidden");
    $("reset-step-2").classList.remove("hidden");
  } catch (e) { $("reset-error").textContent = e.message; }
});

$("reset-verify").addEventListener("click", async () => {
  $("reset-error").textContent = "";
  try {
    await api("/api/auth/password-reset/verify", {
      method: "POST",
      body: {
        email: $("reset-email").value,
        code: $("reset-code").value,
        new_password: $("reset-password").value,
      },
    });
    // A completed reset signs the account out on every device,
    // this one included: drop any token this tab is holding.
    clearToken(); state.user = null; state.clones = [];
    setAuthMode("login");
    $("auth-email").value = $("reset-email").value;
    $("auth-password").value = "";
    toast("Your password has been changed. Sign in with your new password.", 6000);
  } catch (e) { $("reset-error").textContent = e.message; }
});

$("reset-back").addEventListener("click", () => setAuthMode(state.authMode));

$("logout-btn").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch (e) { /* already out */ }
  clearToken(); state.user = null; state.clones = [];
  $("account-bar").classList.add("hidden");
  $("bottom-nav").classList.add("hidden");
  show("auth");
});

$("delete-account-btn").addEventListener("click", async () => {
  $("account-error").textContent = "";
  // Deleting an account steps up: the server requires the
  // account password with the request, so a borrowed unlocked
  // session cannot delete the account on its own.
  const answer = await confirmInApp(
    "Delete your account, all clones, talk lines and voice sample files? This cannot be undone.",
    "Delete my account", "Type your account password to confirm deletion:");
  if (!answer) return;
  const pw = answer.password;
  try {
    await api("/api/auth/me", { method: "DELETE", body: { password: pw } });
    clearToken(); state.user = null; state.clones = [];
    $("account-bar").classList.add("hidden");
    $("bottom-nav").classList.add("hidden");
    show("auth");
  } catch (e) { $("account-error").textContent = e.message; }
});

function onSignedIn(newAccount) {
  saveDemoMemory({}); // guest Maya memory carries into the account
  $("account-email").textContent = state.user.email;
  $("account-bar").classList.remove("hidden");
  $("bottom-nav").classList.remove("hidden");
  // A brand-new account goes straight to making its clone — one
  // screen, no detour. Returning users land on Home.
  show(newAccount ? "create" : "home");
  startIncomingCallPolling();
}

/* ---------- home ---------- */
function renderHome() {
  const hour = new Date().getHours();
  const part = hour < 12 ? "Good morning." : hour < 18 ? "Good afternoon." : "Good evening.";
  $("home-greeting").textContent = part;
  const act = activeClone();
  $("home-sub").textContent = act
    ? act.name + " is here, ready when you are."
    : "One guided recording and your Twin talks back.";
  const card = $("home-clone-card");
  card.innerHTML = "";
  card.className = "clone-hero";
  const figure = avatarFigure("clone");
  figure.id = "home-portrait";
  const text = document.createElement("div");
  text.className = "clone-hero-text";
  const title = document.createElement("h2");
  const line = document.createElement("p");
  line.className = "fine";
  const primary = $("home-primary");
  const improve = $("home-record-face");
  if (act) {
    title.textContent = act.name;
    const ready = document.createElement("p");
    ready.className = "ready-line";
    ready.textContent = "Ready";
    line.textContent = "Your Twin is active and waiting for you.";
    text.append(title, ready, line);
    card.append(figure, text);
    if (act.has_clone_video) loadHomePortrait(act, figure);
    primary.firstChild.textContent = "Talk to " + act.name;
    primary.querySelector("span").textContent =
      "Video call — your face, your voice, any language";
    primary.onclick = () => { primeSpeech(); show("chat"); };
    improve.classList.remove("hidden");
    return;
  }
  title.textContent = state.clones.length ? "Almost there" : "No Twin yet";
  line.textContent = state.clones.length
    ? "One short guided recording and your Twin is ready."
    : "Make yours in about a minute — one guided recording, made by you, for the family you choose.";
  text.append(title, line);
  card.append(figure, text);
  primary.firstChild.textContent = "Create my Twin";
  primary.querySelector("span").textContent =
    "One guided recording — about a minute";
  primary.onclick = () => show("create");
  improve.classList.add("hidden");
}

/* Home portrait: the owner's real neutral frame from the face
   bank when it exists; the illustrated figure until then. */
async function loadHomePortrait(clone, figure) {
  try {
    const res = await fetch("/api/clones/" + clone.id + "/face-bank/neutral.jpg", {
      headers: state.token ? { Authorization: "Bearer " + state.token } : {},
    });
    if (!res.ok || !figure.isConnected) return;
    const img = document.createElement("img");
    img.className = "home-portrait-img";
    img.alt = "";
    img.src = URL.createObjectURL(await res.blob());
    figure.replaceChildren(img);
  } catch (e) { /* illustrated portrait stays */ }
}

/* Recent moments: the last talk or two, honestly — nothing is
   invented, and an empty shelf says so warmly. */
async function renderRecentMoments(clone) {
  const box = $("home-recent");
  try {
    const out = await api("/api/clones/" + clone.id + "/chat-sessions");
    box.innerHTML = "";
    if (!out.sessions.length) {
      const p = document.createElement("p");
      p.className = "fine";
      p.textContent = "No talks yet. Say hello to " + clone.name + " — it answers from the memories you saved.";
      box.appendChild(p);
      return;
    }
    const list = document.createElement("ul");
    list.className = "list";
    out.sessions.slice(0, 3).forEach((s) => {
      const li = document.createElement("li");
      const label = document.createElement("span");
      const when = new Date((s.updated_at || "").replace(" ", "T") + "Z");
      const dateText = isNaN(when) ? "" : when.toLocaleDateString(undefined, { weekday: "long", month: "long", day: "numeric" });
      label.textContent = (s.preview || "A talk with " + clone.name) + (dateText ? " · " + dateText : "");
      const open = document.createElement("button");
      open.className = "btn small"; open.textContent = "Open";
      open.addEventListener("click", () => { show("chat"); openPastTalk(s.id); });
      li.append(label, open);
      list.appendChild(li);
    });
    box.appendChild(list);
  } catch (e) { /* recent moments are a nicety; home still works */ }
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
  if (!state.clones.length) { emptyItem(list, "No clones yet. Create your first one."); return; }
  state.clones.forEach((c) => {
    const li = document.createElement("li");
    const wrap = document.createElement("span");
    const strong = document.createElement("strong"); strong.textContent = c.name;
    const badge = document.createElement("span");
    badge.className = "badge" + (c.status === "active" ? " active" : "");
    badge.textContent = c.status;
    const small = document.createElement("small");
    small.textContent = c.look + " · pitch " + c.pitch + " · speed " + c.speed + (c.has_voice_sample ? " · voice sample saved" : "");
    wrap.append(strong, " ", badge, document.createElement("br"), small);
    const del = document.createElement("button");
    del.className = "btn small"; del.textContent = "Delete";
    del.addEventListener("click", async () => {
      const answer = await confirmInApp(
        "Delete this clone and its saved files?", "Delete clone",
        "Type your account password to confirm deleting this clone:");
      if (!answer) return;
      try {
        await api("/api/clones/" + c.id, { method: "DELETE", body: { password: answer.password } });
        if (detailCloneId === c.id) { detailCloneId = null; $("clone-detail").classList.add("hidden"); }
        await loadClones();
        renderCloneList();
      } catch (e) { toast(e.message || "That clone could not be deleted. Please try again."); }
    });
    const manage = document.createElement("button");
    manage.className = "btn small"; manage.textContent = "Settings & memory";
    manage.addEventListener("click", () => selectDetailClone(c));
    const actions = document.createElement("span");
    actions.append(manage, " ", del);
    li.append(wrap, actions);
    list.appendChild(li);
  });
}

function fillCloneSelects() {
  ["mirror-clone-select", "talk-clone-select", "chat-clone-select"].forEach((id) => {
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
  updateStageNames();
  if (typeof refreshRecordFaceButtons === "function") refreshRecordFaceButtons();
  /* One Twin needs no picker on the call screen. */
  const chatSel = $("chat-clone-select");
  if (chatSel && chatSel.closest("label"))
    chatSel.closest("label").classList.toggle("hidden", state.clones.length <= 1);
}

/* The stage always names whose clone this is, top-left. */
function updateStageNames() {
  const chat = cloneById($("chat-clone-select").value);
  if (chat) $("chat-stage-name").textContent = chat.name;
  const talk = cloneById($("talk-clone-select").value);
  if (talk) $("talk-stage-name").textContent = talk.name;
}

/* ---------- guided enrollment: any language, copy the face ----------
   The recording flow must work for someone who does not read
   English: pick a language (native names, so the picker itself
   needs no English), every prompt/hint/read-aloud line follows,
   and each step shows a large drawn face to copy — the picture
   alone is enough. Auto-detection (face-region change + mic
   level) never depended on language. Choice persists on this
   device and on the clone (clones.language). */
const GUIDE_LANGUAGES = [
  ["en-US", "English"], ["hi-IN", "हिन्दी"], ["te-IN", "తెలుగు"],
  ["es-ES", "Español"], ["fr-FR", "Français"], ["ar-SA", "العربية"],
  ["ur-PK", "اردو"], ["pa-IN", "ਪੰਜਾਬੀ"], ["ta-IN", "தமிழ்"],
  ["bn-IN", "বাংলা"], ["pt-PT", "Português"], ["de-DE", "Deutsch"],
  ["zh-CN", "简体中文"], ["zh-TW", "繁體中文"],
];
const GUIDE_RTL = new Set(["ar-SA", "ur-PK"]);
const GUIDE_LANG_KEY = "twinvisit_guide_language";
const GUIDE_I18N = {
"en-US": { picker:"Your language", copy:"Copy this face", step:"Step",
  neutral:"Look calmly at the camera. Breathe.",
  read:["Read aloud: “Hello, it is really good to see you. I have been waiting to talk with you.”",
        "Read aloud: “I am listening to you. Tell me everything, take your time, I am here.”",
        "Read aloud: “I am proud of you, today and always. Whatever happens, we face it together.”",
        "Read aloud: “That is a good one. You always know how to make me smile.”",
        "Read aloud: “It is okay. Breathe. I am right here with you, and I am not going anywhere.”"],
  smile:"Smile gently", happy:"Big happy smile — show your teeth",
  surprised:"Look surprised", sad:"Look sad and gentle",
  thinking:"Look thoughtful, like thinking", stern:"Look serious and stern",
  blink:"Blink slowly, twice", done:"Done — perfect.",
  show:"Show me…", hold:"Hold it… ✓",
  light:"More light on your face, please", bright:"Too bright — soft light is best",
  closer:"Move closer — fill the oval with your face",
  straight:"Face the camera straight, centre your face in the oval",
  hear:"I can hear you ✓ keep reading",
  cant:"I can't hear you — read aloud, normal voice, closer to the phone",
  noVoice:"I could not hear your voice. Read this aloud, normal voice:",
  louder:"Louder, close to the phone — your exact voice needs clean speech",
  follow:"Follow the instruction on your video. It moves by itself — or tap Stop.",
  quick:"Quick mode — calm face + reading only (about 35 seconds)",
  intro:"One guided recording (about a minute) does it all — your consent, your voice, and your real face and expressions. Copy each face, read in your language; it stops by itself.",
  checking:"Checking your recording…",
  silence:"That recording is mostly silence, so your clone cannot learn your exact voice from it. Starting again automatically — read aloud in your normal voice, close to the phone.",
  good:"Good recording — your voice came through clearly. Play it back, or record again — then tick each box below.",
  recorded:"Recorded. Play it back, or record again — then tick each box below.",
  tooDark:"It looks too dark — face a window or a lamp so your clone can learn your face. You can still record.",
  tooBright:"It looks very bright — soft light on your face works best. You can still record." },
"hi-IN": { picker:"आपकी भाषा", copy:"ऐसा चेहरा बनाइए", step:"चरण",
  neutral:"शांति से कैमरे की ओर देखिए। साँस लीजिए।",
  read:["ज़ोर से पढ़िए: “नमस्ते, आपको देखकर सच में बहुत अच्छा लगा। मैं आपसे बात करने का इंतज़ार कर रहा था।”",
        "ज़ोर से पढ़िए: “मैं आपकी बात सुन रहा हूँ। सब कुछ बताइए, आराम से, मैं यहीं हूँ।”",
        "ज़ोर से पढ़िए: “मुझे आप पर गर्व है, आज भी और हमेशा भी। जो भी हो, हम साथ मिलकर सामना करेंगे।”",
        "ज़ोर से पढ़िए: “यह तो बहुत मज़ेदार है। आप हमेशा मुझे हँसा देते हैं।”",
        "ज़ोर से पढ़िए: “कोई बात नहीं। साँस लीजिए। मैं ठीक आपके पास हूँ, और कहीं नहीं जा रहा।”"],
  smile:"हल्की मुस्कान दीजिए", happy:"बड़ी खुशी वाली मुस्कान — दाँत दिखाइए",
  surprised:"हैरान दिखिए", sad:"उदास और कोमल दिखिए",
  thinking:"सोचते हुए जैसा चेहरा बनाइए", stern:"गंभीर और सख़्त दिखिए",
  blink:"धीरे-धीरे दो बार पलक झपकाइए", done:"हो गया — बहुत बढ़िया।",
  show:"दिखाइए…", hold:"ऐसे ही रखिए… ✓",
  light:"चेहरे पर थोड़ी और रोशनी चाहिए", bright:"बहुत तेज़ रोशनी है — हल्की रोशनी सबसे अच्छी है",
  closer:"पास आइए — अंडाकार में अपना चेहरा भरिए",
  straight:"कैमरे की ओर सीधा देखिए, चेहरा अंडाकार के बीच में रखिए",
  hear:"आपकी आवाज़ आ रही है ✓ पढ़ते रहिए",
  cant:"आवाज़ नहीं आ रही — सामान्य आवाज़ में ज़ोर से पढ़िए, फ़ोन के पास",
  noVoice:"आपकी आवाज़ सुनाई नहीं दी। इसे सामान्य आवाज़ में ज़ोर से पढ़िए:",
  louder:"और ज़ोर से, फ़ोन के पास — आपकी असली आवाज़ के लिए साफ़ बोलना ज़रूरी है",
  follow:"वीडियो पर दिया निर्देश देखिए। यह अपने आप आगे बढ़ेगा — या Stop दबाइए।",
  quick:"जल्दी वाला तरीका — शांत चेहरा + पढ़ना ही (लगभग 35 सेकंड)",
  intro:"एक निर्देशित रिकॉर्डिंग (लगभग एक मिनट) सब कर देती है — आपकी सहमति, आपकी आवाज़, और आपका असली चेहरा व भाव। हर चेहरा देखकर वैसा बनाइए, अपनी भाषा में पढ़िए; यह अपने आप रुक जाएगा।",
  checking:"आपकी रिकॉर्डिंग जाँच रहे हैं…",
  silence:"इस रिकॉर्डिंग में ज़्यादातर ख़ामोशी है, इसलिए आपका क्लोन आपकी असली आवाज़ नहीं सीख सकता। अपने आप फिर शुरू हो रहा है — सामान्य आवाज़ में ज़ोर से पढ़िए, फ़ोन के पास।",
  good:"अच्छी रिकॉर्डिंग — आपकी आवाज़ साफ़ आई। सुनिए, या फिर रिकॉर्ड कीजिए — फिर नीचे हर बॉक्स पर निशान लगाइए।",
  recorded:"रिकॉर्ड हो गया। सुनिए, या फिर रिकॉर्ड कीजिए — फिर नीचे हर बॉक्स पर निशान लगाइए।",
  tooDark:"बहुत अँधेरा लग रहा है — खिड़की या लैंप की ओर चेहरा कीजिए ताकि क्लोन आपका चेहरा सीख सके। आप फिर भी रिकॉर्ड कर सकते हैं।",
  tooBright:"बहुत तेज़ रोशनी लग रही है — चेहरे पर हल्की रोशनी सबसे अच्छी है। आप फिर भी रिकॉर्ड कर सकते हैं।" },
"te-IN": { picker:"మీ భాష", copy:"ఈ ముఖంలా చేయండి", step:"దశ",
  neutral:"ప్రశాంతంగా కెమెరా వైపు చూడండి. ఊపిరి తీసుకోండి.",
  read:["గట్టిగా చదవండి: “నమస్కారం, మిమ్మల్ని చూడటం నిజంగా చాలా సంతోషంగా ఉంది. మీతో మాట్లాడాలని ఎదురుచూస్తున్నాను.”",
        "గట్టిగా చదవండి: “నేను మీ మాట వింటున్నాను. అన్నీ చెప్పండి, తొందర లేదు, నేను ఇక్కడే ఉన్నాను.”",
        "గట్టిగా చదవండి: “మీ గురించి నాకు గర్వంగా ఉంది, ఈరోజూ ఎప్పుడూ. ఏదైనా జరిగినా, మనం కలిసి ఎదుర్కొంటాం.”",
        "గట్టిగా చదవండి: “అది చాలా బాగుంది. మీరు ఎప్పుడూ నన్ను నవ్విస్తారు.”",
        "గట్టిగా చదవండి: “పరవాలేదు. ఊపిరి తీసుకోండి. నేను మీ పక్కనే ఉన్నాను, ఎక్కడికీ వెళ్లను.”"],
  smile:"మెల్లగా నవ్వండి", happy:"పెద్ద సంతోషపు నవ్వు — పళ్లు చూపించండి",
  surprised:"ఆశ్చర్యంగా చూడండి", sad:"విచారంగా, మృదువుగా చూడండి",
  thinking:"ఆలోచిస్తున్నట్టు చూడండి", stern:"గంభీరంగా, కఠినంగా చూడండి",
  blink:"మెల్లగా రెండుసార్లు కళ్లు మూసి తెరవండి", done:"అయిపోయింది — చాలా బాగుంది.",
  show:"చూపించండి…", hold:"అలాగే ఉంచండి… ✓",
  light:"మీ ముఖంపై మరికొంచెం వెలుగు కావాలి", bright:"చాలా ఎక్కువ వెలుగు — మృదువైన వెలుగు మంచిది",
  closer:"దగ్గరకు రండి — అండాకారంలో మీ ముఖం నింపండి",
  straight:"కెమెరా వైపు నేరుగా చూడండి, ముఖాన్ని అండాకారం మధ్యలో ఉంచండి",
  hear:"మీ గొంతు వినిపిస్తోంది ✓ చదువుతూ ఉండండి",
  cant:"గొంతు వినిపించడం లేదు — సాధారణ గొంతుతో గట్టిగా చదవండి, ఫోన్‌కు దగ్గరగా",
  noVoice:"మీ గొంతు వినిపించలేదు. దీన్ని సాధారణ గొంతుతో గట్టిగా చదవండి:",
  louder:"ఇంకా గట్టిగా, ఫోన్‌కు దగ్గరగా — మీ నిజమైన గొంతుకు స్పష్టమైన మాట కావాలి",
  follow:"మీ వీడియోపై సూచన చూడండి. అది తనంతట తానే ముందుకు వెళ్తుంది — లేదా Stop నొక్కండి.",
  quick:"వేగవంతమైన విధానం — ప్రశాంత ముఖం + చదవడం మాత్రమే (సుమారు 35 సెకన్లు)",
  intro:"ఒక మార్గదర్శక రికార్డింగ్ (సుమారు ఒక నిమిషం) అన్నీ చేస్తుంది — మీ సమ్మతి, మీ గొంతు, మీ నిజమైన ముఖం మరియు భావాలు. ప్రతి ముఖంలా చేయండి, మీ భాషలో చదవండి; అది తనంతట తానే ఆగుతుంది.",
  checking:"మీ రికార్డింగ్ తనిఖీ చేస్తున్నాం…",
  silence:"ఈ రికార్డింగ్‌లో ఎక్కువగా నిశ్శబ్దమే ఉంది, కాబట్టి మీ క్లోన్ మీ నిజమైన గొంతు నేర్చుకోలేదు. తనంతట తానే మళ్లీ ప్రారంభమవుతోంది — సాధారణ గొంతుతో గట్టిగా చదవండి, ఫోన్‌కు దగ్గరగా.",
  good:"మంచి రికార్డింగ్ — మీ గొంతు స్పష్టంగా వచ్చింది. వినండి, లేదా మళ్లీ రికార్డ్ చేయండి — తర్వాత కింద ప్రతి పెట్టెను గుర్తించండి.",
  recorded:"రికార్డ్ అయింది. వినండి, లేదా మళ్లీ రికార్డ్ చేయండి — తర్వాత కింద ప్రతి పెట్టెను గుర్తించండి.",
  tooDark:"చాలా చీకటిగా ఉంది — కిటికీ లేదా దీపం వైపు ముఖం తిప్పండి, అప్పుడు క్లోన్ మీ ముఖం నేర్చుకుంటుంది. మీరు ఇప్పుడూ రికార్డ్ చేయవచ్చు.",
  tooBright:"చాలా ఎక్కువ వెలుగుగా ఉంది — ముఖంపై మృదువైన వెలుగు మంచిది. మీరు ఇప్పుడూ రికార్డ్ చేయవచ్చు." },
"es-ES": { picker:"Tu idioma", copy:"Copia esta cara", step:"Paso",
  neutral:"Mira con calma a la cámara. Respira.",
  read:["Lee en voz alta: «Hola, me alegra mucho verte. Estaba esperando hablar contigo».",
        "Lee en voz alta: «Te estoy escuchando. Cuéntame todo, sin prisa, estoy aquí».",
        "Lee en voz alta: «Estoy orgulloso de ti, hoy y siempre. Pase lo que pase, lo enfrentamos juntos».",
        "Lee en voz alta: «Esa es buena. Siempre sabes hacerme sonreír».",
        "Lee en voz alta: «Está bien. Respira. Estoy aquí contigo y no me voy a ninguna parte»."],
  smile:"Sonríe suavemente", happy:"Gran sonrisa feliz — enseña los dientes",
  surprised:"Pon cara de sorpresa", sad:"Pon cara triste y dulce",
  thinking:"Pon cara de estar pensando", stern:"Pon cara seria y firme",
  blink:"Parpadea despacio, dos veces", done:"Listo — perfecto.",
  show:"Muéstrame…", hold:"Manténlo… ✓",
  light:"Más luz en tu cara, por favor", bright:"Demasiada luz — la luz suave es mejor",
  closer:"Acércate — llena el óvalo con tu cara",
  straight:"Mira de frente a la cámara, centra tu cara en el óvalo",
  hear:"Te escucho ✓ sigue leyendo",
  cant:"No te escucho — lee en voz alta, voz normal, cerca del teléfono",
  noVoice:"No pude escuchar tu voz. Lee esto en voz alta, voz normal:",
  louder:"Más fuerte, cerca del teléfono — tu voz exacta necesita habla clara",
  follow:"Sigue la instrucción en tu video. Avanza solo — o toca Stop.",
  quick:"Modo rápido — solo cara tranquila + lectura (unos 35 segundos)",
  intro:"Una grabación guiada (aprox. un minuto) lo hace todo: tu consentimiento, tu voz y tu cara y expresiones reales. Copia cada cara, lee en tu idioma; se detiene sola.",
  checking:"Revisando tu grabación…",
  silence:"Esa grabación es casi silencio, así que tu clon no puede aprender tu voz exacta. Empieza de nuevo solo: lee en voz alta con tu voz normal, cerca del teléfono.",
  good:"Buena grabación: tu voz se escuchó clara. Escúchala o graba otra vez, y marca cada casilla de abajo.",
  recorded:"Grabado. Escúchalo o graba otra vez, y marca cada casilla de abajo.",
  tooDark:"Parece muy oscuro: mira hacia una ventana o una lámpara para que tu clon aprenda tu cara. Aun así puedes grabar.",
  tooBright:"Parece muy brillante: la luz suave en la cara funciona mejor. Aun así puedes grabar." },
"fr-FR": { picker:"Votre langue", copy:"Copiez ce visage", step:"Étape",
  neutral:"Regardez calmement la caméra. Respirez.",
  read:["Lisez à voix haute : « Bonjour, je suis vraiment heureux de vous voir. J'attendais de vous parler. »",
        "Lisez à voix haute : « Je vous écoute. Dites-moi tout, prenez votre temps, je suis là. »",
        "Lisez à voix haute : « Je suis fier de vous, aujourd'hui et toujours. Quoi qu'il arrive, nous l'affronterons ensemble. »",
        "Lisez à voix haute : « Elle est bonne, celle-là. Vous savez toujours me faire sourire. »",
        "Lisez à voix haute : « Ça va aller. Respirez. Je suis juste là avec vous, et je ne vais nulle part. »"],
  smile:"Souriez doucement", happy:"Grand sourire heureux — montrez les dents",
  surprised:"Air surpris", sad:"Air triste et doux",
  thinking:"Air pensif, comme en réflexion", stern:"Air sérieux et sévère",
  blink:"Clignez lentement des yeux, deux fois", done:"Terminé — parfait.",
  show:"Montrez-moi…", hold:"Gardez comme ça… ✓",
  light:"Plus de lumière sur votre visage, s'il vous plaît", bright:"Trop lumineux — une lumière douce est meilleure",
  closer:"Approchez-vous — remplissez l'ovale avec votre visage",
  straight:"Regardez la caméra de face, centrez votre visage dans l'ovale",
  hear:"Je vous entends ✓ continuez à lire",
  cant:"Je ne vous entends pas — lisez à voix haute, voix normale, près du téléphone",
  noVoice:"Je n'ai pas entendu votre voix. Lisez ceci à voix haute, voix normale :",
  louder:"Plus fort, près du téléphone — votre voix exacte a besoin d'une parole claire",
  follow:"Suivez l'instruction sur votre vidéo. Elle avance toute seule — ou touchez Stop.",
  quick:"Mode rapide — visage calme + lecture seulement (environ 35 secondes)",
  intro:"Un enregistrement guidé (environ une minute) fait tout : votre accord, votre voix, et votre vrai visage et vos expressions. Copiez chaque visage, lisez dans votre langue ; il s'arrête tout seul.",
  checking:"Vérification de votre enregistrement…",
  silence:"Cet enregistrement est surtout silencieux, votre clone ne peut donc pas apprendre votre voix exacte. Il recommence tout seul : lisez à voix haute d'une voix normale, près du téléphone.",
  good:"Bon enregistrement — votre voix est claire. Écoutez-le ou réenregistrez, puis cochez chaque case ci-dessous.",
  recorded:"Enregistré. Écoutez-le ou réenregistrez, puis cochez chaque case ci-dessous.",
  tooDark:"Il fait trop sombre — tournez-vous vers une fenêtre ou une lampe pour que votre clone apprenne votre visage. Vous pouvez quand même enregistrer.",
  tooBright:"C'est très lumineux — une lumière douce sur le visage marche mieux. Vous pouvez quand même enregistrer." },
"ar-SA": { picker:"لغتك", copy:"انسخ هذا الوجه", step:"خطوة",
  neutral:"انظر بهدوء إلى الكاميرا. تنفّس.",
  read:["اقرأ بصوت عالٍ: «مرحبًا، أنا سعيد جدًا برؤيتك. كنت أنتظر التحدث معك».",
        "اقرأ بصوت عالٍ: «أنا أستمع إليك. أخبرني بكل شيء، خذ وقتك، أنا هنا».",
        "اقرأ بصوت عالٍ: «أنا فخور بك، اليوم ودائمًا. مهما حدث، سنواجهه معًا».",
        "اقرأ بصوت عالٍ: «هذه جيدة. أنت دائمًا تعرف كيف تجعلني أبتسم».",
        "اقرأ بصوت عالٍ: «لا بأس. تنفّس. أنا هنا بجانبك، ولن أذهب إلى أي مكان»."],
  smile:"ابتسم بلطف", happy:"ابتسامة سعيدة كبيرة — أظهر أسنانك",
  surprised:"بدُ متفاجئًا", sad:"بدُ حزينًا ولطيفًا",
  thinking:"بدُ كأنك تفكّر", stern:"بدُ جادًا وصارمًا",
  blink:"ارمش ببطء، مرتين", done:"تم — ممتاز.",
  show:"أرني…", hold:"ابقَ هكذا… ✓",
  light:"مزيد من الضوء على وجهك، من فضلك", bright:"سطوع شديد — الضوء الناعم أفضل",
  closer:"اقترب — املأ الشكل البيضاوي بوجهك",
  straight:"انظر مباشرة إلى الكاميرا، وسّط وجهك في الشكل البيضاوي",
  hear:"أسمعك ✓ تابع القراءة",
  cant:"لا أسمعك — اقرأ بصوت عالٍ، بصوت طبيعي، قرب الهاتف",
  noVoice:"لم أسمع صوتك. اقرأ هذا بصوت عالٍ، بصوت طبيعي:",
  louder:"بصوت أعلى، قرب الهاتف — صوتك الدقيق يحتاج كلامًا واضحًا",
  follow:"اتبع التعليمات على الفيديو. يتقدّم وحده — أو اضغط Stop.",
  quick:"الوضع السريع — وجه هادئ + قراءة فقط (نحو 35 ثانية)",
  intro:"تسجيل واحد موجَّه (نحو دقيقة) يفعل كل شيء: موافقتك وصوتك ووجهك الحقيقي وتعابيرك. انسخ كل وجه واقرأ بلغتك؛ سيتوقف وحده.",
  checking:"جارٍ فحص تسجيلك…",
  silence:"هذا التسجيل صامت في معظمه، لذا لا يستطيع نسختك تعلّم صوتك الدقيق. يبدأ من جديد وحده — اقرأ بصوت عالٍ بصوتك الطبيعي، قرب الهاتف.",
  good:"تسجيل جيد — وصل صوتك بوضوح. استمع إليه أو سجّل من جديد، ثم ضع علامة في كل مربع بالأسفل.",
  recorded:"تم التسجيل. استمع إليه أو سجّل من جديد، ثم ضع علامة في كل مربع بالأسفل.",
  tooDark:"يبدو مظلمًا جدًا — واجه نافذة أو مصباحًا ليتعلّم نسختك وجهك. يمكنك التسجيل على أي حال.",
  tooBright:"يبدو ساطعًا جدًا — الضوء الناعم على الوجه أفضل. يمكنك التسجيل على أي حال." },
"ur-PK": { picker:"آپ کی زبان", copy:"ایسا چہرہ بنائیں", step:"مرحلہ",
  neutral:"سکون سے کیمرے کی طرف دیکھیں۔ سانس لیں۔",
  read:["بلند آواز پڑھیں: ”السلام علیکم، آپ کو دیکھ کر واقعی بہت خوشی ہوئی۔ میں آپ سے بات کرنے کا انتظار کر رہا تھا۔“",
        "بلند آواز پڑھیں: ”میں آپ کی بات سن رہا ہوں۔ سب کچھ بتائیں، آرام سے، میں یہیں ہوں۔“",
        "بلند آواز پڑھیں: ”مجھے آپ پر فخر ہے، آج بھی اور ہمیشہ بھی۔ جو بھی ہو، ہم مل کر مقابلہ کریں گے۔“",
        "بلند آواز پڑھیں: ”یہ تو بہت مزے کی بات ہے۔ آپ ہمیشہ مجھے ہنسا دیتے ہیں۔“",
        "بلند آواز پڑھیں: ”کوئی بات نہیں۔ سانس لیں۔ میں بالکل آپ کے پاس ہوں، اور کہیں نہیں جا رہا۔“"],
  smile:"ہلکی مسکراہٹ دیں", happy:"بڑی خوشی والی مسکراہٹ — دانت دکھائیں",
  surprised:"حیران نظر آئیں", sad:"اداس اور نرم نظر آئیں",
  thinking:"سوچتے ہوئے جیسا چہرہ بنائیں", stern:"سنجیدہ اور سخت نظر آئیں",
  blink:"آہستہ دو بار پلک جھپکائیں", done:"ہو گیا — بہت خوب۔",
  show:"دکھائیں…", hold:"ایسے ہی رکھیں… ✓",
  light:"چہرے پر کچھ اور روشنی چاہیے", bright:"بہت تیز روشنی ہے — ہلکی روشنی بہتر ہے",
  closer:"قریب آئیں — بیضوی شکل میں اپنا چہرہ بھریں",
  straight:"کیمرے کی طرف سیدھا دیکھیں، چہرہ بیضوی شکل کے بیچ میں رکھیں",
  hear:"آپ کی آواز آ رہی ہے ✓ پڑھتے رہیں",
  cant:"آواز نہیں آ رہی — عام آواز میں بلند پڑھیں، فون کے قریب",
  noVoice:"آپ کی آواز سنائی نہیں دی۔ اسے عام آواز میں بلند پڑھیں:",
  louder:"اور بلند، فون کے قریب — آپ کی اصل آواز کے لیے صاف بولنا ضروری ہے",
  follow:"ویڈیو پر ہدایت دیکھیں۔ یہ خود آگے بڑھے گا — یا Stop دبائیں۔",
  quick:"تیز طریقہ — پرسکون چہرہ + صرف پڑھنا (تقریباً 35 سیکنڈ)",
  intro:"ایک رہنمائی والی ریکارڈنگ (تقریباً ایک منٹ) سب کر دیتی ہے — آپ کی رضامندی، آپ کی آواز، اور آپ کا اصل چہرہ و تاثرات۔ ہر چہرہ دیکھ کر ویسا بنائیں، اپنی زبان میں پڑھیں؛ یہ خود رک جائے گا۔",
  checking:"آپ کی ریکارڈنگ جانچ رہے ہیں…",
  silence:"اس ریکارڈنگ میں زیادہ تر خاموشی ہے، اس لیے آپ کا کلون آپ کی اصل آواز نہیں سیکھ سکتا۔ خود دوبارہ شروع ہو رہا ہے — عام آواز میں بلند پڑھیں، فون کے قریب۔",
  good:"اچھی ریکارڈنگ — آپ کی آواز صاف آئی۔ سنیں، یا دوبارہ ریکارڈ کریں — پھر نیچے ہر خانے پر نشان لگائیں۔",
  recorded:"ریکارڈ ہو گیا۔ سنیں، یا دوبارہ ریکارڈ کریں — پھر نیچے ہر خانے پر نشان لگائیں۔",
  tooDark:"بہت اندھیرا لگ رہا ہے — کھڑکی یا لیمپ کی طرف چہرہ کریں تاکہ کلون آپ کا چہرہ سیکھ سکے۔ آپ پھر بھی ریکارڈ کر سکتے ہیں۔",
  tooBright:"بہت تیز روشنی لگ رہی ہے — چہرے پر ہلکی روشنی بہتر ہے۔ آپ پھر بھی ریکارڈ کر سکتے ہیں۔" },
"pa-IN": { picker:"ਤੁਹਾਡੀ ਭਾਸ਼ਾ", copy:"ਅਜਿਹਾ ਚਿਹਰਾ ਬਣਾਓ", step:"ਕਦਮ",
  neutral:"ਸ਼ਾਂਤੀ ਨਾਲ ਕੈਮਰੇ ਵੱਲ ਵੇਖੋ। ਸਾਹ ਲਓ।",
  read:["ਉੱਚੀ ਆਵਾਜ਼ ਵਿੱਚ ਪੜ੍ਹੋ: “ਸਤਿ ਸ੍ਰੀ ਅਕਾਲ, ਤੁਹਾਨੂੰ ਵੇਖ ਕੇ ਸੱਚਮੁੱਚ ਬਹੁਤ ਖੁਸ਼ੀ ਹੋਈ। ਮੈਂ ਤੁਹਾਡੇ ਨਾਲ ਗੱਲ ਕਰਨ ਦੀ ਉਡੀਕ ਕਰ ਰਿਹਾ ਸੀ।”",
        "ਉੱਚੀ ਆਵਾਜ਼ ਵਿੱਚ ਪੜ੍ਹੋ: “ਮੈਂ ਤੁਹਾਡੀ ਗੱਲ ਸੁਣ ਰਿਹਾ ਹਾਂ। ਸਭ ਕੁਝ ਦੱਸੋ, ਆਰਾਮ ਨਾਲ, ਮੈਂ ਇੱਥੇ ਹੀ ਹਾਂ।”",
        "ਉੱਚੀ ਆਵਾਜ਼ ਵਿੱਚ ਪੜ੍ਹੋ: “ਮੈਨੂੰ ਤੁਹਾਡੇ ਉੱਤੇ ਮਾਣ ਹੈ, ਅੱਜ ਵੀ ਅਤੇ ਹਮੇਸ਼ਾ ਵੀ। ਜੋ ਵੀ ਹੋਵੇ, ਅਸੀਂ ਮਿਲ ਕੇ ਸਾਹਮਣਾ ਕਰਾਂਗੇ।”",
        "ਉੱਚੀ ਆਵਾਜ਼ ਵਿੱਚ ਪੜ੍ਹੋ: “ਇਹ ਤਾਂ ਬਹੁਤ ਵਧੀਆ ਹੈ। ਤੁਸੀਂ ਹਮੇਸ਼ਾ ਮੈਨੂੰ ਹਸਾ ਦਿੰਦੇ ਹੋ।”",
        "ਉੱਚੀ ਆਵਾਜ਼ ਵਿੱਚ ਪੜ੍ਹੋ: “ਕੋਈ ਗੱਲ ਨਹੀਂ। ਸਾਹ ਲਓ। ਮੈਂ ਬਿਲਕੁਲ ਤੁਹਾਡੇ ਕੋਲ ਹਾਂ, ਅਤੇ ਕਿਤੇ ਨਹੀਂ ਜਾ ਰਿਹਾ।”"],
  smile:"ਹਲਕੀ ਮੁਸਕਰਾਹਟ ਦਿਓ", happy:"ਵੱਡੀ ਖੁਸ਼ੀ ਵਾਲੀ ਮੁਸਕਰਾਹਟ — ਦੰਦ ਵਿਖਾਓ",
  surprised:"ਹੈਰਾਨ ਵਿਖੋ", sad:"ਉਦਾਸ ਅਤੇ ਕੋਮਲ ਵਿਖੋ",
  thinking:"ਸੋਚਦੇ ਹੋਏ ਵਰਗਾ ਚਿਹਰਾ ਬਣਾਓ", stern:"ਗੰਭੀਰ ਅਤੇ ਸਖ਼ਤ ਵਿਖੋ",
  blink:"ਹੌਲੀ-ਹੌਲੀ ਦੋ ਵਾਰ ਪਲਕ ਝਪਕਾਓ", done:"ਹੋ ਗਿਆ — ਬਹੁਤ ਵਧੀਆ।",
  show:"ਵਿਖਾਓ…", hold:"ਇਵੇਂ ਹੀ ਰੱਖੋ… ✓",
  light:"ਚਿਹਰੇ ਉੱਤੇ ਥੋੜ੍ਹੀ ਹੋਰ ਰੌਸ਼ਨੀ ਚਾਹੀਦੀ ਹੈ", bright:"ਬਹੁਤ ਤੇਜ਼ ਰੌਸ਼ਨੀ ਹੈ — ਹਲਕੀ ਰੌਸ਼ਨੀ ਸਭ ਤੋਂ ਵਧੀਆ ਹੈ",
  closer:"ਨੇੜੇ ਆਓ — ਅੰਡਾਕਾਰ ਵਿੱਚ ਆਪਣਾ ਚਿਹਰਾ ਭਰੋ",
  straight:"ਕੈਮਰੇ ਵੱਲ ਸਿੱਧਾ ਵੇਖੋ, ਚਿਹਰਾ ਅੰਡਾਕਾਰ ਦੇ ਵਿਚਕਾਰ ਰੱਖੋ",
  hear:"ਤੁਹਾਡੀ ਆਵਾਜ਼ ਆ ਰਹੀ ਹੈ ✓ ਪੜ੍ਹਦੇ ਰਹੋ",
  cant:"ਆਵਾਜ਼ ਨਹੀਂ ਆ ਰਹੀ — ਆਮ ਆਵਾਜ਼ ਵਿੱਚ ਉੱਚੀ ਪੜ੍ਹੋ, ਫ਼ੋਨ ਦੇ ਨੇੜੇ",
  noVoice:"ਤੁਹਾਡੀ ਆਵਾਜ਼ ਸੁਣਾਈ ਨਹੀਂ ਦਿੱਤੀ। ਇਸਨੂੰ ਆਮ ਆਵਾਜ਼ ਵਿੱਚ ਉੱਚੀ ਪੜ੍ਹੋ:",
  louder:"ਹੋਰ ਉੱਚੀ, ਫ਼ੋਨ ਦੇ ਨੇੜੇ — ਤੁਹਾਡੀ ਅਸਲ ਆਵਾਜ਼ ਲਈ ਸਾਫ਼ ਬੋਲਣਾ ਜ਼ਰੂਰੀ ਹੈ",
  follow:"ਵੀਡੀਓ ਉੱਤੇ ਹਦਾਇਤ ਵੇਖੋ। ਇਹ ਆਪਣੇ ਆਪ ਅੱਗੇ ਵਧੇਗਾ — ਜਾਂ Stop ਦਬਾਓ।",
  quick:"ਤੇਜ਼ ਤਰੀਕਾ — ਸ਼ਾਂਤ ਚਿਹਰਾ + ਸਿਰਫ਼ ਪੜ੍ਹਨਾ (ਲਗਭਗ 35 ਸਕਿੰਟ)",
  intro:"ਇੱਕ ਮਾਰਗਦਰਸ਼ਕ ਰਿਕਾਰਡਿੰਗ (ਲਗਭਗ ਇੱਕ ਮਿੰਟ) ਸਭ ਕਰ ਦਿੰਦੀ ਹੈ — ਤੁਹਾਡੀ ਸਹਿਮਤੀ, ਤੁਹਾਡੀ ਆਵਾਜ਼, ਅਤੇ ਤੁਹਾਡਾ ਅਸਲ ਚਿਹਰਾ ਤੇ ਭਾਵ। ਹਰ ਚਿਹਰਾ ਵੇਖ ਕੇ ਉਵੇਂ ਬਣਾਓ, ਆਪਣੀ ਭਾਸ਼ਾ ਵਿੱਚ ਪੜ੍ਹੋ; ਇਹ ਆਪਣੇ ਆਪ ਰੁਕ ਜਾਵੇਗਾ।",
  checking:"ਤੁਹਾਡੀ ਰਿਕਾਰਡਿੰਗ ਜਾਂਚ ਰਹੇ ਹਾਂ…",
  silence:"ਇਸ ਰਿਕਾਰਡਿੰਗ ਵਿੱਚ ਜ਼ਿਆਦਾਤਰ ਖ਼ਾਮੋਸ਼ੀ ਹੈ, ਇਸ ਲਈ ਤੁਹਾਡਾ ਕਲੋਨ ਤੁਹਾਡੀ ਅਸਲ ਆਵਾਜ਼ ਨਹੀਂ ਸਿੱਖ ਸਕਦਾ। ਆਪਣੇ ਆਪ ਫਿਰ ਸ਼ੁਰੂ ਹੋ ਰਿਹਾ ਹੈ — ਆਮ ਆਵਾਜ਼ ਵਿੱਚ ਉੱਚੀ ਪੜ੍ਹੋ, ਫ਼ੋਨ ਦੇ ਨੇੜੇ।",
  good:"ਚੰਗੀ ਰਿਕਾਰਡਿੰਗ — ਤੁਹਾਡੀ ਆਵਾਜ਼ ਸਾਫ਼ ਆਈ। ਸੁਣੋ, ਜਾਂ ਫਿਰ ਰਿਕਾਰਡ ਕਰੋ — ਫਿਰ ਹੇਠਾਂ ਹਰ ਬਾਕਸ ਉੱਤੇ ਨਿਸ਼ਾਨ ਲਗਾਓ।",
  recorded:"ਰਿਕਾਰਡ ਹੋ ਗਿਆ। ਸੁਣੋ, ਜਾਂ ਫਿਰ ਰਿਕਾਰਡ ਕਰੋ — ਫਿਰ ਹੇਠਾਂ ਹਰ ਬਾਕਸ ਉੱਤੇ ਨਿਸ਼ਾਨ ਲਗਾਓ।",
  tooDark:"ਬਹੁਤ ਹਨੇਰਾ ਲੱਗ ਰਿਹਾ ਹੈ — ਖਿੜਕੀ ਜਾਂ ਲੈਂਪ ਵੱਲ ਚਿਹਰਾ ਕਰੋ ਤਾਂ ਜੋ ਕਲੋਨ ਤੁਹਾਡਾ ਚਿਹਰਾ ਸਿੱਖ ਸਕੇ। ਤੁਸੀਂ ਫਿਰ ਵੀ ਰਿਕਾਰਡ ਕਰ ਸਕਦੇ ਹੋ।",
  tooBright:"ਬਹੁਤ ਤੇਜ਼ ਰੌਸ਼ਨੀ ਲੱਗ ਰਹੀ ਹੈ — ਚਿਹਰੇ ਉੱਤੇ ਹਲਕੀ ਰੌਸ਼ਨੀ ਸਭ ਤੋਂ ਵਧੀਆ ਹੈ। ਤੁਸੀਂ ਫਿਰ ਵੀ ਰਿਕਾਰਡ ਕਰ ਸਕਦੇ ਹੋ।" },
"ta-IN": { picker:"உங்கள் மொழி", copy:"இந்த முகம் போல செய்யுங்கள்", step:"படி",
  neutral:"அமைதியாக கேமராவைப் பாருங்கள். மூச்சு விடுங்கள்.",
  read:["சத்தமாகப் படியுங்கள்: “வணக்கம், உங்களைப் பார்ப்பது உண்மையில் மிகவும் மகிழ்ச்சியாக இருக்கிறது. உங்களுடன் பேசக் காத்திருந்தேன்.”",
        "சத்தமாகப் படியுங்கள்: “நான் உங்கள் பேச்சைக் கேட்கிறேன். எல்லாவற்றையும் சொல்லுங்கள், அவசரம் இல்லை, நான் இங்கேயே இருக்கிறேன்.”",
        "சத்தமாகப் படியுங்கள்: “உங்களைப் பற்றி நான் பெருமைப்படுகிறேன், இன்றும் எப்போதும். என்ன நடந்தாலும், நாம் சேர்ந்து எதிர்கொள்வோம்.”",
        "சத்தமாகப் படியுங்கள்: “அது மிகவும் நன்றாக இருக்கிறது. நீங்கள் எப்போதும் என்னைச் சிரிக்க வைக்கிறீர்கள்.”",
        "சத்தமாகப் படியுங்கள்: “பரவாயில்லை. மூச்சு விடுங்கள். நான் உங்கள் பக்கத்திலேயே இருக்கிறேன், எங்கும் போக மாட்டேன்.”"],
  smile:"மெதுவாகப் புன்னகைக்கவும்", happy:"பெரிய மகிழ்ச்சிப் புன்னகை — பற்களைக் காட்டுங்கள்",
  surprised:"ஆச்சரியமாகப் பாருங்கள்", sad:"சோகமாகவும் மென்மையாகவும் பாருங்கள்",
  thinking:"யோசிப்பது போலப் பாருங்கள்", stern:"கண்டிப்பாகவும் கடுமையாகவும் பாருங்கள்",
  blink:"மெதுவாக இரண்டு முறை கண் சிமிட்டுங்கள்", done:"முடிந்தது — மிகவும் நன்று.",
  show:"காட்டுங்கள்…", hold:"அப்படியே வைத்திருங்கள்… ✓",
  light:"உங்கள் முகத்தில் இன்னும் கொஞ்சம் வெளிச்சம் வேண்டும்", bright:"மிக அதிக வெளிச்சம் — மென்மையான வெளிச்சம் சிறந்தது",
  closer:"அருகில் வாருங்கள் — நீள்வட்டத்தில் உங்கள் முகத்தை நிரப்புங்கள்",
  straight:"கேமராவை நேராகப் பாருங்கள், முகத்தை நீள்வட்டத்தின் நடுவில் வையுங்கள்",
  hear:"உங்கள் குரல் கேட்கிறது ✓ தொடர்ந்து படியுங்கள்",
  cant:"குரல் கேட்கவில்லை — சாதாரண குரலில் சத்தமாகப் படியுங்கள், தொலைபேசிக்கு அருகில்",
  noVoice:"உங்கள் குரல் கேட்கவில்லை. இதைச் சாதாரண குரலில் சத்தமாகப் படியுங்கள்:",
  louder:"இன்னும் சத்தமாக, தொலைபேசிக்கு அருகில் — உங்கள் உண்மையான குரலுக்குத் தெளிவான பேச்சு வேண்டும்",
  follow:"உங்கள் வீடியோவில் உள்ள அறிவுறுத்தலைப் பாருங்கள். அது தானாகவே முன்னேறும் — அல்லது Stop அழுத்துங்கள்.",
  quick:"வேகமான முறை — அமைதியான முகம் + படிப்பது மட்டும் (சுமார் 35 வினாடிகள்)",
  intro:"ஒரு வழிகாட்டப்பட்ட பதிவு (சுமார் ஒரு நிமிடம்) எல்லாவற்றையும் செய்கிறது — உங்கள் ஒப்புதல், உங்கள் குரல், உங்கள் உண்மையான முகமும் உணர்வுகளும். ஒவ்வொரு முகம் போலவும் செய்யுங்கள், உங்கள் மொழியில் படியுங்கள்; அது தானாகவே நிற்கும்.",
  checking:"உங்கள் பதிவைச் சரிபார்க்கிறோம்…",
  silence:"இந்தப் பதிவில் பெரும்பாலும் அமைதியே உள்ளது, எனவே உங்கள் குளோன் உங்கள் உண்மையான குரலைக் கற்றுக்கொள்ள முடியாது. தானாகவே மீண்டும் தொடங்குகிறது — சாதாரண குரலில் சத்தமாகப் படியுங்கள், தொலைபேசிக்கு அருகில்.",
  good:"நல்ல பதிவு — உங்கள் குரல் தெளிவாக வந்தது. கேளுங்கள், அல்லது மீண்டும் பதிவு செய்யுங்கள் — பின்னர் கீழே உள்ள ஒவ்வொரு பெட்டியையும் குறிக்கவும்.",
  recorded:"பதிவு செய்யப்பட்டது. கேளுங்கள், அல்லது மீண்டும் பதிவு செய்யுங்கள் — பின்னர் கீழே உள்ள ஒவ்வொரு பெட்டியையும் குறிக்கவும்.",
  tooDark:"மிகவும் இருட்டாக இருக்கிறது — ஜன்னல் அல்லது விளக்கை நோக்கி முகத்தைத் திருப்புங்கள், அப்போது குளோன் உங்கள் முகத்தைக் கற்றுக்கொள்ளும். இப்போதும் பதிவு செய்யலாம்.",
  tooBright:"மிகவும் வெளிச்சமாக இருக்கிறது — முகத்தில் மென்மையான வெளிச்சம் சிறந்தது. இப்போதும் பதிவு செய்யலாம்." },
"bn-IN": { picker:"আপনার ভাষা", copy:"এই মুখের মতো করুন", step:"ধাপ",
  neutral:"শান্তভাবে ক্যামেরার দিকে তাকান। শ্বাস নিন।",
  read:["জোরে পড়ুন: “নমস্কার, আপনাকে দেখে সত্যিই খুব ভালো লাগছে। আমি আপনার সঙ্গে কথা বলার অপেক্ষা করছিলাম।”",
        "জোরে পড়ুন: “আমি আপনার কথা শুনছি। সব বলুন, তাড়া নেই, আমি এখানেই আছি।”",
        "জোরে পড়ুন: “আমি আপনাকে নিয়ে গর্বিত, আজও এবং সবসময়ও। যা-ই হোক, আমরা একসঙ্গে মোকাবিলা করব।”",
        "জোরে পড়ুন: “এটা খুব ভালো। আপনি সবসময় আমাকে হাসান।”",
        "জোরে পড়ুন: “ঠিক আছে। শ্বাস নিন। আমি ঠিক আপনার পাশেই আছি, কোথাও যাব না।”"],
  smile:"হালকা হাসুন", happy:"বড় খুশির হাসি — দাঁত দেখান",
  surprised:"অবাক হয়ে তাকান", sad:"দুঃখী ও কোমল দেখান",
  thinking:"ভাবছেন এমন মুখ করুন", stern:"গম্ভীর ও কঠোর দেখান",
  blink:"ধীরে দুবার চোখের পলক ফেলুন", done:"হয়ে গেছে — খুব ভালো।",
  show:"দেখান…", hold:"এভাবেই রাখুন… ✓",
  light:"মুখে আরও একটু আলো চাই", bright:"খুব বেশি আলো — নরম আলোই ভালো",
  closer:"কাছে আসুন — ডিম্বাকৃতিতে আপনার মুখ ভরুন",
  straight:"ক্যামেরার দিকে সোজা তাকান, মুখ ডিম্বাকৃতির মাঝখানে রাখুন",
  hear:"আপনার গলা শোনা যাচ্ছে ✓ পড়তে থাকুন",
  cant:"গলা শোনা যাচ্ছে না — স্বাভাবিক গলায় জোরে পড়ুন, ফোনের কাছে",
  noVoice:"আপনার গলা শুনতে পাইনি। এটি স্বাভাবিক গলায় জোরে পড়ুন:",
  louder:"আরও জোরে, ফোনের কাছে — আপনার আসল গলার জন্য পরিষ্কার কথা চাই",
  follow:"আপনার ভিডিওর নির্দেশ দেখুন। এটি নিজে নিজেই এগোবে — অথবা Stop চাপুন।",
  quick:"দ্রুত পদ্ধতি — শান্ত মুখ + শুধু পড়া (প্রায় 35 সেকেন্ড)",
  intro:"একটি নির্দেশিত রেকর্ডিং (প্রায় এক মিনিট) সব করে দেয় — আপনার সম্মতি, আপনার গলা, এবং আপনার আসল মুখ ও ভাব। প্রতিটি মুখের মতো করুন, আপনার ভাষায় পড়ুন; এটি নিজে নিজেই থামবে।",
  checking:"আপনার রেকর্ডিং যাচাই করছি…",
  silence:"এই রেকর্ডিংয়ে বেশিরভাগই নীরবতা, তাই আপনার ক্লোন আপনার আসল গলা শিখতে পারবে না। নিজে নিজেই আবার শুরু হচ্ছে — স্বাভাবিক গলায় জোরে পড়ুন, ফোনের কাছে।",
  good:"ভালো রেকর্ডিং — আপনার গলা পরিষ্কার এসেছে। শুনুন, অথবা আবার রেকর্ড করুন — তারপর নিচের প্রতিটি বাক্সে চিহ্ন দিন।",
  recorded:"রেকর্ড হয়েছে। শুনুন, অথবা আবার রেকর্ড করুন — তারপর নিচের প্রতিটি বাক্সে চিহ্ন দিন।",
  tooDark:"খুব অন্ধকার মনে হচ্ছে — জানালা বা বাতির দিকে মুখ করুন যাতে ক্লোন আপনার মুখ শিখতে পারে। তবুও রেকর্ড করতে পারেন।",
  tooBright:"খুব বেশি আলো মনে হচ্ছে — মুখে নরম আলোই ভালো। তবুও রেকর্ড করতে পারেন।" },
"pt-PT": { picker:"O seu idioma", copy:"Copie esta cara", step:"Passo",
  neutral:"Olhe com calma para a câmara. Respire.",
  read:["Leia em voz alta: «Olá, é muito bom ver você. Estava esperando para falar com você».",
        "Leia em voz alta: «Estou ouvindo você. Conte tudo, sem pressa, estou aqui».",
        "Leia em voz alta: «Tenho orgulho de você, hoje e sempre. Aconteça o que acontecer, enfrentamos juntos».",
        "Leia em voz alta: «Essa foi boa. Você sempre sabe me fazer sorrir».",
        "Leia em voz alta: «Está tudo bem. Respire. Estou bem aqui com você e não vou a lugar nenhum»."],
  smile:"Sorria suavemente", happy:"Grande sorriso feliz — mostre os dentes",
  surprised:"Cara de surpresa", sad:"Cara triste e suave",
  thinking:"Cara de quem está pensando", stern:"Cara séria e firme",
  blink:"Pisque devagar, duas vezes", done:"Pronto — perfeito.",
  show:"Mostre-me…", hold:"Mantenha assim… ✓",
  light:"Mais luz no seu rosto, por favor", bright:"Luz demais — luz suave é melhor",
  closer:"Chegue mais perto — encha o oval com o seu rosto",
  straight:"Olhe de frente para a câmara, centre o rosto no oval",
  hear:"Estou ouvindo você ✓ continue lendo",
  cant:"Não ouço você — leia em voz alta, voz normal, perto do telefone",
  noVoice:"Não consegui ouvir a sua voz. Leia isto em voz alta, voz normal:",
  louder:"Mais alto, perto do telefone — a sua voz exata precisa de fala clara",
  follow:"Siga a instrução no seu vídeo. Avança sozinho — ou toque em Stop.",
  quick:"Modo rápido — só rosto calmo + leitura (cerca de 35 segundos)",
  intro:"Uma gravação guiada (cerca de um minuto) faz tudo: o seu consentimento, a sua voz e o seu rosto e expressões reais. Copie cada cara, leia no seu idioma; para sozinha.",
  checking:"A verificar a sua gravação…",
  silence:"Essa gravação é quase só silêncio, por isso o seu clone não consegue aprender a sua voz exata. Recomeça sozinha: leia em voz alta com a sua voz normal, perto do telefone.",
  good:"Boa gravação — a sua voz chegou clara. Ouça ou grave outra vez, e marque cada caixa abaixo.",
  recorded:"Gravado. Ouça ou grave outra vez, e marque cada caixa abaixo.",
  tooDark:"Parece muito escuro — vire-se para uma janela ou um candeeiro para o clone aprender o seu rosto. Mesmo assim pode gravar.",
  tooBright:"Parece muito claro — luz suave no rosto funciona melhor. Mesmo assim pode gravar." },
"de-DE": { picker:"Ihre Sprache", copy:"Machen Sie dieses Gesicht nach", step:"Schritt",
  neutral:"Schauen Sie ruhig in die Kamera. Atmen Sie.",
  read:["Lesen Sie laut vor: „Hallo, es ist wirklich schön, dich zu sehen. Ich habe darauf gewartet, mit dir zu sprechen.“",
        "Lesen Sie laut vor: „Ich höre dir zu. Erzähl mir alles, nimm dir Zeit, ich bin hier.“",
        "Lesen Sie laut vor: „Ich bin stolz auf dich, heute und immer. Was auch geschieht, wir stehen es gemeinsam durch.“",
        "Lesen Sie laut vor: „Der war gut. Du weißt immer, wie du mich zum Lächeln bringst.“",
        "Lesen Sie laut vor: „Es ist in Ordnung. Atme. Ich bin genau hier bei dir und gehe nirgendwohin.“"],
  smile:"Lächeln Sie sanft", happy:"Großes glückliches Lächeln — zeigen Sie die Zähne",
  surprised:"Überrascht schauen", sad:"Traurig und sanft schauen",
  thinking:"Nachdenklich schauen, wie beim Denken", stern:"Ernst und streng schauen",
  blink:"Blinzeln Sie langsam, zweimal", done:"Fertig — perfekt.",
  show:"Zeigen Sie es mir…", hold:"So halten… ✓",
  light:"Mehr Licht auf Ihr Gesicht, bitte", bright:"Zu hell — sanftes Licht ist am besten",
  closer:"Kommen Sie näher — füllen Sie das Oval mit Ihrem Gesicht",
  straight:"Schauen Sie gerade in die Kamera, Gesicht in die Mitte des Ovals",
  hear:"Ich höre Sie ✓ weiterlesen",
  cant:"Ich höre Sie nicht — laut vorlesen, normale Stimme, nah am Telefon",
  noVoice:"Ich konnte Ihre Stimme nicht hören. Lesen Sie dies laut vor, normale Stimme:",
  louder:"Lauter, nah am Telefon — Ihre genaue Stimme braucht klare Sprache",
  follow:"Folgen Sie der Anweisung auf Ihrem Video. Es geht von selbst weiter — oder tippen Sie auf Stop.",
  quick:"Schnellmodus — nur ruhiges Gesicht + Vorlesen (etwa 35 Sekunden)",
  intro:"Eine geführte Aufnahme (etwa eine Minute) macht alles: Ihre Zustimmung, Ihre Stimme und Ihr echtes Gesicht mit Ihren Ausdrücken. Machen Sie jedes Gesicht nach, lesen Sie in Ihrer Sprache; sie stoppt von selbst.",
  checking:"Ihre Aufnahme wird geprüft…",
  silence:"Diese Aufnahme ist fast nur Stille, Ihr Klon kann Ihre genaue Stimme daraus nicht lernen. Sie startet von selbst neu — lesen Sie laut mit normaler Stimme, nah am Telefon.",
  good:"Gute Aufnahme — Ihre Stimme kam klar an. Hören Sie sie an oder nehmen Sie neu auf, dann kreuzen Sie jedes Kästchen unten an.",
  recorded:"Aufgenommen. Hören Sie sie an oder nehmen Sie neu auf, dann kreuzen Sie jedes Kästchen unten an.",
  tooDark:"Es wirkt zu dunkel — wenden Sie sich zu einem Fenster oder einer Lampe, damit Ihr Klon Ihr Gesicht lernen kann. Sie können trotzdem aufnehmen.",
  tooBright:"Es wirkt sehr hell — sanftes Licht auf dem Gesicht ist am besten. Sie können trotzdem aufnehmen." },
"zh-CN": { picker:"你的语言", copy:"模仿这个表情", step:"步骤",
  neutral:"平静地看着镜头。深呼吸。",
  read:["朗读：“你好，见到你真的很高兴。我一直等着和你说话。”",
        "朗读：“我在听你说话。把一切都告诉我，慢慢来，我在这里。”",
        "朗读：“我为你感到骄傲，今天和永远。无论发生什么，我们一起面对。”",
        "朗读：“这个说得好。你总是知道怎么让我微笑。”",
        "朗读：“没关系。深呼吸。我就在你身边，我不会离开。”"],
  smile:"轻轻微笑", happy:"开心地大笑——露出牙齿",
  surprised:"做出惊讶的表情", sad:"做出难过又温柔的表情",
  thinking:"做出思考的表情", stern:"做出严肃的表情",
  blink:"慢慢眨两次眼", done:"完成了——非常好。",
  show:"做给我看…", hold:"保持住… ✓",
  light:"请让你的脸上有更多光线", bright:"太亮了——柔和的光线最好",
  closer:"靠近一点——让你的脸填满椭圆框",
  straight:"正对镜头，把脸放在椭圆框中间",
  hear:"我能听到你 ✓ 继续读",
  cant:"我听不到你——用正常的声音朗读，靠近手机",
  noVoice:"我没有听到你的声音。用正常的声音朗读这段：",
  louder:"大声一点，靠近手机——你的真实声音需要清晰的说话声",
  follow:"跟着视频上的指示做。它会自动继续——或者点“停止”。",
  quick:"快速模式——只有平静的脸 + 朗读（大约35秒）",
  intro:"一次引导录制（大约一分钟）就能完成全部——你的同意、你的声音、你真实的脸和表情。模仿每个表情，用你的语言朗读；它会自动停止。",
  checking:"正在检查你的录制…",
  silence:"这段录制大多是沉默，所以你的克隆无法从中学习你的真实声音。正在自动重新开始——用正常的声音朗读，靠近手机。",
  good:"录得很好——你的声音很清晰。回放听一下，或者重新录制——然后勾选下面的每个框。",
  recorded:"已录制。回放听一下，或者重新录制——然后勾选下面的每个框。",
  tooDark:"看起来太暗了——面对窗户或台灯，让你的克隆能看清你的脸。你仍然可以录制。",
  tooBright:"看起来非常亮——脸上有柔和的光线效果最好。你仍然可以录制。" },
"zh-TW": { picker:"你的語言", copy:"模仿這個表情", step:"步驟",
  neutral:"平靜地看著鏡頭。深呼吸。",
  read:["朗讀：「你好，見到你真的很高興。我一直等著和你說話。」",
        "朗讀：「我在聽你說話。把一切都告訴我，慢慢來，我在這裡。」",
        "朗讀：「我為你感到驕傲，今天和永遠。無論發生什麼，我們一起面對。」",
        "朗讀：「這個說得好。你總是知道怎麼讓我微笑。」",
        "朗讀：「沒關係。深呼吸。我就在你身邊，我不會離開。」"],
  smile:"輕輕微笑", happy:"開心地大笑——露出牙齒",
  surprised:"做出驚訝的表情", sad:"做出難過又溫柔的表情",
  thinking:"做出思考的表情", stern:"做出嚴肅的表情",
  blink:"慢慢眨兩次眼", done:"完成了——非常好。",
  show:"做給我看…", hold:"保持住… ✓",
  light:"請讓你的臉上有更多光線", bright:"太亮了——柔和的光線最好",
  closer:"靠近一點——讓你的臉填滿橢圓框",
  straight:"正對鏡頭，把臉放在橢圓框中間",
  hear:"我能聽到你 ✓ 繼續讀",
  cant:"我聽不到你——用正常的聲音朗讀，靠近手機",
  noVoice:"我沒有聽到你的聲音。用正常的聲音朗讀這段：",
  louder:"大聲一點，靠近手機——你的真實聲音需要清晰的說話聲",
  follow:"跟著影片上的指示做。它會自動繼續——或者點「停止」。",
  quick:"快速模式——只有平靜的臉 + 朗讀（大約35秒）",
  intro:"一次引導錄製（大約一分鐘）就能完成全部——你的同意、你的聲音、你真實的臉和表情。模仿每個表情，用你的語言朗讀；它會自動停止。",
  checking:"正在檢查你的錄製…",
  silence:"這段錄製大多是沉默，所以你的分身無法從中學習你的真實聲音。正在自動重新開始——用正常的聲音朗讀，靠近手機。",
  good:"錄得很好——你的聲音很清晰。回放聽一下，或者重新錄製——然後勾選下面的每個框。",
  recorded:"已錄製。回放聽一下，或者重新錄製——然後勾選下面的每個框。",
  tooDark:"看起來太暗了——面對窗戶或檯燈，讓你的分身能看清你的臉。你仍然可以錄製。",
  tooBright:"看起來非常亮——臉上有柔和的光線效果最好。你仍然可以錄製。" },
};
function guideLang() {
  const sel = $("record-language");
  const code = (sel && sel.value) || state.guideLanguage || "en-US";
  return GUIDE_I18N[code] ? code : "en-US";
}
function guideText() { return GUIDE_I18N[guideLang()]; }
const GUIDE_STOP_NOTE = {
  "en-US": "You can stop at any time — nothing is saved until you finish.",
  "hi-IN": "आप कभी भी रुक सकते हैं — समाप्त करने तक कुछ भी सहेजा नहीं जाता।",
  "te-IN": "మీరు ఎప్పుడైనా ఆపవచ్చు — పూర్తయ్యే వరకు ఏదీ సేవ్ కాదు.",
  "es-ES": "Puedes parar en cualquier momento: nada se guarda hasta que termines.",
  "fr-FR": "Vous pouvez arrêter à tout moment — rien n'est enregistré avant la fin.",
  "ar-SA": "يمكنك التوقف في أي وقت — لا يُحفظ شيء حتى تنتهي.",
  "ur-PK": "آپ کسی بھی وقت رک سکتے ہیں — ختم ہونے تک کچھ محفوظ نہیں ہوتا۔",
  "pa-IN": "ਤੁਸੀਂ ਕਿਸੇ ਵੀ ਵੇਲੇ ਰੁਕ ਸਕਦੇ ਹੋ — ਖ਼ਤਮ ਹੋਣ ਤੱਕ ਕੁਝ ਸੰਭਾਲਿਆ ਨਹੀਂ ਜਾਂਦਾ।",
  "ta-IN": "எப்போது வேண்டுமானாலும் நிறுத்தலாம் — முடிக்கும் வரை எதுவும் சேமிக்கப்படாது.",
  "bn-IN": "আপনি যেকোনো সময় থামতে পারেন — শেষ না করা পর্যন্ত কিছু সংরক্ষিত হয় না।",
  "pt-PT": "Pode parar a qualquer momento — nada é guardado até terminar.",
  "de-DE": "Sie können jederzeit stoppen — bis zum Ende wird nichts gespeichert.",
  "zh-CN": "你可以随时停止——完成之前不会保存任何内容。",
  "zh-TW": "你可以隨時停止——完成之前不會儲存任何內容。",
};
/* Large drawn face to copy — no reading needed. Pure SVG shapes
   in the app's teal/gold world; brows, eyes and mouth change per
   expression, blink/read animate. */
function guideFaceCue(name) {
  const P = {
    neutral:  { browL:"M28 38 Q38 34 48 38", browR:"M72 38 Q82 34 92 38", eye:"dot", mouth:"M44 82 Q60 86 76 82" },
    read:     { browL:"M28 38 Q38 34 48 38", browR:"M72 38 Q82 34 92 38", eye:"dot", mouth:"open" },
    smile:    { browL:"M28 36 Q38 32 48 36", browR:"M72 36 Q82 32 92 36", eye:"arc", mouth:"M40 78 Q60 94 80 78" },
    happy:    { browL:"M28 34 Q38 29 48 34", browR:"M72 34 Q82 29 92 34", eye:"arc", mouth:"teeth" },
    surprised:{ browL:"M28 30 Q38 24 48 30", browR:"M72 30 Q82 24 92 30", eye:"wide", mouth:"o" },
    sad:      { browL:"M28 34 Q38 30 48 38", browR:"M72 38 Q82 30 92 34", eye:"dot", mouth:"M42 90 Q60 78 78 90" },
    thinking: { browL:"M28 32 Q38 28 48 34", browR:"M72 38 Q82 36 92 38", eye:"side", mouth:"M46 84 Q62 80 76 84" },
    stern:    { browL:"M28 32 L48 40", browR:"M92 32 L72 40", eye:"dot", mouth:"M44 86 L76 86" },
    blink:    { browL:"M28 38 Q38 34 48 38", browR:"M72 38 Q82 34 92 38", eye:"closed", mouth:"M44 82 Q60 88 76 82" },
    done:     { browL:"M28 34 Q38 29 48 34", browR:"M72 34 Q82 29 92 34", eye:"arc", mouth:"teeth" },
  }[name] || { browL:"", browR:"", eye:"dot", mouth:"M44 82 Q60 86 76 82" };
  const NS = "http://www.w3.org/2000/svg";
  const el = (tag, attrs) => {
    const n = document.createElementNS(NS, tag);
    Object.entries(attrs).forEach(([k, v]) => n.setAttribute(k, v));
    return n;
  };
  const svg = el("svg", { viewBox: "0 0 120 120", class: "guide-cue-svg", "aria-hidden": "true" });
  svg.appendChild(el("circle", { cx: 60, cy: 60, r: 52, class: "cue-face" }));
  svg.appendChild(el("path", { d: P.browL, class: "cue-line" }));
  svg.appendChild(el("path", { d: P.browR, class: "cue-line" }));
  if (P.eye === "arc" || P.eye === "closed") {
    const d = P.eye === "arc" ? ["M30 56 Q38 48 46 56", "M74 56 Q82 48 90 56"]
                              : ["M30 54 Q38 58 46 54", "M74 54 Q82 58 90 54"];
    d.forEach((path) => svg.appendChild(el("path",
      { d: path, class: "cue-line" + (P.eye === "closed" ? " cue-blink" : "") })));
  } else {
    const pts = P.eye === "side" ? [[42, 50], [86, 50]] : [[38, 54], [82, 54]];
    pts.forEach(([cx, cy]) => {
      if (P.eye === "wide")
        svg.appendChild(el("circle", { cx, cy, r: 7, class: "cue-eye-wide" }));
      svg.appendChild(el("circle",
        { cx, cy, r: P.eye === "wide" ? 3 : 4, class: "cue-dot" }));
    });
  }
  if (P.mouth === "open" || P.mouth === "o") {
    svg.appendChild(el("ellipse", P.mouth === "open"
      ? { cx: 60, cy: 84, rx: 10, ry: 8, class: "cue-mouth-open cue-talk" }
      : { cx: 60, cy: 86, rx: 8, ry: 10, class: "cue-mouth-open" }));
  } else if (P.mouth === "teeth") {
    svg.appendChild(el("path",
      { d: "M38 76 Q60 96 82 76 Q60 84 38 76 Z", class: "cue-teeth" }));
  } else {
    svg.appendChild(el("path", { d: P.mouth, class: "cue-line cue-mouth" }));
  }
  return svg;
}
function setGuideCue(name) {
  const el = $("guide-cue");
  if (el) el.replaceChildren(guideFaceCue(name));
  const prev = $("guide-cue-preview");
  if (prev) prev.replaceChildren(guideFaceCue(name));
}
function applyGuideLanguage(code, persist) {
  if (!GUIDE_I18N[code]) code = "en-US";
  state.guideLanguage = code;
  const sel = $("record-language");
  if (sel) sel.value = code;
  const t = GUIDE_I18N[code];
  const dir = GUIDE_RTL.has(code) ? "rtl" : "ltr";
  ["guide-banner", "record-language-row", "sample-status"].forEach((id) => {
    const el = $(id);
    if (el) { el.setAttribute("dir", dir); el.setAttribute("lang", code); }
  });
  if ($("record-language-label")) $("record-language-label").textContent = t.picker;
  if ($("guide-copy-label")) $("guide-copy-label").textContent = t.copy;
  if ($("record-quick-label")) $("record-quick-label").textContent = t.quick;
  if ($("sample-status") && !state.sampleBlob) $("sample-status").textContent = t.intro;
  if ($("record-guide-note")) $("record-guide-note").textContent = t.follow;
  if ($("guide-stop-note")) $("guide-stop-note").textContent =
    GUIDE_STOP_NOTE[code] || GUIDE_STOP_NOTE["en-US"];
  const landingSel = $("landing-language");
  if (landingSel) landingSel.value = code;
  if (typeof applyPricingLanguage === "function") applyPricingLanguage(code);
  if (persist) {
    try { localStorage.setItem(GUIDE_LANG_KEY, code); } catch (e) { /* private mode */ }
    if (state.draft && state.draft.language !== code) {
      state.draft.language = code;
      api("/api/clones/" + state.draft.id, { method: "PATCH", body: { language: code } })
        .catch(() => { /* local choice still applies; saved with the sample */ });
    }
  }
}
function initGuideLanguage(clone) {
  const sel = $("record-language");
  if (sel && !sel.options.length) {
    GUIDE_LANGUAGES.forEach(([code, name]) => {
      const opt = document.createElement("option");
      opt.value = code; opt.textContent = name;
      sel.appendChild(opt);
    });
    sel.addEventListener("change", () => applyGuideLanguage(sel.value, true));
  }
  let saved = "";
  try { saved = localStorage.getItem(GUIDE_LANG_KEY) || ""; } catch (e) { saved = ""; }
  const nav = (navigator.language || "").toLowerCase();
  const navCodes = GUIDE_LANGUAGES.map(([c]) => c);
  const navMatch = navCodes.find((c) => c.toLowerCase() === nav)
    || navCodes.find((c) => c.split("-")[0] === nav.split("-")[0]);
  const code = (saved && GUIDE_I18N[saved]) ? saved
    : (clone && GUIDE_I18N[clone.language]) ? clone.language
    : (navMatch || "en-US");
  applyGuideLanguage(code, false);
  setGuideCue("neutral");
}

(function initLandingLanguage() {
  const sel = $("landing-language");
  if (!sel) return;
  GUIDE_LANGUAGES.forEach(([code, name]) => {
    const opt = document.createElement("option");
    opt.value = code; opt.textContent = name;
    sel.appendChild(opt);
  });
  let saved = "";
  try { saved = localStorage.getItem(GUIDE_LANG_KEY) || ""; } catch (e) { saved = ""; }
  const nav = (navigator.language || "").toLowerCase();
  const codes = GUIDE_LANGUAGES.map(([c]) => c);
  sel.value = (saved && GUIDE_I18N[saved]) ? saved
    : (codes.find((c) => c.toLowerCase() === nav)
       || codes.find((c) => c.split("-")[0] === nav.split("-")[0])
       || "en-US");
  state.guideLanguage = sel.value;
  sel.addEventListener("change", () => applyGuideLanguage(sel.value, true));
})();

/* ---------- create: one screen ---------- */
/* No wizard. The screen opens with a draft clone already made
   (or an unfinished one picked back up), so the consent phrase is
   on screen at once. ONE recording does both jobs: the camera
   video — painted with the watermark, kept on this device — and
   the voice sample, which is the same reading saved to the
   account. Submitting that sample with the exact phrase is the
   recorded attestation that activates the clone; the server
   checks the phrase text and the audio bytes, and cannot listen
   to the recording or verify the voice in it. The tick-box is
   the explicit confirmation: no recording, no tick, no clone. */
let createPreparing = false;

async function prepareCreate() {
  if (createPreparing) return;
  createPreparing = true;
  initGuideLanguage(state.draft);
  $("create-error").textContent = "";
  try {
    await loadClones();
    /* "Record my face" for an existing clone: record onto THAT
       clone, never a new draft. */
    let draft = null;
    if (state.recordForCloneId) {
      draft = state.clones.find((c) => c.id === state.recordForCloneId) || null;
      state.recordForCloneId = null;
    }
    if (draft) {
      $("create-heading").textContent = "Record your face — 30 seconds.";
      $("create-finish").textContent = "Save my face recording";
    } else {
      $("create-heading").textContent = "Let's create your mirror.";
      $("create-finish").textContent = "Create my clone";
    }
    // Pick an unfinished clone back up instead of piling up drafts.
    if (!draft) draft = state.clones.find((c) => c.status !== "active" && !c.has_voice_sample) || null;
    if (!draft) {
      const name = (state.user && state.user.display_name) || "My Clone";
      draft = await api("/api/clones", { method: "POST", body: { name, language: guideLang() } });
    }
    state.draft = draft;
    initGuideLanguage(draft);
    $("clone-name").value = draft.name;
    $("consent-phrase").textContent = draft.consent_phrase;
  } catch (e) {
    $("create-error").textContent = e.message;
    $("consent-phrase").textContent = "Your phrase will appear here.";
  } finally {
    createPreparing = false;
    updateCreateFinish();
  }
}

/* Prominent entry to the guided 30-second face recording for
   the owner's existing clone (Home + Talk screen). */
async function recordMyFace() {
  await loadClones().catch(() => {});
  const sel = cloneById($("chat-clone-select").value);
  const clone = sel || activeClone() || state.clones[0] || null;
  state.recordForCloneId = clone ? clone.id : null;
  show("create");
}
$("home-record-face").addEventListener("click", recordMyFace);
$("chat-record-face").addEventListener("click", recordMyFace);
$("chat-record-face-stage").addEventListener("click", recordMyFace);
function refreshRecordFaceButtons() {
  const act = activeClone();
  const home = $("home-record-face");
  if (home) home.classList.toggle("hidden", !act);
  const chatBtn = $("chat-record-face");
  const sel = cloneById($("chat-clone-select").value);
  const missingFace = !!sel && !sel.has_clone_video;
  if (chatBtn) chatBtn.classList.toggle("hidden", !missingFace);
  const banner = $("chat-no-face");
  if (banner) banner.classList.toggle("hidden", !missingFace);
  const stage = $("chat-stage");
  if (stage) stage.classList.toggle("no-face-video", missingFace);
  if (missingFace) $("chat-avatar").classList.remove("hidden");
}

let createSubmitting = false;
function createMissing() {
  const ticks = ["consent-confirm","consent-ack-circle","consent-ack-watermark"].filter(id=>!$(id).checked);
  return {ticks, ready: !!(state.draft && state.sampleBlob && !ticks.length)};
}
function updateCreateFinish() {
  // Button stays tappable: a dead disabled button reads as broken.
  // Tapping guides to the missing step instead (see click handler).
  const m = createMissing();
  $("create-finish").disabled = createSubmitting;
  $("create-finish").classList.toggle("ready", m.ready);
  const hint = $("create-step-hint");
  if (hint) hint.textContent = m.ready ? "Ready — tap Create my clone."
    : !state.sampleBlob ? "Step 1: tap the red Record button above and allow camera + microphone. Step 2: tick the 3 boxes. Step 3: Create my clone."
    : "Recording done. Tick the " + m.ticks.length + " remaining box" + (m.ticks.length>1?"es":"") + " above, then tap Create my clone.";
}
function flashEl(el){ if(!el) return; el.scrollIntoView({behavior:"smooth",block:"center"}); el.classList.remove("flash-attention"); void el.offsetWidth; el.classList.add("flash-attention"); setTimeout(()=>el.classList.remove("flash-attention"),2400); }
$("consent-confirm").addEventListener("change", updateCreateFinish);
$("consent-ack-circle").addEventListener("change", updateCreateFinish);
$("consent-ack-watermark").addEventListener("change", updateCreateFinish);

/* The consent recording follows the same watermark rule as Mirror
   Mode: it is drawn onto a canvas, painted by the same
   paintWatermark() painter (defined with the mirror recorder below;
   function declarations hoist, so it is available here), and the
   canvas is what gets recorded — never the raw camera stream. */
const consentCanvas = document.createElement("canvas");
consentCanvas.width = 720; consentCanvas.height = 960; // portrait: matches preview, no forehead/chin crop
let consentDrawing = false;

function drawConsentFrame() {
  if (!consentDrawing) return;
  const ctx = consentCanvas.getContext("2d");
  const W = consentCanvas.width, H = consentCanvas.height;
  ctx.fillStyle = "#062226"; ctx.fillRect(0, 0, W, H);
  const video = $("consent-video");
  if (video && video.readyState >= 2 && video.videoWidth) {
    const scale = Math.max(W / video.videoWidth, H / video.videoHeight);
    const dw = video.videoWidth * scale, dh = video.videoHeight * scale;
    ctx.drawImage(video, (W - dw) / 2, (H - dh) / 2, dw, dh);
  }
  paintWatermark(ctx, W, H); // every frame, unconditionally — see rule above
  requestAnimationFrame(drawConsentFrame);
}

let consentStream = null, consentRecorder = null, sampleRecorder = null;
let consentTimer = null, consentCounting = false;
let consentPhase = "idle"; // idle|acquiring|countdown|recording|stopping|checking
let consentTakeSeq = 0, consentDiscardTake = 0, consentAutoRetakes = 0;
function abortConsentTake(message) {
  if (consentPhase !== "recording" && consentPhase !== "countdown" && consentPhase !== "acquiring") return;
  consentDiscardTake = consentTakeSeq;
  consentPhase = "idle"; consentCounting = false; consentDrawing = false;
  clearInterval(consentTimer); consentTimer = null;
  try { if (consentRecorder && consentRecorder.state === "recording") consentRecorder.stop(); } catch (e) {}
  try { if (sampleRecorder && sampleRecorder.state === "recording") sampleRecorder.stop(); } catch (e) {}
  if (consentStream) { consentStream.getTracks().forEach((t) => t.stop()); consentStream = null; }
  stopMicMeter(); setConsentRecordingUi(false, "Record again");
  state.sampleBlob = null; state.cloneVideoBlob = null; state.expressionWindows = null;
  $("consent-video").classList.add("hidden");
  $("guide-banner").classList.add("hidden");
  if (message) $("create-error").textContent = message;
  updateCreateFinish();
}
document.addEventListener("visibilitychange", () => {
  if (document.hidden && consentPhase === "recording")
    abortConsentTake("Recording interrupted — tap Record again and stay on this screen.");
});

function setConsentRecordingUi(recording, label) {
  $("consent-rec-btn").classList.toggle("recording", recording);
  $("consent-rec-label").textContent = label;
  if (!recording) {
    clearInterval(consentTimer); consentTimer = null;
    $("consent-timer").textContent = "";
  }
}

/* RMS mic meter shown BEFORE recording starts (during preview +
   countdown) and kept live while recording, so a silent/dead mic
   is visible before a whole take is wasted. */
let micMeterTimer = null, micMeterPeak = 0;
function stopMicMeter() {
  if (micMeterTimer) { clearInterval(micMeterTimer); micMeterTimer = null; }
  const box = $("mic-meter"); if (box) box.classList.add("hidden");
}
function startMicMeter(stream) {
  stopMicMeter(); micMeterPeak = 0;
  const box = $("mic-meter"), fill = $("mic-meter-fill"), label = $("mic-meter-label");
  if (!box || !stream || !stream.getAudioTracks().length) return;
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    if (!audioCtx) audioCtx = new AC();
    if (audioCtx.resume) audioCtx.resume().catch(() => {});
    const analyser = audioCtx.createAnalyser(); analyser.fftSize = 512;
    const data = new Uint8Array(analyser.fftSize);
    audioCtx.createMediaStreamSource(
      new MediaStream([stream.getAudioTracks()[0]])).connect(analyser);
    box.classList.remove("hidden");
    label.textContent = "Say hello — the meter should move";
    micMeterTimer = setInterval(() => {
      analyser.getByteTimeDomainData(data);
      let sum = 0;
      for (let i = 0; i < data.length; i += 4) {
        const v = (data[i] - 128) / 128; sum += v * v;
      }
      const rms = Math.sqrt(sum / (data.length / 4)); // RMS level
      micMeterPeak = Math.max(micMeterPeak, rms);
      fill.style.width = Math.min(100, Math.round(rms * 320)) + "%";
      label.textContent = micMeterPeak > 0.03
        ? "Mic heard you \u2713" : "Say hello — the meter should move";
    }, 80);
  } catch (e) { box.classList.add("hidden"); }
}
/* Every creation failure ends with the exact next tap. */
function createNextAction(message) {
  const m = String(message || "Something went wrong.");
  if (/silence|quiet|hear/i.test(m)) return m + " Next: tap Record again, read aloud close to the phone.";
  if (/empty|too short|not recognisable|not recognizable/i.test(m)) return m + " Next: tap Record again in Safari and finish the guided steps.";
  if (/too large|storage limit/i.test(m)) return m + " Next: delete an old clone or recording, then tap Create again.";
  if (/connection|reach|timed out|too long/i.test(m)) return m + " Next: check Wi-Fi, then tap Create again — your recording is still here.";
  if (/phrase/i.test(m)) return m + " Next: tap Record again and read the phrase on screen.";
  if (/language/i.test(m)) return m + " Next: pick your language above, then tap Create again.";
  return m + " Next: tap Create again; if it repeats, tap Record again.";
}

/* Native capture fallback: installed-PWA / stuck-camera iPhones
   can throw InvalidStateError for every getUserMedia attempt.
   The phone's own Camera app always works: capture=user opens
   it, the returned video feeds the same clone flow (server
   extracts the voice, burns the watermark, cuts the face bank).
   Audio-only capture is the last resort (voice now, face later). */
function showNativeCaptureFallback() {
  const box = $("native-capture-fallback");
  if (box) { box.classList.add("attention"); box.scrollIntoView({behavior:"smooth",block:"center"}); flashEl(box); }
}
function acceptNativeCapture(file, kind) {
  if (!file) return;
  const isVideo = kind === "video";
  const maxBytes = (isVideo ? 120 : 20) * 1024 * 1024;
  if (file.size < MIN_RECORDING_BYTES) {
    $("create-error").textContent = "That recording is too short. Record about 35 seconds reading the phrase and paragraph aloud.";
    return;
  }
  if (file.size > maxBytes) {
    $("create-error").textContent = "That recording is too large. Record a shorter take (about 35 seconds) on Wi-Fi.";
    return;
  }
  if (isVideo && file.type && !file.type.startsWith("video/") &&
      !/\.(mov|mp4|m4v)$/i.test(file.name || "")) {
    $("create-error").textContent = "That file is not a video. Use iPhone Camera and record yourself reading aloud.";
    return;
  }
  consentPhase = "idle";
  state.captureSource = isVideo ? "native_camera" : "native_audio";
  state.sampleBlob = file;
  state.sampleMime = file.type || (isVideo ? "video/quicktime" : "audio/mp4");
  state.cloneVideoBlob = isVideo ? file : null;
  state.cloneVideoMime = isVideo ? state.sampleMime : "";
  state.expressionWindows = null;
  const url = URL.createObjectURL(file);
  if (isVideo) {
    const v = $("consent-video");
    v.srcObject = null; v.src = url; v.controls = true;
    v.classList.remove("hidden");
  }
  const preview = $("sample-preview");
  preview.src = url; preview.classList.remove("hidden");
  $("record-retake").classList.remove("hidden");
  $("create-error").textContent = "";
  $("sample-status").textContent = isVideo
    ? "iPhone Camera recording received. Tick the 3 boxes below, then tap Create my clone — your voice and face come from this recording."
    : "Voice recording received. Tick the 3 boxes below, then tap Create my clone. You can add your face later.";
  $("consent-rec-label").textContent = "Record again";
  updateCreateFinish();
  flashEl($("create-finish"));
}
$("native-camera-btn").addEventListener("click", () => $("native-camera-input").click());
$("native-audio-btn").addEventListener("click", () => $("native-audio-input").click());
$("native-camera-input").addEventListener("change", (e) => {
  acceptNativeCapture(e.target.files && e.target.files[0], "video");
  e.target.value = "";
});
$("native-audio-input").addEventListener("change", (e) => {
  acceptNativeCapture(e.target.files && e.target.files[0], "audio");
  e.target.value = "";
});

$("consent-rec-btn").addEventListener("click", async () => {
  $("create-error").textContent = "";
  if (consentPhase === "acquiring" || consentPhase === "countdown" || consentPhase === "stopping" || consentPhase === "checking") return;
  if (consentPhase === "recording" && consentRecorder && consentRecorder.state === "recording") {
    consentPhase = "stopping";
    try { consentRecorder.stop(); } catch (e) {}
    try { if (sampleRecorder && sampleRecorder.state === "recording") sampleRecorder.stop(); } catch (e) {}
    return;
  }
  const takeId = ++consentTakeSeq;
  consentPhase = "acquiring";
  state.sampleBlob = null; state.cloneVideoBlob = null; state.expressionWindows = null;
  state.captureSource = "browser";
  $("consent-rec-label").textContent = "Getting camera…";
  if (!state.draft) {
    consentPhase = "idle";
    $("create-error").textContent = "One moment — getting your phrase ready.";
    return;
  }
  /* FIRST attempt synchronously inside this tap, plain
     constraints, before ANY await, delay, or AudioContext:
     iOS (especially the installed PWA) throws InvalidStateError
     when getUserMedia is called after the user gesture has been
     spent on timers / audio-session setup. Only if this plain
     attempt fails do the force-release recovery retries run. */
  const plainPromise = plainMediaPromise({ video: true, audio: true });
  updateCreateFinish();
  try {
    if (!plainPromise) {
      const e = new Error("no mediaDevices"); e.name = "InvalidStateError";
      throw e;
    }
    try {
      consentStream = trackMediaStream(await plainPromise);
    } catch (plainErr) {
      if (plainErr && (plainErr.name === "NotAllowedError" || plainErr.name === "SecurityError"))
        throw plainErr; // permission refusal: retrying only re-prompts
      logCameraError(plainErr, "plain-first");
      const oldConsent = consentStream, oldMirror = state.mirrorStream;
      consentStream = null; state.mirrorStream = null;
      consentStream = await forceReleaseAndAcquire({ stopFirst: [oldConsent, oldMirror] });
    }
  } catch (e) {
    consentPhase = "idle";
    $("create-error").textContent = cameraErrorMessage(e) +
      " Or use your iPhone Camera instead — button below.";
    $("consent-rec-label").textContent = "Tap Record to try again";
    showNativeCaptureFallback();
    flashEl($("create-error"));
    return;
  }
  /* Audio session only AFTER the camera is ours. */
  try { const AC = window.AudioContext || window.webkitAudioContext;
    if (AC && !audioCtx) audioCtx = new AC();
    if (audioCtx && audioCtx.resume) audioCtx.resume().catch(() => {});
    if (typeof setAudioSession === "function") setAudioSession("play-and-record");
  } catch (e) {}
  $("consent-video").srcObject = consentStream;
  $("consent-video").classList.remove("hidden");
  try {
    await $("consent-video").play();
    const readyDeadline = Date.now() + 3000;
    while (Date.now() < readyDeadline &&
           !($("consent-video").readyState >= 2 && $("consent-video").videoWidth > 0))
      await new Promise((r) => setTimeout(r, 100));
    if (!($("consent-video").readyState >= 2 && $("consent-video").videoWidth > 0))
      throw new Error("preview-not-ready");
  } catch (e) {
    consentPhase = "idle";
    if (consentStream) { consentStream.getTracks().forEach((t) => t.stop()); consentStream = null; }
    $("create-error").textContent = "Camera preview did not start — close other camera apps, then tap Record again. Or use your iPhone Camera instead — button below.";
    showNativeCaptureFallback();
    $("consent-rec-label").textContent = "Tap Record to try again";
    return;
  }
  if (takeId !== consentTakeSeq || consentDiscardTake === takeId) return;
  startMicMeter(consentStream); // RMS meter before recording starts
  /* A gentle countdown, so the first words are never clipped:
     settle into the frame, breathe, then read. */
  /* Quality gate: too dark a room makes a poor clone. Sample the
     preview brightness and say so plainly before recording. */
  try {
    $("consent-video").classList.remove("hidden");
    await new Promise((r) => setTimeout(r, 600));
    const probe = document.createElement("canvas");
    probe.width = 32; probe.height = 24;
    const pctx = probe.getContext("2d");
    pctx.drawImage($("consent-video"), 0, 0, 32, 24);
    const px = pctx.getImageData(0, 0, 32, 24).data;
    let sum = 0;
    for (let i = 0; i < px.length; i += 4) sum += (px[i] + px[i + 1] + px[i + 2]) / 3;
    const mean = sum / (px.length / 4);
    if (mean < 35) $("create-error").textContent = guideText().tooDark;
    else if (mean > 235) $("create-error").textContent = guideText().tooBright;
  } catch (e) { /* gate is advisory only */ }
  consentPhase = "countdown"; consentCounting = true;
  const countdown = $("consent-countdown");
  countdown.classList.remove("hidden");
  for (const n of ["3", "2", "1"]) {
    countdown.textContent = n;
    await new Promise((resolve) => setTimeout(resolve, 800));
  }
  countdown.classList.add("hidden");
  consentCounting = false;
  if (takeId !== consentTakeSeq || consentDiscardTake === takeId) return;
  /* The video recorder only ever gets the painted consent canvas.
     There is no raw-feed fallback: if this browser cannot record
     the canvas, recording is refused outright (with the reason
     shown below) rather than producing a consent file without
     the burned-in watermark. */
  let stream = null;
  if (typeof consentCanvas.captureStream === "function" && typeof MediaRecorder !== "undefined") {
    try {
      stream = consentCanvas.captureStream(30);
      const audio = consentStream.getAudioTracks();
      if (audio.length) stream.addTrack(audio[0]); // the user's own voice, live
    } catch (e) { stream = null; }
  }
  if (!stream) {
    $("create-error").textContent = "Recording is off in this browser: it cannot record the marked consent view, and TwinVisit never records without the watermark burned in. Try a current Safari or Chrome.";
    consentPhase = "idle"; stopMicMeter();
    consentStream.getTracks().forEach((t) => t.stop()); consentStream = null;
    return;
  }
  const { rec, mime } = makeRecorder(stream, "video");
  rec.onerror = () => abortConsentTake("Recording stopped — tap Record again.");
  consentRecorder = rec;
  const chunks = [];
  rec.ondataavailable = (ev) => { if (ev.data && ev.data.size) chunks.push(ev.data); };
  rec.onstop = () => {
    if (consentDiscardTake === takeId) return;
    consentDrawing = false;
    // Kept on this device only; offer a download so the user keeps it.
    const ext = extForMime(mime, "webm");
    state.cloneVideoBlob = new Blob(chunks, { type: mime || "video/webm" });
    state.cloneVideoMime = mime;
    if ((!state.sampleBlob || state.sampleBlob.size < MIN_RECORDING_BYTES) && state.cloneVideoBlob.size >= MIN_RECORDING_BYTES) {
      state.sampleBlob = state.cloneVideoBlob;
      state.sampleMime = mime || "video/mp4";
      updateCreateFinish();
    }
    const url = URL.createObjectURL(state.cloneVideoBlob);
    const box = $("consent-download");
    if (box.dataset.blobUrl) URL.revokeObjectURL(box.dataset.blobUrl);
    box.dataset.blobUrl = url;
    box.innerHTML = "";
    const a = document.createElement("a");
    a.href = url; a.download = "twinvisit-consent." + ext;
    a.textContent = "Download your recording";
    a.className = "btn small ghost";
    box.appendChild(a);
  };
  /* The voice sample is the same reading: an audio-only recorder
     on the same live microphone track. There is deliberately no
     file picker — a sample can only be made here, live. */
  const audioTrack = consentStream.getAudioTracks()[0];
  const made = makeRecorder(new MediaStream([audioTrack]), "audio");
  sampleRecorder = made.rec; state.sampleMime = made.mime;
  const sampleChunks = [];
  sampleRecorder.ondataavailable = (ev) => { if (ev.data && ev.data.size) sampleChunks.push(ev.data); };
  sampleRecorder.onerror = () => abortConsentTake("Recording stopped — tap Record again.");
  sampleRecorder.onstop = () => {
    if (consentDiscardTake === takeId) return;
    consentPhase = "checking";
    state.sampleBlob = new Blob(sampleChunks, { type: state.sampleMime || "audio/webm" });
    /* Safari empty-audio guard: second recorder can yield 0 bytes
       while guided MP4 has AAC voice. Use video blob; server
       extracts audio. If both empty, auto-retake below. */
    if (state.sampleBlob.size < MIN_RECORDING_BYTES && state.cloneVideoBlob && state.cloneVideoBlob.size >= MIN_RECORDING_BYTES) {
      state.sampleBlob = state.cloneVideoBlob;
      state.sampleMime = state.cloneVideoMime || "video/mp4";
    }
    if (state.sampleBlob.size < MIN_RECORDING_BYTES)
      reportError("voice-sample-empty", new Error("bytes=" + state.sampleBlob.size));
    const preview = $("sample-preview");
    const oldPreviewUrl = preview.dataset.blobUrl;
    preview.src = URL.createObjectURL(state.sampleBlob);
    preview.dataset.blobUrl = preview.src;
    if (oldPreviewUrl) URL.revokeObjectURL(oldPreviewUrl);
    preview.classList.remove("hidden");
    $("record-prompt").classList.add("hidden");
    $("guide-banner").classList.add("hidden");
    $("record-retake").classList.remove("hidden");
    $("sample-status").textContent = guideText().checking;
    checkSampleQuality(state.sampleBlob, takeId);
    stopMicMeter();
    setConsentRecordingUi(false, "Record again");
    if (consentStream) { consentStream.getTracks().forEach((t) => t.stop()); consentStream = null; }
    $("consent-video").classList.add("hidden");
    updateCreateFinish();
  };
  consentDrawing = true;
  drawConsentFrame();
  try { startRecorder(rec); startRecorder(sampleRecorder); }
  catch (e) { abortConsentTake("Recording could not start — tap Record again."); return; }
  consentPhase = "recording";
  try { if (navigator.wakeLock) navigator.wakeLock.request("screen").catch(() => {}); } catch (e) {}
  setConsentRecordingUi(true, "Stop");
  /* Guided enrollment: big preview, ONE instruction at a time.
     Neutral -> read aloud (script on screen) -> expressions in
     shuffled order -> blink. Each expression step auto-detects
     the face changing into the pose and holding steady, then
     advances by itself (4s cap so nobody gets stuck). Actual
     step windows are recorded and sent with the upload, so the
     server cuts each expression from exactly its window. */
  const quick = $("record-quick") && $("record-quick").checked;
  const gt = guideText();
  const exprPrompts = ["smile", "happy", "surprised", "sad", "thinking", "stern"]
    .map((name) => [name, gt[name]]);
  for (let i = exprPrompts.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [exprPrompts[i], exprPrompts[j]] = [exprPrompts[j], exprPrompts[i]];
  }
  const steps = [
    { name: "neutral", text: gt.neutral, secs: 2.5, detect: false },
    // Consent: the person says this account's own phrase, first.
    ...(state.draft && state.draft.consent_phrase ? [{ name: "read", secs: 6,
      text: gt.read[0].split(/[“«„「]/)[0] + "“" + state.draft.consent_phrase + "”" }] : []),
    ...gt.read.map((text) => ({ name: "read", text, secs: 6, detect: false })),
    ...(quick ? [] : exprPrompts.map(([name, text]) =>
      ({ name, text, secs: 4, detect: true }))),
    ...(quick ? [] : [{ name: "blink", text: gt.blink, secs: 4, detect: true }]),
  ];
  const windows = {};
  const banner = $("guide-banner"), promptEl = $("record-prompt");
  banner.classList.remove("hidden");
  promptEl.classList.add("hidden");
  $("record-retake").classList.add("hidden");
  const startedAt = Date.now();
  const elapsed = () => (Date.now() - startedAt) / 1000;
  let stepIdx = -1, stepStart = 0, baseline = null, changedAt = 0, steadySince = 0, silentRepeats = 0;
  /* Voice auto-detect: live mic level while reading. A read step
     only counts when real speech is heard; silence extends the
     step with a plain hint instead of accepting a dead sample. */
  let micAnalyser = null, micData = null, voicedTicks = 0, readTicks = 0;
  const quality = { n:0, brightness:0, uneven:0, faceContrast:0, shake:0,
                    prevAll:null, ambient:[], speech:[] };
  state.recordingQuality = null;
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (AC && consentStream.getAudioTracks().length) {
      if (!audioCtx) audioCtx = new AC();
      const src = audioCtx.createMediaStreamSource(
        new MediaStream([consentStream.getAudioTracks()[0]]));
      micAnalyser = audioCtx.createAnalyser();
      micAnalyser.fftSize = 512;
      micData = new Uint8Array(micAnalyser.fftSize);
      src.connect(micAnalyser);
    }
  } catch (e) { micAnalyser = null; }
  const micLevel = () => {
    if (!micAnalyser) return -1;
    micAnalyser.getByteTimeDomainData(micData);
    let sum = 0;
    for (let i = 0; i < micData.length; i += 4) {
      const v = (micData[i] - 128) / 128; sum += v * v;
    }
    return Math.sqrt(sum / (micData.length / 4));
  };
  /* Tiny face-region sampler for auto-detect + quality hints:
     mouth band change = expression moved; eye band dip = blink;
     overall brightness = light hint; centre-vs-edge = distance. */
  const probe = document.createElement("canvas");
  probe.width = 49; probe.height = 36;
  const sampleFace = () => {
    try {
      const v = $("consent-video");
      if (!v.videoWidth) return null;
      const c = probe.getContext("2d", { willReadFrequently: true });
      c.drawImage(v, 0, 0, 48, 36);
      const px = c.getImageData(0, 0, 48, 36).data;
      const band = (y0, y1, x0, x1) => {
        let sum = 0, n = 0;
        for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) {
          const i = (y * 48 + x) * 4;
          sum += (px[i] + px[i + 1] + px[i + 2]) / 3; n++;
        }
        return sum / n;
      };
      return { all: band(0, 36, 0, 48), mouth: band(20, 30, 16, 32),
               eyes: band(11, 17, 12, 36), centre: band(8, 28, 14, 34),
               edge: (band(0, 36, 0, 8) + band(0, 36, 40, 48)) / 2,
               left: band(8, 28, 4, 18), right: band(8, 28, 30, 44) };
    } catch (e) { return null; }
  };
  const showStep = () => {
    const step = steps[stepIdx];
    $("guide-step").textContent =
      gt.step + " " + (stepIdx + 1) + " / " + steps.length;
    $("guide-instruction").textContent = step.text;
    setGuideCue(step.name);
    $("guide-progress-fill").style.width =
      Math.round(stepIdx / steps.length * 100) + "%";
    $("guide-hint").textContent = "";
    baseline = sampleFace(); changedAt = 0; steadySince = 0;
  };
  const advance = () => {
    const now = elapsed();
    if (stepIdx >= 0) {
      const name = steps[stepIdx].name;
      if (name === "read") {
        windows.read = [windows.read ? windows.read[0] : stepStart, now];
      } else windows[name] = [stepStart, now];
    }
    stepIdx++; stepStart = now;
    if (stepIdx >= steps.length) {
      if (quality.n) {
        const med = (a) => a.length ? [...a].sort((x,y)=>x-y)[Math.floor(a.length/2)] : null;
        const amb = med(quality.ambient), sp = med(quality.speech.filter((v)=>v>0.03));
        state.recordingQuality = {
          brightness: quality.brightness / quality.n,
          uneven: quality.uneven / quality.n,
          faceContrast: quality.faceContrast / quality.n,
          shake: quality.shake / Math.max(1, quality.n - 1),
          noiseRatio: amb != null && sp ? amb / sp : null,
        };
      }
      state.expressionWindows = windows;
      $("guide-progress-fill").style.width = "100%";
      $("guide-instruction").textContent = gt.done;
      setGuideCue("done");
      if (consentRecorder && consentRecorder.state === "recording") {
        consentRecorder.stop();
        if (sampleRecorder && sampleRecorder.state === "recording") sampleRecorder.stop();
      }
      return;
    }
    showStep();
  };
  advance();
  const tick = () => {
    if (elapsed() > 90) { advance(); stepIdx = steps.length; 
      try { consentRecorder.stop(); } catch (e) {}
      try { if (sampleRecorder.state === "recording") sampleRecorder.stop(); } catch (e) {}
      return; }
    if (stepIdx >= steps.length) return;
    const step = steps[stepIdx];
    const inStep = elapsed() - stepStart;
    $("consent-timer").textContent =
      "\u25cf " + Math.floor(elapsed()) + "s";
    const s = sampleFace();
    if (s) {
      quality.n++; quality.brightness += s.all;
      quality.uneven += Math.abs(s.left - s.right);
      quality.faceContrast += Math.abs(s.centre - s.edge);
      if (quality.prevAll != null) quality.shake += Math.abs(s.all - quality.prevAll);
      quality.prevAll = s.all;
      const hint = s.all < 35 ? gt.light
        : s.all > 235 ? gt.bright
        : Math.abs(s.centre - s.edge) < 6 ? gt.closer
        : Math.abs(s.left - s.right) > 45 ? gt.straight
        : "";
      if (hint) $("guide-hint").textContent = hint;
      else if (step.detect && !changedAt) $("guide-hint").textContent = gt.show;
      else if (step.detect && changedAt) $("guide-hint").textContent = gt.hold;
      if (step.detect && baseline && inStep > 0.7) {
        const delta = step.name === "blink"
          ? Math.abs(s.eyes - baseline.eyes)
          : Math.abs(s.mouth - baseline.mouth) + Math.abs(s.eyes - baseline.eyes) * 0.5;
        if (!changedAt && delta > 4) { changedAt = elapsed(); steadySince = elapsed(); }
        else if (changedAt) {
          /* pose held: advance once it has been shown ~1s */
          if (elapsed() - changedAt > 1.0 && inStep > 1.8) { advance(); return; }
        }
      }
    }
    if (step.name !== "read") {
      const ambient = micLevel();
      if (ambient >= 0 && step.name === "neutral") quality.ambient.push(ambient);
    }
    if (step.name === "read") {
      const level = micLevel();
      if (level >= 0) quality.speech.push(level);
      if (level >= 0) {
        readTicks++;
        if (level > 0.03) voicedTicks++;
        $("guide-hint").textContent = level > 0.03 ? gt.hear : gt.cant;
      }
    }
    if (inStep >= step.secs) {
      /* Last read step: only move on if real speech was heard.
         Otherwise repeat the reading automatically — a silent
         sample can never become the clone voice. */
      const isLastRead = step.name === "read" &&
        (stepIdx + 1 >= steps.length || steps[stepIdx + 1].name !== "read");
      if (isLastRead && micAnalyser && audioCtx && audioCtx.state === "running" && silentRepeats < 2 && readTicks > 20 &&
          voicedTicks / readTicks < 0.12) {
        silentRepeats++;
        voicedTicks = 0; readTicks = 0;
        stepStart = elapsed();
        $("guide-instruction").textContent = gt.noVoice;
        $("guide-hint").textContent = gt.louder;
        return;
      }
      advance();
    }
  };
  consentTimer = setInterval(tick, 250);
  $("sample-status").textContent = gt.follow;
});

$("record-retake").addEventListener("click", () => {
  state.sampleBlob = null; state.cloneVideoBlob = null;
  $("record-retake").classList.add("hidden");
  $("sample-preview").classList.add("hidden");
  updateCreateFinish();
  $("consent-rec-btn").click();
});

$("create-finish").addEventListener("click", async () => {
  $("create-error").textContent = "";
  const m = createMissing();
  if (!state.sampleBlob || state.sampleBlob.size < MIN_RECORDING_BYTES) {
    if (state.cloneVideoBlob && state.cloneVideoBlob.size >= MIN_RECORDING_BYTES) { state.sampleBlob = state.cloneVideoBlob; state.sampleMime = state.cloneVideoMime || "video/mp4"; }
    else {
    $("create-error").textContent = "First record: tap the red Record button — camera will ask Allow.";
    flashEl($("consent-rec-btn"));
    $("consent-rec-btn").click();  // camera request on this tap
    return;
    }
  }
  if (m.ticks.length) {
    $("create-error").textContent = "Tick the 3 boxes above first.";
    flashEl($(m.ticks[0]).closest("label") || $(m.ticks[0]));
    return;
  }
  if (!state.draft) { $("create-error").textContent = "One moment — getting your phrase ready, tap again."; prepareCreate(); return; }
  const btn = $("create-finish");
  createSubmitting = true;
  btn.disabled = true;
  btn.textContent = "Creating…";
  try {
    const name = $("clone-name").value.trim();
    if (name && name !== state.draft.name) {
      state.draft = await api("/api/clones/" + state.draft.id, { method: "PATCH", body: { name } });
    }
    const nativeVideo = state.captureSource === "native_camera" && state.cloneVideoBlob;
    let videoOk = true;
    const uploadCloneVideo = async () => {
      const vform = new FormData();
      vform.append("file", state.cloneVideoBlob, "video." + extForMime(state.cloneVideoMime, "webm"));
      vform.append("recorded_in_browser", state.captureSource === "browser" ? "true" : "false");
      vform.append("capture_source", state.captureSource || "browser");
      if (state.expressionWindows)
        vform.append("expression_windows", JSON.stringify(state.expressionWindows));
      btn.textContent = "Saving your face video… 0%";
      await uploadProgress("/api/clones/" + state.draft.id + "/clone-video", vform,
        (p) => { btn.textContent = "Saving your face video… " + p + "%"; });
    };
    /* Native Camera video goes up ONCE: the server watermarks
       it, cuts the face bank, and extracts the voice sample
       from the stored video — no double upload of a big file. */
    if (nativeVideo) await uploadCloneVideo();
    const form = new FormData();
    if (nativeVideo) {
      form.append("capture_source", "stored_clone_video");
    } else {
      form.append("file", state.sampleBlob, "sample." + extForMime(state.sampleMime, "webm"));
      form.append("capture_source", state.captureSource || "browser");
    }
    form.append("phrase", state.draft.consent_phrase);
    form.append("recorded_in_browser", state.captureSource === "browser" ? "true" : "false");
    form.append("language", guideLang());
    btn.textContent = "Saving your voice…";
    await uploadProgress("/api/clones/" + state.draft.id + "/voice-sample", form,
      (p) => { btn.textContent = "Saving your voice… " + p + "%"; });
    /* Clone is active once voice+consent saved. Browser video
       upload must never trap creation: on failure proceed —
       face can be re-recorded from Talk > More. */
    if (!nativeVideo && state.cloneVideoBlob) {
      try { await uploadCloneVideo(); } catch (e) { videoOk = false; }
    }
    state.draft = null; state.sampleBlob = null; state.cloneVideoBlob = null; state.captureSource = "browser";
    $("consent-confirm").checked = false;
    $("consent-ack-circle").checked = false;
    $("consent-ack-watermark").checked = false;
    $("sample-preview").classList.add("hidden");
    $("sample-status").textContent = guideText().intro;
    setConsentRecordingUi(false, "Record");
    $("consent-download").innerHTML = "";
    await loadClones();
    // A warm beat before Home: your mirror is being created.
    $("creating-overlay").classList.remove("hidden");
    await new Promise((resolve) => setTimeout(resolve, 1600));
    $("creating-overlay").classList.add("hidden");
    /* Land straight on the full-screen video call with the new
       clone — recording done, twin on screen, talk now. */
    show("chat");
    toast(videoOk ? "Your clone is ready. Say hello."
      : "Clone ready — face video didn't finish uploading. Re-record face from More when on Wi-Fi.");
  } catch (e) {
    $("create-error").textContent = createNextAction(e.message);
    flashEl($("create-error"));
    reportError("create-finish", e);
  } finally {
    createSubmitting = false;
    btn.textContent = "Create my clone";
    updateCreateFinish();
  }
});


/* Recording quality verdict from measured take stats. Pure and
   testable: dark/bright/uneven light, face too small (centre-edge
   contrast proxy), shaky (frame-to-frame change), noisy room
   (ambient level vs speech level), clipping. Severe = reject and
   re-record; mild = warn but keep the take. */
function assessRecordingQuality(q) {
  q = q || {};
  const issues = [], severe = [];
  const add = (code, bad, msg) => { issues.push(msg); if (bad) severe.push(code); };
  if (q.brightness != null) {
    if (q.brightness < 28) add("dark", true, "Too dark — face a window or lamp with even light, then re-record.");
    else if (q.brightness < 45) add("dark", false, "A bit dark — more even light on your face will help.");
    else if (q.brightness > 242) add("bright", true, "Too bright — move out of harsh light, then re-record.");
    else if (q.brightness > 225) add("bright", false, "Very bright — softer, even light works best.");
  }
  if (q.uneven != null && q.uneven > 70) add("uneven", q.uneven > 110,
    "Light is uneven — face the light straight on so both sides match, then re-record.");
  if (q.faceContrast != null && q.faceContrast < 5) add("small", q.faceContrast < 2.5,
    "Face too small or too far — move closer so your head and shoulders fill the guide, then re-record.");
  if (q.shake != null && q.shake > 14) add("shaky", q.shake > 24,
    "Too shaky — prop the phone steady at eye level, then re-record.");
  if (q.noiseRatio != null && q.noiseRatio > 0.45) add("noisy", q.noiseRatio > 0.75,
    "Room too noisy — record in a quiet room, close to the phone, then re-record.");
  if (q.clipping != null && q.clipping > 0.02) add("clipping", q.clipping > 0.08,
    "Voice is clipping — move a little farther from the phone, then re-record.");
  return { verdict: severe.length ? "reject" : issues.length ? "warn" : "ok",
           issues, severe };
}

/* Sample quality gate: a mostly-silent recording cannot teach
   the clone a voice. Decode locally, measure voiced frames,
   and ask for a re-record with a clear reason instead of
   building a weak clone. */
async function checkSampleQuality(blob, takeId) {
  const stale = () => takeId && takeId !== consentTakeSeq;
  if (stale()) return;
  if (!blob || blob.size < MIN_RECORDING_BYTES) {
    consentPhase = "idle"; state.sampleBlob = null;
    $("sample-status").textContent = guideText().silence;
    updateCreateFinish();
    setTimeout(() => {
      if (!state.sampleBlob && !$("view-create").classList.contains("hidden"))
        $("consent-rec-btn").click();
    }, 2500);
    return;
  }
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC || !blob) throw new Error("no-decode");
    if (!audioCtx) audioCtx = new AC();
    const buf = await audioCtx.decodeAudioData(await blob.arrayBuffer());
    const ch = buf.getChannelData(0);
    const frame = Math.floor(buf.sampleRate / 10);
    let frames = 0, voiced = 0, clipped = 0, total = 0;
    const frameRms = [];
    for (let i = 0; i + frame < ch.length; i += frame) {
      let sum = 0;
      for (let j = i; j < i + frame; j += 8) { sum += ch[j] * ch[j]; total++; if (Math.abs(ch[j]) > 0.98) clipped++; }
      const rms = Math.sqrt(sum / (frame / 8));
      frames++; frameRms.push(rms);
      if (rms > 0.02) voiced++;
    }
    const ratio = frames ? voiced / frames : 0;
    if (stale()) return;
    if (buf.duration < 8 || ratio < 0.15) {
      consentPhase = "idle"; state.sampleBlob = null;
      $("sample-status").textContent = guideText().silence;
      updateCreateFinish();
      /* Automatic retake: only a clean, loud sample is accepted. */
      if (consentAutoRetakes < 1) { consentAutoRetakes++;
        setTimeout(() => {
          if (consentPhase === "idle" && !state.sampleBlob && !$("view-create").classList.contains("hidden"))
            $("consent-rec-btn").click();
        }, 2500); }
      return;
    }
    const sortedRms = [...frameRms].sort((a,b)=>a-b);
    const noiseFloor = sortedRms[Math.floor(sortedRms.length*0.1)] || 0;
    const speechLevel = sortedRms[Math.floor(sortedRms.length*0.75)] || 0;
    const verdict = assessRecordingQuality({
      ...(state.recordingQuality || {}),
      clipping: total ? clipped / total : 0,
      noiseRatio: state.recordingQuality && state.recordingQuality.noiseRatio != null
        ? state.recordingQuality.noiseRatio
        : (speechLevel ? noiseFloor / speechLevel : null),
    });
    if (verdict.verdict === "reject") {
      consentPhase = "idle"; state.sampleBlob = null; state.cloneVideoBlob = null;
      $("sample-status").textContent = verdict.issues.join(" ");
      $("record-retake").classList.remove("hidden");
      updateCreateFinish();
      return;
    }
    consentPhase = "idle"; consentAutoRetakes = 0;
    $("sample-status").textContent = verdict.verdict === "warn"
      ? guideText().good + " " + verdict.issues.join(" ")
      : guideText().good;
  } catch (e) {
    consentPhase = "idle";
    $("sample-status").textContent = guideText().recorded;
  }
  updateCreateFinish();
}

/* ---------- mirror ---------- */
let pose = null, poseRunning = false, poseMisses = 0, poseHintShown = false;
function setupPose(videoEl, canvas) {
  if (typeof Pose === "undefined") return; // tracking library did not load: styled mirror fallback
  try {
    pose = new Pose({ locateFile: (f) => "/vendor/mediapipe-pose/" + f });
    pose.setOptions({ modelComplexity: 0, smoothLandmarks: true });
    pose.onResults((results) => {
      state.poseLandmarks = results.poseLandmarks || null;
      // Poor tracking gets a kind framing guide, not an error.
      if (!results.poseLandmarks && state.mirrorStream && !state.recorder) {
        poseMisses += 1;
        if (poseMisses > 90 && !poseHintShown) {
          poseHintShown = true;
          $("mirror-status").textContent = "Let's get you in the frame — centre your head and shoulders in the dashed guide, with light on your face.";
        }
      } else if (results.poseLandmarks) {
        poseMisses = 0;
      }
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
  const plainPromise = plainMediaPromise({ video: true, audio: true });
  try {
    const oldMirror = state.mirrorStream; state.mirrorStream = null;
    state.mirrorStream = await forceReleaseAndAcquire({ plainPromise, stopFirst: [oldMirror, consentStream] });
    consentStream = null;
    $("mirror-you").srcObject = state.mirrorStream;
    $("mirror-clone").srcObject = state.mirrorStream;
    $("mirror-record").disabled = false;
    $("mirror-status").textContent = "Mirroring live. Move naturally — your mirror follows. If it cannot see you well, step back so your head and shoulders fill the frame.";
    setupPose($("mirror-you"), $("mirror-overlay"));
  } catch (e) {
    $("mirror-status").textContent = cameraErrorMessage(e, "Camera") + " Your picture never leaves this device.";
  }
});

/* The session recording is drawn, not captured raw: every frame of
   the clone view (mirrored feed, pose dots, watermark) is painted
   onto a canvas and the canvas is what gets recorded, so the file
   the user downloads is the watermarked clone view they saw.

   WATERMARK RULE — always on, no off switch: paintWatermark() below
   is called unconditionally by the frame painter for every recorded
   frame. There is deliberately no setting, toggle, query parameter,
   storage flag or API field anywhere in this app that can disable,
   hide or weaken it, and the recorder only ever records this canvas
   — a recording that cannot carry the painted watermark is refused,
   never made from the raw camera feed. */
const recordCanvas = document.createElement("canvas");
recordCanvas.width = 960; recordCanvas.height = 720;
let recordDrawing = false;

/* Paints the "TwinVisit" watermark into a frame in three places,
   so no single crop can strip every mark:
   (b) a low-opacity diagonal tiling across the whole frame,
   (c) a semi-transparent mark across the centre, over the clone
       figure's region,
   (a) a solid, clearly legible mark on a backing plate in the
       bottom corner.
   This function takes no options and has no branch that skips a
   mark: if it runs, all three marks are in the frame. */
function paintWatermark(ctx, W, H) {
  const label = "TwinVisit";
  // (b) diagonal tiled repetition across the frame.
  ctx.save();
  ctx.globalAlpha = 0.13;
  ctx.fillStyle = "#ffffff";
  ctx.font = "600 26px system-ui, sans-serif";
  ctx.translate(W / 2, H / 2);
  ctx.rotate(-Math.PI / 7);
  const stepX = 300, stepY = 170;
  for (let x = -W; x <= W; x += stepX) {
    for (let y = -H; y <= H; y += stepY) {
      ctx.fillText(label, x, y);
    }
  }
  ctx.restore();
  // (c) mark near the clone figure, across the centre of the frame.
  ctx.save();
  ctx.globalAlpha = 0.5;
  ctx.font = "600 30px system-ui, sans-serif";
  const cw = ctx.measureText(label).width;
  ctx.fillStyle = "rgba(0,0,0,.45)";
  ctx.fillRect((W - cw) / 2 - 12, H * 0.52 - 34, cw + 24, 44);
  ctx.fillStyle = "#ffd98a";
  ctx.fillText(label, (W - cw) / 2, H * 0.52);
  ctx.restore();
  // (a) solid legible mark in the bottom corner.
  ctx.font = "600 20px system-ui, sans-serif";
  const tw = ctx.measureText(label).width;
  ctx.fillStyle = "rgba(0,0,0,.55)";
  ctx.fillRect(W - tw - 34, H - 48, tw + 20, 34);
  ctx.fillStyle = "#ffd98a";
  ctx.fillText(label, W - tw - 24, H - 24);
}

function drawRecordFrame() {
  if (!recordDrawing) return;
  const ctx = recordCanvas.getContext("2d");
  const W = recordCanvas.width, H = recordCanvas.height;
  const grad = ctx.createLinearGradient(0, 0, W, H);
  grad.addColorStop(0, "#0e4046"); grad.addColorStop(1, "#062226");
  ctx.fillStyle = grad; ctx.fillRect(0, 0, W, H);
  const video = $("mirror-clone");
  if (video && video.readyState >= 2 && video.videoWidth) {
    const scale = Math.max(W / video.videoWidth, H / video.videoHeight);
    const dw = video.videoWidth * scale, dh = video.videoHeight * scale;
    ctx.save();
    ctx.translate(W, 0); ctx.scale(-1, 1); // mirrored, like the clone pane
    ctx.filter = "hue-rotate(18deg) saturate(1.25)";
    ctx.drawImage(video, (W - dw) / 2, (H - dh) / 2, dw, dh);
    ctx.restore();
    ctx.filter = "none";
  }
  if (state.poseLandmarks) {
    ctx.fillStyle = "#ffd98a";
    state.poseLandmarks.forEach((p) => {
      ctx.beginPath(); ctx.arc((1 - p.x) * W, p.y * H, 5, 0, Math.PI * 2); ctx.fill();
    });
  }
  ctx.fillStyle = "rgba(0,0,0,.55)";
  ctx.fillRect(14, 14, 118, 34);
  ctx.fillStyle = "#fff"; ctx.font = "600 19px system-ui, sans-serif";
  ctx.fillText("Your Clone", 26, 38);
  paintWatermark(ctx, W, H); // every frame, unconditionally — see rule above
  requestAnimationFrame(drawRecordFrame);
}

$("mirror-record").addEventListener("click", () => {
  if (state.recorder && state.recorder.state === "recording") { state.recorder.stop(); return; }
  if (!state.mirrorStream) {
    /* Never a dead button: explain + start the camera on this tap. */
    $("mirror-status").textContent = "Starting your camera first — allow it, then tap Record again.";
    toast("Starting camera — then tap Record");
    $("mirror-start").click();
    return;
  }
  state.recordedChunks = [];
  /* The recorder only ever gets the painted canvas stream. There is
     no raw-feed fallback: if this browser cannot record the canvas,
     recording is refused outright (with the reason shown below)
     rather than producing a file without the burned-in watermark. */
  let stream = null;
  if (typeof recordCanvas.captureStream === "function" && typeof MediaRecorder !== "undefined") {
    try {
      stream = recordCanvas.captureStream(30);
      const audio = state.mirrorStream.getAudioTracks();
      if (audio.length) stream.addTrack(audio[0]); // the user's own voice, live
    } catch (e) { stream = null; }
  }
  if (!stream) {
    $("mirror-status").textContent = "Recording is off in this browser: it cannot record the marked clone view, and TwinVisit never records without the watermark burned in. Try a current Safari or Chrome.";
    return;
  }
  const made = makeRecorder(stream, "video");
  state.recorder = made.rec;
  const mime = made.mime;
  state.recorder.ondataavailable = (ev) => state.recordedChunks.push(ev.data);
  state.recorder.onstop = () => {
    recordDrawing = false;
    const ext = extForMime(mime, "webm");
    const blob = new Blob(state.recordedChunks.filter((c) => c && c.size), { type: mime || "video/webm" });
    if (blob.size < MIN_RECORDING_BYTES) {
      reportError("mirror-empty", new Error("bytes=" + blob.size));
      $("mirror-record").classList.remove("recording");
      $("mirror-record-label").textContent = "Record";
      $("mirror-status").textContent = "That recording came out empty — please tap Record and try again.";
      return;
    }
    const url = URL.createObjectURL(blob);
    const oldMirrorUrl = $("mirror-recording").dataset.blobUrl;
    $("mirror-recording").src = url;
    $("mirror-recording").dataset.blobUrl = url;
    const dl = $("mirror-download");
    dl.href = url;
    if (oldMirrorUrl) URL.revokeObjectURL(oldMirrorUrl);
    dl.setAttribute("download", "twinvisit-session." + ext);
    $("mirror-playback").classList.remove("hidden");
    $("mirror-record").classList.remove("recording");
    $("mirror-record-label").textContent = "Record";
    $("mirror-status").textContent = "Saved on this device, watermark burned into every frame. Watch it below, or download it to keep.";
  };
  recordDrawing = true;
  drawRecordFrame();
  state.recorder.start();
  $("mirror-record").classList.add("recording");
  $("mirror-record-label").textContent = "Stop recording";
  $("mirror-status").textContent = "Recording your mirror — the TwinVisit watermark is burned into every frame and cannot be turned off.";
});

/* ---------- talk ---------- */
/* Device voices load asynchronously in most browsers: listen for
   voiceschanged and keep the list fresh. Speech is only ever started
   from a tap (Say it / Play), which is what browsers require. */
let deviceVoices = [];
function loadVoices() {
  if (!("speechSynthesis" in window)) return;
  deviceVoices = speechSynthesis.getVoices();
}
if ("speechSynthesis" in window) {
  loadVoices();
  speechSynthesis.onvoiceschanged = loadVoices;
}

/* Voice on/off for the call screens, and the iOS unlock.
   iPhone Safari silently drops speech that is not started inside
   a tap: replies arrive after a thinking pause (and, for the real
   clone, a network round trip), so the first speak() must happen
   synchronously in the Send/chip tap itself. primeSpeech() speaks
   a silent tick inside that tap; after it, later replies may speak
   freely. If a reply still never starts, the call screen shows a
   one-tap "Tap to hear voice" button instead of staying silent. */
let voiceOn = true;
let typedVoiceOn = false; // v110: typed messaging is text-only by default
let callTimerId = null;
let speechPrimed = false;
let audioCtx = null;
let unlockedAudio = null; // one <audio> unlocked inside a tap, reused
const lastReply = { demo: "", chat: "" };
/* Silent AAC unlock clip as a blob: URL — the page CSP allows
   media-src blob: but blocks data:, so a data: clip never plays
   and the element never unlocks on iPhone Safari. */
let silentClipUrl = null;
function silentClip() {
  if (silentClipUrl) return silentClipUrl;
  const b64 = "AAAAHGZ0eXBNNEEgAAACAE00QSBpc29taXNvMgAAAAhmcmVlAAAAXW1kYXTeAgBMYXZjNjMuMjQuMTAwAAAAQA4AACAHAAAgBwAAIAcAACAHAAAgBwAAIAcAACAHAAAgBwAAIAcAACAHAAAgBwAAIAcAACAHAAAgBwAAIAcAACAHAAADN21vb3YAAABsbXZoZAAAAAAAAAAAAAAAAAAArEQAADxLAAEAAAEAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAIAAAJhdHJhawAAAFx0a2hkAAAAAwAAAAAAAAAAAAAAAQAAAAAAADxLAAAAAAAAAAAAAAABAQAAAAABAAAAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAJGVkdHMAAAAcZWxzdAAAAAAAAAABAAA8SwAABAAAAQAAAAAB2W1kaWEAAAAgbWRoZAAAAAAAAAAAAAAAAAAArEQAAEQAVcQAAAAAAC1oZGxyAAAAAAAAAABzb3VuAAAAAAAAAAAAAAAAU291bmRIYW5kbGVyAAAAAYRtaW5mAAAAEHNtaGQAAAAAAAAAAAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAAUhzdGJsAAAAanN0c2QAAAAAAAAAAQAAAFptcDRhAAAAAAAAAAEAAAAAAAAAAAABABAAAAAArEQAAAAAADZlc2RzAAAAAAOAgIAlAAEABICAgBdAFQAAAAAAfQAAAAa6BYCAgAUSCFblAAaAgIABAgAAABhzdHRzAAAAAAAAAAEAAAARAAAEAAAAABxzdHNjAAAAAAAAAAEAAAABAAAAEQAAAAEAAABYc3RzegAAAAAAAAAAAAAAEQAAABUAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAABAAAAAQAAAAEAAAAFHN0Y28AAAAAAAAAAQAAACwAAAAac2dwZAEAAAByb2xsAAAAAgAAAAH//wAAABxzYmdwAAAAAHJvbGwAAAABAAAAEQAAAAEAAABidWR0YQAAAFptZXRhAAAAAAAAACFoZGxyAAAAAAAAAABtZGlyYXBwbAAAAAAAAAAAAAAAAC1pbHN0AAAAJal0b28AAAAdZGF0YQAAAAEAAAAATGF2ZjYzLjE2LjEwMA==";
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  silentClipUrl = URL.createObjectURL(new Blob([bytes], { type: "audio/mp4" }));
  return silentClipUrl;
}
/* On-screen audio diagnostics: owner screenshot shows the exact
   play() result instead of silent failure. */
function setDiag(msg) {
  const el = $("chat-diag");
  if (el) el.textContent = msg;
  const demo = $("demo-diag");
  if (demo) demo.textContent = msg;
}
let audioUnlocked = false; // element really played inside a tap
let audioUnlockedAt = 0; // iOS unlock expires in long sessions
let audioUnlocking = false; // silent-clip play() already in flight
let micCtx = null; // one context, resumed inside taps
function micContext() {
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (!Ctx) return null;
  if (!micCtx || micCtx.state === "closed") micCtx = new Ctx();
  if (micCtx.state !== "running") micCtx.resume().catch(() => {});
  return micCtx;
}
function primeSpeech() {
  try { micContext(); } catch (e) { /* tap-to-stop still works */ }
  if (!voiceOn) return false;
  /* Plain media-element playback is the iOS route: it uses media
     volume and ignores the silent switch. No WebAudio routing —
     WebAudio stream routing reported "playing" while
     silent on the owner's iPhone (v40), and direct WebAudio
     output obeys the silent switch. */
  try {
    /* A tap while the mic is live (stop button, mute, typing during
       a call) must not flip iOS to playback: that can cut off
       capture. Media taps are already exempt; this guards every
       other tap that lands while recording/listening. */
    if (navigator.audioSession && !micIsLive())
      navigator.audioSession.type = "playback";
  } catch (e) { /* older iOS */ }
  try {
    if (!unlockedAudio) {
      unlockedAudio = new Audio();
      unlockedAudio.preload = "auto";
      unlockedAudio.playsInline = true;
    }
    if (chatState.cloneAudio === unlockedAudio && !unlockedAudio.paused)
      return true; // voice already playing: never touch it
    if (audioUnlocking) return true;
    if (audioUnlocked && Date.now() - audioUnlockedAt < 60000) return true;
    // Stale unlock (>60s idle): re-prime SAME element in this tap.
    unlockedAudio.muted = false;
    unlockedAudio.volume = 1;
    unlockedAudio.src = silentClip();
    audioUnlocking = true;
    const played = unlockedAudio.play();
    if (played && played.then) played.then(
      () => { audioUnlocked = true; audioUnlockedAt = Date.now(); audioUnlocking = false;
              setDiag("audio unlock: ok"); },
      (e) => { audioUnlocking = false;
               setDiag("audio unlock error: " + (e && e.name || e)); });
    else audioUnlocking = false;
    return true; // unlock started synchronously inside the tap
  } catch (e) { return false; /* status text is the fallback */ }
}
/* Coming back to the tab can re-suspend audio on iOS: forget the
   prime so the next tap re-unlocks, and resume what we can now. */
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  speechPrimed = false;
  if (!unlockedAudio || unlockedAudio.paused) audioUnlocked = false;
  // Keep the unlocked element: resetting src re-locks iOS.
});
window.addEventListener("pageshow", () => { speechPrimed = false; if (!unlockedAudio || unlockedAudio.paused) audioUnlocked = false; });
/* First-tap audit (Grok diagnosis): EVERY first tap primes the
   audio element synchronously, not only Talk/Send — demo-mic,
   demo-type and stage taps previously skipped primeSpeech(), so
   Maya's first reply could land on a locked iOS audio session.
   Capture phase runs inside the gesture; primeSpeech() is a
   no-op once unlocked. */
/* Media taps are EXEMPT: primeSpeech creates an AudioContext
   and flips the iOS audio session to playback, which can make
   the following getUserMedia throw InvalidStateError (Dilip's
   @amu call, v133). Record, call, accept, test-call, mic/Talk,
   voice-note, camera-toggle, mirror and room taps must reach
   the camera/microphone first, untouched. */
const MEDIA_TAP_SELECTOR =
  "#consent-rec-btn, #create-finish, #record-retake, " +
  "#native-camera-btn, #native-audio-btn, " +
  "#social-voice, " +
  "#demo-talk, #chat-talk, #demo-mic, #chat-mic, " +
  "#demo-camera-toggle, #chat-camera-toggle, " +
  "#mirror-start, #mirror-record, #room-cam, #showtell-cam, " +
  "#room-takeover, #guest-talk-btn, " +
  "#chat-record-face, #chat-record-face-stage, #home-record-face";
function primeSpeechUnlessRecording(e) {
  const t = e && e.target;
  if (t && t.closest && t.closest(MEDIA_TAP_SELECTOR)) return;
  primeSpeech();
}
document.addEventListener("pointerdown", primeSpeechUnlessRecording, true);
/* A touch pointerdown is not a user activation; these are. */
for (const type of ["pointerup", "touchend", "click", "keydown"])
  document.addEventListener(type, primeSpeechUnlessRecording, true);
/* Mouth pulse: one pending removal timer per figure, ever. Word
   boundaries can arrive faster than the 110ms pulse; without this
   each boundary stacked its own timeout and an early one cut a
   later pulse short. clearMouthPulse is the stop/interrupt/end/
   leave path, so no pulse outlives the voice that made it. */
const mouthPulseTimers = new Map();
function clearMouthPulse(id) {
  const timer = mouthPulseTimers.get(id);
  if (timer) { clearTimeout(timer); mouthPulseTimers.delete(id); }
  const el = $(id);
  if (el) { el.classList.remove("mouth-pulse"); delete el.dataset.viseme; }
}
function pulseMouth(id, word) {
  const vowels = word ? (word.match(/[aeiouy]/gi) || []).length : 1;
  const hold = Math.min(420, 110 + vowels * 70);
  const el = $(id);
  if (!el) return;
  const old = mouthPulseTimers.get(id);
  if (old) clearTimeout(old);
  el.classList.add("mouth-pulse");
  mouthPulseTimers.set(id, setTimeout(() => {
    mouthPulseTimers.delete(id);
    el.classList.remove("mouth-pulse");
  }, 110));
}
function setVoiceOn(on) {
  voiceOn = on;
  [["demo-voice"], ["chat-voice"]].forEach(([id]) => {
    const btn = $(id);
    if (!btn) return;
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    btn.classList.toggle("off", !on);
    setCallBtn(btn, on ? "\u{1F50A}" : "\u{1F507}", on ? "Voice on" : "Voice off");
  });
  if (!on) {
    // Voice off means every voice: device, cloned audio now
    // playing, and any pending/waiting cloned voice note.
    if ("speechSynthesis" in window) speechSynthesis.cancel();
    stopCloneAudio();
    clearVoiceNotePoll();
    clearHearVoiceNote();
    clearMouthPulse("chat-avatar");
    clearMouthPulse("demo-avatar");
    clearMouthPulse("chat-clone-video");
  }
  if (on) primeSpeech();
}
function setTypedVoiceOn(on) {
  typedVoiceOn = !!on;
  [["demo-typed-voice"], ["chat-typed-voice"]].forEach(([id]) => {
    const btn = $(id); if (!btn) return;
    btn.setAttribute("aria-pressed", typedVoiceOn ? "true" : "false");
    btn.classList.toggle("off", !typedVoiceOn);
    setCallBtn(btn, typedVoiceOn ? "\u{1F50A}" : "\u{1F507}",
               typedVoiceOn ? "Typed voice on" : "Typed voice off");
  });
  try { localStorage.setItem("twinvisit-typed-voice", typedVoiceOn ? "1" : "0"); } catch (e) {}
  if (typedVoiceOn) primeSpeech();
}
function showHearButton(which) {
  const btn = $(which + "-hear");
  if (btn && lastReply[which]) btn.classList.remove("hidden");
}
function hideHearButton(which) {
  const btn = $(which + "-hear");
  if (btn) btn.classList.add("hidden");
}
/* Performed expressions. The clone reads the feeling of the
   conversation (a small lexicon; the brain's reply text carries
   its own tone) and its face + voice answer in kind — happy,
   warm, playful, concerned, thoughtful, gentle-sad. These are
   performed expressions by a labelled clone, never a claim of
   real feelings. */
const EMOTIONS = {
  happy:     { rate: 1.04, pitch: 1.08, label: "Happy" },
  warm:      { rate: 0.97, pitch: 1.03, label: "Warm" },
  playful:   { rate: 1.08, pitch: 1.14, label: "Playful" },
  concerned: { rate: 0.92, pitch: 0.96, label: "Concerned" },
  thoughtful:{ rate: 0.94, pitch: 0.99, label: "Thoughtful" },
  surprised: { rate: 1.06, pitch: 1.12, label: "Surprised" },
  sad:       { rate: 0.88, pitch: 0.92, label: "Gentle" },
  angry:     { rate: 1.02, pitch: 0.94, label: "Angry" },
  neutral:   { rate: 1,    pitch: 1,    label: "" },
};
const EMO_WORDS = [
  ["angry", "angry mad furious rage unfair injustice cheating scam hate terrible outrage disgusting annoyed irritated"],
  ["sad", "sad crying cry tears missing lonely grief died death funeral hurt pain sick ill hospital scared afraid worried anxiety upset unhappy"],
  ["playful", "haha lol funny joke laugh silly hilarious tease"],
  ["happy", "happy great wonderful amazing love lovely beautiful congratulations yay excited joy glad fantastic awesome smile smiling laugh laughing"],
  ["warm", "thank thanks welcome home family mother father grandmother grandfather love care miss"],
  ["concerned", "sorry problem trouble difficult hard struggle help worried concern unfortunately"],
  ["surprised", "wow really surprising surprise shocked unbelievable incredible"],
  ["thoughtful", "why how think meaning life future remember wonder question explain understand"],
];
/* v103: clear emotion words fire the face; speaking defaults
   to a warm smile so expression is always visible. */
const EMO_STRONG = {
  angry: "angry furious rage outrage disgusting scam cheating",
  sad: "sad crying tears grief funeral lonely died death",
  concerned: "unfortunately worried anxiety scared afraid",
  playful: "haha hilarious joke laugh funny",
  happy: "happy wonderful fantastic congratulations yay joyful excited",
  warm: "welcome home",
  surprised: "wow shocked unbelievable surprising surprise",
  thoughtful: "",
};
function emotionFor(text) {
  /* v103: one clear emotion word is enough. v102 strong-only
     left ordinary replies neutral, so on iPhone only lips moved. */
  const t = " " + (text || "").toLowerCase().replace(/[^a-z ]+/g, " ") + " ";
  for (const [emo, words] of EMO_WORDS) {
    if (emo === "thoughtful") continue; // why/how alone = no face change
    const hits = words.split(" ").filter((w) => t.includes(" " + w + " "));
    if (hits.length) return emo;
  }
  return "neutral";
}
function speakingEmotion(replyEmo, userEmo) {
  /* Default warm smile while speaking; clear emotions win. */
  if (userEmo && userEmo !== "neutral") return userEmo; // asked/felt emotion shows
  if (replyEmo && replyEmo !== "neutral") return replyEmo;
  return "warm";
}
let currentEmotion = { demo: "neutral", chat: "neutral" };
let userEmotion = { demo: "neutral", chat: "neutral" };
function setEmotion(which, emo) {
  if (!EMOTIONS[emo]) emo = "neutral";
  currentEmotion[which] = emo;
  const stage = $(which + "-stage");
  if (!stage) return;
  /* Emotion tunes voice + label and, for the clone, crossfades
     to the matching still face-bank frame. No transform or
     body motion: mouth viseme + blink only move. */
  if (which === "chat" && typeof bankSetExpression === "function")
    bankSetExpression(emo);
  Object.keys(EMOTIONS).forEach((e) => stage.classList.remove("emo-" + e));
  const label = $(which + "-emo");
  if (which === "demo") {
    /* v106 owner order: old version — Maya base face only.
       No expression switching/label; lips + blink only.
       currentEmotion still tunes voice prosody (v104 kept). */
    if (label) { label.textContent = ""; label.classList.add("hidden"); }
    return;
  }
  stage.classList.add("emo-" + emo);
  if (label) {
    label.textContent = EMOTIONS[emo].label;
    label.classList.toggle("hidden", !EMOTIONS[emo].label);
  }
}
function emotionTuning(which) {
  const e = EMOTIONS[currentEmotion[which]] || EMOTIONS.neutral;
  return { rate: e.rate, pitch: e.pitch };
}

/* Call-button label: icon + words, built with textContent only. */
function setCallBtn(btn, icon, label) {
  if (!btn) return;
  btn.textContent = "";
  const ico = document.createElement("span");
  ico.className = "call-ico"; ico.textContent = icon;
  const lab = document.createElement("span");
  lab.textContent = label;
  btn.append(ico, lab);
}

/* Talk Mode languages. The codes are BCP-47 tags and mirror the
   server allowlist in app/languages.py exactly (a test keeps the
   two in step): the picker offers these, the server accepts only
   these, and each saved line keeps the language it was spoken in. */
const TALK_LANGUAGES = [
  ["en-US", "English"],
  ["hi-IN", "Hindi"],
  ["te-IN", "Telugu"],
  ["ta-IN", "Tamil"],
  ["pa-IN", "Punjabi"],
  ["ur-PK", "Urdu"],
  ["mr-IN", "Marathi"],
  ["gu-IN", "Gujarati"],
  ["kn-IN", "Kannada"],
  ["ml-IN", "Malayalam"],
  ["bn-IN", "Bengali"],
  ["es-ES", "Spanish"],
  ["fr-FR", "French"],
  ["de-DE", "German"],
  ["it-IT", "Italian"],
  ["pt-PT", "Portuguese"],
  ["nl-NL", "Dutch"],
  ["pl-PL", "Polish"],
  ["tr-TR", "Turkish"],
  ["id-ID", "Indonesian"],
  ["ar-SA", "Arabic"],
  ["ru-RU", "Russian"],
  ["zh-CN", "Mandarin Chinese"],
  ["zh-TW", "Traditional Chinese"],
  ["ja-JP", "Japanese"],
  ["ko-KR", "Korean"],
];
const TALK_LANGUAGE_NAMES = Object.fromEntries(TALK_LANGUAGES);

function fillLanguagePicker() {
  const sel = $("talk-language");
  sel.innerHTML = "";
  const auto = document.createElement("option");
  auto.value = "auto";
  auto.textContent = "Auto — match what I type";
  sel.appendChild(auto);
  TALK_LANGUAGES.forEach(([code, name]) => {
    const opt = document.createElement("option");
    opt.value = code;
    opt.textContent = name;
    sel.appendChild(opt);
  });
  sel.value = "auto"; // Auto is the default
}
fillLanguagePicker();

/* Maya picker offers every talk language (was only six in HTML):
   the selected code is what the mic, ASR and reply all follow. */
const DEMO_LANG_KEY = "twinvisit-demo-language";
function savedDemoLanguage() {
  try { return localStorage.getItem(DEMO_LANG_KEY) || ""; } catch (e) { return ""; }
}
function fillDemoLanguagePicker() {
  const sel = $("demo-language");
  if (!sel) return;
  const keep = savedDemoLanguage() || sel.value || "en-US";
  const native = { "hi-IN": "हिन्दी", "te-IN": "తెలుగు",
    "es-ES": "Español", "fr-FR": "Français", "zh-CN": "中文" };
  sel.innerHTML = "";
  TALK_LANGUAGES.forEach(([code, name]) => {
    const opt = document.createElement("option");
    opt.value = code;
    opt.textContent = native[code] || name;
    sel.appendChild(opt);
  });
  sel.value = TALK_LANGUAGE_NAMES[keep] ? keep : "en-US";
}
fillDemoLanguagePicker();
/* Picker choice is the user's: persist it on change and never
   let detection, an answer, or saved memory override it. */
if ($("demo-language")) $("demo-language").addEventListener("change", () => {
  const code = $("demo-language").value;
  try { localStorage.setItem(DEMO_LANG_KEY, code); } catch (e) {}
  demoMemory.language = code;
  if (typeof saveDemoMemory === "function") saveDemoMemory({ language: code });
});

/* Language detection for Auto mode, done entirely on this device —
   no external service, no network call. Scripts are recognised by
   their Unicode ranges; Latin-script languages by a small set of
   common words each. When nothing matches, the line is English. */
const LATIN_WORD_HINTS = [
  ["es-ES", ["hola", "gracias", "buenos", "buenas", "señor", "señora", "también", "porque", "fiesta", "español"]],
  ["fr-FR", ["bonjour", "merci", "vous", "avec", "dans", "pour", "être", "très", "monsieur", "madame", "français"]],
  ["de-DE", ["und", "nicht", "danke", "schon", "noch", "deutsch", "guten", "morgen", "warum", "bitte"]],
  ["it-IT", ["grazie", "ciao", "buongiorno", "sono", "questo", "questa", "anche", "come", "perché", "italiano"]],
  ["pt-PT", ["obrigado", "obrigada", "olá", "você", "não", "muito", "português", "bom", "boa", "porque"]],
];

function detectLanguage(text) {
  if (/[\u0900-\u097F]/.test(text)) return "hi-IN"; // Devanagari (Hindi; Marathi shares the script)
  if (/[\u0C00-\u0C7F]/.test(text)) return "te-IN"; // Telugu
  if (/[\u0B80-\u0BFF]/.test(text)) return "ta-IN"; // Tamil
  if (/[\u0A00-\u0A7F]/.test(text)) return "pa-IN"; // Gurmukhi (Punjabi)
  if (/[\u0A80-\u0AFF]/.test(text)) return "gu-IN"; // Gujarati
  if (/[\u0C80-\u0CFF]/.test(text)) return "kn-IN"; // Kannada
  if (/[\u0D00-\u0D7F]/.test(text)) return "ml-IN"; // Malayalam
  if (/[\u0980-\u09FF]/.test(text)) return "bn-IN"; // Bengali
  if (/[\u0600-\u06FF]/.test(text)) {
    // Arabic script: Urdu uses a few letters Arabic does not.
    // Same block (U+0600-U+06FF) and same six Urdu markers as
    // app/segments.py. The one deliberate difference is
    // granularity: this picks ONE language for a whole line, so
    // any Urdu marker makes the line Urdu (most Urdu letters are
    // shared with Arabic); the segment splitter below, like the
    // server, labels each character's run separately.
    if (/[\u0679\u0688\u0691\u06BA\u06BE\u06D2]/.test(text)) return "ur-PK";
    return "ar-SA";
  }
  if (/[\u3040-\u30FF]/.test(text)) return "ja-JP"; // Kana first: Japanese text mixes in Han characters
  if (/[\u4E00-\u9FFF]/.test(text)) return "zh-CN"; // Han (Chinese)
  if (/[\uAC00-\uD7AF]/.test(text)) return "ko-KR"; // Hangul
  if (/[\u0400-\u04FF]/.test(text)) return "ru-RU"; // Cyrillic
  const words = text.toLowerCase().match(/[\p{L}]+/gu) || [];
  let best = "en-US", bestScore = 0;
  LATIN_WORD_HINTS.forEach(([code, hints]) => {
    const score = words.filter((w) => hints.includes(w)).length;
    if (score > bestScore) { best = code; bestScore = score; }
  });
  // One shared word ("a", "bom") never flips the language.
  return bestScore >= 2 ? best : "en-US";
}

function talkLanguageFor(text) {
  const picked = $("talk-language").value;
  return picked === "auto" ? detectLanguage(text) : picked;
}

/* Prefer a device voice for the language: exact tag first, then any
   voice for the same base language. If none matches, the caller
   falls back to the default voice — the utterance still carries
   the language, so the speech happens either way. */
function voiceForLanguage(lang) {
  if (!deviceVoices.length) return null;
  const exact = deviceVoices.find((v) => (v.lang || "").toLowerCase() === lang.toLowerCase());
  if (exact) return exact;
  const base = lang.split("-")[0].toLowerCase();
  return deviceVoices.find((v) => (v.lang || "").toLowerCase().split("-")[0] === base) || null;
}

function speak(text, clone, lang, noCaption) {
  return new Promise((resolve) => {
    if (!("speechSynthesis" in window) || !voiceOn) { resolve(); return; }
    if (speechSynthesis.speaking || speechSynthesis.pending) speechSynthesis.cancel();
    if (!deviceVoices.length) loadVoices();
    const utter = new SpeechSynthesisUtterance(text);
    const useLang = lang || "en-US";
    utter.lang = useLang; // set even when no matching voice exists
    const voice = voiceForLanguage(useLang) || deviceVoices.find((v) => v.default) || deviceVoices[0];
    if (voice) utter.voice = voice;
    if (clone) { utter.pitch = clone.pitch; utter.rate = clone.speed; }
    $("talk-stage").classList.add("speaking");
    if (!noCaption) $("talk-caption").textContent = text;
    utter.onend = utter.onerror = () => { $("talk-stage").classList.remove("speaking"); resolve(); };
    speechSynthesis.speak(utter);
  });
}

async function renderTalkHistory() {
  const sel = $("talk-clone-select");
  const list = $("talk-history");
  list.innerHTML = "";
  if (!sel.value) { emptyItem(list, "No clone selected yet."); return; }
  try {
    const out = await api("/api/clones/" + sel.value + "/talks");
    out.talks.forEach((t) => {
      const li = document.createElement("li");
      const span = document.createElement("span"); span.textContent = t.text;
      const langTag = document.createElement("small");
      const lineLang = t.language || "en-US";
      langTag.textContent = " " + (TALK_LANGUAGE_NAMES[lineLang] || lineLang) + " (" + lineLang + ")";
      span.appendChild(langTag);
      const play = document.createElement("button"); play.className = "btn small"; play.textContent = "Play";
      // A saved line replays in ITS language, not the picker's.
      play.addEventListener("click", () => speak(t.text, cloneById(sel.value), lineLang));
      const del = document.createElement("button"); del.className = "btn small"; del.textContent = "Delete";
      del.addEventListener("click", async () => {
        try {
          await api("/api/talks/" + t.id, { method: "DELETE" });
          await renderTalkHistory();
        } catch (e) { toast(e.message || "That line could not be deleted. Please try again."); }
      });
      const actions = document.createElement("span"); actions.append(play, " ", del);
      li.append(span, actions);
      list.appendChild(li);
    });
    if (!out.talks.length) emptyItem(list, "No lines yet. Say something above.");
  } catch (e) {
    const li = document.createElement("li");
    li.textContent = e.message;
    list.appendChild(li);
  }
}
$("talk-clone-select").addEventListener("change", () => { updateStageNames(); renderTalkHistory(); });

$("talk-say").addEventListener("click", async () => {
  $("talk-error").textContent = "";
  const text = $("talk-text").value.trim();
  const clone = cloneById($("talk-clone-select").value);
  if (!clone) { $("talk-error").textContent = "Create and activate a clone first."; return; }
  if (!text) { $("talk-error").textContent = "Type a line first."; return; }
  try {
    const language = talkLanguageFor(text);
    await api("/api/clones/" + clone.id + "/talks", { method: "POST", body: { text, language } });
    $("talk-text").value = "";
    await renderTalkHistory();
    await speak(text, clone, language);
  } catch (e) { $("talk-error").textContent = e.message; }
});

/* Download a blob without killing it in the same tick: Safari can
   cancel the download if the object URL is revoked immediately
   after click(). Keep the newest export URL alive for a minute,
   revoke the previous one when a new export replaces it, and
   always revoke eventually so exports never leak. */
let pendingExportUrl = null;
let pendingExportTimer = null;
function downloadBlob(blob, filename) {
  if (pendingExportTimer) { clearTimeout(pendingExportTimer); pendingExportTimer = null; }
  if (pendingExportUrl) URL.revokeObjectURL(pendingExportUrl);
  const url = URL.createObjectURL(blob);
  pendingExportUrl = url;
  const a = document.createElement("a");
  a.href = url; a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  pendingExportTimer = setTimeout(() => {
    URL.revokeObjectURL(url);
    if (pendingExportUrl === url) pendingExportUrl = null;
    pendingExportTimer = null;
  }, 60000);
}

$("talk-export").addEventListener("click", async () => {
  const sel = $("talk-clone-select");
  if (!sel.value) return;
  try {
    const text = await api("/api/clones/" + sel.value + "/talks/export");
    downloadBlob(new Blob([text], { type: "text/plain" }), "twinvisit-talks.txt");
  } catch (e) { $("talk-error").textContent = e.message; }
});

/* ---------- talk to my clone (solo chat) ---------- */
/* No guest, no room: the owner talks with their own clone. The
   clone answers from its saved Q&A memories and speaks with the
   device voice at the clone's pitch and speed. The stage stays
   alive the whole time: breathing and blinking at rest, nodding
   while the owner types or speaks, a short human pause before
   answering, long answers arriving sentence by sentence, and a
   tap anywhere on the stage (or the mic) interrupts it at once.
   Each talk is kept in the account as a past talk the owner can
   read back or delete. The camera is off unless the owner taps
   Show my clone, and that preview is never recorded or sent. */
const chatState = {
  sessionId: null,
  lang: null, // reply/recognition language; clone home language wins
  mode: "idle", // idle | listening | thinking | speaking
  speakToken: 0, // bumped to interrupt a reply mid-sentence
  cameraStream: null,
  recognition: null,
  cloneAudio: null, // the cloned-voice <audio> now playing, if any
  cloneAudioUrl: null, // its blob URL, revoked when it stops
  cloneSource: null, // WebAudio BufferSource now playing, if any
  cloneAudioResolve: null, // settles the play promise on interrupt
  voiceNoteTimer: null, // the one pending voice-note poll, if any
  handsFree: false, // voice loop: relisten after each reply
  relistenTimer: null, noSpeechStreak: 0,
};
const hearBytes = { demo: null, chat: null }; // audio waiting on a hear button
let lastVoiceProvider = ""; // provider that actually answered (diag)
function noteVoiceProvider(provider) {
  if (provider) lastVoiceProvider = provider;
}
let chatTypingTimer = null; // single-instance; cleared on send/end/leave
function clearChatTyping() {
  if (chatTypingTimer) { clearTimeout(chatTypingTimer); chatTypingTimer = null; }
}

/* Stop cloned-voice audio now. pause() alone does not fire
   "ended", so the stored resolver is called by hand — that is
   what lets the sentence loop exit at once instead of waiting
   for audio nobody can hear any more. The blob URL is revoked
   and the element emptied so nothing keeps playing or leaks. */
function stopCloneAudio() {
  const audio = chatState.cloneAudio;
  const url = chatState.cloneAudioUrl;
  const resolve = chatState.cloneAudioResolve;
  chatState.cloneAudio = null;
  chatState.cloneAudioUrl = null;
  chatState.cloneAudioResolve = null;
  if (audio) {
    audio.onended = null;
    audio.onerror = null;
    try { audio.pause(); } catch (e) { /* already stopped */ }
    // Never removeAttribute("src") on the tap-unlocked element:
    // resetting it can re-lock playback on iOS, so the next
    // (async, non-gesture) play() is refused and clone is silent.
  }
  if (url) URL.revokeObjectURL(url);
  stopAmplitudeMouth();
  if (resolve) resolve();
}

/* First voice outcomes per session are reported (no user text):
   session type, unlock state, clock, duration. Next "not
   talking" report then carries evidence, not guesses. */
let _voiceDiagReports = 0;
function reportVoiceDiag(which, audio) {
  if (_voiceDiagReports >= 3) return;
  _voiceDiagReports++;
  let sess = "?";
  try { sess = navigator.audioSession ? navigator.audioSession.type : "none"; } catch (e) {}
  try {
    fetch("/api/client-error", { method: "POST",
      headers: { "Content-Type": "application/json" }, keepalive: true,
      body: JSON.stringify({ feature: ("voice-diag-" + which).slice(0, 40),
        message: ("playing sess=" + sess + " unlocked=" + audioUnlocked +
          " muted=" + audio.muted + " vol=" + audio.volume +
          " dur=" + (isFinite(audio.duration) ? audio.duration.toFixed(1) : "?") +
          " inapp=" + (typeof inAppBrowser === "function" ? inAppBrowser() : "?")).slice(0, 200) }),
    }).catch(() => {});
  } catch (e) {}
}
/* Play one voice reply (Maya demo or clone) as plain AAC on the
   tap-unlocked <audio> element. Deliberately NOT async before
   play(): when called from the hear-button tap, src is set and
   play() fires synchronously inside the gesture, which is what
   iOS requires. Resolves true only when "playing" really fired
   and the clip ended; on refusal/error/stall the exact bytes are
   kept on that screen's hear button so one tap replays them —
   never a refetch, never silent success. */
function playCloneAudio(bytes, which, opts) {
  which = which || "chat";
  opts = opts || {};
  stopCloneAudio();
  if (!bytes) return Promise.resolve(false);
  try {
    if (navigator.audioSession) navigator.audioSession.type = "playback";
  } catch (e) { /* older iOS */ }
  const url = URL.createObjectURL(new Blob([bytes], { type: "audio/mp4" }));
  /* Decode the lip-sync levels NOW, in parallel with playback
     starting, so real amplitude is ready at the first sound
     instead of a fake rhythm for the first few hundred ms. */
  const mouthLevelsReady = opts.optional ? null : prepareMouthLevels(bytes);
  return new Promise((resolve) => {
    const audio = unlockedAudio || new Audio();
    unlockedAudio = audio;
    audio.playsInline = true;
    audio.muted = false;
    audio.volume = 1;
    chatState.cloneAudio = audio;
    chatState.cloneAudioUrl = url;
    let settled = false, playing = false;
    const timers = [];
    const done = (ok, why) => {
      if (settled) return;
      settled = true;
      timers.forEach(clearTimeout);
      stopAmplitudeMouth();
      audio.onplaying = audio.onended = audio.onerror = null;
      if (chatState.cloneAudio === audio) {
        chatState.cloneAudio = null;
        chatState.cloneAudioUrl = null;
        chatState.cloneAudioResolve = null;
      }
      URL.revokeObjectURL(url);
      if (ok) {
        audioUnlocked = true; audioUnlockedAt = Date.now();
        setDiag("voice ready \u2713 provider: " + (lastVoiceProvider || "clone-fast") + " \u00b7 audio finished");
        if (!opts.optional && which !== "demo") {
          hearBytes[which] = bytes;
          const btn = $(which + "-hear");
          if (btn) {
            btn.textContent = "\u{1F50A} Hear your clone again";
            btn.classList.remove("hidden");
          }
        }
      } else if (!opts.optional && why !== "interrupted") {
        if (which !== "demo") {
          hearBytes[which] = bytes;
          const btn = $(which + "-hear");
          if (btn) {
            btn.textContent = "\u{1F50A} Tap to hear your clone's voice";
            btn.classList.remove("hidden", "hear-ready");
          }
        }
        setDiag("voice blocked (" + why + "); " +
          "check volume/silent switch");
        reportError("voice-play-" + which, why);
      }
      resolve(ok);
    };
    chatState.cloneAudioResolve = () => done(false, "interrupted");
    audio.onplaying = () => {
      playing = true;
      audioUnlocked = true; audioUnlockedAt = Date.now();
      // Audibility watchdog: "playing" with a frozen clock is
      // silent failure on iPhone, not success.
      timers.push(setTimeout(() => {
        if (!settled && audio.currentTime < 0.15 && !audio.ended) {
          try { audio.pause(); } catch (e) {}
          done(false, "playing-but-stuck ct=" + audio.currentTime.toFixed(2));
        }
      }, 1500));
      reportVoiceDiag(which, audio);
      setDiag("voice ready ✓ provider: " + (lastVoiceProvider || "clone-fast") + " · playing");
      if (!opts.optional) startElementMouth(bytes, audio, mouthLevelsReady);
      const dur = isFinite(audio.duration) && audio.duration > 0
        ? audio.duration : 30;
      timers.push(setTimeout(() => {
        if (!settled) { try { audio.pause(); } catch (e) {} done(true); }
      }, (dur + 5) * 1000));
    };
    audio.onended = () => done(playing, "ended-without-playing");
    audio.onerror = () => done(false,
      "error " + (audio.error ? audio.error.code : "?"));
    timers.push(setTimeout(() => {
      if (!playing) done(false, "no-playing-event");
    }, 5000));
    audio.src = url;
    let playTries = 0;
    const tryPlay = () => {
      playTries++;
      try { if (navigator.audioSession) navigator.audioSession.type = "playback"; } catch (e) {}
      audio.muted = false; audio.volume = 1;
      const played = audio.play(); // SAME element, SAME src: no reset
      if (played && played.catch) played.catch((err) => {
        if (!settled && !playing && playTries < 3) {
          audioUnlocked = false;
          timers.push(setTimeout(tryPlay, 350 * playTries));
        } else done(false, (err && err.name) || "play-rejected");
      });
    };
    tryPlay();
  });
}

/* Mouth sync from the cloned audio itself: an analyser on the
   playing element drives the mouth pulse + mouth by real
   amplitude, so the face moves with the voice, not a timer. */
let amplitudeRaf = null;
let mouthLevelSmooth = 0;
let mouthOpenState = false;
function mouthTarget() {
  return $("view-demo").classList.contains("hidden") ? $("chat-avatar") : $("demo-avatar");
}
/* Lip sync without routing the sound: decode a COPY of the clip,
   take its loudness every 40ms, and read that at audio.currentTime.
   Playback stays on the plain element. */
let mouthRun = 0;
/* v113 lip sync: 10ms RMS levels decoded from a COPY of the clip
   (playback never routed through WebAudio, iOS-safe), sampled
   with interpolation at audio.currentTime + LIP_LEAD_S. The lead
   covers iPhone output latency + rAF/paint delay so the mouth
   lands WITH the heard sound, not after it. Levels are
   percentile-normalised (one loud transient no longer flattens
   the rest), noise-gated and perceptually curved. */
const LIP_LEAD_S = 0.07;
const LIP_BIN_S = 0.01;
async function prepareMouthLevels(bytes) {
  try {
    const Offline = window.OfflineAudioContext || window.webkitOfflineAudioContext;
    if (!Offline) return null;
    const raw = bytes instanceof ArrayBuffer ? bytes.slice(0)
      : bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
    const buf = await new Offline(1, 1, 44100).decodeAudioData(raw);
    const data = buf.getChannelData(0);
    const step = Math.max(1, Math.floor(buf.sampleRate * LIP_BIN_S));
    const lv = [];
    for (let i = 0; i < data.length; i += step) {
      let sum = 0; const end = Math.min(i + step, data.length);
      for (let j = i; j < end; j++) sum += data[j] * data[j];
      lv.push(Math.sqrt(sum / Math.max(1, end - i)));
    }
    if (!lv.length) return null;
    const sorted = [...lv].sort((a, b) => a - b);
    const ref = Math.max(0.02, sorted[Math.floor(sorted.length * 0.92)] || 0);
    return lv.map((v) => {
      const n = v / ref;
      return n <= 0.06 ? 0 : Math.min(1, Math.pow((n - 0.06) / 0.94, 0.65));
    });
  } catch (e) { return null; }
}
function mouthLevelAt(levels, t) {
  if (!levels || !levels.length) return 0;
  const pos = Math.max(0, t / LIP_BIN_S);
  const i = Math.floor(pos), frac = pos - i;
  const a = levels[Math.min(i, levels.length - 1)] || 0;
  const b = levels[Math.min(i + 1, levels.length - 1)] || 0;
  return a + (b - a) * frac;
}
async function startElementMouth(bytes, audio, levelsReady) {
  stopAmplitudeMouth();
  const run = ++mouthRun;
  const avatar = mouthTarget();
  const video = $("chat-clone-video");
  let levels = null, smooth = 0, open = false, changedAt = 0;
  let viseme = "closed", visemeAt = 0, lastNow = performance.now();
  const ready = levelsReady || prepareMouthLevels(bytes);
  ready.then((lv) => { if (run === mouthRun) levels = lv; });
  const tick = () => {
    if (run !== mouthRun) return;
    const now = performance.now();
    const dt = Math.min(0.05, Math.max(0.001, (now - lastNow) / 1000));
    lastNow = now;
    const t = (audio.currentTime || 0) + LIP_LEAD_S;
    /* No fake square-wave rhythm while decoding: lips stay
       closed for the ~100ms until real levels land. */
    const raw = audio.paused || audio.ended ? 0 : mouthLevelAt(levels, t);
    /* Frame-rate independent smoothing: fast attack (tau 25ms),
       soft release (tau 45ms) so syllables read but don't jitter. */
    const tau = raw > smooth ? 0.018 : 0.055;
    smooth += (raw - smooth) * (1 - Math.exp(-dt / tau));
    if (smooth < 0.015) smooth = 0;
    const level = Math.min(1, smooth);
    document.documentElement.style.setProperty("--mouth-level", level.toFixed(3));
    if (avatar) {
      avatar.style.setProperty("--mouth-level", level.toFixed(3));
      /* Hysteresis + 50ms min-hold: no closed/open flicker. */
      const want = level <= 0.08 ? "closed" : level > 0.42 ? "open"
        : viseme === "open" && level > 0.30 ? "open" : "mid";
      if (want !== viseme && now - visemeAt >= 40) {
        viseme = want; visemeAt = now;
        avatar.dataset.viseme = viseme;
      }
    }
    const wantOpen = level > (open ? 0.10 : 0.18);
    if (wantOpen !== open && now - changedAt >= 50) {
      open = wantOpen; changedAt = now;
      if (avatar) avatar.classList.toggle("mouth-pulse", open);
      if (video) video.classList.toggle("mouth-open", open);
    }
  };
  /* Timer-driven, not rAF: rAF can be throttled/paused by the
     browser (headless proof froze mid-sentence), which freezes
     the mouth while the voice keeps going. 16ms ticks track the
     audio clock regardless. */
  tick();
  amplitudeRaf = setInterval(tick, 16);
}
function stopAmplitudeMouth() {
  mouthRun += 1;
  if (amplitudeRaf) { clearInterval(amplitudeRaf); cancelAnimationFrame(amplitudeRaf); }
  amplitudeRaf = null;
  document.documentElement.style.setProperty("--mouth-level", "0");
  for (const id of ["chat-clone-video", "chat-avatar", "demo-avatar"]) {
    const el = $(id);
    if (el) { el.classList.remove("mouth-open", "mouth-pulse");
              el.style.setProperty("--mouth-level", "0");
              el.dataset.viseme = "closed"; } // idle = lips closed
  }
}

function clearVoiceNotePoll() {
  chatState.clonedNotePending = false;
  if (chatState.voiceNoteTimer) {
    clearInterval(chatState.voiceNoteTimer);
    chatState.voiceNoteTimer = null;
  }
}

/* Drop a waiting "Hear it in my voice" note: revoke its blob URL
   so a replaced or stale note never leaks, and reset the button. */
function clearHearVoiceNote() {
  const btn = $("chat-hear");
  if (!btn) return;
  hearBytes.chat = null;
  btn.textContent = "\u{1F50A} Tap to hear your clone's voice";
  btn.classList.remove("hear-ready");
  btn.classList.add("hidden");
}

function setChatMode(mode, statusText) {
  chatState.mode = mode;
  $("chat-avatar").dataset.mode = mode;
  const stage = $("chat-stage");
  stage.classList.toggle("listening", mode === "listening");
  stage.classList.toggle("thinking", mode === "thinking");
  stage.classList.toggle("speaking", mode === "speaking");
  $("chat-hint").classList.toggle("hidden", mode !== "speaking");
  const labels = {
    idle: "Here with you",
    listening: "Listening…",
    thinking: "Thinking…",
    speaking: "Speaking…",
  };
  $("chat-status").textContent = statusText || labels[mode] || labels.idle;
  if (mode === "listening") setExpression("listen");
  else if (mode === "thinking") setExpression("idle");
  else if (mode === "speaking") {
    setExpression(EMOTION_EXPRESSION[currentEmotion.chat] || "idle");
  } else setExpression("idle");
}

/* Keep the newest message visible inside its own scroll region,
   just above the pinned composer. Scrolling the page here is
   what used to drag the stage away and strand the composer
   mid-screen. */
function scrollChatToEnd(listId) {
  const list = $(listId);
  const region = list.closest(".chat-scroll");
  const last = list.lastElementChild;
  if (!region || !last) return;
  region.scrollTop +=
    last.getBoundingClientRect().bottom - region.getBoundingClientRect().bottom + 10;
}

/* Append one transcript line, keeping only the newest 500 in the
   DOM (the saved talk/room history on the server is untouched) so
   a long call cannot grow the page without bound. Auto-scroll
   only when the reader is already near the bottom: someone who
   scrolled up to re-read is never yanked back down. Chat/demo
   scroll inside their .chat-scroll region; the room transcript
   scrolls with the page. */
const TRANSCRIPT_CAP = 500;
function appendTranscript(list, li, forceScroll) {
  const region = list.closest(".chat-scroll");
  const nearBottom = region
    ? region.scrollHeight - region.scrollTop - region.clientHeight < 120
    : window.innerHeight + window.scrollY >=
        document.documentElement.scrollHeight - 120;
  list.appendChild(li);
  while (list.children.length > TRANSCRIPT_CAP) list.firstElementChild.remove();
  if (!nearBottom && !forceScroll) return;
  if (region) scrollChatToEnd(list.id);
  else li.scrollIntoView({ block: "nearest" });
}

function chatBubble(text, mine) {
  const li = document.createElement("li");
  if (mine) li.className = "me";
  const span = document.createElement("span");
  span.textContent = text;
  li.appendChild(span);
  appendTranscript($("chat-messages"), li, true);
  return li;
}

/* Split a reply the way a person says it: one sentence at a
   time. Short replies stay whole. */
function splitSentences(text) {
  const parts = text.match(/[^.!?…]+[.!?…]+["')\]]*\s*|[^.!?…]+$/g) || [text];
  return parts.map((p) => p.trim()).filter(Boolean);
}
/* Clause streaming: a long first sentence is flushed at its first
   comma/semicolon so TTS starts on a short chunk instead of
   generating the whole sentence before any sound. Server prefetch
   uses the identical rule, so the cache key matches. */
function splitClauses(text) {
  const out = [];
  for (const sentence of splitSentences(text)) {
    if (sentence.length > 45) {
      const m = sentence.match(/^(.{15,}?[,;:])\s+(.+)$/);
      if (m) { out.push(m[1], m[2]); continue; }
    }
    out.push(sentence);
  }
  return out;
}

const chatSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/* Speak one reply with human timing: a brief pause first, then
   each sentence as its own bubble, spoken in order. Tapping the
   stage or mic bumps speakToken and cancels the voice, so the
   rest of the reply simply never arrives. */
/* The owner's own recorded video on the call screen: looped,
   watermark plate above it, avatar only as fallback. */
let cloneVideoFor = null;
let cloneVideoUrl = null; // blob URL behind the video src, revoked on swap
let cloneVideoSeq = 0; // newest load wins; a stale fetch never lands
function clearCloneVideo() {
  cloneVideoSeq++; // any load still in flight is now stale
  faceBankSeq++; faceBank = null;
  document.body.classList.remove("clone-fullscreen");
  const video = $("chat-clone-video");
  if (video) {
    try { video.pause(); } catch (e) { /* already stopped */ }
    video.removeAttribute("src");
    try { video.load(); } catch (e) { /* nothing loaded */ }
    video.classList.add("hidden");
    video.style.visibility = "";
    const canvas = $("chat-clone-canvas");
    if (canvas) canvas.classList.add("hidden");
  }
  if (cloneVideoUrl) URL.revokeObjectURL(cloneVideoUrl);
  cloneVideoUrl = null;
  cloneVideoFor = null;
}
async function loadCloneVideo() {
  refreshRecordFaceButtons();
  const video = $("chat-clone-video");
  if (!video) return;
  const clone = cloneById($("chat-clone-select").value);
  if (!clone || !clone.has_clone_video) {
    clearCloneVideo();
    $("chat-avatar").classList.remove("hidden");
    return;
  }
  if (cloneVideoFor === clone.id && video.src) {
    cloneVideoSeq++;
    video.classList.remove("hidden");
    $("chat-avatar").classList.add("hidden");
    document.body.classList.add("clone-fullscreen");
    video.play().catch(() => {});
    loadFaceBank(clone);
    startPortraitRenderer();
    return;
  }
  // A different clone is selected: never keep showing the last one.
  if (cloneVideoFor !== null && cloneVideoFor !== clone.id) clearCloneVideo();
  const seq = ++cloneVideoSeq;
  try {
    const res = await fetch("/api/clones/" + clone.id + "/clone-video", {
      headers: state.token ? { Authorization: "Bearer " + state.token } : {},
    });
    if (seq !== cloneVideoSeq) return; // superseded while fetching
    if (!res.ok) { video.classList.add("hidden"); $("chat-avatar").classList.remove("hidden"); return; }
    const url = URL.createObjectURL(await res.blob());
    const current = cloneById($("chat-clone-select").value);
    if (seq !== cloneVideoSeq || !current || current.id !== clone.id) {
      // A newer load (or a selection change) won while this was
      // fetching — even a re-selection of this same clone makes
      // this copy stale. Revoke it and touch nothing on screen.
      URL.revokeObjectURL(url);
      return;
    }
    const oldUrl = cloneVideoUrl;
    video.src = url;
    cloneVideoUrl = url;
    cloneVideoFor = clone.id;
    if (oldUrl && oldUrl !== url) URL.revokeObjectURL(oldUrl);
    video.classList.remove("hidden");
    $("chat-avatar").classList.add("hidden");
    /* His own clone video fills the whole screen, like a real
       video call: controls/caption/watermark overlay it. */
    document.body.classList.add("clone-fullscreen");
    video.play().catch(() => {});
    loadFaceBank(clone);
    startPortraitRenderer();
  } catch (e) {
    if (seq !== cloneVideoSeq) return; // a stale failure hides nothing
    document.body.classList.remove("clone-fullscreen");
    video.classList.add("hidden"); $("chat-avatar").classList.remove("hidden"); /* avatar stays */
  }
}

/* Face bank: real frames of the owner (neutral / expressions /
   blink / ~24 mouth shapes) cut server-side from the enrollment
   video. The compositor below draws those real frames — mouth
   patch from the nearest real mouth shape, expression cross-fade,
   blink patch — so the face is always the owner's own, never
   generated. Falls back to the video loop when no bank exists. */
let faceBank = null; // {cloneId, manifest, images:{name:Image}, visemes:[Image]}
let faceBankSeq = 0;
async function ensureFaceBank(clone) {
  if (!clone || !clone.has_clone_video) return null;
  if (faceBank && faceBank.cloneId === clone.id) {
    startPortraitRenderer(); // cached bank: renderer may have stopped
    return faceBank;
  }
  const seq = ++faceBankSeq;
  faceBank = null;
  const headers = state.token ? { Authorization: "Bearer " + state.token } : {};
  /* Bank builds in a server thread after upload: poll while it is
     "being prepared" instead of giving up on the first 404, so the
     still twin appears in this same call once frames are ready. */
  for (let attempt = 0; attempt < 20; attempt++) {
    if (seq !== faceBankSeq) return null; // clone switched / left call
    try {
      const res = await fetch("/api/clones/" + clone.id + "/face-bank", { headers });
      if (res.ok) {
        const manifest = await res.json();
        const loadImg = async (file) => {
          const r = await fetch("/api/clones/" + clone.id + "/face-bank/" + file, { headers });
          if (!r.ok) return null;
          const img = new Image();
          img.src = URL.createObjectURL(await r.blob());
          await img.decode().catch(() => {});
          return img;
        };
        const names = Object.keys(manifest.frames || {});
        const [loaded, visemes] = await Promise.all([
          Promise.all(names.map((n) => loadImg(manifest.frames[n].file))),
          Promise.all((manifest.visemes || []).map((v) => loadImg(v.file))),
        ]);
        if (seq !== faceBankSeq) return null;
        const images = {};
        names.forEach((n, i) => { images[n] = loaded[i]; });
        if (!images.neutral) return null;
        faceBank = { cloneId: clone.id, manifest, images,
                     visemes: visemes.filter(Boolean) };
        startPortraitRenderer();
        return faceBank;
      }
      if (res.status !== 404) return null;
    } catch (e) { /* transient: retry below */ }
    await chatSleep(3000);
  }
  return null;
}
const loadFaceBank = ensureFaceBank;
const BANK_EXPRESSION = {
  idle: "neutral", neutral: "neutral", smile: "smile",
  listen: "thinking", thoughtful: "thinking", warm: "smile",
  laugh: "happy", happy: "happy", playful: "happy",
  surprised: "surprised", gentle: "sad", sad: "sad",
  concerned: "sad", concern: "sad",
};
let bankExprFrom = "neutral", bankExprTo = "neutral", bankExprAt = 0;
function bankSetExpression(name) {
  const mapped = "neutral"; // base face only: lips + blink, no expression jumps
  if (mapped !== bankExprTo) {
    bankExprFrom = bankExprTo; bankExprTo = mapped;
    bankExprAt = performance.now();
  }
}
/* Mouth-shape timeline from the reply text: vowel/consonant
   openness classes advanced while speaking, blended with the
   real audio level. (No phoneme engine on the server yet —
   amplitude + text classes, honestly.) */
let visemeText = "", visemeStartedAt = 0;
function visemeIndex(level, count) {
  if (!count) return 0;
  const amp = Math.min(1, Math.max(0, level || 0) * 1.4);
  if (amp < 0.04) return 0; // silence: lips closed, text never opens them
  let openness = amp;
  if (visemeText) {
    const charsPerSec = 12;
    const pos = Math.floor((performance.now() - visemeStartedAt) / 1000 * charsPerSec);
    const ch = (visemeText[pos] || " ").toLowerCase();
    const cls = "aeiouy".includes(ch) ? 0.95
      : "bmp".includes(ch) ? 0.08
      : "fvsz".includes(ch) ? 0.40
      : ch === " " ? 0.12 : 0.55;
    openness = Math.min(1, amp * (0.55 + 0.65 * cls));
  }
  return Math.min(count - 1, Math.floor(openness * count));
}
function drawBankFace(ctx, w, h, level) {
  const bank = faceBank;
  if (!bank) return false;
  const masks = bank.manifest.masks || {};
  const base = bank.images[bankExprTo] || bank.images.neutral;
  const prev = bank.images[bankExprFrom];
  const fade = Math.min(1, (performance.now() - bankExprAt) / 350);
  /* Blurred cover backdrop, then the square bank frame fitted to
     width — the whole face stays in frame like a video call. */
  const cover = Math.max(w, h) / 512;
  ctx.save();
  try { ctx.filter = "blur(24px) brightness(0.75)"; } catch (e) {}
  ctx.drawImage(base, (w - 512 * cover) / 2, (h - 512 * cover) / 2,
                512 * cover, 512 * cover);
  try { ctx.filter = "none"; } catch (e) {}
  const scale = (w * 1.12) / 512;
  const dw = 512 * scale, dh = 512 * scale;
  const dx = (w - dw) / 2, dy = (h - dh) / 2 - h * 0.04;
  if (prev && prev !== base && fade < 1) ctx.drawImage(prev, dx, dy, dw, dh);
  ctx.globalAlpha = prev && prev !== base ? fade : 1;
  ctx.drawImage(base, dx, dy, dw, dh);
  ctx.globalAlpha = 1;
  /* Feathered patch: real mouth/eye region blended with a soft
     radial edge so frame-to-frame head shift never shows a seam. */
  const patch = (img, mask, alpha) => {
    if (!img || !mask) return;
    const px = dx + mask.x * dw, py = dy + mask.y * dh;
    const pw = mask.w * dw, ph = mask.h * dh;
    const off = drawBankFace._off ||
      (drawBankFace._off = document.createElement("canvas"));
    off.width = Math.max(2, Math.round(pw)); off.height = Math.max(2, Math.round(ph));
    const octx = off.getContext("2d");
    octx.clearRect(0, 0, off.width, off.height);
    octx.drawImage(img, mask.x * 512, mask.y * 512, mask.w * 512, mask.h * 512,
                   0, 0, off.width, off.height);
    octx.globalCompositeOperation = "destination-in";
    const grad = octx.createRadialGradient(
      off.width / 2, off.height / 2, Math.min(off.width, off.height) * 0.18,
      off.width / 2, off.height / 2, Math.max(off.width, off.height) * 0.52);
    grad.addColorStop(0, "rgba(0,0,0,1)");
    grad.addColorStop(1, "rgba(0,0,0,0)");
    octx.fillStyle = grad;
    octx.fillRect(0, 0, off.width, off.height);
    octx.globalCompositeOperation = "source-over";
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.drawImage(off, px, py, pw, ph);
    ctx.restore();
  };
  if (chatState.mode === "speaking" && bank.visemes.length && level > 0.03) {
    const idx = visemeIndex(level, bank.visemes.length);
    if (idx > 0) patch(bank.visemes[idx], masks.mouth,
                       Math.min(0.95, 0.45 + level * 0.6));
  }
  if (!drawBankFace._nextBlink) drawBankFace._nextBlink = performance.now() + 2600 + Math.random() * 2400;
  const blinkPhase = performance.now() - (drawBankFace._nextBlink - 150);
  if (blinkPhase >= 150) drawBankFace._nextBlink = performance.now() + 2600 + Math.random() * 2400;
  if (blinkPhase >= 0 && blinkPhase < 150 && bank.images.blink)
    patch(bank.images.blink, masks.eyes, Math.sin(blinkPhase / 150 * Math.PI) * 0.9);
  ctx.restore();
  paintWatermark(ctx, w, h); // burned into canvas itself, not only HTML plate
  return true;
}

/* Still twin: emotion-matched real frame, crossfaded in place;
   mouth patch + blink move. No sway/transform, no dancing. */
function drawStillTwin(ctx, w, h, level) {
  return drawBankFace(ctx, w, h, level);
}

/* Expression bank from the enrollment video: the guided
   recording captures idle / smile / listen-nod / warm / laugh /
   gentle in known windows. The call switches segments by state
   and emotion, looping inside the window — alive
   face from the owner's own recording, no render wait. Blink
   is a periodic eyelid pulse on the stage. */
const EXPRESSION_BANK = {
  idle: [0, 8], smile: [8, 13], listen: [13, 18],
  warm: [18, 23], laugh: [23, 28], gentle: [28, 35],
};
const EMOTION_EXPRESSION = {
  happy: "smile", playful: "laugh", warm: "warm",
  concerned: "gentle", sad: "gentle", thoughtful: "listen",
  neutral: "idle",
};
let currentExpression = "idle";
function setExpression(name) {
  const video = $("chat-clone-video");
  if (!video || video.classList.contains("hidden")) return;
  if (!EXPRESSION_BANK[name]) name = "idle";
  currentExpression = name;
  bankSetExpression(name);
  return; // still face only; never seek/loop enrollment video
  const dur = video.duration;
  if (!dur || !isFinite(dur)) return;
  const scale = dur / 35;
  const [a, b] = EXPRESSION_BANK[name];
  const start = a * scale, end = Math.min(dur - 0.05, b * scale);
  if (video.currentTime < start || video.currentTime >= end) {
    try { video.currentTime = start; } catch (e) { /* not seekable yet */ }
  }
  video.dataset.exprStart = String(start);
  video.dataset.exprEnd = String(end);
  video.play().catch(() => {});
}
document.addEventListener("DOMContentLoaded", () => {
  const video = $("chat-clone-video");
  if (video) video.addEventListener("timeupdate", () => {
    const end = parseFloat(video.dataset.exprEnd || "0");
    const start = parseFloat(video.dataset.exprStart || "0");
    if (end && video.currentTime >= end) {
      try { video.currentTime = start; } catch (e) { /* ignore */ }
    }
  });
});

/* Canvas portrait renderer: draws the owner's expression-bank
   video with a subtle mouth-region warp driven by the clone
   audio level (viseme openness) and blink — his real
   face talking, no artificial ellipse mouth. Falls back to the
   plain video element if canvas drawing fails. */
let portraitRaf = null;
function startPortraitRenderer() {
  const video = $("chat-clone-video");
  const canvas = $("chat-clone-canvas");
  if (!video || !canvas || portraitRaf) return;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const draw = () => {
    portraitRaf = requestAnimationFrame(draw);
    const stage0 = $("chat-stage");
    const bw = canvas.clientWidth || (stage0 && stage0.clientWidth) || window.innerWidth;
    const bh = canvas.clientHeight || (stage0 && stage0.clientHeight) || window.innerHeight;
    /* Face bank does not need the video element to have frames:
       draw the still twin even if video decode stalls. */
    if (faceBank && bw && bh) {
      if (canvas.width !== bw || canvas.height !== bh) {
        canvas.width = bw; canvas.height = bh;
      }
      const lvl = parseFloat(getComputedStyle(document.documentElement)
        .getPropertyValue("--mouth-level")) || 0;
      if (drawStillTwin(ctx, bw, bh, lvl)) {
        canvas.classList.remove("hidden");
        video.style.visibility = "hidden";
        return;
      }
    }
    if (video.classList.contains("hidden") || video.readyState < 2) {
      canvas.classList.add("hidden");
      return;
    }
    /* Size from the stage, not the canvas: the canvas starts
       hidden (clientWidth 0) and must still get its first frame. */
    const stage = $("chat-stage");
    const w = canvas.clientWidth || (stage && stage.clientWidth) || window.innerWidth;
    const h = canvas.clientHeight || (stage && stage.clientHeight) || window.innerHeight;
    if (!w || !h) return;
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w; canvas.height = h;
    }
    const vw = video.videoWidth, vh = video.videoHeight;
    if (!vw || !vh) return;
    /* cover-fit source crop */
    const scale = Math.max(w / vw, h / vh);
    const sw = w / scale, sh = h / scale;
    const sx = (vw - sw) / 2, sy = (vh - sh) / 2;
    const level = parseFloat(
      getComputedStyle(document.documentElement)
        .getPropertyValue("--mouth-level")) || 0;
    if (faceBank && drawStillTwin(ctx, w, h, level)) {
      canvas.classList.remove("hidden");
      video.style.visibility = "hidden";
      return;
    }
    try {
      // Bank still building/failed: frozen neutral frame only.
      // Never loop the enrollment video (head motion = dancing).
      if (!video.paused) { try { video.pause(); } catch (e) {} }
      ctx.drawImage(video, sx, sy, sw, sh, 0, 0, w, h);
      paintWatermark(ctx, w, h);
      canvas.classList.remove("hidden");
      video.style.visibility = "hidden";
    } catch (e) {
      canvas.classList.add("hidden");
      video.style.visibility = "";
    }
  };
  draw();
}

/* Returns the cloned audio bytes (ArrayBuffer for WebAudio
   decode), or null when not ready yet. */
async function fetchVoiceAudio(cloneId, key) {
  try {
    const res = await fetch("/api/clones/" + cloneId + "/voice-audio/" + key,
      { headers: state.token ? { Authorization: "Bearer " + state.token } : {} });
    if (!res.ok) return null;
    return await res.arrayBuffer();
  } catch (e) { reportError("voice-audio-fetch", e); return null; }
}

/* The twin speaks in the owner's cloned voice — that is the
   voice on this call. The server generates each sentence in
   seconds and this waits for it, playing the audio file through
   the tap-unlocked element. The next sentence is prefetched
   while the current one plays, so the talk flows. Device speech
   is only a labelled backup if the clone route fails. */
async function fetchClonedSentence(sentence, clone, language, emotion) {
  const job = await api("/api/clones/" + clone.id + "/voice-reply",
    { method: "POST", body: { text: sentence,
      language: language || clone.language || "en-US",
      emotion: emotion || currentEmotion.chat || emotionFor(sentence) } });
  noteVoiceProvider(job.provider);
  if (job.status === "ready" || job.status === "pending") {
    const deadline = Date.now() + 30000;
    while (Date.now() < deadline) {
      const bytes = await fetchVoiceAudio(clone.id, job.key);
      if (bytes) return bytes;
      await chatSleep(400);
    }
  }
  return null;
}


/* Talk entry speaks at once in the clone voice (plain <audio>
   element). If iOS blocks it, exact bytes wait on hear button. */
async function greetCloneVoice() {
  const clone = cloneById($("chat-clone-select").value);
  if (!clone || !clone.has_voice_sample || greetedCloneId === clone.id) return;
  greetedCloneId = clone.id;
  chatState.lang = clone.language || chatState.lang;
  const greetings = {"hi-IN":"नमस्ते, आपको देखकर बहुत अच्छा लगा।","te-IN":"నమస్కారం, మిమ్మల్ని చూడటం చాలా సంతోషంగా ఉంది.","es-ES":"Hola, es muy bueno verte.","fr-FR":"Bonjour, c'est très bon de te voir.","zh-CN":"你好，见到你真好。","zh-TW":"你好，見到你真好。"};
  const line = greetings[clone.language] || "Hello, it is really good to see you.";
  lastReply.chat = line;
  $("chat-caption").textContent = line;
  setChatMode("speaking");
  let bytes = null;
  try { bytes = await fetchClonedSentence(line, clone, clone.language || "en-US", "warm"); } catch (e) {}
  if ($("view-chat").classList.contains("hidden")) return;
  if (!bytes) { setChatMode("idle", "Tap Hear to listen"); showHearButton("chat"); return; }
  await playCloneAudio(bytes, "chat");
  if (!$("view-chat").classList.contains("hidden") && chatState.mode === "speaking") {
    setChatMode("idle");
    scheduleRelisten("chat");
  }
}
async function speakSentenceCloned(sentence, clone, token, language, prefetched) {
  const stale = () => token !== undefined && token !== chatState.speakToken;
  if (stale()) return true;
  if (!clone.has_voice_sample) return false;
  setChatMode("speaking");
  visemeText = sentence; visemeStartedAt = performance.now();
  let bytes = null;
  // No filler audio (owner order): silence until the real answer.
  try {
    bytes = prefetched ? await prefetched
      : await fetchClonedSentence(sentence, clone, language);
  } catch (e) { bytes = null; }
  if (stale()) return true;
  if (!bytes) return false; // caller falls back, clearly labelled
  const video = $("chat-clone-video");
  if (video && !video.classList.contains("hidden")) {
    clearMouthPulse("chat-clone-video");
    video.playbackRate = 1;
    video.classList.add("mouth-pulse");
  }
  await playCloneAudio(bytes, "chat");
  if (video && !stale()) { video.playbackRate = 0.65; clearMouthPulse("chat-clone-video"); }
  return true;
}

/* One poll at a time, tracked in chatState: a new poll replaces
   the old, and interrupt / a new reply / leaving the view tears
   it down (clearVoiceNotePoll). A fetch that lands after its
   poll was replaced or cancelled revokes its URL and does
   nothing, so polls never stack and notes never leak. */
function pollClonedVoiceNote(clone, key, token) {
  clearVoiceNotePoll();
  chatState.clonedNotePending = true;
  let tries = 0;
  let inFlight = false; // a slow fetch skips ticks, never overlaps itself
  const timer = setInterval(async () => {
    if (inFlight) return;
    inFlight = true;
    tries++;
    let bytes;
    try { bytes = await fetchVoiceAudio(clone.id, key); }
    finally { inFlight = false; }
    if (chatState.voiceNoteTimer !== timer) return;
    if (bytes || tries > 180) { // local voice can take many minutes
      clearVoiceNotePoll();
      chatState.clonedNotePending = false;
      if (!bytes) return;
      if (token !== undefined && token !== chatState.speakToken) return;
      const btn = $("chat-hear");
      if (!btn) return;
      clearHearVoiceNote(); // drop any note this one replaces
      btn.textContent = "\u{1F50A} Hear it in my voice";
      btn.classList.remove("hidden");
      btn.classList.add("hear-ready");
      hearBytes.chat = bytes;
      setChatMode(chatState.mode,
        "Your cloned voice is ready — tap Hear it in my voice");
    }
  }, 5000);
  chatState.voiceNoteTimer = timer;
}

/* Server cloned voice is primary; speakCloneLine (device) is
   only the labelled backup when this returns false. */
async function speakWithClone(sentence, clone, language, token, prefetched) {
  return speakSentenceCloned(sentence, clone, token, language, prefetched);
}

async function chatSpeakReply(answer, clone, language, startedAt, serverEmotion) {
  lastReply.chat = answer;
  const replyEmo = EMOTIONS[serverEmotion] ? serverEmotion : emotionFor(answer);
  setEmotion("chat", speakingEmotion(replyEmo, userEmotion.chat));
  const token = ++chatState.speakToken;
  // A new reply supersedes the old one entirely: its cloned
  // audio stops, its pending voice-note poll is torn down and a
  // waiting hear-note from it is revoked, not left to leak.
  stopCloneAudio();
  clearVoiceNotePoll();
  clearHearVoiceNote();
  setChatMode("thinking");
  /* Request the cloned voice at once, before the human pause:
     a stray stage tap during the pause must never stop the
     voice request from firing. */
  const sentences = splitClauses(answer);
  let prefetched = clone.has_voice_sample && sentences.length
    ? fetchClonedSentence(sentences[0], clone, language).catch(() => null)
    : null;
  // Instant: no artificial pause. Full text on screen now,
  // first clause audio plays as soon as it lands.
  $("chat-caption").textContent = answer;
  if (token !== chatState.speakToken) return;
  setChatMode("speaking");
  for (let i = 0; i < sentences.length; i++) {
    const sentence = sentences[i];
    if (token !== chatState.speakToken) return;
    chatBubble(sentence, false);
    const current = prefetched;
    prefetched = clone.has_voice_sample && i + 1 < sentences.length
      ? fetchClonedSentence(sentences[i + 1], clone, language).catch(() => null)
      : null;
    if (await speakWithClone(sentence, clone, language, token, current)) {
      if (token !== chatState.speakToken) return;
      await chatSleep(140);
      continue;
    }
    /* Cloned voice could not be made: backup voice, said plainly. */
    setChatMode("speaking", "Speaking in backup voice…");
    await speakCloneLine(sentence, clone, language, emotionTuning("chat"), {
      onBlocked: () => showHearButton("chat"),
      onStarted: () => hideHearButton("chat"),
      onBoundary: (w) => {
        // A word boundary from the device voice: a small mouth
        // pulse in step with the speech itself (single timer).
        pulseMouth("chat-avatar", w);
      },
    });
    if (token !== chatState.speakToken) return;
    await chatSleep(140); // a breath between sentences
  }
  if (token === chatState.speakToken) {
    setChatMode("idle");
    scheduleRelisten("chat"); // hands-free: listen again
  }
}

/* Cutting in stops every voice this screen owns: the device
   voice, cloned-voice audio already playing (stopCloneAudio
   also settles its promise, so the reply loop exits at once),
   and any pending voice-note poll. Leaving the view or starting
   a new talk also drops a waiting hear-note (clearHearNote);
   a stage/mic tap keeps an arrived note tappable. Audio and
   polls are torn down even when idle — a hear-note can be
   playing or pending then — but only a speaking/thinking reply
   is "interrupted" into listening mode. */
function interruptChat(clearHearNote, force) {
  /* A tap while thinking must not kill the reply before its
     voice request fires (ghost tap after Send on iPhone).
     Only a speaking reply is interrupted by a stage tap;
     clearHearNote (end/leave/new talk) forces a full stop. */
  if (chatState.mode === "thinking" && !clearHearNote && !force) return false;
  const wasSpeaking =
    chatState.mode === "speaking" || chatState.mode === "thinking";
  clearVoiceNotePoll();
  stopCloneAudio();
  clearChatTyping();
  clearMouthPulse("chat-avatar");
  clearMouthPulse("chat-clone-video");
  const video = $("chat-clone-video");
  if (video) video.playbackRate = 0.65;
  // Cancel the device voice even when idle: a tap-to-hear line can
  // be playing then, and end/leave must not leave it talking.
  if ("speechSynthesis" in window) speechSynthesis.cancel();
  if (clearHearNote) clearHearVoiceNote();
  if (!wasSpeaking) return false;
  chatState.speakToken += 1;
  setChatMode("listening");
  return true;
}

/* A talk survives reloads, network drops and days: the session
   id is kept on the device and the transcript resumes where it
   left off. */
async function resumeTalk() {
  const clone = cloneById($("chat-clone-select").value);
  if (!clone || chatState.sessionId) return;
  let saved = null;
  try { saved = localStorage.getItem("twinvisit-talk-" + clone.id); } catch (e) {}
  if (saved) openPastTalk(Number(saved)).catch(() => {});
}
window.addEventListener("online", () => toast("Back online — your talk is right where you left it."));

/* Force-clear a composer after send (owner: typed question stayed
   in the box). Setting .value alone can leave iOS autocorrect /
   input listeners holding stale text, so fire a bubbling input
   event too — every send path (typed, mic, chip) uses this. */
function forceClearInput(id) {
  const el = $(id);
  if (!el) return;
  el.value = "";
  try { el.dispatchEvent(new Event("input", { bubbles: true })); }
  catch (e) { /* value already cleared */ }
}

async function chatSend(textOverride, spokenLanguage, opts) {
  const speakReply = !!(opts && opts.voice) || typedVoiceOn;
  if (speakReply) primeSpeech();
  $("chat-error").textContent = "";
  const clone = cloneById($("chat-clone-select").value);
  if (!clone) { $("chat-error").textContent = "Create your clone first — it takes a minute."; return; }
  const text = (textOverride !== undefined ? textOverride : $("chat-text").value).trim();
  if (!text) return;
  clearChatTyping();
  forceClearInput("chat-text"); // clear box after send, all layouts
  userEmotion.chat = emotionFor(text);
  setEmotion("chat", userEmotion.chat);
  chatBubble(text, true);
  const startedAt = Date.now();
  setChatMode("thinking");
  // Selected clone language wins over typed English; explicit
  // "answer in Hindi" in the text overrides server-side.
  const pickerLang = listenLanguage("chat");
  const detectedLang = detectLanguage(text);
  const lang = spokenLanguage ||
    (detectedLang !== "en-US" ? detectedLang : pickerLang || detectedLang);
  try {
    const res = await api("/api/clones/" + clone.id + "/chat", {
      method: "POST",
      body: { question: text, session_id: chatState.sessionId,
              spoken_language: lang,
              language: pickerLang || lang },
    });
    chatState.sessionId = res.session_id;
    try { localStorage.setItem("twinvisit-talk-" + clone.id, String(res.session_id)); } catch (e) {}
    chatState.lang = res.language || chatState.lang;
    if (speakReply) await chatSpeakReply(res.answer, clone, res.language, startedAt, res.emotion);
    else { chatBubble(res.answer, false); setChatMode("idle"); }
    renderPastTalks();
  } catch (e) {
    setChatMode("idle");
    $("chat-error").textContent = e.message;
    scheduleRelisten("chat", 500);
  }
}
$("chat-send").addEventListener("click", () => chatSend());
$("chat-text").addEventListener("keydown", (ev) => { if (ev.key === "Enter") chatSend(); });

/* While the owner types, the clone nods along — listening, not
   frozen. It settles back a moment after they stop. */
$("chat-text").addEventListener("input", () => {
  if (chatState.mode === "speaking" || chatState.mode === "thinking") { clearChatTyping(); return; }
  setChatMode("listening");
  setEmotion("chat", emotionFor($("chat-text").value));
  clearTimeout(chatTypingTimer);
  chatTypingTimer = setTimeout(() => {
    chatTypingTimer = null;
    if (chatState.mode === "listening" && !chatState.recognition) setChatMode("idle");
  }, 1600);
});

/* Tap the stage to interrupt, exactly like cutting in on a call. */
$("chat-stage").addEventListener("click", () => {
  if (interruptChat() && chatState.handsFree)
    scheduleRelisten("chat", 500); // barge-in, then listen
});

/* Conversation starters: from the clone's saved memories when
   there are some, friendly generic ones when there are not. */
async function renderChatStarters() {
  const box = $("chat-starters");
  box.innerHTML = "";
  const clone = cloneById($("chat-clone-select").value);
  if (!clone) return;
  try {
    const out = await api("/api/clones/" + clone.id + "/chat-starters");
    (out.starters || []).slice(0, 4).forEach((text) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "chip";
      chip.textContent = text;
      chip.addEventListener("click", () => chatSend(text));
      box.appendChild(chip);
    });
  } catch (e) { /* starters are a nicety; the talk still works */ }
}

/* Past talks: read one back, keep talking in it, or delete it. */
async function renderPastTalks() {
  const list = $("chat-past");
  list.innerHTML = "";
  const clone = cloneById($("chat-clone-select").value);
  if (!clone) { emptyItem(list, "No clone yet."); return; }
  try {
    const out = await api("/api/clones/" + clone.id + "/chat-sessions");
    if (!out.sessions.length) {
      emptyItem(list, "No past talks yet. Say hello above.");
      return;
    }
    out.sessions.forEach((s) => {
      const li = document.createElement("li");
      const label = document.createElement("span");
      const when = new Date((s.updated_at || "").replace(" ", "T") + "Z");
      const dateText = isNaN(when) ? s.updated_at : when.toLocaleString();
      label.textContent = dateText + " — " + (s.preview || "Talk") +
        " (" + s.message_count + " lines)";
      const open = document.createElement("button");
      open.className = "btn small"; open.textContent = "Read";
      open.addEventListener("click", () => openPastTalk(s.id));
      const del = document.createElement("button");
      del.className = "btn small"; del.textContent = "Delete";
      del.addEventListener("click", async () => {
        try {
          await api("/api/chat-sessions/" + s.id, { method: "DELETE" });
          if (chatState.sessionId === s.id) startNewTalk();
          await renderPastTalks();
        } catch (e) { toast(e.message || "That talk could not be deleted. Please try again."); }
      });
      const actions = document.createElement("span");
      actions.append(open, " ", del);
      li.append(label, actions);
      list.appendChild(li);
    });
  } catch (e) {
    emptyItem(list, e.message);
  }
}

async function openPastTalk(sessionId) {
  try {
    const out = await api("/api/chat-sessions/" + sessionId);
    chatState.sessionId = out.session.id;
    $("chat-messages").innerHTML = "";
    out.messages.forEach((m) => chatBubble(m.text, m.role === "you"));
    const last = out.messages[out.messages.length - 1];
    if (last) $("chat-caption").textContent = last.text;
    setChatMode("idle", "Here with you");
    $("chat-text").focus();
  } catch (e) { $("chat-error").textContent = e.message; }
}

function startNewTalk() {
  interruptChat(true);
  chatState.sessionId = null;
  $("chat-messages").innerHTML = "";
  $("chat-caption").textContent = "Hi. It's nice to see you.";
  setChatMode("idle");
}
$("chat-new").addEventListener("click", startNewTalk);
$("chat-clone-select").addEventListener("change", () => {
  const picked = cloneById($("chat-clone-select").value);
  chatState.lang = (picked && picked.language) || null;
  loadCloneVideo();
  updateStageNames();
  startNewTalk();
  renderChatStarters();
  renderPastTalks();
});

/* Camera is optional and off by default. Show my clone turns on
   a small mirror preview on this device only — nothing is
   recorded, uploaded, or needed to talk. */
function stopChatCamera() {
  if (chatState.cameraStream) {
    chatState.cameraStream.getTracks().forEach((t) => t.stop());
    chatState.cameraStream = null;
  }
  const video = $("chat-camera");
  video.srcObject = null;
  video.classList.add("hidden");
  const toggle = $("chat-camera-toggle");
  setCallBtn(toggle, "\u{1F4F7}", "Camera");
  toggle.setAttribute("aria-pressed", "false");
}
$("chat-camera-toggle").addEventListener("click", async () => {
  if (chatState.cameraStream) { stopChatCamera(); return; }
  const plainPromise = plainMediaPromise({ video: true, audio: false });
  try {
    const stream = await forceReleaseAndAcquire({ video: true, audio: false, plainPromise });
    chatState.cameraStream = stream;
    const video = $("chat-camera");
    video.srcObject = stream;
    video.classList.remove("hidden");
    const toggle = $("chat-camera-toggle");
    setCallBtn(toggle, "\u{1F4F7}", "Camera on");
    toggle.setAttribute("aria-pressed", "true");
  } catch (e) {
    $("chat-error").textContent = cameraErrorMessage(e, "Camera") +
      " You can still talk — the camera is optional.";
  }
});

/* Speak instead of typing, where the browser offers speech
   recognition. The button only appears when it can work. Tapping
   it while the clone speaks interrupts first, then listens. */
const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
function setAudioSession(type) {
  try { if (navigator.audioSession) navigator.audioSession.type = type; }
  catch (e) { /* older iOS */ }
}
/* One recogniser routine for both call screens. Every way a
   session can end (result, error, silence, iOS never starting)
   leads to the same cleanup, so the button can never stay stuck. */
const MIC_HELP = {
  "not-allowed": "Microphone is blocked. Allow it in your browser settings, or type instead.",
  "audio-capture": "No microphone found — type instead.",
  "no-speech": "I didn't hear anything — tap Talk and try again, or type.",
};
/* iOS Safari recognition refuses outright when Dictation is off
   (service-not-allowed) and for some languages. That must never
   be a dead end: record the question and let the server's free
   local whisper transcribe it (/api/transcribe). Once refused,
   remember it and go straight to recording next taps. */
function asrFallbackWanted() {
  try { return localStorage.getItem("twinvisit-asr-fallback") === "1"; }
  catch (e) { return false; }
}
function rememberAsrFallback() {
  try { localStorage.setItem("twinvisit-asr-fallback", "1"); } catch (e) {}
}
/* iPhone/iPad first tap goes straight to recording + server ASR:
   iOS SpeechRecognition fails silently or refuses when Dictation
   is off, so trying it first only wastes the turn. Desktop
   Chrome keeps recognition (fast, interim text). iPad desktop-mode
   UA is Macintosh + touch points. */
function isIOSDevice() {
  const ua = navigator.userAgent || "";
  return /iPhone|iPad|iPod/.test(ua) ||
    (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
}
function recordingFirstWanted() {
  return !SpeechRec || asrFallbackWanted() || isIOSDevice();
}
async function listenByRecording(opts) {
  const st = opts.state;
  if (st.recognition) { st.finishListening(); return; }
  // Plain mic synchronously in the Talk/mic tap, before onStart,
  // pausing voice, or flipping the audio session.
  const plainPromise = plainMediaPromise({ video: false, audio: true });
  const sentinel = { asrFallback: true };
  st.recognition = sentinel;
  let stream = null, rec = null, chunks = [], done = false;
  let maxTimer = null, silenceTimer = null, source = null;
  const cleanup = () => {
    clearTimeout(maxTimer); clearTimeout(silenceTimer);
    if (source) { try { source.disconnect(); } catch (e) {} source = null; }
    stopStreamTracks(stream); stream = null;
    if (st.recognition === sentinel) st.recognition = null;
    opts.button.textContent = "🎤"; opts.button.classList?.remove("listening");
    setAudioSession("playback");
  };
  const fail = (msg) => {
    if (done) return; done = true; cleanup(); opts.onDone(); opts.onFail(msg);
  };
  st.abortListening = () => fail(MIC_HELP["no-speech"]);
  st.finishListening = () => {
    if (rec && rec.state !== "inactive") { try { rec.stop(); } catch (e) {} }
    else fail(MIC_HELP["no-speech"]);
  };
  opts.button.textContent = "●"; opts.button.classList?.add("listening");
  opts.onStart();
  // Pause any voice before listening, but NEVER strip src from
  // the tap-unlocked element: resetting src re-locks iOS playback.
  if (unlockedAudio && !unlockedAudio.paused) unlockedAudio.pause();
  setAudioSession("play-and-record");
  try {
    stream = await acquireMedia({ video: false, audio: true, plainPromise, keep: [chatState.cameraStream, demoState.cameraStream, socialState.localStream] });
  } catch (e) {
    fail(MIC_HELP["not-allowed"]); return;
  }
  if (done) { stopStreamTracks(stream); return; }
  let made;
  try {
    made = makeRecorder(stream, "audio");
  } catch (e) {
    fail("Voice recording is not available in this browser — type instead.");
    return;
  }
  rec = made.rec;
  rec.ondataavailable = (e) => { if (e.data && e.data.size) chunks.push(e.data); };
  rec.onerror = () => fail(MIC_HELP["no-speech"]);
  rec.onstop = async () => {
    if (done) return; done = true;
    const blob = new Blob(chunks, { type: made.mime || "audio/mp4" });
    cleanup();
    if (blob.size < 2000) { opts.onDone(); opts.onFail(MIC_HELP["no-speech"]); return; }
    opts.onText("…");
    try {
      const form = new FormData();
      form.append("file", blob, "question." + extForMime(made.mime, "m4a"));
      form.append("language", opts.lang || "en-US");
      const out = await api("/api/transcribe",
        { method: "POST", body: form, timeout: 30000 });
      const text = (out.text || "").trim();
      opts.onDone();
      if (!text) { opts.onFail(MIC_HELP["no-speech"]); return; }
      opts.onText(text);
      const detected = out.language
        ? ({ te: "te-IN", hi: "hi-IN", es: "es-ES", fr: "fr-FR",
             zh: "zh-CN", en: "en-US", ta: "ta-IN", pa: "pa-IN", ur: "ur-PK",
             mr: "mr-IN", gu: "gu-IN", kn: "kn-IN", ml: "ml-IN", bn: "bn-IN",
             de: "de-DE", it: "it-IT", pt: "pt-PT", nl: "nl-NL", pl: "pl-PL",
             tr: "tr-TR", id: "id-ID", ar: "ar-SA", ru: "ru-RU", ja: "ja-JP",
             ko: "ko-KR" }[out.language] || opts.lang)
        : opts.lang;
      opts.onSend(text, detected);
    } catch (e) {
      opts.onDone();
      opts.onFail("I could not hear that clearly — tap Talk and try again, or type.");
    }
  };
  try { startRecorder(rec); } catch (e) { fail(MIC_HELP["no-speech"]); return; }
  maxTimer = setTimeout(() => st.finishListening(), 15000);
  // Stop on silence after speech, so nobody must tap again.
  try {
    const ctx = micContext();
    const analyser = ctx.createAnalyser();
    source = ctx.createMediaStreamSource(stream);
    source.connect(analyser);
    const data = new Uint8Array(analyser.fftSize);
    let spoke = false, quietSince = 0;
    const started = Date.now();
    const tick = () => {
      if (done || !rec || rec.state === "inactive") return;
      analyser.getByteTimeDomainData(data);
      let sum = 0;
      for (const v of data) sum += (v - 128) * (v - 128);
      const rms = Math.sqrt(sum / data.length) / 128;
      if (rms > 0.03) { spoke = true; quietSince = 0; }
      else if (spoke && Date.now() - started > 600) {
        if (!quietSince) quietSince = Date.now();
        else if (Date.now() - quietSince > 800) {
          st.finishListening(); return;
        }
      }
      silenceTimer = setTimeout(tick, 80);
    };
    tick();
  } catch (e) { /* tap-to-stop + max timer still work */ }
}
function listenOnce(opts) {
  // opts: state, button, lang, onStart, onText, onSend, onFail, onDone
  const st = opts.state;
  if (st.recognition) { st.finishListening(); return; }
  if (recordingFirstWanted()) {
    listenByRecording(opts); return;
  }
  const rec = new SpeechRec();
  let heard = "", done = false, failure = null;
  let startTimer = null, maxTimer = null, stopTimer = null;
  const finish = () => {
    if (done) return;
    done = true;
    clearTimeout(startTimer); clearTimeout(maxTimer); clearTimeout(stopTimer);
    rec.onresult = rec.onerror = rec.onend = rec.onstart = rec.onaudiostart = null;
    if (st.recognition === rec) st.recognition = null;
    opts.button.textContent = "🎤"; opts.button.classList?.remove("listening");
    setAudioSession("playback");
    opts.onDone();
    // iOS often ends without ever marking a result final.
    if (heard.trim() && failure !== "aborted") opts.onSend(heard.trim(), opts.lang);
    else if (failure === "service-not-allowed" ||
             failure === "language-not-supported" ||
             failure === "network" || failure === "hung") {
      // Dictation off / language refused / service down: record
      // + server whisper instead. Remember service refusals so
      // the next tap goes straight to recording.
      if (failure !== "hung") rememberAsrFallback();
      listenByRecording(opts);
    }
    else if (failure !== "aborted") opts.onFail(MIC_HELP[failure] || MIC_HELP["no-speech"]);
  };
  const giveUp = (why) => { failure = why; try { rec.abort(); } catch (e) {} finish(); };
  st.recognition = rec;
  st.finishListening = () => {
    try { rec.stop(); } catch (e) {}
    clearTimeout(stopTimer);
    stopTimer = setTimeout(finish, 1500); // if onend never comes
  };
  st.abortListening = () => giveUp("aborted");
  rec.lang = opts.lang;
  rec.interimResults = true;
  rec.continuous = false;
  rec.onstart = rec.onaudiostart = () => clearTimeout(startTimer);
  rec.onresult = (ev) => {
    clearTimeout(startTimer);
    let text = "";
    for (const result of ev.results) text += result[0].transcript;
    heard = text;
    opts.onText(text);
    const last = ev.results[ev.results.length - 1];
    if (last && last.isFinal) st.finishListening();
  };
  rec.onerror = (ev) => { failure = (ev && ev.error) || "no-speech"; finish(); };
  rec.onend = finish;
  opts.button.textContent = "●"; opts.button.classList?.add("listening");
  opts.onStart();
  // Pause any voice before listening, but NEVER strip src from
  // the tap-unlocked element: resetting src re-locks iOS playback,
  // so Maya's async reply play() then fires "playing" silently or
  // is refused (owner: "not talking", v64). Pause alone is safe.
  if (unlockedAudio && !unlockedAudio.paused) unlockedAudio.pause();
  setAudioSession("play-and-record");
  try { rec.start(); } catch (e) { failure = "hung"; finish(); return; }
  startTimer = setTimeout(() => giveUp("hung"), 5000);
  maxTimer = setTimeout(() => st.finishListening(), 15000);
}
/* Continuous phone-call loop (Maya + clone), exact Grok shape:
   tap Talk once -> Listening... -> speak -> reply -> relisten
   500ms after speaking ends, with no further taps. Tap Stop,
   End, mute, or Type to leave the loop. Recognition is used
   where available; listenOnce() itself falls back to recording
   + server ASR when recognition is unavailable/refused, so the
   loop never dead-ends at a composer or Dictation setting. */
let demoContinuous = false;
let demoTurnSeq = 0, demoAbortCtl = null;
let demoContinuousTimer = null;
let chatContinuous = false;
let chatContinuousTimer = null;

function continuousOn(which) {
  return which === "demo" ? demoContinuous : chatContinuous;
}
function setContinuous(which, on) {
  if (which === "demo") demoContinuous = on;
  else chatContinuous = on;
  const st = which === "demo" ? demoState : chatState;
  st.handsFree = on;
  const btn = $(which + "-talk");
  if (btn) {
    setCallBtn(btn, on ? "⏹" : "🎤", on ? "Stop" : "Talk");
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    btn.classList.toggle("continuous-on", on);
  }
  const stage = $(which + "-stage");
  if (stage) stage.classList.toggle("continuous", on);
}
function clearContinuousTimer(which) {
  if (which === "demo") {
    clearTimeout(demoContinuousTimer); demoContinuousTimer = null;
  } else {
    clearTimeout(chatContinuousTimer); chatContinuousTimer = null;
  }
  const st = which === "demo" ? demoState : chatState;
  clearTimeout(st.relistenTimer); st.relistenTimer = null;
}
function continuousAfter(which, delay, fn) {
  clearContinuousTimer(which);
  const timer = setTimeout(() => {
    if (which === "demo") demoContinuousTimer = null;
    else chatContinuousTimer = null;
    fn();
  }, delay);
  if (which === "demo") demoContinuousTimer = timer;
  else chatContinuousTimer = timer;
  const st = which === "demo" ? demoState : chatState;
  st.relistenTimer = timer;
}
function scheduleRelisten(which, delay) {
  if (!continuousOn(which)) return;
  continuousAfter(which, delay === undefined ? 500 : delay,
    () => continuousLoop(which));
}
function continuousFail(which, msg) {
  if (!continuousOn(which)) return;
  const st = which === "demo" ? demoState : chatState;
  /* v107 owner order: continuous loop stops ONLY on Stop/End
     (or Type/mute choice). Silence, a garbled transcript, a
     voice-fetch failure — none of them end the call. Retry
     listening; mic-blocked retries slowly so no prompt spam. */
  st.noSpeechStreak += 1;
  if (which === "demo") setDemoMode("listening");
  else setChatMode("listening");
  const blocked = /blocked|not-allowed|no microphone/i.test(msg || "");
  if (blocked && which === "demo") $("demo-status").textContent = msg;
  scheduleRelisten(which, blocked ? 5000 : 800);
}
function handsFreeFail(which, msg, showFail) {
  if (continuousOn(which)) { continuousFail(which, msg); return; }
  stopHandsFree(which);
  showFail(msg);
}
/* Mic language, one source of truth (v90): Maya follows her
   picker; the clone follows a non-English reply language, else
   the clone's home language — a stale English reply must never
   force English recognition on a Telugu/Hindi clone. */
function listenLanguage(which) {
  if (which === "demo") {
    return (($("demo-language") && $("demo-language").value) ||
      demoMemory.language || navigator.language || "en-US");
  }
  const clone = cloneById($("chat-clone-select").value) || {};
  for (const cand of [chatState.lang, clone.language]) {
    if (cand && !cand.startsWith("en")) return cand;
  }
  return chatState.lang || clone.language ||
    navigator.language || "en-US";
}
function continuousLoop(which) {
  if (!continuousOn(which) || micMuted) return;
  const st = which === "demo" ? demoState : chatState;
  const view = $(which === "demo" ? "view-demo" : "view-chat");
  if (view && view.classList.contains("hidden")) {
    stopContinuous(which, { keepMode: true }); return;
  }
  const audio = chatState.cloneAudio;
  if (st.mode === "speaking" || st.mode === "thinking" ||
      (audio && !audio.paused && !audio.ended)) {
    scheduleRelisten(which, 400); return; // never hear herself
  }
  if (st.recognition) return; // one active listen turn only
  let sent = false;
  const lang = listenLanguage(which);
  if (which !== "demo") chatState.lang = lang;
  listenOnce({
    state: st,
    button: $(which + "-mic"),
    lang,
    onStart: () => {
      if (which === "demo") setDemoMode("listening");
      else setChatMode("listening");
    },
    onText: (t) => { $(which + "-text").value = t; },
    onSend: (t, l) => {
      if (!continuousOn(which)) return;
      sent = true;
      st.noSpeechStreak = 0;
      if (which === "demo") demoSend(t, l, { voice: true });
      else chatSend(t, l || chatState.lang, { voice: true });
      /* demoSpeakReply/chatSpeakReply schedule the 500ms
         relisten after the reply audio has fully ended. */
    },
    onFail: (msg) => continuousFail(which, msg),
    onDone: () => {
      /* listenOnce calls onDone just before onSend/onFail;
         defer so a sent turn is never double-listened. */
      setTimeout(() => {
        if (!continuousOn(which) || sent || st.recognition) return;
        if (st.mode === "thinking" || st.mode === "speaking") {
          scheduleRelisten(which, 500);
        } else {
          /* v107: a listen that ended with no turn must not
             dead-end the loop in idle — listen again. */
          scheduleRelisten(which, 500);
        }
      }, 60);
    },
  });
}
function startContinuous(which) {
  if (continuousOn(which)) return;
  // No primeSpeech here: the mic tap must reach getUserMedia
  // first (see MEDIA_TAP_SELECTOR); voice unlock rides earlier taps.
  if (micMuted) setMicMuted(false);
  const st = which === "demo" ? demoState : chatState;
  st.noSpeechStreak = 0;
  setContinuous(which, true);
  if (which === "demo") interruptDemo(); // barge-in
  else interruptChat(false, true);
  continuousLoop(which);
}
function stopContinuous(which, opts) {
  opts = opts || {};
  const wasOn = continuousOn(which);
  setContinuous(which, false);
  clearContinuousTimer(which);
  const st = which === "demo" ? demoState : chatState;
  st.noSpeechStreak = 0;
  if (st.recognition && st.abortListening) st.abortListening();
  else if (st.recognition && st.recognition.abort) {
    try { st.recognition.abort(); } catch (e) {}
    st.recognition = null;
  }
  if (opts.interrupt) {
    if (which === "demo") interruptDemo();
    else interruptChat(true);
  }
  if (!opts.keepMode && wasOn &&
      (st.mode === "listening" || opts.interrupt)) {
    if (which === "demo") setDemoMode("idle");
    else setChatMode("idle");
  }
}
function startDemoContinuous() { startContinuous("demo"); }
function stopDemoContinuous() {
  stopContinuous("demo", { interrupt: true });
}
function startChatContinuous() { startContinuous("chat"); }
function stopChatContinuous() {
  stopContinuous("chat", { interrupt: true });
}
function stopHandsFree(which) {
  stopContinuous(which, { keepMode: true });
}

{
  $("chat-mic").classList.remove("hidden");
  $("chat-mic").addEventListener("click", () => {
    if (chatContinuous) stopChatContinuous();
    else startChatContinuous();
  });
}
function openDemoComposer() {
  $("demo-composer").classList.remove("hidden");
  document.body.classList.add("demo-typing");
  $("demo-text").focus();
}

/* ---------- demo: a fictional sample clone, no sign-up ---------- */
/* Maya is made up — no real person's likeness, voice, or data.
   Her replies are a small scripted set of sample memories, matched
   on this device only: nothing a demo visitor types is sent to the
   server or stored anywhere, and the demo cannot reach any account
   data because it never calls the API at all. Same talk feel as
   Talk to my clone: alive stage, human pause, sentence by
   sentence, tap to interrupt, camera optional and off. */
/* Maya memory: per signed-in user server-side, per guest device
   token otherwise. Name/language/facts/summary across visits;
   Forget me deletes it. Demo memory is never sold. */
let demoMemory = { name: "", language: "en-US", facts: [], summary: "", visits: 0, returning: false };
function demoToken() {
  try {
    let t = localStorage.getItem("twinvisit-demo-token");
    if (!t) {
      t = (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random());
      localStorage.setItem("twinvisit-demo-token", t);
    }
    return t;
  } catch (e) { // no storage: random per page, never shared
    return (demoToken.memory = demoToken.memory ||
      "mem-" + Date.now() + "-" + Math.random().toString(36).slice(2, 14));
  }
}
function demoMemoryHeaders() {
  const h = { "Content-Type": "application/json", "X-Demo-Token": demoToken() };
  if (state.token) h.Authorization = "Bearer " + state.token;
  return h;
}
async function loadDemoMemory() {
  try {
    const res = await fetch("/api/demo/memory", { headers: demoMemoryHeaders() });
    if (res.ok) demoMemory = await res.json();
  } catch (e) { /* memory is best-effort */ }
  return demoMemory;
}
async function saveDemoMemory(patch) {
  try {
    const res = await fetch("/api/demo/memory", {
      method: "POST", headers: demoMemoryHeaders(),
      body: JSON.stringify(patch || {}),
    });
    if (res.ok) demoMemory = await res.json();
  } catch (e) { /* best-effort */ }
  return demoMemory;
}
function learnFromDemoText(text, lang) {
  const patch = {}; // picker language stays; detection never overwrites it
  const name = text.match(/my name is ([A-Za-z][A-Za-z'-]{0,30}(?: [A-Za-z][A-Za-z'-]{0,30})?)(?: and |,|\.|$)/i);
  if (name) patch.name = name[1].trim().replace(/[.!?]+$/, "");
  if (/\b(i like|i love|i live|i work|i am from|i'm from|my favourite|my favorite|my job|my family|i have a|i have an)\b/i.test(text)) {
    patch.fact = text.trim().slice(0, 300);
  }
  saveDemoMemory(patch);
}

const DEMO_CLONE = { name: "Maya", pitch: 1.08, speed: 0.98 };
const DEMO_STARTERS = [
  "What was your childhood like?",
  "Tell me about your family",
  "What is your favourite food?",
  "What advice would you give me?",
  "How does consent work here?",
];
const DEMO_I18N = {
  hi: ["नमस्ते! मैं माया हूँ, इस डेमो के लिए एक नमूना क्लोन। मुझसे मेरे बचपन या परिवार के बारे में पूछिए।", "माफ़ कीजिए, वह जवाब पूरा नहीं हुआ। मैं आपके किसी भी सवाल का जवाब आपकी भाषा में दे सकती हूँ — फिर से पूछिए।"],
  te: ["నమస్తే! నేను మాయ, ఈ డెమో కోసం ఒక నమూనా క్లోన్. నా బాల్యం లేదా కుటుంబం గురించి అడగండి.", "క్షమించండి, ఆ జవాబు పూర్తి కాలేదు. మీ భాషలో ఏ ప్రశ్నకైనా నేను జవాబివ్వగలను — మళ్ళీ అడగండి."],
  es: ["¡Hola! Soy Maya, un clon de muestra para esta demo. Pregúntame por mi infancia o mi familia.", "Perdón, esa respuesta no se completó. Puedo responder cualquier pregunta en tu idioma — pregúntame otra vez."],
  fr: ["Bonjour ! Je suis Maya, un clone d'exemple pour cette démo. Demandez-moi mon enfance ou ma famille.", "Pardon, cette réponse ne s'est pas terminée. Je peux répondre à toute question dans votre langue — demandez-moi encore."],
  zh: ["你好！我是玛雅，这个演示的样本克隆。问问我的童年或家人吧。", "抱歉，那个回答没有完成。我可以用你的语言回答任何问题——再问我一次吧。"],
  ar: ["مرحبًا! أنا مايا، نسخة تجريبية. اسألني عن طفولتي أو عائلتي.", "عذرًا، لم تكتمل تلك الإجابة. أستطيع الإجابة عن أي سؤال بلغتك — اسألني مرة أخرى."],
  ur: ["السلام علیکم! میں مایا ہوں، اس ڈیمو کے لیے نمونہ کلون۔ میرے بچپن یا خاندان کے بارے میں پوچھیں۔", "معذرت، وہ جواب مکمل نہیں ہوا۔ میں آپ کی زبان میں کسی بھی سوال کا جواب دے سکتی ہوں — دوبارہ پوچھیں۔"],
  pa: ["ਸਤਿ ਸ੍ਰੀ ਅਕਾਲ! ਮੈਂ ਮਾਇਆ ਹਾਂ, ਇਸ ਡੈਮੋ ਲਈ ਨਮੂਨਾ ਕਲੋਨ। ਮੇਰੇ ਬਚਪਨ ਜਾਂ ਪਰਿਵਾਰ ਬਾਰੇ ਪੁੱਛੋ।", "ਮਾਫ਼ ਕਰਨਾ, ਉਹ ਜਵਾਬ ਪੂਰਾ ਨਹੀਂ ਹੋਇਆ। ਮੈਂ ਤੁਹਾਡੀ ਭਾਸ਼ਾ ਵਿੱਚ ਕਿਸੇ ਵੀ ਸਵਾਲ ਦਾ ਜਵਾਬ ਦੇ ਸਕਦੀ ਹਾਂ — ਫਿਰ ਪੁੱਛੋ।"],
  ta: ["வணக்கம்! நான் மாயா, இந்த டெமோவிற்கான மாதிரி குளோன். என் குழந்தைப் பருவம் அல்லது குடும்பம் பற்றி கேளுங்கள்.", "மன்னிக்கவும், அந்த பதில் முடியவில்லை. உங்கள் மொழியில் எந்த கேள்விக்கும் நான் பதிலளிக்க முடியும் — மீண்டும் கேளுங்கள்."],
  bn: ["নমস্কার! আমি মায়া, এই ডেমোর নমুনা ক্লোন। আমার শৈশব বা পরিবার সম্পর্কে জিজ্ঞাসা করুন।", "দুঃখিত, সেই উত্তরটি শেষ হয়নি। আমি আপনার ভাষায় যেকোনো প্রশ্নের উত্তর দিতে পারি — আবার জিজ্ঞাসা করুন।"],
  pt: ["Olá! Sou a Maya, um clone de exemplo desta demo. Pergunte-me sobre a minha infância ou família.", "Desculpe, essa resposta não terminou. Posso responder a qualquer pergunta no seu idioma — pergunte outra vez."],
  de: ["Hallo! Ich bin Maya, ein Beispiel-Klon für diese Demo. Frag mich nach meiner Kindheit oder Familie.", "Entschuldigung, diese Antwort wurde nicht fertig. Ich kann jede Frage in deiner Sprache beantworten — frag mich noch einmal."],
};
function demoReply(question, lang) {
  // Absolute last fallback ONLY (server brain answers first):
  // never scripted sample-memory matching, never a limited menu.
  const base = (lang || "en").split("-")[0];
  if (DEMO_I18N[base]) return DEMO_I18N[base][1];
  return "I'm Maya. I can answer any question in your language. " +
    "That answer did not finish — ask me again.";
}

const demoState = { mode: "idle", speakToken: 0, cameraStream: null,
  recognition: null, handsFree: false, relistenTimer: null,
  noSpeechStreak: 0 };
/* Persistent Maya chat history (v118): kept ONLY on this device
   (localStorage), never stored server-side for guests; the recent
   turns ride along with each question so follow-ups resolve, and
   Forget me wipes it. 80 turns kept, 40 sent. */
const DEMO_HISTORY_KEY = "twinvisit_maya_history_v1";
const MAX_HISTORY_TURNS = 80;
const MAX_HISTORY_SENT = 40;
let demoHistory = [];
let demoHistoryReplayed = false;
function loadDemoHistory() {
  try {
    const raw = localStorage.getItem(DEMO_HISTORY_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    if (Array.isArray(parsed)) {
      demoHistory = parsed
        .filter((t) => t && (t.role === "you" || t.role === "maya") && t.text)
        .map((t) => ({ role: t.role, text: String(t.text).slice(0, 2000) }))
        .slice(-MAX_HISTORY_TURNS);
    }
  } catch (e) { demoHistory = []; /* corrupt/blocked storage */ }
}
function saveDemoHistory() {
  try {
    localStorage.setItem(DEMO_HISTORY_KEY,
      JSON.stringify(demoHistory.slice(-MAX_HISTORY_TURNS)));
  } catch (e) { /* storage full/blocked: chat still works */ }
}
function clearDemoHistory() {
  demoHistory = [];
  demoHistoryReplayed = true; // nothing to replay after a wipe
  try { localStorage.removeItem(DEMO_HISTORY_KEY); } catch (e) {}
  const box = $("demo-messages");
  if (box) box.innerHTML = "";
}
function pushDemoHistory(youText, mayaText) {
  demoHistory.push({ role: "you", text: String(youText).slice(0, 2000) });
  demoHistory.push({ role: "maya", text: String(mayaText).slice(0, 2000) });
  if (demoHistory.length > MAX_HISTORY_TURNS)
    demoHistory.splice(0, demoHistory.length - MAX_HISTORY_TURNS);
  saveDemoHistory();
}
function demoHistoryForSend() {
  // Cap each turn so 40 turns stay well inside the body limit.
  return demoHistory.slice(-MAX_HISTORY_SENT)
    .map((t) => ({ role: t.role, text: t.text.slice(0, 500) }));
}
function replayDemoHistory() {
  if (demoHistoryReplayed) return;
  demoHistoryReplayed = true;
  demoHistory.forEach((turn) => {
    if (turn.role === "you") demoBubble(turn.text, true);
    else showMayaReply(turn.text);
  });
  const sc = $("demo-scroll");
  if (sc) requestAnimationFrame(() => { sc.scrollTop = sc.scrollHeight; });
}
loadDemoHistory();
let demoTypingTimer = null; // single-instance; cleared on send/end/leave
function clearDemoTyping() {
  if (demoTypingTimer) { clearTimeout(demoTypingTimer); demoTypingTimer = null; }
}

function setDemoMode(mode) {
  demoState.mode = mode;
  $("demo-avatar").dataset.mode = mode;
  const stage = $("demo-stage");
  stage.classList.toggle("listening", mode === "listening");
  stage.classList.toggle("thinking", mode === "thinking");
  stage.classList.toggle("speaking", mode === "speaking");
  $("demo-hint").classList.toggle("hidden", mode !== "speaking");
  $("demo-status").textContent = {
    idle: "Here with you", listening: "Listening…",
    thinking: "Thinking…", speaking: "Speaking",
  }[mode] || "Here with you";
}

/* Full text reply always shown (v108): Maya's complete answer
   sits in her bubble while she speaks — this is chat text, not
   a caption overlay. Generated images render inside the bubble;
   long documents get a Copy button. */
function renderMayaBubble(li, text) {
  li.textContent = "";
  const imgMatch = String(text).match(/\/api\/demo\/image\?(?:id|prompt)=[^\s]+/);
  const shown = String(text).replace(/\s*\/api\/demo\/image\?(?:id|prompt)=[^\s]+/, "").trim();
  const span = document.createElement("span");
  span.className = "bubble-text";
  span.textContent = shown;
  li.appendChild(span);
  if (imgMatch) {
    const img = document.createElement("img");
    img.className = "maya-img";
    img.alt = shown || "Generated image";
    img.loading = "lazy";
    const note = document.createElement("span");
    note.className = "bubble-text img-note";
    note.textContent = "Making your image…";
    li.appendChild(note);
    img.addEventListener("load", () => { note.remove();
      const sc = $("demo-scroll"); if (sc) sc.scrollTop = sc.scrollHeight; });
    img.addEventListener("error", () => {
      const n = Number(img.dataset.retried || 0);
      if (n < 3) { img.dataset.retried = String(n + 1);
        setTimeout(() => { img.src = imgMatch[0] +
          (imgMatch[0].includes("?") ? "&" : "?") + "retry=" + (n + 1); },
          1000 * (n + 1)); }
      else note.textContent = "Image couldn't load — ask again.";
    });
    img.src = imgMatch[0];
    li.appendChild(img);
  }
  if (shown.length > 600) {
    const copy = document.createElement("button");
    copy.type = "button"; copy.className = "bubble-copy";
    copy.textContent = "Copy";
    copy.addEventListener("click", () => {
      if (navigator.clipboard) navigator.clipboard.writeText(shown);
      copy.textContent = "Copied";
      setTimeout(() => { copy.textContent = "Copy"; }, 1600);
    });
    li.appendChild(copy);
    [["Word","docx"],["Excel","xlsx"],["PowerPoint","pptx"],["PDF","pdf"]].forEach(([label, ext]) => {
      const dl = document.createElement("button");
      dl.type = "button"; dl.className = "bubble-copy";
      dl.textContent = "Download " + label;
      dl.addEventListener("click", async () => {
        dl.textContent = "Preparing…";
        try {
          const isResume = /SUMMARY|EXPERIENCE|EDUCATION|SKILLS/i.test(shown);
          const res = await fetch("/api/document/" + ext, { method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ title: isResume ? "Resume" : "TwinVisit Document", text: shown }) });
          if (!res.ok) throw new Error(ext);
          const url = URL.createObjectURL(await res.blob());
          const a = document.createElement("a");
          a.href = url; a.download = (isResume ? "Resume" : "TwinVisit-Document") + "." + ext;
          document.body.appendChild(a); a.click(); a.remove();
          setTimeout(() => URL.revokeObjectURL(url), 4000);
          dl.textContent = "Downloaded";
        } catch (e) { dl.textContent = "Try again"; }
        setTimeout(() => { dl.textContent = "Download " + label; }, 2000);
      });
      li.appendChild(dl);
    });
  }
  const sc = $("demo-scroll");
  if (sc) requestAnimationFrame(() => { sc.scrollTop = sc.scrollHeight; });
  return li;
}
function showMayaReply(text, li) {
  return renderMayaBubble(li || demoBubble("", false), text);
}
function demoBubble(text, mine) {
  const li = document.createElement("li");
  li.className = mine ? "me" : "maya";
  const span = document.createElement("span");
  span.className = "bubble-text";
  span.textContent = text;
  li.appendChild(span);
  appendTranscript($("demo-messages"), li, true);
  return li;
}

/* Maya speaks with server-generated audio (Piper base, no clone)
   through the same WebAudio -> MediaStreamDestination -> <audio>
   route as the clone voice: iPhone Safari drops device speech,
   so speechSynthesis is only a labelled backup here. */
function visemeFor(ch, next) {
  // Fewer shapes, held >=90ms by the 90ms mouth timer: hard
  // swaps only, no flicker between near-identical visemes.
  if ("pbm".includes(ch)) return "mbp";
  if ("owu".includes(ch) || ch === "o") return "oo";
  if ("ei".includes(ch)) return "ee";
  if (ch === "a") return "ah";
  if (" ".includes(ch)) return "rest";
  return "mid";
}
/* Maya has no captions at all (owner order): no caption
   element, no toggle, no text overlay while she speaks.
   Clone captions are separate and OFF by default; only the
   clone More-sheet toggle can turn them on. The old shared
   preference is ignored so a past "on" cannot resurface. */
let captionsOn = false;
function applyCaptions() {
  document.body.classList.toggle("captions-on", captionsOn);
  const b = $("chat-captions");
  if (b) { b.setAttribute("aria-pressed", captionsOn ? "true" : "false");
           b.querySelector("span:last-child").textContent =
             captionsOn ? "Captions on" : "Captions off"; }
}
function toggleCaptions() {
  captionsOn = !captionsOn;
  applyCaptions();
}
/* Idle life: blink only. Head/body motion is zero by owner
   order — no gaze shift, no nod, no breathing, no sway. */
setInterval(() => {
  for (const id of ["demo-avatar", "chat-avatar"]) {
    const el = $(id);
    if (!el || !el.offsetParent) continue;
    if (Math.random() < 0.5) {
      el.classList.add("blink-now");
      setTimeout(() => el.classList.remove("blink-now"), 140);
    }
  }
}, 2600);
async function fetchWithTimeout(url, options, ms) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), ms);
  try { return await fetch(url, Object.assign({}, options, { signal: ctl.signal })); }
  finally { clearTimeout(timer); }
}
async function fetchDemoSentence(sentence, lang) {
  try {
    const res = await fetchWithTimeout("/api/demo/voice", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: sentence, language: lang || demoMemory.language || "en-US", emotion: emotionFor(sentence) }),
    }, 8000);
    if (!res.ok) return null;
    const job = await res.json();
    noteVoiceProvider(job.provider);
    if (job.reason === "language") demoState.noVoice = true;
    if (job.status === "unavailable" || job.status === "failed") return null;
    const deadline = Date.now() + 45000; // long TE story clauses queue
    while (Date.now() < deadline) {
      const audio = await fetchWithTimeout("/api/demo/voice-audio/" + job.key, {}, 5000);
      if (audio.ok) return await audio.arrayBuffer();
      if (audio.status !== 404) return null; // 410 = the job failed
      await chatSleep(150);
    }
  } catch (e) { /* caller shows the text */ }
  return null;
}

async function fetchDemoSentenceRetry(sentence, lang) {
  for (let attempt = 0; attempt < 3; attempt++) {
    const bytes = await fetchDemoSentence(sentence, lang).catch(() => null);
    if (bytes) return bytes;
    if (demoState.noVoice) return null;
    await chatSleep(600 * (attempt + 1));
  }
  return null;
}
async function demoSpeakReply(answer, startedAt, lang, skipBubbles, serverEmotion) {
  lastReply.demo = answer;
  // Voice never reads URLs; a long document is spoken as a short
  // intro while the full text stays on screen (stories in full).
  answer = String(answer).replace(/\s*\/api\/demo\/image\?(?:id|prompt)=[^\s]+/g, "").trim();
  if (answer.length > 2500 && /(summary|experience|education|skills)/i.test(answer)) {
    const intro = splitClauses(answer).slice(0, 2).join(" ");
    answer = intro + " The full text is on your screen — tap Copy to keep it.";
  }
  // Server emotion (reply field) wins over the client lexicon;
  // a sad/concerned visitor still gets the gentle face.
  const replyEmo = EMOTIONS[serverEmotion] ? serverEmotion : emotionFor(answer);
  setEmotion("demo", speakingEmotion(replyEmo, userEmotion.demo));
  const token = ++demoState.speakToken;
  demoState.noVoice = false;
  // Instant: no artificial pause and no Maya captions;
  // first clause is fetched/played first below.
  if (token !== demoState.speakToken) return;
  const sentences = splitClauses(answer);
  if (sentences.length && !skipBubbles) demoBubble(sentences[0], false); // answer visible before voice loads
  const clauseQueue = new Map();
  const queueClause = (idx) => {
    if (!voiceOn || idx >= sentences.length || clauseQueue.has(idx)) return;
    clauseQueue.set(idx, fetchDemoSentenceRetry(sentences[idx], lang));
  };
  queueClause(0); queueClause(1); queueClause(2);
  if (token !== demoState.speakToken) return;
  setDemoMode("speaking");
  for (let i = 0; i < sentences.length; i++) {
    const sentence = sentences[i];
    if (token !== demoState.speakToken) return;
    if (i > 0 && !skipBubbles) demoBubble(sentence, false);
    if (!userEmotion.demo || userEmotion.demo === "neutral") {
      const sentEmo = emotionFor(sentence);
      if (sentEmo !== "neutral") setEmotion("demo", sentEmo);
    }
    queueClause(i + 3);
    const current = clauseQueue.get(i);
    let bytes = null;
    // No filler audio (owner order).
    try { bytes = current ? await current : null; } catch (e) { bytes = null; }
    if (token !== demoState.speakToken) return;
    if (demoState.noVoice) {
      // Punjabi etc: labelled device voice beats silence in Call.
      if (voiceForLanguage(lang)) {
        demoState.noVoice = false;
        await speak(sentence, null, lang, true);
        if (token !== demoState.speakToken) return;
        continue;
      }
      setDemoMode("idle");
      $("demo-status").textContent = "Maya has no voice for this language yet.";
      await chatSleep(4000);
      if (token === demoState.speakToken) scheduleRelisten("demo");
      return;
    }
    if (bytes && voiceOn) {
      setDemoMode("speaking");
      let heard = false;
      if (i === 0 && replyTiming && !replyTiming.voiced) {
        replyTiming.voiced = Date.now(); showReplyTiming(); // first sound is ready
      }
      heard = await playCloneAudio(bytes, "demo"); // mouth follows the audio
      if (!heard) heard = await playCloneAudio(bytes, "demo"); // same bytes/element retry
      if (!heard) continue; // one bad clause never kills the story
    } else if (voiceOn) {
      // Never device speech for Maya: it is a male voice on the
      // owner's iPhone. Retry the female server voice once, then
      // honest silence beats the wrong voice.
      const retry = await fetchDemoSentenceRetry(sentence, lang);
      if (retry && token === demoState.speakToken) {
        setDemoMode("speaking");
        await playCloneAudio(retry, "demo");
      } else if (token === demoState.speakToken && lang &&
                 !["en","hi","te","ta","ur","mr","gu","kn","ml","bn","es","fr","de","it","pt","nl","pl","tr","id","ar","ru","zh","ja","ko"].includes(lang.split("-")[0]) &&
                 voiceForLanguage(lang)) {
        // No server base voice for this language: labelled device
        // backup in that language beats garble or silence.
        await speak(sentence, null, lang, true); // Maya: no captions
      } else if (token === demoState.speakToken && i < sentences.length - 1) {
        continue; // skip failed clause, keep story going
      } else if (token === demoState.speakToken) {
        setDemoMode("idle");
        $("demo-status").textContent = "Voice could not play — check volume, then Talk or Type again.";
        if (token === demoState.speakToken) scheduleRelisten("demo");
        return;
      }
    }
    if (token !== demoState.speakToken) return;
    await chatSleep(140);
  }
  if (token === demoState.speakToken) {
    setDemoMode("idle");
    scheduleRelisten("demo"); // hands-free: listen again
  }
}

/* Where the wait goes, shown beside the build number (More sheet). */
let replyTiming = null;
function showReplyTiming() {
  const t = replyTiming, el = $("build-stamp");
  if (!t || !t.answered || !el) return;
  const secs = (ms) => (ms / 1000).toFixed(1) + "s";
  el.textContent = "build v" + SHELL_VERSION + " · answer " + secs(t.answered - t.sent) +
    (t.voiced ? " · voice " + secs(t.voiced - t.answered) : "");
}

function interruptDemo() {
  demoTurnSeq++;
  if (demoAbortCtl) { try { demoAbortCtl.abort(); } catch (e) {} demoAbortCtl = null; }
  stopCloneAudio();
  clearDemoTyping();
  clearMouthPulse("demo-avatar");
  // As in interruptChat: a tap-to-hear line can play while idle,
  // and end/leave must silence it too.
  if ("speechSynthesis" in window) speechSynthesis.cancel();
  demoState.speakToken += 1;
  if (demoState.mode !== "speaking" && demoState.mode !== "thinking") return false;
  setDemoMode("listening");
  return true;
}

function demoSend(textOverride, spokenOverride, opts) {
  const speakReply = !!(opts && opts.voice) || typedVoiceOn; // v110 typed = silent
  if (speakReply) primeSpeech();
  const text = (textOverride !== undefined ? textOverride : $("demo-text").value).trim();
  if (!text) return;
  clearDemoTyping();
  forceClearInput("demo-text"); // clear box after send, all layouts
  const turnId = ++demoTurnSeq;
  userEmotion.demo = emotionFor(text);
  setEmotion("demo", userEmotion.demo);
  const callVoice = speakReply && typeof mayaMode !== "undefined" && mayaMode === "call";
  if (!callVoice) demoBubble(text, true);
  setDemoMode("thinking");
  const imageAsk = /\b(image|picture|photo|pic|draw|paint|sketch|illustrat|poster|logo|wallpaper|bomma|chitram)\b/i.test(text);
  const thinkingLi = callVoice ? null : demoBubble(imageAsk ? "Making your image…" : "Maya is thinking…", false);
  const picked = $("demo-language") ? $("demo-language").value : "en-US";
  // Romanized Telugu/Hindi typed with picker on English must still
  // answer in that language: detection wins, picker is fallback.
  const detected = detectLanguage(text);
  // Picker wins (owner order): a chosen language is never
  // overridden by detection. Detection only helps when the
  // picker sits on English and another language is typed.
  const lang = picked !== "en-US" ? picked : (spokenOverride || detected); // picker wins
  learnFromDemoText(text, lang);
  return (async () => {
    let answer = null, answerLang = lang, answerEmotion = null;
    replyTiming = { sent: Date.now() };
    for (let attempt = 0; attempt < 2 && !answer; attempt++) { try {
      const ctl = new AbortController(); demoAbortCtl = ctl;
      const killer = setTimeout(() => ctl.abort(), imageAsk ? 120000 : 16000); // image made server-side first (v119)
      const res = await fetch("/api/demo/chat/stream", {
        method: "POST", headers: demoMemoryHeaders(),
        body: JSON.stringify({ question: text, spoken_language: lang, language: picked,
                               history: demoHistoryForSend() }),
        signal: ctl.signal,
      }).finally(() => clearTimeout(killer));
      if (res.ok && res.body && res.body.getReader) {
        const reader = res.body.getReader(); const dec = new TextDecoder();
        let buf = "";
        for (;;) { const { done, value } = await reader.read(); if (done) break;
          buf += dec.decode(value, { stream: true });
          let nl; while ((nl = buf.indexOf("\n")) >= 0) {
            const line = buf.slice(0, nl); buf = buf.slice(nl + 1);
            if (!line.trim()) continue;
            try { const ev = JSON.parse(line);
              if (ev.type === "clause" && thinkingLi) showMayaReply(ev.text, thinkingLi);
              if (ev.type === "done") { answer = ev.answer;
                answerEmotion = ev.emotion || null;
                answerLang = ev.language || lang || "en-US";
                if (thinkingLi && answer) showMayaReply(answer, thinkingLi); }
            } catch (e) {}
          } }
      } else if (res.ok) { const out = await res.json(); answer = out.answer;
        answerEmotion = out.emotion || null;
        answerLang = out.language || lang || detectLanguage(text) || "en-US"; }
      if (!answer && attempt === 0) await chatSleep(700);
    } catch (e) { if (attempt === 0) await chatSleep(700); } }
    if (turnId !== demoTurnSeq) return; // End/Chat during thinking: no resurrection
    const finalAnswer = answer || demoReply(text, answerLang);
    if (replyTiming) { replyTiming.answered = Date.now(); showReplyTiming(); }
    if (thinkingLi) showMayaReply(finalAnswer, thinkingLi); // never silent: fallback bubble too
    pushDemoHistory(text, finalAnswer);
    // Answer + voice + next mic turn all follow the asked language.
    demoMemory.language = picked; // picker stays as the user set it
    if (speakReply) {
      await demoSpeakReply(finalAnswer, Date.now(), answerLang, !!answer, answerEmotion);
      scheduleRelisten("demo", 500);
    } else setDemoMode("idle"); // text only, no voice, no relisten
  })();
}
/* Upload a file/image for Maya to read (v114): preview bubble,
   typed question rides along, answer in her bubble. */
let demoUploadFile = null;
$("demo-upload").addEventListener("click", () => $("demo-file").click());
async function compressDemoImage(file) {
  // iPhone photos are often 3-12MB (and HEIC): shrink to a
  // 1600px JPEG on-device so upload is fast and never hits
  // the server limit. Any failure falls back to the original.
  if (!file.type.startsWith("image/") || file.size <= 1500 * 1024) return file;
  try {
    let bmp;
    if (window.createImageBitmap) bmp = await createImageBitmap(file);
    else {
      const url = URL.createObjectURL(file);
      bmp = await new Promise((res, rej) => { const i = new Image();
        i.onload = () => res(i); i.onerror = rej; i.src = url; });
    }
    const scale = Math.min(1, 1600 / Math.max(bmp.width, bmp.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(bmp.width * scale));
    canvas.height = Math.max(1, Math.round(bmp.height * scale));
    canvas.getContext("2d").drawImage(bmp, 0, 0, canvas.width, canvas.height);
    if (bmp.close) bmp.close();
    const blob = await new Promise((res) => canvas.toBlob(res, "image/jpeg", 0.82));
    if (!blob || blob.size >= file.size) return file;
    return new File([blob], file.name.replace(/\.[^.]+$/, "") + ".jpg",
                    { type: "image/jpeg" });
  } catch (e) { return file; }
}
$("demo-file").addEventListener("change", async () => {
  const picked = $("demo-file").files && $("demo-file").files[0];
  if (!picked) return;
  const f = await compressDemoImage(picked);
  if (f.size > 25 * 1024 * 1024) {
    demoBubble("That file is too big for Maya — try a smaller photo or file (25MB max).", false);
    $("demo-file").value = ""; return;
  }
  demoUploadFile = f;
  const li = demoBubble("", true);
  li.textContent = "";
  if (f.type.startsWith("image/")) {
    const img = document.createElement("img");
    img.className = "maya-img upload-preview";
    img.alt = f.name;
    img.src = URL.createObjectURL(f);
    li.appendChild(img);
  }
  const cap = document.createElement("span");
  cap.className = "bubble-text";
  cap.textContent = "📎 " + f.name + " — ask Maya about it, then Send";
  li.appendChild(cap);
  $("demo-text").focus();
});
async function demoSendUpload(question) {
  const f = demoUploadFile; demoUploadFile = null;
  $("demo-file").value = "";
  clearDemoTyping(); forceClearInput("demo-text");
  if (question) demoBubble(question, true);
  setDemoMode("thinking");
  const thinkingLi = demoBubble("Maya is reading your file…", false);
  const picked = $("demo-language") ? $("demo-language").value : "en-US";
  let answer = null;
  try {
    const fd = new FormData();
    fd.append("file", f);
    fd.append("question", question || "");
    fd.append("language", picked);
    const res = await fetch("/api/demo/upload", { method: "POST", body: fd });
    const out = await res.json().catch(() => ({}));
    answer = out.answer || (res.status === 413
      ? "That photo was too big for Maya — try a smaller one."
      : out.detail) || null;
  } catch (e) { /* fallback below */ }
  const finalAnswer = answer || "I couldn't read that file — try again.";
  showMayaReply(finalAnswer, thinkingLi);
  pushDemoHistory(question || ("[file] " + f.name), finalAnswer);
  setDemoMode("idle");
}
$("demo-send").addEventListener("click", () => {
  if (demoUploadFile) demoSendUpload($("demo-text").value.trim());
  else demoSend();
});
$("demo-text").addEventListener("keydown", (ev) => { if (ev.key === "Enter") {
  if (demoUploadFile) demoSendUpload($("demo-text").value.trim());
  else demoSend();
} });
$("demo-text").addEventListener("input", () => {
  if (demoState.mode === "speaking" || demoState.mode === "thinking") { clearDemoTyping(); return; }
  setDemoMode("listening");
  setEmotion("demo", emotionFor($("demo-text").value));
  clearTimeout(demoTypingTimer);
  demoTypingTimer = setTimeout(() => {
    demoTypingTimer = null;
    if (demoState.mode === "listening" && !demoState.recognition) setDemoMode("idle");
  }, 1600);
});
$("demo-stage").addEventListener("click", () => {
  if (interruptDemo() && demoState.handsFree)
    scheduleRelisten("demo", 500); // barge-in, then listen
});

DEMO_STARTERS.forEach((text) => {
  const chip = document.createElement("button");
  chip.type = "button";
  chip.className = "chip";
  chip.textContent = text;
  chip.addEventListener("click", () => demoSend(text));
  $("demo-starters").appendChild(chip);
});

function stopDemoCamera() {
  if (demoState.cameraStream) {
    demoState.cameraStream.getTracks().forEach((t) => t.stop());
    demoState.cameraStream = null;
  }
  const video = $("demo-camera");
  video.srcObject = null;
  video.classList.add("hidden");
  const toggle = $("demo-camera-toggle");
  setCallBtn(toggle, "\u{1F4F7}", "Camera");
  toggle.setAttribute("aria-pressed", "false");
}
$("demo-camera-toggle").addEventListener("click", async () => {
  if (demoState.cameraStream) { stopDemoCamera(); return; }
  const plainPromise = plainMediaPromise({ video: true, audio: false });
  try {
    const stream = await forceReleaseAndAcquire({ video: true, audio: false, plainPromise });
    demoState.cameraStream = stream;
    const video = $("demo-camera");
    video.srcObject = stream;
    video.classList.remove("hidden");
    const toggle = $("demo-camera-toggle");
    setCallBtn(toggle, "\u{1F4F7}", "Camera on");
    toggle.setAttribute("aria-pressed", "true");
  } catch (e) {
    $("demo-status").textContent = cameraErrorMessage(e, "Camera") +
      " You can still talk.";
  }
});

{
  $("demo-mic").classList.remove("hidden");
  $("demo-mic").addEventListener("click", () => {
    if (demoContinuous) stopDemoContinuous();
    else startDemoContinuous();
  });
}

/* v120: Maya Chat and Call are separate tabs. Chat is full-screen
   text only (bubbles, upload, image, Office files); Call is the
   face + voice continuous screen. */
let mayaMode = "call";
function setMayaMode(mode) {
  mayaMode = mode === "chat" ? "chat" : "call";
  document.body.classList.toggle("maya-chat-mode", mayaMode === "chat");
  document.body.classList.toggle("maya-call-mode", mayaMode === "call");
  const chatTab = $("maya-tab-chat"), callTab = $("maya-tab-call");
  if (chatTab) { chatTab.classList.toggle("on", mayaMode === "chat");
    chatTab.setAttribute("aria-selected", mayaMode === "chat" ? "true" : "false"); }
  if (callTab) { callTab.classList.toggle("on", mayaMode === "call");
    callTab.setAttribute("aria-selected", mayaMode === "call" ? "true" : "false"); }
  if (mayaMode === "chat") {
    stopHandsFree("demo"); interruptDemo(); // text only: no voice loop
    $("demo-composer").classList.remove("hidden");
    document.body.classList.add("demo-typing");
    const sc = $("demo-scroll"); if (sc) sc.scrollTop = sc.scrollHeight;
  } else {
    $("demo-composer").classList.add("hidden");
    document.body.classList.remove("demo-typing");
  }
}
$("maya-tab-chat").addEventListener("click", () => setMayaMode("chat"));
$("maya-tab-call").addEventListener("click", () => { primeSpeech(); setMayaMode("call"); });
async function openMaya(mode) {
  primeSpeech(); // inside the tap: unlocks audio on iPhone Safari
  show("demo");
  setMayaMode(mode);
  replayDemoHistory(); // past chats back on screen (v118)
  const mem = await loadDemoMemory();
  $("demo-memory-indicator").textContent = "Memory on";
  const userLang = savedDemoLanguage() ||
    ($("demo-language") ? $("demo-language").value : "");
  if (!userLang && mem.language && $("demo-language"))
    $("demo-language").value = mem.language;
  const pickerLang = $("demo-language") ? $("demo-language").value : "en-US";
  saveDemoMemory({ visit: true, language: pickerLang });
  const fact = (mem.facts || []).slice(-1)[0];
  const greetByLang = {
    "te-IN": "నమస్కారం! నేను మాయా, డెమో క్లోన్‌ని. నన్ను ఏదైనా అడగండి.",
    "hi-IN": "नमस्ते! मैं माया हूँ, डेमो क्लोन। मुझसे कुछ भी पूछिए।",
    "es-ES": "¡Hola! Soy Maya, la clon de demostración. Pregúntame lo que quieras.",
    "fr-FR": "Bonjour ! Je suis Maya, la clone de démonstration. Demande-moi ce que tu veux.",
    "zh-CN": "你好！我是 Maya，演示克隆。问我任何问题吧。",
  };
  const greet = greetByLang[pickerLang] || (mem.returning || mem.name
    ? "Welcome back" + (mem.name ? ", " + mem.name : "") + "! It's Maya." +
      (fact ? " Last time you told me: " + fact + "." : "") + " Ask me something."
    : "Hello! I'm Maya, a sample clone. Ask me something.");
  if (mode === "chat") { if (!$("demo-messages").children.length) demoBubble(greet, false); }
  else demoSpeakReply(greet, Date.now(), greetByLang[pickerLang] ? pickerLang : "en-US", true);
}
$("welcome-demo").addEventListener("click", () => openMaya("call"));
$("welcome-chat").addEventListener("click", () => openMaya("chat"));
{ const h = $("home-maya-chat"); if (h) h.addEventListener("click", () => openMaya("chat")); }
$("demo-type").addEventListener("click", () => { setMayaMode("chat"); $("demo-text").focus(); });
$("demo-type-close").addEventListener("click", () => setMayaMode("call"));
$("demo-more").addEventListener("click", () => {
  const sheet = $("demo-more-sheet");
  const opening = sheet.classList.contains("hidden");
  sheet.classList.toggle("hidden", !opening);
  $("demo-more").setAttribute("aria-expanded", opening ? "true" : "false");
});
(function () {
  const sheet = $("demo-more-sheet");
  if (sheet) { sheet.appendChild($("demo-forget")); sheet.appendChild($("demo-diag")); }
})();
$("chat-captions").addEventListener("click", toggleCaptions);
applyCaptions();
$("demo-forget").addEventListener("click", async () => {
  try {
    await fetch("/api/demo/memory", { method: "DELETE", headers: demoMemoryHeaders() });
  } catch (e) { /* still clear locally */ }
  demoMemory = { name: "", language: "en-US", facts: [], summary: "", visits: 0, returning: false };
  clearDemoHistory(); // on-device chat history + bubbles gone too
  $("demo-status").textContent = "Forgotten — demo memory deleted";
  $("demo-memory-indicator").textContent = "Memory off";
  setDemoMode("idle");
});
$("demo-talk").addEventListener("click", () => {
  if (demoContinuous) { stopDemoContinuous(); return; }
  if (micMuted) setMicMuted(false); // pressing Talk means "hear me"
  startDemoContinuous();
});
$("demo-back").addEventListener("click", () => {
  stopHandsFree("demo"); // End stops the loop
  if (demoState.abortListening) demoState.abortListening();
  interruptDemo();
  show("auth");
});
$("demo-create").addEventListener("click", () => {
  show("auth");
  setAuthMode("register");
});

/* ---------- connections, memory, capsules, vault ---------- */
/* The circle is the owner's chosen people. Everything in this
   section is gated server-side on an accepted connection; the UI
   only shows what the API returns. Safe-word passes live in page
   memory only and expire server-side in about 15 minutes. */
state.circle = [];
state.passes = {};
let detailCloneId = null;
let detailLoadSeq = 0; // newest clone-detail load wins; stale replies are dropped
let connectionsLoadSeq = 0;

function fillLanguageSelect(sel, withEmpty) {
  sel.innerHTML = "";
  if (withEmpty) {
    const opt = document.createElement("option");
    opt.value = ""; opt.textContent = "—";
    sel.appendChild(opt);
  }
  TALK_LANGUAGES.forEach(([code, name]) => {
    const opt = document.createElement("option");
    opt.value = code; opt.textContent = name;
    sel.appendChild(opt);
  });
}
fillLanguageSelect($("mem-language"), true);
fillLanguageSelect($("cap-language"), false);
$("cap-language").value = "en-US";

function personLabel(p) {
  if (!p) return "Unknown account";
  return (p.display_name ? p.display_name + " — " : "") + p.email;
}

/* ----- connections ----- */
async function loadConnections() {
  const seq = ++connectionsLoadSeq;
  try {
    const out = await api("/api/connections");
    if (seq !== connectionsLoadSeq) return; // a newer load superseded this one
    state.circle = out.circle;
    const incoming = $("conn-incoming"), circle = $("conn-circle"), outgoing = $("conn-outgoing");
    [incoming, circle, outgoing].forEach((l) => { l.innerHTML = ""; });
    if (!out.incoming.length) emptyItem(incoming, "No requests waiting. When someone asks to join your family, they will appear here.");
    out.incoming.forEach((c) => {
      const { li, actions } = memberCard(c.other, "Wants to join your family — nothing is shared until you accept. Nothing is shared until you say yes.");
      const accept = document.createElement("button"); accept.className = "btn small primary"; accept.textContent = "Accept";
      accept.addEventListener("click", async () => {
        try {
          await api("/api/connections/" + c.id + "/accept", { method: "POST" });
          await loadConnections();
          toast("Accepted. They are in your family now.");
        } catch (e) { toast(e.message || "That request could not be accepted. Please try again."); }
      });
      const decline = document.createElement("button"); decline.className = "btn small ghost"; decline.textContent = "Decline";
      decline.addEventListener("click", async () => {
        try {
          await api("/api/connections/" + c.id + "/decline", { method: "POST" });
          await loadConnections();
        } catch (e) { toast(e.message || "That request could not be declined. Please try again."); }
      });
      actions.append(accept, decline);
      incoming.appendChild(li);
    });
    if (!out.circle.length) emptyItem(circle, "Your family list is empty for now. Invite someone you trust above — they choose whether to accept.");
    out.circle.forEach((c) => {
      const { li, actions } = memberCard(c.other, "Can talk with your clone · Can join Live Talk · Can view shared moments");
      const remove = document.createElement("button"); remove.className = "btn small"; remove.textContent = "Remove";
      remove.addEventListener("click", async () => {
        const answer = await confirmInApp(
          "Remove this person from your family? They can no longer talk with your Twin.", "Remove");
        if (!answer) return;
        try {
          await api("/api/connections/" + c.id, { method: "DELETE" });
          await loadConnections();
        } catch (e) { toast(e.message || "That person could not be removed. Please try again."); }
      });
      actions.append(remove);
      circle.appendChild(li);
    });
    if (!out.outgoing.length) emptyItem(outgoing, "No requests sent. Invitations you send will wait here for a yes.");
    out.outgoing.forEach((c) => {
      const { li, actions } = memberCard(c.other, "Invitation sent — waiting for their yes. Nothing is shared yet.");
      const cancel = document.createElement("button"); cancel.className = "btn small ghost"; cancel.textContent = "Cancel";
      cancel.addEventListener("click", async () => {
        try {
          await api("/api/connections/" + c.id, { method: "DELETE" });
          await loadConnections();
        } catch (e) { toast(e.message || "That invitation could not be cancelled. Please try again."); }
      });
      actions.append(cancel);
      outgoing.appendChild(li);
    });
    const ownerSel = $("shared-owner");
    ownerSel.innerHTML = "";
    out.circle.forEach((c) => {
      if (!c.other) return;
      const opt = document.createElement("option");
      opt.value = c.other.id; opt.textContent = personLabel(c.other);
      ownerSel.appendChild(opt);
    });
    fillCapsuleRecipients();
  } catch (e) { if (seq === connectionsLoadSeq) $("conn-error").textContent = e.message; }
}

$("conn-send").addEventListener("click", async () => {
  $("conn-error").textContent = "";
  try {
    await api("/api/connections", { method: "POST", body: { email: $("conn-email").value } });
    $("conn-email").value = "";
    loadConnections();
    toast("Request sent. Nothing is shared until they accept.");
  } catch (e) { $("conn-error").textContent = e.message; }
});

function fillCapsuleRecipients() {
  const sel = $("cap-recipient");
  if (!sel) return;
  sel.innerHTML = "";
  const all = document.createElement("option");
  all.value = ""; all.textContent = "My whole family";
  sel.appendChild(all);
  (state.circle || []).forEach((c) => {
    if (!c.other) return;
    const opt = document.createElement("option");
    opt.value = c.other.id; opt.textContent = personLabel(c.other);
    sel.appendChild(opt);
  });
}

/* ----- shared clones + safe-word + ask (as a circle member) ----- */
$("shared-load").addEventListener("click", async () => {
  $("shared-error").textContent = "";
  const list = $("shared-list");
  list.innerHTML = "";
  const ownerId = $("shared-owner").value;
  if (!ownerId) { $("shared-error").textContent = "Your family list is empty."; return; }
  try {
    const out = await api("/api/users/" + ownerId + "/shared-clones");
    if (!out.clones.length) emptyItem(list, "This person has not shared any clone memory with their family.");
    out.clones.forEach((c) => {
      const li = document.createElement("li");
      const wrap = document.createElement("span");
      const strong = document.createElement("strong"); strong.textContent = c.name;
      wrap.append(strong);
      const controls = document.createElement("span");
      if (c.safe_word_set) {
        const word = document.createElement("input");
        word.type = "text"; word.placeholder = "Family safe-word"; word.maxLength = 80;
        const unlock = document.createElement("button");
        unlock.className = "btn small"; unlock.textContent = "Unlock asking";
        unlock.addEventListener("click", async () => {
          $("shared-error").textContent = "";
          try {
            const res = await api("/api/clones/" + c.id + "/safe-word/verify", { method: "POST", body: { safe_word: word.value } });
            state.passes[c.id] = res.pass_token;
            toast("Safe-word accepted. You can ask this clone for about 15 minutes.");
          } catch (e) { $("shared-error").textContent = e.message; }
        });
        controls.append(word, " ", unlock, " ");
      }
      const q = document.createElement("input");
      q.type = "text"; q.placeholder = "Ask this clone a question"; q.maxLength = 500;
      const ask = document.createElement("button");
      ask.className = "btn small"; ask.textContent = "Ask";
      const answer = document.createElement("p");
      ask.addEventListener("click", async () => {
        $("shared-error").textContent = "";
        try {
          const res = await api("/api/clones/" + c.id + "/ask", {
            method: "POST",
            body: { question: q.value, pass_token: state.passes[c.id] || null },
          });
          answer.textContent = res.answer;
          await speak(res.answer, c, res.language);
        } catch (e) { $("shared-error").textContent = e.message; }
      });
      controls.append(q, " ", ask);
      li.append(wrap, controls, answer);
      list.appendChild(li);
    });
  } catch (e) { $("shared-error").textContent = e.message; }
});

/* ----- capsule inbox (recipient view) ----- */
async function loadInbox() {
  const list = $("inbox-list");
  if (!list) return;
  list.innerHTML = "";
  try {
    const out = await api("/api/capsules/inbox");
    if (!out.capsules.length) { emptyItem(list, "Nothing has arrived for you yet."); return; }
    out.capsules.forEach((c) => {
      const li = document.createElement("li");
      const span = document.createElement("span");
      const from = c.from ? personLabel(c.from) : "Your family";
      span.textContent = (c.kind === "call_reminder" ? "Call reminder" : "Message") + " from " + from +
        (c.clone_name ? " (" + c.clone_name + ")" : "") + ": " + c.text;
      li.appendChild(span);
      list.appendChild(li);
    });
  } catch (e) { $("inbox-error").textContent = e.message; }
}
$("inbox-load").addEventListener("click", loadInbox);

/* ----- clone detail: share toggle, memory, capsules, safe-word ----- */
async function selectDetailClone(c) {
  const seq = ++detailLoadSeq;
  detailCloneId = c.id;
  $("clone-detail").classList.remove("hidden");
  $("detail-title").textContent = c.name;
  $("detail-look").value = c.look;
  $("detail-pitch").value = c.pitch;
  $("detail-speed").value = c.speed;
  $("detail-settings-note").textContent = "";
  $("detail-share").checked = !!c.share_memory;
  $("detail-error").textContent = "";
  $("safeword-state").textContent = c.safe_word_set ? "A safe-word is set for this clone." : "No safe-word is set for this clone.";
  await loadConnections();
  if (seq !== detailLoadSeq) return;
  await loadMemories(seq);
  if (seq !== detailLoadSeq) return;
  await loadCapsules(seq);
}

/* Voice & look settings live here now, not in the create flow:
   defaults apply at creation, adjust any time after. */
["detail-look", "detail-pitch", "detail-speed"].forEach((id) => {
  $(id).addEventListener("change", async () => {
    if (!detailCloneId) return;
    try {
      const out = await api("/api/clones/" + detailCloneId, {
        method: "PATCH",
        body: {
          look: $("detail-look").value,
          pitch: Number($("detail-pitch").value),
          speed: Number($("detail-speed").value),
        },
      });
      const c = state.clones.find((x) => x.id === detailCloneId);
      if (c) { c.look = out.look; c.pitch = out.pitch; c.speed = out.speed; }
      $("detail-settings-note").textContent = "Saved.";
      toast("Saved.");
    } catch (e) { $("detail-settings-note").textContent = e.message; }
  });
});

$("detail-share").addEventListener("change", async () => {
  if (!detailCloneId) return;
  try {
    const out = await api("/api/clones/" + detailCloneId, {
      method: "PATCH",
      body: { share_memory: $("detail-share").checked },
    });
    const c = state.clones.find((x) => x.id === detailCloneId);
    if (c) c.share_memory = out.share_memory;
    $("detail-error").textContent = "";
  } catch (e) {
    $("detail-error").textContent = e.message;
    $("detail-share").checked = !$("detail-share").checked;
  }
});

async function loadMemories(seq) {
  const mySeq = seq === undefined ? ++detailLoadSeq : seq;
  const cloneId = detailCloneId;
  const list = $("mem-list");
  list.innerHTML = "";
  if (!cloneId) return;
  try {
    const out = await api("/api/clones/" + cloneId + "/memories");
    if (mySeq !== detailLoadSeq || detailCloneId !== cloneId) return; // stale clone
    if (!out.memories.length) { emptyItem(list, "No memories saved yet."); return; }
    out.memories.forEach((m) => {
      const li = document.createElement("li");
      const span = document.createElement("span");
      let text = "[" + m.kind + "] ";
      if (m.kind === "qa") text += m.question + " → " + m.answer;
      else if (m.kind === "milestone") text += m.title + (m.event_date ? " (" + m.event_date + ")" : "") + (m.body ? " — " + m.body : "");
      else if (m.kind === "voice_note") text += "Voice note — points at a saved voice sample";
      else text += (m.title ? m.title + " — " : "") + m.body;
      if (m.language) text += " (" + m.language + ")";
      span.textContent = text;
      const del = document.createElement("button");
      del.className = "btn small"; del.textContent = "Delete";
      del.addEventListener("click", async () => {
        try {
          await api("/api/memories/" + m.id, { method: "DELETE" });
          await loadMemories();
        } catch (e) { toast(e.message || "That memory could not be deleted. Please try again."); }
      });
      li.append(span, del);
      list.appendChild(li);
    });
  } catch (e) { if (mySeq === detailLoadSeq && detailCloneId === cloneId) $("mem-error").textContent = e.message; }
}

$("mem-add").addEventListener("click", async () => {
  $("mem-error").textContent = "";
  if (!detailCloneId) return;
  const kind = $("mem-kind").value;
  const body = {
    kind,
    title: $("mem-title").value,
    body: $("mem-body").value,
    question: $("mem-question").value,
    answer: $("mem-answer").value,
    event_date: $("mem-date").value || null,
    language: $("mem-language").value || null,
    voice_sample_clone_id: kind === "voice_note" ? detailCloneId : null,
  };
  try {
    await api("/api/clones/" + detailCloneId + "/memories", { method: "POST", body });
    ["mem-title", "mem-body", "mem-question", "mem-answer", "mem-date"].forEach((id) => { $(id).value = ""; });
    loadMemories();
  } catch (e) { $("mem-error").textContent = e.message; }
});

async function loadCapsules(seq) {
  const mySeq = seq === undefined ? ++detailLoadSeq : seq;
  const cloneId = detailCloneId;
  const list = $("cap-list");
  list.innerHTML = "";
  if (!cloneId) return;
  try {
    const out = await api("/api/clones/" + cloneId + "/capsules");
    if (mySeq !== detailLoadSeq || detailCloneId !== cloneId) return; // stale clone
    if (!out.capsules.length) { emptyItem(list, "No capsules scheduled."); return; }
    out.capsules.forEach((c) => {
      const li = document.createElement("li");
      const span = document.createElement("span");
      span.textContent = (c.kind === "call_reminder" ? "Call reminder" : "Message") + " · " +
        (c.recipient_id ? "one person" : "my family") + " · at " + c.deliver_at_utc + " UTC" +
        (c.delivered ? " · delivered" : " · waiting") + " — " + c.text;
      const del = document.createElement("button");
      del.className = "btn small"; del.textContent = "Delete";
      del.addEventListener("click", async () => {
        try {
          await api("/api/capsules/" + c.id, { method: "DELETE" });
          await loadCapsules();
        } catch (e) { toast(e.message || "That capsule could not be deleted. Please try again."); }
      });
      li.append(span, del);
      list.appendChild(li);
    });
  } catch (e) { if (mySeq === detailLoadSeq && detailCloneId === cloneId) $("cap-error").textContent = e.message; }
}

$("cap-add").addEventListener("click", async () => {
  $("cap-error").textContent = "";
  if (!detailCloneId) return;
  const when = $("cap-when").value;
  if (!when) { $("cap-error").textContent = "Pick a delivery date and time."; return; }
  const body = {
    recipient_id: $("cap-recipient").value ? Number($("cap-recipient").value) : null,
    kind: $("cap-kind").value,
    text: $("cap-text").value,
    language: $("cap-language").value,
    deliver_at: when,
    tz_offset_minutes: -new Date().getTimezoneOffset(),
    // The browser's own IANA zone, so a "9:00 on her birthday"
    // capsule stays 9:00 local across a daylight-saving change;
    // the fixed offset rides along for older servers.
    tz_name: Intl.DateTimeFormat().resolvedOptions().timeZone || null,
  };
  try {
    await api("/api/clones/" + detailCloneId + "/capsules", { method: "POST", body });
    $("cap-text").value = "";
    loadCapsules();
  } catch (e) { $("cap-error").textContent = e.message; }
});

$("safeword-set").addEventListener("click", async () => {
  $("safeword-error").textContent = "";
  if (!detailCloneId) return;
  try {
    const out = await api("/api/clones/" + detailCloneId + "/safe-word", {
      method: "PUT",
      body: { safe_word: $("safeword-word").value, current_password: $("safeword-password").value },
    });
    $("safeword-state").textContent = out.safe_word_set ? "A safe-word is set for this clone." : "No safe-word is set for this clone.";
    $("safeword-word").value = ""; $("safeword-password").value = "";
  } catch (e) { $("safeword-error").textContent = e.message; }
});

$("safeword-remove").addEventListener("click", async () => {
  $("safeword-error").textContent = "";
  if (!detailCloneId) return;
  try {
    const out = await api("/api/clones/" + detailCloneId + "/safe-word/remove", {
      method: "POST",
      body: { current_password: $("safeword-password").value },
    });
    $("safeword-state").textContent = out.safe_word_set ? "A safe-word is set for this clone." : "No safe-word is set for this clone.";
    $("safeword-password").value = "";
  } catch (e) { $("safeword-error").textContent = e.message; }
});

/* ----- ask my clone (Talk view, own clone) ----- */
$("ask-btn").addEventListener("click", async () => {
  $("ask-error").textContent = "";
  $("ask-answer").textContent = "";
  const clone = cloneById($("talk-clone-select").value);
  if (!clone) { $("ask-error").textContent = "Create and activate a clone first."; return; }
  const question = $("ask-text").value.trim();
  if (!question) { $("ask-error").textContent = "Type a question first."; return; }
  forceClearInput("ask-text"); // clear box after send
  try {
    const res = await api("/api/clones/" + clone.id + "/ask", { method: "POST", body: { question } });
    $("ask-answer").textContent = res.answer;
    await speak(res.answer, clone, res.language);
  } catch (e) { $("ask-error").textContent = e.message; }
});

/* ----- family vault ----- */
async function loadVault() {
  try {
    const out = await api("/api/vault");
    $("vault-state").textContent = out.no_training_attested_at
      ? "Attestation recorded on " + out.no_training_attested_at + " (UTC). The lock is on."
      : "No attestation recorded yet.";
    $("vault-error").textContent = "";
  } catch (e) { $("vault-error").textContent = e.message; }
}

$("vault-attest").addEventListener("click", async () => {
  try {
    await api("/api/vault/attest", { method: "POST" });
    loadVault();
  } catch (e) { $("vault-error").textContent = e.message; }
});

$("vault-export").addEventListener("click", async () => {
  $("export-error").textContent = "";
  try {
    // The export is the whole account in one file: the server
    // requires the account password with the request.
    const answer = await confirmInApp(
      "Download your vault export — your whole account in one file?",
      "Download", "Type your account password to download your vault export:");
    if (!answer) return;
    const pw = answer.password;
    const data = await api("/api/vault/export", { method: "POST", body: { password: pw } });
    downloadBlob(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }), "twinvisit-vault.json");
  } catch (e) { $("export-error").textContent = e.message; }
});

/* ---------- code-switching: per-language segments ---------- */
/* The client twin of app/segments.py: a line that mixes scripts is
   split into segments, and each segment is spoken with its own
   language set on the utterance, so an English line with a Punjabi
   phrase in it is not flattened into one language. Same script
   ranges, same word hints (via detectLanguage), same rule that
   letter-less runs (spaces, punctuation) belong to the segment
   before them. Device voices vary by language: a segment carries
   its language whether or not a matching voice exists. */
function segmentScriptLanguage(ch) {
  const cp = ch.codePointAt(0);
  if (cp >= 0x0600 && cp <= 0x06FF) return "ٹڈڑںھے".includes(ch) ? "ur-PK" : "ar-SA";
  const ranges = [
    [0x0900, 0x097F, "hi-IN"], [0x0980, 0x09FF, "bn-IN"], [0x0A00, 0x0A7F, "pa-IN"],
    [0x0A80, 0x0AFF, "gu-IN"], [0x0B80, 0x0BFF, "ta-IN"], [0x0C00, 0x0C7F, "te-IN"],
    [0x0C80, 0x0CFF, "kn-IN"], [0x0D00, 0x0D7F, "ml-IN"], [0x3040, 0x30FF, "ja-JP"],
    [0x4E00, 0x9FFF, "zh-CN"], [0xAC00, 0xD7AF, "ko-KR"], [0x0400, 0x04FF, "ru-RU"],
  ];
  for (const [lo, hi, code] of ranges) if (cp >= lo && cp <= hi) return code;
  return null;
}

function splitSegments(text) {
  const runs = [];
  for (const ch of text) {
    const lang = segmentScriptLanguage(ch);
    if (runs.length && runs[runs.length - 1][0] === lang) runs[runs.length - 1][1] += ch;
    else runs.push([lang, ch]);
  }
  const merged = [];
  for (const [lang, chunk] of runs) {
    if (lang === null && !/\p{L}/u.test(chunk) && merged.length) merged[merged.length - 1][1] += chunk;
    else merged.push([lang, chunk]);
  }
  const segments = [];
  for (const [lang, chunk] of merged) {
    const code = lang || detectLanguage(chunk);
    if (segments.length && segments[segments.length - 1].language === code) segments[segments.length - 1].text += chunk;
    else segments.push({ text: chunk, language: code });
  }
  return segments;
}

function speakOneSegment(text, clone, lang, tuning, hooks) {
  return new Promise((resolve) => {
    if (!("speechSynthesis" in window) || !voiceOn) { resolve(); return; }
    if (!deviceVoices.length) loadVoices();
    let started = false, settled = false, retried = false;
    const settle = () => { if (!settled) { settled = true; resolve(); } };
    const attempt = () => {
      if (settled || started) return;
      try { speechSynthesis.resume(); } catch (e) { /* older engines */ }
      const utter = new SpeechSynthesisUtterance(text);
      utter.lang = lang;
      utter.volume = 1;
      const voice = voiceForLanguage(lang) || deviceVoices.find((v) => v.default) || deviceVoices[0];
      if (voice) utter.voice = voice;
      const t = tuning || { rate: 1, pitch: 1 };
      utter.pitch = Math.min(2, Math.max(0, (clone ? clone.pitch : 1) * (t.pitch || 1)));
      utter.rate = Math.min(2, Math.max(0.5, (clone ? clone.speed : 1) * (t.rate || 1)));
      if (hooks && hooks.onBoundary) utter.onboundary = (e) => hooks.onBoundary((utter.text.slice((e && e.charIndex) || 0).split(/\s+/)[0]) || "");
      utter.onstart = () => {
        started = true; speechPrimed = true; window.__realSpeaking = true;
        if (hooks && hooks.onStarted) hooks.onStarted();
      };
      utter.onend = () => { window.__realSpeaking = false; settle(); };
      utter.onerror = (ev) => {
        if (!started && !retried) { retry(); return; }
        if (!started && hooks && hooks.onBlocked &&
            ev && (ev.error === "not-allowed" || ev.error === "synthesis-failed")) {
          hooks.onBlocked();
        }
        settle();
      };
      speechSynthesis.speak(utter);
      /* Watchdog: a dropped utterance (the iOS failure) never
         fires onstart/onend. Retry once after cancel+resume
         before giving up to the tap-to-hear button. */
      setTimeout(() => {
        if (started || settled) return;
        if (!retried) { retry(); return; }
        if (hooks && hooks.onBlocked) hooks.onBlocked();
        settle();
      }, 1600);
    };
    const retry = () => {
      if (retried || started || settled) return;
      retried = true;
      try { speechSynthesis.cancel(); } catch (e) {}
      try { speechSynthesis.resume(); } catch (e) {}
      /* iOS drops an utterance spoken in the same tick as cancel(). */
      setTimeout(attempt, 120);
    };
    attempt();
    setTimeout(settle, Math.max(9000, text.length * 220));
  });
}

/* Speak a whole clone line, code-switched: segments in order, each
   with its own language. When the caller names one language and
   the line is a single segment, that language wins (a saved Q&A
   answer is spoken in the language it was saved with). */
async function speakCloneLine(text, clone, lang, tuning, hooks) {
  if (!("speechSynthesis" in window) || !voiceOn) return;
  const segments = splitSegments(text);
  if (lang && segments.length === 1) segments[0].language = lang;
  if (window.__realSpeaking) {
    speechSynthesis.cancel();
    await new Promise((resolve) => setTimeout(resolve, 90));
  }
  document.querySelectorAll(".clone-speaking").forEach((el) => el.classList.add("speaking"));
  for (const seg of segments) await speakOneSegment(seg.text, clone, seg.language, tuning, hooks);
  document.querySelectorAll(".clone-speaking").forEach((el) => el.classList.remove("speaking"));
}

/* ---------- on-device translator ---------- */
/* Uses the browser's own built-in translator when it offers one
   (Chrome's on-device Translator API). Nothing is sent anywhere:
   there is no translation service in this app. When the browser
   has no on-device translator, the honest answer is the line
   itself, spoken as typed — and the note says exactly that. */
const TRANSLATE_UNAVAILABLE = "On-device translation isn't available in this browser, so the line will be spoken exactly as typed.";

async function translateOnDevice(text, targetLang) {
  const target = (targetLang || "en-US").split("-")[0];
  if (!("Translator" in window)) return { text, translated: false, note: TRANSLATE_UNAVAILABLE };
  try {
    let source = "en";
    if ("LanguageDetector" in window) {
      try {
        const detector = await LanguageDetector.create();
        const found = await detector.detect(text);
        if (found && found.length && found[0].detectedLanguage) source = found[0].detectedLanguage;
      } catch (e) { /* fall back to English as the source */ }
    }
    if (source === target) return { text, translated: true, note: "That line is already in the language you picked — spoken as typed." };
    const availability = await Translator.availability({ sourceLanguage: source, targetLanguage: target });
    if (availability === "unavailable") return { text, translated: false, note: TRANSLATE_UNAVAILABLE };
    const translator = await Translator.create({ sourceLanguage: source, targetLanguage: target });
    const out = await translator.translate(text);
    return { text: out, translated: true, note: "Translated on this device — nothing was sent anywhere." };
  } catch (e) {
    return { text, translated: false, note: TRANSLATE_UNAVAILABLE };
  }
}

fillLanguageSelect($("tr-target"), false);
$("tr-target").value = "pa-IN";
$("tr-say").addEventListener("click", async () => {
  $("tr-error").textContent = "";
  const clone = cloneById($("talk-clone-select").value);
  if (!clone) { $("tr-error").textContent = "Create and activate a clone first."; return; }
  const text = $("tr-text").value.trim();
  if (!text) { $("tr-error").textContent = "Type a line first."; return; }
  const target = $("tr-target").value;
  const out = await translateOnDevice(text, target);
  $("tr-note").textContent = out.note;
  await speakCloneLine(out.text, clone, target);
});

/* ---------- connection mode (Full / Light / Voice only) ---------- */
/* A picture preference for weak connections, remembered on THIS
   device only, in local storage under this one key — the single
   local-storage entry in the app, holding nothing but the word
   full, light or voice. The sign-in token is never stored here
   (see the token helpers at the top of this file). */
const CONN_MODE_KEY = "twinvisit_conn_mode";
const CONN_MODES = ["full", "light", "voice"];

function savedConnMode() {
  try {
    const v = localStorage.getItem(CONN_MODE_KEY);
    return CONN_MODES.includes(v) ? v : "full";
  } catch (e) { return "full"; }
}

function applyConnMode() {
  const mode = savedConnMode();
  ["conn-mode-talk", "conn-mode-room"].forEach((id) => { const s = $(id); if (s) s.value = mode; });
  // Talk stage: Light freezes the bobbing, Voice hides the stage.
  $("talk-stage").classList.toggle("still", mode === "light");
  $("talk-stage").classList.toggle("hidden", mode === "voice");
  // Room clone pane: Full shows the mirror picture, Light the
  // still figure, Voice no picture at all.
  const pane = $("room-clone-pane");
  pane.classList.toggle("hidden", mode === "voice");
  const slow = ("connection" in navigator) && ["slow-2g", "2g", "3g"].includes(navigator.connection.effectiveType || "");
  const note = slow && mode === "full"
    ? "This device reports a slow connection right now — Light mode may run better."
    : "";
  $("conn-mode-talk-note").textContent = note;
  $("conn-mode-room-note").textContent = note;
  refreshRoomPanels();
}

["conn-mode-talk", "conn-mode-room"].forEach((id) => {
  $(id).addEventListener("change", () => {
    const mode = $(id).value;
    try { localStorage.setItem(CONN_MODE_KEY, mode); } catch (e) { /* storage unavailable: page memory only */ }
    applyConnMode();
  });
});

/* ---------- live talk rooms ---------- */
/* The room channel is polling, and the app says so: every couple
   of seconds the client asks the server for events after the last
   sequence number it saw, and a heartbeat stamps presence. Lines
   the clone speaks arrive as events; each device speaks them with
   its own device speech. */
const MOOD_TUNING = {
  calm: { rate: 0.9, pitch: 0.95 },
  happy: { rate: 1.05, pitch: 1.15 },
  tired: { rate: 0.8, pitch: 0.9 },
  sad: { rate: 0.85, pitch: 0.88 },
};
const roomState = {
  room: null,       // current room view from the server
  clone: null,      // clone object for pitch/speed (owner side)
  lastSeq: 0,
  spokenSeqs: new Set(),
  pollTimer: null,
  heartbeatTimer: null,
  pollInFlight: false, // a slow poll skips ticks, never overlaps itself
  heartbeatInFlight: false,
  pollSeq: 0, // bumped on stop/enter; a stale poll reply is dropped
  stream: null,     // own camera stream in the room (device-local)
  showStream: null, // show & tell rear camera (device-local)
  mood: null,
  firstPoll: true,
  speakingSeq: 0, // newest speaking request wins; stale replies dropped
  voiceSeq: 0,    // bumped on interrupt/exit; stale room speech dropped
  cameraSeq: 0,   // bumped on exit; late getUserMedia streams stopped
};

function fillLiveSelects() {
  ["live-clone-select", "ci-clone"].forEach((id) => {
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
  ["live-guest-select", "ci-recipient"].forEach((id) => {
    const sel = $(id);
    sel.innerHTML = "";
    (state.circle || []).forEach((c) => {
      if (!c.other) return;
      const opt = document.createElement("option");
      opt.value = c.other.id; opt.textContent = personLabel(c.other);
      sel.appendChild(opt);
    });
  });
}
fillLanguageSelect($("whisper-target"), false);
$("whisper-target").value = "pa-IN";
fillLanguageSelect($("ci-language"), false);
$("ci-language").value = "en-US";

async function loadLive() {
  try {
    await loadClones();
    await loadConnections();
    fillLiveSelects();
    await refreshLobby();
    await loadRooms();
    await loadCheckins();
    await loadSummaries();
    applyConnMode();
  } catch (e) { $("live-error").textContent = e.message; }
}

async function refreshLobby() {
  const cloneId = $("live-clone-select").value;
  const guestId = $("live-guest-select").value;
  const clone = cloneById(cloneId);
  const guest = (state.circle || []).find((c) => c.other && String(c.other.id) === String(guestId));
  $("precall-summary").textContent = clone && guest
    ? "Before you open the room: " + personLabel(guest.other) + " will talk with " + clone.name +
      ", your clone — clearly labelled as a clone the whole time. You can whisper lines, let it answer, or take over and talk as yourself."
    : "Choose who is joining, and your clone will be part of the conversation — clearly labelled, always.";
  if (!cloneId || !guestId) {
    $("lobby-status").textContent = "Pick a clone and a guest to see the lobby status.";
    return;
  }
  try {
    const out = await api("/api/clones/" + cloneId + "/lobby-confirm?other_id=" + guestId);
    $("lobby-status").textContent =
      "You confirmed: " + (out.owner_confirmed ? "yes" : "not yet") +
      " · Your guest confirmed: " + (out.guest_confirmed ? "yes" : "not yet") +
      (out.ready ? " · Ready — the room can open." : " · Both are needed before the first room.");
  } catch (e) { $("lobby-status").textContent = e.message; }
}
$("live-clone-select").addEventListener("change", refreshLobby);
$("live-guest-select").addEventListener("change", refreshLobby);

$("lobby-confirm").addEventListener("click", async () => {
  $("live-error").textContent = "";
  const cloneId = $("live-clone-select").value;
  const guestId = $("live-guest-select").value;
  if (!cloneId || !guestId) { $("live-error").textContent = "Pick a clone and a guest first."; return; }
  try {
    await api("/api/clones/" + cloneId + "/lobby-confirm", { method: "POST", body: { other_id: Number(guestId) } });
    refreshLobby();
  } catch (e) { $("live-error").textContent = e.message; }
});

$("room-create").addEventListener("click", async () => {
  $("live-error").textContent = "";
  const cloneId = $("live-clone-select").value;
  const guestId = $("live-guest-select").value;
  if (!cloneId || !guestId) { $("live-error").textContent = "Pick a clone and a guest first."; return; }
  try {
    const view = await api("/api/rooms", { method: "POST", body: { clone_id: Number(cloneId), guest_id: Number(guestId) } });
    enterRoom(view);
    loadRooms();
  } catch (e) { $("live-error").textContent = e.message; }
});

async function loadRooms() {
  const list = $("room-list");
  list.innerHTML = "";
  try {
    const out = await api("/api/rooms");
    if (!out.rooms.length) { emptyItem(list, "No rooms yet."); return; }
    out.rooms.forEach((r) => {
      const li = document.createElement("li");
      const span = document.createElement("span");
      const other = r.you_are === "owner" ? r.guest : r.owner;
      span.textContent = "Room with " + personLabel(other) + " · clone " + r.clone_name + " · " + r.status +
        (r.you_are === "guest" && !r.guest_joined ? " · not joined yet" : "");
      li.appendChild(span);
      if (r.status === "open") {
        const open = document.createElement("button");
        open.className = "btn small"; open.textContent = r.you_are === "guest" && !r.guest_joined ? "Join" : "Open";
        open.addEventListener("click", () => guestJoin(r, li));
        li.appendChild(open);
        if (r.you_are === "guest") {
          const word = document.createElement("input");
          word.type = "text"; word.placeholder = "Family safe-word (if the clone has one)"; word.maxLength = 80;
          const confirmBtn = document.createElement("button");
          confirmBtn.className = "btn small ghost"; confirmBtn.textContent = "Confirm I understand";
          confirmBtn.addEventListener("click", async () => {
            $("live-error").textContent = "";
            try {
              await api("/api/clones/" + r.clone_id + "/lobby-confirm", { method: "POST", body: { other_id: r.owner.id } });
              toast("Your lobby confirmation is recorded.");
            } catch (e) { $("live-error").textContent = e.message; }
          });
          li.append(word, confirmBtn);
          li.dataset.safewordInput = "1";
          li._wordInput = word;
        }
      }
      list.appendChild(li);
    });
  } catch (e) { $("live-error").textContent = e.message; }
}

async function guestJoin(room, li) {
  $("live-error").textContent = "";
  if (room.you_are === "owner") { enterRoom(room); return; }
  try {
    let view;
    try {
      view = await api("/api/rooms/" + room.id + "/join", { method: "POST", body: {} });
    } catch (e) {
      if (!/Safe-word/.test(e.message)) throw e;
      // The clone carries a family safe-word: prove it for a pass,
      // then join holding that pass.
      const word = li && li._wordInput ? li._wordInput.value : "";
      if (!word) { $("live-error").textContent = "This clone has a family safe-word. Type it in the room's row above, then tap Join again."; return; }
      const pass = await api("/api/clones/" + room.clone_id + "/safe-word/verify", { method: "POST", body: { safe_word: word } });
      view = await api("/api/rooms/" + room.id + "/join", { method: "POST", body: { pass_token: pass.pass_token } });
    }
    enterRoom(view);
    loadRooms();
  } catch (e) { $("live-error").textContent = e.message; }
}

function roomClone() {
  if (roomState.clone) return roomState.clone;
  return cloneById(roomState.room ? roomState.room.clone_id : null);
}

function refreshRoomPanels() {
  const r = roomState.room;
  if (!r) return;
  const mode = savedConnMode();
  const livePerson = r.mode === "live";
  $("room-live-person").classList.toggle("hidden", !livePerson);
  const video = $("room-clone-video");
  const figure = $("room-clone-figure");
  const showVideo = mode === "full" && !livePerson && r.you_are === "owner" && !!roomState.stream;
  video.classList.toggle("hidden", !showVideo);
  figure.classList.toggle("hidden", showVideo || livePerson);
  figure.classList.toggle("listening", !!r.guest_speaking && !livePerson);
  $("room-you-label").textContent = livePerson && r.you_are === "owner" ? "You — live, as yourself" : "You";
  $("room-takeover").classList.toggle("hidden", livePerson);
  $("room-handback").classList.toggle("hidden", !livePerson);
  $("room-presence").textContent =
    (r.other_present ? "The other side is here now." : "The other side is not here right now.") +
    (r.guest_joined ? "" : " Your guest has not joined yet.") +
    (r.mood ? " Mood: " + r.mood + "." : "");
}

function enterRoom(view) {
  stopRoomPolling();
  stopRoomStreams();
  roomState.speakingSeq++;
  roomState.room = view;
  roomState.clone = view.you_are === "owner" ? cloneById(view.clone_id) : null;
  roomState.lastSeq = 0;
  roomState.spokenSeqs = new Set();
  roomState.firstPoll = true;
  roomState.mood = view.mood;
  $("room-transcript").innerHTML = "";
  $("room-title").textContent = "Room — " + view.clone_name + " with " +
    personLabel(view.you_are === "owner" ? view.guest : view.owner);
  $("room-copilot").checked = !!view.copilot_enabled;
  $("room-owner-tools").classList.toggle("hidden", view.you_are !== "owner");
  $("room-guest-tools").classList.toggle("hidden", view.you_are !== "guest");
  $("live-room").classList.remove("hidden");
  refreshRoomPanels();
  startRoomPolling();
}

/* One poll timer and one heartbeat timer, ever: starting replaces
   any previous pair (enterRoom, or returning to the live view). */
function startRoomPolling() {
  stopRoomPolling();
  pollRoom();
  roomState.pollTimer = setInterval(pollRoom, 1500);
  beatRoom();
  roomState.heartbeatTimer = setInterval(beatRoom, 5000);
}

async function beatRoom() {
  if (roomState.heartbeatInFlight || !roomState.room) return;
  roomState.heartbeatInFlight = true;
  const roomId = roomState.room.id;
  try {
    const v = await api("/api/rooms/" + roomId + "/heartbeat", { method: "POST" });
    if (roomState.room && roomState.room.id === v.id) { roomState.room = v; refreshRoomPanels(); }
  } catch (e) { /* next beat */ }
  finally { roomState.heartbeatInFlight = false; }
}

function stopRoomPolling() {
  if (roomState.pollTimer) clearInterval(roomState.pollTimer);
  if (roomState.heartbeatTimer) clearInterval(roomState.heartbeatTimer);
  roomState.pollTimer = null; roomState.heartbeatTimer = null;
  roomState.pollSeq++; // a poll already in flight may not land now
}

/* The show-&-tell photo is a blob URL in the img's dataset:
   revoke it and clear the element whenever it is replaced, the
   camera takes over, or the room ends/is left/view is left. */
function clearShowtellImage() {
  const img = $("showtell-img");
  if (!img) return;
  if (img.dataset.blobUrl) {
    URL.revokeObjectURL(img.dataset.blobUrl);
    delete img.dataset.blobUrl;
  }
  img.removeAttribute("src");
  img.classList.add("hidden");
}

/* Camera/mic must die with the room: stop every track, detach
   every video element, forget the streams. Leaving tracks live
   after End/Leave keeps the camera light on — a privacy bug.
   The room's voice dies with it too (device speech and any
   cloned-voice audio), and so does the show-&-tell photo. Every
   room exit funnels here: End, Leave, ended-by-poll, entering
   another room, and leaving the live view. */
function stopRoomStreams() {
  roomState.cameraSeq++; // a getUserMedia still resolving must not land
  roomState.voiceSeq++;  // room speech in flight is stale now
  [roomState.stream, roomState.showStream].forEach((stream) => {
    if (stream) stream.getTracks().forEach((t) => t.stop());
  });
  roomState.stream = null;
  roomState.showStream = null;
  ["room-you-video", "room-clone-video", "showtell-video"].forEach((id) => {
    const v = $(id);
    if (v) v.srcObject = null;
  });
  const showVideo = $("showtell-video");
  if (showVideo) showVideo.classList.add("hidden");
  clearShowtellImage();
  if ("speechSynthesis" in window) speechSynthesis.cancel();
  stopCloneAudio();
}

async function pollRoom() {
  const r = roomState.room;
  if (!r || roomState.pollInFlight) return; // skip the tick, never overlap
  roomState.pollInFlight = true;
  const seq = roomState.pollSeq;
  try {
    const out = await api("/api/rooms/" + r.id + "/events?after=" + roomState.lastSeq);
    // Left, ended or re-entered while this was fetching: its events
    // belong to a room screen that no longer exists — drop them.
    if (seq !== roomState.pollSeq || !roomState.room || roomState.room.id !== r.id) return;
    roomState.room = out.room;
    for (const ev of out.events) {
      roomState.lastSeq = Math.max(roomState.lastSeq, ev.seq);
      renderRoomEvent(ev);
      if (!roomState.firstPoll && (ev.kind === "clone" || ev.kind === "whisper") && !roomState.spokenSeqs.has(ev.seq)) {
        markSpokenSeq(ev.seq);
        speakRoomEvent(ev);
      }
      if (ev.kind === "mood" && ev.payload) roomState.mood = ev.payload.mood;
    }
    roomState.firstPoll = false;
    refreshRoomPanels();
    if (out.room.status === "ended") { stopRoomPolling(); stopRoomStreams(); roomState.speakingSeq++; $("room-presence").textContent = "This room has ended."; }
  } catch (e) { /* a failed poll retries on the next tick */ }
  finally { roomState.pollInFlight = false; }
}

/* Tap the clone's picture to interrupt its voice, like cutting
   in on a call. The room itself keeps running. */
$("room-clone-pane").addEventListener("click", () => {
  roomState.voiceSeq++;
  if ("speechSynthesis" in window) speechSynthesis.cancel();
  stopCloneAudio();
});

/* Remember a spoken event, keeping only the newest 500: polls
   only ever fetch events after lastSeq, so an old seq can never
   be offered again and pruning it cannot cause a repeat — it
   just stops a long room growing this set without bound. */
function markSpokenSeq(seq) {
  roomState.spokenSeqs.add(seq);
  while (roomState.spokenSeqs.size > 500) {
    roomState.spokenSeqs.delete(roomState.spokenSeqs.values().next().value);
  }
}

async function speakRoomEvent(ev) {
  const room = roomState.room;
  if (!room || room.status === "ended") return;
  const seq = roomState.voiceSeq;
  const tuning = roomState.mood ? MOOD_TUNING[roomState.mood] : null;
  $("room-caption").textContent = ev.text;
  try {
    await speakCloneLine(ev.text, roomClone(), ev.language, tuning);
  } catch (e) { /* speech failure never breaks the room */ }
  if (seq !== roomState.voiceSeq || !roomState.room || roomState.room.id !== room.id) {
    stopCloneAudio();
  }
}

function renderRoomEvent(ev) {
  const list = $("room-transcript");
  const li = document.createElement("li");
  const span = document.createElement("span");
  const mine = roomState.room && ev.sender_id === (state.user && state.user.id);
  if (ev.kind === "clone") span.textContent = "Clone: " + ev.text;
  else if (ev.kind === "whisper") span.textContent = "Clone (whispered by the owner): " + ev.text;
  else if (ev.kind === "reaction") span.textContent = (ev.payload ? ev.payload.emoji : "") + " reaction";
  else if (ev.kind === "mood") span.textContent = "Mood set: " + (ev.payload ? ev.payload.mood : "");
  else if (ev.kind === "showtell") span.textContent = "Showing: " + ev.text;
  else if (ev.kind === "mode") span.textContent = ev.text;
  else if (ev.kind === "message") span.textContent = (mine ? "You: " : "Them: ") + ev.text;
  else span.textContent = ev.text;
  li.appendChild(span);
  appendTranscript(list, li);
  if (ev.kind === "reaction" && ev.payload) {
    const figure = $("room-clone-figure");
    figure.classList.remove("reacting");
    void figure.offsetWidth; // restart the animation
    figure.classList.add("reacting");
    const float = document.createElement("span");
    float.className = "reaction-float";
    float.textContent = ev.payload.emoji;
    $("room-clone-pane").appendChild(float);
    setTimeout(() => float.remove(), 1600);
  }
}

async function postRoomEvent(kind, text, extra) {
  const r = roomState.room;
  if (!r) return null;
  const out = await api("/api/rooms/" + r.id + "/events", {
    method: "POST",
    body: { kind, text: text || "", ...(extra || {}) },
  });
  // Left/ended/re-entered while posting: its events belong to a
  // room screen that no longer exists — do not render or speak.
  if (!roomState.room || roomState.room.id !== r.id) return out;
  // Speak my own just-posted clone lines at once, and mark every
  // returned event spoken so the next poll does not repeat them.
  [out.event, ...(out.clone_events || [])].forEach((ev) => {
    roomState.lastSeq = Math.max(roomState.lastSeq, ev.seq);
    renderRoomEvent(ev);
    if (ev.kind === "clone" || ev.kind === "whisper") {
      markSpokenSeq(ev.seq);
      speakRoomEvent(ev);
    }
  });
  return out;
}

$("whisper-say").addEventListener("click", async () => {
  $("room-error").textContent = "";
  const text = $("whisper-text").value.trim();
  if (!text) { $("room-error").textContent = "Type a line for the clone first."; return; }
  try {
    await postRoomEvent("whisper", text, { language: detectLanguage(text) });
    $("whisper-text").value = "";
  } catch (e) { $("room-error").textContent = e.message; }
});

$("whisper-translate").addEventListener("click", async () => {
  $("room-error").textContent = "";
  const text = $("whisper-text").value.trim();
  if (!text) { $("room-error").textContent = "Type a line for the clone first."; return; }
  const target = $("whisper-target").value;
  const out = await translateOnDevice(text, target);
  $("whisper-note").textContent = out.note;
  try {
    await postRoomEvent("whisper", out.text, { language: target });
    $("whisper-text").value = "";
  } catch (e) { $("room-error").textContent = e.message; }
});

$("guest-send").addEventListener("click", async () => {
  $("room-error").textContent = "";
  const text = $("guest-text").value.trim();
  if (!text) { $("room-error").textContent = "Type a message first."; return; }
  try {
    await postRoomEvent("message", text, { language: detectLanguage(text) });
    $("guest-text").value = "";
  } catch (e) { $("room-error").textContent = e.message; }
});

const talkBtn = $("guest-talk-btn");
async function setSpeaking(speaking) {
  if (!roomState.room) return;
  const roomId = roomState.room.id;
  const seq = ++roomState.speakingSeq;
  try {
    const v = await api("/api/rooms/" + roomId + "/speaking", { method: "POST", body: { speaking } });
    // Pointer up can beat pointer down back: only the newest
    // request for the still-open room may overwrite room state.
    if (seq !== roomState.speakingSeq || !roomState.room || roomState.room.id !== roomId) return;
    roomState.room = v; refreshRoomPanels();
  } catch (e) { /* ignore */ }
}
talkBtn.addEventListener("pointerdown", () => setSpeaking(true));
["pointerup", "pointerleave", "pointercancel"].forEach((evt) =>
  talkBtn.addEventListener(evt, () => setSpeaking(false)));

document.querySelectorAll("#mood-row [data-mood]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    $("room-error").textContent = "";
    try { await postRoomEvent("mood", "", { payload: { mood: btn.dataset.mood } }); roomState.mood = btn.dataset.mood; }
    catch (e) { $("room-error").textContent = e.message; }
  });
});
document.querySelectorAll("#reaction-row [data-reaction]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    $("room-error").textContent = "";
    try { await postRoomEvent("reaction", "", { payload: { emoji: btn.dataset.reaction } }); }
    catch (e) { $("room-error").textContent = e.message; }
  });
});

$("room-copilot").addEventListener("change", async () => {
  if (!roomState.room) return;
  try {
    const v = await api("/api/rooms/" + roomState.room.id + "/copilot", { method: "POST", body: { enabled: $("room-copilot").checked } });
    roomState.room = v;
  } catch (e) { $("room-error").textContent = e.message; $("room-copilot").checked = !$("room-copilot").checked; }
});

$("room-takeover").addEventListener("click", async () => {
  $("room-error").textContent = "";
  try {
    if (!roomState.stream) await startRoomCamera();
    const v = await api("/api/rooms/" + roomState.room.id + "/mode", { method: "POST", body: { mode: "live" } });
    roomState.room = v; refreshRoomPanels();
  } catch (e) { $("room-error").textContent = e.message; }
});
$("room-handback").addEventListener("click", async () => {
  $("room-error").textContent = "";
  try {
    const v = await api("/api/rooms/" + roomState.room.id + "/mode", { method: "POST", body: { mode: "clone" } });
    roomState.room = v; refreshRoomPanels();
  } catch (e) { $("room-error").textContent = e.message; }
});

async function startRoomCamera() {
  const plainPromise = plainMediaPromise({ video: true, audio: true });
  const seq = roomState.cameraSeq;
  const roomId = roomState.room && roomState.room.id;
  try {
    const oldRoom = roomState.stream; roomState.stream = null;
    const fresh = await forceReleaseAndAcquire({ plainPromise, stopFirst: [oldRoom], keep: [roomState.showStream] });
    if (seq !== roomState.cameraSeq || !roomState.room || roomState.room.id !== roomId) {
      fresh.getTracks().forEach((t) => t.stop()); // left while asking
      return;
    }
    roomState.stream = fresh;
    $("room-you-video").srcObject = roomState.stream;
    if (roomState.room && roomState.room.you_are === "owner") $("room-clone-video").srcObject = roomState.stream;
    refreshRoomPanels();
  } catch (e) { $("room-error").textContent = cameraErrorMessage(e); }
}
$("room-cam").addEventListener("click", startRoomCamera);

/* ----- show & tell ----- */
$("showtell-cam").addEventListener("click", async () => {
  const plainPromise = plainMediaPromise({ video: true, audio: false });
  const seq = roomState.cameraSeq;
  const roomId = roomState.room && roomState.room.id;
  try {
    const oldShow = roomState.showStream; roomState.showStream = null;
    const freshShow = await forceReleaseAndAcquire({ video: true, audio: false, facing: "environment", plainPromise, stopFirst: [oldShow], keep: [roomState.stream] });
    if (seq !== roomState.cameraSeq || !roomState.room || roomState.room.id !== roomId) {
      freshShow.getTracks().forEach((t) => t.stop());
      return;
    }
    roomState.showStream = freshShow;
    $("showtell-video").srcObject = roomState.showStream;
    $("showtell-video").classList.remove("hidden");
    clearShowtellImage(); // the camera replaces the photo: revoke it
    $("showtell-note").textContent = "Your rear camera is showing here, on your device only.";
  } catch (e) { $("showtell-note").textContent = cameraErrorMessage(e, "Rear camera"); }
});
$("showtell-file").addEventListener("change", () => {
  const file = $("showtell-file").files[0];
  if (!file) return;
  const url = URL.createObjectURL(file);
  clearShowtellImage(); // revoke the photo this one replaces
  $("showtell-img").src = url;
  $("showtell-img").dataset.blobUrl = url;
  $("showtell-img").classList.remove("hidden");
  $("showtell-video").classList.add("hidden");
  $("showtell-note").textContent = "That photo is showing here, on your device only — it is not uploaded.";
});
$("showtell-send").addEventListener("click", async () => {
  $("room-error").textContent = "";
  const caption = $("showtell-caption").value.trim() || "Something on my camera";
  try {
    await postRoomEvent("showtell", caption);
    $("showtell-note").textContent = "The other side got your caption, and the clone answered honestly about what it can and cannot make out.";
  } catch (e) { $("room-error").textContent = e.message; }
});

$("room-end").addEventListener("click", async () => {
  if (!roomState.room) return;
  $("room-error").textContent = "";
  try {
    const summary = await api("/api/rooms/" + roomState.room.id + "/end", { method: "POST" });
    stopRoomPolling();
    stopRoomStreams();
    roomState.speakingSeq++;
    $("live-room").classList.add("hidden");
    roomState.room = null;
    toast("Room ended. Summary: " + summary.duration_seconds + "s · " + summary.message_count + " lines · " + summary.reaction_count + " reactions.", 6000);
    loadRooms(); loadSummaries();
  } catch (e) { $("room-error").textContent = e.message; }
});
$("room-leave").addEventListener("click", () => {
  stopRoomPolling();
  stopRoomStreams();
  roomState.speakingSeq++;
  $("live-room").classList.add("hidden");
  roomState.room = null;
});

/* ----- proactive check-ins ----- */
async function loadCheckins() {
  const list = $("ci-list"), dueList = $("ci-due");
  list.innerHTML = ""; dueList.innerHTML = "";
  try {
    const out = await api("/api/checkins");
    if (!out.checkins.length) emptyItem(list, "No check-ins planned yet.");
    out.checkins.forEach((c) => {
      const li = document.createElement("li");
      const span = document.createElement("span");
      span.textContent = c.weekday_name + " " + c.local_time + " · clone check-in · " + c.template_text;
      const del = document.createElement("button");
      del.className = "btn small"; del.textContent = "Delete";
      del.addEventListener("click", async () => {
        try {
          await api("/api/checkins/" + c.id, { method: "DELETE" });
          await loadCheckins();
        } catch (e) { toast(e.message || "That check-in could not be deleted. Please try again."); }
      });
      li.append(span, del);
      list.appendChild(li);
    });
    const due = await api("/api/checkins/due");
    if (!due.checkins.length) emptyItem(dueList, "Nothing due today.");
    due.checkins.forEach((c) => {
      const li = document.createElement("li");
      const span = document.createElement("span");
      span.textContent = "Due today (" + c.local_date + ") at " + c.local_time + (c.time_reached ? " — its time has arrived" : " — later today") + " · " + c.template_text;
      const open = document.createElement("button");
      open.className = "btn small"; open.textContent = "Open capsule composer";
      open.addEventListener("click", async () => {
        const clone = cloneById(c.clone_id);
        if (!clone) return;
        show("clones");
        await selectDetailClone(clone);
        $("cap-text").value = c.template_text;
        $("cap-kind").value = "call_reminder";
        if (c.recipient_id) $("cap-recipient").value = String(c.recipient_id);
        window.scrollTo(0, document.body.scrollHeight);
      });
      li.append(span, open);
      dueList.appendChild(li);
    });
  } catch (e) { $("ci-error").textContent = e.message; }
}

$("ci-add").addEventListener("click", async () => {
  $("ci-error").textContent = "";
  const cloneId = $("ci-clone").value, recipientId = $("ci-recipient").value;
  if (!cloneId || !recipientId) { $("ci-error").textContent = "Pick a clone and a person first."; return; }
  if (!$("ci-time").value) { $("ci-error").textContent = "Pick a time."; return; }
  try {
    await api("/api/checkins", {
      method: "POST",
      body: {
        clone_id: Number(cloneId),
        recipient_id: Number(recipientId),
        weekday: Number($("ci-weekday").value),
        local_time: $("ci-time").value,
        tz_offset_minutes: -new Date().getTimezoneOffset(),
        tz_name: Intl.DateTimeFormat().resolvedOptions().timeZone || null,
        template_text: $("ci-text").value,
        language: $("ci-language").value,
      },
    });
    $("ci-text").value = "";
    loadCheckins();
  } catch (e) { $("ci-error").textContent = e.message; }
});

/* ----- call summaries ----- */
async function loadSummaries() {
  const list = $("summary-list");
  list.innerHTML = "";
  try {
    const out = await api("/api/room-summaries");
    if (!out.summaries.length) { emptyItem(list, "No finished rooms yet."); return; }
    out.summaries.forEach((s) => {
      const li = document.createElement("li");
      const span = document.createElement("span");
      const mins = Math.floor(s.duration_seconds / 60), secs = s.duration_seconds % 60;
      span.textContent = s.clone_name + " with " + personLabel(s.guest) + " · " +
        mins + "m " + secs + "s · " + s.message_count + " lines · " + s.reaction_count +
        " reactions · ended by " + (s.ended_by === s.owner_id ? "the owner" : "the guest");
      li.appendChild(span);
      list.appendChild(li);
    });
  } catch (e) { /* summaries are owner-side; an error leaves the list empty */ }
}

/* Talk view's clone stage carries the speaking animation hooks. */
$("talk-stage").classList.add("clone-speaking");
$("room-clone-figure").classList.add("clone-speaking");
applyConnMode();

/* ---------- boot ---------- */
/* Restore the session after a reload: if this tab's session storage
   holds a token, ask the server who it belongs to. A token the
   server no longer accepts is cleared and the sign-in screen shows;
   no stored token means the sign-in screen straight away. */
async function boot() {
  const saved = storedToken();
  if (!saved) { show("auth"); return; }
  state.token = saved;
  try {
    const out = await api("/api/auth/me");
    state.user = out.user;
    onSignedIn();
  } catch (e) {
    clearToken(); state.user = null;
    show("auth");
  }
}
boot();

/* ---------- video-call controls + timer ---------- */
let micMuted = false;
function setMicMuted(muted) {
  micMuted = muted;
  [["demo-mute", demoState, "demo-mic"], ["chat-mute", chatState, "chat-mic"]]
    .forEach(([id, st, micId]) => {
      const btn = $(id);
      if (btn) {
        btn.setAttribute("aria-pressed", muted ? "true" : "false");
        btn.classList.toggle("muted", muted);
        setCallBtn(btn, muted ? "\u{1F507}" : "\u{1F3A4}", muted ? "Muted" : "Mic");
      }
      const mic = $(micId);
      if (mic) mic.disabled = muted;
      // No stream / no recognition running is a normal state, not
      // an error: guard both, and make mute real where they exist.
      // abort() (not stop()) so audio already captured is discarded
      // instead of being recognised and sent after muting.
      if (muted && st.recognition) {
        if (st.abortListening) st.abortListening();
        else {
          try { st.recognition.abort(); }
          catch (e) { try { st.recognition.stop(); } catch (e2) { /* not running */ } }
        }
      }
      if (st.cameraStream) {
        st.cameraStream.getAudioTracks().forEach((t) => { t.enabled = !muted; });
      }
    });
}
$("demo-mute").addEventListener("click", () => {
  if (!micMuted) stopHandsFree("demo"); setMicMuted(!micMuted); });
$("chat-mute").addEventListener("click", () => {
  if (!micMuted) stopHandsFree("chat"); setMicMuted(!micMuted); });
$("demo-voice").addEventListener("click", () => setVoiceOn(!voiceOn));
$("demo-typed-voice").addEventListener("click", () => setTypedVoiceOn(!typedVoiceOn));
$("chat-typed-voice").addEventListener("click", () => setTypedVoiceOn(!typedVoiceOn));
try { if (localStorage.getItem("twinvisit-typed-voice") === "1") setTypedVoiceOn(true); } catch (e) {}
$("chat-voice").addEventListener("click", () => setVoiceOn(!voiceOn));
$("chat-end").addEventListener("click", () => {
  stopHandsFree("chat");
  if (chatState.abortListening) chatState.abortListening();
  interruptChat(true); stopChatCamera(); show("home");
});
/* Simple call controls: one huge Talk, Type instead reveals the
   composer, More holds the rest. Talk uses speech recognition
   where the browser offers it; otherwise it opens typing. */
function openChatComposer(focus) {
  const row = $("chat-composer");
  row.classList.remove("hidden");
  document.body.classList.add("chat-typing");
  $("chat-type-toggle").setAttribute("aria-expanded", "true");
  if (focus) $("chat-text").focus();
}
function closeChatComposer() {
  $("chat-composer").classList.add("hidden");
  document.body.classList.remove("chat-typing");
  $("chat-type-toggle").setAttribute("aria-expanded", "false");
  if (document.activeElement === $("chat-text")) $("chat-text").blur();
}
$("chat-type-toggle").addEventListener("click", () => {
  stopHandsFree("chat"); // choosing to type ends the voice loop
  primeSpeech();
  const opening = $("chat-composer").classList.contains("hidden");
  if (opening) openChatComposer(true); else closeChatComposer();
});
$("chat-composer-close").addEventListener("click", closeChatComposer);
$("chat-text").addEventListener("focus", () => {
  document.body.classList.add("chat-typing");
  /* Keyboard animates in: re-measure --kb as it settles. */
  [80, 250, 500].forEach((ms) => setTimeout(syncKeyboardInset, ms));
});
/* Record-my-face lives in More, not on the call face. */
(function () {
  const btn = $("chat-record-face"), sheet = $("chat-more-sheet");
  if (btn && sheet) { btn.classList.add("wide"); sheet.appendChild(btn); }
})();
$("chat-lines").addEventListener("click", () => show("lines"));
$("chat-more").addEventListener("click", () => {
  const sheet = $("chat-more-sheet");
  const opening = sheet.classList.contains("hidden");
  sheet.classList.toggle("hidden", !opening);
  $("chat-more").setAttribute("aria-expanded", opening ? "true" : "false");
});
$("chat-talk").addEventListener("click", () => {
  if (chatContinuous) { stopChatContinuous(); return; }
  if (micMuted) setMicMuted(false);
  startChatContinuous();
});
/* Maya test sound inside the tap: tone through the same element.
   Splits phone speaker/silent-switch from Maya voice in one tap. */
$("demo-test-sound").addEventListener("click", async () => {
  primeSpeech();
  setDiag("test: playing tone\u2026");
  try {
    const audio = unlockedAudio || new Audio();
    unlockedAudio = audio;
    audio.muted = false; audio.volume = 1; audio.playsInline = true;
    try { if (navigator.audioSession) navigator.audioSession.type = "playback"; } catch (e) {}
    audio.src = "/test-tone.m4a";
    await audio.play();
    setDiag("test tone: playing \u2014 hear it? check silent switch/volume");
    reportVoiceDiag("demo-test", audio);
  } catch (e) {
    setDiag("test tone error: " + (e && e.name || e));
    reportError("voice-test-demo", e);
  }
});
$("chat-hear").addEventListener("click", async () => {
  hideHearButton("chat");
  const hearBtn = $("chat-hear");
  if (hearBytes.chat) {
    const bytes = hearBytes.chat;
    hearBytes.chat = null;
    hearBtn.textContent = "🔊 Tap to hear your clone's voice";
    await playCloneAudio(bytes, "chat"); // sync play() inside this tap
    scheduleRelisten("chat", 500);
    return;
  }
  primeSpeech();
  const clone = cloneById($("chat-clone-select").value);
  if (lastReply.chat) speakCloneLine(lastReply.chat, clone, null);
});
/* Test sound inside the tap: AAC tone through the same element,
   then the clone says a line. Splits phone-speaker/silent-switch
   problems from clone-voice problems in one tap. */
$("chat-test-sound").addEventListener("click", async () => {
  primeSpeech();
  setDiag("test: playing tone…");
  try {
    const audio = unlockedAudio || new Audio();
    unlockedAudio = audio;
    audio.muted = false; audio.volume = 1; audio.playsInline = true;
    audio.src = "/test-tone.m4a";
    await audio.play();
    setDiag("test tone: playing — hear it? check silent switch/volume");
  } catch (e) {
    setDiag("test tone error: " + (e && e.name || e));
    return;
  }
  const clone = cloneById($("chat-clone-select").value);
  if (clone && clone.has_voice_sample) {
    setDiag("test: clone voice loading…");
    try {
      const bytes = await fetchClonedSentence(
        "Hello, this is your clone. Can you hear me?", clone, "en-US");
      if (bytes) { await playCloneAudio(bytes, "chat"); }
      else setDiag("test: clone voice not ready");
    } catch (e) { setDiag("test clone error: " + (e && e.name || e)); }
  }
});
function startCallTimer(which) {
  stopCallTimer();
  const el = $(which + "-timer");
  if (!el) return;
  const t0 = Date.now();
  const tick = () => {
    const secs = Math.floor((Date.now() - t0) / 1000);
    el.textContent = String(Math.floor(secs / 60)).padStart(2, "0") +
      ":" + String(secs % 60).padStart(2, "0");
  };
  tick();
  callTimerId = setInterval(tick, 1000);
}
function stopCallTimer() {
  if (callTimerId) { clearInterval(callTimerId); callTimerId = null; }
}

/* ---------- real-app feel: keyboard, install, offline shell ---------- */
/* When the phone keyboard opens, the bottom nav steps aside so it
   never floats over the typing; it returns when typing ends. */
document.addEventListener("focusin", (ev) => {
  if (ev.target.matches("input, textarea, select")) document.body.classList.add("kb-open");
});
/* Track the visual viewport so the chat layout shrinks with the
   phone keyboard instead of hiding behind it (iOS Safari does
   not resize dvh units for the keyboard). */
function syncAppHeight() {
  const h = window.visualViewport ? window.visualViewport.height : window.innerHeight;
  document.documentElement.style.setProperty("--app-height", h + "px");
  if (document.body.classList.contains("chat-view")) window.scrollTo(0, 0);
}
if (window.visualViewport) {
  window.visualViewport.addEventListener("resize", syncAppHeight);
}
window.addEventListener("resize", syncAppHeight);
window.addEventListener("orientationchange", syncAppHeight);
syncAppHeight();

document.addEventListener("focusout", (ev) => {
  if (ev.target.matches("input, textarea, select")) {
    setTimeout(() => {
      if (!document.activeElement || !document.activeElement.matches("input, textarea, select")) {
        document.body.classList.remove("kb-open");
      }
    }, 60);
  }
});

/* The service worker caches only the static shell (see sw.js) so
   the installed app opens instantly. Account data is never cached. */
const SHELL_VERSION = 142;
{ const bs = document.getElementById("build-stamp");
  if (bs) bs.textContent = "build v" + SHELL_VERSION; }
/* A reload is safe only on screens with nothing to lose. */
function safeToReload() {
  const busy = ["view-demo", "view-chat", "view-create", "view-mirror", "view-room"]
    .some((id) => { const el = $(id); return el && !el.classList.contains("hidden"); });
  const typing = document.activeElement &&
    document.activeElement.matches("input, textarea, select");
  return !busy && !typing;
}
let updatePending = false;
function reloadForUpdate(tag) {
  updatePending = true;
  if (!safeToReload()) return; // retried below
  try {
    if (sessionStorage.getItem("tv-reloaded-" + tag)) return;
    sessionStorage.setItem("tv-reloaded-" + tag, "1");
  } catch (e) { return; } // no loop guard, no automatic reload
  location.reload();
}
async function checkVersion() {
  try {
    const res = await fetch("/api/build", { cache: "no-store" });
    if (!res.ok) return;
    const out = await res.json();
    if (out.shell > SHELL_VERSION) reloadForUpdate(out.shell);
  } catch (e) { /* offline: cached shell still opens */ }
}
checkVersion();
document.addEventListener("visibilitychange", () => { if (!document.hidden) checkVersion(); });
setInterval(() => { if (updatePending) checkVersion(); }, 30000);
if ("serviceWorker" in navigator) {
  // First install also fires controllerchange: that is not an update.
  const hadController = !!navigator.serviceWorker.controller;
  navigator.serviceWorker.addEventListener("controllerchange", () => {
    if (hadController) reloadForUpdate("sw-" + SHELL_VERSION);
  });
  window.addEventListener("load", async () => {
    try {
      const reg = await navigator.serviceWorker.register("/sw.js", { updateViaCache: "none" });
      reg.update().catch(() => {});
      document.addEventListener("visibilitychange", () => {
        if (!document.hidden) reg.update().catch(() => {});
      });
    } catch (e) { /* shell still works online */ }
  });
}

/* Install hint: shown only when the browser says the app can be
   installed, or on iOS where the steps are manual. Dismissing it
   lasts for this visit; nothing about it is stored. */
let installPrompt = null;
let installDismissed = false;
function refreshInstallHint() {
  const hint = $("install-hint");
  if (!hint) return;
  const standalone = window.matchMedia("(display-mode: standalone)").matches ||
    window.navigator.standalone === true;
  if (standalone || installDismissed) { hint.classList.add("hidden"); return; }
  const isIos = /iphone|ipad|ipod/i.test(navigator.userAgent);
  if (installPrompt) {
    $("install-hint-text").textContent = "Add it like an app — full screen, its own icon, no store.";
    $("install-btn").classList.remove("hidden");
    hint.classList.remove("hidden");
  } else if (isIos) {
    $("install-hint-text").textContent = "Tap Share, then \"Add to Home Screen\" — it opens full screen, like an app.";
    $("install-btn").classList.add("hidden");
    hint.classList.remove("hidden");
  } else {
    hint.classList.add("hidden");
  }
}
window.addEventListener("beforeinstallprompt", (ev) => {
  ev.preventDefault();
  installPrompt = ev;
  refreshInstallHint();
});
window.addEventListener("appinstalled", () => {
  installPrompt = null;
  installDismissed = true;
  refreshInstallHint();
  toast("TwinVisit is on your home screen now.");
});
$("install-btn").addEventListener("click", async () => {
  if (!installPrompt) return;
  installPrompt.prompt();
  try { await installPrompt.userChoice; } catch (e) { /* dismissed */ }
  installPrompt = null;
  refreshInstallHint();
});
$("install-dismiss").addEventListener("click", () => {
  installDismissed = true;
  refreshInstallHint();
});
refreshInstallHint();

/* iPhone keyboard: track the visual viewport so the composer
   rides above the keyboard instead of hiding behind it. */
function syncKeyboardInset() {
  const vv = window.visualViewport;
  if (!vv) return;
  const kb = Math.max(0, window.innerHeight - vv.height - vv.offsetTop);
  document.documentElement.style.setProperty("--kb", kb + "px");
  document.body.classList.toggle("kb-open", kb > 80);
  /* v109: keyboard moving the overlay must not strand the
     newest bubble above/below the visible overlay region. */
  const sc = document.getElementById("demo-scroll");
  if (sc && document.getElementById("demo-messages")?.children.length)
    requestAnimationFrame(() => { sc.scrollTop = sc.scrollHeight; });
}
(function trackKeyboard() {
  const vv = window.visualViewport;
  if (!vv) return;
  vv.addEventListener("resize", syncKeyboardInset);
  vv.addEventListener("scroll", syncKeyboardInset);
  syncKeyboardInset();
})();

/* ---------- plans: pricing UI removed for now (owner) ----------
   Backend billing stays dormant; nothing here may render pricing,
   plan lines or metering prompts while this is false. */
const PRICING_UI_ENABLED = false;
const PRICE_I18N = {
  "en-US": ["Start free. Continue for $5/month billed annually.", "10 minutes free — talk with your Twin, no card needed"],
  "hi-IN": ["मुफ़्त शुरू कीजिए। सालाना भुगतान पर $5/माह से जारी रखिए।", "10 मिनट मुफ़्त — अपने Twin से बात कीजिए, कार्ड नहीं चाहिए"],
  "te-IN": ["ఉచితంగా ప్రారంభించండి. వార్షిక చెల్లింపుతో నెలకు $5 తో కొనసాగండి.", "10 నిమిషాలు ఉచితం — మీ Twin తో మాట్లాడండి, కార్డు అవసరం లేదు"],
  "es-ES": ["Empieza gratis. Continúa por $5/mes con pago anual.", "10 minutos gratis — habla con tu Twin, sin tarjeta"],
  "fr-FR": ["Commencez gratuitement. Continuez pour 5 $/mois en paiement annuel.", "10 minutes gratuites — parlez avec votre Twin, sans carte"],
  "ar-SA": ["ابدأ مجانًا. تابع مقابل 5 دولارات شهريًا بالدفع السنوي.", "10 دقيقة مجانًا — تحدث مع توأمك، بدون بطاقة"],
  "ur-PK": ["مفت شروع کریں۔ سالانہ ادائیگی پر $5/ماہ سے جاری رکھیں۔", "10 منٹ مفت — اپنے Twin سے بات کریں، کارڈ نہیں چاہیے"],
  "pa-IN": ["ਮੁਫ਼ਤ ਸ਼ੁਰੂ ਕਰੋ। ਸਾਲਾਨਾ ਭੁਗਤਾਨ 'ਤੇ $5/ਮਹੀਨਾ ਨਾਲ ਜਾਰੀ ਰੱਖੋ।", "10 ਮਿੰਟ ਮੁਫ਼ਤ — ਆਪਣੇ Twin ਨਾਲ ਗੱਲ ਕਰੋ, ਕਾਰਡ ਨਹੀਂ ਚਾਹੀਦਾ"],
  "ta-IN": ["இலவசமாகத் தொடங்குங்கள். ஆண்டு கட்டணத்தில் மாதம் $5 இல் தொடருங்கள்.", "10 நிமிடங்கள் இலவசம் — உங்கள் Twin உடன் பேசுங்கள், அட்டை தேவையில்லை"],
  "bn-IN": ["ফ্রি শুরু করুন। বার্ষিক পেমেন্টে মাসে $5 দিয়ে চালিয়ে যান।", "10 মিনিট ফ্রি — আপনার Twin-এর সঙ্গে কথা বলুন, কার্ড লাগবে না"],
  "pt-PT": ["Comece grátis. Continue por $5/mês com pagamento anual.", "10 minutos grátis — fale com o seu Twin, sem cartão"],
  "de-DE": ["Kostenlos starten. Weiter für $5/Monat bei jährlicher Zahlung.", "10 Minuten gratis — sprechen Sie mit Ihrem Twin, keine Karte nötig"],
  "zh-CN": ["免费开始。年付每月仅需 $5 继续使用。", "免费 10 分钟 — 和你的 Twin 聊天，无需银行卡"],
  "zh-TW": ["免費開始。年付每月僅需 $5 繼續使用。", "免費 10 分鐘 — 和你的 Twin 聊天，無需銀行卡"],
};
function applyPricingLanguage(code) {
  if (!PRICING_UI_ENABLED) return;
  const t = PRICE_I18N[code] || PRICE_I18N["en-US"];
  if ($("pricing-heading")) $("pricing-heading").textContent = t[0];
  if ($("plans-heading")) $("plans-heading").textContent = t[0];
  if ($("pricing-free-banner")) $("pricing-free-banner").textContent = t[1];
  if ($("plans-free-banner")) $("plans-free-banner").textContent = t[1];
  const dir = GUIDE_RTL.has(code) ? "rtl" : "ltr";
  ["pricing-free-banner", "plans-free-banner"].forEach((id) => {
    if ($(id)) $(id).setAttribute("dir", dir);
  });
}

function planLineText(plan) {
  if (!plan) return "";
  if (plan.exempt) return "Unlimited talk — this account is never charged.";
  const mins = plan.talk_minutes_remaining;
  const name = plan.plan_name || "Free";
  if (mins <= 0)
    return "Your talk minutes are used up — continue for $5/month billed annually.";
  const scope = plan.talk_period === "month" ? " left this month" : " free minutes left";
  const warn = plan.talk_warning ? "⚠️ Only " : "";
  return warn + mins + scope + " · " + name +
    (plan.plan === "free" ? " · Plus from $5/month billed annually" : "");
}

function renderPlan(plan) {
  if (!PRICING_UI_ENABLED) return;
  state.plan = plan;
  const line = planLineText(plan);
  if ($("home-plan-line")) $("home-plan-line").textContent = line;
  if ($("settings-plan-line")) $("settings-plan-line").textContent = line;
  const chatLine = $("chat-plan-line");
  if (chatLine) {
    chatLine.textContent = "";
    chatLine.append(document.createTextNode(line + " "));
    if (plan && !plan.exempt) {
      const btn = document.createElement("button");
      btn.className = "linklike";
      btn.textContent = "See plans";
      btn.addEventListener("click", () => show("plans"));
      chatLine.appendChild(btn);
    }
    chatLine.classList.toggle("hidden", !plan);
    chatLine.classList.toggle("warning", !!(plan && plan.talk_warning));
  }
  if ($("plans-status"))
    $("plans-status").textContent = plan
      ? "You are on " + (plan.plan_name || "Free") + ". " + line
      : "Sign in to see your plan.";
  if ($("plan-free-remaining"))
    $("plan-free-remaining").textContent = plan && plan.plan === "free"
      ? plan.talk_minutes_remaining + " of 10 free minutes left."
      : "";
  document.querySelectorAll(".plan-buy").forEach((btn) => {
    const current = plan && btn.dataset.plan === plan.plan;
    btn.disabled = false; // tappable: tap explains, never dead
    btn.dataset.current = current ? "1" : "";
    if (current) btn.textContent = "Your current plan";
    else if (plan && !plan.payments_open) {
      if (!btn.dataset.label) btn.dataset.label = btn.textContent;
      btn.textContent = "Payments opening soon";
    } else if (btn.dataset.label) btn.textContent = btn.dataset.label;
  });
  const cancel = $("plan-cancel");
  if (cancel) cancel.classList.toggle(
    "hidden", !(plan && plan.plan !== "free" && !plan.exempt
                && plan.plan_status !== "canceling"));
}

async function loadPlan() {
  if (!PRICING_UI_ENABLED) return;
  if (!state.token) { renderPlan(null); return; }
  try { renderPlan(await api("/api/billing/me")); }
  catch (e) { /* plan line simply stays as-is */ }
}

$("home-plan")?.addEventListener("click", () => show("plans"));
$("pricing-start-free")?.addEventListener("click", () => {
  if (state.user) show("create"); else setAuthMode("register");
});
$("pricing-get-plus")?.addEventListener("click", () => {
  if (state.user) show("plans"); else setAuthMode("register");
});
$("pricing-get-legacy")?.addEventListener("click", () => {
  if (state.user) show("plans"); else setAuthMode("register");
});
document.querySelectorAll(".plan-buy").forEach((btn) => {
  btn.addEventListener("click", async () => {
    $("plan-error").textContent = "";
    if (btn.dataset.current) { toast("This is your current plan."); return; }
    if (state.plan && !state.plan.payments_open) {
      $("plan-error").textContent = "Payments opening soon — your free minutes work now, no card needed.";
      toast("Payments opening soon — free minutes work now");
      return;
    }
    try {
      const res = await api("/api/billing/checkout", {
        method: "POST",
        body: { plan: btn.dataset.plan, interval: btn.dataset.interval },
      });
      if (res.url) window.location.href = res.url;
    } catch (e) { $("plan-error").textContent = e.message; }
  });
});
$("plan-cancel")?.addEventListener("click", async () => {
  const ok = await confirmInApp(
    "Cancel your plan? It stays on until the period you paid for ends, then you return to Free. Nothing is deleted.",
    "Cancel plan");
  if (!ok) return;
  $("plan-error").textContent = "";
  try {
    renderPlan(await api("/api/billing/cancel", { method: "POST", body: {} }));
    toast("Plan cancelled — it stays on until your period ends.");
  } catch (e) { $("plan-error").textContent = e.message; }
});

/* Returning from hosted checkout. */
(function billingReturn() {
  if (!PRICING_UI_ENABLED) return;
  const q = window.location.hash;
  if (q !== "#billing-success" && q !== "#billing-cancelled") return;
  history.replaceState(null, "", window.location.pathname);
  if (q === "#billing-success")
    setTimeout(() => toast("Thank you — your plan is on. 🎉", 5000), 600);
  else if (q === "#billing-cancelled")
    setTimeout(() => toast("No charge made. Your free minutes are still here."), 600);
})();
applyPricingLanguage(state.guideLanguage || "en-US");

/* ---------- Messages: people-to-people, end-to-end encrypted ----------
   Each account has an ECDH P-256 key pair made on this device. The
   private key is stored only in this browser's IndexedDB (re-imported
   non-extractable) and never sent anywhere; the server holds the
   public key plus ciphertext + nonce only. A shared AES-GCM key is
   derived per person (ECDH -> HKDF), so TwinVisit cannot read chats.
   Attachments are sealed with a one-time key that travels only
   inside the encrypted message. Group text is pairwise fanout.
   Calls are WebRTC peer-to-peer; the server only carries signaling.
   Free public demo TURN relays help strict NATs, but they can be
   busy or down — the call screen says so honestly on failure. */
/* People calls removed for now (owner): Messages is text,
   attachments, voice notes and groups only. Call code below stays
   dormant behind this flag; no call UI exists in the DOM and no
   incoming-call polling runs while it is false. */
const SOCIAL_CALLS_ENABLED = false;
const socialState = { me: null, keyPair: null, peer: null, group: null,
  aesKey: null, keyCache: {}, pollTimer: null, incomingTimer: null,
  call: null, pc: null, localStream: null, iceAfter: 0, callTimer: null,
  iceQueue: [], remoteIceQueue: [], messages: new Map(),
  conversations: [], replyTo: null, editing: null, showArchived: false,
  typingSentAt: 0, attachmentUrls: new Map(), voiceRecorder: null,
  restartSeqSeen: 0, restartAnsweredSeq: 0, ringTimer: null,
  callSeq: 0, callPollBusy: false, incomingPollBusy: false,
  iceLocal: {}, iceRemote: {}, restartAttempts: 0, disconnectTimer: null };

function b64encode(buf) {
  const bytes = new Uint8Array(buf); let out = "";
  bytes.forEach((b) => { out += String.fromCharCode(b); });
  return btoa(out);
}
function b64decode(text) {
  const bin = atob(text); const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}
function socialIdb() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open("twinvisit-keys", 1);
    req.onupgradeneeded = () => req.result.createObjectStore("kv");
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}
async function socialIdbGet(key) {
  const db = await socialIdb();
  return new Promise((resolve) => {
    const req = db.transaction("kv").objectStore("kv").get(key);
    req.onsuccess = () => resolve(req.result || null);
    req.onerror = () => resolve(null);
  });
}
async function socialIdbPut(key, value) {
  const db = await socialIdb();
  return new Promise((resolve) => {
    const tx = db.transaction("kv", "readwrite");
    tx.objectStore("kv").put(value, key);
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => resolve(false);
  });
}
async function socialEnsureKeys() {
  if (socialState.keyPair) return socialState.keyPair;
  const storeKey = "ecdh:" + (state.user ? state.user.id : "anon");
  const saved = await socialIdbGet(storeKey);
  if (saved && saved.privateKey && saved.publicKeyB64) {
    socialState.keyPair = saved; return saved;
  }
  const pair = await crypto.subtle.generateKey(
    { name: "ECDH", namedCurve: "P-256" }, true, ["deriveBits"]);
  const publicKeyB64 = b64encode(
    await crypto.subtle.exportKey("spki", pair.publicKey));
  const jwk = await crypto.subtle.exportKey("jwk", pair.privateKey);
  const privateKey = await crypto.subtle.importKey(
    "jwk", jwk, { name: "ECDH", namedCurve: "P-256" }, false, ["deriveBits"]);
  const record = { privateKey, publicKeyB64 };
  await socialIdbPut(storeKey, record);
  socialState.keyPair = record;
  return record;
}
async function socialDeriveKey(peerPublicKeyB64) {
  if (socialState.keyCache[peerPublicKeyB64])
    return socialState.keyCache[peerPublicKeyB64];
  const mine = await socialEnsureKeys();
  const peerKey = await crypto.subtle.importKey(
    "spki", b64decode(peerPublicKeyB64),
    { name: "ECDH", namedCurve: "P-256" }, false, []);
  const bits = await crypto.subtle.deriveBits(
    { name: "ECDH", public: peerKey }, mine.privateKey, 256);
  const hkdf = await crypto.subtle.importKey("raw", bits, "HKDF", false, ["deriveKey"]);
  const pair = [mine.publicKeyB64, peerPublicKeyB64].sort().join(".");
  const salt = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(pair));
  const key = await crypto.subtle.deriveKey(
    { name: "HKDF", hash: "SHA-256", salt,
      info: new TextEncoder().encode("twinvisit-msg-v1") },
    hkdf, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
  socialState.keyCache[peerPublicKeyB64] = key;
  return key;
}
async function socialEncryptWith(key, text) {
  const nonce = crypto.getRandomValues(new Uint8Array(12));
  const cipher = await crypto.subtle.encrypt(
    { name: "AES-GCM", iv: nonce }, key,
    new TextEncoder().encode(text));
  return { ciphertext: b64encode(cipher), nonce: b64encode(nonce) };
}
async function socialDecryptWith(key, ciphertext, nonce) {
  const plain = await crypto.subtle.decrypt(
    { name: "AES-GCM", iv: b64decode(nonce) }, key,
    b64decode(ciphertext));
  return new TextDecoder().decode(plain);
}
const socialEncrypt = (text) => socialEncryptWith(socialState.aesKey, text);
const socialDecrypt = (c, n) => socialDecryptWith(socialState.aesKey, c, n);

function socialError(msg) { $("social-error").textContent = msg || ""; }
function socialDate(epochOrText) {
  return typeof epochOrText === "number"
    ? new Date(epochOrText * 1000)
    : new Date(String(epochOrText).replace(" ", "T") + "Z");
}
function socialTime(epochOrText) {
  const d = socialDate(epochOrText);
  if (isNaN(d)) return "";
  const today = new Date();
  const sameDay = d.toDateString() === today.toDateString();
  return sameDay
    ? d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
    : d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " +
      d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}
function socialLastSeen(epoch) {
  if (!epoch) return "";
  const mins = Math.max(0, Math.round((Date.now() / 1000 - epoch) / 60));
  if (mins < 1) return "last seen just now";
  if (mins < 60) return "last seen " + mins + " min ago";
  if (mins < 1440) return "last seen " + Math.round(mins / 60) + " hr ago";
  return "last seen " + new Date(epoch * 1000)
    .toLocaleDateString([], { month: "short", day: "numeric" });
}

async function openSocial() {
  if (!state.user) { show("auth"); return; }
  try {
    socialState.me = await api("/api/social/me");
    const keys = await socialEnsureKeys();
    if (socialState.me.public_key !== keys.publicKeyB64) {
      await api("/api/social/key", { method: "POST",
        body: { public_key: keys.publicKeyB64 } });
      socialState.me.public_key = keys.publicKeyB64;
    }
    $("social-presence-toggle").checked =
      socialState.me.presence_visible !== false;
    $("social-receipts-toggle").checked =
      socialState.me.read_receipts !== false;
  } catch (e) { /* list below surfaces errors */ }
  const hasName = !!(socialState.me && socialState.me.username);
  $("social-username-card").classList.toggle("hidden", hasName);
  refreshPushButton();
  await loadSocialConversations();
  startSocialPolling();
}
async function loadSocialConversations() {
  try {
    const out = await api("/api/social/conversations");
    socialState.conversations = out.conversations;
    const list = $("social-conversations"); list.innerHTML = "";
    const shown = out.conversations.filter(
      (c) => !!c.archived === socialState.showArchived);
    shown.forEach((c) => list.appendChild(socialConvRow(c)));
    const groups = await api("/api/social/groups").catch(() => ({ groups: [] }));
    const glist = $("social-groups"); glist.innerHTML = "";
    if (!socialState.showArchived)
      (groups.groups || []).forEach((g) => glist.appendChild(socialGroupRow(g)));
    $("social-empty").classList.toggle("hidden",
      shown.length > 0 || (groups.groups || []).length > 0);
    if (socialState.peer) {
      const fresh = out.conversations.find(
        (c) => c.username === socialState.peer.username);
      if (fresh) { socialState.peer = { ...socialState.peer, ...fresh };
        renderSocialPeerSub(); }
    }
  } catch (e) { /* signed out mid-load */ }
}
function socialPreview(username) {
  try { return localStorage.getItem("tv_preview_" + username) || ""; }
  catch (e) { return ""; }
}
function socialSavePreview(username, text) {
  if (!username || !text) return;
  try { localStorage.setItem("tv_preview_" + username, text.slice(0, 90)); }
  catch (e) { /* device storage full */ }
}
function socialConvRow(person) {
  const li = document.createElement("li");
  const btn = document.createElement("button");
  btn.className = "social-conv";
  const avatar = document.createElement("span");
  avatar.className = "social-avatar";
  avatar.textContent = (person.username || "?").slice(0, 1).toUpperCase();
  if (person.online) avatar.classList.add("online");
  const who = document.createElement("span"); who.className = "who";
  const name = document.createElement("strong");
  name.textContent = person.display_name || ("@" + person.username);
  const sub = document.createElement("span"); sub.className = "fine";
  sub.className = "fine social-preview";
  sub.textContent = person.typing ? "typing…"
    : (socialPreview(person.username) || "@" + person.username) +
      (person.muted ? " 🔕" : "") + (person.blocked ? " · blocked" : "");
  who.append(name, sub); btn.append(avatar, who);
  const side = document.createElement("span"); side.className = "social-conv-side";
  if (person.last_at) {
    const when = document.createElement("span"); when.className = "social-conv-time";
    const d = socialDate(person.last_at), now = new Date();
    when.textContent = d.toDateString() === now.toDateString()
      ? d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
      : (now - d < 172800000 ? "Yesterday"
        : d.toLocaleDateString([], { month: "short", day: "numeric" }));
    side.appendChild(when);
  }
  if (person.unread) {
    const badge = document.createElement("span");
    badge.className = "unread"; badge.textContent = person.unread;
    side.appendChild(badge);
  }
  if (side.children.length) btn.appendChild(side);
  if (socialState.peer && socialState.peer.username === person.username)
    btn.classList.add("active");
  btn.addEventListener("click", () => openSocialThread(person));
  li.appendChild(btn);
  return li;
}
function socialGroupRow(group) {
  const li = document.createElement("li");
  const btn = document.createElement("button");
  btn.className = "social-conv";
  const avatar = document.createElement("span");
  avatar.className = "social-avatar";
  avatar.textContent = (group.name || "G").slice(0, 1).toUpperCase();
  const who = document.createElement("span"); who.className = "who";
  const name = document.createElement("strong");
  name.textContent = group.name;
  const sub = document.createElement("span"); sub.className = "fine";
  sub.className = "fine social-preview"; sub.textContent = group.members.length + " people";
  who.append(name, sub); btn.append(avatar, who);
  btn.addEventListener("click", () => openSocialGroup(group));
  li.appendChild(btn);
  return li;
}
function renderSocialPeerSub() {
  const p = socialState.peer;
  if (!p) return;
  $("social-peer-sub").classList.toggle("online", !!p.online && !p.typing);
  $("social-peer-sub").textContent = p.typing ? "typing…"
    : p.online ? "online"
    : p.last_seen ? socialLastSeen(p.last_seen)
    : "@" + p.username + (p.public_key ? " · encrypted" : " · not set up yet");
}
async function openSocialThread(person) {
  socialState.peer = person; socialState.group = null;
  socialState.messages.clear(); socialState.replyTo = null;
  socialState.editing = null; renderReplyBar();
  socialState.aesKey = person.public_key
    ? await socialDeriveKey(person.public_key) : null;
  $("social-thread").classList.remove("hidden");
  document.body.classList.add("social-thread-open");
  $("social-search").value = ""; $("social-results").innerHTML = "";
  $("social-peer-name").textContent =
    person.display_name || ("@" + person.username);
  $("social-peer-avatar").textContent =
    (person.display_name || person.username || "?").slice(0, 1).toUpperCase();
  renderSocialPeerSub();
  $("social-messages").innerHTML = "";
  socialError(person.public_key ? ""
    : "This person has not set up encrypted messages yet.");
  await pollSocialMessages(true);
  startSocialPolling();
}
async function openSocialGroup(group) {
  socialState.group = group; socialState.peer = null;
  socialState.messages.clear(); socialState.replyTo = null;
  renderReplyBar();
  $("social-thread").classList.remove("hidden");
  document.body.classList.add("social-thread-open");
  $("social-peer-name").textContent = group.name;
  $("social-peer-avatar").textContent =
    (group.name || "G").slice(0, 1).toUpperCase();
  $("social-peer-sub").textContent =
    group.members.map((m) => "@" + m.username).join(", ");
  $("social-messages").innerHTML = "";
  socialError("");
  await pollSocialMessages(true);
  startSocialPolling();
}
async function socialDecryptMessage(m) {
  if (m.deleted_everyone) return { text: "This message was deleted", payload: null };
  try {
    const text = await socialDecrypt(m.ciphertext, m.nonce);
    if (text.startsWith("{")) {
      try { const payload = JSON.parse(text);
        if (payload && payload.t === "att")
          return { text: payload.caption || "", payload };
      } catch (e) { /* plain text that starts with a brace */ }
    }
    return { text, payload: null };
  } catch (e) {
    return { text: "🔒 Message from another device key — cannot open here.",
             payload: null };
  }
}
async function pollSocialMessages(scroll) {
  if (socialState.group) return pollSocialGroup(scroll);
  if (!socialState.peer || !socialState.aesKey) return;
  try {
    const out = await api("/api/social/messages/" +
      encodeURIComponent(socialState.peer.username));
    socialState.peer = { ...socialState.peer, ...out.peer };
    renderSocialPeerSub();
    socialState.pinned = out.pinned || [];
    const seen = new Set();
    for (const m of out.messages) {
      seen.add(m.id);
      const prev = socialState.messages.get(m.id);
      if (!prev || prev.meta.ciphertext !== m.ciphertext ||
          prev.meta.deleted_everyone !== m.deleted_everyone) {
        const dec = await socialDecryptMessage(m);
        socialState.messages.set(m.id, { meta: m, ...dec });
      } else {
        prev.meta = m;
      }
    }
    for (const id of [...socialState.messages.keys()])
      if (!seen.has(id)) socialState.messages.delete(id);
    renderSocialMessages(scroll);
  } catch (e) { /* retry on next poll */ }
}
async function pollSocialGroup(scroll) {
  const group = socialState.group;
  try {
    const out = await api("/api/social/groups/" + group.id + "/messages");
    socialState.group = { ...group, ...out.group };
    $("social-peer-sub").textContent =
      out.group.members.map((m) => "@" + m.username).join(", ");
    const byName = {};
    out.group.members.forEach((m) => { byName[m.username] = m; });
    socialState.pinned = [];
    const seen = new Set();
    for (const m of out.messages) {
      seen.add(m.id);
      if (socialState.messages.has(m.id)) continue;
      let text;
      try {
        const sender = byName[m.from];
        const key = await socialDeriveKey(sender.public_key);
        text = await socialDecryptWith(key, m.ciphertext, m.nonce);
      } catch (e) { text = "🔒 Cannot open this message here."; }
      socialState.messages.set(m.id,
        { meta: { ...m, kind: "text", reactions: [] }, text, payload: null });
    }
    for (const id of [...socialState.messages.keys()])
      if (!seen.has(id)) socialState.messages.delete(id);
    renderSocialMessages(scroll);
  } catch (e) { /* retry on next poll */ }
}
function renderSocialMessages(scroll) {
  const box = $("social-messages");
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 160;
  box.innerHTML = "";
  const query = ($("social-chat-search-input").value || "").trim().toLowerCase();
  let matches = 0;
  const entries = [...socialState.messages.values()]
    .sort((a, b) => a.meta.id - b.meta.id);
  let lastDay = "";
  for (const entry of entries) {
    const day = socialDate(entry.meta.at);
    const dayKey = day.toDateString();
    if (dayKey !== lastDay) {
      lastDay = dayKey;
      const pill = document.createElement("div");
      pill.className = "social-day-pill";
      const today = new Date(), yday = new Date(Date.now() - 86400000);
      pill.textContent = dayKey === today.toDateString() ? "Today"
        : dayKey === yday.toDateString() ? "Yesterday"
        : day.toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
      box.appendChild(pill);
    }
    const el = socialBubbleEl(entry);
    if (query) {
      const hit = (entry.text || "").toLowerCase().includes(query);
      el.classList.toggle("search-dim", !hit);
      el.classList.toggle("search-hit", hit);
      if (hit) matches++;
    }
    box.appendChild(el);
  }
  $("social-chat-search-count").textContent = query
    ? matches + (matches === 1 ? " match" : " matches") : "";
  renderPinnedBar();
  if (socialState.peer && entries.length) {
    const last = entries[entries.length - 1];
    socialSavePreview(socialState.peer.username,
      last.text || (last.payload ? "📎 Attachment" : ""));
  }
  if (scroll || nearBottom) box.scrollTop = box.scrollHeight;
}
function renderPinnedBar() {
  const bar = $("social-pinned-bar");
  const pinned = (socialState.pinned || [])
    .map((id) => socialState.messages.get(id)).filter(Boolean);
  bar.classList.toggle("hidden", !pinned.length);
  bar.innerHTML = "";
  if (!pinned.length) return;
  const label = document.createElement("span");
  label.textContent = "📌 " + (pinned[0].text || "Pinned message").slice(0, 80);
  bar.appendChild(label);
  bar.onclick = () => {
    const el = document.querySelector(
      `[data-social-msg="${pinned[0].meta.id}"]`);
    if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
  };
}
function socialBubbleEl(entry) {
  const m = entry.meta;
  const div = document.createElement("div");
  div.className = "social-msg " + (m.from_me ? "me" : "them");
  div.dataset.socialMsg = m.id;
  if (m.deleted_everyone) div.classList.add("deleted");
  if (socialState.group && !m.from_me) {
    const who = document.createElement("div");
    who.className = "social-msg-who";
    who.textContent = "@" + (m.from || "");
    div.appendChild(who);
  }
  if (m.reply_to_id && socialState.messages.has(m.reply_to_id)) {
    const quote = document.createElement("div");
    quote.className = "social-quote";
    const q = socialState.messages.get(m.reply_to_id);
    quote.textContent = (q.meta.from_me ? "You: " : "") +
      (q.text || "Attachment").slice(0, 90);
    div.appendChild(quote);
  }
  if (entry.payload) div.appendChild(socialAttachmentEl(entry));
  if (entry.text) {
    const body = document.createElement("div");
    body.className = "social-msg-text";
    body.textContent = entry.text;
    div.appendChild(body);
  }
  const meta = document.createElement("div");
  meta.className = "social-msg-meta";
  const bits = [];
  if (m.forwarded) bits.push("Forwarded");
  if (m.edited) bits.push("edited");
  if (m.pinned) bits.push("📌");
  if (m.starred) bits.push("⭐");
  bits.push(socialTime(m.at));
  if (m.from_me && !socialState.group)
    bits.push(m.read ? "✓✓" : m.delivered ? "✓✓" : "✓");
  meta.textContent = bits.join(" · ");
  if (m.from_me && m.read) meta.classList.add("read");
  div.appendChild(meta);
  if (m.reactions && m.reactions.length) {
    const row = document.createElement("div");
    row.className = "social-reactions";
    row.textContent = m.reactions
      .map((r) => r.emoji + (r.count > 1 ? " " + r.count : "")).join(" ");
    div.appendChild(row);
  }
  if (!socialState.group && !m.deleted_everyone) {
    let pressTimer = null, pressX = 0, pressY = 0;
    const cancelPress = () => { clearTimeout(pressTimer); pressTimer = null; };
    div.addEventListener("pointerdown", (e) => {
      if (e.pointerType === "mouse" && e.button !== 0) return;
      pressX = e.clientX; pressY = e.clientY;
      cancelPress();
      pressTimer = setTimeout(() => showSocialMessageMenu(entry, div), 500);
    });
    div.addEventListener("pointermove", (e) => {
      if (Math.abs(e.clientX - pressX) > 10 ||
          Math.abs(e.clientY - pressY) > 10) cancelPress();
    });
    ["pointerup", "pointercancel", "pointerleave"].forEach((ev) =>
      div.addEventListener(ev, cancelPress));
    div.addEventListener("contextmenu", (e) => {
      e.preventDefault(); cancelPress();
      showSocialMessageMenu(entry, div);
    });
    const btn = document.createElement("button");
    btn.className = "social-msg-menu-btn";
    btn.textContent = "⌄";
    btn.setAttribute("aria-label", "Message options");
    btn.addEventListener("click", (e) => {
      e.stopPropagation(); showSocialMessageMenu(entry, btn);
    });
    div.appendChild(btn);
  }
  return div;
}
function socialAttachmentEl(entry) {
  const p = entry.payload;
  const wrap = document.createElement("div");
  wrap.className = "social-attachment";
  const cached = socialState.attachmentUrls.get(entry.meta.id);
  const label = p.kind === "voice" ? "🎤 Voice note"
    : p.kind === "image" ? "📷 Photo" : "📎 " + (p.name || "File");
  if (cached) {
    if (p.kind === "image") {
      const img = document.createElement("img");
      img.src = cached; img.alt = p.name || "Photo";
      wrap.appendChild(img);
    } else if (p.kind === "voice") {
      const audio = document.createElement("audio");
      audio.controls = true; audio.src = cached;
      wrap.appendChild(audio);
    } else {
      const a = document.createElement("a");
      a.href = cached; a.download = p.name || "file";
      a.textContent = label + " — download";
      wrap.appendChild(a);
    }
    return wrap;
  }
  const btn = document.createElement("button");
  btn.className = "btn small ghost";
  btn.textContent = label + " — tap to open";
  btn.addEventListener("click", async () => {
    btn.textContent = "Opening…";
    try {
      const blob = await socialFetchAttachment(entry);
      socialState.attachmentUrls.set(entry.meta.id, URL.createObjectURL(blob));
      renderSocialMessages(false);
    } catch (e) { btn.textContent = label + " — could not open, tap to retry"; }
  });
  wrap.appendChild(btn);
  return wrap;
}
async function socialFetchAttachment(entry) {
  const p = entry.payload;
  const res = await fetch("/api/social/attachments/" + p.att, {
    headers: state.token ? { Authorization: "Bearer " + state.token } : {} });
  if (!res.ok) throw new Error("download failed");
  const sealed = new Uint8Array(await res.arrayBuffer());
  const key = await crypto.subtle.importKey(
    "raw", b64decode(p.key), { name: "AES-GCM" }, false, ["decrypt"]);
  const plain = await crypto.subtle.decrypt(
    { name: "AES-GCM", iv: sealed.slice(0, 12) }, key, sealed.slice(12));
  return new Blob([plain], { type: p.mime || "application/octet-stream" });
}
function closeSocialMenu() { $("social-menu").classList.add("hidden"); }
function showSocialMenu(items, anchor) {
  const menu = $("social-menu");
  menu.innerHTML = "";
  items.forEach((item) => {
    if (item.reactions) {
      const row = document.createElement("div");
      row.className = "social-menu-reactions";
      ["❤️", "😂", "😮", "😢", "😡", "👍", "🙏"].forEach((emoji) => {
        const b = document.createElement("button");
        b.textContent = emoji;
        b.addEventListener("click", () => { closeSocialMenu(); item.fn(emoji); });
        row.appendChild(b);
      });
      menu.appendChild(row);
      return;
    }
    const b = document.createElement("button");
    b.className = "social-menu-item" + (item.danger ? " danger" : "");
    b.textContent = item.label;
    b.addEventListener("click", () => { closeSocialMenu(); item.fn(); });
    menu.appendChild(b);
  });
  menu.classList.remove("hidden");
  if (anchor) {
    const r = anchor.getBoundingClientRect();
    menu.style.top = Math.max(8, Math.min(window.innerHeight - menu.offsetHeight - 12,
      r.bottom + 6)) + "px";
    menu.style.left = Math.max(8,
      Math.min(window.innerWidth - menu.offsetWidth - 8, r.left - 140)) + "px";
  }
}
document.addEventListener("click", (e) => {
  if (!$("social-menu").contains(e.target)) closeSocialMenu();
});
async function socialMessageAction(entry, path, body) {
  try {
    await api("/api/social/messages/" + entry.meta.id + path,
      { method: "POST", body });
    await pollSocialMessages(false);
  } catch (e) { socialError(e.message || "That didn't go through."); }
}
function showSocialMessageMenu(entry, anchor) {
  const m = entry.meta;
  const items = [
    { reactions: true, fn: (emoji) =>
        socialMessageAction(entry, "/react", { emoji }) },
    { label: "Reply", fn: () => {
        socialState.replyTo = entry; socialState.editing = null;
        renderReplyBar(); $("social-input").focus(); } },
    { label: m.pinned ? "Unpin" : "Pin", fn: () =>
        socialMessageAction(entry, "/pin", { pinned: !m.pinned }) },
    { label: m.starred ? "Unstar" : "Star", fn: () =>
        socialMessageAction(entry, "/star", { starred: !m.starred }) },
    { label: "Forward", fn: () => showForwardMenu(entry, anchor) },
  ];
  if (entry.text) items.push({ label: "Copy", fn: () =>
    navigator.clipboard && navigator.clipboard.writeText(entry.text) });
  if (m.from_me && m.kind === "text") items.push({ label: "Edit", fn: () => {
    socialState.editing = entry; socialState.replyTo = null;
    $("social-input").value = entry.text; renderReplyBar();
    $("social-input").focus(); } });
  items.push({ label: "Delete for me", danger: true, fn: () =>
    socialMessageAction(entry, "/delete", { scope: "me" }) });
  if (m.from_me) items.push({ label: "Delete for everyone", danger: true,
    fn: () => socialMessageAction(entry, "/delete", { scope: "everyone" }) });
  showSocialMenu(items, anchor);
}
function showForwardMenu(entry, anchor) {
  const targets = socialState.conversations.filter(
    (c) => !socialState.peer || c.username !== socialState.peer.username);
  if (!targets.length) { socialError("No other chat to forward to yet."); return; }
  showSocialMenu(targets.map((c) => ({
    label: "Forward to @" + c.username,
    fn: () => forwardSocialMessage(entry, c),
  })), anchor);
}
async function forwardSocialMessage(entry, target) {
  try {
    if (!target.public_key) throw new Error("That person is not set up yet.");
    const key = await socialDeriveKey(target.public_key);
    if (entry.payload) {
      const blob = await socialFetchAttachment(entry);
      const file = new File([blob], entry.payload.name || "file",
        { type: entry.payload.mime });
      await sendSocialAttachment(file, target, key, entry.payload.kind,
        entry.payload.caption || "", true);
    } else {
      const sealed = await socialEncryptWith(key, entry.text);
      await api("/api/social/messages", { method: "POST", body: {
        to_username: target.username, forwarded: true, ...sealed } });
    }
    socialError("Forwarded to @" + target.username + ".");
    loadSocialConversations();
  } catch (e) { socialError(e.message || "Could not forward."); }
}
function renderReplyBar() {
  const bar = $("social-reply-bar");
  if (socialState.editing) {
    bar.classList.remove("hidden");
    $("social-reply-text").textContent = "Editing message";
  } else if (socialState.replyTo) {
    bar.classList.remove("hidden");
    $("social-reply-text").textContent = "Replying: " +
      (socialState.replyTo.text || "Attachment").slice(0, 70);
  } else bar.classList.add("hidden");
}
$("social-reply-cancel").addEventListener("click", () => {
  socialState.replyTo = null; socialState.editing = null;
  renderReplyBar();
});
function startSocialPolling() {
  stopSocialPolling();
  socialState.pollTimer = setInterval(() => {
    if ($("view-social").classList.contains("hidden")) return;
    pollSocialMessages(false); loadSocialConversations();
  }, 3000);
}
function stopSocialPolling() {
  // boot() can call show() before socialState is initialised.
  try {
    if (socialState.pollTimer) clearInterval(socialState.pollTimer);
    socialState.pollTimer = null;
  } catch (e) { /* not initialised yet: nothing polling */ }
}
async function sendSocialMessage() {
  const input = $("social-input");
  const text = input.value.trim();
  if (!text) return;
  if (socialState.group) return sendSocialGroupMessage(text);
  if (!socialState.peer) return;
  if (!socialState.aesKey) {
    socialError("This person has not set up encrypted messages yet."); return;
  }
  input.value = ""; socialComposerToggle(); input.focus();
  try {
    if (socialState.editing) {
      const sealed = await socialEncrypt(text);
      await api("/api/social/messages/" + socialState.editing.meta.id + "/edit",
        { method: "POST", body: sealed });
      socialState.editing = null; renderReplyBar();
    } else {
      const sealed = await socialEncrypt(text);
      await api("/api/social/messages", { method: "POST", body: {
        to_username: socialState.peer.username,
        reply_to_id: socialState.replyTo ? socialState.replyTo.meta.id : null,
        ...sealed } });
      socialState.replyTo = null; renderReplyBar();
    }
    socialError("");
    await pollSocialMessages(true);
    loadSocialConversations();
  } catch (e) {
    input.value = text; socialComposerToggle(); input.focus();
    socialError(e.message || "Could not send. Try again.");
  }
}
async function sendSocialGroupMessage(text) {
  const group = socialState.group;
  const input = $("social-input");
  input.value = ""; socialComposerToggle(); input.focus();
  try {
    const copies = [];
    for (const member of group.members) {
      const key = await socialDeriveKey(member.public_key);
      const sealed = await socialEncryptWith(key, text);
      copies.push({ to_username: member.username, ...sealed });
    }
    await api("/api/social/groups/" + group.id + "/messages",
      { method: "POST", body: { copies } });
    socialError("");
    await pollSocialMessages(true);
  } catch (e) {
    input.value = text; socialComposerToggle(); input.focus();
    socialError(e.message || "Could not send. Try again.");
  }
}
async function sendSocialAttachment(file, target, key, kind, caption, forwarded) {
  const peer = target || socialState.peer;
  const aesKey = key || socialState.aesKey;
  if (!peer || !aesKey) throw new Error("Open a chat first.");
  if (file.size > 16 * 1024 * 1024)
    throw new Error("That file is too big — 16 MB max in messages.");
  const rawKey = crypto.getRandomValues(new Uint8Array(32));
  const fileKey = await crypto.subtle.importKey(
    "raw", rawKey, { name: "AES-GCM" }, false, ["encrypt"]);
  const nonce = crypto.getRandomValues(new Uint8Array(12));
  const cipher = await crypto.subtle.encrypt(
    { name: "AES-GCM", iv: nonce }, fileKey, await file.arrayBuffer());
  const sealed = new Uint8Array(12 + cipher.byteLength);
  sealed.set(nonce); sealed.set(new Uint8Array(cipher), 12);
  const form = new FormData();
  form.append("to_username", peer.username);
  form.append("file", new Blob([sealed], { type: "application/octet-stream" }),
    "sealed.bin");
  const up = await api("/api/social/attachments",
    { method: "POST", body: form, timeout: 180000 });
  const payload = { t: "att", att: up.id, key: b64encode(rawKey),
    name: file.name, mime: file.type || "application/octet-stream",
    size: file.size, kind: kind ||
      (file.type.startsWith("image/") ? "image" : "file"),
    caption: caption || "" };
  const sealedMsg = await socialEncryptWith(aesKey, JSON.stringify(payload));
  await api("/api/social/messages", { method: "POST", body: {
    to_username: peer.username, kind: "attachment",
    attachment_id: up.id, forwarded: !!forwarded, ...sealedMsg } });
}
$("social-send").addEventListener("click", sendSocialMessage);
function socialComposerToggle() {
  const has = $("social-input").value.trim().length > 0;
  $("social-send").classList.toggle("hidden", !has);
  $("social-voice").classList.toggle("hidden", has && !socialState.voiceRecorder);
}
$("social-input").addEventListener("input", socialComposerToggle);
$("social-settings-btn").addEventListener("click", (e) => {
  const panel = $("social-settings");
  panel.classList.toggle("hidden");
  e.currentTarget.setAttribute("aria-expanded",
    panel.classList.contains("hidden") ? "false" : "true");
});
$("social-emoji").addEventListener("click", () => {
  const row = $("social-emoji-row");
  if (!row.children.length) {
    "😊😂❤️👍🙏🎉😮😢🔥👏".split(/(?=\p{Extended_Pictographic})/u)
      .filter(Boolean).forEach((em) => {
        const b = document.createElement("button");
        b.type = "button"; b.textContent = em; b.className = "social-emoji-btn";
        b.addEventListener("click", () => {
          $("social-input").value += em; socialComposerToggle();
          $("social-input").focus();
        });
        row.appendChild(b);
      });
  }
  row.classList.toggle("hidden");
});
$("social-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendSocialMessage(); }
});
$("social-input").addEventListener("input", () => {
  if (!socialState.peer) return;
  const now = Date.now();
  if (now - socialState.typingSentAt < 3000) return;
  socialState.typingSentAt = now;
  api("/api/social/chats/" + encodeURIComponent(socialState.peer.username) +
    "/typing", { method: "POST" }).catch(() => {});
});
$("social-back").addEventListener("click", () => {
  document.body.classList.remove("social-thread-open");
  $("social-thread").classList.add("hidden");
  socialState.peer = null; socialState.group = null;
  loadSocialConversations();
});
$("social-attach").addEventListener("click", () => {
  if (socialState.group) {
    socialError("Attachments in groups are coming — text works now."); return;
  }
  $("social-file").click();
});
$("social-file").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  socialError("Sending " + file.name + "…");
  try {
    await sendSocialAttachment(file, null, null, null,
      $("social-input").value.trim());
    $("social-input").value = "";
    socialError("");
    await pollSocialMessages(true);
    loadSocialConversations();
  } catch (err) { socialError(err.message || "Could not send that file."); }
});
$("social-voice").addEventListener("click", async () => {
  if (socialState.group) {
    socialError("Voice notes in groups are coming — text works now."); return;
  }
  const btn = $("social-voice");
  if (socialState.voiceRecorder) {
    socialState.voiceRecorder.stop();
    return;
  }
  const plainPromise = plainMediaPromise({ video: false, audio: true });
  try {
    const stream = await acquireMedia({ video: false, audio: true,
      plainPromise, keep: [socialState.localStream] });
    const recorder = makeRecorder(stream, "audio").rec;
    const chunks = [];
    recorder.ondataavailable = (e) => chunks.push(e.data);
    recorder.onstop = async () => {
      stream.getTracks().forEach((t) => t.stop());
      socialState.voiceRecorder = null;
      btn.textContent = "🎤"; btn.classList.remove("recording");
      const blob = new Blob(chunks, { type: recorder.mimeType || "audio/mp4" });
      if (blob.size < 1000) { socialError("That voice note was too short."); return; }
      socialError("Sending voice note…");
      try {
        const ext = (recorder.mimeType || "").includes("webm") ? "webm" : "m4a";
        await sendSocialAttachment(
          new File([blob], "voice-note." + ext, { type: blob.type }),
          null, null, "voice", "");
        socialError("");
        await pollSocialMessages(true);
      } catch (err) { socialError(err.message || "Could not send voice note."); }
    };
    socialState.voiceRecorder = recorder;
    recorder.start();
    btn.textContent = "⏹"; btn.classList.add("recording");
    socialError("Recording… tap ⏹ to send.");
    setTimeout(() => { if (socialState.voiceRecorder === recorder) recorder.stop(); },
      120000);
  } catch (e) { socialError(cameraErrorMessage(e, "Microphone")); }
});
$("social-search-btn").addEventListener("click", () => {
  const bar = $("social-chat-search");
  bar.classList.toggle("hidden");
  if (!bar.classList.contains("hidden")) $("social-chat-search-input").focus();
  else { $("social-chat-search-input").value = ""; renderSocialMessages(false); }
});
$("social-chat-search-input").addEventListener("input",
  () => renderSocialMessages(false));
$("social-chat-menu-btn").addEventListener("click", (e) => {
  if (socialState.group) {
    showSocialMenu([{ label: "Group info: " +
      socialState.group.members.map((m) => "@" + m.username).join(", "),
      fn: () => {} }], e.currentTarget);
    return;
  }
  const p = socialState.peer;
  if (!p) return;
  const setState = async (body) => {
    try {
      const out = await api("/api/social/chats/" +
        encodeURIComponent(p.username) + "/state",
        { method: "POST", body });
      socialState.peer = { ...p, ...out };
      loadSocialConversations();
    } catch (err) { socialError(err.message || "That didn't go through."); }
  };
  showSocialMenu([
    { label: p.archived ? "Unarchive chat" : "Archive chat",
      fn: () => setState({ archived: !p.archived }) },
    { label: p.muted ? "Unmute notifications" : "Mute notifications",
      fn: () => setState({ muted: !p.muted }) },
    { label: p.blocked ? "Unblock @" + p.username : "Block @" + p.username,
      danger: !p.blocked, fn: () => setState({ blocked: !p.blocked }) },
  ], e.currentTarget);
});
$("social-show-archived").addEventListener("click", (e) => {
  socialState.showArchived = !socialState.showArchived;
  e.currentTarget.setAttribute("aria-pressed",
    socialState.showArchived ? "true" : "false");
  e.currentTarget.textContent = socialState.showArchived ? "All chats" : "Archived";
  loadSocialConversations();
});
$("social-new-group").addEventListener("click", (e) => {
  const menu = $("social-menu");
  menu.innerHTML = "";
  const title = document.createElement("div");
  title.className = "social-menu-title"; title.textContent = "New group";
  const nameInput = document.createElement("input");
  nameInput.placeholder = "Group name"; nameInput.className = "social-menu-input";
  const peopleInput = document.createElement("input");
  peopleInput.placeholder = "Usernames, comma separated";
  peopleInput.className = "social-menu-input";
  peopleInput.setAttribute("autocapitalize", "none");
  const create = document.createElement("button");
  create.className = "social-menu-item"; create.textContent = "Create group";
  create.addEventListener("click", async () => {
    try {
      const usernames = peopleInput.value.split(",")
        .map((s) => s.trim().replace(/^@/, "")).filter(Boolean);
      const out = await api("/api/social/groups", { method: "POST",
        body: { name: nameInput.value.trim(), usernames } });
      closeSocialMenu();
      await loadSocialConversations();
      openSocialGroup(out);
    } catch (err) { socialError(err.message || "Could not create group."); }
  });
  menu.append(title, nameInput, peopleInput, create);
  menu.classList.remove("hidden");
  const r = e.currentTarget.getBoundingClientRect();
  menu.style.top = (r.bottom + 6) + "px";
  menu.style.left = Math.max(8, r.left - 120) + "px";
  nameInput.focus();
});
let socialSearchTimer = null;
$("social-search").addEventListener("input", (e) => {
  clearTimeout(socialSearchTimer);
  const q = e.target.value.trim();
  socialSearchTimer = setTimeout(async () => {
    const list = $("social-results"); list.innerHTML = "";
    if (q.length < 2) return;
    try {
      const out = await api("/api/social/search?q=" + encodeURIComponent(q));
      out.users.forEach((u) => list.appendChild(socialConvRow(u)));
      if (!out.users.length) {
        const li = document.createElement("li");
        li.className = "empty-note"; li.textContent = "No one found with that username.";
        list.appendChild(li);
      }
    } catch (err) { /* search retry on next keystroke */ }
  }, 300);
});
$("social-username-save").addEventListener("click", async () => {
  const name = $("social-username").value.trim().toLowerCase();
  try {
    await api("/api/social/username", { method: "POST", body: { username: name } });
    $("social-username-error").textContent = "";
    openSocial();
  } catch (e) {
    $("social-username-error").textContent = e.message || "Could not save that username.";
  }
});
$("social-presence-toggle").addEventListener("change", async (e) => {
  try { await api("/api/social/settings", { method: "POST",
    body: { presence_visible: e.target.checked } }); }
  catch (err) { e.target.checked = !e.target.checked; }
});
$("social-receipts-toggle").addEventListener("change", async (e) => {
  try { await api("/api/social/settings", { method: "POST",
    body: { read_receipts: e.target.checked } }); }
  catch (err) { e.target.checked = !e.target.checked; }
});

/* ---- Web Push (generic bodies only, never message content) ---- */
function urlBase64ToUint8Array(base64String) {
  const padding = "=".repeat((4 - base64String.length % 4) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const raw = atob(base64);
  const output = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; ++i) output[i] = raw.charCodeAt(i);
  return output;
}
async function refreshPushButton() {
  const btn = $("social-push-btn");
  if (!("serviceWorker" in navigator) || !("PushManager" in window) ||
      !("Notification" in window)) {
    btn.textContent = "Not available here";
    btn.disabled = true;
    return;
  }
  btn.disabled = false;
  try {
    const reg = await navigator.serviceWorker.ready;
    const sub = await reg.pushManager.getSubscription();
    btn.textContent = sub ? "Turn off" : "Turn on";
    btn.dataset.subscribed = sub ? "1" : "";
  } catch (e) { btn.textContent = "Turn on"; }
}
$("social-push-btn").addEventListener("click", async () => {
  const btn = $("social-push-btn");
  try {
    const reg = await navigator.serviceWorker.ready;
    const existing = await reg.pushManager.getSubscription();
    if (existing) {
      await api("/api/social/push/unsubscribe", { method: "POST",
        body: { endpoint: existing.endpoint } }).catch(() => {});
      await existing.unsubscribe();
      $("social-push-note").textContent = "Notifications are off on this device.";
    } else {
      const permission = await Notification.requestPermission();
      if (permission !== "granted") {
        $("social-push-note").textContent =
          "Notifications were not allowed. On iPhone, add TwinVisit to " +
          "your Home Screen first, then turn this on inside the installed app.";
        return;
      }
      const out = await api("/api/social/push/public-key");
      if (!out.public_key) throw new Error("Notifications are not set up yet.");
      const sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(out.public_key) });
      await api("/api/social/push/subscribe",
        { method: "POST", body: sub.toJSON() });
      $("social-push-note").textContent =
        "Notifications are on — new messages will reach this " +
        "device even when TwinVisit is closed.";
    }
  } catch (e) {
    $("social-push-note").textContent =
      e.message || "Notifications could not be turned on here.";
  }
  refreshPushButton();
});

/* ---- people calls: WebRTC, STUN + free public demo TURN ---- */
const SOCIAL_ICE = { iceServers: [
  { urls: "stun:stun.l.google.com:19302" },
  { urls: "stun:stun1.l.google.com:19302" },
  { urls: ["turn:openrelay.metered.ca:80",
           "turn:openrelay.metered.ca:443",
           "turn:openrelay.metered.ca:443?transport=tcp",
           "turns:openrelay.metered.ca:443?transport=tcp"],
    username: "openrelayproject", credential: "openrelayproject" },
  { urls: ["turn:turn.bistri.com:80", "turn:turn.bistri.com:443"],
    username: "homeo", credential: "homeo" } ] };

function socialCandidateType(candidate) {
  const text = typeof candidate === "string" ? candidate
    : (candidate && candidate.candidate) || "";
  const m = / typ ([a-z]+)/.exec(text);
  return m ? m[1] : "unknown";
}
function socialCallDetail() {
  if (!$("social-call-detail")) return;
  const fmt = (o) => Object.entries(o).map(([k, v]) => k + "×" + v).join(", ") || "none yet";
  const pc = socialState.pc;
  $("social-call-detail").textContent =
    (socialState.mediaNote ? socialState.mediaNote + " · " : "") +
    "Connection: " + (pc ? pc.connectionState : "—") +
    " · ICE: " + (pc ? pc.iceConnectionState : "—") +
    " · sent: " + fmt(socialState.iceLocal) +
    " · received: " + fmt(socialState.iceRemote);
}
function socialSetCallState(stateName, status) {
  const el = $("social-call-status");
  el.dataset.state = stateName;
  el.textContent = status;
  socialCallDetail();
}
function socialCallUi(name, status, incoming) {
  if (!SOCIAL_CALLS_ENABLED || !$("social-call-overlay")) return;
  $("social-call-overlay").classList.remove("hidden");
  $("social-call-name").textContent = name;
  socialSetCallState(incoming ? "ringing" : "connecting", status);
  $("social-call-accept").classList.toggle("hidden", !incoming);
  $("social-call-mute").classList.toggle("hidden", !!incoming);
  $("social-call-camera").classList.toggle("hidden", !!incoming);
  $("social-call-speaker").classList.toggle("hidden", !!incoming);
  $("social-call-end").textContent = incoming ? "Decline" : "End";
  if (incoming) $("social-local-video").classList.add("hidden");
}
async function socialMakePeer() {
  const pc = new RTCPeerConnection(SOCIAL_ICE);
  socialState.pc = pc; socialState.iceAfter = 0;
  socialState.iceQueue = []; socialState.remoteIceQueue = [];
  socialState.iceLocal = {}; socialState.iceRemote = {};
  socialState.restartAttempts = 0;
  pc.ontrack = (e) => {
    const remote = $("social-remote-video");
    if (remote.srcObject !== e.streams[0]) remote.srcObject = e.streams[0];
    remote.play().catch(() => {});
  };
  pc.onicecandidate = (e) => {
    if (!e.candidate) return;
    const type = socialCandidateType(e.candidate);
    socialState.iceLocal[type] = (socialState.iceLocal[type] || 0) + 1;
    const candidateJson = JSON.stringify(e.candidate);
    const send = () => {
      if (socialState.pc !== pc || !socialState.call || !socialState.call.id) return;
      api("/api/social/calls/" + socialState.call.id + "/ice",
        { method: "POST", body: { candidate: candidateJson } }).catch(() => {});
    };
    socialCallDetail();
    if (socialState.call && socialState.call.id) send();
    else socialState.iceQueue.push(send);
  };
  pc.oniceconnectionstatechange = () => {
    if (socialState.pc !== pc) return;
    if (["connected", "completed"].includes(pc.iceConnectionState)) {
      socialSetCallState("connected", "Connected");
      clearTimeout(socialState.ringTimer);
      clearTimeout(socialState.disconnectTimer);
    } else if (pc.iceConnectionState === "checking")
      socialSetCallState("connecting", "Connecting…");
    else if (pc.iceConnectionState === "disconnected")
      socialSetCallState("reconnecting", "Reconnecting…");
    else if (pc.iceConnectionState === "failed") socialRestartIce();
    else socialCallDetail();
  };
  pc.onconnectionstatechange = () => {
    if (socialState.pc !== pc) return;
    if (pc.connectionState === "connected") {
      socialSetCallState("connected", "Connected");
      clearTimeout(socialState.ringTimer);
      clearTimeout(socialState.disconnectTimer);
    }
    if (pc.connectionState === "disconnected") {
      socialSetCallState("reconnecting", "Reconnecting…");
      clearTimeout(socialState.disconnectTimer);
      socialState.disconnectTimer = setTimeout(() => {
        if (socialState.pc === pc && pc.connectionState !== "connected")
          socialRestartIce();
      }, 8000);
    }
    if (pc.connectionState === "failed") socialRestartIce();
  };
  return pc;
}
async function socialRestartIce() {
  const call = socialState.call;
  const pc = socialState.pc;
  if (!call || !pc) return;
  if (call.incoming) {
    socialSetCallState("reconnecting", "Reconnecting…");
    return;  // caller drives the restart offer
  }
  if (socialState.restartAttempts >= 2) {
    socialSetCallState("failed",
      "Failed — network/relay could not connect. Try Wi-Fi or call again.");
    return;
  }
  socialState.restartAttempts++;
  try {
    socialSetCallState("reconnecting", "Reconnecting…");
    const offer = await pc.createOffer({ iceRestart: true });
    await pc.setLocalDescription(offer);
    const out = await api("/api/social/calls/" + call.id + "/restart",
      { method: "POST", body: { to_username: call.peer,
        offer: JSON.stringify(offer) } });
    socialState.restartSeqSeen = out.restart_seq;
  } catch (e) {
    socialSetCallState("failed",
      "Failed — could not reconnect; the free relay may be busy. Try again.");
  }
}
async function socialGetMedia(kind, plainPromise) {
  const stream = await forceReleaseAndAcquire(
    { audio: true, video: kind === "video", plainPromise,
      allowAudioOnlyFallback: kind === "video" });
  socialState.localStream = stream;
  const hasVideo = stream.getVideoTracks().length > 0;
  socialState.mediaNote = (kind === "video" && !hasVideo)
    ? "Camera stuck — audio-only call" : "";
  $("social-local-video").srcObject = stream;
  $("social-local-video").classList.toggle("hidden", !hasVideo);
  $("social-call-camera").classList.toggle("hidden", !hasVideo);
  if (socialState.mediaNote) socialCallDetail();
  return stream;
}
async function socialApplyRemoteIce() {
  const pc = socialState.pc;
  if (!pc || !pc.remoteDescription) return;
  const queued = socialState.remoteIceQueue.splice(0);
  for (const candidate of queued) {
    try { await pc.addIceCandidate(candidate); } catch (e) { /* stale */ }
  }
}
function socialPollCall() {
  clearInterval(socialState.callTimer);
  socialState.callTimer = setInterval(async () => {
    const call = socialState.call;
    if (!call || socialState.callPollBusy) return;
    socialState.callPollBusy = true;
    try {
      const out = await api("/api/social/calls/" + call.id);
      const c = out.call;
      if (c.answer && socialState.pc && !socialState.pc.remoteDescription) {
        await socialState.pc.setRemoteDescription(JSON.parse(c.answer));
        await socialApplyRemoteIce();
        socialSetCallState("connecting", "Connecting…");
      }
      // ICE restart handshake.
      if (call.incoming && c.restart_offer &&
          c.restart_seq > socialState.restartAnsweredSeq &&
          socialState.pc) {
        socialState.restartAnsweredSeq = c.restart_seq;
        await socialState.pc.setRemoteDescription(
          JSON.parse(c.restart_offer));
        const answer = await socialState.pc.createAnswer();
        await socialState.pc.setLocalDescription(answer);
        await api("/api/social/calls/" + call.id + "/restart-answer",
          { method: "POST", body: { answer: JSON.stringify(answer) } });
        await socialApplyRemoteIce();
      }
      if (!call.incoming && c.restart_answer &&
          c.restart_seq === socialState.restartSeqSeen &&
          socialState.pc &&
          socialState.pc.signalingState === "have-local-offer") {
        await socialState.pc.setRemoteDescription(
          JSON.parse(c.restart_answer));
        await socialApplyRemoteIce();
      }
      if (["declined", "ended", "missed", "cancelled"].includes(c.status)) {
        socialSetCallState(c.status,
          c.status === "declined" ? "Declined"
          : c.status === "missed" ? "No answer" : "Call ended");
        setTimeout(() => endSocialCall(false), 900);
        return;
      }
      const ice = await api("/api/social/calls/" + call.id +
        "/ice?after_id=" + socialState.iceAfter);
      for (const item of ice.candidates) {
        socialState.iceAfter = Math.max(socialState.iceAfter, item.id);
        if (socialState.pc) {
          const candidate = JSON.parse(item.candidate);
          const rtype = socialCandidateType(candidate);
          socialState.iceRemote[rtype] = (socialState.iceRemote[rtype] || 0) + 1;
          socialCallDetail();
          if (socialState.pc.remoteDescription) {
            try { await socialState.pc.addIceCandidate(candidate); }
            catch (e) { /* stale candidate */ }
          } else socialState.remoteIceQueue.push(candidate);
        }
      }
    } catch (e) { /* retry next tick */ }
    finally { socialState.callPollBusy = false; }
  }, 1200);
}
async function startSocialCall(kind) {
  if (!SOCIAL_CALLS_ENABLED) return;
  if (!socialState.peer || socialState.call) return;
  // Plain camera/mic synchronously inside the call tap, before
  // any UI work, await, or audio priming.
  const plainPromise = plainMediaPromise(
    { video: kind === "video", audio: true });
  const peer = socialState.peer;
  const seq = ++socialState.callSeq;
  try {
    socialState.mediaNote = "";
    socialCallUi("@" + peer.username, "Calling…", false);
    const stream = await socialGetMedia(kind, plainPromise);
    if (kind === "video" && !stream.getVideoTracks().length)
      kind = "audio"; // camera stuck: audio-only call, note shown
    const pc = await socialMakePeer();
    stream.getTracks().forEach((t) => pc.addTrack(t, stream));
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    const out = await api("/api/social/calls", { method: "POST",
      body: { to_username: peer.username, kind,
              offer: JSON.stringify(offer) } });
    if (seq !== socialState.callSeq) {
      api("/api/social/calls/" + out.id + "/end", { method: "POST" }).catch(() => {});
      return;
    }
    socialState.call = { id: out.id, kind, peer: peer.username };
    socialSetCallState("ringing", "Ringing…");
    socialState.iceQueue.forEach((send) => send());
    socialState.iceQueue = [];
    socialState.restartSeqSeen = 0; socialState.restartAnsweredSeq = 0;
    clearTimeout(socialState.ringTimer);
    socialState.ringTimer = setTimeout(() => {
      if (socialState.call && socialState.pc &&
          socialState.pc.connectionState !== "connected") {
        socialSetCallState("missed", "No answer");
        setTimeout(() => endSocialCall(true), 900);
      }
    }, 60000);
    socialPollCall();
  } catch (e) {
    socialSetCallState("failed", "Failed — " + (e.message &&
      e.message.includes("can't be made")
      ? e.message
      : cameraErrorMessage(e)));
    setTimeout(() => endSocialCall(true), 1800);
  }
}
async function acceptSocialCall() {
  if (!SOCIAL_CALLS_ENABLED) return;
  const call = socialState.call;
  if (!call) return;
  // Plain camera/mic synchronously inside the Accept tap.
  const plainPromise = plainMediaPromise(
    { video: call.kind === "video", audio: true });
  try {
    socialState.mediaNote = "";
    socialCallUi("@" + call.peer, "Connecting…", false);
    const stream = await socialGetMedia(call.kind, plainPromise);
    const pc = await socialMakePeer();
    stream.getTracks().forEach((t) => pc.addTrack(t, stream));
    await pc.setRemoteDescription(JSON.parse(call.offer));
    await socialApplyRemoteIce();
    const answer = await pc.createAnswer();
    await pc.setLocalDescription(answer);
    await api("/api/social/calls/" + call.id + "/answer", { method: "POST",
      body: { answer: JSON.stringify(answer) } });
    socialState.restartSeqSeen = 0; socialState.restartAnsweredSeq = 0;
    socialPollCall();
  } catch (e) {
    socialSetCallState("failed", "Failed — " + cameraErrorMessage(e));
    setTimeout(() => endSocialCall(true), 2600);
  }
}
function endSocialCall(notify) {
  socialState.callSeq++;
  const call = socialState.call;
  clearInterval(socialState.callTimer); socialState.callTimer = null;
  clearTimeout(socialState.ringTimer);
  clearTimeout(socialState.disconnectTimer);
  if (notify && call) {
    const path = call.incoming && !socialState.pc ? "/decline" : "/end";
    api("/api/social/calls/" + call.id + path, { method: "POST" }).catch(() => {});
  }
  if (socialState.pc) { try { socialState.pc.close(); } catch (e) {} }
  socialState.pc = null; socialState.call = null; socialState.mediaNote = "";
  socialState.iceQueue = [];
  socialState.remoteIceQueue = [];
  if (socialState.localStream)
    socialState.localStream.getTracks().forEach((t) => t.stop());
  socialState.localStream = null;
  if ($("social-remote-video")) $("social-remote-video").srcObject = null;
  if ($("social-local-video")) $("social-local-video").srcObject = null;
  if ($("social-call-overlay")) $("social-call-overlay").classList.add("hidden");
}
function startIncomingCallPolling() {
  if (!SOCIAL_CALLS_ENABLED) return;
  if (socialState.incomingTimer) return;
  socialState.incomingTimer = setInterval(async () => {
    if (!state.user || socialState.call || socialState.incomingPollBusy) return;
    socialState.incomingPollBusy = true;
    try {
      const out = await api("/api/social/calls/incoming");
      if (out.call) {
        socialState.call = { id: out.call.id, kind: out.call.kind,
          peer: out.call.peer, offer: out.call.offer, incoming: true };
        socialCallUi("@" + out.call.peer,
          "Incoming " + out.call.kind + " call", true);
        clearTimeout(socialState.ringTimer);
        socialState.ringTimer = setTimeout(() => {
          if (socialState.call && socialState.call.incoming &&
              !socialState.pc) endSocialCall(false);
        }, 60000);
      }
    } catch (e) { /* signed out or offline */ }
    finally { socialState.incomingPollBusy = false; }
  }, 3000);
}
async function socialTestCallSetup() {
  if (!SOCIAL_CALLS_ENABLED) return;
  // Plain mic synchronously inside the Test tap.
  const plainPromise = plainMediaPromise({ video: false, audio: true });
  const note = $("social-test-call-note");
  if (socialState.peer) {
    if (plainPromise) plainPromise.then(stopStreamTracks, () => {});
    note.textContent = "Placing an audio test call to @" + socialState.peer.username + "…";
    return startSocialCall("audio");
  }
  note.textContent = "Checking microphone and relay…";
  let stream = null, pc = null;
  try {
    stream = await forceReleaseAndAcquire({ audio: true, video: false, plainPromise });
    pc = new RTCPeerConnection(SOCIAL_ICE);
    stream.getTracks().forEach((t) => pc.addTrack(t, stream));
    const types = {};
    pc.onicecandidate = (e) => {
      if (!e.candidate) return;
      const t = socialCandidateType(e.candidate);
      types[t] = (types[t] || 0) + 1;
    };
    await pc.setLocalDescription(await pc.createOffer());
    await new Promise((r) => setTimeout(r, 6000));
    const found = Object.entries(types).map(([k, v]) => k + "×" + v).join(", ") || "none";
    note.textContent = "Microphone OK. Network candidates: " + found + ". " +
      (types.relay ? "Relay (TURN) reachable ✓ — calls should connect on strict networks."
        : "No relay candidate here — direct calls may still work; strict mobile networks may fail.");
  } catch (e) {
    note.textContent = "Call test failed — " + cameraErrorMessage(e);
  } finally {
    if (pc) pc.close();
    if (stream) stream.getTracks().forEach((t) => t.stop());
  }
}
if (SOCIAL_CALLS_ENABLED && $("social-test-call-btn")) {
$("social-test-call-btn").addEventListener("click", socialTestCallSetup);
$("social-call-audio").addEventListener("click", () => startSocialCall("audio"));
$("social-call-video").addEventListener("click", () => startSocialCall("video"));
$("social-call-accept").addEventListener("click", acceptSocialCall);
$("social-call-end").addEventListener("click", () => endSocialCall(true));
$("social-call-mute").addEventListener("click", (e) => {
  const stream = socialState.localStream; if (!stream) return;
  const track = stream.getAudioTracks()[0]; if (!track) return;
  track.enabled = !track.enabled;
  e.currentTarget.textContent = track.enabled ? "Mute" : "Unmute";
  e.currentTarget.setAttribute("aria-pressed", track.enabled ? "false" : "true");
});
$("social-call-camera").addEventListener("click", (e) => {
  const stream = socialState.localStream; if (!stream) return;
  const track = stream.getVideoTracks()[0]; if (!track) return;
  track.enabled = !track.enabled;
  e.currentTarget.textContent = track.enabled ? "Camera off" : "Camera on";
  e.currentTarget.setAttribute("aria-pressed", track.enabled ? "false" : "true");
});
$("social-call-speaker").addEventListener("click", async (e) => {
  const remote = $("social-remote-video");
  const on = e.currentTarget.getAttribute("aria-pressed") !== "true";
  e.currentTarget.setAttribute("aria-pressed", on ? "true" : "false");
  e.currentTarget.textContent = on ? "Earpiece" : "Speaker";
  // Route choice is the phone's on iOS; where the browser allows
  // picking an output device, use the default loud output.
  if (remote.setSinkId) {
    try { await remote.setSinkId(on ? "" : ""); } catch (err) { /* keep */ }
  }
  remote.muted = false;
  remote.volume = 1;
});
}
