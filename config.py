"""Central configuration for Mohsin's Agentic & Google Maps Autopilot."""

from dataclasses import dataclass, field
from pathlib import Path
import os


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
TRACES_DIR = BASE_DIR / "traces"
OUTPUTS_DIR = BASE_DIR / "outputs"


def _load_dotenv(env_path: Path) -> None:
    """Load KEY=VALUE lines from local gitignored .env without overriding shell env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


_load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class CalendarConfig:
    label: str
    calendar_id: str


def _load_calendars() -> list[CalendarConfig]:
    """Build the calendar list from "primary" plus optional EXTRA_CALENDARS env var."""
    calendars = [CalendarConfig("Personal", "primary")]
    for entry in os.getenv("EXTRA_CALENDARS", "").split(";"):
        label, sep, cal_id = entry.partition("=")
        if sep and label.strip() and cal_id.strip():
            calendars.append(CalendarConfig(label.strip(), cal_id.strip()))
    return calendars


@dataclass
class AgentConfig:
    timezone: str = "America/Los_Angeles"
    github_repo: str = "mohsinalvi1-coder/mohsinalvi1-coder.github.io"
    website_email_subject_tag: str = "Note from mohsinalvi1-coder.github.io"
    # Always scans "primary"; add shared calendars via EXTRA_CALENDARS in .env
    # (format: "Label=calendar_id;Other Label=other_id") so IDs never live in code.
    calendars: list[CalendarConfig] = field(default_factory=lambda: _load_calendars())
    # Public RSS/Atom feeds swarmed concurrently by the web research tool
    rss_feeds: dict[str, str] = field(
        default_factory=lambda: {
            "Google Blog (All)": "https://blog.google/rss/",
            "Google Maps Blog": "https://blog.google/products/maps/rss/",
            "Google AI Blog": "https://blog.google/technology/ai/rss/",
            "Hacker News (Frontpage)": "https://hnrss.org/frontpage",
        }
    )
    topic_keywords: list[str] = field(
        default_factory=lambda: [
            "agent",
            "agentic",
            "maps",
            "ask maps",
            "gemini",
            "mcp",
            "a2a",
            "webmcp",
            "commerce",
            "ucp",
            "navigation",
            "local",
            "travel",
            "autopilot",
        ]
    )
    # Optional env vars for live LLM loop & real-time Google Maps Routes API
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", ""))
    gemini_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    )
    google_maps_api_key: str = field(
        default_factory=lambda: os.getenv("GOOGLE_MAPS_API_KEY", "")
    )
    default_origin: str = field(default_factory=lambda: os.getenv("HOME_ORIGIN", ""))
    max_agent_steps: int = 8
    db_path: Path = DATA_DIR / "memory.sqlite3"
