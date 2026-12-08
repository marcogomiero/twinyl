#!/usr/bin/env python3
"""twinyl: keep the saved albums of Apple Music and Spotify in step.

Only albums are handled, not songs, playlists or artists. The two libraries are
compared through a small state file, which is how a removal on one side can be
told apart from an album that was simply never copied.

Apple Music's public API can add albums to a library but cannot remove them.
Removals therefore travel from Apple Music to Spotify only. In the other
direction they are listed, and you delete them by hand in the Music app.

Nothing is written unless --apply is given.

Usage examples:

  # one time: sign in to both services (see the README for where the values come from)
  export APPLE_TEAM_ID=ABCDE12345 APPLE_KEY_ID=KEY1234567
  export APPLE_KEY_FILE=~/AuthKey_KEY1234567.p8
  export SPOTIFY_CLIENT_ID=0123456789abcdef0123456789abcdef
  ./twinyl.py auth apple
  ./twinyl.py auth spotify

  # show what would change, nothing is written
  ./twinyl.py sync

  # apply it, with Apple Music as the master
  ./twinyl.py sync --apply

  # both directions, every 30 minutes from cron
  */30 * * * * /usr/bin/python3 /opt/twinyl/twinyl.py sync --direction both --apply

  # a bigger clean-up than the default limit of 10 removals
  ./twinyl.py sync --apply --max-removals 40
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import logging
import os
import re
import secrets
import sys
import time
import unicodedata
import webbrowser
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional
from urllib.parse import parse_qs, urlencode, urlparse

import jwt
import requests

log = logging.getLogger("twinyl")

ENV_HELP = """\
environment variables:
  APPLE_TEAM_ID       Apple developer team id (needed by "auth apple" and "sync")
  APPLE_KEY_ID        id of the MusicKit private key
  APPLE_KEY_FILE      path of the .p8 file of that key
  SPOTIFY_CLIENT_ID   client id of your Spotify app (no client secret is used)
  TWINYL_DIR      where tokens and state are kept, default ~/.config/twinyl
