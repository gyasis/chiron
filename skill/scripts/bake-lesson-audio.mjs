#!/usr/bin/env node
/**
 * bake-lesson-audio.mjs — chiron lesson audio orchestrator
 *
 * Parses a generated lesson.html, extracts ALL audio-bake-able artifacts
 * from on-page anchors, enforces the dialogue voicing rule (persona-a only;
 * persona-b / data-learner turns are NEVER voiced), and calls bakeAudio.
 *
 * Usage:
 *   node skill/scripts/bake-lesson-audio.mjs <lesson-dir> [options]
 *
 * Options:
 *   --persona <id>     Override active persona (default: activePersonaFor('language-it'))
 *   --domain <domain>  Lesson domain for voice routing: language-it | medicine | code |
 *                      concepts | research-paper (default: 'language-it')
 *   --no-stories       Skip story-verbatim and story-description artifacts
 *   --no-dialogues     Skip dialogue artifacts
 *   --no-passage       Skip the annotated-passage whole-passage listen (passage-fast/passage-slow)
 *   --no-qc            Disable Gemini audio QC (default: on when GEMINI_API_KEY/GOOGLE_API_KEY set)
 *   --dry-run          Parse + print the artifact plan; do NOT call bakeAudio
 *   --allow-partial    Exit 0 even when clips are missing (default: strict, exit 2)
 *
 * Exit codes: 0 complete · 1 precondition failure · 2 clips missing · 3 TTS lock
 * timeout. Writes audio/bake-status.json (current), audio/bake-report.json
 * (append-only history) and, when clips are missing, audio/incomplete.json.
 *
 * Env: CH_BAKE_LOCK_WAIT (seconds to queue, default 1800) · CH_BAKE_LOCK_PATH ·
 *      CH_OMNIVOICE_URL (TTS host override) · CH_BAKE_ENGINE=modal.
 */

import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

// ---------------------------------------------------------------------------
// Resolved import paths (from skill/scripts/ → ../dist/lib/)
// ---------------------------------------------------------------------------
const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const DIST_LIB = path.resolve(__dirname, '..', 'dist', 'lib');

const { initDb } = await import(path.join(DIST_LIB, 'sqlite-init.js'));
const { bakeAudio } = await import(path.join(DIST_LIB, 'audio-bake.js'));
const { resolveLecture } = await import(path.join(DIST_LIB, 'schemas', 'lecture-script.js'));
const { loadPersona, activePersonaFor } = await import(path.join(DIST_LIB, 'persona.js'));

// ---------------------------------------------------------------------------
// CLI arg parse
// ---------------------------------------------------------------------------
const argv = process.argv.slice(2);
if (argv.length === 0 || argv[0] === '--help') {
  process.stderr.write(
    'Usage: node skill/scripts/bake-lesson-audio.mjs <lesson-dir> [--persona <id>] [--no-stories] [--no-dialogues] [--dry-run]\n'
  );
  process.exit(1);
}

const lessonDir = path.resolve(argv[0]);
let personaIdArg = null;
let domainArg = null;
let skipStories = false;
let skipDialogues = false;
let skipPassage = false;
let dryRun = false;
let noQc = false;
let onlyKinds = null;   // --only summary,shortened : bake just these artifact kinds
let learnerVoice = null; // --learner-voice it_giuseppe : VOICE the learner's dialogue turns with this voice instead of skipping them
let allowPartial = false; // --allow-partial : exit 0 even when clips are missing (opt-in; default is strict)

for (let i = 1; i < argv.length; i++) {
  if (argv[i] === '--persona' && argv[i + 1]) { personaIdArg = argv[++i]; continue; }
  if (argv[i] === '--domain' && argv[i + 1]) { domainArg = argv[++i]; continue; }
  if (argv[i] === '--no-stories') { skipStories = true; continue; }
  if (argv[i] === '--no-dialogues') { skipDialogues = true; continue; }
  if (argv[i] === '--no-passage') { skipPassage = true; continue; }
  if (argv[i] === '--no-qc') { noQc = true; continue; }
  if (argv[i] === '--only' && argv[i + 1]) { onlyKinds = new Set(argv[++i].split(',')); continue; }
  if (argv[i] === '--learner-voice' && argv[i + 1]) { learnerVoice = argv[++i]; continue; }
  if (argv[i] === '--dry-run') { dryRun = true; continue; }
  if (argv[i] === '--allow-partial') { allowPartial = true; continue; }
}

if (!fs.existsSync(lessonDir)) {
  process.stderr.write(`bake-lesson-audio: lesson dir not found: ${lessonDir}\n`);
  process.exit(1);
}

const courseId = path.basename(lessonDir);
const lessonHtml = path.join(lessonDir, 'lesson.html');
if (!fs.existsSync(lessonHtml)) {
  process.stderr.write(`bake-lesson-audio: lesson.html not found in ${lessonDir}\n`);
  process.exit(1);
}

