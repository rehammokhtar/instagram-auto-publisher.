import io
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.ai import (AccountInsight, CompetitorReport, ContentAI, ImageAnalysis, PostDraft, PostIdea,
                    QualityReview, ReelScene, Trend, TrendReport, VideoAnalysis, VideoMoment, ViralBreakdown,
                    NewVisual)
from app.generate import GenerationError, MediaGenerator
from app.sources import DriveSource, FolderSource
from app.config import Settings
from app.db import Database
from app.instagram import InstagramClient, InstagramError, mark_outliers
from app.main import create_app
from app.services import ServiceError, Services, normalize_time


class FakeAI(ContentAI):
    """Stands in for Claude so tests are free and deterministic."""

    def __init__(self, scores=(9,)):
        super().__init__(client=object())
        self.last_library = None
        self.children = False
        self.scores = list(scores)   # one review score per generation
        self.feedback_seen = []
        self.generations = 0
        self.plan = []          # NewVisual list Claude "asks" to create
        self.budget_seen = None

    def analyze_image(self, path, brand):
        return ImageAnalysis(description=f"photo {path.name[:6]}", tags=["red", "bag"], best_use="product shot",
                             children_faces_visible=self.children)

    def generate_post(self, brief, post_type, brand, library, trends=None, preferred_media_ids=None,
                      performance_notes="", viral_formulas=None, feedback=None, max_new_images=0,
                      max_new_videos=0, music_library=None, voiceover=False, can_create_music=False):
        self.can_create_music_seen = can_create_music
        self.music_seen, self.voiceover_seen = music_library, voiceover
        self.last_library = library
        self.feedback_seen.append(feedback)
        self.generations += 1
        self.budget_seen = (max_new_images, max_new_videos)
        ids = [-(i + 1) for i in range(len(self.plan))] + (
            list(preferred_media_ids) if preferred_media_ids else [m["id"] for m in library])
        draft = PostDraft(
            hook_options=[f"hook {n}" for n in range(10)], chosen_hook="Hook!",
            caption=f"Hook! {brief}\nbody v{self.generations}", hashtags=["#style", "fashion eg"],
            media_ids=ids + [999], new_visuals=list(self.plan),
            music_id=(music_library[0]["id"] if music_library else 0), music_reason="calm fits",
            music_prompt="" if (music_library or not can_create_music) else "soft ukulele 90 BPM",
            reel_scenes=[ReelScene(media_id=i, start=50, text=f"مشهد {n}", seconds=1.5,
                                   voiceover=f"كلام المشهد {n}" if voiceover else "") for n, i in enumerate(ids)]
            + [ReelScene(media_id=999, start=0, text="bad", seconds=2, voiceover="")],
            reasoning="test",
        )
        draft = self._validate_media(draft, post_type, library, max_new_images, max_new_videos)
        if post_type != "reel":
            draft.music_id = 0
        return draft

    def analyze_video(self, frames, duration, brand):
        self.video_frames = frames
        return VideoAnalysis(description="kids painting", tags=["art"], best_use="reel",
                             children_faces_visible=self.children,
                             best_moments=[VideoMoment(start=0.5, end=2, what="splash")])

    def review_post(self, draft, post_type, brand):
        n = self.scores.pop(0) if len(self.scores) > 1 else self.scores[0]
        return QualityReview(hook=n, value=n, shareability=n, clarity=n, cta=n, fixes=[f"fix for {n}"],
                             verdict="v")

    def analyze_competitors(self, snapshots, brand):
        return CompetitorReport(
            summary="ok", opportunities=["reels"],
            viral_breakdowns=[ViralBreakdown(username="rival", permalink="https://ig/p/1", times_median=3,
                                             hook="h", structure="s", emotion="e", why_it_worked="w",
                                             how_we_adapt="a")],
            accounts=[AccountInsight(username=s["username"], content_themes=["a"], best_formats=["reel"],
                                     posting_frequency="daily", what_works=["x"], weaknesses=["y"])
                      for s in snapshots],
            post_ideas=[PostIdea(title="t", format="reel", hook="h", brief="b")],
        )

    def suggest_reply(self, message, context, brand, kind="comment"):
        from app.ai import ReplySuggestion
        self.reply_context = context
        return ReplySuggestion(reply=f"رد على: {message}", category="question", needs_human="بكام" in message,
                               note="السعر مش موجود" if "بكام" in message else "")

    def adapt_caption(self, caption, hashtags, platform, brand):
        from app.ai import AdaptedCaption
        return AdaptedCaption(text=f"[{platform}] {caption.splitlines()[0]}", hashtags=["kids", platform])

    def agent_chat(self, question, history, context, brand):
        from app.ai import ChatReply
        self.chat_seen = (question, list(history), context)
        ideas = [PostIdea(title="فكرة", format="reel", hook="h", brief="brief from chat")] if "افكار" in question else []
        return ChatReply(answer=f"إجابة: {question}", post_ideas=ideas)

    def research_trends_web(self, brand, seeds):
        return "notes"

    def analyze_trends(self, brand, web_notes, hashtag_data):
        return TrendReport(summary="hot", trends=[Trend(name="n", why_now="w", how_to_use="u")],
                           hashtags_to_use=["eg"], post_ideas=[])


