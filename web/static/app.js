// Curb Pay phone client: GPS DataSF meters, camera photo & video frame sign reading,
// client-side Gmail car-profile pull (in-memory OAuth token only), and ANY parking website.
import { initializeApp } from "https://www.gstatic.com/firebasejs/13.5.1/firebase-app.js";
import {
  getAuth,
  GoogleAuthProvider,
  onAuthStateChanged,
  signInWithPopup,
  signOut,
} from "https://www.gstatic.com/firebasejs/13.5.1/firebase-auth.js";

if (location.hostname === "127.0.0.1") {
  location.replace(location.href.replace("127.0.0.1", "localhost"));
}

const $ = (id) => document.getElementById(id);
const STORE = {
  theme: "curbpay.theme",
  geminiKey: "curbpay.geminiKey",
  car: "curbpay.car",
};
const GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly";

let auth = null;
let googleClientId = "";
let serverGeminiConfigured = false;
let durationMinutes = 60;
let lastCoords = null;
let currentState = null; // { provider_name, zone_id, rate_text, rules, warning, confidence, cap, portal, actuate_command, sf }
let gmailToken = null; // in-memory ONLY per workspace security rules
let gmailTokenExp = 0;

// ---------- theme ----------
function currentTheme() {
  const explicit = document.documentElement.getAttribute("data-theme");
  if (explicit === "dark" || explicit === "light") return explicit;
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function applyTheme(theme) {
  if (theme === "dark" || theme === "light") document.documentElement.setAttribute("data-theme", theme);
  const next = currentTheme() === "dark" ? "Light" : "Dark";
  $("theme-toggle").textContent = next;
  $("theme-toggle").setAttribute("aria-label", `Switch to ${next.toLowerCase()} theme`);
}

function toggleTheme() {
  const next = currentTheme() === "dark" ? "light" : "dark";
  localStorage.setItem(STORE.theme, next);
  applyTheme(next);
}

// ---------- helpers ----------
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children) if (c !== null && c !== undefined) node.append(c);
  return node;
}

function arrowSvg() {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("width", "14");
  svg.setAttribute("height", "14");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2.1");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  const p = document.createElementNS(ns, "path");
  p.setAttribute("d", "M7 17L17 7M9 7h8v8");
  svg.append(p);
  return svg;
}

function safeHttps(url) {
  return typeof url === "string" && /^https:\/\//.test(url) ? url : null;
}

