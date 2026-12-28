"""The sites jcast can play from, and how a video on each of them is named.

A video is named by one short string, its key. That is what the phone sends
and what `jcast play` works out from a link: a bare YouTube id, as it always
was ("aqz-KE-bpKQ"), or "site:id" for the others ("vimeo:22439234"). The
receiver builds the address to fetch from the key itself and accepts nothing
that does not fit a pattern here, so it never fetches an address somebody
else made up.

The phone's half of this list is extension/content/sites.js; the two are
checked against the same examples (tests/site_links.json).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Callable, List, Optional, Pattern, Sequence, Tuple

Option = Tuple[str, str]        # a yt-dlp option without its dashes, and its value


@dataclass(frozen=True)
class Site:
    key: str                                    # the part of a video's key before the colon
    name: str                                   # what people call it
    ident: Pattern[str]                         # what the part after the colon looks like
    page: Callable[[str], str]                  # the address yt-dlp is given
    links: Tuple[Tuple[Pattern[str], str], ...]     # how to find the id in a link: (pattern, template for the id)
    referer: Optional[Callable[[str], str]] = None  # "the page this player sits on", for sites that ask
    signed_page: Optional[Callable[[str], str]] = None   # the address to use when a sign-in is lent (see lookup)
    sliced: bool = False                        # plain files are fetched in slices (see streamproxy.py)
    not_channels: Tuple[str, ...] = ()          # first words of a path that are not somebody's channel
    fold: bool = False                          # an id is the same whatever its capitals: keep it in small letters


def _vimeo_player(ident: str) -> str:
    number, _, unlisted = ident.partition("/")
    return "https://player.vimeo.com/video/%s%s" % (number, "?h=" + unlisted if unlisted else "")


# Words that follow twitch.tv/ without being a channel. The phone's list is the same.
TWITCH_PAGES = ("directory", "videos", "search", "settings", "subscriptions", "inventory", "wallet", "drops",
                "downloads", "jobs", "turbo", "store", "login", "signup", "privacy", "p", "u", "user", "team",
                "moderator", "popout", "embed", "clip", "friends", "following", "activate", "prime", "bits")

YOUTUBE = Site(
    key="youtube", name="YouTube", ident=re.compile(r"[A-Za-z0-9_-]{11}"),
    page=lambda i: "https://www.youtube.com/watch?v=" + i,
    links=((re.compile(r"(?:youtube(?:-nocookie)?\.com/\S*?[?&]v=|youtu\.be/|youtube(?:-nocookie)?\.com/(?:shorts|live|embed)/)"
                       r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"), r"\1"),),
    sliced=True)

SITES: Tuple[Site, ...] = (
    YOUTUBE,
    # Vimeo's own pages only answer somebody who is signed in; its player answers
    # anyone, for every video its owner lets be shown on other sites.
    Site(key="vimeo", name="Vimeo", ident=re.compile(r"\d{5,12}(?:/[0-9a-f]{6,16})?"),
         page=_vimeo_player, referer=lambda i: "https://vimeo.com/" + i, signed_page=lambda i: "https://vimeo.com/" + i,
         links=((re.compile(r"player\.vimeo\.com/video/(\d{5,12})\?(?:.*&)?h=([0-9a-f]{6,16})"), r"\1/\2"),
                (re.compile(r"vimeo\.com/(?:video/|channels/[\w-]+/|groups/[\w-]+/videos/)?(\d{5,12})/([0-9a-f]{6,16})(?![\w-])"), r"\1/\2"),
                (re.compile(r"vimeo\.com/(?:video/|channels/[\w-]+/|groups/[\w-]+/videos/)?(\d{5,12})(?![\w-])"), r"\1"))),
    Site(key="dailymotion", name="Dailymotion", ident=re.compile(r"[A-Za-z0-9]{5,24}"),
         page=lambda i: "https://www.dailymotion.com/video/" + i,
         links=((re.compile(r"(?:dailymotion\.com/(?:embed/)?video/|dai\.ly/)([A-Za-z0-9]{5,24})"), r"\1"),)),
    Site(key="twitch", name="Twitch", ident=re.compile(r"videos/\d{5,12}|[A-Za-z0-9_]{3,25}"),
         page=lambda i: "https://www.twitch.tv/" + i, not_channels=TWITCH_PAGES, fold=True,
         links=((re.compile(r"twitch\.tv/videos/(\d{5,12})"), r"videos/\1"),
                (re.compile(r"twitch\.tv/([A-Za-z0-9_]{3,25})/?(?:[?#]|$)"), r"\1"))),
    Site(key="ted", name="TED", ident=re.compile(r"[a-z0-9_]{3,150}"),
         page=lambda i: "https://www.ted.com/talks/" + i,
         links=((re.compile(r"ted\.com/talks/([a-z0-9_]{3,150})"), r"\1"),)),
    Site(key="archive", name="the Internet Archive", ident=re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"),
         page=lambda i: "https://archive.org/details/" + i,
         links=((re.compile(r"archive\.org/(?:details|embed)/([A-Za-z0-9][A-Za-z0-9._-]{0,99})"), r"\1"),)),
    # Only plays where the BBC allows it (the United Kingdom), and that goes for
    # the TV computer, which is the one fetching the video.
    Site(key="bbc", name="BBC iPlayer", ident=re.compile(r"[0-9a-z]{8,12}"),
         page=lambda i: "https://www.bbc.co.uk/iplayer/episode/" + i,
         links=((re.compile(r"bbc\.co\.uk/iplayer/episode/([0-9a-z]{8,12})"), r"\1"),)),
)
_BY_KEY = {site.key: site for site in SITES}
NAMES = ", ".join(site.name for site in SITES[:-1]) + " and " + SITES[-1].name


def find(key: object) -> Optional[Tuple[Site, str]]:
    """The site a key belongs to and the id on that site, or None if it is not a key."""
    if not isinstance(key, str) or len(key) > 200:
        return None
    name, colon, ident = key.partition(":")
    site = _BY_KEY.get(name) if colon else YOUTUBE
    if not colon:
        ident = key
    elif site is YOUTUBE:
        return None                             # a YouTube video has one name only: its bare id
    if site is None or not site.ident.fullmatch(ident) or ident.lower() in site.not_channels:
        return None
    return site, ident


def valid(key: object) -> bool:
    return find(key) is not None


def name_of(key: object) -> str:
    found = find(key)
    return found[0].name if found else "the site"


def from_link(text: str) -> Optional[str]:
    """The key of the video a link (or a bare YouTube id, or a key) points at."""
    text = text.strip()
    if valid(text):
        return text
    for site in SITES:
        for pattern, template in site.links:
            m = pattern.search(text)
            if not m:
                continue
            ident = m.expand(template)
            if site.fold:
                ident = ident.lower()
            key = ident if site is YOUTUBE else "%s:%s" % (site.key, ident)
            if valid(key):
                return key
    return None


@dataclass(frozen=True)
class Lookup:
    """What yt-dlp is asked: which address, and with which extra options."""
    site: Site
    url: str
    options: Tuple[Option, ...] = ()

    def argv(self) -> List[str]:
        out: List[str] = []
        for name, value in self.options:
            out.extend(["--" + name, value])
        return out


def lent_sign_in(site: Site, sign_in: Sequence[str]) -> Optional[Option]:
    """The sign-in the settings lend this site, as a yt-dlp option.

    Each entry reads "site=browser" (use that browser's sign-in on this
    computer, e.g. "bbc=firefox") or "site=/path/to/cookies.txt".
    """
    for entry in sign_in:
        name, equals, how = str(entry).partition("=")
        how = how.strip()
        if not equals or not how or name.strip().lower() != site.key:
            continue
        if how.startswith(("/", "~", ".")):
            return ("cookies", os.path.expanduser(how))
        return ("cookies-from-browser", how)
    return None


def lookup(key: str, sign_in: Sequence[str] = ()) -> Optional[Lookup]:
    found = find(key)
    if found is None:
        return None
    site, ident = found
    lent = lent_sign_in(site, sign_in)
    if lent is not None:
        return Lookup(site, (site.signed_page or site.page)(ident), (lent,))
    options: Tuple[Option, ...] = (("referer", site.referer(ident)),) if site.referer else ()
    return Lookup(site, site.page(ident), options)