class GraphMock:
    """Records Graph API calls and returns plausible responses."""

    def __init__(self):
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/", 2)[-1]
        params = dict(request.url.params) if request.method == "GET" else dict(
            httpx.QueryParams(request.content.decode()))
        self.calls.append((request.method, path, params))
        if path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "IG_PUBLISHED"})
        if path.endswith("/media") and request.method == "POST":
            return httpx.Response(200, json={"id": f"C{len(self.calls)}"})
        if path.startswith("C"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if path.endswith("/insights"):
            return httpx.Response(200, json={"data": [
                {"name": "reach", "values": [{"value": 1000}]}, {"name": "saved", "values": [{"value": 40}]},
                {"name": "shares", "values": [{"value": 12}]},
                {"name": "total_interactions", "values": [{"value": 150}]}]})
        if "business_discovery" in params.get("fields", ""):
            if "ghost" in params["fields"]:
                return httpx.Response(400, json={"error": {"message": "not a business account"}})
            return httpx.Response(200, json={"business_discovery": {
                "username": "rival", "followers_count": 1000,
                "media": {"data": [{"caption": "hi", "like_count": 90, "comments_count": 10}]}}})
        if path == "123" and "followers_count" in params.get("fields", ""):
            self.followers = getattr(self, "followers", 1000) + 10
            return httpx.Response(200, json={"username": "nursery", "followers_count": self.followers,
                                             "follows_count": 50, "media_count": 2})
        if path == "123/media" and request.method == "GET":
            return httpx.Response(200, json={"data": [
                {"id": "IG_PUBLISHED", "caption": "From the app\nmore", "media_type": "IMAGE",
                 "media_product_type": "FEED", "permalink": "https://ig/p/a", "timestamp": "2026-11-20T17:30:00+0000",
                 "like_count": 100, "comments_count": 8, "media_url": "https://cdn/a.jpg"},
                {"id": "MANUAL1", "caption": "Posted by hand", "media_type": "VIDEO", "media_product_type": "REELS",
                 "permalink": "https://ig/p/b", "timestamp": "2026-11-22T09:00:00+0000", "like_count": 40,
                 "comments_count": 2, "thumbnail_url": "https://cdn/b.jpg"}]})
        if path.endswith("/comments") and request.method == "GET":
            if path.startswith("MANUAL1"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": [
                {"id": "cm1", "text": "بكام الاشتراك؟", "username": "mama1", "timestamp": "2026-11-21T10:00:00+0000"},
                {"id": "cm2", "text": "شكرا ليكم", "username": "mama2", "timestamp": "2026-11-21T11:00:00+0000",
                 "replies": {"data": [{"id": "r9", "text": "العفو ❤️", "username": "nursery"}]}},
                {"id": "cm3", "text": "our own", "username": "nursery", "timestamp": "2026-11-21T12:00:00+0000"}]})
        if path.endswith("/replies") and request.method == "POST":
            return httpx.Response(200, json={"id": "R1"})
        if path.startswith("cm") and request.method == "POST" and "hide" in params:
            return httpx.Response(200, json={"success": True})
        if path == "PAGE1/conversations":
            return httpx.Response(200, json={"data": [{
                "id": "t1", "updated_time": "2026-11-22T08:00:00+0000",
                "participants": {"data": [{"username": "nursery", "id": "1"}, {"username": "dad1", "id": "IGSID7"}]},
                "messages": {"data": [
                    {"id": "m2", "message": "فيه مكان لبنتي؟", "from": {"username": "dad1"},
                     "created_time": "2026-11-22T08:00:00+0000"},
                    {"id": "m1", "message": "السلام عليكم", "from": {"username": "dad1"},
                     "created_time": "2026-11-22T07:59:00+0000"}]}}]})
        if path == "PAGE1/messages" and request.method == "POST":
            return httpx.Response(200, json={"message_id": "M1"})
        if path == "ig_hashtag_search":
            return httpx.Response(200, json={"data": [{"id": "H1"}]})
        if path == "H1/top_media":
            return httpx.Response(200, json={"data": [{"caption": "trend", "like_count": 5}]})
        return httpx.Response(404, json={"error": {"message": f"unexpected {path}"}})