"""

APPLE_API = "https://api.music.apple.com/v1"
SPOTIFY_API = "https://api.spotify.com/v1"
SPOTIFY_ACCOUNTS = "https://accounts.spotify.com"
SPOTIFY_SCOPES = "user-library-read user-library-modify"

# A new developer token is signed on every run, so a short lifetime is enough.
# Apple accepts up to six months.
APPLE_TOKEN_TTL = 12 * 3600
APPLE_PAGE_SIZE = 100
# Apple documents no limit for adding albums, so keep the batches small.
APPLE_ADD_BATCH = 25
SPOTIFY_PAGE_SIZE = 50
# Documented maximum of URIs for one save or remove call.
SPOTIFY_BATCH = 40

# An album added by this tool can take a while to appear in the other library.
# Until a pair is this old, a missing side is not read as a removal.
GRACE = timedelta(hours=6)

A2S = "apple-to-spotify"
S2A = "spotify-to-apple"
BOTH = "both"


class ApiError(Exception):
    pass


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------------------
# Albums and matching
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Album:
    service_id: str  # Apple catalog id, or Spotify album id
    title: str
    artist: str
    upc: str  # normalized, empty when the service does not give one
    track_count: int = 0

    def label(self) -> str:
        return f"{self.artist} - {self.title}"


def normalize_upc(raw: Optional[str]) -> str:
    """Digits only, padded to 13 so a 12 digit UPC-A equals its EAN-13 form."""
    digits = re.sub(r"\D", "", raw or "")
    return digits.zfill(13) if digits else ""


def lookup_upc(upc: str) -> str:
    """The form to send to a search: drop the pad zero again."""
    return upc[1:] if upc.startswith("0") else upc


def norm_text(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def first_artist(artist: str) -> str:
    return re.split(r" & |, | feat\. ", artist, maxsplit=1)[0]


def artists_match(a: str, b: str) -> bool:
    # Apple joins all artists in one string, Spotify lists them. Comparing for
    # containment copes with "A & B" against "A, B" and with a lone "A".
    na, nb = norm_text(a), norm_text(b)
    return bool(na and nb and (na in nb or nb in na))


def same_album(a: Album, b: Album) -> bool:
    if a.upc and a.upc == b.upc:
        return True
    return norm_text(a.title) == norm_text(b.title) and artists_match(a.artist, b.artist)


class AlbumIndex:
    """Albums of one side, searchable by UPC or by title. A hit is removed."""

    def __init__(self, albums: Iterable[Album]):
        self._by_upc: dict[str, Album] = {}
        self._by_title: dict[str, list[Album]] = defaultdict(list)
        for album in albums:
            if album.upc:
                self._by_upc.setdefault(album.upc, album)
            self._by_title[norm_text(album.title)].append(album)

    def take(self, wanted: Album) -> Optional[Album]:
        found = self._by_upc.get(wanted.upc) if wanted.upc else None
        if found is None:
            for candidate in self._by_title.get(norm_text(wanted.title), []):
                if artists_match(candidate.artist, wanted.artist):
                    found = candidate
                    break
        if found is not None:
            if self._by_upc.get(found.upc) is found:
                del self._by_upc[found.upc]
            self._by_title[norm_text(found.title)].remove(found)
        return found


def batches(items: list, size: int) -> Iterator[list]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


# ---------------------------------------------------------------------------
# State: which album on one side was paired with which album on the other
# ---------------------------------------------------------------------------


@dataclass
class Pair:
    apple_id: str
    spotify_id: str
    title: str
    artist: str
    since: str  # ISO 8601, UTC

    def label(self) -> str:
        return f"{self.artist} - {self.title}"

    def age(self, now: datetime) -> timedelta:
        return now - datetime.fromisoformat(self.since)


def write_json(path: Path, data: object) -> None:
    """Write through a temp file so a crash cannot leave half a file behind."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def read_json(path: Path, default: object) -> object:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


class State:
    def __init__(self, path: Path, pairs: Optional[list[Pair]] = None):
        self.path = path
        self.pairs = pairs or []

    @classmethod
    def load(cls, path: Path) -> "State":
        raw = read_json(path, {"pairs": []})
        return cls(path, [Pair(**p) for p in raw["pairs"]])

    def save(self) -> None:
        write_json(self.path, {"version": 1, "pairs": [asdict(p) for p in self.pairs]})


# ---------------------------------------------------------------------------
# The plan: a pure function of both libraries and the state
# ---------------------------------------------------------------------------


@dataclass
class Plan:
    adopt: list[tuple[Album, Album]] = field(default_factory=list)  # (apple, spotify)
    push_to_spotify: list[Album] = field(default_factory=list)
    push_to_apple: list[Album] = field(default_factory=list)
    remove_from_spotify: list[Pair] = field(default_factory=list)
    remove_from_apple: list[Pair] = field(default_factory=list)  # reported, never run
    forget: list[Pair] = field(default_factory=list)
    pending: list[Pair] = field(default_factory=list)


