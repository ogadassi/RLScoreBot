"""
Volume tests: every sound ends up at the same loudness.

Run from the project folder:
    python -m unittest discover -s tests -v
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import normalize_sounds as ns   # noqa: E402

TARGET = ns.TARGET_LUFS


def make_sound(path, volume_db, seconds=6):
    """A test sound: a chord with a drum-like beat, at volume_db."""
    src = ("sine=f=220:d={s},sine=f=330:d={s},sine=f=440:d={s}".format(s=seconds))
    graph = f"{src.split(',')[0]}[a];{src.split(',')[1]}[b];{src.split(',')[2]}[c];" \
            f"[a][b][c]amix=inputs=3,volume={volume_db}dB"
    subprocess.run([ns._ffmpeg(), "-y", "-hide_banner", "-loglevel", "error",
                    "-filter_complex", graph, "-ar", "44100", path], check=True)


class NormalizeFile(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def check(self, name, volume_db, **kw):
        path = os.path.join(self.dir, name)
        make_sound(path, volume_db, **kw)
        ok, msg = ns.normalize_file(path)
        self.assertTrue(ok, msg)
        out = os.path.splitext(path)[0] + ".mp3"
        stats = ns.measure(out)
        self.assertAlmostEqual(stats["input_i"], TARGET, delta=ns.TOLERANCE_LU, msg=msg)
        self.assertLessEqual(stats["input_tp"], 0.0, "must not clip")
        return out, msg

    def test_quiet_file(self):
        self.check("quiet.mp3", -30)

    def test_loud_file(self):
        self.check("loud.mp3", +6)

    def test_peaky_quiet_file(self):
        """The original tay_tay.mp3 (-24.1 LUFS, sharp peaks) from git history:
        plain loudnorm stopped at -16.2 to protect its peaks."""
        path = os.path.join(self.dir, "tay_tay.mp3")
        with open(path, "wb") as f:
            got = subprocess.run(["git", "show", "560852c:sounds/tay_tay.mp3"], cwd=ROOT,
                                 stdout=f, stderr=subprocess.DEVNULL)
        if got.returncode != 0:
            self.skipTest("original tay_tay.mp3 not available from git")
        self.assertLess(ns.measure(path)["input_i"], -20)
        ok, msg = ns.normalize_file(path)
        self.assertTrue(ok, msg)
        stats = ns.measure(path)
        self.assertAlmostEqual(stats["input_i"], TARGET, delta=ns.TOLERANCE_LU, msg=msg)
        self.assertLessEqual(stats["input_tp"], 0.0, "must not clip")

    def test_wav_upload_becomes_mp3(self):
        out, _ = self.check("song.wav", -20)
        self.assertTrue(out.endswith(".mp3"))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "song.wav")), "original .wav removed")

    def test_already_right_is_not_re_encoded(self):
        out, _ = self.check("first.mp3", -20)
        before = os.path.getmtime(out)
        ok, msg = ns.normalize_file(out)
        self.assertTrue(ok)
        self.assertIn("already", msg)
        self.assertEqual(os.path.getmtime(out), before)


class FolderCheck(unittest.TestCase):
    """What the bot runs at startup and on >refresh / >normalize."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cache = ns.CACHE_PATH
        ns.CACHE_PATH = os.path.join(self.dir, "cache.json")

    def tearDown(self):
        ns.CACHE_PATH = self.cache
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_new_files_dropped_in_get_fixed_once(self):
        for name, vol in (("a.mp3", -25), ("b.mp3", 0), ("c.mp3", -14)):
            make_sound(os.path.join(self.dir, name), vol)
        first = ns.ensure_normalized(self.dir)
        self.assertEqual(len(first), 3)
        self.assertTrue(all(ok for _, ok, _ in first))
        for f in ("a.mp3", "b.mp3", "c.mp3"):
            self.assertAlmostEqual(ns.measure(os.path.join(self.dir, f))["input_i"], TARGET, delta=ns.TOLERANCE_LU)
        # second run: nothing new, nothing checked
        self.assertEqual(ns.ensure_normalized(self.dir), [])
        # a new file appears: only it is checked
        make_sound(os.path.join(self.dir, "d.mp3"), -30)
        third = ns.ensure_normalized(self.dir)
        self.assertEqual([f for f, _, _ in third], ["d.mp3"])


class TheRealSoundsFolder(unittest.TestCase):
    """Every sound the bot can play right now is at the target loudness."""

    def test_all_sounds_at_target(self):
        off = []
        for f in sorted(os.listdir(ns.SOUNDS_DIR)):
            if f.lower().endswith(".mp3"):
                stats = ns.measure(os.path.join(ns.SOUNDS_DIR, f))
                if abs(stats["input_i"] - TARGET) > ns.TOLERANCE_LU or stats["input_tp"] > 0.0:
                    off.append((f, round(stats["input_i"], 1), round(stats["input_tp"], 1)))
        self.assertEqual(off, [], "sounds not at -14 LUFS or clipping")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class UploadCommand(unittest.TestCase):
    """The bot's real >upload command, with a fake Discord message."""

    def test_upload_is_normalized(self):
        import asyncio
        import RLScoreBot as bot

        tmp = tempfile.mkdtemp()
        cache = ns.CACHE_PATH
        ns.CACHE_PATH = os.path.join(tmp, "cache.json")
        src = os.path.join(tmp, "incoming.mp3")
        make_sound(src, -32)                       # far too quiet

        class Attachment:
            filename = "incoming.mp3"
            async def save(self, dest):
                shutil.copy(src, dest)

        sent = []

        class Ctx:
            class message:
                attachments = [Attachment()]
            async def send(self, content=None, embed=None):
                sent.append(embed or content)

        old_dir, old_sounds = bot.SOUNDS_DIR_NAME, bot.sounds
        bot.SOUNDS_DIR_NAME = os.path.join(tmp, "sounds")   # absolute: utils.full_path keeps it
        os.makedirs(bot.SOUNDS_DIR_NAME)
        try:
            asyncio.run(bot.upload_cmd.callback(Ctx(), custom_name="test upload"))
            saved = os.path.join(bot.SOUNDS_DIR_NAME, "test_upload.mp3")
            self.assertTrue(os.path.isfile(saved))
            self.assertAlmostEqual(ns.measure(saved)["input_i"], TARGET, delta=ns.TOLERANCE_LU)
            volume = [f.value for f in sent[-1].fields if f.name == "Volume"][0]
            self.assertIn("-> -14", volume)
        finally:
            bot.SOUNDS_DIR_NAME, bot.sounds = old_dir, old_sounds
            ns.CACHE_PATH = cache
            shutil.rmtree(tmp, ignore_errors=True)