def make_image(color="red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), color).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def env(tmp_path):
    settings = Settings(data_dir=tmp_path, ig_user_id="123", ig_access_token="tok", graph_api_version="v23.0",
                        public_base_url="https://pub.example", dry_run=False, auto_approve=False)
    graph = GraphMock()
    ig = InstagramClient("123", "tok", http=httpx.Client(transport=httpx.MockTransport(graph)), poll_interval=0)
    svc = Services(settings, Database(settings.db_path), FakeAI(), ig)
    svc.db.set_setting("brand_name", "Test Brand")
    return svc, graph


def test_upload_converts_to_jpeg_and_describes(env):
    svc, _ = env
    mid = svc.add_media("p.png", make_image())
    m = svc.db.get("media", mid)
    assert m["filename"].endswith(".jpg")
    assert m["description"].startswith("photo") and m["tags"] == ["red", "bag"]
    with Image.open(svc.settings.media_dir / m["filename"]) as img:
        assert img.format == "JPEG"


def test_rejects_unknown_file(env):
    svc, _ = env
    with pytest.raises(Exception):
        svc.add_media("notes.txt", b"hello")


def test_carousel_post_drops_invalid_media_and_publishes(env):
    svc, graph = env
    ids = [svc.add_media(f"{c}.png", make_image(c)) for c in ("red", "blue")]
    pid = svc.create_post("new bag", "carousel")
    post = svc.db.get("posts", pid)
    assert sorted(post["media_ids"]) == ids  # 999 (hallucinated id) removed
    assert post["hashtags"] == ["style", "fashioneg"]
    svc.approve(pid, None)
    assert svc.publish(pid) == "IG_PUBLISHED"
    assert svc.db.get("posts", pid)["status"] == "published"
    parent = [c for c in graph.calls if c[2].get("media_type") == "CAROUSEL"][0]
    assert len(parent[2]["children"].split(",")) == 2
    assert "#style" in parent[2]["caption"]
    child_urls = [c[2]["image_url"] for c in graph.calls if "image_url" in c[2]]
    assert all(u.startswith("https://pub.example/files/") for u in child_urls)


def test_publish_requires_approval_and_is_not_repeated(env):
    svc, _ = env
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    with pytest.raises(Exception):
        svc.publish(pid)  # still a draft
    svc.approve(pid, None)
    svc.publish(pid)
    with pytest.raises(Exception):
        svc.publish(pid)  # already published


def test_reel_is_rendered_and_published_as_reels(env):
    svc, graph = env
    for c in ("red", "green"):
        svc.add_media(f"{c}.png", make_image(c))
    pid = svc.create_post("reel brief", "reel")
    post = svc.db.get("posts", pid)
    video = svc.settings.media_dir / post["video_filename"]
    assert video.exists() and video.stat().st_size > 10_000
    assert len(post["reel_scenes"]) == 2
    svc.approve(pid, None)
    svc.publish(pid)
    reel = [c for c in graph.calls if c[2].get("media_type") == "REELS"][0]
    assert reel[2]["video_url"].endswith(".mp4")


def test_scheduler_only_publishes_due_posts(env):
    svc, _ = env
    svc.add_media("a.png", make_image())
    due = svc.create_post("due", "image")
    later = svc.create_post("later", "image")
    svc.approve(due, "2020-01-01T10:00:00+00:00")
    svc.approve(later, "2999-01-01T10:00:00+00:00")
    assert svc.publish_due() == [due]
    assert svc.db.get("posts", later)["status"] == "approved"


def test_failed_publish_marks_post_failed(env):
    svc, _ = env
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    svc.approve(pid, None)
    svc.ig.token = ""  # simulate broken config
    with pytest.raises(Exception):
        svc.publish(pid)
    post = svc.db.get("posts", pid)
    assert post["status"] == "failed" and "not configured" in post["error"]


def test_auto_approve(env):
    svc, _ = env
    svc.settings.auto_approve = True
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    assert svc.db.get("posts", pid)["status"] == "approved"


def test_competitor_analysis_keeps_going_when_one_account_fails(env):
    svc, _ = env
    svc.db.insert("competitors", username="rival")
    svc.db.insert("competitors", username="ghost")
    report = svc.analyze_competitors()
    assert [a["username"] for a in report["accounts"]] == ["rival"]
    assert "ghost" in report["errors"][0]
    snap = svc.db.query("SELECT * FROM competitors WHERE username='rival'")[0]["snapshot"]
    assert snap["posts"][0]["engagement_rate"] == 10.0


def test_trends_report_feeds_post_generation(env):
    svc, graph = env
    report = svc.analyze_trends(["fashion"])
    assert report["summary"] == "hot"
    assert any(c[1] == "H1/top_media" for c in graph.calls)
    assert svc.db.latest_report("trends")["data"]["seed_hashtags"] == ["fashion"]


def test_dry_run_never_calls_graph(env):
    svc, graph = env
    svc.ig.dry_run = True
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    svc.approve(pid, None)
    assert svc.publish(pid).startswith("dryrun-")
    assert graph.calls == []


def test_normalize_time_uses_browser_offset():
    # Cairo (UTC+2) -> getTimezoneOffset() == -120
    assert normalize_time("2026-12-01T20:00", -120) == "2026-12-01T18:00:00+00:00"
    assert normalize_time("2026-12-01T20:00:00+00:00") == "2026-12-01T20:00:00+00:00"


def test_graph_error_message_surfaces():
    ig = InstagramClient("1", "t", http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(400, json={"error": {"message": "Invalid token"}}))))
    with pytest.raises(InstagramError, match="Invalid token"):
        ig.publish_image("https://x/y.jpg", "c")


