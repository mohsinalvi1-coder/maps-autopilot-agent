// Park Ahead client. All destination, drive ETA, garage, and walk-time data comes from /api/parking.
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
const MAX_RECENTS = 3;
const STORE = {
  theme: "parkahead.theme",
  dest: "parkahead.destination",
  recents: "parkahead.recentDestinations",
};

let auth = null;
let originCoords = null; // set only after an explicit tap on the location button
let mode = "leave_now";
let durationMinutes = 180;

// ---------- theme ----------
function currentTheme() {
  const explicit = document.documentElement.getAttribute("data-theme");
  if (explicit === "dark" || explicit === "light") return explicit;
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function applyTheme(theme) {
  if (theme === "dark" || theme === "light") {
    document.documentElement.setAttribute("data-theme", theme);
  }
  const next = currentTheme() === "dark" ? "Light" : "Dark";
  $("theme-toggle").textContent = next;
  $("theme-toggle").setAttribute("aria-label", `Switch to ${next.toLowerCase()} theme`);
}

function toggleTheme() {
  const next = currentTheme() === "dark" ? "light" : "dark";
  localStorage.setItem(STORE.theme, next);
  applyTheme(next);
}

// ---------- DOM helpers ----------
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
  svg.setAttribute("width", "13");
  svg.setAttribute("height", "13");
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

function defaultArrivalLocal() {
  const d = new Date(Date.now() + 60 * 60 * 1000);
  d.setMinutes(Math.ceil(d.getMinutes() / 30) * 30, 0, 0);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function durationLabel(mins) {
  if (mins >= 720) return "All day";
  return `${mins / 60} hr`;
}

// ---------- sign-in ----------
function inIframe() {
  try { return window.self !== window.top; } catch { return true; }
}

function renderSignedOut() {
  $("signin-view").hidden = false;
  $("parking-form").hidden = true;
  $("summary-bar").hidden = true;
  $("results").hidden = true;
  $("signout-btn").hidden = true;
  $("open-browser").hidden = !inIframe();
}

function renderSignedIn() {
  $("signin-view").hidden = true;
  $("signout-btn").hidden = false;
  if ($("results").hidden) {
    $("parking-form").hidden = false;
    $("summary-bar").hidden = true;
  } else {
    $("parking-form").hidden = true;
    $("summary-bar").hidden = false;
  }
}

async function signIn() {
  showAlert("");
  try {
    await signInWithPopup(auth, new GoogleAuthProvider());
  } catch (err) {
    const code = err && err.code ? err.code : "";
    if (code === "auth/popup-closed-by-user" || code === "auth/cancelled-popup-request") return;
    $("open-browser").hidden = false;
    showAlert(
      code === "auth/popup-blocked"
        ? "Your browser blocked the sign-in window. Allow pop-ups, or use “Open in browser to sign in”."
        : `Sign-in didn't work (${code || "unknown error"}). Try “Open in browser to sign in”.`
    );
  }
}

// ---------- recent destinations ----------
function loadRecents() {
  try {
    const arr = JSON.parse(localStorage.getItem(STORE.recents) || "[]");
    return Array.isArray(arr) ? arr.filter((s) => typeof s === "string" && s.trim()).slice(0, MAX_RECENTS) : [];
  } catch {
    return [];
  }
}

function saveRecent(dest) {
  const clean = dest.trim();
  if (!clean) return;
  const list = [clean, ...loadRecents().filter((d) => d.toLowerCase() !== clean.toLowerCase())].slice(0, MAX_RECENTS);
  localStorage.setItem(STORE.recents, JSON.stringify(list));
  localStorage.setItem(STORE.dest, clean);
  renderRecents();
}

function renderRecents() {
  const list = loadRecents();
  const container = $("recent-list");
  container.replaceChildren();
  if (!list.length) {
    $("recent-row").hidden = true;
    return;
  }
  for (const dest of list) {
    const btn = el("button", { class: "recent-btn", type: "button", title: dest }, dest);
    btn.addEventListener("click", () => {
      $("destination").value = dest;
      $("destination").focus();
    });
    container.append(btn);
  }
  $("recent-row").hidden = false;
}

// ---------- mode & duration ----------
function setMode(next) {
  mode = next;
  $("mode-now").setAttribute("aria-pressed", String(next === "leave_now"));
  $("mode-arrive").setAttribute("aria-pressed", String(next === "arrive_by"));
  $("arrive-fields").hidden = next !== "arrive_by";
  if (next === "arrive_by" && !$("target-arrival").value) {
    $("target-arrival").value = defaultArrivalLocal();
  }
}

function setDuration(mins) {
  durationMinutes = mins;
  for (const chip of document.querySelectorAll("#duration-picks .pick-chip")) {
    chip.setAttribute("aria-pressed", String(Number(chip.dataset.min) === mins));
  }
}

// ---------- location ----------
function clearOriginCoords() {
  originCoords = null;
  $("locate-btn").classList.remove("is-active");
  $("origin-note").hidden = true;
  $("origin").placeholder = "From (optional, for ETA)";
}

function useMyLocation() {
  showAlert("");
  if (!navigator.geolocation) {
    showAlert("This browser can't share your location. Type a starting address instead.");
    return;
  }
  const btn = $("locate-btn");
  btn.disabled = true;
  navigator.geolocation.getCurrentPosition(
    (pos) => {
      originCoords = { lat: pos.coords.latitude, lng: pos.coords.longitude };
      $("origin").value = "";
      $("origin").placeholder = "Current location";
      $("locate-btn").classList.add("is-active");
      $("origin-note-text").textContent = `Using GPS (\u00b1${Math.round(pos.coords.accuracy)} m)`;
      $("origin-note").hidden = false;
      btn.disabled = false;
    },
    (err) => {
      btn.disabled = false;
      showAlert(
        err.code === err.PERMISSION_DENIED
          ? "Location permission was denied. Type a starting address instead."
          : "Couldn't get your location. Type a starting address instead."
      );
    },
    { enableHighAccuracy: true, timeout: 15000, maximumAge: 60000 }
  );
}

// ---------- search & render ----------
async function findParking(event) {
  event.preventDefault();
  showAlert("");
  const destination = $("destination").value.trim();
  const originText = $("origin").value.trim();
  const origin = originCoords || originText || null;
  if (!destination) return showAlert("Enter a venue or address to find parking near.");
  if (mode === "arrive_by" && !$("target-arrival").value) {
    return showAlert("Pick your target arrival date and time.");
  }

  saveRecent(destination);
  const btn = $("find-btn");
  btn.disabled = true;
  btn.textContent = "Checking traffic & garages\u2026";
  try {
    const token = await auth.currentUser.getIdToken();
    const payload = {
      destination,
      origin,
      mode,
      duration_minutes: durationMinutes,
      // Signed UTC offset in minutes (PST = -480), opposite of Date.getTimezoneOffset().
      tz_offset_minutes: -new Date().getTimezoneOffset(),
      target_arrival: mode === "arrive_by" ? $("target-arrival").value : null,
      buffer_minutes: 15,
    };
    const resp = await fetch("/api/parking", {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || `Request failed (HTTP ${resp.status}).`);
    renderResults(data);
  } catch (err) {
    showAlert(err.message || "Something went wrong. Try again.");
  } finally {
    btn.disabled = false;
    btn.textContent = "Find parking";
  }
}

function garageItem(g) {
  const pwUrl = safeHttps(g.parkwhiz_url);
  const shUrl = safeHttps(g.spothero_url);
  const driveUrl = safeHttps(g.drive_url);
  const mapsUrl = safeHttps(g.maps_uri);

  const metaParts = [];
  if (g.open_now === true) metaParts.push(el("span", { class: "status-pill open" }, "Open now"));
  else if (g.open_now === false) metaParts.push(el("span", { class: "status-pill closed" }, "Closed now"));
  if (g.rating != null) {
    const count = g.rating_count ? ` (${Number(g.rating_count).toLocaleString()})` : "";
    metaParts.push(el("span", { class: "rating-text" }, `${Number(g.rating).toFixed(1)} \u2605${count}`));
  }

  const actions = [];
  if (pwUrl) actions.push(el("a", { class: "action-link primary-link", href: pwUrl, target: "_blank", rel: "noopener" }, "ParkWhiz", arrowSvg()));
  if (shUrl) actions.push(el("a", { class: "action-link primary-link", href: shUrl, target: "_blank", rel: "noopener" }, "SpotHero", arrowSvg()));
  if (driveUrl) actions.push(el("a", { class: "action-link", href: driveUrl, target: "_blank", rel: "noopener" }, "Drive", arrowSvg()));
  if (mapsUrl) actions.push(el("a", { class: "action-link", href: mapsUrl, target: "_blank", rel: "noopener" }, "Place", arrowSvg()));

  return el(
    "li",
    { class: "garage-row" },
    el(
      "div",
      { class: "garage-top" },
      el(
        "div",
        { class: "garage-id" },
        el("span", { class: "p-badge", "aria-hidden": "true" }, "P"),
        el("div", {}, el("h3", { class: "garage-name" }, g.name), el("p", { class: "garage-addr" }, g.address))
      ),
      el(
        "div",
        { class: "walk-col" },
        el("span", { class: "walk-min" }, `${g.walk_estimated ? "~" : ""}${g.walk_minutes} min`),
        el("span", { class: "walk-sub" }, `walk \u00b7 ${g.walk_miles} mi`)
      )
    ),
    metaParts.length ? el("div", { class: "garage-meta" }, ...metaParts) : null,
    actions.length ? el("div", { class: "garage-actions" }, ...actions) : null
  );
}

function renderResults(data) {
  const dest = data.destination || {};
  const win = data.window || {};
  const drive = data.drive;
  const garages = data.garages || [];

  $("summary-bar-dest").textContent = dest.name || "Destination";
  $("summary-bar-meta").textContent = `${durationLabel(win.duration_minutes || durationMinutes)} \u00b7 ${win.short_display || ""}`;
  $("summary-bar").hidden = false;
  $("parking-form").hidden = true;

  let timingText = "";
  let late = false;
  if (drive) {
    if (data.mode === "arrive_by" && drive.leave_by_time) {
      if (drive.leave_by_past) {
        timingText = `Leave now (${drive.minutes} min drive \u00b7 ${drive.miles} mi) \u2014 past target buffer`;
        late = true;
      } else {
        timingText = `Leave by ${drive.leave_by_time} \u00b7 ${drive.minutes} min drive \u00b7 ${drive.miles} mi`;
      }
    } else if (drive.eta_display) {
      timingText = `Leave now \u00b7 ${drive.minutes} min drive (${drive.miles} mi) \u00b7 arrive ~${drive.eta_display}`;
    }
  } else {
    timingText = `${durationLabel(win.duration_minutes || durationMinutes)} window \u00b7 add starting point for live ETA`;
  }

  const pwHref = safeHttps(data.links && data.links.parkwhiz);
  const shHref = safeHttps(data.links && data.links.spothero);

  const stack = el("div", { class: "results-stack" });
  stack.append(
    el(
      "div",
      { class: "window-result" },
      el("p", { class: "eyebrow" }, "Booking window"),
      el("h2", { class: "window-headline" }, win.display || ""),
      el("p", { class: `window-meta${late ? " is-late" : ""}` }, timingText),
      el(
        "div",
        { class: "cta-pair" },
        pwHref ? el("a", { class: "btn-maps", href: pwHref, target: "_blank", rel: "noopener" }, "ParkWhiz", arrowSvg()) : null,
        shHref ? el("a", { class: "btn-secondary", href: shHref, target: "_blank", rel: "noopener" }, "SpotHero", arrowSvg()) : null
      ),
      el("p", { class: "honest-note" }, "Live prices and open spots load directly on ParkWhiz and SpotHero.")
    )
  );

  if ((data.warnings || []).length) {
    stack.append(el("div", { class: "notice-strip", role: "status" }, ...data.warnings.map((w) => el("p", {}, w))));
  }

  if (garages.length) {
    stack.append(
      el(
        "div",
        { class: "garages-sheet" },
        el(
          "div",
          { class: "garages-head" },
          el("span", { class: "meta-label" }, "Nearby car garages"),
          el("span", { class: "meta-label" }, `${garages.length} by walk`)
        ),
        el("ol", { class: "garage-list" }, ...garages.map(garageItem))
      )
    );
  } else {
    stack.append(
      el("div", { class: "notice-strip", role: "status" }, el("p", {}, "No car garages found within 1 km. Try the ParkWhiz or SpotHero links above."))
    );
  }

  stack.append(el("p", { class: "attribution" }, "Google Maps"));
  const out = $("results");
  out.replaceChildren(stack);
  out.hidden = false;
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function editSearch() {
  $("parking-form").hidden = false;
  $("summary-bar").hidden = true;
}

// ---------- boot ----------
async function boot() {
  applyTheme(localStorage.getItem(STORE.theme));
  $("theme-toggle").addEventListener("click", toggleTheme);
  $("signin-btn").addEventListener("click", signIn);
  $("signout-btn").addEventListener("click", () => signOut(auth));

  $("locate-btn").addEventListener("click", useMyLocation);
  $("clear-origin-btn").addEventListener("click", clearOriginCoords);
  $("origin").addEventListener("input", () => {
    if ($("origin").value.trim()) clearOriginCoords();
  });

  $("mode-now").addEventListener("click", () => setMode("leave_now"));
  $("mode-arrive").addEventListener("click", () => setMode("arrive_by"));
  for (const chip of document.querySelectorAll("#duration-picks .pick-chip")) {
    chip.addEventListener("click", () => setDuration(Number(chip.dataset.min)));
  }

  $("edit-btn").addEventListener("click", editSearch);
  $("parking-form").addEventListener("submit", findParking);

  $("destination").value = localStorage.getItem(STORE.dest) || "";
  renderRecents();

  try {
    const resp = await fetch("/api/config");
    const { firebase } = await resp.json();
    if (!firebase || !firebase.apiKey) throw new Error("missing config");
    auth = getAuth(initializeApp(firebase));
  } catch {
    showAlert("The app isn't configured for sign-in yet.");
    return;
  }
  onAuthStateChanged(auth, (user) => (user ? renderSignedIn() : renderSignedOut()));
}

boot();
