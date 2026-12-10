"""Business logic shared by the web UI and the scheduler."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import shutil
import tempfile
import time

from PIL import Image, ImageFilter, ImageOps

try:  # iPhone photos are HEIC
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:  # pragma: no cover
    pass

from .ai import AIError, ContentAI
from .config import Settings
from .db import Database, now_iso
from .generate import GenerationError, MediaGenerator
from .instagram import InstagramClient, InstagramError
from .reels import VIDEO_EXT, ReelError, Scene, build_reel, extract_frames, probe_duration
from .sources import (DriveSource, FolderSource, MediaSource, RemoteFile, SourceError,
                      service_account_token_provider)

log = logging.getLogger(__name__)

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".wav"}
MAX_IMAGE_SIDE = 2160
FEED_SIZE = (1080, 1350)  # 4:5, Instagram's tallest feed format (taller photos are rejected)
AI_DISCLOSURE = "✨ بعض الصور أو الفيديوهات أو الموسيقى في البوست ده معمولة بالذكاء الاصطناعي."
MAX_SCENE_SECONDS = 12.0  # a scene can stretch to fit its voiceover, up to this
AUTO = None               # audio_id=None means "let Claude pick the music"; 0 means "no music"
QUALITY_THRESHOLD = 7.5   # average score (1-10) a post needs to pass the quality gate
MAX_REWRITES = 1          # extra generations when a post fails the gate

# Starting point for a kids' nursery; shown pre-filled on the brand page until the user saves their own.
# Gemini TTS voices offered on the Brand page (label in Egyptian Arabic). Female voices first: a nursery's
# audience responds to a warm, motherly voice.
VOICES = {
    "Sulafat": "سولافات: صوت ست دافي (مُقترح)",
    "Achernar": "أكيرنار: صوت ست ناعم وهادي",
    "Vindemiatrix": "فينديمياتريكس: صوت ست رقيق",
    "Aoede": "إيودي: صوت ست خفيف ومنطلق",
    "Leda": "ليدا: صوت ست شبابي",
    "Kore": "كوري: صوت ست واثق",
    "Puck": "باك: صوت راجل مرح",
    "Charon": "كارون: صوت راجل هادي",
}

MALE_VOICES = {"Puck", "Charon", "Fenrir", "Orus", "Enceladus", "Iapetus", "Umbriel", "Algieba", "Algenib",
               "Rasalgethi", "Alnilam", "Schedar", "Achird", "Zubenelgenubi", "Sadachbia", "Sadaltager"}

NURSERY_PRESET = {
    "niche": "حضانة أطفال (من سنة لـ 4 سنين): تعليم باللعب، أنشطة حسية، مونتيسوري، تغذية صحية، أمان ونظافة.",
    "audience": "أمهات وآباء شغالين عندهم أطفال من 1 لـ 4 سنين في نفس المنطقة، بيدوروا على مكان آمن "
                "وبيتعلم فيه الطفل، وبيحبوا نصايح التربية والأنشطة اللي تتعمل في البيت.",
    "tone": "دافي، مطمّن، خبير بس بسيط، خفيف الدم من غير مبالغة",
    "language": "Egyptian Arabic",
    "pillars": "1) نصايح تربية وتنمية مهارات الطفل حسب السن\n2) أنشطة سهلة تتعمل في البيت\n"
               "3) يوم في الحضانة / كواليس (من غير وشوش أطفال بدون موافقة)\n4) أسئلة الأهالي الشائعة "
               "(التأقلم، الأكل، النوم، الكلام)\n5) آراء الأهالي ونتايج حقيقية\n6) التسجيل والعروض",
    "goal": "استفسارات تسجيل على الواتساب/الـ DM، وزيادة المتابعين من المنطقة",
}


class ServiceError(RuntimeError):
    pass


class Services:
    def __init__(self, settings: Settings, db: Database, ai: ContentAI, ig: InstagramClient,
                 generator: MediaGenerator | None = None, other_ais: dict[str, ContentAI] | None = None):
        self.settings = settings
        self.db = db
        self.ais: dict[str, ContentAI] = {"claude": ai, **(other_ais or {})}
        for model in self.ais.values():
            model.skills = self.skills_for
        self.ig = ig
        self.generator = generator

    PROVIDERS = {"claude": "Claude (Anthropic)", "openai": "ChatGPT (OpenAI)", "gemini": "Gemini (Google)"}
    PROVIDER_KEYS = {"claude": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY"}

    @property
    def ai_provider(self) -> str:
        """Which AI writes: the Brand page choice, else AI_PROVIDER; Claude if the choice isn't set up."""
        choice = self.db.get_setting("ai_provider") or self.settings.ai_provider
        return choice if choice in self.ais else "claude"

    @property
    def ai(self) -> ContentAI:
        return self.ais[self.ai_provider]

    # ------------------------------------------------------------ skills

    def skills_for(self, target: str) -> str:
        from .skills import combine
        rows = [s for s in self.db.query("SELECT * FROM skills WHERE enabled = 1 ORDER BY id")
                if target in (s["targets"] or [])]
        return combine(rows)

    def add_skill(self, parsed, targets: list[str], source: str = "") -> int:
        from .skills import TARGETS
        targets = [t for t in targets if t in TARGETS] or ["posts"]
        return self.db.insert("skills", name=parsed.name, description=parsed.description, content=parsed.content,
                              targets=targets, enabled=1, source=source[:300], created_at=now_iso())

    # ------------------------------------------------------------ brand

    def brand_profile(self) -> str:
        fields = {
            "Brand name": self.db.get_setting("brand_name"),
            "Niche / what we sell": self.db.get_setting("niche"),
            "Target audience": self.db.get_setting("audience"),
            "Tone of voice": self.db.get_setting("tone"),
            "Language for captions": self.db.get_setting("language", "Egyptian Arabic"),
            "Region / location": self.db.get_setting("region"),
            "Content pillars": self.db.get_setting("pillars"),
            "Business goal": self.db.get_setting("goal"),
            "Contact for CTA": self.db.get_setting("contact"),
        }
        if fields["Brand name"]:
            fields["Brand name"] += (" (write it exactly like this, same letters and case, everywhere: in Arabic "
                                     "captions, hooks, on-screen text and voiceover lines; never transliterate it)")
        return "\n".join(f"{k}: {v}" for k, v in fields.items() if v)

    def fix_brand_spelling(self, text: str) -> str:
        """Swap wrong spellings of the brand name (Brand page, comma-separated) for the brand name itself."""
        name = (self.db.get_setting("brand_name") or "").strip()
        if not text or not name:
            return text
        wrong = [w.strip() for w in re.split(r"[,،\n]", self.db.get_setting("brand_spellings") or "") if w.strip()]
        for w in sorted(wrong, key=len, reverse=True):  # longest first so "حضانة يولا" beats "يولا"
            if w != name:
                text = re.sub(rf"(?<![\w]){re.escape(w)}(?![\w])", name, text)
        return text

    def tts_voice(self) -> str:
        """The Brand page's voice, else GEMINI_TTS_VOICE."""
        chosen = self.db.get_setting("tts_voice") or ""
        return chosen if chosen in VOICES else (self.generator.voice if self.generator else "Sulafat")

    # ------------------------------------------------------------ media

    def add_media(self, original_name: str, data: bytes, consent: bool = False,
                  source: str = "upload", source_key: str | None = None, description: str | None = None) -> int:
        """Import a file. With `description`, Claude's analysis is skipped (used for generated media)."""
        ext = Path(original_name).suffix.lower()
        origin = dict(consent=int(consent), source=source, source_key=source_key)
        if ext in VIDEO_EXT:
            return self._add_video(original_name, data, ext, origin, description)
        if ext in AUDIO_EXT:
            filename = f"{uuid.uuid4().hex}{ext}"
            path = self.settings.media_dir / filename
            path.write_bytes(data)
            try:
                duration = probe_duration(path)
            except ReelError:
                duration = None
            # Claude can't listen to music: the track name (editable, add the mood!) is its description.
            return self.db.insert("media", filename=filename, original_name=original_name, kind="audio",
                                  description=description or Path(original_name).stem.replace("_", " "),
                                  tags=[], duration=duration, created_at=now_iso(), **origin)
        if ext not in IMAGE_EXT:
            raise ServiceError(f"Unsupported file type: {ext or original_name}")

        # Instagram only accepts JPEG for image posts, so normalise everything on upload.
        filename = f"{uuid.uuid4().hex}.jpg"
        path = self.settings.media_dir / filename
        try:
            save_jpeg(data, path)
        except Exception as e:  # PIL raises many types for bad files
            raise ServiceError(f"Could not read image {original_name}: {e}") from e

        media_id = self.db.insert("media", filename=filename, original_name=original_name, kind="image",
                                  description="", tags=[], created_at=now_iso(), **origin)
        self._describe_or_set(media_id, description)
        return media_id

    def _add_video(self, original_name: str, data: bytes, ext: str, origin: dict,
                   description: str | None = None) -> int:
        filename = f"{uuid.uuid4().hex}{ext}"
        path = self.settings.media_dir / filename
        path.write_bytes(data)
        try:
            duration = probe_duration(path)
            thumb = f"{path.stem}_thumb.jpg"
            with tempfile.TemporaryDirectory() as tmp:
                frames = extract_frames(path, Path(tmp), count=1)
                shutil.copy(frames[0][1], self.settings.media_dir / thumb)
        except ReelError as e:
            path.unlink(missing_ok=True)
            raise ServiceError(f"Could not read video {original_name}: {e}") from e
        media_id = self.db.insert("media", filename=filename, original_name=original_name, kind="video",
                                  description="", tags=[], duration=duration, thumb=thumb,
                                  created_at=now_iso(), **origin)
        self._describe_or_set(media_id, description)
        return media_id

    def _describe_or_set(self, media_id: int, description: str | None) -> None:
        if description:
            self.db.update("media", media_id, description=description)
        else:
            self.describe_media(media_id)

    def describe_media(self, media_id: int) -> None:
        """Ask Claude what's in the image/video so it can be matched to the right post later."""
        media = self.db.get("media", media_id)
        path = self.settings.media_dir / media["filename"]
        try:
            if media["kind"] == "video":
                with tempfile.TemporaryDirectory() as tmp:
                    frames = extract_frames(path, Path(tmp), count=4)
                    analysis = self.ai.analyze_video(frames, media["duration"] or 0, self.brand_profile())
            else:
                analysis = self.ai.analyze_image(path, self.brand_profile())
        except (AIError, ReelError) as e:
            log.warning("Media analysis failed for %s: %s", media_id, e)
            self.db.update("media", media_id, description=f"(analysis failed: {e})")
            return
        description = f"{analysis.description} Best for: {analysis.best_use}"
        moments = getattr(analysis, "best_moments", None)
        if moments:
            description += " Best moments: " + "; ".join(f"{m.start:.0f}-{m.end:.0f}s {m.what}" for m in moments)
        self.db.update("media", media_id, description=description, tags=analysis.tags,
                       children_visible=int(analysis.children_faces_visible))

    def usable_media(self) -> list[dict]:
        """Images/videos Claude may use: analysed, and no recognisable child without parental consent."""
        return [m for m in self.visual_media()
                if m["description"] and not m["description"].startswith("(analysis")
                and (not m.get("children_visible") or m.get("consent"))]

    def visual_media(self) -> list[dict]:
        return self.db.query("SELECT * FROM media WHERE kind IN ('image', 'video') ORDER BY id DESC")

    def images(self) -> list[dict]:
        return self.db.query("SELECT * FROM media WHERE kind = 'image' ORDER BY id DESC")

    # ------------------------------------------------------------ approved folder sync

    def media_sources(self) -> list[MediaSource]:
        sources: list[MediaSource] = []
        s = self.settings
        if s.drive_folder_id and s.google_service_account_file:
            sources.append(DriveSource(s.drive_folder_id,
                                       service_account_token_provider(Path(s.google_service_account_file))))
        if s.watch_dir:
            sources.append(FolderSource(Path(s.watch_dir).expanduser()))
        return sources

    def sync_sources(self, sources: list[MediaSource] | None = None) -> dict:
        """Import new files from the approved folders (with consent) and drop files removed from them.

        Removing a file from the folder revokes it: it leaves the library and can't be published.
        """
        sources = self.media_sources() if sources is None else sources
        result = {"added": 0, "removed": 0, "errors": []}
        for src in sources:
            try:
                files = src.list_files()
            except SourceError as e:
                result["errors"].append(f"{src.name}: {e}")
                continue
            known = {m["source_key"]: m for m in self.db.query("SELECT * FROM media WHERE source = ?", (src.name,))}
            current = {f.key for f in files}
            for f in files:
                if f.key in known:
                    continue
                if f.size > 500 * 1024 * 1024:
                    result["errors"].append(f"{f.name}: too big")
                    continue
                try:
                    self.add_media(f.name, src.read(f), consent=True, source=src.name, source_key=f.key)
                    result["added"] += 1
                except (ServiceError, SourceError, OSError) as e:
                    result["errors"].append(f"{f.name}: {e}")
            for key, media in known.items():
                if key not in current:
                    self.remove_media(media["id"])
                    result["removed"] += 1
        if result["added"] or result["removed"] or result["errors"]:
            log.info("Folder sync: %s", result)
        return result

    def ensure_local(self, media_ids, sources: list[MediaSource] | None = None) -> None:
        """Re-download files that came from an approved folder but aren't on disk.

        The cloud runner keeps only the database and created files between runs; photos and videos from
        the approved folder are fetched again when a post needs them. Locally this is a no-op.
        """
        missing = []
        for mid in {int(i) for i in media_ids if i}:
            m = self.db.get("media", mid)
            if m and m.get("source_key") and not (self.settings.media_dir / m["filename"]).exists():
                missing.append(m)
        if not missing:
            return
        by_name = {s.name: s for s in (self.media_sources() if sources is None else sources)}
        for m in missing:
            src = by_name.get(m["source"])
            if not src:
                raise ServiceError(f"{m['original_name'] or m['filename']}: approved folder is not configured")
            try:
                data = src.read(RemoteFile(key=m["source_key"], name=m["filename"], size=0))
            except (SourceError, OSError) as e:  # e.g. the file was removed from the approved folder
                raise ServiceError(f"{m['original_name'] or m['filename']}: {e}") from e
            path = self.settings.media_dir / m["filename"]
            if m["kind"] == "image":
                save_jpeg(data, path)  # same normalisation add_media did
            else:
                path.write_bytes(data)

    def post_media_ids(self, post: dict) -> set[int]:
        ids = set(post["media_ids"]) | {s["media_id"] for s in post.get("reel_scenes") or []}
        if post.get("audio_id"):
            ids.add(post["audio_id"])
        return ids

    def remove_media(self, media_id: int) -> None:
        m = self.db.get("media", media_id)
        if not m:
            return
        for name in (m["filename"], m.get("thumb"), f"{Path(m['filename']).stem}_feed.jpg"):
            if name:
                (self.settings.media_dir / name).unlink(missing_ok=True)
        self.db.delete("media", media_id)

    def audios(self) -> list[dict]:
        return self.db.query("SELECT * FROM media WHERE kind = 'audio' ORDER BY id DESC")

    # ------------------------------------------------------------ posts

    def create_post(self, brief: str, post_type: str, scheduled_at: str | None = None,
                    media_ids: list[int] | None = None, audio_id: int | None = AUTO,
                    tz_offset: int | None = None, allow_create: bool = True, voiceover: bool = True) -> int:
        """audio_id: AUTO (None) = Claude picks the music, 0 = no music, >0 = that track."""
        if post_type not in {"image", "carousel", "reel"}:
            raise ServiceError("Unknown post type")
        library = self.usable_media()
        can_create = bool(self.generator) and allow_create
        max_images = self.settings.max_generated_images if can_create else 0
        max_videos = self.settings.max_generated_videos if can_create else 0
        if not library and not max_images:
            raise ServiceError("ارفعي صور الأول. الصور اللي فيها وشوش أطفال لازم يتعلم عليها إن فيه موافقة ولي الأمر")
        trends = self.db.latest_report("trends")
        competitors = self.db.latest_report("competitors")
        brand = self.brand_profile()
        kwargs = dict(
            trends=trends["data"] if trends else None, preferred_media_ids=media_ids or None,
            performance_notes=self.performance_notes(),
            viral_formulas=competitors["data"].get("viral_breakdowns") if competitors else None,
            max_new_images=max_images, max_new_videos=max_videos,
            music_library=self.audios() if audio_id is AUTO else [],
            can_create_music=audio_id is AUTO and bool(self.generator),
            voiceover=voiceover and bool(self.generator),
        )
        # Quality gate: generate, have a strict reviewer score it, rewrite with its fixes if it is weak.
        best = None
        feedback = None
        for _ in range(MAX_REWRITES + 1):
            draft = self.ai.generate_post(brief, post_type, brand, library, feedback=feedback, **kwargs)
            review = self.ai.review_post(draft, post_type, brand)
            if best is None or review.average > best[1].average:
                best = (draft, review)
            if review.average >= QUALITY_THRESHOLD:
                break
            feedback = review.fixes
        draft, review = best
        fix = self.fix_brand_spelling
        draft.caption, draft.hook_options = fix(draft.caption), [fix(h) for h in draft.hook_options]
        for sc in draft.reel_scenes:
            sc.text, sc.voiceover = fix(sc.text), fix(sc.voiceover)
        # Create visuals only for the draft we keep, so rejected drafts cost nothing extra.
        generation_errors = self._create_visuals(draft, post_type) if draft.new_visuals else []
        if post_type == "reel" and draft.music_prompt and self.generator:
            try:
                data, ext = self.generator.generate_music(draft.music_prompt)
                draft.music_id = self.add_media(f"music_{uuid.uuid4().hex[:6]}{ext}", data, consent=True,
                                                source="generated",
                                                description=f"✨ (AI) {draft.music_prompt[:140]}")
            except (GenerationError, ServiceError) as e:
                log.warning("Creating music failed: %s", e)
                generation_errors.append(f"music: {e}")
        quality = {**review.model_dump(), "average": review.average, "passed": review.average >= QUALITY_THRESHOLD,
                   "generation_errors": generation_errors}
        post_id = self.db.insert(
            "posts", post_type=post_type, brief=brief, caption=draft.caption, hashtags=draft.hashtags,
            media_ids=draft.media_ids, reel_scenes=[s.model_dump() for s in draft.reel_scenes],
            hook_options=draft.hook_options, quality=quality,
            audio_id=(draft.music_id or None) if audio_id is AUTO else (audio_id or None),
            music_reason=draft.music_reason if audio_id is AUTO else None,
            voiceover_on=int(voiceover and bool(self.generator)), status="draft",
            scheduled_at=normalize_time(scheduled_at, tz_offset) if scheduled_at else None,
            created_at=now_iso(),
        )
        if post_type == "reel":
            self.render_reel(post_id)
        # Auto-approve only posts that passed the quality gate; weak ones wait for a human.
        if self.settings.auto_approve and quality["passed"]:
            self.approve(post_id, scheduled_at, tz_offset)
        return post_id

    def _create_visuals(self, draft, post_type: str) -> list[str]:
        """Create each planned visual, add it to the library, and swap its placeholder id for the real one."""
        real: dict[int, int | None] = {}
        errors = []
        for n, visual in enumerate(draft.new_visuals, start=1):
            try:
                if visual.kind == "video":
                    data = self.generator.generate_video(visual.prompt, aspect_ratio="9:16")
                    name = f"generated_{uuid.uuid4().hex[:6]}.mp4"
                else:
                    aspect = "9:16" if post_type == "reel" else "4:5"
                    data = self.generator.generate_image(visual.prompt, aspect_ratio=aspect)
                    name = f"generated_{uuid.uuid4().hex[:6]}.png"
                real[-n] = self.add_media(name, data, consent=True, source="generated",
                                          description=f"✨ (AI) {visual.purpose} | {visual.prompt}")
            except (GenerationError, ServiceError) as e:
                log.warning("Creating visual %s failed: %s", n, e)
                errors.append(f"{visual.kind}: {e}")
                real[-n] = None
        draft.media_ids = [real.get(i, i) for i in draft.media_ids if i > 0 or real.get(i)]
        scenes = []
        for scene in draft.reel_scenes:
            if scene.media_id < 0:
                if not real.get(scene.media_id):
                    continue
                scene.media_id = real[scene.media_id]
                scene.start = 0.0
            scenes.append(scene)
        draft.reel_scenes = scenes
        if post_type == "reel":
            draft.media_ids = list(dict.fromkeys(s.media_id for s in scenes))
        if not draft.media_ids:
            raise ServiceError("Creating the visuals failed and the library had nothing else: " + " | ".join(errors))
        return errors

    def use_hook(self, post_id: int, index: int) -> None:
        """Replace the caption's first line with one of the alternative hooks."""
        post = self.db.get("posts", post_id)
        hooks = post.get("hook_options") or []
        if not 0 <= index < len(hooks):
            raise ServiceError("Hook not found")
        lines = post["caption"].split("\n", 1)
        rest = lines[1] if len(lines) > 1 else ""
        self.db.update("posts", post_id, caption=f"{hooks[index]}\n{rest}".strip())
        if post["post_type"] == "reel" and post["reel_scenes"]:
            scenes = post["reel_scenes"]
            scenes[0]["text"] = hooks[index]
            self.db.update("posts", post_id, reel_scenes=scenes)
            self.render_reel(post_id)

    # ------------------------------------------------------------ learning loop

    def sync_insights(self) -> int:
        """Fetch reach/saves/shares for our published posts (runs every few hours)."""
        posts = self.db.query(
            "SELECT * FROM posts WHERE status = 'published' AND ig_media_id NOT LIKE 'dryrun-%' "
            "ORDER BY id DESC LIMIT 50")
        updated = 0
        for post in posts:
            try:
                insights = self.ig.media_insights(post["ig_media_id"])
            except InstagramError as e:
                log.warning("Insights for post %s failed: %s", post["id"], e)
                continue
            self.db.update("posts", post["id"], insights=insights, insights_at=now_iso())
            updated += 1
        return updated

    def sync_account(self, insight_posts: int = 25) -> dict:
        """Daily follower snapshot + every recent post on the account with its numbers.

        Covers posts published outside the app too, so the dashboard shows the whole account.
        """
        info = self.ig.account_info()
        now = now_iso()
        if info.get("username"):
            self.db.set_setting("ig_username", info["username"])
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO account_stats (day, followers, follows, media_count, created_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(day) DO UPDATE SET followers=excluded.followers, follows=excluded.follows, "
                "media_count=excluded.media_count, created_at=excluded.created_at",
                (now[:10], info.get("followers_count"), info.get("follows_count"), info.get("media_count"), now))
        ours = {p["ig_media_id"]: p["id"] for p in self.db.query(
            "SELECT id, ig_media_id FROM posts WHERE ig_media_id IS NOT NULL")}
        media = self.ig.recent_media()
        for i, m in enumerate(media):
            insights = None
            if i < insight_posts:  # one API call per post: only the newest ones
                try:
                    insights = self.ig.media_insights(m["id"])
                except InstagramError as e:
                    log.warning("Insights for media %s failed: %s", m["id"], e)
            with self.db.connect() as conn:
                conn.execute(
                    "INSERT INTO ig_media (id, caption, media_type, product_type, permalink, timestamp, like_count, "
                    "comments_count, thumb_url, insights, post_id, synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET caption=excluded.caption, like_count=excluded.like_count, "
                    "comments_count=excluded.comments_count, thumb_url=excluded.thumb_url, "
                    "insights=COALESCE(excluded.insights, ig_media.insights), post_id=excluded.post_id, "
                    "synced_at=excluded.synced_at",
                    (m["id"], m.get("caption") or "", m.get("media_type"), m.get("media_product_type"),
                     m.get("permalink"), m.get("timestamp"), m.get("like_count") or 0, m.get("comments_count") or 0,
                     m.get("thumbnail_url") or m.get("media_url"),
                     json.dumps(insights) if insights else None, ours.get(m["id"]), now))
            if insights and m["id"] in ours:
                self.db.update("posts", ours[m["id"]], insights=insights, insights_at=now)
        return {"followers": info.get("followers_count"), "posts": len(media)}

    # ------------------------------------------------------------ inbox

    def own_username(self) -> str:
        """Our Instagram username, to tell our replies apart from other people's."""
        me = self.db.get_setting("ig_username")
        if not me:
            try:
                me = self.ig.account_info().get("username") or ""
            except InstagramError as e:
                log.warning("Could not read our username: %s", e)
            if me:
                self.db.set_setting("ig_username", me)
        return me

    def sync_comments(self, media_limit: int = 15) -> int:
        """Pull comments on our newest posts. A comment counts as answered once we replied to it."""
        me = self.own_username()
        media = self.db.query("SELECT id FROM ig_media ORDER BY timestamp DESC LIMIT ?", (media_limit,))
        if not media:
            media = [{"id": m["id"]} for m in self.ig.recent_media(media_limit)]
        count, now = 0, now_iso()
        for m in media:
            try:
                comments = self.ig.media_comments(m["id"])
            except InstagramError as e:
                log.warning("Comments for %s failed: %s", m["id"], e)
                continue
            for c in comments:
                if me and c.get("username") == me:
                    continue  # our own top-level comment
                ours = [r for r in (c.get("replies") or {}).get("data", []) if me and r.get("username") == me]
                with self.db.connect() as conn:
                    conn.execute(
                        "INSERT INTO comments (id, media_id, username, text, timestamp, replied, our_reply, synced_at) "
                        "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET text=excluded.text, "
                        "replied=MAX(comments.replied, excluded.replied), "
                        "our_reply=COALESCE(excluded.our_reply, comments.our_reply), synced_at=excluded.synced_at",
                        (c["id"], m["id"], c.get("username"), c.get("text") or "", c.get("timestamp"),
                         int(bool(ours)), ours[-1]["text"] if ours else None, now))
                count += 1
        return count

    def sync_dms(self) -> int:
        """Instagram DMs through the linked Facebook Page (needs FB_PAGE_ID)."""
        page = self.settings.fb_page_id
        if not page:
            return 0
        me = self.own_username()
        now = now_iso()
        threads = self.ig.conversations(page)
        for t in threads:
            msgs = sorted((t.get("messages") or {}).get("data", []), key=lambda x: x.get("created_time", ""))
            others = [p for p in (t.get("participants") or {}).get("data", []) if p.get("username") != me]
            other = others[0] if others else {}
            simple = [{"from_me": (x.get("from") or {}).get("username") == me, "text": x.get("message") or "",
                       "time": x.get("created_time")} for x in msgs]
            last_from_me = int(bool(simple and simple[-1]["from_me"]))
            with self.db.connect() as conn:
                conn.execute(
                    "INSERT INTO dm_threads (id, username, user_id, updated_time, last_from_me, messages, synced_at) "
                    "VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET updated_time=excluded.updated_time, "
                    "last_from_me=excluded.last_from_me, messages=excluded.messages, synced_at=excluded.synced_at, "
                    "suggestion=CASE WHEN excluded.updated_time != dm_threads.updated_time THEN NULL "
                    "ELSE dm_threads.suggestion END",
                    (t["id"], other.get("username"), other.get("id"), t.get("updated_time"), last_from_me,
                     json.dumps(simple, ensure_ascii=False), now))
        return len(threads)

    def suggest_comment_reply(self, comment_id: str) -> dict:
        c = self.db.get("comments", comment_id)
        if not c:
            raise ServiceError("الكومنت مش موجود")
        post = self.db.get("ig_media", c["media_id"]) or {}
        s = self.ai.suggest_reply(c["text"], f"The comment is on our post: {(post.get('caption') or '')[:600]}",
                                  self.brand_profile(), "comment")
        self.db.update("comments", comment_id, suggestion=s.model_dump())
        return s.model_dump()

    def reply_to_comment(self, comment_id: str, text: str) -> None:
        text = text.strip()
        if not text:
            raise ServiceError("اكتبي الرد الأول")
        try:
            self.ig.reply_comment(comment_id, text[:2200])
        except InstagramError as e:
            raise ServiceError(f"الرد منزلش: {e}") from e
        self.db.update("comments", comment_id, replied=1, our_reply=text, suggestion=None)

    def hide_comment(self, comment_id: str) -> None:
        try:
            self.ig.hide_comment(comment_id)
        except InstagramError as e:
            raise ServiceError(f"مقدرناش نخفي الكومنت: {e}") from e
        self.db.update("comments", comment_id, hidden=1, suggestion=None)

    def suggest_dm_reply(self, thread_id: str) -> dict:
        t = self.db.get("dm_threads", thread_id)
        if not t:
            raise ServiceError("المحادثة مش موجودة")
        history = "\n".join(f"{'Us' if m['from_me'] else 'Them'}: {m['text']}" for m in t["messages"][-10:])
        last = next((m["text"] for m in reversed(t["messages"]) if not m["from_me"]), "")
        s = self.ai.suggest_reply(last, f"DM conversation (newest last):\n{history}", self.brand_profile(), "DM")
        self.db.update("dm_threads", thread_id, suggestion=s.model_dump())
        return s.model_dump()

    def send_dm_reply(self, thread_id: str, text: str) -> None:
        t = self.db.get("dm_threads", thread_id)
        if not t or not t.get("user_id"):
            raise ServiceError("المحادثة مش موجودة")
        if not text.strip():
            raise ServiceError("اكتبي الرد الأول")
        try:
            self.ig.send_dm(self.settings.fb_page_id, t["user_id"], text.strip()[:1000])
        except InstagramError as e:
            raise ServiceError(f"الرسالة متبعتتش: {e}") from e
        msgs = t["messages"] + [{"from_me": True, "text": text.strip(), "time": now_iso()}]
        self.db.update("dm_threads", thread_id, messages=msgs, last_from_me=1, suggestion=None)

    # ------------------------------------------------------------ LinkedIn & TikTok

    def channel(self, platform: str) -> dict | None:
        rows = self.db.query("SELECT * FROM channels WHERE platform = ?", (platform,))
        return rows[0] if rows else None

    def save_channel(self, platform: str, name: str, auth: dict) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO channels (platform, name, auth, connected_at) VALUES (?,?,?,?) "
                "ON CONFLICT(platform) DO UPDATE SET name=excluded.name, auth=excluded.auth, "
                "connected_at=excluded.connected_at",
                (platform, name, json.dumps(auth), now_iso()))

    def linkedin_client(self):
        from .channels import ChannelError, LinkedInClient
        ch = self.channel("linkedin")
        if not ch:
            raise ChannelError("LinkedIn مش متوصل")
        if ch["auth"].get("expires_at", 0) < time.time():
            raise ChannelError("ربط LinkedIn انتهى (كل 60 يوم). اربطيه تاني من صفحة القنوات.")
        org = self.settings.linkedin_org_id
        author = f"urn:li:organization:{org}" if org else ch["auth"]["person"]
        return LinkedInClient(ch["auth"]["access_token"], author, self.settings.linkedin_version,
                              http=getattr(self, "channel_http", None))

    def tiktok_client(self):
        from .channels import ChannelError, TikTokClient, tiktok_token
        ch = self.channel("tiktok")
        if not ch:
            raise ChannelError("TikTok مش متوصل")
        auth = ch["auth"]
        if auth.get("expires_at", 0) - 300 < time.time():  # access tokens last a day: refresh quietly
            if auth.get("refresh_expires_at", 0) < time.time():
                raise ChannelError("ربط TikTok انتهى. اربطيه تاني من صفحة القنوات.")
            new = tiktok_token(self.settings.tiktok_client_key, self.settings.tiktok_client_secret,
                               getattr(self, "channel_http", None), refresh_token=auth["refresh_token"])
            auth = {**auth, **new}
            self.save_channel("tiktok", ch["name"], auth)
        return TikTokClient(auth["access_token"], http=getattr(self, "channel_http", None))

    def add_crosspost(self, post_id: int, platform: str, options: dict | None = None) -> int:
        from .channels import PLATFORMS
        post = self.db.get("posts", post_id)
        if not post or platform not in PLATFORMS:
            raise ServiceError("مش موجود")
        if not self.channel(platform):
            raise ServiceError(f"{PLATFORMS[platform]} مش متوصل. اربطيه من صفحة القنوات.")
        if platform == "tiktok" and post["post_type"] != "reel":
            raise ServiceError("TikTok بياخد فيديو بس: اعملي البوست ريل.")
        if self.db.query("SELECT id FROM crossposts WHERE post_id = ? AND platform = ?", (post_id, platform)):
            raise ServiceError("متضاف قبل كده")
        adapted = self.ai.adapt_caption(post["caption"], post["hashtags"], platform, self.brand_profile())
        return self.db.insert("crossposts", post_id=post_id, platform=platform, caption=adapted.text,
                              options={**(options or {}), "hashtags": adapted.hashtags}, status="pending",
                              created_at=now_iso())

    def publish_crosspost(self, cid: int) -> str:
        from .channels import ChannelError, linkedin_commentary
        cp = self.db.get("crossposts", cid)
        if not cp or cp["status"] not in ("pending", "failed"):
            raise ServiceError("مش جاهز للنشر")
        with self.db.connect() as conn:  # claim it, so it can't go out twice
            if conn.execute("UPDATE crossposts SET status='publishing', error=NULL WHERE id=? AND status IN "
                            "('pending','failed')", (cid,)).rowcount != 1:
                raise ServiceError("بيتنشر دلوقتي")
        post = self.db.get("posts", cp["post_id"])
        opts, ai_media = cp["options"] or {}, self.uses_generated_media(post)
        try:
            self.check_consent(post)
            video = self.settings.media_dir / post["video_filename"] if post.get("video_filename") else None
            if cp["platform"] == "linkedin":
                text = cp["caption"] + (f"\n\n{AI_DISCLOSURE}" if ai_media else "")
                images = None
                if post["post_type"] != "reel":
                    self.ensure_local(post["media_ids"])
                    images = [self.settings.media_dir / self.feed_version(m) for m in
                              (self.db.get("media", i) for i in post["media_ids"]) if m]
                remote = self.linkedin_client().publish(linkedin_commentary(text, opts.get("hashtags")),
                                                        images=images, video=video if not images else None,
                                                        title=(post["caption"] or "").splitlines()[0][:200])
            else:
                if not opts.get("privacy_level"):
                    raise ServiceError("اختاري مين يشوف الفيديو على TikTok الأول")
                if not video or not video.exists():
                    raise ServiceError("فيديو الريل مش موجود")
                client = self.tiktok_client()
                allowed = client.creator_info().get("privacy_level_options") or []
                if opts["privacy_level"] not in allowed:
                    raise ServiceError(f"اختيار الخصوصية مش متاح للحساب ده دلوقتي ({', '.join(allowed)})")
                tags = " ".join(f"#{h}" for h in opts.get("hashtags", []))
                remote = client.publish_video(video, f"{cp['caption']} {tags}".strip(), opts["privacy_level"],
                                              disable_comment=bool(opts.get("disable_comment")),
                                              disable_duet=bool(opts.get("disable_duet")),
                                              disable_stitch=bool(opts.get("disable_stitch")), is_aigc=ai_media)
                client.wait_published(remote)
        except (ChannelError, ServiceError, InstagramError, OSError) as e:
            self.db.update("crossposts", cid, status="failed", error=str(e))
            raise ServiceError(str(e)) from e
        self.db.update("crossposts", cid, status="published", remote_id=remote, published_at=now_iso())
        return remote

    def publish_crossposts(self, post_id: int) -> None:
        """After the Instagram post went out. A failure here never undoes or blocks Instagram."""
        for cp in self.db.query("SELECT id, platform FROM crossposts WHERE post_id = ? AND status = 'pending'",
                                (post_id,)):
            try:
                self.publish_crosspost(cp["id"])
            except ServiceError as e:
                log.error("Cross-post %s to %s failed: %s", cp["id"], cp["platform"], e)
            except Exception:  # never let a channel crash publishing
                log.exception("Cross-post %s crashed", cp["id"])
                self.db.update("crossposts", cp["id"], status="failed", error="unexpected error, see logs")

    # ------------------------------------------------------------ agent chat

    def agent_context(self) -> str:
        from .analytics import summary_for_ai
        upcoming = self.db.query(
            "SELECT * FROM posts WHERE status IN ('draft', 'approved') ORDER BY scheduled_at LIMIT 10")
        lines = [summary_for_ai(self.db), "Upcoming posts:"]
        lines += [f"- #{p['id']} {p['status']} {p['post_type']} at {p['scheduled_at'] or '-'} "
                  f"(score {(p.get('quality') or {}).get('average', '-')}): {(p['caption'] or '').splitlines()[0][:100] if p['caption'] else ''}"
                  for p in upcoming] or ["- none"]
        waiting = self.db.query("SELECT COUNT(*) AS n FROM comments WHERE replied = 0 AND hidden = 0")[0]["n"]
        dms = self.db.query("SELECT COUNT(*) AS n FROM dm_threads WHERE last_from_me = 0")[0]["n"]
        lines.append(f"Inbox: {waiting} unanswered comments, {dms} DMs waiting.")
        for kind in ("trends", "competitors"):
            r = self.db.latest_report(kind)
            if r:
                lines.append(f"Latest {kind} report ({r['created_at'][:10]}): {r['data'].get('summary', '')[:800]}")
        return "\n".join(lines)

    def ask_agent(self, question: str) -> dict:
        question = question.strip()
        if not question:
            raise ServiceError("اكتبي سؤالك")
        history = self.db.query("SELECT role, content FROM chat_messages ORDER BY id DESC LIMIT 12")[::-1]
        reply = self.ai.agent_chat(question, history, self.agent_context(), self.brand_profile())
        now = now_iso()
        self.db.insert("chat_messages", role="user", content=question, ideas=[], created_at=now)
        mid = self.db.insert("chat_messages", role="assistant", content=reply.answer,
                             ideas=[i.model_dump() for i in reply.post_ideas], created_at=now)
        return self.db.get("chat_messages", mid)

    def performance_notes(self) -> str:
        """Short summary of our best and worst posts by saves+shares per reach."""
        rows = [p for p in self.db.query("SELECT * FROM posts WHERE insights IS NOT NULL") if p["insights"]]
        if len(rows) < 3:
            return ""

        def score(p: dict) -> float:
            i = p["insights"]
            reach = i.get("reach") or 0
            return ((i.get("saved") or 0) + 2 * (i.get("shares") or 0)) / reach if reach else 0

        rows.sort(key=score, reverse=True)

        def line(p: dict) -> str:
            i = p["insights"]
            return (f"- [{p['post_type']}] reach {i.get('reach')}, saves {i.get('saved')}, shares {i.get('shares')}: "
                    f"{p['caption'].splitlines()[0][:120]}")

        return "Best:\n" + "\n".join(line(p) for p in rows[:3]) + "\nWorst:\n" + "\n".join(
            line(p) for p in rows[-2:])

    def voice_clip(self, text: str) -> Path:
        """Spoken version of `text` (cached by text + voice, so re-renders don't pay twice)."""
        g = self.generator
        language = self.db.get_setting("language") or "Egyptian Arabic"
        voice = self.tts_voice()
        # Director's notes for the TTS model: accent, warmth and pace matter more than the words.
        who = "a kind female nursery teacher, in a woman's voice," if voice not in MALE_VOICES else "a kind nursery teacher"
        style = (f"Read this aloud as {who} talking to a parent. Native {language} accent "
                 "(Cairo), warm and smiling, relaxed natural pace, short pauses between sentences, never "
                 "robotic or announcer-like. Latin words such as brand names are said in English")
        key = hashlib.sha1(f"{g.tts_model}|{voice}|{style}|{text}".encode()).hexdigest()[:16]
        path = self.settings.media_dir / f"vo_{key}.wav"
        if not path.exists():
            path.write_bytes(g.generate_speech(text, style, voice=voice))
        return path

    def render_reel(self, post_id: int) -> str:
        post = self.db.get("posts", post_id)
        self.ensure_local(self.post_media_ids(post))
        scenes, notes = [], []
        voice_on = bool(post.get("voiceover_on")) and self.generator is not None
        for s in post["reel_scenes"]:
            media = self.db.get("media", s["media_id"])
            if not media:
                continue
            scene = Scene(self.settings.media_dir / media["filename"], self.fix_brand_spelling(s["text"]),
                          float(s["seconds"]), float(s.get("start") or 0))
            line = self.fix_brand_spelling((s.get("voiceover") or "").strip())
            if voice_on and line:
                try:
                    scene.voice = self.voice_clip(line)
                    # Give the line room to finish: stretch the scene to the speech length (+ a breath).
                    needed = probe_duration(scene.voice) + 0.45
                    scene.seconds = min(max(scene.seconds, needed), MAX_SCENE_SECONDS)
                except (GenerationError, ReelError) as e:
                    log.warning("Voiceover failed for post %s: %s", post_id, e)
                    notes.append(f"voiceover: {e}")
            scenes.append(scene)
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
        self.db.update("posts", post_id, video_filename=video.name, render_notes=" | ".join(notes) or None)
        return video.name

    def approve(self, post_id: int, scheduled_at: str | None, tz_offset: int | None = None) -> None:
        when = normalize_time(scheduled_at, tz_offset) if scheduled_at else now_iso()
        self.db.update("posts", post_id, status="approved", scheduled_at=when, error=None)

    def check_consent(self, post: dict) -> None:
        """Checked again right before publishing: consent can be withdrawn after a post was written."""
        ids = self.post_media_ids(post)
        marks = ",".join("?" * len(ids))
        if ids and self.db.query(f"SELECT id FROM media WHERE children_visible = 1 AND NOT COALESCE(consent, 0) "
                                 f"AND id IN ({marks})", tuple(ids)):
            raise ServiceError("فيه صورة أو فيديو فيه وش طفل من غير موافقة ولي الأمر، فالبوست مش هيتنشر. "
                               "شيليها من البوست أو علّمي على الموافقة.")

    def uses_generated_media(self, post: dict) -> bool:
        ids = self.post_media_ids(post)
        if not ids:
            return False
        marks = ",".join("?" * len(ids))
        return bool(self.db.query(f"SELECT id FROM media WHERE source = 'generated' AND id IN ({marks})",
                                  tuple(ids)))

    def full_caption(self, post: dict) -> str:
        tags = " ".join(f"#{h}" for h in post["hashtags"][:30])  # Instagram max: 30 hashtags
        label = f"\n\n{AI_DISCLOSURE}" if self.uses_generated_media(post) else ""  # be honest about AI visuals
        caption = post["caption"][:2200 - len(label)] + label  # cut the caption, never the label
        return f"{caption}\n\n{tags}".strip()[:2200]  # Instagram max caption length

    def feed_version(self, media: dict) -> str:
        """1080x1350 (4:5) JPEG: the photo fitted inside, with a blurred copy of itself filling the rest."""
        name = f"{Path(media['filename']).stem}_feed.jpg"
        out = self.settings.media_dir / name
        if not out.exists():
            with Image.open(self.settings.media_dir / media["filename"]) as img:
                img = img.convert("RGB")
                bg = ImageOps.fit(img, FEED_SIZE).filter(ImageFilter.GaussianBlur(40))
                fg = ImageOps.contain(img, FEED_SIZE)
                bg.paste(fg, ((FEED_SIZE[0] - fg.width) // 2, (FEED_SIZE[1] - fg.height) // 2))
                bg.save(out, "JPEG", quality=92)
        return name

    def publish(self, post_id: int) -> str:
        """Publish now. The post must be approved (claim prevents double publishing)."""
        if not self.db.claim_post(post_id):
            raise ServiceError("Post is not approved or is already being published")
        post = self.db.get("posts", post_id)
        try:
            self.check_consent(post)
            if post["post_type"] != "reel":
                self.ensure_local(post["media_ids"])
            caption = self.full_caption(post)
            urls, stills = [], []  # stills: JPEG for each item (video -> its thumbnail), used as reel cover
            for mid in post["media_ids"]:
                media = self.db.get("media", mid)
                if not media:
                    raise ServiceError(f"الملف {mid} اتشال من المكتبة (أو من فولدر الموافقات)، فالبوست مينفعش يتنشر")
                if post["post_type"] != "reel":
                    urls.append(self.settings.public_url(self.feed_version(media)))
                else:
                    urls.append(self.settings.public_url(media["filename"]))
                stills.append(self.settings.public_url(media.get("thumb") or media["filename"]))
            if post["post_type"] == "image":
                ig_id = self.ig.publish_image(urls[0], caption)
            elif post["post_type"] == "carousel":
                ig_id = self.ig.publish_carousel(urls, caption)
            else:
                if not post.get("video_filename"):
                    raise ServiceError("Reel video has not been rendered")
                ig_id = self.ig.publish_reel(self.settings.public_url(post["video_filename"]), caption,
                                             cover_url=stills[0] if stills else None)
        except Exception as e:  # any error, or the post would stay "publishing" forever
            self.db.update("posts", post_id, status="failed", error=str(e) or type(e).__name__)
            raise ServiceError(str(e)) from e
        self.db.update("posts", post_id, status="published", ig_media_id=ig_id)
        self.publish_crossposts(post_id)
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


def save_jpeg(data: bytes, path: Path) -> None:
    """Instagram only accepts JPEG for image posts: upright, RGB, at most MAX_IMAGE_SIDE px."""
    with Image.open(io.BytesIO(data)) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
        img.save(path, "JPEG", quality=92)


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
