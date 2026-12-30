---
name: chiron
description: |
  Universal LLM-powered lesson generator for solo learners across code, medicine,
  and language. Sources: text, PDFs, code repos, images/book-page photos, VIDEO
  files & YouTube URLs, and AUDIO (lectures/podcasts, transcribed locally via the
  Atelier whisper sidecar). Also runs a phone-camera capture sidecar (snap pages
  on your phone → lesson). Triggers on natural-language phrases ("teach me X",
  "make a course on Y", "lesson from this PDF", "make a lesson from this
  video/audio/recording", "turn this YouTube video into a course", "transcribe
  this lecture into a lesson", "capture pages from my phone", "case-study this",
  "chiron …", "Pimsleur lessons on X", "Pimsleur-style audio drill") AND on
  slash-commands (/chiron, /chiron-code, /chiron-medicine, /chiron-language,
  /chiron-language-pimsleur, /chiron-research-paper, /chiron-case-study). Produces a
  single self-contained lesson.html plus a per-lesson SQLite state DB; a Pimsleur
  request produces a SEASON of short read cards, each with a speak-aloud drill MP3.
allowed-tools:
  - Read
  - Write
  - Edit
  - Bash
  - Glob
  - Grep
  - mcp__gemini-mcp__interpret_image
  - mcp__gemini-mcp__watch_video
  - mcp__gemini-mcp__gemini_research
  - mcp__gemini-mcp__start_deep_research
  - mcp__gemini-mcp__check_research_status
  - mcp__gemini-mcp__get_research_results
  - mcp__gemini-mcp__save_research_to_markdown
  - mcp__gemini-mcp__ask_gemini
  - mcp__gemini-mcp__gemini_brainstorm
  - mcp__gemini-mcp__gemini_debug
  - mcp__gemini-mcp__gemini_code_review
---

# Chiron — Universal Lesson Generator

## ⛔ BLOCKING — SANS-SERIF ONLY (no serif fonts, anywhere)

Gyasi's standing rule (2026-10-12): no serif font in any theme, lesson, builder, chain, player or the phone
app, and no serif-LOOKING display face either (Bricolage Grotesque was removed for that). Body and headings
use the system sans stack (`system-ui, …, sans-serif`; DejaVu Sans on Linux). `tests/sans_only_test.py` fails
on any serif declaration in the source; `scripts/sans_only.py fix <dir>` rewrites generated lessons and
`check <dir>` audits them.

## ⛔ BLOCKING — NO HARDCODED PALETTES IN GENERATED LESSONS

When emitting `lesson.html`, the parent agent **MUST**:

1. **Copy theme files NEXT TO the lesson, link via `<link>`** — copy
   `skill/shell/themes/_tokens.css` + `themes/{midnight,warm-paper,clinical,linguistic,ocean}.css`
   into `<lesson-output-dir>/themes/`, then add 6 `<link rel="stylesheet">`
   tags. **DO NOT inline theme CSS into the HTML.** Editing one CSS file must
   re-theme the lesson without touching `lesson.html`.
2. **Set `<html data-theme="<theme>">`** with a sensible default
   (medicine→clinical, language→linguistic, code→midnight).
3. **Include the `?theme=…` URL-param + localStorage switcher script**
   so the harness and the user can flip themes at runtime.
4. **NEVER define hardcoded color hex / rgb in `:root`.** All component
   styles MUST consume `var(--chiron-*)` tokens (or a thin alias layer
   that maps to them). This is what makes themes swappable.
5. **Self-check before writing:** `grep -E '#[0-9a-fA-F]{3,6}' lesson.html`
   should return ONLY matches inside theme-block definitions, never inside
   component CSS.

**Reference output that satisfies the contract:**
`~/Documents/code/chiron/lessons/klinefelter-syndrome-2026-05-03/lesson.html`

**Why blocking:** The 2026-05-03 Klinefelter lesson initially shipped with
hardcoded dark colors and bypassed the entire theme system. This rule prevents
recurrence. Any future generation that fails self-check #5 must be refactored
before delivery.

---


Chiron turns any source — a code repo, a medical PDF, an Italian vocab list, a
research paper — into a self-contained interactive lesson that runs in any
modern browser. It is built around three foundational facts:

