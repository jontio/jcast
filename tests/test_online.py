"""The real thing, as far as it can be automated: the extension on the real
sites' pages, the receiver fetching the real video. Needs the internet, so it
only runs when asked for:   JCAST_ONLINE=1 python3 -m unittest tests.test_online

YouTube only serves the first half-minute or so of a video to an automated
browser, so these tests stay inside that window. The other sites are tried as
a phone gets them (OtherSites), each with a video that has been up for years;
if one of those is taken down, its test fails for that reason alone.
"""
import json
import os
import re
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "support"))
from harness import ROOT, ReceiverProc, have  # noqa: E402
from webdriver import Firefox, zip_dir_base64  # noqa: E402

EXT_ID = "jcast-tv@jcast.local"
EXT_UUID = "7a2f9c44-51d7-4e0b-b1f6-0d3c5a8e9b10"
EXT = "moz-extension://" + EXT_UUID
VIDEO = "aqz-KE-bpKQ"           # Big Buck Bunny, published by the Blender Foundation
ANDROID = "Mozilla/5.0 (Android 14; Mobile; rv:140.0) Gecko/140.0 Firefox/140.0"
PHONE = """const p = document.getElementById('movie_player'); const v = p && p.querySelector('video');
if (!v) return null;
const d = p.getVideoData ? p.getVideoData() : {};
return {id: d.video_id, title: d.title, t: v.currentTime, paused: v.paused, muted: v.muted, rate: v.playbackRate,
        ready: v.readyState, speed: p.getPlaybackRate ? p.getPlaybackRate() : null};"""


@unittest.skipUnless(os.environ.get("JCAST_ONLINE") and have("mpv", "geckodriver", "firefox"),
                     "set JCAST_ONLINE=1 to run the tests that use the real sites")