// ---------------------------------------------------------------------------
// Step 1 — Resolve persona + voice refs
// ---------------------------------------------------------------------------
const VOICES_REGISTRY = path.join(os.homedir(), '.chiron', 'voices.json');
if (!fs.existsSync(VOICES_REGISTRY)) {
  process.stderr.write(`bake-lesson-audio: voices registry not found: ${VOICES_REGISTRY}\n`);
  process.exit(1);
}
const voiceRegistry = JSON.parse(fs.readFileSync(VOICES_REGISTRY, 'utf8'));

/** domain drives both activePersonaFor lookup and resolveLecture voice routing */
const domain = domainArg ?? 'language-it';
const personaId = personaIdArg ?? activePersonaFor(domain) ?? 'lucrezia';
const persona = loadPersona(personaId);
if (!persona) {
  process.stderr.write(`bake-lesson-audio: could not load persona '${personaId}'\n`);
  process.exit(1);
}

// Build the voices map bakeAudio needs: { [voice-id]: { refAudio, refText } }
const voices = {};
for (const voiceId of Object.values(persona.voices)) {
  if (!voiceId) continue;
  if (!voiceRegistry[voiceId]) {
    process.stderr.write(`bake-lesson-audio: WARNING — no registry entry for voice '${voiceId}' (persona '${personaId}')\n`);
    continue;
  }
  voices[voiceId] = voiceRegistry[voiceId];
}
/* --learner-voice: Gyasi, 2026-10-18 — "voice my lines, but with one of the male Italian personas". Opt-in per bake;
   without it the domain rule stands (learner turns are not voiced). */
if (learnerVoice) {
  if (!voiceRegistry[learnerVoice]) { process.stderr.write(`bake-lesson-audio: --learner-voice '${learnerVoice}' is not in the voice registry\n`); process.exit(1); }
  voices[learnerVoice] = voiceRegistry[learnerVoice];
}

// Learner name for the name-merge pass (Fix 3) — env first (set by the chain), else
// the persona frontmatter. Empty ⇒ the merge pass is a no-op (safe, general).
const learnerName = (process.env.CH_LEARNER || persona.learnerName || '').trim();

process.stderr.write(`[bake-lesson-audio] persona=${personaId}  domain=${domain}  voices=${Object.keys(voices).join(', ')}  learner=${learnerName || '(none)'}\n`);

// ---------------------------------------------------------------------------
// Step 2 — Parse lesson.html
// ---------------------------------------------------------------------------
const html = fs.readFileSync(lessonHtml, 'utf8');

// Helper: strip ALL HTML tags from a string; also collapse whitespace.
function stripTags(s) {
  return s.replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').trim();
}

// Helper: extract attribute value from an opening tag string.
function attr(tagStr, name) {
  const m = new RegExp(`\\b${name}="([^"]*)"`, 'i').exec(tagStr);
  return m ? m[1] : null;
}

// Regex to match an opening tag with a given ID prefix and capture: id, full-tag, inner content.
// We need to handle multi-line inner content, so we search for the opening tag then grab
// everything up to the matching closing tag.

/**
 * Extract all elements whose id matches the given prefix pattern.
 * Returns array of { id, tag, inner, dataEn? }
 * Works for both <td id="vocab-…">…</td> and <p id="…">…</p> and <div id="…">…</div>
 */
function findElementsById(htmlStr, idPattern) {
  const results = [];
  // Match any opening tag that has an id= attribute matching the pattern.
  // We'll detect the tag name and then find its paired closing tag.
  const openTagRe = /<(\w+)\s[^>]*\bid="([^"]*)"[^>]*>/gi;
  let m;
  while ((m = openTagRe.exec(htmlStr)) !== null) {
    const tagName = m[1].toLowerCase();
    const idVal = m[2];
    if (!idPattern.test(idVal)) continue;
    const tagStr = m[0];
    const start = m.index + m[0].length;
    // Find matching close tag (simple depth-count; handles nesting of same tag)
    const closeTag = `</${tagName}>`;
    const openTag = `<${tagName}`;
    let depth = 1;
    let pos = start;
    while (depth > 0 && pos < htmlStr.length) {
      const nextOpen = htmlStr.indexOf(openTag, pos);
      const nextClose = htmlStr.indexOf(closeTag, pos);
      if (nextClose === -1) break;
      if (nextOpen !== -1 && nextOpen < nextClose) {
        depth++;
        pos = nextOpen + openTag.length;
      } else {
        depth--;
        if (depth === 0) {
          const inner = htmlStr.slice(start, nextClose);
          const dataEn = attr(tagStr, 'data-en') ?? undefined;
          results.push({ id: idVal, tagName, inner, dataEn });
        }
        pos = nextClose + closeTag.length;
      }
    }
  }
  return results;
}

// Sentence-split for story segments
function splitSentences(text) {
  return text.split(/(?<=[.!?…])\s+/).map(s => s.trim()).filter(Boolean);
}

// Strip «» guillemets from dialogue text
function stripGuillemets(s) {
  return s.replace(/[«»]/g, '').trim();
}

