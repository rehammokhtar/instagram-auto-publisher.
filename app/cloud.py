"""Headless runner for GitHub Actions, so posts go out with no computer switched on.

    python -m app.cloud plan                 # sync approved folder, research weekly, create posts for empty slots
    python -m app.cloud publish              # publish approved posts that are due
    python -m app.cloud approve 12 [--at "2026-12-01 19:30"]
    python -m app.cloud reject 12
    python -m app.cloud status
    python -m app.cloud prune                # drop files that can be fetched or rebuilt, before saving state

Instagram downloads each photo/video from a public URL. A GitHub runner has none, so `publish` serves only
the files of the posts being published, for a few minutes, through a temporary Cloudflare quick tunnel.

Settings (environment variables, on top of the app's normal ones):
    POST_TIMEZONE   Africa/Cairo        times below are in this zone
    POST_DAYS       sat,mon,wed         days to post on
    POST_TIMES      19:30               one or more times, comma separated
    PLAN_DAYS       7                   how far ahead `plan` fills slots
    MAX_NEW_POSTS   3                   most posts one `plan` run creates (each one costs API credits)
    POST_TYPES      reel,carousel,image rotation used when an idea doesn't name a format
    TREND_HASHTAGS  ""                  seed hashtags; trends research runs once a week when set
    COMPETITORS     ""                  competitor usernames; analysed once a week when set
    BRAND_NAME, BRAND_REGION            optional brand details (the rest starts from the nursery preset)
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import queue
import re
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import httpx

from .ai import AIError
from .db import now_iso
from .instagram import InstagramError
from .services import NURSERY_PRESET, ServiceError, Services

log = logging.getLogger("app.cloud")

DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
SLOT_TOLERANCE = timedelta(minutes=45)  # a post this close to a slot fills it
RESEARCH_EVERY = timedelta(days=7)
TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


class CloudError(RuntimeError):
    pass


# ---------------------------------------------------------------- config


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def csv(value: str) -> list[str]:
    return [v.strip() for v in value.replace("\n", ",").split(",") if v.strip()]


def post_tz() -> ZoneInfo:
    return ZoneInfo(env("POST_TIMEZONE", "Africa/Cairo"))


# ---------------------------------------------------------------- slots


def plan_slots(now: datetime, days_ahead: int, weekdays: list[str], times: list[str], tz: ZoneInfo) -> list[datetime]:
    """Future posting slots (UTC) in the next `days_ahead` days."""
    wanted = set()
    for d in weekdays:
        key = d.lower()[:3]
        if key not in DAYS:
            raise CloudError(f"POST_DAYS: unknown day {d!r} (use mon,tue,wed,thu,fri,sat,sun)")
        wanted.add(DAYS[key])
    clock = []
    for t in times:
        try:
            hh, mm = (int(x) for x in t.split(":"))
            clock.append((hh, mm))
        except ValueError as e:
            raise CloudError(f"POST_TIMES: bad time {t!r} (use HH:MM)") from e
    local_today = now.astimezone(tz).date()
    out = []
    for offset in range(days_ahead + 1):
        day: date = local_today + timedelta(days=offset)
        if day.weekday() not in wanted:
            continue
        for hh, mm in sorted(clock):
            slot = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz).astimezone(timezone.utc)
            if slot > now:
                out.append(slot)
    return out


def free_slots(svc: Services, slots: list[datetime]) -> list[datetime]:
    taken = [datetime.fromisoformat(r["scheduled_at"]) for r in svc.db.query(
        "SELECT scheduled_at FROM posts WHERE scheduled_at IS NOT NULL AND status != 'failed'")]
    return [s for s in slots if all(abs(s - t) > SLOT_TOLERANCE for t in taken)]


# ---------------------------------------------------------------- planning


def seed_brand(svc: Services) -> None:
    """A fresh cloud database starts from the nursery preset (the web UI's Brand page shows the same)."""
    if not svc.db.get_setting("niche"):
        for key, value in NURSERY_PRESET.items():
            svc.db.set_setting(key, value)
    for key, var in (("brand_name", "BRAND_NAME"), ("region", "BRAND_REGION"),
                     ("brand_spellings", "BRAND_SPELLINGS")):
        if env(var):
            svc.db.set_setting(key, env(var))


def _stale(svc: Services, kind: str, now: datetime) -> bool:
    report = svc.db.latest_report(kind)
    return not report or now - datetime.fromisoformat(report["created_at"]) >= RESEARCH_EVERY


def weekly_research(svc: Services, now: datetime, notes: list[str]) -> None:
    usernames = [u.lstrip("@") for u in csv(env("COMPETITORS"))]
    known = {c["username"] for c in svc.db.query("SELECT username FROM competitors")}
    for u in usernames:
        if u not in known:
            svc.db.insert("competitors", username=u)
    if usernames and svc.settings.instagram_configured and _stale(svc, "competitors", now):
        try:
            svc.analyze_competitors()
            notes.append("Competitor analysis refreshed")
        except (ServiceError, AIError, InstagramError) as e:
            notes.append(f"Competitor analysis failed: {e}")
    seeds = [h.lstrip("#") for h in csv(env("TREND_HASHTAGS").replace(" ", ","))]
    if seeds and _stale(svc, "trends", now):
        try:
            svc.analyze_trends(seeds)
            notes.append("Trends refreshed")
        except (ServiceError, AIError, InstagramError) as e:
            notes.append(f"Trends research failed: {e}")


def next_idea(svc: Services, post_types: list[str]) -> tuple[str, str]:
    """(brief, post_type): an unused idea from the latest reports, else the next content pillar."""
    used = set(json.loads(svc.db.get_setting("cloud_used_ideas", "[]")))
    for kind in ("trends", "competitors"):
        report = svc.db.latest_report(kind)
        for idea in (report["data"].get("post_ideas") or []) if report else []:
            if idea["brief"] not in used:
                used.add(idea["brief"])
                svc.db.set_setting("cloud_used_ideas", json.dumps(sorted(used)[-300:], ensure_ascii=False))
                fmt = idea.get("format") if idea.get("format") in post_types else _next_type(svc, post_types)
                return f"{idea['title']}: {idea['brief']} (hook idea: {idea['hook']})", fmt
    pillars = [p.strip() for p in svc.db.get_setting("pillars").splitlines() if p.strip()] or ["نصيحة مفيدة للأهالي"]
    i = int(svc.db.get_setting("cloud_pillar_index", "0"))
    svc.db.set_setting("cloud_pillar_index", str(i + 1))
    return f"بوست قيّم وقابل للحفظ والمشاركة عن: {pillars[i % len(pillars)]}", _next_type(svc, post_types)


def _next_type(svc: Services, post_types: list[str]) -> str:
    i = int(svc.db.get_setting("cloud_type_index", "0"))
    svc.db.set_setting("cloud_type_index", str(i + 1))
    return post_types[i % len(post_types)]


def plan(svc: Services, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    notes: list[str] = []
    seed_brand(svc)
    if svc.media_sources():
        result = svc.sync_sources()
        notes.append(f"Approved folder: {result['added']} new, {result['removed']} removed"
                     + (f", errors: {'; '.join(result['errors'])}" if result["errors"] else ""))
    if svc.settings.instagram_configured and not svc.settings.dry_run:
        try:
            notes.append(f"Insights updated for {svc.sync_insights()} posts")
            svc.sync_account()
        except Exception as e:  # insights are nice to have; never block posting
            notes.append(f"Insights update failed: {e}")
    weekly_research(svc, now, notes)

    post_types = [t for t in csv(env("POST_TYPES", "reel,carousel,image")) if t in {"reel", "carousel", "image"}]
    if not post_types:
        raise CloudError("POST_TYPES must list reel, carousel and/or image")
    slots = free_slots(svc, plan_slots(now, int(env("PLAN_DAYS", "7")), csv(env("POST_DAYS", "sat,mon,wed")),
                                       csv(env("POST_TIMES", "19:30")), post_tz()))
    limit = int(env("MAX_NEW_POSTS", "3"))
    for slot in slots[:limit]:
        brief, post_type = next_idea(svc, post_types)
        try:
            pid = svc.create_post(brief, post_type, scheduled_at=slot.isoformat())
            notes.append(f"Created post #{pid} ({post_type}) for {local(slot.isoformat())}")
        except Exception as e:  # one bad post must not stop the others
            log.exception("Creating a post for %s failed", slot)
            notes.append(f"Could not create a post for {local(slot.isoformat())}: {e}")
    if len(slots) > limit:
        notes.append(f"{len(slots) - limit} more empty slots will be filled on the next runs (MAX_NEW_POSTS={limit})")
    return notes


# ---------------------------------------------------------------- publishing


class _FileHandler(BaseHTTPRequestHandler):
    """Serves exactly the allowed files under /files/, nothing else."""

    def __init__(self, *args, allowed: dict[str, Path], **kwargs):
        self.allowed = allowed
        super().__init__(*args, **kwargs)

    def log_message(self, fmt, *args):  # keep the Actions log quiet
        log.debug("file server: " + fmt, *args)

    def do_HEAD(self):
        self._serve(body=False)

    def do_GET(self):
        self._serve(body=True)

    def _serve(self, body: bool) -> None:
        name = self.path.split("?", 1)[0].removeprefix("/files/")
        path = self.allowed.get(name)
        if not path or not path.is_file():
            self.send_error(404)
            return
        size = path.stat().st_size
        start, end = 0, size - 1
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m[1] or m[2]):
            if m[1]:
                start, end = int(m[1]), min(int(m[2]) if m[2] else size - 1, size - 1)
            else:
                start = max(size - int(m[2]), 0)
            if start > end:
                self.send_error(416)
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        if body:
            with path.open("rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)


class PublicFiles:
    """Context manager: a public HTTPS base URL that serves only `allowed`, for as long as it is open."""

    def __init__(self, allowed: dict[str, Path], tunnel_cmd: list[str] | None = None,
                 start_timeout: float = 90, probe: Callable[[str], bool] | None = None):
        self.allowed = allowed
        self.tunnel_cmd = tunnel_cmd or [env("CLOUDFLARED", "cloudflared"), "tunnel", "--no-autoupdate", "--url"]
        self.start_timeout = start_timeout
        self.probe = probe or _probe
        self.server: ThreadingHTTPServer | None = None
        self.proc: subprocess.Popen | None = None

    def __enter__(self) -> str:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_FileHandler, allowed=self.allowed))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        local_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        try:
            self.proc = subprocess.Popen([*self.tunnel_cmd, local_url], stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True)
        except OSError as e:
            self.__exit__(None, None, None)
            raise CloudError(f"Could not start cloudflared: {e}") from e
        lines: queue.Queue[str] = queue.Queue()

        def drain():  # keep reading, or cloudflared blocks once the pipe is full
            for line in self.proc.stdout:
                lines.put(line)

        threading.Thread(target=drain, daemon=True).start()
        deadline = time.monotonic() + self.start_timeout
        url = None
        while url is None and time.monotonic() < deadline:
            try:
                m = TUNNEL_URL.search(lines.get(timeout=1))
                url = m.group(0) if m else None
            except queue.Empty:
                if self.proc.poll() is not None:
                    break
        if not url:
            self.__exit__(None, None, None)
            raise CloudError("The temporary tunnel did not start, so Instagram can't fetch the media")
        sample = next(iter(self.allowed), None)
        while sample and not self.probe(f"{url}/files/{sample}"):
            if time.monotonic() > deadline:
                self.__exit__(None, None, None)
                raise CloudError("The temporary tunnel started but is not reachable yet")
            time.sleep(3)
        log.info("Serving %d file(s) at %s", len(self.allowed), url)
        return url

    def __exit__(self, *exc) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.server:
            self.server.shutdown()
            self.server.server_close()


