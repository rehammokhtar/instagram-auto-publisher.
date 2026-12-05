import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app import channels
from app.channels import ChannelError, LinkedInClient, TikTokClient, linkedin_commentary
from tests.test_app import env, make_image  # noqa: F401  (env is a fixture)
from tests.test_web import login_client


class SocialMock:
    """Fake LinkedIn + TikTok APIs, recording every call."""

    def __init__(self):
        self.calls = []
        self.tiktok_status = "PUBLISH_COMPLETE"
        self.privacy = ["SELF_ONLY", "FOLLOWER_OF_CREATOR"]

    def __call__(self, req: httpx.Request) -> httpx.Response:
        url, body = str(req.url), req.content
        self.calls.append((req.method, url, req.headers, body))
        # LinkedIn
        if "images?action=initializeUpload" in url:
            n = sum("images?action" in c[1] for c in self.calls)
            return httpx.Response(200, json={"value": {"uploadUrl": f"https://up.li/img{n}", "image": f"urn:li:image:I{n}"}})
        if url.startswith("https://up.li/"):
            return httpx.Response(201, headers={"etag": '"etag-part"'})
        if "videos?action=initializeUpload" in url:
            size = json.loads(body)["initializeUploadRequest"]["fileSizeBytes"]
            half = size // 2
            return httpx.Response(200, json={"value": {"video": "urn:li:video:V1", "uploadToken": "tok", "uploadInstructions": [
                {"uploadUrl": "https://up.li/v1", "firstByte": 0, "lastByte": half - 1},
                {"uploadUrl": "https://up.li/v2", "firstByte": half, "lastByte": size - 1}]}})
        if "videos?action=finalizeUpload" in url:
            return httpx.Response(200, json={})
        if "/rest/videos/" in url:
            return httpx.Response(200, json={"status": "AVAILABLE"})
        if url.endswith("/rest/posts"):
            return httpx.Response(201, headers={"x-restli-id": "urn:li:share:99"})
        if "linkedin.com/oauth/v2/accessToken" in url:
            return httpx.Response(200, json={"access_token": "LI_TOKEN", "expires_in": 5184000})
        if url.endswith("/v2/userinfo"):
            return httpx.Response(200, json={"sub": "abc123", "name": "Reham"})
        # TikTok
        if url.endswith("/v2/oauth/token/"):
            form = parse_qs(body.decode())
            new = "TT_NEW" if form["grant_type"][0] == "refresh_token" else "TT_TOKEN"
            return httpx.Response(200, json={"access_token": new, "expires_in": 86400, "refresh_token": "RT2",
                                             "refresh_expires_in": 31536000, "open_id": "o1"})
        if url.endswith("/creator_info/query/"):
            return httpx.Response(200, json={"data": {"creator_nickname": "nursery_tt",
                                                      "privacy_level_options": self.privacy}, "error": {"code": "ok"}})
        if url.endswith("/video/init/"):
            return httpx.Response(200, json={"data": {"publish_id": "P1", "upload_url": "https://up.tt/u"},
                                             "error": {"code": "ok"}})
        if url.startswith("https://up.tt/"):
            return httpx.Response(201)
        if url.endswith("/status/fetch/"):
            return httpx.Response(200, json={"data": {"status": self.tiktok_status, "fail_reason": "bad video"},
                                             "error": {"code": "ok"}})
        return httpx.Response(404, json={"message": f"unexpected {url}"})

    def bodies(self, part):
        return [json.loads(c[3]) for c in self.calls if part in c[1] and c[3] and c[3][:1] == b"{"]


@pytest.fixture
def mock():
    m = SocialMock()
    return m, httpx.Client(transport=httpx.MockTransport(m))


def test_linkedin_commentary_escapes_reserved_characters():
    out = linkedin_commentary("Hi (mums) #1 @all", ["kids", "#nursery"])
    assert out.startswith("Hi \\(mums\\) \\#1 \\@all")
    assert "{hashtag|\\#|kids} {hashtag|\\#|nursery}" in out


