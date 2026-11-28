"""Extra channels a post can also go to: LinkedIn and TikTok.

Instagram stays the main channel. When an Instagram post is published, its cross-posts (with captions
rewritten for each platform) go out right after it.

LinkedIn: "Share on LinkedIn" (scope w_member_social) posts on the owner's own profile. Company pages need
LinkedIn's Community Management approval (scope w_organization_social); set LINKEDIN_ORG_ID once approved.
TikTok: Content Posting API, direct post of a video (reels only). Until TikTok audits the app, posts can only
go to a private account; the privacy level must be chosen by the owner from the options TikTok returns.

Endpoints follow the platforms' published docs; anything not yet verified live is marked "verify live".
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

LINKEDIN_API = "https://api.linkedin.com"
TIKTOK_API = "https://open.tiktokapis.com"
TIKTOK_SINGLE_CHUNK_MAX = 64 * 1024 * 1024
TIKTOK_CHUNK = 10 * 1024 * 1024
PLATFORMS = {"linkedin": "LinkedIn", "tiktok": "TikTok"}


class ChannelError(RuntimeError):
    pass


def _check(resp: httpx.Response, what: str) -> httpx.Response:
    if resp.status_code >= 400:
        try:
            body = resp.json()
            msg = body.get("message") or (body.get("error") or {}).get("message") or body.get("error_description")
        except ValueError:
            msg = resp.text[:200]
        raise ChannelError(f"{what}: HTTP {resp.status_code} {msg or ''}".strip())
    return resp


# ---------------------------------------------------------------- LinkedIn

LITTLE_TEXT_RESERVED = re.compile(r"([\\|{}@\[\]()<>#*_~])")


def linkedin_commentary(text: str, hashtags: list[str] | None = None) -> str:
    """LinkedIn 'little text' format: reserved characters are escaped, hashtags use the hashtag template."""
    body = LITTLE_TEXT_RESERVED.sub(r"\\\1", text.strip())
    tags = " ".join("{hashtag|\\#|" + re.sub(r"[^\w]", "", t.lstrip("#")) + "}"
                    for t in (hashtags or []) if re.sub(r"[^\w]", "", t.lstrip("#")))
    return f"{body}\n\n{tags}".strip()[:3000]


class LinkedInClient:
    def __init__(self, token: str, author: str, version: str = "202610", http: httpx.Client | None = None,
                 poll_interval: float = 5.0, poll_timeout: float = 180.0):
        self.token, self.author, self.version = token, author, version
        self.http = http or httpx.Client(timeout=120)
        self.poll_interval, self.poll_timeout = poll_interval, poll_timeout

    @property
    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "LinkedIn-Version": self.version,
                "X-Restli-Protocol-Version": "2.0.0", "Content-Type": "application/json"}

    def _post(self, path: str, body: dict, what: str) -> httpx.Response:
        try:
            resp = self.http.post(f"{LINKEDIN_API}{path}", headers=self.headers, content=json.dumps(body))
        except httpx.HTTPError as e:
            raise ChannelError(f"LinkedIn network error: {e}") from e
        return _check(resp, f"LinkedIn {what}")

    def upload_image(self, path: Path) -> str:
        init = self._post("/rest/images?action=initializeUpload",
                          {"initializeUploadRequest": {"owner": self.author}}, "image upload").json()["value"]
        _check(self.http.put(init["uploadUrl"], content=path.read_bytes(),
                             headers={"Authorization": f"Bearer {self.token}"}), "LinkedIn image bytes")
        return init["image"]

    def upload_video(self, path: Path) -> str:
        data = path.read_bytes()
        init = self._post("/rest/videos?action=initializeUpload", {"initializeUploadRequest": {
            "owner": self.author, "fileSizeBytes": len(data), "uploadCaptions": False, "uploadThumbnail": False,
        }}, "video upload").json()["value"]
        etags = []
        for part in init["uploadInstructions"]:
            chunk = data[part["firstByte"]:part["lastByte"] + 1]
            resp = _check(self.http.put(part["uploadUrl"], content=chunk,
                                        headers={"Content-Type": "application/octet-stream"}), "LinkedIn video part")
            etags.append(resp.headers.get("etag", "").strip('"'))
        self._post("/rest/videos?action=finalizeUpload", {"finalizeUploadRequest": {
            "video": init["video"], "uploadToken": init.get("uploadToken", ""), "uploadedPartIds": etags,
        }}, "video finalize")
        self._wait_available(init["video"])
        return init["video"]

    def _wait_available(self, urn: str) -> None:
        """Videos must finish processing before a post can use them (verify live: some accounts don't wait)."""
        deadline = time.monotonic() + self.poll_timeout
        quoted = urn.replace(":", "%3A")
        while time.monotonic() < deadline:
            try:
                status = self.http.get(f"{LINKEDIN_API}/rest/videos/{quoted}", headers=self.headers).json().get("status")
            except (httpx.HTTPError, ValueError):
                status = None
            if status == "AVAILABLE":
                return
            if status == "PROCESSING_FAILED":
                raise ChannelError("LinkedIn could not process the video")
            time.sleep(self.poll_interval)

    def publish(self, commentary: str, images: list[Path] | None = None, video: Path | None = None,
                title: str = "") -> str:
        body = {"author": self.author, "commentary": commentary, "visibility": "PUBLIC",
                "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [],
                                 "thirdPartyDistributionChannels": []},
                "lifecycleState": "PUBLISHED", "isReshareDisabledByAuthor": False}
        if video:
            body["content"] = {"media": {"id": self.upload_video(video), "title": title[:200]}}
        elif images and len(images) == 1:
            body["content"] = {"media": {"id": self.upload_image(images[0]), "altText": title[:300]}}
        elif images:
            body["content"] = {"multiImage": {"images": [{"id": self.upload_image(p), "altText": ""}
                                                         for p in images[:20]]}}
        resp = self._post("/rest/posts", body, "post")
        return resp.headers.get("x-restli-id", "")


