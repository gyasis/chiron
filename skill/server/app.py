#!/usr/bin/env python3
"""Chiron generate-server — the HTTP API that runs the lesson chains on this box and bakes
audio on the Mac/Atelier. The app (Wizard + Staging) talks to this; it wraps the chain
DISPATCHER (skill/chains/dispatch.py) so one endpoint covers every domain × depth.

Endpoints
  GET  /health                      liveness + chain inventory
  POST /generate                    {domain, subject, depth?, subject_type?, grounding?, images?, stage?, extra?}
                                     → {job_id, slug, depth, chain, status:queued}   (runs async)
  GET  /jobs                         all jobs, newest first
  GET  /jobs/{id}                    one job + derived phase + log tail (poll this for live status)
  POST /accept/{id}                  flip the lesson chiron.json status staged→published + rebuild catalog
  POST /regenerate/{id}  {note?}     re-run the job's chain (note appended to grounding)
  /lessons/**  /library/**           static: open a generated lesson / the faceted library

A generated lesson lands with chiron.json.status='staged' → it shows in the library's
"🟡 Needs Review" band until Accept publishes it. Run:  python3 app.py   (uvicorn :8911)
"""
import base64, json, os, re, signal, subprocess, sys, threading, time, urllib.request, uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

SKILL = Path(os.environ.get("CHIRON_SKILL", Path.home() / "Documents/code/chiron/skill"))
GEN = Path(os.environ.get("CHIRON_GEN", Path.home() / "Documents/generated"))
STATE = SKILL / "server" / "state"
STATE.mkdir(parents=True, exist_ok=True)
JOBS_FILE = STATE / "jobs.json"
PORT = int(os.environ.get("CHIRON_SERVER_PORT", "8911"))

sys.path.insert(0, str(SKILL / "chains"))
sys.path.insert(0, str(SKILL / "scripts"))
import lesson_manifest  # noqa: E402  the one writer of chiron.json
import dispatch  # noqa: E402  the single routing entry point
import chiron_models  # noqa: E402  live-catalog model resolver (aliases like glm@latest; heals retired names)
import ledger  # noqa: E402  prompt ledger: JSONL writer + Postgres loader

JOBS: dict = {}
import queue as _queuemod
_BAKE_Q: "_queuemod.Queue" = _queuemod.Queue()   # rebakes queue here; one worker bakes them one at a time
_GEN_Q: "_queuemod.Queue" = _queuemod.Queue()    # GENERATION queue — Chiron (the server) owns concurrency,
GEN_CONC = int(os.environ.get("CHIRON_GEN_CONC", "6") or 6)  # not the client. Clients push all; N workers drain.
# PARALLEL-PROVIDER SPREAD: round-robin each generation's PRIMARY across providers so a big batch doesn't
# hammer one into a 429. The default pool is deepseek-flash@latest alone. Each lesson keeps its fallback ladder
# (gemma4:31b cloud → deepseek-flash@latest → local/gemma4:12b) if its primary hiccups. NO GEMINI here (cost, 2026-07-27): gemini/gemini-flash-latest was the
# rung-2 primary → ~1/3 of a batch generated entirely on paid Gemini. Removed. Set CH_PRIMARY_ROTATION to
# re-add it deliberately, or to steer fully local (e.g. "local/gemma4:12b,glm@latest,deepseek-flash@latest").
# Pool entries stay as ALIASES (glm@latest) so they track the live catalog; the chains resolve them per call
# (chains/chiron_models.py). glm-5.1 + deepseek-v4-flash were retired 2026-09-25 while hard-coded here.
_PRIMARY_POOL = [m.strip() for m in os.environ.get(
    "CH_PRIMARY_ROTATION", "deepseek-flash@latest").split(",") if m.strip()]
_PRIMARY_I = [0]
# LOCAL option: `local/<model>` routes through the Atelier governor (Mac ollama, zero cloud tokens).
# Surfaced to the UI (a "🏠 Local" pill) so a batch can be steered fully local. Base+model via env
# (CH_LOCAL_BASE / CH_LOCAL_MODEL), set out-of-repo; the chains' model_for() resolves the base.
_LOCAL_MODEL = "local/" + os.environ.get("CH_LOCAL_MODEL", "qwen2.5:7b").strip()
_PRIMARY_LOCK = threading.Lock()
_SUBMIT_LOCK = threading.Lock()   # serialize /generate insert+recheck so concurrent identical requests can't twin (F6)
def _next_primary() -> str:
    with _PRIMARY_LOCK:
        m = _PRIMARY_POOL[_PRIMARY_I[0] % len(_PRIMARY_POOL)]; _PRIMARY_I[0] += 1; return m
_GEN_PAUSED = False   # when True, gen workers hold (finish in-flight, start nothing new); queue is preserved
_CANCELLED: set = set()   # slugs cancelled while still queued → the bake worker skips them when popped
LOCK = threading.Lock()

from concurrent.futures import ThreadPoolExecutor
_MODAL_CONC = int(os.environ.get("CHIRON_MODAL_CONC", "10") or 10)   # Modal row = 10 GPUs at a time; never exceed the account's concurrent-GPU quota
_MODAL_POOL = ThreadPoolExecutor(max_workers=_MODAL_CONC)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _save() -> None:
    with LOCK:
        payload = json.dumps(list(JOBS.values()), indent=2)
        # ATOMIC: write a temp file then os.replace() it in. A crash/kill leaves EITHER the old file OR
        # the new one — never a half-written/empty jobs.json. (A direct write_text() truncates first, so a
        # kill mid-write wiped the whole job tracker — the 2026-07-20 incident.)
        tmp = STATE / "jobs.json.tmp"
        tmp.write_text(payload)
        os.replace(str(tmp), str(JOBS_FILE))


def _load() -> None:
    if JOBS_FILE.exists():
        try:
            for j in json.loads(JOBS_FILE.read_text()):
                JOBS[j["id"]] = j
        except Exception:
            pass


# best-effort live phase, derived from the chain's own stdout markers (observability, not control)
_PHASE_MARKERS = [
    ("=== done", "ready"), ("bake", "baking"), ("[phase 5]", "baking"),
    ("assemble", "assembling"), ("[phase 3]", "assembling"),
    ("chapter", "writing"), ("[phase 2]", "writing"), ("content.json", "writing"),
    ("harrison", "grounding"), ("[phase 1]", "grounding"), ("plan", "planning"),
]


def _derive_phase(log: Path, status: str) -> str:
    # 'baking' is authoritative — don't let the OLD generation log (which ends '=== done')
    # override a live re-bake back to a stale 'ready'/'writing' phase.
    if status in ("ready", "published", "error", "queued", "baking"):
        return status
    if not log.exists():
        return status
    for line in reversed(log.read_text(errors="ignore").splitlines()[-40:]):
        l = line.lower()
        for m, ph in _PHASE_MARKERS:
            if m in l:
                return ph
    return status


def _ts(s: str):
    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _dur(j: dict):
    """Wall-clock seconds a job has run (started→finished, or started→now if live)."""
    a = _ts(j.get("started") or j.get("created"))
    if not a:
        return None
    b = _ts(j["finished"]) if j.get("finished") else datetime.now(timezone.utc).timestamp()
    return (b - a) if b else None


def _avg_duration(chain, depth):
    """Mean run-time of recent COMPLETED jobs of the same chain — the ETA basis."""
    ds = [d for j in JOBS.values()
          if j.get("status") in ("ready", "published") and j.get("chain") == chain and j.get("finished")
          for d in [_dur(j)] if d and d > 0]
    return sum(ds) / len(ds) if ds else None


def _enrich_job(j: dict, stamp: bool = False) -> bool:
    """Attach live phase + timing (elapsed, per-phase timeline, ETA). Returns True if the timeline changed."""
    changed = False
    ph = _derive_phase(STATE / f"{j['id']}.log", j.get("status", ""))
    j["phase"] = ph
    if j.get("status") in ("queued", "running") and stamp:
        tl = j.setdefault("phase_log", {})
        if ph not in tl and ph not in ("queued",):
            tl[ph] = _now()
            changed = True
    d = _dur(j)
    j["elapsed_seconds"] = round(d) if d is not None else None
    if j.get("status") == "running":
        avg = _avg_duration(j.get("chain"), j.get("depth"))
        j["eta_seconds"] = max(0, round(avg - (d or 0))) if avg else None
        j["eta_basis"] = round(avg) if avg else None
    else:
        j["eta_seconds"] = None; j["eta_basis"] = None   # baking/queued/done → no stale generation ETA
    j.setdefault("source", None)   # None = started in-app / via the server; else a caller-declared origin
    j["title"] = lesson_manifest.clean_title(j.get("title")) or _manifest_title(j.get("slug"))
    if not j.get("depth"):
        j["depth"] = _manifest_depth(j.get("slug"))
    return changed


_TITLE_CACHE: dict = {}   # slug -> (chiron.json mtime_ns, clean title, depth)


def _manifest_meta(slug) -> tuple:
    """(clean title, depth) from a lesson's chiron.json, re-read only when the file's mtime changes."""
    if not slug:
        return (None, None)
    p = GEN / slug / "chiron.json"
    try:
        mt = p.stat().st_mtime_ns
    except OSError:
        return (None, None)
    hit = _TITLE_CACHE.get(slug)
    if hit and hit[0] == mt:
        return hit[1:]
    cj = lesson_manifest.read(p.parent)
    tags = cj.get("tags") if isinstance(cj.get("tags"), dict) else {}
    meta = (lesson_manifest.clean_title(cj.get("title")) or None, cj.get("depth") or tags.get("depth") or None)
    _TITLE_CACHE[slug] = (mt, *meta)
    return meta


def _manifest_title(slug) -> str | None:
    """The clean title in a lesson's chiron.json."""
    return _manifest_meta(slug)[0]


def _manifest_depth(slug) -> str | None:
    """The depth stored in a lesson's chiron.json."""
    return _manifest_meta(slug)[1]


def _rebuild_catalog() -> tuple[bool, str]:
    """Rebuild the library index. A failure is logged and returned as (False, message), never ignored."""
    try:
        r = subprocess.run(["node", str(SKILL / "scripts" / "build-library-index.mjs")],
                           cwd=str(SKILL), capture_output=True, text=True)
    except OSError as e:
        print(f"[chiron] library index rebuild could not start: {e}", file=sys.stderr, flush=True)
        return False, str(e)
    if r.returncode != 0:
        msg = ((r.stderr or "") + (r.stdout or "")).strip()[-400:]
        print(f"[chiron] library index rebuild failed (exit {r.returncode}): {msg}", file=sys.stderr, flush=True)
        return False, msg
    return True, ""


def _bundle_lesson(slug: str) -> None:
    """Package one lesson → chiron-library/lessons/<slug>.chiron (+ lessons.json upsert) so it's downloadable."""
    slug = slug.replace("/", "-")   # the bundler names a nested lesson with dashes
    r = subprocess.run(["node", str(SKILL / "scripts" / "build-hub-catalog.mjs"), "--only", slug],
                       cwd=str(SKILL), capture_output=True, text=True)
    if "bundled: 1 " not in r.stdout:   # the script exits 0 when it skips or fails a lesson
        print(f"[chiron] library copy of {slug} not refreshed: {(r.stderr + r.stdout).strip()[-400:]}",
              file=sys.stderr, flush=True)


def _write_status(out: Path, job: dict, status: str) -> None:
    """Merge status, timestamps and provenance into the lesson's chiron.json through lesson_manifest.stamp.
    Domain, depth, subject and system are filled only when the lesson has none, so a value a chain stamped is kept."""
    cj = lesson_manifest.read(out)
    raw_dom = job.get("domain")
    dom = lesson_manifest.normalize_domain(raw_dom)
    if raw_dom and dom is None:
        print(f"[chiron] {out.name}: unknown domain {raw_dom!r}; chiron.json domain left unset", file=sys.stderr, flush=True)
    tags = cj.get("tags") if isinstance(cj.get("tags"), dict) else {}
    ex = job.get("extra") or {}
    subj = job.get("subject")
    if isinstance(subj, str) and (subj == out.name or re.match(r"^chiron-", subj)):
        subj = None   # a slug is a folder name, not the generation input
    system = None if tags.get("sys") else (ex.get("system") or lesson_manifest.infer_system(subj))
    extra = {("accepted" if status == "published" else "generated"): _now()}
    # caller-declared provenance (generic — chiron persists whatever the caller sent, it knows no source names)
    if job.get("source"):
        extra["source"] = job["source"]
    if job.get("source_ref"):
        extra["source_ref"] = job["source_ref"]
    lesson_manifest.stamp(out, status=status,
                          domain=None if cj.get("domain") else dom,
                          depth=None if cj.get("depth") else job.get("depth"),
                          subject=None if cj.get("subject") else subj,
                          system=system, extra=extra)
    job["title"] = lesson_manifest.clean_title(lesson_manifest.read(out).get("title")) or job.get("title")


# OCR the wizard's captured page images through the Atelier governor (R-AG1/AG2 — vision model,
# governed, NOT raw ollama). Host default matches audio-bake.ts's convention (env-overridable).
VLM_URL = os.environ.get("CHIRON_VLM_URL", "http://192.168.0.159:8799/llm/ollama")
VLM_MODEL = os.environ.get("CHIRON_VLM_MODEL", "qwen2.5vl:7b")
_OCR_PROMPT = ("Transcribe this page image to clean Markdown. Preserve every heading, list, table and "
               "clinical fact verbatim; keep drug names, doses and values exact. Output ONLY the transcription.")


OCR_CACHE = {}   # path → transcription (so /suggest and /generate never double-OCR the same photo)
CLASSIFY_MODEL = os.environ.get("CHIRON_CLASSIFY_MODEL", VLM_MODEL)
_CLASSIFY_PROMPT = (
    'You route study material to the right lesson type. Read the SOURCE and return ONLY JSON:\n'
    '{"subject":"<specific lesson topic, 2-5 words>","domain":"medicine|medical-italian|italian",'
    '"depth":"drug|systematic|atlas|primer|amboss|passage|ward|lesson"}\n'
    'Rules: a drug / drug-class / pharmacology page → medicine, drug (subject = the drug or class, e.g. "Alpha-1 blockers"). '
    'A single disease → medicine, systematic. An organ-system overview → medicine, atlas. Several related conditions / a '
    'broad topic → medicine, primer. A multiple-choice EXAM question (options A–E) in Italian → medical-italian, passage. '
    'An Italian clinical/ward scenario → medical-italian, ward. General Italian language text → language-it, lesson.\nSOURCE:\n')


