#!/usr/bin/env python3
"""Chiron embed service — bge-m3 vectors from the Mac Studio, plus whole-corpus search.

This process loads no model and needs no GPU. It sends text to bge-m3 on the Mac Studio through the
Atelier governor, and it keeps the stored lesson vectors in memory to search them.

ONE EMBEDDER
------------
A corpus embedded with one model and queried with another gives meaningless similarity, and cosine still
returns plausible numbers. The corpus build (build-library-vectors.mjs), the card index and /ask/embed all
call this service, so they share one embedder. `--model` is the name that the stored index carries;
`--upstream-model` is the tag that serves the same weights on the Mac.

    embed_server.py [--port 8913] [--model BAAI/bge-m3]
                    [--upstream URL] [--upstream-model bge-m3:latest]

    POST /api/embed  {"input": "..." | [...]}  -> {"embeddings": [[...]], "model": ...}   (unit length)
    POST /api/search {"query": "...", "scope": "all", "k": 8, "lessons": [...]} -> {"hits": [...]}
    GET  /healthz    -> upstream, last error, search domains, counters (does not call the Mac)

If the Mac does not answer, the request returns 502 with the reason. The service stays up.
"""
import argparse, json, math, os, sys, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=int(os.environ.get("CHIRON_EMBED_PORT", 8913)))
ap.add_argument("--model", default=os.environ.get("CHIRON_EMBED_MODEL", "BAAI/bge-m3"))
ap.add_argument("--upstream", default=os.environ.get("CHIRON_EMBED_UPSTREAM", ""))
ap.add_argument("--upstream-model", default=os.environ.get("CHIRON_EMBED_UPSTREAM_MODEL", "bge-m3:latest"))
ap.add_argument("--batch", type=int, default=int(os.environ.get("CHIRON_EMBED_BATCH", 32)))
args = ap.parse_args()
if not args.upstream:
    sys.exit("embed_server: set CHIRON_EMBED_UPSTREAM (or --upstream) to the governor's Ollama URL")

UPSTREAM_TIMEOUT_S = 50          # below the 60 s that the callers wait, so they get the reason

# ── whole-corpus search, server-side ────────────────────────────────────────
# The browser searches a DOMAIN shard locally (fast, no round trip). It cannot
# do that for "Everything": that is 21.8 MB of vectors, too much to ship for one
# question — so that scope used to fall back to keyword search.
#
# That was the worst possible place for a fallback, because "Everything" is the
# DEFAULT. A first question like "give me 5 irregular verbs" returned clitic
# lessons and the model then said the irregular-verb lessons did not exist —
# they did, and dense retrieval ranks them 1-2-3-4-5. `irregular` simply is not
# the token `irregolari`.
#
# So the search moves to where the vectors already are. Nothing is shipped.
import glob as _glob
CORPUS_DIR = os.path.expanduser("~/Documents/generated/chiron-library")
SHARDS = {}                      # domain -> (ids, int8 matrix)

PASSAGES = {}                    # id -> {title, text, meta} for search results

def _load_shards():
    import numpy as np
    man_p = os.path.join(CORPUS_DIR, "library.corpus.vec.manifest.json")
    if not os.path.exists(man_p):
        return
    man = json.load(open(man_p))
    slug, dim = man.get("slug", ""), man["dim"]
    if man.get("model") != args.model:
        # Serving a query embedder that did not build these vectors would return
        # confident nonsense. Refuse the shortcut rather than mis-answer.
        sys.stderr.write(f"search DISABLED: sidecars built with {man.get('model')}, serving {args.model}\n")
        return
    for dom in man.get("domains", {}):
        b = os.path.join(CORPUS_DIR, f"library.corpus.vec.{slug}.{dom}.bin")
        i = os.path.join(CORPUS_DIR, f"library.corpus.vec.{slug}.{dom}.ids.json")
        if not (os.path.exists(b) and os.path.exists(i)):
            continue
        ids = json.load(open(i))
        m = np.fromfile(b, dtype=np.int8)
        if m.size != len(ids) * dim:
            sys.stderr.write(f"search: {dom} sidecar size mismatch, skipping\n")
            continue
        SHARDS[dom] = (ids, m.reshape(len(ids), dim).astype(np.float32) / 127.0)
    # Results carry their own text. The browser cannot resolve ids for the
    # whole corpus without downloading all 29 MB of it — which is the cost this
    # endpoint exists to avoid.
    cp = os.path.join(CORPUS_DIR, "library.corpus.json")
    if os.path.exists(cp):
        for p in json.load(open(cp)):
            PASSAGES[p["id"]] = {"title": p.get("title", ""), "text": p.get("text", ""),
                                 "meta": p.get("meta", {})}
    if SHARDS:
        sys.stderr.write(f"search ready: {sum(len(v[0]) for v in SHARDS.values()):,} vectors "
                         f"across {len(SHARDS)} domains · {len(PASSAGES):,} passages\n")

STATS = {"requests": 0, "vectors": 0, "nan_rejected": 0, "upstream_errors": 0}
STATS_LOCK = threading.Lock()
LAST_ERROR = None


class UpstreamError(RuntimeError):
    """The Mac Studio did not return usable vectors."""


def _count(**inc):
    with STATS_LOCK:
        for k, n in inc.items():
            STATS[k] += n


