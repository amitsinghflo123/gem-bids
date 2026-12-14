import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # python-dotenv is optional
    pass


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    request_delay: float
    timeout: int
    max_retries: int
    user_agent: str
    max_days_ahead: int
    strip_emails: bool
    download_attachments: bool = False
    corrigendum_recheck_days: int = 3
    listing_resume_hours: int = 12
    workers: int = 3
    max_requests_per_sec: float = 1.0
    corrigendum_daily_budget: int = 3000

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bids.db"

    @property
    def pdf_dir(self) -> Path:
        return self.data_dir / "pdfs"

    @property
    def attachment_dir(self) -> Path:
        return self.data_dir / "attachments"

    @property
    def export_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"


def load_settings() -> Settings:
    s = Settings(
        data_dir=Path(os.getenv("GEM_DATA_DIR", "data")).resolve(),
        request_delay=max(1.0, float(os.getenv("GEM_REQUEST_DELAY", "1.5"))),
        timeout=int(os.getenv("GEM_TIMEOUT", "60")),
        max_retries=int(os.getenv("GEM_MAX_RETRIES", "4")),
        # Set a contact in .env via GEM_USER_AGENT if you want one; the default stays generic.
        user_agent=os.getenv(
            "GEM_USER_AGENT", "LEAP-GeM-BidSync/0.1"
        ),
        max_days_ahead=min(365, int(os.getenv("GEM_MAX_DAYS_AHEAD", "365"))),
        strip_emails=_bool("GEM_STRIP_EMAILS", False),
        download_attachments=_bool("GEM_DOWNLOAD_ATTACHMENTS", False),
        corrigendum_recheck_days=max(1, int(os.getenv("GEM_CORRIGENDUM_RECHECK_DAYS", "3"))),
        listing_resume_hours=max(0, int(os.getenv("GEM_LISTING_RESUME_HOURS", "12"))),
        # safety caps: at most 6 parallel requests and 4 requests/second in total
        # (default: a steady 1 request/second shared by all workers)
        workers=min(6, max(1, int(os.getenv("GEM_WORKERS", "3")))),
        max_requests_per_sec=min(4.0, max(0.25, float(os.getenv("GEM_MAX_REQUESTS_PER_SEC", "1.0")))),
        corrigendum_daily_budget=max(0, int(os.getenv("GEM_CORRIGENDUM_DAILY_BUDGET", "3000"))),
    )
    for d in (s.data_dir, s.pdf_dir, s.attachment_dir, s.export_dir, s.log_dir):
        d.mkdir(parents=True, exist_ok=True)
    return s