def test_web_ui_end_to_end(env):
    svc, _ = env
    client = TestClient(create_app(svc, start_scheduler=False))
    assert client.get("/").status_code == 200
    r = client.post("/media", files=[("files", ("a.png", make_image(), "image/png"))], follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/posts", data={"brief": "hello", "post_type": "image", "tz_offset": "-120"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/posts/")
    detail = client.get(r.headers["location"])
    assert "Hook! hello" in detail.text
    pid = int(r.headers["location"].split("/")[2].split("?")[0])
    client.post(f"/posts/{pid}/approve", data={"scheduled_at": "2026-12-01T20:00", "tz_offset": "-120"})
    assert svc.db.get("posts", pid)["scheduled_at"] == "2026-12-01T18:00:00+00:00"
    for page in ("/media", "/settings", "/trends", "/competitors", "/posts/new"):
        assert client.get(page).status_code == 200, page


def test_child_faces_need_consent(env):
    svc, _ = env
    svc.ai.children = True
    no_consent = svc.add_media("kid.png", make_image())
    with_consent = svc.add_media("kid2.png", make_image("blue"), consent=True)
    assert svc.db.get("media", no_consent)["children_visible"] == 1
    assert [m["id"] for m in svc.usable_media()] == [with_consent]
    svc.create_post("x", "image")
    assert [m["id"] for m in svc.ai.last_library] == [with_consent]


def test_only_children_without_consent_blocks_generation(env):
    svc, _ = env
    svc.ai.children = True
    svc.add_media("kid.png", make_image())
    with pytest.raises(Exception, match="موافقة"):
        svc.create_post("x", "image")


def test_quality_gate_rewrites_weak_post_with_feedback(env):
    svc, _ = env
    svc.ai.scores = [5, 8]
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    post = svc.db.get("posts", pid)
    assert svc.ai.generations == 2
    assert svc.ai.feedback_seen == [None, ["fix for 5"]]
    assert post["quality"]["average"] == 8 and post["quality"]["passed"]
    assert post["caption"].endswith("v2") and len(post["hook_options"]) == 10


def test_quality_gate_keeps_best_and_blocks_auto_approve(env):
    svc, _ = env
    svc.settings.auto_approve = True
    svc.ai.scores = [6, 4]
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    post = svc.db.get("posts", pid)
    assert post["quality"]["average"] == 6 and not post["quality"]["passed"]
    assert post["caption"].endswith("v1")
    assert post["status"] == "draft"  # weak posts wait for a human


def test_use_hook_replaces_first_line(env):
    svc, _ = env
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    svc.use_hook(pid, 3)
    assert svc.db.get("posts", pid)["caption"].splitlines() == ["hook 3", "body v1"]


def test_mark_outliers():
    posts = [{"engagement": e} for e in (10, 12, 11, 50)]
    mark_outliers(posts)
    assert [p["is_outlier"] for p in posts] == [False, False, False, True]
    assert posts[3]["times_median"] == 4.3


def test_insights_sync_feeds_performance_notes(env):
    svc, _ = env
    svc.add_media("a.png", make_image())
    for _ in range(3):
        pid = svc.create_post("x", "image")
        svc.approve(pid, None)
        svc.publish(pid)
    assert svc.sync_insights() == 3
    assert svc.db.get("posts", pid)["insights"]["saved"] == 40
    assert "saves 40" in svc.performance_notes()


def test_competitor_report_includes_viral_breakdowns(env):
    svc, _ = env
    svc.db.insert("competitors", username="rival")
    report = svc.analyze_competitors()
    assert report["viral_breakdowns"][0]["times_median"] == 3


def test_migration_adds_columns_to_old_database(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, filename TEXT, original_name TEXT, kind TEXT,"
                 " description TEXT, tags TEXT, created_at TEXT)")
    conn.commit(); conn.close()
    db = Database(path)
    cols = {r["name"] for r in db.query("PRAGMA table_info(media)")}
    assert {"children_visible", "consent"} <= cols


def make_video(path: Path, seconds: int = 3) -> bytes:
    import subprocess
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size=640x360:rate=25",
                    "-t", str(seconds), "-pix_fmt", "yuv420p", str(path)], check=True)
    return path.read_bytes()


def test_folder_sync_imports_with_consent_and_revokes_removed(env, tmp_path):
    svc, _ = env
    svc.ai.children = True  # faces visible, but the folder means consent was given
    folder = tmp_path / "approved"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.png").write_bytes(make_image())
    (folder / "sub" / "b.png").write_bytes(make_image("blue"))
    (folder / "notes.txt").write_text("ignore me")
    src = FolderSource(folder)
    assert svc.sync_sources([src]) == {"added": 2, "removed": 0, "errors": []}
    assert svc.sync_sources([src])["added"] == 0  # nothing imported twice
    assert len(svc.usable_media()) == 2 and all(m["consent"] for m in svc.usable_media())
    (folder / "a.png").unlink()
    assert svc.sync_sources([src])["removed"] == 1
    assert [m["original_name"] for m in svc.visual_media()] == ["b.png"]


