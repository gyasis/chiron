"""gzip_test — the server gzips text (library index, lesson html/js/css) and leaves media, .chiron bundles
and Range calls as they are. Also checks that an ETag revalidation still answers 304, so the phone can
drop its cache-buster. Temp CHIRON_SKILL/CHIRON_GEN, generation workers paused.
Run: ~/miniconda3/bin/python tests/gzip_test.py"""
import gzip, json, os, sys, tempfile, unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="chiron-gzip-"))
(TMP / "skill" / "server").mkdir(parents=True)
for sub in SKILL.iterdir():
    if sub.is_dir() and sub.name not in ("server", "node_modules", "tests"):
        os.symlink(sub, TMP / "skill" / sub.name)
for f in (SKILL / "server").iterdir():
    if f.name not in ("state", "__pycache__"):
        os.symlink(f, TMP / "skill" / "server" / f.name)
os.environ.update(CHIRON_SKILL=str(TMP / "skill"), CHIRON_GEN=str(TMP / "gen"), CHIRON_HUB_PLAIN="http://127.0.0.1:9")
sys.path.insert(0, str(SKILL / "server"))
GEN = TMP / "gen"
LIB = GEN / "chiron-library"
(LIB / "lessons").mkdir(parents=True)
INDEX = json.dumps({"lessons": [{"id": f"lesson-{i}", "title": "Chiron · a title " * 4, "ready": True}
                                for i in range(400)]})
(LIB / "library.index.json").write_text(INDEX)
(LIB / "lessons" / "x.chiron").write_bytes(b"PK" + b"a" * 5000)
LESSON = GEN / "demo"
(LESSON / "audio").mkdir(parents=True)
(LESSON / "audio" / "c.mp3").write_bytes(b"ID3" + b"\x00" * 8000)
(LESSON / "app.js").write_text("console.log('chiron');\n" * 300)

from fastapi.testclient import TestClient  # noqa: E402
import app as A  # noqa: E402

GZ = {"Accept-Encoding": "gzip"}


class T(unittest.TestCase):
    c = TestClient(A.app)

    def setUp(self):
        A._GEN_PAUSED = True

    def test_index_is_gzipped_and_smaller(self):
        r = self.c.get("/library/library.index.json", headers=GZ)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("content-encoding"), "gzip")
        self.assertLess(int(r.headers["content-length"]), len(INDEX) // 4)
        self.assertEqual(r.json()["lessons"][0]["id"], "lesson-0")   # the client decodes it
        self.assertIn("no-cache", r.headers.get("cache-control", ""))   # freshness header still set

    def test_lesson_js_is_gzipped(self):
        r = self.c.get("/lessons/demo/app.js", headers=GZ)
        self.assertEqual(r.headers.get("content-encoding"), "gzip")

    def test_no_gzip_without_accept_encoding(self):
        r = self.c.get("/library/library.index.json", headers={"Accept-Encoding": "identity"})
        self.assertIsNone(r.headers.get("content-encoding"))

    def test_media_and_bundles_pass_through(self):
        for url in ("/lessons/demo/audio/c.mp3", "/library/lessons/x.chiron"):
            r = self.c.get(url, headers=GZ)
            self.assertEqual(r.status_code, 200, url)
            self.assertIsNone(r.headers.get("content-encoding"), url)

    def test_range_call_gets_exact_bytes(self):
        r = self.c.get("/lessons/demo/app.js", headers={**GZ, "Range": "bytes=0-9"})
        self.assertEqual(r.status_code, 206)
        self.assertIsNone(r.headers.get("content-encoding"))
        self.assertEqual(len(r.content), 10)

    def test_etag_revalidation_is_304(self):
        etag = self.c.get("/library/library.index.json", headers=GZ).headers["etag"]
        r = self.c.get("/library/library.index.json", headers={**GZ, "If-None-Match": etag})
        self.assertEqual(r.status_code, 304)
        self.assertEqual(r.content, b"")


if __name__ == "__main__":
    unittest.main(verbosity=2)
