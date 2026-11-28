# AGENTS.md

Instructions for any AI coding assistant working on this repository: Claude Code, Codex, Cursor, GitHub
Copilot, Gemini CLI, Jules, Manus, or a person. Read this file first. It replaces the chat history you don't
have.

## What this is

An Instagram auto-publisher for a **kids' nursery in Egypt** (the brand preset is editable). It plans,
writes, builds and publishes posts with AI:

- Media library: photos, videos and music. Claude describes each file, and photos with a child's
  recognisable face need parental consent before they can be used.
- Post studio: Claude writes the caption, hooks and hashtags and picks media. A quality gate scores every
  post (pass mark 7.5/10) and rewrites weak ones once.
- Reel builder: ffmpeg, 1080×1920, Arabic on-screen text, Gemini voiceover, music picked or created.
- Gemini creates missing images, video clips and music. AI media is disclosed in the caption.
- Publishing through the Instagram Graph API: from the web UI's scheduler, or from GitHub Actions
  (`app/cloud.py`) so no computer has to stay on.
- Research: competitor analysis, viral breakdowns, trends, and an insights learning loop.

The owner is not a developer and works mostly from an Android phone. Explain changes in plain language,
keep running costs low, and prefer free tools.

## Commands

```bash
pip install -r requirements.txt        # Python 3.10+; ffmpeg must be on PATH
python -m pytest -q                    # all tests; no network, no API keys needed
uvicorn app.main:create_app --factory --port 8000   # web UI (needs .env, see .env.example)
python -m app.cloud status             # headless runner used by GitHub Actions
```

Always run the tests before committing. They must stay green.

## Layout

```
app/main.py        FastAPI routes + in-process scheduler (web UI mode)
app/cloud.py       headless runner for GitHub Actions: plan, publish, approve, reject, status, prune
app/services.py    business logic shared by both: media, posts, quality gate, publishing, research
app/ai.py          Claude calls (structured outputs via pydantic models, vision, web search)
app/generate.py    Gemini: images, Veo video, TTS voiceover, Lyria music
app/instagram.py   Graph API client (publish image/carousel/reel, business discovery, hashtags, insights)
app/reels.py       ffmpeg reel builder + Pillow text cards (Arabic RTL)
app/sources.py     approved-media folders: Google Drive (service account) or a local folder
app/db.py          SQLite, no ORM; new columns go in MIGRATIONS
app/templates/     Jinja2, Arabic RTL UI
tests/             pytest; FakeAI and GraphMock stand in for Claude and Instagram
.github/workflows/ publisher.yml (scheduled publishing), tests.yml (CI)
```

## Rules

**Never weaken these:**
1. **Child privacy.** Media with `children_visible=1` and no `consent` must never be published or offered
   to the AI. Files removed from the approved folder are removed from the library, which revokes consent.
2. **AI disclosure.** Posts that use generated media get `AI_DISCLOSURE` appended to the caption.
3. **Secrets.** Never commit `.env`, `service-account*.json`, `data/`, tokens or keys. The repository is
   private, but treat it as if it could become public. Never print secrets or private data in GitHub
   Actions logs.
4. **Saved state.** Don't modify or delete the `publisher-state` branch by hand. It holds the encrypted
   database for GitHub Actions, and without it every scheduled post is lost.

**Conventions:**
- User-facing text (UI and error messages people see) is in **Egyptian Arabic**. Code, comments, logs and
  commits are in English.
- Tests never call real APIs. Extend `FakeAI` / `GraphMock` in `tests/test_app.py` instead.
- Keep it simple: plain functions, no new frameworks, no ORM. Add a dependency only when it clearly earns its
  place, and pin a minimum version in `requirements.txt`.
- New env settings go in `app/config.py` (or `app/cloud.py` for cloud-only ones), in `.env.example`, and in
  README.md.
- Work on a branch, keep commits small, and write messages that say why.

## Status (keep this section up to date)

Done:
- Web app MVP: library, studio, reels, scheduling, competitors, trends.
- Viral engine: hook lab, quality gate, viral breakdowns, child-consent filter, insights loop.
- Approved-folder sync (Google Drive / local), video clips in reels.
- Gemini-created images, videos, voiceover and music.
- GitHub Actions runner (`app/cloud.py` + `publisher.yml`): nightly plan, hourly publishing,
  approve/reject from the phone, encrypted state branch, temporary Cloudflare link so Instagram can fetch
  media. Publishing runs hourly and stops early when nothing is due, to stay inside the private repo's
  2,000 free Actions minutes a month.
- `main` is the main branch. Open new work as branches with pull requests into `main`.

Not yet verified live: a real publish through the Cloudflare quick tunnel (tested only with mocks).

Next ideas, none started:
- Refresh the Instagram token automatically before it expires.
- Upload reels with Instagram's resumable upload (no public URL needed).
- Optional cheaper AI providers for captions, to cut costs.

## Handing over

When you finish a task, update **Status** above and the README if behaviour changed. That way the next
assistant, whatever tool or account it runs in, can carry on without the old chat.