def test_revoked_file_blocks_publishing(env, tmp_path):
    svc, _ = env
    folder = tmp_path / "approved"
    folder.mkdir()
    (folder / "a.png").write_bytes(make_image())
    src = FolderSource(folder)
    svc.sync_sources([src])
    pid = svc.create_post("x", "image")
    svc.approve(pid, None)
    (folder / "a.png").unlink()
    svc.sync_sources([src])
    with pytest.raises(Exception):
        svc.publish(pid)
    assert svc.db.get("posts", pid)["status"] == "failed"


def test_video_is_analysed_and_used_in_reel_but_not_in_photo_posts(env, tmp_path):
    svc, graph = env
    vid = svc.add_media("clip.mp4", make_video(tmp_path / "c.mp4", 3))
    img = svc.add_media("a.png", make_image())
    m = svc.db.get("media", vid)
    assert m["kind"] == "video" and 2.9 < m["duration"] < 3.1 and m["thumb"]
    assert "Best moments: 0-2s splash" in m["description"] and len(svc.ai.video_frames) == 4

    photo = svc.db.get("posts", svc.create_post("x", "carousel"))
    assert photo["media_ids"] == [img]  # video kept out of photo posts

    reel_id = svc.create_post("y", "reel")
    reel = svc.db.get("posts", reel_id)
    vscene = [sc for sc in reel["reel_scenes"] if sc["media_id"] == vid][0]
    assert vscene["start"] == 1.5  # clamped: 3s clip, 1.5s scene
    assert (svc.settings.media_dir / reel["video_filename"]).stat().st_size > 10_000
    svc.approve(reel_id, None)
    svc.publish(reel_id)
    call = [c for c in graph.calls if c[2].get("media_type") == "REELS"][0][2]
    assert call["cover_url"].endswith(".jpg")


def test_drive_source_lists_and_downloads():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer TOKEN"
        if request.url.path.endswith("/files"):
            assert "'FOLDER' in parents" in request.url.params["q"]
            return httpx.Response(200, json={"files": [
                {"id": "1", "name": "kid.jpg", "mimeType": "image/jpeg", "size": "10", "md5Checksum": "abc"},
                {"id": "2", "name": "doc.pdf", "mimeType": "application/pdf", "size": "5"},
                {"id": "3", "name": "IMG_1.MOV", "mimeType": "video/quicktime", "size": "20"}]})
        if request.url.path.endswith("/files/1") and request.url.params.get("alt") == "media":
            return httpx.Response(200, content=b"JPEGDATA")
        return httpx.Response(404, json={"error": {"message": "nope"}})

    src = DriveSource("FOLDER", lambda: "TOKEN", http=httpx.Client(transport=httpx.MockTransport(handler)))
    files = src.list_files()
    assert [f.name for f in files] == ["kid.jpg", "IMG_1.MOV"]
    assert files[0].key == "1|abc"
    assert src.read(files[0]) == b"JPEGDATA"


def test_on_screen_text_drops_emoji():
    from app.reels import clean_text
    assert clean_text("نشاط الألوان 🎨 النهارده ✨") == "نشاط الألوان النهارده"


class FakeGenerator:
    tts_model, voice = "tts", "Kore"

    def __init__(self, tmp: Path, fail: bool = False, speech_fail: bool = False):
        self.tmp, self.fail, self.speech_fail, self.calls = tmp, fail, speech_fail, []

    def generate_music(self, prompt):
        import subprocess
        self.calls.append(("music", prompt))
        if self.fail:
            raise GenerationError("quota")
        out = self.tmp / f"music{len(self.calls)}.mp3"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=30", str(out)],
                       check=True)
        return out.read_bytes(), ".mp3"

    def generate_speech(self, text, style="", voice=None):
        self.calls.append(("speech", text))
        self.last_voice, self.last_style = voice, style
        if self.speech_fail:
            raise GenerationError("tts down")
        from app.generate import pcm_to_wav
        return pcm_to_wav(b"\x00\x00" * 24000 * 3)  # 3 seconds of silence

    def generate_image(self, prompt, aspect_ratio="4:5"):
        self.calls.append(("image", aspect_ratio))
        if self.fail:
            raise GenerationError("quota")
        buf = io.BytesIO()
        Image.new("RGB", (900, 1600), "orange").save(buf, "PNG")
        return buf.getvalue()

    def generate_video(self, prompt, aspect_ratio="9:16"):
        self.calls.append(("video", aspect_ratio))
        if self.fail:
            raise GenerationError("quota")
        return make_video(self.tmp / f"gen{len(self.calls)}.mp4", 4)


def visual(kind):
    return NewVisual(kind=kind, prompt="watercolor toddler hands painting", purpose="no painting photo")


