"""Small pieces that need no player or network."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "support"))
import harness  # noqa: E402,F401
from jcast import config, controls, osd, sites  # noqa: E402
from jcast.__main__ import video_id  # noqa: E402
from jcast.player import (display_env, edl_for, friendly_error, header_fields, pick_height, screen_asleep,  # noqa: E402
                          wake_commands, ytdl_format)
from jcast.resolve import Resolved, command, explain  # noqa: E402
from jcast.server import Receiver  # noqa: E402


class ConfigTest(unittest.TestCase):
    def test_a_list_setting_may_be_given_as_one_entry(self):
        for value, want in (("bbc=firefox", ["bbc=firefox"]), (["bbc=firefox", "ted=chrome"], ["bbc=firefox", "ted=chrome"]),
                            ("", []), ([], [])):
            self.assertEqual(config._coerce("sign_in", value, []), want)


class InstallerTest(unittest.TestCase):
    """install.sh, with stand-ins for everything that would touch this computer."""

    def test_a_fresh_copy_of_the_project_installs(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as tmp:
            copy, stubs, home = (os.path.join(tmp, name) for name in ("copy", "stubs", "home"))
            os.makedirs(copy)                    # what a git clone has: no dist/
            shutil.copy(os.path.join(root, "install.sh"), copy)
            shutil.copytree(os.path.join(root, "receiver"), os.path.join(copy, "receiver"))
            os.makedirs(stubs)
            tools = os.path.join(home, ".local", "share", "jcast", "bin")
            os.makedirs(tools)
            for folder, names in ((stubs, ("systemctl", "pkill", "sudo", "mpv", "apt-get", "sleep")), (tools, ("yt-dlp", "deno"))):
                for name in names:
                    path = os.path.join(folder, name)
                    with open(path, "w") as f:
                        f.write("#!/bin/sh\necho stand-in 1.0\n")
                    os.chmod(path, 0o755)
            env = {"HOME": home, "XDG_RUNTIME_DIR": tmp, "PATH": stubs + ":/usr/bin:/bin", "LANG": "C.UTF-8"}
            out = subprocess.run(["bash", os.path.join(copy, "install.sh")], env=env, cwd=tmp, text=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
            self.assertEqual(out.returncode, 0, out.stdout)
            self.assertIn("Done. Next: connect your phone", out.stdout)
            if sys.version_info >= (3, 11):
                with open(os.path.join(tmp, "json.py"), "w") as f:
                    f.write("raise SystemExit('loaded from the current folder')\n")
                out = subprocess.run([os.path.join(home, ".local", "bin", "jcast"), "--version"], env=env, cwd=tmp,
                                     capture_output=True, text=True, timeout=30)
                self.assertEqual(out.returncode, 0, out.stderr)


class HelpersTest(unittest.TestCase):
    def test_video_quality_follows_the_screen(self):
        self.assertEqual([pick_height(h) for h in (None, 0, 480, 720, 768, 1080, 1200, 1440, 2160)],
                         [1080, 1080, 480, 720, 720, 1080, 1080, 1440, 2160])
        self.assertEqual(ytdl_format(720), "bestvideo[height<=?720]+bestaudio[audio_channels<=?2]/"
                                           "bestvideo[height<=?720]+bestaudio/best[height<=?720]/best")

    def test_picture_and_sound_streams_are_joined_for_mpv(self):
        self.assertEqual(edl_for(["http://a/1"]), "http://a/1")
        self.assertEqual(edl_for(["http://a/1", "http://b/é"]),
                         "edl://!new_stream;!no_clip;!no_chapters;%10%http://a/1;"
                         "!new_stream;!no_clip;!no_chapters;%11%http://b/é;")

    def test_video_id_from_links(self):
        for text in ("aqz-KE-bpKQ", "https://www.youtube.com/watch?v=aqz-KE-bpKQ&t=3s",
                     "https://m.youtube.com/watch?feature=x&v=aqz-KE-bpKQ", "https://youtu.be/aqz-KE-bpKQ?si=abc",
                     "https://www.youtube.com/shorts/aqz-KE-bpKQ", "https://www.youtube.com/live/aqz-KE-bpKQ"):
            self.assertEqual(video_id(text), "aqz-KE-bpKQ", text)
        for text in ("", "hello", "https://example.com/", "aqz-KE-bpK", "https://example.com/watch?v=aqz-KE-bpKQ"):
            self.assertIsNone(video_id(text), text)

    def test_errors_are_boiled_down_for_the_tv(self):
        self.assertEqual(friendly_error(["[ytdl_hook] ERROR: [youtube] abcdefghijk: Private video. Sign in if "
                                         "you've been granted access to this video. Use --cookies-from-browser or "
                                         "--cookies for the authentication."]),
                         "Private video. Sign in if you've been granted access to this video.")
        self.assertEqual(friendly_error(["[ytdl_hook] ERROR: [youtube] abcdefghijk: Video unavailable"]),
                         "Video unavailable")
        self.assertEqual(friendly_error(["[ffmpeg] tcp: Temporary failure in name resolution"]),
                         "No internet connection.")
        self.assertEqual(friendly_error([]), "The video could not be loaded.")

    def test_a_refusal_says_who_refused_and_why(self):
        self.assertEqual(explain("ERROR: [bbc.co.uk] b0078951: bbc.co.uk returned error: geolocation", "BBC iPlayer"),
                         "BBC iPlayer does not play this in the country the TV is in.")
        self.assertEqual(explain("ERROR: [vimeo] 76979871: The web client only works when logged-in. Use --cookies, "
                                 "--cookies-from-browser, --username and --password to provide account credentials.", "Vimeo"),
                         "Vimeo wants a sign-in for this video.")
        self.assertEqual(explain("ERROR: [vimeo] 1084537: Unable to download webpage: HTTP Error 401: Unauthorized "
                                 "(caused by <HTTPError 401: Unauthorized>)", "Vimeo"), "Vimeo wants a sign-in for this video.")
        self.assertEqual(explain("ERROR: [youtube] abcdefghijk: Sign in to confirm your age. This video may be "
                                 "inappropriate for some users.", "YouTube"), "YouTube wants a sign-in for this video.")
        self.assertEqual(explain("ERROR: [twitch:stream] nasa: The channel is not currently live", "Twitch"),
                         "The channel is not currently live")
        self.assertEqual(explain("ERROR: [archive.org] x: Unable to download webpage: HTTP Error 404: Not Found "
                                 "(caused by <HTTPError 404: Not Found>)", "The Internet Archive"),
                         "Unable to download webpage: HTTP Error 404: Not Found")

    def test_display_is_found_without_environment_variables(self):
        env = display_env({"WAYLAND_DISPLAY": "wayland-7", "DISPLAY": ":3", "XDG_RUNTIME_DIR": "/nowhere"})
        self.assertEqual((env["WAYLAND_DISPLAY"], env["DISPLAY"]), ("wayland-7", ":3"))

    def test_a_sleeping_screen_is_recognised(self):
        with tempfile.TemporaryDirectory() as drm:
            self.assertIsNone(screen_asleep(drm))                     # nothing to go by

            def connector(name, status, dpms):
                os.makedirs(os.path.join(drm, name), exist_ok=True)
                for leaf, text in (("status", status), ("dpms", dpms)):
                    with open(os.path.join(drm, name, leaf), "w") as f:
                        f.write(text + "\n")

            connector("card1-DP-1", "disconnected", "Off")            # an empty socket says nothing
            self.assertIsNone(screen_asleep(drm))
            connector("card1-HDMI-A-1", "connected", "On")
            self.assertIs(screen_asleep(drm), False)
            connector("card1-HDMI-A-1", "connected", "Off")
            self.assertIs(screen_asleep(drm), True)

    def test_the_screen_is_woken_the_way_the_desktop_understands(self):
        have = lambda *names: (lambda program: "/usr/bin/" + program if program in names else None)  # noqa: E731
        wayland, x11 = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, {"DISPLAY": ":0"}
        nothing = lambda _program: False  # noqa: E731
        self.assertEqual(wake_commands(wayland, have("kscreen-doctor", "xset"), nothing),
                         [["kscreen-doctor", "--dpms", "on"]])
        self.assertEqual(wake_commands(x11, have("xset"), nothing),
                         [["xset", "dpms", "force", "on"], ["xset", "s", "reset"]])
        gnome = wake_commands(wayland, have("gdbus", "xset"), lambda program: program == "gnome-shell")
        self.assertEqual(len(gnome), 1)
        self.assertEqual(gnome[0][0], "gdbus")
        self.assertEqual(wake_commands(wayland, have(), nothing), [])

    def test_only_extensions_and_tools_may_connect(self):
        ok = Receiver._origin_ok
        self.assertTrue(ok(None) and ok("moz-extension://abc") and ok("chrome-extension://abc"))
        # "null" is what Firefox sends for the extension's script in a video page. Such a connection
        # can do nothing without a token, and may not ask for pairing (tests/test_receiver.py).
        self.assertTrue(ok("null"))
        self.assertFalse(ok("https://www.youtube.com") or ok("http://192.168.1.5") or ok("file://"))

    def test_video_descriptions_from_the_phone_are_checked(self):
        clean = Receiver._clean_video
        self.assertIsNone(clean({"id": "../../etc/passwd"}))
        self.assertIsNone(clean({"id": "file:///x"}))
        self.assertIsNone(clean("aqz-KE-bpKQ"))
        self.assertEqual(clean({"id": "aqz-KE-bpKQ", "title": " A\n title ", "duration": 12.3456, "live": 0, "x": 1}),
                         {"id": "aqz-KE-bpKQ", "title": "A title", "live": False, "duration": 12.346})


class SitesTest(unittest.TestCase):
    def test_links_name_their_videos(self):
        # The same examples are put to the phone's half of the list (tests/js/sites_test.js).
        with open(os.path.join(harness.ROOT, "tests", "site_links.json"), encoding="utf-8") as f:
            rows = [row for row in json.load(f) if row.get("receiver", True)]
        self.assertGreater(len(rows), 30)
        for row in rows:
            self.assertEqual(sites.from_link(row["link"]), row["key"], row["link"])
            if row["key"]:
                self.assertTrue(sites.valid(row["key"]), row["key"])
                self.assertEqual(sites.from_link(row["key"]), row["key"], "a key is as good as a link")

    def test_only_keys_that_fit_a_site_are_taken(self):
        for key in ("vimeo:22439234", "vimeo:123456789/abcdef1234", "dailymotion:x5kesuj", "twitch:videos/6528877",
                    "twitch:lofigirl", "ted:a_talk", "archive:BigBuckBunny_124", "bbc:m00353tb", "aqz-KE-bpKQ"):
            self.assertTrue(sites.valid(key), key)
        for key in ("", None, 7, "vimeo:", "vimeo:abc", "vimeo:22439234/../x", "youtube:aqz-KE-bpKQ", "netflix:123456",
                    "archive:../etc/passwd", "archive:a/b", "twitch:videos", "twitch:directory", "ted:Talks/../x",
                    "bbc:m00353tb/extra", "https://vimeo.com/22439234", "vimeo:22439234\n", "file:///etc/passwd",
                    "dailymotion:x5kesuj?x=1", "a" * 300):
            self.assertFalse(sites.valid(key), repr(key))

    def test_the_address_fetched_is_built_here_from_the_key(self):
        def where(key, sign_in=()):
            look = sites.lookup(key, sign_in)
            return look.url, look.argv()

        self.assertEqual(where("aqz-KE-bpKQ"), ("https://www.youtube.com/watch?v=aqz-KE-bpKQ", []))
        # Vimeo's own pages answer only somebody signed in; its player answers anyone, given the page it sits on.
        self.assertEqual(where("vimeo:22439234"),
                         ("https://player.vimeo.com/video/22439234", ["--referer", "https://vimeo.com/22439234"]))
        self.assertEqual(where("vimeo:123456789/abcdef1234")[0], "https://player.vimeo.com/video/123456789?h=abcdef1234")
        self.assertEqual(where("twitch:videos/6528877")[0], "https://www.twitch.tv/videos/6528877")
        self.assertEqual(where("twitch:lofigirl")[0], "https://www.twitch.tv/lofigirl")
        self.assertEqual(where("ted:a_talk")[0], "https://www.ted.com/talks/a_talk")
        self.assertEqual(where("archive:BigBuckBunny_124")[0], "https://archive.org/details/BigBuckBunny_124")
        self.assertEqual(where("bbc:m00353tb"), ("https://www.bbc.co.uk/iplayer/episode/m00353tb", []))
        self.assertIsNone(sites.lookup("netflix:1"))
        self.assertTrue(sites.lookup("aqz-KE-bpKQ").site.sliced)
        self.assertFalse(sites.lookup("vimeo:22439234").site.sliced)

    def test_a_sign_in_is_lent_only_to_the_site_it_was_set_for(self):
        lent = ["bbc=firefox", " Vimeo = chromium:Profile 1 ", "ted=~/ted-cookies.txt", "nonsense", "twitch="]
        self.assertEqual(sites.lookup("bbc:m00353tb", lent).argv(), ["--cookies-from-browser", "firefox"])
        look = sites.lookup("vimeo:22439234", lent)                 # signed in, Vimeo's own page is the one to ask
        self.assertEqual((look.url, look.argv()), ("https://vimeo.com/22439234", ["--cookies-from-browser", "chromium:Profile 1"]))
        self.assertEqual(sites.lookup("ted:a_talk", lent).argv(), ["--cookies", os.path.expanduser("~/ted-cookies.txt")])
        for key in ("aqz-KE-bpKQ", "twitch:lofigirl", "archive:BigBuckBunny_124", "dailymotion:x5kesuj"):
            self.assertNotIn("--cookies-from-browser", sites.lookup(key, lent).argv(), key)
            self.assertNotIn("--cookies", sites.lookup(key, lent).argv(), key)
        self.assertEqual(config.Config().sign_in, [], "nobody's sign-in is used unless the settings say so")

    def test_the_lookup_command(self):
        args = command("/opt/yt-dlp", sites.lookup("vimeo:22439234"), "best")
        self.assertEqual(args[:9], ["/opt/yt-dlp", "--ignore-config", "--no-playlist", "--playlist-items", "1",
                                    "--no-warnings", "-J", "-f", "best"])
        self.assertEqual(args[-4:], ["--referer", "https://vimeo.com/22439234", "--", "https://player.vimeo.com/video/22439234"])

    def test_what_mpv_can_be_handed_as_it_is(self):
        hls = {"url": "https://cdn.example/v/master.m3u8", "protocol": "m3u8_native", "vcodec": "avc1.64001f", "acodec": "none",
               "height": 720, "http_headers": {"User-Agent": "UA/1", "Referer": "https://vimeo.com/1"}}
        sound = {"url": "https://cdn.example/a/master.m3u8", "protocol": "m3u8_native", "vcodec": "none", "acodec": "mp4a.40.2"}
        found = Resolved({"title": "T", "duration": 60, "requested_formats": [hls, sound]})
        self.assertTrue(found.plain)
        self.assertFalse(found.direct, "only plain files are fetched in slices")
        self.assertEqual(header_fields(found.streams[0].headers), ["User-Agent: UA/1", "Referer: https://vimeo.com/1"])
        self.assertEqual(header_fields({"X": "a\r\nEvil: 1", "Y": "fine"}), ["Y: fine"])
        file = {"url": "https://archive.example/film.mp4", "protocol": "https", "vcodec": "h264", "acodec": "aac"}
        self.assertTrue(Resolved({"title": "T", "duration": 60, **file}).plain)
        # Cookies, a live broadcast, or a stream in a form of its own: mpv's own support for the site takes those.
        self.assertFalse(Resolved({"title": "T", "duration": 60, **file, "cookies": "a=b; Domain=.archive.example"}).plain)
        self.assertFalse(Resolved({"title": "T", "is_live": True, "requested_formats": [hls]}).plain)
        self.assertFalse(Resolved({"title": "T", "duration": 60, **dict(file, protocol="http_dash_segments")}).plain)


class OverlayTest(unittest.TestCase):
    def scene(self, **kw):
        base = dict(mode="playing", title="A {tricky} \\title", source="Phone", pos=65, duration=600)
        base.update(kw)
        return osd.Scene(**base)

    def test_clock(self):
        self.assertEqual([osd.clock(s) for s in (0, 59, 61, 3599, 3600, 36610, None, -1)],
                         ["0:00", "0:59", "1:01", "59:59", "1:00:00", "10:10:10", "-:--", "-:--"])

    def test_text_cannot_inject_markup(self):
        out = osd.text("{\\b1}x}", 0, 0, 20)
        self.assertNotIn("{\\b1}x", out.split("}", 1)[1])
        self.assertIn("\\{", out)

    def test_nothing_is_drawn_during_plain_playback(self):
        markup, animating = osd.render(self.scene(), now=100.0)
        self.assertEqual((markup, animating), ("", False))

    def test_title_card_shows_then_fades_away(self):
        s = self.scene(title_at=100.0)
        shown, animating = osd.render(s, now=101.0)
        self.assertIn("NOW PLAYING", shown)
        self.assertTrue(animating)
        self.assertEqual(osd.render(s, now=106.0), ("", False))

    def test_pause_shows_progress_until_resumed(self):
        s = self.scene(paused=True, paused_at=100.0)
        markup, animating = osd.render(s, now=130.0)
        self.assertIn("1:05", markup)
        self.assertIn("10:00", markup)
        self.assertFalse(animating)

    def test_loading_error_and_notice_scenes(self):
        self.assertIn("LOADING", osd.render(self.scene(mode="loading"), 1.0)[0])
        err = osd.render(self.scene(mode="error", error="Video unavailable " * 10), 1.0)[0]
        self.assertIn("Can't play this video", err)
        note = osd.render(osd.Scene(notice="123 456", notice_caption="Pairing code", notice_at=1.0, notice_hold=60), 5.0)
        self.assertIn("123 456", note[0])
        self.assertTrue(note[1])

    def test_the_mouse_brings_up_controls_that_go_again(self):
        s = self.scene(pointer_at=100.0, shown_at=100.0, pointer_x=640.0, hot="bar")
        markup, animating = osd.render(s, now=101.0)
        self.assertTrue(animating)
        self.assertIn("1:05", markup)                      # where playback is
        self.assertIn("5:00", markup)                      # the time under the pointer, half-way along ten minutes
        self.assertIn("A \\{tricky\\}", markup)             # and the title
        self.assertNotIn("5:00", osd.render(self.scene(pointer_at=100.0, shown_at=100.0, pointer_x=640.0), 101.0)[0])
        self.assertEqual(osd.render(s, now=100.0 + controls.SHOW_FOR + 1.0), ("", False))
        # Being dragged, the timeline shows where the drag has got to and stays up however long it takes.
        s = self.scene(pointer_at=100.0, shown_at=100.0, pointer_x=920.0, hot="bar", drag="seek", drag_frac=0.75)
        markup, animating = osd.render(s, now=160.0)
        self.assertIn("7:30", markup)
        self.assertNotIn("1:05", markup)
        self.assertTrue(animating)

    def test_the_bar_rises_to_make_room_for_the_buttons(self):
        self.assertEqual(controls.Layout(1280, 0.0).bar_y, osd.H - 58)
        self.assertEqual(controls.Layout(1280, 1.0).bar_y, osd.H - 58 - controls.LIFT)
        bare = osd.render(self.scene(paused=True, paused_at=1.0), 50.0)[0]
        full = osd.render(self.scene(paused=True, paused_at=1.0, pointer_at=49.0, shown_at=40.0), 50.0)[0]
        self.assertGreater(len(full.split("\n")), len(bare.split("\n")) + 5)

    def test_every_line_is_one_overlay_event(self):
        for scene in (self.scene(mode="loading"), self.scene(paused=True, paused_at=1.0, title_at=1.0),
                      self.scene(pointer_at=1.0, shown_at=1.0, pointer_x=300.0, hot="bar", muted=True, fullscreen=False),
                      self.scene(pointer_at=1.0, shown_at=1.0, pointer_x=74.0, hot="play", paused=True, paused_at=1.0),
                      self.scene(mode="error", error="x"), self.scene(live=True, seek_at=1.0, duration=None)):
            for line in osd.render(scene, 1.5)[0].split("\n"):
                self.assertTrue(line.startswith("{\\an"), line[:40])


class MouseTest(unittest.TestCase):
    """controls.py: what the pointer does, in the overlay's units (1280 x 720 here)."""

    def setUp(self):
        self.lay = controls.Layout(1280)
        self.p = controls.Pointer()
        self.p.move(640, 300, True, 0.0, self.lay)         # mpv's first report: where the pointer happens to be

    def show(self, x, y, now):
        """Move there in two steps, as a hand does."""
        self.p.move(x + 30, y - 30, True, now - 0.1, self.lay)
        return self.p.move(x, y, True, now, self.lay)

    def click(self, x, y, now, **kw):
        self.show(x, y, now)
        return self.p.press(now, self.lay, **kw) + self.p.release(now + 0.1, self.lay, **kw)

    def test_where_things_are(self):
        lay = self.lay
        self.assertEqual(lay.hit(640, 300), "video")
        self.assertEqual(lay.hit(640, lay.bar_y + 2), "bar")
        self.assertEqual(lay.hit(640, lay.bar_y + 2, seekable=False), "strip")
        self.assertEqual([lay.hit(x, lay.row_y) for x in (lay.play_x, lay.mute_x, lay.vol_x + 40, lay.full_x, 640)],
                         ["play", "mute", "volume", "full", "strip"])
        self.assertEqual((lay.frac_at(lay.bar_x - 30), lay.frac_at(640), lay.frac_at(5000)), (0.0, 0.5, 1.0))
        self.assertEqual((lay.volume_at(0), lay.volume_at(lay.vol_x + lay.vol_w / 2), lay.volume_at(5000)), (0, 50, 100))

    def test_moving_brings_the_controls_up_and_resting_lets_them_go(self):
        p = self.p
        self.assertFalse(p.visible(1.0), "the pointer merely being there shows nothing")
        p.move(642, 302, True, 1.0, self.lay)
        self.assertFalse(p.visible(1.0), "nor does a tremble")
        p.move(646, 302, True, 1.5, self.lay)
        self.assertTrue(p.visible(1.5), "but small moves add up")
        self.assertEqual(p.shown_at, 1.5)
        p.move(700, 310, True, 3.0, self.lay)
        self.assertEqual(p.shown_at, 1.5, "already up: they do not fade in again")
        self.assertTrue(p.visible(3.0 + controls.SHOW_FOR - 0.1))
        self.assertFalse(p.visible(3.0 + controls.SHOW_FOR + 0.1))
        p.move(700, 310, True, 20.0, self.lay)
        self.assertFalse(p.visible(20.0), "a report that it has not moved is not a move")

    def test_the_pointer_leaving_the_window_puts_them_away(self):
        self.show(700, 400, 5.0)
        self.assertTrue(self.p.visible(5.0))
        self.p.move(700, 400, False, 5.5, self.lay)
        self.assertFalse(self.p.visible(5.5))

    def test_a_click_on_the_picture_pauses_whether_or_not_the_controls_are_up(self):
        self.assertEqual(self.p.press(50.0, self.lay) + self.p.release(50.1, self.lay), [("pause",)])
        self.assertTrue(self.p.visible(50.2), "and brings them up")
        self.assertEqual(self.click(400, 200, 60.0), [("pause",)])

    def test_a_click_where_a_hidden_button_would_be_is_a_click_on_the_picture(self):
        p, lay = self.p, self.lay
        self.show(lay.full_x, lay.row_y, 5.0)
        self.assertEqual(p.press(40.0, lay) + p.release(40.1, lay), [("pause",)])
        self.assertEqual(p.press(41.0, lay) + p.release(41.1, lay), [("fullscreen",)], "now that it can be seen")

    def test_the_buttons(self):
        lay = self.lay
        self.assertEqual(self.click(lay.play_x, lay.row_y, 5.0), [("pause",)])
        self.assertEqual(self.click(lay.mute_x, lay.row_y, 6.0), [("mute",)])
        self.assertEqual(self.click(lay.full_x, lay.row_y, 7.0), [("fullscreen",)])
        self.assertEqual(self.click(640, lay.row_y, 8.0), [], "the space between them does nothing")
        self.assertEqual(self.p.hot(8.0, lay), "")
        self.show(lay.play_x, lay.row_y, 9.0)
        self.assertEqual(self.p.hot(9.0, lay), "play")

    def test_dragging_the_timeline_seeks_when_let_go(self):
        p, lay = self.p, self.lay
        y = lay.bar_y + 2
        self.show(lay.bar_x + lay.bar_w * 0.25, y, 5.0)
        self.assertEqual(p.hot(5.0, lay), "bar")
        self.assertEqual(p.press(5.0, lay), [])
        self.assertEqual((p.drag, p.drag_frac), ("seek", 0.25))
        self.assertEqual(p.move(lay.bar_x + lay.bar_w * 0.5, y - 200, True, 6.0, lay), [], "nothing happens until it is let go")
        self.assertEqual(p.drag_frac, 0.5)
        self.assertTrue(p.visible(60.0), "held, the controls stay however long it takes")
        p.move(5000, 0, False, 61.0, lay)                   # off the end, and even off the window
        self.assertEqual(p.release(61.5, lay), [("seek", 1.0)])
        self.assertEqual((p.drag, p.drag_frac), ("", None))
        self.assertEqual(self.click(lay.bar_x + lay.bar_w * 0.1, y, 70.0), [("seek", 0.1)], "a click on it jumps there")

    def test_dragging_the_volume_changes_it_as_it_goes(self):
        p, lay = self.p, self.lay
        self.show(lay.vol_x + lay.vol_w * 0.2, lay.row_y, 5.0)
        self.assertEqual(p.press(5.0, lay), [("volume", 20)])
        self.assertEqual(p.move(lay.vol_x + lay.vol_w * 0.8, lay.row_y + 40, True, 5.2, lay), [("volume", 80)])
        self.assertEqual(p.move(lay.vol_x + lay.vol_w * 2, lay.row_y, True, 5.4, lay), [("volume", 100)])
        self.assertEqual(p.release(5.5, lay), [])
        self.assertEqual(p.move(lay.vol_x, lay.row_y, True, 5.6, lay), [], "let go, it follows no more")

    def test_what_is_not_a_click(self):
        p, lay = self.p, self.lay
        self.show(lay.play_x, lay.row_y, 5.0)
        p.press(5.0, lay)
        p.move(lay.full_x, lay.row_y, True, 5.5, lay)
        self.assertEqual(p.release(5.6, lay), [], "pressed on one button, let go on another")
        self.show(300, 200, 6.0)
        p.press(6.0, lay)
        p.move(600, 400, True, 6.5, lay)
        self.assertEqual(p.release(6.6, lay), [], "a drag across the picture")
        self.show(lay.bar_x + 300, lay.bar_y, 7.0)
        p.press(7.0, lay)
        self.assertEqual(p.release(7.1, lay, cancelled=True), [], "one the player called off")
        self.assertEqual(p.release(8.0, lay), [], "a release with no press before it")

    def test_a_live_video_cannot_be_dragged(self):
        lay = self.lay
        self.assertEqual(self.click(640, lay.bar_y + 2, 5.0, seekable=False), [])
        self.assertEqual(self.p.hot(5.0, lay, seekable=False), "")
        self.assertEqual(self.click(lay.play_x, lay.row_y, 6.0, seekable=False), [("pause",)])

    def test_when_playback_stops_everything_is_put_away(self):
        p, lay = self.p, self.lay
        self.show(lay.bar_x + 300, lay.bar_y, 5.0)
        p.press(5.0, lay)
        p.forget()
        self.assertFalse(p.visible(5.1))
        self.assertEqual(p.release(5.2, lay), [])


if __name__ == "__main__":
    unittest.main()
