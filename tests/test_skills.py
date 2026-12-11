import io
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from app import skills
from app.ai import ContentAI, QualityReview
from tests.test_app import env  # noqa: F401  (env is a fixture)
from tests.test_web import login_client

SKILL_MD = """---
name: caption-style
description: "How we write captions"
---
# Caption style
- Start with a question a mum would ask.
- Max 3 emojis.
"""


def make_zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


def test_parse_markdown_front_matter_and_heading_fallback():
    s = skills.parse_markdown(SKILL_MD)
    assert (s.name, s.description) == ("caption-style", "How we write captions")
    assert s.content.startswith("# Caption style") and "---" not in s.content
    assert skills.parse_markdown("# Reply rules\nBe kind").name == "Reply rules"
    with pytest.raises(skills.SkillError):
        skills.parse_markdown("   ")
    with pytest.raises(skills.SkillError):
        skills.parse_markdown("x" * (skills.MAX_SKILL_CHARS + 1))


def test_parse_zip_adds_reference_files_and_ignores_scripts():
    data = make_zip({"ig-viral/SKILL.md": SKILL_MD, "ig-viral/references/hooks.md": "Hook formulas here",
                     "ig-viral/swipe.py": "print('never runs')", "__MACOSX/ig-viral/._SKILL.md": "junk"})
    s = skills.parse_zip(data)
    assert s.name == "caption-style"
    assert "## Reference: references/hooks.md" in s.content and "Hook formulas here" in s.content
    assert "never runs" not in s.content
    with pytest.raises(skills.SkillError):
        skills.parse_zip(make_zip({"readme.txt": "no skill"}))
    with pytest.raises(skills.SkillError):
        skills.parse_zip(b"not a zip")


def test_fetch_converts_github_links_and_rejects_html_pages():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if "page" in str(request.url):
            return httpx.Response(200, text="<html><body>GitHub</body></html>")
        return httpx.Response(200, text=SKILL_MD)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    s = skills.fetch("https://github.com/someone/skills/blob/main/caption/SKILL.md", http=http)
    assert seen[0] == "https://raw.githubusercontent.com/someone/skills/main/caption/SKILL.md"
    assert s.name == "caption-style"
    with pytest.raises(skills.SkillError):
        skills.fetch("https://example.com/page", http=http)
    with pytest.raises(skills.SkillError):
        skills.fetch("http://insecure.example/SKILL.md", http=http)


def test_combine_respects_total_limit():
    big = {"name": "big", "content": "x" * (skills.MAX_TARGET_CHARS - 100)}
    small = {"name": "small", "content": "y" * 500}
    text = skills.combine([big, small])
    assert "## Skill: big" in text and "## Skill: small" not in text


def test_enabled_skills_reach_the_right_ai_calls(env):
    svc, _ = env
    svc.add_skill(skills.parse_markdown(SKILL_MD), ["posts", "agent"])
    off = svc.add_skill(skills.parse_markdown("# Old rules\nignore me"), ["posts"])
    svc.db.update("skills", off, enabled=0)
    assert "Max 3 emojis" in svc.skills_for("posts") and "ignore me" not in svc.skills_for("posts")
    assert svc.skills_for("replies") == ""

    # the real ContentAI puts skills in a cached system block, only for matching tasks
    captured = []

    class FakeMessages:
        def parse(self, **kw):
            captured.append(kw)
            return type("R", (), {"stop_reason": "end_turn", "parsed_output": QualityReview(
                hook=8, value=8, shareability=8, clarity=8, cta=8, fixes=[], verdict="ok")})()

    ai = ContentAI(client=type("C", (), {"beta": type("B", (), {"messages": FakeMessages()})()})())
    ai.skills = svc.skills_for
    from app.ai import PostDraft
    draft = PostDraft.model_construct(caption="c", hashtags=[], reel_scenes=[])
    ai.review_post(draft, "image", "brand")
    system = captured[-1]["system"]
    assert len(system) == 2 and "Max 3 emojis" in system[1]["text"]
    assert system[1]["cache_control"] == {"type": "ephemeral"}
    ai.skills = lambda target: ""  # no skills -> just the base prompt
    ai.review_post(draft, "image", "brand")
    assert len(captured[-1]["system"]) == 1


def test_skills_page_add_edit_toggle_delete(env):
    svc, _ = env
    client = login_client(svc)
    assert "لسه مفيش مهارات" in client.get("/skills").text
    assert "المهارات" in client.get("/more").text

    r = client.post("/skills", data={"text": SKILL_MD, "targets": ["posts", "replies"]}, follow_redirects=False)
    assert "msg=" in r.headers["location"]
    client.post("/skills", files={"file": ("pack.zip", make_zip({"SKILL.md": "# Reel rules\nhook in 1s"}),
                                           "application/zip")}, data={"targets": "agent"})
    rows = svc.db.query("SELECT * FROM skills ORDER BY id")
    assert [(r["name"], r["targets"]) for r in rows] == [("caption-style", ["posts", "replies"]),
                                                        ("Reel rules", ["agent"])]
    r = client.post("/skills", data={"targets": "posts"}, follow_redirects=False)
    assert "err=" in r.headers["location"]

    sid = rows[0]["id"]
    client.post(f"/skills/{sid}/edit", data={"name": "captions", "content": "New rules", "targets": "research"})
    s = svc.db.get("skills", sid)
    assert (s["name"], s["content"], s["targets"]) == ("captions", "New rules", ["research"])
    client.post(f"/skills/{sid}/toggle")
    assert svc.db.get("skills", sid)["enabled"] == 0 and svc.skills_for("research") == ""
    page = client.get("/skills").text
    assert "captions" in page and "شغليها" in page
    client.post(f"/skills/{sid}/delete")
    assert svc.db.get("skills", sid) is None


def test_builtin_carousel_skill_is_added_once_and_stays_deleted(env):
    svc, _ = env
    assert svc.install_builtin_skills() == [skills.builtin("instagram-carousel").name]
    rows = svc.db.query("SELECT * FROM skills")
    assert len(rows) == 1 and rows[0]["targets"] == ["posts"] and rows[0]["source"] == "built-in:instagram-carousel"
    text = svc.skills_for("posts")
    assert "Instagram carousel playbook" in text and "Honesty check" in text
    assert "WoopSocial" not in text and len(text) < skills.MAX_TARGET_CHARS
    assert svc.skills_for("replies") == ""
    assert svc.install_builtin_skills() == []  # never twice
    svc.db.delete("skills", rows[0]["id"])
    assert svc.install_builtin_skills() == [] and svc.db.query("SELECT * FROM skills") == []  # owner's delete wins