def make_plan(
    apple: dict[str, Album],
    spotify: dict[str, Album],
    pairs: list[Pair],
    direction: str,
    now: datetime,
) -> Plan:
    plan = Plan()

    for pair in pairs:
        on_apple = pair.apple_id in apple
        on_spotify = pair.spotify_id in spotify
        if on_apple and on_spotify:
            continue
        if not on_apple and not on_spotify:
            plan.forget.append(pair)
        elif pair.age(now) < GRACE:
            plan.pending.append(pair)
        elif on_apple:
            # Spotify lost it. Apple cannot be told to remove it, so this is
            # only ever a report.
            if direction in (BOTH, S2A):
                plan.remove_from_apple.append(pair)
        elif direction in (BOTH, A2S):
            plan.remove_from_spotify.append(pair)

    paired_apple = {p.apple_id for p in pairs}
    paired_spotify = {p.spotify_id for p in pairs}
    free_apple = [a for i, a in apple.items() if i not in paired_apple]
    free_spotify = [s for i, s in spotify.items() if i not in paired_spotify]

    # Albums present on both sides but not yet paired are paired as they are.
    # This is what makes the first run harmless: it adds, it never removes.
    index = AlbumIndex(free_spotify)
    for album in free_apple:
        match = index.take(album)
        if match is not None:
            plan.adopt.append((album, match))
        elif direction in (BOTH, A2S):
            plan.push_to_spotify.append(album)

    if direction in (BOTH, S2A):
        adopted_spotify = {s.service_id for _, s in plan.adopt}
        plan.push_to_apple = [s for s in free_spotify if s.service_id not in adopted_spotify]

    return plan


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class Http:
    """A requests session that waits and retries on 429 and on server errors."""

    MAX_ATTEMPTS = 5

    def __init__(self, session: Optional[requests.Session] = None, sleep: Callable = time.sleep):
        self.session = session or requests.Session()
        self.sleep = sleep

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        for attempt in range(self.MAX_ATTEMPTS):
            resp = self.session.request(method, url, timeout=30, **kwargs)
            if resp.status_code != 429 and resp.status_code < 500:
                break
            try:
                wait = float(resp.headers.get("Retry-After", 2 ** attempt))
            except ValueError:
                wait = 2 ** attempt
            if attempt == self.MAX_ATTEMPTS - 1:
                break
            wait = min(wait, 120)
            log.warning("%s answered %s, retrying in %.0fs", urlparse(url).netloc, resp.status_code, wait)
            self.sleep(wait)
        if not 200 <= resp.status_code < 300:
            raise ApiError(f"{method} {url} failed with {resp.status_code}: {resp.text[:200]}")
        return resp


# ---------------------------------------------------------------------------
# Local sign-in helpers: a throwaway server on the loopback interface
# ---------------------------------------------------------------------------


class _LoopbackHandler(http.server.BaseHTTPRequestHandler):
    def _handle(self) -> None:
        url = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        status, ctype, payload = self.server.route(self.command, url.path, parse_qs(url.query), body)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = _handle

    def log_message(self, fmt, *args):  # keep the terminal quiet
        pass


def run_loopback(port: int, route: Callable, done: Callable[[], bool], timeout: int = 300) -> bool:
    server = http.server.HTTPServer(("127.0.0.1", port), _LoopbackHandler)
    server.route = route
    server.timeout = 1
    deadline = time.monotonic() + timeout
    try:
        while not done() and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    return done()


# ---------------------------------------------------------------------------
# Apple Music
# ---------------------------------------------------------------------------

# The user token can only be obtained with MusicKit JS, so the sign-in runs in a
# page served from the loopback interface. A click is needed because browsers
# block the sign-in popup otherwise.
APPLE_AUTH_PAGE = """<!doctype html>
<meta charset="utf-8">
<title>twinyl, Apple Music sign-in</title>
<p>Sign in to Apple Music. The token is sent to the twinyl process on this computer only.</p>
<button id="go" disabled>Sign in</button>
<p id="msg"></p>
<script src="https://js-cdn.music.apple.com/musickit/v3/musickit.js" async></script>
<script>
const cfg = __CONFIG__;
const msg = document.getElementById("msg");
document.addEventListener("musickitloaded", async () => {
  await MusicKit.configure({developerToken: cfg.developerToken, app: {name: "twinyl", build: "1"}});
  const button = document.getElementById("go");
  button.disabled = false;
  button.onclick = async () => {
    try {
      const token = await MusicKit.getInstance().authorize();
      await fetch("/token", {method: "POST", headers: {"Content-Type": "application/json"},
                             body: JSON.stringify({nonce: cfg.nonce, token: token})});
      msg.textContent = "Done, you can close this tab.";
    } catch (err) {
      msg.textContent = "Sign-in failed: " + err;
    }
  };
});
</script>
"""