function showAlert(msg) {
  const box = $("alert");
  box.textContent = msg;
  box.hidden = !msg;
  if (msg) box.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function setStatus(msg) {
  const box = $("status-note");
  box.textContent = msg;
  box.hidden = !msg;
}

async function copyText(text, btn, doneLabel = "Copied") {
  try {
    await navigator.clipboard.writeText(text);
    const prev = btn.textContent;
    btn.textContent = doneLabel;
    setTimeout(() => { btn.textContent = prev; }, 1400);
  } catch {
    showAlert("Couldn't copy automatically. Long-press to copy.");
  }
}

// ---------- car profile (localStorage only) ----------
function loadCar() {
  try {
    const parsed = JSON.parse(localStorage.getItem(STORE.car) || "{}");
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function renderCarStrip() {
  const car = loadCar();
  if (car.plate) {
    const parts = [car.state, car.plate].filter(Boolean).join(" \u00b7 ");
    $("car-summary").textContent = car.vehicle ? `${parts} (${car.vehicle})` : parts;
  } else {
    $("car-summary").textContent = "No plate saved";
  }
}

// ---------- Gmail read-only car extraction (runs 100% client-side) ----------
function extractCarFromTexts(texts) {
  const plateRe = /(?:license\s*plate|plate(?:\s*(?:no|num|number|#))?|vehicle\s*plate|tag(?:\s*#)?)\s*[:#=\-]?\s*([A-Z0-9]{4,8})\b/gi;
  const stateRe = /\b(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)\b/g;
  const vehicleRe = /\b(20\d{2}|199\d)\s+([A-Z][a-zA-Z]{2,15})\s+([A-Z0-9][a-zA-Z0-9\-]{1,18})\b/;
  const stop = new Set(["NUMBER", "STATE", "INFO", "DETAILS", "CARD", "VISA", "AMEX", "YOUR", "NONE", "AUTO", "TOTAL", "ORDER", "ZONE"]);
  const counts = {};
  let bestState = "";
  let vehicle = "";

  for (const text of texts) {
    let m;
    while ((m = plateRe.exec(text)) !== null) {
      const cand = m[1].toUpperCase();
      if (stop.has(cand) || !/\d/.test(cand)) continue;
      counts[cand] = (counts[cand] || 0) + 1;
      if (!bestState) {
        const win = text.slice(Math.max(0, m.index - 20), m.index + m[0].length + 20).toUpperCase();
        const sm = win.match(stateRe);
        if (sm) bestState = sm[0];
      }
    }
    if (!vehicle) {
      const vm = text.match(vehicleRe);
      if (vm) vehicle = `${vm[1]} ${vm[2]} ${vm[3]}`;
    }
  }
  const plate = Object.entries(counts).sort((a, b) => b[1] - a[1])[0]?.[0] || "";
  return { plate, state: bestState || "CA", vehicle };
}

function getGmailToken() {
  if (gmailToken && Date.now() < gmailTokenExp) return Promise.resolve(gmailToken);
  if (!googleClientId || !window.google?.accounts?.oauth2) {
    return Promise.reject(new Error("Gmail pull needs GOOGLE_CLIENT_ID configured."));
  }
  return new Promise((resolve, reject) => {
    const client = window.google.accounts.oauth2.initTokenClient({
      client_id: googleClientId,
      scope: GMAIL_SCOPE,
      callback: (resp) => {
        if (resp.error || !resp.access_token) return reject(new Error(resp.error || "Gmail permission denied."));
        gmailToken = resp.access_token;
        gmailTokenExp = Date.now() + ((Number(resp.expires_in) || 3600) - 300) * 1000;
        resolve(gmailToken);
      },
    });
    client.requestAccessToken({ prompt: "" });
  });
}

async function pullCarFromGmail() {
  showAlert("");
  setStatus("Checking Gmail for your plate (read-only)\u2026");
  try {
    const token = await getGmailToken();
    const q = encodeURIComponent('"license plate" OR "registration" OR "FastTrak" OR "ParkMobile" OR "HotSpot" OR "DMV"');
    const listResp = await fetch(`https://gmail.googleapis.com/gmail/v1/users/me/messages?maxResults=10&q=${q}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (listResp.status === 401) {
      gmailToken = null;
      throw new Error("Gmail sign-in expired. Tap Pull Gmail again.");
    }
    const listData = await listResp.json();
    const ids = (listData.messages || []).slice(0, 8).map((m) => m.id);
    const texts = [];
    for (const id of ids) {
      const r = await fetch(`https://gmail.googleapis.com/gmail/v1/users/me/messages/${encodeURIComponent(id)}?format=metadata&metadataHeaders=Subject`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!r.ok) continue;
      const d = await r.json();
      const subj = (d.payload?.headers || []).find((h) => h.name === "Subject")?.value || "";
      texts.push(`${subj}\n${d.snippet || ""}`);
    }
    const found = extractCarFromTexts(texts);
    if (!found.plate) {
      setStatus("");
      openSettings();
      $("settings-error").textContent = "Couldn't spot a license plate in recent emails. Enter it once below.";
      $("settings-error").hidden = false;
      return;
    }
    localStorage.setItem(STORE.car, JSON.stringify(found));
    renderCarStrip();
    setStatus(`Found ${found.state} \u00b7 ${found.plate} from Gmail — confirm in Settings if needed.`);
  } catch (err) {
    setStatus("");
    showAlert(err.message || "Couldn't read Gmail.");
  }
}

// ---------- client-side image & video frame extraction ----------
function resizeImageToJpeg(file, maxDim = 1024) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const url = URL.createObjectURL(file);
    img.onload = () => {
      const scale = Math.min(1, maxDim / Math.max(img.width, img.height));
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(img.width * scale));
      canvas.height = Math.max(1, Math.round(img.height * scale));
      canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
      URL.revokeObjectURL(url);
      const dataUrl = canvas.toDataURL("image/jpeg", 0.82);
      resolve({ mime_type: "image/jpeg", data: dataUrl.split(",")[1] });
    };
    img.onerror = () => { URL.revokeObjectURL(url); reject(new Error("Couldn't read that photo.")); };
    img.src = url;
  });
}

function extractVideoFrames(file, count = 3, maxDim = 1024) {
  return new Promise((resolve, reject) => {
    const video = document.createElement("video");
    const url = URL.createObjectURL(file);
    video.muted = true;
    video.playsInline = true;
    video.preload = "auto";
    video.src = url;

    const cleanup = () => URL.revokeObjectURL(url);
    video.onerror = () => { cleanup(); reject(new Error("Couldn't read that video.")); };
    video.onloadedmetadata = async () => {
      const dur = video.duration;
      if (!Number.isFinite(dur) || dur <= 0) {
        cleanup();
        return reject(new Error("Video has no readable duration."));
      }
      const frames = [];
      const canvas = document.createElement("canvas");
      const scale = Math.min(1, maxDim / Math.max(video.videoWidth || 1024, video.videoHeight || 1024));
      canvas.width = Math.max(1, Math.round((video.videoWidth || 640) * scale));
      canvas.height = Math.max(1, Math.round((video.videoHeight || 480) * scale));
      const ctx = canvas.getContext("2d");

      for (let i = 0; i < count; i += 1) {
        const t = Math.min(dur - 0.05, Math.max(0.05, dur * ((i + 0.5) / count)));
        await new Promise((res) => {
          const onSeek = () => { video.removeEventListener("seeked", onSeek); res(); };
          video.addEventListener("seeked", onSeek);
          video.currentTime = t;
        });
        ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
        frames.push({ mime_type: "image/jpeg", data: canvas.toDataURL("image/jpeg", 0.8).split(",")[1] });
      }
      cleanup();
      resolve(frames);
    };
  });
}

// ---------- geolocation ----------
function getPosition() {
  return new Promise((resolve, reject) => {
    if (!navigator.geolocation) return reject(new Error("This browser can't share GPS location."));
    navigator.geolocation.getCurrentPosition(
      (pos) => resolve({ lat: pos.coords.latitude, lng: pos.coords.longitude, acc: Math.round(pos.coords.accuracy) }),
      (err) => reject(new Error(err.code === err.PERMISSION_DENIED ? "Location permission denied. Snap a sign instead." : "Couldn't get GPS location.")),
      { enableHighAccuracy: true, timeout: 15000, maximumAge: 30000 }
    );
  });
}

async function apiPost(path, payload, extraHeaders = {}) {
  const token = await auth.currentUser.getIdToken();
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}`, ...extraHeaders },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || `Request failed (HTTP ${resp.status}).`);
  return data;
}

// ---------- flows ----------
async function detectByGps() {
  showAlert("");
  setStatus("Checking GPS for nearby meters\u2026");
  $("gps-btn").disabled = true;
  try {
    const pos = await getPosition();
    lastCoords = { lat: pos.lat, lng: pos.lng };
    const data = await apiPost("/api/curb/meters", { lat: pos.lat, lng: pos.lng });
    const meters = data.meters || [];
    if (!data.in_sf) {
      setStatus("");
      showAlert("Outside San Francisco — GPS meter database covers SF only. Tap Snap sign or Video sweep for any parking site anywhere.");
      return;
    }
    const first = meters[0];
    setStatus(meters.length ? `GPS \u00b1${pos.acc} m \u00b7 ${meters.length} active SF meter${meters.length === 1 ? "" : "s"} nearby` : "No active SF meters found right next to GPS.");
    currentState = {
      provider_name: first ? `${first.jurisdiction} curb meter` : "SFMTA Meter",
      zone_id: first ? first.zone_digits : "",
      address: first ? first.street_address : "",
      cap: first ? first.cap : null,
      portal: data.portal,
      actuate_command: data.actuate_command,
      sf: data,
      rules: [],
      warning: first?.cap?.warning || "",
      cross_check_warning: null,
    };
    renderResults();
  } catch (err) {
    setStatus("");
    showAlert(err.message || "Couldn't detect nearby curb.");
  } finally {
    $("gps-btn").disabled = false;
  }
}

async function handleMediaUpload(files, isVideo) {
  const file = files && files[0];
  if (!file) return;
  showAlert("");
  const localKey = localStorage.getItem(STORE.geminiKey) || "";
  if (!localKey && !serverGeminiConfigured) {
    openSettings();
    $("settings-error").textContent = "Paste a free Gemini API key to read parking signs and videos.";
    $("settings-error").hidden = false;
    return;
  }
  setStatus(isVideo ? "Pulling 3 frames from video & reading sign\u2026" : "Reading parking sign\u2026");
  try {
    const images = isVideo ? await extractVideoFrames(file, 3) : [await resizeImageToJpeg(file)];
    let coords = lastCoords;
    if (!coords) {
      try {
        const p = await getPosition();
        coords = { lat: p.lat, lng: p.lng };
        lastCoords = coords;
      } catch { /* GPS is optional for sign reading */ }
    }
    const headers = localKey ? { "X-Gemini-Key": localKey } : {};
    const data = await apiPost("/api/curb/parse", { images, lat: coords?.lat, lng: coords?.lng, minutes: durationMinutes }, headers);
    const sign = data.sign || {};
    currentState = {
      provider_name: sign.provider_name || "Parking operator",
      zone_id: sign.zone_id || (data.sf?.meters?.[0]?.zone_digits || ""),
      rate_text: sign.rate_text || "",
      confidence: sign.confidence || "",
      rules: sign.rules || [],
      warning: sign.warning || "",
      notes: sign.notes || "",
      cross_check_warning: data.cross_check_warning || null,
      portal: data.portal,
      actuate_command: data.actuate_command,
      sf: data.sf || { in_sf: false, meters: [] },
      frames_used: sign.frames_used || 1,
    };
    setStatus(isVideo ? `Read ${sign.frames_used} video frames` : "Sign read complete");
    renderResults();
  } catch (err) {
    setStatus("");
    showAlert(err.message || "Couldn't read that sign.");
  }
}

async function handleManual(event) {
  event.preventDefault();
  showAlert("");
  const provider_url = $("manual-url").value.trim();
  const provider_name = $("manual-provider").value.trim();
  const zone_id = $("manual-zone").value.trim();
  if (!provider_url && !provider_name && !zone_id) {
    return showAlert("Enter a parking website, operator name, or zone ID.");
  }
  try {
    const data = await apiPost("/api/curb/resolve", {
      provider_url,
      provider_name,
      zone_id,
      minutes: durationMinutes,
      in_sf: Boolean(currentState?.sf?.in_sf),
    });
    currentState = {
      provider_name: provider_name || (provider_url ? "Parking site" : "Parking payment"),
      zone_id: data.zone_id || "",
      portal: data.portal,
      actuate_command: data.actuate_command,
      sf: currentState?.sf || { in_sf: false, meters: [] },
      rules: [],
    };
    renderResults();
  } catch (err) {
    showAlert(err.message || "Couldn't prepare checkout links.");
  }
}

// ---------- rendering ----------
function selectSfMeter(meter) {
  currentState.zone_id = meter.zone_digits;
  currentState.address = meter.street_address;
  currentState.cap = meter.cap;
  currentState.warning = meter.cap?.warning || "";
  currentState.cross_check_warning = null;
  const primary = currentState.portal?.primary_url || "https://hotspotparking.io/";
  currentState.actuate_command = `python3 -m agent.tools.park_actuate --url "${primary}" --zone "${meter.zone_digits}" --minutes ${durationMinutes}`;
  renderResults();
}

function renderResults() {
  const s = currentState;
  const out = $("results");
  out.replaceChildren();
  if (!s) { out.hidden = true; return; }

  const stack = el("div", { class: "results-stack" });
  const card = el("div", { class: "result-card" });

  const head = el(
    "div",
    { class: "zone-head" },
    el("div", {},
      el("p", { class: "eyebrow" }, s.address ? s.address : (s.confidence ? `${s.confidence} confidence` : "Ready to pay")),
      el("h2", { class: "zone-provider" }, s.provider_name || "Parking")),
    s.rate_text ? el("span", { class: "zone-rate" }, s.rate_text) : null
  );
  card.append(head);

  if (s.zone_id) {
    const copyZoneBtn = el("button", { class: "header-chip", type: "button" }, "Copy");
    copyZoneBtn.addEventListener("click", () => copyText(s.zone_id, copyZoneBtn));
    card.append(
      el("div", { class: "zone-box" },
        el("div", {}, el("span", { class: "zone-id-label" }, "Zone / Meter ID"), el("span", { class: "zone-id-val" }, s.zone_id)),
        copyZoneBtn)
    );
  }

  const car = loadCar();
  if (car.plate) {
    const plateLabel = `${car.state ? `${car.state} ` : ""}${car.plate}`;
    const copyPlateBtn = el("button", { class: "header-chip", type: "button" }, `Copy plate: ${plateLabel}`);
    copyPlateBtn.addEventListener("click", () => copyText(car.plate, copyPlateBtn, "Plate copied"));
    card.append(el("div", { class: "copy-pair" }, copyPlateBtn));
  }

  const links = (s.portal && s.portal.links) || [];
  if (links.length) {
    const wrap = el("div", { class: "portal-links" });
    links.forEach((lk, i) => {
      const href = safeHttps(lk.url);
      if (!href) return;
      wrap.append(
        el("a", { class: i === 0 ? "btn-maps" : "btn-secondary", href, target: "_blank", rel: "noopener" }, `Open ${lk.label}`, arrowSvg())
      );
    });
    card.append(wrap);
  }

  if (s.warning) {
    const cls = s.cap?.level === "bad" ? "danger-strip" : "notice-strip";
    card.append(el("div", { class: cls, role: "status" }, s.warning));
  }
  if (s.cross_check_warning) {
    card.append(el("div", { class: "notice-strip", role: "status" }, s.cross_check_warning));
  }
  if ((s.rules || []).length) {
    card.append(el("ul", { class: "rule-list" }, ...s.rules.map((r) => el("li", {}, `\u2022 ${r}`))));
  }
  if (s.notes) {
    card.append(el("p", { class: "dialog-note" }, s.notes));
  }

  if (s.actuate_command) {
    const copyCmdBtn = el("button", { class: "header-chip", type: "button" }, "Copy");
    copyCmdBtn.addEventListener("click", () => copyText(s.actuate_command, copyCmdBtn));
    card.append(
      el("div", { class: "actuate-box" },
        el("span", { class: "meta-label" }, "Local browser actuation (stops before Pay)"),
        el("div", { class: "copy-row" }, el("code", { class: "cmd-code" }, s.actuate_command), copyCmdBtn))
    );
  }

  stack.append(card);

  const sfMeters = s.sf?.meters || [];
  if (sfMeters.length) {
    const list = el("ul", { class: "meter-list" });
    for (const m of sfMeters) {
      const selected = s.zone_id && m.zone_digits === s.zone_id.replace(/\D/g, "");
      const btn = el(
        "button",
        { class: `meter-btn${selected ? " is-selected" : ""}`, type: "button" },
        el("div", {},
          el("div", { class: "meter-id" }, m.post_id),
          el("div", { class: "meter-addr" }, m.street_address)),
        el("div", { class: "meter-right" },
          el("span", { class: "meter-dist" }, `${m.distance_meters} m`),
          el("span", { class: `cap-pill ${m.cap.level}` }, m.cap.label))
      );
      btn.addEventListener("click", () => selectSfMeter(m));
      list.append(el("li", {}, btn));
    }
    stack.append(
      el("div", { class: "meters-sheet" },
        el("div", { class: "meters-head" },
          el("span", { class: "meta-label" }, "Nearest SF meters"),
          el("span", { class: "meta-label" }, "Tap to switch")),
        list)
    );
    stack.append(el("p", { class: "attribution" }, "Source: DataSF Parking Meters"));
  }

  out.append(stack);
  out.hidden = false;
  out.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

// ---------- settings ----------
function openSettings() {
  const car = loadCar();
  $("set-plate").value = car.plate || "";
  $("set-state").value = car.state || "CA";
  $("set-vehicle").value = car.vehicle || "";
  $("set-gemini").value = localStorage.getItem(STORE.geminiKey) || "";
  $("auto-url").textContent = `${location.origin}/?auto=1`;
  $("settings-error").hidden = true;
  $("settings-error").textContent = "";
  $("settings").showModal();
}

function saveSettings() {
  const errBox = $("settings-error");
  const key = $("set-gemini").value.trim();
  if (key && !/^[A-Za-z0-9_\-]{20,120}$/.test(key)) {
    errBox.textContent = "That doesn't look like a valid Gemini API key.";
    errBox.hidden = false;
    return;
  }
  if (key) localStorage.setItem(STORE.geminiKey, key);
  else localStorage.removeItem(STORE.geminiKey);

  const plate = $("set-plate").value.trim().toUpperCase();
  const state = $("set-state").value.trim().toUpperCase() || "CA";
  const vehicle = $("set-vehicle").value.trim();
  if (plate || vehicle) localStorage.setItem(STORE.car, JSON.stringify({ plate, state, vehicle }));
  else localStorage.removeItem(STORE.car);

  renderCarStrip();
  errBox.hidden = true;
  $("settings").close();
}

// ---------- auth & boot ----------
function inIframe() {
  try { return window.self !== window.top; } catch { return true; }
}

function renderSignedOut() {
  $("signin-view").hidden = false;
  $("app-view").hidden = true;
  $("settings-btn").hidden = true;
  $("signout-btn").hidden = true;
  $("open-browser").hidden = !inIframe();
}

function renderSignedIn() {
  $("signin-view").hidden = true;
  $("app-view").hidden = false;
  $("settings-btn").hidden = false;
  $("signout-btn").hidden = false;
  $("gmail-car-btn").hidden = !googleClientId;
  renderCarStrip();

  // Proactive Shortcut hook: opening /?auto=1 (e.g., on CarPlay disconnect) runs GPS immediately.
  if (new URLSearchParams(location.search).get("auto") === "1" && !currentState) {
    history.replaceState({}, "", location.pathname);
    detectByGps();
  }
}

async function signIn() {
  showAlert("");
  try {
    await signInWithPopup(auth, new GoogleAuthProvider());
  } catch (err) {
    const code = err?.code || "";
    if (code === "auth/popup-closed-by-user" || code === "auth/cancelled-popup-request") return;
    $("open-browser").hidden = false;
    showAlert(
      code === "auth/popup-blocked"
        ? "Your browser blocked the sign-in window. Allow pop-ups, or use “Open in browser to sign in”."
        : `Sign-in didn't work (${code || "unknown error"}). Try “Open in browser to sign in”.`
    );
  }
}

