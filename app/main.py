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
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import analytics
from . import channels as channels_mod
from . import skills as skills_mod
from .ai import AIError, ContentAI
from .auth import COOKIE, SESSION_DAYS, Auth, login_page, redirect_to_login
from .config import load_settings
from .db import Database
from .generate import MediaGenerator
from .instagram import InstagramClient, InstagramError
from .services import NURSERY_PRESET, VOICES, ServiceError, Services

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)
# httpx logs full request URLs at INFO, and Graph API URLs carry the access token.
logging.getLogger("httpx").setLevel(logging.WARNING)

BASE = Path(__file__).parent
BRAND_FIELDS = ["app_name", "brand_name", "brand_spellings", "niche", "audience", "tone", "language", "region", "pillars", "goal", "contact"]
USER_ERRORS = (AIError, ServiceError, InstagramError, channels_mod.ChannelError)


def build_services() -> Services:
    settings = load_settings()
    db = Database(settings.db_path)
    ig = InstagramClient(settings.ig_user_id, settings.ig_access_token, settings.graph_api_version,
                         dry_run=settings.dry_run)
    generator = (MediaGenerator(settings.gemini_api_key, settings.gemini_image_model, settings.gemini_video_model,
                                tts_model=settings.gemini_tts_model, voice=settings.gemini_tts_voice,
                                music_model=settings.gemini_music_model)
                 if settings.gemini_api_key else None)
    others = {}
    if settings.openai_api_key:
        from .ai_openai import OpenAIContentAI
        others["openai"] = OpenAIContentAI(model=settings.openai_model)
    if settings.gemini_api_key:
        from .ai_gemini import GeminiContentAI
        others["gemini"] = GeminiContentAI(settings.gemini_api_key, model=settings.gemini_text_model)
    return Services(settings, db, ContentAI(model=settings.claude_model), ig, generator, other_ais=others)


