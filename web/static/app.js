// Errand Run phone client. All data comes from the server's /api/plan (Google Maps + Best Buy).
import { initializeApp } from "https://www.gstatic.com/firebasejs/13.5.1/firebase-app.js";
import {
  getAuth,
  GoogleAuthProvider,
  onAuthStateChanged,
  signInWithPopup,
  signOut,
} from "https://www.gstatic.com/firebasejs/13.5.1/firebase-auth.js";

// Firebase Auth only authorizes "localhost", so bounce 127.0.0.1 there before anything else.
if (location.hostname === "127.0.0.1") {
  location.replace(location.href.replace("127.0.0.1", "localhost"));
}

const $ = (id) => document.getElementById(id);
const MAX_ERRANDS = 5;
const STORE = { dest: "errandrun.destination", bbKey: "errandrun.bestbuyKey" };

let auth = null;
let originCoords = null; // set only after the user taps "Use my location"

function showAlert(message) {
  const box = $("alert");
  box.textContent = message;
  box.hidden = !message;
  if (message) box.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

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

// ---------- sign-in ----------
function inIframe() {
  try { return window.self !== window.top; } catch { return true; }
}

function renderSignedOut() {
  $("signin-view").hidden = false;
  $("plan-form").hidden = true;
  $("results").hidden = true;
  $("settings-btn").hidden = true;
  $("signout-btn").hidden = true;
  $("open-browser").hidden = !inIframe();
}

function renderSignedIn() {
  $("signin-view").hidden = true;
  $("plan-form").hidden = false;
  $("settings-btn").hidden = false;
  $("signout-btn").hidden = false;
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

// ---------- errands ----------
function addErrandRow(query = "", bestbuy = false) {
  const list = $("errands");
  if (list.children.length >= MAX_ERRANDS) return;
  const row = $("errand-row").content.firstElementChild.cloneNode(true);
  row.querySelector(".errand-query").value = query;
  row.querySelector(".errand-bb").checked = bestbuy;
  row.querySelector(".remove").addEventListener("click", () => {
    row.remove();
    if (!list.children.length) addErrandRow();
    $("add-errand").hidden = list.children.length >= MAX_ERRANDS;
  });
  list.append(row);
  $("add-errand").hidden = list.children.length >= MAX_ERRANDS;
}

function readErrands() {
  return [...document.querySelectorAll("#errands .errand")]
    .map((row) => ({
      query: row.querySelector(".errand-query").value.trim(),
      bestbuy: row.querySelector(".errand-bb").checked,
    }))
    .filter((e) => e.query);
}

// ---------- location ----------
function useMyLocation() {
  showAlert("");
  if (!navigator.geolocation) {
    showAlert("This browser can't share your location. Type a starting address instead.");
    return;
  }
  const btn = $("locate-btn");
  btn.disabled = true;
  btn.textContent = "Locating…";
  navigator.geolocation.getCurrentPosition(
    (pos) => {
      originCoords = { lat: pos.coords.latitude, lng: pos.coords.longitude };
      $("origin").value = "";
      $("origin").placeholder = "Your current location";
      $("origin-note").textContent = `Using your location (±${Math.round(pos.coords.accuracy)} m). Type an address to change it.`;
      $("origin-note").hidden = false;
      btn.disabled = false;
      btn.textContent = "Use my location";
    },
    (err) => {
      btn.disabled = false;
      btn.textContent = "Use my location";
      showAlert(
        err.code === err.PERMISSION_DENIED
          ? "Location permission was denied. Type a starting address instead."
          : "Couldn't get your location. Type a starting address instead."
      );
    },
    { enableHighAccuracy: true, timeout: 15000, maximumAge: 60000 }
  );
}

function clearCoordsOnTyping() {
  if ($("origin").value.trim()) {
    originCoords = null;
    $("origin-note").hidden = true;
    $("origin").placeholder = "Address or place";
  }
}

// ---------- planning ----------
async function plan(event) {
  event.preventDefault();
  showAlert("");
  const originText = $("origin").value.trim();
  const origin = originCoords || originText;
  const destination = $("destination").value.trim();
  const errands = readErrands();
  if (!origin) return showAlert("Add a starting point, or tap “Use my location”.");
  if (!destination) return showAlert("Add where you're going.");
  if (!errands.length) return showAlert("Add at least one errand.");
  localStorage.setItem(STORE.dest, destination);

  const btn = $("plan-btn");
  btn.disabled = true;
  btn.textContent = "Checking stores along your route…";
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
    renderResults(data);
  } catch (err) {
    showAlert(err.message || "Something went wrong. Try again.");
  } finally {
    btn.disabled = false;
    btn.textContent = "Plan my run";
  }
}

function badge(stock) {
  const cls = { in_stock: "ok", out_of_stock: "bad" }[stock.status] || "muted";
  return el("span", { class: `badge ${cls}` }, stock.label);
}

function stopCard(stop, index) {
  const parking = stop.parking && stop.parking.known && stop.parking.labels.length
    ? el("ul", { class: "chips", "aria-label": "Parking" }, ...stop.parking.labels.map((l) => el("li", {}, l)))
    : el("p", { class: "note" }, "No parking info on Google Maps");
  const product = stop.product
    ? el(
        "p",
        { class: "product" },
        el("a", { href: /^https:\/\//.test(stop.product.url || "") ? stop.product.url : null, target: "_blank", rel: "noopener" }, stop.product.name),
        stop.product.price != null ? ` · $${Number(stop.product.price).toFixed(2)} at Best Buy` : ""
      )
    : null;
  return el(
    "li",
    { class: "stop card" },
    el("div", { class: "stop-head" },
      el("span", { class: "num", "aria-hidden": "true" }, String(index + 1)),
      el("div", {},
        el("h3", {}, stop.name),
        el("p", { class: "errand-label" }, stop.errand))),
    el("p", { class: "addr" }, stop.address),
    el("div", { class: "meta" }, el("span", { class: "detour" }, `+${stop.detour_minutes} min`), badge(stop.stock)),
    product,
    parking,
    stop.maps_uri
      ? el("a", { class: "secondary-link", href: stop.maps_uri, target: "_blank", rel: "noopener" }, "View in Google Maps")
      : null
  );
}

function renderResults(data) {
  const out = $("results");
  out.replaceChildren();
  const stops = data.stops || [];
  out.append(
    el("div", { class: "card summary" },
      el("p", { class: "big" }, stops.length
        ? `${stops.length} stop${stops.length > 1 ? "s" : ""} adds ${data.total.added_minutes} min`
        : "No stops found"),
      el("p", { class: "note" },
        `Total ${data.total.minutes} min · ${data.total.miles} mi (direct: ${data.base.minutes} min)`),
      el("a", { class: "primary block", href: data.maps_url, target: "_blank", rel: "noopener" }, "Open in Google Maps"))
  );
  if ((data.warnings || []).length) {
    out.append(el("div", { class: "card warn", role: "status" }, ...data.warnings.map((w) => el("p", {}, w))));
  }
  if (stops.length) out.append(el("ol", { class: "stops" }, ...stops.map(stopCard)));
  if ((data.unresolved || []).length) {
    out.append(
      el("div", { class: "card" },
        el("h3", {}, "Couldn't fit"),
        el("ul", { class: "plain" }, ...data.unresolved.map((u) => el("li", {}, el("strong", {}, u.errand), ` — ${u.reason}`))))
    );
  }
  out.append(el("p", { class: "attribution" }, "Google Maps"));
  out.hidden = false;
  out.scrollIntoView({ behavior: "smooth", block: "start" });
}

// ---------- settings ----------
function openSettings() {
  $("bb-key").value = localStorage.getItem(STORE.bbKey) || "";
  $("settings").showModal();
}

function saveKey() {
  const v = $("bb-key").value.trim();
  if (v && !/^[A-Za-z0-9]{8,64}$/.test(v)) {
    showAlert("That doesn't look like a Best Buy API key (letters and numbers only).");
    return;
  }
  if (v) localStorage.setItem(STORE.bbKey, v);
  else localStorage.removeItem(STORE.bbKey);
  showAlert("");
  $("settings").close();
}

function clearKey() {
  localStorage.removeItem(STORE.bbKey);
  $("bb-key").value = "";
}

// ---------- boot ----------
async function boot() {
  $("signin-btn").addEventListener("click", signIn);
  $("signout-btn").addEventListener("click", () => signOut(auth));
  $("settings-btn").addEventListener("click", openSettings);
  $("bb-save").addEventListener("click", saveKey);
  $("bb-clear").addEventListener("click", clearKey);
  $("locate-btn").addEventListener("click", useMyLocation);
  $("origin").addEventListener("input", clearCoordsOnTyping);
  $("add-errand").addEventListener("click", () => addErrandRow());
  $("plan-form").addEventListener("submit", plan);
  $("destination").value = localStorage.getItem(STORE.dest) || "";
  addErrandRow();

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
