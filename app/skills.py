"""Skills: playbooks (SKILL.md files) the AI follows when writing posts, replies, research and chat.

A skill is Markdown instructions, optionally with YAML front matter (name, description), the same format
as Claude skills. Only the text is used: scripts or tools bundled inside a skill do not run here.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

import httpx

TARGETS = {
    "posts": "كتابة البوستات والريلز",
    "replies": "الرد على الكومنتات والرسايل",
    "agent": "الـ Agent (الشات)",
    "research": "التريندات والمنافسين",
}
MAX_SKILL_CHARS = 60_000      # one skill
MAX_TARGET_CHARS = 80_000     # everything sent with one AI call (cost control)
MAX_DOWNLOAD = 2_000_000

# Skills that ship with the app: key -> (file in app/builtin_skills, task kinds). Each one is added to the
# library once; if the owner deletes it, it stays deleted.
BUILTIN_DIR = Path(__file__).parent / "builtin_skills"
BUILTIN = {
    "instagram-carousel": ("instagram-carousel.md", ["posts"]),
}


class SkillError(ValueError):
    pass


@dataclass
class ParsedSkill:
    name: str
    description: str
    content: str


def parse_markdown(text: str, fallback_name: str = "skill") -> ParsedSkill:
    text = text.replace("\r\n", "\n").strip()
    if not text:
        raise SkillError("الملف فاضي")
    name, description, body = "", "", text
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if m:
        front, body = m.group(1), m.group(2).strip()
        for line in front.splitlines():
            key, _, value = line.partition(":")
            value = value.strip().strip("'\"")
            if key.strip() == "name":
                name = value
            elif key.strip() == "description":
                description = value
    if not name:
        heading = re.search(r"^#\s+(.+)$", body, re.M)
        name = heading.group(1).strip() if heading else fallback_name
    if len(body) > MAX_SKILL_CHARS:
        raise SkillError(f"الـ skill طويلة أوي ({len(body):,} حرف). الحد {MAX_SKILL_CHARS:,}.")
    return ParsedSkill(name=name[:80], description=description[:500], content=body)


def builtin(key: str) -> ParsedSkill:
    filename, _ = BUILTIN[key]
    return parse_markdown((BUILTIN_DIR / filename).read_text(encoding="utf-8"), fallback_name=key)


def parse_zip(data: bytes) -> ParsedSkill:
    """A skill folder zipped: SKILL.md plus optional reference .md files (appended)."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise SkillError("ملف الـ zip بايظ") from e
    names = [n for n in z.namelist() if not n.endswith("/") and "__MACOSX" not in n]
    main = sorted((n for n in names if n.rsplit("/", 1)[-1].lower() == "skill.md"), key=len)
    if not main:
        raise SkillError("مفيش SKILL.md جوه الـ zip")
    root = main[0].rsplit("/", 1)[0] + "/" if "/" in main[0] else ""
    skill = parse_markdown(_read(z, main[0]), fallback_name=root.strip("/") or "skill")
    extras = []
    for n in sorted(names):
        if n != main[0] and n.startswith(root) and n.lower().endswith(".md"):
            extras.append(f"\n\n## Reference: {n[len(root):]}\n\n{_read(z, n).strip()}")
    content = skill.content + "".join(extras)
    if len(content) > MAX_SKILL_CHARS:  # keep the main instructions, drop references that don't fit
        content = content[:MAX_SKILL_CHARS].rsplit("\n", 1)[0] + "\n\n[references cut to fit the size limit]"
    return ParsedSkill(skill.name, skill.description, content)


def _read(z: zipfile.ZipFile, name: str) -> str:
    if z.getinfo(name).file_size > MAX_DOWNLOAD:
        raise SkillError(f"{name}: كبير أوي")
    return z.read(name).decode("utf-8", errors="replace")


def raw_url(url: str) -> str:
    """github.com/<o>/<r>/blob/<ref>/<path> -> raw.githubusercontent.com/<o>/<r>/<ref>/<path>."""
    m = re.match(r"^https://github\.com/([^/]+)/([^/]+)/blob/(.+)$", url.strip())
    if m:
        return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3)}"
    return url.strip()


def fetch(url: str, http: httpx.Client | None = None) -> ParsedSkill:
    url = raw_url(url)
    if not url.startswith("https://"):
        raise SkillError("اللينك لازم يبدأ بـ https://")
    client = http or httpx.Client(timeout=30, follow_redirects=True)
    try:
        resp = client.get(url)
    except httpx.HTTPError as e:
        raise SkillError(f"مقدرناش نفتح اللينك: {e}") from e
    if resp.status_code >= 400:
        raise SkillError(f"اللينك رجع خطأ {resp.status_code}")
    if len(resp.content) > MAX_DOWNLOAD:
        raise SkillError("الملف كبير أوي")
    if url.lower().endswith(".zip") or resp.content[:2] == b"PK":
        return parse_zip(resp.content)
    if "<html" in resp.text[:500].lower():
        raise SkillError("ده لينك صفحة مش ملف. افتحي الـ SKILL.md على GitHub وانسخي لينكه.")
    return parse_markdown(resp.text, fallback_name=url.rstrip("/").rsplit("/", 2)[-2])


def combine(skills: list[dict]) -> str:
    """Text added to the AI's instructions for one kind of task."""
    parts, used = [], 0
    for s in skills:
        block = f"## Skill: {s['name']}\n{s['content'].strip()}\n"
        if used + len(block) > MAX_TARGET_CHARS:
            break  # oldest skills first win; the page warns when the limit is reached
        parts.append(block)
        used += len(block)
    return "\n".join(parts)