def _probe(url: str) -> bool:
    try:
        return httpx.head(url, timeout=10).status_code == 200
    except httpx.HTTPError:
        return False


def due_posts(svc: Services) -> list[dict]:
    return svc.db.query("SELECT * FROM posts WHERE status = 'approved' AND scheduled_at <= ? ORDER BY scheduled_at",
                        (now_iso(),))


def files_for(svc: Services, post: dict) -> dict[str, Path]:
    """The files Instagram will download for this post (fetched/built now, so they can be served)."""
    names = []
    if post["post_type"] == "reel":
        if post.get("video_filename"):
            names.append(post["video_filename"])
        first = svc.db.get("media", post["media_ids"][0]) if post["media_ids"] else None
        if first:  # the cover: a video's saved thumbnail, or the first photo
            if not first.get("thumb"):
                svc.ensure_local([first["id"]])
            names.append(first.get("thumb") or first["filename"])
    else:
        svc.ensure_local(post["media_ids"])
        for mid in post["media_ids"]:
            media = svc.db.get("media", mid)
            if media:  # a missing one makes publish() fail the post with a clear message
                names.append(svc.feed_version(media))
    return {n: svc.settings.media_dir / n for n in names}


def publish(svc: Services, public_files=PublicFiles) -> list[str]:
    due = due_posts(svc)
    if not due:
        return []
    notes = []
    allowed: dict[str, Path] = {}
    for post in due:
        try:
            allowed.update(files_for(svc, post))
        except ServiceError as e:
            svc.db.update("posts", post["id"], status="failed", error=str(e))
            notes.append(f"Post #{post['id']} failed: {e}")
    if not due_posts(svc):
        return notes
    if svc.settings.dry_run:
        published = svc.publish_due()
    else:
        with public_files(allowed) as url:
            svc.settings.public_base_url = url
            published = svc.publish_due()
    for post in due:
        row = svc.db.get("posts", post["id"])
        if row["id"] in published:
            notes.append(f"Published post #{row['id']} ({row['post_type']}) → {row['ig_media_id']}")
        elif row["status"] == "failed" and not any(n.startswith(f"Post #{row['id']} ") for n in notes):
            notes.append(f"Post #{row['id']} failed: {row['error']}")
    return notes


