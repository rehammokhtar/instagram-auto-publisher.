from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.ai import AIError, QualityReview, ReplySuggestion
from app.ai_openai import OpenAIContentAI
from app.main import create_app
from tests.test_app import FakeAI, env, make_image  # noqa: F401  (env is a fixture)
from tests.test_web import login_client


class FakeResponses:
    def __init__(self, result=None, status="completed", text="trend notes"):
        self.calls, self.result, self.status, self.text = [], result, status, text

    def parse(self, **kw):
        self.calls.append(("parse", kw))
        return SimpleNamespace(status=self.status, output_parsed=self.result)

    def create(self, **kw):
        self.calls.append(("create", kw))
        return SimpleNamespace(output_text=self.text)


def make_ai(result=None, **kw):
    responses = FakeResponses(result, **kw)
    return OpenAIContentAI(client=SimpleNamespace(responses=responses), model="gpt-5-mini"), responses


def test_parse_maps_prompt_images_effort_and_skills(tmp_path):
    review = QualityReview(hook=8, value=8, shareability=8, clarity=8, cta=8, fixes=[], verdict="ok")
    ai, responses = make_ai(ReplySuggestion(reply="أهلا", category="question", needs_human=False))
    ai.skills = lambda target: "Always end with a heart" if target == "replies" else ""
    assert ai.suggest_reply("hi", "ctx", "brand").reply == "أهلا"
    _, kw = responses.calls[-1]
    assert kw["text_format"] is ReplySuggestion and kw["reasoning"] == {"effort": "low"}
    assert "Always end with a heart" in kw["instructions"] and "kids' nursery" in kw["instructions"]
    assert kw["input"][0]["content"][0]["type"] == "input_text"

    img = tmp_path / "p.jpg"
    img.write_bytes(make_image())
    ai.analyze_image(img, "brand")  # result type isn't checked by the fake
    parts = responses.calls[-1][1]["input"][0]["content"]
    assert parts[0]["type"] == "input_image" and parts[0]["image_url"].startswith("data:image/jpeg;base64,")
    assert parts[1]["type"] == "input_text"


def test_errors_become_clear_messages():
    ai, _ = make_ai(None)
    with pytest.raises(AIError):
        ai.suggest_reply("hi", "", "brand")
    ai, _ = make_ai(object(), status="incomplete")
    with pytest.raises(AIError):
        ai.suggest_reply("hi", "", "brand")


def test_non_reasoning_model_gets_no_reasoning_and_web_research_uses_search():
    ai, responses = make_ai(QualityReview(hook=1, value=1, shareability=1, clarity=1, cta=1, fixes=[],
                                          verdict="x"))
    ai.model = "gpt-4.1-mini"
    from app.ai import PostDraft
    ai.review_post(PostDraft.model_construct(caption="c", hashtags=[], reel_scenes=[]), "image", "b")
    assert "reasoning" not in responses.calls[-1][1]
    assert ai.research_trends_web("brand", ["kids"]) == "trend notes"
    assert responses.calls[-1][1]["tools"] == [{"type": "web_search"}]


def test_brand_page_switches_the_writer(env):
    svc, _ = env
    claude = svc.ais["claude"]
    chatgpt = FakeAI()
    svc.ais["openai"] = chatgpt
    chatgpt.skills = svc.skills_for
    client = login_client(svc)
    page = client.get("/settings").text
    assert "ChatGPT (OpenAI)" in page and "مين يكتب" in page
    assert svc.ai is claude

    client.post("/settings/ai", data={"provider": "openai"})
    assert svc.ai_provider == "openai" and svc.ai is chatgpt
    svc.add_media("a.png", make_image())
    svc.create_post("x", "image")
    assert chatgpt.generations == 1 and claude.generations == 0  # ChatGPT wrote it

    del svc.ais["openai"]  # key removed later: falls back to Claude instead of breaking
    assert svc.ai is claude
    r = client.post("/settings/ai", data={"provider": "openai"}, follow_redirects=False)
    assert "err=" in r.headers["location"]


def test_env_default_provider(env):
    svc, _ = env
    svc.ais["openai"] = FakeAI()
    svc.settings.ai_provider = "openai"
    assert svc.ai_provider == "openai"
    svc.db.set_setting("ai_provider", "claude")  # the Brand page choice wins
    assert svc.ai_provider == "claude"