1. **Three co-equal domains.** Code, medicine, and language are first-class.
2. **Single learner = Gyasi.** No auth, no multi-tenant. SQLite per lesson.
3. **AI multi-persona content.** Peer-learner dialogue + expert tutor inside
   one solo-learner's lesson. Content-layer feature, NOT a multi-user system.

## Entry points

### Style A — natural-language

| Phrase | Inferred intent |
|---|---|
| `teach me <X>` | Mode A; domain auto-detected |
| `make a course on <X>` | Mode A |
| `make a lesson out of <X>` | Mode auto |
| `lesson from this PDF` | Mode A; source = PDF |
| `make a lesson from this video` / `<file>.mp4` | Mode A; source = video (Gemini `watch_video`) |
| `turn this YouTube video into a course` / a `youtube.com` URL | Mode A; source = YouTube |
| `make a lesson from this audio/recording/lecture` / `<file>.mp3` | Mode A; source = audio (local whisper) |
| `transcribe this lecture into a lesson` | Mode A; source = audio |
| `capture pages from my phone` / `start the capture server` | runs the G6 capture sidecar |
| `Pimsleur lessons on <X>` / `Pimsleur-style audio drill on <X>` / `build me Pimsleur lessons for <X>` | Pimsleur season (see **Pimsleur format** below) |
| `case-study this` | Mode B (forced) |
| `explain the pattern` | Mode B (forced) |
| `chiron <…>` | Generic fallback |

### Style B — slash-commands

| Slash-command | Mode | Domain |
|---|---|---|
| `/chiron` | auto | auto |
| `/chiron-code` | A | code |
| `/chiron-medicine` | A | medicine (asks AMBOSS vs UpToDate sub-mode at run time) |
| `/chiron-language` | A | language-it (German is **deferred to post-v1**) |
| `/chiron-language-pimsleur <topic>` | Pimsleur season | language-it (or medical-italian with a medical source) |
| `/chiron-research-paper` | A | research-paper |
| `/chiron-case-study` | **B (forced)** | auto |

Both styles produce a `TriggerContext` (see `lib/trigger-context.ts`) and feed
the same 5-stage pipeline.

### Rich-media & phone-capture sources (G5 / G6)

Sources are dispatched by file extension / URL — same entry points, just point
them at media. Full guide: **`RICH-MEDIA-GUIDE.md`**.

| Source | Adapter / engine | Notes |
|---|---|---|
| image / book-page photo / screenshot, or a folder of pages | `ingest-adapters/image.ts` → `mcp__gemini-mcp__interpret_image` | medicine = raw description (no dx); language-it = accents preserved |
| video file / YouTube URL | `ingest-adapters/video.ts` → `mcp__gemini-mcp__watch_video` | transcript + visuals; medicine `SUBJECT:` = USMLE body-system/topic/specialty |
| audio file | `ingest-adapters/audio.ts` → **Atelier whisper sidecar** (local, `192.168.0.159:8766`, `large-v3`) | NOT gemini; `CHIRON_WHISPER_URL`/`_MODEL` overridable |
| **phone camera** | `scripts/capture-server.mjs` (standalone Node, LAN) | `node scripts/capture-server.mjs --auto-ingest --domain <d>` → snap → live image-folder Brief |

The Stage-0 adapters are deterministic (copy + emit a handoff sidecar); the
parent agent fulfils the vision/transcription handoff and folds the result into
`brief.json`. The capture server is a plain Node process — it cannot call the
LLM/MCP, so it automates capture → ready workspace, and the agent finishes
(vision OCR + generation). All three domains are first-class for every source.

### German — refuse with clear message

If the user requests `language-de` or any German lesson in v1, respond:

> Chiron v1 supports Italian only on the language axis. German tutoring is
> deferred to post-v1. The blockers are TTS-voice quality validation and the
> verb-conjugation-table widget, both planned for v1.1.

## Language sub-modes (curriculum selection)

`language-it` has three curriculum variants, selected by `TriggerContext.flags.subMode`
(set by `--submode=<x>` or the `/chiron-language-<x>` slash):

