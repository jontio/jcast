"""YouTube's links stop working: now and then at once, always after some hours.

The receiver has to notice and carry on with fresh ones, without the person on
the sofa having to do anything. A stand-in server refuses requests with 403,
as YouTube does. Nothing is shown or heard.
"""
import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "support"))
from harness import MEDIA_SECONDS, MediaServer, Phone, ReceiverProc, have, make_media  # noqa: E402

FLAKY = "jcastFLAKY1"
CLIP = {"id": FLAKY, "title": "Flaky clip", "duration": MEDIA_SECONDS}
PATH = "/flaky.mp4"
AGAIN = "looking the video up again"
# The fetcher tries a refused link three times. Five refusals make one whole
# request fail even if mpv has two connections open and they share them, and
# leave few enough that the fresh start which follows gets through.
DEAD = 5


@unittest.skipUnless(have("mpv", "ffmpeg"), "needs mpv and ffmpeg")
class RecoveryTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.media = MediaServer()
        url = cls.media.add_file(PATH, make_media())
        # A few seconds of read-ahead only, so the fetcher keeps going back for more while the clip plays.
        cls.rx = ReceiverProc({FLAKY: "proxy:" + url}, mpv_args="--vo=null --ao=null --cache-secs=4")

    @classmethod
    def tearDownClass(cls):
        cls.rx.close()
        cls.media.close()

    async def asyncSetUp(self):
        self.media.refuse(PATH, 0)
        self.phone = await Phone(self.rx.port).connect()
        await self.phone.pair(self.rx)
        self.log_from = len(self.rx.log())

    async def asyncTearDown(self):
        self.media.refuse(PATH, 0)
        seq = await self.phone.cmd("stop")
        await self.phone.settled(seq, lambda s: s["state"] == "idle", what="idle at teardown")
        await self.phone.close()

    def log(self):
        return self.rx.log()[self.log_from:]

    async def watch(self, until, timeout=25.0, what="status"):
        """Wait for a status that satisfies `until`; also return every state passed through on the way."""
        states = []

        def pred(s):
            states.append(s["state"])
            return until(s)

        return await self.phone.status(pred, timeout, what), states

    async def load(self, **kw):
        seq = await self.phone.cmd("load", video=CLIP, **kw)
        return seq, self.phone.cid

    async def test_a_link_refused_once_is_ridden_out_quietly(self):
        self.media.refuse(PATH, 1)
        seq, cid = await self.load()
        _, states = await self.watch(lambda s: s["acks"].get(cid, 0) >= seq and s["state"] == "playing", what="playing")
        self.assertNotIn("error", states)
        self.assertNotIn(AGAIN, self.log())

    async def test_a_link_refused_from_the_start_gets_a_fresh_start(self):
        self.media.refuse(PATH, DEAD)
        seq, cid = await self.load(pos=40)
        s, states = await self.watch(lambda s: s["acks"].get(cid, 0) >= seq and s["state"] == "playing", what="playing")
        self.assertNotIn("error", states)
        self.assertIn(AGAIN, self.log())
        self.assertAlmostEqual(s["pos"], 40.0, delta=1.0)

    async def test_links_that_die_while_watching_are_replaced_and_playback_carries_on(self):
        seq, cid = await self.load(pos=20)
        await self.watch(lambda s: s["acks"].get(cid, 0) >= seq and s["state"] == "playing" and s["pos"] > 22,
                         what="playing")
        self.media.refuse(PATH, DEAD)
        states = []
        for _ in range(100):                       # the fetcher runs into the refusal at its next chunk
            if AGAIN in self.log():
                break
            states.append((await self.phone.fresh())["state"])
            await asyncio.sleep(0.2)
        self.assertIn(AGAIN, self.log())
        a, more = await self.watch(lambda s: s["moving"] and s["pos"] > 24, what="playing again")
        states += more
        self.assertFalse(set(states) & {"error", "idle", "ended"}, states)
        # It carried on from where it was instead of starting again from the top or from 0:20.
        self.assertGreater(a["pos"], 23.0)
        self.assertLess(a["pos"], 60.0)
        await asyncio.sleep(3)
        b = await self.phone.fresh(lambda s: s["moving"])
        video, wall = b["pos"] - a["pos"], (b["now"] - a["now"]) / 1000
        self.assertAlmostEqual(video / wall, 1.0, delta=0.05)

    async def test_pause_survives_a_fresh_start(self):
        seq, cid = await self.load(pos=30)
        await self.watch(lambda s: s["acks"].get(cid, 0) >= seq and s["state"] == "playing", what="playing")
        seq = await self.phone.cmd("set", paused=True, pos=90)
        paused = await self.phone.settled(seq, lambda s: s["state"] == "paused", what="paused")
        self.assertAlmostEqual(paused["pos"], 90.0, delta=0.5)
        await asyncio.sleep(1.0)                   # let that seek finish fetching what it needs
        # Paused for hours, the links have died; the seek makes the fetcher find out.
        self.media.refuse(PATH, DEAD)
        seq = await self.phone.cmd("set", pos=150)
        for _ in range(100):
            if AGAIN in self.log():
                break
            await asyncio.sleep(0.2)
        self.assertIn(AGAIN, self.log())
        s, states = await self.watch(lambda s: s["acks"].get(cid, 0) >= seq and s["state"] == "paused", what="paused")
        self.assertNotIn("error", states)
        self.assertAlmostEqual(s["pos"], 150.0, delta=0.5)

    async def test_a_video_that_keeps_failing_shows_the_error_and_can_be_tried_again(self):
        before = self.media.hits(PATH)
        self.media.refuse(PATH, 1000)
        seq, cid = await self.load()
        failed, _ = await self.watch(lambda s: s["acks"].get(cid, 0) >= seq and s["state"] == "error", what="error")
        self.assertEqual(failed["error"]["code"], "playback")
        self.assertIn(AGAIN, self.log())
        self.assertGreaterEqual(self.media.hits(PATH) - before, 6)      # two goes, three tries each
        self.media.refuse(PATH, 0)
        seq, cid = await self.load()
        await self.watch(lambda s: s["acks"].get(cid, 0) >= seq and s["state"] == "playing", what="playing")