// ---------------------------------------------------------------------------
// 2a — Inline phrases: vocab-, instr-, q-, dx- elements with an id
// ---------------------------------------------------------------------------
const phraseArtifacts = [];
const phraseElements = findElementsById(html, /^(vocab|instr|q|dx)-/);
for (const el of phraseElements) {
  const text = stripTags(el.inner);
  if (!text) continue;
  phraseArtifacts.push({
    kind: 'phrase',
    sectionId: el.id,
    segments: [{ lang: 'it', text, gapAfter: 'sentence' }],
  });
}

// ---------------------------------------------------------------------------
// 2b — Grammar pearls: pearl- elements
// ---------------------------------------------------------------------------
const pearlArtifacts = [];
const pearlElements = findElementsById(html, /^pearl-/);
for (const el of pearlElements) {
  // Strip tags from inner content (reads the Italian rule text; data-en is the English gloss — ignored for audio)
  const text = stripTags(el.inner);
  if (!text) continue;
  pearlArtifacts.push({
    kind: 'grammar-pearl',
    sectionId: el.id,
    segments: [{ lang: 'it', text, gapAfter: 'sentence' }],
  });
}

// ---------------------------------------------------------------------------
// 2c — Stories and story-descriptions
// ---------------------------------------------------------------------------
const storyArtifacts = [];
if (!skipStories) {
  // story-verbatim: id="story-*" → Italian text split into sentences
  const storyElements = findElementsById(html, /^story-/);
  for (const el of storyElements) {
    const text = stripTags(el.inner);
    if (!text) continue;
    const sentences = splitSentences(text);
    storyArtifacts.push({
      kind: 'story-verbatim',
      sectionId: el.id,
      segments: sentences.map(s => ({ lang: 'it', text: s, gapAfter: 'sentence' })),
    });
  }

  // story-description: id="storydesc-*" → English text
  const storyDescElements = findElementsById(html, /^storydesc-/);
  for (const el of storyDescElements) {
    const text = stripTags(el.inner);
    if (!text) continue;
    storyArtifacts.push({
      kind: 'story-description',
      sectionId: el.id,
      segments: [{ lang: 'en', text }],
    });
  }
}

// ---------------------------------------------------------------------------
// 2d — Dialogues: enforce the dialogue voicing rule
//
// RULE: include ONLY turns whose class contains "persona-a".
//       SKIP any turn with class "persona-b" OR attribute data-learner="true".
//       Segments are pre-resolved (voice + gapAfterMs + pitchSemitones) so
//       they bypass resolveLecture.
// ---------------------------------------------------------------------------
const dialogueArtifacts = [];
let totalVoiced = 0;
let totalSkipped = 0;

if (!skipDialogues) {
  // Find all top-level dialogue containers: <div id="dlg-...">
  const dlgElements = findElementsById(html, /^dlg-/);

  for (const dlg of dlgElements) {
    const dlgId = dlg.id;
    const inner = dlg.inner;
    let voiced = 0;
    let skipped = 0, learnerVoiced = 0;
    const segments = [];

    // Find each turn div within the dialogue inner HTML
    const turnRe = /<div\s([^>]*)>/gi;
    let tm;
    while ((tm = turnRe.exec(inner)) !== null) {
      const turnAttrs = tm[1];
      const turnClassM = /\bclass="([^"]*)"/.exec(turnAttrs);
      const turnClass = turnClassM ? turnClassM[1] : '';
      const hasDataLearner = /\bdata-learner="true"/.test(turnAttrs);

      const isPersonaA = /\bpersona-a\b/.test(turnClass);
      const isPersonaB = /\bpersona-b\b/.test(turnClass);

      if (!isPersonaA && !isPersonaB && !hasDataLearner) continue; // not a turn div

      const isLearner = !isPersonaA || isPersonaB || hasDataLearner;
      if (isLearner && !learnerVoice) {
        // Learner turn — count and skip
        skipped++;
        continue;
      }

      // persona-a turn: extract the <span class="it">...</span>
      const turnStart = tm.index + tm[0].length;
      // Find the closing </div> for this turn (depth-aware)
      let depth = 1;
      let pos = turnStart;
      let turnInner = '';
      while (depth > 0 && pos < inner.length) {
        const nextOpen = inner.indexOf('<div', pos);
        const nextClose = inner.indexOf('</div>', pos);
        if (nextClose === -1) break;
        if (nextOpen !== -1 && nextOpen < nextClose) {
          depth++;
          pos = nextOpen + 4;
        } else {
          depth--;
          if (depth === 0) {
            turnInner = inner.slice(turnStart, nextClose);
          }
          pos = nextClose + 6;
        }
      }

      // Extract <span class="it">...</span>
      const itSpanM = /<span\s[^>]*\bclass="[^"]*\bit\b[^"]*"[^>]*>([\s\S]*?)<\/span>/.exec(turnInner);
      if (!itSpanM) continue;
      const rawText = stripTags(itSpanM[1]);
      const text = stripGuillemets(rawText);
      if (!text) continue;

      segments.push({
        lang: 'it',
        text,
        voice: isLearner ? learnerVoice : persona.voices.it,
        gapAfterMs: 1700,
        pitchSemitones: 0,
      });
      voiced++;
      if (isLearner) learnerVoiced++;
    }

    if (segments.length === 0) {
      process.stderr.write(`[bake-lesson-audio] dlg ${dlgId}: no persona-a turns found — skipping\n`);
      continue;
    }

    // Last segment gets 0 gap
    segments[segments.length - 1].gapAfterMs = 0;

    process.stderr.write(`[bake-lesson-audio] dlg ${dlgId}: voiced=${voiced} skipped(learner)=${skipped}${learnerVoice ? ` learner-voiced(${learnerVoice})=${learnerVoiced}` : ''}\n`);
    totalVoiced += voiced;
    totalSkipped += skipped;

    dialogueArtifacts.push({
      kind: 'dialogue',
      sectionId: dlgId,
      // Pre-resolved: bypass resolveLecture
      _preResolved: true,
      segments,
      _voiced: voiced,
      _skipped: skipped,
    });
  }
}