def _upstream(texts):
    req = urllib.request.Request(f"{args.upstream.rstrip('/')}/api/embed",
                                 json.dumps({"model": args.upstream_model, "input": texts}).encode(),
                                 {"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT_S) as r:
            rows = json.load(r).get("embeddings") or []
    except urllib.error.HTTPError as e:
        raise UpstreamError(f"{args.upstream_model}: HTTP {e.code} {e.read(200).decode(errors='replace')}") from e
    except (OSError, ValueError) as e:
        raise UpstreamError(f"{args.upstream_model}: {type(e).__name__}: {e}") from e
    if len(rows) != len(texts):
        raise UpstreamError(f"{args.upstream_model}: asked for {len(texts)} vectors, got {len(rows)}")
    return rows


def embed(texts):
    global LAST_ERROR
    out = []
    try:
        for i in range(0, len(texts), args.batch):
            for row in _upstream(texts[i:i + args.batch]):
                norm = math.sqrt(sum(x * x for x in row))
                # A NaN or zero vector would corrupt every similarity it takes part in.
                if not math.isfinite(norm) or norm == 0:
                    _count(nan_rejected=1)
                    raise UpstreamError(f"{args.upstream_model}: returned an unusable vector")
                out.append([x / norm for x in row])
    except UpstreamError as e:
        _count(upstream_errors=1)
        LAST_ERROR = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "error": str(e)}
        sys.stderr.write(f"upstream error: {e}\n")
        raise
    _count(requests=1, vectors=len(out))
    return out


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/healthz"):
            return self._send(200, self._state())
        self._send(404, {"error": "not found"})

    def _state(self):
        return {"ok": True, "model": args.model, "upstream": args.upstream, "upstream_model": args.upstream_model,
                "last_error": LAST_ERROR, "search_domains": {d: len(v[0]) for d, v in SHARDS.items()}, **STATS}

    def do_POST(self):
        if self.path.startswith("/api/search"):
            try:
                import numpy as np
                n = int(self.headers.get("content-length", 0))
                req = json.loads(self.rfile.read(n) or b"{}")
                q = (req.get("query") or "").strip()
                if not q:
                    return self._send(400, {"error": "no query"})
                if not SHARDS:
                    return self._send(503, {"error": "no vector shards loaded"})
                scope = req.get("scope") or "all"
                k = int(req.get("k", 8))
                # A FOCUS narrows the search to specific lessons — how "go deeper"
                # is implemented. It is derived from what an answer actually cited,
                # so it works regardless of how a lesson was labelled; the subject
                # facet cannot carry this (242 of 338 lessons are "General").
                focus = set(req.get("lessons") or [])
                doms = list(SHARDS) if scope == "all" else [scope]
                doms = [d for d in doms if d in SHARDS]
                if not doms:
                    return self._send(404, {"error": f"no vectors for scope {scope}"})
                qv = np.asarray(embed([q])[0], dtype=np.float32)
                hits = []
                for d in doms:
                    ids, mat = SHARDS[d]
                    sims = mat @ qv           # vectors are L2-normalised -> cosine
                    if focus:
                        # Score everything, then mask. Masking by -inf keeps the
                        # row indices aligned with `ids`, which slicing would not.
                        keep = np.fromiter(
                            (PASSAGES.get(i, {}).get("meta", {}).get("lessonId") in focus for i in ids),
                            dtype=bool, count=len(ids))
                        if not keep.any():
                            continue
                        sims = np.where(keep, sims, -np.inf)
                    n = int(min(k, max(1, (sims > -np.inf).sum())))
                    top = np.argpartition(-sims, min(n, len(ids) - 1))[:n]
                    for i in top:
                        if sims[int(i)] == -np.inf:
                            continue
                        pid = ids[int(i)]
                        rec = PASSAGES.get(pid, {})
                        hits.append({"id": pid, "score": float(sims[int(i)]), "domain": d,
                                     "title": rec.get("title", ""), "text": rec.get("text", ""),
                                     "meta": rec.get("meta", {})})
                hits.sort(key=lambda h: -h["score"])
                return self._send(200, {"hits": hits[:k], "scope": scope, "searched": doms,
                                        "focused": sorted(focus) if focus else None})
            except UpstreamError as e:
                return self._send(502, {"error": str(e)})
            except Exception as e:
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})
        if not self.path.startswith("/api/embed"):
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("content-length", 0))
            req = json.loads(self.rfile.read(n) or b"{}")
            texts = req.get("input")
            if isinstance(texts, str):
                texts = [texts]
            if not texts:
                return self._send(400, {"error": "no input"})
            return self._send(200, {"embeddings": embed(texts), "model": args.model})
        except UpstreamError as e:
            self._send(502, {"error": str(e)})
        except Exception as e:
            self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def log_message(self, *a):
        pass                      # the access log is noise; /healthz has the counters


try:
    _load_shards()
except Exception as e:
    sys.stderr.write(f"search unavailable ({type(e).__name__}: {e}) — /api/embed still works\n")

srv = ThreadingHTTPServer(("127.0.0.1", args.port), H)
sys.stderr.write(f"listening on http://127.0.0.1:{srv.server_port}  (POST /api/embed /api/search, GET /healthz)"
                 f" · {args.upstream_model} at {args.upstream}\n")
srv.serve_forever()