# ---------------------------------------------------------------- review from the phone


def approve(svc: Services, post_id: int, at: str = "") -> str:
    post = svc.db.get("posts", post_id)
    if not post:
        raise CloudError(f"No post #{post_id}")
    if post["status"] not in {"draft", "approved", "failed"}:
        raise CloudError(f"Post #{post_id} is {post['status']}")
    when = (datetime.fromisoformat(at.strip().replace(" ", "T")).replace(tzinfo=post_tz()).isoformat()
            if at.strip() else post.get("scheduled_at"))
    svc.approve(post_id, when)
    return f"Approved post #{post_id} for {local(svc.db.get('posts', post_id)['scheduled_at'])}"


def reject(svc: Services, post_id: int) -> str:
    post = svc.db.get("posts", post_id)
    if not post:
        raise CloudError(f"No post #{post_id}")
    if post["status"] in {"published", "publishing"}:
        raise CloudError(f"Post #{post_id} is already {post['status']}")
    if post.get("video_filename"):
        (svc.settings.media_dir / post["video_filename"]).unlink(missing_ok=True)
    svc.db.delete("posts", post_id)
    return f"Deleted post #{post_id}; the next plan run fills its slot again"


# ---------------------------------------------------------------- state hygiene


def prune(svc: Services) -> int:
    """Delete local files that are re-downloadable or no longer needed, so the saved state stays small."""
    media_dir = svc.settings.media_dir
    removed = 0
    for m in svc.db.query("SELECT filename FROM media WHERE source_key IS NOT NULL AND source != 'generated'"):
        removed += _unlink(media_dir / m["filename"])  # thumbnails are kept: they are small
    for p in svc.db.query("SELECT * FROM posts WHERE status = 'published'"):
        if p.get("video_filename"):
            removed += _unlink(media_dir / p["video_filename"])
    for f in media_dir.glob("*_feed.jpg"):
        removed += _unlink(f)  # rebuilt on demand
    for f in media_dir.glob("vo_*.wav"):
        removed += _unlink(f)
    return removed


