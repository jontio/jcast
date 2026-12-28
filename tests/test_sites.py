"""The sites other than YouTube, from the lookup to the player.

A stand-in for yt-dlp answers the lookups, so these need no network: what is
checked here is what the receiver asks it, and what it does with each kind of
answer. (tests/test_online.py asks the real sites.) Nothing is shown or heard.
"""
import json
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "support"))
from harness import MEDIA_SECONDS, MediaServer, Phone, ReceiverProc, have, make_media  # noqa: E402

STAND_IN = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["STAND_IN_ASKED"], "a") as f:
    f.write(json.dumps(args) + "\\n")
with open(os.environ["STAND_IN_ANSWERS"]) as f:
    answer = json.load(f).get(args[-1])
if answer is None:
    sys.exit("ERROR: [generic] Unsupported URL: " + args[-1])
if "error" in answer:
    sys.exit("ERROR: " + answer["error"])
# mpv's own support asks with --flat-playlist; it may be told something else.
print(json.dumps(answer["mpv"] if "--flat-playlist" in args and "mpv" in answer else answer["info"]))
'''
AGENT = "jcast-test-agent/1.0"


@unittest.skipUnless(have("mpv", "ffmpeg"), "needs mpv and ffmpeg")
class OtherSitesTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.media = MediaServer()
        clip = cls.media.add_file("/film.mp4", make_media())
        cls.tools = tempfile.mkdtemp(prefix="jcast-standin-")
        exe = os.path.join(cls.tools, "yt-dlp")
        with open(exe, "w") as f:
            f.write(STAND_IN)
        os.chmod(exe, os.stat(exe).st_mode | stat.S_IXUSR)
        cls.asked_path = os.path.join(cls.tools, "asked.jsonl")
        film = {"title": "The site's own title", "duration": MEDIA_SECONDS, "url": clip, "protocol": "https", "ext": "mp4",
                "vcodec": "h264", "acodec": "aac", "height": 360,
                "http_headers": {"User-Agent": AGENT, "Referer": "https://vimeo.com/22439234"}}
        answers = {
            "https://player.vimeo.com/video/22439234": {"info": film},
            "https://player.vimeo.com/video/33333333": {"info": film},
            "https://www.bbc.co.uk/iplayer/episode/b0078951": {"error": "[bbc.co.uk] b0078951: bbc.co.uk returned error: geolocation"},
            "https://www.bbc.co.uk/iplayer/episode/m00353tb": {"info": film},
            # Cookies have to go with these streams, which mpv's own support for the site knows how to do.
            "https://archive.org/details/Test_Film": {"info": dict(film, cookies="a=b; Domain=.archive.org; Path=/"), "mpv": film},
        }
        with open(os.path.join(cls.tools, "answers.json"), "w") as f:
            json.dump(answers, f)
        cls.rx = ReceiverProc({}, config={"sign_in": ["bbc=firefox"]},
                              extra_env={"JCAST_TOOLS": cls.tools, "STAND_IN_ASKED": cls.asked_path,
                                         "STAND_IN_ANSWERS": os.path.join(cls.tools, "answers.json")})

    @classmethod
    def tearDownClass(cls):
        cls.rx.close()
        cls.media.close()

    async def asyncSetUp(self):
        open(self.asked_path, "w").close()
        self.phone = await Phone(self.rx.port).connect()
        await self.phone.pair(self.rx)
        self.log_from = len(self.rx.log())

    async def asyncTearDown(self):
        seq = await self.phone.cmd("stop")
        await self.phone.settled(seq, lambda s: s["state"] == "idle", what="idle at teardown")
        await self.phone.close()

    def asked(self):
        """Every command line the stand-in yt-dlp was run with since the test began."""
        with open(self.asked_path) as f:
            return [json.loads(line) for line in f if line.strip()]

    async def play(self, key, title="", want="playing"):
        seq = await self.phone.cmd("load", video={"id": key, "title": title})
        cid = self.phone.cid
        return await self.phone.status(lambda s: s["acks"].get(cid, 0) >= seq and s["state"] == want, 30.0, want)

    async def test_a_plain_stream_goes_straight_to_the_player_with_its_headers(self):
        s = await self.play("vimeo:22439234")
        self.assertEqual(s["video"]["title"], "The site's own title", "the phone gave none, so the site's is used")
        self.assertAlmostEqual(s["duration"], MEDIA_SECONDS, delta=1.0)
        asked = self.asked()
        self.assertEqual(len(asked), 1, "one lookup, and mpv was given the stream as it is")
        self.assertEqual(asked[0][-4:], ["--referer", "https://vimeo.com/22439234", "--", "https://player.vimeo.com/video/22439234"])
        self.assertNotIn("--cookies-from-browser", asked[0])
        self.assertIn("streams from Vimeo", self.rx.log()[self.log_from:])
        sent = self.media.asked("/film.mp4")
        self.assertEqual((sent.get("user-agent"), sent.get("referer")), (AGENT, "https://vimeo.com/22439234"))
        seq = await self.phone.cmd("set", pos=120)
        s = await self.phone.settled(seq, lambda s: s["state"] == "playing" and s["pos"] > 119, what="seek landed")
        self.assertLess(s["pos"], 125)

    async def test_a_refusal_is_explained_on_the_tv(self):
        s = await self.play("bbc:b0078951", title="A programme", want="error")
        self.assertEqual(s["error"], {"code": "unavailable",
                                      "message": "BBC iPlayer does not play this in the country the TV is in."})

    async def test_a_lent_sign_in_goes_with_that_sites_lookups_only(self):
        await self.play("bbc:m00353tb")
        self.assertEqual(self.asked()[0][-4:], ["--cookies-from-browser", "firefox", "--", "https://www.bbc.co.uk/iplayer/episode/m00353tb"])
        open(self.asked_path, "w").close()
        await self.play("vimeo:33333333")           # (a video of its own: lookups are remembered for a while)
        self.assertNotIn("firefox", " ".join(self.asked()[0]))

    async def test_what_the_receiver_cannot_hand_over_itself_is_left_to_mpv(self):
        s = await self.play("archive:Test_Film", title="From the phone")
        self.assertEqual(s["video"]["title"], "From the phone")
        self.assertIn("handing over to mpv's own support for the Internet Archive", self.rx.log()[self.log_from:])
        asked = self.asked()
        self.assertEqual([a[-1] for a in asked], ["https://archive.org/details/Test_Film"] * 2, "the receiver's lookup, then mpv's")
        self.assertIn("--flat-playlist", asked[1])

    async def test_a_key_that_fits_no_site_is_turned_away(self):
        await self.phone.send({"t": "cmd", "cid": self.phone.cid, "seq": 999, "op": "load",
                               "video": {"id": "archive:../../etc/passwd", "title": "x"}})
        s = await self.phone.fresh()
        self.assertEqual(s["state"], "idle")
        self.assertEqual(self.asked(), [], "nothing was looked up")


if __name__ == "__main__":
    unittest.main()
