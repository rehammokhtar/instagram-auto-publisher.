"""FastAPI web app: dashboard, media library, post studio, competitors, trends, settings.

Run with:  uvicorn app.main:create_app --factory --port 8000
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .ai import AIError, ContentAI
from .config import load_settings
from .db import Database
from .generate import MediaGenerator
from .instagram import InstagramClient, InstagramError
from .services import NURSERY_PRESET, ServiceError, Services

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)
# httpx logs full request URLs at INFO, and Graph API URLs carry the access token.
logging.getLogger("httpx").setLevel(logging.WARNING)

BASE = Path(__file__).parent
BRAND_FIELDS = ["brand_name", "niche", "audience", "tone", "language", "region", "pillars", "goal", "contact"]
USER_ERRORS = (AIError, ServiceError, InstagramError)


def build_services() -> Services:
    settings = load_settings()
    db = Database(settings.db_path)
    ig = InstagramClient(settings.ig_user_id, settings.ig_access_token, settings.graph_api_version,
                         dry_run=settings.dry_run)
    generator = (MediaGenerator(settings.gemini_api_key, settings.gemini_image_model, settings.gemini_video_model,
                                tts_model=settings.gemini_tts_model, voice=settings.gemini_tts_voice,
                                music_model=settings.gemini_music_model)
                 if settings.gemini_api_key else None)
    return Services(settings, db, ContentAI(model=settings.claude_model), ig, generator)


def create_app(services: Services | None = None, start_scheduler: bool = True) -> FastAPI:
    svc = services or build_services()
    scheduler = BackgroundScheduler(timezone="UTC")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_scheduler:
            scheduler.add_job(svc.publish_due, "interval", seconds=60, id="publish_due",
                              max_instances=1, coalesce=True)
            if svc.settings.watch_dir or svc.settings.drive_folder_id:
                scheduler.add_job(svc.sync_sources, "interval", minutes=10, id="sync_sources",
                                  max_instances=1, coalesce=True, next_run_time=datetime.now(timezone.utc))
            if not svc.settings.dry_run:
                scheduler.add_job(svc.sync_insights, "interval", hours=6, id="sync_insights",
                                  max_instances=1, coalesce=True)
            scheduler.start()
            log.info("Scheduler started (dry_run=%s, auto_approve=%s)", svc.settings.dry_run,
                     svc.settings.auto_approve)
        yield
        if scheduler.running:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="Instagram Auto-Publisher", lifespan=lifespan)
    app.state.services = svc
    app.mount("/files", StaticFiles(directory=svc.settings.media_dir), name="files")
    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    templates = Jinja2Templates(directory=BASE / "templates")

    def render(request: Request, name: str, **ctx):
        ctx.update(settings=svc.settings, msg=request.query_params.get("msg"),
                   err=request.query_params.get("err"))
        return templates.TemplateResponse(request, name, ctx)

    def back(url: str, msg: str | None = None, err: str | None = None) -> RedirectResponse:
        sep = "&" if "?" in url else "?"
        if msg:
            url += f"{sep}msg={quote(msg)}"
        elif err:
            url += f"{sep}err={quote(err)}"
        return RedirectResponse(url, status_code=303)

    # ------------------------------------------------------------ dashboard

    @app.get("/")
    def dashboard(request: Request):
        posts = svc.db.query("SELECT * FROM posts ORDER BY COALESCE(scheduled_at, created_at) DESC")
        media = {m["id"]: m for m in svc.db.query("SELECT * FROM media")}
        return render(request, "dashboard.html", posts=posts, media=media,
                      brand_ready=bool(svc.brand_profile()))

    # ------------------------------------------------------------ settings

    @app.get("/settings")
    def settings_page(request: Request):
        saved = svc.db.get_setting("brand_saved") == "1"
        brand = {k: svc.db.get_setting(k) or ("" if saved else NURSERY_PRESET.get(k, "")) for k in BRAND_FIELDS}
        return render(request, "settings.html", brand=brand, saved=saved)

    @app.post("/settings")
    async def save_settings(request: Request):
        form = await request.form()
        for k in BRAND_FIELDS:
            svc.db.set_setting(k, str(form.get(k, "")).strip())
        svc.db.set_setting("brand_saved", "1")
        return back("/settings", msg="اتحفظ ✓")

    # ------------------------------------------------------------ media

    @app.get("/media")
    def media_page(request: Request):
        return render(request, "media.html", media=svc.visual_media(), audios=svc.audios(),
                      sources=bool(svc.settings.watch_dir or svc.settings.drive_folder_id))

    @app.post("/media/sync")
    def sync_now():
        r = svc.sync_sources()
        msg = f"اتسحب {r['added']} ملف جديد، واتشال {r['removed']}"
        if r["errors"]:
            return back("/media", err=msg + ". مشاكل: " + " | ".join(r["errors"][:5]))
        return back("/media", msg=msg + " ✓")

    @app.post("/media")
    def upload_media(files: list[UploadFile] = File(...), consent: str = Form("")):
        added, errors = 0, []
        for f in files:
            try:
                svc.add_media(f.filename or "upload", f.file.read(), consent=bool(consent))
                added += 1
            except USER_ERRORS as e:
                errors.append(str(e))
        if errors:
            return back("/media", err=f"اترفع {added}. مشاكل: " + " | ".join(errors))
        return back("/media", msg=f"اترفع {added} ملف واتحلل ✓")

    @app.post("/media/{media_id}/reanalyze")
    def reanalyze(media_id: int):
        svc.describe_media(media_id)
        return back("/media", msg="اتحلل تاني")

    @app.post("/media/{media_id}/edit")
    def edit_media(media_id: int, description: str = Form(...), tags: str = Form(""), consent: str = Form("")):
        svc.db.update("media", media_id, description=description.strip(),
                      tags=[t.strip() for t in tags.split(",") if t.strip()], consent=int(bool(consent)))
        return back("/media", msg="اتحفظ ✓")

    @app.post("/media/{media_id}/describe")
    def describe_track(media_id: int, description: str = Form(...)):
        svc.db.update("media", media_id, description=description.strip())
        return back("/media", msg="اتحفظ ✓")

    @app.post("/media/{media_id}/delete")
    def delete_media(media_id: int):
        svc.remove_media(media_id)
        return back("/media", msg="اتمسح")

    # ------------------------------------------------------------ posts

    @app.get("/posts/new")
    def new_post(request: Request, brief: str = "", post_type: str = "reel"):
        return render(request, "post_new.html", images=svc.usable_media(), audios=svc.audios(),
                      can_create=bool(svc.generator),
                      brief=brief, post_type=post_type)

    @app.post("/posts")
    def create_post(
        brief: str = Form(...),
        post_type: str = Form(...),
        scheduled_at: str = Form(""),
        tz_offset: int | None = Form(None),
        media_ids: list[int] = Form([]),
        audio_id: str = Form("auto"),
        allow_create: str = Form(""),
        voiceover: str = Form(""),
    ):
        music = None if audio_id in ("", "auto") else (0 if audio_id == "none" else int(audio_id))
        try:
            post_id = svc.create_post(brief, post_type, scheduled_at or None, media_ids, music, tz_offset,
                                      allow_create=bool(allow_create), voiceover=bool(voiceover))
        except USER_ERRORS as e:
            return back(f"/posts/new?post_type={post_type}&brief={quote(brief)}", err=str(e))
        return back(f"/posts/{post_id}", msg="البوست جاهز للمراجعة")

    @app.get("/posts/{post_id}")
    def post_detail(request: Request, post_id: int):
        post = svc.db.get("posts", post_id)
        if not post:
            return back("/", err="البوست مش موجود")
        media = {m["id"]: m for m in svc.visual_media()}
        return render(request, "post_detail.html", post=post, media=media, audios=svc.audios(),
                      can_voice=bool(svc.generator),
                      full_caption=svc.full_caption(post), uses_ai_media=svc.uses_generated_media(post))

    @app.post("/posts/{post_id}/edit")
    async def edit_post(request: Request, post_id: int):
        form = await request.form()
        post = svc.db.get("posts", post_id)
        updates = {
            "caption": str(form.get("caption", "")).strip(),
            "hashtags": [h.strip().lstrip("#") for h in str(form.get("hashtags", "")).replace(",", " ").split()
                         if h.strip()],
        }
        rerender = False
        if post["post_type"] == "reel":
            scenes = []
            for i, s in enumerate(post["reel_scenes"]):
                text = str(form.get(f"scene_text_{i}", s["text"]))
                secs = float(form.get(f"scene_seconds_{i}", s["seconds"]) or s["seconds"])
                vo = str(form.get(f"scene_vo_{i}", s.get("voiceover", ""))).strip()
                scenes.append({**s, "text": text, "seconds": min(max(secs, 1.0), 10.0), "voiceover": vo})
            music = str(form.get("music_id", post.get("audio_id") or ""))
            audio_id = int(music) if music.isdigit() and int(music) > 0 else None
            voice_on = int(bool(form.get("voiceover_on")))
            rerender = (scenes != post["reel_scenes"] or audio_id != post.get("audio_id")
                        or voice_on != (post.get("voiceover_on") or 0))
            updates.update(reel_scenes=scenes, audio_id=audio_id, voiceover_on=voice_on)
            if audio_id != post.get("audio_id"):
                updates["music_reason"] = None
        if post["status"] in ("published", "publishing"):
            return back(f"/posts/{post_id}", err="مينفعش تعدلي بوست اتنشر")
        svc.db.update("posts", post_id, **updates)
        if rerender:
            try:
                svc.render_reel(post_id)
            except ServiceError as e:
                return back(f"/posts/{post_id}", err=str(e))
        return back(f"/posts/{post_id}", msg="اتحفظ ✓" + (" والريل اتعمل تاني" if rerender else ""))

    @app.post("/posts/{post_id}/hook/{index}")
    def use_hook(post_id: int, index: int):
        try:
            svc.use_hook(post_id, index)
        except ServiceError as e:
            return back(f"/posts/{post_id}", err=str(e))
        return back(f"/posts/{post_id}", msg="الـ hook اتغير ✓")

    @app.post("/posts/{post_id}/approve")
    def approve_post(post_id: int, scheduled_at: str = Form(""), tz_offset: int | None = Form(None)):
        svc.approve(post_id, scheduled_at or None, tz_offset)
        return back(f"/posts/{post_id}", msg="اتوافق عليه. هيتنشر أوتوماتيك في معاده ✓")

    @app.post("/posts/{post_id}/unapprove")
    def unapprove_post(post_id: int):
        post = svc.db.get("posts", post_id)
        if post and post["status"] in ("approved", "failed"):
            svc.db.update("posts", post_id, status="draft")
        return back(f"/posts/{post_id}", msg="رجع draft")

    @app.post("/posts/{post_id}/publish")
    def publish_now(post_id: int):
        post = svc.db.get("posts", post_id)
        if post and post["status"] in ("draft", "failed"):
            svc.approve(post_id, None)
        try:
            ig_id = svc.publish(post_id)
        except ServiceError as e:
            return back(f"/posts/{post_id}", err=f"النشر فشل: {e}")
        return back(f"/posts/{post_id}", msg=f"اتنشر ✓ ({ig_id})")

    @app.post("/posts/{post_id}/delete")
    def delete_post(post_id: int):
        post = svc.db.get("posts", post_id)
        if post and post.get("video_filename"):
            (svc.settings.media_dir / post["video_filename"]).unlink(missing_ok=True)
        svc.db.delete("posts", post_id)
        return back("/", msg="اتمسح")

    # ------------------------------------------------------------ competitors

    @app.get("/competitors")
    def competitors_page(request: Request):
        return render(request, "competitors.html",
                      competitors=svc.db.query("SELECT * FROM competitors ORDER BY username"),
                      report=svc.db.latest_report("competitors"))

    @app.post("/competitors")
    def add_competitor(username: str = Form(...)):
        for name in username.replace(",", " ").split():
            name = name.strip().lstrip("@")
            if name and not svc.db.query("SELECT id FROM competitors WHERE username = ?", (name,)):
                svc.db.insert("competitors", username=name)
        return back("/competitors", msg="اتضاف")

    @app.post("/competitors/{cid}/delete")
    def delete_competitor(cid: int):
        svc.db.delete("competitors", cid)
        return back("/competitors")

    @app.post("/competitors/analyze")
    def run_competitors():
        try:
            svc.analyze_competitors()
        except USER_ERRORS as e:
            return back("/competitors", err=str(e))
        return back("/competitors", msg="التحليل خلص ✓")

    # ------------------------------------------------------------ trends

    @app.get("/trends")
    def trends_page(request: Request):
        report = svc.db.latest_report("trends")
        seeds = ", ".join(report["data"].get("seed_hashtags", [])) if report else ""
        return render(request, "trends.html", report=report, seeds=seeds)

    @app.post("/trends/analyze")
    def run_trends(hashtags: str = Form("")):
        seeds = [h.strip().lstrip("#") for h in hashtags.replace(",", " ").split() if h.strip()]
        try:
            svc.analyze_trends(seeds)
        except USER_ERRORS as e:
            return back("/trends", err=str(e))
        return back("/trends", msg="التريندات اتحدثت ✓")

    return app