// ---------------------------------------------------------------------------
// 2e — Optional lecture scripts from audio-scripts.json
// ---------------------------------------------------------------------------
const lectureArtifacts = [];
const audioScriptsPath = path.join(lessonDir, 'audio-scripts.json');
if (fs.existsSync(audioScriptsPath)) {
  try {
    const as = JSON.parse(fs.readFileSync(audioScriptsPath, 'utf8'));
    if (as.summary) lectureArtifacts.push({ kind: 'summary', segments: as.summary });
    if (as.shortened) lectureArtifacts.push({ kind: 'shortened', segments: as.shortened });
    if (as.sections) {
      for (const [sectionId, val] of Object.entries(as.sections)) {
        // Back-compat: a section value is EITHER the segments[] array (→ OmniVoice,
        // unchanged) OR an object { segments, engine, speaker, speed, emotion, fallback }.
        if (Array.isArray(val)) {
          lectureArtifacts.push({ kind: 'section', sectionId, segments: val });
        } else if (val && typeof val === 'object' && Array.isArray(val.segments)) {
          const art = { kind: 'section', sectionId, segments: val.segments };
          if (val.engine) art.engine = val.engine;
          if (val.speaker) art.speaker = val.speaker;
          if (val.speed !== undefined) art.speed = val.speed;
          if (val.emotion) art.emotion = val.emotion;
          if (val.fallback) art.fallback = val.fallback;
          lectureArtifacts.push(art);
        } else {
          process.stderr.write(`[bake-lesson-audio] WARNING: section '${sectionId}' has no segments — skipping\n`);
        }
      }
    }
  } catch (e) {
    process.stderr.write(`[bake-lesson-audio] WARNING: could not parse audio-scripts.json: ${e.message}\n`);
  }
} else {
  process.stderr.write(`[bake-lesson-audio] audio-scripts.json not found — skipping lecture artifacts\n`);
}

// ---------------------------------------------------------------------------
// 2f — Displayed intro/closing text (single-sourced by the assembler) for the
//      bake's deterministic audio-vs-DISPLAY divergence check (Fix 2). Keyed by
//      section id; only these sections are required to match the screen.
// ---------------------------------------------------------------------------
const displayedText = {};
const introPath = path.join(lessonDir, 'audio-intro.json');
if (fs.existsSync(introPath)) {
  try {
    const intro = JSON.parse(fs.readFileSync(introPath, 'utf8'));
    for (const [sid, blk] of Object.entries(intro)) {
      const t = [blk?.it, blk?.en].filter(Boolean).join(' ').trim();
      if (t) displayedText[sid] = t;
    }
    process.stderr.write(`[bake-lesson-audio] divergence-check sections (from audio-intro.json): ${Object.keys(displayedText).join(', ') || '(none)'}\n`);
  } catch (e) {
    process.stderr.write(`[bake-lesson-audio] WARNING: could not parse audio-intro.json: ${e.message}\n`);
  }
}