| subMode | curriculum file | what it is |
|---|---|---|
| `grammar` (default) | `curricula/language-it-grammar.json` | grammar-arc course |
| `vocab` | `curricula/language-it-vocab.json` | SR-card-heavy vocab course |
| `passage` | `curricula/language-it-passage.json` | **source-driven** interlinear breakdown of a passage / story / exam item / script (prompt `prompts/04t-language-passage-breakdown.md`, widget `annotated-passage`) |

**Selection rule (BLOCKING):** for `domain==='language-it'`, load
`curricula/language-it-${subMode || 'grammar'}.json`. If the curriculum has
`promptOverride`, use that prompt for the content stage instead of `04a`.

**Persona injection:** when the curriculum sets `personaPackOverride`, resolve the
active persona via `activePersonaFor('language-it')` (e.g. `lucrezia`), `loadPersona(id)`
from `lib/persona.ts`, and inject the register into the content prompt's
`{{personaContextBlock}}` + `{{learnerName}}` slots (falls back to `personasFile`'s
generic tutor when no pack is active). This is how `04t` is voiced in Lucrezia.

**Passage readings (passage submode):** the `passage` curriculum declares
`passageReadings` (a `fast` + `slow` full reading of the source passage). The
generator emits them into `audio-scripts.json` `sections`: `passage-fast` and
`passage-slow`, each an **object** `{engine, voice|speaker, speed, segments}`.
For `language-it` BOTH use `engine:"omni"` (Lucrezia) — the slow one with
`speed:0.8`, which the bake renders as a pitch-preserved `atempo` slow-down (same
voice, just slower/enunciated). **`engine:"dia"` is ENGLISH-ONLY** — Dia emits a
drone on Italian — so it's reserved for an English-domain different-voice slow
read; the bake falls back to OmniVoice+atempo if Dia is unreachable.

Two surfaces, both genre-driven (NOT hand-coded per lesson):
1. **Read-first block** at the TOP of section 1 (a `.passage-listen` element with
   ▶ Veloce / ▶ Lenta & scandita), above the `annotated-passage` breakdown — so the
   learner hears the whole passage before dissecting it. This is a generator-emitted
   lesson element (NOT inside the annotated-passage widget).
2. The lesson **🎧 player panel** surfaces both in a "La frase" group (skeleton
   `language-lesson-skeleton.html`).

## Pimsleur format (drill season)

