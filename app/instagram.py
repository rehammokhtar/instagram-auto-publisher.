"""Instagram Graph API client: publishing, competitor lookups (Business Discovery), hashtags."""

from __future__ import annotations

import json
import logging
import statistics
import time
import uuid
from typing import Any

import httpx

log = logging.getLogger(__name__)

MEDIA_FIELDS = "caption,like_count,comments_count,media_type,permalink,timestamp"


class InstagramError(RuntimeError):
    pass


class InstagramClient:
    def __init__(
        self,
        user_id: str,
        access_token: str,
        api_version: str = "v23.0",
        dry_run: bool = False,
        http: httpx.Client | None = None,
        poll_interval: float = 5.0,
        poll_timeout: float = 300.0,
    ):
        self.user_id = user_id
        self.token = access_token
        self.base = f"https://graph.facebook.com/{api_version}"
        self.dry_run = dry_run
        self.http = http or httpx.Client(timeout=60)
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout

    # ------------------------------------------------------------ low level

    def _request(self, method: str, path: str, **params: Any) -> dict:
        if not (self.user_id and self.token):
            raise InstagramError("Instagram is not configured: set IG_USER_ID and IG_ACCESS_TOKEN")
        params["access_token"] = self.token
        try:
            if method == "GET":
                resp = self.http.get(f"{self.base}/{path}", params=params)
            else:
                resp = self.http.post(f"{self.base}/{path}", data=params)
        except httpx.HTTPError as e:
            raise InstagramError(f"Network error talking to Instagram: {e}") from e
        body = resp.json() if resp.content else {}
        if resp.status_code >= 400 or "error" in body:
            err = body.get("error", {})
            raise InstagramError(err.get("error_user_msg") or err.get("message") or f"HTTP {resp.status_code}")
        return body

    # ------------------------------------------------------------ publishing

    def _create_container(self, **params: Any) -> str:
        return self._request("POST", f"{self.user_id}/media", **params)["id"]

    def _wait_ready(self, container_id: str) -> None:
        deadline = time.monotonic() + self.poll_timeout
        while True:
            status = self._request("GET", container_id, fields="status_code,status").get("status_code")
            if status in (None, "FINISHED"):
                return
            if status in ("ERROR", "EXPIRED"):
                raise InstagramError(f"Instagram could not process the media (status {status})")
            if time.monotonic() > deadline:
                raise InstagramError("Timed out waiting for Instagram to process the media")
            time.sleep(self.poll_interval)

    def _publish(self, container_id: str) -> str:
        self._wait_ready(container_id)
        return self._request("POST", f"{self.user_id}/media_publish", creation_id=container_id)["id"]

    def publish_image(self, image_url: str, caption: str) -> str:
        if self.dry_run:
            return self._fake("image", image_url, caption)
        return self._publish(self._create_container(image_url=image_url, caption=caption))

    def publish_carousel(self, image_urls: list[str], caption: str) -> str:
        if not 2 <= len(image_urls) <= 10:
            raise InstagramError("A carousel needs 2-10 images")
        if self.dry_run:
            return self._fake("carousel", ", ".join(image_urls), caption)
        children = []
        for url in image_urls:
            child = self._create_container(image_url=url, is_carousel_item="true")
            self._wait_ready(child)
            children.append(child)
        parent = self._create_container(media_type="CAROUSEL", children=",".join(children), caption=caption)
        return self._publish(parent)

    def publish_reel(self, video_url: str, caption: str, cover_url: str | None = None) -> str:
        if self.dry_run:
            return self._fake("reel", video_url, caption)
        params: dict[str, Any] = {"media_type": "REELS", "video_url": video_url, "caption": caption,
                                  "share_to_feed": "true"}
        if cover_url:
            params["cover_url"] = cover_url
        return self._publish(self._create_container(**params))

    @staticmethod
    def _fake(kind: str, url: str, caption: str) -> str:
        fake_id = f"dryrun-{uuid.uuid4().hex[:10]}"
        log.info("[DRY RUN] would publish %s %s (caption %d chars) -> %s", kind, url, len(caption), fake_id)
        return fake_id

    # ------------------------------------------------------------ research

    def business_discovery(self, username: str, limit: int = 25) -> dict:
        """Public profile + recent posts of another Business/Creator account."""
        username = username.lstrip("@").strip()
        fields = (
            f"business_discovery.username({username})"
            f"{{username,name,biography,followers_count,media_count,media.limit({limit}){{{MEDIA_FIELDS}}}}}"
        )
        data = self._request("GET", self.user_id, fields=fields)["business_discovery"]
        posts = data.pop("media", {}).get("data", [])
        followers = data.get("followers_count") or 0
        for p in posts:
            p["engagement"] = (p.get("like_count") or 0) + (p.get("comments_count") or 0)
            p["engagement_rate"] = round(p["engagement"] / followers * 100, 2) if followers else None
            if p.get("caption"):
                p["caption"] = p["caption"][:600]
        mark_outliers(posts)
        data["posts"] = posts
        return data

    def media_insights(self, media_id: str) -> dict:
        """Reach, saves, shares and total interactions for one of OUR posts."""
        rows = self._request("GET", f"{media_id}/insights", metric="reach,saved,shares,total_interactions")
        return {r["name"]: (r.get("values") or [{}])[0].get("value", r.get("total_value", {}).get("value"))
                for r in rows.get("data", [])}

    def account_info(self) -> dict:
        """Our own profile numbers."""
        return self._request("GET", self.user_id, fields="username,followers_count,follows_count,media_count")

    def recent_media(self, limit: int = 50) -> list[dict]:
        """Our latest posts, including ones published outside this app."""
        fields = ("id,caption,media_type,media_product_type,permalink,timestamp,like_count,comments_count,"
                  "thumbnail_url,media_url")
        return self._request("GET", f"{self.user_id}/media", fields=fields, limit=limit).get("data", [])

    # ------------------------------------------------------------ inbox
    # Comments need the instagram_manage_comments permission; DMs need instagram_manage_messages
    # and go through the Facebook Page linked to the account.

    def media_comments(self, media_id: str, limit: int = 50) -> list[dict]:
        return self._request(
            "GET", f"{media_id}/comments", limit=limit,
            fields="id,text,username,timestamp,like_count,replies{id,text,username,timestamp}",
        ).get("data", [])

    def reply_comment(self, comment_id: str, message: str) -> str:
        if self.dry_run:
            return self._fake("comment reply", comment_id, message)
        return self._request("POST", f"{comment_id}/replies", message=message)["id"]

    def hide_comment(self, comment_id: str, hide: bool = True) -> None:
        if not self.dry_run:
            self._request("POST", comment_id, hide="true" if hide else "false")

    def conversations(self, page_id: str, limit: int = 25) -> list[dict]:
        return self._request(
            "GET", f"{page_id}/conversations", platform="instagram", limit=limit,
            fields="id,updated_time,participants,messages.limit(10){id,message,from,created_time}",
        ).get("data", [])

    def send_dm(self, page_id: str, recipient_id: str, text: str) -> str:
        if self.dry_run:
            return self._fake("dm", recipient_id, text)
        body = self._request("POST", f"{page_id}/messages", messaging_type="RESPONSE",
                             recipient=json.dumps({"id": recipient_id}),
                             message=json.dumps({"text": text}, ensure_ascii=False))
        return body.get("message_id", "")

    def hashtag_top_media(self, hashtag: str, limit: int = 15) -> dict:
        """Top posts for a hashtag. Instagram allows 30 unique hashtags per 7 days per account."""
        tag = hashtag.lstrip("#").strip()
        found = self._request("GET", "ig_hashtag_search", user_id=self.user_id, q=tag).get("data", [])
        if not found:
            return {"hashtag": tag, "posts": []}
        media = self._request(
            "GET", f"{found[0]['id']}/top_media", user_id=self.user_id, fields=MEDIA_FIELDS, limit=limit
        ).get("data", [])
        for p in media:
            if p.get("caption"):
                p["caption"] = p["caption"][:400]
        return {"hashtag": tag, "posts": media}


def mark_outliers(posts: list[dict], factor: float = 2.0) -> None:
    """Flag posts whose engagement is >= factor x the account's median (the 'viral' ones)."""
    values = [p.get("engagement", 0) for p in posts]
    median = statistics.median(values) if values else 0
    for p in posts:
        ratio = round(p.get("engagement", 0) / median, 1) if median else 0
        p["times_median"] = ratio
        p["is_outlier"] = bool(median) and ratio >= factor
