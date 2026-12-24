"""embed_server_test — the embed service sends text upstream, normalises vectors, and stays up when the upstream fails.
Runs the real server against a local fake upstream; no network. Run: ~/miniconda3/bin/python tests/embed_server_test.py"""
import json, os, re, subprocess, sys, threading, unittest, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent / "server" / "embed_server.py"
MODE = {"v": "ok"}
SEEN = []


class Fake(BaseHTTPRequestHandler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["content-length"])))
        SEEN.append(req)
        rows = [[3.0, 4.0] for _ in req["input"]]
        if MODE["v"] == "nan":
            rows[0] = [float("nan"), 1.0]
        if MODE["v"] == "short":
            rows = rows[1:]
        body = json.dumps({"embeddings": rows}).encode()
        self.send_response(503 if MODE["v"] == "down" else 200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class EmbedServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()
        cls.p = subprocess.Popen([sys.executable, str(SERVER), "--port", "0", "--batch", "2", "--upstream",
                                  f"http://127.0.0.1:{cls.fake.server_port}"], stderr=subprocess.PIPE, text=True,
                                 env={**os.environ, "HOME": "/nonexistent"})
        for line in cls.p.stderr:
            if m := re.search(r"listening on (http://[\d.:]+)", line):
                cls.url = m[1]
                break
        threading.Thread(target=cls.p.stderr.read, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.p.kill()
        cls.p.wait()
        cls.fake.shutdown()

    def call(self, path, body=None):
        req = urllib.request.Request(self.url + path, json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_embeds_in_batches_and_normalises(self):
        MODE["v"] = "ok"
        SEEN.clear()
        code, d = self.call("/api/embed", {"input": ["a", "b", "c"], "input_type": "query"})
        self.assertEqual((code, d["model"], d["embeddings"]), (200, "BAAI/bge-m3", [[0.6, 0.8]] * 3))
        self.assertEqual([r["input"] for r in SEEN], [["a", "b"], ["c"]])
        self.assertEqual(SEEN[0]["model"], "bge-m3:latest")

    def test_bad_upstream_is_502_and_the_service_survives(self):
        for mode in ("down", "nan", "short"):
            MODE["v"] = mode
            code, d = self.call("/api/embed", {"input": "a"})
            self.assertEqual(code, 502, mode)
            self.assertIn("bge-m3", d["error"])
        MODE["v"] = "ok"
        self.assertEqual(self.call("/api/embed", {"input": "a"})[0], 200)
        self.assertEqual(self.call("/healthz")[1]["upstream_errors"], 3)

    def test_empty_input_is_400(self):
        self.assertEqual(self.call("/api/embed", {"input": []})[0], 400)


if __name__ == "__main__":
    unittest.main()
