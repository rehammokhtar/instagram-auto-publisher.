"""Create new images and video clips with Google's Gemini API (images: Gemini image models, video: Veo).

One API key (GEMINI_API_KEY from Google AI Studio) covers both. Model names change often, so they are
configurable (GEMINI_IMAGE_MODEL / GEMINI_VIDEO_MODEL).
"""

from __future__ import annotations

import base64
import logging
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)

BASE = "https://generativelanguage.googleapis.com/v1beta"


class GenerationError(RuntimeError):
    pass


class MediaGenerator:
    def __init__(self, api_key: str, image_model: str, video_model: str, http: httpx.Client | None = None,
                 poll_interval: float = 10.0, poll_timeout: float = 600.0):
        self.api_key = api_key
        self.image_model = image_model
        self.video_model = video_model
        self.http = http or httpx.Client(timeout=180, follow_redirects=True)
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout

    @property
    def headers(self) -> dict:
        return {"x-goog-api-key": self.api_key}

    def _call(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            resp = self.http.request(method, url, headers=self.headers, **kwargs)
        except httpx.HTTPError as e:
            raise GenerationError(f"Network error talking to Gemini: {e}") from e
        if resp.status_code >= 400:
            try:
                msg = resp.json().get("error", {}).get("message", "")
            except ValueError:
                msg = resp.text[:200]
            raise GenerationError(f"Gemini error {resp.status_code}: {msg}")
        return resp

    # ------------------------------------------------------------ images

    def generate_image(self, prompt: str, aspect_ratio: str = "4:5") -> bytes:
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": aspect_ratio}},
        }
        data = self._call("POST", f"{BASE}/models/{self.image_model}:generateContent", json=body).json()
        for cand in data.get("candidates", []):
            for part in (cand.get("content") or {}).get("parts", []):
                inline = part.get("inlineData") or part.get("inline_data")
                if inline and inline.get("data"):
                    return base64.b64decode(inline["data"])
        reason = (data.get("promptFeedback") or {}).get("blockReason") or (
            data.get("candidates") or [{}])[0].get("finishReason", "no image returned")
        raise GenerationError(f"Gemini returned no image ({reason})")

    # ------------------------------------------------------------ video

    def generate_video(self, prompt: str, aspect_ratio: str = "9:16") -> bytes:
        body = {"instances": [{"prompt": prompt}], "parameters": {"aspectRatio": aspect_ratio}}
        op = self._call("POST", f"{BASE}/models/{self.video_model}:predictLongRunning", json=body).json()
        name = op.get("name")
        if not name:
            raise GenerationError("Gemini did not start the video job")
        deadline = time.monotonic() + self.poll_timeout
        while not op.get("done"):
            if time.monotonic() > deadline:
                raise GenerationError("Timed out waiting for the video")
            time.sleep(self.poll_interval)
            op = self._call("GET", f"{BASE}/{name}").json()
        if op.get("error"):
            raise GenerationError(f"Video generation failed: {op['error'].get('message', op['error'])}")
        uri = _find_video_uri(op.get("response") or {})
        if not uri:
            raise GenerationError("Video finished but no file was returned (it may have been filtered)")
        return self._call("GET", uri).content


def _find_video_uri(node: Any) -> str | None:
    """The response nests the file under a few different shapes across API versions; find the first uri."""
    if isinstance(node, dict):
        if isinstance(node.get("uri"), str):
            return node["uri"]
        for value in node.values():
            found = _find_video_uri(value)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_video_uri(item)
            if found:
                return found
    return None
