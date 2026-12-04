"""
Goal detection tests: does the bot play exactly one sound per goal, for both
teams, for every score from 0 to 20, and never otherwise?

Run from the project folder:
    python -m unittest discover -s tests -v

Two kinds of input:
- Real screenshots of the score boxes taken during play (tests/fixtures/live).
  These only cover the scores that came up: 0, 1, 2, 3, 4 and 6, plus goal
  flashes and digits caught mid-animation.
- Every score 0-20, built from the game's own digit images (images/*.png,
  an older HUD) thinned to the live stroke width, with the things that happen
  on screen: random 1-2 px shifts, pixel noise, changing background
  brightness, the dim shadow copy of each digit, goal-explosion flashes,
  in-between animation frames, and the box disappearing during replays.

The tracker is fed one read every READ_INTERVAL seconds, like the bot loop.
"""
import os
import random
import sys
import unittest
from unittest import mock

from PIL import Image, ImageChops, ImageDraw, ImageFilter

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import score_detector as sd          # noqa: E402
import RLScoreBot as bot             # noqa: E402

W, H = sd.REF_BOX_WIDTH, sd.REF_BOX_HEIGHT
PAD = sd.SEARCH_PAD
READ_INTERVAL = 0.13                 # seconds between reads in the bot loop
FIXTURES = os.path.join(HERE, "fixtures", "live")


# ── Building score-box images ─────────────────────────────────────────────────

def _digit_mask(n):
    """Score n as a thin white-on-black mask in the live stroke width."""
    img = Image.open(os.path.join(ROOT, "images", f"{n}.png"))
    img = img.resize((W, H), Image.Resampling.LANCZOS).convert("L")
    img = img.point(lambda p: 255 if p > 170 else 0)
    return img.filter(ImageFilter.MinFilter(3))   # old HUD strokes are thicker


MASKS = {n: _digit_mask(n) for n in range(21)}


def score_box(n, rng, shadow=True, flash=False, also=None):
    """
    A padded grayscale score box showing score n, as the bot captures it.
    shadow: the dim offset copy the HUD draws behind digits
    flash:  a bright goal-explosion glare over part of the box
    also:   another score drawn at full brightness (mid-animation overlap)
    """
    bg = rng.randint(40, 110)
    canvas = Image.new("L", (W + 2 * PAD, H + 2 * PAD), bg)
    dx, dy = rng.randint(-2, 2), rng.randint(-2, 2)
    if shadow:
        canvas.paste(160, (PAD + dx - 3, PAD + dy + 3), MASKS[n])
    if also is not None:
        canvas.paste(235, (PAD + dx + 2, PAD + dy - 1), MASKS[also])
    canvas.paste(rng.randint(225, 255), (PAD + dx, PAD + dy), MASKS[n])
    canvas = canvas.filter(ImageFilter.GaussianBlur(0.6))
    noise = Image.effect_noise(canvas.size, 8)
    canvas = ImageChops.add(canvas, noise, 1.0, -128)
    if flash:
        d = ImageDraw.Draw(canvas)
        x, y = rng.randint(0, W), rng.randint(0, H)
        r = rng.randint(15, 40)
        d.ellipse((x - r, y - r, x + r, y + r), fill=255)
    return canvas


def hidden_box(rng):
    """Box not on screen (replay, menus): dark background only."""
    return Image.new("L", (W + 2 * PAD, H + 2 * PAD), rng.randint(10, 60))


def fixture(name):
    return Image.open(os.path.join(FIXTURES, name)).convert("L")


# ── Feeding the tracker ───────────────────────────────────────────────────────

class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def read(img, full_search=False):
    """Read a box image the way the bot does after calibration (+-1 px)."""
    if full_search:
        return sd.read_region(img)[0]
    offsets = [(x, y) for x in range(PAD - 1, PAD + 2) for y in range(PAD - 1, PAD + 2)]
    return sd.read_region(img, offsets)[0]


class Feeder:
    """Runs a ScoreTracker over a sequence of frames on a fake clock."""

    def __init__(self, name="our"):
        self.clock = Clock()
        self.tracker = bot.ScoreTracker(name)
        self.sounds = []        # (time, score) for every goal sound

    def show(self, img, seconds, full_search=False):
        """Keep `img` on screen for `seconds` (one read every READ_INTERVAL)."""
        r = read(img, full_search)
        end = self.clock.now + seconds
        while self.clock.now < end:
            self.clock.now += READ_INTERVAL
            with mock.patch("time.monotonic", self.clock):
                if self.tracker.update(r):
                    self.sounds.append((self.clock.now, self.tracker.score))

    def show_frames(self, frames, seconds_each=READ_INTERVAL):
        for f in frames:
            self.show(f, seconds_each)


