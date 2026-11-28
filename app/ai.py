"""Everything that talks to Claude.

Each function returns a validated Pydantic object (structured outputs), so the rest
of the app never parses free text.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Callable, Literal, TypeVar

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
    children_faces_visible: bool = Field(
        description="True if any child's face is visible and recognisable (not from behind, blurred or cropped)"
    )


class NewVisual(BaseModel):
    kind: Literal["image", "video"]
    prompt: str = Field(description="Detailed English prompt for the image/video model: subject, action, setting, "
                                    "style, lighting, camera. No text or letters in the visual.")
    purpose: str = Field(description="Why the library had nothing that fits (one short sentence)")


class ReelScene(BaseModel):
    media_id: int = Field(description="id of a library image/video, or -1, -2... for new_visuals[0], [1]...")
    start: float = Field(description="Videos: second in the clip where this scene starts (use its best moments). "
                                     "Images: 0")
    text: str = Field(description="Short on-screen text for this scene (max ~8 words, no emojis)")
    voiceover: str = Field(description="Spoken line for this scene (natural, conversational, ~2.5 words per "
                                       "second of the scene). Empty string when voiceover is off.")
    seconds: float = Field(description="Scene duration: 1.5-5 s for images, 1.5-8 s for video clips")


class VideoMoment(BaseModel):
    start: float
    end: float
    what: str


class VideoAnalysis(ImageAnalysis):
    best_moments: list[VideoMoment] = Field(description="1-4 strongest moments, with start/end seconds")


class PostDraft(BaseModel):
    hook_options: list[str] = Field(description="10 different scroll-stopping hooks (first line), varied styles")
    chosen_hook: str = Field(description="The strongest of the 10 hooks; the caption must start with it")
    caption: str = Field(description="Full Instagram caption: starts with chosen_hook, delivers real value, ends with a CTA")
    hashtags: list[str] = Field(description="8-15 relevant hashtags without the # sign")
    media_ids: list[int] = Field(description="Media to use, in order: library ids, or -1, -2... for new_visuals[0], "
                                             "[1]... (image: 1, carousel: 2-10)")
    music_id: int = Field(description="id of the best-fitting music track from the music library, 0 for none")
    music_reason: str = Field(description="One short sentence: why this music fits (or why no music)")
    music_prompt: str = Field(description="Only when no library track fits and creating music is allowed: an "
                                          "English prompt for a 30 s instrumental (mood, genre, instruments, "
                                          "tempo in BPM, energy curve). Otherwise empty.")
    new_visuals: list[NewVisual] = Field(description="Visuals to create because the library has nothing that "
                                                     "fits; empty when the library is enough")
    reel_scenes: list[ReelScene] = Field(description="Only for reels: 3-8 scenes in order; empty otherwise")
    reasoning: str = Field(description="One sentence on why these images and this angle were chosen")


class QualityReview(BaseModel):
    hook: int = Field(description="1-10: would a busy parent stop scrolling in the first 2 seconds?")
    value: int = Field(description="1-10: does it teach, solve or make the viewer feel something real?")
    shareability: int = Field(description="1-10: would they save it or send it to another parent?")
    clarity: int = Field(description="1-10: one clear idea, easy to read, images match the text")
    cta: int = Field(description="1-10: clear, natural next step that fits the goal")
    fixes: list[str] = Field(description="Concrete changes that would raise the weakest scores")
    verdict: str = Field(description="One sentence summary")

    @property
    def average(self) -> float:
        return round((self.hook + self.value + self.shareability + self.clarity + self.cta) / 5, 1)


class ViralBreakdown(BaseModel):
    username: str
    permalink: str
    times_median: float = Field(description="Engagement of this post divided by the account's median")
    hook: str = Field(description="The hook/opening it used")
    structure: str = Field(description="How the content was structured")
    emotion: str = Field(description="The main emotion or trigger it used")
    why_it_worked: str
    how_we_adapt: str = Field(description="How our brand can use the same formula, without copying")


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
    viral_breakdowns: list[ViralBreakdown] = Field(description="One per post flagged as an outlier, best first")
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


class ReplySuggestion(BaseModel):
    reply: str = Field(description="Ready-to-send reply in the brand's language and tone; empty for spam")
    category: Literal["question", "praise", "complaint", "enrollment", "spam", "other"]
    needs_human: bool = Field(description="True for complaints, health/safety issues, refunds, prices or facts "
                                          "not in the brand profile, or anything sensitive")
    note: str = Field(default="", description="One short line for the owner, e.g. which fact is missing")


class AdaptedCaption(BaseModel):
    text: str = Field(description="The caption rewritten for the target platform, ready to post")
    hashtags: list[str] = Field(description="Hashtags for that platform, without the # sign")


class ChatReply(BaseModel):
    answer: str = Field(description="The reply to the owner, in Egyptian Arabic, plain text with short lines")
    post_ideas: list[PostIdea] = Field(default_factory=list,
                                       description="Only when the owner asks for posts, ideas or a plan")


# ---------------------------------------------------------------- client


class ContentAI:
    def __init__(self, client: anthropic.Anthropic | None = None, model: str = MODEL):
        self._client = client
        self.model = model
        # Returns the owner's skills text for a task kind ("posts", "replies", "agent", "research").
        self.skills: Callable[[str], str] | None = None

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            self._client = anthropic.Anthropic()
        return self._client

    def system_blocks(self, system: str, skill_target: str | None) -> list[dict]:
        """System prompt, plus the owner's skills for this kind of task (cached: they rarely change)."""
        blocks = [{"type": "text", "text": system}]
        extra = self.skills(skill_target) if (self.skills and skill_target) else ""
        if extra:
            blocks.append({"type": "text", "cache_control": {"type": "ephemeral"}, "text": (
                "# Skills to follow\nThe owner added these playbooks. Apply them whenever they fit this task. "
                "If a skill conflicts with the brand profile, child privacy, honesty about AI media or the "
                "output format required here, those win.\n\n" + extra)})
        return blocks

    def _parse(self, schema: type[T], content: list | str, system: str, effort: str = "medium",
               skill_target: str | None = None) -> T:
        try:
            response = self.client.beta.messages.parse(
                model=self.model,
                max_tokens=16000,
                system=self.system_blocks(system, skill_target),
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
                "who cannot see the image can pick it for the right post. Flag recognisable children's "
                "faces carefully: they need parental consent before publishing."
            ),
            effort="low",
        )

    def analyze_video(self, frames: list[tuple[float, Path]], duration: float, brand: str) -> VideoAnalysis:
        """frames: (second, jpeg path) samples across the clip."""
        content: list = []
        for sec, path in frames:
            content.append({"type": "text", "text": f"Frame at {sec:.1f}s:"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": base64.standard_b64encode(path.read_bytes()).decode()}})
        content.append({"type": "text", "text": f"Brand profile:\n{brand}\n\nThis video is {duration:.1f}s long. "
                                                "Describe it for the content library and mark its best moments."})
        return self._parse(
            VideoAnalysis, content,
            system=(
                "You catalogue video clips for an Instagram content team. Be concrete about what happens and "
                "when, so an editor who cannot watch it can cut the right moment into a reel. Flag recognisable "
                "children's faces carefully."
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
        performance_notes: str = "",
        viral_formulas: list[dict] | None = None,
        feedback: list[str] | None = None,
        max_new_images: int = 0,
        max_new_videos: int = 0,
        music_library: list[dict] | None = None,
        voiceover: bool = False,
        can_create_music: bool = False,
    ) -> PostDraft:
        def kind(m: dict) -> str:
            return f"video {m.get('duration') or 0:.1f}s" if m.get("kind") == "video" else "image"

        catalog = "\n".join(
            f"- id={m['id']} [{kind(m)}]: {m['description']} (tags: {', '.join(m.get('tags') or [])})"
            for m in library
        )
        trend_txt = ""
        if trends:
            trend_txt = "\n\nCurrent trends and hashtags:\n" + json.dumps(
                {"trends": trends.get("trends"), "hashtags": trends.get("hashtags_to_use")}, ensure_ascii=False
            )
        extra = ""
        if performance_notes:
            extra += f"\n\nWhat performed best/worst on OUR account (learn from it):\n{performance_notes}"
        if viral_formulas:
            extra += "\n\nViral formulas found in competitors' outlier posts (adapt, never copy):\n" + json.dumps(
                [{k: v.get(k) for k in ("hook", "structure", "emotion", "how_we_adapt")} for v in viral_formulas[:5]],
                ensure_ascii=False)
        if feedback:
            extra += "\n\nA reviewer rejected the previous version. Fix these:\n- " + "\n- ".join(feedback)
        if max_new_images or max_new_videos:
            extra += (
                f"\n\nYou may CREATE new visuals (new_visuals) when the library has nothing that fits: up to "
                f"{max_new_images} images and {max_new_videos} videos (videos are expensive: only when motion "
                "really matters). Prefer real library media for anything about OUR place, OUR team and OUR "
                "kids. Created visuals must never pretend to be real photos of our place or of real children "
                "there: for children use a clearly illustrated style (soft 3D, watercolor, flat illustration), "
                "or show hands, toys, food, materials and settings without faces. No text inside visuals."
            )
        else:
            extra += "\n\nnew_visuals must be empty: use only library media."
        if post_type == "reel":
            if voiceover:
                extra += ("\n\nVoiceover is ON: write a voiceover line for every scene, in the brand's language and "
                          "dialect, as if a warm person is talking to the viewer. The first line is the spoken "
                          "hook. Voiceover complements the on-screen text, it doesn't just repeat it.")
            else:
                extra += "\n\nVoiceover is OFF: every voiceover must be an empty string."
            tracks = "\n".join(f"- id={m['id']}: {m['description']}"
                                + (f" ({m['duration']:.0f}s)" if m.get("duration") else "")
                                for m in music_library or [])
            extra += (f"\n\nMusic library (pick the track whose mood fits the idea best; 0 = no music):\n"
                      f"{tracks or '(empty)'}")
            if can_create_music:
                extra += ("\nIf no track truly fits the mood (or the library is empty), set music_id=0 and write "
                          "music_prompt so a new instrumental is created. For voiceover reels keep it light "
                          "and unobtrusive.")
            else:
                extra += "\nmusic_prompt must be empty."
        preferred = ""
        if preferred_media_ids:
            preferred = f"\n\nThe user picked these image ids, use them: {preferred_media_ids}"
        rules = {
            "image": "Choose exactly 1 image (not a video). reel_scenes must be empty.",
            "carousel": "Choose 2-10 images (not videos) in a logical story order. reel_scenes must be empty.",
            "reel": "Write 3-8 reel_scenes; each uses one library image or video and short on-screen text. "
            "Prefer real video clips over photos when they fit: motion keeps people watching. For a video, set "
            "start to one of its best moments so the scene fits inside the clip. media_ids = the media used, "
            "in order. Total length 10-30 seconds.",
        }[post_type]
        prompt = (
            f"Brand profile:\n{brand}\n\nPost type: {post_type}\nBrief: {brief}\n\n"
            f"Media library (only use these ids, and only media whose content truly fits the scene):\n{catalog}"
            f"{trend_txt}{extra}{preferred}\n\nRules: {rules}"
        )
        draft = self._parse(
            PostDraft,
            prompt,
            system=(
                "You are a senior Instagram content strategist known for viral, high-value content. "
                "Write in the brand's language and tone. Value first: every post must teach something, solve "
                "a real problem or create a genuine emotion, so people save and share it. Hooks: specific, "
                "curiosity or tension in under 10 words, no clickbait the post doesn't deliver. For reels, the "
                "first scene is the hook, then a fast pace, and the last scene is the payoff + CTA. "
                "Match each image to the text it appears with: never pair an image with a message its "
                "content doesn't support."
            ),
            effort="high",
            skill_target="posts",
        )
        draft = self._validate_media(draft, post_type, library, max_new_images, max_new_videos)
        if draft.music_id not in {m["id"] for m in music_library or []} or post_type != "reel":
            draft.music_id = 0
        if draft.music_id or not can_create_music or post_type != "reel":
            draft.music_prompt = ""
        if not voiceover:
            for scene in draft.reel_scenes:
                scene.voiceover = ""
        return draft

    def review_post(self, draft: PostDraft, post_type: str, brand: str) -> QualityReview:
        content = {"type": post_type, "caption": draft.caption, "hashtags": draft.hashtags,
                   "reel_scenes": [s.text for s in draft.reel_scenes]}
        return self._parse(
            QualityReview,
            f"Brand profile:\n{brand}\n\nPost to review:\n{json.dumps(content, ensure_ascii=False)}",
            system=(
                "You are a tough Instagram editor. Score as the target audience would react while scrolling "
                "quickly and tired. Be strict: 9-10 is rare and means genuinely viral-worthy. Generic advice, "
                "weak hooks or no clear value must score low. If the owner's skills are included, also judge "
                "the post against them."
            ),
            skill_target="posts",
        )

    @staticmethod
    def _validate_media(draft: PostDraft, post_type: str, library: list[dict],
                        max_new_images: int = 0, max_new_videos: int = 0) -> PostDraft:
        """Drop ids Claude invented, keep videos out of photo posts, keep clip cuts inside the clip.

        New visuals get placeholder ids -1, -2...; services replaces them once they are created.
        """
        # Enforce the creation budget, keeping the first allowed of each kind.
        kept, budget = [], {"image": max_new_images, "video": max_new_videos if post_type == "reel" else 0}
        remap = {}
        for i, v in enumerate(draft.new_visuals):
            if budget[v.kind] > 0:
                budget[v.kind] -= 1
                kept.append(v)
                remap[-(i + 1)] = -len(kept)
        draft.new_visuals = kept
        draft.media_ids = [remap.get(i, i) for i in draft.media_ids if i > 0 or i in remap]
        for s in draft.reel_scenes:
            if s.media_id < 0:
                s.media_id = remap.get(s.media_id, 0)  # 0 = refers to a visual over budget: drop it
        draft.reel_scenes = [s for s in draft.reel_scenes if s.media_id != 0]

        by_id = {m["id"]: m for m in library}
        for n, v in enumerate(draft.new_visuals, start=1):
            by_id[-n] = {"id": -n, "kind": v.kind, "duration": 8.0}
        images = {i for i, m in by_id.items() if m.get("kind", "image") == "image"}
        draft.media_ids = [i for i in draft.media_ids if i in (by_id if post_type == "reel" else images)]
        draft.reel_scenes = [s for s in draft.reel_scenes if s.media_id in by_id]
        for scene in draft.reel_scenes:
            media = by_id[scene.media_id]
            if media.get("kind") == "video":
                duration = float(media.get("duration") or 0)
                scene.seconds = min(max(scene.seconds, 1.5), 8.0, max(duration, 1.5))
                scene.start = min(max(scene.start, 0.0), max(duration - scene.seconds, 0.0))
            else:
                scene.seconds = min(max(scene.seconds, 1.5), 5.0)
                scene.start = 0.0
        draft.hashtags = [h.lstrip("#").replace(" ", "") for h in draft.hashtags if h.strip()]
        if post_type == "reel":
            if not draft.reel_scenes:
                raise AIError("Claude did not return usable reel scenes; add more media or retry")
            draft.media_ids = list(dict.fromkeys(s.media_id for s in draft.reel_scenes))
        else:
            draft.reel_scenes = []
            if not draft.media_ids:
                raise AIError("Claude did not pick any valid image")
            draft.media_ids = draft.media_ids[:1] if post_type == "image" else draft.media_ids[:10]
        return draft

    # ------------------------------------------------------------ research

    def analyze_competitors(self, snapshots: list[dict], brand: str) -> CompetitorReport:
        return self._parse(
            CompetitorReport,
            f"Brand profile:\n{brand}\n\nCompetitor data from the Instagram API "
            f"(recent posts with likes/comments; posts with is_outlier=true performed at least 2x their account's "
            f"median):\n{json.dumps(snapshots, ensure_ascii=False)[:150_000]}",
            system=(
                "You are an Instagram competitive analyst. Base every claim on the numbers given "
                "(engagement per format, topics of top posts, posting cadence). Break down every outlier post "
                "into a reusable formula. Ideas must fit the brand."
            ),
            effort="high",
            skill_target="research",
        )

    # ------------------------------------------------------------ inbox & agent

    def suggest_reply(self, message: str, context: str, brand: str, kind: str = "comment") -> ReplySuggestion:
        return self._parse(
            ReplySuggestion,
            f"Brand profile:\n{brand}\n\nContext:\n{context or '-'}\n\n"
            f"New {kind} to answer:\n{message}",
            system=(
                "You answer Instagram comments and DMs for a kids' nursery, as the nursery. Be warm, short "
                "(1-3 sentences) and natural, in the brand's language and dialect. Only state facts that are in "
                "the brand profile or context; never invent prices, dates, availability or policies. When a fact "
                "is missing, invite them to DM or call using the brand's contact, and set needs_human. Never "
                "share or ask for children's personal details in public comments."
            ),
            effort="low",
            skill_target="replies",
        )

    def agent_chat(self, question: str, history: list[dict], context: str, brand: str) -> ChatReply:
        transcript = "\n".join(f"{'Owner' if m['role'] == 'user' else 'Agent'}: {m['content']}" for m in history[-12:])
        return self._parse(
            ChatReply,
            f"Brand profile:\n{brand}\n\nCurrent account data:\n{context}\n\n"
            f"Conversation so far:\n{transcript or '-'}\n\nOwner: {question}",
            system=(
                "You are the social media agent of a kids' nursery in Egypt, talking with its owner, who is "
                "not technical and reads on a phone. Answer in Egyptian Arabic, short and practical. Ground "
                "every claim about performance in the account data given; say so when data is missing instead "
                "of guessing. When asked for posts, ideas or a plan, also return them as post_ideas, each with "
                "a ready-to-use brief. Respect child privacy: no recognisable children without parental consent."
            ),
            effort="medium",
            skill_target="agent",
        )

    PLATFORM_STYLE = {
        "linkedin": "LinkedIn: written for parents who are professionals and for the local community. Open with "
                    "a strong first line (it is cut after about 200 characters), short paragraphs, one practical "
                    "insight or story, a soft call to action. Professional but warm; few or no emojis; 3-5 hashtags. "
                    "Same language and dialect as the brand unless the brand profile says otherwise.",
        "tiktok": "TikTok: very short and punchy (1-2 lines before the hashtags), speaks to the video, curiosity "
                  "or a question that makes people watch to the end and comment. 3-6 hashtags, mixing broad and "
                  "niche. Same language and dialect as the brand.",
    }

    def adapt_caption(self, caption: str, hashtags: list[str], platform: str, brand: str) -> AdaptedCaption:
        return self._parse(
            AdaptedCaption,
            f"Brand profile:\n{brand}\n\nInstagram caption:\n{caption}\n\nInstagram hashtags: "
            f"{' '.join(hashtags)}\n\nRewrite it for {platform}.",
            system=("You adapt Instagram posts for other platforms without changing the facts or the offer. "
                    + self.PLATFORM_STYLE.get(platform, "") +
                    " Never add facts, prices or claims that are not in the original."),
            effort="low",
            skill_target="posts",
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
            skill_target="research",
        )
