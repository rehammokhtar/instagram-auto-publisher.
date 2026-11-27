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

## Workflow

1. **Brand page:** describe your brand, audience, tone and language.
2. **Images page:** upload photos and check the AI descriptions.
3. **Trends / Competitors pages:** run the research and get ideas.
4. **New post:** generate a post, review or edit it (editing reel text re-renders the video), then approve and schedule it.
5. The scheduler checks every minute and publishes any approved post whose time has come.

## Project layout

```
app/
  main.py         FastAPI routes + scheduler
  services.py     business logic (media, posts, publishing, research)
  ai.py           Claude calls (structured outputs, vision, web search)
  instagram.py    Graph API client (publish image/carousel/reel, business discovery, hashtags)
  reels.py        ffmpeg reel builder + Pillow text cards
  db.py           SQLite
  templates/      Arabic RTL UI
tests/            pytest (Claude and Instagram mocked; the reel is really rendered)
```

Run the tests with `python -m pytest -q`.

## Notes

- Model: `claude-opus-5-5`, with adaptive thinking and server-side refusal fallback enabled.
  If the main model declines a request, the API retries it on a fallback model within the same call.
- Times in the UI are entered in your browser's timezone and stored in UTC.
- All data lives in `DATA_DIR` (SQLite and media files). Back it up.