// ---------------------------------------------------------------------------
// 2g — Passage whole-reading (SSM/language-it `passage` sub-mode)
//
// A `passage` lesson (annotated-passage widget, no story-/dlg- anchors) has a
// `.passage-listen` widget in lesson.html with `data-src="audio/section/<name>.mp3"`
// buttons (typically passage-fast + passage-slow — see curricula/language-it-passage.json
// `passageReadings`). The passage TEXT lives in breakdown.json's `annotated-passage`
// widget(s) (`widgets[].sentences[].text`, idx-ordered) — NOT in the per-sentence
// audioId (that's unused metadata; the player only ever requests the two whole-
// passage clips). Emit one `kind:'section'` artifact per required clip name; the
// "slow" variant gets `speed:0.8` so audio-bake.ts applies its existing
// pitch-preserved atempo (the same mechanism used for the Dia slow-read fallback —
// see audio-bake.ts ~line 674, "language-it passage slow-reads use omni+atempo").
// ---------------------------------------------------------------------------
const passageArtifacts = [];
if (!skipPassage) {
  // Ground truth: which section clip names does the PAGE actually request?
  const requiredNames = new Set();
  const plBtnRe = /<button[^>]*\bclass="pl-btn"[^>]*\bdata-src="audio\/section\/([\w-]+)\.mp3"[^>]*>/gi;
  let pm;
  while ((pm = plBtnRe.exec(html)) !== null) requiredNames.add(pm[1]);

  if (requiredNames.size > 0) {
    const breakdownPath = path.join(lessonDir, 'breakdown.json');
    let passageSentences = [];
    if (fs.existsSync(breakdownPath)) {
      try {
        const bd = JSON.parse(fs.readFileSync(breakdownPath, 'utf8'));
        const apWidgets = (bd.widgets || []).filter((w) => w.type === 'annotated-passage');
        for (const w of apWidgets) {
          const sentences = [...(w.sentences || [])].sort((a, b) => (a.idx ?? 0) - (b.idx ?? 0));
          for (const s of sentences) {
            if (s.text) passageSentences.push(s.text);
          }
        }
      } catch (e) {
        process.stderr.write(`[bake-lesson-audio] WARNING: could not parse breakdown.json: ${e.message}\n`);
      }
    }

    if (passageSentences.length === 0) {
      process.stderr.write(`[bake-lesson-audio] passage-listen widget requests ${[...requiredNames].join(', ')} but no annotated-passage sentences found in breakdown.json — skipping\n`);
    } else {
      for (const name of requiredNames) {
        const segments = passageSentences.map((text) => ({ lang: 'it', text, gapAfter: 'sentence' }));
        const art = { kind: 'section', sectionId: name, segments };
        if (/slow/i.test(name)) art.speed = 0.8; // slow & enunciated — omni + pitch-preserved atempo
        passageArtifacts.push(art);
      }
      process.stderr.write(`[bake-lesson-audio] passage: ${passageSentences.length} sentence(s) → clips [${[...requiredNames].join(', ')}]\n`);
    }
  }
}

// ---------------------------------------------------------------------------
// Step 3 — Resolve and assemble artifacts
// ---------------------------------------------------------------------------

// Artifacts that go through resolveLecture (need lang/gapAfter resolved → voice/gapAfterMs)
const toResolve = [
  ...phraseArtifacts,
  ...pearlArtifacts,
  ...storyArtifacts,
  ...lectureArtifacts,
  ...passageArtifacts,
];

let resolvedArtifacts = [];
if (toResolve.length > 0) {
  resolvedArtifacts = resolveLecture({ artifacts: toResolve }, domain, learnerName);
}

// Dialogue artifacts are pre-resolved — strip the private bookkeeping fields before passing to bakeAudio
const preResolvedDialogues = dialogueArtifacts.map(({ _preResolved, _voiced, _skipped, ...rest }) => rest);

const allArtifacts = [...resolvedArtifacts, ...preResolvedDialogues].filter(a => !onlyKinds || onlyKinds.has(a.kind));

// ---------------------------------------------------------------------------
// One-pass collapse: merge adjacent SAME-VOICE segments into a single synth call.
// When every segment of an artifact resolves to one voice there is no voice-switch to splice across,
// and OmniVoice handles EN+IT code-switching in one pass (verified: full-section one-pass == spliced
// quality). This drops the splice + halves synth calls for single-voice personas (lucrezia, pauls-tutor)
// while multi-voice artifacts (patient/learner dialogues) keep their boundaries so each voice is synth'd
// separately. A char cap keeps a pathologically long section chunked (2-3 calls) instead of one giant synth.
const ONEPASS_MAX_CHARS = 1200;
// Dialogue keeps its per-turn structure (turn-taking pauses are meaningful); everything else is narration
// and reads better as one flowing pass (verified: full-section one-pass == spliced quality).
const NO_COLLAPSE_KINDS = new Set(['dialogue']);
function collapseSameVoice(segments) {
  if (!Array.isArray(segments) || segments.length <= 1) return segments;
  const out = [];
  for (const s of segments) {
    const prev = out[out.length - 1];
    if (prev && prev.voice === s.voice && (prev.text.length + (s.text?.length ?? 0) + 1) <= ONEPASS_MAX_CHARS) {
      prev.text = `${prev.text} ${s.text ?? ''}`.trim();
      if (s.gapAfterMs != null) prev.gapAfterMs = s.gapAfterMs;   // keep the LAST segment's trailing gap
      if (s.gapAfter != null) prev.gapAfter = s.gapAfter;
    } else {
      out.push({ ...s, text: (s.text ?? '').trim() });
    }
  }
  return out;
}
let _cFrom = 0, _cTo = 0;
for (const art of allArtifacts) {
  if (NO_COLLAPSE_KINDS.has(art.kind)) continue;   // dialogues keep turn boundaries (multi-voice OR meaningful pauses)
  const before = art.segments.length;
  art.segments = collapseSameVoice(art.segments);
  _cFrom += before; _cTo += art.segments.length;
}
if (_cTo < _cFrom) {
  process.stderr.write(`[bake-lesson-audio] one-pass collapse: ${_cFrom} segments → ${_cTo} synth calls (narration merged same-voice; dialogues kept per-turn)\n`);
}

