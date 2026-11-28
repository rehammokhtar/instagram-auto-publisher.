"""Gemini (Google) as the writing AI: same functions and answer formats as ContentAI.

Uses the same GEMINI_API_KEY as image, video and voice creation. The model is GEMINI_TEXT_MODEL (default
gemini-flash-latest, Google's alias for its current Flash model). Pick it on the Brand page or with
AI_PROVIDER=gemini. Like ai_openai.py, only the API calls differ: prompts, schemas and skills are shared.
"""

from __future__ import annotations

import json
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from .ai import AIError, ContentAI

T = TypeVar("T", bound=BaseModel)
BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-flash-latest"
KEEP = {"type", "properties", "required", "items", "enum", "description", "anyOf", "format", "nullable",
        "minimum", "maximum", "minItems", "maxItems"}


def plain_schema(model: type[BaseModel]) -> dict:
    """Pydantic JSON schema with $refs inlined and unsupported keywords dropped (Gemini accepts a subset)."""
    root = model.model_json_schema()
    defs = root.get("$defs", {})

    def walk(node):
        if isinstance(node, list):
            return [walk(n) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return walk(defs[node["$ref"].rsplit("/", 1)[-1]])
        out = {}
        for k, v in node.items():
            if k == "properties":
                out[k] = {name: walk(sub) for name, sub in v.items()}
            elif k in KEEP:
                out[k] = walk(v)
        if "enum" in out and "type" not in out:
            out["type"] = "string"
        return out

    return walk({k: v for k, v in root.items() if k != "$defs"})


def openapi_schema(node):
    """Older responseSchema format: uppercase type names, no anyOf (fallback only)."""
    if isinstance(node, list):
        return [openapi_schema(n) for n in node]
    if not isinstance(node, dict):
        return node
    if "anyOf" in node:  # Optional[X]: keep X, mark nullable
        options = [o for o in node["anyOf"] if o.get("type") != "null"]
        node = {**{k: v for k, v in node.items() if k != "anyOf"}, **(options[0] if options else {}), "nullable": True}
    out = {k: openapi_schema(v) for k, v in node.items()}
    if isinstance(out.get("type"), str):
        out["type"] = out["type"].upper()
    if "properties" in out:
        out["properties"] = {k: openapi_schema(v) for k, v in node["properties"].items()}
    return out


class GeminiContentAI(ContentAI):
    provider = "gemini"

    def __init__(self, api_key: str, model: str = DEFAULT_MODEL, http: httpx.Client | None = None):
        super().__init__(client=object(), model=model or DEFAULT_MODEL)
        self.api_key = api_key
        self.http = http or httpx.Client(timeout=180)

    @staticmethod
    def to_parts(content: list | str) -> list[dict]:
        if isinstance(content, str):
            return [{"text": content}]
        parts = []
        for block in content:
            if block.get("type") == "image":
                src = block["source"]
                parts.append({"inline_data": {"mime_type": src["media_type"], "data": src["data"]}})
            elif block.get("type") == "text":
                parts.append({"text": block["text"]})
        return parts

    def _generate(self, body: dict) -> dict:
        try:
            resp = self.http.post(f"{BASE}/models/{self.model}:generateContent", json=body,
                                  headers={"x-goog-api-key": self.api_key})
        except httpx.HTTPError as e:
            raise AIError("Could not reach the Gemini API") from e
        if resp.status_code in (401, 403):
            raise AIError("مفتاح Gemini غلط أو مش مسموح له (GEMINI_API_KEY)")
        if resp.status_code == 429:
            raise AIError("Gemini: وصلنا للحد أو الرصيد خلص. جربي بعد شوية.")
        if resp.status_code >= 400:
            try:
                msg = resp.json().get("error", {}).get("message", "")
            except ValueError:
                msg = resp.text[:200]
            raise AIError(f"Gemini API error ({resp.status_code}): {msg}")
        return resp.json()

    @staticmethod
    def _text(data: dict) -> str:
        block = (data.get("promptFeedback") or {}).get("blockReason")
        if block:
            raise AIError(f"Gemini declined this request ({block})")
        cands = data.get("candidates") or []
        if not cands:
            raise AIError("Gemini returned no answer")
        reason = cands[0].get("finishReason")
        if reason == "MAX_TOKENS":
            raise AIError("Gemini's answer was incomplete; try again")
        if reason in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "RECITATION"):
            raise AIError(f"Gemini declined this request ({reason})")
        return "".join(p.get("text", "") for p in (cands[0].get("content") or {}).get("parts", [])
                       if not p.get("thought"))

    def _parse(self, schema: type[T], content: list | str, system: str, effort: str = "medium",
               skill_target: str | None = None) -> T:
        instructions = "\n\n".join(b["text"] for b in self.system_blocks(system, skill_target))
        body = {"system_instruction": {"parts": [{"text": instructions}]},
                "contents": [{"role": "user", "parts": self.to_parts(content)}],
                "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 16000,
                                     "responseJsonSchema": plain_schema(schema)}}
        try:
            data = self._generate(body)
        except AIError as e:
            if "(400)" not in str(e):
                raise
            # Older API versions only know responseSchema (OpenAPI style): try once with that
            cfg = body["generationConfig"]
            cfg["responseSchema"] = openapi_schema(cfg.pop("responseJsonSchema"))
            data = self._generate(body)
        text = self._text(data)
        try:
            return schema.model_validate(json.loads(text))
        except (json.JSONDecodeError, ValidationError) as e:
            raise AIError("Gemini's answer didn't match the expected format; try again") from e

    def research_trends_web(self, brand: str, seed_hashtags: list[str]) -> str:
        prompt = (f"Brand profile:\n{brand}\n\nSeed hashtags: {', '.join(seed_hashtags) or '-'}\n\n"
                  "Search the web for what is trending on Instagram right now in this niche and region: "
                  "Reels formats, audio/sound trends, topics, memes, seasonal moments in the next 2 weeks, "
                  "and rising hashtags. Return concise notes with dates.")
        data = self._generate({"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                               "tools": [{"google_search": {}}],
                               "generationConfig": {"maxOutputTokens": 16000}})
        return self._text(data)
