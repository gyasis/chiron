"""bake_refreshes_copy_test — an audio bake refreshes the Library's bundled copy of the lesson.
_run_bake, the index builder and the bundler are the real ones; only the baker is a stub that writes one clip.
HOME, CHIRON_SKILL and CHIRON_GEN point at tests/.bake-copy-work, which the test deletes when it ends.
Run: ~/miniconda3/bin/python tests/bake_refreshes_copy_test.py"""
import atexit, json, os, shutil, sys, unittest, zipfile
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
WORK = SKILL / "tests" / ".bake-copy-work"
shutil.rmtree(WORK, ignore_errors=True)
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
(WORK / "skill" / "server").mkdir(parents=True)
(WORK / "skill" / "scripts").mkdir()
for sub in SKILL.iterdir():
    if sub.is_dir() and sub.name not in ("server", "scripts", "node_modules", "tests"):
        os.symlink(sub, WORK / "skill" / sub.name)
for name in ("server", "scripts"):
    for f in (SKILL / name).iterdir():
        if f.name not in ("state", "__pycache__", "bake-lesson-audio.mjs"):
            os.symlink(f, WORK / "skill" / name / f.name)
(WORK / "skill" / "scripts" / "bake-lesson-audio.mjs").write_text("""
import { mkdirSync, writeFileSync } from 'node:fs';
const out = process.argv[2];
mkdirSync(out + '/audio', { recursive: true });
writeFileSync(out + '/audio/summary.mp3', 'new');
writeFileSync(out + '/audio/manifest.json',
  JSON.stringify({ clips: [{ artifact: 'summary', status: 'done', audioPath: 'audio/summary.mp3' }] }));
""")
GEN = WORK / "Documents" / "generated"
LESSONS = GEN / "chiron-library" / "lessons"
LESSONS.mkdir(parents=True)
os.environ.update(HOME=str(WORK), CHIRON_SKILL=str(WORK / "skill"), CHIRON_GEN=str(GEN), CHIRON_HUB_PLAIN="http://127.0.0.1:9")
sys.path.insert(0, str(SKILL / "server"))
import app as A  # noqa: E402


def lesson(slug, status):
    d = GEN / slug
    d.mkdir(parents=True)
    (d / "lesson.html").write_text("<html><head><title>Tiroide</title></head><body></body></html>")
    (d / "chiron.json").write_text(json.dumps({"title": "Tiroide", "domain": "medical-italian", "status": status}))
    A._rebuild_catalog()
    return d


def bake(slug):
    j = {"id": "j-" + slug.replace("/", "-"), "slug": slug, "domain": "medical-italian", "status": "queued"}
    A.JOBS[j["id"]] = j
    A._run_bake(j, GEN / slug)
    return j


class T(unittest.TestCase):
    def check_refreshed(self, slug, status):
        d, name = lesson(slug, status), slug.replace("/", "-")
        A._bundle_lesson(slug)
        copy = LESSONS / name
        self.assertTrue((copy / "lesson.html").exists())
        self.assertFalse((copy / "audio" / "summary.mp3").exists())
        self.assertIn(bake(slug)["status"], ("ready", "published"))
        self.assertTrue((copy / "audio" / "summary.mp3").exists())
        self.assertIn("audio/summary.mp3", zipfile.ZipFile(LESSONS / (name + ".chiron")).namelist())
        meta = json.loads((d / "chiron.json").read_text())
        self.assertEqual((meta["status"], meta["audioClips"]), (status, 1))

    def test_published_lesson(self):
        self.check_refreshed("chiron-t-published", "published")

    def test_staged_lesson_stays_staged(self):
        self.check_refreshed("chiron-t-staged", "staged")

    def test_nested_lesson(self):
        self.check_refreshed("chiron-medicina-italiana/patologie/tiroide", "published")

    def test_lesson_without_a_copy_gets_none(self):
        lesson("chiron-t-nocopy", "staged")
        bake("chiron-t-nocopy")
        self.assertFalse((LESSONS / "chiron-t-nocopy.chiron").exists())


if __name__ == "__main__":
    unittest.main()
