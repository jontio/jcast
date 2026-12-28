"""The whole receiver, driven by a stand-in phone, playing a local clip in a real mpv.

Nothing is shown or heard: mpv runs with no video output and no audio output.
"""
import asyncio
import os
import struct
import sys
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "support"))
from harness import (MEDIA_SECONDS, MISSING_VIDEO, TEST_VIDEO_2, TEST_VIDEO_ID, MediaServer, Mouse, Phone,  # noqa: E402
                     ReceiverProc, have, make_media)
from jcast.controls import Layout  # noqa: E402
from jcast import wsserver  # noqa: E402

CLIP = {"id": TEST_VIDEO_ID, "title": "Test clip", "duration": MEDIA_SECONDS}
SLOW_VIDEO = "jcastSLOW01"          # the same clip from an address that takes its time to answer


@unittest.skipUnless(have("mpv", "ffmpeg"), "needs mpv and ffmpeg")
class ReceiverTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.media = MediaServer()
        url = cls.media.add_file("/clip.mp4", make_media())
        # The main clip goes through the chunked fetcher, as YouTube streams do; the second is opened directly.
        slow = cls.media.add_file("/slow.mp4", make_media())
        cls.media.slow("/slow.mp4", 1.0)
        cls.rx = ReceiverProc({TEST_VIDEO_ID: "proxy:" + url, TEST_VIDEO_2: url, SLOW_VIDEO: slow,
                               MISSING_VIDEO: "proxy:" + cls.media.base + "/missing.mp4"})

    @classmethod
    def tearDownClass(cls):
        cls.rx.close()
        cls.media.close()

    async def asyncSetUp(self):
        self.phones = []
        self.phone = await self.connect()
        self.token = await self.phone.pair(self.rx)

    async def asyncTearDown(self):
        if not self.phone.closed:
            seq = await self.phone.cmd("stop")
            await self.phone.settled(seq, lambda s: s["state"] == "idle", what="idle at teardown")
        for p in self.phones:
            await p.close()

    async def connect(self, **kw):
        phone = await Phone(self.rx.port, **kw).connect()
        self.phones.append(phone)
        return phone

    async def cli(self, *args):
        """Run the jcast command without stalling the test's event loop."""
        return await asyncio.to_thread(self.rx.cli, *args)

    async def pair_code(self):
        return await asyncio.to_thread(self.rx.pair_code)

    async def play(self, video=CLIP, **kw):
        seq = await self.phone.cmd("load", video=video, **kw)
        want = "paused" if kw.get("paused") else "playing"
        return await self.phone.settled(seq, lambda s: s["state"] == want, what=want)

    # ---------------------------------------------------------------- pairing

    async def test_pairing_and_reconnecting_with_the_token(self):
        again = await self.connect(cid="tab-2")
        await again.send({"t": "hello", "v": 1, "token": self.token, "name": "Renamed phone"})
        welcome = await again.expect("welcome")
        self.assertEqual(welcome["receiver"], "Test TV")
        self.assertEqual((await again.status(lambda s: True))["state"], "idle")
        self.assertIn("Renamed phone", (await self.cli("status")).stdout)

    async def test_wrong_code_wrong_token_and_unpaired_commands_are_refused(self):
        stranger = await self.connect(cid="tab-x")
        await stranger.cmd("load", video=CLIP)
        self.assertEqual((await stranger.expect("error"))["code"], "auth")
        await stranger.send({"t": "hello", "v": 1, "token": "not-the-token"})
        self.assertEqual((await stranger.expect("error"))["code"], "auth")
        await stranger.send({"t": "hello", "v": 99, "token": self.token})
        self.assertEqual((await stranger.expect("error"))["code"], "version")
        code = await self.pair_code()
        wrong = "%06d" % ((int(code) + 1) % 1000000)
        await stranger.send({"t": "pair", "code": wrong, "client": "x", "name": "Stranger"})
        self.assertEqual((await stranger.expect("error"))["code"], "pair_wrong")
        await stranger.send({"t": "pair", "code": "000 000 junk"})
        await stranger.expect("error")
        self.assertEqual(self.rx.status()["state"], "idle")

    async def test_five_wrong_codes_cancel_the_code(self):
        stranger = await self.connect(cid="tab-x")
        code = await self.pair_code()
        wrong = "%06d" % ((int(code) + 7) % 1000000)
        codes = []
        for _ in range(5):
            await stranger.send({"t": "pair", "code": wrong})
            codes.append((await stranger.expect("error"))["code"])
        self.assertEqual(codes, ["pair_wrong"] * 4 + ["pair_expired"])
        await stranger.send({"t": "pair", "code": code})
        self.assertEqual((await stranger.expect("error"))["code"], "pair_expired")

    async def test_a_phone_can_ask_for_a_code_to_be_shown(self):
        newcomer = await self.connect(cid="tab-n")
        await newcomer.send({"t": "pair_request", "name": "New phone"})
        self.assertEqual((await newcomer.expect("pair_pending"))["ttl"], 180)
        self.assertIn("pairing code for New phone", self.rx.log())

    async def test_the_code_is_shown_on_the_tv_even_when_nothing_is_playing(self):
        rx = ReceiverProc({}, notice_window=True)
        try:
            newcomer = await Phone(rx.port).connect()
            self.phones.append(newcomer)
            await newcomer.send({"t": "pair_request", "name": "New phone"})
            await newcomer.expect("pair_pending")
            sock = os.path.join(rx.home, "run", "mpv.sock")
            for _ in range(60):
                if os.path.exists(sock):
                    break
                await asyncio.sleep(0.1)
            self.assertTrue(os.path.exists(sock), "the player window was opened to show the code")
            self.assertEqual(rx.status()["state"], "idle", "showing a code is not playing anything")
            code = "".join(ch for ch in rx.log().split("pairing code for New phone: ")[1][:7] if ch.isdigit())
            await newcomer.send({"t": "pair", "code": code, "client": "c", "name": "New phone"})
            await newcomer.expect("paired")
            for _ in range(60):
                if rx.cli("status").returncode == 0 and not self._mpv_running(rx):
                    break
                await asyncio.sleep(0.1)
            self.assertFalse(self._mpv_running(rx), "and closed again once the phone was paired")
        finally:
            rx.close()

    @staticmethod
    def _mpv_running(rx):
        import subprocess
        out = subprocess.run(["pgrep", "-f", "input-ipc-server=" + os.path.join(rx.home, "run", "mpv.sock")],
                             capture_output=True, text=True)
        return bool(out.stdout.strip())

    async def test_web_pages_cannot_connect(self):
        page = await self.connect(origin="https://www.youtube.com")
        self.assertEqual(page.http_status, 403)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen("http://127.0.0.1:%d/nothing" % self.rx.port, timeout=5)
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()
        with urllib.request.urlopen("http://127.0.0.1:%d/" % self.rx.port, timeout=5) as r:
            self.assertIn("jcast is running on Test TV", r.read().decode())

    async def test_a_video_page_connects_with_its_token_but_cannot_pair(self):
        # Firefox gives an extension's page scripts the origin "null" (see the top of server.py).
        page = await self.connect(origin="null")
        self.assertEqual(page.http_status, 101)
        await page.send({"t": "pair_request", "name": "Sneaky"})
        self.assertEqual((await page.expect("error"))["code"], "pair_origin")
        await page.send({"t": "pair", "code": "123456", "name": "Sneaky"})
        self.assertEqual((await page.expect("error"))["code"], "pair_origin")
        await page.send({"t": "cmd", "cid": "x", "seq": 1, "op": "stop"})
        self.assertEqual((await page.expect("error"))["code"], "auth", "and does nothing without a token")
        await page.send({"t": "hello", "v": 1, "token": self.token, "name": "Test phone", "ext": "0.2.1", "via": "page"})
        await page.expect("welcome")
        self.assertIn("Test phone connected (from 127.0.0.1; to 127.0.0.1:%d; extension 0.2.1; from a video page)"
                      % self.rx.port, self.rx.log())

    async def test_the_log_says_how_hard_getting_through_was_and_why_connections_end(self):
        mark = "k" + os.urandom(3).hex()
        for _ in range(3):                          # three knocks reach us; the phone says it made five
            with urllib.request.urlopen("http://127.0.0.1:%d/health?k=%s" % (self.rx.port, mark), timeout=5) as r:
                self.assertEqual(r.read(), b"ok\n")
        with urllib.request.urlopen("http://127.0.0.1:%d/health?k=someone-else" % self.rx.port, timeout=5):
            pass                                    # another page's knock does not count
        page = await self.connect(origin="null")
        await page.send({"t": "hello", "v": 1, "token": self.token, "name": "Struggling phone", "ext": "0.2.1", "via": "page",
                         "tries": 5, "took": 14200, "k": mark,
                         "stats": {"answered": 1, "unanswered": 3, "refused": 1, "slow": 0, "shut": 0},
                         "last": 'no answer to "are you there?" in time'})
        await page.expect("welcome")
        log = self.rx.log()
        self.assertIn("Struggling phone connected (from 127.0.0.1; to 127.0.0.1:%d; attempt 5, after 14.2 s; "
                      "extension 0.2.1; from a video page)\n"
                      "  getting through: 3 knocks got no answer in time; 1 knock failed at once; 3 knocks reached this computer\n"
                      "  its last connection ended: no answer to \"are you there?\" in time\n" % self.rx.port, log)
        # How a connection ends: the phone says why, or it just drops.
        await page._frame(wsserver.OP_CLOSE, struct.pack("!H", 1000) + b"nobody looking")
        await asyncio.sleep(0.3)
        self.assertRegex(self.rx.log(), r"Struggling phone disconnected after \d+ s \(the phone let go: nobody looking\)")
        dropped = await self.connect(origin="null")
        await dropped.send({"t": "hello", "v": 1, "token": self.token, "name": "Vanishing phone"})
        await dropped.expect("welcome")
        dropped.writer.transport.abort()
        await asyncio.sleep(0.3)
        self.assertRegex(self.rx.log(), r"Vanishing phone disconnected after \d+ s \(the connection dropped without a goodbye\)")

    async def test_the_page_offers_a_new_extension_package_to_upload(self):
        import json as _json
        import zipfile
        package = os.path.join(self.rx.home, "data", "jcast-extension.zip")
        os.makedirs(os.path.dirname(package), exist_ok=True)
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/" % self.rx.port, timeout=5) as r:
                self.assertNotIn(".zip", r.read().decode(), "nothing offered until the installer leaves a package")
            with zipfile.ZipFile(package, "w") as z:
                z.writestr("manifest.json", _json.dumps({"version": "9.8.7"}))
            with urllib.request.urlopen("http://127.0.0.1:%d/" % self.rx.port, timeout=5) as r:
                self.assertIn('<a href="/jcast-9.8.7.zip">jcast-9.8.7.zip</a>', r.read().decode())
            with urllib.request.urlopen("http://127.0.0.1:%d/jcast-9.8.7.zip" % self.rx.port, timeout=5) as r:
                self.assertEqual(r.headers["Content-Type"], "application/zip")
                with open(package, "rb") as f:
                    self.assertEqual(r.read(), f.read())
        finally:
            os.remove(package)

    # --------------------------------------------------------------- playback

    async def test_play_keeps_real_time(self):
        first = await self.play()
        self.assertLess(first["pos"], 1.5)
        self.assertEqual(first["video"]["id"], TEST_VIDEO_ID)
        a = await self.phone.fresh(lambda s: s["moving"])
        await asyncio.sleep(3)
        b = await self.phone.fresh(lambda s: s["moving"])
        video, wall = b["pos"] - a["pos"], (b["now"] - a["now"]) / 1000
        self.assertAlmostEqual(video / wall, 1.0, delta=0.03)

    async def test_pause_holds_position_and_play_resumes(self):
        await self.play()
        seq = await self.phone.cmd("set", paused=True)
        paused = await self.phone.settled(seq, lambda s: s["state"] == "paused")
        self.assertFalse(paused["moving"])
        await asyncio.sleep(1)
        later = await self.phone.fresh()
        self.assertEqual((later["state"], later["pos"]), ("paused", paused["pos"]))
        seq = await self.phone.cmd("set", paused=False)
        resumed = await self.phone.settled(seq, lambda s: s["state"] == "playing")
        self.assertAlmostEqual(resumed["pos"], paused["pos"], delta=0.3)

    async def test_seek_lands_exactly_where_asked(self):
        await self.play()
        for target in (120.0, 12.5, 75.25):
            seq = await self.phone.cmd("set", pos=target)
            # The very next status already reports the target, before the seek has landed.
            self.assertEqual((await self.phone.settled(seq, lambda s: True))["pos"], target)
            landed = await self.phone.settled(seq, lambda s: s["state"] == "playing")
            self.assertAlmostEqual(landed["pos"], target, delta=0.25)

    async def test_seek_while_paused_stays_paused(self):
        await self.play(paused=True)
        seq = await self.phone.cmd("set", pos=90.0)
        await asyncio.sleep(1)
        s = await self.phone.settled(seq, lambda s: True)
        self.assertEqual(s["state"], "paused")
        self.assertAlmostEqual(s["pos"], 90.0, delta=0.1)

    async def test_speed_change(self):
        await self.play()
        seq = await self.phone.cmd("set", rate=2.0)
        await self.phone.settled(seq, lambda s: s["rate"] == 2.0 and s["moving"])
        await asyncio.sleep(0.6)
        a = await self.phone.fresh(lambda s: s["moving"])
        await asyncio.sleep(2)
        b = await self.phone.fresh(lambda s: s["moving"])
        self.assertAlmostEqual((b["pos"] - a["pos"]) / ((b["now"] - a["now"]) / 1000), 2.0, delta=0.1)

    async def test_start_position_and_paused_start(self):
        s = await self.play(pos=45.0, paused=True)
        self.assertAlmostEqual(s["pos"], 45.0, delta=0.1)
        self.assertTrue(s["paused"])

    async def test_seek_requested_while_still_loading_is_honoured(self):
        seq = await self.phone.cmd("load", video=CLIP)
        seq = await self.phone.cmd("set", pos=100.0)
        s = await self.phone.settled(seq, lambda s: s["state"] == "playing" and s["pos"] > 99)
        self.assertAlmostEqual(s["pos"], 100.0, delta=1.0)

    async def test_volume_and_mute(self):
        await self.play()
        seq = await self.phone.cmd("set", volume=35, muted=True)
        s = await self.phone.settled(seq, lambda s: True)
        self.assertEqual((s["volume"], s["muted"]), (35, True))
        seq = await self.phone.cmd("set", volume=250, muted=False)
        s = await self.phone.settled(seq, lambda s: True)
        self.assertEqual((s["volume"], s["muted"]), (100, False))

    async def test_the_mouse_on_the_tv_pauses_seeks_and_sets_the_volume(self):
        await self.play()
        mouse, lay = Mouse(self.rx), Layout(1280)
        # A click on the picture pauses, and the phone hears of it like anything else the TV does.
        await mouse.click(640, 300)
        s = await self.phone.fresh(lambda s: s["paused"], what="paused by a click on the picture")
        self.assertEqual(s["state"], "paused")
        # The click brought the controls up. Their play button starts it again.
        await mouse.click(lay.play_x, lay.row_y)
        await self.phone.fresh(lambda s: s["state"] == "playing", what="playing again from the play button")
        # Dragging the timeline: nothing moves until it is let go, half-way along.
        y = lay.bar_y + 2
        await mouse.move(lay.bar_x + lay.bar_w * 0.2, y)
        await mouse.down()
        await mouse.move(lay.bar_x + lay.bar_w * 0.5, y - 60)
        await asyncio.sleep(0.6)
        self.assertLess((await self.phone.fresh())["pos"], 20, "still where it was while the button is held")
        await mouse.up()
        s = await self.phone.fresh(lambda s: s["state"] == "playing" and s["pos"] > MEDIA_SECONDS / 2 - 1, what="seek by drag")
        self.assertAlmostEqual(s["pos"], MEDIA_SECONDS / 2, delta=3.0)
        # The volume: the slider, the speaker button and the wheel.
        await mouse.drag(lay.vol_x + lay.vol_w * 0.9, lay.row_y, lay.vol_x + lay.vol_w * 0.5, lay.row_y)
        await self.phone.fresh(lambda s: s["volume"] == 50, what="volume from the slider")
        await mouse.click(lay.mute_x, lay.row_y)
        await self.phone.fresh(lambda s: s["muted"], what="muted by the speaker button")
        await mouse.click(lay.mute_x, lay.row_y)
        await self.phone.fresh(lambda s: not s["muted"], what="and back")
        await mouse.wheel(up=True)
        await self.phone.fresh(lambda s: s["volume"] == 55, what="volume from the wheel")
        # A miss among the buttons does nothing at all.
        await mouse.click(640, lay.row_y)
        await asyncio.sleep(0.5)
        s = await self.phone.fresh()
        self.assertEqual((s["state"], s["volume"], s["muted"]), ("playing", 55, False))
        log = self.rx.log()
        self.assertIn("mouse: pause", log)
        self.assertIn("mouse: play", log)
        self.assertIn("mouse: seek to 1:30", log)
        # Leave the volume as the other tests expect to find it.
        seq = await self.phone.cmd("set", volume=100)
        await self.phone.settled(seq, lambda s: s["volume"] == 100)

    async def test_the_mouse_does_nothing_until_something_is_playing(self):
        # This video's address sits on every request for a second, so there is time to click while it loads.
        seq = await self.phone.cmd("load", video={"id": SLOW_VIDEO, "title": "Slow clip"}, paused=True)
        mouse = Mouse(self.rx)
        for _ in range(100):                            # the player takes a moment to come up
            try:
                await mouse.click(640, 300)
                break
            except OSError:
                await asyncio.sleep(0.02)
        else:
            self.fail("the player never came up")
        self.assertEqual((await self.phone.fresh())["state"], "loading", "the click came while it was still loading")
        s = await self.phone.settled(seq, lambda s: s["state"] == "paused", what="loaded paused, as asked")
        self.assertTrue(s["paused"])
        await asyncio.sleep(0.5)
        self.assertEqual((await self.phone.fresh())["state"], "paused", "the early click was not kept for later")

    async def test_switching_videos_and_stop(self):
        await self.play()
        second = await self.play(video={"id": TEST_VIDEO_2, "title": "Second"}, pos=30.0)
        self.assertEqual(second["video"]["id"], TEST_VIDEO_2)
        self.assertGreater(second["gen"], 1)
        self.assertAlmostEqual(second["pos"], 30.0, delta=0.5)
        seq = await self.phone.cmd("stop")
        self.assertIsNone((await self.phone.settled(seq, lambda s: s["state"] == "idle"))["video"])

    async def test_end_of_video_then_back_to_idle(self):
        await self.play()
        seq = await self.phone.cmd("set", pos=MEDIA_SECONDS - 1.0)
        ended = await self.phone.settled(seq, lambda s: s["state"] == "ended", what="ended")
        self.assertAlmostEqual(ended["pos"], MEDIA_SECONDS, delta=0.2)
        # Dragging back from the end plays again, as it does on YouTube.
        seq = await self.phone.cmd("set", pos=10.0)
        await self.phone.settled(seq, lambda s: s["state"] == "playing")
        seq = await self.phone.cmd("set", pos=MEDIA_SECONDS - 0.5)
        await self.phone.settled(seq, lambda s: s["state"] == "ended", what="ended again")
        await self.phone.status(lambda s: s["state"] == "idle", what="idle after the end timeout")

    async def test_unplayable_video_reports_an_error_and_recovers(self):
        seq = await self.phone.cmd("load", video={"id": MISSING_VIDEO, "title": "Gone"})
        failed = await self.phone.settled(seq, lambda s: s["state"] == "error", what="error")
        self.assertEqual(failed["error"]["code"], "playback")
        self.assertTrue(failed["error"]["message"])
        self.assertEqual((await self.play())["state"], "playing")

    async def test_bad_commands_do_no_harm(self):
        await self.play()
        seq = await self.phone.cmd("load", video={"id": "file:///etc/passwd"})
        self.assertEqual((await self.phone.expect("error"))["code"], "bad_video")
        seq = await self.phone.cmd("set", pos="NaN", rate=None, paused="yes", volume=[1])
        s = await self.phone.settled(seq, lambda s: True)
        self.assertEqual((s["state"], s["video"]["id"], s["rate"]), ("playing", TEST_VIDEO_ID, 1.0))
        await self.phone.send({"t": "nonsense"})
        self.assertEqual((await self.phone.expect("error"))["code"], "unknown")

    async def test_a_resent_command_is_not_run_twice(self):
        await self.play()
        seq = await self.phone.cmd("set", pos=60.0)
        await self.phone.settled(seq, lambda s: s["state"] == "playing")
        await asyncio.sleep(1.2)
        await self.phone.send({"t": "cmd", "cid": self.phone.cid, "seq": seq, "op": "set", "pos": 60.0})
        await asyncio.sleep(0.5)
        self.assertGreater((await self.phone.fresh())["pos"], 61.0)

    async def test_every_phone_sees_what_another_one_did(self):
        other = await self.connect(cid="tab-other")
        await other.send({"t": "hello", "v": 1, "token": self.token})
        await other.expect("welcome")
        await self.play()
        seen = await other.status(lambda s: s["state"] == "playing")
        self.assertEqual(seen["ctl"], self.phone.cid)
        self.assertEqual(seen["video"]["title"], "Test clip")
        self.assertEqual(seen["acks"][self.phone.cid], self.phone.seq)

    async def test_command_line_play_status_and_stop(self):
        self.assertEqual((await self.cli("play", "https://youtu.be/" + TEST_VIDEO_ID, "--start", "20")).returncode, 0)
        s = await self.phone.status(lambda s: s["state"] == "playing")
        self.assertAlmostEqual(s["pos"], 20.0, delta=0.5)
        out = (await self.cli("status")).stdout
        self.assertIn("playing at 0:2", out)
        self.assertEqual((await self.cli("stop")).returncode, 0)
        await self.phone.status(lambda s: s["state"] == "idle")

    async def test_forgetting_a_phone_disconnects_it(self):
        out = await self.cli("forget", "--all")
        self.assertIn("Forgot", out.stdout)
        await asyncio.sleep(0.5)
        self.assertTrue(self.phone.closed)
        again = await self.connect()
        await again.send({"t": "hello", "v": 1, "token": self.token})
        self.assertEqual((await again.expect("error"))["code"], "auth")


if __name__ == "__main__":
    unittest.main()
