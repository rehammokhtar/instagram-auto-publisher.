"""Web app: login, dashboard, inbox and agent chat."""

import time

import pytest
from fastapi.testclient import TestClient

from app.auth import Auth
from app.main import create_app
from tests.test_app import env, make_image  # noqa: F401  (env is a fixture)


def login_client(svc, password="s3cret-pass"):
    svc.settings.app_password = password
    client = TestClient(create_app(svc, start_scheduler=False))
    r = client.post("/login", data={"password": password, "next": "/"}, follow_redirects=False)
    assert r.status_code == 303
    return client


# ---------------------------------------------------------------- login


def test_pages_need_login_but_media_files_stay_public(env):
    svc, _ = env
    svc.settings.app_password = "s3cret-pass"
    mid = svc.add_media("a.png", make_image())
    client = TestClient(create_app(svc, start_scheduler=False))

    r = client.get("/media?x=1", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/media%3Fx%3D1"
    assert client.post("/posts/1/delete").status_code == 401
    assert client.get("/healthz").status_code == 200
    # Instagram must be able to download post media without logging in
    assert client.get(f"/files/{svc.db.get('media', mid)['filename']}").status_code == 200

    assert client.post("/login", data={"password": "wrong"}).status_code == 401
    r = client.post("/login", data={"password": "s3cret-pass", "next": "/media"}, follow_redirects=False)
    assert r.headers["location"] == "/media"
    assert client.get("/media").status_code == 200
    client.post("/logout")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_login_ignores_external_redirects(env):
    svc, _ = env
    svc.settings.app_password = "pw"
    client = TestClient(create_app(svc, start_scheduler=False))
    r = client.post("/login", data={"password": "pw", "next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_auth_cookie_signing_expiry_and_lockout():
    auth = Auth("pw", "k")
    cookie = auth.make_cookie()
    assert auth.valid_cookie(cookie)
    assert not auth.valid_cookie(cookie[:-1] + ("0" if cookie[-1] != "0" else "1"))
    assert not auth.valid_cookie(cookie, now=time.time() + 31 * 86400)
    assert not Auth("other", "k").valid_cookie(cookie)  # new password logs everyone out
    for _ in range(5):
        assert auth.check_password("bad") is False
    assert auth.check_password("pw") is None  # locked for a minute


def test_no_password_means_open_app(env):
    svc, _ = env
    client = TestClient(create_app(svc, start_scheduler=False))
    assert client.get("/").status_code == 200


# ---------------------------------------------------------------- performance


def test_account_sync_covers_all_posts_and_links_ours(env):
    from datetime import datetime, timezone
    from app import analytics
    svc, _ = env
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    svc.approve(pid, None)
    svc.publish(pid)  # GraphMock returns IG_PUBLISHED

    r = svc.sync_account()
    assert r == {"followers": 1010, "posts": 2}
    rows = svc.db.query("SELECT * FROM ig_media ORDER BY id")
    assert {m["id"] for m in rows} == {"IG_PUBLISHED", "MANUAL1"}
    assert [m for m in rows if m["id"] == "IG_PUBLISHED"][0]["post_id"] == pid
    assert svc.db.get("posts", pid)["insights"]["reach"] == 1000

    d = analytics.dashboard(svc.db, 30, now=datetime(2026, 11, 28, tzinfo=timezone.utc))
    assert d["totals"]["posts"] == 2 and d["totals"]["reach"] == 2000
    assert d["totals"]["likes"] == 140 and d["followers_now"] == 1010
    assert {t["name"] for t in d["types"]} == {"صورة", "ريل"}
    # 09:00 and 17:30 UTC are 11:00 and 19:30 in Cairo
    assert [h["name"] for h in d["hours"]] == ["11:00", "19:00"]
    assert d["best"][0]["engagement"] == 15.0  # total_interactions 150 / reach 1000
    assert "Followers now: 1010" in analytics.summary_for_ai(svc.db)


def test_performance_page_and_sync_button(env):
    svc, _ = env
    client = login_client(svc)
    assert "لسه مفيش أرقام" in client.get("/performance").text
    r = client.post("/performance/sync", follow_redirects=False)
    assert "msg=" in r.headers["location"]
    page = client.get("/performance?days=90")
    assert "Posted by hand" in page.text and "1010" in page.text and "ريل" in page.text
    assert client.get("/performance?days=999").status_code == 200  # falls back to 30


def test_parse_ts_handles_instagram_offsets():
    from app.analytics import parse_ts
    assert parse_ts("2026-11-20T17:30:00+0000").hour == 17
    assert parse_ts("2026-11-20T17:30:00Z").tzinfo is not None
    assert parse_ts("garbage") is None and parse_ts(None) is None


# ---------------------------------------------------------------- inbox


def test_comments_sync_suggest_reply_and_hide(env):
    svc, graph = env
    svc.sync_account()  # learns our username ("nursery") and the posts
    assert svc.sync_comments() == 2  # cm1 and cm2 on IG_PUBLISHED; MANUAL1 has none
    rows = {c["id"]: c for c in svc.db.query("SELECT * FROM comments")}
    assert set(rows) == {"cm1", "cm2"}  # our own top-level comment is skipped
    assert rows["cm2"]["replied"] == 1 and rows["cm2"]["our_reply"] == "العفو ❤️"
    assert rows["cm1"]["replied"] == 0

    s = svc.suggest_comment_reply("cm1")
    assert s["needs_human"] and svc.db.get("comments", "cm1")["suggestion"]["reply"] == "رد على: بكام الاشتراك؟"
    assert "From the app" in svc.ai.reply_context  # the post caption is given as context

    svc.reply_to_comment("cm1", "ابعتيلنا DM ❤️")
    assert ("POST", "cm1/replies", {"message": "ابعتيلنا DM ❤️", "access_token": "tok"}) in graph.calls
    c = svc.db.get("comments", "cm1")
    assert c["replied"] == 1 and c["suggestion"] is None
    svc.sync_comments()  # a later sync must not reopen it
    assert svc.db.get("comments", "cm1")["replied"] == 1

    svc.hide_comment("cm2")
    assert svc.db.get("comments", "cm2")["hidden"] == 1


def test_dms_sync_suggest_and_send(env):
    svc, graph = env
    svc.settings.fb_page_id = "PAGE1"
    svc.db.set_setting("ig_username", "nursery")
    assert svc.sync_dms() == 1
    t = svc.db.get("dm_threads", "t1")
    assert t["username"] == "dad1" and t["last_from_me"] == 0
    assert [m["text"] for m in t["messages"]] == ["السلام عليكم", "فيه مكان لبنتي؟"]  # oldest first
    assert svc.suggest_dm_reply("t1")["reply"] == "رد على: فيه مكان لبنتي؟"
    svc.send_dm_reply("t1", "أهلا! ابعتلنا سن البنت")
    sent = [c for c in graph.calls if c[1] == "PAGE1/messages"][0][2]
    assert '"IGSID7"' in sent["recipient"] and "سن البنت" in sent["message"]
    assert svc.db.get("dm_threads", "t1")["last_from_me"] == 1


def test_dms_need_page_id(env):
    svc, _ = env
    assert svc.sync_dms() == 0


def test_inbox_pages(env):
    svc, _ = env
    svc.settings.fb_page_id = "PAGE1"
    client = login_client(svc)
    assert "هاتي الجديد" in client.get("/inbox").text
    r = client.post("/inbox/sync", follow_redirects=False)
    assert "msg=" in r.headers["location"]
    page = client.get("/inbox")
    assert "بكام الاشتراك" in page.text and "شكرا ليكم" not in page.text  # answered ones hidden by default
    assert "شكرا ليكم" in client.get("/inbox?all=1").text
    client.post("/inbox/comments/cm1/suggest")
    assert "رد على: بكام الاشتراك؟" in client.get("/inbox").text
    r = client.post("/inbox/comments/cm1/reply", data={"text": ""}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    client.post("/inbox/comments/cm1/reply", data={"text": "تمام"})
    assert "مفيش كومنتات مستنية رد" in client.get("/inbox").text
    assert "فيه مكان لبنتي" in client.get("/inbox?tab=dms").text
    client.post("/inbox/dms/t1/reply", data={"text": "أهلا"})
    assert "مفيش رسايل" in client.get("/inbox?tab=dms").text


# ---------------------------------------------------------------- agent chat


def test_agent_chat_uses_account_context_and_offers_ideas(env):
    svc, _ = env
    svc.sync_account()
    svc.db.insert("posts", post_type="reel", caption="Upcoming reel\nbody", status="approved",
                  scheduled_at="2026-12-01T17:30:00+00:00", created_at="x")
    client = login_client(svc)
    assert "جربي تسألي" in client.get("/agent").text

    client.post("/agent", data={"question": "إيه أحسن بوست؟"})
    question, history, context = svc.ai.chat_seen
    assert history == [] and "Followers now: 1010" in context and "Upcoming reel" in context

    client.post("/agent", data={"question": "اقترحي افكار"})
    _, history, _ = svc.ai.chat_seen
    assert [m["role"] for m in history] == ["user", "assistant"]  # earlier turn is remembered
    page = client.get("/agent").text
    assert "إجابة: اقترحي افكار" in page and "brief%20from%20chat" in page  # idea -> prefilled studio

    r = client.post("/agent", data={"question": "  "}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    client.post("/agent/clear")
    assert svc.db.query("SELECT COUNT(*) AS n FROM chat_messages")[0]["n"] == 0


def test_server_scheduler_jobs(env):
    svc, _ = env
    svc.settings.auto_plan = True
    svc.settings.dry_run = True  # no live syncs during the test
    app = create_app(svc)
    with TestClient(app):
        jobs = {j.id: j for j in app.state.scheduler.get_jobs()}
        assert "publish_due" in jobs and "auto_plan" in jobs
        assert "hour='2'" in str(jobs["auto_plan"].trigger)


def test_brand_page_saves_voice_and_brand_spellings(env):
    svc, _ = env
    client = login_client(svc)
    assert "سولافات" in client.get("/settings").text
    client.post("/settings", data={"brand_name": "YOLA", "brand_spellings": "يولا", "tts_voice": "Achernar"})
    assert svc.db.get_setting("tts_voice") == "Achernar"
    assert svc.db.get_setting("brand_spellings") == "يولا"
    client.post("/settings", data={"brand_name": "YOLA", "tts_voice": "evil"})
    assert svc.db.get_setting("tts_voice") == "Achernar"