async function boot() {
  applyTheme(localStorage.getItem(STORE.theme));
  $("theme-toggle").addEventListener("click", toggleTheme);
  $("signin-btn").addEventListener("click", signIn);
  $("signout-btn").addEventListener("click", () => {
    gmailToken = null;
    gmailTokenExp = 0;
    signOut(auth);
  });
  $("settings-btn").addEventListener("click", openSettings);
  $("edit-car-btn").addEventListener("click", openSettings);
  $("gmail-car-btn").addEventListener("click", pullCarFromGmail);
  $("save-settings").addEventListener("click", saveSettings);
  $("clear-gemini").addEventListener("click", () => {
    localStorage.removeItem(STORE.geminiKey);
    $("set-gemini").value = "";
  });
  $("copy-auto-url").addEventListener("click", () => copyText(`${location.origin}/?auto=1`, $("copy-auto-url")));

  $("gps-btn").addEventListener("click", detectByGps);
  $("photo-input").addEventListener("change", (e) => handleMediaUpload(e.target.files, false));
  $("video-input").addEventListener("change", (e) => handleMediaUpload(e.target.files, true));
  $("manual-form").addEventListener("submit", handleManual);

  for (const chip of document.querySelectorAll("#duration-picks .pick-chip")) {
    chip.addEventListener("click", () => {
      durationMinutes = Number(chip.dataset.min);
      for (const c of document.querySelectorAll("#duration-picks .pick-chip")) {
        c.setAttribute("aria-pressed", String(Number(c.dataset.min) === durationMinutes));
      }
      if (currentState?.actuate_command) {
        currentState.actuate_command = currentState.actuate_command.replace(/--minutes \d+/, `--minutes ${durationMinutes}`);
        renderResults();
      }
    });
  }

  try {
    const resp = await fetch("/api/config");
    const cfg = await resp.json();
    if (!cfg.firebase?.apiKey) throw new Error("missing config");
    googleClientId = cfg.googleClientId || "";
    serverGeminiConfigured = Boolean(cfg.serverGeminiConfigured);
    auth = getAuth(initializeApp(cfg.firebase));
  } catch {
    showAlert("The app isn't configured for sign-in yet.");
    return;
  }
  onAuthStateChanged(auth, (user) => (user ? renderSignedIn() : renderSignedOut()));
}

boot();