def _ocr_image(path: str) -> str:
    """One image → Markdown via the governor's vision lane (cached). Governed, not raw :11434 (R-AG2)."""
    if path in OCR_CACHE:
        return OCR_CACHE[path]
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
    body = json.dumps({"model": VLM_MODEL, "stream": False,
                       "messages": [{"role": "user", "content": _OCR_PROMPT, "images": [b64]}]}).encode()
    req = urllib.request.Request(VLM_URL.rstrip("/") + "/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        out = json.loads(r.read()).get("message", {}).get("content", "")
    OCR_CACHE[path] = out
    return out


def _classify(text: str) -> dict:
    """OCR'd content → {subject, domain, depth} via the governor (JSON mode)."""
    body = json.dumps({"model": CLASSIFY_MODEL, "stream": False, "format": "json",
                       "messages": [{"role": "user", "content": _CLASSIFY_PROMPT + text[:6000]}]}).encode()
    req = urllib.request.Request(VLM_URL.rstrip("/") + "/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        c = json.loads(r.read()).get("message", {}).get("content", "{}")
    return json.loads(c)


_DRUG_SUFFIXES = ("blocker", "blockers", "inhibitor", "inhibitors", "statin", "sartan", "agonist",
                  "antagonist", "-pril", "olol", "azole", "mycin", "cycline", "parin", "caine")


def _looks_drug(subject: str, text: str) -> bool:
    """Deterministic drug/pharmacology signal — a drug-class page must route to the drug template."""
    s = (subject or "").lower()
    if any(suf in s for suf in _DRUG_SUFFIXES):
        return True
    blob = (text or "")[:3000].lower()
    return sum(k in blob for k in ("mechanism of action", "adverse effect", "indication",
                                   "contraindication", "pharmacokinet", "adrenoceptor", "dosing")) >= 2


_SYS_PROMPT = ("Name the SINGLE best medical system/specialty for this topic. Reply with ONLY the specialty name — e.g. "
               "Immunology, Dermatology, Radiology, Cardiovascular, Neurology, Endocrine, Hematology/Oncology, Infectious "
               "Disease, Nephrology, Gastroenterology, Respiratory, Musculoskeletal, Psychiatry, Reproductive, Genetics. "
               "No other words.\nTopic: ")


def _infer_system(subject: str) -> str:
    """Infer the medical specialty for a subject via the governor (same idea the chain uses) — for the pre-send preview."""
    body = json.dumps({"model": CLASSIFY_MODEL, "stream": False,
                       "messages": [{"role": "user", "content": _SYS_PROMPT + (subject or "")}]}).encode()
    req = urllib.request.Request(VLM_URL.rstrip("/") + "/api/chat", data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        c = (json.loads(r.read()).get("message", {}).get("content", "") or "").strip()
    return c.splitlines()[0].strip().strip('."*').strip()[:48] if c else ""


def _ingest_images(images: list, out: Path) -> str:
    """Captured page images → OCR'd Markdown (concatenated) for the CH_GROUNDING slot.
    Best-effort — governor unreachable / a bad image yields '' rather than aborting the job."""
    parts = []
    for img in images or []:
        try:
            md = _ocr_image(img)
            if md and md.strip():
                parts.append(md.strip())
        except Exception:
            pass
    md = "\n\n---\n\n".join(parts)
    if md:
        (out / "_ingest.md").write_text(md)
    return md


def _log_error_tail(log: Path, n: int = 6) -> str:
    """Mine a chain log for WHY it failed — traceback / API error / rate-limit / bad-JSON / assertion —
    skipping the noisy litellm INFO chatter. Returns a compact one-line reason for the timeline + job.error."""
    try:
        lines = log.read_text(errors="ignore").splitlines()
    except Exception:
        return ""
    keys = ("traceback", "error", "exception", "rate limit", "ratelimit", "429", "401", "403",
            "invalid", "refus", "timeout", "timed out", "max retr", "empty response", "assert",
            "not found", "connection", "unauthor", "quota", "overloaded")
    noise = ("litellm completion()", "litellm:info", "- info -", "preprompt:", "scan complete")
    hits = [l.strip() for l in lines[-160:]
            if any(k in l.lower() for k in keys) and not any(nz in l.lower() for nz in noise)]
    if hits:
        return " · ".join(hits[-n:])[:400]
    # No explicit error logged → a SILENT death (process killed by a signal: server restart / OOM /
    # cancel), NOT a chain exception. Report the last real step it reached so it isn't a blank 'error'.
    steps = [l.strip() for l in lines if l.strip().startswith("[phase") or " chapter " in l.lower()]
    if steps:
        return "no error logged — process was killed (restart/OOM/cancel) during: " + steps[-1][:180]
    return (lines[-1].strip()[:200] if lines else "")


def _lesson_complete(out: Path, log: Path):
    """After an rc==0 run, verify the lesson is actually COMPLETE — all planned chapters authored, no
    failed widgets, not a stub. Catches a chain that skipped a broken step and assembled a PARTIAL lesson
    that would otherwise be served as 'ready'. Returns (ok: bool, reason: str)."""
    try:
        text = log.read_text(errors="ignore")
    except Exception:
        text = ""
    # the log is appended across retries: the last count is the one that describes this lesson
    counts = re.findall(r"authored\s+(\d+)\s*/\s*(\d+)\s+(chapters|sections)", text)
    if counts and int(counts[-1][0]) < int(counts[-1][1]):
        return False, f"only {counts[-1][0]}/{counts[-1][1]} {counts[-1][2]} authored"
    if (out / "extras.NEEDS_REVIEW").exists():
        return False, "the lesson extras (match game, flashcards, closing) were not written"
    m2 = re.search(r"Total rendered:\s*(\d+)\s*/\s*(\d+)\s+widgets\s*\((\d+)\s+failed\)", text)
    if m2 and int(m2.group(3)) > 0:
        return False, f"{m2.group(3)} widget(s) failed to render"
    try:
        if (out / "lesson.html").stat().st_size < 5000:
            return False, "lesson.html is a stub (<5 KB) — assemble produced almost nothing"
    except Exception:
        pass
    return True, ""


_FAILURES_FILE = STATE / "failures.jsonl"

def _record_failure(job: dict, reason: str, kind: str = "error") -> None:
    """Durable, queryable audit trail of every failure/incomplete → state/failures.jsonl. Lets us
    identify what broke and flag it for rerun (kind: died | incomplete | error)."""
    try:
        with open(_FAILURES_FILE, "a") as f:
            f.write(json.dumps({"ts": _now(), "slug": job.get("slug"), "id": job.get("id"),
                                "domain": job.get("domain"), "depth": job.get("depth"),
                                "kind": kind, "rc": job.get("rc"), "reason": (reason or "")[:400]}) + "\n")
    except Exception:
        pass


def _run_job(job: dict) -> None:
    jid = job["id"]
    log = STATE / f"{jid}.log"
    try:
        res = dispatch.resolve(job["domain"], job.get("depth"), job["subject"],
                               job.get("subject_type"), job.get("extra") or {})
    except SystemExit as e:
        job.update(status="error", error=str(e), finished=_now())
        _save()
        return
    out = GEN / res["slug"]
    is_season = res["depth"] == "pimsleur"       # a Pimsleur season writes many lesson dirs + <slug>.season.json, no <slug>/ dir
    if not is_season:
        out.mkdir(parents=True, exist_ok=True)
    job.update(status="running", slug=res["slug"], chain=res["chain_name"],
               depth=res["depth"], started=_now())
    _CANCELLED.discard(res["slug"])      # an earlier cancel of this slug must not make this run's inline bake skip
    _save()

    grounding = job.get("grounding") or ""
    if job.get("images"):
        ocr = _ingest_images(job["images"], out)
        if ocr:
            grounding = ocr + ("\n\n" + grounding if grounding else "")
    if grounding.strip():
        (out / "_grounding.md").write_text(grounding)

    # CH_SLUG: tell the chain the EXACT output slug the server will look for, so its self-computed slug
    # can never diverge (the 5α-reductase '-drug' vs '-systematic' mismatch). Chains honor it if they read it.
    env = {**os.environ, **res["env"], "CH_STAGE": job.get("stage", "all"), "CH_SLUG": res["slug"]}
    if job.pop("rewrite", False):
        env["CH_FORCE"] = "1"        # rewrite chapters already written; one-shot, so a later retry resumes
    _pm = _next_primary()                                    # round-robin the primary across providers
    env["CH_MODEL_REASON"] = _pm; env["CH_MODEL_STRUCT"] = _pm   # FORCE it — override any inherited value so the rotation actually takes
    job["primary"] = _pm                                     # surface which provider this lesson started on
    if grounding.strip():
        env["CH_GROUNDING"] = str(out / "_grounding.md")  # chain-dependent consumption

    # AUTO-RETRY (3×): a dropped/failed step is re-run — the chain RESUMES from where it died (completed
    # chapters are skipped), so each attempt makes progress. We recognize the failure signal (traceback /
    # rate-limit / partial lesson / silent kill), record it, back off (longer on a rate-limit), and retry.
    MAX_TRIES, last_err, rc = 3, "", -1
    lesson = out / "lesson.html"
    for attempt in range(1, MAX_TRIES + 1):
        if job.get("cancelled"):            # /cancel already set the final status; never start another try
            return
        with open(log, "w" if attempt == 1 else "a") as lf:   # keep the log history across retries
            if attempt > 1:
                lf.write(f"\n=== AUTO-RETRY {attempt}/{MAX_TRIES} — resuming (prev: {last_err[:150]}) ===\n"); lf.flush()
                _append_step(out, {"kind": "event", "event_type": "STEP_ERROR",
                                   "step_instruction": f"↻ auto-retry {attempt}/{MAX_TRIES} (resuming): {last_err[:120]}"})
            p = subprocess.Popen([sys.executable, res["runpy"]], env=env, stdout=lf, stderr=subprocess.STDOUT,
                                 start_new_session=True)   # own process group: /cancel's killpg stops the chain, not the server
            job.update(pid=p.pid, status="running", phase="running"); _save()
            rc = p.wait()
        if job.get("cancelled"):            # killed by /cancel: keep the cancelled status, no auto-retry
            _save()
            return
        if is_season and rc == 0 and (GEN / f"{res['slug']}.season.json").exists():
            _rebuild_catalog()
            job.update(status="ready", rc=rc, lesson_url="/library/", error=None, finished=_now())
            _save()
            return
        ok, why = (_lesson_complete(out, log) if (rc == 0 and lesson.exists()) else (False, ""))
        if rc == 0 and lesson.exists() and ok:
            # Preserve PUBLISHED — regenerating a lesson that was already accepted must not silently demote
            # it to 'staged'/Needs-Review (same guard as _run_bake). Only stamp 'staged' if not published.
            _pj = "staged"
            _pjp = out / "chiron.json"
            if _pjp.exists():
                try:
                    _pj = json.loads(_pjp.read_text()).get("status") or "staged"
                except Exception:
                    _pj = "staged"
            _write_status(out, job, "published" if _pj == "published" else "staged")
            _rebuild_catalog()
            job.update(status=("published" if _pj == "published" else "ready"), rc=rc,
                       lesson_url=f"/lessons/{res['slug']}/lesson.html", error=None, finished=_now())
            _save()
            return
        # failed this attempt — capture the REAL reason, record it durably, back off, and (if tries remain) resume
        last_err = ("unfinished — " + why) if (rc == 0 and lesson.exists()) else \
                   (_log_error_tail(log) or f"chain exited rc={rc}; no lesson.html produced")
        _record_failure(job, last_err, kind=(("incomplete" if (rc == 0 and lesson.exists()) else "died") + f"/try{attempt}"))
        if attempt < MAX_TRIES:
            time.sleep(15 if ("rate" in last_err.lower() or "429" in last_err or "quota" in last_err.lower()) else 4)
    # exhausted all retries → final failure, surfaced on the timeline + recorded
    job.update(status="error", rc=rc, error=last_err, finished=_now())
    _append_step(out, {"kind": "event", "event_type": "STEP_ERROR",
                       "step_instruction": f"✗ failed after {MAX_TRIES} auto-retries — {last_err}",
                       "metadata": {"error": last_err}})
    _save()


def _append_step(out: Path, rec: dict) -> None:
    """Append one observability record to a lesson's steps.jsonl (best-effort — never raises)."""
    try:
        rec = {**rec, "ts": _now()}
        with open(out / "steps.jsonl", "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _season_episodes(slug: str) -> list:
    """A Pimsleur season's episode dirs, in order: <slug>-NN-<name>/ holding a lesson.html."""
    return sorted(p for p in GEN.glob(f"{slug}-[0-9][0-9]-*") if (p / "lesson.html").exists())


def _season(slug: str) -> dict:
    """One Pimsleur season for the season page: titles, and per episode its focus, pattern, target phrases and drill."""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", slug) or not (GEN / f"{slug}.season.json").exists():
        raise HTTPException(404, "season not found")
    d = json.loads((GEN / f"{slug}.season.json").read_text(encoding="utf-8"))
    plan = d.get("lessons") or []
    eps = []
    for i, p in enumerate(_season_episodes(slug)):
        L = plan[i] if i < len(plan) else {}
        try: cj = json.loads((p / "chiron.json").read_text(encoding="utf-8"))
        except Exception: cj = {}
        mp3, tl = p / "audio" / "pimsleur.mp3", p / "audio" / "pimsleur.timeline.json"
        try: dur = json.loads(tl.read_text(encoding="utf-8")).get("durationS") if tl.exists() else None
        except Exception: dur = None
        eps.append({"slug": p.name, "titleIt": L.get("titleIt") or cj.get("title") or p.name, "title": L.get("title") or "",
                    "focus": L.get("focus") or "", "pattern": L.get("pattern") or "", "targets": L.get("targets") or [],
                    "audio": mp3.exists(), "dur": dur})
    return {"slug": slug, "title": d.get("title") or "", "titleIt": d.get("titleIt") or d.get("title") or slug, "episodes": eps}


SUPERSEDED = GEN / "chiron-library" / "superseded.json"


def _superseded_map() -> dict:
    """slug -> {"by": <finished lesson slug>, "note": str, "approved": date}. Read from SUPERSEDED."""
    try:
        return json.loads(SUPERSEDED.read_text())
    except Exception:
        return {}


def _recovery(slug: str) -> dict:
    """What already exists for a lesson (from disk + the per-lesson SQLite audio_clips table) — so a
    retry can reuse it and never redo work. Drives the 🔥 needs-rebake pill + the recovery message."""
    out = GEN / slug
    sup = _superseded_map().get(slug)
    if sup:
        # The topic is covered by another finished lesson, so this one is no longer a failure to fix.
        return {"slug": slug, "superseded_by": sup.get("by"), "text": (out / "lesson.html").exists(),
                "breakdown": False, "scripts": False, "audio_expected": False,
                "clips_done": 0, "clips_total": 0, "clips_failed": 0,
                "audio_complete": True, "needs_rebake": False, "missing": []}
    if not out.is_dir() and (GEN / f"{slug}.season.json").exists():
        # a Pimsleur season: the job slug names the season; its episodes are <slug>-NN-<name>/, each with one drill MP3
        eps = _season_episodes(slug)
        done = sum(1 for p in eps if (p / "audio" / "pimsleur.mp3").exists())
        def _title(p):
            try: return json.loads((p / "chiron.json").read_text()).get("title") or p.name
            except Exception: return p.name
        return {"slug": slug, "season": True, "episodes": [p.name for p in eps], "text": bool(eps),
                "episode_list": [{"slug": p.name, "title": _title(p), "audio": (p / "audio" / "pimsleur.mp3").exists()} for p in eps],
                "breakdown": False, "scripts": False, "clips_done": done, "clips_total": len(eps), "clips_failed": 0,
                "audio_complete": bool(eps) and done == len(eps), "needs_rebake": False,
                "missing": [p.name for p in eps if not (p / "audio" / "pimsleur.mp3").exists()][:12]}
    text = (out / "lesson.html").exists()
    breakdown = (out / "breakdown.json").exists()
    scripts = (out / "audio-scripts.json").exists()
    done = total = failed = 0
    missing = []
    db = out / ".chiron-state.db"
    if db.exists():
        c = None
        try:
            import sqlite3
            # short timeout + never block on a write-lock (a lesson mid-bake) — a status peek must be instant
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.3)
            c.execute("PRAGMA busy_timeout=200")
            for art, sid, st in c.execute("SELECT artifact, section_id, status FROM audio_clips"):
                total += 1
                if st in ("done", "reused"): done += 1
                elif st == "failed": failed += 1
                else: missing.append(sid or art)
        except Exception:
            pass
        finally:
            if c is not None:
                try: c.close()
                except Exception: pass
    try:
        meta = json.loads((out / "chiron.json").read_text())
    except Exception:
        meta = {}
    # chiron.json "audio": "none" marks a lesson that has no audio by design.
    if meta.get("audio") == "none":
        return {"slug": slug, "text": text, "breakdown": breakdown, "scripts": scripts, "audio_expected": False,
                "clips_done": 0, "clips_total": 0, "clips_failed": 0,
                "audio_complete": True, "needs_rebake": False, "missing": []}
    if total == 0:
        # Lessons built outside the baker (pod101, Pimsleur-style playthroughs) record their clips in
        # audio/manifest.json. Video lessons record the clip count in chiron.json "audioClips".
        man = out / "audio" / "manifest.json"
        clips = []
        if man.exists():
            try:
                clips = json.loads(man.read_text()).get("clips") or []
            except Exception:
                clips = []
        for c in clips:
            total += 1
            ap = c.get("audioPath")
            if c.get("status") in ("done", "reused") and ap and (out / ap).exists():
                done += 1
            elif c.get("status") == "failed":
                failed += 1
            else:
                missing.append(c.get("sectionId") or c.get("artifact") or "?")
        if not clips and isinstance(meta.get("audioClips"), int) and meta["audioClips"] > 0:
            total = meta["audioClips"]
            done = min(total, len(list((out / "audio").rglob("*.mp3")))) if (out / "audio").exists() else 0
    audio_complete = total > 0 and done >= total and failed == 0
    return {"slug": slug, "text": text, "breakdown": breakdown, "scripts": scripts, "audio_expected": True,
            "clips_done": done, "clips_total": total, "clips_failed": failed,
            "audio_complete": audio_complete, "needs_rebake": bool(text and not audio_complete),
            "missing": missing[:12]}


def _bake_worker() -> None:
    """Single worker: bakes queued lessons one at a time (the Mac TTS can't take parallel bakes)."""
    while True:
        slug = _BAKE_Q.get()
        try:
            if slug in _CANCELLED:                       # cancelled while still in the queue → skip it
                _CANCELLED.discard(slug)
                j = next((x for x in JOBS.values() if x.get("slug") == slug
                          and x.get("status") in ("queued", "baking")), None)
                if j:
                    lesson = GEN / slug / "lesson.html"
                    j.update(status="audio-failed" if lesson.exists() else "cancelled",
                             phase="cancelled", finished=_now())
                    _save()
                continue
            job = _job_for_slug(slug)
            if job.get("status") != "queued":            # superseded/duplicate queue entry (a prior pop
                continue                                  # already baked it) → don't re-bake. Mirrors _gen_worker.
            _run_bake(job, GEN / slug)
        except Exception as e:                           # never silent: a swallowed error here
            print(f"[bake-worker] {slug}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)   # strands the job
        finally:
            _BAKE_Q.task_done()


# ── central corpus (Postgres 127.0.0.1:5442) — accept-time migration + verify + sunset ─────────
def _pg():
    import psycopg, os
    dsn = os.environ.get("CHIRON_PG_DSN")
    if not dsn:
        envf = Path.home() / ".chiron" / "corpus.env"
        if envf.exists():
            for line in envf.read_text().splitlines():
                if line.startswith("CHIRON_PG_DSN="):
                    dsn = line.split("=", 1)[1].strip()
    if not dsn:
        raise RuntimeError("CHIRON_PG_DSN not set (see ~/.chiron/corpus.env)")
    return psycopg.connect(dsn, autocommit=True)


def _ems(v):   # sqlite epoch-ms int → aware datetime
    from datetime import datetime, timezone
    try: return datetime.fromtimestamp(int(v) / 1000.0, tz=timezone.utc) if v else None
    except Exception: return None


# ── captured_items — the ONE store behind the unified learning protocol ─────────────────
# ⭐ starred tutor answers · 🖉 highlighted term pills · 📌 SSM collected items all land here.
# PROVENANCE IS THE VALUE: a bare term makes garbage cards; the term + the section it came from
# + the answer that explained it makes a good one. So we store the context, never just the string.
# PRD: prd/chiron_unified_learning_protocol_2026-07-17.md
_CAPTURE_DDL = """
create table if not exists captured_items (
  id               bigserial primary key,
  kind             text not null,              -- term | answer | note
  text             text not null,              -- the handle (the term, or a short title)
  question         text,                       -- what the learner asked (kind=answer)
  source_answer    text,                       -- the explanation that taught it
  surrounding_text text,                       -- the section text it was captured from
  lesson_slug      text,
  section_id       text,
  concept          text,
  model            text,
  source           text,                       -- tutor | ssm-collect | …
  created_at       timestamptz not null default now(),
  processed_at     timestamptz                 -- null = unprocessed (drives the inbox count)
);
create index if not exists captured_items_slug_idx   on captured_items(lesson_slug);
create index if not exists captured_items_unproc_idx on captured_items(processed_at) where processed_at is null;
create index if not exists captured_items_fts_idx    on captured_items using gin(
  to_tsvector('english', coalesce(text,'') || ' ' || coalesce(question,'') || ' ' || coalesce(source_answer,''))
);
"""
_capture_ready = False

def _ensure_capture_schema() -> None:
    """Idempotent, self-healing: create captured_items on first use (the corpus schema was applied
    out-of-band, so ship the DDL with the code rather than depending on a manual migration)."""
    global _capture_ready
    if _capture_ready:
        return
    with _pg() as pg:
        pg.cursor().execute(_CAPTURE_DDL)
    _capture_ready = True


# ── images — RETRIEVED visual assets (radiology / signs / pathways / ecg / algorithms) ──────
# Bytes live content-addressed on disk (dedup by sha — the economy rule: never re-store the same
# image); this row is the recapture INDEX + provenance (retrieved-from / license), sibling to
# captured_items. We NEVER fabricate a medical image — only persist what hypersearch retrieved.
IMG_STORE = GEN / "chiron-assets" / "images"

_IMAGES_DDL = """
create table if not exists images (
  id            bigserial primary key,
  sha           text not null unique,          -- content hash → the bytes on disk
  ext           text,
  kind          text,                          -- radiograph|derm-sign|ecg|pathway|mechanism|algorithm|figure
  concept       text,                          -- what it illustrates
  caption       text,
  source_type   text not null default 'retrieved',  -- retrieved | generated
  source_url    text,                          -- origin page (provenance)
  source_domain text,
  license       text,
  engine        text,                          -- brave | openserp | …
  width         int,
  height        int,
  bytes         int,
  capture_id    bigint,                        -- the captured_items row it rode in on (nullable)
  lesson_slug   text,                          -- set when copied into a lesson bundle (deferred use)
  created_at    timestamptz not null default now()
);
create index if not exists images_concept_idx on images(concept);
create index if not exists images_kind_idx    on images(kind);
create index if not exists images_fts_idx     on images using gin(
  to_tsvector('english', coalesce(concept,'') || ' ' || coalesce(caption,'') || ' ' || coalesce(source_domain,''))
);
"""
_images_ready = False


def _ensure_images_schema() -> None:
    """Idempotent, self-healing: create images on first use + the on-disk asset store dir."""
    global _images_ready
    if _images_ready:
        return
    with _pg() as pg:
        pg.cursor().execute(_IMAGES_DDL)
    IMG_STORE.mkdir(parents=True, exist_ok=True)
    _images_ready = True


_IMG_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/gif": "gif",
            "image/webp": "webp", "image/svg+xml": "svg", "image/avif": "avif"}


def _store_image(url: str, meta: dict | None = None) -> dict:
    """Download a RETRIEVED image → content-addressed asset store (dedup by sha) + an images row.
    meta carries concept/caption/kind/source_url/source_domain/license/engine/width/height/capture_id.
    Returns {sha, path, id, deduped}. Never generates — only persists what was retrieved."""
    import hashlib, urllib.request
    meta = meta or {}
    _ensure_images_schema()
    req = urllib.request.Request(url, headers={"User-Agent": "chiron/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        data = r.read(12 * 1024 * 1024)                     # 12 MB cap — bounded
    if not data:
        raise RuntimeError("empty image body")
    sha = hashlib.sha256(data).hexdigest()
    tail = url.rsplit("/", 1)[-1]
    ext = _IMG_EXT.get(ctype) or (tail.rsplit(".", 1)[-1].split("?")[0][:4].lower() if "." in tail else "jpg")
    path = IMG_STORE / f"{sha}.{ext}"
    if not path.exists():
        path.write_bytes(data)
    with _pg() as pg:
        cur = pg.cursor()
        cur.execute("select id from images where sha=%s", (sha,))
        row = cur.fetchone()
        if row:
            return {"sha": sha, "path": str(path), "id": row[0], "deduped": True}
        cur.execute("""insert into images
              (sha,ext,kind,concept,caption,source_type,source_url,source_domain,license,engine,width,height,bytes,capture_id,lesson_slug)
              values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
              (sha, ext, meta.get("kind"), meta.get("concept"), (meta.get("caption") or "")[:600],
               meta.get("source_type", "retrieved"), meta.get("source_url") or url, meta.get("source_domain"),
               meta.get("license"), meta.get("engine"), meta.get("width"), meta.get("height"),
               len(data), meta.get("capture_id"), meta.get("lesson_slug")))
        new_id = cur.fetchone()[0]
    return {"sha": sha, "path": str(path), "id": new_id, "deduped": False}


# per-lesson study tables → (pg upsert). counts returned for verify.
def _migrate_lesson_to_corpus(slug: str) -> dict:
    import sqlite3
    out = GEN / slug
    rec = _recovery(slug)
    cat = {}
    try:
        idx = json.loads((GEN / "chiron-library" / "library.index.json").read_text())
        cat = next((l for l in idx.get("lessons", []) if l.get("id") == slug), {})
    except Exception: pass
    cj = {}
    if (out / "chiron.json").exists():
        try: cj = json.loads((out / "chiron.json").read_text())
        except Exception: pass
    counts = {}
    with _pg() as pg:
        c = pg.cursor()
        c.execute("""insert into lessons(slug,title,subject,system,domain,source_ref,trend,clips_done,clips_total,needs_rebake,status,accepted_at)
            values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
            on conflict(slug) do update set title=excluded.title,subject=excluded.subject,system=excluded.system,domain=excluded.domain,
              source_ref=excluded.source_ref,trend=excluded.trend,clips_done=excluded.clips_done,clips_total=excluded.clips_total,
              needs_rebake=excluded.needs_rebake,status='published',accepted_at=coalesce(lessons.accepted_at,now())""",
            (slug, cat.get("title"), cat.get("subject"), cat.get("system"), cat.get("domain"),
             cat.get("source_ref") or cj.get("source_ref"), cat.get("trend"),
             rec["clips_done"], rec["clips_total"], rec["needs_rebake"], "published"))
        counts["lessons"] = 1
        db = out / ".chiron-state.db"
        if db.exists():
            sq = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            def rows(t):
                try:
                    cur = sq.execute(f"select * from {t}")
                    cols = [d[0] for d in cur.description]
                    return [dict(zip(cols, r)) for r in cur.fetchall()]
                except Exception: return []
            n = 0
            for d in rows("quiz_attempts"):
                c.execute("""insert into quiz_attempts(lesson_slug,learner_id,chapter_id,question_id,variant_id,selected_answer,is_correct,confidence,attempted_at)
                    values(%s,'gyasi',%s,%s,%s,%s,%s,%s,%s) on conflict do nothing""",
                    (slug, d.get("chapter_id"), d.get("question_id"), d.get("variant_id"), d.get("selected_answer"),
                     d.get("correct") == 1, d.get("confidence"), _ems(d.get("timestamp")))); n += 1
            counts["quiz_attempts"] = n
            n = 0
            for d in rows("mastery"):
                c.execute("""insert into mastery(lesson_slug,learner_id,concept_id,score,last_reviewed_at) values(%s,'gyasi',%s,%s,%s)
                    on conflict(lesson_slug,learner_id,concept_id) do update set score=excluded.score,last_reviewed_at=excluded.last_reviewed_at""",
                    (slug, d.get("concept_id"), d.get("score"), _ems(d.get("last_reviewed_at")))); n += 1
            counts["mastery"] = n
            n = 0
            for d in rows("sr_cards"):
                c.execute("""insert into sr_cards(lesson_slug,learner_id,chapter_id,concept_id,card_type,front,back,tags,ease_factor,interval_days,repetitions,next_due_at,last_reviewed_at,suspended)
                    values(%s,'gyasi',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict(lesson_slug,learner_id,concept_id,card_type,front) do update
                    set ease_factor=excluded.ease_factor,interval_days=excluded.interval_days,repetitions=excluded.repetitions,
                        next_due_at=excluded.next_due_at,last_reviewed_at=excluded.last_reviewed_at,suspended=excluded.suspended""",
                    (slug, d.get("chapter_id"), d.get("concept_id"), d.get("card_type"), d.get("front"), d.get("back"), d.get("tags"),
                     d.get("ease_factor"), d.get("interval_days"), d.get("repetitions"), _ems(d.get("next_due_at")),
                     _ems(d.get("last_reviewed_at")), bool(d.get("suspended")))); n += 1
            counts["sr_cards"] = n
            n = 0
            for d in rows("weakness_log"):
                c.execute("""insert into weakness_log(lesson_slug,learner_id,concept_id,error_pattern,occurred_at) values(%s,'gyasi',%s,%s,%s) on conflict do nothing""",
                    (slug, d.get("concept_id"), d.get("error_pattern"), _ems(d.get("timestamp")))); n += 1
            counts["weakness_log"] = n
            n = 0
            for d in rows("chapter_completion"):
                c.execute("""insert into chapter_completion(lesson_slug,learner_id,chapter_id,completed_at) values(%s,'gyasi',%s,%s)
                    on conflict(lesson_slug,learner_id,chapter_id) do update set completed_at=excluded.completed_at""",
                    (slug, d.get("chapter_id"), _ems(d.get("completed_at")))); n += 1
            counts["chapter_completion"] = n
            n = 0
            for d in rows("bookmarks"):
                c.execute("""insert into bookmarks(lesson_slug,learner_id,chapter_id,scroll_position,last_visited_at,note) values(%s,'gyasi',%s,%s,%s,%s) on conflict do nothing""",
                    (slug, d.get("chapter_id"), d.get("scroll_position"), _ems(d.get("last_visited_at")), d.get("note"))); n += 1
            counts["bookmarks"] = n
            counts["_sr_review_log_skipped"] = len(rows("sr_review_log"))  # needs card-id remap; deferred (0 now)
            sq.close()
    return counts


def _verify_migration(slug: str) -> dict:
    """Row-count match between the per-lesson SQLite and Postgres — the gate before sunset."""
    import sqlite3
    out = GEN / slug
    db = out / ".chiron-state.db"
    checks, ok = {}, True
    tabs = ["quiz_attempts", "mastery", "sr_cards", "weakness_log", "chapter_completion", "bookmarks"]
    sq = sqlite3.connect(f"file:{db}?mode=ro", uri=True) if db.exists() else None
    with _pg() as pg:
        c = pg.cursor()
        for t in tabs:
            s = 0
            if sq:
                try: s = sq.execute(f"select count(*) from {t}").fetchone()[0]
                except Exception: s = 0
            c.execute(f"select count(*) from {t} where lesson_slug=%s", (slug,))
            p = c.fetchone()[0]
            checks[t] = {"sqlite": s, "postgres": p, "ok": p >= s}
            ok = ok and p >= s
    if sq: sq.close()
    return {"verified": ok, "checks": checks}


def _sunset_sqlite(slug: str) -> dict:
    """Delete a lesson's per-lesson SQLite — ONLY safe after accept + verified migration. GATED: caller
    must pass a verified state. (Not auto-fired on accept yet — accepted lessons still write locally until
    the lesson player is switched to POST to the corpus API.)"""
    out = GEN / slug
    removed = []
    for suf in (".chiron-state.db", ".chiron-state.db-wal", ".chiron-state.db-shm"):
        f = out / suf
        if f.exists():
            try: f.unlink(); removed.append(suf)
            except Exception: pass
    return {"sunset": removed}


_BAKE_TAG = "[chiron][audio-bake]"

def _emit_bake_event(out: Path, line: str) -> "str | None":
    """Turn one bake-subprocess line into a per-clip sub-chip on the 'Baking audio' timeline —
    each section/clip shows its own status (reused · baking · baked · failed). Returns the TERMINAL
    status ('reused'|'baked'|'failed') when a clip finishes (so the caller can count progress), else None."""
    s = line.strip()
    if _BAKE_TAG not in s:
        return None
    body = s.split(_BAKE_TAG, 1)[1].strip()
    def _clip(name: str) -> str:
        return name.split("/", 1)[1] if name.startswith("section/") else name
    inst, status = None, None
    try:
        if body.startswith("reused "):
            inst = "♻ " + _clip(body[7:].split(" ")[0]) + " — reused"; status = "reused"
        elif body.startswith("FAILED "):
            inst = "⚠ " + _clip(body[7:].split(":", 1)[0].strip()) + " — failed"; status = "failed"
        elif ": segment " in body:
            name, seg = body.split(": segment ", 1)
            cur, _, tot = seg.split(" ")[0].partition("/")
            if "produced by" in body and cur == tot:            # last segment → section done
                inst = "✓ " + _clip(name) + " — baked"; status = "baked"
            elif cur == "1" and "synth" in body:                # first segment → section started
                inst = "🎙 " + _clip(name) + " — baking (" + (tot or "?") + " seg)"
    except Exception:
        return None
    if inst:
        _append_step(out, {"kind": "event", "phase": "Baking audio",
                           "event_type": "CLIP", "step_instruction": inst})
    return status


_BAKE_RATE_FILE = STATE / "bake_rate.json"

def _bake_rate() -> "float | None":
    """Learned avg seconds to bake ONE clip (EMA over past bakes) — the ETA prior. None until we have data."""
    try:
        return float(json.loads(_BAKE_RATE_FILE.read_text()).get("sec_per_clip")) or None
    except Exception:
        return None

def _update_bake_rate(sec_per_clip: float) -> None:
    """Blend this bake's measured per-clip time into the running average (EMA, α=0.3) — sharpens the ETA."""
    if sec_per_clip <= 0:
        return
    prev = _bake_rate()
    new = sec_per_clip if prev is None else (0.3 * sec_per_clip + 0.7 * prev)
    try:
        _BAKE_RATE_FILE.write_text(json.dumps({"sec_per_clip": round(new, 1)}))
    except Exception:
        pass


def _run_bake(job: dict, out: Path) -> None:
    """Phase 2 — bake audio into an already-written lesson (reuses done clips by hash). Non-fatal:
    the lesson stays viewable regardless; only the audio state changes."""
    jid = job["id"]
    slug0 = job.get("slug") or ""
    if slug0 in _CANCELLED:                    # F1: cancelled while queued (incl. in the Modal pool) → skip the spend
        _CANCELLED.discard(slug0)
        job.update(status="cancelled", phase="cancelled before start", finished=_now()); _save()
        return
    log = STATE / f"{jid}.bake.log"
    log.write_text("")   # fresh per run; the transcript fallback and the bake below both APPEND
    domain = lesson_manifest.normalize_domain(job.get("domain")) or job.get("domain") or "medical-italian"
    # Italian lessons — medical-italian, the SSM/passage format (domain 'language'/'language-it'), AND the
    # pure-Italian chain (domain 'italian') — bake with the language-it baker + the Lucrezia voice. Only true
    # 'medicine' uses pauls-tutor. The old check matched ONLY 'medical-italian'/'language', so pure-Italian
    # lessons (domain 'italian') fell through to pauls-tutor/medicine → wrong voice ('lucrezia_italian' unmatched).
    _italian = domain in ("medical-italian", "language-it")
    bake_domain = "language-it" if _italian else "medicine"
    # persona MUST match what the generation chain used, else opts.voices (filtered to the persona's
    # declared voice ids) won't contain the segments' voice → "no voice ref registered". Medicine =
    # 'pauls-tutor' (HYPHEN — the pack dir id; every medicine chain passes --persona pauls-tutor;
    # activePersonaFor('medicine') is unset in active.json so it must be explicit). NOT 'pauls_tutor'.
    persona = "lucrezia" if _italian else (job.get("persona") or "pauls-tutor")
    cmd = ["node", str(SKILL / "scripts" / "bake-lesson-audio.mjs"), str(out),
           "--domain", bake_domain, "--persona", persona]
    job.update(status="baking", phase="baking", started=_now(), finished=None)  # finished=None: this job is RE-running, drop the old end time (else elapsed goes negative)
    _save()
    # TRANSCRIPT FALLBACK (medicine): the baker synthesizes from audio-scripts.json (the LLM narration).
    # If it's MISSING — e.g. the lesson was authored at stage=assemble, which skips the transcript phase —
    # write it FIRST via the chain's 'audio' stage (RESUME text + write scripts), so a bake can never
    # silently produce 0 clips for want of transcripts. (Italian/passage lessons bake from story-/dlg-
    # elements in the HTML — a different source — so this only applies to medicine.)
    if bake_domain == "medicine" and not (out / "audio-scripts.json").exists():
        subj = job.get("subject")
        if not subj:
            try:
                subj = json.loads((out / "chiron.json").read_text()).get("subject")
            except Exception:
                subj = None
        # Only for a lesson a medicine chain itself authored (every one writes syllabus.json). On any other
        # lesson the chain finds no syllabus and PLANS + WRITES a brand-new one from the slug, then
        # reassembles lesson.html over the real lesson (hit 2026-10-10 on a July ward lesson mislabelled
        # 'medicine' — saved only because the planning call failed).
        has_syllabus = (out / "syllabus.json").exists()
        if subj and has_syllabus:
            try:
                res = dispatch.resolve(domain, job.get("depth"), subj, job.get("subject_type"), job.get("extra") or {})
                tenv = {**os.environ, **res["env"], "CH_STAGE": "audio", "CH_SLUG": slug0}
                _append_step(out, {"kind": "event", "phase": "Baking audio", "event_type": "TRANSCRIPTS",
                                   "step_instruction": "no narration scripts found — writing them first (audio stage)"})
                with open(log, "a") as lf:   # into the job's bake log — it used to go only to the journal
                    lf.write("=== transcript fallback: writing audio-scripts.json first (CH_STAGE=audio) ===\n"); lf.flush()
                    subprocess.run([sys.executable, res["runpy"]], env=tenv, timeout=1800, check=False,
                                   stdout=lf, stderr=subprocess.STDOUT)
            except Exception as e:
                print(f"[bake] transcript fallback failed for {slug0}: {e}", flush=True)
        if not (out / "audio-scripts.json").exists():
            # Without scripts the baker synthesizes 0 clips and the failure looks like a bake problem. Say why.
            err = ("narration scripts could not be written — see the transcript-fallback output in " + log.name
                   if has_syllabus else
                   "no narration scripts and no syllabus.json — not a medicine-chain lesson, so they can't be "
                   "regenerated here (check the domain in its chiron.json: an Italian lesson bakes without them)")
            with open(log, "a") as lf:
                lf.write(f"\n[bake] ABORT: {err}\n")
            _append_step(out, {"kind": "event", "phase": "Baking audio", "event_type": "ERROR",
                               "step_instruction": err})
            job.update(status="audio-failed", phase="error", error=err, finished=_now())
            _save()
            return
    # announce the recovery into the timeline: what's reused vs what we bake (so we never redo text)
    rec = _recovery(job["slug"])
    _append_step(out, {"kind": "phase", "name": "Baking audio", "status": "start"})
    recovered = "Recovered: text " + ("✓" if rec["text"] else "✗") + \
                (f", {rec['clips_done']}/{rec['clips_total']} audio clips ✓ → rebaking {rec['clips_total'] - rec['clips_done']} remaining"
                 if rec["clips_total"] else " → baking audio")
    _append_step(out, {"kind": "event", "phase": "Baking audio", "event_type": "RECOVERY",
                       "step_instruction": recovered, "metadata": {**rec}})
    # tqdm-style progress + ETA on the 'Baking audio' header: count clips done/total, estimate time
    # left from the live pace blended with the learned per-clip rate (sharpens across bakes).
    total = rec.get("clips_total") or 0
    prior = _bake_rate()
    t0 = datetime.now(timezone.utc).timestamp()
    done, baked_n = 0, 0
    def _eta_txt(sec: int) -> str:
        return "" if sec <= 0 else (f"~{sec}s left" if sec < 60 else f"~{sec // 60}m left")
    env = {**os.environ}
    if job.get("engine") == "modal":
        env["CH_BAKE_ENGINE"] = "modal"
    try:
        with open(log, "a") as lf:
            # stream the bake output: tee to the log AND emit a per-clip sub-chip onto the timeline
            p = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, bufsize=1,
                                 start_new_session=True)   # F1: own process group → cancel can kill the
            job["pid"] = p.pid                              #     Node orchestrator AND its python Modal-bridge child
            _save()
            for line in p.stdout:
                lf.write(line); lf.flush()
                st = _emit_bake_event(out, line)
                if st in ("reused", "baked", "failed"):
                    done += 1
                    if st == "baked":
                        baked_n += 1
                    el = datetime.now(timezone.utc).timestamp() - t0
                    per = el / done                                   # measured wall-clock per clip
                    if prior and done < 3:                            # early on, lean on the learned prior
                        per = (per + prior) / 2
                    eta = round(per * max(0, total - done))
                    job["bake_progress"] = {"done": done, "total": total, "eta_seconds": eta}
                    prog_txt = f"{done}/{total} clips" + (f" · {_eta_txt(eta)}" if done < total and eta else "")
                    _append_step(out, {"kind": "event", "phase": "Baking audio", "event_type": "PROGRESS",
                                       "step_instruction": prog_txt,
                                       "metadata": {"done": done, "total": total, "eta_seconds": eta}})
            rc = p.wait()
    except Exception as e:
        job.update(status="audio-failed", phase="error", error=str(e), finished=_now())
        _save()
        return
    if baked_n and done:                                              # learn the pace ONLY from real bakes
        _update_bake_rate((datetime.now(timezone.utc).timestamp() - t0) / done)
    job.pop("bake_progress", None)
    # ready ONLY when the clips are actually complete — not merely "some mp3 exists". A partial
    # bake (e.g. 4/6 done, 2 failed) must stay re-bakeable, not false-ready. Use the same recovery
    # verdict the panel uses (needs_rebake = text ok but clips incomplete/failed).
    post = _recovery(job["slug"])
    complete = rc == 0 and post.get("clips_total", 0) > 0 and not post.get("needs_rebake", True)
    if complete:
        job.update(status="ready", phase="ready", rc=rc, lesson_url=f"/lessons/{job['slug']}/lesson.html")
    else:
        # lesson is still viewable — the bake just didn't finish; leave it re-bakeable
        job.update(status="audio-failed", phase="error", rc=rc)
    _append_step(out, {"kind": "phase", "name": "Baking audio", "status": "end"})
    # Preserve PUBLISHED — rebaking audio on an already-accepted lesson (text-first, audio later) must NOT
    # silently demote it back to 'staged'/Needs-Review. Only stamp 'staged' if it wasn't already published.
    _prev = "staged"
    _cjp = out / "chiron.json"
    if _cjp.exists():
        try:
            _prev = json.loads(_cjp.read_text()).get("status") or "staged"
        except Exception:
            _prev = "staged"
    if _prev == "published":
        _write_status(out, job, "published")     # disk stays published — a bake NEVER un-publishes a lesson
        job["status"] = "published"              # job row stays published (success OR failure) so a failed
        if complete:                             # rebake is not mis-shown as a broken lesson in "Needs review"
            job.pop("audio_error", None)
        else:
            job["audio_error"] = True            # …the audio failure surfaces via the card's 'needs rebaking' pill
    else:
        _write_status(out, job, "staged")
    # The Library opens the bundled copy when a lesson has one, so the new clips must reach that copy too.
    # This runs before the clip-count stamp below, because the bundler writes its own count.
    if (GEN / "chiron-library" / "lessons" / (job["slug"].replace("/", "-") + ".chiron")).exists():
        _bundle_lesson(job["slug"])
    # Keep the catalog's audio badge in lockstep with the live clip count (else a fully re-baked, already
    # published lesson keeps showing a stale "Bake audio" / wrong count). Merge clips_done into chiron.json.
    try:
        if (out / "chiron.json").exists():
            lesson_manifest.stamp(out, extra={"audioClips": int(post.get("clips_done", 0))})
    except Exception:
        pass
    _rebuild_catalog()
    job["finished"] = _now()
    _save()


def _get(jid: str) -> dict:
    j = JOBS.get(jid)
    if not j:
        raise HTTPException(404, f"no job {jid}")
    return j


def _reconcile() -> None:
    """Resolve a text-gen job that FINISHED right before the restart: status 'running' with lesson.html
    already on disk → 'ready'. It must NOT enqueue anything — everything still incomplete is re-queued
    EXACTLY ONCE by the dedicated resumers (_resume_queued_generations for text, _resume_orphaned_bakes
    for audio). An earlier version enqueued here too, which double-loaded _GEN_Q (2 entries per job → the
    same job ran on two workers concurrently). Bakes use status 'baking', never 'running', so a 'running'
    job is always text-gen — no lane check needed here."""
    for j in JOBS.values():
        if j.get("status") == "running" and _wrote_lesson(j):
            j.update(status="ready", finished=j.get("finished") or _now())
    _save()


def _wrote_lesson(j: dict) -> bool:
    """True when this job's lesson.html exists and was written after the job started. A lesson.html older than
    the job is the previous version of a regenerated lesson, not this job's output."""
    sl = j.get("slug") or ""
    lh = GEN / sl / "lesson.html"
    if not sl or not lh.exists():
        return False
    started = _ts(j.get("started") or "")
    return started is None or lh.stat().st_mtime >= started


app = FastAPI(title="Chiron generate-server")

# Text gzips 5-10x, which matters when the phone reaches this server over a slow tunnel.
# Media, images and .chiron bundles are already compressed, so they pass through as they are.
# A Range call must get the exact bytes it names (audio seeking), so it also passes through.
# Starlette itself never compresses SSE.
_GZIP_SKIP_EXT = (".mp3", ".mp4", ".m4a", ".wav", ".ogg", ".webm", ".mkv", ".png", ".jpg",
                  ".jpeg", ".webp", ".gif", ".avif", ".woff", ".woff2", ".zip", ".gz", ".chiron")


class _TextGZip:
    def __init__(self, app_):
        self.gzip = GZipMiddleware(app_, minimum_size=1024, compresslevel=6)
        self.plain = app_

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "").lower()
            if path.endswith(_GZIP_SKIP_EXT) or any(k == b"range" for k, _ in scope.get("headers", [])):
                await self.plain(scope, receive, send)
                return
        await self.gzip(scope, receive, send)


app.add_middleware(_TextGZip)
# 127.0.0.1-only server; allow the library app to call it whichever local origin it's served from.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def _lesson_html_no_cache(request, call_next):
    """A lesson's HTML/JS/CSS must ALWAYS revalidate so a re-rendered fix (e.g. the video preload=none
    crash fix) reaches the phone on the next open instead of the WebView serving a stale cached copy —
    the recurring 'I cleared cache but it's still the old broken one' complaint. Big immutable media
    (mp3/mp4) stay cacheable so we never re-download a 300 MB episode. 'no-cache' still allows a cheap
    304, so this is revalidation, not re-download."""
    resp = await call_next(request)
    p = request.url.path
    # /library/ too: the faceted app (library.js) + its catalog (library.index.json/config) must ALWAYS
    # revalidate, else the browser serves a stale UI/index and fixes (e.g. a corrected lesson title) never
    # show. Big immutable media (icons/*.png, *.mp3/*.mp4) stay cacheable — only text/markup revalidates.
    # /ask/ too: it is a served app like the library, and it shipped WITHOUT this —
    # so a fixed ask.js/skin.css never reached an already-open browser and the page
    # kept rendering the previous build ("why doesn't it look like the fix?").
    # The vendored acolyte bundle is included: it changes on every acolyte release.
    if (p.startswith("/lessons/") or p.startswith("/library/") or p.startswith("/ask/")) \
            and p.rsplit(".", 1)[-1].lower() in ("html", "js", "css", "json", "webmanifest"):
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    # a bare directory URL ("/ask/") has no extension but is served index.html
    elif p.rstrip("/") in ("/ask", "/library"):
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


_load()
_reconcile()
threading.Thread(target=_bake_worker, daemon=True).start()   # the single bake queue-worker


def _resume_orphaned_bakes() -> None:
    """A restart wipes the in-memory _BAKE_Q and kills any in-flight bake subprocess, leaving jobs
    stuck in 'baking'/'queued' forever (zombies). On startup, re-enqueue those with viewable text so
    they resume; mark the textless ones failed instead of leaving them a phantom 'baking'."""
    seen = set()
    for j in list(JOBS.values()):
        sl = j.get("slug")
        # Only ACTUAL bakes. Discriminate by the EXPLICIT lane field (set at enqueue), NOT a phase
        # substring — a text-gen log can contain "bake" (e.g. "[phase 5] BAKE skipped"), which would
        # wrongly claim a text-gen job. Legacy jobs (no lane) fall back to status 'baking' = definitely a bake.
        is_bake = j.get("lane") == "bake" or (j.get("lane") is None and j.get("status") == "baking")
        if not sl or not is_bake or j.get("status") not in ("baking", "queued"):
            continue
        if not (GEN / sl / "lesson.html").exists():
            j.update(status="error", phase="interrupted (no text)")
            continue
        if sl in seen:
            continue
        seen.add(sl)
        # A bake merely 'queued' (never started) that SURVIVES a restart must NOT be auto-re-enqueued:
        # a big parked batch (e.g. the SSM backfill) would flood the phone's "Generating" band AND
        # re-bake on every single restart — nothing on the phone is pushing it, this resumer is. PARK
        # those as an explicit needs-rebake list the user drains DELIBERATELY from the box (the Rebake-all
        # ⚡Fast/🐢Slow selector → POST /bake-batch, or POST /bake-all). Only a bake that was actually
        # IN FLIGHT ('baking') when the server died is real crash-recovery worth auto-resuming (~1 at a time).
        if j.get("status") == "queued":
            j.update(status="rebake-pending", phase="parked — needs rebake (trigger from the box)",
                     needs_rebake=True, finished=j.get("finished") or _now())
            continue
        # Resume on the SAME engine it was interrupted on — a modal bake goes back to the concurrent Modal
        # pool, NOT demoted onto the serial Mac queue (which also made /activity double-count it as both
        # mac_queued and modal_pending). Mac bakes go to the serial _BAKE_Q as before.
        if j.get("engine") == "modal":
            j.update(status="queued", phase="queued for fast bake", started=_now(), finished=None)
            _MODAL_POOL.submit(_run_bake, j, GEN / sl)
        else:
            j.update(status="queued", phase="queued for bake", started=_now(), finished=None)
            _BAKE_Q.put(sl)
    _save()




def _collapse_slug(slug: str) -> None:
    """After a slug reaches a GOOD state, delete its stale error/cancelled rows so they can never
    resurface (in counts, rails, dedup edge cases). One lesson = one slug; extra rows are just old
    attempts. Cheap, targeted — call it whenever a job for `slug` succeeds."""
    if not slug:
        return
    js = [j for j in JOBS.values() if j.get("slug") == slug]
    good = {"queued", "running", "baking", "ready", "published", "audio-failed"}
    if any(x.get("status") in good for x in js):
        for x in js:
            if x.get("status") in ("error", "cancelled"):
                JOBS.pop(x["id"], None)


def _reap_stale() -> int:
    """Sweep ALL jobs: for each slug, if any row reached a good state, drop its error/cancelled rows;
    for a truly-failed slug (only error/cancelled), keep just the NEWEST. This is the ROOT fix for
    'stale errors that keep popping up' — the noise is purged from jobs.json, not merely hidden in the UI."""
    from collections import defaultdict
    by = defaultdict(list)
    for j in list(JOBS.values()):
        if j.get("slug"):
            by[j["slug"]].append(j)
    good = {"queued", "running", "baking", "ready", "published", "audio-failed"}
    drop = []
    for sl, js in by.items():
        if any(x.get("status") in good for x in js):
            drop += [x["id"] for x in js if x.get("status") in ("error", "cancelled")]
        else:
            js.sort(key=lambda z: z.get("created", ""), reverse=True)
            drop += [x["id"] for x in js[1:]]   # keep only the newest failed row
    for jid in drop:
        JOBS.pop(jid, None)
    if drop:
        _save()
    return len(drop)


def _migrate_assemble_stage() -> int:
    """A queued TEXT-GEN job with stage='assemble' produces the page but SKIPS the narration-transcript
    phase (audio-scripts.json), so it can never be audio-baked later. The real 'text-first, bake-later'
    stage is 'audio' (page + transcripts, no synth). Upgrade any still-queued 'assemble' job to 'audio'
    so held work becomes bakeable. (New jobs come in as 'audio' from the UI.)"""
    n = 0
    for j in JOBS.values():
        if j.get("status") in ("queued", "running") and (j.get("lane") or "text") != "bake" \
                and j.get("stage") == "assemble":
            j["stage"] = "audio"
            n += 1
    if n:
        _save()
    return n


def _migrate_bad_atlas() -> int:
    """A queued job with depth='atlas' whose subject ISN'T a real atlas system/alias will hard-abort in
    the atlas chain (a disease-class mis-routed to atlas by the OLD fuzzy detect_depth). Re-route it to
    'systematic' (re-resolve → new slug/chain) so it GENERATES instead of failing. New jobs route
    correctly at the source (dispatch.detect_depth now requires an exact atlas match); this catches
    leftovers already sitting in the queue."""
    n = 0
    try:
        valid = dispatch._atlas_subjects()
    except Exception:
        return 0
    for j in list(JOBS.values()):
        if j.get("status") in ("queued", "running") and j.get("depth") == "atlas":
            subj = (j.get("subject") or "").strip().lower()
            if subj and subj not in valid:
                try:
                    res = dispatch.resolve(j.get("domain", "medicine"), "systematic",
                                           j["subject"], j.get("subject_type"), j.get("extra") or {})
                    j["depth"] = "systematic"; j["slug"] = res["slug"]; j["chain"] = res["chain_name"]
                    n += 1
                except Exception:
                    pass
    if n:
        _save()
    return n


_migrate_assemble_stage()   # held 'assemble' jobs → 'audio' so their transcripts get written (bakeable)
_migrate_bad_atlas()        # queued disease-class-tagged-as-atlas jobs → 'systematic' (else they hard-abort)
_reap_stale()   # purge stale/superseded rows left over from prior runs


def _gen_worker() -> None:
    """Drain the generation queue. A bounded pool of these (GEN_CONC) is the whole point: clients
    push as many lessons as they want, Chiron runs only GEN_CONC at a time and queues the rest."""
    while True:
        if _GEN_PAUSED:
            time.sleep(1); continue
        try:
            job = _GEN_Q.get(timeout=2)
        except Exception:          # queue.Empty — re-check the pause flag periodically
            continue
        try:
            if job.get("status") == "queued":          # skip cancelled/already-resolved jobs
                _run_job(job)
        except Exception as e:                          # never let one job kill the worker
            job.update(status="error", phase="worker error", error=str(e)[:400]); _save()
        finally:
            _GEN_Q.task_done()


def _resume_queued_generations() -> None:
    """A restart wipes the in-memory _GEN_Q, so jobs left 'queued' (or 'running' but with no text on
    disk — died mid-generation) would hang forever. Re-enqueue them so the queue survives a restart."""
    for j in list(JOBS.values()):
        if _wrote_lesson(j):
            continue                                    # already produced text → nothing to resume
        if j.get("status") == "queued":
            _GEN_Q.put(j)
        elif j.get("status") == "running":              # interrupted mid-gen → requeue (dedup makes it safe)
            j.update(status="queued", phase="requeued after restart"); _GEN_Q.put(j)
    _save()


for _ in range(max(1, GEN_CONC)):
    threading.Thread(target=_gen_worker, daemon=True).start()   # the bounded generation worker pool
_resume_queued_generations()   # recover generations interrupted / still queued at the last restart


def _slug_of(ref: str) -> str:
    """A job id or a lesson slug → the lesson's folder name. Lesson folders carry a `chiron-` prefix,
    so a bare slug resolves to `chiron-<slug>` when only the prefixed folder or season exists."""
    if ref in JOBS:
        return JOBS[ref]["slug"]
    if not ref.startswith("chiron-") and not (GEN / ref).exists() and not (GEN / f"{ref}.season.json").exists():
        pre = f"chiron-{ref}"
        if (GEN / pre).is_dir() or (GEN / f"{pre}.season.json").exists():
            return pre
    return ref


def _job_for_slug(slug: str, domain: str | None = None) -> dict:
    """An existing job for this slug, else synthesize one from the lesson's chiron.json (for slug-only re-gen).
    A lesson whose chiron.json names no domain raises HTTP 409 with the fix command, unless the caller passes `domain`:
    a lesson is never baked or regenerated under a guessed domain."""
    for j in JOBS.values():
        if j.get("slug") == slug:
            return j
    cj = {}
    p = GEN / slug / "chiron.json"
    if p.exists():
        try:
            cj = json.loads(p.read_text())
        except Exception:
            cj = {}
    dom = lesson_manifest.normalize_domain(cj.get("domain")) or lesson_manifest.normalize_domain(domain)
    if not dom:
        raise HTTPException(409, f"lesson '{slug}' has no domain in its chiron.json, so it cannot be baked or regenerated. "
                                 f"Fix: python3 {SKILL}/scripts/lesson_manifest.py stamp {GEN / slug} --domain <medicine|medical-italian|language-it|video-it>")
    jid = uuid.uuid4().hex[:12]
    job = {"id": jid, "created": _now(), "status": "queued", "phase": "queued",
           "domain": dom,
           "subject": cj.get("subject") if cj.get("subject") != slug else None,
           "title": lesson_manifest.clean_title(cj.get("title")),
           "depth": cj.get("depth"), "slug": slug, "stage": "all", "extra": {}}
    JOBS[jid] = job
    return job


_ACTIVE = ("queued", "running", "baking")


def _active_job_for_slug(slug: str, exclude: str | None = None) -> dict | None:
    """A job for this slug that is still doing paid work, in any lane (text, inline bake, bake queue).
    Every entry point that can start paid work on an existing lesson checks this first."""
    if not slug:
        return None
    return next((j for j in list(JOBS.values()) if j.get("slug") == slug and j.get("id") != exclude
                 and j.get("status") in _ACTIVE), None)


def _busy(j: dict) -> HTTPException:
    return HTTPException(409, f"already in progress — job {j['id']} is {j.get('status')} for "
                              f"'{j.get('slug')}'; wait for it to finish")


# Must run AFTER _job_for_slug is defined: the bake worker thread is already live and pops the slug at
# once — called earlier (it used to sit right under _resume_orphaned_bakes), the worker hit a NameError
# that its except swallowed, so a bake interrupted by a restart sat 'queued' forever with no worker on it.
_resume_orphaned_bakes()   # recover bakes interrupted by the last restart


def _enqueue_bake(job: dict, engine: str = "mac") -> None:
    """mac → the serial Mac bake queue (unchanged). modal → a concurrent pool of orchestrators,
    each fanning its lesson's synth to the Modal L4 lane (Modal auto-scales)."""
    job["engine"] = engine   # UNCONDITIONAL: else a slug fast-baked on Modal stays 'modal' in JOBS and
                             # a later 🐢 Mac bake silently re-runs on Modal (spends money) — the F1 bug.
    job["lane"] = "bake"     # explicit lane so restart-resume routes this to _BAKE_Q, never _GEN_Q
    _CANCELLED.discard(job.get("slug"))   # clear any STALE cancel flag — else this fresh bake would be
                                          # skipped by the worker's _CANCELLED check (F4: a cancelled slug's
                                          # next legitimate bake got silently eaten)
    if engine == "modal":
        job.update(status="queued", phase="queued for fast bake", started=_now(), finished=None, error=None)
        _save()
        _MODAL_POOL.submit(_run_bake, job, GEN / job["slug"])
    else:
        job.update(status="queued", phase="queued for bake", started=_now(), finished=None, error=None)
        _save()
        _BAKE_Q.put(job["slug"])


class GenReq(BaseModel):
    domain: str = "medicine"
    subject: str
    depth: str | None = None
    subject_type: str | None = None
    grounding: str | None = None
    images: list | None = None      # file paths already on disk (mobile upload lands them here)
    stage: str = "all"              # all = author→assemble→bake; assemble = no bake (fast preview)
    source: str | None = None       # caller-declared origin (generic — e.g. an external study app), runtime DATA only
    source_ref: str | None = None   # the caller's own record id, used to build a "back to source" link
    extra: dict = {}


class RegenReq(BaseModel):
    note: str = ""
    rewrite: bool = False    # True = rewrite chapters already written (a full paid run); False keeps them


class RegisterReq(BaseModel):
    """Register (or update) a job that ran OUTSIDE the server — a CLI dispatcher run, a PromptChain
    script, a Claude Code session — so it shows up in the Activity journal alongside in-app jobs."""
    subject: str
    domain: str = "medicine"
    depth: str | None = None
    chain: str | None = None
    slug: str | None = None
    source: str = "external"        # a human label of the origin: "Claude Code", "CLI", "PromptChain"…
    status: str = "running"         # running → ready | error
    phase: str | None = None
    job_id: str | None = None       # pass the same id at start + end to UPDATE one job


@app.get("/")
def _root():
    # the library lives at /library/ — send the bare host there so http://<host>:PORT just works
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/library/", status_code=307)


@app.get("/health")
def health():
    return {"ok": True, "port": PORT, "gen": str(GEN),
            "chains": sorted(f"{d}/{p}" for (d, p) in dispatch.CHAIN),
            "jobs": len(JOBS)}


@app.post("/generate")
def generate(req: GenReq):
    if not (req.subject or "").strip():
        raise HTTPException(400, "subject is required — refusing to generate without one")
    try:
        res = dispatch.resolve(req.domain, req.depth, req.subject, req.subject_type, req.extra)
    except SystemExit as e:
        raise HTTPException(400, str(e))
    if res["depth"] != "passage" and dispatch.generic_subject(req.subject):    # a passage subject is an SSM question id
        raise HTTPException(400, f"subject '{req.subject.strip()}' is too general to name a lesson — every lesson with "
                                 f"this subject shares one folder, so you would get the old lesson back. Type the "
                                 f"topic instead, e.g. 'reading the class chat' or 'passato prossimo'")
    slug = res["slug"]
    # ATLAS PRE-VALIDATION: if depth resolved to 'atlas' but the subject isn't an actual atlas
    # system/alias, the atlas chain would HARD-ABORT (the disease-class-tagged-as-atlas bug). Rather than
    # queue a doomed job, tell the caller so the UI can offer to switch to a systematic deep-dive. (Auto
    # depth-detection no longer mis-routes here — this only fires on an EXPLICIT depth=atlas request.)
    if res["depth"] == "atlas" and (req.subject or "").strip().lower() not in dispatch._atlas_subjects() \
            and not (req.extra or {}).get("force_atlas"):
        return {"ok": False, "needs_switch": True, "subject": req.subject,
                "current_depth": "atlas", "suggested_depth": "systematic",
                "reason": f"'{req.subject}' isn't in the disease-atlas — it's not an organ-system overview, "
                          f"so an atlas lesson can't be built. Generate it as a systematic deep-dive instead?",
                "note": "Re-POST with depth='systematic' to switch, or extra.force_atlas=true to override."}
    # DEDUP by slug (= subject + type/depth). Same subject at a DIFFERENT type has a different slug
    # → allowed (atrial-fib amboss ≠ atrial-fib systematic). Same subject+type is a duplicate.
    if not (req.extra or {}).get("force"):
        # 1) already generated (a lesson.html exists — ready, or viewable-but-audio-pending) → don't remake
        lesson_url = f"/lessons/{slug}/lesson.html"
        if (GEN / slug / "lesson.html").exists():
            ex = next((j for j in JOBS.values() if j.get("slug") == slug and j.get("status") in ("ready", "published")), None)
            if ex:
                jid = ex["id"]
            else:
                job = _job_for_slug(slug, res["domain"]); job.update(status="ready", lesson_url=lesson_url); _save(); jid = job["id"]
            return {"job_id": jid, "slug": slug, "depth": res["depth"], "chain": res["chain_name"],
                    "status": "ready", "lesson_url": lesson_url, "duplicate": True,
                    "note": "already generated — not regenerating (use /regenerate to redo, or bake to finish audio)"}
        # 2) already generating (queued/running) → join that job, don't spawn a twin
        infl = next((j for j in JOBS.values() if j.get("slug") == slug and j.get("status") in ("queued", "running")), None)
        if infl:
            return {"job_id": infl["id"], "slug": slug, "depth": res["depth"], "chain": res["chain_name"],
                    "status": infl.get("status", "running"), "duplicate": True,
                    "note": "already generating — joined the in-flight job"}
        # 3) already FAILED (error/cancelled, no text) → REUSE that job IN PLACE, don't spawn a twin.
        #    Flip it back to queued + re-enqueue, and collapse any duplicate failed rows for this slug
        #    into it — so a retry never leaves both a 'failed' and a 'processing' entry for one lesson.
        failed = [j for j in JOBS.values() if j.get("slug") == slug and j.get("status") in ("error", "cancelled")]
        if failed:
            failed.sort(key=lambda j: j.get("created", ""), reverse=True)
            keep = failed[0]
            for dup in failed[1:]:                       # drop duplicate failed rows for this slug
                JOBS.pop(dup["id"], None)
            keep.update(status="queued", phase="queued (retry)", error=None, started=None, finished=None, lane="text")
            _save()
            _GEN_Q.put(keep)
            return {"job_id": keep["id"], "slug": slug, "depth": res["depth"], "chain": res["chain_name"],
                    "status": "queued", "duplicate": True, "queued_ahead": _GEN_Q.qsize(),
                    "note": "retried the existing failed job in place (no duplicate)"}
    # Serialize insert + a final re-check under the lock so two concurrent identical /generate for a
    # brand-new slug can't BOTH spawn a job (TOCTOU, F6) — the 2nd re-checks and joins the 1st instead.
    with _SUBMIT_LOCK:
        if not (req.extra or {}).get("force"):
            twin = next((j for j in JOBS.values() if j.get("slug") == slug
                         and j.get("status") in ("queued", "running")), None)
            if twin:
                return {"job_id": twin["id"], "slug": slug, "depth": res["depth"], "chain": res["chain_name"],
                        "status": twin.get("status", "queued"), "duplicate": True,
                        "note": "already generating — joined the in-flight job (race-guarded)"}
        jid = uuid.uuid4().hex[:12]
        job = {"id": jid, "created": _now(), "status": "queued", "phase": "queued", "lane": "text",
               **req.model_dump(), "slug": slug, "chain": res["chain_name"], "depth": res["depth"],
               "title": None}   # filled when the chain stamps the lesson
        JOBS[jid] = job
        _save()
        _GEN_Q.put(job)      # enqueue — the bounded worker pool runs it when a slot frees (Chiron owns concurrency)
    return {"job_id": jid, "slug": slug, "depth": res["depth"], "chain": res["chain_name"],
            "status": "queued", "queued_ahead": _GEN_Q.qsize()}


@app.post("/jobs/clear-failed")
def clear_failed():
    """Tidy the Jobs list: drop every FAILED job (error/cancelled with no lesson text on disk). Keeps
    audio-failed (those have viewable text) and anything already generated. Used by the 'Clear failed'
    button after a retry-all — the reuse-on-retry path means live retries won't be swept."""
    removed = [jid for jid, j in list(JOBS.items())
               if j.get("status") in ("error", "cancelled")
               and not (GEN / (j.get("slug") or "") / "lesson.html").exists()]
    for jid in removed:
        JOBS.pop(jid, None)
    _save()
    return {"ok": True, "removed": len(removed)}


@app.post("/jobs/reap")
def jobs_reap():
    """Purge stale/superseded rows so per-lesson state is unambiguous (the root fix for 'stale errors
    that keep popping up'). The UI calls this on jobs-tray open; it also runs at startup."""
    return {"ok": True, "reaped": _reap_stale()}



@app.post("/bake/{ref}")
def bake(ref: str, engine: str = "mac"):
    """Phase 2 of the 2-part flow: bake audio into an existing (viewable) lesson. `ref` = a job id or a
    slug. `engine`: 'mac' (default, serial, free) or 'modal' (concurrent, fast, cloud L4)."""
    slug = _slug_of(ref)
    out = GEN / slug
    if not (out / "lesson.html").exists():
        raise HTTPException(404, f"no viewable lesson for '{slug}' — generate the text first (stage=audio)")
    # refuse if a bake for this slug is already ACTIVE OR QUEUED — two fast clicks must not double-enqueue
    # (which spent Mac time / Modal $ twice). A stale queued job from a lost in-memory queue is re-enqueued
    # by _resume_orphaned_bakes on restart, so we no longer need to let a live 'queued' fall through here.
    infl = _active_job_for_slug(slug)          # any lane: a stage=all text job bakes inline while 'running'
    if infl:
        return {"job_id": infl["id"], "slug": slug, "status": infl.get("status"), "duplicate": True}
    job = _job_for_slug(slug)
    _enqueue_bake(job, engine)
    return {"job_id": job["id"], "slug": slug, "status": "queued", "engine": engine, "queued": _BAKE_Q.qsize()}


@app.post("/bake-all")
def bake_all(engine: str = "mac"):
    """Queue an audio bake for EVERY viewable-but-unbaked lesson (text done, audio incomplete) —
    the batch backfill for quick-preview lessons. `engine='mac'` (default) REFUSES while any TEXT
    generation is running, so bakes never compete with generation for the Mac TTS, and bakes go
    one-at-a-time via the shared bake queue. `engine='modal'` skips that refusal (Modal is cloud —
    it doesn't compete with the Mac) and fans bakes out concurrently."""
    if engine != "modal":
        generating = [j for j in JOBS.values() if j.get("status") == "running"]
        if generating:
            return {"ok": False, "reason": "generation in progress — try again when text lessons finish",
                    "generating": len(generating)}
    seen, queued, skipped = set(), [], []
    for j in JOBS.values():
        slug = j.get("slug")
        if not slug or slug in seen or j.get("status") == "published":
            continue
        seen.add(slug)
        if _active_job_for_slug(slug) or slug in _CANCELLED:
            continue                                   # already in flight (any lane)
        if not (GEN / slug / "lesson.html").exists():
            continue                                   # no viewable text yet
        rec = _recovery(slug)                          # non-blocking (ro, short timeout)
        if rec.get("text") and rec.get("needs_rebake"):
            try:
                job = _job_for_slug(slug)
            except HTTPException as e:
                skipped.append({"slug": slug, "reason": e.detail})
                continue
            _enqueue_bake(job, engine)
            queued.append(slug)
    return {"ok": True, "queued": len(queued), "slugs": queued, "engine": engine, "pending": _BAKE_Q.qsize(),
            "skipped": skipped}


class BakeBatchReq(BaseModel):
    slugs: list[str]
    engine: str = "mac"


@app.post("/bake-batch")
def bake_batch(req: BakeBatchReq):
    """Queue an audio bake for a caller-specified list of slugs (the rebake-all ⚡Fast/🐢Slow selector
    posts here with its exact needs-rebake set + the chosen engine)."""
    queued, skipped = [], []
    for slug in req.slugs:
        if not (GEN / slug / "lesson.html").exists():
            continue                                   # no viewable text yet
        if _active_job_for_slug(slug):
            continue                                   # already in flight (any lane)
        try:
            job = _job_for_slug(slug)
        except HTTPException as e:
            skipped.append({"slug": slug, "reason": e.detail})   # no domain: report, keep going
            continue
        _enqueue_bake(job, req.engine)
        queued.append(slug)
    return {"ok": True, "queued": len(queued), "slugs": queued, "engine": req.engine, "skipped": skipped}


class BakeEstimateReq(BaseModel):
    slugs: list[str]


# measured constants (bench/omnivoice-modal): Modal L4 synth ≈160s/lesson + ~120s local splice;
# Per-CLIP measured rates (a lesson is 9–142 clips, so per-lesson flat rates are badly wrong on a
# heterogeneous backlog — F2). Modal L4 synth ≈1.4s/clip (117 clips=156.6s); Mac MPS ≈6.3s/clip
# (115=720s); local splice/normalize/mp3 ≈2s/clip (both engines). Modal L4 ≈$0.80/hr.
_MODAL_S_PER_CLIP = 1.4
_MAC_S_PER_CLIP = 6.3
_SPLICE_S_PER_CLIP = 2.0
_MODAL_HOURLY_USD = 0.80


@app.post("/bake-estimate")
def bake_estimate(req: BakeEstimateReq):
    """Cost/time estimate for baking `slugs` — powers the ⚡Fast confirm dialog (cost-transparent
    before spending real money on Modal)."""
    import math
    n_lessons = len(req.slugs)
    def _segs(slug: str) -> int:
        # SEGMENTS are the synth unit (a section = many segments); clips_total counts sections, which
        # undercounts synth cost ~10x. Count segments from audio-scripts.json.
        try:
            d = json.loads((GEN / slug / "audio-scripts.json").read_text())
            n = sum(len(v) for v in (d.get("sections") or {}).values() if isinstance(v, list))
            for k in ("summary", "shortened"):
                if isinstance(d.get(k), list):
                    n += len(d[k])
            return n or 12
        except Exception:
            return (_recovery(slug).get("clips_total", 0) or 1) * 13   # ~13 segments/section fallback
    n_clips = sum(_segs(slug) for slug in req.slugs)
    conc = min(_MODAL_CONC, max(1, n_lessons))
    est_usd = round(n_clips * _MODAL_S_PER_CLIP / 3600 * _MODAL_HOURLY_USD, 2)           # GPU-seconds → real $
    # modal: total work (synth+splice) spread across `conc` concurrent orchestrators
    est_wall_min_modal = math.ceil(n_clips * (_MODAL_S_PER_CLIP + _SPLICE_S_PER_CLIP) / conc / 60) if n_clips else 0
    # mac: serial — one clip at a time on the single sidecar (+ local splice)
    est_wall_min_mac = round(n_clips * (_MAC_S_PER_CLIP + _SPLICE_S_PER_CLIP) / 60) if n_clips else 0
    return {"n_lessons": n_lessons, "n_clips": n_clips, "est_usd": est_usd,
            "est_wall_min_mac": est_wall_min_mac, "est_wall_min_modal": est_wall_min_modal}


@app.get("/jobs/{ref}/steps")
def job_steps(ref: str):
    """The rich generation timeline for a lesson: parent phases + nested PromptChain events, reduced
    from steps.jsonl (written by the chain via obs.py). Prepopulates from disk → any device, any time."""
    import datetime as _dt
    slug = _slug_of(ref)
    out = GEN / slug
    job = next((j for j in JOBS.values() if j.get("slug") == slug), None)
    status = (job or {}).get("status") or ("ready" if (out / "lesson.html").exists() else "running")
    finished = status in ("ready", "published", "error", "audio-failed", "done")
    sp = out / "steps.jsonl"
    if not sp.exists() and (GEN / f"{slug}-plan" / "steps.jsonl").exists():     # a Pimsleur season plans in <slug>-plan/
        sp = GEN / f"{slug}-plan" / "steps.jsonl"

    def _parse(ts):
        try: return _dt.datetime.fromisoformat(ts)
        except Exception: return None

    if sp.exists():
        phases, cur = [], {}
        for line in sp.read_text(errors="ignore").splitlines():
            if not line.strip():
                continue
            try: r = json.loads(line)
            except Exception: continue
            if r.get("kind") == "phase":
                nm = r.get("name")
                if r.get("status") == "start":
                    ph = {"name": nm, "status": "running", "started": r.get("ts"), "ended": None, "events": []}
                    phases.append(ph); cur[nm] = ph
                elif nm in cur:
                    cur[nm]["ended"] = r.get("ts"); cur[nm]["status"] = "done"
            elif r.get("kind") == "event":
                ph = cur.get(r.get("phase")) or (phases[-1] if phases else None)
                if not ph:
                    ph = {"name": r.get("phase") or "…", "status": "running", "started": r.get("ts"), "ended": None, "events": []}
                    phases.append(ph); cur[r.get("phase")] = ph
                md = r.get("metadata") or {}
                ph["events"].append({"event_type": r.get("event_type"), "model": r.get("model_name"),
                                     "instruction": r.get("step_instruction"), "tokens": md.get("tokens_used"),
                                     "ms": md.get("execution_time_ms"), "error": md.get("error"), "ts": r.get("ts")})
        for ph in phases:
            st, en = _parse(ph.get("started")), _parse(ph.get("ended"))
            ph["seconds"] = round((en - st).total_seconds()) if (st and en) else None
            if ph["status"] == "running" and finished:
                ph["status"] = "error" if status in ("error", "audio-failed") else "done"
        return {"slug": slug, "status": status, "running": not finished, "source": "steps", "phases": phases}

    # fallback: no steps.jsonl (older / just-started job) → one coarse phase from the log
    coarse = _derive_phase(STATE / f"{(job or {}).get('id', '')}.log", status) if job else status
    return {"slug": slug, "status": status, "running": not finished, "source": "log",
            "phases": [{"name": coarse, "status": "done" if finished else "running", "seconds": None, "events": []}]}


@app.get("/jobs/{ref}/recovery")
def job_recovery(ref: str):
    """What already exists for a lesson (text / clips done-of-total) so a retry reuses it — queried
    from the per-lesson SQLite. Drives the 🔥 needs-rebake pill + smart Retry."""
    return _recovery(_slug_of(ref))


@app.get("/jobs")
def jobs():
    items = sorted(JOBS.values(), key=lambda j: j.get("created", ""), reverse=True)
    changed = False
    for j in items:
        changed = _enrich_job(j, stamp=True) or changed
    if changed:
        _save()
    return {"jobs": items}


@app.get("/activity")
def activity(limit: int = 100):
    """The Activity feed — every generation (active + historical) with timing, for the Activity page.
    Resilient to the app closing: this is disk-backed, so a job started hours ago still shows here."""
    items = sorted(JOBS.values(), key=lambda j: j.get("created", ""), reverse=True)[:limit]
    changed = False
    for j in items:
        changed = _enrich_job(j, stamp=True) or changed
    if changed:
        _save()
    active = [j for j in items if j.get("status") in ("queued", "running", "baking")]
    history = [j for j in items if j.get("status") not in ("queued", "running", "baking")]
    # NOTE: recovery (text?/clips) is fetched LAZILY per-row by the client via /jobs/{slug}/recovery —
    # NOT here, so /activity stays fast (was hanging on 24 SQLite reads/poll when a db was mid-bake locked).
    # REBAKE LANE — its own queue/worker (independent of text-gen's _GEN_Q). Surfaced separately so the UI
    # can show the second lane. Counted over ALL JOBS (not the 100-item window) so depth is authoritative.
    # Count from JOB status/lane (NOT _BAKE_Q.qsize(), which still counts a cancelled-but-not-yet-popped
    # slug → overcount, F7). A bake is lane=='bake'; mac vs modal by engine; only 'queued' is pending.
    _baking = [j for j in JOBS.values() if j.get("status") == "baking"]
    _mac_q = [j for j in JOBS.values() if j.get("lane") == "bake"
              and j.get("engine") != "modal" and j.get("status") == "queued"]
    _modal_pending = [j for j in JOBS.values() if j.get("lane") == "bake"
                      and j.get("engine") == "modal" and j.get("status") == "queued"]
    bake = {"mac_queued": len(_mac_q),
            "modal_pending": len(_modal_pending),
            "running": [{"slug": j.get("slug"), "engine": j.get("engine", "mac")} for j in _baking],
            # FULL list of every queued bake (over ALL jobs, NOT the 100-item window) so the UI can LIST them
            # instead of hiding N behind a bare count — a queued lesson must always be visible + actionable.
            "queued": [{"id": j.get("id"), "slug": j.get("slug"), "engine": j.get("engine", "mac"),
                        "domain": j.get("domain"), "subject": j.get("subject")} for j in (_mac_q + _modal_pending)]}
    # TRUE per-LESSON counts (dedup by slug): a lesson only counts as "failed" if NO row for it ever
    # reached a better state. A stale 'error' row left over from an attempt that later succeeded on retry
    # must NOT inflate the failure count (that made "3 real failures" read as "23 failing").
    # rebake-pending: the text is finished and only the audio waits, so it is not a generation error.
    _rk = {"published": 6, "ready": 5, "running": 4, "baking": 4, "queued": 3, "audio-failed": 2, "rebake-pending": 2,
           "cancelled": 1, "error": 0}
    _best = {}
    for j in JOBS.values():
        sl = j.get("slug")
        if not sl:
            continue
        r = _rk.get(j.get("status"), 0)
        if sl not in _best or r > _best[sl]:
            _best[sl] = r
    _sup = _superseded_map()
    _true_err = sum(1 for sl, r in _best.items() if r == 0 and sl not in _sup)
    _true_done = sum(1 for r in _best.values() if r >= 5)   # ready or published
    return {"active": active, "history": history, "paused": _GEN_PAUSED, "pool": list(_PRIMARY_POOL),
            "resolved": _resolved_pool(), "local_model": _LOCAL_MODEL, "bake": bake,
            "counts": {"active": len(active), "done": _true_done, "error": _true_err,
                       "superseded": sum(1 for sl, r in _best.items() if r == 0 and sl in _sup)}}


@app.get("/superseded")
def superseded_list():
    """Every failed lesson marked as covered by another finished lesson."""
    return _superseded_map()


@app.post("/superseded/{slug}")
def superseded_set(slug: str, by: str, note: str = ""):
    """Mark `slug` as covered by the finished lesson `by`. `by` must have a lesson page. by='' removes the mark."""
    m = _superseded_map()
    if not by:
        m.pop(slug, None)
    else:
        if by == slug or not (GEN / by / "lesson.html").exists():
            raise HTTPException(400, f"'{by}' is not a finished lesson (no lesson.html)")
        m[slug] = {"by": by, "note": note, "approved": time.strftime("%Y-%m-%d")}
    SUPERSEDED.parent.mkdir(parents=True, exist_ok=True)
    tmp = SUPERSEDED.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, indent=2, sort_keys=True))
    tmp.replace(SUPERSEDED)
    return {"slug": slug, "superseded_by": m.get(slug, {}).get("by")}


@app.post("/gen/pause")
def gen_pause():
    global _GEN_PAUSED
    _GEN_PAUSED = True
    return {"paused": True, "queued": _GEN_Q.qsize()}


@app.post("/gen/resume")
def gen_resume():
    global _GEN_PAUSED
    _GEN_PAUSED = False
    return {"paused": False, "queued": _GEN_Q.qsize()}


@app.get("/gen/status")
def gen_status():
    return {"paused": _GEN_PAUSED, "queued": _GEN_Q.qsize(), "pool": list(_PRIMARY_POOL),
            "conc": GEN_CONC, "local_model": _LOCAL_MODEL}


class RotationReq(BaseModel):
    pool: list[str]


def _resolved_pool() -> dict:
    """alias/name -> the live model it runs on right now (memoized per process; probes are cached on disk)."""
    try:
        return {m: chiron_models.resolve(m) for m in _PRIMARY_POOL}
    except Exception as e:
        return {"error": str(e)}


@app.get("/models")
def models_status():
    """Machine-readable model state: catalog age, what each family alias resolves to, probe results."""
    return {**chiron_models.status(), "pool": list(_PRIMARY_POOL), "resolved": _resolved_pool()}


@app.get("/gen/rotation")
def gen_rotation():
    """Current provider-rotation pool the round-robin primary picks from (R-PROVIDER-OVERRIDE)."""
    return {"pool": list(_PRIMARY_POOL), "conc": GEN_CONC}


@app.post("/gen/rotation")
def set_rotation(req: RotationReq):
    """Runtime override of the primary-provider rotation pool — lets the operator pin generation to a
    subset of models (e.g. drop the paid gpt-5-mini) without restarting the server. Mutates _PRIMARY_POOL
    IN PLACE (list is captured by closure in _next_primary) and resets the round-robin index to 0."""
    pool = [m.strip() for m in (req.pool or []) if m and m.strip()]
    if not pool:
        raise HTTPException(400, "pool must have at least one model")
    with _PRIMARY_LOCK:
        _PRIMARY_POOL[:] = pool
        _PRIMARY_I[0] = 0
    return {"pool": list(_PRIMARY_POOL), "conc": GEN_CONC}


@app.post("/retry/{jid}")
def retry(jid: str):
    """Re-fire a FAILED job with its original params. Refuses if the lesson already generated —
    a completed/accepted lesson is never redone (the caller should Preview/Accept it instead)."""
    j = _get(jid)
    if j.get("status") in ("ready", "published"):
        raise HTTPException(409, "already generated — a completed lesson is never redone")
    try:
        res = dispatch.resolve(j.get("domain", "medicine"), j.get("depth"), j["subject"],
                               j.get("subject_type"), j.get("extra") or {})
    except SystemExit as e:
        raise HTTPException(400, str(e))
    with _SUBMIT_LOCK:                 # check + insert together, so a double tap cannot start two runs
        busy = _active_job_for_slug(res["slug"]) or _active_job_for_slug(j.get("slug"))
        if busy:
            raise _busy(busy)
        nid = uuid.uuid4().hex[:12]
        job = {"id": nid, "created": _now(), "status": "queued", "phase": "queued",
               "domain": j.get("domain", "medicine"), "subject": j["subject"], "depth": res["depth"],
               "subject_type": j.get("subject_type"), "grounding": j.get("grounding"),
               "images": j.get("images"), "stage": j.get("stage", "all"),
               "source": j.get("source"), "source_ref": j.get("source_ref"), "extra": j.get("extra") or {},
               "slug": res["slug"], "chain": res["chain_name"], "retry_of": jid}
        JOBS[nid] = job
        _save()
    _GEN_Q.put(job)                    # the bounded worker pool runs it (GEN_CONC), like /generate
    return {"job_id": nid, "slug": res["slug"], "status": "queued"}


@app.post("/cancel/{ref}")
def cancel(ref: str):
    """Stop an in-flight job — generating, queued-for-bake, or baking. Kills the subprocess (or
    de-queues it) but KEEPS the lesson text, so a partially-done lesson stays viewable + rebakeable."""
    slug = JOBS[ref]["slug"] if ref in JOBS else ref
    job = JOBS.get(ref) or next((j for j in JOBS.values() if j.get("slug") == slug
                                 and j.get("status") in ("queued", "running", "baking")), None)
    if not job:
        return {"ok": False, "error": "no active job for that ref"}
    st, pid, killed = job.get("status"), job.get("pid"), False
    if st in ("running", "baking") and pid:                 # a live subprocess → SIGTERM its whole group
        try:                                                # F1: killpg reaches the python Modal-bridge child too
            os.killpg(os.getpgid(int(pid)), signal.SIGTERM); killed = True
        except (ProcessLookupError, ValueError):
            pass
        except Exception:
            try:
                os.kill(int(pid), signal.SIGTERM); killed = True   # fallback: no process group
            except Exception:
                pass
    # F1: also flag the slug cancelled so a Modal-pool worker that hasn't started yet skips it (see _run_bake)
    _CANCELLED.add(job.get("slug") or slug)
    job["cancelled"] = True                                 # the generation retry loop stops on this flag
    if st == "queued":                                      # sitting in the bake queue → worker skips it on pop
        _CANCELLED.add(job.get("slug") or slug)
    lesson = GEN / (job.get("slug") or slug) / "lesson.html"
    job.update(status="audio-failed" if lesson.exists() else "cancelled",
               phase="cancelled", finished=_now())
    _save()
    return {"ok": True, "slug": job.get("slug") or slug, "killed": killed, "status": job["status"]}


@app.post("/register")
def register(req: RegisterReq):
    """Record/update an externally-run generation in the shared journal (Phase-2 hook — a CLI/Claude Code
    run POSTs status=running at start, then the same job_id with status=ready|error at the end)."""
    jid = req.job_id or ("ext-" + uuid.uuid4().hex[:10])
    j = JOBS.get(jid) or {"id": jid, "created": _now(), "started": _now(), "external": True}
    j.update({k: v for k, v in req.model_dump().items() if v is not None and k != "job_id"})
    j["external"] = True
    if req.status in ("ready", "published", "error"):
        j.setdefault("finished", _now())
    JOBS[jid] = j
    _save()
    return {"job_id": jid, "ok": True}


@app.get("/jobs/{jid}")
def job_status(jid: str):
    j = _get(jid)
    log = STATE / f"{jid}.log"
    tail = "\n".join(log.read_text(errors="ignore").splitlines()[-80:]) if log.exists() else ""
    if _enrich_job(j, stamp=True):
        _save()
    return {**j, "log_tail": tail}


@app.post("/accept/{ref}")
def accept(ref: str):
    """ref = a job id OR a lesson slug (the library is slug-centric). Flip chiron.json → published."""
    slug = _slug_of(ref)
    out = GEN / slug
    if not (out / "lesson.html").exists():
        raise HTTPException(409, "lesson not built yet")
    p = out / "chiron.json"
    prior = {}             # capture caller provenance BEFORE bundling (the bundler regenerates chiron.json fresh)
    if p.exists():
        try:
            prior = json.loads(p.read_text())
        except Exception:
            prior = {}
    _bundle_lesson(slug)   # package → .chiron (this REGENERATES chiron.json as the chiron/1 manifest — no status)
    cj = {}                # so stamp status AFTER bundling, merging onto the manifest the bundler wrote
    if p.exists():
        try:
            cj = json.loads(p.read_text())
        except Exception:
            cj = {}
    cj.update(status="published", accepted=_now())
    if not cj.get("subject"):            # the bundler drops subject; restore the REAL one, never the slug
        subj = prior.get("subject") or next((j.get("subject") for j in JOBS.values()
                                             if j.get("slug") == slug and j.get("subject")
                                             and j.get("subject") != slug), None)
        if subj and subj != slug:
            cj["subject"] = subj
    for k in ("source", "source_ref"):   # provenance the bundler DROPS (empty on cj) → fill from prior
        if prior.get(k) and not cj.get(k):
            cj[k] = prior[k]
    # classification the bundler REGENERATES to a default ('medicine') → prior MUST win here, not just
    # fill-if-empty. Without this, publishing an episode reset domain 'italian' → 'medicine', so the
    # Italian video lessons dropped out of the app's Italian chip and into the 300+ medicine pile.
    for k in ("domain", "tags", "level", "title"):
        if prior.get(k):
            cj[k] = prior[k]
    p.write_text(json.dumps(cj, indent=2))
    _rebuild_catalog()     # re-index → picks up published status + bundle=true/sizeMB from disk
    # flip EVERY job for this slug → published (accept is called with the slug, not a job-id, and there
    # may be several old retry/rebake job records for it) — so the row actually clears from the activity.
    for j in JOBS.values():
        if j.get("slug") == slug:
            j["status"] = "published"
    _save()
    # unify into the central Postgres corpus (best-effort — never block an accept on the DB)
    corpus = {"ok": False}
    try:
        migrated = _migrate_lesson_to_corpus(slug)
        ver = _verify_migration(slug)
        corpus = {"ok": True, "migrated": migrated, "verified": ver["verified"]}
        # SUNSET is held: accepted lessons still write to the local SQLite until the player POSTs to the
        # corpus API. Delete only when explicitly enabled AND verified (avoids nuking a live store).
        if ver["verified"] and os.environ.get("CHIRON_SUNSET_ON_ACCEPT") == "1":
            corpus["sunset"] = _sunset_sqlite(slug)
    except Exception as e:
        corpus = {"ok": False, "error": str(e)[:200]}
    return {"ok": True, "slug": slug, "status": "published", "corpus": corpus}


@app.post("/corpus/migrate/{ref}")
def corpus_migrate(ref: str):
    slug = _slug_of(ref)
    return {"slug": slug, "migrated": _migrate_lesson_to_corpus(slug), **_verify_migration(slug)}


@app.post("/corpus/sunset/{ref}")
def corpus_sunset(ref: str):
    """Delete a lesson's per-lesson SQLite — GATED on a verified migration. Manual/explicit only."""
    slug = _slug_of(ref)
    ver = _verify_migration(slug)
    if not ver["verified"]:
        raise HTTPException(409, "migration not verified — refusing to sunset")
    return {"slug": slug, "verified": True, **_sunset_sqlite(slug)}


class ImageIn(BaseModel):
    url: str                              # the origin image URL (retrieved, never generated)
    concept: str | None = None           # what it illustrates (the highlighted term)
    caption: str | None = None
    kind: str | None = None              # radiograph|derm-sign|ecg|pathway|mechanism|algorithm|figure
    source_url: str | None = None        # origin page (provenance)
    source_domain: str | None = None
    license: str | None = None
    engine: str | None = None
    width: int | None = None
    height: int | None = None


class ImageKeepIn(BaseModel):
    images: list[ImageIn]                 # the ones the learner ⭐-kept from the grid
    lesson_slug: str | None = None
    section_id: str | None = None


@app.post("/images/keep")
def images_keep(b: ImageKeepIn):
    """⭐ Persist the images the learner kept from the highlight grid: each → content-addressed
    asset store (dedup) + an images row (provenance) + a kind=image capture so it flows into the
    Captures browser / decompose / train. Retrieved images only — nothing fabricated."""
    if not b.images:
        raise HTTPException(400, "no images")
    _ensure_images_schema(); _ensure_capture_schema()
    kept, errors = [], []
    for im in b.images:
        try:
            cap_id = None
            with _pg() as pg:
                cur = pg.cursor()
                cur.execute("""insert into captured_items
                      (kind,text,question,source_answer,surrounding_text,lesson_slug,section_id,concept,model,source)
                      values ('image',%s,%s,%s,%s,%s,%s,%s,%s,'tutor-image') returning id""",
                    ((im.concept or im.caption or "image")[:400], None, (im.caption or ""),
                     (im.source_url or im.url), b.lesson_slug, b.section_id, im.concept, im.engine))
                cap_id = cur.fetchone()[0]
            r = _store_image(im.url, {
                "concept": im.concept, "caption": im.caption, "kind": im.kind,
                "source_url": im.source_url or im.url, "source_domain": im.source_domain,
                "license": im.license, "engine": im.engine, "width": im.width, "height": im.height,
                "capture_id": cap_id})
            kept.append({"sha": r["sha"], "id": r["id"], "capture_id": cap_id, "deduped": r["deduped"]})
        except Exception as e:
            errors.append({"url": im.url[:80], "error": str(e)})
    unprocessed = 0
    try:
        with _pg() as pg:
            cur = pg.cursor(); cur.execute("select count(*) from captured_items where processed_at is null")
            unprocessed = cur.fetchone()[0]
    except Exception:
        pass
    return {"ok": True, "kept": kept, "errors": errors, "unprocessed": unprocessed}


@app.get("/images/{sha}")
def image_bytes(sha: str):
    """Serve a stored image by sha (the grid/lesson references bytes we already hold)."""
    import glob
    from fastapi.responses import FileResponse
    hits = glob.glob(str(IMG_STORE / (sha + ".*")))
    if not hits:
        raise HTTPException(404, "not stored")
    return FileResponse(hits[0])


class CaptureIn(BaseModel):
    kind: str = "answer"                 # term | answer | note
    text: str                            # the handle (the term, or a short title)
    question: str | None = None
    source_answer: str | None = None
    surrounding_text: str | None = None  # PROVENANCE — the section it came from
    lesson_slug: str | None = None
    section_id: str | None = None
    concept: str | None = None
    model: str | None = None
    source: str | None = "tutor"


@app.post("/capture")
def capture(c: CaptureIn):
    """⭐/🖉 one-click capture → captured_items. Fire-and-forget from the lesson: must be fast and
    must never interrupt study. Stores PROVENANCE (question + answer + section) so the downstream
    card/MCQ/lesson generators have something worth generating from."""
    if not (c.text or "").strip():
        raise HTTPException(400, "empty capture")
    _ensure_capture_schema()
    with _pg() as pg:
        cur = pg.cursor()
        cur.execute("""insert into captured_items
              (kind,text,question,source_answer,surrounding_text,lesson_slug,section_id,concept,model,source)
              values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                    (c.kind, c.text.strip()[:400], c.question, c.source_answer,
                     (c.surrounding_text or "")[:4000], c.lesson_slug, c.section_id,
                     c.concept, c.model, c.source))
        new_id = cur.fetchone()[0]
        cur.execute("select count(*) from captured_items where processed_at is null")
        unprocessed = cur.fetchone()[0]
    return {"ok": True, "id": new_id, "unprocessed": unprocessed}


@app.get("/captures")
def captures(slug: str | None = None, q: str | None = None, unprocessed: bool = False, limit: int = 100):
    """Browse/search everything ever flagged — the inbox. `q` = Postgres FTS across the term, the
    question and the answer (so 'biliary vomiting' finds it months later)."""
    _ensure_capture_schema()
    where, args = [], []
    if slug:
        where.append("lesson_slug = %s"); args.append(slug)
    if unprocessed:
        where.append("processed_at is null")
    if q:
        where.append("to_tsvector('english', coalesce(text,'') || ' ' || coalesce(question,'') || ' ' "
                     "|| coalesce(source_answer,'')) @@ plainto_tsquery('english', %s)")
        args.append(q)
    sql = ("select id,kind,text,question,lesson_slug,section_id,concept,source,"
           "created_at,processed_at from captured_items"
           + (" where " + " and ".join(where) if where else "")
           + " order by created_at desc limit %s")
    args.append(max(1, min(limit, 500)))
    with _pg() as pg:
        cur = pg.cursor()
        cur.execute(sql, args)
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        cur.execute("select count(*) from captured_items where processed_at is null")
        unproc = cur.fetchone()[0]
    for r in rows:
        for k in ("created_at", "processed_at"):
            if r.get(k):
                r[k] = r[k].isoformat()
    return {"items": rows, "count": len(rows), "unprocessed": unproc}


@app.get("/captures/{cid}")
def capture_detail(cid: int):
    """Full detail for the browser's expand view — the whole captured answer + its provenance."""
    _ensure_capture_schema()
    with _pg() as pg:
        cur = pg.cursor()
        cur.execute("select id,kind,text,question,source_answer,surrounding_text,lesson_slug,"
                    "section_id,concept,model,source,created_at,processed_at from captured_items where id=%s", (cid,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "not found")
        cols = [d[0] for d in cur.description]
    r = dict(zip(cols, row))
    for k in ("created_at", "processed_at"):
        if r.get(k):
            r[k] = r[k].isoformat()
    return r


@app.delete("/captures/{cid}")
def capture_delete(cid: int):
    """Dismiss a capture (the inbox needs a delete or it can't be curated)."""
    _ensure_capture_schema()
    with _pg() as pg:
        pg.cursor().execute("delete from captured_items where id=%s", (cid,))
    return {"ok": True, "deleted": cid}


TUTOR_URL = os.environ.get("CHIRON_TUTOR_URL", "http://127.0.0.1:8912")


def _tutor_post(path: str, body: dict, timeout: int = 180) -> dict:
    req = urllib.request.Request(TUTOR_URL.rstrip("/") + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read())


def _spine_dispatch(note, question, concept, slug, section_id, ids, kind="cards"):
    """capture(s) → 🧬 spine → a generator (cards|mcqs|train) → (cards land in the lesson SR rotation) →
    drain the inbox. Shared by single- and batch-dispatch; kind picks the destination."""
    spine = _tutor_post("/decompose", {"note": note, "question": question or "", "concept": concept or ""})
    if not spine.get("topics"):
        raise HTTPException(502, f"decompose produced nothing: {spine.get('error','')}")
    payload = {"topics": spine["topics"], "discriminators": spine.get("discriminators") or [], "concept": concept or ""}
    result, written = {}, 0
    if kind == "cards":
        made = _tutor_post("/cards", payload); made_cards = made.get("cards") or []
        if not made_cards:
            raise HTTPException(502, "card generation produced nothing")
        # ONE memory system. These used to land in the lesson's own SQLite
        # rotation, which meant a card made from an answer was scheduled by
        # Chiron while every other Italian card the user owns is scheduled by
        # Anki — two schedulers, and no way to see a day's real workload in one
        # place. Generated cards now go to Anki like the rest.
        import anki as _anki
        tags = ["ask"]
        if slug:
            tags.append(f"lesson:{slug}")
        if section_id:
            tags.append(f"section:{section_id}")
        # NO concept: tag. It comes from the cited lesson's `subject` facet, and
        # that facet is unreliable — 242 of 338 lessons are labelled "General",
        # and a question about torace vs petto got tagged
        # concept:vascular-aortic-disease from a tangential citation. A wrong
        # tag is worse than none: it is searchable, so it actively misleads.
        try:
            wrote = _anki.add_notes(made_cards, tags=tags)
        except _anki.AnkiUnavailable as e:
            # Loud, not silent. A card the learner believes exists but does not
            # is worse than a refused capture — they find out at review time.
            raise HTTPException(503, f"Anki is not reachable, so the card was not saved: {e}")
        written = wrote.get("added", 0)
        result = {"cards": made_cards, "anki": wrote}
    elif kind == "mcqs":
        result = {"mcqs": (_tutor_post("/mcqs", payload).get("mcqs") or [])}
        if not result["mcqs"]: raise HTTPException(502, "mcq generation produced nothing")
    elif kind == "train":
        tr = _tutor_post("/train", payload)
        if not tr.get("steps"): raise HTTPException(502, "train generation produced nothing")
        result = {"train": tr}
    elif kind == "lesson":
        # 📚 the heavy escalation — a full Chiron lesson (+ audio) on the concept, via the EXISTING
        # generation pipeline. The spine seeds it as grounding so the lesson is built around the exact
        # seams the learner flagged, not a cold LLM-guessed structure.
        seed = "Structure this lesson around these teaching seams and boundaries:\n" + json.dumps(payload, ensure_ascii=False)
        jr = generate(GenReq(subject=(concept or "review topic"), domain="medicine",
                             grounding=seed, source="tutor-capture", source_ref=slug, stage="all"))
        result = {"lesson_job": jr}
    else:
        raise HTTPException(400, f"unknown kind: {kind}")
    if ids:
        with _pg() as pg:
            pg.cursor().execute("update captured_items set processed_at=now() where id = any(%s)", (list(ids),))
    return {"ok": True, "kind": kind, "captures": list(ids), "topics": len(spine["topics"]),
            "discriminators": len(spine.get("discriminators") or []), "written_to_sr": written, **result}


def _spine_to_sr(note, question, concept, slug, section_id, ids):
    return _spine_dispatch(note, question, concept, slug, section_id, ids, "cards")


class BatchIn(BaseModel):
    ids: list[int]
    kind: str = "cards"   # cards | mcqs | train


@app.post("/captures/cards")
def captures_to_cards_batch(b: BatchIn):
    """🎴 BATCH dispatch — N selected pills/notes → ONE coherent card set. Highlighting five terms and
    sending them together must yield a set that knows they're related, never five disconnected cards:
    the relationships between the terms are half the learning."""
    if not b.ids:
        raise HTTPException(400, "no ids")
    _ensure_capture_schema()
    with _pg() as pg:
        cur = pg.cursor()
        cur.execute("select id,kind,text,question,source_answer,surrounding_text,concept,lesson_slug,"
                    "section_id from captured_items where id = any(%s) order by id", (b.ids,))
        rows = cur.fetchall()
    if not rows:
        raise HTTPException(404, "no such captures")
    terms = [r[2] for r in rows]
    parts = ["The learner flagged these while studying — teach them AS A CONNECTED SET:",
             "\n".join("- " + t for t in terms)]
    ctx = next((r[5] for r in rows if r[5]), None)
    ans = "\n\n".join(dict.fromkeys([r[4] for r in rows if r[4]]))     # dedup, keep order
    if ctx:
        parts.append("\nContext they were reading:\n" + ctx[:2500])
    if ans:
        parts.append("\nThe explanation that taught them:\n" + ans[:5000])
    concept = ", ".join(dict.fromkeys([r[6] for r in rows if r[6]])) or ", ".join(terms[:3])
    question = next((r[3] for r in rows if r[3]), "")
    slug = next((r[7] for r in rows if r[7]), None)
    section_id = next((r[8] for r in rows if r[8]), None)
    return _spine_dispatch("\n".join(parts), question, concept, slug, section_id, [r[0] for r in rows], b.kind)


@app.post("/captures/{cid}/cards")
def captured_to_cards(cid: int):
    """🎴 A single captured note → the spine → cards → the lesson's REAL SR rotation.

    This is what makes "I don't want to redo this session to remember it" actually true: the cards
    re-surface on schedule. Cards encode the DISCRIMINATORS (the 'X excludes Y' boundaries), not the
    prose. Marks the capture processed so the inbox drains."""
    _ensure_capture_schema()
    with _pg() as pg:
        cur = pg.cursor()
        cur.execute("select text,question,source_answer,concept,lesson_slug,section_id "
                    "from captured_items where id=%s", (cid,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, f"capture {cid} not found")
    text, question, answer, concept, slug, section_id = row
    return _spine_to_sr(answer or text, question, concept, slug, section_id, [cid])


@app.get("/corpus/status")
def corpus_status():
    """Is the central corpus reachable + row counts (the unification health)."""
    try:
        with _pg() as pg:
            c = pg.cursor()
            n = {}
            for t in ("lessons", "quiz_attempts", "mastery", "sr_cards", "weakness_log"):
                c.execute(f"select count(*) from {t}"); n[t] = c.fetchone()[0]
        return {"ok": True, "counts": n}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


@app.post("/regenerate/{ref}")
def regenerate(ref: str, body: RegenReq):
    """ref = a job id OR a lesson slug. Re-run the same routing, appending the reviewer note to grounding.
    Chapters already written are kept (the chains resume) unless `rewrite` is true. Refuses when the
    lesson is busy, has no recorded subject, or the routing would build a different slug than the
    lesson's own — a regenerate never starts a paid run into a new folder."""
    with _SUBMIT_LOCK:
        job = JOBS.get(ref)
        slug = job.get("slug") if job else ref
        busy = _active_job_for_slug(slug, exclude=job.get("id") if job else None)
        if busy or (job and job.get("status") in _ACTIVE):
            raise _busy(busy or job)
        if job is None:
            job = next((j for j in JOBS.values() if j.get("slug") == slug and j.get("lane") != "bake"
                        and j.get("subject")), None)
        if job is None:
            cj = {}
            p = GEN / slug / "chiron.json"
            if p.exists():
                try:
                    cj = json.loads(p.read_text())
                except Exception:
                    cj = {}
            if not cj.get("subject") or not cj.get("domain") or cj.get("subject") == slug:
                raise HTTPException(409, f"'{slug}' has no recorded subject/domain, so a regenerate cannot "
                                         f"rebuild it in place — generate it fresh from the generate form")
            job = _job_for_slug(slug)
        try:
            res = dispatch.resolve(job.get("domain", "medicine"), job.get("depth"), job.get("subject") or "",
                                   job.get("subject_type"), job.get("extra") or {})
        except SystemExit as e:
            raise HTTPException(400, str(e))
        if res["slug"] != slug:
            raise HTTPException(409, f"regenerate would build '{res['slug']}', not '{slug}' — refused so no "
                                     f"paid run lands in a new folder")
        if body.note:
            job["grounding"] = (job.get("grounding") or "") + f"\n\nReviewer note: {body.note}"
            job["note"] = body.note
        job["rewrite"] = bool(body.rewrite)
        job.pop("cancelled", None)          # a new request on this job; an earlier cancel no longer applies
        job.update(status="queued", phase="queued")
        _save()
    _GEN_Q.put(job)
    kept = "" if body.rewrite else (" Chapters already written are KEPT; the note only shapes parts not yet "
                                    "written, assembly and audio. Send rewrite=true to rewrite them (full paid run).")
    return {"ok": True, "job_id": job["id"], "slug": job["slug"], "status": "queued",
            "rewrite": bool(body.rewrite), "note": ("Regenerating." + kept).strip()}


@app.post("/upload")
async def upload(files: list[UploadFile] = File(...)):
    """Mobile/desktop image capture lands here → saved to disk → returned paths go in /generate `images`."""
    updir = STATE / "uploads"
    updir.mkdir(exist_ok=True)
    paths = []
    for f in files:
        dest = updir / f"{uuid.uuid4().hex[:8]}_{Path(f.filename or 'img').name}"
        dest.write_bytes(await f.read())
        paths.append(str(dest))
    return {"paths": paths}


class SuggestReq(BaseModel):
    images: list = []
    grounding: str | None = None


@app.post("/suggest")
def suggest(req: SuggestReq):
    """Blank-subject helper: OCR the attached photos (cached) → classify → suggested {subject, domain, depth}."""
    parts = []
    for img in req.images or []:
        try:
            md = _ocr_image(img)
            if md and md.strip():
                parts.append(md.strip())
        except Exception:
            pass
    text = "\n\n".join(parts)
    if req.grounding:
        text = (req.grounding + "\n\n" + text).strip()
    if not text.strip():
        raise HTTPException(400, "no readable content to classify")
    try:
        c = _classify(text)
    except Exception as e:
        raise HTTPException(502, f"classify failed: {e}")
    domain = c.get("domain") or "medicine"
    depth = c.get("depth")
    if domain == "medicine" and depth != "drug" and _looks_drug(c.get("subject"), text):
        depth = "drug"   # safety net: a drug-class page → the drug template, whatever the model said
    system = None
    if domain == "medicine":
        try:
            system = _infer_system(c.get("subject") or "")
        except Exception:
            system = None
    return {"subject": c.get("subject"), "domain": domain, "depth": depth, "system": system, "chars": len(text)}


class ResolveReq(BaseModel):
    subject: str = ""
    domain: str = "medicine"
    depth: str | None = None


@app.post("/resolve")
def resolve_preview(req: ResolveReq):
    """Pre-send preview — what the chain will actually get. Infers the medical system from a typed subject."""
    subj = (req.subject or "").strip()
    if not subj:
        raise HTTPException(400, "subject required")
    system = None
    if (req.domain or "medicine") == "medicine":
        try:
            system = _infer_system(subj)
        except Exception:
            system = None
    return {"subject": subj, "domain": req.domain or "medicine", "depth": req.depth, "system": system}


# tutor injection: serve the shared shell/tutor.js + tutor.css at /shell/**, and
# inject <link>/<script> tags into every lesson.html at serve-time so the tutor
# is ONE file the server injects — not copied/assembled per-lesson.
@app.get("/shell/play.js")
async def shell_play_js():
    """The phone app's Ascolta player, served to the web lessons too (shell/web-player.js) — ONE player, one file."""
    return FileResponse(SKILL / "chiron-tauri" / "mobile" / "play.js", media_type="text/javascript")


app.mount("/shell", StaticFiles(directory=str(SKILL / "shell")), name="shell")

# mock oral (OMCeO Italian test): Lucrezia examines by voice — /oral + /api/oral/*
import mock_oral  # noqa: E402
app.include_router(mock_oral.router)

# Sessione: search Anki -> study, production / listening cards with Lucrezia audio, tutor router — /sessione + /api/sessione/*
import sessione  # noqa: E402
app.include_router(sessione.router)

# Mazzi: the Anki deck tree with card counts; a tap drills the deck in Sessione (/mazzi + /api/anki/decks).
import mazzi  # noqa: E402
app.include_router(mazzi.router)

# Videos: the anesthesia video library (/videos + /api/videos, media with Range, on-demand 480p phone copies).
import videos  # noqa: E402
app.include_router(videos.router)

# Pool: words missed in Match Madness -> audio-only listening drills (/ascolto + /api/pool/*).
# CORS is already allow-all above (the phone app's origin is http://tauri.localhost); Chromium's Private Network
# Access preflight additionally wants this header when a non-LAN origin calls a LAN address.
import pool  # noqa: E402
app.include_router(pool.router)

# Match Madness "Il compito": define the words/phrases the decks lack, one batched call (/api/mm/define).
import mm_define  # noqa: E402
app.include_router(mm_define.router)

# Match Madness "Studia nella lezione": which lesson section teaches a word (/api/mm/study). Plain-text ranking, no model.
import mm_study  # noqa: E402
app.include_router(mm_study.router)

# Raccolte: "⭐ Raccogli" collections shared by every device (/raccolte, /api/collections). Its lesson action submits
# through generate() above, so the job shows in Jobs/Activity like any other.
import raccolte  # noqa: E402
app.include_router(raccolte.router)

# Pimsleur from phrases: POST /api/pimsleur/from-phrases starts a season through generate() above (same JOBS, same log).
import pimsleur_jobs  # noqa: E402
app.include_router(pimsleur_jobs.router)

# Dettato: a real recording line by line — listen, type, say it back; Lucrezia judges (/dettato + /api/dettato/*).
import dettato  # noqa: E402
app.include_router(dettato.router)

# Ask phrase coach: the Come si dice mode's chain behind an Ollama-compatible /ask/phrase/api/* (chat, tags, show).
import phrase_coach  # noqa: E402
app.include_router(phrase_coach.router)

# Practice-exam grading (OMCeO Ordine simulator lesson): /api/exam/grade via the Claude CLI, tools off.
import exam_grade  # noqa: E402
app.include_router(exam_grade.router)
raccolte.GENERATE = lambda d: generate(GenReq(**d))
pimsleur_jobs.SUBMIT = lambda d: generate(GenReq(**d))
pimsleur_jobs.JOBS = JOBS
pimsleur_jobs.ORIGIN_OK = lambda request: _anki_origin_ok(request)

# Lesson companion: per-lesson Anki / Pimsleur / Match Madness status and the on-demand actions behind lesson-actions.js.
import lesson_links  # noqa: E402
app.include_router(lesson_links.router)
lesson_links.JOBS = JOBS
lesson_links.ORIGIN_OK = lambda request: _anki_origin_ok(request)

# Live drill: POST /api/pimsleur/live makes the lines in the background while the Ask page plays the earlier ones.
import pimsleur_live  # noqa: E402
app.include_router(pimsleur_live.router)
import running  # noqa: E402


@app.get("/running")
def running_now():
    """Everything the server is working on right now (lessons, Pimsleur seasons, phrase answers, live-drill audio,
    dictation builds) plus the jobs that finished in the last few minutes. Every page and the phone poll this."""
    jobs = list(JOBS.values())
    for j in jobs:
        if j.get("status") in running.LIVE:
            _enrich_job(j, stamp=False)
    mono = phrase_coach.STORE.clock()
    runs = [{"id": r.id, "user": r.user, "status": r.status, "age_s": mono - r.started}
            for r in list(phrase_coach.STORE.runs.values())]
    with pimsleur_live._LOCK:
        live = [dict(s) for s in pimsleur_live._SESSIONS.values()]
    return running.collect(jobs, runs, live, list(dettato.BUILD_JOBS.values()), time.time())
pimsleur_live.ORIGIN_OK = lambda request: _anki_origin_ok(request)
threading.Thread(target=lambda: mm_study._load(), daemon=True, name="mm-study-warm").start()   # first tap must not pay the ~4 s index load


# ── prompt ledger — every model call's full prompt + response (chains/ledger.py) ───────────────
LEDGER_LOAD_EVERY_S = 300


def _ledger_loader() -> None:
    while True:
        time.sleep(LEDGER_LOAD_EVERY_S)
        try:
            ledger.load_to_pg()
        except Exception as e:                      # Postgres down must not take the server with it
            print(f"[ledger] periodic load failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


threading.Thread(target=_ledger_loader, daemon=True, name="ledger-loader").start()


def _loopback_only(request: Request) -> None:
    """The ledger holds full prompts, so only clients on this machine may read it."""
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, f"/api/ledger is loopback-only (client {host or 'unknown'} refused)")


@app.get("/api/ledger")
def api_ledger(request: Request, source: str = "", since: str = "", until: str = "", session: str = "",
               lesson: str = "", q: str = "", limit: int = 50):
    """Prompt-ledger records, newest first. Loads any new JSONL lines into Postgres first (incremental)."""
    _loopback_only(request)
    limit = max(1, min(int(limit), 500))
    where, args = [], []
    for col, val in (("source", source), ("session_id", session), ("lesson_id", lesson)):
        if val:
            where.append(f"{col} = %s"); args.append(val)
    if since:
        where.append("ts >= %s"); args.append(since)
    if until:
        where.append("ts <= %s"); args.append(until)
    if q:
        where.append("(prompt ilike %s or response ilike %s)"); args += [f"%{q}%"] * 2
    sql = f"select * from {ledger.TABLE}" + (" where " + " and ".join(where) if where else "") + " order by ts desc limit %s"
    try:
        from psycopg.rows import dict_row
        conn = ledger.pg_connect()
        try:
            loaded = ledger.load_to_pg(conn)
            items = conn.cursor(row_factory=dict_row).execute(sql, args + [limit]).fetchall()
        finally:
            conn.close()
    except Exception as e:
        print(f"[ledger] /api/ledger failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return JSONResponse({"error": f"{type(e).__name__}: {e}"[:500]}, status_code=503)
    for it in items:
        it["ts"] = it["ts"].isoformat()
    return {"items": items, "loaded": loaded}


@app.get("/api/ledger/status")
def api_ledger_status(request: Request):
    _loopback_only(request)
    return ledger.status()


@app.middleware("http")
async def _pool_private_network(request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/api/pool"):
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
    return resp


# {slug:path}: library ids can be nested (chiron-medicina-italiana/situazioni/<x>); a one-segment {slug} let those
# fall through to the static mount, unpatched (found 2026-10-18).
def _flat_to_nested(slug: str) -> str | None:
    """Nested lesson id whose flattened form (slashes -> dashes) is `slug`, from the library index; None if none."""
    try:
        idx = json.loads((GEN / "chiron-library" / "library.index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    items = idx.get("lessons") or idx.get("items") or idx
    items = list(items.values()) if isinstance(items, dict) else items
    for it in items if isinstance(items, list) else []:
        lid = isinstance(it, dict) and it.get("id")
        if lid and "/" in lid and lid.replace("/", "-") == slug and (GEN / lid / "lesson.html").exists():
            return lid
    return None


@app.get("/lessons/{slug:path}/lesson.html", response_class=HTMLResponse)
def _lesson_with_tutor(slug: str, request: Request):
    p = GEN / slug / "lesson.html"
    if ".." in Path(slug).parts:
        raise HTTPException(404, "lesson not found")
    if not p.exists():
        # A FLATTENED id ("chiron-medicina-italiana-situazioni-ordine-consegne", the phone app's slug and the library
        # mirror's folder name) for a NESTED lesson ("chiron-medicina-italiana/situazioni/ordine-consegne"): redirect to
        # the real path so the lesson AND its relative assets (audio/, themes/) resolve. Seen 2026-10-18 on the Fold.
        nested = _flat_to_nested(slug)
        if nested:
            q = request.url.query
            return RedirectResponse(f"/lessons/{nested}/lesson.html" + (f"?{q}" if q else ""), status_code=307)
        raise HTTPException(404, "lesson not found")
    html = p.read_text(encoding="utf-8")
    if "one-player.js" not in html:          # one audio at a time across every Chiron page; in <head> so it wraps play() before any player
        ov = int((SKILL / "shell" / "one-player.js").stat().st_mtime)
        tag = f'<script src="/shell/one-player.js?v={ov}"></script>'
        if "no-scrollbars.css" not in html:  # no visible scrollbar anywhere in a lesson, page or nested region
            nv = int((SKILL / "shell" / "no-scrollbars.css").stat().st_mtime)
            tag += f'<link rel="stylesheet" href="/shell/no-scrollbars.css?v={nv}">'
        m = re.search(r"<head[^>]*>", html, re.I)
        html = html[:m.end()] + tag + html[m.end():] if m else tag + html
    v = int(max((SKILL / "shell" / f).stat().st_mtime for f in ("tutor.js", "tutor.css")))
    tags = f'<link rel="stylesheet" href="/shell/tutor.css?v={v}"><script src="/shell/tutor.js?v={v}" defer></script>'
    if "/shell/tutor.js" not in html:
        html = html.replace("</body>", tags + "</body>", 1) if "</body>" in html else html + tags
    if "scene-report.js" not in html:        # video lessons: report the playing scene/time to the tutor and the phone app
        sv = int((SKILL / "shell" / "scene-report.js").stat().st_mtime)
        rep = f'<script src="/shell/scene-report.js?v={sv}" defer></script>'
        html = html.replace("</body>", rep + "</body>", 1) if "</body>" in html else html + rep
    if "select-report.js" not in html:       # phone app: report the learner's text selection out of the cross-origin iframe
        rv = int((SKILL / "shell" / "select-report.js").stat().st_mtime)
        rep = f'<script src="/shell/select-report.js?v={rv}" defer></script>'
        html = html.replace("</body>", rep + "</body>", 1) if "</body>" in html else html + rep
    if "lesson-nav.js" not in html:          # a ☰ (sections + theme) whenever the lesson hides its sidebar without one
        nv = int((SKILL / "shell" / "lesson-nav.js").stat().st_mtime)
        rep = f'<script src="/shell/lesson-nav.js?v={nv}" defer></script>'
        html = html.replace("</body>", rep + "</body>", 1) if "</body>" in html else html + rep
    if "mm-send.js" not in html and 'id="match-madness"' in html:     # "🎮 Gioca in Match Madness": send this lesson's pairs to the MM app
        mv = int((SKILL / "shell" / "mm-send.js").stat().st_mtime)
        rep = f'<script src="/shell/mm-send.js?v={mv}" defer></script>'
        html = html.replace("</body>", rep + "</body>", 1) if "</body>" in html else html + rep
    if "lesson-actions.js" not in html and lesson_links.is_italian(slug):   # Anki / Pimsleur / Match Madness block for Italian lessons
        av = int((SKILL / "shell" / "lesson-actions.js").stat().st_mtime)
        rep = f'<script src="/shell/lesson-actions.js?v={av}" defer></script>'
        html = html.replace("</body>", rep + "</body>", 1) if "</body>" in html else html + rep
    if "chiron-lang-switch" not in html and "lang-switch.js" not in html and 'class="subsbar"' not in html:   # IT · IT+EN · EN switch (a lesson with its own inline copy keeps it, for offline)
        lv = int((SKILL / "shell" / "lang-switch.js").stat().st_mtime)
        rep = f'<script src="/shell/lang-switch.js?v={lv}" defer></script>'
        html = html.replace("</body>", rep + "</body>", 1) if "</body>" in html else html + rep
    if "web-player.js" not in html and 'class="subsbar"' not in html and (GEN / slug / "audio").is_dir():
        # ONE audio player (the phone app's play.js): mini bar + podcast view with scrubber/resume; retires old panels
        wv = int((SKILL / "shell" / "web-player.js").stat().st_mtime) + int((SKILL / "chiron-tauri" / "mobile" / "play.js").stat().st_mtime)
        rep = f'<script src="/shell/web-player.js?v={wv}" defer></script>'
        html = html.replace("</body>", rep + "</body>", 1) if "</body>" in html else html + rep
    if "handoff.js" not in html:             # Riprendi: report the reading position (web: 📱 button; in-app: postMessage)
        hv = int((SKILL / "shell" / "handoff.js").stat().st_mtime)
        rep = f'<script src="/shell/handoff.js?v={hv}" defer></script>'
        html = html.replace("</body>", rep + "</body>", 1) if "</body>" in html else html + rep
    if "chrome-lanes.js" not in html:        # lanes layout for the floating controls (on by default; ?lanes=0 opts out)
        cv = int((SKILL / "shell" / "chrome-lanes.js").stat().st_mtime)
        rep = f'<script src="/shell/chrome-lanes.js?v={cv}" defer></script>'
        html = html.replace("</body>", rep + "</body>", 1) if "</body>" in html else html + rep
    return HTMLResponse(html)


# Hand-off slot: the hub (chiron-https-serve, plain-HTTP instance) owns /api/progress/<key> (LWW per field). Pages and the
# phone app are same-origin / CORS-open on THIS server, but cannot reach the hub (no CORS; the phone WebView refuses its
# cert), so relay GET/PUT to it. Served via the hub itself, the hub answers /api/progress locally and never gets here.
HUB_PLAIN = os.environ.get("CHIRON_HUB_PLAIN", "http://127.0.0.1:8910")


@app.get("/api/season/{slug}")
def _season_route(slug: str):
    return _season(slug)


@app.api_route("/api/progress/{key}", methods=["GET", "PUT"])
async def _progress_relay(key: str, request: Request):
    if not re.fullmatch(r"[A-Za-z0-9:._-]{1,160}", key):
        raise HTTPException(400, "bad key")
    body = await request.body() if request.method == "PUT" else None
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.request(request.method, f"{HUB_PLAIN}/api/progress/{key}", content=body,
                                headers={"Content-Type": "application/json"} if body else None)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"hub unreachable at {HUB_PLAIN}: {e}")
    return Response(r.content, status_code=r.status_code, media_type="application/json", headers={"Cache-Control": "no-store"})


# The acolyte tutor adapter is COPIED into each lesson dir (scripts/deploy-lesson-tutor.mjs), so a fix to it
# would otherwise need every copy redeployed. Streamed lessons get the canonical shell/ copy instead.
def _acolyte_adapter(slug: str, name: str, media_type: str):
    if not (GEN / slug / name).exists():
        raise HTTPException(404, "not found")
    return FileResponse(SKILL / "shell" / name, media_type=media_type)


@app.get("/lessons/{slug}/tutor-acolyte.css")
def _lesson_acolyte_css(slug: str):
    return _acolyte_adapter(slug, "tutor-acolyte.css", "text/css")


@app.get("/lessons/{slug}/tutor-acolyte.js")
def _lesson_acolyte_js(slug: str):
    return _acolyte_adapter(slug, "tutor-acolyte.js", "text/javascript")


# ── Chiron · Ask (tier 1 of the acolyte model, PRD §8) ────────────────────────
# The page is static; the only server piece is a SAME-ORIGIN passthrough to the
# model endpoint. Two reasons it is a proxy and not a direct browser call:
#   1. the Atelier governor answers no CORS preflight, so the browser can't call
#      it cross-origin at all;
#   2. the endpoint is a LAN address, and LAN addresses must never be committed
#      to this repo (R-GIT3) — so it is read at runtime, never hardcoded.
# Resolution order: CHIRON_ASK_LLM_URL → ~/.chiron/ask.json → local ollama.
# Default is the local LiteLLM gateway (:37400, OpenAI-compatible) because it is
# reachable with nothing switched on. Point at the Atelier governor instead with
# {"provider":"ollama","llm_url":"http://<mac>:8799/llm/ollama"} in ~/.chiron/ask.json.
def _ask_cfg() -> dict:
    cfg = {"provider": "openai-compatible", "llm_url": "http://127.0.0.1:37400/v1", "model": "cloud-glm"}
    f = Path.home() / ".chiron" / "ask.json"
    if f.exists():
        try:
            cfg.update({k: v for k, v in json.loads(f.read_text()).items() if v})
        except Exception:
            pass
    for env, key in (("CHIRON_ASK_LLM_URL", "llm_url"), ("CHIRON_ASK_MODEL", "model"),
                     ("CHIRON_ASK_PROVIDER", "provider")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    return cfg


_ASK_BUILD_EXT = (".html", ".js", ".css", ".json", ".webmanifest")


@app.get("/ask/build.json")
def ask_build():
    """A fingerprint of the Ask page's served files (path, size, mtime). The phone app compares it with the one it
    loaded and reloads Chiedi when it differs, so a server update reaches an already-open app."""
    import hashlib
    root = SKILL / "ask"
    h = hashlib.sha1()
    for f in sorted(root.rglob("*")):
        if f.is_file() and f.suffix.lower() in _ASK_BUILD_EXT and ".bak" not in f.name:
            st = f.stat()
            h.update(f"{f.relative_to(root)}|{st.st_size}|{st.st_mtime_ns}\n".encode())
    return {"build": h.hexdigest()[:16]}


@app.get("/ask/config.json")
def ask_config():
    """What the page needs to mount acolyte. `base` is OUR proxy, never the upstream —
    the real endpoint stays server-side so it is neither committed nor exposed to the page."""
    c = _ask_cfg()
    models = []
    if c["provider"] == "openai-compatible":
        try:
            r = httpx.get(f"{c['llm_url'].rstrip('/')}/models", timeout=4.0)
            models = sorted(m["id"] for m in r.json().get("data", []))
        except Exception:
            pass
    elif c["provider"] == "ollama":
        # ollama does NOT speak OpenAI's /models — it lists at /api/tags and returns
        # {"models":[{"name": ...}]} instead of {"data":[{"id": ...}]}. Without this branch the
        # picker is empty for every ollama/governor setup even though the endpoint is healthy,
        # which reads as "no models available" when the truth is "wrong path, wrong key".
        # Longer timeout than the OpenAI branch: this hop goes through the governor.
        try:
            r = httpx.get(f"{c['llm_url'].rstrip('/')}/api/tags", timeout=8.0)
            models = sorted(m["name"] for m in r.json().get("models", []) if m.get("name"))
        except Exception:
            pass
    return {"provider": c["provider"], "base": "/ask/llm", "model": c["model"], "models": models}


import ask_proxy  # noqa: E402  streaming /ask/llm: disconnect cancel + one in-flight call per session
import fail_fast  # noqa: E402

ASK_READ_S = float(os.environ.get("CHIRON_ASK_READ_S") or 180)


_ASK_THINKS: dict[str, bool] = {}


async def _ask_model_thinks(base: str, model: str) -> bool:
    """True if the upstream's /api/show lists the "thinking" capability. Cached per model; unknown -> False."""
    if not model:
        return False
    if model not in _ASK_THINKS:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0)) as cx:
                r = await cx.post(f"{base}/api/show", json={"model": model})
            if r.status_code != 200:                       # not cached: the next call asks again
                print(f"[ask] capabilities for {model}: /api/show answered HTTP {r.status_code}", flush=True)
                return False
            caps = r.json().get("capabilities") or []
            _ASK_THINKS[model] = "thinking" in caps
        except (httpx.HTTPError, ValueError) as e:
            print(f"[ask] could not read capabilities for {model}: {e}", flush=True)
            return False
    return _ASK_THINKS[model]


def _ask_keeps_thinking(model: str) -> bool:
    """True for models listed in ~/.chiron/ask.json "keep_thinking". Those are models whose dossier says think:false
    does not stop the reasoning but moves it into the answer text, so they must run with thinking on (their
    reasoning stays in its own field, which the page never shows)."""
    return bool(model) and model in (_ask_cfg().get("keep_thinking") or [])


@app.api_route("/ask/llm/{path:path}", methods=["GET", "POST"])
async def ask_llm_proxy(path: str, request: Request):
    """Passthrough to the configured ollama-compatible endpoint (governor by default).

    Split timeout on purpose: a short connect fails fast on a dead/wrong URL, while a
    generous read survives a cold model load. A single flat budget forces a bad choice
    between the two (atelier-governor.md R-AG7)."""
    base = _ask_cfg()["llm_url"].rstrip("/")
    body = await request.body()
    # acolyte's vendored ollama client hardcodes options.num_predict = -1 ("unlimited"). Local
    # ollama accepts that; Ollama CLOUD models (*-cloud) map num_predict -> max_tokens and reject
    # it outright: `max_tokens must be positive, got: -1`. So every cloud model in the picker 400s
    # on the first question. Strip the sentinel here rather than in skill/ask/vendor/acolyte.js,
    # which is a regenerated bundle — a patch there is reverted by the next vendor sync.
    # Omitting the cap is what chiron's own chains already do deliberately: a LOW cap makes
    # ollama reasoners return empty content, so automatic is the correct value, not a number.
    if body:
        try:
            _b = json.loads(body)
            _opts = _b.get("options")
            if isinstance(_opts, dict) and _opts.get("num_predict") is not None and _opts["num_predict"] <= 0:
                _opts.pop("num_predict", None)
                if not _opts:
                    _b.pop("options", None)
                body = json.dumps(_b).encode()
        except (ValueError, AttributeError):
            pass          # not JSON, or not a shape we recognise — forward it untouched
    # Ollama's server default context is 131K, which thrashed the Studio's swap on 2026-10-17 (Ask's gemma4:12b
    # call ran 22m42s). Pin a window sized to the request unless the page set one itself.
    if body and path.rstrip("/").endswith(("api/chat", "api/generate")):
        try:
            _b = json.loads(body)
            if isinstance(_b, dict) and not (_b.get("options") or {}).get("num_ctx"):
                _b.setdefault("options", {})["num_ctx"] = fail_fast.num_ctx_for(len(body))
                body = json.dumps(_b).encode()
        except (ValueError, AttributeError):
            pass
    # Thinking models (gemma4, ornith, qwen3 …) reason before answering when Ollama's /api/chat is not told
    # think:false. Over a grounded Ask prompt that ran past the governor's 180 s cap: gemma4:12b loaded fine, then
    # 504'd with no answer (2026-10-18, Galaxy). A grounded answer does not need the reasoning pass, so turn it off
    # unless the page asked for it — only for models whose /api/show lists "thinking" (R-TM1: never infer from the name).
    if body and path.rstrip("/").endswith("api/chat"):
        try:
            _b = json.loads(body)
            _m = _b.get("model") or "" if isinstance(_b, dict) else ""
            if isinstance(_b, dict) and "think" not in _b and not _ask_keeps_thinking(_m) \
                    and await _ask_model_thinks(base, _m):
                _b["think"] = False
                body = json.dumps(_b).encode()
        except (ValueError, AttributeError):
            pass
    # Streamed through; a browser disconnect or a newer question from the same tab cancels the upstream call
    # (ask_proxy). X-Governor-Max-Seconds = the read timeout: past it nobody is waiting for the answer.
    try:
        return await ask_proxy.forward(
            request, f"{base}/{path}", body,
            {"content-type": request.headers.get("content-type", "application/json"),
             **fail_fast.governor_headers(ASK_READ_S)},
            httpx.Timeout(connect=3.0, read=ASK_READ_S, write=30.0, pool=5.0))
    except httpx.ConnectError:
        raise HTTPException(502, f"model endpoint unreachable — set CHIRON_ASK_LLM_URL or ~/.chiron/ask.json")
    except httpx.ReadTimeout:
        raise HTTPException(504, "model endpoint timed out (cold load or a wedged governor lane — see R-AG7)")


@app.post("/ask/embed")
async def ask_embed(request: Request):
    """Same-origin passthrough for QUERY embeddings.

    The corpus vectors are built offline; this is only the per-question embed.
    It is a proxy for the same two reasons as /ask/llm: the embedder is a LAN
    address that must not be committed (R-GIT3), and the browser cannot reach it
    cross-origin. Resolution mirrors the corpus builder so query and corpus use
    the SAME endpoint by default — embedder parity is not optional, a mismatch
    makes similarity meaningless rather than merely worse."""
    # The embed service calls bge-m3 on the Mac Studio. Corpus and query must
    # share one embedder — parity is what makes cosine mean anything.
    base = (os.environ.get("CHIRON_EMBED_URL") or "http://127.0.0.1:8913").rstrip("/")
    body = await request.body()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=3.0, read=60.0, write=30.0, pool=5.0)) as cx:
            # Mark this as a QUERY, not a document. E5-family models are trained
            # asymmetrically and silently retrieve worse if a question is embedded
            # with the passage prefix. Harmless for BGE.
            try:
                j = json.loads(body or b"{}")
                j.setdefault("input_type", "query")
                body = json.dumps(j).encode()
            except Exception:
                pass
            r = await cx.post(f"{base}/api/embed", content=body,
                              headers={"content-type": "application/json"})
            return Response(content=r.content, status_code=r.status_code,
                            media_type=r.headers.get("content-type", "application/json"))
    except httpx.ConnectError:
        # 503, not 500: the page treats this as "semantics unavailable" and falls
        # back to BM25 rather than showing the user an error.
        raise HTTPException(503, "embedder unreachable — Ask falls back to keyword search")
    except httpx.ReadTimeout:
        raise HTTPException(504, "embedder timed out")


# ── Anki cards ──────────────────────────────────────────────────────────────
# Chiron studies the REAL collection; Anki keeps the scheduling. Chiron owns SR
# only for the cards it generates itself (.chiron-state.db). For a card that
# already lives in Anki, a review taken here must advance Anki's scheduler or
# the two quietly disagree about one memory — so if the write cannot happen,
# the card is not shown at all.

@app.get("/cards/status")
async def cards_status():
    """Is studying possible right now, and over what."""
    import anki, cards as cardsearch
    up = anki.reachable()
    return {"anki": up, "url_configured": bool(os.environ.get("CHIRON_ANKI_URL")),
            **cardsearch.status(),
            "blocked_reason": None if up else
            "Anki is not reachable — open Anki on the MacBook. Studying is blocked "
            "because a review taken here could not be written back."}


@app.post("/cards/relevant")
async def cards_relevant(request: Request):
    """Cards that belong with a question. Semantic, not keyword.

    Anki's own search is literal: `paziente` returns "she is not patient", the
    adjective. "shortness of breath" has to reach `la dispnea` with no shared
    token, which only an embedder does."""
    import anki, cards as cardsearch
    req = await request.json()
    q = (req.get("query") or "").strip()
    if not q:
        raise HTTPException(400, "query required")
    # Refuse BEFORE returning cards, not after grading them.
    if not anki.reachable():
        raise HTTPException(503, "Anki unreachable — studying is blocked")
    try:
        hits = cardsearch.relevant(q, k=int(req.get("k", 6)),
                                   deck_prefix=req.get("deck") or None,
                                   balance=bool(req.get("balance", True)))
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")
    return {"query": q, "cards": hits, "count": len(hits)}


@app.post("/cards/answer")
async def cards_answer(request: Request):
    """Write reviews back to Anki. This is the point of the whole feature."""
    import anki
    req = await request.json()
    reviews = req.get("reviews") or []
    if not reviews:
        raise HTTPException(400, "reviews required")
    try:
        return anki.answer(reviews)
    except anki.AnkiUnavailable as e:
        # Reviews are NOT queued: the user chose to block rather than diverge,
        # and a queue silently re-applying old grades is its own kind of drift.
        raise HTTPException(503, f"Anki went away before the reviews were written: {e}")
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


@app.get("/cards/media/{filename}")
async def cards_media(filename: str):
    """Card audio, straight from Anki's media folder on the MacBook."""
    import anki
    if "/" in filename or ".." in filename:
        raise HTTPException(400, "bad filename")
    try:
        data = anki.media(filename)
    except Exception as e:
        raise HTTPException(503, f"{type(e).__name__}: {e}")
    if not data:
        raise HTTPException(404, "no such media")
    ext = filename.rsplit(".", 1)[-1].lower()
    mime = {"mp3": "audio/mpeg", "ogg": "audio/ogg", "wav": "audio/wav",
            "m4a": "audio/mp4", "opus": "audio/opus"}.get(ext, "application/octet-stream")
    return Response(content=data, media_type=mime,
                    headers={"cache-control": "public, max-age=86400"})


# ── AnkiConnect proxy for browser/phone clients (Match Madness) ──────────────
# AnkiConnect demands an apiKey, and that key must never reach a browser or the
# public repos. Clients post {action, params} here; anki.call adds the key. Reads
# may fail over to the MacBook; writes only ever go to the Studio (anki.call).
# Only the actions those clients use pass. The reply keeps AnkiConnect's
# {result, error} shape plus `via` (so a client can tell this proxy from a bare
# AnkiConnect) and `host` (which copy answered: "studio" or "macbook").
ANKI_PROXY_ACTIONS = {
    "version", "deckNames", "createDeck", "canAddNotes", "addNotes", "findNotes",
    "findCards", "notesInfo", "cardsInfo", "addTags", "removeTags", "answerCards",
}
ANKI_PROXY_TIMEOUT = 60.0      # the app allows 45-60 s for a deck-sized notesInfo/cardsInfo
ANKI_PROXY_TIMEOUT_MAX = 90.0  # cap on the client's `timeoutMs` hint

# The rest of this server is CORS `*` (it is the library app's backend). This
# route WRITES to the Anki collection, so browsers may only reach it from the
# Match Madness app (Tauri webview origins, plus its loopback dev server) or
# from a page this server itself serves (same host:port). A request with no
# Origin — curl, a script, anything not a browser — is not a CORS question and
# passes, exactly as /cards/answer does.
ANKI_PROXY_ORIGINS = frozenset({
    "http://tauri.localhost", "https://tauri.localhost", "tauri://localhost",
    "http://127.0.0.1:7152", "http://localhost:7152",
})


def _anki_origin_ok(request) -> bool | None:
    """True = allowed browser origin, None = no Origin (not a browser), False = refuse."""
    origin = request.headers.get("origin")
    if origin is None:
        return None
    if origin in ANKI_PROXY_ORIGINS:
        return True
    from urllib.parse import urlsplit
    return urlsplit(origin).netloc.lower() == (request.headers.get("host") or "").lower() != ""


@app.middleware("http")
async def _anki_proxy_cors(request, call_next):
    """Owns CORS for /api/anki/*. Registered after CORSMiddleware, so it runs OUTSIDE
    it: a preflight is answered here, and the `*` headers the global middleware puts
    on a response are replaced. A refused origin never reaches the route at all —
    a text/plain POST needs no preflight, so the browser's own check is not enough."""
    if not request.url.path.startswith("/api/anki/"):
        return await call_next(request)
    ok = _anki_origin_ok(request)
    if ok is False:
        print(f"[anki-proxy] refused origin {request.headers.get('origin')!r}", file=sys.stderr, flush=True)
        return Response(json.dumps({"result": None, "error": "origin not allowed", "via": "chiron"}),
                        status_code=403, media_type="application/json")
    if request.method == "OPTIONS" and "access-control-request-method" in request.headers:
        resp = Response(status_code=204)
    else:
        resp = await call_next(request)
        for k in [k for k in resp.headers.keys() if k.lower().startswith("access-control-")]:
            del resp.headers[k]
    if ok:
        resp.headers["Access-Control-Allow-Origin"] = request.headers["origin"]
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
        resp.headers["Access-Control-Max-Age"] = "600"
        resp.headers["Vary"] = "Origin"
    return resp


def _anki_reply(status: int, error: str, host: str | None = None) -> Response:
    return Response(json.dumps({"result": None, "error": error, "via": "chiron", "host": host}),
                    status_code=status, media_type="application/json")


@app.post("/api/anki/connect")
async def anki_connect(request: Request):
    import asyncio, anki
    try:
        req = await request.json()
    except Exception:
        req = None
    if not isinstance(req, dict):
        return _anki_reply(400, "JSON object required")
    action, params = req.get("action"), req.get("params") or {}
    if not isinstance(action, str) or not isinstance(params, dict):
        return _anki_reply(400, "action must be a string and params an object")
    if action not in ANKI_PROXY_ACTIONS:
        return _anki_reply(403, f"action not allowed: {action}")
    # Finish just inside the client's own deadline so it gets this error, not an abort.
    timeout = ANKI_PROXY_TIMEOUT
    hint = req.get("timeoutMs")
    if isinstance(hint, (int, float)) and not isinstance(hint, bool) and hint > 0:
        timeout = max(1.0, min(ANKI_PROXY_TIMEOUT_MAX, hint / 1000 - 1))
    try:
        result, url = await asyncio.to_thread(anki.call, action, params, timeout)
        return {"result": result, "error": None, "via": "chiron", "host": anki.host_label(url)}
    except anki.AnkiNoReply as e:
        print(f"[anki-proxy] {action}: no reply: {e}", file=sys.stderr, flush=True)
        what = ("it may have applied — check Anki before retrying" if action not in anki.READ_ONLY
                else "try again")
        return _anki_reply(504, f"Anki did not answer in time ({e}); {what}")
    except anki.AnkiUnavailable as e:
        print(f"[anki-proxy] {action}: Anki unreachable: {e}", file=sys.stderr, flush=True)
        return _anki_reply(503, f"Anki unreachable: {e}")
    except Exception as e:
        # anki.call raises RuntimeError("anki: <AnkiConnect error>") for a real reply.
        msg = str(e).removeprefix("anki: ")
        print(f"[anki-proxy] {action}: {msg}", file=sys.stderr, flush=True)
        return {"result": None, "error": msg, "via": "chiron", "host": None}


@app.post("/ask/search")
async def ask_search(request: Request):
    """Whole-corpus dense search, done where the vectors already live.

    The browser searches a single DOMAIN shard locally. It cannot do that for
    "Everything" — 21.8 MB of vectors is too much to ship for one question — so
    that scope used to fall back to keyword search, which is the WORST place for
    a fallback because it is the default. A first question like "give me 5
    irregular verbs" returned clitic lessons and the model then said the
    irregular-verb lessons did not exist. They did; dense ranks them 1-5.
    `irregular` is simply not the token `irregolari`."""
    base = (os.environ.get("CHIRON_EMBED_URL") or "http://127.0.0.1:8913").rstrip("/")
    body = await request.body()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=3.0, read=60.0, write=30.0, pool=5.0)) as cx:
            r = await cx.post(f"{base}/api/search", content=body,
                              headers={"content-type": "application/json"})
            return Response(content=r.content, status_code=r.status_code,
                            media_type=r.headers.get("content-type", "application/json"))
    except httpx.ConnectError:
        raise HTTPException(503, "search unavailable — Ask falls back to keyword search")
    except httpx.ReadTimeout:
        raise HTTPException(504, "search timed out")


app.mount("/ask", StaticFiles(directory=str(SKILL / "ask"), html=True), name="ask")

# static: open a generated lesson, or the faceted library, straight from the app
app.mount("/lessons", StaticFiles(directory=str(GEN)), name="lessons")
if (GEN / "chiron-library").exists():
    app.mount("/library", StaticFiles(directory=str(GEN / "chiron-library"), html=True), name="library")


if __name__ == "__main__":
    import uvicorn
    # 127.0.0.1 by default; set CHIRON_SERVER_HOST=0.0.0.0 to let the phone connect + sync over home wifi
    host = os.environ.get("CHIRON_SERVER_HOST", "127.0.0.1")
    uvicorn.run(app, host=host, port=PORT, log_level="info")
