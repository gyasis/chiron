"""recovery_audio_state_test — _recovery reports the audio state of lessons that keep clips outside audio_clips.
Three cases: an audio/manifest.json (pod101), a chiron.json "audioClips" count (video lessons),
and a chiron.json "audio": "none" flag (no audio by design).
The test uses a temporary CHIRON_SKILL and CHIRON_GEN.
Run: ~/miniconda3/bin/python tests/recovery_audio_state_test.py"""
import json, os, sys, tempfile, unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="chiron-recovery-"))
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
import app as A  # noqa: E402


def lesson(slug, meta=None, manifest=None, mp3s=()):
    d = GEN / slug
    (d / "audio").mkdir(parents=True)
    (d / "lesson.html").write_text("<html></html>")
    (d / "chiron.json").write_text(json.dumps(meta or {}))
    if manifest is not None:
        (d / "audio" / "manifest.json").write_text(json.dumps({"clips": manifest}))
    for m in mp3s:
        (d / m).parent.mkdir(parents=True, exist_ok=True)
        (d / m).write_bytes(b"x")
    return slug


class T(unittest.TestCase):
    def test_manifest_clips_count_when_no_db_rows(self):
        s = lesson("chiron-t-manifest", manifest=[
            {"artifact": "a", "sectionId": "", "audioPath": "audio/a.mp3", "status": "done"},
            {"artifact": "b", "sectionId": "", "audioPath": "audio/b.mp3", "status": "done"}],
            mp3s=["audio/a.mp3", "audio/b.mp3"])
        r = A._recovery(s)
        self.assertEqual((r["clips_done"], r["clips_total"]), (2, 2))
        self.assertTrue(r["audio_complete"]); self.assertFalse(r["needs_rebake"])

    def test_manifest_clip_with_missing_file_is_not_done(self):
        s = lesson("chiron-t-manifest-missing", manifest=[
            {"artifact": "a", "sectionId": "", "audioPath": "audio/a.mp3", "status": "done"}])
        r = A._recovery(s)
        self.assertEqual(r["clips_done"], 0); self.assertTrue(r["needs_rebake"])

    def test_video_lesson_uses_audio_clips_count(self):
        s = lesson("chiron-t-video", meta={"domain": "video-it", "audioClips": 3},
                   mp3s=["audio/seg/1.mp3", "audio/seg/2.mp3", "audio/seg/3.mp3"])
        r = A._recovery(s)
        self.assertTrue(r["audio_complete"]); self.assertFalse(r["needs_rebake"])

    def test_video_lesson_short_of_clips_needs_rebake(self):
        s = lesson("chiron-t-video-short", meta={"audioClips": 3}, mp3s=["audio/seg/1.mp3"])
        self.assertTrue(A._recovery(s)["needs_rebake"])

    def test_audio_none_flag(self):
        s = lesson("chiron-t-noaudio", meta={"audio": "none"})
        r = A._recovery(s)
        self.assertFalse(r["audio_expected"]); self.assertFalse(r["needs_rebake"])

    def test_no_audio_at_all_needs_rebake(self):
        self.assertTrue(A._recovery(lesson("chiron-t-empty"))["needs_rebake"])


if __name__ == "__main__":
    unittest.main()
