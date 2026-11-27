"""Business logic shared by the web UI and the scheduler."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageOps

from .ai import AIError, ContentAI
from .config import Settings
from .db import Database, now_iso
from .instagram import InstagramClient, InstagramError
from .reels import ReelError, Scene, build_reel

log = logging.getLogger(__name__)

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".wav"}
MAX_IMAGE_SIDE = 2160


class ServiceError(RuntimeError):
    pass


class Services:
    def __init__(self, settings: Settings, db: Database, ai: ContentAI, ig: InstagramClient):
        self.settings = settings
        self.db = db
        self.ai = ai
        self.ig = ig

    # ------------------------------------------------------------ brand

    def brand_profile(self) -> str:
        fields = {
            "Brand name": self.db.get_setting("brand_name"),
            "Niche / what we sell": self.db.get_setting("niche"),
            "Target audience": self.db.get_setting("audience"),
            "Tone of voice": self.db.get_setting("tone"),
            "Language for captions": self.db.get_setting("language", "Egyptian Arabic"),
            "Region": self.db.get_setting("region"),
        }
        return "\n".join(f"{k}: {v}" for k, v in fields.items() if v)

    # ------------------------------------------------------------ media

    def add_media(self, original_name: str, data: bytes) -> int:
        ext = Path(original_name).suffix.lower()
        if ext in AUDIO_EXT:
            filename = f"{uuid.uuid4().hex}{ext}"
            (self.settings.media_dir / filename).write_bytes(data)
            return self.db.insert("media", filename=filename, original_name=original_name, kind="audio",
                                  description=original_name, tags=[], created_at=now_iso())
        if ext not in IMAGE_EXT:
            raise ServiceError(f"Unsupported file type: {ext or original_name}")

        # Instagram only accepts JPEG for image posts, so normalise everything on upload.
        filename = f"{uuid.uuid4().hex}.jpg"
        path = self.settings.media_dir / filename
        tmp = path.with_suffix(".upload")
        tmp.write_bytes(data)
        try:
            with Image.open(tmp) as img:
                img = ImageOps.exif_transpose(img).convert("RGB")
                img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
                img.save(path, "JPEG", quality=92)
        except Exception as e:  # PIL raises many types for bad files
            raise ServiceError(f"Could not read image {original_name}: {e}") from e
        finally:
            tmp.unlink(missing_ok=True)

        media_id = self.db.insert("media", filename=filename, original_name=original_name, kind="image",
                                  description="", tags=[], created_at=now_iso())
        self.describe_media(media_id)
        return media_id

    def describe_media(self, media_id: int) -> None:
        """Ask Claude what's in the image so it can be matched to the right post later."""
        media = self.db.get("media", media_id)
        try:
            analysis = self.ai.analyze_image(self.settings.media_dir / media["filename"], self.brand_profile())
        except AIError as e:
            log.warning("Image analysis failed for %s: %s", media_id, e)
            self.db.update("media", media_id, description=f"(analysis failed: {e})")
            return
        self.db.update("media", media_id, description=f"{analysis.description} Best for: {analysis.best_use}",
                       tags=analysis.tags)

    def images(self) -> list[dict]:
        return self.db.query("SELECT * FROM media WHERE kind = 'image' ORDER BY id DESC")

    def audios(self) -> list[dict]:
        return self.db.query("SELECT * FROM media WHERE kind = 'audio' ORDER BY id DESC")

    # ------------------------------------------------------------ posts

    def create_post(self, brief: str, post_type: str, scheduled_at: str | None = None,
                    media_ids: list[int] | None = None, audio_id: int | None = None,
                    tz_offset: int | None = None) -> int:
        if post_type not in {"image", "carousel", "reel"}:
            raise ServiceError("Unknown post type")
        library = [m for m in self.images() if m["description"] and not m["description"].startswith("(analysis")]
        if not library:
            raise ServiceError("Upload some images first (and wait for them to be analysed)")
        trends = self.db.latest_report("trends")
        draft = self.ai.generate_post(
            brief, post_type, self.brand_profile(), library,
            trends=trends["data"] if trends else None, preferred_media_ids=media_ids or None,
        )
        post_id = self.db.insert(
            "posts", post_type=post_type, brief=brief, caption=draft.caption, hashtags=draft.hashtags,
            media_ids=draft.media_ids, reel_scenes=[s.model_dump() for s in draft.reel_scenes],
            audio_id=audio_id, status="draft",
            scheduled_at=normalize_time(scheduled_at, tz_offset) if scheduled_at else None,
            created_at=now_iso(),
        )
        if post_type == "reel":
            self.render_reel(post_id)
        if self.settings.auto_approve:
            self.approve(post_id, scheduled_at, tz_offset)
        return post_id

    def render_reel(self, post_id: int) -> str:
        post = self.db.get("posts", post_id)
        scenes = []
        for s in post["reel_scenes"]:
            media = self.db.get("media", s["media_id"])
            if media:
                scenes.append(Scene(self.settings.media_dir / media["filename"], s["text"], float(s["seconds"])))
        audio = None
        if post.get("audio_id"):
            a = self.db.get("media", post["audio_id"])
            audio = self.settings.media_dir / a["filename"] if a else None
        try:
            video = build_reel(scenes, self.settings.media_dir, audio)
        except ReelError as e:
            raise ServiceError(str(e)) from e
        if post.get("video_filename"):
            (self.settings.media_dir / post["video_filename"]).unlink(missing_ok=True)
        self.db.update("posts", post_id, video_filename=video.name)
        return video.name

    def approve(self, post_id: int, scheduled_at: str | None, tz_offset: int | None = None) -> None:
        when = normalize_time(scheduled_at, tz_offset) if scheduled_at else now_iso()
        self.db.update("posts", post_id, status="approved", scheduled_at=when, error=None)

    def full_caption(self, post: dict) -> str:
        tags = " ".join(f"#{h}" for h in post["hashtags"][:30])  # Instagram max: 30 hashtags
        return f"{post['caption']}\n\n{tags}".strip()[:2200]  # Instagram max caption length

    def publish(self, post_id: int) -> str:
        """Publish now. The post must be approved (claim prevents double publishing)."""
        if not self.db.claim_post(post_id):
            raise ServiceError("Post is not approved or is already being published")
        post = self.db.get("posts", post_id)
        try:
            caption = self.full_caption(post)
            urls = []
            for mid in post["media_ids"]:
                media = self.db.get("media", mid)
                if not media:
                    raise ServiceError(f"Image {mid} was deleted")
                urls.append(self.settings.public_url(media["filename"]))
            if post["post_type"] == "image":
                ig_id = self.ig.publish_image(urls[0], caption)
            elif post["post_type"] == "carousel":
                ig_id = self.ig.publish_carousel(urls, caption)
            else:
                if not post.get("video_filename"):
                    raise ServiceError("Reel video has not been rendered")
                ig_id = self.ig.publish_reel(self.settings.public_url(post["video_filename"]), caption,
                                             cover_url=urls[0] if urls else None)
        except (InstagramError, ServiceError) as e:
            self.db.update("posts", post_id, status="failed", error=str(e))
            raise ServiceError(str(e)) from e
        self.db.update("posts", post_id, status="published", ig_media_id=ig_id)
        return ig_id

    def publish_due(self) -> list[int]:
        """Called by the scheduler every minute."""
        due = self.db.query(
            "SELECT id FROM posts WHERE status = 'approved' AND scheduled_at <= ? ORDER BY scheduled_at",
            (now_iso(),),
        )
        done = []
        for row in due:
            try:
                self.publish(row["id"])
                done.append(row["id"])
            except ServiceError as e:
                log.error("Scheduled publish of post %s failed: %s", row["id"], e)
        return done

    # ------------------------------------------------------------ research

    def analyze_competitors(self) -> dict:
        competitors = self.db.query("SELECT * FROM competitors ORDER BY username")
        if not competitors:
            raise ServiceError("Add at least one competitor username")
        snapshots, errors = [], []
        for c in competitors:
            try:
                snap = self.ig.business_discovery(c["username"])
                self.db.update("competitors", c["id"], snapshot=snap, updated_at=now_iso())
                snapshots.append(snap)
            except InstagramError as e:
                errors.append(f"@{c['username']}: {e}")
        if not snapshots:
            raise ServiceError("Could not fetch any competitor. " + " | ".join(errors))
        report = self.ai.analyze_competitors(snapshots, self.brand_profile()).model_dump()
        report["errors"] = errors
        self.db.insert("reports", kind="competitors", data=report, created_at=now_iso())
        return report

    def analyze_trends(self, seed_hashtags: list[str]) -> dict:
        brand = self.brand_profile()
        hashtag_data, errors = [], []
        if self.settings.instagram_configured:
            for tag in seed_hashtags[:5]:  # hashtag searches are limited to 30 unique per week
                try:
                    hashtag_data.append(self.ig.hashtag_top_media(tag))
                except InstagramError as e:
                    errors.append(f"#{tag}: {e}")
        competitor = self.db.latest_report("competitors")
        if competitor:
            hashtag_data.append({"competitor_insights": competitor["data"].get("accounts")})
        web_notes = self.ai.research_trends_web(brand, seed_hashtags)
        report = self.ai.analyze_trends(brand, web_notes, hashtag_data).model_dump()
        report["errors"] = errors
        report["seed_hashtags"] = seed_hashtags
        self.db.insert("reports", kind="trends", data=report, created_at=now_iso())
        return report


def normalize_time(value: str, tz_offset_minutes: int | None = None) -> str:
    """Accept ISO or 'YYYY-MM-DDTHH:MM' from <input type=datetime-local>; store as UTC ISO.

    tz_offset_minutes is the browser's Date.getTimezoneOffset() (UTC - local, in minutes),
    so naive times are read in the user's timezone, not the server's.
    """
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        if tz_offset_minutes is None:
            dt = dt.astimezone()  # fall back to server-local time
        else:
            dt = dt.replace(tzinfo=timezone(timedelta(minutes=-tz_offset_minutes)))
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