def test_validate_enforces_creation_budget_and_remaps_ids():
    draft = PostDraft(hook_options=[], chosen_hook="h", caption="c", hashtags=[], reasoning="r",
                      music_id=0, music_reason="", music_prompt="",
                      new_visuals=[visual("video"), visual("image"), visual("image")],
                      media_ids=[-1, -2, -3, 5],
                      reel_scenes=[ReelScene(media_id=-1, start=0, text="a", seconds=3, voiceover=""),
                                   ReelScene(media_id=-2, start=0, text="b", seconds=3, voiceover=""),
                                   ReelScene(media_id=-3, start=0, text="c", seconds=3, voiceover="")])
    lib = [{"id": 5, "kind": "image"}]
    out = ContentAI._validate_media(draft.model_copy(deep=True), "reel", lib, max_new_images=1, max_new_videos=0)
    # video dropped (no video budget), first image kept and renumbered to -1, second image over budget
    assert [v.kind for v in out.new_visuals] == ["image"]
    assert [sc.media_id for sc in out.reel_scenes] == [-1]
    out = ContentAI._validate_media(draft.model_copy(deep=True), "carousel", lib, max_new_images=2)
    assert out.media_ids == [-1, -2, 5] and len(out.new_visuals) == 2


def test_creates_missing_image_discloses_it_and_publishes_4x5(env, tmp_path):
    svc, graph = env
    svc.generator = FakeGenerator(tmp_path)
    svc.ai.plan = [visual("image")]
    lib = svc.add_media("a.png", make_image())
    pid = svc.create_post("tip", "image")
    post = svc.db.get("posts", pid)
    gen = svc.db.get("media", post["media_ids"][0])
    assert gen["source"] == "generated" and gen["description"].startswith("✨ (AI)")
    assert svc.generator.calls == [("image", "4:5")] and svc.ai.budget_seen == (3, 1)
    assert "الذكاء الاصطناعي" in svc.full_caption(post)
    svc.approve(pid, None)
    svc.publish(pid)
    url = [c for c in graph.calls if "image_url" in c[2]][0][2]["image_url"]
    assert url.endswith("_feed.jpg")
    with Image.open(svc.settings.media_dir / url.rsplit("/", 1)[1]) as im:
        assert im.size == (1080, 1350)
    # a library-only post carries no disclosure
    svc.ai.plan = []
    plain = svc.db.get("posts", svc.create_post("x", "image", media_ids=[lib], allow_create=False))
    assert "الذكاء الاصطناعي" not in svc.full_caption(plain)


def test_reel_with_created_video_renders(env, tmp_path):
    svc, _ = env
    svc.generator = FakeGenerator(tmp_path)
    svc.ai.plan = [visual("video")]
    svc.add_media("a.png", make_image())
    post = svc.db.get("posts", svc.create_post("reel", "reel"))
    kinds = [svc.db.get("media", m)["kind"] for m in post["media_ids"]]
    assert "video" in kinds and ("video", "9:16") in svc.generator.calls
    gen_scene = [sc for sc in post["reel_scenes"] if svc.db.get("media", sc["media_id"])["source"] == "generated"][0]
    assert gen_scene["start"] == 0
    assert (svc.settings.media_dir / post["video_filename"]).exists()


def test_failed_creation_falls_back_to_library(env, tmp_path):
    svc, _ = env
    svc.generator = FakeGenerator(tmp_path, fail=True)
    svc.ai.plan = [visual("image")]
    lib = svc.add_media("a.png", make_image())
    post = svc.db.get("posts", svc.create_post("x", "carousel"))
    assert post["media_ids"] == [lib]
    assert "quota" in post["quality"]["generation_errors"][0]


def test_empty_library_ok_when_creation_available(env, tmp_path):
    svc, _ = env
    svc.ai.plan = [visual("image")]
    with pytest.raises(Exception):
        svc.create_post("x", "image")  # no generator, no library
    svc.generator = FakeGenerator(tmp_path)
    assert svc.create_post("x", "image")


def test_no_generator_means_no_creation_budget(env):
    svc, _ = env
    svc.add_media("a.png", make_image())
    svc.create_post("x", "image")
    assert svc.ai.budget_seen == (0, 0)


def test_media_generator_http():
    calls = {"polls": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["x-goog-api-key"] == "K"
        if req.url.path.endswith(":generateContent"):
            body = json.loads(req.content)
            assert body["generationConfig"]["imageConfig"]["aspectRatio"] == "4:5"
            import base64
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [
                {"text": "here"}, {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"PNG").decode()}}]}}]})
        if req.url.path.endswith(":predictLongRunning"):
            assert json.loads(req.content)["parameters"]["aspectRatio"] == "9:16"
            return httpx.Response(200, json={"name": "operations/op1"})
        if req.url.path.endswith("operations/op1"):
            calls["polls"] += 1
            if calls["polls"] < 2:
                return httpx.Response(200, json={"name": "operations/op1"})
            return httpx.Response(200, json={"name": "operations/op1", "done": True, "response": {
                "generateVideoResponse": {"generatedSamples": [{"video": {"uri": "https://files.example/v.mp4"}}]}}})
        if req.url.host == "files.example":
            return httpx.Response(200, content=b"MP4")
        return httpx.Response(404, json={"error": {"message": "?"}})

    gen = MediaGenerator("K", "img-model", "vid-model", http=httpx.Client(transport=httpx.MockTransport(handler)),
                         poll_interval=0)
    assert gen.generate_image("p") == b"PNG"
    assert gen.generate_video("p") == b"MP4" and calls["polls"] == 2