Request: "Pimsleur lessons on <topic>" or `/chiron-language-pimsleur <topic>`. Optional: how many lessons, and a
SOURCE to ground in (a study pack, a PDF's text) — pass it as `CH_SOURCE`. Run the chain:

```bash
cd ~/Documents/code/chiron/skill/chains/2026-10-11_chiron-pimsleur-lesson-chain
cred checkout ollama-cloud --exec "cred checkout gemini --exec 'CH_TOPIC=\"<topic>\" CH_STAGE=all python3 run.py'"
#   CH_LESSONS=4  CH_DOMAIN=medical-italian  CH_SOURCE=~/path/to/pack  CH_STAGE=plan,author,card|bake|listen|export
#   CHIRON_PIMSLEUR_ENGINE=modal  (audio on the chiron-bake Modal lane; ~3 min GPU per lesson)
#   CH_STAGE=report  (re-price a finished season: Modal's last hour keeps accruing after the run)
```

`CH_FORMAT=exam` makes an EXAM season (Ordine commission rehearsal): each lesson teaches 3-5 key phrases, then
2-3 `exam` items — Lucrezia ASKS the commission's question in Italian (`q`), the narrator gives English guidance
on what a good answer contains (`en`), the learner hears a model answer (`it`) and later answers it himself;
recalls re-ask in Italian. Anki cards: front = the Italian question + guidance, back = the model answer.
The reviewer also checks FACTS (doses, laws, Codice articles) against `CH_SOURCE`.

Read-along: every Pimsleur lesson inlines `shell/pimsleur-readalong.js` (via `upgrade_player_pimsleur.py`): while
the drill plays, a panel shows the line being spoken (EN / IT / ESAMINATORE) and the learner's turns ("Tocca a te",
"Ripeti", free-talk countdown), from `audio/pimsleur.timeline.js`. Works offline (phone app, file://) and served.
The tutor is injected only when the lesson is served by the Chiron app (`:8911/lessons/<slug>/lesson.html`).

Every run that bakes or listens appends itself to `chiron-pimsleur-<topic>.run-report.md` (+ `.json`):
time per stage, Modal $ (billing report), Gemini $ (listen tokens × the llm-snitch price table), Ollama
tokens. Reruns add a run, never overwrite; anything it can't price makes the total read "at least $X".

What it makes: one lesson dir per lesson, `~/Documents/generated/chiron-pimsleur-<topic>-NN-<slug>/`, each with
- `pimsleur.json` — the ITEM BANK, the single source for every surface below (schema: `scripts/pimsleur_drill.py`)
- `lesson.html` — a SHORT read card (pattern table · the lesson's phrases · one pearl · Match Madness · SR deck)
- `audio/pimsleur.mp3` — the drill, FIRST in the lesson player ("🎧 Pimsleur drill"; mobile ⛶ full-screen)
- Library: tagged Format = Pimsleur (🎧 chip + filter); Anki: `Chiron::Pimsleur::<album>` notes with the same clips
  (`scripts/pimsleur_to_anki.py`, needs Anki open on the MacBook); Match Madness: in every read card, and the phone app's `ordine` flavour via `match-madness/ingest/pimsleur.mjs` (Ordine-only).

The method (anticipation, back-chaining, graduated recall, recycled review, talk-about-it) is DETERMINISTIC in
`scripts/pimsleur_drill.py`; models only author items (P1, reviewed by a second model family) and the card (P3).
Before telling the user a season is done: every lesson's `pimsleur.timeline.json` qc shows 0 failing, and
`audio/pimsleur.listen.md` ends `VERDICT: PASS` (or its notes were read and acted on). A FIX made only of
timestamped clip-glitch complaints is re-measured automatically (strict ASR + fade-out, `pimsleur_drill.py recheck`)
and becomes `PASS (re-checked …)` only when every flagged clip is clean — read those measurements too.
Older built lessons need `scripts/upgrade_player_pimsleur.py <lesson.html>` before a drill shows in their player.

## Source-audio lessons (a video's own voice, cut into clips)

For a source that already speaks the language (a YouTube drill, a listening story): the lesson's audio IS that
recording. Nothing the source says is re-synthesized; the narrator voice speaks only the overview and the drill's
Italian framing lines.

    python3 scripts/anki_link.py words.json anki.json          # read-only: which words already have an Anki note
    python3 scripts/build_source_lesson.py spec.json           # clips, play-through, drill, read card, cards.json

- **Spec** (schema in `build_source_lesson.py`): entries with Italian/English/example text and `clips` as source
  seconds, plus optional `segments` (every spoken line, so the play-through highlight follows the whole entry).
- **Play-through pane** (`shell/playthrough.js`, `#chiron-playthrough`): the source plays straight through; the
  entry or line being spoken, its English and the example sit on top; "Senza inglese" hides the English; a click on
  any row seeks. Data in `audio/playthrough.timeline.js`.
- **Drill:** `pimsleur.json` with `"source_audio": true` and `item.audio = {it, en}` clip paths. Cue = the
  source's English clip after a tone, answer = the source's Italian clip (see `pimsleur_drill.py`).
- **Anki:** a word counts as already covered only when a note field IS the word (an article allowed); a sentence
  containing it does not. Covered words are linked, never duplicated; only the rest become SR cards.

## Continue on the phone (hand-off with Match Madness)

"📱 Continua sul telefono" (`shell/handoff.js`) pins the reading position in the hub slot `now-studying`. On a
lesson with Match Madness it also builds that lesson's collection (`POST /api/collections/from-lesson`) and puts
`mm = {id, name, count}` in the pin. The phone app's Library banner (`chiron-tauri/mobile/handoff.js`) then pulses
— "🎮 Match Madness pronto · N coppie" — and **▶ Gioca** opens `matchmadness://raccolta?id=…`; **Lezione**
reopens the lesson. Tests: `tests/handoff-mm.test.mjs`.

## Library tags (several per lesson)

A lesson can carry any number of tags: `chiron.json` → `"labels": ["Ordine exam", …]`. The Library shows
them as coloured chips on the card and as the first filter pills ("Tags"; clicking several shows a lesson
that has ANY of them). `Pimsleur` is never stamped: the builder derives it from the lesson's audio.
Per-tag colour and icon live in `library/library.yaml` → `facets.tags.styles`; `highlight: true` boxes the
whole card in that colour (Ordine exam, Verb foundation); `toggle: true` adds a sidebar **Focus** switch
that narrows the whole Library to that tag (like the SSM switch; remembered across reloads).

    python3 scripts/lesson_tags.py add "Ordine exam" '<lesson-dir-or-glob>'…   # rebuilds the Library
    python3 scripts/lesson_tags.py rm  "Ordine exam" <lesson>…
    python3 scripts/lesson_tags.py ls

The Pimsleur chain stamps `CH_LABELS="tag1,tag2"` on every lesson of a season. `CH_FORMAT=exam`
defaults to `Ordine exam`.

## Verbal Check (listen, write, say it back)

`http://localhost:8911/verbal-check` (alias `/dettato`). Two sources, one page:
- **A real recording** (a classmate's WhatsApp voice note, any clip) cut into 2-7 s lines: `?l=<slug>`.
- **An Anki deck's listening cards** (any card with audio + Italian text, due first): `?deck=<deck>&n=15`.

Per line: replay the clip (▶) or a slowed copy (🐢) as often as needed, then write what you hear in ONE input box:
type it, or write it in a notebook and tap the 📷 inside the box (gemma4 vision copies it verbatim, mistakes kept; an
unnumbered photo fills the current line, a page of numbered lines fills them all). "Fatto: giudicami" runs a
deterministic word check (accent slips count half) and one Lucrezia call (`think:false`, mock-oral examiner chain)
that explains each miss by its SOUND; her grammar and words collect in a shared Riferimento.

**Replays are evidence.** Normal and slowed plays are counted per line; a slowed replay weighs 1.5. Difficulty =
score + listens (right after 1-2 listens = facile, right only after ten = difficile). Lucrezia sees the counts, the
Riferimento tab ranks "le righe più difficili" across attempts, and for **Anki cards the review is written back to
Anki** with ease from score AND listens (Easy / Good / Hard / Again), verified by reps like every Chiron review.
"Ripeti a voce" records each line and checks it with whisper (mic needs `localhost` or HTTPS).

**Making lessons** — one CLI on PATH (`~/.local/bin/verbal-check` → `scripts/verbal_check.py`), and the app's home page
runs the same code ("Note vocali da preparare" → **Crea lezione** / **Crea tutte**; `GET /api/dettato/pending`,
`POST /api/dettato/build {phone_file}|{all:true}`, `GET /api/dettato/build` for job status, one build at a time):

    verbal-check sync [--no-chat]      # chat pull + voice-note pull/pair/transcribe + a lesson per new note
    verbal-check pending | list        # what still needs a lesson | what is built (tries, best score)
    verbal-check build <audio> --title "Marti: …" [--from "<who>"] [--context "<one line>"] [--slug <kebab>]

Every command takes `--json`. Voice-note lessons get the slug `wa-<day>-<HHMM>-<sender>-<waNNNN>` and record their
`origin` (the phone file), so a note is never built twice. The `verbal-check` skill (linked into pi, omp, codex,
opencode, dsh) points any harness at this CLI.

Output `~/Documents/generated/chiron-dettato/<slug>/` (dettato.json, audio/NN.mp3 + NN-slow.mp3, attempts/); Anki
sessions keep attempts in `chiron-dettato/anki/<deck>/attempts/`. Lines marked `uncertain` are where whisper large and
turbo disagreed; the judge is told so. Class voice notes come from `wa-voice-sync` (class-whatsapp skill).
Code: `server/dettato.py`, `shell/dettato.html`, tests `tests/dettato_test.py`.

## Mock oral (OMCeO Italian test)

`http://localhost:8911/oral` on the computer (the mic needs `localhost`, a secure context). Lucrezia is the
examiner: she asks the exam questions of the exam Pimsleur seasons (every `kind: exam` item, the
presentation first, then one per lesson, or all 15), you answer by mic, and she reacts aloud. She never
corrects aloud; she may ask ONE follow-up per question. The corrections are written: after each
answer, or only at the end (exam mode).

- Voice: OmniVoice on the Mac, `lucrezia_italian`, **16 steps** (4 s a line, vs 11 s at the drills' 48),
  cached in `server/state/oral-tts/`. The next question is fetched while you answer.
- Hearing: whisper on the Mac (`turbo`, Italian forced). It keeps agreement errors (*il paziente devono*)
  but can smooth word endings (*tre anno* → *tre anni*), so the page says some errors can slip through.
- Examiner: `gemma4:31b` (the tutor's default) or `deepseek-flash@latest` on Ollama Cloud, `think:false`
  (verified: 0 reasoning, about 2 s). GLM is not offered: it reasons inside `content` despite the flag.
- Sessions save to `~/Documents/generated/chiron-mock-oral/<stamp>.{json,md}` with the token usage.
- Debug: `GET /api/oral/status` (reachability + the last errors). Code: `server/mock_oral.py`,
  `shell/mock-oral.html`, tests `tests/mock_oral_test.py`.

## Mode A vs Mode B

- **Mode A — Course-style.** Multi-chapter scroll-snap lesson, Coursera-feel.
- **Mode B — Case-study-style.** 3-act lecture (Evidence → 2 Lectures → Synthesis).

When neither is forced, the heuristic in `lib/mode-heuristic.ts` decides:
`< 2000 words → Mode B`, `≥ 2000 → Mode A`. Chiron displays the inferred mode
+ one-line reason before generation. The user may override mid-conversation
with "mode a" or "mode b".

## 5-stage pipeline

1. **Ingest** — per-source-type adapter normalizes raw input to `Brief`.
2. **Brief** — Stage-1 prompt enriches the `Brief` with domain metadata.
3. **Syllabus** — Stage-2 prompt fills `ChapterSyllabus[]` schema slots.
4. **Validate** — Zod + concept-DAG + rubric. Up to 3 retries on failure.
5. **Build + Assemble** — Stage-4 prompts populate widgets, Stage-5 inlines
   vendored libs and writes `lesson.html` + `.chiron-state.db`.

Per Q8, every text-LLM call is performed by the parent Claude Code agent
running this skill — there is no in-tree SDK call. Image/video extraction routes
through `mcp__gemini-mcp__interpret_image` / `mcp__gemini-mcp__watch_video`;
audio is transcribed locally by the Atelier whisper sidecar (no LLM/MCP).

## MCP toolset (FR-036)

| Tool | Purpose |
|---|---|
| `mcp__gemini-mcp__interpret_image` | Vision extraction for scanned PDFs, images, image folders, phone captures |
| `mcp__gemini-mcp__watch_video` | Video / YouTube extraction — transcript + visual analysis (G5) |
| `mcp__gemini-mcp__gemini_research` | Quick grounded supplementary research |
| `mcp__gemini-mcp__start_deep_research` | Deep research — **user opt-in only**, ≤ 1 / lesson (FR-029) |
| `mcp__gemini-mcp__check_research_status` | Poll deep-research task |
| `mcp__gemini-mcp__get_research_results` | Retrieve completed deep-research |
| `mcp__gemini-mcp__save_research_to_markdown` | Save research output into `<lesson-output-dir>/research/` |
| `mcp__gemini-mcp__ask_gemini` | Generic second opinion |
| `mcp__gemini-mcp__gemini_brainstorm` | Divergent options for lesson plan alternatives |
| `mcp__gemini-mcp__gemini_debug` | Diagnose pipeline failures |
| `mcp__gemini-mcp__gemini_code_review` | Code-domain lesson code review pass |

Other MCP servers (e.g. `mcp__context7-mcp__query-docs`) are also fair game
when a lesson needs them.

## Output

Each generated lesson is a self-contained directory:

```
<lesson-output-dir>/
  lesson.html          # single-file site, no build step
  .chiron-state.db     # SQLite — quiz attempts, mastery, SR cards, bookmarks
  brief.json           # Stage 1 sidecar for reproducibility
  syllabus.json        # Stage 2 sidecar
  source/              # copied source files (FR-030)
  audio/               # TTS audio for language lessons
  research/            # deep-research markdown (only when opted in)
```

## Validation

The 4 golden inputs in `tests/golden-inputs/` exercise both entry styles —
at least one natural-language trigger and one slash-command across the rig.
