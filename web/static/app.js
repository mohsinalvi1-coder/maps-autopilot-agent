// Errand Run client. All route, place, parking, and stock data comes from /api/plan.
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
const MAX_ERRANDS = 5;
const MAX_RECENTS = 3;
const STORE = {
  theme: "errandrun.theme",
  dest: "errandrun.destination",
  recents: "errandrun.recentDestinations",
  bbKey: "errandrun.bestbuyKey",
};

let auth = null;
let originCoords = null; // set only after an explicit tap on the location button
const selectedQuick = new Set();
let customErrands = [];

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
  for (const c of children) {
    if (c !== null && c !== undefined) node.append(c);
  }
  return node;
}

function externalArrowSvg() {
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
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", "M7 17L17 7M9 7h8v8");
  svg.append(path);
  return svg;
}

function safeHttps(url) {
  return typeof url === "string" && /^https:\/\//.test(url) ? url : null;
}

function showAlert(message) {
  const box = $("alert");
  box.textContent = message;
  box.hidden = !message;
  if (message) box.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

// ---------- sign-in ----------
function inIframe() {
  try { return window.self !== window.top; } catch { return true; }
}

function renderSignedOut() {
  $("signin-view").hidden = false;
  $("plan-form").hidden = true;
  $("route-bar").hidden = true;
  $("results").hidden = true;
  $("settings-btn").hidden = true;
  $("signout-btn").hidden = true;
  $("open-browser").hidden = !inIframe();
}

function renderSignedIn() {
  $("signin-view").hidden = true;
  $("settings-btn").hidden = false;
  $("signout-btn").hidden = false;
  if ($("results").hidden) {
    $("plan-form").hidden = false;
    $("route-bar").hidden = true;
  } else {
    $("plan-form").hidden = true;
    $("route-bar").hidden = false;
  }
  updateKeyStatus();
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
    const parsed = JSON.parse(localStorage.getItem(STORE.recents) || "[]");
    return Array.isArray(parsed) ? parsed.filter((s) => typeof s === "string" && s.trim()).slice(0, MAX_RECENTS) : [];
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
  const row = $("recent-row");
  const container = $("recent-list");
  container.replaceChildren();
  if (!list.length) {
    row.hidden = true;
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
  row.hidden = false;
}

// ---------- focused errand picker ----------
function hasBestBuySelection() {
  return $("bb-enabled").checked && $("bb-query").value.trim().length > 0;
}

function totalErrandCount() {
  return selectedQuick.size + customErrands.length + (hasBestBuySelection() ? 1 : 0);
}

function buildErrandsPayload() {
  const list = [];
  for (const q of selectedQuick) list.push({ query: q, bestbuy: false });
  for (const q of customErrands) list.push({ query: q, bestbuy: false });
  if ($("bb-enabled").checked) {
    const item = $("bb-query").value.trim();
    if (item) list.push({ query: item, bestbuy: true });
  }
  return list.slice(0, MAX_ERRANDS);
}

function syncPickerUI() {
  const count = totalErrandCount();
  const atCap = count >= MAX_ERRANDS;
  $("errand-count").textContent = `${Math.min(count, MAX_ERRANDS)} / ${MAX_ERRANDS}`;

  for (const chip of document.querySelectorAll("#quick-picks .pick-chip")) {
    const q = chip.dataset.query;
    const on = selectedQuick.has(q);
    chip.setAttribute("aria-pressed", String(on));
    chip.disabled = !on && atCap;
  }

  const customWrap = $("custom-chips");
  customWrap.replaceChildren();
  for (const q of customErrands) {
    const removeBtn = el("button", { type: "button", "aria-label": `Remove ${q}` }, "\u00d7");
    removeBtn.addEventListener("click", () => {
      customErrands = customErrands.filter((item) => item !== q);
      syncPickerUI();
    });
    customWrap.append(el("span", { class: "custom-chip" }, q, removeBtn));
  }
  customWrap.hidden = customErrands.length === 0;

  $("custom-errand").disabled = atCap;
  $("add-custom-btn").disabled = atCap;
  $("bb-fields").hidden = !$("bb-enabled").checked;
}

function addCustomErrand() {
  const input = $("custom-errand");
  const value = input.value.trim().slice(0, 80);
  if (!value) return;
  if (totalErrandCount() >= MAX_ERRANDS) {
    showAlert(`You can add up to ${MAX_ERRANDS} stops per trip.`);
    return;
  }
  const exists =
    [...selectedQuick].some((q) => q.toLowerCase() === value.toLowerCase()) ||
    customErrands.some((q) => q.toLowerCase() === value.toLowerCase());
  if (!exists) {
    customErrands.push(value);
  }
  input.value = "";
  showAlert("");
  syncPickerUI();
}

// ---------- location & route controls ----------
function setOriginCoords(coords, accuracy) {
  originCoords = coords;
  $("origin").value = "";
  $("origin").placeholder = "Current location";
  $("locate-btn").classList.add("is-active");
  $("origin-note-text").textContent = `Using GPS (\u00b1${Math.round(accuracy)} m)`;
  $("origin-note").hidden = false;
}

function clearOriginCoords() {
  originCoords = null;
  $("locate-btn").classList.remove("is-active");
  $("origin-note").hidden = true;
  $("origin").placeholder = "Choose starting point";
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
      setOriginCoords({ lat: pos.coords.latitude, lng: pos.coords.longitude }, pos.coords.accuracy);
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

function swapEndpoints() {
  const dest = $("destination").value.trim();
  if (originCoords) {
    clearOriginCoords();
    $("origin").value = dest;
    $("destination").value = "";
    $("destination").focus();
    return;
  }
  const orig = $("origin").value;
  $("origin").value = dest;
  $("destination").value = orig;
}

// ---------- planning & results ----------
function shortPlace(text) {
  if (!text) return "";
  return text.split(",")[0].trim();
}

async function plan(event) {
  event.preventDefault();
  showAlert("");
  const originText = $("origin").value.trim();
  const origin = originCoords || originText;
  const destination = $("destination").value.trim();

  if ($("custom-errand").value.trim()) addCustomErrand();

  const errands = buildErrandsPayload();
  if (!origin) return showAlert("Add a starting point, or tap the location icon.");
  if (!destination) return showAlert("Add a destination.");
  if ($("bb-enabled").checked && !$("bb-query").value.trim() && !errands.length) {
    return showAlert("Enter an item to check at Best Buy, or pick a stop above.");
  }
  if (!errands.length) return showAlert("Pick at least one stop along your route.");

  saveRecent(destination);

  const btn = $("plan-btn");
  btn.disabled = true;
  btn.textContent = "Checking route\u2026";
  try {
    const token = await auth.currentUser.getIdToken();
    const headers = { "Content-Type": "application/json", Authorization: `Bearer ${token}` };
    const bbKey = localStorage.getItem(STORE.bbKey);
    if (bbKey) headers["X-BestBuy-Key"] = bbKey;
    const resp = await fetch("/api/plan", {
      method: "POST",
      headers,
      body: JSON.stringify({ origin, destination, errands }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || `Request failed (HTTP ${resp.status}).`);
    const originLabel = originCoords ? "Current location" : shortPlace(originText);
    renderResults(data, originLabel, shortPlace(destination));
  } catch (err) {
    showAlert(err.message || "Something went wrong. Try again.");
  } finally {
    btn.disabled = false;
    btn.textContent = "Find stops";
  }
}

function stockBadge(stock) {
  const status = stock && stock.status;
  const cls = status === "in_stock" ? "ok" : status === "out_of_stock" ? "bad" : "muted";
  return el("span", { class: `stock-tag ${cls}` }, stock ? stock.label : "Stock not verified");
}

function timelineStopRow(stop, index) {
  const parking =
    stop.parking && stop.parking.known && stop.parking.labels.length
      ? el(
          "span",
          { class: "parking-line", "aria-label": "Parking options" },
          el("span", { class: "parking-badge", "aria-hidden": "true" }, "P"),
          stop.parking.labels.join(" \u00b7 ")
        )
      : el("span", { class: "parking-line" }, "No parking info listed");

  const productHref = stop.product ? safeHttps(stop.product.url) : null;
  const product = stop.product
    ? el(
        "p",
        { class: "product-line" },
        productHref
          ? el("a", { href: productHref, target: "_blank", rel: "noopener" }, stop.product.name)
          : stop.product.name,
        stop.product.price != null ? ` \u00b7 $${Number(stop.product.price).toFixed(2)}` : ""
      )
    : null;

  const mapsHref = safeHttps(stop.maps_uri);
  return el(
    "li",
    { class: "tl-row" },
    el("div", { class: "tl-gutter" }, el("span", { class: "tl-num", "aria-hidden": "true" }, String(index + 1))),
    el(
      "div",
      { class: "tl-body" },
      el(
        "div",
        { class: "stop-head" },
        el("h3", { class: "stop-name" }, stop.name),
        el("span", { class: "stop-detour" }, `+${stop.detour_minutes} min`)
      ),
      el(
        "p",
        { class: "stop-sub" },
        el("span", { class: "stop-errand" }, stop.errand),
        stop.address
      ),
      el("div", { class: "stop-details" }, stockBadge(stop.stock), parking),
      product,
      mapsHref
        ? el("a", { class: "place-link", href: mapsHref, target: "_blank", rel: "noopener" }, "View place", externalArrowSvg())
        : null
    )
  );
}

function renderResults(data, originLabel, destLabel) {
  const stops = data.stops || [];
  $("route-bar-trip").textContent = `${originLabel} \u2192 ${destLabel}`;
  $("route-bar-meta").textContent = `${stops.length} stop${stops.length === 1 ? "" : "s"} \u00b7 ${data.total.minutes} min total`;
  $("route-bar").hidden = false;
  $("plan-form").hidden = true;

  const out = $("results");
  out.replaceChildren();
  const stack = el("div", { class: "results-stack" });

  const mapsUrl = safeHttps(data.maps_url);
  stack.append(
    el(
      "div",
      { class: "summary-sheet" },
      el(
        "div",
        { class: "summary-top" },
        el("h2", { class: "summary-headline" }, stops.length ? `${stops.length} stop${stops.length === 1 ? "" : "s"} on your route` : "No stops fit"),
        stops.length ? el("span", { class: "summary-delta" }, `+${data.total.added_minutes} min`) : null
      ),
      el(
        "p",
        { class: "summary-meta" },
        `${data.total.minutes} min total \u00b7 ${data.total.miles} mi (direct ${data.base.minutes} min)`
      ),
      mapsUrl
        ? el("a", { class: "btn-maps", href: mapsUrl, target: "_blank", rel: "noopener" }, "Open in Google Maps", externalArrowSvg())
        : null
    )
  );

  if ((data.warnings || []).length) {
    stack.append(el("div", { class: "notice-strip", role: "status" }, ...data.warnings.map((w) => el("p", {}, w))));
  }

  if (stops.length) {
    const timeline = el("ol", { class: "timeline" });
    timeline.append(
      el(
        "li",
        { class: "tl-row is-start" },
        el("div", { class: "tl-gutter" }, el("span", { class: "tl-dot", "aria-hidden": "true" })),
        el("div", { class: "tl-body" }, el("div", { class: "tl-endpoint" }, el("strong", {}, "Start"), el("span", {}, originLabel)))
      )
    );
    for (let i = 0; i < stops.length; i += 1) {
      timeline.append(timelineStopRow(stops[i], i));
    }
    timeline.append(
      el(
        "li",
        { class: "tl-row is-end" },
        el("div", { class: "tl-gutter" }, el("span", { class: "tl-dot dest", "aria-hidden": "true" })),
        el("div", { class: "tl-body" }, el("div", { class: "tl-endpoint" }, el("strong", {}, "Arrive"), el("span", {}, destLabel)))
      )
    );
    stack.append(el("div", { class: "itinerary-sheet" }, timeline));
  }

  if ((data.unresolved || []).length) {
    stack.append(
      el(
        "div",
        { class: "unresolved-sheet" },
        el("h3", {}, "Couldn\u2019t fit"),
        el(
          "ul",
          { class: "unresolved-list" },
          ...data.unresolved.map((u) => el("li", {}, el("strong", {}, u.errand), ` \u2014 ${u.reason}`))
        )
      )
    );
  }

  stack.append(el("p", { class: "attribution" }, "Google Maps"));
  out.append(stack);
  out.hidden = false;
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function editRoute() {
  $("plan-form").hidden = false;
  $("route-bar").hidden = true;
  $("plan-form").scrollIntoView({ behavior: "smooth", block: "start" });
}

// ---------- settings ----------
function updateKeyStatus() {
  const hasKey = Boolean(localStorage.getItem(STORE.bbKey));
  $("bb-key-status").textContent = hasKey ? "Key saved" : "Add key";
}

function openSettings() {
  $("bb-key").value = localStorage.getItem(STORE.bbKey) || "";
  $("settings-error").hidden = true;
  $("settings-error").textContent = "";
  $("settings").showModal();
}

function saveKey() {
  const v = $("bb-key").value.trim();
  const errBox = $("settings-error");
  if (v && !/^[A-Za-z0-9]{8,64}$/.test(v)) {
    errBox.textContent = "That doesn't look like a Best Buy API key (letters and numbers only).";
    errBox.hidden = false;
    return;
  }
  errBox.hidden = true;
  if (v) localStorage.setItem(STORE.bbKey, v);
  else localStorage.removeItem(STORE.bbKey);
  updateKeyStatus();
  $("settings").close();
}

function clearKey() {
  localStorage.removeItem(STORE.bbKey);
  $("bb-key").value = "";
  $("settings-error").hidden = true;
  updateKeyStatus();
}

// ---------- boot ----------
async function boot() {
  const savedTheme = localStorage.getItem(STORE.theme);
  applyTheme(savedTheme);
  $("theme-toggle").addEventListener("click", toggleTheme);

  $("signin-btn").addEventListener("click", signIn);
  $("signout-btn").addEventListener("click", () => signOut(auth));
  $("settings-btn").addEventListener("click", openSettings);
  $("bb-key-status").addEventListener("click", openSettings);
  $("bb-save").addEventListener("click", saveKey);
  $("bb-clear").addEventListener("click", clearKey);

  $("locate-btn").addEventListener("click", useMyLocation);
  $("clear-origin-btn").addEventListener("click", clearOriginCoords);
  $("swap-btn").addEventListener("click", swapEndpoints);
  $("origin").addEventListener("input", () => {
    if ($("origin").value.trim()) clearOriginCoords();
  });

  for (const chip of document.querySelectorAll("#quick-picks .pick-chip")) {
    chip.addEventListener("click", () => {
      const q = chip.dataset.query;
      if (selectedQuick.has(q)) selectedQuick.delete(q);
      else if (totalErrandCount() < MAX_ERRANDS) selectedQuick.add(q);
      syncPickerUI();
    });
  }

  $("add-custom-btn").addEventListener("click", addCustomErrand);
  $("custom-errand").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      addCustomErrand();
    }
  });
  $("bb-enabled").addEventListener("change", () => {
    syncPickerUI();
    if ($("bb-enabled").checked) $("bb-query").focus();
  });
  $("bb-query").addEventListener("input", syncPickerUI);

  $("edit-route-btn").addEventListener("click", editRoute);
  $("plan-form").addEventListener("submit", plan);

  $("destination").value = localStorage.getItem(STORE.dest) || "";
  renderRecents();
  syncPickerUI();
  updateKeyStatus();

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