@unittest.skipUnless(have("mpv", "ffmpeg"), "needs mpv and ffmpeg")
class WakeTest(unittest.IsolatedAsyncioTestCase):
    """The desktop puts an idle screen to sleep. Casting has to wake it; nothing else will."""

    @classmethod
    def setUpClass(cls):
        cls.media = MediaServer()
        url = cls.media.add_file(PATH, make_media())
        cls.tmp = tempfile.TemporaryDirectory()
        cls.drm = os.path.join(cls.tmp.name, "drm")
        os.makedirs(os.path.join(cls.drm, "card0-HDMI-A-1"))
        with open(os.path.join(cls.drm, "card0-HDMI-A-1", "status"), "w") as f:
            f.write("connected\n")
        cls.marker = os.path.join(cls.tmp.name, "woken")
        cls.rx = ReceiverProc({FLAKY: url}, config={"wake_command": "sh -c 'echo woke >> \"$0\"' " + cls.marker},
                              extra_env={"JCAST_DRM_DIR": cls.drm})

    @classmethod
    def tearDownClass(cls):
        cls.rx.close()
        cls.media.close()
        cls.tmp.cleanup()

    def screen(self, state):
        with open(os.path.join(self.drm, "card0-HDMI-A-1", "dpms"), "w") as f:
            f.write(state + "\n")
        if os.path.exists(self.marker):
            os.remove(self.marker)

    async def woken(self, within=3.0):
        for _ in range(int(within / 0.1)):
            if os.path.exists(self.marker):
                return True
            await asyncio.sleep(0.1)
        return False

    async def test_casting_and_pressing_play_wake_a_sleeping_screen_and_leave_a_lit_one_alone(self):
        phone = await Phone(self.rx.port).connect()
        try:
            await phone.pair(self.rx)
            self.screen("On")
            seq = await phone.cmd("load", video=CLIP)
            await phone.settled(seq, lambda s: s["state"] == "playing", what="playing")
            self.assertFalse(await self.woken(1.0))

            seq = await phone.cmd("set", paused=True)
            await phone.settled(seq, lambda s: s["state"] == "paused", what="paused")
            await asyncio.sleep(5.2)                 # the screen is not poked more than once every few seconds
            self.screen("Off")                       # paused for a long time: the desktop blanks the screen
            seq = await phone.cmd("set", paused=False)
            await phone.settled(seq, lambda s: s["state"] == "playing", what="playing")
            self.assertTrue(await self.woken())

            seq = await phone.cmd("stop")
            await phone.settled(seq, lambda s: s["state"] == "idle", what="idle")
            await asyncio.sleep(5.2)
            self.screen("Off")
            seq = await phone.cmd("load", video=CLIP)
            await phone.settled(seq, lambda s: s["state"] == "playing", what="playing")
            self.assertTrue(await self.woken())
            self.assertIn("waking the screen", self.rx.log())
        finally:
            seq = await phone.cmd("stop")
            await phone.settled(seq, lambda s: s["state"] == "idle", what="idle at teardown")
            await phone.close()


if __name__ == "__main__":
    unittest.main()
