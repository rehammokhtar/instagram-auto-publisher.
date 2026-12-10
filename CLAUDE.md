@AGENTS.md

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
