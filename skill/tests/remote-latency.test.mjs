// The phone app on a slow link: fetchHeaders gives up only when no response headers arrive in time
// (a slow body is not cut off), and openLesson opens a fresh saved copy without waiting on the
// reachability probe, while a stale or unsaved lesson still streams.
// Run: node --test skill/tests/remote-latency.test.mjs   (functions cut from the real app.js, run under small fakes)
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const SRC = readFileSync(new URL('../chiron-tauri/mobile/app.js', import.meta.url), 'utf8');
const LIB = 'http://192.168.0.146:8911';

function cut(name) {   // the full text of `async function <name>(…) { … }`, found by brace matching
  const start = SRC.indexOf(`async function ${name}(`);
  assert.ok(start >= 0, name + ' not found in app.js');
  let i = SRC.indexOf('{', start), depth = 0;
  for (; i < SRC.length; i++) { if (SRC[i] === '{') depth++; else if (SRC[i] === '}' && --depth === 0) break; }
  return SRC.slice(start, i + 1);
}
function line(prefix) {   // a one-line top-level definition, e.g. `const isStale = …;`
  const l = SRC.split('\n').find(s => s.startsWith(prefix));
  assert.ok(l, prefix + ' not found in app.js');
  return l;
}

/* ---------- fetchHeaders ---------- */
function fetchHeadersWith(fakeFetch) {
  const ctx = { fetch: fakeFetch, AbortController, setTimeout, clearTimeout, Error, out: null };
  runInNewContext(cut('fetchHeaders') + '\nout = fetchHeaders;', ctx);
  return ctx.out;
}

test('fetchHeaders: no headers within the limit -> a clear timeout error', async () => {
  const fh = fetchHeadersWith((url, opts) => new Promise((_, rej) =>
    opts.signal.addEventListener('abort', () => rej(new DOMException('aborted', 'AbortError')))));
  await assert.rejects(fh(LIB + '/x', 50), /no answer in 0.05 s/);
});

test('fetchHeaders: headers arrive in time -> a slow body is not aborted', async () => {
  let signal;
  const fh = fetchHeadersWith((url, opts) => { signal = opts.signal;
    return Promise.resolve({ ok: true, json: () => new Promise(r => setTimeout(() => r({ lessons: [1] }), 120)) }); });
  const r = await fh(LIB + '/x', 50);
  assert.deepEqual(await r.json(), { lessons: [1] });   // the body took longer than the limit
  assert.equal(signal.aborted, false);
});

test('fetchHeaders: revalidates instead of busting the cache', async () => {
  let seen;
  const fh = fetchHeadersWith((url, opts) => { seen = { url, cache: opts.cache }; return Promise.resolve({ ok: true }); });
  await fh(LIB + '/library/library.index.json', 1000);
  assert.deepEqual(seen, { url: LIB + '/library/library.index.json', cache: 'no-cache' });
  assert.ok(!/Date\.now\(\)/.test(cut('loadLibrary')), 'loadLibrary still adds a cache-buster');
});

/* ---------- openLesson ---------- */
function openLessonEnv({ saved, lesson, dltime, up = true }) {
  const els = {}, frames = [], probes = [];
  const el = id => (els[id] ||= { style: {}, textContent: '', className: '', innerHTML: '' });
  const ctx = {
    LIB, isAndroid: true, OPEN_SLUG: null, console,
    LESSONS: lesson ? [lesson] : [], OFFLINE: saved ? { [saved]: { id: 'abc', entry: 'lesson.html' } } : {},
    DL_TIME: dltime || {},
    slugOf: id => id.replace(/\//g, '-'),
    libReachable: async () => { probes.push(1); return up; },
    document: { getElementById: el },
    localStorage: { getItem: () => null, setItem() {} },
    ChironNav: { loadFrame: (d, id, src) => frames.push(src) },
    setMode() {}, NAV: { open() {} }, window: {},
  };
  runInNewContext([line('const isStale = '), line('function offlineSrc('), line('function lessonSrc('),
    cut('openLesson')].join('\n'), ctx);
  return { ctx, frames, probes, els };
}

test('openLesson: a fresh saved copy opens from the phone and skips the probe', async () => {
  const l = { id: 'chiron-a', title: 'A', bundle: true, mtime: 100 };
  const { ctx, frames, probes, els } = openLessonEnv({ saved: 'chiron-a', lesson: l, dltime: { 'chiron-a': 200 } });
  await ctx.openLesson('chiron-a');
  assert.equal(probes.length, 0);
  assert.equal(frames[0], 'http://lesson.localhost/abc/lesson.html');
  assert.match(els['l-mode'].textContent, /offline/);
});

test('openLesson: a stale saved copy streams when the computer answers', async () => {
  const l = { id: 'chiron-a', title: 'A', bundle: true, mtime: 300 };
  const { ctx, frames, probes } = openLessonEnv({ saved: 'chiron-a', lesson: l, dltime: { 'chiron-a': 200 } });
  await ctx.openLesson('chiron-a');
  assert.equal(probes.length, 1);
  assert.equal(frames[0], LIB + '/lessons/chiron-a/lesson.html?inapp=1');
});

test('openLesson: a stale saved copy still opens when the computer is unreachable', async () => {
  const l = { id: 'chiron-a', title: 'A', bundle: true, mtime: 300 };
  const { ctx, frames } = openLessonEnv({ saved: 'chiron-a', lesson: l, dltime: { 'chiron-a': 200 }, up: false });
  await ctx.openLesson('chiron-a');
  assert.equal(frames[0], 'http://lesson.localhost/abc/lesson.html');
});

test('openLesson: an unsaved lesson streams', async () => {
  const l = { id: 'chiron-b', title: 'B', bundle: true, mtime: 300 };
  const { ctx, frames } = openLessonEnv({ lesson: l });
  await ctx.openLesson('chiron-b');
  assert.equal(frames[0], LIB + '/lessons/chiron-b/lesson.html?inapp=1');
});