class OnlineBase(unittest.TestCase):
    site = "https://www.youtube.com"
    prefs = {}
    window = (1100, 800)

    @classmethod
    def setUpClass(cls):
        if cls is OnlineBase:
            raise unittest.SkipTest("base class")
        cls.rx = ReceiverProc({})
        prefs = {"extensions.webextensions.uuids": json.dumps({EXT_ID: EXT_UUID})}
        prefs.update(cls.prefs)
        cls.ff = Firefox(prefs=prefs)
        try:
            cls.ff.set_window(*cls.window)
            cls.ff.install_addon(zip_dir_base64(os.path.join(ROOT, "extension")))
            cls.page = cls.ff.handle()
            cls.panel = cls.ff._s("POST", "/window/new", {"type": "window"})["handle"]
            ff = cls.ff
            ff.switch(cls.panel)
            ff.get(EXT + "/options/options.html")
            ff.wait("return !document.getElementById('connect-form').hidden", what="connect form")
            ff.js("document.getElementById('host').value = '127.0.0.1:' + arguments[0];"
                  "document.getElementById('device').value = 'Test browser';"
                  "document.getElementById('connect-button').click();", cls.rx.port)
            ff.wait("return !document.getElementById('code-form').hidden", what="code form")
            code = "".join(re.findall(r"pairing code for Test browser: (\d{3}) (\d{3})", cls.rx.log())[-1])
            ff.js("document.getElementById('code').value = arguments[0]; document.getElementById('code-button').click();", code)
            ff.wait("return document.getElementById('tv-link').textContent === 'Connected'", what="connected")
            ff.get(EXT + "/popup/popup.html")
            ff.wait("return document.getElementById('toggle').textContent.length > 0", what="popup")
            ff.switch(cls.page)
        except Exception:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.ff.quit()
        cls.rx.close()

    def phone(self):
        return self.ff.js(PHONE)

    def tv(self):
        return self.rx.status()

    def wait(self, fn, what, timeout=40.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = fn()
            if last:
                return last
            time.sleep(0.1)
        self.fail("never happened: %s\nphone: %r\ntv: %r\n%s" % (what, self.phone(), self.tv(), self.rx.log()[-600:]))

    def wait_tv(self, pred, what, timeout=40.0):
        return self.wait(lambda: (lambda s: s if pred(s) else None)(self.tv()), what, timeout)

    def wait_phone(self, pred, what, timeout=40.0):
        return self.wait(lambda: (lambda p: p if p and pred(p) else None)(self.phone()), what, timeout)

    def wait_in_step(self, tolerance=0.3, timeout=20.0):
        good = 0
        gap = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            tv, phone = self.tv(), self.phone()
            gap = tv["pos"] - phone["t"]
            good = good + 1 if abs(gap) <= tolerance else 0
            if good >= 4:
                return gap
            time.sleep(0.1)
        self.fail("phone and TV never got in step: gap %.3f s" % gap)

    def set_casting(self, on):
        self.ff.switch(self.panel)
        try:
            label = "Turn casting off" if on else "Turn casting on"
            if self.ff.js("return document.getElementById('toggle').textContent") != label:
                self.ff.js("document.getElementById('toggle').click()")
                self.ff.wait("return document.getElementById('toggle').textContent === arguments[0]", label, what=label)
        finally:
            self.ff.switch(self.page)

    def test_casting_a_real_youtube_video(self):
        report = []
        self.ff.get("%s/watch?v=%s" % (self.site, VIDEO))
        self.wait_phone(lambda p: p["id"] == VIDEO, "YouTube's player has the video")
        t0 = time.monotonic()
        self.set_casting(True)
        tv = self.wait_tv(lambda s: s["state"] == "playing", "the TV is playing", timeout=60)
        report.append("TV playing %.1f s after casting was turned on" % (time.monotonic() - t0))
        self.assertEqual(tv["video"]["id"], VIDEO)
        self.assertIn("Big Buck Bunny", tv["video"]["title"])
        phone = self.wait_phone(lambda p: p["muted"] and not p["paused"] and p["ready"] >= 3, "phone playing, muted")
        report.append("in step to within %.2f s" % abs(self.wait_in_step()))

        self.ff.js("document.getElementById('movie_player').pauseVideo()")
        paused = self.wait_tv(lambda s: s["state"] == "paused", "pause reached the TV", timeout=10)
        self.wait_phone(lambda p: p["paused"] and abs(p["t"] - paused["pos"]) < 0.15, "phone lined up with the paused TV", timeout=10)
        self.ff.js("document.getElementById('movie_player').playVideo()")
        self.wait_tv(lambda s: s["state"] == "playing", "play reached the TV", timeout=10)
        self.wait_in_step()
        report.append("pause and play carried over")

        self.ff.js("document.getElementById('movie_player').seekTo(12, true)")
        self.wait_tv(lambda s: s["state"] == "playing" and 11.9 < s["pos"] < 16, "seek reached the TV", timeout=15)
        report.append("seek carried over, back in step to within %.2f s" % abs(self.wait_in_step()))

        self.ff.js("document.getElementById('movie_player').setPlaybackRate(1.5)")
        self.wait_tv(lambda s: s["rate"] == 1.5, "speed reached the TV", timeout=10)
        self.wait_in_step(tolerance=0.4)
        self.assertEqual(self.phone()["speed"], 1.5)
        self.ff.js("document.getElementById('movie_player').setPlaybackRate(1)")
        self.wait_tv(lambda s: s["rate"] == 1.0, "speed back to normal", timeout=10)
        report.append("speed carried over")

        self.rx.cli("pause")
        self.wait_phone(lambda p: p["paused"], "a pause on the TV reached the phone", timeout=10)
        self.rx.cli("resume")
        self.wait_phone(lambda p: not p["paused"], "and so did the resume", timeout=10)
        report.append("TV-side pause and resume showed on the phone")

        self.set_casting(False)
        self.wait_tv(lambda s: s["state"] == "idle", "the TV stopped", timeout=10)
        phone = self.wait_phone(lambda p: not p["muted"], "phone has its sound back", timeout=10)
        self.assertEqual(phone["rate"], 1)
        report.append("stopped cleanly")
        print("\n  %s: %s" % (self.site, "; ".join(report)))


class DesktopSite(OnlineBase):
    pass


# The video a page is really about, found the way a person would point at it: the one the site
# marks as its own, else the longest one that can be seen. Adverts get elements of their own.
VIDEO_ON_PAGE = """function inside(root, out) {
  for (const el of root.querySelectorAll('*')) {
    if (el.localName === 'video' && !el.matches('.ad-video')) out.push(el);
    if (el.shadowRoot) inside(el.shadowRoot, out);
  }
  return out;
}
const found = inside(document, []);
const worth = (v) => (v.id === 'video' ? 1e6 : 0) + (v.getBoundingClientRect().width > 0 ? 1e5 : 0)
                     + (v.duration === Infinity ? 9e4 : (v.duration || 0));
const v = found.sort((a, b) => worth(b) - worth(a))[0];
if (!v) return null;
"""
PHONE_ELSEWHERE = VIDEO_ON_PAGE + """return {t: v.currentTime, paused: v.paused, muted: v.muted, rate: v.playbackRate,
        ready: v.readyState, duration: v.duration === Infinity ? -1 : (v.duration || 0)};"""
PLAYER_FRAME = "return Array.from(document.querySelectorAll('iframe')).findIndex((f) => f.src.includes(arguments[0]))"


class OtherSites(OnlineBase):
    """The sites other than YouTube, as Firefox for Android gets them."""
    prefs = {"general.useragent.override": ANDROID, "dom.w3c_touch_events.enabled": 1}
    window = (420, 880)
    test_casting_a_real_youtube_video = None        # that one belongs to the classes for YouTube
    frame = None                                    # where the site keeps its player, if in a frame

    def on_video(self, script):
        """Run a script on the page's video (as `v`), in the page or in the player's frame."""
        if not self.frame:
            return self.ff.js(script)
        index = self.ff.js(PLAYER_FRAME, self.frame)
        if index is None or index < 0:
            return None
        try:
            self.ff._s("POST", "/frame", {"id": index})
            return self.ff.js(script)
        except Exception:
            return None                             # the frame is not ready yet
        finally:
            self.ff._s("POST", "/frame", {"id": None})

    def phone(self):
        return self.on_video(PHONE_ELSEWHERE)

    def cast(self, url, key, title, frame=None, live=False):
        report = []
        self.frame = frame
        self.set_casting(False)
        self.rx.cli("stop")
        self.ff.get(url)
        own_sound = not self.wait_phone(lambda p: True, "the site's player is on the page", timeout=60)["muted"]
        t0 = time.monotonic()
        self.set_casting(True)
        tv = self.wait_tv(lambda s: s["state"] == "playing", "the TV is playing", timeout=90)
        report.append("TV playing %.0f s after casting was turned on" % (time.monotonic() - t0))
        self.assertEqual(tv["video"]["id"], key)
        self.assertIn(title, tv["video"]["title"])
        # Without an advert blocker the phone's page may show adverts first. The TV does not wait for them.
        self.wait_phone(lambda p: p["muted"] and not p["paused"] and p["ready"] >= 3, "phone playing, muted", timeout=150)
        if not live:
            report.append("in step to within %.2f s" % abs(self.wait_in_step(tolerance=0.4, timeout=40)))

        time.sleep(2.5)                             # just after an advert, taps are not taken as requests
        self.on_video(VIDEO_ON_PAGE + "v.pause()")
        self.wait_tv(lambda s: s["state"] == "paused", "pause reached the TV", timeout=15)
        self.on_video(VIDEO_ON_PAGE + "v.play()")
        self.wait_tv(lambda s: s["state"] == "playing", "play reached the TV", timeout=15)
        report.append("pause and play carried over")

        if not live:
            self.on_video(VIDEO_ON_PAGE + "v.currentTime = 45")
            self.wait_tv(lambda s: s["state"] == "playing" and 44.5 < s["pos"] < 55, "seek reached the TV", timeout=30)
            report.append("seek carried over, back in step to within %.2f s" % abs(self.wait_in_step(tolerance=0.4, timeout=40)))

        self.rx.cli("pause")
        self.wait_phone(lambda p: p["paused"], "a pause on the TV reached the phone", timeout=15)
        self.rx.cli("resume")
        self.wait_phone(lambda p: not p["paused"], "and so did the resume", timeout=15)
        report.append("TV-side pause and resume showed on the phone")

        self.set_casting(False)
        self.wait_tv(lambda s: s["state"] == "idle", "the TV stopped", timeout=10)
        if own_sound:                               # some sites start their videos silent; that is theirs to undo
            self.wait_phone(lambda p: not p["muted"], "phone has its sound back", timeout=10)
        report.append("stopped cleanly")
        print("\n  %s: %s" % (url, "; ".join(report)))

    def test_vimeo(self):
        self.cast("https://vimeo.com/22439234", "vimeo:22439234", "The Mountain")

    def test_dailymotion(self):
        self.cast("https://www.dailymotion.com/video/x5kesuj", "dailymotion:x5kesuj", "Office Christmas Party",
                  frame="geo.dailymotion.com")

    def test_ted(self):
        self.cast("https://www.ted.com/talks/dan_dennett_the_illusion_of_consciousness",
                  "ted:dan_dennett_the_illusion_of_consciousness", "illusion of consciousness")

    def test_twitch_recording(self):
        self.cast("https://www.twitch.tv/videos/6528877", "twitch:videos/6528877", "LCK Summer Split")

    def test_internet_archive(self):
        self.cast("https://archive.org/details/BigBuckBunny_124", "archive:BigBuckBunny_124", "Big Buck Bunny")


class MobileSite(OnlineBase):
    """YouTube's mobile site, as Firefox for Android gets it."""
    site = "https://m.youtube.com"
    prefs = {"general.useragent.override": ANDROID, "dom.w3c_touch_events.enabled": 1}
    window = (420, 880)


if __name__ == "__main__":
    unittest.main()
