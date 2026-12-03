import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import cloud
from app.cloud import PublicFiles, plan_slots
from app.sources import FolderSource
from tests.test_app import env, make_image  # noqa: F401  (env is a fixture)

CAIRO = ZoneInfo("Africa/Cairo")


@pytest.fixture(autouse=True)
def cloud_env(monkeypatch):
    for k in ("POST_DAYS", "POST_TIMES", "PLAN_DAYS", "MAX_NEW_POSTS", "POST_TYPES", "TREND_HASHTAGS",
              "COMPETITORS", "BRAND_NAME", "BRAND_REGION", "GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("POST_TIMEZONE", "Africa/Cairo")


class FakeTunnel:
    """Stands in for PublicFiles: records what would be served."""
    served = None

    def __init__(self, allowed):
        FakeTunnel.served = dict(allowed)

    def __enter__(self):
        return "https://abc.trycloudflare.com"

    def __exit__(self, *exc):
        pass


def test_plan_slots_are_local_times_in_the_future():
    now = datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc)  # Saturday 20:00 in Cairo
    slots = plan_slots(now, 7, ["sat", "mon", "wed"], ["10:00", "19:30"], CAIRO)
    local = [s.astimezone(CAIRO).strftime("%a %H:%M") for s in slots]
    # Saturday's slots have passed; next Saturday (day 7) is included
    assert local == ["Mon 10:00", "Mon 19:30", "Wed 10:00", "Wed 19:30", "Sat 10:00", "Sat 19:30"]
    assert all(s.tzinfo == timezone.utc for s in slots)
    with pytest.raises(cloud.CloudError):
        plan_slots(now, 7, ["funday"], ["19:30"], CAIRO)


def test_plan_fills_free_slots_up_to_the_limit(env, monkeypatch):
    svc, _ = env
    svc.settings.auto_approve = True
    svc.add_media("a.png", make_image())
    monkeypatch.setenv("POST_DAYS", "mon,tue,wed,thu,fri,sat,sun")
    monkeypatch.setenv("MAX_NEW_POSTS", "2")
    monkeypatch.setenv("POST_TYPES", "carousel,image")
    monkeypatch.setenv("BRAND_NAME", "Little Stars")
    now = datetime(2026, 11, 28, 6, 0, tzinfo=timezone.utc)
    # a post already sits in today's 19:30 slot
    taken = datetime(2026, 11, 28, 19, 40, tzinfo=CAIRO).astimezone(timezone.utc).isoformat()
    svc.db.insert("posts", post_type="image", caption="x", status="approved", scheduled_at=taken,
                  created_at=taken)

    notes = cloud.plan(svc, now=now)

    posts = svc.db.query("SELECT * FROM posts WHERE caption != 'x' ORDER BY scheduled_at")
    assert len(posts) == 2 and any("more empty slots" in n for n in notes)
    when = [datetime.fromisoformat(p["scheduled_at"]).astimezone(CAIRO).strftime("%d %H:%M") for p in posts]
    assert when == ["29 19:30", "30 19:30"]
    assert [p["post_type"] for p in posts] == ["carousel", "image"]
    assert all(p["status"] == "approved" for p in posts)  # passed the quality gate
    assert svc.db.get_setting("brand_name") == "Little Stars"
    assert svc.db.get_setting("niche")  # preset seeded
    # running again finds no new free slot inside the limit window it already filled
    cloud.plan(svc, now=now)
    assert len(svc.db.query("SELECT id FROM posts")) == 5


def test_ideas_come_from_reports_then_pillars(env):
    svc, _ = env
    svc.db.set_setting("pillars", "نصايح\nأنشطة")
    svc.db.insert("reports", kind="trends", created_at=cloud.now_iso(), data={
        "post_ideas": [{"title": "T", "format": "reel", "hook": "H", "brief": "idea one"}]})
    first = cloud.next_idea(svc, ["image", "reel"])
    assert "idea one" in first[0] and first[1] == "reel"
    second, third = cloud.next_idea(svc, ["image"]), cloud.next_idea(svc, ["image"])
    assert "نصايح" in second[0] and "أنشطة" in third[0]


def test_weekly_research_runs_only_when_stale(env, monkeypatch):
    svc, _ = env
    monkeypatch.setenv("TREND_HASHTAGS", "#kids, montessori")
    monkeypatch.setenv("COMPETITORS", "@rival")
    now = datetime.now(timezone.utc)
    notes = []
    cloud.weekly_research(svc, now, notes)
    assert notes == ["Competitor analysis refreshed", "Trends refreshed"]
    assert svc.db.latest_report("trends")["data"]["seed_hashtags"] == ["kids", "montessori"]
    notes = []
    cloud.weekly_research(svc, now + timedelta(days=2), notes)
    assert notes == []