def _unlink(path: Path) -> int:
    if path.exists():
        path.unlink()
        return 1
    return 0


# ---------------------------------------------------------------- report


def local(iso: str | None) -> str:
    if not iso:
        return "—"
    return datetime.fromisoformat(iso).astimezone(post_tz()).strftime("%a %d %b %H:%M")


def status_report(svc: Services) -> str:
    rows = svc.db.query(
        "SELECT * FROM posts WHERE status IN ('draft', 'approved', 'failed', 'publishing') "
        "OR (status = 'published' AND scheduled_at >= ?) ORDER BY scheduled_at",
        ((datetime.now(timezone.utc) - timedelta(days=7)).isoformat(),))
    if not rows:
        return "No posts yet."
    out = [f"| # | Status | When ({post_tz().key}) | Type | Score | Caption |", "|---|---|---|---|---|---|"]
    for p in rows:
        score = (p.get("quality") or {}).get("average")
        first = (p["caption"] or "").strip().splitlines()[0][:80] if p["caption"] else ""
        status = p["status"] + (" ⚠️ needs approval" if p["status"] == "draft" else "")
        out.append(f"| {p['id']} | {status} | {local(p['scheduled_at'])} | {p['post_type']} | "
                   f"{score if score is not None else '—'} | {first.replace('|', '/')} |")
    return "\n".join(out)


def report(svc: Services, title: str, notes: list[str]) -> None:
    text = f"## {title}\n\n" + "".join(f"- {n}\n" for n in notes) + "\n### Posts\n\n" + status_report(svc) + "\n"
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text)


def set_output(**values: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in values.items():
                f.write(f"{k}={v}\n")


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None, svc: Services | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cloud")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan")
    sub.add_parser("publish")
    sub.add_parser("status")
    sub.add_parser("prune")
    a = sub.add_parser("approve")
    a.add_argument("post_id", type=int)
    a.add_argument("--at", default="", help="local time, e.g. '2026-12-01 19:30' (POST_TIMEZONE)")
    r = sub.add_parser("reject")
    r.add_argument("post_id", type=int)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if svc is None:
        from .main import build_services
        svc = build_services()

    try:
        if args.command == "plan":
            report(svc, "Plan", plan(svc))
            set_output(changed="true")
        elif args.command == "publish":
            notes = publish(svc)
            set_output(changed="true" if notes else "false")
            if notes:
                report(svc, "Publish", notes)
            else:
                print("Nothing due.")
        elif args.command == "approve":
            report(svc, "Approve", [approve(svc, args.post_id, args.at)])
            set_output(changed="true")
        elif args.command == "reject":
            report(svc, "Reject", [reject(svc, args.post_id)])
            set_output(changed="true")
        elif args.command == "status":
            report(svc, "Status", [])
            set_output(changed="false")
        elif args.command == "prune":
            print(f"Pruned {prune(svc)} file(s)")
    except CloudError as e:
        print(f"::error::{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
