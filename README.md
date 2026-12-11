# 📸 Instagram Auto-Publisher (MVP)

A web app that plans, writes, builds and **auto-publishes** Instagram posts with Claude:

| Feature | What it does |
|---|---|
| **Media library** | Upload photos (and music). Claude looks at each image and writes a description and tags, so it is later matched with the right text. You can fix the description by hand. |
| **Post studio** | Write a brief and choose Reel / Carousel / Image. Claude writes the caption, hook and hashtags, and picks the best-fitting images from your library (or uses the ones you selected). |
| **Reel builder** | Builds a 1080×1920 MP4 from your images with ffmpeg: Ken-Burns zoom, on-screen text (Arabic RTL supported) and optional music. |
| **Auto-publishing** | Approve a post with a date and time, and a background scheduler publishes it through the Instagram Graph API. `AUTO_APPROVE=true` skips the review step. |
| **Competitor analysis** | Pulls public profile data and recent posts of competitor Business/Creator accounts (Business Discovery API). Claude reports what works for them, their gaps, and post ideas. |
| **Trends** | Claude web search, top posts for your hashtags, and the latest competitor insights become trend picks, hashtags and post ideas. The latest trends are automatically fed into new posts. |

**Built for viral, high-value content** (preset for a kids' nursery; editable on the Brand page):

- **Viral breakdowns:** finds competitor posts that got at least 2× their account's median engagement, then
  explains the hook, structure and emotion behind each one and how to adapt that formula without copying.
- **Hook Lab:** every post comes with 10 alternative hooks. Swap one in with a click; for reels this also
  re-renders the video.
- **Quality gate:** a strict reviewer scores each post 1-10 on hook, value, save/share potential, clarity and
  CTA. If the average is below 7.5, the post is rewritten once using the reviewer's fixes, and the
  higher-scoring version is kept. Posts that still score below 7.5 are never auto-approved.
- **Child privacy:** Claude flags images where a child's face can be recognised. Those images are never used
  in a post until you mark that you have parental consent.
- **Learning loop:** every 6 hours the app pulls reach, saves and shares for your published posts. New posts
  are generated knowing which of your posts worked best and worst.

Every post idea has a **"create this post"** button that opens the studio pre-filled with that idea.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env        # fill in the keys
uvicorn app.main:create_app --factory --port 8000
# open http://localhost:8000
```

Requirements: Python 3.10+, `ffmpeg` on PATH, and an Anthropic API key.
Without Instagram credentials the app runs in **dry-run** mode: everything works except the real publish call.

## Connecting Instagram

1. Use an Instagram **Business or Creator** account that is linked to a Facebook Page.
2. Create a Meta app at developers.facebook.com and add the *Instagram Graph API* product.
3. Generate a long-lived token with these permissions: `instagram_basic`, `instagram_content_publish`,
   `pages_show_list`, `pages_read_engagement` (and `instagram_manage_insights` if you have it).
4. Put `IG_USER_ID` and `IG_ACCESS_TOKEN` in `.env`, and set `DRY_RUN=false`.
5. **`PUBLIC_BASE_URL` must be a public HTTPS URL.** Instagram downloads the image or video from
   `PUBLIC_BASE_URL/files/...`. For local testing, run `ngrok http 8000` and paste the URL it gives you.

Instagram API limits to know about:
- 50 published posts per 24 hours.
- 30 unique hashtag searches per 7 days. The app uses at most 5 per trends run.
- Competitor lookups only work for Business/Creator accounts.

## Approved media folder (photos and videos with parental consent)

Put approved photos and videos in one folder. The app imports them by itself every 10 minutes, marks them
as consented, and **chooses the right photos and video clips for each post idea** (including which second
of a clip to cut from). If you remove a file from the folder, it is removed from the library too, so a
withdrawn consent can't be published.

**Google Drive (works from any phone, Android or iPhone):**
1. In Google Cloud Console, create a project, enable the **Google Drive API**, and create a
   **service account**. Download its JSON key as `service-account.json`.
2. In Google Drive, create a folder (for example "مسموح للنشر") and **share it with the service account's
   email** as Viewer.
3. Set `DRIVE_FOLDER_ID` (the last part of the folder URL) and `GOOGLE_SERVICE_ACCOUNT_FILE` in `.env`.
4. On the phone, add photos and videos to that folder from the Google Drive app (or Google Photos → Share →
   Drive).

**Local folder:** set `WATCH_DIR` to a folder on the machine running the app (for example one synced by
Google Drive for Desktop, OneDrive or Syncthing).

Supported formats: JPG, PNG, WebP, HEIC (iPhone), MP4, MOV, M4V, 3GP, WebM.
The original sound of video clips is not used; reels get your music track or silence.

## Creating new images and videos

When the library has nothing that fits an idea, the app can **create** the missing visuals. Claude
decides per post and per reel scene: use a real photo/clip from the library, or create a new one.

- Uses the Google Gemini API (one key from aistudio.google.com): Gemini image models for photos, Veo for
  vertical video clips. Set `GEMINI_API_KEY`; model names are configurable because Google renames them.
- Budget per post: `MAX_GENERATED_IMAGES` (default 3) and `MAX_GENERATED_VIDEOS` (default 1; video is
  the expensive part). Visuals are only created for the final draft, after the quality gate.
- Honesty rules for a nursery: real library media is preferred for anything about your own place, team
  and kids. Created visuals never pretend to be real photos of your nursery; children are drawn in a
  clearly illustrated style. Any post with AI visuals gets a disclosure line at the end of the caption.
- Created visuals are saved to the library, marked "✨", and can be reused.
- If creation fails (quota, safety filter), the post continues with library media only.

### Voiceover and music

- **Voiceover:** for reels, Claude writes a spoken line for every scene (in the brand's language and
  dialect; the first line is the spoken hook). It is voiced with Gemini TTS (same `GEMINI_API_KEY`, voice
  set by `GEMINI_TTS_VOICE`). Each scene stretches to fit its line (up to 12 s). Voice clips are cached, so
  editing one line only re-voices that line. You can edit lines or turn voiceover off per post.
- **Music:** no library needed. By default Claude picks a fitting track from the music library, and when
  none fits (or the library is empty) it writes a music brief and a new 30 s instrumental is created with
  Google Lyria (same `GEMINI_API_KEY`, model `GEMINI_MUSIC_MODEL`). Created tracks are saved to the library
  and reused by later reels, and AI music is included in the caption disclosure. You can also upload your
  own royalty-free tracks; Claude can't listen to audio, so give each one a short mood description
  ("calm piano, warm"). Per post you can choose "no music" or a specific track.
  The music fades out at the end and is automatically turned down while the voice speaks.

Photos for feed posts are converted to 1080×1350 (4:5) with a blurred fill, because Instagram rejects
feed photos taller than 4:5.

## Your social media agent (web app online)

The web app is your control room, built for the phone (bottom tab bar, add it to your home screen):

| Screen | What you get |
|---|---|
| 🗂️ **Posts** | A summary of what needs approval, what's scheduled, waiting messages and followers; open a post to edit it, swap the hook, approve, schedule or publish now. |
| 📊 **Performance** | Followers over time, reach, likes, comments, saves, shares, best and worst posts, results by format, best weekday and hour. It covers **every post on the account**, including ones posted by hand. |
| 💬 **Inbox** | Comments on your latest posts and Instagram DMs. ✨ writes a suggested reply in your tone and flags anything that needs you (prices, complaints, missing facts). Nothing is sent until you tap send. |
| 🤖 **Agent** | Chat with Claude about your account: it sees your numbers, upcoming posts, inbox and latest research. When it suggests posts, one tap opens the studio with the idea filled in. |

| 🧠 **Skills** (More → Skills) | Add playbooks the AI must follow, in the same `SKILL.md` format as Claude skills: upload a `.md` or `.zip`, paste a GitHub link, or paste the text. Pick where each one applies: writing posts (also used by the quality review), inbox replies, the agent chat, or trends and competitor research. Skills can be switched off at any time. Only the text is used; scripts inside a skill don't run. Long skills raise the cost of every AI call, so they are sent as a cached block and capped. One skill comes built in: **Instagram carousel** (photo order, cover and slide 2, caption and honesty rules for carousels, adapted from the MIT-licensed instagram-carousel-skill). It is added once, for writing posts; switch it off or delete it like any other, and a deleted one doesn't come back. |

| 🔁 **Claude, ChatGPT or Gemini** (Brand page → "Who writes?") | Choose the AI that writes captions and hooks, scores posts, replies in the inbox, runs the agent chat, analyses competitors and trends, and describes photos. Claude is the default. For ChatGPT, add `OPENAI_API_KEY`; the model is `OPENAI_MODEL`, default `gpt-5-mini`, which is much cheaper per post. For Gemini, the same `GEMINI_API_KEY` used for images and voice is enough; the model is `GEMINI_TEXT_MODEL`, default `gemini-flash-latest` (Google's alias for its current Flash model). All three use the same prompts, answer formats, quality gate and skills, so you can switch back at any time. Images, video, voice and music stay on Gemini. If the chosen AI's key is removed, the app falls back to Claude. |

| 🔗 **LinkedIn & TikTok** (More → Channels) | Connect each account once. On any post, tap "+ make a LinkedIn / TikTok version": the AI rewrites the caption for that platform (LinkedIn professional, TikTok short and punchy), you can edit it, and it goes out right after the Instagram post. A failure there never blocks Instagram. **LinkedIn:** image, multi-image and video posts on your own profile; company pages need LinkedIn's approval, then set `LINKEDIN_ORG_ID`. Logins last 60 days. **TikTok:** reels only. Until TikTok audits your app, it posts only to a private account (up to 5 users a day). You pick who can see each video from the options TikTok gives; there's no default, as TikTok requires. Logins refresh automatically. Connecting needs the web app online (the login comes back to `PUBLIC_BASE_URL`). |
| 🏷️ **App name** | Set it on the Brand page; it shows in the header and the browser tab. |

Login: set `APP_PASSWORD`. Every page needs it, except `/files/` (Instagram downloads post media from
there) and `/healthz`.

**Other clouds:** [`deploy/ANY_CLOUD.md`](deploy/ANY_CLOUD.md) covers Oracle, Hetzner, DigitalOcean,
AWS Lightsail, container hosts (Dockerfile), and moving your data between servers.

**Putting it online for free:** follow [`deploy/GOOGLE_CLOUD.md`](deploy/GOOGLE_CLOUD.md). It uses a Google Cloud
e2-micro server (free tier), HTTPS through Caddy, and a free `sslip.io` address. One script (`deploy/setup.sh`)
installs everything. On the server, posts go out on time, numbers and inbox refresh every 6 hours, and
`AUTO_PLAN=true` fills empty slots every night. Turn off the GitHub Actions publisher when you move.

## Run it on GitHub Actions (no computer needs to stay on)

`.github/workflows/publisher.yml` runs the app on GitHub's servers:

| When | What |
|---|---|
| Every hour | Publishes approved posts whose time has come. When nothing is due, the run stops after a few seconds. |
| Every night (04:17 Cairo) | Imports new photos/videos from the approved Drive folder, updates insights, refreshes trends and competitor research once a week, and creates posts for the empty slots of the next 7 days. |
| By hand, from the GitHub app or a phone browser | **Actions → Instagram publisher → Run workflow**: `status`, `approve` (optionally with a new time), `reject`, `plan`, `publish`. |

Each run's **Summary** page lists the upcoming posts with their number, time, score and first line, so you
can review from your phone. Posts that pass the quality gate are approved automatically (`AUTO_APPROVE`,
on by default here). Weaker ones show "needs approval": run `approve` with their number, or `reject` to
delete one so the next night fills the slot again.

**How it works without a server:** the database and created media are saved **encrypted** (AES-256, key =
your `STATE_KEY` secret) on a `publisher-state` branch, which is replaced on every save so it never grows.
Photos from the Drive folder aren't saved, they are downloaded again when a post needs them. Instagram has to
download each photo/video from a public link, so while publishing the runner opens a temporary Cloudflare
link (free, no account) that serves **only the files of the post being published**, and closes it a few
minutes later.

### Setup (once, about 15 minutes)

1. Merge this workflow into the repository's default branch. GitHub only runs schedules from there.
2. **Settings → Secrets and variables → Actions → Secrets**, add:
   - `STATE_KEY`: a long random password (20+ characters). Save a copy: without it the saved data can't be read.
   - `ANTHROPIC_API_KEY`
   - `IG_USER_ID`, `IG_ACCESS_TOKEN` (see "Connecting Instagram"; you don't need `PUBLIC_BASE_URL` or ngrok)
   - `GEMINI_API_KEY` (optional: created images, voiceover, music)
   - `GOOGLE_SERVICE_ACCOUNT_JSON`: the whole content of the service account JSON key (optional: approved Drive folder)
3. Same page, **Variables** tab (all optional):

   | Variable | Default | Meaning |
   |---|---|---|
   | `DRIVE_FOLDER_ID` | | approved Drive folder |
   | `POST_DAYS` | `sat,mon,wed` | posting days |
   | `POST_TIMES` | `19:30` | posting times, comma separated |
   | `POST_TIMEZONE` | `Africa/Cairo` | zone of the times above |
   | `POST_TYPES` | `reel,carousel,image` | rotation when an idea doesn't name a format |
   | `MAX_NEW_POSTS` | `3` | most posts created per night (cost control) |
   | `PLAN_DAYS` | `7` | how far ahead to fill |
   | `TREND_HASHTAGS` | | seed hashtags for weekly trends research |
   | `COMPETITORS` | | competitor usernames for weekly analysis |
   | `BRAND_NAME`, `BRAND_REGION` | | brand details; the rest starts from the nursery preset |
   | `AUTO_APPROVE` | `true` | `false` = every post waits for `approve` |
   | `DRY_RUN` | dry run until Instagram secrets exist | `true` = never really publish |

4. Run **plan** once by hand, open its Summary, and check the posts. Then let the schedule take over.

Good to know:
- **Cost:** a private repository gets 2,000 free GitHub Actions minutes a month. This setup uses about 900:
  hourly checks take one minute each, and the nightly plan takes a few minutes. The tests workflow uses a little
  more. The Claude and Gemini APIs are billed per use: about one post per slot, capped by `MAX_NEW_POSTS`.
- **Privacy:** keep the repository private. Saved data is encrypted either way, but Actions logs and
  summaries (captions, times, error messages) are visible to anyone who can see the repository.
- Posts go out within about an hour after their slot: the check runs hourly, and GitHub can start it 5–30 minutes late. Need an exact time? Run `publish` by hand.
- GitHub pauses schedules in a repository with no commits for 60 days; re-enable them from the Actions tab.
- An Instagram access token from a long-lived user token expires after about 60 days. A Page access token
  generated from a long-lived user token doesn't expire. When the token expires, publishing fails with a
  clear error in the Summary: update the `IG_ACCESS_TOKEN` secret.
- The web UI and the cloud runner keep separate data. Use one or the other for publishing.

## Workflow

1. **Brand page:** describe your brand, audience, tone and language.
2. **Images page:** upload photos and check the AI descriptions.
3. **Trends / Competitors pages:** run the research and get ideas.
4. **New post:** generate a post, review or edit it (editing reel text re-renders the video), then approve and schedule it.
5. The scheduler checks every minute and publishes any approved post whose time has come.

## Working on it with any AI tool or account

Everything an assistant needs is in the repository, not in a chat history:

- **`AGENTS.md`** has the overview, commands, rules and current status. Codex, Cursor, GitHub Copilot, Jules
  and most other tools read it automatically. `CLAUDE.md` (Claude Code, any account) and `GEMINI.md`
  (Gemini CLI) just point to it, and `.github/copilot-instructions.md` does the same for Copilot.
- **Tests run on GitHub** for every push and pull request (`.github/workflows/tests.yml`), so you can see
  whether a change from any tool broke something: look for the green check or red cross.
- **GitHub Codespaces / dev containers:** `.devcontainer/` sets up Python, ffmpeg and the dependencies in
  one click (Code → Codespaces), from any browser.

To start with a new tool: connect it to this GitHub repository, ask it to "read AGENTS.md", then give it the
task. Ask it to work on a branch and open a pull request. Merge only when the tests are green.
Keys and tokens stay in `.env` (local) or GitHub secrets, never in the code.

## Project layout

```
app/
  main.py         FastAPI routes + scheduler
  auth.py         password login (signed cookie)
  analytics.py    performance dashboard numbers
  skills.py       skills library: parse SKILL.md / .zip / GitHub links; built-in skills in app/builtin_skills/
  cloud.py        headless runner for GitHub Actions (plan, publish, approve, reject, status)
  services.py     business logic (media, posts, publishing, research)
  ai.py           Claude calls (structured outputs, vision, web search)
  ai_openai.py    the same functions on ChatGPT (OpenAI Responses API)
  ai_gemini.py    the same functions on Gemini (generateContent, JSON schema output)
  channels.py     LinkedIn (Posts/Images/Videos API) and TikTok (Content Posting API) clients + logins
  instagram.py    Graph API client (publish image/carousel/reel, business discovery, hashtags)
  reels.py        ffmpeg reel builder + Pillow text cards
  db.py           SQLite
  templates/      Arabic RTL UI
.github/workflows/publisher.yml   scheduled cloud runs with encrypted saved state
deploy/           any cloud: setup.sh, update.sh, GOOGLE_CLOUD.md, ANY_CLOUD.md (+ Dockerfile, docker-compose.yml)
tests/            pytest (Claude and Instagram mocked; the reel is really rendered)
```

Run the tests with `python -m pytest -q`.

## Notes

- Model: `claude-opus-5-5`, with adaptive thinking and server-side refusal fallback enabled.
  If the main model declines a request, the API retries it on a fallback model within the same call.
- Times in the UI are entered in your browser's timezone and stored in UTC.
- All data lives in `DATA_DIR` (SQLite and media files). Back it up.
