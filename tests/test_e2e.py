"""Everything together: the real extension in a real Firefox, driving the real receiver.

Firefox runs headless with its volume at zero and mpv runs with no window and
no sound, so nothing appears on screen. YouTube is played by a stand-in page
(tests/fakeyt/watch.html) so the tests are repeatable and need no network.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "support"))
from harness import (MISSING_VIDEO, ROOT, TEST_VIDEO_2, TEST_VIDEO_ID, Gate, MediaServer, ReceiverProc,  # noqa: E402
                     have, make_media)
from webdriver import Firefox, WebDriverError, zip_dir_base64  # noqa: E402

EXT_ID = "jcast-tv@jcast.local"
EXT_UUID = "5f1c7c1e-3b0a-4c2e-9d55-6a1e0c9b7f21"
EXT = "moz-extension://" + EXT_UUID
ENTER = ""
ARTIFACTS = os.path.join(ROOT, "tests", ".cache", "shots")


def _widen(manifest):
    """Let the content script run on the stand-in pages as well as on the real sites."""
    manifest["content_scripts"][0]["matches"].append("http://127.0.0.1/*")
    manifest["content_scripts"][2]["matches"].append("http://localhost/*")     # a player in a frame from elsewhere
    return manifest


# The stand-ins for the sites other than YouTube (tests/fakesite/page.html): the address each is
# served at, and the key of the video it stands for.
SITE_PAGES = {"/vimeo.com/22439234": "vimeo:22439234",
              "/m.twitch.tv/TestChannel": "twitch:testchannel",
              "/www.ted.com/talks/a_talk_about_tests": "ted:a_talk_about_tests",
              "/archive.org/details/Test_Film": "archive:Test_Film",
              "/www.dailymotion.com/video/x7test1": "dailymotion:x7test1",
              "/geo.dailymotion.com/player.html": None}


@unittest.skipUnless(have("mpv", "ffmpeg", "geckodriver", "firefox"), "needs mpv, ffmpeg, Firefox and geckodriver")
class EndToEnd(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        os.makedirs(ARTIFACTS, exist_ok=True)
        cls.media = MediaServer()
        clip = cls.media.add_file("/media/clip.mp4", make_media())
        catalogue = {TEST_VIDEO_ID: {"title": "First clip", "src": "/media/clip.mp4"},
                     TEST_VIDEO_2: {"title": "Second clip", "src": "/media/clip.mp4"},
                     MISSING_VIDEO: {"title": "Only the phone has this", "src": "/media/clip.mp4"}}
        with open(os.path.join(ROOT, "tests", "fakeyt", "watch.html"), "r", encoding="utf-8") as f:
            page = f.read().replace("__CATALOGUE__", json.dumps(catalogue))
        cls.media.add_page("/watch", page)
        cls.media.add_page("/", page)
        with open(os.path.join(ROOT, "tests", "fakesite", "page.html"), "r", encoding="utf-8") as f:
            other = f.read().replace("__SRC__", "/media/clip.mp4").replace("__FRAMES__", "http://localhost:%d" % cls.media.port)
        for path in SITE_PAGES:
            cls.media.add_page(path, other)
        cls.rx = None
        cls.gate = None
        cls.ff = None
        try:
            sources = {TEST_VIDEO_ID: "proxy:" + clip, TEST_VIDEO_2: "proxy:" + clip,
                       MISSING_VIDEO: "proxy:" + cls.media.base + "/media/none.mp4"}
            sources.update({key: clip for key in SITE_PAGES.values() if key})
            cls.rx = ReceiverProc(sources, config={"ended_timeout": 4.0})
            # The extension reaches the receiver through a doorway that the tests can make
            # misbehave like a phone's network (tests 18 to 21). Otherwise it passes everything.
            cls.gate = Gate(cls.rx.port)
            cls.ff = Firefox(prefs={"extensions.webextensions.uuids": json.dumps({EXT_ID: EXT_UUID}),
                                    # Let the stand-in player frame be told the full address of the page it
                                    # is on. On the real site the page's host alone says whose page it is.
                                    "network.http.referer.disallowCrossSiteRelaxingDefault": False},
                             log_path=os.path.join(ARTIFACTS, "geckodriver.log"))
            cls.ff.set_window(1100, 800)
            # JCAST_EXT_DIR: run the same tests against another copy of the extension (an older one, say).
            ext_dir = os.environ.get("JCAST_EXT_DIR") or os.path.join(ROOT, "extension")
            with open(os.path.join(ext_dir, "manifest.json"), "r", encoding="utf-8") as f:
                cls.ext_version = json.load(f)["version"]
            cls.ff.install_addon(zip_dir_base64(ext_dir, _widen))
            cls.page = cls.ff.handle()
            cls.panel = cls.ff._s("POST", "/window/new", {"type": "window"})["handle"]
            cls._pair()
        except Exception:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        if cls.ff:
            cls.ff.quit()
        if cls.gate:
            cls.gate.close()
        if cls.rx:
            cls.rx.close()
        cls.media.close()

    # ------------------------------------------------------------- helpers

    @classmethod
    def _pair(cls):
        """Pair the way a person would: through the settings page, typing the code from the TV."""
        ff = cls.ff
        ff.switch(cls.panel)
        ff.get(EXT + "/options/options.html")
        ff.wait("return !document.getElementById('connect-form').hidden", what="connect form")
        ff.js("document.getElementById('host').value = arguments[0];"
              "document.querySelector('details').open = true;"
              "document.getElementById('port').value = arguments[1];"
              "document.getElementById('device').value = 'Test browser';"
              "document.getElementById('connect-button').click();", "http://127.0.0.1/", cls.gate.port)
        ff.wait("return !document.getElementById('code-form').hidden", what="code form")
        shown = re.findall(r"pairing code for Test browser: (\d{3}) (\d{3})", cls.rx.log())
        assert shown, cls.rx.log()
        code = "".join(shown[-1])
        wrong = "%06d" % ((int(code) + 1) % 1000000)
        ff.js("document.getElementById('code').value = arguments[0]; document.getElementById('code-button').click();", wrong)
        ff.wait("return !document.getElementById('code-error').hidden", what="wrong-code message")
        cls.wrong_code_message = ff.js("return document.getElementById('code-error').textContent")
        ff.js("document.getElementById('code').value = arguments[0]; document.getElementById('code-button').click();", code)
        ff.wait("return !document.getElementById('paired').hidden && document.getElementById('tv-link').textContent === 'Connected'",
                what="paired and connected")
        cls.paired_name = ff.js("return document.getElementById('tv-name').textContent")
        cls.about = ff.js("return (document.getElementById('about') || {}).textContent || ''")
        ff.screenshot(os.path.join(ARTIFACTS, "settings-paired.png"))
        ff.get(EXT + "/popup/popup.html")
        ff.wait("return document.getElementById('toggle').textContent.length > 0", what="popup")
        ff.switch(cls.page)

    def setUp(self):
        self.framed = False
        self.gate.swallow(False)
        self.gate.hole(False)
        self.open_popup()
        self.rx.cli("stop")
        self.set_casting(False)
        self.ff.switch(self.page)
        self.open(TEST_VIDEO_ID)

    def open(self, video_id, extra=""):
        self.ff.get("%s/watch?v=%s%s" % (self.media.base, video_id, extra))
        self.ff.wait("return window.fake && fake.state().ready >= 3 && !fake.state().paused && fake.state().t > 0.2",
                     what="stand-in page playing")

    def open_site(self, path, framed=False, playing=True):
        """Open the stand-in for one of the other sites. `framed`: its video is in a frame inside the page."""
        self.framed = framed
        self.ff.get(self.media.base + path)
        if playing:
            self.wait_phone(lambda p: p and p["ready"] >= 3 and not p["paused"] and p["t"] > 0.2, "stand-in page playing")
        else:
            self.wait_phone(lambda p: p is not None, "stand-in page")

    def in_player(self, script, *args):
        """Run a script where the stand-in's video is: the page, or the player's frame inside it."""
        if not self.framed:
            return self.ff.js(script, *args)
        try:
            self.ff._s("POST", "/frame", {"id": 0})
            return self.ff.js(script, *args)
        except WebDriverError:
            return None                             # the frame has not arrived yet
        finally:
            self.ff._s("POST", "/frame", {"id": None})

    def phone(self):
        return self.in_player("return window.fake ? fake.state() : null")

    def tv(self):
        return self.rx.status()

    def casting(self):
        self.ff.switch(self.panel)
        try:
            return self.ff.js("return document.getElementById('toggle').textContent") == "Turn casting off"
        finally:
            self.ff.switch(self.page)

    def set_casting(self, on):
        """Flip the switch in the toolbar popup."""
        self.ff.switch(self.panel)
        try:
            label = "Turn casting off" if on else "Turn casting on"
            if self.ff.js("return document.getElementById('toggle').textContent") != label:
                self.ff.js("document.getElementById('toggle').click()")
                self.ff.wait("return document.getElementById('toggle').textContent === arguments[0]", label, what=label)
        finally:
            self.ff.switch(self.page)

    def wait_tv(self, pred, what, timeout=15.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.tv()
            if pred(last):
                return last
            time.sleep(0.05)
        self.fail("TV never reached: %s (last: %s %s at %.2f)\n%s" % (
            what, last["state"], (last.get("video") or {}).get("id"), last["pos"], self.rx.log()[-800:]))

    def wait_phone(self, pred, what, timeout=10.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.phone()
            if pred(last):
                return last
            time.sleep(0.05)
        self.fail("phone never reached: %s (last: %r)" % (what, last))

    def gap(self):
        """Seconds between the TV's position and the phone's, sampled as close together as possible."""
        tv = self.tv()
        phone = self.phone()
        return tv["pos"] - phone["t"], tv, phone

    def wait_in_step(self, tolerance=0.2, timeout=12.0, what="phone in step with the TV"):
        deadline = time.monotonic() + timeout
        good = 0
        gap = None
        while time.monotonic() < deadline:
            gap, tv, phone = self.gap()
            good = good + 1 if abs(gap) <= tolerance and tv["video"] and tv["video"]["id"] == phone["id"] else 0
            if good >= 4:                       # steady, not a lucky crossing
                return gap
            time.sleep(0.1)
        self.fail("%s: gap stayed at %.3f s" % (what, gap))

    def connections(self):
        """How many times the extension has got through to the receiver so far."""
        return len(re.findall(r"^Test browser connected", self.rx.log(), re.M))

    def wait_connections(self, count, timeout):
        """Wait for the extension to get through again; returns how long that took."""
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if self.connections() >= count:
                return time.monotonic() - start
            time.sleep(0.05)
        self.fail("the extension did not reconnect within %.0f s\n%s" % (timeout, self.rx.log()[-600:]))

    def unanswered(self):
        """Connections Firefox has begun to the receiver and had no reply to yet (None if we cannot tell)."""
        if not shutil.which("ss"):
            return None
        out = subprocess.run(["ss", "-Htan", "state", "syn-sent", "dport = :%d" % self.gate.port],
                             stdout=subprocess.PIPE, universal_newlines=True).stdout
        return len([line for line in out.splitlines() if line.strip()])

    def open_popup(self):
        self.ff.switch(self.panel)
        try:
            if not self.ff.url().startswith(EXT + "/popup/"):
                self.ff.get(EXT + "/popup/popup.html")
                self.ff.wait("return document.getElementById('toggle').textContent.length > 0", what="popup")
        finally:
            self.ff.switch(self.page)

    def put_phone_away(self):
        """As when the phone is locked: no page of the extension's can be seen any more."""
        self.ff.switch(self.panel)
        self.ff.get("about:blank")                  # the toolbar popup is closed
        self.ff.switch(self.page)
        other = self.ff.new_tab()                   # and the video's page goes to the background
        self.ff.switch(other)

    def pick_phone_up(self):
        self.ff.close_tab()
        self.ff.switch(self.page)

    def cast_with_page_button(self):
        """Tap the round jcast button on the page, then its main button."""
        w, h = self.ff.js("return [innerWidth, innerHeight]")
        self.ff.click_at(w - 48, h - 48)
        time.sleep(0.3)
        self.ff.press(ENTER)

    def start_casting(self):
        self.set_casting(True)
        tv = self.wait_tv(lambda s: s["state"] == "playing" and s["video"]["id"] == self.phone()["id"], "playing the phone's video")
        self.wait_in_step()
        return tv

    # --------------------------------------------------------------- tests

    def test_01_pairing_went_through_the_settings_page(self):
        self.assertEqual(self.paired_name, "Test TV")
        self.assertIn("not right", self.wrong_code_message)
        self.assertIn("Test browser", self.rx.cli("status").stdout)
        # Updates are installed by hand: the page says which version this is, and so does the TV's log.
        self.assertEqual(self.about, "jcast extension " + self.ext_version)
        self.assertRegex(self.rx.log(), r"Test browser connected \(from 127\.0\.0\.1; to 127\.0\.0\.1:\d+; "
                                        r"extension %s; from jcast's own pages\)" % re.escape(self.ext_version))

    def test_02_nothing_happens_until_casting_is_turned_on(self):
        time.sleep(1.5)
        self.assertEqual(self.tv()["state"], "idle")
        phone = self.phone()
        self.assertFalse(phone["muted"])
        self.assertEqual(phone["rate"], 1)

    def test_03_the_page_button_casts_from_where_the_phone_is(self):
        self.ff.js("fake.video.currentTime = 42")
        self.wait_phone(lambda p: not p["seeking"] and p["t"] >= 42, "phone at 0:42")
        self.cast_with_page_button()
        tv = self.wait_tv(lambda s: s["state"] == "playing", "playing")
        self.assertEqual(tv["video"], {"id": TEST_VIDEO_ID, "title": "First clip", "live": False, "duration": tv["duration"]})
        self.assertGreater(tv["pos"], 41.5)
        self.assertTrue(self.casting())
        self.wait_phone(lambda p: p["muted"], "phone muted while the TV plays")
        self.wait_in_step()
        self.ff.screenshot(os.path.join(ARTIFACTS, "page-casting.png"))
        w, h = self.ff.js("return [innerWidth, innerHeight]")
        self.ff.click_at(w - 48, h - 48)
        time.sleep(0.4)
        self.ff.screenshot(os.path.join(ARTIFACTS, "page-panel.png"))
        self.ff.press(ENTER)                        # the panel's main button is now "Stop casting"
        self.wait_tv(lambda s: s["state"] == "idle", "idle after Stop casting")
        phone = self.wait_phone(lambda p: not p["muted"], "phone has its sound back")
        self.assertFalse(phone["paused"], "and carries on playing by itself")
        self.assertFalse(self.casting())

    def test_04_pause_and_play_carry_over(self):
        self.start_casting()
        self.ff.js("fake.video.pause()")
        paused = self.wait_tv(lambda s: s["state"] == "paused", "paused")
        phone = self.wait_phone(lambda p: p["paused"] and abs(p["t"] - paused["pos"]) < 0.13, "phone lined up with the paused TV")
        self.assertTrue(phone["paused"])
        time.sleep(1.0)
        self.assertEqual(self.tv()["pos"], paused["pos"])
        self.ff.js("fake.video.play()")
        self.wait_tv(lambda s: s["state"] == "playing", "playing again")
        self.wait_in_step()

    def test_04b_a_pause_on_a_busy_phone_still_reaches_the_tv(self):
        # A pause is passed on after a moment's check (was it the page going to the background?).
        # If the page is busy just then, the regular tick can come first. It used to see the TV
        # still playing and start the phone's video again, and the pause was lost.
        self.start_casting()
        for _ in range(4):
            # The page's own handler for the pause runs just after jcast's, and keeps the page busy.
            self.ff.js("fake.video.addEventListener('pause', () => { const until = performance.now() + 400; "
                       "while (performance.now() < until) {} }, { once: true }); fake.video.pause();")
            self.wait_tv(lambda s: s["state"] == "paused", "paused, busy page or not", timeout=5)
            # Play straight after, on a busy page: if the regular tick comes before the play event,
            # the TV is still paused and the tick must not take the playing video for something to
            # correct. Which comes first is up to Firefox, so this does not always catch that; the
            # whole suite once did, here, when the test pressed play just as the TV paused.
            self.ff.js("window.__pausedAgain = 0; fake.video.addEventListener('pause', () => window.__pausedAgain++);"
                       "fake.video.play(); const until = performance.now() + 300; while (performance.now() < until) {}")
            self.wait_tv(lambda s: s["state"] == "playing", "playing again", timeout=5)
            time.sleep(0.6)
            self.assertEqual(self.ff.js("return window.__pausedAgain"), 0, "the play pressed on the phone was not undone")

    def test_05_dragging_the_timeline_carries_over(self):
        self.start_casting()
        for target in (120.0, 15.0, 97.5):
            self.ff.js("fake.video.currentTime = arguments[0]", target)
            tv = self.wait_tv(lambda s: s["state"] == "playing" and abs(s["pos"] - target) < 3, "TV at %.1f" % target)
            self.assertGreaterEqual(tv["pos"], target - 0.1)
            self.wait_in_step()
        # A drag sends a burst of positions: the TV must end up at the last one.
        self.ff.js("for (const t of [20, 30, 40, 50, 60, 70]) fake.video.currentTime = t;")
        self.wait_tv(lambda s: s["state"] == "playing" and 69.9 < s["pos"] < 73, "TV at the end of the drag")
        self.wait_in_step()

    def test_06_seeking_while_paused(self):
        self.start_casting()
        self.ff.js("fake.video.pause()")
        self.wait_tv(lambda s: s["state"] == "paused", "paused")
        self.ff.js("fake.video.currentTime = 133")
        tv = self.wait_tv(lambda s: abs(s["pos"] - 133) < 0.2, "TV moved to 2:13")
        self.assertEqual(tv["state"], "paused")
        time.sleep(1.0)
        phone = self.phone()
        self.assertTrue(phone["paused"])
        self.assertAlmostEqual(phone["t"], 133, delta=0.2)

    def test_07_speed_carries_over(self):
        self.start_casting()
        self.ff.js("document.getElementById('movie_player').setPlaybackRate(1.5)")
        self.wait_tv(lambda s: s["rate"] == 1.5, "TV at 1.5x")
        self.wait_in_step(tolerance=0.3)
        a = self.phone()
        time.sleep(2.0)
        b = self.phone()
        self.assertAlmostEqual((b["t"] - a["t"]) / 2.0, 1.5, delta=0.2)
        self.assertEqual(b["speed"], 1.5, "YouTube's own setting is untouched by our corrections")
        self.ff.js("document.getElementById('movie_player').setPlaybackRate(1)")
        self.wait_tv(lambda s: s["rate"] == 1.0, "TV back at 1x")

    def test_08_what_happens_on_the_tv_shows_on_the_phone(self):
        self.start_casting()
        self.rx.cli("pause")
        phone = self.wait_phone(lambda p: p["paused"], "phone paused because the TV was")
        self.assertEqual(self.tv()["state"], "paused")
        self.rx.cli("seek", "150")
        self.wait_phone(lambda p: abs(p["t"] - 150) < 0.2, "phone moved to 2:30 with the TV")
        self.rx.cli("resume")
        self.wait_phone(lambda p: not p["paused"], "phone playing again")
        self.assertEqual(self.wait_tv(lambda s: s["state"] == "playing", "TV playing")["state"], "playing")
        self.wait_in_step()
        # Flipping quickly on the TV must not be echoed back by the phone as a request of its own.
        for _ in range(3):
            self.rx.cli("pause")
            self.wait_phone(lambda p: p["paused"], "phone paused")
            self.rx.cli("resume")
            self.wait_phone(lambda p: not p["paused"], "phone playing")
        time.sleep(1.0)
        self.assertEqual(self.tv()["state"], "playing")
        self.rx.cli("pause")
        self.rx.cli("resume")
        self.rx.cli("pause")
        time.sleep(1.5)
        self.assertEqual(self.tv()["state"], "paused")
        self.assertTrue(self.phone()["paused"])

    def test_09_picking_another_video_switches_the_tv(self):
        self.start_casting()
        first_gen = self.tv()["gen"]
        self.ff.js("fake.goto(arguments[0])", TEST_VIDEO_2)
        tv = self.wait_tv(lambda s: s["state"] == "playing" and s["video"]["id"] == TEST_VIDEO_2, "second video on the TV")
        self.assertEqual(tv["video"]["title"], "Second clip")
        self.assertGreater(tv["gen"], first_gen)
        self.assertLess(tv["pos"], 5.0, "a newly opened video starts from the top")
        self.assertTrue(self.wait_phone(lambda p: p["muted"], "still muted")["muted"])
        self.wait_in_step()

    def test_10_locking_the_phone_leaves_the_tv_playing(self):
        self.open(TEST_VIDEO_ID, "&bgpause=1")      # this page pauses itself in the background, as YouTube does
        self.start_casting()
        before = self.tv()
        other = self.ff.new_tab()                   # stand-in for locking the phone: the page goes to the background
        self.ff.switch(other)
        time.sleep(3.0)
        during = self.tv()
        self.assertEqual(during["state"], "playing", "the TV kept playing")
        self.assertGreater(during["pos"], before["pos"] + 2.5)
        self.ff.close_tab()
        self.ff.switch(self.page)
        phone = self.wait_phone(lambda p: not p["hidden"] and not p["paused"], "phone playing again after coming back")
        self.wait_in_step()
        self.assertEqual(self.tv()["state"], "playing", "and coming back did not disturb the TV")
        self.assertTrue(phone["muted"])

    def test_11_an_advert_on_the_phone_does_not_touch_the_tv(self):
        self.start_casting()
        self.ff.js("fake.video.currentTime = 60")
        self.wait_tv(lambda s: s["state"] == "playing" and 59.9 < s["pos"] < 63, "TV at 1:00")
        self.wait_in_step()
        self.ff.js("fake.ad(true)")                 # the phone's video jumps to an advert
        time.sleep(2.5)
        tv = self.tv()
        self.assertEqual(tv["state"], "playing")
        self.assertGreater(tv["pos"], 62.0, "the TV carried on with the real video")
        self.ff.js("fake.ad(false)")
        self.wait_in_step(what="phone back in step after the advert")
        self.assertGreater(self.tv()["pos"], 62.0)

    def test_12_a_video_the_tv_cannot_play(self):
        self.set_casting(True)
        self.wait_tv(lambda s: s["state"] == "playing", "playing")
        self.ff.js("fake.goto(arguments[0])", MISSING_VIDEO)
        self.wait_tv(lambda s: s["state"] == "error" and s["video"]["id"] == MISSING_VIDEO, "error on the TV")
        phone = self.wait_phone(lambda p: p["paused"] and not p["muted"], "phone paused with its sound back")
        self.assertEqual(phone["id"], MISSING_VIDEO)
        self.ff.js("fake.video.play()")             # pressing play now just plays it on the phone
        time.sleep(1.5)
        phone = self.phone()
        self.assertFalse(phone["paused"])
        self.assertFalse(phone["muted"])
        self.assertNotEqual(self.tv()["state"], "playing")
        self.ff.js("fake.goto(arguments[0])", TEST_VIDEO_ID)    # the next video goes to the TV as usual
        self.wait_tv(lambda s: s["state"] == "playing" and s["video"]["id"] == TEST_VIDEO_ID, "next video on the TV")

    def test_13_stopping_on_the_tv_pauses_the_phone_and_play_casts_again(self):
        self.start_casting()
        self.ff.js("fake.video.currentTime = 80")
        self.wait_tv(lambda s: s["state"] == "playing" and 79.9 < s["pos"] < 83, "TV at 1:20")
        self.rx.cli("stop")
        phone = self.wait_phone(lambda p: p["paused"] and not p["muted"], "phone paused, sound back")
        self.assertEqual(self.tv()["state"], "idle")
        time.sleep(1.0)
        self.assertEqual(self.tv()["state"], "idle", "it is not cast again by itself")
        self.ff.js("fake.video.play()")
        tv = self.wait_tv(lambda s: s["state"] == "playing", "cast again after pressing play")
        self.assertGreater(tv["pos"], phone["t"] - 1.0, "from where the phone was")
        self.wait_in_step()

    def test_14_reloading_the_page_joins_the_tv_instead_of_restarting_it(self):
        self.start_casting()
        self.ff.js("fake.video.currentTime = 100")
        self.wait_tv(lambda s: s["state"] == "playing" and 99.9 < s["pos"] < 103, "TV at 1:40")
        gen = self.tv()["gen"]
        self.open(TEST_VIDEO_ID)                    # a fresh page: its video starts from 0
        self.wait_in_step()
        tv = self.tv()
        self.assertEqual(tv["gen"], gen, "the TV was not asked to load the video again")
        self.assertGreater(tv["pos"], 100.0)

    def test_15_leaving_the_video_keeps_the_tv_playing(self):
        self.start_casting()
        self.ff.js("fake.leave()")
        time.sleep(1.5)
        self.assertEqual(self.tv()["state"], "playing")
        self.set_casting(False)                     # the popup's switch stops the TV
        self.wait_tv(lambda s: s["state"] == "idle", "idle")

    def test_16_the_receiver_restarting_is_ridden_out(self):
        self.start_casting()
        self.rx.proc.terminate()
        self.rx.proc.wait(timeout=10)
        time.sleep(1.0)
        phone = self.phone()
        self.assertTrue(phone["muted"], "a short loss does not make the phone burst into sound")
        at_restart = phone["t"]
        self.rx.restart()
        # Nobody presses anything: the video goes back on the TV by itself, from where the phone has got to.
        tv = self.wait_tv(lambda s: s["state"] == "playing", "playing again after the restart", timeout=25)
        self.assertEqual(tv["video"]["id"], TEST_VIDEO_ID)
        self.assertGreater(tv["pos"], at_restart)
        self.wait_in_step(timeout=15)
        self.assertTrue(self.phone()["muted"])
        # Stopped at the TV after that, it stays stopped: that is no second restart to recover from.
        self.rx.cli("stop")
        self.wait_phone(lambda p: not p["muted"], "phone has its sound back")
        time.sleep(2.0)
        self.assertEqual(self.tv()["state"], "idle")

    def test_17_end_of_video(self):
        self.start_casting()
        self.ff.js("fake.video.currentTime = fake.video.duration - 3")
        self.wait_tv(lambda s: s["state"] == "ended", "ended", timeout=20)
        self.wait_phone(lambda p: p["ended"], "phone reached its own end too")
        self.wait_tv(lambda s: s["state"] == "idle", "idle after the end", timeout=15)

    def test_18_back_after_a_long_time_away_the_phone_reconnects_in_seconds_and_follows_again(self):
        self.open(TEST_VIDEO_ID, "&bgpause=1")
        self.start_casting()
        seen = self.connections()
        self.put_phone_away()
        # While it is away its network goes to sleep: the connection is closed
        # and anything new goes nowhere, with nobody told.
        self.gate.swallow(True)
        self.gate.cut()
        time.sleep(1.0)
        knocks = self.gate.accepted
        time.sleep(17.0)                            # longer than the phone waits for a lost TV while in use
        # Every failed attempt makes Firefox hold the next one back for longer, so none may be made
        # while nobody is looking.
        self.assertEqual(self.gate.accepted, knocks, "nothing was tried while the phone was away")
        self.assertEqual(self.tv()["state"], "playing", "the TV kept playing")
        self.pick_phone_up()
        time.sleep(4.0)                             # the network needs a few more seconds; what is tried now is lost
        self.assertGreater(self.gate.accepted, knocks, "coming back made it try at once")
        self.assertEqual(self.connections(), seen)
        self.gate.swallow(False)
        took = self.wait_connections(seen + 1, timeout=25)
        self.assertLess(took, 4.0)                  # the next knock is answered and the connection follows
        phone = self.wait_phone(lambda p: not p["hidden"] and not p["paused"], "phone playing again after coming back")
        self.wait_in_step()
        self.assertTrue(self.phone()["muted"], "still mirroring the TV, not left to itself")
        self.assertEqual(self.tv()["state"], "playing", "and none of it disturbed the TV")
        self.assertEqual(self.tv()["video"]["id"], phone["id"])
        # The receiver's log says how it went: how many tries, how they failed, how many reached it.
        self.assertRegex(self.rx.log(), r"Test browser connected \(from 127\.0\.0\.1; to 127\.0\.0\.1:\d+; "
                                        r"attempt (\d+), after [\d.]+ s; extension [\d.]+; from a video page\)\n"
                                        r"  getting through: \d+ knocks? got no answer in time; \d+ knocks? reached this computer\n"
                                        r"  its last connection ended: the connection dropped")
        tries, reached = map(int, re.findall(r"attempt (\d+), after [\d.]+ s; extension [\d.]+; from a video page\)\n"
                                             r"  getting through: \d+ knocks? got no answer in time; (\d+) knocks? reached",
                                             self.rx.log())[-1])
        self.assertEqual(reached, 1, "only the last of the %d knocks got through the sleeping network" % tries)

    def test_19_a_connection_that_died_without_a_word_is_noticed_on_coming_back(self):
        self.open(TEST_VIDEO_ID, "&bgpause=1")
        self.start_casting()
        seen = self.connections()
        self.put_phone_away()
        self.gate.deaden()                          # still open as far as the phone can tell, but nothing gets through
        time.sleep(2.0)
        self.pick_phone_up()
        took = self.wait_connections(seen + 1, timeout=25)
        self.assertLess(took, 5.0)                  # asked "are you there?", heard nothing, connected afresh
        self.wait_phone(lambda p: not p["hidden"] and not p["paused"], "phone playing again after coming back")
        self.wait_in_step()
        self.assertTrue(self.phone()["muted"])
        self.assertEqual(self.tv()["state"], "playing")

    def test_20_a_tv_that_stays_away_does_not_leave_firefox_holding_the_connection_back(self):
        self.start_casting()
        seen = self.connections()
        # The TV computer is unreachable for a while, with the page open and looked at the whole time.
        self.gate.swallow(True)
        self.gate.cut()
        time.sleep(24.0)
        self.gate.swallow(False)
        # Had the extension spent that time on WebSocket attempts, Firefox would now refuse to talk
        # to the address at all (see link.js). It knocked instead, so it is back at the next knock.
        took = self.wait_connections(seen + 1, timeout=40)
        self.assertLess(took, 5.0)                  # for the first half minute knocks are three seconds apart
        self.ff.js("fake.video.play()")
        self.wait_tv(lambda s: s["state"] == "playing", "playing", timeout=20)

    def test_21_coming_back_before_the_network_does_costs_only_a_moment(self):
        self.open(TEST_VIDEO_ID, "&bgpause=1")
        self.start_casting()
        seen = self.connections()
        self.put_phone_away()
        # Harsher than test 18: nothing answers at all, not even a connection's first packet, as
        # when the phone's Wi-Fi is still waking up. An attempt made now hangs until given up on.
        self.gate.hole(True)
        self.gate.cut()
        time.sleep(8.0)
        if self.unanswered() is not None:
            self.assertEqual(self.unanswered(), 0, "nothing was tried while the phone was away")
        self.pick_phone_up()
        most = 0
        for _ in range(18):                         # nine seconds: four knocks, all lost
            time.sleep(0.5)
            most = max(most, self.unanswered() or 0)
        if self.unanswered() is not None:
            self.assertGreaterEqual(most, 1, "coming back made it try at once")
            # A knock that is given up on must take its connection with it. If they piled up,
            # Firefox would run out of connections to this address (see link.js).
            self.assertLessEqual(most, 2, "lost knocks do not pile up")
        self.assertEqual(self.connections(), seen)
        self.gate.hole(False)
        took = self.wait_connections(seen + 1, timeout=25)
        self.assertLess(took, 4.0)                  # the next knock, at most three seconds later, gets through
        self.wait_phone(lambda p: not p["hidden"] and not p["paused"], "phone playing again after coming back")
        self.wait_in_step()
        self.assertTrue(self.phone()["muted"], "still mirroring the TV")
        self.assertEqual(self.tv()["state"], "playing")

    # The sites other than YouTube. Their players are driven through the plain <video> element,
    # and each stand-in is built the way the real page is (tests/fakesite/page.html).

    def test_22_another_site_casts_the_same_way(self):
        self.open_site("/vimeo.com/22439234")
        tv = self.start_casting()
        self.assertEqual((tv["video"]["id"], tv["video"]["title"]), ("vimeo:22439234", "A short film"))
        self.assertTrue(self.phone()["muted"])
        self.in_player("fake.video.pause()")
        self.wait_tv(lambda s: s["state"] == "paused", "paused from the phone")
        self.in_player("fake.video.play()")
        self.wait_tv(lambda s: s["state"] == "playing", "playing again")
        self.in_player("fake.video.currentTime = 100")
        self.wait_tv(lambda s: s["state"] == "playing" and abs(s["pos"] - 100) < 3, "TV at 1:40")
        self.wait_in_step()
        # These sites have no speed setting to ask: the speed the person gives the video is the one that counts.
        self.in_player("fake.video.playbackRate = 1.5")
        self.wait_tv(lambda s: s["rate"] == 1.5, "TV at 1.5x")
        self.wait_in_step(tolerance=0.3)
        self.set_casting(False)
        self.wait_tv(lambda s: s["state"] == "idle", "idle once casting is off")
        phone = self.wait_phone(lambda p: not p["muted"], "phone has its sound back")
        self.assertEqual(phone["rate"], 1.5, "and the speed the person chose")

    def test_23_an_advert_in_an_element_of_its_own_does_not_hold_the_tv_up(self):
        self.open_site("/www.ted.com/talks/a_talk_about_tests")
        self.in_player("fake.ad(true)")             # the site has paused the talk for an advert, as before it starts
        self.set_casting(True)
        tv = self.wait_tv(lambda s: s["state"] == "playing", "the talk on the TV, advert or no advert")
        self.assertEqual((tv["video"]["id"], tv["video"]["title"]), ("ted:a_talk_about_tests", "A talk about tests"))
        time.sleep(2.0)
        self.assertTrue(self.phone()["paused"], "the phone's copy waits for its advert to finish")
        self.assertEqual(self.tv()["state"], "playing")
        self.in_player("fake.ad(false)")
        self.wait_in_step()
        # A later advert pauses the talk on the phone. That is the site's doing, not a request to pause the TV.
        self.in_player("fake.ad(true)")
        time.sleep(2.0)
        self.assertEqual(self.tv()["state"], "playing")
        self.assertTrue(self.phone()["paused"], "the phone's copy is left alone meanwhile")
        self.in_player("fake.ad(false)")
        self.wait_in_step()
        # The site may make room for an advert a moment before the advert turns up. For that moment
        # the pause looks like the person's, and reaches the TV. It is taken back when the advert shows.
        self.in_player("fake.ad(true, 1200)")
        self.wait_tv(lambda s: s["state"] == "paused", "paused, for all anyone could tell")
        self.wait_tv(lambda s: s["state"] == "playing", "playing again once the advert explained the pause", timeout=6)
        self.assertTrue(self.phone()["paused"])
        self.in_player("fake.ad(false)")
        self.wait_in_step()
        self.assertEqual(self.tv()["state"], "playing")

    def test_24_a_video_inside_a_shadow_tree_that_nobody_has_started(self):
        self.open_site("/archive.org/details/Test_Film", playing=False)
        self.assertEqual(self.phone()["ready"], 0)
        tv = self.start_casting()                   # the TV plays, and the phone's copy is started to keep it company
        self.assertEqual((tv["video"]["id"], tv["video"]["title"]), ("archive:Test_Film", "Test film"))
        phone = self.phone()
        self.assertTrue(phone["muted"])
        self.assertEqual(phone["presses"], 1, "started by the player's own button, pressed once")
        # A shadow tree lets no media events out, so these are heard on the video itself.
        self.in_player("fake.video.pause()")
        self.wait_tv(lambda s: s["state"] == "paused", "paused from the phone")
        self.in_player("fake.video.currentTime = 90")
        self.wait_tv(lambda s: s["state"] == "paused" and abs(s["pos"] - 90) < 0.5, "TV moved to 1:30")
        self.in_player("fake.video.play()")
        self.wait_tv(lambda s: s["state"] == "playing", "playing again")
        self.wait_in_step()

    def test_25_a_player_in_a_frame_of_its_own(self):
        self.open_site("/www.dailymotion.com/video/x7test1", framed=True)
        tv = self.start_casting()
        self.assertEqual((tv["video"]["id"], tv["video"]["title"]), ("dailymotion:x7test1", "A clip in a frame"))
        self.assertTrue(self.phone()["muted"])
        self.in_player("fake.video.pause()")
        self.wait_tv(lambda s: s["state"] == "paused", "paused from inside the frame")
        self.in_player("fake.video.play()")
        self.wait_tv(lambda s: s["state"] == "playing", "playing again")
        self.wait_in_step()
        # The round button belongs to the page, not to the frame, and its taps reach the frame that is casting.
        w, h = self.ff.js("return [innerWidth, innerHeight]")
        self.ff.click_at(w - 48, h - 48)
        time.sleep(0.4)
        self.ff.screenshot(os.path.join(ARTIFACTS, "framed-panel.png"))
        self.ff.press(ENTER)                        # the panel's main button: "Stop casting"
        self.wait_tv(lambda s: s["state"] == "idle", "idle after Stop casting")
        self.wait_phone(lambda p: not p["muted"], "the video in the frame has its sound back")
        self.assertFalse(self.casting())

    def test_26_a_live_broadcast_follows_play_and_pause_only(self):
        self.open_site("/m.twitch.tv/TestChannel")
        self.set_casting(True)
        tv = self.wait_tv(lambda s: s["state"] == "playing", "the broadcast on the TV")
        self.assertEqual(tv["video"], {"id": "twitch:testchannel", "title": "Somebody", "live": True, "duration": tv["duration"]})
        self.wait_phone(lambda p: p["muted"], "phone muted while the TV plays")
        self.in_player("fake.video.pause()")
        self.wait_tv(lambda s: s["state"] == "paused", "paused from the phone")
        self.in_player("fake.video.play()")
        self.wait_tv(lambda s: s["state"] == "playing", "playing again")
        self.in_player("fake.video.currentTime = 100")      # there is no place in a live broadcast to go to
        time.sleep(1.0)
        self.assertNotIn("seek", self.rx.log().split("Somebody")[-1])
        # Paused and started again at the TV in quick succession: the phone copies both, and its
        # copy of the pause must not be taken for a request and sent back after the TV has moved on.
        self.rx.cli("pause")
        self.wait_phone(lambda p: p["paused"], "the TV's pause reached the phone")
        self.rx.cli("resume")
        self.wait_phone(lambda p: not p["paused"], "and so did its resume")
        time.sleep(1.0)
        self.assertEqual(self.tv()["state"], "playing")