// ---------------------------------------------------------------------------
// Dry-run: print plan and exit
// ---------------------------------------------------------------------------
if (dryRun) {
  process.stdout.write('\n=== bake-lesson-audio DRY RUN ===\n');
  process.stdout.write(`lesson-dir : ${lessonDir}\n`);
  process.stdout.write(`course-id  : ${courseId}\n`);
  process.stdout.write(`persona    : ${personaId}  domain: ${domain}  voices: ${Object.keys(voices).join(', ')}\n\n`);

  process.stdout.write('Artifacts to bake:\n');
  process.stdout.write('──────────────────────────────────────────────────────────\n');
  process.stdout.write(`${'kind'.padEnd(20)} ${'sectionId'.padEnd(30)} ${'segs'.padStart(4)}\n`);
  process.stdout.write('──────────────────────────────────────────────────────────\n');

  for (const art of allArtifacts) {
    process.stdout.write(`${art.kind.padEnd(20)} ${(art.sectionId ?? '(none)').padEnd(30)} ${String(art.segments.length).padStart(4)}\n`);
  }

  process.stdout.write('──────────────────────────────────────────────────────────\n');

  // Summary counts by kind
  const counts = {};
  for (const art of allArtifacts) {
    counts[art.kind] = (counts[art.kind] ?? 0) + 1;
  }
  process.stdout.write('\nSummary by kind:\n');
  for (const [kind, n] of Object.entries(counts)) {
    process.stdout.write(`  ${kind}: ${n}\n`);
  }
  process.stdout.write(`\nTotal artifacts: ${allArtifacts.length}\n`);

  // Dialogue detail
  if (dialogueArtifacts.length > 0) {
    process.stdout.write('\nDialogue voicing detail:\n');
    for (const dlg of dialogueArtifacts) {
      process.stdout.write(`  ${dlg.sectionId}: voiced=${dlg._voiced}  skipped(learner)=${dlg._skipped}\n`);
    }
    process.stdout.write(`  TOTAL voiced turns: ${totalVoiced}  skipped (data-learner): ${totalSkipped}\n`);
  }

  process.stdout.write('\n[dry-run] no bake performed.\n');
  process.exit(0);
}

// ---------------------------------------------------------------------------
// Step 3b — Serialize bakes on the shared TTS host
//
// Every lesson synthesizes through ONE OmniVoice service (the Mac sidecar by
// default; see lib/audio-bake.ts DEFAULT_OV). Two bakes in flight therefore
// compete for one engine, and the longest artifacts — the lecture and the
// dialogues — are the ones that burn their retries and fail. This lock makes a
// second bake WAIT rather than stampede. It is a local queue, not a distributed
// one: two different machines still share the sidecar.
//
// Env: CH_BAKE_LOCK_WAIT seconds to wait for the lock (default 1800).
//      CH_BAKE_LOCK_PATH to relocate the lock file (default ~/.chiron/bake.lock).
// ---------------------------------------------------------------------------
const LOCK_PATH = process.env.CH_BAKE_LOCK_PATH || path.join(os.homedir(), '.chiron', 'bake.lock');
const LOCK_STALE_MS = 3 * 60 * 60 * 1000;   // a lock older than 3h is debris, not a live bake

function pidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try { process.kill(pid, 0); return true; } catch (e) { return e.code === 'EPERM'; }
}

function releaseLock() {
  try {
    const held = JSON.parse(fs.readFileSync(LOCK_PATH, 'utf8'));
    if (held.pid === process.pid) fs.unlinkSync(LOCK_PATH);
  } catch { /* already gone, or not ours — leave it */ }
}