def test_media_generator_reports_blocked_prompt():
    gen = MediaGenerator("K", "m", "v", http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}))))
    with pytest.raises(GenerationError, match="SAFETY"):
        gen.generate_image("p")


def audio_streams(path: Path) -> list[str]:
    import subprocess
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0",
                          str(path)], capture_output=True, text=True).stdout.split()
    return out


def test_voiceover_stretches_scenes_and_is_cached(env, tmp_path):
    svc, _ = env
    svc.generator = FakeGenerator(tmp_path)
    for c in ("red", "blue"):
        svc.add_media(f"{c}.png", make_image(c))
    pid = svc.create_post("reel", "reel", allow_create=False)
    post = svc.db.get("posts", pid)
    assert svc.ai.voiceover_seen is True and post["voiceover_on"] == 1
    assert post["reel_scenes"][0]["voiceover"] == "كلام المشهد 0"
    video = svc.settings.media_dir / post["video_filename"]
    from app.reels import probe_duration
    assert probe_duration(video) > 6.5  # 2 scenes stretched from 1.5s to fit 3s of speech each
    assert "audio" in audio_streams(video)
    speech_calls = len([c for c in svc.generator.calls if c[0] == "speech"])
    svc.render_reel(pid)  # same text -> cached, no new TTS calls
    assert len([c for c in svc.generator.calls if c[0] == "speech"]) == speech_calls


def test_brand_page_voice_wins_and_asks_for_a_woman(env, tmp_path):
    svc, _ = env
    svc.generator = FakeGenerator(tmp_path)
    svc.generator.voice = "Charon"  # e.g. a male GEMINI_TTS_VOICE on the server
    assert svc.tts_voice() == "Charon"
    svc.db.set_setting("tts_voice", "Sulafat")
    svc.voice_clip("أهلاً")
    assert svc.generator.last_voice == "Sulafat" and "woman's voice" in svc.generator.last_style
    svc.db.set_setting("tts_voice", "not-a-voice")
    assert svc.tts_voice() == "Charon"


def test_brand_spelling_is_fixed_everywhere(env, tmp_path):
    svc, _ = env
    svc.generator = FakeGenerator(tmp_path)
    svc.db.set_setting("brand_name", "YOLA")
    svc.db.set_setting("brand_spellings", "يولا، Yola")
    assert svc.fix_brand_spelling("كامب يولا الشتوي مع Yola!") == "كامب YOLA الشتوي مع YOLA!"
    assert svc.fix_brand_spelling("يولاند") == "يولاند"  # only whole words
    assert "never transliterate" in svc.brand_profile()
    svc.add_media("a.png", make_image())
    pid = svc.create_post("reel", "reel", allow_create=False)
    post = svc.db.get("posts", pid)
    post["reel_scenes"][0].update(text="يولا", voiceover="أهلاً في يولا")
    svc.db.update("posts", pid, reel_scenes=post["reel_scenes"])
    svc.render_reel(pid)
    assert ("speech", "أهلاً في YOLA") in svc.generator.calls


def test_voiceover_failure_still_renders(env, tmp_path):
    svc, _ = env
    svc.generator = FakeGenerator(tmp_path, speech_fail=True)
    svc.add_media("a.png", make_image())
    post = svc.db.get("posts", svc.create_post("reel", "reel", allow_create=False))
    assert (svc.settings.media_dir / post["video_filename"]).exists()
    assert "tts down" in post["render_notes"]


def test_music_auto_pick_none_and_fixed(env, tmp_path):
    import subprocess
    svc, _ = env
    svc.add_media("a.png", make_image())
    track = tmp_path / "calm_piano.mp3"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=5", str(track)],
                   check=True)
    tid = svc.add_media("calm_piano.mp3", track.read_bytes())
    t = svc.db.get("media", tid)
    assert t["kind"] == "audio" and t["description"] == "calm piano" and 4.5 < t["duration"] < 5.5

    auto = svc.db.get("posts", svc.create_post("r", "reel"))
    assert auto["audio_id"] == tid and auto["music_reason"] == "calm fits"
    assert svc.ai.music_seen[0]["id"] == tid

    none = svc.db.get("posts", svc.create_post("r", "reel", audio_id=0))
    assert none["audio_id"] is None and svc.ai.music_seen == []

    fixed = svc.db.get("posts", svc.create_post("r", "reel", audio_id=tid))
    assert fixed["audio_id"] == tid and fixed["music_reason"] is None


