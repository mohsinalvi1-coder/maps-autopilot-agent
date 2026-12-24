"""Provider-agnostic local browser actuation runner for ANY parking website.

Instead of hardcoding selectors for just HotSpot or ParkMobile, this uses a compact
DOM snapshot + Gemini JSON planner to navigate ANY parking site's guest checkout
(HotSpot, ParkMobile, Passport, Honk, Flowbird, municipal portals, private lots).

Hard safety guardrails enforced in Python code (never delegated solely to the LLM):
- ALWAYS runs headed (visible Chrome window) using your own local profile so cookies,
  saved cards, Apple Pay, or Stripe Link stay on your device.
- NEVER clicks final payment/commit buttons (pay, submit payment, charge, buy now,
  complete purchase, confirm & pay, start parking, place order, book now, reserve now).
- NEVER attempts to solve/bypass CAPTCHAs, Cloudflare Turnstile, login/2FA, or card iframes.
- Hard step cap (`max_steps`) with structured JSONL traces in `traces/` (gitignored).

Run locally:
  pip install playwright && playwright install chromium
  python3 -m agent.tools.park_actuate --url "https://..." --zone 12345678 --minutes 60
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

from agent.tools.car_profile import load_profile
from agent.tools.curb_pay import DEFAULT_GEMINI_MODEL, GEMINI_API_BASE, sanitize_https_url
from config import DATA_DIR, TRACES_DIR

PROFILE_DIR = DATA_DIR / "browser_profile"

# Hard-stop keywords: clicking any matching control pauses immediately for the user.
_PAY_CLICK_RE = re.compile(
    r"\b(pay(?:\s+now|\s+\$|\s+today)?|submit\s+payment|complete\s+(?:purchase|payment|order|booking)|"
    r"confirm\s*(?:&|and)?\s*(?:pay|purchase|booking|parking)|place\s+order|charge\s+card|buy\s+now|"
    r"authorize|checkout\s+now|start\s+(?:parking|session)|book\s+now|reserve\s+now)\b",
    re.IGNORECASE,
)
_PAYMENT_FRAME_RE = re.compile(
    r"(stripe\.com|js\.stripe|braintreegateway|adyen|paypal\.com|squareup|checkout\.com|pci|cardnumber|cc-number|cvv)",
    re.IGNORECASE,
)
_BOT_GATE_RE = re.compile(
    r"(verify\s+you\s+are\s+human|recaptcha|hcaptcha|turnstile|cf-challenge|security\s+check)",
    re.IGNORECASE,
)

# JavaScript run inside the page to build a tiny, readable snapshot of interactive elements.
SNAPSHOT_JS = """() => {
  const els = Array.from(document.querySelectorAll('input, select, button, a[href], [role="button"]'));
  const out = [];
  for (const el of els) {
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none') continue;
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (type === 'hidden' || type === 'password') continue;
    const labelEl = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
    const label = (labelEl?.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.innerText || el.name || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
    const val = (tag === 'input' || tag === 'select') ? String(el.value || '').slice(0, 40) : '';
    const options = tag === 'select' ? Array.from(el.options).slice(0, 12).map(o => o.text.trim()).filter(Boolean) : undefined;
    el.setAttribute('data-cp-id', String(out.length));
    out.push({ id: out.length, tag, type: type || undefined, label, value: val || undefined, options });
    if (out.length >= 60) break;
  }
  const frames = Array.from(document.querySelectorAll('iframe')).map(f => (f.src || '') + ' ' + (f.title || ''));
  const pageText = (document.body?.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 1200);
  return { url: location.href, title: document.title, elements: out, frames, text: pageText };
}"""


def is_payment_commit_element(element: dict[str, Any]) -> bool:
    label = f"{element.get('label', '')} {element.get('value', '')}".strip()
    return bool(_PAY_CLICK_RE.search(label))


def detect_hard_stop(snapshot: dict[str, Any]) -> str | None:
    """Return a stop reason if a card frame or anti-bot challenge is on screen."""
    frames_text = " ".join(snapshot.get("frames") or [])
    if _PAYMENT_FRAME_RE.search(frames_text):
        return "Payment frame detected — complete payment yourself in the open browser window."
    body_text = f"{snapshot.get('title', '')} {snapshot.get('text', '')}"
    if _BOT_GATE_RE.search(body_text):
        return "Bot verification/CAPTCHA detected — complete it directly in the browser window."
    for el in snapshot.get("elements") or []:
        if re.search(r"\b(card\s*number|cvv|cvc|security\s*code)\b", el.get("label", ""), re.IGNORECASE):
            return "Card input field detected — enter payment details yourself in the browser window."
    return None


def _planner_prompt(snapshot: dict[str, Any], goal: dict[str, Any], history: list[str]) -> str:
    return (
        "You are steering a visible browser to stage (NOT purchase) parking on ANY website.\n"
        f"Goal: zone/location={goal.get('zone') or 'ask_user'}, duration_minutes={goal.get('minutes')}, "
        f"license_plate={goal.get('plate') or 'leave blank'}, state={goal.get('state') or 'CA'}, "
        f"email={goal.get('email') or 'leave blank'}.\n"
        f"Recent steps: {history[-5:]}\n"
        f"Page: {snapshot.get('title')} ({snapshot.get('url')})\n"
        f"Interactive elements (use exact `id`):\n{json.dumps(snapshot.get('elements', [])[:45])}\n\n"
        "Return strict JSON for ONE next action:\n"
        '{"action":"fill|click|select|wait|stop_for_payment|stop_for_user","element_id":0,"value":"","reason":"short"}\n'
        "Rules:\n"
        "- Prefer 'Continue as guest' / guest parking if offered.\n"
        "- Fill zone/location ID, duration, license plate, state, email when fields are visible.\n"
        "- NEVER enter card info or submit payment. Return 'stop_for_payment' when ready to pay.\n"
        "- Return 'stop_for_user' if a login, missing plate, ambiguous zone, or blocker appears."
    )


def plan_next_action(
    snapshot: dict[str, Any],
    goal: dict[str, Any],
    history: list[str],
    gemini_api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    """Ask Gemini for the single next safe UI action."""
    url = f"{GEMINI_API_BASE}/{urllib.parse.quote(model)}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": _planner_prompt(snapshot, goal, history)}]}],
        "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": gemini_api_key},
        method="POST",
    )
    with opener(req, timeout=20) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    raw = body["candidates"][0]["content"]["parts"][0]["text"]
    action = json.loads(raw)
    if action.get("action") not in ("fill", "click", "select", "wait", "stop_for_payment", "stop_for_user"):
        return {"action": "stop_for_user", "reason": "Planner returned an unexpected action."}
    return action


def validate_action(action: dict[str, Any], snapshot: dict[str, Any]) -> tuple[bool, str]:
    """Enforce code-level safety gate before executing ANY browser action."""
    kind = action.get("action")
    if kind in ("stop_for_payment", "stop_for_user"):
        return False, action.get("reason") or "Handing control back to you."
    if kind == "wait":
        return True, "Waiting for page update."

    eid = action.get("element_id")
    elements = {e["id"]: e for e in snapshot.get("elements") or []}
    target = elements.get(eid)
    if target is None:
        return False, f"Element {eid} isn't visible anymore; handing control to you."
    if kind == "click" and is_payment_commit_element(target):
        return False, f"Stopped before clicking '{target.get('label', 'Pay')}' so you can confirm payment."
    if kind == "fill" and re.search(r"(card|cvv|cvc|expir|ssn|password)", target.get("label", ""), re.IGNORECASE):
        return False, f"Stopped before filling sensitive field '{target.get('label')}'."
    return True, f"{kind} on [{eid}] {target.get('label', '')}"


def _write_trace(trace_path: Path, event: dict[str, Any]) -> None:
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    with trace_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), **event}) + "\n")


def run_browser_session(url: str, goal: dict[str, Any], gemini_api_key: str, max_steps: int = 12) -> int:
    safe = sanitize_https_url(url)
    if not safe:
        print("Only https:// parking URLs are supported.", file=sys.stderr)
        return 1
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        print("Playwright isn't installed yet. Run:\n  pip install playwright && playwright install chromium", file=sys.stderr)
        return 2

    trace_path = TRACES_DIR / f"actuate_{int(datetime.now(timezone.utc).timestamp())}.jsonl"
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    history: list[str] = []

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(safe, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(1500)

        for step in range(1, max_steps + 1):
            snapshot = page.evaluate(SNAPSHOT_JS)
            stop_reason = detect_hard_stop(snapshot)
            if stop_reason:
                _write_trace(trace_path, {"step": step, "stop": stop_reason, "url": snapshot.get("url")})
                print(f"\n[STOP] {stop_reason}")
                break

            try:
                action = plan_next_action(snapshot, goal, history, gemini_api_key)
            except (urllib.error.URLError, KeyError, ValueError, OSError) as exc:
                print(f"\n[STOP] Planner couldn't continue: {exc}")
                break

            ok, note = validate_action(action, snapshot)
            _write_trace(trace_path, {"step": step, "action": action, "allowed": ok, "note": note})
            if not ok:
                print(f"\n[HANDOFF] {note}")
                break

            print(f"[{step}/{max_steps}] {note}")
            kind = action["action"]
            selector = f'[data-cp-id="{action.get("element_id")}"]'
            try:
                if kind == "fill":
                    page.locator(selector).fill(str(action.get("value") or ""))
                elif kind == "select":
                    page.locator(selector).select_option(label=str(action.get("value") or ""))
                elif kind == "click":
                    page.locator(selector).click(timeout=5_000)
                page.wait_for_timeout(1200)
            except Exception as exc:  # browser UI can re-render mid-action
                print(f"[HANDOFF] Couldn't execute step ({exc}). Finish in the open browser.")
                break
            history.append(note)

        input("\nReview the checkout details in Chrome, complete payment yourself if accurate, then press Enter to close... ")
        ctx.close()
    print(f"Trace saved to {trace_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage parking checkout on ANY https:// site (stops before Pay).")
    parser.add_argument("--url", required=True, help="Parking website URL (any operator)")
    parser.add_argument("--zone", default="", help="Zone / location / meter ID")
    parser.add_argument("--minutes", type=int, default=60, help="Desired parking duration in minutes")
    parser.add_argument("--plate", default="", help="Override saved license plate")
    parser.add_argument("--state", default="", help="Override saved plate state")
    parser.add_argument("--email", default="", help="Override saved receipt email")
    parser.add_argument("--max-steps", type=int, default=12)
    args = parser.parse_args()

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("Set GEMINI_API_KEY in .env (or your shell) to run generic browser actuation.", file=sys.stderr)
        return 1

    saved = load_profile()
    goal = {
        "zone": args.zone.strip(),
        "minutes": max(15, min(args.minutes, 720)),
        "plate": (args.plate or saved.get("plate", "")).strip().upper(),
        "state": (args.state or saved.get("state", "CA")).strip().upper(),
        "email": (args.email or saved.get("email", "")).strip(),
    }
    return run_browser_session(args.url, goal, api_key, max_steps=max(1, min(args.max_steps, 20)))


if __name__ == "__main__":
    sys.exit(main())