def linkedin_auth_url(client_id: str, redirect_uri: str, state: str, company: bool = False) -> str:
    scope = "openid profile w_member_social" + (" w_organization_social" if company else "")
    return "https://www.linkedin.com/oauth/v2/authorization?" + urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "state": state,
        "scope": scope})


def linkedin_exchange(code: str, client_id: str, secret: str, redirect_uri: str,
                      http: httpx.Client | None = None) -> dict:
    http = http or httpx.Client(timeout=30)
    tok = _check(http.post("https://www.linkedin.com/oauth/v2/accessToken", data={
        "grant_type": "authorization_code", "code": code, "client_id": client_id, "client_secret": secret,
        "redirect_uri": redirect_uri}), "LinkedIn login").json()
    me = _check(http.get(f"{LINKEDIN_API}/v2/userinfo", headers={"Authorization": f"Bearer {tok['access_token']}"}),
                "LinkedIn profile").json()
    return {"access_token": tok["access_token"], "expires_at": int(time.time()) + int(tok.get("expires_in", 0)),
            "person": f"urn:li:person:{me['sub']}", "name": me.get("name") or me.get("given_name") or "LinkedIn"}


# ---------------------------------------------------------------- TikTok


class TikTokClient:
    def __init__(self, access_token: str, http: httpx.Client | None = None, poll_interval: float = 5.0,
                 poll_timeout: float = 300.0):
        self.token = access_token
        self.http = http or httpx.Client(timeout=120)
        self.poll_interval, self.poll_timeout = poll_interval, poll_timeout

    def _call(self, path: str, body: dict, what: str) -> dict:
        try:
            resp = self.http.post(f"{TIKTOK_API}{path}", content=json.dumps(body), headers={
                "Authorization": f"Bearer {self.token}", "Content-Type": "application/json; charset=UTF-8"})
        except httpx.HTTPError as e:
            raise ChannelError(f"TikTok network error: {e}") from e
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        err = payload.get("error") or {}
        if resp.status_code >= 400 or (err.get("code") not in (None, "ok")):
            raise ChannelError(f"TikTok {what}: {err.get('code') or resp.status_code} {err.get('message', '')}".strip())
        return payload.get("data") or {}

    def creator_info(self) -> dict:
        return self._call("/v2/post/publish/creator_info/query/", {}, "creator info")

    def publish_video(self, path: Path, title: str, privacy_level: str, disable_comment: bool = False,
                      disable_duet: bool = False, disable_stitch: bool = False, is_aigc: bool = False) -> str:
        size = path.stat().st_size
        if size <= TIKTOK_SINGLE_CHUNK_MAX:
            chunk, count = size, 1
        else:  # the last chunk takes the remainder
            chunk, count = TIKTOK_CHUNK, size // TIKTOK_CHUNK
        data = self._call("/v2/post/publish/video/init/", {
            "post_info": {"title": title[:2200], "privacy_level": privacy_level, "disable_comment": disable_comment,
                          "disable_duet": disable_duet, "disable_stitch": disable_stitch,
                          "video_cover_timestamp_ms": 1000, "is_aigc": is_aigc},
            "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk,
                            "total_chunk_count": count},
        }, "upload start")
        with path.open("rb") as f:
            for i in range(count):
                first = i * chunk
                last = size - 1 if i == count - 1 else first + chunk - 1
                f.seek(first)
                part = f.read(last - first + 1)
                _check(self.http.put(data["upload_url"], content=part, headers={
                    "Content-Type": "video/mp4", "Content-Length": str(len(part)),
                    "Content-Range": f"bytes {first}-{last}/{size}"}), "TikTok upload")
        return data["publish_id"]

    def wait_published(self, publish_id: str) -> str:
        deadline = time.monotonic() + self.poll_timeout
        status = ""
        while time.monotonic() < deadline:
            d = self._call("/v2/post/publish/status/fetch/", {"publish_id": publish_id}, "status")
            status = d.get("status", "")
            if status == "PUBLISH_COMPLETE":
                return status
            if status == "FAILED":
                raise ChannelError(f"TikTok rejected the video: {d.get('fail_reason') or 'unknown reason'}")
            time.sleep(self.poll_interval)
        return status or "PROCESSING"  # still processing: TikTok finishes it on its side