def play_goal(feeder, old, new, rng):
    """What the box shows around a goal: flash, digit animating in, replay."""
    for _ in range(rng.randint(2, 3)):                  # explosion glare, <0.5 s
        feeder.show(score_box(old, rng, flash=True), READ_INTERVAL)
    feeder.show(score_box(new, rng, also=old), READ_INTERVAL)   # in-between frame
    feeder.show(score_box(new, rng, flash=True), READ_INTERVAL)
    for _ in range(int(3 / READ_INTERVAL)):              # new digit, settling
        feeder.show(score_box(new, rng), READ_INTERVAL)
    feeder.show(hidden_box(rng), rng.uniform(4, 9))     # replay: box hidden
    for _ in range(int(4 / READ_INTERVAL)):              # kickoff and play
        feeder.show(score_box(new, rng), READ_INTERVAL)


# ── Tests ─────────────────────────────────────────────────────────────────────

class EveryScoreTo20(unittest.TestCase):
    """A full match to 20 for each team: one sound per goal, no extras."""

    def run_match(self, name, seed):
        rng = random.Random(seed)
        f = Feeder(name)
        for _ in range(int(3 / READ_INTERVAL)):
            f.show(score_box(0, rng), READ_INTERVAL)
        self.assertEqual(f.tracker.score, 0, "should start at 0")
        for n in range(20):
            before = len(f.sounds)
            play_goal(f, n, n + 1, rng)
            with self.subTest(team=name, goal=f"{n}->{n + 1}"):
                self.assertEqual(len(f.sounds) - before, 1, f"{n}->{n + 1}: expected exactly one sound")
                self.assertEqual(f.tracker.score, n + 1)
        return f

    def test_our_team_0_to_20(self):
        f = self.run_match("our", seed=1)
        self.assertEqual(len(f.sounds), 20)

    def test_their_team_0_to_20(self):
        f = self.run_match("their", seed=2)
        self.assertEqual(len(f.sounds), 20)

    def test_sound_comes_within_a_second(self):
        """Each sound plays within 1 s of the new digit settling on screen."""
        rng = random.Random(3)
        f = Feeder()
        f.show(score_box(0, rng), 2)
        for n in range(20):
            f.show(score_box(n, rng), 1)
            settled = f.clock.now
            f.show(score_box(n + 1, rng), 3)
            delay = f.sounds[-1][0] - settled
            with self.subTest(goal=f"{n}->{n + 1}"):
                self.assertLessEqual(delay, 1.0)


class NoFalseGoals(unittest.TestCase):

    def test_flash_without_goal_at_every_score(self):
        """Goal-explosion glare over the box (e.g. the other team scored) is ignored."""
        rng = random.Random(4)
        for n in range(21):
            f = Feeder()
            f.show(score_box(n, rng), 2)
            for _ in range(4):                              # 0.5 s of glare
                f.show(score_box(n, rng, flash=True), READ_INTERVAL)
            f.show(score_box(n, rng), 3)
            with self.subTest(score=n):
                self.assertEqual(f.sounds, [])

    def test_same_score_for_a_long_time(self):
        """60 s of normal noise and shifts at each score: no sounds."""
        rng = random.Random(5)
        for n in range(21):
            f = Feeder()
            for _ in range(int(60 / READ_INTERVAL / 5)):
                f.show(score_box(n, rng), READ_INTERVAL * 5)
            with self.subTest(score=n):
                self.assertEqual(f.sounds, [])

    def test_box_hidden_then_back(self):
        """Replays, menus, pause: box disappears and returns with the same score."""
        rng = random.Random(6)
        for n in range(21):
            f = Feeder()
            f.show(score_box(n, rng), 2)
            f.show(hidden_box(rng), 10)
            f.show(score_box(n, rng), 3)
            with self.subTest(score=n):
                self.assertEqual(f.sounds, [])


class MatchFlow(unittest.TestCase):

    def test_new_match_resets_without_sound(self):
        rng = random.Random(7)
        for n in range(1, 21):
            f = Feeder()
            f.show(score_box(n, rng), 2)
            f.show(hidden_box(rng), 15)                    # podium, menus, loading
            f.show(score_box(0, rng), 3)                    # new match
            with self.subTest(previous_score=n):
                self.assertEqual(f.sounds, [], "reset must not play a sound")
                self.assertEqual(f.tracker.score, 0)
            play_goal(f, 0, 1, rng)
            with self.subTest(previous_score=n, after="first goal of new match"):
                self.assertEqual(len(f.sounds), 1)

    def test_bot_starts_mid_match(self):
        """Started (or restarted) at any score: picks it up, counts the next goal."""
        rng = random.Random(8)
        for n in range(20):
            f = Feeder()
            f.show(score_box(n, rng), 2)
            with self.subTest(start_score=n):
                self.assertEqual(f.sounds, [])
            play_goal(f, n, n + 1, rng)
            with self.subTest(start_score=n, goal=f"{n}->{n + 1}"):
                self.assertEqual(len(f.sounds), 1)

    def test_both_teams_in_one_game(self):
        """Both boxes read every tick, goals in random order, each team to 20."""
        rng = random.Random(9)
        ours, theirs = Feeder("our"), Feeder("their")
        theirs.clock = ours.clock
        score = {"our": 0, "their": 0}
        goals = ["our"] * 20 + ["their"] * 20
        rng.shuffle(goals)

        def tick(seconds, flash=False, hide=False, override=None):
            end = ours.clock.now + seconds
            while ours.clock.now < end:
                for feeder, team in ((ours, "our"), (theirs, "their")):
                    n = score[team]
                    if hide:
                        img = hidden_box(rng)
                    elif override and team in override:
                        img = score_box(override[team][0], rng, also=override[team][1])
                    else:
                        img = score_box(n, rng, flash=flash)
                    r = read(img)
                    with mock.patch("time.monotonic", ours.clock):
                        if feeder.tracker.update(r):
                            feeder.sounds.append((ours.clock.now, feeder.tracker.score))
                ours.clock.now += READ_INTERVAL

        tick(2)
        for team in goals:
            old = score[team]
            score[team] += 1
            tick(0.4, flash=True)                   # glare over BOTH boxes
            tick(READ_INTERVAL, override={team: (score[team], old)})
            tick(3)
            tick(rng.uniform(4, 9), hide=True)
            tick(3)
        self.assertEqual(len(ours.sounds), 20, "our goals")
        self.assertEqual(len(theirs.sounds), 20, "their goals")
        self.assertEqual((ours.tracker.score, theirs.tracker.score), (20, 20))