def test_linkedin_single_multi_image_and_video(mock, tmp_path):
    m, http = mock
    li = LinkedInClient("T", "urn:li:person:abc", "202610", http=http, poll_interval=0)
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"x" * 10)
    b.write_bytes(b"y" * 10)
    assert li.publish("one", images=[a]) == "urn:li:share:99"
    assert m.bodies("/rest/posts")[-1]["content"] == {"media": {"id": "urn:li:image:I1", "altText": ""}}
    li.publish("two", images=[a, b])
    assert [i["id"] for i in m.bodies("/rest/posts")[-1]["content"]["multiImage"]["images"]] == \
        ["urn:li:image:I2", "urn:li:image:I3"]
    video = tmp_path / "v.mp4"
    video.write_bytes(b"0123456789")
    li.publish("reel", video=video, title="T")
    fin = m.bodies("videos?action=finalizeUpload")[-1]["finalizeUploadRequest"]
    assert fin == {"video": "urn:li:video:V1", "uploadToken": "tok", "uploadedPartIds": ["etag-part", "etag-part"]}
    parts = [c[3] for c in m.calls if c[1] in ("https://up.li/v1", "https://up.li/v2")]
    assert b"".join(parts) == b"0123456789"  # byte ranges cover the whole file once
    post = m.bodies("/rest/posts")[-1]
    assert post["content"]["media"]["id"] == "urn:li:video:V1" and post["author"] == "urn:li:person:abc"
    hdr = [c[2] for c in m.calls if c[1].endswith("/rest/posts")][-1]
    assert hdr["linkedin-version"] == "202610" and hdr["x-restli-protocol-version"] == "2.0.0"


def test_tiktok_chunks_and_status(mock, tmp_path, monkeypatch):
    m, http = mock
    tt = TikTokClient("T", http=http, poll_interval=0)
    small = tmp_path / "s.mp4"
    small.write_bytes(b"v" * 1000)
    assert tt.publish_video(small, "title", "SELF_ONLY") == "P1"
    init = m.bodies("/video/init/")[-1]
    assert init["source_info"] == {"source": "FILE_UPLOAD", "video_size": 1000, "chunk_size": 1000, "total_chunk_count": 1}
    assert init["post_info"]["privacy_level"] == "SELF_ONLY"
    put = [c for c in m.calls if c[1] == "https://up.tt/u"][-1]
    assert put[2]["content-range"] == "bytes 0-999/1000"

    monkeypatch.setattr(channels, "TIKTOK_SINGLE_CHUNK_MAX", 100)
    monkeypatch.setattr(channels, "TIKTOK_CHUNK", 300)
    tt.publish_video(small, "t", "SELF_ONLY")
    assert m.bodies("/video/init/")[-1]["source_info"]["total_chunk_count"] == 3
    ranges = [c[2]["content-range"] for c in m.calls if c[1] == "https://up.tt/u"][-3:]
    assert ranges == ["bytes 0-299/1000", "bytes 300-599/1000", "bytes 600-999/1000"]  # last chunk takes the rest

    assert tt.wait_published("P1") == "PUBLISH_COMPLETE"
    m.tiktok_status = "FAILED"
    with pytest.raises(ChannelError, match="bad video"):
        tt.wait_published("P1")


def connect_both(svc, http):
    svc.channel_http = http
    svc.save_channel("linkedin", "Reham", {"access_token": "LI", "expires_at": time.time() + 9999,
                                           "person": "urn:li:person:abc"})
    svc.save_channel("tiktok", "nursery_tt", {"access_token": "TT", "expires_at": time.time() + 9999,
                                              "refresh_token": "RT", "refresh_expires_at": time.time() + 99999})


def test_crossposts_go_out_after_instagram(env, mock):
    svc, graph = env
    m, http = mock
    connect_both(svc, http)
    for c in ("red", "blue"):
        svc.add_media(f"{c}.png", make_image(c))
    pid = svc.create_post("x", "carousel")
    cid = svc.add_crosspost(pid, "linkedin")
    cp = svc.db.get("crossposts", cid)
    assert cp["caption"].startswith("[linkedin]") and cp["options"]["hashtags"] == ["kids", "linkedin"]
    with pytest.raises(Exception, match="فيديو"):
        svc.add_crosspost(pid, "tiktok")  # carousel can't go to TikTok

    svc.approve(pid, None)
    svc.publish(pid)
    assert svc.db.get("posts", pid)["status"] == "published"
    cp = svc.db.get("crossposts", cid)
    assert cp["status"] == "published" and cp["remote_id"] == "urn:li:share:99"
    assert len(m.bodies("/rest/posts")[-1]["content"]["multiImage"]["images"]) == 2


def test_tiktok_needs_owner_privacy_choice_and_failures_never_block_instagram(env, mock):
    svc, _ = env
    m, http = mock
    connect_both(svc, http)
    for c in ("red", "green"):
        svc.add_media(f"{c}.png", make_image(c))
    pid = svc.create_post("reel", "reel")
    cid = svc.add_crosspost(pid, "tiktok")  # no privacy chosen yet
    svc.approve(pid, None)
    svc.publish(pid)
    assert svc.db.get("posts", pid)["status"] == "published"  # Instagram went out anyway
    cp = svc.db.get("crossposts", cid)
    assert cp["status"] == "failed" and "اختاري" in cp["error"]

    svc.db.update("crossposts", cid, options={**cp["options"], "privacy_level": "PUBLIC_TO_EVERYONE"})
    with pytest.raises(Exception, match="مش متاح"):
        svc.publish_crosspost(cid)  # not in the account's options (unaudited app / private account)
    svc.db.update("crossposts", cid, options={**cp["options"], "privacy_level": "SELF_ONLY"})
    assert svc.publish_crosspost(cid) == "P1"
    init = m.bodies("/video/init/")[-1]["post_info"]
    assert init["title"].startswith("[tiktok]") and "#kids" in init["title"]
    with pytest.raises(Exception):
        svc.publish_crosspost(cid)  # never twice


