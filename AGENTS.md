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
- The web app is the owner's phone control room: password login, performance dashboard (the whole
  account), a comments and DMs inbox with AI-suggested replies, and an "Ask my agent" chat.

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
app/auth.py        password login: APP_PASSWORD, signed cookie; /files and /healthz stay public
app/analytics.py   dashboard numbers from synced tables (ig_media, account_stats); no API calls
app/channels.py    LinkedIn + TikTok clients and OAuth; Services.add_crosspost / publish_crosspost.
                   Cross-posts publish right after Instagram (Services.publish) and never block it.
app/skills.py      skills library; ContentAI.system_blocks() adds enabled skills per task kind
                   (posts, replies, agent, research) as a cached system block
app/cloud.py       headless runner for GitHub Actions: plan, publish, approve, reject, status, prune
app/services.py    business logic shared by both: media, posts, quality gate, publishing, research
app/ai.py          Claude calls (structured outputs via pydantic models, vision, web search)
app/ai_openai.py   OpenAIContentAI: same interface on ChatGPT; overrides only _parse and research_trends_web.
                   Services.ai picks the writer (Brand page setting, else AI_PROVIDER; falls back to Claude)
app/ai_gemini.py   GeminiContentAI: same interface on Gemini (GEMINI_API_KEY, GEMINI_TEXT_MODEL); inlines
                   schema $refs, falls back to the older responseSchema field on HTTP 400
app/generate.py    Gemini: images, Veo video, TTS voiceover, Lyria music
app/instagram.py   Graph API client (publish image/carousel/reel, business discovery, hashtags, insights)
app/reels.py       ffmpeg reel builder + Pillow text cards (Arabic RTL)
app/sources.py     approved-media folders: Google Drive (service account) or a local folder
app/db.py          SQLite, no ORM; new columns go in MIGRATIONS
app/templates/     Jinja2, Arabic RTL UI
tests/             pytest; FakeAI and GraphMock stand in for Claude and Instagram
.github/workflows/ publisher.yml (scheduled publishing), tests.yml (CI)
deploy/            any Debian/Ubuntu VM: setup.sh (swap, Arabic fonts, Caddy HTTPS via sslip.io, systemd),
                   update.sh, GOOGLE_CLOUD.md, ANY_CLOUD.md; Dockerfile + docker-compose.yml for container hosts
tests/test_web.py  login, dashboard, inbox, agent chat
tests/test_skills.py skills parsing, injection into AI calls, skills page
tests/test_openai.py ChatGPT provider mapping and the writer switch
tests/test_gemini.py Gemini provider: schema conversion, request shape, fallback, errors
tests/test_channels.py LinkedIn/TikTok clients against fake APIs, cross-post flow, OAuth state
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
5. **Inbox.** AI replies are suggestions only. Never send a comment reply or DM without the owner tapping
   send. Never put children's personal details in public replies.
6. **Login.** Every new route is behind the login automatically (middleware in `main.py`). Don't add
   routes to `OPEN_PREFIXES` in `auth.py` unless Instagram itself must reach them.
7. **Skills never override safety.** The skills block tells the model that brand, child privacy, AI
   disclosure and the required output format win over any skill. Keep that sentence when editing prompts.

**Conventions:**
- User-facing text (UI and error messages people see) is in **Egyptian Arabic**. Code, comments, logs and
  commits are in English.
- Tests never call real APIs. Extend `FakeAI` / `GraphMock` in `tests/test_app.py` instead.
- New AI features go in `ContentAI` (app/ai.py) through `_parse`, so they work on both Claude and ChatGPT.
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

- Web app as a social media agent: login, performance dashboard, inbox (comments + DMs) with AI
  suggestions that the owner sends by hand, agent chat, phone layout with bottom tabs, installable.
- Switchable writing AI: Claude (default), ChatGPT (OPENAI_API_KEY, OPENAI_MODEL=gpt-5-mini) or Gemini
  (GEMINI_API_KEY, GEMINI_TEXT_MODEL=gemini-flash-latest), chosen on the Brand page. Gemini writing is
  tested only against a fake API; verify the structured output on the first live post. Manus was considered: its API runs long background agent tasks, which doesn't fit quick
  structured writing; it could suit deep research later.
- LinkedIn + TikTok cross-posting (More → Channels; per-post "also post on" with AI-adapted captions).
  Verify live: LinkedIn video status polling and little-text escaping, TikTok chunk upload and token refresh.
  TikTok rules: privacy chosen by the owner from creator_info options (no default), reels only, private-only
  until the app is audited. Analytics and inbox for LinkedIn/TikTok are not built yet.
- App name editable on the Brand page (setting app_name).
- Skills library (More → Skills): owner-added SKILL.md playbooks applied per task kind; phone "More" tab
  reaches Images, Skills, Trends, Competitors and Brand.
- Publishing re-checks child consent right before a post (or cross-post) goes out, so withdrawing consent
  after approval still stops it; any publish error marks the post failed instead of leaving it "publishing";
  the AI disclosure is never cut off by the caption length limit.
- Server deployment kit for a Google Cloud free e2-micro (`deploy/`); `AUTO_PLAN` runs the nightly plan
  in the web app's scheduler. Run either the server or the GitHub publisher, never both (double posts).
- Reel voice picked on the Brand page (female voices first; default Sulafat, warm female), with director-style
  TTS notes (Cairo accent, warm, a woman's voice for female voices). Brand page "wrong spellings" (or
  BRAND_SPELLINGS in Actions) are swapped for the exact brand name (e.g. يولا → YOLA) in captions, hooks,
  on-screen text and voiceover, at writing time and again at every reel render.

Not yet verified live, tested only with mocks: a real publish through the Cloudflare quick tunnel; the
comments/DMs Graph calls; and deploy/setup.sh on a real VM.

Next ideas, none started:
- Refresh the Instagram token automatically before it expires.
- Upload reels with Instagram's resumable upload (no public URL needed).
- Optional cheaper AI providers for captions, to cut costs.

## Handing over

When you finish a task, update **Status** above and the README if behaviour changed. That way the next
assistant, whatever tool or account it runs in, can carry on without the old chat.

<!-- handoff:learnings:begin -->
## Session Learnings (auto-updated by handoff)

### Implicit Rules
- User-facing text Egyptian Arabic; code/commits English
- Run python -m pytest -q before commit; tests never call real APIs
- Develop on claude/awesome-lovelace-sgeqbf; PRs into main
- Pill style in YOLA reels: fill 240,121,57 orange or teal, purple border 122,61,150, white bold text, y 1188-1311

### Key Decisions
- Decision: Brand page tts_voice setting overrides GEMINI_TTS_VOICE — Reason: owner fixes voice from phone without touching server env
- Decision: default voice Sulafat (warm female), VOICES list female-first, unknown names ignored — Reason: nursery audience; avoid invalid voice names reaching API
- Decision: TTS style says woman's voice unless voice in MALE_VOICES — Reason: steer delivery, Cairo accent, non-robotic
- Decision: brand_spellings (comma/Arabic comma separated) replaced with brand_name, whole-word, longest-first, at draft time and every render — Reason: fixes old posts on re-render, avoids partial-word hits
- Decision: final reel has no voice, only original music-box track composed in numpy (owner asked) — Reason: original reel had voice only, no music; vocal-separation model download blocked
- Decision: pill redrawn by hand, not app render_text_card — Reason: reel made elsewhere, different pill style

<!-- handoff:learnings:end -->
