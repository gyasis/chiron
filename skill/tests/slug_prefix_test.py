"""slug_prefix_test — a bare lesson slug resolves to its `chiron-` folder in /jobs/{ref}/recovery.
The test uses a temporary CHIRON_SKILL folder and a temporary CHIRON_GEN folder.
Run: ~/miniconda3/bin/python tests/slug_prefix_test.py"""
import os, sys, tempfile, unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="chiron-slugprefix-"))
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
(GEN / "chiron-library").mkdir(parents=True)
from fastapi.testclient import TestClient  # noqa: E402
import app as A  # noqa: E402

LESSON = "chiron-t-reading-lesson"
(GEN / LESSON).mkdir()
(GEN / LESSON / "lesson.html").write_text("<html></html>")
(GEN / "t-unprefixed").mkdir()
(GEN / "t-unprefixed" / "lesson.html").write_text("<html></html>")


class T(unittest.TestCase):
    c = TestClient(A.app)

    def test_bare_slug_resolves_to_prefixed_folder(self):
        rec = self.c.get("/jobs/t-reading-lesson/recovery").json()
        self.assertEqual(rec["slug"], LESSON)
        self.assertTrue(rec["text"])

    def test_prefixed_slug_unchanged(self):
        self.assertEqual(A._slug_of(LESSON), LESSON)

    def test_existing_unprefixed_folder_wins(self):
        self.assertEqual(A._slug_of("t-unprefixed"), "t-unprefixed")

    def test_unknown_slug_unchanged(self):
        self.assertEqual(A._slug_of("t-nothing-here"), "t-nothing-here")
        self.assertFalse(self.c.get("/jobs/t-nothing-here/recovery").json()["text"])


if __name__ == "__main__":
    unittest.main()