def apple_developer_token(team_id: str, key_id: str, key_file: str) -> str:
    key = Path(key_file).expanduser().read_text()
    issued = int(time.time())
    claims = {"iss": team_id, "iat": issued, "exp": issued + APPLE_TOKEN_TTL}
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": key_id})


def authorize_apple(dev_token: str, port: int) -> str:
    nonce = secrets.token_urlsafe(16)
    page = APPLE_AUTH_PAGE.replace("__CONFIG__", json.dumps({"developerToken": dev_token, "nonce": nonce}))
    result: dict[str, str] = {}

    def route(method, path, query, body):
        if method == "GET" and path == "/":
            return 200, "text/html; charset=utf-8", page.encode()
        if method == "POST" and path == "/token":
            data = json.loads(body or b"{}")
            if data.get("nonce") == nonce and data.get("token"):
                result["token"] = data["token"]
                return 200, "text/plain", b"ok"
        return 404, "text/plain", b"not found"

    url = f"http://127.0.0.1:{port}/"
    log.info("opening %s, click the button there", url)
    webbrowser.open(url)
    if not run_loopback(port, route, lambda: "token" in result):
        raise ApiError("timed out waiting for the Apple Music sign-in")
    return result["token"]


def apple_library_album(item: dict) -> Optional[tuple[Album, bool]]:
    """Turn a library album into (catalog album, is_partial).

    Library albums created from uploaded files have no catalog entry and are
    skipped (None). An album with fewer tracks in the library than in the
    catalog is partial: the user saved a song or two, not the album.
    """
    attrs = item.get("attributes", {})
    catalog = (item.get("relationships", {}).get("catalog", {}).get("data")) or []
    if not catalog:
        return None
    cat = catalog[0]
    cattrs = cat.get("attributes", {})
    in_library = attrs.get("trackCount", 0)
    total = cattrs.get("trackCount", in_library)
    album = Album(
        service_id=cat["id"],
        title=cattrs.get("name") or attrs.get("name", ""),
        artist=cattrs.get("artistName") or attrs.get("artistName", ""),
        upc=normalize_upc(cattrs.get("upc")),
        track_count=total,
    )
    return album, in_library < total


def apple_catalog_album(item: dict) -> Album:
    attrs = item["attributes"]
    return Album(
        service_id=item["id"],
        title=attrs.get("name", ""),
        artist=attrs.get("artistName", ""),
        upc=normalize_upc(attrs.get("upc")),
        track_count=attrs.get("trackCount", 0),
    )


class AppleMusic:
    def __init__(self, http_client: Http, developer_token: str, user_token: str):
        self.http = http_client
        self.headers = {"Authorization": f"Bearer {developer_token}", "Music-User-Token": user_token}
        self._storefront: Optional[str] = None

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        return self.http.request("GET", APPLE_API + path, headers=self.headers, params=params).json()

    def storefront(self) -> str:
        if self._storefront is None:
            self._storefront = self._get("/me/storefront")["data"][0]["id"]
        return self._storefront

    def library_albums(self, include_partial: bool) -> dict[str, Album]:
        albums: dict[str, Album] = {}
        no_catalog = partial = 0
        offset = 0
        while True:
            page = self._get(
                "/me/library/albums",
                {"include": "catalog", "limit": APPLE_PAGE_SIZE, "offset": offset},
            )
            for item in page.get("data", []):
                parsed = apple_library_album(item)
                if parsed is None:
                    no_catalog += 1
                elif parsed[1] and not include_partial:
                    partial += 1
                else:
                    albums[parsed[0].service_id] = parsed[0]
            offset += len(page.get("data", []))
            if not page.get("next") or not page.get("data"):
                break
        if no_catalog:
            log.info("Apple Music: %d library albums have no catalog entry, skipped", no_catalog)
        if partial:
            log.info("Apple Music: %d albums are only partly in the library, skipped (see --include-partial)", partial)
        return albums

    def find(self, album: Album) -> Optional[Album]:
        store = self.storefront()
        if album.upc:
            data = self._get(f"/catalog/{store}/albums", {"filter[upc]": lookup_upc(album.upc)}).get("data", [])
            if data:
                return apple_catalog_album(data[0])
        term = f"{first_artist(album.artist)} {album.title}"
        found = self._get(f"/catalog/{store}/search", {"term": term, "types": "albums", "limit": 10})
        for item in found.get("results", {}).get("albums", {}).get("data", []):
            candidate = apple_catalog_album(item)
            if same_album(candidate, album):
                return candidate
        return None

    def add(self, ids: list[str]) -> None:
        for chunk in batches(ids, APPLE_ADD_BATCH):
            self.http.request("POST", APPLE_API + "/me/library", headers=self.headers,
                              params={"ids[albums]": ",".join(chunk)})


