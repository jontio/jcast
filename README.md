# jcast

Play the video you are watching on your phone on your TV, and keep
controlling it from the phone: pause, drag the timeline, change the speed or
pick another video, and the TV follows. No adverts on the TV, and the phone
can be locked while the TV plays on.

It works with YouTube, Vimeo, Dailymotion, Twitch, TED, the Internet Archive
and BBC iPlayer ([what works on each](#sites)).

There are two parts:

- **The receiver** runs on a computer connected to the TV (any Debian or
  Ubuntu-like Linux, including a Raspberry Pi with a 64-bit system). It plays
  the video with `mpv`, fetching it straight from the site with `yt-dlp`.
- **The extension** runs in Firefox on the phone (Firefox for Android, or
  desktop Firefox). It adds a round button to video pages on those sites.

Everything stays on your home network. There is no account and no cloud service.

## How it works

The phone never sends video to the TV. It tells the receiver which video to
play and what you do to it; the receiver fetches the video itself. That is why
the TV gets full quality and no adverts.

The TV is the clock. The phone's own copy of the video keeps playing, muted,
and quietly speeds up, slows down or jumps to stay in step with the TV
(typically within a tenth of a second). So nothing you watch or hear is ever
sped up or skipped because the phone hiccuped.

The video page on the phone holds its own connection to the TV. Android can
stop the part of Firefox that runs extensions in the background whenever it
likes, and from extension 0.2.1 casting carries on when it does; only jcast's
menu and settings page need that part (see [If something is wrong](#if-something-is-wrong)).

## Install the receiver (TV computer)

    git clone https://github.com/jontio/jcast
    cd jcast
    ./install.sh

If there is no `git`, install it first: `sudo apt install git`.

Run it as the user who is logged in on the TV computer's desktop. It:

1. installs `mpv` and Python if they are missing (asks for your password);
2. copies jcast to `~/.local/share/jcast` and adds the `jcast` command;
3. downloads `yt-dlp` and the Deno runtime it needs into `~/.local/share/jcast/bin`;
4. sets jcast to start when you log in, and starts it;
5. opens port 8750 if the `ufw` or `firewalld` firewall is on, and checks everything.

Running it again updates in place. `./install.sh --uninstall` removes it
(`--purge` also removes settings and paired phones).

To try the TV side straight away, with no phone:

    jcast play https://youtu.be/aqz-KE-bpKQ
    jcast stop

If the `jcast` command is not found, log out and back in: the installer puts it
in `~/.local/bin`, which some systems only look in if it was there at login.
Until then, `~/.local/bin/jcast` works.

## Phone

You want two extensions in Firefox for Android: **uBlock Origin** (from
addons.mozilla.org, so the phone shows no adverts either) and **jcast**.

Firefox only installs extensions that Mozilla has signed. Signing your own
copy is free and automatic, and it does not publish it:

1. Give your copy an ID of its own: in `extension/manifest.json`, change
   `jcast-tv@jcast.local` to something of yours, such as `jcast@yourname.example`.
   Mozilla ties an ID to the account that first used it, and that one is taken.
2. Build the package: `python3 tools/build-extension.py` writes `dist/jcast-<version>.zip`.
3. Sign in at <https://addons.mozilla.org/developers/>, choose **Submit a New
   Add-on**, then **On your own**, and upload the zip. After a minute or two
   you can download the signed `.xpi` file.
4. Give it to the receiver so the phone can fetch it:
   `./install.sh --xpi ~/Downloads/<the signed file>.xpi`
5. On the phone, open `http://<TV computer's address>:8750/` in Firefox and
   download the extension from that page.
6. In Firefox for Android: **Settings > About Firefox**, tap the Firefox logo
   five times to switch on the debug menu, go back to **Settings**, choose
   **Install extension from file** and pick the downloaded file.
   (Menu names move around between Firefox versions; the option is the one
   for installing an extension from a file.)

Then pair, once:

1. The extension's settings open by themselves the first time. Enter the TV
   computer's address (`jcast status` on that computer shows it).
2. A six-digit code fills the TV screen. Type it into the phone.

Use the address `jcast status` shows, the one on your home network. If the
phone runs a VPN such as Tailscale, the TV computer's VPN name or address
works too, but then every connection depends on the VPN being awake on the
phone. The address in use is shown under the TV's name in the extension's
settings; to change it, choose **Forget this TV** there and pair again.

To put a newer version of the extension on the phone, build it, upload it as
a new version of the same add-on at addons.mozilla.org, and install the signed
file as before. It replaces the old one. After `./install.sh`, the phone can
fetch the newest package from the receiver's page, `http://<TV computer's
address>:8750/`, to upload it from the phone. The version the phone is running
is shown at the bottom of the extension's settings page (from 0.1.2; an older
one shows nothing there), and the receiver's log names it at each connection.

## Using it

1. Open a video in Firefox on the phone, on any of the [sites](#sites) below.
2. Tap the round jcast button (bottom right) and choose **Play this on ...**.
   The TV starts from where the phone is, and the phone goes silent.
3. Use the site as usual. Casting stays on, so the next video you open goes to
   the TV too.
4. Lock the phone if you like. When you come back the phone catches up with the TV.
5. Tap the button again for **Stop casting** and the TV volume.

A keyboard on the TV computer works too (space to pause, arrow keys to seek,
`q` to close), and the phone follows.

So does a mouse. Move it over the picture, full screen or in a window, and
controls appear along the bottom; they go again three seconds after the
pointer stops.

- **Timeline:** drag it, or click anywhere on it, to move through the video.
  A small label shows the time under the pointer, and the video jumps when
  you let go.
- **Play/pause:** the button at the left, or a click anywhere on the picture.
- **Sound:** drag the slider, click the speaker to mute, or turn the wheel.
- **Full screen:** the button at the right, or a double click (`Esc` also
  leaves full screen).

## Sites

The extension only acts on these sites, and the receiver only fetches from
them. Each was tried with the extension on the site's real page as a phone
gets it, except BBC iPlayer (see below).

| Site | What plays | Good to know |
| --- | --- | --- |
| YouTube | videos and live streams | Videos that need a sign-in (age-restricted, private, members only) need the `sign_in` setting. |
| Vimeo | videos whose owner lets them be shown on other sites, which is most public ones | For the rest the TV says "Vimeo wants a sign-in for this video"; `sign_in` covers those. |
| Dailymotion | videos | |
| Twitch | recordings (`/videos/...`) and live channels | A live channel follows play and pause only. Twitch can build adverts into a live broadcast itself; jcast does not take those out. |
| TED | talks | |
| Internet Archive | films and videos at `archive.org/details/...` | Some start slowly (ten to twenty seconds). An item holding several videos plays its first one. |
| BBC iPlayer | episodes at `bbc.co.uk/iplayer/episode/...` | Only where the BBC allows it, and untested there. See below. |

Where a site shows an advert before its video, the phone still gets it unless
uBlock Origin removes it. The TV does not wait: it starts at once, and the
phone's copy joins in when its advert is over.

Services that encrypt their video (Netflix, Disney+, TVNZ+ and most others
that need an account) cannot be added: the receiver's player cannot play
encrypted video.

### BBC iPlayer

iPlayer only plays in the United Kingdom, and it is the TV computer that
fetches the video. So the TV computer has to be in the UK, or reach the
internet through a VPN that is, as well as the phone. From anywhere else the
TV says "BBC iPlayer does not play this in the country the TV is in".

This was written from outside the UK. The lookup was checked as far as the
BBC's refusal, and the phone's side follows the same rules as the other sites,
but no episode has been played. If it does not work from the UK, the
receiver's log (`journalctl --user -u jcast`) says what the BBC answered.

### Videos that need a sign-in

The receiver fetches every video as an anonymous visitor. For a site that
wants an account, it can borrow a sign-in from a browser on the TV computer:

1. On the TV computer, open that browser and sign in to the site.
2. Add the site to `sign_in` in the [settings](#settings), for example
   `"sign_in": ["bbc=firefox"]`, and restart the receiver.

The site names are `youtube`, `vimeo`, `dailymotion`, `twitch`, `ted`,
`archive` and `bbc`. The browser can be `firefox`, `chrome`, `chromium`,
`brave`, `edge`, `opera` or `vivaldi`. A cookies file exported from a browser
works too: `"bbc=/home/me/bbc-cookies.txt"`. The sign-in is used for that
site's videos only.

This passes the sign-in to `yt-dlp`, which does the fetching. It has not been
tried against a real account.

## The `jcast` command

| Command | What it does |
| --- | --- |
| `jcast status` | what is playing, this computer's address, which phones are paired |
| `jcast pair` | show a pairing code in the terminal (the phone can also ask for one) |
| `jcast play LINK` | play a link from any of the [sites](#sites) on this screen (`--start SECONDS` to begin part-way in, `--paused` to load it paused) |
| `jcast pause`, `resume`, `seek SECONDS`, `volume 0-100`, `stop` | control playback |
| `jcast forget NAME` or `--all` | unpair a phone |
| `jcast doctor [--online]` | check that everything needed is in place |
| `jcast update` | update yt-dlp now (it also updates itself daily) |
| `jcast setup` | download yt-dlp and Deno again |

These talk to the receiver, so it has to be running (next section).

## Starting, stopping and checking the receiver

The receiver runs in the background as a systemd user service called `jcast`.
The installer sets it to start whenever you log in to the desktop. It shows
nothing on the screen until a phone casts, and if it crashes it is started
again three seconds later.

Run these as the desktop user, without `sudo`:

| To | Run |
| --- | --- |
| see whether it is running, since when, and its last log lines | `systemctl --user status jcast` |
| see what is playing and which phones are paired and connected | `jcast status` |
| stop it | `systemctl --user stop jcast` |
| start it | `systemctl --user start jcast` |
| restart it, for example after changing a setting | `systemctl --user restart jcast` |
| stop it starting at login | `systemctl --user disable jcast` |
| have it start at login again | `systemctl --user enable jcast` |
| follow the log as things happen | `journalctl --user -u jcast -f` |
| read today's log | `journalctl --user -u jcast --since today` |

- `systemctl --user status jcast` says `active (running)` when all is well and
  `inactive (dead)` when it has been stopped.
- Stopping or restarting closes whatever is on the TV. After a restart, a
  phone that was casting sends its video again by itself.
- `stop` lasts until you start it or log in again. `disable` only changes what
  happens at login; add `--now` to stop it as well (`enable --now` to start it).
- It starts at login, not at power-on, because it needs the desktop to draw on.
  To have it ready after switching the computer on, set the desktop to log in
  automatically.

The log records each phone connecting (from which address, to which of this
computer's addresses, how many attempts it took when it was not the first,
the version of its extension, and whether a video page or jcast's own pages
connected), and each one leaving (after how long, and who ended it: the phone,
saying why; this computer; or nobody, when the connection simply dropped).
It also records every video, and each play, pause and seek with the phone that
sent it. The player's own log is
`~/.local/state/jcast/mpv.log`. The service is defined in
`~/.config/systemd/user/jcast.service`, which the installer writes.

On a system with no systemd user session the installer adds
`~/.config/autostart/jcast.desktop` instead, and the log is
`~/.local/state/jcast/receiver.log`. There, start the receiver with
`jcast run &` and stop it with `pkill -f 'python3 -m jcast run'`.

## Settings

`~/.config/jcast/config.json`. Restart afterwards with `systemctl --user restart jcast`.

| Key | Default | Meaning |
| --- | --- | --- |
| `name` | the computer's name | what the phone calls this TV |
| `port` | `8750` | network port |
| `bind` | `"0.0.0.0"` | which of this computer's addresses to listen on; the default is all of them |
| `max_height` | `"auto"` | tallest video to fetch; `"auto"` matches the screen, or a number such as `1080` |
| `ended_timeout` | `30` | seconds to stay on the last frame after a video ends, waiting for the next |
| `audio_device` | `""` | sound output for mpv (`mpv --audio-device=help` lists them); empty is the system default |
| `mpv_args` | `[]` | extra mpv options |
| `format` | `""` | advanced: a yt-dlp format expression to use instead of the automatic choice |
| `auto_update` | `true` | keep yt-dlp current |
| `wake_command` | `""` | advanced: a command that turns a sleeping screen back on, used instead of the automatic choice, for example `"kscreen-doctor --dpms on"` |
| `sign_in` | `[]` | sites to fetch with a sign-in borrowed from this computer, for example `["bbc=firefox"]` (see [Videos that need a sign-in](#videos-that-need-a-sign-in)) |

## If something is wrong

- **The phone cannot reach the TV.** Both must be on the same network. Run
  `jcast doctor` on the TV computer. Try the numeric address instead of the
  `.local` name. Some routers isolate Wi-Fi devices from each other ("client
  isolation"); that has to be off.
- **The phone takes a long time to reconnect, or says "Cannot reach".**
  The button offers **Try again**. To see what happened, read the log with
  `journalctl --user -u jcast -n 100`. From extension 0.2.1, a slow reconnect
  looks like this:

      My phone connected (from 192.168.1.23; to 192.168.1.50:8750; attempt 9, after 31.0 s; extension 0.2.1; from a video page)
        getting through: 8 knocks got no answer in time; 1 knock reached this computer
        its last connection ended: the connection dropped

  A knock is the phone's quick check that the TV is there before it
  connects. Knocks that got no answer and never reached this computer were
  lost on the way: the phone's network, not jcast or this computer. If they
  did reach it, this computer answered and the answer was lost on the way
  back. An older extension (`extension 0.1.0` in the log) is slow to
  reconnect anyway: update it. A `from` or `to` address that is not on your
  home network means the phone is coming in through a VPN: pair again with
  the home-network address.
- **jcast's menu or its Settings button do nothing on the phone.** Android
  has had Firefox stop the part that runs extensions in the background
  (uBlock Origin stops too, so adverts may come back). Close Firefox
  completely (swipe it away, or **Android Settings > Apps > Firefox > Force
  stop**) and open it again; your tabs come back. From extension 0.2.1,
  casting from a video page keeps working meanwhile, and the Settings button
  says what is wrong.
- **A video will not play.** The TV and the phone say why, in the site's words
  where they are clear. "... wants a sign-in for this video" and "... does not
  play this in the country the TV is in" are covered under [Sites](#sites).
  Otherwise the site has probably changed something: run `jcast update`, then
  `jcast doctor --online` (which tries a YouTube video).
- **The jcast button is missing on a site after updating the extension.**
  Firefox asks before letting an updated extension onto sites it did not have
  before. If it did not ask while installing, look for the request under jcast
  in Firefox's list of extensions.
- **Motion looks slightly uneven.** Most YouTube video is 30 or 60 frames a
  second. If the TV is being driven at 50 Hz, switching the display to 60 Hz
  in the desktop's display settings usually looks smoother.
- **Sound comes out of the wrong place.** Set `audio_device`.
- **Nothing appears on the TV.** The player cannot draw over a lock screen:
  turn off automatic screen locking on the TV computer. Check the receiver is
  running with `systemctl --user status jcast`.
- **The screen stays dark when you cast.** If the desktop has put the screen to
  sleep, casting, play, pause and seeking wake it. That is tested on KDE Plasma
  only; the GNOME and plain X11 versions are written but untried. If yours
  stays dark, set `wake_command`. A TV that is itself switched off or in
  standby still needs its remote.
- **The extension says "Pair again".** The receiver has forgotten the phone
  (`jcast forget`, or a reinstall with `--purge`). Use **Forget this TV** in
  the extension's settings and pair again.

## Security

jcast is made for a home network you trust.

- Only paired phones can control the TV. Pairing takes the six-digit code from
  the TV screen, and a code stops working after five wrong tries or three minutes.
- A paired phone can only ask for videos on the [sites](#sites) above, by their
  ID. The receiver never fetches an address that a phone sends it.
- What the phone and the receiver say to each other is not encrypted. Somebody
  who can listen in on your network could see what you are watching, and could
  copy the phone's key and control playback. `jcast forget` cancels a key.
- Do not forward the port (8750) from the internet to the TV computer.
- The receiver downloads `yt-dlp` and Deno from their GitHub releases, and
  updates `yt-dlp` daily. Set `auto_update` to `false` to stop that.

## Tests

    python3 -m unittest discover -s tests               # everything that runs offline (about five minutes)
    JCAST_ONLINE=1 python3 -m unittest tests.test_online  # the real sites, as a phone gets them

Nothing is shown or heard while they run: Firefox is headless with its volume
at zero and mpv has no window and no sound. They need `mpv`, `ffmpeg`, Firefox
and `geckodriver`; tests whose tools are missing are skipped.

- `tests/test_e2e.py`: the real extension in Firefox driving the real receiver
  through a stand-in YouTube page (`tests/fakeyt`): pairing through the settings
  page, casting, pause, seeking, speed, switching videos, locking the phone,
  adverts, errors, the receiver restarting, and the phone's network going dead
  and coming back (connections cut, left hanging, or getting no reply at all).
  Then the other sites through stand-ins built the way their pages are
  (`tests/fakesite`): a plain video, an advert in an element of its own, a
  video inside a shadow tree that needs the player's own button to start, a
  player in a frame from another origin, and a live broadcast. And the
  extension with its background script doing nothing, as when Android has
  stopped it: casting must carry on.
- `tests/test_sites.py`: the receiver's handling of the other sites, with a
  stand-in for `yt-dlp` answering the lookups.
- `tests/test_receiver.py`: the receiver and a real mpv, driven by a scripted phone
  and a scripted mouse.
- `tests/test_recovery.py`: YouTube's links being refused or expiring mid-video,
  and waking a sleeping screen.
- `tests/test_streamproxy.py`, `tests/test_wsserver.py`, `tests/test_units.py`,
  `tests/js/`: the pieces on their own.

`tests/test_online.py` casts one long-standing video from each real site
(YouTube, Vimeo, Dailymotion, TED, a Twitch recording, the Internet Archive)
and checks play, pause, seeking and staying in step. It has no test for BBC
iPlayer, which cannot be played from where this was written, nor for a live
Twitch channel, which was tried by hand.

What these cannot cover is a real phone. The automated tests run the extension
against each site's mobile pages in desktop Firefox; Firefox for Android itself
has only been tried by hand, casting YouTube from a phone to a TV. Nor can they move a
real pointer over a real window: the mouse tests tell mpv where the pointer is,
with no window on screen.

## Layout

    install.sh              installer for the TV computer
    receiver/jcast/         the receiver (Python, standard library only)
      server.py             pairing, the phone protocol (documented at the top), status
      player.py             the cast session: runs mpv, carries out commands
      sites.py              the sites jcast plays from, and how a video on each is named
      resolve.py            asks yt-dlp where a video's streams are
      streamproxy.py        fetches streams in chunks so they arrive at full speed
      osd.py                what is drawn on the TV (loading card, title, progress, mouse controls)
      controls.py           the mouse on the TV: where the controls are and what a click does
      wsserver.py           small HTTP + WebSocket server
      mpvipc.py, tools.py, config.py, paths.py, __main__.py
    extension/              the Firefox extension
      content/core.js       the sync decisions, free of any page or browser code
      content/youtube.js    everything that knows what a YouTube page looks like
      content/sites.js      the same for the other sites, which are driven through the plain <video> element
      content/main.js       connects these to the page's events
      content/ui.js         the round button and its panel
      link.js               gets the connection to the TV, and gets it back (the top of the file says how);
                            each video page has its own
      background.js         pairing, the connection for jcast's own pages, opening the settings page
      options/, popup/      settings and pairing; the toolbar popup
    tools/build-extension.py
    tests/

## Licence

jcast is free software under the [GNU General Public License, version 3](LICENSE)
or (at your option) any later version. It comes with no warranty.

It relies on [mpv](https://mpv.io), [yt-dlp](https://github.com/yt-dlp/yt-dlp) and
[Deno](https://deno.com), which are separate projects with licences of their own.
It has no connection with any of the sites it plays from.
