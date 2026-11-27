"""Everything that talks to Claude.

Each function returns a validated Pydantic object (structured outputs), so the rest
of the app never parses free text.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Literal, TypeVar

import anthropic
from pydantic import BaseModel, Field

MODEL = "claude-opus-5-5"
# If the model declines on a safety policy, the API retries on a fallback model inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

T = TypeVar("T", bound=BaseModel)


class AIError(RuntimeError):
    pass


# ---------------------------------------------------------------- schemas


class ImageAnalysis(BaseModel):
    description: str = Field(description="One or two sentences: what is in the image, in the brand's language")
    tags: list[str] = Field(description="5-10 short keywords (subject, colours, mood, setting)")
    best_use: str = Field(description="Which kind of post/scene this image suits best")


class ReelScene(BaseModel):
    media_id: int = Field(description="id of an image from the media library")
    text: str = Field(description="Short on-screen text for this scene (max ~8 words)")
    seconds: float = Field(description="Scene duration, 1.5-5 seconds")


class PostDraft(BaseModel):
    caption: str = Field(description="Full Instagram caption with a strong first-line hook and a call to action")
    hashtags: list[str] = Field(description="8-15 relevant hashtags without the # sign")
    media_ids: list[int] = Field(description="Image ids from the library to use, in order (image: 1, carousel: 2-10)")
    reel_scenes: list[ReelScene] = Field(description="Only for reels: 3-8 scenes in order; empty otherwise")
    reasoning: str = Field(description="One sentence on why these images and this angle were chosen")


class AccountInsight(BaseModel):
    username: str
    content_themes: list[str]
    best_formats: list[str]
    posting_frequency: str
    what_works: list[str]
    weaknesses: list[str]


class PostIdea(BaseModel):
    title: str
    format: Literal["image", "carousel", "reel"]
    hook: str
    brief: str = Field(description="A ready-to-use brief to generate this post")


class CompetitorReport(BaseModel):
    summary: str
    accounts: list[AccountInsight]
    opportunities: list[str] = Field(description="Gaps the brand can win")
    post_ideas: list[PostIdea]


class Trend(BaseModel):
    name: str
    why_now: str
    how_to_use: str


class TrendReport(BaseModel):
    summary: str
    trends: list[Trend]
    hashtags_to_use: list[str] = Field(description="Without the # sign")
    post_ideas: list[PostIdea]


# ---------------------------------------------------------------- client


class ContentAI:
    def __init__(self, client: anthropic.Anthropic | None = None, model: str = MODEL):
        self._client = client
        self.model = model

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            self._client = anthropic.Anthropic()
        return self._client

    def _parse(self, schema: type[T], content: list | str, system: str, effort: str = "medium") -> T:
        try:
            response = self.client.beta.messages.parse(
                model=self.model,
                max_tokens=16000,
                system=system,
                messages=[{"role": "user", "content": content}],
                thinking={"type": "adaptive"},
                output_config={"effort": effort},
                output_format=schema,
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.APIStatusError as e:
            raise AIError(f"Claude API error ({e.status_code}): {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise AIError("Could not reach the Claude API") from e
        if response.stop_reason == "refusal":
            raise AIError("Claude declined this request")
        if response.stop_reason == "max_tokens" or response.parsed_output is None:
            raise AIError("Claude's answer was incomplete; try again")
        return response.parsed_output

    # ------------------------------------------------------------ media

    def analyze_image(self, path: Path, brand: str) -> ImageAnalysis:
        media_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        data = base64.standard_b64encode(path.read_bytes()).decode()
        return self._parse(
            ImageAnalysis,
            [
                {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}},
                {"type": "text", "text": f"Brand profile:\n{brand}\n\nDescribe this image for the content library."},
            ],
            system=(
                "You catalogue images for an Instagram content team. Be concrete and visual so a writer "
                "who cannot see the image can pick it for the right post."
            ),
            effort="low",
        )

    # ------------------------------------------------------------ posts

    def generate_post(
        self,
        brief: str,
        post_type: str,
        brand: str,
        library: list[dict],
        trends: dict | None = None,
        preferred_media_ids: list[int] | None = None,
    ) -> PostDraft:
        catalog = "\n".join(
            f"- id={m['id']}: {m['description']} (tags: {', '.join(m.get('tags') or [])})" for m in library
        )
        trend_txt = ""
        if trends:
            trend_txt = "\n\nCurrent trends and hashtags:\n" + json.dumps(
                {"trends": trends.get("trends"), "hashtags": trends.get("hashtags_to_use")}, ensure_ascii=False
            )
        preferred = ""
        if preferred_media_ids:
            preferred = f"\n\nThe user picked these image ids, use them: {preferred_media_ids}"
        rules = {
            "image": "Choose exactly 1 image. reel_scenes must be empty.",
            "carousel": "Choose 2-10 images in a logical story order. reel_scenes must be empty.",
            "reel": "Write 3-8 reel_scenes; each uses one library image and short on-screen text. "
            "media_ids = the images used, in order. Total length 10-30 seconds.",
        }[post_type]
        prompt = (
            f"Brand profile:\n{brand}\n\nPost type: {post_type}\nBrief: {brief}\n\n"
            f"Media library (only use these ids, and only images whose content truly fits the scene):\n{catalog}"
            f"{trend_txt}{preferred}\n\nRules: {rules}"
        )
        draft = self._parse(
            PostDraft,
            prompt,
            system=(
                "You are a senior Instagram content strategist. Write in the brand's language and tone. "
                "Match each image to the text it appears with: never pair an image with a message its "
                "content doesn't support."
            ),
        )
        return self._validate_media(draft, post_type, {m["id"] for m in library})

    @staticmethod
    def _validate_media(draft: PostDraft, post_type: str, valid_ids: set[int]) -> PostDraft:
        draft.media_ids = [i for i in draft.media_ids if i in valid_ids]
        draft.reel_scenes = [s for s in draft.reel_scenes if s.media_id in valid_ids]
        for scene in draft.reel_scenes:
            scene.seconds = min(max(scene.seconds, 1.5), 5.0)
        draft.hashtags = [h.lstrip("#").replace(" ", "") for h in draft.hashtags if h.strip()]
        if post_type == "reel":
            if not draft.reel_scenes:
                raise AIError("Claude did not return usable reel scenes; upload more images or retry")
            draft.media_ids = list(dict.fromkeys(s.media_id for s in draft.reel_scenes))
        else:
            draft.reel_scenes = []
            if not draft.media_ids:
                raise AIError("Claude did not pick any valid image from the library")
            draft.media_ids = draft.media_ids[:1] if post_type == "image" else draft.media_ids[:10]
        return draft

    # ------------------------------------------------------------ research

    def analyze_competitors(self, snapshots: list[dict], brand: str) -> CompetitorReport:
        return self._parse(
            CompetitorReport,
            f"Brand profile:\n{brand}\n\nCompetitor data from the Instagram API "
            f"(recent posts with likes/comments):\n{json.dumps(snapshots, ensure_ascii=False)[:150_000]}",
            system=(
                "You are an Instagram competitive analyst. Base every claim on the numbers given "
                "(engagement per format, topics of top posts, posting cadence). Ideas must fit the brand."
            ),
            effort="high",
        )

    def research_trends_web(self, brand: str, seed_hashtags: list[str]) -> str:
        """Free-text trend research with Claude's web search tool."""
        messages: list = [
            {
                "role": "user",
                "content": (
                    f"Brand profile:\n{brand}\n\nSeed hashtags: {', '.join(seed_hashtags) or '-'}\n\n"
                    "Search the web for what is trending on Instagram right now in this niche and region: "
                    "Reels formats, audio/sound trends, topics, memes, seasonal moments in the next 2 weeks, "
                    "and rising hashtags. Return concise notes with dates."
                ),
            }
        ]
        try:
            for _ in range(5):  # pause_turn continuation for long server-tool runs
                response = self.client.messages.create(
                    model=self.model,
                    max_tokens=16000,
                    messages=messages,
                    tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": 8}],
                    thinking={"type": "adaptive"},
                )
                if response.stop_reason != "pause_turn":
                    break
                messages = [messages[0], {"role": "assistant", "content": response.content}]
        except anthropic.APIStatusError as e:
            raise AIError(f"Claude API error ({e.status_code}): {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise AIError("Could not reach the Claude API") from e
        if response.stop_reason == "refusal":
            raise AIError("Claude declined this request")
        return "\n".join(b.text for b in response.content if b.type == "text")

    def analyze_trends(self, brand: str, web_notes: str, hashtag_data: list[dict]) -> TrendReport:
        return self._parse(
            TrendReport,
            f"Brand profile:\n{brand}\n\nWeb research notes:\n{web_notes or '-'}\n\n"
            f"Top posts for tracked hashtags (Instagram API):\n"
            f"{json.dumps(hashtag_data, ensure_ascii=False)[:100_000]}",
            system=(
                "You turn trend research into an action plan for an Instagram brand. Only include trends "
                "that are current and fit the brand; each post idea must be producible with photos."
            ),
            effort="high",
        )