# ---------------------------------------------------------------------------
# Spotify
# ---------------------------------------------------------------------------


def authorize_spotify(http_client: Http, client_id: str, port: int) -> dict:
    """Authorization code flow with PKCE, so no client secret is stored."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    redirect = f"http://127.0.0.1:{port}/callback"
    result: dict[str, str] = {}

    def route(method, path, query, body):
        if path != "/callback":
            return 404, "text/plain", b"not found"
        if query.get("state", [""])[0] != state:
            return 400, "text/plain", b"state mismatch"
        if "error" in query:
            result["error"] = query["error"][0]
            return 400, "text/plain", b"Spotify refused the sign-in."
        result["code"] = query.get("code", [""])[0]
        return 200, "text/plain", b"Signed in to Spotify, you can close this tab."

    url = f"{SPOTIFY_ACCOUNTS}/authorize?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "scope": SPOTIFY_SCOPES,
        "redirect_uri": redirect,
        "state": state,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
    })
    log.info("opening the Spotify sign-in, if nothing opens visit:\n%s", url)
    webbrowser.open(url)
    if not run_loopback(port, route, lambda: "code" in result or "error" in result):
        raise ApiError("timed out waiting for the Spotify sign-in")
    if "error" in result:
        raise ApiError(f"Spotify sign-in failed: {result['error']}")

    body = http_client.request("POST", f"{SPOTIFY_ACCOUNTS}/api/token", data={
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": redirect,
        "client_id": client_id,
        "code_verifier": verifier,
    }).json()
    return {
        "access_token": body["access_token"],
        "refresh_token": body["refresh_token"],
        "expires_at": time.time() + body["expires_in"],
    }


def spotify_album(item: dict) -> Album:
    return Album(
        service_id=item["id"],
        title=item.get("name", ""),
        artist=", ".join(a["name"] for a in item.get("artists", [])),
        upc=normalize_upc((item.get("external_ids") or {}).get("upc")),
        track_count=item.get("total_tracks", 0),
    )


class Spotify:
    def __init__(self, http_client: Http, client_id: str, tokens: dict, persist: Callable[[], None]):
        self.http = http_client
        self.client_id = client_id
        self.tokens = tokens
        self.persist = persist

    def _headers(self) -> dict:
        if self.tokens["expires_at"] - 60 < time.time():
            body = self.http.request("POST", f"{SPOTIFY_ACCOUNTS}/api/token", data={
                "grant_type": "refresh_token",
                "refresh_token": self.tokens["refresh_token"],
                "client_id": self.client_id,
            }).json()
            self.tokens["access_token"] = body["access_token"]
            self.tokens["expires_at"] = time.time() + body["expires_in"]
            # Spotify only sometimes rotates the refresh token.
            self.tokens["refresh_token"] = body.get("refresh_token", self.tokens["refresh_token"])
            self.persist()
        return {"Authorization": f"Bearer {self.tokens['access_token']}"}

    def _call(self, method: str, path: str, params: Optional[dict] = None) -> requests.Response:
        return self.http.request(method, SPOTIFY_API + path, headers=self._headers(), params=params)

    def saved_albums(self) -> dict[str, Album]:
        albums: dict[str, Album] = {}
        offset = 0
        while True:
            page = self._call("GET", "/me/albums", {"limit": SPOTIFY_PAGE_SIZE, "offset": offset}).json()
            for item in page["items"]:
                album = spotify_album(item["album"])
                albums[album.service_id] = album
            offset += len(page["items"])
            if not page.get("next") or not page["items"]:
                return albums

    def _search(self, query: str) -> list[Album]:
        # The search limit was cut to 10 for apps in development mode.
        resp = self._call("GET", "/search", {"q": query, "type": "album", "limit": 10}).json()
        return [spotify_album(i) for i in resp.get("albums", {}).get("items", [])]

    def find(self, album: Album) -> Optional[Album]:
        if album.upc:
            hits = self._search(f"upc:{lookup_upc(album.upc)}")
            if hits:
                return hits[0]  # the upc filter already did the matching
        title = album.title.replace('"', " ")
        artist = first_artist(album.artist).replace('"', " ")
        for candidate in self._search(f'album:"{title}" artist:"{artist}"'):
            if same_album(candidate, album):
                return candidate
        return None

    def save(self, ids: list[str]) -> None:
        for chunk in batches(ids, SPOTIFY_BATCH):
            self._call("PUT", "/me/library", {"uris": ",".join(f"spotify:album:{i}" for i in chunk)})

    def remove(self, ids: list[str]) -> None:
        for chunk in batches(ids, SPOTIFY_BATCH):
            self._call("DELETE", "/me/library", {"uris": ",".join(f"spotify:album:{i}" for i in chunk)})


# ---------------------------------------------------------------------------
# Running a sync
# ---------------------------------------------------------------------------


def run_sync(
    apple,
    spotify,
    state: State,
    direction: str,
    apply: bool,
    max_removals: int,
    include_partial: bool,
    now: datetime,
    out: Callable[[str], None] = print,
) -> int:
    apple_albums = apple.library_albums(include_partial)
    spotify_albums = spotify.saved_albums()
    log.info("Apple Music: %d albums, Spotify: %d albums", len(apple_albums), len(spotify_albums))

    plan = make_plan(apple_albums, spotify_albums, state.pairs, direction, now)

    # A half loaded library looks exactly like a mass removal, so cap it.
    if len(plan.remove_from_spotify) > max_removals:
        log.error(
            "%d removals from Spotify planned, the limit is %d. Check that the Apple Music "
            "library loaded completely, then raise the limit with --max-removals.",
            len(plan.remove_from_spotify), max_removals,
        )
        return 2

    # Look up the other side first, in a dry run too, so the report shows what
    # cannot be found.
    new_pairs: list[Pair] = []
    to_save: list[str] = []
    to_add: list[str] = []
    missing: list[tuple[str, Album]] = []
    copied_to_spotify: list[Album] = []
    copied_to_apple: list[Album] = []

    for album in plan.push_to_spotify:
        found = spotify.find(album)
        if found is None:
            missing.append(("Spotify", album))
            continue
        if found.service_id not in spotify_albums and found.service_id not in to_save:
            to_save.append(found.service_id)
            copied_to_spotify.append(album)
        new_pairs.append(Pair(album.service_id, found.service_id, album.title, album.artist, now.isoformat()))

    for album in plan.push_to_apple:
        found = apple.find(album)
        if found is None:
            missing.append(("Apple Music", album))
            continue
        if found.service_id not in apple_albums and found.service_id not in to_add:
            to_add.append(found.service_id)
            copied_to_apple.append(album)
        new_pairs.append(Pair(found.service_id, album.service_id, album.title, album.artist, now.isoformat()))

    for from_apple, from_spotify in plan.adopt:
        new_pairs.append(Pair(from_apple.service_id, from_spotify.service_id,
                              from_apple.title, from_apple.artist, now.isoformat()))

    for album in copied_to_spotify:
        out(f"+ Spotify      {album.label()}")
    for album in copied_to_apple:
        out(f"+ Apple Music  {album.label()}")
    for pair in plan.remove_from_spotify:
        out(f"- Spotify      {pair.label()}")
    for pair in plan.remove_from_apple:
        out(f"! Apple Music  {pair.label()}  (removed on Spotify, delete it by hand)")
    for service, album in missing:
        out(f"? not on {service}: {album.label()}")
    if plan.pending:
        out(f"{len(plan.pending)} recently added albums are not visible on both sides yet, left alone")
    out(f"{len(plan.adopt)} albums already on both sides")

    if not apply:
        out("dry run, nothing was written (use --apply)")
        return 0

    spotify.save(to_save)
    apple.add(to_add)
    spotify.remove([p.spotify_id for p in plan.remove_from_spotify])

    gone = {(p.apple_id, p.spotify_id) for p in plan.forget + plan.remove_from_spotify}
    state.pairs = [p for p in state.pairs if (p.apple_id, p.spotify_id) not in gone] + new_pairs
    state.save()
    return 0


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def need_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ConfigError(f"{name} is not set (see --help)")
    return value


def config_dir() -> Path:
    return Path(os.environ.get("TWINYL_DIR", "~/.config/twinyl")).expanduser()


def apple_token_for_run() -> str:
    return apple_developer_token(need_env("APPLE_TEAM_ID"), need_env("APPLE_KEY_ID"), need_env("APPLE_KEY_FILE"))


def cmd_auth(args) -> int:
    path = config_dir() / "tokens.json"
    tokens = read_json(path, {})
    if args.service == "apple":
        tokens["apple_user_token"] = authorize_apple(apple_token_for_run(), args.port or 8899)
    else:
        tokens["spotify"] = authorize_spotify(Http(), need_env("SPOTIFY_CLIENT_ID"), args.port or 8888)
    write_json(path, tokens)
    log.info("tokens stored in %s", path)
    return 0


def cmd_sync(args) -> int:
    directory = config_dir()
    tokens_path = directory / "tokens.json"
    tokens = read_json(tokens_path, {})
    for needed, command in (("apple_user_token", "apple"), ("spotify", "spotify")):
        if needed not in tokens:
            raise ConfigError(f"no {command} sign-in found, run: twinyl.py auth {command}")

    http_client = Http()
    apple = AppleMusic(http_client, apple_token_for_run(), tokens["apple_user_token"])
    spotify = Spotify(http_client, need_env("SPOTIFY_CLIENT_ID"), tokens["spotify"],
                      lambda: write_json(tokens_path, tokens))
    state = State.load(directory / "state.json")
    return run_sync(apple, spotify, state, args.direction, args.apply, args.max_removals,
                    args.include_partial, datetime.now(timezone.utc))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="twinyl.py",
        description=__doc__,
        epilog=ENV_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="log every step")
    sub = parser.add_subparsers(dest="command", required=True)

    auth = sub.add_parser("auth", help="sign in to a service and store its tokens")
    auth.add_argument("service", choices=["apple", "spotify"])
    auth.add_argument("--port", type=int, help="loopback port, default 8899 for apple and 8888 for spotify")
    auth.set_defaults(func=cmd_auth)

    sync = sub.add_parser("sync", help="compare the two libraries and copy the differences")
    sync.add_argument("--direction", choices=[A2S, S2A, BOTH], default=A2S,
                      help="which way changes travel (default: %(default)s)")
    sync.add_argument("--apply", action="store_true", help="write the changes, without it only a report is printed")
    sync.add_argument("--max-removals", type=int, default=10,
                      help="refuse to remove more than this many albums in one run (default: %(default)s)")
    sync.add_argument("--include-partial", action="store_true",
                      help="also treat albums with only some tracks in the Apple Music library as saved")
    sync.set_defaults(func=cmd_sync)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        return args.func(args)
    except (ApiError, ConfigError) as exc:
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