def tiktok_auth_url(client_key: str, redirect_uri: str, state: str) -> str:
    return "https://www.tiktok.com/v2/auth/authorize/?" + urlencode({
        "client_key": client_key, "scope": "user.info.basic,video.publish", "response_type": "code",
        "redirect_uri": redirect_uri, "state": state})


def tiktok_token(client_key: str, secret: str, http: httpx.Client | None = None, *, code: str = "",
                 redirect_uri: str = "", refresh_token: str = "") -> dict:
    """Exchange a login code, or refresh. TikTok may rotate the refresh token: always store what comes back."""
    http = http or httpx.Client(timeout=30)
    body = {"client_key": client_key, "client_secret": secret}
    if refresh_token:
        body.update(grant_type="refresh_token", refresh_token=refresh_token)
    else:
        body.update(grant_type="authorization_code", code=code, redirect_uri=redirect_uri)
    resp = _check(http.post(f"{TIKTOK_API}/v2/oauth/token/", data=body), "TikTok login")
    tok = resp.json()
    if "access_token" not in tok:
        raise ChannelError(f"TikTok login: {tok.get('error_description') or tok.get('error') or 'no token'}")
    now = int(time.time())
    return {"access_token": tok["access_token"], "expires_at": now + int(tok.get("expires_in", 0)),
            "refresh_token": tok.get("refresh_token", refresh_token),
            "refresh_expires_at": now + int(tok.get("refresh_expires_in", 0)), "open_id": tok.get("open_id", "")}