@unittest.skipUnless(have("mpv", "ffmpeg", "geckodriver", "firefox"), "needs mpv, ffmpeg, Firefox and geckodriver")
class StoppedBackground(unittest.TestCase):
    """Android stops the extension's own process, background script and all, whenever it
    likes, and Firefox does not always start it again. Casting must not depend on it.

    The extension here is a copy whose background script does nothing, as if it had been
    stopped; the pairing it would have done is put into its storage directly.
    """

    @classmethod
    def setUpClass(cls):
        import asyncio
        from harness import Phone
        cls.media = MediaServer()
        clip = cls.media.add_file("/media/clip.mp4", make_media())
        with open(os.path.join(ROOT, "tests", "fakeyt", "watch.html"), "r", encoding="utf-8") as f:
            page = f.read().replace("__CATALOGUE__", json.dumps({TEST_VIDEO_ID: {"title": "First clip", "src": "/media/clip.mp4"}}))
        cls.media.add_page("/watch", page)
        with open(os.path.join(ROOT, "tests", "fakesite", "page.html"), "r", encoding="utf-8") as f:
            other = f.read().replace("__SRC__", "/media/clip.mp4").replace("__FRAMES__", "http://localhost:%d" % cls.media.port)
        for path in ("/www.dailymotion.com/video/x7test1", "/geo.dailymotion.com/player.html"):
            cls.media.add_page(path, other)
        cls.rx = None
        cls.ff = None
        try:
            cls.rx = ReceiverProc({TEST_VIDEO_ID: "proxy:" + clip, "dailymotion:x7test1": clip})

            async def pair():
                phone = await Phone(cls.rx.port).connect()
                try:
                    return await phone.pair(cls.rx, name="Test browser")
                finally:
                    await phone.close()

            token = asyncio.run(pair())
            ext = os.path.join(ROOT, "tests", ".cache", "ext-stopped")
            shutil.rmtree(ext, ignore_errors=True)
            shutil.copytree(os.environ.get("JCAST_EXT_DIR") or os.path.join(ROOT, "extension"), ext)
            with open(os.path.join(ext, "background.js"), "w") as f:
                f.write("/* stopped, as Android stops it */\n")
            cls.ff = Firefox(prefs={"extensions.webextensions.uuids": json.dumps({EXT_ID: EXT_UUID}),
                                    "network.http.referer.disallowCrossSiteRelaxingDefault": False},   # see EndToEnd
                             log_path=os.path.join(ARTIFACTS, "geckodriver-stopped.log"))
            cls.ff.set_window(1100, 800)
            cls.ff.install_addon(zip_dir_base64(ext, _widen))
            cls.ff.get(EXT + "/options/options.html")      # an extension page, so it can reach the extension's storage
            tv = {"host": "127.0.0.1", "port": cls.rx.port, "token": token, "name": "Test TV", "device": "Test browser"}
            cls.ff.js_async("browser.storage.local.set({ tv: arguments[0], settings: { casting: true, mutePhone: true } })"
                            ".then(() => arguments[1]())", tv)
        except Exception:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        if cls.ff:
            cls.ff.quit()
        if cls.rx:
            cls.rx.close()
        cls.media.close()

    def wait(self, fn, what, timeout=15.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = fn()
            if last:
                return last
            time.sleep(0.1)
        self.fail("never happened: %s (last: %r)\n%s" % (what, last, self.rx.log()[-800:]))

    def test_casting_carries_on_without_the_background_script(self):
        self.ff.get("%s/watch?v=%s" % (self.media.base, TEST_VIDEO_ID))
        tv = self.wait(lambda: (lambda s: s if s["state"] == "playing" else None)(self.rx.status()), "the TV playing")
        self.assertEqual(tv["video"]["id"], TEST_VIDEO_ID)
        self.wait(lambda: self.ff.js("return fake.state().muted"), "the phone muted, following the TV")
        self.ff.js("fake.video.pause()")
        self.wait(lambda: self.rx.status()["state"] == "paused", "a pause on the phone reached the TV")
        self.ff.js("fake.video.play()")
        self.wait(lambda: self.rx.status()["state"] == "playing", "and so did play")
        self.assertRegex(self.rx.log(), r"Test browser connected \(.*from a video page\)")
        # The button is there, and its Settings cannot open: the page says what to do instead.
        self.assertTrue(self.ff.js("return !!document.getElementById('jcast-root')"))
        self.rx.cli("stop")
        self.wait(lambda: self.rx.status()["state"] == "idle", "stopped")

    def test_a_player_in_a_frame_shows_its_own_button_when_nobody_can_relay_it(self):
        self.ff.get(self.media.base + "/www.dailymotion.com/video/x7test1")
        tv = self.wait(lambda: (lambda s: s if s["state"] == "playing" else None)(self.rx.status()), "the TV playing")
        self.assertEqual(tv["video"]["id"], "dailymotion:x7test1")
        self.ff._s("POST", "/frame", {"id": 0})
        try:
            self.wait(lambda: self.ff.js("return !!document.getElementById('jcast-root')"), "the button, in the player itself",
                      timeout=10)
        finally:
            self.ff._s("POST", "/frame", {"id": None})
        self.assertFalse(self.ff.js("return !!document.getElementById('jcast-root')"), "and not in the page around it")
        self.rx.cli("stop")
        self.wait(lambda: self.rx.status()["state"] == "idle", "stopped")


if __name__ == "__main__":
    unittest.main()