def test_publish_serves_only_due_files_through_tunnel(env):
    svc, graph = env
    a, b = (svc.add_media(f"{c}.png", make_image(c)) for c in ("red", "blue"))
    due = svc.create_post("due", "carousel", media_ids=[a, b])
    later = svc.create_post("later", "image", media_ids=[a])
    svc.approve(due, (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat())
    svc.approve(later, (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())

    notes = cloud.publish(svc, public_files=FakeTunnel)

    assert svc.db.get("posts", due)["status"] == "published"
    assert svc.db.get("posts", later)["status"] == "approved"
    assert any(f"#{due}" in n for n in notes)
    assert sorted(FakeTunnel.served) == sorted(
        f"{Path(svc.db.get('media', m)['filename']).stem}_feed.jpg" for m in (a, b))
    urls = [c[2]["image_url"] for c in graph.calls if "image_url" in c[2]]
    assert urls and all(u.startswith("https://abc.trycloudflare.com/files/") for u in urls)
    assert cloud.publish(svc, public_files=FakeTunnel) == []  # nothing due any more


def test_publish_refetches_pruned_folder_media(env, tmp_path):
    svc, graph = env
    folder = tmp_path / "approved"
    folder.mkdir()
    (folder / "kid.png").write_bytes(make_image("green"))
    src = FolderSource(folder)
    svc.media_sources = lambda: [src]
    svc.sync_sources()
    mid = svc.db.query("SELECT id FROM media")[0]["id"]
    pid = svc.create_post("x", "image", media_ids=[mid])
    svc.approve(pid, None)

    assert cloud.prune(svc) >= 1
    assert not (svc.settings.media_dir / svc.db.get("media", mid)["filename"]).exists()

    cloud.publish(svc, public_files=FakeTunnel)
    assert svc.db.get("posts", pid)["status"] == "published"
    assert (svc.settings.media_dir / svc.db.get("media", mid)["filename"]).exists()


def test_publish_fails_post_when_file_left_the_approved_folder(env, tmp_path):
    svc, _ = env
    folder = tmp_path / "approved"
    folder.mkdir()
    (folder / "kid.png").write_bytes(make_image())
    svc.media_sources = lambda: [FolderSource(folder)]
    svc.sync_sources()
    mid = svc.db.query("SELECT id FROM media")[0]["id"]
    pid = svc.create_post("x", "image", media_ids=[mid])
    svc.approve(pid, None)
    cloud.prune(svc)
    (folder / "kid.png").unlink()  # file gone from the folder before the next sync

    notes = cloud.publish(svc, public_files=FakeTunnel)
    assert svc.db.get("posts", pid)["status"] == "failed"
    assert any("failed" in n for n in notes)


def test_dry_run_publish_needs_no_tunnel(env):
    svc, graph = env
    svc.settings.dry_run = True
    svc.ig.dry_run = True
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    svc.approve(pid, None)

    def no_tunnel(_):
        raise AssertionError("tunnel opened in dry run")

    cloud.publish(svc, public_files=no_tunnel)
    assert svc.db.get("posts", pid)["ig_media_id"].startswith("dryrun-")


def test_public_files_serves_allowed_files_only(tmp_path):
    good = tmp_path / "ok.jpg"
    good.write_bytes(b"0123456789")
    (tmp_path / "secret.jpg").write_bytes(b"nope")
    fake = tmp_path / "fake_cloudflared.py"
    fake.write_text("import sys, time\nprint('INF |  https://abc-def.trycloudflare.com  |', flush=True)\n"
                    "time.sleep(60)\n")
    pf = PublicFiles({"ok.jpg": good}, tunnel_cmd=[sys.executable, str(fake)], start_timeout=20,
                     probe=lambda url: True)
    with pf as url:
        assert url == "https://abc-def.trycloudflare.com"
        base = f"http://127.0.0.1:{pf.server.server_address[1]}/files"
        assert httpx.get(f"{base}/ok.jpg").content == b"0123456789"
        part = httpx.get(f"{base}/ok.jpg", headers={"Range": "bytes=2-4"})
        assert part.status_code == 206 and part.content == b"234"
        assert httpx.get(f"{base}/secret.jpg").status_code == 404
        assert httpx.get(f"{base}/../ok.jpg").status_code == 404
    assert pf.proc.poll() is not None  # tunnel stopped


def test_public_files_reports_tunnel_that_never_starts(tmp_path):
    fake = tmp_path / "dead.py"
    fake.write_text("print('boom')\n")
    with pytest.raises(cloud.CloudError):
        with PublicFiles({}, tunnel_cmd=[sys.executable, str(fake)], start_timeout=5):
            pass


def test_approve_reject_and_cli_outputs(env, tmp_path, monkeypatch):
    svc, _ = env
    svc.add_media("a.png", make_image())
    pid = svc.create_post("x", "image")
    out = tmp_path / "out.txt"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    future = (datetime.now(CAIRO) + timedelta(days=2)).replace(hour=19, minute=30, second=0, microsecond=0)
    at = future.strftime("%Y-%m-%d %H:%M")
    assert cloud.main(["approve", str(pid), "--at", at], svc=svc) == 0
    post = svc.db.get("posts", pid)
    assert post["status"] == "approved"
    assert datetime.fromisoformat(post["scheduled_at"]).astimezone(CAIRO).strftime("%H:%M") == "19:30"
    assert "changed=true" in out.read_text()
    assert f"| {pid} | approved |" in summary.read_text()

    assert cloud.main(["publish"], svc=svc) == 0  # not due yet
    assert out.read_text().strip().endswith("changed=false")

    assert cloud.main(["reject", str(pid)], svc=svc) == 0
    assert svc.db.get("posts", pid) is None
    assert cloud.main(["approve", "999"], svc=svc) == 1
