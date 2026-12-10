---
date: 2026-12-10T21:48:13.476Z
project: instagram-auto-publisher.
session: 7722e1cd
schema_version: 1
next_steps_count: 3
has_blockers: false
keywords: yola reel, voiceover voice, brand spelling, tts_voice, winter camp, pr 4
headline: Goal: fix YOLA winter camp reel: harsh male voiceover + brand written يولا instead of YOLA. Intent: nursery owner (non-d
---

# Session Handoff Snapshot
> **Generated:** 12/10/2026, 9:48:13 PM

## 🎯 High-Level Objective
* **Goal:** Goal: fix YOLA winter camp reel: harsh male voiceover + brand written يولا instead of YOLA. Intent: nursery owner (non-dev, Egyptian Arabic, phone) needs reels that sound warm/motherly and keep brand spelled exactly, both in app output going forward and in the already-made reel.

## 📌 Current State & Next Steps
* **Status:** Done: code change committed on claude/awesome-lovelace-sgeqbf, same commit pushed as claude/brave-cannon-w7r0f3 (branch owner named); PR #4 into main open, mergeable. Edited reel delivered: /tmp/claude-0/s/659248031374/scratchpad/yola-winter-camp-reel-YOLA.mp4 (scratchpad, not committed — media must not go in repo). Remaining: female voice for this reel (needs Gemini key); owner must merge PR #4 and set Brand page values.
* **Next Action:** Get GEMINI_API_KEY into environment, then transcribe reel voiceover, re-voice with Sulafat, replace YOLA spelling, mux onto edited video

### Remaining Queue
- [ ] Owner: merge PR #4, set Brand page brand name YOLA, spellings يولا, female voice; Actions vars BRAND_NAME, BRAND_SPELLINGS
- [ ] Offered, not started: Brand page phrase→replacement map (e.g. الكامب الشتوي → YOLA Winter Camp)

## 🛠️ Modified Files Delta
* app/services.py: VOICES, MALE_VOICES, fix_brand_spelling, tts_voice, brand_profile spelling instruction, voice_clip style+voice, fix applied in create_post and render_reel; import re
* app/generate.py: generate_speech voice param; default voice Sulafat
* app/config.py: GEMINI_TTS_VOICE default Sulafat
* app/main.py: brand_spellings in BRAND_FIELDS, tts_voice save validated, voices passed to settings page
* app/templates/settings.html: brand spellings field + voice select
* app/cloud.py: BRAND_SPELLINGS env seeded
* .github/workflows/publisher.yml: GEMINI_TTS_VOICE, BRAND_SPELLINGS vars
* README.md, .env.example, AGENTS.md: docs + status
* tests/test_app.py, tests/test_web.py: voice choice, spelling fix, Brand page save

## 🚫 Failed Approaches (DO NOT RETRY)
* Approach: request_credential for Gemini key → Result: tool not offered in session → Lesson: ask owner to add GEMINI_API_KEY in environment settings or re-render in app
* Approach: edit Default environment → Result: archived, not editable → Lesson: cannot add hosts/vars from session
* Approach: download Cairo font from GitHub → Result: blocked by proxy → Lesson: apt-get install fonts-noto-core works
* Approach: render YOLA with Noto Sans Arabic → Result: empty boxes → Lesson: draw Latin run with NotoSans-Bold separately, placed left of Arabic
* Approach: ffmpeg crop 1px row rawvideo → Result: zero frames on yuv420p → Lesson: crop height 2

## 🔑 Crucial Context & Implicit Rules
* User-facing text Egyptian Arabic; code/commits English
* Run python -m pytest -q before commit; tests never call real APIs
* Develop on claude/awesome-lovelace-sgeqbf; PRs into main
* Pill style in YOLA reels: fill 240,121,57 orange or teal, purple border 122,61,150, white bold text, y 1188-1311

## Key Decisions
- Decision: Brand page tts_voice setting overrides GEMINI_TTS_VOICE — Reason: owner fixes voice from phone without touching server env
- Decision: default voice Sulafat (warm female), VOICES list female-first, unknown names ignored — Reason: nursery audience; avoid invalid voice names reaching API
- Decision: TTS style says woman's voice unless voice in MALE_VOICES — Reason: steer delivery, Cairo accent, non-robotic
- Decision: brand_spellings (comma/Arabic comma separated) replaced with brand_name, whole-word, longest-first, at draft time and every render — Reason: fixes old posts on re-render, avoids partial-word hits
- Decision: edited reel keeps original audio — Reason: voice and music mixed in one track, cannot separate
- Decision: pill redrawn by hand, not app render_text_card — Reason: reel made elsewhere, different pill style

## 🙋 User Contribution (human-authored)
Reported male/bad voice and يولا spelling with uploaded reel; named branch claude/brave-cannon-w7r0f3; corrected caption wording to 'في YOLA Winter Camp' (not الكامب الشتوي).

## 🙋 User Decisions (made by the human)
- **Caption reads 'في YOLA Winter Camp'**
  - Reason: Brand event name kept in English
  - Rejected: في الكامب الشتوي بتاع YOLA

## Summary
Measured uploaded reel voice ~97 Hz = male, though code default was Kore (female) → owner's GEMINI_TTS_VOICE likely male. Added Brand page voice picker + better TTS directions + brand-spelling fixer; 108 tests pass; PR #4 open. No Gemini key available here, so original reel edited by hand: caption pill frames 119-175 covered with new pill 'في YOLA Winter Camp' (owner asked for this exact wording after first try 'في الكامب الشتوي بتاع YOLA'). Voice in edited reel still male.

---
*A short hint surfaces on session start; full context loads only if your next prompt matches a keyword above, or via manual `/handoff-resume`. The same record is available as a sibling `.json` file for external tools.*