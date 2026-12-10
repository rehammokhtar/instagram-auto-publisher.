"""Runtime settings, read from environment variables (optionally a .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    data_dir: Path
    ig_user_id: str
    ig_access_token: str
    graph_api_version: str
    public_base_url: str
    dry_run: bool
    auto_approve: bool
    watch_dir: str = ""
    drive_folder_id: str = ""
    google_service_account_file: str = ""
    gemini_api_key: str = ""
    gemini_image_model: str = "gemini-2.5-flash-image"
    gemini_video_model: str = "veo-3.1-fast-generate-preview"
    gemini_tts_model: str = "gemini-3.1-flash-tts-preview"
    gemini_tts_voice: str = "Sulafat"
    gemini_music_model: str = "lyria-3-clip-preview"
    max_generated_images: int = 3
    max_generated_videos: int = 1
    claude_model: str = "claude-opus-5-5"
    app_password: str = ""       # web login; empty = no login (only OK on your own computer)
    app_secret: str = ""         # extra key for signing login cookies
    fb_page_id: str = ""         # Facebook Page linked to Instagram: needed for DMs
    auto_plan: bool = False      # server mode: create posts for empty slots every night (see app/cloud.py)
    ai_provider: str = "claude"  # who writes: claude | openai | gemini (the Brand page can switch it)
    openai_api_key: str = ""
    openai_model: str = "gpt-5-mini"
    gemini_text_model: str = "gemini-flash-latest"  # writing with Gemini (same GEMINI_API_KEY)
    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""
    linkedin_version: str = "202610"   # LinkedIn-Version header (YYYYMM); versions expire after about a year
    linkedin_org_id: str = ""          # post as a company page (needs LinkedIn's approval)
    tiktok_client_key: str = ""
    tiktok_client_secret: str = ""
    media_dir: Path = field(init=False)
    db_path: Path = field(init=False)

    def __post_init__(self) -> None:
        self.media_dir = self.data_dir / "media"
        self.db_path = self.data_dir / "app.db"
        self.media_dir.mkdir(parents=True, exist_ok=True)

    @property
    def instagram_configured(self) -> bool:
        return bool(self.ig_user_id and self.ig_access_token)

    def public_url(self, filename: str) -> str:
        return f"{self.public_base_url.rstrip('/')}/files/{filename}"


def load_settings() -> Settings:
    _load_dotenv(Path(".env"))
    token = os.environ.get("IG_ACCESS_TOKEN", "")
    user_id = os.environ.get("IG_USER_ID", "")
    return Settings(
        data_dir=Path(os.environ.get("DATA_DIR", "./data")).resolve(),
        ig_user_id=user_id,
        ig_access_token=token,
        graph_api_version=os.environ.get("GRAPH_API_VERSION", "v23.0"),
        public_base_url=os.environ.get("PUBLIC_BASE_URL", "http://localhost:8000"),
        # Without credentials we can't publish, so default to a safe dry run.
        dry_run=_bool("DRY_RUN", default=not (token and user_id)),
        auto_approve=_bool("AUTO_APPROVE", default=False),
        watch_dir=os.environ.get("WATCH_DIR", ""),
        drive_folder_id=os.environ.get("DRIVE_FOLDER_ID", ""),
        google_service_account_file=os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", ""),
        gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
        gemini_image_model=os.environ.get("GEMINI_IMAGE_MODEL") or "gemini-2.5-flash-image",
        gemini_video_model=os.environ.get("GEMINI_VIDEO_MODEL") or "veo-3.1-fast-generate-preview",
        gemini_tts_model=os.environ.get("GEMINI_TTS_MODEL") or "gemini-3.1-flash-tts-preview",
        gemini_tts_voice=os.environ.get("GEMINI_TTS_VOICE") or "Sulafat",
        gemini_music_model=os.environ.get("GEMINI_MUSIC_MODEL") or "lyria-3-clip-preview",
        max_generated_images=int(os.environ.get("MAX_GENERATED_IMAGES") or 3),
        max_generated_videos=int(os.environ.get("MAX_GENERATED_VIDEOS") or 1),
        app_password=os.environ.get("APP_PASSWORD", ""),
        app_secret=os.environ.get("APP_SECRET", ""),
        fb_page_id=os.environ.get("FB_PAGE_ID", ""),
        auto_plan=_bool("AUTO_PLAN", default=False),
        ai_provider=(os.environ.get("AI_PROVIDER") or "claude").strip().lower(),
        openai_api_key=os.environ.get("OPENAI_API_KEY", ""),
        openai_model=os.environ.get("OPENAI_MODEL") or "gpt-5-mini",
        gemini_text_model=os.environ.get("GEMINI_TEXT_MODEL") or "gemini-flash-latest",
        linkedin_client_id=os.environ.get("LINKEDIN_CLIENT_ID", ""),
        linkedin_client_secret=os.environ.get("LINKEDIN_CLIENT_SECRET", ""),
        linkedin_version=os.environ.get("LINKEDIN_VERSION") or "202610",
        linkedin_org_id=os.environ.get("LINKEDIN_ORG_ID", ""),
        tiktok_client_key=os.environ.get("TIKTOK_CLIENT_KEY", ""),
        tiktok_client_secret=os.environ.get("TIKTOK_CLIENT_SECRET", ""),
    )