async function acquireLock() {
  fs.mkdirSync(path.dirname(LOCK_PATH), { recursive: true });
  const waitMs = (Number(process.env.CH_BAKE_LOCK_WAIT || 1800) || 1800) * 1000;
  const started = Date.now();
  let announced = false;
  for (;;) {
    try {
      const fd = fs.openSync(LOCK_PATH, 'wx');
      fs.writeSync(fd, JSON.stringify({
        pid: process.pid, host: os.hostname(), lessonDir, startedAt: new Date().toISOString(),
      }));
      fs.closeSync(fd);
      process.on('exit', releaseLock);
      for (const sig of ['SIGINT', 'SIGTERM', 'SIGHUP']) {
        process.on(sig, () => { releaseLock(); process.exit(130); });
      }
      return;
    } catch (e) {
      if (e.code !== 'EEXIST') throw e;
      let holder = null;
      try { holder = JSON.parse(fs.readFileSync(LOCK_PATH, 'utf8')); } catch { /* unreadable: treat as stale below */ }
      const age = Date.now() - Date.parse(holder?.startedAt || 0);
      const stale = !holder || !pidAlive(holder.pid) || age > LOCK_STALE_MS;
      if (stale) {
        process.stderr.write(`[bake-lesson-audio] removing stale TTS lock (pid ${holder?.pid ?? '?'}, ${Math.round(age / 60000)}m old)\n`);
        try { fs.unlinkSync(LOCK_PATH); } catch { /* raced with another waiter */ }
        continue;
      }
      if (Date.now() - started > waitMs) {
        const heldFor = age >= 60000 ? `${Math.round(age / 60000)}m` : `${Math.round(age / 1000)}s`;
        const waited = waitMs >= 60000 ? `${Math.round(waitMs / 60000)}m` : `${Math.round(waitMs / 1000)}s`;
        throw new Error(
          `TTS lock held by pid ${holder.pid} (${holder.lessonDir}) for ${heldFor} — ` +
          `gave up after ${waited}. Raise CH_BAKE_LOCK_WAIT or remove ${LOCK_PATH} if that bake is gone.`,
        );
      }
      if (!announced) {
        process.stderr.write(`[bake-lesson-audio] another bake holds the TTS lock (pid ${holder.pid}, ${holder.lessonDir}) — queueing\n`);
        announced = true;
      }
      await new Promise((r) => setTimeout(r, 2000));
    }
  }
}

try {
  await acquireLock();
} catch (e) {
  process.stderr.write(`bake-lesson-audio: ${e instanceof Error ? e.message : String(e)}\n`);
  process.exit(3);
}

// ---------------------------------------------------------------------------
// Step 4 — Bake
// ---------------------------------------------------------------------------
// Init the SQLite db (idempotent)
initDb(lessonDir).close();

// A section can use a voice that the persona does not declare.
// Example: an Italian section in a medicine lesson uses lucrezia_italian.
// Take such voices from the registry, so that the bake can find them.
for (const art of allArtifacts) {
  for (const seg of art.segments ?? []) {
    if (seg.voice && !voices[seg.voice] && voiceRegistry[seg.voice]) {
      voices[seg.voice] = voiceRegistry[seg.voice];
      process.stderr.write(`[bake-lesson-audio] voice '${seg.voice}' is not in persona '${personaId}' — using its registry entry\n`);
    }
  }
}

const results = await bakeAudio({
  lessonOutputDir: lessonDir,
  courseId,
  artifacts: allArtifacts,
  voices,
  displayedText,
  ...(noQc ? { qc: false } : {}),
  engine: process.env.CH_BAKE_ENGINE === 'modal' ? 'modal' : 'mac',
  modalSynthScript: fileURLToPath(new URL('../modal/modal_synth.py', import.meta.url)),
  // CH_OMNIVOICE_URL: point the bake at a different TTS host (or a dead port, to
  // prove the failure path). Unset → lib/audio-bake.ts uses its default sidecar.
  ...(process.env.CH_OMNIVOICE_URL ? { omnivoiceUrl: process.env.CH_OMNIVOICE_URL } : {}),
});

// ---------------------------------------------------------------------------
// Summary table
// ---------------------------------------------------------------------------
process.stdout.write('\n=== bake-lesson-audio RESULTS ===\n');
process.stdout.write('──────────────────────────────────────────────────────────\n');
process.stdout.write(`${'kind'.padEnd(20)} ${'sectionId'.padEnd(30)} ${'status'}\n`);
process.stdout.write('──────────────────────────────────────────────────────────\n');

let done = 0, reused = 0, failed = 0;
for (const r of results) {
  const sid = r.sectionId ?? '(none)';
  process.stdout.write(`${r.artifact.padEnd(20)} ${sid.padEnd(30)} ${r.status}\n`);
  if (r.status === 'done') done++;
  else if (r.status === 'reused') reused++;   // reused = already baked, not a failure
  else failed++;
}
process.stdout.write('──────────────────────────────────────────────────────────\n');
process.stdout.write(`Total: ${results.length}  baked: ${done}  reused: ${reused}  failed: ${failed}\n`);

// The library reads the clip count from chiron.json; keep it in step with what is now on disk.
// A lesson without a chiron.json gets one from lesson_manifest.py (title from the page, no domain), so the
// manifest has a single writer; every other key already stored is kept.
{
  const cjPath = path.join(lessonDir, 'chiron.json');
  if (!fs.existsSync(cjPath)) {
    const r = spawnSync('python3', [path.join(__dirname, 'lesson_manifest.py'), 'stamp', lessonDir], { encoding: 'utf8' });
    if (r.status !== 0) process.stderr.write(`WARNING: lesson_manifest.py stamp failed: ${(r.stderr || '').trim()}\n`);
    process.stderr.write(`WARNING: ${lessonDir} has no chiron.json: it has no domain or system. Run: python3 ${path.join(__dirname, 'lesson_manifest.py')} stamp ${lessonDir} --domain <domain> [--system <system>]\n`);
  }
  let cj = { format: 'chiron/1', entry: 'lesson.html' };
  try { cj = JSON.parse(fs.readFileSync(cjPath, 'utf8')); } catch { /* stamp unavailable: keep a minimal manifest */ }
  cj.audioClips = done + reused;
  const tmpPath = `${cjPath}.${process.pid}.tmp`;
  fs.writeFileSync(tmpPath, JSON.stringify(cj, null, 2));
  fs.renameSync(tmpPath, cjPath);
  process.stdout.write(`chiron.json audioClips=${cj.audioClips}\n`);
}