def create_app(services: Services | None = None, start_scheduler: bool = True) -> FastAPI:
    svc = services or build_services()
    scheduler = BackgroundScheduler(timezone="UTC")

    def sync_numbers():
        try:
            svc.sync_insights()
            svc.sync_account()
        except Exception:  # a failed sync must never stop the scheduler
            log.exception("Syncing Instagram numbers failed")
        try:
            svc.sync_comments()
            svc.sync_dms()
        except Exception:
            log.exception("Syncing the inbox failed")

    def auto_plan():
        from . import cloud  # nightly: research weekly, create posts for empty slots (same logic as GitHub mode)
        try:
            for note in cloud.plan(svc):
                log.info("Auto plan: %s", note)
        except Exception:
            log.exception("Auto plan failed")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_scheduler:
            scheduler.add_job(svc.publish_due, "interval", seconds=60, id="publish_due",
                              max_instances=1, coalesce=True)
            if svc.settings.watch_dir or svc.settings.drive_folder_id:
                scheduler.add_job(svc.sync_sources, "interval", minutes=10, id="sync_sources",
                                  max_instances=1, coalesce=True, next_run_time=datetime.now(timezone.utc))
            if not svc.settings.dry_run:
                scheduler.add_job(sync_numbers, "interval", hours=6, id="sync_insights",
                                  max_instances=1, coalesce=True, next_run_time=datetime.now(timezone.utc))
            if svc.settings.auto_plan:
                scheduler.add_job(auto_plan, "cron", hour=2, minute=17, id="auto_plan",
                                  max_instances=1, coalesce=True)
            scheduler.start()
            log.info("Scheduler started (dry_run=%s, auto_approve=%s)", svc.settings.dry_run,
                     svc.settings.auto_approve)
        yield
        if scheduler.running:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="Instagram Auto-Publisher", lifespan=lifespan)
    app.state.services = svc
    app.state.scheduler = scheduler
    auth = Auth(svc.settings.app_password, svc.settings.app_secret)
    if not auth.enabled:
        log.warning("APP_PASSWORD is not set: the web app has no login. Set it before putting the app online.")

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        if not auth.allowed(request):
            if request.method == "GET":
                return redirect_to_login(request)
            return PlainTextResponse("Login required", status_code=401)
        return await call_next(request)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/login")
    def login_form(next: str = "/"):
        return login_page(next)

    @app.post("/login")
    def login(request: Request, password: str = Form(""), next: str = Form("/")):
        ok = auth.check_password(password) if auth.enabled else True
        if ok is None:
            return login_page(next, "محاولات كتير غلط. استني دقيقة وجربي تاني.")
        if not ok:
            return login_page(next, "كلمة السر غلط")
        target = next if next.startswith("/") and not next.startswith("//") else "/"
        resp = RedirectResponse(target, status_code=303)
        resp.set_cookie(COOKIE, auth.make_cookie(), max_age=SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=request.url.scheme == "https"
                        or request.headers.get("x-forwarded-proto") == "https")
        return resp

    @app.post("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp
    app.mount("/files", StaticFiles(directory=svc.settings.media_dir), name="files")
    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    templates = Jinja2Templates(directory=BASE / "templates")

    def render(request: Request, name: str, **ctx):
        ctx.update(settings=svc.settings, app_name=svc.db.get_setting("app_name") or "Auto-Publisher",
                   msg=request.query_params.get("msg"),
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
        followers = svc.db.query("SELECT followers FROM account_stats ORDER BY day DESC LIMIT 1")
        summary = {"drafts": sum(p["status"] == "draft" for p in posts),
                   "upcoming": sum(p["status"] == "approved" for p in posts),
                   "failed": sum(p["status"] == "failed" for p in posts),
                   "followers": followers[0]["followers"] if followers else None, **inbox_counts()}
        return render(request, "dashboard.html", posts=posts, media=media, summary=summary,
                      brand_ready=bool(svc.brand_profile()))

    # ------------------------------------------------------------ performance

    @app.get("/performance")
    def performance_page(request: Request, days: int = 30):
        days = days if days in (7, 30, 90) else 30
        d = analytics.dashboard(svc.db, days)
        return render(request, "performance.html", d=d, types=analytics.bars(
            [{**t, "value": t["engagement"]} for t in d["types"]]),
            weekdays=analytics.bars(d["weekdays"]), hours=analytics.bars(d["hours"]), tz=analytics.local_tz())

    @app.post("/performance/sync")
    def performance_sync():
        try:
            svc.sync_insights()
            r = svc.sync_account()
        except USER_ERRORS as e:
            return back("/performance", err=str(e))
        return back("/performance", msg=f"اتحدث ✓ ({r['posts']} بوست، {r['followers']} متابع)")

    # ------------------------------------------------------------ inbox

    @app.get("/inbox")
    def inbox_page(request: Request, tab: str = "comments", all: int = 0):
        tab = tab if tab in ("comments", "dms") else "comments"
        only_open = "" if all else " WHERE replied = 0 AND hidden = 0"
        comments = svc.db.query(f"SELECT * FROM comments{only_open} ORDER BY timestamp DESC LIMIT 100")
        threads = svc.db.query(("SELECT * FROM dm_threads" + ("" if all else " WHERE last_from_me = 0"))
                               + " ORDER BY updated_time DESC LIMIT 50")
        media = {m["id"]: m for m in svc.db.query("SELECT id, caption, permalink FROM ig_media")}
        return render(request, "inbox.html", tab=tab, show_all=bool(all), comments=comments, threads=threads,
                      media=media, synced=bool(svc.db.query("SELECT 1 FROM comments LIMIT 1")),
                      **inbox_counts())

    def inbox_counts() -> dict:
        return {"waiting_comments": svc.db.query(
                    "SELECT COUNT(*) AS n FROM comments WHERE replied = 0 AND hidden = 0")[0]["n"],
                "waiting_dms": svc.db.query("SELECT COUNT(*) AS n FROM dm_threads WHERE last_from_me = 0")[0]["n"]}

    @app.post("/inbox/sync")
    def inbox_sync(tab: str = "comments"):
        try:
            n = svc.sync_comments()
            d = svc.sync_dms()
        except USER_ERRORS as e:
            return back(f"/inbox?tab={tab}", err=str(e))
        return back(f"/inbox?tab={tab}", msg=f"اتحدث ✓ ({n} كومنت، {d} محادثة)")

    @app.post("/inbox/comments/{cid}/suggest")
    def comment_suggest(cid: str):
        try:
            svc.suggest_comment_reply(cid)
        except USER_ERRORS as e:
            return back("/inbox", err=str(e))
        return back("/inbox", msg="الرد المقترح جاهز. راجعيه وابعتيه ✓")

    @app.post("/inbox/comments/{cid}/reply")
    def comment_reply(cid: str, text: str = Form("")):
        try:
            svc.reply_to_comment(cid, text)
        except USER_ERRORS as e:
            return back("/inbox", err=str(e))
        return back("/inbox", msg="الرد اتبعت ✓")

    @app.post("/inbox/comments/{cid}/hide")
    def comment_hide(cid: str):
        try:
            svc.hide_comment(cid)
        except USER_ERRORS as e:
            return back("/inbox", err=str(e))
        return back("/inbox", msg="الكومنت اتخفى ✓")

    @app.post("/inbox/dms/{tid}/suggest")
    def dm_suggest(tid: str):
        try:
            svc.suggest_dm_reply(tid)
        except USER_ERRORS as e:
            return back("/inbox?tab=dms", err=str(e))
        return back("/inbox?tab=dms", msg="الرد المقترح جاهز ✓")

    @app.post("/inbox/dms/{tid}/reply")
    def dm_reply(tid: str, text: str = Form("")):
        try:
            svc.send_dm_reply(tid, text)
        except USER_ERRORS as e:
            return back("/inbox?tab=dms", err=str(e))
        return back("/inbox?tab=dms", msg="الرسالة اتبعتت ✓")

    # ------------------------------------------------------------ agent chat

    AGENT_EXAMPLES = ["إيه أحسن بوست عندي الشهر ده وليه نجح؟", "اقترحي عليا 5 افكار بوستات للأسبوع الجاي",
                      "أنشر إمتى وأنهي نوع بوست أكتر؟", "لخصيلي الكومنتات والرسايل المستنية"]

    @app.get("/agent")
    def agent_page(request: Request):
        messages = svc.db.query("SELECT * FROM chat_messages ORDER BY id DESC LIMIT 40")[::-1]
        return render(request, "agent.html", messages=messages, examples=AGENT_EXAMPLES)

    @app.post("/agent")
    def agent_ask(question: str = Form("")):
        try:
            svc.ask_agent(question)
        except USER_ERRORS as e:
            return back("/agent", err=str(e))
        return back("/agent")

    @app.post("/agent/clear")
    def agent_clear():
        with svc.db.connect() as conn:
            conn.execute("DELETE FROM chat_messages")
        return back("/agent", msg="اتمسحت ✓")

    @app.post("/settings/ai")
    def save_ai_provider(provider: str = Form("claude")):
        if provider not in svc.ais:
            return back("/settings", err="الـ AI ده مش متوصل. ضيفي المفتاح بتاعه في .env الأول.")
        svc.db.set_setting("ai_provider", provider)
        return back("/settings", msg=f"الكتابة دلوقتي بـ {svc.PROVIDERS[provider]} ✓")

    # ------------------------------------------------------------ LinkedIn & TikTok

    def redirect_uri(platform: str) -> str:
        return f"{svc.settings.public_base_url.rstrip('/')}/connect/{platform}/callback"

    def new_state(platform: str) -> str:
        import secrets
        state = secrets.token_urlsafe(24)
        svc.db.set_setting(f"oauth_state_{platform}", state)
        return state

    def state_ok(platform: str, state: str) -> bool:
        import hmac
        expected = svc.db.get_setting(f"oauth_state_{platform}")
        svc.db.set_setting(f"oauth_state_{platform}", "")
        return bool(expected) and hmac.compare_digest(expected, state or "")

    @app.get("/channels")
    def channels_page(request: Request):
        s = svc.settings
        rows = {p: svc.channel(p) for p in channels_mod.PLATFORMS}
        return render(request, "channels.html", channels=rows, platforms=channels_mod.PLATFORMS,
                      ready={"linkedin": bool(s.linkedin_client_id and s.linkedin_client_secret),
                             "tiktok": bool(s.tiktok_client_key and s.tiktok_client_secret)},
                      redirect={p: redirect_uri(p) for p in channels_mod.PLATFORMS}, now=datetime.now().timestamp())

    @app.get("/connect/linkedin")
    def connect_linkedin():
        s = svc.settings
        if not s.linkedin_client_id:
            return back("/channels", err="ضيفي LINKEDIN_CLIENT_ID و LINKEDIN_CLIENT_SECRET الأول")
        return RedirectResponse(channels_mod.linkedin_auth_url(s.linkedin_client_id, redirect_uri("linkedin"),
                                                               new_state("linkedin"), bool(s.linkedin_org_id)))

    @app.get("/connect/linkedin/callback")
    def linkedin_callback(code: str = "", state: str = "", error_description: str = ""):
        if error_description or not code:
            return back("/channels", err=f"LinkedIn: {error_description or 'اتلغى'}")
        if not state_ok("linkedin", state):
            return back("/channels", err="الربط انتهت صلاحيته، جربي تاني")
        s = svc.settings
        try:
            auth = channels_mod.linkedin_exchange(code, s.linkedin_client_id, s.linkedin_client_secret,
                                                  redirect_uri("linkedin"))
        except channels_mod.ChannelError as e:
            return back("/channels", err=str(e))
        svc.save_channel("linkedin", auth["name"], auth)
        return back("/channels", msg=f"LinkedIn اتربط ✓ ({auth['name']})")

    @app.get("/connect/tiktok")
    def connect_tiktok():
        s = svc.settings
        if not s.tiktok_client_key:
            return back("/channels", err="ضيفي TIKTOK_CLIENT_KEY و TIKTOK_CLIENT_SECRET الأول")
        return RedirectResponse(channels_mod.tiktok_auth_url(s.tiktok_client_key, redirect_uri("tiktok"),
                                                             new_state("tiktok")))

    @app.get("/connect/tiktok/callback")
    def tiktok_callback(code: str = "", state: str = "", error_description: str = ""):
        if error_description or not code:
            return back("/channels", err=f"TikTok: {error_description or 'اتلغى'}")
        if not state_ok("tiktok", state):
            return back("/channels", err="الربط انتهت صلاحيته، جربي تاني")
        s = svc.settings
        try:
            auth = channels_mod.tiktok_token(s.tiktok_client_key, s.tiktok_client_secret, code=code,
                                             redirect_uri=redirect_uri("tiktok"))
            svc.save_channel("tiktok", "TikTok", auth)
            info = svc.tiktok_client().creator_info()
            svc.save_channel("tiktok", info.get("creator_nickname") or info.get("creator_username") or "TikTok", auth)
        except channels_mod.ChannelError as e:
            return back("/channels", err=str(e))
        return back("/channels", msg="TikTok اتربط ✓")

    @app.post("/channels/{platform}/disconnect")
    def disconnect_channel(platform: str):
        with svc.db.connect() as conn:
            conn.execute("DELETE FROM channels WHERE platform = ?", (platform,))
        return back("/channels", msg="اتفصل")

    @app.post("/posts/{post_id}/crosspost/{platform}")
    async def add_crosspost(request: Request, post_id: int, platform: str):
        form = await request.form()
        opts = {k: str(form.get(k)) for k in ("privacy_level",) if form.get(k)}
        opts.update({k: True for k in ("disable_comment", "disable_duet", "disable_stitch") if form.get(k)})
        try:
            svc.add_crosspost(post_id, platform, opts)
        except USER_ERRORS as e:
            return back(f"/posts/{post_id}", err=str(e))
        return back(f"/posts/{post_id}#channels", msg="الكابشن اتكتب للمنصة. راجعيه ✓")

    @app.post("/crossposts/{cid}/edit")
    async def edit_crosspost(request: Request, cid: int):
        cp = svc.db.get("crossposts", cid)
        if not cp:
            return back("/", err="مش موجود")
        form = await request.form()
        opts = dict(cp["options"] or {})
        if form.get("privacy_level") is not None:
            opts["privacy_level"] = str(form.get("privacy_level"))
        for k in ("disable_comment", "disable_duet", "disable_stitch"):
            opts[k] = bool(form.get(k))
        opts["hashtags"] = [h.strip().lstrip("#") for h in str(form.get("hashtags", "")).split() if h.strip()]
        svc.db.update("crossposts", cid, caption=str(form.get("caption") or cp["caption"]).strip(), options=opts)
        return back(f"/posts/{cp['post_id']}#channels", msg="اتحفظ ✓")

    @app.post("/crossposts/{cid}/publish")
    def publish_crosspost(cid: int):
        cp = svc.db.get("crossposts", cid)
        if not cp:
            return back("/", err="مش موجود")
        try:
            remote = svc.publish_crosspost(cid)
        except USER_ERRORS as e:
            return back(f"/posts/{cp['post_id']}#channels", err=str(e))
        return back(f"/posts/{cp['post_id']}#channels", msg=f"اتنشر ✓ ({remote})")

    @app.post("/crossposts/{cid}/delete")
    def delete_crosspost(cid: int):
        cp = svc.db.get("crossposts", cid)
        if cp and cp["status"] != "published":
            svc.db.delete("crossposts", cid)
        return back(f"/posts/{cp['post_id'] if cp else ''}#channels")

    # ------------------------------------------------------------ skills & more

    @app.get("/more")
    def more_page(request: Request):
        return render(request, "more.html")

    @app.get("/skills")
    def skills_page(request: Request):
        rows = svc.db.query("SELECT * FROM skills ORDER BY id")
        usage = {t: sum(len(r["content"]) for r in rows if r["enabled"] and t in (r["targets"] or []))
                 for t in skills_mod.TARGETS}
        return render(request, "skills.html", skills=rows, targets=skills_mod.TARGETS, usage=usage,
                      limit=skills_mod.MAX_TARGET_CHARS)

    @app.post("/skills")
    async def add_skill(request: Request):
        form = await request.form()
        targets = form.getlist("targets")
        upload, url, text = form.get("file"), str(form.get("url") or "").strip(), str(form.get("text") or "")
        try:
            if upload is not None and getattr(upload, "filename", ""):
                data = await upload.read()
                name = upload.filename
                parsed = (skills_mod.parse_zip(data) if name.lower().endswith(".zip") else
                          skills_mod.parse_markdown(data.decode("utf-8", errors="replace"),
                                                    fallback_name=name.rsplit(".", 1)[0]))
                source = name
            elif url:
                parsed, source = skills_mod.fetch(url), url
            elif text.strip():
                parsed, source = skills_mod.parse_markdown(text), ""
            else:
                return back("/skills", err="ارفعي ملف أو حطي لينك أو الصقي النص")
        except skills_mod.SkillError as e:
            return back("/skills", err=str(e))
        svc.add_skill(parsed, targets, source)
        return back("/skills", msg=f"المهارة «{parsed.name}» اتضافت ✓")

    @app.post("/skills/{sid}/toggle")
    def toggle_skill(sid: int):
        s = svc.db.get("skills", sid)
        if s:
            svc.db.update("skills", sid, enabled=0 if s["enabled"] else 1)
        return back("/skills")

    @app.post("/skills/{sid}/edit")
    async def edit_skill(request: Request, sid: int):
        form = await request.form()
        content = str(form.get("content") or "").strip()
        if not content:
            return back("/skills", err="التعليمات فاضية")
        if len(content) > skills_mod.MAX_SKILL_CHARS:
            return back("/skills", err="المهارة طويلة أوي")
        targets = [t for t in form.getlist("targets") if t in skills_mod.TARGETS] or ["posts"]
        svc.db.update("skills", sid, name=str(form.get("name") or "skill").strip()[:80], content=content,
                      targets=targets)
        return back("/skills", msg="اتحفظت ✓")

    @app.post("/skills/{sid}/delete")
    def delete_skill(sid: int):
        svc.db.delete("skills", sid)
        return back("/skills", msg="اتمسحت")

    # ------------------------------------------------------------ settings

    @app.get("/settings")
    def settings_page(request: Request):
        saved = svc.db.get_setting("brand_saved") == "1"
        brand = {k: svc.db.get_setting(k) or ("" if saved else NURSERY_PRESET.get(k, "")) for k in BRAND_FIELDS}
        return render(request, "settings.html", brand=brand, saved=saved, providers=svc.PROVIDERS,
                      voices=VOICES, voice=svc.tts_voice(),
                      available=list(svc.ais), current=svc.ai_provider,
                      models={"claude": svc.settings.claude_model, "openai": svc.settings.openai_model,
                              "gemini": svc.settings.gemini_text_model}, keys=svc.PROVIDER_KEYS)

    @app.post("/settings")
    async def save_settings(request: Request):
        form = await request.form()
        for k in BRAND_FIELDS:
            svc.db.set_setting(k, str(form.get(k, "")).strip())
        if str(form.get("tts_voice", "")) in VOICES:
            svc.db.set_setting("tts_voice", str(form.get("tts_voice")))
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
        crossposts = {c["platform"]: c for c in svc.db.query("SELECT * FROM crossposts WHERE post_id = ?",
                                                              (post_id,))}
        connected = [p for p in channels_mod.PLATFORMS if svc.channel(p)]
        tiktok_privacy, tiktok_err = [], ""
        if "tiktok" in connected and post["post_type"] == "reel" and \
                crossposts.get("tiktok", {}).get("status") != "published":
            try:  # TikTok requires showing the creator's current options; the owner must pick one
                tiktok_privacy = svc.tiktok_client().creator_info().get("privacy_level_options") or []
            except channels_mod.ChannelError as e:
                tiktok_err = str(e)
        return render(request, "post_detail.html", post=post, media=media, audios=svc.audios(),
                      crossposts=crossposts, connected=connected, platforms=channels_mod.PLATFORMS,
                      tiktok_privacy=tiktok_privacy, tiktok_err=tiktok_err,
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