def test_audio_in_approved_folder_is_synced_once(env, tmp_path):
    import subprocess
    svc, _ = env
    folder = tmp_path / "approved"
    folder.mkdir()
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=2",
                    str(folder / "happy.mp3")], check=True)
    src = FolderSource(folder)
    assert svc.sync_sources([src])["added"] == 1
    assert svc.sync_sources([src])["added"] == 0
    assert [a["description"] for a in svc.audios()] == ["happy"]


def test_media_generator_speech_pcm_to_wav():
    import base64
    def handler(req):
        body = json.loads(req.content)
        assert body["generationConfig"]["responseModalities"] == ["AUDIO"]
        assert body["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Sulafat"
        assert req.url.path.endswith("tts-model:generateContent")
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"inlineData": {
            "mimeType": "audio/L16;codec=pcm;rate=24000", "data": base64.b64encode(b"\x01\x00" * 2400).decode()}}]}}]})
    gen = MediaGenerator("K", "i", "v", tts_model="tts-model",
                         http=httpx.Client(transport=httpx.MockTransport(handler)))
    wav = gen.generate_speech("أهلاً", "warm")
    import wave
    with wave.open(io.BytesIO(wav)) as w:
        assert w.getframerate() == 24000 and w.getnframes() == 2400


def test_empty_music_library_creates_track_and_reuses_it(env, tmp_path):
    svc, _ = env
    svc.generator = FakeGenerator(tmp_path)
    svc.add_media("a.png", make_image())
    post = svc.db.get("posts", svc.create_post("reel", "reel", allow_create=False, voiceover=False))
    track = svc.db.get("media", post["audio_id"])
    assert track["kind"] == "audio" and track["source"] == "generated"
    assert ("music", "soft ukulele 90 BPM") in svc.generator.calls
    assert "الذكاء الاصطناعي" in svc.full_caption(post)  # AI music is disclosed too
    from app.reels import probe_duration
    assert "audio" in audio_streams(svc.settings.media_dir / post["video_filename"])
    # next reel: the library now has a track, so Claude picks it instead of creating another
    second = svc.db.get("posts", svc.create_post("reel 2", "reel", allow_create=False, voiceover=False))
    assert second["audio_id"] == track["id"]
    assert len([c for c in svc.generator.calls if c[0] == "music"]) == 1


def test_music_creation_failure_keeps_going(env, tmp_path):
    svc, _ = env
    svc.generator = FakeGenerator(tmp_path, fail=True)
    svc.add_media("a.png", make_image())
    post = svc.db.get("posts", svc.create_post("reel", "reel", allow_create=False, voiceover=False))
    assert post["audio_id"] is None and "music: quota" in post["quality"]["generation_errors"]


def test_no_music_creation_without_generator_or_when_none_chosen(env, tmp_path):
    svc, _ = env
    svc.add_media("a.png", make_image())
    svc.create_post("reel", "reel")
    assert svc.ai.can_create_music_seen is False
    svc.generator = FakeGenerator(tmp_path)
    svc.create_post("reel", "reel", audio_id=0, voiceover=False)
    assert svc.ai.can_create_music_seen is False


def test_media_generator_music():
    import base64
    def handler(req):
        assert req.url.path.endswith("lyria-3-clip-preview:generateContent")
        assert "no vocals" in json.loads(req.content)["contents"][0]["parts"][0]["text"]
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
            {"text": "[Verse] ..."}, {"inlineData": {"mimeType": "audio/mpeg", "data": base64.b64encode(b"ID3").decode()}}]}}]})
    gen = MediaGenerator("K", "i", "v", http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert gen.generate_music("happy") == (b"ID3", ".mp3")


def test_consent_withdrawn_after_approval_blocks_publishing(env):
    svc, graph = env
    svc.ai.children = True
    mid = svc.add_media("kid.png", make_image(), consent=True)
    pid = svc.create_post("x", "image")
    svc.approve(pid, None)
    svc.db.update("media", mid, consent=0)  # a parent withdrew consent
    with pytest.raises(ServiceError):
        svc.publish(pid)
    post = svc.db.get("posts", pid)
    assert post["status"] == "failed" and "موافقة" in post["error"]
    assert not any("media_publish" in str(c) for c in graph.calls)


def test_unexpected_error_marks_post_failed_not_stuck(env, monkeypatch):
    svc, _ = env
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    svc.approve(pid, None)

    def broken(*a, **k):
        raise ValueError("Instagram sent a web page instead of data")
    monkeypatch.setattr(svc.ig, "publish_image", broken)
    with pytest.raises(ServiceError):
        svc.publish(pid)
    assert svc.db.get("posts", pid)["status"] == "failed"


def test_ai_disclosure_survives_a_long_caption(env):
    from app.services import AI_DISCLOSURE
    svc, _ = env
    mid = svc.add_media("a.png", make_image())
    svc.db.update("media", mid, source="generated")
    post = {"caption": "x" * 2200, "hashtags": ["tag"], "media_ids": [mid], "reel_scenes": []}
    caption = svc.full_caption(post)
    assert AI_DISCLOSURE in caption and len(caption) <= 2200