class RealScreenshots(unittest.TestCase):
    """Screenshots captured from the game during play."""

    def test_same_digit_reads_look_the_same(self):
        groups = {}
        for name in os.listdir(FIXTURES):
            side, kind, _ = name[:-4].split("_")
            if kind.isdigit():
                groups.setdefault((side, int(kind)), []).append(read(fixture(name), full_search=True).glyph)
        for key, glyphs in groups.items():
            for g in glyphs[1:]:
                with self.subTest(box=key):
                    self.assertLessEqual(sd.glyph_difference(glyphs[0], g), bot.ScoreTracker.CHANGE_PIXELS // 2)

    def test_consecutive_real_digits_differ(self):
        pairs = [("left", 0, 1), ("left", 1, 2), ("left", 2, 3),
                 ("right", 0, 1), ("right", 1, 2), ("right", 2, 3), ("right", 3, 4)]
        for side, a, b in pairs:
            ga = read(fixture(f"{side}_{a}_a.png"), full_search=True).glyph
            gb = read(fixture(f"{side}_{b}_a.png"), full_search=True).glyph
            with self.subTest(box=side, change=f"{a}->{b}"):
                self.assertGreater(sd.glyph_difference(ga, gb), bot.ScoreTracker.CHANGE_PIXELS * 2)

    def _goal(self, side, old, new, between):
        f = Feeder()
        f.show(fixture(f"{side}_{old}_a.png"), 3, full_search=True)
        for name in between:
            f.show(fixture(name), READ_INTERVAL, full_search=True)
        f.show(fixture(f"{side}_{new}_a.png"), 3, full_search=True)
        return f

    def test_real_goal_2_to_3_left(self):
        """The goal that was missed on 2026-12-04 at 01:27:06."""
        f = self._goal("left", 2, 3, ["left_flash_b.png", "left_flash_c.png"])
        self.assertEqual(len(f.sounds), 1)

    def test_real_goals_right(self):
        for old, new, between in [(2, 3, ["right_anim_c.png", "right_anim_d.png"]),
                                  (3, 4, ["right_anim_a.png", "right_anim_e.png"]),
                                  (0, 1, ["right_anim_b.png"])]:
            f = self._goal("right", old, new, between)
            with self.subTest(change=f"{old}->{new}"):
                self.assertEqual(len(f.sounds), 1)

    def test_real_flash_without_goal(self):
        for frames in (["left_flash_a.png"], ["left_flash_b.png", "left_flash_c.png"],
                       ["left_flash_a.png", "left_flash_b.png", "left_flash_c.png"]):
            f = Feeder()
            f.show(fixture("left_2_a.png"), 3, full_search=True)
            for name in frames:
                f.show(fixture(name), READ_INTERVAL, full_search=True)
            f.show(fixture("left_2_b.png"), 3, full_search=True)
            with self.subTest(flash=frames):
                self.assertEqual(f.sounds, [])


class DigitShapes(unittest.TestCase):
    """The margins the tracker relies on, for every score 0-20."""

    def test_each_score_differs_from_the_next(self):
        rng = random.Random(10)
        for n in range(20):
            a, b = read(score_box(n, rng)).glyph, read(score_box(n + 1, rng)).glyph
            d = sd.glyph_difference(a, b)
            with self.subTest(change=f"{n}->{n + 1}", pixels=d):
                self.assertGreater(d, bot.ScoreTracker.CHANGE_PIXELS * 1.5)

    def test_each_score_matches_itself(self):
        rng = random.Random(11)
        for n in range(21):
            worst = max(sd.glyph_difference(read(score_box(n, rng)).glyph, read(score_box(n, rng)).glyph)
                        for _ in range(5))
            with self.subTest(score=n, pixels=worst):
                self.assertLess(worst, bot.ScoreTracker.CHANGE_PIXELS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
