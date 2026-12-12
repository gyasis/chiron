"""superseded_test — a failed lesson marked as covered by a finished lesson stops counting as a failure.
It checks the /superseded endpoints, the _recovery result, and the failed-lesson count.
The test uses a temporary CHIRON_SKILL and CHIRON_GEN.
Run: ~/miniconda3/bin/python tests/superseded_test.py"""
import os, sys, tempfile, unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="chiron-superseded-"))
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

FAILED, DONE = "chiron-t-failed-systematic", "chiron-t-done-amboss"
(GEN / FAILED).mkdir()
(GEN / DONE).mkdir()
(GEN / DONE / "lesson.html").write_text("<html></html>")


class T(unittest.TestCase):
    c = TestClient(A.app)

    def setUp(self):
        A.SUPERSEDED.unlink(missing_ok=True)

    def test_mark_and_recovery(self):
        r = self.c.post(f"/superseded/{FAILED}", params={"by": DONE, "note": "same topic"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.get("/superseded").json()[FAILED]["by"], DONE)
        rec = A._recovery(FAILED)
        self.assertEqual(rec["superseded_by"], DONE)
        self.assertFalse(rec["needs_rebake"])

    def test_target_must_be_finished(self):
        self.assertEqual(self.c.post(f"/superseded/{DONE}", params={"by": FAILED}).status_code, 400)
        self.assertEqual(self.c.post(f"/superseded/{DONE}", params={"by": DONE}).status_code, 400)

    def test_unmark(self):
        self.c.post(f"/superseded/{FAILED}", params={"by": DONE})
        self.c.post(f"/superseded/{FAILED}", params={"by": ""})
        self.assertNotIn(FAILED, self.c.get("/superseded").json())

    def test_error_count_excludes_superseded(self):
        A.JOBS.clear()
        A.JOBS["j1"] = {"id": "j1", "slug": FAILED, "status": "error"}
        A.JOBS["j2"] = {"id": "j2", "slug": "chiron-t-other", "status": "error"}
        before = self.c.get("/activity").json()["counts"]
        self.c.post(f"/superseded/{FAILED}", params={"by": DONE})
        after = self.c.get("/activity").json()["counts"]
        self.assertEqual((before["error"], after["error"], after["superseded"]), (2, 1, 1))

    def test_rebake_pending_is_not_an_error(self):
        A.JOBS.clear()
        A.JOBS["j1"] = {"id": "j1", "slug": "chiron-t-parked", "status": "rebake-pending"}
        self.assertEqual(self.c.get("/activity").json()["counts"]["error"], 0)


if __name__ == "__main__":
    unittest.main()