if (dialogueArtifacts.length > 0) {
  process.stdout.write(`\nDialogue turns: voiced=${totalVoiced}  skipped(learner)=${totalSkipped}\n`);
}

// QC summary
const qcChecked = results.filter(r => r.status === 'done').length;
const qcWithDefects = results.filter(r => r.qcDefects && r.qcDefects.length > 0).length;
const qcReportWritten = qcWithDefects > 0;
if (!noQc) {
  // The denominator is what the lesson ASKED FOR, not what survived: a run that
  // silently drops two clips must not read "0 defects".
  process.stdout.write(
    `\nQC: ${qcChecked}/${allArtifacts.length} clip(s) checked  ${qcWithDefects} with surviving defects` +
    `  re-baked: ${qcWithDefects > 0 ? qcWithDefects : 0}` +
    `  qc-report.json: ${qcReportWritten ? 'written' : 'empty (all clean)'}\n`
  );
}

// ---------------------------------------------------------------------------
// Step 6 — Completeness, durable run record, honest exit code
//
// A bake is "complete" only when every planned artifact has a clip ON DISK.
// manifest.json is the ground truth (writeManifest filters to files that exist),
// so compare against that rather than against the in-memory results.
// ---------------------------------------------------------------------------
const audioDir = path.join(lessonDir, 'audio');
let produced = [];
try {
  produced = JSON.parse(fs.readFileSync(path.join(audioDir, 'manifest.json'), 'utf8')).clips || [];
} catch { /* no manifest → everything is missing, reported below */ }

const keyOf = (kind, sectionId) => `${kind}\u0000${sectionId || ''}`;
const producedKeys = new Set(produced.map((c) => keyOf(c.artifact, c.sectionId)));
const missing = allArtifacts
  .filter((a) => !producedKeys.has(keyOf(a.kind, a.sectionId)))
  .map((a) => ({ artifact: a.kind, sectionId: a.sectionId ?? '' }));
// Anything that is not on disk counts: 'failed' (synth gave up) and 'pending'
// (engine unreachable, marked up-front) are both "no clip", and both carry an error.
const failedResults = results
  .filter((r) => r.status !== 'done' && r.status !== 'reused')
  .map((r) => ({ artifact: r.artifact, sectionId: r.sectionId ?? '', status: r.status, error: r.error ?? '' }));

const complete = missing.length === 0;
const stamp = new Date().toISOString();

// Always-current status: one small file the app, SIO and a human can all read.
fs.writeFileSync(
  path.join(audioDir, 'bake-status.json'),
  JSON.stringify({ complete, ts: stamp, planned: allArtifacts.length, produced: produced.length, missing, failures: failedResults }, null, 2),
);

// Append-only history, so a later recovery run never erases an earlier failure.
const reportPath = path.join(audioDir, 'bake-report.json');
let runs = [];
try { runs = JSON.parse(fs.readFileSync(reportPath, 'utf8')); } catch { /* first run, or a corrupt file we replace */ }
if (!Array.isArray(runs)) runs = [];
runs.push({
  ts: stamp,
  lessonDir,
  persona: personaId,
  planned: allArtifacts.length,
  baked: done,
  reused,
  failed,
  missing: missing.length,
  failures: failedResults,
});
fs.writeFileSync(reportPath, JSON.stringify(runs, null, 2));

if (!complete) {
  fs.writeFileSync(
    path.join(audioDir, 'incomplete.json'),
    JSON.stringify({ ts: stamp, missing, failures: failedResults }, null, 2),
  );
  process.stdout.write(
    `\nINCOMPLETE — ${missing.length} of ${allArtifacts.length} clip(s) missing:\n` +
    missing.map((m) => `  - ${m.artifact}${m.sectionId ? `/${m.sectionId}` : ''}` +
      (failedResults.find((f) => f.artifact === m.artifact && f.sectionId === m.sectionId)?.error
        ? `  → ${failedResults.find((f) => f.artifact === m.artifact && f.sectionId === m.sectionId).error.slice(0, 160)}`
        : '')).join('\n') +
    `\nRun details: ${path.join(audioDir, 'bake-report.json')}\n`,
  );
} else {
  // A clean run retires the marker, so a stale "incomplete" never reads as current.
  try { fs.unlinkSync(path.join(audioDir, 'incomplete.json')); } catch { /* nothing to retire */ }
}

if (!complete && !allowPartial) {
  process.stderr.write(
    `bake-lesson-audio: exiting 2 — ${missing.length} clip(s) missing (use --allow-partial to accept a partial bake)\n`,
  );
  process.exitCode = 2;
}
