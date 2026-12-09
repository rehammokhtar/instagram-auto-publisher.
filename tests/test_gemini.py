import json

import httpx
import pytest

from app.ai import AIError, CompetitorReport, PostDraft, QualityReview, ReplySuggestion, TrendReport
from app.ai_gemini import GeminiContentAI, openapi_schema, plain_schema
from tests.test_app import FakeAI, env, make_image  # noqa: F401  (env is a fixture)
from tests.test_web import login_client


def answer(obj=None, text=None, finish="STOP", **extra):
    body = text if text is not None else json.dumps(obj, ensure_ascii=False)
    return {"candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True}, {"text": body}]},
                            "finishReason": finish}], **extra}


class GeminiMock:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, req):
        self.calls.append((str(req.url), dict(req.headers), json.loads(req.content)))
        status, body = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return httpx.Response(status, json=body)


def make(*responses):
    mock = GeminiMock(*responses)
    return GeminiContentAI("KEY", http=httpx.Client(transport=httpx.MockTransport(mock))), mock


def walk_keys(node):
    """Schema keywords used anywhere (property names themselves are skipped)."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "properties":
                for sub in v.values():
                    yield from walk_keys(sub)
                continue
            yield k
            yield from walk_keys(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk_keys(v)


@pytest.mark.parametrize("model", [PostDraft, QualityReview, ReplySuggestion, CompetitorReport, TrendReport])
def test_schemas_are_inlined_without_refs_or_titles(model):
    schema = plain_schema(model)
    keys = set(walk_keys(schema))
    assert "$ref" not in keys and "$defs" not in keys and "title" not in keys and "default" not in keys
    assert schema["type"] == "object" and schema["properties"]
    old = openapi_schema(schema)
    assert old["type"] == "OBJECT" and "anyOf" not in set(walk_keys(old))


def test_parse_sends_skills_images_and_reads_json(tmp_path):
    ai, mock = make((200, answer({"reply": "أهلا بيكي", "category": "question", "needs_human": False})))
    ai.skills = lambda target: "End with a heart" if target == "replies" else ""
    r = ai.suggest_reply("hi", "ctx", "brand")
    assert r.reply == "أهلا بيكي" and r.note == ""  # thought parts ignored, defaults filled
    url, headers, body = mock.calls[-1]
    assert url.endswith("/models/gemini-flash-latest:generateContent") and headers["x-goog-api-key"] == "KEY"
    assert "End with a heart" in body["system_instruction"]["parts"][0]["text"]
    cfg = body["generationConfig"]
    assert cfg["responseMimeType"] == "application/json" and "responseJsonSchema" in cfg

    img = tmp_path / "p.jpg"
    img.write_bytes(make_image())
    ai, mock = make((200, answer({"description": "d", "tags": [], "best_use": "b",
                                  "children_faces_visible": True})))
    assert ai.analyze_image(img, "brand").children_faces_visible is True  # privacy flag still comes through
    parts = mock.calls[-1][2]["contents"][0]["parts"]
    assert parts[0]["inline_data"]["mime_type"] == "image/jpeg"


def test_falls_back_to_old_schema_field_on_400():
    ok = answer({"reply": "x", "category": "other", "needs_human": False})
    ai, mock = make((400, {"error": {"message": "Unknown name responseJsonSchema"}}), (200, ok))
    assert ai.suggest_reply("hi", "", "b").reply == "x"
    first, second = mock.calls[0][2]["generationConfig"], mock.calls[1][2]["generationConfig"]
    assert "responseJsonSchema" in first and "responseSchema" in second and "responseJsonSchema" not in second


@pytest.mark.parametrize("status,body,match", [
    (200, {"promptFeedback": {"blockReason": "SAFETY"}}, "declined"),
    (200, answer({"x": 1}, finish="MAX_TOKENS"), "incomplete"),
    (200, answer(text="not json"), "format"),
    (403, {"error": {"message": "bad key"}}, "GEMINI_API_KEY"),
    (429, {"error": {"message": "quota"}}, "Gemini: وصلنا"),
])
def test_errors_become_clear_messages(status, body, match):
    ai, _ = make((status, body))
    with pytest.raises(AIError, match=match):
        ai.suggest_reply("hi", "", "b")


def test_trend_research_uses_google_search():
    ai, mock = make((200, answer(text="trend notes")))
    assert ai.research_trends_web("brand", ["kids"]) == "trend notes"
    assert mock.calls[-1][2]["tools"] == [{"google_search": {}}]


def test_brand_page_offers_gemini(env):
    svc, _ = env
    gem = FakeAI()
    gem.skills = svc.skills_for
    client = login_client(svc)
    page = client.get("/settings").text
    assert "Gemini (Google)" in page and "GEMINI_API_KEY" in page  # disabled until the key exists
    svc.ais["gemini"] = gem
    client.post("/settings/ai", data={"provider": "gemini"})
    assert svc.ai is gem