def test_tiktok_token_refreshes_and_linkedin_expiry(env, mock):
    svc, _ = env
    m, http = mock
    connect_both(svc, http)
    auth = svc.channel("tiktok")["auth"]
    svc.save_channel("tiktok", "nursery_tt", {**auth, "expires_at": time.time() - 10})
    assert svc.tiktok_client().token == "TT_NEW"
    saved = svc.channel("tiktok")["auth"]
    assert saved["access_token"] == "TT_NEW" and saved["refresh_token"] == "RT2"  # rotated token stored

    li = svc.channel("linkedin")["auth"]
    svc.save_channel("linkedin", "Reham", {**li, "expires_at": time.time() - 1})
    with pytest.raises(ChannelError, match="60"):
        svc.linkedin_client()
    svc.settings.linkedin_org_id = "777"
    svc.save_channel("linkedin", "Reham", {**li, "expires_at": time.time() + 99})
    assert svc.linkedin_client().author == "urn:li:organization:777"


def test_connect_pages_and_oauth_state(env, mock, monkeypatch):
    svc, _ = env
    m, http = mock
    svc.settings.public_base_url = "https://1-2-3-4.sslip.io"
    svc.settings.linkedin_client_id, svc.settings.linkedin_client_secret = "cid", "sec"
    svc.settings.tiktok_client_key, svc.settings.tiktok_client_secret = "ckey", "tsec"
    client = login_client(svc)
    page = client.get("/channels").text
    assert "اربطي LinkedIn" in page and "اربطي TikTok" in page

    r = client.get("/connect/linkedin", follow_redirects=False)
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["redirect_uri"] == ["https://1-2-3-4.sslip.io/connect/linkedin/callback"]
    assert "w_member_social" in q["scope"][0]
    bad = client.get("/connect/linkedin/callback?code=c&state=wrong", follow_redirects=False)
    assert "err=" in bad.headers["location"]  # forged/old state refused (and the state is used up)

    real_client = httpx.Client
    monkeypatch.setattr(channels.httpx, "Client", lambda **kw: http)
    client.get("/connect/linkedin", follow_redirects=False)
    state = svc.db.get_setting("oauth_state_linkedin")
    ok = client.get(f"/connect/linkedin/callback?code=c&state={state}", follow_redirects=False)
    assert "msg=" in ok.headers["location"]
    assert svc.channel("linkedin")["auth"]["person"] == "urn:li:person:abc123"

    r = client.get("/connect/tiktok", follow_redirects=False)
    assert parse_qs(urlparse(r.headers["location"]).query)["scope"] == ["user.info.basic,video.publish"]
    svc.channel_http = http
    state = svc.db.get_setting("oauth_state_tiktok")
    client.get(f"/connect/tiktok/callback?code=c&state={state}")
    assert svc.channel("tiktok")["name"] == "nursery_tt"
    assert "متوصل: nursery_tt" in client.get("/channels").text
    monkeypatch.setattr(channels.httpx, "Client", real_client)


def test_post_page_crosspost_flow(env, mock):
    svc, _ = env
    m, http = mock
    connect_both(svc, http)
    for c in ("red", "green"):
        svc.add_media(f"{c}.png", make_image(c))
    pid = svc.create_post("reel", "reel")
    client = login_client(svc)
    page = client.get(f"/posts/{pid}").text
    assert "انشري كمان على" in page and "اعملي نسخة TikTok" in page
    client.post(f"/posts/{pid}/crosspost/tiktok")
    page = client.get(f"/posts/{pid}").text
    assert "SELF_ONLY" in page and "FOLLOWER_OF_CREATOR" in page and "Music Usage Confirmation" in page
    cid = svc.db.query("SELECT id FROM crossposts")[0]["id"]
    client.post(f"/crossposts/{cid}/edit", data={"caption": "new cap", "hashtags": "#a b", "privacy_level": "SELF_ONLY",
                                                  "disable_duet": "1"})
    cp = svc.db.get("crossposts", cid)
    assert cp["caption"] == "new cap" and cp["options"]["hashtags"] == ["a", "b"]
    assert cp["options"]["privacy_level"] == "SELF_ONLY" and cp["options"]["disable_duet"] is True
    svc.approve(pid, None)
    svc.publish(pid)
    assert svc.db.get("crossposts", cid)["status"] == "published"
    assert "urn" not in client.get(f"/posts/{pid}").text or "P1" in client.get(f"/posts/{pid}").text
