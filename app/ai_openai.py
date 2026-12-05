"""ChatGPT (OpenAI API) as the writing AI: same functions and answer formats as ContentAI.

Pick it on the Brand page (or AI_PROVIDER=openai) after setting OPENAI_API_KEY. The model is OPENAI_MODEL
(default gpt-5-mini). Only the two places that talk to the API differ; prompts, schemas, validation and
skills are shared with the Claude version, so both behave the same way in the app.
"""

from __future__ import annotations

from typing import TypeVar

from pydantic import BaseModel

from .ai import AIError, ContentAI

T = TypeVar("T", bound=BaseModel)
DEFAULT_MODEL = "gpt-5-mini"
# Claude effort level -> OpenAI reasoning effort (reasoning models only)
EFFORT = {"low": "low", "medium": "medium", "high": "high"}


class OpenAIContentAI(ContentAI):
    provider = "openai"

    def __init__(self, client=None, model: str = DEFAULT_MODEL):
        super().__init__(client=client, model=model or DEFAULT_MODEL)

    @property
    def client(self):
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI()  # reads OPENAI_API_KEY
        return self._client

    @property
    def reasoning_model(self) -> bool:
        return self.model.startswith(("gpt-5", "o"))

    @staticmethod
    def to_input(content: list | str) -> list[dict]:
        """Claude-style content blocks -> one OpenAI Responses 'user' message."""
        if isinstance(content, str):
            parts = [{"type": "input_text", "text": content}]
        else:
            parts = []
            for block in content:
                if block.get("type") == "image":
                    src = block["source"]
                    parts.append({"type": "input_image", "detail": "auto",
                                  "image_url": f"data:{src['media_type']};base64,{src['data']}"})
                elif block.get("type") == "text":
                    parts.append({"type": "input_text", "text": block["text"]})
        return [{"role": "user", "content": parts}]

    def _errors(self, call):
        import openai
        try:
            return call()
        except openai.AuthenticationError as e:
            raise AIError("مفتاح OpenAI غلط أو مش موجود (OPENAI_API_KEY)") from e
        except openai.RateLimitError as e:
            raise AIError("OpenAI: وصلنا للحد أو الرصيد خلص. جربي بعد شوية أو اشحني الحساب.") from e
        except openai.APIStatusError as e:
            raise AIError(f"OpenAI API error ({e.status_code}): {e.message}") from e
        except openai.APIConnectionError as e:
            raise AIError("Could not reach the OpenAI API") from e

    def _parse(self, schema: type[T], content: list | str, system: str, effort: str = "medium",
               skill_target: str | None = None) -> T:
        instructions = "\n\n".join(b["text"] for b in self.system_blocks(system, skill_target))
        kwargs = dict(model=self.model, instructions=instructions, input=self.to_input(content),
                      text_format=schema, max_output_tokens=16000)
        if self.reasoning_model:
            kwargs["reasoning"] = {"effort": EFFORT.get(effort, "medium")}
        response = self._errors(lambda: self.client.responses.parse(**kwargs))
        if getattr(response, "status", None) == "incomplete":
            raise AIError("ChatGPT's answer was incomplete; try again")
        parsed = getattr(response, "output_parsed", None)
        if parsed is None:
            raise AIError("ChatGPT declined this request or returned no answer")
        return parsed

    def research_trends_web(self, brand: str, seed_hashtags: list[str]) -> str:
        prompt = (f"Brand profile:\n{brand}\n\nSeed hashtags: {', '.join(seed_hashtags) or '-'}\n\n"
                  "Search the web for what is trending on Instagram right now in this niche and region: "
                  "Reels formats, audio/sound trends, topics, memes, seasonal moments in the next 2 weeks, "
                  "and rising hashtags. Return concise notes with dates.")
        kwargs = dict(model=self.model, input=prompt, tools=[{"type": "web_search"}], max_output_tokens=16000)
        if self.reasoning_model:
            kwargs["reasoning"] = {"effort": "medium"}
        response = self._errors(lambda: self.client.responses.create(**kwargs))
        return response.output_text or ""
