"""Extract your vehicle & license plate from your connected Gmail into gitignored data/.

Read-only: never sends, modifies, or deletes email, and never commits personal details.
Run locally:  python3 -m agent.tools.car_profile
"""

from pathlib import Path
from typing import Any
import json
import subprocess
import sys

from agent.tools.curb_pay import extract_car_from_emails
from config import DATA_DIR

PROFILE_PATH = DATA_DIR / "car_profile.json"
SEARCH_QUERY = '"license plate" OR "registration" OR "FastTrak" OR "ParkMobile" OR "HotSpot" OR "DMV"'


def fetch_matching_emails(limit: int = 12) -> list[dict[str, str]]:
    """Use the local `gmail` CLI in read-only mode to grab snippets/subjects."""
    try:
        proc = subprocess.run(
            ["gmail", "readonly", "search", SEARCH_QUERY, "--max", str(limit), "--json"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return []
    items = data if isinstance(data, list) else data.get("messages", [])
    messages = []
    for item in items:
        if not isinstance(item, dict):
            continue
        messages.append(
            {
                "subject": str(item.get("subject") or ""),
                "body": str(item.get("snippet") or item.get("body") or ""),
            }
        )
    return messages


def load_profile(path: Path = PROFILE_PATH) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def save_profile(profile: dict[str, Any], path: Path = PROFILE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    emails = fetch_matching_emails()
    found = extract_car_from_emails(emails)
    print(f"Scanned {len(emails)} matching emails (read-only).")
    print(f"Plate candidates: {found['plates'] or 'none found'}")
    print(f"State guess:      {found['suggested_state'] or 'none found'}")
    print(f"Vehicle guesses:  {found['vehicles'] or 'none found'}")

    plate = input(f"License plate [{found['suggested_plate']}]: ").strip() or found["suggested_plate"]
    state = input(f"State [{found['suggested_state'] or 'CA'}]: ").strip() or (found["suggested_state"] or "CA")
    vehicle = input(f"Vehicle [{found['suggested_vehicle']}]: ").strip() or found["suggested_vehicle"]
    email = input("Receipt email (optional): ").strip()

    if not plate:
        print("No plate saved.", file=sys.stderr)
        return 1
    save_profile({"plate": plate.upper(), "state": state.upper(), "vehicle": vehicle, "email": email})
    print(f"Saved local car profile to {PROFILE_PATH} (gitignored).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
